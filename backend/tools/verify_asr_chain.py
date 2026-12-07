#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tools.verify_asr_chain — 端到端验证「音频上云 → Paraformer → 候选转写」链路

做的事：起一个假 funasr-server（tools/mock_asr.py）+ 一个隔离库上的服务，
造 10 秒 wav、按「领夹轨」命名上传、跑预处理、建 asr 任务、点发送，
然后断言四件事：

  1. 任务状态走到「已回填」，且生成的是**候选**转写（不是正式转写）；
  2. 切片时码偏移正确：10 s / 4 s 一片 → 3 片，最后一片的句子 t0 必须 ≥ 8；
  3. 角色来源是 track（文件名含「领夹」→ 整轨判教师），不是 diarization 推断；
  4. 转写挂到了**上传的那个资产**上，没有挂错到同场次的其它资产。

三种发送模式（--mode），覆盖发送器的三条分支：

  chunk           默认，一律切片（ONTO_ASR_WHOLE=never）
  whole           整段一次送（ONTO_ASR_WHOLE=always），断言不再有切片偏移
  whole-fallback  mock 让整段失败，断言自动退回切片且两条尝试都留在 chunks 里

它验证的是发送器与归一化逻辑，不是 Paraformer 的识别精度——精度只能在真实服务上测。

用法：
  set ONTO_MYSQL_DB=onto_smoke
  python backend/tools/verify_asr_chain.py --mode chunk
  python backend/tools/verify_asr_chain.py --mode whole
  python backend/tools/verify_asr_chain.py --mode whole-fallback

  --db 指定库（默认 onto_smoke）；--keep 保留中间产物便于排查。
"""
import argparse
import array
import json
import math
import os
import shutil
import subprocess
import sys
import time
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.path.dirname(HERE)
ROOT = os.path.dirname(BACKEND)
sys.path.insert(0, BACKEND)

import config  # noqa: E402

APP_PORT = 8791
MOCK_PORT = 8799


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


def upload(sid, path, filename):
    """手拼 multipart，和前端上传走同一个接口。"""
    import http.client
    boundary = '----OntoVerify%d' % int(time.time() * 1000 % 1000000)
    with open(path, 'rb') as f:
        content = f.read()
    pre = ('--%s\r\nContent-Disposition: form-data; name="auto"\r\n\r\n1\r\n' % boundary).encode()
    head = ('--%s\r\nContent-Disposition: form-data; name="files"; filename="%s"\r\n'
            'Content-Type: audio/wav\r\n\r\n' % (boundary, filename)).encode('utf-8')
    body = pre + head + content + ('\r\n--%s--\r\n' % boundary).encode()
    conn = http.client.HTTPConnection('127.0.0.1', APP_PORT, timeout=300)
    conn.request('POST', '/api/sessions/%s/assets/upload' % sid, body=body,
                 headers={'Content-Type': 'multipart/form-data; boundary=%s' % boundary})
    r = conn.getresponse()
    raw = r.read()
    conn.close()
    return r.status, json.loads(raw.decode('utf-8'))


def make_wav(path, seconds=10.0, sr=16000):
    """每秒 0.7 s 有声、0.3 s 静音：给 VAD 留出真实结构，别造一条纯音。"""
    n = int(sr * seconds)
    buf = array.array('h', (int(0.3 * 12000 * math.sin(2 * math.pi * 220 * (i / sr)))
                            if (i / sr) % 1.0 < 0.7 else 0 for i in range(n)))
    with wave.open(path, 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(buf.tobytes())
    return path


def wait_health(port, tries=90):
    last = None
    for _ in range(tries):
        try:
            st, js = call('GET', '/api/health', port=port, timeout=2)
            if st == 200:
                return True
            last = 'HTTP %s' % st
        except Exception as exc:
            last = repr(exc)
        time.sleep(0.4)
    print('  health 未通（port=%d，最后一次：%s）' % (port, last))
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--db', default='onto_smoke')
    ap.add_argument('--fmt', choices=('timestamp', 'segments'), default='timestamp',
                    help='timestamp 走字级时间戳聚句分支；segments 走直通分支')
    ap.add_argument('--mode', choices=('chunk', 'whole', 'whole-fallback'), default='chunk',
                    help='chunk=一律切片；whole=整段优先；whole-fallback=整段失败后退回切片')
    ap.add_argument('--keep', action='store_true')
    a = ap.parse_args()

    if config.MYSQL_DB == 'onto_eval':
        print('拒绝在演示库 onto_eval 上验证（会写入候选转写）。用 --db onto_smoke。')
        return 2

    tmp = os.path.join(config.DATA_DIR, 'tmp_verify_asr')
    os.makedirs(tmp, exist_ok=True)
    wav = make_wav(os.path.join(tmp, '领夹-track0.wav'))
    print('① 造音频：%s（%.1f KB，10 s）；发送模式=%s，返回格式=%s'
          % (os.path.basename(wav), os.path.getsize(wav) / 1024.0, a.mode, a.fmt))

    env = dict(os.environ)
    env.update({'ONTO_PORT': str(APP_PORT), 'ONTO_MYSQL_DB': a.db,
                'ONTO_CLOUD_BASE': 'http://127.0.0.1:%d' % MOCK_PORT,
                'ONTO_CLOUD_KEY': 'mock-key', 'ONTO_CLOUD_PROVIDER': 'mock-funasr',
                'ONTO_ASR_PROVIDER': 'funasr', 'ONTO_ASR_MODEL': 'paraformer',
                'ONTO_ASR_CHUNK_S': '4', 'ONTO_ASR_RETRY': '1', 'ONTO_ASR_TIMEOUT': '30',
                # 自建 funasr 默认只切片；测整段必须显式 always
                'ONTO_ASR_WHOLE': 'always' if a.mode != 'chunk' else 'never'})
    mock_cmd = [sys.executable, os.path.join(HERE, 'mock_asr.py'),
                '--port', str(MOCK_PORT), '--fmt', a.fmt]
    if a.mode == 'whole-fallback':
        mock_cmd.append('--fail-whole')
    mock = subprocess.Popen(mock_cmd, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    app = subprocess.Popen([sys.executable, os.path.join(BACKEND, 'app.py')],
                           env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    fails = []

    def check(cond, msg):
        print(('  OK   ' if cond else '  FAIL ') + msg)
        if not cond:
            fails.append(msg)

    sid = tid = asset_id = asset_code = None
    try:
        if not wait_health(MOCK_PORT) or not wait_health(APP_PORT):
            print('服务没起来：mock=%s app=%s' % (mock.poll(), app.poll()))
            return 1
        print('② mock funasr-server + 服务已就绪（app %d / mock %d）' % (APP_PORT, MOCK_PORT))

        st, js = call('GET', '/api/sessions')
        rows = (js.get('data') or {}).get('rows') or []
        if not rows:
            print('库 %s 里没有场次。先跑：python backend/tools/seed_demo.py --reset --no-media' % a.db)
            return 2
        sid = rows[0]['id']
        print('③ 用场次 %s' % (rows[0].get('session_code') or sid))

        st, js = upload(sid, wav, '领夹-track0.wav')
        d = js.get('data') or {}
        if not (js.get('ok') and d.get('created')):
            print('上传失败：%s' % json.dumps(js, ensure_ascii=False)[:400])
            return 1
        asset = d['created'][0]
        asset_id, asset_code = asset['id'], asset.get('asset_code')
        print('④ 已上传：%s（kind=%s）' % (asset_code, asset.get('kind')))

        call('POST', '/api/sessions/%s/assets/%s/preprocess' % (sid, asset_id),
             {'steps': ['probe', 'audio']})
        wav16 = os.path.join(config.DERIVED_DIR, asset_code, 'audio16k.wav')
        check(os.path.isfile(wav16), '16 kHz 副本已生成（%s）' % os.path.basename(wav16))

        st, js = call('POST', '/api/cloud/tasks',
                      {'session_id': sid, 'module': 'asr', 'domain': 'audio',
                       'asset_id': asset_id})
        t = js.get('data') or {}
        tid = t.get('id')
        check(bool(tid) and t.get('state') == '待上云', '任务已登记且状态为「待上云」（%s）' % t.get('state'))

        st, js = call('POST', '/api/cloud/tasks/%s/send' % tid, timeout=300)
        t = js.get('data') or {}
        print('⑤ 发送返回：HTTP %s / 状态 %s' % (st, t.get('state')))
        if t.get('state') != '已回填':
            print('   错误：%s' % (t.get('error') or json.dumps(js, ensure_ascii=False)[:500]))
        check(t.get('state') == '已回填', '任务走到「已回填」')

        ap_ = t.get('applied') or {}
        segs = ap_.get('segments') or 0
        check(segs >= 2, '归一化出 %s 句（10 s / 4 s 三片，每片 2 句，应 ≥ 2）' % segs)
        check(ap_.get('state') == '候选', '转写状态是「候选」而不是正式转写')
        check((ap_.get('roles') or {}).get('source') == 'track',
              '角色来源是 track（文件名「领夹」→ 整轨教师）')
        check(ap_.get('asset') == asset_code, '转写挂在上传的资产 %s 上' % asset_code)

        cov = ap_.get('coverage') or {}
        check((cov.get('ratio') or 0) > 0.8, '时码覆盖 %.0f%%（占位文本覆盖全片）'
              % ((cov.get('ratio') or 0) * 100))

        st, js = call('GET', '/api/cloud/tasks/%s' % tid)
        body = ((js.get('data') or {}).get('result') or {}).get('body') or {}
        max_t0 = max([s['t0'] for s in (body.get('segments') or [])] or [0])
        logs = body.get('chunks') or []
        whole_try = [c for c in logs if c.get('mode') == 'whole']

        if a.mode == 'chunk':
            check(max_t0 >= 8.0, '第三片时码偏移生效（最大 t0 = %.1fs ≥ 8s）' % max_t0)
            check(len(logs) == 3, '切了 %d 片（10 s / 4 s 应为 3）' % len(logs))
            check((body.get('audio') or {}).get('mode') == 'chunked',
                  '整段模式关闭时标记为 chunked')
        elif a.mode == 'whole':
            check(len(logs) == 1 and logs[0].get('mode') == 'whole',
                  '只发了一次整段请求（chunks=%d，mode=%s）'
                  % (len(logs), logs[0].get('mode') if logs else '-'))
            check((body.get('audio') or {}).get('mode') == 'whole', '返回标记 mode=whole')
            # 整段返回的是绝对时码，绝不能加偏移：最后一句起点应落在 10 s 之内
            check(0 < max_t0 < 9.9, '整段时码未被二次偏移（最大 t0 = %.1fs，音频 10 s）' % max_t0)
            check(segs == 2, '整段聚出 %s 句（占位文本两句）' % segs)
        else:
            check(bool(whole_try) and bool(whole_try[0].get('error')),
                  '整段尝试被记录且带失败原因（%s）'
                  % ((whole_try[0].get('error') or '无整段记录')[:40] if whole_try else '无整段记录'))
            check(len(logs) >= 2, '整段失败后仍切了 %d 片' % (len(logs) - len(whole_try)))
            check(max_t0 >= 8.0, '退化后切片偏移仍生效（最大 t0 = %.1fs）' % max_t0)
            check((body.get('audio') or {}).get('mode') == 'chunked', '返回标记 mode=chunked')
            check(any('整段' in w for w in (body.get('warnings') or [])),
                  'warnings 里留了「整段未成功」的痕')

        st, js = call('POST', '/api/cloud/tasks/%s/send' % tid)
        check(st == 409, '已回填的任务再发送被拒（HTTP %s）' % st)

        # 失败路径：停掉 mock，模拟「云服务不可用」。任务必须置「失败」并保留原因，
        # 不能静默回退成「待上云」——那是假装没发过，用户会以为还能重试成功。
        mock.terminate()
        try:
            mock.wait(timeout=5)
        except Exception:
            mock.kill()
        st, js = call('POST', '/api/cloud/tasks',
                      {'session_id': sid, 'module': 'asr', 'domain': 'audio',
                       'asset_id': asset_id})
        tid2 = (js.get('data') or {}).get('id')
        st, js = call('POST', '/api/cloud/tasks/%s/send' % tid2, timeout=120)
        t2 = js.get('data') or {}
        check(t2.get('state') == '失败', '云服务不可用时任务置「失败」（实际 %s）' % t2.get('state'))
        check('没有可用转写' in (t2.get('error') or ''), '失败原因保留在任务里（%s）'
              % (t2.get('error') or '')[:50])
        chunks = ((t2.get('error_detail') or {}).get('chunks') or [])
        check(any('连不上' in (c.get('error') or '') for c in chunks),
              '逐片记录了连不上的原因')
        call('POST', '/api/cloud/tasks/%s/cancel' % tid2, {})
    finally:
        for p in (app, mock):
            try:
                p.terminate()
                p.wait(timeout=5)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
        if not a.keep:
            for code in (asset_code, 'fail-track1'):
                if code:
                    shutil.rmtree(os.path.join(config.DERIVED_DIR, code), ignore_errors=True)
            for f in os.listdir(os.path.join(config.CLOUD_DIR, 'tasks')) \
                    if os.path.isdir(os.path.join(config.CLOUD_DIR, 'tasks')) else []:
                if f.startswith('CT-'):
                    try:
                        os.remove(os.path.join(config.CLOUD_DIR, 'tasks', f))
                    except OSError:
                        pass
            shutil.rmtree(tmp, ignore_errors=True)
            if asset_id:
                print('（已清理：derived 目录、上云任务 json、临时 wav）')

    print('\n%s' % ('全部通过' if not fails else '%d 项未通过：\n  - %s' % (len(fails), '\n  - '.join(fails))))
    return 0 if not fails else 1


if __name__ == '__main__':
    raise SystemExit(main())
