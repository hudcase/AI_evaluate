#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""services.cloud_ocr — 板书与课件文字识别

口径先说清楚，不然很容易做成「什么都送云」：

  * 课件有文本层（PDF 的字体、PPTX 的 `a:t`）→ **本地抽**，一个请求都不发。
    这不是偷懒：云端 OCR 会在正确文本上再加一层错字，而 A5 的念读判定
    要用「课件原话」与 ASR 比对，多一层错字只会把相似度压低。
  * 抽不到字的页（扫描件、整页导出成图）→ 渲染成 jpg 再送 `qwen-vl-ocr`。
  * 板书帧（`frames_masked/`）目前**不送**：板书在画面里只占一块，整帧送 OCR
    会把学生、桌椅、投影边框一起识别进来，得先有人框出板书区域才有意义。

结果写回 `slides_text.json`（每页带 `source: text|ocr`），并给 A5 留一份
「课件词与讲解词的重合度」——那只是判读参考，D（Tread/Tteach）仍要人标时段。
"""
import base64
import json
import os
import statistics
import time
import urllib.error
import urllib.request

import config
from errors import AppError

PROMPT = ('请提取图中所有文字，按阅读顺序原样输出；不要翻译、不要总结、不要补字、'
          '不要加任何解释。表格按行输出。')
# 单页字符上限：一页课件正文罕见超过 3000 字，超出的多半是把页脚/页码一起识别了
MAX_CHARS = 4000


def provider():
    return (config.OCR_PROVIDER or 'dashscope').strip().lower()


def model():
    return (config.OCR_MODEL or 'qwen-vl-ocr').strip()


def _key():
    key = (config.OCR_KEY or config.CLOUD_KEY or '').strip()
    if not key:
        raise AppError('CLOUD_NOT_CONFIGURED',
                       'dashscope OCR 需要 ONTO_CLOUD_KEY：未发出任何请求', 409)
    return key


def _base():
    return ((config.OCR_BASE or config.CLOUD_BASE) or 'https://dashscope.aliyuncs.com').rstrip('/')


def _derived(asset_code, name=''):
    return os.path.join(config.DERIVED_DIR, asset_code, name)


# ---------------- 课件文字状态 ----------------
def load_text(asset):
    """读 `slides_text.json`；没有就本地抽一次（抽不到字也不报错，只是没有文本层）。

    返回的 dict 与 `perception.slides.extract()` 同形，另带 `ocr_pages`（已 OCR 的页）。
    """
    code = asset.get('asset_code') or asset.get('id')
    path = _derived(code, 'slides_text.json')
    if os.path.isfile(path):
        try:
            with open(path, encoding='utf-8') as f:
                d = json.load(f)
            d.setdefault('pages', [])
            return d
        except Exception:
            pass
    from perception import slides
    ext = slides.extract(asset.get('path') or '')
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(ext, f, ensure_ascii=False, indent=1)
    return ext


def _pending_pages(doc):
    """还缺文字的页：本地抽不到、也没被 OCR 补过。"""
    out = []
    for p in doc.get('pages') or []:
        if p.get('source') == 'text':
            continue
        if p.get('source') == 'ocr' and (p.get('text') or '').strip():
            continue
        out.append(int(p.get('page')))
    return sorted(out)


def plan(sid):
    """不花钱地算一遍：哪些课件、多少页要 OCR、多少页已经有字。"""
    import repo
    doc_assets = [a for a in repo.related('Session', sid, 'hasAsset')
                  if a.get('kind') == 'slides']
    out = []
    for a in doc_assets:
        doc = load_text(a)
        out.append({'asset_id': a['id'], 'asset_code': a.get('asset_code'),
                    'format': doc.get('format'), 'pages_total': doc.get('pages_total'),
                    'text_pages': doc.get('text_pages'), 'text_chars': doc.get('text_chars'),
                    'image_pages': doc.get('image_pages') or [],
                    'ocr_pages': doc.get('ocr_pages') or [],
                    'pending_pages': _pending_pages(doc), 'note': doc.get('note')})
    pending = sum(len(x['pending_pages']) for x in out)
    budget = int(config.OCR_MAX_PAGES or 60)
    # 通道跟着 `services/channels.py` 走：切到本机后这里再报 qwen-vl-ocr 与「按页计费」，
    # 界面上的确认框就在讲一件不会发生的事（真正的分派也在 cloud.py 里按通道分）
    channel, prov, mod = 'cloud', provider(), model()
    try:
        from services import channels, local_ocr
        if channels.get('ocr') == 'local':
            channel, prov, mod = 'local', '本机', local_ocr.model()
    except Exception:
        pass
    return {'assets': out, 'pending_pages': pending, 'budget': budget,
            'will_send': min(pending, budget), 'channel': channel,
            'provider': prov, 'model': mod}


def prepare_pages(sid):
    """把「缺字的页」渲染成 jpg，落 `derived/<code>/ocr_pages/pg-013.jpg`。

    在**构造载荷时**渲染，而不是发送时：载荷声明的文件要和真正发出去的一致，
    否则「预览载荷只看到 slides.json，实际却传了 2 张页面图」就是两套说法。
    """
    import repo
    from perception import slides
    made, budget = [], int(config.OCR_MAX_PAGES or 60)
    for a in repo.related('Session', sid, 'hasAsset'):
        if a.get('kind') != 'slides':
            continue
        doc = load_text(a)
        code = a.get('asset_code') or a['id']
        for page in _pending_pages(doc):
            if len(made) >= budget:
                return made, doc.get('note')
            out = _derived(code, os.path.join('ocr_pages', 'pg-%03d.jpg' % page))
            if os.path.isfile(out):
                # 已渲染过就不再重渲：同一页渲染两次会得到同样的图，白花时间
                made.append({'asset_code': code, 'page': page, 'path': out,
                             'bytes': os.path.getsize(out), 'cached': True})
                continue
            try:
                path, w, h = slides.render(a.get('path') or '', page, out,
                                           scale=float(config.OCR_SCALE or 2.0))
                made.append({'asset_code': code, 'page': page, 'path': path,
                             'bytes': os.path.getsize(path), 'width': w, 'height': h})
            except Exception as exc:
                made.append({'asset_code': code, 'page': page, 'error': str(exc)[:200]})
    return made, None


# ---------------- 识别 ----------------
def parse_boxes(raw):
    """qwen-vl-ocr 返回的是 `x1,y1,x2,y2,angle,text` 一行一句，不是纯文本。

    按「先分行、行内从左到右」重排：直接按返回顺序拼会得到一堆上下跳的碎片。
    """
    items = []
    for line in (raw or '').splitlines():
        parts = line.strip().split(',', 5)
        if len(parts) != 6:
            continue
        try:
            x1, y1, x2, y2, angle = [float(x) for x in parts[:5]]
        except ValueError:
            continue
        text = parts[5].strip()
        if text:
            items.append({'x1': x1, 'y1': y1, 'x2': x2, 'y2': y2,
                          'angle': angle, 'text': text})
    return items


def boxes_to_text(items):
    """按行聚类再排。

    容差取「字高」中位数的 0.4：竖排文字（示意图里的标签）的 x/y 是反的，
    用 `|y2-y1|` 当字高会得到几百像素、把整页并成一行；取 min(高, 宽) 才两种情况都对。
    版面本身是示意图（没有成行的正文）时，行聚类没有意义——退回模型给的顺序，
    一行一句，至少读得下去。
    """
    if not items:
        return '', []
    glyphs = [min(abs(i['y2'] - i['y1']), abs(i['x2'] - i['x1'])) for i in items]
    glyphs = [g for g in glyphs if g > 1]
    tol = (statistics.median(glyphs) * 0.4) if glyphs else 8.0
    rows = []
    for it in sorted(items, key=lambda x: (x['y1'], x['x1'])):
        cy = (it['y1'] + it['y2']) / 2.0
        for r in rows:
            if abs(r['cy'] - cy) <= tol:
                r['items'].append(it)
                r['cy'] = (r['cy'] * (len(r['items']) - 1) + cy) / len(r['items'])
                break
        else:
            rows.append({'cy': cy, 'items': [it]})
    if len(rows) == 1 and len(items) > 6:
        # 整页没有一个能对齐的行：多半是示意图/思维导图，按模型顺序逐条输出
        return ('\n'.join(i['text'] for i in items),
                [{'y': round(i['y1'], 1), 'text': i['text'], 'x1': i['x1'], 'x2': i['x2']}
                 for i in items])
    rows.sort(key=lambda r: r['cy'])
    lines, out = [], []
    for r in rows:
        parts = sorted(r['items'], key=lambda x: x['x1'])
        text = ''.join(p['text'] for p in parts)
        lines.append({'y': round(r['cy'], 1), 'text': text,
                      'x1': min(p['x1'] for p in parts),
                      'x2': max(p['x2'] for p in parts)})
        out.append(text)
    return '\n'.join(out), lines


def _read(path):
    with open(path, 'rb') as f:
        return f.read()


def _has_words(text):
    """判一段输出到底有没有「字」。纯坐标串（226,60,75,377,90）不算字。

    qwen-vl-ocr 在截图型页面上只给框不给字，输出是一串数字与逗号——
    如果只判「非空」，这种页会被静默存成 381 字的「识别结果」，比失败更糟。
    """
    return any(ch.isalpha() or '一' <= ch <= '鿿' for ch in (text or ''))


def _call(model_name, b64, timeout=None):
    """一次 chat/completions 调用。返回 (content, usage)。"""
    key = _key()
    body = {'model': model_name,
            'messages': [{'role': 'user', 'content': [
                {'type': 'image_url', 'image_url': {'url': 'data:image/jpeg;base64,' + b64}},
                {'type': 'text', 'text': PROMPT}]}]}
    req = urllib.request.Request(
        _base() + '/compatible-mode/v1/chat/completions',
        data=json.dumps(body, ensure_ascii=False).encode('utf-8'),
        headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'},
        method='POST')
    try:
        with urllib.request.urlopen(req, timeout=float(timeout or config.OCR_TIMEOUT or 120)) as r:
            d = json.load(r)
    except urllib.error.HTTPError as exc:
        raise RuntimeError('OCR 接口返回 HTTP %s：%s'
                           % (exc.code, exc.read().decode('utf-8', 'replace')[:300]))
    except Exception as exc:
        raise RuntimeError('OCR 接口调用失败：%s' % exc)
    raw = ((d.get('choices') or [{}])[0].get('message') or {}).get('content') or ''
    return raw, (d.get('usage') or {})


def ocr_image(path, timeout=None):
    """一页 → 文字。返回 (text, lines, usage, 实际用的模型)。

    `qwen-vl-ocr` 是 OCR 专用模型，返回「坐标 + 文字」的逐行结果，正文页识别很准；
    但对**截图型**页面（整页是一张 UI 截图）会稳定地只给坐标框、一个字都不给。
    这种页改用通用视觉模型直出纯文本——宁可换模型，也不要交一页空文本回去。
    """
    b64 = base64.b64encode(_read(path)).decode('ascii')
    mdl = model()
    raw, usage = _call(mdl, b64, timeout)
    items = parse_boxes(raw)
    text, lines = boxes_to_text(items) if items else (raw.strip(), [])
    used = mdl
    if not _has_words(text):
        # OCR 专用模型对截图型页面会给出一串「只有坐标、没有字」的输出，
        # 那串坐标本身也算「非空文本」，不判一眼就会当成识别成功存进课件文字里。
        text, lines = '', []
    fb = (config.OCR_FALLBACK_MODEL or '').strip()
    if not _has_words(text) and fb and fb.lower() != 'off':
        raw2, u2 = _call(fb, b64, timeout)
        text = raw2.strip()
        lines, used = [], fb
        for k in ('prompt_tokens', 'completion_tokens', 'total_tokens'):
            usage[k] = int(usage.get(k) or 0) + int(u2.get(k) or 0)
        usage['fallback'] = 1
    return text[:MAX_CHARS], lines, usage, used


def _merge_back(asset_code, page, text, lines, elapsed):
    """把识别结果写回 `slides_text.json`，并把这一页标成 `source: ocr`。"""
    path = _derived(asset_code, 'slides_text.json')
    if not os.path.isfile(path):
        return None
    with open(path, encoding='utf-8') as f:
        doc = json.load(f)
    hit = None
    for p in doc.get('pages') or []:
        if int(p.get('page') or 0) == int(page):
            p['text'] = text
            p['chars'] = len(text)
            p['source'] = 'ocr'
            p['lines'] = len(lines)
            p['elapsed_s'] = round(elapsed, 1)
            hit = p
            break
    doc['text_pages'] = sum(1 for p in doc.get('pages') or [] if p.get('source') == 'text')
    doc['ocr_pages'] = sorted(int(p['page']) for p in doc.get('pages') or []
                              if p.get('source') == 'ocr')
    doc['text_chars'] = sum(int(p.get('chars') or 0) for p in doc.get('pages') or [])
    doc['image_pages'] = [int(p['page']) for p in doc.get('pages') or []
                          if p.get('source') == 'image' and p['page'] not in doc['ocr_pages']]
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(doc, f, ensure_ascii=False, indent=1)
    return hit


def _bigrams(text):
    """汉字二元组（去掉标点与空白）。单字太泛，整句太长，二元组是可用又不虚的粒度。"""
    keep = ''.join(ch for ch in (text or '') if '一' <= ch <= '鿿')
    return {keep[i:i + 2] for i in range(len(keep) - 1)}


def _overlap(asset_codes, sid):
    """课件二元组 vs 已核对转写里教师话轮的覆盖比例。"""
    base = set()
    for code in asset_codes:
        path = _derived(code, 'slides_text.json')
        if os.path.isfile(path):
            with open(path, encoding='utf-8') as f:
                doc = json.load(f)
            for p in doc.get('pages') or []:
                base.update(_bigrams(p.get('text') or ''))
    if not base:
        return None
    from indicators import calculators
    spoken = set()
    utts = [u for u in calculators.transcript_utterances(sid)
            if u.get('speaker_role') == 'teacher']
    for u in utts:
        spoken.update(_bigrams(u.get('text') or ''))
    if not spoken:
        return {'slide_bigrams': len(base), 'spoken_bigrams': 0, 'ratio': None,
                'note': '没有已核对的教师转写（先跑转写或导入），无法比对'}
    hit = len(base & spoken)
    if len(spoken) < 0.15 * len(base):
        # 讲解语料比课件还短一个量级：分母是整份课件、分子只有几分钟说话，
        # 这个比例没有解释力（典型情形是演示音频配真课件）。给数不给判，比给个 2% 更老实。
        return {'slide_bigrams': len(base), 'spoken_bigrams': len(spoken), 'hit': hit,
                'ratio': None, 'low_confidence': True,
                'note': '讲解语料明显短于课件（%d 对 %d 二元组），这个重合比例不宜当判读依据：'
                        '先确认音频与课件是同一堂课' % (len(spoken), len(base))}
    return {'slide_bigrams': len(base), 'spoken_bigrams': len(spoken),
            'hit': hit, 'ratio': round(hit / float(len(base)), 4),
            'note': '课件二元组在教师话轮里出现的比例，只作判读参考；'
                    'D（Tread/Tteach）仍要人按互斥时段标注，本值不参与计分'}


def recognize(payload, on_event=None):
    """按载荷里声明的页面图逐页识别，把文字并回 `slides_text.json`。"""
    t_start = time.time()
    targets = []
    for inp in payload.get('inputs') or []:
        for a in inp.get('artifacts') or []:
            label = a.get('label') or ''
            if not label.startswith('ocr_pages/'):
                continue
            page = int(''.join(ch for ch in os.path.basename(label) if ch.isdigit()) or 0)
            targets.append({'asset_code': inp.get('asset_code'), 'page': page,
                            'path': a.get('path'), 'bytes': a.get('bytes')})
    if not targets:
        raise AppError('CLOUD_NO_SLIDES',
                       '载荷里没有待识别页面：要么该场次没有课件，要么所有页都已经有文本层——'
                       '后者本来就不需要 OCR，白花钱', 422)
    cap = int(config.OCR_MAX_PAGES or 60)
    if len(targets) > cap:
        targets = targets[:cap]
    if on_event:
        on_event({'msg': '开始识别 %d 页（%s / %s），单页上限 %.0f s'
                         % (len(targets), provider(), model(), float(config.OCR_TIMEOUT or 120))})

    by_asset, usage, done = {}, {'prompt_tokens': 0, 'completion_tokens': 0,
                                'total_tokens': 0, 'requests': 0}, 0
    for t in targets:
        t0 = time.time()
        rec = {'asset_code': t['asset_code'], 'page': t['page']}
        try:
            text, lines, u, used = ocr_image(t['path'])
            if not text.strip():
                raise RuntimeError('模型没有返回任何文字（换一页或换模型再试）')
            rec.update({'chars': len(text), 'lines': len(lines), 'source': 'ocr',
                        'model': used, 'elapsed_s': round(time.time() - t0, 1)})
            if u.get('fallback'):
                rec['fallback'] = True
            _merge_back(t['asset_code'], t['page'], text, lines, time.time() - t0)
            for k in usage:
                usage[k] += int((u or {}).get(k) or 0)
            usage['requests'] += 1
            rec['text'] = text[:400]
        except Exception as exc:
            # 单页失败不炸整任务：其余页照跑，失败页留在 image_pages 里等下一次
            rec.update({'source': 'failed', 'error': str(exc)[:300],
                        'elapsed_s': round(time.time() - t0, 1)})
        by_asset.setdefault(t['asset_code'], []).append(rec)
        done += 1
        if on_event:
            on_event({'msg': '已识别 %d/%d 页（第 %d 页 %s）'
                             % (done, len(targets), t['page'],
                                '%d 字' % rec['chars'] if rec.get('chars') else '失败'),
                      'level': 'warn' if rec.get('error') else 'info'})

    assets = []
    for code, pages in by_asset.items():
        doc = load_text({'asset_code': code})
        assets.append({'asset_code': code, 'pages': pages,
                       'pages_ocr': sum(1 for p in pages if p.get('source') == 'ocr'),
                       'pages_failed': sum(1 for p in pages if p.get('source') == 'failed'),
                       'chars': sum(p.get('chars') or 0 for p in pages),
                       'pages_total': doc.get('pages_total'),
                       'text_pages': doc.get('text_pages'),
                       'ocr_pages': doc.get('ocr_pages') or [],
                       'text_chars': doc.get('text_chars')})
    ok_pages = sum(a['pages_ocr'] for a in assets)
    return {'provider': provider(), 'model': model(),
            'pages_requested': len(targets), 'pages_ocr': ok_pages,
            'pages_failed': sum(a['pages_failed'] for a in assets),
            'chars': sum(a['chars'] for a in assets),
            'assets': assets, 'usage': usage,
            'elapsed_s': round(time.time() - t_start, 1),
            'read_ref': _overlap([a['asset_code'] for a in assets], payload.get('session', {}).get('id')),
            'note': '只有文本层缺失的页才送 OCR；识别结果写回 slides_text.json，'
                    'A5 的 D 仍要人按互斥时段标注'}
