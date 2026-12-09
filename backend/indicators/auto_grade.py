#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""indicators.auto_grade — 音频 A 的自动判级（规则基线）

a_j / c_jk 在规范里是语义判断。本地没有语义模型时，这里用一条可解释的规则链，
从「带时标转写 + 课件正文」得到 0 / 0.5 / 1：

  1) 把目标/判据文字与教师话语都切成字符二元组，算「目标文字被覆盖的比例」；
  2) 用句法线索区分「告知/讲授」与「只是提到」：疑问句只能算提到；
     a_j=1 还要求出现任务/标准词，c_jk=1 还要求出现解释词；
  3) 转写覆盖不足、开场窗圈不定时**不判**，留待人工（不猜、不补零）。

结果写成 Evidence(reviewer='auto')，人工证据优先；每条都带置信度、命中原文与时码。
阈值在 params.json 的 audio.auto_grade 里，当前是工程初值，需用真实课堂校准。
"""
import json
import os
import re

import config
import repo
from indicators import calculators
from ontology import loader

_QUESTION = re.compile(r'[？?]\s*$|吗|呢|哪|什么|为什么|怎么|如何|是否|多少|几|能不能|可不可以')

_A_TASK = ('能够', '完成', '做到', '标准', '要求', '检查', '核对', '验证', '判断',
           '说出', '说明', '列出', '区分', '复述', '目标是', '学会', '掌握')

_C_EXPLAIN = ('因为', '所以', '也就是', '指的是', '分为', '包括', '第一步', '第二步',
              '首先', '然后', '需要', '必须', '可以', '用于', '作用是', '区别', '定义',
              '是指', '举例', '例如', '比如', '步骤', '输入', '输出')

_PUNCT = re.compile(r'[\W_]+', re.UNICODE)

_STOP = set('的了和与及或是在有为对把被从到中上下去来会能可要就都也很还只这不个一二三四五六七八九十')


# ---------------- 文本 ----------------
def _norm(text):
    return _PUNCT.sub('', text or '').lower()


def _grams(text):
    s = _norm(text)
    out = set()
    for i in range(len(s) - 1):
        g = s[i:i + 2]
        if g[0] in _STOP and g[1] in _STOP:
            continue
        out.add(g)
    return out


def _cover(target, utt):
    """目标文字里有多大比例（按二元组）在话语中出现。"""
    a = _grams(target)
    b = _grams(utt)
    if not a:
        return 0.0
    return round(len(a & b) / float(len(a)), 4)


def _is_question(text):
    return bool(_QUESTION.search((text or '').strip()))


def _cue(text, words):
    return any(w in (text or '') for w in words)


# ---------------- 数据 ----------------
def _cfg():
    p = (loader.get().params.get('audio') or {}).get('auto_grade') or {}
    return {
        'enabled': p.get('enabled', True),
        'min_transcript_coverage': float(p.get('min_transcript_coverage', 0.5)),
        'window_scanned': float(p.get('window_scanned', 0.8)),
        'a_full': float(p.get('a_full', 0.45)),
        'a_partial': float(p.get('a_partial', 0.25)),
        'c_full': float(p.get('c_full', 0.50)),
        'c_partial': float(p.get('c_partial', 0.25)),
        'c_zero_min_coverage': float(p.get('c_zero_min_coverage', 0.8)),
    }


def coverage(sid):
    """转写覆盖：优先用媒资时长；媒资时长缺失时退到场次计划时长（并标 basis）。"""
    cov = calculators.transcript_coverage(sid)
    if (cov.get('duration_s') or 0) > 0:
        return dict(cov, basis='asset_duration')
    sess = repo.get('Session', sid) or {}
    T = float(sess.get('planned_span_s') or 0)
    span = cov.get('span_s') or [0, 0]
    covered = max(0.0, float(span[1]) - float(span[0]))
    ratio = (covered / T) if T > 0 else 0.0
    return {'covered_s': round(covered, 1), 'duration_s': round(T, 1), 'span_s': span,
            'ratio': round(ratio, 4), 'enough': ratio >= 0.5, 'basis': 'planned_span_s'}


def window(sid):
    sess = repo.get('Session', sid) or {}
    p = loader.get().params.get('audio') or {}
    T = float(sess.get('planned_span_s') or 0)
    if T <= 0:
        return T, 0.0
    W = min(float(p.get('opening_window_ratio', 0.10)) * T,
            float(p.get('opening_window_cap_s', 300)))
    return T, W


def _window_coverage(utts, W):
    iv = []
    for u in utts:
        s = max(0.0, float(u.get('start_s') or 0))
        e = min(W, float(u.get('end_s') or 0))
        if e > s:
            iv.append((s, e))
    iv.sort()
    total, cur_s, cur_e = 0.0, None, None
    for s, e in iv:
        if cur_e is None or s > cur_e:
            if cur_e is not None:
                total += cur_e - cur_s
            cur_s, cur_e = s, e
        else:
            cur_e = max(cur_e, e)
    if cur_e is not None:
        total += cur_e - cur_s
    return round(total / W, 4) if W > 0 else 0.0


def courseware(sid):
    """本场次课件的逐页正文。没有课件或没抽到文字时如实返回 available=False。

    本项目的课件产物是 `slides_text.json`（`pages: [{page, text, source, chars}]`，
    OCR 回填也写这份文件），所以这里统一走 `cloud_ocr.load_text()`——它既读已有产物，
    没有就本地抽一次（PDF 文本层 / PPTX 正文），零请求。
    """
    from services import cloud_ocr
    best = None
    for a in repo.related('Session', sid, 'hasAsset'):
        if a.get('kind') != 'slides':
            continue
        try:
            doc = cloud_ocr.load_text(a)
        except Exception:
            doc = None
        pages = [p for p in ((doc or {}).get('pages') or []) if (p.get('text') or '').strip()]
        if not pages:
            continue
        # 同一场次有多份课件时取文字最多的那份；页码用 1 起算的页序
        if best is None or len(pages) > len(best['pages']):
            best = {'pages': pages, 'total': (doc or {}).get('pages_total'),
                    'text_source': (doc or {}).get('format'),
                    'asset_code': a.get('asset_code'), 'note': (doc or {}).get('note')}
    if not best:
        return {'available': False, 'pages': 0, 'by_page': {}, 'text_source': None,
                'note': '本场次没有可读文字的课件（PPTX 正文或 PDF 文字层）'}
    by_page = {int(p.get('page') or i + 1): p.get('text')
               for i, p in enumerate(best['pages'])}
    return {'available': True, 'pages': len(by_page), 'by_page': by_page,
            'text_source': best.get('text_source'), 'asset_code': best.get('asset_code'),
            'note': best.get('note')}


def _pages_spec(spec):
    out = set()
    for part in re.split(r'[、,，;；/\s]+', spec or ''):
        m = re.match(r'^(\d+)\s*[-–—~至]\s*(\d+)$', part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if 0 < a <= b <= 999:
                out.update(range(a, b + 1))
        elif part.isdigit():
            out.add(int(part))
    return sorted(out)


def _refs(target, cw, pages_spec):
    """参照文字：目标/判据本身 + 课件对应页里与该目标相关的句子。"""
    refs = [target]
    if not cw.get('available'):
        return refs
    pages = _pages_spec(pages_spec)
    texts = ([cw['by_page'][p] for p in pages if p in cw['by_page']]
             if pages else list(cw['by_page'].values()))
    for s in re.split(r'[。；;！!？?\n]+', ' '.join(texts)):
        s = s.strip()
        if 12 <= len(s) <= 140 and _cover(target, s) >= 0.3 and s not in refs:
            refs.append(s)
        if len(refs) >= 4:
            break
    return refs


def _clauses(target):
    """判据里的并列子条件：整条覆盖用于判 1，子句覆盖用于判 0.5。"""
    out = []
    for c in re.split(r'[、，,；;：:（）()]', target or ''):
        c = c.strip()
        if len(c) >= 4:
            out.append(c)
    return out


def _match(target, text):
    """(整条覆盖, 最佳子句覆盖)。"""
    full = _cover(target, text)
    part = max([full] + [_cover(c, text) for c in _clauses(target)])
    return full, part


def _best(utts, refs):
    best = (0.0, 0.0, None)
    for u in utts:
        full, part = max((_match(r, u.get('text')) for r in refs), key=lambda x: (x[0], x[1]))
        if full > best[0]:
            best = (full, part, u)
    return best


def _best_explained(utts, refs):
    """检查点取证：同分时优先解释性陈述，而不是只提到术语的提问。"""
    best = (0.0, 0.0, 0.0, None)
    for u in utts:
        txt = u.get('text') or ''
        full, part = max((_match(r, txt) for r in refs), key=lambda x: (x[0], x[1]))
        key = full + (0.2 if (not _is_question(txt) and _cue(txt, _C_EXPLAIN)) else 0.0)
        if key > best[0]:
            best = (key, full, part, u)
    return (best[1], best[2], best[3]) if best[3] is not None else (0.0, 0.0, None)


def _grade_a(best, wcov, tr_cov, cfg):
    if tr_cov < cfg['min_transcript_coverage']:
        return None, '转写只覆盖 %.0f%%，不足以判开场告知' % (tr_cov * 100), None
    if wcov < cfg['window_scanned']:
        return None, '开场窗内可判语音只覆盖 %.0f%%，无法判定是否告知' % (wcov * 100), None
    full, part, u = best
    txt = (u or {}).get('text') or ''
    conf = round(max(full, part), 4)
    if full >= cfg['a_full'] and txt and not _is_question(txt) and _cue(txt, _A_TASK):
        return 1.0, '开场窗内说清动作与对象，并给出可检验任务或标准', conf
    if full >= cfg['a_partial'] or part >= cfg['a_partial']:
        return 0.5, '开场窗提到该目标，但未同时给出可检验任务/标准（或只是提问）', conf
    return 0.0, '开场窗可审，未发现该目标的告知', conf


def _grade_c(best, tr_cov, cfg):
    if tr_cov < cfg['min_transcript_coverage']:
        return None, '转写只覆盖 %.0f%%，不足以判检查点覆盖' % (tr_cov * 100), None
    full, part, u = best
    txt = (u or {}).get('text') or ''
    conf = round(max(full, part), 4)
    if full >= cfg['c_full'] and txt and not _is_question(txt) and _cue(txt, _C_EXPLAIN):
        return 1.0, '有实质讲授证据，且是解释性表述', conf
    if full >= cfg['c_partial'] or part >= cfg['c_partial']:
        return 0.5, '提到该检查点的部分条件，但未形成完整解释（或只是提问）', conf
    if tr_cov >= cfg['c_zero_min_coverage']:
        return 0.0, '全段扫描后未发现该检查点的实质讲授', conf
    return None, '转写覆盖 %.0f%% 不足以断言「未覆盖」，留待人工' % (tr_cov * 100), conf


def _default_asset(sid):
    for a in repo.related('Session', sid, 'hasAsset'):
        if a.get('kind') in ('audio', 'video'):
            return a['id']
    return None


def _note(conf, quote, pages, reason):
    q = ('｜命中「%s」' % re.sub(r'\s+', ' ', quote)[:60]) if quote else ''
    pg = ('｜课件第 %s 页' % pages) if pages else '｜无课件页'
    return '自动判级 v1｜置信度 %.2f%s%s｜%s' % (conf, q, pg, reason)


def _evidence_map(sid):
    manual_o, manual_c, auto = {}, {}, []
    for e in repo.list_('Evidence', {'session_id': sid}, limit=2000):
        if e.get('reviewer') == 'auto':
            auto.append(e)
            continue
        if e.get('grade') is None:
            continue
        if e.get('supports_id'):
            manual_o[e['supports_id']] = e
        elif e.get('supports_checkpoint_id'):
            manual_c[e['supports_checkpoint_id']] = e
    return manual_o, manual_c, auto


def status(sid):
    """给界面的自动判级状态：覆盖率、开场窗、课件、阈值（不判级、不写库）。"""
    cfg = _cfg()
    cov = coverage(sid)
    T, W = window(sid)
    utts = [u for u in calculators.transcript_utterances(sid)
            if u.get('speaker_role') == 'teacher']
    win = [u for u in utts if float(u.get('start_s') or 0) < W]
    cw = courseware(sid)
    return {'enabled': cfg['enabled'], 'thresholds': cfg, 'coverage': cov,
            'window': {'t_s': T, 'w_s': round(W, 1), 'coverage': _window_coverage(win, W)},
            'courseware': {'available': cw['available'], 'pages': cw['pages'],
                           'text_source': cw.get('text_source'), 'note': cw.get('note')},
            'teacher_utterances': len(utts)}


def focus_candidates(sid, window_s=None):
    """把「有教师讲授」的时间切成候选聚焦时段，默认标 R。

    F = R/(R+O+M) 的分母是「讲授时段」，不是「课程时长」：所以先要问哪几段真的在讲。
    系统能确定的是这件事——转写里教师话语的时码与密度；「这段是否离题」是教学判断，
    只能由人确认。因此这里**只给候选**（起止 + 摘要 + 会话密度），标签默认 R，
    人把离题的改成 O、待定的改成 M，再保存。不自动写库、不替人下结论。

    窗长与最小语音量在 params.audio.focus_window_s / focus_min_speech_s。
    """
    p = loader.get().params.get('audio') or {}
    win_s = float(window_s or p.get('focus_window_s') or 600.0)
    min_speech = float(p.get('focus_min_speech_s') or 60.0)
    if win_s <= 0:
        win_s = 600.0
    utts = [u for u in calculators.transcript_utterances(sid)
            if u.get('speaker_role') == 'teacher']
    if not utts:
        return {'window_s': win_s, 'min_speech_s': min_speech, 'rows': [], 'teacher_utterances': 0,
                'reason': '本场次没有教师话语（转写缺教师轨或还没转写），切不出候选段'}
    T = max(float(u.get('end_s') or 0) for u in utts)
    if T <= 0:
        return {'window_s': win_s, 'min_speech_s': min_speech, 'rows': [], 'teacher_utterances': len(utts),
                'reason': '转写没有可用的时码跨度，切不出候选段'}
    blocks = []
    n = int(T // win_s) + (1 if T % win_s > 1e-6 else 0)
    for i in range(n):
        s0, s1 = i * win_s, min((i + 1) * win_s, T)
        seg = [u for u in utts if s0 <= float(u.get('start_s') or 0) < s1]
        if not seg:
            continue
        speech = sum(max(0.0, min(float(u.get('end_s') or 0), s1) - max(float(u.get('start_s') or 0), s0))
                     for u in seg)
        if speech < min_speech:
            continue
        top = sorted(seg, key=lambda u: len(u.get('text') or ''), reverse=True)[:2]
        digest = re.sub(r'\s+', ' ', ' '.join((u.get('text') or '').strip()
                                              for u in sorted(top, key=lambda u: float(u.get('start_s') or 0))))
        blocks.append({'start_s': round(s0, 1), 'end_s': round(s1, 1),
                       'speech_s': round(speech, 1), 'utts': len(seg), 'digest': digest[:48]})
    rows = [dict(b) for b in blocks]
    out = [{'label': 'R', 'start_s': r['start_s'], 'end_s': r['end_s'],
            'note': '自动切段 %.0f min｜教师 %d 句 / 讲解 %.0f s｜%s'
                    % (win_s / 60.0, r['utts'], r['speech_s'], r['digest'])}
           for r in rows]
    return {'window_s': round(win_s, 1), 'min_speech_s': min_speech, 'rows': out,
            'teacher_utterances': len(utts),
            'reason': None if out else
                      '每 %.0f min 窗内教师语音都不足 %.0f s，没有可标的讲授段'
                      % (win_s / 60.0, min_speech)}


def run(sid, persist=False, actor='auto'):
    """对一场课做 a_j / c_jk 自动判级。

    persist=True 时把结果写成 Evidence(reviewer='auto')；人工证据永远优先，
    自动证据在每次重算前清掉重取（不会粘住旧结论）。
    """
    cfg = _cfg()
    if not cfg['enabled']:
        return {'ok': False, 'reason': '自动判级未启用（params.audio.auto_grade.enabled=false）',
                'results': []}
    utts = [u for u in calculators.transcript_utterances(sid)
            if u.get('speaker_role') == 'teacher']
    cov = coverage(sid)
    T, W = window(sid)
    win = [u for u in utts if float(u.get('start_s') or 0) < W]
    wcov = _window_coverage(win, W)
    cw = courseware(sid)
    manual_o, manual_c, auto_old = _evidence_map(sid)
    asset = _default_asset(sid)

    if persist:
        for e in auto_old:
            repo.delete('Evidence', e['id'], actor)

    results = []
    objectives = repo.related('Session', sid, 'hasObjective')
    objectives.sort(key=lambda o: str(o.get('code') or ''))
    created = 0
    for o in objectives:
        refs = _refs(o.get('text') or '', cw, o.get('pdf_pages'))
        best = _best(win, refs) if win else (0.0, 0.0, None)
        grade, reason, conf = _grade_a(best, wcov, cov['ratio'], cfg)
        u = best[2]
        item = {'target_kind': 'objective', 'target_id': o['id'], 'code': o.get('code'),
                'name': o.get('text'), 'grade': grade, 'confidence': conf,
                'reason': reason, 'quote': (u or {}).get('text'),
                'start_s': (u or {}).get('start_s'), 'end_s': (u or {}).get('end_s'),
                'manual': o['id'] in manual_o, 'courseware_pages': o.get('pdf_pages')}
        if item['manual']:
            item['grade'] = float(manual_o[o['id']].get('grade'))
            item['source'] = 'manual'
            item['confidence'] = None
            item['reason'] = '人工证据已存在，自动判级不覆盖'
            item['quote'] = None
        elif grade is not None and persist:
            pages = ','.join(str(p) for p in _pages_spec(o.get('pdf_pages')))
            start = float((u or {}).get('start_s') or 0)
            end = float((u or {}).get('end_s') or max(W, start + 1))
            payload = {
                'session_id': sid, 'target_kind': 'objective', 'start_s': start, 'end_s': end,
                'kind': 'transcript_span', 'grade': grade,
                'verdict': 'support' if grade >= 1 else ('partial' if grade > 0 else 'absent'),
                'criterion': (o.get('text') or '')[:1000], 'reviewer': 'auto',
                'note': _note(conf or 0, (u or {}).get('text'), pages, reason),
                'evidence_code': 'AUTO-%s' % (o.get('code') or 'G'),
            }
            if asset:
                payload['derivedFrom'] = asset
            payload['supports'] = o['id']
            repo.create('Evidence', payload, actor)
            created += 1
            item['source'] = 'auto'
        else:
            item['source'] = 'auto' if grade is not None else 'none'
        results.append(item)

        cps = repo.related('Objective', o['id'], 'hasCheckpoint')
        cps.sort(key=lambda k: str(k.get('code') or ''))
        for k in cps:
            refs = _refs(k.get('criterion') or '', cw, o.get('pdf_pages'))
            best = _best_explained(utts, refs) if utts else (0.0, 0.0, None)
            grade, reason, conf = _grade_c(best, cov['ratio'], cfg)
            u = best[2]
            item = {'target_kind': 'checkpoint', 'target_id': k['id'],
                    'code': '%s/%s' % (o.get('code'), k.get('code')),
                    'name': k.get('criterion'), 'grade': grade, 'confidence': conf,
                    'reason': reason, 'quote': (u or {}).get('text'),
                    'start_s': (u or {}).get('start_s'), 'end_s': (u or {}).get('end_s'),
                    'manual': k['id'] in manual_c, 'courseware_pages': o.get('pdf_pages')}
            if item['manual']:
                item['grade'] = float(manual_c[k['id']].get('grade'))
                item['source'] = 'manual'
                item['confidence'] = None
                item['reason'] = '人工证据已存在，自动判级不覆盖'
                item['quote'] = None
            elif grade is not None and persist:
                pages = ','.join(str(p) for p in _pages_spec(o.get('pdf_pages')))
                start = float((u or {}).get('start_s') or 0)
                end = float((u or {}).get('end_s') or max(T, start + 1))
                payload = {
                    'session_id': sid, 'target_kind': 'checkpoint', 'start_s': start, 'end_s': end,
                    'kind': 'transcript_span', 'grade': grade,
                    'verdict': 'support' if grade >= 1 else ('partial' if grade > 0 else 'absent'),
                    'criterion': (k.get('criterion') or '')[:1000], 'reviewer': 'auto',
                    'note': _note(conf or 0, (u or {}).get('text'), pages, reason),
                    'evidence_code': 'AUTO-%s-%s' % (o.get('code') or 'G', k.get('code') or 'K'),
                }
                if asset:
                    payload['derivedFrom'] = asset
                payload['supportsCheckpoint'] = k['id']
                repo.create('Evidence', payload, actor)
                created += 1
                item['source'] = 'auto'
            else:
                item['source'] = 'auto' if grade is not None else 'none'
            results.append(item)

    return {'ok': True, 'results': results, 'created': created,
            'coverage': cov, 'window': {'t_s': T, 'w_s': round(W, 1), 'coverage': wcov},
            'courseware': {'available': cw['available'], 'pages': cw['pages'],
                           'text_source': cw.get('text_source'), 'note': cw.get('note')},
            'thresholds': cfg, 'persist': persist}
