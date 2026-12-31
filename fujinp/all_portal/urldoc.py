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

"""オール：URL 文書（URL を与えると HTML が返ってくる文書）

URL 文書は本文を持たず，URL を持つ．読むたびにその URL をたたいて HTML を受け取り，テキストにして渡す．
相手がためてある HTML を返すだけでも，その場で HTML を作って返すのでも，オールから見れば同じである．

・このサイトの中の URL（/ で始まるパス，またはこのサイトのホスト名の URL）は，同じ Flask アプリを内部で呼ぶ．
  呼ぶときの身元は読む人（Web はその人のセッション，Claude は接続を許可した人）なので，相手のアプリの権限がそのまま効く．
・ほかのサイトの URL は HTTP で取りに行く（ログインはしない．内部ネットワークのアドレスは断る）．
・URL の # 以降はその id の要素だけを抜き出す指定として使う（例 /mid_term_progress/view?years=2025#plan-2-12）．
・取ったテキストは all_items.body に「写し」として置く．写しはアクトの人が保存・読み直しをしたときだけ更新し，
  検索と，その場で取れなかったときの代わりに使う．
・PDF・画像・Office 文書は filetext.py が文字か画像にする．Google Drive のファイルと Slack の添付は，admin が読むときだけ
  サイトの通行証・Bot で取り寄せる（sources.py．2026-12-31，v1.2）．
"""

import ipaddress
import logging
import re
import socket
import time
from urllib.parse import unquote, urljoin, urlsplit

import requests
from flask import current_app, request, session

from . import filetext, sources

logger = logging.getLogger(__name__)

MAX_BYTES = 60 * 1024 * 1024        # PDF の年報なども読めるように
KEEP = 600                          # 秒．ファイルの続きを読むときに取り直さないための控え（メモリの中だけ）
_kept = {}                          # {(URL, 利用者, PDF か): (時刻, 結果)}
TIMEOUT = 30
MAX_REDIRECTS = 3
SELF_PREFIX = '/all_portal'          # オール自身は呼ばない（呼び出しの輪を作らない）
DROP_TAGS = ('script', 'style', 'noscript', 'template', 'svg', 'canvas', 'iframe', 'button', 'form', 'input',
             'select', 'textarea')


class FetchError(Exception):
    pass


# ── URL の区分 ──

def normalize(url):
    """登録できる URL か確かめて整える．/ で始まるパスか http(s) の URL"""
    u = (url or '').strip()
    if not u:
        raise ValueError('URL を書いてください')
    if u.startswith('/') and not u.startswith('//'):
        return u
    if u.startswith(('http://', 'https://')):
        return u
    raise ValueError('URL は / で始まるこのサイトのパスか，http:// または https:// で始めてください')


def is_internal(url, host=None):
    if url.startswith('/') and not url.startswith('//'):
        return True
    host = host or (request.host if request else '')
    return bool(host) and urlsplit(url).netloc.lower() == host.lower()


def split_fragment(url):
    if '#' in url:
        u, frag = url.split('#', 1)
        return u, frag.strip()
    return url, ''


def public_link(url):
    """人が開くためのリンク（このサイトのパスはそのまま）"""
    return url


# ── 取りに行く ──

def _session_for(who):
    """内部呼び出しのセッション．Web は今のセッションの写し，Claude は users から作る"""
    if who.via == 'web':
        return {k: v for k, v in session.items() if not k.endswith('csrf_token')}
    if not who.uid:
        return {}
    from .core import user_info
    u = user_info(who.uid)
    return {'user_id': who.uid, 'user_category': u['category'], 'user_name': u['name'],
            'full_name': u['name'], 'email': u['email'], 'logged_in': True}


def _dispatch(app, target, host, sess):
    """同じアプリの中でそのパスを処理させて応答を返す．
    クッキーは使わず，内部のリクエストのセッションに身元を直接入れる（ドメインやクッキーの設定に左右されない）"""
    with app.test_request_context(target, base_url='https://' + host,
                                  headers={'X-FUJINP-Internal': 'all_portal'}) as ctx:
        if sess:
            ctx.session.update(sess)
        resp = app.full_dispatch_request()
        resp.direct_passthrough = False
        return resp


def fetch_internal(path, who, guard=False):
    """同じアプリを内部で呼んで返す．guard なら，開くと何かが変わりそうなページを断る"""
    app = current_app._get_current_object()
    host = request.host if request else 'localhost'
    sess = _session_for(who)
    url = path
    for _ in range(MAX_REDIRECTS + 1):
        parts = urlsplit(url)
        if parts.netloc and parts.netloc.lower() != host.lower():
            return fetch_external(url)
        target = parts.path + ('?' + parts.query if parts.query else '')
        if target.startswith(SELF_PREFIX):
            raise FetchError('オール自身の URL は URL 文書にできません')
        if who.via == 'mcp' and (guard or parts.path.startswith(tuple(sources.GUARDED))):
            why = sources.refuse(parts.path)
            if why:
                raise FetchError(why)
        r = _dispatch(app, target, host, sess)
        if r.status_code in (301, 302, 303, 307, 308):
            loc = r.headers.get('Location') or ''
            if '/login' in loc:
                raise FetchError('この URL を読む権限がありません（ログイン画面へ転送されました）')
            url = urljoin('https://' + host + target, loc)
            continue
        if r.status_code != 200:
            raise FetchError(f'この URL は読めませんでした（{r.status_code}）')
        ctype = r.headers.get('Content-Type', '')
        data = r.get_data()
        if len(data) > MAX_BYTES:
            raise FetchError('大きすぎます')
        return data, ctype, r.mimetype_params.get('charset'), 'https://' + host + target
    raise FetchError('転送が多すぎます')


def _public_host(host):
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    return bool(infos)


def _http():
    """カーネルの safe_fetch があればその Session（接続相手の IP を確かめる），なければ requests"""
    try:
        from safe_fetch import session
        return session()
    except ImportError:
        return requests


def fetch_external(url):
    """ほかのサイトを HTTP で取りに行く（ログインなし）"""
    for _ in range(MAX_REDIRECTS + 1):
        parts = urlsplit(url)
        if parts.scheme not in ('http', 'https') or not parts.hostname:
            raise FetchError('http か https の URL だけを読めます')
        if not _public_host(parts.hostname):
            raise FetchError('内部ネットワークのアドレスは読めません')
        try:
            # 接続した相手の IP も確かめる（名前解決のすり替え対策．R-11，2026-10-26）
            r = _http().get(url, timeout=TIMEOUT, stream=True, allow_redirects=False,
                            headers={'User-Agent': 'FUJIN-P all_portal'})
        except requests.RequestException as e:
            raise FetchError(f'取りに行けませんでした（{e.__class__.__name__}）')
        except Exception as e:   # safe_fetch.FetchBlocked（接続の瞬間に内部アドレスと分かった）
            if e.__class__.__name__ == 'FetchBlocked':
                raise FetchError('内部ネットワークのアドレスは読めません')
            raise
        if r.is_redirect:
            url = urljoin(url, r.headers.get('Location') or '')
            r.close()
            if (urlsplit(url).hostname or '') in ('accounts.google.com', 'login.microsoftonline.com'):
                raise FetchError('ログインの要るページなので，読めません')
            continue
        if r.status_code != 200:
            raise FetchError(f'この URL は読めませんでした（{r.status_code}）')
        ctype = r.headers.get('Content-Type', '')
        chunks, total = [], 0
        for ch in r.iter_content(65536):
            total += len(ch)
            if total > MAX_BYTES:
                raise FetchError('大きすぎます')
            chunks.append(ch)
        cs = requests.utils.get_encoding_from_headers(r.headers) if 'charset' in ctype.lower() else None
        return b''.join(chunks), ctype, cs, url
    raise FetchError('転送が多すぎます')


def fetch_raw(url, who, guard=False, as_pdf=False):
    """(データ, Content-Type, 文字コード, 最後の URL, ファイル名)．ファイルは少しのあいだ控える"""
    base, _ = split_fragment(url)
    key, now = (base, who.uid, as_pdf), time.time()
    for k in [k for k, v in list(_kept.items()) if now - v[0] > KEEP]:
        _kept.pop(k, None)
    if key in _kept:
        return _kept[key][1]
    out = None
    try:
        if who.admin and sources.is_slack(base):
            name, mime, data = sources.slack_file(base, MAX_BYTES)
            out = data, mime, None, base, name
        elif who.admin and (sources.DRIVE_FILE.match(base) or sources.DRIVE_FOLDER.match(base)):
            fid = (sources.DRIVE_FILE.match(base) or sources.DRIVE_FOLDER.match(base)).group(1)
            name, mime, data = sources.drive_file(fid, MAX_BYTES, as_pdf)
            out = data, mime, None, base, name
    except sources.SourceError as e:
        raise FetchError(str(e)) from None
    if out is None:
        r = fetch_internal(base, who, guard) if is_internal(base) else fetch_external(base)
        out = r + (unquote(urlsplit(r[3]).path.rstrip('/').rsplit('/', 1)[-1]),)
    if out[1] != 'folder' and _kind(out[0], out[1], out[3]) == 'file':
        while len(_kept) >= 2:
            _kept.pop(min(_kept, key=lambda k: _kept[k][0]), None)
        _kept[key] = (now, out)
    return out


def _decode(data, charset):
    if charset:
        return data.decode(charset, errors='replace')
    head = data[:4096].decode('ascii', errors='ignore')
    m = re.search(r'charset=["\']?([A-Za-z0-9_-]+)', head)
    try:
        return data.decode(m.group(1) if m else 'utf-8', errors='replace')
    except LookupError:
        return data.decode('utf-8', errors='replace')


def _kind(data, ctype, url):
    c = (ctype or '').split(';')[0].strip().lower()
    if c == 'folder':
        return 'text'
    if isinstance(data, bytes) and data[:5] in (b'%PDF-', b'{\\rtf'):
        return 'file'
    if c == 'text/html' or c == 'application/xhtml+xml':
        return 'html'
    if not c or c == 'application/octet-stream':
        head = data[:600].lstrip().lower()
        return 'html' if head.startswith((b'<!doctype html', b'<html')) else 'file'
    if c == 'application/json':
        return 'json'
    if c.startswith('text/') and not urlsplit(url).path.lower().endswith('.csv') and c not in ('text/csv', 'text/markdown'):
        return 'text'
    return 'file'


def fetch_html(url, who):
    """HTML を (文字列, 最後の URL) で返す．HTML でなければ FetchError"""
    data, ctype, cs, final, _ = fetch_raw(url, who)
    if _kind(data, ctype, final) != 'html':
        raise FetchError(f'HTML ではありません（{ctype or "形式不明"}）')
    return _decode(data, cs), final


def extract_links(html, base_url, fragment=''):
    """ページの中のリンクを [{'title', 'url'}] で返す（重複・ページ内リンク・javascript などは除く）"""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html or '', 'html.parser')
    root = soup.find(id=fragment) if fragment else soup
    root = root or soup
    for t in root.find_all(['script', 'style', 'noscript', 'template']):
        t.decompose()
    out, seen = [], set()
    base_noflag = base_url.split('#', 1)[0]
    for a in root.find_all('a', href=True):
        href = a['href'].strip()
        if not href or href.startswith(('#', 'javascript:', 'mailto:', 'tel:', 'data:')):
            continue
        u = urljoin(base_url, href)
        if not u.startswith(('http://', 'https://')):
            continue
        key = u.split('#', 1)[0]
        if key == base_noflag or key in seen:
            continue
        seen.add(key)
        title = re.sub(r'\s+', ' ', a.get_text(' ', strip=True)) or a.get('title') or ''
        if not title:
            img = a.find('img', alt=True)
            title = img['alt'].strip() if img else ''
        out.append({'title': title[:300] or u.rsplit('/', 1)[-1] or u, 'url': u})
    return out


# ── HTML をテキストに ──

def _table(t):
    """表を行の並びに．縦に結合された欄は，下の行にも同じ中身を置いて列をそろえる（長い中身は 〃）"""
    rows, down = [], {}                            # down：{列: (残りの行数, 中身)}
    for tr in t.find_all('tr'):
        cells, col = [], 0

        def fill():
            nonlocal col
            while col in down:
                n, x = down[col]
                cells.append(x if len(x) <= 40 else '〃')
                if n > 1:
                    down[col] = (n - 1, x)
                else:
                    del down[col]
                col += 1
        for c in tr.find_all(['th', 'td'], recursive=False):
            fill()
            x = _cell(c)
            span = {k: int(c.get(k)) if str(c.get(k) or '').isdigit() else 1 for k in ('rowspan', 'colspan')}
            for i in range(min(max(span['colspan'], 1), 60)):
                cells.append(x if i == 0 else '')
                if 1 < span['rowspan'] <= 1000:
                    down[col] = (span['rowspan'] - 1, x if i == 0 else '')
                col += 1
        fill()
        while cells and not cells[-1]:
            cells.pop()
        if cells:
            rows.append('| ' + ' | '.join(cells) + ' |')
    return rows


def _cell(el):
    return re.sub(r'\s+', ' ', el.get_text(' ', strip=True))


def _same_site_path(href, page_url):
    """リンクの href がページと同じサイトを指すなら，そのパス（問い合わせ部分つき）を返す．違えば None"""
    href = (href or '').strip()
    if not href or href.startswith(('#', 'javascript:', 'mailto:', 'tel:', 'data:')):
        return None
    u = urlsplit(urljoin(page_url, href))
    if u.scheme not in ('http', 'https') or u.netloc.lower() != urlsplit(page_url).netloc.lower():
        return None
    path = (u.path or '/') + ('?' + u.query if u.query else '')
    return path


def _menu(a):
    """サイトのメニューの中のリンクか（class や id の名前と，入れ子のリストで見分ける）"""
    for p in a.parents:
        mark = ' '.join(p.get('class') or []) + ' ' + str(p.get('id') or '') if getattr(p, 'get', None) else ''
        if re.search(r'(?:^|[\s_-])(?:g?nav|menu|header|footer|breadcrumb|sns|share)(?:$|[\s_-])', mark, re.I):
            return True
    return False


def _keep_link_paths(root, page_url):
    """同じサイトへのリンクの後ろに「（/パス）」を足す（2026-10-18）．
    文字にするとリンク先が消えるので，Claude が一覧から個々のページへたどれるように本文に残す"""
    from bs4 import NavigableString
    if not is_internal(page_url):                 # ほかのサイトのページ：リンク先を URL で残す（メニューの中は除く）
        for a in root.find_all('a', href=True):
            u, text = urljoin(page_url, a['href'].strip()), a.get_text(' ', strip=True)
            if (u.startswith(('http://', 'https://')) and u.split('#', 1)[0] != page_url.split('#', 1)[0] and text and u not in text
                    and not a.find_parent(['nav', 'header', 'footer']) and not _menu(a)):
                a.append(NavigableString(f'（{u}）'))
        return
    seen_page = urlsplit(page_url)
    here = (seen_page.path or '/') + ('?' + seen_page.query if seen_page.query else '')
    for a in root.find_all('a', href=True):
        path = _same_site_path(a['href'], page_url)
        text = a.get_text(' ', strip=True)
        if not path and a['href'].strip().startswith(('http://', 'https://')):
            u = a['href'].strip()                 # ほかのサイトへのリンクは URL のまま残す
            if text and u not in text:
                a.append(NavigableString(f'（{u}）'))
            continue
        if not path or path == here:
            continue
        if not text or path in text:
            continue
        a.append(NavigableString(f'（{path}）'))


def html_to_text(html, fragment='', page_url=None):
    """見出し・段落・表・箇条を保ってテキストにする．fragment があればその id の要素だけ．
    page_url（このサイトのページのとき）を渡すと，同じサイトへのリンク先のパスを本文に残す"""
    from bs4 import BeautifulSoup, NavigableString
    soup = BeautifulSoup(html or '', 'html.parser')
    root = soup
    if fragment:
        root = soup.find(id=fragment)
        if root is None:
            raise FetchError(f'#{fragment} の部分が見つかりません')
    for t in root.find_all(DROP_TAGS):
        t.decompose()
    for t in root.find_all(attrs={'hidden': True}):
        t.decompose()
    title = ''
    if not fragment and soup.title and soup.title.string:
        title = soup.title.string.strip()
    if not fragment:
        root = soup.body or soup
        for t in root.find_all(['head', 'title', 'meta', 'link']):
            t.decompose()
    if page_url:
        _keep_link_paths(root, page_url)

    out = []

    def emit(s):
        s = s.strip()
        if s:
            out.append(s)

    def walk(el):
        for ch in el.children:
            if isinstance(ch, NavigableString):
                if ch.strip():
                    emit(re.sub(r'\s+', ' ', str(ch)))
                continue
            name = ch.name
            if name in ('h1', 'h2', 'h3', 'h4', 'h5', 'h6'):
                out.append('')
                emit('#' * int(name[1]) + ' ' + _cell(ch))
            elif name == 'table':
                rows = _table(ch)
                if rows:
                    out.append('')
                    out.extend(rows)
                    out.append('')
            elif name == 'li':
                emit('- ' + _cell(ch))
            elif name == 'br':
                out.append('')
            elif name in ('pre',):
                emit(ch.get_text())
            elif name in ('p', 'div', 'section', 'article', 'header', 'footer', 'main', 'blockquote', 'dd', 'dt',
                          'tr', 'ul', 'ol', 'dl', 'nav', 'aside', 'details', 'summary', 'figure', 'figcaption'):
                if ch.find(['p', 'div', 'section', 'article', 'table', 'ul', 'ol', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
                            'li', 'dl', 'pre', 'blockquote']):
                    walk(ch)
                else:
                    emit(_cell(ch))
            else:
                walk(ch)

    walk(root)
    text = '\n'.join(out)
    text = re.sub(r'\n{3,}', '\n\n', text).strip()
    return (('# ' + title + '\n\n') if title else '') + text


def read_text(url, who):
    """URL をたたいてテキストを返す（写しと検索に使う）．文字の無いもの（写真，画像だけの PDF）は FetchError"""
    return read_any(url, who, 'text')['text']


def read_any(url, who, mode='auto', page=1, count=3, guard=False):
    """{'text', 'images': [(説明, JPEG)], 'note', 'final'}"""
    data, ctype, cs, final, name = fetch_raw(url, who, guard, mode == 'image')
    kind = _kind(data, ctype, final)
    out = {'text': '', 'images': [], 'note': '', 'final': final}
    if kind == 'file':
        try:
            out.update(filetext.read(name, ctype, data, mode, page, count))
        except ValueError as e:
            raise FetchError(str(e)) from None
        if mode == 'text' and out['note'].find('文字化け') >= 0 or mode == 'text' and filetext.thin(out['text']):
            raise FetchError('PDF から文字を取り出せませんでした（画像だけか，文字の対応表の無い PDF です．Claude には画像で渡ります）'
                             if data[:5] == b'%PDF-' else '文字がありません（Claude には画像で渡ります）')
        return out
    if mode == 'image':
        raise FetchError('ページは画像にできません．mode を付けずに読んでください')
    if kind == 'json':
        out['text'] = sources.json_text(_decode(data, cs)) or _decode(data, cs)
        return out
    if kind == 'text':
        out['text'] = data if isinstance(data, str) else filetext.drop_data(_decode(data, cs))
        return out
    html = _decode(data, cs)
    _, frag = split_fragment(url)
    out['text'] = html_to_text(html, frag, final if final.startswith(('http://', 'https://')) else None)
    if who.via == 'mcp' and not frag and is_internal(final) and sources.WAITING.search(out['text']):
        for t in sources.late_calls(html, final):
            try:
                d, c, k, _f = fetch_internal(t, who, True)
            except FetchError as e:
                out['text'] += f'\n\n（このページが後から取り寄せる中身を読めませんでした：{t}：{e}）'
                continue
            x = sources.json_text(_decode(d, k)) if _kind(d, c, _f) == 'json' else None
            if x:
                ln = sources.late_links(html, final, _decode(d, k))
                out['text'] += (f'\n\n── このページが後から取り寄せる中身（{t}）──\n{x}'
                                + ('\n\nそれぞれのページ：\n' + '\n'.join(ln) if ln else ''))
    return out
