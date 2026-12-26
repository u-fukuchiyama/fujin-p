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

"""
agenda_minutes - ルート定義（試作版 v0.1，2026-12-22）
ぎじー

議事録はもともと均質でも整理されてもいない，という前提に立つ．
いったんコレクターが，いろいろなソースから議事次第／議事録のソーステキストを由来つきで
ピンナップに書き込み，それを根拠資料として議事録台帳を作る．

コレクター（キターレ_管理運営のブリコルールと同じ仕組み）
  builtin（組み込み）… このアプリの中の関数が読む（ふぁいんだの議事録 finder_minutes など）
  app（アプリ）………… 別のアプリの pinapi.py が COLLECTOR（または BRICOLEUR）と pins() を持っていれば，
                       そのアプリを1人のコレクターとして登録して動かす（キターレのブリコルールアプリもそのまま使える）
  slack（すらくみ）…… FujinBot を入れた Slack の委員会チャンネルを，すらくみに保存したものから
                       1スレッド＝1ピン で読む（すらくみの pinapi を同じサイトの中で直接呼ぶ）
  external（持ち込み）… Claude などが外で作った JSON（agenda_minutes_pins）を取り込む
ピンナップ
  ピンは（コレクター，キー）で1つに決まる．本質（題名・出所・本文）の指紋を比べて，
  同じなら確認時刻だけ，違えば版を残して書き換え，無ければ足す（冪等）．
  「全部を見た」実行で出てこなかったピンは「見当たらない」にする（消さない）．
議事録台帳
  帯＝委員会1つ．回は開催日時の順に連なり，ここが正本．画面は構造フロー（通し読み）と台帳（1回1行）．
  委員会が年度によって置かれたり置かれなかったりすることは，帯に年度を持たせないことで吸収する．
  回と根拠のピンは多対多（agenda_minutes_evidence）．
  Claude による紐づけは，ピンナップを JSON で書き出して Claude が委員会と開催日に振り分け，
  その結果を帯の JSON（agenda_minutes_bands．各回に根拠のピンを書ける）で取り込む．

権限
  admin（users.category='admin'）… すべて．帯の定義と権限，コレクター，ピンナップ，入出力
  それ以外 ………………………………… 帯ごとに agenda_minutes_band_access で許された帯を閲覧／編集する．
                                      ピンナップは全学の生のソースなので admin だけが見る．
                                      根拠のピンの題名も admin にだけ見せる
日時は DB に JST の DATETIME で持つ．並び順は優先順位数（小数点以下2桁，小さい順）．
"""
import collections
import datetime
import hashlib
import json
import logging
import re as _re
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse

from pytz import timezone
from flask import (
    render_template, request, session, redirect, url_for, abort, flash, Response, g
)
from markupsafe import Markup, escape
import mysql.connector

from auth import redirect_to_dashboard
from db import DatabaseConfig
from decorators import login_required
from ..user_groups.utils import user_is_in_group

from . import agenda_minutes_bp as bp

JST = timezone('Asia/Tokyo')
APP = 'agenda_minutes'

BAND_KINDS = {'group': 'ユーザグループ', 'category': 'カテゴリ'}
PIN_STATUSES = {'active': '現役', 'missing': '見当たらない'}
COL_KINDS = {'builtin': '組み込み', 'app': 'アプリ', 'slack': 'すらくみ', 'external': '持ち込み'}
SLACK_KEY = 'slack:'     # すらくみ型のキーは slack:<channel_id>
APP_KEY = 'app:'         # アプリ型のキーは app:<app_name>
BANDS_TYPE = 'agenda_minutes_bands'
PINS_TYPE = 'agenda_minutes_pins'
BANDS_TYPES_OK = (BANDS_TYPE, 'kitare_management_bands')   # キターレの会議台帳の書き出しもそのまま読める
PINS_TYPES_OK = (PINS_TYPE, 'kitare_management_pins')
FINDER_TABLE = 'finder_minutes'
SEARCH_LIMIT = 300
SNIPPET = 60
TERM_MAX = 100
LEDGER_MAX = 1000
FLOW_FY_FROM = 2016      # 構造フローの年度の既定（開学の年度から）

# ────────────────────────────────────────────
# 表（アプシャの tables[] と同じ DDL．取り込み漏れに備えて初回アクセスでも作る）
# ────────────────────────────────────────────
_C = 'COLLATE utf8mb4_unicode_ci'
_T = ') ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci'
DDL = {
    'agenda_minutes_bands': f"""CREATE TABLE IF NOT EXISTS `agenda_minutes_bands` (
  `id` int NOT NULL AUTO_INCREMENT,
  `name` varchar(200) {_C} NOT NULL,
  `priority` decimal(8,2) NOT NULL DEFAULT '100.00',
  `note` varchar(500) {_C} DEFAULT NULL,
  `updated_by` int DEFAULT NULL,
  `created_at` datetime DEFAULT NULL,
  `updated_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_agmin_band_name` (`name`)
{_T}""",
    'agenda_minutes_band_access': f"""CREATE TABLE IF NOT EXISTS `agenda_minutes_band_access` (
  `id` int NOT NULL AUTO_INCREMENT,
  `band_id` int NOT NULL,
  `principal_kind` varchar(16) {_C} NOT NULL DEFAULT 'group',
  `principal_name` varchar(128) {_C} NOT NULL,
  `can_edit` tinyint(1) NOT NULL DEFAULT '0',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_agmin_band_access` (`band_id`,`principal_kind`,`principal_name`)
{_T}""",
    'agenda_minutes_minutes': f"""CREATE TABLE IF NOT EXISTS `agenda_minutes_minutes` (
  `id` int NOT NULL AUTO_INCREMENT,
  `band_id` int NOT NULL,
  `held_at` datetime NOT NULL,
  `source_url` text {_C},
  `note` varchar(500) {_C} DEFAULT NULL,
  `body_md` longtext {_C},
  `updated_by` int DEFAULT NULL,
  `created_at` datetime DEFAULT NULL,
  `updated_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_agmin_minutes_band` (`band_id`,`held_at`)
{_T}""",
    'agenda_minutes_collectors': f"""CREATE TABLE IF NOT EXISTS `agenda_minutes_collectors` (
  `id` int NOT NULL AUTO_INCREMENT,
  `ckey` varchar(64) {_C} NOT NULL,
  `name` varchar(128) {_C} NOT NULL,
  `kind` varchar(16) {_C} NOT NULL DEFAULT 'external',
  `description` varchar(500) {_C} DEFAULT NULL,
  `source_desc` varchar(500) {_C} DEFAULT NULL,
  `ignore_patterns` text {_C},
  `priority` decimal(8,2) NOT NULL DEFAULT '100.00',
  `is_active` tinyint(1) NOT NULL DEFAULT '1',
  `last_run_at` datetime DEFAULT NULL,
  `created_at` datetime DEFAULT NULL,
  `updated_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_agmin_col_key` (`ckey`)
{_T}""",
    'agenda_minutes_collector_runs': f"""CREATE TABLE IF NOT EXISTS `agenda_minutes_collector_runs` (
  `id` int NOT NULL AUTO_INCREMENT,
  `collector_id` int NOT NULL,
  `mode` varchar(16) {_C} NOT NULL DEFAULT 'run',
  `complete` tinyint(1) NOT NULL DEFAULT '0',
  `started_at` datetime DEFAULT NULL,
  `finished_at` datetime DEFAULT NULL,
  `n_new` int NOT NULL DEFAULT '0',
  `n_changed` int NOT NULL DEFAULT '0',
  `n_same` int NOT NULL DEFAULT '0',
  `n_missing` int NOT NULL DEFAULT '0',
  `n_back` int NOT NULL DEFAULT '0',
  `run_by` int DEFAULT NULL,
  `message` varchar(500) {_C} DEFAULT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_agmin_col_runs` (`collector_id`,`started_at`)
{_T}""",
    'agenda_minutes_pins': f"""CREATE TABLE IF NOT EXISTS `agenda_minutes_pins` (
  `id` int NOT NULL AUTO_INCREMENT,
  `collector_id` int NOT NULL,
  `pin_key` varchar(255) {_C} NOT NULL,
  `title` varchar(500) {_C} NOT NULL,
  `body_md` longtext {_C},
  `source_ref` text {_C},
  `source_at` datetime DEFAULT NULL,
  `pin_at` datetime DEFAULT NULL,
  `pin_at_manual` tinyint(1) NOT NULL DEFAULT '0',
  `note_md` text {_C},
  `note_by` int DEFAULT NULL,
  `note_at` datetime DEFAULT NULL,
  `essence_hash` char(64) {_C} NOT NULL,
  `status` varchar(16) {_C} NOT NULL DEFAULT 'active',
  `rev` int NOT NULL DEFAULT '1',
  `first_run_id` int DEFAULT NULL,
  `last_run_id` int DEFAULT NULL,
  `created_at` datetime DEFAULT NULL,
  `changed_at` datetime DEFAULT NULL,
  `confirmed_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_agmin_pin_key` (`collector_id`,`pin_key`),
  KEY `idx_agmin_pin_status` (`status`),
  KEY `idx_agmin_pin_at` (`pin_at`)
{_T}""",
    'agenda_minutes_pin_revisions': f"""CREATE TABLE IF NOT EXISTS `agenda_minutes_pin_revisions` (
  `id` int NOT NULL AUTO_INCREMENT,
  `pin_id` int NOT NULL,
  `rev` int NOT NULL,
  `title` varchar(500) {_C} NOT NULL,
  `body_md` longtext {_C},
  `source_ref` text {_C},
  `source_at` datetime DEFAULT NULL,
  `essence_hash` char(64) {_C} NOT NULL,
  `recorded_at` datetime DEFAULT NULL,
  `run_id` int DEFAULT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_agmin_pin_rev` (`pin_id`,`rev`)
{_T}""",
    'agenda_minutes_evidence': f"""CREATE TABLE IF NOT EXISTS `agenda_minutes_evidence` (
  `id` int NOT NULL AUTO_INCREMENT,
  `minute_id` int NOT NULL,
  `pin_id` int NOT NULL,
  `created_by` int DEFAULT NULL,
  `created_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_agmin_evidence` (`minute_id`,`pin_id`),
  KEY `idx_agmin_evidence_pin` (`pin_id`)
{_T}""",
}
OWN_TABLES = list(DDL.keys())


# ────────────────────────────────────────────
# 共通
# ────────────────────────────────────────────

def now_jst():
    return datetime.datetime.now(JST).replace(tzinfo=None, microsecond=0)


def current_fy():
    n = now_jst()
    return n.year if n.month >= 4 else n.year - 1


def fy_of(v):
    return v.year if v.month >= 4 else v.year - 1


def s_dt(v):
    if not v:
        return ''
    if isinstance(v, str):
        return v
    if isinstance(v, datetime.datetime):
        return v.strftime('%Y-%m-%d %H:%M')
    return v.isoformat()


def s_ts(v):
    """楽観ロックの照合用（秒まで）"""
    if not v:
        return ''
    if isinstance(v, str):
        return v
    return v.strftime('%Y-%m-%d %H:%M:%S')


def s_date(v):
    if not v:
        return ''
    if isinstance(v, str):
        return v[:10]
    if isinstance(v, datetime.datetime):
        v = v.date()
    return v.isoformat()


def s_num(v):
    if v is None:
        return ''
    if isinstance(v, Decimal):
        return f'{v:.2f}'
    return str(v)


def held_label(v):
    """開催日時の見せ方：時刻が 0:00 なら日付だけ．秒は見せない（同じ日時の回を並べ分けるためだけに使う）"""
    if not v:
        return ''
    if isinstance(v, datetime.datetime):
        return v.strftime('%Y-%m-%d') if (v.hour, v.minute) == (0, 0) else v.strftime('%Y-%m-%d %H:%M')
    return str(v)


def _conn(db='default'):
    cfg = DatabaseConfig.fujinp() if db == 'fujinp' else DatabaseConfig.default()
    return mysql.connector.connect(**cfg)


def q(sql, args=(), db='default', one=False):
    conn = _conn(db)
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute(sql, args)
        rows = cur.fetchall()
        cur.close()
        return (rows[0] if rows else None) if one else rows
    finally:
        conn.close()


def x(sql, args=()):
    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute(sql, args)
        conn.commit()
        last = cur.lastrowid
        cur.close()
        return last
    finally:
        conn.close()


def table_exists(name, db='default'):
    try:
        r = q("SELECT COUNT(*) AS n FROM information_schema.tables "
              "WHERE table_schema = DATABASE() AND table_name = %s", (name,), db=db, one=True)
        return bool(r and r['n'])
    except Exception:
        return False


_schema_ready = False


def ensure_schema():
    global _schema_ready
    if _schema_ready:
        return
    conn = _conn()
    try:
        cur = conn.cursor()
        for t in OWN_TABLES:
            cur.execute(DDL[t])
        conn.commit()
        cur.close()
        _schema_ready = True
    except Exception as e:
        logging.error('agenda_minutes ensure_schema: %s', e)
    finally:
        conn.close()


def clean_url(v):
    """http(s) の URL か，このサイトの中のパス（/ で始まる）だけを受け付ける．ほかは None"""
    v = (v or '').strip()
    if not v:
        return None
    if v.startswith('/') and not v.startswith('//'):
        return v
    try:
        return v if urlparse(v).scheme in ('http', 'https') else None
    except ValueError:
        return None


def parse_priority(v, default='100.00'):
    try:
        return Decimal(str(v if v is not None else '').strip() or default).quantize(Decimal('0.01'))
    except (InvalidOperation, ValueError):
        return Decimal(default)


def parse_int(v):
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None


def parse_datetime(v):
    v = (v or '').strip().replace('T', ' ')
    if not v:
        return None
    for fmt in ('%Y-%m-%d %H:%M', '%Y-%m-%d %H:%M:%S', '%Y-%m-%d'):
        try:
            return datetime.datetime.strptime(v, fmt)
        except ValueError:
            pass
    return None


def parse_ids(text):
    """「12, 15 20」のような並びから整数の id の並びを取り出す（順序を保ち，重なりは除く）"""
    out = []
    for t in _re.split(r'[\s,，、]+', (text or '').translate(str.maketrans('０１２３４５６７８９', '0123456789'))):
        if t.isdigit() and int(t) not in out:
            out.append(int(t))
    return out


def _md(text):
    from markdown_converter import process_markdown_for_preview
    return process_markdown_for_preview(text) if text else ''


def _plain_head(md, n=80):
    t = _re.sub(r'[#>*`_\[\]|-]+', ' ', md or '')
    t = _re.sub(r'\s+', ' ', t).strip()
    return t[:n] + ('…' if len(t) > n else '')


def _like(word):
    return '%' + word.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'


def _back(default):
    back = request.form.get('back') or default
    return back if back.startswith('/') and not back.startswith('//') else default


# ────────────────────────────────────────────
# 権限
# ────────────────────────────────────────────

def _category(uid):
    r = q("SELECT category FROM users WHERE id = %s", (uid,), one=True)
    return r['category'] if r else None


def _in_group(uid, name):
    try:
        return bool(user_is_in_group(uid, name))
    except Exception as e:
        logging.warning('agenda_minutes user_is_in_group(%s): %s', name, e)
        return False


def _ctx():
    """(user_id, admin か)．1リクエストに1回だけ判定する"""
    uid = session.get('user_id')
    if getattr(g, 'agmin_uid', None) != uid:
        g.agmin_uid = uid
        g.agmin_cat = _category(uid) if uid else None
        g.agmin_admin = g.agmin_cat == 'admin'
    return uid, g.agmin_admin


def is_admin():
    return _ctx()[1]


def band_perms():
    """{帯 id: 'edit' | 'view'}．1リクエストに1回だけ数える"""
    if hasattr(g, 'agmin_band_perms'):
        return g.agmin_band_perms
    uid, admin = _ctx()
    out = {}
    if admin:
        out = {b['id']: 'edit' for b in q("SELECT id FROM agenda_minutes_bands")}
    elif uid:
        cat, cache = g.agmin_cat, {}
        for a in q("SELECT band_id, principal_kind, principal_name, can_edit FROM agenda_minutes_band_access"):
            if a['principal_kind'] == 'category':
                hit = cat is not None and cat == a['principal_name']
            else:
                if a['principal_name'] not in cache:
                    cache[a['principal_name']] = _in_group(uid, a['principal_name'])
                hit = cache[a['principal_name']]
            if hit:
                if a['can_edit']:
                    out[a['band_id']] = 'edit'
                else:
                    out.setdefault(a['band_id'], 'view')
    g.agmin_band_perms = out
    return out


def _deny(msg='このページを開く権限がありません'):
    return render_template('agenda_minutes/deny.html', msg=msg), 403


def _require_admin():
    if not is_admin():
        return _deny('この画面は admin だけが使えます')
    return None


@bp.before_request
def _guard():
    """ログイン必須．書き込み（POST）は同一オリジンだけ受け付ける"""
    if request.endpoint == f'{APP}.return_to_fujin':
        return None
    if 'user_id' not in session:
        return redirect(url_for('auth.login', next=request.url))
    if request.method == 'POST':
        src = request.headers.get('Origin') or request.headers.get('Referer') or ''
        if src and urlparse(src).netloc != request.host:
            abort(403)
    ensure_schema()
    return None


@bp.context_processor
def _inject():
    try:
        return {'agmin_admin': is_admin()}
    except Exception:
        return {'agmin_admin': False}


@bp.app_template_filter('agmin_mark')
def agmin_mark(text, terms):
    """HTML エスケープしてから検索語を <mark> で囲む"""
    text = text or ''
    terms = [t for t in (terms or []) if t]
    if not terms:
        return escape(text)
    pat = _re.compile('|'.join(_re.escape(t) for t in sorted(terms, key=len, reverse=True)))
    out, pos = [], 0
    for m in pat.finditer(text):
        out.append(str(escape(text[pos:m.start()])))
        out.append('<mark>' + str(escape(m.group(0))) + '</mark>')
        pos = m.end()
    out.append(str(escape(text[pos:])))
    return Markup(''.join(out))


@bp.route('/return_to_fujin')
def return_to_fujin():
    return redirect_to_dashboard()


# ────────────────────────────────────────────
# 議事録台帳（帯）
# ────────────────────────────────────────────

def bands_visible():
    perms = band_perms()
    if not perms:
        return []
    rows = q("SELECT b.id, b.name, b.priority, b.note, COUNT(m.id) AS n FROM agenda_minutes_bands b "
             "LEFT JOIN agenda_minutes_minutes m ON m.band_id = b.id GROUP BY b.id, b.name, b.priority, b.note "
             "ORDER BY b.priority, b.id")
    return [{'id': r['id'], 'name': r['name'], 'note': r['note'] or '', 'n': r['n'], 'perm': perms[r['id']]}
            for r in rows if r['id'] in perms]


def _band(bid):
    return q("SELECT * FROM agenda_minutes_bands WHERE id = %s", (bid,), one=True) if bid else None


def _minute_row(mid):
    return q("SELECT * FROM agenda_minutes_minutes WHERE id = %s", (mid,), one=True) if mid else None


def _minute_dict(r, render=True):
    held = r['held_at']
    d = {'id': r['id'], 'band_id': r['band_id'], 'held_at': held, 'held_label': held_label(held),
         'held_input': (held.strftime('%Y-%m-%dT%H:%M:%S' if held.second else '%Y-%m-%dT%H:%M') if held else ''),
         'fy': fy_of(held) if held else None, 'source_url': r.get('source_url') or '', 'note': r.get('note') or '',
         'body_md': r.get('body_md') or '', 'chars': r.get('chars') if 'chars' in r else len(r.get('body_md') or ''),
         'updated_at': s_ts(r.get('updated_at'))}
    if render:
        d['body_html'] = _md(d['body_md'])
    return d


def evidence_of(minute_ids):
    """{回の id: [{pin_id, title, cname, status, pin_date}]}（admin の画面だけで使う）"""
    out = collections.defaultdict(list)
    ids = list(minute_ids)
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        ph = ','.join(['%s'] * len(chunk))
        for r in q(f"SELECT e.minute_id, p.id AS pin_id, p.title, p.status, p.pin_at, c.name AS cname "
                   f"FROM agenda_minutes_evidence e JOIN agenda_minutes_pins p ON p.id = e.pin_id "
                   f"JOIN agenda_minutes_collectors c ON c.id = p.collector_id "
                   f"WHERE e.minute_id IN ({ph}) ORDER BY p.pin_at, p.id", tuple(chunk)):
            t = r['title'] or ''
            out[r['minute_id']].append({'pin_id': r['pin_id'], 'title': t, 'short': t if len(t) <= 40 else t[:39] + '…',
                                        'cname': r['cname'],
                                        'status': r['status'], 'pin_date': s_date(r['pin_at'])})
    return out


def _attach_evidence(mins):
    if not is_admin() or not mins:
        return
    ev = evidence_of(m['id'] for m in mins)
    for m in mins:
        m['evidence'] = ev.get(m['id'], [])
        m['pin_ids'] = ' '.join(str(e['pin_id']) for e in m['evidence'])


def _fy_arg(name, default):
    """年度の指定．パラメタが無ければ既定，空なら None（＝限らない）"""
    if name not in request.args:
        return default
    return parse_int(request.args.get(name))


@bp.route('/')
@login_required
def index():
    return redirect(url_for('.meetings'))


@bp.route('/meetings')
@login_required
def meetings():
    """構造フロー：委員会と XX年度～YY年度で絞り，該当する回を1列に通して読む．
    全学の委員会を扱うので，委員会を選ぶまでは通し読みを出さず，委員会の一覧を出す"""
    uid, admin = _ctx()
    bands = bands_visible()
    if not bands and not admin:
        return _deny('見られる委員会がありません．委員会ごとの閲覧の権限は admin が設定します')
    perms = band_perms()
    bid = parse_int(request.args.get('b'))
    mid = parse_int(request.args.get('m'))
    fy_from = _fy_arg('fy_from', FLOW_FY_FROM)
    fy_to = _fy_arg('fy_to', current_fy())
    target = _minute_row(mid)
    if target and target['band_id'] not in perms:
        target, mid = None, None
    if target:
        bid = target['band_id']
        tfy = fy_of(target['held_at'])
        if fy_from and tfy < fy_from:
            fy_from = tfy
        if fy_to and tfy > fy_to:
            fy_to = tfy
    if bid not in perms:
        bid = None
    if fy_from and fy_to and fy_from > fy_to:
        fy_from, fy_to = fy_to, fy_from
    mins = []
    if bid:
        for r in q("SELECT * FROM agenda_minutes_minutes WHERE band_id = %s ORDER BY held_at, id", (bid,)):
            m = _minute_dict(r)
            if (fy_from and m['fy'] < fy_from) or (fy_to and m['fy'] > fy_to):
                continue
            m['editable'] = perms.get(bid) == 'edit'
            mins.append(m)
    order = 'desc' if request.args.get('order') == 'desc' else 'asc'
    mins.sort(key=lambda m: (m['held_at'], m['id']), reverse=(order == 'desc'))
    _attach_evidence(mins)
    return render_template('agenda_minutes/meetings.html', tab='meetings', bands=bands, band=_band(bid),
                           minutes=mins, m_id=mid, fy_from=fy_from, fy_to=fy_to, order=order,
                           can_add=bool(bid and perms.get(bid) == 'edit'))


@bp.route('/meetings/pane/minute/<int:mid>')
@login_required
def pane_minute(mid):
    r = _minute_row(mid)
    if not r or r['band_id'] not in band_perms():
        abort(404)
    m = _minute_dict(r)
    _attach_evidence([m])
    return render_template('agenda_minutes/_minute.html', m=m, editable=band_perms().get(r['band_id']) == 'edit')


@bp.route('/meetings/pane/minute/<int:mid>/edit')
@bp.route('/meetings/pane/new')
@login_required
def pane_edit(mid=None):
    if mid:
        r = _minute_row(mid)
        if not r:
            abort(404)
        bid, m = r['band_id'], _minute_dict(r, False)
        _attach_evidence([m])
    else:
        bid, m = parse_int(request.args.get('b')), None
    if band_perms().get(bid) != 'edit':
        abort(403)
    return render_template('agenda_minutes/_minute_edit.html', m=m, band=_band(bid))


def set_evidence(cur, mid, pin_ids, uid, replace=True):
    """回 mid の根拠のピンを pin_ids にする（replace=False なら足すだけ）．存在しないピンは返す"""
    have = set()
    if pin_ids:
        ph = ','.join(['%s'] * len(pin_ids))
        cur.execute(f"SELECT id FROM agenda_minutes_pins WHERE id IN ({ph})", tuple(pin_ids))
        have = {r['id'] if isinstance(r, dict) else r[0] for r in cur.fetchall()}
    bad = [p for p in pin_ids if p not in have]
    if bad:
        return bad
    if replace:
        cur.execute("DELETE FROM agenda_minutes_evidence WHERE minute_id = %s", (mid,))
    now = now_jst()
    for p in pin_ids:
        cur.execute("INSERT IGNORE INTO agenda_minutes_evidence (minute_id, pin_id, created_by, created_at) "
                    "VALUES (%s,%s,%s,%s)", (mid, p, uid, now))
    return []


def _minute_write(f, uid):
    """1回分を書く（構造フローと台帳で共用）．id があれば上書き，無ければ追加．
    band_id を送れば帯を移せる（移す先も編集できる帯に限る）．
    admin が pin_ids を送れば，根拠のピンをその並びに置き換える．
    返り値は {'ok': True, 'id', 'band_id'} か {'ok': False, 'error', 'status'}"""
    perms = band_perms()
    mid = parse_int(f.get('id'))
    cur_row = _minute_row(mid) if mid else None
    if mid and not cur_row:
        return {'ok': False, 'error': 'この回は見つかりません', 'status': 404}
    if cur_row and perms.get(cur_row['band_id']) != 'edit':
        return {'ok': False, 'error': 'この委員会を直す権限がありません', 'status': 403}
    bid = parse_int(f.get('band_id')) or (cur_row['band_id'] if cur_row else None)
    if perms.get(bid) != 'edit':
        return {'ok': False, 'error': 'その委員会に書く権限がありません', 'status': 403}
    held = parse_datetime(f.get('held_at'))
    if not held:
        return {'ok': False, 'error': '開催日時を入れてください', 'status': 200}
    raw_url = (f.get('source_url') or '').strip()
    url = clean_url(raw_url)
    if raw_url and not url:
        return {'ok': False, 'error': '原本の URL は https:// か / で始まる形で書いてください', 'status': 200}
    body = (f.get('body_md') or '').replace('\r\n', '\n')
    note = (f.get('note') or '').strip()[:500] or None
    pin_ids = parse_ids(f.get('pin_ids')) if (is_admin() and 'pin_ids' in f) else None
    now = now_jst()
    conn = _conn()
    try:
        cur = conn.cursor(dictionary=True)
        if cur_row:
            if (f.get('updated_at') or '') != s_ts(cur_row['updated_at']):
                return {'ok': False, 'status': 200, 'error': '開いたあとで，ほかの人がこの回を書き換えました．'
                                                            '書いた内容を写してから「取消」で読み直してください'}
            cur.execute("UPDATE agenda_minutes_minutes SET band_id=%s, held_at=%s, source_url=%s, note=%s, body_md=%s, "
                        "updated_by=%s, updated_at=%s WHERE id=%s", (bid, held, url, note, body or None, uid, now, mid))
        else:
            cur.execute("INSERT INTO agenda_minutes_minutes (band_id, held_at, source_url, note, body_md, updated_by, "
                        "created_at, updated_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                        (bid, held, url, note, body or None, uid, now, now))
            mid = cur.lastrowid
        if pin_ids is not None:
            bad = set_evidence(cur, mid, pin_ids, uid)
            if bad:
                conn.rollback()
                return {'ok': False, 'status': 200,
                        'error': '根拠のピン ID に見つからないものがあります：' + '，'.join(map(str, bad))}
        conn.commit()
    finally:
        conn.close()
    return {'ok': True, 'id': mid, 'band_id': bid}


@bp.route('/meetings/minutes/save', methods=['POST'])
@login_required
def minute_save():
    """構造フローの中で1回分を保存（JSON で答える）"""
    uid, _ = _ctx()
    r = _minute_write(request.form, uid)
    if not r['ok']:
        st = r.pop('status', 200)
        return r, st
    return r


def _delete_minutes(ids):
    ids = list(ids)
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        ph = ','.join(['%s'] * len(chunk))
        x(f"DELETE FROM agenda_minutes_evidence WHERE minute_id IN ({ph})", tuple(chunk))
        x(f"DELETE FROM agenda_minutes_minutes WHERE id IN ({ph})", tuple(chunk))


@bp.route('/meetings/minutes/<int:mid>/delete', methods=['POST'])
@login_required
def minute_delete(mid):
    r = _minute_row(mid)
    if not r:
        return {'ok': False}, 404
    if band_perms().get(r['band_id']) != 'edit':
        return {'ok': False, 'error': 'この委員会を直す権限がありません'}, 403
    _delete_minutes([mid])
    return {'ok': True}


# ── 台帳タブ：構造フローと同じ表を1回1行で見せて直す ──

def _ledger_clean(back):
    base = back.split('#')[0]
    return _re.sub(r'([?&])edit=\d+&?', r'\1', base).rstrip('?&')


@bp.route('/meetings/ledger')
@login_required
def meetings_ledger():
    uid, admin = _ctx()
    perms = band_perms()
    bands = bands_visible()
    if not bands and not admin:
        return _deny('見られる委員会がありません．委員会ごとの閲覧の権限は admin が設定します')
    band_f = parse_int(request.args.get('b'))
    if band_f not in perms:
        band_f = None
    fy_f = parse_int(request.args.get('fy'))
    word = (request.args.get('q') or '').strip()
    names = {b['id']: b['name'] for b in bands}
    rows, fys, total = [], [], 0
    if perms:
        ids = [band_f] if band_f else list(perms.keys())
        ph = ','.join(['%s'] * len(ids))
        where, args = [f"band_id IN ({ph})"], list(ids)
        if fy_f:
            where.append("held_at >= %s AND held_at < %s")
            args += [datetime.datetime(fy_f, 4, 1), datetime.datetime(fy_f + 1, 4, 1)]
        if word:
            where.append("(note LIKE %s OR source_url LIKE %s OR body_md LIKE %s)")
            args += [_like(word)] * 3
        w = ' WHERE ' + ' AND '.join(where)
        total = q(f"SELECT COUNT(*) AS n FROM agenda_minutes_minutes{w}", tuple(args), one=True)['n']
        edit_id = parse_int(request.args.get('edit'))
        for r in q(f"SELECT id, band_id, held_at, source_url, note, updated_at, CHAR_LENGTH(body_md) AS chars, "
                   f"LEFT(body_md, 300) AS head_md, IF(id = %s, body_md, NULL) AS body_md FROM agenda_minutes_minutes"
                   f"{w} ORDER BY held_at DESC, id DESC LIMIT {LEDGER_MAX}", tuple([edit_id or 0] + args)):
            m = _minute_dict(r, False)
            m['chars'] = r['chars'] or 0
            m['band_name'] = names.get(m['band_id'], '')
            m['can_edit'] = perms.get(m['band_id']) == 'edit'
            m['head'] = _plain_head(r['head_md'])
            rows.append(m)
        fys = [r['fy'] for r in q(f"SELECT DISTINCT IF(MONTH(held_at) >= 4, YEAR(held_at), YEAR(held_at) - 1) AS fy "
                                  f"FROM agenda_minutes_minutes WHERE band_id IN ({ph}) ORDER BY fy DESC", tuple(ids))]
    _attach_evidence(rows)
    return render_template('agenda_minutes/meetings_ledger.html', tab='meetings', rows=rows, total=total,
                           limit=LEDGER_MAX, bands=bands, bands_edit=[b for b in bands if b['perm'] == 'edit'],
                           band_f=band_f, fy_f=fy_f, fys=fys, word=word,
                           edit_id=parse_int(request.args.get('edit')), back=request.full_path.rstrip('?'))


@bp.route('/meetings/ledger/item/<int:mid>')
@login_required
def ledger_item(mid):
    """台帳アイテムへの参照 URL：その回の委員会と年度で絞った台帳を開き，その行へ送る"""
    r = _minute_row(mid)
    if not r or r['band_id'] not in band_perms():
        abort(404)
    return redirect(url_for('.meetings_ledger', b=r['band_id'], fy=fy_of(r['held_at'])) + f'#r-{mid}')


@bp.route('/meetings/ledger/save', methods=['POST'])
@login_required
def ledger_save():
    uid, _ = _ctx()
    back = _back(url_for('.meetings_ledger'))
    r = _minute_write(request.form, uid)
    if not r['ok']:
        if r.get('status') in (403, 404):
            return _deny(r['error'])
        flash(r['error'], 'error')
        return redirect(back)
    flash('保存しました' if request.form.get('id') else '足しました', 'ok')
    base = _ledger_clean(back)
    base = _re.sub(r'([?&])b=\d+', lambda m_: f"{m_.group(1)}b={r['band_id']}", base)
    return redirect(base + f"#r-{r['id']}")


@bp.route('/meetings/ledger/<int:mid>/delete', methods=['POST'])
@login_required
def ledger_delete(mid):
    back = _back(url_for('.meetings_ledger'))
    r = _minute_row(mid)
    if r:
        if band_perms().get(r['band_id']) != 'edit':
            return _deny('この委員会を直す権限がありません')
        _delete_minutes([mid])
        flash('消しました', 'ok')
    return redirect(_ledger_clean(back))


# ── 検索（ふぁいんだと同じ固定文字列の AND-OR／OR-AND）──

def parse_query(text):
    """1行が1つのまとまり．行の中は空白（全角も可）区切り．空のまとまりは捨てる"""
    groups = []
    for line in (text or '').splitlines():
        terms = [t[:TERM_MAX] for t in _re.split(r'[\s\u3000]+', line.strip()) if t]
        if terms:
            groups.append(terms)
    return groups[:20]


def build_search(groups, mode):
    """mode='and_or'：行どうし AND，行の中 OR．mode='or_and'：行どうし OR，行の中 AND．本文と備考を見る"""
    inner, outer = (' OR ', ' AND ') if mode == 'and_or' else (' AND ', ' OR ')
    parts, params = [], []
    for terms in groups:
        conds = []
        for t in terms:
            conds.append('(m.body_md LIKE %s OR m.note LIKE %s)')
            params += [_like(t)] * 2
        parts.append('(' + inner.join(conds) + ')')
    return '(' + outer.join(parts) + ')', params


def snippet(body, terms):
    if not body:
        return ''
    best = None
    for t in terms:
        i = body.find(t)
        if i >= 0 and (best is None or i < best[0]):
            best = (i, t)
    if best is None:
        return body[:SNIPPET * 2]
    i = best[0]
    start = max(i - SNIPPET, 0)
    return ('…' if start else '') + body[start:i + len(best[1]) + SNIPPET] + '…'


@bp.route('/search')
@login_required
def search():
    uid, admin = _ctx()
    bands = bands_visible()
    if not bands and not admin:
        return _deny('見られる委員会がありません')
    perms = band_perms()
    text = request.args.get('q', '')
    mode = request.args.get('mode') if request.args.get('mode') in ('and_or', 'or_and') else 'and_or'
    band_f = parse_int(request.args.get('b'))
    if band_f not in perms:
        band_f = None
    fy_f = parse_int(request.args.get('fy'))
    groups = parse_query(text)
    results, total = [], 0
    if groups and perms:
        ids = [band_f] if band_f else list(perms.keys())
        ph = ','.join(['%s'] * len(ids))
        cond, cparams = build_search(groups, mode)
        where, args = [f"m.band_id IN ({ph})", cond], list(ids) + cparams
        if fy_f:
            where.append("m.held_at >= %s AND m.held_at < %s")
            args += [datetime.datetime(fy_f, 4, 1), datetime.datetime(fy_f + 1, 4, 1)]
        w = ' WHERE ' + ' AND '.join(where)
        total = q(f"SELECT COUNT(*) AS n FROM agenda_minutes_minutes m{w}", tuple(args), one=True)['n']
        terms = [t for gr in groups for t in gr]
        names = {b['id']: b['name'] for b in bands}
        for r in q(f"SELECT m.id, m.band_id, m.held_at, m.note, m.body_md FROM agenda_minutes_minutes m{w} "
                   f"ORDER BY m.held_at DESC, m.id DESC LIMIT {SEARCH_LIMIT}", tuple(args)):
            results.append({'id': r['id'], 'band_id': r['band_id'], 'band_name': names.get(r['band_id'], ''),
                            'held_label': held_label(r['held_at']), 'fy': fy_of(r['held_at']), 'note': r['note'] or '',
                            'snippet': snippet(r['body_md'] or '', terms)})
    return render_template('agenda_minutes/search.html', tab='search', q=text, mode=mode, groups=groups,
                           terms=[t for gr in groups for t in gr], results=results, total=total, limit=SEARCH_LIMIT,
                           bands=bands, band_f=band_f, fy_f=fy_f,
                           fys=list(range(current_fy(), FLOW_FY_FROM - 1, -1)))


# ── 帯の設定（admin）──

@bp.route('/bands')
@login_required
def band_settings():
    d = _require_admin()
    if d:
        return d
    rows = q("SELECT b.id, b.name, b.priority, b.note, COUNT(m.id) AS n FROM agenda_minutes_bands b "
             "LEFT JOIN agenda_minutes_minutes m ON m.band_id = b.id GROUP BY b.id, b.name, b.priority, b.note "
             "ORDER BY b.priority, b.id")
    acc = {}
    for a in q("SELECT * FROM agenda_minutes_band_access ORDER BY can_edit DESC, principal_kind, principal_name"):
        acc.setdefault(a['band_id'], []).append(a)
    bands = [{'id': r['id'], 'name': r['name'], 'priority': s_num(r['priority']), 'note': r['note'] or '',
              'n': r['n'], 'access': acc.get(r['id'], [])} for r in rows]
    try:
        cats = sorted(r['category'] for r in q("SELECT DISTINCT category FROM users")
                      if r['category'] and r['category'] != 'admin')
    except Exception:
        cats = []
    try:
        groups = sorted(r['name'] for r in q("SELECT name FROM user_groups") if r['name'])
    except Exception:
        groups = sorted({a['principal_name'] for lst in acc.values() for a in lst if a['principal_kind'] == 'group'})
    return render_template('agenda_minutes/band_settings.html', tab='bands', bands=bands, kinds=BAND_KINDS,
                           cats=cats, groups=groups)


@bp.route('/bands/save', methods=['POST'])
@login_required
def band_save():
    d = _require_admin()
    if d:
        return d
    uid, _ = _ctx()
    f = request.form
    bid = parse_int(f.get('id'))
    name = (f.get('name') or '').strip()[:200]
    note = (f.get('note') or '').strip()[:500] or None
    if not name:
        flash('委員会の名称を入れてください', 'error')
        return redirect(url_for('.band_settings'))
    now = now_jst()
    try:
        if bid:
            x("UPDATE agenda_minutes_bands SET name=%s, priority=%s, note=%s, updated_by=%s, updated_at=%s WHERE id=%s",
              (name, parse_priority(f.get('priority')), note, uid, now, bid))
        else:
            bid = x("INSERT INTO agenda_minutes_bands (name, priority, note, updated_by, created_at, updated_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s)", (name, parse_priority(f.get('priority')), note, uid, now, now))
        flash('委員会を保存しました', 'ok')
    except mysql.connector.IntegrityError:
        flash(f'委員会「{name}」は既にあります', 'error')
    return redirect(url_for('.band_settings') + (f'#band-{bid}' if bid else ''))


@bp.route('/bands/<int:bid>/delete', methods=['POST'])
@login_required
def band_delete(bid):
    d = _require_admin()
    if d:
        return d
    b = _band(bid)
    if not b:
        abort(404)
    ids = [r['id'] for r in q("SELECT id FROM agenda_minutes_minutes WHERE band_id = %s", (bid,))]
    _delete_minutes(ids)
    x("DELETE FROM agenda_minutes_band_access WHERE band_id = %s", (bid,))
    x("DELETE FROM agenda_minutes_bands WHERE id = %s", (bid,))
    flash(f'委員会「{b["name"]}」を削除しました（議事録 {len(ids)} 回も消しました．根拠のピンは残っています）', 'ok')
    return redirect(url_for('.band_settings'))


@bp.route('/bands/<int:bid>/access', methods=['POST'])
@login_required
def band_access_add(bid):
    d = _require_admin()
    if d:
        return d
    f = request.form
    kind = 'category' if f.get('principal_kind') == 'category' else 'group'
    name = (f.get('principal_name') or '').strip()[:128]
    if not _band(bid) or not name:
        flash('ユーザグループ名またはカテゴリ名を入れてください', 'error')
        return redirect(url_for('.band_settings'))
    x("INSERT INTO agenda_minutes_band_access (band_id, principal_kind, principal_name, can_edit) VALUES (%s,%s,%s,%s) "
      "ON DUPLICATE KEY UPDATE can_edit = VALUES(can_edit)", (bid, kind, name, 1 if f.get('can_edit') == '1' else 0))
    flash('権限を保存しました', 'ok')
    return redirect(url_for('.band_settings') + f'#band-{bid}')


@bp.route('/bands/access/<int:aid>/delete', methods=['POST'])
@login_required
def band_access_delete(aid):
    d = _require_admin()
    if d:
        return d
    a = q("SELECT band_id FROM agenda_minutes_band_access WHERE id = %s", (aid,), one=True)
    x("DELETE FROM agenda_minutes_band_access WHERE id = %s", (aid,))
    return redirect(url_for('.band_settings') + (f"#band-{a['band_id']}" if a else ''))


# ── 議事録台帳の JSON 入出力（admin）──
#   形式（export_type = agenda_minutes_bands, format_version = 1）:
#   {"bands": [{"name": 委員会の名称, "priority": 数（任意）, "note": 設置状況などの備考（任意）,
#               "access": [{"kind": "group"|"category", "name": 名前, "edit": true|false}]（任意．書けば置き換え）,
#               "minutes": [{"held_at": "YYYY-MM-DD HH:MM"（日付だけも可）, "source_url": URL（任意）,
#                            "note": 備考（任意）, "body_md": 本文 MD（任意）,
#                            "pins": [{"id": ピン id} か {"collector": コレクターのキー, "key": ピンのキー}]（任意．
#                                     根拠のピンを足す．書いていない根拠は消さない）}]}]}
#   委員会は名称で照合して無ければ作る．回は（委員会，開催日時）で照合し，あれば書かれた項目だけ上書き，
#   無ければ足す．消すことはしない．誤りが1つでもあれば何も書かない（何度読み込んでも結果は同じ）．
#   キターレ_管理運営の会議台帳の書き出し（kitare_management_bands）もそのまま読める．

def _bands_doc(bid=None):
    bands = q("SELECT * FROM agenda_minutes_bands" + (" WHERE id = %s" if bid else "") + " ORDER BY priority, id",
              (bid,) if bid else ())
    out = {'export_type': BANDS_TYPE, 'format_version': 1, 'exported_at': s_dt(now_jst()), 'bands': []}
    for b in bands:
        acc = q("SELECT principal_kind, principal_name, can_edit FROM agenda_minutes_band_access WHERE band_id = %s "
                "ORDER BY id", (b['id'],))
        mins = q("SELECT id, held_at, source_url, note, body_md FROM agenda_minutes_minutes WHERE band_id = %s "
                 "ORDER BY held_at, id", (b['id'],))
        ev = collections.defaultdict(list)
        for r in q("SELECT e.minute_id, p.id, p.pin_key, c.ckey FROM agenda_minutes_evidence e "
                   "JOIN agenda_minutes_pins p ON p.id = e.pin_id JOIN agenda_minutes_collectors c ON c.id = p.collector_id "
                   "JOIN agenda_minutes_minutes m ON m.id = e.minute_id WHERE m.band_id = %s ORDER BY p.id", (b['id'],)):
            ev[r['minute_id']].append({'id': r['id'], 'collector': r['ckey'], 'key': r['pin_key']})
        out['bands'].append({
            'name': b['name'], 'priority': float(b['priority']), 'note': b['note'],
            'access': [{'kind': a['principal_kind'], 'name': a['principal_name'], 'edit': bool(a['can_edit'])}
                       for a in acc],
            'minutes': [{'held_at': s_ts(m['held_at']), 'source_url': m['source_url'], 'note': m['note'],
                         'body_md': m['body_md'], 'pins': ev.get(m['id'], [])} for m in mins]})
    return out


@bp.route('/bands/export')
@login_required
def band_export():
    d = _require_admin()
    if d:
        return d
    bid = parse_int(request.args.get('b'))
    body = json.dumps(_bands_doc(bid), ensure_ascii=False, indent=1)
    fn = f"giji_bands_{'b' + str(bid) if bid else 'all'}_{now_jst().strftime('%Y%m%d_%H%M%S')}.json"
    return Response(body, mimetype='application/json', headers={'Content-Disposition': f'attachment; filename={fn}'})


def _pin_lookup():
    """ピンの参照を引く表：{('id', id): id, ('key', コレクターのキー, ピンのキー): id}"""
    out = {}
    for r in q("SELECT p.id, p.pin_key, c.ckey FROM agenda_minutes_pins p "
               "JOIN agenda_minutes_collectors c ON c.id = p.collector_id"):
        out[('id', r['id'])] = r['id']
        out[('key', r['ckey'], r['pin_key'])] = r['id']
    return out


def _parse_bands_doc(doc):
    """取り込む JSON を検査して [(委員会の値, access か None, [回…])] にする．誤りは errors に"""
    errors, plan = [], []
    bands = doc.get('bands') if isinstance(doc, dict) else None
    if isinstance(doc, dict) and doc.get('export_type') not in (None,) + BANDS_TYPES_OK:
        errors.append(f"export_type が {BANDS_TYPE} ではありません")
    if not isinstance(bands, list):
        return plan, errors + ['bands（委員会の配列）が見つかりません']
    pins = None
    names = set()
    for i, b in enumerate(bands, 1):
        at = f'{i}番目の委員会'
        if not isinstance(b, dict):
            errors.append(f'{at}：オブジェクトではありません'); continue
        name = str(b.get('name') or '').strip()
        if not name or len(name) > 200:
            errors.append(f'{at}：name（委員会の名称，200文字まで）が要ります'); continue
        if name in names:
            errors.append(f'{at}：委員会「{name}」がファイルの中で重なっています'); continue
        names.add(name)
        at = f'委員会「{name}」'
        vals = {'name': name}
        if 'priority' in b:
            try:
                vals['priority'] = Decimal(str(b['priority'])).quantize(Decimal('0.01'))
            except (InvalidOperation, ValueError):
                errors.append(f'{at}：priority は数で書いてください')
        if 'note' in b:
            vals['note'] = str(b['note']).strip()[:500] if b['note'] not in (None, '') else None
        access = None
        if 'access' in b:
            access = []
            for a in b.get('access') or []:
                if not isinstance(a, dict) or a.get('kind') not in BAND_KINDS or not str(a.get('name') or '').strip():
                    errors.append(f'{at}：access の各項目は kind（group か category）と name を持ちます'); continue
                access.append((a['kind'], str(a['name']).strip()[:128], 1 if a.get('edit') else 0))
        mins, seen = [], set()
        for k, m in enumerate(b.get('minutes') or [], 1):
            if not isinstance(m, dict):
                errors.append(f'{at} の {k}回目：オブジェクトではありません'); continue
            held = parse_datetime(str(m.get('held_at') or ''))
            if not held:
                errors.append(f'{at} の {k}回目：held_at は YYYY-MM-DD HH:MM（日付だけも可）で書いてください'); continue
            if held in seen:
                errors.append(f'{at} の {k}回目：開催日時 {held_label(held)} がファイルの中で重なっています．'
                              '同じ日に2回あるときは時刻か秒をずらしてください'); continue
            seen.add(held)
            mv = {'held_at': held}
            if 'source_url' in m:
                raw = str(m.get('source_url') or '').strip()
                u = clean_url(raw)
                if raw and not u:
                    errors.append(f'{at} の {k}回目：source_url は https:// か / で始まる形で書いてください'); continue
                mv['source_url'] = u
            if 'note' in m:
                mv['note'] = str(m['note']).strip()[:500] if m['note'] not in (None, '') else None
            if 'body_md' in m:
                mv['body_md'] = str(m['body_md']) if m['body_md'] not in (None, '') else None
            pin_ids = []
            for p in m.get('pins') or []:
                if pins is None:
                    pins = _pin_lookup()
                ref = None
                if isinstance(p, int) or (isinstance(p, str) and p.isdigit()):
                    ref = ('id', int(p))
                elif isinstance(p, dict) and p.get('collector') and p.get('key'):
                    ref = ('key', str(p['collector']), str(p['key']))
                elif isinstance(p, dict) and parse_int(p.get('id')):
                    ref = ('id', parse_int(p.get('id')))
                pid = pins.get(ref) if ref else None
                if not pid:
                    errors.append(f'{at} の {held_label(held)}：根拠のピン {json.dumps(p, ensure_ascii=False)} が'
                                  'ピンナップにありません'); continue
                if pid not in pin_ids:
                    pin_ids.append(pid)
            mv['pins'] = pin_ids
            mins.append(mv)
        plan.append((vals, access, mins))
    return plan, errors


@bp.route('/bands/import', methods=['POST'])
@login_required
def band_import():
    d = _require_admin()
    if d:
        return d
    uid, _ = _ctx()
    fs = request.files.get('file')
    try:
        doc = json.loads((fs.read() if fs else b'').decode('utf-8-sig'))
    except (ValueError, UnicodeDecodeError) as e:
        flash(f'JSON として読めません：{e}', 'error')
        return redirect(url_for('.band_settings'))
    plan, errors = _parse_bands_doc(doc)
    if errors:
        flash('取り込めませんでした（何も書き込んでいません）：' + '／'.join(errors[:20]) +
              (f'　ほか {len(errors) - 20} 件' if len(errors) > 20 else ''), 'error')
        return redirect(url_for('.band_settings'))
    now = now_jst()
    st = collections.Counter()
    conn = _conn()
    try:
        cur = conn.cursor(dictionary=True)
        for vals, access, mins in plan:
            cur.execute("SELECT id FROM agenda_minutes_bands WHERE name = %s", (vals['name'],))
            r = cur.fetchone()
            if r:
                bid = r['id']
                sets = [k for k in ('priority', 'note') if k in vals]
                if sets:
                    cur.execute("UPDATE agenda_minutes_bands SET " + ', '.join(f'{k}=%s' for k in sets) +
                                ", updated_by=%s, updated_at=%s WHERE id=%s", [vals[k] for k in sets] + [uid, now, bid])
                st['band_upd'] += 1
            else:
                cur.execute("INSERT INTO agenda_minutes_bands (name, priority, note, updated_by, created_at, updated_at) "
                            "VALUES (%s,%s,%s,%s,%s,%s)", (vals['name'], vals.get('priority', Decimal('100.00')),
                                                           vals.get('note'), uid, now, now))
                bid = cur.lastrowid
                st['band_new'] += 1
            if access is not None:
                cur.execute("DELETE FROM agenda_minutes_band_access WHERE band_id = %s", (bid,))
                for kind, name, ed in access:
                    cur.execute("INSERT INTO agenda_minutes_band_access (band_id, principal_kind, principal_name, "
                                "can_edit) VALUES (%s,%s,%s,%s) ON DUPLICATE KEY UPDATE can_edit = VALUES(can_edit)",
                                (bid, kind, name, ed))
            cur.execute("SELECT id, held_at FROM agenda_minutes_minutes WHERE band_id = %s ORDER BY id", (bid,))
            have = {}
            for m in cur.fetchall():
                have.setdefault(m['held_at'], m['id'])
            for mv in mins:
                mid = have.get(mv['held_at'])
                if mid:
                    sets = [k for k in ('source_url', 'note', 'body_md') if k in mv]
                    if sets:
                        cur.execute("UPDATE agenda_minutes_minutes SET " + ', '.join(f'{k}=%s' for k in sets) +
                                    ", updated_by=%s, updated_at=%s WHERE id=%s",
                                    [mv[k] for k in sets] + [uid, now, mid])
                    st['upd'] += 1
                else:
                    cur.execute("INSERT INTO agenda_minutes_minutes (band_id, held_at, source_url, note, body_md, "
                                "updated_by, created_at, updated_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                                (bid, mv['held_at'], mv.get('source_url'), mv.get('note'), mv.get('body_md'),
                                 uid, now, now))
                    mid = cur.lastrowid
                    have[mv['held_at']] = mid
                    st['ins'] += 1
                for pid in mv['pins']:
                    cur.execute("INSERT IGNORE INTO agenda_minutes_evidence (minute_id, pin_id, created_by, created_at) "
                                "VALUES (%s,%s,%s,%s)", (mid, pid, uid, now))
                    st['ev'] += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        conn.commit()
        flash(f"取り込みました：委員会 新規 {st['band_new']}・既存 {st['band_upd']}，"
              f"議事録 追加 {st['ins']} 回・上書き {st['upd']} 回，根拠の結びつけ 追加 {st['ev']} 件", 'ok')
    except Exception as e:
        conn.rollback()
        flash(f'取り込めませんでした（何も変えていません）：{e}', 'error')
    finally:
        conn.close()
    return redirect(url_for('.band_settings'))


# ────────────────────────────────────────────
# コレクターとピンナップ（admin）
# ────────────────────────────────────────────

def _fy_start(fy):
    try:
        return datetime.datetime(int(fy), 4, 1)
    except (TypeError, ValueError):
        return None


def _as_dt(v):
    if v in (None, ''):
        return None
    if isinstance(v, datetime.datetime):
        return v
    if isinstance(v, datetime.date):
        return datetime.datetime(v.year, v.month, v.day)
    return parse_datetime(str(v))


_DATE_PATS = [
    (_re.compile(r'(?<!\d)((?:19|20)\d{2})[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)'), 0),
    (_re.compile(r'((?:19|20)\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日'), 0),
    (_re.compile(r'令和\s*(\d{1,2}|元)\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日'), 2018),
    (_re.compile(r'平成\s*(\d{1,2}|元)\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日'), 1988),
]


def guess_pin_date(title, body=''):
    """題名，なければ本文の冒頭から日付を推定する（西暦・令和・平成の年月日）．無ければ None"""
    tr = str.maketrans('０１２３４５６７８９／－．', '0123456789/-.')
    for text in ((title or '').translate(tr), (body or '')[:1500].translate(tr)):
        best = None
        for pat, base in _DATE_PATS:
            m = pat.search(text)
            if not m:
                continue
            y = 1 if m.group(1) == '元' else int(m.group(1))
            try:
                d = datetime.datetime(y + base, int(m.group(2)), int(m.group(3)))
            except ValueError:
                continue
            if best is None or m.start() < best[0]:
                best = (m.start(), d)
        if best:
            return best[1]
    return None


def _col_finder():
    """ふぁいんだの議事録（finder_minutes，fujinp DB）を1件1ピンにする．委員会・年度・開催日・備考を本文の頭に書く"""
    if not table_exists(FINDER_TABLE, db='fujinp'):
        raise RuntimeError(f'このサイトにふぁいんだの表 {FINDER_TABLE} がありません')
    out = []
    for r in q(f"SELECT id, fiscal_year, committee, held_on, body, note FROM {FINDER_TABLE} ORDER BY id", db='fujinp'):
        note = (r['note'] or '').strip()
        head = [f"- 委員会：{r['committee'] or '（なし）'}", f"- 年度：{r['fiscal_year'] if r['fiscal_year'] is not None else '（なし）'}",
                f"- 開催日：{r['held_on'] or '（なし）'}"]
        if note:
            head.append(f"- 備考：{note}")
        body = '\n'.join(head) + '\n\n---\n\n' + (r['body'] or '（本文なし）')
        out.append({'key': f"finder:{r['id']}",
                    'title': f"{r['committee'] or '（委員会なし）'} {r['held_on'] or '（日付なし）'}",
                    'body_md': body,
                    'source_ref': note if note.startswith(('http://', 'https://')) else f"/finder/?m={r['id']}",
                    'source_at': None, 'pin_at': _as_dt(r['held_on'])})
    return out, True, f'ふぁいんだの議事録 {len(out)} 件を読みました'


# 組み込みのコレクター：ckey → (名前, 説明, 読むリソース, 関数)
BUILTIN_COLLECTORS = {
    'finder': ('ふぁいんだの議事録', 'ふぁいんだに取り込んだ議事録を1件1ピンにする（委員会・年度・開催日・備考は本文の頭に）',
               f'ふぁいんだ（{FINDER_TABLE}，fujinp データベース）', _col_finder),
}


def _slack_pinapi():
    """すらくみの読み出し口．このサイトにすらくみ（v2.4 以降）が無ければ None"""
    try:
        from ..slack_minutes import pinapi
        return pinapi
    except Exception as e:
        logging.info('agenda_minutes: slack_minutes.pinapi unavailable: %s', e)
        return None


def _collector_apps():
    """このサイトのアプリのうち，pinapi.py に COLLECTOR（または BRICOLEUR）と pins() を持つもの．
    1つのアプリが複数のコレクターを持つときは COLLECTORS（または BRICOLEURS）= {副名: {name, …, pins}}"""
    import importlib
    import types
    try:
        from ..registry import load_registry
        names = [a.get('app_name') for a in load_registry().get('apps', [])
                 if a.get('enabled', True) and a.get('app_name')]
    except Exception as e:
        logging.warning('agenda_minutes: registry: %s', e)
        names = []
    out = []
    for n in names:
        if n == APP or not _re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', n):
            continue
        try:
            mod = importlib.import_module(f'..{n}.pinapi', __package__)
        except Exception:
            continue
        info = getattr(mod, 'COLLECTOR', None) or getattr(mod, 'BRICOLEUR', None)
        if isinstance(info, dict) and callable(getattr(mod, 'pins', None)):
            out.append({'app_name': n, 'module': mod, 'name': info.get('name') or n,
                        'description': info.get('description') or '', 'source_desc': info.get('source_desc') or ''})
        more = getattr(mod, 'COLLECTORS', None) or getattr(mod, 'BRICOLEURS', None)
        if isinstance(more, dict):
            for sub, bi in more.items():
                if not (isinstance(bi, dict) and callable(bi.get('pins'))
                        and _re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', str(sub))):
                    continue
                out.append({'app_name': f'{n}.{sub}', 'module': types.SimpleNamespace(pins=bi['pins']),
                            'name': bi.get('name') or f'{n}.{sub}', 'description': bi.get('description') or '',
                            'source_desc': bi.get('source_desc') or ''})
    return out


def _runnable(c):
    return ((c['kind'] == 'builtin' and c['ckey'] in BUILTIN_COLLECTORS)
            or (c['kind'] == 'slack' and c['ckey'].startswith(SLACK_KEY))
            or (c['kind'] == 'app' and c['ckey'].startswith(APP_KEY)))


def _candidates(c):
    """コレクターを動かして（候補，全部を見たか，メッセージ）を返す"""
    if c['kind'] == 'builtin' and c['ckey'] in BUILTIN_COLLECTORS:
        return BUILTIN_COLLECTORS[c['ckey']][3]()
    if c['kind'] == 'slack' and c['ckey'].startswith(SLACK_KEY):
        api = _slack_pinapi()
        if api is None:
            raise RuntimeError('このサイトのすらくみにはピンの読み出し口がありません（すらくみ v2.4 以降が要ります）')
        pins, msg = api.channel_pins(c['ckey'][len(SLACK_KEY):])
        return pins, True, msg
    if c['kind'] == 'app' and c['ckey'].startswith(APP_KEY):
        name = c['ckey'][len(APP_KEY):]
        app = next((a for a in _collector_apps() if a['app_name'] == name), None)
        if app is None:
            raise RuntimeError(f'アプリ {name} が見つからないか，コレクターの口（pinapi.py）がありません')
        return app['module'].pins()
    raise RuntimeError('このコレクターは実行できません（持ち込み型は JSON を取り込みます）')


def _patterns(text):
    pats, bad = [], []
    for line in (text or '').splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            pats.append(_re.compile(line))
        except _re.error as e:
            bad.append(f'{line}（{e}）')
    return pats, bad


def essence_hash(c, pats):
    """ピンの本質の指紋：題名・出所・本文．空白の違いと「無視する行」を除いてから SHA-256"""
    lines = []
    for ln in (c.get('body_md') or '').replace('\r\n', '\n').split('\n'):
        ln = _re.sub(r'\s+', ' ', ln).strip()
        if ln and not any(p.search(ln) for p in pats):
            lines.append(ln)
    text = '\n'.join([_re.sub(r'\s+', ' ', c.get('title') or '').strip(), (c.get('source_ref') or '').strip()] + lines)
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def merge_pins(col, cands, complete, mode, uid, message=''):
    """候補のピンをピンナップに冪等に積む．戻り値は件数の Counter と実行 id"""
    pats, _ = _patterns(col.get('ignore_patterns'))
    now = now_jst()
    st = collections.Counter()
    conn = _conn()
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute("INSERT INTO agenda_minutes_collector_runs (collector_id, mode, complete, started_at, run_by, message) "
                    "VALUES (%s,%s,%s,%s,%s,%s)", (col['id'], mode, 1 if complete else 0, now, uid, (message or '')[:500]))
        run_id = cur.lastrowid
        cur.execute("SELECT * FROM agenda_minutes_pins WHERE collector_id = %s", (col['id'],))
        have = {r['pin_key']: r for r in cur.fetchall()}
        seen = set()
        for c in cands:
            key = str(c.get('key') or '')[:255]
            if not key or not c.get('title'):
                st['bad'] += 1
                continue
            if key in seen:
                st['dup'] += 1
                continue
            seen.add(key)
            c = dict(c, title=str(c['title'])[:500])
            h = essence_hash(c, pats)
            old = have.get(key)
            pat = _as_dt(c.get('pin_at'))
            src = 0                       # 0 = コレクターの日付，2 = 題名・本文からの推定
            if pat is None:
                pat = guess_pin_date(c.get('title'), c.get('body_md'))
                src = 2 if pat else 0
            sat = _as_dt(c.get('source_at'))
            if not old:
                cur.execute("INSERT INTO agenda_minutes_pins (collector_id, pin_key, title, body_md, source_ref, source_at, "
                            "pin_at, pin_at_manual, essence_hash, status, rev, first_run_id, last_run_id, created_at, "
                            "changed_at, confirmed_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'active',1,%s,%s,%s,%s,%s)",
                            (col['id'], key, c['title'], c.get('body_md'), c.get('source_ref'), sat,
                             pat, src, h, run_id, run_id, now, now, now))
                st['new'] += 1
                continue
            if pat and old.get('pin_at_manual') != 1 and (old.get('pin_at') != pat or old.get('pin_at_manual') != src):
                cur.execute("UPDATE agenda_minutes_pins SET pin_at=%s, pin_at_manual=%s WHERE id=%s", (pat, src, old['id']))
            if old['essence_hash'] == h:
                cur.execute("UPDATE agenda_minutes_pins SET status='active', source_at=COALESCE(%s, source_at), "
                            "last_run_id=%s, confirmed_at=%s WHERE id=%s", (sat, run_id, now, old['id']))
                st['back' if old['status'] == 'missing' else 'same'] += 1
            else:
                cur.execute("INSERT INTO agenda_minutes_pin_revisions (pin_id, rev, title, body_md, source_ref, source_at, "
                            "essence_hash, recorded_at, run_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                            (old['id'], old['rev'], old['title'], old['body_md'], old['source_ref'], old['source_at'],
                             old['essence_hash'], old['changed_at'], old['last_run_id']))
                cur.execute("UPDATE agenda_minutes_pins SET title=%s, body_md=%s, source_ref=%s, source_at=%s, "
                            "essence_hash=%s, status='active', rev=rev+1, last_run_id=%s, changed_at=%s, confirmed_at=%s "
                            "WHERE id=%s", (c['title'], c.get('body_md'), c.get('source_ref'), sat, h,
                                            run_id, now, now, old['id']))
                st['changed'] += 1
        if complete:
            for key, old in have.items():
                if key not in seen and old['status'] != 'missing':
                    cur.execute("UPDATE agenda_minutes_pins SET status='missing', last_run_id=%s WHERE id=%s",
                                (run_id, old['id']))
                    st['missing'] += 1
        cur.execute("UPDATE agenda_minutes_collector_runs SET finished_at=%s, n_new=%s, n_changed=%s, n_same=%s, "
                    "n_missing=%s, n_back=%s WHERE id=%s",
                    (now_jst(), st['new'], st['changed'], st['same'], st['missing'], st['back'], run_id))
        cur.execute("UPDATE agenda_minutes_collectors SET last_run_at=%s WHERE id=%s", (now, col['id']))
        conn.commit()
        return st, run_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _merge_message(st):
    return (f"新規 {st['new']}・変化 {st['changed']}・同じ {st['same']}・見当たらない {st['missing']}"
            + (f"・戻った {st['back']}" if st['back'] else '')
            + (f"・キー重複で飛ばした {st['dup']}" if st['dup'] else '')
            + (f"・キーか題名が無くて飛ばした {st['bad']}" if st['bad'] else ''))


def _col(cid):
    return q("SELECT * FROM agenda_minutes_collectors WHERE id = %s", (cid,), one=True) if cid else None


@bp.route('/collectors')
@login_required
def collectors():
    d = _require_admin()
    if d:
        return d
    rows = q("SELECT c.*, (SELECT COUNT(*) FROM agenda_minutes_pins p WHERE p.collector_id = c.id AND p.status='active') "
             "AS n_active, (SELECT COUNT(*) FROM agenda_minutes_pins p WHERE p.collector_id = c.id AND "
             "p.status='missing') AS n_missing, (SELECT COUNT(DISTINCT e.pin_id) FROM agenda_minutes_evidence e "
             "JOIN agenda_minutes_pins p ON p.id = e.pin_id WHERE p.collector_id = c.id) AS n_used "
             "FROM agenda_minutes_collectors c ORDER BY c.priority, c.id")
    last = {}
    for r in q("SELECT r.* FROM agenda_minutes_collector_runs r JOIN (SELECT collector_id, MAX(id) AS mid FROM "
               "agenda_minutes_collector_runs GROUP BY collector_id) t ON t.mid = r.id"):
        last[r['collector_id']] = r
    items = []
    for r in rows:
        lr = last.get(r['id'])
        items.append({'id': r['id'], 'ckey': r['ckey'], 'name': r['name'], 'kind': r['kind'],
                      'kind_label': COL_KINDS.get(r['kind'], r['kind']), 'description': r['description'] or '',
                      'source_desc': r['source_desc'] or '', 'ignore_patterns': r['ignore_patterns'] or '',
                      'priority': s_num(r['priority']), 'is_active': r['is_active'],
                      'n_active': r['n_active'], 'n_missing': r['n_missing'], 'n_used': r['n_used'],
                      'runnable': _runnable(r),
                      'last': ({'at': s_dt(lr['started_at']), 'mode': lr['mode'],
                                'summary': f"新規 {lr['n_new']}・変化 {lr['n_changed']}・同じ {lr['n_same']}"
                                           f"・見当たらない {lr['n_missing']}"} if lr else None)})
    have = {r['ckey'] for r in rows}
    slack_channels, slack_ok = [], False
    api = _slack_pinapi()
    if api is not None:
        slack_ok = True
        try:
            slack_channels = [ch for ch in api.list_channels() if SLACK_KEY + ch['channel_id'] not in have]
        except Exception as e:
            logging.warning('agenda_minutes: slack list_channels: %s', e)
    try:
        slack_url = url_for('slack_minutes.index')
    except Exception:
        slack_url = None
    return render_template('agenda_minutes/collectors.html', tab='collectors', items=items,
                           missing_builtins=[k for k in BUILTIN_COLLECTORS if k not in have],
                           slack_ok=slack_ok, slack_channels=slack_channels, slack_url=slack_url,
                           col_apps=[a for a in _collector_apps() if APP_KEY + a['app_name'] not in have],
                           edit_id=parse_int(request.args.get('edit')))


@bp.route('/collectors/seed', methods=['POST'])
@login_required
def collectors_seed():
    d = _require_admin()
    if d:
        return d
    have = {r['ckey'] for r in q("SELECT ckey FROM agenda_minutes_collectors")}
    now, n = now_jst(), 0
    for i, (k, (name, desc, src, fn)) in enumerate(BUILTIN_COLLECTORS.items(), 1):
        if k in have:
            continue
        x("INSERT INTO agenda_minutes_collectors (ckey, name, kind, description, source_desc, priority, is_active, "
          "created_at, updated_at) VALUES (%s,%s,'builtin',%s,%s,%s,1,%s,%s)", (k, name, desc, src, i * 10, now, now))
        n += 1
    flash(f'組み込みのコレクターを {n} 人登録しました', 'ok')
    return redirect(url_for('.collectors'))


@bp.route('/collectors/save', methods=['POST'])
@login_required
def collector_save():
    d = _require_admin()
    if d:
        return d
    f = request.form
    cid = parse_int(f.get('id'))
    name = (f.get('name') or '').strip()[:128]
    if not name:
        flash('名前を入れてください', 'error')
        return redirect(url_for('.collectors'))
    pats_text = (f.get('ignore_patterns') or '').replace('\r\n', '\n').strip()
    _, bad = _patterns(pats_text)
    if bad:
        flash('無視する行の正規表現が読めません：' + '／'.join(bad), 'error')
        return redirect(url_for('.collectors', edit=cid) if cid else url_for('.collectors'))
    now = now_jst()
    vals = (name, (f.get('description') or '').strip()[:500] or None, (f.get('source_desc') or '').strip()[:500] or None,
            pats_text or None, parse_priority(f.get('priority')), 1 if f.get('is_active', '1') == '1' else 0)
    if cid:
        before = _col(cid)
        x("UPDATE agenda_minutes_collectors SET name=%s, description=%s, source_desc=%s, ignore_patterns=%s, priority=%s, "
          "is_active=%s, updated_at=%s WHERE id=%s", vals + (now, cid))
        if before and (before['ignore_patterns'] or '') != (pats_text or ''):
            # 無視する行が変わったら，今あるピンの指紋を新しい決まりでとり直す（次の実行で見かけの「変化」を出さない）
            pats, _ = _patterns(pats_text)
            n = 0
            for r in q("SELECT id, title, body_md, source_ref FROM agenda_minutes_pins WHERE collector_id = %s", (cid,)):
                x("UPDATE agenda_minutes_pins SET essence_hash = %s WHERE id = %s", (essence_hash(r, pats), r['id']))
                n += 1
            flash(f'無視する行が変わったので，ピン {n} 件の指紋をとり直しました', 'ok')
    else:
        key = 'ext_' + now.strftime('%Y%m%d%H%M%S')
        x("INSERT INTO agenda_minutes_collectors (name, description, source_desc, ignore_patterns, priority, is_active, "
          "ckey, kind, created_at, updated_at) VALUES (%s,%s,%s,%s,%s,%s,%s,'external',%s,%s)", vals + (key, now, now))
    flash('コレクターを保存しました', 'ok')
    return redirect(url_for('.collectors'))


@bp.route('/collectors/app_add', methods=['POST'])
@login_required
def collector_app_add():
    d = _require_admin()
    if d:
        return d
    name = (request.form.get('app_name') or '').strip()
    app = next((a for a in _collector_apps() if a['app_name'] == name), None)
    if app is None:
        flash('そのアプリはコレクターの口（pinapi.py）を持っていません', 'error')
        return redirect(url_for('.collectors'))
    ckey = APP_KEY + name
    if q("SELECT id FROM agenda_minutes_collectors WHERE ckey = %s", (ckey,), one=True):
        flash(f'「{app["name"]}」はもう登録してあります', 'error')
        return redirect(url_for('.collectors'))
    now = now_jst()
    x("INSERT INTO agenda_minutes_collectors (ckey, name, kind, description, source_desc, priority, is_active, "
      "created_at, updated_at) VALUES (%s,%s,'app',%s,%s,%s,1,%s,%s)",
      (ckey[:64], app['name'][:128], app['description'][:500] or None, app['source_desc'][:500] or None,
       parse_priority(request.form.get('priority')), now, now))
    flash(f'アプリ「{app["name"]}」をコレクターとして登録しました．「▶ 実行」でピンを積みます', 'ok')
    return redirect(url_for('.collectors'))


@bp.route('/collectors/slack_add', methods=['POST'])
@login_required
def collector_slack_add():
    """すらくみに保存した Slack チャンネル（FujinBot が入っている委員会のチャンネル）を1人のコレクターにする"""
    d = _require_admin()
    if d:
        return d
    api = _slack_pinapi()
    if api is None:
        flash('このサイトのすらくみにはピンの読み出し口がありません（すらくみ v2.4 以降が要ります）', 'error')
        return redirect(url_for('.collectors'))
    added = []
    chans = {c['channel_id']: c for c in api.list_channels()}
    now = now_jst()
    for cid in request.form.getlist('channel_id'):
        ch = chans.get(cid.strip())
        if not ch:
            continue
        ckey = SLACK_KEY + ch['channel_id']
        if q("SELECT id FROM agenda_minutes_collectors WHERE ckey = %s", (ckey,), one=True):
            continue
        x("INSERT INTO agenda_minutes_collectors (ckey, name, kind, description, source_desc, priority, is_active, "
          "created_at, updated_at) VALUES (%s,%s,'slack',%s,%s,%s,1,%s,%s)",
          (ckey, f'Slack #{ch["name"]}'[:128], 'すらくみに保存した委員会のチャンネルを，1スレッド1ピンにする',
           f'すらくみ #{ch["name"]}（{ch["channel_id"]}）', parse_priority(request.form.get('priority')), now, now))
        added.append('#' + ch['name'])
    if added:
        flash('すらくみのチャンネルをコレクターとしてつなぎました：' + '，'.join(added) + '．「▶ 実行」でピンを積みます', 'ok')
    else:
        flash('つなぐチャンネルを選んでください（すらくみに保存済みで，まだつないでいないもの）', 'error')
    return redirect(url_for('.collectors'))


@bp.route('/collectors/<int:cid>/delete', methods=['POST'])
@login_required
def collector_delete(cid):
    d = _require_admin()
    if d:
        return d
    c = _col(cid)
    if not c:
        abort(404)
    pin_ids = [r['id'] for r in q("SELECT id FROM agenda_minutes_pins WHERE collector_id = %s", (cid,))]
    for i in range(0, len(pin_ids), 500):
        chunk = pin_ids[i:i + 500]
        ph = ','.join(['%s'] * len(chunk))
        x(f"DELETE FROM agenda_minutes_evidence WHERE pin_id IN ({ph})", tuple(chunk))
        x(f"DELETE FROM agenda_minutes_pin_revisions WHERE pin_id IN ({ph})", tuple(chunk))
    x("DELETE FROM agenda_minutes_pins WHERE collector_id = %s", (cid,))
    x("DELETE FROM agenda_minutes_collector_runs WHERE collector_id = %s", (cid,))
    x("DELETE FROM agenda_minutes_collectors WHERE id = %s", (cid,))
    flash(f'コレクター「{c["name"]}」を，そのピン {len(pin_ids)} 件・版・実行記録・根拠の結びつけとともに削除しました', 'ok')
    return redirect(url_for('.collectors'))


@bp.route('/collectors/<int:cid>/run', methods=['POST'])
@login_required
def collector_run(cid):
    d = _require_admin()
    if d:
        return d
    uid, _ = _ctx()
    c = _col(cid)
    if not c or not _runnable(c):
        abort(404)
    try:
        cands, complete, msg = _candidates(c)
        st, run_id = merge_pins(c, cands, complete, 'run', uid, msg)
        flash(f'「{c["name"]}」を実行しました：{msg}．{_merge_message(st)}', 'ok')
    except Exception as e:
        logging.warning('agenda_minutes collector %s: %s', c['ckey'], e)
        flash(f'「{c["name"]}」を実行できませんでした（ピンナップは変えていません）：{e}', 'error')
    return redirect(url_for('.collectors'))


def _parse_pins_doc(doc):
    """持ち込みの JSON を検査して（候補，全部を見たか，誤り）にする"""
    errors, cands = [], []
    if not isinstance(doc, dict):
        return cands, False, ['JSON の一番外側はオブジェクトにしてください']
    if doc.get('export_type') not in (None,) + PINS_TYPES_OK:
        errors.append(f'export_type が {PINS_TYPE} ではありません')
    pins = doc.get('pins')
    if not isinstance(pins, list):
        return cands, False, errors + ['pins（ピンの配列）が見つかりません']
    seen = set()
    for i, p in enumerate(pins, 1):
        at = f'{i}番目のピン'
        if not isinstance(p, dict):
            errors.append(f'{at}：オブジェクトではありません'); continue
        key = str(p.get('key') or '').strip()
        title = str(p.get('title') or '').strip()
        if not key or len(key) > 255:
            errors.append(f'{at}：key（255文字まで）が要ります'); continue
        if key in seen:
            errors.append(f'{at}：key「{key}」がファイルの中で重なっています'); continue
        seen.add(key)
        if not title:
            errors.append(f'{at}（{key}）：title が要ります'); continue
        sat = pat = None
        if p.get('source_at') not in (None, ''):
            sat = parse_datetime(str(p['source_at']))
            if not sat:
                errors.append(f'{at}（{key}）：source_at は YYYY-MM-DD HH:MM で書いてください'); continue
        if p.get('pin_at') not in (None, ''):
            pat = parse_datetime(str(p['pin_at']))
            if not pat:
                errors.append(f'{at}（{key}）：pin_at は YYYY-MM-DD か YYYY-MM-DD HH:MM で書いてください'); continue
        cands.append({'key': key, 'title': title[:500], 'body_md': str(p.get('body_md') or '') or None,
                      'source_ref': str(p.get('source_ref') or '').strip() or None, 'source_at': sat, 'pin_at': pat})
    return cands, bool(doc.get('complete')), errors


@bp.route('/collectors/<int:cid>/import', methods=['POST'])
@login_required
def collector_import(cid):
    d = _require_admin()
    if d:
        return d
    uid, _ = _ctx()
    c = _col(cid)
    if not c:
        abort(404)
    fs = request.files.get('file')
    try:
        doc = json.loads((fs.read() if fs else b'').decode('utf-8-sig'))
    except (ValueError, UnicodeDecodeError) as e:
        flash(f'JSON として読めません：{e}', 'error')
        return redirect(url_for('.collectors'))
    cands, complete, errors = _parse_pins_doc(doc)
    if errors:
        flash('取り込めませんでした（何も書き込んでいません）：' + '／'.join(errors[:20]) +
              (f'　ほか {len(errors) - 20} 件' if len(errors) > 20 else ''), 'error')
        return redirect(url_for('.collectors'))
    try:
        msg = str(doc.get('note') or '')[:300] or f'{len(cands)} 件を持ち込み'
        st, run_id = merge_pins(c, cands, complete, 'import', uid, msg)
        flash(f'「{c["name"]}」に取り込みました（{"全部を見た" if complete else "一部"}）：{_merge_message(st)}', 'ok')
    except Exception as e:
        flash(f'取り込めませんでした（何も変えていません）：{e}', 'error')
    return redirect(url_for('.collectors'))


@bp.route('/collectors/<int:cid>/runs')
@login_required
def collector_runs(cid):
    d = _require_admin()
    if d:
        return d
    c = _col(cid)
    if not c:
        abort(404)
    runs = q("SELECT * FROM agenda_minutes_collector_runs WHERE collector_id = %s ORDER BY id DESC LIMIT 200", (cid,))
    for r in runs:
        r['started'] = s_dt(r['started_at'])
    return render_template('agenda_minutes/collector_runs.html', tab='collectors', c=c, runs=runs)


# ── ピンナップ ──

PIN_FILTERS = {'changed': '版が変わったもの', 'noted': '備考のあるもの', 'nodate': '日付のないもの',
               'unlinked': 'まだ根拠になっていないもの', 'linked': '根拠になっているもの'}


def _pin_where(cid, st, word, fy=None):
    where, args = [], []
    if cid:
        where.append('p.collector_id = %s'); args.append(cid)
    if st in PIN_STATUSES:
        where.append('p.status = %s'); args.append(st)
    elif st == 'changed':
        where.append('p.rev > 1')
    elif st == 'noted':
        where.append("p.note_md IS NOT NULL AND p.note_md <> ''")
    elif st == 'nodate':
        where.append('p.pin_at IS NULL')
    elif st == 'unlinked':
        where.append('NOT EXISTS (SELECT 1 FROM agenda_minutes_evidence e WHERE e.pin_id = p.id)')
    elif st == 'linked':
        where.append('EXISTS (SELECT 1 FROM agenda_minutes_evidence e WHERE e.pin_id = p.id)')
    if fy:
        where.append('p.pin_at >= %s AND p.pin_at < %s')
        args += [datetime.datetime(fy, 4, 1), datetime.datetime(fy + 1, 4, 1)]
    if word:
        where.append('(p.title LIKE %s OR p.body_md LIKE %s OR p.source_ref LIKE %s OR p.note_md LIKE %s)')
        args += [_like(word)] * 4
    return (' WHERE ' + ' AND '.join(where) if where else ''), args


@bp.route('/pinup')
@login_required
def pinup():
    d = _require_admin()
    if d:
        return d
    cid = parse_int(request.args.get('c'))
    st = request.args.get('st') or ''
    word = (request.args.get('q') or '').strip()
    fy = parse_int(request.args.get('fy'))
    w, args = _pin_where(cid, st, word, fy)
    sort = request.args.get('sort') if request.args.get('sort') in ('date', 'title', 'col') else 'date'
    desc = request.args.get('dir') == 'desc'
    dr = 'DESC' if desc else 'ASC'
    order = {'date': f"p.pin_at IS NULL, p.pin_at {dr}, c.priority, c.id, p.pin_key",
             'title': f"p.title {dr}, p.id",
             'col': f"c.priority {dr}, c.id {dr}, p.pin_key {dr}"}[sort]
    total = q("SELECT COUNT(*) AS n FROM agenda_minutes_pins p" + w, tuple(args), one=True)['n']
    rows = q("SELECT p.id, p.title, p.source_ref, p.status, p.rev, p.confirmed_at, p.pin_at, p.pin_at_manual, p.note_md, "
             "c.name AS cname, c.id AS cid, (SELECT COUNT(*) FROM agenda_minutes_evidence e WHERE e.pin_id = p.id) AS n_ev "
             "FROM agenda_minutes_pins p JOIN agenda_minutes_collectors c ON c.id = p.collector_id"
             + w + " ORDER BY " + order + " LIMIT 2000", tuple(args))
    items = [{'id': r['id'], 'title': r['title'], 'source_ref': r['source_ref'] or '', 'cname': r['cname'],
              'cid': r['cid'], 'status': r['status'], 'status_label': PIN_STATUSES.get(r['status'], r['status']),
              'rev': r['rev'], 'confirmed': s_dt(r['confirmed_at']), 'pin_date': s_date(r['pin_at']),
              'pin_at_manual': r['pin_at_manual'], 'note_md': r['note_md'] or '', 'note_html': _md(r['note_md']),
              'n_ev': r['n_ev']} for r in rows]
    cols = q("SELECT id, name FROM agenda_minutes_collectors ORDER BY priority, id")
    n_nodate = (q("SELECT COUNT(*) AS n FROM agenda_minutes_pins WHERE pin_at IS NULL", one=True) or {}).get('n', 0)
    return render_template('agenda_minutes/pinup.html', tab='pinup', items=items, total=total, cols=cols, cid=cid,
                           st=st, word=word, fy=fy, fys=list(range(current_fy(), FLOW_FY_FROM - 11, -1)),
                           sort=sort, desc=desc, statuses=PIN_STATUSES, filters=PIN_FILTERS, n_nodate=n_nodate,
                           back=request.full_path.rstrip('?'))


@bp.route('/pinup/<int:pid>')
@login_required
def pin(pid):
    d = _require_admin()
    if d:
        return d
    p = q("SELECT p.*, c.name AS cname, c.ckey FROM agenda_minutes_pins p "
          "JOIN agenda_minutes_collectors c ON c.id = p.collector_id WHERE p.id = %s", (pid,), one=True)
    if not p:
        abort(404)
    p['body_html'] = _md(p['body_md'])
    p['status_label'] = PIN_STATUSES.get(p['status'], p['status'])
    for k in ('created_at', 'changed_at', 'confirmed_at', 'source_at', 'note_at'):
        p[k + '_s'] = s_dt(p[k])
    p['pin_date'] = s_date(p['pin_at'])
    p['note_html'] = _md(p['note_md'])
    p['note_by_name'] = _user_name(p['note_by']) if p['note_by'] else ''
    revs = q("SELECT * FROM agenda_minutes_pin_revisions WHERE pin_id = %s ORDER BY rev DESC", (pid,))
    for r in revs:
        r['body_html'] = _md(r['body_md'])
        r['recorded'] = s_dt(r['recorded_at'])
    uses = []
    for r in q("SELECT m.id, m.band_id, m.held_at, b.name AS bname FROM agenda_minutes_evidence e "
               "JOIN agenda_minutes_minutes m ON m.id = e.minute_id JOIN agenda_minutes_bands b ON b.id = m.band_id "
               "WHERE e.pin_id = %s ORDER BY m.held_at, m.id", (pid,)):
        uses.append({'id': r['id'], 'band_id': r['band_id'], 'bname': r['bname'], 'held_label': held_label(r['held_at'])})
    bands = q("SELECT id, name FROM agenda_minutes_bands ORDER BY priority, id")
    return render_template('agenda_minutes/pin.html', tab='pinup', p=p, revs=revs, uses=uses, bands=bands,
                           guess=s_date(p['pin_at']) or '')


def _user_name(uid):
    try:
        r = q("SELECT * FROM users WHERE id = %s", (uid,), one=True)
    except Exception:
        return ''
    if not r:
        return ''
    return r.get('full_name') or r.get('name') or r.get('display_name') or r.get('username') or str(uid)


@bp.route('/pinup/<int:pid>/meta', methods=['POST'])
@login_required
def pin_meta(pid):
    """代表日時と備考を書く．空の日時はコレクターの値に戻す"""
    d = _require_admin()
    if d:
        return d
    uid, _ = _ctx()
    p = q("SELECT id, pin_at, pin_at_manual, note_md FROM agenda_minutes_pins WHERE id = %s", (pid,), one=True)
    if not p:
        abort(404)
    f = request.form
    back = f.get('back') or ''
    if not back.startswith(url_for('.pinup')):
        back = url_for('.pin', pid=pid)
    raw = (f.get('pin_at') or '').strip()
    if raw:
        pat = parse_datetime(raw)
        if not pat:
            flash('代表日時は YYYY-MM-DD で入れてください', 'error')
            return redirect(back)
        if s_date(p['pin_at']) != raw[:10]:
            x("UPDATE agenda_minutes_pins SET pin_at=%s, pin_at_manual=1 WHERE id=%s", (pat, pid))
    elif p['pin_at_manual'] == 1:
        x("UPDATE agenda_minutes_pins SET pin_at=NULL, pin_at_manual=0 WHERE id=%s", (pid,))
    note = (f.get('note_md') or '').replace('\r\n', '\n').strip()
    if note != (p['note_md'] or ''):
        x("UPDATE agenda_minutes_pins SET note_md=%s, note_by=%s, note_at=%s WHERE id=%s",
          (note or None, uid, now_jst(), pid))
    flash('代表日時と備考を保存しました', 'ok')
    return redirect(back + (f'#pin{pid}' if back.startswith(url_for('.pinup')) else ''))


@bp.route('/pinup/<int:pid>/link', methods=['POST'])
@login_required
def pin_link(pid):
    """このピンを，ある回の根拠にする．回の ID を書くか，委員会と開催日時を選ぶ（その回が無ければ作る）"""
    d = _require_admin()
    if d:
        return d
    uid, _ = _ctx()
    if not q("SELECT id FROM agenda_minutes_pins WHERE id = %s", (pid,), one=True):
        abort(404)
    f = request.form
    mid = parse_int(f.get('minute_id'))
    if mid:
        if not _minute_row(mid):
            flash(f'回 ID {mid} は見つかりません', 'error')
            return redirect(url_for('.pin', pid=pid))
    else:
        bid = parse_int(f.get('band_id'))
        held = parse_datetime(f.get('held_at'))
        if not _band(bid) or not held:
            flash('回の ID か，委員会と開催日時を入れてください', 'error')
            return redirect(url_for('.pin', pid=pid))
        r = q("SELECT id FROM agenda_minutes_minutes WHERE band_id = %s AND held_at = %s ORDER BY id", (bid, held), one=True)
        if r:
            mid = r['id']
        else:
            now = now_jst()
            mid = x("INSERT INTO agenda_minutes_minutes (band_id, held_at, updated_by, created_at, updated_at) "
                    "VALUES (%s,%s,%s,%s,%s)", (bid, held, uid, now, now))
            flash(f'回がまだ無かったので作りました（ID {mid}．本文は台帳で書いてください）', 'ok')
    x("INSERT IGNORE INTO agenda_minutes_evidence (minute_id, pin_id, created_by, created_at) VALUES (%s,%s,%s,%s)",
      (mid, pid, uid, now_jst()))
    flash('根拠として結びつけました', 'ok')
    return redirect(url_for('.pin', pid=pid))


@bp.route('/pinup/<int:pid>/unlink/<int:mid>', methods=['POST'])
@login_required
def pin_unlink(pid, mid):
    d = _require_admin()
    if d:
        return d
    x("DELETE FROM agenda_minutes_evidence WHERE pin_id = %s AND minute_id = %s", (pid, mid))
    flash('根拠の結びつけを外しました', 'ok')
    return redirect(url_for('.pin', pid=pid))


@bp.route('/pinup/guess_dates', methods=['POST'])
@login_required
def pinup_guess_dates():
    """日付のないピンに，題名・本文から推定した日付を入れる（人が直したピンは触らない）"""
    d = _require_admin()
    if d:
        return d
    n = m = 0
    for r in q("SELECT id, title, body_md FROM agenda_minutes_pins WHERE pin_at IS NULL AND pin_at_manual <> 1"):
        gd = guess_pin_date(r['title'], r['body_md'])
        if gd:
            x("UPDATE agenda_minutes_pins SET pin_at=%s, pin_at_manual=2 WHERE id=%s", (gd, r['id']))
            n += 1
        else:
            m += 1
    flash(f'日付のないピンのうち {n} 件に，題名・本文から推定した日付を入れました'
          + (f'（{m} 件は見つかりませんでした）' if m else ''), 'ok')
    return redirect(_back(url_for('.pinup')))


@bp.route('/pinup/export')
@login_required
def pinup_export():
    """ピンナップの書き出し．Claude に紐づけを頼むときの材料になる．
    絞り込み（コレクター・状態・年度・語句）はピンナップの画面と同じ．
    各ピンには id・コレクターのキー・ピンのキーと，いま根拠にしている回（minutes）が付く"""
    d = _require_admin()
    if d:
        return d
    cid = parse_int(request.args.get('c'))
    st = request.args.get('st') or ''
    fy = parse_int(request.args.get('fy'))
    word = (request.args.get('q') or '').strip()
    w, args = _pin_where(cid, st, word, fy)
    rows = q("SELECT p.*, c.name AS cname, c.ckey FROM agenda_minutes_pins p "
             "JOIN agenda_minutes_collectors c ON c.id = p.collector_id" + w + " ORDER BY c.priority, c.id, p.pin_key",
             tuple(args))
    uses = collections.defaultdict(list)
    ids = [r['id'] for r in rows]
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        ph = ','.join(['%s'] * len(chunk))
        for r in q(f"SELECT e.pin_id, m.id, m.held_at, b.name FROM agenda_minutes_evidence e "
                   f"JOIN agenda_minutes_minutes m ON m.id = e.minute_id JOIN agenda_minutes_bands b ON b.id = m.band_id "
                   f"WHERE e.pin_id IN ({ph})", tuple(chunk)):
            uses[r['pin_id']].append({'minute_id': r['id'], 'band': r['name'], 'held_at': s_ts(r['held_at'])})
    out = {'export_type': PINS_TYPE, 'format_version': 1, 'exported_at': s_dt(now_jst()),
           'filter': {'collector_id': cid, 'status': st or None, 'fiscal_year': fy, 'q': word or None},
           'bands': [b['name'] for b in q("SELECT name FROM agenda_minutes_bands ORDER BY priority, id")],
           'pins': [{'id': r['id'], 'collector': r['ckey'], 'collector_name': r['cname'], 'key': r['pin_key'],
                     'title': r['title'], 'body_md': r['body_md'], 'source_ref': r['source_ref'],
                     'source_at': s_ts(r['source_at']) or None, 'pin_at': s_ts(r['pin_at']) or None,
                     'note_md': r['note_md'] or None, 'status': r['status'], 'rev': r['rev'],
                     'minutes': uses.get(r['id'], [])} for r in rows]}
    fn = f"giji_pinup_{'c' + str(cid) if cid else 'all'}{'_' + st if st else ''}_{now_jst().strftime('%Y%m%d_%H%M%S')}.json"
    return Response(json.dumps(out, ensure_ascii=False, indent=1), mimetype='application/json',
                    headers={'Content-Disposition': f'attachment; filename={fn}'})
