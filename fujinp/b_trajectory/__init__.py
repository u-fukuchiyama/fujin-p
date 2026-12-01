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
Bトラ（b_trajectory）- Basic ビジネスの trajectory．予算内示書に忠実な台帳と，
その一段上の「まとめ」から，年度ごとの予算の流れを2次元表とサンキー図で見せる
"""
from flask import Blueprint

b_trajectory_bp = Blueprint(
    'b_trajectory',
    __name__,
    template_folder='templates',
    url_prefix='/b_trajectory'
)

from . import routes
