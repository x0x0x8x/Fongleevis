import fs from 'node:fs/promises';

// 移动端一次性验收：设置视口 → 导航 → 依次执行点击 → 截图 + 返回测量值
const url = process.argv[2];
const pref = process.argv[3] || 'v18_mob.png';
const W = Number(process.argv[4] || 390);
const H = Number(process.argv[5] || 844);
const act = process.argv[6] || 'rail';

const list = await (await fetch('http://127.0.0.1:9222/json/list')).json();
const page = list.find((t) => t.type === 'page');
if (!page) throw new Error('no page target');

const ws = new WebSocket(page.webSocketDebuggerUrl);
await new Promise((r, j) => { ws.onopen = r; ws.onerror = j; });

let seq = 0;
const pend = new Map();
const logs = [];
ws.onmessage = (e) => {
  const m = JSON.parse(e.data);
  if (m.id && pend.has(m.id)) {
    const p = pend.get(m.id); pend.delete(m.id);
    if (m.error) p.rej(new Error(JSON.stringify(m.error))); else p.res(m.result);
  } else if (m.method === 'Runtime.exceptionThrown') {
    logs.push('[exception] ' + (m.params.exceptionDetails.exception?.description || m.params.exceptionDetails.text));
  } else if (m.method === 'Runtime.consoleAPICalled' && m.params.type === 'error') {
    logs.push('[console.error] ' + m.params.args.map((a) => a.value ?? a.description ?? '').join(' '));
  }
};
const send = (method, params = {}) => new Promise((res, rej) => {
  const id = ++seq; pend.set(id, { res, rej }); ws.send(JSON.stringify({ id, method, params }));
});
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const ev = async (expr) => {
  const r = await send('Runtime.evaluate', { expression: expr, returnByValue: true, awaitPromise: true });
  if (r.exceptionDetails) {
    console.log('EVAL ERR: ' + (r.exceptionDetails.exception?.description || r.exceptionDetails.text));
    return undefined;
  }
  return r.result?.value;
};

await send('Page.enable');
await send('Runtime.enable');
await send('Emulation.setDeviceMetricsOverride', { width: W, height: H, deviceScaleFactor: 1, mobile: process.argv[7] === 'm' });
await send('Emulation.setTouchEmulationEnabled', { enabled: true, maxTouchPoints: 2 });
await send('Page.navigate', { url });
await sleep(6500);

const measure = `JSON.stringify({vw:innerWidth,mob:matchMedia('(max-width:920px)').matches,
 railX:Math.round(document.querySelector('.rail').getBoundingClientRect().left),
 railW:Math.round(document.querySelector('.rail').getBoundingClientRect().width),
 inspX:Math.round(document.querySelector('#inspect').getBoundingClientRect().left),
 inspW:Math.round(document.querySelector('#inspect').getBoundingClientRect().width),
 mask:document.querySelector('#drawerMask').classList.contains('on'),
 cls:document.querySelector('#main').className,
 stage:Math.round(document.querySelector('.stage').getBoundingClientRect().width),
 streamW:Math.round(document.querySelector('#stream').getBoundingClientRect().width),
 innerW:Math.round((document.querySelector('#stream .stream-inner')||{getBoundingClientRect:()=>({width:0})}).getBoundingClientRect().width),
 compW:Math.round(document.querySelector('#composer').getBoundingClientRect().width),
 docW:document.documentElement.scrollWidth,
 grid:getComputedStyle(document.querySelector('#main')).gridTemplateColumns,
 appW:Math.round(document.querySelector('.app').getBoundingClientRect().width),
 bodyW:Math.round(document.body.getBoundingClientRect().width)})`;

const out = {};
out.before = JSON.parse(await ev(measure));

if (act === 'rail' || act === 'both') {
  await ev(`document.querySelector('#btnRail').click()`);
  await sleep(450);
  out.railOpen = JSON.parse(await ev(measure));
  const shot = await send('Page.captureScreenshot', { format: 'png' });
  await fs.writeFile(`${pref.replace('.png', '_rail.png')}`, Buffer.from(shot.data, 'base64'));
}
if (act === 'inspect' || act === 'both') {
  await ev(`document.querySelector('#btnRail').click();document.querySelector('#btnInspect').click()`);
  await sleep(450);
  out.inspOpen = JSON.parse(await ev(measure));
  const shot = await send('Page.captureScreenshot', { format: 'png' });
  await fs.writeFile(`${pref.replace('.png', '_insp.png')}`, Buffer.from(shot.data, 'base64'));
}
if (act === 'mask') {
  await ev(`document.querySelector('#btnInspect').click()`);
  await sleep(300);
  await ev(`document.querySelector('#drawerMask').click()`);
  await sleep(400);
  out.afterMask = JSON.parse(await ev(measure));
}

if (act === 'diag') {
  out.diag = await ev(`(()=>{const vw=innerWidth;const bad=[];document.querySelectorAll('body *').forEach(el=>{const r=el.getBoundingClientRect();if(r.width>vw+2||r.right>vw+2){const cs=getComputedStyle(el);bad.push({sel:el.tagName.toLowerCase()+'.'+(el.className||'').toString().split(' ').filter(Boolean).slice(0,2).join('.'),w:Math.round(r.width),l:Math.round(r.left),r:Math.round(r.right),pos:cs.position});}});return JSON.stringify(bad.slice(0,25));})()`);
}

await send('Emulation.clearDeviceMetricsOverride');
if (logs.length) console.log('LOGS:\n' + logs.slice(0, 20).join('\n'));
console.log(JSON.stringify(out, null, 1));
ws.close();
