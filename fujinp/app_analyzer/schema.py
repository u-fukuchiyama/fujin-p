# SPDX-FileCopyrightText: 2026 Toyoaki Nishida
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# This file is part of FUJIN-P.
# Copyright (C) 2026 Toyoaki Nishida
#
# FUJIN-P is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# FUJIN-P is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with FUJIN-P.  If not, see <https://www.gnu.org/licenses/>.
#
# Source: https://github.com/u-fukuchiyama/fujin-p

"""見取り図 JSON の点検と，いまのサイトとの突き合わせ"""

import os
import re

FORMAT, VERSION = 'fujinp_app_map', 1
ROLE_KINDS = ('public', 'login', 'category', 'group', 'relation')
SCREEN_KINDS = ('page', 'tab', 'modal', 'panel')
CONTROLS = ('button', 'link', 'tab', 'form', 'auto')
EFFECTS = ('navigate', 'read', 'write', 'download', 'notify')
_NAME_RE = re.compile(r'^[a-z][a-z0-9_]{0,99}$')


def check(data):
    """書式の誤りを文の一覧で返す．空なら読み込める"""
    if not isinstance(data, dict):
        return ['全体が一つのオブジェクト { … } になっていません']
    if data.get('format') != FORMAT:
        if data.get('export_type') == 'fujinp_app_package':
            return ['これはアプリパッケージです．Claude に渡して，見取り図の JSON を作ってもらってください']
        return [f'format が {FORMAT} ではありません．アプアナ用の JSON か確かめてください']
    if data.get('format_version') != VERSION:
        return [f'format_version {data.get("format_version")} には対応していません（対応：{VERSION}）']
    err = []
    app = data.get('app')
    if not isinstance(app, dict) or not _NAME_RE.match(str(app.get('name') or '')):
        return ['app.name（アプリ名）がないか，形が違います']
    if not isinstance(app.get('files') or {}, dict):
        err.append('app.files は {パス: サイズ} の形にしてください')
    if not _strs(app.get('blueprints') or []):
        err.append('app.blueprints は文字列の配列にしてください')

    parts = {}
    for key in ('roles', 'screens', 'actions', 'other_routes', 'findings'):
        v = data.get(key) or []
        if not isinstance(v, list) or not all(isinstance(x, dict) for x in v):
            err.append(f'{key} はオブジェクトの配列にしてください')
            v = []
        parts[key] = v
    ids = {}
    for key in ('roles', 'screens', 'actions'):
        ids[key] = set()
        for i, x in enumerate(parts[key]):
            xid = x.get('id')
            if not isinstance(xid, str) or not xid:
                err.append(f'{key} の {i + 1} 番目に id がありません')
            elif xid in ids[key]:
                err.append(f'{key} の id「{xid}」が重複しています')
            else:
                ids[key].add(xid)
    for key in ('roles', 'screens'):
        if not parts[key]:
            err.append(f'{key} が空です')
    both = ids['screens'] & ids['actions']
    if both:
        err.append('画面とボタンで同じ id を使っています：' + '，'.join(sorted(both)))

    def pick(where, x, key, allowed):
        if x.get(key) not in allowed:
            err.append(f'{where}：{key} が「{x.get(key)}」です（使える値：{"／".join(allowed)}）')

    def rule(where, r):
        if r is None:
            return
        if not isinstance(r, dict):
            err.append(f'{where} がオブジェクトではありません')
            return
        for k in ('any', 'except'):
            v = r.get(k) or []
            if not _strs(v):
                err.append(f'{where}.{k} は立場の id の配列にしてください')
                continue
            for rid in v:
                if rid not in ids['roles']:
                    err.append(f'{where}.{k} の「{rid}」が roles にありません')
        if not r.get('any'):
            err.append(f'{where}.any が空です')

    def screen_ref(where, v):
        if v and (not isinstance(v, str) or v not in ids['screens']):
            err.append(f'{where} の「{v}」が screens にありません')

    for x in parts['roles']:
        w = f'立場 {x.get("id")}'
        pick(w, x, 'kind', ROLE_KINDS)
        if not _strs(x.get('groups') or []):
            err.append(f'{w}：groups は文字列の配列にしてください')
        inc = x.get('includes') or []
        if not _strs(inc):
            err.append(f'{w}：includes は立場の id の配列にしてください')
        else:
            err += [f'{w}：includes の「{r}」が roles にありません' for r in inc if r not in ids['roles']]
    for x in parts['screens']:
        w = f'画面 {x.get("id")}'
        pick(w, x, 'kind', SCREEN_KINDS)
        rule(w + ' の shown', x.get('shown'))
        rule(w + ' の allowed', x.get('allowed'))
        screen_ref(w + ' の parent', x.get('parent'))
        if x.get('kind') == 'page' and not _is_path(x.get('path')):
            err.append(f'{w}：page には / で始まる path が要ります')
        elif x.get('path') and not _is_path(x.get('path')):
            err.append(f'{w}：path は / で始めてください')
    parent = {x.get('id'): x.get('parent') for x in parts['screens'] if isinstance(x.get('parent'), str)}
    for sid in list(parent):
        seen, p = set(), sid
        while p in parent and p not in seen:
            seen.add(p)
            p = parent[p]
        if p in seen:
            err.append(f'画面 {sid}：parent が循環しています')
    for x in parts['actions']:
        w = f'ボタン {x.get("id")}'
        pick(w, x, 'control', CONTROLS)
        pick(w, x, 'effect', EFFECTS)
        if not x.get('screen'):
            err.append(f'{w}：screen がありません')
        screen_ref(w + ' の screen', x.get('screen'))
        screen_ref(w + ' の to', x.get('to'))
        rule(w + ' の shown', x.get('shown'))
        rule(w + ' の allowed', x.get('allowed'))
        calls = x.get('calls') or []
        if not isinstance(calls, list) or not all(
                isinstance(c, dict) and _is_path(c.get('path')) and isinstance(c.get('method'), str) for c in calls):
            err.append(f'{w}：calls は {{method, path}} の配列にしてください')
    for i, x in enumerate(parts['other_routes']):
        w = f'other_routes の {i + 1} 番目'
        if not _is_path(x.get('path')) or not isinstance(x.get('method'), str):
            err.append(f'{w}：method と，/ で始まる path が要ります')
        rule(w + ' の allowed', x.get('allowed'))
    for i, x in enumerate(parts['findings']):
        w = f'findings の {i + 1} 番目'
        pick(w, x, 'level', ('check', 'info'))
        refs = x.get('refs') or []
        if not _strs(refs):
            err.append(f'{w}：refs は id の配列にしてください')
        # 指し先のない refs は，図にも権限の計算にも響かないので誤りとしない（画面では文字だけで出す）
    return err


def _strs(v):
    return isinstance(v, list) and all(isinstance(x, str) for x in v)


def _is_path(v):
    return isinstance(v, str) and v.startswith('/') and not v.startswith('//') and '\\' not in v


def _norm(path):
    p = re.sub(r'<[^>]*>', '<>', path.split('?')[0].split('#')[0])
    return p.rstrip('/') or '/'


def verify(data, app):
    """いまのサイトの経路とファイルに照らす．サイトにそのアプリがなければ installed=False"""
    info = data['app']
    names = set(info.get('blueprints') or [info['name']])
    live = {}
    for r in app.url_map.iter_rules():
        if '.' in r.endpoint and r.endpoint.split('.')[0] in names and not r.endpoint.endswith('.static'):
            for m in r.methods - {'HEAD', 'OPTIONS'}:
                live[(m, _norm(r.rule))] = r.rule
    if not live:
        return {'installed': False}
    said = {}
    for s in data.get('screens') or []:
        if s.get('path'):
            said[('GET', _norm(s['path']))] = s['path']
    for a in data.get('actions') or []:
        for c in a.get('calls') or []:
            said[(c['method'].upper(), _norm(c['path']))] = c['path']
    for o in data.get('other_routes') or []:
        said[(o['method'].upper(), _norm(o['path']))] = o['path']
    # 見取り図にはほかのアプリの経路も出てくるので，サイト全体の経路にあれば「無い」とはしない
    every = {(m, _norm(r.rule)) for r in app.url_map.iter_rules() for m in r.methods}
    # 送信の結果として開く画面（POST だけの経路）は，画面の path に書かれていてよい
    posted = {_norm(s['path']) for s in data.get('screens') or [] if s.get('path')} & {p for _m, p in every}
    changed = []
    files = info.get('files') or {}
    root = os.path.realpath(os.path.join(app.root_path, 'fujinp', info['name']))
    if os.path.isdir(root):
        for p, size in files.items():
            f = os.path.realpath(os.path.join(root, p))
            if not f.startswith(root + os.sep):
                continue
            if not os.path.isfile(f):
                changed.append({'path': p, 'what': 'サイトにない'})
            elif os.path.getsize(f) != size:
                changed.append({'path': p, 'what': 'サイズが違う'})
    return {
        'installed': True,
        'routes': len(live),
        'missing': sorted(f'{m} {live[(m, p)]}' for m, p in set(live) - set(said)),
        'unknown': sorted(f'{m} {said[(m, p)]}' for m, p in set(said) - every if not (m == 'GET' and p in posted)),
        'changed': changed,
        'files': len(files),
    }
