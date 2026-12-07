#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""repo — 本体驱动的通用 ABox 仓储

一个类对应一张表，字段对应列，关系既落列又落边表：
  * 落列 → 查询与列表快、可加索引；
  * 落边表 abox_edge → 可做图遍历与「这个概念和谁有关」的语义浏览。

因此**新增一个概念不需要写新的 CRUD**：本体里加一个 class，表自动建出来，
前端表单自动长出来，增删查改直接可用。这是本项目用本体建模的主要收益之一。
"""
import json
import time
import uuid

import db
from errors import AppError, bad_request, not_found
from ontology import loader

SYSTEM_FIELDS = {'id', 'created_at', 'updated_at', 'deleted_at'}


def new_id(prefix=''):
    return (prefix + uuid.uuid4().hex)[:64]


def is_managed(f):
    """字段标了 managed=system：值由系统写，提交里带了也不采纳。"""
    return f.get('managed') == 'system'


def next_code(cid, fid):
    """按 <prefix>-<YYYY>-<NNNN> 生成下一个编号。

    查占用时**必须连同软删行一起查**：唯一索引不认 deleted_at，
    复用已删行的编号会撞 409（踩过：媒资删除后重传同一编号）。
    """
    onto = loader.get()
    f = onto.fields[cid][fid]
    col = db.quote_ident(onto.column(cid, fid))
    table = db.quote_ident(onto.table(cid))
    head = '%s-%s-' % (f.get('prefix') or 'NO', time.strftime('%Y'))
    seq = 0
    for r in db.rows('SELECT %s AS c FROM %s WHERE %s LIKE %%s' % (col, table, col), (head + '%',)):
        tail = str(r.get('c') or '')[len(head):]
        if tail.isdigit():
            seq = max(seq, int(tail))
    return '%s%04d' % (head, seq + 1)


def _coerce(f, value):
    if value is None:
        return None
    t = f.get('type', 'string')
    try:
        if t == 'bool':
            if isinstance(value, str):
                return 1 if value.lower() in ('1', 'true', 'yes', 'on') else 0
            return 1 if value else 0
        if t == 'int':
            return int(value)
        if t == 'float':
            return float(value)
        if t == 'json':
            return json.dumps(value, ensure_ascii=False)
        return str(value)
    except (TypeError, ValueError):
        raise AppError('VALIDATION_ERROR', '字段 %s 的值 %r 无法转换为 %s' % (f.get('label', f['id']), value, t), 422)


def _validate(onto, cid, data, partial=False):
    cls = onto.class_or_fail(cid)
    fields = onto.fields[cid]
    out, problems = {}, []
    for fid, f in fields.items():
        if is_managed(f):
            # 系统托管字段（编号 / 状态）不接受外部赋值，也不参与必填判定
            continue
        if fid in data:
            v = _coerce(f, data[fid])
            if f.get('type') == 'enum' and v not in (None, '') and v not in (f.get('options') or []):
                problems.append('%s 只能是 %s' % (f.get('label', fid), ' / '.join(f.get('options') or [])))
                continue
            if f.get('type') == 'string' and v and f.get('max') and len(v) > int(f['max']):
                problems.append('%s 超过长度上限 %s' % (f.get('label', fid), f['max']))
                continue
            out[fid] = v
        elif not partial and f.get('required') and f.get('default') is None:
            problems.append('缺少必填字段：%s' % f.get('label', fid))
    for k, v in data.items():
        if k in fields or k in SYSTEM_FIELDS:
            continue
        if k in onto.columns.get(cid, {}) or any(r['relation'] == k for r in onto.store if r['table_class'] == cid):
            continue
        problems.append('未知字段 %s' % k)
    if problems:
        raise AppError('VALIDATION_ERROR', '；'.join(problems), 422, problems)
    return out


def _relations_from_data(onto, cid, data):
    """从提交里抽出关系赋值，返回 [(column, relation, direction, other_class, value)]"""
    out = []
    for col, rel, direction, other in onto.stored_relations(cid):
        rel_meta = next(r for r in onto.relations if r['id'] == rel)
        if rel in data:
            out.append((col, rel, direction, other, data[rel], rel_meta))
        elif col in data:
            out.append((col, rel, direction, other, data[col], rel_meta))
    return out


def _duplicate_hint(exc):
    s = str(exc)
    import re as _re
    m = _re.search(r"for key '([^']+)'", s)
    if not m:
        return ''
    key = m.group(1).split('.')[-1]
    return key.replace('uk_', '')


def audit(actor, action, target_class=None, target_id=None, detail=None):
    db.execute(
        'INSERT INTO e_audit_event (id, actor, action, target_class, target_id, detail) VALUES (%s,%s,%s,%s,%s,%s)',
        (new_id(), actor or 'local', action, target_class, target_id,
         json.dumps(detail or {}, ensure_ascii=False)),
    )


# ---------------- 写 ----------------
def create(cid, data, actor=None):
    onto = loader.get()
    onto.class_or_fail(cid)
    values = _validate(onto, cid, data, partial=False)
    # 系统生成的编号（如课程 KC-2026-0001）：调用方无需、也无法指定
    for fid, f in onto.fields[cid].items():
        if f.get('generated') == 'code' and not values.get(fid):
            values[fid] = next_code(cid, fid)
    rels = _relations_from_data(onto, cid, data)
    rid = data.get('id') or new_id()
    cols = ['id'] + [onto.column(cid, k) for k in values]
    params = [rid] + list(values.values())
    for col, rel, direction, other, val, meta in rels:
        if direction == 'domain':
            if not val:
                raise AppError('VALIDATION_ERROR', '关系 %s 需要目标对象（cardinality=%s）' % (meta['label'], meta['cardinality']), 422)
        cols.append(col)
        params.append(val if val else None)
    sql = 'INSERT INTO %s (%s) VALUES (%s)' % (
        db.quote_ident(onto.table(cid)), ', '.join(db.quote_ident(c) for c in cols),
        ', '.join(['%s'] * len(cols)))
    try:
        db.execute(sql, params)
    except Exception as exc:
        if 'Duplicate entry' in str(exc):
            field = _duplicate_hint(exc)
            raise AppError('CONFLICT', '%s 已存在（唯一键冲突%s）；如需重建请先恢复或改用新编号'
                           % (onto.classes[cid]['label'], ('：' + field) if field else ''), 409)
        raise
    for col, rel, direction, other, val, meta in rels:
        if not val:
            continue
        if direction == 'domain':
            _edge(cid, rid, rel, other, val)
        else:
            _edge(other, val, rel, cid, rid)
    audit(actor, 'create', cid, rid, {'fields': list(values.keys())})
    return get(cid, rid)


def update(cid, rid, data, actor=None):
    onto = loader.get()
    onto.class_or_fail(cid)
    cur = get(cid, rid)
    if not cur:
        raise not_found('对象不存在：%s/%s' % (cid, rid))
    values = _validate(onto, cid, data, partial=True)
    rels = _relations_from_data(onto, cid, data)
    sets, params = [], []
    for k, v in values.items():
        sets.append('%s = %%s' % db.quote_ident(onto.column(cid, k)))
        params.append(v)
    for col, rel, direction, other, val, meta in rels:
        sets.append('%s = %%s' % db.quote_ident(col))
        params.append(val if val else None)
    if not sets:
        return cur
    params.append(rid)
    db.execute('UPDATE %s SET %s WHERE id = %%s' % (db.quote_ident(onto.table(cid)), ', '.join(sets)), params)
    for col, rel, direction, other, val, meta in rels:
        if direction == 'domain':
            db.execute('DELETE FROM abox_edge WHERE subject_class=%s AND subject_id=%s AND predicate=%s', (cid, rid, rel))
            if val:
                _edge(cid, rid, rel, other, val)
        else:
            db.execute('DELETE FROM abox_edge WHERE object_class=%s AND object_id=%s AND predicate=%s', (cid, rid, rel))
            if val:
                _edge(other, val, rel, cid, rid)
    audit(actor, 'update', cid, rid, {'fields': list(values.keys())})
    return get(cid, rid)


def delete(cid, rid, actor=None, hard=False):
    onto = loader.get()
    cur = get(cid, rid)
    if not cur:
        raise not_found('对象不存在：%s/%s' % (cid, rid))
    if cid == 'MediaAsset' and cur.get('origin') == 'in_place':
        # AX15：就地登记的原片只解除登记，不动文件
        db.execute('UPDATE %s SET deleted_at=NOW() WHERE id=%%s' % db.quote_ident(onto.table(cid)), (rid,))
        audit(actor, 'deregister', cid, rid, {'file_kept': cur.get('path'), 'axiom': 'AX15'})
        return {'deregistered': True, 'file_removed': False}
    if hard:
        db.execute('DELETE FROM %s WHERE id=%%s' % db.quote_ident(onto.table(cid)), (rid,))
    else:
        db.execute('UPDATE %s SET deleted_at=NOW() WHERE id=%%s' % db.quote_ident(onto.table(cid)), (rid,))
    db.execute('DELETE FROM abox_edge WHERE (subject_class=%s AND subject_id=%s) OR (object_class=%s AND object_id=%s)',
               (cid, rid, cid, rid))
    audit(actor, 'delete', cid, rid, {'hard': hard})
    return {'deleted': True, 'hard': hard}


def _edge(subject_cls, subject_id, predicate, object_cls, object_id, ordv=0):
    db.execute(
        'INSERT IGNORE INTO abox_edge (subject_class, subject_id, predicate, object_class, object_id, ord) '
        'VALUES (%s,%s,%s,%s,%s,%s)',
        (subject_cls, subject_id, predicate, object_cls, object_id, ordv))


def link(subject_cls, subject_id, predicate, object_id, actor=None):
    onto = loader.get()
    rel = next((r for r in onto.relations if r['id'] == predicate), None)
    if not rel:
        raise bad_request('本体中没有关系 %s' % predicate)
    if rel['domain'] != subject_cls:
        raise bad_request('关系 %s 的定义域是 %s，不能从 %s 出发' % (predicate, rel['domain'], subject_cls))
    _edge(subject_cls, subject_id, predicate, rel['range'], object_id)
    audit(actor, 'link', subject_cls, subject_id, {'predicate': predicate, 'object': object_id})
    return {'linked': True}


# ---------------- 读 ----------------
def get(cid, rid, include_deleted=False):
    onto = loader.get()
    onto.class_or_fail(cid)
    sql = 'SELECT * FROM %s WHERE id=%%s' % db.quote_ident(onto.table(cid))
    if not include_deleted:
        sql += ' AND deleted_at IS NULL'
    return db.one(sql, (rid,))


def get_by(cid, field, value):
    onto = loader.get()
    col = onto.column(cid, field)
    return db.one('SELECT * FROM %s WHERE %s=%%s AND deleted_at IS NULL' %
                  (db.quote_ident(onto.table(cid)), db.quote_ident(col)), (value,))


def build_filters(cid, filters):
    onto = loader.get()
    fields = onto.fields[cid]
    rel_cols = {c: (r, d, o) for c, r, d, o in onto.stored_relations(cid)}
    where, params = [], []
    for k, v in (filters or {}).items():
        if v in (None, ''):
            continue
        if k in fields:
            where.append('%s = %%s' % db.quote_ident(onto.column(cid, k)))
            params.append(_coerce(fields[k], v))
        elif k in rel_cols:
            where.append('%s = %%s' % db.quote_ident(k))
            params.append(v)
        elif k == 'q':
            text_cols = [onto.column(cid, f) for f, m in fields.items() if m.get('type') in ('string', 'text')]
            if text_cols:
                where.append('(' + ' OR '.join('%s LIKE %%s' % db.quote_ident(c) for c in text_cols) + ')')
                params.extend(['%%%s%%' % v] * len(text_cols))
        else:
            raise bad_request('不支持按 %s 过滤 %s' % (k, cid))
    return where, params


def list_(cid, filters=None, order=None, limit=50, offset=0, include_deleted=False):
    onto = loader.get()
    onto.class_or_fail(cid)
    where, params = build_filters(cid, filters)
    if not include_deleted:
        where.append('deleted_at IS NULL')
    sql = 'SELECT * FROM %s' % db.quote_ident(onto.table(cid))
    if where:
        sql += ' WHERE ' + ' AND '.join(where)
    sql += ' ORDER BY ' + (order or 'created_at DESC')
    sql += ' LIMIT %s OFFSET %s'
    params = list(params) + [int(limit), int(offset)]
    return db.rows(sql, params)


def count(cid, filters=None):
    onto = loader.get()
    where, params = build_filters(cid, filters)
    where.append('deleted_at IS NULL')
    return int(db.scalar('SELECT COUNT(*) AS n FROM %s WHERE %s' %
                         (db.quote_ident(onto.table(cid)), ' AND '.join(where)), params) or 0)


def related(cid, rid, predicate):
    """沿关系取对端对象。自动处理方向。"""
    onto = loader.get()
    rel = next((r for r in onto.relations if r['id'] == predicate), None)
    if not rel:
        raise bad_request('本体中没有关系 %s' % predicate)
    out = []
    if rel['domain'] == cid:
        ids = [e['object_id'] for e in db.rows(
            'SELECT object_id FROM abox_edge WHERE subject_class=%s AND subject_id=%s AND predicate=%s ORDER BY ord, id',
            (cid, rid, predicate))]
        for i in ids:
            o = get(rel['range'], i)
            if o:
                out.append(o)
    else:
        ids = [e['subject_id'] for e in db.rows(
            'SELECT subject_id FROM abox_edge WHERE object_class=%s AND object_id=%s AND predicate=%s ORDER BY ord, id',
            (cid, rid, predicate))]
        for i in ids:
            o = get(rel['domain'], i)
            if o:
                out.append(o)
    return out


def related_ids(cid, rid, predicate):
    return [o['id'] for o in related(cid, rid, predicate)]


def graph(cid, rid, depth=1, limit=40):
    """一跳/两跳子图，给「本体浏览」用。"""
    onto = loader.get()
    seen = {('%s:%s' % (cid, rid))}
    nodes = [{'key': '%s:%s' % (cid, rid), 'class': cid, 'label': onto.classes[cid]['label'], 'data': get(cid, rid)}]
    edges = []
    frontier = [(cid, rid)]
    for _ in range(max(1, int(depth))):
        nxt = []
        for c, i in frontier:
            for col, rel, direction, other in onto.stored_relations(c):
                if direction == 'domain':
                    val = (get(c, i) or {}).get(col)
                    if val:
                        key = '%s:%s' % (other, val)
                        if key not in seen:
                            seen.add(key)
                            nodes.append({'key': key, 'class': other, 'label': onto.classes[other]['label'], 'data': get(other, val)})
                            nxt.append((other, val))
                        edges.append({'from': '%s:%s' % (c, i), 'predicate': rel, 'to': key})
                else:
                    for e in db.rows('SELECT subject_id FROM abox_edge WHERE object_class=%s AND object_id=%s AND predicate=%s LIMIT %s',
                                     (c, i, rel, limit)):
                        key = '%s:%s' % (other, e['subject_id'])
                        if key not in seen:
                            seen.add(key)
                            nodes.append({'key': key, 'class': other, 'label': onto.classes[other]['label'], 'data': get(other, e['subject_id'])})
                            nxt.append((other, e['subject_id']))
                        edges.append({'from': key, 'predicate': rel, 'to': '%s:%s' % (c, i)})
        frontier = nxt
        if not frontier:
            break
    return {'nodes': nodes, 'edges': edges}
