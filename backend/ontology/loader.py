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
