#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tools/make_demo_media.py — 生成演示用音频与配套转写

不是"假数据糊弄"，而是：合成一段结构已知的音频（11 个 30 s 窗，每窗 15 s 发声、
15 s 静音），配一份与之一致的转写，这样 B1 的净语速、B6 的邀答比例、
C1 的话轮结构都能被独立复核——评审时对着波形数一遍就知道系统算得对不对。

用法：
    python backend/tools/make_demo_media.py [--out DIR]
产出：
    <out>/demo_session.wav    16 kHz 单声道
    <out>/demo_session.json   话语级转写（直接走「导入转写」接口）
"""
import argparse
import json
import math
import os
import wave

try:
    import numpy as np
except ImportError:
    raise SystemExit('需要 numpy（vendor/numpy 应随项目携带）')

SR = 16000
WINDOW = 30.0
SPEECH = 15.0
N_WIN = 11

# 每窗三段话：教师提问 + （学员应答 | 教师自答）+ 教师补一句
Q = [
    ('为什么我们要先把办公需求组织成可以复用并且能反复运行的工作流', True),
    ('做这个经费报表的时候第一步的输入应该放哪一类材料和凭证呢', True),
    ('大家看这一页列出来的四个筛选维度分别是什么并且各自管什么', True),
    ('如果这次输出漏掉了一次报销我们要怎么补进来并且重新核对', True),
    ('谁愿意来试着说一下这个工作流的第二步具体应该怎么走呢', True),
    ('这里我说的可逆性具体指的是什么情况请举一个例子来说明', False),
    ('那我们把总预算表和三次报销材料放在一起逐项地对比一下', False),
    ('这个执行权限边界和临时任务之间的区别主要体现在哪里呢', False),
    ('接下来我们看连接器是怎么一步一步地把邮箱接入进来的', False),
    ('这个例子说明了什么样的适用条件以及运行上有什么限制', False),
    ('最后我们一起回顾一下今天讲的三条主线内容和几个关键结论', False),
]
A_STUDENT = ['应该先把输入的来源和处理的步骤都说清楚', '我觉得应该是总预算表这一份材料',
             '可靠性经济性独有性和探索性四个维度', '从原始凭证里回查然后把金额补进去',
             '先把数据清洗一遍然后再做汇总统计']
A_TEACHER = ['对的这就是目标和活动对齐的关键点', '嗯我们顺着这个思路继续往下看就清楚了',
             '记住这四个关键词后面还会反复用到', '对而且必须能够追溯到原始凭证上去',
             '很好那我们接着看后面一段的具体内容']
NOTE_L = ['这一页的记录很关键大家先把它完整地记下来', '记住这个先后顺序后面还会反复地用到它',
          '页面上都有标注可以对照着一起看一下', '这里先停一下想清楚了我们再往下走',
          '看右下角的表格和上面的结论做个对照']
NOTE_S = ['看第三页', '记一下这点', '注意这个顺序', '看标注', '往前翻一页']


def synth():
    total = int(N_WIN * WINDOW * SR)
    x = np.zeros(total, dtype=np.float32)
    rng = np.random.default_rng(20261206)
    t_axis = np.arange(int(SPEECH * SR)) / SR
    for w in range(N_WIN):
        base = int(w * WINDOW * SR)
        n = int(SPEECH * SR)
        f0 = 128 + 9 * (w % 5)
        sig = (0.55 * np.sin(2 * math.pi * f0 * t_axis)
               + 0.22 * np.sin(2 * math.pi * 2 * f0 * t_axis + 0.7)
               + 0.10 * np.sin(2 * math.pi * 3 * f0 * t_axis + 1.3))
        env = np.minimum(1.0, t_axis / 0.25) * np.minimum(1.0, (SPEECH - t_axis) / 0.25)
        # 音节级包络，避免整段一个长音
        env *= 0.65 + 0.35 * np.abs(np.sin(2 * math.pi * 3.1 * t_axis))
        x[base:base + n] = (sig * env * 0.30).astype(np.float32)
    x += (rng.standard_normal(total) * 0.0008).astype(np.float32)
    return x


def utterances():
    out = []
    for w in range(N_WIN):
        t0 = w * WINDOW
        qtext, answered = Q[w]
        # 提问 0.5–6.5 s（约 30 字），应答 8–13 s（约 20 字）
        out.append({'start_s': round(t0 + 0.6, 2), 'end_s': round(t0 + 6.4, 2),
                    'text': qtext + '？', 'speaker_role': 'teacher'})
        if answered:
            out.append({'start_s': round(t0 + 8.0, 2), 'end_s': round(t0 + 13.0, 2),
                        'text': A_STUDENT[w % len(A_STUDENT)] + '。', 'speaker_role': 'student'})
        else:
            out.append({'start_s': round(t0 + 11.0, 2), 'end_s': round(t0 + 13.0, 2),
                        'text': A_TEACHER[w % len(A_TEACHER)] + '。', 'speaker_role': 'teacher'})
        note = NOTE_L[w % len(NOTE_L)] if answered else NOTE_S[w % len(NOTE_S)]
        out.append({'start_s': round(t0 + 13.2, 2), 'end_s': round(t0 + 14.7, 2),
                    'text': note + '。', 'speaker_role': 'teacher'})
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', default=None)
    args = ap.parse_args()
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    out = args.out or os.path.join(root, 'data', 'media', 'demo')
    os.makedirs(out, exist_ok=True)
    x = synth()
    pcm = np.clip(x, -1, 1)
    pcm = (pcm * 32767).astype('<i2')
    wav_path = os.path.join(out, 'demo_session.wav')
    with wave.open(wav_path, 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.tobytes())
    utts = utterances()
    jpath = os.path.join(out, 'demo_session.json')
    with open(jpath, 'w', encoding='utf-8') as f:
        json.dump({'meta': {'source': 'synthetic', 'note': '每 30 s 窗发声 15 s、静音 15 s；提问 11 次、获答 5 次',
                            'sample_rate': SR, 'duration_s': int(N_WIN * WINDOW)},
                   'utterances': utts}, f, ensure_ascii=False, indent=1)
    print(json.dumps({'wav': wav_path, 'transcript': jpath,
                      'duration_s': N_WIN * WINDOW, 'utterances': len(utts),
                      'bytes': os.path.getsize(wav_path)}, ensure_ascii=False))


if __name__ == '__main__':
    main()
