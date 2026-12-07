// ui.js — 展示层小工具
export const esc = (s) => String(s === null || s === undefined ? '' : s)
  .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');

export const $ = (sel, root = document) => root.querySelector(sel);
export const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

export function toast(msg, bad = false) {
  const t = $('#toast');
  t.textContent = msg;
  t.className = 'toast show' + (bad ? ' bad' : '');
  clearTimeout(t._h);
  t._h = setTimeout(() => { t.className = 'toast'; }, bad ? 4200 : 2200);
}

export function modal(title, bodyHtml, actions = []) {
  const box = $('#modal');
  $('#modal-title').textContent = title;
  $('#modal-body').innerHTML = bodyHtml;
  const foot = $('#modal-foot');
  foot.innerHTML = '';
  actions.forEach((a) => {
    const b = document.createElement('button');
    b.textContent = a.label;
    if (a.primary) b.className = 'primary';
    if (a.danger) b.className = 'danger';
    b.onclick = () => { if (a.onClick) a.onClick(box); if (a.close !== false) closeModal(); };
    foot.appendChild(b);
  });
  if (!actions.length) {
    const b = document.createElement('button');
    b.textContent = '关闭'; b.onclick = () => closeModal(); foot.appendChild(b);
  }
  box.classList.remove('hidden');
  return box;
}
export function closeModal() { $('#modal').classList.add('hidden'); }
document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeModal(); });

export const num = (v, d = 1) => (v === null || v === undefined || v === '' || Number.isNaN(Number(v)))
  ? '—' : Number(v).toFixed(d).replace(/\.0+$/, d > 0 ? '' : '');
export const pct = (v, d = 1) => (v === null || v === undefined || v === '') ? '—' : (Number(v) * 100).toFixed(d) + '%';
export const dt = (v) => (v ? String(v).slice(0, 19).replace('T', ' ') : '—');

export function badge(text, kind = '') {
  return `<span class="badge ${kind}">${esc(text)}</span>`;
}

// 发送形态文案：整段还是切片取决于后端与限额，不能一律写「N 秒一片」——
// 云端整段一次送的时候，写「300 秒一片」会让人按 18 次请求去核账单。
export function asrMode(s = {}) {
  const chunk = s.chunk_s ?? 300;
  const mode = s.whole || 'auto';
  if (mode === 'never') return `${chunk} 秒一片`;
  if (mode === 'always') return `整段优先 · 失败退 ${chunk} 秒切片`;
  if ((s.provider || '') === 'dashscope') {
    return `整段优先 ≤${Math.round((s.whole_max_s || 43200) / 3600)} h · 失败退 ${chunk} 秒切片`;
  }
  return `${chunk} 秒一片 · 自建服务端默认切片`;
}

const AVA = {
  scored: ['已计分', 'ok'],
  interval: ['仅区间', 'info'],
  not_observed: ['未观测', 'gray'],
  pending_review: ['待复核', 'warn'],
  not_applicable: ['不适用', 'gray'],
  zero_denominator: ['分母为零', 'warn'],
};
export function avaBadge(a) {
  const m = AVA[a] || [a, 'gray'];
  return badge(m[0], m[1]);
}

const IMPL = {
  auto: ['可自动', 'ok'],
  auto_with_transcript: ['需转写', 'info'],
  manual_assisted: ['人工+系统', 'info'],
  manual: ['人工录入', 'warn'],
  partial: ['部分可算', 'warn'],
  interface_only: ['仅接口', 'gray'],
  unavailable: ['不可用', 'bad'],
};
export function implBadge(s) {
  const m = IMPL[s] || [s, 'gray'];
  return badge(m[0], m[1]);
}

export function table(cols, rows, opts = {}) {
  if (!rows || !rows.length) return `<div class="empty">${esc(opts.empty || '暂无数据')}</div>`;
  const head = cols.map((c) => `<th${c.width ? ` style="width:${c.width}"` : ''}>${esc(c.title)}</th>`).join('');
  const body = rows.map((r) => '<tr>' + cols.map((c) => {
    const v = c.render ? c.render(r) : esc(r[c.key]);
    return `<td class="${c.cls || ''}">${v === undefined || v === null ? '—' : v}</td>`;
  }).join('') + '</tr>').join('');
  return `<table class="tbl ${opts.cls || ''}"><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table>`;
}

export function kv(pairs) {
  return '<div class="kv">' + pairs.map(([k, v]) =>
    `<div class="k">${esc(k)}</div><div>${v === undefined || v === null || v === '' ? '—' : v}</div>`).join('') + '</div>';
}

export function scoreBar(v) {
  const n = Math.max(0, Math.min(100, Number(v) || 0));
  const cls = n >= 85 ? 'good' : n >= 70 ? '' : n >= 60 ? 'warn' : 'bad';
  return `<div class="score-bar ${cls}"><i style="width:${n}%"></i></div>`;
}

export function gradeBadge(g) {
  if (!g) return badge('无等级', 'gray');
  const k = { 优秀: 'ok', 良好: 'info', 合格: 'warn', 待改进: 'bad', 不予评级: 'gray', 归一化: 'info', 无等级: 'gray' }[g] || '';
  return badge(g, k);
}

// ---- 本体驱动表单 ----
export function fieldHtml(f, value) {
  const id = 'f_' + f.id;
  const req = f.required && f.managed !== 'system' ? '<i>*</i>' : '';
  const sysTag = f.managed === 'system' ? '<i class="sys-tag">系统</i>' : '';
  const label = `<span>${esc(f.label)}${req}${sysTag}</span>`;
  let input = '';
  const v = value === null || value === undefined ? (f.default !== undefined ? f.default : '') : value;
  if (f.managed === 'system') {
    // 系统托管：不画输入框（画了会让人以为能填），改成与表单同高的只读值块。
    // 新建时不展示本体里的 default——那是一行"看起来已经定了"的假值，
    // 实际值要等服务端按事实推出来；编辑时才显示库里真实的当前值。
    const hint = f.generated ? '保存后自动生成' : '由系统按实际情况设置';
    const shown = value === null || value === undefined || value === '' ? '' : value;
    return `<label class="fld sys"><span>${esc(f.label)}${sysTag}</span>
      <div class="sys-value${shown === '' ? ' is-empty' : ''}" data-sys="${f.id}">${shown === '' ? hint : esc(shown)}</div></label>`;
  }
  switch (f.type) {
    case 'enum':
      input = `<select id="${id}" data-fid="${f.id}" data-type="enum">
        <option value=""></option>
        ${(f.options || []).map((o) => `<option ${String(o) === String(v) ? 'selected' : ''}>${esc(o)}</option>`).join('')}
      </select>`;
      break;
    case 'text':
    case 'json':
      input = `<textarea id="${id}" data-fid="${f.id}" data-type="${f.type}">${esc(f.type === 'json' && v && typeof v === 'object' ? JSON.stringify(v, null, 1) : v)}</textarea>`;
      break;
    case 'bool':
      input = `<select id="${id}" data-fid="${f.id}" data-type="bool">
        <option value=""></option>
        <option value="true" ${v === 1 || v === true || v === '1' ? 'selected' : ''}>是</option>
        <option value="false" ${v === 0 || v === false || v === '0' ? 'selected' : ''}>否</option>
      </select>`;
      break;
    case 'date':
      input = `<input type="date" id="${id}" data-fid="${f.id}" data-type="date" value="${esc(String(v).slice(0, 10))}">`;
      break;
    default:
      input = `<input type="${f.type === 'int' || f.type === 'float' ? 'number' : 'text'}"
        ${f.type === 'float' ? 'step="any"' : ''} id="${id}" data-fid="${f.id}" data-type="${f.type}"
        value="${esc(v)}" placeholder="${esc(f.unit || '')}">`;
  }
  return `<label class="fld">${label}${input}</label>`;
}

export function formHtml(fields, data = {}, cols = 2) {
  const items = fields.map((f) => fieldHtml(f, data[f.id]));
  return `<div class="grid g${cols}">${items.map((x) => `<div>${x}</div>`).join('')}</div>`;
}

export function collect(formEl, fields) {
  const out = {};
  fields.forEach((f) => {
    if (f.managed === 'system') return; // 系统托管字段不回传，服务端也不采纳
    const el = formEl.querySelector(`[data-fid="${f.id}"]`);
    if (!el) return;
    let v = el.value;
    if (v === '') { return; }
    if (f.type === 'bool') v = v === 'true' ? 1 : 0;
    if (f.type === 'json') { try { v = JSON.parse(v); } catch (e) { throw new Error(`${f.label} 不是合法 JSON`); } }
    out[f.id] = v;
  });
  return out;
}

export function iconText(t) { return esc(t); }
