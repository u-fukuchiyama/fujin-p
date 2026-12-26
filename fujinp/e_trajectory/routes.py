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
e_trajectory routes.py
Eトラ — 事業台帳・事業×年度の2次元表・サンキー図

設計方針:
  - 単位は事業．事業台帳（e_trajectory_projects）に年度ごとの値
    （経費・予算・決算），時点つきの執行額，年度ごとの情報源を付ける．
  - サンキー図に送るのは「経費」だけ（予算・決算のどちらを入れるかは入力者が決める）．
  - 事業の親子関係は台帳では持たない（備考に書く）．親子はサンキー図の定義ごとに持つ．
  - 並びは順位数（小数点以下2桁）の小さい順．
  - 外部資金とりまとめタブは，年度ごとに外部資金を ANNUAL REPORT（年報第8章）に準じた形で見せる表示用のタブ．
    元は外部資金台帳（e_trajectory_funds）で，公式テーブル（T_06_03・T_06_04）から取り込む．
    表示のときは公式テーブルを読まない．画面で変えられるのは表示順位数だけ．
  - とりまとめタブは，年度と区分を指定して事業の一覧（事業台帳へのポインタつき）を出す．
    並びは「年度×区分」ごとの表示順位数（e_trajectory_summary_orders）で，無ければ台帳の順位数．
  - 編集は admin と「Eトラ_編集者」グループ．閲覧は事業ごと・図ごとに
    6段の公開範囲（open／public／domestic／domestic_group／group／private）で決める．
    判定は ACCESS_POLICIES と can_view() の1か所だけで行う．
  - どの入口（画面・単独ページ・テキスト版・API）もログインが要る（require_login）．
  - 表示タブで，図を縦に並べ，年度の流れの図は横軸（年度）と縮尺をそろえて見比べる．
    並べる順は図の順位数，積み方（積み上げ／吊り下げ）は図ごとに持つ（既定は積み上げ）．
    年度の目盛りは積み方にかかわらず図の下に置く．
  - データダウンロード（スナップショット）とデータアップロードの「置き換え」は対になっていて，
    ダウンロードしたものを置き換えで戻すと，台帳と図の定義が id まで含めて元どおりになる．
"""
import re
import json
import unicodedata
import datetime
import logging
from decimal import Decimal, InvalidOperation

from pytz import timezone
from flask import render_template, request, jsonify, session, redirect, url_for, g, Response
from markupsafe import escape
import mysql.connector

from db import DatabaseConfig
from auth import redirect_to_dashboard

from . import e_trajectory_bp

JST = timezone('Asia/Tokyo')

# ────────────────────────────────────────────
# 定数
# ────────────────────────────────────────────

EDITOR_GROUP = 'Eトラ_編集者'     # 編集できるグループ（admin は常に編集可）

# 公開範囲の定義表（唯一の正）．並びは広い順．
#   everyone : ログインなしでも見える（ただし Eトラは require_login で全入口にログインを求めるので，
#              いまは「ログインした全員」と同じ働きになる）
#   logged   : ログインした全員が見える
#   regular  : users.category = 'regular' が見える
#   groups   : 指定グループの構成員が見える
# admin と編集者は，公開範囲にかかわらずすべて見える．
ACCESS_POLICIES = {
    'open':           {'label': '🔓 公開（Eトラではログインした全員と同じ）', 'everyone': True,  'logged': True,  'regular': True,  'groups': False},
    'public':         {'label': '🌐 ログインした全員',     'everyone': False, 'logged': True,  'regular': True,  'groups': False},
    'domestic':       {'label': '🏫 構成員（regular）',    'everyone': False, 'logged': False, 'regular': True,  'groups': False},
    'domestic_group': {'label': '🏫👥 構成員＋グループ',   'everyone': False, 'logged': False, 'regular': True,  'groups': True},
    'group':          {'label': '👥 グループ',             'everyone': False, 'logged': False, 'regular': False, 'groups': True},
    'private':        {'label': '🔒 admin と編集者だけ',   'everyone': False, 'logged': False, 'regular': False, 'groups': False},
}
POLICY_ORDER = ['open', 'public', 'domestic', 'domestic_group', 'group', 'private']
DEFAULT_POLICY = 'domestic'

MEASURES = {'expense': '経費', 'budget': '予算', 'settlement': '決算'}
CHART_TYPES = {'stream': '年度の流れ', 'tree': '年度内の分岐'}
STACKS = {'bottom': '積み上げ（下にそろえて上へ）', 'top': '吊り下げ（上にそろえて下へ）'}   # 年度の流れの図の積み方

YEAR_MIN, YEAR_MAX = 1990, 2100
ALL_CATEGORIES = '*'     # とりまとめで「すべての区分」を表す鍵（区分なしは ''）

# ── 外部資金とりまとめ ──
# 取り込み元の公式テーブル（取り込みのときだけ読む）．cols は 外部資金台帳の項目 → 公式テーブルの列
FUND_SOURCES = [
    {'table': 'T_06_03_競争的研究資金',
     'cols': {'key': '整理番号', 'year': '年度', 'role': '代表者・分担者', 'affiliation': '所属', 'person': '担当者',
              'program': '研究種別', 'kind': '研究種目', 'title': '研究課題',
              'expense': '経費', 'direct': '直接経費', 'indirect': '間接経費'}},
    {'table': 'T_06_04_受託共同研究事業費受入実績',
     'cols': {'key': '整理番号', 'year': '委託年度', 'partner': '委託者', 'title': '内容', 'affiliation': '所属',
              'person': '担当者', 'expense': '経費', 'direct': '直接経費', 'indirect': '間接経費', 'note': '備考'}},
]
# 公式テーブルのある DB．None なら PythonAnywhere の決まりに従い「ユーザ名$ユーザ名」（fujinp なら fujinp$fujinp）
OFFICIAL_DB = None
# 系列（整理番号 年度_系列_番号／年度-系列-番号 の真ん中）ごとの見せ方．並びはこの順．
#   split    研究代表者／研究分担者に分け，その中を所属ごとにまとめる
#   persons  見出しに人数を出す
#   amount   金額（direct＝直接経費，expense＝経費）
#   col2     2列目に出す項目（kind＝研究種目（無ければ研究種別），program＝研究種別，partner＝委託者など）
FUND_SERIES = [
    {'key': '科研費', 'label': '科学研究費助成事業', 'split': True, 'persons': True, 'amount': 'direct',
     'amount_label': '直接経費', 'col2': 'kind', 'col2_label': '研究種目', 'title_label': '研究課題名', 'note': ''},
    {'key': 'その他研究助成', 'label': '民間研究助成', 'split': False, 'persons': True, 'amount': 'expense',
     'amount_label': '受入額', 'col2': 'program', 'col2_label': '外部資金名称', 'title_label': '研究課題名',
     'note': '※ 受入額：間接経費を含む'},
    {'key': '受託研究', 'label': '受託研究', 'split': False, 'persons': False, 'amount': 'expense',
     'amount_label': '受入額', 'col2': 'partner', 'col2_label': '委託機関', 'title_label': '研究課題名',
     'note': '※ 合計額：間接経費を含む'},
    {'key': '受託事業', 'label': '受託事業', 'split': False, 'persons': False, 'amount': 'expense',
     'amount_label': '受入額', 'col2': 'partner', 'col2_label': '委託機関', 'title_label': '事業名',
     'note': '※ 合計額：間接経費を含む'},
    {'key': '共同研究', 'label': '共同研究', 'split': False, 'persons': False, 'amount': 'expense',
     'amount_label': '受入額', 'col2': 'partner', 'col2_label': '共同研究機関', 'title_label': '研究課題名',
     'note': '※ 合計額：間接経費を含む'},
    {'key': '共同事業', 'label': '共同事業', 'split': False, 'persons': False, 'amount': 'expense',
     'amount_label': '受入額', 'col2': 'partner', 'col2_label': '共同事業機関', 'title_label': '事業名',
     'note': '※ 合計額：間接経費を含む'},
]
ROLE_LABELS = [('代表', '研究代表者'), ('分担', '研究分担者')]
FUNDS_DEFAULT_FROM, FUNDS_DEFAULT_TO = 2016, 2025   # 外部資金とりまとめの年度の範囲の初期値（画面で書き換えられる）
FUND_TEXT_LIMITS = {'series': 50, 'role': 20, 'affiliation': 100, 'person': 200, 'program': 200, 'kind': 200,
                    'partner': 300, 'title': 500}
URL_RE = re.compile(r'^https?://', re.I)


def get_jst_now():
    return datetime.datetime.now(JST).replace(tzinfo=None)


def fmt_datetime(d):
    if d is None:
        return ''
    if isinstance(d, (datetime.datetime, datetime.date)):
        return d.strftime('%Y-%m-%d %H:%M')
    return str(d)


def fmt_date(d):
    if d is None:
        return ''
    if isinstance(d, (datetime.datetime, datetime.date)):
        return d.strftime('%Y-%m-%d')
    return str(d)


def jv(v):
    """JSON に出せる値へ（日時は文字列，Decimal は数）"""
    if isinstance(v, Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    if isinstance(v, datetime.datetime):
        return fmt_datetime(v)
    if isinstance(v, datetime.date):
        return fmt_date(v)
    if isinstance(v, bytes):
        return v.decode('utf-8', errors='replace')
    return v


def jrow(r):
    return {k: jv(v) for k, v in r.items()} if r else None


def order_str(v):
    """順位数を常に小数点以下2桁の文字列で表す"""
    try:
        return '%.2f' % Decimal(str(v if v is not None else 0))
    except (InvalidOperation, ValueError):
        return '0.00'


# ────────────────────────────────────────────
# DB ヘルパー
# ────────────────────────────────────────────

def _connect():
    return mysql.connector.connect(**DatabaseConfig.default())


def q(sql, params=()):
    conn = _connect()
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute(sql, params)
        rows = cur.fetchall()
        cur.close()
        return rows
    finally:
        conn.close()


def q1(sql, params=()):
    rows = q(sql, params)
    return rows[0] if rows else None


class Tx:
    """書き込みのトランザクション．例外が出たら rollback する"""
    def __enter__(self):
        self.conn = _connect()
        self.cur = self.conn.cursor(dictionary=True)
        return self.cur

    def __exit__(self, et, ev, tb):
        try:
            if et is None:
                self.conn.commit()
            else:
                self.conn.rollback()
        finally:
            try:
                self.cur.close()
            finally:
                self.conn.close()
        return False


def _in(ids):
    """IN 句のプレースホルダ"""
    return ','.join(['%s'] * len(ids))


def hist(cur, entity, entity_id, action, before, after):
    """更新記録（書き換える直前の版と直後の版）"""
    cur.execute(
        "INSERT INTO e_trajectory_history (entity, entity_id, action, before_json, after_json, user_id, created_at) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s)",
        (entity, entity_id, action,
         json.dumps(jrow(before), ensure_ascii=False) if before else None,
         json.dumps(jrow(after), ensure_ascii=False) if after else None,
         current_user_id() or None, get_jst_now()))


# ────────────────────────────────────────────
# 利用者と権限
# ────────────────────────────────────────────

def _ug(name):
    """ユーザとグループの公開APIを遅延で取り込む"""
    from fujinp.user_groups import utils
    return getattr(utils, name)


def current_user_id():
    try:
        return int(session.get('user_id') or 0)
    except (TypeError, ValueError):
        return 0


def current_user():
    """ログイン中の利用者 {id, full_name, category}．未ログインは None（リクエスト内で1回だけ引く）"""
    if 'et_user' in g:
        return g.et_user
    user = None
    uid = current_user_id()
    if uid:
        try:
            user = q1("SELECT id, full_name, category FROM users WHERE id = %s", (uid,))
        except Exception as e:
            logging.error("e_trajectory current_user: %s", e)
    g.et_user = user
    return user


def is_admin():
    u = current_user()
    return bool(u and u.get('category') == 'admin')


def can_edit():
    if 'et_can_edit' in g:
        return g.et_can_edit
    ok = False
    u = current_user()
    if u:
        if u.get('category') == 'admin':
            ok = True
        else:
            try:
                ok = bool(_ug('user_is_in_group')(u['id'], EDITOR_GROUP))
            except Exception as e:
                logging.error("e_trajectory can_edit: %s", e)
                ok = False
    g.et_can_edit = ok
    return ok


def my_group_ids():
    if 'et_groups' in g:
        return g.et_groups
    ids = set()
    u = current_user()
    if u:
        try:
            ids = set(_ug('get_user_group_ids')(u['id']))
        except Exception as e:
            logging.error("e_trajectory my_group_ids: %s", e)
    g.et_groups = ids
    return ids


def can_view(policy, allowed_group_ids):
    """公開範囲の判定（ACCESS_POLICIES を唯一の根拠とする）"""
    spec = ACCESS_POLICIES.get(policy)
    if spec and spec['everyone']:
        return True
    u = current_user()
    if not u:
        return False
    if u.get('category') == 'admin' or can_edit():
        return True
    if spec is None:
        return False
    if spec['logged']:
        return True
    if spec['regular'] and u.get('category') == 'regular':
        return True
    if spec['groups'] and allowed_group_ids:
        return bool(set(allowed_group_ids) & my_group_ids())
    return False


def editor_required_json():
    if not can_edit():
        return jsonify({'success': False, 'error': '編集の権限がありません'}), 403
    return None


# ────────────────────────────────────────────
# 入力の解釈
# ────────────────────────────────────────────

def p_text(v, limit=None):
    s = (v if v is not None else '')
    s = str(s).strip()
    if limit:
        s = s[:limit]
    return s


def p_amount(v):
    """金額（円）．空なら None．カンマ・円・空白は無視"""
    if v is None:
        return None
    s = re.sub(r'[,，円\s]', '', str(v))
    if s == '':
        return None
    try:
        return int(Decimal(s).to_integral_value())
    except (InvalidOperation, ValueError):
        raise ValueError('金額を読めません：%s' % v)


def p_order(v):
    if v is None or str(v).strip() == '':
        return Decimal('0.00')
    try:
        return Decimal(str(v).strip()).quantize(Decimal('0.01'))
    except (InvalidOperation, ValueError):
        raise ValueError('順位数を読めません：%s' % v)


def p_year(v):
    try:
        y = int(str(v).strip())
    except (TypeError, ValueError):
        raise ValueError('年度を読めません：%s' % v)
    if not (YEAR_MIN <= y <= YEAR_MAX):
        raise ValueError('年度が範囲外です：%s' % v)
    return y


def p_date(v):
    s = p_text(v)
    if not s:
        return None
    try:
        return datetime.datetime.strptime(s[:10], '%Y-%m-%d').date()
    except ValueError:
        raise ValueError('日付は YYYY-MM-DD で書いてください：%s' % v)


def p_policy(v):
    v = p_text(v)
    return v if v in ACCESS_POLICIES else DEFAULT_POLICY


def p_group_ids(lst):
    out = []
    for x in lst or []:
        try:
            out.append(int(x))
        except (TypeError, ValueError):
            pass
    return sorted(set(out))


def p_url(v):
    s = p_text(v, 1000)
    if s and not URL_RE.match(s):
        raise ValueError('URL は http:// か https:// で始めてください')
    return s


# ────────────────────────────────────────────
# 読み出し（閲覧範囲で絞る）
# ────────────────────────────────────────────

def _group_map(table, key):
    rows = q("SELECT %s AS k, group_id FROM %s" % (key, table))
    m = {}
    for r in rows:
        m.setdefault(r['k'], []).append(r['group_id'])
    return m


def all_groups():
    try:
        return q("SELECT id, name FROM user_groups ORDER BY name")
    except Exception as e:
        logging.error("e_trajectory all_groups: %s", e)
        return []


def load_projects(visible_only=True):
    rows = q("SELECT * FROM e_trajectory_projects ORDER BY sort_order, id")
    gm = _group_map('e_trajectory_project_groups', 'project_id')
    out = []
    for r in rows:
        r['group_ids'] = gm.get(r['id'], [])
        if visible_only and not can_view(r['access_policy'], r['group_ids']):
            continue
        out.append(r)
    return out


def load_project(pid):
    r = q1("SELECT * FROM e_trajectory_projects WHERE id = %s", (pid,))
    if not r:
        return None
    r['group_ids'] = [x['group_id'] for x in q(
        "SELECT group_id FROM e_trajectory_project_groups WHERE project_id = %s", (pid,))]
    return r


def load_charts(visible_only=True):
    rows = q("SELECT * FROM e_trajectory_charts ORDER BY sort_order, id")
    gm = _group_map('e_trajectory_chart_groups', 'chart_id')
    out = []
    for r in rows:
        r['group_ids'] = gm.get(r['id'], [])
        if visible_only and not can_view(r['access_policy'], r['group_ids']):
            continue
        out.append(r)
    return out


def load_chart(cid):
    r = q1("SELECT * FROM e_trajectory_charts WHERE id = %s", (cid,))
    if not r:
        return None
    r['group_ids'] = [x['group_id'] for x in q(
        "SELECT group_id FROM e_trajectory_chart_groups WHERE chart_id = %s", (cid,))]
    r['nodes'] = q("SELECT project_id, sort_order, parent_project_id FROM e_trajectory_chart_nodes "
                   "WHERE chart_id = %s ORDER BY sort_order, id", (cid,))
    return r


def project_public(r, with_acl=None):
    """事業の行を JSON 用に．公開範囲とグループは編集者にだけ見せる"""
    if with_acl is None:
        with_acl = can_edit()
    d = {
        'id': r['id'], 'code': r.get('code') or '', 'name': r['name'],
        'category': r.get('category') or '', 'note': r.get('note') or '',
        'sort_order': order_str(r.get('sort_order')),
        'updated_at': fmt_datetime(r.get('updated_at')),
    }
    if with_acl:
        d['access_policy'] = r.get('access_policy')
        d['group_ids'] = r.get('group_ids', [])
    return d


def year_values(pids, measure=None, y_from=None, y_to=None):
    if not pids:
        return []
    sql = ("SELECT project_id, fiscal_year, expense, budget, settlement, note FROM e_trajectory_years "
           "WHERE project_id IN (%s)" % _in(pids))
    params = list(pids)
    if y_from is not None:
        sql += " AND fiscal_year >= %s"
        params.append(y_from)
    if y_to is not None:
        sql += " AND fiscal_year <= %s"
        params.append(y_to)
    sql += " ORDER BY fiscal_year"
    return q(sql, tuple(params))


def build_matrix(measure, y_from=None, y_to=None, keyword=''):
    if measure not in MEASURES:
        measure = 'expense'
    projects = load_projects()
    if keyword:
        kw = keyword.lower()
        projects = [p for p in projects if kw in (p['name'] + ' ' + (p.get('category') or '') + ' '
                                                   + (p.get('code') or '') + ' ' + (p.get('note') or '')).lower()]
    pids = [p['id'] for p in projects]
    vals = year_values(pids, measure, y_from, y_to)
    years = sorted({v['fiscal_year'] for v in vals if v[measure] is not None})
    if y_from is not None and y_to is not None and y_from <= y_to and y_to - y_from <= 60:
        years = list(range(y_from, y_to + 1))
    elif years:
        years = list(range(years[0], years[-1] + 1))
    by = {}
    for v in vals:
        by.setdefault(v['project_id'], {})[v['fiscal_year']] = jv(v[measure])
    rows = []
    for p in projects:
        d = project_public(p, with_acl=False)
        d['values'] = {str(y): by.get(p['id'], {}).get(y) for y in years}
        rows.append(d)
    totals = {str(y): sum((r['values'][str(y)] or 0) for r in rows) for y in years}
    return {'measure': measure, 'measure_label': MEASURES[measure], 'years': years,
            'rows': rows, 'totals': totals}


# ────────────────────────────────────────────
# とりまとめ（年度×区分ごとの事業の一覧）
# ────────────────────────────────────────────

def fiscal_year_now():
    d = get_jst_now()
    return d.year if d.month >= 4 else d.year - 1


def category_label(c):
    if c == ALL_CATEGORIES:
        return '（すべての区分）'
    return c if c else '（区分なし）'


def build_summary(year=None, category=None):
    """
    年度と区分を指定して，その年度に記録（年度の値・執行額・情報源のどれか）のある見える事業を並べる．
    並びは「年度×区分」の表示順位数（e_trajectory_summary_orders），無ければ台帳の順位数，次に id．
    year が None なら今年度（無ければ記録のある最新の年度），category が None ならすべての区分．
    """
    projects = load_projects()
    byp = {p['id']: p for p in projects}
    pids = list(byp)
    acts = {}
    if pids:
        for t in ('e_trajectory_years', 'e_trajectory_executions', 'e_trajectory_sources'):
            for r in q("SELECT DISTINCT project_id, fiscal_year FROM %s WHERE project_id IN (%s)" % (t, _in(pids)),
                       tuple(pids)):
                acts.setdefault(r['fiscal_year'], set()).add(r['project_id'])
    years = sorted(acts)
    if year is None:
        fy = fiscal_year_now()
        year = fy if fy in acts else (years[-1] if years else fy)
    if category is None:
        category = ALL_CATEGORIES
    members = [byp[pid] for pid in acts.get(year, set())]
    if category != ALL_CATEGORIES:
        members = [p for p in members if (p.get('category') or '') == category]
    ids = [p['id'] for p in members]
    orders, vals, nexec, nsrc = {}, {}, {}, {}
    if ids:
        ph = _in(ids)
        for r in q("SELECT project_id, sort_order FROM e_trajectory_summary_orders "
                   "WHERE fiscal_year = %%s AND category = %%s AND project_id IN (%s)" % ph,
                   (year, category) + tuple(ids)):
            orders[r['project_id']] = Decimal(str(r['sort_order']))
        for r in q("SELECT project_id, expense, budget, settlement FROM e_trajectory_years "
                   "WHERE fiscal_year = %%s AND project_id IN (%s)" % ph, (year,) + tuple(ids)):
            vals[r['project_id']] = r
        for r in q("SELECT project_id, COUNT(*) AS n FROM e_trajectory_executions "
                   "WHERE fiscal_year = %%s AND project_id IN (%s) GROUP BY project_id" % ph, (year,) + tuple(ids)):
            nexec[r['project_id']] = r['n']
        for r in q("SELECT project_id, COUNT(*) AS n FROM e_trajectory_sources "
                   "WHERE fiscal_year = %%s AND project_id IN (%s) GROUP BY project_id" % ph, (year,) + tuple(ids)):
            nsrc[r['project_id']] = r['n']

    def ledger(p):
        return Decimal(str(p.get('sort_order') or 0))

    members.sort(key=lambda p: (orders.get(p['id'], ledger(p)), ledger(p), p['id']))
    rows = []
    totals = {k: None for k in MEASURES}
    for p in members:
        d = project_public(p, with_acl=False)
        pid = p['id']
        d['order'] = order_str(orders.get(pid, ledger(p)))
        d['order_set'] = pid in orders
        d['ledger_order'] = order_str(ledger(p))
        v = vals.get(pid) or {}
        for k in MEASURES:
            d[k] = jv(v.get(k))
            if d[k] is not None:
                totals[k] = (totals[k] or 0) + d[k]
        d['executions'] = int(nexec.get(pid, 0))
        d['sources'] = int(nsrc.get(pid, 0))
        rows.append(d)
    cats = sorted({p.get('category') or '' for p in projects})
    if category not in cats and category != ALL_CATEGORIES:
        cats.append(category)
    if year not in years:
        years = sorted(years + [year])
    return {'year': year, 'category': category, 'category_label': category_label(category),
            'years': years,
            'categories': [{'key': ALL_CATEGORIES, 'label': category_label(ALL_CATEGORIES)}] +
                          [{'key': c, 'label': category_label(c)} for c in cats],
            'rows': rows, 'totals': totals}


# ────────────────────────────────────────────
# 外部資金とりまとめ（外部資金台帳 e_trajectory_funds）
# ────────────────────────────────────────────

def _norm_title(t):
    return re.sub(r'[\s|｜]+', '', unicodedata.normalize('NFKC', str(t or '')))


def _parse_key(key):
    """整理番号 → (系列, 番号)．2025_科研費_01／2025-受託事業-1／2026-01 のどれも読む"""
    m = re.match(r'^\d+[_-](.+)[_-](\d+)$', key or '')
    if m:
        return m.group(1), Decimal(m.group(2))
    m = re.search(r'(\d+)$', key or '')
    return '', (Decimal(m.group(1)) if m else Decimal('0'))


def official_db(src):
    """公式テーブルのある DB の名前（取り込み元ごとの db → OFFICIAL_DB → ユーザ名$ユーザ名）"""
    if src.get('db'):
        return src['db']
    if OFFICIAL_DB:
        return OFFICIAL_DB
    user = str(DatabaseConfig.default().get('user') or '')
    return '%s$%s' % (user, user) if user else ''


def read_official(src):
    """取り込みのときだけ使う．公式テーブルの全行"""
    t = src['table']
    dbn = official_db(src)
    ft = '`%s`.`%s`' % (dbn.replace('`', ''), t.replace('`', ''))
    try:
        cols = [r['Field'] for r in q("SHOW COLUMNS FROM %s" % ft)]
    except mysql.connector.Error as e:
        raise ValueError('公式テーブル %s.%s を読めません（%s）' % (dbn, t, getattr(e, 'msg', e)))
    missing = [c for c in src['cols'].values() if c not in cols]
    if missing:
        raise ValueError('公式テーブル %s.%s に列がありません：%s（いまの列：%s）' % (dbn, t, '，'.join(missing), '，'.join(cols)))
    return q("SELECT * FROM %s" % ft)


def series_conf(key):
    for f in FUND_SERIES:
        if f['key'] == key:
            return f
    return {'key': key, 'label': key or '（種別なし）', 'split': False, 'persons': False, 'amount': 'expense',
            'amount_label': '受入額', 'col2': 'partner', 'col2_label': '相手先', 'title_label': '名称', 'note': ''}


def _project_matcher():
    """事業台帳へのポインタ：研究課題名・事業名と事業名を照らし，1件に決まるときだけ結ぶ"""
    ps = [(p['id'], _norm_title(p['name']), _norm_title(str(p['name']).split('｜')[-1]))
          for p in load_projects(visible_only=False)]

    def match(title):
        t = _norm_title(title)
        if not t:
            return None
        for cands in ([i for i, n, last in ps if n == t],
                      [i for i, n, last in ps if last == t],
                      [i for i, n, last in ps if t in n or (len(last) >= 8 and last in t)]):
            if len(cands) == 1:
                return cands[0]
            if len(cands) > 1:
                return None
        return None
    return match


def run_funds_import(dry_run):
    """
    公式テーブル（FUND_SOURCES）の全行を外部資金台帳に取り込む．公式テーブルに合わせて書き換え，表示順位数は残す．
    公式テーブルから消えた行は台帳からも消す．新しい行の表示順位数は，旧 e_trajectory_official_orders の値があれば
    それ，無ければ整理番号の末尾の番号．
    """
    match = _project_matcher()
    old = {}
    try:
        for r in q("SELECT source_table, row_key, sort_order FROM e_trajectory_official_orders"):
            old[(r['source_table'], r['row_key'])] = Decimal(str(r['sort_order']))
    except Exception:
        pass
    now, uid = get_jst_now(), current_user_id()
    report = {'sources': [], 'created': 0, 'updated': 0, 'unchanged': 0, 'deleted': 0, 'linked': 0, 'messages': []}
    with Tx() as cur:
        for src in FUND_SOURCES:
            t, cmap = src['table'], src['cols']
            raw = read_official(src)
            keys, sr = set(), {'table': t, 'rows': len(raw), 'created': 0, 'updated': 0, 'unchanged': 0, 'deleted': []}
            for r in raw:
                key = str(r[cmap['key']] or '').strip()
                if not key:
                    report['messages'].append('%s：整理番号の無い行を飛ばしました' % t)
                    continue
                if key in keys:
                    report['messages'].append('%s：整理番号 %s が重なっているので2行目以降を飛ばしました' % (t, key))
                    continue
                keys.add(key)
                try:
                    fy = p_year(r[cmap['year']])
                    new = {'fiscal_year': fy, 'series': _parse_key(key)[0][:50]}
                    for k in ('role', 'affiliation', 'person', 'program', 'kind', 'partner', 'title'):
                        v = r[cmap[k]] if k in cmap else ''
                        new[k] = re.sub(r'\s*\n\s*', '', p_text(v))[:FUND_TEXT_LIMITS[k]]
                    for k in ('expense', 'direct', 'indirect'):
                        new[k] = p_amount(r[cmap[k]]) if k in cmap else None
                    new['note'] = p_text(r[cmap['note']]) if 'note' in cmap else ''
                except ValueError as e:
                    report['messages'].append('%s %s：%s' % (t, key, e))
                    continue
                new['project_id'] = match(new['title'])
                if new['project_id']:
                    report['linked'] += 1
                cur.execute("SELECT * FROM e_trajectory_funds WHERE source_table = %s AND source_key = %s", (t, key))
                before = cur.fetchone()
                if before:
                    def cv(k):
                        v = before[k]
                        if k in ('expense', 'direct', 'indirect', 'project_id', 'fiscal_year'):
                            return None if v is None else int(v)
                        return '' if v is None else v
                    if all(cv(k) == v for k, v in new.items()):
                        sr['unchanged'] += 1
                        continue
                    cur.execute("UPDATE e_trajectory_funds SET %s, updated_by = %%s, updated_at = %%s WHERE id = %%s"
                                % ', '.join('%s = %%s' % k for k in new), tuple(new.values()) + (uid, now, before['id']))
                    cur.execute("SELECT * FROM e_trajectory_funds WHERE id = %s", (before['id'],))
                    hist(cur, 'fund', before['id'], 'import', before, cur.fetchone())
                    sr['updated'] += 1
                else:
                    so = old.get((t, key), _parse_key(key)[1])
                    cols = list(new) + ['source_table', 'source_key', 'sort_order',
                                        'created_by', 'created_at', 'updated_by', 'updated_at']
                    cur.execute("INSERT INTO e_trajectory_funds (%s) VALUES (%s)" % (', '.join(cols), _in(cols)),
                                tuple(new.values()) + (t, key, so, uid, now, uid, now))
                    fid = cur.lastrowid
                    cur.execute("SELECT * FROM e_trajectory_funds WHERE id = %s", (fid,))
                    hist(cur, 'fund', fid, 'import', None, cur.fetchone())
                    sr['created'] += 1
            cur.execute("SELECT * FROM e_trajectory_funds WHERE source_table = %s", (t,))
            for r in cur.fetchall():
                if r['source_key'] not in keys:
                    cur.execute("DELETE FROM e_trajectory_funds WHERE id = %s", (r['id'],))
                    hist(cur, 'fund', r['id'], 'delete', r, None)
                    sr['deleted'].append(r['source_key'])
            for k in ('created', 'updated', 'unchanged'):
                report[k] += sr[k]
            report['deleted'] += len(sr['deleted'])
            report['sources'].append(sr)
        if dry_run:
            raise _DryRun(report)
    return report


def funds_years():
    return [r['fiscal_year'] for r in q("SELECT DISTINCT fiscal_year FROM e_trajectory_funds ORDER BY fiscal_year")]


def build_funds(y_from=None, y_to=None):
    """
    外部資金とりまとめ（外部資金台帳だけから）．初めの年度〜終わりの年度（どちらも含む）．
    空（None）は −∞〜＋∞ と読む．年度ごとの塊（blocks）を古い年度から並べる．
    """
    if y_from is not None and y_to is not None and y_from > y_to:
        y_from, y_to = y_to, y_from
    all_years = funds_years()
    years = [y for y in all_years if (y_from is None or y >= y_from) and (y_to is None or y <= y_to)]
    visible = {p['id']: p for p in load_projects()}
    by_year = {y: [] for y in years}
    if years:
        for r in q("SELECT * FROM e_trajectory_funds WHERE fiscal_year IN (%s)" % _in(years), tuple(years)):
            by_year[r['fiscal_year']].append(r)
    return {'from': y_from, 'to': y_to, 'all_years': all_years, 'years': years,
            'sources': [x['table'] for x in FUND_SOURCES],
            'blocks': [_funds_year(y, by_year[y], visible) for y in years]}


def _funds_year(year, raw, visible):
    """1年度ぶんの行・系列・入れ子"""
    rows, present = [], []
    for r in raw:
        f = series_conf(r['series'] or '')
        if f['key'] not in present:
            present.append(f['key'])
        c2 = (r['kind'] or r['program']) if f['col2'] == 'kind' else (r[f['col2']] or '')
        p = visible.get(r['project_id'])
        rows.append({'id': r['id'], 'series': r['series'] or '', 'order': order_str(r['sort_order']),
                     'key': r['source_key'], 'source_table': r['source_table'], 'role': r['role'] or '',
                     'affiliation': r['affiliation'] or '', 'person': r['person'] or '', 'col2': c2 or '',
                     'program': r['program'] or '', 'kind': r['kind'] or '', 'partner': r['partner'] or '',
                     'title': r['title'] or '', 'expense': jv(r['expense']), 'direct': jv(r['direct']),
                     'indirect': jv(r['indirect']),
                     'amount': jv(r['direct'] if f['amount'] == 'direct' else r['expense']),
                     'project_id': p['id'] if p else None, 'project_name': p['name'] if p else ''})
    rows.sort(key=lambda x: (Decimal(x['order']), x['key'], x['id']))
    known = [f['key'] for f in FUND_SERIES]
    keys = [k for k in known if k in present] + sorted(k for k in present if k not in known)
    d = {'year': year, 'series': [series_conf(k) for k in keys], 'rows': rows}
    d['sections'] = fund_sections(d)
    return d


def _funds_range_args(args):
    """?from=&to=（空は −∞〜＋∞）．?year= は from=to=year と同じ"""
    def opt(name):
        v = args.get(name)
        if v in (None, ''):
            return None
        try:
            return p_year(v)
        except ValueError:
            return None
    y = opt('year')
    if y is not None:
        return y, y
    return opt('from'), opt('to')


def funds_range_label(d):
    if d['from'] is None and d['to'] is None:
        return 'すべての年度'
    return '%s〜%s' % ('%d年度' % d['from'] if d['from'] is not None else '',
                      '%d年度' % d['to'] if d['to'] is not None else '')


def _fstat(rs):
    return {'count': len(rs), 'persons': len({r['person'] for r in rs}), 'total': sum(r['amount'] or 0 for r in rs)}


def fund_sections(d):
    """系列 → （代表／分担 → 所属）→ 行．画面の JS（_funds.html）と同じ組み方"""
    by = {f['key']: [] for f in d['series']}
    for r in sorted(d['rows'], key=lambda x: (Decimal(x['order']), x['key'], x['id'])):
        by[r['series']].append(r)

    def groups(rs):
        gs, idx = [], {}
        for r in rs:
            a = r['affiliation'] or '（所属なし）'
            if a not in idx:
                idx[a] = len(gs)
                gs.append({'label': a, 'rows': []})
            gs[idx[a]]['rows'].append(r)
        return [dict(_fstat(g['rows']), **g) for g in gs]

    out = []
    for f in d['series']:
        rs = by[f['key']]
        if not rs:
            continue
        blocks = []
        if f['split']:
            known = [k for k, _ in ROLE_LABELS]
            for role in known + sorted({r['role'] for r in rs} - set(known)):
                br = [r for r in rs if r['role'] == role]
                if br:
                    blocks.append(dict(_fstat(br), label=dict(ROLE_LABELS).get(role, role or '（代表・分担なし）'),
                                       groups=groups(br)))
        else:
            blocks.append(dict(_fstat(rs), label=None, groups=[dict(_fstat(rs), label=None, rows=rs)]))
        out.append(dict(_fstat(rs), key=f['key'], label=f['label'], blocks=blocks))
    return out


def fund_line(x, persons):
    return '%d件%s　合計 %s円' % (x['count'], '（%d人）' % x['persons'] if persons else '', '{:,}'.format(int(x['total'])))


# ────────────────────────────────────────────
# サンキー図のデータ
# ────────────────────────────────────────────

def compute_chart(chart):
    """
    図の定義から描画用データを作る．
      stream（年度の流れ）：事業の帯を年度方向に流す．値は各年度の経費．
      tree（年度内の分岐）：year_from の年度で，親から子へ経費が分かれる．
          親の幅は「自分の経費」と「子の幅の合計」の大きい方．
    載せる事業が定義に無いときは，見えるすべての事業を台帳の並びで使う．
    閲覧できない事業は外し，件数を hidden で返す．
    """
    ctype = chart.get('chart_type') if chart.get('chart_type') in CHART_TYPES else 'stream'
    visible = {p['id']: p for p in load_projects()}
    nodes = chart.get('nodes') or []
    hidden = 0
    if nodes:
        picked = []
        for n in nodes:
            pid = int(n['project_id'])
            if pid in visible:
                picked.append({'project_id': pid, 'sort_order': Decimal(str(n.get('sort_order') or 0)),
                               'parent_project_id': (int(n['parent_project_id'])
                                                     if n.get('parent_project_id') else None)})
            else:
                hidden += 1
    else:
        picked = [{'project_id': p['id'], 'sort_order': Decimal(str(p['sort_order'] or 0)),
                   'parent_project_id': None} for p in visible.values()]
    picked.sort(key=lambda n: (n['sort_order'], Decimal(str(visible[n['project_id']]['sort_order'] or 0)),
                               n['project_id']))
    pids = [n['project_id'] for n in picked]

    y_from = chart.get('year_from')
    y_to = chart.get('year_to')
    base = {'type': ctype, 'type_label': CHART_TYPES[ctype], 'title': chart.get('title') or '',
            'stack': chart.get('stack') if chart.get('stack') in STACKS else 'bottom',
            'description': chart.get('description') or '', 'hidden': hidden, 'unit': '円',
            'measure': 'expense', 'measure_label': MEASURES['expense']}

    if ctype == 'stream':
        vals = year_values(pids, 'expense', y_from, y_to)
        years = sorted({v['fiscal_year'] for v in vals})
        if y_from and y_to and y_from <= y_to and y_to - y_from <= 60:
            years = list(range(int(y_from), int(y_to) + 1))
        elif years:
            years = list(range(years[0], years[-1] + 1))
        by = {}
        for v in vals:
            by.setdefault(v['project_id'], {})[v['fiscal_year']] = jv(v['expense'])
        series = []
        for n in picked:
            p = visible[n['project_id']]
            series.append({'project_id': p['id'], 'name': p['name'], 'category': p.get('category') or '',
                           'sort_order': order_str(n['sort_order']),
                           'values': [by.get(p['id'], {}).get(y) for y in years]})
        base.update({'years': years, 'series': series})
        return base

    # tree
    year = int(y_from) if y_from else None
    if year is None:
        ys = q("SELECT MAX(fiscal_year) AS y FROM e_trajectory_years WHERE expense IS NOT NULL")
        year = ys[0]['y'] if ys and ys[0]['y'] else get_jst_now().year
    vals = year_values(pids, 'expense', year, year)
    own = {v['project_id']: (jv(v['expense']) or 0) for v in vals}
    parent = {}
    for n in picked:
        pp = n['parent_project_id']
        if pp and pp in pids and pp != n['project_id']:
            parent[n['project_id']] = pp
    # 循環は親を外して断つ
    for pid in pids:
        seen, cur = set(), pid
        while cur in parent:
            if cur in seen:
                parent.pop(pid, None)
                break
            seen.add(cur)
            cur = parent[cur]
    children = {}
    for n in picked:
        pp = parent.get(n['project_id'])
        if pp:
            children.setdefault(pp, []).append(n['project_id'])
    total = {}

    def tot(pid):
        if pid in total:
            return total[pid]
        s = sum(tot(c) for c in children.get(pid, []))
        total[pid] = max(own.get(pid, 0), s)
        return total[pid]

    def depth(pid):
        d, cur = 0, pid
        while cur in parent:
            d += 1
            cur = parent[cur]
        return d

    out_nodes = []
    for n in picked:
        p = visible[n['project_id']]
        out_nodes.append({'project_id': p['id'], 'name': p['name'], 'category': p.get('category') or '',
                          'sort_order': order_str(n['sort_order']), 'parent': parent.get(p['id']),
                          'own': own.get(p['id']), 'total': tot(p['id']), 'depth': depth(p['id'])})
    base.update({'year': year, 'nodes': out_nodes})
    return base


def chart_public(c, with_acl=None):
    if with_acl is None:
        with_acl = can_edit()
    d = {'id': c['id'], 'title': c['title'], 'description': c.get('description') or '',
         'chart_type': c.get('chart_type'), 'chart_type_label': CHART_TYPES.get(c.get('chart_type'), ''),
         'year_from': c.get('year_from'), 'year_to': c.get('year_to'),
         'stack': c.get('stack') if c.get('stack') in STACKS else 'bottom',
         'sort_order': order_str(c.get('sort_order')), 'updated_at': fmt_datetime(c.get('updated_at'))}
    if with_acl:
        d['access_policy'] = c.get('access_policy')
        d['group_ids'] = c.get('group_ids', [])
        d['nodes'] = [{'project_id': n['project_id'], 'sort_order': order_str(n['sort_order']),
                       'parent_project_id': n['parent_project_id']} for n in c.get('nodes', [])]
    return d


# ────────────────────────────────────────────
# 画面
# ────────────────────────────────────────────

def login_redirect():
    """ログイン画面へ回す（ログイン後はいま開こうとしたページへ戻る）"""
    nxt = request.full_path if request.query_string else request.path
    try:
        return redirect(url_for('auth.login', next=nxt))
    except Exception:
        return redirect('/')


@e_trajectory_bp.before_request
def require_login():
    """Eトラはどの入口（画面・単独ページ・テキスト版・API）もログインが要る．
    未ログインなら，画面はログイン画面へ回し，API は 401 を返す．
    FUJIN-P へ戻る入口だけは通す"""
    if request.endpoint == 'e_trajectory.return_to_fujin':
        return None
    if current_user():
        return None
    if '/api/' in request.path:
        return jsonify({'success': False, 'error': 'ログインしてください'}), 401
    return login_redirect()


@e_trajectory_bp.after_request
def no_store(resp):
    """ログイン前後で古い画面が出ないよう，ブラウザに保存させない"""
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@e_trajectory_bp.route('/')
def index():
    """画面（ログイン必須．関門は require_login）"""
    u = current_user()
    return render_template('e_trajectory/index.html', user_name=u.get('full_name') or '',
                           can_edit=can_edit(), is_admin=is_admin(),
                           funds_from=FUNDS_DEFAULT_FROM, funds_to=FUNDS_DEFAULT_TO)


@e_trajectory_bp.route('/chart/<int:cid>')
def chart_page(cid):
    """図の単独ページ（ログイン必須）"""
    embed = request.args.get('embed') == '1'   # ?embed=1：ダッシュボードのカードに埋め込む表示（枠とボタンを外す）
    c = load_chart(cid)
    if not c or not can_view(c['access_policy'], c['group_ids']):
        return render_template('e_trajectory/chart.html', chart=None, embed=embed), 404
    return render_template('e_trajectory/chart.html', chart=chart_public(c, with_acl=False), embed=embed)


@e_trajectory_bp.route('/display')
def display_page():
    """表示の単独ページ（?charts=1:t,2:b&order=asc|desc&scale=common|each&from=&to=．ログイン必須）．
    図ごとの公開範囲は /api/chart/<id> がそのつど確かめる"""
    return render_template('e_trajectory/display.html')


@e_trajectory_bp.route('/funds')
def funds_page():
    """外部資金とりまとめの単独ページ（?from=&to=&embed=1&sankey=1．空は −∞〜＋∞，年度の指定が無ければ初期値の範囲．
    sankey=1 で層状のサンキー図を表の上に出す．ログイン必須）．キターレ_管理運営のカードからも埋め込む"""
    embed = request.args.get('embed') == '1'
    if not any(k in request.args for k in ('from', 'to', 'year')):
        y_from, y_to = FUNDS_DEFAULT_FROM, FUNDS_DEFAULT_TO     # 年度の指定が無いときは初期値の範囲
    else:
        y_from, y_to = _funds_range_args(request.args)
    sankey = request.args.get('sankey') == '1'
    return render_template('e_trajectory/funds.html', y_from=y_from, y_to=y_to, embed=embed, sankey=sankey)


@e_trajectory_bp.route('/return_to_fujin')
def return_to_fujin():
    if current_user_id():
        return redirect_to_dashboard()
    return redirect('/')


# ────────────────────────────────────────────
# API：読み出し（ログイン必須．事業・図ごとの公開範囲で絞る）
# ────────────────────────────────────────────

@e_trajectory_bp.route('/api/meta')
def api_meta():
    return jsonify({
        'success': True, 'logged_in': True, 'can_edit': can_edit(),
        'stacks': [{'key': k, 'label': v} for k, v in STACKS.items()],
        'policies': [{'key': k, 'label': ACCESS_POLICIES[k]['label']} for k in POLICY_ORDER],
        'measures': [{'key': k, 'label': v} for k, v in MEASURES.items()],
        'chart_types': [{'key': k, 'label': v} for k, v in CHART_TYPES.items()],
        'groups': all_groups() if can_edit() else [],
        'editor_group': EDITOR_GROUP,
    })


@e_trajectory_bp.route('/api/projects')
def api_projects():
    try:
        kw = p_text(request.args.get('q')).lower()
        rows = load_projects()
        if kw:
            rows = [p for p in rows if kw in (p['name'] + ' ' + (p.get('category') or '') + ' '
                                              + (p.get('code') or '') + ' ' + (p.get('note') or '')).lower()]
        spans = {}
        if rows:
            ids = [p['id'] for p in rows]
            for r in q("SELECT project_id, MIN(fiscal_year) AS y0, MAX(fiscal_year) AS y1 FROM e_trajectory_years "
                       "WHERE project_id IN (%s) GROUP BY project_id" % _in(ids), tuple(ids)):
                spans[r['project_id']] = (r['y0'], r['y1'])
        out = []
        for p in rows:
            d = project_public(p)
            s = spans.get(p['id'])
            d['year_span'] = ('%s–%s' % s) if s else ''
            out.append(d)
        return jsonify({'success': True, 'projects': out})
    except Exception as e:
        logging.error("e_trajectory api_projects: %s", e)
        return jsonify({'success': False, 'error': '一覧を読めませんでした'}), 500


@e_trajectory_bp.route('/api/project/<int:pid>')
def api_project(pid):
    try:
        p = load_project(pid)
        if not p or not can_view(p['access_policy'], p['group_ids']):
            return jsonify({'success': False, 'error': '事業が見つかりません'}), 404
        years = [jrow(r) for r in q(
            "SELECT fiscal_year, expense, budget, settlement, note, updated_at FROM e_trajectory_years "
            "WHERE project_id = %s ORDER BY fiscal_year", (pid,))]
        execs = [jrow(r) for r in q(
            "SELECT id, fiscal_year, as_of, amount, note FROM e_trajectory_executions "
            "WHERE project_id = %s ORDER BY fiscal_year, as_of, id", (pid,))]
        srcs = []
        for r in q("SELECT id, fiscal_year, sort_order, title, url, note FROM e_trajectory_sources "
                   "WHERE project_id = %s ORDER BY fiscal_year, sort_order, id", (pid,)):
            d = jrow(r)
            d['sort_order'] = order_str(r['sort_order'])
            srcs.append(d)
        funds = []
        for r in q("SELECT * FROM e_trajectory_funds WHERE project_id = %s ORDER BY fiscal_year, sort_order, id", (pid,)):
            funds.append({'fiscal_year': r['fiscal_year'], 'series': series_conf(r['series'] or '')['label'],
                          'key': r['source_key'], 'role': r['role'] or '', 'affiliation': r['affiliation'] or '',
                          'person': r['person'] or '', 'partner': r['partner'] or r['program'] or '',
                          'expense': jv(r['expense']), 'direct': jv(r['direct']), 'indirect': jv(r['indirect'])})
        return jsonify({'success': True, 'project': project_public(p), 'years': years,
                        'executions': execs, 'sources': srcs, 'funds': funds})
    except Exception as e:
        logging.error("e_trajectory api_project: %s", e)
        return jsonify({'success': False, 'error': '事業を読めませんでした'}), 500


def _year_args():
    def opt(name):
        v = request.args.get(name)
        if v in (None, ''):
            return None
        return p_year(v)
    return opt('from'), opt('to')


@e_trajectory_bp.route('/api/matrix')
def api_matrix():
    try:
        y_from, y_to = _year_args()
        m = build_matrix(request.args.get('measure') or 'expense', y_from, y_to,
                         p_text(request.args.get('q')))
        m['success'] = True
        return jsonify(m)
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logging.error("e_trajectory api_matrix: %s", e)
        return jsonify({'success': False, 'error': '表を作れませんでした'}), 500


@e_trajectory_bp.route('/api/charts')
def api_charts():
    try:
        return jsonify({'success': True, 'charts': [chart_public(c, with_acl=False) for c in load_charts()]})
    except Exception as e:
        logging.error("e_trajectory api_charts: %s", e)
        return jsonify({'success': False, 'error': '図の一覧を読めませんでした'}), 500


@e_trajectory_bp.route('/api/chart/<int:cid>')
def api_chart(cid):
    try:
        c = load_chart(cid)
        if not c or not can_view(c['access_policy'], c['group_ids']):
            return jsonify({'success': False, 'error': '図が見つかりません'}), 404
        return jsonify({'success': True, 'chart': chart_public(c), 'data': compute_chart(c)})
    except Exception as e:
        logging.error("e_trajectory api_chart: %s", e)
        return jsonify({'success': False, 'error': '図を作れませんでした'}), 500


def _summary_args(args):
    y = args.get('year')
    year = p_year(y) if y not in (None, '') else None
    c = args.get('category')
    category = p_text(c, 100) if c is not None else None
    return year, category


@e_trajectory_bp.route('/api/summary')
def api_summary():
    """とりまとめ（?year=&category=．category は * ですべて，空で区分なし）"""
    try:
        year, category = _summary_args(request.args)
        s = build_summary(year, category)
        s['success'] = True
        return jsonify(s)
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logging.error("e_trajectory api_summary: %s", e)
        return jsonify({'success': False, 'error': 'とりまとめを作れませんでした'}), 500


@e_trajectory_bp.route('/api/funds')
def api_funds():
    """外部資金とりまとめ（?from=&to=．空は −∞〜＋∞）．年度ごとの blocks に rows（並び順）と sections（入れ子）"""
    try:
        y_from, y_to = _funds_range_args(request.args)
        d = build_funds(y_from, y_to)
        d['success'] = True
        d['can_edit'] = can_edit()
        return jsonify(d)
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logging.error("e_trajectory api_funds: %s", e)
        return jsonify({'success': False, 'error': '外部資金とりまとめを作れませんでした'}), 500


# ────────────────────────────────────────────
# API：編集（admin と Eトラ_編集者）
# ────────────────────────────────────────────

def _set_groups(cur, table, key, oid, group_ids):
    cur.execute("DELETE FROM %s WHERE %s = %%s" % (table, key), (oid,))
    for gid in group_ids:
        cur.execute("INSERT INTO %s (%s, group_id) VALUES (%%s, %%s)" % (table, key), (oid, gid))


@e_trajectory_bp.route('/api/project/save', methods=['POST'])
def api_project_save():
    deny = editor_required_json()
    if deny:
        return deny
    try:
        d = request.get_json(silent=True) or {}
        name = p_text(d.get('name'), 200)
        if not name:
            return jsonify({'success': False, 'error': '事業名を入れてください'}), 400
        vals = (p_text(d.get('code'), 50) or None, name, p_text(d.get('category'), 100),
                p_text(d.get('note')), p_order(d.get('sort_order')), p_policy(d.get('access_policy')))
        gids = p_group_ids(d.get('group_ids'))
        now, uid = get_jst_now(), current_user_id()
        with Tx() as cur:
            pid = d.get('id')
            if pid:
                pid = int(pid)
                cur.execute("SELECT * FROM e_trajectory_projects WHERE id = %s", (pid,))
                before = cur.fetchone()
                if not before:
                    return jsonify({'success': False, 'error': '事業が見つかりません'}), 404
                cur.execute("UPDATE e_trajectory_projects SET code=%s, name=%s, category=%s, note=%s, "
                            "sort_order=%s, access_policy=%s, updated_by=%s, updated_at=%s WHERE id=%s",
                            vals + (uid, now, pid))
                action = 'update'
            else:
                before = None
                cur.execute("INSERT INTO e_trajectory_projects (code, name, category, note, sort_order, "
                            "access_policy, created_by, created_at, updated_by, updated_at) "
                            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", vals + (uid, now, uid, now))
                pid = cur.lastrowid
                action = 'create'
            _set_groups(cur, 'e_trajectory_project_groups', 'project_id', pid, gids)
            cur.execute("SELECT * FROM e_trajectory_projects WHERE id = %s", (pid,))
            hist(cur, 'project', pid, action, before, cur.fetchone())
        return jsonify({'success': True, 'id': pid})
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except mysql.connector.IntegrityError:
        return jsonify({'success': False, 'error': '同じ事業コードがすでにあります'}), 400
    except Exception as e:
        logging.error("e_trajectory api_project_save: %s", e)
        return jsonify({'success': False, 'error': '保存できませんでした'}), 500


@e_trajectory_bp.route('/api/project/<int:pid>/delete', methods=['POST'])
def api_project_delete(pid):
    deny = editor_required_json()
    if deny:
        return deny
    try:
        with Tx() as cur:
            cur.execute("SELECT * FROM e_trajectory_projects WHERE id = %s", (pid,))
            before = cur.fetchone()
            if not before:
                return jsonify({'success': False, 'error': '事業が見つかりません'}), 404
            for t in ('e_trajectory_years', 'e_trajectory_executions', 'e_trajectory_sources',
                      'e_trajectory_project_groups', 'e_trajectory_chart_nodes', 'e_trajectory_summary_orders'):
                cur.execute("DELETE FROM %s WHERE project_id = %%s" % t, (pid,))
            cur.execute("UPDATE e_trajectory_chart_nodes SET parent_project_id = NULL WHERE parent_project_id = %s",
                        (pid,))
            cur.execute("UPDATE e_trajectory_funds SET project_id = NULL WHERE project_id = %s", (pid,))
            cur.execute("DELETE FROM e_trajectory_projects WHERE id = %s", (pid,))
            hist(cur, 'project', pid, 'delete', before, None)
        return jsonify({'success': True})
    except Exception as e:
        logging.error("e_trajectory api_project_delete: %s", e)
        return jsonify({'success': False, 'error': '削除できませんでした'}), 500


def _upsert_year(cur, pid, fy, expense, budget, settlement, note):
    cur.execute("SELECT * FROM e_trajectory_years WHERE project_id = %s AND fiscal_year = %s", (pid, fy))
    before = cur.fetchone()
    now, uid = get_jst_now(), current_user_id()
    if before:
        cur.execute("UPDATE e_trajectory_years SET expense=%s, budget=%s, settlement=%s, note=%s, "
                    "updated_by=%s, updated_at=%s WHERE id=%s",
                    (expense, budget, settlement, note, uid, now, before['id']))
        yid = before['id']
    else:
        cur.execute("INSERT INTO e_trajectory_years (project_id, fiscal_year, expense, budget, settlement, note, "
                    "updated_by, updated_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                    (pid, fy, expense, budget, settlement, note, uid, now))
        yid = cur.lastrowid
    cur.execute("SELECT * FROM e_trajectory_years WHERE id = %s", (yid,))
    hist(cur, 'year', yid, 'update' if before else 'create', before, cur.fetchone())


def _project_exists(cur, pid):
    cur.execute("SELECT id FROM e_trajectory_projects WHERE id = %s", (pid,))
    return bool(cur.fetchone())


@e_trajectory_bp.route('/api/year/save', methods=['POST'])
def api_year_save():
    deny = editor_required_json()
    if deny:
        return deny
    try:
        d = request.get_json(silent=True) or {}
        pid, fy = int(d.get('project_id')), p_year(d.get('fiscal_year'))
        with Tx() as cur:
            if not _project_exists(cur, pid):
                return jsonify({'success': False, 'error': '事業が見つかりません'}), 404
            _upsert_year(cur, pid, fy, p_amount(d.get('expense')), p_amount(d.get('budget')),
                         p_amount(d.get('settlement')), p_text(d.get('note')))
        return jsonify({'success': True})
    except (ValueError, TypeError) as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logging.error("e_trajectory api_year_save: %s", e)
        return jsonify({'success': False, 'error': '保存できませんでした'}), 500


@e_trajectory_bp.route('/api/year/delete', methods=['POST'])
def api_year_delete():
    deny = editor_required_json()
    if deny:
        return deny
    try:
        d = request.get_json(silent=True) or {}
        pid, fy = int(d.get('project_id')), p_year(d.get('fiscal_year'))
        with Tx() as cur:
            cur.execute("SELECT * FROM e_trajectory_years WHERE project_id = %s AND fiscal_year = %s", (pid, fy))
            before = cur.fetchone()
            if before:
                cur.execute("DELETE FROM e_trajectory_years WHERE id = %s", (before['id'],))
                hist(cur, 'year', before['id'], 'delete', before, None)
        return jsonify({'success': True})
    except (ValueError, TypeError) as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logging.error("e_trajectory api_year_delete: %s", e)
        return jsonify({'success': False, 'error': '削除できませんでした'}), 500


@e_trajectory_bp.route('/api/execution/save', methods=['POST'])
def api_execution_save():
    deny = editor_required_json()
    if deny:
        return deny
    try:
        d = request.get_json(silent=True) or {}
        pid, fy = int(d.get('project_id')), p_year(d.get('fiscal_year'))
        as_of, amount = p_date(d.get('as_of')), p_amount(d.get('amount'))
        if as_of is None or amount is None:
            return jsonify({'success': False, 'error': '時点と金額を入れてください'}), 400
        note, now, uid = p_text(d.get('note'), 500), get_jst_now(), current_user_id()
        with Tx() as cur:
            if not _project_exists(cur, pid):
                return jsonify({'success': False, 'error': '事業が見つかりません'}), 404
            eid = d.get('id')
            if eid:
                eid = int(eid)
                cur.execute("SELECT * FROM e_trajectory_executions WHERE id = %s AND project_id = %s", (eid, pid))
                before = cur.fetchone()
                if not before:
                    return jsonify({'success': False, 'error': '記録が見つかりません'}), 404
                cur.execute("UPDATE e_trajectory_executions SET fiscal_year=%s, as_of=%s, amount=%s, note=%s, "
                            "updated_by=%s, updated_at=%s WHERE id=%s", (fy, as_of, amount, note, uid, now, eid))
            else:
                before = None
                cur.execute("INSERT INTO e_trajectory_executions (project_id, fiscal_year, as_of, amount, note, "
                            "created_by, created_at, updated_by, updated_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                            (pid, fy, as_of, amount, note, uid, now, uid, now))
                eid = cur.lastrowid
            cur.execute("SELECT * FROM e_trajectory_executions WHERE id = %s", (eid,))
            hist(cur, 'execution', eid, 'update' if before else 'create', before, cur.fetchone())
        return jsonify({'success': True, 'id': eid})
    except (ValueError, TypeError) as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logging.error("e_trajectory api_execution_save: %s", e)
        return jsonify({'success': False, 'error': '保存できませんでした'}), 500


@e_trajectory_bp.route('/api/execution/<int:eid>/delete', methods=['POST'])
def api_execution_delete(eid):
    deny = editor_required_json()
    if deny:
        return deny
    try:
        with Tx() as cur:
            cur.execute("SELECT * FROM e_trajectory_executions WHERE id = %s", (eid,))
            before = cur.fetchone()
            if before:
                cur.execute("DELETE FROM e_trajectory_executions WHERE id = %s", (eid,))
                hist(cur, 'execution', eid, 'delete', before, None)
        return jsonify({'success': True})
    except Exception as e:
        logging.error("e_trajectory api_execution_delete: %s", e)
        return jsonify({'success': False, 'error': '削除できませんでした'}), 500


@e_trajectory_bp.route('/api/source/save', methods=['POST'])
def api_source_save():
    deny = editor_required_json()
    if deny:
        return deny
    try:
        d = request.get_json(silent=True) or {}
        pid, fy = int(d.get('project_id')), p_year(d.get('fiscal_year'))
        title, url = p_text(d.get('title'), 300), p_url(d.get('url'))
        if not title and not url:
            return jsonify({'success': False, 'error': '題名か URL を入れてください'}), 400
        vals = (fy, p_order(d.get('sort_order')), title or url, url, p_text(d.get('note')))
        now, uid = get_jst_now(), current_user_id()
        with Tx() as cur:
            if not _project_exists(cur, pid):
                return jsonify({'success': False, 'error': '事業が見つかりません'}), 404
            sid = d.get('id')
            if sid:
                sid = int(sid)
                cur.execute("SELECT * FROM e_trajectory_sources WHERE id = %s AND project_id = %s", (sid, pid))
                before = cur.fetchone()
                if not before:
                    return jsonify({'success': False, 'error': '情報源が見つかりません'}), 404
                cur.execute("UPDATE e_trajectory_sources SET fiscal_year=%s, sort_order=%s, title=%s, url=%s, "
                            "note=%s, updated_by=%s, updated_at=%s WHERE id=%s", vals + (uid, now, sid))
            else:
                before = None
                cur.execute("INSERT INTO e_trajectory_sources (project_id, fiscal_year, sort_order, title, url, note, "
                            "created_by, created_at, updated_by, updated_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                            (pid,) + vals + (uid, now, uid, now))
                sid = cur.lastrowid
            cur.execute("SELECT * FROM e_trajectory_sources WHERE id = %s", (sid,))
            hist(cur, 'source', sid, 'update' if before else 'create', before, cur.fetchone())
        return jsonify({'success': True, 'id': sid})
    except (ValueError, TypeError) as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logging.error("e_trajectory api_source_save: %s", e)
        return jsonify({'success': False, 'error': '保存できませんでした'}), 500


@e_trajectory_bp.route('/api/source/<int:sid>/delete', methods=['POST'])
def api_source_delete(sid):
    deny = editor_required_json()
    if deny:
        return deny
    try:
        with Tx() as cur:
            cur.execute("SELECT * FROM e_trajectory_sources WHERE id = %s", (sid,))
            before = cur.fetchone()
            if before:
                cur.execute("DELETE FROM e_trajectory_sources WHERE id = %s", (sid,))
                hist(cur, 'source', sid, 'delete', before, None)
        return jsonify({'success': True})
    except Exception as e:
        logging.error("e_trajectory api_source_delete: %s", e)
        return jsonify({'success': False, 'error': '削除できませんでした'}), 500


def _parse_chart(d):
    title = p_text(d.get('title'), 200)
    if not title:
        raise ValueError('図の題名を入れてください')
    ctype = d.get('chart_type') if d.get('chart_type') in CHART_TYPES else 'stream'
    yf = p_year(d.get('year_from')) if p_text(d.get('year_from')) else None
    yt = p_year(d.get('year_to')) if p_text(d.get('year_to')) else None
    if yf and yt and yf > yt:
        yf, yt = yt, yf
    nodes, seen = [], set()
    for n in d.get('nodes') or []:
        try:
            pid = int(n.get('project_id'))
        except (TypeError, ValueError):
            continue
        if pid in seen:
            continue
        seen.add(pid)
        pp = n.get('parent_project_id')
        try:
            pp = int(pp) if pp not in (None, '', 0, '0') else None
        except (TypeError, ValueError):
            pp = None
        nodes.append({'project_id': pid, 'sort_order': p_order(n.get('sort_order')), 'parent_project_id': pp})
    ids = {n['project_id'] for n in nodes}
    for n in nodes:
        if n['parent_project_id'] not in ids or n['parent_project_id'] == n['project_id']:
            n['parent_project_id'] = None
    return {'title': title, 'description': p_text(d.get('description')), 'chart_type': ctype,
            'year_from': yf, 'year_to': yt, 'sort_order': p_order(d.get('sort_order')),
            'stack': d.get('stack') if d.get('stack') in STACKS else 'bottom',
            'access_policy': p_policy(d.get('access_policy')), 'group_ids': p_group_ids(d.get('group_ids')),
            'nodes': nodes}


@e_trajectory_bp.route('/api/chart/preview', methods=['POST'])
def api_chart_preview():
    deny = editor_required_json()
    if deny:
        return deny
    try:
        c = _parse_chart(request.get_json(silent=True) or {})
        return jsonify({'success': True, 'data': compute_chart(c)})
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logging.error("e_trajectory api_chart_preview: %s", e)
        return jsonify({'success': False, 'error': '下見を作れませんでした'}), 500


@e_trajectory_bp.route('/api/chart/save', methods=['POST'])
def api_chart_save():
    deny = editor_required_json()
    if deny:
        return deny
    try:
        d = request.get_json(silent=True) or {}
        c = _parse_chart(d)
        now, uid = get_jst_now(), current_user_id()
        vals = (c['title'], c['description'], c['chart_type'], c['year_from'], c['year_to'],
                c['sort_order'], c['access_policy'], c['stack'])
        with Tx() as cur:
            cid = d.get('id')
            if cid:
                cid = int(cid)
                cur.execute("SELECT * FROM e_trajectory_charts WHERE id = %s", (cid,))
                before = cur.fetchone()
                if not before:
                    return jsonify({'success': False, 'error': '図が見つかりません'}), 404
                cur.execute("UPDATE e_trajectory_charts SET title=%s, description=%s, chart_type=%s, year_from=%s, "
                            "year_to=%s, sort_order=%s, access_policy=%s, stack=%s, updated_by=%s, updated_at=%s WHERE id=%s",
                            vals + (uid, now, cid))
            else:
                before = None
                cur.execute("INSERT INTO e_trajectory_charts (title, description, chart_type, year_from, year_to, "
                            "sort_order, access_policy, stack, created_by, created_at, updated_by, updated_at) "
                            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", vals + (uid, now, uid, now))
                cid = cur.lastrowid
            _set_groups(cur, 'e_trajectory_chart_groups', 'chart_id', cid, c['group_ids'])
            cur.execute("DELETE FROM e_trajectory_chart_nodes WHERE chart_id = %s", (cid,))
            for n in c['nodes']:
                cur.execute("INSERT INTO e_trajectory_chart_nodes (chart_id, project_id, sort_order, parent_project_id) "
                            "SELECT %s, id, %s, %s FROM e_trajectory_projects WHERE id = %s",
                            (cid, n['sort_order'], n['parent_project_id'], n['project_id']))
            cur.execute("SELECT * FROM e_trajectory_charts WHERE id = %s", (cid,))
            after = cur.fetchone()
            after = dict(after, nodes=json.dumps([jrow(n) for n in c['nodes']], ensure_ascii=False))
            hist(cur, 'chart', cid, 'update' if before else 'create', before, after)
        return jsonify({'success': True, 'id': cid})
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logging.error("e_trajectory api_chart_save: %s", e)
        return jsonify({'success': False, 'error': '保存できませんでした：%s' % getattr(e, 'msg', e)}), 500


@e_trajectory_bp.route('/api/charts/arrange', methods=['POST'])
def api_charts_arrange():
    """表示タブで決めた並べ方（順位数・積み方）を図の定義に保存する．{items: [{id, sort_order, stack}]}"""
    deny = editor_required_json()
    if deny:
        return deny
    try:
        items = (request.get_json(silent=True) or {}).get('items') or []
        rows = []
        for x in items:
            cid = int(x.get('id'))
            st = x.get('stack') if x.get('stack') in STACKS else 'bottom'
            rows.append((cid, p_order(x.get('sort_order')), st))
        now, uid = get_jst_now(), current_user_id()
        n = 0
        with Tx() as cur:
            for cid, so, st in rows:
                cur.execute("SELECT * FROM e_trajectory_charts WHERE id = %s", (cid,))
                before = cur.fetchone()
                if not before:
                    continue
                if Decimal(str(before['sort_order'])) == so and (before.get('stack') or 'bottom') == st:
                    continue
                cur.execute("UPDATE e_trajectory_charts SET sort_order=%s, stack=%s, updated_by=%s, updated_at=%s "
                            "WHERE id=%s", (so, st, uid, now, cid))
                cur.execute("SELECT * FROM e_trajectory_charts WHERE id = %s", (cid,))
                hist(cur, 'chart', cid, 'update', before, cur.fetchone())
                n += 1
        return jsonify({'success': True, 'updated': n})
    except (ValueError, TypeError) as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logging.error("e_trajectory api_charts_arrange: %s", e)
        return jsonify({'success': False, 'error': '保存できませんでした：%s' % getattr(e, 'msg', e)}), 500


@e_trajectory_bp.route('/api/chart/<int:cid>/delete', methods=['POST'])
def api_chart_delete(cid):
    deny = editor_required_json()
    if deny:
        return deny
    try:
        with Tx() as cur:
            cur.execute("SELECT * FROM e_trajectory_charts WHERE id = %s", (cid,))
            before = cur.fetchone()
            if not before:
                return jsonify({'success': False, 'error': '図が見つかりません'}), 404
            cur.execute("DELETE FROM e_trajectory_chart_nodes WHERE chart_id = %s", (cid,))
            cur.execute("DELETE FROM e_trajectory_chart_groups WHERE chart_id = %s", (cid,))
            cur.execute("DELETE FROM e_trajectory_charts WHERE id = %s", (cid,))
            hist(cur, 'chart', cid, 'delete', before, None)
        return jsonify({'success': True})
    except Exception as e:
        logging.error("e_trajectory api_chart_delete: %s", e)
        return jsonify({'success': False, 'error': '削除できませんでした'}), 500


@e_trajectory_bp.route('/api/summary/arrange', methods=['POST'])
def api_summary_arrange():
    """
    とりまとめの表示順位数を保存する．{fiscal_year, category, items: [{project_id, sort_order}]}
    その「年度×区分」の並びを丸ごと入れ替える．reset が真なら消して台帳の順位数に戻す．
    """
    deny = editor_required_json()
    if deny:
        return deny
    try:
        d = request.get_json(silent=True) or {}
        year = p_year(d.get('fiscal_year'))
        if not isinstance(d.get('category'), str):
            raise ValueError('区分を指定してください')
        category = p_text(d.get('category'), 100)
        reset = bool(d.get('reset'))
        items, seen = [], set()
        for x in (d.get('items') or []):
            pid = int(x.get('project_id'))
            if pid in seen:
                continue
            seen.add(pid)
            items.append((pid, p_order(x.get('sort_order'))))
        now, uid = get_jst_now(), current_user_id()

        def snap(cur):
            cur.execute("SELECT project_id, sort_order FROM e_trajectory_summary_orders "
                        "WHERE fiscal_year = %s AND category = %s ORDER BY sort_order, project_id", (year, category))
            return [[r['project_id'], order_str(r['sort_order'])] for r in cur.fetchall()]

        with Tx() as cur:
            before = snap(cur)
            cur.execute("DELETE FROM e_trajectory_summary_orders WHERE fiscal_year = %s AND category = %s",
                        (year, category))
            if not reset:
                for pid, so in items:
                    cur.execute("INSERT INTO e_trajectory_summary_orders (fiscal_year, category, project_id, sort_order, "
                                "updated_by, updated_at) SELECT %s, %s, id, %s, %s, %s FROM e_trajectory_projects WHERE id = %s",
                                (year, category, so, uid, now, pid))
            after = snap(cur)
            hist(cur, 'summary', year, 'delete' if reset else 'update',
                 {'fiscal_year': year, 'category': category, 'orders': json.dumps(before, ensure_ascii=False)},
                 {'fiscal_year': year, 'category': category, 'orders': json.dumps(after, ensure_ascii=False)})
        return jsonify({'success': True, 'saved': len(after)})
    except (ValueError, TypeError) as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logging.error("e_trajectory api_summary_arrange: %s", e)
        return jsonify({'success': False, 'error': '保存できませんでした：%s' % getattr(e, 'msg', e)}), 500


@e_trajectory_bp.route('/api/funds/arrange', methods=['POST'])
def api_funds_arrange():
    """外部資金とりまとめの表示順位数を保存する（変えられるのは表示順位数だけ）．{items: [{id, sort_order}]}"""
    deny = editor_required_json()
    if deny:
        return deny
    try:
        items, seen = [], set()
        for x in ((request.get_json(silent=True) or {}).get('items') or []):
            fid = int(x.get('id'))
            if fid not in seen:
                seen.add(fid)
                items.append((fid, p_order(x.get('sort_order'))))
        now, uid = get_jst_now(), current_user_id()
        n = 0
        with Tx() as cur:
            for fid, so in items:
                cur.execute("SELECT * FROM e_trajectory_funds WHERE id = %s", (fid,))
                before = cur.fetchone()
                if not before or Decimal(str(before['sort_order'])) == so:
                    continue
                cur.execute("UPDATE e_trajectory_funds SET sort_order = %s, updated_by = %s, updated_at = %s WHERE id = %s",
                            (so, uid, now, fid))
                cur.execute("SELECT * FROM e_trajectory_funds WHERE id = %s", (fid,))
                hist(cur, 'fund', fid, 'update', before, cur.fetchone())
                n += 1
        return jsonify({'success': True, 'saved': n})
    except (ValueError, TypeError) as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logging.error("e_trajectory api_funds_arrange: %s", e)
        return jsonify({'success': False, 'error': '保存できませんでした：%s' % getattr(e, 'msg', e)}), 500


@e_trajectory_bp.route('/api/funds/import', methods=['POST'])
def api_funds_import():
    """公式テーブル（T_06_03・T_06_04）から外部資金台帳に取り込む．{dry_run}"""
    deny = editor_required_json()
    if deny:
        return deny
    try:
        report = run_funds_import(bool((request.get_json(silent=True) or {}).get('dry_run')))
        return jsonify({'success': True, 'dry_run': False, 'report': report})
    except _DryRun as dr:
        return jsonify({'success': True, 'dry_run': True, 'report': dr.report})
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logging.error("e_trajectory api_funds_import: %s", e)
        return jsonify({'success': False, 'error': '取り込めませんでした：%s' % getattr(e, 'msg', e)}), 500


# ────────────────────────────────────────────
# データダウンロード／アップロード（JSON）
# ────────────────────────────────────────────

# データダウンロード（スナップショット）は，事業台帳（年度の値・執行額・情報源を含む）と
# 図の定義（節点・グループを含む）を，行の id・作成と更新の記録まで含めて丸ごと書き出す．
# 同じものをデータアップロードの「置き換え」に渡すと，ダウンロードした時点の状態にそのまま戻る．
# データアップロードの「足し込み」にも渡せる（従来の台帳の JSON の上位互換）．
# 更新記録（e_trajectory_history）は対象外（置き換えそのものが更新記録に残る）．

SNAPSHOT_FORMAT = 'e_trajectory_snapshot'
# 旧名 Bトラ（b_trajectory）のデータダウンロードも同じ中身なので読める（Bトラ→Eトラの引っ越し用）
SNAPSHOT_FORMATS_READABLE = ('e_trajectory_snapshot', 'b_trajectory_snapshot')
SNAPSHOT_VERSION = 6          # 2：図に積み方（stack）．3：とりまとめの並び（summary_orders）．6：外部資金台帳（funds）
SNAPSHOT_READABLE = (1, 2, 3, 4, 5, 6)  # 1 は積み方を持たない（吊り下げとして読む）．持たない部分は空として読む（4・5 は試作版）


def _ts(v):
    """日時を秒まで含む文字列に（スナップショット用．None はそのまま）"""
    if v is None:
        return None
    if isinstance(v, datetime.datetime):
        return v.strftime('%Y-%m-%d %H:%M:%S')
    if isinstance(v, datetime.date):
        return v.strftime('%Y-%m-%d')
    return str(v)


def _stamp(r, created=True):
    d = {}
    if created:
        d['created_by'] = r.get('created_by')
        d['created_at'] = _ts(r.get('created_at'))
    d['updated_by'] = r.get('updated_by')
    d['updated_at'] = _ts(r.get('updated_at'))
    return d


def export_snapshot():
    """事業台帳と図の定義をすべて書き出す（データダウンロード）"""
    gname = {g_['id']: g_['name'] for g_ in all_groups()}

    def names(ids):
        return [gname[x] for x in sorted(ids) if x in gname]

    def by_pid(sql):
        m = {}
        for r in q(sql):
            m.setdefault(r['project_id'], []).append(r)
        return m

    years = by_pid("SELECT * FROM e_trajectory_years ORDER BY project_id, fiscal_year, id")
    execs = by_pid("SELECT * FROM e_trajectory_executions ORDER BY project_id, fiscal_year, as_of, id")
    srcs = by_pid("SELECT * FROM e_trajectory_sources ORDER BY project_id, fiscal_year, sort_order, id")
    projects = []
    for p in load_projects(visible_only=False):
        pid = p['id']
        d = {'id': pid, 'code': p.get('code'), 'name': p['name'], 'category': p.get('category'),
             'note': p.get('note'), 'sort_order': order_str(p.get('sort_order')),
             'access_policy': p['access_policy'], 'groups': names(p['group_ids'])}
        d.update(_stamp(p))
        d['years'] = [dict({'id': r['id'], 'fiscal_year': r['fiscal_year'], 'expense': r['expense'],
                            'budget': r['budget'], 'settlement': r['settlement'], 'note': r['note']},
                           **_stamp(r, created=False)) for r in years.get(pid, [])]
        d['executions'] = [dict({'id': r['id'], 'fiscal_year': r['fiscal_year'], 'as_of': _ts(r['as_of']),
                                 'amount': r['amount'], 'note': r['note']}, **_stamp(r))
                           for r in execs.get(pid, [])]
        d['sources'] = [dict({'id': r['id'], 'fiscal_year': r['fiscal_year'],
                              'sort_order': order_str(r['sort_order']), 'title': r['title'], 'url': r['url'],
                              'note': r['note']}, **_stamp(r)) for r in srcs.get(pid, [])]
        projects.append(d)

    nodes = {}
    for r in q("SELECT * FROM e_trajectory_chart_nodes ORDER BY chart_id, sort_order, id"):
        nodes.setdefault(r['chart_id'], []).append(r)
    charts = []
    for c in load_charts(visible_only=False):
        d = {'id': c['id'], 'title': c['title'], 'description': c.get('description'),
             'chart_type': c['chart_type'], 'year_from': c.get('year_from'), 'year_to': c.get('year_to'),
             'sort_order': order_str(c.get('sort_order')), 'access_policy': c['access_policy'],
             'stack': c.get('stack') if c.get('stack') in STACKS else 'bottom',
             'groups': names(c['group_ids'])}
        d.update(_stamp(c))
        d['nodes'] = [{'id': n['id'], 'project_id': n['project_id'], 'sort_order': order_str(n['sort_order']),
                       'parent_project_id': n['parent_project_id']} for n in nodes.get(c['id'], [])]
        charts.append(d)

    pidset = {p['id'] for p in projects}
    summary_orders = [dict({'fiscal_year': r['fiscal_year'], 'category': r['category'], 'project_id': r['project_id'],
                            'sort_order': order_str(r['sort_order'])}, **_stamp(r, created=False))
                      for r in q("SELECT * FROM e_trajectory_summary_orders "
                                 "ORDER BY fiscal_year, category, sort_order, project_id")
                      if r['project_id'] in pidset]

    funds = []
    for r in q("SELECT * FROM e_trajectory_funds ORDER BY source_table, fiscal_year, sort_order, id"):
        d = {k: r[k] for k in FUND_COLS if k not in ('created_by', 'created_at', 'updated_by', 'updated_at')}
        d['sort_order'] = order_str(r['sort_order'])
        d['project_id'] = r['project_id'] if r['project_id'] in pidset else None
        d.update(_stamp(r))
        funds.append(d)

    return {'format': SNAPSHOT_FORMAT, 'version': SNAPSHOT_VERSION, 'exported_at': fmt_datetime(get_jst_now()),
            'counts': _snapshot_counts(projects, charts, summary_orders, funds), 'projects': projects, 'charts': charts,
            'summary_orders': summary_orders, 'funds': funds}


def _snapshot_counts(projects, charts, summary_orders=(), funds=()):
    return {'projects': len(projects),
            'summary_orders': len(summary_orders),
            'funds': len(funds),
            'years': sum(len(p.get('years') or []) for p in projects),
            'executions': sum(len(p.get('executions') or []) for p in projects),
            'sources': sum(len(p.get('sources') or []) for p in projects),
            'charts': len(charts),
            'nodes': sum(len(c.get('nodes') or []) for c in charts)}


@e_trajectory_bp.route('/api/export')
def api_export():
    """データダウンロード（スナップショット JSON をファイルとして返す）"""
    deny = editor_required_json()
    if deny:
        return deny
    try:
        body = json.dumps(export_snapshot(), ensure_ascii=False, indent=1)
        fname = 'e_trajectory_snapshot_%s.json' % get_jst_now().strftime('%Y%m%d_%H%M')
        return Response(body, mimetype='application/json',
                        headers={'Content-Disposition': 'attachment; filename=%s' % fname})
    except Exception as e:
        logging.error("e_trajectory api_export: %s", e)
        return jsonify({'success': False, 'error': '書き出せませんでした'}), 500


# ── 置き換え（スナップショットからの復元）の入力検査 ──
# 値は加工せずにそのまま戻す（空白の削除や長さの切り詰めはしない．合わないものは誤りにする）．

DT_FORMATS = ('%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S', '%Y-%m-%d %H:%M')


def r_id(v, what):
    if isinstance(v, bool) or not isinstance(v, int) or v < 1:
        raise ValueError('%sの id が正しくありません：%s' % (what, v))
    return v


def r_int(v, what, nullable=True):
    if v is None and nullable:
        return None
    if isinstance(v, bool) or not isinstance(v, int):
        raise ValueError('%sは整数で書いてください：%s' % (what, v))
    return v


def r_str(v, what, limit=None, nullable=True):
    if v is None and nullable:
        return None
    if not isinstance(v, str):
        raise ValueError('%sは文字列で書いてください' % what)
    if limit and len(v) > limit:
        raise ValueError('%sが長すぎます（%d字まで）' % (what, limit))
    return v


def r_dt(v, what):
    if v is None:
        return None
    if isinstance(v, str):
        for f in DT_FORMATS:
            try:
                return datetime.datetime.strptime(v, f)
            except ValueError:
                pass
    raise ValueError('%sの日時を読めません：%s' % (what, v))


def r_stamp(x, what, created=True):
    d = {}
    if created:
        d['created_by'] = r_int(x.get('created_by'), what + 'の created_by')
        d['created_at'] = r_dt(x.get('created_at'), what + 'の created_at')
    d['updated_by'] = r_int(x.get('updated_by'), what + 'の updated_by')
    d['updated_at'] = r_dt(x.get('updated_at'), what + 'の updated_at')
    return d


def r_order(v, what):
    if isinstance(v, bool) or not isinstance(v, (str, int, float)):
        raise ValueError('%sの順位数を読めません：%s' % (what, v))
    return p_order(v)


def r_year(v, nullable=False):
    if v is None and nullable:
        return None
    if isinstance(v, bool) or not isinstance(v, int):
        raise ValueError('年度は整数で書いてください：%s' % v)
    return p_year(v)


def r_amount(v, what, nullable=True):
    if v is None and nullable:
        return None
    if isinstance(v, bool) or not isinstance(v, int):
        raise ValueError('%sは円の整数で書いてください：%s' % (what, v))
    return v


def _r_stack(v):
    if v is None:
        return 'top'     # 積み方を持たない以前のスナップショット
    if v not in STACKS:
        raise ValueError('積み方を読めません：%s' % v)
    return v


def _parse_snapshot(data, gname, messages):
    """スナップショットを検査して，テーブルごとの行の並びにする（DB には触れない）"""
    if data.get('format') not in SNAPSHOT_FORMATS_READABLE:
        raise ValueError('置き換えに使えるのは「データダウンロード」の JSON（format が %s）だけです'
                         % SNAPSHOT_FORMAT)
    if data.get('version') not in SNAPSHOT_READABLE:
        raise ValueError('この版のスナップショットは読めません：version %s' % data.get('version'))
    projects, charts = data.get('projects'), data.get('charts')
    if not isinstance(projects, list) or not isinstance(charts, list):
        raise ValueError('"projects" と "charts" の配列が要ります')
    rows = {k: [] for k in ('projects', 'project_groups', 'years', 'executions', 'sources',
                            'charts', 'chart_groups', 'nodes', 'summary_orders', 'funds')}
    seen = {k: set() for k in rows}

    def uniq(kind, key, what):
        if key in seen[kind]:
            raise ValueError('%sが重複しています：%s' % (what, key))
        seen[kind].add(key)

    def groups(lst, label):
        out = []
        if lst is None:
            return out
        if not isinstance(lst, list):
            raise ValueError('%s：groups は名前の配列で書いてください' % label)
        for gn in lst:
            if not isinstance(gn, str):
                raise ValueError('%s：groups は名前の配列で書いてください' % label)
            if gn in gname:
                if gname[gn] not in out:
                    out.append(gname[gn])
            else:
                messages.append('%s：グループ「%s」が見つからないので外します' % (label, gn))
        return out

    codes = set()
    for i, p in enumerate(projects, 1):
        if not isinstance(p, dict):
            raise ValueError('事業 %d件目が正しくありません' % i)
        label = '事業 %d件目（%s）' % (i, p.get('name') or p.get('code') or '')
        try:
            pid = r_id(p.get('id'), '事業')
            uniq('projects', pid, '事業の id')
            code = r_str(p.get('code'), '事業コード', 50)
            if code is not None:
                if code in codes:
                    raise ValueError('事業コードが重複しています：%s' % code)
                codes.add(code)
            name = r_str(p.get('name'), '事業名', 200, nullable=False)
            if not name.strip():
                raise ValueError('事業名がありません')
            policy = p.get('access_policy')
            if policy not in ACCESS_POLICIES:
                raise ValueError('公開範囲を読めません：%s' % policy)
            rows['projects'].append(dict({
                'id': pid, 'code': code, 'name': name,
                'category': r_str(p.get('category'), '区分', 100, nullable=False) if p.get('category') is not None else '',
                'note': r_str(p.get('note'), '備考'),
                'sort_order': r_order(p.get('sort_order', 0), '事業'), 'access_policy': policy},
                **r_stamp(p, '事業')))
            for gid in groups(p.get('groups'), label):
                rows['project_groups'].append({'project_id': pid, 'group_id': gid})
            for y in p.get('years') or []:
                fy = r_year(y.get('fiscal_year'))
                uniq('years', (pid, fy), '年度の値（%d年度）' % fy)
                yid = r_id(y.get('id'), '年度の値')
                uniq('years', ('id', yid), '年度の値の id')
                rows['years'].append(dict({
                    'id': yid, 'project_id': pid, 'fiscal_year': fy,
                    'expense': r_amount(y.get('expense'), '経費'), 'budget': r_amount(y.get('budget'), '予算'),
                    'settlement': r_amount(y.get('settlement'), '決算'), 'note': r_str(y.get('note'), '備考')},
                    **r_stamp(y, '年度の値', created=False)))
            for x in p.get('executions') or []:
                eid = r_id(x.get('id'), '執行額')
                uniq('executions', eid, '執行額の id')
                as_of = p_date(r_str(x.get('as_of'), '時点', nullable=False))
                rows['executions'].append(dict({
                    'id': eid, 'project_id': pid, 'fiscal_year': r_year(x.get('fiscal_year')), 'as_of': as_of,
                    'amount': r_amount(x.get('amount'), '執行額', nullable=False),
                    'note': r_str(x.get('note'), '執行額の備考', 500, nullable=False) if x.get('note') is not None else ''},
                    **r_stamp(x, '執行額')))
            for s in p.get('sources') or []:
                sid = r_id(s.get('id'), '情報源')
                uniq('sources', sid, '情報源の id')
                url = r_str(s.get('url'), 'URL', 1000, nullable=False) if s.get('url') is not None else ''
                if url and not URL_RE.match(url):
                    raise ValueError('URL は http:// か https:// で始めてください：%s' % url)
                rows['sources'].append(dict({
                    'id': sid, 'project_id': pid, 'fiscal_year': r_year(s.get('fiscal_year')),
                    'sort_order': r_order(s.get('sort_order', 0), '情報源'),
                    'title': r_str(s.get('title'), '題名', 300, nullable=False), 'url': url,
                    'note': r_str(s.get('note'), '情報源の備考')},
                    **r_stamp(s, '情報源')))
        except (ValueError, TypeError, AttributeError) as e:
            raise ValueError('%s：%s' % (label, e))

    pids = seen['projects']
    for i, c in enumerate(charts, 1):
        if not isinstance(c, dict):
            raise ValueError('図 %d件目が正しくありません' % i)
        label = '図 %d件目（%s）' % (i, c.get('title') or '')
        try:
            cid = r_id(c.get('id'), '図')
            uniq('charts', cid, '図の id')
            title = r_str(c.get('title'), '図の題名', 200, nullable=False)
            if c.get('chart_type') not in CHART_TYPES:
                raise ValueError('図の種類を読めません：%s' % c.get('chart_type'))
            if c.get('access_policy') not in ACCESS_POLICIES:
                raise ValueError('公開範囲を読めません：%s' % c.get('access_policy'))
            rows['charts'].append(dict({
                'id': cid, 'title': title, 'description': r_str(c.get('description'), '説明'),
                'chart_type': c['chart_type'], 'year_from': r_year(c.get('year_from'), nullable=True),
                'year_to': r_year(c.get('year_to'), nullable=True),
                'sort_order': r_order(c.get('sort_order', 0), '図'), 'access_policy': c['access_policy'],
                'stack': _r_stack(c.get('stack'))},
                **r_stamp(c, '図')))
            for gid in groups(c.get('groups'), label):
                rows['chart_groups'].append({'chart_id': cid, 'group_id': gid})
            for n in c.get('nodes') or []:
                nid = r_id(n.get('id'), '図の節点')
                uniq('nodes', ('id', nid), '図の節点の id')
                npid = r_id(n.get('project_id'), '節点の事業')
                if npid not in pids:
                    raise ValueError('節点の事業（id %d）がスナップショットにありません' % npid)
                uniq('nodes', (cid, npid), '図の節点（事業 id %d）' % npid)
                pp = n.get('parent_project_id')
                if pp is not None:
                    pp = r_id(pp, '節点の親')
                    if pp not in pids:
                        raise ValueError('節点の親（id %d）がスナップショットにありません' % pp)
                rows['nodes'].append({'id': nid, 'chart_id': cid, 'project_id': npid,
                                      'sort_order': r_order(n.get('sort_order', 0), '節点'),
                                      'parent_project_id': pp})
        except (ValueError, TypeError, AttributeError) as e:
            raise ValueError('%s：%s' % (label, e))

    orders = data.get('summary_orders')
    if orders is None:
        orders = []          # 版 1・2 はとりまとめの並びを持たない
    if not isinstance(orders, list):
        raise ValueError('"summary_orders" は配列で書いてください')
    for i, o in enumerate(orders, 1):
        try:
            if not isinstance(o, dict):
                raise ValueError('正しくありません')
            fy = r_year(o.get('fiscal_year'))
            cat = r_str(o.get('category'), '区分', 100, nullable=False)
            opid = r_id(o.get('project_id'), '事業')
            if opid not in pids:
                raise ValueError('事業（id %d）がスナップショットにありません' % opid)
            uniq('summary_orders', (fy, cat, opid), '並び（%d年度・%s・事業 id %d）' % (fy, cat, opid))
            rows['summary_orders'].append(dict({
                'fiscal_year': fy, 'category': cat, 'project_id': opid,
                'sort_order': r_order(o.get('sort_order', 0), 'とりまとめ')},
                **r_stamp(o, 'とりまとめ', created=False)))
        except (ValueError, TypeError, AttributeError) as e:
            raise ValueError('とりまとめの並び %d件目：%s' % (i, e))

    funds = data.get('funds')
    if funds is None:
        funds = []           # 版 5 までは外部資金台帳を持たない
    if not isinstance(funds, list):
        raise ValueError('"funds" は配列で書いてください')
    for i, o in enumerate(funds, 1):
        try:
            if not isinstance(o, dict):
                raise ValueError('正しくありません')
            fid = r_id(o.get('id'), '外部資金')
            uniq('funds', fid, '外部資金の id')
            st = r_str(o.get('source_table'), '取り込み元', 100, nullable=False)
            sk = r_str(o.get('source_key'), '整理番号', 100, nullable=False)
            uniq('funds', (st, sk), '外部資金（%s・%s）' % (st, sk))
            row = {'id': fid, 'source_table': st, 'source_key': sk, 'fiscal_year': r_year(o.get('fiscal_year')),
                   'sort_order': r_order(o.get('sort_order', 0), '外部資金'),
                   'expense': r_amount(o.get('expense'), '経費'), 'direct': r_amount(o.get('direct'), '直接経費'),
                   'indirect': r_amount(o.get('indirect'), '間接経費'), 'note': r_str(o.get('note'), '備考')}
            for k, lim in FUND_TEXT_LIMITS.items():
                row[k] = r_str(o.get(k), k, lim, nullable=False) if o.get(k) is not None else ''
            pp = o.get('project_id')
            row['project_id'] = r_id(pp, '外部資金の事業') if pp is not None else None
            if row['project_id'] is not None and row['project_id'] not in pids:
                row['project_id'] = None
            rows['funds'].append(dict(row, **r_stamp(o, '外部資金')))
        except (ValueError, TypeError, AttributeError) as e:
            raise ValueError('外部資金 %d件目：%s' % (i, e))
    return rows


FUND_COLS = ('id', 'source_table', 'source_key', 'fiscal_year', 'series', 'sort_order', 'role', 'affiliation', 'person',
             'program', 'kind', 'partner', 'title', 'expense', 'direct', 'indirect', 'note', 'project_id',
             'created_by', 'created_at', 'updated_by', 'updated_at')

# 置き換えで中身を入れ直すテーブル（消すのはこの逆順）
RESTORE_TABLES = [
    ('projects', 'e_trajectory_projects',
     ('id', 'code', 'name', 'category', 'note', 'sort_order', 'access_policy',
      'created_by', 'created_at', 'updated_by', 'updated_at')),
    ('project_groups', 'e_trajectory_project_groups', ('project_id', 'group_id')),
    ('years', 'e_trajectory_years',
     ('id', 'project_id', 'fiscal_year', 'expense', 'budget', 'settlement', 'note', 'updated_by', 'updated_at')),
    ('executions', 'e_trajectory_executions',
     ('id', 'project_id', 'fiscal_year', 'as_of', 'amount', 'note',
      'created_by', 'created_at', 'updated_by', 'updated_at')),
    ('sources', 'e_trajectory_sources',
     ('id', 'project_id', 'fiscal_year', 'sort_order', 'title', 'url', 'note',
      'created_by', 'created_at', 'updated_by', 'updated_at')),
    ('charts', 'e_trajectory_charts',
     ('id', 'title', 'description', 'chart_type', 'year_from', 'year_to', 'sort_order', 'access_policy', 'stack',
      'created_by', 'created_at', 'updated_by', 'updated_at')),
    ('chart_groups', 'e_trajectory_chart_groups', ('chart_id', 'group_id')),
    ('nodes', 'e_trajectory_chart_nodes', ('id', 'chart_id', 'project_id', 'sort_order', 'parent_project_id')),
    ('summary_orders', 'e_trajectory_summary_orders',
     ('fiscal_year', 'category', 'project_id', 'sort_order', 'updated_by', 'updated_at')),
    ('funds', 'e_trajectory_funds', FUND_COLS),
]


def run_restore(data, dry_run):
    """
    置き換え：事業台帳と図の定義をすべて消し，スナップショットの中身を id ごと入れ直す．
    1トランザクションで行い，誤りがあれば何も変えない．点検（dry run）は最後に取り消す．
    置き換える直前の状態は，更新記録（entity=all，action=restore）の before_json に丸ごと残す．
    """
    gname = {g_['name']: g_['id'] for g_ in all_groups()}
    messages = []
    rows = _parse_snapshot(data, gname, messages)
    current = export_snapshot()
    report = {'mode': 'restore', 'before': current['counts'],
              'after': {'projects': len(rows['projects']), 'years': len(rows['years']),
                        'executions': len(rows['executions']), 'sources': len(rows['sources']),
                        'charts': len(rows['charts']), 'nodes': len(rows['nodes']),
                        'summary_orders': len(rows['summary_orders']), 'funds': len(rows['funds'])},
              'snapshot_exported_at': data.get('exported_at') or '', 'messages': messages}
    with Tx() as cur:
        for key, table, cols in reversed(RESTORE_TABLES):
            cur.execute("DELETE FROM %s" % table)
        for key, table, cols in RESTORE_TABLES:
            if not rows[key]:
                continue
            sql = "INSERT INTO %s (%s) VALUES (%s)" % (table, ', '.join(cols), _in(cols))
            cur.executemany(sql, [tuple(r[c] for c in cols) for r in rows[key]])
        hist(cur, 'all', 0, 'restore', current,
             {'snapshot_exported_at': report['snapshot_exported_at'], 'counts': report['after']})
        if dry_run:
            raise _DryRun(report)
    return report


def run_import(data, dry_run):
    """
    事業台帳の足し込み（データアップロード）．事業は code（無ければ name）で照合し，
    台帳の項目は渡されたものだけを書き換える．年度の値は上書き，
    執行額・情報源は同じものが無ければ足す．
    """
    projects = data.get('projects')
    if not isinstance(projects, list):
        raise ValueError('"projects" の配列がありません')
    gname = {g_['name']: g_['id'] for g_ in all_groups()}
    report = {'created': 0, 'updated': 0, 'years': 0, 'executions': 0, 'sources': 0, 'skipped': 0, 'messages': []}
    if data.get('charts'):
        report['messages'].append('図の定義（%d件）は足し込みでは取り込みません．図も戻すときは「置き換え」を使ってください'
                                  % len(data['charts']))
    if data.get('funds'):
        report['messages'].append('外部資金台帳（%d件）は足し込みでは取り込みません．公式テーブルからの取り込みか「置き換え」を使ってください'
                                  % len(data['funds']))
    if data.get('summary_orders'):
        report['messages'].append('とりまとめの並び（%d件）は足し込みでは取り込みません．戻すときは「置き換え」を使ってください'
                                  % len(data['summary_orders']))
    now, uid = get_jst_now(), current_user_id()
    ledger_keys = ('code', 'name', 'category', 'note', 'sort_order', 'access_policy')
    with Tx() as cur:
        for i, p in enumerate(projects, 1):
            label = '%d件目' % i
            try:
                name = p_text(p.get('name'), 200)
                code = p_text(p.get('code'), 50)
                if not name and not code:
                    raise ValueError('name も code もありません')
                label = '%d件目（%s）' % (i, name or code)
                if code:
                    cur.execute("SELECT * FROM e_trajectory_projects WHERE code = %s", (code,))
                else:
                    cur.execute("SELECT * FROM e_trajectory_projects WHERE name = %s AND code IS NULL", (name,))
                found = cur.fetchall()
                if len(found) > 1:
                    raise ValueError('照合できる事業が複数あります')
                before = found[0] if found else None
                gids = None
                if 'groups' in p:
                    gids = []
                    for gn in p.get('groups') or []:
                        if gn in gname:
                            gids.append(gname[gn])
                        else:
                            report['messages'].append('%s：グループ「%s」が見つかりません' % (label, gn))
                if before:
                    pid = before['id']
                    sets, vals = [], []
                    for k in ledger_keys:
                        if k in p:
                            v = p[k]
                            if k == 'sort_order':
                                v = p_order(v)
                            elif k == 'access_policy':
                                v = p_policy(v)
                            elif k == 'code':
                                v = p_text(v, 50) or None
                            elif k == 'name':
                                v = p_text(v, 200) or before['name']
                            else:
                                v = p_text(v)
                            sets.append('%s=%%s' % k)
                            vals.append(v)
                    if sets and not dry_run:
                        cur.execute("UPDATE e_trajectory_projects SET %s, updated_by=%%s, updated_at=%%s WHERE id=%%s"
                                    % ', '.join(sets), tuple(vals) + (uid, now, pid))
                        cur.execute("SELECT * FROM e_trajectory_projects WHERE id = %s", (pid,))
                        hist(cur, 'project', pid, 'import', before, cur.fetchone())
                    report['updated'] += 1
                else:
                    if not name:
                        raise ValueError('新しい事業には name が要ります')
                    if dry_run:
                        pid = None
                    else:
                        cur.execute("INSERT INTO e_trajectory_projects (code, name, category, note, sort_order, "
                                    "access_policy, created_by, created_at, updated_by, updated_at) "
                                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                                    (code or None, name, p_text(p.get('category'), 100), p_text(p.get('note')),
                                     p_order(p.get('sort_order')), p_policy(p.get('access_policy')),
                                     uid, now, uid, now))
                        pid = cur.lastrowid
                        cur.execute("SELECT * FROM e_trajectory_projects WHERE id = %s", (pid,))
                        hist(cur, 'project', pid, 'import', None, cur.fetchone())
                    report['created'] += 1
                if gids is not None and pid and not dry_run:
                    _set_groups(cur, 'e_trajectory_project_groups', 'project_id', pid, sorted(set(gids)))
                for y in p.get('years') or []:
                    fy = p_year(y.get('fiscal_year'))
                    e, b, s = p_amount(y.get('expense')), p_amount(y.get('budget')), p_amount(y.get('settlement'))
                    if pid and not dry_run:
                        _upsert_year(cur, pid, fy, e, b, s, p_text(y.get('note')))
                    report['years'] += 1
                for x in p.get('executions') or []:
                    fy, as_of, amt = p_year(x.get('fiscal_year')), p_date(x.get('as_of')), p_amount(x.get('amount'))
                    if as_of is None or amt is None:
                        raise ValueError('執行額には as_of と amount が要ります')
                    if pid:
                        cur.execute("SELECT id FROM e_trajectory_executions WHERE project_id=%s AND fiscal_year=%s "
                                    "AND as_of=%s AND amount=%s", (pid, fy, as_of, amt))
                        if cur.fetchall():
                            report['skipped'] += 1
                            continue
                    if pid and not dry_run:
                        cur.execute("INSERT INTO e_trajectory_executions (project_id, fiscal_year, as_of, amount, note, "
                                    "created_by, created_at, updated_by, updated_at) "
                                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                                    (pid, fy, as_of, amt, p_text(x.get('note'), 500), uid, now, uid, now))
                    report['executions'] += 1
                for sx in p.get('sources') or []:
                    fy, url, title = p_year(sx.get('fiscal_year')), p_url(sx.get('url')), p_text(sx.get('title'), 300)
                    if not title and not url:
                        raise ValueError('情報源には title か url が要ります')
                    if pid:
                        cur.execute("SELECT id FROM e_trajectory_sources WHERE project_id=%s AND fiscal_year=%s "
                                    "AND url=%s AND title=%s", (pid, fy, url, title or url))
                        if cur.fetchall():
                            report['skipped'] += 1
                            continue
                    if pid and not dry_run:
                        cur.execute("INSERT INTO e_trajectory_sources (project_id, fiscal_year, sort_order, title, url, "
                                    "note, created_by, created_at, updated_by, updated_at) "
                                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                                    (pid, fy, p_order(sx.get('sort_order')), title or url, url,
                                     p_text(sx.get('note')), uid, now, uid, now))
                    report['sources'] += 1
            except ValueError as e:
                raise ValueError('%s：%s' % (label, e))
        if dry_run:
            raise _DryRun(report)
    return report


class _DryRun(Exception):
    """点検だけのときに Tx を rollback させるための例外"""
    def __init__(self, report):
        super().__init__('dry run')
        self.report = report


@e_trajectory_bp.route('/api/import', methods=['POST'])
def api_import():
    """
    データアップロード．mode='merge'（足し込み．既定）は照合して足す・書き換える．
    mode='restore'（置き換え）はデータダウンロードの JSON で台帳と図をそっくり入れ替える．
    """
    deny = editor_required_json()
    if deny:
        return deny
    d = request.get_json(silent=True) or {}
    dry_run = bool(d.get('dry_run'))
    mode = 'restore' if d.get('mode') == 'restore' else 'merge'
    try:
        data = d.get('data')
        if isinstance(data, str):
            data = json.loads(data)
        if not isinstance(data, dict):
            raise ValueError('JSON のオブジェクトを渡してください')
        if mode == 'restore':
            report = run_restore(data, dry_run)
        else:
            report = run_import(data, dry_run)
        return jsonify({'success': True, 'dry_run': False, 'mode': mode, 'report': report})
    except _DryRun as dr:
        return jsonify({'success': True, 'dry_run': True, 'mode': mode, 'report': dr.report})
    except json.JSONDecodeError as e:
        return jsonify({'success': False, 'error': 'JSON を読めません：%s' % e}), 400
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except mysql.connector.IntegrityError as e:
        logging.error("e_trajectory api_import integrity: %s", e)
        return jsonify({'success': False, 'error': 'データの整合が取れないので登録しませんでした：%s' % e.msg}), 400
    except Exception as e:
        logging.error("e_trajectory api_import: %s", e)
        return jsonify({'success': False, 'error': '登録できませんでした'}), 500


# ────────────────────────────────────────────
# テキスト版（オールの入口・Claude 向け）
# ────────────────────────────────────────────

def _money(v):
    return '' if v is None else '{:,}'.format(int(v))


def _page(title, parts):
    body = ''.join(parts)
    html = ('<!DOCTYPE html><html lang="ja"><head><meta charset="UTF-8"><title>%s - Eトラ</title>'
            '<style>body{font-family:sans-serif;max-width:1100px;margin:20px auto;padding:0 12px;line-height:1.6}'
            'table{border-collapse:collapse;margin:8px 0}td,th{border:1px solid #ccc;padding:3px 8px;font-size:13px}'
            'td.n{text-align:right}</style></head><body><h1>%s</h1>%s</body></html>') % (escape(title), escape(title), body)
    return Response(html, mimetype='text/html')


def _table(head, rows, num_cols=()):
    h = ''.join('<th>%s</th>' % escape(x) for x in head)
    b = ''
    for r in rows:
        b += '<tr>' + ''.join('<td%s>%s</td>' % (' class="n"' if i in num_cols else '', escape(x))
                              for i, x in enumerate(r)) + '</tr>'
    return '<table><tr>%s</tr>%s</table>' % (h, b)


@e_trajectory_bp.route('/text/')
def text_index():
    ps = load_projects()
    cs = load_charts()
    parts = ['<p>Eトラは事業台帳です．事業ごとに年度ごとの経費・予算・決算，時点つきの執行額，情報源を持ちます．'
             'サンキー図に使うのは経費です．金額の単位は円です．</p>',
             '<h2>2次元表</h2><ul>']
    for k, v in MEASURES.items():
        u = url_for('e_trajectory.text_matrix', measure=k)
        parts.append('<li><a href="%s">%s</a>（%s）</li>' % (escape(u), escape(v + 'の表'), escape(u)))
    parts.append('</ul><h2>事業（%d件，順位数の順）</h2><ul>' % len(ps))
    for p in ps:
        u = url_for('e_trajectory.text_project', pid=p['id'])
        parts.append('<li>%s <a href="%s">%s</a>（%s）</li>' % (escape(order_str(p['sort_order'])), escape(u),
                                                              escape(p['name']), escape(u)))
    parts.append('</ul><h2>外部資金とりまとめ</h2><ul><li><a href="%s">すべての年度</a></li>'
                 % escape(url_for('e_trajectory.text_funds')))
    for y in funds_years():
        u = url_for('e_trajectory.text_funds', year=y)
        parts.append('<li><a href="%s">%d年度</a>（%s）</li>' % (escape(u), y, escape(u)))
    parts.append('</ul><h2>とりまとめ（年度ごと，すべての区分）</h2><ul>')
    for y in build_summary()['years']:
        u = url_for('e_trajectory.text_summary', year=y, category=ALL_CATEGORIES)
        parts.append('<li><a href="%s">%d年度</a>（%s）</li>' % (escape(u), y, escape(u)))
    parts.append('</ul><h2>サンキー図（%d件）</h2><ul>' % len(cs))
    for c in cs:
        u = url_for('e_trajectory.text_chart', cid=c['id'])
        parts.append('<li><a href="%s">%s</a>（%s，%s）</li>' % (escape(u), escape(c['title']),
                                                              escape(CHART_TYPES.get(c['chart_type'], '')), escape(u)))
    parts.append('</ul>')
    return _page('Eトラ 目次', parts)


@e_trajectory_bp.route('/text/matrix')
def text_matrix():
    try:
        y_from, y_to = _year_args()
    except ValueError:
        y_from = y_to = None
    m = build_matrix(request.args.get('measure') or 'expense', y_from, y_to)
    head = ['順位数', '事業', '区分'] + ['%d年度' % y for y in m['years']]
    rows = [[r['sort_order'], r['name'], r['category']] + [_money(r['values'][str(y)]) for y in m['years']]
            for r in m['rows']]
    rows.append(['', '合計', ''] + [_money(m['totals'][str(y)]) for y in m['years']])
    num = tuple(range(3, 3 + len(m['years'])))
    return _page('Eトラ %sの表（単位：円）' % m['measure_label'],
                 ['<p>行は事業（順位数の順），列は年度．空欄は値が未登録．</p>', _table(head, rows, num)])


@e_trajectory_bp.route('/text/project/<int:pid>')
def text_project(pid):
    p = load_project(pid)
    if not p or not can_view(p['access_policy'], p['group_ids']):
        return _page('Eトラ 事業が見つかりません', ['<p>この事業は見つからないか，閲覧の範囲外です．</p>'])
    parts = [_table(['項目', '内容'], [['事業コード', p.get('code') or ''], ['事業名', p['name']],
                                        ['区分', p.get('category') or ''], ['順位数', order_str(p['sort_order'])],
                                        ['備考', p.get('note') or ''], ['更新', fmt_datetime(p.get('updated_at'))]])]
    ys = q("SELECT * FROM e_trajectory_years WHERE project_id = %s ORDER BY fiscal_year", (pid,))
    parts.append('<h2>年度ごとの値（円）</h2>')
    parts.append(_table(['年度', '経費', '予算', '決算', '備考'],
                        [[str(r['fiscal_year']), _money(r['expense']), _money(r['budget']), _money(r['settlement']),
                          r['note'] or ''] for r in ys], (1, 2, 3)))
    ex = q("SELECT * FROM e_trajectory_executions WHERE project_id = %s ORDER BY fiscal_year, as_of, id", (pid,))
    parts.append('<h2>執行額（時点つき，円）</h2>')
    parts.append(_table(['年度', '時点', '金額', '備考'],
                        [[str(r['fiscal_year']), fmt_date(r['as_of']), _money(r['amount']), r['note'] or '']
                         for r in ex], (2,)))
    parts.append('<h2>情報源（年度ごと，順位数の順）</h2>')
    cur_y = None
    for r in q("SELECT * FROM e_trajectory_sources WHERE project_id = %s ORDER BY fiscal_year, sort_order, id", (pid,)):
        if r['fiscal_year'] != cur_y:
            if cur_y is not None:
                parts.append('</ul>')
            cur_y = r['fiscal_year']
            parts.append('<h3>%d年度</h3><ul>' % cur_y)
        link = ('<a href="%s">%s</a>' % (escape(r['url']), escape(r['title']))) if r['url'] else escape(r['title'])
        parts.append('<li>%s %s %s %s</li>' % (escape(order_str(r['sort_order'])), link,
                                               escape(r['url'] or ''), escape(r['note'] or '')))
    if cur_y is not None:
        parts.append('</ul>')
    return _page('Eトラ 事業：%s' % p['name'], parts)


@e_trajectory_bp.route('/text/chart/<int:cid>')
def text_chart(cid):
    c = load_chart(cid)
    if not c or not can_view(c['access_policy'], c['group_ids']):
        return _page('Eトラ 図が見つかりません', ['<p>この図は見つからないか，閲覧の範囲外です．</p>'])
    d = compute_chart(c)
    parts = ['<p>%s（%s，値は経費，単位：円）</p>' % (escape(c.get('description') or ''), escape(d['type_label']))]
    if d['type'] == 'stream':
        head = ['順位数', '事業'] + ['%d年度' % y for y in d['years']]
        rows = [[s['sort_order'], s['name']] + [_money(v) for v in s['values']] for s in d['series']]
        parts.append(_table(head, rows, tuple(range(2, 2 + len(d['years'])))))
    else:
        names = {n['project_id']: n['name'] for n in d['nodes']}
        parts.append('<p>%d年度．親の幅は「自分の経費」と「子の幅の合計」の大きい方．</p>' % d['year'])
        rows = [[n['sort_order'], '　' * n['depth'] + n['name'], names.get(n['parent'], ''),
                 _money(n['own']), _money(n['total'])] for n in d['nodes']]
        parts.append(_table(['順位数', '事業', '親', '経費', '幅'], rows, (3, 4)))
    if d['hidden']:
        parts.append('<p>閲覧の範囲外の事業が %d 件あり，図から外しています．</p>' % d['hidden'])
    return _page('Eトラ 図：%s' % c['title'], parts)


@e_trajectory_bp.route('/text/summary')
def text_summary():
    try:
        year, category = _summary_args(request.args)
    except ValueError:
        year, category = None, None
    sm = build_summary(year, category)
    parts = ['<p>%d年度・%s．その年度に年度の値・執行額・情報源のどれかがある事業を，表示順位数の順に並べる．'
             '金額の単位は円．空欄は値が未登録．</p>' % (sm['year'], escape(sm['category_label']))]
    other = ' '.join('<a href="%s">%s</a>' % (
        escape(url_for('e_trajectory.text_summary', year=sm['year'], category=c['key'])), escape(c['label']))
        for c in sm['categories'])
    parts.append('<p>区分：%s</p>' % other)
    head = ['表示順位数', '事業', '区分', '経費', '予算', '決算', '執行額（件）', '情報源（件）']
    h = ''.join('<th>%s</th>' % escape(x) for x in head)
    b = ''
    for r in sm['rows']:
        u = url_for('e_trajectory.text_project', pid=r['id'])
        b += ('<tr><td class="n">%s</td><td><a href="%s">%s</a></td><td>%s</td><td class="n">%s</td>'
              '<td class="n">%s</td><td class="n">%s</td><td class="n">%d</td><td class="n">%d</td></tr>') % (
            escape(r['order']), escape(u), escape(r['name']), escape(r['category']), escape(_money(r['expense'])),
            escape(_money(r['budget'])), escape(_money(r['settlement'])), r['executions'], r['sources'])
    t = sm['totals']
    b += ('<tr><td></td><td>合計（%d件）</td><td></td><td class="n">%s</td><td class="n">%s</td><td class="n">%s</td>'
          '<td></td><td></td></tr>') % (len(sm['rows']), escape(_money(t['expense'])), escape(_money(t['budget'])),
                                         escape(_money(t['settlement'])))
    parts.append('<table><tr>%s</tr>%s</table>' % (h, b))
    return _page('Eトラ とりまとめ：%d年度・%s' % (sm['year'], sm['category_label']), parts)


@e_trajectory_bp.route('/text/funds')
def text_funds():
    """?from=&to=（空は −∞〜＋∞．?year= も読む）"""
    d = build_funds(*_funds_range_args(request.args))
    parts = ['<p>%s の外部資金（ANNUAL REPORT 第8章に準じる）．元は Eトラの外部資金台帳で，公式テーブル %s から取り込んだもの．'
             '年度ごとに，並びは表示順位数の順．金額の単位は円．</p>' % (escape(funds_range_label(d)), escape('・'.join(d['sources'])))]
    if not d['blocks']:
        parts.append('<p>この範囲の外部資金はありません．</p>')
    for blk in d['blocks']:
        parts.append('<h1>%d年度</h1>' % blk['year'])
        for sec in blk['sections']:
            f = series_conf(sec['key'])
            parts.append('<h2>%s</h2><p>%s</p>' % (escape(sec['label']), escape(fund_line(sec, f['persons']))))
            for b in sec['blocks']:
                if b['label']:
                    parts.append('<h3>%s</h3><p>%s</p>' % (escape(b['label']), escape(fund_line(b, f['persons']))))
                for g in b['groups']:
                    if g['label']:
                        parts.append('<h4>%s</h4><p>%s</p>' % (escape(g['label']), escape(fund_line(g, f['persons']))))
                    head = ''.join('<th>%s</th>' % escape(x) for x in
                                   ['', '教員名', f['col2_label'], '%d年度%s' % (blk['year'], f['amount_label']),
                                    f['title_label'], '整理番号'])
                    body = ''
                    for n, r in enumerate(g['rows'], 1):
                        t = escape(r['title'])
                        if r['project_id']:
                            t = '<a href="%s">%s</a>' % (escape(url_for('e_trajectory.text_project', pid=r['project_id'])), t)
                        body += ('<tr><td class="n">%d</td><td>%s</td><td>%s</td><td class="n">%s円</td><td>%s</td><td>%s</td></tr>'
                                 % (n, escape(r['person']), escape(r['col2']), escape(_money(r['amount'])), t, escape(r['key'])))
                    parts.append('<table><tr>%s</tr>%s</table>' % (head, body))
            if f['note']:
                parts.append('<p>%s</p>' % escape(f['note']))
    return _page('Eトラ 外部資金とりまとめ：%s' % funds_range_label(d), parts)
