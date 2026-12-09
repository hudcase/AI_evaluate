#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""launcher.py — 统一启动器

子命令：
  web      起后端服务并把系统默认浏览器打开到首页（控制台可见，便于看日志）
  desktop  起后端服务并用 Edge/Chrome 的 --app 模式开一个无地址栏窗口（外观即桌面软件）
  stop     停止正在运行的服务（读 data/runtime.json 的 pid，兜底走 /api/health 的 pid）
  doctor   环境自检：解释器 / 依赖 / 数据库 / ffmpeg / 本体 / 端口，逐项给结论与修法

命令与参数用 ASCII，输出用中文。pythonw 下没有 stdout，所有输出同时写
data/logs/launcher.log，因此桌面模式双击也能事后查因。
"""
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
BACKEND = os.path.join(ROOT, 'backend')
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)

import config  # noqa: E402

RUNTIME = os.path.join(config.DATA_DIR, 'runtime.json')
LAUNCH_LOG = os.path.join(config.LOG_DIR, 'launcher.log')
SERVE_LOG = os.path.join(config.LOG_DIR, 'serve.log')


def base_url():
    """按 config.PORT 现算，端口被换掉后仍然正确。"""
    return 'http://%s:%d' % (config.HOST, config.PORT)


def health_url():
    return base_url() + '/api/health'


# ---------------- 基础工具 ----------------
def _say(msg=''):
    line = str(msg)
    try:
        if sys.stdout is not None:
            sys.stdout.write(line + '\n')
            sys.stdout.flush()
    except Exception:
        pass
    try:
        with open(LAUNCH_LOG, 'a', encoding='utf-8') as f:
            f.write(time.strftime('%Y-%m-%d %H:%M:%S ') + line + '\n')
    except Exception:
        pass


def _opener():
    # 本机有系统代理，访问 127.0.0.1 必须绕开
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_json(url, timeout=2.0):
    with _opener().open(urllib.request.Request(url), timeout=timeout) as r:
        return json.loads(r.read().decode('utf-8', 'replace'))


def health_data(port=None, timeout=6.0):
    """返回 /api/health 的 data；服务没起或不是本项目则返回 None。

    timeout 默认 6 s 而不是 2 s：/api/health 会探一次数据库，MySQL 正忙
    （大查询、崩溃恢复）时 2 s 内答不上来，就会被误判成"端口被别的程序占了"，
    于是启动器换到 8771，用户却还在看 8770 的旧页面——这种"越修越乱"的根因就是它。
    """
    url = health_url() if port is None else 'http://%s:%d/api/health' % (config.HOST, port)
    try:
        res = http_json(url, timeout=timeout)
    except Exception:
        return None
    if not res or not res.get('ok'):
        return None
    data = res.get('data') or {}
    return data if data.get('app') == 'OntoEval' else None


def _listener_pid(port):
    """谁在 LISTEN 这个端口；没有则 None。

    不用 connect_ex 判断：Windows 上带 timeout 的 socket 会让 connect_ex 直接返回
    WSAEWOULDBLOCK(10035)，既有误报也有漏报。netstat 只看 LISTENING，TIME_WAIT
    不会被当成占用（刚停完服务马上重开也能起来）。
    """
    try:
        out = subprocess.run(['netstat', '-ano', '-p', 'tcp'], capture_output=True,
                             encoding='utf-8', errors='replace', timeout=15).stdout or ''
    except Exception:
        out = ''
    tail = ':%d' % port
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[3].upper() == 'LISTENING' and parts[1].endswith(tail):
            try:
                return int(parts[4])
            except ValueError:
                continue
    if not out:
        # netstat 不可用时退回老办法（宁可误判占用，也不要抢端口）
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.6)
        try:
            return 0 if s.connect_ex((config.HOST, port)) == 0 else None
        finally:
            s.close()
    return None


def port_busy(port=None):
    return _listener_pid(port or config.PORT) is not None


def _proc_name(pid):
    try:
        out = subprocess.run(['tasklist', '/FI', 'PID eq %d' % pid, '/FO', 'CSV', '/NH'],
                             capture_output=True, encoding='utf-8', errors='replace',
                             timeout=15).stdout or ''
        first = out.strip().splitlines()[0] if out.strip() else ''
        return first.split('","')[0].strip('"')
    except Exception:
        return ''


def _proc_cmdline(pid):
    """进程命令行；只在"要不要接管端口"这种低频判断里用（约 0.5 秒）。"""
    try:
        out = subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command',
                              '(Get-CimInstance Win32_Process -Filter "ProcessId=%d").CommandLine' % pid],
                             capture_output=True, encoding='utf-8', errors='replace',
                             timeout=15).stdout or ''
        return out.strip()
    except Exception:
        return ''


def _free_port(start, end):
    for p in range(start, end + 1):
        if not port_busy(p):
            return p
    return None


def _read_runtime():
    try:
        with open(RUNTIME, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}


def _write_runtime(data):
    try:
        with open(RUNTIME, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as exc:
        _say('（警告）写 runtime.json 失败：%s' % exc)


# ---------------- 起服务 ----------------
def ensure_mysql():
    """MySQL 没起就先起它。起不来也不阻断启动，但要把后果说清楚。"""
    try:
        import db
        db.ping()
        return True
    except Exception:
        pass
    _say('MySQL 未就绪，尝试自动启动（mysql_ctl start）...')
    ctl = os.path.join(BACKEND, 'tools', 'mysql_ctl.py')
    # 这里必须**边跑边打印**：以前用 subprocess.run(capture_output=True) 把子进程输出
    # 整段吞掉，mysqld 初始化最长要 45 s，屏幕上 45 s 一个字都不出，看起来就是卡死。
    try:
        proc = subprocess.Popen([sys.executable, ctl, 'start'], cwd=ROOT,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding='utf-8', errors='replace')
        deadline = time.time() + 150
        for line in proc.stdout:
            line = line.rstrip()
            if line:
                _say('  ' + line)
            if time.time() > deadline:
                proc.kill()
                _say('  ! mysql_ctl 超过 150 s 未结束，已终止')
                break
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
    except Exception as exc:
        _say('  ! 调用 mysql_ctl 失败：%s' % exc)
    try:
        import db
        db.ping()
        _say('MySQL 已就绪。')
        return True
    except Exception as exc:
        _say('（警告）MySQL 仍不可用：%s' % exc)
        _say('        服务会照常起来，但读不到数据。修法：')
        _say('        1) 双击安装 MySQL 或用 backend/tools/mysql_ctl.py start')
        _say('        2) 确认端口 %s、库 %s、账号 %s 见 backend/config.py'
             % (config.MYSQL_PORT, config.MYSQL_DB, config.MYSQL_USER))
        return False


def _ours(pid):
    """判断占端口的进程是不是本项目残留（命令行里带本项目目录名）。"""
    cmd = _proc_cmdline(pid).lower().replace('\\', '/')
    if not cmd:
        return False
    return os.path.basename(ROOT).lower() in cmd


def claim_port(wait_s=20):
    """保证 config.PORT 能让自己的后端起来。

    顺序：端口空闲 → 直接用；端口被占但 /api/health 是本项目 → 复用（调用方会再查一次）；
    被占且是本项目残留（上个实例卡死/被任务管理器打死一半）→ 结束它；
    被别的程序占 → 自动换到 8771..8789，换不了才报错。
    """
    port = config.PORT
    if not port_busy(port):
        return port
    _say('端口 %d 已被占用，先确认是不是正在启动/残留的实例（最多等 %d 秒）...' % (port, wait_s))
    t0 = time.time()
    while time.time() - t0 < wait_s:
        if health_data(port):
            _say('占端口的正是本项目服务，直接复用。')
            return port
        if not port_busy(port):
            return port
        time.sleep(0.4)

    pid = _listener_pid(port)
    name = _proc_name(pid) if pid else ''
    if pid and _ours(pid):
        _say('判定为本项目残留进程（pid %s，%s），结束后重试。' % (pid, name or 'python'))
        try:
            subprocess.run(['taskkill', '/PID', str(pid), '/F', '/T'], capture_output=True)
        except Exception as exc:
            _say('  ! 结束失败：%s' % exc)
        for _ in range(24):
            if not port_busy(port):
                _say('端口 %d 已收回。' % port)
                return port
            time.sleep(0.25)

    alt = _free_port(port + 1, port + 19)
    if alt:
        _say('端口 %d 被其他程序占用（pid %s，%s），本机自动改用 %d 启动。'
             % (port, pid or '?', name or '未知程序', alt))
        _say('（如需固定端口：关掉占用者，或设 ONTO_PORT=%d 后重试）' % port)
        config.PORT = alt
        return alt
    raise SystemExit('端口 %d 及其后备端口 8771-8789 全被占用，无法启动。\n'
                     '请关闭占用者，或设 ONTO_PORT 指定一个空闲端口。' % port)


def _serve_tail(n=15):
    """只取本次启动（最后一个 ===== 标记之后）的日志，避免混进上一次的旧报错。"""
    try:
        with open(SERVE_LOG, 'r', encoding='utf-8', errors='replace') as f:
            lines = f.read().splitlines()
    except Exception:
        return ''
    start = 0
    for i, ln in enumerate(lines):
        if ln.startswith('====='):
            start = i
    return '\n'.join(lines[start:][-n:])


def start_server(wait_s=90):
    """已有服务就复用；没有就起一个，并等到 /api/health 就绪。

    返回 (pid, started)，started=False 表示复用了已有服务。
    """
    cur = health_data()
    if cur:
        _say('服务已在运行（pid %s），直接复用。' % cur.get('pid'))
        return cur.get('pid'), False

    claim_port()

    # 数据库不通就不要"照常起来"：服务是能起，但场次列表、评价、就绪度全是空的，
    # 用户只会看到一片空白却以为启动成功了。宁可当场停下并说清修法。
    if not ensure_mysql() and os.environ.get('ONTO_DB_FALLBACK', '').lower() not in ('1', 'true', 'yes'):
        raise RuntimeError(
            'MySQL 仍未就绪，服务即使起来也读不到数据。\n'
            '请先启动数据库（任一即可）：\n'
            '  1) %s backend\\tools\\mysql_ctl.py start\n'
            '  2) 双击「启动网页版.bat」重试（会自动拉起）\n'
            '  3) 想用 SQLite 回退：设置环境变量 ONTO_DB_FALLBACK=1'
            % sys.executable)

    os.makedirs(config.LOG_DIR, exist_ok=True)
    logf = open(SERVE_LOG, 'a', encoding='utf-8')
    logf.write('\n===== %s 启动 =====\n' % time.strftime('%Y-%m-%d %H:%M:%S'))
    logf.flush()
    kwargs = {}
    env = dict(os.environ, ONTO_PORT=str(config.PORT))
    if os.name == 'nt':
        # 自己的进程组：关掉启动器不至于把服务一起带走
        kwargs['creationflags'] = 0x00000200  # CREATE_NEW_PROCESS_GROUP
    proc = subprocess.Popen([sys.executable, os.path.join(BACKEND, 'app.py')],
                            cwd=ROOT, stdout=logf, stderr=subprocess.STDOUT, env=env, **kwargs)

    _say('正在启动后端（pid %d，端口 %d），日志：%s' % (proc.pid, config.PORT, SERVE_LOG))
    t0 = time.time()
    while time.time() - t0 < wait_s:
        if proc.poll() is not None:
            tail = _serve_tail()
            _clean_runtime()   # 没起来就不要留一个指向死进程的登记
            raise SystemExit('后端启动失败（退出码 %s）。本次启动的日志：\n%s' % (proc.returncode, tail))
        if health_data():
            _say('后端就绪，用时 %.1f 秒。' % (time.time() - t0))
            _write_runtime({'pid': proc.pid, 'port': config.PORT, 'url': base_url() + '/',
                            'started_at': time.strftime('%Y-%m-%d %H:%M:%S'),
                            'python': sys.executable, 'root': ROOT})
            return proc.pid, True
        time.sleep(0.35)
    _clean_runtime()
    raise SystemExit('后端 %d 秒内未就绪，请查看日志：%s' % (wait_s, SERVE_LOG))


def _find_running():
    """找正在运行的本项目服务，返回 (port, data)；端口可能不是默认的那个。"""
    rt = _read_runtime()
    ports = []
    if rt.get('port'):
        ports.append(int(rt['port']))
    if config.PORT not in ports:
        ports.append(config.PORT)
    for p in ports:
        data = health_data(p)
        if data:
            return p, data
    return None, None


def stop_server(quiet=False):
    port, cur = _find_running()
    pids = []
    if cur and cur.get('pid'):
        pids.append(int(cur['pid']))
    rt = _read_runtime()
    if rt.get('pid') and int(rt['pid']) not in pids:
        pids.append(int(rt['pid']))
    if not pids:
        if not quiet:
            _say('没有检测到正在运行的服务。')
        _clean_runtime()
        return False
    for pid in pids:
        try:
            if os.name == 'nt':
                subprocess.run(['taskkill', '/PID', str(pid), '/F'], capture_output=True)
            else:
                os.kill(pid, 15)
            if not quiet:
                _say('已停止进程 %d。' % pid)
        except Exception as exc:
            if not quiet:
                _say('停止进程 %d 失败：%s' % (pid, exc))
    port = port or config.PORT
    for _ in range(20):
        if not port_busy(port):
            break
        time.sleep(0.25)
    _clean_runtime()
    if port_busy(port):
        _say('端口 %d 仍被占用，可能还有别的实例。' % port)
        return False
    if not quiet:
        _say('端口 %d 已释放。' % port)
    return True


def _clean_runtime():
    try:
        if os.path.isfile(RUNTIME):
            os.remove(RUNTIME)
    except Exception:
        pass


# ---------------- 打开界面 ----------------
BROWSERS = [
    r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
    r'C:\Program Files\Microsoft\Edge\Application\msedge.exe',
    r'C:\Program Files\Google\Chrome\Application\chrome.exe',
    r'C:\Program Files (x86)\Google\Chrome\Application\chrome.exe',
    os.path.join(os.environ.get('LOCALAPPDATA', ''), 'Microsoft', 'Edge', 'Application', 'msedge.exe'),
    os.path.join(os.environ.get('LOCALAPPDATA', ''), 'Google', 'Chrome', 'Application', 'chrome.exe'),
]


def find_browser():
    for p in BROWSERS:
        if p and os.path.isfile(p):
            return p
    # PATH 里兜底
    for name in ('msedge', 'chrome'):
        for ext in ('.exe', ''):
            cand = os.path.join(os.environ.get('WINDIR', r'C:\Windows'), 'System32', name + ext)
            if os.path.isfile(cand):
                return cand
    return None


def open_app_window(url=None, width=1440, height=940):
    """用 Chromium 的 --app 起一个无地址栏窗口，外观即桌面应用。"""
    url = url or base_url() + '/'
    exe = find_browser()
    if not exe:
        _say('未找到 Edge / Chrome，改用系统默认浏览器（会带地址栏）。')
        import webbrowser
        webbrowser.open(url)
        return None
    # profile 必须按端口分开：同一个 ui-profile 被两个实例（网页版+桌面版，
    # 或本项目的另一份副本）同时占用时，后起的 Edge 会秒退——表现就是
    # "双击桌面版没反应，但服务其实起来了"。
    profile = os.path.join(os.environ.get('LOCALAPPDATA') or config.DATA_DIR,
                           'OntoEval', 'ui-profile-%d' % config.PORT)
    os.makedirs(profile, exist_ok=True)
    cmd = [exe, '--app=' + url, '--window-size=%d,%d' % (width, height),
           '--user-data-dir=' + profile, '--no-first-run', '--no-default-browser-check',
           '--disable-features=Translate', '--disable-session-crashed-bubble']
    _say('应用窗口：%s' % exe)
    return subprocess.Popen(cmd)


def open_browser(url=None):
    url = url or base_url() + '/'
    import webbrowser
    if not webbrowser.open(url):
        _say('未能唤起浏览器，请手动打开：%s' % url)
    return None


# ---------------- 自检 ----------------
def _check_item(name, ok, detail, fix='', warn=False):
    """三态：OK / WARN（能跑但能力打折）/ FAIL（跑不通）。"""
    mark = 'OK  ' if ok else ('WARN' if warn else 'FAIL')
    _say('  [%s] %-22s %s' % (mark, name, detail))
    if not ok and fix:
        _say('         ↳ %s' % fix)
    return bool(ok)


def doctor():
    _say('OntoEval 环境自检 · %s' % time.strftime('%Y-%m-%d %H:%M:%S'))
    _say('  项目目录：%s' % ROOT)
    _say('数据目录：%s' % config.DATA_DIR)
    _say('')
    _say('— 解释器与依赖 —')
    v = '%d.%d.%d' % sys.version_info[:3]
    _check_item('python', sys.version_info >= (3, 9), '%s (%s)' % (v, sys.executable),
                '用 _python.bat 启动；或安装 Python 3.9+')
    for mod, hint in (('pymysql', 'vendor/pymysql 应随包；缺失时执行 安装影音组件.bat'),
                      ('numpy', 'vendor/numpy 应随包；缺失时 pip install numpy'),
                      ('cv2', 'vendor/cv2 应随包；缺失时 pip install opencv-python-headless')):
        try:
            __import__(mod)
            _check_item(mod, True, '已可导入')
        except Exception as exc:
            _check_item(mod, False, '导入失败：%s' % exc, hint)

    _say('')
    _say('— 外部工具 —')
    ff, ffsrc = config.find_ffmpeg()
    _check_item('ffmpeg', bool(ff), ('%s（来源 %s）' % (ff, ffsrc)) if ff else '未找到',
                '执行 安装影音组件.bat 补齐 vendor/ffmpeg/bin/ffmpeg.exe')
    fp, fpsrc = config.find_ffprobe()
    _check_item('ffprobe', bool(fp), ('%s（来源 %s）' % (fp, fpsrc)) if fp else
                '未找到，探测自动降级到 ffmpeg 头信息 / cv2（不影响演示）',
                warn=not fp)
    model = config.FACE_MODEL
    _check_item('人脸模型', os.path.isfile(model),
                model if os.path.isfile(model) else '缺失 face_detection_yunet_2023mar.onnx',
                '执行 安装影音组件.bat 补齐 vendor/models/')

    _say('')
    _say('— 数据库 —')
    try:
        import db
        info = db.info()
        alive = db.ping()
        _check_item('连接', alive, '%s @ %s:%s/%s（用户 %s）' % (
            info.get('backend'), info.get('host'), info.get('port'),
            info.get('database'), info.get('user')),
            '启动 MySQL 8.x：backend/tools/mysql_ctl.py start；或允许回退 SQLite（ONTO_DB_FALLBACK=1）')
        if alive and info.get('fallback'):
            _say('         ↳ 注意：本次实际走的是回退后端，数据不在 MySQL 里。')
    except Exception as exc:
        _check_item('连接', False, '不可用：%s' % exc,
                    '检查 MySQL 是否在跑、账号 onto_app / Onto@2026 是否已授权')

    _say('')
    _say('— 本体与配置 —')
    try:
        from ontology import loader
        onto = loader.get()
        c = onto.summary()['counts']
        _check_item('本体装载', True, '%d 类 / %d 关系 / %d 公理 / %d 动作 / %d 指标'
                    % (c['classes'], c['relations'], c['axioms'], c['actions'], c['indicators']))
        _check_item('参数集', True, '%s（frozen=%s）' % (
            onto.paramset_version, onto.params.get('frozen')))
        _check_item('术语表', c['terms'] > 0, '%d 条消歧' % c['terms'])
        from ontology import validator
        rep = validator.check_all()
        v_count = len(rep.get('violations') or [])
        _check_item('公理校验', v_count == 0,
                    '无违规' if v_count == 0 else '%d 条违规' % v_count,
                    '到「本体 → 公理校验」看逐条原因')
    except Exception as exc:
        _check_item('本体装载', False, '%s' % exc,
                    '检查 conf/ontology/*.json；装载期会把违反的公理号写进报错')

    _say('')
    _say('— 服务 —')
    rport, cur = _find_running()
    if cur:
        _check_item('状态', True, '正在运行 pid %s，%s' % (cur.get('pid'), base_url() + '/'))
    elif port_busy():
        pid = _listener_pid(config.PORT)
        _check_item('状态', False, '端口 %d 被占用（pid %s，%s），但不是本项目'
                    % (config.PORT, pid or '?', _proc_name(pid) if pid else '未知'),
                    '启动器会自动改用 8771-8789；要固定端口请先关掉占用者')
    else:
        _check_item('状态', True, '未运行（双击 启动桌面版.vbs 即可）')
    _say('')
    _say('自检结束。FAIL 项必须修；WARN 项是"能力打折但仍可运行"，用不用由你判断——但是')
    _say('结论栏里不要宣称系统已具备该能力。带 WARN 的项在「能力矩阵」页有对应说明。')


# ---------------- 桌面模式 ----------------
def run_desktop():
    _say('OntoEval 桌面模式启动')
    start_server()
    proc = open_app_window()
    if proc is None:
        _say('窗口已交给系统浏览器；后端保持运行，双击 停止服务.bat 可结束。')
        return
    t0 = time.time()
    code = proc.wait()
    alive = time.time() - t0
    _say('应用窗口已关闭（存活 %.1f 秒，退出码 %s）。' % (alive, code))
    if alive < 5:
        # 两种情况：① Edge 把请求转交给了已有实例（窗口其实已经出现）；② profile 被占或被策略
        # 拒绝导致秒退（窗口根本没出现）。区分不了就补一次系统浏览器——宁可多开一个标签，
        # 也不要让用户面对"双击了但什么都没发生"。
        _say('应用窗口秒退（可能该 profile 已被另一实例占用）。改用系统浏览器打开同一地址。')
        open_browser()
        _say('服务继续运行；需要结束请双击 停止服务.bat。')
        return
    stop_server(quiet=True)
    _say('服务已停止。')


def run_web():
    _say('OntoEval 网页模式启动')
    start_server()
    open_browser()
    _say('')
    _say('服务地址：%s' % (base_url() + '/'))
    _say('本窗口保持打开即保持服务；关闭窗口或按 Ctrl+C 结束。')
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        _say('\n收到中断，正在停止服务...')
        stop_server(quiet=True)


def _no_console():
    """桌面版由 pythonw 启动：没有控制台，出错必须弹窗，否则用户只会看到"双击没反应"。"""
    return sys.stdout is None


def _alert(msg, title='OntoEval'):
    """无控制台时弹一个 Windows 消息框（不依赖 tkinter，嵌入式 Python 也能用）。

    消息框若被系统策略挡掉（返回 0），退而打开日志文件 —— 总之不能"双击了什么都不发生"。
    """
    if not _no_console():
        return
    ok = False
    try:
        import ctypes
        ok = ctypes.windll.user32.MessageBoxW(0, str(msg), title, 0x10) != 0
    except Exception:
        ok = False
    if not ok:
        try:
            subprocess.Popen(['notepad.exe', LAUNCH_LOG])
        except Exception:
            pass


def _fail(msg):
    """统一的失败出口：写日志 + 弹窗 + 返回非 0。"""
    _say(msg)
    _alert(msg + '\n\n日志：%s' % LAUNCH_LOG)
    return 1


def main(argv):
    cmd = (argv[1] if len(argv) > 1 else 'doctor').lower()
    try:
        if cmd == 'web':
            run_web()
        elif cmd == 'desktop':
            run_desktop()
        elif cmd == 'stop':
            stop_server()
        elif cmd in ('doctor', 'check'):
            doctor()
        else:
            return _fail('用法：launcher.py [web|desktop|stop|doctor]')
    except SystemExit as exc:
        # 之前这里直接 re-raise，pythonw 下连一行日志都不留 —— 桌面版"双击没反应"的真因
        msg = str(exc.code or exc) or '启动失败（未知原因）'
        return _fail(msg)
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        import traceback
        tb = traceback.format_exc()
        _say('启动器异常：%s' % exc)
        _say(tb)
        _alert('启动失败：%s\n\n日志：%s' % (exc, LAUNCH_LOG))
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
