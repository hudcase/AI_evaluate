#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tools.dashscope_check — 不经过主程序，单独验证「云端 ASR 这条路通不通」

按 DashScope 官方 REST 的四个动作逐段打点，任何一段失败都能看出是哪一段：

  ① getPolicy      GET  /api/v1/uploads?action=getPolicy&model=paraformer-v2
  ② 临时上传       POST  {upload_host}（multipart，file 放最后）
  ③ 提交识别       POST  /api/v1/services/audio/asr/transcription（带 oss:// 时要加
                        X-DashScope-OssResourceResolve: enable）
  ④ 轮询 + 取结果   GET  /api/v1/tasks/{id} → transcription_url

用法：
  set ONTO_CLOUD_KEY=sk-xxxx
  python backend/tools/dashscope_check.py                 # 用真实素材前 20 s 试一片
  python backend/tools/dashscope_check.py --wav x.wav --start 600 --dur 30
  python backend/tools/dashscope_check.py --policy-only    # 只验 Key 与凭证，不花钱

它不改库、不建任务、不写派生数据；只证明「Key 有效、能上传、paraformer-v2 能返回句子」。
"""
import argparse
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.path.dirname(HERE)
ROOT = os.path.dirname(BACKEND)
sys.path.insert(0, BACKEND)

DEFAULT_AUDIO = os.path.join(ROOT, os.pardir, '培训资源', '2', 'AI相关产业及华为转型分享.m4a')


def slice_audio(src, start, dur, out_dir):
    import config
    exe = config.find_ffmpeg()[0]
    if not exe:
        raise SystemExit('没找到 ffmpeg，无法切出试听片')
    os.makedirs(out_dir, exist_ok=True)
    dst = os.path.join(out_dir, 'dashscope_probe_%ds_%ds.wav' % (int(start), int(dur)))
    cmd = [exe, '-y', '-hide_banner', '-loglevel', 'error', '-ss', str(start), '-t', str(dur),
           '-i', src, '-vn', '-ac', '1', '-ar', '16000', '-acodec', 'pcm_s16le', dst]
    p = subprocess.run(cmd, capture_output=True)
    if p.returncode != 0 or not os.path.isfile(dst):
        raise SystemExit('切片失败：%s' % p.stderr.decode('utf-8', 'replace')[:300])
    return dst


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--key', default='', help='不填则读 ONTO_CLOUD_KEY')
    ap.add_argument('--base', default='', help='默认 https://dashscope.aliyuncs.com')
    ap.add_argument('--model', default='paraformer-v2')
    ap.add_argument('--wav', default='', help='已有的 16 kHz 单声道 wav；不填就从素材切 20 s')
    ap.add_argument('--start', type=float, default=120.0)
    ap.add_argument('--dur', type=float, default=20.0)
    ap.add_argument('--policy-only', action='store_true', help='只验凭证，不上传不识别')
    ap.add_argument('--spk', action='store_true', help='请求说话人二分（speaker_count=2）')
    a = ap.parse_args()

    if a.key:
        os.environ['ONTO_CLOUD_KEY'] = a.key
    if a.base:
        os.environ['ONTO_CLOUD_BASE'] = a.base
    os.environ.setdefault('ONTO_CLOUD_BASE', 'https://dashscope.aliyuncs.com')
    os.environ['ONTO_ASR_PROVIDER'] = 'dashscope'
    os.environ['ONTO_ASR_MODEL'] = a.model
    os.environ['ONTO_ASR_SPK'] = '1' if a.spk else '0'

    import config
    from services import cloud_asr as ca

    if not config.CLOUD_KEY:
        print('缺 ONTO_CLOUD_KEY：先设置环境变量，或用 --key 传入（不会落盘）')
        return 2
    print('base  %s\nmodel %s\nkey   %s…%s（%d 位）'
          % (config.CLOUD_BASE, config.ASR_MODEL, config.CLOUD_KEY[:6],
             config.CLOUD_KEY[-4:], len(config.CLOUD_KEY)))

    # ---- ① 凭证 ----
    t0 = time.time()
    try:
        d = ca._dashscope_policy()
    except ca.AsrError as exc:
        print('\n[1] getPolicy 失败：%s\n    %s' % (exc, json.dumps(exc.detail, ensure_ascii=False)[:500]))
        return 1
    print('\n[1] getPolicy ok（%.2fs）｜上传到 %s｜凭证有效期 %ss｜单片上限 %s MB'
          % (time.time() - t0, d.get('upload_host'), d.get('expire_in_seconds'),
             d.get('max_file_size_mb')))
    print('    upload_dir %s' % d.get('upload_dir'))
    if a.policy_only:
        print('\n只验凭证：Key 有效、能取到临时上传策略。')
        return 0

    # ---- ② 上传 ----
    wav = a.wav or slice_audio(os.path.abspath(os.path.join(ROOT, DEFAULT_AUDIO)),
                               a.start, a.dur, os.path.join(config.LOG_DIR, 'probe'))
    size_mb = os.path.getsize(wav) / 1048576.0
    print('\n[2] 上传 %s（%.1f MB，%.1f s）'
          % (os.path.basename(wav), size_mb, ca.wav_duration(wav) or 0))
    t0 = time.time()
    try:
        url = ca._dashscope_upload(wav)
    except ca.AsrError as exc:
        print('    失败：%s\n    %s' % (exc, json.dumps(exc.detail, ensure_ascii=False)[:500]))
        return 1
    print('    ok（%.2fs）｜%s' % (time.time() - t0, url))

    # ---- ③ 提交 + ④ 轮询 ----
    print('\n[3] 提交识别（oss:// 带 X-DashScope-OssResourceResolve: enable）')
    t0 = time.time()
    try:
        body = ca.call_dashscope(wav, poll_s=300, file_url=url)
    except ca.AsrError as exc:
        print('    失败：%s\n    %s' % (exc, json.dumps(exc.detail, ensure_ascii=False)[:800]))
        return 1
    dt = time.time() - t0
    print('    ok（%.1fs）' % dt)

    segs, how = ca.from_dashscope(body)
    print('\n[4] 解析：%s｜%d 句｜音频 %.1f s'
          % (how, len(segs), ca.wav_duration(wav) or 0))
    for s in segs[:6]:
        print('    %7.2f–%7.2f  %s%s'
              % (s['t0'], s['t1'], ('[%s] ' % s['spk']) if s.get('spk') else '', s['text'][:60]))
    if len(segs) > 6:
        print('    …（共 %d 句）' % len(segs))
    txt = ''.join(x['text'] for x in segs)
    han = sum(1 for ch in txt if '\u4e00' <= ch <= '\u9fff')
    dur = ca.wav_duration(wav) or 0
    print('\n    汉字 %d 个｜净语速 %.1f 字/分｜预估费用 ¥%.4f（按 %.0f 元/秒）'
          % (han, (60.0 * han / dur) if dur else 0, dur * 0.00008, 0.00008))
    print('    回包键：%s' % ', '.join(sorted(body.keys())))
    return 0


if __name__ == '__main__':
    sys.exit(main())
