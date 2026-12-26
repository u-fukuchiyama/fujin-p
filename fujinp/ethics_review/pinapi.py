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
ethics_review.pinapi - ぎじー（agenda_minutes）のコレクターの口

学内公開ページ（/ethics_review/public）の「申請案件の受付状況」を，1案件＝1ピンで渡す．
読み取り専用で，ルートも表も持たない．ぎじーの「コレクターたち」で
「コレクターのアプリを登録する」から研究倫理審査を選ぶと使える．

渡すもの：受付番号・受付日・ステータス・最終日・最終状態（学内公開ページの表と同じ5項目）
渡さないもの：研究課題・申請者・担当委員長・担当委員・所見・やりとり
申請者へ未通知の最終判定は，学内公開ページと同じく「審査結果通知待ち」になる．
中身は routes.load_public_cases を通すので，学内公開ページと食い違うことはない．

ピンの決まり
  key        ethics_review:<受付番号>（状態が変わっても同じ．変わればぎじー側で版が増える）
  pin_at     最終日．まだ無ければ受付日．どちらも無ければ日付なし
  source_ref 学内公開ページの相対 URL．ホスト名を含めない
"""

COMMITTEE_NAME = '人を対象とする研究倫理審査委員会'

COLLECTOR = {
    'name': '研究倫理審査（学内公開）',
    'description': '研究倫理審査の学内公開の受付状況を，1案件1ピンにする（受付番号・受付日・ステータス・最終日・最終状態）',
    'source_desc': '研究倫理審査 学内公開（/ethics_review/public）',
}


def _public_url():
    try:
        from flask import url_for
        return url_for('ethics_review.public_view')
    except Exception:            # リクエストの外から呼ばれたとき
        return '/ethics_review/public'


def pins():
    """戻り値 (ピンの配列, 全部を見たか, メッセージ)．全年度の案件を読む"""
    from .routes import load_public_cases
    cases = load_public_cases()
    url = _public_url()
    out = []
    for c in cases:
        cid = c['case_display_id']
        body = '\n'.join([
            f'- 委員会：{COMMITTEE_NAME}',
            f'- 受付番号：{cid}',
            f"- 受付日：{c['received_date'] or '—'}",
            f"- ステータス：{c['status_label']}",
            f"- 最終日：{c['final_date'] or '—'}",
            f"- 最終状態：{c['final_label'] or '—'}",
        ])
        out.append({
            'key': f'ethics_review:{cid}',
            'title': f"研究倫理審査 {cid}：{c['status_label']}",
            'body_md': body,
            'source_ref': url,
            'source_at': None,
            'pin_at': c['final_date'] or c['received_date'] or None,
        })
    done = sum(1 for c in cases if c['is_final'])
    return out, True, f'研究倫理審査の学内公開 {len(out)} 件（終局 {done} 件）を読みました'
