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

"""
agenda_minutes - ぎじー
Blueprint 定義

大学内のすべての委員会の議事録を，委員会ごとの「帯」に開催日時の順に連ねて台帳にするアプリ．
キターレ_管理運営の会議台帳（帯）とブリコラージュ（ここではコレクター）を切り出して一般化し，
ふぁいんだ（finder）の議事録管理を置き換える．
  ・コレクターたち … いろいろなソース（Slack の委員会チャンネル，ふぁいんだ，レガシーのアプリ，
                     Claude が外で作った JSON）を読み，ピンにしてピンナップに冪等に積む
  ・ピンナップ     … 議事次第／議事録のソーステキストと由来の台帳．議事録台帳の根拠資料になる
  ・議事録台帳     … 委員会（帯）ごとに開催日時で整理した議事録．ここが正本．
                     各回は根拠のピンと多対多で結ばれる

登録例（app.py の app factory 側．アプシャの起動情報から自動で登録される）:
    from fujinp.agenda_minutes import agenda_minutes_bp
    app.register_blueprint(agenda_minutes_bp, url_prefix='/agenda_minutes')
"""
from flask import Blueprint

agenda_minutes_bp = Blueprint(
    'agenda_minutes',
    __name__,
    template_folder='templates',
    url_prefix='/agenda_minutes',
)

from . import routes  # noqa: E402,F401
