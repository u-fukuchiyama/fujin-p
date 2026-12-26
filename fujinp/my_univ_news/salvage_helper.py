"""
salvage_helper.py
my_univ_news 用 画像サルベージユーティリティ（第2弾）
記事HTML内の img src / a href の画像・PDFを取得して
いめくら（image_archiver）に登録し、URLを置換する
"""
import io
import logging
import mimetypes
import re
import time
from urllib.parse import urljoin, urlparse

import requests as http_requests
from bs4 import BeautifulSoup

logger = logging.getLogger('salvage_helper')

# サルベージ対象の拡張子
IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.gif', '.webp', '.svg', '.bmp', '.ico'}
DOC_EXTENSIONS   = {'.pdf'}
TARGET_EXTENSIONS = IMAGE_EXTENSIONS | DOC_EXTENSIONS

REQ_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                  'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
}
FETCH_TIMEOUT = 15
FETCH_DELAY   = 0.1  # 画像取得間のウェイト


def is_target_url(url):
    """サルベージ対象URLかどうか判定"""
    if not url or url.startswith('data:') or url.startswith('#'):
        return False
    parsed = urlparse(url)
    ext = parsed.path.lower().rsplit('.', 1)[-1]
    ext = '.' + ext if ext else ''
    return ext in TARGET_EXTENSIONS


def fetch_binary(url):
    """URLからバイナリデータを取得する。失敗時はNoneを返す"""
    try:
        resp = http_requests.get(url, headers=REQ_HEADERS, timeout=FETCH_TIMEOUT, stream=True)
        if resp.status_code != 200:
            logger.warning(f"fetch_binary: HTTP {resp.status_code} - {url}")
            return None, None
        content_type = resp.headers.get('Content-Type', '').split(';')[0].strip()
        if not content_type or content_type == 'application/octet-stream':
            # 拡張子からMIMEタイプを推定
            ext = urlparse(url).path.lower().rsplit('.', 1)[-1]
            content_type = mimetypes.guess_type(f'file.{ext}')[0] or 'application/octet-stream'
        return resp.content, content_type
    except Exception as e:
        logger.warning(f"fetch_binary error ({url}): {e}")
        return None, None


def register_to_imekura(config, file_bytes, filename, mimetype, source_app='my_univ_news'):
    """
    ファイルをいめくら（image_archiver）のDriveフォルダにアップロードして登録する
    戻り値: serve_url (str) or None
    """
    try:
        from fujinp.image_archiver.drive_helper import (
            get_drive_service, get_or_create_folder, upload_file
        )
        from fujinp.image_archiver.routes import generate_label, get_db
        import datetime
        from pytz import timezone
        JST = timezone('Asia/Tokyo')

        # Driveにアップロード
        service, err = get_drive_service(config)
        if err:
            logger.error(f"register_to_imekura: Drive service error: {err}")
            return None

        folder_id, err = get_or_create_folder(service)
        if err:
            logger.error(f"register_to_imekura: folder error: {err}")
            return None

        result = upload_file(config, file_bytes, filename, mimetype, folder_id=folder_id)
        if not result['ok']:
            logger.error(f"register_to_imekura: upload error: {result['error']}")
            return None

        # DBに登録
        label = generate_label()
        now = datetime.datetime.now(JST).replace(tzinfo=None)

        conn = get_db()
        cursor = conn.cursor()
        cursor.execute(
            """INSERT INTO image_archive
               (label, drive_file_id, drive_url, mimetype, original_filename,
                filesize, source_app, created_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
            (label, result['file_id'], result['file_url'], mimetype,
             filename, result['filesize'], source_app, now)
        )
        conn.commit()
        cursor.close()
        conn.close()

        # serve_url を生成
        base_url = getattr(config, 'BASE_URL', 'https://nishida.pythonanywhere.com')
        serve_url = f"{base_url}/image_archiver/f/{label}"
        logger.info(f"register_to_imekura: {filename} → {serve_url}")
        return serve_url

    except Exception as e:
        logger.error(f"register_to_imekura error: {e}")
        return None


def salvage_html(html_content, article_url, config):
    """
    HTML内の img src / a href の画像・PDFをサルベージして
    いめくらのURLに置換した新しいHTMLを返す

    戻り値: (replaced_html, stats)
    stats = {'found': int, 'salvaged': int, 'failed': int, 'skipped': int}
    """
    soup = BeautifulSoup(html_content, 'html5lib')
    stats = {'found': 0, 'salvaged': 0, 'failed': 0, 'skipped': 0}

    # URL → serve_url のキャッシュ（同じURLを重複取得しない）
    url_cache = {}

    def process_url(raw_url):
        """URLを正規化してサルベージ処理を行い、serve_urlを返す"""
        if not raw_url or raw_url.startswith('data:') or raw_url.startswith('#'):
            return None

        # 絶対URLに変換
        abs_url = urljoin(article_url, raw_url)

        if not is_target_url(abs_url):
            return None

        stats['found'] += 1

        # キャッシュ確認
        if abs_url in url_cache:
            if url_cache[abs_url]:
                stats['salvaged'] += 1
            else:
                stats['failed'] += 1
            return url_cache[abs_url]

        # バイナリ取得
        file_bytes, mimetype = fetch_binary(abs_url)
        if file_bytes is None:
            stats['failed'] += 1
            url_cache[abs_url] = None
            return None

        # ファイル名抽出
        filename = urlparse(abs_url).path.split('/')[-1] or 'file'
        if '.' not in filename:
            ext = mimetypes.guess_extension(mimetype) or ''
            filename = filename + ext

        # いめくらに登録
        time.sleep(FETCH_DELAY)
        serve_url = register_to_imekura(config, file_bytes, filename, mimetype)

        if serve_url:
            stats['salvaged'] += 1
            url_cache[abs_url] = serve_url
            return serve_url
        else:
            stats['failed'] += 1
            url_cache[abs_url] = None
            return None

    # ── img src の処理 ──
    for img in soup.find_all('img'):
        src = img.get('src', '')
        new_url = process_url(src)
        if new_url:
            img['src'] = new_url
        # srcset は削除（複雑なので無視）
        if 'srcset' in img.attrs:
            del img['srcset']

    # ── a href の処理（画像・PDF対象） ──
    for a in soup.find_all('a', href=True):
        href = a['href']
        new_url = process_url(href)
        if new_url:
            a['href'] = new_url

    return str(soup), stats


def delete_drive_file(config, drive_file_id):
    """DriveのファイルIDを削除する（上書き用）"""
    try:
        from fujinp.image_archiver.drive_helper import get_drive_service
        service, err = get_drive_service(config)
        if err:
            return False
        service.files().delete(fileId=drive_file_id).execute()
        return True
    except Exception as e:
        logger.warning(f"delete_drive_file error ({drive_file_id}): {e}")
        return False
