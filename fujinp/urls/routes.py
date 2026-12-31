import base64
import datetime
import json
import logging
import os
import re
import secrets
import tempfile
import time
from pytz import timezone
from urllib.parse import urlencode

import requests as http_requests
from flask import (
    render_template, request, jsonify, session,
    redirect, url_for, flash, Response
)
import mysql.connector

from config import Config
from db import DatabaseConfig, Tables
from auth import redirect_to_dashboard
from decorators import login_required
from .slack_reader import fetch_slack_messages
from .drive_helper import (
    save_to_drive, save_slack_to_drive, get_or_create_folder, drive_account,
    analyze_url, analyze_content, save_blob_to_drive, fetch_drive_file, conf,
)
from . import drive_sync, preview

from . import urls_bp

JST = timezone('Asia/Tokyo')

def get_jst_now():
    return datetime.datetime.now(JST).replace(tzinfo=None)


# ─────────────────────────────────────────
# admin専用ゲート（deny by default）
# ウラルスは admin 専用機能とする（v1.2）．
# バックアップ（私的複製）の閲覧範囲を広げないため，一般ユーザには
# 一切のエンドポイントを開放しない．判定は decorators.admin_required と
# 同じく session['user_category'] を参照する（DBは見ない）．
# ─────────────────────────────────────────

@urls_bp.before_request
def _urls_admin_gate():
    # 未ログインはログイン画面へ（next付き）
    if 'user_id' not in session:
        return redirect(url_for('auth.login', next=request.url))
    # admin以外は拒否（Ajax/JSONにはJSON 403，画面遷移にはテキスト403）
    if session.get('user_category') != 'admin':
        wants_json = request.is_json or \
            'application/json' in (request.headers.get('Accept') or '')
        if wants_json or request.method == 'POST':
            return jsonify({'ok': False, 'success': False,
                            'error': 'ウラルスは管理者専用機能です'}), 403
        return "ウラルスは管理者専用機能です", 403


PAGE_SIZE = 300
SEARCH_COLS = ('url', 'url2', 'url3', 'title', 'source_type', 'community', 'tags', 'memo', 'drive_folder', 'drive_name')

# v1.4 で足した列．アプシャの tables[] にも同じものがある（取り込み漏れに備えて，初回アクセスで自分でも足す）
NEW_COLS = (('drive_folder', 'text', 'drive_path'), ('drive_missing_at', 'datetime DEFAULT NULL', 'drive_folder'),
            ('drive_modified_at', 'datetime DEFAULT NULL', 'drive_missing_at'), ('drive_name', 'varchar(500) DEFAULT NULL', 'drive_modified_at'))
# 登録しないと決めた Drive のファイル（v1.7）．自動の登録（ぱおの一括更新）は，ここにあるものを飛ばす
SKIPS_DDL = """CREATE TABLE IF NOT EXISTS `urls_skips` (
  `drive_id` varchar(128) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT 'Drive のファイル ID',
  `skipped_at` datetime NOT NULL COMMENT '登録しないと決めた日時（JST）',
  PRIMARY KEY (`drive_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='ウラルス：自動では登録しない Drive のファイル'"""
# このアプリの覚え書き（v1.10）．いまは，Drive の許可を最後に出したアカウント（drive_account）だけ
SETTINGS_DDL = """CREATE TABLE IF NOT EXISTS `urls_settings` (
  `k` varchar(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  `v` text,
  `updated_at` datetime DEFAULT NULL COMMENT '日本時間',
  PRIMARY KEY (`k`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='ウラルス：設定と覚え書き'"""
_schema_ready = False


@urls_bp.before_request
def _ensure_schema():
    global _schema_ready
    if _schema_ready:
        return
    conn = mysql.connector.connect(**DatabaseConfig.default())
    try:
        cur = conn.cursor()
        cur.execute("SHOW COLUMNS FROM urls_index")
        have = {r[0] for r in cur.fetchall()}
        for name, definition, after in NEW_COLS:
            if name not in have:
                try:
                    cur.execute(f"ALTER TABLE urls_index ADD COLUMN `{name}` {definition} AFTER `{after}`")
                except mysql.connector.Error as e:
                    if e.errno != 1060:      # 別のプロセスが先に足した
                        raise
        cur.execute(SKIPS_DDL)
        cur.execute(SETTINGS_DDL)
        _schema_ready = True
    finally:
        conn.close()


def _site():
    """このサイトのアドレス（BASE_URL が無いサイトでは，開いているアドレスを使う）"""
    base = conf(Config, 'BASE_URL')
    return str(base).rstrip('/') if base else request.host_url.rstrip('/')


def _query(sql, args=()):
    conn = mysql.connector.connect(**DatabaseConfig.default())
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute(sql, args)
        return cur.fetchall()
    finally:
        conn.close()


def get_url_by_id(item_id):
    try:
        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT * FROM urls_index WHERE id = %s", (item_id,))
        item = cursor.fetchone()
        if item:
            for col in ('captured_at', 'created_at', 'updated_at'):
                if item.get(col) and hasattr(item[col], 'strftime'):
                    item[col] = item[col].strftime('%Y-%m-%d %H:%M:%S')
        return item
    except Exception as e:
        logging.error("get_url_by_id error: %s", e)
        return None
    finally:
        if 'conn' in locals() and conn.is_connected():
            cursor.close()
            conn.close()


def update_drive_path(item_id, drive_path):
    try:
        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor()
        cursor.execute("""
            UPDATE urls_index SET drive_path = %s, drive_folder = '', drive_missing_at = NULL, updated_at = %s WHERE id = %s
        """, (drive_path, get_jst_now(), item_id))
        conn.commit()
    except Exception as e:
        logging.error("update_drive_path error: %s", e)
    finally:
        if 'conn' in locals() and conn.is_connected():
            cursor.close()
            conn.close()


def save_refresh_token(token):
    try:
        config_path = os.path.expanduser('~/config.py')
        with open(config_path, 'r', encoding='utf-8') as f:
            content = f.read()

        # 行の頭にあるものだけを書き換える（UNIV_DRIVE_REFRESH_TOKEN など，名前の似た行には触らない）
        content, n = re.subn(r"""(?m)^([ \t]*)DRIVE_REFRESH_TOKEN[ \t]*=[ \t]*(?:None|'[^'\n]*'|"[^"\n]*").*$""",
                             lambda m: f"{m.group(1)}DRIVE_REFRESH_TOKEN = {token!r}", content)
        if not n:
            return False

        with open(config_path, 'w', encoding='utf-8') as f:
            f.write(content)

        Config.DRIVE_REFRESH_TOKEN = token
        return True

    except Exception as e:
        logging.error("save_refresh_token error: %s", e)
        return False


# ─────────────────────────────────────────
# ルート定義
# ─────────────────────────────────────────

@urls_bp.route('/')
@login_required
def index():
    return render_template('urls/index.html', search=request.args.get('q', '').strip(),
                           drive_connected=bool(conf(Config, 'DRIVE_REFRESH_TOKEN')))


# ── 一覧の木 ──
# フォルダの比較はバイト列で行う（照合順序に任せると，「ハ」と「バ」，「A」と「a」が同じフォルダになる）．
# Drive に写しの無いもの（URL だけのもの）は，別のまとまりにする．
_IN_DRIVE = "drive_path > ''"
_FOLDER = "CAST(COALESCE(drive_folder, '') AS BINARY)"
_EXT = "IF(drive_name LIKE '%.%', LOWER(SUBSTRING_INDEX(drive_name, '.', -1)), '')"
_SORTS = {'name': 'title', 'type': f'CONCAT({_EXT}, source_type)', 'date': 'captured_at'}


@urls_bp.route('/api/tree')
@login_required
def api_tree():
    try:
        rows = _query(f"SELECT {_FOLDER} AS f, COUNT(*) AS n FROM urls_index WHERE {_IN_DRIVE} GROUP BY f")
        etc = _query(f"SELECT COUNT(*) AS n, SUM({_IN_DRIVE}) AS d, SUM(drive_missing_at IS NOT NULL) AS m FROM urls_index")[0]
        return jsonify({'ok': True, 'folders': {(r['f'].decode() if isinstance(r['f'], (bytes, bytearray)) else r['f']): r['n'] for r in rows},
                        'total': etc['n'], 'web': etc['n'] - int(etc['d'] or 0), 'missing': int(etc['m'] or 0)})
    except Exception as e:
        logging.exception('urls tree')
        return jsonify({'ok': False, 'error': f'読み込めませんでした: {e}'})


def _ext_of(name):
    """一覧に出す形式（PDF・HTML など）．同じ題名の PDF 版と HTML 版を見分けるため"""
    m = re.search(r'\.([A-Za-z0-9]{1,5})$', name or '')
    return m.group(1).upper() if m else ''


@urls_bp.route('/api/files')
@login_required
def api_files():
    """1つのフォルダの直下（folder），URL だけのもの（web），検索（q），Drive に無いもの（missing）のどれか"""
    a = request.args
    if a.get('q', '').strip():
        like = '%' + re.sub(r'([\\%_])', r'\\\1', a['q'].strip()) + '%'
        where, args = ' OR '.join(f'{c} LIKE %s' for c in SEARCH_COLS), [like] * len(SEARCH_COLS)
    elif a.get('missing'):
        where, args = 'drive_missing_at IS NOT NULL', []
    elif a.get('web'):
        where, args = f"NOT COALESCE({_IN_DRIVE}, 0)", []
    else:
        where, args = f"{_IN_DRIVE} AND {_FOLDER} = %s", [a.get('folder', '').encode('utf-8')]
    order = _SORTS.get(a.get('sort'), 'title') + (' DESC' if a.get('dir') == 'desc' else ' ASC')
    try:
        total = _query(f"SELECT COUNT(*) AS n FROM urls_index WHERE {where}", args)[0]['n']
        rows = _query(f"SELECT id, url, title, source_type, captured_at, created_at, drive_path > '' AS d, drive_folder, "
                      f"drive_missing_at, drive_name, (memo > '' OR tags > '' OR community > '') AS note FROM urls_index WHERE {where} "
                      f"ORDER BY {order}, id LIMIT {PAGE_SIZE} OFFSET %s", args + [max(a.get('offset', 0, type=int), 0)])
    except Exception as e:
        logging.exception('urls files')
        return jsonify({'ok': False, 'error': f'読み込めませんでした: {e}', 'rows': [], 'total': 0})
    return jsonify({'ok': True, 'total': total, 'rows': [{
        'id': r['id'], 'url': r['url'], 'title': r['title'] or '（タイトルなし）', 'type': r['source_type'] or 'other', 'ext': _ext_of(r['drive_name']),
        'date': (r['captured_at'] or r['created_at']).strftime('%Y-%m-%d %H:%M') if r['captured_at'] or r['created_at'] else '',
        'drive': bool(r['d']), 'folder': r['drive_folder'] or '', 'missing': bool(r['drive_missing_at']), 'note': bool(r['note'])} for r in rows]})


@urls_bp.route('/add', methods=['GET'])
@login_required
def add():
    return render_template('urls/edit.html', item=None, mode='add')


@urls_bp.route('/edit/<int:item_id>', methods=['GET'])
@login_required
def edit(item_id):
    item = get_url_by_id(item_id)
    if not item:
        flash('アイテムが見つかりません', 'error')
        return redirect(url_for('urls.index'))
    return render_template('urls/edit.html', item=item, mode='edit')


@urls_bp.route('/save', methods=['POST'])
@login_required
def save():
    try:
        data = request.json
        user_id = session.get('user_id')
        now = get_jst_now()

        captured_at_str = (data.get('captured_at') or '').strip()
        try:
            captured_at = datetime.datetime.strptime(captured_at_str, '%Y-%m-%dT%H:%M') if captured_at_str else now
        except ValueError:
            captured_at = now

        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO urls_index
                (url, url2, url3, title, source_type, community, tags, memo,
                 captured_at, drive_path, created_by, created_at, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """, (
            data.get('url', '').strip(),
            data.get('url2', '').strip() or None,
            data.get('url3', '').strip() or None,
            data.get('title', '').strip() or None,
            data.get('source_type', 'other'),
            data.get('community', '').strip() or None,
            data.get('tags', '').strip() or None,
            data.get('memo', '').strip() or None,
            captured_at,
            data.get('drive_path', '').strip() or None,
            user_id, now, now,
        ))
        conn.commit()
        return jsonify({'success': True, 'id': cursor.lastrowid})

    except Exception as e:
        logging.error("urls save error: %s", e)
        if 'conn' in locals(): conn.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        if 'conn' in locals() and conn.is_connected():
            cursor.close()
            conn.close()


@urls_bp.route('/update/<int:item_id>', methods=['POST'])
@login_required
def update(item_id):
    try:
        data = request.json
        now = get_jst_now()

        captured_at_str = (data.get('captured_at') or '').strip()
        try:
            captured_at = datetime.datetime.strptime(captured_at_str, '%Y-%m-%dT%H:%M') if captured_at_str else now
        except ValueError:
            captured_at = now

        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor()
        cursor.execute("""
            UPDATE urls_index SET
                url=%s, url2=%s, url3=%s, title=%s, source_type=%s,
                community=%s, tags=%s, memo=%s, captured_at=%s,
                drive_path=%s, updated_at=%s
            WHERE id = %s
        """, (
            data.get('url', '').strip(),
            data.get('url2', '').strip() or None,
            data.get('url3', '').strip() or None,
            data.get('title', '').strip() or None,
            data.get('source_type', 'other'),
            data.get('community', '').strip() or None,
            data.get('tags', '').strip() or None,
            data.get('memo', '').strip() or None,
            captured_at,
            data.get('drive_path', '').strip() or None,
            now, item_id,
        ))
        conn.commit()
        return jsonify({'success': True})

    except Exception as e:
        logging.error("urls update error: %s", e)
        if 'conn' in locals(): conn.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        if 'conn' in locals() and conn.is_connected():
            cursor.close()
            conn.close()


@urls_bp.route('/delete/<int:item_id>', methods=['POST'])
@login_required
def delete(item_id):
    try:
        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor()
        # Drive にファイルが残っていても，次の一括更新で戻ってこないようにする
        cursor.execute("SELECT drive_path FROM urls_index WHERE id = %s", (item_id,))
        row = cursor.fetchone()
        cursor.execute("DELETE FROM urls_index WHERE id = %s", (item_id,))
        if row and drive_sync.drive_id_of(row[0]):
            _skip(cursor, [drive_sync.drive_id_of(row[0])])
        conn.commit()
        return jsonify({'success': True})
    except Exception as e:
        logging.error("urls delete error: %s", e)
        if 'conn' in locals(): conn.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        if 'conn' in locals() and conn.is_connected():
            cursor.close()
            conn.close()


@urls_bp.route('/upload_pdf', methods=['POST'])
@login_required
def upload_pdf():
    """
    ローカルからPDF（や他のファイル）をアップロードし、
    Google Driveに保存して urls_index に新規行を追加する。

    リクエスト (multipart/form-data):
        file       : 必須、アップロードファイル
        title      : 任意、未入力ならファイル名
        community  : 任意
        tags       : 任意
        memo       : 任意
        source_type: 任意、デフォルト 'gdrive'

    レスポンス:
        成功: {'success': True, 'id': <新規ID>, 'file_url': <Drive URL>, 'filename': <ファイル名>}
        失敗: {'success': False, 'error': <理由>}
    """
    try:
        # ファイル受信
        if 'file' not in request.files:
            return jsonify({'success': False, 'error': 'ファイルが添付されていません'}), 400

        uploaded = request.files['file']
        if not uploaded or not uploaded.filename:
            return jsonify({'success': False, 'error': 'ファイル名が空です'}), 400

        filename     = uploaded.filename
        content_type = uploaded.mimetype or 'application/octet-stream'

        # メモリ上で読み取り（PythonAnywhereの容量を喰わない）
        content_bytes = uploaded.read()
        if not content_bytes:
            return jsonify({'success': False, 'error': 'ファイルが空です'}), 400

        # Driveへ保存
        folder_id = get_or_create_folder(Config, 'urls')
        drive_result = save_blob_to_drive(
            Config,
            content_bytes=content_bytes,
            mimetype=content_type,
            source_url='',                  # 元URLなし（ローカル発）
            folder_id=folder_id,
            custom_filename=filename,       # アップロードされたファイル名をそのまま使う
            allow_html=True,
        )
        if not drive_result.get('ok'):
            return jsonify({'success': False, 'error': 'Drive保存失敗: ' + drive_result.get('error', '')}), 500

        # フォームの他フィールド
        title       = (request.form.get('title')       or '').strip() or filename
        community   = (request.form.get('community')   or '').strip() or None
        tags        = (request.form.get('tags')        or '').strip() or None
        memo        = (request.form.get('memo')        or '').strip() or None
        source_type = (request.form.get('source_type') or 'gdrive').strip()

        # urls_index に INSERT （URLはDriveのwebViewLink）
        user_id = session.get('user_id')
        now = get_jst_now()

        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO urls_index
                (url, url2, url3, title, source_type, community, tags, memo,
                 captured_at, drive_path, drive_folder, drive_name, created_by, created_at, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, '', %s, %s, %s, %s)
        """, (
            drive_result['file_url'],
            None, None,
            title,
            source_type,
            community,
            tags,
            memo,
            now,
            drive_result['file_url'],   # drive_pathにも同じ値
            (drive_result['filename'] or filename)[:500],
            user_id, now, now,
        ))
        conn.commit()
        new_id = cursor.lastrowid

        # 一時データはここでメモリから解放される（明示的にdel）
        del content_bytes

        return jsonify({
            'success':  True,
            'id':       new_id,
            'file_url': drive_result['file_url'],
            'filename': drive_result['filename'],
        })

    except Exception as e:
        logging.error("upload_pdf error: %s", e)
        if 'conn' in locals():
            try: conn.rollback()
            except Exception: pass
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        if 'conn' in locals() and conn.is_connected():
            try: cursor.close()
            except Exception: pass
            conn.close()


@urls_bp.route('/slack_messages', methods=['POST'])
@login_required
def slack_messages():
    try:
        data = request.json
        url = (data.get('url') or '').strip()
        if not url:
            return jsonify({'ok': False, 'error': 'URLが指定されていません'})
        token = getattr(Config, 'SLACK_USER_TOKEN', None)
        if not token:
            return jsonify({'ok': False, 'error': 'Slackトークンが設定されていません'})
        result = fetch_slack_messages(token, url, context=5)
        return jsonify(result)
    except Exception as e:
        logging.error("slack_messages error: %s", e)
        return jsonify({'ok': False, 'error': str(e)}), 500


# ─────────────────────────────────────────
# Google Drive 連携（直接OAuth2、PKCEなし）
# ─────────────────────────────────────────

GOOGLE_AUTH_URI  = 'https://accounts.google.com/o/oauth2/auth'
GOOGLE_TOKEN_URI = 'https://oauth2.googleapis.com/token'
DRIVE_SCOPE      = 'https://www.googleapis.com/auth/drive.file https://www.googleapis.com/auth/drive.readonly'


def _last_account():
    rows = _query("SELECT v FROM urls_settings WHERE k = 'drive_account'")
    return (rows[0]['v'] or '') if rows else ''


def _keep_account(email):
    conn = mysql.connector.connect(**DatabaseConfig.default())
    try:
        conn.cursor().execute("INSERT INTO urls_settings (k, v, updated_at) VALUES ('drive_account', %s, %s) "
                              "ON DUPLICATE KEY UPDATE v = VALUES(v), updated_at = VALUES(updated_at)", (email, get_jst_now()))
        conn.commit()
    finally:
        conn.close()


@urls_bp.route('/drive_guide')
@login_required
def drive_guide():
    """Drive（再）連携のしかた（v1.10）"""
    return render_template('urls/drive_guide.html', me=session.get('user_email') or session.get('user_name') or '',
                           last=_last_account(), ready=all(conf(Config, k) for k in ('DRIVE_CLIENT_ID', 'DRIVE_CLIENT_SECRET', 'DRIVE_REDIRECT_URI')),
                           connected=bool(conf(Config, 'DRIVE_REFRESH_TOKEN')), project=str(conf(Config, 'DRIVE_CLIENT_ID') or '').split('-')[0],
                           redirect_uri=conf(Config, 'DRIVE_REDIRECT_URI') or '', right_uri=_site() + url_for('urls.drive_callback'), site=_site())


@urls_bp.route('/api/drive_status')
@login_required
def api_drive_status():
    """いまの許可で本当に Drive につながるかと，その許可を出したアカウント"""
    try:
        email = drive_account(Config)
        if email and email != _last_account():
            _keep_account(email)
        return jsonify({'ok': True, 'account': email})
    except Exception as e:
        logging.warning('urls drive status: %s', e)
        return jsonify({'ok': False, 'error': str(e)[:400], 'account': _last_account()})


@urls_bp.route('/drive_auth')
@login_required
def drive_auth():
    """Google Drive OAuth認証を開始する（PKCEなし）"""
    missing = [k for k in ('DRIVE_CLIENT_ID', 'DRIVE_CLIENT_SECRET', 'DRIVE_REDIRECT_URI') if not conf(Config, k)]
    if missing:
        flash('config.py の ' + '・'.join(missing) + ' が未設定です', 'error')
        return redirect(url_for('urls.drive_guide'))
    state = secrets.token_urlsafe(16)
    session['drive_oauth_state'] = state

    params = {
        'client_id':     Config.DRIVE_CLIENT_ID,
        'redirect_uri':  Config.DRIVE_REDIRECT_URI,
        'response_type': 'code',
        'scope':         DRIVE_SCOPE,
        'access_type':   'offline',
        'prompt':        'select_account consent',      # 自動で選ばせず，必ずアカウントを選ぶ画面を出す（v1.10）
        'state':         state,
    }
    auth_url = GOOGLE_AUTH_URI + '?' + urlencode(params)
    return redirect(auth_url)


@urls_bp.route('/drive_callback')
@login_required
def drive_callback():
    """Google Drive OAuth コールバック（PKCEなし）"""
    try:
        returned_state = request.args.get('state', '')
        saved_state    = session.get('drive_oauth_state', '')
        if returned_state != saved_state:
            flash('Drive認証エラー: stateが一致しません', 'error')
            return redirect(url_for('urls.drive_guide'))

        code = request.args.get('code')
        if not code:
            error = request.args.get('error', '不明なエラー')
            flash(f'Drive認証がキャンセルされました: {error}', 'error')
            return redirect(url_for('urls.drive_guide'))

        # codeをトークンに交換
        resp = http_requests.post(GOOGLE_TOKEN_URI, data={
            'code':          code,
            'client_id':     Config.DRIVE_CLIENT_ID,
            'client_secret': Config.DRIVE_CLIENT_SECRET,
            'redirect_uri':  Config.DRIVE_REDIRECT_URI,
            'grant_type':    'authorization_code',
        })
        token_data = resp.json()

        if 'error' in token_data:
            flash(f'Drive認証エラー: {token_data["error"]} - {token_data.get("error_description", "")}', 'error')
            return redirect(url_for('urls.drive_guide'))

        refresh_token = token_data.get('refresh_token')
        before = _last_account()
        if refresh_token:
            if save_refresh_token(refresh_token):
                try:
                    account = drive_account(Config)
                    _keep_account(account)
                except Exception as e:
                    logging.warning('drive_callback account: %s', e)
                    account = ''
                flash('✅ Google Drive連携が完了しました！' + (f'　許可を出したアカウント：{account}' if account else '')
                      + '　最後に，PythonAnywhere でサイトを Reload してください', 'success')
                if account and before and account != before:
                    flash(f'前回は {before} の許可でした．アカウントを変えるつもりでなければ，もう一度連携して {before} を選んでください', 'error')
                if 'drive.readonly' not in (token_data.get('scope') or 'drive.readonly'):
                    flash('Drive のファイルを読む許可が付いていません．もう一度連携し，チェック欄をすべて入れてください', 'error')
            else:
                flash('トークンの保存に失敗しました。config.pyを確認してください。', 'error')
        else:
            flash('リフレッシュトークンが取得できませんでした。再度お試しください。', 'error')

    except Exception as e:
        logging.error("drive_callback error: %s", e)
        flash(f'Drive認証エラー: {str(e)}', 'error')

    return redirect(url_for('urls.drive_guide'))


@urls_bp.route('/drive_analyze/<int:item_id>', methods=['POST'])
@login_required
def drive_analyze(item_id):
    """
    保存前に、URLが返すコンテンツを解析して候補を返す。
    HTMLの場合は埋め込まれたPDF等を抽出する。
    バイナリの場合は'direct'タイプの候補1件を返す。
    Slackの場合は専用処理として'slack'タイプを返す。
    """
    try:
        item = get_url_by_id(item_id)
        if not item:
            return jsonify({'ok': False, 'error': 'アイテムが見つかりません'})

        url = (item.get('url') or '').strip()
        if not url:
            return jsonify({'ok': False, 'error': 'URLが登録されていません'})

        source_type = item.get('source_type', 'other')

        # Slackは別ルート（メッセージとして保存）
        if source_type == 'slack':
            return jsonify({
                'ok':           True,
                'source_url':   url,
                'source_type':  'slack',
                'source_mimetype': '',
                'candidates': [{
                    'url':   url,
                    'label': item.get('title') or 'Slackメッセージ',
                    'kind':  'slack',
                }],
            })

        # それ以外は実際にURLを取得して解析
        result = analyze_url(url)
        return jsonify(result)

    except Exception as e:
        logging.error("drive_analyze error: %s", e)
        return jsonify({'ok': False, 'error': str(e)}), 500


@urls_bp.route('/drive_analyze_blob/<int:item_id>', methods=['POST'])
@login_required
def drive_analyze_blob(item_id):
    """
    ブラウザがfetchで取得したバイナリ（Base64）を受け取って解析する。
    認証が必要なページに対し、クライアント側でブラウザのクッキー込みでfetchした結果を渡す用途。

    リクエストJSON:
      {
        "source_url":   "...",       # 取得元URL
        "content_type": "...",       # Content-Type
        "data_b64":     "...",       # Base64エンコードされたコンテンツ
      }
    """
    try:
        item = get_url_by_id(item_id)
        if not item:
            return jsonify({'ok': False, 'error': 'アイテムが見つかりません'})

        data = request.get_json(silent=True) or {}
        source_url   = (data.get('source_url')   or item.get('url') or '').strip()
        content_type = (data.get('content_type') or 'application/octet-stream').strip()
        data_b64     = data.get('data_b64') or ''

        if not data_b64:
            return jsonify({'ok': False, 'error': 'data_b64が指定されていません'})

        try:
            content_bytes = base64.b64decode(data_b64)
        except Exception as e:
            return jsonify({'ok': False, 'error': f'Base64デコード失敗: {str(e)}'})

        result = analyze_content(content_bytes, content_type, source_url)
        return jsonify(result)

    except Exception as e:
        logging.error("drive_analyze_blob error: %s", e)
        return jsonify({'ok': False, 'error': str(e)}), 500


@urls_bp.route('/drive_save_blob/<int:item_id>', methods=['POST'])
@login_required
def drive_save_blob(item_id):
    """
    ブラウザがfetchで取得したバイナリ（Base64）を直接Driveに保存する。
    認証が必要なリソースをユーザのブラウザ経由で取得した場合に使う。

    リクエストJSON:
      {
        "source_url":   "...",       # 取得元URL（記録・ファイル名推定用）
        "content_type": "...",       # Content-Type
        "data_b64":     "...",       # Base64エンコードされたコンテンツ
      }
    """
    try:
        item = get_url_by_id(item_id)
        if not item:
            return jsonify({'ok': False, 'error': 'アイテムが見つかりません'})

        data = request.get_json(silent=True) or {}
        source_url   = (data.get('source_url')   or item.get('url') or '').strip()
        content_type = (data.get('content_type') or 'application/octet-stream').strip()
        data_b64     = data.get('data_b64') or ''

        if not data_b64:
            return jsonify({'ok': False, 'error': 'data_b64が指定されていません'})

        try:
            content_bytes = base64.b64decode(data_b64)
        except Exception as e:
            return jsonify({'ok': False, 'error': f'Base64デコード失敗: {str(e)}'})

        folder_id = get_or_create_folder(Config, 'urls')
        result = save_blob_to_drive(
            Config,
            content_bytes=content_bytes,
            mimetype=content_type,
            source_url=source_url,
            folder_id=folder_id,
        )

        if result['ok']:
            update_drive_path(item_id, result['file_url'])
            return jsonify({
                'ok': True,
                'file_url': result['file_url'],
                'filename': result['filename'],
            })
        else:
            return jsonify(result)

    except Exception as e:
        logging.error("drive_save_blob error: %s", e)
        return jsonify({'ok': False, 'error': str(e)}), 500


@urls_bp.route('/drive_save/<int:item_id>', methods=['POST'])
@login_required
def drive_save(item_id):
    """URLのコンテンツをGoogle Driveに保存する。

    リクエストJSON（任意）:
      { "target_url": "実際に取得するURL" }
        - 未指定の場合はitem.urlをそのまま取得する（後方互換）
        - 指定された場合はそちらからバイナリを取得する
          （HTMLビューア内の埋め込みPDFを保存する際に使用）
    """
    try:
        item = get_url_by_id(item_id)
        if not item:
            return jsonify({'ok': False, 'error': 'アイテムが見つかりません'})

        url = item.get('url', '').strip()
        if not url:
            return jsonify({'ok': False, 'error': 'URLが登録されていません'})

        # リクエストボディから保存ターゲットを取得（任意）
        target_url = ''
        if request.is_json:
            data = request.get_json(silent=True) or {}
            target_url = (data.get('target_url') or '').strip()

        folder_id = get_or_create_folder(Config, 'urls')
        source_type = item.get('source_type', 'other')

        # Slackの場合はAPI経由でメッセージを取得して保存
        if source_type == 'slack':
            token = getattr(Config, 'SLACK_USER_TOKEN', None)
            if not token:
                return jsonify({'ok': False, 'error': 'Slackトークンが設定されていません'})

            slack_result = fetch_slack_messages(token, url, context=5)
            if not slack_result.get('ok'):
                return jsonify({'ok': False, 'error': 'Slackメッセージの取得に失敗: ' + slack_result.get('error', '')})

            result = save_slack_to_drive(
                Config,
                messages=slack_result['messages'],
                title=item.get('title') or 'slack_message',
                channel_id=slack_result.get('channel_id', ''),
                folder_id=folder_id,
            )

        # それ以外はURLからHTTPで取得して保存
        else:
            result = save_to_drive(Config, url, folder_id=folder_id, target_url=target_url or None)

        if result['ok']:
            update_drive_path(item_id, result['file_url'])
            return jsonify({
                'ok': True,
                'file_url': result['file_url'],
                'filename': result['filename'],
            })
        else:
            return jsonify(result)

    except Exception as e:
        logging.error("drive_save error: %s", e)
        return jsonify({'ok': False, 'error': str(e)}), 500

@urls_bp.route('/item/<int:item_id>')
@login_required
def item(item_id):
    """アイテム詳細ページ（固有URL）"""
    item = get_url_by_id(item_id)
    if not item:
        flash('アイテムが見つかりません', 'error')
        return redirect(url_for('urls.index'))

    self_url = f"{_site()}/urls/item/{item_id}"
    drive_short_url = f"{_site()}/urls/d/{item_id}" if item.get('drive_path') else None
    return render_template('urls/item.html', item=item, self_url=self_url,
                           drive_short_url=drive_short_url)


@urls_bp.route('/d/<int:item_id>')
@login_required
def drive_redirect(item_id):
    """
    短縮URL。アイテムのウラルスビューページを表示する。
    PDFは <iframe src="/urls/raw/<id>"> でFUJIN-P経由で配信される。
    """
    try:
        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
            SELECT id, title, drive_path, drive_folder, memo, source_type, community, tags,
                   captured_at, created_at
            FROM urls_index WHERE id = %s
        """, (item_id,))
        row = cursor.fetchone()
        if not row or not row.get('drive_path'):
            return "ファイルが見つかりません", 404

        # 日時の整形
        for col in ('captured_at', 'created_at'):
            if row.get(col) and hasattr(row[col], 'strftime'):
                row[col] = row[col].strftime('%Y-%m-%d %H:%M')

        short_url = f"{_site()}/urls/d/{item_id}"
        raw_url   = url_for('urls.raw', item_id=item_id, view=1)

        return render_template(
            'urls/view.html',
            item=row,
            short_url=short_url,
            drive_path=row['drive_path'],
            preview_url=raw_url, download_url=url_for('urls.raw', item_id=item_id, dl=1),
        )

    except Exception as e:
        logging.error("drive_redirect error: %s", e)
        return "エラーが発生しました", 500
    finally:
        if 'conn' in locals() and conn.is_connected():
            cursor.close()
            conn.close()


# ─────────────────────────────────────────
# /raw/<id> - FUJIN-P経由でDriveからファイルを取得し配信する
# 控え（一時領域）は Drive のファイルごとに持ち，出すたびに Drive の更新時刻と比べる
# ─────────────────────────────────────────

_CACHE_DIR = os.path.join(tempfile.gettempdir(), 'urls_drive_cache')
os.makedirs(_CACHE_DIR, mode=0o700, exist_ok=True)


def _cache_paths(drive_id):
    base = os.path.join(_CACHE_DIR, f'file_{drive_id}')
    return base + '.bin', base + '.json'


def _read_cache(drive_id):
    bin_path, meta_path = _cache_paths(drive_id)
    try:
        with open(meta_path, 'r', encoding='utf-8') as f:
            meta = json.load(f)
        with open(bin_path, 'rb') as f:
            content = f.read()
        return dict(meta, content=content) if len(content) == meta['size'] else None
    except (OSError, ValueError, KeyError):
        return None


def _write_cache(drive_id, result):
    """控えに書く。失敗しても黙って続ける（あくまで控え）。"""
    try:
        for name in os.listdir(_CACHE_DIR):          # 1日たった控えは片づける
            p = os.path.join(_CACHE_DIR, name)
            if time.time() - os.path.getmtime(p) > 86400:
                os.remove(p)
        for path, data in zip(_cache_paths(drive_id), (result['content'], json.dumps(
                {k: result[k] for k in ('mimetype', 'filename', 'modified')} | {'size': len(result['content'])}).encode())):
            tmp = f'{path}.{os.getpid()}.{secrets.token_hex(4)}'
            with open(tmp, 'wb') as f:
                f.write(data)
            os.replace(tmp, path)
    except OSError as e:
        logging.warning("urls cache write error: %s", e)


def _safe_content_disposition(filename):
    """
    日本語等の非ASCIIファイル名でも安全なContent-Dispositionを構築する。
    RFC 5987 形式（filename* with UTF-8 percent-encoding）と、
    フォールバック用のASCIIファイル名の両方を返す。
    """
    from urllib.parse import quote
    if not filename:
        filename = 'file'
    # ASCIIフォールバック：非ASCII文字を '?' に置換、引用符はエスケープ
    try:
        ascii_fallback = filename.encode('ascii').decode('ascii')
    except UnicodeEncodeError:
        ascii_fallback = filename.encode('ascii', errors='replace').decode('ascii')
    ascii_fallback = ascii_fallback.replace('"', '_')
    # RFC 5987 utf-8 エンコード
    utf8_encoded = quote(filename, safe='')
    return f'inline; filename="{ascii_fallback}"; filename*=UTF-8\'\'{utf8_encoded}'


# 開いてもスクリプトが動かない種類．これ以外は，囲い（sandbox）の中で開く
_PLAIN = re.compile(r'(application/pdf|image/(png|jpeg|gif|webp|bmp)|audio/.*|video/.*|text/plain|text/csv)$')
_BOX = 'sandbox allow-popups allow-popups-to-escape-sandbox'
# HTML は図などをスクリプトで描くものがあるので動かす．allow-same-origin は付けない：
# このサイトの外の人として動くので，ログインやほかのページの中身には手が届かない（v1.9）
_BOX_HTML = _BOX + ' allow-scripts allow-modals allow-downloads'


@urls_bp.route('/raw/<int:item_id>')
@login_required
def raw(item_id):
    """
    アイテムの実コンテンツをDriveから取得して配信する。
    閲覧制御はFUJIN-Pログインで行い、Drive側の共有権限は問わない。
    view=1 なら，ブラウザが見せられない種類（Word・Excel・Markdown など）を読めるページにして返す．dl=1 なら手元に落とす．
    """
    item = get_url_by_id(item_id)
    if not item or not item.get('drive_path'):
        return "ファイルが見つかりません", 404
    drive_id = drive_sync.drive_id_of(item['drive_path'])
    if not drive_id:
        return "Drive URLの解析に失敗しました", 500

    cached = _read_cache(drive_id)
    result = fetch_drive_file(Config, drive_id, known=cached and cached['modified'])
    if not result.get('ok'):
        logging.error("raw fetch failed: %s", result.get('error'))
        return Response(f"表示できませんでした: {result.get('error', '')}", 502, mimetype='text/plain')
    if result.get('same'):
        result = cached
    else:
        _write_cache(drive_id, result)

    data, name = result['content'], result['filename']
    kind, mime = preview.kind(result['mimetype'], name, data)
    headers = {'Content-Disposition': _safe_content_disposition(name), 'X-Content-Type-Options': 'nosniff'}
    if request.args.get('dl'):
        headers['Content-Disposition'] = headers['Content-Disposition'].replace('inline', 'attachment', 1)
    elif kind == 'page' and request.args.get('view'):
        return Response(preview.page(mime, name, data), content_type='text/html; charset=utf-8',
                        headers={'X-Content-Type-Options': 'nosniff', 'Content-Security-Policy':
                                 _BOX + "; default-src 'none'; style-src 'unsafe-inline'"})
    if mime in ('text/markdown', 'text/x-markdown'):
        mime = 'text/plain'
    if not _PLAIN.match(mime):
        headers['Content-Security-Policy'] = _BOX_HTML if kind == 'html' else _BOX
    enc = preview.charset(data) if kind == 'html' else 'utf-8' if mime in ('text/plain', 'text/csv') else ''
    resp = Response(data, content_type=f'{mime}; charset={enc}' if enc else mime, headers=headers)
    if kind == 'av':                              # 動画の途中への移動に応える
        resp.make_conditional(request.environ, accept_ranges=True, complete_length=len(data))
    return resp


# ─────────────────────────────────────────
# Drive との同期（v1.4，v1.5 で大量のファイルに対応）
# Drive の「urls」フォルダに人が置いたものを見て回り，画面で認めたものだけを索引に加える．
# ぱおの一括更新から頼まれたとき（refresh_index．v1.7）は，外したものと削除したものを除いて，新しいものを全部加える．
# Drive から消えたものは印を付けて知らせるだけで，索引からは消さない．Drive には何も書かない．
# ─────────────────────────────────────────

_FROM_DRIVE = {'gone': 'Drive に見当たりません', 'trashed': 'Drive のゴミ箱にあります', 'unknown': '確かめられませんでした'}


def _skip(cur, ids):
    if ids:
        cur.executemany("INSERT IGNORE INTO urls_skips (drive_id, skipped_at) VALUES (%s, %s)", [(i, get_jst_now()) for i in ids])


def _skips():
    return {r['drive_id'] for r in _query("SELECT drive_id FROM urls_skips")}


def _compare():
    """Drive と索引を突き合わせ，印（drive_missing_at）と置き場所（drive_folder）を今の姿に合わせる"""
    root, files, other = drive_sync.scan(Config)
    by_id = {f['id']: f for f in files}
    conn = mysql.connector.connect(**DatabaseConfig.default())
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute("SELECT id, title, drive_path, drive_folder, drive_missing_at, drive_modified_at, drive_name FROM urls_index WHERE drive_path > '' ORDER BY id")
        rows = cur.fetchall()
        for r in rows:
            r['drive_id'] = drive_sync.drive_id_of(r['drive_path'])
        state = drive_sync.check(Config, [r['drive_id'] for r in rows if r['drive_id'] and r['drive_id'] not in by_id])
        now, warn, moved, linked, outside, updated = get_jst_now(), [], 0, 0, 0, 0
        for r in rows:
            f = by_id.get(r['drive_id'])
            st = 'ok' if f else state.get(r['drive_id'], 'unknown')
            if st != 'ok':
                warn.append({'id': r['id'], 'title': r['title'] or '（タイトルなし）', 'why': _FROM_DRIVE[st]})
            if st in ('gone', 'trashed'):
                if not r['drive_missing_at']:
                    cur.execute("UPDATE urls_index SET drive_missing_at=%s WHERE id=%s", (now, r['id']))
            elif st == 'ok' and r['drive_missing_at']:
                cur.execute("UPDATE urls_index SET drive_missing_at=NULL WHERE id=%s", (r['id'],))
            if f:
                linked += 1
                if f['modified'] and r['drive_modified_at'] != f['modified']:
                    updated += r['drive_modified_at'] is not None
                    cur.execute("UPDATE urls_index SET drive_modified_at=%s WHERE id=%s", (f['modified'], r['id']))
                if r['drive_name'] != f['name'][:500]:
                    cur.execute("UPDATE urls_index SET drive_name=%s WHERE id=%s", (f['name'][:500], r['id']))
                if (r['drive_folder'] or '') != f['folder']:
                    moved += r['drive_folder'] is not None
                    cur.execute("UPDATE urls_index SET drive_folder=%s WHERE id=%s", (f['folder'], r['id']))
            elif st == 'ok':
                outside += 1
                cur.execute("UPDATE urls_index SET drive_folder=NULL WHERE id=%s", (r['id'],))
        conn.commit()
    finally:
        conn.close()
    known = {r['drive_id'] for r in rows}
    return {'new': [f for f in files if f['id'] not in known], 'warn': warn, 'moved': moved, 'linked': linked,
            'outside': outside, 'updated': updated, 'files': len(files), 'root': root, **other}


@urls_bp.route('/sync')
@login_required
def sync():
    return render_template('urls/sync.html', drive_connected=bool(conf(Config, 'DRIVE_REFRESH_TOKEN')))


def _scan_path(token):
    return os.path.join(_CACHE_DIR, f'scan_{token}.json')


@urls_bp.route('/sync/scan', methods=['POST'])
@login_required
def sync_scan():
    try:
        r = _compare()
        for f in r['new']:
            for k in ('created', 'modified'):
                f[k] = f[k].strftime('%Y-%m-%d %H:%M:%S') if f[k] else ''
        token = secrets.token_hex(16)
        with open(_scan_path(token), 'w', encoding='utf-8') as fp:      # 登録のときに，もう一度 Drive を見なくて済むように
            json.dump(r['new'], fp)
    except Exception as e:
        logging.exception('urls sync scan')
        return jsonify({'ok': False, 'error': str(e)})
    skips = _skips()
    r['new'] = [[f['id'], f['name'], f['folder'], f['modified'][:16], f['link'], int(f['id'] in skips)] for f in r['new']]
    return jsonify({'ok': True, 'token': token, **r})


@urls_bp.route('/sync/apply', methods=['POST'])
@login_required
def sync_apply():
    """画面で認めたファイルを索引に加える．画面からは ID だけを受け取り，中身は見たときの控えから取る"""
    d = request.get_json(silent=True) or {}
    ids, token = d.get('ids'), str(d.get('token') or '')
    if not isinstance(ids, list) or not ids:
        return jsonify({'ok': False, 'error': '登録するものが選ばれていません'})
    try:
        if not re.fullmatch(r'[0-9a-f]{32}', token):
            raise FileNotFoundError
        with open(_scan_path(token), encoding='utf-8') as fp:
            found = json.load(fp)
    except (OSError, ValueError):
        return jsonify({'ok': False, 'error': '見てから時間がたっています．もう一度「Drive を見る」を押してください'})
    want = {str(i) for i in ids}
    try:
        made = register(found, want, session.get('user_id'), skip_rest=True)
        return jsonify({'ok': True, 'made': made, 'base': f'{_site()}/urls/d/', 'skipped': len(want) - len(made)})
    except Exception as e:
        logging.exception('urls sync apply')
        return jsonify({'ok': False, 'error': str(e)})


def register(found, want, uid, skip_rest=False):
    """見つかったファイル（found）のうち want の ID のものを索引に加える．戻り値は [番号, 題名, フォルダ, Drive の ID] の並び．
    skip_rest なら，選ばれなかったものを「自動では登録しない」ものとして覚える"""
    conn = mysql.connector.connect(**DatabaseConfig.default())
    try:
        cur = conn.cursor()
        cur.execute("SELECT GET_LOCK('urls_sync', 60)")          # 二重に押されても，同じものを2行にしない
        if cur.fetchone()[0] != 1:
            raise RuntimeError('別の同期が動いています．少し待ってからお試しください')
        try:
            cur.execute("SELECT drive_path FROM urls_index WHERE drive_path > ''")
            known = {drive_sync.drive_id_of(r[0]) for r in cur.fetchall()}
            cur.execute("SELECT COALESCE(MAX(id), 0) FROM urls_index")
            last, now = cur.fetchone()[0], get_jst_now()
            todo = [f for f in found if f['id'] in want and f['id'] not in known]
            for i in range(0, len(todo), 500):
                cur.executemany("""
                    INSERT INTO urls_index (url, title, source_type, captured_at, drive_path, drive_folder,
                                            drive_modified_at, drive_name, created_by, created_at, updated_at)
                    VALUES (%s, %s, 'gdrive', %s, %s, %s, %s, %s, %s, %s, %s)
                """, [(f['link'], (re.sub(r'\.[A-Za-z0-9]{1,5}$', '', f['name']) or f['name'])[:500], f['created'] or now,
                       f['link'], f['folder'], f['modified'] or None, f['name'][:500], uid, now, now) for f in todo[i:i + 500]])
            if want:
                cur.executemany("DELETE FROM urls_skips WHERE drive_id = %s", [(i,) for i in want])
            if skip_rest:
                _skip(cur, [f['id'] for f in found if f['id'] not in want and f['id'] not in known])
            mine = {f['id'] for f in todo}
            cur.execute("SELECT id, title, drive_folder, drive_path FROM urls_index WHERE id > %s ORDER BY id", (last,))
            made = [[r[0], r[1], r[2] or '', drive_sync.drive_id_of(r[3])] for r in cur.fetchall()]
            conn.commit()
            return [m for m in made if m[3] in mine]
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.execute("SELECT RELEASE_LOCK('urls_sync')")
            cur.fetchone()
    finally:
        conn.close()


def refresh_index(uid):
    """Drive の今の姿に索引を合わせ，新しいファイルを加える（v1.7．ぱおの一括更新から）．戻り値は _compare の結果＋made・held"""
    r, skips = _compare(), _skips()
    want = {f['id'] for f in r['new']} - skips
    r['made'] = register(r['new'], want, uid) if want else []
    r['held'] = len(r['new']) - len(want)
    return r


@urls_bp.route('/return_to_fujin')
@login_required
def return_to_fujin():
    """FUJIN-Pダッシュボードに戻る"""
    return redirect_to_dashboard()
