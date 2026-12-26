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
kitare_deliberation.consult - 連携相談台帳（2026-12-20 試作）

事務局が預かってきた Excel「連携依頼一覧表」（年度ごとのシート）を引き継ぐ台帳．
連携相談（外からの連携の依頼）が来たら1件1行で登録し，対応の経過を書き足して進行を管理する．
通常審議（キターレオンライン審議）に附議することもしないこともある．附議したときは案件を結び付ける．
事後に「どんな事案があり，どう対応したか」の一覧（CSV）と，年度の集計（stats）を出せる．

列は Excel の列に合わせた（依頼者・依頼日時・依頼方法・カテゴリー・依頼内容・回答期限・応対者・
経過（担当部局・対応方針・回答日時・回答内容・回答方法）・対応教員等・協議概要・結果・
集計区分（実績報告書準拠）・連携相談数に計上・市との連携事業）．選択肢は下の定数で決める．
整理番号は 年度-連携相談-番号（例 2026-連携相談-3）．年度は依頼日から（4月はじまり）．
権限：業務会議（委員長＋事務局．admin を含む）．
"""
import csv
import datetime
import io
import logging

from flask import jsonify, request, session, Response

from decorators import login_required
from . import kitare_deliberation_bp
from .routes import _conn, is_business, get_jst_now, get_current_fiscal_year, fmt_date, fmt_datetime

TABLE = 'kitare_consultations'

METHODS    = ['電話', 'メール', '来学', '訪問', 'その他']
CATEGORIES = ['講演依頼', '委員依頼', '研究依頼', '学生依頼', 'その他']
POLICIES   = ['対応可', '継続審議', '対応不可', 'その他']
RESULTS    = ['成立', '継続協議', '不成立', '取り下げ', '対象外']
OUTCOMES   = ['連携事業', '受託研究', '受託事業', '共同研究', '共同事業', '学術指導', '継続協議', '不成立', 'その他']
PROGRESS   = ['受付', '対応中', '完了']

DDL = """CREATE TABLE IF NOT EXISTS `kitare_consultations` (
  `id` int NOT NULL AUTO_INCREMENT,
  `fiscal_year` int NOT NULL COMMENT '年度（依頼日から．4月はじまり）',
  `seq_no` int NOT NULL COMMENT '年度の中の番号',
  `consult_no` varchar(40) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '整理番号（例 2026-連携相談-3）',
  `received_at` datetime DEFAULT NULL COMMENT '依頼日時',
  `method` varchar(20) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '依頼方法',
  `category` varchar(20) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT 'カテゴリー',
  `org_name` varchar(300) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT '' COMMENT '依頼者（団体名）',
  `contact_person` varchar(300) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '依頼者（名前）',
  `contact_info` text COLLATE utf8mb4_unicode_ci COMMENT '連絡先',
  `summary` text COLLATE utf8mb4_unicode_ci COMMENT '依頼内容（概要）',
  `budget` varchar(300) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '予算の有無',
  `wished_faculty` varchar(300) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '連携希望教員',
  `answer_due` varchar(100) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '回答期限',
  `handled_by` varchar(100) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '応対者',
  `dept` varchar(100) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '担当部局',
  `policy` varchar(20) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '対応方針',
  `answered_at` varchar(100) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '回答日時',
  `answer` text COLLATE utf8mb4_unicode_ci COMMENT '回答内容・経過',
  `answer_method` varchar(50) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '回答方法',
  `faculty` varchar(300) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '対応教員等',
  `discussion` text COLLATE utf8mb4_unicode_ci COMMENT '協議概要',
  `result` varchar(20) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '結果',
  `outcome_type` varchar(20) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT '集計区分（実績報告書準拠）',
  `count_in_stats` tinyint(1) NOT NULL DEFAULT '1' COMMENT '連携相談数に計上',
  `with_city` tinyint(1) NOT NULL DEFAULT '0' COMMENT '市との連携事業',
  `progress` varchar(10) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT '受付' COMMENT '進行（受付／対応中／完了）',
  `kitare_case_id` int DEFAULT NULL COMMENT '附議した通常審議の案件（kitare_cases.id）',
  `note` text COLLATE utf8mb4_unicode_ci COMMENT '備考',
  `created_by` int DEFAULT NULL,
  `created_at` datetime DEFAULT NULL,
  `updated_by` int DEFAULT NULL,
  `updated_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_consult_no` (`consult_no`),
  UNIQUE KEY `uq_consult_seq` (`fiscal_year`,`seq_no`),
  KEY `idx_consult_fy` (`fiscal_year`,`progress`),
  KEY `idx_consult_case` (`kitare_case_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"""

TEXT_FIELDS = ['method', 'category', 'org_name', 'contact_person', 'contact_info', 'summary', 'budget',
               'wished_faculty', 'answer_due', 'handled_by', 'dept', 'policy', 'answered_at', 'answer',
               'answer_method', 'faculty', 'discussion', 'result', 'outcome_type', 'progress', 'note']
CHOICES = {'method': METHODS, 'category': CATEGORIES, 'policy': POLICIES, 'result': RESULTS,
           'outcome_type': OUTCOMES, 'progress': PROGRESS}
CSV_COLS = [('consult_no', '整理番号'), ('received_at', '依頼日時'), ('method', '依頼方法'), ('category', 'カテゴリー'),
            ('org_name', '依頼者（団体名）'), ('contact_person', '依頼者（名前）'), ('contact_info', '連絡先'),
            ('summary', '依頼内容'), ('budget', '予算の有無'), ('wished_faculty', '連携希望教員'),
            ('answer_due', '回答期限'), ('handled_by', '応対者'), ('dept', '担当部局'), ('policy', '対応方針'),
            ('answered_at', '回答日時'), ('answer', '回答内容・経過'), ('answer_method', '回答方法'),
            ('faculty', '対応教員等'), ('discussion', '協議概要'), ('result', '結果'),
            ('outcome_type', '集計区分'), ('count_in_stats', '連携相談数に計上'), ('with_city', '市との連携事業'),
            ('progress', '進行'), ('case_display_id', '附議した案件'), ('note', '備考')]

_ready = False


def ensure_table():
    global _ready
    if _ready:
        return
    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute(DDL)
        conn.commit()
        cur.close()
        _ready = True
    finally:
        conn.close()


def fy_of(dt):
    return dt.year if dt.month >= 4 else dt.year - 1


def _parse_dt(s):
    s = (s or '').strip().replace('T', ' ')
    for f in ('%Y-%m-%d %H:%M', '%Y-%m-%d %H:%M:%S', '%Y-%m-%d', '%Y/%m/%d %H:%M', '%Y/%m/%d'):
        try:
            return datetime.datetime.strptime(s, f)
        except ValueError:
            pass
    return None


def _deny():
    return jsonify({'success': False, 'error': '業務会議（委員長・事務局）だけが使えます'}), 403


def _row_out(r):
    o = {k: r.get(k) for k in ['id', 'fiscal_year', 'seq_no', 'consult_no', 'kitare_case_id'] + TEXT_FIELDS}
    o['received_at'] = fmt_datetime(r['received_at']) if r.get('received_at') else ''
    o['count_in_stats'] = bool(r.get('count_in_stats'))
    o['with_city'] = bool(r.get('with_city'))
    o['case_display_id'] = r.get('case_display_id') or ''
    o['updated_at'] = fmt_datetime(r['updated_at']) if r.get('updated_at') else ''
    return o


def _select(where='', params=()):
    ensure_table()
    conn = _conn()
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute(f"SELECT t.*, k.case_display_id FROM {TABLE} t "
                    f"LEFT JOIN kitare_cases k ON k.id = t.kitare_case_id {where} "
                    f"ORDER BY t.fiscal_year DESC, t.seq_no DESC", params)
        rows = cur.fetchall()
        cur.close()
        return rows
    finally:
        conn.close()


def _filter(args):
    where, params = [], []
    fy = args.get('fiscal_year', type=int)
    if fy:
        where.append('t.fiscal_year = %s'); params.append(fy)
    pg = args.get('progress') or ''
    if pg == 'open':
        where.append("t.progress <> '完了'")
    elif pg in PROGRESS:
        where.append('t.progress = %s'); params.append(pg)
    q = (args.get('q') or '').strip()
    if q:
        like = f'%{q}%'
        where.append('(t.org_name LIKE %s OR t.summary LIKE %s OR t.faculty LIKE %s OR t.consult_no LIKE %s)')
        params += [like, like, like, like]
    return ('WHERE ' + ' AND '.join(where)) if where else '', tuple(params)


@kitare_deliberation_bp.route('/api/consult/meta', methods=['GET'])
@login_required
def api_consult_meta():
    if not is_business(session.get('user_id')):
        return _deny()
    ensure_table()
    conn = _conn()
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute(f"SELECT DISTINCT fiscal_year FROM {TABLE} ORDER BY fiscal_year DESC")
        years = [r['fiscal_year'] for r in cur.fetchall()]
        cur.execute("SELECT id, case_display_id, title, is_personnel, public_title, fiscal_year FROM kitare_cases "
                    "ORDER BY fiscal_year DESC, seq_no DESC")
        cases = [{'id': r['id'], 'label': f"{r['case_display_id']} "
                  + ((r['public_title'] or '（人事案件）') if r['is_personnel'] else r['title'])[:50]}
                 for r in cur.fetchall()]
        cur.close()
    finally:
        conn.close()
    cfy = get_current_fiscal_year()
    if cfy not in years:
        years = sorted(set(years) | {cfy}, reverse=True)
    return jsonify({'success': True, 'years': years, 'current_fy': cfy, 'cases': cases,
                    'choices': CHOICES})


@kitare_deliberation_bp.route('/api/consult/list', methods=['GET'])
@login_required
def api_consult_list():
    if not is_business(session.get('user_id')):
        return _deny()
    where, params = _filter(request.args)
    return jsonify({'success': True, 'rows': [_row_out(r) for r in _select(where, params)]})


@kitare_deliberation_bp.route('/api/consult/<int:cid>', methods=['GET'])
@login_required
def api_consult_get(cid):
    if not is_business(session.get('user_id')):
        return _deny()
    rows = _select('WHERE t.id = %s', (cid,))
    if not rows:
        return jsonify({'success': False, 'error': '見つかりません'}), 404
    return jsonify({'success': True, 'row': _row_out(rows[0])})


@kitare_deliberation_bp.route('/api/consult/save', methods=['POST'])
@login_required
def api_consult_save():
    """登録・更新．{id?, received_at, …}．新規は依頼日の年度で番号を振る（consult_no を入れればそれを使う）"""
    uid = session.get('user_id')
    if not is_business(uid):
        return _deny()
    ensure_table()
    d = request.get_json(silent=True) or {}
    vals = {}
    for k in TEXT_FIELDS:
        v = d.get(k)
        v = None if v is None else str(v).strip()
        if k in CHOICES and v and v not in CHOICES[k]:
            return jsonify({'success': False, 'error': f'選べない値です：{v}'}), 400
        vals[k] = v or None
    vals['org_name'] = vals['org_name'] or ''
    vals['progress'] = vals['progress'] or '受付'
    if not vals['org_name'] and not vals['summary']:
        return jsonify({'success': False, 'error': '依頼者か依頼内容を入れてください'}), 400
    rec = _parse_dt(d.get('received_at'))
    if d.get('received_at') and rec is None:
        return jsonify({'success': False, 'error': '依頼日時が読めません（例 2026-12-20 10:30）'}), 400
    vals['received_at'] = rec
    vals['count_in_stats'] = 1 if d.get('count_in_stats') else 0
    vals['with_city'] = 1 if d.get('with_city') else 0
    try:
        vals['kitare_case_id'] = int(d['kitare_case_id']) if d.get('kitare_case_id') else None
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': '附議した案件の指定が正しくありません'}), 400
    now = get_jst_now().replace(tzinfo=None)
    conn = _conn()
    try:
        cur = conn.cursor(dictionary=True)
        cid = d.get('id')
        if cid:
            cur.execute(f"SELECT * FROM {TABLE} WHERE id = %s", (int(cid),))
            old = cur.fetchone()
            if not old:
                return jsonify({'success': False, 'error': '見つかりません'}), 404
            if d.get('updated_at') and old.get('updated_at') and fmt_datetime(old['updated_at']) != d['updated_at']:
                return jsonify({'success': False, 'error': 'ほかの人が先に直しました．開き直してください'}), 409
            cols = list(vals)
            cur.execute(f"UPDATE {TABLE} SET " + ', '.join(f'{c}=%s' for c in cols) +
                        ", updated_by=%s, updated_at=%s WHERE id=%s", [vals[c] for c in cols] + [uid, now, old['id']])
            new_id = old['id']
        else:
            fy = fy_of(rec or now)
            no = (d.get('consult_no') or '').strip()
            cur.execute(f"SELECT COALESCE(MAX(seq_no), 0) AS m FROM {TABLE} WHERE fiscal_year = %s", (fy,))
            seq = int(cur.fetchone()['m']) + 1
            no = no or f'{fy}-連携相談-{seq}'
            cols = list(vals) + ['fiscal_year', 'seq_no', 'consult_no', 'created_by', 'created_at', 'updated_by', 'updated_at']
            cur.execute(f"INSERT INTO {TABLE} ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})",
                        [vals[c] for c in vals] + [fy, seq, no, uid, now, uid, now])
            new_id = cur.lastrowid
        conn.commit()
        cur.close()
    except Exception as e:
        conn.rollback()
        logging.error('consult save: %s', e)
        msg = '整理番号が重なっています' if 'Duplicate' in str(e) else str(e)
        return jsonify({'success': False, 'error': msg}), 500
    finally:
        conn.close()
    rows = _select('WHERE t.id = %s', (new_id,))
    return jsonify({'success': True, 'row': _row_out(rows[0])})


@kitare_deliberation_bp.route('/api/consult/<int:cid>/delete', methods=['POST'])
@login_required
def api_consult_delete(cid):
    if not is_business(session.get('user_id')):
        return _deny()
    ensure_table()
    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute(f"DELETE FROM {TABLE} WHERE id = %s", (cid,))
        conn.commit()
        n = cur.rowcount
        cur.close()
    finally:
        conn.close()
    return jsonify({'success': bool(n)})


def _counter(rows, key):
    out = {}
    for r in rows:
        v = r.get(key) or '（未記入）'
        out[v] = out.get(v, 0) + 1
    return sorted(out.items(), key=lambda kv: -kv[1])


@kitare_deliberation_bp.route('/api/consult/stats', methods=['GET'])
@login_required
def api_consult_stats():
    """年度の集計．連携相談数（計上するもの）と，集計区分・結果・カテゴリー・依頼方法ごとの件数"""
    if not is_business(session.get('user_id')):
        return _deny()
    where, params = _filter(request.args)
    rows = _select(where, params)
    counted = [r for r in rows if r.get('count_in_stats')]
    return jsonify({'success': True, 'stats': {
        'total': len(rows), 'counted': len(counted),
        'with_city': sum(1 for r in counted if r.get('with_city')),
        'referred': sum(1 for r in counted if r.get('kitare_case_id')),
        'open': sum(1 for r in rows if r.get('progress') != '完了'),
        'by_outcome': _counter(counted, 'outcome_type'), 'by_result': _counter(counted, 'result'),
        'by_category': _counter(counted, 'category'), 'by_method': _counter(counted, 'method')}})


@kitare_deliberation_bp.route('/api/consult/csv', methods=['GET'])
@login_required
def api_consult_csv():
    if not is_business(session.get('user_id')):
        return Response('権限がありません', status=403)
    where, params = _filter(request.args)
    rows = sorted(_select(where, params), key=lambda r: (r['fiscal_year'], r['seq_no']))
    buf = io.StringIO()
    buf.write('\ufeff')
    w = csv.writer(buf)
    w.writerow([lab for _, lab in CSV_COLS])
    for r in rows:
        o = _row_out(r)
        w.writerow(['○' if o[k] is True else ('' if o[k] in (False, None) else o[k]) for k, _ in CSV_COLS])
    fy = request.args.get('fiscal_year') or 'all'
    from urllib.parse import quote
    fn = quote(f'連携相談台帳_{fy}.csv')
    return Response(buf.getvalue(), mimetype='text/csv; charset=utf-8',
                    headers={'Content-Disposition': f"attachment; filename*=UTF-8''{fn}"})


# ────────────────────────────────────────────
# 過去の記録の取り込み（2026-12-20）
#   事務局の Excel「連携依頼一覧表」（シート 令和N年度案件）を台帳に流し込む．
#   シートごとに列の並びが少しずつ違うので，見出し（3〜4行目）の文字で列を見つける．
#   値は台帳の選択肢に寄せ，寄せられないものは備考に元の値を残す．
#   シートの下の「■ … 連携相談数の…」以下（集計表と注記）は読まない．
#   年度は シート名の令和N（N＋2018）．整理番号が無い行は 年度-連携相談-番号 を振る．
#   前年度から続く契約の行（整理番号が「-」）や契約だけの行（「（契約のみ）」）は 年度-前年度継続-k／年度-契約のみ-k
#   とし，連携相談数には Excel の「連携相談数に計上」のとおり（ふつうは計上しない）で入れる．
#   同じ年度の記録が台帳にもうあるときは，その年度を飛ばす（「置き換え」を選べば消してから入れる）．
# ────────────────────────────────────────────
import re as _re
import unicodedata as _ud

_HEAD = {  # 見出し（3行目＋4行目をつないだ文字）→ 台帳の項目
    '整理番号': 'consult_no', '依頼者団体名': 'org_name', '名前': 'contact_person', '連絡先': 'contact_info',
    '依頼日時': 'received_raw', '依頼方法': 'method', 'カテゴリー': 'category', '依頼内容概要': 'summary',
    '概要': 'summary', '予算有無': 'budget', '結果@J': 'progress_text', '連携希望教員': 'wished_faculty',
    '回答期限': 'answer_due', '応対者': 'handled_by', '経過（結果・担当者）担当部局': 'dept', '担当部局': 'dept',
    'その他の部署': 'dept2', '対応方針': 'policy', '回答日時': 'answered_at', '回答内容': 'answer',
    '回答方法': 'answer_method', '対応教員等': 'faculty', '対応教員': 'faculty', '協議概要': 'discussion',
    '結果': 'result_raw', '事業成立': 'extra1', '契約状況等': 'extra1', '状況': 'extra1', '完了状況': 'extra2',
    '市との連携事業': 'with_city', '集計区分（実績報告書準拠）': 'outcome_raw', '連携相談数に計上': 'count_raw',
    '修正内容（R8.12.3）': 'fix_note',
}
_HEADN = {_ud.normalize('NFKC', k): v for k, v in _HEAD.items()}
_CIRCLED = _re.compile(r'^[①-⑳]\s*')


def _s(v):
    if v is None:
        return ''
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).replace('\r\n', '\n').strip()


def _plain(v):
    return _ud.normalize('NFKC', _CIRCLED.sub('', _s(v))).strip()


def _sheet_fy(title):
    t = _ud.normalize('NFKC', title)
    m = _re.search(r'令和\s*(\d+|元)\s*年度', t)
    if not m:
        return None
    n = 1 if m.group(1) == '元' else int(m.group(1))
    return 2018 + n


def _excel_dt(v, fy):
    """依頼日時：Excel の日付（数値・datetime）と「4/5（火）17:00」「6月3日（木）14:30」を読む．読めなければ None"""
    if isinstance(v, datetime.datetime):
        return v
    if isinstance(v, datetime.date):
        return datetime.datetime(v.year, v.month, v.day)
    if isinstance(v, (int, float)) and 20000 < v < 80000:
        return datetime.datetime(1899, 12, 30) + datetime.timedelta(days=float(v))
    t = _ud.normalize('NFKC', _s(v))
    if t.isdigit() and 20000 < int(t) < 80000:
        return datetime.datetime(1899, 12, 30) + datetime.timedelta(days=int(t))
    m = _re.search(r'(\d{1,2})\s*[/月]\s*(\d{1,2})', t)
    if not m:
        return None
    mo, d = int(m.group(1)), int(m.group(2))
    y = fy if mo >= 4 else fy + 1
    hh = mm = 0
    m2 = _re.search(r'(\d{1,2})\s*[:：]\s*(\d{2})', t[m.end():])
    if m2:
        hh, mm = int(m2.group(1)), int(m2.group(2))
    try:
        return datetime.datetime(y, mo, d, min(hh, 23), min(mm, 59))
    except ValueError:
        return None


def _pick(v, choices, aliases=None):
    p = _plain(v)
    if not p:
        return None, ''
    for c in choices:
        if p == c or p.startswith(c):
            return c, ''
    for k, c in (aliases or {}).items():
        if k in p:
            return c, ''
    return ('その他' if 'その他' in choices else None), p


def _result(v):
    p = _plain(v).replace('\n', '')
    if not p:
        return None, ''
    if p in ('-', '－', 'ー'):
        return '対象外', ''
    if p.startswith('成立'):
        return '成立', ('' if p == '成立' else p)
    if p.startswith('（') or p.startswith('('):
        return '対象外', p
    for k, c in (('継続', '継続協議'), ('不成立', '不成立'), ('取り下げ', '取り下げ'), ('取下', '取り下げ')):
        if k in p:
            return c, ('' if p == c else p)
    return None, p      # 令和2〜3年度は結果が文章（「マッチング成功した。」など）


def _outcome(v):
    p = _plain(v).replace('\n', '')
    if not p or p == '未記入':
        return None, ''
    if p in OUTCOMES:
        return p, ''
    return 'その他', p


def parse_workbook(stream):
    """Excel を読み，年度ごとの行の候補を返す．[{sheet, fiscal_year, rows: [vals], messages}]"""
    import openpyxl
    wb = openpyxl.load_workbook(stream, data_only=True, read_only=True)
    out = []
    for ws in wb.worksheets:
        fy = _sheet_fy(ws.title)
        if fy is None:
            continue
        allrows = list(ws.iter_rows(values_only=True))
        if len(allrows) < 5:
            continue
        h3, h4 = allrows[2], allrows[3]
        cols, last = {}, ''
        for j in range(max(len(h3), len(h4))):
            a = _ud.normalize('NFKC', _s(h3[j] if j < len(h3) else '')).replace('\n', '')
            b = _ud.normalize('NFKC', _s(h4[j] if j < len(h4) else '')).replace('\n', '')
            last = a or last
            for key in ([a + b, b, a] if b else [a]):
                if b == '結果':
                    key = '結果@J'
                f = _HEADN.get(key)
                if f == 'extra1' and 'extra1' in cols.values():
                    f = 'extra2'
                if f and f not in cols.values():
                    cols[j] = f
                    break
        msgs, rows, cont = [], [], 0
        for r in allrows[4:]:
            cells = [r[j] if j < len(r) else None for j in range(len(r))]
            if any(_s(c).startswith('■') for c in cells[:4]):
                break
            v = {f: cells[j] for j, f in cols.items() if j < len(cells)}
            if not (_s(v.get('org_name')) or _s(v.get('summary'))):
                continue
            notes = []
            no = _s(v.get('consult_no'))
            # 整理番号は「年度-…-番号」の形だけを使う．「-」は前年度から続く契約，「（契約のみ）」などは契約だけの行
            plain_no = bool(_re.match(r'^\d{4}[-_]', no))
            row = {'consult_no': no if plain_no else None, 'continuing': bool(no) and not plain_no,
                   'kind': ('前年度継続' if no in ('-', '－') else _re.sub(r'[（）()]', '', no)) if no and not plain_no else ''}
            for f in ('org_name', 'contact_person', 'contact_info', 'summary', 'budget', 'wished_faculty',
                      'answer_due', 'handled_by', 'answer_method', 'faculty', 'discussion', 'answer'):
                row[f] = _s(v.get(f)) or None
            if v.get('dept2') and _s(v['dept2']):
                row['dept'] = ' '.join(x for x in (_s(v.get('dept')), _s(v['dept2'])) if x) or None
            else:
                row['dept'] = _s(v.get('dept')) or None
            rd = _excel_dt(v.get('received_raw'), fy)
            row['received_at'] = rd
            if rd is None and _s(v.get('received_raw')):
                notes.append('依頼日時（元）：' + _s(v['received_raw']))
            ad = v.get('answered_at')
            adt = _excel_dt(ad, fy) if isinstance(ad, (int, float, datetime.date)) else None
            row['answered_at'] = (adt.strftime('%Y-%m-%d') if adt else _s(ad)) or None
            row['method'], n = _pick(v.get('method'), METHODS, {'来訪': '来学', '電話': '電話', 'メール': 'メール'})
            if n:
                notes.append('依頼方法（元）：' + n)
            row['category'], n = _pick(v.get('category'), CATEGORIES)
            if n:
                notes.append('カテゴリー（元）：' + n)
            row['policy'], n = _pick(v.get('policy'), POLICIES)
            if n:
                notes.append('対応方針（元）：' + n)
            res, n = _result(v.get('result_raw'))
            row['result'] = res
            if n:
                if res is None:
                    row['discussion'] = '\n'.join(x for x in (row['discussion'], '結果：' + n) if x)
                else:
                    notes.append('結果（元）：' + n)
            pt = _s(v.get('progress_text'))
            if pt:
                row['answer'] = '\n'.join(x for x in (pt, row['answer']) if x)
            oc, n = _outcome(v.get('outcome_raw'))
            row['outcome_type'] = oc
            if n:
                notes.append('集計区分（元）：' + n)
            cr = _plain(v.get('count_raw'))
            if 'count_raw' in cols.values():
                row['count_in_stats'] = 1 if cr in ('○', '〇') else 0
            else:
                row['count_in_stats'] = 0 if row['continuing'] else 1
            row['with_city'] = 1 if _plain(v.get('with_city')) in ('○', '〇') else 0
            if _plain(v.get('with_city')) not in ('', '○', '〇'):
                notes.append('市との連携事業（元）：' + _s(v.get('with_city')))
            ex = ' '.join(x for x in (_s(v.get('extra1')), _s(v.get('extra2'))) if x)
            if ex:
                notes.append('状況（元）：' + ex.replace('\n', ' '))
            row['progress'] = '対応中' if ('継続中' in ex or res == '継続協議') else '完了'
            if _s(v.get('fix_note')):
                notes.append('修正内容（R8.12.3）：' + _s(v['fix_note']))
            row['note'] = '\n'.join(['（' + ws.title.strip() + ' から取り込み）'] + notes)
            if row['continuing']:
                cont += 1
            rows.append(row)
        out.append({'sheet': ws.title.strip(), 'fiscal_year': fy, 'rows': rows, 'continuing': cont,
                    'messages': msgs})
    return out


@kitare_deliberation_bp.route('/api/consult/import', methods=['POST'])
@login_required
def api_consult_import():
    """Excel（連携依頼一覧表）の取り込み．form: file, run=0|1（0 は点検だけ），replace=0|1（同じ年度を置き換える）"""
    uid = session.get('user_id')
    if not is_business(uid):
        return _deny()
    ensure_table()
    f = request.files.get('file')
    if not f or not f.filename.lower().endswith(('.xlsx', '.xlsm')):
        return jsonify({'success': False, 'error': 'Excel ファイル（.xlsx）を選んでください'}), 400
    run = request.form.get('run') == '1'
    replace = request.form.get('replace') == '1'
    try:
        sheets = parse_workbook(f.stream)
    except Exception as e:
        logging.error('consult import parse: %s', e)
        return jsonify({'success': False, 'error': 'Excel を読めませんでした：%s' % e}), 400
    if not sheets:
        return jsonify({'success': False, 'error': '「令和N年度案件」のシートが見つかりません'}), 400
    now = get_jst_now()
    report = []
    conn = _conn()
    try:
        cur = conn.cursor(dictionary=True)
        for sh in sheets:
            fy = sh['fiscal_year']
            cur.execute(f"SELECT COUNT(*) AS n FROM {TABLE} WHERE fiscal_year = %s", (fy,))
            have = int(cur.fetchone()['n'])
            item = {'sheet': sh['sheet'], 'fiscal_year': fy, 'rows': len(sh['rows']),
                    'counted': sum(1 for r in sh['rows'] if r['count_in_stats']),
                    'continuing': sh['continuing'], 'existing': have, 'action': ''}
            if have and not replace:
                item['action'] = '飛ばす（この年度の記録が台帳にもうあります）'
                report.append(item)
                continue
            item['action'] = ('置き換える' if have else '入れる')
            if run:
                if have:
                    cur.execute(f"DELETE FROM {TABLE} WHERE fiscal_year = %s", (fy,))
                seq, k = 0, 0
                used_no, used_sq = set(), set()
                for r in sh['rows']:
                    if r['continuing']:
                        k += 1
                        no, sq = f"{fy}-{r['kind']}-{k}", 1000 + k
                    else:
                        seq += 1
                        m = _re.search(r'(\d+)$', r['consult_no'] or '')
                        sq = int(m.group(1)) if (r['consult_no'] and m) else seq
                        no = r['consult_no'] or f'{fy}-連携相談-{sq}'
                    if no in used_no or sq in used_sq:          # 元の整理番号が重なっているとき
                        sq = max(used_sq | {sq}) + 1
                        no = f'{no}（{sq}）'
                    used_no.add(no)
                    used_sq.add(sq)
                    vals = {k2: r.get(k2) for k2 in TEXT_FIELDS}
                    vals['org_name'] = vals['org_name'] or ''
                    vals.update(received_at=r['received_at'], count_in_stats=r['count_in_stats'],
                                with_city=r['with_city'], kitare_case_id=None)
                    colsn = list(vals) + ['fiscal_year', 'seq_no', 'consult_no', 'created_by', 'created_at',
                                          'updated_by', 'updated_at']
                    cur.execute(f"INSERT INTO {TABLE} ({', '.join(colsn)}) VALUES ({', '.join(['%s'] * len(colsn))})",
                                [vals[c] for c in vals] + [fy, sq, no, uid, now, uid, now])
            report.append(item)
        if run:
            conn.commit()
        cur.close()
    except Exception as e:
        conn.rollback()
        logging.error('consult import: %s', e)
        return jsonify({'success': False, 'error': '取り込めませんでした（何も変えていません）：%s' % e}), 500
    finally:
        conn.close()
    return jsonify({'success': True, 'run': run, 'report': report})


# ────────────────────────────────────────────
# 連携相談 stats のページ（2026-12-21）
#   /kitare_deliberation/consult/stats?from=2020&to=2026
#   XX年度～YY年度の連携相談の結果の集計表と，集計区分の推移のサンキー図を1枚のHTMLで出す．
#   数えるのは「連携相談数に計上」の記録．成約は集計区分が連携事業・受託研究・受託事業・共同研究・共同事業・学術指導のもの．
# ────────────────────────────────────────────
from flask import render_template

CONTRACTED = ['連携事業', '受託研究', '受託事業', '共同研究', '共同事業', '学術指導']


@kitare_deliberation_bp.route('/consult/stats', methods=['GET'])
@login_required
def consult_stats_page():
    if not is_business(session.get('user_id')):
        return Response('業務会議（委員長・事務局）だけが見られます', status=403)
    ensure_table()
    rows = _select()
    have = sorted({r['fiscal_year'] for r in rows})
    cfy = get_current_fiscal_year()
    lo = request.args.get('from', type=int) or (have[0] if have else cfy)
    hi = request.args.get('to', type=int) or max(have[-1] if have else cfy, cfy)
    if lo > hi:
        lo, hi = hi, lo
    years = list(range(lo, hi + 1))
    rows = [r for r in rows if lo <= r['fiscal_year'] <= hi]
    counted = [r for r in rows if r.get('count_in_stats')]

    def per_year(pred, src=counted):
        return [sum(1 for r in src if r['fiscal_year'] == y and pred(r)) for y in years]

    order = OUTCOMES + ['（未記入）']
    present = {(r.get('outcome_type') or '（未記入）') for r in counted}
    cats = [c for c in order if c in present] + sorted(present - set(order))
    by_outcome = [{'name': c, 'values': per_year(lambda r, c=c: (r.get('outcome_type') or '（未記入）') == c)} for c in cats]
    rorder = RESULTS + ['（未記入）']
    rpresent = {(r.get('result') or '（未記入）') for r in counted}
    by_result = [{'name': c, 'values': per_year(lambda r, c=c: (r.get('result') or '（未記入）') == c)}
                 for c in [x for x in rorder if x in rpresent] + sorted(rpresent - set(rorder))]
    total = per_year(lambda r: True)
    contracted = per_year(lambda r: r.get('outcome_type') in CONTRACTED)
    summary = [
        {'name': '登録した記録', 'values': per_year(lambda r: True, rows), 'note': '計上しないものを含む'},
        {'name': '連携相談数', 'values': total, 'strong': True, 'note': '「連携相談数に計上」の記録'},
        {'name': '成約数', 'values': contracted, 'note': '集計区分が ' + '・'.join(CONTRACTED)},
        {'name': '不成約数', 'values': [t - c for t, c in zip(total, contracted)], 'note': '連携相談数－成約数（継続協議を含む）'},
        {'name': '成約率', 'values': [f'{c / t * 100:.0f}%' if t else '—' for t, c in zip(total, contracted)], 'note': ''},
        {'name': '市との連携事業', 'values': per_year(lambda r: r.get('with_city')), 'note': ''},
        {'name': '通常審議に附議', 'values': per_year(lambda r: r.get('kitare_case_id')), 'note': ''},
    ]
    return render_template('kitare_deliberation/consult_stats.html', years=years, lo=lo, hi=hi,
                           have=have, summary=summary, by_outcome=by_outcome, by_result=by_result,
                           contracted_names=CONTRACTED)
