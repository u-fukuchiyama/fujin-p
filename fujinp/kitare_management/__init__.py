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
kitare_management - キターレ_管理運営
Blueprint 定義

北近畿地域連携機構（キターレ）の管理運営に関わるアプリと記録を一枚に集める
管理支援アプリ（試作版）．新しい業務機能を足すのではなく，
  ・ランチャ   … 業務会議・運営委員会・審議・事業と資金・レガシーに関わる
                 FUJIN-P アプリへの入口（カード）を区画に並べる
  ・ダッシュボード … 既存アプリの表（キターレオンライン審議・外部連携審査・
                 受託共同研究事業費受入実績）を読んで，いまの状況を数える
  ・会議台帳   … 業務会議・運営委員会の開催・議案・議事録・宿題
  ・レガシー台帳 … 古い文書類（Drive・文書アーカイブ・旧HPなど）の目録
をまとめる．他アプリの表は読むだけで，状態を変えない．

登録例（app.py の app factory 側．アプシャの起動情報から自動で登録される）:
    from fujinp.kitare_management import kitare_management_bp
    app.register_blueprint(kitare_management_bp, url_prefix='/kitare_management')
"""
from flask import Blueprint

kitare_management_bp = Blueprint(
    'kitare_management',
    __name__,
    template_folder='templates',
    url_prefix='/kitare_management',
)

from . import routes  # noqa: E402,F401
