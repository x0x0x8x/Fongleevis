/* =============================================================================
   Fongleevis Agent Console — 运行时
   协议面：fongleevis-agent/1.0 · 所有端点前置 /agent
   ========================================================================== */
'use strict';

const PROTOCOL = 'fongleevis-agent/1.0';
const LS = {
  base: 'fong.base', token: 'fong.token', treeMode: 'fong.treeMode',
  session: 'fong.session', model: 'fong.model', rail: 'fong.rail', insp: 'fong.insp',
  cfgOpen: 'fong.cfgOpen',
};

/* ------------------------------ 小工具 ------------------------------ */
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const ESC_MAP = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ESC_MAP[c]);

function el(tag, cls, html) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (html != null) n.innerHTML = html;
  return n;
}
function frag(html) {
  const t = document.createElement('template');
  t.innerHTML = html.trim();
  return t.content;
}
function icon(name, size = 14) {
  const s = `width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"`;
  const p = {
    check: '<path d="m5 13 4 4L19 7"/>',
    x: '<path d="M6 6l12 12M18 6 6 18"/>',
    alert: '<path d="M12 8v5M12 16.5v.5"/><path d="M10.3 3.9 2.6 17a2 2 0 0 0 1.7 3h15.4a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0Z"/>',
    info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8v.5"/>',
    trash: '<path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13"/>',
    pencil: '<path d="m4 20 4-1 10-10-3-3L5 16l-1 4Z"/>',
    down: '<path d="M12 3v12M7 10l5 5 5-5"/><path d="M4 20h16"/>',
    up: '<path d="M12 16V4M7 9l5-5 5 5"/><path d="M4 20h16"/>',
    refresh: '<path d="M20 11a8 8 0 1 0-2.3 5.7"/><path d="M20 4v7h-7"/>',
    chev: '<path d="m9 6 6 6-6 6"/>',
    eye: '<path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7-10-7-10-7Z"/><circle cx="12" cy="12" r="2.6"/>',
    copy: '<rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15V5a2 2 0 0 1 2-2h10"/>',
  }[name] || '';
  return `<svg ${s} aria-hidden="true">${p}</svg>`;
}

const pad2 = (n) => String(n).padStart(2, '0');
function toDate(ts) {
  if (ts == null || ts === '') return null;
  if (typeof ts === 'string' && /[-:T]/.test(ts)) {
    const d0 = new Date(ts.replace(' ', 'T'));
    return isNaN(d0.getTime()) ? null : d0;
  }
  let n = Number(ts);
  if (!isFinite(n) || n <= 0) return null;
  if (n < 1e11) n *= 1000;
  const d = new Date(n);
  return isNaN(d.getTime()) ? null : d;
}
function hhmmss(ts) {
  const d = toDate(ts);
  if (!d) return '';
  return `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
}
function relTime(ts) {
  const d = toDate(ts);
  if (!d) return '';
  const diff = (Date.now() - d.getTime()) / 1000;
  if (diff < 0) return hhmmss(d.getTime());
  if (diff < 60) return '刚刚';
  if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前`;
  if (diff < 86400) return `${Math.floor(diff / 3600)} 小时前`;
  if (diff < 86400 * 30) return `${Math.floor(diff / 86400)} 天前`;
  return `${d.getMonth() + 1}/${d.getDate()}`;
}
const uid = () => Math.random().toString(36).slice(2, 10);

/* ------------------------------ 全局状态 ------------------------------ */
const S = {
  base: localStorage.getItem(LS.base) || '',
  token: localStorage.getItem(LS.token) || '',
  treeMode: localStorage.getItem(LS.treeMode) === 'graph' ? 'graph' : 'list',
  model: localStorage.getItem(LS.model) || '',
  sessionId: null,
  sessions: [],
  filter: '',
  running: false,
  aborter: null,
  turnSeq: 0,
  msgCount: 0,
  cmdsLoaded: false,
  workDir: '',
  queue: [],
  pendingVerify: null,
  tree: null,
  health: { state: 'idle', data: null, lastAt: 0 },
  skills: { dynamic: [], base: [], mcp: [] },
  mem: { spaces: [], spaceId: null, page: 0, limit: 200, total: 0, nodes: [], exps: [], links: [], sess: [] },
  cfg: { raw: null, fields: {}, dirty: {}, json: false },
  attachments: [],
  pane: 'tree',
  lastUseful: 0,
};

/* ------------------------------ HTTP ------------------------------ */
function baseRoot() {
  if (S.base) return S.base.replace(/\/+$/, '');
  if (location.protocol === 'file:') return '';
  return location.origin;
}
function apiUrl(path) {
  const root = baseRoot();
  return `${root}/agent${path}`;
}
function authHeaders(extra) {
  const h = Object.assign({}, extra || {});
  if (S.token) h['Authorization'] = `Bearer ${S.token}`;
  return h;
}
function mkErr(message, code, status, requestId) {
  const e = new Error(message || '请求失败');
  e.code = code || 'client_error';
  e.status = status || 0;
  e.requestId = requestId || '';
  return e;
}

async function readEnvelope(res) {
  let txt = '';
  try { txt = await res.text(); } catch (_) { }
  let body = null;
  try { body = txt ? JSON.parse(txt) : null; } catch (_) { body = null; }
  if (!body || typeof body !== 'object') {
    throw mkErr(txt ? txt.slice(0, 180) : `HTTP ${res.status}`, `http_${res.status}`, res.status);
  }
  if (!res.ok || body.success !== true) {
    const d = body.error_detail || {};
    // 协议 §2：503 config_env_mismatch —— 通知界面弹出配置阻断面板
    if (d.code === 'config_env_mismatch') {
      try { window.dispatchEvent(new CustomEvent('guard:blocked', { detail: { message: d.message || '' } })); } catch (_) { }
    }
    throw mkErr(d.message || `HTTP ${res.status}`, d.code || `http_${res.status}`, res.status, d.request_id || body.request_id);
  }
  return body.data;
}

async function req(method, path, body, opt) {
  const o = opt || {};
  const headers = authHeaders({ 'Accept': 'application/json' });
  let payload;
  if (body !== undefined) {
    headers['Content-Type'] = 'application/json';
    payload = JSON.stringify(body);
  }
  let res;
  try {
    res = await fetch(apiUrl(path), { method, headers, body: payload, credentials: 'omit', signal: o.signal });
  } catch (e) {
    if (e && e.name === 'AbortError') throw e;
    throw mkErr('无法连接后端（' + (baseRoot() || '未设置地址') + '）；若服务在线，多为后端异常且未返回跨域头，请查后端日志', 'network', 0);
  }
  return readEnvelope(res);
}

async function reqRaw(path, opt) {
  const o = opt || {};
  let res;
  try {
    res = await fetch(apiUrl(path), { headers: authHeaders(), credentials: 'omit', signal: o.signal });
  } catch (e) { throw mkErr('无法连接后端', 'network', 0); }
  if (!res.ok) throw mkErr(`HTTP ${res.status}`, `http_${res.status}`, res.status);
  return res;
}

/* ------------------------------ SSE ------------------------------ */
async function* readSse(res) {
  const reader = res.body.getReader();
  const dec = new TextDecoder('utf-8');
  let buf = '';
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += dec.decode(value, { stream: true }).replace(/\r\n/g, '\n');
    let i;
    while ((i = buf.indexOf('\n\n')) >= 0) {
      const chunk = buf.slice(0, i);
      buf = buf.slice(i + 2);
      for (const line of chunk.split('\n')) {
        if (!line.startsWith('data:')) continue;
        const p = line.slice(5).trim();
        if (!p || p === '[DONE]') continue;
        let obj;
        try { obj = JSON.parse(p); } catch (_) { continue; }
        if (obj && typeof obj.type === 'string') yield obj;
      }
    }
  }
  const tail = buf.trim();
  if (tail.startsWith('data:')) {
    const p = tail.slice(5).trim();
    if (p && p !== '[DONE]') {
      try {
        const obj = JSON.parse(p);
        if (obj && typeof obj.type === 'string') yield obj;
      } catch (_) { }
    }
  }
}

async function openChat(body, onEvent, signal) {
  let res;
  try {
    res = await fetch(apiUrl('/chat'), {
      method: 'POST',
      headers: authHeaders({ 'Content-Type': 'application/json', 'Accept': 'text/event-stream' }),
      body: JSON.stringify(body),
      credentials: 'omit',
      signal,
    });
  } catch (e) {
    if (e && e.name === 'AbortError') throw e;
    throw mkErr('无法连接后端', 'network', 0);
  }
  const ct = (res.headers.get('content-type') || '').toLowerCase();
  if (!res.ok || !ct.includes('text/event-stream')) {
    // 流启动失败：统一错误信封，无 SSE 帧
    await readEnvelope(res);
    throw mkErr('后端未返回事件流', 'bad_stream', res.status);
  }
  for await (const ev of readSse(res)) {
    if (signal && signal.aborted) break;
    onEvent(ev);
  }
}

/* ------------------------------ 端点封装 ------------------------------ */
const API = {
  health: () => req('GET', '/health'),
  listSessions: () => req('GET', '/sessions'),
  createSession: (b) => req('POST', '/sessions', b || {}),
  getOrCreate: (b) => req('POST', '/sessions/get-or-create', b),
  getSession: (id) => req('GET', `/sessions/${encodeURIComponent(id)}`),
  updateSession: (id, b) => req('PUT', `/sessions/${encodeURIComponent(id)}`, b),
  deleteSession: (id) => req('DELETE', `/sessions/${encodeURIComponent(id)}`),
  sessionByName: (n) => req('GET', `/sessions/by-name/${encodeURIComponent(n)}`),
  sessionMemories: (id) => req('GET', `/sessions/${encodeURIComponent(id)}/memories`),
  clearSessionMemories: (id) => req('DELETE', `/sessions/${encodeURIComponent(id)}/memories`),
  deleteSessionMemory: (id, mid) => req('DELETE', `/sessions/${encodeURIComponent(id)}/memories/${encodeURIComponent(mid)}`),
  interrupt: (b) => req('POST', '/interrupt', b),
  guide: (b) => req('POST', '/guide', b),
  guideCancel: (b) => req('POST', '/guide/cancel', b),
  verify: (b) => req('POST', '/verify', b),
  getConfig: (q) => req('GET', '/config' + (q || '')),
  putConfig: (b) => req('PUT', '/config', b),
  resetConfig: (b) => req('POST', '/config/reset', b || {}),
  reloadConfig: (b) => req('POST', '/config/reload', b || {}),
  getModel: () => req('GET', '/config/default-model'),
  setModel: (m) => req('PUT', '/config/default-model', { model: m }),
  skills: () => req('GET', '/skills'),
  addSkill: (b) => req('POST', '/skills', b),
  delSkill: (n) => req('DELETE', `/skills/${encodeURIComponent(n)}`),
  warmup: () => req('POST', '/memory/warmup'),
  spaces: () => req('GET', '/memory/spaces'),
  timeline: (sid, off, lim) => req('GET', `/memory/timeline?space_id=${encodeURIComponent(sid)}&offset=${off}&limit=${lim}`),
  memUpdate: (b) => req('POST', '/memory/update', b),
  memDelete: (b) => req('POST', '/memory/delete', b),
};

/* ------------------------------ Markdown ------------------------------ */
function mdInline(s) {
  let t = esc(s);
  t = t.replace(/`([^`\n]+)`/g, (m, c) => `<code>${c}</code>`);
  t = t.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
  t = t.replace(/(^|[\s(])\*([^*\n]+)\*/g, '$1<em>$2</em>');
  t = t.replace(/~~([^~\n]+)~~/g, '<del>$1</del>');
  t = t.replace(/\[([^\]]+)\]\((https?:[^)\s]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
  return t;
}

function md(src) {
  const lines = String(src == null ? '' : src).replace(/\r\n/g, '\n').split('\n');
  const out = [];
  let i = 0;
  let list = null;

  const closeList = () => { if (list) { out.push(`</${list}>`); list = null; } };

  while (i < lines.length) {
    const raw = lines[i];
    const line = raw.replace(/\s+$/, '');

    // 代码块
    const fence = /^(\s*)(```+|~~~+)\s*([\w+#.-]*)\s*$/.exec(line);
    if (fence) {
      closeList();
      const mark = fence[2][0].repeat(3);
      const lang = fence[3] || '';
      const buf = [];
      i++;
      while (i < lines.length && !new RegExp('^\\s*' + mark).test(lines[i])) { buf.push(lines[i]); i++; }
      i++;
      out.push(`<pre><code${lang ? ` class="lang-${esc(lang)}"` : ''}>${esc(buf.join('\n'))}</code></pre>`);
      continue;
    }
    // 空行
    if (!line.trim()) { closeList(); i++; continue; }
    // 分隔线
    if (/^\s*([-*_])\s*\1\s*\1[\s\-*_]*$/.test(line)) { closeList(); out.push('<hr>'); i++; continue; }
    // 标题
    const h = /^(#{1,6})\s+(.*)$/.exec(line);
    if (h) { closeList(); const lv = h[1].length; out.push(`<h${lv}>${mdInline(h[2])}</h${lv}>`); i++; continue; }
    // 引用
    if (/^\s*>\s?/.test(line)) {
      closeList();
      const buf = [];
      while (i < lines.length && /^\s*>\s?/.test(lines[i])) { buf.push(lines[i].replace(/^\s*>\s?/, '')); i++; }
      out.push(`<blockquote>${md(buf.join('\n'))}</blockquote>`);
      continue;
    }
    // 表格
    if (/\|/.test(line) && i + 1 < lines.length && /^\s*\|?[\s:|-]+\|[\s:|-]*$/.test(lines[i + 1])) {
      closeList();
      const head = line.replace(/^\s*\|/, '').replace(/\|\s*$/, '').split('|').map((c) => c.trim());
      i += 2;
      const rows = [];
      while (i < lines.length && /\|/.test(lines[i]) && lines[i].trim()) {
        rows.push(lines[i].replace(/^\s*\|/, '').replace(/\|\s*$/, '').split('|').map((c) => c.trim()));
        i++;
      }
      out.push('<table><thead><tr>' + head.map((c) => `<th>${mdInline(c)}</th>`).join('') + '</tr></thead><tbody>'
        + rows.map((r) => '<tr>' + head.map((_, k) => `<td>${mdInline(r[k] == null ? '' : r[k])}</td>`).join('') + '</tr>').join('')
        + '</tbody></table>');
      continue;
    }
    // 列表
    const ul = /^\s*[-*+]\s+(.*)$/.exec(line);
    const ol = /^\s*(\d+)[.)]\s+(.*)$/.exec(line);
    if (ul || ol) {
      const kind = ul ? 'ul' : 'ol';
      if (list !== kind) { closeList(); out.push(`<${kind}>`); list = kind; }
      out.push(`<li>${mdInline(ul ? ul[1] : ol[2])}</li>`);
      i++; continue;
    }
    // 段落
    closeList();
    const buf = [];
    while (i < lines.length) {
      const l = lines[i];
      if (!l.trim()) break;
      if (/^\s*(#{1,6})\s/.test(l) || /^\s*([-*+]\s|\d+[.)]\s)/.test(l) ||
        /^\s*>\s?/.test(l) || /^(\s*)(```|~~~)/.test(l) || /^\s*([-*_])\s*\1\s*\1/.test(l)) break;
      buf.push(l);
      i++;
    }
    if (buf.length) out.push(`<p>${mdInline(buf.join('\n')).replace(/\n/g, '<br>')}</p>`);
  }
  closeList();
  return out.join('');
}

/* ------------------------------ Toast ------------------------------ */
function toast(msg, kind, ms) {
  const host = $('#toasts');
  const t = el('div', 'toast' + (kind ? ' ' + kind : ''));
  t.innerHTML = icon(kind === 'err' ? 'alert' : kind === 'ok' ? 'check' : 'info', 13) + `<span>${esc(msg)}</span>`;
  host.appendChild(t);
  setTimeout(() => {
    t.classList.add('out');
    setTimeout(() => t.remove(), 240);
  }, ms || 2800);
}

/* ------------------------------ 模态 ------------------------------ */
const Layer = {
  stack: [],
  open(node, opts) {
    const layer = $('#layer');
    const host = $('#dialogHost');
    const rec = { node, opts: opts || {}, prev: document.activeElement };
    Layer.stack.push(rec);
    host.innerHTML = '';
    host.appendChild(node);
    layer.classList.add('on');
    const f = node.querySelector('input,textarea,button.pri,button');
    if (f && !(opts && opts.noFocus)) setTimeout(() => f.focus(), 40);
    if (!Layer._bound) {
      Layer._bound = true;
      $('#layerMask').addEventListener('click', () => { if (!Layer.stack.length || !Layer.stack[Layer.stack.length - 1].opts.locked) Layer.close(); });
      document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape' && Layer.stack.length && !Layer.stack[Layer.stack.length - 1].opts.locked) Layer.close();
      });
    }
    return rec;
  },
  close() {
    const rec = Layer.stack.pop();
    const layer = $('#layer');
    if (!Layer.stack.length) {
      layer.classList.remove('on');
      $('#dialogHost').innerHTML = '';
    } else {
      $('#dialogHost').innerHTML = '';
      $('#dialogHost').appendChild(Layer.stack[Layer.stack.length - 1].node);
    }
    if (rec && rec.opts.onClose) rec.opts.onClose();
    if (rec && rec.prev && rec.prev.focus) { try { rec.prev.focus(); } catch (_) { } }
  },
  closeAll() { while (Layer.stack.length) Layer.close(); },
};

function dialog(cfg) {
  const sev = cfg.severity || 'info';
  const icoKey = sev === 'danger' ? 'alert' : sev === 'warning' ? 'alert' : sev === 'success' ? 'check' : 'info';
  const node = el('div', 'dialog' + (cfg.wide ? ' wide' : ''));
  node.innerHTML = `
    <div class="dlg-top">
      <div class="dlg-ico ${sev}">${icon(icoKey, 15)}</div>
      <div class="dlg-titles">
        <div class="dlg-title">${esc(cfg.title || '')}</div>
        ${cfg.subtitle ? `<div class="dlg-sub">${esc(cfg.subtitle)}</div>` : ''}
      </div>
      ${cfg.closable === false ? '' : `<button class="dlg-x" data-x>${icon('x', 13)}</button>`}
    </div>
    <div class="dlg-mid">${cfg.body || ''}</div>
    <div class="dlg-foot">
      <div class="l">${cfg.foot || ''}</div>
      <div class="r" style="display:flex;gap:7px" data-actions></div>
    </div>`;
  const actHost = node.querySelector('[data-actions]');
  (cfg.actions || [{ id: 'ok', label: '确定', variant: 'primary' }]).forEach((a) => {
    const b = el('button', 'btn-sm ' + (a.variant === 'primary' ? 'pri' : a.variant === 'danger' ? 'dng' : ''));
    b.textContent = a.label;
    b.addEventListener('click', () => {
      if (cfg.onAction) cfg.onAction(a.id, { close: () => Layer.close(), node });
      else Layer.close();
    });
    actHost.appendChild(b);
  });
  const x = node.querySelector('[data-x]');
  if (x) x.addEventListener('click', () => Layer.close());
  Layer.open(node, { locked: cfg.locked, onClose: cfg.onClose });
  return node;
}

function confirmDialog(title, message, onYes, danger) {
  dialog({
    title,
    severity: danger ? 'danger' : 'warning',
    body: `<div class="dlg-reason">${esc(message)}</div>`,
    actions: [
      { id: 'no', label: '取消', variant: 'secondary' },
      { id: 'yes', label: '确认', variant: danger ? 'danger' : 'primary' },
    ],
    onAction: (id) => { Layer.close(); if (id === 'yes') onYes(); },
  });
}
