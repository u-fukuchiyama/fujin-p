"""
urls.pinapi - コレクターの口（v1.6，v1.7 で差分更新の口，v1.8 で原本そのものを渡す口を追加）

ぱお（personal_activity_organizer）などが，このアプリをコレクターとして見つけるための口．
pins() は索引の1行を1ピンとして渡す．データベースだけを読み，Drive とは通信しない．
body() は，人が求めたときに1件だけ，本文を Markdown の文字にして渡す．

refresh() は，ぱおの「一括更新」から呼ばれ，索引を Drive の「urls」フォルダの今の姿に合わせる．Drive には何も書かない．

  COLLECTOR   名乗り
  pins()   →  (候補, 全部を見たか, メッセージ)
  body(key) → {'title', 'body_md', 'source_at', 'tags', 'trashed'}（読めないときは例外）
  refresh(None) → state を渡して done になるまで繰り返す．{'done', 'state', 'wait', 'message', 'warn'}

ピンの決まり（何度取り出しても同じ形になる）
  key         urls:<番号>
  folder      Drive での置き場所
  source_ref  ウラルスの詳細画面の相対 URL
  source_at   Drive での更新日時（同期で分かったもの．無ければ登録した日時）
  pin_at      取得日時
権限はここでは確かめない．呼び出す側のアプリが確かめること．
"""
import re

from flask import session, url_for

from config import Config

from . import body_text
from .routes import _ensure_schema, _query, refresh_index

COLLECTOR = {
    'name': 'ウラルス（Driveのファイルとリンク）',
    'description': 'ウラルスの索引にある Drive のファイルとリンクの，題名・フォルダ・日時を1件1ピンにする．本文は1件ずつ取り寄せる',
    'source_desc': 'ウラルスの索引',
}


def _s(d):
    return d.strftime('%Y-%m-%d %H:%M') if d else None


def pins():
    _ensure_schema()
    rows = _query("SELECT id, title, tags, drive_folder, captured_at, created_at, drive_modified_at FROM urls_index "
                  "WHERE drive_missing_at IS NULL ORDER BY id")     # Drive から消えたものは渡さない（ぱおで「見当たらない」になる）
    if not rows:
        raise RuntimeError('ウラルスの索引にまだ何もありません．先にウラルスで「🔄 Driveと同期」などから登録してください')
    out = [{'key': f"urls:{r['id']}", 'title': r['title'] or '（タイトルなし）', 'body_md': None,
            'folder': r['drive_folder'] or None, 'tags': r['tags'], 'source_ref': f"/urls/item/{r['id']}",
            'source_at': _s(r['drive_modified_at'] or r['created_at']), 'pin_at': _s(r['captured_at'] or r['created_at'])} for r in rows]
    return out, True, f'ウラルスの索引から {len(out):,} 件を読みました'


def refresh(state=None):
    if state is None:                             # 先に「見ています」と出してもらう．見るのは次の呼び出し
        return {'done': False, 'state': 'scan', 'wait': 0, 'warn': False, 'message': 'Drive の「urls」フォルダを見ています（多いときは数分かかります）'}
    _ensure_schema()
    try:
        r = refresh_index(session.get('user_id'))
    except RuntimeError as e:
        if re.search('許可|認証|連携|未設定', str(e)):
            e.final = True                        # やり直しても同じ（ぱおが見る）
        raise
    gone = sum('確かめ' not in w['why'] for w in r['warn'])
    unknown = len(r['warn']) - gone
    msg = f"Drive の差分：新規 {len(r['made']):,}・中身の更新 {r['updated']:,}・フォルダの移動 {r['moved']:,}"
    for n, t in ((gone, 'Drive に無いもの'), (unknown, '確かめられなかったもの'), (r['held'], '登録しないと決めてあるもの')):
        msg += f'・{t} {n:,}' if n else ''
    return {'done': True, 'state': state, 'wait': 0, 'message': msg, 'warn': bool(unknown)}


def body(key):
    m = re.fullmatch(r'urls:(\d+)', str(key))
    item = m and next(iter(_query("SELECT * FROM urls_index WHERE id=%s", (int(m.group(1)),))), None)
    if not item:
        raise RuntimeError('ウラルスの索引に見当たりません（削除されたようです）')
    text, when, trashed = body_text.read(Config, item, url_for('urls.raw', item_id=item['id']))
    if not text:
        text = '（この種類のファイルからは，文字を取り出せませんでした．画像だけの PDF，動画，古い形式の Office 文書などです）'
    head = f"[📎 原本を開く]({url_for('urls.drive_redirect', item_id=item['id'])})" if item['drive_path'] else \
        f"元のページ：<{item['url']}>" if re.match(r'https?://[^\s<>]+$', item['url'] or '') else ''
    memo = body_text.esc(item['memo'] or '').strip()
    return {'title': item['title'] or '（タイトルなし）',
            'body_md': '\n\n'.join(t for t in (head, memo and '\n'.join('> ' + x for x in memo.split('\n')), text) if t),
            'files': [{'ref': 'original', 'name': f"{item['title'] or '原本'}（原本）", 'mime': '', 'size': None}] if item['drive_path'] else [],
            'source_at': _s(when), 'tags': [t.strip() for t in re.split(r'[,，、]', item['tags'] or '') if t.strip()], 'trashed': trashed}


def file(key, ref, as_pdf=False):
    """原本そのもの：{'name', 'mime', 'data'}（v1.8）．Google の文書は，文字を読むための形か，as_pdf なら PDF に書き出す"""
    m = re.fullmatch(r'urls:(\d+)', str(key))
    item = m and next(iter(_query("SELECT drive_path FROM urls_index WHERE id=%s", (int(m.group(1)),))), None)
    did = item and item['drive_path'] and body_text.drive_id_of(item['drive_path'])
    if not did:
        raise RuntimeError('Drive の原本がありません')
    return drive(did, as_pdf)


def drive(drive_id, as_pdf=False):
    """Drive のファイルを ID で読む（v1.8）．ウラルスの索引に無いものも，つないだ人の Drive で見えれば読める．読むだけ"""
    return body_text.fetch_file(Config, drive_id, as_pdf)
