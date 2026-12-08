#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""install_tools.py — 补齐影音组件（离线优先）

本机实测：pip 走代理装不上包，但直连 PyPI 的 CDN 可以，所以这里不用 pip 下载，
而是直接拉 wheel（本质是 zip）再把里面的 exe 抠出来。

补齐四样：
  vendor/ffmpeg/bin/ffmpeg.exe                       抽音频/抽帧必需
  vendor/ffmpeg/bin/ffprobe.exe                      媒体探测（时长/采样率/声道/帧率）
  vendor/models/face_detection_yunet_2023mar.onnx    人脸打码必需（cv2 5.x 已无 Haar 数据）
  vendor/cv2, vendor/numpy, vendor/pymysql           已随包则跳过，缺了给出 pip 命令

ffprobe 来自 npm 的 `@ffprobe-installer/win32-x64`（gyan.dev essentials 构建，与随包的
ffmpeg 同源）。`imageio-ffmpeg` 的 wheel 里**只有 ffmpeg，没有 ffprobe**——这就是为什么
早先装的机器「媒体探测」一直显示本机不可用：不是没装影音组件，是那份包里就没有这个程序。

用法： python _internal/install_tools.py [--force]
"""
import io
import json
import os
import shutil
import sys
import tarfile
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VENDOR = os.path.join(ROOT, 'vendor')
# 依赖检测必须能看到随包的 vendor/（与 backend/config.py 的做法一致：追加到末尾，不覆盖已装版本）
if os.path.isdir(VENDOR) and VENDOR not in sys.path:
    sys.path.append(VENDOR)
FF_DIR = os.path.join(VENDOR, 'ffmpeg', 'bin')
MODEL_DIR = os.path.join(VENDOR, 'models')
MODEL_NAME = 'face_detection_yunet_2023mar.onnx'
MODEL_URL = ('https://raw.githubusercontent.com/opencv/opencv_zoo/main/'
             'models/face_detection_yunet/' + MODEL_NAME)
PYPI_JSON = 'https://pypi.org/pypi/imageio-ffmpeg/json'
# ffprobe：npm 包按平台分发，win32-x64 那一版里就是一个现成的 exe。
# 先走国内镜像（实测 120 MB 七八秒），镜像不通再回官方源。
FFPROBE_URLS = (
    'https://registry.npmmirror.com/@ffprobe-installer/win32-x64/-/win32-x64-5.1.0.tgz',
    'https://registry.npmjs.org/@ffprobe-installer/win32-x64/-/win32-x64-5.1.0.tgz',
)

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def say(msg=''):
    try:
        sys.stdout.write(str(msg) + '\n')
        sys.stdout.flush()
    except Exception:
        pass


def fetch(url, timeout=60):
    req = urllib.request.Request(url, headers={'User-Agent': 'OntoEval-installer'})
    return _OPENER.open(req, timeout=timeout).read()


def have_ffmpeg():
    return os.path.isfile(os.path.join(FF_DIR, 'ffmpeg.exe'))


def have_ffprobe():
    return os.path.isfile(os.path.join(FF_DIR, 'ffprobe.exe'))


def have_model():
    return os.path.isfile(os.path.join(MODEL_DIR, MODEL_NAME))


def install_ffmpeg():
    say('[1/4] ffmpeg ...')
    if have_ffmpeg():
        size = os.path.getsize(os.path.join(FF_DIR, 'ffmpeg.exe')) // (1024 * 1024)
        say('      已存在（%d MB），跳过。' % size)
        return True
    say('      查询 PyPI imageio-ffmpeg ...')
    try:
        meta = json.loads(fetch(PYPI_JSON).decode('utf-8'))
    except Exception as exc:
        say('      ✗ 取不到 PyPI 元数据：%s' % exc)
        say('      可手动把 ffmpeg.exe 放到 vendor\\ffmpeg\\bin\\ 后重跑本脚本。')
        return False
    urls = (meta.get('urls') or [])
    pick = None
    for u in urls:
        fn = (u.get('filename') or '').lower()
        if fn.endswith('.whl') and ('win_amd64' in fn or 'win32' in fn):
            pick = u
            break
    if not pick:
        say('      ✗ 该版本没有 Windows wheel，尝试旧版本 ...')
        for ver in sorted((meta.get('releases') or {}), reverse=True):
            for u in meta['releases'][ver]:
                fn = (u.get('filename') or '').lower()
                if fn.endswith('.whl') and ('win_amd64' in fn or 'win32' in fn):
                    pick = u
                    break
            if pick:
                break
    if not pick:
        say('      ✗ 找不到可用的 wheel。')
        return False
    say('      下载 %s (%.1f MB) ...' % (pick['filename'], pick['size'] / 1048576.0))
    try:
        blob = fetch(pick['url'], timeout=600)
    except Exception as exc:
        say('      ✗ 下载失败：%s' % exc)
        say('      若本机强制走代理，请设 NO_PROXY=127.0.0.1,pypi.org,files.pythonhosted.org 后重试。')
        return False
    os.makedirs(FF_DIR, exist_ok=True)
    target = os.path.join(FF_DIR, 'ffmpeg.exe')
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as z:
            cands = [n for n in z.namelist() if n.lower().endswith('ffmpeg.exe')]
            if not cands:
                cands = [n for n in z.namelist() if n.lower().endswith('.exe')]
            if not cands:
                say('      ✗ wheel 里没有 exe。')
                return False
            with z.open(cands[0]) as src, open(target, 'wb') as dst:
                shutil.copyfileobj(src, dst)
    except Exception as exc:
        say('      ✗ 解包失败：%s' % exc)
        return False
    say('      ✓ 已写入 vendor\\ffmpeg\\bin\\ffmpeg.exe（%d MB）' % (os.path.getsize(target) // 1048576))
    return True


def install_ffprobe():
    """媒体探测：找不到 ffprobe 时，「媒体探测」这项能力会在矩阵里标红。

    它缺席的症状很容易被误判成"影音组件没装"——其实 ffmpeg 在、只是这一类 wheel
    里从来不带 ffprobe。装不上也不拦人：probe 会退回 cv2/文件头，时长与采样率精度下降。
    """
    say('[2/4] ffprobe（媒体探测）...')
    target = os.path.join(FF_DIR, 'ffprobe.exe')
    if os.path.isfile(target):
        say('      已存在（%d MB），跳过。' % (os.path.getsize(target) // 1048576))
        return True
    os.makedirs(FF_DIR, exist_ok=True)
    for url in FFPROBE_URLS:
        try:
            say('      下载 %s' % url.split('/')[2])
            blob = fetch(url, timeout=300)
            # npm 的分发包是 .tgz（gzip 压缩的 tar），不是 zip——用 zipfile 会直接抛 BadZipFile
            with tarfile.open(fileobj=io.BytesIO(blob), mode='r:gz') as t:
                cands = [m for m in t.getmembers() if m.name.lower().endswith('ffprobe.exe')]
                if not cands:
                    say('      ✗ 包里没有 ffprobe.exe')
                    continue
                src = t.extractfile(cands[0])
                with src, open(target, 'wb') as dst:
                    shutil.copyfileobj(src, dst)
            say('      ✓ 已写入 vendor\\ffmpeg\\bin\\ffprobe.exe（%d MB）'
                % (os.path.getsize(target) // 1048576))
            return True
        except Exception as exc:
            say('      ✗ 失败：%s' % exc)
    say('      跳过：没有 ffprobe 也能跑，probe 会退回 cv2/文件头（时长与采样率精度下降）。')
    say('      手动补：把 ffprobe.exe 放到 vendor\\ffmpeg\\bin\\ 后重跑本脚本。')
    return False


def install_model():
    say('[3/4] 人脸检测模型（YuNet）...')
    if have_model():
        say('      已存在（%d KB），跳过。' % (os.path.getsize(os.path.join(MODEL_DIR, MODEL_NAME)) // 1024))
        return True
    os.makedirs(MODEL_DIR, exist_ok=True)
    for url in (MODEL_URL, MODEL_URL.replace('raw.githubusercontent.com', 'raw.gitmirror.com')):
        try:
            say('      下载 %s' % url)
            blob = fetch(url, timeout=180)
            if len(blob) < 100 * 1024:
                say('      ✗ 文件太小（%d 字节），可能被重定向到错误页。' % len(blob))
                continue
            path = os.path.join(MODEL_DIR, MODEL_NAME)
            with open(path, 'wb') as f:
                f.write(blob)
            say('      ✓ 已写入 vendor\\models\\%s（%d KB）' % (MODEL_NAME, len(blob) // 1024))
            return True
        except Exception as exc:
            say('      ✗ %s' % exc)
    say('      可手动下载后放到 vendor\\models\\%s' % MODEL_NAME)
    return False


def check_py_deps():
    say('[4/4] Python 依赖 ...')
    ok = True
    for mod, hint in (('pymysql', 'pip install pymysql   （或把 wheel 解压到 vendor/pymysql）'),
                      ('numpy', 'pip install numpy    （或 vendor/numpy）'),
                      ('cv2', 'pip install opencv-python-headless  （或 vendor/cv2）')):
        try:
            __import__(mod)
            say('      ✓ %s 可导入' % mod)
        except Exception as exc:
            ok = False
            say('      ✗ %s 导入失败：%s' % (mod, exc))
            say('        ↳ %s' % hint)
    return ok


def main(argv):
    force = '--force' in argv
    say('OntoEval 影音组件安装 · 目标目录 %s' % VENDOR)
    say('')
    if force:
        for p in (os.path.join(FF_DIR, 'ffmpeg.exe'), os.path.join(FF_DIR, 'ffprobe.exe'),
                  os.path.join(MODEL_DIR, MODEL_NAME)):
            if os.path.isfile(p):
                os.remove(p)
                say('（--force）已移除 %s' % p)
    a = install_ffmpeg()
    p = install_ffprobe()
    b = install_model()
    c = check_py_deps()
    say('')
    if a and b:
        say('影音组件齐备。抽音频、抽帧、人脸打码可用；仍有非 ASCII 路径的 ONNX 读取问题会自动降级处理。')
        if not p:
            say('（缺 ffprobe：媒体探测退回 cv2/文件头，时长与采样率精度下降，其余不受影响。）')
    else:
        say('组件不全：缺 ffmpeg 则「抽取音频/抽帧」不可用，缺模型则「人脸打码」不可用。')
        say('系统会在能力矩阵里如实标 blocked，不会假装做过。')
    if not c:
        say('Python 依赖有缺失，后端可能起不来——先修依赖再启动。')
    return 0 if (a and b) else 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
