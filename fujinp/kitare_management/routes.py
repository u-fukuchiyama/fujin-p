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
kitare_management - ルート定義（試作版 v0.2）
キターレ_管理運営

台帳（どれも表の形で，編集者が直せる）
  アプリ台帳   … 名称・URL・説明．情報源（アプリ）はこのアプリの外にある
  文書台帳     … 名称・URL・説明．情報源（文書）はこのアプリの外にある（旧レガシー台帳）
  会議台帳     … 会議体ごとの「帯」に議事録（開催日時・原本 URL・本文 MD）を連ねる．ここが正本．
                 帯ごとに，閲覧できる／編集できるユーザグループ・カテゴリを決める
  アクティビティ台帳 … 会議台帳と同じ構造・同じ画面（帯に記録を連ねる）．表とコードは別に持つ
ブリコラージュ
  ブリコルールたち … ありあわせのリソースを読んでピンを作る係（組み込み／持ち込み）
  ピンナップ   … ピンの台帳．（ブリコルール，キー）で1つに決まり，本質の指紋で差分だけを積む（冪等）

権限とビュー
  admin（users.category='admin'）はつねに設定ビュー（全部が見え，全部を書き換えられる）．
  admin 以外は，admin がユーザグループ／カテゴリごとに決めたビュー（kitare_mgmt_views）
  で役割が決まる．役割は 編集者（editor）か 閲覧者（viewer）．
  複数のビューに当たる人は強いほう（編集者）になる．どれにも当たらない人は使えない．
  初期のビュー（表を作ったときに入れる．「初期ビューを入れる」でも足せる）
    編集者 : 北近畿地域連携機構_業務会議，キターレ_管理運営_編集者
    閲覧者 : 北近畿地域連携機構_運営委員会，北近畿地域連携機構_運営委員会_委員長
  admin はヘッダの下のボタンで各ビューの見え方を確かめられる（確認ビュー）．
  確認ビューでは書き込み（POST）を受け付けない．
  データの書き出し・取り込み，ビューの設定 : admin（設定ビュー）だけ

公開範囲（audience）
  members  … 閲覧者全員
  business … 編集者だけ（業務会議の記録・人事に関わる文書など）
  会議台帳では body='業務会議' の会議は business 扱いになる．

日時は DB に JST の DATETIME で持ち，バックエンドで文字列にしてから画面へ渡す．
並び順は優先順位数（小数点以下2桁，小さい順）．
他アプリの表（kitare_cases・ext_engagement_cases・T_06_04_…）は読むだけで，
無いサイトでは該当パネルに「読めません」と出す．
"""
import datetime
import hashlib
import json
import logging
import os
import re as _re
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse

from pytz import timezone
from flask import (
    render_template, request, session, redirect, url_for, abort, flash,
    Response, current_app, g, jsonify
)
import mysql.connector

from auth import redirect_to_dashboard
from db import DatabaseConfig
from decorators import login_required
from ..user_groups.utils import user_is_in_group

from . import kitare_management_bp as bp

JST = timezone('Asia/Tokyo')

# ────────────────────────────────────────────
# グループ
# ────────────────────────────────────────────
GROUP_BUSINESS  = '北近畿地域連携機構_業務会議'
GROUP_COMMITTEE = '北近畿地域連携機構_運営委員会'
GROUP_CHAIR     = '北近畿地域連携機構_運営委員会_委員長'
GROUP_EDITOR    = 'キターレ_管理運営_編集者'

BAND_KINDS       = {'group': 'ユーザグループ', 'category': 'カテゴリ'}
AUDIENCES        = {'members': '閲覧者全員', 'business': '編集者だけ'}
VIEW_ROLES       = {'editor': '編集者', 'viewer': '閲覧者'}
VIEW_KINDS       = {'group': 'ユーザグループ', 'category': 'カテゴリ'}
VIEW_AS_KEY      = 'kmgmt_view_as'   # admin が確認ビューで見ているビューの id（session）
ADMIN_READ_VIEW  = 'admin'           # 組み込みの「管理者向け表示」：全部見えて，編集の入口を出さない閲覧用

KITARE_STATUS_LABELS = {
    'channel_open': 'チャンネル開設', 'documents_uploading': '書類提出中',
    'submitted': '受理判断待ち', 'accepted_review': '審議中',
    'approved': '可決', 'rejected': '否決', 'not_accepted': '不受理',
    'withdrawn': '取り下げ', 'terminated': '打ち切り',
}
KITARE_ACTIVE = ('channel_open', 'documents_uploading', 'submitted', 'accepted_review')
EXT_STATUS_LABELS = {'draft': '下書き', 'reviewing': '審議中', 'approved': '承認',
                     'rejected': '不承認', 'withdrawn': '取り下げ'}
EXT_TYPE_LABELS = {'contract_research': '受託研究', 'contract_project': '受託事業',
                   'collaborative_research': '共同研究', 'collaborative_project': '共同事業'}
FUNDING_TABLE = 'T_06_04_受託共同研究事業費受入実績'

# ────────────────────────────────────────────
# 表（アプシャの tables[] と同じ DDL．取り込み漏れに備えて初回アクセスでも作る）
# ────────────────────────────────────────────
DDL = {
    'kitare_mgmt_sections': """
CREATE TABLE IF NOT EXISTS `kitare_mgmt_sections` (
  `id` int NOT NULL AUTO_INCREMENT,
  `section_key` varchar(64) COLLATE utf8mb4_unicode_ci NOT NULL,
  `title` varchar(128) COLLATE utf8mb4_unicode_ci NOT NULL,
  `color_from` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT '#2b4c7e',
  `color_to` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT '#1b3358',
  `priority` decimal(8,2) NOT NULL DEFAULT '100.00',
  `is_active` tinyint(1) NOT NULL DEFAULT '1',
  `updated_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_kmgmt_section_key` (`section_key`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    'kitare_mgmt_cards': """
CREATE TABLE IF NOT EXISTS `kitare_mgmt_cards` (
  `id` int NOT NULL AUTO_INCREMENT,
  `section_key` varchar(64) COLLATE utf8mb4_unicode_ci NOT NULL,
  `label` varchar(128) COLLATE utf8mb4_unicode_ci NOT NULL,
  `icon` varchar(16) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `description` varchar(500) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `link_kind` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'endpoint',
  `endpoint` varchar(128) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `params` varchar(500) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `url` text COLLATE utf8mb4_unicode_ci,
  `audience` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'members',
  `priority` decimal(8,2) NOT NULL DEFAULT '100.00',
  `is_active` tinyint(1) NOT NULL DEFAULT '1',
  `updated_by` int DEFAULT NULL,
  `created_at` datetime DEFAULT NULL,
  `updated_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_kmgmt_card_section` (`section_key`,`priority`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    'kitare_mgmt_widgets': """
CREATE TABLE IF NOT EXISTS `kitare_mgmt_widgets` (
  `id` int NOT NULL AUTO_INCREMENT,
  `name` varchar(128) COLLATE utf8mb4_unicode_ci NOT NULL,
  `kind` varchar(32) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'link',
  `title` varchar(200) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `icon` varchar(16) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `description` varchar(500) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `body_md` mediumtext COLLATE utf8mb4_unicode_ci,
  `config` text COLLATE utf8mb4_unicode_ci,
  `audience` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'members',
  `priority` decimal(8,2) NOT NULL DEFAULT '100.00',
  `is_active` tinyint(1) NOT NULL DEFAULT '1',
  `updated_by` int DEFAULT NULL,
  `created_at` datetime DEFAULT NULL,
  `updated_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_kmgmt_widget_name` (`name`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    'kitare_mgmt_dash_items': """
CREATE TABLE IF NOT EXISTS `kitare_mgmt_dash_items` (
  `id` int NOT NULL AUTO_INCREMENT,
  `parent_id` int DEFAULT NULL,
  `item_type` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'widget',
  `widget_id` int DEFAULT NULL,
  `title` varchar(200) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `body_md` mediumtext COLLATE utf8mb4_unicode_ci,
  `font_pt` decimal(5,1) DEFAULT NULL,
  `span` tinyint NOT NULL DEFAULT '1',
  `cols` tinyint NOT NULL DEFAULT '4',
  `direction` varchar(8) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'row',
  `align` varchar(10) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'start',
  `color_from` varchar(16) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `color_to` varchar(16) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `priority` decimal(8,2) NOT NULL DEFAULT '100.00',
  `is_active` tinyint(1) NOT NULL DEFAULT '1',
  `updated_by` int DEFAULT NULL,
  `created_at` datetime DEFAULT NULL,
  `updated_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_kmgmt_dash_parent` (`parent_id`,`priority`),
  KEY `idx_kmgmt_dash_widget` (`widget_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    'kitare_mgmt_settings': """
CREATE TABLE IF NOT EXISTS `kitare_mgmt_settings` (
  `skey` varchar(64) COLLATE utf8mb4_unicode_ci NOT NULL,
  `svalue` text COLLATE utf8mb4_unicode_ci,
  `updated_by` int DEFAULT NULL,
  `updated_at` datetime DEFAULT NULL,
  PRIMARY KEY (`skey`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    'kitare_mgmt_dash_history': """
CREATE TABLE IF NOT EXISTS `kitare_mgmt_dash_history` (
  `id` int NOT NULL AUTO_INCREMENT,
  `snap` mediumtext COLLATE utf8mb4_unicode_ci NOT NULL,
  `label` varchar(200) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `created_by` int DEFAULT NULL,
  `created_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    'kitare_mgmt_views': """
CREATE TABLE IF NOT EXISTS `kitare_mgmt_views` (
  `id` int NOT NULL AUTO_INCREMENT,
  `label` varchar(128) COLLATE utf8mb4_unicode_ci NOT NULL,
  `principal_kind` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'group',
  `principal_name` varchar(128) COLLATE utf8mb4_unicode_ci NOT NULL,
  `role` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'viewer',
  `priority` decimal(8,2) NOT NULL DEFAULT '100.00',
  `is_active` tinyint(1) NOT NULL DEFAULT '1',
  `updated_by` int DEFAULT NULL,
  `created_at` datetime DEFAULT NULL,
  `updated_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_kmgmt_view_principal` (`principal_kind`,`principal_name`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    'kitare_mgmt_apps': """
CREATE TABLE IF NOT EXISTS `kitare_mgmt_apps` (
  `id` int NOT NULL AUTO_INCREMENT,
  `name` varchar(255) COLLATE utf8mb4_unicode_ci NOT NULL,
  `url` text COLLATE utf8mb4_unicode_ci,
  `description` varchar(1000) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `priority` decimal(8,2) NOT NULL DEFAULT '100.00',
  `updated_by` int DEFAULT NULL,
  `created_at` datetime DEFAULT NULL,
  `updated_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    'kitare_mgmt_documents': """
CREATE TABLE IF NOT EXISTS `kitare_mgmt_documents` (
  `id` int NOT NULL AUTO_INCREMENT,
  `name` varchar(255) COLLATE utf8mb4_unicode_ci NOT NULL,
  `url` text COLLATE utf8mb4_unicode_ci,
  `description` varchar(1000) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `priority` decimal(8,2) NOT NULL DEFAULT '100.00',
  `updated_by` int DEFAULT NULL,
  `created_at` datetime DEFAULT NULL,
  `updated_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    'kitare_mgmt_bands': """
CREATE TABLE IF NOT EXISTS `kitare_mgmt_bands` (
  `id` int NOT NULL AUTO_INCREMENT,
  `name` varchar(200) COLLATE utf8mb4_unicode_ci NOT NULL,
  `priority` decimal(8,2) NOT NULL DEFAULT '100.00',
  `updated_by` int DEFAULT NULL,
  `created_at` datetime DEFAULT NULL,
  `updated_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_kmgmt_band_name` (`name`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    'kitare_mgmt_band_access': """
CREATE TABLE IF NOT EXISTS `kitare_mgmt_band_access` (
  `id` int NOT NULL AUTO_INCREMENT,
  `band_id` int NOT NULL,
  `principal_kind` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'group',
  `principal_name` varchar(128) COLLATE utf8mb4_unicode_ci NOT NULL,
  `can_edit` tinyint(1) NOT NULL DEFAULT '0',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_kmgmt_band_access` (`band_id`,`principal_kind`,`principal_name`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    'kitare_mgmt_minutes': """
CREATE TABLE IF NOT EXISTS `kitare_mgmt_minutes` (
  `id` int NOT NULL AUTO_INCREMENT,
  `band_id` int NOT NULL,
  `held_at` datetime NOT NULL,
  `source_url` text COLLATE utf8mb4_unicode_ci,
  `note` varchar(500) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `body_md` longtext COLLATE utf8mb4_unicode_ci,
  `updated_by` int DEFAULT NULL,
  `created_at` datetime DEFAULT NULL,
  `updated_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_kmgmt_minutes_band` (`band_id`,`held_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    'kitare_mgmt_act_bands': """
CREATE TABLE IF NOT EXISTS `kitare_mgmt_act_bands` (
  `id` int NOT NULL AUTO_INCREMENT,
  `name` varchar(200) COLLATE utf8mb4_unicode_ci NOT NULL,
  `priority` decimal(8,2) NOT NULL DEFAULT '100.00',
  `about_md` mediumtext COLLATE utf8mb4_unicode_ci,
  `updated_by` int DEFAULT NULL,
  `created_at` datetime DEFAULT NULL,
  `updated_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_kmgmt_actband_name` (`name`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    'kitare_mgmt_act_band_access': """
CREATE TABLE IF NOT EXISTS `kitare_mgmt_act_band_access` (
  `id` int NOT NULL AUTO_INCREMENT,
  `band_id` int NOT NULL,
  `principal_kind` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'group',
  `principal_name` varchar(128) COLLATE utf8mb4_unicode_ci NOT NULL,
  `can_edit` tinyint(1) NOT NULL DEFAULT '0',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_kmgmt_actband_access` (`band_id`,`principal_kind`,`principal_name`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    'kitare_mgmt_act_entries': """
CREATE TABLE IF NOT EXISTS `kitare_mgmt_act_entries` (
  `id` int NOT NULL AUTO_INCREMENT,
  `band_id` int NOT NULL,
  `held_at` datetime NOT NULL,
  `source_url` text COLLATE utf8mb4_unicode_ci,
  `note` varchar(500) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `body_md` longtext COLLATE utf8mb4_unicode_ci,
  `on_calendar` tinyint(1) NOT NULL DEFAULT '0',
  `round_no` int DEFAULT NULL COMMENT '第何回か（0＝全体．年度は held_at から決まる）',
  `is_rep` tinyint(1) NOT NULL DEFAULT '0' COMMENT 'その回の代表（1つの回に1件）',
  `updated_by` int DEFAULT NULL,
  `created_at` datetime DEFAULT NULL,
  `updated_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_kmgmt_actentries_band` (`band_id`,`held_at`),
  KEY `idx_kmgmt_actentries_round` (`band_id`,`round_no`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    'kitare_mgmt_act_dates': """
CREATE TABLE IF NOT EXISTS `kitare_mgmt_act_dates` (
  `id` int NOT NULL AUTO_INCREMENT,
  `band_id` int DEFAULT NULL,
  `at` datetime NOT NULL,
  `label` varchar(200) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `memo` text COLLATE utf8mb4_unicode_ci,
  `url` varchar(1000) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `updated_by` int DEFAULT NULL,
  `created_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_kmgmt_actdates_band` (`band_id`,`at`),
  KEY `idx_kmgmt_actdates_at` (`at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    'kitare_mgmt_bricoleurs': """
CREATE TABLE IF NOT EXISTS `kitare_mgmt_bricoleurs` (
  `id` int NOT NULL AUTO_INCREMENT,
  `bkey` varchar(64) COLLATE utf8mb4_unicode_ci NOT NULL,
  `name` varchar(128) COLLATE utf8mb4_unicode_ci NOT NULL,
  `kind` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'external',
  `description` varchar(500) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `source_desc` varchar(500) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `ignore_patterns` text COLLATE utf8mb4_unicode_ci,
  `priority` decimal(8,2) NOT NULL DEFAULT '100.00',
  `is_active` tinyint(1) NOT NULL DEFAULT '1',
  `last_run_at` datetime DEFAULT NULL,
  `created_at` datetime DEFAULT NULL,
  `updated_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_kmgmt_bric_key` (`bkey`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    'kitare_mgmt_bric_runs': """
CREATE TABLE IF NOT EXISTS `kitare_mgmt_bric_runs` (
  `id` int NOT NULL AUTO_INCREMENT,
  `bricoleur_id` int NOT NULL,
  `mode` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'run',
  `complete` tinyint(1) NOT NULL DEFAULT '0',
  `started_at` datetime DEFAULT NULL,
  `finished_at` datetime DEFAULT NULL,
  `n_new` int NOT NULL DEFAULT '0',
  `n_changed` int NOT NULL DEFAULT '0',
  `n_same` int NOT NULL DEFAULT '0',
  `n_missing` int NOT NULL DEFAULT '0',
  `n_back` int NOT NULL DEFAULT '0',
  `run_by` int DEFAULT NULL,
  `message` varchar(500) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_kmgmt_bric_runs` (`bricoleur_id`,`started_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    'kitare_mgmt_pins': """
CREATE TABLE IF NOT EXISTS `kitare_mgmt_pins` (
  `id` int NOT NULL AUTO_INCREMENT,
  `bricoleur_id` int NOT NULL,
  `pin_key` varchar(255) COLLATE utf8mb4_unicode_ci NOT NULL,
  `title` varchar(500) COLLATE utf8mb4_unicode_ci NOT NULL,
  `body_md` longtext COLLATE utf8mb4_unicode_ci,
  `source_ref` text COLLATE utf8mb4_unicode_ci,
  `source_at` datetime DEFAULT NULL,
  `pin_at` datetime DEFAULT NULL,
  `pin_at_manual` tinyint(1) NOT NULL DEFAULT '0',
  `note_md` text COLLATE utf8mb4_unicode_ci,
  `note_by` int DEFAULT NULL,
  `note_at` datetime DEFAULT NULL,
  `essence_hash` char(64) COLLATE utf8mb4_unicode_ci NOT NULL,
  `status` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'active',
  `rev` int NOT NULL DEFAULT '1',
  `first_run_id` int DEFAULT NULL,
  `last_run_id` int DEFAULT NULL,
  `created_at` datetime DEFAULT NULL,
  `changed_at` datetime DEFAULT NULL,
  `confirmed_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_kmgmt_pin_key` (`bricoleur_id`,`pin_key`),
  KEY `idx_kmgmt_pin_status` (`status`),
  KEY `idx_kmgmt_pin_at` (`pin_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    'kitare_mgmt_pin_revisions': """
CREATE TABLE IF NOT EXISTS `kitare_mgmt_pin_revisions` (
  `id` int NOT NULL AUTO_INCREMENT,
  `pin_id` int NOT NULL,
  `rev` int NOT NULL,
  `title` varchar(500) COLLATE utf8mb4_unicode_ci NOT NULL,
  `body_md` longtext COLLATE utf8mb4_unicode_ci,
  `source_ref` text COLLATE utf8mb4_unicode_ci,
  `source_at` datetime DEFAULT NULL,
  `essence_hash` char(64) COLLATE utf8mb4_unicode_ci NOT NULL,
  `recorded_at` datetime DEFAULT NULL,
  `run_id` int DEFAULT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_kmgmt_pin_rev` (`pin_id`,`rev`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
}
OWN_TABLES = list(DDL.keys())
# 後から足した列（古い表には ensure_schema が ALTER で足す．並びは DDL と同じ）
PIN_ADDED_COLUMNS = [
    ('pin_at', "`pin_at` datetime DEFAULT NULL AFTER `source_at`"),
    ('pin_at_manual', "`pin_at_manual` tinyint(1) NOT NULL DEFAULT '0' AFTER `pin_at`"),
    ('note_md', "`note_md` text COLLATE utf8mb4_unicode_ci AFTER `pin_at_manual`"),
    ('note_by', "`note_by` int DEFAULT NULL AFTER `note_md`"),
    ('note_at', "`note_at` datetime DEFAULT NULL AFTER `note_by`"),
]

# 初期のビュー（表を作ったとき，および「初期ビューを入れる」で足す．既にある組は足さない）
SEED_VIEWS = [
    # label, kind, name, role, priority
    ('業務会議', 'group', GROUP_BUSINESS, 'editor', 10),
    ('管理運営_編集者', 'group', GROUP_EDITOR, 'editor', 20),
    ('運営委員会_委員長', 'group', GROUP_CHAIR, 'viewer', 30),
    ('運営委員会', 'group', GROUP_COMMITTEE, 'viewer', 40),
]

# 初期の区画とカード（「初期カードを入れる」で足す．既にあるキー・ラベルは足さない）
SEED_SECTIONS = [
    ('meetings', '会議と議事', '#2b4c7e', '#1b3358', 10),
    ('review',   '審議と審査', '#7c3aed', '#5b21b6', 20),
    ('funds',    '事業と資金', '#0f766e', '#115e59', 30),
    ('records',  '記録とレガシー', '#92400e', '#78350f', 40),
    ('outside',  '外とのつながり', '#475569', '#334155', 50),
]
SEED_CARDS = [
    # section, label, icon, description, kind, endpoint, params, url, audience, priority
    ('meetings', '会議台帳', '🗓', '業務会議・運営委員会の開催，議案，議事録，宿題', 'endpoint',
     'kitare_management.meetings', '', '', 'members', 10),
    ('meetings', '運営委員会の議事録（ふぁいんだ）', '🔎', '2020年度以降の議事録を年度・語句で探す', 'endpoint',
     'finder.index', 'c=北近畿地域連携機構運営委員会', '', 'members', 20),
    ('meetings', 'すらくみ（Slack議事録）', '💬', 'Slackで行った打合せを議事録として残す', 'endpoint',
     'slack_minutes.index', '', '', 'business', 30),
    ('meetings', 'あわみ', '🗳', '対面のミーティングで意見を集める', 'endpoint',
     'our_meeting.index', '', '', 'members', 40),
    ('review', 'キターレオンライン審議', '🏞️', '申請の受理判断・運営委員会の審議・議決', 'endpoint',
     'kitare_deliberation.index', '', '', 'members', 10),
    ('review', '外部連携審査', '🤝', '受託／共同・研究／事業の申請審査', 'endpoint',
     'ext_engagement.index', '', '', 'members', 20),
    ('review', 'えすてぃマネ（STL）', '🎓', '学生団体の申請・報告・精算', 'endpoint',
     'stl.index', '', '', 'members', 30),
    ('funds', 'Eトラ', '🌊', '外部との連携事業の年度ごとの推移', 'endpoint',
     'e_trajectory.index', '', '', 'members', 10),
    ('funds', 'Sトラ', '🌱', '公認学生団体・学生プロジェクト・STLの推移', 'endpoint',
     's_trajectory.index', '', '', 'members', 20),
    ('funds', 'Bトラ', '📊', '予算内示で見る大学の事業の流れ', 'endpoint',
     'b_trajectory.index', '', '', 'members', 30),
    ('funds', '公式データ集', '📚', '受託共同研究事業費受入実績などの公式テーブル', 'endpoint',
     'official_data_archive.index', '', '', 'members', 40),
    ('funds', '事業全貌', '🧭', '中期計画・年度計画と業務実績報告', 'endpoint',
     'mid_term_progress.index', '', '', 'members', 50),
    ('records', '文書台帳', '🗃', '文書類の目録（このアプリ）', 'endpoint',
     'kitare_management.documents', '', '', 'members', 10),
    ('records', '文書アーカイブ', '🏛', '年報・報告書などの公開文書', 'endpoint',
     'document_archive.dashboard', '', '', 'members', 20),
    ('records', 'コレポ', '📝', '年報などの共同執筆', 'endpoint',
     'colrep.index', '', '', 'business', 30),
    ('records', 'オール', '🧺', '人とClaudeに同じ文書の束を渡す', 'endpoint',
     'all_portal.index', '', '', 'members', 40),
    ('outside', '北近畿コラボスペース', '🌐', 'Slackワークスペース（URLは管理で設定）', 'url',
     '', '', '', 'members', 10),
]


# ────────────────────────────────────────────
# 共通
# ────────────────────────────────────────────

def now_jst():
    return datetime.datetime.now(JST).replace(tzinfo=None, microsecond=0)


def current_fy():
    n = now_jst()
    return n.year if n.month >= 4 else n.year - 1


def s_dt(v):
    if not v:
        return ''
    if isinstance(v, str):
        return v
    if isinstance(v, datetime.datetime):
        return v.strftime('%Y-%m-%d %H:%M')
    return v.isoformat()


def s_ts(v):
    """楽観ロックの照合用（秒まで）"""
    if not v:
        return ''
    if isinstance(v, str):
        return v
    return v.strftime('%Y-%m-%d %H:%M:%S')


def s_date(v):
    if not v:
        return ''
    if isinstance(v, str):
        return v[:10]
    if isinstance(v, datetime.datetime):
        v = v.date()
    return v.isoformat()


def s_num(v):
    if v is None:
        return ''
    if isinstance(v, Decimal):
        return f'{v:.2f}'
    return str(v)


def _conn(db='default'):
    cfg = DatabaseConfig.fujinp() if db == 'fujinp' else DatabaseConfig.default()
    return mysql.connector.connect(**cfg)


def q(sql, args=(), db='default', one=False):
    conn = _conn(db)
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute(sql, args)
        rows = cur.fetchall()
        cur.close()
        return (rows[0] if rows else None) if one else rows
    finally:
        conn.close()


def x(sql, args=()):
    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute(sql, args)
        conn.commit()
        last = cur.lastrowid
        cur.close()
        return last
    finally:
        conn.close()


_schema_ready = False


def _seed_views(cur, uid=None):
    """初期ビューのうち，まだ無い（種類，名前）の組だけを足す．足した数を返す"""
    now = now_jst()
    n = 0
    for label, kind, name, role, pr in SEED_VIEWS:
        cur.execute("INSERT IGNORE INTO kitare_mgmt_views (label, principal_kind, principal_name, role, priority, "
                    "is_active, updated_by, created_at, updated_at) VALUES (%s,%s,%s,%s,%s,1,%s,%s,%s)",
                    (label, kind, name, role, pr, uid, now, now))
        n += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    return n


def ensure_schema():
    global _schema_ready
    if _schema_ready:
        return
    views_existed = table_exists('kitare_mgmt_views')
    dash_existed = table_exists('kitare_mgmt_dash_items')
    conn = _conn()
    try:
        cur = conn.cursor()
        for t in OWN_TABLES:
            cur.execute(DDL[t])
        # 2026-12-18：議事録に備考（note）を足した．先に作られた表には列を足す
        cur.execute("SELECT COUNT(*) FROM information_schema.columns WHERE table_schema = DATABASE() "
                    "AND table_name = 'kitare_mgmt_minutes' AND column_name = 'note'")
        if not cur.fetchone()[0]:
            cur.execute("ALTER TABLE kitare_mgmt_minutes ADD COLUMN `note` varchar(500) "
                        "COLLATE utf8mb4_unicode_ci DEFAULT NULL AFTER `source_url`")
        # 2026-12-18：アクティビティの記録に「カレンダーに出す」（on_calendar，オプトイン）を足した
        cur.execute("SELECT COUNT(*) FROM information_schema.columns WHERE table_schema = DATABASE() "
                    "AND table_name = 'kitare_mgmt_act_entries' AND column_name = 'on_calendar'")
        if not cur.fetchone()[0]:
            cur.execute("ALTER TABLE kitare_mgmt_act_entries ADD COLUMN `on_calendar` tinyint(1) NOT NULL "
                        "DEFAULT '0' AFTER `body_md`")
        # 2026-12-20：アクティビティの記録に「第何回」（round_no．0＝全体）と「代表」（is_rep）を足した
        for col, ddl in (('round_no', "`round_no` int DEFAULT NULL COMMENT '第何回か（0＝全体．年度は held_at から決まる）' "
                                      "AFTER `on_calendar`"),
                         ('is_rep', "`is_rep` tinyint(1) NOT NULL DEFAULT '0' COMMENT 'その回の代表（1つの回に1件）' "
                                    "AFTER `round_no`")):
            cur.execute("SELECT COUNT(*) FROM information_schema.columns WHERE table_schema = DATABASE() "
                        "AND table_name = 'kitare_mgmt_act_entries' AND column_name = %s", (col,))
            if not cur.fetchone()[0]:
                cur.execute(f"ALTER TABLE kitare_mgmt_act_entries ADD COLUMN {ddl}")
        cur.execute("SELECT COUNT(*) FROM information_schema.statistics WHERE table_schema = DATABASE() "
                    "AND table_name = 'kitare_mgmt_act_entries' AND index_name = 'idx_kmgmt_actentries_round'")
        if not cur.fetchone()[0]:
            cur.execute("ALTER TABLE kitare_mgmt_act_entries ADD KEY `idx_kmgmt_actentries_round` (`band_id`,`round_no`)")
        # 2026-12-18：アクティビティの帯に「概要と関係」（about_md）を足した
        cur.execute("SELECT COUNT(*) FROM information_schema.columns WHERE table_schema = DATABASE() "
                    "AND table_name = 'kitare_mgmt_act_bands' AND column_name = 'about_md'")
        if not cur.fetchone()[0]:
            cur.execute("ALTER TABLE kitare_mgmt_act_bands ADD COLUMN `about_md` mediumtext "
                        "COLLATE utf8mb4_unicode_ci AFTER `priority`")
        # 2026-12-18：ピンに代表日時（pin_at）と備考（note_md）を足した．先に作られた表には列を足す
        for col, ddl in PIN_ADDED_COLUMNS:
            cur.execute("SELECT COUNT(*) FROM information_schema.columns WHERE table_schema = DATABASE() "
                        "AND table_name = 'kitare_mgmt_pins' AND column_name = %s", (col,))
            if not cur.fetchone()[0]:
                cur.execute(f"ALTER TABLE kitare_mgmt_pins ADD COLUMN {ddl}")
        # 2026-12-19：区画の列数（cols）を足した（区画の中の格子の列数．4列の上限をなくした）
        cur.execute("SELECT COUNT(*) FROM information_schema.columns WHERE table_schema = DATABASE() "
                    "AND table_name = 'kitare_mgmt_dash_items' AND column_name = 'cols'")
        if not cur.fetchone()[0]:
            cur.execute("ALTER TABLE kitare_mgmt_dash_items ADD COLUMN `cols` tinyint NOT NULL DEFAULT '4' AFTER `span`")
        # 2026-12-19：アクティビティの日時の表をカレンダー台帳にした（アクティビティなしの記録・メモ・リンク）
        cur.execute("SELECT IS_NULLABLE FROM information_schema.columns WHERE table_schema = DATABASE() "
                    "AND table_name = 'kitare_mgmt_act_dates' AND column_name = 'band_id'")
        r_ = cur.fetchone()
        if r_ and r_[0] == 'NO':
            cur.execute("ALTER TABLE kitare_mgmt_act_dates MODIFY `band_id` int DEFAULT NULL")
        for col, ddl in (('memo', "`memo` text COLLATE utf8mb4_unicode_ci AFTER `label`"),
                         ('url', "`url` varchar(1000) COLLATE utf8mb4_unicode_ci DEFAULT NULL AFTER `memo`")):
            cur.execute("SELECT COUNT(*) FROM information_schema.columns WHERE table_schema = DATABASE() "
                        "AND table_name = 'kitare_mgmt_act_dates' AND column_name = %s", (col,))
            if not cur.fetchone()[0]:
                cur.execute(f"ALTER TABLE kitare_mgmt_act_dates ADD COLUMN {ddl}")
        # 2026-12-19：区画の向き（direction：row 横並び／col 縦並び）と寄せ（align）を足した
        for col, ddl in (('direction', "`direction` varchar(8) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'row' AFTER `cols`"),
                         ('align', "`align` varchar(10) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'start' AFTER `direction`")):
            cur.execute("SELECT COUNT(*) FROM information_schema.columns WHERE table_schema = DATABASE() "
                        "AND table_name = 'kitare_mgmt_dash_items' AND column_name = %s", (col,))
            if not cur.fetchone()[0]:
                cur.execute(f"ALTER TABLE kitare_mgmt_dash_items ADD COLUMN {ddl}")
        # 2026-12-19：テキスト区画（item_type = 'text'）の本文（body_md）を足した
        cur.execute("SELECT COUNT(*) FROM information_schema.columns WHERE table_schema = DATABASE() "
                    "AND table_name = 'kitare_mgmt_dash_items' AND column_name = 'body_md'")
        if not cur.fetchone()[0]:
            cur.execute("ALTER TABLE kitare_mgmt_dash_items ADD COLUMN `body_md` mediumtext "
                        "COLLATE utf8mb4_unicode_ci AFTER `title`")
        # 2026-12-19：テキスト区画の全体の字の大きさ（font_pt，pt）を足した
        cur.execute("SELECT COUNT(*) FROM information_schema.columns WHERE table_schema = DATABASE() "
                    "AND table_name = 'kitare_mgmt_dash_items' AND column_name = 'font_pt'")
        if not cur.fetchone()[0]:
            cur.execute("ALTER TABLE kitare_mgmt_dash_items ADD COLUMN `font_pt` decimal(5,1) DEFAULT NULL AFTER `body_md`")
        if not views_existed:
            # ビューの表を初めて作ったときだけ，これまでのグループ設定を初期ビューとして入れる
            _seed_views(cur)
        if not dash_existed:
            # カード台帳とダッシュボードの配置を初めて作ったときだけ，これまでのダッシュボードを引き継ぐ
            _seed_dashboard(cur)
        conn.commit()
        cur.close()
        _schema_ready = True
    except Exception as e:
        logging.error('kitare_management ensure_schema: %s', e)
    finally:
        conn.close()


# ────────────────────────────────────────────
# カード台帳（ウィジェット）とダッシュボードの配置（2026-12-18）
#   カード＝ダッシュボードに置く箱1つ．静的なもの（入口リンク・MDの箱）と，動的なもの（時計・数値・
#   審議や会議の一覧など，見るたびに値が変わるもの）がある．カード台帳（kitare_mgmt_widgets）が正本．
#   ダッシュボードは，区画（区画の中に区画も置ける）にカードを置くだけ（kitare_mgmt_dash_items）．
#   区画の中は4列の格子で，置いたものごとに幅（1〜4列）を決める．
# ────────────────────────────────────────────
WIDGET_KINDS = {
    # kind: (表示名, 動的か, 既定の幅, 説明)
    'link':     ('入口リンク', False, 1, 'FUJIN-P のアプリや外の URL へ飛ぶ色つきの箱'),
    'md':       ('MD の箱', False, 2, 'メモ・案内・リンク集などを MD で書く'),
    'clock':    ('時計', True, 1, '今の日付と時刻（画面の上で動く）'),
    'metric':   ('数値', True, 1, '1つの数を大きく見せる（何を数えるかを選ぶ）'),
    'upcoming': ('近日の予定', True, 2, 'カレンダーのこれから N 日の記録（会議台帳・アクティビティ台帳）'),
    'kitare':   ('審議', True, 2, 'キターレオンライン審議の動いている案件と件数'),
    'ext':      ('外部連携審査', True, 2, '外部連携審査の今年度の件数と審議中の申請'),
    'meetings': ('会議', True, 2, '会議台帳のこれからの回と最近の回'),
    'timeline': ('タイムテーブル', True, 2, 'これから N 日の会議・審議の期日・審査の期限'),
    'funding':  ('事業費の受入', True, 4, '公式データの受託・共同研究事業費の年度ごとの合計'),
    'art':      ('アート', True, 2, 'アーティストアプリ（Eトラ・公式データ集など）が描くカード1枚'),
    'docfind':  ('文書さがし', True, 1, '「文書を探す」のページ（/documents/find）への入口．ほかの入口カードと同じ大きさ'),
    'calclock': ('カレンダー時計', True, 1, '今日の年月日・曜日・時刻と動くアナログ時計．押すとカレンダーへ'),
}
METRICS = {
    'kitare_active': ('審議中・受理判断待ち', '件'),
    'ext_total':     ('外部連携審査（今年度）', '件'),
    'ext_approved':  ('承認額（今年度）', '万円'),
    'mtg_upcoming':  ('これからの会議', '回'),
    'cal_next30':    ('これから30日の予定', '件'),
}
DASH_SPANS = (1, 2, 3, 4)      # アーティストの作品が勧める幅など，ふつうの選択肢
DASH_MAX = 99                  # 幅・列数の上限（4列の上限は 2026-12-19 になくした．並べすぎはユーザの責任）
ROOT_COLS_KEY = 'dash_root_cols'   # （2026-12-19 以降は使わない．いちばん外側は縦並び）
# 区画の向きと寄せ（2026-12-19）．横並びの中のものには左右の＋，縦並びの中のものには上下の＋だけを出す．
DASH_DIRS = {'row': '横並び', 'col': '縦並び'}
DASH_ALIGNS = {'row': {'start': '左寄せ', 'end': '右寄せ', 'center': '中央', 'between': '両端揃え'},
               'col': {'start': '上寄せ', 'end': '下寄せ', 'center': '中央', 'between': '両端揃え'}}


def dash_dir(v):
    return v if v in DASH_DIRS else 'row'


def dash_align(v):
    return v if v in ('start', 'end', 'center', 'between') else 'start'


def dash_n(v, default=1):
    """幅・列数を 1〜DASH_MAX に収める"""
    n = parse_int(v)
    return max(1, min(DASH_MAX, n)) if n else default


# テキスト区画の MD．色付けは <span style="color:#rrggbb">…</span>（背景は background-color）だけを通す．
# MD 変換が生の HTML をどう扱っても効くように，変換の前に決まった形の span を印に置き換え，変換の後に戻す．
_SPAN_OPEN_RE = _re.compile(r'<span\s+style\s*=\s*"([^"<>]{1,200})"\s*>', _re.I)
_SPAN_DECL_OK = (
    (_re.compile(r'^(color|background-color)\s*:\s*(#[0-9a-fA-F]{3,6})$', _re.I), None),
    (_re.compile(r'^(font-size)\s*:\s*(\d{1,3}(?:\.\d{1,2})?)pt$', _re.I), (4, 200)),   # 字の大きさ（pt）
)


def _span_style(raw):
    """span の style が，色・背景色・字の大きさ（pt）だけでできていれば整えて返す．ほかが混じれば None"""
    out = []
    for d in [d.strip() for d in raw.split(';') if d.strip()]:
        for rx, rng in _SPAN_DECL_OK:
            m = rx.match(d)
            if m and (rng is None or rng[0] <= float(m.group(2)) <= rng[1]):
                out.append('%s:%s%s' % (m.group(1).lower(), m.group(2), 'pt' if rng else ''))
                break
        else:
            return None
    if not out or len(out) > 3:
        return None
    st = '; '.join(out)
    if 'background' in st:
        st += '; padding:0 .2em; border-radius:.15em'
    if 'font-size' in st:
        st += '; line-height:1.3'
    return st


ALIGN_STYLES = {'left': 'text-align:left', 'center': 'text-align:center', 'right': 'text-align:right',
                'justify': 'text-align:justify; text-align-last:justify'}   # 均等：最後の行も左右に広げる
_ALIGN_OPEN_RE = _re.compile(r'^[ \t]*<div\s+style\s*=\s*"\s*text-align\s*:\s*(left|center|right|justify)\s*;?\s*"\s*>[ \t]*$',
                            _re.I | _re.M)
_ALIGN_CLOSE_RE = _re.compile(r'^[ \t]*</div\s*>[ \t]*$', _re.I | _re.M)


def render_text_md(md):
    from markdown_converter import process_markdown_for_preview
    styles = []

    def op(m):
        st = _span_style(m.group(1))
        if st is None:
            return m.group(0)                 # 決まった形でない span は，あとで文字として出す
        styles.append(st)
        return 'KMSPANO%dZ' % (len(styles) - 1)
    src = _SPAN_OPEN_RE.sub(op, md or '')
    src = _re.sub(r'</span\s*>', 'KMSPANCZ', src, flags=_re.I)
    # 寄せ：行だけの <div style="text-align:…"> と </div> を印にする（中は MD のまま）
    src = _ALIGN_OPEN_RE.sub(lambda m: '\n\nKMDIVO%sZ\n\n' % m.group(1).lower(), src)
    src = _ALIGN_CLOSE_RE.sub('\n\nKMDIVCZ\n\n', src)
    # ほかの生の HTML タグは文字として出す（<https://…> の自動リンクは残す）
    src = _re.sub(r'<(?=[/!?A-Za-z])(?!(?:https?|mailto):)', '&lt;', src)
    html = process_markdown_for_preview(src) if src.strip() else ''
    depth = [0]

    def back(m):
        if m.group(1) is not None:
            depth[0] += 1
            return '<span style="%s">' % styles[int(m.group(1))]
        if depth[0] > 0:
            depth[0] -= 1
            return '</span>'
        return ''
    html = _re.sub(r'KMSPANO(\d+)Z|KMSPANCZ', back, html)
    html += '</span>' * depth[0]
    ddepth = [0]

    def dback(m):
        if m.group(1):
            ddepth[0] += 1
            return '<div style="%s">' % ALIGN_STYLES[m.group(1)]
        if ddepth[0] > 0:
            ddepth[0] -= 1
            return '</div>'
        return ''
    html = _re.sub(r'(?:<p>\s*)?KMDIVO(left|center|right|justify)Z(?:\s*</p>)?|(?:<p>\s*)?KMDIVCZ(?:\s*</p>)?', dback, html)
    return html + '</div>' * ddepth[0]


def parse_pt(v):
    """字の大きさ（pt）．4〜200 の数でなければ None（ふつうの大きさ）"""
    try:
        d = Decimal(str(v).strip()).quantize(Decimal('0.1'))
    except (InvalidOperation, ValueError):
        return None
    return d if Decimal(4) <= d <= Decimal(200) else None


def _text_name(md):
    """テキスト区画の呼び名（本文の最初の行から MD と span を除いた先頭）"""
    t = _re.sub(r'<[^>]+>', '', md or '')
    t = next((ln.strip(' #>*-`') for ln in t.splitlines() if ln.strip()), '')
    return 'テキスト：' + (t[:16] + ('…' if len(t) > 16 else '') if t else '（空）')


def get_setting(key, default=None):
    r = q("SELECT svalue FROM kitare_mgmt_settings WHERE skey = %s", (key,), one=True)
    return r['svalue'] if r and r['svalue'] is not None else default


def set_setting(key, value, uid=None):
    x("INSERT INTO kitare_mgmt_settings (skey, svalue, updated_by, updated_at) VALUES (%s,%s,%s,%s) "
      "ON DUPLICATE KEY UPDATE svalue = VALUES(svalue), updated_by = VALUES(updated_by), updated_at = VALUES(updated_at)",
      (key, str(value), uid, now_jst()))


def root_cols():
    return dash_n(get_setting(ROOT_COLS_KEY), 4)


def _seed_dashboard(cur):
    """これまでのダッシュボード（数値・入口のカードと区画・パネル）をカード台帳と配置に移す．一度だけ"""
    now = now_jst()
    names = set()

    def widget(name, kind, title=None, icon=None, desc=None, body=None, config=None, aud='members', pr=100):
        base, k = name, 2
        while name in names:
            name = f'{base}（{k}）'; k += 1
        names.add(name)
        cur.execute("INSERT INTO kitare_mgmt_widgets (name, kind, title, icon, description, body_md, config, "
                    "audience, priority, is_active, created_at, updated_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,1,%s,%s)",
                    (name, kind, title, icon, desc, body, json.dumps(config, ensure_ascii=False) if config else None,
                     aud, pr, now, now))
        return cur.lastrowid

    def item(parent, typ, pr, widget_id=None, title=None, span=1, cf=None, ct=None):
        cur.execute("INSERT INTO kitare_mgmt_dash_items (parent_id, item_type, widget_id, title, span, color_from, "
                    "color_to, priority, is_active, created_at, updated_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,1,%s,%s)",
                    (parent, typ, widget_id, title, span, cf, ct, pr, now, now))
        return cur.lastrowid

    # いまの数字
    top = item(None, 'section', 10, title='いまの数字', span=4)
    item(top, 'widget', 5, widget('時計', 'clock', title='いま', icon='🕰', config={'seconds': True}))
    for i, m in enumerate(('kitare_active', 'ext_total', 'ext_approved', 'mtg_upcoming'), 1):
        item(top, 'widget', 10 * i, widget(METRICS[m][0], 'metric', config={'metric': m}))
    # 入口（これまでの区画とカード）
    cur.execute("SHOW TABLES LIKE 'kitare_mgmt_sections'")
    old_s, old_c = [], []
    if cur.fetchone():
        cur.execute("SELECT section_key, title, color_from, color_to, priority, is_active FROM kitare_mgmt_sections "
                    "ORDER BY priority, id")
        old_s = cur.fetchall()
        cur.execute("SELECT section_key, label, icon, description, link_kind, endpoint, params, url, audience, "
                    "priority, is_active FROM kitare_mgmt_cards ORDER BY priority, id")
        old_c = cur.fetchall()
    if not old_c:
        old_s = [(k, t, cf, ct, pr, 1) for k, t, cf, ct, pr in SEED_SECTIONS]
        old_c = [(sec, lb, ic, ds, kd, ep, pa, u, au, pr, 1) for sec, lb, ic, ds, kd, ep, pa, u, au, pr in SEED_CARDS]
    gate = item(None, 'section', 20, title='入口', span=4)
    for key, title, cf, ct, pr, act in old_s:
        sid = item(gate, 'section', pr, title=title, span=4, cf=cf, ct=ct)
        if not act:
            cur.execute("UPDATE kitare_mgmt_dash_items SET is_active = 0 WHERE id = %s", (sid,))
        for sec, lb, ic, ds, kd, ep, pa, u, au, cpr, cact in old_c:
            if sec != key:
                continue
            cfg = {'link_kind': 'url' if kd == 'url' else 'endpoint', 'endpoint': ep or '', 'params': pa or '',
                   'url': u or ''}
            wid = widget(lb, 'link', icon=ic, desc=ds, config=cfg, aud=au or 'members', pr=cpr)
            if not cact:
                cur.execute("UPDATE kitare_mgmt_widgets SET is_active = 0 WHERE id = %s", (wid,))
            item(sid, 'widget', cpr, wid)
    # 状況（これまでのパネル）
    st = item(None, 'section', 30, title='状況', span=4)
    for pr, (kind, title, span, cfg) in enumerate((
            ('kitare', '審議（キターレオンライン審議）', 2, None), ('ext', '外部連携審査', 2, None),
            ('meetings', '会議', 2, None), ('timeline', 'これから60日のタイムテーブル', 2, {'days': 60}),
            ('funding', '受託・共同研究事業費の受入（公式データ）', 4, None)), 1):
        item(st, 'widget', pr * 10, widget(title, kind, title=title, config=cfg), span=span)


def table_exists(name, db='default'):
    try:
        r = q("SELECT COUNT(*) AS n FROM information_schema.tables "
              "WHERE table_schema = DATABASE() AND table_name = %s", (name,), db=db, one=True)
        return bool(r and r['n'])
    except Exception:
        return False


def clean_url(v):
    """http(s) の URL か，このサイトの中のパス（/ で始まる）だけを受け付ける．ほかは None"""
    v = (v or '').strip()
    if not v:
        return None
    if v.startswith('/') and not v.startswith('//'):
        return v
    try:
        return v if urlparse(v).scheme in ('http', 'https') else None
    except ValueError:
        return None


def parse_priority(v, default='100.00'):
    try:
        d = Decimal(str(v).strip() or default).quantize(Decimal('0.01'))
        return d
    except (InvalidOperation, ValueError):
        return Decimal(default)


def parse_int(v):
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None


def parse_date(v):
    v = (v or '').strip()
    if not v:
        return None
    try:
        return datetime.date.fromisoformat(v[:10])
    except ValueError:
        return None


def parse_datetime(v):
    v = (v or '').strip().replace('T', ' ')
    if not v:
        return None
    for fmt in ('%Y-%m-%d %H:%M', '%Y-%m-%d %H:%M:%S', '%Y-%m-%d'):
        try:
            return datetime.datetime.strptime(v, fmt)
        except ValueError:
            pass
    return None


# ────────────────────────────────────────────
# 権限
# ────────────────────────────────────────────

def _category(uid):
    r = q("SELECT category FROM users WHERE id = %s", (uid,), one=True)
    return r['category'] if r else None


def is_admin(uid):
    return _category(uid) == 'admin'


def active_views():
    return q("SELECT * FROM kitare_mgmt_views WHERE is_active = 1 ORDER BY priority, id")


def _in_group(uid, name):
    try:
        return bool(user_is_in_group(uid, name))
    except Exception as e:
        logging.warning('kitare_management user_is_in_group(%s): %s', name, e)
        return False


def role_of(uid):
    """admin は 'admin'．ほかはビューの表で決める（編集者が閲覧者より強い）"""
    if not uid:
        return None
    cat = _category(uid)
    if cat == 'admin':
        return 'admin'
    best = None
    for v in active_views():
        if v['principal_kind'] == 'category':
            hit = cat is not None and cat == v['principal_name']
        else:
            hit = _in_group(uid, v['principal_name'])
        if hit:
            if v['role'] == 'editor':
                return 'editor'
            best = 'viewer'
    return best


def can_see(audience, role):
    if role in ('admin', 'editor'):
        return True
    return role == 'viewer' and (audience or 'members') == 'members'


def _deny(msg='このページを開く権限がありません'):
    return render_template('kitare_management/deny.html', msg=msg), 403


@bp.before_request
def _guard():
    """ログイン必須．書き込み（POST）は同一オリジンだけ受け付ける．"""
    if request.endpoint == 'kitare_management.return_to_fujin':
        return None
    if 'user_id' not in session:
        return redirect(url_for('auth.login', next=request.url))
    if request.method == 'POST':
        src = request.headers.get('Origin') or request.headers.get('Referer') or ''
        if src and urlparse(src).netloc != request.host:
            abort(403)
    ensure_schema()
    if request.method == 'POST' and request.endpoint != 'kitare_management.view_as':
        _ctx()
        if g.kmgmt_view:
            msg = '確認ビューでは書き込めません．「設定ビュー」に戻してから操作してください'
            if request.headers.get('X-Requested-With') == 'fetch':
                return {'ok': False, 'error': msg}, 403
            flash(msg, 'error')
            return redirect(request.referrer or url_for('.index'))
    return None


def _ctx():
    """(user_id, 役割)．役割は1リクエストに1回だけ判定する．
    admin が確認ビューを選んでいれば，そのビューの役割を返す（本来の役割は g.kmgmt_real_role）"""
    uid = session.get('user_id')
    if getattr(g, 'kmgmt_role_uid', None) != uid:
        real = role_of(uid)
        role, view = real, None
        if real == 'admin' and session.get(VIEW_AS_KEY) == ADMIN_READ_VIEW:
            view = {'id': ADMIN_READ_VIEW, 'label': '管理者向け表示', 'role': 'admin', 'role_label': '管理者',
                    'kind_label': '管理者', 'principal_kind': 'admin', 'principal_name': 'すべて', 'all': True}
        elif real == 'admin' and session.get(VIEW_AS_KEY):
            v = q("SELECT * FROM kitare_mgmt_views WHERE id = %s AND is_active = 1",
                  (session.get(VIEW_AS_KEY),), one=True)
            if v:
                view = {'id': v['id'], 'label': v['label'], 'role': v['role'],
                        'role_label': VIEW_ROLES.get(v['role'], v['role']),
                        'kind_label': VIEW_KINDS.get(v['principal_kind'], v['principal_kind']),
                        'principal_kind': v['principal_kind'],
                        'principal_name': v['principal_name']}
                role = v['role']
            else:
                session.pop(VIEW_AS_KEY, None)
        g.kmgmt_real_role = real
        g.kmgmt_view = view
        g.kmgmt_role = role
        g.kmgmt_role_uid = uid
    return uid, g.kmgmt_role


@bp.context_processor
def _inject_view_switch():
    """admin にだけ，ビューの切り替えボタンの材料を渡す"""
    if getattr(g, 'kmgmt_real_role', None) != 'admin':
        return {'kmgmt_switch': None, 'kmgmt_view': None, 'kmgmt_ro': False}
    try:
        views = [{'id': v['id'], 'label': v['label'], 'role_label': VIEW_ROLES.get(v['role'], v['role'])}
                 for v in active_views()]
    except Exception:
        views = []
    cur = g.kmgmt_view
    return {'kmgmt_switch': {'views': views, 'current': cur['id'] if cur else None}, 'kmgmt_view': cur,
            'kmgmt_ro': bool(cur and cur.get('all'))}


# ────────────────────────────────────────────
# ページ：ダッシュボード
# ────────────────────────────────────────────

@bp.route('/return_to_fujin')
@login_required
def return_to_fujin():
    return redirect_to_dashboard()


def _resolve_card(c):
    """カード → (href, 使えるか)．endpoint が無いサイトでは使えない扱いにする"""
    if c['link_kind'] == 'url':
        u = (c.get('url') or '').strip()
        return (u, bool(u))
    params = {}
    for part in (c.get('params') or '').split('&'):
        if '=' in part:
            k, v = part.split('=', 1)
            if k.strip():
                params[k.strip()] = v.strip()
    try:
        return (url_for(c['endpoint'], **params), True)
    except Exception:
        return ('', False)


def launcher(role):
    secs = q("SELECT * FROM kitare_mgmt_sections WHERE is_active = 1 ORDER BY priority, id")
    cards = q("SELECT * FROM kitare_mgmt_cards WHERE is_active = 1 ORDER BY priority, id")
    out = []
    for s in secs:
        items = []
        for c in cards:
            if c['section_key'] != s['section_key'] or not can_see(c['audience'], role):
                continue
            href, ok = _resolve_card(c)
            items.append({'label': c['label'], 'icon': c['icon'] or '📦',
                          'description': c['description'] or '', 'href': href, 'ok': ok,
                          'external': c['link_kind'] == 'url', 'audience': c['audience']})
        if items:
            out.append({'key': s['section_key'], 'title': s['title'],
                        'color_from': s['color_from'], 'color_to': s['color_to'], 'cards': items})
    return out


def panel_kitare(today):
    if not table_exists('kitare_cases'):
        return {'error': 'キターレオンライン審議の表（kitare_cases）がこのサイトにありません'}
    fy = current_fy()
    counts = q("SELECT status, COUNT(*) AS n FROM kitare_cases WHERE fiscal_year = %s GROUP BY status", (fy,))
    cmap = {r['status']: r['n'] for r in counts}
    rows = q("SELECT id, case_display_id, title, public_title, is_personnel, status, deadline, received_date "
             "FROM kitare_cases WHERE status IN (%s) ORDER BY (deadline IS NULL), deadline, id"
             % ','.join(['%s'] * len(KITARE_ACTIVE)), KITARE_ACTIVE)
    active = []
    for r in rows:
        dl = r['deadline']
        days = (dl - today).days if dl else None
        active.append({
            'id': r['id'], 'display_id': r['case_display_id'],
            'title': (r['public_title'] or '（人事案件）') if r['is_personnel'] else r['title'],
            'status': KITARE_STATUS_LABELS.get(r['status'], r['status']),
            'deadline': s_date(dl), 'days': days, 'overdue': days is not None and days < 0,
        })
    summary = [{'label': KITARE_STATUS_LABELS[k], 'n': cmap.get(k, 0)}
               for k in ('submitted', 'accepted_review', 'approved', 'rejected', 'not_accepted')]
    return {'fy': fy, 'summary': summary, 'total': sum(cmap.values()), 'active': active}


def panel_ext(today):
    if not table_exists('ext_engagement_cases'):
        return {'error': '外部連携審査の表（ext_engagement_cases）がこのサイトにありません'}
    fy = current_fy()
    rows = q("SELECT id, type_key, title, org_name, status, review_end, direct_fee, indirect_fee "
             "FROM ext_engagement_cases WHERE fiscal_year = %s ORDER BY id", (fy,))
    by_status, by_type = {}, {}
    approved_sum, reviewing = 0, []
    for r in rows:
        by_status[r['status']] = by_status.get(r['status'], 0) + 1
        by_type[r['type_key']] = by_type.get(r['type_key'], 0) + 1
        if r['status'] == 'approved':
            approved_sum += (r['direct_fee'] or 0) + (r['indirect_fee'] or 0)
        if r['status'] == 'reviewing':
            re = r['review_end']
            days = (re.date() - today).days if re else None
            reviewing.append({'id': r['id'], 'type': EXT_TYPE_LABELS.get(r['type_key'], r['type_key']),
                              'title': r['title'], 'org': r['org_name'], 'review_end': s_dt(re),
                              'days': days, 'overdue': days is not None and days < 0})
    return {'fy': fy, 'total': len(rows),
            'status': [{'label': EXT_STATUS_LABELS.get(k, k), 'n': n} for k, n in by_status.items()],
            'types': [{'label': EXT_TYPE_LABELS.get(k, k), 'n': n} for k, n in by_type.items()],
            'approved_sum': approved_sum, 'reviewing': reviewing}


def panel_funding():
    if not table_exists(FUNDING_TABLE, db='fujinp'):
        return {'error': f'公式テーブル {FUNDING_TABLE} がこのサイトにありません'}
    rows = q(f"SELECT `委託年度` AS fy, COUNT(*) AS n, COALESCE(SUM(`経費`),0) AS total "
             f"FROM `{FUNDING_TABLE}` WHERE `委託年度` IS NOT NULL "
             f"GROUP BY `委託年度` ORDER BY `委託年度` DESC LIMIT 8", db='fujinp')
    rows = list(reversed(rows))
    mx = max([int(r['total']) for r in rows] or [1]) or 1
    return {'years': [{'fy': r['fy'], 'n': r['n'], 'total': int(r['total']),
                       'man': round(int(r['total']) / 10000),
                       'pct': round(int(r['total']) * 100 / mx)} for r in rows]}


def panel_meetings(role, today):
    """会議台帳（帯）から，見える帯のこれからの回と最近の回"""
    perms = band_perms()
    if not perms:
        return {'upcoming': [], 'recent': []}
    ids = list(perms)
    ph = ','.join(['%s'] * len(ids))
    t0 = datetime.datetime.combine(today, datetime.time())
    sel = (f"SELECT m.id, m.band_id, m.held_at, m.source_url, CHAR_LENGTH(m.body_md) AS chars, b.name "
           f"FROM kitare_mgmt_minutes m JOIN kitare_mgmt_bands b ON b.id = m.band_id WHERE m.band_id IN ({ph}) ")
    up = q(sel + "AND m.held_at >= %s ORDER BY m.held_at LIMIT 6", ids + [t0])
    rc = q(sel + "AND m.held_at < %s ORDER BY m.held_at DESC LIMIT 6", ids + [t0])

    def m(r):
        return {'id': r['id'], 'band_id': r['band_id'], 'band': r['name'], 'held_at': s_dt(r['held_at']),
                'held_label': held_label(r['held_at']),
                'has_minutes': bool(r['chars'] or (r['source_url'] or '').strip())}
    return {'upcoming': [m(r) for r in up], 'recent': [m(r) for r in rc]}


def timeline(role, today, kit, ext, mtg, horizon=60):
    """これから horizon 日の出来事を日付順に並べる"""
    end = today + datetime.timedelta(days=horizon)
    ev = []
    for r in mtg.get('upcoming', []):
        d = parse_datetime(r['held_at'])
        if d and d.date() <= end:
            ev.append((d.date(), d.strftime('%H:%M') if d.time() != datetime.time() else '', '会議', r['band']))
    for c in (kit.get('active') or []):
        d = parse_date(c['deadline'])
        if d and d <= end:
            ev.append((d, '', '審議の期日', f"{c['display_id']} {c['title']}"))
    for c in (ext.get('reviewing') or []):
        d = parse_datetime(c['review_end'])
        if d and d.date() <= end:
            ev.append((d.date(), d.strftime('%H:%M'), '審査の期限', f"{c['type']}：{c['title']}"))
    ev.sort(key=lambda e: (e[0], e[1]))
    out = []
    for d, t, kind, text in ev:
        out.append({'date': d.isoformat(), 'wd': '月火水木金土日'[d.weekday()], 'time': t,
                    'kind': kind, 'text': text, 'past': d < today, 'today': d == today})
    return out


def _try_url(endpoint, **kw):
    try:
        return url_for(endpoint, **kw)
    except Exception:
        return ''


def _safe(fn, *a):
    try:
        return fn(*a)
    except Exception as e:
        logging.warning('kitare_management panel %s: %s', fn.__name__, e)
        return {'error': f'読めません：{e}'}


def _wcfg(w):
    try:
        c = json.loads(w.get('config') or '{}')
        return c if isinstance(c, dict) else {}
    except Exception:
        return {}


class _DashData:
    """ダッシュボード1回分の材料．動的なカードが要るものだけを，要るときに1回ずつ数える"""

    def __init__(self, role):
        self.role = role
        self.today = now_jst().date()
        self._c = {}

    def get(self, key):
        if key not in self._c:
            t = self.today
            if key == 'kitare':
                v = _safe(panel_kitare, t)
            elif key == 'ext':
                v = _safe(panel_ext, t)
            elif key == 'funding':
                v = _safe(panel_funding)
            elif key == 'meetings':
                v = _safe(panel_meetings, self.role, t)
            else:
                v = {}
            self._c[key] = v
        return self._c[key]

    def ok(self, key):
        d = self.get(key)
        return {} if 'error' in d else d

    def upcoming(self, days):
        t0 = datetime.datetime.combine(self.today, datetime.time())
        try:
            return cal_events(t0, t0 + datetime.timedelta(days=days, hours=23, minutes=59, seconds=59))
        except Exception as e:
            logging.warning('kitare_management upcoming: %s', e)
            return []

    def metric(self, m):
        if m == 'kitare_active':
            d = self.get('kitare'); return None if 'error' in d else len(d['active'])
        if m == 'ext_total':
            d = self.get('ext'); return None if 'error' in d else d['total']
        if m == 'ext_approved':
            d = self.get('ext'); return None if 'error' in d else '{:,}'.format(d['approved_sum'] // 10000)
        if m == 'mtg_upcoming':
            d = self.get('meetings'); return None if 'error' in d else len(d['upcoming'])
        if m == 'cal_next30':
            return len(self.upcoming(30))
        return None


# ── 標準のカード（2026-12-19）：最初からカード台帳に入れておくカード．
#   カード台帳・ダッシュボードを開いたとき，まだ登録していないものを1度だけ登録する（設定 std_cards に覚える）．
#   台帳から消したものは作り直さない．config に 'std': キー を持たせて見分ける．
STD_CARDS = [
    {'key': 'docfind', 'name': '文書さがし', 'kind': 'docfind', 'title': '文書を探す', 'icon': '🔎',
     'description': 'キターレの規程・年報・会議資料・協定などを探す', 'config': {'limit': 5}},
    {'key': 'calclock', 'name': 'カレンダー時計', 'kind': 'calclock', 'title': 'カレンダー', 'icon': '📅',
     'description': '今日の日付と時計．押すとカレンダーを開く', 'config': {}, 'place': True},
    # 2026-12-21：キターレオンライン審議の連携相談台帳の stats（集計表とサンキー図）への入口．
    #   キターレオンライン審議のカードと同じ区画の，そのすぐ後ろに置く．ページは業務会議だけが開けるので audience も業務会議
    {'key': 'consult_stats', 'name': '連携相談 stats', 'kind': 'link', 'title': '連携相談 stats', 'icon': '📊',
     'description': '連携相談の結果の集計表と，集計区分の推移（サンキー図）',
     'config': {'link_kind': 'endpoint', 'endpoint': 'kitare_deliberation.consult_stats_page', 'params': '', 'url': ''},
     'audience': 'business', 'place_near': 'kitare_deliberation.index'},
    {'key': 'stl_summary', 'name': 'STL の集約結果', 'kind': 'link', 'title': 'STL の集約結果', 'icon': '🚀',
     'description': 'Sトラの STL 台帳を年度ごとに積み上げた一覧と，継続による変遷（サンキー図）',
     'config': {'link_kind': 'endpoint', 'endpoint': 's_trajectory.ledgers_summary_page', 'params': 'kind=stl', 'url': ''},
     'audience': 'business', 'place_near': ('kitare_deliberation.consult_stats_page', 'kitare_deliberation.index')},
]
STD_ONLY_KINDS = ('docfind', 'calclock')     # この種類のカードがもうあれば，標準のカードは足さない
STD_KEY = 'std_cards'


def _std_place_top_right(wid, uid):
    """標準のカードを一度だけダッシュボードのいちばん上（右寄せの横並びの区画）に置く"""
    top = q("SELECT MIN(priority) AS p FROM kitare_mgmt_dash_items WHERE parent_id IS NULL", one=True)
    pr = (top['p'] - 10) if top and top['p'] is not None else Decimal('10.00')
    sid = x("INSERT INTO kitare_mgmt_dash_items (parent_id, item_type, title, span, cols, direction, align, priority, "
            "is_active, updated_by, updated_at, created_at) VALUES (NULL,'section','カレンダー時計',4,4,'row','end',%s,1,%s,%s,%s)",
            (pr, uid, now_jst(), now_jst()))
    x("INSERT INTO kitare_mgmt_dash_items (parent_id, item_type, widget_id, span, priority, is_active, updated_by, "
      "updated_at, created_at) VALUES (%s,'widget',%s,1,10,1,%s,%s,%s)", (sid, wid, uid, now_jst(), now_jst()))


def _std_place_near(wid, endpoint, uid):
    """標準のカードを，飛び先が endpoint の入口カードと同じ区画の，そのすぐ後ろに一度だけ置く（無ければ置かない）"""
    for w in q("SELECT id, config FROM kitare_mgmt_widgets WHERE kind = 'link'"):
        if _wcfg(w).get('endpoint') != endpoint:
            continue
        it = q("SELECT parent_id, priority FROM kitare_mgmt_dash_items WHERE item_type = 'widget' AND widget_id = %s "
               "AND is_active = 1 ORDER BY id LIMIT 1", (w['id'],), one=True)
        if not it:
            continue
        x("INSERT INTO kitare_mgmt_dash_items (parent_id, item_type, widget_id, span, priority, is_active, updated_by, "
          "updated_at, created_at) VALUES (%s,'widget',%s,1,%s,1,%s,%s,%s)",
          (it['parent_id'], wid, Decimal(str(it['priority'] or 0)) + Decimal('5'), uid, now_jst(), now_jst()))
        return True
    return False


def _compact_docfind_once(uid=None):
    """2026-12-21：ダッシュボードに置いた文書さがしのカードの幅を，一度だけ入口カードと同じ1列にする"""
    if get_setting('docfind_compact'):
        return
    try:
        x("UPDATE kitare_mgmt_dash_items SET span = 1 WHERE item_type = 'widget' AND span > 1 AND widget_id IN "
          "(SELECT id FROM kitare_mgmt_widgets WHERE kind = 'docfind')")
    except Exception as e:
        logging.warning('kitare_management docfind compact: %s', e)
    set_setting('docfind_compact', '1', uid)


def ensure_std_cards(uid=None):
    _compact_docfind_once(uid)
    try:
        done = set(json.loads(get_setting(STD_KEY) or '[]'))
    except Exception:
        done = set()
    todo = [c for c in STD_CARDS if c['key'] not in done]
    if not todo:
        return
    have = {_wcfg(w).get('std') for w in q("SELECT config FROM kitare_mgmt_widgets")}
    kinds = {w['kind'] for w in q("SELECT DISTINCT kind FROM kitare_mgmt_widgets")}
    for c in todo:
        if c['key'] not in have and not (c['kind'] in STD_ONLY_KINDS and c['kind'] in kinds):
            name, n = c['name'], 2
            while q("SELECT id FROM kitare_mgmt_widgets WHERE name = %s", (name,), one=True):
                name = f"{c['name']}（{n}）"; n += 1
            wid = x("INSERT INTO kitare_mgmt_widgets (name, kind, title, icon, description, config, audience, priority, "
                    "is_active, updated_by, updated_at, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,100,1,%s,%s,%s)",
                    (name, c['kind'], c['title'], c['icon'], c['description'],
                     json.dumps(dict(c['config'], std=c['key']), ensure_ascii=False), c.get('audience') or 'members',
                     uid, now_jst(), now_jst()))
            if c.get('place'):
                _std_place_top_right(wid, uid)
            elif c.get('place_near'):
                near = c['place_near']
                for ep in ((near,) if isinstance(near, str) else near):
                    if _std_place_near(wid, ep, uid):
                        break
        done.add(c['key'])
    set_setting(STD_KEY, json.dumps(sorted(done)), uid)


def render_widget_data(w, dd):
    """カード1枚分の表示の材料（テンプレート _widget.html が使う）"""
    cfg = _wcfg(w)
    kind = w['kind']
    out = {'id': w['id'], 'name': w['name'], 'kind': kind, 'title': w.get('title') or '',
           'icon': w.get('icon') or '', 'description': w.get('description') or '', 'cfg': cfg,
           'audience': w.get('audience') or 'members', 'dynamic': WIDGET_KINDS.get(kind, ('', False))[1]}
    if kind == 'link':
        href, ok = _resolve_card({'link_kind': cfg.get('link_kind') or 'endpoint', 'endpoint': cfg.get('endpoint'),
                                  'params': cfg.get('params'), 'url': cfg.get('url')})
        out.update(href=href, ok=ok, external=cfg.get('link_kind') == 'url')
    elif kind == 'md':
        from markdown_converter import process_markdown_for_preview
        out['html'] = process_markdown_for_preview(w.get('body_md') or '') if w.get('body_md') else ''
    elif kind == 'metric':
        m = cfg.get('metric') or ''
        lab, unit = METRICS.get(m, ('（数えるものが未設定）', ''))
        out.update(label=out['title'] or lab, value=dd.metric(m), unit=unit)
    elif kind in ('kitare', 'ext', 'funding', 'meetings'):
        out['d'] = dd.get(kind)
        out['link'] = {'kitare': _try_url('kitare_deliberation.index'), 'ext': _try_url('ext_engagement.index'),
                       'meetings': url_for('.meetings'), 'funding': ''}[kind]
    elif kind == 'timeline':
        days = max(1, min(366, int(cfg.get('days') or 60)))
        out['days'] = days
        out['rows'] = timeline(dd.role, dd.today, dd.ok('kitare'), dd.ok('ext'), dd.ok('meetings'), horizon=days)
    elif kind == 'art':
        out['art'] = paint_art(cfg, dd.role)
    elif kind == 'calclock':
        out['link'] = url_for('.calendar_view')
    elif kind == 'docfind':
        limit = max(0, min(50, int(cfg.get('limit') if cfg.get('limit') is not None else 5)))
        docs = doc_rows()
        counts = {}
        for d in docs:
            counts[d['place']] = counts.get(d['place'], 0) + 1
        out.update(link=url_for('.documents_find'), total=len(docs), limit=limit, rows=docs[:limit],
                   places=[(k, DOC_PLACES[k], counts[k]) for k in DOC_PLACES if counts.get(k)])
        # （rows・places はいまのカードでは使わない．カードはコンパクトな入口だけ：2026-12-21）
    elif kind == 'upcoming':
        days = max(1, min(366, int(cfg.get('days') or 14)))
        limit = max(1, min(100, int(cfg.get('limit') or 10)))
        ev = dd.upcoming(days)
        out.update(days=days, rows=ev[:limit], more=max(0, len(ev) - limit))
    return out


def dash_tree(role, dd, active_only=True):
    """ダッシュボードの配置を木にする．見せる相手でないカード・空の区画は落とす"""
    items = q("SELECT * FROM kitare_mgmt_dash_items ORDER BY priority, id")
    widgets = {w['id']: w for w in q("SELECT * FROM kitare_mgmt_widgets")}
    kids = {}
    for it in items:
        kids.setdefault(it['parent_id'], []).append(it)

    def build(parent, depth, inherit, pcols, pdir):
        out = []
        for it in kids.get(parent, []):
            if active_only and not it['is_active']:
                continue
            span = dash_n(it['span'])
            vspan = min(span, pcols)                 # 置き場の列数を超える幅は，列数いっぱいで描く（縦並びでは使わない）
            ed = {'parent': it['parent_id'], 'active': bool(it['is_active']), 'priority': s_num(it['priority']),
                  'own_cf': it['color_from'] or '', 'own_ct': it['color_to'] or '', 'vspan': vspan,
                  'pdir': pdir}   # 設定ビューの編集用（pdir＝置き場の向き）
            if it['item_type'] == 'text':
                fp = it.get('font_pt')
                out.append({'type': 'text', 'id': it['id'], 'span': span, 'depth': depth, 'body_md': it.get('body_md') or '',
                            'font_pt': (('%s' % fp).rstrip('0').rstrip('.') if fp else ''),
                            'html': render_text_md(it.get('body_md') or ''),
                            'name': _text_name(it.get('body_md')), **ed})
                continue
            if it['item_type'] == 'section':
                colors = (it['color_from'] or inherit[0], it['color_to'] or inherit[1])
                cols = dash_n(it.get('cols'), 4)
                d_ = dash_dir(it.get('direction'))
                ch = build(it['id'], depth + 1, colors, cols, d_)
                if ch or not active_only:
                    out.append({'type': 'section', 'id': it['id'], 'title': it['title'] or '', 'span': span,
                                'cols': cols, 'dir': d_, 'align': dash_align(it.get('align')),
                                'depth': depth, 'children': ch, 'cf': colors[0], 'ct': colors[1], **ed})
            else:
                w = widgets.get(it['widget_id'])
                if not w and active_only:
                    continue
                if w and active_only and (not w['is_active'] or not can_see(w['audience'], role)):
                    continue
                wd = render_widget_data(w, dd) if w else {'kind': 'md', 'title': '（カード台帳から消えたカード）',
                                                           'icon': '⚠️', 'html': '', 'name': ''}
                out.append({'type': 'widget', 'id': it['id'], 'span': span, 'cf': inherit[0], 'ct': inherit[1],
                            'w': wd, 'wid': it['widget_id'], 'w_active': bool(w and w['is_active']),
                            'w_name': (w['title'] or w['name']) if w else '（消えたカード）', **ed})
        return out
    return build(None, 0, ('#2b4c7e', '#1b3358'), 4, 'col')        # いちばん外側は縦並び


def _can_edit_dash():
    uid, role = _ctx()
    return role in ('admin', 'editor') and not g.kmgmt_view


@bp.route('/')
@login_required
def index():
    uid, role = _ctx()
    if not role:
        return _deny('キターレ_管理運営は，業務会議・運営委員会の構成員と admin が使えます')
    dd = _DashData(role)
    can_edit = _can_edit_dash()
    # 設定ビューでは，出さない区画・カードや空の区画も含めて全部を描き，その場で選んで直せるようにする
    tree = dash_tree(role, dd, active_only=not can_edit)
    ws, secs = [], []
    if can_edit:
        ensure_std_cards(_ctx()[0])
        ws = q("SELECT id, name, title, kind, icon, description, is_active FROM kitare_mgmt_widgets ORDER BY priority, id")
        placed = {r['widget_id']: r['n'] for r in q("SELECT widget_id, COUNT(*) AS n FROM kitare_mgmt_dash_items "
                                                     "WHERE item_type = 'widget' GROUP BY widget_id")}
        for w in ws:
            w['kind_label'] = WIDGET_KINDS.get(w['kind'], (w['kind'],))[0]
            w['placed'] = placed.get(w['id'], 0)
            w['description'] = (w['description'] or '')[:160]
        secs = [it for it in _dash_flat() if it['item_type'] == 'section']
    return render_template('kitare_management/index.html', role=role, now=s_dt(now_jst()), fy=current_fy(),
                           tree=tree, can_edit=can_edit, all_widgets=ws, sections=secs, spans=DASH_SPANS,
                           root_cols=root_cols(), clip=clip_get() if can_edit else None, aligns=DASH_ALIGNS,
                           hist=hist_state() if can_edit else None,
                           sel=parse_int(request.args.get('sel')))


# ── カード台帳
@bp.route('/widgets')
@login_required
def widgets():
    uid, role = _ctx()
    if role not in ('admin', 'editor'):
        return _deny('カード台帳は編集者と admin が使えます')
    ensure_std_cards(uid)
    dd = _DashData(role)
    rows = q("SELECT * FROM kitare_mgmt_widgets ORDER BY priority, id")
    placed = {}
    for it in q("SELECT d.widget_id, COALESCE(p.title, '（最上段）') AS sec FROM kitare_mgmt_dash_items d "
                "LEFT JOIN kitare_mgmt_dash_items p ON p.id = d.parent_id WHERE d.item_type = 'widget'"):
        placed.setdefault(it['widget_id'], []).append(it['sec'])
    kind_f = request.args.get('kind') or ''
    items = []
    for w in rows:
        if kind_f and w['kind'] != kind_f:
            continue
        d = render_widget_data(w, dd)
        d.update(priority=s_num(w['priority']), is_active=w['is_active'], body_md=w.get('body_md') or '',
                 placed=placed.get(w['id'], []), kind_label=WIDGET_KINDS.get(w['kind'], (w['kind'],))[0])
        items.append(d)
    artists = list(_artist_apps().values())
    add_app = request.args.get('add') or ''   # ?add=<アプリ名>：そのアーティストを選んだ状態で「カードを足す」を開く
    if add_app not in _artist_apps():
        add_app = ''
    return render_template('kitare_management/widgets.html', role=role, tab='widgets', items=items, artists=artists,
                           add_app=add_app,
                           kinds=WIDGET_KINDS, metrics=METRICS, audiences=AUDIENCES, kind_f=kind_f,
                           can_edit=_can_edit_dash(), edit_id=parse_int(request.args.get('edit')),
                           n_all=len(rows))


@bp.route('/widgets/save', methods=['POST'])
@login_required
def widget_save():
    uid, role = _ctx()
    if not _can_edit_dash():
        return _deny()
    f = request.form
    wid = parse_int(f.get('id'))
    name = (f.get('name') or '').strip()[:128]
    kind = f.get('kind') if f.get('kind') in WIDGET_KINDS else 'link'
    if not name:
        flash('カードの名前は必ず入れてください', 'error')
        return redirect(url_for('.widgets', edit=wid) if wid else url_for('.widgets'))
    cfg = {}
    if kind == 'link':
        cfg = {'link_kind': 'url' if f.get('link_kind') == 'url' else 'endpoint',
               'endpoint': (f.get('endpoint') or '').strip(), 'params': (f.get('params') or '').strip(),
               'url': (f.get('url') or '').strip()}
        if wid:     # 台帳の行から作ったカードなら，その印（from）を残す
            old = q("SELECT config FROM kitare_mgmt_widgets WHERE id = %s", (wid,), one=True)
            src = _wcfg(old).get('from') if old else None
            if src:
                cfg['from'] = src
    elif kind == 'clock':
        cfg = {'seconds': f.get('seconds') == '1'}
    elif kind == 'docfind':
        n = parse_int(f.get('doc_limit'))
        cfg = {'limit': max(0, min(50, 5 if n is None else n))}
    elif kind == 'metric':
        cfg = {'metric': f.get('metric') if f.get('metric') in METRICS else 'kitare_active'}
    elif kind == 'art':
        app = (f.get('art_app') or '').strip()
        piece = (f.get('art_piece') or '').strip()
        if not app or not piece:
            flash('アートのカードは，アーティストと作品を選んでください', 'error')
            return redirect(url_for('.widgets', edit=wid) if wid else url_for('.widgets'))
        cfg = {'app': app, 'piece': piece,
               'params': {k[6:]: v.strip() for k, v in f.items() if k.startswith('param_') and v.strip() != ''}}
    elif kind in ('timeline', 'upcoming'):
        cfg = {'days': max(1, min(366, parse_int(f.get('days')) or (60 if kind == 'timeline' else 14)))}
        if kind == 'upcoming':
            cfg['limit'] = max(1, min(100, parse_int(f.get('limit')) or 10))
    if wid:     # 標準のカードの印（std）を残す（直しても標準のカードとして数える）
        old_ = q("SELECT config FROM kitare_mgmt_widgets WHERE id = %s", (wid,), one=True)
        if old_ and _wcfg(old_).get('std'):
            cfg['std'] = _wcfg(old_)['std']
    aud = f.get('audience') if f.get('audience') in AUDIENCES else 'members'
    vals = (name, kind, (f.get('title') or '').strip()[:200] or None, (f.get('icon') or '').strip()[:16] or None,
            (f.get('description') or '').strip()[:500] or None,
            (f.get('body_md') or '').replace('\r\n', '\n').strip() or None if kind == 'md' else None,
            json.dumps(cfg, ensure_ascii=False) if cfg else None, aud, parse_priority(f.get('priority')),
            0 if f.get('is_active') == '0' else 1, uid, now_jst())
    try:
        if wid:
            x("UPDATE kitare_mgmt_widgets SET name=%s, kind=%s, title=%s, icon=%s, description=%s, body_md=%s, "
              "config=%s, audience=%s, priority=%s, is_active=%s, updated_by=%s, updated_at=%s WHERE id=%s",
              vals + (wid,))
        else:
            wid = x("INSERT INTO kitare_mgmt_widgets (name, kind, title, icon, description, body_md, config, audience, "
                    "priority, is_active, updated_by, updated_at, created_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", vals + (now_jst(),))
    except mysql.connector.IntegrityError:
        flash(f'カード「{name}」は既にあります．別の名前にしてください', 'error')
        return redirect(url_for('.widgets'))
    flash(f'カード「{name}」を保存しました', 'ok')
    return redirect(url_for('.widgets') + f'#w-{wid}')


@bp.route('/widgets/<int:wid>/delete', methods=['POST'])
@login_required
def widget_delete(wid):
    if not _can_edit_dash():
        return _deny()
    n = q("SELECT COUNT(*) AS n FROM kitare_mgmt_dash_items WHERE widget_id = %s", (wid,), one=True)['n']
    x("DELETE FROM kitare_mgmt_dash_items WHERE item_type = 'widget' AND widget_id = %s", (wid,))
    x("DELETE FROM kitare_mgmt_widgets WHERE id = %s", (wid,))
    flash('カードを削除しました' + (f'（ダッシュボードに置いた {n} か所からも外しました）' if n else ''), 'ok')
    return redirect(url_for('.widgets'))


# ── ダッシュボードの配置
def _dash_flat():
    """配置を木の順に平らにならべる（配置の画面用）"""
    items = q("SELECT d.*, w.name AS w_name, w.kind AS w_kind, w.is_active AS w_active "
              "FROM kitare_mgmt_dash_items d LEFT JOIN kitare_mgmt_widgets w ON w.id = d.widget_id "
              "ORDER BY d.priority, d.id")
    kids = {}
    for it in items:
        kids.setdefault(it['parent_id'], []).append(it)
    out, seen = [], set()

    def walk(parent, depth):
        for it in kids.get(parent, []):
            if it['id'] in seen:
                continue
            seen.add(it['id'])
            out.append({**it, 'depth': depth, 'priority': s_num(it['priority'])})
            if it['item_type'] == 'section':
                walk(it['id'], depth + 1)
    walk(None, 0)
    for it in items:                      # 親が消えて宙に浮いたもの
        if it['id'] not in seen:
            out.append({**it, 'depth': 0, 'priority': s_num(it['priority']), 'orphan': True})
    return out


def _descendants(sid):
    out, stack = set(), [sid]
    while stack:
        p = stack.pop()
        for r in q("SELECT id FROM kitare_mgmt_dash_items WHERE parent_id = %s", (p,)):
            if r['id'] not in out:
                out.add(r['id']); stack.append(r['id'])
    return out


# ── 元に戻す・やり直す（2026-12-19）
#   配置を変えるたびに，配置の全体（kitare_mgmt_dash_items の全行といちばん外側の列数）の写しを
#   kitare_mgmt_dash_history に積む．いまの位置（dash_hist_pos＝写しの id）より前へ戻し（元に戻す），後へ進める（やり直す）．
#   戻したあとに新しく変えると，その先（やり直せた分）は捨てる．写しは DASH_HIST_KEEP 個まで残す．
#   ほかの画面（カード台帳でカードを消したなど）で配置が変わっていたら，それも1つの段として積んでから戻す．
#   カード台帳のカードそのもの（中身）は戻さない．
DASH_HIST_POS = 'dash_hist_pos'
DASH_HIST_KEEP = 5000


def _dash_snapshot():
    rows = [{k: _jsonable(v) for k, v in r.items()} for r in q("SELECT * FROM kitare_mgmt_dash_items ORDER BY id")]
    return json.dumps({'rows': rows, 'root_cols': get_setting(ROOT_COLS_KEY)}, ensure_ascii=False, sort_keys=True)


def _hist_pos():
    return parse_int(get_setting(DASH_HIST_POS)) or 0


def _hist_push(snap, label, uid):
    pos = _hist_pos()
    x("DELETE FROM kitare_mgmt_dash_history WHERE id > %s", (pos,))          # やり直せた分は捨てる
    hid = x("INSERT INTO kitare_mgmt_dash_history (snap, label, created_by, created_at) VALUES (%s,%s,%s,%s)",
            (snap, label, uid, now_jst()))
    set_setting(DASH_HIST_POS, hid, uid)
    old = q("SELECT id FROM kitare_mgmt_dash_history ORDER BY id DESC LIMIT 1 OFFSET %s", (DASH_HIST_KEEP,), one=True)
    if old:
        x("DELETE FROM kitare_mgmt_dash_history WHERE id <= %s", (old['id'],))
    return hid


def _hist_sync(uid, label='（ほかの画面での変更）'):
    """いまの配置がいまの位置の写しと違えば（初めて・ほかの画面で変わった），それを1つの段として積む"""
    cur = _dash_snapshot()
    pos = _hist_pos()
    row = q("SELECT snap FROM kitare_mgmt_dash_history WHERE id = %s", (pos,), one=True) if pos else None
    if not row or row['snap'] != cur:
        _hist_push(cur, label if row else '（はじめの配置）', uid)
    return cur


def with_history(label):
    """配置を変える画面の処理を包む：前にいまの配置を確かめ，後で変わっていれば写しを積む"""
    from functools import wraps

    def deco(fn):
        @wraps(fn)
        def wrapped(*a, **kw):
            uid, role = _ctx()
            if not _can_edit_dash():
                return fn(*a, **kw)
            before = _hist_sync(uid)
            lb = label(request.form) if callable(label) else label     # 処理の前に名前を決める（カットはあとで空になる）
            resp = fn(*a, **kw)
            after = _dash_snapshot()
            if after != before:
                _hist_push(after, lb, uid)
            return resp
        return wrapped
    return deco


def _dash_restore(snap):
    data = json.loads(snap)
    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM kitare_mgmt_dash_items")
        for r in data.get('rows') or []:
            cols = list(r.keys())
            cur.execute("INSERT INTO kitare_mgmt_dash_items (%s) VALUES (%s)"
                        % (', '.join('`%s`' % c for c in cols), ', '.join(['%s'] * len(cols))), [r[c] for c in cols])
        conn.commit()
        cur.close()
    finally:
        conn.close()
    rc = data.get('root_cols')
    if rc is None:
        x("DELETE FROM kitare_mgmt_settings WHERE skey = %s", (ROOT_COLS_KEY,))
    else:
        set_setting(ROOT_COLS_KEY, rc)


def hist_state():
    """いまの位置から戻せる・進める段の数と，次に戻す・進める操作の名前"""
    pos = _hist_pos()
    if not pos:
        return {'undo': 0, 'redo': 0, 'undo_label': '', 'redo_label': ''}
    n_undo = q("SELECT COUNT(*) AS n FROM kitare_mgmt_dash_history WHERE id < %s", (pos,), one=True)['n']
    n_redo = q("SELECT COUNT(*) AS n FROM kitare_mgmt_dash_history WHERE id > %s", (pos,), one=True)['n']
    cur = q("SELECT label FROM kitare_mgmt_dash_history WHERE id = %s", (pos,), one=True)
    nxt = q("SELECT label FROM kitare_mgmt_dash_history WHERE id > %s ORDER BY id LIMIT 1", (pos,), one=True)
    return {'undo': n_undo, 'redo': n_redo, 'undo_label': (cur or {}).get('label') or '',
            'redo_label': (nxt or {}).get('label') or ''}


@bp.route('/dashboard/undo', methods=['POST'])
@login_required
def dash_undo():
    uid, role = _ctx()
    if not _can_edit_dash():
        return _deny('ダッシュボードは編集者と admin が設定ビューで直せます')
    _hist_sync(uid)
    pos = _hist_pos()
    cur = q("SELECT label FROM kitare_mgmt_dash_history WHERE id = %s", (pos,), one=True)
    prev = q("SELECT id, snap FROM kitare_mgmt_dash_history WHERE id < %s ORDER BY id DESC LIMIT 1", (pos,), one=True)
    if not prev:
        flash('これより前には戻せません', 'error'); return _dash_back()
    _dash_restore(prev['snap'])
    set_setting(DASH_HIST_POS, prev['id'], uid)
    flash('元に戻しました（%s）' % ((cur or {}).get('label') or '直前の変更'), 'ok')
    return _dash_back()


@bp.route('/dashboard/redo', methods=['POST'])
@login_required
def dash_redo():
    uid, role = _ctx()
    if not _can_edit_dash():
        return _deny('ダッシュボードは編集者と admin が設定ビューで直せます')
    pos = _hist_pos()
    row = q("SELECT snap FROM kitare_mgmt_dash_history WHERE id = %s", (pos,), one=True) if pos else None
    if row and row['snap'] != _dash_snapshot():
        _hist_sync(uid)
        flash('ほかの画面で配置が変わっていたので，やり直せる分はなくなりました', 'error'); return _dash_back()
    nxt = q("SELECT id, snap, label FROM kitare_mgmt_dash_history WHERE id > %s ORDER BY id LIMIT 1", (pos,), one=True)
    if not nxt:
        flash('やり直せるものはありません', 'error'); return _dash_back()
    _dash_restore(nxt['snap'])
    set_setting(DASH_HIST_POS, nxt['id'], uid)
    flash('やり直しました（%s）' % (nxt['label'] or '変更'), 'ok')
    return _dash_back()


def _add_label(f):
    t = f.get('item_type')
    if t == 'clip':
        c = session.get(CLIP_KEY) or {}
        return '%s（%d 件）' % ('貼って移す' if c.get('mode') == 'cut' else '貼って複製', len(c.get('ids') or []))
    return {'section': '区画を置く', 'text': 'テキストを置く'}.get(t, 'カードを置く')


@bp.route('/dashboard/layout')
@login_required
def dash_layout():
    uid, role = _ctx()
    if not _can_edit_dash():
        return _deny('ダッシュボードの配置は編集者と admin（設定ビュー）が直せます')
    flat = _dash_flat()
    sections = [it for it in flat if it['item_type'] == 'section']
    ws = q("SELECT id, name, kind, is_active FROM kitare_mgmt_widgets ORDER BY priority, id")
    return render_template('kitare_management/dash_layout.html', role=role, tab='home', flat=flat,
                           sections=sections, widgets=ws, kinds=WIDGET_KINDS, spans=DASH_SPANS,
                           edit_id=parse_int(request.args.get('edit')))


@bp.route('/dashboard/layout/save', methods=['POST'])
@login_required
@with_history('配置の表で保存')
def dash_item_save():
    uid, role = _ctx()
    if not _can_edit_dash():
        return _deny()
    f = request.form
    iid = parse_int(f.get('id'))
    if iid and (q("SELECT item_type FROM kitare_mgmt_dash_items WHERE id = %s", (iid,), one=True) or {}).get('item_type') == 'text':
        flash('テキスト区画はダッシュボード（設定ビュー）の上で直してください', 'error')
        return redirect(url_for('.dash_layout'))
    typ = 'section' if f.get('item_type') == 'section' else 'widget'
    parent = parse_int(f.get('parent_id')) or None
    if parent and not q("SELECT id FROM kitare_mgmt_dash_items WHERE id = %s AND item_type = 'section'", (parent,), one=True):
        parent = None
    if iid and parent and (parent == iid or parent in _descendants(iid)):
        flash('区画を自分自身や自分の中の区画に入れることはできません', 'error')
        return redirect(url_for('.dash_layout'))
    wid = parse_int(f.get('widget_id')) if typ == 'widget' else None
    if typ == 'widget' and not (wid and q("SELECT id FROM kitare_mgmt_widgets WHERE id = %s", (wid,), one=True)):
        flash('置くカードを選んでください', 'error')
        return redirect(url_for('.dash_layout'))
    if typ == 'widget' and not parent:
        flash('カードはどこかの区画に置いてください', 'error')
        return redirect(url_for('.dash_layout'))
    span = dash_n(f.get('span'), 4 if typ == 'section' else 1)
    title = (f.get('title') or '').strip()[:200] or None
    if typ == 'section' and not title:
        flash('区画の見出しを入れてください', 'error')
        return redirect(url_for('.dash_layout'))
    cf = (f.get('color_from') or '').strip()[:16] or None if f.get('use_color') == '1' else None
    ct = (f.get('color_to') or '').strip()[:16] or None if f.get('use_color') == '1' else None
    vals = (parent, typ, wid, title if typ == 'section' else None, span, cf, ct, parse_priority(f.get('priority')),
            0 if f.get('is_active') == '0' else 1, uid, now_jst())
    if iid:
        x("UPDATE kitare_mgmt_dash_items SET parent_id=%s, item_type=%s, widget_id=%s, title=%s, span=%s, "
          "color_from=%s, color_to=%s, priority=%s, is_active=%s, updated_by=%s, updated_at=%s WHERE id=%s",
          vals + (iid,))
    else:
        iid = x("INSERT INTO kitare_mgmt_dash_items (parent_id, item_type, widget_id, title, span, color_from, "
                "color_to, priority, is_active, updated_by, updated_at, created_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", vals + (now_jst(),))
    flash('配置を保存しました', 'ok')
    return redirect(url_for('.dash_layout') + f'#d-{iid}')


@bp.route('/dashboard/layout/<int:iid>/delete', methods=['POST'])
@login_required
@with_history('配置の表で外す')
def dash_item_delete(iid):
    if not _can_edit_dash():
        return _deny()
    gone = _descendants(iid) | {iid}
    ph = ','.join(['%s'] * len(gone))
    x(f"DELETE FROM kitare_mgmt_dash_items WHERE id IN ({ph})", tuple(gone))
    flash('外しました' + (f'（中にあった {len(gone) - 1} 件も外しました．カード台帳のカードはそのままです）'
                      if len(gone) > 1 else '（カード台帳のカードはそのままです）'), 'ok')
    return redirect(url_for('.dash_layout'))


# ── ダッシュボードの上で直す（設定ビュー．2026-12-19）
#   区画とカードを輪郭つきで出し，左上の「選ぶ」で1つ選ぶ．選んだものに「直す」「外す」と，
#   上下左右の「＋」（左・上はこの前，右・下はこの後．同じ区画の中）を出す．区画には「中に置く」もある．
#   並びは優先順位数．前後に差し込むときは隣との間の数を付け，間がなければその区画の中を 10, 20, … と付け直す．

def _siblings(parent):
    if parent:
        return q("SELECT id, priority FROM kitare_mgmt_dash_items WHERE parent_id = %s ORDER BY priority, id", (parent,))
    return q("SELECT id, priority FROM kitare_mgmt_dash_items WHERE parent_id IS NULL ORDER BY priority, id")


def _renumber(parent):
    for i, r in enumerate(_siblings(parent)):
        x("UPDATE kitare_mgmt_dash_items SET priority = %s WHERE id = %s", (Decimal(10 * (i + 1)), r['id']))


def _slot_priority(parent, anchor_id, where, _again=True):
    """parent の中で，anchor の前（before）・後（after），または末尾（inside / top）に置くときの優先順位数"""
    sib = _siblings(parent)
    if where in ('inside', 'top') or not anchor_id:
        return (sib[-1]['priority'] + 10) if sib else Decimal('10.00')
    ids = [r['id'] for r in sib]
    if anchor_id not in ids:
        return (sib[-1]['priority'] + 10) if sib else Decimal('10.00')
    i = ids.index(anchor_id)
    if where == 'before':
        lo, hi = (sib[i - 1]['priority'] if i > 0 else None), sib[i]['priority']
    else:
        lo, hi = sib[i]['priority'], (sib[i + 1]['priority'] if i + 1 < len(sib) else None)
    if lo is None:
        return hi - 10
    if hi is None:
        return lo + 10
    mid = ((lo + hi) / 2).quantize(Decimal('0.01'))
    if lo < mid < hi:
        return mid
    if _again:                                  # 間がない（同じ数が並んでいる）ので付け直してもう一度
        _renumber(parent)
        return _slot_priority(parent, anchor_id, where, _again=False)
    return lo + Decimal('0.01')


def _dash_back(iid=None):
    return redirect(url_for('.index', sel=iid) + (f'#d-{iid}' if iid else ''))


def _color_vals(f):
    if f.get('use_color') != '1':
        return None, None
    return ((f.get('color_from') or '').strip()[:16] or None, (f.get('color_to') or '').strip()[:16] or None)


def _grow(parent, want, uid):
    """横に置いて行からあふれるとき，置き場（区画，またはいちばん外側）の列数を増やす（減らしはしない）"""
    n = parse_int(want)
    if not n:
        return
    n = min(DASH_MAX, n)
    if parent:
        x("UPDATE kitare_mgmt_dash_items SET cols = %s WHERE id = %s AND item_type = 'section' AND cols < %s",
          (n, parent, n))
    elif n > root_cols():
        set_setting(ROOT_COLS_KEY, n, uid)


# ── クリップボード（カット・コピー）と複数選択（2026-12-19）
#   選んだ区画・カードの集合をセッションに入れ，＋のモーダルで「クリップボードの N 件」を置く．
#   カットは貼るときに移す（貼ったら空になる）．コピーは複製する（区画は中身ごと．カード台帳のカードは
#   複製せず，同じカードをもう1か所に置く）．コピーは何度でも貼れる．
CLIP_KEY = 'kmgmt_dash_clip'


def _norm_ids(ids):
    """存在するものだけを木の順に並べ，祖先が入っているものは落とす（祖先と一緒に動く）"""
    flat = _dash_flat()
    want = {i for i in ids if i}
    parent = {it['id']: it['parent_id'] for it in flat}
    out = []
    for it in flat:
        if it['id'] not in want:
            continue
        p, inside = parent.get(it['id']), False
        while p:
            if p in want:
                inside = True; break
            p = parent.get(p)
        if not inside:
            out.append(it)
    return out


def clip_get():
    c = session.get(CLIP_KEY) or {}
    if c.get('mode') not in ('cut', 'copy'):
        return None
    items = _norm_ids([parse_int(i) for i in c.get('ids') or []])
    if not items:
        return None
    return {'mode': c['mode'], 'items': items, 'ids': [it['id'] for it in items],
            'has_widget': any(it['item_type'] == 'widget' for it in items),
            'spans': sum(dash_n(it['span']) for it in items),
            'label': '，'.join((_text_name(it.get('body_md')) if it['item_type'] == 'text' else (it['title'] or it.get('w_name') or '？'))
                              for it in items[:4]) + ('…' if len(items) > 4 else '')}


@bp.route('/dashboard/clip', methods=['POST'])
@login_required
def dash_clip():
    if not _can_edit_dash():
        return _deny('ダッシュボードは編集者と admin が設定ビューで直せます')
    mode = request.form.get('mode')
    ids = [parse_int(i) for i in (request.form.get('ids') or '').split(',')]
    if mode == 'clear':
        session.pop(CLIP_KEY, None)
        flash('クリップボードを空にしました', 'ok')
        return _dash_back()
    items = _norm_ids(ids)
    if mode not in ('cut', 'copy') or not items:
        flash('カット・コピーするものを選んでください', 'error'); return _dash_back()
    session[CLIP_KEY] = {'mode': mode, 'ids': [it['id'] for it in items]}
    flash('%s しました（%d 件）．置きたい場所で区画・カードを選び，＋から「クリップボード」を選んでください'
          % ('カット' if mode == 'cut' else 'コピー', len(items)), 'ok')
    return _dash_back()


@bp.route('/dashboard/items/remove', methods=['POST'])
@login_required
@with_history(lambda f: 'まとめて外す（%d 件）' % len([i for i in (f.get('ids') or '').split(',') if i]))
def dash_remove_many():
    if not _can_edit_dash():
        return _deny('ダッシュボードは編集者と admin が設定ビューで直せます')
    items = _norm_ids([parse_int(i) for i in (request.form.get('ids') or '').split(',')])
    gone = set()
    for it in items:
        gone |= _descendants(it['id']) | {it['id']}
    if gone:
        ph = ','.join(['%s'] * len(gone))
        x(f"DELETE FROM kitare_mgmt_dash_items WHERE id IN ({ph})", tuple(gone))
    flash('%d 件を外しました%s（カード台帳のカードはそのままです）'
          % (len(items), '．中にあった %d 件も外しました' % (len(gone) - len(items)) if len(gone) > len(items) else ''), 'ok')
    return _dash_back()


def _copy_tree(src_id, parent, uid, snap):
    """src_id（snap にある写し）を parent の下に複製し，新しい id を返す"""
    it = snap['rows'][src_id]
    nid = x("INSERT INTO kitare_mgmt_dash_items (parent_id, item_type, widget_id, title, body_md, font_pt, span, cols, "
            "direction, align, color_from, color_to, priority, is_active, updated_by, updated_at, created_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (parent, it['item_type'], it['widget_id'], it['title'], it.get('body_md'), it.get('font_pt'), it['span'],
             it.get('cols') or 4, dash_dir(it.get('direction')), dash_align(it.get('align')),
             it['color_from'],
             it['color_to'], it['priority'], it['is_active'], uid, now_jst(), now_jst()))
    for cid in snap['kids'].get(src_id, []):
        _copy_tree(cid, nid, uid, snap)
    return nid


def _paste(parent, anchor, where, uid, grow):
    clip = clip_get()
    back = anchor['id'] if anchor else None
    if not clip:
        flash('クリップボードが空です', 'error'); return _dash_back(back)
    moving = set(clip['ids'])
    if clip['mode'] == 'cut':
        inner = set()
        for it in clip['items']:
            inner |= _descendants(it['id']) | {it['id']}
        if parent in inner or (anchor and anchor['id'] in inner and where != 'inside') \
                or (anchor and where == 'inside' and anchor['id'] in inner):
            flash('カットしたもの（とその中）には貼れません．別の場所を選んでください', 'error'); return _dash_back(back)
    _grow(parent, grow, uid)
    sib = [r['id'] for r in _siblings(parent) if not (clip['mode'] == 'cut' and r['id'] in moving)]
    if where in ('before', 'after') and anchor and anchor['id'] in sib:
        pos = sib.index(anchor['id']) + (1 if where == 'after' else 0)
    else:
        pos = len(sib)
    if clip['mode'] == 'cut':
        new_ids = clip['ids']
        for i in new_ids:
            x("UPDATE kitare_mgmt_dash_items SET parent_id = %s, updated_by = %s, updated_at = %s WHERE id = %s",
              (parent, uid, now_jst(), i))
    else:
        rows = {r['id']: r for r in q("SELECT * FROM kitare_mgmt_dash_items")}
        kids = {}
        for r in sorted(rows.values(), key=lambda r: (r['priority'], r['id'])):
            kids.setdefault(r['parent_id'], []).append(r['id'])
        snap = {'rows': rows, 'kids': kids}             # 写しを先に取る（自分の中へ貼っても無限に増えない）
        new_ids = [_copy_tree(i, parent, uid, snap) for i in clip['ids']]
    order = sib[:pos] + new_ids + sib[pos:]
    for k, i in enumerate(order):
        x("UPDATE kitare_mgmt_dash_items SET priority = %s WHERE id = %s", (Decimal(10 * (k + 1)), i))
    if clip['mode'] == 'cut':
        session.pop(CLIP_KEY, None)
    flash('%d 件を%sしました' % (len(new_ids), '移' if clip['mode'] == 'cut' else '複製'), 'ok')
    return _dash_back(new_ids[0])


@bp.route('/dashboard/items/group', methods=['POST'])
@login_required
@with_history(lambda f: 'ひとまとめにする（%d 件）' % len([i for i in (f.get('ids') or '').split(',') if i]))
def dash_group():
    """選んだもの（同じ区画＝同じ行・列に入っているものだけ）を，新しい区画1つにまとめる．
       新しい区画は，選んだものの先頭の場所に入る．中の並びはそのまま"""
    uid, role = _ctx()
    if not _can_edit_dash():
        return _deny('ダッシュボードは編集者と admin が設定ビューで直せます')
    f = request.form
    want = [parse_int(i) for i in (f.get('ids') or '').split(',') if parse_int(i)]
    rows = {r['id']: r for r in q("SELECT * FROM kitare_mgmt_dash_items")}
    items = [rows[i] for i in want if i in rows]
    if not items:
        flash('ひとまとめにするものを選んでください', 'error'); return _dash_back()
    parents = {r['parent_id'] for r in items}
    if len(parents) != 1:
        flash('ひとまとめにできるのは，同じ区画（同じ行・同じ列）に入っているものだけです', 'error')
        return _dash_back(items[0]['id'])
    parent = parents.pop()
    pdir = dash_dir(rows[parent]['direction']) if parent else 'col'
    sib = [r['id'] for r in _siblings(parent)]
    chosen = [i for i in sib if i in {r['id'] for r in items}]          # 並び順どおり
    first = sib.index(chosen[0])
    spans = sum(dash_n(rows[i]['span']) for i in chosen)
    dr = dash_dir(f.get('direction')) if f.get('direction') else ('col' if pdir == 'row' else 'row')
    al = dash_align(f.get('align'))
    title = (f.get('title') or '').strip()[:200] or None
    # 横並びの中なら，まとめたものの幅の合計を新しい区画の幅にし，中の列数も同じにする（見た目の幅が変わらない）
    span = min(DASH_MAX, spans) if pdir == 'row' else 4
    cols = min(DASH_MAX, max(1, spans)) if dr == 'row' else 4
    gid = x("INSERT INTO kitare_mgmt_dash_items (parent_id, item_type, title, span, cols, direction, align, priority, is_active, "
            "updated_by, updated_at, created_at) VALUES (%s,'section',%s,%s,%s,%s,%s,0,1,%s,%s,%s)",
            (parent, title, span, cols, dr, al, uid, now_jst(), now_jst()))
    for k, i in enumerate(chosen):
        x("UPDATE kitare_mgmt_dash_items SET parent_id = %s, priority = %s, updated_by = %s, updated_at = %s WHERE id = %s",
          (gid, Decimal(10 * (k + 1)), uid, now_jst(), i))
    order = [i for i in sib if i not in chosen]
    order.insert(first, gid)
    for k, i in enumerate(order):
        x("UPDATE kitare_mgmt_dash_items SET priority = %s WHERE id = %s", (Decimal(10 * (k + 1)), i))
    flash('%d 件を%sの区画にまとめました' % (len(chosen), DASH_DIRS[dr]), 'ok')
    return _dash_back(gid)


@bp.route('/dashboard/text/preview', methods=['POST'])
@login_required
def dash_text_preview():
    """テキスト区画の見え方（保存前）．ダッシュボードと同じ描き方で HTML を返す"""
    if not _can_edit_dash():
        return jsonify({'ok': False, 'error': '設定ビューで使えます'}), 403
    fpt = parse_pt(request.form.get('font_pt'))
    return jsonify({'ok': True, 'html': render_text_md((request.form.get('body_md') or '').replace('\r\n', '\n')),
                    'font_pt': ('%s' % fpt).rstrip('0').rstrip('.') if fpt else ''})


@bp.route('/dashboard/item/add', methods=['POST'])
@login_required
@with_history(_add_label)
def dash_add():
    uid, role = _ctx()
    if not _can_edit_dash():
        return _deny('ダッシュボードは編集者と admin が設定ビューで直せます')
    f = request.form
    where = f.get('where') if f.get('where') in ('before', 'after', 'inside', 'top') else 'top'
    anchor = q("SELECT * FROM kitare_mgmt_dash_items WHERE id = %s", (parse_int(f.get('anchor_id')),), one=True) \
        if f.get('anchor_id') else None
    if where == 'inside':
        if not anchor or anchor['item_type'] != 'section':
            flash('置く先の区画が見つかりません', 'error'); return _dash_back()
        parent = anchor['id']
    elif where in ('before', 'after'):
        if not anchor:
            flash('基準にした区画・カードが見つかりません', 'error'); return _dash_back()
        parent = anchor['parent_id']
    else:
        parent = None
    typ = {'section': 'section', 'clip': 'clip', 'text': 'text'}.get(f.get('item_type'), 'widget')
    span = dash_n(f.get('span'), 4 if typ == 'section' else 1)
    if typ == 'clip':
        return _paste(parent, anchor, where, uid, f.get('grow_cols'))
    body = None
    if typ == 'text':
        wid, title = None, None
        body = (f.get('body_md') or '').replace('\r\n', '\n').strip()
        if not body:
            flash('テキストを入れてください', 'error'); return _dash_back(anchor and anchor['id'])
    elif typ == 'widget':
        wid = parse_int(f.get('widget_id'))
        if not (wid and q("SELECT id FROM kitare_mgmt_widgets WHERE id = %s", (wid,), one=True)):
            flash('置くカードを選んでください', 'error'); return _dash_back(anchor and anchor['id'])
        title = None
    else:
        wid = None
        title = (f.get('title') or '').strip()[:200] or None    # 区画の呼び名（設定ビューの名札だけに出る．空でもよい）
    cf, ct = _color_vals(f) if typ == 'section' else (None, None)
    _grow(parent, f.get('grow_cols'), uid)
    pr = _slot_priority(parent, anchor['id'] if anchor else None, where)
    fpt = parse_pt(f.get('font_pt')) if typ == 'text' else None
    dr, al = (dash_dir(f.get('direction')), dash_align(f.get('align'))) if typ == 'section' else ('row', 'start')
    iid = x("INSERT INTO kitare_mgmt_dash_items (parent_id, item_type, widget_id, title, body_md, font_pt, span, direction, "
            "align, color_from, color_to, priority, is_active, updated_by, updated_at, created_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,1,%s,%s,%s)",
            (parent, typ, wid, title, body, fpt, span, dr, al, cf, ct, pr, uid, now_jst(), now_jst()))
    flash('置きました', 'ok')
    return _dash_back(iid)


@bp.route('/dashboard/item/<int:iid>/edit', methods=['POST'])
@login_required
@with_history('直す')
def dash_edit(iid):
    uid, role = _ctx()
    if not _can_edit_dash():
        return _deny('ダッシュボードは編集者と admin が設定ビューで直せます')
    it = q("SELECT * FROM kitare_mgmt_dash_items WHERE id = %s", (iid,), one=True)
    if not it:
        flash('その区画・カードはもうありません', 'error'); return _dash_back()
    f = request.form
    span = dash_n(f.get('span'), it['span'])
    parent = it['parent_id']
    if 'parent_id' in f:
        np_ = parse_int(f.get('parent_id')) or None
        if np_ and not q("SELECT id FROM kitare_mgmt_dash_items WHERE id = %s AND item_type = 'section'", (np_,), one=True):
            np_ = parent
        if np_ and (np_ == iid or np_ in _descendants(iid)):
            flash('区画を自分自身や自分の中の区画に入れることはできません', 'error'); return _dash_back(iid)
        parent = np_
    pr = parse_priority(f.get('priority'), str(it['priority']))
    if parent != it['parent_id'] and pr == it['priority']:   # 別の区画へ移して数はそのまま → 移した先のいちばん後に
        pr = _slot_priority(parent, None, 'inside')
    active = 0 if f.get('is_active') == '0' else 1
    if it['item_type'] == 'text':
        body = (f.get('body_md') or '').replace('\r\n', '\n').strip() if 'body_md' in f else it['body_md']
        if not body:
            flash('テキストが空です．消すときは「外す」を使ってください', 'error'); return _dash_back(iid)
        fpt = parse_pt(f.get('font_pt')) if 'font_pt' in f else it.get('font_pt')
        x("UPDATE kitare_mgmt_dash_items SET parent_id=%s, body_md=%s, font_pt=%s, span=%s, priority=%s, is_active=%s, "
          "updated_by=%s, updated_at=%s WHERE id=%s", (parent, body, fpt, span, pr, active, uid, now_jst(), iid))
    elif it['item_type'] == 'section':
        title = (f.get('title') or '').strip()[:200] or None
        cf, ct = _color_vals(f)
        cols = dash_n(f.get('cols'), it.get('cols') or 4)
        dr = dash_dir(f.get('direction') or it.get('direction'))
        al = dash_align(f.get('align') or it.get('align'))
        x("UPDATE kitare_mgmt_dash_items SET parent_id=%s, title=%s, span=%s, cols=%s, direction=%s, align=%s, "
          "color_from=%s, color_to=%s, priority=%s, is_active=%s, updated_by=%s, updated_at=%s WHERE id=%s",
          (parent, title, span, cols, dr, al, cf, ct, pr, active, uid, now_jst(), iid))
    else:
        wid = parse_int(f.get('widget_id')) or it['widget_id']
        if not q("SELECT id FROM kitare_mgmt_widgets WHERE id = %s", (wid,), one=True):
            wid = it['widget_id']
        x("UPDATE kitare_mgmt_dash_items SET parent_id=%s, widget_id=%s, span=%s, priority=%s, is_active=%s, "
          "updated_by=%s, updated_at=%s WHERE id=%s", (parent, wid, span, pr, active, uid, now_jst(), iid))
    flash('直しました', 'ok')
    return _dash_back(iid)


@bp.route('/dashboard/item/<int:iid>/remove', methods=['POST'])
@login_required
@with_history('外す')
def dash_remove(iid):
    if not _can_edit_dash():
        return _deny('ダッシュボードは編集者と admin が設定ビューで直せます')
    it = q("SELECT * FROM kitare_mgmt_dash_items WHERE id = %s", (iid,), one=True)
    if not it:
        return _dash_back()
    gone = _descendants(iid) | {iid}
    ph = ','.join(['%s'] * len(gone))
    x(f"DELETE FROM kitare_mgmt_dash_items WHERE id IN ({ph})", tuple(gone))
    flash('外しました' + (f'（中にあった {len(gone) - 1} 件も外しました．カード台帳のカードはそのままです）'
                      if len(gone) > 1 else '（カード台帳のカードはそのままです）'), 'ok')
    return _dash_back(it['parent_id'])


# ────────────────────────────────────────────
# 会議台帳（帯）
#   帯＝会議体（委員会など）1つ．議事録はその帯に開催日時の順に連なり，ここが正本になる．
#   1回分は 開催日時・原本の URL・備考・本文（MD で書き，表示はレンダリング）．
#   開催日時は会議の日．オンライン審議では結論を出した日にし，審議期間や方法は備考に書く．
#   画面はふぁいんだと同じ3列：帯の一覧｜開催日時の目次（年度ごと）｜帯（全回の通し読み）．
#   権限は帯ごと：kitare_mgmt_band_access に（ユーザグループかカテゴリ，閲覧／編集）を並べる．
#   admin（設定ビュー）はすべての帯を見て直せ，帯そのものの登録・改名・削除・権限・入出力もできる．
#   admin の確認ビューでは，そのビューのグループ／カテゴリに許された帯だけが見える．
# ────────────────────────────────────────────

def held_label(v):
    """開催日時の見せ方：時刻が 0:00 なら日付だけ．秒は見せない
    （秒は同じ日時の回を並べ分けるためだけに使う．取り込みで重なった回は1秒ずつずらしてある）"""
    if not v:
        return ''
    if isinstance(v, datetime.datetime):
        return v.strftime('%Y-%m-%d') if (v.hour, v.minute) == (0, 0) else v.strftime('%Y-%m-%d %H:%M')
    return str(v)


def fy_of(v):
    return v.year if v.month >= 4 else v.year - 1


def is_setting_admin():
    """admin が設定ビューで見ているとき（確認ビューではない）"""
    _ctx()
    return g.kmgmt_real_role == 'admin' and not g.kmgmt_view


def band_perms():
    """{帯 id: 'edit' | 'view'}．1リクエストに1回だけ数える"""
    if hasattr(g, 'kmgmt_band_perms'):
        return g.kmgmt_band_perms
    uid, role = _ctx()
    out = {}
    if is_setting_admin():
        out = {b['id']: 'edit' for b in q("SELECT id FROM kitare_mgmt_bands")}
    elif g.kmgmt_view and g.kmgmt_view.get('all'):
        out = {b['id']: 'view' for b in q("SELECT id FROM kitare_mgmt_bands")}
    elif role:
        v = g.kmgmt_view
        cat = None if v else _category(uid)
        cache = {}

        def hit(kind, name):
            if v:
                return v['principal_kind'] == kind and v['principal_name'] == name
            if kind == 'category':
                return cat is not None and cat == name
            if name not in cache:
                cache[name] = _in_group(uid, name)
            return cache[name]
        for a in q("SELECT band_id, principal_kind, principal_name, can_edit FROM kitare_mgmt_band_access"):
            if hit(a['principal_kind'], a['principal_name']):
                if a['can_edit']:
                    out[a['band_id']] = 'edit'
                else:
                    out.setdefault(a['band_id'], 'view')
    g.kmgmt_band_perms = out
    return out


def bands_visible():
    perms = band_perms()
    rows = q("SELECT b.id, b.name, b.priority, COUNT(m.id) AS n FROM kitare_mgmt_bands b "
             "LEFT JOIN kitare_mgmt_minutes m ON m.band_id = b.id GROUP BY b.id, b.name, b.priority "
             "ORDER BY b.priority, b.id")
    return [{'id': r['id'], 'name': r['name'], 'n': r['n'], 'perm': perms[r['id']]}
            for r in rows if r['id'] in perms]


def _minute_dict(r, render=True):
    d = {'id': r['id'], 'band_id': r['band_id'], 'held_at': r['held_at'], 'held_label': held_label(r['held_at']),
         'held_input': (r['held_at'].strftime('%Y-%m-%dT%H:%M:%S' if r['held_at'].second else '%Y-%m-%dT%H:%M')
                        if r['held_at'] else ''),
         'fy': fy_of(r['held_at']) if r['held_at'] else None, 'source_url': r.get('source_url') or '',
         'note': r.get('note') or '',
         'body_md': r.get('body_md') or '', 'chars': len(r.get('body_md') or ''),
         'updated_at': s_ts(r.get('updated_at'))}
    if render:
        from markdown_converter import process_markdown_for_preview
        d['body_html'] = process_markdown_for_preview(d['body_md']) if d['body_md'] else ''
    return d


def minutes_of(bid, render=True):
    """帯の全回：年度は新しい順，年度の中は開催日時の古い順（ふぁいんだと同じ）"""
    cols = "*" if render else "id, band_id, held_at, source_url, note, updated_at, body_md"
    rows = q(f"SELECT {cols} FROM kitare_mgmt_minutes WHERE band_id = %s ORDER BY held_at, id", (bid,))
    out = [_minute_dict(r, render) for r in rows]
    out.sort(key=lambda m: (-(m['fy'] or 0), m['held_at'], m['id']))
    return out


def _band(bid):
    return q("SELECT * FROM kitare_mgmt_bands WHERE id = %s", (bid,), one=True) if bid else None


FLOW_FY_FROM, FLOW_FY_TO = 2016, 2026   # 構造フローの年度の既定（2026-12-20）


def _fy_arg(name, default):
    """年度の指定．パラメタが無ければ既定，空なら None（＝限らない）"""
    if name not in request.args:
        return default
    return parse_int(request.args.get(name))


@bp.route('/meetings')
@login_required
def meetings():
    """会議台帳の構造フロー（2026-12-20 改）：委員会名と XX年度～YY年度で絞り，該当する回を1列に通して読む．
    委員会名・XX・YY を指定しなければすべて．年度は初めて開いたとき 2016～2026 年度"""
    uid, role = _ctx()
    if not role:
        return _deny()
    bands = bands_visible()
    perms = band_perms()
    bid = parse_int(request.args.get('b'))
    mid = parse_int(request.args.get('m'))
    fy_from = _fy_arg('fy_from', FLOW_FY_FROM)
    fy_to = _fy_arg('fy_to', FLOW_FY_TO)
    target = _minute_row(mid) if mid else None
    if target and target['band_id'] not in perms:
        target, mid = None, None
    if target:
        # 回を指して開いたとき：その回が見えるように委員会と年度を広げる
        if bid and bid != target['band_id']:
            bid = target['band_id']
        tfy = fy_of(target['held_at'])
        if fy_from and tfy < fy_from:
            fy_from = tfy
        if fy_to and tfy > fy_to:
            fy_to = tfy
    if bid not in perms:
        bid = None
    if fy_from and fy_to and fy_from > fy_to:
        fy_from, fy_to = fy_to, fy_from
    names = {b['id']: b['name'] for b in bands}
    ids = [bid] if bid else list(perms.keys())
    mins = []
    if ids:
        ph = ','.join(['%s'] * len(ids))
        for r in q(f"SELECT * FROM kitare_mgmt_minutes WHERE band_id IN ({ph}) ORDER BY held_at, id", tuple(ids)):
            m = _minute_dict(r)
            if (fy_from and m['fy'] < fy_from) or (fy_to and m['fy'] > fy_to):
                continue
            m['band_name'] = names.get(m['band_id'], '')
            m['editable'] = perms.get(m['band_id']) == 'edit'
            mins.append(m)
    # 並び順は開催日時の単純な順（2026-12-20）：asc＝日付順（古い順，既定），desc＝逆順（新しい順）
    order = 'desc' if request.args.get('order') == 'desc' else 'asc'
    mins.sort(key=lambda m: (m['held_at'], m['id']), reverse=(order == 'desc'))
    return render_template('kitare_management/meetings.html', role=role, tab='meetings', bands=bands,
                           band=_band(bid), minutes=mins, m_id=mid, fy_from=fy_from, fy_to=fy_to, order=order,
                           can_add=bool(bid and perms.get(bid) == 'edit'),
                           setting_admin=is_setting_admin())


def _minute_row(mid):
    return q("SELECT * FROM kitare_mgmt_minutes WHERE id = %s", (mid,), one=True)


@bp.route('/meetings/pane/minute/<int:mid>')
@login_required
def band_pane_minute(mid):
    uid, role = _ctx()
    r = _minute_row(mid)
    if not role or not r or r['band_id'] not in band_perms():
        abort(404)
    m = _minute_dict(r)
    b = _band(r['band_id'])
    m['band_name'] = b['name'] if b else ''
    return render_template('kitare_management/_minute.html', m=m,
                           editable=band_perms().get(r['band_id']) == 'edit')


@bp.route('/meetings/pane/minute/<int:mid>/edit')
@bp.route('/meetings/pane/new')
@login_required
def band_pane_edit(mid=None):
    uid, role = _ctx()
    if mid:
        r = _minute_row(mid)
        if not r:
            abort(404)
        bid, m = r['band_id'], _minute_dict(r, False)
    else:
        bid, m = parse_int(request.args.get('b')), None
    if band_perms().get(bid) != 'edit':
        abort(403)
    return render_template('kitare_management/_minute_edit.html', m=m, band=_band(bid))


def _minute_write(f, uid):
    """1回分を書く（構造フローの JSON 保存と台帳の保存で共用）．
    id があれば上書き，無ければ追加．band_id を送れば帯を移せる（移す先も編集できる帯に限る）．
    返り値は {'ok': True, 'id', 'band_id'} か {'ok': False, 'error', 'status'}"""
    perms = band_perms()
    mid = parse_int(f.get('id'))
    cur = _minute_row(mid) if mid else None
    if mid and not cur:
        return {'ok': False, 'error': 'この回は見つかりません', 'status': 404}
    if cur and perms.get(cur['band_id']) != 'edit':
        return {'ok': False, 'error': 'この帯を直す権限がありません', 'status': 403}
    bid = parse_int(f.get('band_id')) or (cur['band_id'] if cur else None)
    if perms.get(bid) != 'edit':
        return {'ok': False, 'error': 'その帯に書く権限がありません', 'status': 403}
    held = parse_datetime(f.get('held_at'))
    if not held:
        return {'ok': False, 'error': '開催日時を入れてください', 'status': 200}
    raw_url = (f.get('source_url') or '').strip()
    url = clean_url(raw_url)
    if raw_url and not url:
        return {'ok': False, 'error': '原本の URL は https:// か / で始まる形で書いてください', 'status': 200}
    body = (f.get('body_md') or '').replace('\r\n', '\n')
    note = (f.get('note') or '').strip()[:500] or None
    now = now_jst()
    if cur:
        if (f.get('updated_at') or '') != s_ts(cur['updated_at']):
            return {'ok': False, 'status': 200, 'error': '開いたあとで，ほかの人がこの回を書き換えました．'
                                                        '書いた内容を写してから「取消」で読み直してください'}
        x("UPDATE kitare_mgmt_minutes SET band_id=%s, held_at=%s, source_url=%s, note=%s, body_md=%s, updated_by=%s, "
          "updated_at=%s WHERE id=%s", (bid, held, url, note, body or None, uid, now, mid))
    else:
        mid = x("INSERT INTO kitare_mgmt_minutes (band_id, held_at, source_url, note, body_md, updated_by, "
                "created_at, updated_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                (bid, held, url, note, body or None, uid, now, now))
    return {'ok': True, 'id': mid, 'band_id': bid}


@bp.route('/meetings/minutes/save', methods=['POST'])
@login_required
def band_minute_save():
    """構造フローの中で1回分を保存（JSON で答える）"""
    uid, role = _ctx()
    r = _minute_write(request.form, uid)
    if not r['ok']:
        st = r.pop('status', 200)
        return r, st
    return r


# ── 会議台帳の「台帳」タブ（2026-12-20）──
#   構造フローと同じ表（kitare_mgmt_minutes）を，1回1行の表として見せて直す．
#   台帳で直し，構造フローで通し読みする，という使い分け．
#   帯・年度・語句で絞り込み，行ごとに 開催日時・帯・備考・原本 URL・本文（MD）を直せる．

def _ledger_back(default):
    back = request.form.get('back') or default
    return back if back.startswith('/') and not back.startswith('//') else default


def _ledger_clean(back):
    base = back.split('#')[0]
    return _re.sub(r'([?&])edit=\d+&?', r'\1', base).rstrip('?&')


def _plain_head(md, n=80):
    t = _re.sub(r'[#>*`_\[\]|-]+', ' ', md or '')
    t = _re.sub(r'\s+', ' ', t).strip()
    return t[:n] + ('…' if len(t) > n else '')


@bp.route('/meetings/ledger')
@login_required
def meetings_ledger():
    uid, role = _ctx()
    if not role:
        return _deny()
    perms = band_perms()
    bands = bands_visible()
    band_f = parse_int(request.args.get('b'))
    if band_f not in perms:
        band_f = None
    fy_f = parse_int(request.args.get('fy'))
    word = (request.args.get('q') or '').strip()
    rows, fys = [], set()
    names = {b['id']: b['name'] for b in bands}
    if perms:
        ph = ','.join(['%s'] * len(perms))
        for r in q(f"SELECT * FROM kitare_mgmt_minutes WHERE band_id IN ({ph}) ORDER BY held_at DESC, id DESC",
                   tuple(perms.keys())):
            m = _minute_dict(r, False)
            fys.add(m['fy'])
            if band_f and m['band_id'] != band_f:
                continue
            if fy_f and m['fy'] != fy_f:
                continue
            if word:
                hay = ' '.join([names.get(m['band_id'], ''), m['held_label'], m['note'], m['source_url'], m['body_md']])
                if word.lower() not in hay.lower():
                    continue
            m['band_name'] = names.get(m['band_id'], '')
            m['can_edit'] = perms.get(m['band_id']) == 'edit'
            m['head'] = _plain_head(m['body_md'])
            rows.append(m)
    bands_edit = [b for b in bands if b['perm'] == 'edit']
    return render_template('kitare_management/meetings_ledger.html', role=role, tab='meetings', rows=rows,
                           bands=bands, bands_edit=bands_edit, band_f=band_f, fy_f=fy_f, fys=sorted(fys, reverse=True),
                           word=word, edit_id=parse_int(request.args.get('edit')), back=request.full_path.rstrip('?'),
                           setting_admin=is_setting_admin())


@bp.route('/meetings/ledger/item/<int:mid>')
@login_required
def meetings_ledger_item(mid):
    """台帳アイテムへの参照 URL（2026-12-20）：その回の帯と年度で絞った台帳を開き，その行へ送る"""
    uid, role = _ctx()
    r = _minute_row(mid)
    if not role or not r or r['band_id'] not in band_perms():
        abort(404)
    return redirect(url_for('.meetings_ledger', b=r['band_id'], fy=fy_of(r['held_at'])) + f'#r-{mid}')


@bp.route('/meetings/ledger/save', methods=['POST'])
@login_required
def meetings_ledger_save():
    uid, role = _ctx()
    back = _ledger_back(url_for('.meetings_ledger'))
    r = _minute_write(request.form, uid)
    if not r['ok']:
        if r.get('status') in (403, 404):
            return _deny(r['error'])
        flash(r['error'], 'error')
        return redirect(back)
    flash('保存しました' if request.form.get('id') else '足しました', 'ok')
    base = _ledger_clean(back)
    # 帯で絞った表から別の帯へ移したときは，移した先の帯の表へ戻る（行が見えなくならないように）
    base = _re.sub(r'([?&])b=\d+', lambda m_: f"{m_.group(1)}b={r['band_id']}", base)
    return redirect(base + f"#r-{r['id']}")


@bp.route('/meetings/ledger/<int:mid>/delete', methods=['POST'])
@login_required
def meetings_ledger_delete(mid):
    uid, role = _ctx()
    back = _ledger_back(url_for('.meetings_ledger'))
    r = _minute_row(mid)
    if r:
        if band_perms().get(r['band_id']) != 'edit':
            return _deny('この帯を直す権限がありません')
        x("DELETE FROM kitare_mgmt_minutes WHERE id = %s", (mid,))
        flash('消しました', 'ok')
    return redirect(_ledger_clean(back))


@bp.route('/meetings/minutes/<int:mid>/delete', methods=['POST'])
@login_required
def band_minute_delete(mid):
    uid, role = _ctx()
    r = _minute_row(mid)
    if not r:
        return {'ok': False}, 404
    if band_perms().get(r['band_id']) != 'edit':
        return {'ok': False, 'error': 'この帯を直す権限がありません'}, 403
    x("DELETE FROM kitare_mgmt_minutes WHERE id = %s", (mid,))
    return {'ok': True}


# ── 帯の設定（admin・設定ビュー） ──

def _require_setting_admin():
    if not is_setting_admin():
        return _deny('帯の設定は admin（設定ビュー）だけが使えます')
    return None


@bp.route('/meetings/settings')
@login_required
def band_settings():
    uid, role = _ctx()
    d = _require_setting_admin()
    if d:
        return d
    rows = q("SELECT b.id, b.name, b.priority, COUNT(m.id) AS n FROM kitare_mgmt_bands b "
             "LEFT JOIN kitare_mgmt_minutes m ON m.band_id = b.id GROUP BY b.id, b.name, b.priority "
             "ORDER BY b.priority, b.id")
    acc = {}
    for a in q("SELECT * FROM kitare_mgmt_band_access ORDER BY can_edit DESC, principal_kind, principal_name"):
        acc.setdefault(a['band_id'], []).append(a)
    bands = [{'id': r['id'], 'name': r['name'], 'priority': s_num(r['priority']), 'n': r['n'],
              'access': acc.get(r['id'], [])} for r in rows]
    try:
        cats = sorted(r['category'] for r in q("SELECT DISTINCT category FROM users") if r['category']
                      and r['category'] != 'admin')
    except Exception:
        cats = []
    groups = sorted({GROUP_BUSINESS, GROUP_COMMITTEE, GROUP_CHAIR, GROUP_EDITOR}
                    | {a['principal_name'] for lst in acc.values() for a in lst if a['principal_kind'] == 'group'}
                    | {v['principal_name'] for v in q("SELECT principal_name FROM kitare_mgmt_views "
                                                       "WHERE principal_kind = 'group'")})
    return render_template('kitare_management/band_settings.html', role=role, tab='meetings', bands=bands,
                           kinds=BAND_KINDS, cats=cats, groups=groups, edit_id=parse_int(request.args.get('edit')))


@bp.route('/meetings/bands/save', methods=['POST'])
@login_required
def band_save():
    uid, role = _ctx()
    d = _require_setting_admin()
    if d:
        return d
    f = request.form
    bid = parse_int(f.get('id'))
    name = (f.get('name') or '').strip()[:200]
    if not name:
        flash('帯の名称を入れてください', 'error')
        return redirect(url_for('.band_settings'))
    now = now_jst()
    try:
        if bid:
            x("UPDATE kitare_mgmt_bands SET name=%s, priority=%s, updated_by=%s, updated_at=%s WHERE id=%s",
              (name, parse_priority(f.get('priority')), uid, now, bid))
        else:
            x("INSERT INTO kitare_mgmt_bands (name, priority, updated_by, created_at, updated_at) "
              "VALUES (%s,%s,%s,%s,%s)", (name, parse_priority(f.get('priority')), uid, now, now))
        flash('帯を保存しました', 'ok')
    except mysql.connector.IntegrityError:
        flash(f'帯「{name}」は既にあります', 'error')
    return redirect(url_for('.band_settings'))


@bp.route('/meetings/bands/<int:bid>/delete', methods=['POST'])
@login_required
def band_delete(bid):
    uid, role = _ctx()
    d = _require_setting_admin()
    if d:
        return d
    b = _band(bid)
    if not b:
        abort(404)
    n = q("SELECT COUNT(*) AS n FROM kitare_mgmt_minutes WHERE band_id = %s", (bid,), one=True)['n']
    x("DELETE FROM kitare_mgmt_minutes WHERE band_id = %s", (bid,))
    x("DELETE FROM kitare_mgmt_band_access WHERE band_id = %s", (bid,))
    x("DELETE FROM kitare_mgmt_bands WHERE id = %s", (bid,))
    flash(f'帯「{b["name"]}」を削除しました（議事録 {n} 回も消しました）', 'ok')
    return redirect(url_for('.band_settings'))


@bp.route('/meetings/bands/<int:bid>/access', methods=['POST'])
@login_required
def band_access_add(bid):
    uid, role = _ctx()
    d = _require_setting_admin()
    if d:
        return d
    f = request.form
    kind = 'category' if f.get('principal_kind') == 'category' else 'group'
    name = (f.get('principal_name') or '').strip()[:128]
    if not _band(bid) or not name:
        flash('ユーザグループ名またはカテゴリ名を入れてください', 'error')
        return redirect(url_for('.band_settings'))
    can_edit = 1 if f.get('can_edit') == '1' else 0
    x("INSERT INTO kitare_mgmt_band_access (band_id, principal_kind, principal_name, can_edit) VALUES (%s,%s,%s,%s) "
      "ON DUPLICATE KEY UPDATE can_edit = VALUES(can_edit)", (bid, kind, name, can_edit))
    flash('権限を保存しました', 'ok')
    return redirect(url_for('.band_settings') + f'#band-{bid}')


@bp.route('/meetings/access/<int:aid>/delete', methods=['POST'])
@login_required
def band_access_delete(aid):
    uid, role = _ctx()
    d = _require_setting_admin()
    if d:
        return d
    a = q("SELECT band_id FROM kitare_mgmt_band_access WHERE id = %s", (aid,), one=True)
    x("DELETE FROM kitare_mgmt_band_access WHERE id = %s", (aid,))
    return redirect(url_for('.band_settings') + (f"#band-{a['band_id']}" if a else ''))


# ── 会議台帳の JSON 入出力（admin・設定ビュー） ──
#   形式（export_type = kitare_management_bands, format_version = 1）:
#   {"bands": [{"name": 帯の名称, "priority": 数（任意）,
#               "access": [{"kind": "group"|"category", "name": 名前, "edit": true|false}]（任意．書けば置き換え）,
#               "minutes": [{"held_at": "YYYY-MM-DD HH:MM"（日付だけも可）, "source_url": URL（任意）,
#                            "note": 備考（任意）, "body_md": 本文 MD（任意）}]（任意）}]}
#   帯は名称で照合し，無ければ作る．回は（帯，開催日時）で照合し，あれば書かれている項目だけ上書き，
#   無ければ足す．消すことはしない．誤りが1つでもあれば何も書かない．

BAND_EXPORT_TYPE = 'kitare_management_bands'


@bp.route('/meetings/export')
@login_required
def band_export():
    uid, role = _ctx()
    d = _require_setting_admin()
    if d:
        return d
    bid = parse_int(request.args.get('b'))
    bands = q("SELECT * FROM kitare_mgmt_bands" + (" WHERE id = %s" if bid else "") + " ORDER BY priority, id",
              (bid,) if bid else ())
    out = {'export_type': BAND_EXPORT_TYPE, 'format_version': 1, 'exported_at': s_dt(now_jst()), 'bands': []}
    for b in bands:
        acc = q("SELECT principal_kind, principal_name, can_edit FROM kitare_mgmt_band_access WHERE band_id = %s "
                "ORDER BY id", (b['id'],))
        mins = q("SELECT held_at, source_url, note, body_md FROM kitare_mgmt_minutes WHERE band_id = %s "
                 "ORDER BY held_at, id", (b['id'],))
        out['bands'].append({
            'name': b['name'], 'priority': float(b['priority']),
            'access': [{'kind': a['principal_kind'], 'name': a['principal_name'], 'edit': bool(a['can_edit'])}
                       for a in acc],
            'minutes': [{'held_at': s_ts(m['held_at']), 'source_url': m['source_url'], 'note': m['note'],
                         'body_md': m['body_md']} for m in mins]})
    body = json.dumps(out, ensure_ascii=False, indent=1)
    fn = f"kitare_meetings_{'band' + str(bid) if bid else 'all'}_{now_jst().strftime('%Y%m%d_%H%M%S')}.json"
    return Response(body, mimetype='application/json', headers={'Content-Disposition': f'attachment; filename={fn}'})


def _parse_band_doc(doc):
    """取り込む JSON を検査して [(帯の値, access か None, [回…])] にする．誤りは errors に"""
    errors, plan = [], []
    bands = doc.get('bands') if isinstance(doc, dict) else None
    if isinstance(doc, dict) and doc.get('export_type') not in (None, BAND_EXPORT_TYPE):
        errors.append(f"export_type が {BAND_EXPORT_TYPE} ではありません")
    if not isinstance(bands, list):
        return plan, errors + ['bands（帯の配列）が見つかりません']
    names = set()
    for i, b in enumerate(bands, 1):
        at = f'{i}番目の帯'
        if not isinstance(b, dict):
            errors.append(f'{at}：オブジェクトではありません'); continue
        name = str(b.get('name') or '').strip()
        if not name or len(name) > 200:
            errors.append(f'{at}：name（帯の名称，200文字まで）が要ります'); continue
        if name in names:
            errors.append(f'{at}：帯「{name}」がファイルの中で重なっています'); continue
        names.add(name)
        at = f'帯「{name}」'
        vals = {'name': name}
        if 'priority' in b:
            try:
                vals['priority'] = Decimal(str(b['priority'])).quantize(Decimal('0.01'))
            except (InvalidOperation, ValueError):
                errors.append(f'{at}：priority は数で書いてください')
        access = None
        if 'access' in b:
            access = []
            for a in b.get('access') or []:
                if not isinstance(a, dict) or a.get('kind') not in BAND_KINDS or not str(a.get('name') or '').strip():
                    errors.append(f'{at}：access の各項目は kind（group か category）と name を持ちます'); continue
                access.append((a['kind'], str(a['name']).strip()[:128], 1 if a.get('edit') else 0))
        mins, seen = [], set()
        for k, m in enumerate(b.get('minutes') or [], 1):
            if not isinstance(m, dict):
                errors.append(f'{at} の {k}回目：オブジェクトではありません'); continue
            held = parse_datetime(str(m.get('held_at') or ''))
            if not held:
                errors.append(f'{at} の {k}回目：held_at は YYYY-MM-DD HH:MM（日付だけも可）で書いてください'); continue
            if held in seen:
                errors.append(f'{at} の {k}回目：開催日時 {held_label(held)} がファイルの中で重なっています'); continue
            seen.add(held)
            mv = {'held_at': held}
            if 'source_url' in m:
                raw = str(m.get('source_url') or '').strip()
                u = clean_url(raw)
                if raw and not u:
                    errors.append(f'{at} の {k}回目：source_url は https:// か / で始まる形で書いてください'); continue
                mv['source_url'] = u
            if 'note' in m:
                mv['note'] = str(m['note']).strip()[:500] if m['note'] not in (None, '') else None
            if 'body_md' in m:
                mv['body_md'] = str(m['body_md']) if m['body_md'] not in (None, '') else None
            mins.append(mv)
        plan.append((vals, access, mins))
    return plan, errors


@bp.route('/meetings/import', methods=['POST'])
@login_required
def band_import():
    uid, role = _ctx()
    d = _require_setting_admin()
    if d:
        return d
    fs = request.files.get('file')
    try:
        doc = json.loads((fs.read() if fs else b'').decode('utf-8-sig'))
    except (ValueError, UnicodeDecodeError) as e:
        flash(f'JSON として読めません：{e}', 'error')
        return redirect(url_for('.band_settings'))
    plan, errors = _parse_band_doc(doc)
    if errors:
        flash('取り込めませんでした（何も書き込んでいません）：' + '／'.join(errors[:20]) +
              (f'　ほか {len(errors) - 20} 件' if len(errors) > 20 else ''), 'error')
        return redirect(url_for('.band_settings'))
    now = now_jst()
    stat = {'band_new': 0, 'band_upd': 0, 'ins': 0, 'upd': 0}
    conn = _conn()
    try:
        cur = conn.cursor(dictionary=True)
        for vals, access, mins in plan:
            cur.execute("SELECT id FROM kitare_mgmt_bands WHERE name = %s", (vals['name'],))
            r = cur.fetchone()
            if r:
                bid = r['id']
                if 'priority' in vals:
                    cur.execute("UPDATE kitare_mgmt_bands SET priority=%s, updated_by=%s, updated_at=%s WHERE id=%s",
                                (vals['priority'], uid, now, bid))
                stat['band_upd'] += 1
            else:
                cur.execute("INSERT INTO kitare_mgmt_bands (name, priority, updated_by, created_at, updated_at) "
                            "VALUES (%s,%s,%s,%s,%s)", (vals['name'], vals.get('priority', Decimal('100.00')),
                                                        uid, now, now))
                bid = cur.lastrowid
                stat['band_new'] += 1
            if access is not None:
                cur.execute("DELETE FROM kitare_mgmt_band_access WHERE band_id = %s", (bid,))
                for kind, name, ed in access:
                    cur.execute("INSERT INTO kitare_mgmt_band_access (band_id, principal_kind, principal_name, "
                                "can_edit) VALUES (%s,%s,%s,%s) ON DUPLICATE KEY UPDATE can_edit = VALUES(can_edit)",
                                (bid, kind, name, ed))
            cur.execute("SELECT id, held_at FROM kitare_mgmt_minutes WHERE band_id = %s ORDER BY id", (bid,))
            have = {}
            for m in cur.fetchall():
                have.setdefault(m['held_at'], m['id'])
            for mv in mins:
                mid = have.get(mv['held_at'])
                if mid:
                    sets = [k for k in ('source_url', 'note', 'body_md') if k in mv]
                    if sets:
                        cur.execute("UPDATE kitare_mgmt_minutes SET " + ', '.join(f'{k}=%s' for k in sets) +
                                    ", updated_by=%s, updated_at=%s WHERE id=%s",
                                    [mv[k] for k in sets] + [uid, now, mid])
                    stat['upd'] += 1
                else:
                    cur.execute("INSERT INTO kitare_mgmt_minutes (band_id, held_at, source_url, note, body_md, "
                                "updated_by, created_at, updated_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                                (bid, mv['held_at'], mv.get('source_url'), mv.get('note'), mv.get('body_md'),
                                 uid, now, now))
                    have[mv['held_at']] = cur.lastrowid
                    stat['ins'] += 1
        conn.commit()
        flash(f"取り込みました：帯 新規 {stat['band_new']}・既存 {stat['band_upd']}，"
              f"議事録 追加 {stat['ins']} 回・上書き {stat['upd']} 回", 'ok')
    except Exception as e:
        conn.rollback()
        flash(f'取り込めませんでした（何も変えていません）：{e}', 'error')
    finally:
        conn.close()
    return redirect(url_for('.band_settings'))


# ────────────────────────────────────────────
# アプリ台帳・文書台帳（リンク台帳）
#   どちらも「名称・URL・説明」だけの表．情報源（アプリ・文書）はこのアプリの外にあり，
#   ここには置き場所だけを持つ．閲覧者は見るだけ，編集者は表の中で直せる．
# ────────────────────────────────────────────

LINK_LEDGERS = {
    'apps': {'table': 'kitare_mgmt_apps', 'title': 'アプリ台帳', 'noun': 'アプリ',
             'intro': 'キターレの管理運営に使うアプリの目録です．FUJIN-P のアプリも外のサービスも，名称・URL・説明で登録します．'},
    'documents': {'table': 'kitare_mgmt_documents', 'title': '文書台帳', 'noun': '文書',
                  'intro': 'キターレの文書類（規程・年報・会議資料・協定など）の目録です．文書そのものは Drive・文書アーカイブ・旧ホームページなどに置いたまま，ここには名称・URL・説明だけを持ちます．'},
}


def _link_ledger_page(kind):
    uid, role = _ctx()
    if not role:
        return _deny()
    L = LINK_LEDGERS[kind]
    word = (request.args.get('q') or '').strip()
    items = []
    made = _ledger_cards(kind) if role in ('admin', 'editor') else {}
    for r in q(f"SELECT * FROM `{L['table']}` ORDER BY priority, id"):
        hay = ' '.join([r['name'] or '', r['description'] or '', r['url'] or ''])
        if word and word.lower() not in hay.lower():
            continue
        items.append({'id': r['id'], 'name': r['name'], 'url': r['url'] or '', 'description': r['description'] or '',
                      'priority': s_num(r['priority']), 'card_id': made.get(r['id']),
                      'external': (r['url'] or '').startswith(('http://', 'https://'))})
    return render_template('kitare_management/link_ledger.html', role=role, tab=kind, kind=kind, L=L,
                           items=items, word=word, edit_id=parse_int(request.args.get('edit')))


# ── 台帳の1行からワンタッチで入口リンクのカードを作る（2026-12-19）
#   台帳の URL をそのまま飛び先にする（このサイトの中のパスも外の URL も）．名前・説明は台帳から，
#   アイコンはアプシャの一覧で同じ URL のランチャがあればそのアイコン．作ったカードは config.from に
#   「apps:<id>」のように台帳の行を覚えておき，同じ行から二重に作らない．中身はあとでカード台帳で直す．
LEDGER_ICON = {'apps': '🧩', 'documents': '📄'}


def _ledger_cards(kind):
    """台帳の行 id → その行から作ったカードの id"""
    out = {}
    for w in q("SELECT id, config FROM kitare_mgmt_widgets WHERE kind = 'link'"):
        src = _wcfg(w).get('from') or ''
        if src.startswith(kind + ':'):
            lid = parse_int(src.split(':', 1)[1])
            if lid:
                out.setdefault(lid, w['id'])
    return out


def _icon_for_url(url):
    try:
        u = (url or '').rstrip('/')
        for r in _registry_launchers():
            if r['ok'] and r['icon'] and (r['url'] or '').rstrip('/') == u:
                return r['icon']
        for r in _registry_launchers():      # アプリの入口（/app_name/）が同じなら，そのアプリのアイコン
            if r['ok'] and r['icon'] and u.startswith('/' + r['app_name']):
                return r['icon']
    except Exception as e:
        logging.warning('kitare_management icon: %s', e)
    return ''


@bp.route('/links/<kind>/<int:lid>/card', methods=['POST'])
@login_required
def link_to_card(kind, lid):
    uid, role = _ctx()
    if kind not in LINK_LEDGERS:
        abort(404)
    if role not in ('admin', 'editor'):
        return _deny('カードを作れるのは編集者だけです')
    back = redirect(url_for('.' + kind) + f'#l-{lid}')
    r = q(f"SELECT * FROM `{LINK_LEDGERS[kind]['table']}` WHERE id = %s", (lid,), one=True)
    if not r:
        flash('その行はもうありません', 'error'); return back
    have = _ledger_cards(kind).get(lid)
    if have:
        flash('この行のカードはもうあります（カード台帳で直せます）', 'ok'); return back
    if not (r['url'] or '').strip():
        flash('URL が未設定なのでカードにできません', 'error'); return back
    base = (r['name'] or LINK_LEDGERS[kind]['noun'])[:120]
    name, n = base, 2
    while q("SELECT id FROM kitare_mgmt_widgets WHERE name = %s", (name,), one=True):
        name = f'{base}（{n}）'; n += 1
    cfg = {'link_kind': 'url', 'endpoint': '', 'params': '', 'url': r['url'].strip(), 'from': f'{kind}:{lid}'}
    icon = _icon_for_url(r['url']) or LEDGER_ICON.get(kind, '')
    x("INSERT INTO kitare_mgmt_widgets (name, kind, title, icon, description, body_md, config, audience, priority, "
      "is_active, updated_by, updated_at, created_at) VALUES (%s,'link',%s,%s,%s,NULL,%s,'members',%s,1,%s,%s,%s)",
      (name, r['name'], icon, r['description'] or '', json.dumps(cfg, ensure_ascii=False), r['priority'] or 100,
       uid, now_jst(), now_jst()))
    flash(f'入口リンクのカード「{name}」を作りました．ダッシュボードで「置く」→「カード」から置けます', 'ok')
    return back


# ── 文書を探す（2026-12-19）：文書台帳を語句と置き場で探すページと，その入口のカード「文書さがし」
#   文書台帳は名称・URL・説明だけなので，置き場は URL から見分ける．語句は空白区切りで，全部を含むものを出す．
DOC_PLACES = {'drive': ('Google Drive', '🗂'), 'archive': ('文書アーカイブ', '🗄'), 'legacy': ('旧ホームページ', '🏛'),
              'univ': ('大学のサイト', '🏫'), 'site': ('FUJIN-P の中', '🧩'), 'web': ('外のサイト', '🌐'),
              'none': ('URL 未設定', '・')}


def doc_place(url):
    u = (url or '').strip()
    if not u:
        return 'none'
    low = u.lower()
    if low.startswith('/'):
        if low.startswith('/document_archive'):
            return 'archive'
        if low.startswith('/legacy_hp'):
            return 'legacy'
        return 'site'
    host = _re.sub(r'^https?://', '', low).split('/')[0]
    if host.endswith(('drive.google.com', 'docs.google.com')):
        return 'drive'
    if host.endswith('fukuchiyama.ac.jp'):
        return 'univ'
    return 'web'


def doc_rows():
    out = []
    for r in q("SELECT * FROM kitare_mgmt_documents ORDER BY priority, id"):
        pl = doc_place(r['url'])
        out.append({'id': r['id'], 'name': r['name'] or '', 'url': (r['url'] or '').strip(),
                    'description': r['description'] or '', 'place': pl, 'place_label': DOC_PLACES[pl][0],
                    'place_icon': DOC_PLACES[pl][1], 'external': (r['url'] or '').startswith(('http://', 'https://'))})
    return out


def _mark(text, terms):
    """語句を <mark> で囲んだ安全な HTML（ほかは全部エスケープ）"""
    from markupsafe import Markup, escape
    if not terms:
        return escape(text)
    rx = _re.compile('(' + '|'.join(_re.escape(t) for t in sorted(terms, key=len, reverse=True)) + ')', _re.I)
    parts = rx.split(text)
    return Markup(''.join(('<mark>%s</mark>' % escape(p)) if i % 2 else str(escape(p)) for i, p in enumerate(parts)))


@bp.route('/documents/find')
@login_required
def documents_find():
    uid, role = _ctx()
    if not role:
        return _deny()
    word = (request.args.get('q') or '').strip()
    terms = [t for t in _re.split(r'[\s　]+', word) if t][:10]
    place = request.args.get('p') if request.args.get('p') in DOC_PLACES else ''
    sort = 'name' if request.args.get('s') == 'name' else 'pr'
    allrows = doc_rows()
    hits = [d for d in allrows
            if all(t.lower() in ' '.join([d['name'], d['description'], d['url']]).lower() for t in terms)]
    counts = {}
    for d in hits:
        counts[d['place']] = counts.get(d['place'], 0) + 1
    rows = [d for d in hits if not place or d['place'] == place]
    if sort == 'name':
        rows.sort(key=lambda d: d['name'])
    for d in rows:
        d['name_h'] = _mark(d['name'], terms)
        d['desc_h'] = _mark(d['description'], terms)
    card = None
    if role in ('admin', 'editor'):
        card = q("SELECT id FROM kitare_mgmt_widgets WHERE kind = 'docfind' ORDER BY id LIMIT 1", one=True)
    return render_template('kitare_management/documents_find.html', role=role, tab='documents', word=word,
                           terms=terms, place=place, sort=sort, rows=rows, total=len(allrows), n_hits=len(hits),
                           places=[(k, v[0], v[1], counts.get(k, 0)) for k, v in DOC_PLACES.items() if counts.get(k)],
                           card=card)


@bp.route('/apps')
@login_required
def apps():
    return _link_ledger_page('apps')


@bp.route('/documents')
@login_required
def documents():
    return _link_ledger_page('documents')


# ============================================================
# カレンダー（2026-12-18）：日時を持つ台帳（会議台帳・アクティビティ台帳）の記録を
# まいかれ（my_calendar）と同じセル／フローの2ビューで並べ，各記録へリンクする．
# 見えるのは，それぞれの台帳で閲覧できる帯の記録だけ．
# ============================================================
CAL_KINDS = {
    'meeting':  {'label': '会議台帳', 'icon': '🗂'},
    'activity': {'label': 'アクティビティ台帳', 'icon': '🌱'},
    'ledger':   {'label': 'カレンダー台帳', 'icon': '📅'},     # アクティビティに結びつかないカレンダー台帳の記録
}


def cal_events(start, end):
    """カレンダーの記録（見える帯のもの）．start〜end は datetime"""
    events = []
    srcs = (('meeting', band_perms(), "SELECT m.id, m.band_id, m.held_at, m.note, b.name AS band_name, b.priority "
             "FROM kitare_mgmt_minutes m JOIN kitare_mgmt_bands b ON b.id = m.band_id "
             "WHERE m.held_at BETWEEN %s AND %s ORDER BY m.held_at, m.id", 'kitare_management.meetings'),
            # アクティビティは，帯そのものの日時（全部）と，カレンダーに出すと決めた記録（オプトイン）だけ
            ('activity', act_perms(), "SELECT m.id, m.band_id, m.held_at, m.note, b.name AS band_name, b.priority "
             "FROM kitare_mgmt_act_entries m JOIN kitare_mgmt_act_bands b ON b.id = m.band_id "
             "WHERE m.on_calendar = 1 AND m.held_at BETWEEN %s AND %s ORDER BY m.held_at, m.id",
             'kitare_management.activities'),
            )
    # カレンダー台帳（2026-12-19）：アクティビティに結びつく日時（帯の「トップ」）と，結びつかない記録
    perms_a = act_perms()
    for r in q("SELECT d.*, b.name AS band_name FROM kitare_mgmt_act_dates d "
               "LEFT JOIN kitare_mgmt_act_bands b ON b.id = d.band_id WHERE d.at BETWEEN %s AND %s ORDER BY d.at, d.id",
               (start, end)):
        if r['band_id'] and r['band_id'] not in perms_a:
            continue
        h = r['at']
        own = (r['url'] or '').strip()
        free = not r['band_id']
        events.append({
            'kind': 'ledger' if free else 'activity', 'id': r['id'], 'top': True,
            'band': (r['label'] or '（見出しなし）') if free else (r['band_name'] or ''), 'band_id': r['band_id'],
            'note': '' if free else (r['label'] or '').strip(), 'memo': (r.get('memo') or '').strip(),
            'date': h.strftime('%Y-%m-%d'), 'time': h.strftime('%H:%M') if (h.hour or h.minute) else '',
            'sort': h.strftime('%Y-%m-%d %H:%M:%S'),
            'url': own or (url_for('.cal_ledger') + f"#c-{r['id']}" if free else act_band_url(r['band_name'])),
        })
    for kind, perms, sql, ep in srcs:
        for r in q(sql, (start, end)):
            if r['band_id'] not in perms:
                continue
            h = r['held_at']
            timed = bool(h.hour or h.minute)
            if ep:
                link = url_for(ep, m=r['id']) + f"#m-{r['id']}"
            else:
                link = act_band_url(r['band_name'])
            events.append({
                'kind': 'activity' if kind == 'activity_date' else kind, 'id': r['id'],
                'band': r['band_name'], 'band_id': r['band_id'], 'top': kind == 'activity_date',
                'note': (r['note'] or '').strip(),
                'date': h.strftime('%Y-%m-%d'), 'time': h.strftime('%H:%M') if timed else '',
                'sort': h.strftime('%Y-%m-%d %H:%M:%S'),
                'url': link,
            })
    events.sort(key=lambda e: (e['sort'], e['kind'], e['band']))
    return events


@bp.route('/calendar')
@login_required
def calendar_view():
    uid, role = _ctx()
    if not role:
        return _deny()
    return render_template('kitare_management/calendar.html', role=role, tab='calendar', kinds=CAL_KINDS)


# ── カレンダー台帳（2026-12-19）：カレンダーに出す日時を表で持つ．アクティビティの代表的な日時（訪問日など）と，
#   アクティビティに結びつかない記録（締切・行事など）．メモとリンクも持てる．会議台帳の回と，アクティビティの
#   記録のうち「カレンダーに出す」にしたものは，それぞれの台帳から出す（ここには持たない）．
#   見える：アクティビティに結びつくものはその帯を見られる人，結びつかないものは閲覧者全員．
#   直せる：アクティビティに結びつくものはその帯の編集者，結びつかないものは編集者と admin．
CAL_PERIODS = {'all': 'すべて', 'future': 'これから', 'fy': '今年度'}


def _cal_can_edit(band_id, role, perms):
    if band_id:
        return perms.get(band_id) == 'edit'
    return role in ('admin', 'editor') and not g.get('kmgmt_view')


def _cal_url_ok(u):
    return (not u) or u.startswith(('https://', 'http://', '/'))


@bp.route('/calendar/ledger')
@login_required
def cal_ledger():
    uid, role = _ctx()
    if not role:
        return _deny()
    perms = act_perms()
    period = request.args.get('period') if request.args.get('period') in CAL_PERIODS else 'all'
    band_f = parse_int(request.args.get('band'))
    word = (request.args.get('q') or '').strip()
    where, args = ['1=1'], []
    today = now_jst().replace(hour=0, minute=0, second=0, microsecond=0)
    if period == 'future':
        where.append('d.at >= %s'); args.append(today)
    elif period == 'fy':
        fy = current_fy()
        where.append('d.at BETWEEN %s AND %s')
        args += [datetime.datetime(fy, 4, 1), datetime.datetime(fy + 1, 3, 31, 23, 59, 59)]
    if band_f == 0 and request.args.get('band') == '0':
        where.append('d.band_id IS NULL')
    elif band_f:
        where.append('d.band_id = %s'); args.append(band_f)
    rows = []
    for r in q("SELECT d.*, b.name AS band_name FROM kitare_mgmt_act_dates d LEFT JOIN kitare_mgmt_act_bands b "
               "ON b.id = d.band_id WHERE " + ' AND '.join(where) + " ORDER BY d.at, d.id", tuple(args)):
        if r['band_id'] and r['band_id'] not in perms:
            continue
        hay = ' '.join([r['label'] or '', r.get('memo') or '', r['band_name'] or '', r.get('url') or ''])
        if word and word.lower() not in hay.lower():
            continue
        h = r['at']
        rows.append({'id': r['id'], 'at': h, 'date': h.strftime('%Y-%m-%d'), 'wd': '月火水木金土日'[h.weekday()],
                     'time': h.strftime('%H:%M') if (h.hour or h.minute) else '', 'label': r['label'] or '',
                     'memo': r.get('memo') or '', 'url': r.get('url') or '', 'band_id': r['band_id'],
                     'band_name': r['band_name'] or '', 'band_url': act_band_url(r['band_name']) if r['band_name'] else '',
                     'past': h < today, 'can_edit': _cal_can_edit(r['band_id'], role, perms)})
    bands_edit = [b for b in q("SELECT id, name FROM kitare_mgmt_act_bands ORDER BY priority, name")
                  if perms.get(b['id']) == 'edit']
    bands_all = [b for b in q("SELECT id, name FROM kitare_mgmt_act_bands ORDER BY priority, name") if b['id'] in perms]
    can_free = _cal_can_edit(None, role, perms)
    return render_template('kitare_management/cal_ledger.html', role=role, tab='calendar', rows=rows, periods=CAL_PERIODS,
                           period=period, band_f=request.args.get('band') or '', word=word, bands_edit=bands_edit,
                           bands_all=bands_all, can_free=can_free, can_add=bool(can_free or bands_edit),
                           edit_id=parse_int(request.args.get('edit')), back=request.full_path,
                           today=today.strftime('%Y-%m-%d'))


@bp.route('/calendar/ledger/save', methods=['POST'])
@login_required
def cal_ledger_save():
    uid, role = _ctx()
    f = request.form
    back = f.get('back') or url_for('.cal_ledger')
    if not back.startswith('/'):
        back = url_for('.cal_ledger')
    perms = act_perms()
    cid = parse_int(f.get('id'))
    old = q("SELECT * FROM kitare_mgmt_act_dates WHERE id = %s", (cid,), one=True) if cid else None
    if cid and not old:
        flash('その記録はもうありません', 'error'); return redirect(back)
    if old and not _cal_can_edit(old['band_id'], role, perms):
        return _deny('この記録を直す権限がありません')
    bid = parse_int(f.get('band_id')) or None
    if not _cal_can_edit(bid, role, perms):
        return _deny('そのアクティビティ（またはアクティビティなし）の記録を置く権限がありません')
    d = (f.get('date') or '').strip()
    t = (f.get('time') or '').strip()
    at = parse_datetime(d + (' ' + t if t else '')) if d else None
    if not at:
        flash('日付を入れてください', 'error'); return redirect(back)
    url = (f.get('url') or '').strip()[:1000]
    if not _cal_url_ok(url):
        flash('リンクは https:// で始まる URL か，このサイトの中のパス（/…）にしてください', 'error'); return redirect(back)
    label = (f.get('label') or '').strip()[:200] or None
    memo = (f.get('memo') or '').replace('\r\n', '\n').strip() or None
    if not bid and not label:
        flash('アクティビティに結びつかない記録には，見出しを入れてください', 'error'); return redirect(back)
    if bid and q("SELECT id FROM kitare_mgmt_act_dates WHERE band_id = %s AND at = %s AND id <> %s",
                 (bid, at, cid or 0), one=True):
        flash('そのアクティビティには同じ日時がもうあります', 'error'); return redirect(back)
    if old:
        x("UPDATE kitare_mgmt_act_dates SET band_id=%s, at=%s, label=%s, memo=%s, url=%s, updated_by=%s WHERE id=%s",
          (bid, at, label, memo, url or None, uid, cid))
        flash('直しました', 'ok')
    else:
        cid = x("INSERT INTO kitare_mgmt_act_dates (band_id, at, label, memo, url, updated_by, created_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s)", (bid, at, label, memo, url or None, uid, now_jst()))
        flash('足しました', 'ok')
    base = back.split('#')[0]
    base = _re.sub(r'([?&])edit=\d+&?', r'\1', base).rstrip('?&')
    return redirect(base + f'#c-{cid}')


@bp.route('/calendar/ledger/<int:cid>/delete', methods=['POST'])
@login_required
def cal_ledger_delete(cid):
    uid, role = _ctx()
    back = request.form.get('back') or url_for('.cal_ledger')
    if not back.startswith('/'):
        back = url_for('.cal_ledger')
    r = q("SELECT * FROM kitare_mgmt_act_dates WHERE id = %s", (cid,), one=True)
    if r:
        if not _cal_can_edit(r['band_id'], role, act_perms()):
            return _deny('この記録を消す権限がありません')
        x("DELETE FROM kitare_mgmt_act_dates WHERE id = %s", (cid,))
        flash('消しました', 'ok')
    return redirect(back.split('#')[0])


@bp.route('/artists')
@login_required
def artists_page():
    """アーティストたち（2026-12-19）：このサイトのアーティストアプリと，描ける作品の一覧"""
    uid, role = _ctx()
    if role not in ('admin', 'editor'):
        return _deny('アーティストたちは編集者と admin が見られます')
    arts = []
    for app_name, a in _artist_apps().items():
        arts.append({'app': app_name, 'name': a['name'], 'icon': a['icon'], 'description': a['description'],
                     'pieces': _artist_pieces(app_name)})
    return render_template('kitare_management/artists.html', role=role, tab='artists', arts=arts)


@bp.route('/calendar/events')
@login_required
def calendar_events():
    """?start=YYYY-MM-DD&end=YYYY-MM-DD（両端を含む）の記録を返す"""
    uid, role = _ctx()
    if not role:
        return jsonify({'success': False, 'error': 'forbidden'}), 403
    start = parse_datetime(request.args.get('start') or '')
    end = parse_datetime(request.args.get('end') or '')
    if not start or not end:
        return jsonify({'success': False, 'error': 'start と end を YYYY-MM-DD で指定してください'}), 400
    end = end.replace(hour=23, minute=59, second=59)
    if (end - start).days > 400:
        return jsonify({'success': False, 'error': '期間は400日以内にしてください'}), 400
    events = cal_events(start, end)
    return jsonify({'success': True, 'start': start.strftime('%Y-%m-%d'), 'end': end.strftime('%Y-%m-%d'),
                    'events': events})


@bp.route('/legacy')
@login_required
def legacy():
    """旧レガシー台帳の入口（ブックマーク・カード用）"""
    return redirect(url_for('.documents'))


def _registry_launchers():
    """アプシャが発行したアプリ一覧（fujinp/app_registry.json）から，ランチャ（カード）を
    1枚1行で返す．このサイトで URL に解決できないものは ok=False．
    戻り値: [{'key','app_name','label','icon','description','url','ok','section'}]"""
    from ..registry import load_registry
    reg = load_registry()
    sec_title = {sc.get('key'): sc.get('title') or sc.get('key') for sc in reg.get('sections', [])}
    sec_order = {sc.get('key'): sc.get('sort_order', 0) for sc in reg.get('sections', [])}
    out = []
    for a in reg.get('apps', []):
        if not a.get('enabled', True):
            continue
        for i, c in enumerate(a.get('launchers') or []):
            href, ok = _resolve_card({'link_kind': 'endpoint', 'endpoint': c.get('endpoint'),
                                      'params': c.get('params')})
            out.append({'key': f"{a.get('app_name')}#{i}", 'app_name': a.get('app_name') or '',
                        'label': c.get('label') or a.get('display_name') or a.get('app_name') or '',
                        'icon': c.get('icon') or a.get('icon') or '',
                        'description': c.get('description') or a.get('description') or '',
                        'url': href, 'ok': ok, 'section': sec_title.get(c.get('section'), c.get('section') or ''),
                        '_order': (sec_order.get(c.get('section'), 1e9), c.get('sort_order', 0),
                                   c.get('label') or '')})
    out.sort(key=lambda r: r['_order'])
    return out


@bp.route('/apps/pick')
@login_required
def apps_pick():
    """アプシャのアプリ一覧をチェックリストで出し，選んだものをアプリ台帳に取り込む"""
    uid, role = _ctx()
    if role not in ('admin', 'editor'):
        return _deny('アプリ台帳に取り込めるのは編集者だけです')
    try:
        rows = _registry_launchers()
    except Exception as e:
        logging.warning('kitare_management registry: %s', e)
        flash(f'アプシャのアプリ一覧を読めませんでした：{e}', 'error')
        return redirect(url_for('.apps'))
    have = {r['url'] for r in q("SELECT url FROM kitare_mgmt_apps") if r['url']}
    for r in rows:
        r['registered'] = r['ok'] and r['url'] in have
    return render_template('kitare_management/apps_pick.html', role=role, tab='apps', rows=rows,
                           n_new=sum(1 for r in rows if r['ok'] and not r['registered']))


@bp.route('/apps/pick', methods=['POST'])
@login_required
def apps_pick_save():
    uid, role = _ctx()
    if role not in ('admin', 'editor'):
        return _deny()
    chosen = set(request.form.getlist('key'))
    if not chosen:
        flash('取り込むアプリを選んでください', 'error')
        return redirect(url_for('.apps_pick'))
    have = {r['url'] for r in q("SELECT url FROM kitare_mgmt_apps") if r['url']}
    now, n, skipped = now_jst(), 0, 0
    for r in _registry_launchers():
        if r['key'] not in chosen:
            continue
        if not r['ok'] or r['url'] in have:
            skipped += 1
            continue
        x("INSERT INTO kitare_mgmt_apps (name, url, description, priority, updated_by, created_at, updated_at) "
          "VALUES (%s,%s,%s,%s,%s,%s,%s)",
          ((r['label'] or r['app_name'])[:255], r['url'], (r['description'] or '')[:1000] or None,
           Decimal('100.00'), uid, now, now))
        have.add(r['url'])
        n += 1
    flash(f'{n} 件をアプリ台帳に取り込みました' + (f'（{skipped} 件は登録済みか URL が無いので飛ばしました）' if skipped else ''),
          'ok')
    return redirect(url_for('.apps'))


@bp.route('/links/<kind>/save', methods=['POST'])
@login_required
def link_save(kind):
    uid, role = _ctx()
    if role not in ('admin', 'editor'):
        return _deny()
    if kind not in LINK_LEDGERS:
        abort(404)
    L = LINK_LEDGERS[kind]
    back = url_for('.' + kind)
    f = request.form
    lid = parse_int(f.get('id'))
    name = (f.get('name') or '').strip()
    url = clean_url(f.get('url'))
    if not name or not url:
        flash('名称と URL（http(s):// か / で始まるもの）を入れてください', 'error')
        return redirect(url_for('.' + kind, edit=lid) if lid else back)
    now = now_jst()
    vals = (name[:255], url, (f.get('description') or '').strip()[:1000] or None,
            parse_priority(f.get('priority')), uid)
    if lid:
        x(f"UPDATE `{L['table']}` SET name=%s, url=%s, description=%s, priority=%s, updated_by=%s, updated_at=%s "
          f"WHERE id=%s", vals + (now, lid))
    else:
        x(f"INSERT INTO `{L['table']}` (name, url, description, priority, updated_by, created_at, updated_at) "
          f"VALUES (%s,%s,%s,%s,%s,%s,%s)", vals + (now, now))
    flash('保存しました', 'ok')
    return redirect(back)


@bp.route('/links/<kind>/<int:lid>/delete', methods=['POST'])
@login_required
def link_delete(kind, lid):
    uid, role = _ctx()
    if role not in ('admin', 'editor'):
        return _deny()
    if kind not in LINK_LEDGERS:
        abort(404)
    x(f"DELETE FROM `{LINK_LEDGERS[kind]['table']}` WHERE id = %s", (lid,))
    flash('削除しました', 'ok')
    return redirect(url_for('.' + kind))


# ────────────────────────────────────────────
# アクティビティ台帳（帯）
#   帯＝アクティビティ1つ（市民講座・連携事業など）．記録はその帯に連なり，ここが正本になる．
#   1件は 日時・原本の URL・備考・本文（MD）・回（round_no）・代表（is_rep）．
#   表は kitare_mgmt_act_bands／_act_band_access／_act_entries．
#   2026-12-20 から画面は「とりまとめ」と「台帳」の2タブ（下の「アクティビティ台帳の組み替え」を参照）．
#   権限・確認ビュー・JSON 入出力の扱いも会議台帳と同じ（export_type は kitare_management_activity_bands）．




def act_perms():
    """{帯 id: 'edit' | 'view'}．1リクエストに1回だけ数える"""
    if hasattr(g, 'kmgmt_act_perms'):
        return g.kmgmt_act_perms
    uid, role = _ctx()
    out = {}
    if is_setting_admin():
        out = {b['id']: 'edit' for b in q("SELECT id FROM kitare_mgmt_act_bands")}
    elif g.kmgmt_view and g.kmgmt_view.get('all'):
        out = {b['id']: 'view' for b in q("SELECT id FROM kitare_mgmt_act_bands")}
    elif role:
        v = g.kmgmt_view
        cat = None if v else _category(uid)
        cache = {}

        def hit(kind, name):
            if v:
                return v['principal_kind'] == kind and v['principal_name'] == name
            if kind == 'category':
                return cat is not None and cat == name
            if name not in cache:
                cache[name] = _in_group(uid, name)
            return cache[name]
        for a in q("SELECT band_id, principal_kind, principal_name, can_edit FROM kitare_mgmt_act_band_access"):
            if hit(a['principal_kind'], a['principal_name']):
                if a['can_edit']:
                    out[a['band_id']] = 'edit'
                else:
                    out.setdefault(a['band_id'], 'view')
    g.kmgmt_act_perms = out
    return out


def act_bands_visible():
    perms = act_perms()
    rows = q("SELECT b.id, b.name, b.priority, COUNT(m.id) AS n FROM kitare_mgmt_act_bands b "
             "LEFT JOIN kitare_mgmt_act_entries m ON m.band_id = b.id GROUP BY b.id, b.name, b.priority "
             "ORDER BY b.priority, b.id")
    return [{'id': r['id'], 'name': r['name'], 'n': r['n'], 'perm': perms[r['id']]}
            for r in rows if r['id'] in perms]


def _act_dict(r, render=True):
    d = {'id': r['id'], 'band_id': r['band_id'], 'held_at': r['held_at'], 'held_label': held_label(r['held_at']),
         'on_calendar': bool(r.get('on_calendar')),
         'held_input': (r['held_at'].strftime('%Y-%m-%dT%H:%M:%S' if r['held_at'].second else '%Y-%m-%dT%H:%M')
                        if r['held_at'] else ''),
         'fy': fy_of(r['held_at']) if r['held_at'] else None, 'source_url': r.get('source_url') or '',
         'note': r.get('note') or '',
         'body_md': r.get('body_md') or '', 'chars': len(r.get('body_md') or ''),
         'updated_at': s_ts(r.get('updated_at'))}
    if render:
        from markdown_converter import process_markdown_for_preview
        d['body_html'] = process_markdown_for_preview(d['body_md']) if d['body_md'] else ''
    return d


def act_entries_of(bid, render=True):
    """帯の全回：年度は新しい順，年度の中は開催日時の古い順（ふぁいんだと同じ）"""
    cols = "*" if render else "id, band_id, held_at, source_url, note, updated_at, body_md"
    rows = q(f"SELECT {cols} FROM kitare_mgmt_act_entries WHERE band_id = %s ORDER BY held_at, id", (bid,))
    out = [_act_dict(r, render) for r in rows]
    out.sort(key=lambda m: (-(m['fy'] or 0), m['held_at'], m['id']))
    return out


def _act_band(bid):
    return q("SELECT * FROM kitare_mgmt_act_bands WHERE id = %s", (bid,), one=True) if bid else None


# アクティビティの ID：帯の名称から引ける URL（/kitare_management/activities?a=名称）．
# サイトが変わっても，取り込み直して帯の番号が変わっても同じものを指す．
# 「概要と関係」（about_md）にこの URL へのリンクを書くと関係になり，相手の側には「参照元」として出る．
_ACT_LINK_RE = _re.compile(r'/kitare_management/activities\?a=([^)\s"\'<>#&]+)')


def act_band_url(name, external=False):
    return url_for('kitare_management.activities', a=name, _external=external)


def act_linked_names(md):
    from urllib.parse import unquote_plus
    return [unquote_plus(m.group(1)) for m in _ACT_LINK_RE.finditer(md or '')]


def _act_about(band):
    """帯の頭に出すもの：ID の URL，概要と関係（MD），参照元（他の帯の概要からのリンク）"""
    if not band:
        return None
    from markdown_converter import process_markdown_for_preview
    md = band.get('about_md') or ''
    own = set(act_linked_names(md))
    perms = act_perms()
    back = []
    for r in q("SELECT id, name, about_md FROM kitare_mgmt_act_bands WHERE id <> %s AND about_md LIKE %s "
               "ORDER BY priority, id", (band['id'], '%activities?a=%')):
        if r['id'] in perms and r['name'] not in own and band['name'] in act_linked_names(r['about_md']):
            back.append({'name': r['name'], 'url': act_band_url(r['name'])})
    from urllib.parse import unquote
    names = [r['name'] for r in q("SELECT id, name FROM kitare_mgmt_act_bands ORDER BY priority, id")
             if r['id'] in perms and r['id'] != band['id']]
    return {'names': names, 'url': act_band_url(band['name']), 'url_full': unquote(act_band_url(band['name'], True)),
            'html': process_markdown_for_preview(md) if md else '', 'backlinks': back}


# ── 2026-12-20 アクティビティ台帳の組み替え ──
#   3列の画面（帯の一覧｜日時の目次｜通し読み）は解体し，「台帳」と「とりまとめ」の2タブにした．
#   索引は アクティビティ（帯）＞ 年度 ＞ 第XX回．
#     ・年度は開催日（開始日）held_at から決まる（4月はじまり）
#     ・回は記録ごとの round_no（0＝全体．空＝まだ回に入れていない）
#     ・1つの回に記録はいくつあってもよく，そのうち1件に代表の印（is_rep）を付ける（回に1件）
#   台帳：1記録1行の表と「回の一覧」．回・代表・カレンダーもここで直す．代表の無い回はその場で代表を作れる．
#   とりまとめ：アクティビティと XX年度～YY年度で絞って代表だけを年度・回の順に並べ，
#              代表を選ぶとその回（YY年度の第XX回）の記録だけを通し読みで出す．
#   /activities?a=名称（アクティビティの ID）と ?b=…&m=…（記録を指す）は，とりまとめで受ける．

ACT_FY_FROM, ACT_FY_TO = 2016, 2026


def round_label(n):
    if n is None:
        return '回なし'
    return '全体' if n == 0 else f'第{n}回'


def act_dates_of(bid):
    return [{'id': r['id'], 'at': r['at'], 'label': r['label'] or '', 'at_label': held_label(r['at']),
             'memo': r.get('memo') or '', 'url': r.get('url') or '',
             'date': r['at'].strftime('%Y-%m-%d'),
             'time': r['at'].strftime('%H:%M') if (r['at'].hour or r['at'].minute) else ''}
            for r in q("SELECT * FROM kitare_mgmt_act_dates WHERE band_id = %s ORDER BY at, id", (bid,))]


def _act_row(mid):
    return q("SELECT * FROM kitare_mgmt_act_entries WHERE id = %s", (mid,), one=True)


def _act_entries_all(band_ids, render=False):
    """見られる帯の記録を全部（_act_dict に round_no・is_rep・band_name を足して）"""
    if not band_ids:
        return []
    names = {r['id']: r['name'] for r in q("SELECT id, name FROM kitare_mgmt_act_bands")}
    ph = ','.join(['%s'] * len(band_ids))
    out = []
    for r in q(f"SELECT * FROM kitare_mgmt_act_entries WHERE band_id IN ({ph}) ORDER BY held_at, id", tuple(band_ids)):
        d = _act_dict(r, render)
        d['round_no'] = r.get('round_no')
        d['round_label'] = round_label(r.get('round_no'))
        d['is_rep'] = bool(r.get('is_rep'))
        d['band_name'] = names.get(r['band_id'], '')
        out.append(d)
    return out


def _rounds_of(entries):
    """記録の列から「回」を組む．キーは (帯, 年度, 回)．回なしの記録は入らない"""
    rounds = {}
    for e in entries:
        if e['round_no'] is None:
            continue
        k = (e['band_id'], e['fy'], e['round_no'])
        r = rounds.setdefault(k, {'band_id': e['band_id'], 'band_name': e['band_name'], 'fy': e['fy'],
                                  'round_no': e['round_no'], 'label': round_label(e['round_no']),
                                  'rep': None, 'n': 0, 'first_at': e['held_at'], 'reps': 0})
        r['n'] += 1
        if e['is_rep']:
            r['reps'] += 1
            if r['rep'] is None:
                r['rep'] = e
        if e['held_at'] < r['first_at']:
            r['first_at'] = e['held_at']
    return rounds


def _round_key_str(bid, fy, rno):
    return f'{bid}-{fy}-{rno}'


def _parse_round_key(s):
    try:
        a, b, c = (int(v) for v in (s or '').split('-'))
        return a, b, c
    except (TypeError, ValueError):
        return None


def _act_set_rep(mid):
    """mid をその回の代表にし，同じ回のほかの代表の印を外す"""
    r = _act_row(mid)
    if not r or r.get('round_no') is None:
        return
    fy = fy_of(r['held_at'])
    for o in q("SELECT id, held_at FROM kitare_mgmt_act_entries WHERE band_id = %s AND round_no = %s AND is_rep = 1 "
               "AND id <> %s", (r['band_id'], r['round_no'], mid)):
        if fy_of(o['held_at']) == fy:
            x("UPDATE kitare_mgmt_act_entries SET is_rep = 0 WHERE id = %s", (o['id'],))
    x("UPDATE kitare_mgmt_act_entries SET is_rep = 1 WHERE id = %s", (mid,))


def _act_write(f, uid):
    """台帳から1件を書く．id があれば上書き，無ければ追加．帯も移せる（移す先も編集できる帯に限る）．
       返り値は {'ok': True, 'id', 'band_id'} か {'ok': False, 'error', 'status'}"""
    perms = act_perms()
    mid = parse_int(f.get('id'))
    cur = _act_row(mid) if mid else None
    if mid and not cur:
        return {'ok': False, 'error': 'この記録は見つかりません', 'status': 404}
    if cur and perms.get(cur['band_id']) != 'edit':
        return {'ok': False, 'error': 'このアクティビティを直す権限がありません', 'status': 403}
    bid = parse_int(f.get('band_id')) or (cur['band_id'] if cur else None)
    if perms.get(bid) != 'edit':
        return {'ok': False, 'error': 'そのアクティビティに書く権限がありません', 'status': 403}
    held = parse_datetime(f.get('held_at'))
    if not held:
        return {'ok': False, 'error': '開催日時（開始日）を入れてください', 'status': 200}
    raw_url = (f.get('source_url') or '').strip()
    url = clean_url(raw_url)
    if raw_url and not url:
        return {'ok': False, 'error': '原本の URL は https:// か / で始まる形で書いてください', 'status': 200}
    rraw = (f.get('round_no') or '').strip()
    if rraw in ('全体', '全'):
        rraw = '0'
    rno = parse_int(rraw) if rraw != '' else None
    if rraw != '' and (rno is None or rno < 0):
        return {'ok': False, 'error': '回は 0（全体）以上の整数で入れてください（空なら回なし）', 'status': 200}
    is_rep = 1 if (f.get('is_rep') and rno is not None) else 0
    body = (f.get('body_md') or '').replace('\r\n', '\n') if 'body_md' in f else (cur.get('body_md') if cur else None)
    note = (f.get('note') or '').strip()[:500] or None
    on_cal = 1 if f.get('on_calendar') else 0
    now = now_jst()
    if cur:
        if (f.get('updated_at') or '') != s_ts(cur['updated_at']):
            return {'ok': False, 'status': 200, 'error': '開いたあとで，ほかの人がこの記録を書き換えました．'
                                                        '書いた内容を写してから「取消」で読み直してください'}
        x("UPDATE kitare_mgmt_act_entries SET band_id=%s, held_at=%s, source_url=%s, note=%s, body_md=%s, "
          "on_calendar=%s, round_no=%s, is_rep=%s, updated_by=%s, updated_at=%s WHERE id=%s",
          (bid, held, url, note, body or None, on_cal, rno, 0, uid, now, mid))
    else:
        mid = x("INSERT INTO kitare_mgmt_act_entries (band_id, held_at, source_url, note, body_md, on_calendar, "
                "round_no, is_rep, updated_by, created_at, updated_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (bid, held, url, note, body or None, on_cal, rno, 0, uid, now, now))
    if is_rep:
        _act_set_rep(mid)
    return {'ok': True, 'id': mid, 'band_id': bid}


# ── とりまとめ ──

@bp.route('/activities')
@login_required
def activities():
    """とりまとめ：アクティビティごとに代表を年度・回の順に並べ，選んだ回の記録だけを通し読みで出す"""
    uid, role = _ctx()
    if not role:
        return _deny()
    bands = act_bands_visible()
    perms = act_perms()
    bid = parse_int(request.args.get('b'))
    aname = (request.args.get('a') or '').strip()
    if aname and not bid:
        r = q("SELECT id FROM kitare_mgmt_act_bands WHERE name = %s", (aname,), one=True)
        bid = r['id'] if r else None
        if not r:
            flash(f'アクティビティ「{aname}」はまだありません', 'error')
    fy_from = _fy_arg('fy_from', ACT_FY_FROM)
    fy_to = _fy_arg('fy_to', ACT_FY_TO)
    sel = _parse_round_key(request.args.get('r'))
    mid = parse_int(request.args.get('m'))
    if mid:
        t = _act_row(mid)
        if t and t['band_id'] in perms:
            if t.get('round_no') is None:
                # 回に入っていない記録はとりまとめに出ないので，台帳のその行へ
                return redirect(url_for('.act_ledger', b=t['band_id'], edit=mid) + f'#r-{mid}')
            bid = bid or t['band_id']
            sel = (t['band_id'], fy_of(t['held_at']), t['round_no'])
    if bid not in perms:
        bid = None
    if sel:
        if fy_from and sel[1] < fy_from:
            fy_from = sel[1]
        if fy_to and sel[1] > fy_to:
            fy_to = sel[1]
    if fy_from and fy_to and fy_from > fy_to:
        fy_from, fy_to = fy_to, fy_from
    ids = [bid] if bid else list(perms.keys())
    entries = _act_entries_all(ids)
    rounds = _rounds_of(entries)
    reps = [r for r in rounds.values() if r['rep'] and (not fy_from or r['fy'] >= fy_from) and (not fy_to or r['fy'] <= fy_to)]
    # アクティビティ（設定の並び順）＞ 年度 ＞ 回 の入れ子にする（2026-12-22）
    order = {b['id']: i for i, b in enumerate(bands)}
    reps.sort(key=lambda r: (order.get(r['band_id'], len(order)), r['band_id'], r['fy'], r['round_no']))
    groups = []
    for r in reps:
        r['key'] = _round_key_str(r['band_id'], r['fy'], r['round_no'])
        # 備考が「全体」「第3回」で始まるときは，左の回の表示と重なるので省く
        note = r['rep']['note'] or ''
        rest = note[len(r['label']):].strip() if note.startswith(r['label']) else note
        r['note_show'] = rest or note
        if not groups or groups[-1]['id'] != r['band_id']:
            groups.append({'id': r['band_id'], 'name': r['band_name'], 'n': 0, 'years': []})
        g = groups[-1]
        g['n'] += 1
        if not g['years'] or g['years'][-1]['fy'] != r['fy']:
            g['years'].append({'fy': r['fy'], 'rounds': []})
        g['years'][-1]['rounds'].append(r)
    unrep = sum(1 for r in rounds.values() if not r['rep'])
    no_round = sum(1 for e in entries if e['round_no'] is None)
    cur_round, stream = None, []
    if sel and sel in rounds and sel[0] in perms:
        cur_round = rounds[sel]
        cur_round['key'] = _round_key_str(*sel)
        stream = [e for e in _act_entries_all([sel[0]], render=True)
                  if e['round_no'] == sel[2] and e['fy'] == sel[1]]
        stream.sort(key=lambda e: (not e['is_rep'], e['held_at'], e['id']))
    band = _act_band(bid) if bid else (_act_band(cur_round['band_id']) if cur_round else None)
    return render_template('kitare_management/act_summary.html', role=role, tab='activities', bands=bands,
                           band=_act_band(bid) if bid else None, about=_act_about(band) if band else None,
                           reps=reps, groups=groups, unrep=unrep, no_round=no_round, cur=cur_round, stream=stream,
                           fy_from=fy_from, fy_to=fy_to, setting_admin=is_setting_admin())


# ── 台帳 ──

@bp.route('/activities/ledger')
@login_required
def act_ledger():
    uid, role = _ctx()
    if not role:
        return _deny()
    perms = act_perms()
    bands = act_bands_visible()
    band_f = parse_int(request.args.get('b'))
    if band_f not in perms:
        band_f = None
    fy_f = parse_int(request.args.get('fy'))
    only = request.args.get('only') or ''          # '' / 'noround'（回なし） / 'norep'（代表の無い回）
    word = (request.args.get('q') or '').strip()
    entries = _act_entries_all([band_f] if band_f else list(perms.keys()))
    fys = sorted({e['fy'] for e in entries if e['fy']}, reverse=True)
    rounds = _rounds_of(entries)
    norep_keys = {k for k, r in rounds.items() if not r['rep']}
    rows = []
    for e in sorted(entries, key=lambda e: (e['held_at'], e['id']), reverse=True):
        if fy_f and e['fy'] != fy_f:
            continue
        if only == 'noround' and e['round_no'] is not None:
            continue
        if only == 'norep' and (e['band_id'], e['fy'], e['round_no']) not in norep_keys:
            continue
        if word:
            hay = ' '.join([e['band_name'], e['held_label'], e['note'], e['source_url'], e['body_md'], e['round_label']])
            if word.lower() not in hay.lower():
                continue
        e['can_edit'] = perms.get(e['band_id']) == 'edit'
        e['head'] = _plain_head(e['body_md'])
        rows.append(e)
    rlist = [r for r in rounds.values() if (not fy_f or r['fy'] == fy_f) and (only != 'norep' or not r['rep'])]
    rlist.sort(key=lambda r: (-r['fy'], r['band_name'], r['round_no']))
    for r in rlist:
        r['key'] = _round_key_str(r['band_id'], r['fy'], r['round_no'])
        r['can_edit'] = perms.get(r['band_id']) == 'edit'
        r['default_at'] = r['first_at'].strftime('%Y-%m-%dT%H:%M')
    bands_edit = [b for b in bands if b['perm'] == 'edit']
    return render_template('kitare_management/act_ledger.html', role=role, tab='activities', rows=rows,
                           rounds=rlist, bands=bands, bands_edit=bands_edit, band_f=band_f, fy_f=fy_f, fys=fys,
                           only=only, word=word, edit_id=parse_int(request.args.get('edit')),
                           n_noround=sum(1 for e in entries if e['round_no'] is None), n_norep=len(norep_keys),
                           back=request.full_path.rstrip('?'), setting_admin=is_setting_admin())


@bp.route('/activities/ledger/save', methods=['POST'])
@login_required
def act_ledger_save():
    uid, role = _ctx()
    back = _ledger_back(url_for('.act_ledger'))
    r = _act_write(request.form, uid)
    if not r['ok']:
        if r.get('status') in (403, 404):
            return _deny(r['error'])
        flash(r['error'], 'error')
        return redirect(back)
    flash('保存しました' if request.form.get('id') else '足しました', 'ok')
    base = _ledger_clean(back)
    base = _re.sub(r'([?&])b=\d+', lambda m_: f"{m_.group(1)}b={r['band_id']}", base)
    return redirect(base + f"#r-{r['id']}")


@bp.route('/activities/ledger/<int:mid>/rep', methods=['POST'])
@login_required
def act_ledger_rep(mid):
    """代表の印を付ける（その回のほかの代表は外す）．on=0 で外す"""
    uid, role = _ctx()
    back = _ledger_back(url_for('.act_ledger'))
    r = _act_row(mid)
    if not r:
        abort(404)
    if act_perms().get(r['band_id']) != 'edit':
        return _deny('このアクティビティを直す権限がありません')
    if request.form.get('on') == '0':
        x("UPDATE kitare_mgmt_act_entries SET is_rep = 0 WHERE id = %s", (mid,))
    elif r.get('round_no') is None:
        flash('回に入っていない記録は代表にできません．先に回を入れてください', 'error')
    else:
        _act_set_rep(mid)
    return redirect(_ledger_clean(back) + f'#r-{mid}')


@bp.route('/activities/ledger/rep_new', methods=['POST'])
@login_required
def act_ledger_rep_new():
    """代表の無い回に，その場で代表の記録を作る"""
    uid, role = _ctx()
    back = _ledger_back(url_for('.act_ledger'))
    f = request.form
    key = _parse_round_key(f.get('round'))
    if not key:
        abort(400)
    bid, fy, rno = key
    if act_perms().get(bid) != 'edit':
        return _deny('このアクティビティを直す権限がありません')
    held = parse_datetime(f.get('held_at'))
    if not held:
        flash('開催日時（開始日）を入れてください', 'error')
        return redirect(back)
    if fy_of(held) != fy:
        flash(f'{fy}年度の回なので，開催日時は {fy}年4月1日～{fy + 1}年3月31日 の中で入れてください', 'error')
        return redirect(back)
    band = _act_band(bid)
    note = (f.get('note') or '').strip()[:500] or f'{fy}年度 {round_label(rno)} {band["name"] if band else ""}'.strip()
    now = now_jst()
    mid = x("INSERT INTO kitare_mgmt_act_entries (band_id, held_at, source_url, note, body_md, on_calendar, round_no, "
            "is_rep, updated_by, created_at, updated_at) VALUES (%s,%s,NULL,%s,NULL,0,%s,0,%s,%s,%s)",
            (bid, held, note, rno, uid, now, now))
    _act_set_rep(mid)
    flash(f'{fy}年度 {round_label(rno)} の代表を作りました．本文は「直す」で書けます', 'ok')
    return redirect(_ledger_clean(back) + f'#r-{mid}')


@bp.route('/activities/ledger/<int:mid>/delete', methods=['POST'])
@login_required
def act_ledger_delete(mid):
    uid, role = _ctx()
    back = _ledger_back(url_for('.act_ledger'))
    r = _act_row(mid)
    if r:
        if act_perms().get(r['band_id']) != 'edit':
            return _deny('このアクティビティを直す権限がありません')
        x("DELETE FROM kitare_mgmt_act_entries WHERE id = %s", (mid,))
        flash('消しました', 'ok')
    return redirect(_ledger_clean(back))


@bp.route('/activities/ledger/item/<int:mid>')
@login_required
def act_ledger_item(mid):
    """記録への参照 URL：その記録の帯と年度で絞った台帳を開き，その行へ送る"""
    uid, role = _ctx()
    r = _act_row(mid)
    if not role or not r or r['band_id'] not in act_perms():
        abort(404)
    return redirect(url_for('.act_ledger', b=r['band_id'], fy=fy_of(r['held_at'])) + f'#r-{mid}')


@bp.route('/activities/dates/fill', methods=['POST'])
@login_required
def act_dates_fill():
    """日時を1つも持たない帯に，最初の記録の日（日付だけ）を入れる．何度押しても，日時のある帯には触らない"""
    uid, role = _ctx()
    d = _require_setting_admin()
    if d:
        return d
    rows = q("SELECT b.id, MIN(e.held_at) AS first_at FROM kitare_mgmt_act_bands b "
             "JOIN kitare_mgmt_act_entries e ON e.band_id = b.id "
             "WHERE NOT EXISTS (SELECT 1 FROM kitare_mgmt_act_dates d WHERE d.band_id = b.id) GROUP BY b.id")
    now = now_jst()
    for r in rows:
        day = r['first_at'].replace(hour=0, minute=0, second=0, microsecond=0)
        x("INSERT INTO kitare_mgmt_act_dates (band_id, at, label, updated_by, created_at) VALUES (%s,%s,%s,%s,%s)",
          (r['id'], day, '最初の記録の日', uid, now))
    n_empty = q("SELECT COUNT(*) AS n FROM kitare_mgmt_act_bands b WHERE NOT EXISTS "
                "(SELECT 1 FROM kitare_mgmt_act_dates d WHERE d.band_id = b.id)", one=True)['n']
    flash(f'{len(rows)} の帯に最初の記録の日を入れました．'
          + (f'記録が1件もない {n_empty} の帯は日時なしのままです．' if n_empty else ''), 'ok')
    return redirect(url_for('.act_settings'))


@bp.route('/activities/settings')
@login_required
def act_settings():
    uid, role = _ctx()
    d = _require_setting_admin()
    if d:
        return d
    rows = q("SELECT b.id, b.name, b.priority, b.about_md, COUNT(m.id) AS n FROM kitare_mgmt_act_bands b "
             "LEFT JOIN kitare_mgmt_act_entries m ON m.band_id = b.id GROUP BY b.id, b.name, b.priority, b.about_md "
             "ORDER BY b.priority, b.id")
    acc = {}
    for a in q("SELECT * FROM kitare_mgmt_act_band_access ORDER BY can_edit DESC, principal_kind, principal_name"):
        acc.setdefault(a['band_id'], []).append(a)
    bands = [{'id': r['id'], 'name': r['name'], 'priority': s_num(r['priority']), 'n': r['n'],
              'about_md': r['about_md'] or '', 'url': act_band_url(r['name']),
              'access': acc.get(r['id'], [])} for r in rows]
    try:
        cats = sorted(r['category'] for r in q("SELECT DISTINCT category FROM users") if r['category']
                      and r['category'] != 'admin')
    except Exception:
        cats = []
    groups = sorted({GROUP_BUSINESS, GROUP_COMMITTEE, GROUP_CHAIR, GROUP_EDITOR}
                    | {a['principal_name'] for lst in acc.values() for a in lst if a['principal_kind'] == 'group'}
                    | {v['principal_name'] for v in q("SELECT principal_name FROM kitare_mgmt_views "
                                                       "WHERE principal_kind = 'group'")})
    return render_template('kitare_management/act_settings.html', role=role, tab='activities', bands=bands,
                           kinds=BAND_KINDS, cats=cats, groups=groups, edit_id=parse_int(request.args.get('edit')))


@bp.route('/activities/bands/save', methods=['POST'])
@login_required
def act_band_save():
    uid, role = _ctx()
    d = _require_setting_admin()
    if d:
        return d
    f = request.form
    bid = parse_int(f.get('id'))
    name = (f.get('name') or '').strip()[:200]
    if not name:
        flash('帯の名称を入れてください', 'error')
        return redirect(url_for('.act_settings'))
    now = now_jst()
    try:
        about = (f.get('about_md') or '').strip() or None
        if bid:
            if 'about_md' in f:
                x("UPDATE kitare_mgmt_act_bands SET name=%s, priority=%s, about_md=%s, updated_by=%s, updated_at=%s "
                  "WHERE id=%s", (name, parse_priority(f.get('priority')), about, uid, now, bid))
            else:
                x("UPDATE kitare_mgmt_act_bands SET name=%s, priority=%s, updated_by=%s, updated_at=%s WHERE id=%s",
                  (name, parse_priority(f.get('priority')), uid, now, bid))
        else:
            x("INSERT INTO kitare_mgmt_act_bands (name, priority, about_md, updated_by, created_at, updated_at) "
              "VALUES (%s,%s,%s,%s,%s,%s)", (name, parse_priority(f.get('priority')), about, uid, now, now))
        flash('帯を保存しました', 'ok')
    except mysql.connector.IntegrityError:
        flash(f'帯「{name}」は既にあります', 'error')
    return redirect(url_for('.act_settings'))


@bp.route('/activities/bands/<int:bid>/delete', methods=['POST'])
@login_required
def act_band_delete(bid):
    uid, role = _ctx()
    d = _require_setting_admin()
    if d:
        return d
    b = _act_band(bid)
    if not b:
        abort(404)
    n = q("SELECT COUNT(*) AS n FROM kitare_mgmt_act_entries WHERE band_id = %s", (bid,), one=True)['n']
    x("DELETE FROM kitare_mgmt_act_entries WHERE band_id = %s", (bid,))
    x("DELETE FROM kitare_mgmt_act_band_access WHERE band_id = %s", (bid,))
    x("DELETE FROM kitare_mgmt_act_dates WHERE band_id = %s", (bid,))
    x("DELETE FROM kitare_mgmt_act_bands WHERE id = %s", (bid,))
    flash(f'帯「{b["name"]}」を削除しました（記録 {n} 件も消しました）', 'ok')
    return redirect(url_for('.act_settings'))


@bp.route('/activities/bands/<int:bid>/access', methods=['POST'])
@login_required
def act_access_add(bid):
    uid, role = _ctx()
    d = _require_setting_admin()
    if d:
        return d
    f = request.form
    kind = 'category' if f.get('principal_kind') == 'category' else 'group'
    name = (f.get('principal_name') or '').strip()[:128]
    if not _act_band(bid) or not name:
        flash('ユーザグループ名またはカテゴリ名を入れてください', 'error')
        return redirect(url_for('.act_settings'))
    can_edit = 1 if f.get('can_edit') == '1' else 0
    x("INSERT INTO kitare_mgmt_act_band_access (band_id, principal_kind, principal_name, can_edit) VALUES (%s,%s,%s,%s) "
      "ON DUPLICATE KEY UPDATE can_edit = VALUES(can_edit)", (bid, kind, name, can_edit))
    flash('権限を保存しました', 'ok')
    return redirect(url_for('.act_settings') + f'#band-{bid}')


@bp.route('/activities/access/<int:aid>/delete', methods=['POST'])
@login_required
def act_access_delete(aid):
    uid, role = _ctx()
    d = _require_setting_admin()
    if d:
        return d
    a = q("SELECT band_id FROM kitare_mgmt_act_band_access WHERE id = %s", (aid,), one=True)
    x("DELETE FROM kitare_mgmt_act_band_access WHERE id = %s", (aid,))
    return redirect(url_for('.act_settings') + (f"#band-{a['band_id']}" if a else ''))


# ── アクティビティ台帳の JSON 入出力（admin・設定ビュー） ──
#   形式（export_type = kitare_management_activity_bands, format_version = 1）:
#   {"bands": [{"name": 帯の名称, "priority": 数（任意）,
#               "access": [{"kind": "group"|"category", "name": 名前, "edit": true|false}]（任意．書けば置き換え）,
#               "minutes": [{"held_at": "YYYY-MM-DD HH:MM"（日付だけも可）, "source_url": URL（任意）,
#                            "note": 備考（任意）, "body_md": 本文 MD（任意）}]（任意）}]}
#   帯は名称で照合し，無ければ作る．回は（帯，開催日時）で照合し，あれば書かれている項目だけ上書き，
#   無ければ足す．消すことはしない．誤りが1つでもあれば何も書かない．

ACT_EXPORT_TYPE = 'kitare_management_activity_bands'


@bp.route('/activities/export')
@login_required
def act_export():
    uid, role = _ctx()
    d = _require_setting_admin()
    if d:
        return d
    bid = parse_int(request.args.get('b'))
    bands = q("SELECT * FROM kitare_mgmt_act_bands" + (" WHERE id = %s" if bid else "") + " ORDER BY priority, id",
              (bid,) if bid else ())
    out = {'export_type': ACT_EXPORT_TYPE, 'format_version': 1, 'exported_at': s_dt(now_jst()), 'bands': []}
    for b in bands:
        acc = q("SELECT principal_kind, principal_name, can_edit FROM kitare_mgmt_act_band_access WHERE band_id = %s "
                "ORDER BY id", (b['id'],))
        mins = q("SELECT held_at, source_url, note, body_md, on_calendar, round_no, is_rep "
                 "FROM kitare_mgmt_act_entries WHERE band_id = %s "
                 "ORDER BY held_at, id", (b['id'],))
        out['bands'].append({
            'name': b['name'], 'priority': float(b['priority']), 'about_md': b.get('about_md'),
            'dates': [{'at': s_ts(d['at']), 'label': d['label'] or None} for d in act_dates_of(b['id'])],
            'access': [{'kind': a['principal_kind'], 'name': a['principal_name'], 'edit': bool(a['can_edit'])}
                       for a in acc],
            'minutes': [{'held_at': s_ts(m['held_at']), 'source_url': m['source_url'], 'note': m['note'],
                         'on_calendar': bool(m.get('on_calendar')), 'round_no': m.get('round_no'),
                         'is_rep': bool(m.get('is_rep')), 'body_md': m['body_md']} for m in mins]})
    body = json.dumps(out, ensure_ascii=False, indent=1)
    fn = f"kitare_activities_{'band' + str(bid) if bid else 'all'}_{now_jst().strftime('%Y%m%d_%H%M%S')}.json"
    return Response(body, mimetype='application/json', headers={'Content-Disposition': f'attachment; filename={fn}'})


def _parse_act_doc(doc):
    """取り込む JSON を検査して [(帯の値, access か None, [回…])] にする．誤りは errors に"""
    errors, plan = [], []
    bands = doc.get('bands') if isinstance(doc, dict) else None
    if isinstance(doc, dict) and doc.get('export_type') not in (None, ACT_EXPORT_TYPE):
        errors.append(f"export_type が {ACT_EXPORT_TYPE} ではありません")
    if not isinstance(bands, list):
        return plan, errors + ['bands（帯の配列）が見つかりません']
    names = set()
    for i, b in enumerate(bands, 1):
        at = f'{i}番目の帯'
        if not isinstance(b, dict):
            errors.append(f'{at}：オブジェクトではありません'); continue
        name = str(b.get('name') or '').strip()
        if not name or len(name) > 200:
            errors.append(f'{at}：name（帯の名称，200文字まで）が要ります'); continue
        if name in names:
            errors.append(f'{at}：帯「{name}」がファイルの中で重なっています'); continue
        names.add(name)
        at = f'帯「{name}」'
        vals = {'name': name}
        if 'priority' in b:
            try:
                vals['priority'] = Decimal(str(b['priority'])).quantize(Decimal('0.01'))
            except (InvalidOperation, ValueError):
                errors.append(f'{at}：priority は数で書いてください')
        if 'about_md' in b:
            vals['about_md'] = str(b['about_md']).strip() or None if b['about_md'] is not None else None
        if 'dates' in b:
            ds, seen_d = [], set()
            for k, dv in enumerate(b.get('dates') or [], 1):
                dat = parse_datetime(str(dv.get('at') or '')) if isinstance(dv, dict) else None
                if not dat:
                    errors.append(f'{at} の dates {k}件目：at は YYYY-MM-DD HH:MM（日付だけも可）で書いてください')
                    continue
                if dat in seen_d:
                    continue
                seen_d.add(dat)
                ds.append((dat, (str(dv.get('label') or '').strip()[:200] or None)))
            vals['dates'] = ds
        access = None
        if 'access' in b:
            access = []
            for a in b.get('access') or []:
                if not isinstance(a, dict) or a.get('kind') not in BAND_KINDS or not str(a.get('name') or '').strip():
                    errors.append(f'{at}：access の各項目は kind（group か category）と name を持ちます'); continue
                access.append((a['kind'], str(a['name']).strip()[:128], 1 if a.get('edit') else 0))
        mins, seen = [], set()
        for k, m in enumerate(b.get('minutes') or [], 1):
            if not isinstance(m, dict):
                errors.append(f'{at} の {k}件目：オブジェクトではありません'); continue
            held = parse_datetime(str(m.get('held_at') or ''))
            if not held:
                errors.append(f'{at} の {k}件目：held_at は YYYY-MM-DD HH:MM（日付だけも可）で書いてください'); continue
            if held in seen:
                errors.append(f'{at} の {k}件目：開催日時 {held_label(held)} がファイルの中で重なっています'); continue
            seen.add(held)
            mv = {'held_at': held}
            if 'source_url' in m:
                raw = str(m.get('source_url') or '').strip()
                u = clean_url(raw)
                if raw and not u:
                    errors.append(f'{at} の {k}件目：source_url は https:// か / で始まる形で書いてください'); continue
                mv['source_url'] = u
            if 'note' in m:
                mv['note'] = str(m['note']).strip()[:500] if m['note'] not in (None, '') else None
            if 'body_md' in m:
                mv['body_md'] = str(m['body_md']) if m['body_md'] not in (None, '') else None
            if 'on_calendar' in m:
                mv['on_calendar'] = 1 if m['on_calendar'] else 0
            if 'round_no' in m:                      # 2026-12-20 回（0＝全体．null＝回なし）と代表
                rn = m['round_no']
                if rn in (None, ''):
                    mv['round_no'] = None
                else:
                    try:
                        mv['round_no'] = int(rn)
                        if mv['round_no'] < 0:
                            raise ValueError
                    except (TypeError, ValueError):
                        errors.append(f'{at} の {k}件目：round_no は 0 以上の整数か null で書いてください'); continue
            if 'is_rep' in m:
                mv['is_rep'] = 1 if m['is_rep'] else 0
            mins.append(mv)
        plan.append((vals, access, mins))
    return plan, errors


@bp.route('/activities/import', methods=['POST'])
@login_required
def act_import():
    uid, role = _ctx()
    d = _require_setting_admin()
    if d:
        return d
    fs = request.files.get('file')
    try:
        doc = json.loads((fs.read() if fs else b'').decode('utf-8-sig'))
    except (ValueError, UnicodeDecodeError) as e:
        flash(f'JSON として読めません：{e}', 'error')
        return redirect(url_for('.act_settings'))
    plan, errors = _parse_act_doc(doc)
    if errors:
        flash('取り込めませんでした（何も書き込んでいません）：' + '／'.join(errors[:20]) +
              (f'　ほか {len(errors) - 20} 件' if len(errors) > 20 else ''), 'error')
        return redirect(url_for('.act_settings'))
    # 全部を入れ替える（2026-12-22）：いまの帯・記録・権限・帯に結びつく日時をすべて消してから，ファイルの内容を入れる．
    # 消すのと入れるのは1つのトランザクションで行い，途中で失敗したら元のまま残る．
    # 帯に結びつかない日時（カレンダー台帳だけの記録）は残す．
    replace_all = request.form.get('replace_all') == '1'
    if replace_all:
        if (doc or {}).get('export_type') != ACT_EXPORT_TYPE or not any(m for _, _, m in plan):
            errors.append('全部を入れ替えるファイルには，export_type と，記録のある帯が要ります')
        lack = [v['name'] for v, a, _ in plan if a is None]
        if lack:
            errors.append('全部を入れ替えるときは，どの帯にも access（閲覧・編集の権限．無ければ空の配列）を書いてください：'
                          + '，'.join(lack[:5]))
        if errors:
            flash('取り込めませんでした（何も書き込んでいません）：' + '／'.join(errors), 'error')
            return redirect(url_for('.act_settings'))
    now = now_jst()
    stat = {'band_new': 0, 'band_upd': 0, 'ins': 0, 'upd': 0}
    conn = _conn()
    try:
        cur = conn.cursor(dictionary=True)
        gone = 0
        if replace_all:
            cur.execute("SELECT COUNT(*) AS n FROM kitare_mgmt_act_bands")
            gone = cur.fetchone()['n']
            cur.execute("DELETE FROM kitare_mgmt_act_entries")
            cur.execute("DELETE FROM kitare_mgmt_act_dates WHERE band_id IS NOT NULL")
            cur.execute("DELETE FROM kitare_mgmt_act_band_access")
            cur.execute("DELETE FROM kitare_mgmt_act_bands")
        for vals, access, mins in plan:
            cur.execute("SELECT id FROM kitare_mgmt_act_bands WHERE name = %s", (vals['name'],))
            r = cur.fetchone()
            if r:
                bid = r['id']
                for k in ('priority', 'about_md'):
                    if k in vals:
                        cur.execute(f"UPDATE kitare_mgmt_act_bands SET {k}=%s, updated_by=%s, updated_at=%s WHERE id=%s",
                                    (vals[k], uid, now, bid))
                stat['band_upd'] += 1
            else:
                cur.execute("INSERT INTO kitare_mgmt_act_bands (name, priority, about_md, updated_by, created_at, "
                            "updated_at) VALUES (%s,%s,%s,%s,%s,%s)",
                            (vals['name'], vals.get('priority', Decimal('100.00')), vals.get('about_md'),
                             uid, now, now))
                bid = cur.lastrowid
                stat['band_new'] += 1
            if 'dates' in vals:
                # 帯の日時はファイルの内容で置き換える（何度取り込んでも同じ結果）
                cur.execute("DELETE FROM kitare_mgmt_act_dates WHERE band_id = %s", (bid,))
                for at, label in vals['dates']:
                    cur.execute("INSERT INTO kitare_mgmt_act_dates (band_id, at, label, updated_by, created_at) "
                                "VALUES (%s,%s,%s,%s,%s)", (bid, at, label, uid, now))
            if access is not None:
                cur.execute("DELETE FROM kitare_mgmt_act_band_access WHERE band_id = %s", (bid,))
                for kind, name, ed in access:
                    cur.execute("INSERT INTO kitare_mgmt_act_band_access (band_id, principal_kind, principal_name, "
                                "can_edit) VALUES (%s,%s,%s,%s) ON DUPLICATE KEY UPDATE can_edit = VALUES(can_edit)",
                                (bid, kind, name, ed))
            cur.execute("SELECT id, held_at FROM kitare_mgmt_act_entries WHERE band_id = %s ORDER BY id", (bid,))
            have = {}
            for m in cur.fetchall():
                have.setdefault(m['held_at'], m['id'])
            for mv in mins:
                mid = have.get(mv['held_at'])
                if mid:
                    sets = [k for k in ('source_url', 'note', 'body_md', 'on_calendar', 'round_no', 'is_rep') if k in mv]
                    if sets:
                        cur.execute("UPDATE kitare_mgmt_act_entries SET " + ', '.join(f'{k}=%s' for k in sets) +
                                    ", updated_by=%s, updated_at=%s WHERE id=%s",
                                    [mv[k] for k in sets] + [uid, now, mid])
                    stat['upd'] += 1
                else:
                    cur.execute("INSERT INTO kitare_mgmt_act_entries (band_id, held_at, source_url, note, body_md, "
                                "on_calendar, round_no, is_rep, updated_by, created_at, updated_at) "
                                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                                (bid, mv['held_at'], mv.get('source_url'), mv.get('note'), mv.get('body_md'),
                                 mv.get('on_calendar', 0), mv.get('round_no'), mv.get('is_rep', 0), uid, now, now))
                    have[mv['held_at']] = cur.lastrowid
                    stat['ins'] += 1
        conn.commit()
        flash((f"いまの {gone} の帯を消して，全部を入れ替えました：" if replace_all else "取り込みました：") + f"帯 新規 {stat['band_new']}・既存 {stat['band_upd']}，"
              f"記録 追加 {stat['ins']} 件・上書き {stat['upd']} 件", 'ok')
    except Exception as e:
        conn.rollback()
        flash(f'取り込めませんでした（何も変えていません）：{e}', 'error')
    finally:
        conn.close()
    return redirect(url_for('.act_settings'))


# ────────────────────────────────────────────
# ブリコラージュ：ブリコルールたちとピンナップ
#   ブリコルール＝ありあわせのリソース（他アプリの表・文書・アーカイブなど）を読んで，
#   「ピン」（1件の記事）を作る係．気まぐれに，または定期的に実行する．
#   ピンナップ＝ピンの台帳．ブリコルールの実行結果はここに冪等に積まれる：
#     ・ピンは（ブリコルール，キー）で1つに決まる．キーはリソースの中の同じものを指す安定した名前
#     ・内容の「本質」の指紋（essence_hash）を比べ，同じなら確認時刻だけを進め（同じ），
#       違えば古い版を版の表に残して書き換え（変化），無ければ足す（新規）
#     ・本質＝題名・出所・本文．空白の違いは無視し，ブリコルールごとに決めた
#       「無視する行」（正規表現．記録時刻の行など）を除いてから指紋をとる
#     ・実行が「全部を見た」ときだけ，今回出てこなかったピンを「見当たらない」にする（消さない）
#     ・代表日時（pin_at）はブリコルールが付ける．本質には入れない．人が直したら以後は上書きしない
#     ・備考（note_md）は人が書くメタ情報（MD）．ブリコルールは触らず，本質にも入れない
#   ブリコルールには2種類ある．
#     builtin（組み込み）… このアプリの中の関数がリソースを読む（BUILTIN_BRICOLEURS）
#     app（アプリ）………… 別のアプリが pinapi.py に BRICOLEUR（名乗り）と pins() を持っていれば，
#                          そのアプリを1人のブリコルールとして登録して動かす（レガシーデータのアプリなど）
#     slack（すらくみ）…… すらくみに保存した Slack チャンネルを 1スレッド＝1ピン で読む
#                          （すらくみの pinapi を同じサイトの中で直接呼ぶ．チャンネルごとに1人）
#     external（持ち込み）… Claude などが外で作った JSON を取り込む（形式は kitare_management_pins）
#   ブリコルールの登録・実行・取り込みは admin（設定ビュー），ピンナップの閲覧は編集者以上．
# ────────────────────────────────────────────

PIN_STATUSES = {'active': '現役', 'missing': '見当たらない'}
BRIC_KINDS = {'builtin': '組み込み', 'app': 'アプリ', 'slack': 'すらくみ', 'external': '持ち込み'}
SLACK_BKEY = 'slack:'   # すらくみ型のキーは slack:<channel_id>
APP_BKEY = 'app:'       # ブリコルールアプリのキーは app:<app_name>
PIN_EXPORT_TYPE = 'kitare_management_pins'


def _yen(v):
    try:
        return f"{int(v or 0):,} 円"
    except (TypeError, ValueError):
        return str(v)


def _bric_funding():
    """公式データの受託・共同研究事業費の受入を，委託年度ごとに1ピンにする"""
    if not table_exists(FUNDING_TABLE, db='fujinp'):
        raise RuntimeError(f'公式テーブル {FUNDING_TABLE} がこのサイトにありません')
    rows = q(f"SELECT `委託年度` AS fy, COUNT(*) AS n, COALESCE(SUM(`経費`),0) AS total FROM `{FUNDING_TABLE}` "
             f"WHERE `委託年度` IS NOT NULL GROUP BY `委託年度` ORDER BY `委託年度`", db='fujinp')
    out = [{'key': f"funding:{r['fy']}", 'title': f"{r['fy']}年度 受託・共同研究事業費の受入",
            'body_md': f"- 件数：{r['n']} 件\n- 経費の合計：{_yen(r['total'])}",
            'source_ref': f"公式データ集 {FUNDING_TABLE}（委託年度 {r['fy']}）", 'source_at': None,
            'pin_at': _fy_start(r['fy'])} for r in rows]
    return out, True, f'{len(out)} 年度分を読みました'


def _fy_start(fy):
    try:
        return datetime.datetime(int(fy), 4, 1)
    except (TypeError, ValueError):
        return None


def _as_dt(v):
    """代表日時を datetime にそろえる（date・文字列も受ける．読めなければ None）"""
    if v in (None, ''):
        return None
    if isinstance(v, datetime.datetime):
        return v
    if isinstance(v, datetime.date):
        return datetime.datetime(v.year, v.month, v.day)
    return parse_datetime(str(v))


_DATE_PATS = [
    (_re.compile(r'(?<!\d)((?:19|20)\d{2})[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)'), 0),
    (_re.compile(r'((?:19|20)\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日'), 0),
    (_re.compile(r'令和\s*(\d{1,2}|元)\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日'), 2018),
    (_re.compile(r'平成\s*(\d{1,2}|元)\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日'), 1988),
]


def guess_pin_date(title, body=''):
    """題名，なければ本文の冒頭から日付を推定する（ヒューリスティック）．
    西暦の YYYY-MM-DD／YYYY/MM/DD／YYYY年M月D日 と，令和・平成の年月日を拾う．
    題名を先に見て，最初に見つかった実在する日付を返す．無ければ None"""
    t = (title or '').translate(str.maketrans('０１２３４５６７８９／－．', '0123456789/-.'))
    b = (body or '')[:1500].translate(str.maketrans('０１２３４５６７８９／－．', '0123456789/-.'))
    for text in (t, b):
        best = None
        for pat, base in _DATE_PATS:
            m = pat.search(text)
            if not m:
                continue
            y = 1 if m.group(1) == '元' else int(m.group(1))
            try:
                d = datetime.datetime(y + base, int(m.group(2)), int(m.group(3)))
            except ValueError:
                continue
            if best is None or m.start() < best[0]:
                best = (m.start(), d)
        if best:
            return best[1]
    return None


# 組み込みのブリコルール：bkey → (名前, 説明, 読むリソース, 関数)
#   （キターレオンライン審議の案件は，2026-12-20 から同アプリの pinapi.py（アプリ型）が担う．
#     連携申請審査も同アプリの pinapi.py の BRICOLEURS が担う．まぎれないよう組み込みの
#     「キターレ審議の案件」「外部連携審査の案件」は削除した）
BUILTIN_BRICOLEURS = {
    'funding': ('受託・共同研究費の年度集計', '公式データの受入実績を委託年度ごとに集計して1ピンにする',
                f'公式データ集（{FUNDING_TABLE}）', _bric_funding),
}


def _slack_pinapi():
    """すらくみの読み出し口．このサイトにすらくみ（v2.4 以降）が無ければ None"""
    try:
        from ..slack_minutes import pinapi
        return pinapi
    except Exception as e:
        logging.info('kitare_management: slack_minutes.pinapi unavailable: %s', e)
        return None


def _bricoleur_apps():
    """このサイトのアプリのうち，pinapi.py に BRICOLEUR と pins() を持つもの（ブリコルールアプリ）"""
    import importlib
    import types
    try:
        from ..registry import load_registry
        names = [a.get('app_name') for a in load_registry().get('apps', [])
                 if a.get('enabled', True) and a.get('app_name')]
    except Exception as e:
        logging.warning('kitare_management: registry: %s', e)
        names = []
    out = []
    for n in names:
        if n == 'kitare_management' or not _re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', n):
            continue
        try:
            mod = importlib.import_module(f'..{n}.pinapi', __package__)
        except Exception:
            continue
        info = getattr(mod, 'BRICOLEUR', None)
        if isinstance(info, dict) and callable(getattr(mod, 'pins', None)):
            out.append({'app_name': n, 'module': mod, 'name': info.get('name') or n,
                        'description': info.get('description') or '', 'source_desc': info.get('source_desc') or ''})
        # 1つのアプリが2人目以降のブリコルールを持つとき（BRICOLEURS = {副名: {name, …, pins}}）．
        # 登録名は <アプリ名>.<副名>（例 kitare_deliberation.ext_engagement）
        more = getattr(mod, 'BRICOLEURS', None)
        if isinstance(more, dict):
            for sub, bi in more.items():
                if not (isinstance(bi, dict) and callable(bi.get('pins'))
                        and _re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', str(sub))):
                    continue
                out.append({'app_name': f'{n}.{sub}', 'module': types.SimpleNamespace(pins=bi['pins']),
                            'name': bi.get('name') or f'{n}.{sub}', 'description': bi.get('description') or '',
                            'source_desc': bi.get('source_desc') or ''})
    return out


# ────────────────────────────────────────────
# アーティスト（2026-12-19）：カード1枚分の絵やデータを描いて渡すアプリ．
#   ブリコルール（ピンを集めるアプリ）と同じく，アプリの artapi.py に次の3つを置く．
#     ARTIST = {'name': 'Eトラ', 'icon': '🧭', 'description': '…'}
#     pieces() -> [{'key': 'sankey', 'label': 'サンキー図', 'description': '…', 'span': 4,
#                   'params': [{'name': 'chart_id', 'label': '図', 'type': 'select'|'text'|'number',
#                               'options': [(値, 表示), …], 'default': …}]}]
#     paint(key, params, viewer) -> dict（カード1枚分）．viewer = {'user_id', 'role', 'name'}
#   paint の返り値の type（どれか1つ）：
#     metric {value, unit, label} / table {columns, rows} / list {items: [{text, url, sub, badge}]} /
#     svg {svg} / html {html} / iframe {url, height} / image {url, alt} / md {md} / denied {message}
#   共通：title（見出し），link と link_label（「開く」先），as_of（いつの値か），note（小さな注記）．
#   見てよいかは各アプリが自分の権限で判断し，見せられないときは type='denied' を返す．
#   サイト内なので HTTP ではなく Python の関数として直接呼ぶ（PythonAnywhere で自分を HTTP で呼ばない）．
# ────────────────────────────────────────────
def _artist_apps():
    """このサイトのアプリのうち，artapi.py に ARTIST と pieces() と paint() を持つもの"""
    if 'kmgmt_artists' in g:
        return g.kmgmt_artists
    import importlib
    try:
        from ..registry import load_registry
        names = [a.get('app_name') for a in load_registry().get('apps', [])
                 if a.get('enabled', True) and a.get('app_name')]
    except Exception as e:
        logging.warning('kitare_management: registry: %s', e)
        names = []
    out = {}
    for n in names:
        if n == 'kitare_management' or not _re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', n):
            continue
        try:
            mod = importlib.import_module(f'..{n}.artapi', __package__)
        except Exception:
            continue
        info = getattr(mod, 'ARTIST', None)
        if isinstance(info, dict) and callable(getattr(mod, 'pieces', None)) and callable(getattr(mod, 'paint', None)):
            out[n] = {'app_name': n, 'module': mod, 'name': info.get('name') or n, 'icon': info.get('icon') or '🎨',
                      'description': info.get('description') or ''}
    g.kmgmt_artists = out
    return out


def _artist_pieces(app):
    a = _artist_apps().get(app)
    if not a:
        return []
    try:
        ps = a['module'].pieces() or []
    except Exception as e:
        logging.warning('kitare_management artist %s pieces: %s', app, e)
        return []
    out = []
    for p in ps:
        if not isinstance(p, dict) or not p.get('key'):
            continue
        params = []
        for pr in p.get('params') or []:
            if isinstance(pr, dict) and pr.get('name'):
                params.append({'name': str(pr['name']), 'label': pr.get('label') or pr['name'],
                               'type': pr.get('type') if pr.get('type') in ('select', 'text', 'number') else 'text',
                               'options': [[str(o[0]), str(o[1])] if isinstance(o, (list, tuple)) else [str(o), str(o)]
                                           for o in (pr.get('options') or [])],
                               'default': '' if pr.get('default') is None else str(pr.get('default'))})
        out.append({'key': str(p['key']), 'label': p.get('label') or p['key'], 'description': p.get('description') or '',
                    'span': p.get('span') if p.get('span') in DASH_SPANS else None, 'params': params})
    return out


_ART_STRIP = _re.compile(r'<\s*script\b.*?<\s*/\s*script\s*>|\son[a-z]+\s*=\s*("[^"]*"|\'[^\']*\'|[^\s>]+)',
                         _re.I | _re.S)


def paint_art(cfg, role):
    """アーティストに1枚描いてもらい，カードの表示の材料にそろえる"""
    app, key = cfg.get('app') or '', cfg.get('piece') or ''
    a = _artist_apps().get(app)
    if not a:
        return {'type': 'error', 'message': f'アーティスト「{app}」がこのサイトに見当たりません'}
    uid = session.get('user_id')
    viewer = {'user_id': uid, 'role': role, 'name': _user_name(uid) if uid else ''}
    try:
        r = a['module'].paint(key, dict(cfg.get('params') or {}), viewer)
    except Exception as e:
        logging.warning('kitare_management artist %s.%s: %s', app, key, e)
        return {'type': 'error', 'message': f'{a["name"]}が描けませんでした（{e.__class__.__name__}）'}
    if not isinstance(r, dict):
        return {'type': 'error', 'message': f'{a["name"]}の返事が読めません'}
    r = dict(r)
    r['artist'] = a['name']
    r['artist_icon'] = a['icon']
    t = r.get('type')
    if t in ('svg', 'html'):
        r[t] = _ART_STRIP.sub('', str(r.get(t) or ''))
    elif t in ('iframe', 'image'):
        u = str(r.get('url') or '')
        if not (u.startswith('/') or u.startswith('https://')):
            return {'type': 'error', 'message': 'アーティストの URL はサイト内（/ で始まる）か https:// にしてください'}
        try:
            r['height'] = max(120, min(1600, int(r.get('height') or 420)))
        except (TypeError, ValueError):
            r['height'] = 420
    elif t == 'md':
        from markdown_converter import process_markdown_for_preview
        r['html'] = process_markdown_for_preview(str(r.get('md') or ''))
    elif t == 'table':
        r['columns'] = [str(c) for c in (r.get('columns') or [])]
        r['rows'] = [list(x) for x in (r.get('rows') or []) if isinstance(x, (list, tuple))]
    elif t == 'list':
        r['items'] = [x for x in (r.get('items') or []) if isinstance(x, dict)]
    elif t not in ('metric', 'denied'):
        return {'type': 'error', 'message': f'種類「{t}」は描けません（metric・table・list・svg・html・iframe・image・md）'}
    link = str(r.get('link') or '')
    r['link'] = link if (link.startswith('/') or link.startswith('https://')) else ''
    return r


@bp.route('/widgets/artists')
@login_required
def widget_artists():
    """カード台帳の入力欄用：アーティストと作品の一覧（JSON）"""
    uid, role = _ctx()
    if role not in ('admin', 'editor'):
        return jsonify({'ok': False, 'error': 'forbidden'}), 403
    return jsonify({'ok': True, 'artists': [
        {'app': a['app_name'], 'name': a['name'], 'icon': a['icon'], 'description': a['description'],
         'pieces': _artist_pieces(a['app_name'])} for a in _artist_apps().values()]})


def _bric_candidates(b):
    """ブリコルールを動かして（候補，全部を見たか，メッセージ）を返す．動かせない種類は None"""
    if b['kind'] == 'builtin' and b['bkey'] in BUILTIN_BRICOLEURS:
        return BUILTIN_BRICOLEURS[b['bkey']][3]()
    if b['kind'] == 'slack' and b['bkey'].startswith(SLACK_BKEY):
        api = _slack_pinapi()
        if api is None:
            raise RuntimeError('このサイトのすらくみにはピンの読み出し口がありません（すらくみ v2.4 以降が要ります）')
        pins, msg = api.channel_pins(b['bkey'][len(SLACK_BKEY):])
        return pins, True, msg
    if b['kind'] == 'app' and b['bkey'].startswith(APP_BKEY):
        name = b['bkey'][len(APP_BKEY):]
        app = next((a for a in _bricoleur_apps() if a['app_name'] == name), None)
        if app is None:
            raise RuntimeError(f'アプリ {name} が見つからないか，ブリコルールの口（pinapi.py）がありません')
        return app['module'].pins()
    return None


def _patterns(text):
    pats, bad = [], []
    for line in (text or '').splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            pats.append(_re.compile(line))
        except _re.error as e:
            bad.append(f'{line}（{e}）')
    return pats, bad


def essence_hash(c, pats):
    """ピンの本質の指紋：題名・出所・本文．空白の違いと「無視する行」を除いてから SHA-256"""
    lines = []
    for ln in (c.get('body_md') or '').replace('\r\n', '\n').split('\n'):
        ln = _re.sub(r'\s+', ' ', ln).strip()
        if ln and not any(p.search(ln) for p in pats):
            lines.append(ln)
    text = '\n'.join([_re.sub(r'\s+', ' ', c.get('title') or '').strip(),
                      (c.get('source_ref') or '').strip()] + lines)
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def merge_pins(bric, cands, complete, mode, uid, message=''):
    """候補のピンをピンナップに冪等に積む．戻り値は件数の Counter と実行 id"""
    import collections
    pats, _ = _patterns(bric.get('ignore_patterns'))
    now = now_jst()
    st = collections.Counter()
    conn = _conn()
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute("INSERT INTO kitare_mgmt_bric_runs (bricoleur_id, mode, complete, started_at, run_by, message) "
                    "VALUES (%s,%s,%s,%s,%s,%s)", (bric['id'], mode, 1 if complete else 0, now, uid, message[:500]))
        run_id = cur.lastrowid
        cur.execute("SELECT * FROM kitare_mgmt_pins WHERE bricoleur_id = %s", (bric['id'],))
        have = {r['pin_key']: r for r in cur.fetchall()}
        seen = set()
        for c in cands:
            key = c['key']
            if key in seen:
                st['dup'] += 1
                continue
            seen.add(key)
            h = essence_hash(c, pats)
            old = have.get(key)
            pat = _as_dt(c.get('pin_at'))
            src = 0                       # 0 = ブリコルールの日付，2 = 題名・本文からの推定
            if pat is None:
                pat = guess_pin_date(c.get('title'), c.get('body_md'))
                src = 2 if pat else 0
            if not old:
                cur.execute("INSERT INTO kitare_mgmt_pins (bricoleur_id, pin_key, title, body_md, source_ref, source_at, "
                            "pin_at, pin_at_manual, essence_hash, status, rev, first_run_id, last_run_id, created_at, "
                            "changed_at, confirmed_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'active',1,%s,%s,%s,%s,%s)",
                            (bric['id'], key, c['title'], c.get('body_md'), c.get('source_ref'), c.get('source_at'),
                             pat, src, h, run_id, run_id, now, now, now))
                st['new'] += 1
                continue
            if pat and old.get('pin_at_manual') != 1 and (old.get('pin_at') != pat or old.get('pin_at_manual') != src):
                # 代表日時は本質に入れない．人が直していなければブリコルールの値（無ければ推定）に合わせる
                cur.execute("UPDATE kitare_mgmt_pins SET pin_at=%s, pin_at_manual=%s WHERE id=%s",
                            (pat, src, old['id']))
            if old['essence_hash'] == h:
                cur.execute("UPDATE kitare_mgmt_pins SET status='active', source_at=COALESCE(%s, source_at), "
                            "last_run_id=%s, confirmed_at=%s WHERE id=%s", (c.get('source_at'), run_id, now, old['id']))
                st['back' if old['status'] == 'missing' else 'same'] += 1
            else:
                cur.execute("INSERT INTO kitare_mgmt_pin_revisions (pin_id, rev, title, body_md, source_ref, source_at, "
                            "essence_hash, recorded_at, run_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                            (old['id'], old['rev'], old['title'], old['body_md'], old['source_ref'], old['source_at'],
                             old['essence_hash'], old['changed_at'], old['last_run_id']))
                cur.execute("UPDATE kitare_mgmt_pins SET title=%s, body_md=%s, source_ref=%s, source_at=%s, "
                            "essence_hash=%s, status='active', rev=rev+1, last_run_id=%s, changed_at=%s, confirmed_at=%s "
                            "WHERE id=%s", (c['title'], c.get('body_md'), c.get('source_ref'), c.get('source_at'), h,
                                            run_id, now, now, old['id']))
                st['changed'] += 1
        if complete:
            for key, old in have.items():
                if key not in seen and old['status'] != 'missing':
                    cur.execute("UPDATE kitare_mgmt_pins SET status='missing', last_run_id=%s WHERE id=%s",
                                (run_id, old['id']))
                    st['missing'] += 1
        cur.execute("UPDATE kitare_mgmt_bric_runs SET finished_at=%s, n_new=%s, n_changed=%s, n_same=%s, "
                    "n_missing=%s, n_back=%s WHERE id=%s",
                    (now_jst(), st['new'], st['changed'], st['same'], st['missing'], st['back'], run_id))
        cur.execute("UPDATE kitare_mgmt_bricoleurs SET last_run_at=%s WHERE id=%s", (now, bric['id']))
        conn.commit()
        return st, run_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _merge_message(st):
    s = (f"新規 {st['new']}・変化 {st['changed']}・同じ {st['same']}・見当たらない {st['missing']}"
         + (f"・戻った {st['back']}" if st['back'] else '') + (f"・キー重複で飛ばした {st['dup']}" if st['dup'] else ''))
    return s


def _require_bric_viewer():
    uid, role = _ctx()
    if role not in ('admin', 'editor'):
        return _deny('コレクターたちとピンナップは編集者だけが見られます')
    return None


def _bric(bid):
    return q("SELECT * FROM kitare_mgmt_bricoleurs WHERE id = %s", (bid,), one=True) if bid else None


@bp.route('/bricoleurs')
@login_required
def bricoleurs():
    d = _require_bric_viewer()
    if d:
        return d
    uid, role = _ctx()
    rows = q("SELECT b.*, (SELECT COUNT(*) FROM kitare_mgmt_pins p WHERE p.bricoleur_id = b.id AND p.status='active') "
             "AS n_active, (SELECT COUNT(*) FROM kitare_mgmt_pins p WHERE p.bricoleur_id = b.id AND "
             "p.status='missing') AS n_missing FROM kitare_mgmt_bricoleurs b ORDER BY b.priority, b.id")
    last = {}
    for r in q("SELECT r.* FROM kitare_mgmt_bric_runs r JOIN (SELECT bricoleur_id, MAX(id) AS mid FROM "
               "kitare_mgmt_bric_runs GROUP BY bricoleur_id) t ON t.mid = r.id"):
        last[r['bricoleur_id']] = r
    items = []
    for r in rows:
        lr = last.get(r['id'])
        items.append({'id': r['id'], 'bkey': r['bkey'], 'name': r['name'], 'kind': r['kind'],
                      'kind_label': BRIC_KINDS.get(r['kind'], r['kind']), 'description': r['description'] or '',
                      'source_desc': r['source_desc'] or '', 'ignore_patterns': r['ignore_patterns'] or '',
                      'priority': s_num(r['priority']), 'is_active': r['is_active'],
                      'n_active': r['n_active'], 'n_missing': r['n_missing'],
                      'runnable': (r['kind'] == 'builtin' and r['bkey'] in BUILTIN_BRICOLEURS)
                                  or (r['kind'] == 'slack' and r['bkey'].startswith(SLACK_BKEY))
                                  or (r['kind'] == 'app' and r['bkey'].startswith(APP_BKEY)),
                      'last': ({'at': s_dt(lr['started_at']), 'mode': lr['mode'],
                                'summary': f"新規 {lr['n_new']}・変化 {lr['n_changed']}・同じ {lr['n_same']}"
                                           f"・見当たらない {lr['n_missing']}"} if lr else None)})
    missing_builtins = [k for k in BUILTIN_BRICOLEURS if k not in {r['bkey'] for r in rows}]
    slack_channels = None
    if is_setting_admin():
        api = _slack_pinapi()
        if api is not None:
            try:
                have = {r['bkey'] for r in rows}
                slack_channels = [ch for ch in api.list_channels() if SLACK_BKEY + ch['channel_id'] not in have]
            except Exception as e:
                logging.warning('kitare_management: slack list_channels: %s', e)
    return render_template('kitare_management/bricoleurs.html', role=role, tab='bricoleurs', items=items,
                           setting_admin=is_setting_admin(), missing_builtins=missing_builtins,
                           slack_channels=slack_channels,
                           bric_apps=([a for a in _bricoleur_apps() if APP_BKEY + a['app_name'] not in {r['bkey'] for r in rows}]
                                      if is_setting_admin() else []),
                           edit_id=parse_int(request.args.get('edit')))


@bp.route('/bricoleurs/seed', methods=['POST'])
@login_required
def bricoleurs_seed():
    d = _require_setting_admin()
    if d:
        return d
    uid, role = _ctx()
    have = {r['bkey'] for r in q("SELECT bkey FROM kitare_mgmt_bricoleurs")}
    now, n = now_jst(), 0
    for i, (k, (name, desc, src, fn)) in enumerate(BUILTIN_BRICOLEURS.items(), 1):
        if k in have:
            continue
        x("INSERT INTO kitare_mgmt_bricoleurs (bkey, name, kind, description, source_desc, priority, is_active, "
          "created_at, updated_at) VALUES (%s,%s,'builtin',%s,%s,%s,1,%s,%s)", (k, name, desc, src, i * 10, now, now))
        n += 1
    flash(f'組み込みのコレクターを {n} 件登録しました', 'ok')
    return redirect(url_for('.bricoleurs'))


@bp.route('/bricoleurs/save', methods=['POST'])
@login_required
def bricoleur_save():
    d = _require_setting_admin()
    if d:
        return d
    f = request.form
    bid = parse_int(f.get('id'))
    name = (f.get('name') or '').strip()[:128]
    if not name:
        flash('名前を入れてください', 'error')
        return redirect(url_for('.bricoleurs'))
    pats_text = (f.get('ignore_patterns') or '').replace('\r\n', '\n').strip()
    _, bad = _patterns(pats_text)
    if bad:
        flash('無視する行の正規表現が読めません：' + '／'.join(bad), 'error')
        return redirect(url_for('.bricoleurs', edit=bid) if bid else url_for('.bricoleurs'))
    now = now_jst()
    vals = (name, (f.get('description') or '').strip()[:500] or None, (f.get('source_desc') or '').strip()[:500] or None,
            pats_text or None, parse_priority(f.get('priority')), 1 if f.get('is_active', '1') == '1' else 0)
    if bid:
        before = _bric(bid)
        x("UPDATE kitare_mgmt_bricoleurs SET name=%s, description=%s, source_desc=%s, ignore_patterns=%s, priority=%s, "
          "is_active=%s, updated_at=%s WHERE id=%s", vals + (now, bid))
        if before and (before['ignore_patterns'] or '') != (pats_text or ''):
            # 無視する行が変わったら，今あるピンの指紋を新しい決まりでとり直す（次の実行で見かけの「変化」を出さない）
            pats, _ = _patterns(pats_text)
            n = 0
            for r in q("SELECT id, title, body_md, source_ref FROM kitare_mgmt_pins WHERE bricoleur_id = %s", (bid,)):
                x("UPDATE kitare_mgmt_pins SET essence_hash = %s WHERE id = %s", (essence_hash(r, pats), r['id']))
                n += 1
            flash(f'無視する行が変わったので，ピン {n} 件の指紋をとり直しました', 'ok')
    else:
        key = 'ext_' + now.strftime('%Y%m%d%H%M%S')
        x("INSERT INTO kitare_mgmt_bricoleurs (name, description, source_desc, ignore_patterns, priority, is_active, "
          "bkey, kind, created_at, updated_at) VALUES (%s,%s,%s,%s,%s,%s,%s,'external',%s,%s)", vals + (key, now, now))
    flash('コレクターを保存しました', 'ok')
    return redirect(url_for('.bricoleurs'))


@bp.route('/bricoleurs/app_add', methods=['POST'])
@login_required
def bricoleur_app_add():
    """ブリコルールアプリを1人のブリコルールとして登録する"""
    d = _require_setting_admin()
    if d:
        return d
    name = (request.form.get('app_name') or '').strip()
    app = next((a for a in _bricoleur_apps() if a['app_name'] == name), None)
    if app is None:
        flash('そのアプリはコレクターの口（pinapi.py）を持っていません', 'error')
        return redirect(url_for('.bricoleurs'))
    bkey = APP_BKEY + name
    if q("SELECT id FROM kitare_mgmt_bricoleurs WHERE bkey = %s", (bkey,), one=True):
        flash(f'「{app["name"]}」はもう登録してあります', 'error')
        return redirect(url_for('.bricoleurs'))
    now = now_jst()
    x("INSERT INTO kitare_mgmt_bricoleurs (bkey, name, kind, description, source_desc, priority, is_active, "
      "created_at, updated_at) VALUES (%s,%s,'app',%s,%s,%s,1,%s,%s)",
      (bkey, app['name'][:200], app['description'], app['source_desc'],
       parse_priority(request.form.get('priority')), now, now))
    flash(f'コレクターのアプリ「{app["name"]}」を登録しました．「▶ 実行」でピンを積みます', 'ok')
    return redirect(url_for('.bricoleurs'))


@bp.route('/bricoleurs/slack_add', methods=['POST'])
@login_required
def bricoleur_slack_add():
    """すらくみのチャンネルを1人のブリコルールとしてつなぐ"""
    d = _require_setting_admin()
    if d:
        return d
    api = _slack_pinapi()
    if api is None:
        flash('このサイトのすらくみにはピンの読み出し口がありません（すらくみ v2.4 以降が要ります）', 'error')
        return redirect(url_for('.bricoleurs'))
    as_json = request.headers.get('X-Requested-With') == 'fetch'

    def fail(msg):
        if as_json:
            return {'ok': False, 'error': msg}, 400
        flash(msg, 'error')
        return redirect(url_for('.bricoleurs'))
    cid = (request.form.get('channel_id') or '').strip()
    ch = next((c for c in api.list_channels() if c['channel_id'] == cid), None)
    if not ch:
        return fail('そのチャンネルはすらくみに保存されていません（メッセージが1件もないチャンネルはつなげません）')
    bkey = SLACK_BKEY + cid
    if q("SELECT id FROM kitare_mgmt_bricoleurs WHERE bkey = %s", (bkey,), one=True):
        return fail(f'#{ch["name"]} はもうつないであります')
    now = now_jst()
    x("INSERT INTO kitare_mgmt_bricoleurs (bkey, name, kind, description, source_desc, priority, is_active, "
      "created_at, updated_at) VALUES (%s,%s,'slack',%s,%s,%s,1,%s,%s)",
      (bkey, f'Slack #{ch["name"]}', 'すらくみに保存したチャンネルを，1スレッド1ピンにする（返信は引用．リアクションは入れない）',
       f'すらくみ #{ch["name"]}（{cid}）', parse_priority(request.form.get('priority')), now, now))
    if as_json:
        return {'ok': True, 'name': ch['name']}
    flash(f'すらくみの #{ch["name"]} をコレクターとしてつなぎました．「▶ 実行」でピンを積みます', 'ok')
    return redirect(url_for('.bricoleurs'))


@bp.route('/bricoleurs/slack_channels')
@login_required
def bricoleur_slack_channels():
    """チャンネル選択の窓が使う一覧：すらくみに保存済みのチャンネルと，つないであるかどうか．
    Slack 上のチャンネル一覧と完全アーカイブは，窓からすらくみの API を直接呼ぶ（その URL も返す）"""
    if not is_setting_admin():
        return {'ok': False, 'error': 'admin（設定ビュー）だけが使えます'}, 403
    api = _slack_pinapi()
    if api is None:
        return {'ok': False, 'error': 'このサイトのすらくみにはピンの読み出し口がありません（すらくみ v2.4 以降が要ります）'}, 404
    have = {r['bkey'][len(SLACK_BKEY):] for r in q("SELECT bkey FROM kitare_mgmt_bricoleurs WHERE kind = 'slack'")}
    saved = [dict(c, connected=c['channel_id'] in have) for c in api.list_channels()]
    urls = {}
    for k, ep, kw in (('channels', 'slack_minutes.api_channels', {}),
                      ('archive_start', 'slack_minutes.api_archive_start', {}),
                      ('archive_step', 'slack_minutes.api_archive_step', {'sid': 0})):
        try:
            urls[k] = url_for(ep, **kw)
        except Exception:
            urls[k] = None
    return {'ok': True, 'saved': saved, 'urls': urls}


@bp.route('/bricoleurs/<int:bid>/delete', methods=['POST'])
@login_required
def bricoleur_delete(bid):
    d = _require_setting_admin()
    if d:
        return d
    b = _bric(bid)
    if not b:
        abort(404)
    x("DELETE r FROM kitare_mgmt_pin_revisions r JOIN kitare_mgmt_pins p ON p.id = r.pin_id WHERE p.bricoleur_id = %s",
      (bid,))
    x("DELETE FROM kitare_mgmt_pins WHERE bricoleur_id = %s", (bid,))
    x("DELETE FROM kitare_mgmt_bric_runs WHERE bricoleur_id = %s", (bid,))
    x("DELETE FROM kitare_mgmt_bricoleurs WHERE id = %s", (bid,))
    flash(f'コレクター「{b["name"]}」を，そのピン・版・実行記録とともに削除しました', 'ok')
    return redirect(url_for('.bricoleurs'))


@bp.route('/bricoleurs/<int:bid>/run', methods=['POST'])
@login_required
def bricoleur_run(bid):
    d = _require_setting_admin()
    if d:
        return d
    uid, role = _ctx()
    b = _bric(bid)
    if not b or not ((b['kind'] == 'builtin' and b['bkey'] in BUILTIN_BRICOLEURS)
                     or (b['kind'] == 'slack' and b['bkey'].startswith(SLACK_BKEY))
                     or (b['kind'] == 'app' and b['bkey'].startswith(APP_BKEY))):
        abort(404)
    try:
        cands, complete, msg = _bric_candidates(b)
        st, run_id = merge_pins(b, cands, complete, 'run', uid, msg)
        flash(f'「{b["name"]}」を実行しました：{msg}．{_merge_message(st)}', 'ok')
    except Exception as e:
        logging.warning('kitare_management bricoleur %s: %s', b['bkey'], e)
        flash(f'「{b["name"]}」を実行できませんでした（ピンナップは変えていません）：{e}', 'error')
    return redirect(url_for('.bricoleurs'))


def _parse_pin_doc(doc):
    """持ち込みの JSON を検査して（候補，全部を見たか）にする．誤りは errors に"""
    errors, cands = [], []
    if not isinstance(doc, dict):
        return cands, False, ['JSON の一番外側はオブジェクトにしてください']
    if doc.get('export_type') not in (None, PIN_EXPORT_TYPE):
        errors.append(f'export_type が {PIN_EXPORT_TYPE} ではありません')
    pins = doc.get('pins')
    if not isinstance(pins, list):
        return cands, False, errors + ['pins（ピンの配列）が見つかりません']
    seen = set()
    for i, p in enumerate(pins, 1):
        at = f'{i}番目のピン'
        if not isinstance(p, dict):
            errors.append(f'{at}：オブジェクトではありません'); continue
        key = str(p.get('key') or '').strip()
        title = str(p.get('title') or '').strip()
        if not key or len(key) > 255:
            errors.append(f'{at}：key（255文字まで）が要ります'); continue
        if key in seen:
            errors.append(f'{at}：key「{key}」がファイルの中で重なっています'); continue
        seen.add(key)
        if not title:
            errors.append(f'{at}（{key}）：title が要ります'); continue
        sat = None
        if p.get('source_at') not in (None, ''):
            sat = parse_datetime(str(p['source_at']))
            if not sat:
                errors.append(f'{at}（{key}）：source_at は YYYY-MM-DD HH:MM で書いてください'); continue
        pat = None
        if p.get('pin_at') not in (None, ''):
            pat = parse_datetime(str(p['pin_at']))
            if not pat:
                errors.append(f'{at}（{key}）：pin_at は YYYY-MM-DD か YYYY-MM-DD HH:MM で書いてください'); continue
        cands.append({'key': key, 'title': title[:500], 'body_md': str(p.get('body_md') or '') or None,
                      'source_ref': str(p.get('source_ref') or '').strip() or None, 'source_at': sat,
                      'pin_at': pat})
    return cands, bool(doc.get('complete')), errors


@bp.route('/bricoleurs/<int:bid>/import', methods=['POST'])
@login_required
def bricoleur_import(bid):
    d = _require_setting_admin()
    if d:
        return d
    uid, role = _ctx()
    b = _bric(bid)
    if not b:
        abort(404)
    fs = request.files.get('file')
    try:
        doc = json.loads((fs.read() if fs else b'').decode('utf-8-sig'))
    except (ValueError, UnicodeDecodeError) as e:
        flash(f'JSON として読めません：{e}', 'error')
        return redirect(url_for('.bricoleurs'))
    cands, complete, errors = _parse_pin_doc(doc)
    if errors:
        flash('取り込めませんでした（何も書き込んでいません）：' + '／'.join(errors[:20]) +
              (f'　ほか {len(errors) - 20} 件' if len(errors) > 20 else ''), 'error')
        return redirect(url_for('.bricoleurs'))
    try:
        msg = str(doc.get('note') or '')[:300] or f'{len(cands)} 件を持ち込み'
        st, run_id = merge_pins(b, cands, complete, 'import', uid, msg)
        flash(f'「{b["name"]}」に取り込みました（{"全部を見た" if complete else "一部"}）：{_merge_message(st)}', 'ok')
    except Exception as e:
        flash(f'取り込めませんでした（何も変えていません）：{e}', 'error')
    return redirect(url_for('.bricoleurs'))


@bp.route('/bricoleurs/<int:bid>/runs')
@login_required
def bricoleur_runs(bid):
    d = _require_bric_viewer()
    if d:
        return d
    uid, role = _ctx()
    b = _bric(bid)
    if not b:
        abort(404)
    runs = q("SELECT * FROM kitare_mgmt_bric_runs WHERE bricoleur_id = %s ORDER BY id DESC LIMIT 200", (bid,))
    for r in runs:
        r['started'] = s_dt(r['started_at'])
    return render_template('kitare_management/bric_runs.html', role=role, tab='bricoleurs', b=b, runs=runs)


# ── ピンナップ ──

@bp.route('/pinup')
@login_required
def pinup():
    d = _require_bric_viewer()
    if d:
        return d
    uid, role = _ctx()
    bid = parse_int(request.args.get('b'))
    st = request.args.get('st') or ''
    word = (request.args.get('q') or '').strip()
    where, args = [], []
    if bid:
        where.append('p.bricoleur_id = %s'); args.append(bid)
    if st in PIN_STATUSES:
        where.append('p.status = %s'); args.append(st)
    if st == 'changed':
        where.append('p.rev > 1')
    if st == 'noted':
        where.append("p.note_md IS NOT NULL AND p.note_md <> ''")
    if st == 'nodate':
        where.append('p.pin_at IS NULL')
    if word:
        where.append('(p.title LIKE %s OR p.body_md LIKE %s OR p.source_ref LIKE %s OR p.note_md LIKE %s)')
        w = '%' + word.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
        args += [w, w, w, w]
    # 並べ方：日付・ピン（題名）・ブリコルール × 昇順／降順（列見出しのボタンで切り替える）
    sort = request.args.get('sort') if request.args.get('sort') in ('date', 'title', 'bric') else 'bric'
    desc = request.args.get('dir') == 'desc'
    dr = 'DESC' if desc else 'ASC'
    order = {'date': f"p.pin_at IS NULL, p.pin_at {dr}, b.priority, b.id, p.pin_key",
             'title': f"p.title {dr}, p.id",
             'bric': f"b.priority {dr}, b.id {dr}, p.pin_key {dr}"}[sort]
    rows = q("SELECT p.id, p.title, p.source_ref, p.status, p.rev, p.created_at, p.changed_at, p.confirmed_at, "
             "p.pin_at, p.pin_at_manual, p.note_md, "
             "b.name AS bname, b.id AS bid FROM kitare_mgmt_pins p JOIN kitare_mgmt_bricoleurs b ON b.id = p.bricoleur_id"
             + (' WHERE ' + ' AND '.join(where) if where else '') +
             " ORDER BY " + order + " LIMIT 2000", args)
    from markdown_converter import process_markdown_for_preview
    items = [{'id': r['id'], 'title': r['title'], 'source_ref': r['source_ref'] or '', 'bname': r['bname'],
              'bid': r['bid'], 'status': r['status'], 'status_label': PIN_STATUSES.get(r['status'], r['status']),
              'rev': r['rev'], 'changed': s_dt(r['changed_at']), 'confirmed': s_dt(r['confirmed_at']),
              'pin_date': s_date(r['pin_at']), 'pin_at_manual': r['pin_at_manual'], 'note_md': r['note_md'] or '',
              'note_html': process_markdown_for_preview(r['note_md']) if r['note_md'] else ''} for r in rows]
    brics = q("SELECT id, name FROM kitare_mgmt_bricoleurs ORDER BY priority, id")
    return render_template('kitare_management/pinup.html', role=role, tab='pinup', items=items, brics=brics,
                           bid=bid, st=st, word=word, sort=sort, desc=desc, statuses=PIN_STATUSES,
                           setting_admin=is_setting_admin(),
                           n_nodate=(q("SELECT COUNT(*) AS n FROM kitare_mgmt_pins WHERE pin_at IS NULL",
                                       one=True) or {}).get('n', 0),
                           back=request.full_path.rstrip('?'))


@bp.route('/pinup/<int:pid>')
@login_required
def pin(pid):
    d = _require_bric_viewer()
    if d:
        return d
    uid, role = _ctx()
    p = q("SELECT p.*, b.name AS bname FROM kitare_mgmt_pins p JOIN kitare_mgmt_bricoleurs b ON b.id = p.bricoleur_id "
          "WHERE p.id = %s", (pid,), one=True)
    if not p:
        abort(404)
    from markdown_converter import process_markdown_for_preview
    p['body_html'] = process_markdown_for_preview(p['body_md'] or '') if p['body_md'] else ''
    p['status_label'] = PIN_STATUSES.get(p['status'], p['status'])
    for k in ('created_at', 'changed_at', 'confirmed_at', 'source_at', 'note_at'):
        p[k + '_s'] = s_dt(p[k])
    p['pin_date'] = s_date(p['pin_at'])
    p['note_html'] = process_markdown_for_preview(p['note_md']) if p['note_md'] else ''
    p['note_by_name'] = _user_name(p['note_by']) if p['note_by'] else ''
    revs = q("SELECT * FROM kitare_mgmt_pin_revisions WHERE pin_id = %s ORDER BY rev DESC", (pid,))
    for r in revs:
        r['body_html'] = process_markdown_for_preview(r['body_md'] or '') if r['body_md'] else ''
        r['recorded'] = s_dt(r['recorded_at'])
    return render_template('kitare_management/pin.html', role=role, tab='pinup', p=p, revs=revs)


def _user_name(uid):
    try:
        r = q("SELECT * FROM users WHERE id = %s", (uid,), one=True)
    except Exception:
        return ''
    if not r:
        return ''
    return r.get('name') or r.get('display_name') or r.get('username') or str(uid)


@bp.route('/pinup/<int:pid>/meta', methods=['POST'])
@login_required
def pin_meta(pid):
    """代表日時と備考を書く（編集者以上）．空の日時はブリコルールの値に戻す"""
    d = _require_bric_viewer()
    if d:
        return d
    uid, role = _ctx()
    p = q("SELECT id, pin_at, pin_at_manual, note_md FROM kitare_mgmt_pins WHERE id = %s", (pid,), one=True)
    if not p:
        abort(404)
    f = request.form
    back = f.get('back') or ''
    if not back.startswith(url_for('.pinup')):
        back = url_for('.pin', pid=pid)
    raw = (f.get('pin_at') or '').strip()
    if raw:
        pat = parse_datetime(raw)
        if not pat:
            flash('代表日時は YYYY-MM-DD で入れてください', 'error')
            return redirect(back)
        if s_date(p['pin_at']) != raw[:10]:
            # 日付が変わったときだけ「人が直した」にする（そのまま保存しても手の値にはしない）
            x("UPDATE kitare_mgmt_pins SET pin_at=%s, pin_at_manual=1 WHERE id=%s", (pat, pid))
    elif p['pin_at_manual'] == 1:
        # 空にしたら手の値をやめ，次の実行でブリコルールの値に戻す
        x("UPDATE kitare_mgmt_pins SET pin_at=NULL, pin_at_manual=0 WHERE id=%s", (pid,))
    note = (f.get('note_md') or '').replace('\r\n', '\n').strip()
    if note != (p['note_md'] or ''):
        x("UPDATE kitare_mgmt_pins SET note_md=%s, note_by=%s, note_at=%s WHERE id=%s",
          (note or None, uid, now_jst(), pid))
    flash('代表日時と備考を保存しました', 'ok')
    return redirect(back + (f'#pin{pid}' if back.startswith(url_for('.pinup')) else ''))


@bp.route('/pinup/guess_dates', methods=['POST'])
@login_required
def pinup_guess_dates():
    """日付のないピンに，題名・本文から推定した日付を入れる（人が直したピンは触らない）"""
    d = _require_setting_admin()
    if d:
        return d
    n = m = 0
    for r in q("SELECT id, title, body_md FROM kitare_mgmt_pins WHERE pin_at IS NULL AND pin_at_manual <> 1"):
        g = guess_pin_date(r['title'], r['body_md'])
        if g:
            x("UPDATE kitare_mgmt_pins SET pin_at=%s, pin_at_manual=2 WHERE id=%s", (g, r['id']))
            n += 1
        else:
            m += 1
    flash(f'日付のないピンのうち {n} 件に，題名・本文から推定した日付を入れました'
          + (f'（{m} 件は見つかりませんでした）' if m else ''), 'ok')
    return redirect(request.form.get('back') or url_for('.pinup'))


@bp.route('/pinup/export')
@login_required
def pinup_export():
    """ピンナップの書き出し（持ち込みの形式と同じ）．ブリコルールを指定すればその分だけ"""
    d = _require_bric_viewer()
    if d:
        return d
    bid = parse_int(request.args.get('b'))
    rows = q("SELECT p.*, b.name AS bname FROM kitare_mgmt_pins p JOIN kitare_mgmt_bricoleurs b ON b.id = p.bricoleur_id"
             + (" WHERE p.bricoleur_id = %s" if bid else "") + " ORDER BY b.id, p.pin_key", (bid,) if bid else ())
    out = {'export_type': PIN_EXPORT_TYPE, 'format_version': 1, 'exported_at': s_dt(now_jst()),
           'bricoleur': rows[0]['bname'] if bid and rows else None,
           'pins': [{'key': r['pin_key'], 'title': r['title'], 'body_md': r['body_md'], 'source_ref': r['source_ref'],
                     'source_at': s_ts(r['source_at']) or None, 'pin_at': s_ts(r['pin_at']) or None,
                     'note_md': r['note_md'] or None, 'status': r['status'], 'rev': r['rev'],
                     'bricoleur': r['bname'], 'confirmed_at': s_ts(r['confirmed_at'])} for r in rows]}
    fn = f"kitare_pinup_{'b' + str(bid) if bid else 'all'}_{now_jst().strftime('%Y%m%d_%H%M%S')}.json"
    return Response(json.dumps(out, ensure_ascii=False, indent=1), mimetype='application/json',
                    headers={'Content-Disposition': f'attachment; filename={fn}'})


# ────────────────────────────────────────────
# カードと区画の管理
# ────────────────────────────────────────────

@bp.route('/cards')
@login_required
def cards():
    """旧「カードと区画」．カード台帳とダッシュボードの配置に移った（2026-12-18）"""
    return redirect(url_for('.widgets'))


@bp.route('/cards_old')
@login_required
def cards_old():
    uid, role = _ctx()
    if role not in ('admin', 'editor'):
        return _deny('カードの管理は編集者だけが使えます')
    secs = q("SELECT * FROM kitare_mgmt_sections ORDER BY priority, id")
    rows = q("SELECT * FROM kitare_mgmt_cards ORDER BY priority, id")
    out = []
    for c in rows:
        href, ok = _resolve_card(c)
        out.append({**{k: (s_num(v) if k == 'priority' else v) for k, v in c.items()
                       if k not in ('created_at', 'updated_at')}, 'href': href, 'ok': ok})
    sections = [{**{k: (s_num(v) if k == 'priority' else v) for k, v in s.items() if k != 'updated_at'}}
                for s in secs]
    return render_template('kitare_management/cards.html', role=role, sections=sections, cards=out,
                           audiences=AUDIENCES, edit_id=parse_int(request.args.get('edit')))


@bp.route('/cards/seed', methods=['POST'])
@login_required
def cards_seed():
    uid, role = _ctx()
    if role not in ('admin', 'editor'):
        return _deny()
    now = now_jst()
    have_s = {r['section_key'] for r in q("SELECT section_key FROM kitare_mgmt_sections")}
    for key, title, cf, ct, pr in SEED_SECTIONS:
        if key not in have_s:
            x("INSERT INTO kitare_mgmt_sections (section_key, title, color_from, color_to, priority, updated_at) "
              "VALUES (%s,%s,%s,%s,%s,%s)", (key, title, cf, ct, pr, now))
    have_c = {(r['section_key'], r['label']) for r in q("SELECT section_key, label FROM kitare_mgmt_cards")}
    n = 0
    for sec, label, icon, desc, kind, ep, params, url, aud, pr in SEED_CARDS:
        if (sec, label) in have_c:
            continue
        x("INSERT INTO kitare_mgmt_cards (section_key, label, icon, description, link_kind, endpoint, params, url, "
          "audience, priority, is_active, updated_by, created_at, updated_at) "
          "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,1,%s,%s,%s)",
          (sec, label, icon, desc, kind, ep or None, params or None, url or None, aud, pr, uid, now, now))
        n += 1
    flash(f'初期カードを {n} 枚足しました（既にあるものは足していません）', 'ok')
    return redirect(url_for('.cards'))


@bp.route('/cards/save', methods=['POST'])
@login_required
def card_save():
    uid, role = _ctx()
    if role not in ('admin', 'editor'):
        return _deny()
    f = request.form
    cid = parse_int(f.get('id'))
    label = (f.get('label') or '').strip()
    sec = (f.get('section_key') or '').strip()
    if not label or not sec:
        flash('区画とラベルは必ず入れてください', 'error')
        return redirect(url_for('.cards'))
    kind = 'url' if f.get('link_kind') == 'url' else 'endpoint'
    aud = f.get('audience') if f.get('audience') in AUDIENCES else 'members'
    now = now_jst()
    vals = (sec, label[:128], (f.get('icon') or '').strip()[:16] or None, (f.get('description') or '').strip()[:500] or None,
            kind, (f.get('endpoint') or '').strip() or None, (f.get('params') or '').strip() or None,
            (f.get('url') or '').strip() or None, aud, parse_priority(f.get('priority')),
            1 if f.get('is_active', '1') == '1' else 0, uid)
    if cid:
        x("UPDATE kitare_mgmt_cards SET section_key=%s, label=%s, icon=%s, description=%s, link_kind=%s, endpoint=%s, "
          "params=%s, url=%s, audience=%s, priority=%s, is_active=%s, updated_by=%s, updated_at=%s WHERE id=%s",
          vals + (now, cid))
    else:
        x("INSERT INTO kitare_mgmt_cards (section_key, label, icon, description, link_kind, endpoint, params, url, "
          "audience, priority, is_active, updated_by, created_at, updated_at) "
          "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", vals + (now, now))
    flash('カードを保存しました', 'ok')
    return redirect(url_for('.cards'))


@bp.route('/cards/<int:cid>/delete', methods=['POST'])
@login_required
def card_delete(cid):
    uid, role = _ctx()
    if role not in ('admin', 'editor'):
        return _deny()
    x("DELETE FROM kitare_mgmt_cards WHERE id = %s", (cid,))
    flash('カードを削除しました', 'ok')
    return redirect(url_for('.cards'))


@bp.route('/sections/save', methods=['POST'])
@login_required
def section_save():
    uid, role = _ctx()
    if role not in ('admin', 'editor'):
        return _deny()
    f = request.form
    sid = parse_int(f.get('id'))
    key = (f.get('section_key') or '').strip()
    title = (f.get('title') or '').strip()
    if not key or not title:
        flash('区画のキーと見出しは必ず入れてください', 'error')
        return redirect(url_for('.cards'))
    vals = (key[:64], title[:128], (f.get('color_from') or '#2b4c7e')[:16], (f.get('color_to') or '#1b3358')[:16],
            parse_priority(f.get('priority')), 1 if f.get('is_active', '1') == '1' else 0, now_jst())
    try:
        if sid:
            old = q("SELECT section_key FROM kitare_mgmt_sections WHERE id = %s", (sid,), one=True)
            x("UPDATE kitare_mgmt_sections SET section_key=%s, title=%s, color_from=%s, color_to=%s, priority=%s, "
              "is_active=%s, updated_at=%s WHERE id=%s", vals + (sid,))
            if old and old['section_key'] != key:
                x("UPDATE kitare_mgmt_cards SET section_key=%s WHERE section_key=%s", (key, old['section_key']))
        else:
            x("INSERT INTO kitare_mgmt_sections (section_key, title, color_from, color_to, priority, is_active, "
              "updated_at) VALUES (%s,%s,%s,%s,%s,%s,%s)", vals)
        flash('区画を保存しました', 'ok')
    except mysql.connector.IntegrityError:
        flash(f'区画のキー「{key}」は既にあります', 'error')
    return redirect(url_for('.cards'))


# ────────────────────────────────────────────
# ビュー（admin だけ）
# ────────────────────────────────────────────

@bp.route('/view_as', methods=['POST'])
@login_required
def view_as():
    """admin の表示を切り替える．view_id が空なら設定ビューに戻す"""
    _ctx()
    if g.kmgmt_real_role != 'admin':
        return _deny()
    vid = request.form.get('view_id')
    if vid == ADMIN_READ_VIEW:
        session[VIEW_AS_KEY] = ADMIN_READ_VIEW
    elif parse_int(vid):
        session[VIEW_AS_KEY] = parse_int(vid)
    else:
        session.pop(VIEW_AS_KEY, None)
    return redirect(request.referrer or url_for('.index'))


@bp.route('/views')
@login_required
def views_page():
    uid, role = _ctx()
    if role != 'admin':
        return _deny('ビューの設定は admin（設定ビュー）だけが使えます')
    try:
        cat_counts = {r['category']: r['n'] for r in
                      q("SELECT category, COUNT(*) AS n FROM users GROUP BY category") if r['category']}
    except Exception:
        cat_counts = {}
    rows = q("SELECT * FROM kitare_mgmt_views ORDER BY priority, id")
    items = [{'id': v['id'], 'label': v['label'], 'principal_kind': v['principal_kind'],
              'principal_name': v['principal_name'], 'role': v['role'], 'priority': s_num(v['priority']),
              'is_active': v['is_active'],
              'n_users': cat_counts.get(v['principal_name']) if v['principal_kind'] == 'category' else None}
             for v in rows]
    group_names = sorted({GROUP_BUSINESS, GROUP_COMMITTEE, GROUP_CHAIR, GROUP_EDITOR}
                         | {v['principal_name'] for v in rows if v['principal_kind'] == 'group'})
    return render_template('kitare_management/views.html', role=role, items=items, roles=VIEW_ROLES,
                           kinds=VIEW_KINDS, group_names=group_names,
                           categories=sorted(c for c in cat_counts if c != 'admin'))


@bp.route('/views/save', methods=['POST'])
@login_required
def view_save():
    uid, role = _ctx()
    if role != 'admin':
        return _deny()
    f = request.form
    vid = parse_int(f.get('id'))
    kind = 'category' if f.get('principal_kind') == 'category' else 'group'
    name = (f.get('principal_name') or '').strip()[:128]
    if not name:
        flash('ユーザグループ名またはカテゴリ名を入れてください', 'error')
        return redirect(url_for('.views_page'))
    if kind == 'category' and name == 'admin':
        flash('カテゴリ admin の人はつねに設定ビューで見ます．ビューには入れられません', 'error')
        return redirect(url_for('.views_page'))
    label = (f.get('label') or '').strip()[:128] or name
    vrole = 'editor' if f.get('role') == 'editor' else 'viewer'
    now = now_jst()
    vals = (label, kind, name, vrole, parse_priority(f.get('priority')),
            1 if f.get('is_active', '1') == '1' else 0, uid)
    try:
        if vid:
            x("UPDATE kitare_mgmt_views SET label=%s, principal_kind=%s, principal_name=%s, role=%s, priority=%s, "
              "is_active=%s, updated_by=%s, updated_at=%s WHERE id=%s", vals + (now, vid))
        else:
            x("INSERT INTO kitare_mgmt_views (label, principal_kind, principal_name, role, priority, is_active, "
              "updated_by, created_at, updated_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)", vals + (now, now))
        flash('ビューを保存しました', 'ok')
    except mysql.connector.IntegrityError:
        flash(f'{VIEW_KINDS[kind]}「{name}」のビューは既にあります', 'error')
    return redirect(url_for('.views_page'))


@bp.route('/views/<int:vid>/delete', methods=['POST'])
@login_required
def view_delete(vid):
    uid, role = _ctx()
    if role != 'admin':
        return _deny()
    x("DELETE FROM kitare_mgmt_views WHERE id = %s", (vid,))
    if session.get(VIEW_AS_KEY) == vid:
        session.pop(VIEW_AS_KEY, None)
    flash('ビューを削除しました（そのグループ／カテゴリの人は，ほかのビューに当たらなければ使えなくなります）', 'ok')
    return redirect(url_for('.views_page'))


@bp.route('/views/seed', methods=['POST'])
@login_required
def views_seed():
    uid, role = _ctx()
    if role != 'admin':
        return _deny()
    conn = _conn()
    try:
        cur = conn.cursor()
        n = _seed_views(cur, uid)
        conn.commit()
        cur.close()
    finally:
        conn.close()
    flash(f'初期ビューを {n} 件足しました（既にあるものは足していません）', 'ok')
    return redirect(url_for('.views_page'))


# ────────────────────────────────────────────
# データの書き出し・取り込み（admin だけ）
#   書き出した JSON をそのまま取り込めば完全に元どおりになる（このアプリの表すべて）
# ────────────────────────────────────────────

def _jsonable(v):
    if isinstance(v, (datetime.datetime, datetime.date)):
        return s_ts(v) if isinstance(v, datetime.datetime) else v.isoformat()
    if isinstance(v, Decimal):
        return str(v)
    return v


@bp.route('/data')
@login_required
def data_page():
    uid, role = _ctx()
    if role != 'admin':
        return _deny('データの書き出し・取り込みは admin だけが使えます')
    counts = [{'table': t, 'n': q(f"SELECT COUNT(*) AS n FROM `{t}`", one=True)['n']} for t in OWN_TABLES]
    return render_template('kitare_management/data.html', role=role, counts=counts)


@bp.route('/data/export')
@login_required
def data_export():
    uid, role = _ctx()
    if role != 'admin':
        return _deny()
    out = {'export_type': 'kitare_management_data', 'format_version': 1, 'exported_at': s_dt(now_jst()),
           'tables': {}}
    for t in OWN_TABLES:
        out['tables'][t] = [{k: _jsonable(v) for k, v in r.items()} for r in q(f"SELECT * FROM `{t}` ORDER BY id")]
    body = json.dumps(out, ensure_ascii=False, indent=1)
    fn = f"kitare_management_data_{now_jst().strftime('%Y%m%d_%H%M%S')}.json"
    return Response(body, mimetype='application/json',
                    headers={'Content-Disposition': f"attachment; filename={fn}"})


@bp.route('/data/import', methods=['POST'])
@login_required
def data_import():
    uid, role = _ctx()
    if role != 'admin':
        return _deny()
    fs = request.files.get('file')
    try:
        data = json.loads(fs.read().decode('utf-8')) if fs else None
        assert data and data.get('export_type') == 'kitare_management_data'
    except Exception:
        flash('キターレ_管理運営の書き出しファイルではありません', 'error')
        return redirect(url_for('.data_page'))
    conn = _conn()
    try:
        cur = conn.cursor()
        for t in OWN_TABLES:
            rows = (data.get('tables') or {}).get(t)
            if rows is None:
                continue
            cur.execute(f"DELETE FROM `{t}`")
            for r in rows:
                cols = list(r.keys())
                cur.execute(f"INSERT INTO `{t}` ({','.join('`'+c+'`' for c in cols)}) "
                            f"VALUES ({','.join(['%s']*len(cols))})", [r[c] for c in cols])
        conn.commit()
        flash('取り込みました（このアプリの表を書き出しの内容で置き換えました）', 'ok')
    except Exception as e:
        conn.rollback()
        flash(f'取り込めませんでした（何も変えていません）：{e}', 'error')
    finally:
        conn.close()
    return redirect(url_for('.data_page'))
