#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""services.cloud_asr — Paraformer 接入层（音频上云的发送器）

分工边界：
  cloud.py     管「任务是什么、载荷长什么样、结果怎么落库」；
  本模块只管「怎么把 16 kHz 副本真正送到 Paraformer 上，再把它的返回归一化成
  ingest 能吃的 segments」。两者用 dict 契约隔开，换后端不改上层。

两种后端（provider），接口形状不同，归一化后一致：

  funasr    —— 自建 funasr-server（OpenAI 兼容 /v1/audio/transcriptions，multipart 直传）。
               推荐：文件直接进内网，不需要对象存储，派生音频不出校。
               paraformer-zh + FSMN-VAD + CT 标点；spk=true 时额外挂 CAM++ 做说话人。
  dashscope —— 阿里云百炼 paraformer-v2（异步：提交 file_urls → 轮询 task → 下载结果 JSON）。
               需要音频先落到服务端可下载的 URL（OSS 或内网静态服务），见 ONTO_ASR_FILE_BASE。
               未配置文件宿主时直接拒绝，不假装上传成功。

为什么默认切片、云端却整段优先：90 分钟 16 kHz 单声道 16-bit ≈ 173 MB。自建 funasr 的
multipart 是整块读进内存的，单请求在超时、内存、失败重传三件事上都吃不消，所以按 ffmpeg
-ss/-t 切成 300 s 一片，回来后统一加时码偏移，切片留在 data/derived/<asset>/asr_chunks/<hint>/，
中断后重跑只补缺片。dashscope 单文件支持 12 小时 / 2 GB，则整段送——切片会让每片各自做
说话人聚类（簇编号跨片不连续）、句边界被切断；整段失败才退化为切片（见 whole_allowed）。

为什么只用标准库：vendor 里没有 requests，也不该为了一个 POST 引第三方包。
urllib.request + 手写 multipart 足够，且没有隐藏的重试与代理行为。

三条与项目口径绑定的硬约束：
  1. 只接受 16 kHz 单声道副本（派生数据）。原片路径传进来也拒绝——上云边界不靠调用方自觉。
  2. 师生角色只做二分类（v3.0 §5.1(3)）。领夹轨 hint=teacher、全向轨 hint=student 是物理先验；
     单轨混合时才退回「累计时长最大者为教师」，并标 inferred=True 交复核。
  3. 返回空文本就是空，不补假句子。全片无文本时报错，不落一份空转写把指标算成 0。
"""
import io
import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import wave

import config

CHUNK_DIR = 'asr_chunks'
HAN = re.compile(r'[\u4e00-\u9fffA-Za-z0-9]')
SENT_END = '。？！；!?;\n'
TARGET_SR = 16000
# 16 kHz / mono / 16-bit 的字节率，用来在切片前粗估体积（32 kB/s）
BYTES_PER_SEC = TARGET_SR * 2


class AsrError(Exception):
    """带 detail 的失败：调用方把 detail 写进任务日志，不吞掉原因。"""

    def __init__(self, msg, detail=None):
        super().__init__(msg)
        self.detail = detail or {}


# ---------------- 传输 ----------------
def _opener():
    # 本机访问内网/云服务不能走系统代理：代理会把 127.0.0.1 的请求也劫走（踩过）
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _request(req, timeout=None):
    try:
        with _opener().open(req, timeout=timeout or config.ASR_TIMEOUT) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as exc:
        body = exc.read()[:800].decode('utf-8', 'replace')
        raise AsrError('HTTP %s %s' % (exc.code, exc.reason),
                       {'url': req.full_url, 'body': body})
    except urllib.error.URLError as exc:
        raise AsrError('连不上 %s：%s' % (req.full_url, exc.reason), {'url': req.full_url})
    except Exception as exc:  # 超时在 py3 里抛 socket.timeout / TimeoutError
        raise AsrError('请求失败 %s：%s' % (req.full_url, exc), {'url': req.full_url})


def _multipart(fields, file_field, file_name, file_bytes, mime='audio/wav'):
    """手写 multipart。单片 ≤ 300 s ≈ 9.6 MB，整块进内存是安全的。"""
    b = '----ontoasr' + uuid.uuid4().hex
    buf = io.BytesIO()
    for k, v in fields.items():
        buf.write(('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n'
                   % (b, k, v)).encode('utf-8'))
    buf.write(('--%s\r\nContent-Disposition: form-data; name="%s"; filename="%s"\r\n'
               'Content-Type: %s\r\n\r\n' % (b, file_field, file_name, mime)).encode('utf-8'))
    buf.write(file_bytes)
    buf.write(('\r\n--%s--\r\n' % b).encode('utf-8'))
    return buf.getvalue(), 'multipart/form-data; boundary=%s' % b


def provider():
    p = config.ASR_PROVIDER
    if p in ('funasr', 'dashscope'):
        return p
    base = (config.CLOUD_BASE or '').lower()
    if 'dashscope' in base or 'aliyuncs' in base or 'maas' in base:
        return 'dashscope'
    return 'funasr'


# ---------------- 切片 ----------------
def wav_duration(path):
    try:
        with wave.open(path, 'rb') as w:
            return w.getnframes() / float(w.getframerate())
    except Exception:
        return None


def plan_chunks(wav_path, chunk_s=None):
    """按秒切，不按字节切：WAV 有 44 字节头，按字节切会把头切进第二片。"""
    chunk_s = float(chunk_s or config.ASR_CHUNK_S)
    dur = wav_duration(wav_path)
    if not dur:
        raise AsrError('读不出 WAV 时长：%s' % wav_path)
    out, i = [], 0
    while i * chunk_s < dur - 0.05:
        t0 = i * chunk_s
        t1 = min(dur, t0 + chunk_s)
        out.append({'index': i, 't0': round(t0, 3), 't1': round(t1, 3),
                    'dur': round(t1 - t0, 3),
                    'approx_mb': round((t1 - t0) * BYTES_PER_SEC / 1024.0 / 1024.0, 1)})
        i += 1
    return out, round(dur, 3)


def cut_chunk(src, dst, t0, dur):
    exe = config.find_ffmpeg()[0]
    if not exe:
        raise AsrError('未找到 ffmpeg，无法切片（整段上传会在超时与内存上失败）')
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    cmd = [exe, '-y', '-hide_banner', '-loglevel', 'error',
           '-ss', '%.3f' % t0, '-t', '%.3f' % dur, '-i', src,
           '-ac', '1', '-ar', str(TARGET_SR), '-acodec', 'pcm_s16le', dst]
    p = subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL)
    if p.returncode != 0 or not os.path.isfile(dst) or os.path.getsize(dst) < 1024:
        # rc / 文件大小 / stderr 三样一起报：Windows 上 ffmpeg 偶发「rc 非 0 但 stderr 为空」，
        # 只报 stderr 会得到一条「切片失败 xxx.wav：」的空消息，完全没法定位。
        size = os.path.getsize(dst) if os.path.isfile(dst) else -1
        err = (p.stderr or b'').decode('utf-8', 'replace').strip()
        raise AsrError('切片失败 %s（rc=%s，size=%s）：%s'
                       % (os.path.basename(dst), p.returncode, size,
                          err[:200] or '(stderr 为空)'),
                       {'cmd': cmd, 'cwd': os.getcwd(),
                        'src': src, 'src_exists': os.path.isfile(src),
                        'dst_dir': os.path.dirname(dst),
                        'dst_dir_exists': os.path.isdir(os.path.dirname(dst)),
                        'stdout': (p.stdout or b'').decode('utf-8', 'replace')[:300]})
    return dst


WHOLE_NAME = 'whole.wav'


def whole_allowed(prov, dur, size_mb):
    """整段送还是切片送。返回 (bool, 不整段的原因)。

    dashscope 单文件支持 12 小时 / 2 GB，整段送比切片送准：
      · 切片会让每片各自做说话人聚类，簇编号跨片不连续，师生先验一断就错；
      · 句子的停顿跨越片边界时会被切断，字级时间戳在接缝处不连续。
    自建 funasr 仍默认切片：multipart 是整块读进内存的，172 MB 的 90 分钟音频
    会把内存和单片超时一起顶爆。要整段得显式 ONTO_ASR_WHOLE=always 并自负内存。
    """
    mode = (config.ASR_WHOLE or 'auto').lower()
    if mode in ('never', '0', 'false', 'off'):
        return False, 'ONTO_ASR_WHOLE=never'
    if mode not in ('auto', 'always', '1', 'true', 'on'):
        return False, 'ONTO_ASR_WHOLE=%s 不是 auto/always/never' % mode
    if prov != 'dashscope' and mode != 'always':
        return False, '自建 funasr 默认切片（要整段请设 ONTO_ASR_WHOLE=always）'
    if prov == 'dashscope' and dur and dur > config.ASR_WHOLE_HARD_S:
        # paraformer-v2 单段只吃 6600 s：2h50m 这种必须切，硬送会整段失败再白退一次
        return False, ('时长 %.0fs 超过 paraformer-v2 单段上限 %.0fs，只能切片'
                       % (dur, config.ASR_WHOLE_HARD_S))
    if dur and dur > config.ASR_WHOLE_MAX_S:
        return False, '时长 %.0fs 超过整段上限 %.0fs' % (dur, config.ASR_WHOLE_MAX_S)
    if size_mb and size_mb > config.ASR_WHOLE_MAX_MB:
        return False, '体积 %.0fMB 超过整段上限 %.0fMB' % (size_mb, config.ASR_WHOLE_MAX_MB)
    return True, None


def _whole_copy(src, cdir):
    """把整段副本放进切片目录：file_base 映射的是这个目录，换地方就下不到了。

    优先硬链接（172 MB 秒建、不占第二份空间），跨盘或不支持时退回复制。
    """
    os.makedirs(cdir, exist_ok=True)
    dst = os.path.join(cdir, WHOLE_NAME)
    if os.path.isfile(dst) and os.path.getsize(dst) == os.path.getsize(src):
        return dst
    try:
        if os.path.exists(dst):
            os.remove(dst)
        os.link(src, dst)
        return dst
    except (OSError, AttributeError, NotImplementedError):
        pass
    shutil.copyfile(src, dst)
    return dst


# ---------------- 两个后端的调用 ----------------
def call_funasr(wav_path):
    base = (config.CLOUD_BASE or '').rstrip('/')
    if not base:
        raise AsrError('未配置 ONTO_CLOUD_BASE')
    url = base + '/v1/audio/transcriptions'
    with open(wav_path, 'rb') as f:
        data = f.read()
    fields = {'model': config.ASR_MODEL or 'paraformer',
              'response_format': 'verbose_json'}
    if config.ASR_SPK:
        fields['spk'] = 'true'
    body, ctype = _multipart(fields, 'file', os.path.basename(wav_path), data)
    headers = {'Content-Type': ctype, 'Content-Length': str(len(body))}
    if config.CLOUD_KEY:
        headers['Authorization'] = 'Bearer ' + config.CLOUD_KEY
    req = urllib.request.Request(url, data=body, headers=headers, method='POST')
    _, raw = _request(req)
    try:
        return json.loads(raw.decode('utf-8'))
    except Exception:
        raise AsrError('返回不是 JSON', {'head': raw[:300].decode('utf-8', 'replace')})


def _dashscope_policy():
    """要一份临时上传凭证：GET /api/v1/uploads?action=getPolicy&model=...

    没有它，DashScope 就只能吃公网可下载的 URL——评审现场没有 OSS、也不想把课堂录音
    挂到公网，所以这条是默认路径（ONTO_ASR_UPLOAD=auto 且 ONTO_ASR_FILE_BASE 为空时）。
    """
    base = (config.CLOUD_BASE or 'https://dashscope.aliyuncs.com').rstrip('/')
    model = config.ASR_MODEL or 'paraformer-v2'
    url = (base + '/api/v1/uploads?action=getPolicy&model='
           + urllib.parse.quote(model))
    req = urllib.request.Request(
        url, headers={'Authorization': 'Bearer ' + config.CLOUD_KEY,
                      'Content-Type': 'application/json'}, method='GET')
    _, raw = _request(req)
    js = json.loads(raw.decode('utf-8'))
    d = js.get('data') or {}
    need = ('policy', 'signature', 'upload_dir', 'upload_host', 'oss_access_key_id')
    missing = [k for k in need if not d.get(k)]
    if missing:
        raise AsrError('上传凭证缺少字段：%s' % '、'.join(missing), {'resp': js})
    return d


def _dashscope_upload(wav_path):
    """传一片到 DashScope 临时 OSS，回 oss:// 地址（48 h 有效，凭证 300 s 有效）。

    表单字段顺序无所谓，但 file 必须是最后一个域，否则 OSS 直接 400。
    """
    d = _dashscope_policy()
    name = os.path.basename(wav_path)
    key = (d['upload_dir'] or '').rstrip('/') + '/' + name
    size_mb = os.path.getsize(wav_path) / 1048576.0
    cap = float(d.get('max_file_size_mb') or 0)
    if cap and size_mb > cap:
        raise AsrError('单片 %.1f MB 超过本次凭证上限 %.0f MB' % (size_mb, cap))
    fields = {'OSSAccessKeyId': d['oss_access_key_id'],
              'policy': d['policy'],
              'Signature': d['signature'],
              'key': key,
              'x-oss-object-acl': d.get('x_oss_object_acl') or 'private',
              'x-oss-forbid-overwrite': d.get('x_oss_forbid_overwrite') or 'true',
              'success_action_status': '200'}
    with open(wav_path, 'rb') as f:
        data = f.read()
    body, ctype = _multipart(fields, 'file', name, data)
    req = urllib.request.Request(
        d['upload_host'].rstrip('/'), data=body,
        headers={'Content-Type': ctype}, method='POST')
    _request(req)  # 成功时无返回体，只看状态码
    return 'oss://' + key


def call_dashscope(wav_path, poll_s=None, file_url=None):
    """提交 → 轮询 → 下载。三步都不能省：结果在 transcription_url 里，有有效期。

    poll_s 是轮询上限：整段送 90 分钟音频不可能在 180 s 内转完，用片级超时去等
    整段必然误判超时，然后白白退化成分片。
    """
    base = (config.CLOUD_BASE or 'https://dashscope.aliyuncs.com').rstrip('/')
    if not config.CLOUD_KEY:
        raise AsrError('未配置 ONTO_CLOUD_KEY（DashScope API Key）')
    file_base = (config.ASR_FILE_BASE or '').rstrip('/')
    mode = (config.ASR_UPLOAD or 'auto').strip().lower()
    name = os.path.basename(wav_path)
    oss = bool(file_url and file_url.startswith('oss://'))
    if file_url:
        pass
    elif file_base and mode != 'policy':
        file_url = file_base + '/' + urllib.parse.quote(name)
    elif mode in ('auto', 'policy'):
        # 没有文件宿主就走官方临时上传：不出公网、不依赖 OSS 配置
        file_url = _dashscope_upload(wav_path)
        oss = True
    else:
        raise AsrError(
            'DashScope 只收服务端可下载的 URL：配 ONTO_ASR_FILE_BASE（自有 OSS/静态服务），'
            '或留空走官方临时上传（ONTO_ASR_UPLOAD=auto/policy）')

    payload = {'model': config.ASR_MODEL or 'paraformer-v2',
               'input': {'file_urls': [file_url]},
               'parameters': {'channel_id': [0],
                              'language_hints': ['zh'],
                              'disfluency_removal_enabled': False}}
    if config.ASR_SPK:
        payload['parameters']['diarization_enabled'] = True
        payload['parameters']['speaker_count'] = 2
    headers = {'Authorization': 'Bearer ' + config.CLOUD_KEY,
               'Content-Type': 'application/json',
               'X-DashScope-Async': 'enable'}
    if oss:
        # oss:// 必须带这个头，否则服务端解析不了临时地址（会报 URL 不合法）
        headers['X-DashScope-OssResourceResolve'] = 'enable'
    req = urllib.request.Request(
        base + '/api/v1/services/audio/asr/transcription',
        data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
        headers=headers,
        method='POST')
    _, raw = _request(req)
    sub = json.loads(raw.decode('utf-8'))
    tid = (sub.get('output') or {}).get('task_id')
    if not tid:
        raise AsrError('提交未返回 task_id', {'resp': sub})

    deadline = time.time() + (poll_s or config.ASR_TIMEOUT)
    while time.time() < deadline:
        time.sleep(2.0)
        q = urllib.request.Request(base + '/api/v1/tasks/' + tid,
                                   headers={'Authorization': 'Bearer ' + config.CLOUD_KEY})
        _, raw = _request(q)
        st = json.loads(raw.decode('utf-8'))
        out = st.get('output') or {}
        status = out.get('task_status')
        if status == 'SUCCEEDED':
            res = (out.get('results') or [{}])[0]
            turl = res.get('transcription_url')
            if not turl:
                raise AsrError('任务成功但没有 transcription_url', {'resp': st})
            _, body = _request(urllib.request.Request(turl))
            return json.loads(body.decode('utf-8'))
        if status in ('FAILED', 'CANCELED', 'UNKNOWN'):
            raise AsrError('识别任务 %s：%s' % (status, out.get('message') or out.get('code') or ''),
                           {'task_id': tid, 'resp': out})
    raise AsrError('轮询超时（%.0fs）' % (poll_s or config.ASR_TIMEOUT), {'task_id': tid})


def _call(prov, wav_path, poll_s=None):
    return (call_dashscope(wav_path, poll_s) if prov == 'dashscope'
            else call_funasr(wav_path))


def _call_retry(prov, wav_path, poll_s=None):
    last = None
    for attempt in range(1, max(1, config.ASR_RETRY) + 1):
        try:
            return _call(prov, wav_path, poll_s), None, attempt
        except AsrError as exc:
            last = exc
            if attempt < max(1, config.ASR_RETRY):
                time.sleep(min(8.0, 1.5 * attempt))
    return None, last, max(1, config.ASR_RETRY)


# ---------------- 归一化 ----------------
def _num(v, default=None):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _speaker_tag(v):
    """各家标签形状不一：'spk0' / 0 / 'S0' / 'teacher'。统一成 spk<N> 或 teacher/student。"""
    if v is None or v == '':
        return ''
    s = str(v).strip().lower()
    if s in ('teacher', '师', 't', 'teacher_0'):
        return 'teacher'
    if s in ('student', '生', 's'):
        return 'student'
    m = re.search(r'(\d+)', s)
    return 'spk%s' % m.group(1) if m else s


def sentences_from_timestamp(text, stamps):
    """Paraformer 字级时间戳 → 句级。

    stamps 与「去掉标点后的字」一一对应（FunASR 的 timestamp 就是这么给的），
    因此按原串逐字走，标点占位不消费时间戳，遇到句末标点收一句。
    这是 v3.0 §5.1(4) 说的「直接输出字级时间戳，无需强制对齐」的落地。
    """
    if not text or not stamps:
        return []
    groups, buf, idx = [], [], 0
    for ch in text:
        if HAN.match(ch):
            pair = stamps[idx] if idx < len(stamps) else None
            idx += 1
            a = b = None
            if isinstance(pair, (list, tuple)) and len(pair) >= 2:
                a, b = _num(pair[0]), _num(pair[1])
            buf.append((ch, a, b))
        else:
            buf.append((ch, None, None))
            if ch in SENT_END:
                groups.append(buf)
                buf = []
    if buf:
        groups.append(buf)

    out = []
    for g in groups:
        txt = ''.join(c for c, _, _ in g).strip()
        ts = [(a, b) for _, a, b in g if a is not None and b is not None]
        if not txt or not ts:
            continue
        # 字级时间是毫秒；个别实现给秒，用「最大值 > 1000」判一次
        scale = 1000.0 if max(b for _, b in ts) > 1000 else 1.0
        out.append({'t0': ts[0][0] / scale, 't1': ts[-1][1] / scale, 'text': txt})
    return out


def from_funasr(payload):
    """funasr-server verbose_json：segments[] 优先，其次 sentence_info[]，最后字级 timestamp。"""
    segs = payload.get('segments') or payload.get('sentence_info') or []
    out = []
    for s in segs:
        t0 = _num(s.get('start', s.get('start_s')))
        t1 = _num(s.get('end', s.get('end_s')))
        txt = (s.get('text') or s.get('sentence') or '').strip()
        if t0 is None or t1 is None or not txt:
            continue
        out.append({'t0': t0, 't1': t1, 'text': txt, 'spk': _speaker_tag(s.get('speaker') or s.get('spk'))})
    if out:
        return out, 'segments'
    # 只有字级时间戳与整段文本时，自己聚句
    got = sentences_from_timestamp((payload.get('text') or '').strip(), payload.get('timestamp'))
    if got:
        return [dict(g, spk='') for g in got], 'timestamp'
    txt = (payload.get('text') or '').strip()
    if txt:
        # 连时间戳都没有：只保留文本，时码交给上层按覆盖率判空，不编造
        return [], 'text_only'
    return [], 'empty'


def from_dashscope(payload):
    """paraformer-v2 结果 JSON：transcripts[].sentences[]，时间单位毫秒。"""
    out = []
    for tr in payload.get('transcripts') or []:
        for s in tr.get('sentences') or []:
            t0, t1 = _num(s.get('begin_time')), _num(s.get('end_time'))
            txt = (s.get('text') or '').strip()
            if t0 is None or t1 is None or not txt:
                continue
            out.append({'t0': t0 / 1000.0, 't1': t1 / 1000.0, 'text': txt,
                        'spk': _speaker_tag(s.get('speaker_id'))})
    return out, ('sentences' if out else 'empty')


# ---------------- 角色与合并 ----------------
def assign_roles(segs, hint='mix'):
    """师生二分类，只承诺两级。

    hint='teacher' → 领夹轨，整轨判教师（物理先验，最可靠）
    hint='student' → 全向轨，整轨判学员
    hint='mix'     → 用说话人标签，累计时长最大者判教师，标 inferred
    没有标签也不猜：全部 unknown，让复核人补。
    """
    for s in segs:
        s.setdefault('spk', '')
    if hint == 'teacher':
        for s in segs:
            s['speaker'], s['role_source'] = 'teacher', 'track'
        return {'inferred': False, 'source': 'track',
                'note': '领夹轨整轨判为教师（双轨物理先验）'}
    if hint == 'student':
        for s in segs:
            s['speaker'], s['role_source'] = 'student', 'track'
        return {'inferred': False, 'source': 'track',
                'note': '全向轨整轨判为学员（双轨物理先验）'}

    labels = [s['spk'] for s in segs if s.get('spk')]
    if not labels:
        for s in segs:
            s['speaker'], s['role_source'] = 'unknown', 'none'
        return {'inferred': False, 'source': 'none',
                'note': '单轨且未开说话人分离：角色一律 unknown，不按音量或基频瞎猜'}
    weight = {}
    for s in segs:
        if s.get('spk'):
            weight[s['spk']] = weight.get(s['spk'], 0.0) + max(0.0, s['t1'] - s['t0'])
    top = max(weight, key=weight.get)
    for s in segs:
        if not s.get('spk'):
            s['speaker'], s['role_source'] = 'unknown', 'none'
        elif s['spk'] == top:
            s['speaker'], s['role_source'] = 'teacher', 'inferred'
        else:
            s['speaker'], s['role_source'] = 'student', 'inferred'
    return {'inferred': True, 'source': 'diarization',
            'labels': sorted(weight, key=lambda k: -weight[k]),
            'teacher_label': top,
            'note': '按累计说话时长把「%s」判为教师；这是推断，需复核确认' % top}


def union_len(segs):
    iv = sorted((s['t0'], s['t1']) for s in segs if s['t1'] > s['t0'])
    total, cur_s, cur_e = 0.0, None, None
    for a, b in iv:
        if cur_s is None:
            cur_s, cur_e = a, b
        elif a <= cur_e:
            cur_e = max(cur_e, b)
        else:
            total += cur_e - cur_s
            cur_s, cur_e = a, b
    if cur_s is not None:
        total += cur_e - cur_s
    return round(total, 2)


# ---------------- 主流程 ----------------
def transcribe(wav_path, hint='mix', asset_code='', chunk_s=None, on_event=None):
    """把一份 16 kHz 副本转成 segments。返回 dict，形状对齐 cloud._apply_asr 的期望。

    on_event(dict) 用于把进度写进任务日志；不传就静默。
    """
    def emit(**kw):
        if on_event:
            try:
                on_event(kw)
            except Exception:
                pass

    if not os.path.isfile(wav_path):
        raise AsrError('找不到 16 kHz 副本：%s（先跑预处理 audio 步骤）' % wav_path)
    # 上云边界不靠调用方自觉：48k 原档、双声道原音一律在这里挡下
    try:
        with wave.open(wav_path, 'rb') as w:
            sr, ch = w.getframerate(), w.getnchannels()
    except Exception:
        raise AsrError('不是可读的 WAV：%s' % wav_path)
    if sr != TARGET_SR or ch != 1:
        raise AsrError('只允许 16 kHz 单声道副本（当前 %d Hz / %d 声道）：原片与原档不出本机'
                       % (sr, ch))

    prov = provider()
    chunks, dur = plan_chunks(wav_path, chunk_s)
    cdir = os.path.join(os.path.dirname(wav_path), CHUNK_DIR, hint or 'mix')
    size_mb = os.path.getsize(wav_path) / 1024.0 / 1024.0

    segs, warnings, chunk_log, used = [], [], [], 0
    mode = 'chunked'

    # ---- 整段优先：一次请求拿到全文，说话人聚类与句边界都不断 ----
    ok_whole, why_not = whole_allowed(prov, dur, size_mb)
    if ok_whole:
        dst = _whole_copy(wav_path, cdir)
        # 整段转写耗时随音频线性涨：按 1/10 实速估，再兜个 120 s 底
        poll_s = max(config.ASR_TIMEOUT, min(3600.0, 120.0 + dur / 10.0))
        emit(msg='整段提交：%s，%.1fs / %.1fMB（%s / %s，等待上限 %.0fs）'
                 % (os.path.basename(wav_path), dur, size_mb, prov,
                    config.ASR_MODEL or '默认模型', poll_s))
        t_start = time.time()
        payload, err, tries = _call_retry(prov, dst, poll_s=poll_s)
        how = None
        if err is None:
            got, how = (from_dashscope(payload) if prov == 'dashscope'
                        else from_funasr(payload))
        if err is None and got:
            segs = [{'t0': round(s['t0'], 3), 't1': round(s['t1'], 3),
                     'text': s['text'], 'spk': s.get('spk', '')} for s in got]
            used, mode = 1, 'whole'
            chunk_log.append({'chunk': 0, 'mode': 'whole', 't0': 0.0, 't1': dur,
                              'segments': len(got), 'via': how, 'tries': tries,
                              'elapsed_s': round(time.time() - t_start, 2)})
            emit(msg='整段完成：%d 句（%s，第 %d 次请求，%.1fs）'
                     % (len(got), how, tries, time.time() - t_start))
            if how == 'text_only':
                warnings.append('整段返回只有文本、没有时间戳：时码不可用，改用切片重试')
                segs, used, mode = [], 0, 'chunked'
                chunk_log[-1]['error'] = 'text_only'
        else:
            reason = str(err) if err is not None else '整段返回 0 句'
            chunk_log.append({'chunk': 0, 'mode': 'whole', 't0': 0.0, 't1': dur,
                              'error': reason, 'detail': (err.detail if err else {}),
                              'elapsed_s': round(time.time() - t_start, 2)})
            warnings.append('整段提交未成功（%s），退回 %ds 切片重试'
                            % (reason, int(chunk_s or config.ASR_CHUNK_S)))
            emit(msg='整段未成功，退回切片：%s' % reason, level='error')
    elif why_not:
        emit(msg='按 %ds 切片处理（%s）' % (int(chunk_s or config.ASR_CHUNK_S), why_not))

    if not segs:
        emit(msg='开始转写：%s，共 %.1fs，切 %d 片（%s / %s）'
                 % (os.path.basename(wav_path), dur, len(chunks), prov,
                    config.ASR_MODEL or '默认模型'))

    for c in (chunks if mode != 'whole' and not segs else []):
        dst = os.path.join(cdir, 'chunk_%03d.wav' % c['index'])
        t_start = time.time()
        try:
            if not os.path.isfile(dst) or os.path.getsize(dst) < 1024:
                cut_chunk(wav_path, dst, c['t0'], c['dur'])
            payload, err, tries = _call_retry(prov, dst)
            if err is not None:
                raise err
            got, how = (from_dashscope(payload) if prov == 'dashscope' else from_funasr(payload))
            for s in got:
                segs.append({'t0': round(s['t0'] + c['t0'], 3),
                             't1': round(s['t1'] + c['t0'], 3),
                             'text': s['text'], 'spk': s.get('spk', '')})
            used += 1
            chunk_log.append({'chunk': c['index'], 't0': c['t0'], 't1': c['t1'],
                              'segments': len(got), 'via': how, 'tries': tries,
                              'elapsed_s': round(time.time() - t_start, 2)})
            emit(msg='片 %d/%d 完成：%d 句（%s，第 %d 次请求）'
                     % (c['index'] + 1, len(chunks), len(got), how, tries))
            if how == 'text_only':
                warnings.append('片 %d 只有整段文本、无时间戳：时码不可用，已丢弃文本'
                                % c['index'])
        except AsrError as exc:
            chunk_log.append({'chunk': c['index'], 't0': c['t0'], 't1': c['t1'],
                              'error': str(exc), 'detail': exc.detail})
            warnings.append('片 %d（%.0f–%.0fs）失败：%s' % (c['index'], c['t0'], c['t1'], exc))
            emit(msg='片 %d/%d 失败：%s' % (c['index'] + 1, len(chunks), exc), level='error')

    if not segs:
        raise AsrError('整段与 %d 片切片都没有可用转写' % len(chunks),
                       {'chunks': chunk_log, 'warnings': warnings})

    segs.sort(key=lambda s: (s['t0'], s['t1']))
    roles = assign_roles(segs, hint)
    span = union_len(segs)
    coverage = round(span / dur, 4) if dur else 0.0
    if coverage < 0.5:
        warnings.append('转写时码覆盖仅 %.0f%%（%.0fs/%.0fs）：多半是静音段或识别漏句，'
                        '按项目口径这类覆盖不足的转写不得用于计分' % (coverage * 100, span, dur))

    return {
        'segments': [{'t0': s['t0'], 't1': s['t1'], 'speaker': s['speaker'], 'text': s['text']}
                     for s in segs],
        'raw_text': ''.join(s['text'] for s in segs),
        'model_version': '%s/%s' % (prov, config.ASR_MODEL or ('paraformer-v2' if prov == 'dashscope' else 'paraformer')),
        'provider': prov,
        'audio': {'file': os.path.basename(wav_path), 'asset': asset_code,
                  'duration_s': dur, 'hint': hint, 'mode': mode,
                  'chunks': len(chunks) if mode != 'whole' else 1,
                  'chunks_ok': used},
        'roles': roles,
        'coverage': {'span_s': span, 'duration_s': dur, 'ratio': coverage},
        'chunks': chunk_log,
        'warnings': warnings,
        'note': '云端 ASR 结果为候选转写，需复核确认后才用于计分（与音频共享误差源）',
    }
