#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""services.local_embedding — 本机检查点召回（词面相似度，不用模型）

先把话说清楚：**这不是语义召回**。本地没有嵌入模型时，用「汉字二元组 + TF-IDF 余弦」
找出与检查点判据共享词面的话语块。它能干的事很窄：

  * 判据里出现过的词，讲课里提到时能捞出来（"算力""三层""华为"）；
  * 判据换个说法就捞不到（"覆盖度" vs "讲到了多少"），同义改写无能为力。

所以它只给**候选句 + 时码**，由人对着句子判 `c_jk`，和云端 embedding 的边界完全一致。
`capabilities.py` 里这一路叫「关键词规则」，标注精度低——这句话必须一直带着，
不能让它长成"我们也有向量检索了"。

实现上完全确定：同样的输入必得同样的排序，可复算、可审计，不需要下载任何模型。
"""
import math
import os
import time

import config
from errors import AppError


def available():
    return True          # 纯 Python，没有依赖可缺


def model():
    return 'char-bigram TF-IDF（词面召回）'


def provider():
    return 'local'


def info():
    return {'model': 'char-bigram TF-IDF（词面召回，非语义）', 'missing': [],
            'loaded': 'always', 'device': 'cpu'}


def _terms(text, n=2):
    """汉字 n 元组。单字太泛（"的""了"），整句太严（换个说法就没了），二元组是折中。"""
    keep = ''.join(ch for ch in (text or '') if '一' <= ch <= '鿿' or ch.isalnum())
    if len(keep) < n:
        return [keep] if keep else []
    return [keep[i:i + n] for i in range(len(keep) - n + 1)]


def _tf(terms):
    out = {}
    for t in terms:
        out[t] = out.get(t, 0) + 1
    return out


def _idf(docs):
    df = {}
    for d in docs:
        for t in set(d):
            df[t] = df.get(t, 0) + 1
    n = float(len(docs)) or 1.0
    return {t: math.log((1.0 + n) / (1.0 + c)) + 1.0 for t, c in df.items()}


def _vec(tf, idf):
    v = {t: (1.0 + math.log(c)) * idf.get(t, 1.0) for t, c in tf.items()}
    norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
    return {t: x / norm for t, x in v.items()}


def _cos(a, b):
    if len(a) > len(b):
        a, b = b, a
    return sum(x * b.get(t, 0.0) for t, x in a.items())


def retrieve(payload, topk=None, on_event=None):
    """与 `cloud_embedding.retrieve` 同形：每检查点给前 k 个话语块。"""
    from services import cloud_embedding as ref

    t_start = time.time()
    utts = ref._read_utterances(payload)
    if not utts:
        raise AppError('CLOUD_NO_TRANSCRIPT',
                       '载荷里没有教师话语（transcript.json 缺失或没有 [师] 标记）：'
                       '召回是从教师话语里找证据，输入不对时给不出候选', 422)
    tg = (payload.get('extra') or {}).get('targets') or []
    if not tg:
        raise AppError('CLOUD_NO_CHECKPOINTS',
                       '该场次还没有检查点：召回的目标端就是检查点判据，先建目标与检查点', 422)
    blocks = ref._blocks(utts)
    cap = int(getattr(config, 'EMBED_MAX_TEXTS', 1200) or 1200)
    truncated = len(blocks) > cap
    if truncated:
        step = len(blocks) / float(cap)
        blocks = [blocks[int(i * step)] for i in range(cap)]
    if on_event:
        on_event({'msg': '开始词面召回：%d 个检查点 × %d 个教师话语块（本地，无模型）'
                         % (len(tg), len(blocks))})

    cp_texts = ['目标：%s 检查点判据：%s' % (t.get('objective') or '', t.get('criterion') or '')
                for t in tg]
    docs = [_terms(b['text']) for b in blocks]
    idf = _idf(docs + [_terms(t) for t in cp_texts])
    bk_vecs = [_vec(_tf(d), idf) for d in docs]
    cp_vecs = [_vec(_tf(_terms(t)), idf) for t in cp_texts]
    k = max(1, int(topk or getattr(config, 'EMBED_TOPK', 5) or 5))

    cands = []
    for i, t in enumerate(tg):
        sims = sorted(((_cos(cp_vecs[i], bk_vecs[j]), j) for j in range(len(blocks))),
                      reverse=True)[:k]
        top = []
        for score, j in sims:
            b = blocks[j]
            top.append({'t0': round(b['t0'], 1), 't1': round(b['t1'], 1),
                        'score': round(score, 4), 'text': b['text'][:160]})
        cands.append({'objective': t.get('objective'), 'objective_approved': t.get('approved'),
                      'checkpoint': t.get('checkpoint'), 'criterion': t.get('criterion'),
                      'top': top,
                      'mean_top': round(sum(x['score'] for x in top) / len(top), 4) if top else None})
    return {'provider': 'local', 'model': 'char-bigram TF-IDF（词面召回）',
            'dimension': None, 'checkpoints': len(tg), 'blocks': len(blocks),
            'utterances': len(utts), 'truncated': truncated, 'topk': k,
            'usage': {'tokens': 0, 'requests': 0},
            'elapsed_s': round(time.time() - t_start, 1),
            'candidates': cands,
            'note': '词面相似度：只给候选、只排序，同义改写会漏；c_jk 仍由人对着时码判读，'
                    '本结果不写库、不出分'}
