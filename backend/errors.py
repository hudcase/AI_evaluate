#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""errors.py — 统一错误码

接口一律返回 {"ok": false, "error": {"code","message","detail"}}。
code 用大写下划线，前端据此给中文提示，不用解析 message。
"""


class AppError(Exception):
    def __init__(self, code, message, status=400, detail=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.detail = detail

    def to_dict(self):
        body = {'code': self.code, 'message': self.message}
        if self.detail is not None:
            body['detail'] = self.detail
        return body


def bad_request(message, detail=None):
    return AppError('BAD_REQUEST', message, 400, detail)


def not_found(message, detail=None):
    return AppError('NOT_FOUND', message, 404, detail)


def conflict(message, detail=None):
    return AppError('CONFLICT', message, 409, detail)


def unprocessable(code, message, detail=None):
    return AppError(code, message, 422, detail)


def axiom_violation(message, detail=None):
    return AppError('AXIOM_VIOLATION', message, 422, detail)


def unavailable(message, detail=None):
    return AppError('CAPABILITY_UNAVAILABLE', message, 422, detail)


def db_error(message, detail=None):
    return AppError('DB_ERROR', message, 500, detail)
