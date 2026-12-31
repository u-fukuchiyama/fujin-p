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
ethics_review.mcpapi - オール（all_portal）の MCP 窓口に渡す口（2026-12-29）

オールは，このファイルの MCP_TOOLS を道具の一覧に足し，呼ばれたら mcp_call(name, args, uid) を呼ぶ．
認証・記録・コネクタの ON／OFF はオールが受け持つ．道具はすべて読むだけで，admin だけが使える．

渡す範囲は2段で，設定の画面（/settings）の「Claude へ渡す範囲」で admin が選ぶ．
  public（既定）… 学内公開ページに出ているものだけ
      全案件：受付番号・受付日・ステータス・最終日・最終状態（routes.load_public_cases を通す）
      申請者へ通知済みの承認案件：研究課題・申請者・所属・研究期間・承認日・担当委員長
      未通知の最終判定は「審査結果通知待ち」になる
  full … 加えて，admin が画面で読む審査の中身
      体制・審査トラックの発言・申請者とのやりとり・所見・ステータスの履歴・書類の目録
どちらの段でも渡さないもの：
  COI（利益相反）の登録とその理由，担当委員の辞退の理由，書類ファイルの中身
  接続した本人が申請者か COI の案件の審査の中身（画面では admin に見えるが，ここでは public の範囲にとどめる）
"""
import logging

import mysql.connector
from flask import request

from db import DatabaseConfig

from . import routes as R

SCOPE_KEY = 'mcp_scope'
SCOPES = {'public': '学内公開の範囲', 'full': '審査の中身まで'}
MAX_CHARS_DEFAULT = 20000
MAX_CHARS_LIMIT = 50000

MCP_SUMMARY = '人を対象とする研究倫理審査の案件の目録（受付・状況・結果）と承認案件，申請様式の案内．審査の中身は設定で許したときだけ'

MCP_INSTRUCTIONS = (
    '研究倫理審査（ethics_ で始まる道具）は，人を対象とする研究倫理審査の案件です．'
    'ethics_list_cases で案件の目録と集計を見て，ethics_read_case に受付番号（E-2026-001 の形）を渡して1件を読みます．'
    '申請の様式と規程の案内は ethics_list_forms です．'
    '結果の scope が「学内公開の範囲」のときは，公開ページに出ている項目だけが返ります．'
    '「審査の中身まで」のときに返る審査の発言・やりとり・通知前の判定は，委員会の外には秘密の情報です．'
    '利用者が求めたとき以外は引用せず，ほかの人に渡す文書には書かないでください．'
    '回答には，結果に含まれる url を出典として添えてください．'
)


class ToolError(Exception):
    pass


def S(props=None, required=None):
    return {'type': 'object', 'properties': props or {}, 'required': required or [], 'additionalProperties': False}


RO = {'readOnlyHint': True}
MCP_TOOLS = [
    {'name': 'ethics_list_cases', 'title': '研究倫理審査：案件の目録',
     'description': ('研究倫理審査の案件の受付番号・受付日・ステータス・最終日・最終状態を新しい順に返す．'
                     '承認されて申請者へ通知済みの案件には，研究課題・申請者・所属・研究期間・承認日も付く．'
                     '年度で絞れ，approved_only で承認案件だけにできる．ステータスごとの件数も付く．'),
     'inputSchema': S({'fiscal_year': {'type': 'integer', 'description': '年度（省くと全年度）'},
                       'approved_only': {'type': 'boolean', 'description': '通知済みの承認案件だけにする'}}),
     'annotations': RO},
    {'name': 'ethics_read_case', 'title': '研究倫理審査：案件1件を読む',
     'description': ('受付番号の案件を1件返す．渡す範囲の設定が「審査の中身まで」なら，体制・審査の発言・申請者とのやりとり・所見・'
                     '履歴・書類の目録も付く．長いときは offset と max_chars で区切って読む．'),
     'inputSchema': S({'case_no': {'type': 'string', 'description': '受付番号（例 E-2026-001）'},
                       'offset': {'type': 'integer', 'minimum': 0, 'description': '読み始める文字位置（既定 0）'},
                       'max_chars': {'type': 'integer', 'minimum': 1, 'maximum': MAX_CHARS_LIMIT,
                                     'description': f'返す最大文字数（既定 {MAX_CHARS_DEFAULT}）'}}, ['case_no']),
     'annotations': RO},
    {'name': 'ethics_list_forms', 'title': '研究倫理審査：様式と規程の案内',
     'description': '申請の様式（番号・名称・いつ使うか・ダウンロードの URL）と，関連規程へのリンクを返す．',
     'inputSchema': S(), 'annotations': RO},
]


def link(path):
    return 'https://' + request.host + path


def q(sql, params=()):
    conn = mysql.connector.connect(**DatabaseConfig.default())
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute(sql, params)
        rows = cur.fetchall()
        cur.close()
        return rows
    finally:
        conn.close()


# ── 渡す範囲の設定 ──

def get_scope():
    """'public' か 'full'．未設定や読めないときは狭いほう（public）"""
    try:
        r = q("SELECT value FROM ethics_settings WHERE name = %s", (SCOPE_KEY,))
        return 'full' if r and r[0]['value'] == 'full' else 'public'
    except Exception as e:
        logging.warning("ethics mcpapi: 渡す範囲の設定を読めません（学内公開の範囲にします）: %s", e)
        return 'public'


def save_scope(scope, user_id):
    if scope not in SCOPES:
        raise ValueError('渡す範囲を選んでください')
    conn = mysql.connector.connect(**DatabaseConfig.default())
    try:
        cur = conn.cursor()
        cur.execute("INSERT INTO ethics_settings (name, value, updated_at, updated_by) VALUES (%s,%s,%s,%s) "
                    "ON DUPLICATE KEY UPDATE value=VALUES(value), updated_at=VALUES(updated_at), "
                    "updated_by=VALUES(updated_by)", (SCOPE_KEY, scope, R.get_jst_now().replace(tzinfo=None), user_id))
        conn.commit()
        cur.close()
    finally:
        conn.close()


# ── 道具 ──

def _approved(case_no=None):
    """通知済みの承認案件 {受付番号: 公開項目}（学内公開の承認案件一覧と同じ条件．所見と委員長交代の理由は渡さない）"""
    sql = ("SELECT c.case_display_id, c.title, c.applicant_name, c.applicant_affiliation, c.research_period_start, "
           "c.research_period_end, c.approved_date, u.full_name AS chair_name FROM ethics_cases c "
           "LEFT JOIN users u ON u.id = c.chair_user_id "
           "WHERE c.status = 'approved' AND c.applicant_notified_at IS NOT NULL")
    rows = q(sql + (" AND c.case_display_id = %s" if case_no else ''), (case_no,) if case_no else ())
    return {r['case_display_id']: {
        'title': r['title'] or '', 'applicant': r['applicant_name'] or '', 'affiliation': r['applicant_affiliation'] or '',
        'research_period': [R.fmt_date(r['research_period_start']) or None, R.fmt_date(r['research_period_end']) or None],
        'approved_date': R.fmt_date(r['approved_date']) or None, 'chair': r['chair_name'] or ''} for r in rows}


def t_list_cases(args, uid):
    fy = args.get('fiscal_year')
    if fy not in (None, ''):
        try:
            fy = int(fy)
        except (TypeError, ValueError):
            raise ToolError('fiscal_year は整数で指定してください．')
    ok = _approved()
    items, counts = [], {}
    for c in R.load_public_cases(fy or None):
        no = c['case_display_id']
        if args.get('approved_only') and no not in ok:
            continue
        counts[c['status_label']] = counts.get(c['status_label'], 0) + 1
        items.append(dict({'case_no': no, 'received_date': c['received_date'] or None, 'status': c['status_label'],
                           'final_date': c['final_date'] or None, 'final_result': c['final_label']}, **ok.get(no, {})))
    return {'scope': SCOPES[get_scope()], 'fiscal_year': fy or None, 'total': len(items), 'counts': counts,
            'url': link('/ethics_review/public'), 'approved_url': link('/ethics_review/public/approved'), 'cases': items}


def _own_or_coi(uid, case):
    """接続した本人が申請者か，この案件の COI に登録されているか"""
    return case['applicant_user_id'] == uid or bool(
        q("SELECT id FROM ethics_coi WHERE case_id = %s AND user_id = %s", (case['id'], uid)))


def _full_text(case):
    """審査の中身（full の段だけ）"""
    cid, out = case['id'], []

    def rows_of(sql):
        return q(sql, (cid,))

    label = R.STATUS_LABELS
    out += ['', '## 案件（委員会側の表示）', f"- 研究課題：{case.get('title') or '—'}",
            f"- 申請者：{case.get('applicant_name') or '—'}（{case.get('applicant_affiliation') or '—'}）",
            f"- 研究期間：{R.fmt_date(case.get('research_period_start')) or '—'} 〜 {R.fmt_date(case.get('research_period_end')) or '—'}",
            f"- 判定の状態：{R.committee_status_label(case)}",
            f"- 再提出の回数：{case.get('resubmission_count') or 0}"]
    if case.get('decision_note'):
        out.append(f"- 所見：{case['decision_note']}")
    out += ['', '## 体制']
    for key, name in (('chair_user_id', '担当委員長'), ('original_chair_user_id', '交代前の担当委員長')):
        if case.get(key):
            out.append(f'- {name}：{R.get_user_display_name(case[key])}')
    st = {'pending': '応諾待ち', 'accepted': '応諾', 'declined': '辞退'}
    for r in rows_of("SELECT r.assignment_status, u.full_name FROM ethics_reviewers r LEFT JOIN users u ON u.id = r.user_id "
                     "WHERE r.case_id = %s ORDER BY r.assigned_at, r.id"):
        out.append(f"- 担当委員：{r['full_name'] or '（不明）'}（{st.get(r['assignment_status'], r['assignment_status'])}）")
    out += ['', '## 審査トラックの発言']
    n = len(out)
    for r in rows_of("SELECT m.body, m.created_at, u.full_name FROM ethics_review_messages m "
                     "LEFT JOIN users u ON u.id = m.user_id WHERE m.case_id = %s ORDER BY m.created_at, m.id"):
        out += [f"[{R.fmt_datetime(r['created_at'])}　{r['full_name'] or '（不明）'}]", r['body'], '']
    if len(out) == n:
        out.append('（なし）')
    out += ['', '## 申請者とのやりとり']
    n = len(out)
    role = {'applicant': '申請者', 'chair': '担当委員長', 'secretariat': '事務局', 'admin': 'admin'}
    for r in rows_of("SELECT m.role, m.body, m.created_at, u.full_name FROM ethics_applicant_messages m "
                     "LEFT JOIN users u ON u.id = m.user_id WHERE m.case_id = %s ORDER BY m.created_at, m.id"):
        out += [f"[{R.fmt_datetime(r['created_at'])}　{r['full_name'] or '（不明）'}（{role.get(r['role'], r['role'])}）]", r['body'], '']
    if len(out) == n:
        out.append('（なし）')
    out += ['', '## ステータスの履歴']
    for r in rows_of("SELECT from_status, to_status, changed_at FROM ethics_status_history WHERE case_id = %s "
                     "ORDER BY changed_at, id"):
        out.append(f"- {R.fmt_datetime(r['changed_at'])}　{label.get(r['from_status'], r['from_status'] or '—')} → "
                   f"{label.get(r['to_status'], r['to_status'])}")
    out += ['', '## 書類の目録（ファイルの中身は渡していない）']
    n = len(out)
    for r in rows_of("SELECT version, title, uploaded_at FROM ethics_documents WHERE case_id = %s ORDER BY uploaded_at, id"):
        out.append(f"- 第{r['version']}版　{r['title']}（{R.fmt_datetime(r['uploaded_at'])}）")
    if len(out) == n:
        out.append('（なし）')
    return out


def t_read_case(args, uid):
    no = str(args.get('case_no') or '').strip()
    rows = q("SELECT * FROM ethics_cases WHERE case_display_id = %s", (no,)) if no else []
    if not rows:
        raise ToolError('その受付番号の案件はありません．ethics_list_cases で受付番号を確かめてください．')
    case = rows[0]
    no = case['case_display_id']
    pub = next(c for c in R.load_public_cases(case['fiscal_year']) if c['case_display_id'] == no)
    scope = get_scope()
    held = scope == 'full' and _own_or_coi(uid, case)
    full = scope == 'full' and not held
    out = [f'■ 研究倫理審査 {no}', f"url: {link('/ethics_review/case/%d' % case['id'] if full else '/ethics_review/public')}",
           f"渡す範囲: {SCOPES['full' if full else 'public']}"
           + ('（接続した本人が申請者か COI の案件なので，審査の中身は渡しません）' if held else ''), '',
           '## 学内公開の項目', f"- 受付日：{pub['received_date'] or '—'}", f"- ステータス：{pub['status_label']}",
           f"- 最終日：{pub['final_date'] or '—'}", f"- 最終状態：{pub['final_label'] or '—'}"]
    a = _approved(no).get(no)
    if a:
        out += [f"- 研究課題：{a['title']}", f"- 申請者：{a['applicant']}（{a['affiliation'] or '—'}）",
                f"- 研究期間：{a['research_period'][0] or '—'} 〜 {a['research_period'][1] or '—'}",
                f"- 承認日：{a['approved_date'] or '—'}", f"- 担当委員長：{a['chair'] or '—'}"]
    if full:
        out += _full_text(case)
    text = '\n'.join(out)
    try:
        off = max(int(args.get('offset') or 0), 0)
        mx = min(max(int(args.get('max_chars') or MAX_CHARS_DEFAULT), 1), MAX_CHARS_LIMIT)
    except (TypeError, ValueError):
        raise ToolError('offset と max_chars は整数で指定してください．')
    end = min(off + mx, len(text))
    tail = f'続きは offset={end} で読めます' if end < len(text) else 'ここで終わり'
    return text[off:end] + f'\n\n［全 {len(text)} 字．{tail}］'


def t_list_forms(args, uid):
    return {'url': link('/ethics_review/forms'),
            'forms': [{'label': f['label'], 'title': f['title'], 'when': f['desc'],
                       'download_url': link(f"/ethics_review/forms/{f['code']}/download")} for f in R.ETHICS_FORMS],
            'regulation': {'title': R.ETHICS_REGULATION_TITLE, 'url': R.ETHICS_REGULATION_URL}}


HANDLERS = {'ethics_list_cases': t_list_cases, 'ethics_read_case': t_read_case, 'ethics_list_forms': t_list_forms}


def mcp_call(name, args, uid):
    """オールの窓口から呼ばれる．拒否は PermissionError，引数の誤りは ValueError"""
    if not R.is_admin(uid):
        raise PermissionError('研究倫理審査の道具は admin だけが使えます．')
    fn = HANDLERS.get(name)
    if not fn:
        raise ValueError(f'研究倫理審査に {name} という道具はありません．')
    try:
        return fn(args or {}, uid)
    except ToolError as e:
        raise ValueError(str(e))
