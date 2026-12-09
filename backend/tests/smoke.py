#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/smoke.py — 接口冒烟

不依赖第三方测试框架：起服务前需已运行 app.py，或直接 `python backend/tests/smoke.py --spawn`
由脚本自己起一个实例（默认这种，最省事）。

覆盖：
  基础/本体（12） 通用 CRUD（10） 场次业务（14） 数据库控制台（6） 静态与错误（5）
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.path.dirname(HERE)
ROOT = os.path.dirname(BACKEND)
sys.path.insert(0, BACKEND)

import config  # noqa: E402


def http(method, path, body=None, base=None, expect=200, raw=False):
    import http.client
    conn = http.client.HTTPConnection('127.0.0.1', PORT, timeout=30)
    headers = {'Content-Type': 'application/json'}
    data = json.dumps(body, ensure_ascii=False).encode('utf-8') if body is not None else None
    conn.request(method, path, body=data, headers=headers)
    r = conn.getresponse()
    payload = r.read()
    conn.close()
    ok = (r.status == expect)
    if raw:
        return ok, payload[:200]
    try:
        js = json.loads(payload.decode('utf-8')) if payload else {}
    except Exception:
        js = {'raw': payload[:200].decode('utf-8', 'replace')}
    return ok, js


PORT = int(os.environ.get('ONTO_TEST_PORT', '8788'))
CASES = []


def case(name, fn):
    CASES.append((name, fn))
    return fn


def need(js, key=None):
    if not js.get('ok'):
        raise AssertionError('接口返回失败：%s' % json.dumps(js, ensure_ascii=False)[:300])
    if key:
        d = js.get('data') or {}
        if key not in d:
            raise AssertionError('缺少字段 %s' % key)
    return js.get('data')


case('health', lambda: need(http('GET', '/api/health')[1], 'db'))


case('capabilities', lambda: need(http('GET', '/api/capabilities')[1], 'items'))


case('ontology', lambda: need(http('GET', '/api/ontology')[1], 'classes'))


case('ontology_class', lambda: need(http('GET', '/api/ontology/classes/Session')[1], 'stored'))


case('ontology_indicators_video', lambda: _len(http('GET', '/api/ontology/indicators?domain=video'), 3))


case('ontology_indicators_audio', lambda: _len(http('GET', '/api/ontology/indicators?domain=audio'), 8))


case('ontology_terms', lambda: need(http('GET', '/api/ontology/terms')[1], 'terms'))


case('ontology_validate', lambda: need(http('GET', '/api/ontology/validate')[1], 'violations'))


case('ontology_graph', lambda: need(http('GET', '/api/ontology/graph?class=Session&id=' + SID())[1], 'nodes'))


case('stats', lambda: need(http('GET', '/api/stats')[1], 'counts'))


case('db_info', lambda: need(http('GET', '/api/db/info')[1], 'version'))


case('db_tables', lambda: need(http('GET', '/api/db/tables')[1], 'tables'))


case('entity_list', lambda: need(http('GET', '/api/entities/Course')[1], 'rows'))


case('entity_create', lambda: _crud())


case('entity_update', lambda: _update())


case('entity_delete', lambda: _delete())


case('entity_bad_field', lambda: _bad_field())


case('entity_not_found', lambda: _nf())


case('session_overview', lambda: need(http('GET', '/api/sessions/%s/overview' % SID())[1], 'objectives'))


case('session_readiness_video', lambda: need(http('GET', '/api/sessions/%s/readiness?domain=video' % SID())[1], 'indicators'))


case('session_readiness_audio', lambda: need(http('GET', '/api/sessions/%s/readiness?domain=audio' % SID())[1], 'indicators'))


case('session_manifest', lambda: need(http('GET', '/api/sessions/%s/manifest' % SID())[1], 'items'))


case('session_inputs', lambda: need(http('GET', '/api/sessions/%s/inputs' % SID())[1], 'rows'))


case('session_input_upsert', lambda: need(http('POST', '/api/sessions/%s/inputs' % SID(),
                                                {'indicator_code': 'C3', 'var': 'A', 'value': 0.86})[1], 'id'))
def _():
    pass


case('session_input_bulk', lambda: need(http('POST', '/api/sessions/%s/inputs/bulk' % SID(),
                                              {'indicator_code': 'B3', 'values': {'x': 0.9}})[1], 'saved'))
def _():
    pass


case('session_evaluate_video', lambda: _eval('video', 3))


case('session_evaluate_audio', lambda: _eval('audio', 8))


case('session_results', lambda: need(http('GET', '/api/sessions/%s/results' % SID())[1], 'results'))


def _no_excluded(domain, codes):
    js = http('GET', '/api/sessions/%s/results?domain=%s' % (SID(), domain))[1]
    rows = need(js, 'results').get('results') or []
    got = {r['indicator_code'] for r in rows}
    leaked = sorted(set(codes) & got)
    if leaked:
        raise AssertionError('排除项仍产出结果：%s' % leaked)
    return True


case('excluded_not_scored_video',
     lambda: _no_excluded('video', ['A1', 'A3', 'A4', 'B1', 'B2', 'C1', 'C2', 'C3']))


case('audio_full_scope', lambda: _audio_scope())


def _audio_scope():
    """音频 v3.1：七项计分 + C1 核查全部在方案里，不再有排除项。

    这条替换了原来的 excluded_not_scored_audio——B2/B3/B5 已按 v3.1 恢复计分，
    还按旧口径断言「必须有排除项」会把正确实现判成失败。
    """
    js = http('GET', '/api/sessions/%s/results?domain=audio' % SID())[1]
    rows = need(js, 'results').get('results') or []
    got = {r['indicator_code'] for r in rows}
    want = {'A', 'B1', 'B2', 'B3', 'B4', 'B5', 'B6', 'C1'}
    missing = sorted(want - got)
    if missing:
        raise AssertionError('音频方案缺指标结果：%s' % missing)
    cv = need(http('GET', '/api/ontology/indicators?domain=audio')[1], 'scheme')['scheme']
    if cv.get('excluded'):
        raise AssertionError('v3.1 恢复后不该再有排除项：%s' % cv.get('excluded'))
    ws = round(sum(float(i['weight']) for i in cv['indicators']), 6)
    if abs(ws - 1.0) > 1e-6:
        raise AssertionError('音频计分权重合计应为 1.0000，实际 %s' % ws)
    c1 = next((i for i in cv['indicators'] if i['code'] == 'C1'), None)
    if not c1 or float(c1['weight']) != 0.0:
        raise AssertionError('C1 必须是 0 权重核查项')
    return True


case('session_review', lambda: need(http('POST', '/api/sessions/%s/review' % SID(),
                                         {'indicator_code': 'A', 'role': '复核', 'reviewer': '评审员乙'})[1], 'id'))
def _():
    pass


case('session_review_ax10', lambda: http('POST', '/api/sessions/%s/review' % SID(),
                                          {'indicator_code': 'A', 'role': '复核', 'reviewer': '评审员甲'}, expect=422))


case('session_publish', lambda: _publish())


case('session_withdraw', lambda: need(http('POST', '/api/sessions/%s/withdraw' % SID(), {'domain': 'video'})[1], 'withdrawn'))


case('session_preprocess', lambda: _preprocess())


case('session_transcript', lambda: _transcript())


case('session_segments', lambda: need(http('GET', '/api/sessions/%s/segments' % SID())[1], 'rows'))


case('evaluations', lambda: need(http('GET', '/api/evaluations')[1], 'rows'))


case('indicator_comment', lambda: _indicator_comment())


case('db_rows', lambda: need(http('GET', '/api/db/tables/e_course/rows')[1], 'rows'))


case('db_table_doc', lambda: _db_doc())


case('state_managed', lambda: _state_managed())


case('db_no_free_sql', lambda: http('POST', '/api/db/exec', {'sql': 'DELETE FROM e_session'}, expect=404))


case('static_index', lambda: http('GET', '/', raw=True, expect=200)[0])
case('static_404_api', lambda: http('GET', '/api/nope', expect=404))
case('method_not_allowed', lambda: http('PUT', '/api/health', expect=405))


# ---------- 辅助 ----------
_SID = {}


def SID():
    """选一个**带媒资**的场次。

    不能简单取第一行：冒烟自己会新建空场次（`_empty_evidence`），上一次运行留下的空场次
    可能排在前面，于是"载荷必须含输入""清单必须八项"这类断言会假失败。
    按"有无音视频资产"挑，跑多少遍结果都一样。
    """
    if 'v' not in _SID:
        rows = (http('GET', '/api/sessions')[1].get('data') or {}).get('rows') or []
        pick = None
        for r in rows:
            ov = http('GET', '/api/sessions/%s/overview' % r['id'])
            assets = (ov[1].get('data') or {}).get('assets') or [] if ov[0] else []
            if any(a.get('kind') in ('audio', 'video') for a in assets):
                pick = r['id']
                break
        _SID['v'] = pick or (rows[0].get('id') if rows else None)
    return _SID['v']


def _len(res, n):
    ok, js = res
    if not ok:
        raise AssertionError('状态码异常')
    ind = (js.get('data') or {}).get('scheme', {}).get('indicators') or []
    if len(ind) != n:
        raise AssertionError('指标数 %d != %d' % (len(ind), n))
    return True


def _db_doc():
    """右栏「表说明」与「SQL 查看」都由本体生成；边表只读。"""
    d = need(http('GET', '/api/db/tables/e_course/rows')[1], 'doc')
    cols = [c['column'] for c in d['doc']['columns']]
    for must in ('course_code', 'name', 'deleted_at'):
        if must not in cols:
            raise AssertionError('表说明缺列 %s' % must)
    if 'course_type' in cols:
        raise AssertionError('课型已从本体删除，表说明里不该再出现')
    st = d.get('statements') or {}
    if 'SELECT' not in (st.get('list') or '').upper():
        raise AssertionError('列表语句缺失')
    if 'course_code' in (st.get('insert') or ''):
        raise AssertionError('系统生成的编号不该出现在 INSERT 模板里')
    e = need(http('GET', '/api/db/tables/abox_edge/rows')[1], 'doc')['doc']
    if e.get('editable') is not False:
        raise AssertionError('边表应标记为只读')
    return True


def _state_managed():
    """状态由系统按实际情况推导：外部提交的状态一律不采纳。"""
    import random
    code = 'SMOKE-STATE-%04d' % random.randint(0, 9999)
    ent = need(http('POST', '/api/entities/Session', {
        'session_code': code, 'title': '状态托管用例', 'session_date': '2026-12-06',
        'planned_span_s': 600, 'state': '已评价'})[1], 'id')
    s = ent['id']
    try:
        d = need(http('GET', '/api/sessions/%s/overview' % s)[1], 'session')['session']
        if d.get('state') != '草稿':
            raise AssertionError('空场次状态应为系统推导的草稿，实际 %r' % d.get('state'))
    finally:
        http('DELETE', '/api/entities/Session/%s' % s)
    return True


def _crud():
    """课程编号由系统生成：外部传了也不采纳，且形如 KC-YYYY-NNNN。"""
    ok, js = http('POST', '/api/entities/Course', {'name': '冒烟课程', 'course_code': 'C-TMP-HACK'})
    d = need(js)
    if not re.match(r'^KC-\d{4}-\d{4}$', d.get('course_code') or ''):
        raise AssertionError('课程编号应由系统生成，实际 %r' % d.get('course_code'))
    if d.get('status') != '启用':
        raise AssertionError('课程状态应由系统设置，实际 %r' % d.get('status'))
    http('DELETE', '/api/entities/Course/%s' % d['id'], expect=200)
    return True


def _update():
    ok, js = http('POST', '/api/entities/Teacher', {'teacher_code': 'T-TMP-%d' % int(time.time() * 1000 % 100000), 'name': '临时'})
    d = need(js)
    ok2, js2 = http('PUT', '/api/entities/Teacher/%s' % d['id'], {'title': '讲师'})
    need(js2)
    http('DELETE', '/api/entities/Teacher/%s' % d['id'], expect=200)
    return True


def _delete():
    ok, js = http('POST', '/api/entities/Term', {'term': '冒烟术语-%d' % int(time.time() * 1000 % 100000), 'definition': '临时'})
    d = need(js)
    ok2, js2 = http('DELETE', '/api/entities/Term/%s' % d['id'])
    return need(js2)['deleted']


def _bad_field():
    # 编号已由系统生成，不能再拿它当必填校验；这里缺的是课程名称
    ok, js = http('POST', '/api/entities/Course', {'org': '某单位'}, expect=422)
    if not ok:
        raise AssertionError('缺必填字段应当 422，实际 %s' % json.dumps(js, ensure_ascii=False)[:200])
    ok2, js2 = http('POST', '/api/entities/Course', {'name': '字段名不存在', 'no_such_field': 1}, expect=422)
    if not ok2:
        raise AssertionError('未知字段应当 422，实际 %s' % json.dumps(js2, ensure_ascii=False)[:200])
    return True


def _nf():
    ok, js = http('GET', '/api/entities/Course/does-not-exist', expect=404)
    if not ok:
        raise AssertionError('不存在的对象应当 404')
    return True


def _eval(domain, n):
    ok, js = http('POST', '/api/sessions/%s/evaluate' % SID(), {'domain': domain})
    d = need(js)
    if len(d['results']) != n:
        raise AssertionError('%s 域指标数异常' % domain)
    return True


def _publish():
    ok, js = http('POST', '/api/sessions/%s/publish' % SID(), {'domain': 'video'})
    if not ok:
        raise AssertionError('发布失败：%s' % json.dumps(js, ensure_ascii=False)[:200])
    return need(js)['published']


def _preprocess():
    js = need(http('GET', '/api/sessions/%s/overview' % SID())[1])
    assets = js.get('assets') or []
    if not assets:
        return True
    aid = assets[0]['id']
    ok, js2 = http('POST', '/api/sessions/%s/assets/%s/preprocess' % (SID(), aid), {'steps': ['probe', 'audio', 'vad']})
    d = need(js2)
    if not d.get('ok'):
        raise AssertionError('预处理未全部成功')
    return True


def _transcript():
    js = need(http('GET', '/api/sessions/%s/overview' % SID())[1])
    assets = [a for a in (js.get('assets') or []) if a.get('kind') in ('audio', 'video')]
    if not assets:
        return True
    srt = '1\n00:00:01,000 --> 00:00:04,000\n[师] 冒烟测试的一句提问？\n\n2\n00:00:05,000 --> 00:00:08,000\n[生] 冒烟回答\n'
    ok, js2 = http('POST', '/api/sessions/%s/assets/%s/transcript' % (SID(), assets[0]['id']),
                   {'text': srt, 'format': 'srt'})
    d = need(js2)
    if d['segments'] != 2:
        raise AssertionError('转写段数应为 2')
    return True


# ---------------- 上传 / 删除 / 上云 / 空值 ----------------
_KEEP = {}


def _multipart(path, fields=None, filename='note.txt', content=b'hello onto\r\n', field='files'):
    """不引第三方库，手工拼一个 multipart 请求体。"""
    import http.client
    boundary = '----OntoSmoke%d' % int(time.time() * 1000 % 1000000)
    pre = b''
    for k, v in (fields or {}).items():
        pre += ('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n'
                % (boundary, k, v)).encode('utf-8')
    head = ('--%s\r\nContent-Disposition: form-data; name="%s"; filename="%s"\r\n'
            'Content-Type: text/plain\r\n\r\n' % (boundary, field, filename)).encode('utf-8')
    body = pre + head + content + ('\r\n--%s--\r\n' % boundary).encode()
    conn = http.client.HTTPConnection('127.0.0.1', PORT, timeout=60)
    conn.request('POST', path, body=body,
                 headers={'Content-Type': 'multipart/form-data; boundary=%s' % boundary})
    r = conn.getresponse()
    payload = r.read()
    conn.close()
    return r.status, json.loads(payload.decode('utf-8'))


def _upload():
    # 内容带时间戳：上传按 sha256 去重，内容一样时第二次上传会得到 count=0，
    # 那是"按预期去重"，不是"上传坏了"。用例自身要可重复，所以每次造新内容。
    stamp = ('hello onto %d' % int(time.time() * 1000)).encode('utf-8')
    st, js = _multipart('/api/sessions/%s/assets/upload' % SID(), {'auto': '1'},
                        content=stamp)
    if not js.get('ok'):
        raise AssertionError('上传失败：%s' % json.dumps(js, ensure_ascii=False)[:200])
    d = js['data']
    if d.get('count') != 1:
        raise AssertionError('应创建 1 个资产，实际 %s（跳过 %s）'
                             % (d.get('count'), d.get('skipped') or d.get('failed')))
    a = d['created'][0]
    if a.get('kind') != 'document':
        raise AssertionError('.txt 应判为 document，实际 %s' % a.get('kind'))
    if a.get('state') not in ('已探测', '预处理完成'):
        raise AssertionError('上传后应自动跑预处理，实际状态 %s' % a.get('state'))
    _KEEP['aid'] = a['id']
    _KEEP['apath'] = a['path']
    return True


def _delete_uploaded():
    aid, path = _KEEP.get('aid'), _KEEP.get('apath')
    if not aid:
        return True
    d = need(http('DELETE', '/api/sessions/%s/assets' % SID(), {'ids': [aid]})[1])
    if d.get('count') != 1 or d.get('files_removed') != 1:
        raise AssertionError('删除上传副本应同时删文件，实际 %s' % d)
    if os.path.exists(path):
        raise AssertionError('上传副本文件未删除：%s' % path)
    return True


def _register_inplace():
    # 文件名带时间戳：同一路径第二次登记会撞 asset_code 唯一键（上一次的登记还在），
    # 那是"编号重复"的正确行为，不该让用例本身变红。
    p = os.path.join(config.DATA_DIR, 'smoke_inplace_%d.txt' % int(time.time() * 1000))
    with open(p, 'w', encoding='utf-8') as f:
        f.write('就地登记，不该被删\n')
    d = need(http('POST', '/api/sessions/%s/assets' % SID(), {'paths': [p], 'auto': False})[1])
    if not d.get('created'):
        raise AssertionError('就地登记失败：%s' % d.get('failed'))
    aid = d['created'][0]['id']
    r = need(http('DELETE', '/api/sessions/%s/assets' % SID(), {'ids': [aid]})[1])
    if r.get('files_removed'):
        raise AssertionError('就地登记的原片不该删文件')
    if not os.path.isfile(p):
        raise AssertionError('源文件被删了（违反 AX15）')
    os.remove(p)
    return True


def _cloud_status():
    d = need(http('GET', '/api/cloud/status')[1], 'modules')
    codes = [m['code'] for m in d['modules']]
    for c in ('asr', 'llm_score', 'ocr'):
        if c not in codes:
            raise AssertionError('上云模块缺少 %s' % c)
    if d.get('configured'):
        raise AssertionError('未配密钥时不应报告已配置')
    return True


def _cloud_task():
    d = need(http('POST', '/api/cloud/tasks',
                  {'session_id': SID(), 'module': 'asr', 'domain': 'audio'})[1])
    if d.get('state') not in ('未配置', '待上云'):
        raise AssertionError('任务状态异常：%s' % d.get('state'))
    if not (d.get('payload') or {}).get('inputs'):
        raise AssertionError('载荷未包含任何输入')
    need(http('POST', '/api/cloud/tasks/%s/cancel' % d['id'], {})[1])
    return True


def _empty_evidence():
    """新建一个没有任何录入的场次：W 必须是空（None），不能是 0。"""
    import random
    code = 'SMOKE-EMPTY-%04d' % random.randint(0, 9999)
    s = need(http('POST', '/api/entities/Session', {
        'session_code': code, 'title': '空证据场次', 'session_date': '2026-12-06',
        'planned_span_s': 1800, 'seat_count': 20})[1])
    st, js = http('POST', '/api/sessions/%s/evaluate' % s['id'], {'domain': 'video'})
    if not js.get('ok'):
        raise AssertionError('空场次评价失败：%s' % json.dumps(js.get('error'), ensure_ascii=False))
    c = js['data']['composite']
    if c.get('total_w') is not None:
        raise AssertionError('没有证据时 W 必须是空，实际 %s' % c.get('total_w'))
    if c.get('coverage_c') not in (0, 0.0):
        raise AssertionError('没有证据时覆盖率应为 0')
    for r in js['data']['results']:
        if r.get('score') is not None:
            raise AssertionError('%s 不该出分（%s）' % (r['indicator_code'], r['score']))
        if not r.get('empty_reason'):
            raise AssertionError('%s 空值必须带原因' % r['indicator_code'])
    return True


case('assets_upload_multipart', lambda: _upload())


case('assets_delete_uploaded', lambda: _delete_uploaded())


case('assets_register_inplace', lambda: _register_inplace())


case('cloud_status', lambda: _cloud_status())


case('cloud_task_not_configured', lambda: _cloud_task())


def _cloud_send_guard():
    """发送器的边界：未配置时不发请求且状态不动；非 asr 模块一律拒绝。

    真正的发送链路（切片 → 请求 → 归一化 → 候选转写）在
    backend/tools/verify_asr_chain.py 里用假 funasr-server 端到端验证，
    冒烟这里只守住「不该发的时候不发」这条线。
    """
    d = need(http('GET', '/api/cloud/status')[1])
    s = d.get('sender') or {}
    if not s.get('implemented') or s.get('module') != 'asr':
        raise AssertionError('上云状态应报告 asr 发送器已接入，实际 %s' % s)
    if d.get('configured'):
        return True  # 真配了云端就不在冒烟里发外部请求
    t = need(http('POST', '/api/cloud/tasks',
                  {'session_id': SID(), 'module': 'asr', 'domain': 'audio'})[1])
    before = t.get('state')
    ok, js = http('POST', '/api/cloud/tasks/%s/send' % t['id'], {}, expect=409)
    if not ok:
        raise AssertionError('未配置云端时发送应 409，实际 %s' % json.dumps(js, ensure_ascii=False)[:200])
    if (js.get('error') or {}).get('code') != 'CLOUD_NOT_CONFIGURED':
        raise AssertionError('错误码应为 CLOUD_NOT_CONFIGURED，实际 %s' % js.get('error'))
    st, js2 = http('GET', '/api/cloud/tasks/%s' % t['id'])
    after = (js2.get('data') or {}).get('state')
    if after != before:
        raise AssertionError('拒绝发送后任务状态不应变化（%s → %s）' % (before, after))
    return True


case('cloud_send_guard', lambda: _cloud_send_guard())


def _channel_switch():
    """「跑在哪」这件事：两路可选、切了要真变、非法值要拒、能力矩阵要跟着改。

    转写没有本地路（本机不提供 ASR 推理），所以这里只认 embedding / ocr；
    asr 必须被 POST 拒掉，否则界面会有个点了不生效的按钮。

    切完必须切回原值——用例不能改变这台机器的通道选择（否则下一次跑冒烟
    就不是同一个起点，本地缺件时更会连带后面几个用例红得莫名其妙）。
    """
    before = need(http('GET', '/api/channels')[1], 'items')
    mods = {i['module']: i for i in before['items']}
    if set(mods) != {'embedding', 'ocr'}:
        raise AssertionError('通道接口应报两路（embedding/ocr），实际 %s' % sorted(mods))
    for i in mods.values():
        if i['channel'] not in ('local', 'cloud'):
            raise AssertionError('%s 通道值不合法：%s' % (i['module'], i['channel']))
        for side in ('local', 'cloud'):
            if 'available' not in (i[side] or {}):
                raise AssertionError('%s 的 %s 一侧缺少 available' % (i['module'], side))
    # 能力矩阵必须自带「本机能不能点」：缺 available 时前端按钮永远置灰
    caps = need(http('GET', '/api/capabilities')[1], 'items')['items']
    if any(c.get('code') == 'asr' and c.get('routable') for c in caps):
        raise AssertionError('asr 不该有本地路线（routable 应为假）')
    for c in caps:
        if c.get('routable'):
            rl = c.get('route_local') or {}
            if 'available' not in rl or 'missing' not in rl:
                raise AssertionError('%s 的 route_local 缺 available/missing，按钮会永远置灰' % c['code'])
    orig = {m: i['channel'] for m, i in mods.items()}
    try:
        for m in ('embedding', 'ocr'):
            to = 'local' if orig[m] == 'cloud' else 'cloud'
            d = need(http('POST', '/api/channels', {'module': m, 'channel': to})[1])
            if d.get('channel') != to:
                raise AssertionError('%s 切换未生效' % m)
            now = {i['module']: i for i in need(http('GET', '/api/channels')[1],
                                                 'items')['items']}[m]
            if now['channel'] != to:
                raise AssertionError('%s 读回来的通道不是 %s' % (m, to))
            # 能力矩阵的「提供方 / 状态」必须跟着通道走，否则界面上的按钮就是在骗人
            caps = need(http('GET', '/api/capabilities')[1], 'items')['items']
            cap = next((c for c in caps if c.get('code') == m), {})
            if cap.get('route') != to:
                raise AssertionError('能力矩阵 %s 的 route 仍是 %s' % (m, cap.get('route')))
            if to == 'local' and cap.get('status') != 'local':
                raise AssertionError('切本地后 %s 状态应报 local，实际 %s'
                                     % (m, cap.get('status')))
    finally:
        for m, chn in orig.items():
            http('POST', '/api/channels', {'module': m, 'channel': chn})
    # 非法输入：不能静默当成 cloud
    for body in ({'module': 'asr', 'channel': 'local'},
                 {'module': 'vision', 'channel': 'local'},
                 {'module': 'ocr', 'channel': 'auto'}):
        ok, js = http('POST', '/api/channels', body, expect=400)
        if not ok:
            raise AssertionError('非法通道参数应 400，实际 %s'
                                 % json.dumps(js, ensure_ascii=False)[:150])
    return True


case('channel_switch', lambda: _channel_switch())


case('empty_evidence_is_null', lambda: _empty_evidence())


# ---------------- 课程：场次关联 + 整体汇总 ----------------
_KEEP = globals().get('_KEEP', {})


def _course():
    """挑一门有场次的课程，记住 cid 与首次汇总结果。"""
    d = need(http('GET', '/api/courses')[1], 'rows')
    row = next((r for r in d['rows'] if r.get('session_count')), None)
    if not row:
        raise AssertionError('没有带场次的课程，演示数据未灌？')
    _KEEP['cid'] = row['id']
    return row


def _feed_audio_a(sid):
    """A 的输入是证据与时段，不是 U/V/F 三个数：冒烟也走同一条路。"""
    v = need(http('GET', '/api/sessions/%s/audio/a' % sid)[1])
    objs = v.get('objectives') or []
    items = []
    for o in objs:
        items.append({'target_kind': 'objective', 'target_id': o['id'], 'grade': 1.0,
                      'start_s': 0, 'end_s': 60})
        for k in (o.get('checkpoints') or []):
            items.append({'target_kind': 'checkpoint', 'target_id': k['id'], 'grade': 1.0,
                          'start_s': 0, 'end_s': 60})
    if items:
        http('POST', '/api/sessions/%s/audio/a/grades' % sid, {'items': items})
    http('POST', '/api/sessions/%s/audio/a/segments' % sid,
         {'segments': [{'label': 'R', 'start_s': 0, 'end_s': 420},
                       {'label': 'O', 'start_s': 420, 'end_s': 600}]})


def _feed_demo_inputs(sid):
    """把规范算例当成「用户录入」走公开接口写进去，再让引擎算。

    演示库本身不预置任何观测值（否则界面会显示用户没算过的分数）；
    冒烟要验的是引擎，所以这里按真实录入路径把输入补齐。

    B2–B5 的 x 已改为系统量（由 GradeUnit 明细汇总），直接写 x 不再生效，
    所以这里改成写明细；A 同样走证据 + 聚焦时段。
    """
    spec = {
        ('video', 'A2'): {'V': 0.52, 'qneg': 0.18},
        ('video', 'A5'): {'D': 0.52, 'B': 0.06},
        ('video', 'B3'): {'r': 0.26, 'nresp': 11, 'rd': 0.75, 'nboard': 0},
        ('audio', 'B1'): {'x': 200.0},
        ('audio', 'B6'): {'x': 5 / 11},
    }
    for (domain, code), vals in spec.items():
        http('POST', '/api/sessions/%s/inputs/bulk' % sid,
             {'indicator_code': code, 'values': vals, 'domain': domain, 'note': '冒烟：规范算例录入'})
    # B2 5/8=0.625、B3 18/20=0.90、B4 9/10=0.90、B5 (1+0.5)/2=0.75
    _units(sid, 'B2', [{'unit_code': 'F-%02d' % i, 'grade': g}
                       for i, g in enumerate([1, 1, 1, 1, 1, 0, 0, 0], 1)])
    _units(sid, 'B3', [{'unit_code': 'T-01', 'n_ref': 20, 'n_sub': 1, 'n_del': 1}])
    _units(sid, 'B4', [{'unit_code': 'U-%02d' % i, 'grade': g}
                       for i, g in enumerate([1] * 9 + [0], 1)])
    _units(sid, 'B5', [{'unit_code': 'K-01', 'm_i': 2, 'e_json': '1,1'},
                       {'unit_code': 'K-02', 'm_i': 2, 'e_json': '0.5,0.5'}])
    _feed_audio_a(sid)
    for domain in ('video', 'audio'):
        js = need(http('POST', '/api/sessions/%s/evaluate' % sid, {'domain': domain})[1], 'composite')
        if js['composite'].get('total_w') is None:
            raise AssertionError('%s 域在有录入值时不该算不出分' % domain)
    return True


def _indicator_comment():
    """每条指标结果都要带一句自己的中文评价。

    评价必须是"这一项的量 + 这一项的阈值/缺测原因"，
    不能只有一行 C/W 汇总，也不能把缺测说成 0 分。
    """
    sid = _KEEP.get('sid') or SID()
    _feed_demo_inputs(sid)
    for domain in ('video', 'audio'):
        rows = need(http('GET', '/api/sessions/%s/results?domain=%s' % (sid, domain))[1], 'results')['results']
        if not rows:
            raise AssertionError('%s 域算完后 results 不该为空' % domain)
        for r in rows:
            c = r.get('comment') or ''
            if not c:
                raise AssertionError('%s %s 缺具体评价' % (domain, r.get('indicator_code')))
            if r.get('availability') != 'scored' and r.get('empty_reason') and r['empty_reason'] not in c:
                raise AssertionError('%s %s 的评价没有说明缺测原因：%s' % (domain, r.get('indicator_code'), c))
            if not r.get('name'):
                raise AssertionError('%s %s 缺指标名称' % (domain, r.get('indicator_code')))
            if '实测' in c and '折合' not in c:
                raise AssertionError('%s %s 的评价没有折分说明：%s' % (domain, r.get('indicator_code'), c))
    return True


def _course_rollup():
    cid = _KEEP.get('cid') or _course()['id']
    d0 = need(http('GET', '/api/courses/%s' % cid)[1], 'sessions')
    _feed_demo_inputs(d0['sessions'][0]['session']['id'])
    d = need(http('POST', '/api/courses/%s/evaluate' % cid, {})[1], 'domains')
    v = d['domains'].get('video')
    a = d['domains'].get('audio')
    if not v or not a:
        raise AssertionError('课程汇总应同时给出 video 与 audio 两域')
    r = v['rollup']
    if not r.get('evaluated_count'):
        raise AssertionError('课程汇总应至少纳入 1 场')
    if r.get('total_w') is None:
        raise AssertionError('有场次级评价时课程 W 不该为空')
    if '不合成' not in json.dumps(d.get('note'), ensure_ascii=False) and \
            '不合成' not in (json.dumps(v, ensure_ascii=False)):
        raise AssertionError('课程汇总必须声明不做跨域合成（AX17）')
    _KEEP['w0'] = r['total_w']
    _KEEP['g0'] = r['grade']
    # AX16：course_id 落列、session_id 必须为空
    ev = need(http('GET', '/api/courses/%s/results' % cid)[1], 'evaluations')['evaluations']
    if not ev:
        raise AssertionError('课程级评价没有落库')
    for e in ev:
        if e.get('session_id'):
            raise AssertionError('课程级评价不该带 session_id（AX16）')
        if not e.get('course_id'):
            raise AssertionError('课程级评价必须带 course_id（AX16）')
    return True


def _course_missing_rule():
    """挂一场没有任何评价的空场次：W 保持、等级必须收起（缺测不补零、不越级评级）。"""
    import random
    cid = _KEEP['cid']
    code = 'SMOKE-CRS-%04d' % random.randint(0, 9999)
    s = need(http('POST', '/api/entities/Session', {
        'session_code': code, 'title': '课程缺测场次', 'session_date': '2026-12-06',
        'planned_span_s': 600, 'seat_count': 10,
        'hasSession': cid})[1], 'id')
    try:
        d = need(http('POST', '/api/courses/%s/evaluate' % cid, {})[1], 'domains')
        v = d['domains']['video']['rollup']
        if not v.get('missing'):
            raise AssertionError('新挂的空场次应出现在 missing 里')
        if v.get('total_w') != _KEEP['w0']:
            raise AssertionError('缺测场次不该改变已纳入场次算出的 W（%s → %s）'
                                 % (_KEEP['w0'], v.get('total_w')))
        if v.get('grade') != '不予评级':
            raise AssertionError('有场次没评价时不能给课程等级，实际 %s' % v.get('grade'))
    finally:
        http('DELETE', '/api/entities/Session/%s' % s['id'])
    d = need(http('POST', '/api/courses/%s/evaluate' % cid, {})[1], 'domains')
    if d['domains']['video']['rollup'].get('grade') != _KEEP['g0']:
        raise AssertionError('移出缺测场次后等级应恢复为 %s' % _KEEP['g0'])
    return True


def _course_attach_detach():
    """move 场次：已归属其它课程的场次不能被直接抢占。"""
    cid = _KEEP['cid']
    d = need(http('POST', '/api/courses/%s/sessions' % cid,
                  {'session_ids': ['NO-SUCH-SESSION'], 'action': 'attach'})[1])
    if d.get('count') != 0 or not d.get('failed'):
        raise AssertionError('不存在的场次应进 failed 而不是静默成功')
    return True


def _code_no_reuse():
    """编号含软删行查占用：删掉的课程编号不会被再次分配（唯一索引不认 deleted_at）。"""
    a = need(http('POST', '/api/entities/Course', {'name': 'SMOKE-NOREUSE-A'})[1], 'course_code')
    ent = need(http('POST', '/api/entities/Course', {'name': 'SMOKE-NOREUSE-B'})[1])
    b = ent['course_code']
    http('DELETE', '/api/entities/Course/%s' % ent['id'])
    c = need(http('POST', '/api/entities/Course', {'name': 'SMOKE-NOREUSE-C'})[1])
    if b in (a, c['course_code']):
        raise AssertionError('软删课程的编号被复用：%s' % b)
    http('DELETE', '/api/entities/Course/%s' % c['id'])
    return True


case('code_no_reuse', lambda: _code_no_reuse())
case('course_list', lambda: _course())
case('course_rollup', lambda: _course_rollup())
case('course_missing_rule', lambda: _course_missing_rule())
case('course_attach_guard', lambda: _course_attach_detach())
case('params_wired', lambda: _params_wired())
case('audio_a_grade_rollup', lambda: _audio_a_grade_rollup())
case('audio_units_rollup', lambda: _audio_units_rollup())


# ---------- 参数集接线与 A 取数（2026-12-07 补） ----------
def _params_wired():
    """参数集必须是唯一的常量来源，而且产物里要记下用的是哪一版。

    以前 VAD/F0 的帧长、门限、开场窗写死在 .py 里，params.json 那份从没被读过：
    改参数集对计算毫无影响，G-AU-B1-1「参数集未冻结」实际只校验数据库那一行。
    """
    d = need(http('GET', '/api/ontology')[1])
    a = ((d.get('params') or {}).get('audio') or {})
    if float(a.get('f0_frame_ms') or 0) != 40.0:
        raise AssertionError('参数集 f0_frame_ms 应为 40（25 ms 在 70 Hz 只有 1.75 个周期）')
    for k in ('vad_frame_ms', 'vad_hop_ms', 'vad_db_over_floor', 'opening_window_ratio',
              'opening_window_cap_s', 'coverage_min_ratio'):
        if a.get(k) is None:
            raise AssertionError('参数集缺 %s' % k)
    if (d.get('summary') or {}).get('paramset_frozen') is not True:
        raise AssertionError('summary 应报告参数集已冻结')
    ov = need(http('GET', '/api/sessions/%s/overview' % SID())[1])
    aid = next((x['id'] for x in (ov.get('assets') or []) if x.get('kind') == 'audio'), None)
    if not aid:
        raise AssertionError('演示场次缺音频资产')
    r = need(http('POST', '/api/sessions/%s/assets/%s/preprocess' % (SID(), aid),
                  {'steps': ['vad']})[1])
    m = ((r.get('steps') or [{}])[0].get('output') or {}).get('method') or {}
    pv = (d.get('summary') or {}).get('paramset_version')
    if m.get('paramset_version') != pv:
        raise AssertionError('音频产物的 method 没记参数集版本：%s（参数集 %s）' % (m.get('paramset_version'), pv))
    if float(m.get('f0_frame_ms') or 0) != float(a.get('f0_frame_ms')):
        raise AssertionError('F0 窗长与参数集不一致：%s vs %s'
                             % (m.get('f0_frame_ms'), a.get('f0_frame_ms')))
    return True


_OBJ_SID = {}


def SID_WITH_OBJ():
    """带教学目标与音频资产的场次：A 的分母是目标/检查点，冒烟自己建的场次没有。"""
    if 'v' not in _OBJ_SID:
        rows = (http('GET', '/api/sessions')[1].get('data') or {}).get('rows') or []
        pick = None
        for r in rows:
            ov = http('GET', '/api/sessions/%s/overview' % r['id'])
            d = (ov[1].get('data') or {}) if ov[0] else {}
            if (d.get('objectives') or []) and any(x.get('kind') == 'audio' for x in d.get('assets') or []):
                pick = r['id']
                break
        _OBJ_SID['v'] = pick
    return _OBJ_SID['v']


def _a_inputs(sid=None):
    return (http('GET', '/api/sessions/%s/inputs?domain=audio&indicator=A'
                 % (sid or SID_WITH_OBJ()))[1].get('data') or {}).get('rows') or []


def _clear_a_inputs(sid):
    for row in _a_inputs(sid):
        http('DELETE', '/api/entities/InputValue/%s' % row['id'])


def _audio_a_grade_rollup():
    """A 的 U、V 由逐目标 a_j、逐检查点 c_jk 汇总——但等级落在**证据**上，不再是输入框。

    规 1：全部判 1、G01 的 a_j 判 0、R 段铺满 → U=5/6、V=1、F=1 → A=97.5。
    规 2：加一段 M（相关性待定）→ F 有界，按规范只出区间 [95.2, 97.5]。
    规 3：抽掉一个 c_jk → 缺测（不给区间、不补零），并在 empty_reason 里说明缺什么。
    """
    sid = SID_WITH_OBJ()
    if not sid:
        raise AssertionError('没有带教学目标与音频资产的场次，无法验证 A')
    v = need(http('GET', '/api/sessions/%s/audio/a' % sid)[1])
    objs = v.get('objectives') or []
    if not objs:
        raise AssertionError('演示场次缺教学目标（A 的分母）')
    # 就绪度里不该再出现 a:/c: 的假输入框：等级走证据，不走进 InputValue
    ready = need(http('GET', '/api/sessions/%s/readiness?domain=audio' % sid)[1])
    ind = next((i for i in (ready.get('indicators') or []) if i['code'] == 'A'), {})
    if any(str(p['var']).startswith(('a:', 'c:')) for p in ind.get('parts') or []):
        raise AssertionError('A 的就绪度不该再列 a:/c: 输入框（等级已改为证据驱动）')

    def grades(items):
        return need(http('POST', '/api/sessions/%s/audio/a/grades' % sid, {'items': items})[1])

    def segs(rows):
        return need(http('POST', '/api/sessions/%s/audio/a/segments' % sid,
                         {'segments': rows})[1])

    def evaluate_a():
        d = need(http('POST', '/api/sessions/%s/evaluate' % sid, {'domain': 'audio'})[1])
        return next(r for r in d['results'] if r['indicator_code'] == 'A')

    # 演示库里可能残留旧版本手填的 U/V/F（那时 A 允许直接填比值）：先清掉，
    # 否则 U/V 会盖过证据链，本用例验的东西就不成立了。收尾时按原样写回。
    keep_inputs = [{'var': r['var'], 'value': r['value']} for r in _a_inputs(sid)]
    _clear_a_inputs(sid)
    try:
        grades([{'target_kind': 'objective', 'target_id': o['id'], 'grade': None} for o in objs] +
               [{'target_kind': 'checkpoint', 'target_id': k['id'], 'grade': None}
                for o in objs for k in (o.get('checkpoints') or [])])
        segs([])

        # 自动切段是**只读**的：系统只切「哪几段在讲」，标签由人确认。
        # 它必须按时间递增、互不重叠，且不能顺手把段写进库。
        sug = need(http('GET', '/api/sessions/%s/audio/a/segments/suggest' % sid)[1])
        srows = sug.get('rows') or []
        for i, r in enumerate(srows):
            if r.get('label') not in ('R', 'O', 'M'):
                raise AssertionError('候选段的标签只能是 R/O/M，实际 %r' % (r.get('label'),))
            if float(r['end_s']) <= float(r['start_s']):
                raise AssertionError('候选段起止不合法：%s' % r)
            if i and float(r['start_s']) < float(srows[i - 1]['end_s']) - 1e-6:
                raise AssertionError('候选段应互不重叠且按时间递增：%s' % srows[i - 1:i + 1])
        if (need(http('GET', '/api/sessions/%s/audio/a' % sid)[1]).get('segments') or {}).get('rows'):
            raise AssertionError('自动切段不该写库（此刻库里的聚焦时段已清空）')

        items = []
        for o in objs:
            items.append({'target_kind': 'objective', 'target_id': o['id'],
                          'grade': 0.0 if o['code'] == 'G01' else 1.0,
                          'start_s': 0, 'end_s': 60})
            for k in (o.get('checkpoints') or []):
                items.append({'target_kind': 'checkpoint', 'target_id': k['id'],
                              'grade': 1.0, 'start_s': 0, 'end_s': 60})
        g = grades(items)
        if not g.get('saved'):
            raise AssertionError('等级证据没有落库：%s' % g)
        segs([{'label': 'R', 'start_s': 0, 'end_s': 600}])

        # 段表必须按起时递增返回：repo.list_ 没有 ORDER BY，
        # 不显式排序的话界面上「起」列会乱跳，看起来像数据坏了。
        sv = need(http('GET', '/api/sessions/%s/audio/a' % sid)[1])
        starts = [r['start_s'] for r in ((sv.get('segments') or {}).get('rows') or [])]
        if starts != sorted(starts):
            raise AssertionError('段表应按起时递增返回，实际 %s' % starts)

        a = evaluate_a()
        if a['availability'] != 'scored' or a['score'] is None:
            raise AssertionError('A 应出点分，实际 %s / %s' % (a['availability'], a['empty_reason']))
        if abs(float(a['score']) - 97.5) > 0.15:
            raise AssertionError('A 应为 97.5，实际 %s' % a['score'])

        # 登记了 R/O/M 时段之后，F 就由时段决定：手填一个比值不能把它盖掉。
        # （旧行为是"人工优先"，于是界面上写着「系统计算」却跑的是纸面数字。）
        need(http('POST', '/api/sessions/%s/inputs/bulk' % sid,
                  {'domain': 'audio', 'indicator_code': 'A', 'values': {'F': 0.2}})[1])
        a = evaluate_a()
        if a['availability'] != 'scored' or abs(float(a['score']) - 97.5) > 0.15:
            raise AssertionError('登记时段后手填 F 不该生效（A 仍应为 97.5），实际 %s / %s'
                                 % (a['availability'], a['score']))
        parts = {p['var']: p['value'] for p in (a['detail'] or {}).get('parts') or []}
        if abs(float(parts['U']) - 5 / 6) > 1e-3:
            raise AssertionError('U 应为 5/6（6 项目标、G01 判 0），实际 %s' % parts.get('U'))

        # 加一段 M：F 变成有界 → 只出区间
        segs([{'label': 'R', 'start_s': 0, 'end_s': 600},
              {'label': 'M', 'start_s': 600, 'end_s': 660}])
        a = evaluate_a()
        if a['availability'] != 'interval' or a['score'] is not None:
            raise AssertionError('F 有界时应只出区间，实际 %s / %s'
                                 % (a['availability'], a['score']))
        if not (a['interval_l'] and a['interval_u']
                and abs(a['interval_l'] - 95.2) < 0.3 and abs(a['interval_u'] - 97.5) < 0.3):
            raise AssertionError('区间应约 [95.2, 97.5]，实际 [%s, %s]'
                                 % (a['interval_l'], a['interval_u']))

        # 抽掉一个 c_jk → 缺测（U/V 缺值不给区间，也不补零）
        last = (objs[-1].get('checkpoints') or [])[-1]
        grades([{'target_kind': 'checkpoint', 'target_id': last['id'], 'grade': None}])
        a = evaluate_a()
        if a['availability'] != 'not_observed' or a['score'] is not None:
            raise AssertionError('缺一个 c_jk 时应缺测，实际 %s / %s'
                                 % (a['availability'], a['score']))
        if 'c_jk' not in (a.get('empty_reason') or ''):
            raise AssertionError('缺测原因应指出 c_jk，实际 %s' % a.get('empty_reason'))
    finally:
        grades([{'target_kind': 'objective', 'target_id': o['id'], 'grade': None} for o in objs] +
               [{'target_kind': 'checkpoint', 'target_id': k['id'], 'grade': None}
                for o in objs for k in (o.get('checkpoints') or [])])
        segs([])
        _clear_a_inputs(sid)   # 用例中途写进去的手填 F 一并清掉
        if keep_inputs:
            need(http('POST', '/api/sessions/%s/inputs/bulk' % sid,
                      {'domain': 'audio', 'indicator_code': 'A',
                       'values': {r['var']: r['value'] for r in keep_inputs}})[1])
    return True


def _units(sid, code, rows):
    return http('POST', '/api/sessions/%s/audio/units' % sid,
                {'indicator_code': code, 'units': rows})


def _clear_units(sid, codes=('B2', 'B3', 'B4', 'B5', 'C1')):
    for code in codes:
        _units(sid, code, [])


def _b_inputs(sid, code):
    return (http('GET', '/api/sessions/%s/inputs?domain=audio&indicator=%s'
                 % (sid, code))[1].get('data') or {}).get('rows') or []


def _audio_units_rollup():
    """B2–B5 的 x 由评分单元明细汇总，C1 的候选/确认录得进去。

    规 1：B3 两批 N=20/20、S=1/2、D=1/2 → ΣN=40、ΣC=34 → x=0.85（85 分）。
    规 2：B4 三单元 1/0.5/1 → 5/6=0.8333；B5 两单元 z=5/6、3/4 → x=0.7917。
    规 3：B5 明细清空 → 门禁 G-AU-B5-1 拦截（not_applicable），不是静默 0 分。
    规 4：不一致的明细直接 400（S+D>N、m_i 与行为等级数不符），不产出"看起来像结论"的错分。
    规 5：C1 有候选就转 pending_review，权重 0、不参与合成。
    """
    sid = SID_WITH_OBJ()
    if not sid:
        raise AssertionError('没有带目标与音频资产的场次，无法验证评分单元')
    _clear_units(sid)
    keep_inputs = [(c, [{'var': r['var'], 'value': r['value']} for r in _b_inputs(sid, c)
                        if r.get('source') != 'system'])
                   for c in ('B3', 'B4', 'B5')]
    try:
        _units(sid, 'B3', [
            {'unit_code': 'T-01', 'n_ref': 20, 'n_sub': 1, 'n_del': 1, 'n_ins': 0},
            {'unit_code': 'T-02', 'n_ref': 20, 'n_sub': 2, 'n_del': 2, 'n_ins': 1}])
        f = need(http('GET', '/api/sessions/%s/audio/units?indicator=B3' % sid)[1])['units']['B3']['facts']
        if f['N'] != 40 or f['C'] != 34 or abs(f['x'] - 0.85) > 1e-6:
            raise AssertionError('B3 汇总应为 ΣN=40、ΣC=34、x=0.85，实际 %s' % f)
        if f['S'] != 3 or f['D'] != 3 or f['I'] != 1:
            raise AssertionError('B3 的 S/D/I 合计应为 3/3/1，实际 %s' % f)

        _units(sid, 'B4', [{'unit_code': 'U-01', 'grade': 1},
                           {'unit_code': 'U-02', 'grade': 0.5},
                           {'unit_code': 'U-03', 'grade': 1}])
        _units(sid, 'B5', [{'unit_code': 'K-01', 'm_i': 3, 'e_json': '1,1,0.5'},
                           {'unit_code': 'K-02', 'm_i': 2, 'e_json': '1,0.5'}])
        _units(sid, 'C1', [{'unit_code': 'C-01', 'n_ref': 2, 'n_correct': 1}])

        d = need(http('POST', '/api/sessions/%s/evaluate' % sid, {'domain': 'audio'})[1])
        rows = {r['indicator_code']: r for r in d['results']}
        for code, want in (('B3', 85.0), ('B4', 83.3), ('B5', 79.2)):
            r = rows[code]
            if r['availability'] != 'scored' or r['score'] is None:
                raise AssertionError('%s 应由明细汇总出点分，实际 %s / %s'
                                     % (code, r['availability'], r['empty_reason']))
            if abs(float(r['score']) - want) > 0.15:
                raise AssertionError('%s 应为 %s，实际 %s' % (code, want, r['score']))
        # x 是系统量：库里写出来的是 system，不是 manual
        for code in ('B3', 'B4', 'B5'):
            srcs = {r['var']: r.get('source') for r in _b_inputs(sid, code)}
            if srcs.get('x') != 'system':
                raise AssertionError('%s 的 x 应以 system 写入，实际 %s' % (code, srcs))

        c1 = rows['C1']
        if c1['availability'] != 'pending_review':
            raise AssertionError('C1 有候选时应转待复核，实际 %s' % c1['availability'])
        if (c1.get('detail') or {}).get('check', {}).get('N_cand') != 2:
            raise AssertionError('C1 的候选数应读 GradeUnit，实际 %s' % c1.get('detail'))

        # 规 3：B5 没登记 → 门禁拦截，不退化成"缺值但看起来可以补"
        _units(sid, 'B5', [])
        d = need(http('POST', '/api/sessions/%s/evaluate' % sid, {'domain': 'audio'})[1])
        b5 = next(r for r in d['results'] if r['indicator_code'] == 'B5')
        if b5['availability'] != 'not_applicable':
            raise AssertionError('B5 无明细应被 G-AU-B5-1 拦截，实际 %s' % b5['availability'])
        if 'G-AU-B5-1' not in (b5.get('empty_reason') or ''):
            raise AssertionError('B5 的拦截原因应指 G-AU-B5-1，实际 %s' % b5.get('empty_reason'))

        # 规 4：不一致的明细必须 400，不能"算一个看起来像结论的数"
        bad1 = _units(sid, 'B3', [{'unit_code': 'X', 'n_ref': 10, 'n_sub': 6, 'n_del': 6}])
        if bad1[0] or '超过参考词次' not in json.dumps(bad1[1], ensure_ascii=False):
            raise AssertionError('S+D>N 应 400，实际 %s' % (bad1,))
        bad2 = _units(sid, 'B5', [{'unit_code': 'Y', 'm_i': 3, 'e_json': '1,1'}])
        if bad2[0] or '适用行为数' not in json.dumps(bad2[1], ensure_ascii=False):
            raise AssertionError('m_i 与行为等级数量不符应 400，实际 %s' % (bad2,))
        bad3 = _units(sid, 'B2', [{'unit_code': 'F', 'grade': 0.7}])
        if bad3[0] or '0 / 0.5 / 1' not in json.dumps(bad3[1], ensure_ascii=False):
            raise AssertionError('等级只能是 0/0.5/1，实际 %s' % (bad3,))
    finally:
        _clear_units(sid)
        for code in ('B3', 'B4', 'B5'):
            for r in _b_inputs(sid, code):
                http('DELETE', '/api/entities/InputValue/%s' % r['id'])
        for code, rows in keep_inputs:
            if rows:
                need(http('POST', '/api/sessions/%s/inputs/bulk' % sid,
                          {'domain': 'audio', 'indicator_code': code,
                           'values': {r['var']: r['value'] for r in rows}})[1])
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--spawn', action='store_true')
    global PORT
    ap.add_argument('--port', type=int, default=PORT)
    ap.add_argument('--allow-prod', action='store_true',
                    help='允许在演示库 onto_eval 上跑（会把现有场次重算、转写覆盖掉，慎用）')
    a = ap.parse_args()
    PORT = a.port

    # 冒烟的场次类用例取 /api/sessions 的第一条，会 evaluate / publish / withdraw，
    # 并用两段假 SRT 覆盖该场次的转写。在演示库上跑等于把演示数据搅乱，故默认拦下。
    if config.MYSQL_DB == 'onto_eval' and not a.allow_prod:
        print('拒绝在演示库 onto_eval 上运行冒烟。')
        print('用例会重算并覆盖现有场次的指标、评价状态与转写，演示数据会失去可复算性。')
        print('')
        print('请改用隔离库（只需做一次）：')
        print('  set ONTO_MYSQL_DB=onto_smoke')
        print('  python backend/tools/seed_demo.py --reset --no-media')
        print('  python backend/tests/smoke.py --spawn')
        print('')
        print('确认要搅乱演示库时加 --allow-prod。')
        return 2

    proc = None
    if a.spawn:
        # 端口上已经有人在应答 = 上一次的实例没退干净（冒烟被杀、或父进程被关掉后子进程还在）。
        # 这时候再 spawn，子进程绑定端口失败会立刻退出，而下面的健康检查照样通过——
        # 于是整套用例其实跑在旧进程上。旧进程的父进程已死，它的标准句柄是坏的，
        # 拉 ffmpeg 会返回「rc 非 0 且 stderr 为空」，预处理/上云前置项就莫名其妙地红。
        # 与其跑在别人的进程上，不如直接拒绝，让人先把残留清掉。
        alive = False
        try:
            alive = http('GET', '/api/health', expect=200)[0]
        except Exception:
            alive = False
        if alive:
            print('端口 %d 上已有实例在应答（多半是上一次冒烟没退干净）。' % PORT)
            print('请先关掉它：双击「停止服务.bat」，或者换个端口：--port 8789。')
            print('不这样做的话，用例会跑在那个旧进程上，结果不可信。')
            return 2
        # 冒烟必须在「未配置云端」的净态下跑：本机若配了 conf/cloud.local.json，
        # 这里显式清空地址/密钥、并把配置文件指到不存在的路径，
        # 否则 cloud_status 会看到真实 Key 而误报。
        env = dict(os.environ, ONTO_PORT=str(PORT), ONTO_CLOUD_BASE='', ONTO_CLOUD_KEY='',
                   ONTO_CLOUD_PROVIDER='',
                   ONTO_CLOUD_CONF=os.path.join(BACKEND, 'tests', 'no-cloud.json'),
                   # 通道也钉在云端：本机 conf/channels.local.json 若选了 local，
                   # 「未配置 → 409」这条用例就跑不出来了。
                   # 指到临时文件而不是 conf/：channel_switch 用例会真的写一次这个文件
                   ONTO_CHANNELS_CONF=os.path.join(
                       os.environ.get('TEMP') or os.environ.get('TMP') or '.',
                       'onto_smoke_channels.json'))
        proc = subprocess.Popen([sys.executable, os.path.join(BACKEND, 'app.py')], env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        for _ in range(60):
            if proc.poll() is not None:
                err = b''
                try:
                    err = proc.stderr.read() or b''
                except Exception:
                    pass
                print('服务启动即退出（rc=%s）：%s' % (proc.returncode,
                                                 err.decode('utf-8', 'replace')[-800:]))
                return 2
            try:
                if http('GET', '/api/health', expect=200)[0]:
                    break
            except Exception:
                pass
            time.sleep(0.5)
    fails = []
    t0 = time.time()
    for name, fn in CASES:
        try:
            fn()
            print('  OK   %s' % name)
        except Exception as exc:
            fails.append((name, str(exc)))
            print('  FAIL %s -> %s' % (name, exc))
    dt = round(time.time() - t0, 2)
    print('\n%d/%d 通过，用时 %.2fs' % (len(CASES) - len(fails), len(CASES), dt))
    if proc:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        # 通道用例会写这个临时文件：留着无所谓，但它代表的是冒烟过程中的中间状态，
        # 不是这台机器的选择，删掉更干净
        try:
            os.remove(env['ONTO_CHANNELS_CONF'])
        except Exception:
            pass
    return 0 if not fails else 1


if __name__ == '__main__':
    raise SystemExit(main())
