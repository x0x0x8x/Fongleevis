// 悬停/截图脚本：navigate -> wait -> preEval -> 可选把鼠标移到 selector 上 -> 截图
// 用法: node hover.mjs <url> <out.png> <waitMs> <W> <H> <preEval> [selector]
import fs from 'node:fs/promises';

const [url, out, waitMsRaw, wRaw, hRaw, preEval, selector] = process.argv.slice(2);
const waitMs = Number(waitMsRaw || 8000);
const W = Number(wRaw || 1440), H = Number(hRaw || 950);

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

await send('Emulation.setDeviceMetricsOverride', { width: W, height: H, deviceScaleFactor: 1, mobile: false });
await send('Page.enable');
await send('Page.navigate', { url });
await new Promise((r) => setTimeout(r, waitMs));

if (preEval) {
  const r = await send('Runtime.evaluate', { expression: preEval, awaitPromise: true, returnByValue: true, userGesture: true });
  if (r.exceptionDetails) console.log('EVAL EXC ' + JSON.stringify(r.exceptionDetails));
}

if (selector) {
  const box = await send('Runtime.evaluate', {
    expression: `(()=>{const n=document.querySelector(${JSON.stringify(selector)});if(!n)return null;const b=n.getBoundingClientRect();return {x:b.x+b.width/2,y:b.y+b.height/2};})()`,
    returnByValue: true,
  });
  const pt = box.result?.value;
  if (pt) {
    await send('Input.dispatchMouseEvent', { type: 'mouseMoved', x: pt.x, y: pt.y, buttons: 0 });
    await new Promise((r) => setTimeout(r, 320));
  } else {
    console.log('NO SELECTOR ' + selector);
  }
}

const shot = await send('Page.captureScreenshot', { format: 'png' });
await fs.writeFile(out, Buffer.from(shot.data, 'base64'));
console.log('saved ' + out);
ws.close();
