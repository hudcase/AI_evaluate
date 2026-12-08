#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""services.cloud_embedding — 检查点召回（句向量）

用途只有一个，而且必须守住：**给「覆盖维度 V」的判读递候选**。

V 按规范是逐检查点判 c_jk（0 / 0.5 / 1），人是判定者。这里做的是把教师话语里
最像某个检查点的几句先捞出来、按时码排好，人再对着句子判——而不是让余弦相似度
自己决定覆盖与否。所以：

  * 结果只写进任务 JSON（`result.body`），**不写 InputValue、不动 c_jk、不出分**；
  * 每句都带时码，方便回听核对；
  * 分数只用于排序，界面上明确写「候选，不构成覆盖判定」。

两种后端：
  * dashscope `text-embedding-v3`（1024 维，单次最多 10 条，需 API Key）；
  * 自建 OpenAI 兼容端点（BGE-M3 / bge-small-zh-v1.5，`POST {base}/v1/embeddings`）。
两边都不需要切分音频：送出去的是文本，且只送**已核对**转写。
"""
import json
import math
import time
import urllib.error
import urllib.parse
import urllib.request

import config
from errors import AppError

# 单条文本的截断长度：paraformer 的句子偶尔会把两三句并成一条，2000 字足够覆盖，
# 又不至于碰到嵌入模型 8192 token 的上限。
MAX_CHARS = 2000


def provider():
    p = (config.EMBED_PROVIDER or '').strip().lower()
    if p:
        return p
    low = ((config.EMBED_BASE or config.CLOUD_BASE) or '').lower()
    return 'dashscope' if ('dashscope' in low or 'aliyuncs' in low) else 'openai'


def model():
    if config.EMBED_MODEL:
        return config.EMBED_MODEL
    return 'text-embedding-v3' if provider() == 'dashscope' else 'BAAI/bge-m3'


def _key():
    return (config.EMBED_KEY or config.CLOUD_KEY or '').strip()


def _base():
    base = (config.EMBED_BASE or config.CLOUD_BASE or '').strip().rstrip('/')
    if not base:
        raise AppError('CLOUD_NOT_CONFIGURED', '未配置 ONTO_EMBED_BASE / ONTO_CLOUD_BASE：未发出任何请求', 409)
    return base


def _post(url, body, headers, timeout=60):
    req = urllib.request.Request(url, data=json.dumps(body, ensure_ascii=False).encode('utf-8'),
                                 headers=headers, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode('utf-8', 'replace')
        raise RuntimeError('嵌入接口返回 HTTP %s：%s' % (exc.code, raw[:300]))
    except Exception as exc:
        raise RuntimeError('嵌入接口调用失败：%s' % exc)


def _norm(vec):
    s = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [x / s for x in vec]


def embed(texts, on_event=None):
    """分批求向量。返回 (vectors, usage)。"""
    if not texts:
        return [], {}
    prov, mdl, key = provider(), model(), _key()
    dim = int(config.EMBED_DIM or 1024)
    batch = max(1, int(config.EMBED_BATCH or (10 if prov == 'dashscope' else 16)))
    out, usage, done = [], {'total_tokens': 0, 'requests': 0}, 0
    for i in range(0, len(texts), batch):
        part = [t[:MAX_CHARS] for t in texts[i:i + batch]]
        if prov == 'dashscope':
            if not key:
                raise AppError('CLOUD_NOT_CONFIGURED', 'dashscope 嵌入需要 ONTO_CLOUD_KEY：未发出任何请求', 409)
            d = _post(_base() + '/api/v1/services/embeddings/text-embedding/text-embedding',
                      {'model': mdl, 'input': {'texts': part},
                       'parameters': {'dimension': dim, 'text_type': 'document'}},
                      {'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'})
            embs = (d.get('output') or {}).get('embeddings') or []
            if len(embs) != len(part):
                raise RuntimeError('dashscope 返回 %d 条向量，期望 %d 条' % (len(embs), len(part)))
            out.extend(_norm(e['embedding']) for e in embs)
            usage['total_tokens'] += int((d.get('usage') or {}).get('total_tokens') or 0)
        else:
            d = _post(_base() + '/v1/embeddings', {'model': mdl, 'input': part},
                      dict({'Content-Type': 'application/json'},
                           **({'Authorization': 'Bearer ' + key} if key else {})))
            data = d.get('data') or []
            data.sort(key=lambda x: x.get('index', 0))
            if len(data) != len(part):
                raise RuntimeError('嵌入端点返回 %d 条向量，期望 %d 条' % (len(data), len(part)))
            out.extend(_norm(x['embedding']) for x in data)
            usage['total_tokens'] += int((d.get('usage') or {}).get('total_tokens') or 0)
        usage['requests'] += 1
        done += len(part)
        if on_event:
            on_event({'msg': '已向量化 %d/%d 条（%s / %s）' % (done, len(texts), prov, mdl)})
    return out, usage


def _blocks(utts, max_chars=220):
    """把连续的教师话轮并成 200 字上下的块。

    逐句送会把「嗯」「对」这类 3 字句也变成一个请求，既贵又噪声大；
    按内容量成块，块内仍是原句拼接、块首尾都有时码，回听时按块定位即可。
    """
    out, cur = [], None
    for u in utts:
        text = (u.get('text') or '').strip()
        if not text:
            continue
        if cur is None:
            cur = {'t0': float(u['start_s']), 't1': float(u['end_s']), 'text': text}
        else:
            joined = cur['text'] + ' ' + text
            if len(joined) <= max_chars:
                cur['text'] = joined
                cur['t1'] = float(u['end_s'])
            else:
                out.append(cur)
                cur = {'t0': float(u['start_s']), 't1': float(u['end_s']), 'text': text}
    if cur:
        out.append(cur)
    return out


def _targets(sid):
    """召回的目标端：每个检查点的判据（带上目标文本做语境）。"""
    from indicators import calculators
    items = []
    for o in calculators.objectives(sid):
        for k in calculators.checkpoints(o['id']):
            items.append({'objective': o.get('code'), 'approved': bool(o.get('approved')),
                          'checkpoint': k.get('code'),
                          'criterion': k.get('criterion') or '',
                          'text': '目标：%s\n检查点判据：%s' % (o.get('text') or '', k.get('criterion') or '')})
    return items


def targets_payload(sid):
    """载荷里要带的「目标端」：与 `_targets` 同源，但只留文本与编号。"""
    return [{'objective': t['objective'], 'approved': t['approved'],
             'checkpoint': t['checkpoint'], 'criterion': t['criterion']} for t in _targets(sid)]


def _read_utterances(payload):
    """从载荷声明的 `transcript.json` 读教师话轮——**发什么就是这里读到的什么**。

    不直接查库：载荷里的文件才是对外的披露，也是复核时能回看的凭据；
    两边各查一次，早晚会出现「发出去的句子」和「载荷里的句子」不一致。
    """
    out = []
    for i in payload.get('inputs') or []:
        for a in i.get('artifacts') or []:
            if a.get('label') != 'transcript.json' or not a.get('path'):
                continue
            with open(a['path'], encoding='utf-8') as f:
                d = json.load(f)
            for u in d.get('utterances') or []:
                if u.get('speaker') != 'teacher':
                    continue
                out.append({'start_s': float(u.get('t0') or 0), 'end_s': float(u.get('t1') or 0),
                            'text': u.get('text') or ''})
    out.sort(key=lambda x: (x['start_s'], x['end_s']))
    return out


def plan(sid):
    """不花钱地算一遍「要送多少条」：界面先用它告诉人这次召回多大。

    `channel` 与 `provider/model` 必须跟当前通道一致：切到本机后这里还报
    「text-embedding-v3、按量计费」，界面上的确认框就在说一件不会发生的事。
    """
    from indicators import calculators
    utts = [u for u in calculators.transcript_utterances(sid)
            if u.get('speaker_role') == 'teacher']
    blocks = _blocks(utts)
    tg = _targets(sid)
    cap = int(config.EMBED_MAX_TEXTS or 1200)
    channel, prov, mod = 'cloud', provider(), model()
    try:
        from services import channels, local_embedding
        if channels.get('embedding') == 'local':
            channel, prov, mod = 'local', '本机', local_embedding.model()
    except Exception:
        pass
    return {'utterances': len(utts), 'blocks': len(blocks), 'checkpoints': len(tg),
            'truncated': len(blocks) > cap, 'texts': min(len(blocks), cap) + len(tg),
            'channel': channel, 'model': mod, 'provider': prov}


def retrieve(payload, topk=None, on_event=None):
    """跑一次召回。返回结果体（不含任何评分写入）。"""
    t_start = time.time()
    utts = _read_utterances(payload)
    if not utts:
        raise AppError('CLOUD_NO_TRANSCRIPT',
                       '载荷里没有教师话语（transcript.json 缺失或没有 [师] 标记）：'
                       '召回是从教师话语里找证据，输入不对时给不出候选', 422)
    tg = (payload.get('extra') or {}).get('targets') or []
    if not tg:
        raise AppError('CLOUD_NO_CHECKPOINTS',
                       '该场次还没有检查点：召回的目标端就是检查点判据，先建目标与检查点', 422)
    blocks = _blocks(utts)
    cap = int(config.EMBED_MAX_TEXTS or 1200)
    truncated = len(blocks) > cap
    if truncated:
        # 均匀抽样而不是砍尾巴：只向量化前 1200 块等于只覆盖课堂前半段。
        step = len(blocks) / float(cap)
        blocks = [blocks[int(i * step)] for i in range(cap)]
    if on_event:
        on_event({'msg': '开始召回：%d 个检查点 × %d 个教师话语块（%s / %s，%s）'
                         % (len(tg), len(blocks), provider(), model(),
                            '截断到 %d 块' % cap if truncated else '全量')})
    cp_texts = ['目标：%s\n检查点判据：%s' % (t.get('objective') or '', t.get('criterion') or '')
                for t in tg]
    cp_vecs, u1 = embed(cp_texts, on_event)
    bk_vecs, u2 = embed([b['text'] for b in blocks], on_event)
    k = max(1, int(topk or config.EMBED_TOPK or 5))

    cands = []
    for i, t in enumerate(tg):
        sims = []
        for j, b in enumerate(blocks):
            dot = sum(x * y for x, y in zip(cp_vecs[i], bk_vecs[j]))
            sims.append((dot, j))
        sims.sort(reverse=True)
        top = []
        for score, j in sims[:k]:
            b = blocks[j]
            top.append({'t0': round(b['t0'], 1), 't1': round(b['t1'], 1),
                        'score': round(score, 4), 'text': b['text'][:160]})
        cands.append({'objective': t['objective'], 'objective_approved': t.get('approved'),
                      'checkpoint': t['checkpoint'], 'criterion': t['criterion'],
                      'top': top, 'mean_top': round(sum(x['score'] for x in top) / len(top), 4)
                      if top else None})
    return {'model': model(), 'provider': provider(), 'dimension': int(config.EMBED_DIM or 1024),
            'checkpoints': len(tg), 'blocks': len(blocks), 'utterances': len(utts),
            'truncated': truncated, 'topk': k,
            'usage': {'total_tokens': u1.get('total_tokens', 0) + u2.get('total_tokens', 0),
                      'requests': u1.get('requests', 0) + u2.get('requests', 0)},
            'elapsed_s': round(time.time() - t_start, 1),
            'candidates': cands,
            'note': '余弦仅用于给候选排序；c_jk 仍由人对着时码判读，本结果不写分、不动等级'}
