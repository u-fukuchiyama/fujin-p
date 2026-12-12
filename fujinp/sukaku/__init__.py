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
# Source: https://github.com/nishida-toyoaki/fujin-p

"""
すうかく（sukaku）- 文書中の数字の確認

文書に出てくる数値・事実を1件ずつ根拠にあたって確かめるためのチェック表アプリ．
チェック表の生成と文書の改訂は Claude に任せ，すうかくはそのためのプロンプトを作り，
Claude の出力を取り込み，人の確認の記録を持ち回る．
  ① 文書を登録して点検リスト作成用プロンプトを作る
  ③ Claude が返したチェックリスト生成データを取り込む（item key で冪等に上書き）
  ⑤ 1件ずつ確認し，⑥ 改訂が要るところに印とメモを付ける
  ⑦ 改訂依頼プロンプトを作る
  ⑧ Claude が返した改訂版と改訂記録を取り込み，次の巡に進む
"""
from flask import Blueprint

sukaku_bp = Blueprint(
    'sukaku',
    __name__,
    template_folder='templates',
    url_prefix='/sukaku'
)

from . import routes
