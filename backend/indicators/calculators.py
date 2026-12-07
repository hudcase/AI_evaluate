#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""indicators.calculators — 能自动算的部分

原则：只有「从已落库的证据可复现地算出」的子变量才自动填，其余留给人工录入。
自动值一律写 source=system 并带 note，人工可覆盖；覆盖后 source=manual。

当前实现四项：
  audio/B1  语速与停顿（需转写 + 音频 VAD）
  audio/B6  邀答与应答配对（需带说话人角色的转写）
  audio/B4  妨碍事件频率（诊断量，不计分）
  video/C1  话语结构（R/o/W/nf 的自候选）
"""
import json
import os
import re

import config
import db
import repo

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
    if not ana or not utts:
        return None, '缺少 VAD 产物或教师转写'
    cov = transcript_coverage(sid)
    if not cov['enough']:
        return None, ('转写只覆盖 %.0f%% 的时长（%.0fs / %.0fs），不足以计算语速；'
                      '请补齐转写或核对时码' % (cov['ratio'] * 100, cov['covered_s'], cov['duration_s']))
    p = json.load(open(os.path.join(config.CONF_DIR, 'params.json'), encoding='utf-8'))['audio']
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
        chars = sum(han_count(u.get('text')) for u in utts
                    if _overlap(w0, w1, float(u.get('start_s') or 0), float(u.get('end_s') or 0)) > 0)
        if chars <= 0:
            continue
        rows.append({'window': i, 'start_s': w0, 'end_s': w1, 'speech_s': round(sp, 2),
                     'chars': chars, 'r': round(60.0 * chars / sp, 2),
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
              'samples': rows[:12]}
    return {'values': {'x': round(median, 2)}, 'detail': detail,
            'note': '由 VAD 与转写字数按 30 s 窗计算，中位数 r=%.1f 字/分；字数来自 %s' % (median, '导入转写')}, None


# ---------------- audio B6 ----------------
def calc_audio_b6(sid, ind):
    utts = transcript_utterances(sid)
    if not utts:
        return None, '缺少带说话人角色的转写'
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
        return None, '缺少教师转写'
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
        return None, '缺少带说话人角色的转写'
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
    ('audio', 'B1'): calc_audio_b1,
    ('audio', 'B2'): calc_audio_b2,
    ('audio', 'B6'): calc_audio_b6,
    ('audio', 'B4'): calc_audio_b4_diag,
    ('video', 'C1'): calc_video_c1,
}


def transcript_coverage(sid, min_ratio=0.5):
    """转写覆盖了媒资多长的时间。

    只导入了 10 秒的转写、媒资却有 2 小时 50 分时，语速与师生话语比都算不出可信值——
    这类"有数据但远不足以支撑结论"的情况必须返回空，而不是给出一个看似精确的分。
    """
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
