/* 抢课面板前端（无依赖） */
const $ = (s) => document.querySelector(s);

const api = async (path, body) => {
  const opt = body === undefined ? {} : {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  };
  try {
    const r = await fetch(path, opt);
    const txt = await r.text();
    try {
      return JSON.parse(txt);
    } catch (e) {
      return { ok: false, msg: `响应异常 (HTTP ${r.status})` };
    }
  } catch (e) {
    return { ok: false, msg: '请求失败：' + e.message };
  }
};

let state = { cfg: {}, accounts: [], wishes: {}, probe: {}, phase: 'idle', running: false, classmap: null };
let current = null;
let selectedUser = null;
let logBuffer = [];

const esc = (s) => String(s ?? '').replace(/[&<>"]/g, (c) => (
  { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

function toast(msg) {
  const el = $('#toast');
  el.textContent = msg;
  el.hidden = false;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => { el.hidden = true; }, 2600);
}

const STATUS_TEXT = {
  idle: '未登录', logging: '登录中', logged: '已登录', running: '抢课中',
  success: '成功', failed: '失败', off: '已停用', denied: '无选课权限',
};
const PHASE_TEXT = { idle: '空闲', armed: '预登录中', running: '抢课中', probing: '探测中' };

/* ---------------- 渲染调度：合并到下一帧，避免高频事件把主线程打满 ---------------- */
const dirty = new Set();
let rafId = 0;
function schedule(...keys) {
  keys.forEach((k) => dirty.add(k));
  if (rafId) return;
  rafId = requestAnimationFrame(() => {
    rafId = 0;
    const want = new Set(dirty);
    dirty.clear();
    if (want.has('chips')) renderChips();
    if (want.has('acc')) { renderAccounts(); renderAccountPanel(); }
    if (want.has('board')) renderBoard();
    if (want.has('classmap')) renderClassMap();
    if (want.has('cfg')) renderCfg();
  });
}

/* ---------------- 页面切换 ---------------- */
let currentPage = 'home';

function goPage(name) {
  currentPage = name;
  document.querySelectorAll('.nav-item').forEach((b) => {
    b.classList.toggle('active', b.dataset.page === name);
  });
  document.querySelectorAll('.page').forEach((p) => { p.hidden = p.dataset.page !== name; });
  if (name === 'manage') { renderCfg(); renderSysInfo(); loadTerms(); }
  if (name === 'records') { renderResults(); }
  if (name === 'home') { refreshQuotas(); }
}

/* ---------------- 顶栏 ---------------- */
function renderChips() {
  const p = state.probe || {};
  const chip = $('#chipOpen');
  chip.classList.remove('open', 'closed');
  if (p.ts) {
    chip.classList.add(p.open ? 'open' : 'closed');
    $('#openText').textContent = (p.open ? '选课已开放' : '选课未开放') +
      (p.quota != null ? ` · 余量 ${p.quota}${p.quota_live === false ? '(静态)' : ''}` : '') + ` · ${p.ts}`;
  } else {
    $('#openText').textContent = '未探测';
  }
  const ph = $('#chipPhase');
  ph.classList.remove('running', 'armed');
  if (state.phase === 'running') ph.classList.add('running');
  if (state.phase === 'armed') ph.classList.add('armed');
  $('#phaseText').textContent = PHASE_TEXT[state.phase] || state.phase;

  const clock = $('#chipClock');
  const skew = Number(state.clock_skew || 0);
  if (Math.abs(skew) > 1.5) {
    clock.hidden = false;
    clock.textContent = `时钟偏差 ${skew > 0 ? '+' : ''}${skew.toFixed(1)}s`;
  } else {
    clock.hidden = true;
  }

  syncRunButtons();
  renderHint();
  renderSysInfo();
}

function syncRunButtons() {
  ['#btnStart', '#btnStart2'].forEach((s) => {
    const el = $(s);
    if (el) el.disabled = state.running;
  });
  ['#btnStop', '#btnStop2'].forEach((s) => {
    const el = $(s);
    if (el) el.disabled = !state.running;
  });
}

function renderSysInfo() {
  const el = $('#sysInfo');
  if (!el) return;
  const accs = state.accounts || [];
  const ready = accs.filter((a) => a.status === 'logged' || a.status === 'success').length;
  const skew = Number(state.clock_skew || 0);
  const probe = state.probe || {};
  const rows = [
    ['服务器时间', state.server_time || '-'],
    ['时钟偏差', `${skew > 0 ? '+' : ''}${skew.toFixed(1)}s`],
    ['选课开关', probe.kongzhi === '1' ? '已开放' : '未开放'],
    ['账号 / 已就绪', `${accs.length} / ${ready}`],
    ['班级对照表', `${(state.classmap && state.classmap.total) || 0} 个班级`],
    ['当前学期', state.cfg.term || '-'],
  ];
  el.innerHTML = rows.map(([k, v]) => (
    `<div class="kv-row"><span>${esc(k)}</span><b>${esc(v)}</b></div>`
  )).join('');
}

function renderHint() {
  const el = $('#runHint');
  if (!el) return;
  const accs = state.accounts || [];
  const ready = accs.filter((a) => a.status === 'logged' || a.status === 'success').length;
  const withWish = accs.filter((a) => (a.wish_count || 0) > 0).length;
  const win = state.cfg.run_window ?? 180;
  let text;
  if (state.running) {
    text = `正在抢课：${win ? `时间窗 ${win}s 内` : ''}持续重试，抢到即停。`;
  } else if (!accs.length) {
    text = '先在左侧添加账号，然后给账号配置志愿。';
  } else if (!withWish) {
    text = '给账号配置志愿后即可开抢。';
  } else if (!ready) {
    text = '建议先点「预登录 + 预热」：开抢瞬间可直接提交，省掉 3 个来回。';
  } else {
    text = `已就绪 ${ready} 个账号，共 ${withWish} 个账号配置了志愿，可以开始。`;
  }
  el.textContent = text;
}

function setLink(ok) {
  const el = $('#chipLink');
  el.hidden = ok;
  if (!ok) el.textContent = '实时连接断开，重连中…';
}

function tickCountdown() {
  const s = (state.cfg.start_at || '').trim();
  const el = $('#countdown');
  if (!s) { el.textContent = '未设置'; return; }
  const t = new Date(s.replace(' ', 'T')).getTime();
  if (isNaN(t)) { el.textContent = '格式错误'; return; }
  let d = Math.floor((t - Date.now()) / 1000);
  if (d <= 0) {
    el.textContent = d < -60 ? '时间已过' : '已到点';
    return;
  }
  const h = Math.floor(d / 3600); d %= 3600;
  const m = Math.floor(d / 60); const sec = d % 60;
  el.textContent = `${h}:${String(m).padStart(2, '0')}:${String(sec).padStart(2, '0')}`;
}
setInterval(tickCountdown, 1000);

/* ---------------- 账号列表 ---------------- */
function renderAccounts() {
  const box = $('#accList');
  $('#accCount').textContent = state.accounts.length;
  if (!state.accounts.length) {
    box.innerHTML = '<div class="wish-empty">还没有账号<br>点上方 + 添加或导入</div>';
    return;
  }
  const kw = ($('#accSearch').value || '').trim().toLowerCase();
  const rows = kw ? state.accounts.filter((a) => (
    (a.username || '').toLowerCase().includes(kw)
    || (a.name || '').toLowerCase().includes(kw)
    || (a.class_name || '').toLowerCase().includes(kw)
  )) : state.accounts;
  if (!rows.length) {
    box.innerHTML = '<div class="wish-empty">没有匹配的账号</div>';
    return;
  }
  box.innerHTML = rows.map((a) => `
    <div class="acc-row ${a.username === current ? 'active' : ''} ${a.enabled ? '' : 'off'}"
         data-user="${esc(a.username)}">
      <i class="sdot ${esc(a.status)}"></i>
      <div class="who">
        <div class="u">${esc(a.username)}</div>
        <div class="n">${esc(a.name || '未登录')}${a.class_name ? ' · ' + esc(a.class_name) : ''}</div>
      </div>
      <div class="side">
        <span class="stext ${esc(a.status)}">${STATUS_TEXT[a.status] || a.status}</span>
        <span class="w">${a.wish_count || 0} 志愿</span>
      </div>
    </div>`).join('');
}

function renderAccountPanel() {
  const a = state.accounts.find((x) => x.username === current);
  if (!a) {
    $('#accEmpty').hidden = false;
    $('#accPanel').hidden = true;
    $('#accTitle').textContent = '未选择账号';
    $('#btnLoginOne').disabled = true;
    $('#btnSelected').disabled = true;
    $('#btnDelOne').disabled = true;
    return;
  }
  $('#accEmpty').hidden = true;
  $('#accPanel').hidden = false;
  $('#btnLoginOne').disabled = false;
  $('#btnSelected').disabled = false;
  $('#btnDelOne').disabled = false;
  $('#accTitle').innerHTML = `<code>${esc(a.username)}</code>
    <span class="stext ${esc(a.status)}">${STATUS_TEXT[a.status] || a.status}</span>`;

  $('#accMeta').innerHTML = `
    <span class="chip">姓名 ${esc(a.name || '未知')}</span>
    <span class="chip">班级 ${esc(a.class_name || '未知')}</span>
    <span class="chip">志愿 ${a.wish_count || 0} 条</span>
    ${a.first_ms ? `<span class="chip">首包 ${a.first_ms}ms</span>` : ''}
    ${a.message ? `<span class="chip">${esc(a.message)}</span>` : ''}`;

  const wishes = state.wishes[a.username] || [];
  const box = $('#wishList');
  if (!wishes.length) {
    box.innerHTML = '<div class="wish-empty">该账号还没有志愿，在上方搜索课程后点选加入</div>';
    return;
  }
  box.innerHTML = wishes.map((w, i) => `
    <div class="wish-row">
      <span class="idx">${i + 1}</span>
      <div class="name">${esc(w.kcm || '-')}<code>${esc(w.kch || '自动')}</code></div>
      <span class="kxh">课序号 ${esc(w.kxh || '自动')}</span>
      <div class="ops">
        <button class="link" data-wact="up" data-id="${w.id}">上移</button>
        <button class="link" data-wact="down" data-id="${w.id}">下移</button>
        <button class="link" data-wact="del" data-id="${w.id}">删除</button>
      </div>
    </div>`).join('');
}

/* ---------------- 看板 / 日志 / 结果 ---------------- */
function renderBoard() {
  const tb = $('#boardTable tbody');
  const accs = state.accounts;
  if (!accs.length) {
    tb.innerHTML = '<tr><td class="empty-cell" colspan="10">暂无数据</td></tr>';
  } else {
    tb.innerHTML = accs.map((a) => `
      <tr>
        <td><code>${esc(a.username)}</code></td>
        <td>${esc(a.name || '-')}</td>
        <td>${esc(a.class_name || '-')}</td>
        <td><span class="stext ${esc(a.status)}">${STATUS_TEXT[a.status] || a.status}</span></td>
        <td>${a.wish_idx >= 0 ? `第${a.wish_idx + 1}志愿 ` : ''}${esc(a.wish_label || '-')}</td>
        <td>${a.quota == null ? '-' : a.quota}</td>
        <td>${a.attempts || 0}</td>
        <td>${a.first_ms ? a.first_ms : '-'}</td>
        <td>${a.elapsed ? Number(a.elapsed).toFixed(1) : '-'}</td>
        <td class="msg" title="${esc(a.message)}">${esc(a.message || '')}</td>
      </tr>`).join('');
  }
  const cnt = (s) => accs.filter((a) => a.status === s).length;
  $('#stats').innerHTML = `
    <span class="stat">账号<b>${accs.length}</b></span>
    <span class="stat ready">已就绪<b>${cnt('logged')}</b></span>
    <span class="stat run">抢课中<b>${cnt('running')}</b></span>
    <span class="stat ok">成功<b>${cnt('success')}</b></span>
    <span class="stat err">失败<b>${cnt('failed')}</b></span>`;
}

function logLine(l) {
  const div = document.createElement('div');
  div.className = `log-line ${l.level}`;
  const ts = document.createElement('span');
  ts.className = 'ts'; ts.textContent = l.ts;
  const who = document.createElement('span');
  who.className = 'who'; who.textContent = l.username || '';
  const txt = document.createElement('span');
  txt.className = 'txt'; txt.textContent = l.msg;
  div.append(ts, who, txt);
  return div;
}

const LOG_MAX = 800;
let logQ = [];
let logRaf = 0;

function pushLog(l) {
  logQ.push(l);
  if (!logRaf) logRaf = requestAnimationFrame(flushLogs);
}

function flushLogs() {
  logRaf = 0;
  const box = $('#logs');
  const filter = $('#logFilter').value;
  const auto = $('#logAuto').checked;
  const batch = logQ;
  logQ = [];
  const frag = document.createDocumentFragment();
  for (const l of batch) {
    logBuffer.push(l);
    if (filter && l.level !== filter) continue;
    frag.appendChild(logLine(l));
  }
  if (logBuffer.length > LOG_MAX * 2) logBuffer = logBuffer.slice(-LOG_MAX);
  box.appendChild(frag);
  while (box.childElementCount > LOG_MAX) box.removeChild(box.firstChild);
  if (auto) box.scrollTop = box.scrollHeight;
}

function renderLogs() {
  const box = $('#logs');
  const filter = $('#logFilter').value;
  const frag = document.createDocumentFragment();
  logBuffer.filter((l) => !filter || l.level === filter).slice(-LOG_MAX)
    .forEach((l) => frag.appendChild(logLine(l)));
  box.innerHTML = '';
  box.appendChild(frag);
  if ($('#logAuto').checked) box.scrollTop = box.scrollHeight;
}

async function renderResults() {
  const { results } = await api('/api/results');
  const tb = $('#resultTable tbody');
  if (!results || !results.length) {
    tb.innerHTML = '<tr><td class="empty-cell" colspan="10">暂无抢课结果</td></tr>';
    return;
  }
  tb.innerHTML = results.map((r) => `
    <tr>
      <td>${esc(r.ts)}</td><td><code>${esc(r.username)}</code></td><td>${esc(r.name)}</td>
      <td>${esc(r.wish)}</td><td><code>${esc(r.kch)}</code></td><td>${esc(r.kxh)}</td>
      <td>${esc(r.kcm)}</td>
      <td><span class="stext ${r.status === '成功' ? 'success' : 'failed'}">${esc(r.status)}</span></td>
      <td class="msg" title="${esc(r.detail)}">${esc(r.detail)}</td>
      <td>${r.elapsed ? Number(r.elapsed).toFixed(1) : '-'}</td>
    </tr>`).join('');
}

/* ---------------- 设置 ---------------- */
function renderCfg() {
  const c = state.cfg || {};
  $('#cfgTerm').value = c.term || '';
  $('#cfgStartAt').value = c.start_at ? c.start_at.replace(' ', 'T') : '';
  $('#cfgAutoProbe').checked = !!c.auto_probe;
  $('#cfgAutoRearm').checked = c.auto_rearm !== false;
  $('#cfgProbeInterval').value = c.probe_interval ?? 5;
  $('#cfgQuotaInterval').value = c.quota_interval ?? 8;
  $('#cfgConcurrency').value = c.concurrency ?? 10;
  $('#concVal').textContent = c.concurrency ?? 10;
  $('#cfgPreloginLead').value = c.prelogin_lead ?? 60;
  $('#cfgRunWindow').value = c.run_window ?? 180;
  $('#cfgRounds').value = c.rounds ?? 0;
  $('#cfgRoundInterval').value = c.round_interval ?? 0.5;
  $('#cfgMaxCandidates').value = c.max_candidates ?? 5;
  $('#cfgMaxRps').value = c.max_rps ?? 20;
  $('#cfgSkipNoQuota').checked = !!c.skip_no_quota;
  $('#cfgCheckClass').checked = !!c.check_class;
  $('#cfgCheckConflict').checked = !!c.check_conflict;
  $('#cfgUseClassMap').checked = !!c.use_class_map;
  $('#cfgVerifyAfter').checked = !!c.verify_after;
}

function renderClassMap() {
  const cm = state.classmap || { total: 0, groups: [] };
  const el = $('#classMapInfo');
  if (!cm.total) {
    el.textContent = '未导入。导入附件1后，每个账号只会提交其班级指定课序号、且上课时间一致的课堂。';
    return;
  }
  el.innerHTML = `已导入 <b>${cm.total}</b> 个班级：` +
    cm.groups.map((g) => `课序号 <b>${esc(g.kxh)}</b>（${esc(g.time || '未注明')}，${g.count} 个班）`).join('；');
}

async function loadTerms() {
  const { terms } = await api('/api/terms');
  $('#termList').innerHTML = (terms || [])
    .map((t) => `<option value="${esc(t.value)}">${esc(t.label)}</option>`).join('');
}

/* ---------------- 课程搜索 ---------------- */
let searchTimer = null;
function slotText(c) {
  const names = ['', '周一', '周二', '周三', '周四', '周五', '周六', '周日'];
  return (c.slots || []).map((s) => `${names[s.weekday] || '?'}${s.sec_start}-${s.sec_end}节`).join(' / ');
}

async function searchCourses(kw) {
  const dd = $('#courseDropdown');
  if (!current) { dd.hidden = true; return toast('请先在左侧选择一个账号'); }
  const res = await api(`/api/courses?q=${encodeURIComponent(kw)}&term=${encodeURIComponent(state.cfg.term || '')}`);
  dd.hidden = false;
  if (!res.ok) { dd.innerHTML = `<div class="dd-empty">${esc(res.msg)}</div>`; return; }
  // 班级不符的课堂直接不显示（官方要求课序号/时间必须与附件1一致）
  const list = (res.courses || []).filter((c) => c.class_ok !== false);
  if (!list.length) {
    dd.innerHTML = `<div class="dd-empty">没有符合「${esc(res.my_class || '你班级')}」的课堂`
      + `${kw ? '，换个关键词试试' : ''}。确认已导入班级对照表。</div>`;
    return;
  }
  dd.innerHTML = list.slice(0, 60).map((c, i) => {
    const q = c.quota > 0 ? `<span class="tag ok">余量 ${c.quota}/${c.capacity}</span>`
      : `<span class="tag zero">余量 0/${c.capacity}</span>`;
    return `<div class="dd-item" data-i="${i}">
      <div class="dd-title">${esc(c.kcm)} <span class="tag">${esc(c.kch)}</span>
        <span class="tag">课序号 ${esc(c.kxh)}</span> ${q}</div>
      <div class="dd-sub"><span>${esc(slotText(c) || '未排时间')}</span>
        <span>${esc(c.teacher || '')}</span>
        <span>${esc(c.kcsxmc || '')} · ${esc(c.xf ?? '')} 学分</span>
        <span>${esc(c.kkxsjc || '')}</span></div>
    </div>`;
  }).join('');
  dd._courses = list;
}

$('#courseQuery').addEventListener('input', (e) => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => searchCourses(e.target.value), 300);
});
// 点进输入框就列出本班全部可选课堂，不用先打字
$('#courseQuery').addEventListener('focus', (e) => {
  searchCourses(e.target.value || '');
});
document.addEventListener('click', (e) => {
  if (!e.target.closest('.search-wrap')) $('#courseDropdown').hidden = true;
});
$('#courseDropdown').addEventListener('click', async (e) => {
  const item = e.target.closest('.dd-item');
  if (!item || !current) return;
  const c = $('#courseDropdown')._courses[Number(item.dataset.i)];
  const res = await api('/api/wishes/add', {
    username: current, kcm: c.kcm, kch: c.kch, kxh: c.kxh, term: state.cfg.term,
    label: `${c.kcm}(${c.kch}/${c.kxh})`,
  });
  state.wishes[current] = res.wishes;
  const acc = state.accounts.find((a) => a.username === current);
  if (acc) acc.wish_count = res.wishes.length;
  schedule('acc');
  $('#courseQuery').value = '';
  $('#courseDropdown').hidden = true;
  toast(`已加入 ${current} 的队列：${c.kcm}`);
});

/* ---------------- 账号操作 ---------------- */
function selectAccTab(name) {
  document.querySelectorAll('#accSeg .seg-item').forEach((b) => {
    b.classList.toggle('active', b.dataset.atab === name);
  });
  document.querySelectorAll('#addPanel .ap').forEach((p) => {
    p.hidden = p.dataset.ap !== name;
  });
}

function openAccModal(tab) {
  $('#accModal').hidden = false;
  const name = tab || 'single';
  selectAccTab(name);
  if (name === 'single') {
    setTimeout(() => { const el = $('#accUser'); if (el) el.focus(); }, 40);
  }
}

function closeAccModal() { $('#accModal').hidden = true; }

async function fileToB64(file) {
  const buf = await file.arrayBuffer();
  const bytes = new Uint8Array(buf);
  let bin = '';
  const CHUNK = 0x8000;
  for (let i = 0; i < bytes.length; i += CHUNK) {
    bin += String.fromCharCode.apply(null, bytes.subarray(i, i + CHUNK));
  }
  return btoa(bin);
}

document.querySelectorAll('#accSeg .seg-item').forEach((b) => {
  b.addEventListener('click', () => selectAccTab(b.dataset.atab));
});
$('#btnToggleAdd').addEventListener('click', () => openAccModal('single'));
$('#btnEmptyAdd').addEventListener('click', () => openAccModal('single'));
$('#closeAcc').addEventListener('click', closeAccModal);
$('#accModal').addEventListener('click', (e) => {
  if (e.target.id === 'accModal') closeAccModal();
});
document.addEventListener('keydown', (e) => {
  if (e.key !== 'Escape') return;
  if (!$('#accModal').hidden) closeAccModal();
  else if (!$('#selectedModal').hidden) $('#selectedModal').hidden = true;
});

$('#btnAddAccount').addEventListener('click', async () => {
  const u = $('#accUser').value.trim().toUpperCase();
  const res = await api('/api/accounts/add', {
    username: u, password: $('#accPwd').value, note: $('#accNote').value,
  });
  if (!res.ok) return toast(res.msg);
  $('#accUser').value = ''; $('#accPwd').value = ''; $('#accNote').value = '';
  await refresh();
  current = u; schedule('acc');
  closeAccModal();
  toast(res.created ? `已添加 ${u}` : `已更新 ${u} 的密码`);
});

async function doImport(body) {
  const res = await api('/api/accounts/import', body);
  if (!res.ok) return toast(res.msg);
  $('#accBulk').value = '';
  $('#accFile').value = '';
  await refresh();
  closeAccModal();
  toast(`导入完成：新增 ${res.added}，更新 ${res.updated}，跳过 ${res.skipped.length}`);
}

$('#btnImport').addEventListener('click', async () => {
  const text = $('#accBulk').value;
  if (!text.trim()) return toast('请先粘贴账号内容');
  await doImport({ text });
});

$('#btnImportFile').addEventListener('click', async () => {
  const file = $('#accFile').files[0];
  if (!file) return toast('请先选择文件');
  await doImport({ file_b64: await fileToB64(file), filename: file.name });
});

$('#btnClearAccounts').addEventListener('click', async () => {
  if (!confirm('确定清空全部账号及其志愿？')) return;
  await api('/api/wishes/clear', { username: '' });
  await api('/api/accounts/clear', {});
  current = null;
  await refresh();
  toast('已清空');
});

$('#accList').addEventListener('click', (e) => {
  const row = e.target.closest('.acc-row');
  if (!row) return;
  current = row.dataset.user;
  schedule('acc');
  refreshQuotas();
  $('#courseDropdown').hidden = true;
  document.body.classList.remove('nav-open');
});

$('#accSearch').addEventListener('input', () => schedule('acc'));

$('#btnLoginOne').addEventListener('click', async () => {
  if (!current) return;
  toast(`正在登录 ${current}…`);
  const res = await api('/api/accounts/login', { username: current, force: true });
  await refresh();
  loadTerms();
  toast(res.ok ? `${current} 登录成功` : `${current} 登录失败：${res.msg}`);
});

$('#btnDelOne').addEventListener('click', async () => {
  if (!current) return;
  if (!confirm(`删除账号 ${current} 及其志愿队列？`)) return;
  await api('/api/wishes/clear', { username: current });
  await api('/api/accounts/delete', { username: current });
  current = null;
  await refresh();
  toast('已删除');
});

$('#btnSelected').addEventListener('click', () => { if (current) openSelected(current); });

/* ---------------- 志愿操作 ---------------- */
$('#wishList').addEventListener('click', async (e) => {
  const btn = e.target.closest('[data-wact]');
  if (!btn || !current) return;
  const id = Number(btn.dataset.id), act = btn.dataset.wact;
  let res;
  if (act === 'del') res = await api('/api/wishes/delete', { id, username: current });
  else res = await api('/api/wishes/move', { id, dir: act === 'up' ? -1 : 1, username: current });
  state.wishes[current] = res.wishes;
  const acc = state.accounts.find((a) => a.username === current);
  if (acc) acc.wish_count = res.wishes.length;
  schedule('acc');
});

$('#btnClearWishes').addEventListener('click', async () => {
  if (!current) return;
  if (!confirm(`清空 ${current} 的全部志愿？`)) return;
  const res = await api('/api/wishes/clear', { username: current });
  state.wishes[current] = res.wishes;
  const acc = state.accounts.find((a) => a.username === current);
  if (acc) acc.wish_count = 0;
  schedule('acc');
});

/* 从附件1 一键导入：按本班指定课序号生成整队志愿 */
$('#btnWishExcel').addEventListener('click', () => {
  if (!current) return toast('请先选择一个账号');
  $('#wishFile').click();
});

$('#wishFile').addEventListener('change', async (e) => {
  const file = e.target.files[0];
  if (!file || !current) return;
  toast('正在解析对照表…');
  const res = await api('/api/wishes/import_excel', {
    username: current, term: state.cfg.term, filename: file.name,
    file_b64: await fileToB64(file),
  });
  e.target.value = '';
  if (!res.ok) return toast(res.msg);
  state.wishes[current] = res.wishes;
  const acc = state.accounts.find((a) => a.username === current);
  if (acc) acc.wish_count = res.wishes.length;
  schedule('acc');
  toast(`已导入 ${res.added} 条志愿：班级 ${res.class_name} → 课序号 ${res.kxh}`);
});

/* ---------------- 标签页 ---------------- */
document.querySelectorAll('.tab').forEach((t) => t.addEventListener('click', () => {
  document.querySelectorAll('.tab').forEach((x) => x.classList.remove('active'));
  t.classList.add('active');
  const name = t.dataset.tab;
  document.querySelectorAll('.tab-panel').forEach((p) => { p.hidden = p.dataset.panel !== name; });
  if (name === 'results') renderResults();
  if (name === 'logs') renderLogs();
}));

$('#logFilter').addEventListener('change', renderLogs);
$('#btnClearLogs').addEventListener('click', async () => {
  await api('/api/logs/clear', {});
  logBuffer = []; logQ = []; renderLogs();
});
$('#btnClearResults').addEventListener('click', async () => {
  if (!confirm('清空抢课结果记录？')) return;
  await api('/api/results/clear', {});
  renderResults();
});

/* ---------------- 余量看板 ---------------- */
let quotaTimer = null;

async function refreshQuotas() {
  const box = $('#quotaList');
  if (!box) return;
  if (!current) {
    box.innerHTML = '<div class="empty-cell">选择账号后显示各志愿的实时余量</div>';
    return;
  }
  const res = await api(`/api/quotas?username=${encodeURIComponent(current)}`);
  if (!res.ok) {
    box.innerHTML = `<div class="empty-cell">${esc(res.msg)}</div>`;
    $('#quotaTs').textContent = '';
    return;
  }
  $('#quotaTs').textContent = res.ts ? `更新于 ${res.ts}` : '';
  if (!res.items || !res.items.length) {
    box.innerHTML = '<div class="empty-cell">该账号还没有志愿</div>';
    return;
  }
  box.innerHTML = res.items.map((it) => {
    const cap = Number(it.capacity || 0);
    const q = Number(it.quota || 0);
    const pct = cap > 0 ? Math.max(0, Math.min(100, Math.round((q / cap) * 100))) : 0;
    return `<div class="quota-row">
      <div class="q-name">${esc(it.kcm)}<code>${esc(it.kch)}/${esc(it.kxh)}</code></div>
      <div class="q-bar"><i class="${q > 0 ? 'hot' : 'zero'}" style="width:${pct}%"></i></div>
      <div class="q-num"><b class="${q > 0 ? 'ok' : 'zero'}">${it.quota == null ? '-' : it.quota}</b> / ${it.capacity || '-'}</div>
    </div>`;
  }).join('');
}

function startQuotaTimer() {
  if (quotaTimer) { clearInterval(quotaTimer); quotaTimer = null; }
  const sec = Number(state.cfg.quota_interval ?? 8);
  if (!sec || sec < 2) return;
  quotaTimer = setInterval(() => {
    if (currentPage !== 'home' || document.hidden) return;
    refreshQuotas();
  }, sec * 1000);
}

$('#btnQuotaRefresh').addEventListener('click', refreshQuotas);

/* ---------------- 全局操作 ---------------- */
document.querySelectorAll('.nav-item').forEach((b) => {
  b.addEventListener('click', () => goPage(b.dataset.page));
});

$('#cfgConcurrency').addEventListener('input', (e) => { $('#concVal').textContent = e.target.value; });

$('#btnSaveCfg').addEventListener('click', async () => {
  const num = (id, d) => {
    const v = Number($(id).value);
    return Number.isFinite(v) ? v : d;
  };
  const patch = {
    term: $('#cfgTerm').value.trim(),
    start_at: $('#cfgStartAt').value ? $('#cfgStartAt').value.replace('T', ' ') : '',
    auto_probe: $('#cfgAutoProbe').checked,
    auto_rearm: $('#cfgAutoRearm').checked,
    probe_interval: num('#cfgProbeInterval', 5),
    quota_interval: num('#cfgQuotaInterval', 8),
    concurrency: num('#cfgConcurrency', 10),
    prelogin_lead: num('#cfgPreloginLead', 60),
    run_window: num('#cfgRunWindow', 180),
    rounds: num('#cfgRounds', 0),
    round_interval: num('#cfgRoundInterval', 0.5),
    max_candidates: num('#cfgMaxCandidates', 5),
    max_rps: num('#cfgMaxRps', 20),
    skip_no_quota: $('#cfgSkipNoQuota').checked,
    check_class: $('#cfgCheckClass').checked,
    check_conflict: $('#cfgCheckConflict').checked,
    use_class_map: $('#cfgUseClassMap').checked,
    verify_after: $('#cfgVerifyAfter').checked,
  };
  if (patch.start_at && patch.start_at.length === 16) patch.start_at += ':00';
  const res = await api('/api/cfg', patch);
  state.cfg = res.cfg;
  startQuotaTimer();
  $('#cfgSaved').textContent = '已保存 ' + new Date().toLocaleTimeString();
  toast('全局设置已保存');
});

$('#btnRearm').addEventListener('click', async () => {
  const res = await api('/api/run/rearm', {});
  toast(res.ok ? '已重新武装' : (res.msg || '操作失败'));
});

$('#btnLoginAll').addEventListener('click', async () => {
  toast('正在预登录并预热（登录 + 课程列表 + 已选课程）…');
  const res = await api('/api/accounts/login', {});
  await refresh();
  loadTerms();
  toast(`预登录+预热完成：${res.ok}/${res.total} 个账号就绪`);
});

$('#btnStart').addEventListener('click', doStart);
$('#btnStart2').addEventListener('click', doStart);
$('#btnStop').addEventListener('click', doStop);
$('#btnStop2').addEventListener('click', doStop);

async function doStart() {
  const res = await api('/api/run/start', {});
  toast(res.ok ? '已开始抢课' : res.msg);
}

async function doStop() {
  await api('/api/run/stop', {});
  toast('已请求停止');
}

/* ---------------- 班级对照表 ---------------- */
$('#btnClassMapUpload').addEventListener('click', async () => {
  const file = $('#classMapFile').files[0];
  if (!file) return toast('请先选择 Excel 文件');
  toast('正在解析…');
  const res = await api('/api/classmap/upload', {
    file_b64: await fileToB64(file), filename: file.name,
  });
  if (!res.ok) return toast('导入失败：' + res.msg);
  await refresh();
  toast(`导入成功：${res.classes} 个班级，课序号 ${Object.keys(res.groups).join('/')}`);
});

$('#btnClassMapClear').addEventListener('click', async () => {
  if (!confirm('清除班级对照表？')) return;
  await api('/api/classmap/clear', {});
  await refresh();
  toast('已清除');
});

/* ---------------- 已选课程 / 退课 ---------------- */
async function openSelected(user) {
  selectedUser = user;
  $('#selectedTitle').textContent = `${user} 的已选课程`;
  $('#selectedModal').hidden = false;
  $('#selectedTable tbody').innerHTML = '<tr><td class="empty-cell" colspan="10">加载中…</td></tr>';
  $('#selectedTotal').textContent = '';
  const res = await api(`/api/selected?username=${encodeURIComponent(user)}`);
  if (!res.ok) {
    $('#selectedTable tbody').innerHTML = `<tr><td class="empty-cell" colspan="10">${esc(res.msg)}</td></tr>`;
    return;
  }
  if (!res.courses.length) {
    $('#selectedTable tbody').innerHTML = '<tr><td class="empty-cell" colspan="10">该账号暂无已选课程</td></tr>';
  } else {
    $('#selectedTable tbody').innerHTML = res.courses.map((c) => `
      <tr>
        <td><code>${esc(c.kch)}</code></td><td>${esc(c.kxh)}</td><td>${esc(c.kcm)}</td>
        <td>${esc(c.xf)}</td><td>${esc(c.teacher)}</td><td>${esc(c.weeks)}</td>
        <td>${esc(c.weekday)}</td><td>${esc(c.section)}</td><td>${esc(c.room)}</td>
        <td><button class="link" data-quit="1" data-fajhh="${esc(c.fajhh)}"
            data-kch="${esc(c.kch)}" data-kxh="${esc(c.kxh)}" data-kcm="${esc(c.kcm)}">退课</button></td>
      </tr>`).join('');
  }
  $('#selectedTotal').textContent = `总学分：${res.total_credit || '0'}`;
}

$('#closeSelected').addEventListener('click', () => { $('#selectedModal').hidden = true; });
$('#selectedModal').addEventListener('click', (e) => {
  if (e.target.id === 'selectedModal') $('#selectedModal').hidden = true;
});
$('#selectedTable').addEventListener('click', async (e) => {
  const btn = e.target.closest('[data-quit]');
  if (!btn || !selectedUser) return;
  if (!confirm(`确定退掉「${btn.dataset.kcm}」？退课是真实操作，不可撤销。`)) return;
  const res = await api('/api/quit', {
    username: selectedUser, fajhh: btn.dataset.fajhh, kch: btn.dataset.kch, kxh: btn.dataset.kxh,
  });
  toast(res.ok ? `退课成功：${res.msg}` : `退课失败：${res.msg}`);
  openSelected(selectedUser);
});

/* ---------------- 刷新 & SSE ---------------- */
async function refresh() {
  const s = await api('/api/state');
  if (!s || s.ok === false) return;
  state = s;
  if (current && !state.accounts.some((a) => a.username === current)) current = null;
  if (!current && state.accounts.length) current = state.accounts[0].username;
  schedule('chips', 'acc', 'board', 'classmap');
  tickCountdown();
  if (currentPage === 'home') refreshQuotas();
}

let es = null;
let fallbackTimer = null;

function startFallbackPoll() {
  if (fallbackTimer) return;
  fallbackTimer = setInterval(async () => {
    const s = await api('/api/state');
    if (!s || s.ok === false) return;
    state.probe = s.probe;
    state.phase = s.phase;
    state.running = s.running;
    state.clock_skew = s.clock_skew;
    schedule('chips');
  }, 3000);
}

function stopFallbackPoll() {
  if (fallbackTimer) {
    clearInterval(fallbackTimer);
    fallbackTimer = null;
  }
}

function connectSSE() {
  es = new EventSource('/api/events');
  es.addEventListener('open', () => { setLink(true); stopFallbackPoll(); });
  es.addEventListener('error', () => { setLink(false); startFallbackPoll(); });
  es.addEventListener('log', (e) => pushLog(JSON.parse(e.data)));
  es.addEventListener('account', (e) => {
    const a = JSON.parse(e.data);
    const i = state.accounts.findIndex((x) => x.username === a.username);
    if (i >= 0) {
      a.wish_count = state.accounts[i].wish_count;
      state.accounts[i] = a;
      schedule('acc', 'board');
    }
  });
  es.addEventListener('phase', (e) => {
    const d = JSON.parse(e.data);
    state.phase = d.phase;
    state.running = d.phase === 'running';
    schedule('chips');
  });
  es.addEventListener('probe', (e) => { state.probe = JSON.parse(e.data); schedule('chips'); });
  es.addEventListener('cfg', (e) => {
    state.cfg = JSON.parse(e.data);
    // 在设置页时不覆盖正在编辑的表单
    const managePage = document.querySelector('.page[data-page="manage"]');
    if (managePage && managePage.hidden) schedule('cfg');
    startQuotaTimer();
  });
  es.addEventListener('classmap', (e) => { state.classmap = JSON.parse(e.data); schedule('classmap'); });
  es.addEventListener('result', () => renderResults());
  es.addEventListener('selected', (e) => {
    const d = JSON.parse(e.data);
    if (selectedUser && d.username === selectedUser && !$('#selectedModal').hidden) {
      openSelected(selectedUser);
    }
  });
  es.addEventListener('done', () => { renderResults(); refresh(); });
}

(async function init() {
  await refresh();
  const { logs } = await api('/api/logs?limit=300');
  logBuffer = (logs || []).map((l) => ({
    ts: (l.ts || '').slice(11, 19), level: l.level, username: l.username, msg: l.msg,
  }));
  renderLogs();
  renderResults();
  renderCfg();
  renderSysInfo();
  startQuotaTimer();
  refreshQuotas();
  connectSSE();
})();
