#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""services.ingest — 本地预处理

每一步都落一条 IngestJob，前端能看见「哪一步跑了、跑了多久、产出在哪、为什么跳过」。
失败不抛给用户看栈，而是把 stderr 摘要写进 message——现场排障靠这个。

产物目录：
  data/derived/<asset_code>/audio16k.wav        16 kHz 单声道副本（ASR/分析用）
  data/derived/<asset_code>/audio_analysis.json VAD、停顿、F0
  data/derived/<asset_code>/frames/             抽帧（原始画面）
  data/derived/<asset_code>/frames_masked/      打码帧（唯一允许上云的画面）
  data/derived/<asset_code>/roi/                固定几何 ROI + APPROVED.json
"""
import json
import os
import time

import config
import db
import repo
from errors import AppError
from ontology import loader
from perception import audio as pa
from perception import frames as pf
from perception import probe as pp


def _dir(asset):
    d = os.path.join(config.DERIVED_DIR, asset.get('asset_code') or asset['id'])
    os.makedirs(d, exist_ok=True)
    return d


def _job(asset, step):
    jid = repo.new_id()
    db.execute('INSERT INTO e_ingest_job (id, step, state, media_asset_id) VALUES (%s,%s,%s,%s)',
               (jid, step, '运行', asset['id']))
    db.execute('INSERT IGNORE INTO abox_edge (subject_class, subject_id, predicate, object_class, object_id, ord) '
               'VALUES (%s,%s,%s,%s,%s,%s)', ('MediaAsset', asset['id'], 'hasJob', 'IngestJob', jid, 0))
    return jid


def _finish(jid, state, message='', output=None):
    db.execute('UPDATE e_ingest_job SET state=%s, message=%s, output=%s WHERE id=%s',
               (state, message[:2000], json.dumps(output or {}, ensure_ascii=False) if output else None, jid))


STEPS = ['probe', 'audio', 'vad', 'frames', 'mask', 'roi']
DOC_KINDS = ('slides', 'document')


def run(sid, asset_id, steps=None, actor='local', force=False):
    asset = repo.get('MediaAsset', asset_id)
    if not asset:
        raise AppError('NOT_FOUND', '媒体资产不存在', 404)
    if asset.get('session_id') != sid:
        raise AppError('BAD_REQUEST', '该资产不属于场次 %s' % sid, 400)
    steps = steps or STEPS
    d = _dir(asset)
    done = []
    for step in steps:
        jid = _job(asset, step)
        t0 = time.time()
        try:
            out = _run_step(step, asset, d, force)
        except Exception as exc:
            _finish(jid, '失败', '%s' % exc)
            done.append({'step': step, 'state': '失败', 'message': str(exc)})
            break
        state = '跳过' if out.get('skipped') else '完成'
        _finish(jid, state, out.get('message', ''), out)
        done.append({'step': step, 'state': state, 'message': out.get('message', ''),
                     'elapsed_s': round(time.time() - t0, 2), 'output': out})
    ok = all(x['state'] in ('完成', '跳过') for x in done)
    repo.update('MediaAsset', asset_id, {'state': '预处理完成' if ok else '预处理失败'}, actor)
    repo.audit(actor, 'run_preprocess', 'MediaAsset', asset_id, {'steps': [x['step'] for x in done], 'ok': ok})
    return {'steps': done, 'ok': ok, 'derived_dir': d}


def _run_step(step, asset, d, force):
    path = asset.get('path') or ''
    if asset.get('kind') in DOC_KINDS:
        return _doc_step(step, asset, d)
    if step == 'probe':
        info = pp.probe(path)
        # 只写探测到值的字段：探测降级（ffprobe/ffmpeg 都拿不到头信息，只剩扩展名）时
        # 不能把库里已有的时长/采样率/声道清成 NULL——那会让「再次跑一遍」比不跑更糟。
        upd = {'state': '已探测'}
        for k in ('duration_s', 'sample_rate', 'channels', 'fps', 'width', 'height'):
            if info.get(k) is not None:
                upd[k] = info[k]
        repo.update('MediaAsset', asset['id'], upd, 'engine')
        return dict(info, message='探测来源：%s' % info.get('source'))

    if step in ('audio', 'vad'):
        if asset.get('kind') not in ('audio', 'video'):
            return {'skipped': True, 'message': '非音视频资产，跳过音频处理'}
        wav = os.path.join(d, 'audio16k.wav')
        if not pa.available():
            return {'skipped': True, 'message': 'numpy 不可用，无法做音频分析'}
        if step == 'audio':
            pa.extract(path, wav)
            return {'wav': wav, 'message': '已抽取 16 kHz 单声道副本'}
        if not force and os.path.isfile(os.path.join(d, 'audio_analysis.json')):
            with open(os.path.join(d, 'audio_analysis.json'), encoding='utf-8') as f:
                ana = json.load(f)
            # 参数集换了版本就必须重算：帧长/步长/门限都从参数集来，沿用旧产物会
            # 出现「参数集写着 40 ms、库里的产物是 25 ms 算的」这种对不上的情况。
            old_pv = ((ana.get('method') or {}).get('paramset_version'))
            if old_pv != loader.get().paramset_version:
                ana = None
        else:
            ana = None
        if not ana:
            if not os.path.isfile(wav):
                wav = pa.extract(path, wav)
            tau = float(loader.get().params['audio']['long_pause_tau_s'])
            ana = pa.analyze(wav, tau=tau)
            pa.write_json(ana, os.path.join(d, 'audio_analysis.json'))
        msg = '语音 %.1fs/%.1fs，长停顿 %d 次，F0 参照 %s Hz' % (
            ana.get('speech_total_s') or 0, ana.get('duration_s') or 0,
            ana.get('long_pauses') or 0, (ana.get('f0') or {}).get('ref_hz'))
        return dict(ana, message=msg)

    if asset.get('kind') != 'video':
        return {'skipped': True, 'message': '非视频资产，跳过画面处理'}

    if step == 'frames':
        interval = float(loader.get().params['ingest']['frame_sample_interval_s'])
        fdir = os.path.join(d, 'frames')
        got = pf.extract(path, fdir, interval_s=interval)
        if len(got) > 400:
            got = got[::max(1, len(got) // 400)]
        return {'frames': len(got), 'dir': fdir, 'interval_s': interval,
                'message': '每 %.0f 秒一帧，共 %d 帧' % (interval, len(got))}

    if step == 'mask':
        fdir = os.path.join(d, 'frames')
        if not os.path.isdir(fdir) or not os.listdir(fdir):
            return {'skipped': True, 'message': '尚未抽帧，先执行 frames'}
        paths = [os.path.join(fdir, f) for f in sorted(os.listdir(fdir))]
        rep = pf.mask_faces(paths, os.path.join(d, 'frames_masked'))
        with open(os.path.join(d, 'mask_report.json'), 'w', encoding='utf-8') as f:
            json.dump(rep, f, ensure_ascii=False, indent=1)
        return dict(rep, message='打码 %d 帧、%d 张人脸；ok=%s' % (rep.get('frames', 0), rep.get('faces', 0), rep.get('ok')))

    if step == 'roi':
        seg = float(loader.get().params['ingest']['frame_sample_interval_s'])
        out = pf.roi_crop(path, os.path.join(d, 'roi'), segment_s=int(seg))
        out['approved'] = pf.roi_approved(os.path.join(d, 'roi'))
        out['message'] = 'ROI %d 帧；上云放行需人工确认（当前 %s）' % (
            out.get('frames', 0), '已确认' if out['approved'] else '未确认')
        return out

    raise AppError('BAD_REQUEST', '未知步骤 %s' % step, 400)


def _doc_step(step, asset, d):
    """课件（PPT/PDF）与文档的本地处理。

    课件分两层：`probe` 只取页数与首页标题；`slides` 再抽**文本层**写 `slides_text.json`
    （PDF 用 pdfium、PPTX 用 zip+xml，都是本地活）。抽不到文字的页才需要云端 OCR——
    这一步不联网，联网发生在「上云清单」点发送的时候。
    """
    from services import media
    kind, path = asset.get('kind'), asset.get('path') or ''
    if step not in ('probe', 'slides', 'document'):
        return {'skipped': True, 'message': '课件/文档不做「%s」步骤' % step}
    if not os.path.isfile(path):
        raise RuntimeError('文件不存在：%s' % path)
    size = os.path.getsize(path)
    if kind == 'slides':
        info = media.slides_info(path)
        msg = '课件 %s：%s 页%s' % (info.get('format'), info.get('pages') or '未知',
                                 ('；首页标题「%s」' % info['titles'][0]) if info.get('titles') else
                                 ('；%s' % info['note'] if info.get('note') else ''))
        if step in ('probe', 'slides'):
            with open(os.path.join(d, 'slides.json'), 'w', encoding='utf-8') as f:
                json.dump(dict(info, size_bytes=size), f, ensure_ascii=False, indent=1)
        if step == 'slides':
            # 文本层是 A5 念读判据的原料：抽到了就不必上云，抽不到才把页面渲染后送 OCR。
            try:
                from perception import slides as slides_txt
                ext = slides_txt.extract(path)
                with open(os.path.join(d, 'slides_text.json'), 'w', encoding='utf-8') as f:
                    json.dump({k: ext[k] for k in ('format', 'source', 'pages_total', 'text_pages',
                                                   'image_pages', 'text_chars', 'note', 'pages')},
                              f, ensure_ascii=False, indent=1)
                msg += '；文本层 %d/%d 页、%d 字' % (ext['text_pages'], ext['pages_total'] or 0,
                                                   ext['text_chars'])
                if ext['image_pages']:
                    msg += '；%d 页需 OCR（页 %s）' % (
                        len(ext['image_pages']),
                        '、'.join(str(x) for x in ext['image_pages'][:8]))
            except Exception as exc:
                msg += '；文本层抽取失败：%s' % str(exc)[:160]
    else:
        lines = 0
        try:
            with open(path, 'r', encoding='utf-8', errors='replace') as f:
                lines = sum(1 for _ in f)
        except Exception:
            lines = None
        info = {'format': os.path.splitext(path)[1].lstrip('.'), 'size_bytes': size, 'lines': lines}
        msg = '文档 %s：%.1f KB%s' % (info['format'], size / 1024.0,
                                   '，%d 行' % lines if lines else '')
        if step in ('probe', 'document'):
            with open(os.path.join(d, 'document.json'), 'w', encoding='utf-8') as f:
                json.dump(info, f, ensure_ascii=False, indent=1)
    if step == 'probe':
        repo.update('MediaAsset', asset['id'], {'state': '已探测'}, 'engine')
    return dict(info, message=msg)


def manifest(sid, actor='local'):
    """上云清单：八项逐条给出 ok / blocked / skip 与缺什么。"""
    onto = loader.get()
    sess = repo.get('Session', sid)
    assets = repo.related('Session', sid, 'hasAsset')
    items = []

    def add(name, state, detail='', blocked_by=None):
        items.append({'item': name, 'state': state, 'detail': detail, 'blocked_by': blocked_by})

    audio_assets = [a for a in assets if a.get('kind') in ('audio', 'video')]
    video_assets = [a for a in assets if a.get('kind') == 'video']
    doc_assets = [a for a in assets if a.get('kind') in DOC_KINDS]
    if not assets:
        return {'session': sess, 'items': [], 'ready': False,
                'blocked_by': ['未挂载任何媒资']}

    av_probed = all(a.get('state') in ('已探测', '预处理完成', '已上云') and a.get('duration_s')
                    for a in audio_assets)
    doc_probed = all(a.get('state') in ('已探测', '预处理完成', '已上云') for a in doc_assets)
    add('媒资已探测', 'ok' if (av_probed and doc_probed) else 'blocked',
        '%d 个资产（音视频 %d / 课件文档 %d）' % (len(assets), len(audio_assets), len(doc_assets)),
        None if (av_probed and doc_probed) else
        '有资产未完成探测（音视频缺时长 / 课件文档缺解析），先执行 probe')
    add('16 kHz 单声道副本', 'ok' if any(os.path.isfile(os.path.join(_dir(a), 'audio16k.wav')) for a in audio_assets) else 'blocked',
        'ASR 与分析用', None if audio_assets else '没有音视频资产')
    add('原音保留（48 kHz 或源采样）', 'ok' if any((a.get('sample_rate') or 0) >= 44100 for a in audio_assets) else 'warn',
        '声学复核与盲听必须用原音，副本不能替代')
    trs = []
    for a in audio_assets:
        for t in repo.related('MediaAsset', a['id'], 'hasTranscript'):
            trs.append(t)
    checked = [t for t in trs if t.get('state') in ('已核对', '已冻结')]
    pending = [t for t in trs if t.get('state') == '候选']
    if checked:
        add('转写', 'ok', '%d 份已核对，可参与计分' % len(checked))
    elif pending:
        add('转写', 'warn', '有 %d 份候选转写（未核对），计分不会采用' % len(pending),
            '到「证据与复核」核对候选转写；候选不参与计分')
    else:
        add('转写', 'blocked', '无本地 ASR 时用导入转写补位',
            '未导入任何转写；B1/B4/B6 与 C1 无法计算')
    add('抽帧', 'ok' if any(os.path.isdir(os.path.join(_dir(a), 'frames')) for a in video_assets) else (
        'skip' if not video_assets else 'blocked'), '证据定位用',
        None if not video_assets else '尚未抽帧')
    masked_ok = []
    for a in video_assets:
        rp = os.path.join(_dir(a), 'mask_report.json')
        if os.path.isfile(rp):
            with open(rp, encoding='utf-8') as f:
                masked_ok.append(bool(json.load(f).get('ok')))
    add('人脸打码', 'ok' if masked_ok and all(masked_ok) else ('skip' if not video_assets else 'blocked'),
        '打码未 ok 的画面不得上云',
        None if (masked_ok and all(masked_ok)) else ('cv2/人脸模型不可用或存在失败帧' if video_assets else None))
    roi_ok = [pf.roi_approved(os.path.join(_dir(a), 'roi')) for a in video_assets]
    roi_state = 'ok' if (roi_ok and all(roi_ok)) else ('skip' if not video_assets else 'blocked')
    add('ROI 人工确认', roi_state,
        'ROI 不做人脸检测，因此必须人工确认后才放行',
        '缺 APPROVED.json（调用 /roi/approve 确认）' if roi_state == 'blocked' else None)
    add('机构脱敏规则', 'warn', '规则脱敏不做通用 NER，人名/单位名仍需人工过一遍')

    # warn 是"能继续，但请知悉"（如源采样仅 16 kHz），只有 blocked 才阻断上云
    ready = all(i['state'] in ('ok', 'skip', 'warn') for i in items)
    blocked = [i['blocked_by'] for i in items if i['state'] == 'blocked' and i['blocked_by']]
    return {'session': sess, 'items': items, 'ready': ready, 'blocked_by': blocked,
            'note': '清单目的不是"能不能传"，而是"传之前缺什么"；缺项一律如实标出，不静默通过。'}
