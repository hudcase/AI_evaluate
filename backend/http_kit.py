#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""http_kit.py — 极简路由与请求/响应封装

不用框架的理由：本项目只需要 60 来个固定路由、JSON 收发与静态文件托管。
标准库 http.server 足够，部署时不需要 pip install 任何东西，
评审现场双击就跑——这比"框架更规范"更实在。
"""
import json
import mimetypes
import os
import re
import uuid
from urllib.parse import parse_qs, unquote, urlparse

from errors import AppError


class MultipartStream:
    """multipart/form-data 流式解析。

    课堂视频动辄几百 MB，不能像 JSON 那样整块读进内存（先 read(Content-Length) 会把
    内存打满）。这里直接从 socket 文件对象分块读，文件部分边读边写盘，
    内存占用恒定在一个 chunk 左右。
    """

    def __init__(self, stream, length, boundary, chunk=256 * 1024):
        self.s = stream
        self.left = max(0, int(length))
        self.chunk = chunk
        self.delim = b'\r\n--' + boundary
        self.buf = b''

    def _fill(self):
        if self.left <= 0:
            return False
        n = min(self.chunk, self.left)
        data = self.s.read(n)
        if not data:
            self.left = 0
            return False
        self.left -= len(data)
        self.buf += data
        return True

    def read_line(self):
        while b'\r\n' not in self.buf and self._fill():
            pass
        i = self.buf.find(b'\r\n')
        if i < 0:
            line, self.buf = self.buf, b''
            return line
        line, self.buf = self.buf[:i], self.buf[i + 2:]
        return line

    def read_until_delim(self, sink=None, max_bytes=None):
        """读到下一个 boundary 之前（boundary 本身被消耗）。返回字节数。"""
        total = 0
        keep = len(self.delim) - 1

        def emit(b):
            nonlocal total
            if not b:
                return
            total += len(b)
            if max_bytes and total > max_bytes:
                raise AppError('UPLOAD_TOO_LARGE', '单文件超过上限 %d MB' % (max_bytes // (1024 * 1024)), 413)
            if sink:
                sink(b)

        while True:
            idx = self.buf.find(self.delim)
            if idx >= 0:
                emit(self.buf[:idx])
                self.buf = self.buf[idx + len(self.delim):]
                return total
            if len(self.buf) > keep:
                emit(self.buf[:-keep])
                self.buf = self.buf[-keep:]
            if not self._fill():
                emit(self.buf)
                self.buf = b''
                return total


def _parse_disposition(value):
    """Content-Disposition → (name, filename)。"""
    name = filename = ''
    for seg in value.split(';'):
        seg = seg.strip()
        if seg.lower().startswith('name='):
            name = seg[5:].strip().strip('"')
        elif seg.lower().startswith('filename*='):
            raw = seg[10:].strip()
            if "''" in raw:
                raw = raw.split("''", 1)[1]
            filename = unquote(raw)
        elif seg.lower().startswith('filename='):
            filename = seg[9:].strip().strip('"')
    return name, filename


def parse_multipart(stream, length, content_type, dest_dir, max_file_bytes=None):
    """解析 multipart 请求体。

    返回 {'fields': {name: str}, 'files': [{field, filename, path, size, content_type}]}；
    文件已落到 dest_dir，调用方负责改名或清理。
    """
    m = re.search(r'boundary=("?)([^";]+)\1', content_type or '', re.I)
    if not m:
        raise AppError('BAD_MULTIPART', '缺少 multipart boundary', 400)
    boundary = m.group(2).strip().encode('utf-8')
    ms = MultipartStream(stream, length, boundary)
    os.makedirs(dest_dir, exist_ok=True)

    fields, files = {}, []
    first = ms.read_line()
    if first.strip() != b'--' + boundary:
        raise AppError('BAD_MULTIPART', '请求体不是 multipart/form-data', 400)

    while True:
        headers = {}
        while True:
            line = ms.read_line()
            if line == b'':
                break
            if b':' in line:
                k, v = line.split(b':', 1)
                headers[k.decode('latin-1').strip().lower()] = v.decode('utf-8', 'replace').strip()
            if not line and not ms.buf:
                break
        if not headers:
            break
        name, filename = _parse_disposition(headers.get('content-disposition', ''))
        ctype = headers.get('content-type', 'application/octet-stream')
        if filename:
            safe = os.path.basename(filename.replace('\\', '/')) or 'upload.bin'
            tmp = os.path.join(dest_dir, '%s_%s' % (uuid.uuid4().hex[:10], safe))
            holder = {'path': tmp, 'size': 0}

            def sink(b, _p=tmp, _h=holder):
                with open(_p, 'ab') as f:
                    f.write(b)
                _h['size'] += len(b)

            open(tmp, 'wb').close()
            n = ms.read_until_delim(sink, max_file_bytes)
            files.append({'field': name, 'filename': safe, 'path': tmp, 'size': n,
                          'content_type': ctype})
        else:
            acc = []
            ms.read_until_delim(lambda b: acc.append(b))
            fields[name] = b''.join(acc).decode('utf-8', 'replace')

        if ms.buf.startswith(b'--'):
            break
        if ms.buf.startswith(b'\r\n'):
            ms.buf = ms.buf[2:]
        elif not ms.buf and not ms._fill():
            break
    return {'fields': fields, 'files': files}


class Request:
    def __init__(self, method, raw_path, headers, body_bytes, remote='', stream=None, content_length=0):
        parsed = urlparse(raw_path)
        self.method = method
        self.raw_path = raw_path
        self.path = unquote(parsed.path)
        self.query = {k: v[-1] for k, v in parse_qs(parsed.query).items()}
        self.headers = headers
        self.remote = remote
        self._raw = body_bytes or b''
        self._stream = stream          # multipart 时留原始流，边读边写盘
        self.content_length = content_length or len(self._raw)
        self.params = {}

    @property
    def content_type(self):
        return self.headers.get('Content-Type') or self.headers.get('content-type') or ''

    @property
    def is_multipart(self):
        return self.content_type.lower().startswith('multipart/form-data')

    def parse_multipart(self, dest_dir, max_file_bytes=None):
        if self._stream is None:
            raise AppError('BAD_REQUEST',
                           '该请求体需在 Handler 层流式解析（multipart 不做整块读入）', 400)
        return parse_multipart(self._stream, self.content_length, self.content_type,
                               dest_dir, max_file_bytes)

    @property
    def json(self):
        if not self._raw:
            return {}
        try:
            return json.loads(self._raw.decode('utf-8'))
        except Exception:
            raise AppError('BAD_JSON', '请求体不是合法 JSON', 400)

    def q(self, name, default=None):
        v = self.query.get(name, default)
        return v

    def q_int(self, name, default=None):
        v = self.query.get(name)
        if v in (None, ''):
            return default
        try:
            return int(v)
        except ValueError:
            raise AppError('BAD_QUERY', '参数 %s 必须是整数' % name, 400)

    def q_bool(self, name, default=False):
        v = self.query.get(name)
        if v is None:
            return default
        return str(v).lower() in ('1', 'true', 'yes', 'on')


class Response:
    def __init__(self, body=None, status=200, content_type='application/json; charset=utf-8'):
        self.body = body
        self.status = status
        self.content_type = content_type
        self.headers = []

    def to_bytes(self):
        if isinstance(self.body, (bytes, bytearray)):
            return bytes(self.body)
        if self.body is None:
            return b''
        return json.dumps(self.body, ensure_ascii=False, default=str).encode('utf-8')


def ok(data=None, **extra):
    body = {'ok': True}
    if data is not None:
        body['data'] = data
    body.update(extra)
    return Response(body)


def fail(err: AppError):
    return Response({'ok': False, 'error': err.to_dict()}, err.status)


def file_response(path):
    ext = os.path.splitext(path)[1].lower()
    ctype = mimetypes.guess_type(path)[0] or 'application/octet-stream'
    if ext in ('.js', '.mjs'):
        ctype = 'application/javascript; charset=utf-8'
    elif ext in ('.css',):
        ctype = 'text/css; charset=utf-8'
    elif ext in ('.html',):
        ctype = 'text/html; charset=utf-8'
    elif ext in ('.svg',):
        ctype = 'image/svg+xml'
    with open(path, 'rb') as f:
        data = f.read()
    return Response(data, 200, ctype)


class Router:
    def __init__(self):
        self._routes = []

    def add(self, method, pattern, handler):
        regex = re.sub(r'\{(\w+)\}', r'(?P<\1>[^/]+)', pattern)
        self._routes.append((method.upper(), re.compile('^' + regex + '$'), handler, pattern))

    def get(self, pattern, handler):
        self.add('GET', pattern, handler)

    def post(self, pattern, handler):
        self.add('POST', pattern, handler)

    def put(self, pattern, handler):
        self.add('PUT', pattern, handler)

    def delete(self, pattern, handler):
        self.add('DELETE', pattern, handler)

    def match(self, method, path):
        allowed = []
        for m, rx, handler, pattern in self._routes:
            hit = rx.match(path)
            if hit:
                if m == method:
                    return handler, hit.groupdict()
                allowed.append(m)
        if allowed:
            raise AppError('METHOD_NOT_ALLOWED', '该路径不支持 %s 方法（支持 %s）' % (method, ','.join(sorted(set(allowed)))), 405)
        return None, None

    def routes(self):
        return [{'method': m, 'pattern': p} for m, _, _, p in self._routes]
