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

"""グループの逆引き：アプリパッケージ1本から，参照しているユーザグループを拾う

拾う場所（kind）
  launcher  ランチャのカードの使用区分（名前で保存）
  code      グループの判定関数に渡す名前，GROUP を含む定数の値
  prefix    名前の先頭が同じグループをまとめて扱うための文字列（GROUP…PREFIX）
  config    config.py の定数（コードが Config.…GROUP… を使っているとき，いまのサイトの値）
  literal   いまのグループ名と同じ文字列（グループの意味で使っているとは限らない）
  db        アプリの表に保存された設定（いまのサイトの DB を読むだけ．名前か ID）
"""

import ast
import json
import logging
import re
import unicodedata

from config import Config
from db import get_db_cursor

_FUNC_RE = re.compile(r'(in_group|group_member|group_id_by_name|group_by_name|members_of_group)', re.I)
_CONST_RE = re.compile(r'(^|_)GROUPS?(_|$)')
_QUOTED_RE = re.compile(r'''(["'`])((?:(?!\1)[^\\\n]){1,100})\1|>\s*([^<>\n{}]{1,100}?)\s*<''')
_SQL_NAME_RE = re.compile(r"'([^'\n]{1,100})'")
_SKIP_TABLE_RE = re.compile(r'^(user_groups?($|_)|ug_|user_migration_|app_analyzer_)')
_SURE_TABLE_RE = re.compile(r'(access|disclosure|_groups?$)')
_SURE_COL_RE = re.compile(r'(manager|updater|view|edit|access|editor|owner)_group')
_SUBJECT_COL_RE = re.compile(r'^(subject|principal|grantee)')
_WORD_RE = re.compile(r'^\w+$')
MAX_VALUES = 3000


def fold(s):
    """表記のゆれ（全角・半角，大文字・小文字，前後の空白）を除いた形"""
    return unicodedata.normalize('NFKC', s).strip().casefold()


def looks_like_name(s):
    """グループ名らしい文字列か．private や admin のような英字だけの合い言葉は，グループ名とみなさない"""
    return bool(s) and len(s) <= 100 and '\n' not in s and any(ord(c) > 127 for c in s)


def scan(pkg, names, use_db):
    """→ {'refs': [...], 'open': [...], 'errors': [...]}．names は，いまのグループ名の一覧"""
    known = {fold(n) for n in names}
    refs, opened, errors = {}, [], []

    def add(kind, where, name=None, gid=None, sure=True, count=None):
        k = (kind, where, name, gid)
        if k not in refs:
            refs[k] = {'kind': kind, 'where': where, 'sure': sure}
            if name is not None:
                refs[k]['name'] = name
            if gid is not None:
                refs[k]['gid'] = gid
            if count is not None:
                refs[k]['count'] = count

    for i, c in enumerate(pkg.get('launchers') or []):
        if c.get('visibility') in ('group', 'domestic_group'):
            for n in c.get('groups') or []:
                add('launcher', f'カード {i + 1}枚目（{c.get("endpoint") or ""}）', name=n)

    trees, others = [], []
    for f in pkg.get('files') or []:
        path, text = f.get('path') or '', f.get('content')
        if not isinstance(text, str):
            continue
        if path.endswith('.py'):
            try:
                trees.append((path, ast.parse(text)))
            except (SyntaxError, ValueError, RecursionError) as e:
                errors.append(f'{path}：Python として読めません（{e}）')
        elif path.endswith(('.html', '.js', '.json')):
            others.append((path, text))
    _scan_python(trees, known, add, opened)
    for path, text in others:
        for no, line in enumerate(text.split('\n'), 1):
            if len(line) > 5000:
                continue
            for m in _QUOTED_RE.finditer(line):
                s = m.group(2) or m.group(3) or ''
                if fold(s) in known:
                    add('literal', f'{path}:{no}', name=s, sure=False)
    if use_db:
        _scan_db(pkg.get('tables') or [], known, add, errors)
    if pkg.get('app_name') == 'user_groups':              # グループの仕組みそのもの．名前を受け取る側なので数えない
        opened = []
    return {'refs': list(refs.values()), 'open': opened, 'errors': errors}


# ---------- コード ----------

def _strings(node):
    """定数，または定数だけの並びから文字列を取り出す"""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return [s for x in node.elts for s in _strings(x)]
    if isinstance(node, ast.Dict):
        return [s for x in list(node.keys) + list(node.values) if x is not None for s in _strings(x)]
    if isinstance(node, ast.Call) and getattr(node.func, 'id', '') in ('set', 'frozenset', 'tuple', 'list'):
        return [s for x in node.args for s in _strings(x)]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _strings(node.left) + _strings(node.right) if not isinstance(node.left, ast.Constant) else []
    return []


def _config_key(node):
    """Config.X か getattr(Config, 'X', …) の X"""
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == 'Config':
        return node.attr
    if (isinstance(node, ast.Call) and getattr(node.func, 'id', '') == 'getattr' and len(node.args) >= 2
            and getattr(node.args[0], 'id', '') == 'Config'):
        return (_strings(node.args[1]) or [None])[0]
    return None


def _scan_python(trees, known, add, opened):
    consts, used = {}, set()                      # used：確実な参照として数えた文字列の位置
    for path, tree in trees:
        for n in ast.walk(tree):
            if isinstance(n, ast.Assign):
                targets, value = n.targets, n.value
            elif isinstance(n, ast.AnnAssign) and n.value is not None:
                targets, value = [n.target], n.value
            else:
                continue
            for t in targets:
                name = t.id if isinstance(t, ast.Name) else t.attr if isinstance(t, ast.Attribute) else ''
                if not name.isupper():
                    continue
                vals = _strings(value)
                if vals:
                    consts.setdefault(name, []).extend(vals)
                if _CONST_RE.search(name):
                    for s in vals:
                        if 'PREFIX' in name:
                            if looks_like_name(s):
                                add('prefix', f'{path}:{value.lineno}（{name}）', name=s)
                        elif fold(s) in known or looks_like_name(s):
                            add('code', f'{path}:{value.lineno}（{name}）', name=s)
                    used.update((path, c.lineno, c.col_offset) for c in ast.walk(value) if isinstance(c, ast.Constant))
    for path, tree in trees:
        # for g in GROUPS_…: のように，定数を順に渡している変数は，定数の側で拾えている
        loops = {n.target.id for n in ast.walk(tree) if isinstance(n, (ast.For, ast.comprehension))
                 and isinstance(n.target, ast.Name) and isinstance(n.iter, ast.Name) and n.iter.id in consts}
        docs = {id(n.body[0].value) for n in ast.walk(tree)
                if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and n.body and isinstance(n.body[0], ast.Expr)}
        for n in ast.walk(tree):
            key = _config_key(n)
            if key and _CONST_RE.search(key):
                v = getattr(Config, key, None)
                for s in ([v] if isinstance(v, str) else v if isinstance(v, (list, tuple, set)) else []):
                    if isinstance(s, str) and s:
                        add('config', f'config.py の {key}（{path}:{n.lineno} で使用）', name=s)
            if isinstance(n, ast.Call):
                fn = n.func.id if isinstance(n.func, ast.Name) else n.func.attr if isinstance(n.func, ast.Attribute) else ''
                if _FUNC_RE.search(fn):
                    _group_call(path, n, fn, consts, known, add, opened, used, loops)
        for n in ast.walk(tree):
            if not (isinstance(n, ast.Constant) and isinstance(n.value, str)) or id(n) in docs:
                continue
            if (path, n.lineno, n.col_offset) in used:
                continue
            if fold(n.value) in known:
                add('literal', f'{path}:{n.lineno}', name=n.value, sure=False)
            elif 'user_groups' in n.value or re.search(r'\bselect\b', n.value, re.I):
                for s in _SQL_NAME_RE.findall(n.value):
                    if fold(s) in known:
                        add('literal', f'{path}:{n.lineno}（SQL の中）', name=s, sure=False)


def _group_call(path, call, fn, consts, known, add, opened, used, loops):
    where, args = f'{path}:{call.lineno}（{fn}）', list(call.args) + [k.value for k in call.keywords]
    hit, unknown = False, []
    for a in args:
        name = a.id if isinstance(a, ast.Name) else a.attr if isinstance(a, ast.Attribute) else ''
        for s in _strings(a):
            if fold(s) in known or looks_like_name(s):
                add('code', where, name=s)
                used.update((path, c.lineno, c.col_offset) for c in ast.walk(a) if isinstance(c, ast.Constant))
                hit = True
        if name.isupper() and name in consts:
            for s in consts[name]:
                if fold(s) in known or looks_like_name(s):
                    add('code', where, name=s)
                    hit = True
        elif not isinstance(a, ast.Constant) and not _strings(a) and not _config_key(a):
            text = ast.unparse(a)
            if text in loops or 'group_id' in text:       # ID で渡すものは DB の設定の側で拾う
                hit = True
            elif not re.search(r'(^|[_.])(uid|user_id|cur|cursor|conn|session|now|at|as_of|user)\b', text):
                unknown.append(text)
        elif _config_key(a):
            hit = True
    if not hit and unknown:
        opened.append({'where': where, 'expr': '，'.join(unknown)[:160]})


# ---------- DB（読むだけ） ----------

def _scan_db(tables, known, add, errors):
    by_db = {}
    for t in tables:
        n = t.get('table_name') or ''
        if _WORD_RE.match(n) and not _SKIP_TABLE_RE.match(n):
            by_db.setdefault(t.get('db_target') or 'default', []).append(n)
    for target, names in by_db.items():
        if target not in ('default', 'fujinp', 'public'):
            errors.append(f'DB「{target}」は調べていません')
            continue
        try:
            with get_db_cursor(database=target) as (cur, _conn):
                for n in names:
                    try:
                        _scan_table(cur, n, known, add, errors)
                    except Exception as e:
                        logging.info('app_analyzer: %s を読めません: %s', n, e)
                        errors.append(f'表 {n} を読めません（{str(e)[:120]}）')
        except Exception as e:
            errors.append(f'DB「{target}」につながりません（{str(e)[:120]}）')


def _scan_table(cur, table, known, add, errors):
    cur.execute(f'SHOW FULL COLUMNS FROM `{table}`')
    columns = cur.fetchall()
    fields = {c['Field'] for c in columns}
    for c in columns:
        col, typ, note = c['Field'], str(c['Type']).lower(), c.get('Comment') or ''
        named, subject = 'group' in col.lower(), bool(_SUBJECT_COL_RE.match(col))
        if not (named or subject) or not re.match(r'^\w+$', col) or col.endswith('_kind'):
            continue
        cond = ''
        if subject and f'{col}_kind' in fields:          # 権限の相手．種類が group の行だけがグループ
            named, cond = True, f" AND `{col}_kind` = 'group'"
        sure = bool(_SURE_TABLE_RE.search(table) or _SURE_COL_RE.search(col) or re.search('user_group|まいぐる', note) or cond)
        where = f'{table}.{col}'
        if re.match(r'(tiny|small|medium|big)?int', typ):
            if not re.search(r'group_id$', col):
                continue
            cur.execute(f'SELECT `{col}` AS v, COUNT(*) AS n FROM `{table}` WHERE `{col}` IS NOT NULL '
                        f'GROUP BY `{col}` LIMIT {MAX_VALUES}')
            for r in cur.fetchall():
                add('db', where, gid=int(r['v']), count=int(r['n']))
        elif re.match(r'(var)?char|\w*text|json|enum', typ):
            cur.execute(f"SELECT `{col}` AS v, COUNT(*) AS n FROM `{table}` WHERE `{col}` IS NOT NULL{cond} "
                        f"GROUP BY `{col}` LIMIT {MAX_VALUES}")
            rows, total = cur.fetchall(), {}
            if len(rows) >= MAX_VALUES:
                errors.append(f'{where} は値が多いので，先頭の {MAX_VALUES} 種類だけを調べました')
            for r in rows:
                for s in _names_in(r['v'], known):
                    total[s] = total.get(s, 0) + int(r['n'])
            for s, n in total.items():
                hit = fold(s) in known
                if hit or (named and looks_like_name(s)):
                    add('db', where, name=s, sure=named and (hit or sure), count=n)


def _names_in(v, known):
    """保存された値からグループ名を取り出す．JSON の並び，「，」などで区切った並びにも対応する"""
    if isinstance(v, (bytes, bytearray)):
        v = v.decode('utf-8', 'replace')
    v = str(v).strip()
    if v[:1] in '[{':
        try:
            found, stack = set(), [json.loads(v)]
            while stack:
                x = stack.pop()
                if isinstance(x, str):
                    found.add(x)
                elif isinstance(x, list):
                    stack += x
                elif isinstance(x, dict):
                    stack += list(x.values())
            return found
        except (ValueError, RecursionError):
            pass
    if not v or fold(v) in known:
        return {v} if v else set()
    parts = {p.strip() for p in re.split(r'[，、,；;\n／]', v) if p.strip()}
    return parts if any(fold(p) in known for p in parts) else {v}
