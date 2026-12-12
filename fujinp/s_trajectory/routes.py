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
s_trajectory routes.py
Sトラ — 学生団体台帳・団体×年度の2次元表・サンキー図

設計方針:
  - 単位は学生団体．団体台帳（s_trajectory_orgs）には団体名・別名・区分・順位数・公開範囲だけを持つ．
  - 年度ごとの値は持たない．公式データ集の2つの表をそのつど読み，団体名を台帳の団体名・別名に
    照らして団体に割り当てる．
      T_05_04_学生公認団体概況 … 活動援助金・人数・活動内容
      T_05_04_01_学生プロジェクト一覧 … 学生プロジェクト（STL の前身，2017〜2023年度）の採択額・人数
      T_08_02_04_STL           … STL の支援金額・人数・事業名・応募枠など
    値を直すときは公式データ集の表を直す（公式の表が正本，Sトラはそこからの派生）．
  - 値の種類は5つ：援助の合計（活動援助金＋学生プロジェクト採択額＋STL支援金）・活動援助金・
    学生プロジェクト採択額・STL支援金・人数．
    サンキー図は図ごとに値の種類を選ぶ．
  - 照合できない団体名は「名前の照合」タブに出し，新しい団体として登録するか，既存の団体の別名にする．
  - 団体の親子関係は台帳では持たない．親子はサンキー図の定義ごとに持つ．
  - 並びは順位数（小数点以下2桁）の小さい順．
  - 編集は admin と「Sトラ_編集者」グループ．閲覧は団体ごと・図ごとに
    6段の公開範囲（open／public／domestic／domestic_group／group／private）で決める．
    判定は ACCESS_POLICIES と can_view() の1か所だけで行う．
  - どの入口（画面・単独ページ・テキスト版・API）もログインが要る（require_login）．
  - データダウンロード（スナップショット）とデータアップロードの「置き換え」は対になっていて，
    ダウンロードしたものを置き換えで戻すと，台帳と図の定義が id まで含めて元どおりになる．
    公式データ集の表は対象外．
"""
import re
import json
import datetime
import logging
import unicodedata
from decimal import Decimal, InvalidOperation

from pytz import timezone
from flask import render_template, request, jsonify, session, redirect, url_for, g, Response
from markupsafe import escape
import mysql.connector

from db import DatabaseConfig
from auth import redirect_to_dashboard

from . import s_trajectory_bp

JST = timezone('Asia/Tokyo')

# ────────────────────────────────────────────
# 定数
# ────────────────────────────────────────────

EDITOR_GROUP = 'Sトラ_編集者'     # 編集できるグループ（admin は常に編集可）

# 値を読む公式データ集の表（<owner>$fujinp にある．q_official で読む）
OFFICIAL_CLUBS = 'T_05_04_学生公認団体概況'
OFFICIAL_PROJ = 'T_05_04_01_学生プロジェクト一覧'   # STL の前身（2023年度で終了）
OFFICIAL_STL = 'T_08_02_04_STL'

# 公開範囲の定義表（唯一の正）．並びは広い順．
#   everyone : ログインなしでも見える（ただし Sトラは require_login で全入口にログインを求めるので，
#              いまは「ログインした全員」と同じ働きになる）
#   logged   : ログインした全員が見える
#   regular  : users.category = 'regular' が見える
#   groups   : 指定グループの構成員が見える
# admin と編集者は，公開範囲にかかわらずすべて見える．
ACCESS_POLICIES = {
    'open':           {'label': '🔓 公開（Sトラではログインした全員と同じ）', 'everyone': True,  'logged': True,  'regular': True,  'groups': False},
    'public':         {'label': '🌐 ログインした全員',     'everyone': False, 'logged': True,  'regular': True,  'groups': False},
    'domestic':       {'label': '🏫 構成員（regular）',    'everyone': False, 'logged': False, 'regular': True,  'groups': False},
    'domestic_group': {'label': '🏫👥 構成員＋グループ',   'everyone': False, 'logged': False, 'regular': True,  'groups': True},
    'group':          {'label': '👥 グループ',             'everyone': False, 'logged': False, 'regular': False, 'groups': True},
    'private':        {'label': '🔒 admin と編集者だけ',   'everyone': False, 'logged': False, 'regular': False, 'groups': False},
}
POLICY_ORDER = ['open', 'public', 'domestic', 'domestic_group', 'group', 'private']
DEFAULT_POLICY = 'domestic'

# 値の種類．unit は表示の単位
MEASURES = {
    'total':   {'label': '援助の合計（活動援助金＋学生プロジェクト採択額＋STL支援金）', 'short': '援助の合計', 'unit': '円'},
    'aid':     {'label': '活動援助金（公認団体）', 'short': '活動援助金', 'unit': '円'},
    'proj':    {'label': '学生プロジェクト採択額', 'short': '学生プロジェクト採択額', 'unit': '円'},
    'stl':     {'label': 'STL支援金', 'short': 'STL支援金', 'unit': '円'},
    'members': {'label': '人数', 'short': '人数', 'unit': '人'},
}
MEASURE_ORDER = ['total', 'aid', 'proj', 'stl', 'members']
DEFAULT_MEASURE = 'total'
CHART_TYPES = {'stream': '年度の流れ', 'tree': '年度内の分岐'}
STACKS = {'bottom': '積み上げ（下にそろえて上へ）', 'top': '吊り下げ（上にそろえて下へ）'}   # 年度の流れの図の積み方

YEAR_MIN, YEAR_MAX = 1990, 2100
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


def q_official(sql, params=()):
    """公式データ集の表を読む（公式データ集の表は <owner>$fujinp にある）"""
    conn = mysql.connector.connect(**DatabaseConfig.fujinp())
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
        "INSERT INTO s_trajectory_history (entity, entity_id, action, before_json, after_json, user_id, created_at) "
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
    if 'st_user' in g:
        return g.st_user
    user = None
    uid = current_user_id()
    if uid:
        try:
            user = q1("SELECT id, full_name, category FROM users WHERE id = %s", (uid,))
        except Exception as e:
            logging.error("s_trajectory current_user: %s", e)
    g.st_user = user
    return user


def is_admin():
    u = current_user()
    return bool(u and u.get('category') == 'admin')


def can_edit():
    if 'st_can_edit' in g:
        return g.st_can_edit
    ok = False
    u = current_user()
    if u:
        if u.get('category') == 'admin':
            ok = True
        else:
            try:
                ok = bool(_ug('user_is_in_group')(u['id'], EDITOR_GROUP))
            except Exception as e:
                logging.error("s_trajectory can_edit: %s", e)
                ok = False
    g.st_can_edit = ok
    return ok


def my_group_ids():
    if 'st_groups' in g:
        return g.st_groups
    ids = set()
    u = current_user()
    if u:
        try:
            ids = set(_ug('get_user_group_ids')(u['id']))
        except Exception as e:
            logging.error("s_trajectory my_group_ids: %s", e)
    g.st_groups = ids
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


def p_measure(v):
    v = p_text(v)
    return v if v in MEASURES else DEFAULT_MEASURE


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


def p_aliases(v):
    """別名（1行に1つ）．空行と重複を除いて改行でつなぐ"""
    if isinstance(v, list):
        lines = v
    else:
        lines = str(v or '').splitlines()
    out = []
    for x in lines:
        x = str(x).strip()
        if x and x not in out:
            out.append(x)
    return '\n'.join(out)


# ────────────────────────────────────────────
# 団体名の照合
# ────────────────────────────────────────────

_BRACKETS = re.compile(r'[\s　（）()「」『』【】\[\]〈〉《》"\'“”‘’]')


def norm_name(s):
    """団体名を照合用に正規化する（全角半角・大小文字・空白・かっこの違いを無視）"""
    s = unicodedata.normalize('NFKC', str(s or ''))
    return _BRACKETS.sub('', s).lower()


def alias_list(org):
    return [x for x in (org.get('aliases') or '').splitlines() if x.strip()]


def name_index(orgs):
    """正規化した名前 → 団体 id．同じ名前が二つの団体に当たるときは順位数の小さい方を採り，衝突として返す"""
    idx, clash = {}, {}
    for o in sorted(orgs, key=lambda o: (Decimal(str(o.get('sort_order') or 0)), o['id'])):
        for nm in [o['name']] + alias_list(o):
            k = norm_name(nm)
            if not k:
                continue
            if k in idx and idx[k] != o['id']:
                clash.setdefault(k, {idx[k]}).add(o['id'])
                continue
            idx[k] = o['id']
    return idx, clash


def p_members(v):
    """人数（公認団体概況では文字列）を整数に．数字が無ければ None"""
    if v is None:
        return None
    if isinstance(v, int):
        return v
    m = re.search(r'\d+', unicodedata.normalize('NFKC', str(v)).replace(',', ''))
    return int(m.group(0)) if m else None


# ────────────────────────────────────────────
# 公式データ集の表を読む
# ────────────────────────────────────────────

def official_rows():
    """公式データ集の2つの表を読む（リクエスト内で1回だけ）．読めない表は空にして警告を返す"""
    if 'st_official' in g:
        return g.st_official
    out = {'clubs': [], 'proj': [], 'stl': [], 'warnings': []}
    try:
        out['clubs'] = q_official("SELECT `年度`, `団体名`, `活動内容`, `人数`, `活動援助金`, `序列`, `備考` FROM `%s` "
                         "ORDER BY `年度`, `序列`" % OFFICIAL_CLUBS)
    except Exception as e:
        logging.error("s_trajectory official clubs: %s", e)
        out['warnings'].append('公式データ集の %s を読めませんでした（%s）' % (OFFICIAL_CLUBS, getattr(e, 'msg', e)))
    try:
        out['proj'] = q_official("SELECT `No`, `年度`, `学期`, `プロジェクト名`, `人数`, `顧問`, `採択額`, `備考` FROM `%s` "
                                 "ORDER BY `年度`, `No`" % OFFICIAL_PROJ)
    except Exception as e:
        logging.error("s_trajectory official proj: %s", e)
        out['warnings'].append('公式データ集の %s を読めませんでした（%s）' % (OFFICIAL_PROJ, getattr(e, 'msg', e)))
    try:
        out['stl'] = q_official("SELECT `年度`, `応募枠`, `事業名`, `団体名`, `活動概要`, `人数`, `支援金額`, `開始日`, `終了日`, "
                       "`序列`, `備考` FROM `%s` ORDER BY `年度`, `序列`" % OFFICIAL_STL)
    except Exception as e:
        logging.error("s_trajectory official stl: %s", e)
        out['warnings'].append('公式データ集の %s を読めませんでした（%s）' % (OFFICIAL_STL, getattr(e, 'msg', e)))
    g.st_official = out
    return out


def _blank():
    return {'aid': None, 'proj': None, 'stl': None, 'members_clubs': None, 'members_proj': None, 'members_stl': None,
            'clubs': [], 'proj_items': [], 'stl_items': []}


def _add(a, b):
    if b is None:
        return a
    return (a or 0) + b


def official_values():
    """
    公式データを団体×年度に集める（リクエスト内で1回だけ）．
    戻り値：{'by': {org_id: {年度: rec}}, 'unmatched': {正規化名: {...}}, 'clash': {...}, 'warnings': [...]}
    rec は aid（活動援助金の合計）・proj（学生プロジェクト採択額の合計）・stl（STL支援金の合計）・
    members_clubs・members_proj・members_stl・clubs（概況の行）・proj_items（学生プロジェクトの行）・stl_items（STLの行）．
    学生プロジェクトの「代表者」（学生の氏名）は読まない．
    照合は全団体（公開範囲にかかわらず）に対して行う．見せるかどうかは呼び出し側で決める．
    """
    if 'st_values' in g:
        return g.st_values
    orgs = load_orgs(visible_only=False)
    idx, clash = name_index(orgs)
    off = official_rows()
    by, unmatched = {}, {}

    def place(name, year, src):
        k = norm_name(name)
        if not k or year is None:
            return None
        oid = idx.get(k)
        if oid is None:
            u = unmatched.setdefault(k, {'name': str(name).strip(), 'sources': set(), 'years': set(), 'rows': 0})
            u['sources'].add(src)
            u['years'].add(int(year))
            u['rows'] += 1
            return None
        return by.setdefault(oid, {}).setdefault(int(year), _blank())

    for r in off['clubs']:
        rec = place(r['団体名'], r['年度'], 'clubs')
        if rec is None:
            continue
        rec['aid'] = _add(rec['aid'], jv(r['活動援助金']))
        rec['members_clubs'] = _add(rec['members_clubs'], p_members(r['人数']))
        rec['clubs'].append({'name': r['団体名'], 'activity': r['活動内容'] or '', 'members_raw': jv(r['人数']),
                             'aid': jv(r['活動援助金']), 'note': r['備考'] or ''})
    for r in off['proj']:
        rec = place(r['プロジェクト名'], r['年度'], 'proj')
        if rec is None:
            continue
        rec['proj'] = _add(rec['proj'], jv(r['採択額']))
        rec['members_proj'] = _add(rec['members_proj'], jv(r['人数']))
        rec['proj_items'].append({'name': r['プロジェクト名'], 'no': jv(r['No']), 'term': r['学期'] or '',
                                  'members': jv(r['人数']), 'adviser': r['顧問'] or '', 'amount': jv(r['採択額']),
                                  'note': r['備考'] or ''})
    for r in off['stl']:
        rec = place(r['団体名'], r['年度'], 'stl')
        if rec is None:
            continue
        rec['stl'] = _add(rec['stl'], jv(r['支援金額']))
        rec['members_stl'] = _add(rec['members_stl'], jv(r['人数']))
        rec['stl_items'].append({'name': r['団体名'], 'frame': r['応募枠'] or '', 'project': r['事業名'] or '',
                                 'summary': r['活動概要'] or '', 'members': jv(r['人数']), 'amount': jv(r['支援金額']),
                                 'start': fmt_date(r['開始日']), 'end': fmt_date(r['終了日']),
                                 'order': jv(r['序列']), 'note': r['備考'] or ''})
    for u in unmatched.values():
        u['sources'] = sorted(u['sources'])
        u['years'] = sorted(u['years'])
    names = {o['id']: o['name'] for o in orgs}
    clash_out = [{'key': k, 'orgs': [{'id': i, 'name': names.get(i, '')} for i in sorted(v)]} for k, v in clash.items()]
    g.st_values = {'by': by, 'unmatched': unmatched, 'clash': clash_out, 'warnings': off['warnings']}
    return g.st_values


def measure_value(rec, measure):
    """団体×年度の記録から値を取り出す．値が一つも無ければ None"""
    if not rec:
        return None
    if measure == 'aid':
        return rec['aid']
    if measure == 'proj':
        return rec['proj']
    if measure == 'stl':
        return rec['stl']
    if measure == 'members':
        # 人数は公認団体概況を優先し，無ければ STL，それも無ければ学生プロジェクトの人数を使う
        for k in ('members_clubs', 'members_stl', 'members_proj'):
            if rec[k] is not None:
                return rec[k]
        return None
    if rec['aid'] is None and rec['proj'] is None and rec['stl'] is None:
        return None
    return (rec['aid'] or 0) + (rec['proj'] or 0) + (rec['stl'] or 0)


def org_years(oid):
    return official_values()['by'].get(oid, {})


def year_span(oid):
    ys = sorted(org_years(oid).keys())
    return ('%s–%s' % (ys[0], ys[-1])) if ys else ''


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
        logging.error("s_trajectory all_groups: %s", e)
        return []


def load_orgs(visible_only=True):
    key = 'st_orgs_all'
    if key not in g:
        rows = q("SELECT * FROM s_trajectory_orgs ORDER BY sort_order, id")
        gm = _group_map('s_trajectory_org_groups', 'org_id')
        for r in rows:
            r['group_ids'] = gm.get(r['id'], [])
        g.st_orgs_all = rows
    rows = g.st_orgs_all
    if not visible_only:
        return list(rows)
    return [r for r in rows if can_view(r['access_policy'], r['group_ids'])]


def _forget_orgs():
    """台帳を書き換えたあと，同じリクエストの中で読み直させる"""
    for k in ('st_orgs_all', 'st_values'):
        g.pop(k, None)


def load_org(oid):
    r = q1("SELECT * FROM s_trajectory_orgs WHERE id = %s", (oid,))
    if not r:
        return None
    r['group_ids'] = [x['group_id'] for x in q(
        "SELECT group_id FROM s_trajectory_org_groups WHERE org_id = %s", (oid,))]
    return r


def load_charts(visible_only=True):
    rows = q("SELECT * FROM s_trajectory_charts ORDER BY sort_order, id")
    gm = _group_map('s_trajectory_chart_groups', 'chart_id')
    out = []
    for r in rows:
        r['group_ids'] = gm.get(r['id'], [])
        if visible_only and not can_view(r['access_policy'], r['group_ids']):
            continue
        out.append(r)
    return out


def load_chart(cid):
    r = q1("SELECT * FROM s_trajectory_charts WHERE id = %s", (cid,))
    if not r:
        return None
    r['group_ids'] = [x['group_id'] for x in q(
        "SELECT group_id FROM s_trajectory_chart_groups WHERE chart_id = %s", (cid,))]
    r['nodes'] = q("SELECT org_id, sort_order, parent_org_id FROM s_trajectory_chart_nodes "
                   "WHERE chart_id = %s ORDER BY sort_order, id", (cid,))
    return r


def org_public(r, with_acl=None):
    """団体の行を JSON 用に．公開範囲とグループは編集者にだけ見せる"""
    if with_acl is None:
        with_acl = can_edit()
    d = {
        'id': r['id'], 'code': r.get('code') or '', 'name': r['name'],
        'aliases': r.get('aliases') or '',
        'category': r.get('category') or '', 'note': r.get('note') or '',
        'sort_order': order_str(r.get('sort_order')),
        'updated_at': fmt_datetime(r.get('updated_at')),
    }
    if with_acl:
        d['access_policy'] = r.get('access_policy')
        d['group_ids'] = r.get('group_ids', [])
    return d


def _org_haystack(p):
    return (p['name'] + ' ' + (p.get('aliases') or '') + ' ' + (p.get('category') or '') + ' '
            + (p.get('code') or '') + ' ' + (p.get('note') or '')).lower()


def build_matrix(measure, y_from=None, y_to=None, keyword=''):
    measure = p_measure(measure)
    orgs = load_orgs()
    if keyword:
        kw = keyword.lower()
        orgs = [p for p in orgs if kw in _org_haystack(p)]
    by = official_values()['by']
    years = set()
    for p in orgs:
        for y, rec in by.get(p['id'], {}).items():
            if measure_value(rec, measure) is not None:
                years.add(y)
    years = sorted(years)
    if y_from is not None and y_to is not None and y_from <= y_to and y_to - y_from <= 60:
        years = list(range(y_from, y_to + 1))
    elif years:
        lo = max(years[0], y_from) if y_from is not None else years[0]
        hi = min(years[-1], y_to) if y_to is not None else years[-1]
        years = list(range(lo, hi + 1)) if lo <= hi else []
    rows = []
    for p in orgs:
        d = org_public(p, with_acl=False)
        recs = by.get(p['id'], {})
        d['values'] = {str(y): measure_value(recs.get(y), measure) for y in years}
        rows.append(d)
    totals = {str(y): sum((r['values'][str(y)] or 0) for r in rows) for y in years}
    m = MEASURES[measure]
    return {'measure': measure, 'measure_label': m['label'], 'unit': m['unit'], 'years': years,
            'rows': rows, 'totals': totals, 'warnings': official_values()['warnings']}


# ────────────────────────────────────────────
# サンキー図のデータ
# ────────────────────────────────────────────

def compute_chart(chart):
    """
    図の定義から描画用データを作る．値は図の measure（既定は援助の合計）．
      stream（年度の流れ）：団体の帯を年度方向に流す．
      tree（年度内の分岐）：year_from の年度で，親から子へ値が分かれる．
          親の幅は「自分の値」と「子の幅の合計」の大きい方．
    載せる団体が定義に無いときは，見えるすべての団体を台帳の並びで使う．
    閲覧できない団体は外し，件数を hidden で返す．
    """
    ctype = chart.get('chart_type') if chart.get('chart_type') in CHART_TYPES else 'stream'
    measure = p_measure(chart.get('measure'))
    visible = {p['id']: p for p in load_orgs()}
    by = official_values()['by']
    nodes = chart.get('nodes') or []
    hidden = 0
    if nodes:
        picked = []
        for n in nodes:
            oid = int(n['org_id'])
            if oid in visible:
                picked.append({'org_id': oid, 'sort_order': Decimal(str(n.get('sort_order') or 0)),
                               'parent_org_id': (int(n['parent_org_id']) if n.get('parent_org_id') else None)})
            else:
                hidden += 1
    else:
        picked = [{'org_id': p['id'], 'sort_order': Decimal(str(p['sort_order'] or 0)),
                   'parent_org_id': None} for p in visible.values()]
    picked.sort(key=lambda n: (n['sort_order'], Decimal(str(visible[n['org_id']]['sort_order'] or 0)), n['org_id']))
    oids = [n['org_id'] for n in picked]

    def val(oid, y):
        return measure_value(by.get(oid, {}).get(y), measure)

    y_from = chart.get('year_from')
    y_to = chart.get('year_to')
    m = MEASURES[measure]
    base = {'type': ctype, 'type_label': CHART_TYPES[ctype], 'title': chart.get('title') or '',
            'stack': chart.get('stack') if chart.get('stack') in STACKS else 'bottom',
            'description': chart.get('description') or '', 'hidden': hidden, 'unit': m['unit'],
            'measure': measure, 'measure_label': m['label'], 'warnings': official_values()['warnings']}

    if ctype == 'stream':
        ys = sorted({y for oid in oids for y in by.get(oid, {}) if val(oid, y) is not None})
        if y_from and y_to and y_from <= y_to and y_to - y_from <= 60:
            years = list(range(int(y_from), int(y_to) + 1))
        elif ys:
            lo = max(ys[0], int(y_from)) if y_from else ys[0]
            hi = min(ys[-1], int(y_to)) if y_to else ys[-1]
            years = list(range(lo, hi + 1)) if lo <= hi else []
        else:
            years = []
        series = []
        for n in picked:
            p = visible[n['org_id']]
            series.append({'org_id': p['id'], 'project_id': p['id'], 'name': p['name'],
                           'category': p.get('category') or '', 'sort_order': order_str(n['sort_order']),
                           'values': [val(p['id'], y) for y in years]})
        base.update({'years': years, 'series': series})
        return base

    # tree
    year = int(y_from) if y_from else None
    if year is None:
        ys = [y for oid in oids for y in by.get(oid, {}) if val(oid, y) is not None]
        year = max(ys) if ys else get_jst_now().year
    own = {oid: (val(oid, year) or 0) for oid in oids}
    has = {oid: val(oid, year) for oid in oids}
    parent = {}
    for n in picked:
        pp = n['parent_org_id']
        if pp and pp in oids and pp != n['org_id']:
            parent[n['org_id']] = pp
    # 循環は親を外して断つ
    for oid in oids:
        seen, cur = set(), oid
        while cur in parent:
            if cur in seen:
                parent.pop(oid, None)
                break
            seen.add(cur)
            cur = parent[cur]
    children = {}
    for n in picked:
        pp = parent.get(n['org_id'])
        if pp:
            children.setdefault(pp, []).append(n['org_id'])
    total = {}

    def tot(oid):
        if oid in total:
            return total[oid]
        s = sum(tot(c) for c in children.get(oid, []))
        total[oid] = max(own.get(oid, 0), s)
        return total[oid]

    def depth(oid):
        d, cur = 0, oid
        while cur in parent:
            d += 1
            cur = parent[cur]
        return d

    out_nodes = []
    for n in picked:
        p = visible[n['org_id']]
        out_nodes.append({'org_id': p['id'], 'project_id': p['id'], 'name': p['name'],
                          'category': p.get('category') or '', 'sort_order': order_str(n['sort_order']),
                          'parent': parent.get(p['id']), 'own': has.get(p['id']), 'total': tot(p['id']),
                          'depth': depth(p['id'])})
    base.update({'year': year, 'nodes': out_nodes})
    return base


def chart_public(c, with_acl=None):
    if with_acl is None:
        with_acl = can_edit()
    measure = p_measure(c.get('measure'))
    d = {'id': c['id'], 'title': c['title'], 'description': c.get('description') or '',
         'chart_type': c.get('chart_type'), 'chart_type_label': CHART_TYPES.get(c.get('chart_type'), ''),
         'measure': measure, 'measure_label': MEASURES[measure]['short'],
         'year_from': c.get('year_from'), 'year_to': c.get('year_to'),
         'stack': c.get('stack') if c.get('stack') in STACKS else 'bottom',
         'sort_order': order_str(c.get('sort_order')), 'updated_at': fmt_datetime(c.get('updated_at'))}
    if with_acl:
        d['access_policy'] = c.get('access_policy')
        d['group_ids'] = c.get('group_ids', [])
        d['nodes'] = [{'org_id': n['org_id'], 'sort_order': order_str(n['sort_order']),
                       'parent_org_id': n['parent_org_id']} for n in c.get('nodes', [])]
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


@s_trajectory_bp.before_request
def require_login():
    """Sトラはどの入口（画面・単独ページ・テキスト版・API）もログインが要る．
    未ログインなら，画面はログイン画面へ回し，API は 401 を返す．
    FUJIN-P へ戻る入口だけは通す"""
    if request.endpoint == 's_trajectory.return_to_fujin':
        return None
    if current_user():
        return None
    if '/api/' in request.path:
        return jsonify({'success': False, 'error': 'ログインしてください'}), 401
    return login_redirect()


@s_trajectory_bp.after_request
def no_store(resp):
    """ログイン前後で古い画面が出ないよう，ブラウザに保存させない"""
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@s_trajectory_bp.route('/')
def index():
    """画面（ログイン必須．関門は require_login）"""
    u = current_user()
    return render_template('s_trajectory/index.html', user_name=u.get('full_name') or '',
                           can_edit=can_edit(), is_admin=is_admin())


@s_trajectory_bp.route('/chart/<int:cid>')
def chart_page(cid):
    """図の単独ページ（ログイン必須）"""
    c = load_chart(cid)
    if not c or not can_view(c['access_policy'], c['group_ids']):
        return render_template('s_trajectory/chart.html', chart=None), 404
    return render_template('s_trajectory/chart.html', chart=chart_public(c, with_acl=False))


@s_trajectory_bp.route('/display')
def display_page():
    """表示の単独ページ（?charts=1:t,2:b&order=asc|desc&scale=common|each&from=&to=．ログイン必須）．
    図ごとの公開範囲は /api/chart/<id> がそのつど確かめる"""
    return render_template('s_trajectory/display.html')


@s_trajectory_bp.route('/return_to_fujin')
def return_to_fujin():
    if current_user_id():
        return redirect_to_dashboard()
    return redirect('/')


# ────────────────────────────────────────────
# API：読み出し（ログイン必須．団体・図ごとの公開範囲で絞る）
# ────────────────────────────────────────────

@s_trajectory_bp.route('/api/meta')
def api_meta():
    return jsonify({
        'success': True, 'logged_in': True, 'can_edit': can_edit(),
        'stacks': [{'key': k, 'label': v} for k, v in STACKS.items()],
        'policies': [{'key': k, 'label': ACCESS_POLICIES[k]['label']} for k in POLICY_ORDER],
        'measures': [{'key': k, 'label': MEASURES[k]['label'], 'short': MEASURES[k]['short'],
                      'unit': MEASURES[k]['unit']} for k in MEASURE_ORDER],
        'chart_types': [{'key': k, 'label': v} for k, v in CHART_TYPES.items()],
        'groups': all_groups() if can_edit() else [],
        'editor_group': EDITOR_GROUP,
        'official_tables': [OFFICIAL_CLUBS, OFFICIAL_PROJ, OFFICIAL_STL],
    })


@s_trajectory_bp.route('/api/orgs')
def api_orgs():
    try:
        kw = p_text(request.args.get('q')).lower()
        rows = load_orgs()
        if kw:
            rows = [p for p in rows if kw in _org_haystack(p)]
        out = []
        for p in rows:
            d = org_public(p)
            d['year_span'] = year_span(p['id'])
            out.append(d)
        return jsonify({'success': True, 'orgs': out, 'warnings': official_values()['warnings']})
    except Exception as e:
        logging.error("s_trajectory api_orgs: %s", e)
        return jsonify({'success': False, 'error': '一覧を読めませんでした'}), 500


def org_detail(p):
    """団体1件の年度ごとの値（公式データから）"""
    years = []
    for y, rec in sorted(org_years(p['id']).items()):
        years.append({'fiscal_year': y, 'total': measure_value(rec, 'total'), 'aid': rec['aid'], 'proj': rec['proj'],
                      'stl': rec['stl'],
                      'members': measure_value(rec, 'members'),
                      'members_from': ('clubs' if rec['members_clubs'] is not None
                                       else ('stl' if rec['members_stl'] is not None
                                             else ('proj' if rec['members_proj'] is not None else ''))),
                      'clubs': rec['clubs'], 'proj_items': rec['proj_items'], 'stl_items': rec['stl_items']})
    return years


@s_trajectory_bp.route('/api/org/<int:oid>')
def api_org(oid):
    try:
        p = load_org(oid)
        if not p or not can_view(p['access_policy'], p['group_ids']):
            return jsonify({'success': False, 'error': '団体が見つかりません'}), 404
        srcs = []
        for r in q("SELECT id, fiscal_year, sort_order, title, url, note FROM s_trajectory_sources "
                   "WHERE org_id = %s ORDER BY fiscal_year, sort_order, id", (oid,)):
            d = jrow(r)
            d['sort_order'] = order_str(r['sort_order'])
            srcs.append(d)
        return jsonify({'success': True, 'org': org_public(p), 'years': org_detail(p), 'sources': srcs,
                        'warnings': official_values()['warnings']})
    except Exception as e:
        logging.error("s_trajectory api_org: %s", e)
        return jsonify({'success': False, 'error': '団体を読めませんでした'}), 500


def _year_args():
    def opt(name):
        v = request.args.get(name)
        if v in (None, ''):
            return None
        return p_year(v)
    return opt('from'), opt('to')


@s_trajectory_bp.route('/api/matrix')
def api_matrix():
    try:
        y_from, y_to = _year_args()
        m = build_matrix(request.args.get('measure') or DEFAULT_MEASURE, y_from, y_to,
                         p_text(request.args.get('q')))
        m['success'] = True
        return jsonify(m)
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logging.error("s_trajectory api_matrix: %s", e)
        return jsonify({'success': False, 'error': '表を作れませんでした'}), 500


# ────────────────────────────────────────────
# stats：継続年数の集計（年度スライス）
# ────────────────────────────────────────────

# 集計に使う表．keys は団体×年度の記録のうち，その年度に活動があったとみなす行の並び
STATS_SOURCES = {
    'all':   {'label': '3つの表のどれか', 'keys': ('clubs', 'proj_items', 'stl_items')},
    'clubs': {'label': '公認団体概況', 'keys': ('clubs',)},
    'proj':  {'label': '学生プロジェクト一覧', 'keys': ('proj_items',)},
    'stl':   {'label': 'STL', 'keys': ('stl_items',)},
}
STATS_ORDER = ['all', 'clubs', 'proj', 'stl']


def _span_text(ys):
    """活動年度を「2017〜2019，2021年度」のように縮めて書く"""
    out, i = [], 0
    while i < len(ys):
        j = i
        while j + 1 < len(ys) and ys[j + 1] == ys[j] + 1:
            j += 1
        out.append(str(ys[i]) if i == j else '%d〜%d' % (ys[i], ys[j]))
        i = j + 1
    return '，'.join(out) + '年度' if out else ''


def build_stats(src='all', year=None):
    """
    年度スライスの集計．測定年度 Y に活動のあった団体を，Y 年度末の時点での継続年数
    （Y − 開始年度 + 1．開始年度は選んだ表に最初に行が現れた年度）で分ける．
    Y より前に消えた団体は数えない．途中に空白の年度があっても，継続年数は開始年度から数える．
    全年度通しの集計は，すべての年度についてこの年度スライスを作ったもの．
    活動のあった年度は，選んだ表にその団体の行がある年度（値の有無は問わない）．見る人に見える団体だけを数える．
    """
    src = src if src in STATS_SOURCES else 'all'
    keys = STATS_SOURCES[src]['keys']
    by = official_values()['by']
    orgs = []
    for p in load_orgs():
        ys = sorted(y for y, rec in by.get(p['id'], {}).items() if any(rec[k] for k in keys))
        if not ys:
            continue
        gaps = [y for y in range(ys[0], ys[-1] + 1) if y not in ys]
        orgs.append({'id': p['id'], 'name': p['name'], 'category': p.get('category') or '',
                     'sort_order': order_str(p.get('sort_order')), 'years': ys, 'first': ys[0], 'last': ys[-1],
                     'gaps': gaps, 'years_text': _span_text(ys)})
    years = sorted({y for o in orgs for y in o['years']})
    max_k = (years[-1] - years[0] + 1) if years else 0
    per_year = []
    for y in years:
        buckets = {}
        for o in orgs:
            if y in o['years']:
                buckets.setdefault(y - o['first'] + 1, []).append(o['id'])
        per_year.append({'year': y, 'total': sum(len(v) for v in buckets.values()),
                         'by_k': {str(k): v for k, v in sorted(buckets.items())}})
    # 測定年度の既定：公認団体概況に行のある最新の年度（無ければ最新の年度）
    default_year = None
    for recs in by.values():
        for y, rec in recs.items():
            if rec['clubs'] and (default_year is None or y > default_year):
                default_year = y
    if default_year not in years:
        default_year = years[-1] if years else None
    try:
        year = int(year) if year not in (None, '') else default_year
    except (TypeError, ValueError):
        year = default_year
    if year not in years:
        year = default_year
    return {'src': src, 'src_label': STATS_SOURCES[src]['label'], 'year': year, 'default_year': default_year,
            'years': years, 'max_k': max_k, 'orgs': orgs, 'per_year': per_year,
            'warnings': official_values()['warnings']}


@s_trajectory_bp.route('/api/stats')
def api_stats():
    try:
        st = build_stats(p_text(request.args.get('src')) or 'all', request.args.get('year'))
        st['success'] = True
        st['sources'] = [{'key': k, 'label': STATS_SOURCES[k]['label']} for k in STATS_ORDER]
        return jsonify(st)
    except Exception as e:
        logging.error("s_trajectory api_stats: %s", e)
        return jsonify({'success': False, 'error': '集計できませんでした'}), 500


@s_trajectory_bp.route('/api/charts')
def api_charts():
    try:
        return jsonify({'success': True, 'charts': [chart_public(c, with_acl=False) for c in load_charts()]})
    except Exception as e:
        logging.error("s_trajectory api_charts: %s", e)
        return jsonify({'success': False, 'error': '図の一覧を読めませんでした'}), 500


@s_trajectory_bp.route('/api/chart/<int:cid>')
def api_chart(cid):
    try:
        c = load_chart(cid)
        if not c or not can_view(c['access_policy'], c['group_ids']):
            return jsonify({'success': False, 'error': '図が見つかりません'}), 404
        return jsonify({'success': True, 'chart': chart_public(c), 'data': compute_chart(c)})
    except Exception as e:
        logging.error("s_trajectory api_chart: %s", e)
        return jsonify({'success': False, 'error': '図を作れませんでした'}), 500


# ────────────────────────────────────────────
# API：名前の照合（編集者）
# ────────────────────────────────────────────

SOURCE_LABELS = {'clubs': '公認団体', 'proj': '学生プロジェクト', 'stl': 'STL'}


def _category_for(sources):
    return '・'.join(SOURCE_LABELS[s] for s in ('clubs', 'proj', 'stl') if s in sources)


@s_trajectory_bp.route('/api/match')
def api_match():
    """公式データの団体名のうち，台帳の団体名・別名に当たらないもの（編集者）"""
    deny = editor_required_json()
    if deny:
        return deny
    try:
        v = official_values()
        items = sorted(v['unmatched'].values(), key=lambda u: (u['years'][0] if u['years'] else 0, u['name']))
        out = [{'name': u['name'], 'sources': u['sources'], 'source_label': _category_for(u['sources']),
                'years': u['years'], 'rows': u['rows']} for u in items]
        return jsonify({'success': True, 'unmatched': out, 'clash': v['clash'], 'warnings': v['warnings'],
                        'orgs': [{'id': o['id'], 'name': o['name']} for o in load_orgs(visible_only=False)]})
    except Exception as e:
        logging.error("s_trajectory api_match: %s", e)
        return jsonify({'success': False, 'error': '照合の一覧を作れませんでした'}), 500


def _next_order(cur):
    cur.execute("SELECT MAX(sort_order) AS m FROM s_trajectory_orgs")
    m = cur.fetchone()['m']
    return (Decimal(str(m)) if m is not None else Decimal('0')) + Decimal('10.00')


def _create_org(cur, name, category, sort_order, aliases='', policy=DEFAULT_POLICY, code=None, note=''):
    now, uid = get_jst_now(), current_user_id()
    cur.execute("INSERT INTO s_trajectory_orgs (code, name, aliases, category, note, sort_order, access_policy, "
                "created_by, created_at, updated_by, updated_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (code, name, aliases, category, note, sort_order, policy, uid, now, uid, now))
    oid = cur.lastrowid
    cur.execute("SELECT * FROM s_trajectory_orgs WHERE id = %s", (oid,))
    return oid, cur.fetchone()


def _add_alias(cur, oid, name):
    cur.execute("SELECT * FROM s_trajectory_orgs WHERE id = %s", (oid,))
    before = cur.fetchone()
    if not before:
        raise ValueError('団体が見つかりません')
    keys = {norm_name(before['name'])} | {norm_name(a) for a in alias_list(before)}
    if norm_name(name) in keys:
        return False
    aliases = p_aliases((before.get('aliases') or '') + '\n' + name)
    cur.execute("UPDATE s_trajectory_orgs SET aliases=%s, updated_by=%s, updated_at=%s WHERE id=%s",
                (aliases, current_user_id(), get_jst_now(), oid))
    cur.execute("SELECT * FROM s_trajectory_orgs WHERE id = %s", (oid,))
    hist(cur, 'org', oid, 'update', before, cur.fetchone())
    return True


@s_trajectory_bp.route('/api/match/assign', methods=['POST'])
def api_match_assign():
    """照合できない名前を，新しい団体として登録する（org_id なし）か，既存の団体の別名にする（org_id あり）"""
    deny = editor_required_json()
    if deny:
        return deny
    try:
        d = request.get_json(silent=True) or {}
        name = p_text(d.get('name'), 200)
        if not name:
            return jsonify({'success': False, 'error': '名前がありません'}), 400
        with Tx() as cur:
            if d.get('org_id'):
                oid = int(d['org_id'])
                _add_alias(cur, oid, name)
            else:
                category = p_text(d.get('category'), 100)
                oid, after = _create_org(cur, name, category, _next_order(cur))
                hist(cur, 'org', oid, 'create', None, after)
        return jsonify({'success': True, 'id': oid})
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logging.error("s_trajectory api_match_assign: %s", e)
        return jsonify({'success': False, 'error': '登録できませんでした'}), 500


@s_trajectory_bp.route('/api/match/register_all', methods=['POST'])
def api_match_register_all():
    """照合できない名前をすべて新しい団体として登録する（最初に現れた年度・名前の順に順位数を振る）"""
    deny = editor_required_json()
    if deny:
        return deny
    try:
        d = request.get_json(silent=True) or {}
        dry = bool(d.get('dry_run'))
        items = sorted(official_values()['unmatched'].values(),
                       key=lambda u: (u['years'][0] if u['years'] else 0, u['name']))
        if dry:
            return jsonify({'success': True, 'dry_run': True, 'count': len(items),
                            'names': [u['name'] for u in items]})
        n = 0
        with Tx() as cur:
            so = _next_order(cur)
            for u in items:
                oid, after = _create_org(cur, u['name'][:200], _category_for(u['sources']), so)
                hist(cur, 'org', oid, 'create', None, after)
                so += Decimal('10.00')
                n += 1
        return jsonify({'success': True, 'dry_run': False, 'count': n})
    except Exception as e:
        logging.error("s_trajectory api_match_register_all: %s", e)
        return jsonify({'success': False, 'error': '登録できませんでした'}), 500


# ────────────────────────────────────────────
# API：編集（admin と Sトラ_編集者）
# ────────────────────────────────────────────

def _set_groups(cur, table, key, oid, group_ids):
    cur.execute("DELETE FROM %s WHERE %s = %%s" % (table, key), (oid,))
    for gid in group_ids:
        cur.execute("INSERT INTO %s (%s, group_id) VALUES (%%s, %%s)" % (table, key), (oid, gid))


@s_trajectory_bp.route('/api/org/save', methods=['POST'])
def api_org_save():
    deny = editor_required_json()
    if deny:
        return deny
    try:
        d = request.get_json(silent=True) or {}
        name = p_text(d.get('name'), 200)
        if not name:
            return jsonify({'success': False, 'error': '団体名を入れてください'}), 400
        vals = (p_text(d.get('code'), 50) or None, name, p_aliases(d.get('aliases')), p_text(d.get('category'), 100),
                p_text(d.get('note')), p_order(d.get('sort_order')), p_policy(d.get('access_policy')))
        gids = p_group_ids(d.get('group_ids'))
        now, uid = get_jst_now(), current_user_id()
        with Tx() as cur:
            oid = d.get('id')
            if oid:
                oid = int(oid)
                cur.execute("SELECT * FROM s_trajectory_orgs WHERE id = %s", (oid,))
                before = cur.fetchone()
                if not before:
                    return jsonify({'success': False, 'error': '団体が見つかりません'}), 404
                cur.execute("UPDATE s_trajectory_orgs SET code=%s, name=%s, aliases=%s, category=%s, note=%s, "
                            "sort_order=%s, access_policy=%s, updated_by=%s, updated_at=%s WHERE id=%s",
                            vals + (uid, now, oid))
                action = 'update'
            else:
                before = None
                cur.execute("INSERT INTO s_trajectory_orgs (code, name, aliases, category, note, sort_order, "
                            "access_policy, created_by, created_at, updated_by, updated_at) "
                            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", vals + (uid, now, uid, now))
                oid = cur.lastrowid
                action = 'create'
            _set_groups(cur, 's_trajectory_org_groups', 'org_id', oid, gids)
            cur.execute("SELECT * FROM s_trajectory_orgs WHERE id = %s", (oid,))
            hist(cur, 'org', oid, action, before, cur.fetchone())
        return jsonify({'success': True, 'id': oid})
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except mysql.connector.IntegrityError:
        return jsonify({'success': False, 'error': '同じ団体コードがすでにあります'}), 400
    except Exception as e:
        logging.error("s_trajectory api_org_save: %s", e)
        return jsonify({'success': False, 'error': '保存できませんでした'}), 500


def _delete_org(cur, oid):
    for t in ('s_trajectory_sources', 's_trajectory_org_groups', 's_trajectory_chart_nodes'):
        cur.execute("DELETE FROM %s WHERE org_id = %%s" % t, (oid,))
    cur.execute("UPDATE s_trajectory_chart_nodes SET parent_org_id = NULL WHERE parent_org_id = %s", (oid,))
    cur.execute("DELETE FROM s_trajectory_orgs WHERE id = %s", (oid,))


@s_trajectory_bp.route('/api/org/<int:oid>/delete', methods=['POST'])
def api_org_delete(oid):
    deny = editor_required_json()
    if deny:
        return deny
    try:
        with Tx() as cur:
            cur.execute("SELECT * FROM s_trajectory_orgs WHERE id = %s", (oid,))
            before = cur.fetchone()
            if not before:
                return jsonify({'success': False, 'error': '団体が見つかりません'}), 404
            _delete_org(cur, oid)
            hist(cur, 'org', oid, 'delete', before, None)
        return jsonify({'success': True})
    except Exception as e:
        logging.error("s_trajectory api_org_delete: %s", e)
        return jsonify({'success': False, 'error': '削除できませんでした'}), 500


@s_trajectory_bp.route('/api/org/<int:oid>/merge', methods=['POST'])
def api_org_merge(oid):
    """
    団体の統合：この団体（oid）を統合先（target_id）にまとめる．
    この団体の名前と別名は統合先の別名になり，情報源は統合先へ移る．図の節点も統合先へ付け替える
    （統合先がすでに載っている図では，この団体の節点を消す）．この団体は台帳から消える．
    """
    deny = editor_required_json()
    if deny:
        return deny
    try:
        d = request.get_json(silent=True) or {}
        tid = int(d.get('target_id') or 0)
        if not tid or tid == oid:
            return jsonify({'success': False, 'error': '統合先を選んでください'}), 400
        now, uid = get_jst_now(), current_user_id()
        with Tx() as cur:
            cur.execute("SELECT * FROM s_trajectory_orgs WHERE id IN (%s, %s)", (oid, tid))
            rows = {r['id']: r for r in cur.fetchall()}
            if oid not in rows or tid not in rows:
                return jsonify({'success': False, 'error': '団体が見つかりません'}), 404
            src, before = rows[oid], rows[tid]
            aliases = p_aliases('\n'.join([before.get('aliases') or '', src['name'], src.get('aliases') or '']))
            keys = norm_name(before['name'])
            aliases = '\n'.join(a for a in aliases.splitlines() if norm_name(a) != keys)
            cur.execute("UPDATE s_trajectory_orgs SET aliases=%s, updated_by=%s, updated_at=%s WHERE id=%s",
                        (aliases, uid, now, tid))
            cur.execute("UPDATE s_trajectory_sources SET org_id=%s WHERE org_id=%s", (tid, oid))
            cur.execute("SELECT chart_id FROM s_trajectory_chart_nodes WHERE org_id=%s", (tid,))
            has_target = {r['chart_id'] for r in cur.fetchall()}
            cur.execute("SELECT id, chart_id FROM s_trajectory_chart_nodes WHERE org_id=%s", (oid,))
            for r in cur.fetchall():
                if r['chart_id'] in has_target:
                    cur.execute("DELETE FROM s_trajectory_chart_nodes WHERE id=%s", (r['id'],))
                else:
                    cur.execute("UPDATE s_trajectory_chart_nodes SET org_id=%s WHERE id=%s", (tid, r['id']))
            cur.execute("UPDATE s_trajectory_chart_nodes SET parent_org_id=%s WHERE parent_org_id=%s", (tid, oid))
            cur.execute("UPDATE s_trajectory_chart_nodes SET parent_org_id=NULL WHERE parent_org_id=org_id")
            cur.execute("DELETE FROM s_trajectory_org_groups WHERE org_id=%s", (oid,))
            cur.execute("DELETE FROM s_trajectory_orgs WHERE id=%s", (oid,))
            hist(cur, 'org', oid, 'merge', src, {'merged_into': tid})
            cur.execute("SELECT * FROM s_trajectory_orgs WHERE id = %s", (tid,))
            hist(cur, 'org', tid, 'update', before, cur.fetchone())
        return jsonify({'success': True, 'id': tid})
    except (ValueError, TypeError) as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logging.error("s_trajectory api_org_merge: %s", e)
        return jsonify({'success': False, 'error': '統合できませんでした'}), 500


def _org_exists(cur, oid):
    cur.execute("SELECT id FROM s_trajectory_orgs WHERE id = %s", (oid,))
    return bool(cur.fetchone())


@s_trajectory_bp.route('/api/source/save', methods=['POST'])
def api_source_save():
    deny = editor_required_json()
    if deny:
        return deny
    try:
        d = request.get_json(silent=True) or {}
        oid, fy = int(d.get('org_id')), p_year(d.get('fiscal_year'))
        title, url = p_text(d.get('title'), 300), p_url(d.get('url'))
        if not title and not url:
            return jsonify({'success': False, 'error': '題名か URL を入れてください'}), 400
        vals = (fy, p_order(d.get('sort_order')), title or url, url, p_text(d.get('note')))
        now, uid = get_jst_now(), current_user_id()
        with Tx() as cur:
            if not _org_exists(cur, oid):
                return jsonify({'success': False, 'error': '団体が見つかりません'}), 404
            sid = d.get('id')
            if sid:
                sid = int(sid)
                cur.execute("SELECT * FROM s_trajectory_sources WHERE id = %s AND org_id = %s", (sid, oid))
                before = cur.fetchone()
                if not before:
                    return jsonify({'success': False, 'error': '情報源が見つかりません'}), 404
                cur.execute("UPDATE s_trajectory_sources SET fiscal_year=%s, sort_order=%s, title=%s, url=%s, "
                            "note=%s, updated_by=%s, updated_at=%s WHERE id=%s", vals + (uid, now, sid))
            else:
                before = None
                cur.execute("INSERT INTO s_trajectory_sources (org_id, fiscal_year, sort_order, title, url, note, "
                            "created_by, created_at, updated_by, updated_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                            (oid,) + vals + (uid, now, uid, now))
                sid = cur.lastrowid
            cur.execute("SELECT * FROM s_trajectory_sources WHERE id = %s", (sid,))
            hist(cur, 'source', sid, 'update' if before else 'create', before, cur.fetchone())
        return jsonify({'success': True, 'id': sid})
    except (ValueError, TypeError) as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logging.error("s_trajectory api_source_save: %s", e)
        return jsonify({'success': False, 'error': '保存できませんでした'}), 500


@s_trajectory_bp.route('/api/source/<int:sid>/delete', methods=['POST'])
def api_source_delete(sid):
    deny = editor_required_json()
    if deny:
        return deny
    try:
        with Tx() as cur:
            cur.execute("SELECT * FROM s_trajectory_sources WHERE id = %s", (sid,))
            before = cur.fetchone()
            if before:
                cur.execute("DELETE FROM s_trajectory_sources WHERE id = %s", (sid,))
                hist(cur, 'source', sid, 'delete', before, None)
        return jsonify({'success': True})
    except Exception as e:
        logging.error("s_trajectory api_source_delete: %s", e)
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
            oid = int(n.get('org_id'))
        except (TypeError, ValueError):
            continue
        if oid in seen:
            continue
        seen.add(oid)
        pp = n.get('parent_org_id')
        try:
            pp = int(pp) if pp not in (None, '', 0, '0') else None
        except (TypeError, ValueError):
            pp = None
        nodes.append({'org_id': oid, 'sort_order': p_order(n.get('sort_order')), 'parent_org_id': pp})
    ids = {n['org_id'] for n in nodes}
    for n in nodes:
        if n['parent_org_id'] not in ids or n['parent_org_id'] == n['org_id']:
            n['parent_org_id'] = None
    return {'title': title, 'description': p_text(d.get('description')), 'chart_type': ctype,
            'measure': p_measure(d.get('measure')),
            'year_from': yf, 'year_to': yt, 'sort_order': p_order(d.get('sort_order')),
            'stack': d.get('stack') if d.get('stack') in STACKS else 'bottom',
            'access_policy': p_policy(d.get('access_policy')), 'group_ids': p_group_ids(d.get('group_ids')),
            'nodes': nodes}


@s_trajectory_bp.route('/api/chart/preview', methods=['POST'])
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
        logging.error("s_trajectory api_chart_preview: %s", e)
        return jsonify({'success': False, 'error': '下見を作れませんでした'}), 500


@s_trajectory_bp.route('/api/chart/save', methods=['POST'])
def api_chart_save():
    deny = editor_required_json()
    if deny:
        return deny
    try:
        d = request.get_json(silent=True) or {}
        c = _parse_chart(d)
        now, uid = get_jst_now(), current_user_id()
        vals = (c['title'], c['description'], c['chart_type'], c['measure'], c['year_from'], c['year_to'],
                c['sort_order'], c['access_policy'], c['stack'])
        with Tx() as cur:
            cid = d.get('id')
            if cid:
                cid = int(cid)
                cur.execute("SELECT * FROM s_trajectory_charts WHERE id = %s", (cid,))
                before = cur.fetchone()
                if not before:
                    return jsonify({'success': False, 'error': '図が見つかりません'}), 404
                cur.execute("UPDATE s_trajectory_charts SET title=%s, description=%s, chart_type=%s, measure=%s, "
                            "year_from=%s, year_to=%s, sort_order=%s, access_policy=%s, stack=%s, updated_by=%s, "
                            "updated_at=%s WHERE id=%s", vals + (uid, now, cid))
            else:
                before = None
                cur.execute("INSERT INTO s_trajectory_charts (title, description, chart_type, measure, year_from, "
                            "year_to, sort_order, access_policy, stack, created_by, created_at, updated_by, updated_at) "
                            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", vals + (uid, now, uid, now))
                cid = cur.lastrowid
            _set_groups(cur, 's_trajectory_chart_groups', 'chart_id', cid, c['group_ids'])
            cur.execute("DELETE FROM s_trajectory_chart_nodes WHERE chart_id = %s", (cid,))
            for n in c['nodes']:
                cur.execute("INSERT INTO s_trajectory_chart_nodes (chart_id, org_id, sort_order, parent_org_id) "
                            "SELECT %s, id, %s, %s FROM s_trajectory_orgs WHERE id = %s",
                            (cid, n['sort_order'], n['parent_org_id'], n['org_id']))
            cur.execute("SELECT * FROM s_trajectory_charts WHERE id = %s", (cid,))
            after = cur.fetchone()
            after = dict(after, nodes=json.dumps([jrow(n) for n in c['nodes']], ensure_ascii=False))
            hist(cur, 'chart', cid, 'update' if before else 'create', before, after)
        return jsonify({'success': True, 'id': cid})
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logging.error("s_trajectory api_chart_save: %s", e)
        return jsonify({'success': False, 'error': '保存できませんでした：%s' % getattr(e, 'msg', e)}), 500


@s_trajectory_bp.route('/api/charts/arrange', methods=['POST'])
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
                cur.execute("SELECT * FROM s_trajectory_charts WHERE id = %s", (cid,))
                before = cur.fetchone()
                if not before:
                    continue
                if before.get('chart_type') != 'stream':
                    st = before.get('stack') or 'bottom'     # 年度内の分岐の図には積み方を書かない
                if Decimal(str(before['sort_order'])) == so and (before.get('stack') or 'bottom') == st:
                    continue
                cur.execute("UPDATE s_trajectory_charts SET sort_order=%s, stack=%s, updated_by=%s, updated_at=%s "
                            "WHERE id=%s", (so, st, uid, now, cid))
                cur.execute("SELECT * FROM s_trajectory_charts WHERE id = %s", (cid,))
                hist(cur, 'chart', cid, 'update', before, cur.fetchone())
                n += 1
        return jsonify({'success': True, 'updated': n})
    except (ValueError, TypeError) as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logging.error("s_trajectory api_charts_arrange: %s", e)
        return jsonify({'success': False, 'error': '保存できませんでした：%s' % getattr(e, 'msg', e)}), 500


@s_trajectory_bp.route('/api/chart/<int:cid>/delete', methods=['POST'])
def api_chart_delete(cid):
    deny = editor_required_json()
    if deny:
        return deny
    try:
        with Tx() as cur:
            cur.execute("SELECT * FROM s_trajectory_charts WHERE id = %s", (cid,))
            before = cur.fetchone()
            if not before:
                return jsonify({'success': False, 'error': '図が見つかりません'}), 404
            cur.execute("DELETE FROM s_trajectory_chart_nodes WHERE chart_id = %s", (cid,))
            cur.execute("DELETE FROM s_trajectory_chart_groups WHERE chart_id = %s", (cid,))
            cur.execute("DELETE FROM s_trajectory_charts WHERE id = %s", (cid,))
            hist(cur, 'chart', cid, 'delete', before, None)
        return jsonify({'success': True})
    except Exception as e:
        logging.error("s_trajectory api_chart_delete: %s", e)
        return jsonify({'success': False, 'error': '削除できませんでした'}), 500


# ────────────────────────────────────────────
# データダウンロード／アップロード（JSON）
# ────────────────────────────────────────────

# データダウンロード（スナップショット）は，団体台帳（別名・情報源を含む）と図の定義（節点・グループを含む）を，
# 行の id・作成と更新の記録まで含めて丸ごと書き出す．年度ごとの値は公式データ集にあるので含めない．
# 同じものをデータアップロードの「置き換え」に渡すと，ダウンロードした時点の状態にそのまま戻る．
# データアップロードの「足し込み」にも渡せる．更新記録（s_trajectory_history）は対象外．

SNAPSHOT_FORMAT = 's_trajectory_snapshot'
SNAPSHOT_FORMATS_READABLE = ('s_trajectory_snapshot',)
SNAPSHOT_VERSION = 1
SNAPSHOT_READABLE = (1,)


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
    """団体台帳と図の定義をすべて書き出す（データダウンロード）"""
    gname = {g_['id']: g_['name'] for g_ in all_groups()}

    def names(ids):
        return [gname[x] for x in sorted(ids) if x in gname]

    srcs = {}
    for r in q("SELECT * FROM s_trajectory_sources ORDER BY org_id, fiscal_year, sort_order, id"):
        srcs.setdefault(r['org_id'], []).append(r)
    rows = q("SELECT * FROM s_trajectory_orgs ORDER BY sort_order, id")
    gm = _group_map('s_trajectory_org_groups', 'org_id')
    orgs = []
    for p in rows:
        oid = p['id']
        d = {'id': oid, 'code': p.get('code'), 'name': p['name'], 'aliases': p.get('aliases') or '',
             'category': p.get('category'), 'note': p.get('note'), 'sort_order': order_str(p.get('sort_order')),
             'access_policy': p['access_policy'], 'groups': names(gm.get(oid, []))}
        d.update(_stamp(p))
        d['sources'] = [dict({'id': r['id'], 'fiscal_year': r['fiscal_year'],
                              'sort_order': order_str(r['sort_order']), 'title': r['title'], 'url': r['url'],
                              'note': r['note']}, **_stamp(r)) for r in srcs.get(oid, [])]
        orgs.append(d)

    nodes = {}
    for r in q("SELECT * FROM s_trajectory_chart_nodes ORDER BY chart_id, sort_order, id"):
        nodes.setdefault(r['chart_id'], []).append(r)
    charts = []
    for c in load_charts(visible_only=False):
        d = {'id': c['id'], 'title': c['title'], 'description': c.get('description'),
             'chart_type': c['chart_type'], 'measure': p_measure(c.get('measure')),
             'year_from': c.get('year_from'), 'year_to': c.get('year_to'),
             'sort_order': order_str(c.get('sort_order')), 'access_policy': c['access_policy'],
             'stack': c.get('stack') if c.get('stack') in STACKS else 'bottom',
             'groups': names(c['group_ids'])}
        d.update(_stamp(c))
        d['nodes'] = [{'id': n['id'], 'org_id': n['org_id'], 'sort_order': order_str(n['sort_order']),
                       'parent_org_id': n['parent_org_id']} for n in nodes.get(c['id'], [])]
        charts.append(d)

    return {'format': SNAPSHOT_FORMAT, 'version': SNAPSHOT_VERSION, 'exported_at': fmt_datetime(get_jst_now()),
            'official_tables': [OFFICIAL_CLUBS, OFFICIAL_PROJ, OFFICIAL_STL],
            'counts': _snapshot_counts(orgs, charts), 'orgs': orgs, 'charts': charts}


def _snapshot_counts(orgs, charts):
    return {'orgs': len(orgs),
            'sources': sum(len(p.get('sources') or []) for p in orgs),
            'charts': len(charts),
            'nodes': sum(len(c.get('nodes') or []) for c in charts)}


@s_trajectory_bp.route('/api/export')
def api_export():
    """データダウンロード（スナップショット JSON をファイルとして返す）"""
    deny = editor_required_json()
    if deny:
        return deny
    try:
        body = json.dumps(export_snapshot(), ensure_ascii=False, indent=1)
        fname = 's_trajectory_snapshot_%s.json' % get_jst_now().strftime('%Y%m%d_%H%M')
        return Response(body, mimetype='application/json',
                        headers={'Content-Disposition': 'attachment; filename=%s' % fname})
    except Exception as e:
        logging.error("s_trajectory api_export: %s", e)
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


def _parse_snapshot(data, gname, messages):
    """スナップショットを検査して，テーブルごとの行の並びにする（DB には触れない）"""
    if data.get('format') not in SNAPSHOT_FORMATS_READABLE:
        raise ValueError('置き換えに使えるのは「データダウンロード」の JSON（format が %s）だけです'
                         % SNAPSHOT_FORMAT)
    if data.get('version') not in SNAPSHOT_READABLE:
        raise ValueError('この版のスナップショットは読めません：version %s' % data.get('version'))
    orgs, charts = data.get('orgs'), data.get('charts')
    if not isinstance(orgs, list) or not isinstance(charts, list):
        raise ValueError('"orgs" と "charts" の配列が要ります')
    rows = {k: [] for k in ('orgs', 'org_groups', 'sources', 'charts', 'chart_groups', 'nodes')}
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
    for i, p in enumerate(orgs, 1):
        if not isinstance(p, dict):
            raise ValueError('団体 %d件目が正しくありません' % i)
        label = '団体 %d件目（%s）' % (i, p.get('name') or p.get('code') or '')
        try:
            oid = r_id(p.get('id'), '団体')
            uniq('orgs', oid, '団体の id')
            code = r_str(p.get('code'), '団体コード', 50)
            if code is not None:
                if code in codes:
                    raise ValueError('団体コードが重複しています：%s' % code)
                codes.add(code)
            name = r_str(p.get('name'), '団体名', 200, nullable=False)
            if not name.strip():
                raise ValueError('団体名がありません')
            policy = p.get('access_policy')
            if policy not in ACCESS_POLICIES:
                raise ValueError('公開範囲を読めません：%s' % policy)
            rows['orgs'].append(dict({
                'id': oid, 'code': code, 'name': name,
                'aliases': r_str(p.get('aliases'), '別名') or '',
                'category': r_str(p.get('category'), '区分', 100, nullable=False) if p.get('category') is not None else '',
                'note': r_str(p.get('note'), '備考'),
                'sort_order': r_order(p.get('sort_order', 0), '団体'), 'access_policy': policy},
                **r_stamp(p, '団体')))
            for gid in groups(p.get('groups'), label):
                rows['org_groups'].append({'org_id': oid, 'group_id': gid})
            for s in p.get('sources') or []:
                sid = r_id(s.get('id'), '情報源')
                uniq('sources', sid, '情報源の id')
                url = r_str(s.get('url'), 'URL', 1000, nullable=False) if s.get('url') is not None else ''
                if url and not URL_RE.match(url):
                    raise ValueError('URL は http:// か https:// で始めてください：%s' % url)
                rows['sources'].append(dict({
                    'id': sid, 'org_id': oid, 'fiscal_year': r_year(s.get('fiscal_year')),
                    'sort_order': r_order(s.get('sort_order', 0), '情報源'),
                    'title': r_str(s.get('title'), '題名', 300, nullable=False), 'url': url,
                    'note': r_str(s.get('note'), '情報源の備考')},
                    **r_stamp(s, '情報源')))
        except (ValueError, TypeError, AttributeError) as e:
            raise ValueError('%s：%s' % (label, e))

    oids = seen['orgs']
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
            measure = c.get('measure') if c.get('measure') is not None else DEFAULT_MEASURE
            if measure not in MEASURES:
                raise ValueError('値の種類を読めません：%s' % measure)
            stack = c.get('stack') if c.get('stack') is not None else 'bottom'
            if stack not in STACKS:
                raise ValueError('積み方を読めません：%s' % stack)
            rows['charts'].append(dict({
                'id': cid, 'title': title, 'description': r_str(c.get('description'), '説明'),
                'chart_type': c['chart_type'], 'measure': measure,
                'year_from': r_year(c.get('year_from'), nullable=True),
                'year_to': r_year(c.get('year_to'), nullable=True),
                'sort_order': r_order(c.get('sort_order', 0), '図'), 'access_policy': c['access_policy'],
                'stack': stack},
                **r_stamp(c, '図')))
            for gid in groups(c.get('groups'), label):
                rows['chart_groups'].append({'chart_id': cid, 'group_id': gid})
            for n in c.get('nodes') or []:
                nid = r_id(n.get('id'), '図の節点')
                uniq('nodes', ('id', nid), '図の節点の id')
                noid = r_id(n.get('org_id'), '節点の団体')
                if noid not in oids:
                    raise ValueError('節点の団体（id %d）がスナップショットにありません' % noid)
                uniq('nodes', (cid, noid), '図の節点（団体 id %d）' % noid)
                pp = n.get('parent_org_id')
                if pp is not None:
                    pp = r_id(pp, '節点の親')
                    if pp not in oids:
                        raise ValueError('節点の親（id %d）がスナップショットにありません' % pp)
                rows['nodes'].append({'id': nid, 'chart_id': cid, 'org_id': noid,
                                      'sort_order': r_order(n.get('sort_order', 0), '節点'),
                                      'parent_org_id': pp})
        except (ValueError, TypeError, AttributeError) as e:
            raise ValueError('%s：%s' % (label, e))
    return rows


# 置き換えで中身を入れ直すテーブル（消すのはこの逆順）
RESTORE_TABLES = [
    ('orgs', 's_trajectory_orgs',
     ('id', 'code', 'name', 'aliases', 'category', 'note', 'sort_order', 'access_policy',
      'created_by', 'created_at', 'updated_by', 'updated_at')),
    ('org_groups', 's_trajectory_org_groups', ('org_id', 'group_id')),
    ('sources', 's_trajectory_sources',
     ('id', 'org_id', 'fiscal_year', 'sort_order', 'title', 'url', 'note',
      'created_by', 'created_at', 'updated_by', 'updated_at')),
    ('charts', 's_trajectory_charts',
     ('id', 'title', 'description', 'chart_type', 'measure', 'year_from', 'year_to', 'sort_order', 'access_policy',
      'stack', 'created_by', 'created_at', 'updated_by', 'updated_at')),
    ('chart_groups', 's_trajectory_chart_groups', ('chart_id', 'group_id')),
    ('nodes', 's_trajectory_chart_nodes', ('id', 'chart_id', 'org_id', 'sort_order', 'parent_org_id')),
]


class _DryRun(Exception):
    """点検だけのときに Tx を rollback させるための例外"""
    def __init__(self, report):
        super().__init__('dry run')
        self.report = report


def run_restore(data, dry_run):
    """
    置き換え：団体台帳と図の定義をすべて消し，スナップショットの中身を id ごと入れ直す．
    1トランザクションで行い，誤りがあれば何も変えない．点検（dry run）は最後に取り消す．
    置き換える直前の状態は，更新記録（entity=all，action=restore）の before_json に丸ごと残す．
    """
    gname = {g_['name']: g_['id'] for g_ in all_groups()}
    messages = []
    rows = _parse_snapshot(data, gname, messages)
    current = export_snapshot()
    report = {'mode': 'restore', 'before': current['counts'],
              'after': {'orgs': len(rows['orgs']), 'sources': len(rows['sources']),
                        'charts': len(rows['charts']), 'nodes': len(rows['nodes'])},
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
    団体台帳の足し込み（データアップロード）．団体は code（無ければ name）で照合し，
    台帳の項目は渡されたものだけを書き換える．別名は足し合わせる．情報源は同じものが無ければ足す．
    """
    orgs = data.get('orgs')
    if not isinstance(orgs, list):
        raise ValueError('"orgs" の配列がありません')
    gname = {g_['name']: g_['id'] for g_ in all_groups()}
    report = {'created': 0, 'updated': 0, 'sources': 0, 'skipped': 0, 'messages': []}
    if data.get('charts'):
        report['messages'].append('図の定義（%d件）は足し込みでは取り込みません．図も戻すときは「置き換え」を使ってください'
                                  % len(data['charts']))
    now, uid = get_jst_now(), current_user_id()
    ledger_keys = ('code', 'name', 'category', 'note', 'sort_order', 'access_policy')
    with Tx() as cur:
        for i, p in enumerate(orgs, 1):
            label = '%d件目' % i
            try:
                if not isinstance(p, dict):
                    raise ValueError('団体はオブジェクトで書いてください')
                name = p_text(p.get('name'), 200)
                code = p_text(p.get('code'), 50)
                if not name and not code:
                    raise ValueError('name も code もありません')
                label = '%d件目（%s）' % (i, name or code)
                if code:
                    cur.execute("SELECT * FROM s_trajectory_orgs WHERE code = %s", (code,))
                else:
                    cur.execute("SELECT * FROM s_trajectory_orgs WHERE name = %s AND code IS NULL", (name,))
                found = cur.fetchall()
                if len(found) > 1:
                    raise ValueError('照合できる団体が複数あります')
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
                    oid = before['id']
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
                            elif k == 'category':
                                v = p_text(v, 100)
                            else:
                                v = p_text(v)
                            sets.append('%s=%%s' % k)
                            vals.append(v)
                    if 'aliases' in p:
                        sets.append('aliases=%s')
                        vals.append(p_aliases((before.get('aliases') or '') + '\n' + p_aliases(p.get('aliases'))))
                    if sets and not dry_run:
                        cur.execute("UPDATE s_trajectory_orgs SET %s, updated_by=%%s, updated_at=%%s WHERE id=%%s"
                                    % ', '.join(sets), tuple(vals) + (uid, now, oid))
                        cur.execute("SELECT * FROM s_trajectory_orgs WHERE id = %s", (oid,))
                        hist(cur, 'org', oid, 'import', before, cur.fetchone())
                    report['updated'] += 1
                else:
                    if not name:
                        raise ValueError('新しい団体には name が要ります')
                    if dry_run:
                        oid = None
                    else:
                        cur.execute("INSERT INTO s_trajectory_orgs (code, name, aliases, category, note, sort_order, "
                                    "access_policy, created_by, created_at, updated_by, updated_at) "
                                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                                    (code or None, name, p_aliases(p.get('aliases')), p_text(p.get('category'), 100),
                                     p_text(p.get('note')), p_order(p.get('sort_order')),
                                     p_policy(p.get('access_policy')), uid, now, uid, now))
                        oid = cur.lastrowid
                        cur.execute("SELECT * FROM s_trajectory_orgs WHERE id = %s", (oid,))
                        hist(cur, 'org', oid, 'import', None, cur.fetchone())
                    report['created'] += 1
                if gids is not None and oid and not dry_run:
                    _set_groups(cur, 's_trajectory_org_groups', 'org_id', oid, sorted(set(gids)))
                for sx in p.get('sources') or []:
                    fy, url, title = p_year(sx.get('fiscal_year')), p_url(sx.get('url')), p_text(sx.get('title'), 300)
                    if not title and not url:
                        raise ValueError('情報源には title か url が要ります')
                    if oid:
                        cur.execute("SELECT id FROM s_trajectory_sources WHERE org_id=%s AND fiscal_year=%s "
                                    "AND url=%s AND title=%s", (oid, fy, url, title or url))
                        if cur.fetchall():
                            report['skipped'] += 1
                            continue
                    if oid and not dry_run:
                        cur.execute("INSERT INTO s_trajectory_sources (org_id, fiscal_year, sort_order, title, url, "
                                    "note, created_by, created_at, updated_by, updated_at) "
                                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                                    (oid, fy, p_order(sx.get('sort_order')), title or url, url,
                                     p_text(sx.get('note')), uid, now, uid, now))
                    report['sources'] += 1
            except (ValueError, TypeError, AttributeError) as e:
                raise ValueError('%s：%s' % (label, e))
        if dry_run:
            raise _DryRun(report)
    return report


@s_trajectory_bp.route('/api/import', methods=['POST'])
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
        logging.error("s_trajectory api_import integrity: %s", e)
        return jsonify({'success': False, 'error': 'データの整合が取れないので登録しませんでした：%s' % e.msg}), 400
    except Exception as e:
        logging.error("s_trajectory api_import: %s", e)
        return jsonify({'success': False, 'error': '登録できませんでした'}), 500


# ────────────────────────────────────────────
# テキスト版（オールの入口・Claude 向け）
# ────────────────────────────────────────────

def _num(v):
    return '' if v is None else '{:,}'.format(int(v))


def _page(title, parts):
    body = ''.join(parts)
    html = ('<!DOCTYPE html><html lang="ja"><head><meta charset="UTF-8"><title>%s - Sトラ</title>'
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


@s_trajectory_bp.route('/text/')
def text_index():
    ps = load_orgs()
    cs = load_charts()
    parts = ['<p>Sトラは学生団体の台帳です．団体ごとの年度の値（活動援助金・学生プロジェクト採択額・STL支援金・人数）は，公式データ集の %s と %s から'
             'そのつど読み，団体名と別名で団体に割り当てています．金額の単位は円です．</p>'
             % (escape(OFFICIAL_CLUBS + '・' + OFFICIAL_PROJ), escape(OFFICIAL_STL)),
             '<h2>2次元表</h2><ul>']
    for k in MEASURE_ORDER:
        u = url_for('s_trajectory.text_matrix', measure=k)
        parts.append('<li><a href="%s">%s</a>（%s）</li>' % (escape(u), escape(MEASURES[k]['label'] + 'の表'), escape(u)))
    u = url_for('s_trajectory.text_stats')
    parts.append('</ul><h2>stats</h2><ul><li><a href="%s">継続年数の集計（年度スライスと全年度の流れ）</a>（%s）</li>' % (escape(u), escape(u)))
    parts.append('</ul><h2>団体（%d件，順位数の順）</h2><ul>' % len(ps))
    for p in ps:
        u = url_for('s_trajectory.text_org', oid=p['id'])
        parts.append('<li>%s <a href="%s">%s</a>（%s）</li>' % (escape(order_str(p['sort_order'])), escape(u),
                                                              escape(p['name']), escape(u)))
    parts.append('</ul><h2>サンキー図（%d件）</h2><ul>' % len(cs))
    for c in cs:
        u = url_for('s_trajectory.text_chart', cid=c['id'])
        parts.append('<li><a href="%s">%s</a>（%s，%s，%s）</li>' % (
            escape(u), escape(c['title']), escape(CHART_TYPES.get(c['chart_type'], '')),
            escape(MEASURES[p_measure(c.get('measure'))]['short']), escape(u)))
    parts.append('</ul>')
    for w in official_values()['warnings']:
        parts.append('<p>注意：%s</p>' % escape(w))
    return _page('Sトラ 目次', parts)


@s_trajectory_bp.route('/text/stats')
def text_stats():
    st = build_stats(p_text(request.args.get('src')) or 'all', request.args.get('year'))
    byid = {o['id']: o for o in st['orgs']}
    parts = ['<p>継続年数は，測定年度末の時点で，開始年度（%sに最初に行が現れた年度）から数えた年数．'
             '測定年度に活動のない団体（それより前に消えた団体）は数えない．</p>' % escape(st['src_label'])]
    sl = [r for r in st['per_year'] if r['year'] == st['year']]
    if sl:
        r = sl[0]
        parts.append('<h2>%d年度（%d団体）</h2>' % (r['year'], r['total']))
        parts.append(_table(['継続年数', '団体数'], [['%s年' % k, str(len(v))] for k, v in r['by_k'].items()], (1,)))
        lst = sorted((byid[i] for v in r['by_k'].values() for i in v), key=lambda o: (o['first'], o['name']))
        parts.append(_table(['継続年数', '団体', '区分', '開始年度', '活動年度'],
                            [['%d年' % (r['year'] - o['first'] + 1), o['name'], o['category'], str(o['first']),
                              o['years_text']] for o in lst], (0, 3)))
    parts.append('<h2>全年度通し（年度ごとの継続年数の内訳）</h2>')
    head = ['年度', '団体数'] + ['%d年' % k for k in range(1, st['max_k'] + 1)]
    rows = [[str(r['year']), str(r['total'])] + [str(len(r['by_k'].get(str(k), []))) for k in range(1, st['max_k'] + 1)]
            for r in st['per_year']]
    parts.append(_table(head, rows, tuple(range(1, len(head)))))
    return _page('Sトラ stats（%s，測定年度 %s）' % (st['src_label'], st['year'] or ''), parts)


@s_trajectory_bp.route('/text/matrix')
def text_matrix():
    try:
        y_from, y_to = _year_args()
    except ValueError:
        y_from = y_to = None
    m = build_matrix(request.args.get('measure') or DEFAULT_MEASURE, y_from, y_to)
    head = ['順位数', '団体', '区分'] + ['%d年度' % y for y in m['years']]
    rows = [[r['sort_order'], r['name'], r['category']] + [_num(r['values'][str(y)]) for y in m['years']]
            for r in m['rows']]
    rows.append(['', '合計', ''] + [_num(m['totals'][str(y)]) for y in m['years']])
    num = tuple(range(3, 3 + len(m['years'])))
    return _page('Sトラ %sの表（単位：%s）' % (m['measure_label'], m['unit']),
                 ['<p>行は団体（順位数の順），列は年度．空欄は公式データに値が無いことを表す．</p>', _table(head, rows, num)])


@s_trajectory_bp.route('/text/org/<int:oid>')
def text_org(oid):
    p = load_org(oid)
    if not p or not can_view(p['access_policy'], p['group_ids']):
        return _page('Sトラ 団体が見つかりません', ['<p>この団体は見つからないか，閲覧の範囲外です．</p>'])
    parts = [_table(['項目', '内容'], [['団体コード', p.get('code') or ''], ['団体名', p['name']],
                                        ['別名', '，'.join(alias_list(p))],
                                        ['区分', p.get('category') or ''], ['順位数', order_str(p['sort_order'])],
                                        ['備考', p.get('note') or ''], ['更新', fmt_datetime(p.get('updated_at'))]])]
    ys = org_detail(p)
    parts.append('<h2>年度ごとの値（公式データ集から）</h2>')
    parts.append(_table(['年度', '援助の合計（円）', '活動援助金（円）', '学生プロジェクト採択額（円）', 'STL支援金（円）', '人数'],
                        [[str(y['fiscal_year']), _num(y['total']), _num(y['aid']), _num(y['proj']), _num(y['stl']),
                          _num(y['members'])]
                         for y in ys], (1, 2, 3, 4, 5)))
    act = [[str(y['fiscal_year']), c['name'], c['activity'], str(c['members_raw'] or ''), _num(c['aid']), c['note']]
           for y in ys for c in y['clubs']]
    if act:
        parts.append('<h2>公認団体としての活動（%s）</h2>' % escape(OFFICIAL_CLUBS))
        parts.append(_table(['年度', '団体名', '活動内容', '人数', '活動援助金', '備考'], act, (4,)))
    pj = [[str(y['fiscal_year']), x['term'], x['name'], _num(x['members']), x['adviser'], _num(x['amount']), x['note']]
          for y in ys for x in y['proj_items']]
    if pj:
        parts.append('<h2>学生プロジェクト（%s）</h2>' % escape(OFFICIAL_PROJ))
        parts.append(_table(['年度', '学期', 'プロジェクト名', '人数', '顧問', '採択額', '備考'], pj, (3, 5)))
    st = [[str(y['fiscal_year']), s['frame'], s['project'], s['summary'], _num(s['members']), _num(s['amount']),
           '%s〜%s' % (s['start'], s['end']), s['note']] for y in ys for s in y['stl_items']]
    if st:
        parts.append('<h2>STL（%s）</h2>' % escape(OFFICIAL_STL))
        parts.append(_table(['年度', '応募枠', '事業名', '活動概要', '人数', '支援金額', '期間', '備考'], st, (4, 5)))
    parts.append('<h2>情報源（年度ごと，順位数の順）</h2>')
    cur_y = None
    for r in q("SELECT * FROM s_trajectory_sources WHERE org_id = %s ORDER BY fiscal_year, sort_order, id", (oid,)):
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
    return _page('Sトラ 団体：%s' % p['name'], parts)


@s_trajectory_bp.route('/text/chart/<int:cid>')
def text_chart(cid):
    c = load_chart(cid)
    if not c or not can_view(c['access_policy'], c['group_ids']):
        return _page('Sトラ 図が見つかりません', ['<p>この図は見つからないか，閲覧の範囲外です．</p>'])
    d = compute_chart(c)
    parts = ['<p>%s（%s，値は%s，単位：%s）</p>' % (escape(c.get('description') or ''), escape(d['type_label']),
                                                escape(d['measure_label']), escape(d['unit']))]
    if d['type'] == 'stream':
        head = ['順位数', '団体'] + ['%d年度' % y for y in d['years']]
        rows = [[s['sort_order'], s['name']] + [_num(v) for v in s['values']] for s in d['series']]
        parts.append(_table(head, rows, tuple(range(2, 2 + len(d['years'])))))
    else:
        names = {n['org_id']: n['name'] for n in d['nodes']}
        parts.append('<p>%d年度．親の幅は「自分の値」と「子の幅の合計」の大きい方．</p>' % d['year'])
        rows = [[n['sort_order'], '　' * n['depth'] + n['name'], names.get(n['parent'], ''),
                 _num(n['own']), _num(n['total'])] for n in d['nodes']]
        parts.append(_table(['順位数', '団体', '親', '値', '幅'], rows, (3, 4)))
    if d['hidden']:
        parts.append('<p>閲覧の範囲外の団体が %d 件あり，図から外しています．</p>' % d['hidden'])
    return _page('Sトラ 図：%s' % c['title'], parts)
