"""
urls.drive_sync - Drive の「urls」フォルダを見て回り，索引と突き合わせる（v1.4）

Drive の側で自由に置いたファイルに，あとからウラルスの短縮URLを付けるための部品．
Drive には何も書かない．索引への登録は，画面で人が認めたものだけを routes.py が行う．

  scan(config)            → (フォルダの情報, ファイルの一覧, 数えるだけのもの)
  check(config, ids)      → {ID: 'ok' / 'trashed' / 'gone' / 'unknown'}
  drive_id_of(url)        → Drive・ドキュメントの URL からファイルの ID
"""
import datetime
import re
import time

from googleapiclient.errors import HttpError

from .drive_helper import READ_SCOPES, drive_service, get_or_create_folder

FOLDER = 'application/vnd.google-apps.folder'
SHORTCUT = 'application/vnd.google-apps.shortcut'
MAX_FILES = 100000
MAX_SECONDS = 240                                     # サーバの制限時間（約300秒）の手前で止める


def drive_id_of(url):
    m = re.search(r'/d/([A-Za-z0-9_-]{10,})', url or '') or re.search(r'[?&]id=([A-Za-z0-9_-]{10,})', url or '')
    return m.group(1) if m else None


def to_jst(iso):
    """Drive の時刻（UTC）→ 日本時間の datetime"""
    try:
        t = datetime.datetime.fromisoformat(str(iso).replace('Z', '+00:00'))
        return t.astimezone(datetime.timezone(datetime.timedelta(hours=9))).replace(tzinfo=None, microsecond=0)
    except ValueError:
        return None


def scan(config):
    sv = drive_service(config, READ_SCOPES)               # 許可が切れていれば，ここで理由が出る
    root = get_or_create_folder(config, 'urls')
    if not root:
        raise RuntimeError('Drive の「urls」フォルダを開けませんでした')
    files, other, seen, t0 = [], {'folders': 0, 'shortcuts': 0}, {root}, time.monotonic()
    level = {root: ''}                                    # フォルダの ID → urls からの道筋
    while level:
        nxt, ids = {}, list(level)
        for i in range(0, len(ids), 25):                  # 親をまとめて問い合わせて，回数を減らす
            q = '(' + ' or '.join(f"'{p}' in parents" for p in ids[i:i + 25]) + ') and trashed=false'
            token = None
            while True:
                r = sv.files().list(q=q, pageSize=1000, pageToken=token, spaces='drive',
                                    fields='nextPageToken, files(id,name,mimeType,createdTime,modifiedTime,webViewLink,parents)'
                                    ).execute(num_retries=3)
                for f in r.get('files', []):
                    parent = next((p for p in f.get('parents') or [] if p in level), None)
                    if parent is None or f['id'] in seen:
                        continue
                    seen.add(f['id'])
                    if f['mimeType'] == FOLDER:
                        other['folders'] += 1
                        # 名前の中の / は，道筋の区切りと紛れないように全角にする
                        nxt[f['id']] = (level[parent] + '/' + (f['name'].replace('/', '／') or '（無題）')).lstrip('/')
                    elif f['mimeType'] == SHORTCUT:
                        other['shortcuts'] += 1
                    else:
                        files.append({'id': f['id'], 'name': f['name'], 'mime': f['mimeType'], 'folder': level[parent],
                                      'link': f.get('webViewLink') or f'https://drive.google.com/file/d/{f["id"]}/view',
                                      'created': to_jst(f.get('createdTime')), 'modified': to_jst(f.get('modifiedTime'))})
                if len(files) > MAX_FILES:
                    raise RuntimeError(f'ファイルが {MAX_FILES:,} 件を超えたので，止めました')
                if time.monotonic() - t0 > MAX_SECONDS:
                    raise RuntimeError(f'時間がかかりすぎるので止めました（{len(files):,} 件まで見たところ）')
                token = r.get('nextPageToken')
                if not token:
                    break
        level = nxt
    files.sort(key=lambda f: (f['folder'], f['name']))
    return root, files, other


def check(config, ids):
    """urls フォルダの中に見えなかったファイルが，まだ Drive にあるかを1件ずつ確かめる"""
    out, ids = {}, list(dict.fromkeys(ids))
    sv = drive_service(config, READ_SCOPES)

    def got(rid, resp, err):
        if err is None:
            out[rid] = 'trashed' if resp.get('trashed') else 'ok'
        else:
            out[rid] = 'gone' if isinstance(err, HttpError) and err.resp.status == 404 else 'unknown'
    for i in range(0, len(ids), 50):
        b = sv.new_batch_http_request(callback=got)
        for d in ids[i:i + 50]:
            b.add(sv.files().get(fileId=d, fields='id,trashed'), request_id=d)
        b.execute()
    return out
