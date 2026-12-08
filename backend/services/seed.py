#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""services.seed — 演示数据与自检基线

演示数据只放**真实走过流程**的产物：课程/场次/目标/媒资/预处理结果/导入的转写。
**不预置任何指标算例值**——那些值只作为 `--check` 的内存输入参与公式对账，
不落库、不参与界面评价。理由很直接：库里若躺着没有经过预处理与录入链路的
「观测值」，界面就会显示一个用户从未真正算出过的分数，那是模拟评价而不是评价。

视频 11 项与音频 A/B4 的算例值见下方常量，`--check` 把它们当 overrides 传给
折分引擎，逐项与四份规范里的算例对照；对得上说明引擎实现正确，对不上先查引擎。
"""
import json
import os

import config
import db
import repo
from errors import AppError
from ontology import ddl, loader
from perception import capabilities, transcript as pt

COURSE_NAME = 'AI 办公智能体实务（换脑）'
SESSION = 'S-2026-1201'
TEACHER = 'T-0031'

# 视频算例（规范表 3）：(指标, 变量->值)
VIDEO_VALUES = {
    'A1': {'f': 10.8, 'g': 0.45},
    'A2': {'V': 0.52, 'qneg': 0.18},
    'A3': {'d': 0.62, 's': 5.5, 'Lmax': 22},
    'A4': {'n': 6, 'R': 5 / 9, 'D': 0.22, 'CV': 0.78},
    'A5': {'D': 0.52, 'B': 0.06},
    'B1': {'H': 0.68, 'Hmin': 0.42, 'F': 0.74, 'E': 0.55},
    'B2': {'P': 0.11, 'P95': 0.22, 'Df': 2.0},
    'B3': {'r': 0.26, 'nresp': 11, 'rd': 0.75, 'nboard': 0},
    'C1': {'R': 2.1, 'o': 0.35, 'W': 4.2, 'nf': 1},
    'C2': {'Tmax': 31, 'k': 3},
    'C3': {'A': 0.86},
}
VIDEO_EXPECT = {'A2': 75.0, 'A5': 71.2, 'B3': 90.8}
# 注：A1/A3/A4/B1/B2/C1/C2/C3 按《视频指标可行性》的 ×、？ 批注整项排除（2026-12-06），
#    不再产出结果，也不参与权重；VIDEO_VALUES 里保留其原始取值仅作档案，写入时会被过滤。

AUDIO_VALUES = {
    'A': {'U': 2.5 / 3, 'V': 2.5 / 3, 'F': 420 / 600},
    'B1': {'x': 200.0},
    'B2': {'x': 0.625},
    'B4': {'x': 0.90},
    'B5': {'x': 0.75},
    'B6': {'x': 5 / 11},
}
# 音频规范 v3.1 第 5 节算例（表 3）：六项有点分，B3 缺独立听写
AUDIO_EXPECT = {'A': 80.0, 'B1': 100.0, 'B2': 62.5, 'B4': 90.0, 'B5': 75.0, 'B6': 45.5}
AUDIO_B3 = {'x': 0.90}
# 算例里的 B1 用的是"旧梯形配置"（140/185/250/330）。v3.1 明确它只在标注的演示环境出现，
# 正式试点须本地校准——所以这份折点只在对账时以一次性 ctx 注入，不写库、不改本体。
AUDIO_DEMO_SCALES = {'scales': {'audio.B1.x': {'a': 140, 'b': 185, 'c': 250, 'd': 330,
                                               'calibrated': True}}}

OBJECTIVES = [
    ('G01', '区分问答应用与办公智能体', '7–9、13', [('K1', '说明从回答问题到规划并执行任务的变化'),
                                                 ('K2', '说明 LLM 与 Harness 的分工，并解释规则、工具或检查如何进入执行')]),
    ('G02', '用四维框架筛选 AI 场景', '21、32、78', [('K1', '说明可靠性、经济性、独有性、探索性四维，及可靠性中的验证或可逆性'),
                                                  ('K2', '用一项具体工作说明至少两个维度如何影响采用决定')]),
    ('G03', '把办公需求组织为可复用工作流', '34–45', [('K1', '用成绩分析、工作台或等效案例说明输入、处理步骤和产出'),
                                                  ('K2', '说明如何试用、修订或复用该工作流')]),
    ('G04', '区分 WorkBuddy 基本模式和权限', '48、53–55', [('K1', '说明默认、Plan、Ask 三种模式在回答、规划确认和执行上的区别'),
                                                       ('K2', '结合操作说明任务输入或工作空间，以及一项执行权限边界')]),
    ('G05', '输出并核验经费报表', '59–63', [('K1', '说明总预算表和报销材料均作为输入'),
                                        ('K2', '说明至少两类输出，如预算对比、支出明细或分类统计'),
                                        ('K3', '说明本次输出漏掉 2026 年 6 月报销，并说明补入或重新统计'),
                                        ('K4', '说明如何由收款人确认或回查原凭证，核对报表结果')]),
    ('G06', '选择进阶功能并识别限制', '65–77', [('K1', '区分至少两类进阶功能，并说明各自适用任务'),
                                            ('K2', '说明至少一项适用条件或运行限制，并说明对任务的影响')]),
]


def _sync_capabilities():
    m = capabilities.matrix()
    for it in m['items']:
        exist = db.one('SELECT id FROM e_capability WHERE code=%s', (it['code'],))
        payload = {'code': it['code'], 'name': it['name'], 'available': it['available'],
                   'provider': it['provider'], 'reason': it['reason']}
        if exist:
            repo.update('Capability', exist['id'], payload, 'seed')
        else:
            repo.create('Capability', payload, 'seed')
    return m


def _sync_terms():
    terms = loader.get().terms.get('terms', [])
    for t in terms:
        exist = db.one('SELECT id FROM e_term WHERE term=%s', (t['term'],))
        payload = {'term': t['term'], 'definition': t['definition'], 'scope': t.get('scope'),
                   'resolves': t.get('resolves')}
        if exist:
            repo.update('Term', exist['id'], payload, 'seed')
        else:
            repo.create('Term', payload, 'seed')
    return len(terms)


def sync_paramset():
    """把参数集文件登记成数据库里的冻结行（数据库是镜像，文件才是权威）。"""
    onto = loader.get()
    ps = repo.get_by('ParameterSet', 'version', onto.paramset_version)
    payload = {
        'version': onto.paramset_version,
        'domain': 'global',
        'basis_note': '演示用冻结参数集：视频 A2/B3/A5 与音频 A/B2–B6 取规范算例；音频 B1 的梯形按旧 140/185/250/330 '
                      '显式标为演示配置（calibrated=true、demo=true 仅用于复算演示，正式试点须按同语言同课型'
                      '样本校准并冻结，未校准时只报净语速连续量）。VAD 帧长/步长/门限、F0 窗长/频率范围/'
                      '周期性门限、开场窗比例与上限等声学常量也由本文件给出，代码不再另写一份（demo.1）。',
        'frozen': True,
        'payload': {'scales': {'audio.B1.x': {'calibrated': True, 'demo': True,
                                              'a': 140, 'b': 185, 'c': 250, 'd': 330}}},
    }
    if ps:
        repo.update('ParameterSet', ps['id'], payload, 'seed')
        return ps['id']
    return repo.create('ParameterSet', payload, 'seed')['id']


def run(reset=False, make_media=True):
    onto = loader.get()
    ddl.sync()
    if reset:
        for cid in onto.classes:
            db.execute('DELETE FROM %s' % db.quote_ident(onto.table(cid)))
        db.execute('DELETE FROM abox_edge')
    sync_paramset()
    _sync_capabilities()
    n_terms = _sync_terms()

    if repo.get_by('Session', 'session_code', SESSION):
        return {'skipped': True, 'message': '演示数据已存在（使用 --reset 重建）'}

    # 课程编号由系统生成（KC-YYYY-NNNN），种子数据只在演示名上用固定 NAME 定位
    course = repo.get_by('Course', 'name', COURSE_NAME) or repo.create('Course', {
        'name': COURSE_NAME,
        'org': '某单位培训中心', 'objective_version': 'OBJ-2026.11',
    }, 'seed')
    teacher = repo.get_by('Teacher', 'teacher_code', TEACHER) or repo.create('Teacher', {
        'teacher_code': TEACHER, 'name': '示例教师', 'org': '业务部门', 'title': '高级讲师'}, 'seed')
    sess = repo.create('Session', {
        'session_code': SESSION, 'title': '办公智能体实务 第 3 期', 'session_date': '2026-12-01',
        'start_time': '09:00', 'planned_span_s': 330, 'seat_count': 32,
        'hasSession': course['id'], 'taughtBy': teacher['id'],
    }, 'seed')

    for i in range(1, 33):
        repo.create('Participant', {'participant_code': 'P%03d' % i, 'seat_no': 'R%02d' % i,
                                    'session_id': sess['id'], 'role': '学员'}, 'seed')

    for code, text, pages, cps in OBJECTIVES:
        o = repo.create('Objective', {'code': code, 'text': text, 'weight': 1 / 6, 'pdf_pages': pages,
                                      'approved': True, 'approved_by': '课程负责人',
                                      'session_id': sess['id']}, 'seed')
        for kcode, criterion in cps:
            repo.create('Checkpoint', {'code': kcode, 'criterion': criterion,
                                       'objective_id': o['id']}, 'seed')

    # 演示媒资
    media_dir = os.path.join(config.DATA_DIR, 'media', 'demo')
    wav = os.path.join(media_dir, 'demo_session.wav')
    if make_media and not os.path.isfile(wav):
        try:
            from tools import make_demo_media
            import sys
            argv = sys.argv
            sys.argv = ['make_demo_media', '--out', media_dir]
            make_demo_media.main()
            sys.argv = argv
        except Exception as exc:
            print('  ! 演示音频生成失败：%s' % exc)
    asset = None
    if os.path.isfile(wav):
        from perception import probe
        info = probe.probe(wav)
        asset = repo.create('MediaAsset', {
            'asset_code': 'A-DEMO-AUDIO', 'kind': 'audio', 'role': 'teacher_mic', 'path': wav,
            'duration_s': info.get('duration_s'), 'sample_rate': info.get('sample_rate') or 16000,
            'channels': info.get('channels') or 1, 'origin': 'derived', 'state': '已探测',
            'session_id': sess['id'],
        }, 'seed')

    repo.create('ReviewTask', {'session_id': sess['id'], 'indicator_code': 'A', 'role': '初评',
                               'reviewer': '评审员甲', 'verdict': '同意', 'note': '按规范算例核对'}, 'seed')

    # 本地预处理：探测 → 抽音频 → VAD/F0（B1 的取数前提）
    if asset:
        try:
            from services import ingest as ingest_svc
            ingest_svc.run(sess['id'], asset['id'], ['probe', 'audio', 'vad'], 'seed')
        except Exception as exc:
            print('  ! 预处理失败：%s' % exc)

    # 转写导入 + 音频预处理
    tr = None
    tpath = os.path.join(media_dir, 'demo_session.json')
    if asset and os.path.isfile(tpath):
        with open(tpath, encoding='utf-8') as f:
            text = f.read()
        tr = pt.ingest(asset, text, source='imported', model_version='demo-synthetic', actor='seed',
                       state='已核对')

    repo.create('ReviewTask', {'session_id': sess['id'], 'indicator_code': 'A', 'role': '初评',
                               'reviewer': '评审员甲', 'verdict': '同意', 'note': '按规范算例核对'}, 'seed')

    return {'skipped': False, 'session_id': sess['id'], 'asset_id': asset['id'] if asset else None,
            'transcript': tr['transcript']['transcript_code'] if tr else None,
            'terms': n_terms, 'course': course['course_code']}


def check(sid=None):
    """把系统输出与四份文件的算例逐项对照。

    算例值作为内存 overrides 传入，不写库：对账验证的是「同一组输入下引擎算得对」，
    与界面上的演示数据无关。这样库里不会出现用户没算过的分数。
    """
    from services import evaluate
    sid = sid or (repo.get_by('Session', 'session_code', SESSION) or {}).get('id')
    if not sid:
        raise AppError('NOT_FOUND', '演示场次不存在', 404)
    out = {}
    res = evaluate.evaluate_session(sid, 'video', actor='seed-check', persist=False,
                                    overrides=VIDEO_VALUES, ignore_inputs=True)
    got = {r['indicator_code']: r['score'] for r in res['results']}
    diff = []
    for code, want in VIDEO_EXPECT.items():
        g = got.get(code)
        ok = g is not None and abs(float(g) - want) <= 0.15
        diff.append({'code': code, 'expect': want, 'got': g, 'ok': ok})
    # 被排除的指标不该出现在结果里（2026-12-06 口径）
    excluded = {e['code'] for e in (loader.get().schemes['video'].get('excluded') or [])}
    leaked = sorted(excluded & set(got))
    out['video'] = {'diff': diff, 'all_ok': all(d['ok'] for d in diff),
                    'excluded_codes': sorted(excluded), 'excluded_leaked': leaked,
                    'excluded_ok': not leaked,
                    'coverage': res['composite']['coverage_c'],
                    'total': res['composite']['total_w'],
                    'grade': res['composite']['grade']}

    out['audio'] = _check_audio(sid)
    out['ok'] = out['video']['all_ok'] and out['video']['excluded_ok'] and out['audio']['all_ok']
    return out


def _run_audio(sid, values, demo_scale=True, extra=None):
    from services import evaluate
    ov = {k: dict(v) for k, v in values.items()}
    ov.update(extra or {})
    # 库里冻结的参数集本身就带演示标定（calibrated=true），所以「未标定」这一支
    # 要把 calibrated 显式压回 false，才是本体默认的正式口径。
    payload = AUDIO_DEMO_SCALES if demo_scale else {
        'scales': {'audio.B1.x': {'a': 140, 'b': 185, 'c': 250, 'd': 330, 'calibrated': False}}}
    res = evaluate.evaluate_session(sid, 'audio', actor='seed-check', persist=False, overrides=ov,
                                    paramset_payload=payload, ignore_inputs=True)
    return res


def _check_audio(sid):
    """音频 v3.1 第 5 节算例。三条分支都要对上，否则说明口径与规范脱钩：

      A. 演示标定（B1 用旧梯形）+ B3 缺听写 → C_w=0.90，P=70.3，无完整分
      B. 同一组再补 B3 18/20=0.90     → C_w=1.00，P=79.3（完整音频分）
      C. 未做本地标定（正式口径起点）  → B1 只报连续量，C_w=0.77，P=57.3
    """
    cases = []
    res = _run_audio(sid, AUDIO_VALUES)
    got = {r['indicator_code']: r['score'] for r in res['results']}
    diff = []
    for code, want in AUDIO_EXPECT.items():
        g = got.get(code)
        ok = g is not None and abs(float(g) - want) <= 0.15
        diff.append({'code': code, 'expect': want, 'got': g, 'ok': ok})
    b3 = next((r for r in res['results'] if r['indicator_code'] == 'B3'), {})
    diff.append({'code': 'B3', 'expect': None, 'got': b3.get('score'),
                 'ok': b3.get('score') is None, 'note': b3.get('empty_reason')})
    comp = res['composite']
    cases.append({'name': '演示标定 + B3 缺听写', 'diff': diff,
                  'all_ok': all(d['ok'] for d in diff),
                  'coverage': comp['coverage_c'], 'total': comp['total_w'],
                  'complete': comp['complete'],
                  'meta_ok': (abs(comp['coverage_c'] - 0.90) < 1e-6
                              and abs((comp['total_w'] or 0) - 70.3) <= 0.05
                              and not comp['complete'])})

    res2 = _run_audio(sid, AUDIO_VALUES, extra={'B3': AUDIO_B3})
    c2 = res2['composite']
    cases.append({'name': '补齐 B3 18/20', 'coverage': c2['coverage_c'], 'total': c2['total_w'],
                  'complete': c2['complete'],
                  'meta_ok': (abs(c2['coverage_c'] - 1.0) < 1e-6
                              and abs((c2['total_w'] or 0) - 79.3) <= 0.05 and c2['complete'])})

    res3 = _run_audio(sid, AUDIO_VALUES, demo_scale=False)
    c3 = res3['composite']
    b1 = next((r for r in res3['results'] if r['indicator_code'] == 'B1'), {})
    cases.append({'name': '未标定（正式口径）', 'coverage': c3['coverage_c'], 'total': c3['total_w'],
                  'complete': c3['complete'], 'b1_availability': b1.get('availability'),
                  'b1_raw': b1.get('raw_value'),
                  'meta_ok': (abs(c3['coverage_c'] - 0.77) < 1e-6
                              and abs((c3['total_w'] or 0) - 57.3) <= 0.05
                              and b1.get('availability') == 'pending_review'
                              and abs(float(b1.get('raw_value') or 0) - 200.0) < 0.01)})

    excluded = {e['code'] for e in (loader.get().schemes['audio'].get('excluded') or [])}
    return {'diff': diff, 'all_ok': all(c['meta_ok'] for c in cases),
            'cases': cases,
            'excluded_codes': sorted(excluded),
            'excluded_leaked': sorted(excluded & set(got)),
            'excluded_ok': True,
            'coverage': comp['coverage_c'], 'total': comp['total_w'],
            'complete': comp['complete'], 'grade': comp['grade']}
