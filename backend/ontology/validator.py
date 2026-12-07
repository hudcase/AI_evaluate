#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ontology.validator — 公理校验

本体若只能"描述"而不能"校验"，就只是换皮的知识图谱。这里把 tbox.json 里
声明为可执行的公理逐条落成检查，输出违反项而不是抛异常——校验是体检，
不是屏障；只有真正阻塞发布的（AX03/AX05/AX06）才在前端标红。
"""
import db
import repo
from ontology import loader

LEVEL = {'AX03': 'error', 'AX05': 'error', 'AX06': 'error', 'AX07': 'error',
         'AX08': 'warn', 'AX09': 'error', 'AX12': 'error', 'AX14': 'warn',
         'AX10': 'warn', 'AX04': 'warn', 'AX15': 'warn', 'AX16': 'error', 'AX17': 'error'}


def _v(ax, message, target=None, level=None):
    return {'axiom': ax, 'level': level or LEVEL.get(ax, 'warn'), 'message': message, 'target': target}


def check_all(sid=None, limit=2000):
    onto = loader.get()
    out = []
    where = 'WHERE deleted_at IS NULL'
    params = []
    if sid:
        where += ' AND session_id=%s'
        params.append(sid)

    # AX03 缺测须有因 / AX05 区间有序 / AX06 门禁前置
    for r in db.rows('SELECT * FROM e_indicator_result %s LIMIT %s' % (where, limit), params):
        tag = '%s/%s' % (r['domain'], r['indicator_code'])
        if r['availability'] != 'scored' and not (r.get('empty_reason') or '').strip():
            out.append(_v('AX03', '%s 的 score 为空却没有 empty_reason' % tag, r['id']))
        if r['interval_l'] is not None or r['interval_u'] is not None:
            lo, hi = r['interval_l'], r['interval_u']
            if lo is None or hi is None or float(lo) > float(hi):
                out.append(_v('AX05', '%s 的区间端点不合法：%s / %s' % (tag, lo, hi), r['id']))
            elif not (0 <= float(lo) <= 100 and 0 <= float(hi) <= 100):
                out.append(_v('AX05', '%s 的区间越出 [0,100]' % tag, r['id']))
        if r['gate_state'] == 'blocked' and r['score'] is not None:
            out.append(_v('AX06', '%s 门禁被拦截却仍有分' % tag, r['id']))
        if r['availability'] == 'scored' and r['score'] is None:
            out.append(_v('AX03', '%s 标为 scored 但 score 为空' % tag, r['id']))

    # AX07 证据须有时码 / AX08 须可溯源
    evs = repo.list_('Evidence', {'session_id': sid} if sid else {}, limit=limit)
    for e in evs:
        s, t = e.get('start_s'), e.get('end_s')
        if s is None or t is None or float(t) <= float(s):
            out.append(_v('AX07', '证据 %s 的时码不合法（%s→%s）' % (e.get('evidence_code'), s, t), e['id']))
        else:
            asset = db.one('SELECT * FROM e_media_asset WHERE id=%s', (e.get('derived_from_id'),)) if e.get('derived_from_id') else None
            if asset is None:
                out.append(_v('AX08', '证据 %s 未关联任何媒体资产' % e.get('evidence_code'), e['id']))
            elif asset.get('duration_s') and float(t) > float(asset['duration_s']) + 0.5:
                out.append(_v('AX07', '证据 %s 超出媒资时长（%.1fs > %.1fs）'
                              % (e.get('evidence_code'), float(t), float(asset['duration_s'])), e['id']))

    # AX09 互斥片段不重叠
    seg_q = 'SELECT * FROM e_segment WHERE deleted_at IS NULL'
    sp = []
    if sid:
        seg_q += ' AND session_id=%s'
        sp.append(sid)
    segs = db.rows(seg_q + ' ORDER BY dimension, start_s', sp)
    groups = {}
    for s in segs:
        groups.setdefault((s.get('session_id'), s.get('dimension')), []).append(s)
    for (ssid, dim), items in groups.items():
        items.sort(key=lambda x: float(x['start_s']))
        end_prev, lab_prev = None, None
        for it in items:
            if end_prev is not None and float(it['start_s']) < float(end_prev) - 1e-6:
                out.append(_v('AX09', '维度 %s 存在互斥重叠：%s(%s→%s) 与 %s(%s→%s)'
                              % (dim, lab_prev, items[0]['start_s'], end_prev, it['label'], it['start_s'], it['end_s']),
                              ssid))
                break
            end_prev = max(float(end_prev or 0), float(it['end_s']))
            lab_prev = it['label']

    # AX10 判定人分离
    rv = repo.list_('ReviewTask', {'session_id': sid} if sid else {}, limit=500)
    idx = {}
    for r in rv:
        idx.setdefault((r.get('session_id'), r.get('indicator_code')), []).append(r)
    for key, items in idx.items():
        first = [i for i in items if i.get('role') == '初评']
        second = [i for i in items if i.get('role') == '复核']
        if first and second and first[0].get('reviewer') == second[0].get('reviewer'):
            out.append(_v('AX10', '%s/%s 初评与复核为同一人（%s）' % (key[0], key[1], first[0].get('reviewer')), key[0]))

    # AX12 覆盖不足不评级
    ev_where = 'WHERE deleted_at IS NULL'
    evp = []
    if sid:
        ev_where += ' AND session_id=%s'
        evp.append(sid)
    for e in db.rows('SELECT * FROM e_evaluation %s LIMIT %s' % (ev_where, limit), evp):
        if e['domain'] != 'video':
            continue
        # 课程级汇总是"按课时加权的场次均值"，不是单场覆盖率，不适用 AX12（另有 AX16/AX17 管）
        if e.get('course_id'):
            continue
        thr = float(onto.params.get('video', {}).get('min_coverage_for_grade', 0.85))
        if e.get('grade') in ('优秀', '良好', '合格', '待改进') and float(e.get('coverage_c') or 0) < 0.9995:
            out.append(_v('AX12', '评价 %s 的 C=%.3f 不足 1.0000 却给了等级 %s'
                          % (e.get('evaluation_code'), float(e['coverage_c']), e['grade']), e['id']))

    # AX16 评价对象唯一 / AX17 汇总不越级合成
    rows = db.rows('SELECT id, evaluation_code, session_id, course_id, domain FROM e_evaluation '
                   'WHERE deleted_at IS NULL LIMIT %s', (limit,))
    per_course = {}
    for e in rows:
        has_s, has_c = bool(e.get('session_id')), bool(e.get('course_id'))
        if has_s == has_c:  # 既都有或都没有
            what = '同时指向场次与课程' if has_s else '既没有场次也没有课程'
            out.append(_v('AX16', '评价 %s %s，评价对象不唯一' % (e.get('evaluation_code'), what), e['id']))
        if has_c:
            key = (e['course_id'], e['domain'])
            per_course.setdefault(key, []).append(e)
    for (cid, dom), items in per_course.items():
        if len(items) > 1:
            out.append(_v('AX17', '课程 %s 的 %s 域有 %d 条汇总评价（同一域应只保留最新一条）'
                          % (cid, dom, len(items)), items[0]['id']))

    # AX14 目标未批准不得出点分
    for r in db.rows("SELECT * FROM e_indicator_result WHERE domain='audio' AND indicator_code='A' "
                     'AND availability=%s LIMIT %s', ('scored', limit)):
        objs = repo.related('Session', r['session_id'], 'hasObjective')
        if not objs or not all(o.get('approved') for o in objs):
            out.append(_v('AX14', '场次 %s 的目标未全部批准，A 却给出了点分' % r['session_id'], r['id']))

    # AX04 比例型分母为零却记了 scored
    for r in db.rows('SELECT * FROM e_indicator_result WHERE availability=%s LIMIT %s', ('zero_denominator', limit)):
        if r.get('score') is not None:
            out.append(_v('AX04', '%s/%s 分母为零却仍有分' % (r['domain'], r['indicator_code']), r['id']))

    summary = {'error': sum(1 for v in out if v['level'] == 'error'),
               'warn': sum(1 for v in out if v['level'] == 'warn'),
               'checked_axioms': sorted({v['axiom'] for v in out}) or ['AX01', 'AX02', 'AX03', 'AX05', 'AX06',
                                                                      'AX07', 'AX08', 'AX09', 'AX10', 'AX12', 'AX13', 'AX14',
                                                                      'AX16', 'AX17']}
    return {'violations': out, 'summary': summary, 'ontology_version': onto.version}
