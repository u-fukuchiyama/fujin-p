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
user_groups/terms.py — 部局のメンバーを年度ごとに管理する（2026-12-26）

「誰が・どの部局に・いつからいつまで」は，ug_appointments の一か所だけに記録する．
  ・同じ人の，同じ部局での期間は重ならない．重なる期間を入れると，合わせて一つの任期にする（put_term）
  ・間があいていれば，別の任期として並ぶ（2023年度と2025年度にいて，2024年度はいない，など）
  ・年度ごとの表示，グループの構成員，ユーザの所属は，どれもこの記録から作る

部局の管理ページは，この記録を年度（4月1日〜翌年3月31日）ごとにまとめて見せる．
任期がその年度に一日でも重なる人は，途中で退いた人も，途中から入った人も，その年度に出す．

まだ決めていない年度は「暫定」で，登録済みの人のほかに，近い年度と同じとみなす人を並べる（どこにも書いていない人）．
  みなしの人を直すと，その任期をその場で登録する．確定すると，残ったみなしの人をまとめて登録する
  ug_unit_years … 部局×年度の状態（data＝もとからデータがある／draft＝暫定／confirmed＝確定）と，
                  plan（drop＝その年度には入れない人，order＝みなしの人の表示順）

年度末は 3月31日 23:59:59 として書く（3月31日いっぱい有効）．
表示順（ug_appointments.disp_no）は，立場にかかわらず部局のメンバー全体を並べる数．小数点以下2桁まで．
"""
import hashlib
import json
from datetime import datetime, timedelta
from functools import wraps

from flask import jsonify, request, session

from decorators import login_required
from . import user_groups_bp
from .departments import _run, can_edit_appt, can_edit_units, ledger_view
from .ledger import _dstr, _norm_name, _now, _s, _valid_at
from .routes import parse_input

_STATE = {}
FIRST_FY = 2016            # 画面で選べる最初の年度（これより前のデータがあれば，そこから）
AHEAD = 5                  # 何年先まで見せるか


# ────────────────────────────────────────────
# 年度と日付
# ────────────────────────────────────────────

def fy_of(d):
    return d.year if d.month >= 4 else d.year - 1


def fy_start(fy):
    return datetime(fy, 4, 1)


def fy_end(fy):
    return datetime(fy + 1, 3, 31, 23, 59, 59)


def end_of_day(text):
    """終了日の入力（YYYY-MM-DD）を，その日いっぱいまで有効な時刻にする．空なら None"""
    d = parse_input(_s(text))
    return d.replace(hour=23, minute=59, second=59) if d and len(_s(text)) == 10 else d


# ────────────────────────────────────────────
# 表示順
# ────────────────────────────────────────────

def has_disp(cursor):
    if not _STATE.get('disp'):
        cursor.execute("SHOW COLUMNS FROM ug_appointments LIKE 'disp_no'")
        _STATE['disp'] = bool(cursor.fetchall())
    return _STATE['disp']


def disp_sql(cursor):
    """表示順の ORDER BY 句の頭（列が無ければ空）"""
    return '(a.disp_no IS NULL), a.disp_no, ' if has_disp(cursor) else ''


def _to_no(v):
    try:
        n = round(float(v), 2)
    except (TypeError, ValueError):
        raise ValueError('表示順は数で入れてください')
    if not 0 <= n < 100000:
        raise ValueError('表示順は 0 以上の数で入れてください')
    return n


def fill_disp(cursor, unit_id):
    """表示順を付け始めた部局で，まだ番号の無い人に付ける：同じ立場の人の後ろ，いなければ末尾"""
    if not has_disp(cursor):
        return
    cursor.execute("SELECT id, role_id, disp_no FROM ug_appointments WHERE unit_id=%s ORDER BY id", (unit_id,))
    rows = cursor.fetchall()
    known = [r for r in rows if r['disp_no'] is not None]
    if not known:
        return
    last = {}
    for r in known:
        last[r['role_id']] = max(last.get(r['role_id'], 0), r['disp_no'])
    for r in rows:
        if r['disp_no'] is None:
            no = last.get(r['role_id'])
            if no is None:
                no = last[r['role_id']] = int(max(last.values())) + 1
            cursor.execute("UPDATE ug_appointments SET disp_no=%s WHERE id=%s", (no, r['id']))


# ────────────────────────────────────────────
# 読む
# ────────────────────────────────────────────

def _rows(cursor, unit_id=None):
    """部局の全発令（表示順どおり）．unit_id を省くと，部局 id → 発令の一覧"""
    has = has_disp(cursor)
    cursor.execute(f"""SELECT a.id, a.unit_id, a.role_id, a.user_id, a.person_name, a.valid_from, a.valid_until, a.note, a.sort_order,
                              {'a.disp_no' if has else 'NULL AS disp_no'}, r.name AS role_name, r.`rank`, u.full_name, u.email
                       FROM ug_appointments a JOIN ug_roles r ON r.id=a.role_id LEFT JOIN users u ON u.id=a.user_id
                       {'WHERE a.unit_id=%s' if unit_id else "JOIN ug_units n ON n.id=a.unit_id AND n.kind IN ('org','body')"}
                       ORDER BY {disp_sql(cursor)}r.`rank`, r.id, (a.sort_order IS NULL), a.sort_order,
                                a.valid_from, a.id""", (unit_id,) if unit_id else ())
    if unit_id:
        return cursor.fetchall()
    out = {}
    for a in cursor.fetchall():
        out.setdefault(a['unit_id'], []).append(a)
    return out


def _no(v):
    return None if v is None else float(v)


def _view(r, now, mail):
    return {'id': r['id'], 'role_id': r['role_id'], 'role': r['role_name'], 'user_id': r['user_id'],
            'name': r['full_name'] or r['person_name'] or '', 'ledger_name': r['person_name'] or '',
            'email': (r['email'] or '') if mail else '', 'resolved': r['user_id'] is not None,
            'from': _dstr(r['valid_from']), 'until': _dstr(r['valid_until']), 'note': r['note'] or '', 'no': _no(r['disp_no']),
            'now': _valid_at(r['valid_from'], r['valid_until'], now),
            'future': bool(r['valid_from'] and r['valid_from'] > now)}


NO_PLAN = {'drop': [], 'order': {}}
SOURCE = '組織情報管理'


def _overlaps(r, fy):
    return (r['valid_from'] is None or r['valid_from'] <= fy_end(fy)) and (r['valid_until'] is None or r['valid_until'] >= fy_start(fy))


def person_key(user_id, name):
    """同じ人かどうかの鍵．アカウントが無ければ氏名．空席は None"""
    nm = _norm_name(name or '')
    return f'u{user_id}' if user_id else (f'n{nm}' if nm else None)


def _who(r):
    return person_key(r['user_id'], r['person_name'])


# ────────────────────────────────────────────
# 任期を書く（部局のメンバーシップを変えるときは，必ずここを通る）
# ────────────────────────────────────────────

def _span(f, u):
    return f"{_dstr(f)[:10] or '…'}〜{_dstr(u)[:10]}"


def _clash(rows, who, f, u, but=()):
    """rows のうち，同じ人で期間が重なるもの"""
    if who is None:
        return []
    return [r for r in rows if r['id'] not in but and _who(r) == who
            and (u is None or r['valid_from'] is None or r['valid_from'] <= u)
            and (r['valid_until'] is None or f is None or r['valid_until'] >= f)]


def put_term(cursor, unit_id, role_id, user_id, name, f, u, note, me, row_id=None, extra=None):
    """
    「この人は，この部局に，この期間いる」を記録する．戻り値は発令 id
    同じ人の期間が重なる発令がほかにあれば，合わせて一つの任期にする（期間の和）．立場が違うものとは重ねられない
      row_id … いまある発令を直すとき
    """
    if f and u and u < f:
        raise ValueError('終了が開始より前です')
    rows, who = _rows(cursor, unit_id), person_key(user_id, name)
    absorbed = []
    while True:
        hit = _clash(rows, who, f, u, but=[row_id] + [r['id'] for r in absorbed])
        if not hit:
            break
        for r in hit:
            if r['role_id'] != role_id:
                raise ValueError(f"{name} は，{_span(r['valid_from'], r['valid_until'])} に「{r['role_name']}」で入っています．"
                                 '同じ期間に二つの立場では入れないので，先にどちらかの期間か立場を直してください')
            f = None if f is None or r['valid_from'] is None else min(f, r['valid_from'])
            u = None if u is None or r['valid_until'] is None else max(u, r['valid_until'])
            absorbed.append(r)
    keep = row_id or (absorbed[0]['id'] if absorbed else None)
    if keep:
        cursor.execute("""UPDATE ug_appointments SET role_id=%s, user_id=%s, person_name=%s, valid_from=%s, valid_until=%s, note=%s
                          WHERE id=%s""", (role_id, user_id, name or None, f, u, note or None, keep))
        for r in absorbed:
            if r['id'] != keep:
                cursor.execute("DELETE FROM ug_appointments WHERE id=%s", (r['id'],))
        return keep
    extra = extra or {}
    cursor.execute("""INSERT INTO ug_appointments
                      (unit_id, role_id, user_id, person_name, valid_from, valid_until, sort_order, note, source, created_by)
                      VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                   (unit_id, role_id, user_id, name or None, f, u, extra.get('sort_order'), note or None, SOURCE, me))
    new = cursor.lastrowid
    if extra.get('disp_no') is not None and has_disp(cursor):
        cursor.execute("UPDATE ug_appointments SET disp_no=%s WHERE id=%s", (extra['disp_no'], new))
    return new


def _copy_row(cursor, r, f, u, me, **change):
    """発令 r を，別の期間（と立場・人）で写す"""
    v = {**r, **change}
    cursor.execute("""INSERT INTO ug_appointments
                      (unit_id, role_id, user_id, person_name, valid_from, valid_until, sort_order, note, source, created_by)
                      VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                   (r['unit_id'], v['role_id'], v['user_id'], v['person_name'], f, u, r['sort_order'], r['note'], SOURCE, me))
    new = cursor.lastrowid
    if r['disp_no'] is not None:
        cursor.execute("UPDATE ug_appointments SET disp_no=%s WHERE id=%s", (r['disp_no'], new))
    return new


def _cut(cursor, r, f, u, me):
    """発令 r から，f〜u の期間を抜く（前後に残れば，二つに分かれる）"""
    head = r['valid_from'] is None or r['valid_from'] < f
    tail = u is not None and (r['valid_until'] is None or r['valid_until'] > u)
    if tail:
        after = u + timedelta(seconds=1)
        if head:
            _copy_row(cursor, r, after, r['valid_until'], me)
        else:
            cursor.execute("UPDATE ug_appointments SET valid_from=%s WHERE id=%s", (after, r['id']))
    if head:
        cursor.execute("UPDATE ug_appointments SET valid_until=%s WHERE id=%s", (f - timedelta(seconds=1), r['id']))
    if not head and not tail:
        cursor.execute("DELETE FROM ug_appointments WHERE id=%s", (r['id'],))


# ────────────────────────────────────────────
# 年度の状態
# ────────────────────────────────────────────

def _has_years(cursor):
    cursor.execute("SHOW TABLES LIKE 'ug_unit_years'")
    return bool(cursor.fetchall())


def _year_row(r):
    try:
        plan = json.loads(r['plan'] or '{}')
    except ValueError:
        plan = {}
    return {'id': r['id'], 'status': r['status'], 'at': r['confirmed_at'], 'by': r['full_name'] or '',
            'plan': {'drop': [d for d in plan.get('drop') or [] if isinstance(d, str)],
                     'order': {k: v for k, v in (plan.get('order') or {}).items() if k[:1] in 'unv'}}}


def _years(cursor, unit_id=None):
    """年度 → 状態の行．unit_id を省くと，部局 id → それ"""
    out = {}
    if _has_years(cursor):
        cursor.execute("""SELECT y.*, u.full_name FROM ug_unit_years y LEFT JOIN users u ON u.id=y.confirmed_by"""
                       + (' WHERE y.unit_id=%s' if unit_id else ''), (unit_id,) if unit_id else ())
        for r in cursor.fetchall():
            out.setdefault(r['unit_id'], {})[r['fy']] = _year_row(r)
    return out.get(unit_id, {}) if unit_id else out


def _lapsed(rows, fy):
    """前年度末で任期が切れ，その年度の発令がまだ無い人がいるか"""
    if any(r['valid_from'] and fy_start(fy) <= r['valid_from'] <= fy_end(fy) for r in rows):
        return False
    return any(r['valid_until'] and fy_start(fy) - timedelta(days=1) <= r['valid_until'] < fy_start(fy) for r in rows)


def year_state(rows, years, fy, cur):
    """
    その年度をどう見せるか
      status  confirmed＝確定／real＝データがある／draft＝暫定／none＝下敷きにする年度もない
      base    下敷きにする年度（先の年度は前年度．今年度までは，決まっているいちばん近い年度．前の年度を優先）
      locked  前年度がまだ暫定なので，直したり確定したりできない
    """
    rec = years.get(fy)
    st = {'confirmed': 'confirmed', 'data': 'real', 'draft': 'draft'}.get(rec['status']) if rec else None
    if st is None and fy <= cur:
        # 状態をまだ書いていない年度：その年度にデータがあるかで決める
        frozen = any(y['status'] == 'data' for y in years.values())
        # 確定した年度から任期がまたがってきただけの人は，その年度のデータとは数えない
        own = any(_overlaps(r, fy) and not (r['valid_from'] and fy_of(r['valid_from']) < fy
                                            and years.get(fy_of(r['valid_from']), {}).get('status') == 'confirmed') for r in rows)
        st = 'draft' if frozen or not own or (fy == cur and _lapsed(rows, fy)) else 'real'
    if st in ('confirmed', 'real'):
        return {'status': st, 'base': None, 'locked': False}
    if fy > cur:
        before = year_state(rows, years, fy - 1, cur)
        return {'status': 'draft' if rows else 'none', 'base': fy - 1 if rows else None,
                'locked': before['status'] == 'draft' or (before['status'] == 'none' and fy - 1 > cur)}
    first = min([FIRST_FY] + [fy_of(r['valid_from']) for r in rows if r['valid_from']])
    last = max([cur] + [y for y, v in years.items() if v['status'] == 'confirmed'])
    for y in list(range(fy - 1, first - 1, -1)) + list(range(fy + 1, last + 1)):
        rec = years.get(y)
        done = rec['status'] != 'draft' if rec else (y < cur or (y == cur and not _lapsed(rows, y)))
        if done and any(_overlaps(r, y) for r in rows):
            return {'status': 'draft', 'base': y, 'locked': False}
    return {'status': 'none', 'base': None, 'locked': False}


def _freeze(cursor, unit_id):
    """
    任期を書きかえる前に，今年度までの各年度が「データあり」か「暫定」かを書き留める．
    年度をまたぐ任期を一人入れただけで，ほかの年度の暫定が「データあり」に変わらないようにするため
    """
    if not _has_years(cursor):
        raise ValueError('表 ug_unit_years がありません．アプシャで「ユーザとグループ」のパッケージを取り込み直してください')
    cursor.execute("SELECT id FROM ug_units WHERE id=%s FOR UPDATE", (unit_id,))       # 同じ部局への書きこみを順番にする
    cursor.fetchall()
    rows, years, now = _rows(cursor, unit_id), _years(cursor, unit_id), _now()
    cur = fy_of(now)
    first = min([FIRST_FY] + [fy_of(r['valid_from']) for r in rows if r['valid_from']])
    for fy in range(first, cur + 1):
        if fy in years:
            continue
        real = year_state(rows, years, fy, cur)['status'] == 'real' or (fy == cur and not rows)
        cursor.execute("""INSERT IGNORE INTO ug_unit_years (unit_id, fy, status, plan, created_by, created_at, updated_at)
                          VALUES (%s,%s,%s,'{}',%s,%s,%s)""",
                       (unit_id, fy, 'data' if real else 'draft', session.get('user_id'), now, now))


# ────────────────────────────────────────────
# 暫定の年度のメンバー
# ────────────────────────────────────────────

def _base_members(rows, base, fy):
    """
    下敷き：前の年度なら年度末の人，後の年度なら顔ぶれがそろった最初の日の人
    （データが年度の途中から始まっていても，一人だけ任期が前から入っていても，全員が出るように）
    """
    inside = [r for r in rows if _overlaps(r, base)]
    if not inside:
        return []
    if base < fy:
        at = fy_start(base + 1) - timedelta(days=1)
    else:
        days = sorted({max(fy_start(base), r['valid_from'] or fy_start(base)) for r in inside})
        at = max(days, key=lambda d: (sum(_valid_at(r['valid_from'], r['valid_until'], d) for r in inside), -days.index(d)))
    return [r for r in inside if _valid_at(r['valid_from'], r['valid_until'], at)] or inside


def draft_rows(rows, fy, plan, state):
    """
    暫定の年度のメンバー：任期がその年度にかかる登録済みの人と，下敷きの年度と同じとみなす人（登録済みの人を除く）
      state fixed＝登録済み／same＝同じとみなす人／drop＝入れないことにした人
      key   登録済みは発令 id，みなしの人は person_key（空席は v＋立場）
    """
    fixed = [r for r in rows if _overlaps(r, fy)]
    taken = {_who(r) for r in fixed if _who(r)} | {f"v{r['role_id']}" for r in fixed if not _who(r)}
    base = _base_members(rows, state['base'], fy) if state['base'] is not None else []
    order, out = plan['order'], []
    fixed_ids = {id(r) for r in fixed}
    base_ids = {id(r) for r in base}
    for r in rows:
        e = {'row': r, 'role_id': r['role_id'], 'user_id': r['user_id'], 'name': r['person_name'] or r['full_name'] or '',
             'note': r['note'] or '', 'no': _no(r['disp_no'])}
        if id(r) in fixed_ids:
            out.append({**e, 'key': str(r['id']), 'state': 'fixed', 'from': r['valid_from'], 'until': r['valid_until']})
        elif id(r) in base_ids:
            key = _who(r) or f"v{r['role_id']}"
            if key in taken:
                continue
            taken.add(key)
            out.append({**e, 'key': key, 'state': 'drop' if key in plan['drop'] else 'same',
                        'from': fy_start(fy), 'until': fy_end(fy), 'no': order.get(key, e['no'])})
    if any(e['no'] is not None for e in out):
        last = {}
        for e in out:
            if e['no'] is not None:
                last[e['role_id']] = max(last.get(e['role_id'], 0), e['no'])
        for e in out:
            if e['no'] is None:
                e['no'] = last.setdefault(e['role_id'], int(max(last.values())) + 1)
        out.sort(key=lambda e: e['no'])
    return out


def _signature(ents):
    s = json.dumps([[e['key'], e['state'], e['role_id'], str(e['from']), str(e['until']), e['note']] for e in ents], ensure_ascii=False)
    return hashlib.sha1(s.encode()).hexdigest()


def _names(cursor):
    cursor.execute("SELECT id, name FROM ug_roles")
    roles = {r['id']: r['name'] for r in cursor.fetchall()}
    cursor.execute("SELECT id, full_name FROM users WHERE deleted_at IS NULL")
    return roles, {r['id']: r['full_name'] or '' for r in cursor.fetchall()}


def _draft_view(names, ents):
    roles, users = names
    items = [{'key': e['key'], 'id': e['row']['id'], 'state': e['state'], 'role_id': e['role_id'], 'role': roles.get(e['role_id'], ''),
              'user_id': e['user_id'], 'name': users.get(e['user_id']) or e['name'], 'ledger_name': e['name'], 'email': '',
              'resolved': e['user_id'] is not None, 'from': _dstr(e['from']), 'until': _dstr(e['until']), 'note': e['note'],
              'no': _no(e['no'])} for e in ents]
    return {'rows': items, 'sig': _signature(ents)}


def _carried(rows, ents, fy):
    """この暫定がこのまま確定したとしたときの発令（その次の年度の暫定を見せるため．どこにも書かない）"""
    out = [r for r in rows]
    for n, e in enumerate(ents):
        if e['state'] == 'same':
            r = e['row']
            out.insert(out.index(r) + 1, {**r, 'id': -(fy * 1000 + n), 'valid_from': e['from'], 'valid_until': e['until'], 'disp_no': e['no']})
    return out


def _check_unit(cursor, unit_id):
    cursor.execute("SELECT kind, name FROM ug_units WHERE id=%s", (unit_id,))
    u = cursor.fetchone()
    if not u or u['kind'] not in ('org', 'body'):
        raise ValueError('その部局は見つかりません')
    return u


NO_RIGHT = 'この部局のメンバーを変える権限がありません'


def _editor(view):
    """部局のメンバーを変えてよい人だけに開く"""
    @wraps(view)
    def wrapped(unit_id, *args, **kwargs):
        if not can_edit_units([unit_id]):
            return jsonify({'success': False, 'error': NO_RIGHT}), 403
        return view(unit_id, *args, **kwargs)
    return wrapped


def _conflicts(rows):
    """すでにある記録の食い違い：同じ人の期間が重なっている発令の組"""
    out, seen = [], set()
    for r in rows:
        if r['id'] in seen or _who(r) is None:
            continue
        hit = _clash(rows, _who(r), r['valid_from'], r['valid_until'], but=[r['id']])
        if hit:
            group = [r] + hit
            seen |= {x['id'] for x in group}
            out.append({'name': r['full_name'] or r['person_name'], 'same_role': len({x['role_id'] for x in group}) == 1, 'id': r['id'],
                        'spans': [f"{x['role_name']} {_span(x['valid_from'], x['valid_until'])}" for x in group]})
    return out


@user_groups_bp.route('/api/ledger/nodes/<int:unit_id>/years')
@login_required
@_editor
def terms_get(unit_id):
    def run(cursor):
        from .ledger import _is_admin
        _check_unit(cursor, unit_id)
        now, rows, years = _now(), _rows(cursor, unit_id), _years(cursor, unit_id)
        cur, mail, names = fy_of(now), _is_admin(), _names(cursor)
        first = min([FIRST_FY, *years] + [fy_of(r['valid_from']) for r in rows if r['valid_from']])
        out, chain = [], rows
        for fy in range(first, max([cur + AHEAD, *years]) + 1):
            st, rec = year_state(rows, years, fy, cur), years.get(fy)
            y = {'fy': fy, **st}
            if st['status'] == 'confirmed':
                y.update(at=_dstr(rec['at'])[:10], by=rec['by'])
            elif st['status'] in ('draft', 'none'):
                src = chain if fy > cur else rows
                ents = draft_rows(src, fy, rec['plan'] if rec and not st['locked'] else NO_PLAN, st)
                y.update(_draft_view(names, ents))
                if fy >= cur:
                    chain = _carried(src, ents, fy)
            out.append(y)
        return jsonify({'success': True, 'items': [_view(r, now, mail) for r in rows], 'years': out, 'conflicts': _conflicts(rows)})
    return _run(run)


@user_groups_bp.route('/api/ledger/years_status')
@login_required
@ledger_view
def terms_status():
    """目次に出す，ある年度の部局ごとの状態．?fy=2027"""
    def run(cursor):
        cur = fy_of(_now())
        try:
            fy = int(request.args.get('fy') or cur + 1)
        except ValueError:
            raise ValueError('年度を数で指定してください')
        if not FIRST_FY - 50 <= fy <= cur + AHEAD:
            raise ValueError('その年度は選べません')
        rows, years = _rows(cursor), _years(cursor)
        cursor.execute("SELECT id FROM ug_units WHERE kind IN ('org','body')")
        out = {}
        for u in cursor.fetchall():
            st = year_state(rows.get(u['id'], []), years.get(u['id'], {}), fy, cur)
            out[u['id']] = {'status': st['status'], 'base': st['base']}
        return jsonify({'success': True, 'fy': fy, 'items': out})
    return _run(run)


# ────────────────────────────────────────────
# 暫定の年度：入れない・戻す・表示順・確定
# ────────────────────────────────────────────

def _draft(cursor, unit_id, fy):
    """直せる暫定かを確かめて，(状態の行, 発令, 見せ方) を返す．行が無ければ作る"""
    _check_unit(cursor, unit_id)
    cur, now = fy_of(_now()), _now()
    if not FIRST_FY - 50 <= fy <= cur + AHEAD:
        raise ValueError('その年度は作れません')
    _freeze(cursor, unit_id)
    rows, years = _rows(cursor, unit_id), _years(cursor, unit_id)
    st = year_state(rows, years, fy, cur)
    if st['status'] not in ('draft', 'none'):
        raise ValueError(f'{fy}年度は暫定ではありません．画面を開き直してください')
    if st['locked']:
        raise ValueError(f'先に{fy - 1}年度を確定してください')
    if fy not in years:
        cursor.execute("""INSERT INTO ug_unit_years (unit_id, fy, status, plan, created_by, created_at, updated_at)
                          VALUES (%s,%s,'draft','{}',%s,%s,%s)""", (unit_id, fy, session.get('user_id'), now, now))
        years = _years(cursor, unit_id)
    return years[fy], rows, st


def _save_plan(cursor, y):
    cursor.execute("UPDATE ug_unit_years SET plan=%s, updated_at=%s WHERE id=%s", (json.dumps(y['plan'], ensure_ascii=False), _now(), y['id']))


@user_groups_bp.route('/api/ledger/nodes/<int:unit_id>/years/<int:fy>', methods=['PUT'])
@login_required
@_editor
def terms_edit(unit_id, fy):
    """みなしの人について op: fix（一人だけ登録する）／drop（この年度には入れない）／restore（戻す）．order（表示順．登録済みの人は発令 id）"""
    data = request.get_json(silent=True) or {}
    op, key = data.get('op'), _s(data.get('key'))

    def run(cursor):
        y, rows, st = _draft(cursor, unit_id, fy)
        plan = y['plan']
        ents = {e['key']: e for e in draft_rows(rows, fy, plan, st)}
        if op == 'order':
            for k, v in (data.get('orders') or {}).items():
                if k in ents and ents[k]['state'] == 'fixed':
                    _set_disp(cursor, unit_id, k, v)
                elif k in ents:
                    plan['order'][k] = _to_no(v)
            fill_disp(cursor, unit_id)
        elif op == 'fix':
            if data.get('sig') != _signature(draft_rows(rows, fy, plan, st)) or key not in ents or ents[key]['state'] != 'same':
                raise ValueError('画面を開いたあとに内容が変わっています．画面を開き直して，もう一度確かめてください')
            _register(cursor, unit_id, rows, ents[key], fy, fy_of(_now()), session.get('user_id'))
            fill_disp(cursor, unit_id)
        elif op in ('drop', 'restore'):
            if key not in ents or ents[key]['state'] == 'fixed':
                raise ValueError('その人は暫定の一覧にありません．画面を開き直してください')
            plan['drop'] = [d for d in plan['drop'] if d != key] + ([key] if op == 'drop' else [])
        else:
            raise ValueError('操作が不正です')
        _save_plan(cursor, y)
        return jsonify({'success': True})
    return _run(run)


def _register(cursor, unit_id, rows, e, fy, cur, me):
    """みなしの人 e の，その年度の任期を登録する"""
    r, f, u = e['row'], e['from'], e['until']
    if fy < cur and _who(r):
        # 過去の年度：隣の年度から切れ目なく続いているなら，別の任期を作らず，つなげて延ばす
        near = [x for x in rows if _who(x) == _who(r) and x['role_id'] == r['role_id']]
        prev = next((x for x in near if x['valid_until'] and f - timedelta(days=1) <= x['valid_until'] < f), None)
        foll = next((x for x in near if x['valid_from'] and x['valid_from'].date() == fy_start(fy + 1).date()), None)
        if prev and foll:
            f, u, side = prev['valid_from'], foll['valid_until'], prev
            cursor.execute("DELETE FROM ug_appointments WHERE id=%s", (foll['id'],))
        elif prev or foll:
            side = prev or foll
            f, u = (prev['valid_from'], u) if prev else (f, foll['valid_until'])
        if prev or foll:
            cursor.execute("UPDATE ug_appointments SET valid_from=%s, valid_until=%s WHERE id=%s", (f, u, side['id']))
            return
    elif r['valid_until'] == fy_start(fy) - timedelta(days=1):
        # 3月31日の0時で切れる古い書き方を，その日いっぱいに直す（一日の切れ目をなくす）
        cursor.execute("UPDATE ug_appointments SET valid_until=%s WHERE id=%s", (fy_end(fy - 1), r['id']))
    put_term(cursor, unit_id, r['role_id'], r['user_id'], r['person_name'] or r['full_name'], f, u, r['note'], me,
             extra={'sort_order': r['sort_order'], 'disp_no': e['no']})


@user_groups_bp.route('/api/ledger/nodes/<int:unit_id>/years/<int:fy>/confirm', methods=['POST'])
@login_required
@_editor
def terms_confirm(unit_id, fy):
    """みなしの人をまとめて登録し，年度を確定する．画面で見ていた内容（sig）と違っていれば書かない"""
    data = request.get_json(silent=True) or {}

    def run(cursor):
        me, now = session.get('user_id'), _now().replace(microsecond=0)
        cur = fy_of(now)
        y, rows, st = _draft(cursor, unit_id, fy)
        ents = draft_rows(rows, fy, y['plan'], st)
        if data.get('sig') != _signature(ents):
            raise ValueError('画面を開いたあとに内容が変わっています．画面を開き直して，もう一度確かめてください')
        made = 0
        for e in ents:
            if e['state'] != 'same':
                continue
            made += 1
            _register(cursor, unit_id, rows, e, fy, cur, me)
        fill_disp(cursor, unit_id)
        cursor.execute("UPDATE ug_unit_years SET status='confirmed', confirmed_by=%s, confirmed_at=%s, updated_at=%s WHERE id=%s",
                       (me, now, now, y['id']))
        return jsonify({'success': True, 'made': made})
    return _run(run)


# ────────────────────────────────────────────
# 一人ずつの任期（どの年度の欄からでも，書く先は同じ）
# ────────────────────────────────────────────

def _user_name(cursor, uid):
    cursor.execute("SELECT full_name FROM users WHERE id=%s AND deleted_at IS NULL", (uid,))
    u = cursor.fetchone()
    if not u:
        raise ValueError('その人は見つかりません．選び直してください')
    return u['full_name']


def _role(cursor, v):
    cursor.execute("SELECT id FROM ug_roles WHERE id=%s", (int(v or 0),))
    r = cursor.fetchone()
    if not r:
        raise ValueError('立場を選んでください')
    return r['id']


def _date(v, end=False):
    t = _s(v)
    d = end_of_day(t) if end else parse_input(t)
    if t and not d:
        raise ValueError('日付の形が正しくありません')
    return d


def _not_in(cursor, unit_id, uid, name, f, u):
    hit = _clash(_rows(cursor, unit_id), person_key(uid, name), f, u)
    if hit:
        raise ValueError(f"{name} は，{_span(hit[0]['valid_from'], hit[0]['valid_until'])} にもう入っています")


def _drop_from(cursor, unit_id, fy, who):
    """暫定の年度で外した人が，「前の年度と同じ」としてまた出てこないようにする"""
    if who is None or fy is None:
        return
    rows, years, cur = _rows(cursor, unit_id), _years(cursor, unit_id), fy_of(_now())
    if year_state(rows, years, fy, cur)['status'] != 'draft':
        return
    y, _rows2, _st = _draft(cursor, unit_id, fy)
    if who not in y['plan']['drop']:
        y['plan']['drop'].append(who)
        _save_plan(cursor, y)


@user_groups_bp.route('/api/ledger/nodes/<int:unit_id>/terms', methods=['POST'])
@login_required
@_editor
def term_add(unit_id):
    """
    任期を足す {role_id, user_id か name, from, until, note}
      fy, instead … 暫定の年度で，みなしの人 instead を別の人に替えるとき（instead はその年度に入れない）
      date        … 替わる日．その前日までは instead のまま
    """
    data = request.get_json(silent=True) or {}

    def run(cursor):
        me = session.get('user_id')
        _check_unit(cursor, unit_id)
        _freeze(cursor, unit_id)
        uid = int(data.get('user_id') or 0) or None
        name = _user_name(cursor, uid) if uid else _s(data.get('name'))
        role, f, u = _role(cursor, data.get('role_id')), _date(data.get('from')), _date(data.get('until'), True)
        extra, instead = {}, _s(data.get('instead'))
        if instead:
            fy = int(data.get('fy') or 0)
            y, rows, st = _draft(cursor, unit_id, fy)
            old = next((e for e in draft_rows(rows, fy, y['plan'], st) if e['key'] == instead and e['state'] == 'same'), None)
            if not old:
                raise ValueError('その人は暫定の一覧にありません．画面を開き直してください')
            if person_key(uid, name) == instead:
                raise ValueError(f'{name} は，いまのメンバーと同じ人です')
            extra = {'sort_order': old['row']['sort_order'], 'disp_no': old['no']}
            day = _date(data.get('date'))
            _not_in(cursor, unit_id, uid, name, day or f, u)
            if day:
                if not old['from'] < day <= old['until']:
                    raise ValueError(f'替わる日は，{fy}年度の途中の日付にしてください')
                put_term(cursor, unit_id, old['role_id'], old['user_id'], old['name'], old['from'], day - timedelta(seconds=1),
                         old['note'], me, extra=extra)
                f = day
            elif instead not in y['plan']['drop']:
                y['plan']['drop'].append(instead)
                _save_plan(cursor, y)
        new = put_term(cursor, unit_id, role, uid, name, f, u, _s(data.get('note')), me, extra=extra)
        fill_disp(cursor, unit_id)
        return jsonify({'success': True, 'id': new, 'term': _term(cursor, new)})
    return _run(run)


def _term(cursor, appt_id):
    cursor.execute("SELECT valid_from, valid_until FROM ug_appointments WHERE id=%s", (appt_id,))
    r = cursor.fetchone()
    return _span(r['valid_from'], r['valid_until']) if r else ''


def _appt_api(fn):
    """発令1件への操作：権限を確かめ，発令の行を渡す"""
    @wraps(fn)
    def wrapped(appt_id):
        if not can_edit_appt(appt_id):
            return jsonify({'success': False, 'error': NO_RIGHT}), 403
        data = request.get_json(silent=True) or {}

        def run(cursor):
            cursor.execute("""SELECT a.unit_id FROM ug_appointments a JOIN ug_units u ON u.id=a.unit_id
                              WHERE a.id=%s AND u.kind IN ('org','body')""", (appt_id,))
            u = cursor.fetchone()
            if not u:
                raise ValueError('その登録は見つかりません．画面を開き直してください')
            _freeze(cursor, u['unit_id'])
            row = next((r for r in _rows(cursor, u['unit_id']) if r['id'] == appt_id), None)
            if not row:
                raise ValueError('その登録は見つかりません．画面を開き直してください')
            out = fn(cursor, row, data, session.get('user_id')) or {}
            fill_disp(cursor, row['unit_id'])
            return jsonify({'success': True, **out})
        return _run(run)
    return wrapped


@user_groups_bp.route('/api/ledger/appointments/<int:appt_id>', methods=['PUT'])
@login_required
@_appt_api
def term_update(cursor, row, data, me):
    """
    任期を直す {role_id, name, from, until, note}（送った項目だけ）
      role_date … 立場がこの日から変わるとき．それまでは元の立場のまま
    """
    role = _role(cursor, data['role_id']) if 'role_id' in data else row['role_id']
    f = _date(data['from']) if 'from' in data else row['valid_from']
    u = _date(data['until'], True) if 'until' in data else row['valid_until']
    note = _s(data['note']) if 'note' in data else row['note']
    name = row['person_name'] or row['full_name']
    if 'name' in data and not row['user_id']:
        name = _s(data['name'])
    day = _date(data.get('role_date'))
    if day and role != row['role_id']:
        if (f and day <= f) or (u and day > u):
            raise ValueError('立場が変わる日は，任期の途中の日付にしてください')
        put_term(cursor, row['unit_id'], row['role_id'], row['user_id'], name, f, day - timedelta(seconds=1), note, me, row_id=row['id'])
        new = put_term(cursor, row['unit_id'], role, row['user_id'], name, day, u, note, me, extra=row)
    else:
        new = put_term(cursor, row['unit_id'], role, row['user_id'], name, f, u, note, me, row_id=row['id'])
    return {'id': new, 'term': _term(cursor, new)}


@user_groups_bp.route('/api/ledger/appointments/<int:appt_id>', methods=['DELETE'])
@login_required
@_appt_api
def term_delete(cursor, row, data, me):
    """誤って入れた記録を消す"""
    cursor.execute("DELETE FROM ug_appointments WHERE id=%s", (row['id'],))


@user_groups_bp.route('/api/ledger/appointments/<int:appt_id>/end', methods=['POST'])
@login_required
@_appt_api
def term_end(cursor, row, data, me):
    """いま外す（記録は残る）．まだ始まっていないものは取り消す"""
    now = _now().replace(microsecond=0)
    if row['valid_from'] and row['valid_from'] > now:
        cursor.execute("DELETE FROM ug_appointments WHERE id=%s", (row['id'],))
    else:
        cursor.execute("UPDATE ug_appointments SET valid_until=%s WHERE id=%s", (now, row['id']))


@user_groups_bp.route('/api/ledger/appointments/<int:appt_id>/leave', methods=['POST'])
@login_required
@_appt_api
def term_leave(cursor, row, data, me):
    """
    任期の一部を抜く
      {fy}         … その年度だけ外す（前後の年度には残る）
      {last, fy}   … last を最後に外す．fy は画面で見ていた年度
    """
    fy = int(data.get('fy') or 0) or None
    last = _date(data.get('last'), True)
    if last:
        if (row['valid_from'] and last < row['valid_from']) or (row['valid_until'] and last > row['valid_until']):
            raise ValueError('最後の日は，いまの任期の中の日付にしてください')
        cursor.execute("UPDATE ug_appointments SET valid_until=%s WHERE id=%s", (last, row['id']))
        if fy and last < fy_start(fy):
            _drop_from(cursor, row['unit_id'], fy, _who(row))
    elif fy and _overlaps(row, fy):
        _cut(cursor, row, fy_start(fy), fy_end(fy), me)
        _drop_from(cursor, row['unit_id'], fy, _who(row))
    else:
        raise ValueError('外す期間を指定してください')


@user_groups_bp.route('/api/ledger/appointments/<int:appt_id>/replace', methods=['POST'])
@login_required
@_appt_api
def term_replace(cursor, row, data, me):
    """別の人に入れ替える {user_id, mode: whole＝はじめから／date＝date の日から}．立場・表示順・終了日・備考は引き継ぐ"""
    uid = int(data.get('user_id') or 0)
    if not uid:
        raise ValueError('入れ替える相手を選んでください')
    name = _user_name(cursor, uid)
    if uid == row['user_id']:
        raise ValueError(f'{name} は，いまのメンバーと同じ人です')
    f, u = row['valid_from'], row['valid_until']
    whole = data.get('mode') == 'whole'
    day = None if whole else _date(data.get('date')) or _now().replace(hour=0, minute=0, second=0, microsecond=0)
    _not_in(cursor, row['unit_id'], uid, name, f if whole else day, u)
    if whole:
        new = put_term(cursor, row['unit_id'], row['role_id'], uid, name, f, u, row['note'], me, row_id=row['id'])
    else:
        if (f and day <= f) or (u and day > u):
            raise ValueError('入れ替える日は，前の人の任期の途中の日付にしてください')
        cursor.execute("UPDATE ug_appointments SET valid_until=%s WHERE id=%s", (day - timedelta(seconds=1), row['id']))
        new = put_term(cursor, row['unit_id'], row['role_id'], uid, name, day, u, row['note'], me, extra=row)
    return {'id': new, 'name': name, 'term': _term(cursor, new)}


@user_groups_bp.route('/api/ledger/appointments/<int:appt_id>/unify', methods=['POST'])
@login_required
@_appt_api
def term_unify(cursor, row, data, me):
    """重なっている同じ人・同じ立場の記録を，一つの任期にまとめる"""
    new = put_term(cursor, row['unit_id'], row['role_id'], row['user_id'], row['person_name'] or row['full_name'],
                   row['valid_from'], row['valid_until'], row['note'], me, row_id=row['id'])
    return {'term': _term(cursor, new)}


def _set_disp(cursor, unit_id, appt_id, v):
    if not has_disp(cursor):
        raise ValueError('表示順の列（ug_appointments.disp_no）がありません．アプシャで「ユーザとグループ」のパッケージを取り込み直してください')
    cursor.execute("UPDATE ug_appointments SET disp_no=%s WHERE id=%s AND unit_id=%s", (_to_no(v), int(appt_id), unit_id))


@user_groups_bp.route('/api/ledger/nodes/<int:unit_id>/order', methods=['POST'])
@login_required
@_editor
def terms_order(unit_id):
    """暫定でない年度の表示順 {orders: {発令id: 数}}"""
    data = request.get_json(silent=True) or {}

    def run(cursor):
        for i, v in (data.get('orders') or {}).items():
            _set_disp(cursor, unit_id, i, v)
        fill_disp(cursor, unit_id)
        return jsonify({'success': True})
    return _run(run)


# ────────────────────────────────────────────
# グループ管理・ユーザ管理に見せる（同じ記録から）
# ────────────────────────────────────────────

def _brief(r, now, unit):
    return {'user_id': r['user_id'], 'name': r['full_name'] or r['person_name'] or '', 'unit': unit, 'role': r['role_name'],
            'from': _dstr(r['valid_from']), 'until': _dstr(r['valid_until']), 'now': _valid_at(r['valid_from'], r['valid_until'], now),
            'future': bool(r['valid_from'] and r['valid_from'] > now)}


def terms_by_unit(cursor):
    """部局 id → 任期の一覧（空席を除く）"""
    now = _now()
    cursor.execute("SELECT id, name FROM ug_units WHERE kind IN ('org','body')")
    unit = {u['id']: u['name'] for u in cursor.fetchall()}
    return {i: [_brief(r, now, unit[i]) for r in rows if _who(r)] for i, rows in _rows(cursor).items()}


def terms_of_user(cursor, user_id, nos):
    """その人の，部局ごとの任期（過去・予定を含む）"""
    now = _now()
    cursor.execute("""SELECT a.*, r.name AS role_name, u.full_name, n.id AS node_id, n.name AS unit,
                             (SELECT g.group_id FROM ug_group_rules g WHERE g.unit_id=n.id AND g.role_id IS NULL AND g.mode='include'
                              ORDER BY g.id LIMIT 1) AS gid
                      FROM ug_appointments a JOIN ug_units n ON n.id=a.unit_id AND n.kind IN ('org','body')
                      JOIN ug_roles r ON r.id=a.role_id LEFT JOIN users u ON u.id=a.user_id
                      WHERE a.user_id=%s ORDER BY n.sort_order, n.id, a.valid_from, a.id""", (user_id,))
    return [{**_brief(r, now, r['unit']), 'node_id': r['node_id'], 'no': nos.get(r['gid']) or ''} for r in cursor.fetchall()]
