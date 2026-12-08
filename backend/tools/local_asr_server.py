#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tools.local_asr_server — 本机自建的 funasr 兼容 ASR 服务（CPU，无 GPU）

为什么有它：评审现场没有 GPU、也没有云端 Key，但「转写 → B1/B6」这条链必须能真跑。
它不是 mock_asr：文本是 Paraformer 真识别结果，时码来自 token 级时间戳，师生角色来自
说话人分离。它对外的接口与 funasr-server 一致（POST /v1/audio/transcriptions，multipart，
verbose_json），所以 services/cloud_asr.py 的 funasr 分支一行不改就能接——它认契约，不认厂商。

组成（全部 onnx，CPU）：
  paraformer-zh int8      语音识别，输出 token + 起始时间（≈40× 实时）
  CT-transformer          加标点。**必须有**：B6 的问句判定靠「？」，没标点等于把 Q 判成 0
  pyannote-3.0 分割       + CAM++ 说话人嵌入 + FastClustering(num_clusters=2) 做二分

分窗与分离的分工：识别按 240 s 分窗（内存可控、可打进度），**分离在整段上做一次**——
每窗各自聚类会得到互不相干的簇号，跨窗一拼师生就串了（docs/09 §3.1 说过同一件事）。

用法（先 pip install --target <dir> sherpa-onnx onnxruntime numpy，模型见 --models）：
  python backend/tools/local_asr_server.py --port 8801 --models D:/tmp/asr-models
  curl -F file=@x.wav -F spk=true http://127.0.0.1:8801/v1/audio/transcriptions
"""
import argparse
import json
import os
import re
import sys
import tempfile
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import numpy as np
    import sherpa_onnx as so
except ImportError as exc:  # pragma: no cover
    print('缺依赖：%s\n先 pip install --target <dir> sherpa-onnx onnxruntime numpy，'
          '并把该目录加进 PYTHONPATH' % exc)
    raise SystemExit(2)

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.path.dirname(HERE)

HAN = re.compile(r'[\u4e00-\u9fffA-Za-z0-9]')
SENT_END = '。？！?!…'
CLAUSE_END = '，,、；;：:'
WIN_S = 240.0          # 识别分窗
SPK_THRESHOLD = 0.5    # 片内聚类阈值（num_clusters=-1 时用）
ANCHOR_THRESHOLD = 0.55  # 与历史锚点的余弦相似度，够像就沿用标签
LONG_CLAUSE = 40       # 没有句末标点时，超过这么多字在逗号处切开，避免整段一句

MODEL = {
    'para': 'sherpa-onnx-paraformer-zh-2023-09-14/model.int8.onnx',
    'tokens': 'sherpa-onnx-paraformer-zh-2023-09-14/tokens.txt',
    'punct': 'sherpa-onnx-punct-ct-transformer-zh-en-vocab272727-2024-04-12/model.onnx',
    'seg': 'sherpa-onnx-pyannote-segmentation-3-0/model.onnx',
    'emb': '3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx',
}

_rec = None
_pun = None
_dia = None
_emb = None
ANCHORS = []          # [(label, 归一化嵌入)]，跨片复用的说话人锚点
_info = {'calls': 0, 'audio_s': 0.0, 'asr_s': 0.0, 'dia_s': 0.0}


def _path(kind):
    return os.path.join(MODELS_DIR, MODEL[kind])


def recognizer():
    global _rec
    if _rec is None:
        _rec = so.OfflineRecognizer.from_paraformer(
            paraformer=_path('para'), tokens=_path('tokens'),
            num_threads=NUM_THREADS, sample_rate=16000, feature_dim=80,
            decoding_method='greedy_search', debug=False)
    return _rec


def punctuator():
    global _pun
    if _pun is None:
        _pun = so.OfflinePunctuation(so.OfflinePunctuationConfig(
            model=so.OfflinePunctuationModelConfig(
                ct_transformer=_path('punct'), num_threads=max(2, NUM_THREADS // 2), debug=False)))
    return _pun


def diarizer():
    global _dia
    if _dia is None:
        # 不用固定 num_clusters=2：一片 300 s 里经常只有一个人说话，硬聚成 2 簇会把
        # 同一个人劈成两个「说话人」，后面按累计时长判教师就会判反。用阈值聚类，
        # 簇号再由锚点映射到全局标签（见 _map_speakers）。
        cfg = so.OfflineSpeakerDiarizationConfig(
            segmentation=so.OfflineSpeakerSegmentationModelConfig(
                pyannote=so.OfflineSpeakerSegmentationPyannoteModelConfig(model=_path('seg')),
                num_threads=max(2, NUM_THREADS // 2)),
            embedding=so.SpeakerEmbeddingExtractorConfig(
                model=_path('emb'), num_threads=max(2, NUM_THREADS // 2)),
            clustering=so.FastClusteringConfig(num_clusters=-1, threshold=SPK_THRESHOLD),
            min_duration_on=0.3, min_duration_off=0.5)
        _dia = so.OfflineSpeakerDiarization(cfg)
    return _dia


def embedder():
    global _emb
    if _emb is None:
        _emb = so.SpeakerEmbeddingExtractor(so.SpeakerEmbeddingExtractorConfig(
            model=_path('emb'), num_threads=max(2, NUM_THREADS // 2)))
    return _emb


def _embed(audio):
    ex = embedder()
    st = ex.create_stream()
    st.accept_waveform(16000, audio)
    st.input_finished()
    v = np.asarray(ex.compute(st), dtype=np.float32)
    n = float(np.linalg.norm(v))
    return v / n if n else v


def _map_speakers(dl, audio, reset=False):
    """片内簇号 → 全局标签。片与片之间靠锚点对齐，否则跨片的 spk0 根本不是同一个人。

    每片的分割/聚类只给出「这一片里有几个声纹簇」，簇号是片内编号；把每个簇的平均
    嵌入跟历史锚点比余弦，够像就沿用旧标签，不像才开新标签。片首（chunk_000）清空锚点。
    """
    global ANCHORS
    if reset:
        ANCHORS = []
    groups = {}
    for d in dl:
        a = int(max(0.0, d.start) * 16000)
        b = int(min(len(audio) / 16000.0, d.end) * 16000)
        if b - a < int(0.4 * 16000):
            continue
        groups.setdefault(d.speaker, []).append(_embed(audio[a:b]))
    label_of = {}
    for cid, embs in groups.items():
        mean = np.mean(np.asarray(embs), axis=0)
        mean /= (np.linalg.norm(mean) or 1.0)
        best, best_s = None, -1.0
        for lab, anc in ANCHORS:
            s = float(np.dot(mean, anc))
            if s > best_s:
                best, best_s = lab, s
        if best is not None and best_s >= ANCHOR_THRESHOLD:
            label_of[cid] = best
        else:
            lab = 'spk%d' % len(ANCHORS)
            ANCHORS.append((lab, mean))
            label_of[cid] = lab
    return {int(d.speaker): label_of.get(d.speaker, '') for d in dl}



def read_wav(path):
    """只吃 16 kHz 单声道 16 bit（上游 cut_chunk 已经保证）。返回 (采样率, 帧数)。"""
    with wave.open(path, 'rb') as w:
        if w.getnchannels() != 1 or w.getsampwidth() != 2:
            raise ValueError('只支持 16 kHz 单声道 16 bit PCM：channels=%d width=%d'
                             % (w.getnchannels(), w.getsampwidth()))
        return w.getframerate(), w.getnframes()


def _slice(path, sr, t0, dur):
    with wave.open(path, 'rb') as w:
        start = int(t0 * sr)
        w.setpos(min(start, w.getnframes()))
        raw = w.readframes(int(dur * sr))
    a = np.frombuffer(raw, dtype='<i2').astype(np.float32) / 32768.0
    return a


def _tokens_with_time(result, offset):
    """token + 绝对起始时间。sherpa 只给每个 token 的起点，终点按「下一个 token 的起点」算，
    最后一个 token 用中位时长兜底——比统一 0.3 s 更贴近真实语速。"""
    toks = list(result.tokens or [])
    ts = [float(x) + offset for x in (result.timestamps or [])]
    if not toks or not ts:
        return []
    n = min(len(toks), len(ts))
    toks, ts = toks[:n], ts[:n]
    durs = [max(0.08, min(1.2, ts[i + 1] - ts[i])) for i in range(n - 1)]
    med = sorted(durs)[len(durs) // 2] if durs else 0.3
    durs.append(med)
    return [(toks[i], ts[i], ts[i] + durs[i]) for i in range(n)]


def _sentences(punct_text, tokens):
    """标点串按字对齐 token 时码，遇句末标点收句；窗口末尾没说完的带出去接着拼。"""
    out, buf, idx = [], [], 0
    for ch in punct_text:
        if HAN.match(ch):
            if idx < len(tokens):
                tk, a, b = tokens[idx]
                buf.append((ch, a, b))
            idx += 1
        else:
            buf.append((ch, None, None))
            if ch in SENT_END:
                out.append(buf)
                buf = []
            elif ch in CLAUSE_END and len(buf) >= LONG_CLAUSE:
                out.append(buf)
                buf = []
    return out, buf


def _flush(buf):
    txt = ''.join(c for c, _, _ in buf).strip()
    ts = [(a, b) for _, a, b in buf if a is not None]
    if not txt or not ts:
        return None
    return {'t0': round(ts[0][0], 3), 't1': round(ts[-1][1], 3), 'text': txt}


def transcribe(path, want_spk=True, log=print, reset_anchors=False):
    """整段：分窗识别 + 说话人分离。返回 (segments, text, meta)。"""
    sr, n = read_wav(path)
    dur = n / float(sr)
    rec, pun = recognizer(), punctuator()
    segs, carry = [], []
    t_start = time.time()
    t = 0.0
    i = 0
    while t < dur - 0.01:
        audio = _slice(path, sr, t, min(WIN_S, dur - t))
        s = rec.create_stream()
        s.accept_waveform(sr, audio)
        rec.decode_stream(s)
        r = s.result
        i += 1
        if r.text:
            ptxt = pun.add_punctuation(r.text) if pun else r.text
            got, carry = _sentences(ptxt, _tokens_with_time(r, t))
            segs.extend([x for x in (_flush(b) for b in got) if x])
        if dur > WIN_S * 1.5:
            log('  窗 %d：%.0f–%.0fs｜%s 字' % (i, t, min(dur, t + WIN_S), len(r.text or '')))
        t += WIN_S
    if carry:
        one = _flush(carry)
        if one:
            segs.append(one)
    asr_s = time.time() - t_start

    spk_info = {'source': 'none', 'note': '未请求说话人分离'}
    if want_spk and segs:
        t1 = time.time()
        try:
            # 这一片（或整段）的音频只读一次：分离与嵌入都用它
            audio_all = _slice(path, sr, 0, dur)
            dl = list(diarizer().process(audio_all).sort_by_start_time())
            lab = _map_speakers(dl, audio_all, reset=reset_anchors)
            log('  分离：%d 段（%.1fs，锚点 %d 个）' % (len(dl), time.time() - t1, len(ANCHORS)))
            for g in segs:
                best, best_ov = '', 0.0
                for d in dl:
                    ov = max(0.0, min(g['t1'], d.end) - max(g['t0'], d.start))
                    if ov > best_ov:
                        best, best_ov = lab.get(int(d.speaker), ''), ov
                g['spk'] = best
            spk_info = {'source': 'diarization', 'segments': len(dl),
                        'anchors': len(ANCHORS),
                        'elapsed_s': round(time.time() - t1, 1),
                        'note': 'pyannote 分割 + CAM++ 嵌入 + 阈值聚类，片间用锚点对齐标签'}
        except Exception as exc:  # 分离失败不该毁掉转写
            for g in segs:
                g['spk'] = ''
            spk_info = {'source': 'failed', 'note': '说话人分离失败：%s' % exc}

    _info['calls'] += 1
    _info['audio_s'] += dur
    _info['asr_s'] += asr_s
    for g in segs:
        g.setdefault('spk', '')
    log('  识别 %.1fs（%.1f× 实时）｜%d 句｜总耗时 %.1fs'
        % (asr_s, (dur / asr_s if asr_s else 0), len(segs), time.time() - t_start))
    return segs, ''.join(g['text'] for g in segs), dict(spk_info, dur=dur)


# ---------------- HTTP（funasr 兼容） ----------------
def _boundary(ctype):
    m = re.search(r'boundary=([^;]+)', ctype or '')
    return m.group(1).strip('"').encode() if m else b''


def _parse_form(body, ctype):
    """返回 (文件字节, 文件名, 其他字段 dict)。够用就好，不引 cgi/multipart 库。"""
    b = _boundary(ctype)
    if not b:
        return b'', '', {}
    data, name, fields = b'', '', {}
    for part in body.split(b'--' + b):
        head_end = part.find(b'\r\n\r\n')
        if head_end < 0:
            continue
        head = part[:head_end].decode('utf-8', 'replace')
        payload = part[head_end + 4:]
        if payload.endswith(b'\r\n'):
            payload = payload[:-2]
        nm = re.search(r'name="([^"]*)"', head)
        fn = re.search(r'filename="([^"]*)"', head)
        if fn:
            data, name = payload, fn.group(1)
        elif nm:
            fields[nm.group(1)] = payload.decode('utf-8', 'replace')
    return data, name, fields


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, obj):
        raw = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path.startswith('/health'):
            return self._send(200, {'ok': True, 'service': 'local-asr', 'impl': 'sherpa-onnx',
                                    'models': MODEL, 'threads': NUM_THREADS,
                                    'stats': _info})
        return self._send(404, {'ok': False, 'error': 'not found'})

    def do_POST(self):
        if not self.path.startswith('/v1/audio/transcriptions'):
            return self._send(404, {'ok': False, 'error': 'not found'})
        n = int(self.headers.get('Content-Length') or 0)
        body = self.rfile.read(n) if n else b''
        data, name, fields = _parse_form(body, self.headers.get('Content-Type'))
        if not data:
            return self._send(400, {'ok': False, 'error': '没有 file 字段'})
        want_spk = (fields.get('spk', 'false').lower() in ('1', 'true', 'yes'))
        tmp = tempfile.NamedTemporaryFile(suffix='.wav', delete=False)
        tmp.write(data)
        tmp.close()
        t0 = time.time()
        try:
            print('[req] %s（%.1f MB）spk=%s' % (name or 'upload.wav',
                                                len(data) / 1048576.0, want_spk), flush=True)
            reset = (name or '').lower() in ('whole.wav', '') or 'chunk_000' in (name or '').lower()
            segs, text, meta = transcribe(tmp.name, want_spk, reset_anchors=reset)
        except Exception as exc:
            print('[err] %s' % exc, flush=True)
            return self._send(500, {'ok': False, 'error': '%s: %s' % (type(exc).__name__, exc)})
        finally:
            try:
                os.unlink(tmp.name)
            except OSError:
                pass
        return self._send(200, {
            'text': text,
            'segments': [{'start': g['t0'], 'end': g['t1'], 'text': g['text'],
                          'speaker': g.get('spk', '')} for g in segs],
            'model': 'paraformer-zh(int8)+ct-punc+campplus',
            'audio': dict(meta, elapsed_s=round(time.time() - t0, 1)),
        })


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--port', type=int, default=8801)
    ap.add_argument('--models', default=os.environ.get('ONTO_LOCAL_ASR_MODELS') or '')
    ap.add_argument('--threads', type=int, default=8)
    ap.add_argument('--host', default='127.0.0.1')
    ap.add_argument('--warm', action='store_true', help='启动时就把模型加载好，避免首请求慢')
    ap.add_argument('--spk-threshold', type=float, default=0.5, help='片内聚类阈值')
    ap.add_argument('--anchor-threshold', type=float, default=0.55, help='跨片锚点余弦阈值')
    a = ap.parse_args()
    global MODELS_DIR, NUM_THREADS, SPK_THRESHOLD, ANCHOR_THRESHOLD
    MODELS_DIR = a.models or ''
    NUM_THREADS = a.threads
    SPK_THRESHOLD = a.spk_threshold
    ANCHOR_THRESHOLD = a.anchor_threshold
    if not MODELS_DIR or not os.path.isdir(MODELS_DIR):
        print('缺 --models（模型根目录），需要这些文件：')
        for k, v in MODEL.items():
            print('  %-7s %s' % (k, v))
        return 2
    missing = [v for v in MODEL.values() if not os.path.isfile(os.path.join(MODELS_DIR, v))]
    if missing:
        print('模型不全，缺：\n  ' + '\n  '.join(missing))
        return 2
    print('模型目录 %s｜线程 %d' % (MODELS_DIR, NUM_THREADS))
    if a.warm:
        t0 = time.time()
        recognizer()
        punctuator()
        print('预热完成 %.1fs' % (time.time() - t0))
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    print('local-asr 监听 http://%s:%d（POST /v1/audio/transcriptions）' % (a.host, a.port))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == '__main__':
    sys.exit(main())
