#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ontology.loader — 装载 TBox 与指标方案

本文件只做三件事：
  1. 把 conf/ontology/*.json 读进内存，构造类/字段/关系/公理的索引；
  2. 给出「哪个类对应哪张表、哪个关系落在哪一列」的映射（DDL 与仓储都依赖它）；
  3. 装载即校验：权重是否配平、每项是否带依据标签、参数集是否冻结。

装载期发现问题就报错，不留给运行时——这是本体作为「语义契约」的第一道闸门。
"""
import json
import os
import re

import config
from errors import AppError

_CACHE = {}

# 代码实际会读的参数键：少一个就算不出声学特征或开场窗，装载期即报错。
REQUIRED_AUDIO = (
    'window_s', 'min_speech_s_in_window', 'long_pause_tau_s',
    'opening_window_ratio', 'opening_window_cap_s', 'coverage_min_ratio',
    'vad_frame_ms', 'vad_hop_ms', 'vad_db_over_floor', 'vad_min_speech_s', 'vad_min_gap_s',
    'f0_frame_ms', 'f0_hop_ms', 'f0_min_hz', 'f0_max_hz', 'voiced_periodicity_min',
)


def snake(name):
    s = re.sub(r'(?<!^)(?=[A-Z])', '_', name).lower()
    return s


class Ontology:
    def __init__(self):
        self.tbox = _read('tbox.json')
        self.params = _read('params.json')
        self.terms = _read('terms.json')
        self.schemes = {
            'video': _read('indicators.video.json'),
            'audio': _read('indicators.audio.json'),
        }
        self.version = self.tbox.get('version', '0')
        self.paramset_version = self.params.get('version', '0')
        self.classes = {c['id']: c for c in self.tbox['classes']}
        self.relations = self.tbox.get('relations', [])
        self.virtual = {c['id']: c for c in self.tbox.get('virtualClasses', [])}
        self.axioms = {a['id']: a for a in self.tbox.get('axioms', [])}
        self.actions = {a['id']: a for a in self.tbox.get('actions', [])}
        self._build_index()
        self._check_schemes()
        self._check_params()

    # ---------- 索引 ----------
    def _build_index(self):
        self.fields = {}
        self.child = {}
        for cid, c in self.classes.items():
            self.fields[cid] = {f['id']: f for f in c.get('fields', [])}
            if c.get('parent'):
                self.child.setdefault(c['parent'], []).append(cid)
        # 关系落地列：1..1 / 0..1 落在 domain，其余落在 range
        self.store = []       # [{table_class, column, relation, direction, other_class}]
        self.columns = {}     # class -> {column: (relation_id, direction)}
        for r in self.relations:
            dom, rng = r['domain'], r['range']
            if dom in self.virtual or rng in self.virtual:
                continue
            card = r.get('cardinality', '0..n')
            if str(card).endswith('..1'):
                table, other, direction = dom, rng, 'domain'
                col = r.get('column') or (snake(r['id']) + '_id')
            else:
                table, other, direction = rng, dom, 'range'
                col = r.get('column') or (snake(dom) + '_id')
            self.store.append({'table_class': table, 'column': col, 'relation': r['id'],
                               'direction': direction, 'other_class': other,
                               'label': r.get('label', r['id'])})
            self.columns.setdefault(table, {})[col] = (r['id'], direction, other)

    def class_or_fail(self, cid):
        if cid not in self.classes:
            raise AppError('UNKNOWN_CLASS', '本体中没有类 %s' % cid, 404)
        return self.classes[cid]

    def table(self, cid):
        return 'e_' + snake(cid)

    def column(self, cid, fid):
        return snake(fid)

    def stored_relations(self, cid):
        """这类上有哪些关系列，返回 [(column, relation, direction, other_class)]"""
        out = []
        for s in self.store:
            if s['table_class'] == cid:
                out.append((s['column'], s['relation'], s['direction'], s['other_class']))
        return out

    # ---------- 方案 ----------
    def scheme(self, domain):
        s = self.schemes.get(domain)
        if not s:
            raise AppError('UNKNOWN_DOMAIN', '未知评价域 %s（可选 video / audio）' % domain, 404)
        return s

    def indicator(self, domain, code):
        for i in self.scheme(domain)['indicators']:
            if i['code'] == code:
                return i
        return None

    def all_indicators(self):
        out = []
        for domain, s in self.schemes.items():
            for i in s['indicators']:
                out.append(dict(i, domain=domain, scheme_version=s['scheme_version']))
        return out

    def groups(self, domain):
        return self.scheme(domain).get('groups', [])

    # ---------- 装载期校验（AX01 / AX02 / AX13 / AX11）----------
    def _check_schemes(self):
        problems = []
        for domain, s in self.schemes.items():
            scored = [i for i in s['indicators'] if (i.get('weight') or 0) > 0]
            total = round(sum(float(i['weight']) for i in scored), 6)
            if abs(total - 1.0) > 0.0005:
                problems.append('%s 权重合计 %.4f ≠ 1.0000（违反 AX01）' % (domain, total))
            for i in s['indicators']:
                w = float(i.get('weight') or 0)
                if w < 0:
                    problems.append('%s/%s 权重为负（违反 AX02）' % (domain, i['code']))
                if w == 0 and i.get('family') != 'check':
                    problems.append('%s/%s 权重为 0 却不是核查项（违反 AX11 的等价约束）' % (domain, i['code']))
                if not i.get('impl', {}).get('state'):
                    problems.append('%s/%s 未声明实现状态' % (domain, i['code']))
                if not i.get('params_basis'):
                    problems.append('%s/%s 未标注参数依据（违反 AX13）' % (domain, i['code']))
                parts = i.get('parts') or []
                pw = round(sum(float(p.get('w', 0)) for p in parts), 6)
                if parts and abs(pw - 1.0) > 0.0005 and i.get('family') in ('composite', 'linear_combo'):
                    problems.append('%s/%s 子权重合计 %.4f ≠ 1' % (domain, i['code'], pw))
            # 分组权重与成员权重一致
            for g in s.get('groups', []):
                gsum = round(sum(float(i['weight']) for i in s['indicators']
                                 if i.get('group') == g['code']), 6)
                if abs(gsum - float(g['weight'])) > 0.0005:
                    problems.append('%s 组 %s 声明权重 %.2f，成员合计 %.4f'
                                    % (domain, g['code'], g['weight'], gsum))
        if problems:
            raise AppError('ONTOLOGY_INVALID', '本体装载失败：' + '；'.join(problems), 500, problems)
        self.scheme_problems = []

    def summary(self):
        return {
            'profile': self.tbox.get('profile'),
            'label': self.tbox.get('label'),
            'version': self.version,
            'namespace': self.tbox.get('namespace'),
            'paramset_version': self.paramset_version,
            'paramset_frozen': (self.params or {}).get('frozen') is True,
            'counts': {
                'classes': len(self.classes),
                'relations': len(self.relations),
                'axioms': len(self.axioms),
                'actions': len(self.actions),
                'terms': len(self.terms.get('terms', [])),
                'indicators': sum(len(s['indicators']) for s in self.schemes.values()),
            },
            'schemes': {d: {'version': s['scheme_version'], 'indicators': len(s['indicators'])} for d, s in self.schemes.items()},
        }

    # ---------- 参数集 ----------
    def param(self, path, default=None):
        """按 'audio.f0_frame_ms' 这样的点路径取参数。取不到才用 default。"""
        node = self.params or {}
        for key in str(path).split('.'):
            if not isinstance(node, dict) or key not in node:
                return default
            node = node[key]
        return node

    def audio_params(self):
        return dict(self.params.get('audio') or {})

    def _check_params(self):
        """参数集必须够用、自洽，且每个键都说明依据。

        2026-12-07 前代码是把 VAD/F0 的常量写在 perception/audio.py 里的——参数集虽然
        写着 frozen=true，改它对计算没有任何影响，G-AU-B1-1 于是成了"只校验数据库那一行"
        的空检查。现在代码只读这里：缺键、自相矛盾直接装载失败，依据缺失记为告警
        （AX13 要求工程初值如实标注，但历史参数允许先留着）。
        """
        p = self.params or {}
        problems, warnings = [], []
        a = p.get('audio') or {}
        missing = [k for k in REQUIRED_AUDIO if a.get(k) is None]
        if missing:
            problems.append('参数集 audio 缺键：%s（代码会读这些键，缺失即无法计算）'
                            % '、'.join(missing))
        if p.get('frozen') is not True:
            warnings.append('参数集 %s 未冻结：正式评价会被 PARAM_NOT_FROZEN / G-AU-B1-1 拦下'
                            % self.paramset_version)
        if not problems:
            def num(k):
                return float(a[k])
            if num('f0_min_hz') >= num('f0_max_hz'):
                problems.append('f0_min_hz 必须小于 f0_max_hz')
            if num('f0_hop_ms') >= num('f0_frame_ms'):
                problems.append('f0_hop_ms 必须小于 f0_frame_ms')
            # 自相关要在窗内看到至少 2.5 个基音周期，否则最低基频的峰不可靠
            periods = num('f0_frame_ms') / 1000.0 * num('f0_min_hz')
            if periods < 2.5:
                problems.append('f0_frame_ms=%.0f 在 %.0f Hz 只有 %.2f 个周期（要求 ≥2.5），'
                                '最低基频会跟踪失败'
                                % (num('f0_frame_ms'), num('f0_min_hz'), periods))
            if num('vad_hop_ms') >= num('vad_frame_ms'):
                problems.append('vad_hop_ms 必须小于 vad_frame_ms')
            if not (0 < num('opening_window_ratio') < 1):
                problems.append('opening_window_ratio 必须在 (0,1)')
            if num('opening_window_cap_s') <= 0:
                problems.append('opening_window_cap_s 必须为正')
            if num('window_s') <= 0 or num('min_speech_s_in_window') >= num('window_s'):
                problems.append('window_s 必须为正，且 min_speech_s_in_window 要小于 window_s')
            if not (0 <= num('coverage_min_ratio') <= 1):
                problems.append('coverage_min_ratio 必须在 [0,1]')
        basis = p.get('basis') or {}
        for k in REQUIRED_AUDIO:
            if 'audio.' + k not in basis:
                warnings.append('参数 audio.%s 未标注依据（AX13 要求区分工程初值/规范定义/声学定义）' % k)
        if problems:
            raise AppError('ONTOLOGY_INVALID', '参数集校验失败：' + '；'.join(problems), 500, problems)
        self.param_problems = problems
        self.param_warnings = warnings


def _read(name):
    path = os.path.join(config.CONF_DIR, name)
    if not os.path.isfile(path):
        raise AppError('ONTOLOGY_MISSING', '缺少本体文件 %s' % path, 500)
    with open(path, 'r', encoding='utf-8') as f:
        return json.load(f)


def get():
    if 'onto' not in _CACHE:
        _CACHE['onto'] = Ontology()
    return _CACHE['onto']


def reload():
    _CACHE.pop('onto', None)
    return get()
