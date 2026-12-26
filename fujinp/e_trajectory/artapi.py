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
Eトラのアーティスト窓口（2026-12-19）．
ダッシュボードを持つアプリ（キターレ_管理運営のカード台帳など）が，
カード1枚分の絵やデータを受け取るための約束事に従う．
  ARTIST   : 名前・アイコン・説明
  pieces() : 描ける作品の一覧と引数の仕様
  paint(key, params, viewer) : カード1枚分（dict）
見てよいかは Eトラ自身の公開範囲（can_view）で決める．
同じサイトの中から Python の関数として呼ばれる（同じリクエスト・同じログイン）．
"""
import logging

from . import routes as R

ARTIST = {
    'name': 'Eトラ',
    'icon': '🧭',
    'description': '事業のサンキー図，事業×年度の表，年度の合計，外部資金とりまとめ（埋め込みと入り口）',
}

_MEASURE_OPTS = [(k, v) for k, v in R.MEASURES.items()]


def _chart_options():
    try:
        return [(c['id'], '%s（%s）' % (c['title'], R.CHART_TYPES.get(c.get('chart_type'), '')))
                for c in R.load_charts()]
    except Exception as e:
        logging.warning('e_trajectory artapi charts: %s', e)
        return []


def pieces():
    charts = _chart_options()
    return [
        {'key': 'sankey', 'label': 'サンキー図', 'span': 4,
         'description': 'Eトラの図（年度の流れ・年度内の分岐）をそのまま埋め込む',
         'params': [
             {'name': 'chart_id', 'label': '図', 'type': 'select', 'options': charts,
              'default': charts[0][0] if charts else ''},
             {'name': 'height', 'label': '高さ（px）', 'type': 'number', 'default': 480},
         ]},
        {'key': 'matrix', 'label': '事業×年度の表', 'span': 4,
         'description': '行が事業，列が年度の表（単位：円）．最後の行は合計',
         'params': [
             {'name': 'measure', 'label': '値', 'type': 'select', 'options': _MEASURE_OPTS, 'default': 'expense'},
             {'name': 'year_from', 'label': '年度から', 'type': 'number', 'default': ''},
             {'name': 'year_to', 'label': '年度まで', 'type': 'number', 'default': ''},
             {'name': 'keyword', 'label': '絞り込み（語）', 'type': 'text', 'default': ''},
         ]},
        {'key': 'funds_entry', 'label': '外部資金とりまとめ（入り口）', 'span': 1,
         'description': 'Eトラの外部資金とりまとめタブ（表と層状のサンキー図）への入り口．設定は年度の範囲だけ（既定は %d〜%d 年度）'
                        % (R.FUNDS_DEFAULT_FROM, R.FUNDS_DEFAULT_TO),
         'params': [
             {'name': 'year_from', 'label': '初めの年度（空欄は限りなし）', 'type': 'number', 'default': R.FUNDS_DEFAULT_FROM},
             {'name': 'year_to', 'label': '終わりの年度（空欄は限りなし）', 'type': 'number', 'default': R.FUNDS_DEFAULT_TO},
         ]},
        {'key': 'funds', 'label': '外部資金とりまとめ', 'span': 4,
         'description': '初めの年度〜終わりの年度の外部資金（科研費・民間研究助成・受託研究・受託事業・共同研究・共同事業）を，年度ごとに ANNUAL REPORT に準じた形で埋め込む',
         'params': [
             {'name': 'year_from', 'label': '初めの年度（空欄は限りなし）', 'type': 'number', 'default': ''},
             {'name': 'year_to', 'label': '終わりの年度（空欄は限りなし）', 'type': 'number', 'default': ''},
             {'name': 'sankey', 'label': '層状のサンキー図', 'type': 'select',
              'options': [('1', '表の上に付ける'), ('0', '付けない')], 'default': '1'},
             {'name': 'height', 'label': '高さ（px）', 'type': 'number', 'default': 640},
         ]},
        {'key': 'total', 'label': '年度の合計', 'span': 1,
         'description': '見える事業の，ある年度の合計（空欄なら値のある最新の年度）',
         'params': [
             {'name': 'measure', 'label': '値', 'type': 'select', 'options': _MEASURE_OPTS, 'default': 'expense'},
             {'name': 'fiscal_year', 'label': '年度', 'type': 'number', 'default': ''},
             {'name': 'keyword', 'label': '絞り込み（語）', 'type': 'text', 'default': ''},
         ]},
    ]


def _year(v):
    try:
        y = int(str(v).strip())
    except (TypeError, ValueError):
        return None
    return y if R.YEAR_MIN <= y <= R.YEAR_MAX else None


def _num(v):
    return '' if v is None else int(v)


def _now():
    return R.fmt_datetime(R.get_jst_now())


def paint(key, params, viewer):
    params = params or {}
    if not R.current_user():
        return {'type': 'denied', 'message': 'Eトラを見るにはログインが要ります'}

    if key == 'sankey':
        try:
            cid = int(params.get('chart_id') or 0)
        except (TypeError, ValueError):
            cid = 0
        c = R.load_chart(cid) if cid else None
        if not c:
            return {'type': 'denied', 'title': 'サンキー図', 'message': '図が見つかりません（カードの引数で図を選んでください）'}
        if not R.can_view(c['access_policy'], c['group_ids']):
            return {'type': 'denied', 'title': c['title'], 'message': 'この図を見る権限がありません'}
        try:
            h = int(params.get('height') or 480)
        except (TypeError, ValueError):
            h = 480
        note = R.CHART_TYPES.get(c.get('chart_type'), '') + '．値は経費（円）'
        return {'type': 'iframe', 'title': c['title'],
                'url': '/e_trajectory/chart/%d?embed=1' % c['id'], 'height': h,
                'link': '/e_trajectory/chart/%d' % c['id'], 'link_label': 'Eトラで開く',
                'as_of': R.fmt_datetime(c.get('updated_at')), 'note': note}

    if key == 'funds_entry':
        # 入り口カード：範囲の件数を見せ，Eトラの外部資金とりまとめタブ（表と層状のサンキー図）へ案内する
        y0, y1 = _year(params.get('year_from')), _year(params.get('year_to'))
        if 'year_from' not in params and 'year_to' not in params:
            y0, y1 = R.FUNDS_DEFAULT_FROM, R.FUNDS_DEFAULT_TO
        try:
            d = R.build_funds(y0, y1)
        except Exception as e:
            logging.warning('e_trajectory artapi funds_entry: %s', e)
            return {'type': 'denied', 'title': '外部資金とりまとめ', 'message': '外部資金とりまとめを作れませんでした'}
        n = sum(len(b['rows']) for b in d['blocks'])
        qs = 'from=%s&to=%s&sankey=1' % ('' if d['from'] is None else d['from'], '' if d['to'] is None else d['to'])
        # Eトラ本体の外部資金とりまとめタブへ（範囲と層状のサンキー図つき）
        return {'type': 'metric', 'title': '💴 外部資金とりまとめ', 'value': '{:,}'.format(n), 'unit': '件',
                'label': '%s（%d 年度）の表と層状のサンキー図' % (R.funds_range_label(d), len(d['years'])),
                'link': '/e_trajectory/?tab=funds&' + qs, 'link_label': 'Eトラの外部資金とりまとめを開く', 'as_of': _now(),
                'note': '科研費・民間研究助成・受託研究・受託事業・共同研究・共同事業．元は Eトラの外部資金台帳（表示だけ）'}

    if key == 'funds':
        y0, y1 = _year(params.get('year_from')), _year(params.get('year_to'))
        try:
            h = int(params.get('height') or 640)
        except (TypeError, ValueError):
            h = 640
        try:
            d = R.build_funds(y0, y1)
        except Exception as e:
            logging.warning('e_trajectory artapi funds: %s', e)
            return {'type': 'denied', 'title': '外部資金とりまとめ', 'message': '外部資金とりまとめを作れませんでした'}
        n = sum(len(b['rows']) for b in d['blocks'])
        qs = 'from=%s&to=%s' % ('' if y0 is None else y0, '' if y1 is None else y1)
        if str(params.get('sankey', '1')) != '0':
            qs += '&sankey=1'
        return {'type': 'iframe', 'title': '外部資金とりまとめ（%s）' % R.funds_range_label(d),
                'url': '/e_trajectory/funds?%s&embed=1' % qs, 'height': h,
                'link': '/e_trajectory/funds?%s' % qs, 'link_label': 'Eトラで開く', 'as_of': _now(),
                'note': '%d 年度・%d 行（科研費は直接経費，ほかは受入額）' % (len(d['years']), n)}

    if key == 'matrix':
        y_from, y_to = _year(params.get('year_from')), _year(params.get('year_to'))
        m = R.build_matrix(params.get('measure') or 'expense', y_from, y_to,
                           (params.get('keyword') or '').strip())
        cols = ['事業'] + ['%d年度' % y for y in m['years']]
        rows = [[r['name']] + [_num(r['values'][str(y)]) for y in m['years']] for r in m['rows']]
        rows.append(['合計'] + [_num(m['totals'][str(y)]) for y in m['years']])
        return {'type': 'table', 'title': '%sの表（円）' % m['measure_label'], 'columns': cols, 'rows': rows,
                'link': '/e_trajectory/', 'link_label': 'Eトラで開く', 'as_of': _now(),
                'note': '見える事業 %d 件．空欄は値が未登録' % len(m['rows'])}

    if key == 'total':
        measure = params.get('measure') if params.get('measure') in R.MEASURES else 'expense'
        fy = _year(params.get('fiscal_year'))
        m = R.build_matrix(measure, None, None, (params.get('keyword') or '').strip())
        years = [y for y in m['years'] if any(r['values'][str(y)] is not None for r in m['rows'])]
        if fy is None:
            fy = years[-1] if years else None
        if fy is None or fy not in m['years']:
            return {'type': 'metric', 'value': '—', 'unit': '', 'title': '%sの合計' % m['measure_label'],
                    'label': '%s年度の値はまだありません' % (fy or ''), 'link': '/e_trajectory/', 'as_of': _now()}
        n = sum(1 for r in m['rows'] if r['values'][str(fy)] is not None)
        return {'type': 'metric', 'value': R._money(m['totals'][str(fy)]), 'unit': '円',
                'title': '%d年度の%s' % (fy, m['measure_label']),
                'label': '事業 %d 件の合計' % n, 'link': '/e_trajectory/', 'link_label': 'Eトラで開く',
                'as_of': _now()}

    return {'type': 'denied', 'message': 'Eトラにはこの作品（%s）がありません' % key}
