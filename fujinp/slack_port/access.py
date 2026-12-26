# SPDX-FileCopyrightText: 2024-2026 Toyoaki Nishida
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# This file is part of FUJIN-P.
# Copyright (C) 2024-2026 Toyoaki Nishida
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

"""
slack_port.access — 登録されたアプリのための読み取りの口（2026-12-20）

番号で預かるチャンネルの外も読むアプリ（すらくみのように，ワークスペースのチャンネルを
一覧から選んで丸ごと保存するもの）のための口．トークンは Slack_port の内側に置いたまま，
決まった読み取りのメソッドだけを中継し，どのアプリがいつ読んだかを Slack_port に残す．

    from ..slack_port import api as port

    port.register('slack_minutes', 'すらくみ（Slack議事録）', bot='FujinpBot')
    r = port.call('slack_minutes', 'conversations_history', channel='C…', limit=200)
    if r['ok']:
        data = r['data']                     # Slack の応答（dict）
    else:
        r['error'], r['code'], r.get('retry_after')   # 日本語の文，Slack のエラーコード，待つ秒数
    f = port.fetch_file('slack_minutes', url_private_download, max_bytes=200 * 1024 * 1024)

使えるメソッドは READ_METHODS だけ（読み取り専用）．投稿は notify を使う．
register していないアプリは使えない（notify と同じ）．
把握のしかた：
  - どのアプリも，使うたびに slack_port_apps.last_used_at が進む（1分に1回まで書く）．
  - ログが ON のアプリは，slack_port_reads に「日 × メソッド × Bot」ごとの回数・失敗数・最後の時刻を足していく．
    （読み取りは1回の保存で数百回になるので，1回1行ではなく日ごとに数える）
どの関数も例外を投げず，{'ok': bool, ...} を返す．
"""
import datetime
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import notify as _n

READ_METHODS = ('auth_test', 'conversations_list', 'conversations_info',
                'conversations_history', 'conversations_replies', 'users_info')
FILE_HOSTS = ('files.slack.com', 'slack-files.com')     # トークンを付けて送ってよい相手

_LOCK = threading.Lock()
_touched = {}            # app -> 最後に last_used_at を書いた time.time()
_logflag = {}            # app -> (読んだ time.time(), log_on)
_TOUCH_EVERY = 60
_LOGFLAG_TTL = 60


def _api():
    from . import api
    return api


def _log_on(app):
    hit = _logflag.get(app)
    if hit and time.time() - hit[0] < _LOGFLAG_TTL:
        return hit[1]
    row = _n._app_row(app) or {}
    on = bool(row.get('log_on'))
    _logflag[app] = (time.time(), on)
    return on


def _note(app, method, bot, ok):
    """使ったことを残す．失敗しても呼び出しの結果には影響しない"""
    now = time.time()
    with _LOCK:
        due = now - _touched.get(app, 0) >= _TOUCH_EVERY
        if due:
            _touched[app] = now
    if due:
        _n._touch(app)
    try:
        if _log_on(app):
            _n._q("INSERT INTO slack_port_reads (app_name, day, method, bot, n, n_err, last_at) "
                  "VALUES (%s,%s,%s,%s,1,%s,%s) ON DUPLICATE KEY UPDATE n=n+1, n_err=n_err+VALUES(n_err), "
                  "last_at=VALUES(last_at)",
                  (app, _n._now().date(), method, bot or '', 0 if ok else 1, _n._now()))
    except Exception as e:
        logging.warning("slack_port reads log %s: %s", app, e)


def _check(app, bot):
    """(bot, None) または (None, エラー文)"""
    if app not in _n._REGISTRY:
        return None, f'アプリ「{app}」は Slack_port に登録されていません（register を呼んでください）'
    bot = bot or (_n._REGISTRY[app] or {}).get('bot')
    if not bot:
        return None, 'Bot が指定されていません（register の bot か，呼び出しの bot で指定してください）'
    return bot, None


def call(app, method, bot=None, **kw):
    """登録されたアプリとして，読み取りのメソッドを1回呼ぶ．
       戻り値 {'ok', 'data'（Slack の応答 dict）, 'error', 'code'（Slack のエラーコード）,
               'needed'（missing_scope のとき）, 'retry_after'（回数制限のとき）}"""
    api = _api()
    out = {'ok': False, 'data': None, 'error': None, 'code': None}
    if method not in READ_METHODS:
        out['error'] = f'{method} は Slack_port の読み取りの口では使えません'
        return out
    bot, err = _check(app, bot)
    if err:
        out['error'] = err
        return out
    client, err = api._client(bot)
    if client is None:
        out['error'] = err
        _note(app, method, bot, False)
        return out
    try:
        r = api._call(client, method, **kw)
        out.update(ok=True, data=dict(r.data) if hasattr(r, 'data') else dict(r))
    except api.RateLimited as e:
        out.update(code='ratelimited', retry_after=e.retry_after,
                   error=f'Slack の回数制限に当たりました（{e.retry_after} 秒待ってください）')
    except api.SlackApiError as e:
        try:
            code = e.response.get('error', str(e))
            needed = e.response.get('needed')
        except Exception:
            code, needed = str(e), None
        out.update(code=code, needed=needed, error=api._ERROR_JA.get(code, f'Slack のエラー: {code}'))
        if code == 'ratelimited':
            try:
                out['retry_after'] = int(e.response.headers.get('Retry-After', 30))
            except Exception:
                out['retry_after'] = 30
    except Exception as e:
        out['error'] = f'Slack を読めませんでした: {e}'
    _note(app, method, bot, out['ok'])
    return out


def fetch_file(app, url, bot=None, max_bytes=200 * 1024 * 1024, timeout=60):
    """登録されたアプリとして，Slack の添付ファイル（url_private_download）を取ってくる．
       トークンは Slack のファイルのホストにだけ付ける．
       戻り値 {'ok', 'data'（bytes）, 'content_type', 'status'（HTTP の番号．失敗時），'error'，
               'retry_after'（HTTP 429 のとき，待つ秒数）}"""
    out = {'ok': False, 'data': None, 'content_type': '', 'status': None, 'error': None}
    bot, err = _check(app, bot)
    if err:
        out['error'] = err
        return out
    host = (urllib.parse.urlparse(url or '').hostname or '').lower()
    if not url or not url.startswith('https://') or not any(host == h or host.endswith('.' + h) for h in FILE_HOSTS):
        out['error'] = 'Slack のファイルの URL ではありません'
        return out
    token = _api()._bot_tokens().get(bot)
    if not token:
        out['error'] = f'Bot「{bot}」は config.py の SLACK_BOTS にありません'
        _note(app, 'files', bot, False)
        return out
    req = urllib.request.Request(url, headers={'Authorization': f'Bearer {token}',
                                               'User-Agent': 'FUJIN-P slack_port'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            out['content_type'] = resp.headers.get('Content-Type', '')
            data = resp.read(max_bytes + 1)
        if len(data) > max_bytes:
            out['error'] = 'サイズ上限超過'
        else:
            out.update(ok=True, data=data)
    except urllib.error.HTTPError as e:
        out.update(status=e.code, error=f'HTTP {e.code}')
        if e.code == 429:                     # 回数制限：呼び出し側が待って取り直せるように秒数を返す
            try:
                out['retry_after'] = int(e.headers.get('Retry-After', 30))
            except Exception:
                out['retry_after'] = 30
    except Exception as e:
        out['error'] = str(e)[:500]
    _note(app, 'files', bot, out['ok'])
    return out


def read_rows(app_name, limit=200):
    """読み取りの記録（日 × メソッド × Bot）を新しい日から．戻り値 (行, 合計回数)"""
    limit = max(1, min(int(limit), 1000))
    rows = _n._q("SELECT * FROM slack_port_reads WHERE app_name=%s ORDER BY day DESC, method LIMIT %s",
                 (app_name, limit), 'all')
    total = _n._q("SELECT COALESCE(SUM(n),0) AS n FROM slack_port_reads WHERE app_name=%s",
                  (app_name,), 'one')['n']
    return rows, int(total or 0)
