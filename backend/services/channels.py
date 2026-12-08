#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""services.channels — 每个能力走本地还是云端

一回事：检查点召回、课件文字这两件，本机和云端**都有实现**。选哪条不影响
口径（结果都是"候选"，都要人核），只影响数据出不出本机、花不花钱、快不快。

**转写只有云端一条路**：本机不再提供 ASR 推理（原 `services/local_asr.py` 已删）。
课堂录音的说话人分离与错字率在 CPU 小模型上不达标，与其给一条"能用但不可信"的
本地路，不如只说清"要接云端 ASR"。所以 `asr` 不在下面 MODULES 里，也永远报 cloud。

* 选择存在 `conf/channels.local.json`，一个模块一行，值只有 `local` / `cloud`。
  放文件而不是环境变量，是因为它要能被界面按钮改；放 `conf/` 是因为它跟
  `cloud.local.json` 一样属于"这台机器的配置"，不进版本库。
* **默认一律 `cloud`**：既有行为不变，切换是显式动作。切换本身写审计。
* 选 `local` 但本机缺依赖时不偷偷退回云端——发送直接报 `LOCAL_UNAVAILABLE`
  并说明缺什么，让人自己决定切回去。静默降级会让人以为"本地跑过了"。
"""
import io
import json
import os
import time

import config

# 冒烟与链路演练要把通道固定在「云端」（否则本机配了 local 就跑不出未配置用例），
# 所以文件名也能被环境变量顶掉——指到不存在的路径 = 全部走默认值 cloud。
FILE = (os.environ.get('ONTO_CHANNELS_CONF')
        or os.path.join(config.ROOT, 'conf', 'channels.local.json'))

MODULES = ('embedding', 'ocr')
NAMES = {'embedding': '句向量与检查点召回', 'ocr': '课件与板书文字识别'}
DEFAULT = 'cloud'


def _load():
    try:
        with io.open(FILE, encoding='utf-8') as f:
            data = json.load(f) or {}
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _save(data):
    os.makedirs(os.path.dirname(FILE), exist_ok=True)
    with io.open(FILE, 'w', encoding='utf-8') as f:
        json.dump({k: v for k, v in data.items() if k in MODULES}, f,
                  ensure_ascii=False, indent=1)


def get(module):
    # 不在 MODULES 里的模块（含 asr）一律 cloud：老配置文件里可能还留着 "asr": "local"，
    # 那是一个已经不存在的能力，不能让它把转写标成"本机跑"。
    if module not in MODULES:
        return 'cloud'
    val = str(_load().get(module) or DEFAULT).strip().lower()
    return val if val in ('local', 'cloud') else DEFAULT


def set_channel(module, channel, actor='local'):
    """切换通道。只接 local/cloud 两个值——没有"自动"，自动会在你以为用本地时用云端。"""
    import repo
    if module not in MODULES:
        raise ValueError('module 只能是 %s' % ' / '.join(MODULES))
    channel = str(channel or '').strip().lower()
    if channel not in ('local', 'cloud'):
        raise ValueError('channel 只能是 local 或 cloud')
    data = _load()
    before = get(module)
    data[module] = channel
    _save(data)
    if before != channel:
        repo.audit(actor, 'channel_switch', 'Session', None,
                   {'module': module, 'from': before, 'to': channel,
                    'note': '能力通道切换；两条路结果口径相同（都是候选），差别是数据出不出本机'})
    return channel


# ---------------- 两条路各自的状态 ----------------
def _local(module):
    """本地实现可不可用、用的什么模型。不可用要说清缺什么。"""
    try:
        if module == 'ocr':
            from services import local_ocr as m
            info = m.info()
            return {'available': m.available(), 'impl': 'services/local_ocr.py',
                    'model': info.get('model'), 'missing': info.get('missing') or [],
                    'loaded': info.get('loaded'),
                    'note': '2–3 s/页（CPU）；只识别缺文本层的页',
                    'privacy': '页面图与原件都不出本机'}
        if module == 'embedding':
            from services import local_embedding as m
            info = m.info()
            return {'available': m.available(), 'impl': 'services/local_embedding.py',
                    'model': info.get('model'), 'missing': [], 'loaded': 'always',
                    'note': '纯 Python、确定性；**词面相似度，不是语义**，同义改写会漏',
                    'privacy': '转写文本不出本机'}
    except Exception as exc:
        return {'available': False, 'impl': None, 'model': None,
                'missing': ['导入失败：%s' % exc], 'note': None, 'privacy': None}
    return {'available': False, 'impl': None, 'model': None, 'missing': [], 'note': None}


def local_state(module):
    """能力矩阵用它决定「本机」按钮能不能点、点不了时缺什么。

    这个函数存在的唯一理由：`route_local` 如果只有 impl/name/note 而没有
    `available`，前端 `r.route_local.available` 就是 undefined，按钮会**永远**置灰，
    点不动也不说为什么——界面看着有功能，实际用不了。
    """
    if module not in MODULES:
        # 转写不提供本地路：不是"缺件"，是"没有这条路"，两者不能混成一个灰按钮
        return {'available': False, 'missing': [],
                'why_not': '本机不提供 ASR 推理，转写只走云端'}
    return _local(module)


def _cloud(module):
    from services import cloud
    prov = model_name = None
    try:
        if module == 'ocr':
            from services import cloud_ocr
            prov, model_name = cloud_ocr.provider(), cloud_ocr.model()
        elif module == 'embedding':
            from services import cloud_embedding
            prov, model_name = cloud_embedding.provider(), cloud_embedding.model()
    except Exception:
        pass
    return {'available': bool(cloud.configured()), 'provider': prov, 'model': model_name,
            'configured': bool(cloud.configured()),
            'note': '未配置 ONTO_CLOUD_BASE/KEY 时点发送会被拒（409），不会假装发过'}


def local_ready(module):
    """当前通道是不是本地、且本地真的能跑。发送与任务状态都用这一个判据。"""
    if get(module) != 'local':
        return False
    return bool(_local(module).get('available'))


def status():
    out = []
    for module in MODULES:
        out.append({'module': module, 'name': NAMES[module], 'channel': get(module),
                    'local': _local(module), 'cloud': _cloud(module)})
    return {'items': out, 'file': FILE,
            'note': '两条路的结果口径相同（都是候选、都要人核），差别只有「数据出不出本机」'
                    '与「花不花钱」；切到本地而依赖缺失时发送会报错，不会静默退回云端'}
