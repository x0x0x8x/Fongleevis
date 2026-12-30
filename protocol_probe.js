/**
 * Fongleevis Agent 插拔前端对接探针（零依赖，浏览器 / Node 均可）
 * 对应 FRONTEND_PROTOCOL.md · protocol: "fongleevis-agent/1.0"
 *
 * 与 protocol_verify.py --serve 配合使用，用来验证「前端是否真的按协议对接」：
 *  - 包装 fetch，记录前端实际发出的 /agent/* 请求与覆盖的端点；
 *  - 校验严格响应信封（顶层只允许 5 个规范字段），并用 Proxy 捕获前端是否误读
 *    已删除的旧平铺字段（deleted_count / updated_fields / message / error / detail 等）；
 *  - 逐帧校验 SSE（protocol / request_id / 结构化 data 类型 / done|error 终态）；
 *  - 汇总覆盖率与违规清单，flush() 上报给离线验证服务的 /__protocol_probe。
 *
 * 用法（前端入口最前面引入一次）：
 *   import { installProtocolProbe } from './protocol_probe.js';
 *   const probe = installProtocolProbe({ reportUrl: 'http://127.0.0.1:5055/__protocol_probe' });
 *   // 跑完一轮完整前端操作后：
 *   console.table(probe.report());
 *   await probe.flush();
 */
(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  if (root) root.ProtocolProbe = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  const PROTOCOL_VERSION = 'fongleevis-agent/1.0';
  const ENVELOPE_KEYS = new Set(['protocol', 'success', 'data', 'error_detail', 'request_id']);
  const STRUCTURED_SSE = new Set(['usage', 'tree', 'safe_verify', 'queued_task', 'queued_plan']);
  const TEXT_SSE = new Set(['thinking', 'content', 'final', 'tool_progress']);
  const BINARY_PATHS = [/\/agent\/memory\/db\/export(?:\?|$)/];
  const IGNORE_READS = new Set(['then', 'catch', 'finally', 'toJSON', 'valueOf', 'toString', 'constructor']);

  function endpointKey(method, pathname) {
    let p = pathname;
    if (/^\/agent\/sessions\/by-name\/.+$/.test(p)) p = '/agent/sessions/by-name/{name}';
    else if (/^\/agent\/sessions\/get-or-create$/.test(p)) p = '/agent/sessions/get-or-create';
    else if (/^\/agent\/sessions\/[^/]+\/memories\/[^/]+$/.test(p)) p = '/agent/sessions/{session_id}/memories/{memory_id}';
    else if (/^\/agent\/sessions\/[^/]+\/memories$/.test(p)) p = '/agent/sessions/{session_id}/memories';
    else if (/^\/agent\/sessions\/[^/]+$/.test(p)) p = '/agent/sessions/{session_id}';
    else if (/^\/agent\/skills\/[^/]+$/.test(p)) p = '/agent/skills/{name}';
    else if (/^\/agent\/memory\/attachment\/\d+$/.test(p)) p = '/agent/memory/attachment/{attachment_id}';
    return method.toUpperCase() + ' ' + p;
  }

  function createProbe(options) {
    const opts = options || {};
    const baseURL = (opts.baseURL || '').replace(/\/$/, '');
    const reportUrl = opts.reportUrl || (baseURL ? baseURL + '/__protocol_probe' : '');
    const records = [];
    const violations = [];
    const sseStreams = [];
    let installed = false;
    let originalFetch = null;

    function functionViolation(category, endpoint, detail) {
      const item = { category, endpoint, detail };
      violations.push(item);
      if (opts.onViolation) opts.onViolation(item);
    }

    function watchLegacyReads(obj, endpoint, record) {
      if (!obj || typeof obj !== 'object') return obj;
      return new Proxy(obj, {
        get(target, prop, receiver) {
          if (typeof prop === 'string' && !ENVELOPE_KEYS.has(prop)
              && !IGNORE_READS.has(prop) && !(prop in Object.prototype)) {
            record.legacy_fields_read.push(prop);
            functionViolation('LEGACY_FIELD_READ', endpoint,
              '前端读取了严格信封之外的顶层字段: ' + prop);
          }
          return Reflect.get(target, prop, receiver);
        },
      });
    }

    function checkJsonEnvelope(text, endpoint, record, status) {
      let obj;
      try {
        obj = JSON.parse(text);
      } catch (e) {
        functionViolation('INVALID_JSON', endpoint, '响应不是合法 JSON');
        return null;
      }
      if (!obj || typeof obj !== 'object' || Array.isArray(obj)) {
        functionViolation('NOT_OBJECT', endpoint, '响应根不是对象');
        return null;
      }
      const keys = Object.keys(obj);
      const extra = keys.filter((k) => !ENVELOPE_KEYS.has(k));
      if (extra.length) {
        functionViolation('ENVELOPE_EXTRA_KEYS', endpoint, '顶层出现非规范字段: ' + extra.join(','));
      }
      if (obj.protocol !== PROTOCOL_VERSION) {
        functionViolation('PROTOCOL_VERSION', endpoint, 'protocol 缺失或不一致: ' + obj.protocol);
      }
      if (typeof obj.success !== 'boolean') {
        functionViolation('SUCCESS_TYPE', endpoint, 'success 不是 boolean');
      }
      if (!obj.request_id) {
        functionViolation('REQUEST_ID', endpoint, 'request_id 缺失');
      }
      if (status >= 400 || obj.success === false) {
        if (!obj.error_detail || typeof obj.error_detail.code !== 'string'
            || typeof obj.error_detail.message !== 'string') {
          functionViolation('ERROR_DETAIL', endpoint, '失败响应缺少完整 error_detail');
        }
      } else if (obj.error_detail !== null) {
        functionViolation('ERROR_DETAIL', endpoint, '成功响应 error_detail 应为 null');
      }
      record.envelope_checked = true;
      return obj;
    }

    function checkSseFrame(line, endpoint, stream) {
      if (!line.startsWith('data: ')) return;
      const payload = line.slice(6).trim();
      if (!payload || payload === '[DONE]') return;
      let ev;
      try {
        ev = JSON.parse(payload);
      } catch (e) {
        functionViolation('SSE_JSON', endpoint, 'SSE 帧不是合法 JSON');
        return;
      }
      if (!ev || typeof ev !== 'object') {
        functionViolation('SSE_OBJECT', endpoint, 'SSE 帧根不是对象');
        return;
      }
      stream.events.push(ev.type || '(no-type)');
      if (ev.protocol !== PROTOCOL_VERSION) {
        functionViolation('SSE_PROTOCOL', endpoint, 'SSE 帧缺少 protocol');
      }
      if (!ev.request_id) {
        functionViolation('SSE_REQUEST_ID', endpoint, 'SSE 帧缺少 request_id');
      }
      if (STRUCTURED_SSE.has(ev.type) && ev.data !== undefined && typeof ev.data !== 'object') {
        functionViolation('SSE_DATA_TYPE', endpoint,
          '结构化事件 ' + ev.type + ' 的 data 应为对象，实际为 ' + typeof ev.data);
      }
      if (TEXT_SSE.has(ev.type) && ev.data !== undefined && typeof ev.data !== 'string') {
        functionViolation('SSE_DATA_TYPE', endpoint,
          '文本事件 ' + ev.type + ' 的 data 应为字符串，实际为 ' + typeof ev.data);
      }
      if (ev.type === 'error') {
        if (!ev.error_detail || !ev.error_detail.code || !ev.error_detail.message) {
          functionViolation('SSE_ERROR_DETAIL', endpoint, 'SSE error 终态缺少 error_detail');
        }
        stream.terminal = 'error';
      } else if (ev.type === 'done') {
        if (typeof ev.reply !== 'string') {
          functionViolation('SSE_DONE_REPLY', endpoint, 'SSE done.reply 不是字符串');
        }
        stream.terminal = 'done';
      }
    }

    function wrapSseBody(body, endpoint, stream, record) {
      if (!body || typeof body.getReader !== 'function') return body;
      const origGetReader = body.getReader.bind(body);
      return new Proxy(body, {
        get(target, prop, receiver) {
          if (prop !== 'getReader') return Reflect.get(target, prop, receiver);
          return function () {
            const reader = origGetReader();
            let buf = '';
            return new Proxy(reader, {
              get(r, rp, rr) {
                if (rp !== 'read') return Reflect.get(r, rp, rr);
                return async function () {
                  const chunk = await r.read();
                  if (!chunk.done && chunk.value) {
                    let text;
                    if (typeof chunk.value === 'string') text = chunk.value;
                    else if (chunk.value instanceof Uint8Array) {
                      text = new TextDecoder('utf-8').decode(chunk.value);
                    } else text = String(chunk.value);
                    buf += text;
                    let idx;
                    while ((idx = buf.indexOf('\n')) >= 0) {
                      const line = buf.slice(0, idx).replace(/\r$/, '');
                      buf = buf.slice(idx + 1);
                      checkSseFrame(line, endpoint, stream);
                    }
                    record.sse_frames = stream.events.length;
                  } else if (chunk.done && buf) {
                    checkSseFrame(buf.replace(/\r$/, ''), endpoint, stream);
                  }
                  return chunk;
                };
              },
            });
          };
        },
      });
    }

    function wrapResponse(response, endpoint, method, requestIdHeader) {
      const record = {
        endpoint,
        method: method.toUpperCase(),
        status: response.status,
        request_id: response.headers && response.headers.get('X-Request-Id'),
        protocol_header: response.headers && response.headers.get('X-Protocol-Version'),
        content_type: response.headers && response.headers.get('Content-Type'),
        legacy_fields_read: [],
        envelope_checked: false,
        sse_frames: 0,
      };
      records.push(record);

      if (record.protocol_header !== PROTOCOL_VERSION) {
        functionViolation('HEADER_PROTOCOL_VERSION', endpoint,
          'X-Protocol-Version 缺失或不一致: ' + record.protocol_header);
      }
      if (requestIdHeader && record.request_id && record.request_id !== requestIdHeader) {
        functionViolation('REQUEST_ID_MISMATCH', endpoint, 'X-Request-Id 与请求不一致');
      }

      const ctype = record.content_type || '';
      const pathname = endpoint.replace(/^[A-Z]+ /, '');
      const isBinary = BINARY_PATHS.some((re) => re.test(pathname))
        || (/\/agent\/memory\/attachment\/.+/.test(pathname)
            && !/[?&]mode=text/.test(response.url || ''));
      if (isBinary) {
        record.body_kind = 'binary';
        return response;
      }
      if (ctype.indexOf('text/event-stream') >= 0) {
        record.body_kind = 'sse';
        const stream = { endpoint, events: [], terminal: null };
        sseStreams.push(stream);
        const wrappedBody = wrapSseBody(response.body, endpoint, stream, record);
        return new Proxy(response, {
          get(target, prop, receiver) {
            if (prop === 'body') return wrappedBody;
            const value = Reflect.get(target, prop, receiver);
            return typeof value === 'function' ? value.bind(target) : value;
          },
        });
      }
      if (ctype.indexOf('application/json') >= 0) {
        record.body_kind = 'json';
        let checked = false;
        const checkOnce = (text) => {
          if (checked) return;
          checked = true;
          checkJsonEnvelope(text, endpoint, record, response.status);
        };
        return new Proxy(response, {
          get(target, prop, receiver) {
            if (prop === 'json') {
              return async function () {
                const text = await target.text();
                checkOnce(text);
                const parsed = JSON.parse(text);
                return watchLegacyReads(parsed, endpoint, record);
              };
            }
            if (prop === 'text') {
              return async function () {
                const text = await target.text();
                checkOnce(text);
                return text;
              };
            }
            const value = Reflect.get(target, prop, receiver);
            return typeof value === 'function' ? value.bind(target) : value;
          },
        });
      }
      return response;
    }

    function patchedFetch(input, init) {
      const urlStr = typeof input === 'string' ? input
        : (input && input.url) || (input && String(input)) || '';
      let parsed;
      try {
        parsed = new URL(urlStr, typeof location !== 'undefined' ? location.href : 'http://localhost');
      } catch (e) {
        return originalFetch(input, init);
      }
      if (!parsed.pathname.startsWith('/agent/')) return originalFetch(input, init);
      const method = ((init && init.method) || (input && input.method) || 'GET').toUpperCase();
      if (method === 'OPTIONS') return originalFetch(input, init);
      const endpoint = endpointKey(method, parsed.pathname);
      const rid = (init && init.headers && (init.headers['X-Request-Id'] || init.headers['x-request-id']))
        || (input && input.headers && input.headers.get && input.headers.get('X-Request-Id')) || '';
      return originalFetch(input, init).then((resp) => wrapResponse(resp, endpoint, method, rid));
    }

    function install() {
      if (installed) return api;
      if (typeof globalThis === 'undefined' || typeof globalThis.fetch !== 'function') {
        throw new Error('protocol_probe 需要全局 fetch');
      }
      originalFetch = globalThis.fetch.bind(globalThis);
      globalThis.fetch = patchedFetch;
      installed = true;
      return api;
    }

    function uninstall() {
      if (installed && originalFetch) {
        globalThis.fetch = originalFetch;
        installed = false;
        originalFetch = null;
      }
    }

    function report() {
      const covered = Array.from(new Set(records.map((r) => r.endpoint))).sort();
      return {
        protocol: PROTOCOL_VERSION,
        total_requests: records.length,
        covered_endpoints: covered,
        violations,
        sse_streams: sseStreams,
        records,
      };
    }

    async function flush() {
      if (!reportUrl) return { sent: false, reason: 'no reportUrl' };
      if (typeof globalThis.fetch !== 'function') return { sent: false, reason: 'no fetch' };
      try {
        await originalFetch(reportUrl, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(report()),
        });
        return { sent: true, reportUrl };
      } catch (e) {
        return { sent: false, reason: String(e) };
      }
    }

    const api = { install, uninstall, report, flush, violations, records, sseStreams };
    return api;
  }

  return { installProtocolProbe: function (opts) { return createProbe(opts).install(); } };
});
