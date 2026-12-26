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
user_groups/membership.py — 人の側から所属グループを出し入れする（2026-12-25）

ユーザ管理（admin）の名簿で人を1人選び，システム用グループ（種別 group のノード）の
メンバーかどうかをまとめて決める．書き込むのはグループ管理の画面と同じ「メンバー」の発令で，
入れるときは stewards._appoint，外すときは「いま退出」（valid_until をいまにする．記録は残る）．

組織・会議体から導かれたグループは，立場つきのメンバーシップから決まるので，ここでは根拠を添えて見せるだけ．

  GET  /api/membership/summary     users.id → いま入っているシステム用グループの名前
  GET  /api/membership/<user_id>   1人分：全グループと，その人のメンバー・管理者・予定，導かれたグループと根拠
  POST /api/membership/<user_id>   {add:[ノードid], remove:[ノードid], valid_from, valid_until}
"""
from flask import jsonify, request

from decorators import login_required
from . import user_groups_bp
from .routes import parse_input
from .stewards import (_api, _appoint, _appts_of, _dstr, _group_unit_gids, _group_units, _now, _s, _valid_at,
                       group_no_key, group_no_map, group_order_map, manager_role_id, member_role_id, refresh_group_unit, RESERVED_NAMES)
from .utils import _descendant_unit_ids, _user_group_ids


def _open_units(cursor, at):
    """開いているシステム用グループ（予約ノードは除く）"""
    return [u for u in _group_units(cursor) if _valid_at(u['valid_from'], u['valid_until'], at)]


def _gid_map(cursor):
    """ノード → 対応する user_groups.id"""
    cursor.execute("SELECT unit_id, group_id FROM ug_group_rules WHERE role_id IS NULL AND mode='include' ORDER BY id")
    out = {}
    for r in cursor.fetchall():
        out.setdefault(r['unit_id'], r['group_id'])
    return out


def _target_user(cursor, user_id):
    cursor.execute("""SELECT id, full_name, email, category, affiliation, is_active FROM users
                      WHERE id=%s AND deleted_at IS NULL""", (user_id,))
    u = cursor.fetchone()
    if not u:
        raise ValueError('そのユーザは見つかりません')
    return u


def _derived(cursor, user_id, effective, exclude, at):
    """その人が入っているグループのうち，システム用グループ以外と，入っている根拠"""
    ids = sorted(effective - exclude)
    if not ids:
        return []
    marks = ','.join(['%s'] * len(ids))
    cursor.execute(f"SELECT id, name FROM user_groups WHERE id IN ({marks}) ORDER BY name", tuple(ids))
    groups = cursor.fetchall()
    cursor.execute("""SELECT a.unit_id, a.role_id, a.valid_from, a.valid_until, n.name AS unit, r.name AS role
                      FROM ug_appointments a JOIN ug_units n ON n.id=a.unit_id JOIN ug_roles r ON r.id=a.role_id
                      WHERE a.user_id=%s ORDER BY r.`rank`, a.id""", (user_id,))
    appts = [a for a in cursor.fetchall() if _valid_at(a['valid_from'], a['valid_until'], at)]
    cursor.execute("SELECT group_id, valid_from, valid_until FROM user_group_memberships WHERE user_id=%s", (user_id,))
    direct = {r['group_id'] for r in cursor.fetchall() if _valid_at(r['valid_from'], r['valid_until'], at)}
    cursor.execute(f"""SELECT group_id, unit_id, role_id, recurse, valid_from, valid_until FROM ug_group_rules
                       WHERE mode='include' AND group_id IN ({marks})""", tuple(ids))
    rules = {}
    for r in cursor.fetchall():
        if _valid_at(r['valid_from'], r['valid_until'], at):
            rules.setdefault(r['group_id'], []).append(r)
    out = []
    for g in groups:
        where = []
        for r in rules.get(g['id'], []):
            units = set(_descendant_unit_ids(cursor, r['unit_id'], at)) if r['recurse'] else {r['unit_id']}
            for a in appts:
                if a['unit_id'] in units and (not r['role_id'] or r['role_id'] == a['role_id']):
                    w = f"{a['unit']}（{a['role']}）"
                    if w not in where:
                        where.append(w)
        if g['id'] in direct:
            where.append('以前の直接登録')
        out.append({'group_id': g['id'], 'name': g['name'], 'system': g['name'] in RESERVED_NAMES, 'where': where})
    return out


@user_groups_bp.route('/api/membership/summary')
@login_required
def membership_summary():
    """名簿の一覧に添える：users.id → いま入っているシステム用グループの名前（メンバー・管理者）"""
    def run(cursor, uid, w):
        at = _now()
        units = {u['id']: u['name'] for u in _open_units(cursor, at)}
        out = {}
        for a in _appts_of(cursor, list(units)):
            if a['user_id'] and _valid_at(a['valid_from'], a['valid_until'], at):
                names = out.setdefault(a['user_id'], [])
                if units[a['unit_id']] not in names:
                    names.append(units[a['unit_id']])
        return jsonify({'success': True, 'items': out})
    return _api(run, 'admin')


@user_groups_bp.route('/api/membership/<int:user_id>')
@login_required
def membership_get(user_id):
    def run(cursor, uid, w):
        user = _target_user(cursor, user_id)
        at = _now()
        mrid, brid = manager_role_id(cursor), member_role_id(cursor)
        units, gids, order = _open_units(cursor, at), _gid_map(cursor), group_order_map(cursor)
        from .terms import terms_of_user
        nos = group_no_map(cursor)
        mine = {}
        for a in _appts_of(cursor, [u['id'] for u in units]):
            if a['user_id'] == user_id:
                mine.setdefault(a['unit_id'], []).append(a)
        effective = set(_user_group_ids(cursor, user_id, at))
        groups = []
        for u in units:
            now = [a for a in mine.get(u['id'], []) if _valid_at(a['valid_from'], a['valid_until'], at)]
            member = next((a for a in now if a['role_id'] == brid), None)
            future = next((a for a in mine.get(u['id'], [])
                           if a['role_id'] == brid and a['valid_from'] and a['valid_from'] > at), None)
            manager = any(a['role_id'] == mrid for a in now)
            gid = gids.get(u['id'])
            groups.append({
                'unit_id': u['id'], 'group_id': gid, 'name': u['name'], 'note': u['note'] or '',
                'order': order.get(gid), 'no': nos.get(gid) or '', 'member': member is not None, 'manager': manager,
                'from': _dstr(member['valid_from']) if member else '',
                'until': _dstr(member['valid_until']) if member else '',
                'future': _dstr(future['valid_from']) if future else '',
                # メンバーでも管理者でもないのに構成員に入っている（以前の直接登録など）
                'other': bool(gid in effective and not member and not manager)})
        # グループ番号の辞書順．番号の無いものは後ろに，これまでの並びで
        groups.sort(key=lambda g: (group_no_key(g['no']), g['order'] is None, g['order'] or 0))
        derived = _derived(cursor, user_id, effective, _group_unit_gids(cursor), at)
        for d in derived:
            d['no'] = nos.get(d['group_id']) or ''
        derived.sort(key=lambda d: (group_no_key(d['no']), d['name']))
        return jsonify({'success': True, 'groups': groups,
                        'derived': derived, 'terms': terms_of_user(cursor, user_id, nos),
                        'user': {'id': user['id'], 'full_name': user['full_name'] or '', 'email': user['email'] or '',
                                 'category': user['category'] or '', 'affiliation': user['affiliation'] or '',
                                 'inactive': not user['is_active']}})
    return _api(run, 'admin')


@user_groups_bp.route('/api/membership/<int:user_id>', methods=['POST'])
@login_required
def membership_save(user_id):
    """差分だけを受け取り，1つのトランザクションで反映する．途中で失敗したら何も変えない"""
    data = request.get_json(silent=True) or {}

    def run(cursor, uid, w):
        _target_user(cursor, user_id)
        try:
            add = {int(x) for x in data.get('add') or []}
            remove = {int(x) for x in data.get('remove') or []}
        except (TypeError, ValueError):
            raise ValueError('グループの指定が不正です')
        if add & remove:
            raise ValueError('同じグループを同時に入れて外すことはできません')
        at = _now()
        ended = at.replace(microsecond=0)      # 秒未満を切り捨てる（四捨五入で1秒先まで残るのを防ぐ）
        units = {u['id']: u['name'] for u in _open_units(cursor, at)}
        if (add | remove) - set(units):
            raise ValueError('廃止されたか，見つからないグループが含まれています．画面を開き直してください')
        vf_text, vu_text = _s(data.get('valid_from')), _s(data.get('valid_until'))
        vf, vu = parse_input(vf_text), parse_input(vu_text)
        if (vf_text and not vf) or (vu_text and not vu):
            raise ValueError('日付の形が正しくありません')
        start = vf or at.replace(hour=0, minute=0, second=0, microsecond=0)
        if vu and vu <= max(start, at):
            raise ValueError('終了日は，開始日と今日より後の日付にしてください')
        brid = member_role_id(cursor)
        current = {}
        for a in _appts_of(cursor, sorted(add | remove)):
            if a['user_id'] == user_id and a['role_id'] == brid and _valid_at(a['valid_from'], a['valid_until'], at):
                current.setdefault(a['unit_id'], []).append(a['id'])
        added, removed = [], []
        for unit_id in sorted(add):
            if unit_id not in current:
                _appoint(cursor, unit_id, brid, user_id, uid, vf, vu)
                added.append(units[unit_id])
        for unit_id in sorted(remove):
            for appt_id in current.get(unit_id, []):
                cursor.execute("UPDATE ug_appointments SET valid_until=%s WHERE id=%s", (ended, appt_id))
            if unit_id in current:
                removed.append(units[unit_id])
        for unit_id in sorted(add | remove):
            refresh_group_unit(cursor, unit_id, uid)
        return jsonify({'success': True, 'added': added, 'removed': removed})
    return _api(run, 'admin')
