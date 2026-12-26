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
stl_management - 表・権限・集計（画面と artapi.py の両方から使う）

権限
  admin   … users.category='admin'．すべて．
  staff   … 事務局．えすてぃマネの事務局（stl_staff の active）と，ビューで「事務局」にしたグループ／カテゴリ
  reader  … 概況の閲覧者．ビューで「概況の閲覧者」にしたグループ／カテゴリ．
            団体台帳・執行の集計・公開済みの概況報告だけを見る（請求の明細・領収書・連絡は見えない）
  団体の人 … えすてぃマネの名簿（stl_team_member）．editor は請求の入力・提出，viewer は見るだけ
  1人が reader と団体の人を兼ねることがある．

金額は円の整数．日時は JST の DATETIME．執行済額・残額・執行率は保存せず，請求の明細から毎回数える．
"""
import datetime
import json
import logging
import re
import unicodedata
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse

import mysql.connector
from pytz import timezone

from db import DatabaseConfig

JST = timezone('Asia/Tokyo')
GROUP_STL = 'STL管理'          # えすてぃマネの管理グループと同じ名前

VIEW_ROLES = {'staff': '事務局', 'reader': '概況の閲覧者'}
VIEW_KINDS = {'group': 'ユーザグループ', 'category': 'カテゴリ'}
AWARD_STATUS = {'active': '活動中', 'none': '採択なし・辞退', 'closed': '終了'}
CLAIM_STATUS = {'draft': '下書き', 'submitted': '確認待ち', 'returned': '差し戻し',
                'approved': '確定', 'cancelled': '取りやめ'}
CARD_AUDIENCES = {'all': '学生も', 'office': '概況の閲覧者まで', 'staff': '事務局だけ'}
CHANNELS = {'all': '全体連絡', 'team': '団体', 'staff': '事務局内'}
LOG_ACTIONS = {'submit': '提出', 'withdraw': '取り下げ', 'approve': '確定', 'return': '差し戻し',
               'reopen': '確定の取り消し', 'cancel': '取りやめ', 'staff_edit': '事務局が修正',
               'import': '台帳から取り込み', 'import_update': '台帳の変更を反映'}

_T = ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"
DDL = {
    'stl_mgmt_awards': """CREATE TABLE IF NOT EXISTS `stl_mgmt_awards` (
  `id` int NOT NULL AUTO_INCREMENT,
  `team_id` int NOT NULL COMMENT 'stl_team.id（団体の正本は えすてぃマネ）',
  `team_no` int DEFAULT NULL COMMENT '台帳の No．請求番号に使う',
  `entry_kind` varchar(32) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '応募枠（継続・新規）',
  `project` varchar(500) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '事業名',
  `applied_yen` int DEFAULT NULL COMMENT '申請額',
  `granted_yen` int DEFAULT NULL COMMENT '採択額',
  `status` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'active' COMMENT 'active / none / closed',
  `note` text COLLATE utf8mb4_unicode_ci COMMENT '事務局メモ（学生には見せない）',
  `priority` decimal(8,2) NOT NULL DEFAULT '100.00',
  `updated_by` int DEFAULT NULL,
  `created_at` datetime DEFAULT NULL,
  `updated_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_stlm_award_team` (`team_id`)
""" + _T,
    'stl_mgmt_claims': """CREATE TABLE IF NOT EXISTS `stl_mgmt_claims` (
  `id` int NOT NULL AUTO_INCREMENT,
  `team_id` int NOT NULL,
  `fiscal_year` int NOT NULL,
  `seq` int DEFAULT NULL COMMENT '団体の中の通し番号．はじめて提出したときに付ける',
  `claim_no` varchar(32) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '請求番号 年度-団体No-通し番号',
  `title` varchar(200) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '件名',
  `note` text COLLATE utf8mb4_unicode_ci COMMENT '団体から事務局への補足',
  `status` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'draft'
    COMMENT 'draft / submitted / returned / approved / cancelled',
  `version` int NOT NULL DEFAULT '1' COMMENT '書き換えのたびに増える．画面で見た版と違えば操作を受け付けない',
  `source` varchar(8) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'app' COMMENT 'app / ledger（台帳から取り込み）',
  `ledger_key` varchar(32) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '請求書提出日#その日の何件目か（取り込みの照合用）',
  `submitted_at` datetime DEFAULT NULL,
  `submitted_by` int DEFAULT NULL,
  `decided_at` datetime DEFAULT NULL COMMENT '確定・差し戻しの日時',
  `decided_by` int DEFAULT NULL,
  `decide_note` text COLLATE utf8mb4_unicode_ci COMMENT '事務局から団体へのひとこと',
  `created_by` int DEFAULT NULL,
  `created_at` datetime DEFAULT NULL,
  `updated_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_stlm_claim_seq` (`team_id`,`seq`),
  UNIQUE KEY `uq_stlm_claim_ledger` (`team_id`,`ledger_key`),
  KEY `idx_stlm_claim_fy` (`fiscal_year`,`status`)
""" + _T,
    'stl_mgmt_claim_items': """CREATE TABLE IF NOT EXISTS `stl_mgmt_claim_items` (
  `id` int NOT NULL AUTO_INCREMENT,
  `claim_id` int NOT NULL,
  `line_no` int NOT NULL,
  `spent_on` date DEFAULT NULL COMMENT '支払った日',
  `label` varchar(500) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT '' COMMENT '精算内訳',
  `amount_yen` int DEFAULT NULL,
  `note` varchar(500) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_stlm_item_claim` (`claim_id`,`line_no`)
""" + _T,
    'stl_mgmt_claim_log': """CREATE TABLE IF NOT EXISTS `stl_mgmt_claim_log` (
  `id` int NOT NULL AUTO_INCREMENT,
  `claim_id` int NOT NULL,
  `version` int NOT NULL,
  `action` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL,
  `actor_id` int DEFAULT NULL,
  `actor_name` varchar(200) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT '',
  `note` text COLLATE utf8mb4_unicode_ci,
  `total_yen` int DEFAULT NULL,
  `snapshot` mediumtext COLLATE utf8mb4_unicode_ci COMMENT 'その時点の明細（JSON）',
  `created_at` datetime NOT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_stlm_log_claim` (`claim_id`,`id`)
""" + _T,
    'stl_mgmt_files': """CREATE TABLE IF NOT EXISTS `stl_mgmt_files` (
  `id` int NOT NULL AUTO_INCREMENT,
  `owner_kind` varchar(8) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT 'claim / post',
  `owner_id` int NOT NULL,
  `name` varchar(255) COLLATE utf8mb4_unicode_ci NOT NULL,
  `stored_name` varchar(64) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT 'data/files/ の中の名前',
  `mime` varchar(128) COLLATE utf8mb4_unicode_ci NOT NULL,
  `size_bytes` int NOT NULL,
  `uploaded_by` int DEFAULT NULL,
  `created_at` datetime NOT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_stlm_file_owner` (`owner_kind`,`owner_id`)
""" + _T,
    'stl_mgmt_posts': """CREATE TABLE IF NOT EXISTS `stl_mgmt_posts` (
  `id` int NOT NULL AUTO_INCREMENT,
  `fiscal_year` int NOT NULL,
  `channel` varchar(8) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT 'all / team / staff',
  `team_id` int NOT NULL DEFAULT '0' COMMENT 'channel=team のときの団体．ほかは 0',
  `parent_id` int DEFAULT NULL COMMENT '返信なら親の id（1段）',
  `kind` varchar(8) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'user' COMMENT 'user / system（請求の動きの自動記録）',
  `claim_id` int DEFAULT NULL,
  `user_id` int DEFAULT NULL,
  `author_name` varchar(200) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT '',
  `body_md` mediumtext COLLATE utf8mb4_unicode_ci,
  `created_at` datetime NOT NULL,
  `edited_at` datetime DEFAULT NULL,
  `deleted_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_stlm_post_ch` (`fiscal_year`,`channel`,`team_id`,`parent_id`),
  KEY `idx_stlm_post_parent` (`parent_id`)
""" + _T,
    'stl_mgmt_reactions': """CREATE TABLE IF NOT EXISTS `stl_mgmt_reactions` (
  `id` int NOT NULL AUTO_INCREMENT,
  `post_id` int NOT NULL,
  `user_id` int NOT NULL,
  `reactor_name` varchar(200) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT '',
  `rx` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT 'リアクションの種類（good など）',
  `created_at` datetime NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_stlm_rx` (`post_id`,`user_id`,`rx`)
""" + _T,
    'stl_mgmt_reads': """CREATE TABLE IF NOT EXISTS `stl_mgmt_reads` (
  `id` int NOT NULL AUTO_INCREMENT,
  `user_id` int NOT NULL,
  `fiscal_year` int NOT NULL,
  `channel` varchar(8) COLLATE utf8mb4_unicode_ci NOT NULL,
  `team_id` int NOT NULL DEFAULT '0',
  `last_post_id` int NOT NULL DEFAULT '0' COMMENT 'ここまで読んだ',
  `read_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_stlm_read` (`user_id`,`fiscal_year`,`channel`,`team_id`)
""" + _T,
    'stl_mgmt_briefs': """CREATE TABLE IF NOT EXISTS `stl_mgmt_briefs` (
  `id` int NOT NULL AUTO_INCREMENT,
  `fiscal_year` int NOT NULL,
  `as_of` date NOT NULL COMMENT 'いつ時点の概況か',
  `title` varchar(255) COLLATE utf8mb4_unicode_ci NOT NULL,
  `body_md` mediumtext COLLATE utf8mb4_unicode_ci,
  `status` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'draft' COMMENT 'draft / published',
  `version` int NOT NULL DEFAULT '1',
  `published_at` datetime DEFAULT NULL,
  `published_by` int DEFAULT NULL,
  `updated_by` int DEFAULT NULL,
  `created_at` datetime DEFAULT NULL,
  `updated_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_stlm_brief` (`fiscal_year`,`status`,`as_of`)
""" + _T,
    'stl_mgmt_cards': """CREATE TABLE IF NOT EXISTS `stl_mgmt_cards` (
  `id` int NOT NULL AUTO_INCREMENT,
  `label` varchar(128) COLLATE utf8mb4_unicode_ci NOT NULL,
  `icon` varchar(16) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `description` varchar(500) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `target` text COLLATE utf8mb4_unicode_ci COMMENT 'https://… ／ /… ／ endpoint?名前=値',
  `audience` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'staff' COMMENT 'all / office / staff',
  `priority` decimal(8,2) NOT NULL DEFAULT '100.00',
  `is_active` tinyint(1) NOT NULL DEFAULT '1',
  `updated_by` int DEFAULT NULL,
  `created_at` datetime DEFAULT NULL,
  `updated_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`)
""" + _T,
    'stl_mgmt_views': """CREATE TABLE IF NOT EXISTS `stl_mgmt_views` (
  `id` int NOT NULL AUTO_INCREMENT,
  `label` varchar(128) COLLATE utf8mb4_unicode_ci NOT NULL,
  `principal_kind` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'group',
  `principal_name` varchar(128) COLLATE utf8mb4_unicode_ci NOT NULL,
  `role` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'reader' COMMENT 'staff / reader',
  `priority` decimal(8,2) NOT NULL DEFAULT '100.00',
  `is_active` tinyint(1) NOT NULL DEFAULT '1',
  `updated_by` int DEFAULT NULL,
  `created_at` datetime DEFAULT NULL,
  `updated_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_stlm_view` (`principal_kind`,`principal_name`)
""" + _T,
    'stl_mgmt_settings': """CREATE TABLE IF NOT EXISTS `stl_mgmt_settings` (
  `id` int NOT NULL AUTO_INCREMENT,
  `skey` varchar(64) COLLATE utf8mb4_unicode_ci NOT NULL,
  `svalue` mediumtext COLLATE utf8mb4_unicode_ci,
  `updated_by` int DEFAULT NULL,
  `updated_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_stlm_setting` (`skey`)
""" + _T,
}
OWN_TABLES = list(DDL)

SEED_VIEWS = [
    ('STL管理', 'group', GROUP_STL, 'staff', 10),
    ('業務会議', 'group', '北近畿地域連携機構_業務会議', 'reader', 20),
    ('運営委員会_委員長', 'group', '北近畿地域連携機構_運営委員会_委員長', 'reader', 30),
    ('運営委員会', 'group', '北近畿地域連携機構_運営委員会', 'reader', 40),
]
SEED_CARDS = [
    ('えすてぃマネ', '🚀', '活動報告書を書く・読む・受理する', 'stl.index', 'all', 10),
    ('団体と名簿', '👥', '団体の登録とメンバーの追加（えすてぃマネ）', 'stl.manage_teams', 'staff', 20),
    ('STL の集約結果', '🌱', '年度ごとの STL の一覧と継続による変遷（Sトラ）', 's_trajectory.ledgers_summary_page?kind=stl',
     'office', 30),
    ('キターレ_管理運営', '🧵', '北近畿地域連携機構の管理運営', 'kitare_management.index', 'office', 40),
]
DEFAULT_GUIDE = ('- 1回の請求に，支払った日・内訳・金額を1行ずつ入れます．\n'
                 '- 領収書の写し（写真か PDF）を付けてください．\n'
                 '- 提出すると事務局に届き，事務局が確かめると「確定」になります．')


# ── 日時・数の小道具 ─────────────────────────────

def now_jst():
    return datetime.datetime.now(JST).replace(tzinfo=None, microsecond=0)


def fy_of(d):
    return d.year if d.month >= 4 else d.year - 1


def current_fy():
    return fy_of(now_jst())


def s_dt(v):
    return v.strftime('%Y-%m-%d %H:%M') if isinstance(v, datetime.datetime) else (str(v) if v else '')


def s_date(v):
    if isinstance(v, datetime.datetime):
        v = v.date()
    return v.isoformat() if isinstance(v, datetime.date) else (str(v)[:10] if v else '')


def nfkc(v):
    return unicodedata.normalize('NFKC', str(v or '')).strip()


def parse_int(v):
    try:
        return int(nfkc(v))
    except ValueError:
        return None


YEN_MAX = 100_000_000


def parse_yen(v):
    """金額．全角・カンマ・「円」「¥」を受け付ける．(値 or None, 読めたか)．空は (None, True)"""
    t = re.sub(r'[,\s円¥\\]', '', nfkc(v))
    if not t:
        return None, True
    if not re.fullmatch(r'\d{1,9}', t) or int(t) > YEN_MAX:
        return None, False
    return int(t), True


def parse_date(v):
    t = nfkc(v).replace('/', '-').replace('.', '-')
    m = re.fullmatch(r'(\d{4})-(\d{1,2})-(\d{1,2})', t)
    try:
        return datetime.date(*map(int, m.groups())) if m else None
    except ValueError:
        return None


def parse_priority(v, default='100.00'):
    try:
        d = Decimal(nfkc(v) or default).quantize(Decimal('0.01'))
        return d if abs(d) < 1000000 else Decimal(default)
    except (InvalidOperation, ValueError):
        return Decimal(default)


def pct(a, b):
    """執行率（%．小数1桁）．採択額が無い・0 のときは None"""
    return round(a * 100 / b, 1) if b else None


def clean_target(v):
    """カードの飛び先．https?://…，/…，または endpoint（名前.名前?a=b）だけを受け付ける"""
    v = (v or '').strip()
    if v.startswith('/') and not v.startswith('//') and '\\' not in v:
        return v
    if re.match(r'https?://', v, re.I) and urlparse(v).netloc:
        return v
    return v if re.fullmatch(r'[A-Za-z_]\w*\.[A-Za-z_]\w*(\?[^\s]*)?', v) else None


# ── DB ────────────────────────────────────────

def conn():
    return mysql.connector.connect(**DatabaseConfig.default())


def q(sql, args=(), one=False):
    c = conn()
    try:
        cur = c.cursor(dictionary=True)
        cur.execute(sql, args)
        rows = cur.fetchall()
        cur.close()
        return (rows[0] if rows else None) if one else rows
    finally:
        c.close()


class tx:
    """with tx() as cur: … 例外が出たら全部取り消す"""

    def __enter__(self):
        self.c = conn()
        self.c.autocommit = False
        self.cur = self.c.cursor(dictionary=True)
        return self.cur

    def __exit__(self, et, ev, tb):
        try:
            self.c.rollback() if et else self.c.commit()
        finally:
            self.cur.close()
            self.c.close()
        return False


def x(sql, args=()):
    with tx() as cur:
        cur.execute(sql, args)
        return cur.lastrowid


def ph(ids):
    return ','.join(['%s'] * len(ids))


_schema_ready = False


def ensure_schema():
    """表がまだ無ければ作る（アプシャの tables[] と同じ DDL）．はじめて作ったときだけ初期のビューとカードを入れる"""
    global _schema_ready
    if _schema_ready:
        return
    have = {r['t'] for r in q("SELECT table_name AS t FROM information_schema.tables "
                              "WHERE table_schema = DATABASE() AND table_name LIKE 'stl\\_%'")}
    with tx() as cur:
        for t in OWN_TABLES:
            if t not in have:
                cur.execute(DDL[t])
    if not get_setting('seeded'):
        with tx() as cur:
            seed_views(cur)
            seed_cards(cur)
        set_setting('seeded', s_dt(now_jst()))
    _schema_ready = True


def seed_views(cur, uid=None):
    n = 0
    for label, kind, name, role, pr in SEED_VIEWS:
        cur.execute("INSERT IGNORE INTO stl_mgmt_views (label, principal_kind, principal_name, role, priority, is_active, "
                    "updated_by, created_at, updated_at) VALUES (%s,%s,%s,%s,%s,1,%s,%s,%s)",
                    (label, kind, name, role, pr, uid, now_jst(), now_jst()))
        n += max(0, cur.rowcount or 0)
    return n


def seed_cards(cur, uid=None):
    cur.execute("SELECT label FROM stl_mgmt_cards")
    have, n = {r['label'] for r in cur.fetchall()}, 0
    for label, icon, desc, target, aud, pr in SEED_CARDS:
        if label not in have:
            cur.execute("INSERT INTO stl_mgmt_cards (label, icon, description, target, audience, priority, is_active, "
                        "updated_by, created_at, updated_at) VALUES (%s,%s,%s,%s,%s,%s,1,%s,%s,%s)",
                        (label, icon, desc, target, aud, pr, uid, now_jst(), now_jst()))
            n += 1
    return n


def get_setting(key, default=None):
    r = q("SELECT svalue FROM stl_mgmt_settings WHERE skey = %s", (key,), one=True)
    return r['svalue'] if r and r['svalue'] is not None else default


def set_setting(key, value, uid=None):
    x("INSERT INTO stl_mgmt_settings (skey, svalue, updated_by, updated_at) VALUES (%s,%s,%s,%s) "
      "ON DUPLICATE KEY UPDATE svalue=VALUES(svalue), updated_by=VALUES(updated_by), updated_at=VALUES(updated_at)",
      (key, value, uid, now_jst()))


def manager_ready():
    """えすてぃマネの表（団体の正本）がこのサイトにあるか"""
    r = q("SELECT COUNT(*) AS n FROM information_schema.tables WHERE table_schema = DATABASE() "
          "AND table_name IN ('stl_team','stl_team_member')", one=True)
    return r['n'] == 2


# ── 権限 ──────────────────────────────────────

def user_name(uid):
    r = q("SELECT full_name, email FROM users WHERE id = %s", (uid,), one=True) if uid else None
    return ((r['full_name'] or r['email'] or f'利用者{uid}') if r else '') or ''


def _in_group(uid, name):
    try:
        from ..user_groups.utils import user_is_in_group
        return bool(user_is_in_group(uid, name))
    except Exception as e:
        logging.warning('stl_management user_is_in_group(%s): %s', name, e)
        return False


def active_views():
    return q("SELECT * FROM stl_mgmt_views WHERE is_active = 1 ORDER BY priority, id")


def role_of(uid):
    """'admin' / 'staff' / 'reader' / None．団体の人かどうかは teams_of で見る"""
    u = q("SELECT category FROM users WHERE id = %s", (uid,), one=True) if uid else None
    if not u:
        return None
    if u['category'] == 'admin':
        return 'admin'
    try:
        if q("SELECT 1 AS k FROM stl_staff WHERE user_id = %s AND active = 1 LIMIT 1", (uid,), one=True):
            return 'staff'
    except mysql.connector.Error as e:
        logging.warning('stl_management stl_staff: %s', e)
    best = None
    for v in active_views():
        hit = (u['category'] == v['principal_name']) if v['principal_kind'] == 'category' \
            else _in_group(uid, v['principal_name'])
        if hit:
            if v['role'] == 'staff':
                return 'staff'
            best = 'reader'
    return best


def teams_of(uid):
    """{team_id: 'editor'|'viewer'}"""
    if not uid:
        return {}
    return {r['team_id']: r['role'] for r in
            q("SELECT m.team_id, m.role FROM stl_team_member m JOIN stl_team t ON t.id = m.team_id "
              "WHERE m.user_id = %s", (uid,))}


# ── 団体と金額 ────────────────────────────────

def fiscal_years():
    ys = {r['y'] for r in q("SELECT DISTINCT fiscal_year AS y FROM stl_team")} | {current_fy()}
    return sorted(ys, reverse=True)


def money_of(team_ids):
    """{team_id: {'approved','submitted','open','n_submitted','n_approved'}}．open＝下書きと差し戻し"""
    out = {i: dict(approved=0, submitted=0, open=0, n_submitted=0, n_approved=0) for i in team_ids}
    if not team_ids:
        return out
    for r in q(f"SELECT c.team_id, c.status, COUNT(DISTINCT c.id) AS n, COALESCE(SUM(i.amount_yen),0) AS yen "
               f"FROM stl_mgmt_claims c LEFT JOIN stl_mgmt_claim_items i ON i.claim_id = c.id "
               f"WHERE c.team_id IN ({ph(team_ids)}) GROUP BY c.team_id, c.status", tuple(team_ids)):
        d, yen = out[r['team_id']], int(r['yen'])
        if r['status'] == 'approved':
            d['approved'], d['n_approved'] = yen, r['n']
        elif r['status'] == 'submitted':
            d['submitted'], d['n_submitted'] = yen, r['n']
        elif r['status'] in ('draft', 'returned'):
            d['open'] += yen
    return out


def teams(fy=None, ids=None):
    """団体の行（えすてぃマネの団体＋採択の台帳＋執行の集計）．fy か ids で絞る"""
    if ids is not None and not ids:
        return []
    where, args = [], []
    if fy is not None:
        where.append('t.fiscal_year = %s'); args.append(fy)
    if ids is not None:
        where.append(f't.id IN ({ph(ids)})'); args += list(ids)
    rows = q("SELECT t.id, t.fiscal_year, t.name, t.summary, t.active, a.id AS award_id, a.team_no, a.entry_kind, "
             "a.project, a.applied_yen, a.granted_yen, a.status, a.note, a.priority, "
             "(SELECT COUNT(*) FROM stl_team_member m WHERE m.team_id = t.id) AS n_members "
             "FROM stl_team t LEFT JOIN stl_mgmt_awards a ON a.team_id = t.id "
             + ('WHERE ' + ' AND '.join(where) if where else '') +
             " ORDER BY t.fiscal_year DESC, a.id IS NULL, a.priority, a.team_no, t.display_order, t.name", tuple(args))
    m = money_of([r['id'] for r in rows])
    for r in rows:
        r.update(m[r['id']])
        g = r['granted_yen']
        r['remain'] = None if g is None else g - r['approved']
        r['remain_after'] = None if g is None else g - r['approved'] - r['submitted']
        r['rate'] = pct(r['approved'], g)
        r['status_label'] = AWARD_STATUS.get(r['status'], '台帳未登録') if r['award_id'] else '台帳未登録'
        r['running'] = bool(r['active']) and r['status'] == 'active'
        r['can_claim'] = r['running'] and (g or 0) > 0
        r['priority'] = f"{r['priority']:.2f}" if r['priority'] is not None else '100.00'
    return rows


def team(tid):
    r = teams(ids=[tid])
    return r[0] if r else None


def totals(rows):
    """団体の行の合計．執行率は採択額の合計に対する確定額の合計"""
    s = {k: sum((r[k] or 0) for r in rows) for k in
         ('applied_yen', 'granted_yen', 'approved', 'submitted', 'n_submitted')}
    s['n'] = len(rows)
    s['n_running'] = sum(1 for r in rows if r['running'])
    s['remain'] = s['granted_yen'] - s['approved']
    s['rate'] = pct(s['approved'], s['granted_yen'])
    return s


def reports_of(rows, today=None):
    """えすてぃマネの報告書の提出状況（読むだけ）．{team_id: {n, last, this_month, unreceived}}．表が無ければ None"""
    ids = [r['id'] for r in rows]
    if not ids:
        return {}
    t = today or now_jst().date()
    m0 = datetime.datetime(t.year, t.month, 1)
    m1 = datetime.datetime(t.year + (t.month == 12), t.month % 12 + 1, 1)
    try:
        got = q(f"SELECT team_id, COUNT(*) AS n, MAX(submitted_at) AS last, "
                f"SUM(submitted_at >= %s AND submitted_at < %s) AS this_month, SUM(received_at IS NULL) AS unreceived "
                f"FROM stl_report WHERE status = 'submitted' AND submitted_at IS NOT NULL AND team_id IN ({ph(ids)}) "
                f"GROUP BY team_id", (m0, m1, *ids))
    except mysql.connector.Error as e:
        logging.warning('stl_management stl_report: %s', e)
        return None
    out = {i: {'n': 0, 'last': '', 'this_month': 0, 'unreceived': 0} for i in ids}
    for r in got:
        out[r['team_id']] = {'n': int(r['n']), 'last': s_date(r['last']), 'this_month': int(r['this_month'] or 0),
                             'unreceived': int(r['unreceived'] or 0)}
    return out


# ── 請求 ──────────────────────────────────────

def items_of(claim_ids):
    out = {i: [] for i in claim_ids}
    if claim_ids:
        for r in q(f"SELECT * FROM stl_mgmt_claim_items WHERE claim_id IN ({ph(claim_ids)}) ORDER BY claim_id, line_no, id",
                   tuple(claim_ids)):
            out[r['claim_id']].append(r)
    return out


def claims(where='', args=()):
    rows = q("SELECT c.*, t.name AS team_name, a.team_no, us.full_name AS submitter, ud.full_name AS decider, "
             "(SELECT COALESCE(SUM(amount_yen),0) FROM stl_mgmt_claim_items i WHERE i.claim_id = c.id) AS total, "
             "(SELECT COUNT(*) FROM stl_mgmt_claim_items i WHERE i.claim_id = c.id) AS n_items, "
             "(SELECT COUNT(*) FROM stl_mgmt_files f WHERE f.owner_kind='claim' AND f.owner_id = c.id) AS n_files "
             "FROM stl_mgmt_claims c JOIN stl_team t ON t.id = c.team_id "
             "LEFT JOIN stl_mgmt_awards a ON a.team_id = c.team_id "
             "LEFT JOIN users us ON us.id = c.submitted_by LEFT JOIN users ud ON ud.id = c.decided_by "
             + (f"WHERE {where} " if where else '') +
             "ORDER BY COALESCE(c.submitted_at, c.updated_at) DESC, c.id DESC", tuple(args))
    for r in rows:
        r['total'] = int(r['total'])
        r['status_label'] = CLAIM_STATUS.get(r['status'], r['status'])
        r['submitted_s'] = s_date(r['submitted_at']) if r['source'] == 'ledger' else s_dt(r['submitted_at'])
        r['decided_s'] = s_dt(r['decided_at'])
    return rows


def claim(cid):
    r = claims('c.id = %s', (cid,))
    return r[0] if r else None


def snapshot(cur, cid):
    """(合計, 明細の JSON)．同じ取引の中で読む"""
    cur.execute("SELECT line_no, spent_on, label, amount_yen, note FROM stl_mgmt_claim_items WHERE claim_id = %s "
                "ORDER BY line_no, id", (cid,))
    rows = cur.fetchall()
    return (sum(r['amount_yen'] or 0 for r in rows),
            json.dumps([dict(r, spent_on=s_date(r['spent_on'])) for r in rows], ensure_ascii=False))


def log_claim(cur, cid, version, action, uid, name, note=None):
    total, snap = snapshot(cur, cid)
    cur.execute("INSERT INTO stl_mgmt_claim_log (claim_id, version, action, actor_id, actor_name, note, total_yen, snapshot, "
                "created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (cid, version, action, uid, name, note or None, total, snap, now_jst()))
    return total


def give_number(cur, c, team_no):
    """請求番号を付ける（すでにあれば何もしない）．団体の採択の行を鍵にして，同時の提出でも番号が重ならないようにする"""
    if c.get('seq'):
        return c['claim_no']
    cur.execute("SELECT id FROM stl_mgmt_awards WHERE team_id = %s FOR UPDATE", (c['team_id'],))
    cur.fetchall()
    cur.execute("SELECT COALESCE(MAX(seq),0) + 1 AS n FROM stl_mgmt_claims WHERE team_id = %s FOR UPDATE", (c['team_id'],))
    n = int(cur.fetchone()['n'])
    no = f"{c['fiscal_year']}-{team_no:02d}-{n:02d}" if team_no else f"{c['fiscal_year']}-T{c['team_id']}-{n:02d}"
    cur.execute("UPDATE stl_mgmt_claims SET seq = %s, claim_no = %s WHERE id = %s", (n, no, c['id']))
    return no


# ── 概況報告 ──────────────────────────────────

def latest_brief(fy=None):
    return q("SELECT * FROM stl_mgmt_briefs WHERE status = 'published' " + ("AND fiscal_year = %s " if fy else "") +
             "ORDER BY as_of DESC, published_at DESC, id DESC LIMIT 1", (fy,) if fy else (), one=True)


def md_cell(v):
    return str(v or '').replace('|', '｜').replace('\n', ' ').strip()


def yen(v):
    return '—' if v is None else f'{v:,}'


def brief_draft(fy):
    """いまの数字から概況報告の下書きを作る"""
    rows = [r for r in teams(fy) if r['award_id'] or r['active']]
    s, today = totals(rows), now_jst().date()
    rep = reports_of(rows, today)
    run = [r for r in rows if r['running']]
    L = [f'# STL {fy}年度 概況報告（{today.year}年{today.month}月{today.day}日現在）', '', '## 概況', '']
    L.append(f'- 活動中の団体は {s["n_running"]} 団体です．')
    L.append(f'- 採択額は合計 {yen(s["granted_yen"])} 円，執行済額（事務局が確定した請求）は {yen(s["approved"])} 円，'
             f'執行率は {"—" if s["rate"] is None else s["rate"]}％です．')
    if s['n_submitted']:
        L.append(f'- 事務局の確認を待っている請求が {s["n_submitted"]} 件，{yen(s["submitted"])} 円あります．')
    if rep is not None and run:
        n = sum(1 for r in run if rep[r['id']]['this_month'])
        L.append(f'- 活動報告書は，{today.month}月に {len(run)} 団体のうち {n} 団体が提出しました．')
    L += ['', '## 事務局から', '', '（特記事項をここに書きます）', '', '## 団体ごとの状況', '',
          '| No | 団体 | 事業 | 状態 | 採択額 | 執行済額 | 執行率 | 報告書 |', '|---:|---|---|---|---:|---:|---:|---|']
    for r in rows:
        rp = rep[r['id']] if rep is not None else None
        L.append(f"| {r['team_no'] or ''} | {md_cell(r['name'])} | {md_cell(r['project'])} | {r['status_label']} | "
                 f"{yen(r['granted_yen'])} | {yen(r['approved'])} | {'—' if r['rate'] is None else str(r['rate']) + '％'} | "
                 + ('—' if rp is None else f"{rp['n']} 件" + (f"（最終 {rp['last']}）" if rp['last'] else '')) + ' |')
    return '\n'.join(L) + '\n'
