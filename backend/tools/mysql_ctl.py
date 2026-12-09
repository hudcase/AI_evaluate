#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tools/mysql_ctl.py — 本机 MySQL 启停与建库

评审现场最怕「双击启动，弹一个 2003 连接失败」。所以把手工步骤收进一条命令：
    python backend/tools/mysql_ctl.py start
依次完成：找 mysqld → 无数据目录则初始化 → 无 my.ini 则生成 → 后台起实例 →
等端口 → 建库建号授权。全部幂等，已经在跑就不重复启动。
"""
import argparse
import os
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.path.dirname(HERE)
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)

import config  # noqa: E402

CANDIDATES = [
    r'D:\softwares\others\MySql8.3.0',
    r'D:\softwares\others\MySql8.0',
    r'D:\softwares\others\MySql',
    r'C:\Program Files\MySQL\MySQL Server 8.4',
    r'C:\Program Files\MySQL\MySQL Server 8.3',
    r'C:\Program Files\MySQL\MySQL Server 8.0',
]
DEFAULT_DATADIR = r'D:\data\MysqlData'


def find_basedir():
    env = os.environ.get('ONTO_MYSQL_BASEDIR')
    if env and os.path.isfile(os.path.join(env, 'bin', 'mysqld.exe')):
        return env
    for base in CANDIDATES:
        if os.path.isfile(os.path.join(base, 'bin', 'mysqld.exe')):
            return base
    for root in (r'C:\Program Files\MySQL', r'D:\softwares\others', r'D:\softwares'):
        if not os.path.isdir(root):
            continue
        for name in sorted(os.listdir(root), reverse=True):
            base = os.path.join(root, name)
            if os.path.isfile(os.path.join(base, 'bin', 'mysqld.exe')):
                return base
    return None


def port_open(timeout=1.0, host=None, port=None):
    s = socket.socket()
    s.settimeout(timeout)
    try:
        s.connect((host or config.MYSQL_HOST, port or config.MYSQL_PORT))
        return True
    except OSError:
        return False
    finally:
        s.close()


def wait_ready(seconds=90):
    """等端口就绪。90 s 是给「上次没正常关闭 + InnoDB 崩溃恢复」留的余量：
    45 s 时大 datadir 仍在回放 redo，会被误判成「MySQL 起不来」。"""
    for _ in range(int(seconds * 2)):
        if port_open():
            return True
        time.sleep(0.5)
    return False


def paths():
    datadir = os.environ.get('ONTO_MYSQL_DATADIR') or DEFAULT_DATADIR
    ini = os.path.join(os.path.dirname(datadir.rstrip('\\/')), 'my.ini')
    log = os.path.join(os.path.dirname(datadir.rstrip('\\/')), 'mysql-console.log')
    return datadir, ini, log


def write_ini(basedir, datadir, ini):
    content = (
        '[mysqld]\nbasedir=%s\ndatadir=%s\nport=%d\nbind-address=%s\ncharacter-set-server=utf8mb4\n'
        'collation-server=utf8mb4_0900_ai_ci\nmax_connections=128\nskip-name-resolve=OFF\n\n'
        '[client]\nport=%d\ndefault-character-set=utf8mb4\n'
        % (basedir.replace('\\', '/'), datadir.replace('\\', '/'), config.MYSQL_PORT,
           config.MYSQL_HOST, config.MYSQL_PORT))
    os.makedirs(os.path.dirname(ini), exist_ok=True)
    with open(ini, 'w', encoding='utf-8') as f:
        f.write(content)
    return ini


def _connect(user, password, db=None):
    import pymysql
    return pymysql.connect(host=config.MYSQL_HOST, port=config.MYSQL_PORT, user=user,
                           password=password, database=db, charset='utf8mb4', autocommit=True)


def ensure_db():
    """建库、建号、授权。先试应用账号，再试 root（空口令 / 环境变量）。"""
    ddl = [
        "CREATE DATABASE IF NOT EXISTS `%s` DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci" % config.MYSQL_DB,
        "CREATE USER IF NOT EXISTS '%s'@'%%' IDENTIFIED WITH mysql_native_password BY '%s'"
        % (config.MYSQL_USER, config.MYSQL_PASSWORD),
        "CREATE USER IF NOT EXISTS '%s'@'localhost' IDENTIFIED WITH mysql_native_password BY '%s'"
        % (config.MYSQL_USER, config.MYSQL_PASSWORD),
        "ALTER USER '%s'@'%%' IDENTIFIED WITH mysql_native_password BY '%s'" % (config.MYSQL_USER, config.MYSQL_PASSWORD),
        "ALTER USER '%s'@'localhost' IDENTIFIED WITH mysql_native_password BY '%s'" % (config.MYSQL_USER, config.MYSQL_PASSWORD),
        "GRANT ALL PRIVILEGES ON `%s`.* TO '%s'@'%%'" % (config.MYSQL_DB, config.MYSQL_USER),
        "GRANT ALL PRIVILEGES ON `%s`.* TO '%s'@'localhost'" % (config.MYSQL_DB, config.MYSQL_USER),
        "FLUSH PRIVILEGES",
    ]
    try:
        c = _connect(config.MYSQL_USER, config.MYSQL_PASSWORD, config.MYSQL_DB)
        c.close()
        return 'exists'
    except Exception:
        pass
    for user, pwd in (('root', os.environ.get('ONTO_MYSQL_ROOT_PASSWORD', '')), ('root', 'root')):
        try:
            c = _connect(user, pwd)
        except Exception:
            continue
        try:
            with c.cursor() as cur:
                for s in ddl:
                    try:
                        cur.execute(s)
                    except Exception as exc:
                        print('  ! %s -> %s' % (s[:60], exc))
            return 'created'
        finally:
            try:
                c.close()
            except Exception:
                pass
    return 'failed'


def _spawn_detached(exe, args, log, base_flags):
    """起 mysqld 并尽量「脱钩」：先试脱离 Windows Job，被策略拒绝再退回普通 detached。

    只加 DETACHED_PROCESS 并不能挡住「父进程所在的 Job 被回收」：启动器如果跑在
    任务计划、终端宿主或 IDE 的后台任务里，回收整个 Job 会连 mysqld 一起带走，
    症状就是「刚才还能用，过一会儿数据库自己没了」。BREAKAWAY_FROM_JOB 才是那道保险。
    """
    tries = [base_flags | 0x01000000, base_flags] if os.name == 'nt' else [base_flags]
    last = None
    for flags in tries:
        try:
            with open(log, 'ab') as lf:
                return subprocess.Popen([exe] + args, stdout=lf, stderr=lf,
                                        close_fds=True, creationflags=flags)
        except OSError as exc:
            last = exc
            print('  以 flags=0x%X 启动失败（%s），改试普通方式' % (flags, exc))
    raise last


def start():
    basedir = find_basedir()
    if not basedir:
        print('未找到 mysqld，请安装 MySQL 8 或设置 ONTO_MYSQL_BASEDIR')
        return 1
    datadir, ini, log = paths()
    if port_open():
        print('MySQL 已在运行：%s:%d' % (config.MYSQL_HOST, config.MYSQL_PORT))
        return 0 if ensure_db() in ('exists', 'created') else 2
    print('basedir: %s' % basedir)
    print('datadir: %s' % datadir)
    if not os.path.isdir(os.path.join(datadir, 'mysql')):
        print('数据目录未初始化，执行 initialize-insecure ...')
        os.makedirs(datadir, exist_ok=True)
        p = subprocess.run([os.path.join(basedir, 'bin', 'mysqld.exe'), '--initialize-insecure',
                            '--basedir', basedir, '--datadir', datadir], capture_output=True)
        if p.returncode != 0:
            print('初始化失败：%s' % p.stderr.decode('utf-8', 'replace')[:500])
            return 2
    if not os.path.isfile(ini):
        write_ini(basedir, datadir, ini)
    print('启动 mysqld ...（最多等 90 秒就绪）')
    # 关键：mysqld 必须脱离开启它的进程组/作业对象，否则双击 bat 的窗口一关、
    # 或启动器所在控制台/后台任务退出，mysqld 会被连带杀掉，表现为"上次还能用，这次打不开"。
    flags = 0
    if os.name == 'nt':
        flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    _spawn_detached(os.path.join(basedir, 'bin', 'mysqld.exe'),
                    ['--defaults-file=' + ini], log, flags)
    if not wait_ready():
        print('端口未就绪，查看日志：%s' % log)
        return 2
    state = ensure_db()
    print('库/账号：%s' % state)
    return 0 if state in ('exists', 'created') else 2


def stop():
    basedir = find_basedir()
    if not basedir:
        return 1
    exe = os.path.join(basedir, 'bin', 'mysqladmin.exe')
    for pwd in (config.MYSQL_PASSWORD, '', 'root'):
        args = [exe, '-h', config.MYSQL_HOST, '-P', str(config.MYSQL_PORT), '-u',
                config.MYSQL_USER if pwd == config.MYSQL_PASSWORD else 'root']
        if pwd:
            args.append('-p' + pwd)
        args.append('shutdown')
        p = subprocess.run(args, capture_output=True)
        if p.returncode == 0:
            print('已停止')
            return 0
    print('未能停止（可能未运行）')
    return 1


def status():
    print('port open: %s' % port_open())
    print('basedir  : %s' % find_basedir())
    print('db info  : %s' % config.MYSQL_DB)
    return 0 if port_open() else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('cmd', choices=['start', 'stop', 'status', 'init'])
    a = ap.parse_args()
    if a.cmd == 'start' or a.cmd == 'init':
        return start()
    if a.cmd == 'stop':
        return stop()
    return status()


if __name__ == '__main__':
    raise SystemExit(main())
