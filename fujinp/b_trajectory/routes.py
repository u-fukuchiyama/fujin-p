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
b_trajectory routes.py
Bトラ — 予算内示の台帳・まとめ×年度の2次元表・サンキー図

設計方針:
  - 台帳（b_trajectory_lines）は内示書に忠実に持つ．1行＝内示書の1事業（年度・所属・事業名・内示額）．
    粒度と年度区切りは内示書のまま．内示額の NULL は「値なし」で 0 と区別する．
  - 台帳の一段上に「まとめ」（b_trajectory_bundles）を置く．外向けに区別しても仕方のない行
    （西垣邸の用地取得と詳細設計など）を，Bトラ担当者が手で一つのまとめ（キャンパス整備など）に入れる．
    台帳の行は bundle_id でまとめを指す．年度をまたいで同じまとめに入れると，年度の流れとしてつながる．
  - 表示の単位（項目）は，まとめと，まとめに入っていない行の自動のまとめ（所属＋事業名が同じ行）．
    項目コードは，まとめが BG-<id>，自動のまとめが BL-<所属|事業名 のハッシュ>．
    2次元表とサンキー図はこの項目で描く．
  - 編集（台帳の内示額・備考・まとめ，まとめの作成・更新・削除，図，データアップロード）は
    admin と「Bトラ_編集者」グループ．
  - 2次元表と台帳は DATA_POLICY の範囲の人に見せる．図は図ごとの公開範囲で見せ，
    図を見られる人には図に載った項目の値も見せる（図の公開は編集者が決める）．
  - どの入口（画面・単独ページ・テキスト版・API）もログインが要る（require_login）．
  - データダウンロードは台帳・まとめ・図の定義を丸ごと書き出す．データアップロード（置き換え）で戻すと，
    id まで含めて元どおりになる．
"""
import re
import json
import hashlib
import datetime
import logging
from decimal import Decimal, InvalidOperation

from pytz import timezone
from flask import render_template, request, jsonify, session, redirect, url_for, g, Response
from markupsafe import escape
import mysql.connector

from db import DatabaseConfig
from auth import redirect_to_dashboard

from . import b_trajectory_bp

JST = timezone('Asia/Tokyo')

# ────────────────────────────────────────────
# 定数
# ────────────────────────────────────────────

EDITOR_GROUP = 'Bトラ_編集者'     # 編集できるグループ（admin は常に編集可）

# 公開範囲の定義表（唯一の正）．並びは広い順．
#   everyone : ログインなしでも見える（ただし Bトラは require_login で全入口にログインを求めるので，
#              いまは「ログインした全員」と同じ働きになる）
#   logged   : ログインした全員が見える
#   regular  : users.category = 'regular' が見える
#   groups   : 指定グループの構成員が見える
# admin と編集者は，公開範囲にかかわらずすべて見える．
ACCESS_POLICIES = {
    'open':           {'label': '🔓 公開（Bトラではログインした全員と同じ）', 'everyone': True,  'logged': True,  'regular': True,  'groups': False},
    'public':         {'label': '🌐 ログインした全員',     'everyone': False, 'logged': True,  'regular': True,  'groups': False},
    'domestic':       {'label': '🏫 構成員（regular）',    'everyone': False, 'logged': False, 'regular': True,  'groups': False},
    'domestic_group': {'label': '🏫👥 構成員＋グループ',   'everyone': False, 'logged': False, 'regular': True,  'groups': True},
    'group':          {'label': '👥 グループ',             'everyone': False, 'logged': False, 'regular': False, 'groups': True},
    'private':        {'label': '🔒 admin と編集者だけ',   'everyone': False, 'logged': False, 'regular': False, 'groups': False},
}
POLICY_ORDER = ['open', 'public', 'domestic', 'domestic_group', 'group', 'private']
DEFAULT_POLICY = 'domestic'
DATA_POLICY = 'domestic'          # 2次元表・台帳を見られる範囲（regular 以上）

MEASURES = {'expense': '内示額'}     # 図に送る値（いまは内示額だけ）
CHART_TYPES = {'stream': '年度の流れ', 'tree': '年度内の分岐'}
STACKS = {'bottom': '積み上げ（下にそろえて上へ）', 'top': '吊り下げ（上にそろえて下へ）'}   # 年度の流れの図の積み方
AUTO_SORT_BASE = 9000      # 自動のまとめの順位数（まとめの後ろに並べる）

YEAR_MIN, YEAR_MAX = 1990, 2100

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
# DB ヘルパー（図の定義は default DB）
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
        "INSERT INTO b_trajectory_history (entity, entity_id, action, before_json, after_json, user_id, created_at) "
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
    if 'mt_user' in g:
        return g.bt_user
    user = None
    uid = current_user_id()
    if uid:
        try:
            user = q1("SELECT id, full_name, category FROM users WHERE id = %s", (uid,))
        except Exception as e:
            logging.error("b_trajectory current_user: %s", e)
    g.bt_user = user
    return user


def is_admin():
    u = current_user()
    return bool(u and u.get('category') == 'admin')


def can_edit():
    if 'mt_can_edit' in g:
        return g.bt_can_edit
    ok = False
    u = current_user()
    if u:
        if u.get('category') == 'admin':
            ok = True
        else:
            try:
                ok = bool(_ug('user_is_in_group')(u['id'], EDITOR_GROUP))
            except Exception as e:
                logging.error("b_trajectory can_edit: %s", e)
                ok = False
    g.bt_can_edit = ok
    return ok


def my_group_ids():
    if 'mt_groups' in g:
        return g.bt_groups
    ids = set()
    u = current_user()
    if u:
        try:
            ids = set(_ug('get_user_group_ids')(u['id']))
        except Exception as e:
            logging.error("b_trajectory my_group_ids: %s", e)
    g.bt_groups = ids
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


def can_view_data():
    """2次元表・台帳を見られるか"""
    return can_view(DATA_POLICY, [])


def editor_required_json():
    if not can_edit():
        return jsonify({'success': False, 'error': '編集の権限がありません'}), 403
    return None


def data_required_json():
    if not can_view_data():
        return jsonify({'success': False, 'error': '閲覧の範囲外です（ログインしてください）'}), 403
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


def p_code(v):
    s = p_text(v, 80)
    return s or None


# ────────────────────────────────────────────
# 公式テーブル（決算報告書）を読む
# ────────────────────────────────────────────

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


# ────────────────────────────────────────────
# 台帳とまとめ（項目の組み立て）
# ────────────────────────────────────────────

def auto_code(dept, name):
    h = hashlib.sha1(('%s|%s' % (dept, name)).encode('utf-8')).hexdigest()[:10]
    return 'BL-' + h


def bundle_code(bid):
    return 'BG-%d' % int(bid)


def load_bundles():
    return q("SELECT * FROM b_trajectory_bundles ORDER BY sort_order, id")


def load_lines():
    return q("SELECT * FROM b_trajectory_lines ORDER BY fiscal_year, id")


def _add(a, b):
    """値なし（None）どうしは値なし，どちらかに値があれば足す"""
    if a is None and b is None:
        return None
    return (a or 0) + (b or 0)


def load_ledger():
    """
    台帳とまとめから，表示の単位（項目）を組み立てる（リクエスト内で1回だけ）．
    項目＝まとめ（BG-id）と，まとめに入っていない行の自動のまとめ（所属＋事業名，BL-hash）．
    返り値：{'items': [...], 'by_code': {...}, 'years': [...], 'lines': [...], 'bundles': [...]}
    """
    if 'bt_ledger' in g:
        return g.bt_ledger
    bundles = load_bundles()
    lines = load_lines()
    items = {}
    for b in bundles:
        code = bundle_code(b['id'])
        items[code] = {'code': code, 'kind': 'bundle', 'bundle_id': b['id'], 'name': b['name'],
                       'category': b.get('category') or '', 'note': b.get('note') or '',
                       'sort_order': order_str(b['sort_order']), 'years': {}, 'line_ids': [], 'depts': []}
    autos = []
    for ln in lines:
        if ln.get('bundle_id') and bundle_code(ln['bundle_id']) in items:
            it = items[bundle_code(ln['bundle_id'])]
        else:
            code = auto_code(ln['dept'], ln['name'])
            it = items.get(code)
            if it is None:
                it = items[code] = {'code': code, 'kind': 'auto', 'bundle_id': None, 'name': ln['name'],
                                    'category': ln['dept'], 'note': '', 'sort_order': None,
                                    'years': {}, 'line_ids': [], 'depts': []}
                autos.append(it)
        fy = ln['fiscal_year']
        it['years'][fy] = _add(it['years'].get(fy), ln['amount']) if fy in it['years'] else ln['amount']
        it['line_ids'].append(ln['id'])
        if ln['dept'] not in it['depts']:
            it['depts'].append(ln['dept'])
    autos.sort(key=lambda it: (it['category'], it['name']))
    for i, it in enumerate(autos):
        it['sort_order'] = order_str(AUTO_SORT_BASE + i)
    out = sorted(items.values(), key=lambda it: (Decimal(it['sort_order']), it['kind'] != 'bundle', it['code']))
    for it in out:
        ys = sorted(it['years'])
        it['year_span'] = ('%d–%d' % (ys[0], ys[-1])) if ys else ''
    years = sorted({ln['fiscal_year'] for ln in lines})
    res = {'items': out, 'by_code': {it['code']: it for it in out}, 'years': years,
           'lines': lines, 'bundles': bundles}
    g.bt_ledger = res
    return res


def item_public(it):
    return {'id': it['code'], 'code': it['code'], 'kind': it['kind'], 'bundle_id': it['bundle_id'],
            'name': it['name'], 'category': it['category'], 'note': it['note'],
            'sort_order': it['sort_order'], 'year_span': it.get('year_span', ''),
            'lines': len(it['line_ids']), 'depts': it['depts'],
            'years': {str(y): v for y, v in sorted(it['years'].items())}}


def line_public(ln, bundles_by_id=None):
    d = {'id': ln['id'], 'fiscal_year': ln['fiscal_year'], 'dept': ln['dept'], 'name': ln['name'],
         'amount': jv(ln['amount']), 'note': ln.get('note') or '', 'prev_name': ln.get('prev_name') or '',
         'src_file': ln.get('src_file') or '', 'src_sheet': ln.get('src_sheet') or '',
         'bundle_id': ln.get('bundle_id'), 'updated_at': fmt_datetime(ln.get('updated_at'))}
    if ln.get('bundle_id') and bundles_by_id is not None:
        b = bundles_by_id.get(ln['bundle_id'])
        d['bundle_name'] = b['name'] if b else ''
        d['item_code'] = bundle_code(ln['bundle_id']) if b else auto_code(ln['dept'], ln['name'])
    else:
        d['bundle_name'] = ''
        d['item_code'] = auto_code(ln['dept'], ln['name'])
    return d


def _match(it, kw):
    return kw in (it['name'] + ' ' + it['category'] + ' ' + ' '.join(it['depts']) + ' ' + it['code']).lower()


def build_matrix(measure='expense', y_from=None, y_to=None, keyword=''):
    led = load_ledger()
    items = led['items']
    if keyword:
        kw = keyword.lower()
        items = [it for it in items if _match(it, kw)]
    yrs = [fy for fy in led['years'] if (y_from is None or fy >= y_from) and (y_to is None or fy <= y_to)]
    if y_from is not None and y_to is not None and y_from <= y_to and y_to - y_from <= 60:
        years = list(range(y_from, y_to + 1))
    elif yrs:
        years = list(range(yrs[0], yrs[-1] + 1))
    else:
        years = []
    rows = []
    for it in items:
        d = item_public(it)
        d['values'] = {str(y): it['years'].get(y) for y in years}
        rows.append(d)
    totals = {str(y): sum((r['values'][str(y)] or 0) for r in rows) for y in years}
    return {'measure': 'expense', 'measure_label': MEASURES['expense'], 'years': years, 'rows': rows,
            'totals': totals}


# ────────────────────────────────────────────
# サンキー図（定義と値はどちらも default DB）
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
        logging.error("b_trajectory all_groups: %s", e)
        return []


def load_charts(visible_only=True):
    rows = q("SELECT * FROM b_trajectory_charts ORDER BY sort_order, id")
    gm = _group_map('b_trajectory_chart_groups', 'chart_id')
    out = []
    for r in rows:
        r['group_ids'] = gm.get(r['id'], [])
        if visible_only and not can_view(r['access_policy'], r['group_ids']):
            continue
        out.append(r)
    return out


def load_chart(cid):
    r = q1("SELECT * FROM b_trajectory_charts WHERE id = %s", (cid,))
    if not r:
        return None
    r['group_ids'] = [x['group_id'] for x in q(
        "SELECT group_id FROM b_trajectory_chart_groups WHERE chart_id = %s", (cid,))]
    r['nodes'] = q("SELECT id, item_code, sort_order, parent_code FROM b_trajectory_chart_nodes "
                   "WHERE chart_id = %s ORDER BY sort_order, id", (cid,))
    return r


def compute_chart(chart):
    """
    図の定義から描画用データを作る．
      stream（年度の流れ）：項目（まとめ）の帯を年度方向に流す．
      tree（年度内の分岐）：year_from の年度で，親から子へ内示額が分かれる．
          親の幅は「自分の内示額」と「子の幅の合計」の大きい方．
    載せる項目が定義に無いときは，すべての項目を順位数の順で使う．
    見当たらない項目コード（まとめを消した，行の名前が変わったなど）は外し，件数を missing で返す．
    """
    ctype = chart.get('chart_type') if chart.get('chart_type') in CHART_TYPES else 'stream'
    off = load_ledger()
    by = off['by_code']
    nodes = chart.get('nodes') or []
    missing = 0
    if nodes:
        picked = []
        for n in nodes:
            code = n.get('item_code')
            if code in by:
                picked.append({'code': code, 'sort_order': Decimal(str(n.get('sort_order') or 0)),
                               'parent': n.get('parent_code') or None})
            else:
                missing += 1
    else:
        picked = [{'code': it['code'], 'sort_order': Decimal(it['sort_order']), 'parent': None} for it in off['items']]
    picked.sort(key=lambda n: (n['sort_order'], Decimal(by[n['code']]['sort_order']), n['code']))
    codes = [n['code'] for n in picked]

    y_from, y_to = chart.get('year_from'), chart.get('year_to')
    base = {'type': ctype, 'type_label': CHART_TYPES[ctype], 'title': chart.get('title') or '',
            'stack': chart.get('stack') if chart.get('stack') in STACKS else 'top',
            'description': chart.get('description') or '', 'hidden': 0, 'missing': missing, 'unit': '円',
            'measure': 'expense', 'measure_label': MEASURES['expense']}
    val = lambda code, y: by[code]['years'].get(y)

    def one_year():
        if y_from:
            return int(y_from)
        ys = [y for y in off['years'] if any(val(c, y) is not None for c in codes)]
        return ys[-1] if ys else get_jst_now().year

    if ctype == 'stream':
        ys = sorted({y for c in codes for y in by[c]['years'] if val(c, y) is not None
                     and (not y_from or y >= int(y_from)) and (not y_to or y <= int(y_to))})
        if y_from and y_to and y_from <= y_to and y_to - y_from <= 60:
            years = list(range(int(y_from), int(y_to) + 1))
        elif ys:
            years = list(range(ys[0], ys[-1] + 1))
        else:
            years = []
        series = [{'project_id': c, 'name': by[c]['name'], 'category': by[c]['category'],
                   'sort_order': order_str(n['sort_order']), 'values': [val(c, y) for y in years]}
                  for n, c in zip(picked, codes)]
        base.update({'years': years, 'series': series})
        return base

    # tree
    year = one_year()
    own = {c: (val(c, year) or 0) for c in codes}
    parent = {}
    for n in picked:
        pp = n['parent']
        if pp and pp in own and pp != n['code']:
            parent[n['code']] = pp
    for c in codes:   # 循環は親を外して断つ
        seen, cur = set(), c
        while cur in parent:
            if cur in seen:
                parent.pop(c, None)
                break
            seen.add(cur)
            cur = parent[cur]
    children = {}
    for c in codes:
        if parent.get(c):
            children.setdefault(parent[c], []).append(c)
    total = {}

    def tot(c):
        if c not in total:
            total[c] = max(own.get(c, 0), sum(tot(x) for x in children.get(c, [])))
        return total[c]

    def depth(c):
        d, cur = 0, c
        while cur in parent:
            d += 1
            cur = parent[cur]
        return d

    out_nodes = [{'project_id': c, 'name': by[c]['name'], 'category': by[c]['category'],
                  'sort_order': order_str(n['sort_order']), 'parent': parent.get(c),
                  'own': val(c, year), 'total': tot(c), 'depth': depth(c)} for n, c in zip(picked, codes)]
    base.update({'year': year, 'nodes': out_nodes})
    return base


def chart_public(c, with_acl=None):
    if with_acl is None:
        with_acl = can_edit()
    d = {'id': c['id'], 'title': c['title'], 'description': c.get('description') or '',
         'chart_type': c.get('chart_type'), 'chart_type_label': CHART_TYPES.get(c.get('chart_type'), ''),
         'year_from': c.get('year_from'), 'year_to': c.get('year_to'),
         'stack': c.get('stack') if c.get('stack') in STACKS else 'top',
         'sort_order': order_str(c.get('sort_order')), 'updated_at': fmt_datetime(c.get('updated_at'))}
    if with_acl:
        d['access_policy'] = c.get('access_policy')
        d['group_ids'] = c.get('group_ids', [])
        d['nodes'] = [{'item_code': n['item_code'], 'sort_order': order_str(n['sort_order']),
                       'parent_code': n['parent_code']} for n in c.get('nodes', [])]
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


def _display_ids():
    """単独ページの charts=1:t,2:b（以前の ids=1,2 も）から図の id を取り出す"""
    out = []
    for x in (request.args.get('charts') or request.args.get('ids') or '').split(','):
        try:
            cid = int(x.split(':')[0])
        except (TypeError, ValueError):
            continue
        if cid > 0:
            out.append(cid)
    return out


@b_trajectory_bp.before_request
def require_login():
    """Bトラはどの入口（画面・単独ページ・テキスト版・API）もログインが要る．
    未ログインなら，画面はログイン画面へ回し，API は 401 を返す．
    FUJIN-P へ戻る入口だけは通す"""
    if request.endpoint == 'b_trajectory.return_to_fujin':
        return None
    if current_user():
        return None
    if '/api/' in request.path:
        return jsonify({'success': False, 'error': 'ログインしてください'}), 401
    return login_redirect()


@b_trajectory_bp.after_request
def no_store(resp):
    """ログイン前後で古い画面が出ないよう，ブラウザに保存させない"""
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@b_trajectory_bp.route('/')
def index():
    """画面（ログイン必須．関門は require_login）"""
    u = current_user()
    return render_template('b_trajectory/index.html',
                           user_name=u.get('full_name') or '',
                           can_edit=can_edit(), can_view_data=can_view_data(), is_admin=is_admin())


@b_trajectory_bp.route('/chart/<int:cid>')
def chart_page(cid):
    """図の単独ページ（ログイン必須）"""
    c = load_chart(cid)
    if not c or not can_view(c['access_policy'], c['group_ids']):
        return render_template('b_trajectory/chart.html', chart=None), 404
    return render_template('b_trajectory/chart.html', chart=chart_public(c, with_acl=False))


@b_trajectory_bp.route('/display')
def display_page():
    """表示の単独ページ（?charts=1:t,2:b&order=asc|desc&scale=common|each&from=&to=．ログイン必須）．
    図ごとの公開範囲は /api/chart/<id> がそのつど確かめる"""
    return render_template('b_trajectory/display.html')


@b_trajectory_bp.route('/return_to_fujin')
def return_to_fujin():
    if current_user_id():
        return redirect_to_dashboard()
    return redirect('/')


# ────────────────────────────────────────────
# API：読み出し
# ────────────────────────────────────────────

@b_trajectory_bp.route('/api/meta')
def api_meta():
    return jsonify({
        'success': True, 'logged_in': True, 'can_edit': can_edit(), 'can_view_data': can_view_data(),
        'policies': [{'key': k, 'label': ACCESS_POLICIES[k]['label']} for k in POLICY_ORDER],
        'measures': [{'key': k, 'label': v} for k, v in MEASURES.items()],
        'chart_types': [{'key': k, 'label': v} for k, v in CHART_TYPES.items()],
        'stacks': [{'key': k, 'label': v} for k, v in STACKS.items()],
        'groups': all_groups() if can_edit() else [],
        'editor_group': EDITOR_GROUP,
    })


@b_trajectory_bp.route('/api/items')
def api_items():
    """項目（まとめと自動のまとめ）の一覧"""
    deny = data_required_json()
    if deny:
        return deny
    try:
        led = load_ledger()
        kw = p_text(request.args.get('q')).lower()
        items = [it for it in led['items'] if not kw or _match(it, kw)]
        return jsonify({'success': True, 'items': [item_public(it) for it in items], 'years': led['years']})
    except Exception as e:
        logging.error("b_trajectory api_items: %s", e)
        return jsonify({'success': False, 'error': '項目を読めませんでした'}), 500


@b_trajectory_bp.route('/api/item/<code>')
def api_item(code):
    """項目1件と，それに入っている台帳の行"""
    deny = data_required_json()
    if deny:
        return deny
    led = load_ledger()
    it = led['by_code'].get(code)
    if not it:
        return jsonify({'success': False, 'error': '項目が見つかりません'}), 404
    bb = {b['id']: b for b in led['bundles']}
    ids = set(it['line_ids'])
    return jsonify({'success': True, 'item': item_public(it),
                    'lines': [line_public(ln, bb) for ln in led['lines'] if ln['id'] in ids]})


def _year_args():
    def opt(name):
        v = request.args.get(name)
        if v in (None, ''):
            return None
        return p_year(v)
    return opt('from'), opt('to')


@b_trajectory_bp.route('/api/matrix')
def api_matrix():
    deny = data_required_json()
    if deny:
        return deny
    try:
        y_from, y_to = _year_args()
        m = build_matrix('expense', y_from, y_to, p_text(request.args.get('q')))
        m['success'] = True
        return jsonify(m)
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logging.error("b_trajectory api_matrix: %s", e)
        return jsonify({'success': False, 'error': '表を作れませんでした'}), 500


@b_trajectory_bp.route('/api/ledger')
def api_ledger():
    """台帳の全行とまとめの一覧（台帳タブのテーブル型エディタ用．絞り込みは画面で行う）"""
    deny = data_required_json()
    if deny:
        return deny
    try:
        led = load_ledger()
        bb = {b['id']: b for b in led['bundles']}
        bundles = []
        for b in led['bundles']:
            it = led['by_code'].get(bundle_code(b['id']))
            bundles.append({'id': b['id'], 'code': bundle_code(b['id']), 'name': b['name'],
                            'category': b.get('category') or '', 'note': b.get('note') or '',
                            'sort_order': order_str(b['sort_order']), 'lines': len(it['line_ids']) if it else 0,
                            'years': {str(y): v for y, v in sorted((it or {}).get('years', {}).items())},
                            'depts': (it or {}).get('depts', []), 'updated_at': fmt_datetime(b.get('updated_at'))})
        return jsonify({'success': True, 'years': led['years'],
                        'lines': [line_public(ln, bb) for ln in led['lines']], 'bundles': bundles})
    except Exception as e:
        logging.error("b_trajectory api_ledger: %s", e)
        return jsonify({'success': False, 'error': '台帳を読めませんでした'}), 500


@b_trajectory_bp.route('/api/charts')
def api_charts():
    try:
        return jsonify({'success': True, 'charts': [chart_public(c, with_acl=False) for c in load_charts()]})
    except Exception as e:
        logging.error("b_trajectory api_charts: %s", e)
        return jsonify({'success': False, 'error': '図の一覧を読めませんでした'}), 500


@b_trajectory_bp.route('/api/chart/<int:cid>')
def api_chart(cid):
    try:
        c = load_chart(cid)
        if not c or not can_view(c['access_policy'], c['group_ids']):
            return jsonify({'success': False, 'error': '図が見つかりません'}), 404
        return jsonify({'success': True, 'chart': chart_public(c), 'data': compute_chart(c)})
    except Exception as e:
        logging.error("b_trajectory api_chart: %s", e)
        return jsonify({'success': False, 'error': '図を作れませんでした'}), 500


# ────────────────────────────────────────────
# API：台帳とまとめの編集（admin と Bトラ_編集者）
# ────────────────────────────────────────────

def _bundle_by_name(cur, name, create):
    """名前でまとめを探す．無ければ create のとき作る（順位数は最後の後ろ）"""
    cur.execute("SELECT * FROM b_trajectory_bundles WHERE name = %s", (name,))
    b = cur.fetchone()
    if b or not create:
        return b
    cur.execute("SELECT COALESCE(MAX(sort_order), 0) AS m FROM b_trajectory_bundles")
    so = Decimal(str(cur.fetchone()['m'])) + 10
    now, uid = get_jst_now(), current_user_id()
    cur.execute("INSERT INTO b_trajectory_bundles (name, category, sort_order, note, created_by, created_at, "
                "updated_by, updated_at) VALUES (%s,'',%s,'',%s,%s,%s,%s)", (name, so, uid, now, uid, now))
    bid = cur.lastrowid
    cur.execute("SELECT * FROM b_trajectory_bundles WHERE id = %s", (bid,))
    b = cur.fetchone()
    hist(cur, 'bundle', bid, 'create', None, b)
    return b


def _set_line_bundle(cur, line_ids, bundle_id):
    now, uid = get_jst_now(), current_user_id()
    n = 0
    for lid in line_ids:
        cur.execute("SELECT * FROM b_trajectory_lines WHERE id = %s", (lid,))
        before = cur.fetchone()
        if not before or before.get('bundle_id') == bundle_id:
            continue
        cur.execute("UPDATE b_trajectory_lines SET bundle_id=%s, updated_by=%s, updated_at=%s WHERE id=%s",
                    (bundle_id, uid, now, lid))
        cur.execute("SELECT * FROM b_trajectory_lines WHERE id = %s", (lid,))
        hist(cur, 'line', lid, 'update', before, cur.fetchone())
        n += 1
    return n


def _ids(lst):
    out = []
    for x in lst or []:
        try:
            out.append(int(x))
        except (TypeError, ValueError):
            pass
    return sorted(set(out))


@b_trajectory_bp.route('/api/lines/bundle', methods=['POST'])
def api_lines_bundle():
    """
    台帳の行をまとめに入れる・外す．{line_ids: [...], bundle_name: '…'}．
    bundle_name が空なら，まとめから外す（自動のまとめに戻る）．無い名前なら，まとめを新しく作る．
    """
    deny = editor_required_json()
    if deny:
        return deny
    try:
        d = request.get_json(silent=True) or {}
        ids = _ids(d.get('line_ids'))
        if not ids:
            return jsonify({'success': False, 'error': '行を選んでください'}), 400
        name = p_text(d.get('bundle_name'), 200)
        with Tx() as cur:
            bid = None
            created = False
            if name:
                cur.execute("SELECT id FROM b_trajectory_bundles WHERE name = %s", (name,))
                created = not cur.fetchone()
                bid = _bundle_by_name(cur, name, create=True)['id']
            n = _set_line_bundle(cur, ids, bid)
        return jsonify({'success': True, 'updated': n, 'bundle_id': bid, 'created': created})
    except (ValueError, TypeError) as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logging.error("b_trajectory api_lines_bundle: %s", e)
        return jsonify({'success': False, 'error': '保存できませんでした：%s' % getattr(e, 'msg', e)}), 500


@b_trajectory_bp.route('/api/line/save', methods=['POST'])
def api_line_save():
    """台帳の行の内示額・備考を直す（年度・所属・事業名は内示書のまま．データアップロードで直す）"""
    deny = editor_required_json()
    if deny:
        return deny
    try:
        d = request.get_json(silent=True) or {}
        lid = int(d.get('id'))
        amount = p_amount(d.get('amount'))
        note = p_text(d.get('note'), 500)
        with Tx() as cur:
            cur.execute("SELECT * FROM b_trajectory_lines WHERE id = %s", (lid,))
            before = cur.fetchone()
            if not before:
                return jsonify({'success': False, 'error': '行が見つかりません'}), 404
            cur.execute("UPDATE b_trajectory_lines SET amount=%s, note=%s, updated_by=%s, updated_at=%s WHERE id=%s",
                        (amount, note, current_user_id(), get_jst_now(), lid))
            cur.execute("SELECT * FROM b_trajectory_lines WHERE id = %s", (lid,))
            hist(cur, 'line', lid, 'update', before, cur.fetchone())
        return jsonify({'success': True})
    except (ValueError, TypeError) as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logging.error("b_trajectory api_line_save: %s", e)
        return jsonify({'success': False, 'error': '保存できませんでした：%s' % getattr(e, 'msg', e)}), 500


@b_trajectory_bp.route('/api/bundle/save', methods=['POST'])
def api_bundle_save():
    """まとめの名前・区分・順位数・備考を作る／直す．{id?, name, category, sort_order, note}"""
    deny = editor_required_json()
    if deny:
        return deny
    try:
        d = request.get_json(silent=True) or {}
        name = p_text(d.get('name'), 200)
        if not name:
            return jsonify({'success': False, 'error': 'まとめの名前を入れてください'}), 400
        vals = (name, p_text(d.get('category'), 100), p_order(d.get('sort_order')), p_text(d.get('note')))
        now, uid = get_jst_now(), current_user_id()
        with Tx() as cur:
            bid = d.get('id')
            if bid:
                bid = int(bid)
                cur.execute("SELECT * FROM b_trajectory_bundles WHERE id = %s", (bid,))
                before = cur.fetchone()
                if not before:
                    return jsonify({'success': False, 'error': 'まとめが見つかりません'}), 404
                cur.execute("UPDATE b_trajectory_bundles SET name=%s, category=%s, sort_order=%s, note=%s, "
                            "updated_by=%s, updated_at=%s WHERE id=%s", vals + (uid, now, bid))
            else:
                before = None
                cur.execute("INSERT INTO b_trajectory_bundles (name, category, sort_order, note, created_by, created_at, "
                            "updated_by, updated_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)", vals + (uid, now, uid, now))
                bid = cur.lastrowid
            cur.execute("SELECT * FROM b_trajectory_bundles WHERE id = %s", (bid,))
            hist(cur, 'bundle', bid, 'update' if before else 'create', before, cur.fetchone())
        return jsonify({'success': True, 'id': bid})
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except mysql.connector.IntegrityError:
        return jsonify({'success': False, 'error': '同じ名前のまとめがすでにあります'}), 400
    except Exception as e:
        logging.error("b_trajectory api_bundle_save: %s", e)
        return jsonify({'success': False, 'error': '保存できませんでした：%s' % getattr(e, 'msg', e)}), 500


@b_trajectory_bp.route('/api/bundle/<int:bid>/delete', methods=['POST'])
def api_bundle_delete(bid):
    """まとめを消す．入っていた行はまとめから外れる（台帳の行は消えない）"""
    deny = editor_required_json()
    if deny:
        return deny
    try:
        with Tx() as cur:
            cur.execute("SELECT * FROM b_trajectory_bundles WHERE id = %s", (bid,))
            before = cur.fetchone()
            if not before:
                return jsonify({'success': False, 'error': 'まとめが見つかりません'}), 404
            cur.execute("SELECT id FROM b_trajectory_lines WHERE bundle_id = %s", (bid,))
            n = _set_line_bundle(cur, [r['id'] for r in cur.fetchall()], None)
            cur.execute("DELETE FROM b_trajectory_bundles WHERE id = %s", (bid,))
            hist(cur, 'bundle', bid, 'delete', before, None)
        return jsonify({'success': True, 'released': n})
    except Exception as e:
        logging.error("b_trajectory api_bundle_delete: %s", e)
        return jsonify({'success': False, 'error': '削除できませんでした'}), 500


# ────────────────────────────────────────────
# API：図の編集（admin と Bトラ_編集者）
# ────────────────────────────────────────────

def _set_groups(cur, table, key, oid, group_ids):
    cur.execute("DELETE FROM %s WHERE %s = %%s" % (table, key), (oid,))
    for gid in group_ids:
        cur.execute("INSERT INTO %s (%s, group_id) VALUES (%%s, %%s)" % (table, key), (oid, gid))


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
        code = p_code(n.get('item_code'))
        if not code or code in seen:
            continue
        seen.add(code)
        nodes.append({'item_code': code, 'sort_order': p_order(n.get('sort_order')),
                      'parent_code': p_code(n.get('parent_code'))})
    codes = {n['item_code'] for n in nodes}
    for n in nodes:
        if n['parent_code'] not in codes or n['parent_code'] == n['item_code']:
            n['parent_code'] = None
    return {'title': title, 'description': p_text(d.get('description')), 'chart_type': ctype,
            'year_from': yf, 'year_to': yt if ctype == 'stream' else None, 'sort_order': p_order(d.get('sort_order')),
            'access_policy': p_policy(d.get('access_policy')), 'group_ids': p_group_ids(d.get('group_ids')),
            'stack': d.get('stack') if d.get('stack') in STACKS else 'top',
            'nodes': nodes}


@b_trajectory_bp.route('/api/chart/preview', methods=['POST'])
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
        logging.error("b_trajectory api_chart_preview: %s", e)
        return jsonify({'success': False, 'error': '下見を作れませんでした'}), 500


def _chart_row_for_hist(cur, cid):
    cur.execute("SELECT * FROM b_trajectory_charts WHERE id = %s", (cid,))
    r = cur.fetchone()
    if not r:
        return None
    cur.execute("SELECT item_code, sort_order, parent_code FROM b_trajectory_chart_nodes WHERE chart_id = %s "
                "ORDER BY sort_order, id", (cid,))
    r = dict(r, nodes=json.dumps([jrow(n) for n in cur.fetchall()], ensure_ascii=False))
    return r


@b_trajectory_bp.route('/api/chart/save', methods=['POST'])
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
                before = _chart_row_for_hist(cur, cid)
                if not before:
                    return jsonify({'success': False, 'error': '図が見つかりません'}), 404
                cur.execute("UPDATE b_trajectory_charts SET title=%s, description=%s, chart_type=%s, year_from=%s, "
                            "year_to=%s, sort_order=%s, access_policy=%s, stack=%s, updated_by=%s, updated_at=%s WHERE id=%s",
                            vals + (uid, now, cid))
            else:
                before = None
                cur.execute("INSERT INTO b_trajectory_charts (title, description, chart_type, year_from, year_to, "
                            "sort_order, access_policy, stack, created_by, created_at, updated_by, updated_at) "
                            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", vals + (uid, now, uid, now))
                cid = cur.lastrowid
            _set_groups(cur, 'b_trajectory_chart_groups', 'chart_id', cid, c['group_ids'])
            cur.execute("DELETE FROM b_trajectory_chart_nodes WHERE chart_id = %s", (cid,))
            for n in c['nodes']:
                cur.execute("INSERT INTO b_trajectory_chart_nodes (chart_id, item_code, sort_order, parent_code) "
                            "VALUES (%s,%s,%s,%s)", (cid, n['item_code'], n['sort_order'], n['parent_code']))
            hist(cur, 'chart', cid, 'update' if before else 'create', before, _chart_row_for_hist(cur, cid))
        return jsonify({'success': True, 'id': cid})
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except mysql.connector.Error as e:
        logging.error("b_trajectory api_chart_save: %s", e)
        return jsonify({'success': False, 'error': '保存できませんでした（DB：%s）．b_trajectory_chart_nodes の列が'
                        'パッケージの tables[] と合っているか確かめてください' % getattr(e, 'msg', e)}), 500
    except Exception as e:
        logging.error("b_trajectory api_chart_save: %s", e)
        return jsonify({'success': False, 'error': '保存できませんでした：%s' % e}), 500


@b_trajectory_bp.route('/api/charts/arrange', methods=['POST'])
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
            st = x.get('stack') if x.get('stack') in STACKS else 'top'
            rows.append((cid, p_order(x.get('sort_order')), st))
        now, uid = get_jst_now(), current_user_id()
        n = 0
        with Tx() as cur:
            for cid, so, st in rows:
                before = _chart_row_for_hist(cur, cid)
                if not before:
                    continue
                if Decimal(str(before['sort_order'])) == so and (before.get('stack') or 'top') == st:
                    continue
                cur.execute("UPDATE b_trajectory_charts SET sort_order=%s, stack=%s, updated_by=%s, updated_at=%s "
                            "WHERE id=%s", (so, st, uid, now, cid))
                hist(cur, 'chart', cid, 'update', before, _chart_row_for_hist(cur, cid))
                n += 1
        return jsonify({'success': True, 'updated': n})
    except (ValueError, TypeError) as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logging.error("b_trajectory api_charts_arrange: %s", e)
        return jsonify({'success': False, 'error': '保存できませんでした：%s' % getattr(e, 'msg', e)}), 500


@b_trajectory_bp.route('/api/chart/<int:cid>/delete', methods=['POST'])
def api_chart_delete(cid):
    deny = editor_required_json()
    if deny:
        return deny
    try:
        with Tx() as cur:
            before = _chart_row_for_hist(cur, cid)
            if not before:
                return jsonify({'success': False, 'error': '図が見つかりません'}), 404
            cur.execute("DELETE FROM b_trajectory_chart_nodes WHERE chart_id = %s", (cid,))
            cur.execute("DELETE FROM b_trajectory_chart_groups WHERE chart_id = %s", (cid,))
            cur.execute("DELETE FROM b_trajectory_charts WHERE id = %s", (cid,))
            hist(cur, 'chart', cid, 'delete', before, None)
        return jsonify({'success': True})
    except Exception as e:
        logging.error("b_trajectory api_chart_delete: %s", e)
        return jsonify({'success': False, 'error': '削除できませんでした：%s' % getattr(e, 'msg', e)}), 500


# ────────────────────────────────────────────
# データダウンロード／アップロード（台帳・まとめ・図の定義）
# ────────────────────────────────────────────
# データダウンロード（スナップショット）は，台帳の行・まとめ・図の定義（節点・グループを含む）を，
# 行の id・作成と更新の記録まで含めて丸ごと書き出す．
# 同じものをデータアップロード（置き換え）に渡すと，ダウンロードした時点の状態にそのまま戻る．
# 内示書から作った最初の台帳も，この形の JSON で流し込む．
# 更新記録（b_trajectory_history）は対象外（置き換えそのものが更新記録に残る）．

SNAPSHOT_FORMAT = 'b_trajectory_ledger_snapshot'   # 旧Bトラ（いまのEトラ）の b_trajectory_snapshot とは別物
SNAPSHOT_VERSION = 1


def _ts(v):
    """日時を秒まで含む文字列に（スナップショット用．None はそのまま）"""
    if v is None:
        return None
    if isinstance(v, datetime.datetime):
        return v.strftime('%Y-%m-%d %H:%M:%S')
    if isinstance(v, datetime.date):
        return v.strftime('%Y-%m-%d')
    return str(v)


def _stamp(r):
    return {'created_by': r.get('created_by'), 'created_at': _ts(r.get('created_at')),
            'updated_by': r.get('updated_by'), 'updated_at': _ts(r.get('updated_at'))}


def export_snapshot():
    """台帳・まとめ・図の定義を丸ごと書き出す（データダウンロード）"""
    gname = {g_['id']: g_['name'] for g_ in all_groups()}
    lines = [dict({'id': r['id'], 'fiscal_year': r['fiscal_year'], 'dept': r['dept'], 'name': r['name'],
                   'amount': r['amount'], 'note': r.get('note') or '', 'prev_name': r.get('prev_name') or '',
                   'src_file': r.get('src_file') or '', 'src_sheet': r.get('src_sheet') or '',
                   'bundle_id': r.get('bundle_id')}, **_stamp(r))
             for r in q("SELECT * FROM b_trajectory_lines ORDER BY id")]
    bundles = [dict({'id': r['id'], 'name': r['name'], 'category': r.get('category') or '',
                     'sort_order': order_str(r['sort_order']), 'note': r.get('note') or ''}, **_stamp(r))
               for r in q("SELECT * FROM b_trajectory_bundles ORDER BY id")]
    nodes = {}
    for r in q("SELECT * FROM b_trajectory_chart_nodes ORDER BY chart_id, sort_order, id"):
        nodes.setdefault(r['chart_id'], []).append(r)
    charts = []
    for c in load_charts(visible_only=False):
        d = {'id': c['id'], 'title': c['title'], 'description': c.get('description'),
             'chart_type': c['chart_type'], 'year_from': c.get('year_from'), 'year_to': c.get('year_to'),
             'sort_order': order_str(c.get('sort_order')), 'access_policy': c['access_policy'],
             'stack': c.get('stack') if c.get('stack') in STACKS else 'top',
             'groups': [gname[x] for x in sorted(c['group_ids']) if x in gname]}
        d.update(_stamp(c))
        d['nodes'] = [{'id': n['id'], 'item_code': n['item_code'], 'sort_order': order_str(n['sort_order']),
                       'parent_code': n['parent_code']} for n in nodes.get(c['id'], [])]
        charts.append(d)
    return {'format': SNAPSHOT_FORMAT, 'version': SNAPSHOT_VERSION, 'exported_at': fmt_datetime(get_jst_now()),
            'counts': {'lines': len(lines), 'bundles': len(bundles), 'charts': len(charts),
                       'nodes': sum(len(c['nodes']) for c in charts)},
            'lines': lines, 'bundles': bundles, 'charts': charts}


@b_trajectory_bp.route('/api/export')
def api_export():
    deny = editor_required_json()
    if deny:
        return deny
    try:
        body = json.dumps(export_snapshot(), ensure_ascii=False, indent=1)
        fname = 'b_trajectory_snapshot_%s.json' % get_jst_now().strftime('%Y%m%d_%H%M')
        return Response(body, mimetype='application/json',
                        headers={'Content-Disposition': 'attachment; filename=%s' % fname})
    except Exception as e:
        logging.error("b_trajectory api_export: %s", e)
        return jsonify({'success': False, 'error': '書き出せませんでした'}), 500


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


def _r_stack(v):
    if v is None:
        return 'top'     # 積み方を持たない以前のスナップショット
    if v not in STACKS:
        raise ValueError('積み方を読めません：%s' % v)
    return v


def _parse_snapshot(data, gname, messages):
    if data.get('format') != SNAPSHOT_FORMAT:
        raise ValueError('アップロードできるのは Bトラの「データダウンロード」の JSON（format が %s）だけです'
                         % SNAPSHOT_FORMAT)
    if data.get('version') != SNAPSHOT_VERSION:
        raise ValueError('この版のスナップショットは読めません：version %s' % data.get('version'))
    lines, bundles, charts = data.get('lines'), data.get('bundles'), data.get('charts')
    if not isinstance(lines, list) or not isinstance(bundles, list) or not isinstance(charts, list):
        raise ValueError('"lines" "bundles" "charts" の配列が要ります（空でもかまいません）')
    rows = {'bundles': [], 'lines': [], 'charts': [], 'chart_groups': [], 'nodes': []}
    seen_b, bnames = set(), set()
    for i, b in enumerate(bundles, 1):
        if not isinstance(b, dict):
            raise ValueError('まとめ %d件目が正しくありません' % i)
        label = 'まとめ %d件目（%s）' % (i, b.get('name') or '')
        try:
            bid = r_id(b.get('id'), 'まとめ')
            if bid in seen_b:
                raise ValueError('まとめの id が重複しています：%s' % bid)
            seen_b.add(bid)
            name = r_str(b.get('name'), 'まとめの名前', 200, nullable=False)
            if not name.strip() or name in bnames:
                raise ValueError('まとめの名前が空か重複しています：%s' % name)
            bnames.add(name)
            rows['bundles'].append(dict({
                'id': bid, 'name': name, 'category': r_str(b.get('category') or '', '区分', 100, nullable=False),
                'sort_order': r_order(b.get('sort_order', 0), 'まとめ'), 'note': r_str(b.get('note'), '備考')},
                **r_stamp(b, 'まとめ')))
        except (ValueError, TypeError, AttributeError) as e:
            raise ValueError('%s：%s' % (label, e))
    seen_l, codes_known = set(), set('BG-%d' % x for x in seen_b)
    for i, ln in enumerate(lines, 1):
        if not isinstance(ln, dict):
            raise ValueError('台帳の行 %d件目が正しくありません' % i)
        label = '台帳の行 %d件目（%s）' % (i, ln.get('name') or '')
        try:
            lid = r_id(ln.get('id'), '台帳の行')
            if lid in seen_l:
                raise ValueError('台帳の行の id が重複しています：%s' % lid)
            seen_l.add(lid)
            dept = r_str(ln.get('dept'), '所属', 100, nullable=False)
            name = r_str(ln.get('name'), '事業名', 200, nullable=False)
            if not name.strip():
                raise ValueError('事業名がありません')
            bid = ln.get('bundle_id')
            if bid is not None:
                bid = r_id(bid, 'まとめ')
                if bid not in seen_b:
                    raise ValueError('まとめ（id %s）がスナップショットにありません' % bid)
            else:
                codes_known.add(auto_code(dept, name))
            amount = ln.get('amount')
            if amount is not None and (isinstance(amount, bool) or not isinstance(amount, int)):
                raise ValueError('内示額は円の整数で書いてください：%s' % amount)
            rows['lines'].append(dict({
                'id': lid, 'fiscal_year': r_year(ln.get('fiscal_year')), 'dept': dept, 'name': name,
                'amount': amount, 'note': r_str(ln.get('note') or '', '備考', 500, nullable=False),
                'prev_name': r_str(ln.get('prev_name') or '', '前年度事業名', 300, nullable=False),
                'src_file': r_str(ln.get('src_file') or '', '出典ファイル', 255, nullable=False),
                'src_sheet': r_str(ln.get('src_sheet') or '', '出典シート', 255, nullable=False),
                'bundle_id': bid}, **r_stamp(ln, '台帳の行')))
        except (ValueError, TypeError, AttributeError) as e:
            raise ValueError('%s：%s' % (label, e))
    seen_c, seen_n = set(), set()
    for i, c in enumerate(charts, 1):
        if not isinstance(c, dict):
            raise ValueError('図 %d件目が正しくありません' % i)
        label = '図 %d件目（%s）' % (i, c.get('title') or '')
        try:
            cid = r_id(c.get('id'), '図')
            if cid in seen_c:
                raise ValueError('図の id が重複しています：%s' % cid)
            seen_c.add(cid)
            if c.get('chart_type') not in CHART_TYPES:
                raise ValueError('図の種類を読めません：%s' % c.get('chart_type'))
            if c.get('access_policy') not in ACCESS_POLICIES:
                raise ValueError('公開範囲を読めません：%s' % c.get('access_policy'))
            rows['charts'].append(dict({
                'id': cid, 'title': r_str(c.get('title'), '図の題名', 200, nullable=False),
                'description': r_str(c.get('description'), '説明'), 'chart_type': c['chart_type'],
                'year_from': r_year(c.get('year_from'), nullable=True), 'year_to': r_year(c.get('year_to'), nullable=True),
                'sort_order': r_order(c.get('sort_order', 0), '図'), 'access_policy': c['access_policy'],
                'stack': _r_stack(c.get('stack'))},
                **r_stamp(c, '図')))
            gl = c.get('groups') or []
            if not isinstance(gl, list):
                raise ValueError('groups は名前の配列で書いてください')
            done = set()
            for gn in gl:
                if gn in gname and gname[gn] not in done:
                    done.add(gname[gn])
                    rows['chart_groups'].append({'chart_id': cid, 'group_id': gname[gn]})
                elif gn not in gname:
                    messages.append('%s：グループ「%s」が見つからないので外します' % (label, gn))
            in_chart = set()
            for n in c.get('nodes') or []:
                nid = r_id(n.get('id'), '図の節点')
                if nid in seen_n:
                    raise ValueError('図の節点の id が重複しています：%s' % nid)
                seen_n.add(nid)
                code = r_str(n.get('item_code'), '項目コード', 80, nullable=False)
                if code in in_chart:
                    raise ValueError('同じ項目が2回載っています：%s' % code)
                in_chart.add(code)
                if code not in codes_known:
                    messages.append('%s：項目コード %s は台帳とまとめに見当たりません（図では外して描きます）' % (label, code))
                rows['nodes'].append({'id': nid, 'chart_id': cid, 'item_code': code,
                                      'sort_order': r_order(n.get('sort_order', 0), '節点'),
                                      'parent_code': r_str(n.get('parent_code'), '親の項目コード', 80)})
        except (ValueError, TypeError, AttributeError) as e:
            raise ValueError('%s：%s' % (label, e))
    return rows


RESTORE_TABLES = [
    ('bundles', 'b_trajectory_bundles',
     ('id', 'name', 'category', 'sort_order', 'note', 'created_by', 'created_at', 'updated_by', 'updated_at')),
    ('lines', 'b_trajectory_lines',
     ('id', 'fiscal_year', 'dept', 'name', 'amount', 'note', 'prev_name', 'src_file', 'src_sheet', 'bundle_id',
      'created_by', 'created_at', 'updated_by', 'updated_at')),
    ('charts', 'b_trajectory_charts',
     ('id', 'title', 'description', 'chart_type', 'year_from', 'year_to', 'sort_order', 'access_policy', 'stack',
      'created_by', 'created_at', 'updated_by', 'updated_at')),
    ('chart_groups', 'b_trajectory_chart_groups', ('chart_id', 'group_id')),
    ('nodes', 'b_trajectory_chart_nodes', ('id', 'chart_id', 'item_code', 'sort_order', 'parent_code')),
]


def run_restore(data, dry_run):
    """台帳・まとめ・図の定義をすべて消し，スナップショットの中身を id ごと入れ直す（1トランザクション）"""
    gname = {g_['name']: g_['id'] for g_ in all_groups()}
    messages = []
    rows = _parse_snapshot(data, gname, messages)
    current = export_snapshot()
    report = {'mode': 'restore', 'before': current['counts'],
              'after': {'lines': len(rows['lines']), 'bundles': len(rows['bundles']),
                        'charts': len(rows['charts']), 'nodes': len(rows['nodes'])},
              'snapshot_exported_at': data.get('exported_at') or '', 'messages': messages}
    with Tx() as cur:
        for key, table, cols in reversed(RESTORE_TABLES):
            cur.execute("DELETE FROM %s" % table)
        for key, table, cols in RESTORE_TABLES:
            if rows[key]:
                cur.executemany("INSERT INTO %s (%s) VALUES (%s)" % (table, ', '.join(cols), _in(cols)),
                                [tuple(r[c] for c in cols) for r in rows[key]])
        hist(cur, 'all', 0, 'restore', current,
             {'snapshot_exported_at': report['snapshot_exported_at'], 'counts': report['after']})
        if dry_run:
            raise _DryRun(report)
    return report


class _DryRun(Exception):
    """点検だけのときに Tx を rollback させるための例外"""
    def __init__(self, report):
        super().__init__('dry run')
        self.report = report


@b_trajectory_bp.route('/api/import', methods=['POST'])
def api_import():
    """データアップロード（置き換え）：データダウンロードの JSON で台帳・まとめ・図の定義をそっくり入れ替える"""
    deny = editor_required_json()
    if deny:
        return deny
    d = request.get_json(silent=True) or {}
    dry_run = bool(d.get('dry_run'))
    try:
        data = d.get('data')
        if isinstance(data, str):
            data = json.loads(data)
        if not isinstance(data, dict):
            raise ValueError('JSON のオブジェクトを渡してください')
        report = run_restore(data, dry_run)
        return jsonify({'success': True, 'dry_run': False, 'report': report})
    except _DryRun as dr:
        return jsonify({'success': True, 'dry_run': True, 'report': dr.report})
    except json.JSONDecodeError as e:
        return jsonify({'success': False, 'error': 'JSON を読めません：%s' % e}), 400
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except mysql.connector.IntegrityError as e:
        logging.error("b_trajectory api_import integrity: %s", e)
        return jsonify({'success': False, 'error': 'データの整合が取れないので置き換えませんでした：%s' % e.msg}), 400
    except Exception as e:
        logging.error("b_trajectory api_import: %s", e)
        return jsonify({'success': False, 'error': '置き換えられませんでした'}), 500


# ────────────────────────────────────────────
# テキスト版（オールの入口・Claude 向け）
# ────────────────────────────────────────────

def _money(v):
    return '' if v is None else '{:,}'.format(int(v))


def _page(title, parts):
    body = ''.join(parts)
    html = ('<!DOCTYPE html><html lang="ja"><head><meta charset="UTF-8"><title>%s - Bトラ</title>'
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


SOURCE_NOTE = ('<p>データの源は予算内示書です．台帳は内示書の1事業を1行として持ち（年度・所属・事業名・内示額），'
               'Bトラの担当者が外向けに行を「まとめ」に入れています．表と図の単位は，まとめと，'
               'まとめに入っていない行の自動のまとめ（所属と事業名が同じ行）です．金額の単位は円です．</p>')


def _source_note():
    return SOURCE_NOTE


@b_trajectory_bp.route('/text/')
def text_index():
    cs = load_charts()
    parts = ['<p>Bトラは大学の事業に年度ごとに付いた予算（内示額）の流れを見せます．</p>', _source_note()]
    if can_view_data():
        led = load_ledger()
        u = url_for('b_trajectory.text_matrix')
        parts.append('<h2>2次元表</h2><ul><li><a href="%s">内示額の表</a>（%s）</li></ul>' % (escape(u), escape(u)))
        parts.append('<h2>項目（%d件，順位数の順）</h2><ul>' % len(led['items']))
        for it in led['items']:
            u = url_for('b_trajectory.text_item', code=it['code'])
            parts.append('<li>%s <a href="%s">%s</a>（%s，%s，台帳の行 %d）</li>' % (
                escape(it['sort_order']), escape(u), escape(it['name']),
                escape('まとめ' if it['kind'] == 'bundle' else '自動のまとめ'), escape(u), len(it['line_ids'])))
        parts.append('</ul>')
    parts.append('<h2>サンキー図（%d件）</h2><ul>' % len(cs))
    for c in cs:
        u = url_for('b_trajectory.text_chart', cid=c['id'])
        parts.append('<li><a href="%s">%s</a>（%s，%s）</li>' % (escape(u), escape(c['title']),
                                                              escape(CHART_TYPES.get(c['chart_type'], '')), escape(u)))
    parts.append('</ul>')
    return _page('Bトラ 目次', parts)


@b_trajectory_bp.route('/text/matrix')
def text_matrix():
    if not can_view_data():
        return _page('Bトラ 閲覧の範囲外です', ['<p>2次元表は構成員（regular）以上が見られます．</p>'])
    try:
        y_from, y_to = _year_args()
    except ValueError:
        y_from = y_to = None
    m = build_matrix('expense', y_from, y_to)
    head = ['順位数', '項目', '区分・所属'] + ['%d年度' % y for y in m['years']]
    rows = [[r['sort_order'], r['name'], r['category'] or '，'.join(r['depts'])]
            + [_money(r['values'][str(y)]) for y in m['years']] for r in m['rows']]
    rows.append(['', '合計', ''] + [_money(m['totals'][str(y)]) for y in m['years']])
    num = tuple(range(3, 3 + len(m['years'])))
    return _page('Bトラ 内示額の表（単位：円）',
                 [_source_note(), '<p>行は項目（順位数の順），列は年度．空欄は値が無い年度．</p>', _table(head, rows, num)])


@b_trajectory_bp.route('/text/item/<code>')
def text_item(code):
    if not can_view_data():
        return _page('Bトラ 閲覧の範囲外です', ['<p>台帳は構成員（regular）以上が見られます．</p>'])
    led = load_ledger()
    it = led['by_code'].get(code)
    if not it:
        return _page('Bトラ 項目が見つかりません', ['<p>この項目は台帳とまとめに見当たりません．</p>'])
    ids = set(it['line_ids'])
    parts = [_table(['項目', '内容'], [['項目コード', it['code']], ['名前', it['name']],
                                        ['種類', 'まとめ' if it['kind'] == 'bundle' else '自動のまとめ（所属＋事業名）'],
                                        ['区分', it['category']], ['順位数', it['sort_order']], ['備考', it['note']]]),
             '<h2>年度ごとの内示額（円）</h2>',
             _table(['年度', '内示額'], [[str(y), _money(v)] for y, v in sorted(it['years'].items())], (1,)),
             '<h2>台帳の行（内示書のまま）</h2>',
             _table(['年度', '所属', '事業名', '内示額', '備考', '出典'],
                    [[str(ln['fiscal_year']), ln['dept'], ln['name'], _money(ln['amount']), ln.get('note') or '',
                      '%s／%s' % (ln.get('src_file') or '', ln.get('src_sheet') or '')]
                     for ln in led['lines'] if ln['id'] in ids], (3,))]
    return _page('Bトラ 項目：%s' % it['name'], parts)


@b_trajectory_bp.route('/text/chart/<int:cid>')
def text_chart(cid):
    c = load_chart(cid)
    if not c or not can_view(c['access_policy'], c['group_ids']):
        return _page('Bトラ 図が見つかりません', ['<p>この図は見つからないか，閲覧の範囲外です．</p>'])
    d = compute_chart(c)
    parts = ['<p>%s（%s，値は内示額，単位：円）</p>' % (escape(c.get('description') or ''), escape(d['type_label'])),
             _source_note()]
    if d['type'] == 'stream':
        head = ['順位数', '項目'] + ['%d年度' % y for y in d['years']]
        rows = [[s['sort_order'], s['name']] + [_money(v) for v in s['values']] for s in d['series']]
        parts.append(_table(head, rows, tuple(range(2, 2 + len(d['years'])))))
    else:
        names = {n['project_id']: n['name'] for n in d['nodes']}
        parts.append('<p>%d年度．親の幅は「自分の内示額」と「子の幅の合計」の大きい方．</p>' % d['year'])
        rows = [[n['sort_order'], '　' * n['depth'] + n['name'], names.get(n['parent'], ''),
                 _money(n['own']), _money(n['total'])] for n in d['nodes']]
        parts.append(_table(['順位数', '項目', '親', '内示額', '幅'], rows, (3, 4)))
    if d['missing']:
        parts.append('<p>台帳とまとめに見当たらない項目が %d 件あり，図から外しています．</p>' % d['missing'])
    return _page('Bトラ 図：%s' % c['title'], parts)
