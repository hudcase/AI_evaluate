#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""indicators.auto_b — B2/B4/B5 的规则基线自动判定（B3 只做代理）

依据《A、B1–B6 与 C1 音频评价指标计算方法（修订版）》：
- §五  B2：句式 + 课件词预测焦点 → 句内 F0/声强求突出峰 → 按「是否与焦点重合 + 强度」给 b_i
- §七  B4：按 5–45 s 切语义单元 → 数长停顿/填充/重复/重启 → 按事件数与收束给 f_i
- §八  B5：术语解释 / 明确关联 / 例证示范 三类适用行为 → 给 e_ih 与 m_i
- §六  B3：正式分必须由 ≥3 名目标听者听写给出，**不可自动**；这里只做带 proxy 标记的
        ASR 代理（参考稿 vs 假设稿的字符级 S/D/I），没有第二份转写就留空。

三条共同底线：结果写成 GradeUnit（source=auto）供 x 汇总；没有依据就返回空并写原因，
绝不补零；阈值全部来自 params.audio.auto_b 且 calibrated=false，属于「规则基线」。
"""
import os
import re
import wave

import repo
from indicators import calculators

CJK = re.compile(r'[\u4e00-\u9fff]')


# ---------------- 参数与基础取数 ----------------
def _p():
    from ontology import loader
    return (loader.get().params.get('audio') or {}).get('auto_b') or {}


def _is_short(sid):
    """短课还是常规档：按计划跨度（没有就用转写跨度）判，阈值见 short_span_s。"""
    cfg = _p()
    span = 0.0
    s = repo.get('Session', sid)
    if s:
        span = float(s.get('planned_span_s') or 0)
    if span <= 0:
        utts = calculators.transcript_utterances(sid)
        span = max([float(u.get('end_s') or 0) for u in utts] or [0])
    return span < float(cfg.get('short_span_s') or 1800)


def _teacher_utts(sid):
    return [u for u in calculators.transcript_utterances(sid)
            if u.get('speaker_role') == 'teacher']


def _wav_path(sid):
    ana = calculators.audio_analysis(sid)
    if not ana:
        return None, '缺少 VAD 产物：先对音频跑预处理'
    code = ana.get('asset_code') or ''
    import config
    path = os.path.join(config.DERIVED_DIR, code, 'audio16k.wav')
    if not os.path.isfile(path):
        return None, '缺少 16 kHz 副本：先跑预处理的 audio 步骤'
    return path, None


def _read_span(path, s, e):
    """只读需要的片段：整段 16 kHz 会占几百 MB，没必要。"""
    with wave.open(path, 'rb') as w:
        sr, ch, sw = w.getframerate(), w.getnchannels(), w.getsampwidth()
        if sw != 2:
            raise RuntimeError('仅支持 16 bit PCM，当前 %d bit' % (8 * sw))
        n_total = w.getnframes()
        i0 = max(0, min(n_total, int(float(s) * sr)))
        n = max(0, min(n_total - i0, int((float(e) - float(s)) * sr)))
        w.setpos(i0)
        raw = w.readframes(n)
    import numpy as np
    x = np.frombuffer(raw, dtype='<i2').astype(np.float32) / 32768.0
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    return sr, x


def _ends_sentence(text):
    return bool(re.search(r'[。！？!?…；;]$', (text or '').strip()))


def _terms(sid):
    """课件术语候选：B2 的焦点预测要用它（没有课件就只靠句式）。"""
    try:
        from indicators import auto_grade
        cw = auto_grade.courseware(sid) or ''
    except Exception:
        return ()
    text = cw.get('text') if isinstance(cw, dict) else str(cw or '')
    toks = re.findall(r'[\u4e00-\u9fff]{2,6}', text or '')
    if not toks:
        return ()
    from collections import Counter
    cnt = Counter(toks)
    keep = [t for t, n in cnt.most_common(60) if n >= 2 or len(t) >= 3]
    return tuple(keep[:40])


def _pick_layers(items, k, layers=3):
    """三层等距抽样：开头/中间/结尾各取 k/layers 个，避免全挤在一处。"""
    if not items:
        return []
    per = max(1, int(round(k / float(max(1, layers)))))
    n = len(items)
    out, used = [], set()
    for layer in range(layers):
        lo = int(n * layer / float(layers))
        hi = int(n * (layer + 1) / float(layers)) if layer < layers - 1 else n
        chunk = list(range(lo, max(lo + 1, hi)))
        if len(chunk) <= per:
            picks = chunk
        else:
            step = len(chunk) / float(per)
            picks = [chunk[min(len(chunk) - 1, int(i * step))] for i in range(per)]
        for i in picks:
            if i not in used:
                used.add(i)
                out.append(items[i])
    return out


# ---------------- B2 语调与重音 ----------------
_FOCUS_PATTERNS = (
    (r'不是.{0,12}?而是', 1.0),
    (r'所谓.{0,12}?(?:是指|就是|是)', 1.0),
    (r'(?:重点|关键|核心)(?:是|在于)', 1.0),
    (r'区别(?:是|在于)', 0.9),
    (r'(?:例如|比如|举个例子|举例来说)', 0.8),
    (r'(?:注意|务必|一定要)', 0.7),
)
# 「首先/其次/最后」是结构提示词，不是焦点标记——拿它当焦点会把整句的重点判反，
# 所以不进这张表（踩过：焦点被定在 11%，几乎全部判成「重心偏移」）。


def _focus_ratio(text, terms):
    """返回焦点在句内的相对位置（0–1）；**判不出焦点就返回 None**（该句不作焦点样本）。

    修订版规范里焦点由「句式 + 课件术语 + 句末位置」预测。以前没有线索就当成句末，
    结果只要重音不在句尾一律判 0——那是拿一个假焦点去否定真实的语调。宁可少判几句，
    也不要制造系统性的错判。
    """
    t = text or ''
    n = max(1, len(t))
    best = None
    for term in terms or ():
        i = t.find(term)
        if i >= 0:
            pos = (i + len(term) / 2.0) / n
            if best is None or pos > best[1]:
                best = (1.1, pos)
    for pat, w in _FOCUS_PATTERNS:
        m = re.search(pat, t)
        if m:
            # 焦点在提示词**之后**的内容上，不是提示词本身：取「提示词末 → 句末」的中点。
            # 直接把位置定在提示词处，会把「例如…」后面真正的例子全部判成重心偏移。
            pos = min(0.95, (m.end() + n) / 2.0 / n)
            if best is None or w > best[0]:
                best = (w, pos)
    return best[1] if best else None


def _b2_features(path, u, p, ref_hz):
    """单句特征：突出强度、峰位置、焦点位置。F0 不足返回 None（该句不判）。"""
    import numpy as np
    s, e = float(u['start_s']), float(u['end_s'])
    dur = e - s
    if dur < 1.5:
        return None
    sr, x = _read_span(path, s, e)
    if x.size < sr * 0.5:
        return None
    frame_ms, hop_ms = float(p.get('frame_ms') or 40), float(p.get('hop_ms') or 10)
    from perception import audio as audio_perc
    fr = audio_perc._frames(x, sr, frame_ms, hop_ms)
    if fr.shape[0] < 5:
        return None
    rms = np.sqrt((fr ** 2).mean(axis=1))
    db = 20 * np.log10(np.maximum(rms, 1e-8))
    # 自相关基频（与 perception.audio.f0 同一套算法，逐帧保留）
    fl = fr.shape[1]
    z = fr - fr.mean(axis=1, keepdims=True)
    nfft = 2 * fl
    spec = np.fft.rfft(z, nfft, axis=1)
    ac = np.fft.irfft(spec * np.conjugate(spec), nfft, axis=1)[:, :fl]
    ac = ac / (ac[:, :1] + 1e-9)
    lo = max(1, int(sr / float(p.get('f0_max_hz') or 500)))
    hi = min(fl - 1, int(sr / float(p.get('f0_min_hz') or 75)))
    if hi <= lo:
        return None
    sub = ac[:, lo:hi]
    k = np.argmax(sub, axis=1) + lo
    peak = sub[np.arange(sub.shape[0]), np.argmax(sub, axis=1)]
    hz = sr / k.astype(np.float32)
    hz[peak < 0.35] = np.nan
    voiced = ~np.isnan(hz)
    if voiced.sum() < max(10, 0.25 * len(hz)):
        return None
    # 句内标准化 → 突出强度 P = 0.6 z_F0 + 0.4 z_dB
    semi = 12 * np.log2(np.maximum(hz[voiced], 1e-6) / float(ref_hz or 200))
    zf = (semi - semi.mean()) / (semi.std() + 1e-6)
    zd = (db - db.mean()) / (db.std() + 1e-6)
    pf = np.zeros(len(hz), dtype=np.float32)
    pf[voiced] = zf
    score = 0.6 * pf + 0.4 * zd
    # 句首 0.3 s 是起音（常伴随"呃/那"的爆发），句尾 0.1 s 是收音：都不是语义焦点上的重音。
    # 只在句子足够长时才挖掉这两段，短句全挖会把整句挖空（踩过：强度算成 -4e8）。
    hop = float(hop_ms or 10) / 1000.0
    head = int(0.3 / hop)
    tail = int(0.1 / hop)
    if len(score) - head - tail >= 5:
        score[:head] = -np.inf
        score[len(score) - tail:] = -np.inf
    idx = int(np.argmax(score))
    strength = min(1.0, float(score[idx]) / float(p.get('peak_scale') or 2.5))
    return {'strength': strength, 'peak_ratio': (idx * hop_ms / 1000.0) / dur,
            'dur': dur, 'voiced_ratio': float(voiced.mean())}


def _grade_b2(feat, u, p, focus):
    tol_s = max(float(p.get('overlap_min_s') or 1.5),
                float(p.get('overlap_ratio') or 0.15) * feat['dur'])
    overlap = abs(feat['peak_ratio'] - focus) * feat['dur'] <= tol_s
    full = float(p.get('auto_full_strength') or 0.55)
    mini = float(p.get('auto_min_strength') or 0.2)
    if feat['strength'] < mini:
        return 0.0, '无可听突出（强度 %.2f < %.2f）' % (feat['strength'], mini)
    if overlap:
        if feat['strength'] >= full:
            return 1.0, '突出与焦点重合且强度 %.2f ≥ %.2f' % (feat['strength'], full)
        return 0.5, '与焦点重合但强度仅 %.2f' % feat['strength']
    return 0.0, '有突出（%.2f）但偏离焦点（峰在 %.0f%%，焦点在 %.0f%%）' % (
        feat['strength'], feat['peak_ratio'] * 100, focus * 100)


def b2_rows(sid):
    p = _p().get('b2') or {}
    utts = _teacher_utts(sid)
    if not utts:
        return [], '没有教师话语转写：B2 判不了'
    path, err = _wav_path(sid)
    if not path:
        return [], err
    ana = calculators.audio_analysis(sid) or {}
    ref_hz = ((ana.get('f0') or {}).get('ref_hz')) or 200.0
    terms = _terms(sid)
    cand = []
    for u in utts:
        if float(u['end_s']) - float(u['start_s']) < 3.0:
            continue
        focus = _focus_ratio(u.get('text') or '', terms)
        if focus is None:
            continue                      # 判不出焦点就不作样本，不拿假焦点去否定真实语调
        cand.append((u, focus))
    if len(cand) < 3:
        return [], '带焦点线索的教师语句不足 3 条（句式/课件术语都未命中），B2 样本不够'
    k = int(p.get('samples_normal') or 18) if not _is_short(sid) else int(p.get('samples_short') or 9)
    rows, skipped = [], 0
    for i, (u, focus) in enumerate(_pick_layers(cand, k, int(_p().get('layers') or 3)), 1):
        try:
            feat = _b2_features(path, u, p, ref_hz)
        except Exception:
            feat = None
        if feat is None:
            skipped += 1
            continue
        b, why = _grade_b2(feat, u, p, focus)
        rows.append({'unit_code': 'F-%02d' % i,
                     'start_s': round(float(u['start_s']), 1),
                     'end_s': round(float(u['end_s']), 1),
                     'grade': b,
                     'note': '系统判定（规则基线）：%s｜%s' % (why, (u.get('text') or '')[:36])})
    if not rows:
        return [], 'F0 轨迹不足（有效浊音太少），B2 判不出；可换更长的教师语句'
    tail = '；%d 句 F0 不足未计' % skipped if skipped else ''
    return rows, '自动判定 %d 个焦点%s' % (len(rows), tail)


# ---------------- B4/B5 的语义单元 ----------------
def _units(utts, unit_min, unit_max, gap_s):
    units, cur = [], []
    for u in utts:
        s, e = float(u['start_s']), float(u['end_s'])
        if cur:
            if s - cur[-1][1] > gap_s or (e - cur[0][0]) > unit_max:
                units.append(cur)
                cur = []
        cur.append((s, e, u))
        span = cur[-1][1] - cur[0][0]
        if span >= 15.0 and _ends_sentence(u.get('text') or ''):
            units.append(cur)
            cur = []
    if cur:
        units.append(cur)
    out = []
    for g in units:
        s, e = g[0][0], g[-1][1]
        if e - s >= unit_min:
            out.append({'start_s': s, 'end_s': e, 'utts': g,
                        'text': ''.join((x[2].get('text') or '') for x in g)})
    return out


_FILLER = re.compile(r'嗯+|呃+|唔+|这个这个|那个那个|就是说|然后就是|怎么说呢')
_REPEAT = re.compile(r'(.{2,4}?)\1+')


def _b4_events(unit, pause_s):
    ev = []
    prev = None
    for s, e, u in unit['utts']:
        if prev is not None and s - prev >= pause_s:
            ev.append('长停顿%.1fs' % (s - prev))
        prev = e
        t = u.get('text') or ''
        for m in _FILLER.finditer(t):
            ev.append('填充「%s」' % m.group(0))
        for m in _REPEAT.finditer(t):
            ev.append('重复「%s」' % m.group(0))
        if prev is not None and not _ends_sentence(t) and re.match(r'^(那|就是|我是说|这个)', t):
            ev.append('重启')
    # 去重：同一类事件在单元里计一次，避免长单元被"嗯"刷满
    uniq = []
    for x in ev:
        if x not in uniq:
            uniq.append(x)
    return uniq


def _grade_b4(ev, unit, p):
    n = len(ev)
    converged = _ends_sentence(unit['utts'][-1][2].get('text') or '')
    light = int(p.get('event_light') or 2)
    heavy = int(p.get('event_heavy') or 3)
    if n == 0:
        return 1.0, '无妨碍事件'
    if n < heavy and converged:
        return 0.5, '%d 个妨碍事件但单元收束（%s）' % (n, '；'.join(ev[:3]))
    return 0.0, '%d 个妨碍事件%s（%s）' % (
        n, '' if converged else '且收束失败', '；'.join(ev[:3]))


def b4_rows(sid):
    p = _p().get('b4') or {}
    utts = _teacher_utts(sid)
    if not utts:
        return [], '没有教师话语转写：B4 判不了'
    short = _is_short(sid)
    min_speech = float(p.get('min_speech_normal_s' if not short else 'min_speech_short_s') or 120)
    speech = sum(max(0.0, float(u['end_s']) - float(u['start_s'])) for u in utts)
    if speech < min_speech:
        return [], '教师净发音 %.0f s < 门槛 %.0f s，B4 不出分' % (speech, min_speech)
    units = _units(utts, float(p.get('unit_min_s') or 5),
                   float(p.get('unit_max_s') or 45), float(p.get('unit_gap_s') or 2.5))
    min_units = int(p.get('min_units_normal' if not short else 'min_units_short') or 12)
    if len(units) < min_units:
        return [], '语义单元仅 %d 个 < 门槛 %d，B4 不出分' % (len(units), min_units)
    k = int(p.get('samples_normal') or 18) if not short else int(p.get('samples_short') or 9)
    rows = []
    total_chars = sum(len(CJK.findall(u.get('text') or '')) for u in utts)
    for i, unit in enumerate(_pick_layers(units, k, int(_p().get('layers') or 3)), 1):
        ev = _b4_events(unit, float(p.get('pause_s') or 1.2))
        f, why = _grade_b4(ev, unit, p)
        rows.append({'unit_code': 'U-%02d' % i,
                     'start_s': round(unit['start_s'], 1),
                     'end_s': round(unit['end_s'], 1),
                     'grade': f,
                     'note': '系统判定（规则基线）：%s｜%s' % (why, unit['text'][:36])})
    dens = 100.0 * sum(len(_b4_events(u, float(p.get('pause_s') or 1.2))) for u in units) / max(1, total_chars)
    return rows, '自动判定 %d 个语义单元（共切出 %d 个，D_rep≈%.2f 次/百字）' % (len(rows), len(units), dens)


# ---------------- B5 讲解清晰度 ----------------
_BEHAV = {
    'term': re.compile(r'(?:是指|也就是说|所谓|定义为|意思是|称为|指的是)'),
    'relation': re.compile(r'(?:因为|所以|因此|导致|区别在于|相比|一方面|另一方面|与.{0,8}不同)'),
    'demo': re.compile(r'(?:例如|比如|举个例子|举例来说|示范|看一下|第一步|第二步|步骤如下)'),
}
# 三类行为的「必要条件」：术语要给出对象与含义、关联要有因果两端、例证要能跟着步骤走。
# 只命中提示词就记 1.0 会把每一个 20 秒单元都判满分——这正是规范说的「相似度无法区分
# 真正示范和只提标题」，所以这里必须要求结构证据。
_TERM_DEF = re.compile(r'([\u4e00-\u9fff]{2,10})(?:是指|指的是|定义为|意思是|称为)')
_CAUSE = re.compile(r'因为|由于|既然|原因是')
_EFFECT = re.compile(r'所以|因此|导致|从而|结果是|这就使得')
_DIFF = re.compile(r'区别(?:是|在于)|相比|与.{0,10}(?:不同|不一样)')
_SKIP = re.compile(r'请看图|见课件|翻到第|跳过|这一页|下一页')


def _e_of(kind, text, terms=()):
    """按「对象与含义 / 关系方向 / 步骤可跟随」的完整度给 e_ih。"""
    if not text:
        return 0.0, '无口头证据'
    chars = len(CJK.findall(text))
    if _SKIP.search(text) and chars < 20:
        return 0.0, '只让学员看图/跳过，无口头解释'
    if kind == 'term':
        m = _TERM_DEF.search(text)
        if m and len(CJK.findall(text[m.end():])) >= 6:
            return 1.0, '「%s」有对象且给出含义' % m.group(1)
        if m:
            return 0.5, '提到「%s」但解释只有几个字' % m.group(1)
        hit = [t for t in terms if t in text]
        return (0.5, '点了术语「%s」但没解释' % hit[0]) if hit else (0.5, '仅提及，未展开')
    if kind == 'relation':
        if (_CAUSE.search(text) and _EFFECT.search(text)) or _DIFF.search(text):
            return 1.0, '因果/差异两端都在，方向可复述'
        return 0.5, '有连接词但只有一端，方向不清'
    m = _BEHAV['demo'].search(text)
    if m:
        tail = text[m.end():]
        n = len(CJK.findall(tail))
        if n >= 12 and (re.search(r'\d', tail) or re.search(r'像|比如|就是|上面|刚才', tail)):
            return 1.0, '例证具体、步骤可跟随'
        if n >= 6:
            return 0.5, '举例但缺具体步骤'
        return 0.5, '只点了「%s」没有展开' % m.group(0)
    return 0.5, '有讲解意图但无明确例证'


def b5_rows(sid):
    p = _p().get('b5') or {}
    utts = _teacher_utts(sid)
    if not utts:
        return [], '没有教师话语转写：B5 判不了'
    terms = _terms(sid)
    short = _is_short(sid)
    units = _units(utts, float(p.get('unit_min_s') or 5),
                   float(p.get('unit_max_s') or 45), float(p.get('unit_gap_s') or 2.5))
    # 只有「有适用行为」的单元才是 B5 的样本：既命中行为提示词，或课件术语在单元里被点到
    cand = []
    for unit in units:
        kinds = [kk for kk, pat in _BEHAV.items() if pat.search(unit['text'])]
        if 'term' not in kinds and any(t in unit['text'] for t in terms):
            kinds.append('term')          # 课件要求解释：适用但无口头解释，e 会是 0/0.5
        if kinds:
            cand.append((unit, kinds))
    min_units = int(p.get('min_units_normal' if not short else 'min_units_short') or 6)
    if len(cand) < min_units:
        return [], ('含讲解行为的单元仅 %d 个 < 门槛 %d（共切出 %d 个单元），B5 不出分'
                    % (len(cand), min_units, len(units)))
    k = int(p.get('samples_normal') or 9) if not short else int(p.get('samples_short') or 6)
    rows = []
    for i, (unit, kinds) in enumerate(_pick_layers(cand, k, int(_p().get('layers') or 3)), 1):
        e, notes = [], []
        for kk in kinds:
            val, why = _e_of(kk, unit['text'], terms)
            e.append(val)
            notes.append('%s=%g（%s）' % (kk, val, why))
        rows.append({'unit_code': 'K-%02d' % i,
                     'start_s': round(unit['start_s'], 1),
                     'end_s': round(unit['end_s'], 1),
                     'm_i': len(kinds),
                     'e_json': ','.join('%g' % v for v in e),
                     'note': '系统判定（规则基线）：' + '；'.join(notes)[:120]})
    if not rows:
        return [], '没有单元检出「术语解释/明确关联/例证示范」的结构证据，B5 判不出'
    return rows, '自动判定 %d 个讲解单元（三类行为按检出计 m_i）' % len(rows)


# ---------------- B3 代理（不是正式分） ----------------
def _b3_rows(sid):
    """参考稿 vs 假设稿的字符级对齐。没有第二份转写就留空——正式分本就不能自动。"""
    p = _p().get('b3') or {}
    if not p.get('proxy'):
        return [], 'B3 代理未启用'
    assets = repo.related('Session', sid, 'hasAsset')
    trs = []
    for a in assets:
        for t in repo.related('MediaAsset', a['id'], 'hasTranscript'):
            if t.get('state') in ('已核对', '已冻结'):
                trs.append(t)
    if len(trs) < 2:
        return [], ('B3 正式分必须由 ≥3 名目标听者听写给出，不可自动；'
                    '系统只有 %d 份已核对转写，缺少“假设稿”无法做代理比对' % len(trs))
    import difflib
    ref, hyp = trs[0], trs[1]

    def _utt(tid):
        rows = repo.list_('Utterance', {'transcript_id': tid}, limit=20000, order='start_s')
        return rows

    ref_u, hyp_u = _utt(ref['id']), _utt(hyp['id'])
    if not ref_u or not hyp_u:
        return [], '转写没有分句，B3 代理无从比对'
    short = _is_short(sid)
    segs = int(p.get('segments_normal') or 9) if not short else int(p.get('segments_short') or 6)
    span = max(float(u['end_s']) for u in ref_u)
    rows = []
    for i in range(segs):
        s0 = span * i / segs
        s1 = span * (i + 1) / segs
        a = ''.join(CJK.findall(''.join(u.get('text') or '' for u in ref_u
                                        if s0 <= float(u['start_s']) < s1)))
        b = ''.join(CJK.findall(''.join(u.get('text') or '' for u in hyp_u
                                        if s0 <= float(u['start_s']) < s1)))
        if len(a) < 20:
            continue
        sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
        sub = dele = ins = 0
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag == 'replace':
                sub += max(i2 - i1, j2 - j1)
            elif tag == 'delete':
                dele += i2 - i1
            elif tag == 'insert':
                ins += j2 - j1
        rows.append({'unit_code': 'T-%02d' % (i + 1), 'n_ref': len(a),
                     'n_sub': sub, 'n_del': dele, 'n_ins': ins,
                     'start_s': round(s0, 1), 'end_s': round(s1, 1),
                     'note': 'ASR 代理比对（proxy=true，不得作为正式 B3）'})
    if not rows:
        return [], '参考稿可对齐片段不足，B3 代理不出数'
    return rows, 'ASR 代理比对 %d 段（proxy=true，不是目标听者可懂度）'


# ---------------- 对外入口 ----------------
def compute(sid, code):
    code = str(code or '').strip().upper()
    fn = {'B2': b2_rows, 'B3': _b3_rows, 'B4': b4_rows, 'B5': b5_rows}.get(code)
    if not fn:
        return [], '不支持的指标 %s' % code
    if not _p().get('enabled', True):
        return [], '自动判定已关闭（params.audio.auto_b.enabled=false）'
    return fn(sid)
