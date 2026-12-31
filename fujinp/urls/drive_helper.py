"""
drive_helper.py
ウラルス用 Google Drive APIユーティリティ
URLのコンテンツを取得してGoogle Driveに保存する
"""
import logging
import mimetypes
import os
import re
import requests
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload, MediaIoBaseDownload
import io


# バイナリ系（そのまま保存できる）と判定するMIMEタイプの先頭
BINARY_MIME_PREFIXES = (
    'application/pdf',
    'application/msword',
    'application/vnd.openxmlformats',
    'application/vnd.ms-',
    'application/vnd.oasis.opendocument',
    'application/zip',
    'application/x-rar',
    'application/octet-stream',
    'image/',
    'audio/',
    'video/',
    'text/csv',
    'text/plain',
)

# 拡張子からMIMEタイプを推測するための既知の拡張子
KNOWN_DOCUMENT_EXTS = (
    '.pdf', '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx',
    '.odt', '.ods', '.odp', '.rtf', '.txt', '.csv',
    '.jpg', '.jpeg', '.png', '.gif', '.webp', '.svg', '.bmp',
    '.zip', '.tar', '.gz', '.7z',
)


FILE_SCOPES = ['https://www.googleapis.com/auth/drive.file']
# 人が Drive の側で置いたファイルも読むための範囲（連携のときに両方の許可を得ている）
READ_SCOPES = FILE_SCOPES + ['https://www.googleapis.com/auth/drive.readonly']


def conf(config, name):
    """設定値．ひな形の仮の文字（<YOUR_…>）は，無いものとして扱う"""
    v = getattr(config, name, None)
    return None if not v or str(v).startswith('<') else v


def _auth_error(e):
    t = str(e)
    if 'invalid_grant' in t:
        return 'Google Drive の許可が切れています．「Drive（再）連携のしかた」から承認し直してください'
    if 'invalid_scope' in t:
        return 'Drive のファイルを読む許可がありません．「Drive（再）連携のしかた」から，すべての項目にチェックを入れて承認し直してください'
    if 'invalid_client' in t or 'unauthorized_client' in t:
        return 'config.py の DRIVE_CLIENT_ID か DRIVE_CLIENT_SECRET が，Google に登録したものと合っていません'
    return f'Drive認証エラー: {t}'


def get_credentials(config, scopes=None):
    """
    config.pyの情報からGoogle Drive認証情報を取得する
    リフレッシュトークンが有効であれば自動更新する
    """
    missing = [k for k in ('DRIVE_CLIENT_ID', 'DRIVE_CLIENT_SECRET') if not conf(config, k)]
    if missing:
        return None, 'config.py の ' + '・'.join(missing) + ' が未設定です'
    if not conf(config, 'DRIVE_REFRESH_TOKEN'):
        return None, 'Drive認証が完了していません。先にDrive連携を行ってください。'

    try:
        creds = Credentials(
            token=None,
            refresh_token=config.DRIVE_REFRESH_TOKEN,
            token_uri='https://oauth2.googleapis.com/token',
            client_id=config.DRIVE_CLIENT_ID,
            client_secret=config.DRIVE_CLIENT_SECRET,
            scopes=scopes or FILE_SCOPES
        )
        # トークンを更新
        creds.refresh(Request())
        return creds, None

    except Exception as e:
        logging.error("Drive credentials error: %s", e)
        return None, _auth_error(e)


def drive_service(config, scopes=None):
    creds, error = get_credentials(config, scopes)
    if error:
        raise RuntimeError(error)
    return build('drive', 'v3', credentials=creds, cache_discovery=False)


def drive_account(config):
    """いまの許可を出した Google アカウントのメールアドレス．つながらなければ例外"""
    u = drive_service(config, READ_SCOPES).about().get(fields='user(emailAddress)').execute(num_retries=1)
    return (u.get('user') or {}).get('emailAddress') or ''


def _is_binary_mime(mimetype):
    """MIMEタイプがバイナリ系（そのまま保存可）かを判定する"""
    if not mimetype:
        return False
    mimetype = mimetype.lower().split(';')[0].strip()
    return any(mimetype.startswith(p) for p in BINARY_MIME_PREFIXES)


def _has_document_ext(url):
    """URLパスがバイナリ系の拡張子で終わるか"""
    try:
        path = urlparse(url).path.lower()
        return any(path.endswith(ext) for ext in KNOWN_DOCUMENT_EXTS)
    except Exception:
        return False


def _guess_label_from_url(url, fallback='リンク先'):
    """URLからユーザ表示用のラベル（ファイル名相当）を組み立てる"""
    try:
        path = urlparse(url).path
        if path:
            last = path.rstrip('/').split('/')[-1]
            if last:
                return last
    except Exception:
        pass
    return fallback


def _extract_pdf_candidates(html_text, base_url):
    """
    HTMLから埋め込まれたPDFや文書ファイルの候補URLを抽出する。
    戻り値: [{'url': absolute_url, 'label': 表示名, 'kind': 'iframe'|'embed'|'object'|'link'}]
    重複URLは除去する。
    """
    candidates = []
    seen = set()

    def add(u, kind):
        if not u:
            return
        absu = urljoin(base_url, u.strip())
        if absu in seen:
            return
        # http(s)以外は除外（data:, javascript:, mailto: 等）
        if not absu.lower().startswith(('http://', 'https://')):
            return
        seen.add(absu)
        candidates.append({
            'url':   absu,
            'label': _guess_label_from_url(absu),
            'kind':  kind,
        })

    try:
        soup = BeautifulSoup(html_text, 'html.parser')

        # <iframe src="...">, <embed src="...">, <object data="...">
        for tag in soup.find_all('iframe'):
            add(tag.get('src'), 'iframe')
        for tag in soup.find_all('embed'):
            add(tag.get('src'), 'embed')
        for tag in soup.find_all('object'):
            add(tag.get('data'), 'object')

        # PDF.jsビューアでよくある #file=... パラメータ
        # 例: /static/pdf.js/web/viewer.html?file=/path/to/foo.pdf
        for tag in soup.find_all('iframe'):
            src = tag.get('src') or ''
            m = re.search(r'[?&]file=([^&#]+)', src)
            if m:
                from urllib.parse import unquote
                add(unquote(m.group(1)), 'iframe')

        # <a href="...pdf"> など、ドキュメント拡張子のリンク
        for tag in soup.find_all('a', href=True):
            href = tag.get('href', '')
            if _has_document_ext(href):
                add(href, 'link')

        # <link rel="alternate" type="application/pdf" href="...">
        for tag in soup.find_all('link', rel=True):
            rel = ' '.join(tag.get('rel') or [])
            if 'alternate' in rel:
                ctype = (tag.get('type') or '').lower()
                if 'pdf' in ctype or _has_document_ext(tag.get('href', '')):
                    add(tag.get('href'), 'link')

    except Exception as e:
        logging.error("_extract_pdf_candidates error: %s", e)

    return candidates


def _build_hex_dump(content_bytes, max_bytes=100):
    """
    バイト列の先頭をhexdump風（16進+ASCII）にフォーマットする。
    """
    if not content_bytes:
        return '(empty)'
    sample = content_bytes[:max_bytes]
    lines = []
    for i in range(0, len(sample), 16):
        chunk = sample[i:i+16]
        hex_part = ' '.join(f'{b:02x}' for b in chunk)
        ascii_part = ''.join(chr(b) if 32 <= b < 127 else '.' for b in chunk)
        lines.append(f'{i:04x}  {hex_part:<48}  {ascii_part}')
    if len(content_bytes) > max_bytes:
        lines.append(f'... ({len(content_bytes)} bytes total)')
    return '\n'.join(lines)


def _detect_login_required_with_reason(response):
    """
    HTTPレスポンスがログイン要求かを判定し、判定理由を返す。
    Returns: (bool, reason_str)
    """
    try:
        if response.status_code in (401, 403):
            return True, f'HTTPステータス {response.status_code}'

        final_url = (response.url or '').lower()
        if '/login' in final_url:
            return True, f'最終URLに /login: {response.url}'
        if '/signin' in final_url:
            return True, f'最終URLに /signin: {response.url}'

        for r in response.history:
            loc = (r.headers.get('Location') or '').lower()
            if '/login' in loc:
                return True, f'リダイレクトで /login へ: {r.headers.get("Location")}'
            if '/signin' in loc:
                return True, f'リダイレクトで /signin へ: {r.headers.get("Location")}'
            if 'next=' in loc:
                return True, f'リダイレクトに next= パラメータ: {r.headers.get("Location")}'

        ctype = (response.headers.get('Content-Type') or '').lower()
        if 'html' in ctype:
            body = response.text[:8000].lower()
            score = 0
            matched = []
            for kw in ('login', 'sign in', 'ログイン', 'パスワード', 'password'):
                if kw in body:
                    score += 1
                    matched.append(kw)
            if 'name="password"' in body or "name='password'" in body or 'type="password"' in body:
                score += 2
                matched.append('password input field')
            if score >= 2:
                return True, f'ログインフォーム特徴（score={score}, matched={matched}）'
    except Exception as e:
        logging.error("_detect_login_required_with_reason error: %s", e)
    return False, ''


def _detect_login_required(response):
    """
    HTTPレスポンスがログイン要求の状態かを判定する。
    判定基準（いずれかに該当）:
      - HTTPステータスが401または403
      - リダイレクト後の最終URLが '/login' を含む
      - レスポンス中（リダイレクトチェイン含む）に Location: ...?next=... があった
      - 取得したHTMLにログインフォーム特徴が含まれる
    """
    try:
        # ステータス
        if response.status_code in (401, 403):
            return True

        # 最終URL
        final_url = (response.url or '').lower()
        if '/login' in final_url or '/signin' in final_url:
            return True

        # リダイレクトチェイン中のURL
        for r in response.history:
            loc = (r.headers.get('Location') or '').lower()
            if '/login' in loc or '/signin' in loc or 'next=' in loc:
                return True

        # HTMLボディの簡易判定（HTMLのときのみ）
        ctype = (response.headers.get('Content-Type') or '').lower()
        if 'html' in ctype:
            body = response.text[:8000].lower()
            # ログインフォーム的な特徴語をいくつか同時に持っているか
            score = 0
            for kw in ('login', 'sign in', 'ログイン', 'パスワード', 'password'):
                if kw in body:
                    score += 1
            # name="password" のような明確なフォーム要素
            if 'name="password"' in body or "name='password'" in body or 'type="password"' in body:
                score += 2
            if score >= 2:
                return True
    except Exception as e:
        logging.error("_detect_login_required error: %s", e)
    return False


def analyze_content(content_bytes, content_type, source_url):
    """
    既に取得したコンテンツ（ブラウザ経由など）を解析する。
    """
    debug = {
        'phase':           'browser_fetch_analyze',
        'source_url':      source_url,
        'content_type':    content_type,
        'content_length':  len(content_bytes) if content_bytes else 0,
        'hex_dump':        _build_hex_dump(content_bytes or b'', 100),
    }

    if content_bytes is None:
        return {'ok': False, 'error': 'コンテンツが空です', 'debug': debug}

    mimetype = (content_type or 'application/octet-stream').split(';')[0].strip().lower()
    debug['parsed_mimetype'] = mimetype

    # バイナリ系
    if _is_binary_mime(mimetype):
        debug['classification'] = 'binary'
        return {
            'ok':              True,
            'source_url':      source_url,
            'source_type':     'binary',
            'source_mimetype': mimetype,
            'candidates': [{
                'url':   source_url,
                'label': _guess_label_from_url(source_url, fallback='ファイル'),
                'kind':  'direct',
            }],
            'debug': debug,
        }

    # HTML系
    if 'html' in mimetype or 'xml' in mimetype:
        debug['classification'] = 'html'
        try:
            charset = 'utf-8'
            if content_type and 'charset=' in content_type.lower():
                charset = content_type.lower().split('charset=')[-1].split(';')[0].strip()
            debug['detected_charset'] = charset
            html_text = content_bytes.decode(charset, errors='replace')
        except Exception as e:
            logging.error("analyze_content decode error: %s", e)
            html_text = content_bytes.decode('utf-8', errors='replace')
            debug['decode_error'] = str(e)

        candidates = _extract_pdf_candidates(html_text, source_url)
        debug['extracted_count'] = len(candidates)
        return {
            'ok':              True,
            'source_url':      source_url,
            'source_type':     'html',
            'source_mimetype': mimetype,
            'candidates':      candidates,
            'debug':           debug,
        }

    # その他
    debug['classification'] = 'other_treated_as_binary'
    return {
        'ok':              True,
        'source_url':      source_url,
        'source_type':     'binary',
        'source_mimetype': mimetype,
        'candidates': [{
            'url':   source_url,
            'label': _guess_label_from_url(source_url, fallback='ファイル'),
            'kind':  'direct',
        }],
        'debug': debug,
    }


def analyze_url(url):
    """
    URLを解析して、保存すべき候補を返す。デバッグ情報も含める。
    """
    debug = {
        'phase': 'server_fetch',
        'requested_url': url,
        'final_url': None,
        'status_code': None,
        'content_type': None,
        'content_length': 0,
        'history': [],
        'hex_dump': '',
        'auth_detected': False,
        'auth_reason': '',
    }

    if not url:
        return {'ok': False, 'error': 'URLが指定されていません', 'debug': debug}

    headers = {
        'User-Agent': 'Mozilla/5.0 (compatible; FUJIN-P Urals/1.0)'
    }
    try:
        response = requests.get(url, headers=headers, timeout=30, allow_redirects=True)
    except requests.exceptions.RequestException as e:
        debug['error'] = str(e)
        return {'ok': False, 'error': f'URLの取得に失敗しました: {str(e)}', 'debug': debug}

    # デバッグ情報を収集
    debug['final_url']      = response.url
    debug['status_code']    = response.status_code
    debug['content_type']   = response.headers.get('Content-Type', '')
    debug['content_length'] = len(response.content)
    debug['history'] = [
        {
            'status':   r.status_code,
            'url':      r.url,
            'location': r.headers.get('Location', ''),
        }
        for r in response.history
    ]
    debug['hex_dump'] = _build_hex_dump(response.content, 100)

    # ログイン要求の検知
    is_auth, reason = _detect_login_required_with_reason(response)
    debug['auth_detected'] = is_auth
    debug['auth_reason']   = reason

    if is_auth:
        return {
            'ok':              True,
            'source_url':      url,
            'source_type':     'auth_required',
            'source_mimetype': '',
            'needs_auth':      True,
            'candidates':      [],
            'debug':           debug,
        }

    if response.status_code >= 400:
        return {'ok': False, 'error': f'HTTPエラー: {response.status_code}', 'debug': debug}

    content_type = response.headers.get('Content-Type', 'application/octet-stream')
    mimetype = content_type.split(';')[0].strip().lower()
    final_url = response.url

    if _is_binary_mime(mimetype):
        return {
            'ok':              True,
            'source_url':      final_url,
            'source_type':     'binary',
            'source_mimetype': mimetype,
            'needs_auth':      False,
            'candidates': [{
                'url':   final_url,
                'label': _guess_label_from_url(final_url, fallback='ファイル'),
                'kind':  'direct',
            }],
            'debug': debug,
        }

    if 'html' in mimetype or 'xml' in mimetype:
        try:
            candidates = _extract_pdf_candidates(response.text, final_url)
        except Exception as e:
            logging.error("analyze_url html parse error: %s", e)
            candidates = []
        return {
            'ok':              True,
            'source_url':      final_url,
            'source_type':     'html',
            'source_mimetype': mimetype,
            'needs_auth':      False,
            'candidates':      candidates,
            'debug':           debug,
        }

    return {
        'ok':              True,
        'source_url':      final_url,
        'source_type':     'binary',
        'source_mimetype': mimetype,
        'needs_auth':      False,
        'candidates': [{
            'url':   final_url,
            'label': _guess_label_from_url(final_url, fallback='ファイル'),
            'kind':  'direct',
        }],
        'debug': debug,
    }


def fetch_url_content(url):
    """
    URLからコンテンツを取得する
    戻り値: (content_bytes, filename, mimetype) or raises Exception
    """
    headers = {
        'User-Agent': 'Mozilla/5.0 (compatible; FUJIN-P Urals/1.0)'
    }
    response = requests.get(url, headers=headers, timeout=30, stream=True)
    response.raise_for_status()

    content_type = response.headers.get('Content-Type', 'application/octet-stream')
    # Content-Typeからmimedtypeを抽出（; charset=utf-8 等を除去）
    mimetype = content_type.split(';')[0].strip()

    # ファイル名の決定
    # 1. Content-Dispositionヘッダーから取得
    content_disposition = response.headers.get('Content-Disposition', '')
    filename = None
    if 'filename=' in content_disposition:
        filename = content_disposition.split('filename=')[-1].strip('"\'')

    # 2. URLのパスから取得
    if not filename:
        path = url.rstrip('/').split('/')[-1].split('?')[0]
        if path and '.' in path:
            filename = path

    # 3. MIMEタイプから拡張子を推定
    if not filename:
        ext = mimetypes.guess_extension(mimetype) or '.bin'
        # HTMLの場合
        if mimetype == 'text/html':
            ext = '.html'
        filename = 'urals_content' + ext

    content = response.content
    return content, filename, mimetype


def save_to_drive(config, url, folder_id=None, custom_filename=None, target_url=None):
    """
    URLのコンテンツをGoogle Driveに保存する。

    Args:
        url        : 元のURL（記録用）。target_urlが指定されない場合は実取得先も兼ねる。
        target_url : 実際にダウンロードする先のURL（HTMLビューア内の埋め込みPDFなど）。
                     指定されればこちらからバイナリを取得する。

    戻り値: {'ok': True, 'file_id': ..., 'file_url': ..., 'filename': ...}
         or {'ok': False, 'error': ...}
    """
    # 認証情報取得
    creds, error = get_credentials(config)
    if error:
        return {'ok': False, 'error': error}

    # 実取得先URL
    fetch_url = (target_url or url or '').strip()
    if not fetch_url:
        return {'ok': False, 'error': '取得先URLが指定されていません'}

    try:
        # URLからコンテンツ取得
        content, filename, mimetype = fetch_url_content(fetch_url)

        # 取得結果がまだHTMLだった場合、ユーザの意図と異なる可能性が高いので警告
        if mimetype.lower().startswith('text/html'):
            return {
                'ok': False,
                'error': (
                    '取得先がHTMLページでした（バイナリファイルではありません）。'
                    'リンク先がビューア等の場合、ウラルスは埋め込まれたPDFを自動的に検出して保存します。'
                ),
            }

        if custom_filename:
            filename = custom_filename

        # Drive APIクライアント構築
        service = build('drive', 'v3', credentials=creds)

        # ファイルメタデータ
        file_metadata = {'name': filename}
        if folder_id:
            file_metadata['parents'] = [folder_id]

        # アップロード
        media = MediaIoBaseUpload(
            io.BytesIO(content),
            mimetype=mimetype,
            resumable=len(content) > 5 * 1024 * 1024  # 5MB以上はresumable
        )

        file = service.files().create(
            body=file_metadata,
            media_body=media,
            fields='id, name, webViewLink'
        ).execute()

        return {
            'ok': True,
            'file_id': file['id'],
            'file_url': file.get('webViewLink', ''),
            'filename': file['name'],
        }

    except requests.exceptions.RequestException as e:
        logging.error("fetch_url_content error: %s", e)
        return {'ok': False, 'error': f'URLの取得に失敗しました: {str(e)}'}
    except Exception as e:
        logging.error("save_to_drive error: %s", e)
        return {'ok': False, 'error': str(e)}


def save_blob_to_drive(config, content_bytes, mimetype, source_url, folder_id=None, custom_filename=None, allow_html=False):
    """
    ブラウザ等から受け取ったバイトデータを直接Google Driveに保存する。

    Args:
        content_bytes  : 保存するバイト列
        mimetype       : Content-Type
        source_url     : 元URL（ファイル名推定とログ用）
        folder_id      : 保存先フォルダID
        custom_filename: 明示的なファイル名（任意）

    戻り値: {'ok': True, 'file_id': ..., 'file_url': ..., 'filename': ...}
         or {'ok': False, 'error': ...}
    """
    creds, error = get_credentials(config)
    if error:
        return {'ok': False, 'error': error}

    if not content_bytes:
        return {'ok': False, 'error': 'コンテンツが空です'}

    mt = (mimetype or 'application/octet-stream').split(';')[0].strip()

    # HTMLが渡されてきた場合は警告（ユーザの意図に合わない可能性）
    if mt.lower().startswith('text/html') and not allow_html:
        return {
            'ok': False,
            'error': (
                '取得結果がHTMLでした。ビューアページ等の可能性があります。'
                'ページ内の埋め込みPDFを選択し直してください。'
            ),
        }

    # ファイル名決定
    filename = custom_filename
    if not filename:
        try:
            path = urlparse(source_url).path.rstrip('/').split('/')[-1].split('?')[0]
            if path and '.' in path:
                filename = path
        except Exception:
            pass
    if not filename:
        ext = mimetypes.guess_extension(mt) or '.bin'
        filename = 'urals_content' + ext

    try:
        service = build('drive', 'v3', credentials=creds)

        file_metadata = {'name': filename}
        if folder_id:
            file_metadata['parents'] = [folder_id]

        media = MediaIoBaseUpload(
            io.BytesIO(content_bytes),
            mimetype=mt,
            resumable=len(content_bytes) > 5 * 1024 * 1024  # 5MB以上はresumable
        )

        file = service.files().create(
            body=file_metadata,
            media_body=media,
            fields='id, name, webViewLink'
        ).execute()

        return {
            'ok': True,
            'file_id': file['id'],
            'file_url': file.get('webViewLink', ''),
            'filename': file['name'],
        }

    except Exception as e:
        logging.error("save_blob_to_drive error: %s", e)
        return {'ok': False, 'error': str(e)}


# Google ドキュメント類は，そのままでは取り出せないので PDF にして読む
EXPORTABLE = ('application/vnd.google-apps.document', 'application/vnd.google-apps.spreadsheet',
              'application/vnd.google-apps.presentation', 'application/vnd.google-apps.drawing')


def fetch_drive_file(config, drive_id, known=None):
    """
    Google Drive上のファイルを取得する。
    Args:
        config   : Configオブジェクト
        drive_id : Drive上のファイルID
        known    : 手元の控えの更新時刻．Drive の側と同じなら，中身は取りに行かない
    Returns:
        {'ok': True, 'content': bytes, 'mimetype': str, 'filename': str, 'modified': str}
        {'ok': True, 'same': True}
        {'ok': False, 'error': str}
    """
    if not drive_id:
        return {'ok': False, 'error': 'Drive IDが指定されていません'}
    creds, error = get_credentials(config, READ_SCOPES)
    if error:                                      # 読む許可が無ければ，ウラルスが保存した分だけでも読む
        creds, e2 = get_credentials(config)
        if e2:
            return {'ok': False, 'error': error}

    try:
        service = build('drive', 'v3', credentials=creds, cache_discovery=False)
        meta = service.files().get(fileId=drive_id, fields='id, name, mimeType, modifiedTime').execute()
        mimetype = meta.get('mimeType', 'application/octet-stream')
        filename = meta.get('name', 'file')
        modified = meta.get('modifiedTime') or ''
        if known and known == modified:
            return {'ok': True, 'same': True}

        if mimetype in EXPORTABLE:
            request = service.files().export_media(fileId=drive_id, mimeType='application/pdf')
            mimetype, filename = 'application/pdf', filename + '.pdf'
        elif mimetype.startswith('application/vnd.google-apps.'):
            return {'ok': False, 'error': 'この種類の Google ファイルは，ここでは表示できません．Drive で開いてください'}
        else:
            request = service.files().get_media(fileId=drive_id)

        buf = io.BytesIO()
        downloader = MediaIoBaseDownload(buf, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()
        return {'ok': True, 'content': buf.getvalue(), 'mimetype': mimetype, 'filename': filename, 'modified': modified}

    except Exception as e:
        logging.error("fetch_drive_file error: %s (drive_id=%s)", e, drive_id)
        if getattr(getattr(e, 'resp', None), 'status', None) == 404:
            return {'ok': False, 'error': 'Drive にファイルが見当たりません'}
        return {'ok': False, 'error': str(e)}


def save_slack_to_drive(config, messages, title, channel_id, folder_id=None):
    """
    SlackメッセージをテキストファイルとしてGoogle Driveに保存する
    戻り値: {'ok': True, 'file_id': ..., 'file_url': ..., 'filename': ...}
         or {'ok': False, 'error': ...}
    """
    creds, error = get_credentials(config)
    if error:
        return {'ok': False, 'error': error}

    try:
        # テキスト内容を生成
        lines = []
        lines.append(f"【Slackメッセージアーカイブ】")
        lines.append(f"タイトル: {title}")
        lines.append(f"チャンネル: {channel_id}")
        lines.append(f"取得日時: {__import__('datetime').datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        lines.append("=" * 60)
        lines.append("")

        for msg in messages:
            lines.append(f"[{msg.get('datetime', '')}] @{msg.get('user', '')}")
            if msg.get('is_target'):
                lines.append(">>> ★ 対象メッセージ")
            lines.append(msg.get('text', ''))
            lines.append("")

        content = "\n".join(lines)
        filename = f"{title or 'slack_message'}.txt"

        # Drive APIクライアント構築
        service = build('drive', 'v3', credentials=creds)

        file_metadata = {'name': filename}
        if folder_id:
            file_metadata['parents'] = [folder_id]

        media = MediaIoBaseUpload(
            io.BytesIO(content.encode('utf-8')),
            mimetype='text/plain',
            resumable=False
        )

        file = service.files().create(
            body=file_metadata,
            media_body=media,
            fields='id, name, webViewLink'
        ).execute()

        return {
            'ok': True,
            'file_id': file['id'],
            'file_url': file.get('webViewLink', ''),
            'filename': file['name'],
        }

    except Exception as e:
        logging.error("save_slack_to_drive error: %s", e)
        return {'ok': False, 'error': str(e)}


def get_or_create_folder(config, folder_name='urls'):
    """
    Google Drive上にウラルス用フォルダを取得または作成する
    戻り値: folder_id or None
    """
    creds, error = get_credentials(config)
    if error:
        return None

    try:
        service = build('drive', 'v3', credentials=creds)

        # 既存フォルダを検索
        results = service.files().list(
            q=f"name='{folder_name}' and mimeType='application/vnd.google-apps.folder' and trashed=false",
            fields='files(id, name)', orderBy='createdTime'
        ).execute()

        files = results.get('files', [])
        if files:
            return files[0]['id']

        # フォルダを新規作成
        folder_metadata = {
            'name': folder_name,
            'mimeType': 'application/vnd.google-apps.folder'
        }
        folder = service.files().create(
            body=folder_metadata,
            fields='id'
        ).execute()
        return folder['id']

    except Exception as e:
        logging.error("get_or_create_folder error: %s", e)
        return None
