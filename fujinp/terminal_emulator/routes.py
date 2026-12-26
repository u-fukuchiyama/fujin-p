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

"""認可，操作画面，条件の登録，はみ出しの引き戻し"""

import re
import secrets
from urllib.parse import urlsplit

from flask import current_app, jsonify, redirect, render_template, request, session, url_for

from auth import redirect_to_dashboard
from db import get_db_cursor
from decorators import login_required
from . import guard, screen
from . import terminal_emulator_bp as bp

CATEGORIES = (('regular', '構成員（regular）'), ('guest', 'ゲスト（guest）'))
KEEP = 4                       # 同時に覚えておく条件の数
_SID_RE = re.compile(r'^[0-9a-f]{12}$')
_METHODS = ['GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE']


# ============================================================
# 認可（Blueprint 全体を admin 限定）
# ============================================================

@bp.before_request
def require_admin():
    is_api = request.method != 'GET' or '/api/' in request.path
    if not session.get('user_id'):
        if is_api:
            return jsonify({'success': False, 'error': 'ログインが必要です'}), 401
        return redirect(url_for('auth.login'))
    if session.get('user_category') != 'admin' or guard.EMU.get() is not None:
        if is_api:
            return jsonify({'success': False, 'error': '管理者権限が必要です'}), 403
        return redirect(url_for('guest.dashboard'))


# ============================================================
# はみ出しの引き戻し（サイト全体の入口で，エミュレータの画面から来たものだけを見る）
#   直書きの URL などでエミュレータの外へ出たリクエストは，そのままでは admin として
#   処理されてしまう．読み取りは中へ戻し，書き込みは拒否する．
# ============================================================

@bp.before_app_request
def catch_escape():
    emu = guard.EMU.get()
    if emu is not None:                      # 内側のリクエスト
        emu.endpoint = request.endpoint
        return None
    ref = request.headers.get('Referer')
    if not ref:
        # 出どころの分からない書き込みは，エミュレータを使っている間だけ断る．
        # 普通の画面からの送信には Referer が付くので，影響はエミュレータの画面から漏れたものに限られる
        if (request.method not in ('GET', 'HEAD', 'OPTIONS') and session.get('terminal_emulator')
                and not request.path.startswith('/terminal_emulator/')):
            current_app.logger.warning('terminal_emulator: write without referer blocked %s %s',
                                       request.method, request.path)
            msg = '端末エミュレータを使っている間は，送信元の分からない書き込みを受け付けません．端末エミュレータの画面からダッシュボードに戻ると解除されます'
            return jsonify({'success': False, 'error': msg, 'message': msg}), 403
        return None
    if '/terminal_emulator/s/' not in ref:
        return None
    base = url_for('terminal_emulator.index')
    full = request.script_root + request.path
    if full.startswith(base) or request.path.startswith('/static/'):
        return None
    p = urlsplit(ref)
    if p.netloc.lower() != (request.host or '').lower() or not p.path.startswith(base + 's/'):
        return None
    sid = p.path[len(base) + 2:].split('/', 1)[0]
    if not _SID_RE.match(sid):
        return None
    if request.method not in ('GET', 'HEAD', 'OPTIONS'):
        current_app.logger.warning('terminal_emulator: escaped write blocked %s %s', request.method, request.path)
        msg = '端末エミュレータでは書き込みを行いません'
        return jsonify({'success': False, 'error': msg, 'message': msg}), 403
    qs = request.query_string.decode('utf-8', 'replace')
    return redirect(screen.prefix_of(sid) + request.path + ('?' + qs if qs else ''))


# ============================================================
# 操作画面
# ============================================================

@bp.route('/')
def index():
    with get_db_cursor() as (cur, conn):
        cur.execute('SELECT id, name FROM user_groups ORDER BY name, id')
        groups = cur.fetchall()
        cur.execute("""SELECT id, full_name, category, affiliation FROM users
                       WHERE deleted_at IS NULL AND is_active = 1 ORDER BY full_name, id""")
        users = cur.fetchall()
    return render_template('terminal_emulator/index.html', groups=groups, users=users, categories=CATEGORIES,
                           dashboard_path=url_for('guest.dashboard'))


@bp.route('/return_to_fujin')
@login_required
def return_to_fujin():
    session.pop('terminal_emulator', None)      # エミュレートを終える（覚えた条件を捨てる）
    return redirect_to_dashboard()


@bp.route('/api/user/<int:user_id>')
def api_user(user_id):
    """実在の人の区分と所属を返す（同じ条件をチェックに写すため）"""
    with get_db_cursor() as (cur, conn):
        cur.execute('SELECT id, full_name, category FROM users WHERE id = %s AND deleted_at IS NULL', (user_id,))
        u = cur.fetchone()
    if not u:
        return jsonify({'success': False, 'error': 'ユーザが見つかりません'}), 404
    from fujinp.user_groups.utils import get_user_group_ids
    return jsonify({'success': True, 'user': u, 'group_ids': list(get_user_group_ids(user_id))})


@bp.route('/api/start', methods=['POST'])
def api_start():
    """条件（区分とグループ）を登録し，その条件の画面の URL を返す"""
    data = request.get_json(silent=True) or {}
    category = data.get('category')
    if category not in dict(CATEGORIES):
        return jsonify({'success': False, 'error': '区分を選んでください'}), 400
    try:
        want = {int(g) for g in data.get('group_ids') or []}
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'グループの指定が不正です'}), 400
    with get_db_cursor() as (cur, conn):
        cur.execute('SELECT id FROM user_groups')
        ids = sorted(want & {r['id'] for r in cur.fetchall()})
    sid = secrets.token_hex(6)
    saved = list(session.get('terminal_emulator') or [])
    saved = (saved + [{'sid': sid, 'c': category, 'g': ids}])[-KEEP:]
    session['terminal_emulator'] = saved
    return jsonify({'success': True, 'sid': sid, 'prefix': screen.prefix_of(sid), 'groups': len(ids)})


# ============================================================
# 画面
# ============================================================

@bp.route('/s/<sid>/', defaults={'rest': ''}, methods=_METHODS)
@bp.route('/s/<sid>/<path:rest>', methods=_METHODS)
def screen_view(sid, rest):
    persona = next((p for p in session.get('terminal_emulator') or [] if p.get('sid') == sid), None)
    if persona is None:
        if request.method != 'GET':
            return jsonify({'success': False, 'error': 'エミュレータの条件が見つかりません'}), 410
        return render_template('terminal_emulator/expired.html'), 410
    return screen.relay(sid, persona)


bp.add_url_rule('/s/<sid>/', endpoint='screen_root', view_func=screen_view, defaults={'rest': ''}, methods=['GET'],
                build_only=True)
