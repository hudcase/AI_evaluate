#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""perception.slides — 课件文字

两件事，都尽量留在本地：

  1. **抽文本层**：PDF（pdfium）与 PPTX（zip+xml）本来就有文字，抽出来就是「课件文字」，
     不需要任何模型。这一步是 A5「念读判据」的原料——没有课件文字，
     sim(ASR, OCR) 无从谈起。
  2. **渲染页面**：只有抽不到文字的页（扫描件、导出成图的页）才需要交给云端 OCR。
     渲染出来的是派生图，不是原件；送出去的也只有这些页。

为什么不是「一律上云 OCR」：81 页的正常课件全送一遍是白花钱，而且云端识别会比文本层
多出一层错字；反过来，扫描件不渲染就永远识别不了。所以按页判定，一页一策。
"""
import os
import re
import zipfile

# 一页少于这么多字，判为「没有文本层」：封面页、纯图页都落在这里。
MIN_CHARS = 20


def pdf_lib():
    try:
        import pypdfium2 as pdfium
        return pdfium
    except Exception:
        return None


def _pptx_pages(path):
    out = []
    with zipfile.ZipFile(path) as z:
        names = [n for n in z.namelist() if re.match(r'ppt/slides/slide\d+\.xml$', n)]
        names.sort(key=lambda s: int(re.search(r'slide(\d+)\.xml$', s).group(1)))
        for i, n in enumerate(names, 1):
            xml = z.read(n).decode('utf-8', 'replace')
            texts = [re.sub(r'<[^>]+>', '', t).strip()
                     for t in re.findall(r'<a:t>(.*?)</a:t>', xml, re.S)]
            text = '\n'.join(t for t in texts if t)
            out.append({'page': i, 'text': text, 'chars': len(text)})
    return out


def _pdf_pages(path, max_pages=None):
    pdfium = pdf_lib()
    if not pdfium:
        raise RuntimeError('缺 pypdfium2：无法抽 PDF 文本层，也无法渲染页面（vendor/pypdfium2）')
    doc = pdfium.PdfDocument(path)
    try:
        n = len(doc)
        last = min(n, max_pages) if max_pages else n
        out = []
        for i in range(last):
            try:
                text = doc[i].get_textpage().get_text_range()
            except Exception:
                text = ''
            text = (text or '').strip()
            out.append({'page': i + 1, 'text': text, 'chars': len(text)})
        return out, n
    finally:
        doc.close()


def extract(path, max_pages=300):
    """抽整份课件的文字层。返回 pages / 无文本页 / 统计；不抛栈到调用方之外。"""
    ext = os.path.splitext(path)[1].lower()
    info = {'format': ext.lstrip('.'), 'source': None, 'pages_total': None,
            'text_pages': 0, 'image_pages': [], 'text_chars': 0, 'pages': [],
            'note': None}
    if not os.path.isfile(path):
        return dict(info, note='文件不存在')
    try:
        if ext == '.pdf':
            pages, total = _pdf_pages(path, max_pages)
            info.update(source='pdf:text', pages_total=total)
        elif ext == '.pptx':
            pages = _pptx_pages(path)
            info.update(source='pptx:text', pages_total=len(pages))
        else:
            return dict(info, note='该格式不抽文本（%s）' % ext)
    except Exception as exc:
        return dict(info, note='文本层抽取失败：%s' % exc)

    for p in pages:
        p['source'] = 'text' if p['chars'] >= MIN_CHARS else 'image'
        if p['source'] == 'image':
            info['image_pages'].append(p['page'])
            info['text_chars'] += 0
        else:
            info['text_pages'] += 1
            info['text_chars'] += p['chars']
    info['pages'] = pages
    if not info['text_pages']:
        info['note'] = ('全文没有文本层（%d 页都低于 %d 字）：需要渲染后交给云端 OCR'
                        % (len(pages), MIN_CHARS))
    elif info['image_pages']:
        info['note'] = ('%d 页有文本层、%d 页没有（页 %s）：后者需要云端 OCR'
                        % (info['text_pages'], len(info['image_pages']),
                           '、'.join(str(x) for x in info['image_pages'][:12])))
    return info


def render(path, page_no, out_path, scale=2.0):
    """把第 page_no 页（1 起）渲染成 jpg。返回 (path, 宽, 高)。"""
    pdfium = pdf_lib()
    if not pdfium:
        raise RuntimeError('缺 pypdfium2：无法渲染 PDF 页面')
    import cv2
    doc = pdfium.PdfDocument(path)
    try:
        img = doc[page_no - 1].render(scale=scale).to_numpy()
    finally:
        doc.close()
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    quality = [int(cv2.IMWRITE_JPEG_QUALITY), 85]
    ok, buf = cv2.imencode('.jpg', img, quality)
    if not ok:
        raise RuntimeError('页面渲染后编码失败：第 %d 页' % page_no)
    with open(out_path, 'wb') as f:
        f.write(buf.tobytes())
    h, w = img.shape[:2]
    return os.path.abspath(out_path), w, h
