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

"""エミュレート中だけ働く差し替えと歯止め

エミュレート中かどうかは ContextVar（EMU）で持つ．値が None の平常時は，ここで取り付けた
関数はすべて元の処理をそのまま呼ぶ．エミュレート中は次のことをする．

  所属の差し替え
      SELECT の中の user_group_memberships と users を，「実物の行 ＋ 仮想の人の行」の
      導出表に置き換える．まいぐるの公開 API も，表を直接引くアプリも，同じ結果になる．
      DB には何も書かない．
  書き込みの歯止め
      1. 読み取り以外の SQL はサーバへ送らず，0 件の処理として扱う
      2. 接続を READ ONLY にする（1 をすり抜けた SQL は MySQL が拒否する）
      3. 外部サイトへの送信（POST など）とメールの送信を止める
"""

import re
import time
import http.client
import smtplib
from contextvars import ContextVar

import mysql.connector
from config import Config

EMU = ContextVar('terminal_emulator', default=None)

VIRTUAL_USER_ID = 2000000000            # 実在しない users.id
VIRTUAL_EMAIL = 'terminal-emulator@example.invalid'
VIRTUAL_NAME = '仮想ユーザ'
VIRTUAL_AFFILIATION = '端末エミュレータ'

ER_READ_ONLY_TRANSACTION = 1792


class Emulation:
    """1リクエスト分のエミュレートの状態"""

    def __init__(self, category, group_ids):
        self.category = category
        self.group_ids = [int(g) for g in group_ids]
        self.endpoint = None
        self.blocked = []      # 止めた書き込み・送信
        self.asked = []        # 名前で照会されたグループ

    def note_blocked(self, text):
        text = re.sub(r'\s+', ' ', str(text)).strip()[:80]
        if text not in self.blocked and len(self.blocked) < 8:
            self.blocked.append(text)

    def note_asked(self, name):
        name = str(name)[:80]
        if name not in self.asked and len(self.asked) < 12:
            self.asked.append(name)


class EmulatorBlocked(OSError):
    """エミュレート中に止めた外部送信"""


# ============================================================
# 所属の差し替え（SQL の書き換え）
# ============================================================

_READ_RE = re.compile(
    r'^(?:\s|\(|/\*.*?\*/|--[^\n]*\n|#[^\n]*\n)*'
    r'(SELECT|WITH|SHOW|DESC|DESCRIBE|EXPLAIN|SET|USE|START|BEGIN|COMMIT|ROLLBACK|SAVEPOINT|RELEASE|DO|VALUES|TABLE)\b',
    re.I | re.S)
_UNLOCK_RE = re.compile(r'\bREAD\s+WRITE\b|\b(?:transaction|tx)_read_only\b', re.I)
_TABLE_RE = re.compile(
    r'\b(?P<kw>FROM|JOIN)(?P<sp>\s+)'
    r'(?:`?(?P<db>[\w$]+)`?\s*\.\s*)?`?(?P<table>users|user_group_memberships)`?(?![\w$`.])'
    r'(?P<tail>(?:\s+AS)?\s+`?(?P<alias>\w+)`?)?', re.I)
_NOT_ALIAS = frozenset('''where join left right inner outer cross natural straight_join on using group order
    having limit union except intersect for lock use force ignore window set procedure into partition as
    '''.split())
_ASK_RE = re.compile(r'FROM\s+(?:`?[\w$]+`?\.)?`?user_groups`?\s+(?:AS\s+)?(?:\w+\s+)?WHERE\s+(?:\w+\.)?`?name`?\s*=\s*%s',
                     re.I)

_columns = {}            # 表名 -> (取得時刻, 列の一覧)
_COLUMNS_TTL = 600


def _load_columns(table):
    hit = _columns.get(table)
    if hit and time.time() - hit[0] < _COLUMNS_TTL:
        return hit[1]
    from db import DatabaseConfig
    conn = _orig_connect(**DatabaseConfig.default())
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute(f'SHOW COLUMNS FROM `{table}`')
        cols = []
        for r in cur.fetchall():
            typ = r['Type']
            typ = typ.decode() if isinstance(typ, (bytes, bytearray)) else typ
            cols.append((r['Field'], typ.lower(), r['Null'] == 'YES'))
        cur.close()
    finally:
        conn.close()
    _columns[table] = (time.time(), cols)
    return cols


def _text(s):
    """文字列を16進の文字列リテラルにする（引用符と % を SQL に出さない）"""
    return '_utf8mb4 0x' + str(s).encode('utf-8').hex() if s else "''"


def _virtual_row(cols, values):
    out = []
    for name, typ, nullable in cols:
        if name in values:
            out.append(values[name])
        elif nullable:
            out.append('NULL')
        elif typ.startswith(('datetime', 'timestamp', 'date')):
            out.append('NOW()')
        elif re.match(r'(tiny|small|medium|big)?int|decimal|float|double', typ):
            out.append('0')
        else:
            out.append("''")
    return 'SELECT ' + ', '.join(out)


def _derived(table, emu):
    cols = _load_columns(table)
    head = ('SELECT ' + ', '.join(f'`{c[0]}`' for c in cols) + f' FROM `{Config.DB_DEFAULT}`.`{table}`')
    if table == 'users':
        rows = [_virtual_row(cols, {
            'id': str(VIRTUAL_USER_ID), 'email': _text(VIRTUAL_EMAIL), 'full_name': _text(VIRTUAL_NAME),
            'category': _text(emu.category), 'affiliation': _text(VIRTUAL_AFFILIATION), 'is_active': '1'})]
    else:
        rows = [_virtual_row(cols, {
            'id': str(VIRTUAL_USER_ID + i), 'group_id': str(g), 'user_id': str(VIRTUAL_USER_ID)})
            for i, g in enumerate(emu.group_ids)]
    return '(' + ' UNION ALL '.join([head] + rows) + ')'


def rewrite(sql, emu, database=None):
    """SELECT の中の users と user_group_memberships に仮想の人の行を足す"""
    if not re.match(r'^(?:\s|\(|/\*.*?\*/|--[^\n]*\n|#[^\n]*\n)*(SELECT|WITH)\b', sql, re.I | re.S):
        return sql

    def _sub(m):
        db = m.group('db') or database
        if db and db != Config.DB_DEFAULT:
            return m.group(0)
        table = m.group('table').lower()
        alias, tail = m.group('alias'), m.group('tail') or ''
        if alias and alias.lower() not in _NOT_ALIAS:
            tail_out = f' AS `{alias}`'
        else:
            tail_out = f' AS `{table}`' + tail
        return m.group('kw') + m.group('sp') + _derived(table, emu) + tail_out

    return _TABLE_RE.sub(_sub, sql)


# ============================================================
# DB 接続
# ============================================================

def _arm(conn, emu, database):
    """エミュレート中に開いた接続を読み取り専用にし，SQL を通す関門を付ける"""
    cur = conn.cursor()
    try:
        # users を導出表に替えると主キーへの従属が切れるので，GROUP BY の検査だけ緩める
        cur.execute("SET SESSION sql_mode = REPLACE(@@SESSION.sql_mode, 'ONLY_FULL_GROUP_BY', '')")
        cur.execute('SET SESSION TRANSACTION READ ONLY')
    finally:
        cur.close()

    orig_cursor = conn.cursor

    def cursor(*args, **kwargs):
        c = orig_cursor(*args, **kwargs)
        orig_execute = c.execute

        def skip(sql, multi=False):
            emu.note_blocked(sql)
            orig_execute('DO 0')          # 結果なし・0 件の状態にそろえる
            return iter([c]) if multi else None

        def execute(operation, params=None, *a, **k):
            sql = operation.decode('utf-8') if isinstance(operation, (bytes, bytearray)) else str(operation)
            if not _READ_RE.match(sql) or _UNLOCK_RE.search(sql):
                return skip(sql, k.get('multi') or (a and a[0]))
            if params and _ASK_RE.search(sql):
                try:
                    emu.note_asked(params[0] if not isinstance(params, dict) else next(iter(params.values())))
                except Exception:
                    pass
            sql2 = rewrite(sql, emu, database)
            try:
                if params is None:
                    return orig_execute(sql2, *a, **k)
                return orig_execute(sql2, params, *a, **k)
            except mysql.connector.Error as e:
                if e.errno == ER_READ_ONLY_TRANSACTION:
                    return skip(sql, k.get('multi'))
                raise

        def executemany(operation, seq_params):
            sql = operation.decode('utf-8') if isinstance(operation, (bytes, bytearray)) else str(operation)
            if not _READ_RE.match(sql):
                return skip(sql)
            for p in seq_params:
                execute(sql, p)

        def callproc(procname, args=()):
            skip(f'CALL {procname}')
            return args

        c.execute, c.executemany, c.callproc = execute, executemany, callproc
        return c

    conn.cursor = cursor
    return conn


_orig_connect = getattr(mysql.connector.connect, '_terminal_emulator_orig', mysql.connector.connect)


def _connect(*args, **kwargs):
    conn = _orig_connect(*args, **kwargs)
    emu = EMU.get()
    if emu is None:
        return conn
    try:
        return _arm(conn, emu, kwargs.get('database') or kwargs.get('db'))
    except Exception:
        conn.close()                      # 歯止めを付けられない接続は渡さない
        raise


_connect._terminal_emulator_orig = _orig_connect
mysql.connector.connect = _connect


# ============================================================
# 外部への送信とメール
# ============================================================

# POST でも読み取りにあたるもの（アクセストークンの更新，Slack の参照系）
_POST_OK_HOSTS = frozenset({'oauth2.googleapis.com'})
_SLACK_READ_RE = re.compile(
    r'/api/(?:auth\.test|[\w.]+\.(?:list|info|history|replies|members|lookupByEmail|getPermalink))(?:\?|$)')

_orig_putrequest = getattr(http.client.HTTPConnection.putrequest, '_terminal_emulator_orig',
                           http.client.HTTPConnection.putrequest)


def _putrequest(self, method, url, *args, **kwargs):
    emu = EMU.get()
    if emu is not None and method.upper() not in ('GET', 'HEAD', 'OPTIONS'):
        host = getattr(self, '_tunnel_host', None) or self.host or ''
        if isinstance(host, bytes):
            host = host.decode('ascii', 'replace')
        ok = host in _POST_OK_HOSTS or (host.endswith('slack.com') and _SLACK_READ_RE.search(url))
        if not ok:
            emu.note_blocked(f'外部への送信 {method} {host}')
            raise EmulatorBlocked('端末エミュレータでは外部への送信を止めています')
    return _orig_putrequest(self, method, url, *args, **kwargs)


_putrequest._terminal_emulator_orig = _orig_putrequest
http.client.HTTPConnection.putrequest = _putrequest

_orig_smtp_connect = getattr(smtplib.SMTP.connect, '_terminal_emulator_orig', smtplib.SMTP.connect)


def _smtp_connect(self, *args, **kwargs):
    emu = EMU.get()
    if emu is not None:
        emu.note_blocked('メールの送信')
        raise EmulatorBlocked('端末エミュレータではメールの送信を止めています')
    return _orig_smtp_connect(self, *args, **kwargs)


_smtp_connect._terminal_emulator_orig = _orig_smtp_connect
smtplib.SMTP.connect = _smtp_connect


def armed():
    """歯止めが付いたままか（ほかのコードに上書きされていたらエミュレートしない）"""
    return (mysql.connector.connect is _connect
            and http.client.HTTPConnection.putrequest is _putrequest
            and smtplib.SMTP.connect is _smtp_connect)
