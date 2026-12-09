#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""services.audio_a — 音频 A 的取数入口：证据等级与聚焦时段

A 的三个维度不是手填三个数，而是两条可追溯的链路：

    a_j  ← Evidence(supports → Objective).grade        目标级告知等级
    c_jk ← Evidence(supportsCheckpoint → Checkpoint)   检查点级覆盖等级
    F    ← Segment(dimension=focus, label=R/O/M)       R/(R+O+M)

本服务只负责「把这两类证据读写好」，折算仍由 indicators.calculators 做：
这样界面上的每一次打分都能回到带时码的证据，而不是一个来历不明的比值。
"""
import re

import repo
from errors import bad_request
from indicators import auto_grade, calculators

GRADES = (0.0, 0.5, 1.0)
LABELS = ('R', 'O', 'M')
_COL = {'objective': 'supports_id', 'checkpoint': 'supports_checkpoint_id'}


def _auto_meta(ev):
    """从自动证据的 note 里取出置信度与命中原文，给界面标注用。"""
    if not ev or ev.get('reviewer') != 'auto':
        return {'auto': False}
    note = ev.get('note') or ''
    m = re.search(r'置信度 ([0-9.]+)', note)
    q = re.search(r'命中「(.*?)」', note)
    return {'auto': True, 'confidence': float(m.group(1)) if m else None,
            'quote': q.group(1) if q else None, 'note': note}


def _inputs(sid):
    out = {}
    for v in repo.list_('InputValue', {'session_id': sid, 'domain': 'audio',
                                       'indicator_code': 'A'}, limit=100):
        out[v.get('var')] = {'value': v.get('value'), 'source': v.get('source')}
    return out


def view(sid):
    """给界面的 A 面板：目标/检查点等级、聚焦时段、自动取数结果、开场窗。"""
    f = calculators.audio_a_facts(sid)

    def meta(ev_id, reviewer, note):
        return _auto_meta({'id': ev_id, 'reviewer': reviewer, 'note': note})

    objectives = []
    for o in f['objectives']:
        m = meta(o['evidence_id'], o['evidence_reviewer'], o['evidence_note'])
        objectives.append({
            'id': o['id'], 'code': o['code'], 'text': o['text'], 'weight': o['weight'],
            'approved': o['approved'], 'grade': o['grade'], 'v_j': o['v_j'],
            'evidence_id': o['evidence_id'], 'start_s': o['evidence_start'],
            'end_s': o['evidence_end'], 'auto': m.get('auto', False),
            'confidence': m.get('confidence'), 'quote': m.get('quote'),
            'checkpoints': [],
        })
        for c in o['checkpoints']:
            cm = meta(c['evidence_id'], c['evidence_reviewer'], c['evidence_note'])
            objectives[-1]['checkpoints'].append({
                'id': c['id'], 'code': c['code'], 'criterion': c['criterion'],
                'weight': c['weight'], 'grade': c['grade'],
                'evidence_id': c['evidence_id'],
                'start_s': c['evidence_start'], 'end_s': c['evidence_end'],
                'auto': cm.get('auto', False), 'confidence': cm.get('confidence'),
                'quote': cm.get('quote')})
    checkpoints = []
    for c in f['checkpoints']:
        cm = meta(c['evidence_id'], c['evidence_reviewer'], c['evidence_note'])
        checkpoints.append({'id': c['id'], 'code': c['code'], 'objective_id': c['objective_id'],
                            'objective_code': c['objective_code'], 'criterion': c['criterion'],
                            'weight': c['weight'], 'grade': c['grade'],
                            'evidence_id': c['evidence_id'],
                            'start_s': c['evidence_start'], 'end_s': c['evidence_end'],
                            'auto': cm.get('auto', False), 'confidence': cm.get('confidence'),
                            'quote': cm.get('quote')})
    return {
        'opening_window': {
            't_s': f['t_s'], 'w_s': None if f['w_s'] is None else round(f['w_s'], 1),
            'rule': 'W = min(0.10×T, 300 s)，自真实开课点起算',
            'teacher_utterances': len(f['window_utts']),
            'samples': [{'start_s': u.get('start_s'), 'end_s': u.get('end_s'),
                         'text': (u.get('text') or '')[:60]}
                        for u in f['window_utts'][:5]],
        },
        'objectives': objectives,
        'checkpoints': checkpoints,
        'segments': {
            'rows': f['segments'],
            'sums': {'R': round(f['R'], 2), 'O': round(f['O'], 2), 'M': round(f['M'], 2),
                     'E': round(f['E'], 2)},
        },
        'computed': {
            'U': f['U'], 'V': f['V'], 'F': f['F'],
            'F_lo': f['F_lo'], 'F_hi': f['F_hi'], 'E': f['E'],
            'f_source': f.get('f_source'),
            'bounded': bool(f['F'] is not None and f['F_hi'] is not None
                            and f['F_hi'] - f['F'] > 1e-9),
        },
        'inputs': _inputs(sid),
        'missing': f['missing'],
        'auto_grade': auto_grade.status(sid),
        'objective_approved': bool(f['objectives']) and all(o['approved'] for o in f['objectives']),
    }


def _parse_time(it, idx):
    start, end = it.get('start_s'), it.get('end_s')
    if start is None or end is None or str(start).strip() == '' or str(end).strip() == '':
        raise bad_request('第 %d 条缺时码：等级判定必须落到带时码的证据（AX07）' % idx)
    try:
        start, end = float(start), float(end)
    except (TypeError, ValueError):
        raise bad_request('第 %d 条的时码不是数字' % idx)
    if start < 0 or end <= start:
        raise bad_request('第 %d 条时码不合法：需要 0 ≤ start_s < end_s，当前 %s → %s'
                          % (idx, start, end))
    return start, end


def _grade_of(it, idx):
    g = it.get('grade')
    if g is None or str(g).strip() == '':
        return None
    try:
        g = float(g)
    except (TypeError, ValueError):
        raise bad_request('第 %d 条的等级不是数字' % idx)
    if g not in GRADES:
        raise bad_request('第 %d 条的等级只能是 0 / 0.5 / 1，当前 %s' % (idx, g))
    return g


def _target(sid, kind, tid):
    """校验目标/检查点属于该场次，返回 (target_row, objective_row)。"""
    if kind == 'objective':
        o = repo.get('Objective', tid)
        if not o or o.get('session_id') != sid:
            raise bad_request('目标 %s 不属于该场次' % tid)
        return o, o
    k = repo.get('Checkpoint', tid)
    if not k:
        raise bad_request('检查点 %s 不存在' % tid)
    o = repo.get('Objective', k.get('objective_id')) if k.get('objective_id') else None
    if not o or o.get('session_id') != sid:
        raise bad_request('检查点 %s 不属于该场次' % tid)
    return k, o


def _default_asset(sid):
    """证据要能溯源到媒资（AX08）：优先取本场次的音视频资产。"""
    for a in repo.related('Session', sid, 'hasAsset'):
        if a.get('kind') in ('audio', 'video'):
            return a['id']
    return None


def save_grades(sid, items, actor=None):
    """按目标/检查点写等级证据；等级留空表示撤销该条的判定。"""
    if not isinstance(items, list) or not items:
        raise bad_request('需要 items 列表（目标/检查点的等级与时码）')
    saved, cleared = [], []
    asset_id = _default_asset(sid)
    for i, it in enumerate(items, 1):
        kind = (it.get('target_kind') or '').strip()
        tid = it.get('target_id')
        if kind not in _COL or not tid:
            raise bad_request('第 %d 条缺 target_kind（objective/checkpoint）或 target_id' % i)
        target, obj = _target(sid, kind, tid)
        exist = repo.list_('Evidence', {'session_id': sid, _COL[kind]: tid}, limit=5)
        exist = exist[0] if exist else None
        grade = _grade_of(it, i)
        if grade is None:
            if exist:
                repo.delete('Evidence', exist['id'], actor)
                cleared.append(tid)
            continue
        start, end = _parse_time(it, i)
        payload = {
            'session_id': sid,
            'target_kind': kind,
            'start_s': start,
            'end_s': end,
            'kind': it.get('kind') or 'audio_clip',
            'grade': grade,
            'verdict': 'support' if grade >= 1 else ('partial' if grade > 0 else 'absent'),
            'criterion': it.get('criterion') or (target.get('criterion') or target.get('text')),
            'reviewer': it.get('reviewer') or '评审人',
            'note': it.get('note'),
        }
        if asset_id:
            payload['derivedFrom'] = asset_id
        if exist:
            repo.update('Evidence', exist['id'], payload, actor)
            saved.append(exist['id'])
        else:
            payload['evidence_code'] = 'A-%s-%s' % (obj.get('code') or 'G', target.get('code') or 'K')
            payload['supports' if kind == 'objective' else 'supportsCheckpoint'] = tid
            saved.append(repo.create('Evidence', payload, actor)['id'])
    return {'saved': saved, 'cleared': cleared, 'view': view(sid)}


def run_auto(sid, actor=None):
    """跑一次自动判级并落成 Evidence；返回逐条结果与刷新后的 A 面板。"""
    res = auto_grade.run(sid, persist=True, actor=actor or 'auto')
    res['view'] = view(sid)
    return res


def suggest_segments(sid, window_s=None):
    """自动切候选聚焦时段（只读）：给人一张「哪几段在讲」的表，标签由人确认。

    这一步存在的理由：F 本来就要求人工判断「相关/离题」，但 2 h 以上的课让人
    从零标时码不现实；系统先把「在讲」的段切出来，人只需改标签个数。
    """
    try:
        win = float(window_s) if window_s not in (None, '') else None
    except (TypeError, ValueError):
        raise bad_request('window_s 不是数字：%r' % (window_s,))
    return auto_grade.focus_candidates(sid, win)


def save_segments(sid, rows, actor=None):
    """重写本场次的聚焦时段（dimension=focus）。"""
    if not isinstance(rows, list):
        raise bad_request('需要 segments 列表')
    clean = []
    for i, r in enumerate(rows, 1):
        label = str(r.get('label') or '').strip().upper()
        if label not in LABELS:
            raise bad_request('第 %d 条的类别只能是 R / O / M，当前 %r' % (i, r.get('label')))
        start, end = _parse_time(r, i)
        clean.append((label, start, end, r.get('note')))
    for s in repo.list_('Segment', {'session_id': sid}, limit=500):
        if s.get('dimension') == 'focus':
            repo.delete('Segment', s['id'], actor)
    ids = []
    for label, start, end, note in clean:
        ids.append(repo.create('Segment', {
            'session_id': sid, 'dimension': 'focus', 'label': label,
            'start_s': start, 'end_s': end, 'note': note}, actor)['id'])
    return {'saved': ids, 'view': view(sid)}
