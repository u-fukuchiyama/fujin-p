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
kitare_gyomu_legacy - キターレ業務会議レガシーデータ_2024～2026

nishida サイトの旧アプリ trial_user/schedule_management（表「グループ会議」）に
置いていたキターレ業務会議の22回分（2024-11-19〜2026-03-18）の議事次第を，
2026-09-05 のバックアップから取り出して1つの表に収めたレガシーアプリ．

キターレ_管理運営の「ブリコルールアプリ」として働く（pinapi.py）．ピンナップに
1回分＝1ピンで積めば役目は終わりで，その後はレガシー区画に置いて読むだけにする．
"""
from flask import Blueprint

kitare_gyomu_legacy_bp = Blueprint(
    'kitare_gyomu_legacy',
    __name__,
    template_folder='templates',
    url_prefix='/kitare_gyomu_legacy',
)

from . import routes  # noqa: E402,F401
from . import pinapi  # noqa: E402,F401
