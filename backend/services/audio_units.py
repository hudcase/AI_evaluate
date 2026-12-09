#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""services.audio_units — B2/B3/B4/B5/C1 的评分单元明细

这五项在规范里都是「逐单元判定后取均值/比例」：B2 逐焦点、B3 逐听写批次、
B4 逐语义单元、B5 逐讲解单元、C1 逐核查批次。此前界面只给一个 x 输入框，
等于让人先自己算好均值再填——分能出来，但回算不了、抽检不了，也说不清
这个 0.75 是哪几个单元来的。

现在明细落 GradeUnit，x 由 `indicators.calculators` 汇总（source=system），
本服务只负责把明细校验好、存好、读出来。校验宁严不宽：单位数、词次合计、
行为等级数量这些一旦不自洽，宁可 400 让人改，也不要算出一个看起来像结论的错分。
"""
import re

import repo
from errors import bad_request
from indicators import calculators

CODES = ('B2', 'B3', 'B4', 'B5', 'C1')
GRADES = (0.0, 0.5, 1.0)


def _int(it, key, idx, lo=0, required=False):
    v = it.get(key)
    if v is None or (isinstance(v, str) and not v.strip()):
        if required:
            raise bad_request('第 %d 条缺 %s' % (idx, key))
        return 0
    try:
        n = int(float(v))
    except (TypeError, ValueError):
        raise bad_request('第 %d 条的 %s 不是整数' % (idx, key))
    if n < lo:
        raise bad_request('第 %d 条的 %s 不能小于 %d（当前 %d）' % (idx, key, lo, n))
    return n


def _grade_of(it, idx, key='grade'):
    v = it.get(key)
    if v is None or (isinstance(v, str) and not v.strip()):
        raise bad_request('第 %d 条缺等级 %s（只能是 0 / 0.5 / 1）' % (idx, key))
    try:
        g = float(v)
    except (TypeError, ValueError):
        raise bad_request('第 %d 条的等级不是数字' % idx)
    if g not in GRADES:
        raise bad_request('第 %d 条的等级只能是 0 / 0.5 / 1，当前 %s' % (idx, g))
    return g


def _e_list(it, idx):
    txt = (it.get('e_json') or '').replace('，', ',').replace('；', ',').replace(';', ',')
    out = []
    for part in re.split(r'[,\s]+', txt):
        if not part:
            continue
        try:
            v = float(part)
        except ValueError:
            raise bad_request('第 %d 条的逐行为等级里有非数字项：%r' % (idx, part))
        if v not in GRADES:
            raise bad_request('第 %d 条的逐行为等级只能是 0 / 0.5 / 1，当前 %s' % (idx, v))
        out.append(v)
    return out


def _time(it, idx):
    s, e = it.get('start_s'), it.get('end_s')
    if s in (None, '') or e in (None, ''):
        return None, None
    try:
        s, e = float(s), float(e)
    except (TypeError, ValueError):
        raise bad_request('第 %d 条的时码不是数字' % idx)
    if s < 0 or e <= s:
        raise bad_request('第 %d 条时码不合法：需要 0 ≤ start_s < end_s' % idx)
    return s, e


def _payload(it, idx, code, source='manual'):
    """按指标把一行明细校验并归一成可入库的字段。"""
    kind = calculators.UNIT_KIND[code]
    k = str(it.get('kind') or kind).strip()
    if k != kind:
        raise bad_request('第 %d 条的 kind 应为 %s（%s 的单元类型），当前 %r' % (idx, kind, code, k))
    row = {'indicator_code': code, 'kind': kind,
           'unit_code': str(it.get('unit_code') or '').strip()[:32] or None,
           'note': (it.get('note') or None),
           'source': str(it.get('source') or source)}
    start, end = _time(it, idx)
    row['start_s'], row['end_s'] = start, end
    if code in ('B2', 'B4'):
        row['grade'] = _grade_of(it, idx)
    elif code == 'B3':
        n = _int(it, 'n_ref', idx, lo=1, required=True)
        s = _int(it, 'n_sub', idx)
        d = _int(it, 'n_del', idx)
        i = _int(it, 'n_ins', idx)
        if s + d > n:
            raise bad_request('第 %d 条不一致：替代 %d + 遗漏 %d 超过参考词次 %d' % (idx, s, d, n))
        c = it.get('n_correct')
        c = int(float(c)) if c not in (None, '') else n - s - d
        if c < 0 or c > n:
            raise bad_request('第 %d 条不一致：正确词次 %d 不在 0–%d 之间' % (idx, c, n))
        row.update({'n_ref': n, 'n_correct': c, 'n_sub': s, 'n_del': d, 'n_ins': i})
    elif code == 'B5':
        m = _int(it, 'm_i', idx, lo=1, required=True)
        e = _e_list(it, idx)
        if len(e) < m:
            raise bad_request('第 %d 条不一致：适用行为数 m_i=%d，但只给了 %d 个行为等级'
                              % (idx, m, len(e)))
        row.update({'m_i': m, 'e_json': ','.join('%g' % x for x in e)})
    elif code == 'C1':
        cand = _int(it, 'n_ref', idx, required=True)
        conf = _int(it, 'n_correct', idx)
        if conf > cand:
            raise bad_request('第 %d 条不一致：确认数 %d 超过候选数 %d' % (idx, conf, cand))
        row.update({'n_ref': cand, 'n_correct': conf})
    return row


def save(sid, code, rows, actor=None, source='manual'):
    """整表替换某个指标的明细（先删后写），保证「表里看到的 = 库里存的」。"""
    code = str(code or '').strip().upper()
    if code not in CODES:
        raise bad_request('indicator_code 只能是 %s，当前 %r' % ('/'.join(CODES), code))
    if rows is None:
        rows = []
    if not isinstance(rows, list):
        raise bad_request('需要 units 列表')
    clean = [_payload(it, i, code, source) for i, it in enumerate(rows, 1)]
    # 同一指标里单元编号不能重名：重名会让"回看某单元"对不上
    seen = set()
    for r in clean:
        if r.get('unit_code'):
            if r['unit_code'] in seen:
                raise bad_request('单元编号重复：%s' % r['unit_code'])
            seen.add(r['unit_code'])

    for u in repo.list_('GradeUnit', {'session_id': sid}, limit=2000):
        if u.get('indicator_code') == code:
            repo.delete('GradeUnit', u['id'], actor)
    ids = []
    for r in clean:
        ids.append(repo.create('GradeUnit', dict(r, session_id=sid), actor)['id'])
    return {'indicator_code': code, 'saved': ids, 'count': len(ids), 'view': view(sid, code)}


# 讲解行为线索：只用来给「这一单元大概涉及哪几类行为」一个提示，不代表等级。
_CUES = {
    '举例': ('比如', '例如', '举个例子', '举例', '好比', '就像'),
    '术语解释': ('是指', '也就是说', '所谓', '定义为', '意思是', '称为'),
    '结构提示': ('第一', '第二', '首先', '其次', '最后', '接下来', '下面'),
    '强调': ('注意', '重点', '关键', '务必', '千万', '一定'),
    '互动': ('大家', '想一想', '我们来看', '有没有', '你们'),
}


def _evenly(rows, k):
    """在整个时间轴上均匀取 k 个，避免候选全挤在前半小时。"""
    if len(rows) <= k:
        return list(rows)
    step = len(rows) / float(k)
    return [rows[min(len(rows) - 1, int(i * step))] for i in range(k)]


def _cues_in(utts, s, e):
    txt = ''.join((u.get('text') or '') for u in utts
                  if s <= float(u.get('start_s') or 0) < e)
    hit = [name for name, ws in _CUES.items() if any(w in txt for w in ws)]
    return hit, txt


def suggest(sid, code):
    """给出候选明细骨架：只读、不写库。

    系统只做它确定得了的事——时码、参考词次、线索类别；**等级一律留空**。
    b_i / f_i / e_ih 是教学判断，替人填就等于替人下结论；更糟的是 B3 若把
    S/D/I 预填 0，x 会直接等于 1.000 变成一个假满分。所以这里只铺骨架，
    人填等级后再「保存明细」。
    """
    code = str(code or '').strip().upper()
    if code not in CODES:
        raise bad_request('indicator_code 只能是 %s，当前 %r' % ('/'.join(CODES), code))

    utts = [u for u in calculators.transcript_utterances(sid)
            if u.get('speaker_role') == 'teacher']
    if not utts:
        return {'indicator_code': code, 'rows': [], 'reason':
                '本场次没有教师话语转写，切不出单元。先补转写并核对，再回来预填。'}

    from indicators import auto_grade
    wins = (auto_grade.focus_candidates(sid) or {}).get('rows') or []
    T = max(float(u.get('end_s') or 0) for u in utts)

    if code == 'C1':
        return {'indicator_code': code, 'rows': [], 'reason':
                'C1 的候选事件要靠回听检出（系统不做自动检出），'
                '请按核查批次登记「候选数 / 确认数」；权重 0，不参与总分。'}

    if not wins:
        return {'indicator_code': code, 'rows': [], 'reason':
                '转写里没有连续讲授超过阈值的时段，切不出单元；可手工「加一行」。'}

    rows = []
    if code == 'B3':
        # 听写批次按时间三等分；N 取该批教师话语字数（参考稿词次），
        # S/D/I 故意留空——听写结果必须由听者填，预填 0 等于宣称「完全听懂」。
        span = T / 3.0
        for i in range(3):
            s0, s1 = i * span, min(T, (i + 1) * span)
            n = sum(len((u.get('text') or '')) for u in utts
                    if s0 <= float(u.get('start_s') or 0) < s1)
            if n <= 0:
                continue
            rows.append({'unit_code': 'T-%02d' % (i + 1), 'n_ref': n,
                         'n_sub': None, 'n_del': None, 'n_ins': None,
                         'start_s': round(s0, 1), 'end_s': round(s1, 1),
                         'note': '第 %d 批（%s 起），参考词次取自转写' % (i + 1, _clock(s0))})
        return {'indicator_code': code, 'rows': rows,
                'reason': '已按三等分铺好批次与参考词次 N；S/D/I 必须由独立听者听写后填，'
                          '预填 0 会让 x 变成假满分。'}

    pick = _evenly(wins, 6) if code == 'B2' else wins[:20]
    prefix = {'B2': 'F', 'B4': 'U', 'B5': 'K'}[code]
    for i, w in enumerate(pick, 1):
        s, e = float(w['start_s']), float(w['end_s'])
        row = {'unit_code': '%s-%02d' % (prefix, i),
               'start_s': round(s, 1), 'end_s': round(e, 1),
               'note': '自动切段 %s–%s｜%s' % (_clock(s), _clock(e), (w.get('note') or '')[:60])}
        if code == 'B5':
            hit, _ = _cues_in(utts, s, e)
            row['m_i'] = None
            row['e_json'] = None
            row['note'] = '线索：%s｜%s' % ('、'.join(hit) if hit else '未检出',
                                          (w.get('note') or '')[:50])
        else:
            row['grade'] = None
        rows.append(row)

    tips = {'B2': '已铺 6 个焦点（全课均匀取样），逐段回听选 b_i；拿不准的先用 0.5。',
            'B4': '已按讲授时段铺 %d 个语义单元，逐段选 f_i。' % len(rows),
            'B5': '已按讲授时段铺 %d 个讲解单元，note 里是检出的线索类别；'
                  '请填 m_i（该单元适用行为数）与逐行为等级。' % len(rows)}
    return {'indicator_code': code, 'rows': rows, 'reason': tips[code]}


def _clock(sec):
    sec = int(round(float(sec or 0)))
    return '%02d:%02d:%02d' % (sec // 3600, sec % 3600 // 60, sec % 60)


def view(sid, code=None):
    """明细 + 由明细汇总出的 x（只读，不写库）。前端拿它渲染表格与合计行。"""
    code = str(code or '').strip().upper() or None
    if code and code not in CODES:
        raise bad_request('indicator_code 只能是 %s' % '/'.join(CODES))
    out = {}
    want = [code] if code else list(CODES)
    for c in want:
        rows = calculators.grade_units(sid, c, calculators.UNIT_KIND[c])
        fact = {'B2': calculators.b2_facts, 'B3': calculators.b3_facts,
                'B4': calculators.b4_facts, 'B5': calculators.b5_facts,
                'C1': calculators.c1_facts}[c](sid)
        out[c] = {'kind': calculators.UNIT_KIND[c],
                  'rows': [dict(r) for r in rows],
                  'facts': {k: v for k, v in fact.items() if k != 'rows'},
                  'x': fact.get('x')}
    return {'session_id': sid, 'units': out}
