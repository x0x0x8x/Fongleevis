// 抓 /mock 中指定事件的完整信封（node dumpev.mjs <base> <cmd> <type> [maxCount]）
const base = process.argv[2] || 'http://127.0.0.1:5000';
const cmd = process.argv[3] || '/mock';
const want = process.argv[4] || 'tool_progress';
const maxCount = Number(process.argv[5] || 3);

const s = await (await fetch(base + '/agent/sessions', {
  method: 'POST', headers: { 'content-type': 'application/json' },
  body: JSON.stringify({ name: 'dump-' + Date.now() })
})).json();
const sid = s?.data?.session_id || s?.session_id;
const res = await fetch(base + '/agent/chat', {
  method: 'POST', headers: { 'content-type': 'application/json' },
  body: JSON.stringify({ message: cmd, session_id: sid })
});
const dec = new TextDecoder();
let buf = '', hit = 0, total = 0;
const kinds = {};
for await (const chunk of res.body) {
  buf += dec.decode(chunk, { stream: true });
  let i;
  while ((i = buf.indexOf('\n\n')) >= 0) {
    const frame = buf.slice(0, i); buf = buf.slice(i + 2);
    if (!frame.trim() || frame.startsWith(':')) continue;
    let data = '';
    for (const line of frame.split('\n')) if (line.startsWith('data:')) data += line.slice(5).trim();
    if (data === '[DONE]') continue;
    let env; try { env = JSON.parse(data); } catch { continue; }
    total++;
    if (env.type === 'thinking') kinds['thinking|' + (env.kind || '-')] = (kinds['thinking|' + (env.kind || '-')] || 0) + 1;
    if (env.type !== want) continue;
    hit++;
    if (hit <= maxCount) console.log('#' + hit + ' ' + JSON.stringify(env));
  }
}
console.log('total=' + total + ' hit=' + hit + ' ' + want);
console.log('thinking kinds: ' + JSON.stringify(kinds));
