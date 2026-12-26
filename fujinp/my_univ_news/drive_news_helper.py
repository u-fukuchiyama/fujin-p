"""
drive_news_helper.py
my_univ_news 用 Google Drive アップロードユーティリティ
記事HTMLをGoogle Driveの my_univ_news_archive フォルダに保存する
"""
import io
import logging

from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload

logger = logging.getLogger('drive_news_helper')

DRIVE_FOLDER_NAME = 'my_univ_news_archive_fujinpshowcase'
DRIVE_SCOPE = 'https://www.googleapis.com/auth/drive.file'


def get_drive_credentials(config):
    """リフレッシュトークンからDrive認証情報を取得"""
    if not getattr(config, 'DRIVE_REFRESH_TOKEN', None):
        return None, 'Drive認証が完了していません'
    try:
        creds = Credentials(
            token=None,
            refresh_token=config.DRIVE_REFRESH_TOKEN,
            token_uri='https://oauth2.googleapis.com/token',
            client_id=config.DRIVE_CLIENT_ID,
            client_secret=config.DRIVE_CLIENT_SECRET,
            scopes=[DRIVE_SCOPE]
        )
        creds.refresh(Request())
        return creds, None
    except Exception as e:
        logger.error("Drive credentials error: %s", e)
        return None, f'Drive認証エラー: {str(e)}'


def get_or_create_news_folder(service):
    """my_univ_news_archive フォルダを取得または作成してIDを返す"""
    try:
        results = service.files().list(
            q=f"name='{DRIVE_FOLDER_NAME}' and mimeType='application/vnd.google-apps.folder' and trashed=false",
            fields='files(id, name)'
        ).execute()
        files = results.get('files', [])
        if files:
            return files[0]['id']
        folder = service.files().create(
            body={
                'name': DRIVE_FOLDER_NAME,
                'mimeType': 'application/vnd.google-apps.folder'
            },
            fields='id'
        ).execute()
        logger.info(f"フォルダ作成: {DRIVE_FOLDER_NAME} (id={folder['id']})")
        return folder['id']
    except Exception as e:
        logger.error("get_or_create_news_folder error: %s", e)
        return None


def upload_html_to_drive(config, news_id, title, html_content, folder_id=None):
    """
    記事HTMLをGoogle Driveにアップロードする
    戻り値: {'ok': True, 'file_url': ..., 'file_id': ...}
         or {'ok': False, 'error': ...}
    """
    creds, error = get_drive_credentials(config)
    if error:
        return {'ok': False, 'error': error}

    try:
        service = build('drive', 'v3', credentials=creds)

        if not folder_id:
            folder_id = get_or_create_news_folder(service)
        if not folder_id:
            return {'ok': False, 'error': 'フォルダの取得に失敗しました'}

        # ファイル名: news_id_タイトル先頭20文字.html
        safe_title = ''.join(c for c in (title or '')[:20]
                             if c.isalnum() or c in '　ぁ-ん\u30A0-\u30FF\u4E00-\u9FFF')
        filename = f"{news_id}.html"

        file_metadata = {
            'name': filename,
            'parents': [folder_id],
        }
        media = MediaIoBaseUpload(
            io.BytesIO(html_content.encode('utf-8')),
            mimetype='text/html',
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
        logger.error("upload_html_to_drive error: %s", e)
        return {'ok': False, 'error': str(e)}
