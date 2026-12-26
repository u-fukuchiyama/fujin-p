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
kitare_gyomu_legacy.pinapi - ブリコルールアプリとしての読み出し口

キターレ_管理運営は，アプリの pinapi に BRICOLEUR（名乗り）と pins() があれば
「ブリコルールアプリ」として登録できる．pins() は (ピンの並び, 全部を見たか, メッセージ) を返す．

ピンの決まり（1回分＝1ピン）
  key        kitare_gyomu_legacy:<旧 id>
  title      開催日 会議名（議事次第）
  body_md    日時・場所・種別の行と議事次第．旧表の議事録欄は，業務会議の記録として
             使えるもの（注記のないもの）だけ足す
  source_ref このアプリの1回分の画面（相対 URL）
  source_at  旧表の更新日時
  pin_at     開催日時
"""
from flask import url_for

from .routes import q, ensure_table, TABLE

BRICOLEUR = {
    'name': 'キターレ業務会議レガシーデータ_2024～2026',
    'description': '旧アプリ schedule_management に置いていた業務会議22回分（2024-11-19〜2026-03-18）の議事次第を，1回分1ピンにする',
    'source_desc': 'kitare_gyomu_legacy_meetings（nishida サイト 2026-09-05 バックアップの表「グループ会議」グループ3から取り出したもの）',
}


def _dt(v):
    return v.strftime('%Y-%m-%d %H:%M') if v else ''


def pins():
    ensure_table()
    rows = q(f"SELECT * FROM {TABLE} ORDER BY held_at")
    out = []
    for m in rows:
        head = [f"- 日時：{_dt(m['held_at'])}" + (f"〜{m['ended_at'].strftime('%H:%M')}" if m['ended_at'] else ''),
                f"- 場所：{m['place'] or '（記録なし）'}",
                f"- 種別：{m['kind'] or '（記録なし）'}"]
        body = '\n'.join(head) + '\n\n## 議事次第\n\n' + (m['agenda_md'] or '（記録なし）').strip()
        if m['minutes_md'] and not m['note']:
            body += '\n\n## 議事録（旧アプリの欄）\n\n' + m['minutes_md'].strip()
        try:
            ref = url_for('kitare_gyomu_legacy.meeting', mid=m['id'])
        except Exception:
            ref = f"/kitare_gyomu_legacy/meeting/{m['id']}"
        out.append({'key': f"kitare_gyomu_legacy:{m['id']}",
                    'title': f"{m['held_at'].strftime('%Y-%m-%d')} {m['title']}（議事次第）",
                    'body_md': body, 'source_ref': ref,
                    'source_at': m['src_updated_at'], 'pin_at': m['held_at']})
    return out, True, f'レガシーの業務会議 {len(out)} 回分の議事次第を読みました'
