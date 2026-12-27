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
user_groups/group_name.py — グループの名前の変更と削除．影響しそうな場所を先に探して見せる（2026-12-26）

【組織情報管理】部局の名称を，対応するユーザグループの名前に反映する

部局（ug_units.name）とグループ（user_groups.name）の名前は別々に持つ．部局の名称を変えただけでは
グループの名前は変わらず，管理ページの「ユーザグループに反映」を押したときにだけそろえる．
アプリの多くはグループを名前で見分けているので，反映の前に，いまの名前を使っている場所を探して見せる．
探すだけで，ほかのアプリの設定やコードは書き換えない．

  GET  /api/ledger/nodes/<id>/group_name   いまの対応と，グループの名前を使っている場所
  POST /api/ledger/nodes/<id>/group_name   反映する {unit_name, group_name}（画面で見ていた名前．違っていれば断る）
  GET  /api/ledger/nodes/<id>/group_delete 消えるものと，グループの名前・ID を使っている場所
  POST /api/ledger/nodes/<id>/group_delete {old, with_unit}  グループだけを消す．with_unit なら部局ごと消す

【グループ管理】グループの名前の変更と削除（部局がもとになっているグループは，組織情報管理で行う）
  GET  /api/steward/groups_edit/<group_id>?op=rename&name=…   変更できるかと，名前を使っている場所
  GET  /api/steward/groups_edit/<group_id>?op=delete          消えるものと，名前・ID を使っている場所
  POST /api/steward/groups_edit/<group_id>   {op, old, name}  old は画面で見ていた名前．違っていれば断る
すべて admin・グループ管理統括だけ
"""
import json
import logging
import os
import re

from flask import jsonify, request, session

from decorators import login_required
from . import user_groups_bp
from .departments import TREE_KINDS, _run
from .ledger import _now, _s, _valid_at, org_only
from .stewards import RESERVED_NAMES, _api, _name_problem, refresh_group_unit
from .tree import _delete_node, _map_group, _mapped_groups

APPS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKIP_DIRS = {'static', '__pycache__', 'import_backups', 'import_staging', 'export_jobs',
             'data_for_distribution', 'node_modules'}
MAX_BYTES = 3 * 1024 * 1024
MAX_HITS = 60
TEXT_TYPES = ('char', 'varchar', 'text', 'tinytext', 'mediumtext', 'longtext', 'json')
OWN_TABLE_RE = re.compile(r'^(ug_|user_group)')


def _in_code(name):
    """プログラム（.py と .html）の中で，名前がそのまま引用符に囲まれて書かれている行"""
    pat = re.compile(r'''(["'])%s\1''' % re.escape(name))
    hits = []

    def scan(path, app, rel):
        try:
            if os.path.getsize(path) > MAX_BYTES:
                return
            with open(path, encoding='utf-8', errors='ignore') as fh:
                text = fh.read()
        except OSError:
            return
        if name not in text:
            return
        for i, line in enumerate(text.split('\n'), start=1):
            if pat.search(line) and not line.lstrip().startswith('#'):
                hits.append({'app': app, 'file': rel, 'line': i, 'text': line.strip()[:120]})

    root = os.path.dirname(APPS_DIR)
    for f in sorted(os.listdir(root)):
        if f.endswith('.py'):
            scan(os.path.join(root, f), '（サイト共通）', f)
    for dp, dirs, files in os.walk(APPS_DIR):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith('.'))
        for f in sorted(files):
            if f.endswith(('.py', '.html')):
                rel = os.path.relpath(os.path.join(dp, f), APPS_DIR)
                scan(os.path.join(dp, f), rel.split(os.sep)[0], rel)
        if len(hits) > MAX_HITS:
            break
    return hits


def _in_tables(cursor, name):
    """ほかのアプリのテーブルで，グループの名前を値として持っている列（列名に group を含むものと，設定値の列）"""
    cursor.execute("""SELECT c.TABLE_SCHEMA AS s, c.TABLE_NAME AS t, c.COLUMN_NAME AS c, c.DATA_TYPE AS d
                      FROM information_schema.COLUMNS c JOIN information_schema.TABLES b
                        ON b.TABLE_SCHEMA=c.TABLE_SCHEMA AND b.TABLE_NAME=c.TABLE_NAME AND b.TABLE_TYPE='BASE TABLE'
                      WHERE c.TABLE_SCHEMA NOT IN ('information_schema','performance_schema','mysql','sys')
                        AND (c.COLUMN_NAME LIKE '%group%' OR c.COLUMN_NAME IN
                             ('launchers','value','setting_value','svalue','v','val'))
                      ORDER BY c.TABLE_NAME, c.ORDINAL_POSITION""")
    cols = [r for r in cursor.fetchall() if str(r['d']).lower() in TEXT_TYPES and not OWN_TABLE_RE.match(r['t'])]
    quoted = [json.dumps(name, ensure_ascii=False), json.dumps(name)]
    hits = []
    for r in cols:
        q = lambda x: '`' + x.replace('`', '``') + '`'
        table, col = f"{q(r['s'])}.{q(r['t'])}", f"CONVERT({q(r['c'])} USING utf8mb4)"
        where = f"({col} = %s OR LOCATE(%s, {col}) > 0 OR LOCATE(%s, {col}) > 0)"
        try:
            if r['t'] == 'app_share_registry':
                cursor.execute(f"SELECT app_name, display_name FROM {table} WHERE {where}", (name, *quoted))
                apps = [x['display_name'] or x['app_name'] for x in cursor.fetchall()]
                if apps:
                    hits.append({'table': r['t'], 'column': r['c'], 'count': len(apps), 'cards': apps})
                continue
            cursor.execute(f"SELECT COUNT(*) AS n FROM {table} WHERE {where}", (name, *quoted))
            n = cursor.fetchone()['n']
        except Exception as e:                      # 読めない表は飛ばす（探すだけなので止めない）
            logging.warning("group name lookup skipped %s.%s: %s", r['t'], r['c'], e)
            continue
        if n:
            hits.append({'table': r['t'], 'column': r['c'], 'count': n})
    return hits


def _state(cursor, unit_id):
    """部局と，そのままもとになっているグループ（立場で絞ったグループは含めない）"""
    cursor.execute("SELECT id, name, kind FROM ug_units WHERE id=%s", (unit_id,))
    u = cursor.fetchone()
    if not u or u['kind'] not in TREE_KINDS:
        raise ValueError('その部局は見つかりません')
    groups = _mapped_groups(cursor, {unit_id}).get(unit_id, [])
    if len({g['id'] for g in groups}) > 1:
        raise ValueError('この部局には複数のグループが対応しています．先に「管理」で対応を一つにしてください')
    return u, (groups[0] if groups else None)


def _problem(cursor, u, g):
    """反映できない理由（無ければ None）"""
    name = _s(u['name'])
    if g and g['name'] in RESERVED_NAMES:
        return f"グループ「{g['name']}」はシステムが使う名前なので，変えられません"
    if name in RESERVED_NAMES:
        return f'「{name}」はシステムが使う名前なので，グループの名前にできません'
    cursor.execute("SELECT id, name FROM user_groups WHERE name=%s AND id<>%s LIMIT 1", (name, g['id'] if g else 0))
    other = cursor.fetchone()
    if other:
        return f"「{other['name']}」という別のグループ（ID {other['id']}）がすでにあります．部局の名称を別のものにしてください"
    return None


@user_groups_bp.route('/api/ledger/nodes/<int:unit_id>/group_name')
@login_required
@org_only
def group_name_check(unit_id):
    def run(cursor):
        u, g = _state(cursor, unit_id)
        out = {'success': True, 'unit_name': u['name'], 'group': g, 'problem': _problem(cursor, u, g),
               'others': [], 'code': [], 'tables': [], 'more': False}
        if g and not out['problem']:
            cursor.execute("""SELECT u.name FROM ug_group_rules r JOIN ug_units u ON u.id=r.unit_id
                              WHERE r.group_id=%s AND r.role_id IS NULL AND r.mode='include' AND r.unit_id<>%s""",
                           (g['id'], unit_id))
            out['others'] = [x['name'] for x in cursor.fetchall()]
            code = _in_code(g['name'])
            out.update(code=code[:MAX_HITS], more=len(code) > MAX_HITS, tables=_in_tables(cursor, g['name']))
        return jsonify(out)
    return _run(run)


@user_groups_bp.route('/api/ledger/nodes/<int:unit_id>/group_name', methods=['POST'])
@login_required
@org_only
def group_name_apply(unit_id):
    data = request.get_json(silent=True) or {}

    def run(cursor):
        u, g = _state(cursor, unit_id)
        if data.get('unit_name') != u['name'] or (data.get('group_name') or None) != (g['name'] if g else None):
            raise ValueError('画面を開いたあとに名前が変わっています．画面を開き直して，もう一度確かめてください')
        problem = _problem(cursor, u, g)
        if problem:
            raise ValueError(problem)
        if not g:
            return jsonify({'success': True, 'group_id': _map_group(cursor, unit_id, u['name'], None), 'created': True})
        # 自動で付けた説明文に残る古い名前も，あわせて直す
        cursor.execute("""UPDATE user_groups SET name=%s, updated_at=%s,
                                 description=IF(description=%s, %s, description) WHERE id=%s""",
                       (u['name'], _now(), f"組織ツリーのノード「{g['name']}」に対応",
                        f"組織ツリーのノード「{u['name']}」に対応", g['id']))
        logging.info("group renamed by %s: #%s %s -> %s", session.get('user_id'), g['id'], g['name'], u['name'])
        return jsonify({'success': True, 'group_id': g['id'], 'created': False})
    return _run(run)


# ────────────────────────────────────────────
# グループ管理：名前の変更と削除
# ────────────────────────────────────────────

def _id_refs(cursor, gid):
    """ほかのアプリのテーブルで，グループの ID を値として持っている列（列名が group_id で終わるもの）"""
    cursor.execute("""SELECT c.TABLE_SCHEMA AS s, c.TABLE_NAME AS t, c.COLUMN_NAME AS c
                      FROM information_schema.COLUMNS c JOIN information_schema.TABLES b
                        ON b.TABLE_SCHEMA=c.TABLE_SCHEMA AND b.TABLE_NAME=c.TABLE_NAME AND b.TABLE_TYPE='BASE TABLE'
                      WHERE c.TABLE_SCHEMA NOT IN ('information_schema','performance_schema','mysql','sys')
                        AND c.COLUMN_NAME LIKE '%group_id' AND c.DATA_TYPE IN ('int','bigint','smallint','mediumint')
                      ORDER BY c.TABLE_NAME, c.ORDINAL_POSITION""")
    hits = []
    for r in cursor.fetchall():
        if OWN_TABLE_RE.match(r['t']):
            continue
        s, t, c = (x.replace('`', '``') for x in (r['s'], r['t'], r['c']))
        try:
            cursor.execute(f"SELECT COUNT(*) AS n FROM `{s}`.`{t}` WHERE `{c}`=%s", (gid,))
            n = cursor.fetchone()['n']
        except Exception as e:
            logging.warning("group id lookup skipped %s.%s: %s", r['t'], r['c'], e)
            continue
        if n:
            hits.append({'table': r['t'], 'column': r['c'], 'count': n})
    return hits


def _target(cursor, gid):
    """グループと，それがグループ管理で作ったものならその単位（ug_units）の id"""
    cursor.execute("SELECT id, name FROM user_groups WHERE id=%s", (gid,))
    g = cursor.fetchone()
    if not g:
        raise ValueError('そのグループは見つかりません．画面を開き直してください')
    if g['name'] in RESERVED_NAMES:
        raise ValueError(f"「{g['name']}」はシステムが使うグループなので，変えられません")
    cursor.execute("""SELECT u.id, u.name, u.kind FROM ug_group_rules r JOIN ug_units u ON u.id=r.unit_id
                      WHERE r.group_id=%s AND r.role_id IS NULL AND r.mode='include' ORDER BY r.id""", (gid,))
    units = cursor.fetchall()
    org = [u['name'] for u in units if u['kind'] in TREE_KINDS]
    if org:
        raise ValueError(f"組織情報の「{org[0]}」がもとになっているグループです．組織情報管理で，その部局の管理ページから変えてください")
    own = [u['id'] for u in units if u['kind'] == 'group']
    return g, (own[0] if own else None)


def _rename_problem(cursor, g, unit_id, name):
    if name == g['name']:
        return '名前が変わっていません'
    if unit_id:
        return _name_problem(cursor, name, unit_id)
    if not name:
        return 'グループ名を入れてください'
    if len(name) > 255:
        return 'グループ名が長すぎます'
    if name in RESERVED_NAMES:
        return f'「{name}」はシステムが使う名前です'
    cursor.execute("SELECT id, name FROM user_groups WHERE name=%s AND id<>%s LIMIT 1", (name, g['id']))
    other = cursor.fetchone()
    return f"「{other['name']}」という別のグループ（ID {other['id']}）がすでにあります" if other else None


def _has(cursor, table):
    cursor.execute(f"SHOW TABLES LIKE '{table}'")
    return bool(cursor.fetchall())


def _delete_group(cursor, gid):
    """グループの行と，このアプリの中でそれを指しているものを消す（ほかのアプリの設定には触らない）"""
    cursor.execute("DELETE FROM ug_group_rules WHERE group_id=%s", (gid,))
    cursor.execute("DELETE FROM user_group_memberships WHERE group_id=%s", (gid,))
    cursor.execute("UPDATE ug_units SET owner_group_id=NULL WHERE owner_group_id=%s", (gid,))
    if _has(cursor, 'ug_unit_managers'):
        cursor.execute("DELETE FROM ug_unit_managers WHERE group_id=%s", (gid,))
    if _has(cursor, 'user_group_subgroups'):
        cursor.execute("DELETE FROM user_group_subgroups WHERE parent_group_id=%s OR child_group_id=%s", (gid, gid))
    if _has(cursor, 'ug_pids'):
        cursor.execute("UPDATE ug_pids SET local_id=NULL WHERE kind='group' AND local_id=%s", (gid,))
    cursor.execute("DELETE FROM user_groups WHERE id=%s", (gid,))


def _losses(cursor, g, unit_id):
    """削除で一緒に消えるもの"""
    from .utils import _group_member_ids
    out = {'now': len(_group_member_ids(cursor, g['id'], _now())), 'records': 0, 'derived': [], 'charges': []}
    cursor.execute("SELECT COUNT(*) AS n FROM user_group_memberships WHERE group_id=%s", (g['id'],))
    out['records'] = cursor.fetchone()['n']
    if unit_id:
        cursor.execute("SELECT COUNT(*) AS n FROM ug_appointments WHERE unit_id=%s", (unit_id,))
        out['records'] += cursor.fetchone()['n']
        cursor.execute("""SELECT DISTINCT g.name FROM ug_group_rules r JOIN user_groups g ON g.id=r.group_id
                          WHERE r.unit_id=%s AND r.group_id<>%s""", (unit_id, g['id']))
        out['derived'] = [r['name'] for r in cursor.fetchall() if r['name'] not in RESERVED_NAMES]
    if _has(cursor, 'ug_unit_managers'):
        cursor.execute("""SELECT u.name, m.valid_from, m.valid_until FROM ug_unit_managers m JOIN ug_units u ON u.id=m.unit_id
                          WHERE m.group_id=%s ORDER BY m.id""", (g['id'],))
        out['charges'] = [r['name'] for r in cursor.fetchall() if _valid_at(r['valid_from'], r['valid_until'], _now())]
    return out


@user_groups_bp.route('/api/steward/groups_edit/<int:gid>')
@login_required
def group_edit_check(gid):
    op, name = request.args.get('op'), _s(request.args.get('name'))

    def run(cursor, uid, w):
        g, unit_id = _target(cursor, gid)
        problem = _rename_problem(cursor, g, unit_id, name) if op == 'rename' else None
        out = {'success': True, 'group': g, 'problem': problem, 'code': [], 'tables': [], 'ids': [], 'more': False}
        if not problem:
            code = _in_code(g['name'])
            out.update(code=code[:MAX_HITS], more=len(code) > MAX_HITS, tables=_in_tables(cursor, g['name']))
            if op == 'delete':
                out.update(ids=_id_refs(cursor, gid), lost=_losses(cursor, g, unit_id), own=bool(unit_id))
        return jsonify(out)
    return _api(run, 'steward')


@user_groups_bp.route('/api/steward/groups_edit/<int:gid>', methods=['POST'])
@login_required
def group_edit_apply(gid):
    data = request.get_json(silent=True) or {}
    op, name = data.get('op'), _s(data.get('name'))

    def run(cursor, uid, w):
        g, unit_id = _target(cursor, gid)
        if data.get('old') != g['name']:
            raise ValueError('画面を開いたあとに名前が変わっています．画面を開き直して，もう一度確かめてください')
        if op == 'rename':
            problem = _rename_problem(cursor, g, unit_id, name)
            if problem:
                raise ValueError(problem)
            cursor.execute("""UPDATE user_groups SET name=%s, updated_at=%s,
                                     description=IF(description=%s, %s, description) WHERE id=%s""",
                           (name, _now(), f"台帳から生成（グループ：{g['name']}）", f"台帳から生成（グループ：{name}）", gid))
            if unit_id:
                cursor.execute("UPDATE ug_units SET name=%s WHERE id=%s", (name, unit_id))
                refresh_group_unit(cursor, unit_id, uid)
            logging.info("group renamed by %s: #%s %s -> %s", uid, gid, g['name'], name)
        elif op == 'delete':
            if unit_id:
                cursor.execute("DELETE FROM ug_appointments WHERE unit_id=%s", (unit_id,))
                cursor.execute("DELETE FROM ug_group_rules WHERE unit_id=%s", (unit_id,))
                cursor.execute("DELETE FROM ug_units WHERE id=%s AND kind='group'", (unit_id,))
            _delete_group(cursor, gid)
            logging.info("group deleted by %s: #%s %s", uid, gid, g['name'])
        else:
            raise ValueError('op が不正です')
        return jsonify({'success': True})
    return _api(run, 'steward')


# ────────────────────────────────────────────
# 組織情報管理：部局がもとになっているグループの削除
# ────────────────────────────────────────────

def _node_group(cursor, unit_id):
    u, g = _state(cursor, unit_id)
    if not g:
        raise ValueError('この部局に対応するグループはありません')
    if g['name'] in RESERVED_NAMES:
        raise ValueError(f"「{g['name']}」はシステムが使うグループなので，削除できません")
    return u, g


@user_groups_bp.route('/api/ledger/nodes/<int:unit_id>/group_delete')
@login_required
@org_only
def node_group_delete_check(unit_id):
    def run(cursor):
        u, g = _node_group(cursor, unit_id)
        cursor.execute("""SELECT n.name FROM ug_group_rules r JOIN ug_units n ON n.id=r.unit_id
                          WHERE r.group_id=%s AND r.unit_id<>%s""", (g['id'], unit_id))
        others = sorted({r['name'] for r in cursor.fetchall()})
        cursor.execute("""SELECT DISTINCT g.name FROM ug_group_rules r JOIN user_groups g ON g.id=r.group_id
                          WHERE r.unit_id=%s AND r.group_id<>%s""", (unit_id, g['id']))
        related = sorted(r['name'] for r in cursor.fetchall())
        cursor.execute("SELECT COUNT(*) AS n FROM ug_appointments WHERE unit_id=%s", (unit_id,))
        records = cursor.fetchone()['n']
        cursor.execute("SELECT COUNT(DISTINCT child_id) AS n FROM ug_unit_links WHERE parent_id=%s", (unit_id,))
        children = cursor.fetchone()['n']
        code = _in_code(g['name'])
        return jsonify({'success': True, 'group': g, 'unit_name': u['name'], 'others': others, 'related': related,
                        'unit_records': records, 'children': children, 'lost': _losses(cursor, g, None),
                        'code': code[:MAX_HITS], 'more': len(code) > MAX_HITS,
                        'tables': _in_tables(cursor, g['name']), 'ids': _id_refs(cursor, g['id'])})
    return _run(run)


@user_groups_bp.route('/api/ledger/nodes/<int:unit_id>/group_delete', methods=['POST'])
@login_required
@org_only
def node_group_delete(unit_id):
    data = request.get_json(silent=True) or {}
    with_unit = data.get('with_unit') is True

    def run(cursor):
        u, g = _node_group(cursor, unit_id)
        if data.get('old') != g['name']:
            raise ValueError('画面を開いたあとに名前が変わっています．画面を開き直して，もう一度確かめてください')
        _delete_group(cursor, g['id'])
        if with_unit:
            _delete_node(cursor, unit_id)
        logging.info("group deleted by %s: #%s %s%s", session.get('user_id'), g['id'], g['name'],
                     f" with unit #{unit_id} {u['name']}" if with_unit else '')
        return jsonify({'success': True})
    return _run(run)
