#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""indicators.calculators — 能自动算的部分

原则：只有「从已落库的证据可复现地算出」的子变量才自动填，其余留给人工录入。
自动值一律写 source=system 并带 note，人工可覆盖；覆盖后 source=manual。

当前实现五项：
  audio/A   课程目标匹配（把 a_j / c_jk 汇总成 U、V 并给出上下界；F 待互斥时段补 H）
  audio/B1  语速与停顿（需转写 + 音频 VAD）
  audio/B6  邀答与应答配对（需带说话人角色的转写）
  audio/B4  妨碍事件频率（诊断量，不计分）
  video/C1  话语结构（R/o/W/nf 的自候选）

参数一律从 conf/ontology/params.json 经 loader 读，代码里不再另写一份常量。
（2026-12-07 前 B1 是直接 open(params.json)，其余常量硬编码在 perception/audio.py，
参数集"冻结"实际只校验数据库那一行。）
"""
import bisect
import json
import re
import time

import repo
from ontology import loader

Q_MARK = re.compile(r'[？?]|(吗|呢|什么|为什么|如何|怎么|是否|哪些|多少|几个|能不能|可不可以|有没有)')

RHETORICAL = re.compile(r'(对不对|好不好|是不是|行不行|可以吗|懂了吗|听清了吗|看到了吗)$')

MANAGE = re.compile(r'(安静|注意|看这里|坐好|开始了|时间到|休息|下课|上课)')


def _clean(text):
    return re.sub(r'[\s，。、；：""''（）()《》—…·-]', '', text or '')


def han_count(text):
    """中文按可听实读计字：只数汉字与数字串，不数标点与字母噪声。"""
    return len(re.findall(r'[\u4e00-\u9fff0-9]', text or ''))


# 一次开页里会反复要同一份转写（就绪度逐指标、A 的开场窗、B1 的字数、B6 的话轮配对…），
# 每次 1221 句要 0.8 s，十来个指标就把「切换页面」拖成几秒。这里按场次做几秒的短缓存，
# 写操作或评价前会显式清掉（见 evaluate.evaluate_session），不会把旧转写算进分里。
_UTT_CACHE = {}
_UTT_TTL = 3.0


def clear_utterance_cache(sid=None):
    if sid is None:
        _UTT_CACHE.clear()
    else:
        for k in [k for k in _UTT_CACHE if k[0] == sid]:
            _UTT_CACHE.pop(k, None)


def transcript_utterances(sid, include_candidate=False):
    """取本场次可用转写的话语段落。

    默认只认「已核对 / 已冻结」：候选（含云端 ASR 回填）里的错字会一路算进语速与
    话语比例，等于把识别误差当教学证据。要算候选的话，调用方必须显式开口。
    """
    key = (sid, bool(include_candidate))
    hit = _UTT_CACHE.get(key)
    if hit and (time.time() - hit[0]) < _UTT_TTL:
        return list(hit[1])
    assets = repo.related('Session', sid, 'hasAsset')
    out = []
    for a in assets:
        for t in repo.related('MediaAsset', a['id'], 'hasTranscript'):
            if not include_candidate and t.get('state') not in ('已核对', '已冻结'):
                continue
            out.extend(repo.related('Transcript', t['id'], 'hasUtterance'))
    out.sort(key=lambda u: (float(u.get('start_s') or 0), float(u.get('end_s') or 0)))
    _UTT_CACHE[key] = (time.time(), out)
    return list(out)


def transcript_pending(sid):
    """候选转写清单：用于在界面上提示"还差一次核对"。"""
    out = []
    for a in repo.related('Session', sid, 'hasAsset'):
        for t in repo.related('MediaAsset', a['id'], 'hasTranscript'):
            if t.get('state') == '候选':
                out.append({'transcript_id': t['id'], 'asset_code': a.get('asset_code'),
                            'source': t.get('source'), 'word_count': t.get('word_count')})
    return out


def audio_analysis(sid):
    """取本场次音频类资产的预处理产物（VAD/停顿/F0）。"""
    assets = repo.related('Session', sid, 'hasAsset')
    best = None
    for a in assets:
        if a.get('kind') not in ('audio', 'video'):
            continue
        for j in repo.related('MediaAsset', a['id'], 'hasJob'):
            if j.get('step') in ('vad', 'resample', 'audio_extract') and j.get('state') == '完成' and j.get('output'):
                out = j['output']
                if isinstance(out, str):
                    try:
                        out = json.loads(out)
                    except Exception:
                        continue
                if out.get('speech_segments'):
                    best = dict(out, asset_code=a.get('asset_code'))
    return best


def _overlap(a0, a1, b0, b1):
    return max(0.0, min(a1, b1) - max(a0, b0))


# ---------------- audio B1 ----------------
def calc_audio_b1(sid, ind):
    ana = audio_analysis(sid)
    utts = [u for u in transcript_utterances(sid) if u.get('speaker_role') == 'teacher']
    # 两个前置分开报：VAD 已经跑过时说「缺少 VAD 产物」会把人引到错的方向，
    # 缺的其实是转写（云端 ASR 未接入 / 没导入转写）。
    if not ana:
        return None, '缺少 VAD 产物：先对音频跑预处理（probe + audio + vad）'
    if not utts:
        return None, '缺少教师转写：转写未获得（云端 ASR 未接入，或未导入转写）'
    cov = transcript_coverage(sid)
    if not cov['enough']:
        return None, ('转写只覆盖 %.0f%% 的时长（%.0fs / %.0fs），不足以计算语速；'
                      '请补齐转写或核对时码' % (cov['ratio'] * 100, cov['covered_s'], cov['duration_s']))
    p = loader.get().audio_params()
    pv = loader.get().paramset_version
    wlen, min_sp, tau = float(p['window_s']), float(p['min_speech_s_in_window']), float(p['long_pause_tau_s'])
    dur = float(ana.get('duration_s') or 0)
    if dur <= 0:
        return None, '音频时长未知'
    segs = sorted((float(a), float(b)) for a, b in ana.get('speech_segments') or [])
    # VAD 段同样只扫窗附近那几段：一节课有上千段，反复全量求交也是几百毫秒。
    seg_starts = [x[0] for x in segs]
    seg_span = max([b - a for a, b in segs] or [0])
    n_win = int(dur // wlen) + (1 if dur % wlen > 0 else 0)
    rows = []
    # 每句话的字数与起止先算一次，按开始时间排序；窗内只扫可能与它重叠的那几句。
    # 早先的写法对每个 30 s 窗都遍历全部句子（2 h 50 min 的课 = 342 窗 × 1221 句
    # ≈ 42 万次），光这一项就让页面切一次卡半秒。
    items = []
    for u in utts:
        a0 = float(u.get('start_s') or 0)
        a1 = float(u.get('end_s') or 0)
        items.append((a0, a1, han_count(u.get('text'))))
    items.sort()
    starts = [x[0] for x in items]
    max_span = max([a1 - a0 for a0, a1, _ in items] or [0])
    for i in range(n_win):
        w0, w1 = i * wlen, min(dur, (i + 1) * wlen)
        sp = sum(_overlap(w0, w1, a, b) for a, b in
                 segs[bisect.bisect_left(seg_starts, w0 - seg_span):
                      bisect.bisect_left(seg_starts, w1)])
        if sp < min_sp:
            continue
        # 按重叠时长把句子里的汉字「摊」到窗里：一句话跨两个 30 s 窗时，
        # 早先的写法只要沾边就把整句字数记进两个窗，字数是凭空翻倍的
        # （实测 2h50m 课堂录音被抬到 345 字/分，p90 到 462 字/分，明显不是人话速度）。
        chars = 0.0
        lo = bisect.bisect_left(starts, w0 - max_span)
        hi = bisect.bisect_left(starts, w1)
        for a0, a1, n in items[lo:hi]:
            ov = _overlap(w0, w1, a0, a1)
            if ov <= 0:
                continue
            span = a1 - a0
            chars += n * (1.0 if span <= 0 else min(1.0, ov / span))
        if chars <= 0:
            continue
        rows.append({'window': i, 'start_s': w0, 'end_s': w1, 'speech_s': round(sp, 2),
                     'chars': round(chars, 1), 'r': round(60.0 * chars / sp, 2),
                     "r'": round(60.0 * chars / (w1 - w0), 2)})
    if not rows:
        return None, '无有效窗（净发音不足或无实读字数）'
    rs = sorted(r['r'] for r in rows)
    median = rs[len(rs) // 2] if len(rs) % 2 else (rs[len(rs) // 2 - 1] + rs[len(rs) // 2]) / 2.0

    def pct(arr, q):
        if not arr:
            return None
        k = (len(arr) - 1) * q
        lo, hi = int(k), min(int(k) + 1, len(arr) - 1)
        return round(arr[lo] + (arr[hi] - arr[lo]) * (k - lo), 2)

    pauses = []
    for i in range(1, len(segs)):
        gap = segs[i][0] - segs[i - 1][1]
        if gap >= tau:
            pauses.append(gap)
    detail = {'windows': len(rows), 'median_speed': round(median, 2),
              'p10': pct(rs, 0.10), 'p90': pct(rs, 0.90),
              'long_pauses': len(pauses), 'long_pause_total_s': round(sum(pauses), 2),
              'covered_s': round(sum(r['speech_s'] for r in rows), 2),
              'params': {'window_s': wlen, 'min_speech_s_in_window': min_sp,
                         'long_pause_tau_s': tau, 'paramset_version': pv},
              'samples': rows[:12]}
    return {'values': {'x': round(median, 2)}, 'detail': detail,
            'note': '由 VAD 与转写字数按 %g s 窗计算（净发音≥%g s 才计），中位数 r=%.1f 字/分；字数来自导入转写'
                    % (wlen, min_sp, median)}, None


# ---------------- audio A ----------------
# A 的三个维度里，U（告知）与 V（覆盖）都是「先逐项判级、再按权重汇总」：
#   a_j  = 目标 G_j 在开场窗内的告知等级（0 / 0.5 / 1）
#   c_jk = 检查点 K_k 的覆盖等级（0 / 0.5 / 1）
# 规范把这两级判定交给人（谁讲的、讲够不够，只有回听能定），所以本函数**不猜级**：
# 它做的是机器能做对的那部分——切开场窗、把每个目标/检查点的文本线索与原文定位出来、
# 把人工录入的 a_j / c_jk 按 Σw_j a_j / Σw_j 与 Σw_j v_j / Σw_j 汇总成 U、V，
# 未判项按 G-AU-A1 给上下界（缺项取 0 作下界、取 1 作上界），最后由调用方决定出分还是出区间。
# F = R/E 需要互斥时段（R/O/M/H），本函数不碰，仍由人按 Segment 汇总后录入。

_A_SPLIT = re.compile(
    r'(区分|说明|解释|输出|选择|识别|判断|列举|列出|组织|核验|使用|运用|把|用|并|或|与|和|及|的|对|在|中|'
    r'至少|一项|两项|三类|两类|等|以|由|作为|进行|[，。；：、（）()\[\]\s]+)')
_A_CUE = re.compile(r'(任务|练习|作业|检查|完成|要求|标准|掌握|能够|会在|课后|成果|会做)')


def objectives(sid):
    out = repo.related('Session', sid, 'hasObjective')
    out.sort(key=lambda o: str(o.get('code') or ''))
    return out


def checkpoints(oid):
    out = repo.related('Objective', oid, 'hasCheckpoint')
    out.sort(key=lambda k: str(k.get('code') or ''))
    return out


def a_grade_vars(sid):
    """A 的两级判定输入名。界面按它长出输入框，计算按它取值。

    var 用 `a:<G>` / `c:<G>.<K>`：同一目标在不同场次编号相同，但 InputValue 是按
    场次+域+指标+var 唯一的，所以不会串场。w 只用于显示（告诉录入者这一项在
    加权里占多少），真正参与合成的是 Objective.weight / Checkpoint.weight。
    """
    out = []
    for o in objectives(sid):
        out.append({'var': 'a:%s' % o['code'], 'label': '目标 %s 告知等级 a_j（0/0.5/1）' % o['code'],
                    'unit': '0/0.5/1', 'w': float(o.get('weight') or 1.0), 'kind': 'grade_a'})
        for k in checkpoints(o['id']):
            out.append({'var': 'c:%s.%s' % (o['code'], k['code']),
                        'label': '检查点 %s-%s 覆盖等级 c_jk（0/0.5/1）' % (o['code'], k['code']),
                        'unit': '0/0.5/1', 'w': float(k.get('weight') or 1.0), 'kind': 'grade_c'})
    return out


def _cn(s):
    return re.sub(r'[^\u4e00-\u9fffA-Za-z0-9]', '', s or '')


def _bigrams(s):
    s = _cn(s)
    return {s[i:i + 2] for i in range(len(s) - 1)}


def _segments(text):
    """把目标/判据拆成可检索的短语段：先按动作词与虚词切，再丢掉单字。"""
    parts = [p for p in _A_SPLIT.split(text or '') if p and p not in ('，', '。')]
    out = []
    for p in parts:
        p = _cn(p)
        if len(p) >= 2:
            out.append(p)
    return out


def _match_ratio(seg, bg):
    """段的 2 字组有多少出现在文本里（≥0.6 视为提到过）。只用于定位，不判级。"""
    b = _bigrams(seg)
    if not b:
        return 0.0
    return sum(1 for g in b if g in bg) / float(len(b))


def _hint(text, bg, utts):
    """给一段目标/判据文字找最像的原文片段与时码。"""
    segs = _segments(text)
    best = (0.0, None, [])
    for seg in segs:
        r = _match_ratio(seg, bg['all'])
        if r > best[0]:
            best = (r, seg, [])
    ratio, seg, _ = best
    # 找出承载这段文字的教师话语（取首条命中的整句，便于回听）
    if ratio >= 0.6:
        for u in utts:
            if _match_ratio(seg, _bigrams(u.get('text'))) >= 0.6:
                return {'ratio': round(ratio, 2), 'segment': seg,
                        'first_s': round(float(u.get('start_s') or 0), 1),
                        'snippet': (u.get('text') or '')[:60]}
    return {'ratio': round(ratio, 2), 'segment': seg, 'first_s': None, 'snippet': None}


def _weight_of(row, default=1.0):
    try:
        return float(row.get('weight'))
    except (TypeError, ValueError):
        return default


def _latest_graded(rows):
    """按「支撑对象」取最新一条带等级的证据（同一目标重判以最后一次为准）。"""
    by_obj, by_cp = {}, {}
    for e in rows:
        if e.get('grade') is None:
            continue
        stamp = '%s|%s' % (e.get('updated_at') or '', e.get('created_at') or '')
        oid, kid = e.get('supports_id'), e.get('supports_checkpoint_id')
        if oid and (oid not in by_obj or stamp >= by_obj[oid][0]):
            by_obj[oid] = (stamp, e)
        if kid and (kid not in by_cp or stamp >= by_cp[kid][0]):
            by_cp[kid] = (stamp, e)
    return {k: v[1] for k, v in by_obj.items()}, {k: v[1] for k, v in by_cp.items()}


def has_focus_segments(sid):
    """登记过 R/O/M 时段没有。登记了，F 就必须由时段算，手填值不再采信。"""
    return bool(repo.list_('Segment', {'session_id': sid, 'dimension': 'focus'}, limit=1))


def audio_a_facts(sid):
    """A 的三维取数事实：a_j、c_jk、R/O/M 与开场窗。

    A 不是「三个数加权」：规范要求
      a_j  ← 目标级告知等级，落在 Evidence(supports→Objective).grade
      c_jk ← 检查点级覆盖等级，落在 Evidence(supportsCheckpoint→Checkpoint).grade
      F    ← R/(R+O+M)，R/O/M 来自 Segment(dimension=focus, label=R/O/M)
    外加开场窗 W = min(0.10×T, 300 s)。本函数只算事实，不落库、不折分。
    """
    sess = repo.get('Session', sid) or {}
    objs = repo.related('Session', sid, 'hasObjective')
    objs.sort(key=lambda o: str(o.get('code') or ''))
    ev_rows = repo.list_('Evidence', {'session_id': sid}, limit=2000)
    ev_obj, ev_cp = _latest_graded(ev_rows)

    objectives, checkpoints, missing = [], [], []
    u_num = u_den = 0.0
    v_num = v_den = 0.0
    u_ok = bool(objs)
    v_ok = bool(objs)

    for o in objs:
        w = _weight_of(o)
        e = ev_obj.get(o['id'])
        a = None if e is None else e.get('grade')
        if a is None:
            u_ok = False
            missing.append('目标 %s 的告知等级 a_j' % o.get('code'))
        else:
            a = float(a)
            u_num += w * a
            u_den += w
        cps = repo.related('Objective', o['id'], 'hasCheckpoint')
        cps.sort(key=lambda k: str(k.get('code') or ''))
        vj_num = vj_den = 0.0
        cp_rows = []
        if not cps:
            v_ok = False
            missing.append('目标 %s 没有检查点（v_j 的分母为空）' % o.get('code'))
        for k in cps:
            q = _weight_of(k)
            ec = ev_cp.get(k['id'])
            c = None if ec is None else ec.get('grade')
            if c is None:
                v_ok = False
                missing.append('检查点 %s/%s 的覆盖等级 c_jk' % (o.get('code'), k.get('code')))
            else:
                c = float(c)
                vj_num += q * c
                vj_den += q
            cp_rows.append({'id': k['id'], 'code': k.get('code'), 'criterion': k.get('criterion'),
                            'weight': k.get('weight'), 'grade': c,
                            'evidence_id': (ec or {}).get('id'),
                            'evidence_start': (ec or {}).get('start_s'),
                            'evidence_end': (ec or {}).get('end_s'),
                            'evidence_reviewer': (ec or {}).get('reviewer'),
                            'evidence_note': (ec or {}).get('note')})
            checkpoints.append({'id': k['id'], 'code': k.get('code'),
                                'objective_id': o['id'], 'objective_code': o.get('code'),
                                'criterion': k.get('criterion'), 'weight': k.get('weight'),
                                'grade': c, 'evidence_id': (ec or {}).get('id'),
                                'evidence_start': (ec or {}).get('start_s'),
                                'evidence_end': (ec or {}).get('end_s'),
                                'evidence_reviewer': (ec or {}).get('reviewer'),
                                'evidence_note': (ec or {}).get('note')})
        vj = None
        if cps and vj_den > 0 and all(r['grade'] is not None for r in cp_rows):
            vj = vj_num / vj_den
            v_num += w * vj
            v_den += w
        objectives.append({'id': o['id'], 'code': o.get('code'), 'text': o.get('text'),
                           'weight': o.get('weight'), 'approved': bool(o.get('approved')),
                           'grade': a if a is None else float(a),
                           'evidence_id': (e or {}).get('id'),
                           'evidence_start': (e or {}).get('start_s'),
                           'evidence_end': (e or {}).get('end_s'),
                           'evidence_reviewer': (e or {}).get('reviewer'),
                           'evidence_note': (e or {}).get('note'),
                           'v_j': vj, 'checkpoints': cp_rows})

    seg_rows, sums = [], {'R': 0.0, 'O': 0.0, 'M': 0.0}
    for s in repo.list_('Segment', {'session_id': sid}, limit=500):
        if s.get('dimension') != 'focus':
            continue
        label = str(s.get('label') or '')
        d = max(0.0, float(s.get('end_s') or 0) - float(s.get('start_s') or 0))
        seg_rows.append({'id': s['id'], 'label': label, 'start_s': s.get('start_s'),
                         'end_s': s.get('end_s'), 'note': s.get('note'), 'duration_s': round(d, 2)})
        if label in sums:
            sums[label] += d
    # repo.list_ 没有 ORDER BY，MySQL 回来的顺序不定；按起止排好，
    # 否则界面上「起」列会乱跳（看起来像数据坏了）。
    seg_rows.sort(key=lambda r: (float(r.get('start_s') or 0), float(r.get('end_s') or 0)))
    R, O, M = sums['R'], sums['O'], sums['M']
    E = R + O + M
    f_lo = f_hi = None
    f_source = None
    if E > 0:
        f_lo = R / E
        # M>0 时 F 有界：下界把 M 全算进 E，上界把 M 全部排除
        f_hi = (R / (R + O)) if (M > 0 and (R + O) > 0) else f_lo
        f_source = 'segment'
    # 一条时段都没有时 F 就是空值：它是「互斥时段汇总」的量，没有来源就不能给数。
    # 曾经允许手填兜底，但那等于在同一个只读栏里放一个可以商量的数——已按用户要求取消。

    T = float(sess.get('planned_span_s') or 0)
    _p = loader.get().params.get('audio') or {}
    W = min(float(_p.get('opening_window_ratio', 0.10)) * T,
            float(_p.get('opening_window_cap_s', 300))) if T > 0 else None
    win_utts = []
    if W:
        win_utts = [u for u in transcript_utterances(sid)
                    if u.get('speaker_role') == 'teacher'
                    and float(u.get('start_s') or 0) < W]

    return {
        'session': sess, 't_s': T, 'w_s': W, 'window_utts': win_utts,
        'objectives': objectives, 'checkpoints': checkpoints, 'missing': missing,
        'segments': seg_rows, 'sums': sums,
        'R': R, 'O': O, 'M': M, 'E': E,
        'U': (u_num / u_den) if (u_ok and u_den > 0) else None,
        'V': (v_num / v_den) if (v_ok and v_den > 0) else None,
        'F': f_lo, 'F_lo': f_lo, 'F_hi': f_hi, 'f_source': f_source,
        'auto_evidence': sum(1 for o in objectives if o['evidence_reviewer'] == 'auto') +
                         sum(1 for c in checkpoints if c['evidence_reviewer'] == 'auto'),
    }


def calc_audio_a(sid, ind):
    """A 的自动取数：证据 → a_j/c_jk，聚焦时段 → F。

    只填"从已落库证据可复现地算出"的子变量；算不出的留给人工录入，
    并在 note 里说明缺什么，不用 0 或默认值凑。
    """
    f = audio_a_facts(sid)
    if not f['objectives']:
        return None, ('本场次没有目标：A 需要先冻结目标与检查点，'
                      '再把 a_j/c_jk 落到带时码的证据上')
    values = {}
    if f['U'] is not None:
        values['U'] = round(f['U'], 6)
    if f['V'] is not None:
        values['V'] = round(f['V'], 6)
    if f['F'] is not None and f.get('f_source') == 'segment':
        # 手填兜底值不进「系统算出来的」这一栏：它本来就是人给的，
        # 再标成 system 会让人以为时段已经登记过了。
        values['F'] = round(f['F'], 6)
    if not values:
        return None, ('A 缺 %s；a_j/c_jk 必须来自带时码的目标/检查点证据，F 来自 R/O/M 聚焦时段'
                      % '、'.join(f['missing'][:5]))
    bounds = {}
    if f['F'] is not None and f['F_hi'] is not None and f['F_hi'] - f['F'] > 1e-9:
        bounds['F'] = (round(f['F'], 6), round(f['F_hi'], 6))
    # 只差 F 时按 G-AU-A1 出区间：F=R/(R+O+M) 天然落在 [0,1]，没登记时段
    # 就是「未定值但界已知」，A 因此是 [0.15U+0.6V, +0.25]（100 分制）。
    # 缺 a_j / c_jk 时不给区间：那两项是 A 的实质内容，按 0–1 兜出来的区间
    # 会宽到 [0,100] 量级，等于什么都没说——那种情形按缺测处理。
    interval = None
    parts = ind.get('parts') or []
    lack = [p['var'] for p in parts if values.get(p['var']) is None]
    if lack == ['F']:
        lo = hi = 0.0
        for p in parts:
            w = float(p.get('w') or 0)
            v = values.get(p['var'])
            if v is None:
                hi += w          # 未定项：下界取 0，上界取 1
            else:
                lo += w * float(v)
                hi += w * float(v)
        if hi - lo > 1e-9:
            interval = (round(100.0 * lo, 2), round(100.0 * hi, 2))
    detail = {
        'opening_window_s': None if f['w_s'] is None else round(f['w_s'], 1),
        'opening_window_rule': 'W = min(0.10×T, 300 s)',
        'opening_window_teacher_utts': len(f['window_utts']),
        'objectives': [{'code': o['code'], 'weight': o['weight'], 'a_j': o['grade']}
                       for o in f['objectives']],
        'checkpoints': [{'code': '%s/%s' % (c['objective_code'], c['code']),
                         'weight': c['weight'], 'c_jk': c['grade']} for c in f['checkpoints']],
        'segment_sums': {'R': round(f['R'], 1), 'O': round(f['O'], 1),
                         'M': round(f['M'], 1), 'E': round(f['E'], 1)},
        'auto_evidence': f['auto_evidence'],
        'missing': f['missing'][:8],
        'rule': 'U=Σ(w_j·a_j)/Σw_j；v_j=Σ(q_jk·c_jk)/Σq_jk；V=Σ(w_j·v_j)/Σw_j；F=R/(R+O+M)',
    }
    note = '由目标/检查点证据与聚焦时段计算：' + '、'.join(
        '%s=%.3f' % (k, values[k]) for k in ('U', 'V', 'F') if k in values)
    if f['auto_evidence']:
        note += '；其中 %d 条等级来自自动判级（reviewer=auto）' % f['auto_evidence']
    if bounds.get('F'):
        note += '；M>0，F 有界 [%.3f, %.3f]，按规范只出区间' % bounds['F']
    if interval:
        note += '；未定项按界 0–1 出区间 [%.1f, %.1f]' % interval
    return {'values': values, 'detail': detail, 'bounds': bounds,
            'interval': interval, 'note': note}, None


# ---------------- audio B6 ----------------
def calc_audio_b6(sid, ind):
    utts = transcript_utterances(sid)
    if not utts:
        return None, ('缺少带说话人角色的转写：云端 ASR 未接入，'
                      '或导入的转写没有 [师]/[生] 标记')
    cov = transcript_coverage(sid)
    if not cov['enough']:
        return None, ('转写只覆盖 %.0f%% 的时长（%.0fs / %.0fs），不足以计算师生话语比'
                      % (cov['ratio'] * 100, cov['covered_s'], cov['duration_s']))
    asked, answered, unknown = 0, 0, 0
    turn = []
    for u in utts:
        role = u.get('speaker_role')
        text = u.get('text') or ''
        turn.append((role, text, float(u.get('start_s') or 0), float(u.get('end_s') or 0)))
    i = 0
    pairs = []
    while i < len(turn):
        role, text, s, e = turn[i]
        isq = (role == 'teacher' and Q_MARK.search(text)
               and not (MANAGE.search(text) and len(_clean(text)) <= 10))
        if isq:
            # 自问自答：教师紧接（≤1.5 s）自己作答，属修辞/演示，剔除出邀答
            j = i + 1
            nxt_roles = []
            while j < len(turn) and turn[j][2] - e <= 60 and len(nxt_roles) < 3:
                nxt_roles.append((turn[j][0], turn[j][2], turn[j][1]))
                j += 1
            first = nxt_roles[0] if nxt_roles else None
            if first and first[0] == 'teacher' and (first[1] - e) <= 1.5:
                i += 1
                continue
            asked += 1
            if first and first[0] == 'student':
                answered += 1
                pairs.append({'q': text[:40], 'wait_s': round(first[1] - e, 2)})
            elif first and first[0] == 'unknown':
                unknown += 1
            else:
                pairs.append({'q': text[:40], 'wait_s': round((first[1] - e), 2) if first else None,
                              'answered': False})
        i += 1
    if asked == 0:
        return None, '未识别到有效邀答（阈值内无提问话语）'
    x = answered / asked
    waits = sorted(p['wait_s'] for p in pairs if p.get('wait_s') is not None)
    detail = {'Q': asked, 'Y': answered, 'M_q': unknown, 'x': round(x, 4),
              'median_wait_s': round(waits[len(waits) // 2], 2) if waits else None,
              'samples': pairs[:8],
              'rule': '问句含疑问标记且非管理口令；教师 ≤1.5 s 内自答视为修辞并剔除；60 s 内首位非教师话语视为应答方'}
    return {'values': {'x': round(x, 4)}, 'detail': detail,
            'note': '候选择一：问句识别与学生话轮配对由规则生成，争议配对需人工确认', 'interval': (x, (answered + unknown) / asked) if unknown else None}, None


# ---------------- audio B4 诊断 ----------------
def calc_audio_b4_diag(sid, ind):
    utts = [u for u in transcript_utterances(sid) if u.get('speaker_role') == 'teacher']
    if not utts:
        return None, '缺少教师转写：转写未获得（云端 ASR 未接入，或未导入转写）'
    n = sum(han_count(u.get('text')) for u in utts)
    rep = 0
    for u in utts:
        t = u.get('text') or ''
        for m in re.finditer(r'(.{2,6})\1', t):
            rep += 1
    rep += len(re.findall(r'(呃|嗯|这个这个|就是说)', ' '.join(u.get('text') or '' for u in utts)))
    d = round(100.0 * rep / n, 2) if n else None
    return {'values': {}, 'detail': {'D_rep': d, 'J': rep, 'N': n,
            'note': '妨碍事件频率仅作诊断，不计分；f_i 等级需人工给'}, 'note': '诊断量'}, None


# ---------------- video C1 ----------------
def calc_video_c1(sid, ind):
    utts = transcript_utterances(sid)
    if not utts:
        return None, ('缺少带说话人角色的转写：云端 ASR 未接入，'
                      '或导入的转写没有 [师]/[生] 标记')
    tt = sum(float(u['end_s']) - float(u['start_s']) for u in utts if u.get('speaker_role') == 'teacher')
    ts = sum(float(u['end_s']) - float(u['start_s']) for u in utts if u.get('speaker_role') == 'student')
    R = round(tt / ts, 3) if ts > 0 else None
    q_total = q_open = 0
    waits = []
    nf = 0
    prev_student = ''
    for idx, u in enumerate(utts):
        text = u.get('text') or ''
        if u.get('speaker_role') == 'teacher' and Q_MARK.search(text) and not MANAGE.search(text):
            q_total += 1
            if re.search(r'(为什么|如何|怎么|什么|哪些|谈谈|说说|举例|比较|分析)', text):
                q_open += 1
            nxt = next((x for x in utts[idx + 1:] if x.get('speaker_role') in ('student', 'teacher')), None)
            if nxt and nxt.get('speaker_role') == 'student':
                waits.append(float(nxt['start_s']) - float(u['end_s']))
            if prev_student:
                shared = set(_clean(prev_student)[i:i + 2] for i in range(max(0, len(_clean(prev_student)) - 1)))
                if any(s and s in _clean(text) for s in shared):
                    nf += 1
        elif u.get('speaker_role') == 'student':
            prev_student = text
    o = round(q_open / q_total, 3) if q_total else None
    W = round(sorted(waits)[len(waits) // 2], 2) if waits else None
    vals = {k: v for k, v in (('R', R), ('o', o), ('W', W), ('nf', nf)) if v is not None}
    if not vals:
        return None, '转写中无可识别的话语结构线索'
    detail = {'question_total': q_total, 'open_questions': q_open, 'waits': len(waits),
              'rule': '开放问题含为什么/如何/谈谈等；候答为问句结束到首个学生发声',
              'note': '四项均为候选值，须抽检 20% 复核后才可用于正式分'}
    return {'values': vals, 'detail': detail, 'note': '由转写规则生成候选，需人工抽检'}, None


# ---------------- 评分单元（B2/B3/B4/B5/C1 的明细） ----------------
# 这五项此前只能人直接填一个均值/比例（x），等于把「逐焦点」「逐单元」「逐听写批次」
# 全留在纸面上：分算得出来，但回算不了、抽检不了。现在明细落 GradeUnit，
# x 由明细汇总（source=system），没有明细就没有 x——不给人拍总数的口子。
UNIT_KIND = {'B2': 'focus', 'B3': 'listening', 'B4': 'unit', 'B5': 'unit', 'C1': 'check'}

GRADE_VALUES = (0.0, 0.5, 1.0)


def _num(v):
    """库里取出来的数：空串/None/非数字一律当 None，不让 'None' 变成 0。"""
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def grade_units(sid, code=None, kind=None):
    """本场次的评分单元明细，按起时与编号排好（repo.list_ 没有 ORDER BY）。"""
    rows = []
    for u in repo.list_('GradeUnit', {'session_id': sid}, limit=2000):
        if code and u.get('indicator_code') != code:
            continue
        if kind and u.get('kind') != kind:
            continue
        rows.append(u)
    rows.sort(key=lambda r: (_num(r.get('start_s')) or 0.0, str(r.get('unit_code') or '')))
    return rows


def unit_counts(sid):
    """{指标: 明细条数}：门禁与就绪度用，一次查询即可。"""
    out = {}
    for u in grade_units(sid):
        code = u.get('indicator_code')
        if code:
            out[code] = out.get(code, 0) + 1
    return out


def _e_list(u):
    """B5 的逐行为等级：逗号/空格分隔的 0/0.5/1。非法项跳过（保留合法项）。"""
    txt = (u.get('e_json') or '').replace('，', ',').replace('；', ',').replace(';', ',')
    out = []
    for part in re.split(r'[,\s]+', txt):
        if not part:
            continue
        v = _num(part)
        if v is not None:
            out.append(v)
    return out


def b2_facts(sid):
    """B2：焦点等级均值 x = Σb_i/n。b_i 只能人回听给定，明细在 GradeUnit(focus)。"""
    rows = [u for u in grade_units(sid, 'B2', 'focus') if _num(u.get('grade')) is not None]
    n = len(rows)
    s = sum(_num(u.get('grade')) for u in rows)
    return {'n': n, 'sum': round(s, 4), 'x': (round(s / n, 6) if n else None),
            'rows': [{'unit_code': u.get('unit_code'), 'start_s': u.get('start_s'),
                      'end_s': u.get('end_s'), 'grade': _num(u.get('grade')),
                      'note': u.get('note'), 'source': u.get('source')} for u in rows]}


def b3_facts(sid):
    """B3：正确辨认比 x = ΣC/ΣN，C = N − S − D（若直接给了 C 就用给的）。

    插入词 I 不参与 x，只单列（规范：插入词单列，算的是"参考词里认对了多少"）。
    """
    rows, N, S, D, I, C = [], 0, 0, 0, 0, 0
    skipped = 0
    for u in grade_units(sid, 'B3', 'listening'):
        nr = _num(u.get('n_ref'))
        if nr is None or nr <= 0:
            skipped += 1
            continue
        nr = int(nr)
        s = int(_num(u.get('n_sub')) or 0)
        d = int(_num(u.get('n_del')) or 0)
        i = int(_num(u.get('n_ins')) or 0)
        c = _num(u.get('n_correct'))
        c = int(c) if c is not None else (nr - s - d)
        c = max(0, min(nr, c))
        N += nr
        S += s
        D += d
        I += i
        C += c
        rows.append({'unit_code': u.get('unit_code'), 'listener': u.get('note'),
                     'source': u.get('source'),
                     'N': nr, 'C': c, 'S': s, 'D': d, 'I': i,
                     'x': round(c / nr, 4) if nr else None})
    return {'n': len(rows), 'N': N, 'C': C, 'S': S, 'D': D, 'I': I,
            'x': (round(C / N, 6) if N > 0 else None), 'rows': rows, 'skipped': skipped}


def b4_facts(sid):
    """B4：语义单元等级均值 x = Σf_i/n。D_rep 是诊断量，不进 x。"""
    rows = [u for u in grade_units(sid, 'B4', 'unit') if _num(u.get('grade')) is not None]
    n = len(rows)
    s = sum(_num(u.get('grade')) for u in rows)
    units = []
    for u in rows:
        e = _e_list(u)
        units.append({'unit_code': u.get('unit_code'), 'source': u.get('source'),
                      'start_s': u.get('start_s'),
                      'end_s': u.get('end_s'), 'grade': _num(u.get('grade')),
                      'note': u.get('note'), 'behaviors': e})
    return {'n': n, 'sum': round(s, 4), 'x': (round(s / n, 6) if n else None), 'rows': units}


def b5_facts(sid):
    """B5：每个讲解单元 z_i = Σ_h e_ih / m_i，再跨单元等权 x = Σz_i/n。

    m_i 是「适用口头行为数」：没登记 m_i 或没给行为等级，这个单元就不算进 n，
    单独计 insufficient——B5 的门禁（G-AU-B5-1）靠的就是这件事。
    """
    units, zs, insufficient = [], [], 0
    for u in grade_units(sid, 'B5', 'unit'):
        e = _e_list(u)
        m = _num(u.get('m_i'))
        if m is None:
            m = len(e)
        m = int(m) if m else 0
        if m <= 0 or not e:
            insufficient += 1
            units.append({'unit_code': u.get('unit_code'), 'm_i': m, 'behaviors': e,
                          'source': u.get('source'),
                          'z_i': None, 'skip': '缺适用行为数或行为等级'})
            continue
        used = e[:m]
        z = sum(used) / float(m)
        zs.append(z)
        units.append({'unit_code': u.get('unit_code'), 'source': u.get('source'),
                      'start_s': u.get('start_s'),
                      'end_s': u.get('end_s'), 'm_i': m, 'behaviors': used,
                      'z_i': round(z, 4), 'skip': None})
    n = len(zs)
    return {'n': n, 'sum': round(sum(zs), 4),
            'x': (round(sum(zs) / n, 6) if n else None),
            'insufficient': insufficient, 'rows': units}


def c1_facts(sid):
    """C1 核查：候选数 N_cand、确认数 N_conf；状态由这两个数推，不再要人填字符串。

    权重 0、不参与合成（AX11），但它必须录得进去——否则「核查过没有」永远无从判断。
    """
    rows = []
    N_cand = N_conf = 0
    for u in grade_units(sid, 'C1', 'check'):
        c = int(_num(u.get('n_ref')) or 0)
        k = int(_num(u.get('n_correct')) or 0)
        N_cand += c
        N_conf += k
        rows.append({'unit_code': u.get('unit_code'), 'N_cand': c, 'N_conf': k,
                     'source': u.get('source'),
                     'status': _c1_status(c, k), 'note': u.get('note')})
    status = _c1_status(N_cand, N_conf)
    return {'N_cand': N_cand, 'N_conf': N_conf, 'status': status, 'rows': rows,
            'reviewed': status in ('review_displayed', 'no_data')}


def _c1_status(cand, conf):
    if cand <= 0:
        return 'no_data'
    if conf >= cand:
        return 'review_displayed'
    return 'pending_review'


# ---------------- audio B2 声学诊断 + 焦点汇总 ----------------
def calc_audio_b2(sid, ind):
    """B2：声学层给复核定位（F₀ 轨迹、浊音比例、相对半音），x 由焦点明细汇总。

    b_i 按修订版规范 §五 由 `indicators/auto_b` 自动判定（句式/课件词定焦点 +
    句内 F0/声强找突出峰），结果写成 GradeUnit(source=auto)；F0 统计量仍留在 detail
    里供复核定位。人工改任意一行并保存后，自动步骤不再覆盖（source 变 manual）。
    """
    f = b2_facts(sid)
    ana = audio_analysis(sid)
    detail = {'units': f['n'], 'rows': f['rows'], 'x': f['x'],
              'units_auto': len([r for r in f['rows'] if (r.get('source') or '') == 'auto'])}
    acc = {}
    if ana and (ana.get('f0') or {}).get('ref_hz'):
        import math
        f0 = ana['f0']
        p_ref = f0.get('ref_hz')
        acc = {'ref_hz': p_ref, 'voiced_ratio': f0.get('voiced_ratio'),
               'p10_hz': f0.get('p10_hz'), 'p90_hz': f0.get('p90_hz'),
               'semitone_span': round(12 * math.log2((f0.get('p90_hz') or p_ref) / p_ref), 1)}
    detail['acoustic'] = acc or None
    if f['x'] is None:
        if not ana:
            return None, '缺少 VAD/F0 产物，先跑音频预处理；焦点等级也还没登记（B2 明细为空）'
        if not acc:
            return None, 'F0 跟踪失败（有效浊音帧不足），无法给出复核参照；B2 明细也为空'
        return {'values': {}, 'detail': detail,
                'note': 'F0 参照 %.1f Hz（有效浊音 %.0f%%），仅供复核定位；焦点等级未登记'
                        % (acc['ref_hz'], (acc.get('voiced_ratio') or 0) * 100)}, None
    note = 'x 由 %d 个焦点的等级均值汇总（明细见 B2 表）' % f['n']
    if acc:
        note += '；F0 参照 %.1f Hz' % acc['ref_hz']
    return {'values': {'x': f['x']}, 'detail': detail, 'note': note}, None


# ---------------- audio B3 听写汇总 ----------------
def calc_audio_b3(sid, ind):
    f = b3_facts(sid)
    detail = {'units': f['n'], 'N': f['N'], 'C': f['C'], 'S': f['S'], 'D': f['D'],
              'I': f['I'], 'rows': f['rows'], 'x': f['x'], 'skipped': f['skipped'],
              'units_auto': len([r for r in f['rows'] if (r.get('source') or '') == 'auto']),
              'rule': 'x = ΣC/ΣN，C = N − S − D；插入词单列、不进分子'}
    if f['x'] is None:
        return {'values': {}, 'detail': detail,
                'note': '没有可用的听写批次：B3 正式分需独立听者听写；导入听写稿或第二份转写后系统可自动比对'}, None
    return {'values': {'x': f['x']}, 'detail': detail,
            'note': 'x=%0.4f，由 %d 个听写批次汇总（ΣC/ΣN = %d/%d）'
                    % (f['x'], f['n'], f['C'], f['N'])}, None


# ---------------- audio B4 诊断 + 单元汇总 ----------------
def calc_audio_b4_diag(sid, ind):
    """B4：D_rep 是诊断量；x 来自 GradeUnit(unit) 的单元等级均值。"""
    f = b4_facts(sid)
    utts = [u for u in transcript_utterances(sid) if u.get('speaker_role') == 'teacher']
    diag = {'D_rep': None, 'J': None, 'N': None,
            'note': '妨碍事件频率仅作诊断，不计分；f_i 按规范 §七 自动判定（可改）'}
    if utts:
        n = sum(han_count(u.get('text')) for u in utts)
        rep = 0
        for u in utts:
            t = u.get('text') or ''
            for m in re.finditer(r'(.{2,6})\1', t):
                rep += 1
        rep += len(re.findall(r'(呃|嗯|这个这个|就是说)', ' '.join(u.get('text') or '' for u in utts)))
        diag.update({'D_rep': round(100.0 * rep / n, 2) if n else None, 'J': rep, 'N': n})
    detail = {'units': f['n'], 'rows': f['rows'], 'x': f['x'], 'diag': diag,
              'units_auto': len([r for r in f['rows'] if (r.get('source') or '') == 'auto'])}
    if f['x'] is None:
        return {'values': {}, 'detail': detail,
                'note': '诊断量 D_rep=%s；语义单元等级未登记（B4 明细为空）' % diag['D_rep']}, None
    return {'values': {'x': f['x']}, 'detail': detail,
            'note': 'x 由 %d 个语义单元的等级均值汇总；D_rep=%s 仅作诊断'
                    % (f['n'], diag['D_rep'])}, None


# ---------------- audio B5 讲解单元汇总 ----------------
def calc_audio_b5(sid, ind):
    f = b5_facts(sid)
    detail = {'units': f['n'], 'rows': f['rows'], 'x': f['x'],
              'insufficient': f['insufficient'],
              'units_auto': len([r for r in f['rows'] if (r.get('source') or '') == 'auto']),
              'rule': 'z_i = Σ_h e_ih/m_i；x = Σz_i/n；缺 m_i 或行为等级的单元不进 n'}
    if f['x'] is None:
        return {'values': {}, 'detail': detail,
                'note': '讲解单元未登记或适用行为未知（B5 明细为空）'}, None
    note = 'x 由 %d 个讲解单元的 z_i 等权汇总' % f['n']
    if f['insufficient']:
        note += '；另有 %d 个单元缺适用行为数，未计入' % f['insufficient']
    return {'values': {'x': f['x']}, 'detail': detail, 'note': note}, None


AUTO = {
    ('audio', 'A'): calc_audio_a,
    ('audio', 'B1'): calc_audio_b1,
    ('audio', 'B2'): calc_audio_b2,
    ('audio', 'B3'): calc_audio_b3,
    ('audio', 'B4'): calc_audio_b4_diag,
    ('audio', 'B5'): calc_audio_b5,
    ('audio', 'B6'): calc_audio_b6,
    ('video', 'C1'): calc_video_c1,
}

# 这些变量只能由系统算出，不给人工填写：界面把它们画成只读值块。
# 判据不是「有没有自动取数器」，而是「这个量是不是由上游数据唯一决定」——
# B2 的 F0 参照、B4 的妨碍事件频率也只是系统算的，但它们不进 values（不计分），
# 所以不在这里；A 的 U/V 由 a_j、c_jk 汇总，F 是人按互斥时段录的，故只锁 U、V。
AUTO_VARS = {
    ('audio', 'A'): ('U', 'V', 'F'),
    ('audio', 'B1'): ('x',),
    ('audio', 'B2'): ('x',),
    ('audio', 'B3'): ('x',),
    ('audio', 'B4'): ('x',),
    ('audio', 'B5'): ('x',),
    ('audio', 'B6'): ('x',),
}


def transcript_coverage(sid, min_ratio=None):
    """转写覆盖了媒资多长的时间。

    只导入了 10 秒的转写、媒资却有 2 小时 50 分时，语速与师生话语比都算不出可信值——
    这类"有数据但远不足以支撑结论"的情况必须返回空，而不是给出一个看似精确的分。
    阈值取参数集 audio.coverage_min_ratio（默认 0.5），不在这里另写一个 0.5。
    """
    if min_ratio is None:
        min_ratio = float(loader.get().param('audio.coverage_min_ratio', 0.5))
    utts = transcript_utterances(sid)
    # 覆盖看"时码跨度"而不是"有字时长的和"：一节课里本来就有大量停顿，
    # 用累加时长会把一份完整转写算成只覆盖 30%。
    if utts:
        first = min(float(u.get('start_s') or 0) for u in utts)
        last = max(float(u.get('end_s') or 0) for u in utts)
        covered = max(0.0, last - first)
    else:
        first, last, covered = 0.0, 0.0, 0.0
    dur = 0.0
    for a in repo.related('Session', sid, 'hasAsset'):
        if a.get('kind') in ('audio', 'video'):
            dur = max(dur, float(a.get('duration_s') or 0))
    ratio = (covered / dur) if dur > 0 else 0.0
    return {'covered_s': round(covered, 1), 'duration_s': round(dur, 1),
            'span_s': [round(first, 1), round(last, 1)],
            'ratio': round(ratio, 4), 'enough': bool(dur > 0 and ratio >= min_ratio)}


def auto_compute(domain, code, sid, ind):
    fn = AUTO.get((domain, code))
    if not fn:
        return None, '该指标无自动取数器'
    return fn(sid, ind)
