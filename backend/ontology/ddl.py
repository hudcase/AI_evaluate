#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ontology.ddl — 由本体生成物理表

这是「本体驱动数据建模」的落点：类 → 表，字段 → 列，关系 → 外键式列。
改本体后重新执行 `python backend/tools/schema_sync.py` 即可增量补列，
业务代码一行不用动。已有的列不会被删除或改类型（只加不减，避免误伤数据）。
"""
import db
from ontology import loader

TYPE_MAP = {
    'string': 'VARCHAR(255)',
    'text': 'TEXT',
    'int': 'INT',
    'float': 'DOUBLE',
    'bool': 'TINYINT(1)',
    'date': 'DATE',
    'datetime': 'DATETIME',
    'enum': 'VARCHAR(64)',
    'json': 'JSON',
}


def column_def(onto, cid, f):
    col = onto.column(cid, f['id'])
    t = f.get('type', 'string')
    if t == 'string':
        t = 'VARCHAR(%d)' % int(f.get('max') or 255)
    else:
        t = TYPE_MAP.get(t, 'VARCHAR(255)')
    parts = [db.quote_ident(col), t]
    if f.get('required'):
        parts.append('NOT NULL')
    if f.get('default') is not None and t not in ('TEXT', 'JSON'):
        d = f['default']
        if isinstance(d, bool):
            d = 1 if d else 0
        if isinstance(d, (int, float)):
            parts.append('DEFAULT %s' % d)
        else:
            parts.append("DEFAULT '%s'" % str(d).replace("'", "''"))
    return ' '.join(parts)


def create_sql(onto, cid):
    c = onto.class_or_fail(cid)
    t = onto.table(cid)
    cols = [
        '`id` VARCHAR(64) NOT NULL',
        '`created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP',
        '`updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP',
        '`deleted_at` DATETIME NULL',
    ]
    for f in c.get('fields', []):
        cols.append(column_def(onto, cid, f))
    for col, rel, direction, other in onto.stored_relations(cid):
        cols.append('%s VARCHAR(64) NULL' % db.quote_ident(col))
    keys = ['PRIMARY KEY (`id`)', 'KEY `ix_created` (`created_at`)']
    for f in c.get('fields', []):
        if f.get('unique'):
            kcol = onto.column(cid, f['id'])
            keys.append('UNIQUE KEY `uk_%s` (%s)' % (kcol, db.quote_ident(kcol)))
    for col, rel, direction, other in onto.stored_relations(cid):
        keys.append('KEY `ix_%s` (%s)' % (col, db.quote_ident(col)))
    return 'CREATE TABLE IF NOT EXISTS %s (\n  %s\n) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci' % (
        db.quote_ident(t), ',\n  '.join(cols + keys))


def existing_tables():
    rows = db.rows('SHOW TABLES')
    out = set()
    for r in rows:
        for v in r.values():
            out.add(v)
    return out


def existing_columns(table):
    rows = db.rows('SHOW COLUMNS FROM %s' % db.quote_ident(table))
    return {r['Field'] for r in rows}


PROTECTED = ('id', 'created_at', 'updated_at', 'deleted_at')


def declared_columns(onto, cid):
    """本体声明了的列：字段 + 关系列 + 四个系统列。"""
    cols = {onto.column(cid, f) for f in onto.fields[cid]}
    cols |= {c for c, rel, direction, other in onto.stored_relations(cid)}
    return cols | set(PROTECTED)


def orphan_columns(onto, cid):
    """库里还在、本体里已经删掉的列。本体是唯一权威，这些列属于漂移。"""
    t = onto.table(cid)
    return sorted(existing_columns(t) - declared_columns(onto, cid))


def sync(verbose=False, prune=False):
    """建缺失的表与列。返回报告。

    prune=True 时**删除本体里已不存在的列**（字段被删掉后，只加不减会留下死列）。
    这是危险动作，只在显式传参时执行，且默认不删任何带数据的东西——
    调用方（schema_sync.py --prune）要求二次确认。
    """
    onto = loader.get()
    have = existing_tables()
    report = {'created_tables': [], 'added_columns': [], 'dropped_columns': [], 'statements': []}
    for cid in onto.classes:
        t = onto.table(cid)
        stmt = create_sql(onto, cid)
        if t not in have:
            report['statements'].append(stmt)
            db.execute(stmt)
            report['created_tables'].append(t)
            if verbose:
                print('  + 表 %s' % t)
        else:
            cols = existing_columns(t)
            for f in onto.classes[cid].get('fields', []):
                col = onto.column(cid, f['id'])
                if col not in cols:
                    sql = 'ALTER TABLE %s ADD COLUMN %s' % (db.quote_ident(t), column_def(onto, cid, f))
                    report['statements'].append(sql)
                    db.execute(sql)
                    report['added_columns'].append('%s.%s' % (t, col))
                    if verbose:
                        print('  + 列 %s.%s' % (t, col))
            for col, rel, direction, other in onto.stored_relations(cid):
                if col not in cols:
                    sql = 'ALTER TABLE %s ADD COLUMN %s VARCHAR(64) NULL' % (db.quote_ident(t), db.quote_ident(col))
                    report['statements'].append(sql)
                    db.execute(sql)
                    report['added_columns'].append('%s.%s' % (t, col))
                    if verbose:
                        print('  + 关系列 %s.%s' % (t, col))
            for col in orphan_columns(onto, cid):
                report['dropped_columns'].append('%s.%s' % (t, col))
                if prune:
                    sql = 'ALTER TABLE %s DROP COLUMN %s' % (db.quote_ident(t), db.quote_ident(col))
                    report['statements'].append(sql)
                    db.execute(sql)
                    if verbose:
                        print('  - 列 %s.%s（本体已删除）' % (t, col))
                elif verbose:
                    print('  ! 孤儿列 %s.%s（加 --prune 才删）' % (t, col))

    # 边表：图遍历用，与关系列双写，保证「表里能查、图里能走」
    report['statements'].append(
        'CREATE TABLE IF NOT EXISTS abox_edge ('
        '`id` BIGINT NOT NULL AUTO_INCREMENT,'
        '`subject_class` VARCHAR(64) NOT NULL, `subject_id` VARCHAR(64) NOT NULL,'
        '`predicate` VARCHAR(64) NOT NULL,'
        '`object_class` VARCHAR(64) NOT NULL, `object_id` VARCHAR(64) NOT NULL,'
        '`ord` INT NOT NULL DEFAULT 0,'
        '`created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,'
        'PRIMARY KEY (`id`),'
        'UNIQUE KEY `uk_edge` (`subject_class`,`subject_id`,`predicate`,`object_class`,`object_id`),'
        'KEY `ix_so` (`subject_class`,`subject_id`,`predicate`),'
        'KEY `ix_os` (`object_class`,`object_id`,`predicate`)'
        ') ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci'
    )
    db.execute(report['statements'][-1])
    return report


def drop_all():
    onto = loader.get()
    for cid in onto.classes:
        db.execute('DROP TABLE IF EXISTS %s' % db.quote_ident(onto.table(cid)))
    db.execute('DROP TABLE IF EXISTS abox_edge')
