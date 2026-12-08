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
import json
import re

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


def transcript_utterances(sid, include_candidate=False):
    """取本场次可用转写的话语段落。

    默认只认「已核对 / 已冻结」：候选（含云端 ASR 回填）里的错字会一路算进语速与
    话语比例，等于把识别误差当教学证据。要算候选的话，调用方必须显式开口。
    """
    assets = repo.related('Session', sid, 'hasAsset')
    out = []
    for a in assets:
        for t in repo.related('MediaAsset', a['id'], 'hasTranscript'):
            if not include_candidate and t.get('state') not in ('已核对', '已冻结'):
                continue
            out.extend(repo.related('Transcript', t['id'], 'hasUtterance'))
    out.sort(key=lambda u: (float(u.get('start_s') or 0), float(u.get('end_s') or 0)))
    return out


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
    segs = [(float(a), float(b)) for a, b in ana.get('speech_segments') or []]
    n_win = int(dur // wlen) + (1 if dur % wlen > 0 else 0)
    rows = []
    for i in range(n_win):
        w0, w1 = i * wlen, min(dur, (i + 1) * wlen)
        sp = sum(_overlap(w0, w1, a, b) for a, b in segs)
        if sp < min_sp:
            continue
        # 按重叠时长把句子里的汉字「摊」到窗里：一句话跨两个 30 s 窗时，
        # 早先的写法只要沾边就把整句字数记进两个窗，字数是凭空翻倍的
        # （实测 2h50m 课堂录音被抬到 345 字/分，p90 到 462 字/分，明显不是人话速度）。
        chars = 0.0
        for u in utts:
            a0 = float(u.get('start_s') or 0)
            a1 = float(u.get('end_s') or 0)
            ov = _overlap(w0, w1, a0, a1)
            if ov <= 0:
                continue
            span = a1 - a0
            n = han_count(u.get('text'))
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


def calc_audio_a(sid, ind):
    objs = objectives(sid)
    if not objs:
        return None, '尚未登记教学目标（A 的 U、V 都以目标/检查点为分母）'
    p = loader.get().audio_params()
    pv = loader.get().paramset_version
    utts_all = [u for u in transcript_utterances(sid) if u.get('speaker_role') == 'teacher']

    # 开场窗 W = min(ratio×T, cap)，起点取真实开课点：首条教师发声，
    # 而不是文件 0 秒——课前设备调试、候场闲聊常占开头几分钟（术语「告知窗 W」）。
    # 窗算不出来**不阻断汇总**：a_j 本来就由人回听判定，转写只是缩短回听路径。
    dur = 0.0
    for a in repo.related('Session', sid, 'hasAsset'):
        if a.get('kind') in ('audio', 'video'):
            dur = max(dur, float(a.get('duration_s') or 0))
    win, win_reason = None, None
    win_utts, win_bg, all_bg = [], {'all': set()}, {'all': set()}
    if dur <= 0:
        win_reason = '媒资时长未知，无法定位开场窗'
    elif not utts_all:
        win_reason = '没有可用的教师转写，开场窗内的告知无法定位（a_j 仍可回听判定）'
    else:
        w_len = min(float(p['opening_window_ratio']) * dur, float(p['opening_window_cap_s']))
        t0 = max(0.0, float(utts_all[0].get('start_s') or 0))
        t1 = min(dur, t0 + w_len)
        win_utts = [u for u in utts_all if float(u.get('start_s') or 0) < t1]
        all_bg = {'all': set().union(*[_bigrams(u.get('text')) for u in utts_all])}
        win_bg = {'all': set().union(*[_bigrams(u.get('text')) for u in win_utts]) if win_utts else set()}
        # 窗内覆盖：首条教师发声到窗尾之间应被转写覆盖到，否则"窗内没提"只是"窗内没转写"
        covered = (max(float(u.get('end_s') or 0) for u in win_utts) - t0) if win_utts else 0.0
        if not win_utts:
            win_reason = '开场窗 [%.1f, %.1f) 内没有教师话语' % (t0, t1)
        elif covered < 0.5 * (t1 - t0):
            win_reason = ('开场窗 [%.1f, %.1f) 只有 %.0f s 有转写（不足一半），'
                          '无法区分"没讲目标"与"没转写到"' % (t0, t1, covered))
        else:
            win = {'start_s': round(t0, 1), 'end_s': round(t1, 1), 'len_s': round(t1 - t0, 1),
                   'rule': 'W=min(%.2f×T, %.0f s)，自首条教师发声起算'
                           % (float(p['opening_window_ratio']), float(p['opening_window_cap_s'])),
                   'utterances': len(win_utts), 'covered_s': round(covered, 1)}

    # 录入的两级判定（a_j / c_jk）与 F：F 仍由人按互斥时段汇总，但要看它有没有录，
    # 才能决定"有界"时给不给区间。
    vals = {}
    for v in repo.list_('InputValue', {'session_id': sid, 'domain': 'audio',
                                      'indicator_code': 'A'}, limit=500):
        var = v.get('var') or ''
        if var == 'F' or var.startswith('a:') or var.startswith('c:'):
            if v.get('value') is not None:
                vals[var] = float(v['value'])

    hints_a, hints_c, rows = [], [], []
    missing_a, missing_c = [], []
    sum_w = 0.0
    u_pt = u_lo = u_hi = 0.0
    for o in objs:
        w = float(o.get('weight') or 1.0)
        sum_w += w
        a = vals.get('a:%s' % o['code'])
        hints_a.append(dict(_hint(o.get('text') or '', win_bg, win_utts), objective=o['code'], approved=bool(o.get('approved'))))
        if a is None:
            missing_a.append(o['code'])
            u_lo += 0.0
            u_hi += w * 1.0
        else:
            u_pt += w * a
            u_lo += w * a
            u_hi += w * a
        cks = checkpoints(o['id'])
        qsum = sum(float(k.get('weight') or 1.0) for k in cks)
        v_pt = v_lo = v_hi = 0.0
        miss_k = []
        for k in cks:
            q = float(k.get('weight') or 1.0)
            c = vals.get('c:%s.%s' % (o['code'], k['code']))
            h = dict(_hint(k.get('criterion') or '', all_bg, utts_all), checkpoint='%s-%s' % (o['code'], k['code']))
            hints_c.append(h)
            if c is None:
                miss_k.append(k['code'])
                v_hi += q * 1.0
            else:
                v_pt += q * c
                v_lo += q * c
                v_hi += q * c
        if qsum <= 0:
            v_pt = v_lo = v_hi = None
        else:
            v_pt, v_lo, v_hi = v_pt / qsum, v_lo / qsum, v_hi / qsum
        rows.append({'objective': o['code'], 'weight': round(w, 4), 'a': a,
                     # v 只在检查点判全时给出：全部未判时 v_pt 会算成 0，而 0 会被
                     # 读成"一个检查点都没覆盖"，实际是"还没判"。空值与零必须分开。
                     'v': None if (miss_k or v_pt is None) else round(v_pt, 4),
                     'checkpoints': len(cks), 'missing': miss_k,
                     'hint_a': hints_a[-1].get('ratio'),
                     'cue': bool(_A_CUE.search(o.get('text') or ''))})
        if miss_k:
            missing_c.append('%s（%s）' % (o['code'], '、'.join(miss_k)))

    detail = {
        'window': win or {'unavailable': win_reason},
        'objectives': rows,
        'hints': {'a': hints_a[:8], 'c': hints_c[:12]},
        'missing': {'a': missing_a, 'c': missing_c},
        'paramset_version': pv,
        'rule': ('a_j、c_jk 由人逐项判定（0/0.5/1）；系统只做加权汇总：'
                 'U=Σw_j·a_j/Σw_j，v_j=Σq_jk·c_jk/Σq_jk，V=Σw_j·v_j/Σw_j；'
                 '提示列是按目标/判据文本的 2 字组重合度找出的原文定位，不是等级判定'),
    }
    if sum_w <= 0:
        return None, '目标权重合计为 0，U 无分母'
    out_vals, notes = {}, []
    if win is None:
        notes.append('开场窗未能判定（%s），a_j 只能靠回听' % win_reason)
    if missing_a:
        notes.append('还有 %d 项目标未判告知等级（%s）' % (len(missing_a), '、'.join(missing_a)))
    else:
        out_vals['U'] = round(u_pt / sum_w, 4)
        notes.append('U=%.3f，由 %d 项目标的告知等级按权重汇总' % (u_pt / sum_w, len(objs)))
    u_bounds = (round(u_lo / sum_w, 4), round(u_hi / sum_w, 4))
    v_bounds = (0.0, 1.0)
    v_point = None
    if missing_c:
        notes.append('还有检查点未判覆盖等级（%s）' % '；'.join(missing_c))
    else:
        num = sum(float(o.get('weight') or 1.0) * (row['v'] or 0.0) for row, o in zip(rows, objs))
        v_point = num / sum_w
        out_vals['V'] = round(v_point, 4)
        notes.append('V=%.3f，由 %d 个检查点的覆盖等级按目标权重汇总' % (v_point, len(hints_c)))
        v_bounds = (v_point, v_point)

    # 有界才给区间：G-AU-A1「三维未全部定值 → 只输出区间」。F 未录入时连区间也不成立。
    interval = None
    f = vals.get('F')
    if (missing_a or missing_c) and f is not None:
        x_lo = 0.15 * u_bounds[0] + 0.60 * v_bounds[0] + 0.25 * f
        x_hi = 0.15 * u_bounds[1] + 0.60 * v_bounds[1] + 0.25 * f
        interval = (round(100.0 * x_lo, 2), round(100.0 * x_hi, 2))
        notes.append('按 G-AU-A1 只出区间 A∈[%.1f, %.1f]（未判项取 0 作下界、取 1 作上界）'
                     % interval)
    if not missing_a and not missing_c:
        notes.append('三维齐全后 A 出点分；F=R/E 仍由人按互斥时段汇总录入')
    elif f is None:
        notes.append('F 未录入，A 无法出区间（R/E 需要互斥时段分类）')
    detail['bounds'] = {'U': u_bounds, 'V': v_bounds, 'A': interval,
                        'definite': not (missing_a or missing_c)}
    return {'values': out_vals, 'detail': detail, 'interval': interval,
            'note': '；'.join(notes)}, None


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


# ---------------- audio B2 声学诊断 ----------------
def calc_audio_b2(sid, ind):
    """B2 的自动部分只到「给复核定位」：F₀ 轨迹统计、有效浊音比例、相对半音参照。

    b_i 是"这个语义焦点听起来是否突出"，只能人回听判定——本地能量/自相关算不出
    焦点是否落在预期位置。规范也写明音高、时长、声强只支撑复核、不直接折分。
    """
    ana = audio_analysis(sid)
    if not ana:
        return None, '缺少 VAD/F0 产物，先跑音频预处理'
    f = ana.get('f0') or {}
    if not f.get('ref_hz'):
        return None, 'F0 跟踪失败（有效浊音帧不足），无法给出复核参照'
    import math
    p_ref = f.get('ref_hz')
    detail = {'ref_hz': p_ref, 'voiced_ratio': f.get('voiced_ratio'),
              'p10_hz': f.get('p10_hz'), 'p90_hz': f.get('p90_hz'),
              'semitone_span': round(12 * math.log2((f.get('p90_hz') or p_ref) / p_ref), 1),
              'note': 'F_ref 取同场可用基频中位数；b_i 需人工回听语义焦点后给定，本层只给声学参照'}
    return {'values': {}, 'detail': detail,
            'note': 'F0 参照 %.1f Hz（有效浊音 %.0f%%），仅供复核定位，不自动定等级'
                    % (p_ref, (f.get('voiced_ratio') or 0) * 100)}, None


AUTO = {
    ('audio', 'A'): calc_audio_a,
    ('audio', 'B1'): calc_audio_b1,
    ('audio', 'B2'): calc_audio_b2,
    ('audio', 'B6'): calc_audio_b6,
    ('audio', 'B4'): calc_audio_b4_diag,
    ('video', 'C1'): calc_video_c1,
}

# 这些变量只能由系统算出，不给人工填写：界面把它们画成只读值块。
# 判据不是「有没有自动取数器」，而是「这个量是不是由上游数据唯一决定」——
# B2 的 F0 参照、B4 的妨碍事件频率也只是系统算的，但它们不进 values（不计分），
# 所以不在这里；A 的 U/V 由 a_j、c_jk 汇总，F 是人按互斥时段录的，故只锁 U、V。
AUTO_VARS = {
    ('audio', 'A'): ('U', 'V'),
    ('audio', 'B1'): ('x',),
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
