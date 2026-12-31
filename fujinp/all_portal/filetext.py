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

"""オール：ファイルを，Claude に渡せる形（文字か画像）にする（2026-12-31，v1.2）

登録した URL や，その先のリンクから取り寄せたファイル（PDF・画像・Office 文書など）から文字を取り出すか，画像にする．
  read(name, mime, data, mode, page, count) → {'text', 'images': [(説明, JPEG)], 'note'}
mode  auto  … 文字があれば文字，無ければ（画像だけの PDF や写真）画像
      text  … 文字だけ
      image … 見た目のまま画像で（PDF はページ，Word・PowerPoint・Excel は埋め込まれた画像）
ぱおの filetext.py と同じ作り（アプリごとに単独で動くように写してある）．
"""
import csv
import hashlib
import io
import logging
import re
import struct
import time
import unicodedata
import zipfile
from urllib.parse import urljoin
from xml.etree import ElementTree

XLSX = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
DOCX = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
PPTX = 'application/vnd.openxmlformats-officedocument.presentationml.presentation'
DATA = ('application/json', 'application/x-ndjson', 'application/xml', 'text/xml', 'application/sql', 'application/x-yaml',
        'text/javascript', 'application/javascript', 'text/css', 'text/x-python', 'image/svg+xml')
DATA_EXT = ('json', 'jsonl', 'xml', 'yaml', 'yml', 'sql', 'py', 'js', 'css', 'toml', 'ini', 'sh', 'svg')
IMAGE_EXT = ('png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp', 'tif', 'tiff', 'heic', 'heif')
MAX_ROWS = 2000                                   # 表1枚から読む行数
LONG_SIDE = 1568                                  # 画像の長い辺（ピクセル）．これより大きくても Claude の側で縮む
BUDGET = 650_000                                  # 1回に渡す画像の合計（バイト）
THIN = 15                                         # 1ページがこの字数に満たなければ，文字の無いページとみなす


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
    from bs4 import BeautifulSoup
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


def convert(b, mime, name, base=''):
    mime, ext = (mime or '').split(';')[0].strip().lower(), name.lower().rpartition('.')[2] if '.' in name else ''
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
        return re.sub(r'(?m)^\[[^\]\n]+\]:\s*<?data:[^\n]*\n?', '', decode(b).replace('\r\n', '\n')).strip()   # 画像の中身は落とす
    if mime in DATA or ext in DATA_EXT:            # データやプログラムは，形を崩さずそのまま見せる
        return f'~~~~\n{decode(b)}\n~~~~'.replace('\r\n', '\n')
    if mime.startswith('text/') or ext in ('txt', 'log', 'tex', 'org'):
        return esc(decode(b))
    return ''


# ── 古い形式の Word（.doc）と RTF（2026-12-31，v1.2.1） ──

def sniff(b):
    """名前や種類の知らせが当てにならないとき，中身から拡張子を見分ける（分からなければ空）"""
    if b[:5] == b'%PDF-':
        return 'pdf'
    if b[:5] == b'{\\rtf':
        return 'rtf'
    if b[:8] == b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1':
        names = _ole(b)[0]
        return 'doc' if 'WordDocument' in names else 'xls' if {'Workbook', 'Book'} & set(names) else 'ppt' if 'PowerPoint Document' in names else ''
    if b[:4] == b'PK\x03\x04':
        try:
            n = set(zipfile.ZipFile(io.BytesIO(b)).namelist())
        except zipfile.BadZipFile:
            return ''
        return 'docx' if 'word/document.xml' in n else 'xlsx' if 'xl/workbook.xml' in n else 'pptx' if 'ppt/presentation.xml' in n else ''
    if b[:8] == b'\x89PNG\r\n\x1a\n':
        return 'png'
    return 'jpg' if b[:3] == b'\xff\xd8\xff' else ''


def _ole(b):
    """古い Office 文書の入れ物（複合ファイル）を開く．({名前: (先頭, 長さ)}, 中身を取り出す関数)"""
    try:
        size, msize = 1 << struct.unpack_from('<H', b, 30)[0], 1 << struct.unpack_from('<H', b, 32)[0]
        if size not in (512, 4096) or msize != 64:
            return {}, None
        nfat, dirs, _, cutoff, mini, _, dif, ndif = struct.unpack_from('<IIIIIIII', b, 44)
        k, limit = size // 4, len(b) // size + 1

        def sector(n):
            return b[(n + 1) * size:(n + 2) * size]

        def ints(n):
            d = sector(n)
            return struct.unpack(f'<{len(d) // 4}I', d[:len(d) // 4 * 4])
        fats = list(struct.unpack_from('<109I', b, 76))
        for _ in range(min(ndif, limit)):
            if dif >= 0xFFFFFFFA:
                break
            d = ints(dif)
            fats += d[:k - 1]
            dif = d[k - 1]
        fat = [x for f in fats[:nfat] if f < 0xFFFFFFFA for x in ints(f)]

        def chain(n, table):
            out = []
            while n < len(table) and len(out) <= len(table):
                out.append(n)
                n = table[n]
            return out

        def whole(n):
            return b''.join(sector(i) for i in chain(n, fat))
        d, names, root = whole(dirs), {}, None
        for i in range(0, len(d) - 127, 128):
            ln, kind = struct.unpack_from('<HB', d, i + 64)
            name = d[i:i + max(min(ln, 64) - 2, 0)].decode('utf-16-le', 'replace')
            start, length = struct.unpack_from('<II', d, i + 116)
            if kind == 5:
                root = start
            elif kind == 2:
                names.setdefault(name, (start, length))
        m = whole(mini)
        mfat, small = struct.unpack(f'<{len(m) // 4}I', m[:len(m) // 4 * 4]), whole(root) if root is not None else b''

        def get(name):
            start, length = names[name]
            if length < cutoff:
                return b''.join(small[i * 64:i * 64 + 64] for i in chain(start, mfat))[:length]
            return whole(start)[:length]
        return names, get
    except (struct.error, IndexError):
        return {}, None


def _fields(t):
    """差し込みの命令（HYPERLINK など）を落とし，見えている文字だけを残す．表の区切りは | にする"""
    for _ in range(5):
        n = re.sub(r'\x13[^\x13\x14\x15]*\x14([^\x13\x15]*)\x15|\x13[^\x13\x14\x15]*\x15', lambda m: m.group(1) or '', t)
        if n == t:
            break
        t = n
    t = re.sub(r'\x07\x07', '\n', t).replace('\x07', ' | ')
    t = t.replace('\r', '\n').replace('\x0b', '\n').replace('\x0c', '\n\n').replace('\x1e', '-').replace('\xa0', ' ')
    return re.sub(r'\n{3,}', '\n\n', re.sub(r'[\x00-\x08\x0e-\x1f]', '', t)).strip()


def from_doc(b):
    """Word 97〜2003 の .doc から本文を取り出す（図・注・ヘッダは落ちる）"""
    names, get = _ole(b)
    if 'WordDocument' not in names:
        raise ValueError('この形式の Word 文書は読めません')
    try:
        w = get('WordDocument')
        flags = struct.unpack_from('<H', w, 10)[0]
        if flags & 0x100:
            raise ValueError('パスワードの付いた Word 文書なので，読めません')
        if struct.unpack_from('<H', w, 0)[0] != 0xA5EC or struct.unpack_from('<H', w, 2)[0] < 0xC1:
            raise ValueError('Word 95 以前の文書なので，読めません')
        table = get('1Table' if flags & 0x200 else '0Table')
        length = struct.unpack_from('<I', w, 0x4C)[0]                 # 本文の字数
        at, size = struct.unpack_from('<II', w, 0x1A2)               # 文字の置き場所の表
        clx, i = table[at:at + size], 0
        while clx[i] == 1:
            i += 3 + struct.unpack_from('<H', clx, i + 1)[0]
        size = struct.unpack_from('<I', clx, i + 1)[0]
        plc, n = clx[i + 5:i + 5 + size], (size - 4) // 12
        cps, out = struct.unpack_from(f'<{n + 1}I', plc, 0), []
        for j in range(n):
            c = min(cps[j + 1], length) - cps[j]
            if c <= 0:
                break
            fc = struct.unpack_from('<I', plc, 4 * (n + 1) + 8 * j + 2)[0]
            if fc & 0x40000000:
                fc = (fc & 0x3FFFFFFF) // 2
                out.append(w[fc:fc + c].decode('cp1252', 'replace'))
            else:
                out.append(w[fc:fc + 2 * c].decode('utf-16-le', 'replace'))
    except (struct.error, IndexError, KeyError):
        raise ValueError('この Word 文書は壊れているか，読めない作りです') from None
    return esc(_fields(''.join(out)))


RTF = re.compile(rb"\\([a-zA-Z]{1,32})(-?\d{1,10})? ?|\\'([0-9a-fA-F]{2})|\\([^a-zA-Z'])|([{}])|[\r\n]+|([^\\{}\r\n]+)")
RTF_SKIP = {b'fonttbl', b'colortbl', b'stylesheet', b'info', b'pict', b'object', b'header', b'headerl', b'headerr', b'headerf', b'footer',
            b'footerl', b'footerr', b'footerf', b'themedata', b'datastore', b'latentstyles', b'listtable', b'listoverridetable', b'fldinst'}
RTF_CHAR = {b'par': '\n', b'line': '\n', b'sect': '\n\n', b'page': '\n\n', b'tab': '\t', b'cell': ' | ', b'row': '\n', b'emdash': '—', b'endash': '–',
            b'bullet': '•', b'lquote': '‘', b'rquote': '’', b'ldblquote': '“', b'rdblquote': '”'}


def from_rtf(b):
    m = re.search(rb'\\ansicpg(\d+)', b[:2000])
    page = f'cp{int(m.group(1))}' if m else 'cp932'
    try:
        b''.decode(page)
    except LookupError:
        page = 'cp932'
    fonts = {int(f): c for f, c in re.findall(rb'\\f(\d+)[^{};]{0,80}?\\fcharset(\d+)', b)}      # 書体ごとの文字の種類（128 は日本語）
    out, buf, stack, st, drop = [], bytearray(), [], {'skip': False, 'uc': 1, 'cs': page}, 0

    def flush():
        if buf:
            out.append(bytes(buf).decode(cs, 'replace'))
            buf.clear()
    cs, pos = page, 0
    while pos < len(b):
        m = RTF.match(b, pos)
        if not m:
            pos += 1
            continue
        pos = m.end()
        word, num, hexa, sym, brace, text = m.groups()
        if cs != st['cs'] or not (hexa or text):
            flush()
            cs = st['cs']
        if brace == b'{':
            stack.append(dict(st))
            drop = 0
        elif brace == b'}':
            st = stack.pop() if stack else st
            drop = 0
        elif word == b'bin':
            pos += max(int(num or 0), 0)
        elif sym == b'*' or word in RTF_SKIP:
            st['skip'] = True
        elif word == b'uc':
            st['uc'] = int(num or 1)
        elif word == b'f' and num:
            st['cs'] = 'cp932' if fonts.get(int(num)) == b'128' else page
        elif st['skip']:
            continue
        elif word == b'u' and num:
            out.append(chr(int(num) & 0xFFFF))
            drop = st['uc']
        elif word:
            out.append(RTF_CHAR.get(word, ''))
        elif sym:
            out.append({b'~': ' ', b'_': '-', b'\\': '\\', b'{': '{', b'}': '}'}.get(sym, ''))
        elif hexa:
            if drop:
                drop -= 1
            else:
                buf += bytes([int(hexa, 16)])
        elif text:
            n = min(drop, len(text))
            drop -= n
            buf += text[n:]
    flush()
    t = ''.join(out).encode('utf-16-le', 'surrogatepass').decode('utf-16-le', 'replace')
    return esc(re.sub(r'\n{3,}', '\n\n', t).strip())


# ── 渡す形にする ──

def drop_data(t):
    """文字の中に埋め込まれた画像などのデータを落とす（長いうえ，読んでも意味が無い）"""
    return re.sub(r'data:[\w.+/-]+(?:;[\w=.+-]+)*;base64,(?:[A-Za-z0-9+/=]|\\/){200,}', lambda m: f'〔埋め込みデータ {len(m.group()):,} 字を省略〕', t)


_parsed = {}                                      # {指紋: (時刻, (ページごとの文字, 文字化け))}．続きを読むときに読み直さない
PDF_SECONDS = 60                                  # 文字の取り出しにかける時間の目安


def _pdf(b):
    """(ページごとの文字, 文字化けしているか)．PyMuPDF があれば使い（速い），無ければ pypdf"""
    k = hashlib.sha1(b).hexdigest()
    if k in _parsed:
        return _parsed[k][1]
    pages = None
    try:
        import pymupdf
        with pymupdf.open(stream=b, filetype='pdf') as d:
            if d.needs_pass:
                raise ValueError('パスワードの付いた PDF なので，読めません')
            pages = [p.get_text() for p in d]
    except ImportError:
        pass
    except ValueError:
        raise
    except Exception as e:
        logging.warning('all_portal filetext pymupdf: %s', e)
    if pages is None or _garbled(''.join(pages)) > 0.05:
        other = _pypdf(b)
        if pages is None or other and _garbled(''.join(other)) < _garbled(''.join(pages)) and ''.join(other).strip():
            pages = other
    if pages is None:
        pages = _miner(b)
    elif _garbled(''.join(pages)) > 0.05:
        other = _miner(b)
        if other and ''.join(other).strip() and _garbled(''.join(other)) < _garbled(''.join(pages)):
            pages = other
    if not pages:
        raise ValueError('PDF として読めませんでした')
    out = [esc(p.translate(_RADICALS)).strip() for p in pages], _garbled(''.join(pages)) > 0.05
    while len(_parsed) >= 4:
        _parsed.pop(min(_parsed, key=lambda x: _parsed[x][0]), None)
    _parsed[k] = (time.time(), out)
    return out


def _pypdf(b):
    try:
        from pypdf import PdfReader
        r = PdfReader(io.BytesIO(b))
        locked = r.is_encrypted and not r.decrypt('')
        if not locked:
            t0, pages = time.time(), []
            for p in r.pages:
                late = time.time() - t0 > PDF_SECONDS
                pages.append('（このページは，時間がかかりすぎるため文字を取り出していません．画像で見てください）' if late else p.extract_text() or '')
            return pages
    except ImportError:
        raise ValueError('PDF を読む部品（pypdf か PyMuPDF）がありません') from None
    except Exception as e:                        # 壊れかけの PDF は，別の部品なら読めることがある
        logging.warning('all_portal filetext pypdf: %s', e)
        return None
    raise ValueError('パスワードの付いた PDF なので，読めません')


def _miner(b):
    try:
        from pdfminer.high_level import extract_text
        return extract_text(io.BytesIO(b)).split('\f')
    except ImportError:
        return None
    except Exception as e:
        logging.warning('all_portal filetext pdfminer: %s', e)
        return None


def _jpeg(im, room):
    from PIL import Image, ImageOps
    im = ImageOps.exif_transpose(im)
    if im.mode in ('RGBA', 'LA', 'P'):
        im = im.convert('RGBA')
        bg = Image.new('RGB', im.size, 'white')
        bg.paste(im, mask=im.getchannel('A'))
        im = bg
    im = im.convert('RGB')
    for side, q in ((LONG_SIDE, 82), (LONG_SIDE, 60), (1100, 60), (800, 50)):
        x = im.copy()
        x.thumbnail((side, side), Image.LANCZOS)
        buf = io.BytesIO()
        x.save(buf, 'JPEG', quality=q, optimize=True)
        if buf.tell() <= room:
            break
    return buf.getvalue()


def _open(b):
    from PIL import Image
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except ImportError:
        pass
    try:
        im = Image.open(io.BytesIO(b))
        im.load()
        return im
    except Exception:
        raise ValueError('この形式の画像は読めませんでした') from None


def _pdf_page(b, i):
    """PDF の i ページ目（0 から）の画像．PyMuPDF が無いときは，ページに貼られたいちばん大きな画像で代える"""
    from PIL import Image
    try:
        import pymupdf
    except ImportError:
        from pypdf import PdfReader
        try:
            return max((x.image for x in PdfReader(io.BytesIO(b)).pages[i].images if x.image), key=lambda m: m.size[0] * m.size[1])
        except ValueError:
            raise ValueError('このページを画像にするには，サイトに PyMuPDF が要ります（pip install pymupdf）') from None
    with pymupdf.open(stream=b, filetype='pdf') as d:
        p = d[i]
        z = LONG_SIDE / max(p.rect.width, p.rect.height, 1)
        px = p.get_pixmap(matrix=pymupdf.Matrix(z, z), alpha=False)
        return Image.frombytes('RGB', (px.width, px.height), px.samples)


def _media(b):
    """Word・PowerPoint・Excel に埋め込まれた画像の名前（PowerPoint は番号の順）"""
    z = zipfile.ZipFile(io.BytesIO(b))
    n = [x for x in z.namelist() if re.match(r'(word|ppt|xl)/media/.+\.(png|jpe?g|gif|bmp|tiff?|webp)$', x, re.I)]
    return z, sorted(n, key=lambda x: (int((re.findall(r'\d+', x) or [0])[-1]), x))


def thin(text):
    """文字がほとんど無いか（ページの見出しは数えない）"""
    return len(re.sub(r'［\d+ ページ］|\s', '', text)) < THIN


def kind_of(name, mime):
    mime, ext = (mime or '').split(';')[0].strip().lower(), name.lower().rpartition('.')[2] if '.' in name else ''
    if mime == 'application/pdf' or ext == 'pdf':
        return 'pdf'
    if mime in (DOCX, XLSX, PPTX) or ext in ('docx', 'xlsx', 'xlsm', 'pptx'):
        return 'office'
    if mime == 'image/svg+xml' or ext == 'svg':
        return 'text'
    if mime.startswith('image/') or ext in IMAGE_EXT:
        return 'image'
    if re.match(r'(video|audio)/', mime):
        return 'av'
    return 'text'


def _many(total, page, count, get, unit):
    """page 番目から count 個を画像にする．合計が大きくなりすぎたら途中で止める"""
    if not 1 <= page <= total:
        raise ValueError(f'page は 1〜{total} で指定してください')
    out, room = [], BUDGET
    for n in range(page, min(page + count, total + 1)):
        j = _jpeg(get(n - 1), BUDGET if not out else room)
        if out and len(j) > room:
            break
        out.append((f'{n}{unit}（全 {total}）', j))
        room -= len(j)
        if room < 60_000:
            break
    last = page + len(out) - 1
    return out, f'続きは mode=image，page={last + 1} で読めます' if last < total else 'ここで終わり'


def read(name, mime, b, mode='auto', page=1, count=3):
    if not b:
        raise ValueError('中身が空のファイルです')
    real = sniff(b)
    if real == 'pdf':
        k = 'pdf'
    else:
        k = kind_of(name, mime)
        if real and k in ('text', 'office'):         # 種類の知らせが「ただのデータ」でも，中身から見分ける
            name, mime = f'{name}.{real}', ''
            k = kind_of(name, mime)
    if k == 'av':
        raise ValueError('動画と音声は読めません')
    if k == 'image':
        if mode == 'text':
            raise ValueError('画像なので文字はありません．mode=image で見てください')
        return {'text': '', 'images': [('画像', _jpeg(_open(b), BUDGET))], 'note': ''}
    if k == 'pdf':
        pages, bad = _pdf(b)
        n, chars = len(pages), sum(len(re.sub(r'\s', '', p)) for p in pages)
        if mode == 'image' or mode == 'auto' and (bad or chars < THIN * n):
            im, note = _many(n, page, count, lambda i: _pdf_page(b, i), ' ページ')
            why = '' if mode == 'image' else '文字の対応表が無く文字化けする PDF なので，画像で渡します．' if bad else '文字の入っていない PDF なので，画像で渡します．'
            return {'text': '', 'images': im, 'note': why + note}
        empty = [i for i, p in enumerate(pages, 1) if len(re.sub(r'\s', '', p)) < THIN]
        note = f'PDF，全 {n} ページ．図や表の見た目は mode=image と page で見られます'
        if empty:
            note += '．文字がほとんど無いページ：' + '，'.join(map(str, empty[:40])) + ('…' if len(empty) > 40 else '')
        if bad:
            note += '．文字化けしているので，mode=image で読んでください'
        return {'text': '\n\n'.join(f'［{i} ページ］\n{p}' for i, p in enumerate(pages, 1)), 'images': [], 'note': note}
    if k == 'office':
        try:
            z, media = _media(b)
        except zipfile.BadZipFile:
            raise ValueError('古い形式か，パスワードの付いた Office 文書なので，読めません') from None

        def pics():
            if not media:
                raise ValueError('このファイルに埋め込まれた画像はありません')
            im, note = _many(len(media), page, count, lambda i: _open(z.read(media[i])), ' 枚目')
            return {'text': '', 'images': im, 'note': '埋め込まれた画像です．' + note}
        if mode == 'image':
            return pics()
        t = convert(b, mime, name)
        if mode == 'auto' and media and len(re.sub(r'\s|[#\d.（）題なし]', '', t)) < THIN:
            return pics()
        return {'text': drop_data(t), 'images': [], 'note': f'埋め込まれた画像が {len(media)} 枚あります（mode=image で見られます）' if media else ''}
    if mode == 'image':
        raise ValueError('この種類のファイルは画像にできません．mode=text で読んでください')
    if real in ('xls', 'ppt'):
        raise ValueError(f'古い形式（.{real}）の Office 文書なので，読めません．新しい形式か PDF で保存し直すと読めます')
    t = from_doc(b) if real == 'doc' else from_rtf(b) if real == 'rtf' else convert(b, mime, name)
    if not t and (b'\x00' not in b[:4000]):
        t = esc(decode(b))
    if not t:
        raise ValueError('この種類のファイルからは，文字を取り出せませんでした（古い形式の Office 文書，圧縮ファイルなど）')
    return {'text': drop_data(t), 'images': [], 'note': ''}
