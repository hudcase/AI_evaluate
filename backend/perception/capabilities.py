#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""perception.capabilities — 能力矩阵

本项目的分工是「本地预处理 + 云端模型计算」：

  * 本地只做**不需要模型**的事：解码、抽音频、重采样、VAD、F0、抽帧、人脸打码；
  * 需要模型的事（ASR、OCR、姿态与头姿、学生状态、活动分类、句向量、话语评分）
    一律走 `services/cloud.py` 的五个模块，数据以**派生量**形式出本机。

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
SENDER_MODULES = {'asr': 'services/cloud_asr.py'}


def _try(mod):
    try:
        __import__(mod)
        return True, ''
    except Exception as exc:
        return False, str(exc).split('\n')[0][:200]


CLOUD_CAPS = [
    {'code': 'asr', 'name': '课堂语音转写', 'module': 'asr',
     'affects': ['audio/A', 'audio/B1', 'audio/B4', 'audio/B5', 'audio/B6', 'video/C1'],
     'reason': '本地不做 ASR 推理：只产出 16 kHz 单声道副本与 VAD 切分，转写由模型完成。'
               '已接真实发送器（自建 funasr / 阿里云 paraformer-v2），整段超 6600 s 自动切片；'
               '未接入时可用「导入转写」（SRT/JSON/TSV/带时码文本 + [师]/[生] 角色）补位。',
     'ready_note': '发送器已就绪：{provider}。回填结果为「候选」，核对后才参与 B1/B4/B6/C1 计分。',
     'fix': 'dashscope：ONTO_CLOUD_BASE=https://dashscope.aliyuncs.com + ONTO_CLOUD_KEY=sk-…；'
            '自建：ONTO_CLOUD_BASE=http://内网地址:8000，无需密钥；'
            '无外网时可用 tools/local_asr_server.py 在本机跑（需另装 sherpa-onnx，见 docs/09）'},
    {'code': 'ocr', 'name': '课件与板书文字识别', 'module': 'ocr',
     'affects': ['video/A5'],
     'reason': '本地无 OCR 模型；念读判据要比对 ASR 文本与课件文字，只能在云端做。',
     'fix': '提交 ocr 任务：输入是已打码帧与 slides.json，不上传原始人脸画面'},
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
    {'code': 'embedding', 'name': '句向量与检查点召回（BGE-M3）', 'module': 'embedding',
     'affects': ['audio/A'],
     'reason': '目标覆盖度（音频 A 的 V 维度）要把话语片段与检查点做语义匹配，本地无嵌入模型。',
     'fix': '提交 embedding 任务；未接入时 A 的 V 维度退回关键词规则并标注低精度'},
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


def _provider_of(code):
    """「提供方」要能看出用的是哪家、哪个型号，而不是只说一句「云端」。"""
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
            fix = '点「发送」返回 400（本版只实现了 asr 的发送器）；' + fix
        reason = c['reason']
        if status == 'ready':
            note = (c.get('ready_note') or '').format(provider=provider)
            reason = note or reason
        elif status == 'pending':
            reason = '尚未接入（发送器已实现，配好地址即用）：' + reason
        else:
            reason = '只登记、不发请求：' + reason
        items.append({
            'code': c['code'], 'channel': 'cloud', 'name': c['name'],
            'available': ready, 'provider': provider, 'status': status,
            'sender': SENDER_MODULES.get(c['module'], ''),
            'cloud_module': c['module'],
            'cloud_module_name': mod.get('name'),
            'cloud_gates': gates.get(c['module'], []),
            'reason': reason,
            'affects': c['affects'], 'fix': fix,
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
            'cloud_available': sum(1 for i in cloud_items if i['available']),
            'cloud_total': len(cloud_items),
            'cloud_configured': cloud_ok,
            'cloud_registered': sum(1 for i in cloud_items if i['status'] == 'registered'),
            'sender_ready': sum(1 for i in cloud_items if i['status'] == 'ready'),
            'sender_total': sum(1 for i in cloud_items if i['sender']),
        },
        'channels': {
            'local': '本地预处理：解码、抽音频、重采样、VAD、F0、抽帧、人脸打码（不需要模型）',
            'cloud': '云端模型：asr 已有真实发送器（自建 funasr / dashscope paraformer-v2）；'
                     'ocr、姿态/头姿、学生状态、活动分类、句向量、话语评分只有载荷与门禁，'
                     '点发送返回 400',
            'none': '明确不做：虹膜注视（可行性批注已判不可行）',
        },
    }
