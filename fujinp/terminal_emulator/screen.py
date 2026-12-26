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

"""画面の中継：サイトを内側でもう一度呼び出し，応答をエミュレータの URL に合わせて返す

  外側  GET /terminal_emulator/s/<sid>/finder/        admin のセッション
  内側  GET /finder/  （SCRIPT_NAME=/terminal_emulator/s/<sid>）  仮想の人のセッション

内側は空の Context で動かすので，外側のリクエストの g・session とは混ざらない．
url_for の URL には SCRIPT_NAME が付くので，画面の中のリンクはそのままエミュレータの中を指す．
コードに直書きされた /xxx 形の URL は，HTML の属性の書き換えと，頭に差し込む script で直す．
"""

import io
import re
import json
import time
import datetime
import traceback
from contextvars import Context
from urllib.parse import quote, urlsplit

from flask import Response, current_app, render_template, request
from flask.json.tag import TaggedJSONSerializer
from itsdangerous import BadSignature, URLSafeTimedSerializer
from werkzeug.http import parse_cookie
from werkzeug.test import run_wsgi_app

from . import guard

JST = datetime.timezone(datetime.timedelta(hours=9))
STATE_MAX_BYTES = 3800
_IDENTITY_KEYS = ('user_id', 'user_email', 'user_name', 'user_category', 'login_at', 'auth_checked_at')
_DROP_ENV = ('HTTP_COOKIE', 'HTTP_AUTHORIZATION', 'HTTP_ACCEPT_ENCODING', 'HTTP_IF_NONE_MATCH',
             'HTTP_IF_MODIFIED_SINCE', 'HTTP_IF_MATCH', 'HTTP_IF_UNMODIFIED_SINCE', 'HTTP_IF_RANGE',
             'REQUEST_URI', 'RAW_URI', 'CONTENT_TYPE',
             'wsgi.file_wrapper')          # サーバ専用の送り出し方は内側では使えない
_DROP_HEADERS = frozenset({'set-cookie', 'content-length', 'etag', 'last-modified', 'expires', 'cache-control',
                           'connection', 'transfer-encoding', 'x-frame-options', 'referrer-policy'})
_META_REFERRER_RE = re.compile(r'<meta\b[^>]*\bname\s*=\s*["\']?referrer\b[^>]*>', re.I)
_REFERRER_ATTR_RE = re.compile(r'\sreferrerpolicy\s*=\s*(?:"[^"]*"|\'[^\']*\')', re.I)
_HEAD_RE = re.compile(r'<head\b[^>]*>', re.I)
_HTML_RE = re.compile(r'<html\b[^>]*>', re.I)


def prefix_of(sid):
    from flask import url_for
    return url_for('terminal_emulator.screen_root', sid=sid).rstrip('/')


# ============================================================
# 内側のセッション（フラッシュなど）と転送の記録
#   エミュレータの URL の下だけに届く Cookie に，本人の情報を除いて持つ
# ============================================================

def _state_serializer():
    return URLSafeTimedSerializer(current_app.secret_key, salt='terminal-emulator-state',
                                  serializer=TaggedJSONSerializer())


def _load_state(sid):
    raw = request.cookies.get('temu_' + sid)
    if raw:
        try:
            st = _state_serializer().loads(raw, max_age=86400)
            return dict(st.get('s') or {}), list(st.get('r') or [])
        except (BadSignature, AttributeError):
            pass
    return {}, []


def _inner_cookie(app, inner, persona):
    data = dict(inner)
    data.update({
        'user_id': guard.VIRTUAL_USER_ID, 'user_email': guard.VIRTUAL_EMAIL,
        'user_name': guard.VIRTUAL_NAME, 'user_category': persona['c'],
        'login_at': datetime.datetime.now(JST).strftime('%Y-%m-%d %H:%M:%S'),
        'auth_checked_at': time.time(),
    })
    ser = app.session_interface.get_signing_serializer(app)
    if ser is None:
        raise RuntimeError('SECRET_KEY が設定されていません')
    return f"{app.config['SESSION_COOKIE_NAME']}={ser.dumps(data)}"


def _read_inner_cookie(app, headers, inner):
    """内側の応答がセッションを変えていたら，その中身を返す"""
    name = app.config['SESSION_COOKIE_NAME']
    for k, v in headers:
        if k.lower() != 'set-cookie' or not v.startswith(name + '='):
            continue
        val = parse_cookie(v.split(';', 1)[0]).get(name) or ''
        try:
            data = app.session_interface.get_signing_serializer(app).loads(val) if val else {}
        except BadSignature:
            data = {}
        return {k2: v2 for k2, v2 in data.items() if k2 not in _IDENTITY_KEYS}
    return inner


# ============================================================
# URL の付け替え
# ============================================================

def _to_inner_url(url, prefix, host):
    """サイト内の URL をエミュレータの中の URL にする．外部サイトなら None"""
    p = urlsplit(url)
    if p.scheme and p.scheme not in ('http', 'https'):
        return None
    if p.netloc and p.netloc.lower() != host.lower():
        return None
    path = p.path
    if not path.startswith('/'):
        return url
    if path.startswith(prefix + '/static/'):
        path = path[len(prefix):]
    elif not path.startswith('/static/') and path != prefix and not path.startswith(prefix + '/'):
        path = prefix + path
    return path + ('?' + p.query if p.query else '') + ('#' + p.fragment if p.fragment else '')


def _rewrite_html(text, prefix, host, meta):
    root = r'(?:https?://' + re.escape(host) + r')?'
    attr_re = re.compile(r'(\b(?:href|src|action|formaction|poster)\s*=\s*)(["\'])(' + root + r'/(?!/)[^"\']*)\2', re.I)

    def _sub(m):
        return m.group(1) + m.group(2) + (_to_inner_url(m.group(3), prefix, host) or m.group(3)) + m.group(2)

    text = attr_re.sub(_sub, text)
    text = text.replace(prefix + '/static/', '/static/')
    text = _REFERRER_ATTR_RE.sub('', _META_REFERRER_RE.sub('', text))
    shim = render_template('terminal_emulator/shim.html', prefix=prefix, meta=meta)
    m = _HEAD_RE.search(text) or _HTML_RE.search(text)
    if m:
        return text[:m.end()] + shim + text[m.end():]
    m = re.match(r'\s*<!doctype[^>]*>', text, re.I)
    at = m.end() if m else 0
    return text[:at] + shim + text[at:]


# ============================================================
# 中継
# ============================================================

def _notice(title, body, prefix, meta, status, detail=None, link=None):
    html = render_template('terminal_emulator/notice.html', title=title, body=body, detail=detail, link=link,
                           prefix=prefix, meta=meta)
    return Response(html, status=status, mimetype='text/html')


def _wants_json():
    return (request.is_json or request.headers.get('X-Requested-With') == 'XMLHttpRequest'
            or 'application/json' in (request.headers.get('Accept') or '')
            or request.headers.get('Sec-Fetch-Mode', 'navigate') != 'navigate')


def _finish(resp, prefix, sid, meta, before=None, after=None):
    resp.headers['Cache-Control'] = 'no-store'
    resp.headers['Referrer-Policy'] = 'same-origin'      # はみ出しの検出に Referer を使う
    resp.headers['X-Frame-Options'] = 'SAMEORIGIN'
    # フォームの送信先を，ブラウザの側でもエミュレータの中に限る（アプリの CSP があれば両方が効く）
    resp.headers.add('Content-Security-Policy', f'form-action {request.host}{prefix}/')
    resp.headers['X-Terminal-Emulator'] = quote(json.dumps(meta, ensure_ascii=False))
    if after is not None and after != before:
        raw = _state_serializer().dumps({'s': after[0], 'r': after[1]})
        if len(raw) > STATE_MAX_BYTES:
            raw = _state_serializer().dumps({'s': {}, 'r': []})
        resp.set_cookie('temu_' + sid, raw, path=prefix, httponly=True, samesite='Lax',
                        secure=bool(current_app.config.get('SESSION_COOKIE_SECURE')))
    return resp


def relay(sid, persona):
    app = current_app._get_current_object()
    prefix = prefix_of(sid)
    host = request.host
    path = (request.script_root + request.path)[len(prefix):] or '/'
    shown = path + ('?' + request.query_string.decode('utf-8', 'replace') if request.query_string else '')
    meta = {'method': request.method, 'path': shown, 'endpoint': None, 'status': 403,
            'blocked': [], 'asked': [], 'via': []}

    if path.startswith('/static/'):
        return Response(status=302, headers={'Location': '/static/' + quote(path[8:])})

    if request.method not in ('GET', 'HEAD'):
        msg = '端末エミュレータでは書き込みを行いません'
        meta['blocked'] = [f'{request.method} {path}']
        if _wants_json():
            r = Response(json.dumps({'success': False, 'ok': False, 'error': msg, 'message': msg},
                                    ensure_ascii=False), status=403, mimetype='application/json')
        else:
            r = _notice('書き込みを止めました', f'{request.method} {path} への送信は行っていません．画面遷移と閲読だけができます．',
                        prefix, meta, 403)
        return _finish(r, prefix, sid, meta)

    if not guard.armed():
        return _finish(_notice('エミュレートできません',
                               '書き込みの歯止めが外れています．サイトを Reload してからやり直してください．',
                               prefix, meta, 503), prefix, sid, meta)

    inner, via = _load_state(sid)
    before = (dict(inner), list(via))
    emu = guard.Emulation(persona['c'], persona['g'])

    env = {k: v for k, v in request.environ.items()
           if k not in _DROP_ENV and not k.startswith(('werkzeug.', 'flask.'))}
    env.update({'SCRIPT_NAME': prefix, 'PATH_INFO': path.encode('utf-8').decode('latin-1'),
                'HTTP_COOKIE': _inner_cookie(app, inner, persona),
                'wsgi.input': io.BytesIO(b''), 'CONTENT_LENGTH': '0'})
    if env.get('HTTP_REFERER'):
        env['HTTP_REFERER'] = env['HTTP_REFERER'].replace(prefix, '', 1)

    def _call():
        guard.EMU.set(emu)
        body, status, headers = run_wsgi_app(app.wsgi_app, env, buffered=True)
        try:
            return b''.join(body), int(str(status).split(' ', 1)[0]), list(headers)
        finally:
            if hasattr(body, 'close'):
                body.close()

    try:
        body, status, headers = Context().run(_call)
    except Exception as e:
        app.logger.exception('terminal_emulator: %s', path)
        meta.update(status=500, endpoint=emu.endpoint, blocked=emu.blocked, asked=emu.asked, via=via)
        return _finish(_notice('アプリの中でエラーが起きました', f'{type(e).__name__}: {e}', prefix, meta, 500,
                               detail=traceback.format_exc()), prefix, sid, meta, before, (inner, []))

    meta.update(status=status, endpoint=emu.endpoint, blocked=emu.blocked, asked=emu.asked)
    after_inner = _read_inner_cookie(app, headers, inner)
    hdr = {k.lower(): v for k, v in headers}

    # 転送：サイト内ならエミュレータの中へ，外部なら止める
    if status in (301, 302, 303, 307, 308) and hdr.get('location'):
        loc = _to_inner_url(hdr['location'], prefix, host)
        if loc is None:
            return _finish(_notice('外部サイトへの移動を止めました', 'この画面は外部サイトへ移動します．',
                                   prefix, meta, 200, link=hdr['location']),
                           prefix, sid, meta, before, (after_inner, []))
        via = (via + [{k: meta[k] for k in ('path', 'endpoint', 'status', 'asked', 'blocked')}])[-6:]
        r = Response(status=302, headers={'Location': loc})
        return _finish(r, prefix, sid, meta, before, (after_inner, via))

    out = [(k, v) for k, v in headers if k.lower() not in _DROP_HEADERS]
    ctype = hdr.get('content-type', '')
    is_page = ctype.lower().startswith('text/html') and 'attachment' not in hdr.get('content-disposition', '').lower()
    if is_page and request.method == 'GET':
        meta['via'] = via
        text = _rewrite_html(body.decode('utf-8', 'replace'), prefix, host, meta)
        out = [(k, v) for k, v in out if k.lower() != 'content-type'] + [('Content-Type', 'text/html; charset=utf-8')]
        return _finish(Response(text, status=status, headers=out), prefix, sid, meta, before, (after_inner, []))
    return _finish(Response(body, status=status, headers=out), prefix, sid, meta, before, (after_inner, via))
