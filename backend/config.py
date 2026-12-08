#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""config.py — 路径、数据库与运行参数

所有可调项都走环境变量，默认值按本机现状给出。项目根目录由本文件位置推导，
因此整个目录可以整体搬走（含 runtime/ 与 vendor/）。
"""
import io
import os
import sys

BACKEND = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BACKEND)

# 让 vendor/ 里的 pymysql / numpy / cv2 可被导入（追加到末尾，不覆盖已装版本）
_VENDOR = os.path.join(ROOT, 'vendor')
if os.path.isdir(_VENDOR) and _VENDOR not in sys.path:
    sys.path.append(_VENDOR)

CONF_DIR = os.path.join(ROOT, 'conf', 'ontology')
DOCS_DIR = os.path.join(ROOT, 'docs')
FRONTEND_DIR = os.path.join(ROOT, 'frontend')


def _writable(path):
    try:
        os.makedirs(path, exist_ok=True)
        probe = os.path.join(path, '.write_probe')
        with open(probe, 'w') as f:
            f.write('ok')
        os.remove(probe)
        return True
    except Exception:
        return False


def _default_data_dir():
    """项目目录不可写（例如被放进 Program Files）时退到用户目录。"""
    preferred = os.path.join(ROOT, 'data')
    if _writable(preferred):
        return preferred
    fallback = os.path.join(os.environ.get('LOCALAPPDATA', os.path.expanduser('~')), 'OntoEval', 'data')
    os.makedirs(fallback, exist_ok=True)
    return fallback


DATA_DIR = os.environ.get('ONTO_DATA_DIR') or _default_data_dir()
MEDIA_DIR = os.path.join(DATA_DIR, 'media')
UPLOAD_DIR = os.path.join(MEDIA_DIR, 'upload')     # 上传副本按场次分目录存放
DERIVED_DIR = os.path.join(DATA_DIR, 'derived')
LOG_DIR = os.path.join(DATA_DIR, 'logs')
CLOUD_DIR = os.path.join(DATA_DIR, 'cloud')        # 上云任务队列（预留）
for _d in (DATA_DIR, MEDIA_DIR, UPLOAD_DIR, DERIVED_DIR, LOG_DIR, CLOUD_DIR):
    os.makedirs(_d, exist_ok=True)

# ---- MySQL ----
MYSQL_HOST = os.environ.get('ONTO_MYSQL_HOST', '127.0.0.1')
MYSQL_PORT = int(os.environ.get('ONTO_MYSQL_PORT', '3306'))
MYSQL_USER = os.environ.get('ONTO_MYSQL_USER', 'onto_app')
MYSQL_PASSWORD = os.environ.get('ONTO_MYSQL_PASSWORD', 'Onto@2026')
MYSQL_DB = os.environ.get('ONTO_MYSQL_DB', 'onto_eval')
MYSQL_CHARSET = 'utf8mb4'

# ---- 服务 ----
HOST = os.environ.get('ONTO_HOST', '127.0.0.1')
PORT = int(os.environ.get('ONTO_PORT', '8770'))

# ---- 外部工具 ----
FFMPEG_BIN = os.environ.get('ONTO_FFMPEG_BIN') or ''
FACE_MODEL = os.environ.get('ONTO_FACE_MODEL') or os.path.join(ROOT, 'vendor', 'models', 'face_detection_yunet_2023mar.onnx')

AUDIT_ACTOR = os.environ.get('ONTO_ACTOR', 'local')

# ---- 上云配置：环境变量优先，其次读 conf/cloud.local.json ----
# 环境变量只要「存在」就以它为准，哪怕是空串——空串等于显式关闭，
# 这样在一台已经配好密钥的机器上仍能跑「未配置」用例（冒烟就是这么做的）。
# 文件放 conf/ 下、不进版本库；里面是明文密钥，不要外发。
_LOCAL_CLOUD_FILE = (os.environ.get('ONTO_CLOUD_CONF')
                     or os.path.join(ROOT, 'conf', 'cloud.local.json'))


def _local_cloud():
    try:
        import json
        with io.open(_LOCAL_CLOUD_FILE, encoding='utf-8') as f:
            data = json.load(f) or {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


_LOCAL_CLOUD = _local_cloud()


def _cfg(env_key, field, default=''):
    if env_key in os.environ:
        return os.environ[env_key]
    val = _LOCAL_CLOUD.get(field)
    return default if val is None else str(val)


# ---- 上云（没配就如实说"未配置"，不发任何网络请求）----
CLOUD_BASE = _cfg('ONTO_CLOUD_BASE', 'base')
CLOUD_KEY = _cfg('ONTO_CLOUD_KEY', 'key')
CLOUD_PROVIDER = _cfg('ONTO_CLOUD_PROVIDER', 'provider')

# ---- 上云：Paraformer 音频转写（services/cloud_asr.py 读这些）----
# provider：funasr（自建 funasr-server，multipart 直传，推荐）
#           dashscope（阿里云百炼 paraformer-v2，异步 file_urls）
# 留空则按 CLOUD_BASE 猜：地址里有 dashscope 判 dashscope，否则 funasr。
ASR_PROVIDER = (_cfg('ONTO_ASR_PROVIDER', 'asr_provider') or '').strip().lower()
ASR_MODEL = (_cfg('ONTO_ASR_MODEL', 'asr_model') or '').strip()   # 空则用各后端默认
ASR_CHUNK_S = float(_cfg('ONTO_ASR_CHUNK_S', 'asr_chunk_s') or '300')    # 切片长度（秒）
ASR_TIMEOUT = float(_cfg('ONTO_ASR_TIMEOUT', 'asr_timeout') or '180')    # 单片超时 / 轮询上限
ASR_RETRY = int(_cfg('ONTO_ASR_RETRY', 'asr_retry') or '2')            # 单片失败重试次数
# 是否请求说话人分离。默认关：双轨录音的「领夹=教师 / 全向=学员」是物理先验，
# 比 diarization 的匿名标签可靠（v3.0 §5.1(3)：只承诺师生二分类）。
ASR_SPK = (_cfg('ONTO_ASR_SPK', 'asr_spk') or '0') not in ('0', 'false', 'False', 'no')
# dashscope 专用：音频切片必须先落到服务端可下载的 URL（OSS 或内网静态服务）。
# 不配就明确报「缺文件宿主」，不假装上传成功。
ASR_FILE_BASE = (_cfg('ONTO_ASR_FILE_BASE', 'asr_file_base') or '').strip()
# 上传方式：auto=有 FILE_BASE 就用它、没有就走官方临时上传（getPolicy→OSS）；
# filebase=只认自己的文件宿主；policy=一律走临时上传。
ASR_UPLOAD = (_cfg('ONTO_ASR_UPLOAD', 'asr_upload') or 'auto').strip().lower()
# paraformer-v2 单段硬上限 6600 s（官方文档），跟 ASR_WHOLE_MAX_S 取小
ASR_WHOLE_HARD_S = float(_cfg('ONTO_ASR_WHOLE_HARD_S', 'asr_whole_hard_s') or '6600')
# 整段优先：dashscope 单文件支持 12 小时 / 2 GB，整段送比切片送更准——
# 切片会让每片各自做说话人聚类，簇编号跨片不连续，长静音处的句子还会被切断。
# auto（默认）= 只在 dashscope 且不超限时整段，失败自动退回切片；never = 一律切片；
# always = 也允许自建 funasr 整段（内存与超时要自己确认）。
ASR_WHOLE = (_cfg('ONTO_ASR_WHOLE', 'asr_whole') or 'auto').strip().lower()
ASR_WHOLE_MAX_S = float(_cfg('ONTO_ASR_WHOLE_MAX_S', 'asr_whole_max_s') or '43200')   # 12 h
ASR_WHOLE_MAX_MB = float(_cfg('ONTO_ASR_WHOLE_MAX_MB', 'asr_whole_max_mb') or '2048')  # 2 GB

# ---- 上云：检查点召回（services/cloud_embedding.py 读这些）----
# 只送文本、只送已核对的转写；BGE-M3 可以自建 OpenAI 兼容端点（CPU 可跑），不必上云。
# provider 留空按 base 猜：地址里有 dashscope/aliyuncs 判 dashscope，否则按 OpenAI 兼容端点。
EMBED_PROVIDER = (_cfg('ONTO_EMBED_PROVIDER', 'embed_provider') or '').strip().lower()
EMBED_BASE = (_cfg('ONTO_EMBED_BASE', 'embed_base') or '').strip()      # 留空沿用 CLOUD_BASE
EMBED_KEY = (_cfg('ONTO_EMBED_KEY', 'embed_key') or '').strip()        # 留空沿用 CLOUD_KEY
EMBED_MODEL = (_cfg('ONTO_EMBED_MODEL', 'embed_model') or '').strip()  # 空则 dashscope=v3 / 其它=BAAI/bge-m3
EMBED_DIM = int(_cfg('ONTO_EMBED_DIM', 'embed_dim') or '1024')
EMBED_BATCH = int(_cfg('ONTO_EMBED_BATCH', 'embed_batch') or '0')      # 0=按后端默认（dashscope 10 / 其它 16）
EMBED_TOPK = int(_cfg('ONTO_EMBED_TOPK', 'embed_topk') or '5')
# 教师话语块上限：超过就均匀抽样（不是砍尾巴，否则只覆盖课堂前半段）
EMBED_MAX_TEXTS = int(_cfg('ONTO_EMBED_MAX_TEXTS', 'embed_max_texts') or '1200')

# ---- 上云：课件文字识别（services/cloud_ocr.py 读这些）----
# 只有「抽不到文本层的页」才上云：文本层本地抽，OCR 按页补。
OCR_PROVIDER = (_cfg('ONTO_OCR_PROVIDER', 'ocr_provider') or 'dashscope').strip().lower()
OCR_BASE = (_cfg('ONTO_OCR_BASE', 'ocr_base') or '').strip()      # 留空沿用 CLOUD_BASE
OCR_KEY = (_cfg('ONTO_OCR_KEY', 'ocr_key') or '').strip()        # 留空沿用 CLOUD_KEY
OCR_MODEL = (_cfg('ONTO_OCR_MODEL', 'ocr_model') or 'qwen-vl-ocr').strip()
# 兜底模型：qwen-vl-ocr 对「截图型」页面只给坐标框、不给字（实测稳定复现），
# 这种页改用通用视觉模型直出纯文本。留空或 off 则不兜底，失败页留到下一次。
OCR_FALLBACK_MODEL = (_cfg('ONTO_OCR_FALLBACK_MODEL', 'ocr_fallback_model') or 'qwen3-vl-plus').strip()
OCR_MAX_PAGES = int(_cfg('ONTO_OCR_MAX_PAGES', 'ocr_max_pages') or '60')   # 单任务页数上限
OCR_SCALE = float(_cfg('ONTO_OCR_SCALE', 'ocr_scale') or '2.0')          # 渲染倍率（A4 → 1684×948）
OCR_TIMEOUT = float(_cfg('ONTO_OCR_TIMEOUT', 'ocr_timeout') or '120')    # 单页超时

# ---- 本地模型：能算在本地的一律给本地路线（services/local_*.py）----
# 通道选择存在 conf/channels.local.json（services/channels.py）；这里只给本地实现自己的参数。
# 转写没有本地实现（本机不提供 ASR 推理），因此不再有 LOCAL_ASR_* 与说话人分离阈值。
# 本地 OCR（RapidOCR / PP-OCR 的 onnx 版，随 vendor 走）
LOCAL_OCR_MAX_PAGES = int(_cfg('ONTO_LOCAL_OCR_MAX_PAGES', 'local_ocr_max_pages') or '60')

# ---- 上传 ----
MAX_UPLOAD_MB = int(os.environ.get('ONTO_MAX_UPLOAD_MB', '2048'))
UPLOAD_EXTS = {
    'video': ('.mp4', '.mov', '.mkv', '.avi', '.flv', '.m4v', '.ts'),
    'audio': ('.m4a', '.wav', '.mp3', '.aac', '.flac', '.ogg', '.wma', '.amr'),
    'slides': ('.pptx', '.ppt', '.pdf', '.key'),
    'document': ('.doc', '.docx', '.txt', '.md', '.xlsx', '.csv'),
}


def find_tool(name, env_var='', vendor_rel=''):
    """FFMPEG_BIN → vendor 内置 → PATH。返回 (path, source)。"""
    env = os.environ.get(env_var) if env_var else ''
    if env and os.path.isfile(env):
        return env, 'env'
    if vendor_rel:
        cand = os.path.join(ROOT, vendor_rel)
        if os.path.isfile(cand):
            return cand, 'vendor'
    import shutil
    found = shutil.which(name)
    return (found, 'path') if found else (None, 'missing')


def find_ffmpeg():
    return find_tool('ffmpeg', 'ONTO_FFMPEG_BIN', os.path.join('vendor', 'ffmpeg', 'bin', 'ffmpeg.exe'))


def find_ffprobe():
    return find_tool('ffprobe', 'ONTO_FFPROBE_BIN', os.path.join('vendor', 'ffmpeg', 'bin', 'ffprobe.exe'))
