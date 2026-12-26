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
stl_management - アーティスト（キターレ_管理運営のカードに，STL の概況を1枚ずつ描いて渡す）

見せる相手はこのアプリの権限で決める：admin・事務局・概況の閲覧者．ほかの人には type='denied' を返す．
"""
from flask import url_for
from markupsafe import escape

from . import store as S

ARTIST = {'name': 'えすてぃマ', 'icon': '🎓', 'description': 'STL の概況・執行状況・概況報告'}


def pieces():
    fy = {'name': 'fy', 'label': '年度', 'type': 'select', 'default': '',
          'options': [('', '今年度')] + [(str(y), f'{y}年度') for y in S.fiscal_years()]}
    return [
        {'key': 'summary', 'label': 'STL の概況', 'description': '団体数・採択額・執行済額・執行率・報告書の提出', 'span': 2, 'params': [fy]},
        {'key': 'teams', 'label': '団体ごとの執行状況', 'description': '採択額・執行済額・残額・執行率・報告書の表', 'span': 4,
         'params': [fy]},
        {'key': 'brief', 'label': '最新の概況報告', 'description': '事務局が公開した最新の概況報告の本文', 'span': 4, 'params': [fy]},
        {'key': 'pending', 'label': '確認待ちの請求', 'description': '事務局の確認を待っている請求の件数', 'span': 1, 'params': [fy]},
    ]


def paint(key, params, viewer):
    if not S.manager_ready():
        return {'type': 'denied', 'message': 'えすてぃマネの表がこのサイトにありません'}
    S.ensure_schema()
    if S.role_of((viewer or {}).get('user_id')) is None:
        return {'type': 'denied', 'message': 'STL の概況を見る権限がありません（えすてぃマの「ビュー」で決めます）'}
    given = S.parse_int((params or {}).get('fy'))
    fy, as_of = given or S.current_fy(), S.s_dt(S.now_jst())
    if key == 'brief':
        b = S.latest_brief(given)
        if not b:
            return {'type': 'md', 'title': 'STL 概況報告', 'md': 'まだ公開された概況報告はありません．',
                    'link': url_for('stl_management.briefs')}
        return {'type': 'md', 'title': b['title'], 'md': b['body_md'] or '', 'as_of': f'{S.s_date(b["as_of"])} 現在',
                'link': url_for('stl_management.brief', bid=b['id'])}
    rows = [r for r in S.teams(fy) if r['award_id'] or r['active']]
    s = S.totals(rows)
    out = {'as_of': as_of, 'link': url_for('stl_management.index', fy=fy)}
    if key == 'pending':
        return dict(out, type='metric', title=f'STL 確認待ちの請求（{fy}年度）', value=s['n_submitted'], unit='件',
                    note=f'{s["submitted"]:,} 円')
    rep = S.reports_of(rows)
    if key == 'teams':
        return dict(out, type='table', title=f'STL 団体ごとの執行状況（{fy}年度）',
                    columns=['No', '団体', '状態', '採択額', '執行済額', '残額', '執行率', '報告書'],
                    rows=[[str(r['team_no'] or ''), r['name'], r['status_label'],
                           '—' if r['granted_yen'] is None else r['granted_yen'], r['approved'],
                           '—' if r['remain'] is None else r['remain'], '—' if r['rate'] is None else f'{r["rate"]}％',
                           '—' if rep is None else f'{rep[r["id"]]["n"]} 件'] for r in rows])
    if key == 'summary':
        run = [r for r in rows if r['running']]
        cells = [('活動中の団体', f'{s["n_running"]}', '団体'), ('採択額', f'{s["granted_yen"]:,}', '円'),
                 ('執行済額', f'{s["approved"]:,}', '円'), ('執行率', '—' if s['rate'] is None else f'{s["rate"]}', '％')]
        if rep is not None and fy == S.current_fy():
            cells.append((f'{S.now_jst().month}月の報告書', f'{sum(1 for r in run if rep[r["id"]]["this_month"])}/{len(run)}', '団体'))
        w = min(100, max(0, s['rate'] or 0))
        h = ''.join(f'<div style="min-width:104px"><div style="font-size:.78rem;color:#6b7280">{escape(a)}</div>'
                    f'<div style="font-size:1.3rem;font-weight:700;color:#0f5e59">{escape(b)}<small style="font-weight:400;'
                    f'font-size:.78rem;color:#6b7280"> {escape(u)}</small></div></div>' for a, b, u in cells)
        return dict(out, type='html', title=f'STL の概況（{fy}年度）',
                    html=f'<div style="display:flex;gap:10px 20px;flex-wrap:wrap">{h}</div><div style="height:8px;background:#e5e7eb;'
                         f'border-radius:4px;margin-top:10px;overflow:hidden"><div style="height:8px;width:{w}%;background:#0f766e">'
                         f'</div></div>')
    return {'type': 'denied', 'message': f'作品「{key}」はありません'}
