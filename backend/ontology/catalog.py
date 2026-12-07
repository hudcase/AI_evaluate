#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ontology.catalog — 表的「说明书」与「实际会执行的语句」

数据库页要回答两件事，且都必须由本体算出来，不能手写第二份：
  1. 这张表是什么、每列是什么（左表清单 / 右说明栏）；
  2. 系统按钮背后到底执行了什么语句（SQL 查看窗口，只读）。

所以这里既不给用户编辑 SQL 的入口，也不在前端拼 SQL —— 语句只有这一个来源。
"""
from ontology import loader

SYSTEM_COLUMNS = [
    ('id', '主键', 'VARCHAR(64)', '系统生成；同一类内唯一'),
    ('created_at', '创建时间', 'DATETIME', '落库时间，默认当前时刻'),
    ('updated_at', '更新时间', 'DATETIME', '每次修改自动刷新'),
    ('deleted_at', '软删时间', 'DATETIME', '非空即视为已删除；删除不物理抹除，留审计'),
]

EDGE_DOC = {
    'label': '关系边表（ABox）',
    'comment': '实例之间的关系边，与各表的外键列双写：外键列供 SQL 查询，边表供图遍历。'
               '由系统在增删关系时自动维护，不提供手工编辑。',
}


def class_of(table):
    onto = loader.get()
    for cid in onto.classes:
        if onto.table(cid) == table:
            return cid
    return None


def columns_of(cid):
    onto = loader.get()
    out = []
    for fid, f in onto.fields[cid].items():
        out.append({
            'column': onto.column(cid, fid), 'label': f.get('label') or fid, 'type': _type_text(f),
            'required': bool(f.get('required')), 'unique': bool(f.get('unique')),
            'managed': f.get('managed') == 'system', 'source': '字段',
            'comment': f.get('comment') or (('单位：%s' % f['unit']) if f.get('unit') else ''),
            'options': f.get('options'),
        })
    for col, rel, direction, other in onto.stored_relations(cid):
        meta = next((r for r in onto.relations if r['id'] == rel), {})
        other_label = onto.classes[other]['label']
        out.append({
            'column': col, 'label': _rel_label(meta, rel, other_label, direction), 'type': 'VARCHAR(64)',
            'required': False, 'unique': False, 'managed': False, 'source': '关系',
            'comment': '→ %s（%s，%s）' % (other_label, rel,
                                         '本类持有' if direction == 'domain'
                                         else '反向列：关系由 %s 定义' % other_label),
            'options': None,
        })
    for col, label, typ, note in SYSTEM_COLUMNS:
        out.append({'column': col, 'label': label, 'type': typ, 'required': col == 'id',
                    'unique': False, 'managed': True, 'source': '系统', 'comment': note,
                    'options': None})
    return out


def _rel_label(meta, rel, other_label, direction):
    """反向列不能用关系名当列名：hasSession 的 label 是「开设场次」，
    落到 Session.course_id 上应读作「所属培训课程」，否则一眼看反。"""
    if direction == 'domain':
        return meta.get('label') or rel
    return '所属' + other_label


def _type_text(f):
    t = f.get('type', 'string')
    if t == 'string':
        return 'VARCHAR(%s)' % (f.get('max') or 255)
    return {'text': 'TEXT', 'int': 'INT', 'float': 'DOUBLE', 'bool': 'TINYINT(1)',
            'date': 'DATE', 'datetime': 'DATETIME', 'enum': 'VARCHAR(64)',
            'json': 'JSON'}.get(t, t)


def table_doc(table):
    onto = loader.get()
    cid = class_of(table)
    if not table or not (cid or table == 'abox_edge'):
        return None
    if table == 'abox_edge':
        return {
            'table': table, 'class': None, 'label': EDGE_DOC['label'], 'comment': EDGE_DOC['comment'],
            'columns': [
                {'column': 'id', 'label': '自增主键', 'type': 'BIGINT', 'required': True, 'unique': False,
                 'managed': True, 'source': '系统', 'comment': '仅边表有；其余表的主键是字符串 id'},
                {'column': 'subject_class', 'label': '主体类', 'type': 'VARCHAR(64)', 'required': True,
                 'unique': False, 'managed': False, 'source': '关系', 'comment': '关系定义域'},
                {'column': 'subject_id', 'label': '主体实例', 'type': 'VARCHAR(64)', 'required': True,
                 'unique': False, 'managed': False, 'source': '关系', 'comment': ''},
                {'column': 'predicate', 'label': '关系名', 'type': 'VARCHAR(64)', 'required': True,
                 'unique': False, 'managed': False, 'source': '关系', 'comment': '本体 relations[].id'},
                {'column': 'object_class', 'label': '客体类', 'type': 'VARCHAR(64)', 'required': True,
                 'unique': False, 'managed': False, 'source': '关系', 'comment': '关系值域'},
                {'column': 'object_id', 'label': '客体实例', 'type': 'VARCHAR(64)', 'required': True,
                 'unique': False, 'managed': False, 'source': '关系', 'comment': ''},
                {'column': 'ord', 'label': '顺序', 'type': 'INT', 'required': False, 'unique': False,
                 'managed': True, 'source': '系统', 'comment': '同名的多值关系排序'},
                {'column': 'created_at', 'label': '创建时间', 'type': 'DATETIME', 'required': False,
                 'unique': False, 'managed': True, 'source': '系统', 'comment': ''},
            ],
            'relations': [], 'editable': False, 'deletable': False,
            'notes': ['这张表不是本体里的类，是关系的落地点，所以只能看不能改。',
                      '想知道某条边属于哪个关系，看 predicate 列（值等于本体 relations[].id）。'],
        }
    cls = onto.classes[cid]
    notes = []
    rels = []
    for col, rel, direction, other in onto.stored_relations(cid):
        meta = next((r for r in onto.relations if r['id'] == rel), {})
        rels.append({'column': col, 'relation': rel, 'direction': direction, 'other': other,
                     'other_label': onto.classes[other]['label'],
                     'cardinality': meta.get('cardinality'),
                     'label': _rel_label(meta, rel, onto.classes[other]['label'], direction),
                     'comment': meta.get('comment') or ''})
    if rels:
        notes.append('关系列是本体的落地点：%s 读作「%s」。' % (
            rels[0]['column'], '、'.join(r['label'] for r in rels)))
    managed = [c['label'] for c in columns_of(cid) if c.get('managed') and c['source'] == '字段']
    if managed:
        notes.append('系统托管列：%s — 用户在界面上不能改，值由系统生成或按实际情况推导。' % '、'.join(managed))
    notes.append('删除是软删（写 deleted_at），行不会消失；审计事件在 e_audit_event。')
    return {'table': table, 'class': cid, 'label': cls.get('label') or cid,
            'comment': cls.get('comment') or '', 'columns': columns_of(cid),
            'relations': rels, 'editable': True, 'deletable': True, 'notes': notes}


def statements(table, limit=50, offset=0):
    """系统按钮实际会执行的语句（只用于展示）。参数以 %s 占位。"""
    doc = table_doc(table)
    if not doc:
        return None
    t = '`%s`' % table
    out = {'list': 'SELECT * FROM %s ORDER BY `created_at` DESC LIMIT %d OFFSET %d;' % (t, int(limit), int(offset))}
    if not doc['editable']:
        out['note'] = '边表由系统维护：增删关系时自动写入，没有手工增删改语句。'
        return out
    cid = doc['class']
    onto = loader.get()
    write_fields = [onto.column(cid, fid) for fid, f in onto.fields[cid].items()
                    if f.get('managed') != 'system']
    cols = '`%s`' % '`, `'.join(['id'] + write_fields)
    out['insert'] = 'INSERT INTO %s (%s) VALUES (%s);' % (
        t, cols, ', '.join(['%s'] * (len(write_fields) + 1)))
    sets = ', '.join('`%s` = %%s' % c for c in write_fields)
    out['update'] = 'UPDATE %s SET %s WHERE `id` = %%s;' % (t, sets or '`updated_at` = NOW()')
    out['row'] = 'SELECT * FROM %s WHERE `id` = %%s;' % t
    out['delete'] = 'UPDATE %s SET `deleted_at` = NOW() WHERE `id` = %%s;' % t
    if any(f.get('managed') == 'system' for f in onto.fields[cid].values()):
        out['note'] = '系统托管字段不出现在 INSERT / UPDATE 里：它们的值由服务端写。'
    return out
