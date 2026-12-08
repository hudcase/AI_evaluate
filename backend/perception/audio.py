#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""perception.audio — 音频解码、VAD、停顿与基频

无 ffmpeg 时的退路：直接读 16 kHz 单声道 WAV（wave 模块 + numpy）。
有 ffmpeg 时任意音视频都能抽成目标格式。

VAD 判据（写进术语表，可复现）：
  20 ms 帧 / 10 ms 步长 → 短时 RMS(dB)；噪声底取第 10 百分位；
  高于噪声底 6 dB 判为语音；短于 0.2 s 的段并入静音，短于 0.3 s 的空隙合并。
基频（B2 辅助）：
  40 ms 窗 / 10 ms 步长，归一化自相关在 70–400 Hz 内取峰；
  峰值 ≥ 0.35 且能量高于阈值 → 有效浊音帧，F_ref 取有效帧中位数。

上列帧长/步长/门限**不再写死**：一律取 conf/ontology/params.json 的 audio 段
（见 loader.REQUIRED_AUDIO）。以前这些常量有两份——一份在参数集里、一份在这里，
参数集那份从没被读过，改参数集对计算毫无影响，G-AU-B1-1「参数集未冻结」也就成了
只校验数据库那一行的空检查。现在只有参数集一份，并在产物里记下用的是哪一版。
"""
import json
import os
import subprocess
import wave

import config

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None

TARGET_SR = 16000
# 兜底默认值：只在参数集不可用时使用（如 tools 里单独跑、或本体文件缺失）。
# 正式链路一律走 _params()，并把这些兜底值视为"参数集失效"的证据写进 method。
_FALLBACK = {
    'vad_frame_ms': 20, 'vad_hop_ms': 10, 'vad_db_over_floor': 6.0,
    'vad_min_speech_s': 0.20, 'vad_min_gap_s': 0.30,
    'f0_frame_ms': 40, 'f0_hop_ms': 10, 'f0_min_hz': 70, 'f0_max_hz': 400,
    'voiced_periodicity_min': 0.35, 'long_pause_tau_s': 1.5,
}


def _params():
    """取参数集的 audio 段。本体不可用时退回 _FALLBACK 并标出来。"""
    try:
        from ontology import loader
        a = loader.get().audio_params()
        if a:
            return dict(_FALLBACK, **a), loader.get().paramset_version, False
    except Exception:
        pass
    return dict(_FALLBACK), None, True


def available():
    return np is not None


def ffmpeg():
    return config.find_ffmpeg()[0]


def extract(src, dst_wav, sr=TARGET_SR, start=None, dur=None):
    """用 ffmpeg 抽取单声道 16 bit PCM。"""
    exe = ffmpeg()
    if not exe:
        if src.lower().endswith('.wav'):
            return dst_wav if os.path.abspath(src) == os.path.abspath(dst_wav) else _copy_wav(src, dst_wav)
        raise RuntimeError('未找到 ffmpeg，无法从 %s 抽取音频' % os.path.splitext(src)[1])
    os.makedirs(os.path.dirname(dst_wav), exist_ok=True)
    cmd = [exe, '-y', '-hide_banner', '-loglevel', 'error']
    if start is not None:
        cmd += ['-ss', str(start)]
    if dur is not None:
        cmd += ['-t', str(dur)]
    cmd += ['-i', src, '-vn', '-ac', '1', '-ar', str(sr), '-acodec', 'pcm_s16le', dst_wav]
    p = subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL)
    if p.returncode != 0:
        # stderr 可能是空的（ffmpeg 起不来时就是空），所以 rc 一定要报出来：
        # rc=2 是参数/输入问题，负数或 0xc0000135 一类是加载失败，排查路径完全不同。
        err = p.stderr.decode('utf-8', 'replace')[:300].strip()
        # 排查 rc=5（Windows 的「拒绝访问」）时最需要知道的是：到底在哪个目录、拿哪个路径跑。
        raise RuntimeError('ffmpeg 抽取音频失败（rc=%s%s）：%s｜cwd=%s｜src=%s｜dst=%s｜exe=%s'
                           % (p.returncode, '，无 stderr' if not err else '', err,
                              os.getcwd(), src, dst_wav, exe))
    return dst_wav


def _copy_wav(src, dst):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    with wave.open(src, 'rb') as w:
        with wave.open(dst, 'wb') as o:
            o.setnchannels(w.getnchannels())
            o.setsampwidth(w.getsampwidth())
            o.setframerate(w.getframerate())
            o.writeframes(w.readframes(w.getnframes()))
    return dst


def read_wav(path):
    with wave.open(path, 'rb') as w:
        sr = w.getframerate()
        ch = w.getnchannels()
        sw = w.getsampwidth()
        raw = w.readframes(w.getnframes())
    if sw != 2:
        raise RuntimeError('仅支持 16 bit PCM wav，当前 %d bit' % (8 * sw))
    data = np.frombuffer(raw, dtype='<i2').astype(np.float32) / 32768.0
    if ch > 1:
        data = data.reshape(-1, ch).mean(axis=1)
    return sr, data


def _frames(x, sr, frame_ms, hop_ms):
    fl = int(sr * frame_ms / 1000)
    hp = int(sr * hop_ms / 1000)
    if len(x) < fl:
        return np.zeros((0, fl), dtype=np.float32)
    n = 1 + (len(x) - fl) // hp
    idx = np.arange(fl)[None, :] + hp * np.arange(n)[:, None]
    return x[idx]


# ---------------- 长音频：分块流式 ----------------
# _frames() 会把整段音频展开成 n×fl 的矩阵。10 ms 步长下，2 小时 50 分就是 100 万帧 ×
# 320 样本（≈1.3 TB），内存直接爆掉——这不是理论值，是把 167 MB 的 .m4a 抽成 16 kHz
# 单声道后必然发生的事。所以长音频走分块：每块只构 120 s 的帧，算完即丢，只留
# 每帧的 dB（100 万帧的 float32 也才 4 MB）和 F0 的抽样帧（≤4000 帧）。
# 分块边界用 carry 补齐：上一块尾部 (frame_len-hop) 个样本接到下一块前面，
# 保证跨块的帧仍是完整帧，帧序号连续。
def _chunk_frames(path, sr, frame_ms, hop_ms, chunk_s=120.0):
    """按块产出 (首帧全局序号, 帧矩阵)。与 _frames() 的切帧方式逐帧一致。"""
    fl = int(sr * frame_ms / 1000)
    hp = int(sr * hop_ms / 1000)
    block = max(int(sr * chunk_s), fl * 4)
    carry = np.zeros(0, dtype=np.float32)
    k0 = 0
    with wave.open(path, 'rb') as w:
        ch, sw = w.getnchannels(), w.getsampwidth()
        if sw != 2:
            raise RuntimeError('仅支持 16 bit PCM wav，当前 %d bit' % (8 * sw))
        while True:
            raw = w.readframes(block)
            if not raw:
                break
            data = np.frombuffer(raw, dtype='<i2').astype(np.float32) / 32768.0
            if ch > 1:
                data = data.reshape(-1, ch).mean(axis=1)
            buf = np.concatenate([carry, data]) if carry.size else data
            if buf.size < fl:
                carry = buf
                continue
            n = 1 + (buf.size - fl) // hp
            idx = np.arange(fl)[None, :] + hp * np.arange(n)[:, None]
            yield k0, buf[idx]
            k0 += n
            carry = buf[n * hp:]
    return


def stream_db(path, sr, frame_ms, hop_ms, chunk_s=120.0):
    """逐帧 dB 序列（全帧，不抽样）。100 万帧也只占 4 MB。"""
    parts = []
    for _, fr in _chunk_frames(path, sr, frame_ms, hop_ms, chunk_s):
        rms = np.sqrt((fr ** 2).mean(axis=1))
        parts.append(20 * np.log10(np.maximum(rms, 1e-8)))
    if not parts:
        return np.zeros(0, dtype=np.float32)
    return np.concatenate(parts)


def _segments_from_db(db, p, frame_ms, hop_ms):
    """与 vad() 后半段完全相同的判据，只是输入换成已算好的 dB 序列。"""
    if db.size == 0:
        return [], 0.0, -60.0
    floor = float(np.percentile(db, 10))
    thr = floor + float(p['vad_db_over_floor'])
    hot = db > thr
    hop_s = hop_ms / 1000.0
    segs = []
    i = 0
    while i < len(hot):
        if hot[i]:
            j = i
            while j + 1 < len(hot) and hot[j + 1]:
                j += 1
            segs.append([i * hop_s, (j + 1) * hop_s + (frame_ms - hop_ms) / 1000.0])
            i = j + 1
        else:
            i += 1
    merged = []
    for s in segs:
        if merged and s[0] - merged[-1][1] < float(p['vad_min_gap_s']):
            merged[-1][1] = s[1]
        else:
            merged.append(s)
    merged = [s for s in merged if s[1] - s[0] >= float(p['vad_min_speech_s'])]
    total = sum(s[1] - s[0] for s in merged)
    return [[round(a, 2), round(b, 2)] for a, b in merged], round(total, 2), round(floor, 2)


def _wav_info(path):
    with wave.open(path, 'rb') as w:
        return w.getnframes(), w.getframerate(), w.getnchannels(), w.getsampwidth()


def f0_stream(path, sr, params=None, max_frames=4000, chunk_s=120.0):
    """自相关基频，抽样帧数与原 f0() 相同（stride = 总帧数 // max_frames）。

    抽样规则一字不差：全局帧号能被 stride 整除的帧才进计算，因此结果与
    一次性 _frames()[::stride] 等价（330 s 的演示音频已逐项对过账）。
    """
    p = dict(_params()[0] if params is None else params)
    frame_ms, hop_ms = float(p['f0_frame_ms']), float(p['f0_hop_ms'])
    fl = int(sr * frame_ms / 1000)
    hp = int(sr * hop_ms / 1000)
    n_total, sr2, _, _ = _wav_info(path)
    if sr2 != sr:
        sr = sr2
    n_frames = 1 + (n_total - fl) // hp if n_total >= fl else 0
    if n_frames <= 0:
        return None
    stride = max(1, n_frames // max_frames)
    picked = []
    for k0, fr in _chunk_frames(path, sr, frame_ms, hop_ms, chunk_s):
        off = (-k0) % stride
        if off < fr.shape[0]:
            picked.append(fr[off::stride])
    if not picked:
        return None
    fr = np.concatenate(picked)
    return _f0_stats(fr, sr, p)


def _f0_stats(fr, sr, p):
    """自相关基频统计（原 f0() 的核心，输入是已抽样的帧矩阵）。"""
    fmin, fmax = float(p['f0_min_hz']), float(p['f0_max_hz'])
    periodicity = float(p['voiced_periodicity_min'])
    fr = fr - fr.mean(axis=1, keepdims=True)
    rms = np.sqrt((fr ** 2).mean(axis=1))
    db = 20 * np.log10(np.maximum(rms, 1e-8))
    floor = float(np.percentile(db, 10))
    thr = floor + float(p['vad_db_over_floor'])
    n = 2 * fr.shape[1]
    spec = np.fft.rfft(fr, n, axis=1)
    ac = np.fft.irfft(spec * np.conjugate(spec), n, axis=1)[:, :fr.shape[1]]
    lag_min = max(1, int(sr / fmax))
    lag_max = min(fr.shape[1] - 1, int(sr / fmin))
    if lag_max <= lag_min:
        return None
    hit = ac[:, lag_min:lag_max + 1]
    peak = np.argmax(hit, axis=1) + lag_min
    conf = hit[np.arange(hit.shape[0]), peak - lag_min] / np.maximum(ac[:, 0], 1e-9)
    voiced = (conf >= periodicity) & (db > thr)
    hz = np.where(voiced, sr / np.maximum(peak, 1), 0.0)
    hz = hz[hz > 0]
    if hz.size == 0:
        return {'voiced_frames': 0, 'total_frames': int(fr.shape[0]),
                'voiced_ratio': 0.0, 'ref_hz': None, 'p10_hz': None, 'p90_hz': None,
                'frame_ms': float(p['f0_frame_ms']), 'hop_ms': float(p['f0_hop_ms'])}
    return {'voiced_frames': int(hz.size), 'total_frames': int(fr.shape[0]),
            'voiced_ratio': round(hz.size / float(fr.shape[0]), 4),
            'ref_hz': round(float(np.median(hz)), 1),
            'p10_hz': round(float(np.percentile(hz, 10)), 1),
            'p90_hz': round(float(np.percentile(hz, 90)), 1),
            'frame_ms': float(p['f0_frame_ms']), 'hop_ms': float(p['f0_hop_ms'])}


def vad(sr, x, params=None):
    p = dict(_params()[0] if params is None else params)
    frame_ms, hop_ms = float(p['vad_frame_ms']), float(p['vad_hop_ms'])
    fr = _frames(x, sr, frame_ms, hop_ms)
    if fr.shape[0] == 0:
        return [], 0.0, -60.0
    rms = np.sqrt((fr ** 2).mean(axis=1))
    db = 20 * np.log10(np.maximum(rms, 1e-8))
    floor = float(np.percentile(db, 10))
    thr = floor + float(p['vad_db_over_floor'])
    hot = db > thr
    hop_s = hop_ms / 1000.0
    segs = []
    i = 0
    while i < len(hot):
        if hot[i]:
            j = i
            while j + 1 < len(hot) and hot[j + 1]:
                j += 1
            segs.append([i * hop_s, (j + 1) * hop_s + (frame_ms - hop_ms) / 1000.0])
            i = j + 1
        else:
            i += 1
    # 短段并入、短隙合并（阈值来自参数集）
    merged = []
    for s in segs:
        if merged and s[0] - merged[-1][1] < float(p['vad_min_gap_s']):
            merged[-1][1] = s[1]
        else:
            merged.append(s)
    merged = [s for s in merged if s[1] - s[0] >= float(p['vad_min_speech_s'])]
    total = sum(s[1] - s[0] for s in merged)
    return [[round(a, 2), round(b, 2)] for a, b in merged], round(total, 2), round(floor, 2)


def f0(sr, x, params=None, max_frames=4000):
    """自相关基频（FFT 加速 + 帧抽样，保证长音频也可算完）。

    返回统计量而不落轨迹：B2 只需要 F_ref 作复核参照，等级仍由人判。
    窗长/步长/频率范围/周期性门限全部来自参数集。
    """
    p = dict(_params()[0] if params is None else params)
    frame_ms, hop_ms = float(p['f0_frame_ms']), float(p['f0_hop_ms'])
    fmin, fmax = float(p['f0_min_hz']), float(p['f0_max_hz'])
    periodicity = float(p['voiced_periodicity_min'])
    fr = _frames(x, sr, frame_ms, hop_ms)
    if fr.shape[0] == 0:
        return None
    stride = max(1, fr.shape[0] // max_frames)
    fr = fr[::stride]
    fr = fr - fr.mean(axis=1, keepdims=True)
    rms = np.sqrt((fr ** 2).mean(axis=1))
    db = 20 * np.log10(np.maximum(rms, 1e-8))
    floor = float(np.percentile(db, 10))
    thr = floor + float(p['vad_db_over_floor'])
    n = 2 * fr.shape[1]
    spec = np.fft.rfft(fr, n, axis=1)
    ac = np.fft.irfft(spec * np.conjugate(spec), n, axis=1)[:, :fr.shape[1]]
    ac = ac / (ac[:, :1] + 1e-9)
    lo = max(1, int(sr / fmax))
    hi = min(fr.shape[1] - 1, int(sr / fmin))
    if hi <= lo:
        return {'voiced_ratio': 0.0, 'ref_hz': None}
    sub = ac[:, lo:hi]
    k = np.argmax(sub, axis=1) + lo
    peak = sub[np.arange(sub.shape[0]), np.argmax(sub, axis=1)]
    ok = (peak >= periodicity) & (db > thr)
    vals = sr / k[ok]
    if len(vals) == 0:
        return {'voiced_ratio': 0.0, 'ref_hz': None}
    ref = float(np.median(vals))
    return {'voiced_frames': int(len(vals)), 'total_frames': int(fr.shape[0]),
            'voiced_ratio': round(len(vals) / max(1, fr.shape[0]), 3),
            'ref_hz': round(ref, 1),
            'p10_hz': round(float(np.percentile(vals, 10)), 1),
            'p90_hz': round(float(np.percentile(vals, 90)), 1),
            'frame_ms': frame_ms, 'hop_ms': hop_ms}


def analyze(wav_path, tau=None):
    """整段声学分析。长音频按块流式处理，不改判据、不改结果。

    以前这里 read_wav 一次性读入并 _frames 全量切帧，330 s 的演示音频没问题，
    但 2 小时 50 分的真实课堂会直接吃满内存（见 _chunk_frames 的注释）。
    现在只保留每帧 dB 与抽样后的 F0 帧，常量内存。
    """
    if not available():
        raise RuntimeError('numpy 不可用，无法做音频分析')
    p, pv, fallback = _params()
    if tau is None:
        tau = float(p['long_pause_tau_s'])
    n_total, sr, _ch, _sw = _wav_info(wav_path)
    dur = n_total / float(sr) if sr else 0.0
    # 短音频一次读完（与旧路径逐字节等价，便于对账）；长音频 120 s 一块
    chunk_s = max(30.0, dur + 1.0) if dur <= 600.0 else 120.0
    db = stream_db(wav_path, sr, float(p['vad_frame_ms']), float(p['vad_hop_ms']), chunk_s)
    segs, speech_total, floor = _segments_from_db(
        db, p, float(p['vad_frame_ms']), float(p['vad_hop_ms']))
    pauses = []
    for a, b in zip(segs, segs[1:]):
        g = b[0] - a[1]
        if g >= tau:
            pauses.append(round(g, 2))
    result = {
        'sample_rate': sr,
        'duration_s': round(dur, 2),
        'speech_segments': segs,
        'speech_total_s': speech_total,
        'speech_ratio': round(speech_total / dur, 4) if dur else 0,
        'noise_floor_db': floor,
        'long_pauses': len(pauses),
        'long_pause_total_s': round(sum(pauses), 2),
        'longest_pause_s': max(pauses) if pauses else 0,
        'f0': f0_stream(wav_path, sr, p, chunk_s=chunk_s),
        'method': {'frame_ms': float(p['vad_frame_ms']), 'hop_ms': float(p['vad_hop_ms']),
                   'db_over_floor': float(p['vad_db_over_floor']),
                   'min_speech_s': float(p['vad_min_speech_s']),
                   'min_gap_s': float(p['vad_min_gap_s']), 'tau_s': tau,
                   'f0_frame_ms': float(p['f0_frame_ms']), 'f0_hop_ms': float(p['f0_hop_ms']),
                   'f0_range_hz': [float(p['f0_min_hz']), float(p['f0_max_hz'])],
                   'paramset_version': pv, 'params_fallback': fallback},
    }
    return result


def write_json(result, path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(result, f, ensure_ascii=False, indent=1)
    return path
