#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""services.evaluate — 评价执行

流程严格按规范的六步：
  取数 → 门禁 → 折分 → 覆盖率 → 合成与短板 → 落库
任何一步不满足就如实降级为 interval / not_observed / not_applicable，
绝不补零、绝不重分权、绝不用缺失项反推低分。
"""
import json

import db
import repo
from errors import AppError, bad_request, not_found
from indicators import calculators, families
from ontology import loader

# 只有「能从已落库事实判定」的门禁才自动判，其余由复核人勾选（InputValue var=gate:<code>）
AUTO_GATES = {
    'G-AU-A2': lambda ctx: not ctx['objective_approved'],
    # A 的三条门禁都是事实判断：目标未批准（AX14）、三维未全部定值、互斥时段重叠（AX09）
    'G-AU-A1': lambda ctx: (ctx.get('domain') == 'audio' and ctx.get('code') == 'A'
                            and not ctx.get('a_all_fixed', True)),
    'G-AU-A3': lambda ctx: bool(ctx.get('a_overlap')),
    'G-AU-B1-1': lambda ctx: not ctx['paramset_frozen'],
    # B5 的「课前登记」终于成了事实：没有讲解单元登记（GradeUnit）就拦，不再靠人自觉勾选。
    # 规范原文就是「单元未登记或适用行为未知 → 不出分」，所以这里判 block_score。
    # 规范算例把 x 直接当输入传进来（source=spec），那条路径不经过明细，不能拦。
    'G-AU-B5-1': lambda ctx: (ctx.get('domain') == 'audio' and ctx.get('code') == 'B5'
                              and ctx.get('values', {}).get('x') is None
                              and not (ctx.get('unit_counts') or {}).get('B5')),
}


def _focus_overlap(segments):
    """A 的聚焦时段（focus / R|O|M）是否有重叠；AX09 的口径，重叠即拒绝出分。"""
    rows = [s for s in (segments or [])
            if s.get('dimension') == 'focus' and s.get('label') in ('R', 'O', 'M')
            and s.get('start_s') is not None and s.get('end_s') is not None]
    rows.sort(key=lambda s: float(s['start_s']))
    reach, prev = None, None
    for s in rows:
        start, end = float(s['start_s']), float(s['end_s'])
        if reach is not None and start < reach - 1e-6:
            return {'first': '%s(%s→%s)' % (prev.get('label'), prev.get('start_s'), prev.get('end_s')),
                    'second': '%s(%s→%s)' % (s.get('label'), s.get('start_s'), s.get('end_s'))}
        if reach is None or end > reach:
            reach, prev = end, s
    return None


def _combo_bounds(values, parts, drops, bounds):
    """线性合成的上下界：已定值的子变量取点，有界取区间，缺值返回 None。

    A 的 F=R/(R+O+M) 在 M>0 时只有上下界（[R/E, R/(R+O)]），规范要求这种情形
    只出区间、不给点分——所以区间必须由这里算，而不是把 F 折成一个假点值。
    """
    used = [p for p in parts if p['var'] not in set(drops or [])]
    total_w = sum(float(p['w']) for p in used) or 1.0
    lo = hi = 0.0
    for p in used:
        v = values.get(p['var'])
        if v is None:
            return None
        rng = (bounds or {}).get(p['var'])
        l, h = (float(v), float(v)) if not rng else (float(rng[0]), float(rng[1]))
        lo += float(p['w']) * l
        hi += float(p['w']) * h
    return lo / total_w, hi / total_w


# ---------------- 上下文 ----------------
def _inputs(sid, domain, code):
    """取某场次某方案下某指标的录入值。

    必须带 domain：视频 B3 与音频 B3 是两个不同指标，只按编号过滤会串号
    （2026-12-06 发现的真实缺陷：删音频 B3 的录入会把视频 B3 的一起删掉）。
    """
    return repo.list_('InputValue', {'session_id': sid, 'domain': domain,
                                     'indicator_code': code}, limit=500)


def _flags(sid, domain, code):
    out = {}
    for v in _inputs(sid, domain, code):
        var = v.get('var') or ''
        if var.startswith('gate:'):
            out[var] = float(v.get('value') or 0) > 0
    return out


def _values(sid, domain, code):
    out, sources = {}, {}
    for v in _inputs(sid, domain, code):
        var = v.get('var') or ''
        if var.startswith('gate:'):
            continue
        if v.get('value') is not None:
            out[var] = float(v['value'])
            sources[var] = v.get('source')
    return out, sources


def _ctx(sid, domain):
    objs = repo.related('Session', sid, 'hasObjective')
    approved = bool(objs) and all(o.get('approved') for o in objs)
    pv = loader.get().paramset_version
    ps = repo.get_by('ParameterSet', 'version', pv)
    if not ps and (loader.get().params or {}).get('frozen') is True:
        # 参数集文件是权威，数据库那行只是镜像。参数集改版本号（如 demo.1）后，
        # 库里仍是旧版本，若不补登记，所有评价会被 PARAM_NOT_FROZEN 挡在 422——
        # 而文件写着 frozen=true 的事实说明它是可用的，只是库没跟上。
        try:
            from services import seed as seed_svc
            seed_svc.sync_paramset()
            ps = repo.get_by('ParameterSet', 'version', pv)
        except Exception:
            ps = None
    return {'objective_approved': approved, 'objective_count': len(objs),
            'paramset_frozen': bool(ps and ps.get('frozen')), 'paramset_version': pv,
            'paramset_id': (ps or {}).get('id'),
            'paramset_payload': (ps or {}).get('payload') or {},
            # A 的互斥时段重叠（AX09）要靠它判，别在门禁里再查一次库
            'segments': repo.list_('Segment', {'session_id': sid}, limit=500)}


def _apply_overrides(domain, code, ind, payload):
    """参数集里冻结的标定值覆盖本体默认值。工程初值被现场标定取代时走这里，
    本体文件本身不改——保证"同一课例可复算"和"参数可追溯"。

    必须复制 parts 再改：ind 是从 loader 缓存的方案里浅拷贝出来的，直接写
    p['scale'] 会把标定值**永久留在进程内的方案对象上**。曾因此让一次带演示
    梯形的 --check 污染之后所有正式评价（B1 突然有了分，而本体写的是未校准）。
    """
    ov = ((payload or {}).get('scales') or {})
    if not ov:
        return ind
    parts = []
    for p in ind.get('parts') or []:
        q = dict(p, scale=dict(p.get('scale') or {}))
        for key in ('%s.%s.%s' % (domain, code, p['var']), '%s.%s' % (code, p['var'])):
            if key in ov:
                q['scale'] = dict(q['scale'], **ov[key])
                break
        parts.append(q)
    return dict(ind, parts=parts)


# ---------------- 单指标 ----------------
def compute_one(sid, ind, ctx, persist_auto=True, overrides=None, ignore_inputs=False):
    domain = ind['_domain']
    code = ind['code']
    ind = _apply_overrides(domain, code, ind, ctx.get('paramset_payload'))
    values, sources = _values(sid, domain, code)
    # 对账（--check）只看规范算例那组输入：库里残留的录入值（冒烟跑过、人试填过）会把
    # "同一组输入下引擎算得对"变成"这库现在恰好算成这样"，谁先跑谁就影响结论。
    if ignore_inputs:
        values, sources = {}, {}
    # overrides 只给自检用（seed.check 把规范算例当输入传进来），不落库、
    # 不进界面。它优先于库里的人工/自动值，因为对账要的是"同一组输入下引擎算得对"。
    if overrides:
        for k, v in overrides.items():
            values[k] = float(v)
            sources[k] = 'spec'
    # 派生量（source=system）每次重算：留着上一轮的值会让"覆盖不足"的旧分一直粘住，
    # 也会让参数集标定改了以后仍按老值出分。人工录入/导入的值才保留。
    if values and all(sources.get(k) == 'system' for k in values):
        values, sources = {}, {}
    elif values:
        for k in list(values):
            if sources.get(k) == 'system':
                values.pop(k, None)
                sources.pop(k, None)
    flags = _flags(sid, domain, code)
    detail, notes, auto_interval = {}, [], None
    auto_bounds = {}

    # 「系统量」不接受人工值：A 的 U/V 由证据唯一决定，库里若残留手填的 U/V
    # （旧版本允许直接填比值），它会盖过证据链，让界面上的只读值变成摆设。
    # 规范算例走 overrides（source=spec），不受这条影响。
    for var in calculators.AUTO_VARS.get((domain, code), ()):
        if sources.get(var) == 'manual':
            values.pop(var, None)
            sources.pop(var, None)
    # A 的三个合成量都是派生值：每次从证据与时段重算。留着上一轮的 system 值会把
    # 「时段撤掉后 F 还是 1.0」这种旧结果一直粘住，而界面还写着这是系统算的。
    if (domain, code) == ('audio', 'A'):
        for k in ('U', 'V', 'F'):
            if sources.get(k) == 'system':
                values.pop(k, None)
                sources.pop(k, None)
    # A 的 F 也是系统量（由 R/O/M 时段汇总），手填值一律丢弃：见 AUTO_VARS。

    # 时段撤掉以后，上一轮由时段算出的 system F 没有来源了：顺手清掉。
    # 不清的话，面板上会留一个"系统算的 F"，而它已经不参与任何计算。
    if persist_auto and (domain, code) == ('audio', 'A'):
        try:
            if not calculators.has_focus_segments(sid):
                for r in db.rows('SELECT id FROM e_input_value WHERE session_id=%s '
                                 'AND domain=%s AND indicator_code=%s AND var=%s '
                                 'AND source=%s AND deleted_at IS NULL',
                                 (sid, domain, code, 'F', 'system')):
                    repo.delete('InputValue', r['id'], actor='engine')
        except Exception:
            pass

    impl = ind.get('impl', {})
    state = impl.get('state')
    family = ind.get('family')
    parts = ind.get('parts') or []

    # 1) 自动取数（仅补空缺，人工优先）
    auto_msg = None
    if family != 'check':
        try:
            auto, auto_msg = calculators.auto_compute(domain, code, sid, ind)
        except Exception as exc:  # 计算器异常不能拖垮整场评价
            auto, auto_msg = None, '自动取数失败：%s' % exc
        if auto:
            for k, v in (auto.get('values') or {}).items():
                if values.get(k) is None:
                    values[k] = v
                    sources[k] = 'system'
                    if persist_auto:
                        _save_input(sid, domain, code, k, v, 'system', auto.get('note'))
            if auto.get('bounds'):
                # 人工录入把某个维度定成点值时，自动取数的区间不再适用：
                # 人工值优先于自动值，也包括"它是不是有界"这件事。
                auto_bounds = {k: v for k, v in auto['bounds'].items()
                               if sources.get(k) == 'system'}
            if auto.get('detail'):
                detail['auto'] = auto['detail']
            if auto.get('interval'):
                auto_interval = auto['interval']
            if auto.get('note'):
                notes.append(auto['note'])

    # 2) 门禁
    # A 的「三维未全部定值」是事实（有子变量缺值或落在区间上），不是人工勾选；
    # 互斥重叠（AX09）同样由 R/O/M 时段自动判。自动门禁以事实为准，不采信界面残留下的勾选。
    all_fixed = all(
        values.get(p['var']) is not None and
        (p['var'] not in auto_bounds or
         abs(float(auto_bounds[p['var']][1]) - float(auto_bounds[p['var']][0])) < 1e-12)
        for p in parts) if parts else True
    need_overlap = any(g.get('code') == 'G-AU-A3' for g in ind.get('gates') or [])
    gate_ctx = dict(ctx, domain=domain, code=code, values=values, bounds=auto_bounds,
                    a_all_fixed=all_fixed,
                    a_overlap=_focus_overlap(ctx.get('segments')) if need_overlap else None,
                    unit_counts=calculators.unit_counts(sid) if domain == 'audio' else {})

    drops, mode, gate_state, gate_notes = [], None, 'pass', []
    for g in ind.get('gates') or []:
        hit = False
        chk = AUTO_GATES.get(g['code'])
        if chk:
            try:
                hit = chk(gate_ctx)
            except Exception:
                hit = False
        if not hit and not g.get('auto') and flags.get('gate:' + g['code']):
            hit = True
        if not hit:
            continue
        gate_notes.append('%s：%s → %s' % (g['code'], g.get('when'), g.get('reason')))
        gate_state = 'partial'
        drops += g.get('drop_parts') or []
        if g.get('mode'):
            mode = g['mode']
        if g.get('effect') == 'block_score' and not g.get('drop_parts'):
            mode = 'blocked'
        if g.get('effect') == 'raw_only':
            mode = 'raw_only'
        if g.get('effect') == 'interval_only':
            mode = 'interval'
    if gate_notes:
        detail['gates'] = gate_notes

    # 3) 折分
    avail, score, raw, unit, empty, interval = 'not_observed', None, None, None, None, None
    parts = ind.get('parts') or []

    if family == 'check':
        # C1 的候选/确认数来自 GradeUnit(kind=check)：以前 elements 为空，
        # 界面根本不生成输入框，于是「核查过没有」永远是空——这不是留白，是录不进去。
        f = calculators.c1_facts(sid) if domain == 'audio' else {'N_cand': None, 'N_conf': None,
                                                                'status': 'no_data', 'rows': []}
        cand, conf = f.get('N_cand'), f.get('N_conf')
        detail['check'] = {'N_cand': cand, 'N_conf': conf, 'status': f.get('status'),
                           'rows': f.get('rows') or []}
        # pending_review 同样是「没有分数」的状态：AX03 要求 score 为空就必须给出
        # empty_reason（曾经这里留 None，公理校验立刻报「C1 空分却没有说明」）。
        if (cand or 0) > 0:
            avail = 'pending_review'
            empty = ('待复核：命中 %s 个候选事件、已确认 %s 个，需回听语境裁定'
                     '（权重 0，不进总分）' % (_fmt(cand, 0), _fmt(conf, 0)))
        else:
            avail = 'not_observed'
            empty = '尚未登记候选事件与裁定结论'
        unit = '事件'
        raw = cand
        detail['note'] = '核查项不参与权重、不阻断评分（AX11）；检测到候选即转人工审核'
    elif mode == 'blocked':
        avail = 'not_applicable'
        empty = '门禁拦截：' + (gate_notes[0] if gate_notes else '条件不满足')
        gate_state = 'blocked'
    elif mode == 'not_applicable':
        avail = 'not_applicable'
        empty = '按规范判为不适用：' + (gate_notes[0] if gate_notes else '')
        gate_state = 'not_applicable'
    elif state in ('interface_only', 'unavailable') and not values:
        avail = 'not_applicable'
        empty = '本地未实现自动取数（%s）：%s' % (state, impl.get('reason', ''))
        gate_state = 'not_applicable'
        detail['impl'] = impl
    elif family in ('composite', 'linear_combo'):
        fn = families.composite if family == 'composite' else families.linear_combo
        sc, d, missing = fn(values, parts, drops)
        detail.update(d)
        if missing:
            # 有界情形（A：a_j/c_jk 部分未判）按 G-AU-A1 只出区间，不给点分。
            # 区间由取数器直接给到 0–100 的 S 尺度，这里不再乘 100。
            if auto_interval and auto_interval[0] is not None:
                avail = 'interval'
                interval = (round(float(auto_interval[0]), 1), round(float(auto_interval[1]), 1))
                empty = ('按 G-AU-A1 只输出区间：%s 未定值（未判项取下界 0、取上界 1）'
                         % '、'.join(missing))
                gate_state = 'partial'
            else:
                empty = '缺少子变量：' + '、'.join(missing)
                pend = _pending_grades(detail.get('auto'))
                if pend:
                    empty += '；已判定的目标/检查点等级已按权重汇总，仍有 %d 项待判' % pend
        else:
            raw = d.get('x')
            unit = 'ratio'
            # 线性合成的子变量可能是有界的（音频 A 的 F=R/E，M>0 时 [R/E, R/(R+O)]）。
            # 有界就按上下界出区间，不给点分——这是规范对 A 的硬要求。
            rng = _combo_bounds(values, parts, drops, auto_bounds) if family == 'linear_combo' else None
            if rng and rng[1] - rng[0] > 1e-9:
                avail = 'interval'
                interval = (round(100.0 * rng[0], 1), round(100.0 * rng[1], 1))
                empty = 'F 维有界（M>0）：只出区间，不给点分'
                detail['interval'] = {'lo': round(100.0 * rng[0], 2), 'hi': round(100.0 * rng[1], 2),
                                      'why': 'F 有界（M>0）'}
            else:
                score = sc
                avail = 'scored'
    elif family in ('trapezoid',):
        v = values.get(parts[0]['var']) if parts else None
        if v is None:
            empty = '缺少原始量 x（需转写字数与 VAD 发音时长）'
        else:
            raw, unit = v, parts[0].get('unit')
            if mode == 'raw_only' or not parts[0]['scale'].get('calibrated', False):
                avail = 'pending_review'
                empty = '参数集未校准：按规范只报连续量与诊断，不给折分'
                detail['trapezoid'] = {'x': v, 'step': 'raw_only'}
            else:
                score, det = families.trapezoid(v, parts[0]['scale'])
                detail['trapezoid'] = det
                if parts[0]['scale'].get('demo'):
                    # 折点来自演示标定：分照算（规范算例就是这么算的），但必须写明，
                    # 免得被当成"本地已校准"的结论
                    detail['scale_demo'] = True
                avail = 'scored'
    elif family == 'grade_mean':
        v = values.get(parts[0]['var']) if parts else None
        if v is None:
            # B2/B4/B5 的 x 由评分明细（GradeUnit）汇总，不再靠人填一个均值；
            # 一键流程会自动判定，判不出焦点或单元不足时才留空——这里要写清是哪一步缺。
            empty = ('缺少评分明细（%s）：x 由逐单元判定的明细汇总，'
                     '一键流程会自动判定；判不出焦点或单元不足时如实留空' % ind.get('code'))
        else:
            score, det, _ = families.grade_mean([v])
            detail['grade'] = det
            raw, unit, avail = v, 'ratio', 'scored'
    elif family in ('ratio', 'ratio_interval'):
        v = values.get(parts[0]['var']) if parts else None
        if v is None:
            if ind.get('code') == 'B3':
                empty = ('B3 的正式分明细未登记：须由目标听者按 S/D/I 逐单元判定；'
                         '系统只在有两份已核对转写时才做带 proxy 标记的代理')
            else:
                empty = '缺少比例值（分子/分母未登记）'
        else:
            score, raw, unit = round(100.0 * v, 2), v, 'ratio'
            avail = 'scored'
            if auto_interval and auto_interval[1] > auto_interval[0] + 1e-9:
                interval = (round(100.0 * auto_interval[0], 2), round(100.0 * auto_interval[1], 2))
                score = None
                avail = 'interval'
                empty = '存在应答不可判项，按规范只报区间'
    elif family == 'monotonic':
        v = values.get(parts[0]['var']) if parts else None
        if v is None:
            empty = '缺少原始量'
        else:
            score, det = families.monotonic(v, parts[0]['scale'])
            detail['scale'] = det
            raw, unit, avail = v, parts[0].get('unit'), 'scored'
    else:
        empty = '未知计算族 %s' % family

    if mode == 'interval' and avail == 'scored':
        # 门禁要求只出区间：有上下界就用；没有就如实说"上下界未给出"，
        # 不再伪造一个 [score, score] 的零宽区间。
        rng = _combo_bounds(values, parts, drops, auto_bounds) if family == 'linear_combo' else None
        avail = 'interval'
        score = None
        if rng and rng[1] - rng[0] > 1e-9:
            interval = (round(100.0 * rng[0], 1), round(100.0 * rng[1], 1))
            empty = '按规范只出区间（有界），不给点分'
        else:
            interval = None
            empty = '按规范只出区间，但上下界未给出：' + (gate_notes[0] if gate_notes else '')

    if avail != 'scored' and empty and family == 'linear_combo' and \
            (detail.get('auto', {}) or {}).get('missing'):
        empty += '；自动取数缺：' + '、'.join(detail['auto']['missing'][:5])

    # 封顶类约束（A2：负向体态占比超限则 S 封顶）
    for cap in ind.get('caps') or []:
        v = values.get(cap.get('var'))
        if v is None or score is None:
            continue
        op, lim = cap.get('op'), float(cap.get('value'))
        hit = (op == '>' and float(v) > lim) or (op == '>=' and float(v) >= lim) or \
              (op == '<' and float(v) < lim) or (op == '<=' and float(v) <= lim)
        if not hit:
            continue
        import re as _re
        m = _re.search(r'min\(\s*S\s*,\s*([\d.]+)\s*\)', cap.get('then') or '')
        if m:
            score = min(score, float(m.group(1)))
            detail.setdefault('caps', []).append({'var': cap['var'], 'value': v, 'cap': float(m.group(1)),
                                                  'reason': cap.get('reason')})

    if avail == 'scored' and score is not None:
        score = round(min(100.0, max(0.0, float(score))), 1)
    # 自动取数明确说了"算不了"（如转写覆盖不足）时，用它的原因解释空值，
    # 比笼统的"缺少原始量"更有用
    if avail != 'scored' and auto_msg and not values and '无自动取数器' not in auto_msg:
        empty = auto_msg
        detail['auto_blocked'] = auto_msg

    return {
        'domain': domain, 'indicator_code': code, 'availability': avail,
        'raw_value': raw, 'raw_unit': unit, 'score': score,
        'interval_l': interval[0] if interval else None,
        'interval_u': interval[1] if interval else None,
        'coverage_note': '；'.join(notes) if notes else None,
        'empty_reason': None if avail == 'scored' else empty,
        'gate_state': gate_state, 'detail': detail,
        'computed_by': 'engine', 'weight': ind.get('weight') or 0,
        'impl_state': state,
    }


def _pending_grades(auto):
    """取数器报的「还没判等级」项数（A 的 a_j/c_jk）。没有就返回 0。

    取数器的 `missing` 有两种形状：旧的按 {a:[], c:[]} 分组，新的由 audio_a_facts
    给成一维字符串列表（每个字符串就是一项缺失）。两种都要认，否则界面会显示
    「0 项待判」而实际有十几项没判。
    """
    if not isinstance(auto, dict):
        return 0
    miss = auto.get('missing')
    if isinstance(miss, (list, tuple)):
        return len(miss)
    n = len((miss or {}).get('a') or []) if isinstance(miss, dict) else 0
    for row in auto.get('objectives') or []:
        if isinstance(row, dict):
            n += len(row.get('missing') or [])
    return n


def _save_input(sid, domain, code, var, value, source, note=None):
    exist = db.one('SELECT id FROM e_input_value WHERE session_id=%s AND domain=%s '
                   'AND indicator_code=%s AND var=%s AND deleted_at IS NULL',
                   (sid, domain, code, var))
    if exist:
        db.execute('UPDATE e_input_value SET value=%s, source=%s, note=%s WHERE id=%s',
                   (value, source, note, exist['id']))
        return
    repo.create('InputValue', {'session_id': sid, 'domain': domain, 'indicator_code': code,
                               'var': var, 'value': value, 'source': source, 'note': note},
                actor='engine')


# ---------------- 逐项评价 ----------------
AVAIL_WORD = {
    'not_observed': '未观测',
    'pending_review': '待复核',
    'not_applicable': '不适用',
    'zero_denominator': '分母为零',
    'interval': '只报区间',
}

_UNIT_WORD = {'ratio': '（比值）', 'ratio_pct': '（%）', 's': ' s', 'count': ' 次', 'score': ' 分'}


def _fmt(v, d=3):
    if v is None:
        return '—'
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, (int, float)):
        return ('%.*f' % (d, float(v))).rstrip('0').rstrip('.') or '0'
    return str(v)


def _band_of(score, lines):
    """该方案自己的等级线，不另造阈值。"""
    for ln in sorted(lines or [], key=lambda x: -(x.get('min') or 0)):
        if score is not None and float(score) >= float(ln.get('min') or 0):
            return ln
    return None


def verdict(ind, row, scheme=None, domain=None):
    """给一条指标结果写一句具体评价。

    只用这条指标自己的量、自己的等级线、自己的缺测原因说话：
    不给套话，也不把"缺测"说成"0 分"。返回给界面直接展示的中文串。
    """
    ind = ind or {}
    row = row or {}
    domain = domain or row.get('domain') or ind.get('_domain')
    field = 'W' if domain != 'audio' else 'P'
    scheme = scheme or {}
    weight = ind.get('weight')
    if weight is None:
        weight = row.get('weight')
    avail = row.get('availability')
    score = row.get('score')
    raw = row.get('raw_value')
    unit = row.get('raw_unit')
    reason = row.get('empty_reason')
    det = row.get('detail')
    if isinstance(det, str):
        try:
            det = json.loads(det)
        except Exception:
            det = {}
    det = det or {}
    lines = scheme.get('grade_lines') or []

    if avail == 'scored' and score is not None:
        txt = '实测 %s%s，折合 %s 分' % (_fmt(raw), _UNIT_WORD.get(unit, (' ' + unit) if unit else ''), _fmt(score, 1))
        band = _band_of(score, lines)
        if band:
            txt += '，落在这套方案「%s」段（线 ≥%s）' % (band.get('grade'), _fmt(band.get('min'), 0))
        elif not lines:
            txt += '（该域规范不设等级线，只报分项与覆盖率）'
        if weight:
            txt += '；按权重 %s 计入 %s，本项贡献 %s 分' % (_fmt(weight, 2), field, _fmt(weight * score, 1))
        else:
            txt += '；权重为 0，不计入 %s' % field
        # B2–B5 的 x 由评分单元明细汇总：把"几条明细"写出来，
        # 否则界面只有一个 0.833，看不出它是三个单元还是一百个单元来的。
        units = (det.get('auto') or {}).get('units')
        if units:
            na = int((det.get('auto') or {}).get('units_auto') or 0)
            txt += '；x 由 %d 条评分单元明细汇总' % int(units)
            if na:
                txt += ('（其中 %d 条为系统按规则基线自动判定，可逐条改后保存为人工）' % na
                        if na < int(units) else '（全部为系统按规则基线自动判定，可逐条改后保存为人工）')
        if det.get('scale_demo'):
            txt += '（折点为演示标定值，正式试点须按同语言同课型样本校准后冻结，未校准时本项只报连续量）'
    elif avail == 'interval':
        txt = '存在不可判项：%s。按规范只给区间 %s–%s 分，不给点分' % (
            reason or '应答无法判定',
            _fmt(row.get('interval_l'), 1), _fmt(row.get('interval_u'), 1))
        if weight:
            txt += '，%s 也相应给区间（权重 %s）' % (field, _fmt(weight, 2))
    else:
        word = AVAIL_WORD.get(avail) or '缺测'
        txt = '%s：%s' % (word, reason or '没有可用证据')
        chk = det.get('check') or {}
        if avail == 'pending_review' and chk.get('N_cand'):
            txt = ('待复核：命中 %s 个候选事件、已确认 %s 个（状态 %s），'
                   '需回听语境裁定；权重 0，不进总分'
                   % (_fmt(chk.get('N_cand'), 0), _fmt(chk.get('N_conf'), 0),
                      chk.get('status') or 'pending_review'))
        elif avail == 'not_applicable':
            txt += '；本项不从其它指标借分'
        elif weight:
            txt += '；本项不从其它指标借分'
        elif weight:
            txt += '；权重 %s 按缺测处理，不计入 %s（不补零、不摊权）' % (_fmt(weight, 2), field)
        else:
            txt += '；权重为 0，本就不进总分'

    for cap in det.get('caps') or []:
        txt += '；命中封顶：%s，分项分压到 %s' % (cap.get('reason') or cap.get('var'), _fmt(cap.get('cap'), 0))
    gate = row.get('gate_state')
    if gate and gate not in ('pass', 'ok'):
        txt += '；门禁 %s' % gate
    return txt


def annotate(rows):
    """给库里捞出来的指标结果补上名称与中文评价（不改库，只改返回的副本）。

    排序分两级：**先按域分组，再按方案里的指标顺序**。以前只按方案序号排，
    音频 A 与视频 A2 都是 0，于是「音频 A、视频 A2、音频 B1、视频 A5…」交错出现，
    一眼看去像是域串了（2026-12-08 实测截图确认）。同域内仍按方案顺序。
    """
    onto = loader.get()
    order = {}
    for d, sch in (getattr(onto, 'schemes', None) or {}).items():
        for idx, ind in enumerate(sch.get('indicators') or []):
            order[(d, ind.get('code'))] = idx
    rank = {'audio': 0, 'video': 1}
    out = []
    for row in rows or []:
        r = dict(row)
        domain = r.get('domain')
        try:
            sch = onto.scheme(domain) if domain else {}
        except Exception:
            sch = {}
        try:
            ind = onto.indicator(domain, r.get('indicator_code')) if domain else None
        except Exception:
            ind = None
        if ind:
            r.setdefault('name', ind.get('name'))
            r['weight'] = ind.get('weight')
        try:
            r['comment'] = verdict(ind, r, sch, domain)
        except Exception:
            r['comment'] = r.get('empty_reason') or ''
        out.append(r)
    out.sort(key=lambda x: (rank.get(x.get('domain'), 9),
                            order.get((x.get('domain'), x.get('indicator_code')), 999),
                            x.get('indicator_code') or ''))
    return out


# ---------------- 合成 ----------------
def compose(domain, scheme, results):
    onto = loader.get()
    params = onto.params
    scored = [r for r in results if r['weight'] > 0]
    avail = [r for r in scored if r['availability'] == 'scored']
    cw = round(sum(r['weight'] for r in avail), 3)
    total = round(sum(r['weight'] * (r['score'] or 0) for r in avail), 1)
    missing = [r for r in scored if r['availability'] != 'scored']
    all_not_applicable = bool(missing) and all(r['availability'] == 'not_applicable' for r in missing)
    interval = None
    if any(r['availability'] == 'interval' for r in missing):
        lo = round(sum(r['weight'] * (r['score'] or 0) for r in avail) +
                   sum(r['weight'] * (r['interval_l'] or 0) for r in missing if r['availability'] == 'interval'), 1)
        hi = round(sum(r['weight'] * (r['score'] or 0) for r in avail) +
                   sum(r['weight'] * (r['interval_u'] or 0) for r in missing if r['availability'] == 'interval'), 1)
        interval = (lo, hi)

    # 一项都算不出来时，W 必须是空而不是 0：0 会被读成"教得极差"，
    # 而实际情况是"没有证据"。空值是结论，不是缺失。
    if cw <= 0:
        total = None
    # 完整分 = 方案里每一项都有可解释点分。音频 v3.1 的写法是
    # "七项均有点分才生成默认完整音频分"，覆盖率不满时只有加权部分和 P。
    complete = bool(cw > 0 and cw >= float(scheme.get('complete_when_coverage', 0.9995)) - 1e-9)
    grade, grade_note = None, None
    lines = scheme.get('grade_lines') or []
    if domain == 'audio':
        grade = None
        if total is None:
            grade_note = '没有任何一项具备可算证据，C_w 与 P 均为空（不是 0 分）'
        elif complete:
            grade_note = '七项均有可解释点分（C_w=1.000），P 即完整音频分；等级线由机构确认，系统不评级'
        else:
            grade_note = ('覆盖率 C_w=%.3f：P 是有点分项的加权部分和（权重不重标，上限 100×C_w）；'
                          '缺项补齐后才出完整音频分' % cw)
    else:
        thr = float(params.get('video', {}).get('min_coverage_for_grade', 0.85))
        if cw >= 0.9995 and total is not None:
            grade = _grade_of(total, lines)
        elif all_not_applicable and float(params.get('video', {}).get('normalize_when_all_not_applicable', True)) and cw >= thr:
            total = round(total / cw, 1)
            grade = '归一化'
            grade_note = '缺失项全部为不适用，按剩余权重归一化后评级（C=%.3f）' % cw
        elif total is None:
            grade = '不予评级'
            grade_note = '没有任何一项具备可算证据，W 与等级均为空（不是 0 分）'
        else:
            grade = '不予评级'
            grade_note = '覆盖率 C=%.3f 低于阈值 %.2f，只报分项与 W' % (cw, thr)

    short = []
    by = {r['indicator_code']: r for r in results}
    for rule in scheme.get('short_board_rules') or []:
        expr = rule.get('when', '')
        try:
            hit = _eval_shortboard(expr, by)
        except Exception:
            hit = False
        if hit:
            short.append({'rule': expr, 'effect': rule.get('effect'), 'note': rule.get('note')})
    if grade in ('优秀', '良好', '合格') and short:
        grade = _downgrade(grade)

    return {'coverage_c': cw, 'total_w': total, 'grade': grade, 'grade_note': grade_note,
            'complete': complete,
            'interval': interval, 'short_board': short, 'missing': [
                {'code': r['indicator_code'], 'availability': r['availability'],
                 'reason': r['empty_reason']} for r in missing]}


def _grade_of(total, lines):
    for ln in sorted(lines, key=lambda r: -float(r['min'])):
        if total >= float(ln['min']):
            return ln['grade']
    return None


def _downgrade(grade):
    order = ['优秀', '良好', '合格', '待改进']
    if grade in order:
        i = order.index(grade)
        return order[min(i + 1, len(order) - 1)]
    return grade


def _eval_shortboard(expr, by):
    """只支持形如 'B2.P95 > norm.P75' / 'B1.Hmin < 0.30' 的两段式规则。"""
    import re
    m = re.match(r'\s*([A-Z]\d?)\.(\w+)\s*(>|<)\s*(?:norm\.(\w+)|([\d.]+))\s*$', expr)
    if not m:
        return False
    code, var, op, norm_key, const = m.groups()
    r = by.get(code)
    if not r or r.get('availability') != 'scored':
        return False
    # 分项明细里找原始量
    det = r.get('detail') or {}
    val = None
    for p in (det.get('parts') or []):
        if p.get('var') == var:
            val = p.get('value')
    if val is None and det.get('trapezoid'):
        val = det['trapezoid'].get('x')
    if val is None:
        return False
    if norm_key:
        ind_scale = None
        for p in (det.get('parts') or []):
            if p.get('var') == var:
                ind_scale = p.get('detail', {})
        ref = ((ind_scale or {}).get('norm') or {}).get(norm_key)
        if ref is None:
            return False
        target = ref
    else:
        target = float(const)
    return val > target if op == '>' else val < target


# ---------------- 入口 ----------------
def evaluate_session(sid, domain, actor=None, persist=True, evaluation_code=None, overrides=None,
                     paramset_payload=None, ignore_inputs=False):
    onto = loader.get()
    sess = repo.get('Session', sid)
    if not sess:
        raise not_found('场次不存在：%s' % sid)
    # 评价必须读最新转写：把就绪度那层几秒的短缓存清掉，免得刚核对完就按旧句算分。
    calculators.clear_utterance_cache(sid)
    scheme = onto.scheme(domain)
    ctx = _ctx(sid, domain)
    # 只给对账用：把「演示标定」作为一次性 ctx 注入（如 B1 的梯形折点），
    # 不写库、也不改本体。正式评价永远读冻结的参数集。
    if paramset_payload:
        ctx = dict(ctx, paramset_payload={**ctx.get('paramset_payload', {}), **paramset_payload})
    if not ctx['paramset_frozen'] and persist:
        raise AppError('PARAM_NOT_FROZEN', '参数集 %s 未冻结，不能用于正式评价（AX13）' % ctx['paramset_version'], 422)

    results = []
    for ind in scheme['indicators']:
        results.append(compute_one(sid, dict(ind, _domain=domain), ctx, persist_auto=persist,
                                   overrides=(overrides or {}).get(ind['code']),
                                   ignore_inputs=ignore_inputs))

    comp = compose(domain, scheme, results)

    if persist:
        db.execute('DELETE FROM e_indicator_result WHERE session_id=%s AND domain=%s', (sid, domain))
        for r in results:
            rid = repo.new_id()
            db.execute(
                'INSERT INTO e_indicator_result (id, domain, indicator_code, availability, raw_value, raw_unit, '
                'score, interval_l, interval_u, coverage_note, empty_reason, gate_state, detail, computed_by, session_id) '
                'VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                (rid, domain, r['indicator_code'], r['availability'], r['raw_value'], r['raw_unit'],
                 r['score'], r['interval_l'], r['interval_u'], r['coverage_note'], r['empty_reason'],
                 r['gate_state'], json.dumps(r['detail'], ensure_ascii=False), r['computed_by'], sid))
        code = evaluation_code or _next_eval_code(sid, domain)
        prev = db.one('SELECT id FROM e_evaluation WHERE session_id=%s AND domain=%s AND deleted_at IS NULL', (sid, domain))
        payload = {
            'session_id': sid, 'domain': domain, 'scheme_version': scheme['scheme_version'],
            'paramset_version': ctx['paramset_version'], 'paramset_id': ctx.get('paramset_id'),
            'coverage_c': comp['coverage_c'],
            'total_w': comp['total_w'], 'grade': comp['grade'] or ('不予评级' if domain == 'video' else '无等级'),
            'interval_l': comp['interval'][0] if comp['interval'] else None,
            'interval_u': comp['interval'][1] if comp['interval'] else None,
            'short_board': comp['short_board'], 'conclusion': comp['grade_note'], 'status': '草稿',
        }
        if prev:
            repo.update('Evaluation', prev['id'], payload, actor)
            eid = prev['id']
        else:
            payload['evaluation_code'] = code
            eid = repo.create('Evaluation', payload, actor)['id']
        _refresh_state(sid)
        repo.audit(actor, 'evaluate', 'Session', sid,
                   {'domain': domain, 'C': comp['coverage_c'], 'W': comp['total_w'], 'grade': comp['grade']})

    return {'session': sess, 'domain': domain, 'scheme_version': scheme['scheme_version'],
            'paramset_version': ctx['paramset_version'], 'results': annotate(results),
            'composite': comp}


def _next_eval_code(sid, domain):
    sess = repo.get('Session', sid) or {}
    return '%s-%s-%s' % (sess.get('session_code', sid), domain.upper(), db.scalar(
        'SELECT COUNT(*) FROM e_evaluation') + 1)


# ---------------- 课程整体汇总 ----------------
# 课程级不是"再算一遍指标"，而是把已算好的场次级评价按课时加权合起来。
# 权重取 planned_span_s（计划课时），因为它才是"这门课有多长"的度量；
# 缺课时才退化为等权，并在明细里如实标 basis=fallback。
ROLLUP_VERSION = 'CRS-2026.12'
GRADED = ('优秀', '良好', '合格', '待改进')


def course_sessions(cid):
    """课程下的场次 + 各自最新的两域场次级评价。"""
    course = repo.get('Course', cid)
    if not course:
        raise not_found('课程不存在：%s' % cid)
    out = []
    for s in repo.related('Course', cid, 'hasSession'):
        evs = {e['domain']: e for e in
               repo.list_('Evaluation', {'session_id': s['id']}, limit=10)
               if e.get('session_id')}
        span = float(s.get('planned_span_s') or 0)
        out.append({
            'session': s,
            'weight': span if span > 0 else 1.0,
            'weight_basis': 'planned_span_s' if span > 0 else 'fallback_equal',
            'evaluations': {'video': evs.get('video'), 'audio': evs.get('audio')},
        })
    out.sort(key=lambda r: (str(r['session'].get('session_date') or ''), str(r['session'].get('session_code') or '')))
    return course, out


def rollup_one(domain, rows, scheme, thr):
    """一域的课程级汇总。只对"有该域场次级评价"的场次加权，缺测的不补零。"""
    weight_sum = 0.0
    w_num = 0.0            # Σ w_s · W_s
    w_den = 0.0            # Σ w_s（仅含 W 非空的场次）
    c_num = 0.0
    c_den = 0.0
    included, missing = [], []
    for r in rows:
        ev = (r['evaluations'] or {}).get(domain)
        s = r['session']
        w = r['weight']
        if not ev:
            missing.append({'session': s.get('session_code'), 'session_id': s['id'],
                            'reason': '该场次没有 %s 域场次评价' % domain,
                            'weight': w, 'weight_basis': r['weight_basis']})
            continue
        item = {'session': s.get('session_code'), 'session_id': s['id'],
                'date': str(s.get('session_date') or '')[:10],
                'weight': w, 'weight_basis': r['weight_basis'],
                'coverage_c': ev.get('coverage_c'), 'total_w': ev.get('total_w'),
                'grade': ev.get('grade'), 'status': ev.get('status'),
                'evaluation_code': ev.get('evaluation_code')}
        included.append(item)
        if ev.get('coverage_c') is not None:
            c_num += w * float(ev['coverage_c'])
            c_den += w
        if ev.get('total_w') is not None:
            w_num += w * float(ev['total_w'])
            w_den += w
            weight_sum += w
    c_course = round(c_num / c_den, 3) if c_den > 0 else None
    w_course = round(w_num / w_den, 1) if w_den > 0 else None

    notes = []
    grade = None
    if domain == 'audio':
        grade = None
        notes.append('音频方案只报 P 与分项，不设等级（方案口径）')
    elif w_course is None:
        grade = '不予评级'
        notes.append('没有任何一场具备可算的 %s 域分数，W 为空（不是 0 分）' % domain)
    else:
        all_graded = all(i.get('grade') in GRADED for i in included)
        not_published = [i['session'] for i in included if i.get('status') != '已发布']
        if missing:
            grade = '不予评级'
            notes.append('课程下 %d 场没有该域评价，整体汇总不评级（缺测不补零、不重分权）' % len(missing))
        elif not all_graded:
            grade = '不予评级'
            notes.append('%d 场的场次级评价本身不予评级，整体不越级给等级'
                         % len([i for i in included if i.get('grade') not in GRADED]))
        elif c_course is None or c_course < thr:
            grade = '不予评级'
            notes.append('课时加权覆盖率 C=%.3f 低于阈值 %.2f，只报 W' % (c_course or 0, thr))
        else:
            grade = _grade_of(w_course, scheme.get('grade_lines') or [])
            if not_published:
                notes.append('含 %d 场未发布评价（%s），等级仅供内部核对；正式上报前需全部发布'
                             % (len(not_published), '、'.join(not_published)))
    if c_den > 0 and c_den < sum(r['weight'] for r in rows):
        notes.append('C 为课时加权覆盖率（只计该域有评价的场次），与单场 C 不可直接比较')

    return {
        'domain': domain, 'coverage_c': c_course, 'total_w': w_course, 'grade': grade,
        'included': included, 'missing': missing,
        'weight_total': round(weight_sum, 1),
        'session_count': len(rows), 'evaluated_count': len(included),
        'grade_note': '；'.join(notes) if notes else None,
    }


def evaluate_course(cid, domain, actor=None, persist=True):
    """课程整体评价：按域各出一条（AX17 不合成跨域总分）。"""
    if domain not in ('video', 'audio'):
        raise bad_request('domain 只能是 video 或 audio')
    onto = loader.get()
    scheme = onto.scheme(domain)
    params = onto.params
    course, rows = course_sessions(cid)
    if not rows:
        raise AppError('NO_SESSION', '课程 %s 下还没有场次，先建场次并关联到本课程' % course.get('course_code'), 422)
    thr = float(params.get('video', {}).get('min_coverage_for_grade', 0.85))
    if domain == 'audio':
        thr = 0.0
    comp = rollup_one(domain, rows, scheme, thr)

    if persist:
        payload = {
            'course_id': cid,          # AX16：课程级汇总只写 course_id，不写 session_id
            'domain': domain, 'scheme_version': scheme['scheme_version'],
            'paramset_version': onto.paramset_version,
            'coverage_c': comp['coverage_c'], 'total_w': comp['total_w'],
            'grade': comp['grade'] or ('不予评级' if domain == 'video' else '无等级'),
            'short_board': [], 'rollup': dict(comp, version=ROLLUP_VERSION,
                                              weight_basis='planned_span_s',
                                              course_id=cid, course_code=course.get('course_code')),
            'conclusion': comp['grade_note'], 'status': '草稿',
        }
        prev = db.one('SELECT id FROM e_evaluation WHERE course_id=%s AND domain=%s '
                      'AND session_id IS NULL AND deleted_at IS NULL', (cid, domain))
        if prev:
            repo.update('Evaluation', prev['id'], payload, actor)
            eid = prev['id']
        else:
            payload['evaluation_code'] = '%s-%s-CRS' % (course.get('course_code') or cid, domain.upper())
            eid = repo.create('Evaluation', payload, actor)['id']
        repo.audit(actor, 'rollup', 'Course', cid,
                   {'domain': domain, 'C': comp['coverage_c'], 'W': comp['total_w'],
                    'grade': comp['grade'], 'included': comp['evaluated_count'],
                    'sessions': comp['session_count']})
        comp['evaluation_id'] = eid
    return {'course': course, 'domain': domain, 'scheme_version': scheme['scheme_version'],
            'rollup': comp, 'sessions': [
                {'session': r['session'], 'weight': r['weight'], 'weight_basis': r['weight_basis'],
                 'evaluations': r['evaluations']} for r in rows]}


def course_overview(cid):
    """页面要的数据：课程 + 场次 + 已存的课程级汇总（两域各一条）。"""
    course, rows = course_sessions(cid)
    stored = {}
    for e in repo.list_('Evaluation', {'course_id': cid}, limit=10):
        if e.get('session_id') is None:
            stored[e['domain']] = e
    total_span = sum(r['weight'] for r in rows if r['weight_basis'] == 'planned_span_s')
    return {
        'course': course,
        'sessions': [{'session': r['session'], 'weight': r['weight'], 'weight_basis': r['weight_basis'],
                      'evaluations': {k: ({x: v.get(x) for x in
                                           ('evaluation_code', 'coverage_c', 'total_w', 'grade', 'status')}
                                          if v else None)
                                      for k, v in (r['evaluations'] or {}).items()}}
                     for r in rows],
        'rollups': stored,
        'stats': {
            'session_count': len(rows),
            'evaluated_video': sum(1 for r in rows if (r['evaluations'] or {}).get('video')),
            'evaluated_audio': sum(1 for r in rows if (r['evaluations'] or {}).get('audio')),
            'total_span_s': round(total_span, 1),
            'rollup_version': ROLLUP_VERSION,
        },
    }


def course_list(keyword=None):
    onto = loader.get()
    rows = repo.list_('Course', {'q': keyword} if keyword else {}, order='course_code', limit=200)
    out = []
    for c in rows:
        sessions = repo.related('Course', c['id'], 'hasSession')
        evs = [e for e in repo.list_('Evaluation', {'course_id': c['id']}, limit=10)
               if e.get('session_id') is None]
        out.append(dict(c, session_count=len(sessions),
                        evaluated_sessions=sum(
                            1 for s in sessions
                            if repo.list_('Evaluation', {'session_id': s['id']}, limit=5)),
                        rollups={e['domain']: {'coverage_c': e.get('coverage_c'),
                                               'total_w': e.get('total_w'),
                                               'grade': e.get('grade'),
                                               'status': e.get('status'),
                                               'evaluation_code': e.get('evaluation_code')}
                                 for e in evs}))
    return {'rows': out, 'total': len(out), 'rollup_version': ROLLUP_VERSION,
            'axiom': onto.axioms.get('AX17', {}).get('statement')}


def _refresh_state(sid):
    """状态是派生值：算完不再手写，交给 state 服务按事实重算。"""
    from services import state as state_svc
    state_svc.refresh_sessions()


def readiness(sid, domain):
    """每个指标现在能不能算、缺什么。前端用它决定按钮是「可算」还是「去录入」。"""
    if not repo.get('Session', sid):
        raise not_found('场次不存在：%s' % sid)
    onto = loader.get()
    scheme = onto.scheme(domain)
    ctx = _ctx(sid, domain)
    out = []
    for ind in scheme['indicators']:
        code = ind['code']
        values, vsrc = _values(sid, domain, code)
        parts = [p['var'] for p in (ind.get('parts') or [])]
        # A 的 a_j/c_jk 已经改成「证据驱动」（Evidence.grade，走 /audio/a/grades 与
        # /audio/a/auto），不再是 InputValue 上的输入框；这里只留 U/V/F 三个合成量，
        # 免得界面上出现一批填了也不参与计算的假输入。
        auto_vars = tuple(calculators.AUTO_VARS.get((domain, code), ()))
        # 系统量只认 system：库里若残留旧版本手填的 x（B2–B5 曾经允许直接填均值），
        # 界面会把它显示成"系统计算"的只读值，而算的时候又不采信——显示与计算必须一致。
        for var in auto_vars:
            if vsrc.get(var) != 'system':
                values.pop(var, None)
        missing = [p for p in parts if values.get(p) is None]
        auto_ok = False
        got = {}
        if (domain, code) in calculators.AUTO:
            try:
                a, _m = calculators.auto_compute(domain, code, sid, ind)
                got = (a or {}).get('values') or {}
                # A 只有 U、V 都在才算「可自动」：只剩 F 说明等级还没判，
                # 报「可自动」会把人送进一次注定缺测的评价。
                if (domain, code) == ('audio', 'A'):
                    auto_ok = all(k in got for k in ('U', 'V'))
                else:
                    auto_ok = bool(got)
            except Exception:
                auto_ok = False
        # 「缺」只说真缺：已经被自动取数填上的量不该再列出来，
        # 否则卡片上 U=0.0、V=1 摆着，下面却写「缺：U、V、F」，自相矛盾。
        if got:
            missing = [p for p in missing if p not in got]
        # 这里只回答「现在能不能算」，不替用户先跑一遍自动判级：那要读全篇转写与课件，
        # 一个 2 h 50 min 的场次要 5 s 以上，就绪度是每次开页都调的接口，扛不住。
        # 缺等级时如实报 need_input，A 卡上的「自动判级」按钮按需再跑。
        if ind.get('family') == 'check':
            state = 'ready'
        elif not missing:
            state = 'ready'
        elif auto_ok:
            state = 'auto'
        elif ind.get('impl', {}).get('state') in ('interface_only', 'unavailable'):
            state = 'blocked'
        else:
            state = 'need_input'
        out.append({'code': code, 'name': ind['name'], 'group': ind.get('group'),
                    'weight': ind.get('weight'), 'type': ind.get('type'),
                    'impl_state': ind.get('impl', {}).get('state'),
                    'impl_reason': ind.get('impl', {}).get('reason'),
                    'formula': ind.get('formula'),
                    'gates': [{'code': g['code'], 'when': g.get('when'), 'effect': g.get('effect'),
                               'reason': g.get('reason'), 'drop_parts': g.get('drop_parts'),
                               'auto': bool(g.get('auto'))}
                              for g in (ind.get('gates') or [])],
                    'parts': ([{'var': p['var'], 'label': p.get('label'), 'unit': p.get('unit'),
                                'w': p.get('w'), 'auto': p['var'] in auto_vars}
                               for p in (ind.get('parts') or [])] +
                              [{'var': c['var'], 'label': '封顶判据 ' + c.get('reason', ''), 'unit': 'ratio',
                                'w': 0, 'auto': True} for c in (ind.get('caps') or [])]),
                    'auto_vars': list(auto_vars),
                    'missing': missing, 'state': state, 'auto': auto_ok})
    return {'domain': domain, 'scheme_version': scheme['scheme_version'],
            'paramset_version': ctx['paramset_version'], 'paramset_frozen': ctx['paramset_frozen'],
            'objective_approved': ctx['objective_approved'], 'indicators': out}
