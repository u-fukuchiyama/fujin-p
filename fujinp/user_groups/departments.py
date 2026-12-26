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
user_groups/departments.py — 部局ごとの管理（2026-12-26）

組織情報管理のツリーのノード（部局・会議体）に管理者を置き，部局ごとの管理ページで
メンバーシップを管理できるようにする．

  管理者       … ug_unit_managers（人 user_id，またはグループ group_id．期間つき）
                 グループを指定すると，その時点の構成員全員が管理者になる
                 メンバーシップ（ug_appointments）とは別に持つ．管理者になっても部局の構成員にはならず，
                 部局に対応するグループの権限も付かない
  及ぶ範囲     … 置いたノードと配下．配下のノードに別の管理者を置けば，そこから下はその管理者だけになる
                 （上位が複数あるノードは，いちばん近い段にいる管理者の全員）
  できること   … 管理者：担当するノードのメンバーの追加・変更・入れ替え・順位
                 admin・グループ管理統括：上に加えて，組織構造の変更と管理者の任命

  GET    /ledger/nodes/<id>                      部局の管理ページ
  GET    /api/ledger/nodes/<id>/managers         置いてある管理者と，選べるグループ（admin・統括）
  POST   /api/ledger/nodes/<id>/managers         {user_id} か {group_id}
  DELETE /api/ledger/managers/<id>               外す（いま終える．記録は残る）
（メンバーの任期は terms.py）
"""
import logging
from functools import wraps

from flask import jsonify, redirect, render_template, request, session, url_for

from decorators import login_required
from . import user_groups_bp
from .ledger import DENY_PAGE, _can_define_groups, _dstr, _now, _s, _valid_at, org_only
from .routes import get_db
from .utils import _group_member_ids, _user_group_ids

TREE_KINDS = ('org', 'body')


# ────────────────────────────────────────────
# だれがどのノードを管理するか
# ────────────────────────────────────────────

def _has_table(cursor):
    cursor.execute("SHOW TABLES LIKE 'ug_unit_managers'")
    return bool(cursor.fetchall())


def _valid_managers(cursor, at):
    """ノード id → いま有効な管理者の行（表がまだ無ければ空）"""
    if not _has_table(cursor):
        return {}
    cursor.execute("""SELECT m.id, m.unit_id, m.user_id, m.group_id, m.valid_from, m.valid_until,
                             u.full_name, u.deleted_at, g.name AS group_name
                      FROM ug_unit_managers m LEFT JOIN users u ON u.id=m.user_id
                      LEFT JOIN user_groups g ON g.id=m.group_id ORDER BY m.id""")
    out = {}
    for r in cursor.fetchall():
        gone = (r['user_id'] and (not r['full_name'] or r['deleted_at'])) or (r['group_id'] and not r['group_name'])
        if not gone and _valid_at(r['valid_from'], r['valid_until'], at):
            out.setdefault(r['unit_id'], []).append(r)
    return out


def _in_charge(cursor, at):
    """ノード id → (管理者の行, 管理者を置いてあるノードの id)．いちばん近い段だけを採る"""
    own = _valid_managers(cursor, at)
    if not own:
        return {}
    marks = ','.join(['%s'] * len(TREE_KINDS))
    cursor.execute(f"SELECT id FROM ug_units WHERE kind IN ({marks})", TREE_KINDS)
    ids = [r['id'] for r in cursor.fetchall()]
    cursor.execute("SELECT parent_id, child_id, valid_from, valid_until FROM ug_unit_links")
    parents = {}
    for l in cursor.fetchall():
        if _valid_at(l['valid_from'], l['valid_until'], at):
            parents.setdefault(l['child_id'], []).append(l['parent_id'])
    out = {}
    for i in ids:
        level, seen = [i], {i}
        while level:
            found = [(m, n) for n in level for m in own.get(n, [])]
            if found:
                out[i] = found
                break
            level = [p for n in level for p in parents.get(n, []) if not (p in seen or seen.add(p))]
    return out


def node_managers(cursor):
    """
    ノード id → {'own': このノードに置いてあるか, 'from': 置いてある上位ノードの名前,
                 'managers': [{'id': 行, 'kind': 'user'|'group', 'ref': id, 'name': 名前, 'people': [氏名]}]}
    """
    at = _now()
    charge = _in_charge(cursor, at)
    if not charge:
        return {}
    cursor.execute("SELECT id, name FROM ug_units")
    uname = {r['id']: r['name'] for r in cursor.fetchall()}
    cursor.execute("SELECT id, full_name FROM users WHERE deleted_at IS NULL")
    pname = {r['id']: r['full_name'] or '' for r in cursor.fetchall()}
    people = {}

    def view(m):
        if m['user_id']:
            return {'id': m['id'], 'kind': 'user', 'ref': m['user_id'], 'name': m['full_name'], 'people': []}
        g = m['group_id']
        if g not in people:
            people[g] = sorted(pname[u] for u in _group_member_ids(cursor, g, at) if u in pname)
        return {'id': m['id'], 'kind': 'group', 'ref': g, 'name': m['group_name'], 'people': people[g]}
    out = {}
    for i, found in charge.items():
        own = found[0][1] == i
        seen, ms = set(), []
        for m, _n in found:
            key = (m['user_id'], m['group_id'])
            if key not in seen:
                seen.add(key)
                ms.append(view(m))
        out[i] = {'own': own, 'from': '' if own else '，'.join(dict.fromkeys(uname.get(n, '') for _m, n in found)),
                  'managers': ms}
    return out


def managed_nodes(cursor, uid):
    """uid が管理者として受け持つノードの id（admin・統括の権限は含まない）"""
    if not uid:
        return set()
    from .stewards import can_view_category
    if not can_view_category(cursor, uid):          # guest と停止中の人は，任命されていても何もできない
        return set()
    at = _now()
    charge = _in_charge(cursor, at)
    if not charge:
        return set()
    groups = _user_group_ids(cursor, uid, at) if any(m['group_id'] for f in charge.values() for m, _n in f) else set()
    return {i for i, found in charge.items() if any(m['user_id'] == uid or m['group_id'] in groups for m, _n in found)}


def _query(fn):
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    try:
        return fn(cursor)
    finally:
        cursor.close()
        conn.close()


def can_edit_units(unit_ids):
    """これらのノードのメンバーシップを，いまの利用者が変えてよいか"""
    if _can_define_groups():
        return True
    ids = {int(i) for i in unit_ids}
    return bool(ids) and ids <= _query(lambda c: managed_nodes(c, session.get('user_id')))


def can_edit_appt(appt_id, new_unit_id=None):
    if _can_define_groups():
        return True

    def run(cursor):
        cursor.execute("SELECT unit_id FROM ug_appointments WHERE id=%s", (appt_id,))
        r = cursor.fetchone()
        mine = managed_nodes(cursor, session.get('user_id'))
        return bool(r) and r['unit_id'] in mine and (not new_unit_id or int(new_unit_id) in mine)
    return _query(run)


def can_open_ledger():
    """組織情報管理の画面を開けるか：admin・統括と，どこかの部局の管理者"""
    return _can_define_groups() or bool(_query(lambda c: managed_nodes(c, session.get('user_id'))))


def ledger_view(view):
    """組織情報管理を読む操作：admin・統括と，どこかの部局の管理者"""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not can_open_ledger():
            return jsonify({'success': False, 'error': '権限がありません'}), 403
        return view(*args, **kwargs)
    return wrapped


# ────────────────────────────────────────────
# 部局の管理ページ
# ────────────────────────────────────────────

@user_groups_bp.route('/ledger/nodes/<int:unit_id>')
@login_required
def department_page(unit_id):
    if not can_edit_units([unit_id]):
        if can_open_ledger():
            return redirect(url_for('user_groups.ledger_page') + f'#{unit_id}')
        return DENY_PAGE.format(back=url_for('user_groups.return_to_fujin')), 403

    def run(cursor):
        cursor.execute("SELECT id, name, kind FROM ug_units WHERE id=%s", (unit_id,))
        return cursor.fetchone()
    u = _query(run)
    if not u or u['kind'] not in TREE_KINDS:
        return redirect(url_for('user_groups.ledger_page'))
    from .stewards import nav_context
    return render_template('department.html', unit=u, nav=nav_context('org'), steward=_can_define_groups(),
                           today=_now().strftime('%Y-%m-%d'))


# ────────────────────────────────────────────
# 管理者の任命（admin・統括）
# ────────────────────────────────────────────

def _run(fn):
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    try:
        out = fn(cursor)
        conn.commit()
        return out
    except ValueError as e:
        conn.rollback()
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        conn.rollback()
        logging.exception("departments api failed")
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        cursor.close()
        conn.close()


@user_groups_bp.route('/api/ledger/nodes/<int:unit_id>/managers')
@login_required
@org_only
def department_managers(unit_id):
    def run(cursor):
        from .stewards import RESERVED_NAMES, group_no_key, group_no_map
        own = [{'id': m['id'], 'kind': 'user' if m['user_id'] else 'group', 'ref': m['user_id'] or m['group_id'],
                'name': m['full_name'] or m['group_name'], 'from': _dstr(m['valid_from'])}
               for m in _valid_managers(cursor, _now()).get(unit_id, [])]
        nos = group_no_map(cursor)
        cursor.execute("SELECT id, name FROM user_groups")
        groups = [{'id': g['id'], 'name': g['name'], 'no': nos.get(g['id'], '')}
                  for g in cursor.fetchall() if g['name'] not in RESERVED_NAMES]
        groups.sort(key=lambda g: (not g['no'], group_no_key(g['no']), g['name']))
        return jsonify({'success': True, 'items': own, 'groups': groups})
    return _run(run)


@user_groups_bp.route('/api/ledger/nodes/<int:unit_id>/managers', methods=['POST'])
@login_required
@org_only
def department_manager_add(unit_id):
    data = request.get_json(silent=True) or {}

    def run(cursor):
        from .stewards import can_view_category
        if not _has_table(cursor):
            raise ValueError('表 ug_unit_managers がありません．アプシャでこのパッケージを取り込み直してください')
        cursor.execute("SELECT kind FROM ug_units WHERE id=%s", (unit_id,))
        u = cursor.fetchone()
        if not u or u['kind'] not in TREE_KINDS:
            raise ValueError('その部局は見つかりません')
        uid, gid = int(data.get('user_id') or 0), int(data.get('group_id') or 0)
        if bool(uid) == bool(gid):
            raise ValueError('管理者にする人かグループを，一つ選んでください')
        if uid and not can_view_category(cursor, uid):
            raise ValueError('管理者にできるのは，区分が regular か admin で，停止していない人だけです')
        if gid:
            cursor.execute("SELECT id FROM user_groups WHERE id=%s", (gid,))
            if not cursor.fetchone():
                raise ValueError('そのグループは見つかりません')
        if any((m['user_id'] or 0, m['group_id'] or 0) == (uid, gid) for m in _valid_managers(cursor, _now()).get(unit_id, [])):
            raise ValueError('もう管理者になっています')
        cursor.execute("INSERT INTO ug_unit_managers (unit_id, user_id, group_id, valid_from, created_by) VALUES (%s,%s,%s,%s,%s)",
                       (unit_id, uid or None, gid or None, _now().replace(microsecond=0), session.get('user_id')))
        return jsonify({'success': True, 'id': cursor.lastrowid})
    return _run(run)


@user_groups_bp.route('/api/ledger/managers/<int:row_id>', methods=['DELETE'])
@login_required
@org_only
def department_manager_end(row_id):
    """管理者を外す（いま終える．記録は残る）"""
    def run(cursor):
        cursor.execute("UPDATE ug_unit_managers SET valid_until=%s WHERE id=%s AND valid_until IS NULL",
                       (_now().replace(microsecond=0), row_id))
        if not cursor.rowcount:
            raise ValueError('その管理者は見つかりません')
        return jsonify({'success': True})
    return _run(run)
