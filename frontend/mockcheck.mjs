// 复检 /mock 回放事件覆盖：node mockcheck.mjs <base> <cmd>
const base = process.argv[2] || 'http://127.0.0.1:5000';
const cmd = process.argv[3] || '/mock';

const s = await (await fetch(base + '/agent/sessions', {
  method: 'POST', headers: { 'content-type': 'application/json' },
  body: JSON.stringify({ name: 'mock复检-' + Date.now() })
})).json();
const sid = s?.data?.session_id || s?.session_id;
if (!sid) { console.log('no session', JSON.stringify(s).slice(0, 300)); process.exit(1); }

const res = await fetch(base + '/agent/chat', {
  method: 'POST', headers: { 'content-type': 'application/json' },
  body: JSON.stringify({ message: cmd, session_id: sid })
});
if (!res.ok) { console.log('chat http', res.status, (await res.text()).slice(0, 200)); process.exit(1); }

const counts = {}, order = [], samples = {}, kinds = {};
let done = null, err = null;
const dec = new TextDecoder();
let buf = '';
for await (const chunk of res.body) {
  buf += dec.decode(chunk, { stream: true });
  let i;
  while ((i = buf.indexOf('\n\n')) >= 0) {
    const frame = buf.slice(0, i); buf = buf.slice(i + 2);
    if (!frame.trim() || frame.startsWith(':')) continue;
    let ev = 'message', data = '';
    for (const line of frame.split('\n')) {
      if (line.startsWith('event:')) ev = line.slice(6).trim();
      else if (line.startsWith('data:')) data += line.slice(5).trim();
    }
    if (data === '[DONE]') continue;
    // 真实后端用 data: {type, data, ...} 信封；验收服务可能用 event: 字段。统一取信封 type。
    if (ev === 'message') {
      try { const o = JSON.parse(data); if (o && o.type) ev = o.type; } catch {}
    }
    counts[ev] = (counts[ev] || 0) + 1;
    order.push(ev);
    // 取负载：信封优先，其次原始字符串
    let payloadRaw = data, env = null;
    try { env = JSON.parse(data); } catch {}
    if (env && typeof env === 'object' && 'data' in env) payloadRaw = JSON.stringify(env.data);
    if (!samples[ev]) {
      samples[ev] = payloadRaw.length > 300 ? payloadRaw.slice(0, 300) + '…' : payloadRaw;
      kinds[ev] = Array.isArray(env?.data) ? 'array' : (typeof env?.data);
      // 结构化事件额外校验关键子字段
      const d = env?.data;
      if (ev === 'tree') kinds[ev] += ' task_list=' + (Array.isArray(d?.task_list) ? d.task_list.length : 'MISSING') + ' cur_id=' + d?.cur_id + ' depth=' + d?.depth;
      if (ev === 'usage') kinds[ev] += ' keys=' + Object.keys(d || {}).join(',');
      if (ev === 'queued_plan') kinds[ev] += ' keys=' + Object.keys(d || {}).join(',');
      if (ev === 'tool_progress') kinds[ev] += ' sample=' + String(d).slice(0, 40);
      if (ev === 'thinking') kinds[ev] += ' kind=' + (env?.kind || '-');
    }
    if (ev === 'done') done = env || (() => { try { return JSON.parse(data); } catch { return null; } })();
    if (ev === 'error') { try { err = JSON.parse(data); } catch {} }
  }
}

// 结构化事件的 data 必须是对象；文本事件必须是字符串
const structural = ['usage', 'tree', 'safe_verify', 'queued_task', 'queued_plan'];
const textual = ['thinking', 'content', 'final', 'tool_progress'];
const typeReport = {};
for (const [ev, raw] of Object.entries(samples)) {
  let parsed; try { parsed = JSON.parse(raw.replace(/…$/, '')); } catch { typeReport[ev] = 'unparsed-sample'; continue; }
  if (structural.includes(ev)) typeReport[ev] = (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) ? 'object✓' : 'NOT-obj✗';
  else if (textual.includes(ev)) typeReport[ev] = typeof parsed === 'string' ? 'string✓' : 'NOT-str✗';
}

console.log(JSON.stringify({
  cmd, session: sid,
  counts, eventOrder: order,
  types: typeReport,
  doneReplyLen: done?.reply?.length ?? null,
  error: err
}, null, 2));
console.log('--- first sample per event ---');
for (const [ev, s2] of Object.entries(samples)) console.log(ev + ' :: ' + s2.replace(/\n/g, ' '));
