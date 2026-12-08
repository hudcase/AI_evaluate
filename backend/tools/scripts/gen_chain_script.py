#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tools/scripts/gen_chain_script — 生成双轨台词剧本与学员轨音频

用途：把「转写 → 指标」整条链跑起来时，需要一个内容自洽的课堂（6 个教学目标、
5 次提问与应答、若干填充词、1 次修辞性自问自答）。真人录音做不到按需重来，
所以这里按秒编排台词，用 mock ASR 按剧本回填。

口径：
  * 语速按 3.4 字/秒铺时码，句间至少留 0.3 s，脚本自己校验不重叠；
  * 问句都以问号结尾（B6 的 Q_MARK 靠它识别邀答）；
  * 学员轨只在教师提问后的空档说话，不与教师轨重叠（双轨真实形态）；
  * 修辞性自问自答：教师问完 0.7 s 自答，应被 calc_audio_b6 剔除。

产出（同目录）：
  teacher_lines.json / room_lines.json  —— mock_asr.py --script 用
  （学员轨 wav 由调用方指定路径生成）
"""
import array
import json
import math
import os
import re
import sys
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
CPS = 3.4          # 字/秒
GAP_MIN = 0.3      # 句间最小间隔
HAN = re.compile(r'[\u4e00-\u9fffA-Za-z0-9]')

# (起秒, 文本)；t1 由字数算出
TEACHER = [
    (0.5, '各位老师好，欢迎来到办公智能体实务第三期。'),
    (7.4, '这节课我们要掌握六件事，我先把目标说清楚。'),
    (14.6, '第一，说清楚问答应用和办公智能体到底差在哪。'),
    (22.1, '第二，学会用四个维度判断一个场景值不值得做。'),
    (29.6, '第三，把办公需求整理成可以反复使用的工作流。'),
    (36.8, '第四，分清基本模式的三种权限各自适合什么活。'),
    (44.0, '第五和第六，我们会动手做一份经费报表，再看看进阶功能的边界。'),
    (53.2, '先说第一件。问答应用是你问一句，它答一句，不替你动手。'),
    (61.2, '智能体接到任务会先规划，再调用工具，最后把结果交给你。'),
    (69.2, '那么问题来了，从回答问题到规划并执行，最大的变化是什么？'),
    (83.5, '对，最大的变化是它开始对结果负责，要自己判断做完没有。'),
    (91.5, '所以第一个维度是可靠性。判断标准有两条，结果能不能验证，操作能不能撤回。'),
    (102.0, '嗯，这两条不满足的话，再花哨的场景也不建议上。'),
    (109.0, '举一个例子，报销单自动填写。填错了能不能回退，这就是可逆性。'),
    (117.7, '第二个维度是经济性，也就是这件事省下的时间够不够抵掉投入。'),
    (126.2, '第三个是独有性，别人做不了或者做不好，你做了才有价值。'),
    (134.7, '第四个是探索性，刚起步的场景先小范围试，不要一上来就全铺开。'),
    (143.4, '这四条里，你们觉得哪一条最容易被忽略？'),
    (154.5, '最容易忽略的是可逆性。因为它不出事的时候，你根本想不到它。'),
    (163.0, '第三个目标，把需求整理成工作流。就是就是，把输入、步骤、产出写清楚。'),
    (173.2, '比如说成绩分析，输入是成绩表，处理是统计和对比，产出是一页结论。'),
    (182.5, '工作流还有一个好处，它可以被修订、被复用，下次换个班直接跑。'),
    (191.2, '那谁来说说，一条工作流要能被复用，最少要写清楚哪几样东西？'),
    (205.5, '对，输入、步骤、产出，缺一样下次就得重新想。'),
    (213.0, '第四个目标是三种模式。默认模式就是直接回答，不规划也不确认。'),
    (221.5, 'Plan 模式会先给你一份计划，你确认之后它才动手。'),
    (229.1, 'Ask 模式每一步都问你，适合风险高、不能出错的活。'),
    (236.7, '那个，模式选错了不是效率问题，是权限问题。'),
    (243.4, '有没有人觉得 Plan 模式更稳妥？'),
    (248.2, '我自己的答案是不一定，要看风险高低。'),
    (254.0, '报税这种活应该用哪个模式？'),
    (264.5, '对，用 Ask，每一步都确认，出了事能追到哪一步。'),
    (272.0, '第五个目标，经费报表。输入是总预算表和报销材料两份，都要作为输入。'),
    (281.3, '输出至少两类，预算对比和支出明细，最好再加一张分类统计。'),
    (289.4, '做完一定要核对。由收款人确认，或者回查原凭证，两条做到一条。'),
    (298.4, '如果报表漏掉了六月的报销，你们会怎么发现？'),
    (309.5, '对，按月对总数，缺一个月立刻就能看出来。'),
    (316.0, '最后说进阶功能。常见两类，一类偏生成，一类偏分析，适用任务不一样。'),
    (325.0, '今天就到这里，作业是整理一条工作流。'),
]

ROOM = [
    (79.0, '我觉得最大的变化是它会自己安排先做哪一步。'),
    (150.5, '我觉得是经济性，因为投入容易高估。'),
    (200.5, '输入、步骤和产出，三样都要写清楚。'),
    (259.5, '报税应该用 Ask，每一步都要确认。'),
    (305.0, '可以按月核对总数，看有没有缺月。'),
]


def _n(text):
    return len([c for c in text if HAN.match(c)])


def build(lines, total=330.0):
    out, prev_end = [], 0.0
    for t0, text in lines:
        n = _n(text)
        t1 = round(t0 + n / CPS, 2)
        if t0 < prev_end + GAP_MIN - 1e-6 and out:
            raise SystemExit('句间重叠：%.2f < %.2f + %.1f（%s）'
                             % (t0, prev_end, GAP_MIN, text[:12]))
        if t1 > total:
            raise SystemExit('超出音频时长：%.2f > %.1f（%s）' % (t1, total, text[:12]))
        out.append({'t0': round(t0, 2), 't1': t1, 'text': text})
        prev_end = t1
    return out


def dump(name, lines, mode='timestamp'):
    p = os.path.join(HERE, name)
    with open(p, 'w', encoding='utf-8') as f:
        json.dump({'mode': mode, 'model': 'mock-paraformer-script', 'lines': lines},
                  f, ensure_ascii=False, indent=1)
    return p


def build_chunk(total=300.0):
    """300 s 切片模板：教师讲解 + 5 段学员应答，句上带说话人标签。

    长音频按 300 s 切片发送，每片都会拿到同一份模板（片内相对时码，服务端加 t0 偏移），
    所以模板必须自带「教师/学员」两种标签，否则 assign_roles 无从聚类。
    """
    rows = []
    for t0, text in TEACHER:
        t1 = t0 + _n(text) / CPS
        if t1 <= total - 1.0:
            rows.append({'t0': round(t0, 2), 't1': round(t1, 2), 'text': text, 'speaker': 'spk0'})
    for t0, text in ROOM:
        t1 = t0 + _n(text) / CPS
        if t1 <= total - 1.0:
            rows.append({'t0': round(t0, 2), 't1': round(t1, 2), 'text': text, 'speaker': 'spk1'})
    rows.sort(key=lambda x: x['t0'])
    return rows


def make_wav(path, lines, seconds=330.0, sr=16000):
    """学员轨：只在应答段有声音，其余静音——与真实全向麦的形态一致。"""
    n = int(sr * seconds)
    buf = array.array('h', bytes(2 * n))
    for ln in lines:
        a, b = int(ln['t0'] * sr), min(n, int(ln['t1'] * sr))
        for i in range(a, b):
            buf[i] = int(0.25 * 12000 * math.sin(2 * math.pi * 220 * (i / sr)))
    with wave.open(path, 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(buf.tobytes())
    return path


def main():
    chunk_only = '--chunk' in sys.argv
    total = 330.0
    if chunk_only:
        rows = build_chunk(300.0)
        t_cnt = sum(1 for r in rows if r['speaker'] == 'spk0')
        p = dump('chunk_template.json', rows, mode='segments')
        print('切片模板 %d 句（教师 %d / 学员 %d），覆盖 %.1f–%.1f s'
              % (len(rows), t_cnt, len(rows) - t_cnt, rows[0]['t0'], rows[-1]['t1']))
        print('写入', p)
        return
    t = build(TEACHER, total)
    r = build(ROOM, total)
    print('教师轨 %d 句 / %d 字，学员轨 %d 句 / %d 字'
          % (len(t), sum(_n(x['text']) for x in t), len(r), sum(_n(x['text']) for x in r)))
    print('教师轨时长 %0.2f–%0.2f s，学员轨 %0.2f–%0.2f s'
          % (t[0]['t0'], t[-1]['t1'], r[0]['t0'], r[-1]['t1']))
    qs = [x for x in t if x['text'].endswith('？')]
    print('问句 %d 条（其中 1 条应被判自问自答剔除）' % len(qs))
    print('写入', dump('teacher_lines.json', t))
    print('写入', dump('room_lines.json', r, mode='segments'))
    out = sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith('--') else ''
    if out:
        make_wav(out, r, total)
        print('学员轨音频', out, '%.1f MB' % (os.path.getsize(out) / 1048576.0))


if __name__ == '__main__':
    main()
