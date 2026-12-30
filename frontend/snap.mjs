import fs from 'node:fs/promises';

// 不导航，只对当前页面求值并截图：snap.mjs <out> [preEval] [waitMs]
const out = process.argv[2] || 'snap.png';
const preEval = process.argv[3];
const waitMs = Number(process.argv[4] || 400);

const list = await (await fetch('http://127.0.0.1:9222/json/list')).json();
const page = list.find((t) => t.type === 'page');
if (!page) throw new Error('no page target');

const ws = new WebSocket(page.webSocketDebuggerUrl);
await new Promise((r, j) => { ws.onopen = r; ws.onerror = j; });

let seq = 0;
const pend = new Map();
ws.onmessage = (e) => {
  const m = JSON.parse(e.data);
  if (m.id && pend.has(m.id)) {
    const p = pend.get(m.id);
    pend.delete(m.id);
    if (m.error) p.rej(new Error(JSON.stringify(m.error)));
    else p.res(m.result);
  }
};
const send = (method, params = {}) => new Promise((res, rej) => {
  const id = ++seq;
  pend.set(id, { res, rej });
  ws.send(JSON.stringify({ id, method, params }));
});

await send('Runtime.enable');
if (preEval) {
  const r = await send('Runtime.evaluate', { expression: preEval, returnByValue: true, awaitPromise: true });
  if (r && r.result && r.result.value !== undefined) console.log('EVAL: ' + String(r.result.value).slice(0, 500));
}
await new Promise((r) => setTimeout(r, waitMs));
const shot = await send('Page.captureScreenshot', { format: 'png', captureBeyondViewport: false });
await fs.writeFile(out, Buffer.from(shot.data, 'base64'));
console.log('saved ' + out);
ws.close();
