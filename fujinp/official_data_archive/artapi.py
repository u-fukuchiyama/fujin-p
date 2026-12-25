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
公式データ集のアーティスト窓口（2026-12-19）．
ダッシュボードを持つアプリ（キターレ_管理運営のカード台帳など）が，
カード1枚分の絵やデータを受け取るための約束事に従う．
  ARTIST   : 名前・アイコン・説明
  pieces() : 描ける作品の一覧と引数の仕様
  paint(key, params, viewer) : カード1枚分（dict）
グラフは Web文書「指標の動き」と同じサーバ側の関数（_svg_single・_svg_multi）で描く．
見てよいかは指標の画面と同じく can_view（regular 以上と admin）で決める．
"""
import logging

import mysql.connector
from flask import session

from . import routes as R

ARTIST = {
    'name': '公式データ集',
    'icon': '📊',
    'description': '単一指標・複合指標のグラフ，指標の表，指標の最新の値',
}

REPORT = '/official_data_archive/report/indicators'
MODE_OPTS = [('', '指標の設定どおり'), ('bar', '棒'), ('line', '折れ線')]


def _uid():
    try:
        return int(session.get('user_id') or 0)
    except (TypeError, ValueError):
        return 0


def _rows(sql, args=()):
    conn = mysql.connector.connect(**R.DatabaseConfig.default())
    try:
        cu = conn.cursor(dictionary=True)
        cu.execute(sql, args)
        r = cu.fetchall()
        cu.close()
        return r
    finally:
        conn.close()


def _indicator_options():
    try:
        return [(r['id'], r['name']) for r in _rows(
            "SELECT id, name FROM official_data_archive_indicator_views ORDER BY sort_order, name")]
    except Exception as e:
        logging.warning('official_data_archive artapi indicators: %s', e)
        return []


def _composite_options():
    try:
        return [(r['id'], r['name']) for r in _rows(
            "SELECT id, name FROM official_data_archive_composites ORDER BY sort_order, name")]
    except Exception as e:
        logging.warning('official_data_archive artapi composites: %s', e)
        return []


def pieces():
    ivs = _indicator_options()
    cps = _composite_options()
    iv = {'name': 'indicator_id', 'label': '単一指標', 'type': 'select', 'options': ivs,
          'default': ivs[0][0] if ivs else ''}
    return [
        {'key': 'indicator', 'label': '単一指標のグラフ', 'span': 2,
         'description': '単一指標を棒か折れ線で（Web文書「指標の動き」と同じ絵）',
         'params': [iv, {'name': 'mode', 'label': '描き方', 'type': 'select', 'options': MODE_OPTS, 'default': ''}]},
        {'key': 'composite', 'label': '複合指標のグラフ', 'span': 2,
         'description': '複合指標の折れ線の重ね合わせ（凡例つき）',
         'params': [{'name': 'composite_id', 'label': '複合指標', 'type': 'select', 'options': cps,
                     'default': cps[0][0] if cps else ''}]},
        {'key': 'table', 'label': '単一指標の表', 'span': 2,
         'description': '単一指標のクエリの結果を表で（新しい方から件数ぶん）',
         'params': [iv, {'name': 'limit', 'label': '行数', 'type': 'number', 'default': 10}]},
        {'key': 'latest', 'label': '指標の最新の値', 'span': 1,
         'description': '単一指標の最後の行の値（年度などの横軸の値を添える）',
         'params': [iv, {'name': 'unit', 'label': '単位', 'type': 'text', 'default': ''}]},
    ]


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _now():
    return R.get_jst_now().strftime('%Y-%m-%d %H:%M')


def _run_iv(iv):
    """指標ビューを実行して (columns, rows, truncated) を返す．検査で落ちれば ValueError"""
    query, err = R._validate_select(iv['query'])
    if err:
        raise ValueError(err)
    return R._run_indicator_query(query, R.INDICATOR_MAX_ROWS)


def _err(title, msg):
    return {'type': 'html', 'title': title,
            'html': '<p style="color:#991b1b;background:#fee2e2;border-radius:4px;padding:6px 10px;'
                    'font-size:.85rem;margin:0">⚠️ %s</p>' % R._h(msg),
            'link': REPORT, 'link_label': '指標の動きで開く'}


def paint(key, params, viewer):
    params = params or {}
    uid = _uid()
    if not uid:
        return {'type': 'denied', 'message': '公式データ集を見るにはログインが要ります'}
    if not R.can_view(uid):
        return {'type': 'denied', 'message': '公式データ集の指標を見る権限がありません'}

    if key in ('indicator', 'table', 'latest'):
        iv = R._get_indicator(_int(params.get('indicator_id')))
        if not iv:
            return {'type': 'denied', 'message': '単一指標が見つかりません（カードの引数で選んでください）'}
        link = REPORT + '#iv-%d' % iv['id']
        try:
            columns, rows, truncated = _run_iv(iv)
        except Exception as e:
            return _err(iv['name'], 'クエリ実行エラー：%s' % e)
        s = R._extract_series(columns, rows)

        if key == 'indicator':
            mode = params.get('mode') if params.get('mode') in ('bar', 'line') else \
                ('line' if (iv.get('chart_type') or 'bar') == 'line' else 'bar')
            svg = R._svg_single('', s, mode) if s else None
            if not svg:
                return _err(iv['name'], '数値列が見つからないためグラフ化できません')
            note = '%s ／ %s' % (s['xLabel'], s['yLabel'])
            if truncated:
                note += '．先頭 %d 行だけで描いています' % len(rows)
            return {'type': 'svg', 'title': iv['name'], 'svg': svg, 'link': link,
                    'link_label': '指標の動きで開く', 'as_of': _now(), 'note': note}

        if key == 'table':
            lim = max(1, min(200, _int(params.get('limit')) or 10))
            show = rows[-lim:][::-1]
            out = []
            for r in show:
                out.append([str(R._label(r.get(c))) if i == 0 else _cell(r.get(c)) for i, c in enumerate(columns)])
            return {'type': 'table', 'title': iv['name'], 'columns': [str(c) for c in columns], 'rows': out,
                    'link': link, 'link_label': '指標の動きで開く', 'as_of': _now(),
                    'note': '全 %d 行のうち新しい方から %d 行' % (len(rows), len(out))}

        # latest
        if not s:
            return _err(iv['name'], '数値列が見つかりません')
        last = None
        for lb, v in zip(s['labels'], s['values']):
            if v is not None:
                last = (lb, v)
        if last is None:
            return {'type': 'metric', 'title': iv['name'], 'value': '—', 'unit': '', 'link': link, 'as_of': _now()}
        v = last[1]
        val = '{:,}'.format(int(v)) if float(v).is_integer() else '{:,.2f}'.format(v)
        return {'type': 'metric', 'title': iv['name'], 'value': val,
                'unit': (params.get('unit') or '').strip(),
                'label': '%s %s の %s' % (s['xLabel'], last[0], s['yLabel']),
                'link': link, 'link_label': '開く', 'as_of': _now()}

    if key == 'composite':
        cid = _int(params.get('composite_id'))
        comp = _rows("SELECT id, name FROM official_data_archive_composites WHERE id = %s", (cid,)) if cid else []
        if not comp:
            return {'type': 'denied', 'message': '複合指標が見つかりません（カードの引数で選んでください）'}
        comp = comp[0]
        parts = _rows("""
            SELECT cc.color, cc.seq, v.id AS iv_id, v.name, v.query
            FROM official_data_archive_composite_components cc
            LEFT JOIN official_data_archive_indicator_views v ON cc.indicator_view_id = v.id
            WHERE cc.composite_id = %s ORDER BY cc.seq""", (cid,))
        series, errs = [], []
        for p in parts:
            nm = p['name'] or '（削除された単一指標）'
            if not p['iv_id']:
                errs.append('%s：構成する単一指標が削除されています' % nm)
                continue
            try:
                columns, rows, _t = _run_iv(p)
            except Exception as e:
                errs.append('%s：%s' % (nm, e))
                continue
            s = R._extract_series(columns, rows)
            if not s:
                errs.append('%s：数値列が見つかりません' % nm)
                continue
            series.append({'name': p['name'], 'color': p['color'], 'labels': s['labels'], 'values': s['values'],
                           'xLabel': s['xLabel'], 'yLabel': s['yLabel']})
        svg = R._svg_multi('', series) if series else None
        if not svg:
            return _err(comp['name'], '表示できる系列がありません' + ('（%s）' % '，'.join(errs) if errs else ''))
        return {'type': 'svg', 'title': comp['name'], 'svg': svg, 'link': REPORT + '#cp-%d' % comp['id'],
                'link_label': '指標の動きで開く', 'as_of': _now(),
                'note': ('⚠️ ' + '，'.join(errs)) if errs else '系列 %d 本' % len(series)}

    return {'type': 'denied', 'message': '公式データ集にはこの作品（%s）がありません' % key}


def _cell(v):
    v = R.safe_val(v)
    if isinstance(v, bool) or v is None:
        return '' if v is None else str(v)
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return int(v) if v.is_integer() else round(v, 2)
    return str(v)
