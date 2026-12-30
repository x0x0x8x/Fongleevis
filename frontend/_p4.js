/* =============================================================================
   会话 · 对话流 · 任务树 · 人在环
   ========================================================================== */

/* ------------------------------ 会话 ------------------------------ */
function sessionTitle(s) {
  return s.name || s.session_id || '未命名会话';
}
function renderRail() {
  const host = $('#railList');
  const kw = (S.filter || '').trim().toLowerCase();
  const list = S.sessions.filter((s) => {
    if (!kw) return true;
    return (String(sessionTitle(s)) + ' ' + (s.description || '') + ' ' + (s.tags || []).join(' ')).toLowerCase().includes(kw);
  });
  if (!list.length) {
    host.innerHTML = `<div class="rail-empty">${S.sessions.length ? '没有匹配的会话' : '尚无会话<br>点击上方新建'}</div>`;
    return;
  }
  const wrap = el('div', 'tl');
  list.forEach((s) => {
    const item = el('div', 'tl-item' + (s.session_id === S.sessionId ? ' on' : ''));
    const cnt = s.memory_count;
    item.innerHTML = `
      <div class="tl-name">${esc(sessionTitle(s))}</div>
      <div class="tl-sub">
        <span>${esc(relTime(s.updated_at ? Date.parse(s.updated_at) / 1000 : 0) || '·')}</span>
        ${typeof cnt === 'number' ? '<span class="sep"></span><span>' + cnt + ' 记忆</span>' : ''}
      </div>
      <button class="tl-del" title="删除会话">${icon('trash', 11)}</button>`;
    item.addEventListener('click', (e) => {
      if (e.target.closest('.tl-del')) return;
      openSession(s.session_id);
    });
    item.querySelector('.tl-del').addEventListener('click', (e) => {
      e.stopPropagation();
      confirmDialog('删除会话', `将删除「${sessionTitle(s)}」及其私有记忆与向量索引，此操作不可撤销。`,
        () => removeSession(s.session_id), true);
    });
    wrap.appendChild(item);
  });
  host.innerHTML = '';
  host.appendChild(wrap);
}

async function loadSessions(silent) {
  try {
    const d = await API.listSessions();
    const arr = Array.isArray(d) ? d : (d && (d.sessions || d.items)) || [];
    S.sessions = arr;
    renderRail();
    setStatus('ok', '已连接');
    return arr;
  } catch (e) {
    if (!silent) toast(e.message, 'err');
    setStatus(e.status === 401 ? 'warn' : 'bad', e.status === 401 ? '需鉴权' : '未连接');
    return [];
  }
}

async function newSession() {
  try {
    const now = new Date();
    const nm = `会话 ${pad2(now.getMonth() + 1)}-${pad2(now.getDate())} ${pad2(now.getHours())}:${pad2(now.getMinutes())}`;
    const d = await API.createSession({ name: nm });
    const id = (d && (d.session_id || d.id)) || '';
    if (!id) throw mkErr('后端未返回 session_id', 'bad_data');
    S.sessionId = id;
    localStorage.setItem(LS.session, id);
    S.tree = null;
    S.queue = [];
    S.msgCount = 0;
    S.workDir = '';
    S.toolCount = 0;
    paintHistory({ messages: [] });
    renderTree();
    renderQueue();
    syncCrumb();
    renderAll();
    await loadSessions(true);
    S.msgCount = 0;
    S.workDir = '';
    syncCrumb();
    renderAll();
    toast('会话已创建', 'ok');
  } catch (e) { toast(e.message, 'err'); }
}

async function getOrCreate(id) {
  const d = await API.getOrCreate({ session_id: id, name: `会话 ${id.slice(0, 6)}` });
  return (d && (d.session_id || d.id)) || id;
}

async function removeSession(id) {
  try {
    await API.deleteSession(id);
    if (S.sessionId === id) { S.sessionId = null; localStorage.removeItem(LS.session); S.tree = null; renderAll(); }
    await loadSessions(true);
    toast('会话已删除', 'ok');
  } catch (e) { toast(e.message, 'err'); }
}

function syncCrumb() {
  const meta = $('#crumbMeta');
  if (!meta) return;
  const bits = [];
  if (S.msgCount) bits.push(`${S.msgCount} 条消息`);
  if (S.workDir) bits.push(S.workDir);
  meta.textContent = bits.join(' · ');
}

async function openSession(id) {
  if (S.running) { toast('当前任务运行中，等待结束后再切换', 'err'); return; }
  S.sessionId = id;
  localStorage.setItem(LS.session, id);
  S.tree = null;
  S.queue = [];
  renderRail();
  renderTree();
  renderAll();
  try {
    const d = await API.getSession(id);
    paintHistory(d);
    S.msgCount = (d.messages || []).length;
    S.workDir = d.work_dir || '';
    syncCrumb();
  } catch (e) {
    if (e.status === 404) { toast('会话不存在，已重新建立', 'err'); }
    else toast(e.message, 'err');
  }
}

function paintHistory(d) {
  const stream = $('#stream');
  stream.innerHTML = '';
  const msgs = (d && d.messages) || [];
  if (!msgs.length) { renderVoid(); return; }
  const inner = el('div', 'stream-inner');
  stream.appendChild(inner);
  msgs.forEach((m) => {
    if (m.role === 'user') {
      inner.appendChild(buildUserEv(m.content || '', m.attachments, msgTs(m), m.id));
    } else if (m.role === 'assistant') {
      const t = buildTurnHost();
      if (m.id) t.dom.dataset.mid = m.id;
      t.stateEl.className = 'pill done';
      t.stateEl.textContent = '完成';
      t.timeEl.textContent = hhmmss(msgTs(m));
      if (m.thinking) {
        t.progHost.style.display = '';
        t.progList.innerHTML = splitProgress(m.thinking).map((ln) => progressLineHtml(ln)).join('');
        t.progHead.classList.remove('open');
        t.progList.classList.remove('open');
      }
      t.contentEl.innerHTML = md(m.content || '');
      if (m.stats) t.usageEl.innerHTML = usageHtml(m.stats);
      t.caret.remove();
      bindEvActs(t.dom, {
        text: () => m.content || '',
        mid: m.id,
        onDelete: m.id ? () => confirmDeleteRound(m.id) : null,
      });
      inner.appendChild(t.dom);
    }
  });
  scrollBottom(true);
}

/* ------------------------------ 消息渲染 ------------------------------ */
function renderVoid() {
  $('#stream').innerHTML = `
    <div class="void">
      <div class="void-mark">
        <svg viewBox="0 0 24 24">
          <path d="M12 21.4c-1.9-3.4-2.6-7.9-1.2-13.4 1.5 5.5 1.6 10 .4 13.4Z" fill="#ffe6bd"/>
          <path d="M12 21.4c-2.7-2.3-4.8-5.7-4.6-11.2 2.4 4.1 4 8.1 4.6 11.2Z" fill="#ffffff"/>
          <path d="M12 21.4c2.7-2.4 5-5.6 4.8-10.6-2.4 4-4 7.8-4.8 10.6Z" fill="#b07a44"/>
        </svg>
      </div>
      <h2 class="void-title">把长任务交给它，逐节点跑完</h2>
      <p class="void-desc">每个执行节点只带走自己那一步的上下文，失败在局部重试，不污染旁支。写一条目标即可开始。</p>
      <div class="void-chips">
        <button class="chip" data-say="/mock">跑一遍完整事件流</button>
        <button class="chip" data-say="/mock-tree">看任务树拆解</button>
        <button class="chip" data-say="梳理当前仓库的后端路由，输出一份接口清单">让它读一个仓库</button>
      </div>
    </div>`;
  $$('.void-chips .chip', $('#stream')).forEach((b) => b.addEventListener('click', () => {
    $('#input').value = b.dataset.say;
    syncComposer();
    $('#input').focus();
  }));
}

function ensureStream() {
  const stream = $('#stream');
  let inner = stream.querySelector('.stream-inner');
  if (!inner) {
    stream.innerHTML = '';
    inner = el('div', 'stream-inner');
    stream.appendChild(inner);
  }
  return inner;
}

function msgTs(m) {
  if (!m) return Date.now() / 1000;
  if (m.created_at) { const p = Date.parse(String(m.created_at).replace(' ', 'T')); if (isFinite(p)) return p / 1000; }
  if (m.timestamp != null) { const n = Number(m.timestamp); return n > 1e11 ? n / 1000 : n; }
  return Date.now() / 1000;
}

function buildUserEv(text, atts, ts, mid) {
  const ev = el('div', 'ev user');
  if (mid) ev.dataset.mid = mid;
  const now = hhmmss(ts != null ? ts : Date.now() / 1000);
  let body = '';
  if (atts && atts.length) {
    body += `<div style="display:flex;gap:7px;flex-wrap:wrap;margin-bottom:8px">` +
      atts.map((a) => `<span class="att" style="max-width:220px">${icon('copy', 11)}<span class="nm">${esc(a.name || '附件')}</span></span>`).join('') + `</div>`;
  }
  body += text ? `<div class="md">${md(text)}</div>` : '';
  ev.innerHTML = `<div class="ev-role">你<span class="t">${now}</span></div><div class="ev-body">${body}</div>`;
  bindEvActs(ev, {
    text: () => text || '',
    mid,
    onDelete: mid ? () => confirmDeleteRound(mid) : null,
  });
  return ev;
}

/* ---------- 消息级操作：复制 / 删除整轮问答 ---------- */
function copyPlain(t) {
  const s = String(t || '');
  const fallback = () => {
    const ta = document.createElement('textarea');
    ta.value = s;
    ta.style.cssText = 'position:fixed;left:-9999px;top:0;opacity:0';
    document.body.appendChild(ta);
    ta.select();
    try { document.execCommand('copy'); } finally { ta.remove(); }
  };
  if (navigator.clipboard && navigator.clipboard.writeText) {
    return navigator.clipboard.writeText(s).catch(fallback);
  }
  try { fallback(); return Promise.resolve(); } catch (e) { return Promise.reject(e); }
}

function bindEvActs(ev, opts) {
  const role = ev.querySelector('.ev-role');
  if (!role || role.querySelector('.ev-acts')) return;
  const acts = el('div', 'ev-acts');
  const cp = el('button', '', '复制');
  cp.dataset.act = 'copy';
  cp.title = '复制这段文本';
  cp.addEventListener('click', (e) => {
    e.stopPropagation();
    const t = opts.text ? opts.text() : '';
    if (!String(t).trim()) { toast('没有可复制的文本', 'warn'); return; }
    copyPlain(t).then(() => toast('已复制', 'ok')).catch(() => toast('复制失败，请手动选中文本', 'err'));
  });
  acts.appendChild(cp);
  if (opts.mid && opts.onDelete) {
    const del = el('button', '', '删除');
    del.dataset.act = 'del';
    del.title = '删除这一轮问答（提问 + 回复）及该轮记忆';
    del.addEventListener('click', (e) => { e.stopPropagation(); opts.onDelete(); });
    acts.appendChild(del);
  }
  role.appendChild(acts);
}

/* 删除按钮走会话的成对删除接口：传消息 id，后端按 task_id 定位整轮
   （该轮全部消息 + 该轮事件/记忆），不会波及其它轮次。 */
function confirmDeleteRound(mid) {
  confirmDialog(
    '删除这一轮问答',
    '将删除这条消息所属的一轮对话（用户提问 + 助手回复）以及该轮写入的记忆与事件，并重建索引。同一会话的其它轮次不受影响；此操作不可撤销。',
    async () => {
      try {
        const d = await API.deleteSessionMemory(S.sessionId, mid);
        const nm = (d && d.deleted_message_ids) || [];
        toast(`已删除该轮：消息 ${nm.length} 条 · 事件 ${(d && d.deleted_events) || 0} · 记忆 ${(d && d.deleted_memories) || 0}`, 'ok');
        await openSession(S.sessionId);
      } catch (e) { toast(e.message, 'err'); }
    },
    true,
  );
}

function buildTurnHost() {
  const dom = el('div', 'ev assistant');
  dom.innerHTML = `
    <div class="ev-role">Fongleevis<span class="pill run" data-state>运行中</span><span class="t" data-time></span></div>
    <div class="ev-body">
      <div class="progress" data-prog style="display:none">
        <div class="prog-head" data-proghead>
          <span class="chev">${icon('chev', 10)}</span>
          <span data-progcur>准备中</span>
          <span class="prog-bar"><i data-progbar style="transform:scaleX(0)"></i></span>
          <span data-progpct style="font-variant-numeric:tabular-nums"></span>
        </div>
        <div class="prog-list" data-proglist></div>
      </div>
      <div class="md" data-content></div>
      <div class="usage" data-usage style="display:none"></div>
    </div>`;
  const contentEl = dom.querySelector('[data-content]');
  const caret = el('span', 'caret');
  contentEl.appendChild(caret);
  const progHost = dom.querySelector('[data-prog]');
  const progList = dom.querySelector('[data-proglist]');
  const progHead = dom.querySelector('[data-proghead]');
  progHead.addEventListener('click', () => {
    progHead.classList.toggle('open');
    progList.classList.toggle('open');
  });
  const t = {
    dom, contentEl, caret, progHost, progList, progHead,
    progCur: dom.querySelector('[data-progcur]'),
    progBar: dom.querySelector('[data-progbar]'),
    progPct: dom.querySelector('[data-progpct]'),
    usageEl: dom.querySelector('[data-usage]'),
    stateEl: dom.querySelector('[data-state]'),
    timeEl: dom.querySelector('[data-time]'),
    text: '', tools: 0, deliveries: 0, percent: null,
    raf: 0, dirty: false,
  };
  t.timeEl.textContent = hhmmss(Date.now() / 1000);
  ensureStream().appendChild(dom);
  scrollBottom();
  return t;
}

function setTurnState(t, state, label) {
  t.stateEl.className = 'pill ' + (state === 'done' ? 'done' : state === 'err' ? 'err' : 'run');
  t.stateEl.textContent = label;
  if (state === 'done' || state === 'err') t.caret.remove();
}

/* 中途产物（deliverable / chitchat / 普通助手消息）收尾：
   同一 message_id 的 running → done 由事件就地更新；后端未补发 done 的，
   在轮次结束时把仍在「进行中」的徽标结掉，避免永久挂着运行态。 */
function sealInterims(t, label) {
  if (!t.interims) return;
  const txt = label || '已交付';
  const cls = label === '已中断' ? 'err' : 'done';
  t.interims.forEach((dv) => {
    const p = dv.querySelector('.pill.run');
    if (!p) return;
    p.className = 'pill ' + cls;
    p.textContent = txt;
  });
}

function scheduleRender(t) {
  if (t.dirty) return;
  t.dirty = true;
  t.raf = requestAnimationFrame(() => {
    t.dirty = false;
    t.contentEl.innerHTML = md(t.text);
    t.contentEl.appendChild(t.caret);
    scrollBottom();
  });
}

function usageHtml(u) {
  if (!u) return '';
  const sec = u.total_time != null ? Number(u.total_time) : 0;
  const calls = u.call_count != null ? Number(u.call_count) : (u.llm_call_count || 0);
  return `
    <div class="u">${icon('info', 11)}<b>${calls} 次调用</b></div>
    <div class="u">${icon('refresh', 11)}<b>${sec.toFixed(1)}s</b></div>`;
}

function scrollBottom(force) {
  const s = $('#stream');
  if (!s) return;
  const near = s.scrollHeight - s.scrollTop - s.clientHeight < 160;
  if (force || near) s.scrollTop = s.scrollHeight;
}

/* ------------------------------ 进度行解析 ------------------------------ */
function splitProgress(text) {
  return String(text || '').split('\n').map((l) => l.trim()).filter(Boolean);
}

function classifyLine(line) {
  const t = String(line || '').trim();
  const tool = /^toolcal\[([^\]]+)\]\[([\s\S]*)\]$/.exec(t);
  if (tool) return { kind: 'tool', tool: tool[1].trim(), args: tool[2].trim(), text: '' };
  const cut = (p) => t.replace(p, '').trim();
  if (/^开始执行[:：]/.test(t)) return { kind: 'run', text: cut(/^开始执行[:：]/) };
  if (/^当前任务[:：]/.test(t)) return { kind: 'run', text: cut(/^当前任务[:：]/) };
  if (/^完成任务[:：]/.test(t)) return { kind: 'done', text: cut(/^完成任务[:：]/) };
  if (/^执行失败[:：]/.test(t) || /失败/.test(t)) return { kind: 'err', text: t };
  if (/安全校验/.test(t)) return { kind: 'warn', text: t };
  if (/^验收结果[:：]/.test(t)) return { kind: 'done', text: cut(/^验收结果[:：]/) };
  if (/完成任务|已跳过|完成$/.test(t)) return { kind: 'done', text: t };
  return { kind: 'info', text: t };
}

function progressLineHtml(line) {
  const c = classifyLine(line);
  if (c.kind === 'tool') {
    return `<div class="toolcard">
      <div class="toolcard-h">${icon('chev', 10)}<b>${esc(c.tool)}</b></div>
      <div class="toolcard-b" data-args>${esc(c.args || '（无参数）')}</div>
      <div class="toolcard-more" data-more>展开参数</div>
    </div>`;
  }
  const cls = c.kind === 'run' ? 's-run' : c.kind === 'done' ? 's-done' : c.kind === 'err' ? 's-err' : c.kind === 'warn' ? 's-warn' : '';
  const long = (c.text || '').length > 120;
  return `<div class="prog-line ${cls}${long ? ' clip' : ''}"><span class="mk"></span><span class="tx">${esc(c.text || '')}</span>${long ? '<span class="more">展开</span>' : ''}</div>`;
}

function bindProgressNode(root) {
  $$('[data-more]', root).forEach((m) => {
    m.addEventListener('click', () => {
      const b = m.previousElementSibling;
      if (!b) return;
      b.classList.toggle('open');
      m.textContent = b.classList.contains('open') ? '收起参数' : '展开参数';
    });
  });
  $$('.prog-line.clip .more', root).forEach((m) => {
    m.addEventListener('click', () => {
      const line = m.parentElement;
      line.classList.toggle('clip');
      m.textContent = line.classList.contains('clip') ? '展开' : '收起';
    });
  });
}

function pushProgress(t, text, percent) {
  const lines = splitProgress(text);
  if (!lines.length) return;
  t.progHost.style.display = '';
  const near = t.progList.scrollHeight - t.progList.scrollTop - t.progList.clientHeight < 40;
  lines.forEach((ln) => {
    const c = classifyLine(ln);
    const box = el('div');
    box.innerHTML = progressLineHtml(ln);
    const node = box.firstElementChild;
    t.progList.appendChild(node);
    bindProgressNode(node);
    if (c.kind === 'tool') { t.tools++; S.toolCount = (S.toolCount || 0) + 1; }
    if (c.kind === 'run') { t.progCur.textContent = c.text || '执行中'; }
    if (c.kind === 'err') { t.progCur.textContent = (c.text || '执行失败').slice(0, 60); }
  });
  while (t.progList.children.length > 240) t.progList.firstElementChild.remove();
  if (near) t.progList.scrollTop = t.progList.scrollHeight;
  if (typeof percent === 'number' && isFinite(percent)) setPercent(t, percent);
  scrollBottom();
}

function setPercent(t, p) {
  let v = Number(p);
  if (!isFinite(v)) return;
  if (v <= 1) v = v * 100;
  v = Math.max(0, Math.min(100, v));
  t.percent = v;
  treeState().percent = v;
  t.progBar.style.transform = `scaleX(${(v / 100).toFixed(3)})`;
  t.progPct.textContent = `${v.toFixed(0)}%`;
  $('#rtPercent').textContent = `${v.toFixed(0)}%`;
}

/* ------------------------------ 任务树 ------------------------------ */
function treeState() {
  if (!S.tree) {
    S.tree = {
      groups: {}, status: {}, cur: {}, curId: null, depth: 0, maxDepth: 0, percent: null,
      curTask: '', parentTask: '', order: [], parentOf: {},
    };
  }
  return S.tree;
}

function normTree(data) {
  let d = data;
  if (typeof d === 'string') { try { d = JSON.parse(d); } catch (_) { return false; } }
  if (!d || typeof d !== 'object') return false;
  const st = treeState();
  const pid = String(d.parent_id == null ? 0 : d.parent_id);
  const list = Array.isArray(d.task_list) ? d.task_list : (Array.isArray(d.tasks) ? d.tasks : null);
  if (list) {
    const rev = d.plan_revision == null ? 0 : Number(d.plan_revision);
    if (!st.rev) st.rev = {};
    if (!st.order) st.order = {};
    const prev = st.rev[pid];
    if (prev != null && rev > prev) {
      // 该层被重规划：旧节点状态作废，按新列表重建
      (st.groups[pid] || []).forEach((t) => { delete st.status[String(t.id)]; });
      st.cur[pid] = null;
    }
    st.groups[pid] = list;
    st.rev[pid] = Math.max(prev == null ? rev : prev, rev);
    const ids = list.map((t) => String(t.id));
    st.order[pid] = ids;
    /* §4.2：维护 id → {parent_id, description}，供详情弹窗沿 parent_id 向上重建祖先链 */
    if (!st.parentOf) st.parentOf = {};
    list.forEach((t) => {
      st.parentOf[String(t.id)] = { p: pid, d: String(t.description || '') };
    });
    if (d.cur_id != null) {
      const k = ids.indexOf(String(d.cur_id));
      if (k > 0) ids.slice(0, k).forEach((id) => { st.status[id] = 'done'; });
    }
    if (d.subtasks_done === true || d.cur_id == null) {
      // 本层子任务全部结束（进入汇总）
      ids.forEach((id) => { if (st.status[id] !== 'failed') st.status[id] = 'done'; });
      st.cur[pid] = null;
    }
  }
  if (d.cur_id != null) { st.curId = String(d.cur_id); st.cur[pid] = String(d.cur_id); st.status[String(d.cur_id)] = 'running'; }
  if (d.depth != null) { st.depth = Number(d.depth); st.maxDepth = Math.max(Number(st.maxDepth || 0), Number(d.depth) || 0); }
  if (d.cur_task) st.curTask = String(d.cur_task);
  if (d.parent_task) st.parentTask = String(d.parent_task);
  return true;
}

/* 任务节点状态只由 tree 快照按 id 推导（协议 §4.2：以 id 为主键，不按文本匹配） */
function taskStatusOf(task, curId, st) {
  const own = st.status[String(task.id)];
  if (own) return own;
  if (curId == null) return 'pending';
  const cur = Number(curId);
  const id = Number(task.id);
  if (!isFinite(cur) || !isFinite(id)) return 'pending';
  if (id < cur) return 'done';
  if (id === cur) return 'running';
  return 'pending';
}

/* 沿 parent_id 向上重建祖先链（§4.2：TreeState 不携带祖先链，前端自建映射） */
function ancestorsOf(id) {
  const st = S.tree;
  const map = (st && st.parentOf) || {};
  const out = [];
  let cur = String(id);
  const seen = {};
  for (let i = 0; i < 64; i++) {
    const rec = map[cur];
    if (!rec || rec.p == null || String(rec.p) === '0') break;
    const pid = String(rec.p);
    if (seen[pid]) break;
    seen[pid] = 1;
    const prec = map[pid];
    out.unshift({ id: pid, desc: prec && prec.d ? prec.d : '' });
    cur = pid;
  }
  return out;
}

function collectNodes() {
  const st = S.tree;
  if (!st) return [];
  const out = [];
  const walk = (pid, depth) => {
    const list = st.groups[pid] || [];
    const curId = st.cur ? st.cur[pid] : null;
    list.forEach((task, idx) => {
      const status = taskStatusOf(task, curId, st);
      const node = {
        id: String(task.id),
        desc: String(task.description || ''),
        output: String(task.output_type || ''),
        status,
        depth,
        ancestors: ancestorsOf(task.id),
        last: idx === list.length - 1,
      };
      out.push(node);
      if (st.groups[String(task.id)]) walk(String(task.id), depth + 1);
    });
  };
  walk('0', 0);
  return out;
}

function renderTree() {
  const st = S.tree;
  const nodes = collectNodes();
  $('#badgeTree').textContent = String(nodes.length);
  const host = $('#treeRoot');
  if (!nodes.length) {
    host.innerHTML = `<div class="empty-mini">尚未产生任务树<br><span style="color:var(--dim-3)">发起一条任务后，这里会按层展开执行节点</span></div>`;
    $('#rtStage').textContent = '未开始';
    $('#rtDepth').textContent = 'L1';
    $('#rtPercent').textContent = '0%';
    $('#rtTools').textContent = '0';
    S.tg = null;
    return;
  }
  if (S.treeMode === 'graph') scheduleGraph();
  else renderTreeList(nodes);
  $('#rtStage').textContent = st.curTask ? st.curTask.slice(0, 26) : '未开始';
  $('#rtDepth').textContent = 'L' + (st.depth || 1);
  $('#rtPercent').textContent = `${Number(st.percent != null ? st.percent : 0).toFixed(0)}%`;
  $('#rtTools').textContent = String(S.toolCount || 0);
}

/* ---------- 简约：紧凑列表 ---------- */
function renderTreeList(nodes) {
  const wrap = el('div', 'tree-wrap');
  nodes.forEach((n) => {
    const row = el('div', 'tree-row' + (n.last ? ' last' : ''));
    row.style.paddingLeft = (n.depth * 20) + 'px';
    row.innerHTML = `
      ${n.depth > 0 ? '<span class="elbow"></span>' : ''}
      <div class="tnode ${n.status}" data-id="${esc(n.id)}">
        <span class="st"></span>
        <span class="tx">${esc(n.desc)}</span>
        <span class="ot ${/交付/.test(n.output) ? 'deliver' : ''}">${esc(n.output || '任务')}</span>
      </div>`;
    row.querySelector('.tnode').addEventListener('click', () => showTaskDetail(n));
    wrap.appendChild(row);
  });
  const host = $('#treeRoot');
  host.innerHTML = '';
  host.appendChild(wrap);
}

/* ---------- 图谱：SVG 动画任务树 ---------- */
const TG = { bw: 148, bh: 34, gapX: 32, gapY: 12, padX: 14, padY: 12 };

function treeModel() {
  const st = S.tree;
  if (!st) return [];
  const build = (pid, depth) => {
    const list = st.groups[pid] || [];
    const curId = st.cur ? st.cur[pid] : null;
    return list.map((t) => ({
      id: String(t.id),
      desc: String(t.description || ''),
      output: String(t.output_type || ''),
      status: taskStatusOf(t, curId, st),
      depth,
      children: build(String(t.id), depth + 1),
    }));
  };
  return build('0', 0);
}

function layoutTree(roots) {
  const out = [];
  const edges = [];
  let cursor = 0;
  const rowH = TG.bh + TG.gapY;
  const place = (n, depth, parent) => {
    n.depth = depth;
    if (n.children.length) {
      const ys = n.children.map((c) => place(c, depth + 1, n));
      n.y = (Math.min.apply(null, ys) + Math.max.apply(null, ys)) / 2;
    } else {
      n.y = cursor * rowH;
      cursor += 1;
    }
    n.x = TG.padX + depth * (TG.bw + TG.gapX);
    out.push(n);
    if (parent) edges.push({ from: parent, to: n });
    return n.y;
  };
  roots.forEach((r) => place(r, 0, null));
  return { nodes: out, edges, width: cursor };
}

function tgPath(a, b) {
  const x1 = a.x + TG.bw;
  const y1 = a.y + TG.bh / 2;
  const x2 = b.x;
  const y2 = b.y + TG.bh / 2;
  const mx = (x1 + x2) / 2;
  return `M${x1},${y1} C${mx},${y1} ${mx},${y2} ${x2},${y2}`;
}

function tgClip(s, n) {
  s = String(s || '');
  return s.length > n ? s.slice(0, n) + '…' : s;
}

let tgObs = null;
let tgRaf = 0;
let tgFitPending = false;

function tgNoAnim() { return /(?:^|[?&])noanim=1/.test(location.search); }

function scheduleGraph() {
  if (tgRaf) return;
  tgRaf = requestAnimationFrame(() => {
    tgRaf = 0;
    if (S.treeMode !== 'graph' || !S.tree) return;
    renderTreeGraph(collectNodes());
  });
}

function tgZoomLabel(svg) {
  const lab = document.getElementById('tgZoom');
  if (!lab || !S.tg) return;
  lab.textContent = Math.round(((svg.clientWidth || 360) / S.tg.vb.w) * 100) + '%';
}

function tgApply(svg, v) {
  if (!svg || !S.tg) return;
  S.tg.vb = v;
  svg.setAttribute('viewBox', `${v.x} ${v.y} ${v.w} ${v.h}`);
  tgZoomLabel(svg);
}

function tgScale(svg) {
  return (svg.clientWidth || 360) / ((S.tg && S.tg.vb.w) || 1);
}

// 以容器内某个百分比位置为锚点缩放（不改变内容坐标系，只改可视窗口大小）
function tgZoomTo(svg, s, fx, fy) {
  if (!S.tg) return;
  s = Math.min(3, Math.max(0.3, s));
  const v = S.tg.vb;
  const cw = svg.clientWidth || 360;
  const ch = svg.clientHeight || 300;
  const ax = fx == null ? 0.5 : fx;
  const ay = fy == null ? 0.5 : fy;
  const px = v.x + ax * v.w;
  const py = v.y + ay * v.h;
  const nw = cw / s;
  const nh = ch / s;
  tgApply(svg, { x: px - ax * nw, y: py - ay * nh, w: nw, h: nh });
}

function tgUnitView(svg, base) {
  // 1:1 视窗：窗口尺寸 = 容器像素尺寸，锚定内容左上
  const cw = svg.clientWidth || 360;
  const ch = svg.clientHeight || 300;
  return { x: base.x, y: base.y, w: cw, h: ch };
}

function tgFitAll(svg, base) {
  if (S.tg) S.tg.userZoom = true;
  const cw = svg.clientWidth || 360;
  const ch = svg.clientHeight || 300;
  const s = Math.min(1, cw / base.w, ch / base.h);
  tgZoomTo(svg, s, 0, 0);
  const v = S.tg.vb;
  tgApply(svg, { x: base.x, y: base.y, w: v.w, h: v.h });
}

function tgPanTo(svg, tx, ty, animate) {
  if (!S.tg) return;
  const v = S.tg.vb;
  if (!animate || tgNoAnim()) {
    tgApply(svg, { x: tx, y: ty, w: v.w, h: v.h });
    return;
  }
  const sx = v.x, sy = v.y, t0 = performance.now(), dur = 240;
  if (S.tg.pan) cancelAnimationFrame(S.tg.pan);
  const step = (t) => {
    const k = Math.min(1, (t - t0) / dur);
    const e = 1 - Math.pow(1 - k, 3);
    tgApply(svg, { x: sx + (tx - sx) * e, y: sy + (ty - sy) * e, w: v.w, h: v.h });
    S.tg.pan = k < 1 ? requestAnimationFrame(step) : 0;
  };
  S.tg.pan = requestAnimationFrame(step);
}

function tgCenterOn(svg, node, animate) {
  if (!S.tg || !node) return;
  const v = S.tg.vb;
  tgPanTo(svg, node.x + TG.bw / 2 - v.w / 2, node.y + TG.bh / 2 - v.h / 2, animate);
}

// 跟随当前执行节点：只在它快要跑出视口时平移，避免每帧抖动
function tgFollow(svg, model) {
  if (!S.tg || !S.tg.follow) return;
  const run = model.nodes.filter((n) => n.status === 'running').sort((a, b) => b.depth - a.depth)[0];
  if (!run) return;
  const v = S.tg.vb, m = 30;
  const inside = run.x > v.x + m && run.x + TG.bw < v.x + v.w - m
    && run.y > v.y + m && run.y + TG.bh < v.y + v.h - m;
  if (inside) return;
  tgCenterOn(svg, run, true);
}

function tgSetFollow(box, on) {
  if (S.tg) S.tg.follow = !!on;
  const btn = box && box.querySelector('[data-tg="follow"]');
  if (btn) btn.classList.toggle('on', !!on);
}

const TGN = 'http://www.w3.org/2000/svg';

function tgNodeMarkup(n, enter) {
  const ring = n.status === 'running'
    ? `<rect class="tg-ring" x="-4" y="-4" width="${TG.bw + 8}" height="${TG.bh + 8}" rx="11"></rect>` : '';
  return `<g class="tg-node ${n.status}${enter ? ' tg-enter' : ''}" data-id="${esc(n.id)}">
        <rect class="tg-box" x="0" y="0" width="${TG.bw}" height="${TG.bh}" rx="7"></rect>
        ${ring}
        <circle class="tg-dot" cx="12" cy="${TG.bh / 2}" r="3"></circle>
        <text class="tg-id" x="20" y="${TG.bh / 2 + 3}">#${esc(n.id)}</text>
        <text class="tg-tx" x="38" y="${TG.bh / 2 + 3}">${esc(tgClip(n.desc, 10))}</text>
      </g>`;
}

// 增量重绘：只改位置/状态/文本，只增删差集，不整体重建 DOM（消除频闪）
function tgPatch(box, svg, model, base, nodes, ids) {
  const nodesG = svg.querySelector('.tg-nodes');
  const edgesG = svg.querySelector('.tg-edges');
  if (!nodesG || !edgesG) return false;

  const stale = new Map();
  nodesG.querySelectorAll('.tg-node').forEach((g) => stale.set(g.dataset.id, g));

  model.nodes.forEach((n) => {
    let g = stale.get(n.id);
    if (g) {
      stale.delete(n.id);
      const wrap = g.parentElement;
      const tf = `translate(${n.x},${n.y})`;
      if (wrap.getAttribute('transform') !== tf) wrap.setAttribute('transform', tf);
      const cls = `tg-node ${n.status}`;
      if (g.getAttribute('class') !== cls) g.setAttribute('class', cls);
      const tx = g.querySelector('.tg-tx');
      const label = tgClip(n.desc, 10);
      if (tx && tx.textContent !== label) tx.textContent = label;
      const ring = g.querySelector('.tg-ring');
      if (n.status === 'running' && !ring) {
        const r = document.createElementNS(TGN, 'rect');
        r.setAttribute('class', 'tg-ring');
        r.setAttribute('x', '-4'); r.setAttribute('y', '-4');
        r.setAttribute('width', String(TG.bw + 8)); r.setAttribute('height', String(TG.bh + 8));
        r.setAttribute('rx', '11');
        const b = g.querySelector('.tg-box');
        g.insertBefore(r, b ? b.nextSibling : g.firstChild);
      } else if (n.status !== 'running' && ring) {
        ring.remove();
      }
    } else {
      const wrap = document.createElementNS(TGN, 'g');
      wrap.setAttribute('transform', `translate(${n.x},${n.y})`);
      wrap.innerHTML = tgNodeMarkup(n, !tgNoAnim());
      nodesG.appendChild(wrap);
    }
  });
  stale.forEach((g) => { const w = g.parentElement; if (w && w.parentElement === nodesG) w.remove(); });

  const alive = new Map();
  edgesG.querySelectorAll('path.tg-edge').forEach((p) => alive.set(p.dataset.key || '', p));
  model.edges.forEach((e) => {
    const key = e.from.id + '>' + e.to.id;
    const cls = 'tg-edge ' + (e.to.status === 'running' ? 'running' : e.to.status === 'done' ? 'done' : '');
    const d = tgPath(e.from, e.to);
    let p = alive.get(key);
    if (p) {
      alive.delete(key);
      if (p.getAttribute('d') !== d) p.setAttribute('d', d);
      if (p.getAttribute('class') !== cls) p.setAttribute('class', cls);
    } else {
      p = document.createElementNS(TGN, 'path');
      p.setAttribute('class', cls);
      p.setAttribute('d', d);
      p.dataset.key = key;
      p.dataset.from = e.from.id;
      p.dataset.to = e.to.id;
      edgesG.appendChild(p);
    }
  });
  alive.forEach((p) => p.remove());

  S.tg.ids = ids;
  S.tg.base = base;
  S.tg.byId = new Map(nodes.map((n) => [n.id, n]));

  if (tgFitPending) {
    const cw = svg.clientWidth || 360, ch = svg.clientHeight || 300;
    if (base.w > cw + 2 || base.h > ch + 2) { tgFitPending = false; tgSetFollow(box, false); tgFitAll(svg, base); }
    else tgFitPending = false;
  } else if (S.tg.follow) {
    tgFollow(svg, model);
  }
  tgZoomLabel(svg);
  return true;
}

function renderTreeGraph(nodes) {
  const host = $('#treeRoot');
  const model = layoutTree(treeModel());
  const W = model.nodes.reduce((m, n) => Math.max(m, n.x + TG.bw), 0) + TG.padX;
  const H = model.nodes.reduce((m, n) => Math.max(m, n.y + TG.bh), 0) + TG.padY;
  const base = { x: -4, y: -4, w: W + 8, h: H + 8 };
  const ids = nodes.map((n) => n.id).join(',');
  const prev = S.tg;
  const sameShape = !!(prev && prev.ids === ids && $('#tgraph'));
  const fresh = !sameShape;

  // 已有画布：走增量重绘，不重建 DOM（避免高频 tree 事件造成的频闪）
  const aliveBox = $('#tgraph');
  if (aliveBox && S.tg && aliveBox.querySelector('svg')) {
    if (tgPatch(aliveBox, aliveBox.querySelector('svg'), model, base, nodes, ids)) return;
  }

  const edgeSvg = model.edges.map((e, i) => {
    const stCls = e.to.status === 'running' ? 'running' : e.to.status === 'done' ? 'done' : '';
    const animCls = fresh && stCls !== 'running' ? ' tg-edge-in' : '';
    const style = fresh ? ` style="animation-delay:${60 + i * 45}ms"` : '';
    return `<path class="tg-edge ${stCls}${animCls}" data-to="${esc(e.to.id)}" d="${tgPath(e.from, e.to)}"${style}></path>`;
  }).join('');

  const nodeSvg = model.nodes.map((n, i) => {
    const delay = fresh ? ` style="animation-delay:${Math.min(560, n.depth * 110 + (i % 3) * 26)}ms"` : '';
    const ring = n.status === 'running'
      ? `<rect class="tg-ring" x="-4" y="-4" width="${TG.bw + 8}" height="${TG.bh + 8}" rx="11"></rect>` : '';
    return `<g transform="translate(${n.x},${n.y})">
      <g class="tg-node ${n.status}${fresh ? ' tg-enter' : ''}" data-id="${esc(n.id)}"${delay}>
        <rect class="tg-box" x="0" y="0" width="${TG.bw}" height="${TG.bh}" rx="7"></rect>
        ${ring}
        <circle class="tg-dot" cx="12" cy="${TG.bh / 2}" r="3"></circle>
        <text class="tg-id" x="20" y="${TG.bh / 2 + 3}">#${esc(n.id)}</text>
        <text class="tg-tx" x="38" y="${TG.bh / 2 + 3}">${esc(tgClip(n.desc, 10))}</text>
      </g>
    </g>`;
  }).join('');

  const followOn = prev ? prev.follow !== false : true;
  const keepScale = prev && prev.userZoom ? Math.min(3, Math.max(0.3, tgScale($('#tgraph svg') || { clientWidth: 360 }))) : null;

  host.innerHTML = `<div class="tgraph" id="tgraph" title="滚轮缩放 · 拖拽平移 · 双击回到 1:1">
      <svg viewBox="${base.x} ${base.y} ${base.w} ${base.h}" preserveAspectRatio="xMinYMin meet">
        <g class="tg-edges">${edgeSvg}</g>
        <g class="tg-nodes">${nodeSvg}</g>
      </svg>
      <div class="tg-hud">
        <span class="tg-z" id="tgZoom">100%</span>
        <button class="tg-hb" data-tg="all" title="全览整棵树">全览</button>
        <button class="tg-hb" data-tg="reset" title="回到 1:1 并跟随当前节点">复位</button>
        <button class="tg-hb${followOn ? ' on' : ''}" data-tg="follow" title="跟随当前执行节点">跟随</button>
      </div>
      <div class="tg-legend">
        <span><b style="background:var(--ok)"></b>完成</span>
        <span><b style="background:var(--gold)"></b>执行中</span>
        <span><b style="background:var(--dim-3)"></b>待执行</span>
        <span><b style="background:var(--danger)"></b>失败</span>
      </div>
    </div>`;

  const box = $('#tgraph');
  const svg = box.querySelector('svg');
  S.tg = { ids, vb: Object.assign({}, base), base, follow: followOn, pan: 0, userZoom: !!(prev && prev.userZoom), byId: new Map(nodes.map((n) => [n.id, n])) };

  if (sameShape && prev) {
    tgApply(svg, prev.vb);            // 结构没变：视口不动
  } else if (keepScale) {
    tgZoomTo(svg, keepScale, 0.5, 0.5);
  } else if (tgFitPending && (base.w > (svg.clientWidth || 360) + 2 || base.h > (svg.clientHeight || 300) + 2)) {
    tgFitPending = false;
    tgFitAll(svg, base);                  // 收尾：整棵树超出画布时给一次全览
  } else {
    tgFitPending = false;
    tgApply(svg, tgUnitView(svg, base));  // 首次或结构变化：回到 1:1 左上角
  }

  if (!box.dataset.bound) {
    box.dataset.bound = '1';
    box.addEventListener('click', (ev) => {
      const g = ev.target.closest && ev.target.closest('.tg-node');
      if (!g) return;
      ev.stopPropagation();
      const hit = S.tg && S.tg.byId && S.tg.byId.get(g.dataset.id);
      if (hit) showTaskDetail(hit);
    });
  }

  box.addEventListener('wheel', (e) => {
    e.preventDefault();
    const r = svg.getBoundingClientRect();
    tgSetFollow(box, false);
    S.tg.userZoom = true;
    tgZoomTo(svg, tgScale(svg) * (e.deltaY > 0 ? 0.88 : 1.14),
      (e.clientX - r.left) / r.width, (e.clientY - r.top) / r.height);
  }, { passive: false });

  let drag = null;
  box.addEventListener('pointerdown', (e) => {
    if (e.button !== 0 || (e.target.closest && e.target.closest('.tg-hud'))) return;
    tgSetFollow(box, false);
    S.tg.userZoom = true;
    drag = { x: e.clientX, y: e.clientY, vx: S.tg.vb.x, vy: S.tg.vb.y };
    box.classList.add('grabbing');
  });
  box.addEventListener('pointermove', (e) => {
    if (!drag) return;
    const r = svg.getBoundingClientRect();
    const v = S.tg.vb;
    tgApply(svg, {
      x: drag.vx - (e.clientX - drag.x) * (v.w / r.width),
      y: drag.vy - (e.clientY - drag.y) * (v.h / r.height),
      w: v.w, h: v.h,
    });
  });
  const endDrag = () => { drag = null; box.classList.remove('grabbing'); };
  box.addEventListener('pointerup', endDrag);
  box.addEventListener('pointerleave', endDrag);

  box.addEventListener('dblclick', (e) => {
    if (e.target.closest && e.target.closest('.tg-hud')) return;
    tgSetFollow(box, true);
    S.tg.userZoom = false;
    tgApply(svg, tgUnitView(svg, base));
    tgFollow(svg, model);
  });

  box.querySelectorAll('.tg-hb').forEach((b) => {
    b.addEventListener('click', (ev) => {
      ev.stopPropagation();
      const act = b.dataset.tg;
      if (act === 'all') {
        tgSetFollow(box, false);
        S.tg.userZoom = true;
        tgFitAll(svg, base);
      } else if (act === 'reset') {
        tgSetFollow(box, true);
        S.tg.userZoom = false;
        tgApply(svg, tgUnitView(svg, base));
        tgFollow(svg, model);
      } else {
        tgSetFollow(box, !S.tg.follow);
        if (S.tg.follow) tgFollow(svg, model);
      }
    });
  });

  tgFollow(svg, model);
  requestAnimationFrame(() => {
    if (!S.tg || !$('#tgraph') || S.tg.userZoom) return;
    tgApply(svg, tgUnitView(svg, base));
    tgFollow(svg, model);
  });
  if (tgObs) { try { tgObs.disconnect(); } catch (_) { } }
  tgObs = new ResizeObserver(() => {
    if (!S.tg || !$('#tgraph')) return;
    const cw = svg.clientWidth || 360;
    const ch = svg.clientHeight || 300;
    if (!S.tg.userZoom && (Math.abs(S.tg.vb.w - cw) > 0.5 || Math.abs(S.tg.vb.h - ch) > 0.5)) {
      tgApply(svg, { x: S.tg.vb.x, y: S.tg.vb.y, w: cw, h: ch });
    }
    tgZoomLabel(svg);
    if (S.tg.follow) tgFollow(svg, model);
  });
  tgObs.observe(box);
}

function sealTree() {
  const st = S.tree;
  if (!st) return;
  Object.keys(st.groups).forEach((pid) => {
    (st.groups[pid] || []).forEach((t) => {
      const k = String(t.id);
      if (st.status[k] !== 'failed') st.status[k] = 'done';
    });
  });
  Object.keys(st.cur || {}).forEach((pid) => { st.cur[pid] = null; });
  st.curId = null;
  tgFitPending = true;
  renderTree();
  if (S.lastTurn) renderTreeSummary(S.lastTurn);
}

let treeRaf = 0;
function scheduleTreeRender() {
  if (treeRaf) return;
  treeRaf = requestAnimationFrame(() => { treeRaf = 0; renderTree(); });
}

function showTaskDetail(n) {
  const st = treeState();
  const chain = (n.ancestors || []).concat([{ id: n.id, desc: n.desc }]);
  const crumb = chain.map((x, i) => `${i ? '<span class="td-sep">›</span>' : ''}<span class="td-crumb${i === chain.length - 1 ? ' cur' : ''}" title="${esc(x.desc)}">#${esc(x.id)} ${esc(x.desc)}</span>`).join('');
  const parents = (n.ancestors || []).map((x) => `<div class="td-anc"><span class="d-l">#${esc(x.id)}</span><span class="d-v">${esc(x.desc)}</span></div>`).join('');
  dialog({
    title: n.desc.length > 32 ? n.desc.slice(0, 32) + '…' : n.desc,
    subtitle: `节点 #${n.id} · 第 ${n.depth + 1} 层 · 共 ${chain.length} 级`,
    severity: n.status === 'failed' ? 'danger' : n.status === 'done' ? 'success' : 'info',
    wide: true,
    body: `<div class="td-path">${crumb}</div>
      <div class="dlg-reason" style="white-space:pre-wrap">${esc(n.desc)}</div>
      <div class="dlg-details">
        <div class="d-l">状态</div><div class="d-v">${esc({ running: '执行中', done: '已完成', failed: '失败', pending: '待执行' }[n.status] || n.status)}</div>
        <div class="d-l">产物类型</div><div class="d-v">${esc(n.output || '—')}</div>
        <div class="d-l">层级</div><div class="d-v">第 ${n.depth + 1} 层 / 共 ${chain.length} 级${st.maxDepth && st.maxDepth > n.depth + 1 ? ` · 树最深 L${st.maxDepth}` : ''}</div>
        <div class="d-l">祖先链</div><div class="d-v">${parents ? `<div class="td-ancs">${parents}</div>` : '（顶层任务，无父级）'}</div>
      </div>`,
    actions: [{ id: 'ok', label: '关闭', variant: 'secondary' }],
  });
}

/* ------------------------------ 人在环 ------------------------------ */
function openVerify(payload) {
  const v = payload || {};
  const blocks = (v.blocks || []).map((b) => {
    if (b.type === 'text') return `<div class="btext">${esc(b.text || '')}</div>`;
    if (b.type === 'image_url') return `<img src="${esc((b.image_url || {}).url || '')}" alt="">`;
    if (b.type === 'audio_url') return `<audio controls src="${esc((b.audio_url || {}).url || '')}" style="width:100%"></audio>`;
    if (b.type === 'video_url') return `<video controls src="${esc((b.video_url || {}).url || '')}" style="width:100%;border-radius:8px"></video>`;
    if (b.type === 'file') {
      const f = b.file || {};
      return `<div class="att" style="max-width:100%">${icon('copy', 11)}<span class="nm">${esc(f.name || '文件')}</span></div>`;
    }
    return '';
  }).join('');

  const details = (v.details || []).length
    ? `<div class="dlg-details">` + v.details.map((d) => `<div class="d-l">${esc(d.label)}</div><div class="d-v">${esc(d.value)}</div>`).join('') + `</div>`
    : '';

  const timeout = Number(v.timeout || 600);
  const node = dialog({
    title: v.title || '需要你确认',
    subtitle: v.subtitle || '',
    severity: v.severity === 'danger' ? 'danger' : v.severity === 'warning' ? 'warning' : v.severity === 'success' ? 'success' : 'info',
    locked: true,
    closable: false,
    body: `${v.reason ? `<div class="dlg-reason">${esc(v.reason)}</div>` : ''}
      <div class="dlg-blocks">${blocks}</div>${details}`,
    foot: `<svg class="ring" viewBox="0 0 20 20"><circle class="bgc" cx="10" cy="10" r="8"/><circle class="fgc" cx="10" cy="10" r="8" stroke-dasharray="50.3" stroke-dashoffset="0"/></svg><span data-countdown>${timeout}s 后自动拒绝</span>`,
    actions: (v.actions && v.actions.length ? v.actions : [{ id: 'yes', label: '允许', result: true, variant: 'primary' }, { id: 'no', label: '拒绝', result: false, variant: 'danger' }])
      .map((a) => ({ id: a.id, label: a.label, variant: a.variant, result: a.result })),
    onAction: (id, ctx) => {
      const act = (v.actions || []).find((a) => a.id === id);
      const isSafe = act ? !!act.result : (id === 'yes');
      finishVerify(v.verify_id, isSafe, isSafe ? '' : `用户选择：${(act && act.label) || '拒绝'}`);
      ctx.close();
      stopCountdown();
    },
    onClose: () => stopCountdown(),
  });

  const ring = node.querySelector('.fgc');
  const label = node.querySelector('[data-countdown]');
  const total = Math.max(5, timeout);
  let left = total;
  const C = 50.3;
  window.__verifyTimer = setInterval(() => {
    left--;
    if (label) label.textContent = `${left}s 后自动拒绝`;
    if (ring) ring.setAttribute('stroke-dashoffset', String(C * (1 - left / total)));
    if (left <= 0) {
      stopCountdown();
      finishVerify(v.verify_id, false, '前端超时自动拒绝');
      Layer.close();
    }
  }, 1000);
  S.pendingVerify = v.verify_id;
}

function stopCountdown() {
  if (window.__verifyTimer) { clearInterval(window.__verifyTimer); window.__verifyTimer = null; }
  S.pendingVerify = null;
}

async function finishVerify(verifyId, isSafe, reason) {
  try {
    await API.verify({ verify_id: verifyId, is_safe: !!isSafe, reason: reason || '' });
  } catch (e) {
    toast('回传确认失败：' + e.message, 'err');
  }
}

/* ------------------------------ 对话主流程 ------------------------------ */
function buildMessagePayload(text) {
  const atts = S.attachments;
  if (!atts.length) return text;
  const blocks = [];
  if (text) blocks.push({ type: 'text', text });
  atts.forEach((a) => {
    if (a.kind === 'image') blocks.push({ type: 'image_url', image_url: { url: a.dataUrl } });
    // 文档块同样要完整 data URL（data:<mime>;base64,<payload>）：后端 parse_document_file
    // 以 data.startswith('data:') + ';base64' 校验，发裸 base64 会 400
    else blocks.push({ type: 'file', file: { name: a.name, data: a.dataUrl } });
  });
  return blocks;
}

async function submit(forceQueue) {
  const input = $('#input');
  const text = input.value.trim();
  if (!text && !S.attachments.length) return;
  // "/" 只触发前端本地指令提示，绝不作为业务 message 发往后端
  if (text.startsWith('/') && !/\s/.test(text) && !isKnownCommand(text)) {
    renderSlash();
    return;
  }
  if (!S.sessionId) {
    try { await newSession(); } catch (_) { return; }
    if (!S.sessionId) return;
  }
  if (S.running) {
    if (forceQueue) {
      S.queue.push({ id: uid(), content: text, created_at: Math.floor(Date.now() / 1000), origin: 'local' });
      input.value = '';
      S.attachments = [];
      syncComposer();
      renderQueue();
      return;
    }
    input.value = '';
    syncComposer();
    await sendGuide(text);
    return;
  }
  // 先落草稿快照、立刻清空，再起请求流
  const snapshot = text;
  const attsSnap = S.attachments.slice();
  input.value = '';
  S.attachments = [];
  syncComposer();
  try {
    await sendChat(snapshot, attsSnap);
  } catch (e) {
    toast('发送失败：' + (e && e.message ? e.message : e), 'err');
  }
}

function toolCardOpen(turn, tool, cmd) {
  if (!turn.toolCards) turn.toolCards = [];
  turn.toolCards.forEach((c) => { if (c.state.classList.contains('run')) { c.state.className = 'tc-state'; c.state.textContent = '完成'; } });
  const card = el('div', 'toolcard');
  card.innerHTML = `<div class="toolcard-h">${icon('chev', 10)}<b>${esc(tool)}</b><span class="tc-state run">运行中</span></div>
    <div class="toolcard-b" data-args>${esc(cmd || '（无参数）')}</div>
    <div class="toolcard-more" data-more>展开参数</div>
    <div class="toolcard-out" data-out></div>`;
  turn.progHost.style.display = '';
  const near = turn.progList.scrollHeight - turn.progList.scrollTop - turn.progList.clientHeight < 40;
  turn.progList.appendChild(card);
  bindProgressNode(card);
  turn.tools = (turn.tools || 0) + 1;
  S.toolCount = (S.toolCount || 0) + 1;
  if (near) turn.progList.scrollTop = turn.progList.scrollHeight;
  const rec = { id: '', card, out: card.querySelector('[data-out]'), state: card.querySelector('.tc-state') };
  turn.toolCards.push(rec);
  scrollBottom();
  return rec;
}

function toolCardAppend(rec, text) {
  const raw = String(text == null ? '' : text);
  if (!raw) return;
  const lines = raw.split('\n').filter((x, i, arr) => x.trim() || i < arr.length - 1);
  lines.forEach((ln) => {
    if (!ln.trim()) return;
    const bad = /(^|\s)(✗|❯|FAIL|failed|Error:|Traceback)/i.test(ln);
    const good = /(^|\s)(✓|PASS|ok\b)/.test(ln);
    const d = el('div', 'tout' + (bad ? ' err' : good ? ' ok' : ''));
    d.textContent = ln;
    rec.out.appendChild(d);
  });
  while (rec.out.children.length > 120) rec.out.firstElementChild.remove();
  rec.out.scrollTop = rec.out.scrollHeight;
}

async function sendChat(text, attsIn) {
  const atts = (attsIn || S.attachments || []).slice(); // 发送前已清空输入框，附件由调用方快照传入
  const inner = ensureStream();
  inner.appendChild(buildUserEv(text, atts.map((a) => ({ name: a.name }))));
  S.msgCount = (S.msgCount || 0) + 1;
  syncCrumb();
  scrollBottom(true);

  const turn = buildTurnHost();
  S.lastTurn = turn;
  // 本轮回复的 message_id 只有落库后才有；运行中先给复制，刷新出历史后才有删除
  bindEvActs(turn.dom, { text: () => turn.text || '' });

  // 新一轮开始：清掉上一轮的任务树状态，避免跨轮按 id 合并出脏节点
  S.tree = null;
  S.toolCount = 0;
  S.tg = null;
  tgFitPending = false;
  if ($('#treeRoot')) renderTree();
  const body = {
    message: buildMessagePayload(text),
    session_id: S.sessionId,
  };
  if (S.model) body.model = S.model;
  if (S.queue.length) {
    body.queued_items = S.queue.slice();
    S.queue = [];
    renderQueue();
  }

  S.running = true;
  S.aborter = new AbortController();
  syncRunUi();
  const started = Date.now();
  let doneSeen = false;
  let errored = null;

  const onEvent = (ev) => {
    switch (ev.type) {
      case 'thinking': {
        const isMsg = ev.kind === 'assistant_message';
        if (isMsg) {
          const dk = ev.msg_kind || '';
          if (dk === 'deliverable' || dk === 'chitchat' || !dk) {
            // 同一 message_id 的 running → done 是「更新」而非新消息：按 message_id 就地改，不重复插气泡
            turn.interims = turn.interims || new Map();
            if (turn.interimSeq == null) turn.interimSeq = 0;
            const key = ev.message_id || `anon_${(turn.interimSeq += 1)}`;
            const label = dk === 'deliverable' ? '阶段产物' : dk === 'chitchat' ? '即时回答' : '助手消息';
            const st = ev.status === 'running' ? '<span class="pill run">进行中</span>' : '<span class="pill done">已交付</span>';
            const atts = Array.isArray(ev.attachments) && ev.attachments.length
              ? `<div class="ev-atts">${ev.attachments.map((a) => `<span class="att">${esc(a && (a.name || a.filename) || '附件')}</span>`).join('')}</div>`
              : '';
            const html = `<div class="ev-role">${label}${st}<span class="t">${hhmmss(Date.now() / 1000)}</span></div>
              <div class="ev-body"><div class="md">${md(ev.data || '')}</div>${atts}</div>`;
            let dv = turn.interims.get(key);
            if (dv) {
              dv.innerHTML = html;
            } else {
              dv = el('div', 'ev deliverable', html);
              dv.dataset.mid = key;
              // 纯临时展示：只随本轮流显示，不落记忆、不进后备队列、不作为下一轮上下文
              dv.title = dk === 'deliverable' ? '临时展示：仅本轮可见，不写入记忆，也不进入下一轮上下文' : '';
              turn.contentEl.parentElement.insertBefore(dv, turn.contentEl);
              turn.interims.set(key, dv);
              turn.deliveries++;
              scrollBottom();
            }
            return;
          }
          if (/^guidance_/.test(dk)) {
            const map = { guidance_ack: '已收到指导', guidance_adopted: '指导已采纳', guidance_queued: '指导已排队', guidance_forwarded: '指导已转交' };
            turn.dom.insertAdjacentElement('beforebegin', buildNotice((map[dk] || '指导') + '：' + (ev.data || ''), 'info', ev.guidance_id));
            return;
          }
        }
        pushProgress(turn, ev.data || '', ev.percent);
        break;
      }
      case 'content':
        // 兼容保留事件：真实业务不发射，仅 /mock 回放用于验证容错。
        // 协议 §4：前端可安全忽略，不得当作正式回复累加（正式回复只认 done.reply）。
        turn.compatFrames = (turn.compatFrames || 0) + 1;
        break;
      case 'usage':
        turn.usageEl.style.display = '';
        turn.usageEl.innerHTML = usageHtml(ev.data || {});
        break;
      case 'tree':
        if (normTree(ev.data)) { renderTree(); renderTreeSummary(turn); }
        break;
      case 'tool_progress': {
        const tid = ev.tool_call_id || '';
        if (ev.new_call && ev.tool) {
          const rec = toolCardOpen(turn, ev.tool, ev.cmd);
          rec.id = tid;
          if (ev.data) toolCardAppend(rec, ev.data);
        } else {
          const rec = tid && (turn.toolCards || []).find((c) => c.id === tid && c.state.classList.contains('run'))
            ? (turn.toolCards || []).find((c) => c.id === tid)
            : null;
          if (rec) toolCardAppend(rec, ev.data);
          else pushProgress(turn, (ev.tool ? `[${ev.tool}] ` : '') + (ev.data || ''), ev.percent);
        }
        if (typeof ev.percent === 'number') setPercent(turn, ev.percent);
        break;
      }
      case 'safe_verify':
        openVerify(ev.data || {});
        break;
      case 'queued_plan': {
        const p = ev.data || {};
        if (Array.isArray(p.remaining)) { S.queue = p.remaining; renderQueue(); }
        const bits = [];
        if (p.merged_instruction) bits.push('合并指令：' + p.merged_instruction);
        if (p.selected_ids && p.selected_ids.length) bits.push(`处理 ${p.selected_ids.length} 条排队消息`);
        if (p.remaining && p.remaining.length) bits.push(`仍有 ${p.remaining.length} 条待处理`);
        if (p.reason) bits.push(p.reason);
        if (bits.length) ensureStream().insertBefore(buildNotice(bits.join(' · '), 'info'), turn.dom);
        break;
      }
      case 'done': {
        doneSeen = true;
        sealTree();
        sealInterims(turn);
        const reply = ev.reply || '';
        if (reply) turn.text = reply;
        turn.contentEl.innerHTML = md(turn.text);
        turn.caret.remove();
        if (!turn.text.trim()) turn.contentEl.innerHTML = '<p style="color:var(--dim-2)">（本轮无文本回复）</p>';
        setTurnState(turn, ev.success === false ? 'err' : 'done', ev.success === false ? '未完成' : '完成');
        S.msgCount = (S.msgCount || 0) + 1;
        syncCrumb();
        syncRunUi();
        break;
      }
      case 'error': {
        errored = ev.error || '执行出错';
        if (ev.error_detail && ev.error_detail.code === 'config_env_mismatch') {
          try { window.dispatchEvent(new CustomEvent('guard:blocked', { detail: { message: ev.error_detail.message || errored } })); } catch (_) { }
        }
        ensureStream().insertBefore(
          buildNotice(`${errored}${ev.error_detail && ev.error_detail.code ? '（' + ev.error_detail.code + '）' : ''}`, 'err', ev.request_id),
          turn.dom.nextSibling);
        turn.caret.remove();
        setTurnState(turn, 'err', '出错');
        sealInterims(turn, '已中断');
        break;
      }
      case 'final':
        break;
      default:
        break;
    }
  };

  try {
    // 协议恒为 SSE：无流式/非流式开关，正式回复只认终态 done.reply
    await openChat(body, onEvent, S.aborter.signal);
  } catch (e) {
    if (e && e.name === 'AbortError') {
      turn.caret.remove();
      turn.contentEl.innerHTML = md(turn.text);
      setTurnState(turn, 'err', '已中断');
      sealInterims(turn, '已中断');
    } else {
      turn.caret.remove();
      turn.contentEl.innerHTML = md(turn.text);
      setTurnState(turn, 'err', '失败');
      ensureStream().insertBefore(buildNotice(e.message, 'err', e.requestId), turn.dom.nextSibling);
    }
  } finally {
    S.running = false;
    S.aborter = null;
    syncRunUi();
    if (turn.text.trim()) turn.contentEl.innerHTML = md(turn.text);
    if (!doneSeen && !errored) setTurnState(turn, 'done', '完成');
    turn.usageEl.style.display = turn.usageEl.innerHTML ? '' : 'none';
    if (turn.timeEl) turn.timeEl.textContent = `${((Date.now() - started) / 1000).toFixed(1)}s`;
    scrollBottom();
    if (S.queue.length) {
      renderQueue();
      ensureStream().insertBefore(
        buildNotice(`还有 ${S.queue.length} 条排队指令未发送，将在你下次发送时随同提交`, 'info'),
        turn.dom.nextSibling);
    }
  }
}

function buildNotice(text, kind, rid) {
  const n = el('div', 'notice' + (kind === 'err' ? ' err' : kind === 'warn' ? ' warn' : ''));
  n.innerHTML = icon(kind === 'err' ? 'alert' : kind === 'warn' ? 'alert' : 'info', 13) +
    `<span>${esc(text)}</span>` + (rid ? `<span class="rid">${esc(String(rid).slice(0, 8))}</span>` : '');
  return n;
}

function renderTreeSummary(turn) {
  const st = S.tree;
  if (!st || !st.groups['0']) return;
  const nodes = collectNodes();
  const cur = nodes.find((n) => n.status === 'running');
  let box = turn.dom.querySelector('.treesum');
  if (!box) {
    box = el('div', 'treesum');
    turn.progHost.insertAdjacentElement('afterend', box);
  }
  const doneN = nodes.filter((n) => n.status === 'done').length;
  const open = !!turn.treeOpen;
  const rows = nodes.map((n) => `<div class="trow ${n.status}" data-id="${esc(n.id)}" style="padding-left:${7 + n.depth * 14}px">
      <span class="id">#${esc(n.id)}</span><span class="dot"></span><span class="t">${esc(n.desc || '')}</span>
    </div>`).join('');
  box.className = 'treesum' + (open ? ' open' : '');
  box.innerHTML = `<div class="treesum-h"><span class="chev">${icon('chev', 11)}</span>任务树<span class="n">${doneN}/${nodes.length}</span>
    <span class="treesum-path">${cur ? esc(cur.desc) : (nodes.every((n) => n.status === 'done') ? '已收束' : '等待下一步')}</span>
    <span class="treesum-go">右侧查看 ›</span></div>${open ? `<div class="treesum-b">${rows}</div>` : ''}`;

  box.querySelector('.treesum-h').addEventListener('click', (ev) => {
    if (ev.target.closest && ev.target.closest('.treesum-go')) {
      ev.stopPropagation();
      setPane('tree');
      $('#btnInspect').classList.add('on');
      return;
    }
    turn.treeOpen = !turn.treeOpen;
    renderTreeSummary(turn);
    scrollBottom();
  });
  box.querySelectorAll('.trow').forEach((r) => {
    r.addEventListener('click', () => {
      const hit = collectNodes().find((n) => n.id === r.dataset.id);
      if (hit) showTaskDetail(hit);
    });
  });
}

async function sendGuide(text) {
  try {
    const d = await API.guide({ session_id: S.sessionId, message: text });
    const n = buildNotice(`指导已提交${d && d.guidance_ids && d.guidance_ids.length > 1 ? '（' + d.guidance_ids.length + ' 条）' : ''}：${text}`, 'warn', d && d.guidance_id);
    const btn = el('button', 'btn-sm', '撤销');
    btn.style.marginLeft = '8px';
    btn.addEventListener('click', async () => {
      try {
        await API.guideCancel({ session_id: S.sessionId, guidance_ids: (d && d.guidance_ids) || (d && d.guidance_id ? [d.guidance_id] : []), message_id: d && d.message_id });
        n.querySelector('span').textContent = '指导已撤销';
        btn.remove();
      } catch (e) { toast(e.message, 'err'); }
    });
    n.querySelector('span').appendChild(btn);
    ensureStream().appendChild(n);
    scrollBottom();
  } catch (e) { toast(e.message, 'err'); }
}

let interruptArmed = false;
async function doInterrupt() {
  if (!S.running) return;
  if (!interruptArmed) {
    interruptArmed = true;
    setStatus('busy', '停止中…');
    try {
      await API.interrupt({ session_id: S.sessionId, reason: '用户主动中断' });
      toast('已请求中断，正在等待当前步骤收敛', 'ok');
      setTimeout(() => { interruptArmed = false; }, 4000);
    } catch (e) {
      interruptArmed = false;
      toast(e.message, 'err');
    }
    return;
  }
  if (S.aborter) {
    S.aborter.abort();
    toast('已断开事件流', 'err');
    interruptArmed = false;
  }
}

/* ------------------------------ 输入区联动 ------------------------------ */
function syncComposer() {
  const input = $('#input');
  const v = input.value;
  input.style.height = 'auto';
  input.style.height = Math.min(input.scrollHeight, Math.round(window.innerHeight * 0.34)) + 'px';
  const send = $('#btnSend');
  const label = $('#sendLabel');
  const hasText = !!v.trim() || S.attachments.length > 0;
  if (S.running) {
    send.className = 'send' + (interruptArmed ? ' stop' : ' guide');
    label.textContent = interruptArmed ? '强制断开' : (hasText ? '指导' : '停止');
    send.disabled = hasText ? false : false;
    $('#composerHint').innerHTML = `<span class="mode-tag">运行中</span> 发送内容将作为中途指导，不打断当前步骤`;
  } else {
    send.className = 'send';
    label.textContent = '发送';
    send.disabled = !hasText || !S.sessionId;
    $('#composerHint').innerHTML = `<kbd>Enter</kbd> 换行 · <kbd>Ctrl</kbd>+<kbd>Enter</kbd> 发送 · 运行中发送 = 中途指导`;
  }
}

function syncRunUi() {
  syncComposer();
  setStatus(S.running ? 'busy' : (S.health.state === 'ok' ? 'ok' : S.health.state), S.running ? '运行中' : (S.health.state === 'ok' ? '已连接' : '未连接'));
}

function renderQueue() {
  $('#queueLabel').textContent = `排队 ${S.queue.length}`;
  $('#btnQueue').classList.toggle('on', S.queue.length > 0);
}

function renderAll() {
  $('#crumbTitle').textContent = S.sessionId ? (sessionTitle(S.sessions.find((s) => s.session_id === S.sessionId) || { session_id: S.sessionId })) : '未选择会话';
  if (!S.sessionId) renderVoid();
}
