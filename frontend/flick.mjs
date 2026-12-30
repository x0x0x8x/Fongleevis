// 频闪度量：node flick.mjs <url> <waitMs>  —— 统计树画布是否被整体重建、节点元素是否被替换
const url = process.argv[2];
const waitMs = Number(process.argv[3] || 20000);

const list = await (await fetch('http://127.0.0.1:9222/json/list')).json();
const page = list.find((t) => t.type === 'page');
if (!page) throw new Error('no page target');
const ws = new WebSocket(page.webSocketDebuggerUrl);
await new Promise((r, j) => { ws.onopen = r; ws.onerror = j; });

let seq = 0;
const pend = new Map();
ws.onmessage = (e) => {
  const m = JSON.parse(e.data);
  if (m.id && pend.has(m.id)) { const p = pend.get(m.id); pend.delete(m.id); m.error ? p.rej(new Error(JSON.stringify(m.error))) : p.res(m.result); }
};
const send = (method, params = {}) => new Promise((res, rej) => { const id = ++seq; pend.set(id, { res, rej }); ws.send(JSON.stringify({ id, method, params })); });
const evaluate = async (expression) => {
  const r = await send('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true });
  return r.result && r.result.value;
};

await send('Page.enable');
await send('Runtime.enable');
await send('Emulation.setDeviceMetricsOverride', { width: 1600, height: 1000, deviceScaleFactor: 1, mobile: false });
await send('Page.navigate', { url });
await new Promise((r) => setTimeout(r, 400));

// 安装观测：统计 .tg-nodes 子树的 childList 变更次数，并在树出现后锁住一个节点引用
await evaluate(`(() => {
  window.__stat = { nodesAdd: 0, nodesRem: 0, edgesAdd: 0, edgesRem: 0, otherAdd: 0, otherRem: 0, shellSwap: 0, attr: 0, text: 0 };
  window.__n1 = null; window.__n1Lost = 0; window.__svg0 = null;
  const obs = new MutationObserver((recs) => {
    recs.forEach((r) => {
      if (!r.target || !r.target.closest || !r.target.closest('#tgraph')) return;
      const s = window.__stat;
      if (r.type === 'attributes') { s.attr++; return; }
      if (r.type === 'characterData') { s.text++; return; }
      const t = r.target;
      const inNodes = t.classList && t.classList.contains('tg-nodes');
      const inEdges = t.classList && t.classList.contains('tg-edges');
      if (inNodes) { s.nodesAdd += r.addedNodes.length; s.nodesRem += r.removedNodes.length; }
      else if (inEdges) { s.edgesAdd += r.addedNodes.length; s.edgesRem += r.removedNodes.length; }
      else { s.otherAdd += r.addedNodes.length; s.otherRem += r.removedNodes.length;
        r.addedNodes.forEach((n) => { if (n.nodeType === 1 && n.classList && n.classList.contains('tgraph')) s.shellSwap++; });
      }
      r.removedNodes.forEach((n) => { if (n.nodeType === 1 && n.matches && n.matches('g.tg-node[data-id="1"]')) window.__n1Lost++; });
    });
  });
  obs.observe(document.body, { childList: true, subtree: true, attributes: true, characterData: true });
  const grab = setInterval(() => { const g = document.querySelector('.tg-node[data-id="1"]'); if (g) { window.__n1 = g; clearInterval(grab); } }, 100);
  return 1;
})()`);

await new Promise((r) => setTimeout(r, waitMs));

const out = await evaluate(`JSON.stringify({
  nodes: document.querySelectorAll('#tgraph .tg-node').length,
  edges: document.querySelectorAll('#tgraph path.tg-edge').length,
  stat: window.__stat,
  rootNodeReplaced: window.__n1Lost,
  rootNodeStillConnected: !!(window.__n1 && window.__n1.isConnected),
  zoom: (document.querySelector('#tgZoom') || {}).textContent,
  treeCount: (document.querySelector('#badgeTree') || {}).textContent
})`);
console.log(out);
ws.close();
