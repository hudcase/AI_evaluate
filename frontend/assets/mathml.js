// mathml.js — 轻量 LaTeX 子集 → MathML
//
// 为什么自己写：本项目**不引任何前端依赖**（没有 npm / CDN / KaTeX）。
// 指标公式里真正用到的只有分式、上下标、求和、分段、希腊字母与若干关系符，
// 一个 250 行的递归下降解析器足够，产出浏览器原生 MathML（Chromium 109+ / Firefox 全支持）。
//
// 与 MathType 的关系：MathML 与 TeX 都是 MathType 的导入格式——页面上「复制 LaTeX」
// 拿到的就是同一公式的 TeX 源，可在 MathType / Word 公式编辑器里直接粘贴并编辑。

const GREEK = {
  alpha: 'α', beta: 'β', gamma: 'γ', delta: 'δ', epsilon: 'ε', varepsilon: 'ε',
  zeta: 'ζ', eta: 'η', theta: 'θ', vartheta: 'ϑ', iota: 'ι', kappa: 'κ',
  lambda: 'λ', mu: 'μ', nu: 'ν', xi: 'ξ', pi: 'π', rho: 'ρ', sigma: 'σ',
  tau: 'τ', upsilon: 'υ', phi: 'φ', varphi: 'φ', chi: 'χ', psi: 'ψ', omega: 'ω',
  Gamma: 'Γ', Delta: 'Δ', Theta: 'Θ', Lambda: 'Λ', Xi: 'Ξ', Pi: 'Π',
  Sigma: 'Σ', Phi: 'Φ', Psi: 'Ψ', Omega: 'Ω',
};

const OPS = {
  le: '≤', leq: '≤', ge: '≥', geq: '≥', ne: '≠', neq: '≠',
  in: '∈', notin: '∉', ni: '∋',
  times: '×', cdot: '·', div: '÷', pm: '±', mp: '∓', ast: '∗',
  to: '→', rightarrow: '→', leftarrow: '←', Rightarrow: '⇒', Leftarrow: '⇐',
  leftrightarrow: '↔', Leftrightarrow: '⇔',
  approx: '≈', equiv: '≡', propto: '∝', sim: '∼', simeq: '≃',
  infty: '∞', partial: '∂', nabla: '∇', emptyset: '∅',
  wedge: '∧', land: '∧', vee: '∨', lor: '∨', neg: '¬',
  cap: '∩', cup: '∪', subset: '⊂', subseteq: '⊆', supset: '⊃',
  forall: '∀', exists: '∃', therefore: '∴',
  ldots: '…', cdots: '⋯', dots: '…', percent: '%', '|': '‖',
};

const BIGOPS = { sum: '∑', prod: '∏', int: '∫', oint: '∮', lim: 'lim' };
const FUNCS = ['min', 'max', 'sin', 'cos', 'tan', 'cot', 'log', 'ln', 'lg', 'exp',
  'argmin', 'argmax', 'arg', 'median', 'mean', 'sim'];
const SPACES = { ',': '0.167em', ';': '0.278em', ':': '0.222em', '!': '-0.167em',
  quad: '1em', qquad: '2em', enspace: '0.5em', thinspace: '0.167em' };
// 这些命令后面跟的是「原样文字」而不是数学
const TEXTCMDS = ['text', 'textrm', 'textnormal', 'mathrm', 'mathbf', 'mathit',
  'operatorname', 'mbox'];
const FENCES = { '(': '(', ')': ')', '[': '[', ']': ']', '|': '|', '.': '' };

const XML_ESC = (s) => String(s)
  .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');

// ---------------------------------------------------------------- 解析
class Parser {
  constructor(src) {
    this.s = String(src || '');
    this.i = 0;
  }

  eof() { return this.i >= this.s.length; }
  peek() { return this.s[this.i]; }

  skipSpace() {
    while (!this.eof() && /\s/.test(this.s[this.i])) this.i += 1;
  }

  // 读一个 {...} 组（返回组内原文）；也接受单个记号
  readGroup() {
    this.skipSpace();
    if (this.peek() === '{') {
      const start = ++this.i;
      let depth = 1;
      while (!this.eof() && depth > 0) {
        const c = this.s[this.i];
        if (c === '{') depth += 1;
        else if (c === '}') depth -= 1;
        this.i += 1;
      }
      return this.s.slice(start, this.i - 1);
    }
    if (this.peek() === '\\') return this.readCommandRaw();
    if (this.eof()) return '';
    return this.s[this.i++];
  }

  readCommandRaw() {
    const start = this.i;
    this.i += 1; // 跳过反斜杠
    if (this.eof()) return '';
    if (/[a-zA-Z]/.test(this.peek())) {
      while (!this.eof() && /[a-zA-Z]/.test(this.peek())) this.i += 1;
    } else {
      this.i += 1;
    }
    return this.s.slice(start, this.i);
  }

  readBalanced(open, close) {
    // 读 ( ... ) 这类配平的括号内容
    let depth = 0;
    const start = this.i;
    while (!this.eof()) {
      const c = this.s[this.i];
      if (c === open) depth += 1;
      else if (c === close) {
        depth -= 1;
        if (depth === 0) {
          const out = this.s.slice(start + 1, this.i);
          this.i += 1;
          return out;
        }
      }
      this.i += 1;
    }
    return this.s.slice(start + 1);
  }

  parseSeq(stopAt = '') {
    const out = [];
    while (!this.eof()) {
      this.skipSpace();
      if (this.eof()) break;
      if (stopAt && this.s.startsWith(stopAt, this.i)) break;
      if (this.peek() === '}') break;
      if (this.peek() === '&' || this.s.startsWith('\\\\', this.i)) break;
      const atom = this.parseAtom();
      if (!atom) continue;
      const withScript = this.applyScripts(atom);
      out.push(withScript);
    }
    return out;
  }

  applyScripts(base) {
    let sub = null;
    let sup = null;
    for (let guard = 0; guard < 3; guard += 1) {
      this.skipSpace();
      const c = this.peek();
      if (c !== '_' && c !== '^') break;
      this.i += 1;
      const arg = this.parseScriptArg();
      if (c === '_') sub = arg;
      else sup = arg;
    }
    if (sub && sup) return { t: 'msubsup', base, sub, sup };
    if (sub) return { t: 'msub', base, sub };
    if (sup) return { t: 'msup', base, sup };
    return base;
  }

  parseScriptArg() {
    this.skipSpace();
    if (this.peek() === '{') return this.parseSeqGroup();
    const atom = this.parseAtom();
    return atom ? [atom] : [];
  }

  parseSeqGroup() {
    this.readGroupOpen();
    const body = this.parseSeq();
    this.readGroupClose();
    return body;
  }

  readGroupOpen() { this.skipSpace(); if (this.peek() === '{') this.i += 1; }
  readGroupClose() { this.skipSpace(); if (this.peek() === '}') this.i += 1; }

  parseAtom() {
    this.skipSpace();
    if (this.eof()) return null;
    const c = this.peek();
    if (c === '{') {
      const body = this.parseSeqGroup();
      return body.length === 1 ? body[0] : { t: 'mrow', body };
    }
    if (c === '\\') return this.parseCommand();
    if (/[0-9]/.test(c) || (c === '.' && /[0-9]/.test(this.s[this.i + 1] || ''))) {
      let v = '';
      while (!this.eof() && /[0-9.]/.test(this.peek())) v += this.s[this.i++];
      return { t: 'mn', v };
    }
    if (/[a-zA-Z]/.test(c)) {
      this.i += 1;
      return { t: 'mi', v: c };
    }
    if (c === '}' || c === '&') return null;
    this.i += 1;
    if ('+-=<>()[]|/,!;:'.includes(c)) return { t: 'mo', v: c };
    if (c === '*') return { t: 'mo', v: '∗' };
    if (c === "'" || c === '′') return { t: 'mo', v: '′' };
    return { t: 'mo', v: c };
  }

  parseCommand() {
    const raw = this.readCommandRaw();       // 含反斜杠
    const name = raw.slice(1);
    if (name === 'frac' || name === 'dfrac' || name === 'tfrac') {
      const num = this.parseSeqGroup();
      const den = this.parseSeqGroup();
      return { t: 'mfrac', num, den };
    }
    if (name === 'sqrt') {
      this.skipSpace();
      let index = null;
      if (this.peek() === '[') index = new Parser(this.readBalanced('[', ']')).parseSeq();
      const body = this.parseSeqGroup();
      return { t: 'msqrt', body, index };
    }
    if (name === 'begin') {
      const env = this.readGroup().trim();
      if (env === 'cases' || env === 'array') return this.parseEnv(env);
      return { t: 'mtext', v: '' };
    }
    if (name === 'left' || name === 'right' || name === 'big' || name === 'Big'
      || name === 'bigl' || name === 'bigr') {
      this.skipSpace();
      const d = this.peek();
      if (d === '\\') {
        const dn = this.readCommandRaw().slice(1);
        return { t: 'mo', v: FENCES[dn] !== undefined ? FENCES[dn] : (OPS[dn] || dn), fence: true, stretch: true };
      }
      this.i += 1;
      return { t: 'mo', v: FENCES[d] !== undefined ? FENCES[d] : d, fence: true, stretch: true };
    }
    if (TEXTCMDS.includes(name)) {
      const txt = this.readGroup();
      return { t: 'mtext', v: decodeText(txt), cmd: name };
    }
    if (BIGOPS[name]) {
      return { t: 'mo', v: BIGOPS[name], big: true };
    }
    if (FUNCS.includes(name)) {
      return { t: 'mi', v: name, func: true };
    }
    if (SPACES[name] !== undefined) {
      return { t: 'mspace', w: SPACES[name] };
    }
    if (name === ' ') return { t: 'mspace', w: '0.25em' };
    if (name === '\\') return { t: 'mspace', w: '0.5em' };
    if (GREEK[name]) return { t: 'mi', v: GREEK[name] };
    if (OPS[name] !== undefined) {
      return { t: 'mo', v: OPS[name], big: name === 'sum' || name === 'prod' || name === 'int' };
    }
    if (name === '\\') return { t: 'mspace', w: '0.5em' };
    if (name === '{' || name === '}' || name === 'lbrace' || name === 'rbrace') {
      return { t: 'mo', v: name.startsWith('l') || name === '{' ? '{' : '}', fence: true };
    }
    if (name === '_' || name === '%' || name === '&' || name === '#') return { t: 'mo', v: name };
    // 未知命令：原样显示，宁可露馅也不要静默吞掉
    return { t: 'mtext', v: raw };
  }

  parseEnv(env) {
    // \begin{cases} a & b \\ c & d \end{cases}
    const endTag = `\\end{${env}}`;
    const start = this.i;
    let end = this.s.indexOf(endTag, start);
    if (end < 0) end = this.s.length;
    const raw = this.s.slice(start, end);
    this.i = Math.min(this.s.length, end + endTag.length);
    const rows = [];
    raw.split('\\\\').forEach((line) => {
      if (!line.trim()) return;
      const cells = line.split('&');
      rows.push({
        cells: cells.map((c2) => new Parser(c2).parseSeq()),
        align: null,
      });
    });
    return { t: 'mtable', rows, brace: env === 'cases' };
  }
}

function decodeText(t) {
  return String(t || '')
    .replace(/\\([{}%$&_#])/g, '$1')
    .replace(/\\,|\\;/g, ' ')
    .replace(/\\textbackslash/g, '\\')
    .replace(/\s+/g, ' ')
    .trim();
}

// ---------------------------------------------------------------- 渲染
function render(nodes) {
  return nodes.map(renderNode).join('');
}

function renderNode(n) {
  if (!n) return '';
  switch (n.t) {
    case 'mi':
      if (n.func) return `<mi mathvariant="normal">${XML_ESC(n.v)}</mi>`;
      return `<mi>${XML_ESC(n.v)}</mi>`;
    case 'mn':
      return `<mn>${XML_ESC(n.v)}</mn>`;
    case 'mo': {
      const attrs = [];
      if (n.big) attrs.push('largeop="true"', 'movablelimits="true"');
      if (n.fence) attrs.push('fence="true"', n.stretch ? 'stretchy="true"' : 'stretchy="false"');
      const a = attrs.length ? ' ' + attrs.join(' ') : '';
      return `<mo${a}>${XML_ESC(n.v)}</mo>`;
    }
    case 'mtext':
      return `<mtext>${XML_ESC(n.v)}</mtext>`;
    case 'mspace':
      return `<mspace width="${n.w}"></mspace>`;
    case 'mfrac':
      return `<mfrac>${wrap(render(n.num))}${wrap(render(n.den))}</mfrac>`;
    case 'msqrt':
      return n.index && n.index.length
        ? `<mroot>${wrap(render(n.body))}${wrap(render(n.index))}</mroot>`
        : `<msqrt>${render(n.body)}</msqrt>`;
    case 'mrow':
      return `<mrow>${render(n.body)}</mrow>`;
    case 'msub':
      return `<msub>${wrap(renderNode(n.base))}${wrap(render(n.sub))}</msub>`;
    case 'msup':
      return `<msup>${wrap(renderNode(n.base))}${wrap(render(n.sup))}</msup>`;
    case 'msubsup':
      return `<msubsup>${wrap(renderNode(n.base))}${wrap(render(n.sub))}${wrap(render(n.sup))}</msubsup>`;
    case 'mtable': {
      const rows = n.rows.map((r) => `<mtr>${r.cells.map((c2) => `<mtd>${wrap(render(c2))}</mtd>`).join('')}</mtr>`).join('');
      const tbl = `<mtable>${rows}</mtable>`;
      return n.brace ? `<mrow><mo fence="true" stretchy="true">{</mo>${tbl}</mrow>` : tbl;
    }
    default:
      return '';
  }
}

// 单元素不要包 mrow，多元素才包（省 DOM，也让 msub 之类更好排版）
function wrap(html) {
  if (!html) return '<mrow></mrow>';
  return /^<(mi|mn|mo|mtext|mfrac|msqrt|mroot|mrow|msub|msup|msubsup|mspace|mtable)\b[^>]*>/.test(html)
    && balancedSingle(html) ? html : `<mrow>${html}</mrow>`;
}

function balancedSingle(html) {
  // 粗略判断：只有一个顶层元素（数一下 <tag ...> 与 </tag> 的配平）
  let depth = 0;
  const re = /<(\/?)([a-zA-Z]+)([^>]*?)(\/?)>/g;
  let m;
  let tops = 0;
  while ((m = re.exec(html)) !== null) {
    const closing = m[1] === '/';
    const selfClose = m[4] === '/';
    if (!closing && !selfClose) {
      if (depth === 0) tops += 1;
      depth += 1;
    } else if (closing) {
      depth -= 1;
    }
    if (tops > 1) return false;
  }
  return tops === 1;
}

/** LaTeX 子集 → MathML 字符串（含 <math> 根）。失败时返回 null，调用方回落原文。 */
export function texToMathML(tex, opts = {}) {
  try {
    const nodes = new Parser(tex).parseSeq();
    const body = render(nodes);
    if (!body) return null;
    const display = opts.display ? ' display="block"' : '';
    return `<math xmlns="http://www.w3.org/1998/Math/MathML"${display}>${wrap(body)}</math>`;
  } catch (e) {
    return null;
  }
}

/** 页面上渲染公式；不支持 MathML 的浏览器回落为等宽原文。 */
export function formula(tex, opts = {}) {
  const plain = opts.plain || tex;
  const html = texToMathML(tex, opts);
  if (!html || typeof document === 'undefined' || !('MathMLElement' in window)) {
    return `<code class="formula-raw">${XML_ESC(plain)}</code>`;
  }
  return `<div class="formula${opts.display ? ' block' : ''}">${html}</div>`;
}

export const hasMathML = () => typeof window !== 'undefined' && 'MathMLElement' in window;
