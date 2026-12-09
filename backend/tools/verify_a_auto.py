#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tools/verify_a_auto.py — A 的自动判级（音频 + 课件）端到端自检

在隔离库上建一个临时场次：合成课件（PPTX 文字层）+ 带时标转写 + 两个目标，
然后跑 indicators.auto_grade，核对 a_j / c_jk 是否符合规则，最后清掉场次。

    set ONTO_MYSQL_DB=onto_smoke
    python backend/tools/verify_a_auto.py
"""
import html
import json
import os
import sys
import tempfile
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.path.dirname(HERE)
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)

import config  # noqa: E402
import db  # noqa: E402
import repo  # noqa: E402
from indicators import auto_grade, calculators  # noqa: E402
from ontology import ddl  # noqa: E402
from perception import transcript as pt  # noqa: E402
from services import ingest  # noqa: E402

SID = None

TRANSCRIPT = [
    (0.0, 1.5, '上课，大家坐好。'),
    (2.0, 7.0, '今天这节课我们要能够说明从回答问题到规划并执行任务的变化，'
               '也就是区分问答应用与办公智能体，标准是能举一个例子。'),
    (7.0, 8.0, '先看第一个目标。'),
    (8.0, 11.0, '我们还会用四维框架筛选 AI 场景。'),
    (11.0, 12.5, '这一页先记一下。'),
    (15.0, 25.0, '可靠性指的是系统在出错时能够撤回，所以可逆性属于验证的一部分。'),
    (30.0, 40.0, '总预算表和报销材料都是输入，第一步先核对金额再汇总。'),
    (45.0, 50.0, '这个我们后面再说。'),
    (60.0, 90.0, '接下来把刚才的步骤再走一遍，注意输入和输出的对应关系。'),
    (95.0, 100.0, '还有问题吗？'),
    (110.0, 115.0, '今天就到这里。'),
]

SLIDES = [
    '目标一：区分问答应用与办公智能体。说明从回答问题到规划并执行任务的变化。',
    '目标二：用四维框架筛选 AI 场景。说明可靠性、经济性、独有性、探索性四维。',
]


def _pptx(path, pages):
    with zipfile.ZipFile(path, 'w') as z:
        for i, text in enumerate(pages, 1):
            body = ''.join('<a:t>%s</a:t>' % html.escape(seg)
                           for seg in text.split('。') if seg)
            xml = ('<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
                   'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
                   '<p:cSld><p:spTree><p:sp><p:txBody><a:p>%s</a:p></p:txBody></p:sp>'
                   '</p:spTree></p:cSld></p:sld>' % body)
            z.writestr('ppt/slides/slide%d.xml' % i, xml)


def main():
    global SID
    ddl.sync()
    tmp = tempfile.mkdtemp(prefix='onto_a_auto_')
    wav = os.path.join(config.DATA_DIR, 'media', 'demo', 'demo_session.wav')
    pptx = os.path.join(tmp, 'course.pptx')
    _pptx(pptx, SLIDES)

    stamp = int(__import__('time').time() * 1000) % 1000000
    sess = repo.create('Session', {
        'session_code': 'AUTO-A-%06d' % stamp,
        'title': 'A 自动判级自检', 'session_date': '2026-12-08',
        'planned_span_s': 120, 'seat_count': 10}, 'verify')
    SID = sess['id']
    try:
        audio = repo.create('MediaAsset', {
            'asset_code': 'VERIFY-A-AUDIO-%d' % stamp, 'kind': 'audio', 'role': 'teacher_mic',
            'path': wav, 'duration_s': 120, 'sample_rate': 16000, 'channels': 1,
            'origin': 'in_place', 'state': '已登记', 'session_id': SID}, 'verify')
        slides = repo.create('MediaAsset', {
            'asset_code': 'VERIFY-A-SLIDES-%d' % stamp, 'kind': 'slides', 'role': 'slides',
            'path': pptx, 'origin': 'derived', 'state': '已登记', 'session_id': SID}, 'verify')
        ingest.run(SID, slides['id'], ['slides'], 'verify')

        payload = {'meta': {'duration_s': 120},
                   'utterances': [{'start_s': s, 'end_s': e, 'text': t, 'speaker_role': 'teacher'}
                                  for s, e, t in TRANSCRIPT]}
        pt.ingest(audio, json.dumps(payload, ensure_ascii=False), source='imported',
                  model_version='fixture', actor='verify', state='已核对')

        g1 = repo.create('Objective', {'code': 'G01', 'text': '区分问答应用与办公智能体',
                                       'weight': 0.5, 'approved': True, 'approved_by': 'verify',
                                       'pdf_pages': '1', 'session_id': SID}, 'verify')
        g2 = repo.create('Objective', {'code': 'G02', 'text': '用四维框架筛选 AI 场景',
                                       'weight': 0.5, 'approved': True, 'approved_by': 'verify',
                                       'pdf_pages': '2', 'session_id': SID}, 'verify')
        repo.create('Checkpoint', {'code': 'K1', 'criterion': '说明从回答问题到规划并执行任务的变化',
                                   'weight': 1, 'objective_id': g1['id']}, 'verify')
        repo.create('Checkpoint', {'code': 'K1',
                                   'criterion': '说明可靠性、经济性、独有性、探索性四维，及可靠性中的验证或可逆性',
                                   'weight': 1, 'objective_id': g2['id']}, 'verify')

        status = auto_grade.status(SID)
        print('覆盖率 %.0f%%（%s）· 开场窗 %.1fs 覆盖 %.0f%% · 课件 %s 页'
              % (status['coverage']['ratio'] * 100, status['coverage']['basis'],
                 status['window']['w_s'], status['window']['coverage'] * 100,
                 status['courseware']['pages']))

        res = auto_grade.run(SID, persist=True)
        print('自动判级：created=%d' % res['created'])
        got = {}
        for r in res['results']:
            got.setdefault(r['code'], []).append(r)
            print('  %-8s %-6s grade=%s conf=%s  %s'
                  % (r['code'], r['target_kind'], r['grade'], r['confidence'], r['reason']))
            if r['quote']:
                print('           命中：%s' % r['quote'][:50])

        g1a = next(r for r in res['results'] if r['code'] == 'G01' and r['target_kind'] == 'objective')
        g2a = next(r for r in res['results'] if r['code'] == 'G02' and r['target_kind'] == 'objective')
        g2k = next(r for r in res['results'] if r['code'].startswith('G02/'))

        problems = []
        if g1a['grade'] != 1.0:
            problems.append('G01 的开场告知应为 1（说清动作对象 + 标准），实际 %s' % g1a['grade'])
        if g2a['grade'] != 0.5:
            problems.append('G02 只被提到、没给任务/标准，应为 0.5，实际 %s' % g2a['grade'])
        if g2k['grade'] not in (0.5, 1.0):
            problems.append('G02/K1 有解释性讲授，应 ≥0.5，实际 %s' % g2k['grade'])
        if res['created'] < 3:
            problems.append('自动证据数应 ≥3，实际 %s' % res['created'])

        factors = calculators.audio_a_facts(SID)
        print('U=%.3f  V=%.3f  F=%s  auto=%d'
              % (factors['U'] or 0, factors['V'] or 0, factors['F'], factors['auto_evidence']))
        if factors['U'] is None or abs(factors['U'] - 0.75) > 1e-6:
            problems.append('U 应为 (0.5×1 + 0.5×0.5) = 0.75，实际 %s' % factors['U'])

        # 加上聚焦时段后走完整评价：M>0 只出区间
        for label, s, e in (('R', 0, 80), ('O', 80, 100), ('M', 100, 110)):
            repo.create('Segment', {'session_id': SID, 'dimension': 'focus', 'label': label,
                                    'start_s': s, 'end_s': e}, 'verify')
        from services import evaluate
        ev = evaluate.evaluate_session(SID, 'audio', actor='verify', persist=True)
        a = next(r for r in ev['results'] if r['indicator_code'] == 'A')
        print('评价：A=%s 区间=[%s, %s] 门禁=%s'
              % (a['availability'], a['interval_l'], a['interval_u'], a['gate_state']))
        if a['availability'] != 'interval':
            problems.append('M>0 时 A 应只出区间，实际 %s' % a['availability'])
        elif not (74.0 <= float(a['interval_l']) <= 75.0 and 76.0 <= float(a['interval_u']) <= 77.0):
            problems.append('A 区间应约 [74.4, 76.3]，实际 [%s, %s]'
                            % (a['interval_l'], a['interval_u']))

        if problems:
            print('\nFAIL:')
            for p in problems:
                print('  -', p)
            return 1
        print('\nOK：a_j / c_jk 由音频+课件自动给出，人工可覆盖')
        return 0
    finally:
        if SID:
            repo.delete('Session', SID, 'verify')
        db.close()


if __name__ == '__main__':
    raise SystemExit(main())
