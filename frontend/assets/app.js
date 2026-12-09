// app.js — 路由与视图
import { api } from './api.js';
import { formula as formulaHtml } from './mathml.js';
import * as U from './ui.js';

const { esc, num, pct, dt, badge, avaBadge, implBadge, table, kv, scoreBar, gradeBadge, modal, closeModal, toast } = U;

const APP = {
  onto: null, health: null, caps: null,
  tab: {},           // 每个场次的当前页签
  domain: 'video',   // 当前评价域
  lastPath: null,    // 上一次渲染的路由路径：同一路径内的切换不再清空视口（避免闪白）
  sessList: null,    // 评价执行页用的场次列表缓存（换域时不重复拉取）
  sessAt: 0,         // 上面这份缓存的时间戳（15 秒内复用）
};

const list = (v) => (Array.isArray(v) ? v : (typeof v === 'string' && v.trim().startsWith('[') ? (() => { try { return JSON.parse(v); } catch (e) { return []; } })() : []));
const $view = () => document.getElementById('view');
const $crumb = () => document.getElementById('crumb');

// ---------------- 路由 ----------------
const ROUTES = [
  { re: /^\/?$/, fn: viewOverview, crumb: '总览' },
  { re: /^\/courses$/, fn: viewCourses, crumb: '课程' },
  { re: /^\/courses\/([^/]+)$/, fn: viewCourseDetail, crumb: '课程详情', keys: ['cid'], parent: '/courses' },
  { re: /^\/sessions$/, fn: viewSessions, crumb: '场次与建档' },
  { re: /^\/sessions\/([^/]+)$/, fn: viewSessionDetail, crumb: '场次详情', keys: ['sid'], parent: '/sessions' },
  { re: /^\/evaluate$/, fn: viewEvaluate, crumb: '评价执行' },
  { re: /^\/ontology$/, fn: viewOntology, crumb: '本体' },
  { re: /^\/ontology\/(\w+)$/, fn: viewOntologyClass, crumb: '本体 · 类', keys: ['cid'], parent: '/ontology' },
  { re: /^\/indicators$/, fn: viewIndicators, crumb: '指标体系' },
  { re: /^\/capabilities$/, fn: viewCapabilities, crumb: '能力矩阵' },
  { re: /^\/data$/, fn: viewData, crumb: '数据建档' },
  { re: /^\/db(?:\/([a-z_]+))?$/, fn: viewDb, crumb: '数据库', keys: ['table'] },
  { re: /^\/audit$/, fn: viewAudit, crumb: '审计' },
];

async function boot() {
  try {
    APP.health = await api.health();
    const db = APP.health.db || {};
    if (db.ok) {
      document.getElementById('health-dot').className = 'dot ok';
      document.getElementById('health-text').textContent =
        `已连接 · ${db.database} · 本体 ${APP.health.version}`;
    } else {
      // 服务活着但数据库不通：这是可恢复状态，别让用户以为整个系统坏了
      document.getElementById('health-dot').className = 'dot bad';
      document.getElementById('health-text').textContent = '数据库未连接 · ' + (db.database || '');
      toast('数据库未就绪：' + (db.error || '原因不明') +
            '。启动 MySQL 后刷新页面即可，服务不用重启。', true);
    }
  } catch (e) {
    document.getElementById('health-dot').className = 'dot bad';
    document.getElementById('health-text').textContent = '未连接：' + e.message;
  }
  try { APP.onto = await api.ontology(); } catch (e) { toast('本体装载失败：' + e.message, true); }
  await route();
  window.addEventListener('hashchange', route);
  document.getElementById('btn-validate').onclick = () => runValidate();
  bindSearch();
}

// 顶栏搜索：一进页面不必先知道编号——点开就列最近场次与课程，输入即过滤。
const SEARCH = { at: 0, sessions: [], courses: [] };

async function loadSearchIndex() {
  if (Date.now() - SEARCH.at < 30000 && SEARCH.sessions.length) return;
  const [s, c] = await Promise.all([api.sessions('limit=8'), api.courses()]);
  SEARCH.sessions = (s.rows || []).slice(0, 8);
  SEARCH.courses = (c.rows || []).slice(0, 8);
  SEARCH.at = Date.now();
}

function renderSearchSug(kw) {
  const box = document.getElementById('search-sug');
  if (!box) return;
  const k = String(kw || '').trim().toLowerCase();
  const hit = (...vals) => !k || vals.some((v) => String(v || '').toLowerCase().includes(k));
  const ss = SEARCH.sessions.filter((r) => hit(r.session_code, r.title));
  const cs = SEARCH.courses.filter((r) => hit(r.course_code, r.name));
  const part = [];
  if (ss.length) {
    part.push('<div class="sug-h">最近场次</div>');
    ss.forEach((r) => part.push(
      `<a href="#/sessions/${r.id}" data-go="#/sessions/${r.id}">${esc(r.session_code)} · ${esc(r.title || '')}
        <span class="meta">${esc(String(r.session_date || '').slice(0, 10))} · ${esc(r.state || '')}</span></a>`));
  }
  if (cs.length) {
    part.push('<div class="sug-h">课程</div>');
    cs.forEach((r) => part.push(
      `<a href="#/courses/${r.id}" data-go="#/courses/${r.id}">${esc(r.course_code)} · ${esc(r.name || '')}
        <span class="meta">${r.session_count || 0} 场 · ${esc(r.status || '')}</span></a>`));
  }
  if (!part.length) part.push('<div class="sug-empty">没有匹配的场次或课程</div>');
  box.innerHTML = part.join('');
  box.classList.remove('hidden');
  box.querySelectorAll('[data-go]').forEach((a) => {
    // 用 mousedown：click 会在 blur 之后才到，先隐藏就点不中了
    a.onmousedown = (e) => {
      e.preventDefault();
      box.classList.add('hidden');
      document.getElementById('global-search').value = '';
      location.hash = a.dataset.go;
    };
  });
}

function bindSearch() {
  const input = document.getElementById('global-search');
  const box = document.getElementById('search-sug');
  if (!input || !box) return;
  input.addEventListener('focus', async () => {
    try { await loadSearchIndex(); renderSearchSug(input.value); } catch (e) { /* 索引拉不到就不提示 */ }
  });
  input.addEventListener('click', async () => {
    try { await loadSearchIndex(); renderSearchSug(input.value); } catch (e) { /* 同上 */ }
  });
  input.addEventListener('input', () => renderSearchSug(input.value));
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') { box.classList.add('hidden'); return; }
    if (e.key === 'Enter') {
      box.classList.add('hidden');
      location.hash = '#/sessions?q=' + encodeURIComponent(e.target.value);
    }
  });
  input.addEventListener('blur', () => setTimeout(() => box.classList.add('hidden'), 120));
}

async function route() {
  const raw = location.hash.replace(/^#/, '') || '/';
  const [path, qs] = raw.split('?');
  const q = new URLSearchParams(qs || '');
  for (const r of ROUTES) {
    const m = r.re.exec(path);
    if (!m) continue;
    const params = {};
    (r.keys || []).forEach((k, i) => { params[k] = decodeURIComponent(m[i + 1]); });
    document.querySelectorAll('#nav a').forEach((a) => {
      const href = a.getAttribute('href').replace('#', '');
      a.classList.toggle('active', href === path || (href !== '/' && path.startsWith(href)));
    });
    $crumb().innerHTML = `${r.parent ? `<a class="crumb-back" href="#${r.parent}" title="返回上一级">← 返回</a>` : ''}<b>${esc(r.crumb)}</b>`;
    // 同一个页面内的切换（如评价执行里换场次 / 换域，只改 query）不要先把整页清成
    // 「加载中…」：那会闪一下白屏。视图已经有内容时就保留旧内容 + 变淡，数据回来再换，
    // 视觉上是"就地更新"而不是"整页重载"。只有首次进入或换了页面才给占位。
    const samePage = APP.lastPath === path && $view().children.length > 0;
    if (!samePage) $view().innerHTML = '<div class="empty">加载中…</div>';
    APP.lastPath = path;
    try {
      await r.fn(params, q);
    } catch (e) {
      $view().classList.remove('is-loading');
      $view().innerHTML = `<div class="panel"><div class="panel-b">
        <h3>加载失败</h3><p class="muted">${esc(e.message)}</p>
        ${e.detail ? `<div class="pre"><code>${esc(JSON.stringify(e.detail, null, 1))}</code></div>` : ''}
      </div></div>`;
    } finally {
      $view().classList.remove('is-loading');
    }
    return;
  }
  $view().innerHTML = '<div class="empty">页面不存在</div>';
}

async function runValidate() {
  try {
    const v = await api.validate();
    const items = v.violations.slice(0, 60).map((x) => `<div class="axiom ${x.level === 'error' ? 'err' : 'warn'}">
      <b>${esc(x.axiom)}</b> ${esc(x.message)}</div>`).join('');
    modal('公理校验', `
      <p class="muted small">错误 ${v.summary.error} 项，提醒 ${v.summary.warn} 项（含 AX01/AX02/AX13 装载期已校验项）。</p>
      ${items || '<div class="empty">没有发现违反项</div>'}`);
  } catch (e) { toast(e.message, true); }
}

// ---------------- 总览 ----------------
async function viewOverview() {
  const [st, vals, sessions, crs] = await Promise.all([
    api.stats(), api.validate(), api.sessions('limit=8'), api.courses(),
  ]);
  const c = st.counts || {};
  const caps = st.capabilities || { available: 0, total: 0 };
  const cards = [
    ['场次', c.Session || 0, `课程 ${c.Course || 0} · 教师 ${c.Teacher || 0}`],
    ['指标结果', c.IndicatorResult || 0, `评价 ${st.evaluations || 0} 份`],
    ['输入登记', c.InputValue || 0, `证据 ${c.Evidence || 0} 条`],
    ['能力可用', `${caps.available}/${caps.total}`, '缺的已在能力矩阵如实标注'],
  ];
  const viol = vals.violations.filter((v) => v.axiom !== 'AX15').slice(0, 6);
  $view().innerHTML = `
    <div class="grid g4 mb">${cards.map(([k, v, s]) => `
      <div class="panel stat"><div class="k">${esc(k)}</div><div class="v">${esc(v)}</div><div class="s">${esc(s)}</div></div>`).join('')}
    </div>
    <div class="grid g2">
      <div class="panel">
        <div class="panel-h"><h2>最近场次</h2><a class="small" href="#/sessions">全部 →</a></div>
        <div class="panel-b tight">${table([
          { title: '场次号', render: (r) => `<a href="#/sessions/${r.id}">${esc(r.session_code)}</a>` },
          { title: '日期', render: (r) => esc(String(r.session_date || '').slice(0, 10)) },
          { title: '状态', render: (r) => badge(r.state, r.state === '已评价' ? 'ok' : '') },
          { title: '评价', render: (r) => (r.evaluations || []).map((e) => `${e.domain === 'video' ? '视' : '音'} ${wOrNull(e.total_w, 1)}`).join(' / ') || '—' },
        ], (sessions.rows || []))}</div>
      </div>
      <div class="panel">
        <div class="panel-h"><h2>最近课程</h2><a class="small" href="#/courses">全部 →</a></div>
        <div class="panel-b tight">${table([
          { title: '课程号', render: (r) => `<a href="#/courses/${r.id}">${esc(r.course_code)}</a>` },
          { title: '场次', render: (r) => `<span class="small">${r.session_count} 场<span class="tiny muted"> · 已评 ${r.evaluated_sessions}</span></span>` },
          { title: '视频 W', render: (r) => rollupCell((r.rollups || {}).video) },
          { title: '音频 P', render: (r) => rollupCell((r.rollups || {}).audio) },
        ], (crs.rows || []).slice()
          .sort((a, b) => String(b.created_at || '').localeCompare(String(a.created_at || '')))
          .slice(0, 6), { empty: '还没有课程，先在「课程」页建档' })}</div>
      </div>
    </div>
    <div class="panel mt">
      <div class="panel-h"><h2>公理校验</h2><span class="small muted">错误 ${vals.summary.error} · 提醒 ${vals.summary.warn}</span></div>
      <div class="panel-b">
        ${viol.length ? viol.map((v) => `<div class="axiom ${v.level === 'error' ? 'err' : 'warn'}"><b>${esc(v.axiom)}</b> ${esc(v.message)}</div>`).join('')
    : '<div class="muted small">未发现违反项。AX01/AX02/AX13 在装载期已校验权重与参数依据。</div>'}
        <div class="hr"></div>
        <div class="small muted">本体 ${esc(APP.onto?.summary?.label || '')} v${esc(APP.onto?.summary?.version || '')} ·
          ${APP.onto?.summary?.counts?.classes} 类 / ${APP.onto?.summary?.counts?.relations} 关系 /
          ${APP.onto?.summary?.counts?.axioms} 公理 / ${APP.onto?.summary?.counts?.indicators} 指标</div>
      </div>
    </div>`;
}

// ---------------- 场次列表 ----------------
async function viewSessions(params, q) {
  const kw = q.get('q') || '';
  const res = await api.sessions((kw ? 'q=' + encodeURIComponent(kw) : '') + '&limit=100');
  const courses = await api.entities('Course', 'limit=100');
  const teachers = await api.entities('Teacher', 'limit=100');
  const cMap = {};
  (courses.rows || []).forEach((c) => { cMap[c.id] = c; });
  $view().innerHTML = `
    <div class="panel">
      <div class="panel-h">
        <h2>场次 <span class="small muted">共 ${res.total} 条</span></h2>
        <div class="row">
          <button class="primary" id="btn-new-session">+ 新建场次</button>
        </div>
      </div>
      <div class="panel-b tight">
        ${table([
    { title: '场次号', render: (r) => `<a href="#/sessions/${r.id}">${esc(r.session_code)}</a>` },
    { title: '标题', key: 'title' },
    { title: '课程', render: (r) => (r.course_id && cMap[r.course_id]
      ? `<a class="small" href="#/courses/${r.course_id}">${esc(cMap[r.course_id].course_code)}</a>`
      : '<span class="muted small">未关联</span>') },
    { title: '日期', render: (r) => esc(String(r.session_date || '').slice(0, 10)) },
    { title: 'T（秒）', key: 'planned_span_s', cls: 'num' },
    { title: '在座', key: 'seat_count', cls: 'num' },
    { title: '状态', render: (r) => badge(r.state, r.state === '已评价' ? 'ok' : r.state === '已复核' ? 'info' : '') },
    { title: '评价', render: (r) => (r.evaluations || []).map((e) =>
      `<span class="chip">${e.domain === 'video' ? '视频' : '音频'} ${wOrNull(e.total_w, 1)} · C=${c3(e.coverage_c)}</span>`).join(' ') || '<span class="muted">—</span>' },
    { title: '', render: (r) => `<a class="small" href="#/sessions/${r.id}">详情 →</a>` },
  ], res.rows, { empty: '还没有场次，先新建一个' })}
      </div>
    </div>`;
  document.getElementById('btn-new-session').onclick = () => newSessionModal(courses.rows || [], teachers.rows || []);
}

async function newSessionModal(courses, teachers, opts = {}) {
  const onto = APP.onto;
  const cls = onto.classes.find((c) => c.id === 'Session');
  const body = `
    ${U.formHtml(cls.fields, { planned_span_s: 2700, session_date: new Date().toISOString().slice(0, 10) }, 2)}
    <label class="fld"><span>所属课程</span>
      <select id="rel_course"><option value=""></option>
      ${courses.map((c) => `<option value="${c.id}" ${opts.courseId === c.id ? 'selected' : ''}>${esc(c.course_code)} · ${esc(c.name)}</option>`).join('')}</select></label>
    <label class="fld"><span>授课教师</span>
      <select id="rel_teacher"><option value=""></option>
      ${teachers.map((t) => `<option value="${t.id}">${esc(t.teacher_code)} · ${esc(t.name)}</option>`).join('')}</select></label>`;
  const box = modal('新建场次', body, [
    { label: '取消' },
    {
      label: '创建', primary: true, onClick: async () => {
        const form = document.getElementById('modal-body');
        const data = U.collect(form, cls.fields);
        const cid = form.querySelector('#rel_course').value;
        const tid = form.querySelector('#rel_teacher').value;
        if (cid) data.hasSession = cid;
        if (tid) data.taughtBy = tid;
        try {
          const row = await api.create('Session', data);
          toast('已创建场次 ' + row.session_code);
          location.hash = opts.stayCourse ? '#/courses/' + cid : '#/sessions/' + row.id;
        } catch (e) { toast(e.message, true); throw e; }
      },
    },
  ]);
  return box;
}

// ---------------- 课程（建档 / 场次关联 / 整体评价） ----------------
const NULL_CELL = '<span class="muted" title="证据不足，不出分">空</span>';
// 分数保留固定小数位：80 与 80.0 在"这门课多少分"上是同一件事，但前者看着像没算完
const wOrNull = (v, d = 1) => (v === null || v === undefined ? NULL_CELL : Number(v).toFixed(d));
// 覆盖率保留三位小数：1 与 1.000 在"是否满覆盖"这件事上不是一回事
const c3 = (v) => (v === null || v === undefined ? '—' : Number(v).toFixed(3));

function rollupCell(ev, digit = 1) {
  if (!ev) return '<span class="muted">—</span>';
  return `<span class="small">${wOrNull(ev.total_w, digit)}</span> ${gradeBadge(ev.grade)}`;
}

async function viewCourses() {
  const res = await api.courses();
  $view().innerHTML = `
    <div class="panel">
      <div class="panel-h"><h2>课程 <span class="small muted">共 ${res.total} 门</span></h2>
        <button class="primary" id="btn-new-course">+ 新建课程</button></div>
      <div class="panel-b tight">${table([
    { title: '课程号', render: (r) => `<a href="#/courses/${r.id}">${esc(r.course_code)}</a>` },
    { title: '名称', key: 'name' },
    { title: '场次', render: (r) => `${r.session_count} 场<span class="tiny muted"> · 已评 ${r.evaluated_sessions}</span>` },
    { title: '视频 W', render: (r) => rollupCell((r.rollups || {}).video) },
    { title: '音频 P', render: (r) => rollupCell((r.rollups || {}).audio) },
    { title: '', render: (r) => `<a class="small" href="#/courses/${r.id}">详情 →</a>` },
  ], res.rows, { empty: '还没有课程，先建一门' })}</div>
    </div>`;
  document.getElementById('btn-new-course').onclick = () => newCourseModal();
}

function newCourseModal() {
  const cls = APP.onto.classes.find((c) => c.id === 'Course');
  const body = U.formHtml(cls.fields, {}, 2);
  modal('新建课程', body, [
    { label: '取消' },
    {
      label: '创建', primary: true, onClick: async () => {
        const data = U.collect(document.getElementById('modal-body'), cls.fields);
        try {
          const row = await api.courseCreate(data);
          toast('已建课程 ' + row.course_code);
          location.hash = '#/courses/' + row.id;
        } catch (e) { toast(e.message, true); throw e; }
      },
    },
  ]);
}

async function viewCourseDetail(params) {
  const cid = params.cid;
  const d = await api.course(cid);
  const c = d.course;
  const st = d.stats || {};
  const rolls = d.rollups || {};
  const sessions = d.sessions || [];
  const sRows = sessions.map((r) => {
    const s = r.session;
    const ev = r.evaluations || {};
    return `<tr>
      <td><a href="#/sessions/${s.id}">${esc(s.session_code)}</a><div class="tiny muted">${esc(String(s.session_date || '').slice(0, 10))}</div></td>
      <td>${esc(s.title || '')}</td>
      <td class="num">${esc(r.weight)}s${r.weight_basis === 'fallback_equal' ? '<div class="tiny muted">缺课时·等权</div>' : ''}</td>
      <td>${rollupCell(ev.video)}</td>
      <td>${rollupCell(ev.audio)}</td>
      <td>${badge(s.state, s.state === '已评价' ? 'ok' : '')}</td>
      <td><button class="mini" data-detach="${s.id}">移出</button></td>
    </tr>`;
  }).join('');

  const domBlock = (dom, label, unit) => {
    const e = rolls[dom];
    if (!e) {
      return `<div class="panel-b" style="border-top:1px solid var(--line-2)">
        <div class="row"><b>${label}</b><span class="spacer"></span>${badge('尚未计算', 'gray')}</div>
        <div class="small muted mt">还没有课程级 ${label} 汇总。点上方「计算整体评价」按课时加权生成。</div></div>`;
    }
    const roll = e.rollup || {};
    const inc = roll.included || [];
    return `<div class="panel-b" style="border-top:1px solid var(--line-2)">
      <div class="row"><b>${label}</b>
        <span class="spacer"></span>
        ${badge(`纳入 ${roll.evaluated_count || 0}/${roll.session_count || 0} 场`, 'gray')}
        ${e.status === '已发布' ? badge('已发布', 'ok') : badge('草稿', 'gray')}</div>
      <div class="row mt" style="gap:26px;align-items:flex-end">
        <div><div class="k small muted">${unit}</div><div style="font-size:30px;font-weight:650">${wOrNull(e.total_w, 1)}</div></div>
        <div><div class="k small muted">课时加权覆盖率 C</div><div style="font-size:22px">${c3(e.coverage_c)}</div></div>
        <div><div class="k small muted">等级</div><div style="font-size:20px;margin-top:2px">${gradeBadge(e.grade)}</div></div>
      </div>
      ${roll.grade_note ? `<div class="small muted mt">${esc(roll.grade_note)}</div>` : ''}
      ${inc.length ? `<table class="tbl compact mt">
        <thead><tr><th>场次</th><th>日期</th><th>课时权重</th><th>${unit}</th><th>C</th><th>等级</th><th>状态</th></tr></thead>
        <tbody>${inc.map((i) => `<tr>
          <td>${esc(i.session)}</td><td class="tiny">${esc(i.date || '')}</td>
          <td class="num">${esc(i.weight)}s</td>
          <td class="num">${wOrNull(i.total_w, 1)}</td>
          <td class="num">${c3(i.coverage_c)}</td>
          <td>${gradeBadge(i.grade)}</td>
          <td class="tiny">${esc(i.status || '')}</td></tr>`).join('')}</tbody></table>` : ''}
      ${(roll.missing || []).length ? `<div class="tiny muted mt">未纳入：
        ${roll.missing.map((m) => esc(m.session)).join('、')}（${esc((roll.missing[0] || {}).reason || '')}）</div>` : ''}
    </div>`;
  };

  $view().innerHTML = `
    <div class="panel mb"><div class="panel-b">
      <div class="row">
        <div style="flex:1;min-width:240px">
          <h1 style="margin-bottom:4px">${esc(c.name)}</h1>
          <div class="small muted">${esc(c.course_code)} ·
            ${esc(c.org || '未填机构')} ·
            目标版本 ${esc(c.objective_version || '—')}</div>
          <div class="row mt">${badge(c.status || '启用', 'gray')}
            ${badge(`${st.session_count} 场`, 'info')}
            ${badge(`已评 视频 ${st.evaluated_video} / 音频 ${st.evaluated_audio}`, 'gray')}
            ${badge(`总课时 ${st.total_span_s}s`, 'gray')}</div>
        </div>
        <div class="row"><a class="btn" href="#/data?c=Course">数据建档</a></div>
      </div>
    </div></div>
    <div class="grid g2">
      <div class="panel">
        <div class="panel-h"><h2>课程场次</h2>
          <div class="row">
            <button id="btn-new-session-here">+ 新建场次</button>
            <button class="primary" id="btn-attach">+ 纳入场次</button>
          </div></div>
        <div class="panel-b tight">
          ${sRows ? `<table class="tbl"><thead><tr><th>场次</th><th>标题</th><th>课时</th>
            <th>视频</th><th>音频</th><th>状态</th><th></th></tr></thead><tbody>${sRows}</tbody></table>`
      : '<div class="empty">这门课还没有关联场次</div>'}
        </div>
      </div>
      <div class="panel">
        <div class="panel-h"><h2>整体课程评价</h2>
          <button class="primary" id="btn-rollup">计算整体评价</button></div>
        ${domBlock('video', '视频域', 'W')}
        ${domBlock('audio', '音频域', 'P')}
      </div>
    </div>`;

  document.getElementById('btn-rollup').onclick = async (e) => {
    e.target.disabled = true;
    try {
      await api.courseEval(cid);
      toast('课程整体评价已生成');
      viewCourseDetail(params);
    } catch (err) { toast(err.message, true); e.target.disabled = false; }
  };
  document.getElementById('btn-attach').onclick = () => attachSessionsModal(cid, params);
  document.getElementById('btn-new-session-here').onclick = async () => {
    const teachers = await api.entities('Teacher', 'limit=100');
    newSessionModal([{ id: c.id, course_code: c.course_code, name: c.name }],
      teachers.rows || [], { courseId: c.id, stayCourse: true });
  };
  document.querySelectorAll('[data-detach]').forEach((b) => {
    b.onclick = async () => {
      if (!confirm('把该场次移出本课程？（场次本身与评价结果都保留）')) return;
      try {
        await api.courseAttach(cid, [b.dataset.detach], 'detach');
        toast('已移出'); viewCourseDetail(params);
      } catch (e2) { toast(e2.message, true); }
    };
  });
}

async function attachSessionsModal(cid, params) {
  const res = await api.sessions('limit=200');
  const free = (res.rows || []).filter((s) => !s.course_id);
  if (!free.length) { toast('没有未归属课程的场次'); return; }
  const body = `<div class="small muted mb">勾选要纳入本课程的场次（已归属其它课程的场次需先移出）</div>
    <div class="grid g1">${free.map((s) => `<label class="fld" style="flex-direction:row;align-items:center;gap:8px">
      <input type="checkbox" value="${s.id}" data-attach>
      <span>${esc(s.session_code)} · ${esc(s.title || '')} · ${esc(String(s.session_date || '').slice(0, 10))}</span>
    </label>`).join('')}</div>`;
  modal('纳入场次', body, [
    { label: '取消' },
    {
      label: '纳入', primary: true, onClick: async () => {
        const ids = Array.from(document.querySelectorAll('[data-attach]:checked')).map((x) => x.value);
        if (!ids.length) { toast('没有勾选场次', true); throw new Error('empty'); }
        try {
          const r = await api.courseAttach(cid, ids, 'attach');
          toast(`已纳入 ${r.count} 场` + (r.failed.length ? `，${r.failed.length} 场失败` : ''));
          viewCourseDetail(params);
        } catch (e) { toast(e.message, true); throw e; }
      },
    },
  ]);
}

// ---------------- 场次详情 ----------------
async function viewSessionDetail(params, q) {
  const sid = params.sid;
  const ov = await api.overview(sid);
  if (q && q.get('tab')) APP.tab[sid] = q.get('tab');
  // 从「待录入」跳进来时带 d=域：A / B3 / C1 两个域同名，光看编号分不出该切哪一域，
  // 不切域就会出现"点 B5 却落在视频域、卡片根本不存在"。
  if (q && ['video', 'audio'].includes(q.get('d'))) APP.domain = q.get('d');
  const tab = APP.tab[sid] || 'overview';
  const s = ov.session;
  // 这里的 crumb 是"场次级"的，会覆盖 route() 写的那一行；
  // 覆盖时必须把「← 返回」一起带上，否则进了场次就没有回上一级的入口。
  $crumb().innerHTML = `<a class="crumb-back" href="#/sessions" title="返回场次列表">← 返回</a>`
    + `<b>${esc(s.session_code)}</b> · ${esc(s.title || '')}`;
  const tabs = [
    ['overview', '概览'], ['assets', '媒资与预处理'], ['objectives', '目标与检查点'],
    ['inputs', '录入与计算'], ['results', '评价结果'], ['manifest', '上云清单'], ['review', '证据与复核'],
  ];
  $view().innerHTML = `
    <div class="panel mb">
      <div class="panel-b">
        <div class="row">
          <div style="flex:1;min-width:240px">
            <h1 style="margin-bottom:4px">${esc(s.title || s.session_code)}</h1>
            <div class="small muted">
              ${esc(s.session_code)} · ${esc(String(s.session_date || '').slice(0, 10))} ${esc(s.start_time || '')} ·
              T=${esc(s.planned_span_s)}s · 在座 ${esc(s.seat_count || '—')} 人
              ${ov.course ? ` · <a href="#/courses/${ov.course.id}">课程 ${esc(ov.course.name)}</a>` : ' · <span class="muted">未关联课程</span>'}
              ${ov.teacher ? ` · 教师 ${esc(ov.teacher.name)}` : ''}
            </div>
          </div>
          <div class="row">${badge(s.state, s.state === '已评价' ? 'ok' : '')}</div>
        </div>
      </div>
    </div>
    <div class="tabs">${tabs.map(([k, label]) => `<button class="${k === tab ? 'active' : ''}" data-tab="${k}">${label}</button>`).join('')}</div>
    <div id="tab-body"></div>`;
  document.querySelectorAll('[data-tab]').forEach((b) => {
    b.onclick = () => { APP.tab[sid] = b.dataset.tab; viewSessionDetail(params); };
  });
  const body = document.getElementById('tab-body');
  if (tab === 'overview') body.innerHTML = tabOverview(ov);
  else if (tab === 'assets') await tabAssets(body, sid, ov);
  else if (tab === 'objectives') await tabObjectives(body, sid, ov);
  else if (tab === 'inputs') await tabInputs(body, sid);
  else if (tab === 'results') await tabResults(body, sid);
  else if (tab === 'manifest') await tabManifest(body, sid);
  else if (tab === 'review') await tabReview(body, sid, ov);
  // 从「待录入」跳进来时，直接把那一张卡滚到眼前并高亮，不用在 g2 长列表里自己找
  const focusCode = q && q.get('ind');
  if (focusCode) {
    const card = document.getElementById('ind-' + focusCode);
    if (card) {
      card.classList.add('focus');
      card.scrollIntoView({ block: 'center', behavior: 'smooth' });
      const first = card.querySelector('input[data-var]');
      if (first) setTimeout(() => first.focus({ preventScroll: true }), 350);
    } else if (tab !== 'inputs') {
      toast(`本域没有 ${focusCode} 这一项，已切到录入与计算`, true);
    }
  }
}

function tabOverview(ov) {
  const s = ov.session;
  const evs = ov.evaluations || [];
  const evCards = ['video', 'audio'].map((d) => {
    const e = evs.find((x) => x.domain === d);
    const nInd = APP.onto?.schemes?.[d]?.indicator_count || 0;
    const label = (d === 'video' ? '视频域' : '音频域') + (nInd ? `（${nInd} 项）` : '');
    if (!e) return `<div class="panel stat"><div class="k">${label}</div><div class="v muted">未评</div><div class="s">去「录入与计算」执行</div></div>`;
    return `<div class="panel stat">
      <div class="k">${label} · ${esc(e.evaluation_code || '')}</div>
      <div class="v">${wOrNull(e.total_w, 1)}<span class="small muted"> / 100</span></div>
      <div class="s">覆盖率 C=${num(e.coverage_c, 3)} · ${gradeBadge(e.grade)} ${e.status === '已发布' ? badge('已发布', 'ok') : badge('草稿', 'gray')}</div>
      <div class="mt">${scoreBar(e.total_w)}</div>
    </div>`;
  }).join('');
  return `
    <div class="grid g2 mb">${evCards}</div>
    <div class="grid g2">
      <div class="panel"><div class="panel-h"><h2>基本信息</h2></div><div class="panel-b">
        ${kv([
    ['场次号', esc(s.session_code)], ['开课日期', esc(String(s.session_date || '').slice(0, 10))],
    ['真实开课点', esc(s.start_time)], ['计划评价跨度 T', esc(s.planned_span_s) + ' 秒'],
    ['在座人数 Nseat', esc(s.seat_count)],
    ['参训者', (ov.participants || 0) + ' 人'], ['目标数', (ov.objectives || []).length + ' 个'],
    ['媒资', (ov.assets || []).length + ' 个'], ['证据', (ov.evidence || 0) + ' 条'],
  ])}</div></div>
      <div class="panel"><div class="panel-h"><h2>指标结果一览</h2><span class="small muted">${(ov.results || []).length} 条 · 按域分组</span></div>
        <div class="panel-b tight">${resultGroups(s.id, ov.results || [])}</div></div>
    </div>`;
}

// 指标结果一览按域分组：音频 A 与视频 A2 编号不同、口径也完全不同，混在一张表里
// 会看成「域串了」（2026-12-08 用户截图指出 A / A2 / B1 / A5 / B2… 交错）。
function resultGroups(sid, results) {
  const body = [['audio', '音频域'], ['video', '视频域']].map(([d, label]) => {
    const rows = results.filter((r) => r.domain === d);
    if (!rows.length) return '';
    const scored = rows.filter((r) => r.availability === 'scored').length;
    return `<div class="row" style="padding:8px 2px 2px;align-items:baseline">
        <b class="small">${label}</b>
        <span class="tiny muted">${rows.length} 项 · 已计分 ${scored}</span>
        <span class="spacer"></span>
        <a class="tiny" href="#/sessions/${sid}?tab=results&d=${d}">看逐项评价 →</a>
      </div>
      ${table([
    { title: '指标', render: (r) => `<b>${esc(r.indicator_code)}</b><div class="tiny muted">${esc(r.name || '')}</div>` },
    { title: '可用性', render: (r) => avaBadge(r.availability) },
    { title: '原始量', render: (r) => (r.raw_value === null || r.raw_value === undefined ? '—' : num(r.raw_value, 3)) },
    { title: '分', render: (r) => (r.score === null || r.score === undefined ? '—' : `<b>${num(r.score, 1)}</b>`) },
  ], rows, { cls: 'compact' })}`;
  }).join('');
  return body || '<div class="empty">尚未计算，去「录入与计算」执行一次</div>';
}

async function tabAssets(body, sid, ov) {
  const caps = APP.caps || (APP.caps = await api.capabilities());
  const avail = Object.fromEntries(caps.items.map((i) => [i.code, i.available]));
  const rows = (ov.assets || []).map((a) => {
    const st = a.state || '';
    const uploaded = a.origin === 'uploaded';
    return `<tr>
      <td><input type="checkbox" class="sel" data-sel="${a.id}" style="width:auto"></td>
      <td><b>${esc(a.asset_code)}</b><div class="tiny muted">${esc(a.role || '')} · ${uploaded ? '上传副本' : '就地登记'}</div></td>
      <td>${esc(a.kind)}</td>
      <td class="small"><span class="cell-clip" title="${esc(a.path)}">${esc(a.path)}</span></td>
      <td class="num">${num(a.duration_s, 1)}</td>
      <td class="num">${esc(a.sample_rate || '—')}${a.channels ? ' / ' + a.channels + 'ch' : ''}</td>
      <td>${badge(st, st === '预处理完成' ? 'ok' : st === '预处理失败' ? 'bad' : '')}</td>
      <td>
        <button class="mini" data-pp="${a.id}">预处理</button>
        <button class="mini" data-tr="${a.id}">导入转写</button>
        <button class="mini" data-del="${a.id}">删除</button>
        <a class="mini btn" href="/api/assets/${a.id}/frames?masked=1" target="_blank">看帧</a>
      </td></tr>`;
  }).join('');
  body.innerHTML = `
    <div class="panel mb"><div class="panel-h"><h2>媒体资产</h2>
      <div class="row">
        <input type="file" id="up-file" multiple accept="video/*,audio/*,.pptx,.ppt,.pdf,.docx,.doc,.txt,.md" style="display:none">
        <button class="primary mini" id="btn-upload">批量上传</button>
        <button class="mini" id="btn-add-asset">挂载本机文件</button>
        <button class="mini" id="btn-pp-sel">批量预处理</button>
        <button class="mini" id="btn-del-sel">删除选中</button>
      </div></div>
      <div class="panel-b">
        <div id="drop-zone" class="drop-zone">
          <b>把视频 / 音频 / 课件拖到这里</b>，或点「批量上传」一次选多个文件。
          <div class="tiny muted mt">上传后自动跑本地预处理（音频→16k 副本与 VAD，视频→抽帧/打码/ROI，课件→页数与标题）。
            上传只保存副本，删除时只删副本；就地登记的源文件永远不动。</div>
        </div>
        <div id="up-progress" class="mt"></div>
      </div>
      <div class="panel-b tight">${rows ? `<table class="tbl"><thead><tr>
        <th style="width:28px"><input type="checkbox" id="sel-all" style="width:auto"></th>
        <th>资产</th><th>类型</th><th>路径</th><th class="num">时长</th><th class="num">采样/声道</th><th>状态</th><th>操作</th>
      </tr></thead><tbody>${rows}</tbody></table>` : '<div class="empty">尚未挂载媒资</div>'}</div></div>
    <div class="grid g2">
      <div class="panel"><div class="panel-h"><h2>本地预处理</h2><span class="small muted">ffmpeg ${avail.ffmpeg ? '可用' : '缺失'}</span></div>
        <div class="panel-b">
          <p class="small muted">按顺序执行：探测 → 抽 16 kHz 单声道副本 → VAD/停顿/F0 → 抽帧 → 人脸打码 → ROI。
          没有 ffmpeg 的步骤会标「跳过」并说明原因。</p>
          <div class="row">
            <button id="pp-all">跑全部步骤</button>
            <button id="pp-audio">只跑音频</button>
            <button id="pp-video">只跑视频</button>
          </div>
          <div id="pp-log" class="mt"></div>
        </div></div>
      <div class="panel"><div class="panel-h"><h2>转写导入</h2><span class="small muted">无本地 ASR 时的补位</span></div>
        <div class="panel-b">
          <p class="small muted">支持 SRT / JSON / TSV / 带时码纯文本。行首可用 [师] / [生] 或 teacher/student 标注角色，
          有了角色才能算 B6 与 C1。</p>
          <label class="fld"><span>粘贴内容</span><textarea id="tr-text" placeholder="1&#10;00:00:01,000 --> 00:00:04,000&#10;[师] 这一页的四个维度分别是什么？"></textarea></label>
          <div class="row"><select id="tr-fmt" style="width:130px">
            <option value="">自动识别</option><option>srt</option><option>json</option><option>tsv</option><option>txt</option>
          </select><button id="btn-import-tr" class="primary">导入</button></div>
        </div></div>
    </div>`;

  const aid = () => (ov.assets || [])[0]?.id;
  const fileInput = document.getElementById('up-file');
  const prog = document.getElementById('up-progress');
  const doUpload = async (fileList) => {
    const files = Array.from(fileList || []).filter(Boolean);
    if (!files.length) return;
    prog.innerHTML = `<div class="small muted">上传中 0%（${files.length} 个文件）…</div>`;
    try {
      const r = await api.upload(sid, files, {
        onProgress: (p) => {
          prog.innerHTML = `<div class="small muted">上传中 ${Math.round(p * 100)}%（${files.length} 个文件）…</div>`;
        },
      });
      renderUploadLog(r);
      toast(`已上传 ${r.count} 个文件${r.failed && r.failed.length ? `，${r.failed.length} 个失败` : ''}`,
        !!(r.failed && r.failed.length));
      if (r.count) setTimeout(() => viewSessionDetail({ sid }), 700);
    } catch (e) {
      prog.innerHTML = `<div class="axiom err">${esc(e.message)}</div>`;
      toast(e.message, true);
    }
  };
  const selected = () => Array.from(document.querySelectorAll('[data-sel]:checked')).map((b) => b.dataset.sel);
  const selAll = document.getElementById('sel-all');
  if (selAll) selAll.onchange = () => document.querySelectorAll('[data-sel]').forEach((c) => { c.checked = selAll.checked; });
  const confirmDelete = (ids) => {
    if (!ids.length) return toast('先勾选要删除的资产', true);
    const names = ids.map((id) => (ov.assets || []).find((a) => a.id === id)?.asset_code || id).join('、');
    modal('删除媒资', `<p>确定删除 <b>${esc(names)}</b>？</p>
      <p class="small muted">上传副本会连同文件一起删除；就地登记的原片只解除登记，不会动你的源文件。</p>`, [
      { label: '取消' },
      {
        label: '删除', primary: true, onClick: async () => {
          try {
            const r = await api.deleteAssets(sid, ids);
            toast(`已删除 ${r.count} 个${r.files_removed ? `，文件 ${r.files_removed} 个` : ''}`);
            viewSessionDetail({ sid });
          } catch (e) { toast(e.message, true); }
        },
      },
    ]);
  };
  document.getElementById('btn-upload').onclick = () => fileInput.click();
  fileInput.onchange = () => { doUpload(fileInput.files); fileInput.value = ''; };
  const dz = document.getElementById('drop-zone');
  if (dz) {
    dz.ondragover = (e) => { e.preventDefault(); dz.classList.add('hot'); };
    dz.ondragleave = () => dz.classList.remove('hot');
    dz.ondrop = (e) => { e.preventDefault(); dz.classList.remove('hot'); doUpload(e.dataTransfer.files); };
  }
  document.getElementById('btn-pp-sel').onclick = async () => {
    const ids = selected();
    if (!ids.length) return toast('先勾选要预处理的资产', true);
    prog.innerHTML = '<div class="small muted">预处理中…</div>';
    try {
      const r = await api.preprocessBatch(sid, ids);
      renderBatchLog(r);
      toast(r.ok ? '批量预处理完成' : '有步骤未完成，见日志', !r.ok);
    } catch (e) { prog.innerHTML = `<div class="axiom err">${esc(e.message)}</div>`; }
  };
  document.getElementById('btn-del-sel').onclick = () => confirmDelete(selected());
  document.querySelectorAll('[data-del]').forEach((b) => {
    b.onclick = () => confirmDelete([b.dataset.del]);
  });
  document.querySelectorAll('[data-pp]').forEach((b) => {
    b.onclick = async () => {
      const r = await api.preprocess(sid, b.dataset.pp, ['probe', 'audio', 'vad', 'frames', 'mask', 'roi']);
      renderPpLog(r);
      toast(r.ok ? '预处理完成' : '部分步骤未完成，见日志', !r.ok);
    };
  });
  document.querySelectorAll('[data-tr]').forEach((b) => {
    b.onclick = () => { document.getElementById('tr-text').focus(); toast('在右侧粘贴转写内容后导入'); };
  });
  const ppAll = document.getElementById('pp-all');
  if (ppAll) ppAll.onclick = async () => {
    if (!aid()) return toast('先挂载媒资', true);
    const r = await api.preprocess(sid, aid(), ['probe', 'audio', 'vad', 'frames', 'mask', 'roi']);
    renderPpLog(r);
  };
  const ppAudio = document.getElementById('pp-audio');
  if (ppAudio) ppAudio.onclick = async () => {
    const a = (ov.assets || []).find((x) => x.kind === 'audio') || (ov.assets || [])[0];
    if (!a) return toast('先挂载媒资', true);
    const r = await api.preprocess(sid, a.id, ['probe', 'audio', 'vad']);
    renderPpLog(r);
  };
  const ppVideo = document.getElementById('pp-video');
  if (ppVideo) ppVideo.onclick = async () => {
    // 视频步骤只处理 video 类型：拿音频跑抽帧只会全标「跳过」，看着像失败
    const a = (ov.assets || []).find((x) => x.kind === 'video');
    if (!a) return toast('还没有视频媒资——只跑视频需要先上传/挂载一个视频', true);
    const r = await api.preprocess(sid, a.id, ['probe', 'frames', 'mask', 'roi']);
    renderPpLog(r);
  };
  const btnImport = document.getElementById('btn-import-tr');
  if (btnImport) btnImport.onclick = async () => {
    if (!aid()) return toast('先挂载媒资', true);
    const text = document.getElementById('tr-text').value.trim();
    if (!text) return toast('先粘贴转写内容', true);
    try {
      const r = await api.transcript(sid, aid(), { text, format: document.getElementById('tr-fmt').value || undefined });
      toast(`已导入 ${r.segments} 段、${r.word_count} 字`);
      document.getElementById('tr-text').value = '';
      viewSessionDetail({ sid });
    } catch (e) { toast(e.message, true); }
  };
  const btnAdd = document.getElementById('btn-add-asset');
  if (btnAdd) btnAdd.onclick = () => addAssetModal(sid, ov);
}

function renderUploadLog(r) {
  const el = document.getElementById('up-progress');
  if (!el) return;
  const created = (r.created || []).map((a) => `<tr><td>${esc(a.asset_code)}</td><td>${esc(a.kind)}</td>
    <td class="small">${esc(a.original_name || '')}</td>
    <td class="num">${a.size_bytes ? (a.size_bytes / 1024 / 1024).toFixed(2) + ' MB' : '—'}</td></tr>`).join('');
  const runs = (r.runs || []).map((x) => {
    if (x.error) return `<div class="axiom err">${esc(x.asset)}：${esc(x.error)}</div>`;
    const steps = (x.run?.steps || []).map((s) => `${esc(s.step)}·${esc(s.state)}`).join('　');
    return `<div class="small">${esc(x.asset)}：${steps || '未执行预处理'}</div>`;
  }).join('');
  const failed = (r.failed || []).map((f) => `<div class="axiom err">${esc(f.file)}：${esc(f.error)}</div>`).join('');
  el.innerHTML = `
    ${created ? `<table class="tbl compact"><thead><tr><th>资产</th><th>类型</th><th>原文件名</th><th class="num">大小</th></tr></thead>
      <tbody>${created}</tbody></table>` : ''}
    ${runs ? `<div class="mt">${runs}</div>` : ''}
    ${failed}`;
}

function renderBatchLog(r) {
  const el = document.getElementById('up-progress');
  if (!el) return;
  el.innerHTML = (r.items || []).map((x) => {
    if (x.run?.steps) {
      const ok = x.run.ok;
      return `<div class="small">${badge(x.asset, ok ? 'ok' : 'warn')} ${x.run.steps.map((s) => `${esc(s.step)}·${esc(s.state)}`).join('　')}</div>`;
    }
    return `<div class="axiom err">${esc(x.asset)}：${esc(x.error || '未知错误')}</div>`;
  }).join('') || '<div class="small muted">没有可处理的资产</div>';
}

function renderPpLog(r) {
  const el = document.getElementById('pp-log');
  if (!el) return;
  el.innerHTML = `<table class="tbl compact"><thead><tr><th>步骤</th><th>状态</th><th>信息</th></tr></thead>
    <tbody>${r.steps.map((s) => `<tr><td>${esc(s.step)}</td>
      <td>${badge(s.state, s.state === '完成' ? 'ok' : s.state === '失败' ? 'bad' : 'gray')}</td>
      <td class="small">${esc(s.message || '')}</td></tr>`).join('')}</tbody></table>
    <div class="tiny muted mt">派生目录：${esc(r.derived_dir)}</div>`;
}

async function addAssetModal(sid, ov) {
  const cls = APP.onto.classes.find((c) => c.id === 'MediaAsset');
  modal('挂载媒资', U.formHtml(cls.fields, { kind: 'audio', role: 'teacher_mic', origin: 'in_place', state: '已登记' }, 2), [
    { label: '取消' },
    {
      label: '登记', primary: true, onClick: async () => {
        const data = U.collect(document.getElementById('modal-body'), cls.fields);
        data.session_id = sid;
        try { await api.create('MediaAsset', data); toast('已登记'); viewSessionDetail({ sid }); }
        catch (e) { toast(e.message, true); throw e; }
      },
    },
  ]);
}

async function tabObjectives(body, sid, ov) {
  const objs = ov.objectives || [];
  body.innerHTML = `
    <div class="panel"><div class="panel-h"><h2>目标与检查点</h2>
      <div class="row">
        <span class="small muted">目标全部批准后，音频 A 才允许出点分（AX14）</span>
        <button class="primary mini" id="btn-new-obj">+ 新建目标</button>
      </div></div>
      <div class="panel-b">
        ${objs.length ? `<div class="tree">${objs.map((o) => `
          <div class="node"><div class="t">
            <b>${esc(o.code)}</b><span>${esc(o.text)}</span>
            <span class="spacer"></span>
            ${badge(o.approved ? '已批准' : '未批准', o.approved ? 'ok' : 'warn')}
            <span class="tiny muted">权重 ${num(o.weight, 3)} · 页码 ${esc(o.pdf_pages || '—')}</span>
            <button class="mini" data-add-ck="${o.id}" data-code="${esc(o.code)}">+ 检查点</button>
            <button class="mini" data-approve="${o.id}" data-cur="${o.approved ? 1 : 0}">${o.approved ? '撤销批准' : '批准'}</button>
          </div>
          <div class="children">${(o.checkpoints || []).map((k) => `<div class="node"><div class="t">
            <b>${esc(k.code)}</b><span class="small">${esc(k.criterion)}</span>
            <span class="tiny muted">权重 ${num(k.weight, 3)}</span></div></div>`).join('')
          || '<div class="small muted">无检查点 —— 检查点是覆盖维度 V 的唯一依据，缺了 V 就是空的</div>'}</div>
        </div>`).join('')}</div>`
          : `<div class="empty">还没有目标。目标用可观察的学习结果写成，批准后才允许 A 出点分。</div>`}
      </div></div>`;
  const newObj = document.getElementById('btn-new-obj');
  if (newObj) newObj.onclick = () => objectiveModal(sid, objs);
  document.querySelectorAll('[data-add-ck]').forEach((b) => {
    b.onclick = () => checkpointModal(sid, b.dataset.addCk, b.dataset.code);
  });
  document.querySelectorAll('[data-approve]').forEach((b) => {
    b.onclick = async () => {
      await api.update('Objective', b.dataset.approve, { approved: b.dataset.cur !== '1' });
      viewSessionDetail({ sid });
    };
  });
}

// 目标编号按现有最大序号 +1 预填：G1、G2…（编号是人看得懂的，不该自动生成随机串）
function nextCode(list, prefix) {
  const max = list.reduce((m, x) => {
    const n = parseInt(String(x || '').replace(prefix, ''), 10);
    return Number.isFinite(n) ? Math.max(m, n) : m;
  }, 0);
  return prefix + (max + 1);
}

function objectiveModal(sid, objs) {
  const cls = APP.onto.classes.find((c) => c.id === 'Objective');
  const def = { code: nextCode(objs.map((o) => o.code), 'G'), weight: 1.0, approved: false };
  modal('新建目标', `${U.formHtml(cls.fields, def, 2)}
    <div class="tiny muted mt">目标要写成「学员能做什么」的可观察结果；权重只在目标之间分配，
    批准后才参与 A 的 U 维度（AX14）。</div>`, [
    { label: '取消' },
    {
      label: '创建', primary: true, onClick: async () => {
        const data = U.collect(document.getElementById('modal-body'), cls.fields);
        data.hasObjective = sid;
        try {
          await api.create('Objective', data);
          toast('已创建目标 ' + (data.code || ''));
          viewSessionDetail({ sid });
        } catch (e) { toast(e.message, true); throw e; }
      },
    },
  ]);
}

function checkpointModal(sid, oid, ocode) {
  const cls = APP.onto.classes.find((c) => c.id === 'Checkpoint');
  const def = { code: 'K1', weight: 1.0 };
  modal('新建检查点 · ' + (ocode || ''), `${U.formHtml(cls.fields, def, 2)}
    <div class="tiny muted mt">检查点是可核验的判据（能在转写/课件里找到证据的那种），
    它支撑覆盖维度 V；判据写不清，c_jk 就只能靠感觉。</div>`, [
    { label: '取消' },
    {
      label: '创建', primary: true, onClick: async () => {
        const body = document.getElementById('modal-body');
        const data = U.collect(body, cls.fields);
        data.hasCheckpoint = oid;
        try {
          await api.create('Checkpoint', data);
          toast('已添加检查点 ' + (data.code || ''));
          viewSessionDetail({ sid });
        } catch (e) { toast(e.message, true); throw e; }
      },
    },
  ]);
}

// ---------------- 音频 A：证据链面板 ----------------
// A 不是「三个数加权」：a_j 落在目标级证据、c_jk 落在检查点级证据、F 落在 R/O/M 时段。
// 这块面板把三条链路摊开：能自动判的先自动判（规则基线），人可逐条覆盖；
// 没有证据的项一律显示「未判」，绝不默认成 0（0 会被读成"确认没讲"）。
const A_GRADES = [['', '未判'], ['0', '0 未讲'], ['0.5', '0.5 部分'], ['1', '1 到位']];
// 段表草稿：系统自动切出来的候选段还没落库，人的标签改动也存在这里，
// 这样「自动切段 → 改标签 → 保存」中间任何一次重绘都不会把改动丢掉。
const A_SEG_DRAFT = new Map();

async function fillAudioA(sid) {
  const el = document.getElementById('audio-a-box');
  if (!el) return;
  let v;
  try {
    v = await api.audioA(sid);
  } catch (e) {
    el.innerHTML = `<div class="tiny muted">A 面板读取失败：${esc(e.message)}</div>`;
    return;
  }
  const win = v.opening_window || {};
  const c = v.computed || {};
  const st = v.auto_grade || {};
  const cov = st.coverage || {};
  const cw = st.courseware || {};
  const sums = (v.segments || {}).sums || {};
  const objs = v.objectives || [];
  const cks = v.checkpoints || [];
  const judgedA = objs.filter((o) => o.grade !== null && o.grade !== undefined).length;
  const judgedC = cks.filter((k) => k.grade !== null && k.grade !== undefined).length;
  const num1 = (x) => (x === null || x === undefined ? '未定' : num(x, 3));
  const rng = (c.F !== null && c.F_hi !== null && c.F_hi - c.F > 1e-9)
    ? `<b>[${num(c.F, 3)}, ${num(c.F_hi, 3)}]</b>` : num1(c.F);

  const gradeCell = (row, kind) => `<select class="mini" data-kind="${kind}" data-tid="${esc(row.id)}"
      data-code="${esc(row.code)}">
      ${A_GRADES.map(([val, label]) =>
    `<option value="${val}" ${String(row.grade ?? '') === val ? 'selected' : ''}>${label}</option>`).join('')}
    </select>
    <div class="tiny muted">${row.auto ? `自动 · 置信度 ${num(row.confidence, 2)}` : (row.grade === null || row.grade === undefined ? '未判' : '人工')}
      ${row.start_s !== null && row.start_s !== undefined ? ` · ${_clock(row.start_s)}–${_clock(row.end_s)}` : ''}</div>
    ${row.quote ? `<div class="tiny muted" title="${esc(row.quote)}">「${esc(String(row.quote).slice(0, 28))}…」</div>` : ''}`;

  const objRows = objs.map((o) => `<tr>
      <td><b>${esc(o.code)}</b><div class="tiny muted">w=${num(o.weight, 2)}</div></td>
      <td class="small">${esc(o.text || '')}${o.approved ? '' : ' ' + badge('未批准', 'warn')}</td>
      <td>${gradeCell(o, 'objective')}</td>
      <td class="num tiny">${o.v_j === null || o.v_j === undefined ? '—' : num(o.v_j, 3)}</td>
    </tr>`).join('');

  const ckRows = cks.map((k) => `<tr>
      <td><b>${esc(k.objective_code)}/${esc(k.code)}</b><div class="tiny muted">q=${num(k.weight, 2)}</div></td>
      <td class="small">${esc(k.criterion || '')}</td>
      <td>${gradeCell(k, 'checkpoint')}</td>
    </tr>`).join('');

  // 段表是「草稿 → 保存」两段式：自动切段只生成候选（不写库），人改完标签再保存。
  // 草稿放在 A_SEG_DRAFT 里，所以任何一次重绘都不会丢掉未保存的改动。
  let draft = A_SEG_DRAFT.get(sid);
  if (!draft) {
    draft = (v.segments && v.segments.rows || []).map((s) => ({
      key: s.id, label: s.label, start_s: s.start_s, end_s: s.end_s,
      note: s.note, saved: true }));
  }
  A_SEG_DRAFT.set(sid, draft);
  const segRows = draft.map((s, i) => {
    const dur = (Number(s.end_s) || 0) - (Number(s.start_s) || 0);
    return `<tr>
      <td><select class="mini" data-seg-label="${i}">
        ${['R', 'O', 'M'].map((x) => `<option ${s.label === x ? 'selected' : ''}>${x}</option>`).join('')}
      </select></td>
      <td><input type="number" step="any" data-seg-start="${i}" value="${s.start_s ?? ''}" style="width:90px"></td>
      <td><input type="number" step="any" data-seg-end="${i}" value="${s.end_s ?? ''}" style="width:90px"></td>
      <td class="tiny muted">${_clock(s.start_s)}–${_clock(s.end_s)} · ${num(dur > 0 ? dur : 0, 0)} s
        ${s.saved ? '' : ' · <b>未保存</b>'}</td>
      <td class="tiny muted">${esc(s.note || '')}</td>
      <td><button class="mini" data-seg-del="${i}">删</button></td>
    </tr>`;
  }).join('');

  const missing = (v.missing || []).slice(0, 6);
  // 没有时段就不写提示：F 是系统量，缺就显示「—」，不需要一句话解释它为什么是空的。
  const fNote = c.bounded
    ? `F 有界（M=${num(sums.M, 0)} s > 0）：按规范<b>只出区间</b>，不给点分`
    : '';

  el.innerHTML = `<div class="hr"></div>
    <div class="row"><b class="small">A 的证据链</b>
      <span class="tiny muted">开场窗 ${num(win.w_s, 1)} s（自开课点起算，{${num(win.t_s, 0)} s}×0.10 与 300 s 取小）
        · 窗内教师话语 ${esc(win.teacher_utterances ?? 0)} 句</span>
      <span class="spacer"></span>
      <button class="mini" id="btn-a-auto">自动判级</button>
      <button class="mini" id="btn-a-seg-suggest">自动切段</button>
      <button class="mini" id="btn-a-seg-add">加时段</button>
      <button class="mini" id="btn-a-seg-save">保存时段</button>
    </div>
    <div class="tiny muted" style="margin-top:4px">自动判级读「已核对转写 + 课件文字层」：
      覆盖率 ${Math.round((cov.ratio || 0) * 100)}%（${esc(cov.basis || '—')}）、
      窗内可判语音 ${Math.round((st.window || {}).coverage * 100) || 0}%、
      课件 ${esc(cw.pages ?? 0)} 页${cw.available ? '' : `（${esc(cw.note || '无可用文字层')}）`}。
      阈值是工程初值（a_full=${num((st.thresholds || {}).a_full, 2)}，c_full=${num((st.thresholds || {}).c_full, 2)}），
      需用真实课堂校准；自动结果写成证据，人工随时可覆盖。</div>

    ${objs.length ? `<div class="mt"><b class="small">目标告知等级 a_j（${judgedA}/${objs.length} 已判）</b>
      <table class="tbl compact mt"><thead><tr><th>目标</th><th>原文</th><th>等级</th><th>v_j</th></tr></thead>
      <tbody>${objRows}</tbody></table></div>`
    : '<div class="axiom warn mt">本场次还没有目标与检查点：先在「目标与检查点」里建，A 的 U、V 都以它们为分母。</div>'}

    ${cks.length ? `<div class="mt"><b class="small">检查点覆盖等级 c_jk（${judgedC}/${cks.length} 已判）</b>
      <table class="tbl compact mt"><thead><tr><th>检查点</th><th>判据</th><th>等级</th></tr></thead>
      <tbody>${ckRows}</tbody></table></div>` : ''}

    <div class="mt"><b class="small">聚焦时段 R/O/M（同一维度不得重叠，重叠即按 AX09 拦截）</b>
      <div class="tiny muted" style="margin-top:2px">「自动切段」把有教师讲授的时段切出来并默认标 R
        （系统只认得出「在讲」，认不出「离题」）；把离题的改为 O、待定的改为 M，再点「保存时段」。
        保存后 F 才有值，A 才出点分。</div>
      ${segRows ? `<table class="tbl compact mt"><thead><tr><th>类</th><th>起(s)</th><th>止(s)</th><th>时长</th><th>说明</th><th></th></tr></thead>
        <tbody>${segRows}</tbody></table>` : '<div class="tiny muted">还没有时段。R=确认讲授且相关，O=讲授但离题，M=讲授但相关性待定（只进区间）。</div>'}
      <div class="tiny muted mt">R ${num(sums.R, 0)} s · O ${num(sums.O, 0)} s · M ${num(sums.M, 0)} s · 分母 E0 ${num(sums.E, 0)} s</div>
    </div>

    <div class="mt"><b class="small">计算结果</b>
      <div class="tiny">U = ${num1(c.U)} · V = ${num1(c.V)} · F = ${rng}
        <span class="muted">→ S_A = 100×(0.15U+0.60V+0.25F)</span></div>
      ${fNote ? `<div class="tiny muted">${fNote}</div>` : ''}
      ${missing.length ? `<div class="tiny muted">还缺：${missing.map(esc).join('；')}</div>` : ''}    </div>`;

  const btnAuto = document.getElementById('btn-a-auto');
  if (btnAuto) btnAuto.onclick = async () => {
    btnAuto.disabled = true;
    btnAuto.textContent = '判级中…';
    try {
      const r = await api.runAAuto(sid);
      toast(`自动判级完成：新增/更新 ${r.created ?? 0} 条证据`);
      fillAudioA(sid);
    } catch (e) {
      toast(e.message, true);
      btnAuto.disabled = false;
      btnAuto.textContent = '自动判级';
    }
  };

  // 等级：改一个存一个（不要求整表重存；漏存的等级会让 U/V 停在"未判"）
  el.querySelectorAll('select[data-tid]').forEach((sel) => {
    sel.onchange = async () => {
      const row = (sel.dataset.kind === 'objective' ? objs : cks)
        .find((x) => String(x.id) === sel.dataset.tid);
      const item = { target_kind: sel.dataset.kind, target_id: sel.dataset.tid,
                     grade: sel.value === '' ? null : Number(sel.value) };
      // 证据必须带时码（AX07）：自动证据沿用它的时码，人工证据默认取整段的前 60 s
      const s = row && row.start_s !== null && row.start_s !== undefined ? row.start_s : 0;
      const e = row && row.end_s !== null && row.end_s !== undefined ? row.end_s : 60;
      if (sel.value !== '') { item.start_s = s; item.end_s = e; }
      try {
        await api.saveAGrades(sid, [item]);
        fillAudioA(sid);
      } catch (err) { toast(err.message, true); }
    };
  });

  // 草稿与输入框双向同步：改了就写回草稿，重绘不会丢
  el.querySelectorAll('[data-seg-label]').forEach((sel) => {
    sel.onchange = () => { const r = draft[Number(sel.dataset.segLabel)]; if (r) { r.label = sel.value; r.saved = false; } };
  });
  el.querySelectorAll('[data-seg-start]').forEach((inp) => {
    inp.oninput = () => { const r = draft[Number(inp.dataset.segStart)]; if (r) { r.start_s = inp.value; r.saved = false; } };
  });
  el.querySelectorAll('[data-seg-end]').forEach((inp) => {
    inp.oninput = () => { const r = draft[Number(inp.dataset.segEnd)]; if (r) { r.end_s = inp.value; r.saved = false; } };
  });

  const segSuggest = document.getElementById('btn-a-seg-suggest');
  if (segSuggest) segSuggest.onclick = async () => {
    segSuggest.disabled = true;
    segSuggest.textContent = '切段中…';
    try {
      const r = await api.suggestASegments(sid);
      const rows = (r.rows || []).map((x) => ({ label: x.label, start_s: x.start_s, end_s: x.end_s,
                                               note: x.note, saved: false }));
      if (!rows.length) {
        toast(r.reason || '没有可切的讲授段', true);
        segSuggest.disabled = false; segSuggest.textContent = '自动切段';
        return;
      }
      A_SEG_DRAFT.set(sid, rows);
      toast(`切出 ${rows.length} 段（共 ${Math.round(rows.reduce((a, x) => a + (x.end_s - x.start_s), 0) / 60)} min），改完标签点「保存时段」`);
      fillAudioA(sid);
    } catch (e) {
      toast(e.message, true);
      segSuggest.disabled = false; segSuggest.textContent = '自动切段';
    }
  };

  const segAdd = document.getElementById('btn-a-seg-add');
  if (segAdd) segAdd.onclick = () => {
    const last = draft.length ? Number(draft[draft.length - 1].end_s) || 0 : 0;
    draft.push({ label: 'R', start_s: Math.round(last), end_s: Math.round(last) + 60, note: '', saved: false });
    fillAudioA(sid);
  };
  el.querySelectorAll('[data-seg-del]').forEach((b) => {
    b.onclick = () => {
      draft.splice(Number(b.dataset.segDel), 1);
      fillAudioA(sid);
    };
  });
  const segSave = document.getElementById('btn-a-seg-save');
  if (segSave) segSave.onclick = async () => {
    const rows = draft.map((s) => ({
      label: s.label,
      start_s: Number(s.start_s),
      end_s: Number(s.end_s),
      note: s.note,
    }));
    try {
      await api.saveASegments(sid, rows);
      A_SEG_DRAFT.delete(sid);
      toast('时段已保存，点「执行评价」刷新 A 的分数');
      fillAudioA(sid);
    } catch (e) { toast(e.message, true); }
  };
}

// 检查点召回：把「最像这个判据的教师原话」按时码排出来，供人判 c_jk。
// 明确写死一句「不写分」：余弦是排序手段，不是覆盖判定。
function _clock(s) {
  const t = Math.max(0, Math.round(Number(s) || 0));
  const h = Math.floor(t / 3600), m = Math.floor((t % 3600) / 60), sec = t % 60;
  return (h ? h + ':' : '') + String(m).padStart(2, '0') + ':' + String(sec).padStart(2, '0');
}

async function fillRetrieval(sid) {
  const el = document.getElementById('retrieval-A');
  if (!el) return;
  let r;
  try {
    r = await api.retrieval(sid);
  } catch (e) {
    el.innerHTML = `<div class="tiny muted">召回状态读取失败：${esc(e.message)}</div>`;
    return;
  }
  const pl = r.plan || {};
  const localEmb = pl.channel === 'local';
  const head = `<div class="row"><b class="small">检查点召回候选</b>
    <span class="tiny muted">${pl.checkpoints || 0} 个检查点 × ${pl.blocks || 0} 个教师话语块
      ${pl.truncated ? '（已按上限均匀抽样）' : ''} · ${esc(pl.provider || '')} / ${esc(pl.model || '')}
      ${localEmb ? '（本机算，话轮不出机）' : ''}</span>
    <span class="spacer"></span>
    <button class="mini" id="btn-run-emb">跑召回</button></div>`;
  if (!r.task) {
    el.innerHTML = head + `<div class="tiny muted mt">还没跑过。召回只读<strong>已核对</strong>转写，
      结果只作人物判读的候选，不写分、不改等级。</div>`;
  } else {
    const t = r.task;
    const list = (r.candidates || []).map((c) => `<details class="mt"><summary class="small">
        <b>${esc(c.objective)}</b> / ${esc(c.checkpoint)}
        ${c.objective_approved ? '' : badge('目标未批准', 'warn')}
        <span class="tiny muted">${esc((c.criterion || '').slice(0, 42))}</span></summary>
        ${(c.top || []).map((x) => `<div class="tiny" style="display:flex;gap:8px;margin-top:3px">
          <span class="mono" style="width:84px;color:var(--ink-3)">${_clock(x.t0)}–${_clock(x.t1)}</span>
          <span class="mono" style="width:42px;text-align:right">${num(x.score, 3)}</span>
          <span style="flex:1">${esc(x.text)}</span></div>`).join('')}</details>`).join('');
    el.innerHTML = head + `<div class="tiny muted mt">任务 ${esc(t.id)} · ${esc(t.created_at)} ·
      ${esc(t.blocks)} 块 · tokens ${esc((t.usage || {}).total_tokens ?? '—')} · ${esc(t.elapsed_s)} s</div>`
      + list + `<div class="tiny muted mt">余弦只用于排序：c_jk 仍由人对着时码判读，本结果不写分、不动等级
        （A 的 V 由你录入的 c_jk 汇总）。</div>`;
  }
  const btn = document.getElementById('btn-run-emb');
  if (btn) btn.onclick = async () => {
    if (!confirm(localEmb
      ? `将在本机用 ${pl.model} 处理 ${pl.texts || '若干'} 条文本（已核对转写的教师话轮 + 检查点判据）。\n`
        + '纯 Python、确定性、零点几秒；不联网、不花钱。它算的是词面相似度，不是语义——\n'
        + '只当粗筛，同义改写会漏，最终 c_jk 仍由你对着时码判。继续？'
      : `将把 ${pl.texts || '若干'} 条文本（已核对转写的教师话轮 + 检查点判据）送到 `
        + `${pl.provider} / ${pl.model}。\n这不含音频、不含原片；按量计费约 0.1 元。继续？`)) return;
    btn.disabled = true;
    btn.textContent = '召回中…';
    try {
      const task = await api.cloudCreate({ session_id: sid, module: 'embedding', domain: 'audio' });
      await api.cloudSend(task.id);
      toast('召回完成');
      fillRetrieval(sid);
    } catch (e) {
      toast(e.message, true);
      btn.disabled = false;
      btn.textContent = '跑召回';
    }
  };
}

// ---------------- 音频 B2/B3/B4/B5/C1：评分明细 ----------------
// 这五项在规范里都是「逐单元判定后取均值/比例」。此前界面只给一个 x 输入框，
// 等于让人先自己算好均值再填：分出来了，但说不清是哪几个单元来的，也抽检不了。
// 现在逐条明细落 GradeUnit，x 由后端汇总成 system 量；表里没有行，就没有 x。
const UNIT_CODES = ['B2', 'B3', 'B4', 'B5', 'C1'];
const UNIT_COLS = {
  B2: [['unit_code', '焦点'], ['start_s', '起(s)'], ['end_s', '止(s)'], ['grade', '等级']],
  B3: [['unit_code', '批次'], ['n_ref', 'N'], ['n_sub', 'S'], ['n_del', 'D'], ['n_ins', 'I'], ['n_correct', 'C']],
  B4: [['unit_code', '单元'], ['start_s', '起(s)'], ['end_s', '止(s)'], ['grade', '等级']],
  B5: [['unit_code', '单元'], ['start_s', '起(s)'], ['end_s', '止(s)'], ['m_i', 'm_i'], ['e_json', '逐行为等级']],
  C1: [['unit_code', '批次'], ['n_ref', '候选'], ['n_correct', '确认']],
};
const UNIT_TITLE = { B2: '焦点', B3: '听写批次', B4: '语义单元', B5: '讲解单元', C1: '核查批次' };
const UNIT_HINT = {
  B2: '逐焦点回听给 b_i，再取均值',
  B3: 'N=参考词次，S/D=替代/遗漏，I=插入单列；C=N−S−D',
  B4: '逐语义单元给 f_i；D_rep 只作诊断',
  B5: 'm_i=适用行为数，行为等级按顺序逗号分隔（如 1,1,0.5）',
  C1: '候选=检出的可疑事件数，确认=回听裁定数；权重 0',
};
const UNIT_NUM = ['start_s', 'end_s', 'm_i', 'n_ref', 'n_correct', 'n_sub', 'n_del', 'n_ins'];

function unitCell(code, key, row) {
  let v = row && row[key] !== null && row[key] !== undefined ? String(row[key]) : '';
  // 行为等级是 1/0.5 这种小值：库里若存成 1.0，表格里看一串 1.0 很吵，显示时抹平
  if (key === 'e_json') v = v.replace(/(\d)\.0+(?![.\d])/g, '$1');
  if (key === 'grade') {
    return `<select class="mini">${[['', '—'], ['0', '0'], ['0.5', '0.5'], ['1', '1']]
      .map(([val, label]) => `<option value="${val}"${v === val ? ' selected' : ''}>${label}</option>`).join('')}</select>`;
  }
  const w = key === 'e_json' ? 140 : (key === 'unit_code' ? 84 : 62);
  return `<input type="text" value="${esc(v)}" style="width:${w}px">`;
}

function unitRowHtml(code, row) {
  const tds = UNIT_COLS[code].map(([k]) => `<td>${unitCell(code, k, row)}</td>`).join('');
  return `<tr>${tds}<td><button class="mini" data-unit-del="1">删</button></td></tr>`;
}

function unitsSumLine(code, view) {
  const f = (view && view.facts) || {};
  const x = f.x === null || f.x === undefined ? '—' : num(f.x, 4);
  if (code === 'C1') {
    return `候选 ${f.N_cand || 0} · 确认 ${f.N_conf || 0} · 状态 <b>${esc(f.status || 'no_data')}</b>`;
  }
  if (code === 'B3') {
    return `批次 ${f.n || 0} · ΣN ${f.N || 0} · ΣC ${f.C || 0} · ΣS ${f.S || 0} · ΣD ${f.D || 0} · ΣI ${f.I || 0} → x = <b>${x}</b>`;
  }
  const extra = code === 'B5' && f.insufficient
    ? `　（${f.insufficient} 个单元缺适用行为数，未计入）` : '';
  return `单元 ${f.n || 0} · Σ等级 ${f.sum == null ? '—' : num(f.sum, 3)} → x = <b>${x}</b>${extra}`;
}

function unitsPanelHtml(code, view) {
  const rows = (view && view.rows) || [];
  const cols = UNIT_COLS[code];
  const autoN = rows.filter((r) => r.source === 'auto').length;
  // 自动判定的行要看得见：否则用户以为这些等级是他自己录的，出了问题也无从追。
  const autoTag = autoN
    ? `<span class="tiny" style="color:#0369a1">· 其中 ${autoN} 行由系统自动判定（规则基线，可直接改；改完保存即转人工）</span>`
    : '';
  return `<div class="mt" data-units="${code}">
    <div class="row"><b class="small">评分明细 · ${UNIT_TITLE[code]}</b><span class="spacer"></span>
      <button class="mini" data-unit-prefill="${code}">预填候选</button>
      <button class="mini" data-unit-add="${code}">加一行</button>
      <button class="mini" data-unit-save="${code}">保存明细</button></div>
    <div class="tiny muted" style="margin-top:2px">${UNIT_HINT[code]} ${autoTag}</div>
    <table class="tbl compact mt"><thead><tr>${cols.map(([, t]) => `<th>${t}</th>`).join('')}<th></th></tr></thead>
      <tbody>${rows.map((r) => unitRowHtml(code, r)).join('')}</tbody></table>
    <div class="tiny muted mt">${unitsSumLine(code, view)}</div>
  </div>`;
}

function collectUnits(code) {
  const box = document.querySelector(`[data-units="${code}"]`);
  if (!box) return [];
  const keys = UNIT_COLS[code].map(([k]) => k);
  const out = [];
  box.querySelectorAll('tbody tr').forEach((tr) => {
    const cells = tr.querySelectorAll('input,select');
    const row = {};
    let empty = true;
    keys.forEach((k, i) => {
      const v = cells[i] ? String(cells[i].value).trim() : '';
      if (v !== '') empty = false;
      row[k] = v === '' ? null : v;
    });
    if (!empty) out.push(row);
  });
  return out;
}

function firstBadUnit(code, rows) {
  // 预填只铺了骨架，等级/听写结果是人判的。这里先在前端挡一道，
  // 免得把「空等级」当成「默认满分」提交上去。
  for (let i = 0; i < rows.length; i += 1) {
    const r = rows[i];
    const n = i + 1;
    if ((code === 'B2' || code === 'B4') && (r.grade === null || r.grade === '')) {
      return `第 ${n} 行还没选等级（0 / 0.5 / 1）`;
    }
    if (code === 'B3' && (r.n_sub === null || r.n_del === null)) {
      return `第 ${n} 行还没填听写结果：替代 S 与遗漏 D 必须由听者填（留空会被当作 0，即"完全听懂"）`;
    }
    if (code === 'B5' && (!r.m_i || !r.e_json)) {
      return `第 ${n} 行还没填 m_i 或逐行为等级`;
    }
    if (code === 'C1' && r.n_ref === null) {
      return `第 ${n} 行还没填候选数`;
    }
  }
  return '';
}

async function tabInputs(body, sid) {
  const domain = APP.domain;
  const [ready, saved, units] = await Promise.all([
    api.readiness(sid, domain), api.inputs(sid, null, domain),
    domain === 'audio' ? api.audioUnits(sid).catch(() => null) : Promise.resolve(null),
  ]);
  const byInd = {};
  (saved.rows || []).forEach((r) => { (byInd[r.indicator_code] = byInd[r.indicator_code] || {})[r.var] = r; });
  const cards = ready.indicators.map((ind) => {
    const vals = byInd[ind.code] || {};
    const parts = ind.parts.length ? ind.parts : [];
    // A 的逐目标/逐检查点等级已经改成「证据驱动」：等级落在 Evidence 上，
    // 走 /audio/a/grades 与 /audio/a/auto（见下方 A 面板），这里只剩 U/V/F 三个合成量。
    const main = parts;
    const hasManual = main.some((p) => !p.auto);
    const row = (p, unitNote) => {
      // 系统量只认 system 来源：库里可能残留旧版本手填的 x（那时允许直接填均值），
      // 它已经不参与计算了，只读块若还显示这个数，就是在拿一个过期值冒充系统结果。
      const src = vals[p.var]?.source;
      const stale = p.auto && src && src !== 'system';
      const cur = stale ? null : vals[p.var]?.value;
      // 系统算出来的量不给输入框：这数由转写/时码/上游等级唯一决定，
      // 允许手改会变成「人编一个值再让系统照着折分」。
      if (p.auto) {
        const shown = cur === null || cur === undefined ? '—' : num(cur, 3);
        return `<div class="part-row">
          <div><b>${esc(p.var)}</b> <span class="muted">${esc(p.label || '')}</span>
            <span class="tiny muted">${esc(unitNote || p.unit || '')} · w=${num(p.w, 2)} · 系统计算</span></div>
          <div style="width:110px"><div class="sys-value${cur === null || cur === undefined ? ' is-empty' : ''}"
            title="由系统取数，不接受手改；要改请改上游输入（转写 / 等级录入）">${shown}</div></div>
        </div>`;
      }
      return `<div class="part-row">
        <div><b>${esc(p.var)}</b> <span class="muted">${esc(p.label || '')}</span>
          <span class="tiny muted">${esc(unitNote || p.unit || '')} · w=${num(p.w, 2)}</span></div>
        <div style="width:110px"><input type="number" step="any" data-var="${p.var}" data-ind="${ind.code}" value="${cur ?? ''}"></div>
      </div>`;
    };
    const inputs = main.map((p) => row(p)).join('');
    const missingMain = (ind.missing || []);
    const gateBoxes = (ind.gates || []).map((g) => (g.auto ? '' : `<label class="tiny" style="display:flex;gap:6px;align-items:flex-start;margin-top:4px">
      <input type="checkbox" data-gate="${g.code}" data-ind="${ind.code}" style="width:auto;margin-top:3px">
      <span>${esc(g.code)} ${esc(g.when)}</span></label>`)).join('');
    // A 的面板里有两张二十来行的表：放在半宽卡片里会被挤成一条，给它通栏。
    // B3（6 列）与 B5（3 列但行为等级是长文本）同理，半宽放不下。
    const wide = (domain === 'audio' && ['A', 'B3', 'B5'].includes(ind.code))
      ? ' style="grid-column:1/-1"' : '';
    return `<div class="ind-card" id="ind-${esc(ind.code)}" data-code="${esc(ind.code)}"${wide}>
      <div class="top">
        <div><span class="ind-code g${ind.group}">${esc(ind.code)}</span>
          <span class="ind-name">${esc(ind.name)}</span></div>
        <div class="right">${implBadge(ind.impl_state)}</div>
      </div>
      <div class="ind-w">权重 ${num(ind.weight, 2)} · ${esc(ind.type)} · ${esc(ind.state === 'auto' ? '可自动取数' : ind.state === 'ready' ? '已齐备' : ind.state === 'blocked' ? '需外部模型' : '待录入')}</div>
      ${ind.state === 'blocked' ? `<div class="gate">${esc(ind.impl_reason || '')}</div>` : ''}
      ${inputs ? `<div class="mt">${inputs}</div>`
        : (domain === 'audio' && ind.code === 'C1'
          ? '<div class="tiny muted mt">核查项没有子变量：在下方登记候选批次与确认数即可。</div>'
          : '<div class="tiny muted mt">该项无子变量（核查项/单值指标）</div>')}
      ${(domain === 'audio' && UNIT_CODES.includes(ind.code))
        ? unitsPanelHtml(ind.code, units && units.units ? units.units[ind.code] : null) : ''}
      ${missingMain.length ? `<div class="tiny muted mt">缺：${missingMain.join('、')}</div>` : ''}
      ${gateBoxes ? `<details class="mt"><summary class="tiny muted">门禁条件（勾选表示已确认触发）</summary>${gateBoxes}</details>` : ''}
      ${(domain === 'audio' && ind.code === 'A') ? '<div id="audio-a-box" class="mt"></div>' : ''}
      ${hasManual ? `<div class="row mt"><button class="mini" data-save="${ind.code}">保存</button></div>`
        : (domain === 'audio' && ind.code === 'A'
          ? '<div class="tiny muted mt">U/V/F 由证据链与 R/O/M 时段决定，不接受直接填写；改下方面板里的等级或时段即可。</div>'
          : (domain === 'audio' && UNIT_CODES.includes(ind.code)
            ? '<div class="tiny muted mt">x 由下方评分明细汇总，不接受直接填写；改一条明细即改 x。</div>'
            : '<div class="tiny muted mt">该项没有人工输入项：数值由评价时自动取数（要改请改转写或上游等级）。</div>'))}
    </div>`;
  }).join('');

  body.innerHTML = `
    <div class="panel mb"><div class="panel-b">
      <div class="row">
        <div class="chip ${domain === 'video' ? 'on' : ''}" id="d-video" style="cursor:pointer">视频域 · ${schemeLabel('video')}</div>
        <div class="chip ${domain === 'audio' ? 'on' : ''}" id="d-audio" style="cursor:pointer">音频域 · ${schemeLabel('audio')}</div>
        <span class="spacer"></span>
        <span class="small muted">方案 ${esc(ready.scheme_version)} · 参数集 ${esc(ready.paramset_version)}
          ${ready.paramset_frozen ? badge('已冻结', 'ok') : badge('未冻结', 'bad')}
          ${ready.objective_approved ? badge('目标已批准', 'ok') : badge('目标未批准', 'warn')}</span>
      </div>
    </div></div>
    <div class="panel mb"><div class="panel-b">
      <div class="row">
        <button class="primary" id="btn-eval" title="预处理 → 转写（缺则自动上云 ASR）→ 判级 → 切段 → 逐项判定 → 算分，一次跑完；B3、C1 按规范不自动">一键跑完${domain === 'video' ? '视频' : '音频'}域评价</button>
        <span class="small muted">计算会先取数、再过门禁、再折分，最后落库并给出覆盖率与短板。</span>
      </div>
      <div id="eval-log" class="mt"></div>
    </div></div>
    <div class="grid g2">${cards}</div>`;

  if (domain === 'audio') { fillAudioA(sid); fillRetrieval(sid); }

  // 明细表：加行/删行只动 DOM，点「保存明细」才落库（与 A 的段表同一套心智）。
  // 不逐行自动保存——录一批单元时中间态不该反复写库。
  document.querySelectorAll('[data-unit-add]').forEach((b) => {
    b.onclick = () => {
      const code = b.dataset.unitAdd;
      const tb = document.querySelector(`[data-units="${code}"] tbody`);
      if (tb) tb.insertAdjacentHTML('beforeend', unitRowHtml(code, {}));
    };
  });
  // 预填候选：系统只铺时码/参考词次/线索，等级留空——b_i / f_i / e_ih 是教学判断，
  // 替人填就是替人下结论；B3 若预填 S/D=0，x 会直接变 1.000 的假满分。
  document.querySelectorAll('[data-unit-prefill]').forEach((b) => {
    b.onclick = async () => {
      const code = b.dataset.unitPrefill;
      try {
        const r = await api.suggestAudioUnits(sid, code);
        const rows = r.rows || [];
        const box = document.querySelector(`[data-units="${code}"]`);
        const tb = box && box.querySelector('tbody');
        if (!tb) return;
        if (!rows.length) { toast(r.reason || '没有可预填的候选', true); return; }
        tb.innerHTML = rows.map((x) => unitRowHtml(code, x)).join('');
        let tag = box.querySelector('[data-draft-tag]');
        if (!tag) {
          tag = document.createElement('div');
          tag.dataset.draftTag = '1';
          tag.className = 'tiny';
          tag.style.cssText = 'margin-top:4px;color:#b45309';
          box.insertBefore(tag, box.lastElementChild);
        }
        tag.textContent = `已预填 ${rows.length} 行草稿（未保存）。${r.reason || ''}`;
        toast(`已预填 ${rows.length} 行，判完等级再点「保存明细」`);
      } catch (e) { toast(e.message, true); }
    };
  });
  document.querySelectorAll('[data-units]').forEach((box) => {
    box.addEventListener('click', (ev) => {
      const del = ev.target.closest('[data-unit-del]');
      if (del) del.closest('tr').remove();
    });
  });
  document.querySelectorAll('[data-unit-save]').forEach((b) => {
    b.onclick = async () => {
      const code = b.dataset.unitSave;
      try {
        const rows = collectUnits(code);
        const bad = firstBadUnit(code, rows);
        if (bad) { toast(bad, true); return; }
        await api.saveAudioUnits(sid, code, rows);
        toast(`${code} 明细已保存，点「一键跑完音频域评价」刷新分数`);
        tabInputs(body, sid);
      } catch (e) { toast(e.message, true); }
    };
  });
  document.getElementById('d-video').onclick = () => { APP.domain = 'video'; tabInputs(body, sid); };
  document.getElementById('d-audio').onclick = () => { APP.domain = 'audio'; tabInputs(body, sid); };

  document.querySelectorAll('[data-save]').forEach((btn) => {
    btn.onclick = async () => {
      const code = btn.dataset.save;
      const values = {};
      document.querySelectorAll(`input[data-ind="${code}"][data-var]`).forEach((i) => {
        if (i.value !== '') values[i.dataset.var] = Number(i.value);
      });
      try {
        await api.saveInputs(sid, { domain, indicator_code: code, values });
        toast(`${code} 已保存 ${Object.keys(values).length} 个值`);
        tabInputs(body, sid);
      } catch (e) { toast(e.message, true); }
    };
  });
  document.querySelectorAll('input[data-gate]').forEach((cb) => {
    cb.onchange = async () => {
      await api.saveInput(sid, {
        domain, indicator_code: cb.dataset.ind, var: 'gate:' + cb.dataset.gate,
        value: cb.checked ? 1 : 0, source: 'manual', note: '门禁条件人工确认',
      });
    };
  });

  document.getElementById('btn-eval').onclick = async (e) => {
    const btn = e.currentTarget;
    const log = document.getElementById('eval-log');
    btn.disabled = true;
    const old = btn.textContent;
    btn.textContent = '正在跑全流程…';
    try {
      await runAutoFlow(sid, domain, log, (r) => {
        const c = r.composite || {};
        return `<div class="panel mt" style="box-shadow:none">
        <div class="panel-b">
          <div class="row"><h3 style="margin:0">C = ${num(c.coverage_c, 3)}</h3>
            <h3 style="margin:0">${domain === 'audio' ? 'P' : 'W'} = ${c.total_w === null || c.total_w === undefined ? '<span class="muted">空</span>' : wOrNull(c.total_w, 1)}</h3>${gradeBadge(c.grade)}</div>
          <div class="small muted mt">${esc(c.grade_note || '')}</div>
          ${list(c.short_board).length ? `<div class="mt">${list(c.short_board).map((x) => badge('短板 ' + x.rule, 'warn')).join(' ')}</div>` : ''}
          ${c.missing?.length ? `<div class="mt">${c.missing.map((m) => `<div class="axiom warn"><b>${esc(m.code)}</b> ${esc(m.availability)}：${esc(m.reason || '')}</div>`).join('')}</div>` : ''}
          <div class="row mt"><span class="tiny muted">本次重算 ${esc(r.ran_at || '')} · 用时 ${r.elapsed_s === undefined ? '—' : r.elapsed_s} 秒 · 结果已落库（草稿）</span>
            <span class="spacer"></span>
            <a class="mini btn" href="#/sessions/${sid}?tab=results&d=${domain}">查看逐项结果 →</a></div>
        </div></div>` + changesPanel(r);
      });
      toast('已重算完成，结果已更新');
    } catch (err) {
      toast(err.message, true);
    } finally { btn.disabled = false; btn.textContent = old; }
  };
}

async function tabResults(body, sid) {
  const d = APP.domain;
  const res = await api.results(sid, d);
  const scheme = await api.indicators(d);
  const weights = Object.fromEntries(scheme.scheme.indicators.map((i) => [i.code, i.weight]));
  const ev = (res.evaluations || []).find((e) => e.domain === d);
  const rows = (res.results || []).filter((r) => r.domain === d)
    .sort((a, b) => (a.availability === 'scored' ? 0 : 1) - (b.availability === 'scored' ? 0 : 1));
  const emptyN = rows.filter((r) => r.score === null || r.score === undefined).length;
  const scoredN = rows.length - emptyN;
  const emptyCell = '<span class="muted" title="证据不足，不出分">空</span>';
  const total = ev ? `
    <div class="panel mb"><div class="panel-b">
      <div class="row">
        <div><div class="k small muted">加权部分和 ${d === 'video' ? 'W' : 'P'}</div><div style="font-size:30px;font-weight:650">${ev.total_w === null || ev.total_w === undefined ? emptyCell : wOrNull(ev.total_w, 1)}</div></div>
        <div style="margin-left:26px"><div class="k small muted">覆盖率 C</div><div style="font-size:30px;font-weight:650">${num(ev.coverage_c, 3)}</div></div>
        <div style="margin-left:26px"><div class="k small muted">等级</div><div style="font-size:22px;margin-top:4px">${gradeBadge(ev.grade)}</div></div>
        <span class="spacer"></span>
        <div class="row">
          ${ev.status === '已发布' ? badge('已发布', 'ok') : ''}
          <button id="btn-pub" class="primary mini">发布</button>
          <button id="btn-wd" class="mini">撤回</button>
        </div>
      </div>
      ${ev.total_w === null || ev.total_w === undefined ? '' : `<div class="mt">${scoreBar(ev.total_w)}</div>`}
      <div class="small muted mt">${esc(ev.conclusion || '')}</div>
      <div class="small mt">可计算 <b>${scoredN}</b> 项 · 为空（证据不足）<b>${emptyN}</b> 项</div>
      ${ev.interval_l !== null && ev.interval_l !== undefined ? `<div class="small muted">总分区间 [${num(ev.interval_l, 1)}, ${num(ev.interval_u, 1)}]</div>` : ''}
      ${list(ev.short_board).length ? `<div class="mt">${list(ev.short_board).map((x) => `<div class="axiom warn">${esc(x.rule)} → ${esc(x.effect)}</div>`).join('')}</div>` : ''}
    </div></div>` : '<div class="panel mb"><div class="panel-b muted">该域尚未计算</div></div>';

  // 结果页原来只跟着 APP.domain 走，进页面看不到「另一域」的存在。
  // 两域是并列的两条评价（AX17：不合成跨域总分），得给出切换入口。
  const domainBar = `<div class="panel mb"><div class="panel-b"><div class="row">
    <div class="chip ${d === 'video' ? 'on' : ''}" id="rs-video" style="cursor:pointer">视频域 · W</div>
    <div class="chip ${d === 'audio' ? 'on' : ''}" id="rs-audio" style="cursor:pointer">音频域 · P</div>
    <span class="spacer"></span>
    <span class="small muted">两域各自成条、不合成跨域总分（AX17）；切到另一域看它自己的覆盖率与缺测</span>
  </div></div></div>`;
  body.innerHTML = domainBar + total + `
    <div class="panel"><div class="panel-h"><h2>分项结果</h2>
      <span class="small muted">${d === 'video' ? '视频域' : '音频域'} · 方案 ${esc(scheme.scheme.scheme_version)}</span></div>
      <div class="panel-b tight">${table([
    { title: '编号', render: (r) => `<b>${esc(r.indicator_code)}</b><div class="tiny muted">w=${num(weights[r.indicator_code], 2)}</div>` },
    { title: '可用性', render: (r) => avaBadge(r.availability) },
    { title: '原始量', render: (r) => (r.raw_value === null ? '—' : num(r.raw_value, 3)) },
    { title: '分项分', cls: 'num', render: (r) => (r.score === null || r.score === undefined ? emptyCell : `<b>${num(r.score, 1)}</b>`) },
    { title: '区间', render: (r) => (r.interval_l === null ? '—' : `[${num(r.interval_l, 1)}, ${num(r.interval_u, 1)}]`) },
    { title: '门禁', render: (r) => badge(r.gate_state, r.gate_state === 'pass' ? 'ok' : r.gate_state === 'blocked' ? 'bad' : 'warn') },
    { title: '说明', render: (r) => `<span class="small">${esc(r.comment || r.empty_reason || r.coverage_note || '')}</span>` },
    { title: '', render: (r) => `<button class="mini" data-detail="${r.indicator_code}">明细</button>` },
  ], rows, { empty: '尚未计算' })}</div></div>`;

  const pub = document.getElementById('btn-pub');
  const rsV = document.getElementById('rs-video');
  const rsA = document.getElementById('rs-audio');
  if (rsV) rsV.onclick = () => { APP.domain = 'video'; tabResults(body, sid); };
  if (rsA) rsA.onclick = () => { APP.domain = 'audio'; tabResults(body, sid); };
  if (pub) pub.onclick = async () => {
    try { await api.publish(sid, d); toast('已发布'); viewSessionDetail({ sid }); }
    catch (e) { toast(e.message, true); }
  };
  const wd = document.getElementById('btn-wd');
  if (wd) wd.onclick = async () => {
    try { await api.withdraw(sid, d); toast('已撤回'); viewSessionDetail({ sid }); }
    catch (e) { toast(e.message, true); }
  };
  document.querySelectorAll('[data-detail]').forEach((b) => {
    b.onclick = () => {
      const r = rows.find((x) => x.indicator_code === b.dataset.detail);
      modal(`${r.indicator_code} 明细`, `<div class="pre"><code>${esc(JSON.stringify(r.detail || {}, null, 1))}</code></div>
        ${r.empty_reason ? `<div class="axiom warn">${esc(r.empty_reason)}</div>` : ''}`);
    };
  });
}

// 课件文字：文本层抽到哪、还缺哪几页、上次识别成什么样。
// 边界写在面板里：识别补的是「课件原话」，不是念读度；A5 的 D 仍要人按互斥时段标。
async function fillSlides(sid, log) {
  const el = document.getElementById('slides-box');
  if (!el) return;
  let r;
  try {
    r = await api.slides(sid);
  } catch (e) {
    el.innerHTML = `<div class="tiny muted">课件状态读取失败：${esc(e.message)}</div>`;
    return;
  }
  const as = r.assets || [];
  if (!as.length) {
    el.innerHTML = `<div class="small muted">该场次没有课件资产：把 PPT/PDF 传到「资产」页，
      跑预处理（probe + slides）就能抽文本层——这一步不联网。</div>`;
    return;
  }
  const rows = as.map((a) => {
    const pend = a.pending_pages || [];
    return `<div class="mb">
      <div class="row"><b class="small">${esc(a.asset_code)}</b>
        <span class="tiny muted">${esc(a.format || '')} · ${esc(a.pages_total || '?')} 页 ·
          文本层 ${esc(a.text_pages ?? 0)} 页 / ${esc(a.text_chars ?? 0)} 字
          ${pend.length
            ? `· 待识别 ${pend.length} 页（${pend.slice(0, 8).map((x) => 'p' + x).join('、')}${pend.length > 8 ? '…' : ''}）`
            : (a.ocr_pages || []).length
              ? `· 全部有字（${esc(a.text_pages ?? 0)} 页文本层 + ${(a.ocr_pages || []).length} 页 OCR）`
              : '· 全部有文本层'}</span>
        ${pend.length ? badge('需 OCR', 'warn') : badge('无需上云', 'ok')}</div>
      ${(a.samples || []).length ? `<details class="mt"><summary class="tiny muted">前几页文本预览</summary>
        <div class="mt">${a.samples.map((p) => `<div class="tiny" style="margin-top:4px">
          <span class="mono" style="color:var(--ink-3)">p${esc(p.page)}</span>
          ${badge(p.source === 'ocr' ? 'OCR' : p.source === 'text' ? '文本层' : '无字',
                  p.source === 'ocr' ? 'warn' : p.source === 'text' ? 'gray' : 'bad')}
          ${esc(p.preview || '（空）')}</div>`).join('')}</div></details>` : ''}
    </div>`;
  }).join('<div class="hr"></div>');
  const pl = r.plan || {};
  const t = r.task;
  const localOcr = pl.channel === 'local';
  const head = `<div class="row"><span class="tiny muted">待识别共 ${esc(pl.pending_pages ?? 0)} 页 ·
      单任务上限 ${esc(pl.budget ?? 60)} 页 · ${esc(pl.provider || '')} / ${esc(pl.model || '')}
      ${localOcr ? '（本机识别，页面图不出机）' : ''}</span>
    <span class="spacer"></span>
    <button class="mini" id="btn-run-ocr" ${pl.pending_pages ? '' : 'disabled'}>识别缺字页</button></div>`;
  // 累计页数按课件页算（几次任务加起来），任务行只报「这一次」——
  // 只显示最后一次，会让人以为两页课件只识别了一页。
  const ocrAll = as.reduce((n, a) => n + (a.ocr_pages || []).length, 0);
  const ocrPages = as.reduce((list, a) => list.concat((a.ocr_pages || []).map((x) => a.asset_code + ' p' + x)), []);
  const cum = ocrAll
    ? `<div class="tiny muted mt">OCR 累计 ${ocrAll} 页${ocrPages.length <= 8 ? '（' + esc(ocrPages.join('、')) + '）' : ''}</div>`
    : '';
  const last = t
    ? cum + `<div class="tiny muted">上次任务：${esc(t.id)} · ${esc(t.created_at || '')} ·
        ${esc(t.pages_ocr ?? '—')}/${esc(t.pages_requested ?? '—')} 页 · ${esc(t.chars ?? '—')} 字 ·
        ${esc(t.elapsed_s ?? '—')} s · tokens ${esc((t.usage || {}).total_tokens ?? '—')}
        ${t.read_ref && t.read_ref.ratio != null
          ? ` · 与讲解重合 ${Math.round(t.read_ref.ratio * 100)}%`
          : t.read_ref && t.read_ref.low_confidence ? ' · 与讲解重合：语料不匹配，不计' : ''}</div>`
    : cum + '<div class="tiny muted mt">还没识别过。文本层已抽到的页不会重复送云。</div>';
  el.innerHTML = head + rows + last;
  const btn = document.getElementById('btn-run-ocr');
  if (btn && !btn.disabled) {
    btn.onclick = async () => {
      if (!confirm(localOcr
        ? `将用本机 ${pl.model} 识别 ${pl.will_send} 页缺字页（CPU，约 2–3 秒/页）。\n`
          + '页面图与原件都不出本机，不产生费用。有文本层的页不重复识别。继续？'
        : `将把 ${pl.will_send} 页缺字页的渲染图送到 ${pl.provider} / ${pl.model}`
          + `（按页计费，单页约 2.5k tokens）。\n有文本层的页不发，原 PDF 不出机。继续？`)) return;
      btn.disabled = true;
      btn.textContent = '识别中…';
      try {
        const task = await api.cloudCreate({ session_id: sid, module: 'ocr', domain: 'video' });
        await api.cloudSend(task.id);
        toast('识别完成');
        fillSlides(sid, log);
      } catch (e) {
        toast(e.message, true);
        if (log) log.innerHTML = `<div class="axiom warn">${esc(e.message)}</div>`;
        btn.disabled = false;
        btn.textContent = '识别缺字页';
      }
    };
  }
}

async function tabManifest(body, sid) {
  const [m, cs] = await Promise.all([api.manifest(sid), api.cloudStatus()]);
  const tasks = await api.cloudTasks(sid);
  const stateKind = (s) => ({ 已回填: 'ok', 待上云: 'info', 未配置: 'warn', 已取消: 'gray', 失败: 'bad' }[s] || 'gray');
  body.innerHTML = `
    <div class="panel"><div class="panel-h"><h2>上云清单</h2>
      ${m.ready ? badge('可以上云', 'ok') : badge('仍有缺项', 'warn')}</div>
      <div class="panel-b">
        <p class="small muted">清单的作用不是判断能不能传，而是传之前缺什么。缺项一律如实标出，不静默通过。</p>
        ${table([
    { title: '项目', key: 'item' },
    { title: '状态', render: (r) => badge(r.state, r.state === 'ok' ? 'ok' : r.state === 'warn' ? 'warn' : r.state === 'skip' ? 'gray' : 'bad') },
    { title: '说明', render: (r) => `<span class="small">${esc(r.detail || '')}</span>` },
    { title: '缺什么', render: (r) => `<span class="small muted">${esc(r.blocked_by || '')}</span>` },
  ], m.items)}
      </div></div>
    <div class="panel mt"><div class="panel-h"><h2>上云任务</h2>
      ${cs.configured ? badge('已配置：' + (cs.provider || '云端'), 'ok') : badge('未配置云端地址', 'warn')}</div>
      <div class="panel-b">
        <div class="small muted">${esc(cs.reason || '已配置云端，可提交任务。')}</div>
        <div class="tiny muted mt">通道：${['embedding', 'ocr'].map((k) => {
    const c = (cs.channels || {})[k] || {};
    return `${esc(k)} <b>${c.channel === 'local' ? '本机' : '云端'}</b>`;
  }).join(' · ')} · asr <b>云端</b>（本机不提供转写，见能力矩阵）</div>
        <div class="tiny muted mt">发送器现状：转写（Paraformer，${U.asrMode(cs.sender || {})}）、
          检查点召回（${esc(((cs.channels || {}).embedding || {}).channel === 'local'
            ? '本机词面召回' : ((cs.senders || {}).embedding || {}).model || '—')}）、
          课件文字（${esc(((cs.channels || {}).ocr || {}).channel === 'local'
            ? '本机 RapidOCR' : (((cs.senders || {}).ocr || {}).model || '—') + '，只送缺字页')}）；
          姿态/学生状态/活动分类/话语评分仍是登记态，不发请求。</div>
        <div class="row mt">
          ${cs.modules.map((mo) => `<button class="mini" data-cloud="${esc(mo.code)}"
            title="${esc(mo.why_cloud)}">提交「${esc(mo.name)}」</button>`).join('')}
          <button class="mini" id="btn-payload">预览载荷</button>
        </div>
        <div id="cloud-log" class="mt"></div>
        <div class="mt">${(tasks.rows || []).length ? `<table class="tbl compact"><thead><tr>
          <th>任务</th><th>模块</th><th>状态</th><th>文件</th><th>建立时间</th><th></th></tr></thead><tbody>
          ${tasks.rows.map((t) => `<tr><td class="mono tiny">${esc(t.id)}</td><td>${esc(t.module_name || t.module)}</td>
            <td>${badge(t.state, stateKind(t.state))}</td>
            <td class="num">${(t.payload?.inputs || []).reduce((n, i) => n + (i.artifacts || []).length, 0)}</td>
            <td class="tiny">${esc(t.created_at || '')}</td>
            <td>${(['asr', 'embedding', 'ocr'].includes(t.module) && (t.state === '待上云' || t.state === '失败'))
              ? `<button class="mini" data-send="${esc(t.id)}" data-mod="${esc(t.module)}">${t.module === 'ocr' ? '识别' : t.module === 'embedding' ? '召回' : '发送'}</button> ` : ''}<button class="mini" data-task="${esc(t.id)}">看载荷</button></td></tr>`).join('')}
          </tbody></table>` : '<div class="small muted">这个场次还没有上云任务。</div>'}</div>
        <div class="row mt"><button class="mini" id="btn-cloud-rules">规则与候选模型</button></div>
      </div></div>
    <div class="panel mt"><div class="panel-h"><h2>课件文字</h2>
      <span class="small muted">文本层本地抽；只有缺字页要识别（走本机还是云端由「能力矩阵」定）；A5 的 D 仍要人按时段标</span></div>
      <div class="panel-b" id="slides-box"><div class="small muted">读取中…</div></div></div>`;
  const log = document.getElementById('cloud-log');
  fillSlides(sid, log);
  document.querySelectorAll('[data-cloud]').forEach((b) => {
    b.onclick = async () => {
      const mod = b.dataset.cloud;
      log.innerHTML = '<div class="small muted">构造载荷中…</div>';
      try {
        // asr 一路音频一条任务：双轨场次（领夹 + 全向）各自转写、各自回填，
        // 角色先验靠机位角色（teacher_mic / room_mic），不靠把两路混成一条。
        let targets = [null];
        if (mod === 'asr') {
          const ov = await api.get(`/api/sessions/${sid}/overview`);
          const av = (ov.assets || []).filter((a) => a.kind === 'audio' || a.kind === 'video');
          if (av.length) targets = av;
        }
        const made = [];
        for (const a of targets) {
          made.push(await api.cloudCreate({ session_id: sid, domain: APP.domain, module: mod,
                                            asset_id: a ? a.id : undefined }));
        }
        log.innerHTML = made.map((t, i) => `<div class="axiom ${t.state === '未配置' ? 'warn' : ''}">
            已登记任务 <b>${esc(t.id)}</b>（${esc(t.module_name)}${targets[i] ? ' · ' + esc(targets[i].asset_code || '') : ''}）
            · 状态 ${esc(t.state)}。</div>`).join('')
          + (made.length > 1 ? '<div class="small muted">双轨：每路音频各一条任务；领夹轨整轨判教师、全向轨整轨判学员。</div>' : '')
          + (made.some((t) => t.state === '未配置')
            ? '<div class="small muted">未配置 ONTO_CLOUD_BASE/KEY，未发出任何请求——这是如实状态，不是失败。</div>' : '');
        toast('任务已登记：' + made[0].state, made[0].state === '未配置');
        setTimeout(() => tabManifest(body, sid), 600);
      } catch (e) {
        log.innerHTML = `<div class="axiom err">${esc(e.message)}</div>
          ${e.detail?.blocked_by ? `<div class="small muted">缺：${esc(e.detail.blocked_by.join('；'))}</div>` : ''}`;
      }
    };
  });
  const bp = document.getElementById('btn-payload');
  if (bp) bp.onclick = async () => {
    try {
      const p = await api.cloudPayload(sid, 'asr', APP.domain);
      log.innerHTML = `<div class="pre"><code>${esc(JSON.stringify(p, null, 1))}</code></div>`;
    } catch (e) {
      log.innerHTML = `<div class="axiom warn">${esc(e.message)}</div>
        ${e.detail?.blocked_by ? `<div class="small muted">缺：${esc(e.detail.blocked_by.join('；'))}</div>` : ''}`;
    }
  };
  document.querySelectorAll('[data-send]').forEach((b) => {
    b.onclick = async () => {
      const tid = b.dataset.send;
      const mod = b.dataset.mod;
      b.disabled = true;
      b.textContent = '进行中…';
      // 提示按「当前通道」写：本机跑的时候写"切片上传"会让人以为数据出过网
      const local = ((cs.channels || {})[mod] || {}).channel === 'local';
      log.innerHTML = mod === 'ocr'
        ? `<div class="axiom">已提交 <b>${esc(tid)}</b>：${local ? '本机 RapidOCR' : '云端 qwen-vl-ocr'}
            正在逐页识别缺文本层的页面。
            <div class="small muted">${local ? '2–3 s/页（CPU），页面图不出本机。' : '单页约 6–7 秒（含渲染与网络），有字的页不发请求。'}
              本页可以切走，回来刷新即可见。</div></div>`
        : mod === 'embedding'
          ? `<div class="axiom">已提交 <b>${esc(tid)}</b>：${local ? '本机词面召回（TF-IDF）' : '正在把教师话轮向量化并算余弦'}
              ${local ? '正在给每个检查点挑候选句' : '按余弦排序'}。
              <div class="small muted">${local ? '纯本地确定性计算，不是语义匹配；' : ''}结果只作判读候选，不写库、不出分。</div></div>`
          : `<div class="axiom">已提交 <b>${esc(tid)}</b>：正在按 5 分钟切片并逐片调用 Paraformer。
              <div class="small muted">90 分钟音频约 18 片，每片数秒到数十秒；本页可以切走，回来刷新即可看结果。</div></div>`;
      try {
        const t = await api.cloudSend(tid);
        const a = t.applied || {};
        log.innerHTML = t.state !== '已回填'
          ? `<div class="axiom err">发送失败：${esc(t.error || t.state)}</div>`
          : mod === 'ocr'
            ? `<div class="axiom ok">识别完成：<b>${esc(tid)}</b> → ${esc(a.pages_ocr ?? '?')}/${esc(a.pages_requested ?? '?')} 页、
                 ${esc(a.chars ?? '?')} 字，已写回 <span class="mono">slides_text.json</span>。
               <div class="small muted">失败页 ${esc(a.pages_failed ?? 0)}；课件与讲解的重合度
                 ${esc(a.read_ref && a.read_ref.ratio != null ? Math.round(a.read_ref.ratio * 100) + '%' : '—')}
                 （只作参考，不是 D 的取值）。A5 的 D 仍需人按互斥时段标注。</div></div>`
            : mod === 'embedding'
              ? `<div class="axiom ok">召回完成：<b>${esc(tid)}</b> → ${esc(a.checkpoints ?? '?')} 个检查点 ×
                   ${esc(a.candidates ?? '?')} 条候选。
                 <div class="small muted">${esc(a.note || '')}</div></div>`
              : `<div class="axiom ok">识别完成：<b>${esc(tid)}</b> → 候选转写 ${esc(a.segments ?? '?')} 句 /
                   ${esc(a.word_count ?? '?')} 字，已挂到 ${esc(a.asset || '')}。
                 <div class="small muted">角色来源 ${esc((a.roles || {}).source || '—')}；时码覆盖
                   ${esc(Math.round(((a.coverage || {}).ratio || 0) * 100))}%。
                   候选不参与计分，请到「证据与复核」核对后才可用。</div>
                 ${(a.warnings || []).map((w) => `<div class="tiny muted">· ${esc(w)}</div>`).join('')}</div>`;
        toast(t.state === '已回填' ? '完成' : '失败', t.state !== '已回填');
        setTimeout(() => tabManifest(body, sid), 900);
      } catch (e) {
        log.innerHTML = `<div class="axiom err">${esc(e.message)}</div>
          ${e.detail && e.detail.state ? `<div class="small muted">任务状态：${esc(e.detail.state)}</div>` : ''}`;
        b.disabled = false;
        b.textContent = mod === 'ocr' ? '识别' : mod === 'embedding' ? '召回' : '发送';
      }
    };
  });
  document.querySelectorAll('[data-task]').forEach((b) => {
    b.onclick = async () => {
      const t = await api.get('/api/cloud/tasks/' + b.dataset.task);
      modal('上云任务 ' + t.id, `<div class="small">状态 <b>${esc(t.state)}</b> · ${esc(t.module_name)}</div>
        <div class="pre"><code>${esc(JSON.stringify(t.payload, null, 1))}</code></div>
        ${(t.log || []).map((l) => `<div class="tiny muted">${esc(l.at)} ${esc(l.msg)}</div>`).join('')}`);
    };
  });
  const rules = document.getElementById('btn-cloud-rules');
  if (rules) rules.onclick = () => modal('上云规则与候选模型', `
    ${(cs.rules || []).map((r) => `<div class="axiom">${esc(r)}</div>`).join('')}
    ${(cs.modules || []).map((mo) => `<div class="mt"><b>${esc(mo.name)}</b>
      <div class="small muted">${esc(mo.why_cloud)}</div>
      ${(mo.candidates || []).map((c) => `<div class="tiny">· ${esc(c.name)}（${esc(c.type)}）${c.note ? '：' + esc(c.note) : ''}</div>`).join('')}
      <div class="tiny muted">接收：${(mo.accepts || []).map(esc).join('、')}</div></div>`).join('')}`);
}

async function tabReview(body, sid, ov) {
  const rows = ov.reviews || [];
  let trs = { rows: [] };
  try { trs = await api.transcripts(sid); } catch (e) { /* 旧数据 */ }
  const trRows = (trs.rows || []).map((t) => `<tr>
    <td>${esc(t.asset_code || '')}<div class="tiny muted mono">${esc(t.transcript_code || '')}</div></td>
    <td>${esc(t.source || '')}</td>
    <td class="num">${esc(t.word_count ?? '—')}</td>
    <td class="num">${esc(t.utterances ?? '—')}</td>
    <td>${badge(t.state, t.state === '已核对' ? 'ok' : t.state === '已冻结' ? 'info' : 'warn')}</td>
    <td>${t.state === '候选' ? `<button class="mini" data-chk="${t.id}">核对通过</button>` : '—'}</td></tr>`).join('');
  body.innerHTML = `
    <div class="panel mb"><div class="panel-h"><h2>转写核对</h2>
      <span class="small muted">候选（含云端 ASR 回填）不参与计分，核对后才可用</span></div>
      <div class="panel-b tight">${trs.rows && trs.rows.length ? `<table class="tbl compact"><thead><tr>
        <th>资产/转写</th><th>来源</th><th class="num">字数</th><th class="num">句数</th><th>状态</th><th>操作</th>
      </tr></thead><tbody>${trRows}</tbody></table>` : '<div class="empty">尚未导入或回填转写</div>'}</div></div>
    <div class="grid g2">
      <div class="panel"><div class="panel-h"><h2>复核记录</h2></div>
        <div class="panel-b tight">${table([
    { title: '指标', key: 'indicator_code' },
    { title: '角色', render: (r) => badge(r.role, r.role === '复核' ? 'info' : 'gray') },
    { title: '复核人', key: 'reviewer' },
    { title: '结论', key: 'verdict' },
    { title: '意见', render: (r) => `<span class="small">${esc(r.note || '')}</span>` },
  ], rows, { empty: '尚无复核记录' })}</div>
        <div class="panel-b">
          <p class="small muted">初评与复核必须分离（AX10）。同一人提交复核会被拒绝。</p>
          <div class="grid g3">
            <input id="rv-ind" placeholder="指标编号，如 A">
            <select id="rv-role"><option>复核</option><option>裁定</option></select>
            <input id="rv-name" placeholder="复核人">
          </div>
          <div class="row mt"><input id="rv-note" placeholder="意见"><button class="primary" id="rv-submit">提交</button></div>
        </div></div>
      <div class="panel"><div class="panel-h"><h2>证据片段</h2><span class="small muted">${ov.evidence || 0} 条</span></div>
        <div class="panel-b">
          <p class="small muted">等级判定必须落到带时码的证据上；证据必须能溯源到媒资（AX07/AX08）。
          没有证据的判定只能记「待复核」。</p>
          <div data-evidence-list class="small muted">在「数据建档 → Evidence」中登记，或用下方快捷登记。</div>
          <div class="hr"></div>
          <div class="grid g3">
            <input id="ev-code" placeholder="证据编号 E01">
            <input id="ev-start" placeholder="起始秒">
            <input id="ev-end" placeholder="结束秒">
          </div>
          <div class="grid g3 mt">
            <select id="ev-kind"><option>audio_clip</option><option>frame</option><option>ocr</option><option>slide</option><option>transcript_span</option></select>
            <select id="ev-target"><option>objective</option><option>checkpoint</option><option>indicator</option></select>
            <select id="ev-asset">${(ov.assets || []).map((a) => `<option value="${a.id}">${esc(a.asset_code)}</option>`).join('')}</select>
          </div>
          <div class="row mt"><input id="ev-note" placeholder="判据/说明"><button id="ev-submit">登记证据</button></div>
        </div></div>
    </div>`;
  document.querySelectorAll('[data-chk]').forEach((b) => {
    b.onclick = async () => {
      try {
        await api.checkTranscript(sid, b.dataset.chk, '已核对');
        toast('已核对：该转写可参与计分');
        viewSessionDetail({ sid });
      } catch (e) { toast(e.message, true); }
    };
  });
  document.getElementById('rv-submit').onclick = async () => {
    try {
      await api.review(sid, {
        indicator_code: document.getElementById('rv-ind').value.trim(),
        role: document.getElementById('rv-role').value,
        reviewer: document.getElementById('rv-name').value.trim() || '评审员',
        note: document.getElementById('rv-note').value,
      });
      toast('复核已记录'); viewSessionDetail({ sid });
    } catch (e) { toast(e.message, true); }
  };
  document.getElementById('ev-submit').onclick = async () => {
    const aid = document.getElementById('ev-asset').value;
    if (!aid) return toast('先挂载媒资', true);
    try {
      await api.create('Evidence', {
        session_id: sid, derivedFrom: aid,
        evidence_code: document.getElementById('ev-code').value.trim() || ('E' + Date.now() % 1000),
        start_s: Number(document.getElementById('ev-start').value || 0),
        end_s: Number(document.getElementById('ev-end').value || 1),
        kind: document.getElementById('ev-kind').value,
        target_kind: document.getElementById('ev-target').value,
        note: document.getElementById('ev-note').value,
        verdict: 'pending',
      });
      toast('证据已登记'); viewSessionDetail({ sid });
    } catch (e) { toast(e.message, true); }
  };
}

// ---------------- 评价执行 ----------------
const AVAIL_TEXT = { scored: '已计分', interval: '仅区间', not_observed: '未观测', pending_review: '待复核', not_applicable: '不适用', zero_denominator: '分母为零' };
// 原始量单位：库里存的是规范化记号（ratio），界面上给人看的是中文
const UNIT_TEXT = { ratio: '比值', ratio_pct: '比例', count: '次', s: '秒', score: '分', ratio_interval: '比值' };

// 一键全流程的步骤条：能自动的标"完成"，做不了的标"等待"并把原因写清，
// 让人一眼看出卡在哪一环（通常是转写），而不是只看到一屏"缺测"。
function stepsRows(steps) {
  return (steps || []).map((s) => {
    const kind = s.ok ? (s.skipped ? 'gray' : 'ok') : (s.skipped ? 'warn' : 'bad');
    const tag = s.ok ? (s.skipped ? '已就绪' : '完成') : (s.skipped ? '等待' : '失败');
    return `<div class="row" style="align-items:flex-start;border-bottom:1px solid var(--line-2);padding:6px 0">
      <div style="min-width:88px"><b class="small">${esc(s.step)}</b></div>
      <div class="tiny muted" style="flex:1;padding-right:8px">${esc(s.detail || '')}</div>
      <div>${badge(tag, kind)}</div>
    </div>`;
  }).join('');
}

function flowSteps(steps, elapsed) {
  if (!Array.isArray(steps) || !steps.length) return '';
  const waiting = steps.filter((s) => !s.ok && s.skipped).length;
  const failed = steps.filter((s) => !s.ok && !s.skipped).length;
  return `<div class="panel mt"><div class="panel-b">
    <div class="row"><b class="small">一键全流程</b><span class="spacer"></span>
      <span class="tiny muted">${elapsed ? `共 ${elapsed} 秒` : ''}</span></div>
    <div class="mt">${stepsRows(steps)}</div>
    ${failed ? `<div class="axiom err mt">有 ${failed} 步失败，先看它写的原因再重试。</div>` : ''}
    ${!failed && waiting ? '<div class="tiny muted mt">标「等待」的步骤缺外部输入（例如目标未批准、门禁未确认），其余环节已跑完；补齐后再点一次即可，已有结果会覆盖。</div>' : ''}
  </div></div>`;
}

// 一键流程的实跑器：起后台任务 → 每 1.2 秒拉一次进度 → 边跑边显示步骤。
// 之所以不直接等 HTTP 返回：缺转写时会真的上云跑 ASR（89 分钟的课要 5–8 分钟），
// 同步请求就是一个几分钟不动的转圈，既看不见卡在哪，也容易被浏览器判超时。
async function runAutoFlow(sid, domain, box, onDone) {
  box.innerHTML = `<div class="panel mt"><div class="panel-b">
    <div class="row"><b class="small">一键全流程 · ${domain === 'audio' ? '音频域' : '视频域'}</b>
      <span class="spacer"></span><span class="tiny muted" data-elapsed>0 秒</span></div>
    <div class="small mt" data-note>正在启动…</div>
    <div class="score-bar mt"><i data-bar style="width:3%"></i></div>
    <div class="mt" data-live></div></div></div>`;
  const t0 = Date.now();
  const tick = setInterval(() => {
    const el = box.querySelector('[data-elapsed]');
    if (el) el.textContent = `${Math.round((Date.now() - t0) / 1000)} 秒`;
  }, 1000);
  const paint = (st) => {
    const n = box.querySelector('[data-note]');
    if (n) n.textContent = st.note || '处理中…';
    const b = box.querySelector('[data-bar]');
    if (b) b.style.width = `${Math.max(3, Math.min(100, st.pct || 3))}%`;
    const live = box.querySelector('[data-live]');
    if (live) live.innerHTML = stepsRows(st.steps);
  };
  let job = null;
  try {
    const started = await api.autoFlowStart(sid, domain);
    job = started.job;
    for (;;) {
      const st = (await api.autoFlowJob(sid, job.id)).job;
      paint(st);
      if (st.state !== 'running') { job = st; break; }
      await new Promise((r) => setTimeout(r, 1200));
    }
  } finally { clearInterval(tick); }

  if (job && job.state === 'done') {
    const r = job.result || {};
    r.job_id = job.id;
    r.elapsed_s = r.elapsed_s === undefined ? job.elapsed_s : r.elapsed_s;
    box.innerHTML = flowSteps(r.steps, job.elapsed_s);
    if (onDone) box.insertAdjacentHTML('beforeend', onDone(r));
    return r;
  }
  const msg = (job && (job.error || job.note)) || '流程失败：没有拿到任务状态';
  box.innerHTML = `<div class="panel mt"><div class="panel-b">
    ${flowSteps((job && job.steps) || [], job && job.elapsed_s)}
    <div class="axiom err">${esc(msg)}</div></div></div>`;
  throw new Error(msg);
}

// 逐项结果表：每一行都给出这一项自己的评价（后端 verdict 生成的中文说明），
// 而不是只有一行 C/W 汇总——汇总只说明"出了多少分"，说不清"哪一项拖了后腿"。
function evalBreakdown(sid, domain, comp, results, note) {
  const field = domain === 'audio' ? 'P' : 'W';
  // 0 权重的核查项（C1）不参与覆盖率：把它算进"缺测"会让人以为少算了一项分，
  // 实际它本来就不进 P/W。所以分母只数计分项。
  const weighted = results.filter((r) => Number(r.weight || 0) > 0);
  const scored = weighted.filter((r) => r.availability === 'scored');
  const missing = weighted.filter((r) => r.availability !== 'scored');
  const audits = results.filter((r) => !Number(r.weight || 0));
  // 从库里读回来时没有 complete 字段（库只存 coverage/total/grade），按覆盖率推回来，
  // 否则重开页面会把"完整音频分"显示成"部分和"。
  const complete = comp.complete === undefined || comp.complete === null
    ? Number(comp.coverage_c || 0) >= 0.9995 : !!comp.complete;
  const body = results.map((r) => {
    const w = r.weight === null || r.weight === undefined ? null : Number(r.weight);
    const s = r.score === null || r.score === undefined ? null : Number(r.score);
    const contrib = w !== null && s !== null ? (w * s).toFixed(1) : '—';
    return `<tr>
      <td><b>${esc(r.indicator_code)}</b><div class="tiny muted">${esc(r.name || '')}</div></td>
      <td class="num">${w === null ? '—' : num(w, 2)}</td>
      <td>${r.raw_value === null || r.raw_value === undefined
    ? '<span class="muted">—</span>'
    : `<span class="mono">${esc(String(r.raw_value).slice(0, 14))}</span>${r.raw_unit ? `<span class="tiny muted"> ${esc(UNIT_TEXT[r.raw_unit] || r.raw_unit)}</span>` : ''}`}</td>
      <td>${badge(AVAIL_TEXT[r.availability] || r.availability, r.availability === 'scored' ? 'ok' : r.availability === 'interval' ? 'info' : 'gray')}</td>
      <td class="num">${s === null ? '<span class="muted">—</span>' : `<b>${num(s, 1)}</b>`}</td>
      <td class="num">${r.interval_l === null || r.interval_l === undefined ? '—' : `[${num(r.interval_l, 1)}, ${num(r.interval_u, 1)}]`}</td>
      <td class="num">${contrib}</td>
      <td class="eval-comment">${esc(r.comment || r.empty_reason || '')}</td>
      <td><a class="mini btn" href="#/sessions/${sid}?tab=inputs&d=${domain}&ind=${encodeURIComponent(r.indicator_code)}"
        title="${s === null ? '去这一项的录入卡补值' : '查看这一项的录入'}">${s === null ? '去录入' : '看录入'}</a></td>
    </tr>`;
  }).join('');
  const shorts = (comp.short_board || []).map((x) => `<div class="axiom warn">短板：${esc(x.rule)} → ${esc(x.effect)}${x.note ? `（${esc(x.note)}）` : ''}</div>`).join('');
  return `<div class="panel mt">
    <div class="panel-h"><h2>${domain === 'video' ? '视频' : '音频'}域逐项评价</h2>
      <span class="small muted">${esc(note || '')}</span></div>
    <div class="panel-b">
      <div class="grid g4 mb">
        <div class="stat"><div class="k">覆盖率 C</div><div class="v">${c3(comp.coverage_c)}</div>
          <div class="s">可算项权重合计 / 全部计分权重</div></div>
        <div class="stat"><div class="k">加权部分和 ${field}</div><div class="v">${wOrNull(comp.total_w, 1)}</div>
          <div class="s">${comp.total_w === null || comp.total_w === undefined ? '没有任何一项具备可算证据'
    : (complete ? '计分项齐全，即完整分（满分 100）' : `满分 ${num(100 * (comp.coverage_c || 0), 1)}（100×C，权重不重标）`)}</div></div>
        <div class="stat"><div class="k">等级</div><div class="v">${comp.grade ? esc(comp.grade) : '无等级'}</div>
          <div class="s">${comp.grade ? '按方案等级线判定' : '只报分项与 ' + field}</div></div>
        <div class="stat"><div class="k">可算 / 缺测</div><div class="v">${scored.length} / ${missing.length}</div>
          <div class="s">计分项共 ${weighted.length} 项${audits.length ? ` · 另 ${audits.length} 项独立核查` : ''}</div></div>
      </div>
      ${comp.grade_note || comp.conclusion ? `<div class="axiom">${esc(comp.grade_note || comp.conclusion)}</div>` : ''}
      ${shorts}
      <div class="panel-b tight mt eval-wrap">
        <table class="tbl compact eval-tbl"><thead><tr>
          <th>指标</th><th class="num">权重</th><th>原始量</th><th>可用性</th>
          <th class="num">分项分</th><th class="num">区间</th><th class="num">贡献</th>
          <th>这一项的具体评价</th><th></th></tr></thead><tbody>${body}</tbody></table>
      </div>
    </div></div>`;
}

// 「上次 → 本次」的逐项对照：同一份转写、同一组参数必然算出同一个分，
// 所以「无变化」不是没算，而是重算后结果一致；有变化说明上游动过。
// 有了这张表，点完按钮就不会再像"把数据库里的旧结果摆出来"。
function changesPanel(r) {
  const rows = r.changes || [];
  if (!rows.length) return '';
  const moved = rows.filter((x) => !['无变化', '两次数值相同（都为空）', '首次'].includes(x.tag)).length;
  const fmt = (v) => (v === null || v === undefined ? '空' : num(v, 1));
  const color = (x) => {
    if (x.tag === '无变化' || x.tag === '两次数值相同（都为空）') return 'muted';
    if (x.tag === '首次') return '';
    return String(x.tag).startsWith('-') ? 'bad' : String(x.tag).startsWith('+') ? 'ok' : '';
  };
  return `<div class="panel mt"><div class="panel-b">
    <div class="row"><b class="small">本次重算 vs 上次</b><span class="spacer"></span>
      <span class="tiny muted">${esc(r.ran_at || '')} · 用时 ${r.elapsed_s === undefined ? '—' : r.elapsed_s} 秒${r.job_id ? ' · 运行号 ' + esc(r.job_id) : ''} · ${r.first_run ? '这是第一次算' : (moved ? moved + ' 项有变化' : '数值与上次一致')}</span></div>
    <div class="panel-b tight mt"><table class="tbl compact"><thead><tr>
      <th>指标</th><th class="num">上次</th><th class="num">本次</th><th>变化</th></tr></thead><tbody>
      ${rows.map((x) => `<tr><td><b>${esc(x.code)}</b></td>
        <td class="num">${fmt(x.before)}</td><td class="num"><b>${fmt(x.after)}</b></td>
        <td><span class="small ${color(x)}">${esc(x.tag)}</span></td></tr>`).join('')}
    </tbody></table></div>
    <div class="tiny muted mt">「无变化」说明这次确实按同一批证据重算过、结果与上次一致；
      有变化说明上游（转写 / 明细 / 时段 / 参数）动过。两次的原始量与逐项评价见下方表格。</div>
  </div></div>`;
}

// 列表上的「音 60.9 / 视 空」小标签：重算完要就地更新，不能停在旧数字上。
function evaluateChips(evs) {
  return (evs || [])
    .map((e) => `<span class="chip">${e.domain === 'video' ? '视' : '音'} ${wOrNull(e.total_w, 1)}</span>`)
    .join(' ') || '<span class="muted">—</span>';
}

// 评价执行页的骨架只铺一次；之后换场次/换域只替换三个容器，不重建整页。
// 以前每次切换都把 #view 整个换掉（还先塞「加载中…」），所以会闪一下白屏。
function evaluateShell() {
  return `<div class="grid g2">
      <div class="panel"><div class="panel-h"><h2>选择场次</h2>
        <span class="small muted">点一行切换；当前场次会高亮</span></div>
        <div class="panel-b tight"><table class="tbl"><thead><tr><th>场次号</th><th>标题</th><th>日期</th><th>已有评价</th></tr></thead>
        <tbody id="ev-pick-body"></tbody></table></div></div>
      <div class="panel" id="ev-ready"></div>
    </div>
    <div id="ev-out"></div>`;
}

function evaluatePickRows(rows, sid) {
  return (rows || []).map((s) => `<tr class="${s.id === sid ? 'sel' : ''}" data-pick="${s.id}">
    <td class="nw"><b>${esc(s.session_code)}</b>${s.id === sid ? ' <span class="chip on">当前</span>' : ''}</td>
    <td class="small">${esc(s.title || '')}</td>
    <td class="nw">${esc(String(s.session_date || '').slice(0, 10))}</td>
    <td class="nw">${evaluateChips(s.evaluations)}</td>
  </tr>`).join('');
}

function evaluateReadyHtml(ready, cur) {
  // 只数计分项：C1 这类 0 权重核查项本来就不进 P/W，算进「可算」会虚高
  const stat = (st) => ready.indicators.filter((i) => Number(i.weight || 0) > 0 && i.state === st).length;
  // 就绪度每一行都能点：待录入 / 不可用 直接进那一项的录入卡（不再让人自己在长列表里找）
  const sid = cur.id;
  const gotoInd = (i) => {
    const stt = i.state === 'ready' ? ['已齐备', 'ok'] : i.state === 'auto' ? ['可自动', 'info']
      : i.state === 'blocked' ? ['不可用', 'bad'] : ['待录入', 'warn'];
    return `<a class="row-go" href="#/sessions/${sid}?tab=inputs&d=${APP.domain}&ind=${encodeURIComponent(i.code)}"
      title="${stt[0]}：打开 ${i.code} 的录入卡">${implBadge(i.impl_state)} ${badge(stt[0], stt[1])}</a>`;
  };
  return `<div class="panel-h"><h2>就绪度</h2>
      <span class="small muted"><b>${esc(cur.session_code || '')}</b> · ${APP.domain === 'audio' ? '音频域' : '视频域'} · ${esc(ready.scheme_version)}</span></div>
    <div class="panel-b">
      <div class="grid g2">
        <div class="stat"><div class="k">可算</div><div class="v">${stat('ready') + stat('auto')}</div><div class="s">已齐备或可自动取数</div></div>
        <div class="stat"><div class="k">待录入</div><div class="v">${stat('need_input')}</div><div class="s">缺子变量，需人工判定</div></div>
        <div class="stat"><div class="k">需外部模型</div><div class="v">${stat('blocked')}</div><div class="s">如实标不适用，不编数值</div></div>
        <div class="stat"><div class="k">参数集</div><div class="v">${ready.paramset_frozen ? '冻结' : '未冻结'}</div><div class="s">${esc(ready.paramset_version)}</div></div>
      </div>
      <div class="row mt">
        <div class="chip ${APP.domain === 'video' ? 'on' : ''}" id="ev-video" style="cursor:pointer">视频域</div>
        <div class="chip ${APP.domain === 'audio' ? 'on' : ''}" id="ev-audio" style="cursor:pointer">音频域</div>
        <span class="spacer"></span>
        <span class="tiny muted">点右侧任一状态可直达该指标的录入窗口</span>
      </div>
      <div class="mt">${ready.indicators.map((i) => `<div class="row" style="justify-content:space-between;border-bottom:1px solid var(--line-2);padding:5px 0">
        <div><b>${esc(i.code)}</b> <span class="small">${esc(i.name)}</span></div>
        <div>${gotoInd(i)}</div>
      </div>`).join('')}</div>
      <div class="row mt"><button class="primary" id="ev-run" title="预处理 → 转写（缺则自动上云 ASR）→ 判级 → 切段 → 逐项判定 → 算分，一次跑完；B3、C1 按规范不自动">一键跑完${APP.domain === 'video' ? '视频' : '音频'}域评价</button></div>
    </div>`;
}

// 打开页面就把上一次算出来的逐项结果摆出来，但要说清它是**库里的旧结果**、什么时候算的，
// 否则用户点完按钮看到同样的数字，会以为没重算。
function evaluateOutHtml(stored, cur, sid) {
  const ev = ((stored && stored.evaluations) || []).find((x) => x.domain === APP.domain);
  const when = ev && ev.updated_at ? String(ev.updated_at).slice(0, 16) : '';
  if (stored && stored.results && stored.results.length) {
    return evalBreakdown(sid, APP.domain, {
      coverage_c: ev ? ev.coverage_c : null, total_w: ev ? ev.total_w : null,
      grade: ev ? ev.grade : null, grade_note: ev ? ev.conclusion : null, short_board: [],
    }, stored.results, `${cur.session_code || ''} · 上次计算 ${when}（读自数据库；点上面的「一键跑完」会真的重跑一遍）`);
  }
  return `<div class="panel mt"><div class="panel-b small muted">
    <b>${esc(cur.session_code || '')}</b> 的${APP.domain === 'video' ? '视频' : '音频'}域还没算过：
    补齐标「待录入」的项后点上面的「一键跑完」，结果会在这里逐项列出每一项的实测值、折分与评价。</div></div>`;
}

// 事件只在骨架铺好时绑一次，用委托：局部更新把按钮换掉了也不用重绑。
function bindEvaluate() {
  const body = document.getElementById('ev-pick-body');
  if (body && !body.dataset.bound) {
    body.dataset.bound = '1';
    body.onclick = (ev) => {
      const tr = ev.target.closest('[data-pick]');
      if (!tr) return;
      evaluateGo(tr.dataset.pick);
    };
  }
  const panel = document.getElementById('ev-ready');
  if (panel && !panel.dataset.bound) {
    panel.dataset.bound = '1';
    panel.onclick = (ev) => {
      const run = ev.target.closest('#ev-run');
      if (run) { runEvaluateFlow(run); return; }
      if (ev.target.closest('#ev-video')) { evaluateGo(APP.evalSid, 'video'); return; }
      if (ev.target.closest('#ev-audio')) { evaluateGo(APP.evalSid, 'audio'); }
    };
  }
}

// 换场次 / 换域：先给即时反馈（高亮行、切域标、轻微变淡），数据回来再局部替换。
function evaluateGo(id, d) {
  const dom = d || APP.domain;
  APP.domain = dom;
  if (id) APP.evalSid = id;
  document.querySelectorAll('[data-pick]').forEach((x) => x.classList.toggle('sel', x.dataset.pick === APP.evalSid));
  const bv = document.getElementById('ev-video');
  const ba = document.getElementById('ev-audio');
  if (bv) bv.classList.toggle('on', dom === 'video');
  if (ba) ba.classList.toggle('on', dom === 'audio');
  // 只让"正在更新的两块"变淡，左侧列表保持清晰——整屏变灰会像闪了一下。
  ['ev-ready', 'ev-out'].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.classList.add('is-loading');
  });
  const h = `#/evaluate?sid=${APP.evalSid}&d=${dom}`;
  if (location.hash === h) {
    viewEvaluate(null, new URLSearchParams({ sid: APP.evalSid, d: dom }));
  } else {
    location.hash = h;
  }
}

async function viewEvaluate(params, q) {
  // 场次列表 15 秒内复用：换域时列表根本没变，再去拉一次只是白等（它还会顺带重算所有场次状态）。
  // 用户真正等的是 readiness + results 两条，那两条仍然并发发。
  const stale = !APP.sessList || !APP.sessList.length || (Date.now() - (APP.sessAt || 0) > 15000);
  if (stale) {
    const l = await api.sessions('limit=50');
    APP.sessList = l.rows;
    APP.sessAt = Date.now();
  }
  const rowsAll = APP.sessList || [];
  // 选中的场次进 URL（#/evaluate?sid=…&d=…）：后退能回上一场次、刷新不掉选择。
  if (q && ['video', 'audio'].includes(q.get('d'))) APP.domain = q.get('d');
  const want = (q && q.get('sid')) || APP.evalSid;
  const sid = (want && rowsAll.some((r) => r.id === want)) ? want : (rowsAll[0] && rowsAll[0].id);
  APP.evalSid = sid;
  if (!sid) { $view().innerHTML = '<div class="empty">还没有场次</div>'; return; }
  const cur = rowsAll.find((s) => s.id === sid) || {};
  // 就绪度和上次结果互不依赖：并起来发，别串成一串等
  const [ready, stored] = await Promise.all([
    api.readiness(sid, APP.domain),
    api.results(sid, APP.domain).catch(() => null),
  ]);
  // 骨架不在（首次进入 / 从别的页回来）才铺整页；否则只换三个容器
  if (!document.getElementById('ev-pick-body')) {
    $view().innerHTML = evaluateShell();
  }
  document.getElementById('ev-pick-body').innerHTML = evaluatePickRows(rowsAll, sid);
  document.getElementById('ev-ready').innerHTML = evaluateReadyHtml(ready, cur);
  document.getElementById('ev-out').innerHTML = evaluateOutHtml(stored, cur, sid);
  bindEvaluate();
  ['ev-ready', 'ev-out'].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.classList.remove('is-loading');
  });
  $view().classList.remove('is-loading');
}

async function runEvaluateFlow(btn) {
  const sid = APP.evalSid;
  const dom = APP.domain;
  const out = document.getElementById('ev-out');
  btn.disabled = true;
  const old = btn.textContent;
  btn.textContent = '正在跑全流程…';
  try {
    await runAutoFlow(sid, dom, out, (r) =>
      changesPanel(r) +
      evalBreakdown(sid, dom, r.composite, r.results,
        `本次重算 ${r.ran_at || ''} · ${r.elapsed_s || '—'} 秒 · 草稿待发布`));
    // 左侧列表的「音 / 视」小标签也要跟上，否则重算完还挂着旧分
    try {
      const st = await api.sessions('limit=50');
      APP.sessList = st.rows;
      APP.sessAt = Date.now();
      const row = document.querySelector(`[data-pick="${sid}"]`);
      const ss = st.rows.find((x) => x.id === sid);
      if (row && ss) row.cells[3].innerHTML = evaluateChips(ss.evaluations);
    } catch (e) { /* 只是列表标签，取不到不影响主流程 */ }
    toast('已重算完成');
    out.scrollIntoView({ block: 'start', behavior: 'smooth' });
  } catch (err) {
    toast(err.message, true);
    out.scrollIntoView({ block: 'start', behavior: 'smooth' });
  } finally { btn.disabled = false; btn.textContent = old; }
}

// ---------------- 本体 ----------------
async function viewOntology() {
  const o = APP.onto || await api.ontology();
  $view().innerHTML = `
    <div class="grid g4 mb">
      ${[['类', o.summary.counts.classes], ['关系', o.summary.counts.relations], ['公理', o.summary.counts.axioms],
      ['受控动作', o.summary.counts.actions]].map(([k, v]) => `<div class="panel stat"><div class="k">${k}</div><div class="v">${v}</div></div>`).join('')}
    </div>
    <div class="split">
      <div class="panel"><div class="panel-h"><h2>概念</h2></div>
        <div class="panel-b tight list-nav">
          ${o.classes.map((c) => `<a href="#/ontology/${c.id}">${esc(c.label)} <span class="tiny muted">${esc(c.id)}</span>
            <span class="spacer"></span><span class="tiny muted">${c.field_count}</span></a>`).join('')}
          ${(o.virtual || []).map((c) => `<a href="#/indicators" class="muted">${esc(c.label)} <span class="tiny">虚拟类</span></a>`).join('')}
        </div></div>
      <div>
        <div class="panel"><div class="panel-h"><h2>受控动作</h2></div>
          <div class="panel-b tight">${table([
    { title: '动作', render: (r) => `<b>${esc(r.label)}</b><div class="tiny muted mono">${esc(r.id)}</div>` },
    { title: '前置条件', render: (r) => `<span class="small">${(r.pre || []).map(esc).join('；')}</span>` },
    { title: '后置', render: (r) => `<span class="small muted">${(r.post || []).map(esc).join('；')}</span>` },
  ], o.actions || [])}</div></div>
      </div>
    </div>`;
}

async function viewOntologyClass(params) {
  const d = await api.ontoClass(params.cid);
  const c = d.class;
  let g = null;
  try {
    const inst = await api.entities(c.id, 'limit=1');
    if (inst.rows && inst.rows[0]) g = await api.graph(c.id, inst.rows[0].id, 1);
  } catch (e) { /* 空类 */ }
  $view().innerHTML = `
    <div class="panel mb"><div class="panel-b">
      <h1>${esc(c.label)} <span class="small muted mono">${esc(c.id)}</span></h1>
      <div class="small muted">${esc(c.comment || '')}</div>
      <div class="row mt">${badge('表 ' + d.table, 'info')}${badge('实例 ' + d.count, 'gray')}
        ${c.parent ? badge('父类 ' + c.parent, 'gray') : badge('顶层类', 'gray')}</div>
    </div></div>
    <div class="grid g2">
      <div class="panel"><div class="panel-h"><h2>数据属性</h2></div>
        <div class="panel-b tight">${table([
    { title: '字段', render: (r) => `<b>${esc(r.label)}</b><div class="tiny mono muted">${esc(r.id)} → ${esc(r.id.replace(/[A-Z]/g, (m) => '_' + m.toLowerCase()).replace(/^_/, ''))}</div>` },
    { title: '类型', render: (r) => esc(r.type) + (r.max ? `(${r.max})` : '') + (r.options ? `：${r.options.join('/')}` : '') },
    { title: '约束', render: (r) => [r.required ? badge('必填', 'warn') : '', r.unique ? badge('唯一', 'info') : '',
      r.default !== undefined && r.default !== null ? badge('默认 ' + r.default, 'gray') : ''].join(' ') },
  ], c.fields || [])}</div></div>
      <div class="panel"><div class="panel-h"><h2>关系</h2></div>
        <div class="panel-b tight">
          ${table([
    { title: '关系', render: (r) => `<b>${esc(r.label)}</b><div class="tiny mono muted">${esc(r.id)}</div>` },
    { title: '方向', render: (r) => `${esc(r.domain)} → ${esc(r.range)}` },
    { title: '基数', render: (r) => badge(r.cardinality, 'gray') },
  ], [...(d.relations_out || []), ...(d.relations_in || [])], { empty: '无' })}
          <div class="panel-b">
            <div class="small muted">落地列：</div>
            ${(d.stored || []).map((s) => `<div class="tiny mono">${esc(s.column)} ← ${esc(s.relation)} (${esc(s.target)})</div>`).join('') || '<div class="tiny muted">无</div>'}
          </div></div></div>
    </div>
    ${g ? `<div class="panel mt"><div class="panel-h"><h2>实例子图</h2><span class="small muted">取自第一条实例，跳数 1</span></div>
      <div class="panel-b">${g.nodes.map((n) => `<div class="row" style="padding:4px 0;border-bottom:1px solid var(--line-2)">
        ${badge(n.label, 'gray')} <span class="small mono">${esc(n.key)}</span></div>`).join('')}
        <div class="mt small muted">边 ${g.edges.length} 条：${g.edges.slice(0, 12).map((e) => `${esc(e.predicate)}`).join('、')}</div>
      </div></div>` : ''}`;
}

// 方案里"几项计分 + 几项核查"要说清：音频 8 项里 C1 权重为 0，
// 只写"8 项"会让人以为有 8 项还要折分。
function cntLabel(sch) {
  const ind = (sch && sch.indicators) || [];
  const scored = ind.filter((i) => Number(i.weight || 0) > 0).length;
  const check = ind.length - scored;
  return check ? `${scored} 项计分 + ${check} 核查` : `${scored} 项`;
}
function schemeLabel(d) {
  const sc = APP.onto?.schemes?.[d] || {};
  const scored = sc.scored_count || 0;
  const check = sc.check_count || 0;
  return check ? `${scored} 项计分 + ${check} 核查` : `${scored} 项`;
}

// ---------------- 指标体系 ----------------
async function viewIndicators() {
  const all = await api.indicators();
  const d = APP.indDomain || 'video';
  const s = all.schemes[d];
  const groups = s.groups || [];
  const cards = s.indicators.map((i) => {
    const parts = (i.parts || []).map((p) => `<div class="part-row">
      <div><b>${esc(p.var)}</b> ${esc(p.label || '')}</div>
      <div class="tiny muted">${esc(p.unit || '')} · w=${num(p.w, 2)} · ${esc(p.scale?.type || '')}</div></div>`).join('');
    // 长公式按 \quad / \qquad 拆成多行：一行一个等式，避免在窄卡片里被横向裁掉
    const texs = [i.formula_tex, i.formula_tex_2].filter(Boolean)
      .flatMap((t) => t.split(/\s*\\(?:q?quad)\s*/).filter(Boolean));
    const fm = texs.length
      ? `<div class="formula-wrap">${texs.map((t, k) => formulaHtml(t, { display: true, plain: k === 0 ? (i.formula || t) : t })).join('')}
          <button class="mini ghost copy-tex" data-tex="${esc(texs.join('\n'))}"
            title="复制 LaTeX 源，可直接粘进 MathType / Word 公式编辑器">复制 LaTeX</button></div>`
      : (i.formula ? `<code class="formula-raw">${esc(i.formula)}</code>` : '');
    return `<div class="ind-card">
      <div class="top"><div><span class="ind-code g${i.group}">${esc(i.code)}</span>
        <span class="ind-name">${esc(i.name)}</span></div>
        <div>${badge(num(i.weight, 2) + ' 权重', 'info')}</div></div>
      <div class="tiny muted">${esc(i.type)} · ${esc(i.implementation || i.impl?.state || '')}</div>
      <div class="small mt">${esc(i.definition || '')}</div>
      ${parts ? `<div class="mt">${parts}</div>` : ''}
      ${fm ? `<div class="mt">${fm}</div>` : ''}
      ${(i.gates || []).length ? `<div class="gate">门禁 ${(i.gates || []).length} 条：${esc((i.gates || [])[0].when)}</div>` : ''}
      <div class="row mt">${implBadge(i.impl?.state)}</div>
    </div>`;
  }).join('');

  $view().innerHTML = `
    <div class="panel mb"><div class="panel-b">
      <div class="row">
        <div class="chip ${d === 'video' ? 'on' : ''}" id="i-video" style="cursor:pointer">视频域 · ${cntLabel(all.schemes.video)}</div>
        <div class="chip ${d === 'audio' ? 'on' : ''}" id="i-audio" style="cursor:pointer">音频域 · ${cntLabel(all.schemes.audio)}</div>
      </div>
      <div class="row mt">${groups.map((g) => `<div class="chip">${esc(g.code)} ${esc(g.label)} · ${num(g.weight, 2)}</div>`).join('')}</div>
    </div></div>
    <div class="grid g2">${cards}</div>
    <div class="panel mt"><div class="panel-h"><h2>全局参数（参数集 ${esc(all.params.version)}）</h2></div>
      <div class="panel-b"><div class="pre"><code>${esc(JSON.stringify(all.params, null, 1))}</code></div></div></div>`;
  document.getElementById('i-video').onclick = () => { APP.indDomain = 'video'; viewIndicators(); };
  document.getElementById('i-audio').onclick = () => { APP.indDomain = 'audio'; viewIndicators(); };
  document.querySelectorAll('.copy-tex').forEach((b) => {
    b.onclick = async () => {
      try {
        await copyText(b.dataset.tex || '');
        toast('LaTeX 已复制，可直接粘进 MathType');
      } catch (e) { toast('复制失败：' + e.message, true); }
    };
  });
}

async function copyText(text) {
  if (navigator.clipboard && navigator.clipboard.writeText) {
    await navigator.clipboard.writeText(text);
    return;
  }
  const ta = document.createElement('textarea');
  ta.value = text;
  ta.style.position = 'fixed';
  ta.style.opacity = '0';
  document.body.appendChild(ta);
  ta.select();
  const okc = document.execCommand('copy');
  document.body.removeChild(ta);
  if (!okc) throw new Error('浏览器拒绝了剪贴板写入');
}

// ---------------- 能力矩阵 ----------------
const CHANNEL_LABEL = { local: ['本地预处理', 'info'], cloud: ['云端模型', 'warn'], none: ['不计划实现', 'gray'] };
function capState(r) {
  if (r.channel === 'none') return badge('不适用', 'gray');
  // 「只登记」不是「待配置」：配了地址也发不出去，这两件事不能合成一个黄标
  if (r.status === 'registered') return badge('只登记 · 无发送器', 'gray');
  // 状态必须跟着「跑在哪」：切到本机后还写「云端可用」，等于告诉人这轮数据出网了
  if (r.status === 'local') return badge('本机可用', 'ok');
  if (r.available) return badge(r.channel === 'cloud' ? '云端可用' : '本机可用', 'ok');
  return r.channel === 'cloud' ? badge('云端待配置', 'warn') : badge('本机不可用', 'bad');
}

// 通道切换：只有三路（转写 / 召回 / 课件文字）本地也有实现，其余没有第二条路。
// 本地不可用时按钮置灰并说明缺什么——不能让人点了才发现跑不起来。
// 「这一路现在用什么实现」由右侧「提供方」列报（随通道变），这里只放按钮与
// 出不出本机的判断——两处都写型号会在窄列里折成三行，谁都读不顺。
function capRoute(r) {
  if (!r.routable) {
    return badge((CHANNEL_LABEL[r.channel] || [r.channel, 'gray'])[0],
                 (CHANNEL_LABEL[r.channel] || [0, 'gray'])[1]);
  }
  const la = (r.route_local || {}).available;
  return `<div class="seg" data-mod="${esc(r.code)}">
      <button data-route="local" class="${r.route === 'local' ? 'on' : ''}"
        ${la ? '' : 'disabled title="本机缺件：' + esc(((r.route_local || {}).missing || []).join('、')) + '"'}>本机</button>
      <button data-route="cloud" class="${r.route === 'cloud' ? 'on' : ''}">云端</button>
    </div>
    <div class="mt4">${r.route === 'local' ? badge('不出本机', 'ok') : badge('派生数据出本机', 'warn')}</div>`;
}

async function viewCapabilities() {
  const m = await api.capabilities();
  const su = m.summary || {};
  $view().innerHTML = `
    <div class="panel mb"><div class="panel-b">
      <h1>能力矩阵</h1>
      <div class="row">
        ${badge(`可用 ${su.available}/${su.total}`, 'info')}
        ${badge(`本机预处理 ${su.local_available}/${su.local_total}`, 'gray')}
        ${(su.route_local || 0) ? badge(`${su.route_local} 路走本机`, 'ok') : ''}
        ${badge(`云端可发 ${su.cloud_available}/${su.cloud_total}`, 'gray')}
        ${badge(`发送器 ${su.sender_ready || 0}/${su.sender_total || 0} 已就绪`,
          (su.sender_ready || 0) === (su.sender_total || 0) && su.sender_total ? 'ok' : 'warn')}
        ${(su.cloud_registered || 0) ? badge(`${su.cloud_registered} 项只登记 · 点发送 400`, 'gray') : ''}
        ${su.cloud_configured ? badge('云端已配置', 'ok') : badge('云端未配置 · 任务只登记不发请求', 'warn')}
      </div>
    </div></div>
    <div class="panel"><div class="panel-b tight">${table([
    { title: '能力', render: (r) => `<b>${esc(r.name)}</b><div class="tiny mono muted">${esc(r.code)}</div>` },
    { title: '跑在哪', render: capRoute },
    { title: '状态', render: capState },
    { title: '提供方', render: (r) => `<span class="small">${esc(r.provider || '—')}</span>` },
    { title: '影响指标', render: (r) => (r.affects || []).map((x) => `<span class="chip tiny">${esc(x)}</span>`).join(' ') },
    { title: '接入方式', render: (r) => `<span class="small">${esc(r.reason || '')}${r.fix ? `<div class="tiny muted">接入：${esc(r.fix)}</div>` : ''}</span>` },
  ], m.items)}</div></div>`;
  document.querySelectorAll('.seg[data-mod]').forEach((seg) => {
    seg.querySelectorAll('button[data-route]').forEach((b) => {
      b.onclick = async () => {
        if (b.disabled || b.classList.contains('on')) return;
        const mod = seg.dataset.mod;
        const to = b.dataset.route;
        b.disabled = true;
        try {
          const r = await api.setChannel(mod, to);
          toast(`${mod} 已切到${to === 'local' ? '本机' : '云端'}`, false);
          if (r && r.note) console.info(r.note);
          viewCapabilities();
        } catch (e) {
          toast(e.message, true);
          b.disabled = false;
        }
      };
    });
  });
}

// ---------------- 数据建档 ----------------
async function viewData(params, q) {
  const cid = q.get('c') || APP.dataClass || 'Course';
  APP.dataClass = cid;
  const cls = APP.onto.classes.find((c) => c.id === cid) || APP.onto.classes[0];
  const res = await api.entities(cls.id, 'limit=100');
  const colsOf = (rows) => {
    const keys = new Set();
    rows.slice(0, 8).forEach((r) => Object.keys(r).forEach((k) => keys.add(k)));
    return [...keys].filter((k) => !['deleted_at'].includes(k)).slice(0, 9);
  };
  const keys = colsOf(res.rows || []);
  $view().innerHTML = `
    <div class="split">
      <div class="panel"><div class="panel-h"><h2>概念</h2></div>
        <div class="panel-b tight list-nav">
          ${APP.onto.classes.map((c) => `<a class="${c.id === cls.id ? 'active' : ''}" href="#/data?c=${c.id}">${esc(c.label)}
            <span class="tiny muted">${esc(c.id)}</span></a>`).join('')}
        </div></div>
      <div>
        <div class="panel mb"><div class="panel-h">
          <h2>${esc(cls.label)} <span class="small muted">${res.total} 条</span></h2>
          <div class="row"><button class="primary mini" id="btn-new">+ 新建</button>
            <button class="mini" id="btn-schema">查看字段</button></div></div>
          <div class="panel-b tight">${table(keys.map((k) => ({
    title: k, render: (r) => {
      const v = r[k];
      if (v === null || v === undefined) return '<span class="muted">—</span>';
      if (typeof v === 'object') return `<span class="tiny mono">${esc(JSON.stringify(v).slice(0, 40))}</span>`;
      return `<span class="${String(v).length > 40 ? 'cell-clip' : ''}">${esc(String(v).slice(0, 80))}</span>`;
    },
  })).concat([{ title: '', render: (r) => `<button class="mini" data-edit="${r.id}">编辑</button>
      <button class="mini danger" data-del="${r.id}">删除</button>` }]), res.rows, { empty: '这个类还没有实例' })}</div></div>
      </div>
    </div>`;
  document.getElementById('btn-new').onclick = () => dataModal(cls, null);
  document.getElementById('btn-schema').onclick = async () => {
    const d = await api.ontoClass(cls.id);
    modal(cls.label + ' · 字段', `<div class="pre"><code>${esc(JSON.stringify(d.class.fields, null, 1))}</code></div>`);
  };
  document.querySelectorAll('[data-edit]').forEach((b) => {
    b.onclick = async () => dataModal(cls, res.rows.find((r) => r.id === b.dataset.edit));
  });
  document.querySelectorAll('[data-del]').forEach((b) => {
    b.onclick = async () => {
      if (!confirm(`确认删除该 ${cls.label}？软删除会保留审计。`)) return;
      try { await api.remove(cls.id, b.dataset.del); toast('已删除'); viewData(params, q); }
      catch (e) { toast(e.message, true); }
    };
  });
}

function dataModal(cls, row) {
  const rels = (cls.relations_out || []);
  modal((row ? '编辑 ' : '新建 ') + cls.label, U.formHtml(cls.fields, row || {}, 2), [
    { label: '取消' },
    {
      label: row ? '保存' : '创建', primary: true, onClick: async () => {
        const data = U.collect(document.getElementById('modal-body'), cls.fields);
        try {
          if (row) await api.update(cls.id, row.id, data);
          else await api.create(cls.id, data);
          toast('已保存'); route();
        } catch (e) { toast(e.message, true); throw e; }
      },
    },
  ]);
}

// ---------------- 数据库 ----------------
const DB_STMT_LABEL = { list: '列表查询', row: '单行查询', insert: '新增语句', update: '修改语句', delete: '删除语句' };

async function viewDb(params = {}) {
  const [info, tb] = await Promise.all([api.dbInfo(), api.dbTables()]);
  const names = (tb.tables || []).map((t) => t.name);
  if (params.table && names.includes(params.table)) { APP.dbTable = params.table; APP.dbStmt = null; }
  // 缓存的表名可能来自上一次库（换库/重建后失效），先落到清单里真实存在的那一张
  if (!names.includes(APP.dbTable)) APP.dbTable = names[0];
  const cur = APP.dbTable;
  if (!cur) {
    // 库还没建表（MySQL 刚起、schema 未同步）：给可操作的提示，而不是抛「只允许查看…」
    $view().innerHTML = `<div class="panel"><div class="panel-b">
      <h3>数据库还没有可查看的表</h3>
      <p class="small muted">${info.ok
    ? '连接正常，但当前库里还没有本体生成的表。执行一次 schema 同步即可：'
      + '<code>python backend/tools/schema_sync.py</code>'
    : '数据库未连接：' + esc(info.error || '原因不明')} 表结构由本体生成，建好后本页会列出全部表与说明。</p>
    </div></div>`;
    return;
  }
  const data = await api.dbRows(cur, 30, 0);
  const doc = data.doc || { columns: [], notes: [], relations: [] };
  const st = data.statements || {};
  const stKeys = Object.keys(st).filter((k) => k !== 'note');
  const pick = stKeys.indexOf(APP.dbStmt) >= 0 ? APP.dbStmt : stKeys[0];
  const cls = doc.class ? APP.onto.classes.find((c) => c.id === doc.class) : null;
  const keys = Object.keys(data.rows[0] || {}).slice(0, 9);
  const cols = keys.map((k) => ({
    title: k, render: (r) => {
      const v = r[k];
      if (k === 'deleted_at' && v) return `<span class="tiny">${esc(String(v).slice(0, 19))}</span> ${badge('软删', 'gray')}`;
      if (v === null || v === undefined) return '<span class="muted">NULL</span>';
      if (typeof v === 'object') return `<span class="tiny mono">${esc(JSON.stringify(v))}</span>`;
      return `<span class="mono tiny">${esc(String(v).slice(0, 60))}</span>`;
    },
  }));
  if (doc.editable) {
    cols.push({
      title: '', render: (r) => `<button class="mini" data-dbe="${r.id}">编辑</button>
        <button class="mini danger" data-dbd="${r.id}">删除</button>`,
    });
  }
  $view().innerHTML = `
    <div class="panel mb"><div class="panel-b">
      <div class="row">
        <div>${badge(info.ok ? '已连接' : '未连接', info.ok ? 'ok' : 'bad')}
          <span class="small mono">${esc(info.host)}:${esc(info.port)}/${esc(info.database)}</span></div>
        <span class="muted small">用户 ${esc(info.user)} · MySQL ${esc(info.version || '')} · ${tb.tables.length} 张表</span>
      </div>
    </div></div>
    <div class="db-layout">
      <div class="panel db-nav"><div class="panel-h"><h2>表</h2><span class="small muted">${tb.tables.length}</span></div>
        <div class="panel-b tight list-nav">
          ${tb.tables.map((t) => `<a class="${t.name === cur ? 'active' : ''}" href="#/db/${t.name}">
            ${esc(t.name)} <span class="tiny muted">${t.actual_rows}</span></a>`).join('')}
        </div></div>

      <div>
        <div class="panel mb"><div class="panel-h">
          <h2>${esc(cur)} <span class="small muted">${data.total} 行 · 显示前 30</span></h2>
          <div class="row">${doc.editable
    ? '<button class="primary mini" id="btn-db-new">+ 新增一行</button>'
    : '<span class="small muted">系统维护，只读</span>'}</div></div>
          <div class="panel-b tight db-table">${table(cols, data.rows)}</div></div>

        <div class="panel"><div class="panel-h"><h2>SQL 查看</h2>
          <span class="small muted">系统实际执行的语句 · 只读</span></div>
          <div class="panel-b">
            <div class="row wrap">${stKeys.map((k) => `<a class="chip ${k === pick ? 'on' : ''}" data-st="${k}" href="javascript:void 0">${DB_STMT_LABEL[k] || k}</a>`).join('')}</div>
            <div class="pre mt"><code id="sql-view">${esc(st[pick] || '—')}</code></div>
            <div class="row mt">
              <button class="mini" id="btn-copy-sql">复制语句</button>
              ${st.note ? `<span class="small muted">${esc(st.note)}</span>` : ''}
            </div>
            <div class="tiny muted mt">增 / 改 / 删只能点按钮：参数校验、公理检查、审计都由系统做，界面上不开放手写 SQL。</div>
          </div></div>
      </div>

      <div class="panel db-doc-panel"><div class="panel-h"><h2>表说明</h2>
        <span class="small muted">${esc(doc.label || '')}</span></div>
        <div class="panel-b">
          <div class="db-meta">
            <div class="db-meta-comment small">${esc(doc.comment || '（本体里没给这个类写注释）')}</div>
            <div class="db-meta-kv">
              <span>表名 <code class="tiny">${esc(cur)}</code></span>
              <span>对应类 ${doc.class
    ? `<a href="#/ontology/${doc.class}">${esc(doc.label)} <span class="tiny muted">${esc(doc.class)}</span></a>`
    : '<span class="muted">无（关系边表）</span>'}</span>
              <span>行数 <b>${data.total}</b></span>
              <span>字段 <b>${(doc.columns || []).length}</b></span>
            </div>
          </div>
          <h3 class="mt">字段含义</h3>
          <div class="db-doc db-doc-cols">${(doc.columns || []).map((c) => `<div class="db-doc-row">
              <code>${esc(c.column)}</code>
              <div><b>${esc(c.label)}</b> <span class="tiny muted">${esc(c.type)}</span>
                ${c.required ? badge('必填', 'info') : ''}${c.unique ? badge('唯一', 'info') : ''}${c.managed ? badge('系统写', 'gray') : ''}
                ${c.comment ? `<div class="tiny muted">${esc(c.comment)}</div>` : ''}</div>
            </div>`).join('')}</div>
          ${(doc.relations || []).length ? `<h3 class="mt">关系列</h3>
            <div class="db-doc db-doc-cols">${doc.relations.map((r) => `<div class="db-doc-row">
              <code>${esc(r.column)}</code>
              <div>${esc(r.label)}
                <span class="tiny muted">${esc(r.cardinality || '')}${r.direction === 'range' ? ' · 反向列' : ''}</span>
                ${r.comment ? `<div class="tiny muted">${esc(r.comment)}</div>` : ''}</div>
            </div>`).join('')}</div>` : ''}
          ${(doc.notes || []).length ? `<h3 class="mt">说明</h3>
            <ul class="db-notes">${doc.notes.map((n) => `<li class="tiny muted">${esc(n)}</li>`).join('')}</ul>` : ''}
        </div></div>
    </div>`;

  document.querySelectorAll('[data-st]').forEach((a) => {
    a.onclick = () => { APP.dbStmt = a.dataset.st; viewDb(); };
  });
  const btnCopy = document.getElementById('btn-copy-sql');
  if (btnCopy) {
    btnCopy.onclick = async () => {
      await copyText(document.getElementById('sql-view').textContent);
      toast('语句已复制');
    };
  }
  const btnNew = document.getElementById('btn-db-new');
  if (btnNew && cls) btnNew.onclick = () => dataModal(cls, null);
  document.querySelectorAll('[data-dbe]').forEach((b) => {
    b.onclick = () => {
      if (!cls) return;
      dataModal(cls, data.rows.find((r) => r.id === b.dataset.dbe));
    };
  });
  document.querySelectorAll('[data-dbd]').forEach((b) => {
    b.onclick = async () => {
      if (!cls) return;
      const row = data.rows.find((r) => r.id === b.dataset.dbd) || {};
      const name = row.name || row.title || row.session_code || row.course_code || b.dataset.dbd;
      if (!confirm(`确认删除「${name}」？软删除，审计留痕，可在表里看到 deleted_at。`)) return;
      try { await api.remove(cls.id, b.dataset.dbd); toast('已删除'); viewDb(); }
      catch (e) { toast(e.message, true); }
    };
  });
}

// ---------------- 审计 ----------------
async function viewAudit() {
  const r = await api.entities('AuditEvent', 'limit=120&order=created_at%20DESC');
  $view().innerHTML = `
    <div class="panel"><div class="panel-h"><h2>审计事件</h2><span class="small muted">最近 ${r.rows.length} 条</span></div>
      <div class="panel-b tight">${table([
    { title: '时间', render: (x) => `<span class="mono tiny">${esc(dt(x.created_at))}</span>` },
    { title: '动作', render: (x) => badge(x.action, x.action.includes('delete') ? 'bad' : x.action.includes('evaluate') ? 'info' : 'gray') },
    { title: '对象', render: (x) => `<span class="mono tiny">${esc(x.target_class || '')} ${esc(x.target_id || '')}</span>` },
    { title: '操作者', render: (x) => `<span class="small">${esc(x.actor || '')}</span>` },
    { title: '详情', render: (x) => `<span class="tiny mono">${esc(JSON.stringify(x.detail || {}).slice(0, 150))}</span>` },
  ], r.rows, { empty: '暂无审计记录' })}</div></div>`;
}

boot();
