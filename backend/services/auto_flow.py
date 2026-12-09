# -*- coding: utf-8 -*-
"""一键跑完一个域的评价全流程。

背景：评价引擎只负责"算分"，不负责产生输入。用户点「一键跑完音频域评价」时，如果
预处理、转写、判级、时段都没做，界面只会得到一屏"缺测"——看起来像按钮坏了。
这个模块把**能自动的步骤**串起来，并把**不能自动的**如实标出来，而不是假装跑完了。

顺序（audio）：预处理(probe/audio/vad) → 转写（缺就自动上云 ASR）→ 自动判级 →
             聚焦时段 → 逐项判定(B2/B4/B5) → 评价 → 指标覆盖清单
顺序（video）：预处理(probe/audio/vad/frames/mask/roi) → 评价 → 指标覆盖清单

三处刻意的设计：

1. **转写能自动就自动**。本机没有中文 ASR，但云端 Paraformer 已配置时，缺转写不该
   让人先去「上云任务」点两次再回来。这里直接建任务、发送、回填，并把回填的
   「候选」提为「已核对」——不这么做，后面 B1/B2/B6 一律拿不到句子。
   提级是**机器核对**，所以要留痕（audit + 步骤说明写「建议抽检」），不假装是人工核对。
2. **长时间任务放到后台线程**。89 分钟的课切片转写要 5–8 分钟，同步 HTTP 会把浏览器
   一直吊在那儿、也没法显示进度。`start()` 立刻返回 job_id，前端轮询 `status()`，
   每一步一产生就可见。
3. **B3 与 C1 不自动**：B3 的正式分按规范必须由目标听者给出（只有两份核对转写时才做
   proxy 代理），C1 权重 0 只做核查。所以一键跑完后会明确写出「这两项不在自动范围」，
   而不是让人以为是漏算了。
"""
import os
import threading
import time

import config
import db
import repo
from indicators import calculators
from services import audio_a, audio_auto, evaluate, media

# 后台任务表：进程内即可。任务是一次性动作，重启后重跑一遍就行，不值得入库。
_JOBS = {}
_LOCK = threading.Lock()
_JOB_KEEP = 40          # 最多保留多少个任务快照
_JOB_TTL = 3 * 3600     # 完成超过 3 小时的任务清掉

# 规范里明确「不作自动」的两项，一键跑完要如实写出来（不是漏算）
NOT_AUTO = {
    'audio': {
        'B3': 'B3 的正式分须由目标听者给出（只有两份已核对转写时才做带 proxy 标记的代理）',
        'C1': 'C1 权重 0，只做师生互证核查，不进 P；核查状态由 N_cand/N_conf 推出',
    }
}


# ---------------- 小工具 ----------------
def _has_wav(sid):
    """B2 要读 16 kHz 副本做逐句 F0；只有 VAD 产物不够。"""
    ana = calculators.audio_analysis(sid)
    if not ana:
        return False
    return os.path.isfile(os.path.join(config.DERIVED_DIR, ana.get('asset_code') or '', 'audio16k.wav'))


def _seg_count(sid):
    try:
        return len([s for s in repo.related('Session', sid, 'hasSegment')
                    if s.get('dimension') == 'focus'])
    except Exception:
        return 0


def _wav_of(asset):
    return os.path.join(config.DERIVED_DIR, asset.get('asset_code') or '', 'audio16k.wav')


def _frames_of(asset):
    return os.path.join(config.DERIVED_DIR, asset.get('asset_code') or '', 'frames')


def _num(v, d=1):
    try:
        return ('%.' + str(d) + 'f') % float(v)
    except (TypeError, ValueError):
        return '—'


# ---------------- 转写：能自动就自动 ----------------
def _promote_candidates(sid, note=None):
    """把「候选」转写提为「已核对」，让它参与计分。

    为什么要提级：`calculators.transcript_utterances` 只认「已核对 / 已冻结」，
    候选文本里的错字会一路算进语速与师生话语比，这条边界不能松。云端 ASR 回填的
    结果是候选，一键流程若停在这里，B1/B2/B6 全部为空——用户看到的就是"按钮没反应"。

    折中办法是**机器核对**：提级但留痕（audit 记 note、步骤里写「建议抽检」），
    不把机器结果说成人工核对。
    """
    n = 0
    for a in repo.related('Session', sid, 'hasAsset'):
        for t in repo.related('MediaAsset', a['id'], 'hasTranscript'):
            if t.get('state') != '候选':
                continue
            if not (t.get('word_count') or 0):
                continue
            repo.update('Transcript', t['id'], {'state': '已核对'}, config.AUDIT_ACTOR)
            repo.audit(config.AUDIT_ACTOR, 'check_transcript', 'Transcript', t['id'],
                       {'from': '候选', 'to': '已核对',
                        'note': note or '一键流程：机器转写自动核对（建议抽检）'})
            n += 1
    if n:
        calculators.clear_utterance_cache(sid)
    return n


def _asr_fill(sid, domain, note, allow_asr=True):
    """补齐转写。返回 (ok, detail, skipped)。

    skipped=True 表示"这不是失败，是缺外部输入"——界面标「等待」，不计入失败。
    """
    from services import cloud

    utts = calculators.transcript_utterances(sid)
    if utts:
        return True, '已有 %d 句已核对转写' % len(utts), True

    # 1) 上次已经回填过、只是没核对：直接提级，不再花几十分钟重跑一次 ASR
    n = _promote_candidates(sid)
    if n:
        utts = calculators.transcript_utterances(sid)
        if utts:
            return True, ('把 %d 份「候选」转写标为已核对（机器核对，建议抽检），现可用 %d 句'
                          % (n, len(utts))), False

    if not allow_asr:
        return False, '没有转写；本次未允许自动上云（导入 srt/vtt/json 后可重跑）', True

    if not cloud.configured():
        return False, ('没有可用转写，且云端 ASR 未配置（ONTO_CLOUD_BASE/KEY）——'
                       '本机不提供 ASR 推理。请导入 srt/vtt/json，或配置云端后重试'), True

    assets = [a for a in repo.related('Session', sid, 'hasAsset')
              if a.get('kind') in ('audio', 'video')]
    if not assets:
        return False, '该场次没有音视频媒资，转写无处挂载', True

    done, fails = [], []
    for a in assets:
        if not os.path.isfile(_wav_of(a)):
            fails.append('%s 没有 16 kHz 副本（预处理未成功）' % a.get('asset_code'))
            continue
        if [t for t in repo.related('MediaAsset', a['id'], 'hasTranscript')
                if (t.get('word_count') or 0)]:
            continue
        note('正在上云转写 %s（%s / %s）…' % (a.get('asset_code'), config.ASR_PROVIDER or 'auto',
                                            config.ASR_MODEL or '默认模型'), 25)
        try:
            task = cloud.create_task(sid, domain, 'asr',
                                     note='一键流程自动发起（%s）' % a.get('asset_code'),
                                     asset_id=a['id'])
        except Exception as exc:
            fails.append('%s 构造上云任务失败：%s' % (a.get('asset_code'), str(exc)[:140]))
            continue
        if task.get('state') == '未配置':
            fails.append('%s 未配置云端' % a.get('asset_code'))
            continue
        t0 = time.time()
        try:
            r = cloud.send_task(task['id'],
                                progress=lambda ev: note(ev.get('msg') or '上云转写中…', 30))
        except Exception as exc:
            fails.append('%s 发送失败：%s' % (a.get('asset_code'), str(exc)[:140]))
            continue
        st = r.get('state')
        ap = r.get('applied') or {}
        if st != '已回填':
            fails.append('%s 转写未完成（%s）：%s'
                         % (a.get('asset_code'), st, (r.get('error') or '')[:120]))
            continue
        if ap.get('error'):
            fails.append('%s 回填失败：%s' % (a.get('asset_code'), str(ap['error'])[:120]))
            continue
        cov = (ap.get('coverage') or {}).get('ratio')
        done.append('%s %s 句%s（%.0f 秒）' % (
            a.get('asset_code'), ap.get('segments') or 0,
            '，时码覆盖 %.0f%%' % (cov * 100) if cov else '',
            time.time() - t0))

    n = _promote_candidates(sid)
    utts = calculators.transcript_utterances(sid)
    if utts:
        msg = '云端 ASR 完成：%s；已提为可计分转写 %d 份、共 %d 句（机器核对，建议抽检。' \
              '转写与音频同源误差，B1/B6 的数字随识别质量走）' % ('；'.join(done) or '沿用已有', n, len(utts))
        if fails:
            msg += '｜未完成：' + '；'.join(fails)
        return True, msg, False
    return False, '云端 ASR 没拿到可用转写：%s' % ('；'.join(fails) or '返回里没有句子'), True


# ---------------- 主流程 ----------------
def run(sid, domain='audio', actor=None, force_preprocess=False,
        on_step=None, on_note=None, allow_asr=True):
    """跑完一个域。每一步都回调 on_step（前端据此实时显示），返回 steps 汇总。"""
    actor = actor or config.AUDIT_ACTOR
    steps = []
    t_all = time.time()

    def note(text, pct=None):
        if on_note:
            try:
                on_note(text, pct)
            except Exception:
                pass

    def add(step, ok, detail, skipped=False):
        item = {'step': step, 'ok': bool(ok), 'skipped': bool(skipped), 'detail': detail}
        steps.append(item)
        if on_step:
            try:
                on_step(item)
            except Exception:
                pass
        return item

    assets = repo.related('Session', sid, 'hasAsset')
    if domain == 'audio':
        media_ids = [a['id'] for a in assets if a.get('kind') in ('audio', 'video')]
        media_steps = ['probe', 'audio', 'vad']
    else:
        media_ids = [a['id'] for a in assets if a.get('kind') == 'video']
        media_steps = None

    # ---- 1) 预处理 ----
    if not media_ids:
        add('预处理', False, '该场次没有%s媒资：先在「媒资与预处理」上传并登记'
            % ('音视频' if domain == 'audio' else '视频'), skipped=True)
    elif domain == 'audio' and calculators.audio_analysis(sid) and _has_wav(sid) and not force_preprocess:
        add('预处理', True, '已有 VAD 与 16 kHz 副本，跳过', skipped=True)
    elif domain == 'video' and not force_preprocess and all(os.path.isdir(_frames_of(a)) for a in assets
                                                            if a['id'] in media_ids):
        add('预处理', True, '已有抽帧产物，跳过', skipped=True)
    else:
        note('预处理：探测 → 16 kHz 副本 → VAD（视频另加抽帧/打码/ROI）…', 12)
        t0 = time.time()
        try:
            r = media.preprocess_many(sid, media_ids, media_steps, force=force_preprocess)
            names = []
            for x in r.get('items') or []:
                run_ = x.get('run') or {}
                names.append('%s %s' % (x.get('asset'), '完成' if run_.get('ok') else '失败'))
            add('预处理', r.get('ok'), '%.1f 秒：%s' % (time.time() - t0, '、'.join(names) or '无产出'))
        except Exception as exc:
            add('预处理', False, '预处理失败：%s' % str(exc)[:180])

    # ---- 2) 转写 ----
    utts = calculators.transcript_utterances(sid)
    if utts:
        if domain == 'audio':
            add('转写', True, '已有 %d 句已核对转写，跳过' % len(utts), skipped=True)
        else:
            add('转写', True, '视频域不需要', skipped=True)
    elif domain != 'audio':
        add('转写', False, '视频域不需要转写', skipped=True)
    else:
        note('转写：检查候选 / 上云 ASR…', 20)
        ok, detail, skipped = _asr_fill(sid, domain, note, allow_asr=allow_asr)
        add('转写', ok, detail, skipped=skipped)
        utts = calculators.transcript_utterances(sid)

    # ---- 3) 自动判级（A 的 a_j / c_jk）----
    if domain == 'audio' and utts:
        note('自动判级：按目标与检查点扫转写…', 45)
        try:
            r = audio_a.run_auto(sid, actor)
            got = r.get('results') or []
            ok_n = len([x for x in got if x.get('grade') is not None])
            add('自动判级', True, '写入 %s 条证据，可判 %s 项（人工判定永远优先）'
                % (r.get('created'), ok_n))
        except Exception as exc:
            add('自动判级', False, '自动判级失败：%s' % str(exc)[:180])
    elif domain == 'audio':
        add('自动判级', False, '没有转写，判不了目标是否讲到', skipped=True)
    else:
        add('自动判级', True, '视频域不需要', skipped=True)

    # ---- 4) 聚焦时段（F 的来源，也是 B2/B4/B5 的分层依据）----
    if domain == 'audio':
        n_seg = _seg_count(sid)
        if n_seg:
            add('聚焦时段', True, '已有 %d 段 R/O/M，跳过' % n_seg, skipped=True)
        else:
            note('聚焦时段：按 10 分钟窗切「有教师讲授」的段…', 55)
            try:
                sug = audio_a.suggest_segments(sid)
                rows = [{'label': x.get('label') or 'R', 'start_s': x['start_s'],
                         'end_s': x['end_s'], 'note': x.get('note')} for x in (sug.get('rows') or [])]
                if rows:
                    audio_a.save_segments(sid, rows, actor)
                    add('聚焦时段', True, '切出 %d 段并默认标 R（离题段请在 A 面板改 O、无关改 M）'
                        % len(rows))
                else:
                    add('聚焦时段', False, '没切出「有教师讲授」的时段：%s'
                        % (sug.get('reason') or '音频太短或没有语音'), skipped=True)
            except Exception as exc:
                add('聚焦时段', False, '自动切段失败：%s' % str(exc)[:180])
    else:
        add('聚焦时段', True, '视频域不需要', skipped=True)

    # ---- 5) 逐项判定：B2/B4/B5 规则基线（B3 只做代理）----
    if domain == 'audio' and utts:
        note('逐项判定：B2 音高突出 / B4 流畅性 / B5 解释行为…', 68)
        t0 = time.time()
        try:
            r = audio_auto.run(sid, actor=actor)
            items = r.get('items') or []
            done = [i for i in items if i.get('state') == 'auto']
            kept = [i for i in items if i.get('state') == 'kept_manual']
            miss = [i for i in items if i.get('state') in ('empty', 'rejected')]
            parts = []
            if done:
                parts.append('自动判定 ' + '、'.join('%s %d 行' % (i['code'], i['rows']) for i in done))
            if kept:
                parts.append('保留人工 ' + '、'.join(i['code'] for i in kept))
            if miss:
                parts.append('留空 ' + '；'.join('%s：%s' % (i['code'], (i.get('detail') or '')[:70])
                                                for i in miss))
            add('逐项判定', bool(done or kept),
                '（%.1f 秒）%s' % (time.time() - t0, '｜'.join(parts) or '没有可判的项'))
        except Exception as exc:
            add('逐项判定', False, '自动判定失败：%s' % str(exc)[:180])
    elif domain == 'audio':
        add('逐项判定', False, '没有转写，B2/B4/B5 判不了', skipped=True)
    else:
        add('逐项判定', True, '视频域不需要', skipped=True)

    # ---- 6) 评价（唯一一步真正算分）----
    # 重算前把库里的旧分记下来。为什么要这个：同一份转写 + 同一组参数必然算出同一个分，
    # 界面若只显示"本次结果"，用户看到数字没变就会以为按钮只是把旧结果读了一遍。
    # 有「上次 → 本次」的对照，才能证明"重算了，而且结果是一致/变化了多少"。
    prev = {}
    try:
        for r in repo.list_('IndicatorResult', {'session_id': sid, 'domain': domain}, limit=200):
            prev[r.get('indicator_code')] = r.get('score')
    except Exception:
        prev = {}
    note('评价：取数 → 门禁 → 折分 → 覆盖率…', 88)
    try:
        res = evaluate.evaluate_session(sid, domain, actor=actor, persist=True)
        c = res.get('composite') or {}
        add('评价', True, '覆盖率 C=%s，加权分 %s=%s'
            % (c.get('coverage_c'), 'P' if domain == 'audio' else 'W', c.get('total_w')))
    except Exception as exc:
        add('评价', False, '计算失败：%s' % str(exc)[:180])
        res = {'composite': {}, 'results': []}

    # ---- 7) 覆盖清单：谁出了分、谁没出、为什么 ----
    results = res.get('results') or []
    if results:
        na = NOT_AUTO.get(domain) or {}
        scored, missing, held = [], [], []
        for r in results:
            code = r.get('indicator_code')
            if r.get('availability') == 'scored':
                scored.append('%s %s' % (code, _num(r.get('score'), 1)))
            elif code in na:
                # 按规范本来就不自动的两项单独说，不混进「未出分」——
                # 混进去会让人以为是一键流程漏算了（B3 会被列两遍）。
                held.append(code)
            else:
                why = (r.get('empty_reason') or r.get('coverage_note') or '').strip()
                missing.append('%s（%s%s）' % (code, r.get('availability') or '空',
                                               '：' + why[:56] if why else ''))
        detail = '已出分：' + ('、'.join(scored) or '无')
        if missing:
            detail += '｜未出分：' + '、'.join(missing)
        if held:
            detail += '｜按规范不作自动：' + '；'.join('%s——%s' % (c, na[c]) for c in held)
        add('指标覆盖', True, detail)

    return {'steps': steps, 'elapsed_s': round(time.time() - t_all, 1),
            'composite': res.get('composite') or {}, 'results': results,
            # 本次重算的凭据：时间 + 与上次的逐项对照，界面据此证明"不是把库里旧结果摆出来"
            'ran_at': time.strftime('%Y-%m-%d %H:%M:%S'),
            'changes': _changes(results, prev),
            'first_run': not prev,
            'ok': all(s['ok'] or s['skipped'] for s in steps)}


def _changes(results, prev):
    """逐项对比「上次库里的分」与「本次算出的分」。

    同输入必同输出，所以「无变化」是常态、也是正确结果；有变化说明上游（转写/明细/时段/
    参数）动过。这里只说事实，不解释原因——原因在各项的 comment 里。
    """
    out = []
    for r in results or []:
        code = r.get('indicator_code')
        old, new = prev.get(code), r.get('score')
        if code not in prev:
            tag = '首次'
        elif old is None and new is None:
            tag = '两次数值相同（都为空）'
        elif old is None:
            tag = '由空变为有分'
        elif new is None:
            tag = '本次为空'
        elif abs(float(old) - float(new)) < 0.05:
            tag = '无变化'
        else:
            tag = '%+.1f' % (float(new) - float(old))
        out.append({'code': code, 'before': old, 'after': new, 'tag': tag,
                    'availability': r.get('availability')})
    return out


# ---------------- 后台任务 ----------------
def _prune():
    now = time.time()
    dead = [k for k, j in _JOBS.items()
            if j.get('state') != 'running' and (now - (j.get('t0') or now)) > _JOB_TTL]
    for k in dead:
        _JOBS.pop(k, None)
    if len(_JOBS) > _JOB_KEEP:
        for k in sorted(_JOBS, key=lambda x: _JOBS[x].get('t0') or 0)[:len(_JOBS) - _JOB_KEEP]:
            if _JOBS[k].get('state') != 'running':
                _JOBS.pop(k, None)


def start(sid, domain='audio', actor=None, force_preprocess=False, allow_asr=True):
    """起一个后台任务，立刻返回快照。长转写（>10 分钟）也不会把 HTTP 请求吊死。"""
    jid = 'AJ-%s-%s' % (time.strftime('%Y%m%d%H%M%S'), repo.new_id()[:6])
    job = {'id': jid, 'session_id': sid, 'domain': domain, 'state': 'running',
           'started_at': time.strftime('%Y-%m-%d %H:%M:%S'), 't0': time.time(),
           'elapsed_s': 0, 'pct': 3, 'note': '准备中…', 'steps': [],
           'result': None, 'error': None}
    with _LOCK:
        _prune()
        _JOBS[jid] = job
    threading.Thread(target=_job_main, name='auto-flow-%s' % domain,
                     args=(jid, sid, domain, actor, force_preprocess, allow_asr),
                     daemon=True).start()
    return public(jid)


def _job_main(jid, sid, domain, actor, force_preprocess, allow_asr):
    job = _JOBS.get(jid) or {}

    def push(item):
        with _LOCK:
            job.setdefault('steps', []).append(item)
            job['pct'] = min(95, 8 + 12 * len(job['steps']))
            job['elapsed_s'] = round(time.time() - (job.get('t0') or time.time()), 1)

    def note(text, pct=None):
        with _LOCK:
            job['note'] = text
            if pct:
                job['pct'] = max(int(job.get('pct') or 0), int(pct))

    try:
        res = run(sid, domain, actor=actor, force_preprocess=force_preprocess,
                  on_step=push, on_note=note, allow_asr=allow_asr)
        with _LOCK:
            job.update(state='done', pct=100, note='完成', result=res,
                       elapsed_s=res.get('elapsed_s') or job.get('elapsed_s'))
    except Exception as exc:
        with _LOCK:
            job.update(state='error', note='失败', error=str(exc)[:400],
                       elapsed_s=round(time.time() - (job.get('t0') or time.time()), 1))
    finally:
        # 后台线程自带一条连接（db 用 threading.local），跑完要还回去
        try:
            db.close()
        except Exception:
            pass


def public(jid):
    """对外快照：不带 t0 这种内部字段，也避免调用方直接改到运行中的 dict。"""
    job = _JOBS.get(jid)
    if not job:
        return None
    with _LOCK:
        out = {k: v for k, v in job.items() if k != 't0'}
        out['steps'] = [dict(s) for s in job.get('steps') or []]
        out['elapsed_s'] = out.get('elapsed_s') or round(time.time() - (job.get('t0') or time.time()), 1)
        return out


def status(jid):
    j = public(jid)
    if not j:
        return {'id': jid, 'state': 'lost', 'steps': [], 'pct': 0,
                'note': '任务快照已失效（服务重启过），请重新点一次', 'result': None}
    return j
