const url = process.argv[2];
const waitMs = Number(process.argv[3] || 6000);

const list = await (await fetch('http://127.0.0.1:9222/json/list')).json();
const page = list.find((t) => t.type === 'page');
const ws = new WebSocket(page.webSocketDebuggerUrl);
await new Promise((r, j) => { ws.onopen = r; ws.onerror = j; });

let seq = 0;
const pend = new Map();
const reqs = [];
const resps = [];

ws.onmessage = (e) => {
  const m = JSON.parse(e.data);
  if (m.id && pend.has(m.id)) { const p = pend.get(m.id); pend.delete(m.id); m.error ? p.rej(new Error(JSON.stringify(m.error))) : p.res(m.result); return; }
  if (m.method === 'Network.requestWillBeSent') {
    const r = m.params.request;
    if (r.method !== 'OPTIONS') reqs.push({ id: m.params.requestId, method: r.method, url: r.url, postData: r.postData, headers: r.headers });
  }
  if (m.method === 'Network.responseReceived') {
    resps.push({ id: m.params.requestId, status: m.params.response.status, ct: m.params.response.mimeType, url: m.params.response.url });
  }
  if (m.method === 'Network.loadingFailed') {
    resps.push({ id: m.params.requestId, status: 'FAILED', url: m.params.errorText });
  }
};

const send = (method, params = {}) => new Promise((res, rej) => { const id = ++seq; pend.set(id, { res, rej }); ws.send(JSON.stringify({ id, method, params })); });

await send('Network.enable');
await send('Page.enable');
await send('Page.navigate', { url });
await new Promise((r) => setTimeout(r, waitMs));

for (const q of reqs) {
  const rp = resps.find((x) => x.id === q.id);
  console.log(`${q.method} ${q.url}  -> ${rp ? rp.status : '?'}`);
  if (q.postData) console.log('   body: ' + String(q.postData).slice(0, 300));
  if (q.method === 'POST') console.log('   headers: ' + JSON.stringify(q.headers));
}
ws.close();
