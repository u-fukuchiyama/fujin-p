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
kitare_deliberation.pinapi - ブリコルールの口（2026-12-20 追加）

キターレオンライン審議の「通常審議」の案件を，1案件＝1ピンにして渡す．
キターレ_管理運営の「ブリコルールたち」が，pinapi.py に BRICOLEUR と pins() を
持つアプリを自動で見つけ，アプリ型のブリコルールとして登録・実行する．
既存のルート・表・画面は変えず，このファイルを足しただけである（読み取り専用）．

送る案件：終局した案件のうち，可決・否決・打ち切り・取り下げ．
  審議中以前（チャンネル開設〜審議中）は送らない．不受理も送らない
  （一覧画面でも不受理は出さない扱いのため）．
  終局した案件は変わらないので，送った案件があとで消えることはない．

ピンの決まり（何度読んでも同じ案件は同じ形になるようにしてある）
  key        kitare_deliberation:<案件番号>（例 kitare_deliberation:K-2026-018）
  title      案件番号 案件名（人事案件は公開用の件名）
  body_md    案件情報／添書／書類の名前／審議の記録（審議トラックの発言と，
             委員会から申請者への通知を時刻順に）／議決のコメント／状態の経過
             人事案件は案件情報と状態の経過だけにする（添書・審議の中身は送らない）
  source_ref 審議画面の相対 URL（/kitare_deliberation/case/<id>）
  source_at  案件の最終更新・最後の発言の日時
  pin_at     終局日（無ければ議決日時，受付日）

同梱の連携申請審査（ext_engagement）も，もう1人のブリコルールとして渡す
（BRICOLEURS．キターレ_管理運営ではキー app:kitare_deliberation.ext_engagement になる）．
  送る案件：承認・不承認・取り下げで確定したもの（下書き・審議中は送らない）
  key        ext_engagement:<案件番号>（例 ext_engagement:2026-共同研究-11）
  title      案件番号 課題名／事業名
  body_md    案件情報（種別・新規/継続・申請No・相手方・期間・代表者・経費・事前協議・審査期限）／
             内容／審議の記録（コメントと提案を時刻順に）／委員の意見表明（ラウンドごと）／所見
  source_ref 審査画面の相対 URL（/ext_engagement/case/<id>）
  pin_at     承認日（確定日．無ければ審査期限）
"""
import datetime
import logging

from .routes import _conn, STATUS_LABELS, fmt_date, fmt_datetime

BRICOLEUR = {
    'name': 'キターレオンライン審議（通常審議）',
    'description': '通常審議の案件のうち，可決・否決・打ち切り・取り下げで終局したものを1案件1ピンにする'
                   '（添書・審議の記録・議決・経過）',
    'source_desc': 'キターレオンライン審議 kitare_cases ほか（審議トラック・申請者への通知・状態の履歴）',
}

SEND_STATUSES = ('approved', 'rejected', 'terminated', 'withdrawn')
KEY_PREFIX = 'kitare_deliberation:'


def _as_dt(v):
    if v is None:
        return None
    if isinstance(v, datetime.datetime):
        return v
    if isinstance(v, datetime.date):
        return datetime.datetime(v.year, v.month, v.day)
    return None


def _quote(text):
    lines = (text or '').replace('\r\n', '\n').strip().split('\n')
    return '\n'.join('> ' + ln if ln.strip() else '>' for ln in lines)


def _case_md(c, cat, docs, track, hist):
    personnel = bool(c['is_personnel'])
    who = c.get('applicant_name') or ''
    if c.get('applicant_affiliation'):
        who += f"（{c['applicant_affiliation']}）"
    info = [f"- 案件番号：{c['case_display_id']}",
            f"- 結果：{STATUS_LABELS.get(c['status'], c['status'])}",
            f"- 年度：{c['fiscal_year']}年度"]
    if not personnel:
        info += [f"- カテゴリー：{cat or '未分類'}",
                 f"- 申請者：{who or '—'}"]
    else:
        info.append('- 人事案件（件名は公開用．添書と審議の中身は載せない）')
    info += [f"- 受付日：{fmt_date(c['received_date']) or '—'}",
             f"- 審議期日：{fmt_date(c['deadline']) or '未設定'}"
             + (f"（延長 {c['extension_count']} 回）" if c.get('extension_count') else ''),
             f"- 終局日：{fmt_date(c['final_date']) or '—'}"]
    if c.get('approved_date'):
        info.append(f"- 可決日：{fmt_date(c['approved_date'])}")
    out = ['## 案件情報', *info]
    if not personnel:
        if (c.get('accept_note') or '').strip():
            out += ['', '## 受理判断所見', c['accept_note'].strip()]
        if (c.get('cover_letter') or '').strip():
            out += ['', '## 添書', c['cover_letter'].strip()]
        if docs:
            out += ['', '## 書類'] + [f"- {d}" for d in docs]
        if track:
            out += ['', '## 審議の記録']
            for t in track:
                mark = '【申請者へ通知】' if t['src'] == 'applicant' else ('【重要】' if t['kind'] == 'alert' else '')
                out += ['', f"**{fmt_datetime(t['at'])} {t['name']}** {mark}".rstrip(), _quote(t['body'])]
        if (c.get('decision_note') or '').strip():
            when = f"（{fmt_datetime(c['decision_at'])}）" if c.get('decision_at') else ''
            out += ['', f'## 議決のコメント（委員会宛て）{when}', c['decision_note'].strip()]
    if hist:
        out += ['', '## 状態の経過']
        for h in hist:
            frm = STATUS_LABELS.get(h['from_status'], h['from_status'] or '—')
            to = STATUS_LABELS.get(h['to_status'], h['to_status'])
            out.append(f"- {fmt_datetime(h['created_at'])} {frm} → {to}"
                       + (f"（{h['note']}）" if h.get('note') else ''))
    return '\n'.join(out).strip()


def pins():
    """終局した通常審議の案件を 1案件＝1ピン にする．戻り値 (pins, 全部を見たか, メッセージ)"""
    conn = _conn()
    try:
        cur = conn.cursor(dictionary=True)
        ph = ','.join(['%s'] * len(SEND_STATUSES))
        cur.execute("SELECT c.*, k.name AS category_name FROM kitare_cases c "
                    "LEFT JOIN kitare_categories k ON k.id = c.category_id "
                    f"WHERE c.status IN ({ph}) ORDER BY c.fiscal_year, c.seq_no", SEND_STATUSES)
        cases = cur.fetchall()
        ids = [c['id'] for c in cases]
        docs, track, hist = {}, {}, {}
        if ids:
            ip = ','.join(['%s'] * len(ids))
            cur.execute(f"SELECT case_id, title, original_filename FROM kitare_documents "
                        f"WHERE case_id IN ({ip}) ORDER BY id", ids)
            for r in cur.fetchall():
                name = r['title'] or r['original_filename'] or '（無題）'
                if r.get('original_filename') and r['original_filename'] != name:
                    name += f"（{r['original_filename']}）"
                docs.setdefault(r['case_id'], []).append(name)
            cur.execute(f"SELECT m.id, m.case_id, m.body, m.message_kind, m.created_at, u.full_name "
                        f"FROM kitare_review_messages m LEFT JOIN users u ON u.id = m.user_id "
                        f"WHERE m.case_id IN ({ip})", ids)
            for r in cur.fetchall():
                track.setdefault(r['case_id'], []).append(
                    {'id': r['id'], 'src': 'review', 'kind': r['message_kind'] or 'normal', 'at': r['created_at'],
                     'name': r['full_name'] or '（不明）', 'body': r['body']})
            cur.execute(f"SELECT m.id, m.case_id, m.body, m.created_at, u.full_name "
                        f"FROM kitare_applicant_messages m LEFT JOIN users u ON u.id = m.user_id "
                        f"WHERE m.case_id IN ({ip}) AND m.role <> 'applicant'", ids)
            for r in cur.fetchall():
                track.setdefault(r['case_id'], []).append(
                    {'id': r['id'], 'src': 'applicant', 'kind': 'normal', 'at': r['created_at'],
                     'name': r['full_name'] or '（不明）', 'body': r['body']})
            cur.execute(f"SELECT case_id, from_status, to_status, note, created_at FROM kitare_status_history "
                        f"WHERE case_id IN ({ip}) ORDER BY created_at, id", ids)
            for r in cur.fetchall():
                hist.setdefault(r['case_id'], []).append(r)
        cur.close()
    finally:
        conn.close()

    out = []
    for c in cases:
        tr = sorted(track.get(c['id'], []), key=lambda t: (t['at'] or datetime.datetime.min, t['src'], t['id']))
        title = (c.get('public_title') or '（人事案件）') if c['is_personnel'] else c['title']
        last = [_as_dt(c.get('updated_at'))] + [_as_dt(t['at']) for t in tr]
        last = [d for d in last if d]
        out.append({
            'key': KEY_PREFIX + c['case_display_id'],
            'title': f"{c['case_display_id']} {title}",
            'body_md': _case_md(c, c.get('category_name'), docs.get(c['id'], []), tr, hist.get(c['id'], [])),
            'source_ref': f"/kitare_deliberation/case/{c['id']}",
            'source_at': max(last) if last else None,
            'pin_at': _as_dt(c.get('final_date')) or _as_dt(c.get('decision_at')) or _as_dt(c.get('received_date')),
        })
    n = {}
    for c in cases:
        n[c['status']] = n.get(c['status'], 0) + 1
    detail = '・'.join(f"{STATUS_LABELS[s]} {n[s]}" for s in SEND_STATUSES if n.get(s))
    logging.info('kitare_deliberation pinapi: %d pins', len(out))
    return out, True, f"終局した通常審議 {len(out)} 件を読みました（{detail or 'なし'}）"



# ────────────────────────────────────────────
# 連携申請審査（ext_engagement）
# ────────────────────────────────────────────
EXT_SEND_STATUSES = ('approved', 'rejected', 'withdrawn')
EXT_KEY_PREFIX = 'ext_engagement:'
EXT_COMMENT_LABELS = {'opinion': '意見', 'question': '質問', 'answer': '回答', 'conclusion': '結論',
                      'motion': '提案', 'motion_adopted': '提案の採択', 'motion_withdrawn': '提案の取り下げ'}


def _yen(v):
    return f"{int(v):,} 円" if v not in (None, '') else '—'


def _ext_case_md(c, E, M, comments, votes, motions, mvotes):
    tk = c['type_key']
    rep = '　'.join(x for x in (c.get('faculty_dept'), c.get('representative_name')) if x)
    period = ''
    if c.get('period_start') or c.get('period_end'):
        period = f"{fmt_date(c.get('period_start'))} ～ {fmt_date(c.get('period_end'))}".strip()
    done_label = '承認日' if c['status'] == 'approved' else '確定日'
    info = [f"- 案件番号：{E.format_case_id(c['fiscal_year'], tk, c['seq_no'])}"
            + (f"（申請No：{c['application_no']}）" if c.get('application_no') else ''),
            f"- 結果：{E.STATUS_LABELS.get(c['status'], c['status'])}",
            f"- 種別：{E.TYPE_LABELS.get(tk, tk)}（{'新規' if c.get('is_new_application') else '継続'}）",
            f"- 年度：{c['fiscal_year']}年度",
            f"- {E.ORG_LABEL.get(tk, '申請組織')}：{c.get('org_name') or '—'}",
            f"- {E.PERIOD_LABEL.get(tk, '期間')}：{period or '—'}",
            f"- {E.REP_LABEL.get(tk, '代表者')}：{rep or '—'}"]
    if c.get('research_fee'):
        info.append(f"- 研究費等：{c['research_fee']}")
    if c.get('direct_fee') is not None or c.get('indirect_fee') is not None:
        info.append(f"- 直接経費：{_yen(c.get('direct_fee'))}／間接経費：{_yen(c.get('indirect_fee'))}")
    info += [f"- 審査期限：{fmt_datetime(c.get('review_end')) or '—'}",
             f"- {done_label}：{fmt_date(c.get('approved_date')) or '—'}"]
    if c.get('doc_url'):
        info.append(f"- 書類：{c['doc_url'].strip()}")
    out = ['## 案件情報', *info]
    if (c.get('pre_consultation') or '').strip():
        out += ['', '## 事前協議', c['pre_consultation'].strip()]
    if (c.get('content') or '').strip():
        out += ['', '## 内容', c['content'].strip()]
    events = []
    for r in comments:
        events.append((r['created_at'], 0, r['id'],
                       f"**{fmt_datetime(r['created_at'])} {r['name']}** 【{EXT_COMMENT_LABELS.get(r['comment_type'], r['comment_type'])}】",
                       r['content']))
    for m in motions:
        lines = [f"結論案：{M.MOTION_DECISION_LABELS.get(m['proposed_decision'], m['proposed_decision'])}",
                 f"状態：{M.MOTION_STATUS_LABELS.get(m['status'], m['status'])}", '', (m.get('proposal') or '').strip()]
        if (m.get('conditions') or '').strip():
            lines += ['', '条件：' + m['conditions'].strip()]
        if (m.get('reason') or '').strip():
            lines += ['', '理由：' + m['reason'].strip()]
        for v in mvotes.get(m['id'], []):
            lines.append(f"- {v['name']}：{M.MOTION_VOTE_LABELS.get(v['vote'], v['vote'])}"
                         + (f"　{v['comment'].strip()}" if (v.get('comment') or '').strip() else ''))
        if (m.get('closing_note') or '').strip():
            lines += ['', '付記：' + m['closing_note'].strip()]
        events.append((m['created_at'], 1, m['id'],
                       f"**{fmt_datetime(m['created_at'])} {m['name']}** 【委員長提案 第{m['motion_no']}号】",
                       '\n'.join(lines)))
    events.sort(key=lambda e: (e[0] or datetime.datetime.min, e[1], e[2]))
    if events:
        out += ['', '## 審議の記録']
        for _, _, _, head, body in events:
            out += ['', head, _quote(body)]
    if votes:
        out += ['', '## 委員の意見表明']
        rounds = sorted({v['round_no'] for v in votes})
        for rn in rounds:
            if len(rounds) > 1:
                out.append(f"- 第{rn}ラウンド")
            for v in [v for v in votes if v['round_no'] == rn]:
                line = f"{v['name']}：{E.VOTE_LABELS.get(v['vote'], v['vote'])}"
                if (v.get('comment') or '').strip():
                    line += f"　{' '.join(v['comment'].split())}"
                out.append(('  - ' if len(rounds) > 1 else '- ') + line)
    if (c.get('decision') or '').strip():
        out += ['', '## 所見', c['decision'].strip()]
    return '\n'.join(out).strip()


def ext_pins():
    """確定した連携申請審査の案件を 1案件＝1ピン にする．戻り値 (pins, 全部を見たか, メッセージ)"""
    from .engagement import routes as E
    from .engagement import motions as M
    conn = _conn()
    try:
        cur = conn.cursor(dictionary=True)
        ph = ','.join(['%s'] * len(EXT_SEND_STATUSES))
        cur.execute(f"SELECT * FROM ext_engagement_cases WHERE status IN ({ph}) "
                    f"ORDER BY fiscal_year, type_key, seq_no", EXT_SEND_STATUSES)
        cases = cur.fetchall()
        ids = [c['id'] for c in cases]
        comments, votes, motions, mvotes = {}, {}, {}, {}
        if ids:
            ip = ','.join(['%s'] * len(ids))
            cur.execute(f"SELECT m.id, m.case_id, m.comment_type, m.content, m.created_at, u.full_name AS name "
                        f"FROM ext_engagement_comments m LEFT JOIN users u ON u.id = m.user_id "
                        f"WHERE m.case_id IN ({ip})", ids)
            for r in cur.fetchall():
                r['name'] = r['name'] or '（不明）'
                comments.setdefault(r['case_id'], []).append(r)
            cur.execute(f"SELECT v.case_id, v.round_no, v.vote, v.comment, v.id, u.full_name AS name "
                        f"FROM ext_engagement_votes v LEFT JOIN users u ON u.id = v.user_id "
                        f"WHERE v.case_id IN ({ip}) ORDER BY v.round_no, v.created_at, v.id", ids)
            for r in cur.fetchall():
                r['name'] = r['name'] or '（不明）'
                votes.setdefault(r['case_id'], []).append(r)
            cur.execute(f"SELECT m.*, u.full_name AS name FROM ext_engagement_motions m "
                        f"LEFT JOIN users u ON u.id = m.proposed_by WHERE m.case_id IN ({ip}) ORDER BY m.id", ids)
            mids = []
            for r in cur.fetchall():
                r['name'] = r['name'] or '（不明）'
                motions.setdefault(r['case_id'], []).append(r)
                mids.append(r['id'])
            if mids:
                mp = ','.join(['%s'] * len(mids))
                cur.execute(f"SELECT v.motion_id, v.vote, v.comment, u.full_name AS name "
                            f"FROM ext_engagement_motion_votes v LEFT JOIN users u ON u.id = v.user_id "
                            f"WHERE v.motion_id IN ({mp}) ORDER BY v.created_at, v.id", mids)
                for r in cur.fetchall():
                    r['name'] = r['name'] or '（不明）'
                    mvotes.setdefault(r['motion_id'], []).append(r)
        cur.close()
    finally:
        conn.close()

    out = []
    for c in cases:
        did = E.format_case_id(c['fiscal_year'], c['type_key'], c['seq_no'])
        cm = comments.get(c['id'], [])
        last = [_as_dt(c.get('updated_at'))] + [_as_dt(r['created_at']) for r in cm]
        last = [d for d in last if d]
        out.append({
            'key': EXT_KEY_PREFIX + did,
            'title': f"{did} {c['title']}",
            'body_md': _ext_case_md(c, E, M, cm, votes.get(c['id'], []), motions.get(c['id'], []), mvotes),
            'source_ref': f"/ext_engagement/case/{c['id']}",
            'source_at': max(last) if last else None,
            'pin_at': _as_dt(c.get('approved_date')) or _as_dt(c.get('review_end')),
        })
    n = {}
    for c in cases:
        n[c['status']] = n.get(c['status'], 0) + 1
    from .engagement.routes import STATUS_LABELS as ES
    detail = '・'.join(f"{ES[s]} {n[s]}" for s in EXT_SEND_STATUSES if n.get(s))
    return out, True, f"確定した連携申請審査 {len(out)} 件を読みました（{detail or 'なし'}）"


# 同じアプリの中のもう1人のブリコルール（キターレ_管理運営 v0.2 以降が読む）
BRICOLEURS = {
    'ext_engagement': {
        'name': '連携申請審査',
        'description': '連携申請審査（受託・共同の研究・事業）の案件のうち，承認・不承認・取り下げで確定したものを'
                       '1案件1ピンにする（案件情報・内容・審議の記録・意見表明・所見）',
        'source_desc': '連携申請審査 ext_engagement_cases ほか（コメント・委員長提案・意見表明）',
        'pins': ext_pins,
    },
}
