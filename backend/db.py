#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""db.py — MySQL 连接与最小 SQL 助手

设计取舍：
  * 只支持 MySQL（本项目要求接入 MySQL），不写第二套方言。
  * 连接放在 threading.local，HTTP 线程各自复用；每个请求结束由 app 调用 close()。
    不这么做会把 max_connections 吃满。
  * 查询返回 dict（DictCursor），业务层不出现下标元组，便于直接序列化。
  * 标识符（表名/列名）一律先过 quote_ident 白名单校验，再拼进 SQL；
    值一律参数化。本项目的标识符来自本体文件，不是用户输入，但仍做校验。
"""
import datetime
import decimal
import json
import threading

import config

try:
    import pymysql
    from pymysql.cursors import DictCursor
except ImportError as exc:  # pragma: no cover
    raise SystemExit(
        'MySQL 驱动未就绪：%s\n请确认项目内 vendor/pymysql 存在，或先运行 _internal/setup_deps.bat' % exc
    )

_local = threading.local()


def connect():
    return pymysql.connect(
        host=config.MYSQL_HOST,
        port=config.MYSQL_PORT,
        user=config.MYSQL_USER,
        password=config.MYSQL_PASSWORD,
        database=config.MYSQL_DB,
        charset=config.MYSQL_CHARSET,
        cursorclass=DictCursor,
        autocommit=False,
        init_command='SET SESSION sql_mode="STRICT_TRANS_TABLES,NO_ENGINE_SUBSTITUTION"',
    )


def conn():
    c = getattr(_local, 'conn', None)
    if c is None:
        c = connect()
        _local.conn = c
    return c


def close():
    c = getattr(_local, 'conn', None)
    if c is not None:
        try:
            c.close()
        except Exception:
            pass
        _local.conn = None


def ping():
    c = connect()
    try:
        with c.cursor() as cur:
            cur.execute('SELECT 1 AS x')
            return cur.fetchone()['x'] == 1
    finally:
        c.close()


def _norm(v):
    """把 MySQL 返回的 decimal / datetime / JSON 字符串转成可 JSON 化的值。"""
    if isinstance(v, decimal.Decimal):
        return float(v)
    if isinstance(v, (datetime.datetime, datetime.date)):
        return v.isoformat(sep=' ') if isinstance(v, datetime.datetime) else v.isoformat()
    if isinstance(v, bytes):
        return v.decode('utf-8', 'replace')
    return v


def rows(sql, params=None):
    c = conn()
    with c.cursor() as cur:
        cur.execute(sql, params or ())
        data = cur.fetchall() or []
    out = []
    for r in data:
        item = {}
        for k, v in r.items():
            if isinstance(v, str) and len(v) > 1 and v[0] in '{[' and v[-1] in '}]':
                try:
                    item[k] = json.loads(v)
                    continue
                except Exception:
                    pass
            item[k] = _norm(v)
        out.append(item)
    return out


def one(sql, params=None):
    r = rows(sql, params)
    return r[0] if r else None


def scalar(sql, params=None):
    r = rows(sql, params)
    if not r:
        return None
    return list(r[0].values())[0]


def execute(sql, params=None):
    c = conn()
    try:
        with c.cursor() as cur:
            n = cur.execute(sql, params or ())
        c.commit()
        return n
    except Exception:
        # 写失败必须回滚：连接是线程复用的，autocommit=False 下一条 SELECT 会带着
        # 这次未提交的事务（表锁不释放），后续请求全部卡到超时，看起来像「服务假死」。
        try:
            c.rollback()
        except Exception:
            pass
        raise


def executemany(sql, seq):
    if not seq:
        return 0
    c = conn()
    try:
        with c.cursor() as cur:
            n = cur.executemany(sql, seq)
        c.commit()
        return n
    except Exception:
        try:
            c.rollback()
        except Exception:
            pass
        raise


class Tx:
    """with Tx(): 内部所有 execute 用同一事务，异常回滚。"""

    def __enter__(self):
        self.c = conn()
        self.c.begin()
        return self.c

    def __exit__(self, exc_type, exc, tb):
        if exc_type:
            self.c.rollback()
            return False
        self.c.commit()
        return False


def quote_ident(name):
    if not isinstance(name, str) or not name:
        raise ValueError('非法标识符: %r' % (name,))
    if not (name[0].isalpha() or name[0] == '_'):
        raise ValueError('非法标识符: %r' % (name,))
    for ch in name:
        if not (ch.isalnum() or ch == '_'):
            raise ValueError('非法标识符: %r' % (name,))
    return '`%s`' % name


def info():
    return {
        'backend': 'mysql',
        'host': config.MYSQL_HOST,
        'port': config.MYSQL_PORT,
        'database': config.MYSQL_DB,
        'user': config.MYSQL_USER,
        'charset': config.MYSQL_CHARSET,
    }
