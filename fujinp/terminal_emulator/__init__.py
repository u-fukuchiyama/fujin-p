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

"""terminal_emulator：選んだグループに属する仮想の人の目で，サイトの画面を見て回る（admin 専用）

  guard.py   エミュレート中だけ働く差し替えと歯止め（DB・HTTP・メール）
  screen.py  サイトを内側でもう一度呼び出し，画面を中継する
  routes.py  認可，操作画面，条件の登録，はみ出しの引き戻し
"""

from flask import Blueprint

terminal_emulator_bp = Blueprint('terminal_emulator', __name__,
                                 url_prefix='/terminal_emulator',
                                 template_folder='templates')

from . import guard    # noqa: E402,F401  差し替えの取り付け（平常時は素通し）
from . import routes   # noqa: E402,F401
