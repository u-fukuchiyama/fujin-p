# SPDX-FileCopyrightText: 2024-2026 Toyoaki Nishida
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# This file is part of FUJIN-P.
# Copyright (C) 2024-2026 Toyoaki Nishida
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
# Source: https://github.com/nishida-toyoaki/fujin-p

"""
app_share.mcpapi — オール（all_portal）の MCP 窓口に渡す口（2026-12-30）

オールは，このファイルの MCP_TOOLS を道具の一覧に足し，呼ばれたら mcp_call(name, args, uid) を呼ぶ．
認証・記録・コネクタの ON／OFF はオールが受け持つ．道具はすべて読むだけで，admin だけが使える．

ファイルの集め方・伏せ字・テーブルの関係・正本の組み立ては，ソース閲覧の画面（source.py）と同じ関数を通す．
アプシャの側を変えるときは，画面とこの口がずれないよう，部品は source.py に置いてここから呼ぶ．
検索も伏せ字にしたあとの本文を探すので，伏せた値を語句の一致で探り当てることはできない．
"""
import hashlib
import json
import os
from urllib.parse import quote

from flask import request

from . import manage as _m
from . import routes as _routes
from . import source as _s

MAX_CHARS_DEFAULT = 20000
MAX_CHARS_LIMIT = 50000
DOC_TYPES = {'manual': 'ユーザマニュアル', 'spec': '技術仕様書'}
LINE_MAX = 300            # 検索結果の1行の長さ

MCP_SUMMARY = 'このサイトの全アプリとカーネルの目録・ソース・マニュアル・技術仕様書・テーブルの定義・正本'

MCP_INSTRUCTIONS = (
    'アプシャ（apsha_ で始まる道具）は，このサイトの FUJIN-P アプリの正本です．'
    '「こんなアプリはありますか」には apsha_list_apps で目録を見て，使い方は apsha_read_doc の manual，作りは spec で読みます．'
    '改修や参考のためにソースを読むときは，apsha_get_app でファイルとテーブルの一覧を見て apsha_read_file で読み，'
    'どこに書いてあるか分からないときは apsha_search で探します．テーブルの定義は apsha_list_tables と apsha_get_table です．'
    'アプリは app_name（例 agenda_minutes）でも表示名（例 ぎじー）でも指定でき，カーネルは _platform です．'
    '資格情報らしい値は「＊＊伏せ字＊＊」に置き換わっています．伏せた行のあるファイルを改修パッケージに入れるときは，'
    'そのまま書き出すと元の値が失われるので，元のパッケージの添付を利用者に頼んでください．'
    '回答には，結果に含まれる url を出典として添えてください．'
)


class ToolError(Exception):
    pass


def S(props=None, required=None):
    return {'type': 'object', 'properties': props or {}, 'required': required or [], 'additionalProperties': False}


RO = {'readOnlyHint': True}
P_APP = {'type': 'string', 'description': 'app_name か表示名．カーネルは _platform'}
P_PART = {'offset': {'type': 'integer', 'minimum': 0, 'description': '読み始める文字位置（既定 0）'},
          'max_chars': {'type': 'integer', 'minimum': 1, 'maximum': MAX_CHARS_LIMIT,
                        'description': f'返す最大文字数（既定 {MAX_CHARS_DEFAULT}）'}}
P_PAGE = {'limit': {'type': 'integer', 'minimum': 1, 'maximum': 500, 'description': '既定 200'},
          'offset': {'type': 'integer', 'minimum': 0}}
MCP_TOOLS = [
    {'name': 'apsha_list_apps', 'title': 'アプシャ：アプリの目録',
     'description': ('このサイトのアプリとカーネルの app_name・表示名・概要・使える人・版・文書の有無・ファイルとテーブルの数・'
                     '未解決の不具合の数を，アプシャの並び順で返す．query で名前と概要を絞れる．'),
     'inputSchema': S({'query': {'type': 'string', 'description': '名前と概要に含まれる語句'}}), 'annotations': RO},
    {'name': 'apsha_get_app', 'title': 'アプシャ：アプリ1本の中身の一覧',
     'description': ('アプリ1本の正本の要点（ブループリント・ランチャ・ライブラリ・設定名）と，ファイルの一覧，持っているテーブル，'
                     'ほかのアプリのテーブルでソースに名前が出るもの，文書，未解決の不具合を返す（本文は含まない）．'),
     'inputSchema': S({'app': P_APP}, ['app']), 'annotations': RO},
    {'name': 'apsha_read_file', 'title': 'アプシャ：ソースファイルを読む',
     'description': ('アプリのファイル1本の本文を返す．path は apsha_get_app の files にあるもの．資格情報らしい値は伏せ字になる．'
                     '長いときは offset と max_chars で区切るか，start_line と end_line で行を指定して読む．'),
     'inputSchema': S(dict({'app': P_APP, 'path': {'type': 'string', 'description': '例 routes.py，templates/xxx/index.html'},
                            'start_line': {'type': 'integer', 'minimum': 1}, 'end_line': {'type': 'integer', 'minimum': 1}},
                           **P_PART), ['app', 'path']), 'annotations': RO},
    {'name': 'apsha_read_doc', 'title': 'アプシャ：マニュアル・技術仕様書を読む',
     'description': 'アプリのユーザマニュアル（manual）か技術仕様書（spec）の本文を返す．長いときは offset と max_chars で区切って読む．',
     'inputSchema': S(dict({'app': P_APP, 'doc': {'type': 'string', 'enum': list(DOC_TYPES), 'description': '既定 manual'}},
                           **P_PART), ['app']), 'annotations': RO},
    {'name': 'apsha_search', 'title': 'アプシャ：ソースと文書を探す',
     'description': ('語句（固定文字列．大文字と小文字は区別しない）を含む行を探し，アプリ・ファイル・行番号・その行を返す．'
                     'where は code（ソース．既定）か docs（マニュアルと技術仕様書）．app を省くと全アプリとカーネルを探す．'),
     'inputSchema': S({'query': {'type': 'string'}, 'app': P_APP,
                       'where': {'type': 'string', 'enum': ['code', 'docs']},
                       'limit': {'type': 'integer', 'minimum': 1, 'maximum': 500, 'description': '返す行数（既定 100）'}},
                      ['query']), 'annotations': RO},
    {'name': 'apsha_list_tables', 'title': 'アプシャ：テーブルの目録',
     'description': ('実在するテーブルの DB（default・fujinp・public）・名前・行数（概数）・持ち主のアプリ・説明を返す．'
                     'app・db・query（名前と説明の語句）で絞れる．limit と offset で区切る．'),
     'inputSchema': S(dict({'app': P_APP, 'db': {'type': 'string', 'enum': ['default', 'fujinp', 'public']},
                            'query': {'type': 'string'}}, **P_PAGE)), 'annotations': RO},
    {'name': 'apsha_get_table', 'title': 'アプシャ：テーブル1本の定義',
     'description': 'テーブル1本の CREATE 文・行数（概数）・持ち主のアプリ・ソースに名前が出るアプリを返す（中身の行は返さない）．',
     'inputSchema': S({'table': {'type': 'string'},
                       'db': {'type': 'string', 'enum': ['default', 'fujinp', 'public'], 'description': '既定 default'}},
                      ['table']), 'annotations': RO},
    {'name': 'apsha_read_registry', 'title': 'アプシャ：正本の JSON を読む',
     'description': ('アプリパッケージからファイルの本文を除いたもの全部（registry・tables の DDL・documents・issues・版など）を JSON で返す．'
                     'files には各ファイルの大きさ・更新・sha256・伏せた行が入る．改修パッケージを組み立てるときに使う．'
                     '長いので offset と max_chars で区切って読む．'),
     'inputSchema': S(dict({'app': P_APP}, **P_PART), ['app']), 'annotations': RO},
]


# ── 共通 ──

def link(path):
    return 'https://' + request.host + '/app_share' + quote(path)


def _int(args, key, default, lo, hi):
    v = args.get(key)
    if v in (None, ''):
        return default
    try:
        return min(max(int(v), lo), hi)
    except (TypeError, ValueError):
        raise ToolError(f'{key} は整数で指定してください．')


def _part(head, text, args):
    off = _int(args, 'offset', 0, 0, 10 ** 9)
    end = min(off + _int(args, 'max_chars', MAX_CHARS_DEFAULT, 1, MAX_CHARS_LIMIT), len(text))
    tail = f'続きは offset={end} で読めます' if end < len(text) else 'ここで終わり'
    return head + '\n\n' + text[off:end] + f'\n\n［全 {len(text)} 字のうち {min(off, len(text))}〜{end} 字．{tail}］'


def _find(regs, key):
    """app_name か表示名から台帳の行を引く"""
    k = str(key or '').strip()
    hit = [r for r in regs if r['app_name'] == k] or \
          [r for r in regs if k and (r.get('display_name') or '').strip().lower() == k.lower()]
    if len(hit) == 1:
        return hit[0]
    if hit:
        raise ToolError(f'「{k}」は複数あります．app_name で指定してください：' + '，'.join(r['app_name'] for r in hit))
    near = [f"{r['app_name']}（{r.get('display_name') or ''}）" for r in regs
            if k and (k.lower() in r['app_name'].lower() or k.lower() in (r.get('display_name') or '').lower())]
    raise ToolError(f'「{k}」というアプリは台帳にありません．'
                    + ('近いもの：' + '，'.join(near[:10]) if near else 'apsha_list_apps で確かめてください．'))


def _name(r):
    return 'カーネル（ホーム直下と fujinp/ の共通部分）' if r['app_name'] == _s.PLATFORM_ROW \
        else (r.get('display_name') or r['app_name'])


def _launchers(r):
    """ランチャの要点．使える人の表し方は台帳の visibility のまま返す"""
    return [{'endpoint': c.get('endpoint'), 'section': c.get('section'), 'visibility': c.get('visibility'),
             'groups': c.get('groups') or []} for c in _m._jload(r.get('launchers'), []) if isinstance(c, dict)]


def _size(p):
    try:
        return os.path.getsize(p)
    except OSError:
        return 0


# ── 道具 ──

def t_list_apps(args, uid):
    word = str(args.get('query') or '').strip().lower()
    with _m._db() as (cur, conn):
        regs = _s._registry(cur)
        owned = _s._owned_tables(cur)
        cur.execute("SELECT app_name, doc_type, CHAR_LENGTH(content) AS n FROM app_share_documents "
                    "WHERE doc_type IN ('manual','spec')")
        docs = {}
        for d in cur.fetchall():
            docs.setdefault(d['app_name'], {})[d['doc_type']] = d['n'] or 0
        cur.execute("SELECT app_name, COUNT(*) AS n FROM app_share_issues WHERE status='open' GROUP BY app_name")
        issues = {r['app_name']: r['n'] for r in cur.fetchall()}
    out = []
    for r in regs:
        n = r['app_name']
        if word and word not in ' '.join([n, _name(r), r.get('description') or '']).lower():
            continue
        out.append({'app_name': n, 'name': _name(r), 'description': r.get('description') or '',
                    'kind': r.get('kind') or 'app', 'enabled': bool(r.get('enabled', 1)),
                    'visibility': sorted({c['visibility'] for c in _launchers(r) if c['visibility']}),
                    'version': r.get('version_id'), 'files': len(_s._files_of(n)), 'tables': len(owned.get(n, [])),
                    'manual_chars': docs.get(n, {}).get('manual', 0), 'spec_chars': docs.get(n, {}).get('spec', 0),
                    'open_issues': issues.get(n, 0)})
    return {'total': len(out), 'url': link('/catalog'),
            'visibility_labels': {'private': 'admin のみ', 'group': 'グループ', 'domestic': '構成員', 'domestic_group':
                                  '構成員とグループ', 'public': 'ログインした全員', 'open': 'ログイン不要'},
            'apps': out}


def t_get_app(args, uid):
    with _m._db() as (cur, conn):
        regs = _s._registry(cur)
        row = _find(regs, args.get('app'))
        n = row['app_name']
        owned = _s._owned_tables(cur)
        cur.execute("SELECT doc_type, CHAR_LENGTH(content) AS n, updated_at FROM app_share_documents "
                    "WHERE app_name=%s AND doc_type IN ('manual','spec')", (n,))
        docs = {d['doc_type']: {'chars': d['n'] or 0, 'updated_at': _routes._fmt_jst(d['updated_at'])} for d in cur.fetchall()}
        cur.execute("SELECT title, detail FROM app_share_issues WHERE app_name=%s AND status='open' ORDER BY id", (n,))
        issues = [{'title': i['title'], 'detail': i['detail'] or ''} for i in cur.fetchall()]
        live = {(t['db'], t['table']) for t in _s._live_tables(cur) if t.get('table')}
    files, words = [], set()
    for rel, p in sorted(_s._files_of(n).items()):
        t = _s._read_text(p)
        if t and rel.lower().endswith(_s.SCAN_EXTS):
            words.update(_s._TOKEN_RE.findall(t))
        files.append({'path': rel, 'lines': t.count('\n') + 1 if t is not None else None, 'bytes': _size(p),
                      'mtime': _s._mtime(p), 'binary': t is None})
    mine = owned.get(n, [])
    names = {t['table_name'] for t in mine}
    others = [{'table': t['table_name'], 'db': t['db_target'], 'owner': a}
              for a, ts in owned.items() if a != n for t in ts if t['table_name'] in words and t['table_name'] not in names]
    known = {t['table_name'] for ts in owned.values() for t in ts}
    return {'app_name': n, 'name': _name(row), 'description': row.get('description') or '', 'kind': row.get('kind') or 'app',
            'enabled': bool(row.get('enabled', 1)), 'version': row.get('version_id'), 'url': link(f'/source/{n}'),
            'blueprints': _m._jload(row.get('blueprints'), []), 'launchers': _launchers(row),
            'libraries': [x.get('name') for x in _m._jload(row.get('libraries'), []) if isinstance(x, dict)],
            'config_keys': [x.get('name') for x in _m._jload(row.get('config_keys'), []) if isinstance(x, dict)],
            'documents': docs, 'files': files,
            'tables': [{'table': t['table_name'], 'db': t['db_target'], 'note': t.get('note') or '',
                        'exists': (t['db_target'], t['table_name']) in live} for t in mine],
            'uses_tables_of_other_apps': others,
            'uses_tables_without_owner': [{'table': t, 'db': d} for d, t in sorted(live) if t in words and t not in known],
            'open_issues': issues}


def t_read_file(args, uid):
    with _m._db() as (cur, conn):
        n = _find(_s._registry(cur), args.get('app'))['app_name']
    rel = str(args.get('path') or '').strip()
    p = _s._files_of(n).get(rel)
    if not p:
        raise ToolError(f'{n} に {rel or "（空のパス）"} というファイルはありません．apsha_get_app の files で確かめてください．')
    text, enc, hit = _s._file_entry(rel, p)
    if text is None:
        raise ToolError('ファイルを読めませんでした．')
    with open(p, 'rb') as f:
        sha = hashlib.sha256(f.read()).hexdigest()
    head = [f'■ {n}/{rel}', 'url: ' + link(f'/source/{n}/file/{rel}'), f'更新: {_s._mtime(p)}　sha256: {sha}']
    if enc == 'base64':
        head.append('テキストではないファイルなので，base64 で返します')
    else:
        lines = text.split('\n')
        head.append(f'{len(lines)} 行')
        if hit:
            head.append('伏せ字にした行: ' + '，'.join(map(str, hit)))
        if args.get('start_line') or args.get('end_line'):
            a = _int(args, 'start_line', 1, 1, 10 ** 9)
            b = _int(args, 'end_line', len(lines), 1, 10 ** 9)
            if a > len(lines) or b < a:
                raise ToolError(f'行の範囲が正しくありません（このファイルは {len(lines)} 行です）．')
            text = '\n'.join(lines[a - 1:b])
            head.append(f'{a}〜{min(b, len(lines))} 行目')
    return _part('\n'.join(head), text, args)


def t_read_doc(args, uid):
    kind = args.get('doc') or 'manual'
    if kind not in DOC_TYPES:
        raise ToolError('doc は manual か spec で指定してください．')
    with _m._db() as (cur, conn):
        row = _find(_s._registry(cur), args.get('app'))
        cur.execute("SELECT title, content, updated_at FROM app_share_documents WHERE app_name=%s AND doc_type=%s",
                    (row['app_name'], kind))
        d = cur.fetchone()
    if not d or not (d['content'] or '').strip():
        raise ToolError(f'{_name(row)} の{DOC_TYPES[kind]}は登録されていません．')
    return _part(f"■ {_name(row)}（{row['app_name']}）　{DOC_TYPES[kind]}\nurl: {link('/' + kind + '/' + row['app_name'])}\n"
                 f"更新: {_routes._fmt_jst(d['updated_at'])}", d['content'], args)


def t_search(args, uid):
    word = str(args.get('query') or '').strip()
    if not word:
        raise ToolError('query に探す語句を書いてください．')
    where = args.get('where') or 'code'
    if where not in ('code', 'docs'):
        raise ToolError('where は code か docs で指定してください．')
    limit = _int(args, 'limit', 100, 1, 500)
    low = word.lower()
    with _m._db() as (cur, conn):
        regs = _s._registry(cur)
        if args.get('app'):
            regs = [_find(regs, args['app'])]
        if where == 'docs':
            cur.execute("SELECT app_name, doc_type, content FROM app_share_documents WHERE doc_type IN ('manual','spec')")
            docs = {}
            for d in cur.fetchall():
                docs.setdefault(d['app_name'], []).append((d['doc_type'], d['content'] or ''))
    hits, total, per = [], 0, {}
    for r in regs:
        n = r['app_name']
        if where == 'docs':
            texts = sorted(docs.get(n, []))
        else:
            texts = ((rel, _s._read_text(p)) for rel, p in sorted(_s._files_of(n).items()))
        for rel, t in texts:
            if not t or low not in t.lower():
                continue
            if where == 'code':
                t = _s._mask(rel, t)[0]
            for i, ln in enumerate(t.split('\n'), 1):
                at = ln.lower().find(low)
                if at < 0:
                    continue
                total += 1
                per[n] = per.get(n, 0) + 1
                if len(hits) < limit:
                    a = max(at - LINE_MAX // 2, 0) if len(ln) > LINE_MAX else 0
                    hits.append({'app': n, 'doc' if where == 'docs' else 'path': rel, 'line': i,
                                 'text': ('…' if a else '') + ln[a:a + LINE_MAX].strip() + ('…' if len(ln) > a + LINE_MAX else '')})
    return {'query': word, 'where': where, 'total_lines': total, 'shown': len(hits), 'lines_per_app': per,
            'url': link('/source/'), 'hits': hits}


def t_list_tables(args, uid):
    word = str(args.get('query') or '').strip().lower()
    with _m._db() as (cur, conn):
        app = _find(_s._registry(cur), args['app'])['app_name'] if args.get('app') else None
        owned = _s._owned_tables(cur)
        live = _s._live_tables(cur)
    own, note = {}, {}
    for a, ts in owned.items():
        for t in ts:
            own.setdefault((t['db_target'], t['table_name']), []).append(a)
            note.setdefault((t['db_target'], t['table_name']), t.get('note') or '')
    rows = []
    for t in live:
        k = (t['db'], t.get('table'))
        if not t.get('table') or (args.get('db') and t['db'] != args['db']) or (app and app not in own.get(k, [])):
            continue
        desc = note.get(k) or t['comment']
        if word and word not in (t['table'] + ' ' + desc).lower():
            continue
        rows.append({'db': t['db'], 'table': t['table'], 'rows': t['rows'], 'owners': own.get(k, []), 'note': desc,
                     'view': t['view']})
    off = _int(args, 'offset', 0, 0, 10 ** 9)
    lim = _int(args, 'limit', 200, 1, 500)
    return {'total': len(rows), 'offset': off, 'next_offset': off + lim if off + lim < len(rows) else None,
            'errors': [f"{t['db']}: {t['error']}" for t in live if t.get('error')],
            'url': link('/tables/'), 'tables': rows[off:off + lim]}


def t_get_table(args, uid):
    db, table = args.get('db') or 'default', str(args.get('table') or '').strip()
    schema = _m._db_names().get(db)
    if not schema:
        raise ToolError(f'{db} という DB はこのサイトにありません．')
    with _m._db() as (cur, conn):
        cur.execute("SELECT TABLE_NAME, TABLE_TYPE, TABLE_ROWS, TABLE_COMMENT FROM information_schema.TABLES "
                    "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s", (schema, table))
        info = cur.fetchone()
        if not info:
            raise ToolError(f'{db} の DB に {table or "（空の名前）"} というテーブルはありません．apsha_list_tables で確かめてください．')
        table = info['TABLE_NAME']
        own, toks = _s._relations(cur)
        cur.execute("SELECT app_name, note FROM app_share_tables WHERE table_name=%s AND db_target=%s", (table, db))
        note = '，'.join(r['note'] for r in cur.fetchall() if r['note'])
    return {'db': db, 'table': table, 'view': info['TABLE_TYPE'] == 'VIEW', 'rows': info['TABLE_ROWS'],
            'note': note or info['TABLE_COMMENT'] or '', 'owners': own.get(table, []),
            'named_in_source_of': _s._users_of(table, own, toks), 'url': link(f'/tables/{db}/{table}'),
            'ddl': _m._show_create(schema, table) or ''}


def t_read_registry(args, uid):
    with _m._db() as (cur, conn):
        n = _find(_s._registry(cur), args.get('app'))['app_name']
    pkg, files, err = _s.registry_package(n, uid)
    if not pkg:
        raise ToolError('正本を組み立てられませんでした' + (f'：{err}' if err else '．'))
    return _part(f"■ {n} の正本（JSON）\nurl: {link(f'/source/{n}/registry')}",
                 json.dumps(pkg, ensure_ascii=False, indent=1, default=str), args)


HANDLERS = {'apsha_list_apps': t_list_apps, 'apsha_get_app': t_get_app, 'apsha_read_file': t_read_file,
            'apsha_read_doc': t_read_doc, 'apsha_search': t_search, 'apsha_list_tables': t_list_tables,
            'apsha_get_table': t_get_table, 'apsha_read_registry': t_read_registry}


def mcp_call(name, args, uid):
    """オールの窓口から呼ばれる．拒否は PermissionError，引数の誤りは ValueError"""
    if not uid or not _routes.check_admin_permission(uid):
        raise PermissionError('アプシャの道具は admin だけが使えます．')
    fn = HANDLERS.get(name)
    if not fn:
        raise ValueError(f'アプシャに {name} という道具はありません．')
    try:
        return fn(args or {}, uid)
    except ToolError as e:
        raise ValueError(str(e))
