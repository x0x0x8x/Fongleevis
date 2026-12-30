/* =============================================================================
   检视面板 · 设置 · 初始化
   ========================================================================== */

function setStatus(state, text) {
  const pill = $('#statusPill');
  const map = { ok: 'ok', warn: 'warn', bad: 'bad', busy: 'busy', idle: 'idle' };
  pill.dataset.s = map[state] || 'idle';
  $('#statusText').textContent = text || '';
}

function setPane(name) {
  S.pane = name;
  $$('.insp-tab').forEach((b) => b.classList.toggle('on', b.dataset.pane === name));
  $$('.insp-pane').forEach((p) => p.classList.toggle('on', p.id === 'pane-' + name));
  $$('.rail-foot button').forEach((b) => b.classList.toggle('on', b.dataset.pane === name));
  const main = $('#main');
  if (main.classList.contains('no-inspect')) {
    main.classList.remove('no-inspect');
    $('#btnInspect').classList.add('on');
  }
  if (name === 'memory') {
    if (!S.mem.spaces.length) loadSpaces();
    loadSessionMemories();
    if (!warmTimer) memWarmup(true);
  }
  if (name === 'skills' && !S.skills.dynamic.length && !S.skills.base.length) loadSkills();
  if (name === 'config' && !S.cfg.raw) loadConfig();
}

/* ------------------------------ 记忆 ------------------------------ */
let warmTimer = 0;

async function memWarmup(ping) {
  try {
    const d = await API.warmup();
    const ready = d && (d.ready === true || d.status === 'ready' || d.state === 'ready');
    const busy = d && (d.loading === true || d.status === 'loading' || d.state === 'loading');
    $('#memWarm').textContent = ready ? '向量就绪' : busy ? '预热中' : '—';
    $('#memWarm').style.color = ready ? 'var(--ok)' : '';
  } catch (_) { $('#memWarm').textContent = '—'; }
  if (ping && !warmTimer) warmTimer = setInterval(() => memWarmup(false), 240000);
}

async function loadSpaces() {
  const host = $('#memSpaces');
  host.innerHTML = '<div class="skel"></div><div class="skel" style="width:70%"></div>';
  try {
    const d = await API.spaces();
    let arr = (d && (d.spaces || d.items)) || [];
    if (arr && !Array.isArray(arr)) arr = Object.values(arr);
    if (!Array.isArray(arr)) arr = [];
    S.mem.spaces = arr;
    if (!arr.length) { host.innerHTML = '<div class="empty-mini">暂无记忆空间</div>'; return; }
    host.innerHTML = '';
    arr.forEach((sp) => {
      const id = String(sp.space_id != null ? sp.space_id : sp.id);
      const ev = Number(sp.event_count || 0);
      const me = Number(sp.memory_count || 0);
      const ex = Number(sp.experience_count || 0);
      const b = el('div', 'mem-space' + (S.mem.spaceId === id ? ' on' : ''));
      b.innerHTML = `<span class="nm">${esc(sp.space_name || sp.name || id)}${sp.is_global_experience ? '<span class="mem-tag">全局</span>' : ''}</span>
        <span class="ct">${ev}E · ${me}M${ex ? ` · ${ex}G` : ''}</span>`;
      b.title = `${sp.space_name || id}\n事件 ${ev} · 记忆 ${me} · 消息 ${Number(sp.message_count || 0)} · 经验 ${ex}`;
      b.addEventListener('click', () => {
        S.mem.spaceId = id;
        S.mem.page = 0;
        loadSpaces();
        loadTimeline();
      });
      host.appendChild(b);
    });
    if (!S.mem.spaceId) {
      const hit = arr.find((x) => String(x.space_id) === String(S.sessionId));
      const pick = hit || arr[0];
      if (pick) { S.mem.spaceId = String(pick.space_id); loadSpaces(); loadTimeline(); }
    }
  } catch (e) {
    host.innerHTML = `<div class="empty-mini" style="color:var(--danger)">${esc(e.message)}</div>`;
  }
}

async function loadTimeline() {
  const host = $('#memTimeline');
  if (!S.mem.spaceId) { host.innerHTML = '<div class="empty-mini">选择空间后查看</div>'; return; }
  host.innerHTML = '<div class="skel"></div><div class="skel" style="width:80%"></div><div class="skel" style="width:60%"></div>';
  try {
    const d = await API.timeline(S.mem.spaceId, S.mem.page * S.mem.limit, S.mem.limit);
    S.mem.nodes = (d && d.nodes) || [];
    S.mem.exps = (d && d.experiences) || [];
    S.mem.links = (d && d.links) || [];
    S.mem.total = Number((d && d.total_events) || 0);
    renderTimeline();
  } catch (e) {
    host.innerHTML = `<div class="empty-mini" style="color:var(--danger)">${esc(e.message)}</div>`;
  }
}

function memItemHtml(kind, id, ts, content, extra, tags) {
  const kmap = { memory: 'k-memory', event: 'k-event', experience: 'k-experience' };
  const lmap = { memory: '记忆', event: '事件', experience: '经验' };
  return `<div class="mem-item ${kmap[kind] || ''}" data-kind="${kind}" data-id="${esc(id)}">
    <div class="mem-h"><span class="kind">${lmap[kind] || kind}</span><span class="id">#${esc(id)}</span>
      <span style="margin-left:2px">${esc(relTime(ts))}</span>${tags || ''}
      <span class="acts">
        <button data-edit title="编辑">${icon('pencil', 11)}</button>
        <button data-del title="删除">${icon('trash', 11)}</button>
      </span>
    </div>
    <div class="mem-tx">${esc(content || '')}</div>
    ${extra || ''}
  </div>`;
}

function memAttHtml(a) {
  const kb = Number(a.size_bytes || 0) / 1024;
  const sz = kb >= 1024 ? `${(kb / 1024).toFixed(1)} MB` : `${Math.max(1, Math.round(kb))} KB`;
  const nm = a.name || `${a.kind || 'file'}-${a.attachment_id}`;
  return `<div class="mem-att" data-att="${esc(a.attachment_id)}" data-text="${a.has_text ? 1 : 0}" data-file="${a.has_content ? 1 : 0}">
    <span class="kk">${esc(a.kind || 'file')}</span>
    <span class="nm">${esc(nm)}</span>
    <span class="sz">${sz}${a.compressed ? ' · fuzzy' : ''}</span></div>`;
}

function renderTimeline() {
  const host = $('#memTimeline');
  const nodes = S.mem.nodes;
  const exps = S.mem.exps;
  if (!nodes.length && !exps.length) {
    host.innerHTML = '<div class="empty-mini">该空间暂无记忆</div>';
    $('#memPageInfo').textContent = '';
    return;
  }
  const linkCnt = {};
  (S.mem.links || []).forEach((l) => {
    linkCnt[l.from] = (linkCnt[l.from] || 0) + Number(l.count || 0);
    linkCnt[l.to] = (linkCnt[l.to] || 0) + Number(l.count || 0);
  });
  let html = '';
  if (nodes.length) {
    html += `<div class="mem-sec-t">本空间时间线<span class="n">${S.mem.total} 事件</span></div>`;
    nodes.forEach((n) => {
      const tags = (n.task_id == null ? '<span class="mem-tag">游离</span>' : `<span class="mem-tag">T${esc(n.task_id)}</span>`);
      const atts = (n.attachments || []).map(memAttHtml).join('');
      const mems = n.memories || [];
      const kids = mems.map((m) => {
        const c = linkCnt[String(m.memory_id)];
        const extra = c ? `<div class="mem-links">关联 ${c} 次</div>` : '';
        return memItemHtml('memory', m.memory_id, m.timestamp, m.content, extra);
      }).join('');
      const nested = kids
        ? `<div class="mem-kids"><div class="mem-kids-h">记忆点<span class="n">${mems.length} 条</span></div>${kids}</div>`
        : '';
      html += memItemHtml('event', n.event_id, n.timestamp, n.content, atts + nested, tags);
    });
  }
  if (exps.length) {
    html += `<div class="mem-sec-t" style="margin-top:16px">全局经验<span class="n">跨会话 · ${exps.length} 条</span></div>`;
    exps.forEach((x) => {
      const t = x.token_count ? `<span class="mem-tag">${Number(x.token_count)} tok</span>` : '';
      html += memItemHtml('experience', x.exp_id, x.timestamp, x.content, '', t);
    });
  }
  host.innerHTML = html;
  const pages = Math.max(1, Math.ceil(S.mem.total / S.mem.limit));
  $('#memPageInfo').textContent = S.mem.total > S.mem.limit ? `第 ${S.mem.page + 1} / ${pages} 页` : `${S.mem.total} 事件`;
  bindMemActions(host);
}

async function openAttachment(id, hasText, hasFile) {
  if (hasText) {
    try {
      const res = await reqRaw(`/memory/attachment/${encodeURIComponent(id)}?mode=text&download=0`);
      const txt = await res.text();
      let body = txt;
      try {
        const j = JSON.parse(txt);
        body = (j && (j.data && (j.data.text || j.data.content))) || j.text || txt;
      } catch (_) { }
      dialog({
        title: `附件 #${id} · 提取文本`,
        subtitle: res.headers.get('X-Attachment-Mode') ? `mode=${res.headers.get('X-Attachment-Mode')}` : '',
        wide: true,
        body: `<pre style="white-space:pre-wrap;font:11.5px var(--mono);color:#B6BBC3;max-height:46vh;overflow:auto;margin:0">${esc(String(body).slice(0, 20000))}</pre>`,
        actions: [{ id: 'ok', label: '关闭', variant: 'secondary' }],
      });
      return;
    } catch (e) { toast(e.message, 'err'); }
  }
  if (hasFile) {
    try {
      const res = await reqRaw(`/memory/attachment/${encodeURIComponent(id)}?mode=file&download=1`);
      const blob = await res.blob();
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = `attachment-${id}`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 5000);
      return;
    } catch (e) { toast(e.message, 'err'); }
  }
  toast('该附件既无文本也无原件可下载', 'warn');
}

function bindMemActions(host) {
  $$('.mem-att', host).forEach((a) => {
    a.addEventListener('click', () => openAttachment(a.dataset.att, a.dataset.text === '1', a.dataset.file === '1'));
  });
  $$('.mem-item', host).forEach((item) => {
    item.querySelector('.mem-tx').addEventListener('click', () => item.classList.toggle('open'));
    const kind = item.dataset.kind;
    const id = item.dataset.id;
    const content = item.querySelector('.mem-tx').textContent;
    item.querySelector('[data-edit]').addEventListener('click', (e) => {
      e.stopPropagation();
      editMemory(kind, id, content);
    });
    item.querySelector('[data-del]').addEventListener('click', (e) => {
      e.stopPropagation();
      const sid = String(S.mem.spaceId || '');
      if (kind === 'memory') {
        /* 记忆点必须成对删：单删记忆点会留下不可见的 event 原文（召回时作为 event_raw 带回），
           走 DELETE /sessions/{sid}/memories/{mid} 的 req/resp 最小成对区间原子删除。 */
        if (!sid || sid === '__global_experience__') { toast('该空间不支持成对删除，请改删整条事件', 'warn'); return; }
        confirmDialog('删除记忆点（成对）', `将以 #${id} 所在的「问/答最小成对区间」为原子单位，连同对应事件原文与衍生记忆一并删除。原文对用户不可见但仍可被召回，因此不做单点删除。`, async () => {
          try {
            const d = await API.deleteSessionMemory(sid, id);
            const dm = (d && d.deleted_memories) || 0;
            const de = (d && d.deleted_events) || 0;
            const dmsg = (d && d.deleted_message_ids) || [];
            toast(`已成对删除：记忆 ${dm} 条 · 事件 ${de} 条${dmsg.length ? ` · 消息 ${dmsg.length} 条` : ''}`, 'ok');
            loadTimeline();
            loadSpaces();
          } catch (err) { toast(err.message, 'err'); }
        }, true);
        return;
      }
      const label = kind === 'experience' ? '经验' : '整条事件';
      confirmDialog(`删除${label}`, kind === 'event'
        ? `将删除事件 #${id} 在记忆库中的正文、全部记忆点与附件，并级联清理关联边、重建索引。注意：不会删除会话聊天记录（ai_message 属会话表），对话气泡保持原样。`
        : `将删除经验 #${id}，并级联清理关联边、重建索引。`, async () => {
        try {
          const body = { space_id: sid };
          if (kind === 'experience') body.exp_ids = [Number(id)];
          else body.event_ids = [Number(id)];
          const d = await API.memDelete(body);
          const del = (d && d.deleted) || {};
          const n = Number(del.memories || 0) + Number(del.events || 0) + Number(del.experiences || 0) + Number(del.links || 0);
          toast(n ? `已删除 ${n} 条（含关联）` : '已删除', 'ok');
          loadTimeline();
          loadSpaces();
        } catch (err) { toast(err.message, 'err'); }
      }, true);
    });
  });
}

function editMemory(kind, id, content) {
  dialog({
    title: `编辑 ${kind === 'memory' ? '记忆' : kind === 'experience' ? '经验' : '事件'} #${id}`,
    subtitle: '修改正文后会重建该空间的检索索引',
    wide: true,
    body: `<div class="field"><textarea id="memEditText" style="min-height:180px">${esc(content)}</textarea></div>`,
    actions: [{ id: 'cancel', label: '取消', variant: 'secondary' }, { id: 'save', label: '保存', variant: 'primary' }],
    onAction: async (aid, ctx) => {
      if (aid !== 'save') { ctx.close(); return; }
      const v = $('#memEditText').value.trim();
      if (!v) { toast('内容不能为空', 'err'); return; }
      try {
        const d = await API.memUpdate({ space_id: S.mem.spaceId, kind, id: Number(id), content: v });
        ctx.close();
        toast(d && d.id != null ? `已保存 #${d.id}` : '已保存', 'ok');
        loadTimeline();
      } catch (e) { toast(e.message, 'err'); }
    },
  });
}

/* ---------- 本会话记忆（§3.1） ---------- */
async function loadSessionMemories() {
  const host = $('#memSession');
  if (!S.sessionId) {
    host.innerHTML = '<div class="empty-mini">选择会话后查看</div>';
    $('#memSessionCount').textContent = '';
    return;
  }
  host.innerHTML = '<div class="skel"></div><div class="skel" style="width:64%"></div>';
  try {
    const d = await API.sessionMemories(S.sessionId);
    const arr = (d && (d.memories || d.items)) || [];
    S.mem.sess = arr;
    const total = d && d.total != null ? Number(d.total) : arr.length;
    $('#memSessionCount').textContent = `${total} 条`;
    if (!arr.length) { host.innerHTML = '<div class="empty-mini">本会话暂无记忆</div>'; return; }
    host.innerHTML = arr.map((m) => `<div class="mem-sess-row" data-mid="${esc(m.id)}">
        <span class="id">#${esc(m.id)}</span>
        <span class="tx">${esc(m.summary || m.content || '')}</span>
        <button data-del title="删除该条（成对区间）" style="background:none;border:0;color:var(--dim-3);cursor:pointer;font-size:13px;line-height:1;padding:0 2px">×</button>
      </div>`).join('');
    $$('.mem-sess-row', host).forEach((row) => {
      const mid = row.dataset.mid;
      row.querySelector('[data-del]').addEventListener('click', (e) => {
        e.stopPropagation();
        confirmDialog('删除会话记忆', `将以 #${mid} 所在的 req/resp 最小成对区间为原子删除，并级联清理事件与衍生记忆。`, async () => {
          try {
            await API.deleteSessionMemory(S.sessionId, mid);
            toast('已删除', 'ok');
            loadSessionMemories();
            loadSpaces();
          } catch (err) { toast(err.message, 'err'); }
        }, true);
      });
    });
  } catch (e) {
    host.innerHTML = `<div class="empty-mini" style="color:var(--danger)">${esc(e.message)}</div>`;
  }
}

async function clearSessionMemories() {
  if (!S.sessionId) { toast('先选择会话'); return; }
  confirmDialog('清空本会话记忆', '将删除该会话全部记忆与事件（全局经验不受影响）。', async () => {
    try {
      const d = await API.clearSessionMemories(S.sessionId);
      toast(d && d.deleted_count != null ? `已清空 ${d.deleted_count} 条` : '已清空', 'ok');
      loadSessionMemories();
      loadSpaces();
    } catch (e) { toast(e.message, 'err'); }
  }, true);
}

async function exportDb() {
  try {
    const res = await reqRaw('/memory/db/export');
    const blob = await res.blob();
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = `fongleevis-memory-${Date.now()}.db`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 4000);
    toast('记忆库已导出', 'ok');
  } catch (e) { toast(e.message, 'err'); }
}

async function importDb(file) {
  if (!file) return;
  if (file.size > 256 * 1024 * 1024) { toast('文件超过 256MB 上限', 'err'); return; }
  toast('正在导入…');
  try {
    const res = await fetch(apiUrl('/memory/db/import'), {
      method: 'POST',
      headers: authHeaders({ 'Content-Type': 'application/octet-stream' }),
      body: file,
      credentials: 'omit',
    });
    await readEnvelope(res);
    toast('记忆库已导入', 'ok');
    loadSpaces();
  } catch (e) { toast(e.message, 'err'); }
}
/* ------------------------------ 技能 ------------------------------ */
/* 后端按状态码返回通用文案（SkillManagerError 的 detail 会被统一错误处理覆盖），
   这里按 §3.5 的错误表补一层状态码解释，不假装拿到具体原因。 */
function skillErrMsg(e) {
  const st = e && e.status;
  const map = {
    400: '参数不合法：name 需匹配 ^[A-Za-z_][A-Za-z0-9_-]*$；path 必须是含 __init__.py（暴露 Skill 类）的绝对路径；也可能是技能包加载失败',
    403: '基础技能是只读的，不能注销（只能改配置文件 enabled 后重启）',
    404: '技能不存在，或该动态技能在配置里没有 path',
    409: '名称已存在、路径已被占用，或该技能正在执行中',
  };
  const hint = map[st];
  if (hint) return `${hint}（HTTP ${st}，后端未回具体原因）`;
  return (e && e.message) || '请求失败';
}

function skillRow(s, kind) {
  const name = s.name || s.id || 'unnamed';
  const desc = s.description || s.desc || '';
  const loaded = kind === 'dynamic' ? s.loaded === true : true;
  const tg = kind === 'dynamic'
    ? (loaded ? '<span class="tg dyn">动态 · 已装载</span>' : '<span class="tg off">动态 · 未装载</span>')
    : kind === 'mcp' ? '<span class="tg mcp">MCP · 只读</span>' : '<span class="tg">基础 · 只读</span>';
  const row = el('div', 'skill');
  if (kind === 'dynamic' && !loaded) row.classList.add('off');
  const meta = [];
  if (kind === 'dynamic') {
    if (!loaded) meta.push('配置里 enabled=false，服务启动时未加载');
    if (Number(s.in_flight) > 0) meta.push(`在途 ${Number(s.in_flight)}`);
    if (s.path) meta.push(`path: ${s.path}`);
  } else if (s.tool_name) {
    meta.push(s.tool_name);
  }
  row.innerHTML = `<div class="nm"><b>${esc(name)}</b>${desc ? `<span>${esc(desc)}</span>` : ''}</div>${tg}
    ${meta.length ? `<div class="skill-meta">${meta.map((m) => `<span>${esc(m)}</span>`).join('')}</div>` : ''}`;
  if (kind === 'dynamic') {
    const busy = Number(s.in_flight) > 0;
    const label = loaded ? '卸载' : '移除配置';
    const rm = el('button', 'rm txt', `${icon('trash', 10)}<span>${label}</span>`);
    rm.title = busy ? '该技能有在途任务，暂不能操作'
      : loaded ? '从内存与 dynamic_skills.json 中卸载（不删源码目录）'
        : '仅删除 dynamic_skills.json 中的这条配置（服务启动时本就未加载）';
    if (busy) rm.disabled = true;
    rm.addEventListener('click', () => {
      const title = loaded ? '卸载动态技能' : '移除动态技能配置';
      const msg = loaded
        ? `将把「${name}」从内存、dynamic_skills.json 与 sys.modules 中移除（不删源码目录，重启不复活）。`
        : `「${name}」当前并未装载（enabled=false），此操作只删除 dynamic_skills.json 里的这条配置记录，不涉及源码目录与运行时。`;
      confirmDialog(title, msg, async () => {
        try { await API.delSkill(name); toast(loaded ? '已卸载' : '已移除配置', 'ok'); loadSkills(); }
        catch (e) { toast(skillErrMsg(e), 'err', 7000); }
      }, true);
    });
    row.appendChild(rm);
  }
  return row;
}

async function loadSkills() {
  try {
    const d = await API.skills();
    S.skills.dynamic = (d && (d.dynamic || d.dynamic_skills)) || [];
    S.skills.base = (d && d.base) || [];
    S.skills.mcp = (d && d.mcp) || [];
    const dyn = $('#skillDyn'), base = $('#skillBase'), mcp = $('#skillMcp');
    dyn.innerHTML = '';
    if (!S.skills.dynamic.length) dyn.innerHTML = '<div class="empty-mini">暂无动态技能</div>';
    else S.skills.dynamic.forEach((s) => dyn.appendChild(skillRow(s, 'dynamic')));
    base.innerHTML = '';
    if (!S.skills.base.length) base.innerHTML = '<div class="empty-mini">—</div>';
    else S.skills.base.forEach((s) => base.appendChild(skillRow(s, 'base')));
    mcp.innerHTML = '';
    if (!S.skills.mcp.length) mcp.innerHTML = '<div class="empty-mini">未配置 MCP 服务</div>';
    else S.skills.mcp.forEach((s) => mcp.appendChild(skillRow(s, 'mcp')));
  } catch (e) {
    $('#skillDyn').innerHTML = `<div class="empty-mini" style="color:var(--danger)">${esc(e.message)}</div>`;
  }
}

function addSkillDialog() {
  const isWin = /^[A-Za-z]:/.test(location.pathname) || /Win/i.test(navigator.platform);
  const eg = isWin ? 'E:\\MoveDisk\\WorkSpace\\FongleevisHarness\\skills\\my_skill' : '/opt/fongleevis/skills/my_skill';
  dialog({
    title: '加载动态技能',
    subtitle: '注册后立即生效，并持久化到 dynamic_skills.json',
    body: `<div class="form">
      <div class="field"><label>技能名称</label><input id="skName" placeholder="如 pdf_reader（字母开头，仅字母数字 _ -）" spellcheck="false"></div>
      <div class="field"><label>技能目录（绝对路径）</label><input id="skPath" placeholder="${esc(eg)}" spellcheck="false">
        <div class="hint">后端只接受绝对路径（相对路径会 400 invalid_path）；目录内需含 <code>__init__.py</code> 并暴露 <code>Skill</code> 类</div></div>
    </div>`,
    actions: [{ id: 'cancel', label: '取消', variant: 'secondary' }, { id: 'add', label: '加载', variant: 'primary' }],
    onAction: async (aid, ctx) => {
      if (aid !== 'add') { ctx.close(); return; }
      const name = $('#skName').value.trim();
      const path = $('#skPath').value.trim();
      if (!name || !path) { toast('名称与目录都不能为空', 'err'); return; }
      if (!/^[A-Za-z_][A-Za-z0-9_\-]*$/.test(name)) { toast('名称需以字母或下划线开头，只能含字母、数字、_ 与 -', 'err', 6000); $('#skName').focus(); return; }
      if (!/^([A-Za-z]:[\\/]|\/)/.test(path)) { toast('必须是绝对路径，例如 ' + eg, 'err', 7000); $('#skPath').focus(); return; }
      try {
        await API.addSkill({ name, path });
        ctx.close();
        toast('技能已加载并立即生效', 'ok');
        loadSkills();
      } catch (e) { toast(skillErrMsg(e), 'err', 7000); }
    },
  });
}

/* ------------------------------ 配置 ------------------------------ */
/* --------- 配置阻断面板（协议 §2：503 config_env_mismatch / config_guard.issues） --------- */
function guardIssue(it) {
  const key = (it && (it.key || it.path)) || '';
  return { key: String(key), msg: String((it && it.message) || ''), hint: String((it && it.hint) || '') };
}

function paintGuard(g) {
  S.guard = { raw: g || null, blocked: !!(g && (g.blocked === true || g.ok === false)) };
  const issues = (g && Array.isArray(g.issues)) ? g.issues : [];
  S.guardKeys = {};
  issues.forEach((it) => { const t = guardIssue(it); if (t.key) S.guardKeys[t.key] = t; });
  const sig = issues.map((it) => { const t = guardIssue(it); return t.key + '|' + t.msg + '|' + t.hint; }).join('##');

  const st = $('#guardState');
  if (st) {
    if (!g) st.textContent = '—';
    else {
      st.innerHTML = S.guard.blocked ? '<span style="color:var(--danger)">阻断会话</span>' : '<span style="color:var(--ok)">正常</span>';
      $('#guardScan').textContent = g.scanned_at ? new Date(g.scanned_at).toLocaleTimeString('zh-CN', { hour12: false }) : '—';
      $('#guardIssues').textContent = String(issues.length);
    }
  }

  renderGuardBanner();

  if (sig !== S.guardSig) {
    S.guardSig = sig;
    if ($('#cfgForm') && S.cfg && S.cfg.fields && Object.keys(S.cfg.fields).length) renderCfgForm();
  }
}

function renderGuardBanner() {
  const old = $('#guardBanner');
  const gr = S.guard;
  const composer = document.querySelector('.composer');
  if (!gr || !gr.blocked) {
    if (old) old.remove();
    window.__guardBanner = null;
    if (composer) composer.classList.remove('guard');
    return;
  }
  const issues = (gr.raw && Array.isArray(gr.raw.issues)) ? gr.raw.issues : [];
  const rows = issues.length
    ? issues.map((it) => {
      const t = guardIssue(it);
      return `<li><span class="gb-key">${esc(t.key || '配置')}</span>${esc(t.msg)}${t.hint ? `<span class="gb-hint">建议：${esc(t.hint)}</span>` : ''}</li>`;
    }).join('')
    : `<li>${esc((gr.raw && gr.raw.message) || '配置与当前运行环境不匹配，请修正后重试')}</li>`;

  const box = old || el('div', 'guard-banner');
  box.id = 'guardBanner';
  box.innerHTML = `<div class="gb-h">${icon('alert', 13)}配置与环境不匹配，会话操作已被阻断
      <small style="font-weight:400;color:var(--dim-3);margin-left:auto">ConfigGuard · ${issues.length} 项</small></div>
    <ul class="gb-list">${rows}</ul>
    <div class="gb-acts">
      <button class="gb-btn" data-gb="fix">去配置修正</button>
      <button class="gb-btn ghost" data-gb="scan">重新扫描</button>
    </div>`;
  if (!old) { const c = document.querySelector('.composer'); (c ? c.parentNode : $('#composerHint').parentNode).insertBefore(box, c || $('#composerHint')); }
  if (composer) composer.classList.add('guard');

  if (!box.dataset.bound) {
    box.dataset.bound = '1';
    box.addEventListener('click', async (ev) => {
      const btn = ev.target.closest && ev.target.closest('[data-gb]');
      if (!btn) return;
      if (btn.dataset.gb === 'scan') {
        btn.disabled = true;
        try { await API.reloadConfig(); const d = await refreshHealth(); toast(d ? '重扫完成' : '重扫失败', d ? 'ok' : 'err'); }
        catch (e) { toast('重扫失败：' + e.message, 'err'); }
        btn.disabled = false;
        return;
      }
      // 去配置修正：切到配置面板，展开首个出错项所在分组并滚动过去
      if (!S.cfg.fields || !Object.keys(S.cfg.fields).length) await loadConfig();
      setPane('config');
      $('#btnInspect') && $('#btnInspect').classList.add('on');
      const first = Object.keys(S.guardKeys || {})[0];
      if (!first) return;
      if (S.cfg.q) { S.cfg.q = ''; const sb = $('#cfgSearch'); if (sb) sb.value = ''; }
      for (let p = first; p; p = p.split('.').slice(0, -1).join('.')) S.cfg.opened[p] = 1;
      renderCfgForm();
      const row = document.querySelector(`#cfgForm .cfg-row.bad`);
      if (row) row.scrollIntoView({ block: 'center', behavior: 'smooth' });
    });
  }
  window.__guardBanner = box;
}

function cfgFlatten(obj, prefix, out) {
  const acc = out || {};
  Object.keys(obj || {}).forEach((k) => {
    if (k.indexOf('.') >= 0) return; // 协议 §3.4.1：带点号的键是历史脏数据，忽略，避免覆盖嵌套真值
    const v = obj[k];
    const path = prefix ? prefix + '.' + k : k;
    if (v && typeof v === 'object' && !Array.isArray(v)) cfgFlatten(v, path, acc);
    else acc[path] = v;
  });
  return acc;
}

function cfgModels() {
  const set = [];
  Object.keys(S.cfg.fields || {}).forEach((p) => {
    const m = /^ai_router\.models\.([^.]+)\./.exec(p);
    if (m && set.indexOf(m[1]) < 0) set.push(m[1]);
  });
  return set;
}

function cfgBadNote(path) {
  const it = S.guardKeys && S.guardKeys[path];
  if (!it) return '';
  return `<div class="cfg-bad">${esc(it.msg)}${it.hint ? `　<i>建议：${esc(it.hint)}</i>` : ''}</div>`;
}

/* ---------------- 配置项语义字典（协议 §3.4.1，界面上不再出现点号路径） ---------------- */
const CFG_GROUP = {
  agent: { zh: '智能体运行策略', desc: '对话参数、执行、规划、记忆、安全与日志' },
  ai_router: { zh: '模型路由', desc: '上游模型定义、凭据、网关与超时策略' },
  'agent.defaults': { zh: '对话默认参数', desc: '新建会话、请求未指定模型时的默认行为' },
  'agent.executor': { zh: '执行与重试', desc: '单任务执行阶段的迭代、重试与压缩策略' },
  'agent.planner': { zh: '规划与重规划', desc: '计划树的深度与重规划上限' },
  'agent.root': { zh: '工作目录', desc: '会话根目录与任务默认落盘位置' },
  'agent.memory': { zh: '记忆系统', desc: '记忆后端、向量缓存与附件存储' },
  'agent.memory.recent': { zh: '最近对话注入', desc: '把最近几轮对话直接塞进记忆上下文' },
  'agent.memory.extract': { zh: '记忆提炼', desc: '从上下文里提炼记忆条目时的参数' },
  'agent.memory.attachments': { zh: '附件压缩与预算', desc: '附件体积阈值、图片压缩与文本入库预算' },
  'agent.safety': { zh: '安全策略', desc: '注入编排器的读写限制与自定义规则' },
  'agent.logging': { zh: '运行日志', desc: '编排器日志级别与落盘位置' },
  'agent.inspector': { zh: '复核检查官', desc: '检查官单次工具调用与并行上限' },
  'ai_router.defaults': { zh: '上游默认参数', desc: '请求上游模型时的默认采样与思考参数' },
  'ai_router.gateway': { zh: '网关与限流', desc: '超时、重试、排队等待与调试开关' },
  'ai_router.logging': { zh: '路由日志', desc: '上游调用日志是否落盘及目录' },
  'ai_router.models': { zh: '模型列表', desc: '每个模型一张卡，键名即前端可选的模型 ID' },
  'ai_router.auth': { zh: 'API Key 凭据', desc: '一把 Key 可被多个模型引用；改这里即对所有引用它的模型同时生效' },
};

const CFG_META = {
  'agent.defaults.model': { zh: '默认模型', desc: '必须引用下方模型列表中的 ID；未指定模型时用它' },
  'agent.defaults.thinking': { zh: '默认开启思考', desc: '新会话是否默认打开思考模式' },
  'agent.defaults.temperature': { zh: '采样温度', desc: '越高越发散，常用 0–2' },
  'agent.defaults.max_tokens': { zh: '单次最大输出', desc: '一次回复允许的最大输出 token' },
  'agent.defaults.top_p': { zh: '核采样 top_p', desc: '概率质量截断，通常 0.9–1' },
  'agent.defaults.context_max_length': { zh: '上下文长度上限', desc: '长内容（技能响应等）的截断判断阈值' },
  'agent.defaults.safe_verify_timeout': { zh: '确认等待超时', desc: '人在环确认最长等待秒数，超时按失败处理' },

  'agent.executor.max_retries': { zh: '执行重试上限', desc: '执行阶段失败重试次数' },
  'agent.executor.max_verify_retries': { zh: '校验重试上限', desc: '验收/校验阶段重试次数' },
  'agent.executor.max_tool_iterations': { zh: '单任务工具迭代上限', desc: '防止在单个任务里死循环' },
  'agent.executor.persist_size_threshold': { zh: '大内容落盘阈值', desc: '历史参数，当前实现未直接读取' },
  'agent.executor.history_compression_enabled': { zh: '历史压缩开关', desc: '超长会话是否自动压缩历史' },
  'agent.executor.history_compression_threshold_token': { zh: '压缩触发 token', desc: '历史超过该 token 数即压缩' },

  'agent.planner.max_depth': { zh: '计划树最大深度', desc: '递归拆解的上限层数' },
  'agent.planner.max_replan_limit': { zh: '最大重规划次数', desc: '计划失效后允许重排的次数' },
  'agent.planner.max_error_retry_cnt': { zh: '出错重试次数', desc: '规划与执行出错时的重试' },

  'agent.root.default_root_dir': { zh: '会话根目录', desc: '会话与项目根，产物默认落在这里' },
  'agent.root.default_workspace_dir': { zh: '默认工作目录', desc: '任务未指定落盘位置时写这里' },

  'agent.memory.backend': { zh: '记忆后端', desc: 'ai = SQLite + 向量（新实现）；legacy = 旧实现' },
  'agent.memory.model_cache_dir': { zh: '向量模型缓存', desc: '本地向量模型缓存目录' },
  'agent.memory.docstore_dir': { zh: '附件文档库', desc: '上传附件的 docstore 目录' },
  'agent.memory.recent.include_recent': { zh: '注入最近对话', desc: '是否把最近对话直接注入记忆上下文' },
  'agent.memory.recent.recent_n': { zh: '注入条数', desc: '注入最近多少轮对话' },
  'agent.memory.recent.recent_max_tokens': { zh: '注入 token 上限', desc: '最近对话注入的 token 预算' },
  'agent.memory.recent.recent_max_size': { zh: '注入字符上限', desc: '最近对话注入的原文字符预算' },
  'agent.memory.extract.max_context_chars': { zh: '提炼上下文长度', desc: '提炼记忆时送给 LLM 的字符数' },
  'agent.memory.extract.thinking_level': { zh: '提炼思考等级', desc: '记忆提炼调用的思考档位' },
  'agent.memory.extract.llm_query_enabled': { zh: 'LLM 生成检索词', desc: '关闭时用规则生成检索词' },
  'agent.memory.attachments.level1_bytes': { zh: '压缩阈值（字节）', desc: '附件总量超过即压缩（默认 20MB）' },
  'agent.memory.attachments.level2_bytes': { zh: '清理阈值（字节）', desc: '超过则丢弃最旧附件（默认 80MB）' },
  'agent.memory.attachments.image_max_edge': { zh: '图片最长边', desc: '图片附件压缩后的最长边像素' },
  'agent.memory.attachments.image_jpeg_quality': { zh: 'JPEG 质量', desc: '图片压缩质量，30–95' },
  'agent.memory.attachments.text_max_chars': { zh: '文本入库字符', desc: '文本附件入库保留的最大字符' },
  'agent.memory.attachments.recall_ref_chars': { zh: '引用段字符预算', desc: '附件内容进入记忆引用段的字符数' },

  'agent.safety.enable': { zh: '启用安全策略', desc: '是否向编排器注入安全提示' },
  'agent.safety.restricted_path': { zh: '禁止读写目录', desc: '该目录下不可读也不可写' },
  'agent.safety.readonly_path': { zh: '只读目录', desc: '可读不可改，配置后须真实存在' },
  'agent.safety.user_safety_config': { zh: '自定义安全规则', desc: '追加到安全策略里的规则文本' },

  'agent.logging.level': { zh: '日志级别', desc: 'full / compact / none' },
  'agent.logging.enable_thinking_log': { zh: '记录思考内容', desc: '是否把模型思考写进日志' },
  'agent.logging.goal_orchestrator_log_path': { zh: '日志目录', desc: '编排器日志落盘位置' },

  'agent.inspector.max_tool_calls': { zh: '检查官工具上限', desc: '单次复核最多调用几次工具' },
  'agent.inspector.max_parallel_calls': { zh: '并行调用上限', desc: '检查官工具并行上限' },

  'ai_router.defaults.reasoning_effort': { zh: '推理力度', desc: 'low / medium / high 等' },
  'ai_router.defaults.temperature': { zh: '上游温度', desc: '请求上游时的默认采样温度' },
  'ai_router.defaults.top_p': { zh: '上游 top_p', desc: '请求上游时的默认 top_p' },
  'ai_router.defaults.max_tokens': { zh: '上游最大输出', desc: '上游默认最大输出 token' },
  'ai_router.defaults.thinking_level': { zh: '思考等级', desc: '支持分档思考的模型使用' },
  'ai_router.defaults.enable_thinking': { zh: '上游默认开启思考', desc: '请求上游时默认是否带思考参数' },

  'ai_router.gateway.timeout': { zh: '上游超时（秒）', desc: '单次上游 HTTP 请求超时' },
  'ai_router.gateway.max_retries': { zh: '上游重试次数', desc: '上游失败重试上限' },
  'ai_router.gateway.max_wait_seconds': { zh: '限流等待上限', desc: '排队最长等待，超时强制放行并告警' },
  'ai_router.gateway.fake_streaming': { zh: '伪流式包装', desc: '把非流式响应包装成流式，内部调试用' },
  'ai_router.gateway.log_level': { zh: '路由日志级别', desc: 'full / compact / none' },
  'ai_router.gateway.persist_chunks': { zh: '分块落盘', desc: '是否把流式分块写入磁盘' },
  'ai_router.gateway.debug': { zh: '调试开关', desc: '输出路由层调试信息' },
  'ai_router.logging.persist_to_disk': { zh: '日志落盘', desc: '上游调用日志是否写文件' },
  'ai_router.logging.persist_path': { zh: '日志目录', desc: '路由日志落盘位置' },

  '.api_type': { zh: '接口类型', desc: '上游接口协议，如 chat_completions' },
  '.base_url': { zh: '上游地址', desc: '完整请求 URL' },
  '.model': { zh: '上游模型名', desc: '真正发给上游的模型标识' },
  '.auth': { zh: '引用凭据', desc: '填「API Key 凭据」里的名称，不是密钥本身；留空表示不鉴权' },
  '.supports_thinking': { zh: '支持思考', desc: '该模型是否接受思考参数' },
  '.extra_body': { zh: '附加请求字段', desc: '透传到上游请求体的额外字段（JSON）' },
  '.thinking_config': { zh: '思考参数形态', desc: '思考开关怎么写进请求体' },
  '.type': { zh: '参数形态', desc: 'boolean 等' },
  '.param_path': { zh: '开关字段名', desc: '思考开关写入请求体的字段' },
  '.supports_levels': { zh: '支持思考分档', desc: '是否可指定 low/medium/high' },
  '.enabled_value': { zh: '开启时写入值', desc: '开启思考时写进请求体的值' },
  '.multimodal': { zh: '模态能力声明', desc: '前端据此决定允许哪些附件类型' },
  '.image': { zh: '图片', desc: '允许图片输入' },
  '.audio': { zh: '音频', desc: '允许音频输入' },
  '.video': { zh: '视频', desc: '允许视频输入' },
  '.document': { zh: '文档', desc: '允许文档输入' },
  '.output_audio': { zh: '输出音频', desc: '模型可返回音频' },
};

function cfgAuthUsers() {
  const out = {};
  Object.keys(S.cfg.fields || {}).forEach((p) => {
    const m = /^ai_router\.models\.([^.]+)\.auth$/.exec(p);
    if (!m) return;
    const v = S.cfg.fields[p];
    if (!v) return;
    const k = String(v);
    (out[k] = out[k] || []).push(m[1]);
  });
  return out;
}

function cfgMeta(path) {
  if (CFG_META[path]) return CFG_META[path];
  const leaf = '.' + path.split('.').pop();
  return CFG_META[leaf] || { zh: path.split('.').pop(), desc: '' };
}

function cfgGroupMeta(path) {
  if (CFG_GROUP[path]) return CFG_GROUP[path];
  if (/^ai_router\.models\.[^.]+$/.test(path)) return { zh: '模型 ' + path.split('.').pop(), desc: '' };
  if (/\.thinking_config$/.test(path)) return { zh: '思考参数', desc: '思考开关怎么写进上游请求体' };
  if (/\.multimodal$/.test(path)) return { zh: '模态能力', desc: '该模型允许的输入/输出类型' };
  return { zh: path.split('.').pop(), desc: '' };
}

/* ---------------- 配置表单：按语义层级渲染（点号只作内部键，不出现在界面上） ---------------- */
const CFG_ORDER = {
  '': ['agent', 'ai_router'],
  agent: ['defaults', 'executor', 'planner', 'root', 'memory', 'safety', 'logging', 'inspector'],
  'agent.defaults': ['model', 'thinking', 'temperature', 'max_tokens', 'top_p', 'context_max_length', 'safe_verify_timeout'],
  'agent.executor': ['max_retries', 'max_verify_retries', 'max_tool_iterations', 'persist_size_threshold', 'history_compression_enabled', 'history_compression_threshold_token'],
  'agent.planner': ['max_depth', 'max_replan_limit', 'max_error_retry_cnt'],
  'agent.root': ['default_root_dir', 'default_workspace_dir'],
  'agent.memory': ['backend', 'model_cache_dir', 'docstore_dir', 'recent', 'extract', 'attachments'],
  'agent.memory.recent': ['include_recent', 'recent_n', 'recent_max_tokens', 'recent_max_size'],
  'agent.memory.extract': ['max_context_chars', 'thinking_level', 'llm_query_enabled'],
  'agent.memory.attachments': ['level1_bytes', 'level2_bytes', 'image_max_edge', 'image_jpeg_quality', 'text_max_chars', 'recall_ref_chars'],
  'agent.safety': ['enable', 'restricted_path', 'readonly_path', 'user_safety_config'],
  'agent.logging': ['level', 'enable_thinking_log', 'goal_orchestrator_log_path'],
  'agent.inspector': ['max_tool_calls', 'max_parallel_calls'],
  ai_router: ['defaults', 'gateway', 'logging', 'models', 'auth'],
  'ai_router.defaults': ['reasoning_effort', 'temperature', 'top_p', 'max_tokens', 'thinking_level', 'enable_thinking'],
  'ai_router.gateway': ['timeout', 'max_retries', 'max_wait_seconds', 'fake_streaming', 'log_level', 'persist_chunks', 'debug'],
  'ai_router.logging': ['persist_to_disk', 'persist_path'],
};
const CFG_MODEL_ORDER = ['api_type', 'base_url', 'model', 'auth', 'supports_thinking', 'thinking_config', 'multimodal', 'extra_body'];
const CFG_ENUMS = {
  'agent.logging.level': ['full', 'compact', 'none'],
  'ai_router.gateway.log_level': ['full', 'compact', 'none'],
  'agent.memory.backend': ['ai', 'legacy'],
  'ai_router.defaults.reasoning_effort': ['low', 'medium', 'high'],
  'agent.memory.extract.thinking_level': ['low', 'medium', 'high'],
  'ai_router.defaults.thinking_level': ['low', 'medium', 'high'],
};

function cfgBuildTree() {
  const root = { path: '', kids: {} };
  Object.keys(S.cfg.fields || {}).forEach((path) => {
    const segs = path.split('.');
    let cur = root;
    segs.forEach((s, i) => {
      cur.kids = cur.kids || {};
      if (!cur.kids[s]) cur.kids[s] = { seg: s, path: segs.slice(0, i + 1).join('.'), kids: {} };
      cur = cur.kids[s];
    });
    cur.value = S.cfg.fields[path];
  });
  return root;
}

function cfgSortKids(parent, names) {
  let ord = CFG_ORDER[parent] || (/^ai_router\.models\.[^.]+$/.test(parent) ? CFG_MODEL_ORDER : null);
  if (!ord && /\.thinking_config$/.test(parent)) ord = ['type', 'param_path', 'supports_levels', 'enabled_value'];
  if (!ord && /\.multimodal$/.test(parent)) ord = ['image', 'audio', 'video', 'document', 'output_audio'];
  if (!ord) return names.slice().sort();
  return names.slice().sort((a, b) => {
    const ia = ord.indexOf(a); const ib = ord.indexOf(b);
    if (ia < 0 && ib < 0) return a < b ? -1 : 1;
    if (ia < 0) return 1;
    if (ib < 0) return -1;
    return ia - ib;
  });
}

function cfgLeafDesc(path) {
  if (/^ai_router\.auth\.[^.]+$/.test(path)) {
    const name = path.split('.').pop();
    const users = cfgAuthUsers()[name] || [];
    return users.length
      ? `被 ${users.length} 个模型引用：${users.join('、')}（改这里即同时生效）`
      : '暂未被任何模型引用';
  }
  return cfgMeta(path).desc;
}

function cfgLeaf(path, val, depth) {
  const dirty = Object.prototype.hasOwnProperty.call(S.cfg.dirty, path);
  const bad = !!(S.guardKeys && S.guardKeys[path]);
  const meta = cfgMeta(path);
  const desc = cfgLeafDesc(path);
  if (/^ai_router\.auth\.[^.]+$/.test(path)) meta.zh = '凭据 ' + path.split('.').pop();
  const label = `<span class="cfg-k${dirty ? ' dirty' : ''}" title="${esc(path)}"><b>${esc(meta.zh)}</b>${desc ? `<i>${esc(desc)}</i>` : ''}</span>`;
  const secret = /^ai_router\.auth\.[^.]+$/.test(path);
  const cls = 'cfg-row' + (bad ? ' bad' : '') + (desc ? ' wide' : '');
  let v;
  if (secret) {
    const len = String(val == null ? '' : val).length;
    v = `<button type="button" class="cfg-secret" data-secret="${esc(path)}" title="点此输入新的 API Key；不点则保持原值不动">${len ? `已配置 · ${len} 字符` : '未配置 · 点此填写'}</button>`;
  } else if (path === 'agent.defaults.model') {
    const cur = String(val == null ? '' : val);
    const opts = cfgModels();
    if (cur && opts.indexOf(cur) < 0) opts.unshift(cur);
    v = `<select data-path="${esc(path)}" data-type="string">${opts.map((m) => `<option value="${esc(m)}"${m === cur ? ' selected' : ''}>${esc(m)}</option>`).join('')}</select>`;
  } else if (CFG_ENUMS[path]) {
    const cur = String(val == null ? '' : val);
    const opts = CFG_ENUMS[path].slice();
    if (cur && opts.indexOf(cur) < 0) opts.unshift(cur);
    v = `<select data-path="${esc(path)}" data-type="string">${opts.map((m) => `<option value="${esc(m)}"${m === cur ? ' selected' : ''}>${esc(m)}</option>`).join('')}</select>`;
  } else if (/\.auth$/.test(path)) {
    const cur = String(val == null ? '' : val);
    const names = Object.keys(cfgAuthUsers()).concat(
      Object.keys(S.cfg.fields).filter((p) => /^ai_router\.auth\./.test(p)).map((p) => p.slice('ai_router.auth.'.length))
    ).filter((x, i, a) => a.indexOf(x) === i).sort();
    if (cur && names.indexOf(cur) < 0) names.unshift(cur);
    v = `<select data-path="${esc(path)}" data-type="string"><option value=""${cur ? '' : ' selected'}>不使用凭据</option>${names.map((n) => `<option value="${esc(n)}"${n === cur ? ' selected' : ''}>${esc(n)}</option>`).join('')}</select>`;
  } else if (typeof val === 'boolean') {
    v = `<label class="sw"><input type="checkbox" data-path="${esc(path)}" data-type="bool"${val ? ' checked' : ''}><i></i></label>`;
  } else if (typeof val === 'number') {
    v = `<input type="number" data-path="${esc(path)}" data-type="number" value="${esc(val)}" class="${dirty ? 'dirty' : ''}">`;
  } else if (val === null || val === undefined || typeof val === 'object') {
    const txt = val === null || val === undefined ? 'null' : Array.isArray(val) ? `[ ${val.length} 项 ]` : '{ … }';
    v = `<span class="cfg-complex" data-json="${esc(path)}" title="点击编辑该子结构">${esc(txt)}</span>`;
  } else {
    v = `<input type="text" data-path="${esc(path)}" data-type="string" value="${esc(val)}" class="${dirty ? 'dirty' : ''}" spellcheck="false">`;
  }
  return `<div class="${cls}">${label}<span class="cfg-v">${v}</span>${cfgBadNote(path)}</div>`;
}

function cfgModelChips(id) {
  const f = S.cfg.fields;
  const auth = f['ai_router.models.' + id + '.auth'];
  const chips = [];
  if (auth) {
    const n = (cfgAuthUsers()[String(auth)] || []).length;
    chips.push(`<span class="cfg-chip" data-goto="ai_router.auth.${esc(auth)}">凭据 ${esc(auth)}${n > 1 ? ` · 共 ${n} 个模型共用` : ''}</span>`);
  } else {
    chips.push('<span class="cfg-chip dim">不鉴权</span>');
  }
  if (f['ai_router.models.' + id + '.supports_thinking'] === true) chips.push('<span class="cfg-chip dim">支持思考</span>');
  const mods = [['image', '图片'], ['audio', '音频'], ['video', '视频'], ['document', '文档'], ['output_audio', '输出音频']]
    .filter(([k]) => f['ai_router.models.' + id + '.multimodal.' + k] === true).map(([, z]) => z);
  if (mods.length) chips.push(`<span class="cfg-chip dim">${mods.join(' · ')}</span>`);
  return `<div class="cfg-chips">${chips.join('')}</div>`;
}

function cfgRenderNode(node, depth, q) {
  const names = cfgSortKids(node.path, Object.keys(node.kids || {}));
  if (!names.length) {
    if (q) {
      const meta = cfgMeta(node.path);
      if ((meta.zh + ' ' + cfgLeafDesc(node.path) + ' ' + node.path).toLowerCase().indexOf(q) < 0) return '';
    }
    return cfgLeaf(node.path, node.value, depth);
  }
  const gm = cfgGroupMeta(node.path);
  const gHit = q && ((gm.zh + ' ' + (gm.desc || '')).toLowerCase().indexOf(q) >= 0);
  const inner = names.map((k) => cfgRenderNode(node.kids[k], depth + 1, gHit ? '' : q)).filter(Boolean).join('');
  if (!inner) return '';
  const open = q ? true : !!S.cfg.opened[node.path];
  const isModel = /^ai_router\.models\.[^.]+$/.test(node.path);
  return `<div class="cfg-group${open ? ' open' : ''}" data-g="${esc(node.path)}">
    <div class="cfg-gh"><span class="cv">▸</span><span class="nm">${esc(gm.zh)}</span>${gm.desc ? `<span class="cfg-gd">${esc(gm.desc)}</span>` : ''}<span class="n">${names.length}</span></div>
    ${isModel ? cfgModelChips(node.path.split('.').pop()) : ''}
    <div class="cfg-body">${inner}</div>
  </div>`;
}

/* 配置分组展开状态：默认全收起，只记住用户手动展开过的 */
function cfgOpenedLoad() {
  try {
    const raw = localStorage.getItem(LS.cfgOpen);
    const o = raw ? JSON.parse(raw) : {};
    return o && typeof o === 'object' ? o : {};
  } catch (e) { return {}; }
}

function cfgOpenedSave() {
  try {
    const o = {};
    Object.keys(S.cfg.opened || {}).forEach((k) => { if (S.cfg.opened[k]) o[k] = 1; });
    localStorage.setItem(LS.cfgOpen, JSON.stringify(o));
  } catch (e) { /* 隐私模式忽略 */ }
}

function renderCfgForm() {
  const host = $('#cfgForm');
  const fields = S.cfg.fields || {};
  if (!S.cfg.opened) S.cfg.opened = cfgOpenedLoad();
  if (S.cfg.q == null) S.cfg.q = '';
  if (!Object.keys(fields).length) { host.innerHTML = '<div class="empty-mini">暂无配置项</div>'; return; }
  if (host && !$('#cfgSearch')) {
    const wrap = el('div', 'cfg-search');
    wrap.innerHTML = `<input id="cfgSearch" placeholder="搜配置项：温度 / key / 附件 / 重试…" spellcheck="false">`;
    host.parentNode.insertBefore(wrap, host);
    let timer = 0;
    wrap.querySelector('#cfgSearch').addEventListener('input', (ev) => {
      S.cfg.q = ev.target.value;
      clearTimeout(timer);
      timer = setTimeout(renderCfgForm, 160);
    });
  }
  const q = (S.cfg.q || '').trim().toLowerCase();
  const tree = cfgBuildTree();
  const html = cfgSortKids('', Object.keys(tree.kids)).map((k) => cfgRenderNode(tree.kids[k], 0, q)).filter(Boolean).join('');
  host.innerHTML = html || '<div class="empty-mini">没有匹配的配置项</div>';
  bindCfgForm();
  cfgOpenedSave();
  updateCfgDirty();
}

function updateCfgDirty() {
  const n = Object.keys(S.cfg.dirty).length;
  $('#cfgDirty').textContent = n ? `${n} 项未保存` : '';
}

function markCfgDirty(path, val) {
  if (S.cfg.fields[path] === val) delete S.cfg.dirty[path];
  else S.cfg.dirty[path] = val;
  updateCfgDirty();
}

function bindCfgForm() {
  $$('#cfgForm .cfg-gh').forEach((h) => {
    h.addEventListener('click', () => {
      const g = h.parentElement;
      g.classList.toggle('open');
      S.cfg.opened[g.dataset.g] = g.classList.contains('open') ? 1 : 0;
      cfgOpenedSave();
    });
  });
  $$('#cfgForm [data-path]').forEach((inp) => {
    const path = inp.dataset.path;
    const type = inp.dataset.type;
    const handler = () => {
      let v = inp.value;
      if (type === 'bool') v = inp.checked;
      else if (type === 'number') { v = Number(inp.value); if (!isFinite(v)) return; }
      else if (inp.tagName === 'SELECT') v = inp.value;
      markCfgDirty(path, v);
      inp.classList.toggle('dirty', Object.prototype.hasOwnProperty.call(S.cfg.dirty, path));
      const label = inp.closest('.cfg-row').querySelector('.cfg-k');
      if (label) label.classList.toggle('dirty', Object.prototype.hasOwnProperty.call(S.cfg.dirty, path));
    };
    inp.addEventListener(inp.tagName === 'SELECT' ? 'change' : 'input', handler);
    if (inp.type === 'checkbox') inp.addEventListener('change', handler);
  });
  $$('#cfgForm .cfg-secret').forEach((btn) => {
    btn.addEventListener('click', () => {
      const path = btn.dataset.secret;
      const wrap = btn.parentElement;
      wrap.innerHTML = `<input type="password" class="cfg-secret-in" data-path="${esc(path)}" data-type="secret"
        placeholder="输入新 Key（留空=不改）" spellcheck="false" autocomplete="off">`;
      const inp = wrap.querySelector('input');
      inp.focus();
      inp.addEventListener('input', () => {
        const v = inp.value;
        if (!v) { delete S.cfg.dirty[path]; } else { S.cfg.dirty[path] = v; }
        updateCfgDirty();
        const label = inp.closest('.cfg-row').querySelector('.cfg-k');
        if (label) label.classList.toggle('dirty', !!v);
      });
    });
  });
  $$('#cfgForm .cfg-complex').forEach((btn) => {
    btn.addEventListener('click', () => editCfgJson(btn.dataset.json));
  });
  $$('#cfgForm [data-goto]').forEach((chip) => {
    chip.addEventListener('click', (ev) => {
      ev.stopPropagation();
      const path = chip.dataset.goto;
      S.cfg.q = '';
      const box = $('#cfgSearch'); if (box) box.value = '';
      S.cfg.opened[path] = 1;
      const parent = path.split('.').slice(0, -1).join('.');
      for (let p = parent; p; p = p.split('.').slice(0, -1).join('.')) S.cfg.opened[p] = 1;
      renderCfgForm();
      const el2 = document.querySelector(`#cfgForm .cfg-group[data-g="${path}"]`);
      if (el2) el2.scrollIntoView({ block: 'center', behavior: 'smooth' });
    });
  });
}

function editCfgJson(path) {
  const val = S.cfg.fields[path];
  dialog({
    title: path,
    subtitle: '直接编辑该子结构的 JSON',
    wide: true,
    body: `<div class="field"><textarea id="cfgJsonEdit" spellcheck="false" style="min-height:200px;font-family:var(--mono);font-size:11.5px">${esc(JSON.stringify(val, null, 2))}</textarea></div>`,
    actions: [{ id: 'cancel', label: '取消', variant: 'secondary' }, { id: 'ok', label: '应用', variant: 'primary' }],
    onAction: async (aid, ctx) => {
      if (aid !== 'ok') { ctx.close(); return; }
      let parsed;
      try { parsed = JSON.parse($('#cfgJsonEdit').value); } catch (e) { toast('JSON 解析失败：' + e.message, 'err'); return; }
      markCfgDirty(path, parsed);
      ctx.close();
    },
  });
}

function renderModelSelect() {
  const sel = $('#modelSelect');
  const cur = S.cfg.fields['agent.defaults.model'] || ''; // 这里显示后端真正生效的默认模型
  const list = cfgModels();
  if (cur && list.indexOf(String(cur)) < 0) list.unshift(String(cur));
  sel.innerHTML = list.length
    ? list.map((m) => `<option value="${esc(m)}"${m === String(cur) ? ' selected' : ''}>${esc(m)}</option>`).join('')
    : '<option value="">（无可用模型）</option>';
  const ovTip = $('#modelOvTip');
  if (ovTip) {
    if (S.model && cur && S.model !== cur) {
      ovTip.classList.remove('hide');
      ovTip.innerHTML = `本机覆盖中：<b>${esc(S.model)}</b>（后端默认 ${esc(cur)}）<button type="button" id="modelOvReset">撤销</button>`;
      ovTip.querySelector('#modelOvReset').addEventListener('click', resetModelOverride);
    } else {
      ovTip.classList.add('hide');
      ovTip.innerHTML = '';
    }
  }
  renderModelChip();
  renderCfgQuick();
}

function resetModelOverride() {
  S.model = '';
  localStorage.removeItem(LS.model);
  closeModelPop();
  toast('已撤销本机模型覆盖，跟随后端默认模型', 'ok');
  renderModelSelect();
  renderModelChip();
}

/* ---------------- 常用配置：模型 + API Key 前置到输入框旁 ---------------- */
function curModel() {
  return String(S.model || S.cfg.fields['agent.defaults.model'] || '');
}

function authKeyState(name) {
  const v = String(S.cfg.fields['ai_router.auth.' + name] == null ? '' : S.cfg.fields['ai_router.auth.' + name]);
  if (!v) return 'empty';
  if (/^YOUR_/.test(v)) return 'placeholder';
  return 'ok';
}

function renderModelChip() {
  const btn = $('#modelChip');
  const label = $('#modelChipLabel');
  if (!btn || !label) return;
  const def = String(S.cfg.fields['agent.defaults.model'] || '');
  const m = curModel();
  const ov = !!(S.model && def && S.model !== def);
  label.textContent = m || '选择模型';
  const auth = S.cfg.fields['ai_router.models.' + m + '.auth'];
  const st = auth ? authKeyState(String(auth)) : 'none';
  const bad = st === 'empty' || st === 'placeholder';
  btn.classList.toggle('bad', bad);
  btn.classList.toggle('override', ov);
  btn.title = bad
    ? `当前模型 ${m} 引用的凭据 ${auth} 未填真实 Key（点此切换模型或去配置）`
    : `当前模型 ${m}${auth ? ' · 凭据 ' + auth : ' · 不鉴权'}${ov ? `（本机手动覆盖默认 ${def}）` : ''}（点此切换）`;
}

function authNames() {
  return Object.keys(S.cfg.fields)
    .filter((p) => /^ai_router\.auth\./.test(p))
    .map((p) => p.slice('ai_router.auth.'.length));
}

function authUsersOf(name) {
  return cfgModels().filter((m) => String(S.cfg.fields['ai_router.models.' + m + '.auth'] || '') === name);
}

/* 每个模型选一条凭据 */
function authSelectHtml(m) {
  const curAuth = String(S.cfg.fields['ai_router.models.' + m + '.auth'] || '');
  const names = authNames();
  const opts = [''].concat(names).map((a) => {
    if (!a) return `<option value=""${curAuth ? '' : ' selected'}>不鉴权</option>`;
    const ok = authKeyState(a) === 'ok';
    return `<option value="${esc(a)}"${a === curAuth ? ' selected' : ''}>${esc(a + (ok ? '' : '（待填）'))}</option>`;
  }).join('');
  const bad = curAuth && authKeyState(curAuth) !== 'ok';
  return `<select class="mp-auth-sel${bad ? ' bad' : ''}" data-auth-model="${esc(m)}" title="该模型使用的凭据">${opts}</select>`;
}

/* Key 编辑器：多条凭据 + 新增，弹层与配置面板共用 */
function keyEditorHtml() {
  const names = authNames();
  const bads = names.filter((n) => authKeyState(n) !== 'ok');
  const cards = names.map((name) => {
    const st = authKeyState(name);
    const raw = String(S.cfg.fields['ai_router.auth.' + name] == null ? '' : S.cfg.fields['ai_router.auth.' + name]);
    const meta = st === 'ok' ? `已配置 · ${raw.length} 字符` : st === 'placeholder' ? '仍是占位符' : '未填写';
    const users = authUsersOf(name);
    return `<div class="keycard${st === 'ok' ? '' : ' bad'}">
      <div class="keycard-top">
        <span class="keycard-n">${esc(name)}</span>
        <span class="keycard-meta">${meta}</span>
      </div>
      <div class="keycard-use">${users.length ? `用于 ${users.map((x) => esc(x)).join('、')}` : '暂未被任何模型引用'}</div>
      <div class="keycard-row">
        <input class="keycard-in" type="password" data-key-in="${esc(name)}" autocomplete="off" spellcheck="false"
          placeholder="${st === 'ok' ? '粘贴新 Key 可替换（留空不改）' : '粘贴真实 Key 后点保存'}">
        <button class="keycard-save" data-save-key="${esc(name)}">保存</button>
      </div>
    </div>`;
  }).join('');
  return `<div class="keysec">
    <div class="keysec-h"><b>API Key</b>可配多条凭据，每个模型在上方各选一条${bads.length ? ` · ${bads.length} 个待填` : ''}</div>
    ${cards || '<div class="keycard-use" style="padding:0 2px 6px">还没有凭据，先在下面加一条</div>'}
    <div class="keycard keycard-new">
      <div class="keycard-row">
        <input class="keycard-in" data-new-name placeholder="新凭据名，如 deepseek2" autocomplete="off" spellcheck="false">
      </div>
      <div class="keycard-row">
        <input class="keycard-in" type="password" data-new-key placeholder="粘贴这条凭据的 Key" autocomplete="off" spellcheck="false">
        <button class="keycard-save" data-new-save="1">添加</button>
      </div>
    </div>
  </div>`;
}

function renderModelPop() {
  const pop = $('#modelPop');
  if (!pop) return;
  const models = cfgModels();
  const cur = curModel();
  const def = String(S.cfg.fields['agent.defaults.model'] || '');
  const rows = models.length ? models.map((m) => `<div class="mp-item${m === cur ? ' on' : ''}">
      <button class="mp-pick" data-m="${esc(m)}" title="设为默认模型"><span class="mp-n">${esc(m)}</span></button>
      ${m === def ? '<span class="mp-def">默认</span>' : ''}
      ${authSelectHtml(m)}
      ${m === cur ? '<span class="mp-ck">✓</span>' : ''}
    </div>`).join('') : '<div class="empty-mini">配置里还没有模型</div>';
  const ov = !!(S.model && def && S.model !== def);
  pop.innerHTML = `<div class="mp-h"><b>默认模型</b>点模型名即切换生效
      <span class="mp-x">${ov ? `<button class="mp-reset" data-reset="1">撤销本机覆盖</button>` : `${models.length} 个可选`}</span></div>
    <div class="mp-list">${rows}</div>
    ${keyEditorHtml()}`;
}

/* 给模型切换凭据 */
async function setModelAuth(m, auth) {
  const key = 'ai_router.models.' + m + '.auth';
  try {
    const r = await API.putConfig({ updates: { [key]: auth }, save_to_file: true });
    const failed = r && r.failed_fields ? Object.keys(r.failed_fields) : [];
    if (failed.length) throw new Error(String(r.failed_fields[failed[0]] || '后端拒绝了这次写入'));
    toast(auth ? `${m} 改用凭据 ${auth}` : `${m} 改为不鉴权`, 'ok');
    await loadConfig();
    renderModelChip();
    renderModelPop();
    renderCfgQuick();
    if (S.pane === 'config') renderCfgForm();
    if (typeof refreshHealth === 'function') refreshHealth();
  } catch (e) {
    toast('切换凭据失败：' + (e && e.message ? e.message : e), 'err', 6000);
    await loadConfig();
    renderModelPop();
    renderCfgQuick();
  }
}

/* 新增一条凭据（name + key 一起写） */
async function addAuthKey(nameEl, keyEl, btn) {
  const name = String((nameEl && nameEl.value) || '').trim();
  const val = String((keyEl && keyEl.value) || '').trim();
  if (!/^[A-Za-z0-9_-]{1,40}$/.test(name)) { toast('凭据名只能用字母、数字、下划线、短横线', 'err', 5000); if (nameEl) nameEl.focus(); return; }
  if (authNames().indexOf(name) >= 0) { toast('凭据 ' + name + ' 已存在，直接在上面那条里改 Key', 'err', 5000); if (nameEl) nameEl.focus(); return; }
  if (!val || /^YOUR_/.test(val)) { toast('请填真实 Key 再添加', 'err', 5000); if (keyEl) keyEl.focus(); return; }
  const old = btn ? btn.textContent : '';
  if (btn) { btn.disabled = true; btn.textContent = '添加中'; }
  try {
    const r = await API.putConfig({ updates: { ['ai_router.auth.' + name]: val }, save_to_file: true });
    const failed = r && r.failed_fields ? Object.keys(r.failed_fields) : [];
    if (failed.length) throw new Error(String(r.failed_fields[failed[0]] || '后端拒绝了这次写入'));
    toast('已新增凭据 ' + name + '，可在模型右侧选中它', 'ok');
    await loadConfig();
    renderModelChip();
    renderModelPop();
    renderCfgQuick();
    if (S.pane === 'config') renderCfgForm();
    if (typeof refreshHealth === 'function') refreshHealth();
  } catch (e) {
    toast('新增凭据失败：' + (e && e.message ? e.message : e), 'err', 6000);
    if (btn) { btn.disabled = false; btn.textContent = old; }
  }
}

/* 保存已有凭据的 Key */
async function saveAuthKey(name, input, btn) {
  const v = String((input && input.value) || '').trim();
  if (!v) { toast('先粘贴 Key 再保存', 'info'); if (input) input.focus(); return; }
  if (/^YOUR_/.test(v)) { toast('这仍是占位符，请填真实 Key', 'err', 5000); if (input) input.focus(); return; }
  const old = btn ? btn.textContent : '';
  if (btn) { btn.disabled = true; btn.textContent = '保存中'; }
  try {
    const r = await API.putConfig({ updates: { ['ai_router.auth.' + name]: v }, save_to_file: true });
    const failed = r && r.failed_fields ? Object.keys(r.failed_fields) : [];
    if (failed.length) throw new Error(String(r.failed_fields[failed[0]] || '后端拒绝了这次写入'));
    toast('已保存凭据 ' + name, 'ok');
    await loadConfig();
    renderModelChip();
    renderModelPop();
    renderCfgQuick();
    if (S.pane === 'config') renderCfgForm();
    if (typeof refreshHealth === 'function') refreshHealth();
  } catch (e) {
    toast('Key 保存失败：' + (e && e.message ? e.message : e), 'err', 6000);
    if (btn) { btn.disabled = false; btn.textContent = old; }
  }
}

async function openModelPop() {
  const pop = $('#modelPop');
  if (!pop) return;
  if (!Object.keys(S.cfg.fields || {}).length) { await loadConfig(); }
  renderModelPop();
  pop.classList.remove('hide');
  $('#modelChip') && $('#modelChip').classList.add('on');
}

function closeModelPop() {
  const pop = $('#modelPop');
  if (pop) pop.classList.add('hide');
  $('#modelChip') && $('#modelChip').classList.remove('on');
}

async function applyDefaultModel(m) {
  if (!m) return;
  try {
    await API.setModel(m);
  } catch (e) {
    toast('默认模型切换失败：' + e.message, 'err', 6000);
    return;
  }
  S.model = m;
  localStorage.setItem(LS.model, m);
  toast('默认模型已切换为 ' + m, 'ok');
  await loadConfig();
  renderModelPop();
  renderModelSelect();
  renderModelChip();
}

function jumpCfgGroup(path) {
  setPane('config');
  const go = () => {
    if (S.cfg.q) { S.cfg.q = ''; const sb = $('#cfgSearch'); if (sb) sb.value = ''; }
    for (let p = path; p; p = p.split('.').slice(0, -1).join('.')) S.cfg.opened[p] = 1;
    renderCfgForm();
    const el2 = document.querySelector(`#cfgForm .cfg-group[data-g="${path}"]`);
    if (el2) {
      el2.scrollIntoView({ block: 'center', behavior: 'smooth' });
      el2.classList.add('cfg-flash');
      setTimeout(() => el2.classList.remove('cfg-flash'), 1500);
    }
  };
  if (!Object.keys(S.cfg.fields || {}).length) loadConfig().then(go);
  else go();
}

function renderCfgQuick() {
  const host = $('#cfgQuick');
  if (!host) return;
  const models = cfgModels();
  const cur = curModel() || '';
  const def = String(S.cfg.fields['agent.defaults.model'] || '');
  const opts = models.map((m) => `<option value="${esc(m)}"${m === cur ? ' selected' : ''}>${esc(m)}</option>`).join('');
  host.innerHTML = `<div class="qc-card">
      <div class="qc-h">常用配置<span>改完点「应用 / 保存」立即写回</span></div>
      <div class="qc-row">
        <span class="qc-lab">模型</span>
        <select class="qc-sel" id="qcModel">${opts || '<option value="">—</option>'}</select>
        <button class="qc-btn" id="qcModelSave">应用</button>
      </div>
      <div class="qc-meta">当前生效 ${esc(cur || '—')}${def && cur !== def ? ` · 本机覆盖（后端默认 ${esc(def)}）` : ''}</div>
      <div class="qc-row">
        <span class="qc-lab">凭据</span>
        ${cur ? authSelectHtml(cur) : '<span class="qc-meta">先选模型</span>'}
      </div>
      ${keyEditorHtml()}
    </div>`;
}

async function loadConfig() {
  const host = $('#cfgForm');
  if (host) host.innerHTML = '<div class="skel"></div><div class="skel" style="width:72%"></div>';
  try {
    const d = await API.getConfig('?full=true');
    const raw = d && d.config ? d.config : d;
    S.cfg.raw = raw;
    S.cfg.fields = cfgFlatten(raw);
    if (d && d.config_guard) paintGuard(d.config_guard);
    renderCfgForm();
    renderModelSelect();
    if (!S.cfg.json) $('#cfgJsonBox').classList.add('hide');
  } catch (e) {
    if (host) host.innerHTML = `<div class="empty-mini" style="color:var(--danger)">${esc(e.message)}</div>`;
    toast('读取配置失败：' + e.message, 'err');
  }
}

async function saveConfig() {
  let updates = S.cfg.dirty;
  if (S.cfg.json) {
    let obj;
    try { obj = JSON.parse($('#cfgText').value || '{}'); }
    catch (e) { toast('JSON 解析失败：' + e.message, 'err'); return; }
    const flat = cfgFlatten(obj);
    updates = {};
    Object.keys(flat).forEach((p) => {
      if (JSON.stringify(flat[p]) !== JSON.stringify(S.cfg.fields[p])) updates[p] = flat[p];
    });
    const gone = Object.keys(S.cfg.fields).filter((p) => !Object.prototype.hasOwnProperty.call(flat, p));
    if (gone.length) toast(`JSON 视图缺少 ${gone.length} 项，将保持原值`, 'warn');
  }
  const n = Object.keys(updates).length;
  if (!n) { toast('没有改动'); return; }
  try {
    const d = await API.putConfig({ updates, save_to_file: true });
    S.cfg.dirty = {};
    const g = d && d.config_guard;
    if (g) paintGuard(g);
    const failed = (d && d.failed_fields) || [];
    toast(failed.length ? `已提交 ${n} 项，${failed.length} 项失败` : `已保存 ${n} 项`, failed.length ? 'err' : 'ok');
    await loadConfig();
    // 回读校验：运行时生效不等于已落盘（后端 save_to_file 可能未实现）
    try {
      const back = await API.getConfig('?full=true');
      const after = cfgFlatten(back && back.config ? back.config : back);
      const lost = Object.keys(updates).filter((p) => JSON.stringify(after[p]) !== JSON.stringify(updates[p]));
      if (lost.length) toast(`已应用到运行时，但 ${lost.length} 项未写入配置文件（后端 save_to_file 未生效）`, 'warn', 6500);
    } catch (_) { }
    refreshHealth();
  } catch (e) { toast(e.message, 'err'); }
}

function toggleCfgJson() {
  S.cfg.json = !S.cfg.json;
  const box = $('#cfgJsonBox');
  box.classList.toggle('hide', !S.cfg.json);
  $('#cfgJsonBtn').classList.toggle('on', S.cfg.json);
  if (S.cfg.json) {
    $('#cfgText').value = JSON.stringify(S.cfg.raw || {}, null, 2);
  }
}

/* ------------------------------ 健康 ------------------------------ */
async function refreshHealth() {
  try {
    const d = await API.health();
    S.health = { state: 'ok', data: d, lastAt: Date.now() };
    if (!S.running) setStatus('ok', '已连接');
    if (d && d.config_guard) paintGuard(d.config_guard);
    return d;
  } catch (e) {
    S.health = { state: e.status === 401 ? 'warn' : 'bad', data: null, lastAt: Date.now() };
    if (!S.running) setStatus(e.status === 401 ? 'warn' : 'bad', e.status === 401 ? '需鉴权' : '未连接');
    return null;
  }
}

/* ------------------------------ 设置 ------------------------------ */
function openSettings() {
  dialog({
    title: '连接与偏好',
    subtitle: '协议面 /agent · 允许独立域名前端跨域',
    wide: true,
    body: `<div class="form">
      <div class="field"><label>后端地址</label>
        <input id="setBase" placeholder="https://www.sweetmido.cn 或 http://127.0.0.1:5000" spellcheck="false" value="${esc(S.base)}">
        <div class="hint">留空表示与当前页面同源。填根地址即可，无需带 /agent。</div></div>
      <div class="field"><label>访问令牌</label>
        <input id="setToken" type="password" placeholder="SFA_AGENT_API_TOKEN（留空表示后端未开鉴权）" spellcheck="false" value="${esc(S.token)}"></div>
      <div class="field"><label>默认模型</label>
        <input id="setModel" placeholder="留空用后端默认" spellcheck="false" value="${esc(S.model)}">
        <div class="hint">对话恒为 SSE 事件流（协议无流式/同步开关），正式回复只取 done.reply</div></div>
    </div>`,
    actions: [
      { id: 'cancel', label: '取消', variant: 'secondary' },
      { id: 'test', label: '测试连接', variant: 'secondary' },
      { id: 'save', label: '保存并重连', variant: 'primary' },
    ],
    onAction: async (aid, ctx) => {
      if (aid === 'cancel') { ctx.close(); return; }
      const base = $('#setBase').value.trim().replace(/\/+$/, '');
      const token = $('#setToken').value.trim();
      if (aid === 'test') {
        const backup = { base: S.base, token: S.token };
        S.base = base; S.token = token;
        const d = await refreshHealth();
        S.base = backup.base; S.token = backup.token;
        toast(d ? `连接成功 · 网关 ${d.gateway || '—'}` : '连接失败，请检查地址与令牌', d ? 'ok' : 'err');
        return;
      }
      S.base = base;
      S.token = token;
      S.model = $('#setModel').value.trim();
      localStorage.setItem(LS.base, S.base);
      localStorage.setItem(LS.token, S.token);
      localStorage.setItem(LS.model, S.model);
      ctx.close();
      syncComposer();
      const ok = await refreshHealth();
      if (ok) { await loadSessions(true); if (S.sessionId) openSession(S.sessionId); }
      toast('设置已保存', 'ok');
    },
  });
}

/* ------------------------------ 附件 ------------------------------ */
function fileToAttachment(file) {
  return new Promise((resolve, reject) => {
    const isImg = /^image\//.test(file.type);
    if (file.size > 8 * 1024 * 1024) { reject(mkErr(`${file.name} 超过 8MB`, 'too_large')); return; }
    const fr = new FileReader();
    fr.onload = () => {
      const dataUrl = String(fr.result || '');
      resolve({
        id: uid(),
        name: file.name,
        kind: isImg ? 'image' : 'file',
        mime: file.type || 'application/octet-stream',
        dataUrl,
        size: file.size,
      });
    };
    fr.onerror = () => reject(mkErr('读取文件失败', 'read_fail'));
    fr.readAsDataURL(file);
  });
}

function renderAttachments() {
  const strip = $('#attachStrip');
  strip.innerHTML = '';
  strip.classList.toggle('on', S.attachments.length > 0);
  S.attachments.forEach((a) => {
    const n = el('div', 'att');
    n.innerHTML = `${a.kind === 'image' ? `<img src="${a.dataUrl}" alt="">` : icon('copy', 11)}
      <span class="nm">${esc(a.name)}</span>
      <button title="移除">${icon('x', 10)}</button>`;
    n.querySelector('button').addEventListener('click', () => {
      S.attachments = S.attachments.filter((x) => x.id !== a.id);
      renderAttachments();
      syncComposer();
    });
    strip.appendChild(n);
  });
}

/* ------------------------------ "/" 指令提示 ------------------------------ */
const FALLBACK_CMDS = [
  {
    command: '/mock', scope: 'protocol',
    summary: '单任务流契约自检：全场景压力回放，覆盖单任务流事件类型与 assistant_message 三种形态（树状拆解见 /mock-tree）',
    prompt: '预览完整事件流（进度 / 中途产物 / 工具 / 用量 / 排队 / 终态）',
    expect_events: ['thinking', 'content', 'tool_progress', 'usage', 'queued_plan', 'final', 'done'],
    llm: false, writes_memory: false,
  },
  {
    command: '/mock-tree', scope: 'protocol',
    summary: '任务树契约自检：回放深度 5、非对称分支的树状拆解序列与 2 条中途阶段产物',
    prompt: '预览任务树拆解（深度 5 / 非对称分支）',
    expect_events: ['thinking', 'tree', 'tool_progress', 'done'],
    llm: false, writes_memory: false,
  },
];
const QS = new URLSearchParams(location.search);
const SLASH = { list: FALLBACK_CMDS.slice(), scope: 'protocol', showAll: false, open: false, idx: 0, items: [] };

async function loadCommands() {
  SLASH.showAll = QS.get('verify') === '1';
  S.cmdsLoaded = true;
  // 权威清单仅由验收服务提供（真后端未实现该端点），普通模式用内置 protocol 清单，避免无谓报错
  if (!SLASH.showAll) return;
  try {
    const r = await fetch((S.base || '') + '/__protocol_commands', { credentials: 'omit' });
    if (!r.ok) return;
    const j = await r.json();
    const arr = Array.isArray(j.commands) ? j.commands : (Array.isArray(j) ? j : null);
    if (arr && arr.length) {
      SLASH.list = arr;
      if (j.slash_prompt_scope) SLASH.scope = j.slash_prompt_scope;
    }
  } catch (_) { /* 保持内置清单 */ }
}

function isKnownCommand(v) {
  const t = String(v || '').trim();
  return SLASH.list.some((c) => c.command === t);
}

function slashCandidates() {
  const v = $('#input').value;
  if (!v.startsWith('/') || /\s/.test(v)) return [];
  const kw = v.slice(1).toLowerCase();
  return SLASH.list.filter((c) => {
    if (!SLASH.showAll && c.scope !== SLASH.scope) return false;
    return !kw || String(c.command).toLowerCase().indexOf(kw) >= 0;
  });
}

function renderSlash() {
  const box = $('#slashPop');
  if (!box) return;
  const items = slashCandidates();
  SLASH.items = items;
  if (!items.length) { closeSlash(); return; }
  if (SLASH.idx >= items.length) SLASH.idx = 0;
  const rows = items.map((c, i) => `
    <div class="slash-it${i === SLASH.idx ? ' on' : ''}" data-i="${i}">
      <span class="c">${esc(c.command)}</span>
      <span class="s">${esc(c.prompt || c.summary || '')}</span>
      <span class="g">${c.scope === 'protocol' ? '协议内置' : '仅验收'}</span>
    </div>`).join('');
  box.innerHTML = `<div class="slash-hd">可支持指令<span class="n">↑↓ 选择 · Enter/Tab 补全 · Ctrl+Enter 发送</span></div>${rows}`;
  box.classList.add('on');
  SLASH.open = true;
  $$('.slash-it', box).forEach((row) => {
    row.addEventListener('mousedown', (e) => {
      e.preventDefault();
      pickSlash(SLASH.items[Number(row.dataset.i)]);
    });
  });
}

function closeSlash() {
  SLASH.open = false;
  SLASH.idx = 0;
  const box = $('#slashPop');
  if (box) { box.classList.remove('on'); box.innerHTML = ''; }
}

function pickSlash(c) {
  if (!c) return;
  const input = $('#input');
  input.value = c.command;
  syncComposer();
  closeSlash();
  input.focus();
}

function moveSlash(d) {
  if (!SLASH.items.length) return;
  SLASH.idx = (SLASH.idx + d + SLASH.items.length) % SLASH.items.length;
  renderSlash();
}

/* ------------------------------ 初始化 ------------------------------ */
/* ---------- 布局：右栏拖拽宽度 / 移动端抽屉 ---------- */
function isMob() {
  return window.matchMedia('(max-width:920px)').matches;
}
function syncMask() {
  const m = $('#main');
  const mask = $('#drawerMask');
  if (!mask) return;
  mask.classList.toggle('on', !!(isMob() && (m.classList.contains('rail-open') || m.classList.contains('inspect-open'))));
}
function closeDrawers() {
  const m = $('#main');
  m.classList.remove('rail-open');
  m.classList.remove('inspect-open');
  syncMask();
}
function setInspectW(px, persist) {
  const w = Math.round(px);
  document.documentElement.style.setProperty('--inspect-w', w + 'px');
  if (persist) localStorage.setItem('fong.inspectW', String(w));
}
function bindInspectGrip() {
  const grip = $('#inspGrip');
  const insp = $('#inspect');
  if (!grip || !insp) return;
  let open = false;
  grip.addEventListener('pointerdown', (e) => {
    if (isMob()) return;
    e.preventDefault();
    open = true;
    grip.classList.add('on');
    document.body.classList.add('resizing');
    try { grip.setPointerCapture(e.pointerId); } catch (_) {}
    const startX = e.clientX;
    const startW = insp.getBoundingClientRect().width;
    const m = $('#main');
    const move = (ev) => {
      const max = Math.max(320, window.innerWidth * 0.72);
      const w = Math.min(max, Math.max(300, startW - (ev.clientX - startX)));
      if (m.classList.contains('no-inspect')) { m.classList.remove('no-inspect'); $('#btnInspect').classList.add('on'); }
      setInspectW(w, false);
    };
    const up = () => {
      open = false;
      grip.classList.remove('on');
      document.body.classList.remove('resizing');
      grip.removeEventListener('pointermove', move);
      grip.removeEventListener('pointerup', up);
      grip.removeEventListener('pointercancel', up);
      setInspectW(parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--inspect-w')) || 404, true);
    };
    grip.addEventListener('pointermove', move);
    grip.addEventListener('pointerup', up);
    grip.addEventListener('pointercancel', up);
  });
  grip.addEventListener('dblclick', () => {
    if (isMob()) return;
    const m = $('#main');
    if (m.classList.contains('no-inspect')) { m.classList.remove('no-inspect'); $('#btnInspect').classList.add('on'); localStorage.setItem(LS.insp, '1'); }
    setInspectW(404, true);
  });
  // 移动端左右滑动可关闭抽屉
  let tx = 0, ty = 0;
  $('#main').addEventListener('touchstart', (e) => {
    if (!isMob() || !e.touches.length) return;
    tx = e.touches[0].clientX; ty = e.touches[0].clientY;
  }, { passive: true });
  $('#main').addEventListener('touchend', (e) => {
    if (!isMob() || !e.changedTouches.length) return;
    const m = $('#main');
    const dx = e.changedTouches[0].clientX - tx;
    const dy = e.changedTouches[0].clientY - ty;
    if (Math.abs(dx) < 60 || Math.abs(dx) < Math.abs(dy)) return;
    if (dx < 0 && m.classList.contains('inspect-open')) closeDrawers();
    if (dx > 0 && m.classList.contains('rail-open')) closeDrawers();
  }, { passive: true });
  window.addEventListener('resize', () => {
    if (!isMob()) closeDrawers();
    syncMask();
  });
}

function bindEvents() {
  const input = $('#input');
  input.addEventListener('input', () => { syncComposer(); renderSlash(); });
  input.addEventListener('focus', () => $('#composer').classList.add('focus'));
  input.addEventListener('blur', () => {
    $('#composer').classList.remove('focus');
    setTimeout(closeSlash, 120);
  });
  input.addEventListener('keydown', (e) => {
    if (!e.isComposing && SLASH.open) {
      if (e.key === 'ArrowDown') { e.preventDefault(); moveSlash(1); return; }
      if (e.key === 'ArrowUp') { e.preventDefault(); moveSlash(-1); return; }
      if (e.key === 'Tab') { e.preventDefault(); pickSlash(SLASH.items[SLASH.idx]); return; }
      if (e.key === 'Enter' && !e.ctrlKey && !e.metaKey) { e.preventDefault(); pickSlash(SLASH.items[SLASH.idx]); return; }
      if (e.key === 'Escape') { e.preventDefault(); closeSlash(); return; }
    }
    // Enter 换行，Ctrl/Cmd + Enter 发送
    if (e.key === 'Enter' && (e.ctrlKey || e.metaKey) && !e.isComposing) {
      e.preventDefault();
      closeSlash();
      submit(false);
    }
  });

  $('#btnSend').addEventListener('click', () => {
    if (S.running && !input.value.trim() && !S.attachments.length) { doInterrupt(); return; }
    submit(false);
  });

  $('#btnNew').addEventListener('click', () => newSession());
  $('#searchInput').addEventListener('input', (e) => { S.filter = e.target.value; renderRail(); });

  $('#btnAttach').addEventListener('click', () => $('#filePicker').click());
  $('#filePicker').addEventListener('change', async (e) => {
    const files = Array.from(e.target.files || []);
    e.target.value = '';
    for (const f of files) {
      try {
        const a = await fileToAttachment(f);
        S.attachments.push(a);
      } catch (err) { toast(err.message, 'err'); }
    }
    renderAttachments();
    syncComposer();
  });

  $('#btnQueue').addEventListener('click', () => {
    if (!input.value.trim()) { toast('先写点内容再排队'); return; }
    if (S.running) submit(true);
    else {
      S.queue.push({ id: uid(), content: input.value.trim(), created_at: Math.floor(Date.now() / 1000) });
      input.value = '';
      syncComposer();
      renderQueue();
      toast('已加入队列，运行中会由后端仲裁');
    }
  });

  $('#btnRail').addEventListener('click', () => {
    const m = $('#main');
    if (isMob()) {
      m.classList.remove('inspect-open');
      m.classList.toggle('rail-open');
      syncMask();
      return;
    }
    m.classList.toggle('no-rail');
    localStorage.setItem(LS.rail, m.classList.contains('no-rail') ? '0' : '1');
  });
  $('#btnInspect').addEventListener('click', () => {
    const m = $('#main');
    if (isMob()) {
      m.classList.remove('rail-open');
      m.classList.toggle('inspect-open');
      syncMask();
      return;
    }
    m.classList.toggle('no-inspect');
    $('#btnInspect').classList.toggle('on', !m.classList.contains('no-inspect'));
    localStorage.setItem(LS.insp, m.classList.contains('no-inspect') ? '0' : '1');
  });
  $('#drawerMask') && $('#drawerMask').addEventListener('click', closeDrawers);
  $('#btnSettings').addEventListener('click', openSettings);
  bindInspectGrip();
  // 移动端：点了会话就把左侧抽屉收起
  $('.rail') && $('.rail').addEventListener('click', (e) => {
    if (isMob() && e.target.closest('.sess,.rail-item,.rail-foot button')) {
      setTimeout(closeDrawers, 90);
    }
  }, true);
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') closeDrawers();
  });

  $$('.insp-tab').forEach((b) => b.addEventListener('click', () => setPane(b.dataset.pane)));
  $$('.rail-foot button').forEach((b) => b.addEventListener('click', () => setPane(b.dataset.pane)));

  // 拖拽附件
  const comp = $('#composer');
  ['dragenter', 'dragover'].forEach((ev) => comp.addEventListener(ev, (e) => {
    e.preventDefault();
    comp.classList.add('drag');
  }));
  ['dragleave', 'drop'].forEach((ev) => comp.addEventListener(ev, (e) => {
    e.preventDefault();
    if (ev === 'dragleave' && comp.contains(e.relatedTarget)) return;
    comp.classList.remove('drag');
  }));
  comp.addEventListener('drop', async (e) => {
    const files = Array.from((e.dataTransfer && e.dataTransfer.files) || []);
    for (const f of files) {
      try { S.attachments.push(await fileToAttachment(f)); }
      catch (err) { toast(err.message, 'err'); }
    }
    renderAttachments();
    syncComposer();
  });

  // 会话标题重命名
  const crumb = $('#crumbTitle');
  crumb.addEventListener('dblclick', async () => {
    if (!S.sessionId) return;
    const cur = crumb.textContent;
    crumb.setAttribute('contenteditable', 'true');
    crumb.focus();
    document.getSelection().selectAllChildren(crumb);
    const done = async () => {
      crumb.removeAttribute('contenteditable');
      const v = crumb.textContent.trim();
      if (!v || v === cur) { crumb.textContent = cur; return; }
      try {
        await API.updateSession(S.sessionId, { name: v });
        await loadSessions(true);
        crumb.textContent = v;
        toast('已重命名', 'ok');
      } catch (e) { toast(e.message, 'err'); crumb.textContent = cur; }
    };
    crumb.addEventListener('blur', done, { once: true });
    crumb.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); crumb.blur(); } });
  });

  // 记忆面板
  $('#memRefresh').addEventListener('click', () => { loadSpaces(); loadSessionMemories(); });
  $('#memSessionLoad').addEventListener('click', () => loadSessionMemories());
  $('#memSessionClear').addEventListener('click', clearSessionMemories);
  $('#memExport').addEventListener('click', exportDb);
  $('#memImport').addEventListener('click', () => $('#dbPicker').click());
  $('#dbPicker').addEventListener('change', (e) => {
    const f = e.target.files && e.target.files[0];
    e.target.value = '';
    importDb(f);
  });
  $('#memPrev').addEventListener('click', () => { if (S.mem.page > 0) { S.mem.page--; loadTimeline(); } });
  $('#memNext').addEventListener('click', () => {
    if ((S.mem.page + 1) * S.mem.limit < S.mem.total) { S.mem.page++; loadTimeline(); }
  });

  // 技能面板
  $('#skillRefresh').addEventListener('click', () => loadSkills());
  $('#skillAdd').addEventListener('click', addSkillDialog);
  $('#skillDyn').addEventListener('dblclick', () => addSkillDialog());

  // 配置面板
  $('#cfgReload2').addEventListener('click', loadConfig);
  $('#cfgSave').addEventListener('click', saveConfig);
  $('#cfgJsonBtn').addEventListener('click', toggleCfgJson);
  $('#cfgReset').addEventListener('click', () => {
    confirmDialog('恢复默认配置', '将把 Agent 配置重置为出厂默认并写回配置文件。', async () => {
      try { await API.resetConfig({ keep_other_modules: true }); toast('已重置', 'ok'); loadConfig(); }
      catch (e) { toast(e.message, 'err'); }
    }, true);
  });
  $('#modelSave').addEventListener('click', () => applyDefaultModel(($('#modelSelect').value || '').trim()));
  // 输入框旁：模型 / Key 快捷入口
  const chip = $('#modelChip');
  if (chip) {
    chip.addEventListener('click', (ev) => {
      ev.stopPropagation();
      const pop = $('#modelPop');
      if (pop && !pop.classList.contains('hide')) closeModelPop();
      else openModelPop();
    });
  }
  const mpop = $('#modelPop');
  if (mpop) {
    mpop.addEventListener('click', (ev) => {
      if (ev.target.closest && ev.target.closest('[data-auth-model]')) return; // 交给 select 自己
      const rst = ev.target.closest && ev.target.closest('[data-reset]');
      if (rst) { resetModelOverride(); return; }
      const go = ev.target.closest && ev.target.closest('[data-go]');
      if (go) { closeModelPop(); jumpCfgGroup(go.dataset.go); return; }
      const item = ev.target.closest && ev.target.closest('[data-m]');
      if (item) applyDefaultModel(item.dataset.m);
    });
  }
  document.addEventListener('click', (ev) => {
    const pop = $('#modelPop');
    if (!pop || pop.classList.contains('hide')) return;
    if (ev.target.closest && (ev.target.closest('#modelPop') || ev.target.closest('#modelChip'))) return;
    closeModelPop();
  });
  const quick = $('#cfgQuick');
  if (quick) {
    quick.addEventListener('click', (ev) => {
      if (ev.target.closest && ev.target.closest('[data-auth-model]')) return;
      if (ev.target.closest && ev.target.closest('#qcModelSave')) {
        const sel = $('#qcModel');
        const v = sel ? String(sel.value || '').trim() : '';
        if (v) applyDefaultModel(v);
        return;
      }
      const row = ev.target.closest && ev.target.closest('[data-jump]');
      if (row) jumpCfgGroup(row.dataset.jump);
    });
  }

  /* 凭据编辑与「模型→凭据」选择：弹层与配置面板共用同一套委托 */
  document.addEventListener('click', (ev) => {
    const t = ev.target;
    if (!t || !t.closest) return;
    const sv = t.closest('[data-save-key]');
    if (sv) {
      const card = sv.closest('.keycard') || document;
      const name = sv.dataset.saveKey;
      saveAuthKey(name, card.querySelector(`[data-key-in="${name}"]`), sv);
      return;
    }
    const add = t.closest('[data-new-save]');
    if (add) {
      const card = add.closest('.keycard');
      if (!card) return;
      addAuthKey(card.querySelector('[data-new-name]'), card.querySelector('[data-new-key]'), add);
    }
  });
  document.addEventListener('change', (ev) => {
    const sel = ev.target && ev.target.closest && ev.target.closest('[data-auth-model]');
    if (sel) setModelAuth(sel.dataset.authModel, sel.value);
  });
  document.addEventListener('keydown', (ev) => {
    if (ev.key !== 'Enter' || !ev.target.closest) return;
    const nk = ev.target.closest('.keycard-new [data-new-key]');
    if (nk) {
      ev.preventDefault();
      const card = nk.closest('.keycard');
      addAuthKey(card.querySelector('[data-new-name]'), nk, card.querySelector('[data-new-save]'));
      return;
    }
    const inp = ev.target.closest('[data-key-in]');
    if (inp) {
      ev.preventDefault();
      const card = inp.closest('.keycard') || document;
      const name = inp.dataset.keyIn;
      saveAuthKey(name, inp, card.querySelector(`[data-save-key="${name}"]`));
    }
  });
  $('#treeClear').addEventListener('click', () => { S.tree = null; S.tg = null; renderTree(); });
  $$('#treeSeg button').forEach((b) => {
    b.addEventListener('click', () => {
      S.treeMode = b.dataset.mode === 'graph' ? 'graph' : 'list';
      localStorage.setItem(LS.treeMode, S.treeMode);
      $$('#treeSeg button').forEach((x) => x.classList.toggle('on', x.dataset.mode === S.treeMode));
      S.tg = null;
      renderTree();
    });
  });

  // 全局快捷键
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') closeModelPop();
    if ((e.metaKey || e.ctrlKey) && e.key === 'k') { e.preventDefault(); openSettings(); }
    if ((e.metaKey || e.ctrlKey) && e.key === 'n') { e.preventDefault(); newSession(); }
  });
}

/* ------------------------------ 启动 ------------------------------ */
async function boot() {
  const qs = new URLSearchParams(location.search);
  if (qs.get('base')) {
    S.base = qs.get('base').replace(/\/+$/, '');
    localStorage.setItem(LS.base, S.base);
  }
  if (qs.get('token')) {
    S.token = qs.get('token');
    localStorage.setItem(LS.token, S.token);
  }
  if (qs.get('model')) {
    S.model = qs.get('model');
    localStorage.setItem(LS.model, S.model);
  }
  if (qs.get('noanim')) document.documentElement.classList.add('noanim');
  if (qs.get('fresh')) localStorage.removeItem(LS.session);

  bindEvents();
  loadCommands();
  // 恢复上次的右栏宽度
  (function () {
    const w = parseFloat(localStorage.getItem('fong.inspectW') || '');
    if (w >= 300 && w <= 2000) document.documentElement.style.setProperty('--inspect-w', Math.round(w) + 'px');
  })();

  // 协议 §2：任何请求收到 503 config_env_mismatch 都拉一次健康，把逐项明细摊到阻断面板上
  window.addEventListener('guard:blocked', async (e) => {
    const msg = (e && e.detail && e.detail.message) || '配置与运行环境不匹配，会话操作已被阻断';
    const first = String(msg).split(/[；\n]/)[0].slice(0, 90);
    toast('配置阻断：' + first, 'err', 7000);
    await refreshHealth();
  });

  // 移动端用抽屉，不套用桌面的折叠状态
  if (!isMob()) {
    if (localStorage.getItem(LS.rail) === '0') $('#main').classList.add('no-rail');
    if (localStorage.getItem(LS.insp) === '0') { $('#main').classList.add('no-inspect'); $('#btnInspect').classList.remove('on'); }
    else $('#btnInspect').classList.add('on');
  }

  renderVoid();
  syncComposer();
  renderQueue();
  $$('#treeSeg button').forEach((x) => x.classList.toggle('on', x.dataset.mode === S.treeMode));
  renderTree();

  const saved = localStorage.getItem(LS.session);
  const ok = await refreshHealth();
  if (ok && !Object.keys(S.cfg.fields || {}).length) await loadConfig(); // 输入框旁的模型/Key 快捷入口需要模型清单
  const list = await loadSessions(true);

  if (saved) {
    const hit = list.find((s) => s.session_id === saved);
    if (hit) { S.sessionId = saved; renderRail(); openSession(saved); }
    else {
      try {
        S.sessionId = await getOrCreate(saved);
        localStorage.setItem(LS.session, S.sessionId);
        await loadSessions(true);
        renderRail();
        toast('已恢复上次会话', 'ok');
      } catch (_) { S.sessionId = null; }
    }
  }
  if (!S.sessionId && list.length) {
    S.sessionId = list[0].session_id;
    localStorage.setItem(LS.session, S.sessionId);
    renderRail();
    openSession(S.sessionId);
  }
  renderModelChip();
  if (S.sessionId) {
    const cur = S.sessions.find((s) => s.session_id === S.sessionId);
    $('#crumbTitle').textContent = cur ? sessionTitle(cur) : S.sessionId.slice(0, 8);
  }
  syncRunUi();

  if (ok) {
    setInterval(refreshHealth, 30000);
    setInterval(() => { if (!document.hidden) API.warmup().catch(() => { }); }, 60000);
    API.warmup().catch(() => { });
  }

  if (!baseRoot()) {
    toast('尚未设置后端地址，点右上角设置', 'err', 6000);
  }

  const say = qs.get('say');
  if (say) {
    $('#input').value = say;
    syncComposer();
    setTimeout(() => submit(false), 500);
  }
}

window.addEventListener('DOMContentLoaded', boot);
