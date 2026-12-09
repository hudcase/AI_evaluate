#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""services.audio_auto — 把 B2/B4/B5 的规则基线判定写进评分明细

规范（修订版）把 B2/B4/B5 定为「可自动点分（规则基线）」，B3 的正式分仍必须由
目标听者给出、只允许带 `proxy=true` 的代理。所以这里的边界是：

- 自动**只写 GradeUnit**（`source=auto`），x 仍由 `calculators` 从明细汇总——
  不绕过任何一道汇总逻辑，人工随时可以改某一行再保存。
- **人工优先**：某项已经有 `source=manual` 的行，自动步骤直接跳过，绝不覆盖。
- **没有依据就留空**：样本不足、F0 轨迹不够、只有一份转写（B3）都返回空并写原因，
  不补零、不摊权。
"""
from indicators import auto_b, calculators
from services import audio_units

CODES = ('B2', 'B3', 'B4', 'B5')


def _rows(sid, code):
    return list(calculators.grade_units(sid, code, calculators.UNIT_KIND[code]))


def has_manual(sid, code):
    """老数据没有 source 字段（NULL），按人工处理——宁可保守，也不覆盖人手写的判定。"""
    for r in _rows(sid, code):
        if (r.get('source') or 'manual') != 'auto':
            return True
    return False


def run(sid, codes=CODES, actor='auto', force=False):
    items = []
    for code in codes:
        if has_manual(sid, code) and not force:
            items.append({'code': code, 'state': 'kept_manual', 'rows': len(_rows(sid, code)),
                          'detail': '已有 %d 行人工明细，保留人工判定（要覆盖请先清空该表）' % len(_rows(sid, code))})
            continue
        rows, reason = auto_b.compute(sid, code)
        if not rows:
            items.append({'code': code, 'state': 'empty', 'rows': 0, 'detail': reason})
            continue
        try:
            res = audio_units.save(sid, code, rows, actor, source='auto')
        except Exception as exc:            # 明细不自洽时宁可报错，也不留一个错分
            items.append({'code': code, 'state': 'rejected', 'rows': 0,
                          'detail': '明细校验未通过：%s' % str(exc)[:120]})
            continue
        view = (res.get('view') or {}).get('units', {}).get(code) or {}
        items.append({'code': code, 'state': 'auto', 'rows': res.get('count') or len(rows),
                      'x': view.get('x'), 'detail': reason})
    return {'session_id': sid, 'items': items,
            'auto_count': sum(1 for i in items if i['state'] == 'auto')}
