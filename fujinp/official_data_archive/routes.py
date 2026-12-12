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
official_data_archive routes.py
公式データ集 — 公式テーブルの登録簿管理と読み取り専用ビューア

設計方針:
  - 登録簿テーブル official_data_archive_tables（<owner>$default）に、
    公開対象のSQLテーブル名とその所在DB（default / fujinp / public）を登録する。
  - データへのアクセスは「登録簿に載っているテーブル」のみ許可
    （テーブル名の正規表現検査ではなく、DB照合による許可リスト方式）。
  - 削除は登録簿からの除外のみ。SQLテーブル自体は絶対に DROP しない。
  - 閲覧: users.category が regular / admin
  - 追加: 全体管理者（admin・「公式データ集_管理者」），または「公式データ集_」で始まる
    グループの所属者（自分のグループを管理グループに指定する）
  - 削除・公開／非公開の切り替え・管理画面: 全体管理者のみ
  - 公開状態（is_public）：非公開（準備中）のテーブルは，全体管理者と，そのテーブルの
    管理グループ・更新担当の所属者にだけ見える（2026-12-01 改修）
  - 追加は2通り（2026-12-01 再改修）：データの入った Excel からテーブルを新規作成する
    （型は INT／VARCHAR(n)／TEXT／DATE／DATETIME の5つ．主キーは持たない）か，既存テーブルを登録する．
    FUJIN-P では収集に焦点を当て，整理は FUJIN-T に先送りする
"""
import os
import re
import math
import datetime
import logging

from pytz import timezone
from flask import render_template, request, jsonify, session, redirect, url_for
import mysql.connector

from auth import redirect_to_dashboard
from config import Config
from db import DatabaseConfig
from decorators import login_required
from ..user_groups.utils import user_is_in_group

from . import official_data_archive_bp

JST = timezone('Asia/Tokyo')

# ────────────────────────────────────────────
# 定数
# ────────────────────────────────────────────

# 管理グループの命名規約：
#   まいぐる上で「公式データ集_」で始まる名前のグループが管理グループになる。
#   例：公式データ集_財務、公式データ集_教務 …（小刻みに定義できる）
#   各アイテムには登録時に管理グループを1つ紐づけ、その所属者が管理できる。
GROUP_PREFIX = '公式データ集_'

# 全体管理者グループ（admin カテゴリと同等：全アイテムを管理できる）
GROUP_GLOBAL = '公式データ集_管理者'

# 閲覧を許可する users.category
VIEW_CATEGORIES = ('admin', 'regular')

# アイテムの所在DBの選択肢。キーを登録簿の database_name に保存する。
# 接続情報そのものは db.py に集約されている（実値をここに書かない）。
DB_CHOICES = {
    'default': DatabaseConfig.default,
    'fujinp':  DatabaseConfig.fujinp,
    'public':  DatabaseConfig.public,
}

# テーブル名として許可する文字（追加時の検査。アクセス時は登録簿照合のみ）
# 日本語名・中点（・）を許可し、SQL組み立て上危険な文字だけを禁止する
# （空白・バッククォート・引用符・% ・; ・\ ・. ・/）。長さはMySQL上限の64文字。
TABLE_NAME_RE = re.compile(r'^[^\s`\'\"%;\\./]{1,64}$')

PAGE_LIMIT_MAX = 5000


def get_jst_now():
    """現在の日時をJSTで取得（naive datetime）。INSERT/UPDATEに使う。"""
    return datetime.datetime.now(JST).replace(tzinfo=None)


# ────────────────────────────────────────────
# 権限ヘルパー
# ────────────────────────────────────────────

def _get_user_category(user_id):
    """users.category を返す。"""
    try:
        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT category FROM users WHERE id = %s", (user_id,))
        row = cursor.fetchone()
        return row['category'] if row else None
    except Exception as e:
        logging.error("official_data_archive _get_user_category error: %s", e)
        return None
    finally:
        if 'conn' in locals() and conn.is_connected():
            cursor.close(); conn.close()


def can_view(user_id):
    """閲覧権限：regular 以上。"""
    return _get_user_category(user_id) in VIEW_CATEGORIES


# 構成員の判定はまいぐるの公開APIに任せる。台帳のルールから作られたグループ
# （総務課など）は user_group_memberships に行を持たないため、このテーブルを
# 直接引くと構成員が0人になる。取り込みは初回の呼び出し時に行う
# （起動時の読み込み順に左右されないようにするため）。
_UG_UTILS = None


def _ug(name):
    """まいぐるの utils から関数を取り出す。無ければ None（呼び出し元が従来処理に落ちる）"""
    global _UG_UTILS
    if _UG_UTILS is None:
        try:
            from fujinp.user_groups import utils as _u
        except Exception:
            _u = False
        _UG_UTILS = _u
    return getattr(_UG_UTILS, name, None) if _UG_UTILS else None


def _user_effective_group_ids(user_id):
    """
    ユーザの有効な所属グループID集合。
    まいぐるの get_user_group_ids()（直接メンバー ∪ 台帳のルール由来 − 除外）を使い、
    取得できない場合のみ有効期間つき所属を直接照合する。
    """
    if not user_id:
        return set()
    _fn = _ug('get_user_group_ids')
    if _fn is not None:
        try:
            return set(_fn(user_id))
        except Exception as e:
            logging.error("official_data_archive user_groups.get_user_group_ids: %s", e)
    try:
        now = get_jst_now()
        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor()
        cursor.execute("""
            SELECT group_id FROM user_group_memberships
            WHERE user_id = %s
              AND (valid_from  IS NULL OR valid_from  <= %s)
              AND (valid_until IS NULL OR valid_until >= %s)
        """, (user_id, now, now))
        return {r[0] for r in cursor.fetchall()}
    except Exception as e:
        logging.error("official_data_archive _user_effective_group_ids: %s", e)
        return set()
    finally:
        if 'conn' in locals() and conn.is_connected():
            cursor.close(); conn.close()


def _prefixed_manager_groups():
    """
    名前が GROUP_PREFIX で始まる まいぐるグループ一覧 [{id, name}] を返す。
    これが「管理グループ」の全体集合（全体管理者グループも含む）。
    """
    try:
        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor(dictionary=True)
        # アンダースコアはLIKEのワイルドカードなのでエスケープして前方一致
        pattern = GROUP_PREFIX.replace('\\', '\\\\').replace('_', '\\_') + '%'
        cursor.execute("""
            SELECT id, name FROM user_groups
            WHERE name LIKE %s
            ORDER BY name
        """, (pattern,))
        return cursor.fetchall()
    except Exception as e:
        logging.error("official_data_archive _prefixed_manager_groups: %s", e)
        return []
    finally:
        if 'conn' in locals() and conn.is_connected():
            cursor.close(); conn.close()


def _global_group_id():
    """全体管理者グループ（GROUP_GLOBAL）の id。無ければ None。"""
    try:
        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM user_groups WHERE name = %s ORDER BY id LIMIT 1",
                       (GROUP_GLOBAL,))
        row = cursor.fetchone()
        return row[0] if row else None
    except Exception as e:
        logging.error("official_data_archive _global_group_id: %s", e)
        return None
    finally:
        if 'conn' in locals() and conn.is_connected():
            cursor.close(); conn.close()


def is_global_manager(user_id):
    """
    全体管理者：admin カテゴリ、または GROUP_GLOBAL の所属者。
    所属の判定は他の判定（user_manage_groups など）と同じ
    _user_effective_group_ids（台帳のルール由来の所属を含む）を使い，
    判定がずれないようにする。念のため user_is_in_group も併用する。
    """
    if not user_id:
        return False
    if _get_user_category(user_id) == 'admin':
        return True
    gid = _global_group_id()
    if gid is not None and gid in _user_effective_group_ids(user_id):
        return True
    try:
        return bool(user_is_in_group(user_id, GROUP_GLOBAL))
    except Exception as e:
        logging.warning("official_data_archive is_global_manager: %s", e)
        return False


def user_manage_groups(user_id):
    """
    ユーザが担当できる管理グループ [{id, name}] を返す。
    全体管理者は全管理グループ、そうでなければ所属する管理グループのみ。
    """
    groups = _prefixed_manager_groups()
    if is_global_manager(user_id):
        return groups
    eff = _user_effective_group_ids(user_id)
    return [g for g in groups if g['id'] in eff]


def can_add(user_id):
    """追加権限：全体管理者、またはいずれかの管理グループの所属者。"""
    return is_global_manager(user_id) or bool(user_manage_groups(user_id))


def can_see_item(user_id, item, is_global=None, eff=None):
    """
    公式テーブルを見られるか。公開中なら閲覧者全員。
    非公開（準備中）なら全体管理者と，そのテーブルの管理グループ・
    更新担当（未設定なら管理グループ）の所属者だけ。
    item は is_public・manager_group_id・updater_group_id を持つ dict。
    """
    if item.get('is_public', 1):
        return True
    if is_global is None:
        is_global = is_global_manager(user_id)
    if is_global:
        return True
    if eff is None:
        eff = _user_effective_group_ids(user_id)
    gids = {item.get('manager_group_id'),
            item.get('updater_group_id') or item.get('manager_group_id')}
    gids.discard(None)
    return bool(gids & eff)


# ────────────────────────────────────────────
# 登録簿ヘルパー
# ────────────────────────────────────────────

def _registry_lookup(table_name, database_name):
    """
    登録簿に (database_name, table_name) のアイテムがあるか照合する。
    あれば登録行（dict）、なければ None。
    データアクセス可否は必ずこの照合で判定する（許可リスト方式）。
    """
    try:
        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
            SELECT id, table_name, database_name, display_name, note,
                   is_public, manager_group_id, updater_group_id
            FROM official_data_archive_tables
            WHERE table_name = %s AND database_name = %s
            LIMIT 1
        """, (table_name, database_name))
        return cursor.fetchone()
    except Exception as e:
        logging.error("official_data_archive _registry_lookup error: %s", e)
        return None
    finally:
        if 'conn' in locals() and conn.is_connected():
            cursor.close(); conn.close()


def _table_exists(table_name, database_name):
    """
    指定DBに実テーブルが存在するか information_schema で確認する。
    追加（登録）時の検査に使う。
    """
    try:
        conn = mysql.connector.connect(**DB_CHOICES[database_name]())
        cursor = conn.cursor()
        cursor.execute("""
            SELECT COUNT(*) FROM information_schema.tables
            WHERE table_schema = DATABASE() AND table_name = %s
        """, (table_name,))
        return cursor.fetchone()[0] > 0
    except Exception as e:
        logging.error("official_data_archive _table_exists error: %s", e)
        return False
    finally:
        if 'conn' in locals() and conn.is_connected():
            cursor.close(); conn.close()


def safe_val(v):
    """JSONで返せる値に変換する（日時3層ルール：バックエンドで文字列化）。"""
    if v is None:
        return None
    if isinstance(v, (datetime.datetime, datetime.date)):
        return v.isoformat()
    if isinstance(v, datetime.timedelta):
        s = int(v.total_seconds())
        return f"{s//3600:02d}:{(s%3600)//60:02d}"
    if isinstance(v, bytes):
        return v.decode('utf-8', errors='replace')
    return v


# ────────────────────────────────────────────
# 画面
# ────────────────────────────────────────────

@official_data_archive_bp.route('/')
@login_required
def index():
    """公式データ集メイン画面（2ペインビューア）。"""
    user_id = session.get('user_id')
    if not can_view(user_id):
        return redirect_to_dashboard()
    return render_template('official_data_archive/index.html')


# ────────────────────────────────────────────
# API: 公式テーブル一覧
# ────────────────────────────────────────────

@official_data_archive_bp.route('/api/tables', methods=['GET'])
@login_required
def api_tables():
    """
    登録簿の一覧を返す。各アイテムに行数（row_count）と
    呼び出しユーザの管理可否（can_manage：全体管理者、または
    そのアイテムの管理グループ所属者）を付ける。
    あわせて追加可否（can_add）と、ユーザが指定できる管理グループ
    一覧（manage_groups）も返し、フロントは追加・削除UIの表示判定に使う。
    """
    user_id = session.get('user_id')
    if not can_view(user_id):
        return jsonify({'success': False, 'error': '権限がありません'}), 403
    try:
        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
            SELECT t.id, t.table_name, t.database_name,
                   t.display_name, t.note, t.manager_group_id,
                   t.updater_group_id, t.is_public,
                   g.name AS manager_group_name
            FROM official_data_archive_tables t
            LEFT JOIN user_groups g ON t.manager_group_id = g.id
            ORDER BY COALESCE(t.display_name, t.table_name)
        """)
        tables = cursor.fetchall()
        cursor.close(); conn.close()

        # ユーザの管理範囲（アイテムごとの can_manage 判定用）
        is_global = is_global_manager(user_id)
        my_groups = user_manage_groups(user_id)
        my_group_ids = {g['id'] for g in my_groups}
        # 非公開（準備中）のテーブルは，見てよい人にだけ出す
        eff = set() if is_global else _user_effective_group_ids(user_id)
        tables = [t for t in tables if can_see_item(user_id, t, is_global, eff)]
        for t in tables:
            t['is_public'] = bool(t['is_public'])
            t['can_manage'] = bool(
                is_global or (t['manager_group_id'] in my_group_ids
                              if t['manager_group_id'] else False))

        # 行数はDBごとにまとめて取得する（接続を最小限に）
        by_db = {}
        for t in tables:
            by_db.setdefault(t['database_name'], []).append(t)
        for db_key, items in by_db.items():
            if db_key not in DB_CHOICES:
                for t in items:
                    t['row_count'] = None
                continue
            try:
                db_conn = mysql.connector.connect(**DB_CHOICES[db_key]())
                db_cur = db_conn.cursor()
                for t in items:
                    try:
                        db_cur.execute(
                            "SELECT COUNT(*) FROM `%s`" % t['table_name'])
                        t['row_count'] = db_cur.fetchone()[0]
                    except Exception as e:
                        logging.warning(
                            "official_data_archive row_count error %s.%s: %s",
                            db_key, t['table_name'], e)
                        t['row_count'] = None
                db_cur.close(); db_conn.close()
            except Exception as e:
                logging.error("official_data_archive db connect (%s): %s",
                              db_key, e)
                for t in items:
                    t['row_count'] = None

        return jsonify({
            'success': True,
            'tables': tables,
            'can_add': can_add(user_id),
            'is_global': is_global,
            'manage_groups': my_groups,
            'db_choices': list(DB_CHOICES.keys()),
        })
    except Exception as e:
        logging.error("api_tables error: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500


# ────────────────────────────────────────────
# API: アイテムの追加・削除（管理者）
# ────────────────────────────────────────────

@official_data_archive_bp.route('/api/tables/add', methods=['POST'])
@login_required
def api_table_add():
    """
    公式テーブルへアイテム（SQLテーブル）を追加する。
    リクエスト: {
        "table_name":       "T_10_01",    # 必須（英数字とアンダースコア）
        "database_name":    "fujinp",     # 必須（default / fujinp / public）
        "manager_group_id": 12,           # 管理グループ（まいぐる user_groups.id）
                                          #   全体管理者のみ null（＝全体管理者専管）可
        "display_name":     "（任意）表示名",
        "note":             "（任意）説明"
    }
    管理グループは「公式データ集_」で始まる まいぐるグループから選ぶ。
    全体管理者以外は、自分が所属する管理グループしか指定できない。
    実テーブルの存在を確認してから登録する。
    """
    user_id = session.get('user_id')
    if not can_add(user_id):
        return jsonify({'success': False, 'error': '管理権限がありません'}), 403
    try:
        data          = request.json or {}
        table_name    = (data.get('table_name') or '').strip()
        database_name = (data.get('database_name') or '').strip()
        display_name  = (data.get('display_name') or '').strip() or None
        note          = (data.get('note') or '').strip() or None
        manager_group_id = data.get('manager_group_id') or None

        if not TABLE_NAME_RE.match(table_name):
            return jsonify({'success': False,
                            'error': 'テーブル名に使えない文字があります'
                                     '（空白や ` \' " % ; \\ . / は不可．'
                                     '64文字以内）'}), 400
        if database_name not in DB_CHOICES:
            return jsonify({'success': False,
                            'error': 'データベースの指定が不正です'}), 400

        # ── 管理グループの検証 ──
        is_global = is_global_manager(user_id)
        allowed_ids = {g['id'] for g in user_manage_groups(user_id)}
        if manager_group_id is None:
            # 管理グループなし＝全体管理者専管。全体管理者のみ許可。
            if not is_global:
                return jsonify({'success': False,
                                'error': '管理グループを指定してください'}), 400
        else:
            try:
                manager_group_id = int(manager_group_id)
            except (TypeError, ValueError):
                return jsonify({'success': False,
                                'error': '管理グループの指定が不正です'}), 400
            if manager_group_id not in allowed_ids:
                return jsonify({'success': False,
                                'error': '指定できない管理グループです'
                                         '（所属していないか、'
                                         f'「{GROUP_PREFIX}」で始まる'
                                         'グループではありません）'}), 403

        if _registry_lookup(table_name, database_name):
            return jsonify({'success': False,
                            'error': f'{database_name} の {table_name} は'
                                     'すでに登録されています'}), 400
        if not _table_exists(table_name, database_name):
            return jsonify({'success': False,
                            'error': f'{database_name} に {table_name} という'
                                     'テーブルが見つかりません'}), 404

        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO official_data_archive_tables
                (table_name, database_name, display_name, note,
                 manager_group_id, created_by, created_at, is_public)
            VALUES (%s, %s, %s, %s, %s, %s, %s, 0)
        """, (table_name, database_name, display_name, note,
              manager_group_id, user_id, get_jst_now()))
        conn.commit()
        new_id = cursor.lastrowid
        return jsonify({'success': True, 'id': new_id})
    except Exception as e:
        logging.error("api_table_add error: %s", e)
        if 'conn' in locals():
            conn.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        if 'conn' in locals() and conn.is_connected():
            cursor.close(); conn.close()


@official_data_archive_bp.route('/api/tables/delete', methods=['POST'])
@login_required
def api_table_delete():
    """
    公式テーブルからアイテムを削除する。
    リクエスト: { "id": 登録簿のid }
    削除できるのは全体管理者、またはそのアイテムの管理グループ所属者。
    ※ 登録簿からの除外のみ。SQLテーブル自体は絶対に DROP しない。
    """
    user_id = session.get('user_id')
    try:
        data    = request.json or {}
        item_id = data.get('id')
        if not item_id:
            return jsonify({'success': False, 'error': 'idが必要です'}), 400

        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
            SELECT id, manager_group_id FROM official_data_archive_tables
            WHERE id = %s
        """, (item_id,))
        item = cursor.fetchone()
        if not item:
            return jsonify({'success': False,
                            'error': '対象のアイテムが見つかりません'}), 404

        # ── アイテム単位の権限判定 ──
        if not is_global_manager(user_id):
            my_ids = {g['id'] for g in user_manage_groups(user_id)}
            if not (item['manager_group_id']
                    and item['manager_group_id'] in my_ids):
                return jsonify({'success': False,
                                'error': 'このアイテムの管理権限が'
                                         'ありません'}), 403

        cursor.execute(
            "DELETE FROM official_data_archive_tables WHERE id = %s",
            (item_id,))
        conn.commit()
        return jsonify({'success': True})
    except Exception as e:
        logging.error("api_table_delete error: %s", e)
        if 'conn' in locals():
            conn.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        if 'conn' in locals() and conn.is_connected():
            cursor.close(); conn.close()


# ────────────────────────────────────────────
# API: テーブルデータ（読み取り専用）
# ────────────────────────────────────────────

@official_data_archive_bp.route('/api/data', methods=['GET'])
@login_required
def api_data():
    """
    登録済みテーブルのデータをページ単位で返す。
    パラメータ: table, db, limit（最大5000）, offset
    アクセス可否は登録簿照合のみで判定する（許可リスト方式）。
    """
    user_id = session.get('user_id')
    if not can_view(user_id):
        return jsonify({'success': False, 'error': '権限がありません'}), 403

    table_name    = request.args.get('table', '').strip()
    database_name = request.args.get('db', '').strip()
    limit  = min(int(request.args.get('limit', 500)), PAGE_LIMIT_MAX)
    offset = max(int(request.args.get('offset', 0)), 0)

    if not table_name or database_name not in DB_CHOICES:
        return jsonify({'success': False,
                        'error': 'テーブル名とデータベースが必要です'}), 400
    reg = _registry_lookup(table_name, database_name)
    if not reg or not can_see_item(user_id, reg):
        return jsonify({'success': False,
                        'error': 'アクセス不可: ' + table_name}), 403

    try:
        conn = mysql.connector.connect(**DB_CHOICES[database_name]())
        cursor = conn.cursor(dictionary=True)

        cursor.execute("SHOW COLUMNS FROM `%s`" % table_name)
        columns = [c['Field'] for c in cursor.fetchall()]

        cursor.execute("SELECT COUNT(*) AS cnt FROM `%s`" % table_name)
        total_count = cursor.fetchone()['cnt']

        cursor.execute(
            "SELECT * FROM `%s` LIMIT %%s OFFSET %%s" % table_name,
            (limit, offset))
        rows = cursor.fetchall()

        serialized = [{k: safe_val(v) for k, v in row.items()}
                      for row in rows]

        return jsonify({
            'success'      : True,
            'table'        : table_name,
            'columns'      : columns,
            'rows'         : serialized,
            'total_count'  : total_count,
            'fetched_count': len(rows),
            'offset'       : offset,
            'limit'        : limit,
        })
    except Exception as e:
        logging.error("api_data error: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        if 'conn' in locals() and conn.is_connected():
            cursor.close(); conn.close()


# ────────────────────────────────────────────
# API: XLSXダウンロード
# ────────────────────────────────────────────

@official_data_archive_bp.route('/api/download', methods=['GET'])
@login_required
def api_download():
    """登録済みテーブルを全件XLSXでダウンロードする。"""
    import io
    import openpyxl
    from openpyxl.styles import PatternFill, Font
    from flask import send_file

    user_id = session.get('user_id')
    if not can_view(user_id):
        return jsonify({'success': False, 'error': '権限がありません'}), 403

    table_name    = request.args.get('table', '').strip()
    database_name = request.args.get('db', '').strip()
    if not table_name or database_name not in DB_CHOICES:
        return jsonify({'success': False,
                        'error': 'テーブル名とデータベースが必要です'}), 400
    reg = _registry_lookup(table_name, database_name)
    if not reg or not can_see_item(user_id, reg):
        return jsonify({'success': False, 'error': 'アクセス不可'}), 403

    try:
        conn = mysql.connector.connect(**DB_CHOICES[database_name]())
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT * FROM `%s`" % table_name)
        rows = cursor.fetchall()
        columns = ([d[0] for d in cursor.description]
                   if cursor.description else [])
        cursor.close(); conn.close()

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = table_name[:31]  # シート名は31文字まで

        ws.append(columns)
        for row in rows:
            ws.append([
                (v.isoformat() if isinstance(v, (datetime.datetime,
                                                 datetime.date))
                 else (f"{int(v.total_seconds())//3600:02d}:"
                       f"{(int(v.total_seconds())%3600)//60:02d}"
                       if isinstance(v, datetime.timedelta)
                       else (v.decode('utf-8', errors='replace')
                             if isinstance(v, bytes) else v)))
                for v in [row[c] for c in columns]
            ])

        header_fill = PatternFill('solid', fgColor='1A3A5C')
        header_font = Font(color='FFFFFF', bold=True)
        for cell in ws[1]:
            cell.fill = header_fill
            cell.font = header_font

        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        return send_file(
            buf,
            mimetype='application/vnd.openxmlformats-officedocument'
                     '.spreadsheetml.sheet',
            as_attachment=True,
            download_name=f"{table_name}.xlsx")
    except Exception as e:
        logging.error("api_download error: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500


# ────────────────────────────────────────────
# 指標ビュー
#   保存されたSELECT文による動的ビュー。
#   1行＝（指標名, SQLクエリ, 表示順位数）のタプル。
#   クエリは fujinp DB（公式テーブルの所在）に対する
#   単文のSELECTのみ実行を許可する（読み取り専用の建付けを守る）。
# ────────────────────────────────────────────

INDICATOR_DB        = 'fujinp'   # クエリ実行先（DB_CHOICES のキー）
INDICATOR_MAX_ROWS  = 1000       # 実行結果の最大行数
INDICATOR_PREVIEW_ROWS = 200     # 試し実行の最大行数


def _validate_select(query):
    """
    指標ビューのSQLクエリを検査する。
    許可：単文のSELECTのみ。
    戻り値 (正規化済みクエリ, None) または (None, エラーメッセージ)。
    """
    q = (query or '').strip()
    # 末尾のセミコロンは1つだけ許して落とす
    if q.endswith(';'):
        q = q[:-1].rstrip()
    if not q:
        return None, 'SQLクエリが空です'
    if ';' in q:
        return None, 'セミコロンを含む複文は実行できません（単文のSELECTのみ）'
    if not re.match(r'^select\b', q, flags=re.IGNORECASE):
        return None, 'SELECT文のみ実行できます'
    low = q.lower()
    for bad in ('into outfile', 'into dumpfile'):
        if bad in low:
            return None, f'許可されない構文が含まれています：{bad}'
    # 2026-10-26 セキュリティ改修（R-4）：読めるのは登録簿に載った公式テーブルだけにする
    err = _check_query_scope(q)
    if err:
        return None, err
    return q, None


# ── 指標クエリの読み取り範囲の検査（2026-10-26 R-4）──
#   旧版は SELECT で始まりさえすれば，users など同じDBの任意の表，他のDB
#   （fujinp$default.users のような修飾），information_schema，LOAD_FILE()・SLEEP() 等が通った．
#   ここでは文字列リテラルとコメントを除いた本文を調べ，
#     ・危険な関数・システムスキーマ・他DBの修飾（$ を含む名前）・INTO・ロック句を拒否し，
#     ・クエリに現れる名前のうち「実行先DBに実在するが登録簿に載っていない表」の名前があれば拒否する．
#   表を読むには名前を書くしかないので，名前の照合で読み取り範囲を登録簿に閉じ込められる．
#   （列名がたまたま未登録の表と同名だと誤って拒否されるが，安全側に倒す）
_Q_STRIP_RE = re.compile(
    r"'(?:[^'\\]|\\.|'')*'"          # '...'
    r'|"(?:[^"\\]|\\.|"")*"'         # "..."
    r'|/\*.*?\*/'                      # /* ... */
    r'|(?:--\s|#)[^\n]*',               # -- ... / # ...
    re.S)
_Q_DENY_RE = re.compile(
    r'\b(load_file|sleep|benchmark|get_lock|release_lock|release_all_locks|is_free_lock|'
    r'is_used_lock|master_pos_wait|source_pos_wait|sys_exec|sys_eval|load_data)\s*\('
    r'|`?\b(information_schema|performance_schema|mysql|sys)\b`?\s*\.'
    r'|\binto\b|\bfor\s+update\b|\block\s+in\s+share\s+mode\b|\bfor\s+share\b'
    r'|\bhandler\b|\bprocedure\b',
    re.I)
_Q_IDENT_RE = re.compile(r'`([^`]+)`|([0-9A-Za-z_$\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff\uff00-\uffef]+)')
_scope_cache = {'at': 0.0, 'forbidden': None}
_SCOPE_TTL = 5    # 登録簿の追加直後でも待たずに使えるよう短く保つ


def _forbidden_tables():
    """実行先DBにあって登録簿に載っていない表の名前（小文字）の集合。5秒キャッシュ。"""
    import time
    now = time.time()
    if _scope_cache['forbidden'] is not None and now - _scope_cache['at'] < _SCOPE_TTL:
        return _scope_cache['forbidden']
    conn = mysql.connector.connect(**DB_CHOICES[INDICATOR_DB]())
    try:
        cur = conn.cursor()
        cur.execute("SHOW TABLES")
        actual = {r[0] for r in cur.fetchall()}
        cur.close()
    finally:
        conn.close()
    conn = mysql.connector.connect(**DatabaseConfig.default())
    try:
        cur = conn.cursor()
        cur.execute("SELECT table_name FROM official_data_archive_tables "
                    "WHERE database_name = %s", (INDICATOR_DB,))
        registered = {r[0].lower() for r in cur.fetchall()}
        cur.close()
    finally:
        conn.close()
    forbidden = {t.lower() for t in actual} - registered
    _scope_cache.update(at=now, forbidden=forbidden)
    return forbidden


def _check_query_scope(q):
    """読み取り範囲の検査。問題があればエラーメッセージ，なければ None。"""
    # MySQL は /*! ... */ の中身を実行する（バージョン付きコメント）．コメントとして
    # 読み飛ばすと検査をすり抜けるので，この形は使わせない．
    if '/*!' in q:
        return 'バージョン付きコメント（/*! … */）は使えません'
    body = _Q_STRIP_RE.sub(' ', q)
    m = _Q_DENY_RE.search(body)
    if m:
        return '許可されない構文・関数が含まれています：' + m.group(0).strip()
    if '$' in body:
        return '他のデータベースを指す名前は使えません（登録簿の公式テーブルだけを読めます）'
    try:
        forbidden = _forbidden_tables()
    except Exception as e:
        logging.error("official_data_archive _forbidden_tables: %s", e)
        return '読み取り範囲を確認できないため実行しません'
    for a, b in _Q_IDENT_RE.findall(body):
        name = (a or b).lower()
        if name in forbidden:
            return f'登録簿に載っていないテーブルは読めません：{a or b}'
    # 二重引用符を名前として扱う設定（ANSI_QUOTES）への備え：
    # "..." の中身がそのまま未登録の表の名前なら拒否する
    for lit in re.findall(r'"((?:[^"\\]|\\.|"")*)"', q):
        if lit.lower() in forbidden:
            return f'登録簿に載っていないテーブルは読めません：{lit}'
    return None


def _run_indicator_query(query, max_rows):
    """
    検査済みクエリを INDICATOR_DB で実行し、
    (columns, rows(serialized), truncated) を返す。例外は呼び出し側で処理。
    """
    conn = mysql.connector.connect(**DB_CHOICES[INDICATOR_DB]())
    try:
        cursor = conn.cursor(dictionary=True)
        cursor.execute(query)
        columns = ([d[0] for d in cursor.description]
                   if cursor.description else [])
        rows = cursor.fetchmany(max_rows + 1)
        truncated = len(rows) > max_rows
        rows = rows[:max_rows]
        serialized = [{k: safe_val(v) for k, v in row.items()}
                      for row in rows]
        return columns, serialized, truncated
    finally:
        if conn.is_connected():
            cursor.close(); conn.close()


def _get_indicator(iv_id):
    """指標ビュー1件を取得（管理グループ名つき）。なければ None。"""
    try:
        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
            SELECT v.id, v.name, v.query, v.sort_order, v.chart_type,
                   v.manager_group_id, g.name AS manager_group_name
            FROM official_data_archive_indicator_views v
            LEFT JOIN user_groups g ON v.manager_group_id = g.id
            WHERE v.id = %s
        """, (iv_id,))
        return cursor.fetchone()
    except Exception as e:
        logging.error("official_data_archive _get_indicator: %s", e)
        return None
    finally:
        if 'conn' in locals() and conn.is_connected():
            cursor.close(); conn.close()


def _can_manage_item(user_id, manager_group_id):
    """アイテム単位の管理可否（公式テーブル・指標ビュー共通の判定）。"""
    if is_global_manager(user_id):
        return True
    if not manager_group_id:
        return False
    my_ids = {g['id'] for g in user_manage_groups(user_id)}
    return manager_group_id in my_ids


@official_data_archive_bp.route('/api/indicators', methods=['GET'])
@login_required
def api_indicators():
    """
    指標ビュー一覧を表示順位（sort_order 昇順、同順位は名前順）で返す。
    各アイテムに can_manage を付け、追加可否（can_add）と
    指定できる管理グループ一覧（manage_groups）も返す。
    """
    user_id = session.get('user_id')
    if not can_view(user_id):
        return jsonify({'success': False, 'error': '権限がありません'}), 403
    try:
        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
            SELECT v.id, v.name, v.query, v.sort_order, v.chart_type,
                   v.manager_group_id, g.name AS manager_group_name
            FROM official_data_archive_indicator_views v
            LEFT JOIN user_groups g ON v.manager_group_id = g.id
            ORDER BY v.sort_order, v.name
        """)
        views = cursor.fetchall()
        cursor.close(); conn.close()

        is_global = is_global_manager(user_id)
        my_groups = user_manage_groups(user_id)
        my_group_ids = {g['id'] for g in my_groups}
        for v in views:
            v['can_manage'] = bool(
                is_global or (v['manager_group_id'] in my_group_ids
                              if v['manager_group_id'] else False))
            # DECIMAL は Decimal で返るため JSON 化できるよう float に正規化
            if v.get('sort_order') is not None:
                v['sort_order'] = float(v['sort_order'])

        return jsonify({
            'success': True,
            'views': views,
            'can_add': can_add(user_id),
            'is_global': is_global,
            'manage_groups': my_groups,
        })
    except Exception as e:
        logging.error("api_indicators error: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500


@official_data_archive_bp.route('/api/indicators/run', methods=['GET'])
@login_required
def api_indicator_run():
    """
    登録済み指標ビューのクエリを実行し、結果を返す。
    パラメータ: id
    """
    user_id = session.get('user_id')
    if not can_view(user_id):
        return jsonify({'success': False, 'error': '権限がありません'}), 403
    iv = _get_indicator(request.args.get('id', type=int))
    if not iv:
        return jsonify({'success': False,
                        'error': '指標ビューが見つかりません'}), 404
    query, err = _validate_select(iv['query'])
    if err:
        return jsonify({'success': False, 'error': err}), 400
    try:
        columns, rows, truncated = _run_indicator_query(
            query, INDICATOR_MAX_ROWS)
        return jsonify({
            'success': True,
            'id': iv['id'],
            'name': iv['name'],
            'query': iv['query'],
            'chart_type': iv.get('chart_type') or 'bar',
            'columns': columns,
            'rows': rows,
            'truncated': truncated,
        })
    except Exception as e:
        logging.error("api_indicator_run error (id=%s): %s",
                      iv.get('id'), e)
        return jsonify({'success': False,
                        'error': f'クエリ実行エラー：{e}'}), 400


@official_data_archive_bp.route('/api/indicators/preview', methods=['POST'])
@login_required
def api_indicator_preview():
    """
    試し実行（保存前のプレビュー）。管理者のみ。
    リクエスト: { "query": "SELECT ..." }
    """
    user_id = session.get('user_id')
    if not can_add(user_id):
        return jsonify({'success': False, 'error': '管理権限がありません'}), 403
    data = request.json or {}
    query, err = _validate_select(data.get('query'))
    if err:
        return jsonify({'success': False, 'error': err}), 400
    try:
        columns, rows, truncated = _run_indicator_query(
            query, INDICATOR_PREVIEW_ROWS)
        return jsonify({'success': True, 'columns': columns,
                        'rows': rows, 'truncated': truncated})
    except Exception as e:
        return jsonify({'success': False,
                        'error': f'クエリ実行エラー：{e}'}), 400


@official_data_archive_bp.route('/api/indicators/save', methods=['POST'])
@login_required
def api_indicator_save():
    """
    指標ビューの追加・編集。
    リクエスト: {
        "id":               null=新規 / 既存id=編集,
        "name":             "指標名",          # 必須
        "query":            "SELECT ...",      # 必須（単文SELECT）
        "sort_order":       10.5,              # 表示順位数（小さいほど上位）
                                               #   8桁整数部＋3桁小数部
                                               #   範囲 0〜99999999.999、小数第3位まで
        "chart_type":       "bar" / "line",    # グラフ種別（省略時 bar）
        "manager_group_id": 12                 # 公式テーブルと同じ規約
    }
    """
    user_id = session.get('user_id')
    if not can_add(user_id):
        return jsonify({'success': False, 'error': '管理権限がありません'}), 403
    try:
        data  = request.json or {}
        iv_id = data.get('id') or None
        name  = (data.get('name') or '').strip()
        manager_group_id = data.get('manager_group_id') or None
        # 表示順位数：8桁整数部＋3桁小数部の小数。
        # DECIMAL(11,3) に格納するため、桁あふれ・小数桁超過を検査する。
        try:
            sort_order = float(data.get('sort_order', 100))
        except (TypeError, ValueError):
            return jsonify({'success': False,
                            'error': '表示順位数は数値で指定してください'}), 400
        if not math.isfinite(sort_order):
            return jsonify({'success': False,
                            'error': '表示順位数は数値で指定してください'}), 400
        # 小数第3位までに丸めてから範囲・桁を検査
        sort_order = round(sort_order, 3)
        if not (0 <= sort_order <= 99999999.999):
            return jsonify({'success': False,
                            'error': '表示順位数は0〜99999999.999の範囲で'
                                     '指定してください'}), 400

        chart_type = (data.get('chart_type') or 'bar').strip().lower()
        if chart_type not in ('bar', 'line'):
            chart_type = 'bar'

        if not name:
            return jsonify({'success': False,
                            'error': '指標名を入力してください'}), 400
        query, err = _validate_select(data.get('query'))
        if err:
            return jsonify({'success': False, 'error': err}), 400

        # ── 管理グループの検証（公式テーブルの追加と同じ規則） ──
        is_global = is_global_manager(user_id)
        allowed_ids = {g['id'] for g in user_manage_groups(user_id)}
        if manager_group_id is None:
            if not is_global:
                return jsonify({'success': False,
                                'error': '管理グループを指定してください'}), 400
        else:
            try:
                manager_group_id = int(manager_group_id)
            except (TypeError, ValueError):
                return jsonify({'success': False,
                                'error': '管理グループの指定が不正です'}), 400
            if manager_group_id not in allowed_ids:
                return jsonify({'success': False,
                                'error': '指定できない管理グループです'}), 403

        now  = get_jst_now()
        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor(dictionary=True)

        if iv_id:
            # ── 編集：対象アイテムの管理権限を確認 ──
            cursor.execute("""
                SELECT manager_group_id
                FROM official_data_archive_indicator_views WHERE id = %s
            """, (iv_id,))
            row = cursor.fetchone()
            if not row:
                return jsonify({'success': False,
                                'error': '指標ビューが見つかりません'}), 404
            if not _can_manage_item(user_id, row['manager_group_id']):
                return jsonify({'success': False,
                                'error': 'この指標ビューの管理権限が'
                                         'ありません'}), 403
            cursor.execute("""
                UPDATE official_data_archive_indicator_views
                SET name=%s, query=%s, sort_order=%s, chart_type=%s,
                    manager_group_id=%s, updated_by=%s, updated_at=%s
                WHERE id=%s
            """, (name, query, sort_order, chart_type, manager_group_id,
                  user_id, now, iv_id))
            conn.commit()
            return jsonify({'success': True, 'id': iv_id})
        else:
            cursor.execute("""
                INSERT INTO official_data_archive_indicator_views
                    (name, query, sort_order, chart_type, manager_group_id,
                     created_by, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
            """, (name, query, sort_order, chart_type, manager_group_id,
                  user_id, now))
            conn.commit()
            return jsonify({'success': True, 'id': cursor.lastrowid})
    except Exception as e:
        logging.error("api_indicator_save error: %s", e)
        if 'conn' in locals():
            conn.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        if 'conn' in locals() and conn.is_connected():
            cursor.close(); conn.close()


@official_data_archive_bp.route('/api/indicators/chart_type', methods=['POST'])
@login_required
def api_indicator_chart_type():
    """
    グラフ種別（棒／折れ線）だけを更新する軽量エンドポイント。
    リクエスト: { "id": 指標ビューのid, "chart_type": "bar" / "line" }
    管理権限のある利用者の選択のみ保存する（権限がなければ 403）。
    """
    user_id = session.get('user_id')
    if not can_view(user_id):
        return jsonify({'success': False, 'error': '権限がありません'}), 403
    data = request.json or {}
    iv = _get_indicator(data.get('id'))
    if not iv:
        return jsonify({'success': False,
                        'error': '指標ビューが見つかりません'}), 404
    if not _can_manage_item(user_id, iv.get('manager_group_id')):
        return jsonify({'success': False,
                        'error': 'この指標ビューの管理権限がありません'}), 403
    chart_type = (data.get('chart_type') or '').strip().lower()
    if chart_type not in ('bar', 'line'):
        return jsonify({'success': False,
                        'error': 'グラフ種別の指定が不正です'}), 400
    try:
        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor()
        cursor.execute("""
            UPDATE official_data_archive_indicator_views
            SET chart_type=%s, updated_by=%s, updated_at=%s
            WHERE id=%s
        """, (chart_type, user_id, get_jst_now(), iv['id']))
        conn.commit()
        return jsonify({'success': True, 'id': iv['id'],
                        'chart_type': chart_type})
    except Exception as e:
        logging.error("api_indicator_chart_type error: %s", e)
        if 'conn' in locals():
            conn.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        if 'conn' in locals() and conn.is_connected():
            cursor.close(); conn.close()


@official_data_archive_bp.route('/api/indicators/delete', methods=['POST'])
@login_required
def api_indicator_delete():
    """
    指標ビューの削除。全体管理者またはアイテムの管理グループ所属者のみ。
    リクエスト: { "id": 指標ビューのid }
    """
    user_id = session.get('user_id')
    try:
        data  = request.json or {}
        iv_id = data.get('id')
        if not iv_id:
            return jsonify({'success': False, 'error': 'idが必要です'}), 400

        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
            SELECT manager_group_id
            FROM official_data_archive_indicator_views WHERE id = %s
        """, (iv_id,))
        row = cursor.fetchone()
        if not row:
            return jsonify({'success': False,
                            'error': '指標ビューが見つかりません'}), 404
        if not _can_manage_item(user_id, row['manager_group_id']):
            return jsonify({'success': False,
                            'error': 'この指標ビューの管理権限がありません'}), 403
        cursor.execute(
            "DELETE FROM official_data_archive_indicator_views WHERE id=%s",
            (iv_id,))
        conn.commit()
        return jsonify({'success': True})
    except Exception as e:
        logging.error("api_indicator_delete error: %s", e)
        if 'conn' in locals():
            conn.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        if 'conn' in locals() and conn.is_connected():
            cursor.close(); conn.close()


@official_data_archive_bp.route('/api/indicators/download', methods=['GET'])
@login_required
def api_indicator_download():
    """指標ビューの実行結果をXLSXでダウンロードする。パラメータ: id"""
    import io
    import openpyxl
    from openpyxl.styles import PatternFill, Font
    from flask import send_file

    user_id = session.get('user_id')
    if not can_view(user_id):
        return jsonify({'success': False, 'error': '権限がありません'}), 403
    iv = _get_indicator(request.args.get('id', type=int))
    if not iv:
        return jsonify({'success': False,
                        'error': '指標ビューが見つかりません'}), 404
    query, err = _validate_select(iv['query'])
    if err:
        return jsonify({'success': False, 'error': err}), 400
    try:
        columns, rows, truncated = _run_indicator_query(
            query, INDICATOR_MAX_ROWS)

        wb = openpyxl.Workbook()
        ws = wb.active
        # シート名に使えない文字を除き31文字に収める
        sheet = re.sub(r'[\[\]:*?/\\]', '_', iv['name'])[:31] or 'indicator'
        ws.title = sheet

        ws.append(columns)
        for row in rows:
            ws.append([row.get(c) for c in columns])

        header_fill = PatternFill('solid', fgColor='1A3A5C')
        header_font = Font(color='FFFFFF', bold=True)
        for cell in ws[1]:
            cell.fill = header_fill
            cell.font = header_font

        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        fname = re.sub(r'[\\/:*?"<>|]', '_', iv['name']) or 'indicator'
        return send_file(
            buf,
            mimetype='application/vnd.openxmlformats-officedocument'
                     '.spreadsheetml.sheet',
            as_attachment=True,
            download_name=f"{fname}.xlsx")
    except Exception as e:
        logging.error("api_indicator_download error (id=%s): %s",
                      iv.get('id'), e)
        return jsonify({'success': False,
                        'error': f'クエリ実行エラー：{e}'}), 400


# ────────────────────────────────────────────
# 複合指標
#   1つ以上（高々 COMPOSITE_MAX 個）の単一指標と色のペアから構成。
#   表示は折れ線固定・縦軸0〜全系列の最大値（フロント側）。
#   ここでは構成の管理と、各構成指標のクエリの一括実行を提供する。
# ────────────────────────────────────────────

COMPOSITE_MAX = 5
COLOR_RE = re.compile(r'^#[0-9A-Fa-f]{6}$')


@official_data_archive_bp.route('/api/composites', methods=['GET'])
@login_required
def api_composites():
    """
    複合指標一覧を表示順位（sort_order 昇順、同順位は名前順）で返す。
    各アイテムに構成（単一指標と色のペア、seq順）と can_manage を付ける。
    モーダル用に単一指標の選択肢（indicator_options）も返す。
    """
    user_id = session.get('user_id')
    if not can_view(user_id):
        return jsonify({'success': False, 'error': '権限がありません'}), 403
    try:
        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
            SELECT c.id, c.name, c.sort_order,
                   c.manager_group_id, g.name AS manager_group_name
            FROM official_data_archive_composites c
            LEFT JOIN user_groups g ON c.manager_group_id = g.id
            ORDER BY c.sort_order, c.name
        """)
        composites = cursor.fetchall()

        cursor.execute("""
            SELECT cc.composite_id, cc.indicator_view_id, cc.color, cc.seq,
                   v.name AS indicator_name
            FROM official_data_archive_composite_components cc
            LEFT JOIN official_data_archive_indicator_views v
                   ON cc.indicator_view_id = v.id
            ORDER BY cc.composite_id, cc.seq
        """)
        comp_rows = cursor.fetchall()

        cursor.execute("""
            SELECT id, name FROM official_data_archive_indicator_views
            ORDER BY sort_order, name
        """)
        indicator_options = cursor.fetchall()
        cursor.close(); conn.close()

        by_comp = {}
        for r in comp_rows:
            by_comp.setdefault(r['composite_id'], []).append({
                'indicator_view_id': r['indicator_view_id'],
                'name':  r['indicator_name'] or '（削除された単一指標）',
                'color': r['color'],
                'seq':   r['seq'],
            })

        is_global = is_global_manager(user_id)
        my_groups = user_manage_groups(user_id)
        my_group_ids = {g['id'] for g in my_groups}
        for c in composites:
            c['components'] = by_comp.get(c['id'], [])
            c['can_manage'] = bool(
                is_global or (c['manager_group_id'] in my_group_ids
                              if c['manager_group_id'] else False))

        return jsonify({
            'success': True,
            'composites': composites,
            'indicator_options': indicator_options,
            'can_add': can_add(user_id),
            'is_global': is_global,
            'manage_groups': my_groups,
            'max_components': COMPOSITE_MAX,
        })
    except Exception as e:
        logging.error("api_composites error: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500


@official_data_archive_bp.route('/api/composites/run', methods=['GET'])
@login_required
def api_composite_run():
    """
    複合指標の全構成クエリを実行し、系列の配列を返す。
    一部の構成が失敗しても他は返す（失敗分は error を持つ）。
    パラメータ: id
    """
    user_id = session.get('user_id')
    if not can_view(user_id):
        return jsonify({'success': False, 'error': '権限がありません'}), 403
    comp_id = request.args.get('id', type=int)
    try:
        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
            SELECT id, name FROM official_data_archive_composites
            WHERE id = %s
        """, (comp_id,))
        comp = cursor.fetchone()
        if not comp:
            return jsonify({'success': False,
                            'error': '複合指標が見つかりません'}), 404
        cursor.execute("""
            SELECT cc.color, cc.seq, v.id AS iv_id, v.name, v.query
            FROM official_data_archive_composite_components cc
            LEFT JOIN official_data_archive_indicator_views v
                   ON cc.indicator_view_id = v.id
            WHERE cc.composite_id = %s
            ORDER BY cc.seq
        """, (comp_id,))
        comps = cursor.fetchall()
        cursor.close(); conn.close()

        series = []
        for c in comps:
            entry = {'name': c['name'] or '（削除された単一指標）',
                     'color': c['color']}
            if not c['iv_id']:
                entry['error'] = '構成する単一指標が削除されています'
                series.append(entry); continue
            query, err = _validate_select(c['query'])
            if err:
                entry['error'] = err
                series.append(entry); continue
            try:
                columns, rows, truncated = _run_indicator_query(
                    query, INDICATOR_MAX_ROWS)
                entry['columns'] = columns
                entry['rows'] = rows
                entry['truncated'] = truncated
            except Exception as qe:
                entry['error'] = f'クエリ実行エラー：{qe}'
            series.append(entry)

        return jsonify({'success': True, 'id': comp['id'],
                        'name': comp['name'], 'series': series})
    except Exception as e:
        logging.error("api_composite_run error (id=%s): %s", comp_id, e)
        return jsonify({'success': False, 'error': str(e)}), 500


@official_data_archive_bp.route('/api/composites/save', methods=['POST'])
@login_required
def api_composite_save():
    """
    複合指標の追加・編集。
    リクエスト: {
        "id":               null=新規 / 既存id=編集,
        "name":             "複合指標名",     # 必須
        "sort_order":       10,
        "manager_group_id": 12,
        "components": [                       # 1〜COMPOSITE_MAX 個
            {"indicator_view_id": 3, "color": "#2e6da4"}, ...
        ]
    }
    構成は全削除→再挿入で更新する。
    """
    user_id = session.get('user_id')
    if not can_add(user_id):
        return jsonify({'success': False, 'error': '管理権限がありません'}), 403
    try:
        data    = request.json or {}
        comp_id = data.get('id') or None
        name    = (data.get('name') or '').strip()
        manager_group_id = data.get('manager_group_id') or None
        components = data.get('components') or []
        try:
            sort_order = int(data.get('sort_order', 100))
        except (TypeError, ValueError):
            return jsonify({'success': False,
                            'error': '表示順位数は整数で指定してください'}), 400

        if not name:
            return jsonify({'success': False,
                            'error': '複合指標名を入力してください'}), 400
        if not (1 <= len(components) <= COMPOSITE_MAX):
            return jsonify({'success': False,
                            'error': f'構成は1〜{COMPOSITE_MAX}個で'
                                     '指定してください'}), 400

        # ── 管理グループの検証（既存と同じ規則） ──
        is_global = is_global_manager(user_id)
        allowed_ids = {g['id'] for g in user_manage_groups(user_id)}
        if manager_group_id is None:
            if not is_global:
                return jsonify({'success': False,
                                'error': '管理グループを指定してください'}), 400
        else:
            try:
                manager_group_id = int(manager_group_id)
            except (TypeError, ValueError):
                return jsonify({'success': False,
                                'error': '管理グループの指定が不正です'}), 400
            if manager_group_id not in allowed_ids:
                return jsonify({'success': False,
                                'error': '指定できない管理グループです'}), 403

        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor(dictionary=True)

        # ── 構成の検証（単一指標の存在・色の形式） ──
        cursor.execute(
            "SELECT id FROM official_data_archive_indicator_views")
        valid_iv_ids = {r['id'] for r in cursor.fetchall()}
        cleaned = []
        for i, comp in enumerate(components, 1):
            try:
                iv_id = int(comp.get('indicator_view_id'))
            except (TypeError, ValueError):
                return jsonify({'success': False,
                                'error': f'構成{i}：単一指標を選んで'
                                         'ください'}), 400
            if iv_id not in valid_iv_ids:
                return jsonify({'success': False,
                                'error': f'構成{i}：指定された単一指標が'
                                         '存在しません'}), 400
            color = (comp.get('color') or '').strip()
            if not COLOR_RE.match(color):
                return jsonify({'success': False,
                                'error': f'構成{i}：色は #RRGGBB 形式で'
                                         '指定してください'}), 400
            cleaned.append((iv_id, color))

        now = get_jst_now()
        if comp_id:
            # ── 編集：対象の管理権限を確認 ──
            cursor.execute("""
                SELECT manager_group_id
                FROM official_data_archive_composites WHERE id = %s
            """, (comp_id,))
            row = cursor.fetchone()
            if not row:
                return jsonify({'success': False,
                                'error': '複合指標が見つかりません'}), 404
            if not _can_manage_item(user_id, row['manager_group_id']):
                return jsonify({'success': False,
                                'error': 'この複合指標の管理権限が'
                                         'ありません'}), 403
            cursor.execute("""
                UPDATE official_data_archive_composites
                SET name=%s, sort_order=%s, manager_group_id=%s,
                    updated_by=%s, updated_at=%s
                WHERE id=%s
            """, (name, sort_order, manager_group_id, user_id, now, comp_id))
            cursor.execute("""
                DELETE FROM official_data_archive_composite_components
                WHERE composite_id = %s
            """, (comp_id,))
        else:
            cursor.execute("""
                INSERT INTO official_data_archive_composites
                    (name, sort_order, manager_group_id,
                     created_by, created_at)
                VALUES (%s, %s, %s, %s, %s)
            """, (name, sort_order, manager_group_id, user_id, now))
            comp_id = cursor.lastrowid

        for seq, (iv_id, color) in enumerate(cleaned, 1):
            cursor.execute("""
                INSERT INTO official_data_archive_composite_components
                    (composite_id, indicator_view_id, color, seq)
                VALUES (%s, %s, %s, %s)
            """, (comp_id, iv_id, color, seq))

        conn.commit()
        return jsonify({'success': True, 'id': comp_id})
    except Exception as e:
        logging.error("api_composite_save error: %s", e)
        if 'conn' in locals():
            conn.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        if 'conn' in locals() and conn.is_connected():
            cursor.close(); conn.close()


@official_data_archive_bp.route('/api/composites/delete', methods=['POST'])
@login_required
def api_composite_delete():
    """
    複合指標の削除（構成も併せて削除）。
    全体管理者またはアイテムの管理グループ所属者のみ。
    リクエスト: { "id": 複合指標のid }
    ※ 構成する単一指標そのものには影響しない。
    """
    user_id = session.get('user_id')
    try:
        data    = request.json or {}
        comp_id = data.get('id')
        if not comp_id:
            return jsonify({'success': False, 'error': 'idが必要です'}), 400

        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
            SELECT manager_group_id
            FROM official_data_archive_composites WHERE id = %s
        """, (comp_id,))
        row = cursor.fetchone()
        if not row:
            return jsonify({'success': False,
                            'error': '複合指標が見つかりません'}), 404
        if not _can_manage_item(user_id, row['manager_group_id']):
            return jsonify({'success': False,
                            'error': 'この複合指標の管理権限がありません'}), 403
        cursor.execute("""
            DELETE FROM official_data_archive_composite_components
            WHERE composite_id = %s
        """, (comp_id,))
        cursor.execute(
            "DELETE FROM official_data_archive_composites WHERE id = %s",
            (comp_id,))
        conn.commit()
        return jsonify({'success': True})
    except Exception as e:
        logging.error("api_composite_delete error: %s", e)
        if 'conn' in locals():
            conn.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        if 'conn' in locals() and conn.is_connected():
            cursor.close(); conn.close()


# ────────────────────────────────────────────
# 各種データ一括ダウンロード
#   登録簿に載っている公式テーブル・指標の定義情報を、まとめて
#   テキスト（表示・クリップボード用）またはファイルで取り出す。
#   いずれも閲覧権限（regular以上）で利用できる読み取り専用機能。
#   - テーブル名一括：登録簿のテーブル名一覧
#   - スキーマ一括：各テーブルの SHOW CREATE TABLE
#   - 単一指標一括：指標ビューの名称・SQL等
#   - 複合指標一括：複合指標の構成（単一指標と色）
# ────────────────────────────────────────────

def _registered_tables():
    """登録簿の全アイテムを表示名順で返す（dictのlist）。"""
    conn = mysql.connector.connect(**DatabaseConfig.default())
    try:
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
            SELECT t.id, t.table_name, t.database_name,
                   t.display_name, t.note, g.name AS manager_group_name
            FROM official_data_archive_tables t
            LEFT JOIN user_groups g ON t.manager_group_id = g.id
            ORDER BY COALESCE(t.display_name, t.table_name)
        """)
        return cursor.fetchall()
    finally:
        if conn.is_connected():
            cursor.close(); conn.close()


def _bulk_tablenames_text():
    """テーブル名一括：DBごとに表示名つきのテーブル名一覧を組み立てる。"""
    rows = _registered_tables()
    lines = ['# 公式テーブル名一覧（{0} 件）'.format(len(rows)),
             '# 生成日時: {0} JST'.format(
                 get_jst_now().strftime('%Y-%m-%d %H:%M:%S')),
             '']
    by_db = {}
    for r in rows:
        by_db.setdefault(r['database_name'], []).append(r)
    for db_key in sorted(by_db.keys()):
        lines.append('## [{0}]'.format(db_key))
        for r in by_db[db_key]:
            disp = r['display_name'] or ''
            note = ('  — ' + disp) if disp else ''
            lines.append('{0}{1}'.format(r['table_name'], note))
        lines.append('')
    return '\n'.join(lines).rstrip() + '\n'


def _bulk_schema_text():
    """スキーマ一括：各テーブルの SHOW CREATE TABLE をDBごとにまとめる。"""
    rows = _registered_tables()
    out = ['-- 公式テーブル スキーマ一括（{0} 件）'.format(len(rows)),
           '-- 生成日時: {0} JST'.format(
               get_jst_now().strftime('%Y-%m-%d %H:%M:%S')),
           '']
    by_db = {}
    for r in rows:
        by_db.setdefault(r['database_name'], []).append(r)
    for db_key in sorted(by_db.keys()):
        out.append('-- ========================================')
        out.append('-- データベース: {0}'.format(db_key))
        out.append('-- ========================================')
        if db_key not in DB_CHOICES:
            out.append('-- （未対応のデータベース指定のため取得できません）')
            out.append('')
            continue
        try:
            conn = mysql.connector.connect(**DB_CHOICES[db_key]())
            cur = conn.cursor()
            for r in by_db[db_key]:
                tbl = r['table_name']
                disp = r['display_name'] or ''
                out.append('-- ----------------------------------------')
                out.append('-- {0}{1}'.format(
                    tbl, ('  ' + disp) if disp else ''))
                out.append('-- ----------------------------------------')
                try:
                    cur.execute('SHOW CREATE TABLE `%s`' % tbl)
                    row = cur.fetchone()
                    ddl = row[1] if row and len(row) > 1 else None
                    out.append((ddl or '-- （取得できませんでした）') + ';')
                except Exception as te:
                    out.append('-- 取得エラー: {0}'.format(te))
                out.append('')
            cur.close(); conn.close()
        except Exception as ce:
            out.append('-- データベース接続エラー: {0}'.format(ce))
            out.append('')
    return '\n'.join(out).rstrip() + '\n'


def _bulk_indicators_text():
    """単一指標一括：指標ビューの定義（名称・順位・グラフ種別・SQL）。"""
    conn = mysql.connector.connect(**DatabaseConfig.default())
    try:
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
            SELECT v.id, v.name, v.query, v.sort_order, v.chart_type,
                   g.name AS manager_group_name
            FROM official_data_archive_indicator_views v
            LEFT JOIN user_groups g ON v.manager_group_id = g.id
            ORDER BY v.sort_order, v.name
        """)
        views = cursor.fetchall()
    finally:
        if conn.is_connected():
            cursor.close(); conn.close()

    out = ['-- 単一指標一括（{0} 件）'.format(len(views)),
           '-- 生成日時: {0} JST'.format(
               get_jst_now().strftime('%Y-%m-%d %H:%M:%S')),
           '']
    for v in views:
        so = v['sort_order']
        so = float(so) if so is not None else None
        out.append('-- ----------------------------------------')
        out.append('-- [{0}] {1}'.format(v['id'], v['name']))
        out.append('--   表示順位: {0} / グラフ: {1} / 管理: {2}'.format(
            so, v.get('chart_type') or 'bar',
            v.get('manager_group_name') or '（全体管理者専管）'))
        out.append('-- ----------------------------------------')
        q = (v['query'] or '').strip()
        out.append(q + (';' if not q.endswith(';') else ''))
        out.append('')
    return '\n'.join(out).rstrip() + '\n'


def _bulk_composites_text():
    """複合指標一括：複合指標と、その構成（単一指標と色）の一覧。"""
    conn = mysql.connector.connect(**DatabaseConfig.default())
    try:
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
            SELECT c.id, c.name, c.sort_order, g.name AS manager_group_name
            FROM official_data_archive_composites c
            LEFT JOIN user_groups g ON c.manager_group_id = g.id
            ORDER BY c.sort_order, c.name
        """)
        composites = cursor.fetchall()
        cursor.execute("""
            SELECT cc.composite_id, cc.color, cc.seq,
                   v.id AS iv_id, v.name AS indicator_name
            FROM official_data_archive_composite_components cc
            LEFT JOIN official_data_archive_indicator_views v
                   ON cc.indicator_view_id = v.id
            ORDER BY cc.composite_id, cc.seq
        """)
        comp_rows = cursor.fetchall()
    finally:
        if conn.is_connected():
            cursor.close(); conn.close()

    by_comp = {}
    for r in comp_rows:
        by_comp.setdefault(r['composite_id'], []).append(r)

    out = ['# 複合指標一括（{0} 件）'.format(len(composites)),
           '# 生成日時: {0} JST'.format(
               get_jst_now().strftime('%Y-%m-%d %H:%M:%S')),
           '']
    for c in composites:
        so = c['sort_order']
        so = float(so) if so is not None else None
        out.append('## [{0}] {1}'.format(c['id'], c['name']))
        out.append('   表示順位: {0} / 管理: {1}'.format(
            so, c.get('manager_group_name') or '（全体管理者専管）'))
        comps = by_comp.get(c['id'], [])
        if not comps:
            out.append('   （構成なし）')
        for cc in comps:
            out.append('   {0}. {1}  [{2}]  (単一指標id={3})'.format(
                cc['seq'],
                cc['indicator_name'] or '（削除された単一指標）',
                cc['color'], cc['iv_id']))
        out.append('')
    return '\n'.join(out).rstrip() + '\n'


# 種別キー → (生成関数, 表示名, ダウンロードファイル名)
BULK_KINDS = {
    'tablenames':  (_bulk_tablenames_text, 'テーブル名一括',
                    'official_tablenames.txt'),
    'schema':      (_bulk_schema_text, 'スキーマ一括',
                    'official_schema.sql'),
    'indicators':  (_bulk_indicators_text, '単一指標一括',
                    'official_indicators.sql'),
    'composites':  (_bulk_composites_text, '複合指標一括',
                    'official_composites.txt'),
}


@official_data_archive_bp.route('/api/bulk', methods=['GET'])
@login_required
def api_bulk():
    """
    各種データ一括の本文を返す（表示・クリップボード用）。
    パラメータ: kind（tablenames / schema / indicators / composites）
    レスポンス: { success, kind, label, filename, text }
    """
    user_id = session.get('user_id')
    if not can_view(user_id):
        return jsonify({'success': False, 'error': '権限がありません'}), 403
    kind = (request.args.get('kind') or '').strip()
    if kind not in BULK_KINDS:
        return jsonify({'success': False,
                        'error': '種別の指定が不正です'}), 400
    fn, label, filename = BULK_KINDS[kind]
    try:
        text = fn()
        return jsonify({'success': True, 'kind': kind, 'label': label,
                        'filename': filename, 'text': text})
    except Exception as e:
        logging.error("api_bulk error (kind=%s): %s", kind, e)
        return jsonify({'success': False,
                        'error': f'生成に失敗しました：{e}'}), 500


@official_data_archive_bp.route('/api/bulk/download', methods=['GET'])
@login_required
def api_bulk_download():
    """各種データ一括をテキストファイルでダウンロードする。パラメータ: kind"""
    import io
    from flask import send_file

    user_id = session.get('user_id')
    if not can_view(user_id):
        return jsonify({'success': False, 'error': '権限がありません'}), 403
    kind = (request.args.get('kind') or '').strip()
    if kind not in BULK_KINDS:
        return jsonify({'success': False,
                        'error': '種別の指定が不正です'}), 400
    fn, label, filename = BULK_KINDS[kind]
    try:
        text = fn()
        buf = io.BytesIO(text.encode('utf-8-sig'))  # ExcelでもUTF-8と認識
        buf.seek(0)
        return send_file(buf, mimetype='text/plain; charset=utf-8',
                         as_attachment=True, download_name=filename)
    except Exception as e:
        logging.error("api_bulk_download error (kind=%s): %s", kind, e)
        return jsonify({'success': False,
                        'error': f'生成に失敗しました：{e}'}), 500


# ────────────────────────────────────────────
# データ更新（更新申請 → 全体管理者の転記）と更新記録（版の保存・遡り）
#   2026-11-24 改修：テーブルポストの方式を取り込み，公式データ集だけで完結させた．
#   ・テーブルごとに「更新依頼先」（＝更新申請できるユーザグループ．1つ）を
#     全体管理者が設定する．未設定のあいだは，そのテーブルの管理グループが
#     更新依頼先を兼ねる（改修前と同じ人が申請できる）．
#   ・転記とロールバックの直前に，その時点の全行を版として
#     official_data_archive_history に保存する（_bak_ 表はもう作らない）．
#     版は zlib 圧縮した JSON（列名と行）で持つ．
#   ・ロールバックも official_data_archive_updates に1行の記録を残す
#     （stored_filename が 'rollback:<記録id>'）．
#   ・転記は申請を 'applying' に切り替えてから行い，二重の転記を防ぐ．
#     申請の後にテーブルが別の転記・ロールバックで変わっていれば，確認を求める．
#   ・受付時と転記時に，NOT NULL と PRIMARY/UNIQUE の重複を点検する
#     （テーブルポストの _validate_rows を移植）．
#   ・旧方式の _bak_ 表とテーブルポストの更新記録は，「過去の記録の取り込み」で
#     版として取り込める（何度実行しても同じ結果）．
#   ・データマイグレーション（全部一括JSONの書き出し・取り込み）は 2026-11-24 に
#     撤去した（経緯は MIGRATION_RECORD.md）．
# ────────────────────────────────────────────

import base64
import decimal
import json
import zlib

UPDATE_STATUS_LABELS = {
    'pending':  '申請中（転記待ち）',
    'applying': '転記中',
    'applied':  '転記済',
    'rejected': '却下',
}
UPLOAD_MAX_BYTES = 10 * 1024 * 1024   # 10MB
UPLOAD_MAX_ROWS  = 50000              # 転記の最大行数（暴走防止）
APPLYING_TIMEOUT_MIN = 30             # 'applying' のまま残った申請を再び転記できるまでの分
INSERT_CHUNK = 500

HISTORY_KIND_LABELS = {
    'before_apply':    '転記の直前',
    'before_rollback': 'ロールバックの直前',
    'legacy_bak':      '旧バックアップ表から取り込み',
    'table_post':      'テーブルポストから取り込み',
}

# 転記・ロールバックで決して書き換えない表（カーネルと主要アプリの表）
WRITE_PROTECTED_TABLES = {
    'users', 'user_groups', 'user_group_memberships', 'features', 'user_features',
    'password_reset_tokens', 'user_events', 'registration_requests', 'approved_users',
    'apps', 'app_permission_labels', 'app_feature_permissions', 'notify_ledger',
}
WRITE_PROTECTED_PREFIXES = ('official_data_archive_', 'app_share_', 'user_group',
                            'table_post_')
LEGACY_BAK_RE = re.compile(r'^[^\s`\'\"%;\\./]{1,43}_bak_\d{14}$')
TP_HISTORY_T = 'table_post_history'


class _UserError(Exception):
    """利用者に理由を返して止める（HTTP 400）"""


def _write_table_ok(name):
    """転記・ロールバックで書き換えてよいテーブル名か。"""
    if not name or not TABLE_NAME_RE.match(name):
        return False
    low = name.lower()
    if low in WRITE_PROTECTED_TABLES:
        return False
    return not any(low.startswith(p) for p in WRITE_PROTECTED_PREFIXES)


def _q(name):
    """識別子をバッククォートで囲む（中のバッククォートは二重にする）。"""
    return '`' + str(name).replace('`', '``') + '`'


def _logical_db(name):
    """'<アカウント>$fujinp' → 'fujinp'（テーブルポストの記録の読み替え用）。"""
    if name and '$' in name:
        return name.rsplit('$', 1)[1]
    return name or ''


def fmt_minutes(d):
    """datetime → 'YYYY-MM-DD HH:MM' 文字列。None は ''。"""
    if d is None:
        return ''
    if isinstance(d, datetime.datetime):
        return d.strftime('%Y-%m-%d %H:%M')
    if isinstance(d, datetime.date):
        return d.strftime('%Y-%m-%d')
    return str(d)


def _upload_dir():
    """提供ファイルの保存先（プラットフォーム独立：Config経由）。"""
    d = os.path.join(Config.UPLOAD_BASE_DIR, 'fujinp', 'static',
                     'official_data_archive_uploads')
    os.makedirs(d, exist_ok=True)
    return d


# ── ユーザグループと更新依頼先 ──

def _all_user_groups():
    """まいぐるの全グループ [{id, name}]（更新依頼先の選択肢）。"""
    try:
        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT id, name FROM user_groups ORDER BY name")
        return cursor.fetchall()
    except Exception as e:
        logging.error("official_data_archive _all_user_groups: %s", e)
        return []
    finally:
        if 'conn' in locals() and conn.is_connected():
            cursor.close(); conn.close()


def _updater_group_id(item):
    """更新依頼先のグループid。未設定なら管理グループで代用する。"""
    return item.get('updater_group_id') or item.get('manager_group_id')


def can_submit(user_id, item, is_global=None, eff=None):
    """そのテーブルへ更新申請できるか：全体管理者，または更新依頼先の所属者。"""
    if is_global is None:
        is_global = is_global_manager(user_id)
    if is_global:
        return True
    gid = _updater_group_id(item)
    if not gid:
        return False
    if eff is None:
        eff = _user_effective_group_ids(user_id)
    return gid in eff


def _get_table_item(item_id):
    """公式テーブル登録簿の1件を返す。なければ None。"""
    try:
        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
            SELECT t.id, t.table_name, t.database_name, t.display_name, t.note,
                   t.manager_group_id, t.updater_group_id, t.due_date,
                   t.final_status,
                   gm.name AS manager_group_name,
                   gu.name AS updater_group_name
            FROM official_data_archive_tables t
            LEFT JOIN user_groups gm ON t.manager_group_id = gm.id
            LEFT JOIN user_groups gu ON t.updater_group_id = gu.id
            WHERE t.id = %s
        """, (item_id,))
        return cursor.fetchone()
    except Exception as e:
        logging.error("official_data_archive _get_table_item: %s", e)
        return None
    finally:
        if 'conn' in locals() and conn.is_connected():
            cursor.close(); conn.close()


def _table_columns(table_name, database_name):
    """対象テーブルの列名リスト。失敗時は None。"""
    try:
        conn = mysql.connector.connect(**DB_CHOICES[database_name]())
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SHOW COLUMNS FROM %s" % _q(table_name))
        return [c['Field'] for c in cursor.fetchall()]
    except Exception as e:
        logging.error("official_data_archive _table_columns %s: %s",
                      table_name, e)
        return None
    finally:
        if 'conn' in locals() and conn.is_connected():
            cursor.close(); conn.close()


# ── Excel の読み取りと点検 ──

def _read_xlsx(path):
    """
    提供されたxlsxを読み、(header(list), rows(list of list)) を返す。
    先頭シートの1行目をヘッダーとみなす。文字列は前後の空白を除き，
    空白だけのセルは None にする。
    """
    import openpyxl
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb.active
    header = []
    rows = []
    for i, row in enumerate(ws.iter_rows(values_only=True)):
        if i == 0:
            header = [str(c).strip() if c is not None else '' for c in row]
            # 末尾の空ヘッダーを落とす
            while header and not header[-1]:
                header.pop()
            continue
        vals = list(row)[:len(header)]
        # 完全に空の行はスキップ
        if all(v is None or (isinstance(v, str) and not v.strip())
               for v in vals):
            continue
        # 不足分は None で埋める
        vals += [None] * (len(header) - len(vals))
        vals = [(v.strip() or None) if isinstance(v, str) else v
                for v in vals]
        rows.append(vals)
        if len(rows) > UPLOAD_MAX_ROWS:
            raise ValueError(f'行数が上限（{UPLOAD_MAX_ROWS}行）を'
                             '超えています')
    wb.close()
    return header, rows


def _check_header(header, columns):
    """ヘッダーとテーブル列の照合。問題なければ None、あればエラー文字列。"""
    if not header:
        return 'Excelの1行目（ヘッダー行）が読み取れません'
    hset, cset = set(header), set(columns)
    if len(hset) != len(header):
        return 'Excelのヘッダーに重複する列名があります'
    missing = cset - hset
    extra   = hset - cset
    if missing or extra:
        msgs = []
        if missing:
            msgs.append('不足列：' + '、'.join(sorted(missing)))
        if extra:
            msgs.append('余分な列：' + '、'.join(sorted(extra)))
        return ('列構成がテーブルと一致しません（' + '　'.join(msgs) + '）。'
                'まず現在のXLSXをダウンロードし、それを編集してください')
    return None


_STRING_TYPES = ('char', 'varchar', 'text', 'tinytext', 'mediumtext',
                 'longtext', 'enum', 'set')


def _get_table_constraints(conn, table_name):
    """
    対象テーブルの制約情報を返す（テーブルポストから移植）。
      col_info: {列名: {'type','nullable','default','auto'}}
      uniques : {索引名: [列名, ...]}   PRIMARY と UNIQUE 索引（複合含む）
    """
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute("SHOW COLUMNS FROM %s" % _q(table_name))
        col_info = {}
        for r in cursor.fetchall():
            col_info[r['Field']] = {
                'type': (r['Type'] or '').lower(),
                'nullable': r['Null'] == 'YES',
                'default': r['Default'],
                'auto': 'auto_increment' in (r['Extra'] or '').lower(),
            }
        cursor.execute("SHOW INDEX FROM %s WHERE Non_unique = 0" % _q(table_name))
        idx = {}
        for r in cursor.fetchall():
            idx.setdefault(r['Key_name'], []).append(
                (r['Seq_in_index'], r['Column_name']))
        uniques = {k: [c for _, c in sorted(v)] for k, v in idx.items()}
        return col_info, uniques
    finally:
        cursor.close()


def _fmt_val(v):
    """エラーメッセージ表示用（2.0 → 2 など）"""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return repr(v) if isinstance(v, str) else str(v)


def _validate_rows(columns, rows, col_info, uniques, max_show=10):
    """
    行データを対象テーブルの制約で点検する（テーブルポストから移植）。
    戻り値: (rows, filled, problems)
      rows     : 補正後の行（NOT NULL 列の空値を '' または既定値に置換）
      filled   : 補正したセル数
      problems : 違反の説明文リスト（空なら合格）
    Excel の行番号はヘッダを1行目として数える（空行を飛ばした後の通し番号）。
    """
    problems = []
    filled = 0
    null_hits = {}

    fixed = []
    for i, row in enumerate(rows):
        row = list(row)
        for j, col in enumerate(columns):
            if row[j] is not None:
                continue
            info = col_info.get(col)
            if info is None or info['nullable'] or info['auto']:
                continue
            if info['type'].startswith(_STRING_TYPES):
                row[j] = ''
                filled += 1
            elif info['default'] is not None:
                row[j] = info['default']
                filled += 1
            else:
                null_hits.setdefault(col, []).append(i + 2)
        fixed.append(row)

    for col, lines in null_hits.items():
        head = ', '.join(str(x) for x in lines[:max_show])
        more = f' …他 {len(lines) - max_show} 行' if len(lines) > max_show else ''
        problems.append(f'[NOT NULL] 列「{col}」が空: {len(lines)} 行'
                        f'（行 {head}{more}）')

    col_pos = {c: k for k, c in enumerate(columns)}
    for key_name, key_cols in uniques.items():
        if not all(c in col_pos for c in key_cols):
            continue
        seen = {}
        for i, row in enumerate(fixed):
            key = tuple(row[col_pos[c]] for c in key_cols)
            seen.setdefault(key, []).append(i + 2)
        dups = {k: v for k, v in seen.items() if len(v) > 1}
        if not dups:
            continue
        total = sum(len(v) for v in dups.values())
        lines = [f'[{key_name}] キー({", ".join(key_cols)}) の重複: '
                 f'{len(dups)} 組 / {total} 行']
        for n, (k, v) in enumerate(dups.items()):
            if n >= max_show:
                lines.append(f'  …他 {len(dups) - max_show} 組')
                break
            kv = ', '.join(_fmt_val(x) for x in k)
            rv = ', '.join(str(x) for x in v[:8])
            if len(v) > 8:
                rv += f' …計 {len(v)} 行'
            lines.append(f'  ({kv}) : 行 {rv}')
        problems.append('\n'.join(lines))

    return fixed, filled, problems


def _check_rows(database_name, table_name, columns, rows):
    """制約点検の入口。(rows, filled, problems) を返す。"""
    conn = mysql.connector.connect(**DB_CHOICES[database_name]())
    try:
        col_info, uniques = _get_table_constraints(conn, table_name)
    finally:
        if conn.is_connected():
            conn.close()
    return _validate_rows(columns, rows, col_info, uniques)


# ── 版（スナップショット）の保存・読み出し・書き戻し ──

def _snap_val(v):
    """DBの値 → JSONで持てる値（読み戻してそのまま INSERT できる形）。"""
    if v is None or isinstance(v, (bool, int, str)):
        return v
    if isinstance(v, float):
        return None if (math.isnan(v) or math.isinf(v)) else v
    if isinstance(v, decimal.Decimal):
        return str(v)
    if isinstance(v, datetime.datetime):
        return v.strftime('%Y-%m-%d %H:%M:%S.%f' if v.microsecond
                          else '%Y-%m-%d %H:%M:%S')
    if isinstance(v, (datetime.date, datetime.time)):
        return v.isoformat()
    if isinstance(v, datetime.timedelta):
        total = v.days * 86400 + v.seconds
        sign = '-' if total < 0 else ''
        total = abs(total)
        return f"{sign}{total // 3600:02d}:{(total % 3600) // 60:02d}:{total % 60:02d}"
    if isinstance(v, (bytes, bytearray)):
        return {'$b64': base64.b64encode(bytes(v)).decode('ascii')}
    if isinstance(v, (set, frozenset)):
        return ','.join(sorted(str(x) for x in v))
    return str(v)


def _snap_back(v):
    """版の値 → INSERT に渡す値。"""
    if isinstance(v, dict) and '$b64' in v:
        return base64.b64decode(v['$b64'])
    return v


def _snap_encode(columns, rows):
    raw = json.dumps({'columns': columns, 'rows': rows},
                     ensure_ascii=False, separators=(',', ':'))
    return (base64.b64encode(zlib.compress(raw.encode('utf-8'), 6))
            .decode('ascii'), 'json.z')


def _snap_decode(text, fmt):
    if fmt == 'json.z':
        raw = zlib.decompress(base64.b64decode(text)).decode('utf-8')
    else:
        raw = text
    d = json.loads(raw)
    return d['columns'], d['rows']


def _read_table(database_name, table_name):
    """テーブルの全行を (columns, rows) で読む（値は _snap_val で変換済み）。"""
    conn = mysql.connector.connect(**DB_CHOICES[database_name]())
    try:
        cursor = conn.cursor()
        cursor.execute("SHOW COLUMNS FROM %s" % _q(table_name))
        columns = [r[0] for r in cursor.fetchall()]
        cursor.execute("SELECT %s FROM %s" % (
            ', '.join(_q(c) for c in columns), _q(table_name)))
        rows = [[_snap_val(v) for v in r] for r in cursor.fetchall()]
        cursor.close()
        return columns, rows
    finally:
        if conn.is_connected():
            conn.close()


def _save_history(item, kind, columns, rows, note, user_id,
                  update_id=None, source_ref=None, recorded_at=None):
    """版を1件保存し，その id を返す。item は id・database_name・table_name を持つ。"""
    text, fmt = _snap_encode(columns, rows)
    conn = mysql.connector.connect(**DatabaseConfig.default())
    try:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO official_data_archive_history
                (table_item_id, database_name, table_name, recorded_at, kind,
                 update_id, snapshot, snapshot_format, row_count, col_count,
                 note, recorded_by, source_ref)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """, (item.get('id'), item['database_name'], item['table_name'],
              recorded_at or get_jst_now(), kind, update_id, text, fmt,
              len(rows), len(columns), (note or '')[:255] or None,
              user_id, source_ref))
        conn.commit()
        new_id = cursor.lastrowid
        cursor.close()
        return new_id
    finally:
        if conn.is_connected():
            conn.close()


def _delete_history(hist_id):
    """書き換えに失敗したときに，直前に保存した版を取り消す。"""
    try:
        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor()
        cursor.execute("DELETE FROM official_data_archive_history WHERE id = %s",
                       (hist_id,))
        conn.commit()
        cursor.close(); conn.close()
    except Exception as e:
        logging.error("official_data_archive _delete_history %s: %s", hist_id, e)


def _replace_table(database_name, table_name, columns, rows):
    """全件削除→挿入を1トランザクションで行う。失敗時はロールバックして例外を再送出。"""
    conn = mysql.connector.connect(**DB_CHOICES[database_name]())
    cursor = conn.cursor()
    try:
        cursor.execute("SET FOREIGN_KEY_CHECKS=0")
        cursor.execute("DELETE FROM %s" % _q(table_name))
        if rows:
            sql = "INSERT INTO %s (%s) VALUES (%s)" % (
                _q(table_name), ', '.join(_q(c) for c in columns),
                ', '.join(['%s'] * len(columns)))
            for k in range(0, len(rows), INSERT_CHUNK):
                cursor.executemany(sql, [tuple(r) for r in rows[k:k + INSERT_CHUNK]])
        conn.commit()
        return len(rows)
    except Exception:
        conn.rollback()
        raise
    finally:
        try:
            cursor.execute("SET FOREIGN_KEY_CHECKS=1")
        except Exception:
            pass
        cursor.close()
        if conn.is_connected():
            conn.close()


def _last_change_at(cursor, item_id):
    """そのテーブルが最後に書き換えられた日時（転記・ロールバックの記録から）。"""
    cursor.execute("""
        SELECT MAX(applied_at) AS m FROM official_data_archive_updates
        WHERE table_item_id = %s AND status = 'applied'
    """, (item_id,))
    r = cursor.fetchone()
    return (r['m'] if isinstance(r, dict) else r[0]) if r else None


def _update_kind(u):
    """更新記録の種別：upload（Excel申請）／rollback／migrated（他アプリから移行）。"""
    sf = str(u.get('stored_filename') or '')
    if sf.startswith('rollback:'):
        return 'rollback'
    if sf.startswith('migrated:'):
        return 'migrated'
    if sf.startswith('upd_new_'):
        return 'create'
    return 'upload'


def _decorate_updates(updates, user_id, is_global, eff):
    """更新記録の行に表示用の項目と操作可否を付ける。"""
    for u in updates:
        u['kind'] = _update_kind(u)
        u['status_label'] = UPDATE_STATUS_LABELS.get(u['status'], u['status'])
        if u['kind'] == 'rollback' and u['status'] == 'applied':
            u['status_label'] = 'ロールバック済'
        if u['kind'] == 'create':
            u['status_label'] = '新規作成'
        u['uploaded_at'] = fmt_minutes(u['uploaded_at'])
        u['applied_at'] = fmt_minutes(u['applied_at'])
        item_like = {'updater_group_id': u.get('updater_group_id'),
                     'manager_group_id': u.get('manager_group_id')}
        u['can_file'] = bool(
            str(u.get('stored_filename') or '').startswith('upd_')
            and (is_global or u['uploaded_by'] == user_id
                 or can_submit(user_id, item_like, is_global, eff)))
        u['can_apply'] = bool(is_global and u['status'] in ('pending', 'applying'))
    return updates


_UPDATES_SELECT = """
    SELECT u.id, u.table_item_id, u.table_name, u.database_name,
           u.original_filename, u.stored_filename,
           u.note, u.status, u.source_ref, u.row_count, u.history_id,
           u.uploaded_by, u.uploaded_at,
           u.applied_by, u.applied_at,
           u.backup_table, u.reject_reason,
           t.display_name, t.manager_group_id, t.updater_group_id,
           COALESCE(up.full_name, u.uploaded_by_name) AS uploaded_by_name,
           ap.full_name AS applied_by_name
    FROM official_data_archive_updates u
    LEFT JOIN official_data_archive_tables t ON u.table_item_id = t.id
    LEFT JOIN users up ON u.uploaded_by = up.id
    LEFT JOIN users ap ON u.applied_by  = ap.id
"""


# ────────────────────────────────────────────
# API: 更新状態一覧（テーブルポストの「更新状態一覧」に相当）
# ────────────────────────────────────────────

def _status_rows(cursor, item_id=None):
    """登録簿の各テーブルについて，更新依頼先・期日・申請状況・最終更新を集める。"""
    where = ' WHERE t.id = %s' if item_id else ''
    cursor.execute("""
        SELECT t.id, t.table_name, t.database_name, t.display_name,
               t.manager_group_id, t.updater_group_id, t.due_date, t.final_status,
               t.is_public,
               gm.name AS manager_group_name, gu.name AS updater_group_name
        FROM official_data_archive_tables t
        LEFT JOIN user_groups gm ON t.manager_group_id = gm.id
        LEFT JOIN user_groups gu ON t.updater_group_id = gu.id
    """ + where + " ORDER BY t.table_name", (item_id,) if item_id else ())
    rows = cursor.fetchall()

    cursor.execute("""
        SELECT table_item_id, COUNT(*) AS n, MAX(id) AS latest_id
        FROM official_data_archive_updates
        WHERE status IN ('pending', 'applying')
        GROUP BY table_item_id
    """)
    pending = {r['table_item_id']: r for r in cursor.fetchall()}
    latest = {}
    ids = [p['latest_id'] for p in pending.values()]
    if ids:
        cursor.execute("""
            SELECT u.id, u.uploaded_at,
                   COALESCE(up.full_name, u.uploaded_by_name) AS name
            FROM official_data_archive_updates u
            LEFT JOIN users up ON u.uploaded_by = up.id
            WHERE u.id IN (%s)
        """ % ', '.join(['%s'] * len(ids)), tuple(ids))
        latest = {r['id']: r for r in cursor.fetchall()}

    cursor.execute("""
        SELECT u.id, u.table_item_id, u.applied_at, u.stored_filename,
               COALESCE(up.full_name, u.uploaded_by_name) AS name
        FROM official_data_archive_updates u
        JOIN (SELECT table_item_id, MAX(applied_at) AS m
              FROM official_data_archive_updates
              WHERE status = 'applied' GROUP BY table_item_id) x
          ON x.table_item_id = u.table_item_id AND x.m = u.applied_at
        LEFT JOIN users up ON u.uploaded_by = up.id
        WHERE u.status = 'applied'
        ORDER BY u.id
    """)
    last = {}
    for r in cursor.fetchall():
        last[r['table_item_id']] = r      # 同時刻なら id の大きい方

    for t in rows:
        t['is_public'] = bool(t['is_public'])
        t['updater_inherited'] = not t['updater_group_id']
        if t['updater_inherited']:
            t['updater_group_id_eff'] = t['manager_group_id']
            t['updater_group_label'] = t['manager_group_name'] or ''
        else:
            t['updater_group_id_eff'] = t['updater_group_id']
            t['updater_group_label'] = t['updater_group_name'] or ''
        t['due_date'] = t['due_date'].isoformat() if t['due_date'] else ''
        p = pending.get(t['id'])
        if p:
            info = latest.get(p['latest_id'], {})
            t['pending_count'] = p['n']
            t['pending_by'] = info.get('name') or ''
            t['pending_at'] = fmt_minutes(info.get('uploaded_at'))
        else:
            t['pending_count'] = 0
            t['pending_by'] = ''
            t['pending_at'] = ''
        lr = last.get(t['id'])
        t['last_updater'] = (lr['name'] or '') if lr else ''
        t['last_updated_at'] = (lr['applied_at'].strftime('%Y-%m-%d %H:%M:%S')
                                if lr and lr['applied_at'] else '')
        t['last_kind'] = _update_kind(lr) if lr else ''
    return rows


@official_data_archive_bp.route('/api/status', methods=['GET'])
@login_required
def api_status():
    """更新状態一覧（テーブル名の辞書順）。閲覧権限で読める。"""
    user_id = session.get('user_id')
    if not can_view(user_id):
        return jsonify({'success': False, 'error': '権限がありません'}), 403
    try:
        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor(dictionary=True)
        rows = _status_rows(cursor)
        cursor.close(); conn.close()
        is_global = is_global_manager(user_id)
        eff = set() if is_global else _user_effective_group_ids(user_id)
        rows = [t for t in rows if can_see_item(user_id, t, is_global, eff)]
        for t in rows:
            t['can_submit'] = can_submit(user_id, t, is_global, eff)
        return jsonify({'success': True, 'status': rows,
                        'is_global': is_global,
                        'is_admin': _get_user_category(user_id) == 'admin',
                        'groups': _all_user_groups() if is_global else []})
    except Exception as e:
        logging.error("api_status error: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500


@official_data_archive_bp.route('/api/status/update', methods=['POST'])
@login_required
def api_status_update():
    """
    更新状態の1項目を書き換える（全体管理者のみ）。
    リクエスト: { "item_id": .., "field": "updater_group_id|due_date|final_status|is_public",
                 "value": .. }
    is_public は 1（公開中）／0（非公開＝準備中）。
    updater_group_id を空にすると，管理グループが更新依頼先を兼ねる状態に戻る。
    """
    user_id = session.get('user_id')
    if not is_global_manager(user_id):
        return jsonify({'success': False,
                        'error': '全体管理者のみ変更できます'}), 403
    data = request.json or {}
    item_id = data.get('item_id')
    field = data.get('field')
    value = data.get('value')
    if field not in ('updater_group_id', 'due_date', 'final_status', 'is_public'):
        return jsonify({'success': False, 'error': '項目の指定が不正です'}), 400
    if not _get_table_item(item_id):
        return jsonify({'success': False,
                        'error': '対象の公式テーブルが見つかりません'}), 404
    if field == 'is_public':
        value = 1 if str(value).strip().lower() in ('1', 'true', 'on', 'yes') else 0
    elif value in ('', None):
        value = None
    elif field == 'updater_group_id':
        try:
            value = int(value)
        except (TypeError, ValueError):
            return jsonify({'success': False, 'error': 'グループの指定が不正です'}), 400
        if value not in {g['id'] for g in _all_user_groups()}:
            return jsonify({'success': False, 'error': 'そのグループはありません'}), 400
    elif field == 'due_date':
        try:
            value = datetime.datetime.strptime(str(value), '%Y-%m-%d').date()
        except ValueError:
            return jsonify({'success': False, 'error': '日付の形式が不正です'}), 400
    else:
        value = str(value).strip()[:255] or None
    try:
        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor()
        cursor.execute("UPDATE official_data_archive_tables SET %s = %%s WHERE id = %%s"
                       % field, (value, item_id))
        conn.commit()
        cursor.close(); conn.close()
        return jsonify({'success': True})
    except Exception as e:
        logging.error("api_status_update error: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500


# ────────────────────────────────────────────
# 画面とAPI: テーブル単位の管理ダッシュボード
# ────────────────────────────────────────────

@official_data_archive_bp.route('/table/<int:item_id>')
@login_required
def table_page(item_id):
    """1つの公式テーブルの管理ダッシュボード（状態・申請・更新記録・版の遡り）。
    全体管理者（admin・公式データ集_管理者）のみ。"""
    user_id = session.get('user_id')
    if not can_view(user_id):
        return redirect_to_dashboard()
    if not is_global_manager(user_id):
        return redirect(url_for('official_data_archive.index'))
    return render_template('official_data_archive/table.html', item_id=item_id)


def _history_list(cursor, item):
    """そのテーブルの版の一覧（新しい順．本体は返さない）。"""
    cursor.execute("""
        SELECT h.id, h.recorded_at, h.kind, h.update_id, h.row_count, h.col_count,
               h.note, h.source_ref, us.full_name AS recorded_by_name
        FROM official_data_archive_history h
        LEFT JOIN users us ON h.recorded_by = us.id
        WHERE h.database_name = %s AND h.table_name = %s
        ORDER BY h.recorded_at DESC, h.id DESC
    """, (item['database_name'], item['table_name']))
    hist = cursor.fetchall()
    for h in hist:
        h['recorded_at'] = (h['recorded_at'].strftime('%Y-%m-%d %H:%M:%S')
                            if h['recorded_at'] else '')
        h['kind_label'] = HISTORY_KIND_LABELS.get(h['kind'], h['kind'])
    return hist


@official_data_archive_bp.route('/api/table/<int:item_id>', methods=['GET'])
@login_required
def api_table_detail(item_id):
    """管理ダッシュボードの中身：状態・更新記録（全件）・版の一覧・権限。全体管理者のみ。"""
    user_id = session.get('user_id')
    if not is_global_manager(user_id):
        return jsonify({'success': False,
                        'error': '管理画面は全体管理者のみ使えます'}), 403
    try:
        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor(dictionary=True)
        st = _status_rows(cursor, item_id)
        if not st:
            cursor.close(); conn.close()
            return jsonify({'success': False,
                            'error': '対象の公式テーブルが見つかりません'}), 404
        item = st[0]
        cursor.execute("SELECT note FROM official_data_archive_tables WHERE id=%s",
                       (item_id,))
        item['note'] = (cursor.fetchone() or {}).get('note')
        cursor.execute(_UPDATES_SELECT +
                       " WHERE u.table_item_id = %s ORDER BY u.uploaded_at DESC, u.id DESC",
                       (item_id,))
        updates = cursor.fetchall()
        hist = _history_list(cursor, item)
        cursor.close(); conn.close()

        is_global = is_global_manager(user_id)
        eff = set() if is_global else _user_effective_group_ids(user_id)
        _decorate_updates(updates, user_id, is_global, eff)

        item['row_count'] = None
        item['columns'] = []
        if item['database_name'] in DB_CHOICES:
            cols = _table_columns(item['table_name'], item['database_name'])
            item['columns'] = cols or []
            try:
                c2 = mysql.connector.connect(**DB_CHOICES[item['database_name']]())
                k = c2.cursor()
                k.execute("SELECT COUNT(*) FROM %s" % _q(item['table_name']))
                item['row_count'] = k.fetchone()[0]
                k.close(); c2.close()
            except Exception as e:
                logging.warning("official_data_archive row_count %s: %s",
                                item['table_name'], e)
        return jsonify({
            'success': True, 'item': item, 'updates': updates, 'history': hist,
            'can_submit': can_submit(user_id, item, is_global, eff),
            'is_global': is_global,
            'groups': _all_user_groups() if is_global else [],
        })
    except Exception as e:
        logging.error("api_table_detail error: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500


# ────────────────────────────────────────────
# API: 申請と更新の記録（全テーブル）
# ────────────────────────────────────────────

@official_data_archive_bp.route('/api/updates', methods=['GET'])
@login_required
def api_updates():
    """
    申請と更新の記録の一覧（提出日時の降順，500件まで）。
    全体管理者には全テーブルの記録を，それ以外の人には，更新担当になっている
    テーブルの記録と自分の申請だけを返す。
    あわせて，呼び出しユーザが申請できる公式テーブル（uploadable_items）と，
    転記・却下の可否（can_apply）を返す。
    """
    user_id = session.get('user_id')
    if not can_view(user_id):
        return jsonify({'success': False, 'error': '権限がありません'}), 403
    try:
        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor(dictionary=True)
        cursor.execute(_UPDATES_SELECT +
                       " ORDER BY u.uploaded_at DESC, u.id DESC LIMIT 500")
        updates = cursor.fetchall()
        cursor.execute("""
            SELECT id, table_name, database_name, display_name,
                   manager_group_id, updater_group_id
            FROM official_data_archive_tables
            ORDER BY table_name
        """)
        items = cursor.fetchall()
        cursor.close(); conn.close()

        is_global = is_global_manager(user_id)
        eff = set() if is_global else _user_effective_group_ids(user_id)
        if not is_global:
            updates = [u for u in updates
                       if u['uploaded_by'] == user_id
                       or can_submit(user_id, u, False, eff)]
        _decorate_updates(updates, user_id, is_global, eff)
        uploadable = [
            {'id': it['id'],
             'label': it['table_name'] +
                      ('（' + it['display_name'] + '）' if it['display_name'] else '')}
            for it in items if can_submit(user_id, it, is_global, eff)
        ]
        return jsonify({'success': True, 'updates': updates,
                        'uploadable_items': uploadable, 'can_apply': is_global,
                        'is_global': is_global})
    except Exception as e:
        logging.error("api_updates error: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500


@official_data_archive_bp.route('/api/updates/upload', methods=['POST'])
@login_required
def api_update_upload():
    """
    更新申請（Excelの提出）。multipart/form-data：
        item_id    : 公式テーブル登録簿のid
        note       : メモ（任意）
        excel_file : .xlsx ファイル
    更新依頼先の所属者（または全体管理者）のみ。
    受付時に列構成と制約（NOT NULL・PRIMARY/UNIQUE の重複）を点検し，違反は受け付けない。
    """
    user_id = session.get('user_id')
    path = None
    try:
        item_id = request.form.get('item_id', type=int)
        note    = (request.form.get('note') or '').strip()[:255] or None
        f       = request.files.get('excel_file')

        item = _get_table_item(item_id)
        if not item:
            return jsonify({'success': False,
                            'error': '対象の公式テーブルが見つかりません'}), 404
        if not can_submit(user_id, item):
            return jsonify({'success': False,
                            'error': 'このテーブルの更新申請をする権限がありません'
                                     '（更新担当のグループに所属していません）'}), 403
        if item['database_name'] not in DB_CHOICES or not _write_table_ok(item['table_name']):
            return jsonify({'success': False,
                            'error': 'このテーブルは更新の対象にできません'}), 400
        if not f or not f.filename:
            return jsonify({'success': False,
                            'error': 'Excelファイルを選択してください'}), 400
        if not f.filename.lower().endswith('.xlsx'):
            return jsonify({'success': False,
                            'error': '.xlsx ファイルのみ受け付けます'}), 400
        if request.content_length and request.content_length > UPLOAD_MAX_BYTES:
            return jsonify({'success': False,
                            'error': 'ファイルが大きすぎます（10MBまで）'}), 400

        columns = _table_columns(item['table_name'], item['database_name'])
        if columns is None:
            return jsonify({'success': False,
                            'error': '対象テーブルの列構成を取得できません'}), 500

        now = get_jst_now()
        stored = 'upd_{0}_u{1}_i{2}.xlsx'.format(
            now.strftime('%Y%m%d%H%M%S'), user_id, item_id)
        path = os.path.join(_upload_dir(), stored)
        f.save(path)

        try:
            header, rows = _read_xlsx(path)
        except Exception as xe:
            raise _UserError(f'Excelの読み取りに失敗しました：{xe}')
        err = _check_header(header, columns)
        if err:
            raise _UserError(err)
        rows, filled, problems = _check_rows(item['database_name'],
                                             item['table_name'], header, rows)
        if problems:
            raise _UserError('制約違反のため受け付けられません。xlsx を修正して'
                             '再申請してください。\n' + '\n'.join(problems))

        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO official_data_archive_updates
                (table_item_id, table_name, database_name,
                 original_filename, stored_filename, note,
                 uploaded_by, uploaded_at, status, row_count)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'pending', %s)
        """, (item_id, item['table_name'], item['database_name'],
              f.filename[:255], stored, note, user_id, now, len(rows)))
        conn.commit()
        new_id = cursor.lastrowid
        cursor.close(); conn.close()
        return jsonify({'success': True, 'id': new_id, 'rows': len(rows),
                        'filled': filled})
    except _UserError as ue:
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass
        return jsonify({'success': False, 'error': str(ue)}), 400
    except Exception as e:
        logging.error("api_update_upload error: %s", e)
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass
        return jsonify({'success': False, 'error': str(e)}), 500


def _get_update(update_id):
    """更新レコード1件。なければ None。"""
    try:
        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
            SELECT u.*, t.manager_group_id, t.updater_group_id
            FROM official_data_archive_updates u
            LEFT JOIN official_data_archive_tables t
                   ON u.table_item_id = t.id
            WHERE u.id = %s
        """, (update_id,))
        return cursor.fetchone()
    except Exception as e:
        logging.error("official_data_archive _get_update: %s", e)
        return None
    finally:
        if 'conn' in locals() and conn.is_connected():
            cursor.close(); conn.close()


@official_data_archive_bp.route('/api/updates/file', methods=['GET'])
@login_required
def api_update_file():
    """申請されたファイル（xlsx）のダウンロード。パラメータ: id"""
    from flask import send_file
    user_id = session.get('user_id')
    u = _get_update(request.args.get('id', type=int))
    if not u:
        return jsonify({'success': False,
                        'error': '更新レコードが見つかりません'}), 404
    if not (is_global_manager(user_id) or u['uploaded_by'] == user_id
            or can_submit(user_id, u, False)):
        return jsonify({'success': False, 'error': '権限がありません'}), 403
    if not str(u.get('stored_filename') or '').startswith('upd_'):
        return jsonify({'success': False,
                        'error': 'この記録には申請ファイルがありません'}), 404
    path = os.path.join(_upload_dir(), os.path.basename(u['stored_filename']))
    if not os.path.exists(path):
        return jsonify({'success': False,
                        'error': '提供ファイルが見つかりません'}), 404
    return send_file(path, as_attachment=True,
                     download_name=u['original_filename'] or u['stored_filename'])


def _set_update_status(update_id, sql_set, args):
    conn = mysql.connector.connect(**DatabaseConfig.default())
    try:
        cursor = conn.cursor()
        cursor.execute("UPDATE official_data_archive_updates SET " + sql_set +
                       " WHERE id = %s", tuple(args) + (update_id,))
        conn.commit()
        n = cursor.rowcount
        cursor.close()
        return n
    finally:
        if conn.is_connected():
            conn.close()


@official_data_archive_bp.route('/api/updates/apply', methods=['POST'])
@login_required
def api_update_apply():
    """
    転記（全体管理者のみ）。リクエスト: { "id": 更新レコードのid, "force": 任意 }
    手順：
      0. 申請の後にテーブルが別の転記・ロールバックで変わっていれば 409（stale）．
         force=true なら続行する．
      1. 申請を 'applying' に切り替える（同じ申請の二重転記を防ぐ）
      2. 申請Excelを読み直し，列構成と制約を再点検する
      3. 現在の全行を版として更新記録（official_data_archive_history）に保存する
      4. 全件削除→挿入（単一トランザクション．失敗時は巻き戻し，3の版も取り消す）
      5. 申請を applied に，テーブルの最終状態を「正常終了」にする
    失敗したときは申請を 'pending' に戻す。
    """
    user_id = session.get('user_id')
    if not is_global_manager(user_id):
        return jsonify({'success': False,
                        'error': '転記は全体管理者のみ実行できます'}), 403
    data = request.json or {}
    u = _get_update(data.get('id'))
    if not u:
        return jsonify({'success': False,
                        'error': '更新レコードが見つかりません'}), 404
    if u['status'] not in ('pending', 'applying'):
        return jsonify({'success': False,
                        'error': 'このレコードはすでに処理済みです'
                                 f"（{UPDATE_STATUS_LABELS.get(u['status'], u['status'])}）"}), 400
    item = _get_table_item(u['table_item_id'])
    if not item:
        return jsonify({'success': False,
                        'error': '対象のテーブルが登録簿から外れているため転記できません'}), 400
    if (item['table_name'], item['database_name']) != (u['table_name'], u['database_name']):
        return jsonify({'success': False,
                        'error': '登録簿の所在が申請時と変わっているため転記できません'}), 400
    table, db = item['table_name'], item['database_name']
    if db not in DB_CHOICES or not _write_table_ok(table):
        return jsonify({'success': False,
                        'error': 'このテーブルには転記できません（名前が不正か，保護対象のテーブルです）'}), 400
    if not str(u.get('stored_filename') or '').startswith('upd_'):
        return jsonify({'success': False, 'error': 'この記録には申請ファイルがありません'}), 400
    path = os.path.join(_upload_dir(), os.path.basename(u['stored_filename']))
    if not os.path.exists(path):
        return jsonify({'success': False,
                        'error': '提供ファイルが見つかりません'}), 404

    now = get_jst_now()
    # ── 0. 申請後の変更の確認 ──
    conn = mysql.connector.connect(**DatabaseConfig.default())
    cursor = conn.cursor(dictionary=True)
    last = _last_change_at(cursor, item['id'])
    cursor.close(); conn.close()
    if last and u['uploaded_at'] and last >= u['uploaded_at'] and not data.get('force'):
        return jsonify({'success': False, 'stale': True,
                        'error': ('この申請の提出（{0}）のあと，{1} にこのテーブルは'
                                  '別の転記またはロールバックで書き換えられています。'
                                  'このまま転記すると，その変更は申請の内容で上書きされます。')
                        .format(fmt_minutes(u['uploaded_at']), fmt_minutes(last))}), 409

    # ── 1. 申請を押さえる ──
    limit = now - datetime.timedelta(minutes=APPLYING_TIMEOUT_MIN)
    conn = mysql.connector.connect(**DatabaseConfig.default())
    cursor = conn.cursor()
    cursor.execute("""
        UPDATE official_data_archive_updates
        SET status='applying', applied_by=%s, applied_at=%s
        WHERE id = %s
          AND (status = 'pending' OR (status = 'applying' AND applied_at < %s))
    """, (user_id, now, u['id'], limit))
    conn.commit()
    claimed = cursor.rowcount == 1
    cursor.close(); conn.close()
    if not claimed:
        return jsonify({'success': False,
                        'error': 'この申請はほかの操作で転記中か，すでに処理済みです'}), 409

    hist_id = None
    try:
        # ── 2. 再読込と再点検 ──
        try:
            header, rows = _read_xlsx(path)
        except Exception as xe:
            raise _UserError(f'Excelの読み取りに失敗しました：{xe}')
        columns = _table_columns(table, db)
        if columns is None:
            raise RuntimeError('対象テーブルの列構成を取得できません')
        err = _check_header(header, columns)
        if err:
            raise _UserError(err)
        rows, filled, problems = _check_rows(db, table, header, rows)
        if problems:
            raise _UserError('制約違反のため転記できません。申請者に xlsx の'
                             '修正と再申請を依頼してください。\n' + '\n'.join(problems))

        # ── 3. 現在の全行を版として保存 ──
        cur_cols, cur_rows = _read_table(db, table)
        hist_id = _save_history(item, 'before_apply', cur_cols, cur_rows,
                                f'更新 #{u["id"]} の転記の直前', user_id,
                                update_id=u['id'])
        # ── 4. 全件置換 ──
        try:
            count = _replace_table(db, table, header, rows)
        except Exception:
            _delete_history(hist_id)
            hist_id = None
            raise

        # ── 5. 記録 ──
        done = get_jst_now()
        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor()
        cursor.execute("""
            UPDATE official_data_archive_updates
            SET status='applied', applied_by=%s, applied_at=%s,
                history_id=%s, row_count=%s
            WHERE id=%s
        """, (user_id, done, hist_id, count, u['id']))
        cursor.execute("""
            UPDATE official_data_archive_tables SET final_status=%s WHERE id=%s
        """, ('正常終了', item['id']))
        conn.commit()
        cursor.close(); conn.close()
        return jsonify({'success': True, 'rows': count, 'filled': filled,
                        'history_id': hist_id})
    except _UserError as ue:
        _set_update_status(u['id'], "status='pending', applied_by=NULL, applied_at=NULL", [])
        return jsonify({'success': False, 'error': str(ue)}), 400
    except Exception as e:
        logging.error("api_update_apply error (id=%s): %s", u['id'], e)
        _set_update_status(u['id'], "status='pending', applied_by=NULL, applied_at=NULL", [])
        return jsonify({'success': False,
                        'error': f'転記に失敗しました（テーブルは転記前のままです）：{e}'}), 500


@official_data_archive_bp.route('/api/updates/reject', methods=['POST'])
@login_required
def api_update_reject():
    """
    却下（全体管理者のみ）。リクエスト: { "id": ..., "reason": "（任意）" }
    提供ファイルは記録として残す。
    """
    user_id = session.get('user_id')
    if not is_global_manager(user_id):
        return jsonify({'success': False,
                        'error': '却下は全体管理者のみ実行できます'}), 403
    try:
        data   = request.json or {}
        u      = _get_update(data.get('id'))
        reason = (data.get('reason') or '').strip()[:255] or None
        if not u:
            return jsonify({'success': False,
                            'error': '更新レコードが見つかりません'}), 404
        if u['status'] != 'pending':
            return jsonify({'success': False,
                            'error': 'このレコードは却下できません（申請中ではありません）'}), 400
        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor()
        cursor.execute("""
            UPDATE official_data_archive_updates
            SET status='rejected', applied_by=%s, applied_at=%s,
                reject_reason=%s
            WHERE id=%s AND status='pending'
        """, (user_id, get_jst_now(), reason, u['id']))
        conn.commit()
        cursor.close(); conn.close()
        return jsonify({'success': True})
    except Exception as e:
        logging.error("api_update_reject error: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500


# ────────────────────────────────────────────
# API: 版（更新記録）の取り出しとロールバック
# ────────────────────────────────────────────

def _get_history(hist_id):
    conn = mysql.connector.connect(**DatabaseConfig.default())
    try:
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT * FROM official_data_archive_history WHERE id = %s",
                       (hist_id,))
        r = cursor.fetchone()
        cursor.close()
        return r
    finally:
        if conn.is_connected():
            conn.close()


@official_data_archive_bp.route('/api/history/download', methods=['GET'])
@login_required
def api_history_download():
    """版の内容をXLSXでダウンロードする（全体管理者のみ．登録簿にあるテーブルの版のみ）。"""
    import io
    import openpyxl
    from openpyxl.styles import PatternFill, Font
    from flask import send_file
    user_id = session.get('user_id')
    if not is_global_manager(user_id):
        return jsonify({'success': False, 'error': '全体管理者のみ取り出せます'}), 403
    h = _get_history(request.args.get('id', type=int))
    if not h:
        return jsonify({'success': False, 'error': '記録が見つかりません'}), 404
    if not _registry_lookup(h['table_name'], h['database_name']):
        return jsonify({'success': False, 'error': 'アクセス不可'}), 403
    try:
        columns, rows = _snap_decode(h['snapshot'], h['snapshot_format'])
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = h['table_name'][:31]
        ws.append(columns)
        for r in rows:
            ws.append([('(binary)' if isinstance(v, dict) else v) for v in r])
        for cell in ws[1]:
            cell.fill = PatternFill('solid', fgColor='1A3A5C')
            cell.font = Font(color='FFFFFF', bold=True)
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        stamp = h['recorded_at'].strftime('%Y%m%d%H%M') if h['recorded_at'] else ''
        return send_file(
            buf, as_attachment=True,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            download_name=f"{h['table_name']}_記録{h['id']}_{stamp}.xlsx")
    except Exception as e:
        logging.error("api_history_download error: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500


@official_data_archive_bp.route('/api/history/rollback', methods=['POST'])
@login_required
def api_history_rollback():
    """
    版を本番テーブルに戻す（全体管理者のみ）。リクエスト: { "id": 記録id }
    戻す前に現在の全行を版として保存し，戻した操作も更新記録に1行残す。
    版の列構成が現在のテーブルと一致しない場合は戻さない。
    """
    user_id = session.get('user_id')
    if not is_global_manager(user_id):
        return jsonify({'success': False,
                        'error': 'ロールバックは全体管理者のみ実行できます'}), 403
    data = request.json or {}
    h = _get_history(data.get('id'))
    if not h:
        return jsonify({'success': False, 'error': '記録が見つかりません'}), 404
    reg = _registry_lookup(h['table_name'], h['database_name'])
    if not reg:
        return jsonify({'success': False,
                        'error': 'このテーブルは登録簿にないため戻せません'}), 400
    table, db = reg['table_name'], reg['database_name']
    if db not in DB_CHOICES or not _write_table_ok(table):
        return jsonify({'success': False,
                        'error': 'このテーブルには書き戻せません（保護対象です）'}), 400
    before_id = None
    try:
        columns, rows = _snap_decode(h['snapshot'], h['snapshot_format'])
        cur_cols = _table_columns(table, db)
        if cur_cols is None:
            raise RuntimeError('対象テーブルの列構成を取得できません')
        if set(columns) != set(cur_cols):
            miss = sorted(set(cur_cols) - set(columns))
            extra = sorted(set(columns) - set(cur_cols))
            return jsonify({'success': False,
                            'error': '列構成が現在のテーブルと違うため戻せません'
                                     + ('（版に無い列：' + '、'.join(miss) + '）' if miss else '')
                                     + ('（現在のテーブルに無い列：' + '、'.join(extra) + '）' if extra else '')}), 400
        item = {'id': reg['id'], 'database_name': db, 'table_name': table}
        now_cols, now_rows = _read_table(db, table)
        before_id = _save_history(item, 'before_rollback', now_cols, now_rows,
                                  f'記録 #{h["id"]} の版に戻す直前', user_id)
        try:
            count = _replace_table(db, table, columns,
                                   [[_snap_back(v) for v in r] for r in rows])
        except Exception:
            _delete_history(before_id)
            before_id = None
            raise
        now = get_jst_now()
        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO official_data_archive_updates
                (table_item_id, table_name, database_name,
                 original_filename, stored_filename, note,
                 uploaded_by, uploaded_at, status, applied_by, applied_at,
                 row_count, history_id, source_ref)
            VALUES (%s, %s, %s, NULL, %s, %s, %s, %s, 'applied', %s, %s,
                    %s, %s, %s)
        """, (reg['id'], table, db, f'rollback:{h["id"]}',
              f'記録 #{h["id"]}（{fmt_minutes(h["recorded_at"])}）の版に戻す',
              user_id, now, user_id, now, count, before_id,
              f'rollback:{before_id}'))
        cursor.execute("UPDATE official_data_archive_history SET update_id=%s WHERE id=%s",
                       (cursor.lastrowid, before_id))
        cursor.execute("UPDATE official_data_archive_tables SET final_status=%s WHERE id=%s",
                       (f'ロールバック（記録 #{h["id"]}）', reg['id']))
        conn.commit()
        cursor.close(); conn.close()
        return jsonify({'success': True, 'rows': count, 'before_id': before_id})
    except Exception as e:
        logging.error("api_history_rollback error (id=%s): %s", data.get('id'), e)
        return jsonify({'success': False,
                        'error': f'ロールバックに失敗しました（テーブルは元のままです）：{e}'}), 500


# ────────────────────────────────────────────
# API: 過去の記録の取り込み（旧 _bak_ 表・テーブルポスト）
# ────────────────────────────────────────────

@official_data_archive_bp.route('/api/legacy/import', methods=['POST'])
@login_required
def api_legacy_import():
    """
    過去の記録を版として取り込む（全体管理者のみ．何度実行しても同じ結果）。
      ・旧方式の転記で作られたバックアップ表（updates.backup_table）
      ・テーブルポストの更新記録（table_post_history．登録簿にあるテーブルの分）
    取り込んだ版は source_ref（'bak:<db>.<表>'／'table_post_history:<id>'）で重複を防ぐ。
    """
    user_id = session.get('user_id')
    if not is_global_manager(user_id):
        return jsonify({'success': False, 'error': '全体管理者のみ実行できます'}), 403
    res = {'bak_imported': 0, 'bak_skipped': 0, 'bak_missing': [],
           'tp_imported': 0, 'tp_skipped': 0, 'tp_unregistered': 0,
           'tp_available': False, 'errors': []}
    try:
        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""SELECT source_ref FROM official_data_archive_history
                          WHERE source_ref IS NOT NULL""")
        existing = {r['source_ref'] for r in cursor.fetchall()}
        cursor.execute("""
            SELECT id, table_item_id, table_name, database_name, backup_table,
                   applied_by, applied_at
            FROM official_data_archive_updates
            WHERE backup_table IS NOT NULL AND backup_table <> ''
            ORDER BY id
        """)
        baks = cursor.fetchall()
        cursor.execute("""SELECT id, table_name, database_name
                          FROM official_data_archive_tables""")
        registry = {(r['database_name'], r['table_name']): r['id']
                    for r in cursor.fetchall()}
        cursor.execute("""SELECT id, source_ref FROM official_data_archive_updates
                          WHERE source_ref LIKE 'table_post:%%'""")
        tp_refs = {r['source_ref']: r['id'] for r in cursor.fetchall()}
        cursor.execute("""
            SELECT COUNT(*) AS n FROM information_schema.tables
            WHERE table_schema = DATABASE() AND table_name = %s
        """, (TP_HISTORY_T,))
        tp_available = cursor.fetchone()['n'] > 0
        tp_ids = []
        if tp_available:
            cursor.execute("SELECT id, database_name, table_name FROM %s ORDER BY id"
                           % TP_HISTORY_T)
            tp_ids = cursor.fetchall()
        cursor.close(); conn.close()
        res['tp_available'] = tp_available

        # ── 旧バックアップ表 ──
        for b in baks:
            ref = 'bak:%s.%s' % (b['database_name'], b['backup_table'])
            if ref in existing:
                res['bak_skipped'] += 1
                continue
            if b['database_name'] not in DB_CHOICES or not LEGACY_BAK_RE.match(b['backup_table']):
                res['errors'].append(f'{b["backup_table"]}：名前か所在DBが規則に合いません')
                continue
            try:
                cols, rows = _read_table(b['database_name'], b['backup_table'])
            except Exception:
                res['bak_missing'].append(b['backup_table'])
                continue
            hid = _save_history(
                {'id': b['table_item_id'], 'database_name': b['database_name'],
                 'table_name': b['table_name']},
                'legacy_bak', cols, rows,
                f'更新 #{b["id"]} の転記の直前（旧バックアップ表 {b["backup_table"]}）',
                b['applied_by'], update_id=b['id'], source_ref=ref,
                recorded_at=b['applied_at'])
            existing.add(ref)
            res['bak_imported'] += 1
            _set_update_status(b['id'], "history_id = COALESCE(history_id, %s)", [hid])

        # ── テーブルポスト ──
        for t in tp_ids:
            ref = f'{TP_HISTORY_T}:{t["id"]}'
            if ref in existing:
                res['tp_skipped'] += 1
                continue
            ldb = _logical_db(t['database_name'])
            item_id = registry.get((ldb, t['table_name']))
            if not item_id:
                res['tp_unregistered'] += 1
                continue
            conn = mysql.connector.connect(**DatabaseConfig.default())
            cursor = conn.cursor(dictionary=True)
            cursor.execute("SELECT * FROM %s WHERE id = %%s" % TP_HISTORY_T, (t['id'],))
            th = cursor.fetchone()
            cursor.close(); conn.close()
            try:
                snap = json.loads(th['snapshot'] or '{}')
                cols, rows = snap['columns'], snap['rows']
            except Exception as e:
                res['errors'].append(f'テーブルポスト記録 #{t["id"]}：版を読めません（{e}）')
                continue
            if th.get('request_id'):
                upd = tp_refs.get(f'table_post:{th["request_id"]}')
            else:
                upd = tp_refs.get(f'table_post:rb:{th["id"]}')
            _save_history(
                {'id': item_id, 'database_name': ldb, 'table_name': t['table_name']},
                'table_post', cols, rows,
                'テーブルポスト記録 #%s：%s' % (th['id'], th.get('note') or ''),
                None, update_id=upd, source_ref=ref, recorded_at=th['recorded_at'])
            existing.add(ref)
            res['tp_imported'] += 1
        return jsonify(dict(res, success=True))
    except Exception as e:
        logging.error("api_legacy_import error: %s", e)
        return jsonify(dict(res, success=False, error=str(e))), 500


@official_data_archive_bp.route('/api/legacy/drop_bak', methods=['POST'])
@login_required
def api_legacy_drop_bak():
    """
    版として取り込み済みの旧バックアップ表を DROP する（admin のみ）。
    取り込んだ版の行数と表の行数が一致するものだけを消す。
    リクエスト: { "confirm": "drop" }
    """
    user_id = session.get('user_id')
    if _get_user_category(user_id) != 'admin':
        return jsonify({'success': False, 'error': 'admin のみ実行できます'}), 403
    if (request.json or {}).get('confirm') != 'drop':
        return jsonify({'success': False, 'error': '確認の指定がありません'}), 400
    dropped, kept = [], []
    try:
        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""SELECT source_ref, row_count FROM official_data_archive_history
                          WHERE kind = 'legacy_bak' AND source_ref LIKE 'bak:%%'""")
        refs = cursor.fetchall()
        cursor.close(); conn.close()
        for r in refs:
            db, _, tbl = r['source_ref'][4:].partition('.')
            if db not in DB_CHOICES or not LEGACY_BAK_RE.match(tbl or ''):
                kept.append(tbl + '（名前が規則に合わない）')
                continue
            try:
                c = mysql.connector.connect(**DB_CHOICES[db]())
                k = c.cursor()
                k.execute("""SELECT COUNT(*) FROM information_schema.tables
                             WHERE table_schema = DATABASE() AND table_name = %s""", (tbl,))
                if k.fetchone()[0] == 0:
                    k.close(); c.close()
                    continue
                k.execute("SELECT COUNT(*) FROM %s" % _q(tbl))
                n = k.fetchone()[0]
                if n != r['row_count']:
                    kept.append(f'{tbl}（行数が版と違う：表 {n}／版 {r["row_count"]}）')
                else:
                    k.execute("DROP TABLE %s" % _q(tbl))
                    dropped.append(tbl)
                k.close(); c.close()
            except Exception as e:
                kept.append(f'{tbl}（{e}）')
        return jsonify({'success': True, 'dropped': dropped, 'kept': kept})
    except Exception as e:
        logging.error("api_legacy_drop_bak error: %s", e)
        return jsonify({'success': False, 'error': str(e),
                        'dropped': dropped, 'kept': kept}), 500


# ────────────────────────────────────────────
# API: Excel から公式テーブルを新規作成（2026-12-01）
#   FUJIN-P の公式データ集は「収集」に焦点を当てる．データの入った Excel を
#   アップロードすると，列の型を推定してテーブルを作り，全行を入れて登録簿に載せる．
#   整理（正規化・主キー・外部キー・列の意味づけ）は FUJIN-T に先送りする．
#     1. /api/tables/create/preview … 読み取りと型の推定（何も作らない）
#     2. /api/tables/create         … 作成・投入・登録（同じファイルをもう一度送る）
#   ・型は INT／VARCHAR(n)／TEXT／DATE／DATETIME の5つだけ（DATE・DATETIME は 2026-12-06 追加）．
#     推定は下見の目安で，登録者が確かめて決める．小数などは文字列（VARCHAR）として入れる．
#   ・主キーは持たない（これまでの公式テーブルに合わせる）．列はすべて NULL 可．
#   ・作ったテーブルは「準備中」（非公開）で登録簿に載る．
#   ・元の Excel は更新記録（種別「新規作成」）の申請ファイルとして残す．
#   ・既存のテーブルは決して上書きしない．投入や登録に失敗したときだけ，
#     この要求で作ったばかりのテーブルを DROP して元に戻す．
# ────────────────────────────────────────────

CREATE_PREVIEW_ROWS = 20
CREATE_MAX_COLS = 300
VARCHAR_MAX = 1000                      # VARCHAR(n) の n の上限（それより長ければ TEXT）
VARCHAR_STEPS = (10, 20, 50, 100, 255, 500, 1000)
_INT32 = 2 ** 31 - 1
_INT_STR_RE = re.compile(r'^[+-]?(0|[1-9]\d{0,9})$')
_COMMA_INT_RE = re.compile(r'^[+-]?\d{1,3}(,\d{3})+$')
_TYPE_RE = re.compile(r'^(int|text|date|datetime|varchar\((\d{1,4})\))$')
# 日付・日時として読む文字列：2026-04-01／2026/4/1／2026.4.1／2026年4月1日，
# 後ろに時刻（10:05 や 10:05:30）が付けば日時
_DATE_TEXT_RE = re.compile(
    r'^(\d{4})(?:[-/.](\d{1,2})[-/.](\d{1,2})|年(\d{1,2})月(\d{1,2})日)'
    r'(?:[ T　]+(\d{1,2}):(\d{2})(?::(\d{2}))?)?$')


def _to_datetime(v):
    """日付・日時として読めれば (datetime, 時刻があるか) を，読めなければ None。"""
    if isinstance(v, datetime.datetime):
        return v, v.time() != datetime.time(0)
    if isinstance(v, datetime.date):
        return datetime.datetime(v.year, v.month, v.day), False
    if not isinstance(v, str):
        return None
    m = _DATE_TEXT_RE.match(v.strip())
    if not m:
        return None
    g = m.groups()
    y = int(g[0])
    mo, d = (int(g[1]), int(g[2])) if g[1] else (int(g[3]), int(g[4]))
    hh, mi, ss = int(g[5] or 0), int(g[6] or 0), int(g[7] or 0)
    try:
        return datetime.datetime(y, mo, d, hh, mi, ss), g[5] is not None
    except ValueError:
        return None


def _read_sheet(path, sheet=None, header_row=1):
    """
    xlsx の指定シート（既定は作業中のシート）を読み，
    (シート名一覧, シート名, header(list), rows(list of list), lines) を返す。
    lines は各行の Excel 上の行番号。
    header_row 行目を見出しとみなし，それより上の行は読み飛ばす。
    右端の空見出しの列は落とし，完全に空の行は飛ばす。
    """
    import openpyxl
    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    try:
        names = wb.sheetnames
        ws = wb[sheet] if sheet in names else wb.active
        header, rows, lines = [], [], []
        for i, row in enumerate(ws.iter_rows(values_only=True), 1):
            if i < header_row:
                continue
            if i == header_row:
                header = ['' if c is None else str(c).strip() for c in row]
                while header and not header[-1]:
                    header.pop()
                continue
            vals = list(row)[:len(header)]
            vals += [None] * (len(header) - len(vals))
            vals = [(v.strip() or None) if isinstance(v, str) else v for v in vals]
            if all(v is None for v in vals):
                continue
            rows.append(vals)
            lines.append(i)
            if len(rows) > UPLOAD_MAX_ROWS:
                raise _UserError(f'行数が上限（{UPLOAD_MAX_ROWS}行）を超えています')
        # 見出しが空で中身も空の列（はみ出した書式など）は落とす
        keep = [j for j in range(len(header))
                if header[j] or any(r[j] is not None for r in rows)]
        if len(keep) < len(header):
            header = [header[j] for j in keep]
            rows = [[r[j] for j in keep] for r in rows]
        return names, ws.title, header, rows, lines
    finally:
        wb.close()


def _fix_column_names(header):
    """
    見出しを列名に整える。(names, notes) を返す。
    空の見出しは「列N」，60文字を超える名前は切り詰め，重複には _2, _3 … を付ける。
    """
    names, notes, used = [], [], set()
    for k, h in enumerate(header, 1):
        n = ((h or '').replace('`', '').replace('%', '％')
             .replace('\n', ' ').replace('\r', ' ').strip())
        if not n:
            n = f'列{k}'
            notes.append(f'{k}列目の見出しが空なので「{n}」にしました')
        if len(n) > 60:
            notes.append(f'{k}列目の見出しが長いので60文字で切りました')
            n = n[:60].rstrip()
        base, j = n, 2
        while n.lower() in used:
            n = f'{base}_{j}'
            j += 1
        if n != base:
            notes.append(f'{k}列目の見出し「{base}」が重なるので「{n}」にしました')
        used.add(n.lower())
        names.append(n)
    return names, notes


def _to_text(v):
    """値を文字列にする（整数値の小数は .0 を付けず，日付は YYYY-MM-DD）。"""
    if v is None:
        return None
    if isinstance(v, bool):
        return '1' if v else '0'
    if isinstance(v, float) and v.is_integer() and abs(v) < 1e15:
        return str(int(v))
    if isinstance(v, datetime.datetime):
        return v.strftime('%Y-%m-%d %H:%M:%S' if v.time() != datetime.time(0)
                          else '%Y-%m-%d')
    if isinstance(v, (datetime.date, datetime.time)):
        return v.isoformat()
    return str(v)


def _to_int(v):
    """整数として読めれば int，読めなければ None（bool・日付・先頭0の番号は整数にしない）。"""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        n = v
    elif isinstance(v, float):
        if not v.is_integer():
            return None
        n = int(v)
    elif isinstance(v, str):
        s = v.strip()
        if _COMMA_INT_RE.match(s):
            s = s.replace(',', '')
        if not _INT_STR_RE.match(s):
            return None
        n = int(s)
    else:
        return None
    return n if abs(n) <= _INT32 else None


def _varchar_len(maxlen):
    """最長の文字数に余裕（およそ2倍）を持たせた VARCHAR の長さ。入らなければ None。"""
    for want in (maxlen * 2, maxlen):
        for n in VARCHAR_STEPS:
            if want <= n:
                return n
    return None


def _infer_type(values):
    """1列分の値から型（'int'／'date'／'datetime'／'varchar(n)'／'text'）を推定する。"""
    vals = [v for v in values if v is not None]
    if vals and all(_to_int(v) is not None for v in vals):
        return 'int'
    if vals:
        dts = [_to_datetime(v) for v in vals]
        if all(x is not None for x in dts):
            return 'datetime' if any(x[1] for x in dts) else 'date'
    maxlen = max((len(_to_text(v)) for v in vals), default=0)
    n = _varchar_len(maxlen)
    return f'varchar({n})' if n else 'text'


def _type_ddl(t):
    m = _TYPE_RE.match(t or '')
    if not m:
        return None
    if m.group(1) == 'int':
        return 'INT'
    if m.group(1) == 'text':
        return 'TEXT'
    if m.group(1) == 'date':
        return 'DATE'
    if m.group(1) == 'datetime':
        return 'DATETIME'
    n = int(m.group(2))
    return f'VARCHAR({n})' if 1 <= n <= VARCHAR_MAX else None


def _convert(v, t):
    """値を型 t の値にする。入らなければ ValueError。"""
    if v is None:
        return None
    if t == 'int':
        n = _to_int(v)
        if n is None:
            raise ValueError('整数ではありません')
        return n
    if t in ('date', 'datetime'):
        x = _to_datetime(v)
        if x is None:
            raise ValueError('日付・日時として読めません')
        if t == 'date':
            if x[1]:
                raise ValueError('時刻が付いています（DATETIME にしてください）')
            return x[0].date()
        return x[0]
    s = _to_text(v)
    if t.startswith('varchar('):
        n = int(t[8:-1])
        if len(s) > n:
            raise ValueError(f'{n}文字を超えています')
    return s


def _create_parse_request():
    """
    preview／create 共通：アップロードされた Excel を一時保存して読み，
    型を推定（指定があれば上書き）して値を変換する。
    """
    f = request.files.get('excel_file')
    if not f or not f.filename:
        raise _UserError('Excelファイルを選択してください')
    if not f.filename.lower().endswith('.xlsx'):
        raise _UserError('.xlsx ファイルのみ受け付けます')
    if request.content_length and request.content_length > UPLOAD_MAX_BYTES:
        raise _UserError('ファイルが大きすぎます（10MBまで）')
    sheet = (request.form.get('sheet') or '').strip() or None
    header_row = request.form.get('header_row', type=int) or 1
    if header_row < 1 or header_row > 100:
        raise _UserError('見出しの行は 1〜100 で指定してください')

    user_id = session.get('user_id')
    now = get_jst_now()
    stored = 'upd_new_{0}_u{1}.xlsx'.format(now.strftime('%Y%m%d%H%M%S%f'), user_id)
    path = os.path.join(_upload_dir(), stored)
    f.save(path)
    try:
        try:
            sheets, sheet, header, raw, lines = _read_sheet(path, sheet, header_row)
        except _UserError:
            raise
        except Exception as xe:
            raise _UserError(f'Excelの読み取りに失敗しました：{xe}')
        if not header:
            raise _UserError(f'{header_row}行目（見出しの行）が空です。見出しの行の番号を確かめてください')
        if len(header) > CREATE_MAX_COLS:
            raise _UserError(f'列が多すぎます（{CREATE_MAX_COLS}列まで）')
        names, notes = _fix_column_names(header)
        inferred = [_infer_type([r[j] for r in raw]) for j in range(len(names))]

        types = list(inferred)
        try:
            override = json.loads(request.form.get('types') or '[]')
        except ValueError:
            override = []
        if isinstance(override, list) and len(override) == len(types):
            for j, t in enumerate(override):
                if isinstance(t, str) and _type_ddl(t.lower()):
                    types[j] = t.lower()
        # 行サイズの上限（約64KB．VARCHAR は1文字4バイトで数える）
        width = sum(4 * int(t[8:-1]) + 2 if t.startswith('varchar(') else
                    (4 if t == 'int' else 12) for t in types)
        errors = []
        if width > 60000:
            errors.append('VARCHAR の長さの合計が大きすぎて MySQL の1行の上限を超えます。'
                          '長い列を TEXT にするか，長さを短くしてください')

        rows, err_by_col = [], {}
        for i, r in enumerate(raw):
            out = []
            for j, v in enumerate(r):
                try:
                    out.append(_convert(v, types[j]))
                except (ValueError, TypeError) as ce:
                    out.append(None)
                    err_by_col.setdefault(j, []).append((lines[i], v, str(ce)))
            rows.append(out)
        for j, lst in err_by_col.items():
            head = '，'.join(f'{ln}行目「{(_to_text(v) or "")[:20]}」' for ln, v, _ in lst[:5])
            more = f' …他{len(lst) - 5}件' if len(lst) > 5 else ''
            errors.append(f'列「{names[j]}」（{_type_ddl(types[j])}）に入らない値が'
                          f'{len(lst)}件あります：{head}{more}（{lst[0][2]}）')
        return {'path': path, 'stored': stored, 'filename': f.filename,
                'sheets': sheets, 'sheet': sheet, 'header_row': header_row,
                'header': header, 'names': names, 'notes': notes,
                'inferred': inferred, 'types': types, 'rows': rows,
                'errors': errors}
    except Exception:
        try:
            os.remove(path)
        except OSError:
            pass
        raise


def _suggest_table_name(filename):
    """ファイル名からテーブル名の候補を作る（使えない文字は _ に）。"""
    stem = os.path.splitext(os.path.basename(filename or ''))[0]
    stem = re.sub(r'[\s`\'"%;\\./]+', '_', stem).strip('_')
    return stem[:64]


@official_data_archive_bp.route('/api/tables/create/preview', methods=['POST'])
@login_required
def api_table_create_preview():
    """
    新規作成の下見（何も作らない）。multipart/form-data：
        excel_file : .xlsx
        sheet      : シート名（任意．既定は作業中のシート）
        header_row : 見出しの行番号（任意．既定 1）
        types      : 列ごとの型の JSON 配列（'int'／'varchar(50)'／'text'．任意）
    推定した列（名前・型）と先頭の行，型に入らない値の一覧を返す。
    """
    user_id = session.get('user_id')
    if not can_add(user_id):
        return jsonify({'success': False, 'error': '追加の権限がありません'}), 403
    try:
        p = _create_parse_request()
    except _UserError as ue:
        return jsonify({'success': False, 'error': str(ue)}), 400
    except Exception as e:
        logging.error("api_table_create_preview error: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500
    try:
        os.remove(p['path'])
    except OSError:
        pass
    cols = [{'name': n, 'header': h, 'type': t, 'inferred': it}
            for n, h, t, it in zip(p['names'], p['header'], p['types'], p['inferred'])]
    # 日付・日時は YYYY-MM-DD（HH:MM:SS）の文字列で見せる
    sample = [[_to_text(v) if isinstance(v, (datetime.date, datetime.time)) else v
               for v in r] for r in p['rows'][:CREATE_PREVIEW_ROWS]]
    return jsonify({
        'success': True,
        'sheets': p['sheets'], 'sheet': p['sheet'], 'header_row': p['header_row'],
        'columns': cols, 'row_count': len(p['rows']), 'sample': sample,
        'notes': p['notes'], 'errors': p['errors'],
        'suggested_name': _suggest_table_name(p['filename']),
        'varchar_max': VARCHAR_MAX,
    })


@official_data_archive_bp.route('/api/tables/create', methods=['POST'])
@login_required
def api_table_create():
    """
    Excel から公式テーブルを新規作成する。multipart/form-data：
        excel_file, sheet, header_row, types … 下見と同じ
        table_name       : 作るテーブル名（必須）
        database_name    : default / fujinp / public（必須）
        manager_group_id : 管理グループ（全体管理者は空＝全体管理者専管も可）
        display_name, note : 任意
    同名のテーブルがすでにあれば作らない。型に入らない値があれば作らない。
    """
    user_id = session.get('user_id')
    if not can_add(user_id):
        return jsonify({'success': False, 'error': '追加の権限がありません'}), 403
    p = None
    created = False
    db = None
    table_name = ''
    try:
        table_name    = (request.form.get('table_name') or '').strip()
        db            = (request.form.get('database_name') or '').strip()
        display_name  = (request.form.get('display_name') or '').strip()[:255] or None
        note          = (request.form.get('note') or '').strip()[:255] or None
        gid_raw       = (request.form.get('manager_group_id') or '').strip()

        if not TABLE_NAME_RE.match(table_name) or not _write_table_ok(table_name):
            raise _UserError('このテーブル名は使えません（空白や ` \' " % ; \\ . / を含む，'
                             '64文字を超える，またはシステムの表と紛らわしい名前）')
        if db not in DB_CHOICES:
            raise _UserError('データベースの指定が不正です')
        is_global = is_global_manager(user_id)
        if not gid_raw:
            if not is_global:
                raise _UserError('管理グループを指定してください')
            manager_group_id = None
        else:
            try:
                manager_group_id = int(gid_raw)
            except ValueError:
                raise _UserError('管理グループの指定が不正です')
            if manager_group_id not in {g['id'] for g in user_manage_groups(user_id)}:
                raise _UserError('指定できない管理グループです')
        if _registry_lookup(table_name, db) or _table_exists(table_name, db):
            raise _UserError(f'{db} に {table_name} というテーブルがすでにあります。'
                             '既存のテーブルは「既存テーブルから」で登録してください')

        p = _create_parse_request()
        if p['errors']:
            raise _UserError('型に合わない値があるため作成できません。'
                             '型を変えるか，Excel を直してください。\n'
                             + '\n'.join(p['errors']))

        # ── 1. テーブルを作る（主キーなし．列はすべて NULL 可）──
        coldefs = ['%s %s NULL' % (_q(n), _type_ddl(t))
                   for n, t in zip(p['names'], p['types'])]
        comment = (('公式データ集でExcelから作成：' + p['filename'])[:200]
                   .replace('\\', '\\\\').replace("'", "''"))
        ddl = ('CREATE TABLE %s (\n  %s\n) ENGINE=InnoDB '
               'DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT=\'%s\''
               % (_q(table_name), ',\n  '.join(coldefs), comment))
        conn = mysql.connector.connect(**DB_CHOICES[db]())
        cursor = conn.cursor()
        try:
            cursor.execute(ddl)
            created = True
            # ── 2. 行を Excel の順に入れる ──
            sql = 'INSERT INTO %s (%s) VALUES (%s)' % (
                _q(table_name), ', '.join(_q(c) for c in p['names']),
                ', '.join(['%s'] * len(p['names'])))
            data = [tuple(r) for r in p['rows']]
            for k in range(0, len(data), INSERT_CHUNK):
                cursor.executemany(sql, data[k:k + INSERT_CHUNK])
            conn.commit()
        finally:
            cursor.close()
            conn.close()

        # ── 3. 登録簿に載せる（準備中）と，作成の記録 ──
        now = get_jst_now()
        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor()
        try:
            cursor.execute("""
                INSERT INTO official_data_archive_tables
                    (table_name, database_name, display_name, note,
                     manager_group_id, created_by, created_at, is_public, final_status)
                VALUES (%s, %s, %s, %s, %s, %s, %s, 0, %s)
            """, (table_name, db, display_name, note, manager_group_id,
                  user_id, now, 'Excelから新規作成'))
            new_id = cursor.lastrowid
            cursor.execute("""
                INSERT INTO official_data_archive_updates
                    (table_item_id, table_name, database_name,
                     original_filename, stored_filename, note,
                     uploaded_by, uploaded_at, status, applied_by, applied_at, row_count)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'applied', %s, %s, %s)
            """, (new_id, table_name, db, p['filename'][:255], p['stored'],
                  f'Excelから新規作成（シート「{p["sheet"]}」，見出し {p["header_row"]} 行目）'[:255],
                  user_id, now, user_id, now, len(p['rows'])))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cursor.close()
            conn.close()
        return jsonify({'success': True, 'id': new_id, 'rows': len(p['rows']),
                        'columns': len(p['names']), 'table_name': table_name})
    except _UserError as ue:
        status = 400
        err = str(ue)
    except Exception as e:
        logging.error("api_table_create error: %s", e)
        status = 500
        err = f'作成に失敗しました：{e}'
    # ── 失敗：この要求で作ったテーブルだけを消し，ファイルも消す ──
    if created:
        try:
            c = mysql.connector.connect(**DB_CHOICES[db]())
            k = c.cursor()
            k.execute('DROP TABLE %s' % _q(table_name))
            k.close(); c.close()
            err += '（作りかけのテーブルは消しました）'
        except Exception as de:
            logging.error("api_table_create cleanup %s: %s", table_name, de)
            err += f'（作りかけのテーブル {table_name} を消せませんでした：{de}）'
    if p and os.path.exists(p['path']):
        try:
            os.remove(p['path'])
        except OSError:
            pass
    return jsonify({'success': False, 'error': err}), status


# ────────────────────────────────────────────
# 一覧ドキュメント（Web文書）
#   所定のURLにアクセスすると、サーバがその時点の最新状態からHTML文書を
#   組み立てて返す。いずれも閲覧権限（regular以上）で読める読み取り専用の文書。
#     /official_data_archive/report/indicators … 指標の動き（HTML＋SVG＋CSS）
#     /official_data_archive/report/tables     … テーブル一覧（名前と列構成・DDL）
#   ?dl=1 を付けるとファイルとして保存させる（Content-Disposition: attachment）。
#   グラフのSVGは画面の「⬇ SVG」（index.html の svgSingle / svgMulti）と
#   同じ規則で、ここで Python により生成する。
# ────────────────────────────────────────────

import html as _html_mod

_NUM_HEAD_RE = re.compile(r'^\s*[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?')


def _h(s):
    """HTML/SVG 用のエスケープ（bytes は UTF-8 で読む）。"""
    if s is None:
        return ''
    if isinstance(s, (bytes, bytearray)):
        s = s.decode('utf-8', errors='replace')
    return _html_mod.escape(str(s))


def _parse_float(v):
    """JavaScript の parseFloat 相当（先頭の数値部分を読む。読めなければ None）。"""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        f = float(v)
        return f if math.isfinite(f) else None
    m = _NUM_HEAD_RE.match(str(v))
    if not m:
        return None
    try:
        f = float(m.group(0))
    except ValueError:
        return None
    return f if math.isfinite(f) else None


def _label(v):
    """横軸ラベルの文字列化（画面の String(r[x] ?? '') に合わせる）。"""
    if v is None:
        return ''
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(safe_val(v))


def _extract_series(columns, rows):
    """1列目を横軸、2列目以降で最初に数値が取れる列を縦軸にする（画面と同じ規則）。"""
    if not columns or len(columns) < 2 or not rows:
        return None
    x_col = columns[0]
    for c in columns[1:]:
        vals = [_parse_float(r.get(c)) for r in rows]
        if any(v is not None for v in vals):
            return {'xLabel': x_col, 'yLabel': c,
                    'labels': [_label(r.get(x_col)) for r in rows],
                    'values': vals}
    return None


def _nice_ticks(vmin, vmax, n):
    span = (vmax - vmin) or 1
    step0 = span / n
    mag = 10 ** math.floor(math.log10(step0))
    step = 10 * mag
    for m in (1, 2, 5, 10):
        if step0 <= m * mag:
            step = m * mag
            break
    ticks = []
    for i in range(math.ceil(vmin / step), math.floor(vmax / step) + 1):
        ticks.append(float('%.12g' % (i * step)))
    return ticks


def _fmt_num(x):
    """目盛の数値表示（整数は小数点なし）。"""
    if float(x).is_integer():
        return str(int(x))
    return ('%.12g' % x)


def _data_line(s, name=None):
    """グラフの元データを [年度：値，…] の辞書式で書いた1行（読み手のAI向け）。
    値が無い年度は null と書く。name を渡すと系列名を前に置く（複合指標用）。"""
    items = []
    for l, v in zip(s['labels'], s['values']):
        items.append('%s：%s' % (l, 'null' if v is None else _fmt_num(v)))
    head = ('%s（%s）' % (name, s['yLabel'])
            if name and name != s['yLabel'] else (name or s['yLabel']))
    return ('<p class="data"><span class="data-k">%s</span> [%s]</p>'
            % (_h(head), _h('，'.join(items))))


def _c(x):
    """座標の書式（小数2桁）。"""
    return ('%.2f' % x).rstrip('0').rstrip('.')


def _natural_key(s):
    """年度などを数値順に並べるキー（画面の localeCompare numeric 相当）。"""
    parts = re.split(r'(\d+)', str(s))
    return [(0, int(p)) if p.isdigit() else (1, p) for p in parts if p != '']


def _x_labels_svg(o, labels, X, base_y):
    rotate = len(labels) > 12
    for i, lb in enumerate(labels):
        x = X(i)
        if rotate:
            o.append('<text x="%s" y="%s" text-anchor="end" font-size="10" '
                     'fill="#374151" transform="rotate(-45 %s %s)">%s</text>'
                     % (_c(x), _c(base_y), _c(x), _c(base_y), _h(lb)))
        else:
            o.append('<text x="%s" y="%s" text-anchor="middle" font-size="11" '
                     'fill="#374151">%s</text>' % (_c(x), _c(base_y), _h(lb)))


def _svg_single(title, s, mode):
    """単一指標のSVG（棒または折れ線。縦軸は0〜最大値の約10%上）。"""
    nums = [v for v in s['values'] if v is not None]
    if not nums:
        return None
    vmax0 = max(nums)
    if not math.isfinite(vmax0) or vmax0 <= 0:
        vmax0 = 1
    ymin, ymax = 0, vmax0 * 1.1
    W, H, mL, mR, mT, mB = 720, 340, 76, 24, 40, 64
    pw, ph = W - mL - mR, H - mT - mB
    n = len(s['labels'])
    X = lambda i: mL + pw * (i + 0.5) / n
    Y = lambda v: mT + ph * (1 - (v - ymin) / (ymax - ymin))
    o = ['<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="%d" '
         'viewBox="0 0 %d %d" font-family="sans-serif" role="img" aria-label="%s">'
         % (W, H, W, H, _h(title)),
         '<rect width="%d" height="%d" fill="#ffffff"/>' % (W, H),
         '<text x="%s" y="22" text-anchor="middle" font-size="14" font-weight="bold" '
         'fill="#1a3a5c">%s</text>' % (_c(W / 2), _h(title))]
    for tk in _nice_ticks(ymin, ymax, 5):
        y = Y(tk)
        o.append('<line x1="%d" y1="%s" x2="%d" y2="%s" stroke="#e5e7eb" stroke-width="1"/>'
                 % (mL, _c(y), W - mR, _c(y)))
        o.append('<text x="%d" y="%s" text-anchor="end" font-size="11" fill="#6b7280">%s</text>'
                 % (mL - 8, _c(y + 3.5), _fmt_num(tk)))
    o.append('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="#9ca3af" stroke-width="1"/>'
             % (mL, mT, mL, mT + ph))
    o.append('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="#9ca3af" stroke-width="1"/>'
             % (mL, mT + ph, W - mR, mT + ph))
    if mode == 'bar':
        bw = pw / n * 0.6
        for i, v in enumerate(s['values']):
            if v is None:
                continue
            y = Y(v)
            o.append('<rect x="%s" y="%s" width="%s" height="%s" fill="#2e6da4" '
                     'fill-opacity="0.75"/>' % (_c(X(i) - bw / 2), _c(min(y, mT + ph)),
                                                _c(bw), _c(abs(mT + ph - y))))
    else:
        pts = ['%s,%s' % (_c(X(i)), _c(Y(v)))
               for i, v in enumerate(s['values']) if v is not None]
        if len(pts) > 1:
            o.append('<polyline points="%s" fill="none" stroke="#2e6da4" stroke-width="2"/>'
                     % ' '.join(pts))
        for i, v in enumerate(s['values']):
            if v is not None:
                o.append('<circle cx="%s" cy="%s" r="3" fill="#2e6da4"/>'
                         % (_c(X(i)), _c(Y(v))))
    _x_labels_svg(o, s['labels'], X, mT + ph + 16)
    o.append('<text x="%s" y="%d" text-anchor="middle" font-size="11" fill="#6b7280">%s</text>'
             % (_c(mL + pw / 2), H - 10, _h(s['xLabel'])))
    o.append('<text x="16" y="%s" text-anchor="middle" font-size="11" fill="#6b7280" '
             'transform="rotate(-90 16 %s)">%s</text>'
             % (_c(mT + ph / 2), _c(mT + ph / 2), _h(s['yLabel'])))
    o.append('</svg>')
    return '\n'.join(o)


def _svg_multi(title, series_list):
    """複合指標のSVG（折れ線の重ね合わせ・凡例付き。縦軸は0〜全系列の最大値の約10%上）。"""
    if not series_list:
        return None
    labels = sorted({l for s in series_list for l in s['labels']}, key=_natural_key)
    vmax = None
    mapped = []
    for s in series_list:
        m = {}
        for l, v in zip(s['labels'], s['values']):
            m[l] = v
        data = [m.get(l) for l in labels]
        for v in data:
            if v is not None and (vmax is None or v > vmax):
                vmax = v
        mapped.append({'name': s['name'], 'color': s['color'], 'data': data})
    if vmax is None or not math.isfinite(vmax) or vmax <= 0:
        vmax = 1
    ymin, ymax = 0, vmax * 1.1
    legH = 18 * len(mapped)
    W, mL, mR, mT, mB = 720, 76, 24, 44 + legH, 64
    ph = 240
    H = mT + ph + mB
    pw = W - mL - mR
    n = len(labels)
    X = lambda i: mL + pw * (i + 0.5) / n
    Y = lambda v: mT + ph * (1 - (v - ymin) / (ymax - ymin))
    o = ['<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="%d" '
         'viewBox="0 0 %d %d" font-family="sans-serif" role="img" aria-label="%s">'
         % (W, H, W, H, _h(title)),
         '<rect width="%d" height="%d" fill="#ffffff"/>' % (W, H),
         '<text x="%s" y="22" text-anchor="middle" font-size="14" font-weight="bold" '
         'fill="#1a3a5c">%s</text>' % (_c(W / 2), _h(title))]
    for i, s in enumerate(mapped):
        ly = 38 + i * 18
        col = _h(s['color'])
        o.append('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="%s" stroke-width="2"/>'
                 % (mL, ly, mL + 24, ly, col))
        o.append('<circle cx="%d" cy="%d" r="3" fill="%s"/>' % (mL + 12, ly, col))
        o.append('<text x="%d" y="%s" font-size="11" fill="#374151">%s</text>'
                 % (mL + 30, _c(ly + 3.5), _h(s['name'])))
    for tk in _nice_ticks(ymin, ymax, 5):
        y = Y(tk)
        o.append('<line x1="%d" y1="%s" x2="%d" y2="%s" stroke="#e5e7eb" stroke-width="1"/>'
                 % (mL, _c(y), W - mR, _c(y)))
        o.append('<text x="%d" y="%s" text-anchor="end" font-size="11" fill="#6b7280">%s</text>'
                 % (mL - 8, _c(y + 3.5), _fmt_num(tk)))
    o.append('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="#9ca3af" stroke-width="1"/>'
             % (mL, mT, mL, mT + ph))
    o.append('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="#9ca3af" stroke-width="1"/>'
             % (mL, mT + ph, W - mR, mT + ph))
    for s in mapped:
        col = _h(s['color'])
        pts = ['%s,%s' % (_c(X(i)), _c(Y(v)))
               for i, v in enumerate(s['data']) if v is not None]
        if len(pts) > 1:
            o.append('<polyline points="%s" fill="none" stroke="%s" stroke-width="2"/>'
                     % (' '.join(pts), col))
        for i, v in enumerate(s['data']):
            if v is not None:
                o.append('<circle cx="%s" cy="%s" r="3" fill="%s"/>'
                         % (_c(X(i)), _c(Y(v)), col))
    _x_labels_svg(o, labels, X, mT + ph + 16)
    o.append('<text x="%s" y="%d" text-anchor="middle" font-size="11" fill="#6b7280">%s</text>'
             % (_c(mL + pw / 2), H - 10, _h(series_list[0]['xLabel'])))
    o.append('</svg>')
    return '\n'.join(o)


_REPORT_BASE_CSS = """
*{box-sizing:border-box}
body{margin:0;font-family:"Helvetica Neue",Arial,"Hiragino Kaku Gothic ProN","Yu Gothic",sans-serif;
     color:#222;background:#f4f6f8;line-height:1.6}
header{background:#1a3a5c;color:#fff;padding:22px 28px}
header h1{margin:0;font-size:22px}
header p{margin:6px 0 0;font-size:12px;opacity:.85}
nav,section{background:#fff;border:1px solid #dde3e9;border-radius:8px;padding:14px 18px;margin-bottom:18px}
h2.part{font-size:18px;color:#1a3a5c;border-bottom:3px solid #2e6da4;padding-bottom:4px;margin:30px 0 14px}
section h3{margin:0 0 8px;font-size:15px;color:#1a3a5c}
.err{color:#991b1b;background:#fee2e2;border-radius:4px;padding:6px 10px;font-size:12px}
.note{color:#856404;font-size:11px;margin:4px 0 0}
@media print{body{background:#fff}header{background:#fff;color:#000;border-bottom:2px solid #000}
  nav{display:none}section{break-inside:avoid;page-break-inside:avoid;border:none;padding:0}}
"""

_REPORT_IV_CSS = """
main{max-width:820px;margin:0 auto;padding:20px 16px 48px}
nav h2{font-size:14px;margin:6px 0}
nav ol{margin:0 0 8px;padding-left:22px;font-size:13px;columns:2;column-gap:28px}
nav a{color:#2e6da4;text-decoration:none}
.fig svg{display:block;max-width:100%;height:auto}
.data{margin:6px 0 0;font-size:11px;line-height:1.5;color:#555;word-break:break-all;
      font-family:Consolas,Monaco,"Courier New",monospace}
.data-k{color:#1a3a5c;font-weight:600}
@media(max-width:600px){nav ol{columns:1}}
"""


def _report_page(title, heading, sub, css, body):
    return ('<!DOCTYPE html>\n<html lang="ja">\n<head>\n<meta charset="UTF-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1.0">\n'
            '<title>%s - 公式データ集</title>\n<style>%s%s</style>\n</head>\n<body>\n'
            '<header><h1>%s</h1><p>%s</p></header>\n<main>\n%s\n</main>\n</body>\n</html>\n'
            % (_h(title), _REPORT_BASE_CSS, css, heading, sub, body))


def _report_site_name():
    return getattr(Config, 'SITE_NAME', None) or request.host


def _report_indicators_html():
    """指標の動き：全単一指標・全複合指標のグラフ（SVG）を見出しつきで並べたHTML。
    単一指標のクエリは1回ずつだけ実行し、複合指標はその結果を共有する。"""
    conn = mysql.connector.connect(**DatabaseConfig.default())
    try:
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
            SELECT id, name, query, chart_type
            FROM official_data_archive_indicator_views
            ORDER BY sort_order, name
        """)
        views = cursor.fetchall()
        cursor.execute("""
            SELECT id, name FROM official_data_archive_composites
            ORDER BY sort_order, name
        """)
        composites = cursor.fetchall()
        cursor.execute("""
            SELECT cc.composite_id, cc.indicator_view_id, cc.color, cc.seq,
                   v.name AS indicator_name
            FROM official_data_archive_composite_components cc
            LEFT JOIN official_data_archive_indicator_views v
                   ON cc.indicator_view_id = v.id
            ORDER BY cc.composite_id, cc.seq
        """)
        comp_rows = cursor.fetchall()
        cursor.close()
    finally:
        conn.close()

    # 単一指標の実行（結果は複合指標でも使う）
    results = {}
    for v in views:
        r = {'name': v['name'], 'chart_type': v.get('chart_type') or 'bar'}
        query, err = _validate_select(v['query'])
        if err:
            r['error'] = err
        else:
            try:
                columns, rows, truncated = _run_indicator_query(
                    query, INDICATOR_MAX_ROWS)
                r['series'] = _extract_series(columns, rows)
                r['nrows'] = len(rows)
                r['truncated'] = truncated
            except Exception as qe:
                r['error'] = 'クエリ実行エラー：%s' % qe
        results[v['id']] = r

    toc1, toc2, sec1, sec2 = [], [], [], []
    for v in views:
        r = results[v['id']]
        anchor = 'iv-%d' % v['id']
        toc1.append('<li><a href="#%s">%s</a></li>' % (anchor, _h(v['name'])))
        if r.get('error'):
            body = '<p class="err">⚠️ %s</p>' % _h(r['error'])
        else:
            svg = (_svg_single(v['name'], r['series'],
                               'line' if r['chart_type'] == 'line' else 'bar')
                   if r.get('series') else None)
            body = ('<div class="fig">%s</div>' % svg if svg else
                    '<p class="err">⚠️ 数値列が見つからないためグラフ化できません</p>')
            if r.get('series'):
                body += _data_line(r['series'])
            if r.get('truncated'):
                body += ('<p class="note">結果が多いため先頭%d行のみで描いています</p>'
                         % r['nrows'])
        sec1.append('<section id="%s"><h3>%s</h3>%s</section>'
                    % (anchor, _h(v['name']), body))

    by_comp = {}
    for cr in comp_rows:
        by_comp.setdefault(cr['composite_id'], []).append(cr)
    for c in composites:
        anchor = 'cp-%d' % c['id']
        toc2.append('<li><a href="#%s">%s</a></li>' % (anchor, _h(c['name'])))
        series, errs = [], []
        for cr in by_comp.get(c['id'], []):
            nm = cr['indicator_name'] or '（削除された単一指標）'
            r = results.get(cr['indicator_view_id'])
            if not r:
                errs.append('%s：構成する単一指標が削除されています' % nm)
            elif r.get('error'):
                errs.append('%s：%s' % (nm, r['error']))
            elif not r.get('series'):
                errs.append('%s：数値列が見つかりません' % nm)
            else:
                s = r['series']
                series.append({'name': r['name'], 'color': cr['color'],
                               'labels': s['labels'], 'values': s['values'],
                               'xLabel': s['xLabel'], 'yLabel': s['yLabel']})
        body = ''
        if errs:
            body += '<p class="err">⚠️ %s</p>' % '<br>⚠️ '.join(_h(e) for e in errs)
        svg = _svg_multi(c['name'], series) if series else None
        body += ('<div class="fig">%s</div>' % svg if svg else
                 '<p class="err">表示できる系列がありません</p>')
        body += ''.join(_data_line(s, s['name']) for s in series)
        sec2.append('<section id="%s"><h3>%s</h3>%s</section>'
                    % (anchor, _h(c['name']), body))

    now = get_jst_now()
    sub = ('公式データ集　%s　生成日時 %s JST　単一指標 %d件／複合指標 %d件'
           % (_h(_report_site_name()), now.strftime('%Y-%m-%d %H:%M'),
              len(views), len(composites)))
    body = ('<nav><h2>単一指標</h2><ol>%s</ol><h2>複合指標</h2><ol>%s</ol></nav>\n'
            '<h2 class="part">単一指標</h2>\n%s\n'
            '<h2 class="part">複合指標</h2>\n%s'
            % (''.join(toc1), ''.join(toc2), '\n'.join(sec1), '\n'.join(sec2)))
    return _report_page('指標の動き', '📈 指標の動き', sub, _REPORT_IV_CSS, body)


_REPORT_TABLES_CSS = """
*{box-sizing:border-box}
body{margin:0;font-family:"Helvetica Neue",Arial,"Hiragino Kaku Gothic ProN","Yu Gothic",sans-serif;
     color:#222;background:#f4f6f8;line-height:1.6}
header{background:#1a3a5c;color:#fff;padding:22px 28px}
header h1{margin:0;font-size:22px}
header p{margin:6px 0 0;font-size:12px;opacity:.85}
main{max-width:1100px;margin:0 auto;padding:20px 16px 48px}
nav,section{background:#fff;border:1px solid #dde3e9;border-radius:8px;padding:14px 18px;margin-bottom:18px}
table{border-collapse:collapse;width:100%;font-size:12.5px}
th,td{border-bottom:1px solid #e5e7eb;padding:5px 8px;text-align:left;vertical-align:top}
th{background:#1a3a5c;color:#fff;font-weight:600;white-space:nowrap}
tr:nth-child(even) td{background:#f9fafb}
nav table td a{color:#2e6da4;text-decoration:none}
.num{text-align:right;white-space:nowrap}
h2.part{font-size:18px;color:#1a3a5c;border-bottom:3px solid #2e6da4;padding-bottom:4px;margin:30px 0 14px}
section h3{margin:0;font-size:15px;color:#1a3a5c}
.meta{font-size:12px;color:#666;margin:2px 0 10px}
.mono{font-family:Consolas,Monaco,"Courier New",monospace}
details{margin-top:10px}
summary{cursor:pointer;font-size:12px;color:#2e6da4}
pre{background:#1e272e;color:#e8edf1;padding:10px 12px;border-radius:4px;font-size:11.5px;
    overflow:auto;white-space:pre}
.err{color:#991b1b;background:#fee2e2;border-radius:4px;padding:6px 10px;font-size:12px}
.wrap{overflow-x:auto}
@media print{body{background:#fff}header{background:#fff;color:#000;border-bottom:2px solid #000}
  section{break-inside:avoid;border:none;padding:0}details{display:block}}
"""


def _report_tables_html():
    """テーブル一覧：登録簿のテーブルごとに列構成（SHOW FULL COLUMNS）とDDLを並べたHTML。"""
    import html as _html
    h = _h
    regs = _registered_tables()
    now = get_jst_now()

    # DBごとに接続して列構成・DDL・行数を取る
    info = {}
    by_db = {}
    for r in regs:
        by_db.setdefault(r['database_name'], []).append(r)
    for db_key, items in by_db.items():
        if db_key not in DB_CHOICES:
            for r in items:
                info[r['id']] = {'error': '未対応のデータベース指定です'}
            continue
        try:
            conn = mysql.connector.connect(**DB_CHOICES[db_key]())
        except Exception as ce:
            for r in items:
                info[r['id']] = {'error': f'データベース接続エラー：{ce}'}
            continue
        try:
            cur = conn.cursor(dictionary=True)
            for r in items:
                tbl = r['table_name']
                try:
                    cur.execute("SHOW FULL COLUMNS FROM `%s`" % tbl)
                    cols = cur.fetchall()
                    cur.execute("SHOW CREATE TABLE `%s`" % tbl)
                    row = cur.fetchone() or {}
                    ddl = row.get('Create Table') or row.get('Create View')
                    cur.execute("SELECT COUNT(*) AS cnt FROM `%s`" % tbl)
                    cnt = (cur.fetchone() or {}).get('cnt')
                    info[r['id']] = {'cols': cols, 'ddl': ddl, 'count': cnt}
                except Exception as te:
                    info[r['id']] = {'error': f'取得エラー：{te}'}
            cur.close()
        finally:
            conn.close()

    # 並びは DB → テーブル名
    regs = sorted(regs, key=lambda r: (r['database_name'], r['table_name']))

    toc = []
    secs = []
    for i, r in enumerate(regs, 1):
        anchor = 't%d' % r['id']
        x = info.get(r['id'], {})
        cnt = x.get('count')
        toc.append(
            '<tr><td class="num">%d</td><td><a href="#%s" class="mono">%s</a></td>'
            '<td>%s</td><td class="mono">%s</td><td class="num">%s</td>'
            '<td class="num">%s</td></tr>' % (
                i, anchor, h(r['table_name']), h(r.get('display_name') or ''),
                h(r['database_name']),
                len(x['cols']) if x.get('cols') is not None else '?',
                cnt if cnt is not None else '?'))

        meta = ['所在DB：%s' % h(r['database_name'])]
        if r.get('display_name'):
            meta.append('表示名：%s' % h(r['display_name']))
        meta.append('管理グループ：%s' % h(r.get('manager_group_name')
                                          or '（全体管理者専管）'))
        if cnt is not None:
            meta.append('%s行' % cnt)
        body = ['<section id="%s"><h3 class="mono">%s</h3>' % (anchor, h(r['table_name'])),
                '<div class="meta">%s</div>' % '　'.join(meta)]
        if r.get('note'):
            body.append('<div class="meta">📝 %s</div>' % h(r['note']))
        if x.get('error'):
            body.append('<p class="err">⚠️ %s</p>' % h(x['error']))
        else:
            rows = []
            for k, c in enumerate(x['cols'], 1):
                dflt = c.get('Default')
                rows.append(
                    '<tr><td class="num">%d</td><td class="mono">%s</td>'
                    '<td class="mono">%s</td><td>%s</td><td>%s</td>'
                    '<td class="mono">%s</td><td class="mono">%s</td><td>%s</td></tr>' % (
                        k, h(c.get('Field')), h(c.get('Type')),
                        h(c.get('Null')), h(c.get('Key')),
                        'NULL' if dflt is None else h(dflt),
                        h(c.get('Extra')), h(c.get('Comment'))))
            body.append(
                '<div class="wrap"><table><thead><tr><th>#</th><th>列名</th><th>型</th>'
                '<th>NULL</th><th>キー</th><th>既定値</th><th>付加</th><th>コメント</th>'
                '</tr></thead><tbody>%s</tbody></table></div>' % ''.join(rows))
            if x.get('ddl'):
                body.append('<details><summary>DDL（SHOW CREATE TABLE）</summary>'
                            '<pre>%s;</pre></details>' % h(x['ddl']))
        body.append('</section>')
        secs.append('\n'.join(body))

    site = _report_site_name()
    return ('<!DOCTYPE html>\n<html lang="ja">\n<head>\n<meta charset="UTF-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1.0">\n'
            '<title>テーブル一覧 - 公式データ集</title>\n<style>%s</style>\n</head>\n<body>\n'
            '<header><h1>🧱 テーブル一覧</h1><p>公式データ集　%s　生成日時 %s JST　%d テーブル</p></header>\n'
            '<main>\n<nav><div class="wrap"><table><thead><tr><th>#</th><th>テーブル名</th>'
            '<th>表示名</th><th>DB</th><th>列数</th><th>行数</th></tr></thead>'
            '<tbody>%s</tbody></table></div></nav>\n'
            '<h2 class="part">スキーマ</h2>\n%s\n</main>\n</body>\n</html>\n') % (
                _REPORT_TABLES_CSS, h(site), now.strftime('%Y-%m-%d %H:%M'),
                len(regs), ''.join(toc), '\n'.join(secs))



def _report_response(fn, basename):
    """一覧ドキュメントの共通応答：権限確認→生成→HTMLで返す（?dl=1 で保存）。"""
    from flask import Response
    user_id = session.get('user_id')
    if not can_view(user_id):
        return Response(_report_page('権限がありません', '公式データ集', '',
                                     '', '<p class="err">この文書を閲覧する権限がありません．</p>'),
                        status=403, mimetype='text/html; charset=utf-8')
    try:
        doc = fn()
    except Exception as e:
        logging.error("official_data_archive report %s error: %s", basename, e)
        return Response(_report_page('生成エラー', '公式データ集', '', '',
                                     '<p class="err">文書の生成に失敗しました：%s</p>'
                                     % _h(e)),
                        status=500, mimetype='text/html; charset=utf-8')
    resp = Response(doc, mimetype='text/html; charset=utf-8')
    resp.headers['Cache-Control'] = 'no-store'
    if request.args.get('dl'):
        fname = '%s_%s.html' % (basename, get_jst_now().strftime('%Y%m%d_%H%M%S'))
        resp.headers['Content-Disposition'] = 'attachment; filename="%s"' % fname
    return resp


@official_data_archive_bp.route('/report/indicators', methods=['GET'])
@login_required
def report_indicators():
    """Web文書「指標の動き」。単一指標・複合指標の全グラフ（SVG）を返す。"""
    return _report_response(_report_indicators_html, 'official_indicators')


@official_data_archive_bp.route('/report/tables', methods=['GET'])
@login_required
def report_tables():
    """Web文書「テーブル一覧」。公式テーブルの名前と列構成・DDLを返す。"""
    return _report_response(_report_tables_html, 'official_tables')


# ────────────────────────────────────────────
# ダッシュボードへ戻る
# ────────────────────────────────────────────

@official_data_archive_bp.route('/return_to_fujin')
@login_required
def return_to_fujin():
    """FUJIN-Pダッシュボードに戻る。"""
    return redirect_to_dashboard()
