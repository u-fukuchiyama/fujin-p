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
slack_minutes - Slack チャンネル議事録取得アプリ

指定したSlackチャンネルのメッセージを取得・保存し，
議事録として閲覧できるようにするアプリケーション．

依存：
  - Slack_port（fujinp/slack_port）★v2.6．Slack とのやりとりはすべて Slack_port に頼む（Bot は FujinpBot）
  - 追加Slackスコープ：channels:read / channels:history /
                       groups:read / groups:history / users:read /
                       files:read（★v2.0 添付ファイル取得用）
  - サブモジュール mrkdwn.py（Slack mrkdwn → Markdown 復元）★v2.0

v2.0（2026-08-27）：完全アーカイブ化．全メッセージ上書き同期・スレッド返信・
リアクション・添付ファイル実体の保存，Markdown 復元，チャンネル閲覧画面（目録）．
v2.1（2026-08-27）：閲覧の開放．admin 以外には公開アーカイブの一覧だけを表示し，
チャンネルごとの公開範囲（slack_minutes_channels.visibility）で閲覧を制御する．
v2.2（2026-08-27）：公開範囲をマイノート／コレポと同じ5区分（非公開・ゲストにも・
構成員だけ・グループ・構成員＋グループ）にし，まいぐるのグループを指定できるようにした．
v2.4（2026-12-18）：ピンの読み出し口（pinapi.py）を足した．既存のルート・表は変えていない．
v2.5（2026-12-20）：情報を集める Bot を FujinpBot（config.py の SLACK_BOTS）にした．
v2.6（2026-12-20）：Slack とのやりとりを Slack_port に一元化した（登録して port.call・port.fetch_file を使う）．
"""
from flask import Blueprint

slack_minutes_bp = Blueprint(
    'slack_minutes',
    __name__,
    template_folder='templates',
    url_prefix='/slack_minutes'
)

from . import routes
from . import pinapi   # ★v2.4 ピンの読み出し口（読み取り専用）
from .routes import register_to_slack_port   # ★v2.6 Slack_port に名乗る
register_to_slack_port()
