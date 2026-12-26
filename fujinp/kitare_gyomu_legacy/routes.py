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
kitare_gyomu_legacy.routes - 一覧・1回分の表示・種データの読み込み

表 kitare_gyomu_legacy_meetings は，アプリに同梱した
data_for_distribution/meetings_2024_2026.json（種データ）から作る．
表が空なら最初のアクセスで読み込み，admin は「種データを読み直す」で何度でも
上書きできる（id が同じ行を置き換えるだけなので冪等）．
見られるのは admin と，ユーザグループ「北近畿地域連携機構_業務会議」の人．
"""
import datetime
import json
import logging
import os

from pytz import timezone
from flask import render_template, redirect, url_for, flash, session, abort
import mysql.connector

from auth import redirect_to_dashboard
from db import DatabaseConfig
from decorators import login_required
from . import kitare_gyomu_legacy_bp as bp

JST = timezone('Asia/Tokyo')
TABLE = 'kitare_gyomu_legacy_meetings'
SEED = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                    'data_for_distribution', 'meetings_2024_2026.json')
VIEW_GROUP = '北近畿地域連携機構_業務会議'

DDL = """CREATE TABLE IF NOT EXISTS `kitare_gyomu_legacy_meetings` (
  `id` int NOT NULL COMMENT '旧表「グループ会議」の id（旧 URL の meetings/<id>）',
  `group_id` int NOT NULL DEFAULT '3',
  `title` varchar(255) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '会議名',
  `held_at` datetime NOT NULL COMMENT '開催日時',
  `ended_at` datetime DEFAULT NULL COMMENT '終了日時',
  `place` varchar(255) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `kind` varchar(16) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '会議種別（定例・臨時など）',
  `agenda_md` mediumtext COLLATE utf8mb4_unicode_ci COMMENT '議事次第（MD）',
  `minutes_md` mediumtext COLLATE utf8mb4_unicode_ci COMMENT '旧表の議事録欄（そのまま）',
  `note` text COLLATE utf8mb4_unicode_ci COMMENT '取り出しの注記',
  `original_url` varchar(255) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '旧アプリでの URL（今は開けない）',
  `src_created_at` datetime DEFAULT NULL,
  `src_updated_at` datetime DEFAULT NULL,
  `loaded_at` datetime NOT NULL COMMENT 'この表に読み込んだ日時（JST）',
  PRIMARY KEY (`id`),
  KEY `idx_kgl_held` (`held_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='キターレ業務会議レガシーデータ_2024～2026'"""

_ready = False


def now_jst():
    return datetime.datetime.now(JST).replace(tzinfo=None)


def _db():
    return mysql.connector.connect(**DatabaseConfig.default())


def q(sql, args=(), one=False):
    conn = _db()
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute(sql, args)
        rows = cur.fetchall()
        cur.close()
        return (rows[0] if rows else None) if one else rows
    finally:
        conn.close()


def load_seed():
    """種データを表に読み込む（同じ id は置き換え）．戻り値は件数"""
    with open(SEED, encoding='utf-8') as fp:
        doc = json.load(fp)
    now = now_jst()
    conn = _db()
    try:
        cur = conn.cursor()
        for m in doc['meetings']:
            cur.execute(f"REPLACE INTO {TABLE} (id, group_id, title, held_at, ended_at, place, kind, agenda_md, "
                        "minutes_md, note, original_url, src_created_at, src_updated_at, loaded_at) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                        (m['id'], m.get('group_id', 3), m['title'], m['held_at'], m.get('ended_at'),
                         m.get('place'), m.get('kind'), m.get('agenda_md'), m.get('minutes_md'),
                         m.get('note') or None, m.get('original_url'), m.get('src_created_at'),
                         m.get('src_updated_at'), now))
        conn.commit()
        cur.close()
        return len(doc['meetings'])
    finally:
        conn.close()


def ensure_table():
    """表を作り，空なら種データを読み込む（プロセスごとに1回）"""
    global _ready
    if _ready:
        return
    conn = _db()
    try:
        cur = conn.cursor()
        cur.execute(DDL)
        cur.execute(f"SELECT COUNT(*) FROM {TABLE}")
        n = cur.fetchone()[0]
        conn.commit()
        cur.close()
    finally:
        conn.close()
    if not n:
        load_seed()
    _ready = True


def is_admin():
    return session.get('user_category') == 'admin'


def can_view():
    if is_admin():
        return True
    try:
        from ..user_groups.utils import user_is_in_group
        return bool(user_is_in_group(session.get('user_id'), VIEW_GROUP))
    except Exception as e:
        logging.warning('kitare_gyomu_legacy user_is_in_group: %s', e)
        return False


def md_html(text):
    if not text:
        return ''
    try:
        from markdown_converter import process_markdown_for_preview
        return process_markdown_for_preview(text)
    except Exception:
        import html
        return '<pre style="white-space:pre-wrap">' + html.escape(text) + '</pre>'


@bp.route('/return_to_fujin')
def return_to_fujin():
    return redirect_to_dashboard()


@bp.route('/')
@login_required
def index():
    if not can_view():
        abort(403)
    ensure_table()
    rows = q(f"SELECT id, title, held_at, ended_at, place, kind, CHAR_LENGTH(agenda_md) AS alen, note, loaded_at "
             f"FROM {TABLE} ORDER BY held_at")
    return render_template('kitare_gyomu_legacy/index.html', rows=rows, admin=is_admin(),
                           loaded=max((r['loaded_at'] for r in rows), default=None))


@bp.route('/meeting/<int:mid>')
@login_required
def meeting(mid):
    if not can_view():
        abort(403)
    ensure_table()
    m = q(f"SELECT * FROM {TABLE} WHERE id = %s", (mid,), one=True)
    if not m:
        abort(404)
    ids = [r['id'] for r in q(f"SELECT id FROM {TABLE} ORDER BY held_at")]
    i = ids.index(mid)
    return render_template('kitare_gyomu_legacy/meeting.html', m=m,
                           agenda_html=md_html(m['agenda_md']), minutes_html=md_html(m['minutes_md']),
                           prev_id=ids[i - 1] if i > 0 else None, next_id=ids[i + 1] if i + 1 < len(ids) else None)


@bp.route('/reload', methods=['POST'])
@login_required
def reload_seed():
    if not is_admin():
        abort(403)
    ensure_table()
    n = load_seed()
    flash(f'種データから {n} 回分を読み直しました（同じ id の行を置き換えました）', 'ok')
    return redirect(url_for('.index'))
