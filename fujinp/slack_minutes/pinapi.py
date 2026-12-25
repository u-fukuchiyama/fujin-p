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
slack_minutes.pinapi - ピンの読み出し口（v2.4 追加）

保存済みチャンネルを「1スレッド＝1ピン」の形で取り出す．既存のルート・表・画面は
変えず，このファイルを足しただけである（読み取り専用）．

【Python から】（同じサイトの他のアプリ．キターレ_管理運営のブリコルールなど）
  from fujinp.slack_minutes import pinapi
  pinapi.list_channels()            → 保存済みチャンネルの一覧
  pinapi.channel_pins(channel_id)   → (pins, message)
  同じサイトの中では HTTP を通さずにこちらを呼ぶ（自分のサイトへの HTTP 呼び出しは
  PythonAnywhere のワーカーを塞ぎ，ログインの受け渡しも要るため）．

【URL で】（Claude や別サイト向け）
  GET /slack_minutes/api/pins/<channel_id>           チャンネルの公開範囲に従う
  GET /slack_minutes/api/pins/<channel_id>?download=1  ファイルとして保存
  返す JSON は export_type = kitare_management_pins で，キターレ_管理運営の
  「持ち込み」にそのまま渡せる．

ピンの決まり（冪等な取り込みのため，取り出すたびに同じ形になるようにしてある）
  key        slack_minutes:<channel_id>:<親の ts>
  title      日付 送信者：親の本文の冒頭
  body_md    親と返信の Markdown（返信は引用）．リアクションは入れない
             （押されるたびに変わり，議事の本質ではないため）
  source_ref すらくみの閲覧画面の相対 URL（#ts= 付き）．ホスト名を含めない
  source_at  スレッドの最新の投稿・編集日時
  pin_at     ピンを代表する日時＝親の投稿日時
"""
import json

from flask import jsonify, request, abort, Response, url_for
from werkzeug.exceptions import HTTPException

from decorators import login_required
from . import slack_minutes_bp
from .routes import (_db, _channel_row, _load_channel_tree, _files_for_channel,
                     _load_users_from_db, _user_cache, _channel_name_resolver,
                     _message_md, _check_channel_access, fmt_datetime,
                     get_jst_now, SHARE_LABELS)
from .mrkdwn import mrkdwn_to_plain

PIN_EXPORT_TYPE = 'kitare_management_pins'
TITLE_LEN = 60


def list_channels():
    """保存済みチャンネルの一覧（公開範囲を問わない．呼び出し側で権限を確かめること）"""
    conn = _db()
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute("""
            SELECT m.channel_id,
                   COALESCE(MAX(c.name), MAX(m.channel_name)) AS name,
                   MAX(c.visibility) AS visibility,
                   SUM(CASE WHEN m.thread_ts IS NULL OR m.thread_ts = m.slack_ts
                            THEN 1 ELSE 0 END) AS parents,
                   MIN(m.posted_at) AS first_at, MAX(m.posted_at) AS last_at
            FROM slack_minutes_messages m
            LEFT JOIN slack_minutes_channels c ON c.channel_id = m.channel_id
            GROUP BY m.channel_id
            ORDER BY name
        """)
        out = []
        for r in cur.fetchall():
            vis = r.get('visibility') or 'private'
            out.append({'channel_id': r['channel_id'], 'name': r['name'],
                        'visibility': vis,
                        'visibility_label': SHARE_LABELS.get(vis, vis),
                        'parents': int(r.get('parents') or 0),
                        'first_at': fmt_datetime(r.get('first_at')),
                        'last_at': fmt_datetime(r.get('last_at'))})
        cur.close()
        return out
    finally:
        conn.close()


def _channel_url(channel_id):
    try:
        return url_for('slack_minutes.channel_view', channel_id=channel_id)
    except Exception:            # リクエストの外から呼ばれたとき
        return f'/slack_minutes/channel/{channel_id}'


def channel_pins(channel_id):
    """チャンネルを 1スレッド＝1ピン にして返す．戻り値 (pins, message)"""
    conn = _db()
    try:
        cur = conn.cursor(dictionary=True)
        ch = _channel_row(cur, channel_id)
        parents, replies = _load_channel_tree(cur, channel_id)
        files = _files_for_channel(cur, channel_id)
        cur.close()
        _load_users_from_db(conn)
        ru = lambda uid: _user_cache.get(uid, uid)
        rc = _channel_name_resolver(conn)
    finally:
        conn.close()
    if not parents:
        raise RuntimeError(f'すらくみにチャンネル {channel_id} の保存済みメッセージがありません')

    base = _channel_url(channel_id)
    pins = []
    for p in parents:
        thread = [p] + replies.get(p['slack_ts'], [])
        parts = []
        for i, r in enumerate(thread):
            row = dict(r, reactions_json=None)          # リアクションは本質に入れない
            md = _message_md(row, files.get(r['slack_ts']), ru, rc,
                             absolute=False, level=3 if i == 0 else 4)
            if i:
                md = '\n'.join('> ' + l if l else '>' for l in md.split('\n'))
            parts.append(md)
        plain = mrkdwn_to_plain(p.get('text') or '', ru, rc).replace('\n', ' ').strip()
        if len(plain) > TITLE_LEN:
            plain = plain[:TITLE_LEN] + '…'
        stamps = [t for r in thread for t in (r.get('posted_at'), r.get('edited_at')) if t]
        pins.append({
            'key': f"slack_minutes:{channel_id}:{p['slack_ts']}",
            'title': f"{fmt_datetime(p.get('posted_at'))[:10]} "
                     f"{p.get('sender_name') or '（不明）'}：{plain or '（本文なし）'}",
            'body_md': '\n\n'.join(parts),
            'source_ref': f"{base}#ts={p['slack_ts']}",
            'source_at': fmt_datetime(max(stamps)) if stamps else None,
            'pin_at': fmt_datetime(p.get('posted_at')) or None,
        })
    nrep = sum(len(v) for v in replies.values())
    return pins, f"すらくみ #{ch['name']}：スレッド {len(pins)} 件（返信 {nrep} 件）を読みました"


@slack_minutes_bp.route('/api/pins/<channel_id>', methods=['GET'])
@login_required
def api_pins(channel_id):
    """チャンネルのピン（kitare_management_pins 形式）．閲覧権はチャンネルの公開範囲に従う"""
    conn = _db()
    try:
        cur = conn.cursor(dictionary=True)
        _check_channel_access(cur, channel_id)
        ch = _channel_row(cur, channel_id)
        cur.close()
    finally:
        conn.close()
    try:
        pins, msg = channel_pins(channel_id)
    except HTTPException:
        raise
    except RuntimeError as e:
        return jsonify({'success': False, 'error': str(e)}), 404
    doc = {'export_type': PIN_EXPORT_TYPE, 'complete': True,
           'note': f"{msg}（すらくみ {fmt_datetime(get_jst_now())} 出力）",
           'source': {'app': 'slack_minutes', 'channel_id': channel_id, 'channel_name': ch['name']},
           'pins': pins}
    if request.args.get('download'):
        from urllib.parse import quote
        fname = f"pins_slack_{ch['name']}_{get_jst_now().strftime('%Y%m%d_%H%M')}.json"
        resp = Response(json.dumps(doc, ensure_ascii=False, indent=2),
                        mimetype='application/json; charset=utf-8')
        resp.headers['Content-Disposition'] = (
            f"attachment; filename=\"pins_slack_{channel_id}.json\"; filename*=UTF-8''{quote(fname)}")
        return resp
    return jsonify(doc)
