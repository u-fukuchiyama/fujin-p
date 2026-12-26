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

"""app_analyzer（アプアナ）：アプリの画面とボタンの操作権限を，図と一覧で見せる（admin 専用）

材料は，Claude がアプリパッケージを読んで作った JSON（見取り図）．アプリのコードには手を入れない．

  prompt.py  Claude への依頼文（JSON の書式の正本）
  schema.py  JSON の点検と，いまのサイト（経路・ファイル）との突き合わせ
  groupscan.py  グループの逆引き（全アプリパッケージから，どのアプリがどのグループを参照しているかを拾う）
  routes.py  認可，画面，見取り図の登録・取り出し・削除，逆引きの保存
"""

from flask import Blueprint

app_analyzer_bp = Blueprint('app_analyzer', __name__,
                            url_prefix='/app_analyzer',
                            template_folder='templates')

from . import routes   # noqa: E402,F401
