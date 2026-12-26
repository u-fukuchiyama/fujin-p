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
    save_to_drive, save_slack_to_drive, get_or_create_folder,
    analyze_url, analyze_content, save_blob_to_drive, fetch_drive_file,
)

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


def get_all_urls(search=None):
    try:
        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
            SELECT id, url, url2, url3, title, source_type, community, tags,
                   captured_at, created_at, updated_at, drive_path, memo
            FROM urls_index
            ORDER BY captured_at DESC, created_at DESC
            LIMIT 500
        """)
        rows = cursor.fetchall()

        if search:
            sl = search.lower()
            results = []
            for r in rows:
                haystack = " ".join([
                    str(r.get('url') or ''),
                    str(r.get('url2') or ''),
                    str(r.get('url3') or ''),
                    str(r.get('title') or ''),
                    str(r.get('source_type') or ''),
                    str(r.get('community') or ''),
                    str(r.get('tags') or ''),
                    str(r.get('memo') or ''),
                ]).lower()
                if sl in haystack:
                    results.append(r)
        else:
            results = rows[:200]

        for r in results:
            for col in ('captured_at', 'created_at', 'updated_at'):
                if r.get(col) and hasattr(r[col], 'strftime'):
                    r[col] = r[col].strftime('%Y-%m-%d %H:%M')
        return results

    except Exception as e:
        logging.error("get_all_urls error: %s", e)
        return []
    finally:
        if 'conn' in locals() and conn.is_connected():
            cursor.close()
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
            UPDATE urls_index SET drive_path = %s, updated_at = %s WHERE id = %s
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

        if "DRIVE_REFRESH_TOKEN = None" in content:
            # コメント付きの行ごと置換
            content = re.sub(
                r"DRIVE_REFRESH_TOKEN = None.*",
                f"DRIVE_REFRESH_TOKEN = '{token}'",
                content
            )
        elif "DRIVE_REFRESH_TOKEN = '" in content:
            content = re.sub(
                r"DRIVE_REFRESH_TOKEN = '.*?'",
                f"DRIVE_REFRESH_TOKEN = '{token}'",
                content
            )
        else:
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
    search = request.args.get('q', '').strip()
    items = get_all_urls(search if search else None)
    drive_connected = bool(getattr(Config, 'DRIVE_REFRESH_TOKEN', None))
    return render_template('urls/index.html', items=items, search=search,
                           drive_connected=drive_connected)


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
        cursor.execute("DELETE FROM urls_index WHERE id = %s", (item_id,))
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
                 captured_at, drive_path, created_by, created_at, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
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


@urls_bp.route('/drive_auth')
@login_required
def drive_auth():
    """Google Drive OAuth認証を開始する（PKCEなし）"""
    state = secrets.token_urlsafe(16)
    session['drive_oauth_state'] = state

    params = {
        'client_id':     Config.DRIVE_CLIENT_ID,
        'redirect_uri':  Config.DRIVE_REDIRECT_URI,
        'response_type': 'code',
        'scope':         DRIVE_SCOPE,
        'access_type':   'offline',
        'prompt':        'consent',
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
            return redirect(url_for('urls.index'))

        code = request.args.get('code')
        if not code:
            error = request.args.get('error', '不明なエラー')
            flash(f'Drive認証がキャンセルされました: {error}', 'error')
            return redirect(url_for('urls.index'))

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
            return redirect(url_for('urls.index'))

        refresh_token = token_data.get('refresh_token')
        if refresh_token:
            if save_refresh_token(refresh_token):
                flash('✅ Google Drive連携が完了しました！', 'success')
            else:
                flash('トークンの保存に失敗しました。config.pyを確認してください。', 'error')
        else:
            flash('リフレッシュトークンが取得できませんでした。再度お試しください。', 'error')

    except Exception as e:
        logging.error("drive_callback error: %s", e)
        flash(f'Drive認証エラー: {str(e)}', 'error')

    return redirect(url_for('urls.index'))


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

    self_url = f"{Config.BASE_URL}/urls/item/{item_id}"
    drive_short_url = f"{Config.BASE_URL}/urls/d/{item_id}" if item.get('drive_path') else None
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
            SELECT id, title, drive_path, memo, source_type, community, tags,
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

        short_url = f"{Config.BASE_URL}/urls/d/{item_id}"
        raw_url   = url_for('urls.raw', item_id=item_id)

        return render_template(
            'urls/view.html',
            item=row,
            short_url=short_url,
            drive_path=row['drive_path'],
            preview_url=raw_url,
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
# 簡易キャッシュ（/tmp）付き
# ─────────────────────────────────────────

# キャッシュ設定
_CACHE_DIR     = os.path.join(tempfile.gettempdir(), 'urls_drive_cache')
_CACHE_TTL_SEC = 3600  # 1時間

os.makedirs(_CACHE_DIR, exist_ok=True)


def _cache_paths(item_id):
    """指定アイテムのキャッシュファイルパス（バイナリとメタ）を返す。"""
    base = os.path.join(_CACHE_DIR, f'item_{item_id}')
    return base + '.bin', base + '.json'


def _read_cache(item_id):
    """キャッシュが有効ならその内容を返す。なければNone。"""
    bin_path, meta_path = _cache_paths(item_id)
    try:
        if not (os.path.exists(bin_path) and os.path.exists(meta_path)):
            return None
        mtime = os.path.getmtime(bin_path)
        if time.time() - mtime > _CACHE_TTL_SEC:
            return None  # 期限切れ
        with open(meta_path, 'r', encoding='utf-8') as f:
            meta = json.load(f)
        with open(bin_path, 'rb') as f:
            content = f.read()
        return {
            'content':  content,
            'mimetype': meta.get('mimetype', 'application/octet-stream'),
            'filename': meta.get('filename', 'file'),
        }
    except Exception as e:
        logging.warning("urls cache read error: %s", e)
        return None


def _write_cache(item_id, content, mimetype, filename):
    """キャッシュに書き込む。失敗しても黙って続行（あくまでキャッシュ）。"""
    bin_path, meta_path = _cache_paths(item_id)
    try:
        with open(bin_path, 'wb') as f:
            f.write(content)
        with open(meta_path, 'w', encoding='utf-8') as f:
            json.dump({'mimetype': mimetype, 'filename': filename}, f)
    except Exception as e:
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


@urls_bp.route('/raw/<int:item_id>')
@login_required
def raw(item_id):
    """
    アイテムの実コンテンツをDriveから取得して配信する。
    閲覧制御はFUJIN-Pログインで行い、Drive側の共有権限は問わない。
    /tmpに1時間キャッシュ。
    """
    try:
        # キャッシュ確認
        cached = _read_cache(item_id)
        if cached:
            return Response(
                cached['content'],
                mimetype=cached['mimetype'],
                headers={
                    'Content-Disposition': _safe_content_disposition(cached['filename']),
                    'X-Urls-Cache': 'hit',
                },
            )

        # DBからdrive_pathを取得
        conn = mysql.connector.connect(**DatabaseConfig.default())
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT drive_path FROM urls_index WHERE id = %s", (item_id,))
        row = cursor.fetchone()
        if not row or not row.get('drive_path'):
            return "ファイルが見つかりません", 404

        # Drive IDを抽出
        drive_id = _extract_drive_id(row['drive_path'])
        if not drive_id:
            return "Drive URLの解析に失敗しました", 500

        # Driveから取得
        result = fetch_drive_file(Config, drive_id)
        if not result.get('ok'):
            logging.error("raw fetch failed: %s", result.get('error'))
            return f"Driveからの取得に失敗しました: {result.get('error', '')}", 502

        # キャッシュ書き込み
        _write_cache(item_id, result['content'], result['mimetype'], result['filename'])

        return Response(
            result['content'],
            mimetype=result['mimetype'],
            headers={
                'Content-Disposition': _safe_content_disposition(result['filename']),
                'X-Urls-Cache': 'miss',
            },
        )

    except Exception as e:
        logging.error("raw error: %s", e)
        return "エラーが発生しました", 500
    finally:
        if 'conn' in locals() and conn.is_connected():
            cursor.close()
            conn.close()


def _extract_drive_id(drive_url):
    """Google Drive webViewLink からファイルIDを抽出する。

    対応URL例:
      https://drive.google.com/file/d/<ID>/view?usp=drivesdk
      https://drive.google.com/open?id=<ID>
      https://drive.google.com/uc?id=<ID>&export=...
    """
    if not drive_url:
        return None
    # /file/d/<ID>/  パターン
    m = re.search(r'/file/d/([a-zA-Z0-9_-]+)', drive_url)
    if m:
        return m.group(1)
    # ?id=<ID>  または  &id=<ID>  パターン
    m = re.search(r'[?&]id=([a-zA-Z0-9_-]+)', drive_url)
    if m:
        return m.group(1)
    return None

@urls_bp.route('/return_to_fujin')
@login_required
def return_to_fujin():
    """FUJIN-Pダッシュボードに戻る"""
    return redirect_to_dashboard()
