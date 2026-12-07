#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""indicators.families — 折分函数族

四份文件一共用到五类折分，这里逐一实现，参数全部来自本体，代码里不出现任何
业务阈值。新增指标只要在本体里挑一个 type 并给参数，不需要改这里。

  区间型 interval     视频：x∈[a,b]→100，两侧 75，越界 40，边界 ±5% 线性过渡
  单调型 monotonic    视频/音频：S=max(floor, 100·min(1, x/x*))
  反向型 reverse      视频：x≤full→100，x≥low→40，其间线性
  常模反向 reverse_norm  以同课型分位数 P25/P75 或 P50/P90 作两点
  分级 discrete       按 ≥ 阈值的档位取分
  梯形 trapezoid      音频 B1：四折点 a<b≤c<d
  恒等 identity       子变量本身已是 [0,1]，直接参与线性合成
  比例 ratio          x=分子/分母
"""
import math

from errors import AppError


def _clamp(v, lo=0.0, hi=100.0):
    return max(lo, min(hi, v))


def interval(x, s):
    """区间型折分（视频计分引擎）。"""
    L = float(s['L']); a = float(s['a']); b = float(s['b']); U = float(s['U'])
    band = float(s.get('band', 0.05))
    h0 = band * (b - a) / 2.0 if b > a else 0.0
    pts = []
    if a > L:
        h = min(h0, 0.45 * (a - L))
        pts += [(L - h, 40.0), (L + h, 75.0)]
        h2 = min(h0, 0.45 * (b - a))
        pts += [(a - h2 if a - h2 > L + h else a, 75.0), (a + h2, 100.0)]
    else:
        pts += [(a, 100.0)]
    if U > b:
        h3 = min(h0, 0.45 * (b - a))
        pts += [(b - h3, 100.0), (b + h3, 75.0)]
        h4 = min(h0, 0.45 * (U - b))
        pts += [(U - h4 if U - h4 > b + h3 else U, 75.0), (U + h4, 40.0)]
    else:
        pts += [(b, 100.0)]
    pts.sort(key=lambda p: p[0])
    clean = []
    for px, py in pts:
        if clean and px <= clean[-1][0] + 1e-12:
            clean[-1] = (clean[-1][0], py)
        else:
            clean.append((px, py))
    if x <= clean[0][0]:
        score = clean[0][1]
    elif x >= clean[-1][0]:
        score = clean[-1][1]
    else:
        score = clean[-1][1]
        for i in range(1, len(clean)):
            x0, y0 = clean[i - 1]
            x1, y1 = clean[i]
            if x <= x1:
                score = y0 if x1 == x0 else y0 + (y1 - y0) * (x - x0) / (x1 - x0)
                break
    return _clamp(score), {'kind': 'interval', 'knots': clean, 'in_band': bool(_in_band(x, clean))}


def _in_band(x, knots):
    return any(abs(x - p[0]) < 1e-9 for p in knots)


def monotonic(x, s):
    xstar = float(s['xstar'])
    floor = float(s.get('floor', 20))
    if xstar <= 0:
        raise AppError('ONTOLOGY_INVALID', 'monotonic 的 x* 必须为正', 500)
    val = 100.0 * min(1.0, float(x) / xstar)
    return _clamp(max(floor, val)), {'kind': 'monotonic', 'xstar': xstar, 'floor': floor, 'x': x}


def reverse(x, s):
    """x 越小越好：x ≤ full → 100；x ≥ low → 40。"""
    full = float(s['full']); low = float(s['low'])
    fs = float(s.get('full_score', 100)); ls = float(s.get('low_score', 40))
    if x <= full:
        return _clamp(fs), {'kind': 'reverse', 'full': full, 'low': low}
    if x >= low:
        return _clamp(ls), {'kind': 'reverse', 'full': full, 'low': low}
    return _clamp(fs + (ls - fs) * (x - full) / (low - full)), {'kind': 'reverse', 'full': full, 'low': low}


def reverse_norm(x, s):
    n = s.get('norm') or {}
    keys = sorted(n.items(), key=lambda kv: kv[1])
    if len(keys) < 2:
        raise AppError('ONTOLOGY_INVALID', 'reverse_norm 需要两个常模分位', 500)
    (_, x_hi), (_, x_lo) = keys[0], keys[-1]   # 分位数越大，分数越低
    fs = float(s.get('full_score', 100)); ls = float(s.get('low_score', 40))
    if x <= x_hi:
        return _clamp(fs), {'kind': 'reverse_norm', 'norm': n}
    if x >= x_lo:
        return _clamp(ls), {'kind': 'reverse_norm', 'norm': n}
    return _clamp(fs + (ls - fs) * (x - x_hi) / (x_lo - x_hi)), {'kind': 'reverse_norm', 'norm': n}


def discrete(x, s):
    table = sorted(s['table'], key=lambda r: -r['gte'])
    for r in table:
        if x >= r['gte']:
            return _clamp(float(r['score'])), {'kind': 'discrete', 'hit': r}
    return _clamp(40.0), {'kind': 'discrete', 'hit': None}


def trapezoid(x, s):
    a = float(s['a']); b = float(s['b']); c = float(s['c']); d = float(s['d'])
    if not (a < b <= c < d):
        raise AppError('ONTOLOGY_INVALID', '梯形折点必须满足 a<b≤c<d，当前 %s/%s/%s/%s' % (a, b, c, d), 500)
    if x <= a or x >= d:
        mu = 0.0
    elif x < b:
        mu = (x - a) / (b - a)
    elif x <= c:
        mu = 1.0
    else:
        mu = (d - x) / (d - c)
    return _clamp(100.0 * mu), {'kind': 'trapezoid', 'mu': mu, 'x': x}


def identity(x, s):
    return _clamp(100.0 * float(x)), {'kind': 'identity'}


def ratio(num, den, s):
    if den in (None, 0):
        return None, {'kind': 'ratio', 'zero_denominator': True}
    return _clamp(100.0 * float(num) / float(den)), {'kind': 'ratio', 'num': num, 'den': den}


SCALES = {
    'interval': interval,
    'monotonic': monotonic,
    'reverse': reverse,
    'reverse_norm': reverse_norm,
    'discrete': discrete,
    'trapezoid': trapezoid,
    'identity': identity,
}


def part_score(var, value, scale):
    t = scale.get('type')
    fn = SCALES.get(t)
    if not fn:
        raise AppError('ONTOLOGY_INVALID', '未知折分类型 %s' % t, 500)
    return fn(float(value), scale)


def composite(values, parts, drops=None):
    """S = Σ w_i·S_i(part)。返回 (score, detail, missing)。"""
    drops = set(drops or [])
    used = [p for p in parts if p['var'] not in drops]
    if not used:
        return None, {'parts': []}, [p['var'] for p in parts]
    missing = [p['var'] for p in used if values.get(p['var']) is None]
    if missing:
        return None, {'parts': [], 'missing': missing}, missing
    detail = []
    total_w = sum(float(p['w']) for p in used)
    acc = 0.0
    for p in used:
        sc, d = part_score(p['var'], values[p['var']], p['scale'])
        acc += float(p['w']) * sc
        detail.append({'var': p['var'], 'label': p.get('label'), 'value': values[p['var']],
                       'unit': p.get('unit'), 'w': p['w'], 'score': round(sc, 2), 'detail': d})
    # 有子项被门禁摘掉时按剩余权重归一，避免"减去一项就自动掉分"
    score = acc / total_w if total_w > 0 else 0.0
    return _clamp(score), {'parts': detail, 'normalized_from': sorted(drops)}, []


def linear_combo(values, parts, drops=None):
    """x = Σ w_i·x_i，S=100x（音频 A：三个诊断量合成原始量再直映百分制）。"""
    drops = set(drops or [])
    used = [p for p in parts if p['var'] not in drops]
    if not used:
        return None, {'parts': []}, [p['var'] for p in parts]
    missing = [p['var'] for p in used if values.get(p['var']) is None]
    if missing:
        return None, {'parts': [], 'missing': missing}, missing
    total_w = sum(float(p['w']) for p in used)
    x = sum(float(p['w']) * float(values[p['var']]) for p in used) / (total_w or 1.0)
    detail = [{'var': p['var'], 'label': p.get('label'), 'value': values[p['var']],
               'unit': p.get('unit'), 'w': p['w']} for p in used]
    return _clamp(100.0 * x), {'parts': detail, 'x': x, 'normalized_from': sorted(drops)}, []


def grade_mean(levels, parts=None):
    """等级均值 x=Σb_i/n，S=100x。levels 为已判等级列表。"""
    if not levels:
        return None, {'n': 0}, True
    x = sum(float(v) for v in levels) / len(levels)
    return _clamp(100.0 * x), {'n': len(levels), 'x': x, 'levels': levels}, False


def check(status, n_cand, n_conf):
    """核查项：不出分，只出状态台账。"""
    return None, {'status': status, 'N_cand': n_cand, 'N_conf': n_conf}, False
