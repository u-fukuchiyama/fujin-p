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
e_trajectory.fundsapi - 外部資金台帳の更新口（2026-12-20 追加）

外部資金台帳（e_trajectory_funds）を公式テーブル（T_06_03・T_06_04）から取り込み直す処理を，
同じサイトの他のアプリから呼べるようにした口．中身は Eトラの「公式テーブルから取り込む」と同じ
（run_funds_import）で，このファイルを足しただけである．
いまの呼び手：キターレオンライン審議の事務局タブ（T_06_04 に転記した事務局員が，その場で台帳を更新する）．

  from fujinp.e_trajectory import fundsapi
  fundsapi.import_funds(dry_run=True)   → (report, dry_run)   点検だけ（台帳は変えない）
  fundsapi.import_funds(dry_run=False)  → (report, dry_run)   取り込む

report = {sources: [{table, rows, created, updated, unchanged, deleted: [整理番号…]}],
          created, updated, unchanged, deleted, linked, messages: [...]}
権限は呼び出し側で確かめること（この口は確かめない）．更新記録には呼んだ人の user_id が残る．
"""
from .routes import run_funds_import, _DryRun

SOURCES = ('T_06_03_競争的研究資金', 'T_06_04_受託共同研究事業費受入実績')


def import_funds(dry_run=True):
    try:
        return run_funds_import(bool(dry_run)), False
    except _DryRun as d:
        return d.report, True
