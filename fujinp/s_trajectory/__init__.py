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
Sトラ（s_trajectory）- 学生団体の軌跡を団体台帳に集め，公式データ集の公認団体概況・学生プロジェクト一覧・STL の値で
団体×年度の2次元表とサンキー図で見せる
"""
from flask import Blueprint

s_trajectory_bp = Blueprint(
    's_trajectory',
    __name__,
    template_folder='templates',
    url_prefix='/s_trajectory'
)

from . import routes
from . import ledgers  # noqa: E402,F401  3つの台帳（公認団体・学生プロジェクト・STL）2026-12-21
