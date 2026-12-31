"""
urls.preview - ブラウザがそのままでは見せられないファイルを，読めるページにする（v1.9）

  kind(mime, name, data) → (種類, 直した MIME)．種類は direct（そのまま見せる）/ html / av / page（ここで作る）
  page(mime, name, data) → HTML の文字列．Word・Excel・PowerPoint・Markdown・CSV・JSON・文字のファイル用
  charset(data)          → HTML に付ける文字コード（ファイルの中に指定があれば空）

作るページにスクリプトは入れない．文字はすべて逃がし，リンクは http(s) だけを生かす．
"""
import html
import json
import logging
import mimetypes
import re

from . import body_text

MAX_CHARS = 600_000
DIRECT = re.compile(r'(application/pdf|image/(png|jpeg|gif|webp|bmp|svg\+xml))$')
DATA_URI = re.compile(r'data:[\w.+/-]+(?:;[\w=.+-]+)*;base64,[A-Za-z0-9+/=]{200,}')
CSS = """body{margin:0;background:#fff;color:#1f2937;font:15px/1.75 -apple-system,"Segoe UI","Hiragino Sans","Noto Sans JP",sans-serif}
main{max-width:1000px;margin:0 auto;padding:18px 24px 60px}.note{background:#f3f4f6;color:#4b5563;font-size:13px;padding:6px 24px}
h1,h2,h3,h4,h5,h6{line-height:1.4;margin:1.3em 0 .5em;color:#0f4c75}p{margin:.6em 0}a{color:#1b6ca8}
.t{overflow-x:auto}table{border-collapse:collapse;font-size:13px;margin:.8em 0}td,th{border:1px solid #d1d5db;padding:4px 8px;vertical-align:top}th{background:#eef4fa}
pre{white-space:pre-wrap;overflow-wrap:anywhere;font:13px/1.6 ui-monospace,Consolas,monospace;margin:0}blockquote{border-left:4px solid #d1d5db;margin:.8em 0;padding-left:12px;color:#4b5563}"""


def kind(mime, name, data):
    mime = (mime or '').split(';')[0].strip().lower()
    if data[:5] == b'%PDF-':
        mime = 'application/pdf'
    elif mime in ('', 'application/octet-stream', 'binary/octet-stream'):
        mime = mimetypes.guess_type(name)[0] or 'application/octet-stream'
    if DIRECT.match(mime):
        return 'direct', mime
    if mime in ('text/html', 'application/xhtml+xml'):
        return 'html', mime
    return ('av' if mime.startswith(('audio/', 'video/')) else 'page'), mime


def charset(data):
    """文字コードの指定が無い HTML は，ブラウザが取り違えて文字化けする"""
    if data[:3] == b'\xef\xbb\xbf' or re.search(rb'<meta[^>]+charset|<\?xml[^>]+encoding', data[:4096], re.I):
        return ''
    for enc in ('utf-8', 'cp932', 'euc-jp'):
        try:
            data.decode(enc)
            return {'cp932': 'shift_jis'}.get(enc, enc)
        except UnicodeDecodeError:
            pass
    return 'utf-8'


def _inline(t):
    t = html.escape(re.sub(r'\\([#|*_`\\\[\]])', r'\1', t.replace('&lt;', '<').replace('&gt;', '>').replace('&amp;', '&')))
    t = t.replace('&lt;br&gt;', '<br>')
    t = re.sub(r'!\[([^\]]*)\]\([^)\s]*\)', r'〔画像：\1〕', t)
    t = re.sub(r'\[([^\]]+)\]\((https?://[^)\s]+)\)', r'<a href="\2" target="_blank" rel="noopener noreferrer">\1</a>', t)
    t = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', t)
    return re.sub(r'`([^`]+)`', r'<code>\1</code>', t)


def markdown(t):
    """見出し・箇条書き・表・引用・コードだけの，小さな Markdown"""
    out, para, ls, i = [], [], (t or '').replace('\r\n', '\n').split('\n'), 0

    def flush():
        if para:
            out.append('<p>' + '<br>'.join(_inline(x) for x in para) + '</p>')
            para.clear()

    def cells(ln):
        return [c.strip() for c in re.split(r'(?<!\\)\|', re.sub(r'(?<!\\)\|$', '', re.sub(r'^\|', '', ln.strip())))]
    while i < len(ls):
        ln = ls[i]
        m = re.match(r'(#{1,6})\s+(.*)', ln)
        fence = re.match(r'\s*(`{3,}|~{3,})', ln)
        if fence:
            flush()
            j = next((k for k in range(i + 1, len(ls)) if ls[k].strip().startswith(fence.group(1))), len(ls))
            out.append('<pre>' + html.escape('\n'.join(ls[i + 1:j])) + '</pre>')
            i = j
        elif m:
            flush()
            out.append(f'<h{len(m.group(1))}>{_inline(m.group(2))}</h{len(m.group(1))}>')
        elif ln.lstrip().startswith('|') and i + 1 < len(ls) and re.fullmatch(r'\s*\|?[\s:|-]*-[\s:|-]*', ls[i + 1]):
            flush()
            j = i + 2
            while j < len(ls) and ls[j].lstrip().startswith('|'):
                j += 1
            row = lambda r, tag: '<tr>' + ''.join(f'<{tag}>{_inline(c)}</{tag}>' for c in cells(r)) + '</tr>'
            out.append('<div class="t"><table>' + row(ln, 'th') + ''.join(row(r, 'td') for r in ls[i + 2:j]) + '</table></div>')
            i = j - 1
        elif re.match(r'\s*([-*+]|\d+[.)])\s+', ln):
            flush()
            tag, items = ('ol' if re.match(r'\s*\d', ln) else 'ul'), []
            start = re.match(r'\s*(\d*)', ln).group(1)
            while i < len(ls) and (x := re.match(r'\s*(?:[-*+]|\d+[.)])\s+(.*)', ls[i])):
                items.append(f'<li>{_inline(x.group(1))}</li>')
                i += 1
            out.append(f'<{tag}' + (f' start="{start}"' if tag == 'ol' else '') + '>' + ''.join(items) + f'</{tag}>')
            i -= 1
        elif ln.startswith('>'):
            flush()
            out.append(f'<blockquote>{_inline(ln.lstrip("> "))}</blockquote>')
        elif re.fullmatch(r'\s*([-*_])(\s*\1){2,}\s*', ln):
            flush()
            out.append('<hr>')
        elif ln.strip():
            para.append(ln)
        else:
            flush()
        i += 1
    flush()
    return '\n'.join(out)


def page(mime, name, data):
    ext, note, body = name.lower().rpartition('.')[2] if '.' in name else '', '', ''
    try:
        if ext == 'json' or mime == 'application/json':
            t = body_text.decode(data)
            try:
                t = json.dumps(json.loads(t), ensure_ascii=False, indent=2)
            except ValueError:
                pass
            t = DATA_URI.sub(lambda m: f'〔埋め込みデータ {len(m.group()):,} 字〕', t)
            body, note = '<pre>' + html.escape(t[:MAX_CHARS]) + '</pre>', 'データ（JSON）です．埋め込まれた画像などは省いて表示しています'
        elif mime == 'text/plain' and ext not in ('md', 'markdown', 'csv', 'tsv'):
            t = body_text.decode(data)
            body = '<pre>' + html.escape(t[:MAX_CHARS]) + '</pre>'
        else:
            t = body_text.convert(data, mime, name)
            body = markdown(t[:MAX_CHARS])
            if ext in ('docx', 'xlsx', 'xlsm', 'pptx') or 'officedocument' in mime:
                note = '文字と表だけを取り出した表示です．図や体裁は「⬇ 元のファイル」か「Driveで開く」で見てください'
        if len(t) > MAX_CHARS:
            note += ('．' if note else '') + f'長いので，先頭の {MAX_CHARS:,} 字までを表示しています'
    except Exception as e:
        logging.warning('urls preview %s: %s', name, e)
        body = ''
    if not body:
        note, body = '', '<p>この種類のファイルは，ここでは表示できません．「⬇ 元のファイル」か「Driveで開く」で開いてください．</p>'
    return (f'<!DOCTYPE html><html lang="ja"><head><meta charset="utf-8"><title>{html.escape(name)}</title><style>{CSS}</style></head><body>'
            + (f'<div class="note">{note}</div>' if note else '') + f'<main>{body}</main></body></html>')
