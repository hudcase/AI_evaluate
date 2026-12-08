#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""services.media — 媒资上传、批量删除与本地预处理编排

设计取舍：
  * 上传副本一律落到 data/media/upload/<sid>/，与"就地登记"的原片分开存放。
    这样删除时才敢动文件——AX15 规定就地登记的原片只解除登记，绝不删源文件。
  * 大文件不整块进内存：multipart 在 http_kit 里边读边写临时文件，
    这里只做校验、算 sha256、改名搬进目标目录。
  * 上传后默认自动跑本地预处理（音频→16k 副本/VAD，视频→抽帧/打码/ROI，
    课件→页数与标题）。跑不动就如实标 skipped，不阻断上传。
"""
import hashlib
import os
import re
import shutil
import time
import zipfile

import config
import db
import repo
from errors import AppError, bad_request, not_found
from ontology import loader
from services import ingest

KIND_ALIASES = {
    'video': ('video', 'teacher_cam'),
    # 音频默认不预设成「领夹轨」：单轨课堂录音里教师与学员都在同一个麦克风里，
    # 一旦默认 teacher_mic，_hint_of 就会整轨判教师，说话人标签被全部覆盖，
    # B6 的「邀答—应答」配对必然恒为 0。默认 other，让角色走文件名或说话人标签。
    'audio': ('audio', 'other'),
    'slides': ('slides', 'slides'),
    'document': ('document', 'other'),
}

# 每种类型的默认预处理步骤：不做用不上的事（音频不抽帧，课件不跑 VAD）
STEPS_BY_KIND = {
    'video': ['probe', 'audio', 'vad', 'frames', 'mask', 'roi'],
    'audio': ['probe', 'audio', 'vad'],
    'slides': ['probe', 'slides'],
    'document': ['probe', 'document'],
}


def infer_kind(filename):
    ext = os.path.splitext(filename or '')[1].lower()
    for kind, exts in config.UPLOAD_EXTS.items():
        if ext in exts:
            return kind, KIND_ALIASES[kind][1]
    return 'document', 'other'


def _safe_name(name):
    base = os.path.basename((name or '').replace('\\', '/'))
    base = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', base).strip(' .')
    return base or 'upload.bin'


def _sha256(path, chunk=1024 * 1024):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _code_exists(code):
    """编号是否已被占用——**必须把软删的行也算上**。

    唯一索引不会因为 `deleted_at` 就放行：上一次上传被删掉后行还在表里，
    若这里只查"未删除"的行，就会重新算出同一个编号，然后 INSERT 撞 409。
    真实场景就是"删错了想重传一次"，不能报"编号重复"。
    """
    onto = loader.get()
    return bool(db.one('SELECT id FROM %s WHERE %s=%%s LIMIT 1' % (
        db.quote_ident(onto.table('MediaAsset')),
        db.quote_ident(onto.column('MediaAsset', 'asset_code'))), (code,)))


def _next_code(sid, kind, taken, tag='UP'):
    prefix = {'video': 'V', 'audio': 'A', 'slides': 'S', 'document': 'D'}.get(kind, 'X')
    for i in range(1, 99999):
        code = '%s-%s-%s%02d' % (tag, sid[:6], prefix, i)
        if code in taken:
            continue
        if _code_exists(code):
            continue
        taken.add(code)
        return code
    raise AppError('CONFLICT', '资产编号已用尽', 409)


def session_dir(sid):
    d = os.path.join(config.UPLOAD_DIR, sid)
    os.makedirs(d, exist_ok=True)
    return d


def _inside_upload(path):
    base = os.path.abspath(config.UPLOAD_DIR)
    return os.path.abspath(path or '').startswith(base + os.sep)


def register_one(sid, src_path, filename, fields=None, taken=None):
    """把一个已落盘的临时文件登记成 MediaAsset（不含预处理）。"""
    fields = fields or {}
    kind = fields.get('kind') or infer_kind(filename)[0]
    role = fields.get('role') or KIND_ALIASES.get(kind, ('document', 'other'))[1]
    if kind not in KIND_ALIASES:
        raise bad_request('kind 只能是 video / audio / slides / document')
    taken = taken or set()
    code = _next_code(sid, kind, taken)
    ext = os.path.splitext(filename)[1].lower()
    dest = os.path.join(session_dir(sid), code + ext)
    shutil.move(src_path, dest)
    size = os.path.getsize(dest)
    row = repo.create('MediaAsset', {
        'asset_code': code, 'kind': kind, 'role': role, 'path': os.path.abspath(dest),
        'origin': 'uploaded', 'state': '已登记', 'checksum': _sha256(dest),
        'session_id': sid,
    }, actor=config.AUDIT_ACTOR)
    row['size_bytes'] = size
    row['original_name'] = filename
    return row


def upload(sid, files, fields=None, auto=True, steps=None, force=False):
    """批量上传：先全部登记，再统一跑预处理。单个失败不影响其它文件。"""
    if not repo.get('Session', sid):
        raise not_found('场次不存在：%s' % sid)
    if not files:
        raise bad_request('没有收到文件（字段名用 files）')
    created, failed = [], []
    taken = set()
    for f in files:
        try:
            if f.get('size', 0) <= 0:
                raise AppError('EMPTY_FILE', '文件为空：%s' % f.get('filename'), 422)
            created.append(register_one(sid, f['path'], f.get('filename') or 'upload.bin',
                                        dict(fields or {}), taken))
        except Exception as exc:
            failed.append({'file': f.get('filename'), 'error': str(exc)})
    for row in created:
        try:
            repo.link('Session', sid, 'hasAsset', row['id'], actor=config.AUDIT_ACTOR)
        except Exception:
            pass
    runs = []
    if auto and created:
        for row in created:
            st = steps or STEPS_BY_KIND.get(row.get('kind'), ['probe'])
            try:
                runs.append({'asset': row['asset_code'], 'run': ingest.run(
                    sid, row['id'], st, actor=config.AUDIT_ACTOR, force=force)})
            except Exception as exc:
                runs.append({'asset': row['asset_code'], 'error': str(exc)})
    repo.audit(config.AUDIT_ACTOR, 'upload_assets', 'MediaAsset', None,
               {'session': sid, 'created': [r['asset_code'] for r in created],
                'failed': failed, 'auto': bool(auto)})
    if not created:
        # 一个文件都没落成时，别在 data/media/upload/ 下留一个空目录（会慢慢攒成"幽灵场次"）
        d = session_dir(sid)
        try:
            if os.path.isdir(d) and not os.listdir(d):
                os.rmdir(d)
        except Exception:
            pass
    created = [repo.get('MediaAsset', r['id']) or r for r in created]
    return {'created': created, 'failed': failed, 'runs': runs,
            'count': len(created), 'auto': bool(auto)}


def register_paths(sid, paths, kind=None, role=None, auto=False):
    """批量登记本机已有文件（不复制、不动文件，只记路径）。"""
    if not repo.get('Session', sid):
        raise not_found('场次不存在：%s' % sid)
    if not paths:
        raise bad_request('需要 paths（本机绝对路径数组）')
    created, failed, runs = [], [], []
    taken = set()
    for p in paths:
        p = (p or '').strip().strip('"')
        try:
            if not os.path.isfile(p):
                raise AppError('FILE_NOT_FOUND', '文件不存在：%s' % p, 404)
            k = kind or infer_kind(p)[0]
            code = _next_code(sid, k, taken, tag='IP')
            row = repo.create('MediaAsset', {
                'asset_code': code, 'kind': k, 'role': role or KIND_ALIASES.get(k, ('document', 'other'))[1],
                'path': os.path.abspath(p), 'origin': 'in_place', 'state': '已登记',
                'checksum': None, 'session_id': sid,
            }, actor=config.AUDIT_ACTOR)
            repo.link('Session', sid, 'hasAsset', row['id'], actor=config.AUDIT_ACTOR)
            created.append(row)
        except Exception as exc:
            failed.append({'path': p, 'error': str(exc)})
    if auto:
        for row in created:
            st = STEPS_BY_KIND.get(row.get('kind'), ['probe'])
            try:
                runs.append({'asset': row['asset_code'],
                             'run': ingest.run(sid, row['id'], st, actor=config.AUDIT_ACTOR)})
            except Exception as exc:
                runs.append({'asset': row['asset_code'], 'error': str(exc)})
    repo.audit(config.AUDIT_ACTOR, 'register_assets', 'MediaAsset', None,
               {'session': sid, 'paths': len(paths), 'created': [r['asset_code'] for r in created]})
    created = [repo.get('MediaAsset', r['id']) or r for r in created]
    return {'created': created, 'failed': failed, 'runs': runs, 'count': len(created)}


def preprocess_many(sid, ids=None, steps=None, force=False):
    """批量预处理；ids 为空则处理该场次全部资产。"""
    assets = repo.related('Session', sid, 'hasAsset')
    if ids:
        want = set(ids)
        assets = [a for a in assets if a['id'] in want or a.get('asset_code') in want]
    if not assets:
        raise not_found('该场次没有可处理的媒资')
    out = []
    for a in assets:
        st = steps or STEPS_BY_KIND.get(a.get('kind'), ['probe'])
        out.append({'asset': a['asset_code'], 'asset_id': a['id'],
                    'run': ingest.run(sid, a['id'], st, actor=config.AUDIT_ACTOR, force=force)})
    ok = all(x['run'].get('ok') for x in out)
    repo.audit(config.AUDIT_ACTOR, 'preprocess_batch', 'MediaAsset', None,
               {'session': sid, 'assets': [x['asset'] for x in out], 'ok': ok})
    return {'items': out, 'ok': ok, 'count': len(out)}


def _drop_derived(asset):
    """清掉该资产的派生目录（data/derived/<asset_code>）。

    记录被删/被解除登记后，这个目录就没有主人了；而派生目录是按 `asset_code` 命名的，
    重新登记会拿到新编号，所以留着也不会被复用——只会在磁盘上越堆越大
    （实测一次联调就留下 314 MB 的 16k 副本）。派生数据可随时重算，所以直接清。
    """
    code = asset.get('asset_code')
    if not code:
        return False
    d = os.path.join(config.DERIVED_DIR, code)
    if not os.path.isdir(d):
        return False
    try:
        shutil.rmtree(d, ignore_errors=True)
        return not os.path.isdir(d)
    except Exception:
        return False


def delete_many(sid, ids, hard=False, remove_files=True):
    """批量删除。

    只删除"上传副本"（origin=uploaded 且路径在上传目录内）。
    就地登记的原片只解除登记——删用户的源文件是不可逆的，这条守卫不能松。
    """
    if not ids:
        raise bad_request('需要 ids（资产 id 或 asset_code 列表）')
    want = set(ids)
    assets = [a for a in repo.related('Session', sid, 'hasAsset')
              if a['id'] in want or a.get('asset_code') in want]
    out, files_removed, kept = [], 0, []
    for a in assets:
        p = a.get('path') or ''
        removable = bool(remove_files and a.get('origin') == 'uploaded' and _inside_upload(p))
        res = repo.delete('MediaAsset', a['id'], config.AUDIT_ACTOR, hard=hard)
        deriv = _drop_derived(a)
        if removable and os.path.isfile(p):
            try:
                os.remove(p)
                files_removed += 1
            except Exception as exc:
                out.append({'asset': a.get('asset_code'), 'ok': False, 'error': '记录已删，文件删除失败：%s' % exc})
                continue
        elif res.get('file_removed') is False and p:
            kept.append(p)
        out.append({'asset': a.get('asset_code'), 'ok': True,
                    'file_removed': bool(removable), 'deregistered': bool(res.get('deregistered')),
                    'derived_removed': deriv})
    missing = [i for i in ids if i not in {a['id'] for a in assets} and i not in {a.get('asset_code') for a in assets}]
    # 上传副本清空后，场次目录自己也该消失——否则 data/media/upload/ 会攒满空目录
    d = session_dir(sid)
    try:
        if os.path.isdir(d) and not os.listdir(d):
            os.rmdir(d)
    except Exception:
        pass
    repo.audit(config.AUDIT_ACTOR, 'delete_assets', 'MediaAsset', None,
               {'session': sid, 'ids': list(ids), 'removed_files': files_removed, 'kept_files': kept})
    return {'items': out, 'count': len(out), 'files_removed': files_removed,
            'files_kept': kept, 'not_found': missing}


# ---------------- 课件（PPT/PDF）本地处理 ----------------
def slides_info(path):
    """取页数与每页标题：PPTX 是 zip+xml，PDF 用对象标记扫页数，都不需要第三方库。"""
    ext = os.path.splitext(path)[1].lower()
    info = {'format': ext.lstrip('.'), 'pages': None, 'titles': [], 'source': None}
    if not os.path.isfile(path):
        return dict(info, note='文件不存在')
    if ext == '.pptx':
        try:
            with zipfile.ZipFile(path) as z:
                names = [n for n in z.namelist() if re.match(r'ppt/slides/slide\d+\.xml$', n)]
                names.sort(key=lambda s: int(re.search(r'slide(\d+)\.xml$', s).group(1)))
                titles = []
                for n in names:
                    xml = z.read(n).decode('utf-8', 'replace')
                    texts = re.findall(r'<a:t>(.*?)</a:t>', xml, re.S)
                    title = texts[0].strip() if texts else ''
                    titles.append(re.sub(r'<[^>]+>', '', title)[:120])
                return dict(info, pages=len(names), titles=titles, source='zip:ppt/slides')
        except Exception as exc:
            return dict(info, note='pptx 解析失败：%s' % exc)
    if ext == '.pdf':
        try:
            with open(path, 'rb') as f:
                data = f.read()
            pages = len(re.findall(rb'/Type\s*/Page[^s]', data))
            if not pages:
                m = re.search(rb'/Count\s+(\d+)', data)
                pages = int(m.group(1)) if m else None
            return dict(info, pages=pages, source='pdf:/Type /Page',
                        note=None if pages else '未识别到页对象（可能是加密或扫描 PDF）')
        except Exception as exc:
            return dict(info, note='pdf 解析失败：%s' % exc)
    if ext == '.ppt':
        return dict(info, note='旧版 .ppt 需先另存为 .pptx 才能取页数')
    return dict(info, note='该格式不做页数解析')
