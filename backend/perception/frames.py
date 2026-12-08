#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""perception.frames — 抽帧、人脸打码、ROI 裁剪

三件事彼此独立：
  抽帧   固定间隔取一帧，给证据定位用（"这一秒教师站在讲台左侧"）。
  打码   人脸区域高斯模糊后才允许上云。打码结果必须落报告，ok 才算过。
  ROI    按固定几何区域裁剪，不做人脸检测——所以放行条件是人工确认文件。

cv2 5.x 读 ONNX 不支持非 ASCII 路径（本项目目录含中文），
因此模型路径做三级降级：原路径 → 复制到 %TEMP% 的 ASCII 路径 → 8.3 短名。
"""
import os
import shutil
import subprocess
import tempfile

import config

_ACTUAL_MODEL_PATH = None


def ffmpeg():
    return config.find_ffmpeg()[0]


def _ascii_tmp(path):
    base = os.environ.get('TEMP') or tempfile.gettempdir()
    dst = os.path.join(base, 'onto_eval_model', os.path.basename(path))
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if not os.path.isfile(dst) or os.path.getsize(dst) != os.path.getsize(path):
        shutil.copy2(path, dst)
    return dst


def _short_path(path):
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(512)
        if ctypes.windll.kernel32.GetShortPathNameW(path, buf, 512):
            return buf.value or None
    except Exception:
        return None
    return None


def loadable_model_path(path=None):
    global _ACTUAL_MODEL_PATH
    path = path or config.FACE_MODEL
    if not os.path.isfile(path):
        return None
    if _ACTUAL_MODEL_PATH and os.path.isfile(_ACTUAL_MODEL_PATH):
        return _ACTUAL_MODEL_PATH
    if path.isascii():
        _ACTUAL_MODEL_PATH = path
        return path
    for cand in (_ascii_tmp(path), _short_path(path)):
        if cand and os.path.isfile(cand) and cand.isascii():
            _ACTUAL_MODEL_PATH = cand
            return cand
    return None


def extract(src, out_dir, interval_s=30, limit=None, prefix='f'):
    """按固定间隔抽帧，返回 [(path, 秒)]。"""
    exe = ffmpeg()
    if not exe:
        raise RuntimeError('未找到 ffmpeg，无法抽帧')
    os.makedirs(out_dir, exist_ok=True)
    pattern = os.path.join(out_dir, prefix + '_%05d.jpg')
    fps = 1.0 / float(interval_s)
    cmd = [exe, '-y', '-hide_banner', '-loglevel', 'error', '-i', src,
           '-vf', 'fps=%s' % ('%.6f' % fps), '-q:v', '3', pattern]
    if limit:
        cmd = cmd[:-1] + ['-frames:v', str(limit)] + cmd[-1:]
    p = subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL)
    if p.returncode != 0:
        raise RuntimeError('ffmpeg 抽帧失败：%s' % p.stderr.decode('utf-8', 'replace')[:300])
    files = sorted(f for f in os.listdir(out_dir) if f.startswith(prefix + '_') and f.endswith('.jpg'))
    out = []
    for i, f in enumerate(files):
        out.append((os.path.join(out_dir, f), round(i * float(interval_s), 2)))
    return out


def mask_faces(frame_paths, out_dir, model_path=None):
    """逐帧做人脸模糊，返回报告。cv2 或模型缺失时 ok=False 并说明。"""
    os.makedirs(out_dir, exist_ok=True)
    try:
        import cv2
    except Exception as exc:
        return {'ok': False, 'reason': 'cv2 不可用：%s' % exc, 'frames': 0, 'faces': 0}
    mp = loadable_model_path(model_path)
    if not mp:
        return {'ok': False, 'reason': '人脸模型不可用（路径含非 ASCII 且未找到可用替代）', 'frames': 0, 'faces': 0}
    try:
        det = cv2.FaceDetectorYN.create(mp, '', (320, 320), 0.6, 0.3, 500)
    except Exception as exc:
        return {'ok': False, 'reason': '模型加载失败：%s' % exc, 'frames': 0, 'faces': 0}
    total_faces = 0
    outs = []
    failed = 0
    for path in frame_paths:
        img = cv2.imread(path)
        if img is None:
            failed += 1
            continue
        h, w = img.shape[:2]
        det.setInputSize((w, h))
        _, faces = det.detect(img)
        n = 0
        if faces is not None:
            for f in faces:
                x, y, fw, fh = [int(v) for v in f[:4]]
                x, y = max(0, x), max(0, y)
                fw, fh = min(fw, w - x), min(fh, h - y)
                if fw <= 1 or fh <= 1:
                    continue
                pad = int(0.15 * max(fw, fh))
                x0, y0 = max(0, x - pad), max(0, y - pad)
                x1, y1 = min(w, x + fw + pad), min(h, y + fh + pad)
                roi = img[y0:y1, x0:x1]
                k = max(3, (max(fw, fh) // 3) | 1)
                img[y0:y1, x0:x1] = cv2.GaussianBlur(roi, (k, k), 0)
                n += 1
        total_faces += n
        dst = os.path.join(out_dir, os.path.basename(path))
        cv2.imwrite(dst, img, [int(cv2.IMWRITE_JPEG_QUALITY), 88])
        outs.append(dst)
    ok = failed == 0 and len(outs) == len(frame_paths)
    return {'ok': ok, 'frames': len(outs), 'failed': failed, 'faces': total_faces,
            'model': os.path.basename(mp), 'out_dir': out_dir,
            'reason': '' if ok else '有 %d 帧读取失败，打码不完整' % failed}


def roi_crop(src, out_dir, segment_s=30, top_ratio=0.5):
    """按固定几何区域裁剪（画面上半幅）。不做人脸检测，放行靠人工确认。"""
    exe = ffmpeg()
    if not exe:
        raise RuntimeError('未找到 ffmpeg，无法裁剪 ROI')
    os.makedirs(out_dir, exist_ok=True)
    pattern = os.path.join(out_dir, 'roi_%05d.jpg')
    expr = 'crop=iw:ih*%s:0:0' % top_ratio
    cmd = [exe, '-y', '-hide_banner', '-loglevel', 'error', '-i', src,
           '-vf', 'fps=1/%d,%s' % (int(segment_s), expr), '-q:v', '3', pattern]
    p = subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL)
    if p.returncode != 0:
        raise RuntimeError('ROI 裁剪失败：%s' % p.stderr.decode('utf-8', 'replace')[:300])
    files = sorted(f for f in os.listdir(out_dir) if f.startswith('roi_'))
    return {'frames': len(files), 'out_dir': out_dir, 'segment_s': segment_s,
            'geometry': '画面上半幅 (ih*%s)' % top_ratio}


ROI_APPROVAL = 'APPROVED.json'


def roi_approved(roi_dir):
    import json
    p = os.path.join(roi_dir, ROI_APPROVAL)
    if not os.path.isfile(p):
        return False
    try:
        with open(p, encoding='utf-8') as f:
            return bool(json.load(f).get('approved'))
    except Exception:
        return False


def approve_roi(roi_dir, confirmed, actor='local', note=''):
    import datetime
    import json
    os.makedirs(roi_dir, exist_ok=True)
    p = os.path.join(roi_dir, ROI_APPROVAL)
    with open(p, 'w', encoding='utf-8') as f:
        json.dump({'approved': bool(confirmed), 'actor': actor, 'note': note,
                   'at': datetime.datetime.now().isoformat(timespec='seconds')}, f, ensure_ascii=False, indent=1)
    return p
