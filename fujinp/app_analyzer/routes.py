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

"""認可，画面，見取り図の登録・取り出し・削除，グループの逆引き"""

import json
import re
from datetime import datetime, timedelta, timezone

from flask import current_app, jsonify, redirect, render_template, request, session, url_for

from auth import redirect_to_dashboard
from db import get_db_cursor
from . import app_analyzer_bp as bp
from . import groupscan, schema
from .prompt import REQUEST_TEXT

MAX_BYTES = 3 * 1024 * 1024
JST = timezone(timedelta(hours=9))


# ============================================================
# 認可（Blueprint 全体を admin 限定）
# ============================================================

@bp.before_request
def require_admin():
    is_api = '/api/' in request.path
    if not session.get('user_id'):
        if is_api:
            return jsonify({'success': False, 'error': 'ログインが必要です'}), 401
        return redirect(url_for('auth.login', next=request.url))
    if session.get('user_category') != 'admin':
        if is_api:
            return jsonify({'success': False, 'error': '管理者権限が必要です'}), 403
        return redirect(url_for('guest.dashboard'))


# ============================================================
# 画面
# ============================================================

@bp.route('/')
def index():
    return render_template('app_analyzer/index.html', request_text=REQUEST_TEXT)


@bp.route('/return_to_fujin')
def return_to_fujin():
    return redirect_to_dashboard()


# ============================================================
# 見取り図
# ============================================================

@bp.route('/api/maps')
def api_maps():
    with get_db_cursor() as (cur, _conn):
        cur.execute("SELECT m.id, m.app_name, m.display_name, m.created_at, u.full_name AS created_by_name "
                    "FROM app_analyzer_maps m LEFT JOIN users u ON u.id = m.created_by "
                    "ORDER BY m.app_name, m.id DESC")
        rows = cur.fetchall()
    for r in rows:
        r['created_at'] = r['created_at'].strftime('%Y-%m-%d %H:%M') if r['created_at'] else ''
    return jsonify({'success': True, 'maps': rows})


@bp.route('/api/maps', methods=['POST'])
def api_add():
    if (request.content_length or 0) > MAX_BYTES:
        return jsonify({'success': False, 'error': 'ファイルが大きすぎます（3MBまで）'}), 413
    try:
        data = json.loads(request.get_data().decode('utf-8-sig'))
    except (UnicodeDecodeError, ValueError, RecursionError) as e:
        return jsonify({'success': False, 'error': f'JSON として読めません：{e}'}), 400
    errors = schema.check(data)
    if errors:
        return jsonify({'success': False, 'error': '書式に誤りがあるので登録していません', 'errors': errors}), 400
    app = data['app']
    with get_db_cursor() as (cur, conn):
        cur.execute("INSERT INTO app_analyzer_maps (app_name, display_name, content, created_by, created_at) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (app['name'], str(app.get('display_name') or app['name'])[:255],
                     json.dumps(data, ensure_ascii=False), session['user_id'],
                     datetime.now(JST).replace(tzinfo=None, microsecond=0)))
        conn.commit()
        new_id = cur.lastrowid
    return jsonify({'success': True, 'id': new_id})


@bp.route('/api/maps/<int:map_id>')
def api_get(map_id):
    with get_db_cursor() as (cur, _conn):
        cur.execute("SELECT content FROM app_analyzer_maps WHERE id = %s", (map_id,))
        row = cur.fetchone()
    if not row:
        return jsonify({'success': False, 'error': 'この見取り図は見つかりません'}), 404
    data = json.loads(row['content'])
    return jsonify({'success': True, 'map': data, 'live': schema.verify(data, current_app)})


@bp.route('/api/maps/<int:map_id>', methods=['DELETE'])
def api_delete(map_id):
    with get_db_cursor() as (cur, conn):
        cur.execute("DELETE FROM app_analyzer_maps WHERE id = %s", (map_id,))
        conn.commit()
    return jsonify({'success': True})


# ============================================================
# グループの逆引き（見取り図とは独立した機能．2026-12-26）
#   画面が全アプリパッケージを読み，アプリ1本ずつ scan に送る．集まった結果を1件として保存する
# ============================================================

KEEP_REFS = 5
_SITE_HOST_RE = re.compile(r'^(?:https?://)?([^/:]+)', re.I)


def _groups():
    """いまのグループを番号の順に．番号の仕組みがないサイトでは名前の順"""
    with get_db_cursor() as (cur, _conn):
        cur.execute("SELECT id, name FROM user_groups ORDER BY name, id")
        rows = cur.fetchall()
        nos = {}
        try:
            from fujinp.user_groups.stewards import group_no_key, group_no_map
            nos = group_no_map(cur)
            rows.sort(key=lambda r: group_no_key(nos.get(r['id'])))
        except Exception as e:
            current_app.logger.info('app_analyzer: グループ番号を使えません: %s', e)
    return [{'id': r['id'], 'name': r['name'], 'no': nos.get(r['id']) or ''} for r in rows]


@bp.route('/groups')
def groups_page():
    return render_template('app_analyzer/groups.html')


@bp.route('/api/groups/scan', methods=['POST'])
def api_groups_scan():
    pkg = request.get_json(silent=True)
    if not isinstance(pkg, dict):
        return jsonify({'success': False, 'error': 'パッケージを読めません'}), 400
    m = _SITE_HOST_RE.match(str(pkg.get('site_url') or '').strip())
    same_site = not m or m.group(1).lower() == (request.host or '').split(':')[0].lower()
    out = groupscan.scan(pkg, [g['name'] for g in _groups()], use_db=same_site)
    return jsonify({'success': True, 'db': same_site, **out})


@bp.route('/api/groups/refs')
def api_groups_refs():
    with get_db_cursor() as (cur, _conn):
        cur.execute("SELECT content, created_at FROM app_analyzer_group_refs ORDER BY id DESC LIMIT 1")
        row = cur.fetchone()
    return jsonify({'success': True, 'groups': _groups(), 'result': json.loads(row['content']) if row else None,
                    'created_at': row['created_at'].strftime('%Y-%m-%d %H:%M') if row else ''})


@bp.route('/api/groups/refs', methods=['POST'])
def api_groups_save():
    d = request.get_json(silent=True)
    if not isinstance(d, dict) or not isinstance(d.get('apps'), list):
        return jsonify({'success': False, 'error': '結果の形が違います'}), 400
    with get_db_cursor() as (cur, conn):
        cur.execute("INSERT INTO app_analyzer_group_refs (content, created_by, created_at) VALUES (%s, %s, %s)",
                    (json.dumps(d, ensure_ascii=False), session['user_id'],
                     datetime.now(JST).replace(tzinfo=None, microsecond=0)))
        cur.execute("SELECT id FROM app_analyzer_group_refs ORDER BY id DESC LIMIT %s", (KEEP_REFS,))
        oldest = cur.fetchall()[-1]['id']
        cur.execute("DELETE FROM app_analyzer_group_refs WHERE id < %s", (oldest,))
        conn.commit()
    return jsonify({'success': True})
