#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""perception.capabilities — 能力矩阵

本项目的分工是「本地预处理 + 模型计算」，其中模型计算有**两条路**：

  * 本地预处理：解码、抽音频、重采样、VAD、F0、抽帧、人脸打码——不需要模型，一直在本机；
  * 课件文字 / 检查点召回这两件，本机与云端**都有实现**，走哪条由
    `services/channels.py` 决定（默认云端，界面「跑在哪」按钮可切）；
  * 转写只走云端（本机不提供 ASR 推理）；姿态与头姿、学生状态、活动分类、话语评分
    也只有云端一路（本机没有对应模型）。

因此这张矩阵不再按「本机装了没有」判，而按「云端模块接到了没有」判：
  * `channel='local'`  → 看本机是否真的可用（ffmpeg / numpy / cv2 / YuNet）；
  * `channel='cloud'`  → 看 `ONTO_CLOUD_BASE/KEY` 是否配置、以及该模块的前置项是否齐备；
  * `channel='none'`   → 明确不做（虹膜），保留参数位。

三态而不是两态：可用 / 云端待配置 / 不可用。把"没配云端"说成"没这能力"是不诚实的，
把"没配云端"说成"可用"更糟。
"""
import os

import config

# 有真实发送器的模块：只有 asr（`services/cloud_asr.py`，自建 funasr / dashscope 两个后端）。
# 其余模块只有载荷、门禁与登记，点「发送」一律 400。这两类必须在矩阵里分开——
# 否则云端一配置，七项全变「可用」，等于替对接方许了一个没兑现的诺。
# 本地也有实现的两路：切换按钮只给这两项，其余模块给了也没有第二条路。
# **转写不在这里**：本机不提供 ASR 推理（原 services/local_asr.py 已删），
# 课堂录音的说话人分离与错字率在 CPU 小模型上不达标，宁可只说"要接云端"。
LOCAL_CAPS = {
    'embedding': {'impl': 'services/local_embedding.py', 'name': 'char-bigram TF-IDF',
                  'note': '纯 Python、确定性；**词面相似度不是语义**，同义改写会漏，精度低于云端',
                  'fix': '无需依赖，随时可用'},
    'ocr': {'impl': 'services/local_ocr.py', 'name': 'RapidOCR（PP-OCR）',
            'note': '2–3 s/页；只识别缺文本层的页，页面图不出本机',
            'fix': 'pip install --target vendor rapidocr_onnxruntime 后可用'},
}


def channels_route(module):
    try:
        from services import channels
        return channels.get(module)
    except Exception:
        return None


SENDER_MODULES = {'asr': 'services/cloud_asr.py',
                  'embedding': 'services/cloud_embedding.py',
                  'ocr': 'services/cloud_ocr.py'}


def _try(mod):
    try:
        __import__(mod)
        return True, ''
    except Exception as exc:
        return False, str(exc).split('\n')[0][:200]


CLOUD_CAPS = [
    {'code': 'asr', 'name': '课堂语音转写', 'module': 'asr',
     'affects': ['audio/A', 'audio/B1', 'audio/B4', 'audio/B5', 'audio/B6', 'video/C1'],
     'reason': '本机不提供 ASR 推理（CPU 小模型的说话人分离与错字率不达标），转写只走云端。'
               '已接真实发送器（自建 funasr / 阿里云 paraformer-v2），整段超 6600 s 自动切片；'
               '未接入时可用「导入转写」（SRT/JSON/TSV/带时码文本 + [师]/[生] 角色）补位。',
     'ready_note': '发送器已就绪：{provider}。回填结果为「候选」，核对后才参与 B1/B4/B6/C1 计分。',
     'fix': 'dashscope：ONTO_CLOUD_BASE=https://dashscope.aliyuncs.com + ONTO_CLOUD_KEY=sk-…；'
            '自建：ONTO_CLOUD_BASE=http://内网地址:8000，无需密钥（funasr 兼容协议）'},
    {'code': 'ocr', 'name': '课件与板书文字识别', 'module': 'ocr',
     'affects': ['video/A5'],
     'reason': '课件文本层本地就能抽（PDF 字体、PPTX 的 XML），一个请求都不发；'
               '只有图片型页面、扫描页才需要 OCR。板书要先有人框出 ROI，'
               '否则整帧送识别会把学生与桌椅一起读进来。',
     'ready_note': '发送器已就绪：{provider}。只送缺文本层的页面渲染图，'
                   '结果写回 slides_text.json；A5 的 D 仍要人按时段标注。',
     'fix': 'dashscope：用 ONTO_CLOUD_KEY 调 qwen-vl-ocr（按页计费，单页约 2.5k tokens）；'
            '或把「跑在哪」切到本机：已随包 RapidOCR（PP-OCR onnx，CPU 2–3 s/页），页面图不出本机'},
    {'code': 'pose_estimator', 'name': '人体姿态与手部关键点', 'module': 'vision',
     'affects': ['video/A1', 'video/A2', 'video/A4'],
     'reason': '本地只有人脸检测（YuNet）；躯干朝向、双臂开合、手部动作需要关键点模型。',
     'fix': '提交 vision 任务（帧级视觉理解）；有 GPU 的机器也可把 MediaPipe / RTMPose '
            '作为同一模块的私有化实现，接口形状不变'},
    {'code': 'student_monitor', 'name': '学生状态（抬头率 / 分心 / 在座）', 'module': 'vision',
     'affects': ['video/B1', 'video/B2', 'video/B3'],
     'reason': 'YuNet 能给在座人数，给不出头姿与分心判定；学生区画面时间分辨率低，'
               '需要云端做帧级估计。',
     'fix': '提交 vision 任务，expected 里取 heads[] / activity；'
            '采样间隔决定精度，30 s 一帧只能出趋势，不能出瞬时率'},
    {'code': 'activity_classifier', 'name': '课堂活动结构分类', 'module': 'vision',
     'affects': ['video/C2'],
     'reason': '活动时间轴（讲授/讨论/练习切换）需要场景级分类模型。',
     'fix': '提交 vision 任务并声明需要 activity 字段；也可先人工登记活动时间轴'},
    {'code': 'embedding', 'name': '句向量与检查点召回（BGE-M3 / v3）', 'module': 'embedding',
     'affects': ['audio/A'],
     'reason': '目标覆盖度（音频 A 的 V 维度）要把话语片段与检查点做语义匹配，本地无嵌入模型。'
               '接入后只给「候选句 + 时码」供人判 c_jk，不自动定覆盖等级。',
     'ready_note': '发送器已就绪：{provider}。只送文本（已核对转写的教师话轮 + 检查点判据），'
                   '结果落任务 JSON，不写 InputValue、不出分。',
     'fix': 'dashscope：用 ONTO_CLOUD_KEY 调 text-embedding-v3（单次 ≤10 条）；'
            '自建：ONTO_EMBED_BASE 指向 OpenAI 兼容端点（BGE-M3 可 CPU 跑），无需密钥；'
            '或切到本机词面召回（char-bigram TF-IDF，零依赖，但**词面不是语义**，只当粗筛）'},
    {'code': 'llm_score', 'name': '课堂话语维度评分', 'module': 'llm_score',
     'affects': ['audio/A', 'video/A5'],
     'reason': '话语质量需要句级语义理解；综述 §3.2 指出提示式 LLM 的流畅输出不等于可靠编码。',
     'fix': '提交 llm_score 任务；结果一律进「待复核」，不写分、不动权重'},
]


def _cloud_state():
    try:
        from services import cloud
        return cloud.configured(), cloud.MODULE_MAP, cloud.MODULE_GATES
    except Exception:
        return False, {}, {}


def _channel_of(code):
    """这一项当前走哪条路。矩阵里的「提供方」必须跟通道一致，否则切换了看不出来。"""
    try:
        from services import channels
        return channels.get(code)
    except Exception:
        return None


def _local_state(module):
    """本机那条路能不能走、缺什么。前端按钮的 disabled 与 title 都吃这一份。"""
    try:
        from services import channels
        return channels.local_state(module)
    except Exception as exc:
        return {'available': False, 'missing': ['导入失败：%s' % exc]}


def _provider_of(code):
    """「提供方」要能看出用的是哪家、哪个型号，而不是只说一句「云端」。"""
    if code == 'ocr':
        try:
            if _channel_of('ocr') == 'local':
                from services import local_ocr as lo
                return '本地 · %s' % lo.model()
            from services import cloud_ocr as co
            return '%s · %s' % ('阿里云 DashScope' if co.provider() == 'dashscope' else '自建 OCR',
                                co.model())
        except Exception:
            return '云端 · 文字识别'
    if code == 'embedding':
        try:
            if _channel_of('embedding') == 'local':
                from services import local_embedding as le
                return '本地 · %s' % le.model()
            from services import cloud_embedding as ce
            return '%s · %s' % ('阿里云 DashScope' if ce.provider() == 'dashscope' else '自建嵌入服务',
                                ce.model())
        except Exception:
            return '云端 · 句向量'
    if code != 'asr':
        return '云端 · %s' % (config.CLOUD_PROVIDER or config.CLOUD_BASE or '已配置')
    base = (config.CLOUD_BASE or '').lower()
    dash = 'dashscope' in base or 'aliyuncs' in base or config.ASR_PROVIDER == 'dashscope'
    model = config.ASR_MODEL or ('paraformer-v2' if dash else 'paraformer')
    return ('阿里云 DashScope · %s' % model) if dash else ('自建 funasr · %s' % model)


def matrix():
    ffmpeg, ff_src = config.find_ffmpeg()
    ffprobe, fp_src = config.find_ffprobe()
    has_np, np_err = _try('numpy')
    has_cv2, cv2_err = _try('cv2')
    face_model = os.path.isfile(config.FACE_MODEL)
    cloud_ok, modules, gates = _cloud_state()

    items = [
        {'code': 'ffmpeg', 'channel': 'local', 'name': '音视频解码与抽帧',
         'available': bool(ffmpeg), 'provider': ff_src if ffmpeg else '',
         'reason': '' if ffmpeg else '未找到 ffmpeg；抽帧、转码、音频抽取均不可用',
         'affects': ['probe', 'frames', 'audio'], 'fix': '运行 安装影音组件.bat'},
        {'code': 'ffprobe', 'channel': 'local', 'name': '媒体探测',
         'available': bool(ffprobe), 'provider': fp_src if ffprobe else '',
         'reason': '' if ffprobe else '未找到 ffprobe；退回 cv2/文件头探测',
         'affects': ['probe'], 'fix': '运行 安装影音组件.bat'},
        {'code': 'numpy', 'channel': 'local', 'name': '信号与矩阵计算',
         'available': has_np, 'provider': 'vendor/numpy' if has_np else '',
         'reason': np_err, 'affects': ['vad', 'f0', 'audio'],
         'fix': '确认 vendor/numpy 与 vendor/numpy.libs 同时存在'},
        {'code': 'cv2', 'channel': 'local', 'name': '帧解码与人脸检测',
         'available': has_cv2, 'provider': 'vendor/cv2' if has_cv2 else '',
         'reason': cv2_err, 'affects': ['mask', 'roi'], 'fix': '确认 vendor/cv2 存在'},
        {'code': 'face_yunet', 'channel': 'local', 'name': '人脸检测模型（YuNet）',
         'available': face_model, 'provider': config.FACE_MODEL if face_model else '',
         'reason': '' if face_model else '未找到 ONNX 模型，帧打码不可用',
         'affects': ['mask'], 'fix': '运行 安装影音组件.bat'},
    ]

    for c in CLOUD_CAPS:
        mod = modules.get(c['module']) or {}
        has_sender = c['module'] in SENDER_MODULES
        # 三态之外还有一个更根本的维度：有没有发送器。
        # registered = 只有载荷与门禁，配什么都发不出去；pending = 有发送器但没配置；
        # ready = 真能发请求。先判发送器，再判配置，顺序不能倒。
        if not has_sender:
            status = 'registered'
        elif cloud_ok and mod:
            status = 'ready'
        else:
            status = 'pending'
        ready = status == 'ready'
        provider = _provider_of(c['code']) if status == 'ready' else ''
        fix = c['fix']
        if status == 'registered':
            fix = '点「发送」返回 400（只实现了转写 / 召回 / 课件文字三个发送器）；' + fix
        reason = c['reason']
        if status == 'ready':
            note = (c.get('ready_note') or '').format(provider=provider)
            reason = note or reason
        elif status == 'pending':
            reason = '尚未接入（发送器已实现，配好地址即用）：' + reason
        else:
            reason = '只登记、不发请求：' + reason
        # 有两路（召回 / 课件文字）本地也能跑：把「现在走哪条」与「本机这条路能不能走、
        # 缺什么」一并给前端——`available`/`missing` 缺一个，按钮就会永远置灰且不说原因。
        routable = c['module'] in LOCAL_CAPS
        route = channels_route(c['module']) if routable else None
        route_local = None
        if routable:
            route_local = dict(LOCAL_CAPS[c['module']])
            st = _local_state(c['module'])
            route_local['available'] = bool(st.get('available'))
            route_local['missing'] = st.get('missing') or []
        if routable and route == 'local':
            status, ready = 'local', True
            provider = _provider_of(c['code'])
            reason = '本机实现（%s）：%s' % (provider, LOCAL_CAPS[c['module']]['note'])
            fix = LOCAL_CAPS[c['module']]['fix']
        items.append({
            'code': c['code'], 'channel': 'cloud', 'name': c['name'],
            'available': ready, 'provider': provider, 'status': status,
            'sender': SENDER_MODULES.get(c['module'], ''),
            'cloud_module': c['module'],
            'cloud_module_name': mod.get('name'),
            'cloud_gates': gates.get(c['module'], []),
            'reason': reason,
            'affects': c['affects'], 'fix': fix,
            'routable': routable, 'route': route,
            'route_local': route_local,
        })

    items.append({
        'code': 'gaze_estimator', 'channel': 'none', 'name': '虹膜 / 注视估计',
        'available': False, 'provider': '',
        'reason': '虹膜关键点在可行性批注中已判不可行（拍摄分辨率不足）；系统固定降级为头姿版并标注低精度',
        'affects': ['video/A3'], 'fix': '不计划实现，保留参数位',
    })

    local_ok = sum(1 for i in items if i['channel'] == 'local' and i['available'])
    cloud_items = [i for i in items if i['channel'] == 'cloud']
    return {
        'items': items,
        'summary': {
            'available': local_ok + sum(1 for i in cloud_items if i['available']),
            'total': len(items),
            'local_available': local_ok,
            'local_total': sum(1 for i in items if i['channel'] == 'local'),
            'cloud_available': sum(1 for i in cloud_items
                                   if i['available'] and i.get('route') != 'local'),
            'cloud_total': len(cloud_items),
            'cloud_configured': cloud_ok,
            'cloud_registered': sum(1 for i in cloud_items if i['status'] == 'registered'),
            # 走本机的那几路也算「就绪」：发送器不是只有云端的才算数
            'sender_ready': sum(1 for i in cloud_items if i['status'] in ('ready', 'local')),
            'route_local': sum(1 for i in cloud_items if i.get('route') == 'local'),
            'sender_total': sum(1 for i in cloud_items if i['sender']),
        },
        'channels': {
            'local': '本地预处理：解码、抽音频、重采样、VAD、F0、抽帧、人脸打码（不需要模型）',
            'cloud': '云端模型：asr（自建 funasr / dashscope paraformer-v2）、embedding'
                     '（dashscope text-embedding-v3 / 自建 BGE-M3）与 ocr（dashscope qwen-vl-ocr）'
                     '有真实发送器；姿态/头姿、学生状态、活动分类、话语评分只有载荷与门禁，'
                     '点发送返回 400',
            'none': '明确不做：虹膜注视（可行性批注已判不可行）',
        },
    }
