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
FRAME_MS = 20
HOP_MS = 10
SPEECH_DB_OVER_FLOOR = 6.0
MIN_SPEECH_S = 0.20
MIN_GAP_S = 0.30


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
    p = subprocess.run(cmd, capture_output=True)
    if p.returncode != 0:
        raise RuntimeError('ffmpeg 抽取音频失败：%s' % p.stderr.decode('utf-8', 'replace')[:300])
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


def _frames(x, sr, frame_ms=FRAME_MS, hop_ms=HOP_MS):
    fl = int(sr * frame_ms / 1000)
    hp = int(sr * hop_ms / 1000)
    if len(x) < fl:
        return np.zeros((0, fl), dtype=np.float32)
    n = 1 + (len(x) - fl) // hp
    idx = np.arange(fl)[None, :] + hp * np.arange(n)[:, None]
    return x[idx]


def vad(sr, x):
    fr = _frames(x, sr)
    if fr.shape[0] == 0:
        return [], 0.0, -60.0
    rms = np.sqrt((fr ** 2).mean(axis=1))
    db = 20 * np.log10(np.maximum(rms, 1e-8))
    floor = float(np.percentile(db, 10))
    thr = floor + SPEECH_DB_OVER_FLOOR
    hot = db > thr
    hop_s = HOP_MS / 1000.0
    segs = []
    i = 0
    while i < len(hot):
        if hot[i]:
            j = i
            while j + 1 < len(hot) and hot[j + 1]:
                j += 1
            segs.append([i * hop_s, (j + 1) * hop_s + (FRAME_MS - HOP_MS) / 1000.0])
            i = j + 1
        else:
            i += 1
    # 短段并入、短隙合并
    merged = []
    for s in segs:
        if merged and s[0] - merged[-1][1] < MIN_GAP_S:
            merged[-1][1] = s[1]
        else:
            merged.append(s)
    merged = [s for s in merged if s[1] - s[0] >= MIN_SPEECH_S]
    total = sum(s[1] - s[0] for s in merged)
    return [[round(a, 2), round(b, 2)] for a, b in merged], round(total, 2), round(floor, 2)


def f0(sr, x, fmin=70.0, fmax=400.0, periodicity=0.35, max_frames=4000):
    """自相关基频（FFT 加速 + 帧抽样，保证长音频也可算完）。

    返回统计量而不落轨迹：B2 只需要 F_ref 作复核参照，等级仍由人判。
    """
    frame_ms = 40
    hop_ms = 10
    fr = _frames(x, sr, frame_ms, hop_ms)
    if fr.shape[0] == 0:
        return None
    stride = max(1, fr.shape[0] // max_frames)
    fr = fr[::stride]
    fr = fr - fr.mean(axis=1, keepdims=True)
    rms = np.sqrt((fr ** 2).mean(axis=1))
    db = 20 * np.log10(np.maximum(rms, 1e-8))
    floor = float(np.percentile(db, 10))
    thr = floor + SPEECH_DB_OVER_FLOOR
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
            'p90_hz': round(float(np.percentile(vals, 90)), 1)}


def analyze(wav_path, tau=1.5):
    if not available():
        raise RuntimeError('numpy 不可用，无法做音频分析')
    sr, x = read_wav(wav_path)
    dur = len(x) / float(sr)
    segs, speech_total, floor = vad(sr, x)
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
        'f0': f0(sr, x),
        'method': {'frame_ms': FRAME_MS, 'hop_ms': HOP_MS, 'db_over_floor': SPEECH_DB_OVER_FLOOR,
                   'min_speech_s': MIN_SPEECH_S, 'min_gap_s': MIN_GAP_S, 'tau_s': tau},
    }
    return result


def write_json(result, path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(result, f, ensure_ascii=False, indent=1)
    return path
