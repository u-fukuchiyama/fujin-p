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
キターレオンライン審議のアーティスト窓口（2026-12-19）．
いまは同梱の連携申請審査（ext_engagement）の数と案件を描く．
ダッシュボードを持つアプリ（キターレ_管理運営のカード台帳など）が，
カード1枚分の絵やデータを受け取るための約束事に従う．
  ARTIST   : 名前・アイコン・説明
  pieces() : 描ける作品の一覧と引数の仕様
  paint(key, params, viewer) : カード1枚分（dict）
見てよいかは連携申請審査の権限で決める．
  Stats の数（月別・合計・年度別実績）は Stats ボタンと同じく can_view_index．
  案件の一覧は一覧画面と同じ見える範囲（visible_cases）．開けない案件にはリンクを付けない．
"""
import logging
from html import escape

from flask import session

from .engagement import routes as E

ARTIST = {
    'name': '連携申請審査',
    'icon': '🤝',
    'description': '承認の件数と金額（月別・年度別），審議の進み具合，案件の一覧',
}

BASE = '/ext_engagement/'
STATUS_OPTS = [('', 'すべて')] + [(k, v) for k, v in E.STATUS_LABELS.items()]


def _uid():
    try:
        return int(session.get('user_id') or 0)
    except (TypeError, ValueError):
        return 0


def _year_options():
    cur = E.get_current_fiscal_year()
    ys = {cur}
    try:
        import mysql.connector
        conn = mysql.connector.connect(**E.DatabaseConfig.default())
        try:
            cu = conn.cursor()
            cu.execute("SELECT DISTINCT fiscal_year FROM ext_engagement_cases WHERE fiscal_year IS NOT NULL")
            ys |= {int(r[0]) for r in cu.fetchall()}
            cu.close()
        finally:
            conn.close()
    except Exception as e:
        logging.warning('kitare_deliberation artapi years: %s', e)
    return [('', '今年度（そのつど）')] + [(y, '%d年度' % y) for y in sorted(ys, reverse=True)]


def _fy(params):
    try:
        y = int(str(params.get('fiscal_year') or '').strip())
        if 1990 <= y <= 2100:
            return y
    except (TypeError, ValueError):
        pass
    return E.get_current_fiscal_year()


def _limit(params, default=10):
    try:
        return max(1, min(100, int(params.get('limit') or default)))
    except (TypeError, ValueError):
        return default


def _now():
    return E.get_jst_now().strftime('%Y-%m-%d %H:%M')


def pieces():
    years = _year_options()
    fy = {'name': 'fiscal_year', 'label': '年度', 'type': 'select', 'options': years, 'default': ''}
    return [
        {'key': 'monthly', 'label': '月別承認件数・金額', 'span': 4,
         'description': 'Stats の月別の表（承認日の月で数える．金額は直接経費＋間接経費）', 'params': [fy]},
        {'key': 'approved_count', 'label': '承認件数', 'span': 1,
         'description': '年度の承認件数', 'params': [fy]},
        {'key': 'approved_amount', 'label': '承認金額合計', 'span': 2,
         'description': '年度の承認金額の合計（直接経費＋間接経費）', 'params': [fy]},
        {'key': 'progress', 'label': '審議の進み具合', 'span': 2,
         'description': '年度の案件の状態別の件数（見る人に見える案件だけ）', 'params': [fy]},
        {'key': 'reviewing', 'label': '審議中・下書きの案件', 'span': 2,
         'description': 'いま動いている案件と審議期限（見る人に見える案件だけ）',
         'params': [{'name': 'limit', 'label': '件数', 'type': 'number', 'default': 10}]},
        {'key': 'cases', 'label': '案件の一覧（連携記録）', 'span': 4,
         'description': '年度の案件を状態で絞って並べる（見る人に見える案件だけ）',
         'params': [fy, {'name': 'status', 'label': '状態', 'type': 'select', 'options': STATUS_OPTS,
                         'default': 'approved'},
                    {'name': 'limit', 'label': '件数', 'type': 'number', 'default': 20}]},
        {'key': 'history', 'label': '年度別の受入実績', 'span': 2,
         'description': 'T_06_04（受託・共同研究事業費の受入実績）を年度ごとに集計した表'},
        {'key': 'history_chart', 'label': '年度別の受入実績（棒グラフ）', 'span': 2,
         'description': 'T_06_04 の年度ごとの経費の合計を棒グラフで'},
    ]


def _denied():
    return {'type': 'denied', 'message': '連携申請審査の数を見る権限がありません'}


def _yen(v):
    return '{:,}'.format(int(v or 0))


def paint(key, params, viewer):
    params = params or {}
    uid = _uid()
    if not uid:
        return {'type': 'denied', 'message': '連携申請審査を見るにはログインが要ります'}

    if key in ('monthly', 'approved_count', 'approved_amount', 'history', 'history_chart'):
        if not E.can_view_index(uid):
            return _denied()
        fy = _fy(params)
        st = E.compute_stats(fy)
        link = BASE + '?tab=all&fiscal_year=%d' % fy
        if key == 'monthly':
            rows = []
            for m in st['monthly_series']:
                rows.append([m['month_label'], m['count'], m['cumulative_count'],
                             m['amount'] if m['amount'] else '', m['cumulative_amount']])
            s = st['summary']
            rows.append(['合計', s['total_approved'], '', s['total_amount'], ''])
            return {'type': 'table', 'title': '%d年度 月別承認件数・金額' % fy,
                    'columns': ['月', '承認件数', '累積件数', '当月金額（円）', '累積金額（円）'], 'rows': rows,
                    'link': link, 'link_label': '連携申請審査で開く', 'as_of': _now(),
                    'note': '承認日の月で数える．金額は直接経費＋間接経費．空欄は承認なしか金額なし'}
        if key == 'approved_count':
            return {'type': 'metric', 'title': '%d年度 承認件数' % fy, 'value': st['summary']['total_approved'],
                    'unit': '件', 'link': link, 'link_label': '開く', 'as_of': _now()}
        if key == 'approved_amount':
            return {'type': 'metric', 'title': '%d年度 承認金額合計' % fy,
                    'value': _yen(st['summary']['total_amount']), 'unit': '円',
                    'label': '直接経費＋間接経費の合計', 'link': link, 'link_label': '開く', 'as_of': _now()}
        hist = st['historical']
        if key == 'history':
            rows = [[str(h['year']), h['count'], h['total_direct'], h['total_indirect'], h['total_fee']] for h in hist]
            return {'type': 'table', 'title': '年度別の受入実績',
                    'columns': ['年度', '件数', '直接経費（円）', '間接経費（円）', '経費（円）'], 'rows': rows,
                    'link': BASE, 'link_label': '開く', 'as_of': _now(),
                    'note': 'T_06_04_受託共同研究事業費受入実績から集計'}
        return {'type': 'svg', 'title': '年度別の受入実績（経費）', 'svg': _bar_svg(hist),
                'link': BASE, 'link_label': '開く', 'as_of': _now(),
                'note': 'T_06_04 から集計．棒の上は件数と経費（万円）'}

    if key == 'progress':
        fy = _fy(params)
        sc = E.status_counts_for(uid, fy)
        rows = [[c['label'], c['count']] for c in sc['counts']]
        rows.append(['合計', sc['total']])
        return {'type': 'table', 'title': '%d年度 審議の進み具合' % fy, 'columns': ['状態', '件数'], 'rows': rows,
                'link': BASE + '?tab=all&fiscal_year=%d' % fy, 'link_label': '開く', 'as_of': _now(),
                'note': '見る人に見える案件だけを数える'}

    if key == 'reviewing':
        lim = _limit(params, 10)
        cs = [c for c in E.visible_cases(uid) if c.get('status') in ('reviewing', 'draft')]
        cs.sort(key=lambda c: (c.get('status') != 'reviewing', c.get('review_end') or '9999', c.get('id') or 0))
        items = []
        for c in cs[:lim]:
            sub = c.get('case_display_id') or ''
            if c.get('status') == 'reviewing' and c.get('review_end'):
                sub += ' · 審議期限 ' + c['review_end']
            items.append({'text': c.get('title') or '（題名なし）', 'badge': c.get('status_label') or '', 'sub': sub,
                          'url': ('/ext_engagement/case/%d' % c['id']) if c.get('can_open') else ''})
        return {'type': 'list', 'title': '審議中・下書きの案件', 'items': items,
                'link': BASE, 'link_label': '開く', 'as_of': _now(),
                'note': ('ほかに %d 件' % (len(cs) - lim)) if len(cs) > lim else ''}

    if key == 'cases':
        fy = _fy(params)
        status = params.get('status') if params.get('status') in E.STATUS_LABELS else ''
        lim = _limit(params, 20)
        cs = E.visible_cases(uid, fy, '', status)
        items = []
        for c in cs[:lim]:
            sub = ' · '.join(x for x in [c.get('case_display_id') or '', c.get('org_name') or '',
                                         ('承認日 ' + c['approved_date']) if c.get('approved_date') else ''] if x)
            items.append({'text': c.get('title') or '（題名なし）', 'sub': sub,
                          'badge': '%s・%s' % (c.get('type_label') or '', c.get('status_label') or ''),
                          'url': ('/ext_engagement/case/%d' % c['id']) if c.get('can_open') else ''})
        lab = E.STATUS_LABELS.get(status, 'すべて')
        return {'type': 'list', 'title': '%d年度 案件（%s）' % (fy, lab), 'items': items,
                'link': BASE + '?tab=all&fiscal_year=%d' % fy, 'link_label': '連携申請審査で開く', 'as_of': _now(),
                'note': '%d 件%s' % (len(cs), ('（先頭の %d 件）' % lim) if len(cs) > lim else '')}

    return {'type': 'denied', 'message': '連携申請審査にはこの作品（%s）がありません' % key}


def _bar_svg(hist):
    """年度ごとの経費の棒グラフ（サーバで描く SVG）"""
    if not hist:
        return '<svg viewBox="0 0 400 60" xmlns="http://www.w3.org/2000/svg"><text x="10" y="35" font-size="14" fill="#6b7280">データがありません</text></svg>'
    W, H, L, B, T = 760, 280, 16, 36, 34
    n = len(hist)
    mx = max(h['total_fee'] for h in hist) or 1
    step = (W - 2 * L) / n
    bw = min(56, step * 0.62)
    out = ['<svg viewBox="0 0 %d %d" xmlns="http://www.w3.org/2000/svg" font-family="sans-serif">' % (W, H),
           '<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="#cbd5e1"/>' % (L, H - B, W - L, H - B)]
    for i, h in enumerate(hist):
        x = L + step * i + (step - bw) / 2
        bh = (H - B - T) * h['total_fee'] / mx
        y = H - B - bh
        out.append('<rect x="%.1f" y="%.1f" width="%.1f" height="%.1f" rx="3" fill="#10b981"/>' % (x, y, bw, bh))
        out.append('<text x="%.1f" y="%.1f" font-size="11" text-anchor="middle" fill="#065f46">%s</text>'
                   % (x + bw / 2, y - 16, escape('%d件' % h['count'])))
        out.append('<text x="%.1f" y="%.1f" font-size="11" text-anchor="middle" fill="#374151">%s</text>'
                   % (x + bw / 2, y - 3, escape('{:,}'.format(round(h['total_fee'] / 10000)))))
        out.append('<text x="%.1f" y="%d" font-size="12" text-anchor="middle" fill="#374151">%s</text>'
                   % (x + bw / 2, H - B + 18, escape(str(h['year']))))
    out.append('</svg>')
    return ''.join(out)
