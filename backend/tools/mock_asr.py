#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tools.mock_asr — 假的 funasr-server（只用于验证发送器链路）

为什么需要它：本机没有 GPU、没有 Paraformer 权重，也不该为了跑一次验证去下 1 GB 模型；
但「发送器写对了没有」必须验证，否则等于没写。这个假服务实现 OpenAI 兼容的
/v1/audio/transcriptions，返回结构对齐 funasr-server，**时间码按请求音频的真实时长生成**——
于是切片偏移、字级时间戳聚句、师生角色映射这三件最容易错的事都能被真实验证。

它不假装是 Paraformer：文本是固定占位，/health 明确写 mock，且默认只绑回环。

用法：
  python backend/tools/mock_asr.py --port 8799 --fmt timestamp
  python backend/tools/mock_asr.py --port 8799 --fmt segments

  --fmt timestamp : 只返回 text + 字级 timestamp（走 sentences_from_timestamp 聚句分支）
  --fmt segments  : 直接返回 segments[]（走直通分支）
  --fail-whole    : 文件名是 whole.wav 时返回 500，用来验证「整段失败 → 退回切片」
  文件名含 fail     : 返回 500，用来验证重试与「失败不回退成待上云」
"""
import argparse
import json
import os
import re
import tempfile
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TEXT = '这是一段用于验证链路的占位转写。第二句话用来确认句级切分。'
HAN = re.compile(r'[\u4e00-\u9fffA-Za-z0-9]')


def _boundary(ctype):
    m = re.search(r'boundary=([^;]+)', ctype or '')
    return m.group(1).strip('"').encode() if m else b''


def _pick_file(body, ctype):
    b = _boundary(ctype)
    if not b:
        return b'', ''
    for part in body.split(b'--' + b):
        head_end = part.find(b'\r\n\r\n')
        if head_end < 0:
            continue
        head = part[:head_end].decode('utf-8', 'replace')
        if 'name="file"' not in head:
            continue
        data = part[head_end + 4:]
        if data.endswith(b'\r\n'):
            data = data[:-2]
        name = re.search(r'filename="([^"]*)"', head)
        return data, (name.group(1) if name else 'upload.wav')
    return b'', ''


def _duration(data):
    """把收到的音频落临时文件读时长：切片偏移必须按真实时长算，不能按请求猜。"""
    fd, p = tempfile.mkstemp(suffix='.wav')
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
        with wave.open(p, 'rb') as w:
            return w.getnframes() / float(w.getframerate())
    except Exception:
        return None
    finally:
        try:
            os.remove(p)
        except OSError:
            pass


def _payload(fmt, dur, name):
    dur = dur or 5.0
    plain = [c for c in TEXT if HAN.match(c)]
    if fmt == 'segments':
        half = dur / 2.0
        return {'text': TEXT, 'duration': dur, 'model': 'mock-paraformer',
                'segments': [
                    {'start': 0.0, 'end': round(half, 3), 'text': '这是一段用于验证链路的占位转写。',
                     'speaker': 'spk0'},
                    {'start': round(half, 3), 'end': round(dur, 3), 'text': '第二句话用来确认句级切分。',
                     'speaker': 'spk1'}]}
    step = dur * 1000.0 / max(1, len(plain))
    stamps = [[int(i * step), int((i + 1) * step)] for i in range(len(plain))]
    return {'text': TEXT, 'duration': dur, 'model': 'mock-paraformer', 'timestamp': stamps}


class Handler(BaseHTTPRequestHandler):
    fmt = 'timestamp'
    fail_whole = False

    def log_message(self, *a):
        pass

    def _json(self, code, obj):
        raw = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path.startswith(('/health', '/api/health')):
            return self._json(200, {'ok': True, 'mock': True, 'fmt': self.fmt,
                                    'fail_whole': self.fail_whole,
                                    'note': '假 funasr-server：返回固定占位文本，时间码按音频时长生成'})
        if self.path.startswith('/v1/models'):
            return self._json(200, {'data': [{'id': 'mock-paraformer'}]})
        self._json(404, {'error': 'not found'})

    def do_POST(self):
        if not self.path.startswith('/v1/audio/transcriptions'):
            return self._json(404, {'error': 'not found'})
        n = int(self.headers.get('Content-Length') or 0)
        body = self.rfile.read(n)
        data, name = _pick_file(body, self.headers.get('Content-Type'))
        if not data:
            return self._json(400, {'error': '缺少 file 字段'})
        if 'fail' in name.lower():
            return self._json(500, {'error': 'mock 故意失败（文件名含 fail）'})
        if self.fail_whole and name.lower().startswith('whole'):
            return self._json(500, {'error': 'mock 故意让整段失败（--fail-whole）'})
        self._json(200, _payload(self.fmt, _duration(data), name))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--port', type=int, default=8799)
    ap.add_argument('--fmt', choices=('timestamp', 'segments'), default='timestamp')
    ap.add_argument('--fail-whole', action='store_true',
                    help='whole.wav 返回 500：验证「整段失败退回切片」')
    a = ap.parse_args()
    Handler.fmt = a.fmt
    Handler.fail_whole = a.fail_whole
    srv = ThreadingHTTPServer(('127.0.0.1', a.port), Handler)
    print('mock funasr-server 监听 http://127.0.0.1:%d（fmt=%s）' % (a.port, a.fmt))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
