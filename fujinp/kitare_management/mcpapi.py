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

"""キターレ_管理運営：MCP の道具（オールの MCP 窓口から呼ばれる）

オール（all_portal）の MCP 窓口は，登録されたアプリの mcpapi.py を探し，MCP_TOOLS を道具の一覧に足して，
呼ばれたら mcp_call(name, args, uid) を呼ぶ．認証（OAuth）と記録はオールが受け持つ．
ここでは admin が画面で見られるもの（会議台帳・アクティビティ台帳とその日付・文書台帳・アプリ台帳・
ダッシュボードの部品・ピンナップ・ブリコルール）をすべて読めるようにする．道具はすべて読むだけ．
admin 以外の利用者には何も見せない（オールの窓口も admin だけを通す）．
"""

import datetime
import re

from flask import request

from .routes import q, held_label, fy_of, s_dt, s_date, doc_place, DOC_PLACES, PIN_STATUSES, BRIC_KINDS

APP_TITLE = 'キターレ_管理運営（北近畿地域連携機構）'
MAX_CHARS_DEFAULT = 20000
MAX_CHARS_LIMIT = 50000
SEARCH_LIMIT = 200
SNIPPET = 60
TERM_MAX = 100

# 帯の2種類：会議台帳とアクティビティ台帳（同じ形の別の表）
KINDS = {
    'meetings': {'label': '会議台帳', 'bands': 'kitare_mgmt_bands', 'rows': 'kitare_mgmt_minutes',
                 'page': '/kitare_management/meetings'},
    'activities': {'label': 'アクティビティ台帳', 'bands': 'kitare_mgmt_act_bands', 'rows': 'kitare_mgmt_act_entries',
                   'page': '/kitare_management/activities'},
}

MCP_INSTRUCTIONS = (
    'キターレ_管理運営（kitare_ で始まる道具）は，北近畿地域連携機構の管理運営の記録です．'
    '会議台帳（業務会議・運営委員会など）とアクティビティ台帳（市民講座などの活動）は，どちらも会議体・活動1つが「帯」で，'
    '記録は開催日時の順に並びます．kind に meetings か activities を指定し，kitare_list_bands で帯を確かめ，'
    'kitare_read_band で通し読み，kitare_get_entry で1件を読みます．話題で探すときは kitare_search を使います．'
    'アクティビティには「第XX回」の代表の印と日付の目次（kitare_list_activity_dates）があります．'
    '文書台帳・アプリ台帳は名称・URL・説明の目録です（kitare_list_documents，kitare_list_apps）．'
    'ダッシュボードの文章や部品は kitare_read_dashboard，コレクターが集めた生のソースは kitare_list_pins と kitare_read_pin で読めます．'
    '回答には，結果に含まれる url（キターレ_管理運営の画面へのリンク）を出典として添えてください．'
)


class ToolError(Exception):
    pass


def S(props=None, required=None):
    return {'type': 'object', 'properties': props or {}, 'required': required or [], 'additionalProperties': False}


PAGING = {
    'offset': {'type': 'integer', 'minimum': 0, 'description': '読み始める文字位置（既定 0）'},
    'max_chars': {'type': 'integer', 'minimum': 1, 'maximum': MAX_CHARS_LIMIT,
                  'description': f'返す最大文字数（既定 {MAX_CHARS_DEFAULT}）'},
}
KIND = {'kind': {'type': 'string', 'enum': list(KINDS), 'description': 'meetings（会議台帳）か activities（アクティビティ台帳）'}}
BAND = {'band_id': {'type': 'integer', 'description': '帯の id'},
        'band': {'type': 'string', 'description': '帯の名称（id の代わりに）'}}
RO = {'readOnlyHint': True}

MCP_TOOLS = [
    {'name': 'kitare_list_bands', 'title': 'キターレ：帯の一覧',
     'description': ('会議台帳（kind=meetings）またはアクティビティ台帳（kind=activities）の帯の id・名称・件数・最初と最後の年度を，'
                     '並び順（優先順位数）で返す．アクティビティには帯の説明も付く．'),
     'inputSchema': S(KIND, ['kind']), 'annotations': RO},
    {'name': 'kitare_read_band', 'title': 'キターレ：帯を通し読み',
     'description': ('帯の記録を開催日時の古い順につなげて返す．年度で範囲を絞れる．各件に id・開催日時・備考・原本 URL が付き，'
                     'アクティビティには第XX回と代表の印も付く．長いときは offset と max_chars で区切って読む．'),
     'inputSchema': S(dict(KIND, **BAND, fy_from={'type': 'integer'}, fy_to={'type': 'integer'}, **PAGING), ['kind']),
     'annotations': RO},
    {'name': 'kitare_get_entry', 'title': 'キターレ：記録1件を読む',
     'description': '会議台帳またはアクティビティ台帳の1件の帯・開催日時・年度・備考・原本 URL・本文を返す．',
     'inputSchema': S(dict(KIND, id={'type': 'integer'}, **PAGING), ['kind', 'id']), 'annotations': RO},
    {'name': 'kitare_search', 'title': 'キターレ：探す',
     'description': ('会議台帳・アクティビティ台帳の本文と備考，文書台帳・アプリ台帳の名称と説明を固定文字列で探す．'
                     '1行が1つのまとまりで，行の中は空白で区切る．mode が and_or（既定）なら行の中はどれか・行どうしは全部，'
                     'or_and ならその逆．kind で台帳を絞れる（documents・apps も可）．'),
     'inputSchema': S({'query': {'type': 'string'}, 'mode': {'type': 'string', 'enum': ['and_or', 'or_and']},
                       'kind': {'type': 'string', 'enum': list(KINDS) + ['documents', 'apps']},
                       'fiscal_year': {'type': 'integer', 'description': '台帳の記録の年度で絞る'}}, ['query']),
     'annotations': RO},
    {'name': 'kitare_list_activity_dates', 'title': 'キターレ：アクティビティの日付の目次',
     'description': 'アクティビティの帯に登録した日付（予定・実施日など）の日時・見出し・メモ・URL を返す．帯を省くと全部の帯．',
     'inputSchema': S(BAND), 'annotations': RO},
    {'name': 'kitare_list_documents', 'title': 'キターレ：文書台帳',
     'description': '文書台帳（北近畿地域連携機構に関わる文書の目録）の id・名称・URL・置き場・説明を並び順で返す．',
     'inputSchema': S(), 'annotations': RO},
    {'name': 'kitare_list_apps', 'title': 'キターレ：アプリ台帳',
     'description': 'アプリ台帳（管理運営に使うアプリの目録）の id・名称・URL・説明を並び順で返す．',
     'inputSchema': S(), 'annotations': RO},
    {'name': 'kitare_read_dashboard', 'title': 'キターレ：ダッシュボード',
     'description': 'ダッシュボードの区画・文章・カード（部品）の配置を，木の順に見出し・本文（MD）・部品の説明つきで返す．入口のカードも付く．',
     'inputSchema': S(PAGING), 'annotations': RO},
    {'name': 'kitare_list_bricoleurs', 'title': 'キターレ：コレクターの一覧',
     'description': 'ピンナップにソースを積むコレクターの id・キー・名前・種類・読むソース・ピンの件数・最後の実行を返す．',
     'inputSchema': S(), 'annotations': RO},
    {'name': 'kitare_list_pins', 'title': 'キターレ：ピンナップの一覧',
     'description': ('ピン（コレクターが集めたソーステキストと由来）の id・題名・日付・コレクター・出所・状態・版を返す（本文は含まない）．'
                     'limit と offset で区切る．'),
     'inputSchema': S({'bricoleur_id': {'type': 'integer'},
                       'status': {'type': 'string', 'enum': list(PIN_STATUSES)},
                       'fiscal_year': {'type': 'integer', 'description': 'ピンの日付の年度'},
                       'query': {'type': 'string', 'description': '題名・本文・出所・備考の語句'},
                       'limit': {'type': 'integer', 'minimum': 1, 'maximum': 500, 'description': '既定 200'},
                       'offset': {'type': 'integer', 'minimum': 0}}),
     'annotations': RO},
    {'name': 'kitare_read_pin', 'title': 'キターレ：ピンを読む',
     'description': 'ピン1件の題名・コレクター・キー・出所・日付・状態・備考・本文と，前の版の数を返す．',
     'inputSchema': S(dict({'id': {'type': 'integer'}}, **PAGING), ['id']), 'annotations': RO},
]


# ── 共通 ──

def link(path):
    return 'https://' + request.host + path


def full(u):
    u = (u or '').strip()
    return link(u) if u.startswith('/') else u


def as_int(v, name, required=False):
    if v in (None, ''):
        if required:
            raise ToolError(f'{name} を指定してください．')
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        raise ToolError(f'{name} は整数で指定してください．')


def like(w):
    return '%' + w.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'


def page(text, args, head=''):
    off = max(as_int(args.get('offset'), 'offset') or 0, 0)
    mx = min(max(as_int(args.get('max_chars'), 'max_chars') or MAX_CHARS_DEFAULT, 1), MAX_CHARS_LIMIT)
    part = text[off:off + mx]
    end = off + len(part)
    tail = (f'\n\n［全 {len(text)} 字のうち {off}〜{end} 字．続きは offset={end} で読めます］'
            if end < len(text) else f'\n\n［全 {len(text)} 字．ここで終わり］')
    return head + part + tail


def kind_of(args):
    k = args.get('kind')
    if k not in KINDS:
        raise ToolError('kind は meetings（会議台帳）か activities（アクティビティ台帳）です．')
    return k, KINDS[k]


def band_of(K, args, required=True):
    bid = as_int(args.get('band_id'), 'band_id')
    name = (args.get('band') or '').strip()
    b = None
    if bid:
        b = q(f"SELECT * FROM {K['bands']} WHERE id = %s", (bid,), one=True)
    elif name:
        b = (q(f"SELECT * FROM {K['bands']} WHERE name = %s", (name,), one=True)
             or q(f"SELECT * FROM {K['bands']} WHERE name LIKE %s ORDER BY priority, id", (like(name),), one=True))
    if required and not b:
        raise ToolError(f"{K['label']}の帯が見つかりません．kitare_list_bands で id か名称を確かめてください．")
    return b


def entry_block(k, K, r, bname):
    lines = [f"■ {bname}　{held_label(r['held_at'])}（{fy_of(r['held_at'])}年度）　id {r['id']}"]
    if k == 'activities':
        tag = []
        if r.get('round_no') is not None:
            tag.append('全体' if r['round_no'] == 0 else f"第{r['round_no']}回")
        if r.get('is_rep'):
            tag.append('この回の代表')
        if tag:
            lines.append('回: ' + '・'.join(tag))
    lines.append(f"url: {link(K['page'] + '?m=%d' % r['id'])}")
    if r.get('note'):
        lines.append(f"備考: {r['note']}")
    if r.get('source_url'):
        lines.append(f"原本: {full(r['source_url'])}")
    lines += ['', r.get('body_md') or '（本文なし）']
    return '\n'.join(lines)


def parse_query(text):
    groups = []
    for line in (text or '').splitlines():
        terms = [t[:TERM_MAX] for t in re.split(r'[\s\u3000]+', line.strip()) if t]
        if terms:
            groups.append(terms)
    return groups[:20]


def build_cond(groups, mode, cols):
    """cols の列のどれかに語を含む，という条件を AND-OR／OR-AND で組む"""
    inner, outer = (' OR ', ' AND ') if mode == 'and_or' else (' AND ', ' OR ')
    parts, params = [], []
    for terms in groups:
        conds = []
        for t in terms:
            conds.append('(' + ' OR '.join(f'{c} LIKE %s' for c in cols) + ')')
            params += [like(t)] * len(cols)
        parts.append('(' + inner.join(conds) + ')')
    return '(' + outer.join(parts) + ')', params


def snippet(body, terms):
    body = body or ''
    best = None
    for t in terms:
        i = body.find(t)
        if i >= 0 and (best is None or i < best[0]):
            best = (i, t)
    if best is None:
        return body[:SNIPPET * 2]
    i = best[0]
    s = max(i - SNIPPET, 0)
    return ('…' if s else '') + body[s:i + len(best[1]) + SNIPPET] + '…'


# ── 道具 ──

def t_list_bands(args):
    k, K = kind_of(args)
    about = ', b.about_md' if k == 'activities' else ''
    rows = q(f"SELECT b.id, b.name, b.priority{about}, COUNT(m.id) AS n, MIN(m.held_at) AS first_at, MAX(m.held_at) AS last_at "
             f"FROM {K['bands']} b LEFT JOIN {K['rows']} m ON m.band_id = b.id "
             f"GROUP BY b.id, b.name, b.priority{about} ORDER BY b.priority, b.id")
    out = []
    for r in rows:
        d = {'band_id': r['id'], 'name': r['name'], 'entries': r['n'],
             'first_year': fy_of(r['first_at']) if r['first_at'] else None,
             'last_year': fy_of(r['last_at']) if r['last_at'] else None,
             'url': link(K['page'] + '?b=%d&fy_from=&fy_to=' % r['id'])}
        if k == 'activities' and r.get('about_md'):
            d['about'] = r['about_md']
        out.append(d)
    return {'ledger': K['label'], 'bands': out}


def t_read_band(args):
    k, K = kind_of(args)
    b = band_of(K, args)
    f1, f2 = as_int(args.get('fy_from'), 'fy_from'), as_int(args.get('fy_to'), 'fy_to')
    where, params = ['band_id = %s'], [b['id']]
    if f1:
        where.append('held_at >= %s'); params.append(datetime.datetime(f1, 4, 1))
    if f2:
        where.append('held_at < %s'); params.append(datetime.datetime(f2 + 1, 4, 1))
    rows = q(f"SELECT * FROM {K['rows']} WHERE " + ' AND '.join(where) + " ORDER BY held_at, id", tuple(params))
    head = (f"{K['label']}：{b['name']}（{len(rows)} 件）\nurl: {link(K['page'] + '?b=%d&fy_from=&fy_to=' % b['id'])}\n"
            + (f"帯の説明:\n{b['about_md']}\n" if k == 'activities' and b.get('about_md') else '') + '\n')
    text = '\n\n────────\n\n'.join(entry_block(k, K, r, b['name']) for r in rows) or '（記録はありません）'
    return page(text, args, head)


def t_get_entry(args):
    k, K = kind_of(args)
    eid = as_int(args.get('id'), 'id', True)
    r = q(f"SELECT m.*, b.name AS bname FROM {K['rows']} m JOIN {K['bands']} b ON b.id = m.band_id WHERE m.id = %s",
          (eid,), one=True)
    if not r:
        raise ToolError(f"{K['label']}に id {eid} の記録はありません．")
    return page(entry_block(k, K, r, r['bname']), args)


def t_search(args):
    groups = parse_query(args.get('query') or '')
    if not groups:
        raise ToolError('query に探す語を書いてください．')
    mode = args.get('mode') if args.get('mode') in ('and_or', 'or_and') else 'and_or'
    only = args.get('kind')
    fy = as_int(args.get('fiscal_year'), 'fiscal_year')
    terms = [t for g in groups for t in g]
    out = {'query': groups, 'mode': mode, 'results': []}
    for k, K in KINDS.items():
        if only and only != k:
            continue
        cond, params = build_cond(groups, mode, ['m.body_md', 'm.note'])
        where = [cond]
        if fy:
            where.append('m.held_at >= %s AND m.held_at < %s')
            params += [datetime.datetime(fy, 4, 1), datetime.datetime(fy + 1, 4, 1)]
        for r in q(f"SELECT m.id, m.held_at, m.note, m.body_md, b.name AS bname FROM {K['rows']} m "
                   f"JOIN {K['bands']} b ON b.id = m.band_id WHERE {' AND '.join(where)} "
                   f"ORDER BY m.held_at DESC, m.id DESC LIMIT {SEARCH_LIMIT}", tuple(params)):
            out['results'].append({'ledger': K['label'], 'kind': k, 'id': r['id'], 'band': r['bname'],
                                   'held_at': held_label(r['held_at']), 'fiscal_year': fy_of(r['held_at']),
                                   'note': r['note'], 'snippet': snippet(r['body_md'], terms),
                                   'url': link(K['page'] + '?m=%d' % r['id'])})
    for k, table, label, pagepath in (('documents', 'kitare_mgmt_documents', '文書台帳', '/kitare_management/documents'),
                                      ('apps', 'kitare_mgmt_apps', 'アプリ台帳', '/kitare_management/apps')):
        if only and only != k:
            continue
        cond, params = build_cond(groups, mode, ['name', 'description', 'url'])
        for r in q(f"SELECT id, name, url, description FROM {table} WHERE {cond} ORDER BY priority, id LIMIT {SEARCH_LIMIT}",
                   tuple(params)):
            out['results'].append({'ledger': label, 'kind': k, 'id': r['id'], 'name': r['name'],
                                   'target_url': full(r['url']), 'description': r['description'],
                                   'url': link(pagepath)})
    out['total'] = len(out['results'])
    return out


def t_list_activity_dates(args):
    K = KINDS['activities']
    b = band_of(K, args, required=False)
    if (args.get('band_id') or args.get('band')) and not b:
        raise ToolError('アクティビティの帯が見つかりません．')
    where, params = ('WHERE d.band_id = %s', (b['id'],)) if b else ('', ())
    rows = q(f"SELECT d.*, b.name AS bname FROM kitare_mgmt_act_dates d JOIN kitare_mgmt_act_bands b ON b.id = d.band_id "
             f"{where} ORDER BY d.at, d.id", params)
    return {'dates': [{'band': r['bname'], 'band_id': r['band_id'], 'at': held_label(r['at']),
                       'fiscal_year': fy_of(r['at']), 'label': r['label'], 'memo': r['memo'] or None,
                       'url': full(r['url']) or None} for r in rows]}


def t_list_documents(args):
    rows = q("SELECT * FROM kitare_mgmt_documents ORDER BY priority, id")
    return {'ledger': '文書台帳', 'url': link('/kitare_management/documents'), 'documents': [
        {'id': r['id'], 'name': r['name'], 'url': full(r['url']) or None,
         'place': DOC_PLACES.get(doc_place(r['url']), ('',))[0], 'description': r['description']} for r in rows]}


def t_list_apps(args):
    rows = q("SELECT * FROM kitare_mgmt_apps ORDER BY priority, id")
    return {'ledger': 'アプリ台帳', 'url': link('/kitare_management/apps'), 'apps': [
        {'id': r['id'], 'name': r['name'], 'url': full(r['url']) or None, 'description': r['description']} for r in rows]}


def t_read_dashboard(args):
    items = q("SELECT * FROM kitare_mgmt_dash_items WHERE is_active = 1 ORDER BY priority, id")
    widgets = {w['id']: w for w in q("SELECT * FROM kitare_mgmt_widgets")}
    kids = {}
    for it in items:
        kids.setdefault(it['parent_id'], []).append(it)
    lines = [f"キターレ_管理運営のダッシュボード\nurl: {link('/kitare_management/')}", '']

    def walk(parent, depth, seen):
        for it in kids.get(parent, []):
            if it['id'] in seen:
                continue
            seen.add(it['id'])
            ind = '  ' * depth
            t = it['item_type']
            if t == 'text':
                lines.append(f"{ind}［文章］{it.get('title') or ''}")
                if it.get('body_md'):
                    lines.extend(ind + '  ' + ln for ln in it['body_md'].splitlines())
            elif t == 'widget' or it.get('widget_id'):
                w = widgets.get(it.get('widget_id')) or {}
                lines.append(f"{ind}［部品］{w.get('title') or w.get('name') or it.get('title') or ''}"
                             f"（{w.get('kind') or ''}）{('：' + w['description']) if w.get('description') else ''}")
                if w.get('body_md'):
                    lines.extend(ind + '  ' + ln for ln in w['body_md'].splitlines())
            else:
                lines.append(f"{ind}［区画］{it.get('title') or ''}")
            walk(it['id'], depth + 1, seen)
    walk(None, 0, set())
    walk(0, 0, set())
    secs = q("SELECT * FROM kitare_mgmt_sections WHERE is_active = 1 ORDER BY priority, id")
    cards = q("SELECT * FROM kitare_mgmt_cards WHERE is_active = 1 ORDER BY priority, id")
    if cards:
        lines += ['', '入口のカード:']
        titles = {s['section_key']: s['title'] for s in secs}
        for c in cards:
            dest = full(c['url']) if c['link_kind'] == 'url' else (c['endpoint'] or '')
            lines.append(f"- [{titles.get(c['section_key'], c['section_key'])}] {c['icon'] or ''}{c['label']}"
                         f"{('：' + c['description']) if c['description'] else ''}（{dest}）")
    return page('\n'.join(lines), args)


def t_list_bricoleurs(args):
    rows = q("SELECT b.*, (SELECT COUNT(*) FROM kitare_mgmt_pins p WHERE p.bricoleur_id = b.id AND p.status = 'active') "
             "AS n_active, (SELECT COUNT(*) FROM kitare_mgmt_pins p WHERE p.bricoleur_id = b.id AND p.status = 'missing') "
             "AS n_missing FROM kitare_mgmt_bricoleurs b ORDER BY b.priority, b.id")
    return {'bricoleurs': [
        {'bricoleur_id': r['id'], 'key': r['bkey'], 'name': r['name'], 'kind': BRIC_KINDS.get(r['kind'], r['kind']),
         'description': r['description'], 'source': r['source_desc'], 'active': bool(r['is_active']),
         'pins_active': r['n_active'], 'pins_missing': r['n_missing'], 'last_run_at': s_dt(r['last_run_at']) or None,
         'url': link('/kitare_management/pinup?b=%d' % r['id'])} for r in rows]}


def t_list_pins(args):
    where, params = [], []
    bid = as_int(args.get('bricoleur_id'), 'bricoleur_id')
    if bid:
        where.append('p.bricoleur_id = %s'); params.append(bid)
    if args.get('status') in PIN_STATUSES:
        where.append('p.status = %s'); params.append(args['status'])
    fy = as_int(args.get('fiscal_year'), 'fiscal_year')
    if fy:
        where.append('p.pin_at >= %s AND p.pin_at < %s')
        params += [datetime.datetime(fy, 4, 1), datetime.datetime(fy + 1, 4, 1)]
    w0 = (args.get('query') or '').strip()
    if w0:
        where.append('(p.title LIKE %s OR p.body_md LIKE %s OR p.source_ref LIKE %s OR p.note_md LIKE %s)')
        params += [like(w0)] * 4
    w = (' WHERE ' + ' AND '.join(where)) if where else ''
    limit = min(max(as_int(args.get('limit'), 'limit') or 200, 1), 500)
    off = max(as_int(args.get('offset'), 'offset') or 0, 0)
    total = q("SELECT COUNT(*) AS n FROM kitare_mgmt_pins p" + w, tuple(params), one=True)['n']
    rows = q("SELECT p.id, p.pin_key, p.title, p.source_ref, p.status, p.rev, p.pin_at, p.note_md, b.name AS bname, b.bkey "
             "FROM kitare_mgmt_pins p JOIN kitare_mgmt_bricoleurs b ON b.id = p.bricoleur_id" + w +
             f" ORDER BY p.pin_at IS NULL, p.pin_at, p.id LIMIT {limit} OFFSET {off}", tuple(params))
    return {'total': total, 'offset': off, 'shown': len(rows),
            'next_offset': off + len(rows) if off + len(rows) < total else None, 'pins': [
                {'id': r['id'], 'title': r['title'], 'date': s_date(r['pin_at']) or None, 'bricoleur': r['bname'],
                 'bricoleur_key': r['bkey'], 'key': r['pin_key'], 'source': full(r['source_ref']) or None,
                 'status': PIN_STATUSES.get(r['status'], r['status']), 'rev': r['rev'], 'note': r['note_md'] or None,
                 'url': link('/kitare_management/pinup/%d' % r['id'])} for r in rows]}


def t_read_pin(args):
    pid = as_int(args.get('id'), 'id', True)
    p = q("SELECT p.*, b.name AS bname, b.bkey FROM kitare_mgmt_pins p JOIN kitare_mgmt_bricoleurs b "
          "ON b.id = p.bricoleur_id WHERE p.id = %s", (pid,), one=True)
    if not p:
        raise ToolError(f'ピン id {pid} は見つかりません．')
    nrev = q("SELECT COUNT(*) AS n FROM kitare_mgmt_pin_revisions WHERE pin_id = %s", (pid,), one=True)['n']
    head = '\n'.join([
        f"■ ピン #{p['id']}　{p['title']}",
        f"url: {link('/kitare_management/pinup/%d' % pid)}",
        f"コレクター: {p['bname']}（{p['bkey']}）　キー: {p['pin_key']}",
        f"出所: {full(p['source_ref']) or '—'}",
        f"日付: {s_date(p['pin_at']) or '—'}　状態: {PIN_STATUSES.get(p['status'], p['status'])}　版: {p['rev']}（前の版 {nrev}）",
    ] + ([f"備考: {p['note_md']}"] if p['note_md'] else []) + ['', ''])
    return page(p['body_md'] or '（本文なし）', args, head)


HANDLERS = {'kitare_list_bands': t_list_bands, 'kitare_read_band': t_read_band, 'kitare_get_entry': t_get_entry,
            'kitare_search': t_search, 'kitare_list_activity_dates': t_list_activity_dates,
            'kitare_list_documents': t_list_documents, 'kitare_list_apps': t_list_apps,
            'kitare_read_dashboard': t_read_dashboard, 'kitare_list_bricoleurs': t_list_bricoleurs,
            'kitare_list_pins': t_list_pins, 'kitare_read_pin': t_read_pin}


def mcp_call(name, args, uid):
    """オールの MCP 窓口から呼ばれる．返り値は文字列か JSON にできる値．使えないときは PermissionError，
    引数の誤りなどは ValueError を投げる（オールがどちらも道具のエラーとして返す）"""
    r = q("SELECT category FROM users WHERE id = %s", (uid,), one=True)
    if not r or r['category'] != 'admin':
        raise PermissionError('キターレ_管理運営の道具は admin だけが使えます．')
    fn = HANDLERS.get(name)
    if not fn:
        raise ValueError(f'キターレ_管理運営に {name} という道具はありません．')
    try:
        return fn(args or {})
    except ToolError as e:
        raise ValueError(str(e))
