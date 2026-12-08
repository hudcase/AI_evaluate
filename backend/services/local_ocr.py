#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""services.local_ocr — 本机课件页识别（RapidOCR / PP-OCR 的 onnx 版，CPU）

与云端 `cloud_ocr` 做的事完全一样、边界也一样：**只识别缺文本层的页**，
结果并回 `slides_text.json`，不出分。区别只有一个——不出本机：

  * 模型：`rapidocr_onnxruntime`（检测 + 方向分类 + 识别三个 onnx，共约 14 MB，随 vendor 走）；
  * 输出：每行 [四点框, 文本, 置信度]，按框的位置重排成行，比云端那套「坐标+文字」
    的字符串更省事，也顺手拿到了置信度；
  * 代价：2 h 课件的图片页在 CPU 上约 2–3 s/页（云端约 6.7 s/页），精度对中文截图够用，
    对艺术字/竖排弱一些。

「要不要走本地」由 `services/channels.py` 决定，这里只提供能力与实现。
"""
import os
import statistics
import time

import config
from errors import AppError

_engine = None
_loaded = {'at': None}


def engine():
    global _engine
    if _engine is None:
        try:
            from rapidocr_onnxruntime import RapidOCR
        except Exception as exc:
            raise AppError('LOCAL_OCR_UNAVAILABLE',
                           '本地 OCR 不可用：缺 rapidocr_onnxruntime（vendor/rapidocr_onnxruntime）。'
                           '可改用云端通道，或 pip install --target vendor rapidocr_onnxruntime', 409,
                           {'error': str(exc)})
        _engine = RapidOCR()
        _loaded['at'] = time.strftime('%Y-%m-%d %H:%M:%S')
    return _engine


def missing():
    try:
        import rapidocr_onnxruntime  # noqa: F401
    except Exception:
        return ['rapidocr_onnxruntime（vendor/rapidocr_onnxruntime）']
    return []


def available():
    return not missing()


def model():
    return 'RapidOCR（PP-OCR onnx）'


def provider():
    return 'local'


def info():
    return {'model': 'RapidOCR（PP-OCR onnx，检测+方向+识别）', 'missing': missing(),
            'loaded': _loaded['at'], 'device': 'cpu'}


def _rows(res):
    """按框的位置重排成行：同一行（y 中心接近）从左到右，行与行从上到下。

    版面是示意图时不强行分行（框太小太散），退回引擎给的置信度排序。
    """
    items = []
    for box, text, score in res or []:
        text = (text or '').strip()
        if not text:
            continue
        ys = [p[1] for p in box]
        xs = [p[0] for p in box]
        items.append({'x1': min(xs), 'x2': max(xs), 'y1': min(ys), 'y2': max(ys),
                      'cy': (min(ys) + max(ys)) / 2.0,
                      'h': max(1.0, max(ys) - min(ys)),
                      'text': text, 'score': float(score or 0)})
    if not items:
        return [], []
    tol = statistics.median([i['h'] for i in items]) * 0.5
    rows = []
    for it in sorted(items, key=lambda x: (x['y1'], x['x1'])):
        for r in rows:
            if abs(r['cy'] - it['cy']) <= tol:
                r['items'].append(it)
                break
        else:
            rows.append({'cy': it['cy'], 'items': [it]})
    rows.sort(key=lambda r: r['cy'])
    lines, out = [], []
    for r in rows:
        parts = sorted(r['items'], key=lambda x: x['x1'])
        text = ''.join(p['text'] for p in parts)
        out.append(text)
        lines.append({'y': round(r['cy'], 1), 'text': text,
                      'score': round(sum(p['score'] for p in parts) / len(parts), 3)})
    return '\n'.join(out), lines


def ocr_image(path):
    """一页 → (text, lines, 平均置信度)。"""
    eng = engine()
    res, elapse = eng(path)
    text, lines = _rows(res)
    conf = round(sum(l['score'] for l in lines) / len(lines), 3) if lines else 0.0
    return text, lines, conf, elapse


def recognize(payload, on_event=None):
    """与 `cloud_ocr.recognize` 同形：按载荷声明的页面图逐页识别，并回 slides_text.json。"""
    from services import cloud_ocr as ref     # 合并逻辑只留一份（_merge_back / _overlap）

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
                       '载荷里没有待识别页面：要么该场次没有课件，要么所有页都已经有字'
                       '（后者本来就不需要 OCR）', 422)
    cap = int(config.LOCAL_OCR_MAX_PAGES or 60)
    if len(targets) > cap:
        targets = targets[:cap]
    if on_event:
        on_event({'msg': '开始本机识别 %d 页（RapidOCR / PP-OCR onnx，CPU）' % len(targets)})

    by_asset, done = {}, 0
    for t in targets:
        t0 = time.time()
        rec = {'asset_code': t['asset_code'], 'page': t['page']}
        try:
            text, lines, conf, elapse = ocr_image(t['path'])
            if not text.strip():
                raise RuntimeError('没有识别出任何文字（页面可能是纯图）')
            rec.update({'chars': len(text), 'lines': len(lines), 'source': 'ocr',
                        'model': 'rapidocr-ppocr', 'confidence': conf,
                        'elapsed_s': round(time.time() - t0, 1)})
            ref._merge_back(t['asset_code'], t['page'], text, lines, time.time() - t0)
            rec['text'] = text[:400]
        except Exception as exc:
            rec.update({'source': 'failed', 'error': str(exc)[:300],
                        'elapsed_s': round(time.time() - t0, 1)})
        by_asset.setdefault(t['asset_code'], []).append(rec)
        done += 1
        if on_event:
            on_event({'msg': '已识别 %d/%d 页（第 %d 页 %s）'
                             % (done, len(targets), t['page'],
                                '%d 字 / 置信度 %.2f' % (rec['chars'], rec['confidence'])
                                if rec.get('chars') else '失败'),
                      'level': 'warn' if rec.get('error') else 'info'})

    assets = []
    for code, pages in by_asset.items():
        doc = ref.load_text({'asset_code': code})
        assets.append({'asset_code': code, 'pages': pages,
                       'pages_ocr': sum(1 for p in pages if p.get('source') == 'ocr'),
                       'pages_failed': sum(1 for p in pages if p.get('source') == 'failed'),
                       'chars': sum(p.get('chars') or 0 for p in pages),
                       'pages_total': doc.get('pages_total'),
                       'text_pages': doc.get('text_pages'),
                       'ocr_pages': doc.get('ocr_pages') or [],
                       'text_chars': doc.get('text_chars')})
    return {'provider': 'local', 'model': 'RapidOCR（PP-OCR onnx）',
            'pages_requested': len(targets),
            'pages_ocr': sum(a['pages_ocr'] for a in assets),
            'pages_failed': sum(a['pages_failed'] for a in assets),
            'chars': sum(a['chars'] for a in assets),
            'assets': assets,
            'usage': {'pages': len(targets), 'tokens': 0},
            'elapsed_s': round(time.time() - t_start, 1),
            'read_ref': ref._overlap([a['asset_code'] for a in assets],
                                     payload.get('session', {}).get('id')),
            'note': '本机识别：不出网、按页补缺字页；A5 的 D 仍要人按互斥时段标注'}
