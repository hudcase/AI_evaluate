#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""state — 「状态」不让人填，由事实推出来

Course.status 与 Session.state 在本体里标了 `managed: system`：
提交里带了也不采纳（repo._validate 直接跳过），值统一由这里按证据链算一遍回写。
好处是状态永远和数据一致——不会出现「界面显示已评价、库里一条评价都没有」这种自欺。

推导口径（写死在此处，docs/04 有同一份）：

  Session.state
    已归档 ← 两域评价都已发布 + 复核无分歧 + 开课日期已过
    已复核 ← 两域评价都已发布 + 有复核任务 + 无「分歧」
    已评价 ← 已有评价（草稿也算：界面上既然显示了 W/P，状态就不能还写「待评价」）
    预处理中 ← 有排队/运行中的预处理作业
    待评价 ← 有媒资且预处理作业都已结束（完成/跳过）
    已建档 ← 有媒资或有教学目标，但还没走完预处理
    草稿   ← 其它（刚建、什么都没挂）

  Course.status
    启用 ← 没有场次，或还有未归档场次
    停用 ← 场次全部归档
"""
import time

import db
import repo
from ontology import loader

SESSION_ORDER = ['草稿', '已建档', '预处理中', '待评价', '已评价', '已复核', '已归档']


def _t(cid):
    return db.quote_ident(loader.get().table(cid))


def session_facts():
    """一次算完所有场次的原始事实：{sid: row}"""
    sql = """
      SELECT s.id, s.state AS cur, s.session_date,
        (SELECT COUNT(*) FROM %(asset)s a WHERE a.session_id=s.id AND a.deleted_at IS NULL) AS assets,
        (SELECT COUNT(*) FROM %(obj)s o WHERE o.session_id=s.id AND o.deleted_at IS NULL) AS objectives,
        (SELECT COUNT(*) FROM %(job)s j JOIN %(asset)s a2 ON j.media_asset_id=a2.id
           WHERE a2.session_id=s.id AND j.state IN ('排队','运行')) AS running,
        (SELECT COUNT(*) FROM %(job)s j2 JOIN %(asset)s a3 ON j2.media_asset_id=a3.id
           WHERE a3.session_id=s.id AND j2.state IN ('完成','跳过')) AS done,
        (SELECT COUNT(*) FROM %(ev)s e WHERE e.session_id=s.id AND e.status='已发布' AND e.deleted_at IS NULL) AS published,
        (SELECT COUNT(*) FROM %(ev)s e0 WHERE e0.session_id=s.id AND e0.deleted_at IS NULL) AS evaluated,
        (SELECT COUNT(*) FROM %(rev)s r WHERE r.session_id=s.id AND r.deleted_at IS NULL) AS reviews,
        (SELECT COUNT(*) FROM %(rev)s r2 WHERE r2.session_id=s.id AND r2.verdict='分歧' AND r2.deleted_at IS NULL) AS disputes
      FROM %(sess)s s WHERE s.deleted_at IS NULL
    """ % {'asset': _t('MediaAsset'), 'obj': _t('Objective'), 'job': _t('IngestJob'),
           'ev': _t('Evaluation'), 'rev': _t('ReviewTask'), 'sess': _t('Session')}
    return {r['id']: r for r in db.rows(sql)}


def derive(row, today=None):
    published = int(row['published'] or 0)
    evaluated = int(row.get('evaluated') or 0)
    reviews = int(row['reviews'] or 0)
    disputes = int(row['disputes'] or 0)
    if published >= 2 and reviews and not disputes:
        date = str(row.get('session_date') or '')[:10]
        return '已归档' if (today and date and date < today) else '已复核'
    if evaluated:
        return '已评价'
    if int(row['running'] or 0):
        return '预处理中'
    if int(row['assets'] or 0) and int(row['done'] or 0):
        return '待评价'
    if int(row['assets'] or 0) or int(row['objectives'] or 0):
        return '已建档'
    return '草稿'


def refresh_sessions(write=True):
    """重算并回写场次状态，返回 {sid: state}（只写变化的行）。"""
    today = time.strftime('%Y-%m-%d')
    out = {}
    for sid, row in session_facts().items():
        want = derive(row, today)
        out[sid] = want
        if write and want != row['cur']:
            db.execute('UPDATE %s SET state=%%s WHERE id=%%s' % _t('Session'), (want, sid))
            repo.audit('system', 'state.auto', 'Session', sid, {'from': row['cur'], 'to': want})
    return out


def refresh_courses(write=True):
    """课程状态：还有未归档场次就是启用，全归档则停用。"""
    sql = """
      SELECT c.id, c.status AS cur,
        (SELECT COUNT(*) FROM %(sess)s s WHERE s.course_id=c.id AND s.deleted_at IS NULL) AS n_sessions,
        (SELECT COUNT(*) FROM %(sess)s s2 WHERE s2.course_id=c.id AND s2.deleted_at IS NULL
           AND s2.state<>'已归档') AS open_sessions
      FROM %(course)s c WHERE c.deleted_at IS NULL
    """ % {'sess': _t('Session'), 'course': _t('Course')}
    out = {}
    for r in db.rows(sql):
        want = '启用' if (int(r['n_sessions'] or 0) == 0 or int(r['open_sessions'] or 0) > 0) else '停用'
        out[r['id']] = want
        if write and want != r['cur']:
            db.execute('UPDATE %s SET status=%%s WHERE id=%%s' % _t('Course'), (want, r['id']))
            repo.audit('system', 'state.auto', 'Course', r['id'], {'from': r['cur'], 'to': want})
    return out


def summary():
    s = refresh_sessions(False)
    c = refresh_courses(False)
    return {'sessions': s, 'courses': c}


def refresh_all(write=True):
    """读接口前调一次：展示出来的状态必须是事实算出来的，不是上次谁点的。"""
    s = refresh_sessions(write)
    c = refresh_courses(write)
    return {'sessions': len(s), 'courses': len(c), 'written': bool(write),
            'by_state': _tally(s.values())}


def _tally(values):
    out = {}
    for v in values:
        out[v] = out.get(v, 0) + 1
    return out
