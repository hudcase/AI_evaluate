#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""perception.transcript — 转写导入

本地没有 ASR 引擎，所以转写按「外来一等公民」处理：SRT / JSON / TSV / 带时码纯文本
都能导入，导入后 audio 的 B1、B4、B6 与 video 的 C1 立刻可算。
这比硬塞一个跑不动的模型更接近评审现场的真实条件。
"""
import json
import re

import db
import repo

_TIME = re.compile(r'(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})')
_LOOSE = re.compile(r'\[?(\d{1,2}):(\d{2})(?::(\d{2}))?[,.]?(\d{0,3})\]?')


def _sec(m):
    h, mi, s, ms = m.groups() if len(m.groups()) == 4 else (0, m.group(1), m.group(2), m.group(3))
    return int(h) * 3600 + int(mi) * 60 + int(s) + int((ms or '0').ljust(3, '0')[:3]) / 1000.0


def parse_srt(text):
    out = []
    blocks = re.split(r'\n\s*\n', text.replace('\r\n', '\n').strip())
    for b in blocks:
        lines = [ln for ln in b.split('\n') if ln.strip()]
        if len(lines) < 2:
            continue
        ti = next((i for i, ln in enumerate(lines) if '-->' in ln), None)
        if ti is None:
            continue
        a, _, c = lines[ti].partition('-->')
        ma, mc = _TIME.search(a), _TIME.search(c)
        if not ma or not mc:
            continue
        body = ' '.join(lines[ti + 1:]).strip()
        role = 'unknown'
        if body.startswith('[') and ']' in body:
            tag = body[1:body.index(']')].lower()
            role = {'师': 'teacher', '教师': 'teacher', 't': 'teacher', 'teacher': 'teacher',
                    '生': 'student', '学生': 'student', 's': 'student', 'student': 'student'}.get(tag, 'unknown')
            body = body[body.index(']') + 1:].strip()
        out.append({'start_s': _sec(ma), 'end_s': _sec(mc), 'text': body, 'speaker_role': role})
    return out


def parse_json(text):
    data = json.loads(text)
    if isinstance(data, dict):
        data = data.get('utterances') or data.get('segments') or data.get('data') or []
    out = []
    for i, it in enumerate(data):
        s = it.get('start_s', it.get('start', it.get('begin')))
        e = it.get('end_s', it.get('end', it.get('stop')))
        if s is None:
            continue
        role = str(it.get('speaker_role') or it.get('speaker') or it.get('role') or 'unknown').lower()
        role = {'师': 'teacher', '教师': 'teacher', 't': 'teacher', '0': 'teacher',
                '生': 'student', '学生': 'student', 's': 'student', '1': 'student'}.get(role, role)
        if role not in ('teacher', 'student', 'unknown'):
            role = 'unknown'
        out.append({'start_s': float(s), 'end_s': float(e if e is not None else float(s) + 3.0),
                    'text': str(it.get('text') or it.get('content') or '').strip(), 'speaker_role': role})
    return out


def parse_tsv(text):
    out = []
    for ln in text.replace('\r\n', '\n').split('\n'):
        if not ln.strip() or ln.lower().startswith('start'):
            continue
        parts = ln.split('\t')
        if len(parts) < 3:
            continue
        try:
            s, e = float(parts[0]), float(parts[1])
        except ValueError:
            continue
        rest = parts[2:]
        role = 'unknown'
        if rest and rest[0] in ('teacher', 'student', 'unknown', '师', '生'):
            role = {'师': 'teacher', '生': 'student'}.get(rest.pop(0), rest.pop(0) if rest else 'unknown')
            role = role if role in ('teacher', 'student') else 'unknown'
        out.append({'start_s': s, 'end_s': e, 'text': ' '.join(rest).strip(), 'speaker_role': role})
    return out


def parse_text(text):
    """兜底：每行形如 `00:12:03 师 文本`，无时码的行并入上一条。"""
    out = []
    for ln in text.replace('\r\n', '\n').split('\n'):
        if not ln.strip():
            continue
        m = _LOOSE.match(ln.strip())
        if not m:
            if out:
                out[-1]['text'] += ' ' + ln.strip()
            continue
        s = _sec(m)
        rest = ln.strip()[m.end():].strip()
        role = 'unknown'
        for tag, val in (('教师', 'teacher'), ('老师', 'teacher'), ('师', 'teacher'),
                         ('学生', 'student'), ('学员', 'student'), ('生', 'student')):
            if rest.startswith(tag):
                role, rest = val, rest[len(tag):].strip(' :：')
                break
        out.append({'start_s': s, 'end_s': s + 3.0, 'text': rest, 'speaker_role': role})
    for i in range(len(out) - 1):
        out[i]['end_s'] = max(out[i]['start_s'] + 0.3, min(out[i]['end_s'], out[i + 1]['start_s']))
    return out


PARSERS = {'srt': parse_srt, 'json': parse_json, 'tsv': parse_tsv, 'txt': parse_text}


def detect(text):
    t = text.lstrip()
    if t.startswith('{') or t.startswith('['):
        return 'json'
    if '-->' in t[:400]:
        return 'srt'
    if '\t' in t.split('\n')[0]:
        return 'tsv'
    return 'txt'


def parse(text, fmt=None):
    fmt = fmt or detect(text)
    fn = PARSERS.get(fmt)
    if not fn:
        raise ValueError('不支持的转写格式 %s' % fmt)
    items = fn(text)
    items = [i for i in items if (i.get('text') or '').strip()]
    for i, it in enumerate(items):
        if it['end_s'] <= it['start_s']:
            it['end_s'] = it['start_s'] + 0.5
    return fmt, items


def han_count(text):
    return len(re.findall(r'[\u4e00-\u9fff0-9]', text or ''))


def _supersede(asset, actor):
    """同一媒资只保留一份有效转写：重新导入时把旧的软删，并清掉它的孤儿话语行。

    不这么做的话，同一节课反复导入会让 Utterance 越滚越多，B6 的
    "学生应答数"、说话人分离统计就会被历史副本重复计数。
    """
    olds = repo.list_('Transcript', {'media_asset_id': asset['id']}, limit=200)
    for o in olds:
        for u in repo.related('Transcript', o['id'], 'hasUtterance') or []:
            repo.delete('Utterance', u['id'], actor)
        db.execute('DELETE FROM abox_edge WHERE subject_class=%s AND subject_id=%s AND predicate=%s',
                   ('Transcript', o['id'], 'hasUtterance'))
        repo.delete('Transcript', o['id'], actor)
    return len(olds)


def ingest(asset, text, source='imported', fmt=None, model_version='', actor='local', state='候选'):
    """把转写文本落到 Transcript + Utterance，返回统计。"""
    fmt, items = parse(text, fmt)
    if not items:
        raise ValueError('未解析出任何话语片段，请检查时码格式')
    replaced = _supersede(asset, actor)
    tid = repo.new_id()
    tcode = 'T-%s-%s' % (asset.get('asset_code', 'A'),
                         int(db.scalar('SELECT COUNT(*) FROM e_transcript WHERE deleted_at IS NULL') or 0) + 1)
    words = sum(han_count(i['text']) for i in items)
    dur = float(asset.get('duration_s') or 0)
    out_of_range = [i for i in items if dur and i['end_s'] > dur + 1.0]
    tr = repo.create('Transcript', {
        'id': tid, 'transcript_code': tcode, 'media_asset_id': asset['id'], 'source': source,
        'model_version': model_version or fmt, 'language': 'zh',
        'word_count': words, 'state': state,
    }, actor)
    rows = []
    for i in items:
        rows.append((repo.new_id(), float(i['start_s']), float(i['end_s']), i['speaker_role'],
                     (i['text'] or '')[:8000], tid))
    db.executemany('INSERT INTO e_utterance (id, start_s, end_s, speaker_role, text, transcript_id) '
                   'VALUES (%s,%s,%s,%s,%s,%s)', rows)
    for r in rows:
        db.execute('INSERT IGNORE INTO abox_edge (subject_class, subject_id, predicate, object_class, object_id, ord) '
                   'VALUES (%s,%s,%s,%s,%s,%s)', ('Transcript', tid, 'hasUtterance', 'Utterance', r[0], 0))
    repo.audit(actor, 'import_transcript', 'Transcript', tid,
               {'format': fmt, 'segments': len(items), 'words': words})
    return {'transcript': tr, 'format': fmt, 'segments': len(items), 'word_count': words,
            'replaced_transcripts': replaced,
            'speakers': {'teacher': sum(1 for i in items if i['speaker_role'] == 'teacher'),
                         'student': sum(1 for i in items if i['speaker_role'] == 'student'),
                         'unknown': sum(1 for i in items if i['speaker_role'] == 'unknown')},
            'warnings': (['有 %d 段超出媒资时长 %.1fs，已照录但建议核对' % (len(out_of_range), dur)] if out_of_range else [])}
