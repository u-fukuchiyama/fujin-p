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
stl_management - えすてぃマ
Blueprint 定義

STL（学生団体への助成）の管理運営を1か所にまとめるアプリ．
  ・団体台帳 … 採択された団体の応募枠・事業名・申請額・採択額（団体と名簿の正本は えすてぃマネ）
  ・経費     … 学生が請求（明細）を入力して提出し，事務局が確定する
  ・連絡     … 事務局と団体の通常連絡（えふえふ型）
  ・概況報告 … キターレへの概況報告を下書きから公開まで
  ・報告書   … えすてぃマネ（stl_manager）をカードではめ込む
キターレ_管理運営へは artapi.py（アーティスト）のカードではめ込む．
"""
from flask import Blueprint

stl_management_bp = Blueprint(
    'stl_management',
    __name__,
    template_folder='templates',
    url_prefix='/stl_management',
)

from . import routes  # noqa: E402,F401
