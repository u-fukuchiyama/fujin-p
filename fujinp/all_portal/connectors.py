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

"""オール：コネクタ（Claude に情報を渡すアプリの口）の台帳と ON／OFF（2026-12-29）

オールは，このサイトの FUJIN-P アプリが持つ MCP の口を1つの窓口（/all_portal/mcp）に束ね，
どれを Claude に見せるかを決める設定アプリである．口は次の2種類で，どちらも1行のコネクタとして扱う．

  文書ポータル（オールの内蔵．キーは all_portal）… 登録した URL の文書を読む道具
  アプリ …… アプシャ台帳に登録されたアプリが mcpapi.py に次のものを持てば，自動で見つけて並べる
      MCP_TOOLS          道具の定義の並び（名前は giji_ のような短い前置きで分ける）
      mcp_call(name, args, uid)  道具の実行．拒否は PermissionError／ValueError を投げる
                         返すのは文字列か JSON にできる値．画像も渡すときは {'mcp_content': [MCP の content の並び]}
      MCP_INSTRUCTIONS   任意．窓口の説明に足す文
      MCP_SUMMARY        任意．「渡すもの」に出す短い説明（無ければアプシャ台帳の説明）

ON／OFF と優先順位数は all_connectors に持つ．行が無いアプリは OFF とみなす（新しいアプリは OFF で始まる）．
ON／OFF は呼び出しのたびに表を読むので，切り替えはすぐ効く（道具の一覧の見え方は Claude の側の更新による）．
"""

import importlib
import logging
import re
import time

from .core import cursor, now_jst

logger = logging.getLogger(__name__)

DOCS = 'all_portal'       # 文書ポータル（オールの内蔵の口）のキー
DOCS_NAME = '文書ポータル'
DOCS_SUMMARY = '登録した URL の文書（公開文書・学内文書・アプリのソースなど）の目録と本文'
# この版より前からオールの窓口につながっていたアプリ．すでに使っているサイトでは ON で引き継ぐ
INHERIT = ('agenda_minutes', 'kitare_management')
TTL = 60                  # 秒．アプシャで発行し直したアプリを，Reload なしでもしばらくで拾う

_found = {'at': 0.0, 'apps': {}}


def registry_apps():
    from ..registry import load_registry
    return [a for a in load_registry().get('apps', [])
            if a.get('enabled', True) and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', a.get('app_name') or '')
            and a['app_name'] != DOCS]


def discover(own_names=()):
    """MCP の口を持つアプリを探す．{アプリ名: {name, icon, summary, endpoint, tools, call, notes, error}}
    道具の名前がオールか先に見つけたアプリと重なるものは使わない"""
    if time.time() - _found['at'] < TTL:
        return _found['apps']
    out, used = {}, set(own_names)
    try:
        apps = registry_apps()
    except Exception as e:
        logger.warning('all_portal connectors: registry: %s', e)
        apps = []
    pkg = __package__.rsplit('.', 1)[0]
    for a in apps:
        n = a['app_name']
        x = {'app_name': n, 'name': a.get('display_name') or n, 'icon': a.get('icon') or '📦',
             'summary': a.get('description') or '', 'tools': [], 'call': None, 'notes': '', 'error': '',
             'endpoint': next((c.get('endpoint') for c in a.get('launchers') or [] if c.get('endpoint')), None)}
        try:
            mod = importlib.import_module(f'..{n}.mcpapi', __package__)
        except ModuleNotFoundError as e:
            if e.name in (f'{pkg}.{n}', f'{pkg}.{n}.mcpapi'):
                continue                                   # 口を持たないアプリ
            logger.warning('all_portal connectors: %s.mcpapi: %s', n, e)
            x['error'] = f'読み込めません（{e}）'
            out[n] = x
            continue
        except Exception as e:
            logger.exception('all_portal connectors: %s.mcpapi', n)
            x['error'] = f'読み込めません（{e.__class__.__name__}）'
            out[n] = x
            continue
        fn, defs = getattr(mod, 'mcp_call', None), getattr(mod, 'MCP_TOOLS', None)
        if not callable(fn) or not isinstance(defs, list):
            continue
        skipped = []
        for t in defs:
            name = t.get('name') if isinstance(t, dict) else None
            if not name or name in used:
                skipped.append(str(name))
                continue
            used.add(name)
            x['tools'].append(t)
        if skipped:
            logger.warning('all_portal connectors: %s の道具 %s は名前が重なるので飛ばす', n, skipped)
            x['error'] = '名前が重なって使えない道具があります：' + '，'.join(skipped)
        x['call'] = fn
        x['notes'] = str(getattr(mod, 'MCP_INSTRUCTIONS', '') or '')
        x['summary'] = str(getattr(mod, 'MCP_SUMMARY', '') or '') or x['summary']
        out[n] = x
    _found.update(at=time.time(), apps=out)
    return out


def settings():
    """{アプリ名: {'enabled', 'priority'}}．表が空なら最初の行を置く"""
    with cursor() as (cur, conn):
        cur.execute("SELECT app_name, enabled, priority FROM all_connectors")
        rows = cur.fetchall()
        if not rows:
            # 初回：文書ポータルは ON．すでに Claude から使われているサイトでは，つながっていたアプリも ON
            cur.execute("SELECT 1 AS x FROM all_log WHERE via = 'mcp' LIMIT 1")
            first = [DOCS] + (list(INHERIT) if cur.fetchone() else [])
            order = {n: (i + 1) * 10 for i, n in enumerate(list(INHERIT) + [DOCS])}
            for n in first:
                cur.execute("INSERT IGNORE INTO all_connectors (app_name, enabled, priority, updated_at) "
                            "VALUES (%s, 1, %s, %s)", (n, order[n], now_jst()))
            conn.commit()
            cur.execute("SELECT app_name, enabled, priority FROM all_connectors")
            rows = cur.fetchall()
    return {r['app_name']: {'enabled': bool(r['enabled']), 'priority': float(r['priority'])} for r in rows}


def connectors(docs_tools):
    """コネクタの一覧（優先順位数の順）．docs_tools は文書ポータルの道具の定義"""
    conf = settings()
    rows = [dict({'app_name': DOCS, 'name': DOCS_NAME, 'icon': '🗂', 'summary': DOCS_SUMMARY, 'tools': docs_tools,
                  'call': None, 'notes': '', 'error': '', 'endpoint': 'all_portal.documents'})]
    rows += [dict(x) for x in discover([t['name'] for t in docs_tools]).values()]
    for x in rows:
        c = conf.get(x['app_name'])
        x['enabled'] = bool(c and c['enabled'])
        x['priority'] = c['priority'] if c else 100.0
        x['is_new'] = c is None
    rows.sort(key=lambda x: (x['priority'], x['app_name']))
    return rows


def save(app_name, uid, enabled=None, priority=None):
    """ON／OFF か優先順位数を書く（行が無ければ OFF・100.00 から作る）"""
    with cursor() as (cur, conn):
        cur.execute("INSERT IGNORE INTO all_connectors (app_name, enabled, priority) VALUES (%s, 0, 100)", (app_name,))
        if enabled is not None:
            cur.execute("UPDATE all_connectors SET enabled = %s, updated_by = %s, updated_at = %s WHERE app_name = %s",
                        (1 if enabled else 0, uid, now_jst(), app_name))
        if priority is not None:
            cur.execute("UPDATE all_connectors SET priority = %s, updated_by = %s, updated_at = %s WHERE app_name = %s",
                        (priority, uid, now_jst(), app_name))
        conn.commit()
