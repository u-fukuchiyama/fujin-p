"""
urls.body_text - 索引の1件から，本文を Markdown の文字にして取り出す（v1.6．ぱおに渡す）

  read(config, item)  → (本文, 元の更新日時 または None)

v1.7：PDF の見かけだけ同じ別の文字を直し，文字化けする PDF は別の部品で読み直す．JSON なども読む

文字にできるもの：Google ドキュメント・スプレッドシート・スライド，PDF，Word，Excel，PowerPoint，
HTML，テキスト（md・csv・json など），画像（画像として埋め込む），Slack のメッセージ，Web ページ．
取り出せない種類のときは本文を空で返す（原本へのリンクは，呼び出す側が付ける）．
"""
import csv
import io
import logging
import re
import unicodedata
import zipfile
from urllib.parse import urljoin
from xml.etree import ElementTree

import requests
from bs4 import BeautifulSoup
from googleapiclient.http import MediaIoBaseDownload

from .drive_helper import READ_SCOPES, conf, drive_service
from .drive_sync import drive_id_of, to_jst
from .slack_reader import fetch_slack_messages

MAX_BYTES = 60 * 1024 * 1024
MAX_ROWS = 2000                                   # 表1枚から読む行数
G = 'application/vnd.google-apps.'
XLSX = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
DOCX = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
PPTX = 'application/vnd.openxmlformats-officedocument.presentationml.presentation'
EXPORT = {G + 'document': 'text/markdown', G + 'spreadsheet': XLSX, G + 'presentation': PPTX}

DATA = ('application/json', 'application/x-ndjson', 'application/xml', 'text/xml', 'application/sql', 'application/x-yaml',
        'text/javascript', 'application/javascript', 'text/css', 'text/x-python')
DATA_EXT = ('json', 'jsonl', 'xml', 'yaml', 'yml', 'sql', 'py', 'js', 'css', 'toml', 'ini', 'sh')


def esc(t):
    """ただの文字が，Markdown の印や HTML に化けないようにする"""
    out = []
    for ln in (t or '').replace('\r\n', '\n').replace('\r', '\n').split('\n'):
        ln = re.sub(r'<(?=[A-Za-z/!?])', '&lt;', ln.rstrip().replace('\x00', ''))
        ln = re.sub(r'^( {4,}|\t)', lambda m: '\u3000', ln)
        if re.fullmatch(r'\s*(-{2,}|=+)\s*', ln):
            out.append('')
        out.append(re.sub(r'^(#+)', r'\\\1', ln))
    return re.sub(r'\n{3,}', '\n\n', '\n'.join(out)).strip('\n')


def table(rows):
    rows = [[re.sub(r'\s*\n\s*', '<br>', esc(str('' if c is None else c)).strip()).replace('|', '\\|') for c in r] for r in rows]
    while rows and not any(rows[-1]):
        rows.pop()
    rows = [r for r in rows if any(r)]
    w = max((max((i + 1 for i, c in enumerate(r) if c), default=0) for r in rows), default=0)
    if not w:
        return ''
    lines = ['| ' + ' | '.join((r + [''] * w)[:w]) + ' |' for r in rows]
    return '\n'.join([lines[0], '|' + ' --- |' * w] + lines[1:])


def decode(b):
    for enc in ('utf-8-sig', 'cp932', 'utf-16'):
        try:
            return b.decode(enc)
        except UnicodeDecodeError:
            pass
    return b.decode('utf-8', 'replace')


# PDF には，漢字の代わりに部首の記号（⼤・⻑ など）で文字が入っていることがある．検索に当たるよう，ふつうの漢字に直す
_RADICALS = {c: ord(unicodedata.normalize('NFKC', chr(c))) for c in range(0x2F00, 0x2FD6)}
_RADICALS |= {ord(a): ord(b) for a, b in zip('⺟⺠⻁⻄⻆⻋⻑⻓⻔⻘⻝⻤⻨⻩⻫⻭⻯⻲⻳', '母民虎西角車長长门青食鬼麦黄斉歯竜亀龟')}
_RADICALS[0x2027] = ord('・')


def _garbled(t):
    """日本語の PDF ではまず使わない文字の割合（文字の対応表を持たない PDF は，こうした文字に化ける）"""
    s = [c for c in t if not c.isspace()]
    return sum('\u0250' <= c <= '\u1cff' or '\ue000' <= c <= '\uf8ff' or c == '\ufffd' for c in s) / len(s) if s else 0


def _pdf_again(b):
    """別の部品（PyMuPDF か pdfminer.six）で読む．どちらも無ければ None"""
    try:
        import fitz
        with fitz.open(stream=b, filetype='pdf') as d:
            return [p.get_text() for p in d]
    except ImportError:
        pass
    except Exception as e:
        logging.warning('urls body_text fitz: %s', e)
    try:
        from pdfminer.high_level import extract_text
        return extract_text(io.BytesIO(b)).split('\f')
    except ImportError:
        return None
    except Exception as e:
        logging.warning('urls body_text pdfminer: %s', e)
        return []


def from_pdf(b):
    try:
        from pypdf import PdfReader
    except ImportError:
        try:
            from PyPDF2 import PdfReader
        except ImportError:
            raise RuntimeError('PDF から文字を取り出す部品 pypdf が，このサイトに入っていません') from None
    r = PdfReader(io.BytesIO(b))
    if r.is_encrypted and not r.decrypt(''):
        raise RuntimeError('パスワードの付いた PDF なので，本文を取り出せません')
    pages, note = [p.extract_text() or '' for p in r.pages], ''
    bad = _garbled(''.join(pages))
    if bad > 0.05:
        again = _pdf_again(b)
        if again and ''.join(again).strip() and _garbled(''.join(again)) < bad:
            pages = again
        if _garbled(''.join(pages)) > 0.05:
            note = ('（この PDF は文字の対応表を持たないため，下の本文は文字化けしている可能性があります．'
                    + ('サイトに pdfminer.six を入れると読めることがあります．' if again is None else '') + '）\n\n')
    return note + '\n\n'.join(t for t in (esc(p.translate(_RADICALS)) for p in pages) if t.strip())


def _name(e):
    return e.tag.rpartition('}')[2]


def _w(e, attr='val'):
    return next((v for k, v in e.attrib.items() if k.rpartition('}')[2] == attr), None)


def from_docx(b):
    z = zipfile.ZipFile(io.BytesIO(b))

    def text(e):
        out = []
        for x in e.iter():
            n = _name(x)
            if n == 't':
                out.append(x.text or '')
            elif n in ('br', 'cr'):
                out.append('\n')
            elif n == 'tab':
                out.append('\u3000')
        return ''.join(out)

    def blocks(parent):
        out = []
        for e in parent:
            n = _name(e)
            if n == 'p':
                t, style, lst = esc(text(e)).strip(), '', False
                for x in e.iter():
                    if _name(x) == 'pStyle':
                        style = _w(x) or ''
                    elif _name(x) == 'numPr':
                        lst = True
                lst = lst or style.startswith(('ListBullet', 'ListNumber'))
                m = re.match(r'(?:Heading|heading|見出し)?\s?(\d)$', style)
                out.append(f"{'#' * min(int(m.group(1)), 6)} {t}" if m and t and int(m.group(1)) else f'- {t}' if lst and t else t)
            elif n == 'tbl':
                out.append(table([[text(c) for c in tr if _name(c) == 'tc'] for tr in e if _name(tr) == 'tr']))
            elif n in ('sdt', 'sdtContent'):
                out += blocks(e)
        return out
    body = next(e for e in ElementTree.fromstring(z.read('word/document.xml')) if _name(e) == 'body')
    out, prev = [], ''
    for t in blocks(body):                        # 箇条書きは詰め，見出し・表・段落の間は空ける
        out += [t] if t.startswith('- ') and prev.startswith('- ') else ['', t]
        prev = t
    return re.sub(r'\n{3,}', '\n\n', '\n'.join(out)).strip()


def from_xlsx(b):
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(b), read_only=True, data_only=True)
    out = []
    for ws in wb.worksheets:
        rows = []
        for i, r in enumerate(ws.iter_rows(values_only=True)):
            if i >= MAX_ROWS:
                break
            rows.append(list(r)[:60])
        t = table(rows)
        if t:
            out.append(f'## {esc(ws.title)}\n\n{t}' + (f'\n\n（{MAX_ROWS:,} 行までを取り出しました）' if len(rows) >= MAX_ROWS else ''))
    return '\n\n'.join(out)


def from_pptx(b):
    z = zipfile.ZipFile(io.BytesIO(b))
    names = sorted((n for n in z.namelist() if re.fullmatch(r'ppt/slides/slide\d+\.xml', n)), key=lambda n: int(re.search(r'(\d+)\.xml', n).group(1)))
    # 並び順は，プレゼンテーションの側の指定に従う
    try:
        rel = {_w(e, 'Id'): 'ppt/' + _w(e, 'Target').lstrip('/').removeprefix('ppt/') for e in ElementTree.fromstring(z.read('ppt/_rels/presentation.xml.rels'))}
        ids = [next(v for k, v in e.attrib.items() if k.endswith('}id')) for e in ElementTree.fromstring(z.read('ppt/presentation.xml')).iter() if _name(e) == 'sldId']
        names = [rel[i] for i in ids if rel.get(i) in names] or names
    except (KeyError, StopIteration, ElementTree.ParseError):
        pass
    out = []
    for i, n in enumerate(names, 1):
        ps, title = [], ''
        for sp in ElementTree.fromstring(z.read(n)).iter():
            if _name(sp) == 'sp':
                is_title = any(_name(x) == 'ph' and (_w(x, 'type') or '') in ('title', 'ctrTitle') for x in sp.iter())
                lines = [esc(''.join(t.text or '' for t in p.iter() if _name(t) == 't')).strip() for p in sp.iter() if _name(p) == 'p']
                lines = [x for x in lines if x]
                if is_title and not title:
                    title = ' '.join(lines)
                else:
                    ps += [f'- {x}' for x in lines]
            elif _name(sp) == 'tbl':
                ps += ['', table([[''.join(t.text or '' for t in c.iter() if _name(t) == 't') for c in tr if _name(c) == 'tc'] for tr in sp if _name(tr) == 'tr']), '']
        out.append(f'## {i}. {title or "（題なし）"}\n\n' + '\n'.join(ps))
    return re.sub(r'\n{3,}', '\n\n', '\n\n'.join(out)).strip()


def from_html(b, base=''):
    s = BeautifulSoup(b, 'html.parser')
    for t in s(['script', 'style', 'noscript', 'template', 'svg', 'iframe', 'nav', 'form', 'button']):
        t.decompose()
    root = s.find('article') or s.find('main') or s.body or s
    for t in root.find_all('table'):
        rows = [[c.get_text(' ', strip=True) for c in tr.find_all(['td', 'th'])] for tr in t.find_all('tr')]
        if t.parent is not None and not t.find('table') and max((len(r) for r in rows), default=0) > 1:
            t.replace_with(s.new_string('\n\n' + table(rows).replace('\n', '\x01') + '\n\n'))
    for a in root.find_all('a', href=True):
        t, u = a.get_text(' ', strip=True), urljoin(base, a['href'])
        if t and re.match(r'https?://', u):
            a.replace_with(s.new_string('\x02' + re.sub(r'[\[\]]', ' ', t) + '\x03' + u.replace('(', '%28').replace(')', '%29').replace(' ', '%20') + '\x04'))
    for x in root.find_all(string=True):          # 元の改行は意味を持たない
        if x.find_parent('pre') is None and '\x01' not in x:
            x.replace_with(s.new_string(re.sub(r'[ \t\r\n]+', ' ', x)))
    for t in root.find_all('br'):
        t.replace_with(s.new_string('\n'))
    for t in root.find_all(['h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'li', 'p', 'div', 'section', 'tr', 'dt', 'dd', 'blockquote', 'ul', 'ol', 'pre']):
        big = t.name[0] == 'h' or t.name in ('p', 'ul', 'ol', 'pre', 'blockquote')
        t.insert(0, s.new_string(('\n\n' if big else '\n') + ('\x05' * int(t.name[1]) + ' ' if t.name[0] == 'h' and t.name[1:].isdigit() else '- ' if t.name == 'li' else '')))
        t.append(s.new_string('\n\n' if big else '\n'))
    t = '\n'.join(ln.strip(' ') for ln in root.get_text().split('\n'))
    t = re.sub(r'(^|\n)-\n+', r'\1- ', t)
    t = re.sub(r'\n{3,}', '\n\n', re.sub(r'(\n- [^\n]*)\n+(?=- )', r'\1\n', esc(t)))
    return (re.sub(r'\x02([^\x03]*)\x03([^\x04]*)\x04', r'[\1](\2)', t).replace('\x01', '\n').replace('\x05', '#')).strip()


def from_gdoc(b):
    t = decode(b).replace('\r\n', '\n')
    t = re.sub(r'(?m)^\[[^\]\n]+\]:\s*<?data:[^\n]*\n?', '', t)               # 画像の中身は重いので落とす
    return re.sub(r'!\[[^\]\n]*\]\[[^\]\n]+\]', '〔画像〕', t).strip()


def convert(b, mime, name, base='', image=None):
    mime, ext = (mime or '').split(';')[0].strip().lower(), name.lower().rpartition('.')[2] if '.' in name else ''
    if mime == 'application/pdf' or ext == 'pdf':
        return from_pdf(b)
    if mime == DOCX or ext == 'docx':
        return from_docx(b)
    if mime == XLSX or ext in ('xlsx', 'xlsm'):
        return from_xlsx(b)
    if mime == PPTX or ext == 'pptx':
        return from_pptx(b)
    if mime in ('text/html', 'application/xhtml+xml') or ext in ('html', 'htm'):
        return from_html(b, base)
    if mime.startswith('text/csv') or ext in ('csv', 'tsv'):
        rows = list(csv.reader(io.StringIO(decode(b)), delimiter='\t' if ext == 'tsv' else ','))
        return table(rows[:MAX_ROWS])
    if ext in ('md', 'markdown') or mime == 'text/markdown':
        return decode(b).replace('\r\n', '\n').strip()
    if mime in DATA or ext in DATA_EXT:            # データやプログラムは，形を崩さずそのまま見せる
        return f'~~~~\n{decode(b)}\n~~~~'.replace('\r\n', '\n')
    if mime.startswith('text/') or ext in ('txt', 'log', 'tex', 'org'):
        return esc(decode(b))
    if mime.startswith('image/') and image:
        return f'![{re.sub(r"[][<>]", " ", name)}]({image})'
    return ''


def _from_drive(config, did, image):
    sv = drive_service(config, READ_SCOPES)
    try:
        m = sv.files().get(fileId=did, fields='id,name,mimeType,modifiedTime,size,trashed').execute()
    except Exception as e:
        if getattr(getattr(e, 'resp', None), 'status', None) == 404:
            raise RuntimeError('Drive にファイルが見当たりません') from e
        raise
    mime, when = m['mimeType'], to_jst(m.get('modifiedTime'))
    if int(m.get('size') or 0) > MAX_BYTES:
        return '', when, bool(m.get('trashed'))
    if mime.startswith('image/'):                 # 画像は中身を読まずに，見せるだけ
        return convert(b'', mime, m['name'], image=image), when, bool(m.get('trashed'))
    out = EXPORT.get(mime)
    if mime.startswith(G) and not out or mime not in DATA and re.match(r'(video|audio)/|application/(zip|x-)', mime):
        return '', when, bool(m.get('trashed'))
    buf = io.BytesIO()
    d, done = MediaIoBaseDownload(buf, sv.files().export_media(fileId=did, mimeType=out) if out else sv.files().get_media(fileId=did)), False
    while not done:
        _, done = d.next_chunk()
    b = buf.getvalue()
    return (from_gdoc(b) if out == 'text/markdown' else convert(b, out or mime, m['name'])), when, bool(m.get('trashed'))


def fetch_file(config, did, as_pdf=False):
    """Drive のファイルそのもの：{'name', 'mime', 'data'}（v1.8）"""
    sv = drive_service(config, READ_SCOPES)
    try:
        m = sv.files().get(fileId=did, fields='id,name,mimeType,size,shortcutDetails', supportsAllDrives=True).execute()
        if m['mimeType'] == G + 'shortcut':
            did = (m.get('shortcutDetails') or {}).get('targetId') or did
            m = sv.files().get(fileId=did, fields='id,name,mimeType,size', supportsAllDrives=True).execute()
    except Exception as e:
        if getattr(getattr(e, 'resp', None), 'status', None) in (403, 404):
            raise RuntimeError('Drive にファイルが見当たらないか，見る権限がありません') from e
        raise
    mime = m['mimeType']
    if int(m.get('size') or 0) > MAX_BYTES:
        raise RuntimeError(f'大きすぎるので読みません（{int(m["size"]) >> 20} MB．{MAX_BYTES >> 20} MB まで）')
    if mime == G + 'folder':
        raise RuntimeError('これはファイルではなく，Drive のフォルダです')
    out = ('application/pdf' if as_pdf and mime.startswith(G) else EXPORT.get(mime))
    if mime.startswith(G) and not out:
        raise RuntimeError('この種類の Google ファイルは読めません')
    buf = io.BytesIO()
    d, done = MediaIoBaseDownload(buf, sv.files().export_media(fileId=did, mimeType=out) if out
                                  else sv.files().get_media(fileId=did, supportsAllDrives=True)), False
    while not done:
        _, done = d.next_chunk()
    return {'name': m['name'], 'mime': out or mime, 'data': buf.getvalue(), 'google': mime.startswith(G)}


def _from_slack(config, url):
    token = conf(config, 'SLACK_USER_TOKEN')
    if not token:
        raise RuntimeError('Slackトークン（SLACK_USER_TOKEN）が設定されていません')
    r = fetch_slack_messages(token, url, context=5)
    if not r.get('ok'):
        raise RuntimeError('Slack から読めませんでした：' + str(r.get('error') or ''))
    return '\n\n'.join(f"**{esc(str(m['user']))}**　{m['datetime']}{'　★' if m.get('is_target') else ''}\n{esc(m['text'])}" for m in r['messages'])


def _from_web(url):
    if not re.match(r'https?://', url or ''):
        return ''
    try:
        with requests.get(url, headers={'User-Agent': 'Mozilla/5.0 (compatible; FUJIN-P Urals/1.0)'}, timeout=30, stream=True) as r:
            if r.status_code in (401, 403) or re.search(r'/(login|signin)\b', r.url.lower()):
                raise RuntimeError('ログインの要るページなので，本文を読めません')
            r.raise_for_status()
            b = b''
            for c in r.iter_content(65536):
                b += c
                if len(b) > MAX_BYTES:
                    return ''
            return convert(b, r.headers.get('Content-Type', ''), r.url.split('?')[0].rstrip('/').rpartition('/')[2], base=r.url)
    except requests.RequestException as e:
        raise RuntimeError(f'ページを読めませんでした：{e.__class__.__name__}') from e


def read(config, item, image):
    """戻り値 (本文, 元の更新日時 または None, ゴミ箱にあるか)"""
    if item.get('drive_path'):
        did = drive_id_of(item['drive_path'])
        if not did:
            raise RuntimeError('Drive の URL の形を読めませんでした')
        return _from_drive(config, did, image)
    if item.get('source_type') == 'slack':
        return _from_slack(config, item['url']), None, False
    return _from_web(item['url']), None, False
