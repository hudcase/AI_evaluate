#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""app.py — HTTP 入口

路由分四组：
  /api/ontology/*   本体：装载、浏览、校验、术语、指标、子图
  /api/entities/*   本体驱动的通用建档与增删查改（类名来自本体）
  /api/sessions/*   业务动作：预处理、转写、录入、评价、复核、发布、清单
  /api/db/*         数据库（只读查看 + 表说明 + 语句查看；不提供用户写 SQL）

启动：python backend/app.py   （或 launcher.py web）
"""
import json
import logging
import os
import sys
import time
import traceback
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn

BACKEND = os.path.dirname(os.path.abspath(__file__))
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)

import config  # noqa: E402
import db  # noqa: E402
import repo  # noqa: E402
from errors import AppError, bad_request, not_found  # noqa: E402
from http_kit import Request, Response, Router, fail, file_response, ok  # noqa: E402
from ontology import catalog, ddl, loader, validator  # noqa: E402
from services import evaluate, ingest, seed  # noqa: E402
from services import audio_a as audio_a_svc  # noqa: E402
from services import audio_units as audio_units_svc  # noqa: E402
from services import auto_flow as auto_flow_svc  # noqa: E402
from services import cloud as cloud_svc  # noqa: E402
from services import media as media_svc  # noqa: E402
from services import state as state_svc  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(message)s',
    handlers=[logging.FileHandler(os.path.join(config.LOG_DIR, 'app.log'), encoding='utf-8'),
              logging.StreamHandler()],
)
log = logging.getLogger('onto')

# 建表状态：MySQL 没起来时不要让整个进程崩掉——服务照样起，health 如实报错，
# 前端给提示；否则双击启动时窗口一闪就没了，用户只看到"打不开"。
DB_STATE = {'schema_ready': False, 'error': None, 'checked_at': 0.0}
_SCHEMA_RETRY_GAP = 5.0  # 失败后至少隔 5 秒再试，避免每请求都去打数据库

ROUTER = Router()


def route(method, pattern):
    def deco(fn):
        ROUTER.add(method, pattern, fn)
        return fn
    return deco


# ============ 基础 ============
@route('GET', '/api/health')
def health(req, p):
    onto = loader.get()
    ff, ffsrc = config.find_ffmpeg()
    info = {'app': 'OntoEval', 'version': onto.version, 'pid': os.getpid(),
            'db': db.info(), 'ffmpeg': bool(ff), 'ffmpeg_source': ffsrc,
            'data_dir': config.DATA_DIR, 'paramset_version': onto.paramset_version,
            'schemes': {d: s['scheme_version'] for d, s in onto.schemes.items()},
            'counts': onto.summary()['counts']}
    try:
        db.ping()
        info['db']['ok'] = True
        ensure_schema()
    except Exception as exc:
        info['db']['ok'] = False
        info['db']['error'] = str(exc)
        info['db']['fix'] = '启动 MySQL：backend/tools/mysql_ctl.py start'
    info['db']['schema_ready'] = bool(DB_STATE['schema_ready'])
    if not DB_STATE['schema_ready'] and DB_STATE['error']:
        info['db']['schema_error'] = DB_STATE['error']
    return ok(info)


@route('GET', '/api/capabilities')
def caps(req, p):
    return ok(capabilities_matrix())


def capabilities_matrix():
    from perception import capabilities
    return capabilities.matrix()


# ============ 本体 ============
@route('GET', '/api/ontology')
def ont(req, p):
    onto = loader.get()
    return ok({
        'summary': onto.summary(),
        'classes': [{'id': c['id'], 'label': c['label'], 'parent': c.get('parent'),
                     'comment': c.get('comment'), 'table': onto.table(c['id']),
                     'field_count': len(c.get('fields') or []),
                     'fields': c.get('fields') or []} for c in onto.tbox['classes']],
        'virtual': list(onto.virtual.values()),
        'relations': onto.relations,
        'axioms': list(onto.axioms.values()),
        'actions': list(onto.actions.values()),
        'params': onto.params,
        'terms': onto.terms.get('terms', []),
        'schemes': {d: {'scheme_version': sc['scheme_version'],
                        'indicator_count': len(sc['indicators']),
                        'scored_count': sum(1 for i in sc['indicators'] if float(i.get('weight') or 0) > 0),
                        'check_count': sum(1 for i in sc['indicators'] if not float(i.get('weight') or 0)),
                        'excluded_count': len(sc.get('excluded') or [])}
                    for d, sc in onto.schemes.items()},
    })


@route('GET', '/api/ontology/classes/{cid}')
def ont_class(req, p):
    onto = loader.get()
    c = onto.class_or_fail(p['cid'])
    return ok({'class': c, 'table': onto.table(c['id']),
               'relations_in': [r for r in onto.relations if r['range'] == c['id']],
               'relations_out': [r for r in onto.relations if r['domain'] == c['id']],
               'stored': [{'column': col, 'relation': rel, 'direction': d, 'target': o}
                          for col, rel, d, o in onto.stored_relations(c['id'])],
               'count': repo.count(c['id'])})


@route('GET', '/api/ontology/indicators')
def ont_ind(req, p):
    onto = loader.get()
    d = req.q('domain')
    if d:
        return ok({'domain': d, 'scheme': onto.scheme(d)})
    return ok({'schemes': onto.schemes, 'params': onto.params})


@route('GET', '/api/ontology/terms')
def ont_terms(req, p):
    return ok({'version': loader.get().terms.get('version'),
               'terms': loader.get().terms.get('terms', [])})


@route('GET', '/api/ontology/validate')
def ont_validate(req, p):
    return ok(validator.check_all(req.q('session')))


@route('GET', '/api/ontology/graph')
def ont_graph(req, p):
    cid = req.q('class')
    rid = req.q('id')
    if not cid or not rid:
        raise bad_request('需要 class 与 id 参数')
    return ok(repo.graph(cid, rid, depth=req.q_int('depth', 1)))


@route('POST', '/api/ontology/reload')
def ont_reload(req, p):
    onto = loader.reload()
    return ok({'reloaded': True, 'version': onto.version})


# ============ 通用 CRUD ============
@route('GET', '/api/entities/{cid}')
def ent_list(req, p):
    cid = p['cid']
    onto = loader.get()
    onto.class_or_fail(cid)
    filters = {k: v for k, v in req.query.items() if k not in ('limit', 'offset', 'order')}
    limit = max(1, min(req.q_int('limit', 50), 500))
    offset = max(0, req.q_int('offset', 0))
    rows = repo.list_(cid, filters, order=req.q('order'), limit=limit, offset=offset)
    return ok({'class': cid, 'table': onto.table(cid), 'total': repo.count(cid, filters),
               'limit': limit, 'offset': offset, 'rows': rows})


@route('POST', '/api/entities/{cid}')
def ent_create(req, p):
    return ok(repo.create(p['cid'], req.json, config.AUDIT_ACTOR))


@route('GET', '/api/entities/{cid}/{rid}')
def ent_get(req, p):
    row = repo.get(p['cid'], p['rid'])
    if not row:
        raise not_found('对象不存在')
    return ok(row)


@route('PUT', '/api/entities/{cid}/{rid}')
def ent_update(req, p):
    return ok(repo.update(p['cid'], p['rid'], req.json, config.AUDIT_ACTOR))


@route('PATCH', '/api/entities/{cid}/{rid}')
def ent_patch(req, p):
    return ok(repo.update(p['cid'], p['rid'], req.json, config.AUDIT_ACTOR))


@route('DELETE', '/api/entities/{cid}/{rid}')
def ent_delete(req, p):
    return ok(repo.delete(p['cid'], p['rid'], config.AUDIT_ACTOR, hard=req.q_bool('hard')))


@route('GET', '/api/entities/{cid}/{rid}/graph')
def ent_graph(req, p):
    return ok(repo.graph(p['cid'], p['rid'], depth=req.q_int('depth', 1)))


# ============ 场次业务 ============
def _session_or_404(sid):
    s = repo.get('Session', sid)
    if not s:
        raise not_found('场次不存在：%s' % sid)
    return s


@route('GET', '/api/sessions')
def sess_list(req, p):
    state_svc.refresh_all()
    filters = {k: v for k, v in req.query.items() if k not in ('limit', 'offset')}
    rows = repo.list_('Session', filters, order='session_date DESC', limit=min(req.q_int('limit', 50), 200))
    out = []
    for s in rows:
        evs = repo.list_('Evaluation', {'session_id': s['id']}, limit=10)
        out.append(dict(s, evaluations=[{'domain': e['domain'], 'coverage_c': e['coverage_c'],
                                         'total_w': e['total_w'], 'grade': e['grade'],
                                         'status': e['status']} for e in evs]))
    return ok({'rows': out, 'total': repo.count('Session', filters)})


@route('GET', '/api/sessions/{sid}/overview')
def sess_overview(req, p):
    sid = p['sid']
    state_svc.refresh_all()
    s = _session_or_404(sid)
    assets = repo.related('Session', sid, 'hasAsset')
    objs = repo.related('Session', sid, 'hasObjective')
    for o in objs:
        o['checkpoints'] = repo.related('Objective', o['id'], 'hasCheckpoint')
    results = repo.list_('IndicatorResult', {'session_id': sid}, limit=200)
    evs = repo.list_('Evaluation', {'session_id': sid}, limit=10)
    return ok({
        'session': s,
        'course': repo.get('Course', s.get('course_id')) if s.get('course_id') else None,
        'teacher': repo.get('Teacher', s.get('teacher_id')) if s.get('teacher_id') else None,
        'assets': assets, 'objectives': objs,
        'results': evaluate.annotate(results), 'evaluations': evs,
        'participants': repo.count('Participant', {'session_id': sid}),
        'evidence': repo.count('Evidence', {'session_id': sid}),
        'reviews': repo.list_('ReviewTask', {'session_id': sid}, limit=50),
    })


@route('GET', '/api/sessions/{sid}/readiness')
def sess_ready(req, p):
    d = req.q('domain', 'video')
    return ok(evaluate.readiness(p['sid'], d))


@route('POST', '/api/sessions/{sid}/evaluate')
def sess_eval(req, p):
    body = req.json
    domain = body.get('domain')
    if domain not in ('video', 'audio'):
        raise bad_request('domain 只能是 video 或 audio')
    return ok(evaluate.evaluate_session(p['sid'], domain, config.AUDIT_ACTOR, persist=True))


@route('POST', '/api/sessions/{sid}/auto-evaluate')
def sess_auto_eval(req, p):
    """一键跑完一个域的全流程：预处理 → 转写（缺则自动上云）→ 自动判级 → 聚焦时段
    → 逐项判定 → 评价 → 指标覆盖清单。

    默认异步：立刻返回 job 快照，前端轮询 `GET .../auto-evaluate/{jid}`。原因是缺转写时
    这一步会真的去跑云端 ASR（89 分钟的课切片要 5–8 分钟），同步 HTTP 只会让浏览器
    干等且看不到进度。`{sync: true}` 保留同步返回，给脚本与自检用。
    """
    _session_or_404(p['sid'])
    body = req.json or {}
    domain = body.get('domain') or 'audio'
    if domain not in ('video', 'audio'):
        raise bad_request('domain 只能是 video 或 audio')
    if body.get('sync'):
        return ok(auto_flow_svc.run(p['sid'], domain, config.AUDIT_ACTOR,
                                    force_preprocess=bool(body.get('force')),
                                    allow_asr=body.get('asr') is not False))
    return ok({'job': auto_flow_svc.start(p['sid'], domain, config.AUDIT_ACTOR,
                                          force_preprocess=bool(body.get('force')),
                                          allow_asr=body.get('asr') is not False)})


@route('GET', '/api/sessions/{sid}/auto-evaluate/{jid}')
def sess_auto_job(req, p):
    """一键流程的进度：steps 逐步追加，note 是当前正在做的那一步。"""
    return ok({'job': auto_flow_svc.status(p['jid'])})


@route('GET', '/api/sessions/{sid}/results')
def sess_results(req, p):
    sid = p['sid']
    _session_or_404(sid)
    filters = {'session_id': sid}
    if req.q('domain'):
        filters['domain'] = req.q('domain')
    rows = repo.list_('IndicatorResult', filters, limit=200)
    evs = repo.list_('Evaluation', {'session_id': sid}, limit=10)
    return ok({'results': evaluate.annotate(rows), 'evaluations': evs})


@route('POST', '/api/sessions/{sid}/inputs')
def sess_input(req, p):
    body = req.json
    code = body.get('indicator_code')
    var = body.get('var')
    if not code or not var:
        raise bad_request('需要 indicator_code 与 var')
    sid = p['sid']
    domain = body.get('domain') or req.q('domain') or ''
    _session_or_404(sid)
    payload = {'session_id': sid, 'domain': domain, 'indicator_code': code, 'var': var,
               'value': body.get('value'), 'unit': body.get('unit'),
               'source': body.get('source') or 'manual', 'note': body.get('note')}
    exist = db.one('SELECT id FROM e_input_value WHERE session_id=%s AND domain=%s '
                   'AND indicator_code=%s AND var=%s AND deleted_at IS NULL',
                   (sid, domain, code, var))
    if exist:
        return ok(repo.update('InputValue', exist['id'], payload, config.AUDIT_ACTOR))
    return ok(repo.create('InputValue', payload, config.AUDIT_ACTOR))


@route('POST', '/api/sessions/{sid}/inputs/bulk')
def sess_input_bulk(req, p):
    body = req.json
    code = body.get('indicator_code')
    values = body.get('values') or {}
    if not code or not isinstance(values, dict):
        raise bad_request('需要 indicator_code 与 values 对象')
    sid = p['sid']
    domain = body.get('domain') or req.q('domain') or ''
    out = []
    for var, v in values.items():
        out.append(_upsert_input(sid, domain, code, var, v,
                                 body.get('source') or 'manual', body.get('note')))
    return ok({'saved': out})


def _upsert_input(sid, domain, code, var, value, source, note=None):
    exist = db.one('SELECT id FROM e_input_value WHERE session_id=%s AND domain=%s '
                   'AND indicator_code=%s AND var=%s AND deleted_at IS NULL',
                   (sid, domain, code, var))
    payload = {'session_id': sid, 'domain': domain, 'indicator_code': code, 'var': var,
               'value': value, 'source': source, 'note': note}
    if exist:
        repo.update('InputValue', exist['id'], {'value': value, 'source': source, 'note': note}, config.AUDIT_ACTOR)
        return exist['id']
    return repo.create('InputValue', payload, config.AUDIT_ACTOR)['id']


@route('GET', '/api/sessions/{sid}/inputs')
def sess_inputs(req, p):
    filters = {'session_id': p['sid']}
    if req.q('domain'):
        filters['domain'] = req.q('domain')
    if req.q('indicator'):
        filters['indicator_code'] = req.q('indicator')
    return ok({'rows': repo.list_('InputValue', filters, limit=500)})


@route('POST', '/api/sessions/{sid}/assets/{aid}/preprocess')
def sess_preprocess(req, p):
    body = req.json or {}
    return ok(ingest.run(p['sid'], p['aid'], body.get('steps'), config.AUDIT_ACTOR,
                         force=bool(body.get('force'))))


@route('POST', '/api/sessions/{sid}/assets/{aid}/transcript')
def sess_transcript(req, p):
    sid, aid = p['sid'], p['aid']
    asset = repo.get('MediaAsset', aid)
    if not asset:
        raise not_found('媒体资产不存在')
    body = req.json
    text = body.get('text')
    if not text and body.get('path'):
        with open(body['path'], 'r', encoding='utf-8') as f:
            text = f.read()
    if not text:
        raise bad_request('需要 text 或 path')
    try:
        from perception import transcript as pt
        res = pt.ingest(asset, text, source=body.get('source') or 'imported',
                        fmt=body.get('format'), model_version=body.get('model_version') or '',
                        actor=config.AUDIT_ACTOR, state=body.get('state') or '候选')
    except ValueError as exc:
        raise bad_request(str(exc))
    repo.update('Session', sid, {}, config.AUDIT_ACTOR)
    return ok(res)


@route('GET', '/api/channels')
def channels_get(req, p):
    """三路能力现在走本地还是云端，以及两条路各自能不能用。

    前端「能力矩阵」页的切换按钮读这个接口；它同时给出「本地缺什么」，
    所以切到本地之前就能看出切过去会不会报错。
    """
    from services import channels as ch
    return ok(ch.status())


@route('POST', '/api/channels')
def channels_set(req, p):
    body = req.json
    module = (body.get('module') or '').strip()
    channel = (body.get('channel') or '').strip().lower()
    from services import channels as ch
    if module not in ch.MODULES:
        raise bad_request('module 只能是 %s' % ' / '.join(ch.MODULES))
    if channel not in ('local', 'cloud'):
        raise bad_request('channel 只能是 local 或 cloud')
    try:
        ch.set_channel(module, channel, config.AUDIT_ACTOR)
    except ValueError as exc:
        raise bad_request(str(exc))
    row = next((i for i in ch.status()['items'] if i['module'] == module), {})
    return ok({'module': module, 'channel': channel, 'row': row,
               'note': '已切换；此后新建的任务按新通道执行，已登记未发送的任务也跟着走'})


@route('GET', '/api/sessions/{sid}/slides')
def sess_slides(req, p):
    """课件文字：文本层抽到哪、还缺哪几页、上次识别结果。

    这里不构造载荷、不发请求——只回答「现在有什么、还差什么、上次跑成什么样」。
    真正发请求仍然只有 `POST /api/cloud/tasks/{tid}/send` 一个出口。
    """
    from services import cloud as cs
    from services import cloud_ocr as co
    sid = p['sid']
    if not repo.get('Session', sid):
        raise not_found('场次不存在')
    try:
        pl = co.plan(sid)
    except Exception as exc:
        pl = {'assets': [], 'error': str(exc)}
    assets = []
    for a in pl.get('assets') or []:
        try:
            doc = co.load_text({'asset_code': a['asset_code']})
        except Exception:
            doc = {}
        pages = doc.get('pages') or []
        assets.append(dict(a, samples=[{'page': pg.get('page'), 'source': pg.get('source'),
                                        'chars': pg.get('chars'),
                                        'preview': (pg.get('text') or '')[:180]}
                                       for pg in pages[:6]]))
    done = [t for t in cs.list_tasks(sid, 'ocr') if t.get('state') == '已回填']
    t = done[0] if done else None
    body = ((t or {}).get('result') or {}).get('body') or {}
    task = None
    if t:
        task = {'id': t.get('id'), 'state': t.get('state'), 'created_at': t.get('created_at'),
                'provider': body.get('provider'), 'model': body.get('model'),
                'pages_requested': body.get('pages_requested'), 'pages_ocr': body.get('pages_ocr'),
                'chars': body.get('chars'), 'elapsed_s': body.get('elapsed_s'),
                'usage': body.get('usage'), 'read_ref': body.get('read_ref')}
    return ok({'plan': pl, 'assets': assets, 'task': task})


# ---- 音频 A：目标/检查点等级证据 + 聚焦时段（A 的取数入口）----
# a_j/c_jk 不再走 InputValue 输入框：等级落在带时码的 Evidence 上，F 落在 Segment(focus)。
# 这四个接口就是 A 面板的全部入口，折算仍由 indicators.calculators.audio_a_facts 做。
@route('GET', '/api/sessions/{sid}/audio/a')
def sess_audio_a(req, p):
    _session_or_404(p['sid'])
    return ok(audio_a_svc.view(p['sid']))


@route('POST', '/api/sessions/{sid}/audio/a/grades')
def sess_audio_a_grades(req, p):
    _session_or_404(p['sid'])
    body = req.json or {}
    return ok(audio_a_svc.save_grades(p['sid'], body.get('items'), config.AUDIT_ACTOR))


@route('POST', '/api/sessions/{sid}/audio/a/segments')
def sess_audio_a_segments(req, p):
    _session_or_404(p['sid'])
    body = req.json or {}
    return ok(audio_a_svc.save_segments(p['sid'], body.get('segments'), config.AUDIT_ACTOR))


@route('GET', '/api/sessions/{sid}/audio/a/segments/suggest')
def sess_audio_a_seg_suggest(req, p):
    """自动切候选聚焦时段（只读、不写库）：按「有教师讲授」的窗切，默认标 R。"""
    _session_or_404(p['sid'])
    return ok(audio_a_svc.suggest_segments(p['sid'], req.query.get('window_s')))


# ---- 音频 B2/B3/B4/B5/C1：评分单元明细（x 由明细汇总，不给人拍总数）----
@route('GET', '/api/sessions/{sid}/audio/units')
def sess_audio_units(req, p):
    _session_or_404(p['sid'])
    return ok(audio_units_svc.view(p['sid'], req.query.get('indicator')))


@route('GET', '/api/sessions/{sid}/audio/units/suggest')
def sess_audio_units_suggest(req, p):
    """候选明细骨架（只读不写库）：只铺时码/参考词次/线索，等级留空由人判。"""
    _session_or_404(p['sid'])
    return ok(audio_units_svc.suggest(p['sid'], req.query.get('indicator_code')))


@route('POST', '/api/sessions/{sid}/audio/units')
def sess_audio_units_save(req, p):
    _session_or_404(p['sid'])
    body = req.json or {}
    return ok(audio_units_svc.save(p['sid'], body.get('indicator_code'),
                                   body.get('units'), config.AUDIT_ACTOR))


@route('POST', '/api/sessions/{sid}/audio/a/auto')
def sess_audio_a_auto(req, p):
    """跑一次自动判级（转写 + 课件）。结果写成 reviewer=auto 的证据，人工证据优先。"""
    _session_or_404(p['sid'])
    return ok(audio_a_svc.run_auto(p['sid'], config.AUDIT_ACTOR))


@route('GET', '/api/sessions/{sid}/retrieval')
def sess_retrieval(req, p):
    """检查点召回：最近一次 embedding 任务的结果 + 这次要送多少。

    召回结果**只读**：它存在任务 JSON 里，不写 InputValue、不改 c_jk。
    这个接口把「跑过的结果」和「再跑一次的成本」一起给前端，省得人来回翻任务页。
    """
    from services import cloud as cs
    from services import cloud_embedding as ce
    sid = p['sid']
    if not repo.get('Session', sid):
        raise not_found('场次不存在')
    done = [t for t in cs.list_tasks(sid, 'embedding') if t.get('state') == '已回填']
    t = done[0] if done else None
    body = ((t or {}).get('result') or {}).get('body') or {}
    try:
        pl = ce.plan(sid)
    except Exception as exc:
        pl = {'error': str(exc)}
    task = None
    if t:
        task = {'id': t.get('id'), 'state': t.get('state'), 'created_at': t.get('created_at'),
                'model': body.get('model'), 'provider': body.get('provider'),
                'blocks': body.get('blocks'), 'truncated': body.get('truncated'),
                'elapsed_s': body.get('elapsed_s'), 'usage': body.get('usage'),
                'note': body.get('note')}
    return ok({'plan': pl, 'task': task, 'candidates': body.get('candidates') or []})


@route('GET', '/api/sessions/{sid}/manifest')
def sess_manifest(req, p):
    return ok(ingest.manifest(p['sid'], config.AUDIT_ACTOR))


@route('POST', '/api/sessions/{sid}/roi/approve')
def sess_roi(req, p):
    sid = p['sid']
    body = req.json
    aid = body.get('asset_id')
    assets = [repo.get('MediaAsset', aid)] if aid else repo.related('Session', sid, 'hasAsset')
    done = []
    for a in assets:
        if not a or a.get('kind') != 'video':
            continue
        roi_dir = os.path.join(config.DERIVED_DIR, a.get('asset_code') or a['id'], 'roi')
        path = frames_approve(roi_dir, bool(body.get('confirmed')), config.AUDIT_ACTOR, body.get('note', ''))
        done.append({'asset': a['asset_code'], 'confirmed': bool(body.get('confirmed')), 'file': path})
    repo.audit(config.AUDIT_ACTOR, 'roi_approve', 'Session', sid,
               {'confirmed': bool(body.get('confirmed')), 'assets': len(done)})
    return ok({'assets': done})


def frames_approve(roi_dir, confirmed, actor, note):
    from perception import frames
    return frames.approve_roi(roi_dir, confirmed, actor, note)


@route('GET', '/api/sessions/{sid}/segments')
def sess_segments(req, p):
    return ok({'rows': repo.list_('Segment', {'session_id': p['sid']}, limit=500)})


@route('POST', '/api/sessions/{sid}/review')
def sess_review(req, p):
    sid = p['sid']
    body = req.json
    for k in ('indicator_code', 'role', 'reviewer'):
        if not body.get(k):
            raise bad_request('需要 %s' % k)
    payload = {'session_id': sid, 'indicator_code': body['indicator_code'], 'role': body['role'],
               'reviewer': body['reviewer'], 'verdict': body.get('verdict') or '同意',
               'note': body.get('note')}
    first = db.one("SELECT * FROM e_review_task WHERE session_id=%s AND indicator_code=%s AND role='初评' "
                   'AND deleted_at IS NULL', (sid, payload['indicator_code']))
    if payload['role'] == '复核' and first and first.get('reviewer') == payload['reviewer']:
        raise AppError('AXIOM_VIOLATION', '初评与复核不得为同一人（AX10）', 422)
    return ok(repo.create('ReviewTask', payload, config.AUDIT_ACTOR))


@route('POST', '/api/sessions/{sid}/publish')
def sess_publish(req, p):
    sid = p['sid']
    domain = req.json.get('domain')
    ev = db.one('SELECT * FROM e_evaluation WHERE session_id=%s AND domain=%s AND deleted_at IS NULL', (sid, domain))
    if not ev:
        raise not_found('该域尚未计算评价')
    bad = [v for v in validator.check_all(sid)['violations']
           if v['level'] == 'error' and v['axiom'] in ('AX03', 'AX05', 'AX06')]
    if bad:
        raise AppError('AXIOM_VIOLATION', '存在阻塞发布的公理违反，先修正再发布', 422, bad)
    repo.update('Evaluation', ev['id'], {'status': '已发布'}, config.AUDIT_ACTOR)
    state_svc.refresh_all()
    return ok({'published': True, 'evaluation': ev['evaluation_code']})


@route('POST', '/api/sessions/{sid}/withdraw')
def sess_withdraw(req, p):
    sid = p['sid']
    domain = req.json.get('domain')
    ev = db.one('SELECT * FROM e_evaluation WHERE session_id=%s AND domain=%s AND deleted_at IS NULL', (sid, domain))
    if not ev:
        raise not_found('该域尚未计算评价')
    repo.update('Evaluation', ev['id'], {'status': '已撤回'}, config.AUDIT_ACTOR)
    return ok({'withdrawn': True, 'evaluation': ev['evaluation_code']})


@route('GET', '/api/evaluations')
def evals(req, p):
    filters = {k: v for k, v in req.query.items() if k not in ('limit', 'offset')}
    return ok({'rows': repo.list_('Evaluation', filters, limit=req.q_int('limit', 100))})


# ============ 课程：建档、场次关联、整体评价 ============
def _course_or_404(cid):
    c = repo.get('Course', cid)
    if not c:
        raise not_found('课程不存在：%s' % cid)
    return c


@route('GET', '/api/courses')
def courses(req, p):
    state_svc.refresh_all()
    return ok(evaluate.course_list(req.q('q') or None))


@route('GET', '/api/courses/{cid}')
def course_detail(req, p):
    state_svc.refresh_all()
    return ok(evaluate.course_overview(p['cid']))


@route('POST', '/api/courses')
def course_create(req, p):
    body = req.json or {}
    row = repo.create('Course', body, config.AUDIT_ACTOR)
    repo.audit(config.AUDIT_ACTOR, 'register_course', 'Course', row['id'],
               {'course_code': row.get('course_code')})
    return ok(row)


@route('POST', '/api/courses/{cid}/evaluate')
def course_evaluate(req, p):
    """课程整体评价：默认两域各出一条；也可只算一域。

    按课时（planned_span_s）加权，不做跨域合成——视频 W 与音频 P 各自成条（AX17）。
    """
    cid = p['cid']
    _course_or_404(cid)
    body = req.json or {}
    dom = body.get('domain')
    domains = [dom] if dom else ['video', 'audio']
    for d in domains:
        if d not in ('video', 'audio'):
            raise bad_request('domain 只能是 video 或 audio')
    out = {}
    for d in domains:
        out[d] = evaluate.evaluate_course(cid, d, config.AUDIT_ACTOR, persist=True)
    return ok({'course_id': cid, 'domains': out,
               'note': '课程级只做按课时加权汇总，不合成跨域总分（AX17）；缺测场次不补零。'})


@route('GET', '/api/courses/{cid}/results')
def course_results(req, p):
    cid = p['cid']
    _course_or_404(cid)
    rows = [e for e in repo.list_('Evaluation', {'course_id': cid}, limit=10)
            if e.get('session_id') is None]
    if req.q('domain'):
        rows = [e for e in rows if e['domain'] == req.q('domain')]
    return ok({'course_id': cid, 'evaluations': rows})


@route('POST', '/api/courses/{cid}/sessions')
def course_attach(req, p):
    """把场次纳入 / 移出课程。只改 Session.course_id 与边表，不动其他数据。"""
    cid = p['cid']
    course = _course_or_404(cid)
    body = req.json or {}
    ids = body.get('session_ids') or ([body['session_id']] if body.get('session_id') else [])
    if not ids:
        raise bad_request('需要 session_ids')
    action = (body.get('action') or 'attach').lower()
    if action not in ('attach', 'detach'):
        raise bad_request('action 只能是 attach 或 detach')
    done, failed = [], []
    for sid in ids:
        s = repo.get('Session', sid)
        if not s:
            failed.append({'session_id': sid, 'error': '场次不存在'})
            continue
        if action == 'attach' and s.get('course_id') and s['course_id'] != cid:
            other = (repo.get('Course', s['course_id']) or {}).get('course_code') or s['course_id']
            failed.append({'session': s.get('session_code'),
                           'error': '该场次已归属课程 %s；如需改挂请先移出' % other})
            continue
        target = cid if action == 'attach' else None
        repo.update('Session', sid, {'hasSession': target}, config.AUDIT_ACTOR)
        done.append({'session': s.get('session_code'), 'session_id': sid})
    repo.audit(config.AUDIT_ACTOR, 'course_' + action, 'Course', cid,
               {'done': [d['session'] for d in done], 'failed': failed})
    return ok({'course': course.get('course_code'), 'action': action,
               'done': done, 'failed': failed, 'count': len(done)})


# ============ 媒资上传 / 批量删除 ============
def _truthy(v, default=False):
    if v is None or v == '':
        return default
    return str(v).lower() in ('1', 'true', 'yes', 'on')


@route('POST', '/api/sessions/{sid}/assets/upload')
def sess_assets_upload(req, p):
    """批量上传：multipart/form-data，文件字段名 files（可多个），可选 kind/role/auto/steps/force。"""
    sid = p['sid']
    _session_or_404(sid)
    if not req.is_multipart:
        raise bad_request('上传需用 multipart/form-data，文件字段名 files；批量登记本机文件请用 POST /api/sessions/{sid}/assets')
    cap = config.MAX_UPLOAD_MB * 1024 * 1024
    if req.content_length > cap:
        raise AppError('UPLOAD_TOO_LARGE',
                       '本次请求 %.1f MB 超过上限 %d MB（可设 ONTO_MAX_UPLOAD_MB 调整）'
                       % (req.content_length / 1024.0 / 1024.0, config.MAX_UPLOAD_MB), 413)
    dest = os.path.join(config.UPLOAD_DIR, sid, '_tmp')
    parsed = req.parse_multipart(dest, max_file_bytes=cap)
    files = parsed.get('files') or []
    fields = parsed.get('fields') or {}
    if not files:
        raise bad_request('没有收到文件（字段名用 files）')
    steps = [s.strip() for s in (fields.get('steps') or '').split(',') if s.strip()] or None
    res = media_svc.upload(sid, files, fields, auto=_truthy(fields.get('auto'), True),
                           steps=steps, force=_truthy(fields.get('force')))
    try:
        if os.path.isdir(dest) and not os.listdir(dest):
            os.rmdir(dest)
    except Exception:
        pass
    return ok(res)


@route('POST', '/api/sessions/{sid}/assets')
def sess_assets_register(req, p):
    """批量登记本机已有文件（不复制、不动源文件，AX15）。body: {paths:[], kind?, role?, auto?}"""
    body = req.json
    paths = body.get('paths') or []
    if isinstance(paths, str):
        paths = [p for p in paths.splitlines() if p.strip()]
    return ok(media_svc.register_paths(p['sid'], paths, body.get('kind'), body.get('role'),
                                       auto=_truthy(body.get('auto'))))


@route('DELETE', '/api/sessions/{sid}/assets')
def sess_assets_delete(req, p):
    """批量删除。body: {ids:[...], hard?:bool, remove_files?:bool(默认 true，仅对上传副本生效)}"""
    try:
        body = req.json
    except AppError:
        body = {}
    ids = body.get('ids') or [x for x in (req.q('ids') or '').split(',') if x]
    return ok(media_svc.delete_many(p['sid'], list(ids),
                                    hard=_truthy(body.get('hard')),
                                    remove_files=_truthy(body.get('remove_files'), True)))


@route('DELETE', '/api/assets/{aid}')
def asset_delete(req, p):
    a = repo.get('MediaAsset', p['aid'])
    if not a:
        raise not_found('媒体资产不存在')
    return ok(media_svc.delete_many(a['session_id'], [a['id']],
                                    hard=req.q_bool('hard'),
                                    remove_files=req.q_bool('remove_files', True)))


@route('GET', '/api/sessions/{sid}/transcripts')
def sess_transcripts(req, p):
    """场次下所有转写及状态。候选（含云端 ASR 回填）不参与计分，必须核对后才可用。"""
    out = []
    for a in repo.related('Session', p['sid'], 'hasAsset'):
        for t in repo.related('MediaAsset', a['id'], 'hasTranscript'):
            out.append(dict(t, asset_code=a.get('asset_code'),
                            utterances=repo.count('Utterance', {'transcript_id': t['id']})))
    return ok({'rows': out, 'pending': [x for x in out if x.get('state') == '候选']})


@route('POST', '/api/sessions/{sid}/transcripts/{tid}/check')
def sess_transcript_check(req, p):
    t = repo.get('Transcript', p['tid'])
    if not t:
        raise not_found('转写不存在')
    if t.get('state') == '已冻结':
        raise bad_request('已冻结的转写不能再改状态')
    body = req.json
    want = body.get('state') or '已核对'
    if want not in ('候选', '已核对', '已冻结'):
        raise bad_request('state 只能是 候选 / 已核对 / 已冻结')
    res = repo.update('Transcript', p['tid'], {'state': want}, config.AUDIT_ACTOR)
    repo.audit(config.AUDIT_ACTOR, 'check_transcript', 'Transcript', p['tid'],
               {'from': t.get('state'), 'to': want, 'note': body.get('note')})
    return ok(res)


@route('POST', '/api/sessions/{sid}/assets/preprocess')
def sess_assets_preprocess(req, p):
    """批量预处理。body: {ids?:[], steps?:[], force?:bool}；ids 省略则处理全部资产。"""
    body = req.json
    ids = body.get('ids') or None
    steps = body.get('steps') or None
    return ok(media_svc.preprocess_many(p['sid'], ids, steps, force=_truthy(body.get('force'))))


# ============ 上云接口（预留） ============
@route('GET', '/api/cloud/status')
def cloud_status(req, p):
    return ok(dict(cloud_svc.status(), module_count=len(cloud_svc.MODULES)))


@route('GET', '/api/sessions/{sid}/cloud/payload')
def cloud_payload(req, p):
    """预览上云载荷（不发送、不登记）。缺项时 422 并把缺什么返回。"""
    module = req.q('module', 'asr')
    return ok(cloud_svc.build_payload(p['sid'], req.q('domain', 'video'), module))


@route('POST', '/api/cloud/tasks')
def cloud_task_create(req, p):
    body = req.json
    sid = body.get('session_id')
    if not sid:
        raise bad_request('需要 session_id')
    return ok(cloud_svc.create_task(sid, body.get('domain') or 'video',
                                    body.get('module') or 'asr', body.get('note'),
                                    body.get('asset_id')))


@route('GET', '/api/cloud/tasks')
def cloud_tasks(req, p):
    rows = cloud_svc.list_tasks(req.q('session_id'), req.q('module'))
    return ok({'rows': rows, 'total': len(rows)})


@route('GET', '/api/cloud/tasks/{tid}')
def cloud_task(req, p):
    return ok(cloud_svc.get_task(p['tid']))


@route('POST', '/api/cloud/tasks/{tid}/result')
def cloud_task_result(req, p):
    return ok(cloud_svc.ingest_result(p['tid'], req.json))


@route('POST', '/api/cloud/tasks/{tid}/cancel')
def cloud_task_cancel(req, p):
    return ok(cloud_svc.cancel(p['tid']))


@route('POST', '/api/cloud/tasks/{tid}/send')
def cloud_task_send(req, p):
    """把 asr 任务送到 Paraformer。唯一会发网络请求的接口；未配置时 409 且不发请求。"""
    return ok(cloud_svc.send_task(p['tid']))


# ============ 派生文件 ============
@route('GET', '/api/assets/{aid}/derived/{name}')
def asset_derived(req, p):
    a = repo.get('MediaAsset', p['aid'])
    if not a:
        raise not_found('媒体资产不存在')
    base = os.path.join(config.DERIVED_DIR, a.get('asset_code') or a['id'])
    path = os.path.join(base, p['name'])
    if not os.path.abspath(path).startswith(os.path.abspath(base)) or not os.path.isfile(path):
        raise not_found('派生文件不存在')
    r = file_response(path)
    r.headers.append(('Cache-Control', 'no-cache'))
    return r


@route('GET', '/api/assets/{aid}/frames')
def asset_frames(req, p):
    a = repo.get('MediaAsset', p['aid'])
    if not a:
        raise not_found('媒体资产不存在')
    base = os.path.join(config.DERIVED_DIR, a.get('asset_code') or a['id'],
                        'frames_masked' if req.q_bool('masked', True) else 'frames')
    if not os.path.isdir(base):
        raise not_found('尚未抽帧')
    files = sorted(f for f in os.listdir(base) if f.lower().endswith('.jpg'))
    if not files:
        raise not_found('没有可用帧')
    i = max(0, min(req.q_int('index', 0), len(files) - 1))
    r = file_response(os.path.join(base, files[i]))
    r.headers.append(('X-Frame-Index', str(i)))
    r.headers.append(('X-Frame-Total', str(len(files))))
    return r


# ============ 统计 ============
@route('GET', '/api/stats')
def stats(req, p):
    onto = loader.get()
    counts = {c: repo.count(c) for c in onto.classes}
    evs = repo.list_('Evaluation', {}, limit=500)
    by_grade = {}
    for e in evs:
        by_grade[e.get('grade') or '—'] = by_grade.get(e.get('grade') or '—', 0) + 1
    viol = validator.check_all()['summary']
    caps = capabilities_matrix()['summary']
    return ok({'counts': counts, 'evaluations': len(evs), 'by_grade': by_grade,
               'axioms': viol, 'capabilities': caps,
               'ontology': onto.summary()})


# ============ 数据库（只读查看 + 表说明） ============
@route('GET', '/api/db/info')
def db_info(req, p):
    info = db.info()
    try:
        info['ok'] = db.ping()
        info['version'] = db.scalar('SELECT VERSION()')
    except Exception as exc:
        info['ok'] = False
        info['error'] = str(exc)
    return ok(info)


@route('GET', '/api/db/tables')
def db_tables(req, p):
    rows = db.rows("SELECT TABLE_NAME AS name, TABLE_ROWS AS rows_est, TABLE_COMMENT AS comment "
                   "FROM information_schema.TABLES WHERE TABLE_SCHEMA=%s ORDER BY TABLE_NAME", (config.MYSQL_DB,))
    onto = loader.get()
    label = {onto.table(c): c for c in onto.classes}
    # 只列本体生成的表与边表：库里若有历史遗留表，点到它会 400「只允许查看…」，
    # 那种报错对用户毫无意义——不如一开始就不放进清单。
    rows = [r for r in rows if r['name'] in label or r['name'] == 'abox_edge']
    for r in rows:
        r['class'] = label.get(r['name'])
        r['actual_rows'] = int(db.scalar('SELECT COUNT(*) FROM %s' % db.quote_ident(r['name'])) or 0)
    return ok({'tables': rows})


@route('GET', '/api/db/tables/{t}/rows')
def db_rows(req, p):
    t = p['t']
    known = [loader.get().table(c) for c in loader.get().classes] + ['abox_edge']
    if t not in known:
        raise bad_request('只允许查看本体生成的表与边表')
    doc = catalog.table_doc(t)
    if not doc:
        raise not_found('没有这张表的说明：%s' % t)
    limit = max(1, min(req.q_int('limit', 50), 500))
    offset = max(0, req.q_int('offset', 0))
    rows = db.rows('SELECT * FROM %s ORDER BY created_at DESC LIMIT %%s OFFSET %%s' % db.quote_ident(t), (limit, offset))
    return ok({'table': t, 'rows': rows, 'total': int(db.scalar('SELECT COUNT(*) FROM %s' % db.quote_ident(t)) or 0),
               'limit': limit, 'offset': offset,
               'doc': doc, 'statements': catalog.statements(t, limit, offset)})


# ============ 静态资源 ============
def static(req, p):
    rel = req.path.lstrip('/') or 'index.html'
    if rel.startswith('api/'):
        raise not_found('接口不存在：/%s' % rel)
    base = os.path.abspath(config.FRONTEND_DIR)
    path = os.path.abspath(os.path.join(base, rel))
    if not path.startswith(base):
        raise AppError('FORBIDDEN', '非法路径', 403)
    if os.path.isdir(path):
        path = os.path.join(path, 'index.html')
    if not os.path.isfile(path):
        path = os.path.join(base, 'index.html')
    r = file_response(path)
    r.headers.append(('Cache-Control', 'no-cache'))
    return r


class Handler(BaseHTTPRequestHandler):
    server_version = 'OntoEval/1.0'
    protocol_version = 'HTTP/1.1'

    def _dispatch(self, method):
        try:
            length = int(self.headers.get('Content-Length') or 0)
            ctype = (self.headers.get('Content-Type') or '').lower()
            if ctype.startswith('multipart/form-data'):
                # 上传可能是几百 MB 的视频：不整块读，交原始流给路由自己边读边落盘
                req = Request(method, self.path, dict(self.headers), b'', self.client_address[0],
                              stream=self.rfile, content_length=length)
            else:
                body = self.rfile.read(length) if length else b''
                req = Request(method, self.path, dict(self.headers), body, self.client_address[0])
            handler, params = ROUTER.match(method, req.path)
            if handler is None:
                if method == 'GET':
                    resp = static(req, {})
                else:
                    raise not_found('接口不存在：%s' % req.path)
            else:
                req.params = params
                if req.path.startswith('/api/') and req.path not in ('/api/health', '/api/capabilities'):
                    # MySQL 可能是启动后才起来的：每次请求有机会补一次建表
                    ensure_schema()
                    if not DB_STATE['schema_ready']:
                        raise AppError('DB_NOT_READY',
                                       '数据库未就绪，无法读写：%s' % DB_STATE['error'], 503)
                resp = handler(req, params)
                if resp is None:
                    resp = ok()
        except AppError as exc:
            resp = fail(exc)
        except FileNotFoundError as exc:
            resp = fail(AppError('FILE_NOT_FOUND', '文件不存在：%s' % exc, 404))
        except Exception as exc:  # 兜底：不把栈回给浏览器，写到日志
            log.error('unhandled: %s\n%s', exc, traceback.format_exc())
            resp = fail(AppError('INTERNAL_ERROR', '%s: %s' % (type(exc).__name__, exc), 500))
        finally:
            try:
                db.close()
            except Exception:
                pass
        data = resp.to_bytes()
        try:
            self.send_response(resp.status)
            self.send_header('Content-Type', resp.content_type)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Access-Control-Allow-Origin', '*')
            for k, v in resp.headers:
                self.send_header(k, v)
            self.end_headers()
            if method != 'HEAD':
                self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        self._dispatch('GET')

    def do_POST(self):
        self._dispatch('POST')

    def do_PUT(self):
        self._dispatch('PUT')

    def do_PATCH(self):
        self._dispatch('PATCH')

    def do_DELETE(self):
        self._dispatch('DELETE')

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET,POST,PUT,PATCH,DELETE,OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')
        self.send_header('Content-Length', '0')
        self.end_headers()

    def log_message(self, fmt, *args):
        if os.environ.get('ONTO_VERBOSE'):
            log.info('%s %s', self.address_string(), fmt % args)


def ensure_schema(force=False):
    """建表/补列。失败不抛，只把状态记下来，返回 bool。"""
    now = time.time()
    if not force and DB_STATE['schema_ready']:
        return True
    if not force and now - DB_STATE['checked_at'] < _SCHEMA_RETRY_GAP:
        return DB_STATE['schema_ready']
    DB_STATE['checked_at'] = now
    try:
        ddl.sync()
        DB_STATE['schema_ready'] = True
        DB_STATE['error'] = None
        return True
    except Exception as exc:
        DB_STATE['schema_ready'] = False
        DB_STATE['error'] = '%s: %s' % (type(exc).__name__, exc)
        return False


def serve(host=None, port=None):
    host = host or config.HOST
    port = int(port or config.PORT)
    if ensure_schema(force=True):
        print('建表校验通过（%d 类 / %d 表）' % (
            len(loader.get().classes), len(ddl.existing_tables()))) 
    else:
        print('警告：数据库未就绪，未能校验表结构 —— %s' % DB_STATE['error'])
        print('      服务仍会启动，但列表/录入类接口会失败。修法：')
        print('      1) python backend/tools/mysql_ctl.py start')
        print('      2) 若 MySQL 已起，检查库 %s 与账号 %s（见 backend/config.py）'
              % (config.MYSQL_DB, config.MYSQL_USER))
        print('      修好 MySQL 后无需重启服务，下一次请求会自动重试建表。')
    httpd = ThreadingHTTPServer((host, port), Handler)
    print('OntoEval 已启动：http://%s:%d' % (host, port))
    print('本体版本 %s；参数集 %s' % (loader.get().version, loader.get().paramset_version))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print('\n收到中断，正在退出')
    finally:
        httpd.server_close()


if __name__ == '__main__':
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument('--host', default=None)
    ap.add_argument('--port', type=int, default=None)
    ap.add_argument('--init-db', action='store_true', help='建表后再启动')
    args = ap.parse_args()
    if args.init_db:
        print(json.dumps(ddl.sync(verbose=True), ensure_ascii=False))
    serve(args.host, args.port)
