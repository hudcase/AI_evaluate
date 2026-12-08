#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tools.run_audio_chain — 真实素材的「本地处理 → 上云 → 模型接入 → 计分」全链路

用 培训资源/2 的真实课堂录音（2 h 50 min，48 kHz 立体声 AAC）走一遍正式代码路径：

  ① 上传（流式落盘，原片不转码）
  ② 预处理 probe + audio：ffmpeg 抽 16 kHz 单声道 → 分块 VAD / 自相关 F0 / 长停顿
  ③ 建 asr 云任务 → 点发送 → cloud_asr.transcribe 真发 HTTP（300 s 切片，35 次请求）
  ④ 归一化：字级时码聚句、片内时码 + t0 偏移、角色映射 → Transcript(候选)
  ⑤ 核对通过（候选 → 已核对）
  ⑥ 音频评价，取七项结果与缺测原因

「模型」这一环用 tools/mock_asr.py 顶替：本机没有 GPU、也没有云端 API Key。它返回的是
按 300 s 模板编排的台词（含字级时码与说话人标签），**不是识别结果**——所以凡是依赖
字面的量（净语速、填充词、话轮配对）只能证明通路，不能当评价结论。换真服务只改环境变量：
  ONTO_CLOUD_BASE=http://<funasr-server>:8000  ONTO_CLOUD_KEY=<key>  ONTO_ASR_PROVIDER=funasr

用法：
  python backend/tools/run_audio_chain.py
  python backend/tools/run_audio_chain.py --audio "<某个 m4a>" --title "场次标题"
  --keep  保留上传资产、切片与任务文件，便于回看
"""
import argparse
import json
import os
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(HERE, 'scripts')
BACKEND = os.path.dirname(HERE)
ROOT = os.path.dirname(BACKEND)
sys.path.insert(0, BACKEND)

import config  # noqa: E402

APP_PORT = 8792
MOCK_PORT = 8799
DEFAULT_AUDIO = os.path.join(ROOT, os.pardir, '培训资源', '2', 'AI相关产业及华为转型分享.m4a')


def call(method, path, body=None, port=None, timeout=120):
    import http.client
    conn = http.client.HTTPConnection('127.0.0.1', port or APP_PORT, timeout=timeout)
    data = json.dumps(body, ensure_ascii=False).encode('utf-8') if body is not None else None
    conn.request(method, path, body=data, headers={'Content-Type': 'application/json'})
    r = conn.getresponse()
    raw = r.read()
    conn.close()
    try:
        js = json.loads(raw.decode('utf-8')) if raw else {}
    except Exception:
        js = {'raw': raw[:300].decode('utf-8', 'replace')}
    return r.status, js


def upload(sid, path, filename, port=None):
    """流式上传：边读边发，167 MB 的原片不进内存两遍。"""
    import http.client
    boundary = '----OntoChain%d' % int(time.time() * 1000 % 1000000)
    size = os.path.getsize(path)
    pre = ('--%s\r\nContent-Disposition: form-data; name="auto"\r\n\r\n1\r\n' % boundary).encode()
    head = ('--%s\r\nContent-Disposition: form-data; name="files"; filename="%s"\r\n'
            'Content-Type: audio/mp4\r\n\r\n' % (boundary, filename)).encode('utf-8')
    tail = ('\r\n--%s--\r\n' % boundary).encode()
    conn = http.client.HTTPConnection('127.0.0.1', port or APP_PORT, timeout=1800)
    conn.putrequest('POST', '/api/sessions/%s/assets/upload' % sid)
    conn.putheader('Content-Type', 'multipart/form-data; boundary=%s' % boundary)
    conn.putheader('Content-Length', str(len(pre) + len(head) + size + len(tail)))
    conn.endheaders()
    conn.send(pre)
    conn.send(head)
    with open(path, 'rb') as f:
        while True:
            buf = f.read(1 << 20)
            if not buf:
                break
            conn.send(buf)
    conn.send(tail)
    r = conn.getresponse()
    raw = r.read()
    conn.close()
    return r.status, json.loads(raw.decode('utf-8'))


def wait_health(port, tries=90):
    for _ in range(tries):
        try:
            st, _ = call('GET', '/api/health', port=port, timeout=2)
            if st == 200:
                return True
        except Exception:
            pass
        time.sleep(0.4)
    return False


def free_port(prefer, fallback):
    for p in (prefer, fallback):
        s = socket.socket()
        try:
            s.bind(('127.0.0.1', p))
            return p
        except OSError:
            continue
        finally:
            s.close()
    raise SystemExit('端口 %s / %s 都被占用' % (prefer, fallback))


def step(n, text):
    print('\n[%d] %s' % (n, text))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--db', default='onto_eval')
    ap.add_argument('--audio', default=DEFAULT_AUDIO)
    ap.add_argument('--title', default='AI 相关产业及华为转型分享')
    ap.add_argument('--session', default='', help='复用已有场次（id 或 session_code）')
    ap.add_argument('--reuse-asset', default='', help='复用该场次已有的音频资产（跳过上传）')
    ap.add_argument('--asr', choices=['mock', 'none', 'cloud', 'selfhost'], default='mock',
                    help='mock=用台词顶替模型（只验通路）；none=不接模型，缺测照实呈现；'
                         'cloud=真发 DashScope paraformer-v2（读 ONTO_CLOUD_KEY）；'
                         'selfhost=连自备的 funasr 兼容服务（ONTO_CLOUD_BASE 指向它；'
                         '本包不再内置本机转写引擎）')
    ap.add_argument('--keep', action='store_true')
    a = ap.parse_args()

    global APP_PORT, MOCK_PORT
    APP_PORT = free_port(APP_PORT, 8793)
    MOCK_PORT = free_port(MOCK_PORT, 8798)

    audio = os.path.abspath(a.audio)
    if not os.path.isfile(audio):
        print('找不到音频：%s' % audio)
        return 2
    tpl = os.path.join(SCRIPTS, 'chunk_template.json')
    if not os.path.isfile(tpl):
        print('缺模板 %s：先跑 python backend/tools/scripts/gen_chain_script.py --chunk' % tpl)
        return 2

    env = dict(os.environ)
    env.update({'ONTO_PORT': str(APP_PORT), 'ONTO_MYSQL_DB': a.db,
                # 链路演练固定走云端：本机若把通道切成 local，演练就变成了本机跑，
                # 与「验证云发送器」的目的不符
                'ONTO_CHANNELS_CONF': os.path.join(HERE, 'no-channels.json')})
    mock = None
    if a.asr == 'cloud':
        # 真云：Key 来自环境变量或 conf/cloud.local.json（不打印、不落盘）
        try:
            import config as _cfgmod
            key = (env.get('ONTO_CLOUD_KEY') or _cfgmod.CLOUD_KEY or '').strip()
            base = (env.get('ONTO_CLOUD_BASE') or _cfgmod.CLOUD_BASE
                    or 'https://dashscope.aliyuncs.com')
        except Exception:
            key = (env.get('ONTO_CLOUD_KEY') or '').strip()
            base = env.get('ONTO_CLOUD_BASE') or 'https://dashscope.aliyuncs.com'
        if not key:
            print('缺 Key：设 ONTO_CLOUD_KEY，或写进 conf/cloud.local.json，再跑 --asr cloud')
            return 2
        env.update({'ONTO_CLOUD_BASE': base,
                    'ONTO_ASR_PROVIDER': 'dashscope',
                    'ONTO_ASR_MODEL': env.get('ONTO_ASR_MODEL') or 'paraformer-v2',
                    'ONTO_ASR_SPK': '1',          # speaker_count=2：B6 要角色
                    'ONTO_ASR_WHOLE': env.get('ONTO_ASR_WHOLE') or 'auto',
                    'ONTO_ASR_CHUNK_S': env.get('ONTO_ASR_CHUNK_S') or '300',
                    'ONTO_ASR_TIMEOUT': env.get('ONTO_ASR_TIMEOUT') or '240',
                    'ONTO_ASR_RETRY': env.get('ONTO_ASR_RETRY') or '1'})
        env.pop('ONTO_ASR_FILE_BASE', None) if not env.get('ONTO_ASR_FILE_BASE') else None
    elif a.asr == 'selfhost':
        # 本机自建：契约同 funasr，整段送（分离必须在整段上做，分片聚类簇号会串）
        base = (env.get('ONTO_CLOUD_BASE') or 'http://127.0.0.1:8801').strip()
        ok, _ = call('GET', '/health', port=int(base.rsplit(':', 1)[-1]))
        if not ok:
            print('自建 ASR 没起来（%s/health 不通）：先把 funasr 兼容服务起在 8801，'
                  '或用 ONTO_CLOUD_BASE 指向它' % base)
            return 2
        # 切片送：313 MB 整段进 multipart 会把内存与超时一起顶爆（实测卡死），
        # 而片与片的说话人标签由服务端锚点对齐，所以切片不影响角色一致性。
        env.update({'ONTO_CLOUD_BASE': base, 'ONTO_CLOUD_PROVIDER': 'local-funasr',
                    'ONTO_ASR_PROVIDER': 'funasr', 'ONTO_ASR_MODEL': 'paraformer',
                    'ONTO_ASR_SPK': '1', 'ONTO_ASR_WHOLE': 'never',
                    'ONTO_ASR_CHUNK_S': '300',
                    'ONTO_ASR_TIMEOUT': '300', 'ONTO_ASR_RETRY': '1',
                    'ONTO_CLOUD_KEY': ''})   # 自建无鉴权：别把配置文件里的云 Key 带过去
    elif a.asr == 'mock':
        env.update({'ONTO_CLOUD_BASE': 'http://127.0.0.1:%d' % MOCK_PORT,
                    'ONTO_CLOUD_KEY': 'mock-key', 'ONTO_CLOUD_PROVIDER': 'mock-funasr',
                    'ONTO_ASR_PROVIDER': 'funasr', 'ONTO_ASR_MODEL': 'paraformer',
                    'ONTO_ASR_CHUNK_S': '300', 'ONTO_ASR_RETRY': '1',
                    'ONTO_ASR_TIMEOUT': '120',
                    'ONTO_ASR_WHOLE': 'never',    # 35 片，正是生产上长音频的形态
                    'ONTO_ASR_SPK': '1'})         # 让 mock 的 spk 标签进角色映射
    else:
        # 忠实路径：不造假模型。把云端配置**清空**（shell 里可能残留），
        # 让发送器如实拒绝，界面上看到的就是「未配置」而不是一个假的「已回填」。
        # 必须写成空串而不是 pop：config 在环境变量缺失时会回落到
        # conf/cloud.local.json，一 pop 就把本机配好的 Key 又捡回来了。
        env.update({'ONTO_CLOUD_BASE': '', 'ONTO_CLOUD_KEY': '', 'ONTO_CLOUD_PROVIDER': '',
                    'ONTO_ASR_FILE_BASE': '',
                    'ONTO_CLOUD_CONF': os.path.join(HERE, 'no-cloud.json'),
                    'ONTO_ASR_SPK': '1'})
    app = subprocess.Popen([sys.executable, os.path.join(BACKEND, 'app.py')],
                           env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if mock:
        mock = subprocess.Popen([sys.executable, os.path.join(HERE, 'mock_asr.py'),
                                 '--port', str(MOCK_PORT), '--script', tpl],
                                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

    def stop(proc):
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()

    try:
        if not wait_health(APP_PORT) or (a.asr == 'mock' and not wait_health(MOCK_PORT)):
            print('服务没起来：mock=%s app=%s' % (mock.poll() if mock else 'off', app.poll()))
            print((app.stderr.read() or b'').decode('utf-8', 'replace')[-800:])
            return 1
        print('库 %s｜服务 %d｜模型：%s' % (a.db, APP_PORT,
                                       'mock funasr-server（台词，非识别结果）' if a.asr == 'mock'
                                       else 'DashScope paraformer-v2（真发，说话人二分）'
                                       if a.asr == 'cloud'
                                       else '未接入（云端未配置，结果按缺测呈现）'))

        # ---------- 场次 ----------
        st, js = call('GET', '/api/sessions')
        rows = (js.get('data') or {}).get('rows') or []
        sid = ''
        if a.session:
            sid = next((r['id'] for r in rows if r['id'] == a.session
                        or r.get('session_code') == a.session), '')
        if not sid:
            # 场次号是必填且不托管，按 S-YYYY-NNNN 递增（与 seed 同规则）
            import re as _re
            nums = [int(m.group(1)) for m in
                    (_re.search(r'S-\d{4}-(\d+)$', (r.get('session_code') or '')) for r in rows)
                    if m]
            code = 'S-%s-%04d' % (time.strftime('%Y'), (max(nums) if nums else 0) + 1)
            st, js = call('POST', '/api/entities/Session',
                          {'session_code': code, 'title': a.title,
                           'session_date': time.strftime('%Y-%m-%d'),
                           'start_time': '09:00', 'planned_span_s': 1, 'seat_count': 0,
                           'note': '真实素材链路演练'})
            if st >= 400:
                print('建场次失败：%s' % json.dumps(js, ensure_ascii=False)[:400])
                return 1
            sess = js.get('data') or {}
            sid = sess.get('id')
        else:
            sess = next(r for r in rows if r['id'] == sid)
        print('   场次 %s（%s）' % (sess.get('session_code') or sid, a.title))
        if not sid:
            print('场次 id 为空')
            return 1

        # ---------- ① 上传 ----------
        asset = None
        if a.reuse_asset:
            step(1, '复用已有资产 %s（跳过上传）' % a.reuse_asset)
            st, js = call('GET', '/api/entities/MediaAsset?session_id=%s&limit=50' % sid)
            rows_ = ((js.get('data') or {}).get('rows') or [])
            asset = next((x for x in rows_ if x.get('asset_code') == a.reuse_asset), None)
            if not asset:
                print('   场次里没有资产 %s' % a.reuse_asset)
                return 1
            print('   %s（kind=%s，role=%s，%.1f s）'
                  % (asset.get('asset_code'), asset.get('kind'), asset.get('role'),
                     float(asset.get('duration_s') or 0)))
        else:
            step(1, '上传原始素材（%.0f MB，原片不转码）' % (os.path.getsize(audio) / 1048576.0))
            t0 = time.time()
            st, js = upload(sid, audio, os.path.basename(audio))
            cr = ((js.get('data') or {}).get('created') or [])
            if not cr:
                print('   上传失败：HTTP %s %s' % (st, json.dumps(js, ensure_ascii=False)[:400]))
                return 1
            asset = cr[0]
            print('   %s（kind=%s，%.1f s）｜耗时 %.1f s'
                  % (asset.get('asset_code'), asset.get('kind'),
                     float(asset.get('duration_s') or 0), time.time() - t0))
            # 计划跨度 T 按媒资真实时长回填：A 的开场窗 W=min(0.10T, 300s) 与课程级加权都吃它
            dur = float(asset.get('duration_s') or 0)
            if dur:
                call('PATCH', '/api/entities/Session/%s' % sid,
                     {'planned_span_s': int(round(dur))})
                print('   场次 T 回填为 %d s' % int(round(dur)))

        # ---------- ② 本地处理 ----------
        step(2, '本地处理：probe + audio + vad（16 kHz 单声道副本、VAD、自相关 F0、长停顿）')
        t0 = time.time()
        st, js = call('POST', '/api/sessions/%s/assets/%s/preprocess' % (sid, asset['id']),
                      {'steps': ['probe', 'audio', 'vad']}, timeout=1800)
        print('   HTTP %s｜耗时 %.1f s' % (st, time.time() - t0))
        for s in ((js.get('data') or {}).get('steps') or []):
            print('   %-8s %-4s %s' % (s.get('step'), s.get('state'),
                                      s.get('message') or ''))
        ana_p = os.path.join(config.DERIVED_DIR, asset['asset_code'], 'audio_analysis.json')
        ana = {}
        if os.path.isfile(ana_p):
            with open(ana_p, encoding='utf-8') as f:
                ana = json.load(f)
        m = ana.get('method') or {}
        print('   时长 %.1f s｜有声 %.1f s（%.1f%%）｜噪声底 %.1f dB'
              % (ana.get('duration_s') or 0, ana.get('speech_total_s') or 0,
                 100 * (ana.get('speech_ratio') or 0), ana.get('noise_floor_db') or 0))
        print('   长停顿 %s 次 / %.1f s（最长 %.1f s）｜语音段 %s 个'
              % (ana.get('long_pauses'), ana.get('long_pause_total_s') or 0,
                 ana.get('longest_pause_s') or 0, len(ana.get('speech_segments') or [])))
        print('   F0 中位 %s Hz（P10 %s / P90 %s，浊音 %.1f%%）｜参数集 %s'
              % ((ana.get('f0') or {}).get('ref_hz'), (ana.get('f0') or {}).get('p10_hz'),
                 (ana.get('f0') or {}).get('p90_hz'),
                 100 * ((ana.get('f0') or {}).get('voiced_ratio') or 0),
                 m.get('paramset_version')))

        # ---------- ③ 上云 ----------
        apd = {}
        if a.asr in ('mock', 'cloud', 'selfhost'):
            step(3, '上云：建 asr 任务 → 发送（%s）'
                 % ('切片 300 s，真 HTTP 到 mock funasr-server' if a.asr == 'mock'
                    else '整段优先但 >6600 s 只能切片；每片 getPolicy→临时上传→提交→轮询'
                    if a.asr == 'cloud'
                    else '切片 300 s 送本机 paraformer-zh(int8)，说话人标签跨片用锚点对齐'))
            st, js = call('POST', '/api/cloud/tasks',
                          {'session_id': sid, 'module': 'asr', 'domain': 'audio',
                           'asset_id': asset['id']})
            t = js.get('data') or {}
            tid = t.get('id')
            print('   任务 %s（%s）' % (tid, t.get('state')))
            if not tid:
                print('   建任务失败：%s' % json.dumps(js, ensure_ascii=False)[:400])
                return 1
            t0 = time.time()
            st, js = call('POST', '/api/cloud/tasks/%s/send' % tid, timeout=1800)
            t = js.get('data') or {}
            print('   发送返回 HTTP %s｜状态 %s｜耗时 %.1f s' % (st, t.get('state'), time.time() - t0))
            if t.get('state') != '已回填':
                print('   失败：%s' % (t.get('error') or json.dumps(t, ensure_ascii=False)[:600]))
                return 1
            apd = t.get('applied') or {}
            st, js = call('GET', '/api/cloud/tasks/%s' % tid)
            body = ((js.get('data') or {}).get('result') or {}).get('body') or {}
            aud = body.get('audio') or {}
            chunks = body.get('chunks') or []
            print('   模式 %s｜请求 %s 次（成功 %s）｜model %s'
                  % (aud.get('mode'), len(chunks), aud.get('chunks_ok'), body.get('model_version')))
            if chunks:
                print('   首片 %s–%ss 共 %s 句｜末片 %s–%ss 共 %s 句'
                      % (chunks[0].get('t0'), chunks[0].get('t1'), chunks[0].get('segments'),
                         chunks[-1].get('t0'), chunks[-1].get('t1'), chunks[-1].get('segments')))
            print('   归一化：%s 句｜覆盖 %.1f%%（%.0f/%.0f s）｜角色来源 %s（%s）'
                  % (apd.get('segments'), 100 * ((apd.get('coverage') or {}).get('ratio') or 0),
                     (apd.get('coverage') or {}).get('span_s') or 0,
                     (apd.get('coverage') or {}).get('duration_s') or 0,
                     (apd.get('roles') or {}).get('source'),
                     (apd.get('roles') or {}).get('note') or ''))
            warn = (apd.get('warnings') or [])[:3]
            if warn:
                print('   告警：%s' % '；'.join(warn))
        else:
            step(3, '上云：建 asr 任务 → 发送（未接入模型，如实拒绝，不伪造回填）')
            st, js = call('POST', '/api/cloud/tasks',
                          {'session_id': sid, 'module': 'asr', 'domain': 'audio',
                           'asset_id': asset['id']})
            t = js.get('data') or {}
            tid = t.get('id')
            if not tid:
                print('   未建成任务：HTTP %s｜%s'
                      % (st, json.dumps(js, ensure_ascii=False)[:400]))
            else:
                inputs = (t.get('payload') or {}).get('inputs') or []
                print('   任务 %s｜状态 %s｜载荷已构造（输入 %d 项，只含 16 kHz 副本）'
                      % (tid, t.get('state'), len(inputs)))
                for it in inputs[:4]:
                    arts = it.get('artifacts') or []
                    print('     · %s（role=%s）：%s'
                          % (it.get('asset_code'), it.get('role'),
                             '、'.join('%s %.1f MB' % (x.get('label'), (x.get('bytes') or 0) / 1048576.0)
                                      for x in arts) or '没有可送产物'))
                st, js = call('POST', '/api/cloud/tasks/%s/send' % tid, timeout=120)
                err = js.get('error') or {}
                print('   点发送：HTTP %s｜%s｜%s'
                      % (st, err.get('code') or '-', err.get('message') or
                         json.dumps(js, ensure_ascii=False)[:200]))
                st2, js2 = call('GET', '/api/cloud/tasks/%s' % tid)
                print('   任务状态仍是 %s（不假装成功、也不退回「待上云」）'
                      % ((js2.get('data') or {}).get('state')))
            st, js = call('GET', '/api/sessions/%s/manifest' % sid)
            print('   上云清单（asr 只看两项前置）：')
            for it in ((js.get('data') or {}).get('items') or []):
                if it.get('item') in ('媒资已探测', '16 kHz 单声道副本', '转写'):
                    print('     %-14s %-8s %s' % (it.get('item'), it.get('state'),
                                                  it.get('detail') or it.get('blocked_by') or ''))

        # ---------- ④ 核对 ----------
        if a.asr in ('mock', 'cloud', 'selfhost'):
            step(4, '核对：候选 → 已核对（候选不参与计分）')
            st, js = call('GET', '/api/sessions/%s/transcripts' % sid)
            trs = (js.get('data') or {}).get('rows') or []
            pend = [x for x in trs if x.get('state') == '候选']
            print('   待核对 %d 条（共 %d 条）' % (len(pend), len(trs)))
            for x in pend:
                st, _ = call('POST', '/api/sessions/%s/transcripts/%s/check' % (sid, x['id']),
                             {'state': '已核对', 'note': '链路演练：模板转写，人工核对通过'})
                print('   %s（%s 句）→ 已核对 HTTP %s'
                      % (x.get('asset_code'), x.get('utterances'), st))
        else:
            step(4, '核对：没有转写可核对（转写是 ASR 的产出，模型没接就没有候选）')
            st, js = call('GET', '/api/sessions/%s/transcripts' % sid)
            trs = (js.get('data') or {}).get('rows') or []
            print('   场次内转写 %d 条（该资产 %d 条）｜候选 0 条'
                  % (len(trs), len([x for x in trs if x.get('asset_code') == asset['asset_code']])))

        # ---------- ⑤ 计分 ----------
        step(5, '计算：音频评价')
        st, js = call('POST', '/api/sessions/%s/evaluate' % sid, {'domain': 'audio'},
                      timeout=600)
        ev = js.get('data') or {}
        if st != 200:
            print('   评价失败：%s' % json.dumps(js, ensure_ascii=False)[:500])
            return 1
        comp = ev.get('composite') or {}
        iv = comp.get('interval')
        print('   C_w=%s｜P=%s（上限 100×C_w）｜完整分 %s｜区间 %s｜等级 %s'
              % (comp.get('coverage_c'), comp.get('total_w'),
                 '是' if comp.get('complete') else '否',
                 '[%.1f, %.1f]' % (iv[0], iv[1]) if iv else '—',
                 comp.get('grade') or '无'))
        if comp.get('grade_note'):
            print('   %s' % comp['grade_note'])
        miss = comp.get('missing') or []
        if miss:
            print('   缺测 %d 项：%s' % (len(miss), '、'.join(
                (x.get('code') if isinstance(x, dict) else str(x)) for x in miss)))

        st, js = call('GET', '/api/sessions/%s/results?domain=audio' % sid)
        res = (js.get('data') or {}).get('results') or []
        print('\n   指标  权重   可用性       分数/区间         说明')
        print('   ' + '-' * 88)
        for r in sorted(res, key=lambda x: -float(x.get('weight') or 0)):
            sc, iv = r.get('score'), r.get('interval')
            val = ('%.2f' % sc) if sc is not None else (
                '[%.2f, %.2f]' % (iv[0], iv[1]) if iv else '—')
            note = (r.get('comment') or r.get('note') or '')[:44]
            print('   %-4s %5.2f  %-12s %-18s %s'
                  % (r.get('indicator_code'), float(r.get('weight') or 0),
                     r.get('availability') or '-', val, note))

        # 逐项原话：缺测的要说清「为什么没有、按什么规则不计」，不能只给一个破折号
        print('\n   逐项判断（不补零、不摊权，缺就是缺）')
        for r in sorted(res, key=lambda x: -float(x.get('weight') or 0)):
            print('   %-4s %s' % (r.get('indicator_code'),
                                  (r.get('comment') or r.get('note') or '（无说明）')))

        # 数据来源对照：谁靠本地、谁靠模型、谁只能靠人。这是「接入后能自动出分」的边界。
        DEP = {'A': ('目标/检查点 + ASR 字面 + 人工等级', '仍需人工 U/V'),
               'B1': ('ASR 字数与时码（云端）', '自动'),
               'B2': ('本地自相关 F0 + 人工焦点等级', '仍需人工'),
               'B3': ('纯人工盲听记录', '纯人工'),
               'B4': ('ASR 带填充词字面 + 人工单元等级', '仍需人工'),
               'B5': ('ASR 字面 + 课前登记 + 人工单元等级', '仍需人工'),
               'B6': ('ASR 字面 + 说话人二分', '自动（争议配对需确认）'),
               'C1': ('ASR 关键词候选 + 人工裁定', '仍需人工')}
        print('\n   数据来源与当前可得性')
        print('   %-4s %-6s %-30s %-10s %s'
              % ('指标', '权重', '这一项要什么', '现在', '接入 ASR 后'))
        print('   ' + '-' * 92)
        for r in sorted(res, key=lambda x: -float(x.get('weight') or 0)):
            code = r.get('indicator_code')
            now = '可以' if r.get('score') is not None else '不可以'
            need, after = DEP.get(code, ('-', '-'))
            print('   %-4s %-6.2f %-30s %-10s %s'
                  % (code, float(r.get('weight') or 0), need, now, after))

        # 只给参照、不给分的量单独列：这些是「机器能算到哪一步」的证据
        print('\n   参照量（不计分，按规范只做诊断/复核用）')
        for r in res:
            code = r.get('indicator_code')
            d = r.get('detail')
            if isinstance(d, str):
                try:
                    d = json.loads(d)
                except Exception:
                    d = {}
            auto = (d or {}).get('auto') if isinstance(d, dict) else None
            if not isinstance(auto, dict):
                continue
            if code == 'B2':
                print('   B2  F_ref %s Hz（P10 %s / P90 %s，浊音 %.1f%%，半音跨度 %s）— 焦点等级待人工'
                      % (auto.get('ref_hz'), auto.get('p10_hz'), auto.get('p90_hz'),
                         100 * (auto.get('voiced_ratio') or 0), auto.get('semitone_span')))
            elif code == 'B4':
                print('   B4  妨碍事件 %s 次 / %s 字，D_rep=%s — 只作诊断，f_i 待人工'
                      % (auto.get('J'), auto.get('N'), auto.get('D_rep')))
            elif code == 'B6':
                print('   B6  Q=%s Y=%s（未答 %s）x=%s，候答中位 %s s — 配对争议需人工确认'
                      % (auto.get('Q'), auto.get('Y'), auto.get('M_q'), auto.get('x'),
                         auto.get('median_wait_s')))
        print('\n场次：%s（%s）｜转写 %s｜音频 %s'
              % (sid, a.title,
                 ('%s 句' % apd.get('segments')) if apd else '无（模型未接入，没有候选转写）',
                 asset.get('asset_code')))
    finally:
        stop(mock)
        stop(app)


if __name__ == '__main__':
    sys.exit(main())
