#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tools/seed_demo.py — 生成演示数据并与四份文件的算例对账

    python backend/tools/seed_demo.py              # 首次装载
    python backend/tools/seed_demo.py --reset      # 清空后重建
    python backend/tools/seed_demo.py --check      # 只做算例对账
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
from services import seed  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--reset', action='store_true')
    ap.add_argument('--check', action='store_true')
    ap.add_argument('--no-media', action='store_true')
    ap.add_argument('--sid', default=None)
    args = ap.parse_args()
    try:
        if args.check:
            print(json.dumps(seed.check(args.sid), ensure_ascii=False, indent=1))
            return 0
        res = seed.run(reset=args.reset, make_media=not args.no_media)
        print(json.dumps(res, ensure_ascii=False, indent=1))
        if not res.get('skipped'):
            print('\n--- 算例对账（系统输出 vs 规范算例）---')
            print(json.dumps(seed.check(), ensure_ascii=False, indent=1))
        return 0
    finally:
        db.close()


if __name__ == '__main__':
    raise SystemExit(main())
