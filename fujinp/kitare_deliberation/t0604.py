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
kitare_deliberation.t0604 - 事務局タブの「T_06_04 転記」（2026-12-20）

連携申請審査（ext_engagement）で承認された案件を，公式テーブル
T_06_04_受託共同研究事業費受入実績 に1件ずつ転記する．
ボタン一つの一括追記（旧 ext_engagement の「T_06_04更新」）は止め，
事務局が未転記の承認案件を1件ずつ開き，案件の詳細と転記案を確かめて
「承認して転記」を押す形にした（一覧 → 詳細・転記案 → 承認）．

転記の決まり
  転記する行は承認案件から自動で作る（事務局は確かめ，必要なら直してから転記する）
    整理番号=案件番号（年度-種別-番号．Eトラの外部資金台帳はこの形から種別を読み，整理番号で行を見分ける），
    委託者=相手方，委託年度=年度，内容=課題名，所属・担当者=本学の担当，
    経費=直接経費＋間接経費（無ければ研究費等の文字列の数字），備考=ext_engagement ID:<id>（案件番号） 申請No:<申請No>
  転記済みの見分け
    linked  … 備考に「ext_engagement ID:<id>」がある行がある（このツールや旧一括追記で転記した行）
    matched … 委託年度・委託者・内容が一致する行がある（手で入れた行など）
    none    … 未転記．これだけが「転記する」の対象
  T_06_04 には主キーが無いので，このツールは行を足すだけで，直したり消したりはしない．
権限：連携審査_管理者（admin を含む）
"""
import logging
import re

import mysql.connector
from flask import jsonify, request, session

from db import DatabaseConfig
from decorators import login_required
from . import kitare_deliberation_bp

T0604 = 'T_06_04_受託共同研究事業費受入実績'
T0604_COLS = ['整理番号', '委託者', '委託年度', '内容', '所属', '担当者', '経費', '直接経費', '間接経費', '備考']
INT_COLS = {'委託年度', '経費', '直接経費', '間接経費'}
ID_MARK = re.compile(r'ext_engagement ID:(\d+)(?!\d)')


def _E():
    from .engagement import routes as E
    return E


def can_t0604(user_id):
    try:
        return bool(user_id) and bool(_E().is_engagement_admin(user_id))
    except Exception as e:
        logging.warning('t0604 can_t0604: %s', e)
        return False


def _norm(s):
    return re.sub(r'\s+', '', str(s or ''))


def _fee_int(s):
    digits = ''.join(c for c in str(s or '') if c.isdigit())
    return int(digits) if digits else None


def proposed_row(c):
    E = _E()
    did = E.format_case_id(c['fiscal_year'], c['type_key'], c['seq_no'])
    d, i = c.get('direct_fee'), c.get('indirect_fee')
    total = (d or 0) + (i or 0) if (d is not None or i is not None) else _fee_int(c.get('research_fee'))
    return {'整理番号': did, '委託者': c.get('org_name') or None,
            '委託年度': c.get('fiscal_year'), '内容': (c.get('title') or '').strip() or None,
            '所属': c.get('faculty_dept') or None, '担当者': c.get('representative_name') or None,
            '経費': total, '直接経費': d, '間接経費': i,
            '備考': f"ext_engagement ID:{c['id']}（{did}）"
                    + (f" 申請No:{c['application_no']}" if c.get('application_no') else '')}


def _approved_cases(fy=None, case_id=None):
    conn = mysql.connector.connect(**DatabaseConfig.default())
    try:
        cur = conn.cursor(dictionary=True)
        sql, params = "SELECT * FROM ext_engagement_cases WHERE status = 'approved'", []
        if fy is not None:
            sql += " AND fiscal_year = %s"; params.append(fy)
        if case_id is not None:
            sql += " AND id = %s"; params.append(case_id)
        cur.execute(sql + " ORDER BY fiscal_year, approved_date, type_key, seq_no", params)
        rows = cur.fetchall()
        cur.close()
        return rows
    finally:
        conn.close()


def _t0604_rows(fy=None, conn=None):
    own = conn is None
    conn = conn or mysql.connector.connect(**DatabaseConfig.fujinp())
    try:
        cur = conn.cursor(dictionary=True)
        cols = ', '.join(f'`{c}`' for c in T0604_COLS)
        if fy is None:
            cur.execute(f"SELECT {cols} FROM `{T0604}`")
        else:
            cur.execute(f"SELECT {cols} FROM `{T0604}` WHERE `委託年度` = %s", (fy,))
        rows = cur.fetchall()
        cur.close()
        return rows
    finally:
        if own:
            conn.close()


def _state(c, rows):
    """承認案件 c が T_06_04 のどの行に当たるか．(状態, 行番号のリスト)"""
    linked = [i for i, r in enumerate(rows)
              if any(int(m) == c['id'] for m in ID_MARK.findall(r.get('備考') or ''))]
    if linked:
        return 'linked', linked
    key = (c['fiscal_year'], _norm(c.get('org_name')), _norm(c.get('title')))
    matched = [i for i, r in enumerate(rows)
               if (r.get('委託年度'), _norm(r.get('委託者')), _norm(r.get('内容'))) == key]
    if matched:
        return 'matched', matched
    return 'none', []


def _jsonable(v):
    if v is None or isinstance(v, (int, float, str)):
        return v
    return str(v)


def _brief(c):
    E = _E()
    return {'id': c['id'], 'case_display_id': E.format_case_id(c['fiscal_year'], c['type_key'], c['seq_no']),
            'fiscal_year': c['fiscal_year'], 'type_label': E.TYPE_LABELS.get(c['type_key'], c['type_key']),
            'title': c.get('title') or '', 'org_name': c.get('org_name') or '',
            'approved_date': E.fmt_date(c.get('approved_date')) if c.get('approved_date') else ''}


@kitare_deliberation_bp.route('/api/t0604/pending', methods=['GET'])
@login_required
def api_t0604_pending():
    """未転記の承認案件の一覧（全年度）．年度・委託者・内容が同じ行がある案件は別に返す"""
    uid = session.get('user_id')
    if not can_t0604(uid):
        return jsonify({'success': False, 'error': '連携審査_管理者だけが使えます'}), 403
    try:
        cases = _approved_cases()
        rows = _t0604_rows()
    except Exception as e:
        logging.error('t0604 pending: %s', e)
        return jsonify({'success': False, 'error': str(e)}), 500
    pending, matched, n_linked = [], [], 0
    for c in cases:
        st, _ = _state(c, rows)
        if st == 'none':
            pending.append(_brief(c))
        elif st == 'matched':
            matched.append(_brief(c))
        else:
            n_linked += 1
    return jsonify({'success': True, 'pending': pending, 'matched': matched, 'n_linked': n_linked})


@kitare_deliberation_bp.route('/api/t0604/case/<int:case_id>', methods=['GET'])
@login_required
def api_t0604_case(case_id):
    """1件の詳細・転記案・見比べ用の既存の行（同じ委託年度で，委託者が同じか一致する行）"""
    uid = session.get('user_id')
    if not can_t0604(uid):
        return jsonify({'success': False, 'error': '連携審査_管理者だけが使えます'}), 403
    E = _E()
    try:
        cs = _approved_cases(case_id=case_id)
        if not cs:
            return jsonify({'success': False, 'error': '承認された案件が見つかりません'}), 404
        c = cs[0]
        rows = _t0604_rows(c['fiscal_year'])
    except Exception as e:
        logging.error('t0604 case: %s', e)
        return jsonify({'success': False, 'error': str(e)}), 500
    st, hit = _state(c, rows)
    org = _norm(c.get('org_name'))
    near = [i for i, r in enumerate(rows) if i in hit or (org and _norm(r.get('委託者')) == org)]
    tk = c['type_key']
    period = ''
    if c.get('period_start') or c.get('period_end'):
        period = f"{E.fmt_date(c.get('period_start')) if c.get('period_start') else ''} ～ " \
                 f"{E.fmt_date(c.get('period_end')) if c.get('period_end') else ''}"
    detail = [('案件番号', E.format_case_id(c['fiscal_year'], tk, c['seq_no'])),
              ('申請No', c.get('application_no') or ''),
              ('種別', E.TYPE_LABELS.get(tk, tk) + ('（新規）' if c.get('is_new_application') else '（継続）')),
              ('課題名／事業名', c.get('title') or ''),
              (E.ORG_LABEL.get(tk, '申請組織'), c.get('org_name') or ''),
              (E.PERIOD_LABEL.get(tk, '期間'), period),
              (E.REP_LABEL.get(tk, '代表者'),
               '　'.join(x for x in (c.get('faculty_dept'), c.get('representative_name')) if x)),
              ('研究費等', c.get('research_fee') or ''),
              ('直接経費', c.get('direct_fee')), ('間接経費', c.get('indirect_fee')),
              ('承認日', E.fmt_date(c.get('approved_date')) if c.get('approved_date') else '')]
    return jsonify({'success': True, 'case': _brief(c), 'state': st,
                    'detail': [{'label': k, 'value': _jsonable(v)} for k, v in detail],
                    'case_url': f"/ext_engagement/case/{c['id']}",
                    'proposed': {k: _jsonable(v) for k, v in proposed_row(c).items()},
                    'columns': T0604_COLS,
                    'near': [dict({k: _jsonable(rows[i].get(k)) for k in T0604_COLS}, _same=(i in hit))
                             for i in near],
                    'n_rows_year': len(rows)})


@kitare_deliberation_bp.route('/api/t0604/transfer', methods=['POST'])
@login_required
def api_t0604_transfer():
    """承認案件1件を T_06_04 に1行転記する．{case_id, row: {列: 値}}（row は確かめた後の中身）"""
    uid = session.get('user_id')
    if not can_t0604(uid):
        return jsonify({'success': False, 'error': '連携審査_管理者だけが使えます'}), 403
    data = request.get_json(silent=True) or {}
    try:
        case_id = int(data.get('case_id'))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': '案件が指定されていません'}), 400
    conn = mysql.connector.connect(**DatabaseConfig.default())
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute("SELECT * FROM ext_engagement_cases WHERE id = %s", (case_id,))
        c = cur.fetchone()
        cur.close()
    finally:
        conn.close()
    if not c or c['status'] != 'approved':
        return jsonify({'success': False, 'error': '承認された案件ではありません'}), 409

    row = proposed_row(c)
    given = data.get('row') or {}
    for k in T0604_COLS:
        if k in ('委託年度', '備考'):
            continue                   # 年度と ID の印は案件から決める（直させない）
        if k in given:
            v = given[k]
            v = None if v is None else str(v).strip()
            if k in INT_COLS:
                if v in (None, ''):
                    v = None
                else:
                    try:
                        v = int(v.replace(',', '').replace('，', ''))
                    except ValueError:
                        return jsonify({'success': False, 'error': f'「{k}」は整数で入れてください'}), 400
            row[k] = None if v == '' else v
    extra = (str(given.get('備考追記') or '')).strip()
    if extra:
        row['備考'] += ' / ' + extra

    fconn = mysql.connector.connect(**DatabaseConfig.fujinp())
    try:
        st, _ = _state(c, _t0604_rows(c['fiscal_year'], fconn))
        if st == 'linked':
            return jsonify({'success': False, 'error': 'この案件はもう転記してあります'}), 409
        if st == 'matched' and not data.get('even_if_matched'):
            return jsonify({'success': False, 'error': '年度・委託者・内容が同じ行がもうあります'}), 409
        # 整理番号は T_06_04 の中で重ならないようにする（Eトラの外部資金台帳は整理番号で行を見分け，
        # 重なった2行目以降と整理番号の無い行は取り込まない）
        if not (row.get('整理番号') or '').strip():
            return jsonify({'success': False, 'error': '整理番号を入れてください（Eトラの外部資金台帳が行を見分ける鍵です）'}), 400
        cur = fconn.cursor()
        cur.execute(f"SELECT COUNT(*) FROM `{T0604}` WHERE `整理番号` = %s", (row['整理番号'].strip(),))
        if cur.fetchone()[0]:
            cur.close()
            return jsonify({'success': False, 'error': f"整理番号 {row['整理番号']} の行が T_06_04 にもうあります"}), 409
        cur.close()
        cur = fconn.cursor()
        cur.execute(f"INSERT INTO `{T0604}` ({', '.join(f'`{k}`' for k in T0604_COLS)}) "
                    f"VALUES ({', '.join(['%s'] * len(T0604_COLS))})", [row[k] for k in T0604_COLS])
        fconn.commit()
        cur.close()
    except Exception as e:
        logging.error('t0604 transfer: %s', e)
        try:
            fconn.rollback()
        except Exception:
            pass
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        fconn.close()
    logging.info('T_06_04 transfer: case %s by user %s', case_id, uid)
    return jsonify({'success': True, 'row': {k: _jsonable(v) for k, v in row.items()}})


# ────────────────────────────────────────────
# Eトラの外部資金台帳の更新（2026-12-20）
#   Eトラの外部資金とりまとめは，Eトラの外部資金台帳（e_trajectory_funds）を描く．台帳は T_06_03・T_06_04 を
#   取り込んで作るので，T_06_04 に転記したら台帳も更新する．Eトラの fundsapi（「公式テーブルから取り込む」と
#   同じ処理）を同じサイトの中で直接呼ぶ．まず点検（台帳は変えない），確かめてから取り込む．
# ────────────────────────────────────────────
def _etra():
    try:
        from ..e_trajectory import fundsapi
        return fundsapi
    except Exception as e:
        logging.info('t0604: e_trajectory.fundsapi unavailable: %s', e)
        return None


@kitare_deliberation_bp.route('/api/t0604/etra', methods=['POST'])
@login_required
def api_t0604_etra():
    """{dry_run: true|false} → Eトラの外部資金台帳を点検／更新する"""
    uid = session.get('user_id')
    if not can_t0604(uid):
        return jsonify({'success': False, 'error': '連携審査_管理者だけが使えます'}), 403
    api = _etra()
    if api is None:
        return jsonify({'success': False,
                        'error': 'このサイトの Eトラには外部資金台帳の更新口（fundsapi.py）がありません'}), 404
    dry = bool((request.get_json(silent=True) or {}).get('dry_run', True))
    try:
        report, was_dry = api.import_funds(dry_run=dry)
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logging.error('t0604 etra: %s', e)
        return jsonify({'success': False, 'error': '更新できませんでした：%s' % getattr(e, 'msg', e)}), 500
    if not was_dry:
        logging.info('e_trajectory funds import from kitare_deliberation by user %s: %s', uid,
                     {k: report.get(k) for k in ('created', 'updated', 'deleted')})
    return jsonify({'success': True, 'dry_run': was_dry, 'report': report})
