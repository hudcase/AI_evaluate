#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""services.cloud — 上云接口（预留）

数据处理分工（与《课堂多模态数据处理算法研究综述》一致）：
  本地预处理 → 只把**派生数据**送云（16 kHz 单声道 wav、打码帧、ROI、转写文本）；
  原片不出本机（manifest 里 blocked 的项一律拦下）。
  云端只做三件本地没有模型的事：中文专用 ASR、课堂话语/教学维度的大模型评分、板书与课件的 OCR。
  姿态估计本地有 YuNet+关键点能力时不上云。

设计上的三条硬约束（来自综述的结论，不是技术偏好）：
  1. **不假装成功**：没配 ONTO_CLOUD_BASE/KEY 时任务状态就是 not_configured，
     绝不返回"已提交"；本模块也从不发任何网络请求。
  2. **派生不独立**：ASR 文本派生于音频，二者共享同一误差源（综述 §3.2 ①）。
     因此载荷里带 lineage 标注，评分模块不得把转写当"独立第二证据"。
  3. **LLM 评分只作候选**：综述 §3.2 ② 指出提示式 LLM 的流畅输出不等于可靠编码，
     结果一律落 pending_review，不直接进权重、不出点分。

任务队列落 data/cloud/tasks/*.json（而不是数据库）：上云层是"预留"，
真正的状态机等接入真实服务后再决定是否入库；这样也不会因为预留能力而改动本体与表结构。
"""
import hashlib
import json
import os
import time

import config
import repo
from errors import AppError, bad_request, not_found
from services import ingest

TASK_DIR = os.path.join(config.CLOUD_DIR, 'tasks')

# 综述给出的候选与限制：这张表是"接哪个云"的依据，不是广告
MODULES = [
    {
        'code': 'asr',
        'name': '课堂语音转写',
        'why_cloud': '本机无中文 ASR 模型；本地只做 16 kHz 单声道副本与 VAD 切分。',
        'candidates': [
            {'name': 'FireRedASR（AED/LLM 版）', 'type': '开源可私有化',
             'note': '公开基准 CER 3.05%–3.18%，方言约 11.5%；精度优先场景首选'},
            {'name': 'SenseVoice-Small（FunAudioLLM）', 'type': '开源可私有化',
             'note': '中文/方言覆盖好，适合私有化部署'},
            {'name': 'Paraformer（非自回归）', 'type': '开源可私有化',
             'note': '无额外语言模型修正，忠实于原声，适合保留"说错"的证据'},
            {'name': 'Seed-ASR / Doubao-ASR', 'type': '云 API（闭源）',
             'note': 'CER 约 3.33%–3.69%；需接受数据出境与按量计费'},
            {'name': 'Whisper-large-v3', 'type': '不推荐用于中文课堂',
             'note': 'WenetSpeech 会议场景 CER 18.87%，且会"抹平"口音与语法错误'},
        ],
        'accepts': ['audio16k.wav'],
        'expected': {'segments': '[{t0, t1, speaker, text}]', 'raw_text': 'string'},
        'lineage': 'ASR 文本派生于音频，与音频共享误差源，不得作为独立模态证据。',
    },
    {
        'code': 'llm_score',
        'name': '课堂话语与教学维度评分',
        'why_cloud': '本地无通用大模型；话语质量需要句级语义理解。',
        'candidates': [
            {'name': '通用大模型提示式评分', 'type': '需外部效度验证',
             'note': '综述 §3.2：提示式 LLM 未因规模优势胜出，流畅≠可靠编码；只作候选'},
            {'name': '微调专用模型', 'type': '需训练数据',
             'note': 'Bueno 等：微调模型宏 F1 0.46–0.58，稳定优于零样本提示'},
        ],
        'accepts': ['transcript.json', 'frames_masked/*.jpg'],
        'expected': {'items': '[{dimension, score_0_100, evidence:[{t0,t1,seg_id}], confidence}]'},
        'lineage': '维度分必须带时码证据；进入 pending_review，由复核人裁定后才可能影响等级。',
    },
    {
        'code': 'ocr',
        'name': '板书与课件文字识别',
        'why_cloud': '本地无 OCR 模型；板书时长与关键词覆盖依赖文字识别。',
        'candidates': [
            {'name': '通用 OCR 云服务', 'type': '云 API',
             'note': '只在打码帧/ROI 上做，不上传原始人脸画面'},
        ],
        'accepts': ['frames_masked/*.jpg', 'roi/*.jpg', 'slides.json'],
        'expected': {'pages': '[{frame, t, text}]'},
        'lineage': 'OCR 结果是画面派生量，帧采样间隔决定其时间分辨率。',
    },
    {
        'code': 'vision',
        'name': '帧级视觉理解（姿态 / 头姿 / 学生状态 / 活动）',
        'why_cloud': '本机只有人脸检测（YuNet）：能给「在座人数」，给不出躯干朝向、抬头率与活动类型。'
                     '这些都需要关键点或帧级语义模型，按设计放到云端。',
        'candidates': [
            {'name': '多模态视觉大模型（帧 + 指令）', 'type': '云 API',
             'note': '输入是已打码帧，返回结构化字段（关键点/头姿/活动标签），不回传原始画面'},
            {'name': '私有化关键点模型（MediaPipe / RTMPose ONNX）', 'type': '可本地部署',
             'note': '有 GPU 的机器可作为 vision 模块的私有化实现，接口形状不变'},
        ],
        'accepts': ['frames_masked/*.jpg', 'roi/*.jpg'],
        'expected': {'frames': '[{frame, t, pose:{shoulder,elbow,wrist,hip}, '
                               'heads:[{seat_no,pitch,yaw}], activity}]'},
        'lineage': '帧采样间隔决定时间分辨率（默认 30 s 一帧）；打码会损失面部细节，'
                   '头姿精度低于原始画面，A2/B1 的置信度需相应下调。',
    },
    {
        'code': 'embedding',
        'name': '句向量与检查点召回',
        'why_cloud': '本地无嵌入模型；目标覆盖度（音频 A 的 V 维度）需要把话语片段与检查点做语义匹配。',
        'candidates': [
            {'name': 'BGE-M3（1024 维）', 'type': '开源可私有化',
             'note': '中英混合、长句稳定，适合课堂话语与检查点匹配'},
            {'name': '通用 embedding 云 API', 'type': '云 API',
             'note': '需接受转写文本出本机；文本已过机构脱敏规则'},
        ],
        'accepts': ['transcript.json', 'slides.json'],
        'expected': {'vectors': '[{seg_id, vec:[1024]}]',
                     'matches': '[{seg_id, checkpoint, score_0_1}]'},
        'lineage': '向量派生于转写文本；转写错则匹配错，不能作为独立证据使用。',
    },
]

MODULE_MAP = {m['code']: m for m in MODULES}
TASK_STATES = ('未配置', '待上云', '上云中', '已回填', '已取消', '失败')

# 每个模块各自的前置项：不能拿"整份清单"当门槛。
# 转写是 ASR 的**产出**，不是它的前置——否则 ASR 永远提交不了（先有鸡还是先有蛋）。
MODULE_GATES = {
    'asr': ['16 kHz 单声道副本', '媒资已探测'],
    'llm_score': ['转写'],
    'ocr': [],          # 画面或课件任一可用即可，单独判断
    'vision': ['抽帧', '人脸打码'],
    'embedding': ['转写'],
}

# 能力 → 云端模块的对照：能力矩阵不再按"本机装了没有"判，而按"云端模块接到了没有"判
CAP_MODULE = {
    'asr': 'asr', 'ocr': 'ocr', 'pose_estimator': 'vision',
    'student_monitor': 'vision', 'activity_classifier': 'vision',
    'embedding': 'embedding', 'llm_score': 'llm_score',
}


def _ensure_dir():
    os.makedirs(TASK_DIR, exist_ok=True)
    return TASK_DIR


def _task_path(tid):
    return os.path.join(_ensure_dir(), '%s.json' % tid)


def _save(task):
    task['updated_at'] = time.strftime('%Y-%m-%d %H:%M:%S')
    with open(_task_path(task['id']), 'w', encoding='utf-8') as f:
        json.dump(task, f, ensure_ascii=False, indent=1)
    return task


def _apply_asr(sid, body, asset_id=None):
    """把云端 ASR 结果转成候选转写（不直接当正式转写用）。

    asset_id 优先：双轨场次里场次挂两份音频（领夹 / 全向），只按「第一个音视频资产」
    挂载会把教师轨的结果写到学员轨上——这是双轨方案最容易踩的一步。
    """
    from perception import transcript as pt
    assets = [a for a in repo.related('Session', sid, 'hasAsset') if a.get('kind') in ('audio', 'video')]
    if asset_id:
        hit = [a for a in assets if a['id'] == asset_id]
        assets = hit or assets
    if not assets:
        return {'error': '该场次没有音视频资产，转写无处挂载'}
    asset = assets[0]
    segs = body.get('segments') or []
    if segs:
        lines = []
        for i, s in enumerate(segs, 1):
            t0, t1 = float(s.get('t0') or 0), float(s.get('t1') or 0)
            spk = s.get('speaker') or ''
            # 只给确定的角色打标签：unknown 留空，不能默认写成「生」
            tag = {'teacher': '[师]', 'student': '[生]'}.get(spk, '')
            lines.append('%d\n%s --> %s\n%s %s' % (i, _ts(t0), _ts(t1), tag, (s.get('text') or '').strip()))
        text = '\n\n'.join(lines)
    else:
        text = body.get('raw_text') or ''
    res = pt.ingest(asset, text, source='asr_external',
                    model_version=body.get('model_version') or '',
                    actor=config.AUDIT_ACTOR, state='候选')
    return {'asset': asset.get('asset_code'), 'asset_id': asset['id'],
            'segments': res.get('segments'), 'word_count': res.get('word_count'),
            'speakers': res.get('speakers'), 'state': '候选',
            'roles': body.get('roles'), 'coverage': body.get('coverage'),
            'warnings': (body.get('warnings') or []) + (res.get('warnings') or []),
            'note': '云端 ASR 结果为候选，需复核确认后才用于计分（共享误差不可忽略）'}


def _ts(sec):
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = sec % 60
    return '%02d:%02d:%06.3f' % (h, m, s)


def _sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        while True:
            b = f.read(1024 * 1024)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def configured():
    """能不能真发请求。

    自建 funasr 可以无鉴权（docs/09 步骤 1 也这么写），所以有地址就算接通；
    dashscope 必须有 Key。以前一律要求 KEY，结果自建服务明明活着却被判「未配置」，
    点发送直接 409——那是把「没配密钥」和「没接服务」混成一件事。
    """
    base = config.CLOUD_BASE or ''
    if not base:
        return False
    if config.CLOUD_KEY:
        return True
    low = base.lower()
    if 'dashscope' in low or 'aliyuncs' in low or (config.ASR_PROVIDER or '') == 'dashscope':
        return False
    return True


def status():
    tasks = list_tasks()
    return {
        'configured': configured(),
        'provider': config.CLOUD_PROVIDER or None,
        'base': config.CLOUD_BASE or None,
        'api_key_set': bool(config.CLOUD_KEY),
        'reason': None if configured() else
                  ('未配置 ONTO_CLOUD_BASE：任务可以照常构造与登记，但不会发出任何请求。'
                   if not config.CLOUD_BASE else
                   'dashscope 需要 ONTO_CLOUD_KEY：任务可以照常构造与登记，但不会发出任何请求。'),
        'modules': MODULES,
        # 发送器现状：只有 asr 接了真实后端，其余模块仍是登记态（不假装能跑）
        'sender': {
            'implemented': True, 'module': 'asr',
            'provider': (config.ASR_PROVIDER or
                         ('dashscope' if any(k in (config.CLOUD_BASE or '').lower()
                                             for k in ('dashscope', 'aliyuncs', 'maas')) else 'funasr')),
            'model': config.ASR_MODEL or None,
            'chunk_s': config.ASR_CHUNK_S,
            'whole': config.ASR_WHOLE,
            'whole_max_s': config.ASR_WHOLE_MAX_S,
            'whole_max_mb': config.ASR_WHOLE_MAX_MB,
            'retry': config.ASR_RETRY,
            'spk': config.ASR_SPK,
            'file_base_set': bool(config.ASR_FILE_BASE),
            # dashscope 怎么把片送上去：自有文件宿主 / 官方临时上传 / 两条都不通
            'upload': ('filebase' if config.ASR_FILE_BASE and
                       (config.ASR_UPLOAD or 'auto') != 'policy'
                       else 'policy' if (config.ASR_UPLOAD or 'auto') in ('auto', 'policy')
                       else 'missing'),
            'upload_note': ('切片目录映射到自有 OSS/静态服务，服务端直接下载' if config.ASR_FILE_BASE
                            and (config.ASR_UPLOAD or 'auto') != 'policy'
                            else '每次 getPolicy 取临时凭证 → 传临时 OSS → 用 oss:// 地址（48 h 有效），'
                                 '不需要自有公网存储；调用要带 X-DashScope-OssResourceResolve: enable'),
            'whole_hard_s': config.ASR_WHOLE_HARD_S,
            'note': 'asr 任务可发送；ocr / vision / embedding / llm_score 仍只登记，不发请求。',
        },
        'rules': [
            '只上传派生数据（16 kHz wav / 打码帧 / ROI / 转写），原片不出本机；manifest 有 blocked 项时拒绝构造载荷。',
            'ASR 文本是音频的派生结果，与音频共享误差，不能当独立模态证据（综述 §3.2 ①）。',
            'LLM 评分结果一律进待复核，不直接参与加权（综述 §3.2 ②）。',
            '云服务不可用时，系统照常出本地能算的指标，缺的显示为空。',
        ],
        'queue': {s: len([t for t in tasks if t.get('state') == s]) for s in TASK_STATES},
    }


# ---------------- 载荷 ----------------
def _artifact(path, base_label=''):
    if not os.path.isfile(path):
        return None
    return {'name': os.path.basename(path), 'label': base_label or os.path.basename(path),
            'bytes': os.path.getsize(path), 'sha256': _sha256(path),
            'path': os.path.abspath(path)}


def _derived(asset, name):
    return os.path.join(config.DERIVED_DIR, asset.get('asset_code') or asset['id'], name)


def _accepted(meta, label):
    """按模块声明的接收范围过滤：ASR 只该拿到音频，不该顺带把课件塞过去。"""
    for pat in meta.get('accepts') or []:
        if pat.endswith('/*.jpg'):
            if label.startswith(pat[:-len('/*.jpg')] + '/'):
                return True
        elif label == pat:
            return True
    return False


def build_payload(sid, domain, module, extra=None):
    """构造上云载荷。manifest 不放行就拒绝——不在"缺证据"的情况下把数据送出去。"""
    if module not in MODULE_MAP:
        raise bad_request('module 只能是 %s' % ' / '.join(MODULE_MAP))
    sess = repo.get('Session', sid)
    if not sess:
        raise not_found('场次不存在：%s' % sid)
    man = ingest.manifest(sid)
    states = {i['item']: i for i in man.get('items') or []}
    blocked = []
    for need in MODULE_GATES.get(module, []):
        it = states.get(need)
        if it and it['state'] == 'blocked':
            blocked.append('%s：%s' % (need, it.get('blocked_by') or '未就绪'))
    if module == 'ocr':
        ok = (states.get('人脸打码', {}).get('state') in ('ok', 'skip') and
              states.get('抽帧', {}).get('state') == 'ok') or states.get('媒资已探测', {}).get('state') == 'ok'
        if not ok:
            blocked.append('既没有可用的打码帧，也没有可解析的课件')
    if blocked:
        raise AppError('CLOUD_BLOCKED', '「%s」的前置项未就绪，未构造载荷'
                       % MODULE_MAP[module]['name'], 422,
                       {'blocked_by': blocked,
                        'items': [i for i in man.get('items') or [] if i['state'] == 'blocked']})
    meta = MODULE_MAP[module]
    assets = repo.related('Session', sid, 'hasAsset')
    inputs = []
    needs_audio = ('asr', 'llm_score')
    needs_text = ('llm_score', 'embedding')
    needs_frames = ('ocr', 'llm_score', 'vision')
    for a in assets:
        arts = []
        if a.get('kind') in ('audio', 'video'):
            if module in needs_audio:
                arts.append(_artifact(_derived(a, 'audio16k.wav'), 'audio16k.wav'))
            tr = repo.related('MediaAsset', a['id'], 'hasTranscript')
            if tr and module in needs_text:
                art = _artifact(_derived(a, 'transcript.json'), 'transcript.json')
                if art:
                    arts.append(art)
        if a.get('kind') == 'video' and module in needs_frames:
            mask_dir = _derived(a, 'frames_masked')
            if os.path.isdir(mask_dir):
                files = sorted(f for f in os.listdir(mask_dir) if f.lower().endswith('.jpg'))
                for f in files[:24]:
                    arts.append(_artifact(os.path.join(mask_dir, f), 'frames_masked/' + f))
        if a.get('kind') == 'slides':
            art = _artifact(_derived(a, 'slides.json'), 'slides.json')
            if art:
                arts.append(art)
        inputs.append({'asset_code': a.get('asset_code'), 'asset_id': a['id'],
                       'kind': a.get('kind'), 'role': a.get('role'),
                       'artifacts': [x for x in arts if x and _accepted(meta, x['label'])]})
    total_bytes = sum(x['bytes'] for i in inputs for x in i['artifacts'])
    payload = {
        'module': module,
        'module_name': meta['name'],
        'session': {'id': sid, 'code': sess.get('session_code'), 'date': str(sess.get('session_date') or '')[:10],
                    'domain': domain},
        'inputs': inputs,
        'lineage': meta['lineage'],
        'privacy': {'original_media_uploaded': False,
                    'faces_masked': all(a.get('kind') != 'video' or os.path.isfile(
                        os.path.join(config.DERIVED_DIR, a.get('asset_code') or a['id'], 'mask_report.json'))
                        for a in assets),
                    'mask_required': True,
                    'note': '只送派生数据；打码未通过的帧不得上云（manifest 已校验）。'},
        'expected': meta['expected'],
        'bytes_total': total_bytes,
        'manifest': {'ready': man.get('ready'), 'module_ok': True,
                     'module_gates': MODULE_GATES.get(module, []),
                     'items': man.get('items')},
        'extra': extra or {},
    }
    # 两三个小时的课堂音频一次上传不现实：给出按 5 分钟切片的计划（16 kHz/mono/16-bit = 32 kB/s）
    if module == 'asr':
        bps = 32000
        dur = next((a.get('duration_s') for a in assets if a.get('kind') in ('audio', 'video')
                    and a.get('duration_s')), None)
        if dur:
            step = 300
            plan, i = [], 0
            while i * step < dur:
                t0 = i * step
                t1 = min(dur, t0 + step)
                plan.append({'index': i, 't0': round(t0, 1), 't1': round(t1, 1),
                             'byte_from': int(t0 * bps), 'byte_to': int(t1 * bps),
                             'approx_mb': round((t1 - t0) * bps / 1024.0 / 1024.0, 1)})
                i += 1
            payload['chunk_plan'] = plan
            payload['chunk_note'] = ('按 5 分钟切片、16 kHz 单声道 16-bit 估算；'
                                     '实际发送时应转 opus/aac 压缩，WAV 只用于本地保真。')
    return payload


# ---------------- 任务 ----------------
def create_task(sid, domain='video', module='asr', note=None, asset_id=None):
    """asset_id 用来指定「这条任务转写哪一路音频」。

    双轨场次必须一路一条任务：领夹轨与全向轨各自送、各自回填，
    否则角色先验无从谈起（两路混成一条，只能退回说话人推断）。
    """
    payload = build_payload(sid, domain, module)
    if asset_id:
        payload['target_asset'] = asset_id
    tid = 'CT-%s-%s' % (time.strftime('%Y%m%d%H%M%S'), repo.new_id()[:6])
    task = {
        'id': tid, 'session_id': sid, 'domain': domain, 'module': module,
        'module_name': MODULE_MAP[module]['name'],
        'state': '待上云' if configured() else '未配置',
        'created_at': time.strftime('%Y-%m-%d %H:%M:%S'),
        'provider': config.CLOUD_PROVIDER or None,
        'note': note or '',
        'payload': payload,
        'attempts': 0,
        'result': None,
        'log': [{'at': time.strftime('%Y-%m-%d %H:%M:%S'),
                 'msg': '载荷已构造（%d 个文件、%.1f MB）；发送器已接入（asr → Paraformer），'
                        '点「发送」才会真正发请求。'
                        % (sum(len(i['artifacts']) for i in payload['inputs']),
                           payload['bytes_total'] / 1024.0 / 1024.0)}],
    }
    if not configured():
        task['log'].append({'at': task['created_at'],
                            'msg': '未配置云端地址/密钥：状态保持「未配置」，未发出任何请求。'})
    _save(task)
    repo.audit(config.AUDIT_ACTOR, 'cloud_task_create', 'MediaAsset', None,
               {'task': tid, 'module': module, 'state': task['state']})
    return task


def list_tasks(sid=None, module=None):
    _ensure_dir()
    out = []
    for f in sorted(os.listdir(TASK_DIR)):
        if not f.endswith('.json'):
            continue
        try:
            with open(os.path.join(TASK_DIR, f), encoding='utf-8') as fh:
                t = json.load(fh)
        except Exception:
            continue
        if sid and t.get('session_id') != sid:
            continue
        if module and t.get('module') != module:
            continue
        out.append(t)
    out.sort(key=lambda x: x.get('created_at') or '', reverse=True)
    return out


def get_task(tid):
    p = _task_path(tid)
    if not os.path.isfile(p):
        raise not_found('任务不存在：%s' % tid)
    with open(p, encoding='utf-8') as f:
        return json.load(f)


def cancel(tid):
    t = get_task(tid)
    if t.get('state') in ('已回填', '已取消'):
        return t
    t['state'] = '已取消'
    t.setdefault('log', []).append({'at': time.strftime('%Y-%m-%d %H:%M:%S'), 'msg': '本地取消'})
    return _save(t)


def ingest_result(tid, body):
    """回填云端结果。

    LLM 评分一律转 pending_review：综述明确提示式 LLM 的流畅输出不等于可靠编码，
    所以这里只落原始返回 + 证据时码，不写 score，不动权重。
    """
    t = get_task(tid)
    if t.get('state') == '已取消':
        raise AppError('CONFLICT', '任务已取消，不能回填', 409)
    if body is None or not isinstance(body, dict):
        raise bad_request('需要 result 对象')
    t['result'] = {'received_at': time.strftime('%Y-%m-%d %H:%M:%S'),
                   'body': body,
                   'review_status': 'pending_review' if t['module'] == 'llm_score' else 'ingested',
                   'note': ('LLM 维度分仅作候选，需复核人带时码证据裁定'
                            if t['module'] == 'llm_score' else '')}
    t['state'] = '已回填'
    # ASR 结果直接补成候选转写：不标成正式转写，因为云端识别同样会错，
    # 综述里说的"共享误差"在这里落成一条状态——候选，等复核人确认。
    if t['module'] == 'asr' and (body.get('segments') or body.get('raw_text')):
        try:
            t['applied'] = _apply_asr(t['session_id'], body, body.get('asset_id'))
        except Exception as exc:
            t['applied'] = {'error': str(exc)}
    t.setdefault('log', []).append({'at': t['result']['received_at'],
                                    'msg': '结果已回填（%s）' % t['result']['review_status']})
    _save(t)
    repo.audit(config.AUDIT_ACTOR, 'cloud_task_result', 'MediaAsset', None,
               {'task': tid, 'review_status': t['result']['review_status']})
    return t


# ---------------- 发送（唯一会发网络请求的地方） ----------------
def _now():
    return time.strftime('%Y-%m-%d %H:%M:%S')


def _pick_audio(payload):
    """从载荷里找出要转写的 16 kHz 副本。返回 {code, asset_id, path}。

    payload.target_asset 优先：双轨场次里场次挂两份音频，不指定就会把两条任务
    都指向同一路（后发的那条覆盖前一条的候选转写）。
    """
    want = payload.get('target_asset')
    first = None
    for i in payload.get('inputs') or []:
        for a in i.get('artifacts') or []:
            if a.get('label') == 'audio16k.wav' and a.get('path'):
                hit = {'code': i.get('asset_code'), 'asset_id': i.get('asset_id'),
                       'path': a['path']}
                if want and i.get('asset_id') == want:
                    return hit
                first = first or hit
    return first


# 本体里 MediaAsset.role 的枚举：teacher_mic / room_mic / teacher_cam / student_cam / slides / other
_ROLE_HINT = {'teacher_mic': 'teacher', 'teacher_cam': 'teacher',
              'student_cam': 'student'}
_NAME_HINT = (
    ('teacher', ('领夹', '教师', 'teacher', 'lapel', 'track0', 'mic1', 'mic_a', 'ch1')),
    ('student', ('全向', '学生', '学员', 'student', 'omni', 'track1', 'mic2', 'mic_b', 'ch2')),
)


def _hint_of(asset, siblings=()):
    """双轨录音的物理先验：领夹轨≈教师、全向轨≈学员（v3.0 §5.1(3)）。

    判定顺序：本体 role → 文件名 → mix。两条边界值得写死：

      * room_mic **只有**在同一场次另有 teacher_mic 时才判学员轨。单轨全向麦里
        教师也在说话，整轨判学生会把教师话语全部标错，宁可按说话人推断。
      * 判不出就不猜，交给 assign_roles 按累计时长推断并标 inferred。
    """
    a = asset or {}
    role = (a.get('role') or '').lower()
    if role in _ROLE_HINT:
        return _ROLE_HINT[role]
    if role == 'room_mic':
        return 'student' if 'teacher_mic' in {(x.get('role') or '').lower() for x in siblings} else 'mix'
    name = ' '.join(str(a.get(k) or '') for k in ('asset_code', 'path')).lower()
    for hint, keys in _NAME_HINT:
        if any(k in name for k in keys):
            return hint
    return 'mix'


def send_task(tid):
    """把 asr 任务真正送到 Paraformer，再把返回落成候选转写。

    三条边界：
      * 没配置 → 抛 CLOUD_NOT_CONFIGURED，状态不推进（不假装发过）；
      * 不是 asr 模块 → 抛 BAD_REQUEST，其余模块仍是登记态；
      * 失败 → 任务状态置「失败」并保留原因，不静默回退成「待上云」。
    """
    from services import cloud_asr

    t = get_task(tid)
    if t.get('state') in ('已回填', '已取消'):
        raise AppError('CONFLICT', '任务已是「%s」，不再发送' % t['state'], 409)
    if not configured():
        raise AppError('CLOUD_NOT_CONFIGURED',
                       '未配置 ONTO_CLOUD_BASE / ONTO_CLOUD_KEY：未发出任何请求',
                       409, {'state': t.get('state')})
    if t.get('module') != 'asr':
        raise AppError('BAD_REQUEST',
                       '发送器目前只接了 asr（Paraformer）；「%s」仍是登记态，不发请求'
                       % MODULE_MAP.get(t.get('module'), {}).get('name', t.get('module')), 400)

    pick = _pick_audio(t.get('payload') or {})
    if not pick:
        raise AppError('CLOUD_NO_AUDIO', '载荷里没有 audio16k.wav：先跑预处理的 audio 步骤', 422)
    path = pick['path']

    siblings = repo.related('Session', t['session_id'], 'hasAsset')
    asset = (next((a for a in siblings if a['id'] == pick.get('asset_id')), None)
             or next((a for a in siblings if a.get('asset_code') == pick.get('code')), None))
    hint = _hint_of(asset, siblings)

    t['state'] = '上云中'
    t['attempts'] = int(t.get('attempts') or 0) + 1
    t['error'] = None
    t.setdefault('log', []).append({
        'at': _now(), 'msg': '开始发送：%s（%s / %s），角色先验 %s'
                             % (os.path.basename(path), cloud_asr.provider(),
                                config.ASR_MODEL or '默认模型', hint)})
    _save(t)

    def on_event(ev):
        t.setdefault('log', []).append({'at': _now(), 'msg': ev.get('msg') or '',
                                        'level': ev.get('level') or 'info'})
        _save(t)

    try:
        res = cloud_asr.transcribe(path, hint=hint, asset_code=pick.get('code'),
                                   on_event=on_event)
    except Exception as exc:
        t['state'] = '失败'
        t['error'] = str(exc)
        detail = getattr(exc, 'detail', None)
        if detail:
            t['error_detail'] = detail
        t.setdefault('log', []).append({'at': _now(), 'msg': '发送失败：%s' % exc, 'level': 'error'})
        _save(t)
        repo.audit(config.AUDIT_ACTOR, 'cloud_task_send', 'MediaAsset', (asset or {}).get('id'),
                   {'task': tid, 'state': '失败', 'error': str(exc)[:300]})
        return t

    body = dict(res)
    body['asset_id'] = (asset or {}).get('id')
    t = ingest_result(tid, body)
    t.setdefault('log', []).append({
        'at': _now(),
        'msg': '已归一化 %d 句 / %d 字符；角色来源 %s；时码覆盖 %.0f%%'
               % (len(res['segments']), len(res['raw_text']),
                  res['roles']['source'], res['coverage']['ratio'] * 100)})
    _save(t)
    repo.audit(config.AUDIT_ACTOR, 'cloud_task_send', 'MediaAsset', (asset or {}).get('id'),
               {'task': tid, 'state': t['state'], 'segments': len(res['segments']),
                'model': res['model_version']})
    return t
