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
# Source: https://github.com/u-fukuchiyama/fujin-p

"""
official_data_archive.mcpapi - オール（all_portal）の MCP 窓口に渡す口（2026-12-30）

オールは，このファイルの MCP_TOOLS を道具の一覧に足し，呼ばれたら mcp_call(name, args, uid) を呼ぶ．
認証・記録・コネクタの ON／OFF はオールが受け持つ．道具はすべて読むだけで，admin だけが使える．

渡すのは，登録簿（official_data_archive_tables）に載った公式テーブルと，単一指標・複合指標だけ．
登録簿に無いテーブルは，名前を指定されても読まない．準備中（is_public=0）のテーブルは画面と同じく
admin には見えるので渡すが，結果に「準備中」と明記する．
指標は，画面と同じ検査（_validate_select）と実行（_run_indicator_query）を通す．
絞り込みの列名は実在する列だけを受け付け，値は必ずプレースホルダで渡す．
"""
import datetime
import decimal
import json
import logging

import mysql.connector
from flask import request

from . import routes as R

ROWS_DEFAULT = 200
ROWS_MAX = 1000
CHARS_MAX = 50000        # 1回に返す行の本文の合計（これを超える手前で区切る）
IN_MAX = 200
STATUS = {True: '公開中', False: '準備中'}
OPS = {'eq': '=', 'ne': '<>', 'lt': '<', 'le': '<=', 'gt': '>', 'ge': '>='}
OPS_ALL = list(OPS) + ['contains', 'in', 'empty', 'not_empty']

MCP_SUMMARY = '大学の公式データ：公式テーブルの目録・列の定義・中身と，単一指標・複合指標の値'

MCP_INSTRUCTIONS = (
    '公式データ集（koshiki_ で始まる道具）は，大学の公式データ（学生・入試・教員・財務・地域連携などの SQL テーブル）と指標です．'
    '数字を問われたら，まず koshiki_list_tables に語句を渡して該当するテーブルを探し（列名からも探せます），'
    'koshiki_get_table で列と更新の状態を確かめ，koshiki_read_table で必要な列と条件に絞って読みます．'
    '推移の指標がすでに作られていることがあるので，koshiki_list_indicators も見て，koshiki_read_indicator で値を読みます．'
    'total_rows と next_offset を見て，途中までの行で合計や比率を出さないでください．'
    'status が「準備中」のテーブルと，draft_tables の付いた指標は，確認の済んでいない数字です．使うときはそのことを必ず添えてください．'
    '回答には，テーブルの名前と，結果に含まれる url を出典として添えてください．'
)


class ToolError(Exception):
    pass


def S(props=None, required=None):
    return {'type': 'object', 'properties': props or {}, 'required': required or [], 'additionalProperties': False}


RO = {'readOnlyHint': True}
P_TABLE = {'table': {'type': 'string', 'description': 'テーブル名か表示名'},
           'db': {'type': 'string', 'enum': list(R.DB_CHOICES), 'description': '同じ名前が複数の DB にあるときに指定する'}}
MCP_TOOLS = [
    {'name': 'koshiki_list_tables', 'title': '公式データ集：公式テーブルの目録',
     'description': ('登録された公式テーブルの名前・表示名・説明・DB・行数・状態（公開中／準備中）を返す．'
                     'query の語句で，名前・表示名・説明・列名から絞れる（空白で区切るとすべてを含むもの）．'),
     'inputSchema': S({'query': {'type': 'string'}}), 'annotations': RO},
    {'name': 'koshiki_get_table', 'title': '公式データ集：テーブルの列と更新の状態',
     'description': '公式テーブル1本の列（名前・型・コメント），行数，状態，最終更新，更新担当，更新期日，最終状態を返す（中身は返さない）．',
     'inputSchema': S(P_TABLE, ['table']), 'annotations': RO},
    {'name': 'koshiki_read_table', 'title': '公式データ集：テーブルの中身を読む',
     'description': ('公式テーブルの行を返す．rows は columns と同じ順の値の配列．columns で列を選び，filters で行を絞り，order_by で並べる．'
                     f'1回に limit 行まで（既定 {ROWS_DEFAULT}，最大 {ROWS_MAX}）．文字が多いと手前で区切るので，続きは next_offset で読む．'
                     'total_rows は条件に合う行の総数．'),
     'inputSchema': S(dict(P_TABLE, **{
         'columns': {'type': 'array', 'items': {'type': 'string'}, 'description': '返す列（省くと全部）'},
         'filters': {'type': 'array', 'description': 'すべてを満たす行を返す',
                     'items': S({'column': {'type': 'string'},
                                 'op': {'type': 'string', 'enum': OPS_ALL,
                                        'description': 'eq 等しい／ne 等しくない／lt・le・gt・ge 大小／contains 含む／in どれか（value は配列）／empty 空／not_empty 空でない'},
                                 'value': {'description': '比べる値（数・文字列．in のときは配列）'}}, ['column', 'op'])},
         'order_by': {'type': 'array', 'items': {'type': 'string'}, 'description': '並べる列．先頭に - を付けると降順'},
         'limit': {'type': 'integer', 'minimum': 1, 'maximum': ROWS_MAX},
         'offset': {'type': 'integer', 'minimum': 0}}), ['table']), 'annotations': RO},
    {'name': 'koshiki_list_indicators', 'title': '公式データ集：指標の目録',
     'description': ('単一指標（single．SQL で定義した推移など）と複合指標（composite．単一指標の重ね合わせ）の id と名前を，表示順で返す．'
                     'query で名前と定義の SQL から絞れる．'),
     'inputSchema': S({'query': {'type': 'string'}}), 'annotations': RO},
    {'name': 'koshiki_read_indicator', 'title': '公式データ集：指標の値を読む',
     'description': '指標1件の値を，いまの公式テーブルから計算して返す．定義の SQL も付く．複合指標では，構成する単一指標ごとに返す．',
     'inputSchema': S({'kind': {'type': 'string', 'enum': ['single', 'composite']}, 'id': {'type': 'integer'}},
                      ['kind', 'id']), 'annotations': RO},
]


# ── 共通 ──

def link(path):
    return 'https://' + request.host + '/official_data_archive' + path


def _rows(sql, args=(), db='default'):
    conn = mysql.connector.connect(**R.DB_CHOICES[db]())
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute(sql, args)
        rows = cur.fetchall()
        cur.close()
        return rows
    finally:
        conn.close()


def _val(v):
    """JSON で返せる値にする．DECIMAL は数にする（文字列にすると計算に使えないため）"""
    if isinstance(v, decimal.Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    if isinstance(v, datetime.datetime):
        return v.strftime('%Y-%m-%d %H:%M:%S')
    return R.safe_val(v)


def _words(args):
    return [w for w in str(args.get('query') or '').replace('\u3000', ' ').lower().split() if w]


def _hit(words, *texts):
    s = ' '.join(t or '' for t in texts).lower()
    return all(w in s for w in words)


def _int(args, key, default, lo, hi):
    v = args.get(key)
    if v in (None, ''):
        return default
    try:
        return min(max(int(v), lo), hi)
    except (TypeError, ValueError):
        raise ToolError(f'{key} は整数で指定してください．')


def _registry(uid):
    """登録簿の行（この人に見えるもの）"""
    rows = _rows("SELECT t.id, t.table_name, t.database_name, t.display_name, t.note, t.is_public, "
                 "t.manager_group_id, t.updater_group_id FROM official_data_archive_tables t "
                 "ORDER BY t.table_name, t.database_name")
    return [r for r in rows if r['database_name'] in R.DB_CHOICES and R.can_see_item(uid, r, is_global=True)]


def _find(args, uid):
    """テーブル名か表示名から登録簿の1行を引く．登録簿に無いものは読まない"""
    key = str(args.get('table') or '').strip()
    regs = [r for r in _registry(uid) if not args.get('db') or r['database_name'] == args['db']]
    hit = [r for r in regs if key and r['table_name'].lower() == key.lower()] or \
          [r for r in regs if key and (r['display_name'] or '').strip().lower() == key.lower()]
    if len(hit) == 1:
        return hit[0]
    if hit:
        raise ToolError(f'「{key}」は複数あります．db かテーブル名で指定してください：'
                        + '，'.join(f"{r['database_name']} の {r['table_name']}" for r in hit))
    near = [r['table_name'] for r in regs if key and _hit([key.lower()], r['table_name'], r['display_name'])]
    raise ToolError(f'「{key}」という公式テーブルは登録されていません．'
                    + ('近いもの：' + '，'.join(near[:10]) if near else 'koshiki_list_tables で確かめてください．'))


def _head(r):
    return {'table': r['table_name'], 'name': r['display_name'] or r['table_name'], 'note': r['note'] or '',
            'db': r['database_name'], 'status': STATUS[bool(r['is_public'])]}


def _table_link(r):
    return link('/report/tables#t%d' % r['id'])


# ── 道具 ──

def t_list_tables(args, uid):
    regs, words = _registry(uid), _words(args)
    cols = {}
    if words:
        for db in {r['database_name'] for r in regs}:
            for c in _rows("SELECT TABLE_NAME AS t, COLUMN_NAME AS c FROM information_schema.COLUMNS "
                           "WHERE TABLE_SCHEMA = DATABASE()", db=db):
                cols.setdefault((db, c['t'].lower()), []).append(c['c'])
    out = []
    by_db = {}
    for r in regs:
        names = cols.get((r['database_name'], r['table_name'].lower()), [])
        if words and not _hit(words, r['table_name'], r['display_name'], r['note'], *names):
            continue
        x = dict(_head(r), rows=None)
        m = [c for c in names if any(w in c.lower() for w in words)]
        if m:
            x['matched_columns'] = m[:20]
        out.append(x)
        by_db.setdefault(r['database_name'], []).append(x)
    for db, items in by_db.items():
        conn = mysql.connector.connect(**R.DB_CHOICES[db]())
        try:
            cur = conn.cursor()
            for x in items:
                try:
                    cur.execute('SELECT COUNT(*) FROM ' + R._q(x['table']))
                    x['rows'] = cur.fetchone()[0]
                except Exception as e:
                    logging.warning('official_data_archive mcpapi count %s: %s', x['table'], e)
                    x['error'] = 'テーブルを読めません'
            cur.close()
        finally:
            conn.close()
    return {'total': len(out), 'registered': len(regs), 'url': link('/'), 'tables': out}


def _columns(r):
    try:
        return _rows('SHOW FULL COLUMNS FROM ' + R._q(r['table_name']), db=r['database_name'])
    except mysql.connector.Error as e:
        raise ToolError(f"{r['table_name']} を読めません：{e}")


def t_get_table(args, uid):
    r = _find(args, uid)
    cols = _columns(r)
    n = _rows('SELECT COUNT(*) AS n FROM ' + R._q(r['table_name']), db=r['database_name'])[0]['n']
    conn = mysql.connector.connect(**R.DatabaseConfig.default())
    try:
        cur = conn.cursor(dictionary=True)
        st = (R._status_rows(cur, r['id']) or [{}])[0]
        cur.close()
    finally:
        conn.close()
    return dict(_head(r), rows=n, url=_table_link(r),
                last_updated_at=st.get('last_updated_at') or None, updater_group=st.get('updater_group_label') or None,
                due_date=st.get('due_date') or None, final_status=st.get('final_status') or None,
                pending_updates=st.get('pending_count') or 0,
                columns=[{'name': c['Field'], 'type': c['Type'], 'comment': c['Comment'] or ''} for c in cols])


def _where(filters, names):
    """絞り込みの (SQL, 値)．列名は実在するものだけ"""
    if filters in (None, ''):
        return '', []
    if not isinstance(filters, list):
        raise ToolError('filters は配列で指定してください．')
    parts, vals = [], []
    for f in filters:
        if not isinstance(f, dict):
            raise ToolError('filters の要素は column・op・value を持つ形で指定してください．')
        col, op, v = _col(f.get('column'), names), f.get('op'), f.get('value')
        if op not in OPS_ALL:
            raise ToolError('op は ' + '，'.join(OPS_ALL) + ' のどれかで指定してください．')
        if op == 'empty':
            parts.append(f"({col} IS NULL OR CAST({col} AS CHAR) = '')")
        elif op == 'not_empty':
            parts.append(f"({col} IS NOT NULL AND CAST({col} AS CHAR) <> '')")
        elif op == 'in':
            if not isinstance(v, list) or not v or len(v) > IN_MAX or not all(_scalar(x) for x in v):
                raise ToolError(f'in の value は，数か文字列の配列（1〜{IN_MAX} 個）で指定してください．')
            parts.append(f"{col} IN ({', '.join(['%s'] * len(v))})")
            vals += v
        elif not _scalar(v):
            raise ToolError(f'{op} の value は，数か文字列で指定してください．')
        elif op == 'contains':
            parts.append(f'LOCATE(%s, CAST({col} AS CHAR)) > 0')
            vals.append(str(v))
        else:
            parts.append(f'{col} {OPS[op]} %s')
            vals.append(v)
    return (' WHERE ' + ' AND '.join(parts)) if parts else '', vals


def _scalar(v):
    return isinstance(v, (int, float, str)) and not isinstance(v, bool)


def _col(name, names):
    """列名を確かめて，SQL に書ける形にする"""
    if name not in names:
        raise ToolError(f'「{name}」という列はありません．列：' + '，'.join(names))
    return R._q(name)


def t_read_table(args, uid):
    r = _find(args, uid)
    info = _columns(r)
    names = [c['Field'] for c in info]
    pick = args.get('columns') or names
    if not isinstance(pick, list):
        raise ToolError('columns は列名の配列で指定してください．')
    pick = list(dict.fromkeys(pick))
    sel = ', '.join(_col(c, names) for c in pick)
    where, vals = _where(args.get('filters'), names)
    order, seen = [], set()
    by = args.get('order_by') or []
    if not isinstance(by, list):
        raise ToolError('order_by は列名の配列で指定してください．')
    for c in by:
        c = str(c)
        desc = c.startswith('-') and c not in names
        c = c[1:] if desc else c
        order.append(_col(c, names) + (' DESC' if desc else ''))
        seen.add(c)
    if order:
        # 同じ値の行の順が読むたびに変わると，区切って読んだときに抜けや重なりが出る．残りの列も添えて順を決める
        order += [R._q(c['Field']) for c in info if c['Field'] not in seen
                  and not any(t in c['Type'].lower() for t in ('text', 'blob', 'json'))]
    lim, off = _int(args, 'limit', ROWS_DEFAULT, 1, ROWS_MAX), _int(args, 'offset', 0, 0, 10 ** 9)
    t = R._q(r['table_name'])
    conn = mysql.connector.connect(**R.DB_CHOICES[r['database_name']]())
    try:
        cur = conn.cursor()
        cur.execute(f'SELECT COUNT(*) FROM {t}{where}', tuple(vals))
        total = cur.fetchone()[0]
        cur.execute(f"SELECT {sel} FROM {t}{where}{' ORDER BY ' + ', '.join(order) if order else ''} LIMIT %s OFFSET %s",
                    tuple(vals) + (lim, off))
        got = cur.fetchall()
        cur.close()
    except mysql.connector.Error as e:
        raise ToolError(f"{r['table_name']} を読めません：{e}")
    finally:
        conn.close()
    rows, size = [], 0
    for g in got:
        row = [_val(v) for v in g]
        size += len(json.dumps(row, ensure_ascii=False, default=str))
        if rows and size > CHARS_MAX:
            break
        rows.append(row)
    end = off + len(rows)
    return dict(_head(r), url=_table_link(r), total_rows=total, offset=off, shown=len(rows),
                next_offset=end if end < total and rows else None, columns=pick, rows=rows)


def t_list_indicators(args, uid):
    words = _words(args)
    iv = _rows("SELECT id, name, query FROM official_data_archive_indicator_views ORDER BY sort_order, name")
    cp = _rows("SELECT id, name FROM official_data_archive_composites ORDER BY sort_order, name")
    parts = {}
    for p in _rows("SELECT cc.composite_id, v.name FROM official_data_archive_composite_components cc "
                   "JOIN official_data_archive_indicator_views v ON v.id = cc.indicator_view_id ORDER BY cc.seq"):
        parts.setdefault(p['composite_id'], []).append(p['name'])
    return {'url': link('/report/indicators'),
            'single': [{'id': v['id'], 'name': v['name']} for v in iv if _hit(words, v['name'], v['query'])],
            'composite': [{'id': c['id'], 'name': c['name'], 'parts': parts.get(c['id'], [])} for c in cp
                          if _hit(words, c['name'], *parts.get(c['id'], []))]}


def _drafts():
    """準備中の公式テーブル {名前の小文字: 名前}（指標の実行先の DB のもの）"""
    return {r['table_name'].lower(): r['table_name'] for r in _rows(
        "SELECT table_name FROM official_data_archive_tables WHERE is_public = 0 AND database_name = %s", (R.INDICATOR_DB,))}


def _run(name, query, drafts):
    out = {'name': name, 'definition': query}
    # 準備中のテーブルから計算した値には，その名前を添える
    used = sorted({drafts[x.lower()] for m in R._Q_IDENT_RE.findall(query or '') for x in m if x.lower() in drafts})
    if used:
        out['draft_tables'] = used
    q, err = R._validate_select(query)
    if err:
        return dict(out, error=err)
    try:
        cols, rows, cut = R._run_indicator_query(q, R.INDICATOR_MAX_ROWS)
    except Exception as e:
        return dict(out, error=f'クエリ実行エラー：{e}')
    return dict(out, columns=cols, rows=[[_val(x.get(c)) for c in cols] for x in rows], truncated=cut)


def t_read_indicator(args, uid):
    kind, iid = args.get('kind'), _int(args, 'id', 0, 0, 10 ** 9)
    if kind == 'single':
        v = R._get_indicator(iid)
        if not v:
            raise ToolError('その id の単一指標はありません．koshiki_list_indicators で確かめてください．')
        return dict({'kind': kind, 'id': iid, 'url': link('/report/indicators#iv-%d' % iid)}, **_run(v['name'], v['query'], _drafts()))
    if kind != 'composite':
        raise ToolError('kind は single か composite で指定してください．')
    c = _rows("SELECT id, name FROM official_data_archive_composites WHERE id = %s", (iid,))
    if not c:
        raise ToolError('その id の複合指標はありません．koshiki_list_indicators で確かめてください．')
    parts = _rows("SELECT v.id, v.name, v.query FROM official_data_archive_composite_components cc "
                  "LEFT JOIN official_data_archive_indicator_views v ON v.id = cc.indicator_view_id "
                  "WHERE cc.composite_id = %s ORDER BY cc.seq", (iid,))
    drafts = _drafts()
    return {'kind': kind, 'id': iid, 'name': c[0]['name'], 'url': link('/report/indicators#cp-%d' % iid),
            'parts': [dict({'id': p['id']}, **_run(p['name'], p['query'], drafts)) if p['id'] else
                      {'id': None, 'error': '構成する単一指標が削除されています'} for p in parts]}


HANDLERS = {'koshiki_list_tables': t_list_tables, 'koshiki_get_table': t_get_table, 'koshiki_read_table': t_read_table,
            'koshiki_list_indicators': t_list_indicators, 'koshiki_read_indicator': t_read_indicator}


def mcp_call(name, args, uid):
    """オールの窓口から呼ばれる．拒否は PermissionError，引数の誤りは ValueError"""
    if not uid or R._get_user_category(uid) != 'admin':
        raise PermissionError('公式データ集の道具は admin だけが使えます．')
    fn = HANDLERS.get(name)
    if not fn:
        raise ValueError(f'公式データ集に {name} という道具はありません．')
    try:
        return fn(args or {}, uid)
    except ToolError as e:
        raise ValueError(str(e))
