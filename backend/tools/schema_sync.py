#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tools/schema_sync.py — 按本体建表/补列

    python backend/tools/schema_sync.py            # 补齐缺表缺列，只报告孤儿列
    python backend/tools/schema_sync.py --print    # 只打印 DDL，不执行
    python backend/tools/schema_sync.py --prune    # 删掉本体里已不存在的列（需二次确认）
    python backend/tools/schema_sync.py --reset    # 危险：删掉全部本体表后重建
"""
import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.path.dirname(HERE)
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)

import db  # noqa: E402
from ontology import ddl, loader  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--print', action='store_true')
    ap.add_argument('--reset', action='store_true')
    ap.add_argument('--prune', action='store_true', help='删除本体中已不存在的列')
    args = ap.parse_args()
    onto = loader.get()
    if args.print:
        for cid in onto.classes:
            print(ddl.create_sql(onto, cid), ';\n')
        return 0
    if args.reset:
        ans = os.environ.get('ONTO_RESET_CONFIRM')
        if ans != 'yes':
            print('重建会删除全部本体表数据。确认请设置 ONTO_RESET_CONFIRM=yes')
            return 2
        ddl.drop_all()
    if args.prune and os.environ.get('ONTO_PRUNE_CONFIRM') != 'yes':
        print('裁剪列会丢弃这些列里的数据。确认请设置 ONTO_PRUNE_CONFIRM=yes')
        return 2
    rep = ddl.sync(verbose=True, prune=args.prune)
    print(json.dumps({'created_tables': rep['created_tables'], 'added_columns': rep['added_columns'],
                      'dropped_columns': rep['dropped_columns'], 'classes': len(onto.classes)},
                     ensure_ascii=False, indent=1))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
