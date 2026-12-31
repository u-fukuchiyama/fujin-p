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

"""ぎじー：MCP の道具（オールの MCP 窓口から呼ばれる）

オール（all_portal）の MCP 窓口は，登録されたアプリの mcpapi.py を探し，MCP_TOOLS を道具の一覧に足して，
呼ばれたら mcp_call(name, args, uid) を呼ぶ．認証（OAuth）と記録はオールが受け持つ．
ここでは admin が画面で見られるもの（議事録台帳・委員会・ピンナップ・コレクター）をすべて読めるようにする．
admin 以外の利用者には何も見せない（オールの窓口も admin だけを通す）．道具はすべて読むだけ．
"""

import datetime

from flask import request

from .routes import (q, held_label, fy_of, s_dt, s_date, parse_query, build_search, snippet, _like,
                     PIN_STATUSES, COL_KINDS, _pin_where, SEARCH_LIMIT)

APP_TITLE = 'ぎじー（議事録台帳）'
MAX_CHARS_DEFAULT = 20000
MAX_CHARS_LIMIT = 50000

# オールのコネクタの一覧に「渡すもの」として出る
MCP_SUMMARY = '大学内の委員会の議事録の目録（委員会・回）と本文，その根拠資料（ピン）'

MCP_INSTRUCTIONS = (
    'ぎじー（giji_ で始まる道具）は，大学内の委員会の議事録台帳です．委員会1つが「帯」で，回は開催日時の順に並びます．'
    'まず giji_list_committees で委員会と回数を確かめ，どの回があるかは giji_list_minutes の目録で見て，委員会の経緯をたどるときは giji_read_minutes で通し読みし，'
    '話題で探すときは giji_search_minutes で探してから giji_get_minute で読んでください．'
    '各回は根拠のピン（議事次第・議事録のソーステキストと由来）に結びついています．ピンは giji_read_pin で読めます．'
    'ピンナップには，まだどの回の根拠にもなっていない生のソース（Slack のスレッドなど）も並んでいます（giji_list_pins）．'
    '回答には，結果に含まれる url（ぎじーの画面へのリンク）を出典として添えてください．'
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
BAND = {'committee_id': {'type': 'integer', 'description': '委員会（帯）の id'},
        'committee': {'type': 'string', 'description': '委員会の名称（id の代わりに）'}}
RO = {'readOnlyHint': True}

MCP_TOOLS = [
    {'name': 'giji_list_committees', 'title': 'ぎじー：委員会の一覧',
     'description': '委員会（帯）の id・名称・備考（設置年度・改名など）・回数・最初と最後の年度を，並び順（優先順位数）で返す．',
     'inputSchema': S(), 'annotations': RO},
    {'name': 'giji_list_minutes', 'title': 'ぎじー：議事録の目録',
     'description': ('議事録の回の目録（本文は含まない）を返す．回の id・委員会・開催日時・年度・備考・原本 URL・本文の字数・根拠のピンの数．'
                     '委員会と年度の範囲で絞れる．委員会を省くと全委員会を，委員会の並び順・開催日時の古い順に並べる．limit と offset で区切る．'),
     'inputSchema': S(dict(BAND, fy_from={'type': 'integer', 'description': 'この年度から'},
                           fy_to={'type': 'integer', 'description': 'この年度まで'},
                           limit={'type': 'integer', 'minimum': 1, 'maximum': 500, 'description': '既定 200'},
                           offset={'type': 'integer', 'minimum': 0})),
     'annotations': RO},
    {'name': 'giji_read_minutes', 'title': 'ぎじー：委員会の議事録を通し読み',
     'description': ('委員会の議事録を開催日時の古い順につなげて返す．年度で範囲を絞れる．各回に id・開催日時・備考・原本 URL・'
                     '根拠のピン id が付く．長いときは offset と max_chars で区切って読む．'),
     'inputSchema': S(dict(BAND, fy_from={'type': 'integer', 'description': 'この年度から'},
                           fy_to={'type': 'integer', 'description': 'この年度まで'}, **PAGING)),
     'annotations': RO},
    {'name': 'giji_get_minute', 'title': 'ぎじー：議事録1回を読む',
     'description': '議事録1回の委員会・開催日時・年度・備考・原本 URL・本文と，根拠のピンの一覧を返す．',
     'inputSchema': S(dict({'id': {'type': 'integer'}}, **PAGING), ['id']), 'annotations': RO},
    {'name': 'giji_search_minutes', 'title': 'ぎじー：議事録を探す',
     'description': ('議事録台帳の本文と備考を固定文字列で探す．1行が1つのまとまりで，行の中は空白で区切る．'
                     'mode が and_or（既定）なら行の中はどれか・行どうしは全部，or_and ならその逆．委員会と年度で絞れる．'
                     f'該当箇所の前後を付けて新しい順に最大{SEARCH_LIMIT}回を返す．'),
     'inputSchema': S(dict({'query': {'type': 'string'}, 'mode': {'type': 'string', 'enum': ['and_or', 'or_and']},
                            'fiscal_year': {'type': 'integer'}}, **BAND), ['query']),
     'annotations': RO},
    {'name': 'giji_list_collectors', 'title': 'ぎじー：コレクターの一覧',
     'description': 'ピンナップにソースを積むコレクターの id・キー・名前・種類・読むソース・ピンの件数・最後の実行を返す．',
     'inputSchema': S(), 'annotations': RO},
    {'name': 'giji_list_pins', 'title': 'ぎじー：ピンナップの一覧',
     'description': ('ピン（議事次第・議事録のソーステキストと由来）の id・題名・日付・コレクター・出所・状態・版・根拠にしている回の数を返す（本文は含まない）．'
                     'status は active（現役）／missing（見当たらない）／unlinked（まだ根拠になっていない）／linked（根拠になっている）／'
                     'changed（版が変わった）／noted（備考あり）／nodate（日付なし）．limit と offset で区切る．'),
     'inputSchema': S({'collector_id': {'type': 'integer'},
                       'status': {'type': 'string', 'enum': list(PIN_STATUSES) + ['unlinked', 'linked', 'changed', 'noted', 'nodate']},
                       'fiscal_year': {'type': 'integer', 'description': 'ピンの日付の年度'},
                       'query': {'type': 'string', 'description': '題名・本文・出所・備考の語句'},
                       'limit': {'type': 'integer', 'minimum': 1, 'maximum': 500, 'description': '既定 200'},
                       'offset': {'type': 'integer', 'minimum': 0}}),
     'annotations': RO},
    {'name': 'giji_read_pin', 'title': 'ぎじー：ピンを読む',
     'description': 'ピン1件の題名・コレクター・キー・出所・日付・状態・備考・本文と，そのピンを根拠にしている回，前の版の数を返す．',
     'inputSchema': S(dict({'id': {'type': 'integer'}}, **PAGING), ['id']), 'annotations': RO},
]


# ── 共通 ──

def link(path):
    return 'https://' + request.host + path


def as_int(v, name, required=False):
    if v in (None, ''):
        if required:
            raise ToolError(f'{name} を指定してください．')
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        raise ToolError(f'{name} は整数で指定してください．')


def page(text, args, head=''):
    off = max(as_int(args.get('offset'), 'offset') or 0, 0)
    mx = min(max(as_int(args.get('max_chars'), 'max_chars') or MAX_CHARS_DEFAULT, 1), MAX_CHARS_LIMIT)
    part = text[off:off + mx]
    end = off + len(part)
    tail = (f'\n\n［全 {len(text)} 字のうち {off}〜{end} 字．続きは offset={end} で読めます］'
            if end < len(text) else f'\n\n［全 {len(text)} 字．ここで終わり］')
    return head + part + tail


def band_of(args, required=True):
    bid = as_int(args.get('committee_id'), 'committee_id')
    name = (args.get('committee') or '').strip()
    if bid:
        b = q("SELECT * FROM agenda_minutes_bands WHERE id = %s", (bid,), one=True)
    elif name:
        b = q("SELECT * FROM agenda_minutes_bands WHERE name = %s", (name,), one=True)
        if not b:
            b = q("SELECT * FROM agenda_minutes_bands WHERE name LIKE %s ORDER BY priority, id", (_like(name),), one=True)
    else:
        b = None
    if required and not b:
        raise ToolError('委員会が見つかりません．giji_list_committees で id か名称を確かめてください．')
    return b


def evidence(minute_ids):
    out = {}
    ids = list(minute_ids)
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        ph = ','.join(['%s'] * len(chunk))
        for r in q(f"SELECT e.minute_id, p.id, p.title, p.status, p.source_ref, c.name AS cname "
                   f"FROM agenda_minutes_evidence e JOIN agenda_minutes_pins p ON p.id = e.pin_id "
                   f"JOIN agenda_minutes_collectors c ON c.id = p.collector_id WHERE e.minute_id IN ({ph}) "
                   f"ORDER BY p.pin_at, p.id", tuple(chunk)):
            out.setdefault(r['minute_id'], []).append(r)
    return out


def minute_block(m, bname, ev):
    lines = [f"■ {bname}　{held_label(m['held_at'])}（{fy_of(m['held_at'])}年度）　回 id {m['id']}",
             f"url: {link('/agenda_minutes/meetings?m=%d' % m['id'])}"]
    if m.get('note'):
        lines.append(f"備考: {m['note']}")
    if m.get('source_url'):
        u = m['source_url']
        lines.append(f"原本: {link(u) if u.startswith('/') else u}")
    if ev:
        lines.append('根拠のピン: ' + '，'.join(f"#{e['id']} {e['title'][:60]}" for e in ev))
    lines.append('')
    lines.append(m.get('body_md') or '（本文なし）')
    return '\n'.join(lines)


# ── 道具 ──

def t_list_committees(args):
    rows = q("SELECT b.id, b.name, b.note, b.priority, COUNT(m.id) AS n, MIN(m.held_at) AS first_at, "
             "MAX(m.held_at) AS last_at FROM agenda_minutes_bands b LEFT JOIN agenda_minutes_minutes m ON m.band_id = b.id "
             "GROUP BY b.id, b.name, b.note, b.priority ORDER BY b.priority, b.id")
    return {'app': APP_TITLE, 'committees': [
        {'committee_id': r['id'], 'name': r['name'], 'note': r['note'], 'minutes': r['n'],
         'first_year': fy_of(r['first_at']) if r['first_at'] else None,
         'last_year': fy_of(r['last_at']) if r['last_at'] else None,
         'url': link('/agenda_minutes/meetings?b=%d&fy_from=&fy_to=' % r['id'])} for r in rows]}


def year_range(args):
    """年度の範囲を (fy_from, fy_to, 条件の並び, 値の並び) にする"""
    f1, f2 = as_int(args.get('fy_from'), 'fy_from'), as_int(args.get('fy_to'), 'fy_to')
    for v in (f1, f2):
        if v is not None and not 1900 <= v <= 2999:
            raise ToolError('年度は西暦4桁で指定してください．')
    where, params = [], []
    if f1:
        where.append('m.held_at >= %s')
        params.append(datetime.datetime(f1, 4, 1))
    if f2:
        where.append('m.held_at < %s')
        params.append(datetime.datetime(f2 + 1, 4, 1))
    return f1, f2, where, params


def t_list_minutes(args):
    b = band_of(args, required=bool(args.get('committee_id') or args.get('committee')))
    f1, f2, where, params = year_range(args)
    if b:
        where.insert(0, 'm.band_id = %s')
        params.insert(0, b['id'])
    w = ' WHERE ' + ' AND '.join(where) if where else ''
    limit = min(max(as_int(args.get('limit'), 'limit') or 200, 1), 500)
    off = max(as_int(args.get('offset'), 'offset') or 0, 0)
    total = q(f"SELECT COUNT(*) AS n FROM agenda_minutes_minutes m{w}", tuple(params), one=True)['n']
    rows = q("SELECT m.id, m.held_at, m.note, m.source_url, CHAR_LENGTH(m.body_md) AS chars, b.name AS bname, "
             "(SELECT COUNT(*) FROM agenda_minutes_evidence e WHERE e.minute_id = m.id) AS n_ev "
             f"FROM agenda_minutes_minutes m JOIN agenda_minutes_bands b ON b.id = m.band_id{w} "
             f"ORDER BY b.priority, b.id, m.held_at, m.id LIMIT {limit} OFFSET {off}", tuple(params))
    return {'committee': b['name'] if b else '（全委員会）', 'fy_from': f1, 'fy_to': f2, 'total': total, 'offset': off,
            'shown': len(rows), 'next_offset': off + len(rows) if off + len(rows) < total else None, 'minutes': [
                {'id': r['id'], 'committee': r['bname'], 'held_at': held_label(r['held_at']),
                 'fiscal_year': fy_of(r['held_at']), 'note': r['note'] or None,
                 'source_url': (link(r['source_url']) if (r['source_url'] or '').startswith('/') else r['source_url']),
                 'chars': r['chars'] or 0, 'pins': r['n_ev'],
                 'url': link('/agenda_minutes/meetings?m=%d' % r['id'])} for r in rows]}


def t_read_minutes(args):
    b = band_of(args)
    f1, f2 = as_int(args.get('fy_from'), 'fy_from'), as_int(args.get('fy_to'), 'fy_to')
    where, params = ['band_id = %s'], [b['id']]
    if f1:
        where.append('held_at >= %s'); params.append(datetime.datetime(f1, 4, 1))
    if f2:
        where.append('held_at < %s'); params.append(datetime.datetime(f2 + 1, 4, 1))
    rows = q("SELECT * FROM agenda_minutes_minutes WHERE " + ' AND '.join(where) + " ORDER BY held_at, id", tuple(params))
    ev = evidence(r['id'] for r in rows)
    head = (f"{b['name']}の議事録（{len(rows)} 回{'，' + str(f1 or '') + '～' + str(f2 or '') + '年度' if (f1 or f2) else ''}）\n"
            f"url: {link('/agenda_minutes/meetings?b=%d&fy_from=&fy_to=' % b['id'])}\n"
            + (f"委員会の備考: {b['note']}\n" if b.get('note') else '') + '\n')
    text = '\n\n────────\n\n'.join(minute_block(r, b['name'], ev.get(r['id'], [])) for r in rows) or '（回はありません）'
    return page(text, args, head)


def t_get_minute(args):
    mid = as_int(args.get('id'), 'id', True)
    r = q("SELECT m.*, b.name AS bname FROM agenda_minutes_minutes m JOIN agenda_minutes_bands b ON b.id = m.band_id "
          "WHERE m.id = %s", (mid,), one=True)
    if not r:
        raise ToolError(f'回 id {mid} は見つかりません．')
    ev = evidence([mid]).get(mid, [])
    text = minute_block(r, r['bname'], ev)
    if ev:
        text += '\n\n根拠のピンの詳細:\n' + '\n'.join(
            f"- #{e['id']} {e['title']}（{e['cname']}{'・見当たらない' if e['status'] == 'missing' else ''}）"
            f" 出所: {e['source_ref'] or '—'}" for e in ev)
    return page(text, args)


def t_search_minutes(args):
    groups = parse_query(args.get('query') or '')
    if not groups:
        raise ToolError('query に探す語を書いてください．')
    mode = args.get('mode') if args.get('mode') in ('and_or', 'or_and') else 'and_or'
    cond, cparams = build_search(groups, mode)
    where, params = [cond], list(cparams)
    b = band_of(args, required=False)
    if (args.get('committee_id') or args.get('committee')) and not b:
        raise ToolError('委員会が見つかりません．')
    if b:
        where.append('m.band_id = %s'); params.append(b['id'])
    fy = as_int(args.get('fiscal_year'), 'fiscal_year')
    if fy:
        where.append('m.held_at >= %s AND m.held_at < %s')
        params += [datetime.datetime(fy, 4, 1), datetime.datetime(fy + 1, 4, 1)]
    w = ' WHERE ' + ' AND '.join(where)
    total = q(f"SELECT COUNT(*) AS n FROM agenda_minutes_minutes m{w}", tuple(params), one=True)['n']
    terms = [t for g in groups for t in g]
    rows = q(f"SELECT m.id, m.held_at, m.note, m.body_md, b.name AS bname FROM agenda_minutes_minutes m "
             f"JOIN agenda_minutes_bands b ON b.id = m.band_id{w} ORDER BY m.held_at DESC, m.id DESC LIMIT {SEARCH_LIMIT}",
             tuple(params))
    return {'query': groups, 'mode': mode, 'total': total, 'shown': len(rows), 'results': [
        {'id': r['id'], 'committee': r['bname'], 'held_at': held_label(r['held_at']), 'fiscal_year': fy_of(r['held_at']),
         'note': r['note'], 'snippet': snippet(r['body_md'] or '', terms),
         'url': link('/agenda_minutes/meetings?m=%d' % r['id'])} for r in rows]}


def t_list_collectors(args):
    rows = q("SELECT c.*, (SELECT COUNT(*) FROM agenda_minutes_pins p WHERE p.collector_id = c.id AND p.status = 'active') "
             "AS n_active, (SELECT COUNT(*) FROM agenda_minutes_pins p WHERE p.collector_id = c.id AND p.status = 'missing') "
             "AS n_missing FROM agenda_minutes_collectors c ORDER BY c.priority, c.id")
    return {'collectors': [
        {'collector_id': r['id'], 'key': r['ckey'], 'name': r['name'], 'kind': COL_KINDS.get(r['kind'], r['kind']),
         'description': r['description'], 'source': r['source_desc'], 'active': bool(r['is_active']),
         'pins_active': r['n_active'], 'pins_missing': r['n_missing'], 'last_run_at': s_dt(r['last_run_at']) or None,
         'url': link('/agenda_minutes/pinup?c=%d' % r['id'])} for r in rows]}


def t_list_pins(args):
    cid = as_int(args.get('collector_id'), 'collector_id')
    st = args.get('status') or ''
    fy = as_int(args.get('fiscal_year'), 'fiscal_year')
    w, params = _pin_where(cid, st, (args.get('query') or '').strip(), fy)
    limit = min(max(as_int(args.get('limit'), 'limit') or 200, 1), 500)
    off = max(as_int(args.get('offset'), 'offset') or 0, 0)
    total = q("SELECT COUNT(*) AS n FROM agenda_minutes_pins p" + w, tuple(params), one=True)['n']
    rows = q("SELECT p.id, p.pin_key, p.title, p.source_ref, p.status, p.rev, p.pin_at, p.note_md, c.name AS cname, c.ckey, "
             "(SELECT COUNT(*) FROM agenda_minutes_evidence e WHERE e.pin_id = p.id) AS n_ev "
             "FROM agenda_minutes_pins p JOIN agenda_minutes_collectors c ON c.id = p.collector_id" + w +
             f" ORDER BY p.pin_at IS NULL, p.pin_at, p.id LIMIT {limit} OFFSET {off}", tuple(params))
    return {'total': total, 'offset': off, 'shown': len(rows),
            'next_offset': off + len(rows) if off + len(rows) < total else None, 'pins': [
                {'id': r['id'], 'title': r['title'], 'date': s_date(r['pin_at']) or None, 'collector': r['cname'],
                 'collector_key': r['ckey'], 'key': r['pin_key'], 'source': r['source_ref'],
                 'status': PIN_STATUSES.get(r['status'], r['status']), 'rev': r['rev'], 'evidence_of': r['n_ev'],
                 'note': r['note_md'] or None, 'url': link('/agenda_minutes/pinup/%d' % r['id'])} for r in rows]}


def t_read_pin(args):
    pid = as_int(args.get('id'), 'id', True)
    p = q("SELECT p.*, c.name AS cname, c.ckey FROM agenda_minutes_pins p JOIN agenda_minutes_collectors c "
          "ON c.id = p.collector_id WHERE p.id = %s", (pid,), one=True)
    if not p:
        raise ToolError(f'ピン id {pid} は見つかりません．')
    uses = q("SELECT m.id, m.held_at, b.name FROM agenda_minutes_evidence e JOIN agenda_minutes_minutes m ON m.id = e.minute_id "
             "JOIN agenda_minutes_bands b ON b.id = m.band_id WHERE e.pin_id = %s ORDER BY m.held_at", (pid,))
    nrev = q("SELECT COUNT(*) AS n FROM agenda_minutes_pin_revisions WHERE pin_id = %s", (pid,), one=True)['n']
    src = p['source_ref'] or '—'
    head = '\n'.join([
        f"■ ピン #{p['id']}　{p['title']}",
        f"url: {link('/agenda_minutes/pinup/%d' % pid)}",
        f"コレクター: {p['cname']}（{p['ckey']}）　キー: {p['pin_key']}",
        f"出所: {link(src) if src.startswith('/') else src}",
        f"日付: {s_date(p['pin_at']) or '—'}　状態: {PIN_STATUSES.get(p['status'], p['status'])}　版: {p['rev']}（前の版 {nrev}）",
        '根拠にしている回: ' + ('，'.join(f"{u['name']} {held_label(u['held_at'])}（回 id {u['id']}）" for u in uses) or 'なし'),
    ] + ([f"備考: {p['note_md']}"] if p['note_md'] else []) + ['', ''])
    return page(p['body_md'] or '（本文なし）', args, head)


HANDLERS = {'giji_list_committees': t_list_committees, 'giji_list_minutes': t_list_minutes,
            'giji_read_minutes': t_read_minutes,
            'giji_get_minute': t_get_minute, 'giji_search_minutes': t_search_minutes,
            'giji_list_collectors': t_list_collectors, 'giji_list_pins': t_list_pins, 'giji_read_pin': t_read_pin}


def mcp_call(name, args, uid):
    """オールの MCP 窓口から呼ばれる．返り値は文字列か JSON にできる値．使えないときは PermissionError，
    引数の誤りなどは ValueError を投げる（オールがどちらも道具のエラーとして返す）"""
    r = q("SELECT category FROM users WHERE id = %s", (uid,), one=True)
    if not r or r['category'] != 'admin':
        raise PermissionError('ぎじーの道具は admin だけが使えます．')
    fn = HANDLERS.get(name)
    if not fn:
        raise ValueError(f'ぎじーに {name} という道具はありません．')
    try:
        return fn(args or {})
    except ToolError as e:
        raise ValueError(str(e))
