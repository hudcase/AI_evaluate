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

  --script FILE   : 用台词剧本代替固定占位文本。JSON 形如
                    {"lines": [{"t0": 0.5, "t1": 8.0, "text": "各位老师好。", "speaker": "spk0"}, ...]}
                    时码按剧本的真实秒数给（整段发送时就是绝对时码，切片发送时超出片长的句子
                    被裁掉——所以剧本模式应配 ONTO_ASR_WHOLE=always，否则每片都会拿到全剧）。
                    这条只用于把「转写→指标」整条链跑起来，文本不是识别结果。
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


def _script_payload(script, dur):
    """按剧本出整段转写：句子保留原时码，字级时间戳在句内均分。

    与真实 funasr 的 verbose_json 同形（text + timestamp），所以下游的聚句、时码、
    覆盖检查、话轮配对走的都是正式代码路径，mock 只替换了「识别」这一环。
    """
    dur = dur or 0.0
    parts, stamps, segs = [], [], []
    for ln in script.get('lines') or []:
        txt = (ln.get('text') or '').strip()
        if not txt:
            continue
        t0 = float(ln.get('t0') if ln.get('t0') is not None else 0.0)
        t1 = float(ln.get('t1') if ln.get('t1') is not None else t0 + 1.0)
        if dur and t0 >= dur:
            continue
        if dur:
            t1 = min(t1, dur)
        if t1 <= t0:
            continue
        plain = [c for c in txt if HAN.match(c)]
        if not plain:
            continue
        step = (t1 - t0) * 1000.0 / len(plain)
        k = 0
        for c in txt:
            if HAN.match(c):
                stamps.append([int(t0 * 1000 + k * step), int(t0 * 1000 + (k + 1) * step)])
                k += 1
        parts.append(txt)
        segs.append({'start': round(t0, 3), 'end': round(t1, 3), 'text': txt,
                     'speaker': ln.get('speaker') or ''})
    model = script.get('model') or 'mock-paraformer-script'
    if script.get('mode') == 'segments':
        return {'text': ''.join(parts), 'duration': dur, 'model': model, 'segments': segs}
    return {'text': ''.join(parts), 'duration': dur, 'model': model, 'timestamp': stamps}


class Handler(BaseHTTPRequestHandler):
    fmt = 'timestamp'
    fail_whole = False
    script = None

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
        dur = _duration(data)
        if self.script:
            return self._json(200, _script_payload(self.script, dur))
        self._json(200, _payload(self.fmt, dur, name))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--port', type=int, default=8799)
    ap.add_argument('--fmt', choices=('timestamp', 'segments'), default='timestamp')
    ap.add_argument('--fail-whole', action='store_true',
                    help='whole.wav 返回 500：验证「整段失败退回切片」')
    ap.add_argument('--script', default='',
                    help='台词剧本 JSON（句级 t0/t1/text），替代固定占位文本')
    a = ap.parse_args()
    Handler.fmt = a.fmt
    Handler.fail_whole = a.fail_whole
    if a.script:
        with open(a.script, 'r', encoding='utf-8') as f:
            Handler.script = json.load(f)
    srv = ThreadingHTTPServer(('127.0.0.1', a.port), Handler)
    print('mock funasr-server 监听 http://127.0.0.1:%d（fmt=%s%s）'
          % (a.port, a.fmt, '，剧本 %d 句' % len(Handler.script.get('lines') or [])
             if Handler.script else ''))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
