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

"""オール：リンクの先を読むための部品（2026-12-31，v1.2）

Claude に渡した文字の中のリンクは，その先の中身まで read_url で読める．決まりは次のとおり．

・開けるのは，実際に Claude に渡した返事の中に出てきたリンクだけ（表 all_links に，見せた人ごとに控える．90日で消える）．
  Claude が URL を自分で組み立てて，ほかの場所を読みに行くことはできない．
・このサイトのページは，接続を許可した人の身元で読む（画面と同じ権限）．書き換えにつながりそうな名前のページと，
  アプリが中身を渡す範囲を別に決めているページ（GUARDED）は開かない．
・Google Drive のファイルとフォルダは，サイトの通行証（config.py の UNIV_DRIVE_* か DRIVE_*．ふぁいんだと同じ）で読む．
・Slack の添付は，Slack_port の Bot で読む（Bot がそのチャンネルにいて，files:read の権限があるとき）．
・ページが JavaScript で後から取り寄せる中身（$.get・fetch の GET）は，同じアプリの /api/ のものだけ，続けて読んで足す．
"""

import hashlib
import html as _html
import json
import logging
import re
import time
from datetime import timedelta
from urllib.parse import unquote, urljoin, urlsplit

import requests

from .core import cursor, now_jst

logger = logging.getLogger(__name__)

KEEP_DAYS = 90
LINKS_PER_REPLY = 3000
URL_MAX = 2000

# 審査の中身を渡すかどうかをアプリの設定で決めているもの：ここにある入口だけを開く
GUARDED = {'/ethics_review': ('/ethics_review/public', '/ethics_review/forms', '/ethics_review/api/public')}
# 開いただけで何かが変わるかもしれないページ（GET でも開かない）
RISKY = re.compile(r'(?:^|[/_-])(?:logout|login|oauth\w*|callback|connect|disconnect|revoke|delete|remove|purge|reset|clear|'
                   r'batch|deadline_batch|sync|refresh|fetch|run|exec|apply|publish|submit|send|post|notify|upload|import|'
                   r'migration|migrate|restore|switch|toggle|return_to_\w+)(?=$|[/_-])', re.I)


class SourceError(Exception):
    pass


# ── 見せたリンクの控え ──

_URL = re.compile(r'https?://[A-Za-z0-9\-._~:/?#\[\]@!$&\'*+,;=%()]+')
_PATH = re.compile(r'(?<![\w/.:\-<])/[A-Za-z_][\w\-]*(?:/[A-Za-z0-9\-._~:@!$&\'*+,;=%]*)*(?:\?[A-Za-z0-9\-._~:/@!$&\'*+,;=%?]*)?', re.A)
_purged = {'at': 0.0}


def _trim(u):
    u = _html.unescape(u).rstrip('.,;:!\'"*')
    while u.endswith((')', ']')) and u.count('(') + u.count('[') < u.count(')') + u.count(']'):
        u = u[:-1].rstrip('.,;:!\'"*')
    return u


def canon(url, host):
    """同じリンクが同じ形になるようにそろえる．このサイトのものはパスにする"""
    u = (url or '').strip().split('#', 1)[0]
    p = urlsplit(u)
    if p.netloc and p.netloc.lower() == host.lower():
        u = (p.path or '/') + ('?' + p.query if p.query else '')
    return u


def links_in(text, host, prefixes):
    """文字の中のリンク．このサイトのパスは，あるアプリの入口（prefixes）で始まるものだけ"""
    out = {}
    for m in _URL.finditer(text):
        out[canon(_trim(m.group()), host)] = 1
    for m in _PATH.finditer(text):
        u = _trim(m.group())
        if '/' + u[1:].split('/', 1)[0].split('?', 1)[0] in prefixes:
            out[canon(u, host)] = 1
    return [u for u in out if len(u) <= URL_MAX][:LINKS_PER_REPLY]


def _key(url):
    return hashlib.sha256(url.encode()).hexdigest()


def remember(uid, text, host, prefixes, source):
    """Claude に渡した文字の中のリンクを控える．失敗しても返事は止めない"""
    try:
        urls = links_in(text or '', host, prefixes)
        if not urls:
            return
        now = now_jst()
        with cursor() as (cur, conn):
            cur.executemany("INSERT INTO all_links (user_id, url_key, url, source, seen_at) VALUES (%s,%s,%s,%s,%s) "
                            "ON DUPLICATE KEY UPDATE seen_at = VALUES(seen_at), source = VALUES(source)",
                            [(uid, _key(u), u, source[:100], now) for u in urls])
            if time.time() - _purged['at'] > 86400:
                cur.execute("DELETE FROM all_links WHERE seen_at < %s", (now - timedelta(days=KEEP_DAYS),))
                _purged['at'] = time.time()
            conn.commit()
    except Exception as e:
        logger.warning('all_portal links: %s', e)


def seen(uid, url, host):
    with cursor() as (cur, conn):
        cur.execute("SELECT source FROM all_links WHERE user_id = %s AND url_key = %s", (uid, _key(canon(url, host))))
        r = cur.fetchone()
    return r['source'] if r else None


def refuse(path):
    """このサイトのページで，開かないものなら理由を返す"""
    path = unquote(path)
    for base, ok in GUARDED.items():
        if (path == base or path.startswith(base + '/')) and not any(path == x or path.startswith(x + '/') for x in ok):
            return 'このページの中身は，アプリの側で渡す範囲を決めています．そのアプリの道具で読んでください'
    if RISKY.search(path):
        return '開くと何かが変わるかもしれないページなので，読みません'
    return ''


# ── Google Drive ──

G = 'application/vnd.google-apps.'
XLSX = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
PPTX = 'application/vnd.openxmlformats-officedocument.presentationml.presentation'
EXPORT = {G + 'document': 'text/markdown', G + 'spreadsheet': XLSX, G + 'presentation': PPTX}
DRIVE_FILE = re.compile(r'https://(?:drive|docs)\.google\.com/(?:a/[^/\s]+/)?(?:file/(?:u/\d+/)?d/|(?:document|spreadsheets|presentation)/(?:u/\d+/)?d/|'
                        r'open\?(?:[^\s#]*&)?id=|uc\?(?:[^\s#]*&)?id=)([\w-]{15,})')
DRIVE_FOLDER = re.compile(r'https://drive\.google\.com/drive/(?:u/\d+/)?(?:folders/|folderview\?id=)([\w-]{15,})')
API = 'https://www.googleapis.com/drive/v3/files'
_tokens = {}


def _conf(name):
    from config import Config
    v = getattr(Config, name, None)
    return v if v and not str(v).startswith('<YOUR_') else None


def _drive_tokens():
    """使える通行証を順に（大学のもの → ウラルスのもの）"""
    found, why = False, ''
    for pre in ('UNIV_DRIVE_', 'DRIVE_'):
        ref = _conf(pre + 'REFRESH_TOKEN')
        cid, sec = _conf(pre + 'CLIENT_ID') or _conf('DRIVE_CLIENT_ID'), _conf(pre + 'CLIENT_SECRET') or _conf('DRIVE_CLIENT_SECRET')
        if not (ref and cid and sec):
            continue
        found = True
        t = _tokens.get(pre)
        if not t or t[1] < time.time() + 60:
            try:
                r = requests.post('https://oauth2.googleapis.com/token', timeout=30, data={
                    'client_id': cid, 'client_secret': sec, 'refresh_token': ref, 'grant_type': 'refresh_token'})
            except requests.RequestException as e:
                why = e.__class__.__name__
                continue
            if r.status_code != 200:
                why = f'{r.status_code}'
                continue
            d = r.json()
            t = _tokens[pre] = (d['access_token'], time.time() + int(d.get('expires_in', 3600)))
        yield t[0]
    if not found:
        raise SourceError('サイトの設定（config.py）に Google Drive の通行証がないので，読めません')
    if why:
        logger.warning('all_portal drive token: %s', why)


def _drive_get(url, token, limit=None, **params):
    try:
        r = requests.get(url, params=dict(params, supportsAllDrives='true'), headers={'Authorization': 'Bearer ' + token},
                         timeout=120, stream=limit is not None)
        if limit is None or r.status_code != 200:
            return r, None
        b = bytearray()
        for c in r.iter_content(262144):
            b += c
            if len(b) > limit:
                raise SourceError('大きすぎます')
        return r, bytes(b)
    except requests.RequestException as e:
        raise SourceError(f'Drive につながりません（{e.__class__.__name__}）') from None


def drive_file(fid, limit, as_pdf=False):
    """(名前, 種類, 中身)"""
    code = None
    for token in _drive_tokens():
        r, _ = _drive_get(f'{API}/{fid}', token, fields='id,name,mimeType,size,shortcutDetails')
        code = r.status_code
        if code != 200:
            continue
        m = r.json()
        if m['mimeType'] == G + 'shortcut' and (m.get('shortcutDetails') or {}).get('targetId'):
            fid = m['shortcutDetails']['targetId']
            r, _ = _drive_get(f'{API}/{fid}', token, fields='id,name,mimeType,size')
            code = r.status_code
            if code != 200:
                continue
            m = r.json()
        mime = m['mimeType']
        if mime == G + 'folder':
            return m['name'], 'folder', _folder_text(fid, token, m['name'])
        if int(m.get('size') or 0) > limit:
            raise SourceError(f'大きすぎます（{int(m["size"]) >> 20} MB．{limit >> 20} MB まで読めます）')
        if mime.startswith(G):
            out = 'application/pdf' if as_pdf else EXPORT.get(mime)
            if not out:
                raise SourceError('この種類の Google ファイルは読めません')
            r, b = _drive_get(f'{API}/{fid}/export', token, limit, mimeType=out)
            mime = out
        else:
            r, b = _drive_get(f'{API}/{fid}', token, limit, alt='media')
        if r.status_code != 200:
            raise SourceError(f'原本を取り寄せられません（Drive {r.status_code}）')
        return m['name'], mime, b
    if code in (403, 404):
        raise SourceError('Drive にファイルが無いか，サイトの通行証のアカウントに見る権限がありません')
    raise SourceError(f'Drive から読めませんでした（{code or "通行証が使えません"}）')


def _folder_text(fid, token, name):
    rows, pt = [], None
    while len(rows) < 1000:
        r, _ = _drive_get(API, token, q=f"'{fid}' in parents and trashed = false", pageSize=200, orderBy='folder,name',
                          fields='nextPageToken,files(id,name,mimeType,modifiedTime,size)', includeItemsFromAllDrives='true',
                          **({'pageToken': pt} if pt else {}))
        if r.status_code != 200:
            raise SourceError(f'フォルダの一覧を取れません（Drive {r.status_code}）')
        d = r.json()
        rows += d.get('files') or []
        pt = d.get('nextPageToken')
        if not pt:
            break
    out = [f'# Drive のフォルダ「{name}」（{len(rows)} 件）', '']
    for f in rows:
        d = f['mimeType'] == G + 'folder'
        out.append(f"- {'📁' if d else '📄'} {f['name']}（{(f.get('modifiedTime') or '')[:10]}）"
                   + (f"https://drive.google.com/drive/folders/{f['id']}" if d else f"https://drive.google.com/file/d/{f['id']}/view"))
    return '\n'.join(out)


# ── Slack の添付 ──

SLACK_LINK = re.compile(r'https://[\w-]+(?:\.enterprise)?\.slack\.com/files/[UWB]\w+/(F\w+)(?:/([^?#\s]*))?')
_reg = {'ok': False}


def slack_file(url, limit):
    """(名前, 種類, 中身)．リンク（permalink）から実体の URL を組み立て，Slack_port の Bot で読む"""
    try:
        from ..slack_port import api as port
        port.fetch_file
    except (ImportError, AttributeError):
        raise SourceError('Slack の添付を読む口（Slack_port）が，このサイトにありません') from None
    bots = [b for b in port.bots() if b.get('ok')]
    if not bots:
        raise SourceError('Slack を読める Bot がありません')
    if not _reg['ok']:
        _reg['ok'] = bool(port.register('all_portal', 'オール', bot=bots[0]['key']).get('ok', True))
    m = SLACK_LINK.match(url)
    why = ''
    for b in bots:
        src = url if not m else f"https://files.slack.com/files-pri/{b.get('team_id')}-{m.group(1)}/{m.group(2) or 'file'}"
        if m and not b.get('team_id'):
            continue
        r = port.fetch_file('all_portal', src, bot=b['key'], max_bytes=limit)
        if not r.get('ok'):
            why = r.get('error') or ''
            if r.get('retry_after'):
                raise SourceError(f"Slack の回数制限です．{r['retry_after']} 秒ほど待ってからやり直してください")
            continue
        name, ct = unquote((urlsplit(src).path.rsplit('/', 1)[-1])), (r.get('content_type') or '').lower()
        if 'html' in ct and not name.lower().endswith(('.html', '.htm')):
            why = 'Bot にこのファイルを読む権限がありません（そのチャンネルに Bot がいて，files:read の権限があるかを確かめてください）'
            continue
        return name, ct, r['data']
    raise SourceError(f'Slack の添付を読めませんでした（{why or "Bot が見つかりません"}）')


def is_slack(url):
    return bool(SLACK_LINK.match(url)) or urlsplit(url).netloc.lower() in ('files.slack.com', 'slack-files.com')


# ── 後から取り寄せる中身 ──

WAITING = re.compile(r'読み込み中|読込中|ボタンを押してください|Loading', re.I)
_LIT = r"""'[^'\n]*'|"[^"\n]*"|`[^`$\n]*`"""


def late_calls(html, page_url):
    """ページの JavaScript が最初に GET で取り寄せる URL を，読み取れるものだけ返す（同じアプリの /api/ のもの）"""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, 'html.parser')
    js = '\n'.join(s.get_text() for s in soup.find_all('script') if not s.get('src'))
    names = {m.group(1): m.group(2)[1:-1] for m in re.finditer(r'(?:const|let|var)\s+(\w+)\s*=\s*(' + _LIT + r')\s*;', js)}
    boxes = {m.group(1): m.group(2) for m in re.finditer(
        r"""(?:const|let|var)\s+(\w+)\s*=\s*(?:\$\(\s*['"]#([\w-]+)['"]\s*\)\.val\(\)|document\.getElementById\(\s*['"][\w-]+['"]\s*\)\.value)""", js) if m.group(2)}
    boxes.update({m.group(1): m.group(2) for m in re.finditer(
        r"""(?:const|let|var)\s+(\w+)\s*=\s*document\.getElementById\(\s*['"]([\w-]+)['"]\s*\)\.value""", js)})

    def value(var):
        el = soup.find(id=boxes.get(var) or '\0')
        if el is None:
            return None
        if el.name == 'select':
            o = el.find('option', selected=True) or el.find('option')
            return (o.get('value') if o and o.get('value') is not None else o.get_text(strip=True)) if o else None
        return el.get('value')

    app = '/' + urlsplit(page_url).path.strip('/').split('/', 1)[0] + '/'
    out = []
    for m in re.finditer(r'(?:\$\.(?:get|getJSON)|\bfetch)\(\s*((?:\w+\s*\+\s*)?(?:' + _LIT + r'))\s*([,)])([^;]{0,200})', js):
        if 'fetch(' in m.group(0)[:8] and re.search(r'method\s*:', m.group(3)):
            continue
        parts = [x.strip() for x in m.group(1).split('+')] if not m.group(1)[0] in '\'"`' else [m.group(1)]
        if len(parts) == 2 and parts[0] not in names:
            continue
        u = (names[parts[0]] if len(parts) == 2 else '') + parts[-1][1:-1]
        u = urljoin(page_url, u)
        p = urlsplit(u)
        if p.netloc != urlsplit(page_url).netloc or not p.path.startswith(app) or '/api/' not in p.path or refuse(p.path):
            continue
        q = [p.query] if p.query else []
        o = re.match(r'\s*\{([^{}]*)\}', m.group(3)) if m.group(2) == ',' else None
        for k, v in re.findall(r'(\w+)\s*:\s*(\w+)', o.group(1)) if o else []:
            x = value(v)
            if x:
                q.append(f'{k}={x}')
        t = p.path + ('?' + '&'.join(q) if q else '')
        if t not in out:
            out.append(t)
    return out[:3]


def json_text(data):
    """JSON を読みやすい文字に（長い1行の中身は落とさない）"""
    try:
        v = json.loads(data)
    except ValueError:
        return None
    return json.dumps(v, ensure_ascii=False, indent=1)


def late_links(html, page_url, data):
    """JavaScript が中身から組み立てるリンク（href="/app/case/${c.id}" の形）を，取り寄せた中身から作る"""
    try:
        v = json.loads(data)
    except ValueError:
        return []
    pats = list(dict.fromkeys(re.findall(r'href=\\?["\'](/[^"\'$\\]*)\$\{\s*\w+\.(\w+)\s*\}\\?["\']', html)))[:4]
    if not pats:
        return []
    rows, stack = [], [v]
    while stack and len(rows) < 1000:
        x = stack.pop(0)
        if isinstance(x, list):
            stack += x
        elif isinstance(x, dict):
            rows.append(x)
            stack += [y for y in x.values() if isinstance(y, (list, dict))]
    out = []
    for base, key in pats:
        if refuse(base):
            continue
        for x in rows:
            if isinstance(x.get(key), (int, str)) and re.fullmatch(r'[\w-]{1,60}', str(x[key])):
                name = next((str(x[k]) for k in ('title', 'name', 'case_display_id', 'subject') if x.get(k)), str(x[key]))
                out.append(f'- {name[:80]}（{base}{x[key]}）')
    return list(dict.fromkeys(out))[:500]
