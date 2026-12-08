#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""perception.probe — 媒体探测

四级降级，每级都写 source，前端如实显示"这条信息是量的还是猜的"：
  ffprobe        → 结构化 JSON，最准（本机随包只有 ffmpeg.exe，通常走到下一级）
  ffmpeg-header  → 解析 `ffmpeg -i` 打在 stderr 的流信息，够用
  cv2            → 只认视频，能拿分辨率/帧率/帧数
  extension      → 只剩扩展名推断，时长等全空
"""
import json
import os
import re
import subprocess

import config


def _ffprobe(path):
    exe = config.find_ffprobe()[0]
    if not exe:
        return None
    cmd = [exe, '-v', 'error', '-print_format', 'json', '-show_format', '-show_streams', path]
    p = subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL)
    if p.returncode != 0:
        return None
    try:
        data = json.loads(p.stdout.decode('utf-8', 'replace'))
    except Exception:
        return None
    out = {'source': 'ffprobe', 'duration_s': None, 'sample_rate': None, 'channels': None,
           'fps': None, 'width': None, 'height': None, 'codec': None, 'kind': None}
    fmt = data.get('format') or {}
    if fmt.get('duration'):
        out['duration_s'] = round(float(fmt['duration']), 3)
    for st in data.get('streams') or []:
        if st.get('codec_type') == 'video' and out['kind'] is None:
            out['kind'] = 'video'
            out['width'] = st.get('width')
            out['height'] = st.get('height')
            out['codec'] = st.get('codec_name')
            rate = st.get('avg_frame_rate') or '0/1'
            try:
                a, b = rate.split('/')
                out['fps'] = round(float(a) / float(b), 3) if float(b) else None
            except Exception:
                out['fps'] = None
        elif st.get('codec_type') == 'audio' and out['sample_rate'] is None:
            if out['kind'] is None:
                out['kind'] = 'audio'
            out['sample_rate'] = int(st.get('sample_rate') or 0) or None
            out['channels'] = st.get('channels')
            out['codec'] = out['codec'] or st.get('codec_name')
    return out


def _ffmpeg_header(path):
    """没有 ffprobe 时，用 `ffmpeg -i` 的 stderr 头信息兜底。

    ffmpeg.exe 总要打印输入流概况，格式稳定：
      Duration: 00:05:30.00, start: 0.000000, bitrate: 1234 kb/s
      Stream #0:0: Video: h264 ..., 1920x1080, 25 fps, ...
      Stream #0:1: Audio: aac ..., 48000 Hz, stereo, fltp, 128 kb/s
    """
    exe = config.find_ffmpeg()[0]
    if not exe:
        return None
    try:
        p = subprocess.run([exe, '-hide_banner', '-i', path],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    except Exception:
        return None
    text = (p.stderr or b'').decode('utf-8', 'replace')
    if not text.strip():
        return None
    out = {'source': 'ffmpeg-header', 'duration_s': None, 'sample_rate': None,
           'channels': None, 'fps': None, 'width': None, 'height': None,
           'codec': None, 'kind': None}
    m = re.search(r'Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)', text)
    if m:
        h, mi, s = int(m.group(1)), int(m.group(2)), float(m.group(3))
        out['duration_s'] = round(h * 3600 + mi * 60 + s, 3)
    lines = [ln for ln in text.splitlines() if 'Stream #' in ln]
    for ln in lines:
        if 'Video:' in ln:
            if out['kind'] is None:
                out['kind'] = 'video'
            mc = re.search(r'Video:\s*([a-z0-9_]+)', ln)
            if mc and not out['codec']:
                out['codec'] = mc.group(1)
            ms = re.search(r'(\d{2,5})x(\d{2,5})', ln)
            if ms:
                out['width'], out['height'] = int(ms.group(1)), int(ms.group(2))
            mf = re.search(r'(\d+(?:\.\d+)?)\s*fps', ln)
            if mf:
                out['fps'] = round(float(mf.group(1)), 3)
        elif 'Audio:' in ln:
            if out['kind'] is None:
                out['kind'] = 'audio'
            ma = re.search(r'Audio:\s*([a-z0-9_]+)', ln)
            if ma and not out['codec']:
                out['codec'] = ma.group(1)
            if out['sample_rate'] is None:
                mr = re.search(r'(\d+)\s*Hz', ln)
                if mr:
                    out['sample_rate'] = int(mr.group(1))
                if 'mono' in ln:
                    out['channels'] = 1
                elif 'stereo' in ln:
                    out['channels'] = 2
                elif '5.1' in ln:
                    out['channels'] = 6
    if out['kind'] is None and out['duration_s'] is None:
        return None
    return out


def _cv2(path):
    try:
        import cv2
    except Exception:
        return None
    try:
        cap = cv2.VideoCapture(path)
        if not cap.isOpened():
            return None
        fps = cap.get(cv2.CAP_PROP_FPS) or None
        frames = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0
        out = {'source': 'cv2', 'kind': 'video', 'width': int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0) or None,
               'height': int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0) or None,
               'fps': round(float(fps), 3) if fps else None,
               'duration_s': round(frames / fps, 3) if fps else None,
               'sample_rate': None, 'channels': None, 'codec': None}
        cap.release()
        return out
    except Exception:
        return None


def probe(path):
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    info = _ffprobe(path)
    if info is None:
        info = _ffmpeg_header(path)
    if info is None:
        info = _cv2(path)
    if info is None:
        ext = os.path.splitext(path)[1].lower()
        kind = 'video' if ext in ('.mp4', '.mov', '.mkv', '.avi', '.flv', '.m4v') else (
            'audio' if ext in ('.wav', '.mp3', '.m4a', '.aac', '.flac', '.ogg') else (
                'slides' if ext in ('.pdf', '.ppt', '.pptx') else 'document'))
        info = {'source': 'extension', 'kind': kind, 'duration_s': None, 'sample_rate': None,
                'channels': None, 'fps': None, 'width': None, 'height': None, 'codec': None}
    info['path'] = path
    info['size_bytes'] = os.path.getsize(path)
    return info
