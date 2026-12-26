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
stl_management - 画面（ルート）

ログイン必須．書き込み（POST）は同一オリジンだけ．権限は store.py の冒頭を参照．
admin はヘッダのボタンで「事務局」「概況の閲覧者」「団体の学生」の見え方を確かめられる（確認ビュー．書き込めない）．
"""
import datetime
import html as _html
import io
import json
import logging
import os
import re
import uuid
from decimal import Decimal
from types import SimpleNamespace
from urllib.parse import parse_qsl, quote, urlparse

import mysql.connector
from flask import (Response, abort, flash, g, jsonify, redirect, render_template, request, send_file,
                   session, url_for)

from auth import redirect_to_dashboard
from decorators import login_required

from . import ledger as L
from . import store as S
from . import stl_management_bp as bp

VIEW_AS = 'stlm_view_as'
FILES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', 'files')
MAX_FILE = 20 * 1024 * 1024
MAX_FILES = 20
MAX_LINES = 200
PAGE = 50
RX = {'good': '👍', 'heart': '❤️', 'party': '🎉', 'smile': '😄', 'eyes': '👀', 'thanks': '🙏', 'done': '✅', 'idea': '💡'}
_OFFICE = 'application/vnd.openxmlformats-officedocument.'
FILE_TYPES = {          # 拡張子: (MIME，先頭のバイト列)
    'png': ('image/png', b'\x89PNG\r\n\x1a\n'), 'jpg': ('image/jpeg', b'\xff\xd8\xff'),
    'jpeg': ('image/jpeg', b'\xff\xd8\xff'), 'pdf': ('application/pdf', b'%PDF-'),
    'docx': (_OFFICE + 'wordprocessingml.document', b'PK\x03\x04'),
    'xlsx': (_OFFICE + 'spreadsheetml.sheet', b'PK\x03\x04'),
    'pptx': (_OFFICE + 'presentationml.presentation', b'PK\x03\x04'),
}
RECEIPT_EXT = ('png', 'jpg', 'jpeg', 'pdf')


# ── 共通 ──────────────────────────────────────

@bp.before_request
def _guard():
    if request.endpoint == 'stl_management.return_to_fujin':
        return None
    if 'user_id' not in session:
        return redirect(url_for('auth.login', next=request.url))
    if request.method == 'POST':
        src = request.headers.get('Origin') or request.headers.get('Referer') or ''
        if src and urlparse(src).netloc != request.host:
            abort(403)
    if not S.manager_ready():
        g.stlm = SimpleNamespace(uid=session['user_id'], role=None, teams={}, real=None, view=None, staff=False,
                                 office=False, member=False)
        return _deny('えすてぃマネ（stl_manager）の表がこのサイトにありません．先に えすてぃマネ を入れてください', 503)
    S.ensure_schema()
    a = _access()
    if request.method == 'POST' and a.view and request.endpoint != 'stl_management.view_as':
        flash('確認ビューでは書き込めません．「管理者」に戻してから操作してください', 'error')
        return redirect(request.referrer or url_for('.index'))
    return None


def _access():
    """この人にできること．staff＝事務局（admin を含む），office＝概況の閲覧者以上，teams＝所属団体 {id: role}"""
    uid = session['user_id']
    real = S.role_of(uid)
    role, teams, view = real, S.teams_of(uid), None
    if real == 'admin' and session.get(VIEW_AS):
        v = str(session[VIEW_AS])
        if v in S.VIEW_ROLES:
            role, teams, view = v, {}, {'key': v, 'label': S.VIEW_ROLES[v]}
        elif v.startswith('team:') and (t := S.team(S.parse_int(v[5:]) or 0)):
            role, teams, view = None, {t['id']: 'editor'}, {'key': v, 'label': f'「{t["name"]}」の学生'}
        else:
            session.pop(VIEW_AS, None)
    staff = role in ('admin', 'staff')
    g.stlm = SimpleNamespace(uid=uid, role=role, teams=teams, real=real, view=view, staff=staff,
                             office=staff or role == 'reader', member=bool(teams))
    return g.stlm


def _deny(msg='このページを開く権限がありません', code=403):
    return render_template('stl_management/deny.html', msg=msg), code


def _need(ok, msg='この操作をする権限がありません'):
    """権限が無ければ 403 の画面で止める"""
    if not ok:
        abort(Response(render_template('stl_management/deny.html', msg=msg), 403))


@bp.context_processor
def _inject():
    a = getattr(g, 'stlm', None)
    out = {'A': a, 'yen': S.yen, 'rx_icons': RX, 'channels': S.CHANNELS, 'url_try': _try_url, 'switch': None,
           'n_unread': 0, 'n_wait': 0}
    if not a or not (a.office or a.member):
        return out
    try:
        if a.real == 'admin':
            fy = S.current_fy()
            out['switch'] = [(k, v) for k, v in S.VIEW_ROLES.items()], \
                [(f'team:{t["id"]}', t['name']) for t in S.teams(fy) if t['active']]
        if a.staff:
            out['n_wait'] = S.q("SELECT COUNT(*) AS n FROM stl_mgmt_claims WHERE status = 'submitted'", one=True)['n']
        if a.staff or a.member:
            out['n_unread'] = sum(c['unread'] for c in _channels(S.current_fy()))
    except mysql.connector.Error as e:
        logging.warning('stl_management nav: %s', e)
    return out


def _try_url(endpoint, **kw):
    try:
        return url_for(endpoint, **kw)
    except Exception:
        return ''


def _md(text):
    """MD → 無害化済みの HTML．変換できないときは文字のまま"""
    try:
        from markdown_converter import process_markdown_for_preview
        return process_markdown_for_preview(text or '')
    except Exception as e:
        logging.warning('stl_management markdown: %s', e)
        return '<div style="white-space:pre-wrap">' + _html.escape(text or '') + '</div>'


def _fy_arg():
    fy = S.parse_int(request.args.get('fy'))
    if fy and 2000 <= fy <= 2100:
        return fy
    a = g.stlm
    if not a.office and a.teams:                     # 学生は所属団体のいちばん新しい年度
        ys = [t['fiscal_year'] for t in S.teams(ids=list(a.teams))]
        return S.current_fy() if S.current_fy() in ys else max(ys)
    return S.current_fy()


def _my_name():
    return S.user_name(g.stlm.uid)


def _sees_team(tid):
    return g.stlm.office or tid in g.stlm.teams


def _sees_claims(tid):
    """請求の明細・領収書・団体の連絡：事務局と，その団体の人だけ（概況の閲覧者は見えない）"""
    return g.stlm.staff or tid in g.stlm.teams


def _edits_team(tid):
    return g.stlm.staff or g.stlm.teams.get(tid) == 'editor'


@bp.route('/return_to_fujin')
@login_required
def return_to_fujin():
    return redirect_to_dashboard()


@bp.route('/view_as', methods=['POST'])
@login_required
def view_as():
    _need(g.stlm.real == 'admin')
    v = request.form.get('view') or ''
    if v:
        session[VIEW_AS] = v
    else:
        session.pop(VIEW_AS, None)
    return redirect(url_for('.index'))


# ── ダッシュボード ─────────────────────────────

def _cards():
    a = g.stlm
    seen = {'all'} | ({'office'} if a.office else set()) | ({'staff'} if a.staff else set())
    out = []
    for c in S.q("SELECT * FROM stl_mgmt_cards WHERE is_active = 1 ORDER BY priority, id"):
        if c['audience'] not in seen:
            continue
        href, ext = _resolve(c['target'])
        out.append(dict(c, href=href, external=ext))
    return out


def _resolve(target):
    """カードの飛び先 → (URL, 外部か)．このサイトに無い endpoint は空"""
    t = (target or '').strip()
    if t.startswith('/') and not t.startswith('//'):
        return t, False
    if re.match(r'https?://', t, re.I):
        return t, True
    ep, _, qs = t.partition('?')
    return (_try_url(ep, **dict(parse_qsl(qs))) if '.' in ep else ''), False


@bp.route('/')
@login_required
def index():
    a = g.stlm
    if not a.office and not a.member:
        return _deny('えすてぃマは，STL の団体のメンバーと事務局が使うアプリです．団体のメンバーなのに開けないときは，'
                     '事務局に名簿への登録を頼んでください')
    fy = _fy_arg()
    ctx = {'tab': 'home', 'fy': fy, 'cards': _cards(), 'mine': None, 'rows': None}
    if a.office:
        rows = [r for r in S.teams(fy) if r['award_id'] or r['active']]
        rep = S.reports_of(rows)
        unread = {c['team_id']: c['unread'] for c in _channels(fy) if c['channel'] == 'team'} if a.staff else {}
        run = [r for r in rows if r['running']]
        ctx.update(years=S.fiscal_years(), rows=rows, tot=S.totals(rows), rep=rep, unread=unread,
                   rep_n=None if rep is None else sum(1 for r in run if rep[r['id']]['this_month']), run_n=len(run),
                   month=S.now_jst().month, is_now=fy == S.current_fy(), brief=S.latest_brief(fy),
                   waiting=S.claims("c.status = 'submitted' AND c.fiscal_year = %s", (fy,)) if a.staff else [],
                   recent=_recent_posts(fy) if a.staff else [])
    if a.member and not a.staff:
        mine = [t for t in S.teams(ids=list(a.teams)) if t['fiscal_year'] == fy]
        if not a.office:
            ctx['years'] = sorted({t['fiscal_year'] for t in S.teams(ids=list(a.teams))}, reverse=True)
        rep = S.reports_of(mine) or {}
        for t in mine:
            t['claims'] = S.claims('c.team_id = %s', (t['id'],))[:8]
            t['rep'] = rep.get(t['id'])
            t['my_role'] = a.teams[t['id']]
        ctx.update(mine=mine, recent=_recent_posts(fy))
    return render_template('stl_management/index.html', **ctx)


def _recent_posts(fy, n=6):
    chs = _channels(fy)
    rows = []
    for c in chs:
        rows += [dict(r, ch=c) for r in
                 S.q("SELECT id, parent_id, author_name, kind, body_md, created_at FROM stl_mgmt_posts WHERE fiscal_year = %s "
                     "AND channel = %s AND team_id = %s AND deleted_at IS NULL ORDER BY id DESC LIMIT %s",
                     (fy, c['channel'], c['team_id'], n))]
    rows.sort(key=lambda r: -r['id'])
    return [dict(r, head=_head(r['body_md'], 60), at=S.s_dt(r['created_at'])) for r in rows[:n]]


# ── 団体台帳 ──────────────────────────────────

@bp.route('/teams')
@login_required
def teams():
    _need(g.stlm.office)
    fy = _fy_arg()
    rows = S.teams(fy)
    edit = S.parse_int(request.args.get('edit')) if g.stlm.staff else None
    return render_template('stl_management/teams.html', tab='teams', fy=fy, years=S.fiscal_years(), rows=rows,
                           tot=S.totals(rows), edit=edit, statuses=S.AWARD_STATUS)


@bp.route('/teams/<int:tid>')
@login_required
def team_page(tid):
    t = S.team(tid)
    if not t:
        return _deny('団体がありません', 404)
    _need(_sees_team(tid))
    detail = _sees_claims(tid)
    members = S.q("SELECT m.role, u.full_name, u.email FROM stl_team_member m LEFT JOIN users u ON u.id = m.user_id "
                  "WHERE m.team_id = %s ORDER BY m.role, u.full_name", (tid,)) if detail else []
    reps = []
    try:
        reps = [] if not detail else S.q("SELECT id, title, status, submitted_at, received_at FROM stl_report WHERE team_id = %s "
                   "AND status = 'submitted' ORDER BY submitted_at DESC LIMIT 12", (tid,))
    except mysql.connector.Error as e:
        logging.warning('stl_management team reports: %s', e)
    return render_template('stl_management/team.html', tab='teams' if g.stlm.office else 'home', t=t, detail=detail,
                           members=members, reports=[dict(r, at=S.s_date(r['submitted_at'])) for r in reps],
                           claims=S.claims('c.team_id = %s', (tid,)) if detail else [], can_edit=_edits_team(tid))


@bp.route('/teams/<int:tid>/save', methods=['POST'])
@login_required
def team_save(tid):
    _need(g.stlm.staff)
    f, t = request.form, S.team(tid)
    if not t:
        abort(404)
    back = redirect(url_for('.teams', fy=t['fiscal_year'], edit=tid) + f'#t{tid}')
    applied, ok1 = S.parse_yen(f.get('applied_yen'))
    granted, ok2 = S.parse_yen(f.get('granted_yen'))
    no_raw = S.nfkc(f.get('team_no'))
    no = S.parse_int(no_raw) if no_raw else None
    if not ok1 or not ok2:
        flash('金額は 0 以上の整数で入れてください', 'error')
        return back
    if no_raw and (no is None or not 1 <= no <= 999):
        flash('No は 1〜999 の整数で入れてください', 'error')
        return back
    if no and S.q("SELECT a.id FROM stl_mgmt_awards a JOIN stl_team t ON t.id = a.team_id WHERE t.fiscal_year = %s "
                  "AND a.team_no = %s AND a.team_id <> %s", (t['fiscal_year'], no, tid), one=True):
        flash(f'No {no} は，この年度のほかの団体が使っています（請求番号に使うので重ねられません）', 'error')
        return back
    st = f.get('status') if f.get('status') in S.AWARD_STATUS else 'active'
    now = S.now_jst()
    S.x("INSERT INTO stl_mgmt_awards (team_id, team_no, entry_kind, project, applied_yen, granted_yen, status, note, priority, "
        "updated_by, created_at, updated_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE "
        "team_no=VALUES(team_no), entry_kind=VALUES(entry_kind), project=VALUES(project), applied_yen=VALUES(applied_yen), "
        "granted_yen=VALUES(granted_yen), status=VALUES(status), note=VALUES(note), priority=VALUES(priority), "
        "updated_by=VALUES(updated_by), updated_at=VALUES(updated_at)",
        (tid, no, S.nfkc(f.get('entry_kind'))[:32], (f.get('project') or '').strip()[:500], applied, granted, st,
         (f.get('note') or '').strip()[:5000] or None, S.parse_priority(f.get('priority')), g.stlm.uid, now, now))
    flash(f'「{t["name"]}」を保存しました', 'ok')
    if granted is not None and t['approved'] > granted:
        flash(f'採択額（{granted:,} 円）が，すでに確定した額（{t["approved"]:,} 円）より小さくなっています', 'error')
    return redirect(url_for('.teams', fy=t['fiscal_year']) + f'#t{tid}')


# ── 経費（請求） ──────────────────────────────

@bp.route('/claims')
@login_required
def claims():
    a = g.stlm
    _need(a.staff or a.member)
    fy = _fy_arg()
    scope = S.teams(fy) if a.staff else [t for t in S.teams(ids=list(a.teams)) if t['fiscal_year'] == fy]
    tid, st = S.parse_int(request.args.get('team')), request.args.get('status') or ''
    ids = [t['id'] for t in scope if not tid or t['id'] == tid]
    rows = S.claims(f"c.team_id IN ({S.ph(ids)})", ids) if ids else []
    counts = {k: sum(1 for r in rows if r['status'] == k) for k in S.CLAIM_STATUS}
    if st in S.CLAIM_STATUS:
        rows = [r for r in rows if r['status'] == st]
    return render_template('stl_management/claims.html', tab='claims', fy=fy, years=S.fiscal_years(), rows=rows, scope=scope,
                           team_id=tid, status=st, statuses=S.CLAIM_STATUS, counts=counts,
                           sum_yen=sum(r['total'] for r in rows if r['status'] != 'cancelled'),
                           items=S.items_of([r['id'] for r in rows]) if request.args.get('detail') else None,
                           targets=[t for t in scope if t['can_claim'] and _edits_team(t['id'])], guide=_guide())


def _guide():
    return _md(S.get_setting('claim_guide', S.DEFAULT_GUIDE))


@bp.route('/claims/guide', methods=['POST'])
@login_required
def claim_guide_save():
    _need(g.stlm.staff)
    S.set_setting('claim_guide', (request.form.get('body') or '').strip()[:20000], g.stlm.uid)
    flash('入力の案内を保存しました', 'ok')
    return redirect(url_for('.cards'))


def _claim_or_stop(cid):
    c = S.claim(cid)
    if not c:
        abort(Response(render_template('stl_management/deny.html', msg='請求がありません'), 404))
    _need(_sees_claims(c['team_id']), 'この請求を見る権限がありません')
    return c


def _editable(c):
    """明細を直せるか．団体の editor は下書きと差し戻しのとき．事務局は確認待ちのときも直せる（履歴に残る）"""
    return _edits_team(c['team_id']) and c['status'] in (('draft', 'returned', 'submitted') if g.stlm.staff
                                                         else ('draft', 'returned'))


def _files(kind, oid):
    return S.q("SELECT id, name, mime, size_bytes FROM stl_mgmt_files WHERE owner_kind = %s AND owner_id = %s ORDER BY id",
               (kind, oid))


@bp.route('/claims/new')
@login_required
def claim_new():
    tid = S.parse_int(request.args.get('team'))
    t = S.team(tid or 0)
    if not t:
        return _deny('団体がありません', 404)
    _need(_edits_team(tid))
    if not t['can_claim']:
        return _deny('この団体は，いま請求を受け付けていません（団体台帳の状態が「活動中」で，採択額が入っていると入力できます）', 409)
    return _claim_form(t, None, [{}] * 3)


@bp.route('/claims/<int:cid>/edit')
@login_required
def claim_edit(cid):
    c = _claim_or_stop(cid)
    if not _editable(c):
        return _deny('この請求は，いま直せません（確認待ちのものは「取り下げる」と直せます．確定したものは事務局に頼んでください）', 409)
    return _claim_form(S.team(c['team_id']), c, S.items_of([cid])[cid] or [{}] * 3)


def _claim_form(t, c, items, title=None, note=None, code=200):
    used = [r['label'] for r in S.q("SELECT i.label, COUNT(*) AS n FROM stl_mgmt_claim_items i JOIN stl_mgmt_claims c "
                                    "ON c.id = i.claim_id WHERE c.team_id = %s AND i.label <> '' GROUP BY i.label "
                                    "ORDER BY n DESC LIMIT 20", (t['id'],))]
    base = ['消耗品費', '印刷費', '旅費（交通費）', 'レンタカー代', '保険料', '施設利用料', '備品', '通信費', '郵送費']
    # この請求が確認待ちなら，その分は「ほかの確認待ち」から除いて残額を見せる
    own = c['total'] if c and c['status'] == 'submitted' else 0
    return render_template('stl_management/claim_form.html', tab='claims', t=t, c=c, items=items, guide=_guide(),
                           title=title if title is not None else ((c or {}).get('title') or ''),
                           note=note if note is not None else ((c or {}).get('note') or ''),
                           labels=used + [b for b in base if b not in used], files=_files('claim', c['id']) if c else [],
                           room=(t['remain_after'] or 0) + own, max_lines=MAX_LINES), code


def _read_items(f, fy):
    """明細の行を読む．(DB に入れる行, 画面に戻す行, エラー)．全部空の行は捨てる"""
    rows, back, errs = [], [], []
    today = S.now_jst().date()
    cols = [f.getlist(k)[:MAX_LINES] for k in ('spent_on', 'label', 'amount', 'item_note')]
    n = len(cols[1])
    cols = [c + [''] * (n - len(c)) for c in cols]
    for d, lb, am, nt in zip(*cols):
        d, lb, am, nt = d.strip(), lb.strip()[:500], am.strip(), nt.strip()[:500]
        if not (d or lb or am or nt):
            continue
        k = len(rows) + 1
        day, (yen, ok) = S.parse_date(d), S.parse_yen(am)
        if d and not day:
            errs.append(f'{k} 行目：日付「{d}」を読めません')
        if day and S.fy_of(day) != fy:
            errs.append(f'{k} 行目：{day} は {fy} 年度の外です')
        elif day and day > today:
            errs.append(f'{k} 行目：{day} はまだ来ていない日です')
        if not ok:
            errs.append(f'{k} 行目：金額「{am}」は 0 以上の整数で入れてください')
        rows.append({'spent_on': day, 'label': lb, 'amount_yen': yen, 'note': nt or None})
        back.append({'spent_on': d, 'label': lb, 'amount_yen': am, 'note': nt})
    return rows, back, errs


def _missing(rows):
    """提出に足りないもの"""
    if not rows:
        return ['明細が1行もありません']
    out = []
    for k, r in enumerate(rows, 1):
        lack = [w for w, bad in (('日付', not r['spent_on']), ('内訳', not r['label']), ('金額', not r['amount_yen'])) if bad]
        if lack:
            out.append(f'{k} 行目：{"・".join(lack)}を入れてください')
    return out


@bp.route('/claims/save', methods=['POST'])
@login_required
def claim_save():
    """下書きの保存と提出（do=submit）．画面で開いた版（version）と違えば書き込まない"""
    a, f = g.stlm, request.form
    cid = S.parse_int(f.get('id'))
    c = _claim_or_stop(cid) if cid else None
    t = S.team(c['team_id'] if c else (S.parse_int(f.get('team')) or 0))
    if not t:
        abort(404)
    _need(_edits_team(t['id']))
    if c is None and not t['can_claim']:
        return _deny('この団体は，いま請求を受け付けていません', 409)
    rows, back, errs = _read_items(f, t['fiscal_year'])
    title, note = (f.get('title') or '').strip()[:200], (f.get('note') or '').strip()[:5000]
    submit = f.get('do') == 'submit'
    if submit and not t['can_claim']:
        errs.append('この団体は，いま請求を受け付けていません')
    if (submit or (c and c['status'] == 'submitted')) and not errs:
        errs = _missing(rows)
    ups, ferr = _read_uploads(RECEIPT_EXT)
    errs += ferr
    drop = [i for i in (S.parse_int(v) for v in f.getlist('drop_file')) if i]
    if c and (not _editable(c) or S.parse_int(f.get('version')) != c['version']):
        errs = ['あなたが開いたあとで，この請求の状態か明細が変わりました．上書きはしていません．'
                '下の入力を写してから，請求を開き直してください']
    if errs:
        for e in errs[:8]:
            flash(e, 'error')
        if ups or any(x_.filename for x_ in request.files.getlist('files')):
            flash('選んだファイルは，もう一度選び直してください', 'error')
        return _claim_form(t, dict(c, version=S.parse_int(f.get('version')) or 0) if c else None,
                           (back or []) + [{}], title, note, 422)
    now, name, saved = S.now_jst(), _my_name(), []
    status = 'submitted' if submit else (c['status'] if c else 'draft')
    try:
        with S.tx() as cur:
            if submit:                                       # 先に採択の行を鍵にする（同時の提出でも番号が重ならない）
                cur.execute("SELECT id FROM stl_mgmt_awards WHERE team_id = %s FOR UPDATE", (t['id'],))
                cur.fetchall()
            if c:
                # 版と状態が開いたときのままの場合だけ書く（同時の操作は後の人を断る）
                cur.execute("UPDATE stl_mgmt_claims SET title=%s, note=%s, status=%s, version=version+1, updated_at=%s "
                            "WHERE id=%s AND version=%s AND status=%s",
                            (title or None, note or None, status, now, c['id'], c['version'], c['status']))
                if cur.rowcount != 1:
                    raise _Conflict
                cid = c['id']
            else:
                cur.execute("INSERT INTO stl_mgmt_claims (team_id, fiscal_year, title, note, status, source, created_by, "
                            "created_at, updated_at) VALUES (%s,%s,%s,%s,%s,'app',%s,%s,%s)",
                            (t['id'], t['fiscal_year'], title or None, note or None, status, a.uid, now, now))
                cid = cur.lastrowid
            ver = c['version'] + 1 if c else 1
            cur.execute("DELETE FROM stl_mgmt_claim_items WHERE claim_id = %s", (cid,))
            for n, r in enumerate(rows, 1):
                cur.execute("INSERT INTO stl_mgmt_claim_items (claim_id, line_no, spent_on, label, amount_yen, note) "
                            "VALUES (%s,%s,%s,%s,%s,%s)", (cid, n, r['spent_on'], r['label'], r['amount_yen'], r['note']))
            gone = _drop_files(cur, 'claim', cid, drop)
            saved = _save_uploads(cur, 'claim', cid, ups)
            if c and c['status'] == 'submitted':             # 事務局が確認待ちのまま直した
                total = S.log_claim(cur, cid, ver, 'staff_edit', a.uid, name)
                _system_post(cur, t, cid, name, f'請求 {c["claim_no"]} の明細を事務局が直しました（合計 {total:,} 円）．')
            elif submit:
                no = S.give_number(cur, dict(c or {}, id=cid, team_id=t['id'], fiscal_year=t['fiscal_year'],
                                             seq=(c or {}).get('seq'), claim_no=(c or {}).get('claim_no')), t['team_no'])
                cur.execute("UPDATE stl_mgmt_claims SET submitted_at=%s, submitted_by=%s, decided_at=NULL, decided_by=NULL, "
                            "decide_note=NULL WHERE id=%s", (now, a.uid, cid))
                total = S.log_claim(cur, cid, ver, 'submit', a.uid, name)
                _system_post(cur, t, cid, name, f'請求 {no}（{total:,} 円）を提出しました．' + (f'\n\n> {title}' if title else ''))
    except _Conflict:
        _unlink(saved)
        flash('ほかの人が先にこの請求を動かしました．あなたの入力は保存していません', 'error')
        return _claim_form(t, dict(c, version=0), back + [{}], title, note, 409)
    except Exception:
        _unlink(saved)
        raise
    _unlink(gone)
    if submit:
        flash('提出しました．事務局が確かめると「確定」になります', 'ok')
        n_files = len(_files('claim', cid))
        if not n_files:
            flash('領収書の写しが付いていません．付け忘れのときは，いったん取り下げて付けてください', 'error')
    else:
        flash('保存しました' + ('' if status == 'submitted' else '（まだ提出していません）'), 'ok')
    return redirect(url_for('.claim_page', cid=cid))


class _Conflict(Exception):
    pass


@bp.route('/claims/<int:cid>')
@login_required
def claim_page(cid):
    c = _claim_or_stop(cid)
    t = S.team(c['team_id'])
    after = None if t['granted_yen'] is None else \
        t['granted_yen'] - t['approved'] - (0 if c['status'] == 'approved' else c['total'])
    logs = S.q("SELECT * FROM stl_mgmt_claim_log WHERE claim_id = %s ORDER BY id", (cid,))
    for r in logs:
        r['label'], r['at'] = S.LOG_ACTIONS.get(r['action'], r['action']), S.s_dt(r['created_at'])
        r['items'] = json.loads(r['snapshot'] or '[]')
    return render_template('stl_management/claim.html', tab='claims', c=c, t=t, items=S.items_of([cid])[cid], logs=logs,
                           files=_files('claim', cid), after=after, over=after is not None and after < 0,
                           can_edit=_editable(c), mine=_edits_team(c['team_id']))


@bp.route('/claims/<int:cid>/act', methods=['POST'])
@login_required
def claim_act(cid):
    """状態を進める・戻す．画面で見ていた版（version）と違えば受け付けない"""
    a, f, c = g.stlm, request.form, _claim_or_stop(cid)
    act, note = f.get('act'), (f.get('note') or '').strip()[:5000]
    #  操作: (いまの状態, 次の状態, 事務局だけか, 理由が要るか)
    rule = {'withdraw': (('submitted',), 'draft', False, False), 'cancel': (('draft', 'returned'), 'cancelled', False, False),
            'approve': (('submitted',), 'approved', True, False), 'return': (('submitted',), 'returned', True, True),
            'reopen': (('approved',), 'submitted', True, True)}.get(act)
    if not rule:
        abort(400)
    now_ok, to, staff_only, need_note = rule
    _need(a.staff if staff_only else _edits_team(c['team_id']))
    back = redirect(url_for('.claim_page', cid=cid))
    if act == 'cancel' and not c['seq']:
        flash('まだ提出していない下書きは「削除」してください', 'error')
        return back
    if c['status'] not in now_ok or S.parse_int(f.get('version')) != c['version']:
        flash('あなたが開いたあとで，この請求が変わりました．いまの内容を確かめてから，もう一度操作してください', 'error')
        return back
    if need_note and not note:
        flash('理由を書いてください（団体に伝わります）', 'error')
        return back
    t, now, name = S.team(c['team_id']), S.now_jst(), _my_name()
    with S.tx() as cur:
        # 同じ団体の確定が重なっても採択額の確認がすり抜けないよう，採択の行を鍵にする
        cur.execute("SELECT granted_yen FROM stl_mgmt_awards WHERE team_id = %s FOR UPDATE", (c['team_id'],))
        aw = cur.fetchone()
        if act == 'approve' and not f.get('over_ok'):
            cur.execute("SELECT COALESCE(SUM(i.amount_yen),0) AS y FROM stl_mgmt_claims k JOIN stl_mgmt_claim_items i "
                        "ON i.claim_id = k.id WHERE k.team_id = %s AND (k.status = 'approved' OR k.id = %s)", (c['team_id'], cid))
            y, gr = int(cur.fetchone()['y']), (aw or {}).get('granted_yen') or 0
            if y > gr:
                flash(f'確定すると採択額を {y - gr:,} 円超えます．承知の上で確定するときは，チェックを入れてください', 'error')
                return back
        if act in ('approve', 'return'):
            dec = (now, a.uid, note or None)
        elif act in ('reopen', 'withdraw'):
            dec = (None, None, None)
        else:
            dec = (c['decided_at'], c['decided_by'], c['decide_note'])
        cur.execute("UPDATE stl_mgmt_claims SET status=%s, version=version+1, updated_at=%s, decided_at=%s, decided_by=%s, "
                    "decide_note=%s WHERE id=%s AND version=%s AND status=%s",
                    (to, now, *dec, cid, c['version'], c['status']))
        if cur.rowcount != 1:
            flash('ほかの人が先に操作しました．いまの内容を確かめてください', 'error')
            return back
        total = S.log_claim(cur, cid, c['version'] + 1, act, a.uid, name, note)
        msg = {'withdraw': 'を取り下げました（直してから出し直します）．', 'cancel': 'を取りやめました．',
               'approve': f'（{total:,} 円）を確定しました．', 'return': 'を差し戻しました．直して出し直してください．',
               'reopen': 'の確定を取り消し，確認待ちに戻しました．'}[act]
        _system_post(cur, t, cid, name, f'請求 {c["claim_no"]}{msg}' + ('\n\n' + _quote(note) if note else ''))
    flash(f'請求 {c["claim_no"]}：{S.LOG_ACTIONS[act]}を記録しました', 'ok')
    return back


def _quote(s):
    return '\n'.join('> ' + ln for ln in s.splitlines())


@bp.route('/claims/<int:cid>/delete', methods=['POST'])
@login_required
def claim_delete(cid):
    """一度も提出していない下書きだけを消す（提出したものは番号と履歴を残すため「取りやめ」）"""
    c = _claim_or_stop(cid)
    _need(_edits_team(c['team_id']))
    with S.tx() as cur:
        cur.execute("DELETE FROM stl_mgmt_claims WHERE id = %s AND status = 'draft' AND seq IS NULL", (cid,))
        if cur.rowcount != 1:
            flash('提出したことのある請求は消せません．「取りやめ」を使ってください', 'error')
            return redirect(url_for('.claim_page', cid=cid))
        cur.execute("DELETE FROM stl_mgmt_claim_items WHERE claim_id = %s", (cid,))
        gone = _drop_files(cur, 'claim', cid)
    _unlink(gone)
    flash('下書きを削除しました', 'ok')
    return redirect(url_for('.claims', fy=c['fiscal_year']))


# ── 台帳（Excel）の取り込み・書き出し ─────────────

@bp.route('/ledger/export')
@login_required
def ledger_export():
    _need(g.stlm.staff)
    fy = _fy_arg()
    return send_file(io.BytesIO(L.export(fy)), as_attachment=True, download_name=f'STL助成金{fy}台帳.xlsx',
                     mimetype=_OFFICE + 'spreadsheetml.sheet')


@bp.route('/ledger/import', methods=['GET', 'POST'])
@login_required
def ledger_import():
    """読み取って点検の画面を出す（ここでは何も書き込まない）"""
    _need(g.stlm.staff)
    if request.method == 'GET':
        return render_template('stl_management/ledger_import.html', tab='claims', plan=None)
    fs = request.files.get('file')
    data = fs.read(MAX_FILE + 1) if fs else b''
    try:
        if not data or len(data) > MAX_FILE:
            raise L.LedgerError('Excel ファイル（.xlsx，20MB まで）を選んでください')
        doc = L.parse(data)
        plan, have = L.plan(doc)
    except L.LedgerError as e:
        flash(str(e), 'error')
        return redirect(url_for('.ledger_import'))
    return render_template('stl_management/ledger_import.html', tab='claims', plan=plan, have=have, fy=doc['fy'],
                           doc=json.dumps(doc, ensure_ascii=False), fname=fs.filename)


@bp.route('/ledger/apply', methods=['POST'])
@login_required
def ledger_apply():
    _need(g.stlm.staff)
    try:
        try:
            raw = json.loads(request.form.get('doc') or '')
        except ValueError:
            raw = {}
        doc = L.check(raw)
        choice = {}
        for t in doc['teams']:
            v = request.form.get(f'team_{t["no"]}') or 'skip'
            choice[t['no']] = v if v in ('skip', 'new') else (S.parse_int(v) or 'skip')
        st = L.apply(doc, choice, g.stlm.uid, _my_name())
    except L.LedgerError as e:
        flash(f'取り込めませんでした（何も変えていません）：{e}', 'error')
        return redirect(url_for('.ledger_import'))
    except mysql.connector.Error as e:
        logging.error('stl_management ledger apply: %s', e)
        flash(f'取り込めませんでした（何も変えていません）：{e}', 'error')
        return redirect(url_for('.ledger_import'))
    flash(f'{st["teams"]} 団体を取り込みました（請求：新しく {st["new"]} 件，直した {st["changed"]} 件，変わらず {st["same"]} 件'
          + (f'．えすてぃマネに団体を {st["created"]} 件登録' if st['created'] else '') + '）', 'ok')
    return redirect(url_for('.teams', fy=doc['fy']))


# ── 添付 ──────────────────────────────────────

def _read_uploads(exts):
    """選ばれたファイルを読んで確かめる．([(名前, 拡張子, データ)], エラー)"""
    out, errs = [], []
    fs = [x_ for x_ in request.files.getlist('files') if x_ and x_.filename]
    if len(fs) > MAX_FILES:
        return [], [f'一度に付けられるのは {MAX_FILES} 個までです']
    for x_ in fs:
        name = re.sub(r'[\x00-\x1f/\\]', '_', x_.filename)[-200:]
        ext = name.rsplit('.', 1)[-1].lower() if '.' in name else ''
        if ext not in exts:
            errs.append(f'「{name}」は付けられない形式です（{"・".join(e for e in exts if e != "jpeg")}）')
            continue
        data = x_.read(MAX_FILE + 1)
        if len(data) > MAX_FILE:
            errs.append(f'「{name}」が大きすぎます（1つ 20MB まで）')
        elif not data.startswith(FILE_TYPES[ext][1]):
            errs.append(f'「{name}」の中身が拡張子と合っていません')
        else:
            out.append((name, ext, data))
    return ([] if errs else out), errs


def _save_uploads(cur, kind, oid, ups):
    saved = []
    try:
        for name, ext, data in ups:
            os.makedirs(FILES_DIR, exist_ok=True)
            stored = f'{uuid.uuid4().hex}.{ext}'
            saved.append(stored)
            with open(os.path.join(FILES_DIR, stored), 'wb') as fp:
                fp.write(data)
            cur.execute("INSERT INTO stl_mgmt_files (owner_kind, owner_id, name, stored_name, mime, size_bytes, uploaded_by, "
                        "created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                        (kind, oid, name, stored, FILE_TYPES[ext][0], len(data), g.stlm.uid, S.now_jst()))
    except Exception:
        _unlink(saved)
        raise
    return saved


def _drop_files(cur, kind, oid, ids=None):
    """添付の行を消し，実体の名前を返す（実体は取引が確定してから _unlink で消す）．ids=None なら全部"""
    if ids is not None and not ids:
        return []
    cur.execute("SELECT id, stored_name FROM stl_mgmt_files WHERE owner_kind = %s AND owner_id = %s", (kind, oid))
    hit = [r for r in cur.fetchall() if ids is None or r['id'] in ids]
    if hit:
        cur.execute(f"DELETE FROM stl_mgmt_files WHERE id IN ({S.ph(hit)})", tuple(r['id'] for r in hit))
    return [r['stored_name'] for r in hit]


def _unlink(names):
    for n in names:
        try:
            os.remove(os.path.join(FILES_DIR, os.path.basename(n)))
        except OSError as e:
            logging.warning('stl_management unlink %s: %s', n, e)


@bp.route('/file/<int:fid>')
@login_required
def file(fid):
    r = S.q("SELECT * FROM stl_mgmt_files WHERE id = %s", (fid,), one=True)
    if not r:
        return _deny('ファイルがありません', 404)
    if r['owner_kind'] == 'claim':
        c = S.q("SELECT team_id FROM stl_mgmt_claims WHERE id = %s", (r['owner_id'],), one=True)
        _need(c and _sees_claims(c['team_id']))
    else:
        p = S.q("SELECT * FROM stl_mgmt_posts WHERE id = %s AND deleted_at IS NULL", (r['owner_id'],), one=True)
        _need(p and _sees_channel(p['fiscal_year'], p['channel'], p['team_id']))
    path = os.path.join(FILES_DIR, os.path.basename(r['stored_name']))
    if not os.path.isfile(path):
        return _deny('ファイルの実体が見つかりません', 404)
    inline = r['mime'].startswith('image/') or r['mime'] == 'application/pdf'
    resp = send_file(path, mimetype=r['mime'], as_attachment=not inline, download_name=r['name'])
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    resp.headers['Cache-Control'] = 'private, no-store'
    return resp


# ── 連絡 ──────────────────────────────────────
#   チャンネルは年度ごとに自動でできる：全体連絡（その年度の団体の人と事務局），団体ごと（その団体の人と事務局），事務局内

def _my_team_rows(fy):
    a = g.stlm
    if a.staff:
        return [t for t in S.teams(fy) if t['active']]
    return [t for t in S.teams(ids=list(a.teams)) if t['fiscal_year'] == fy]


def _channels(fy):
    a = g.stlm
    ts = _my_team_rows(fy) if (a.staff or a.member) else []
    chs = []
    if a.staff or ts:
        chs.append({'channel': 'all', 'team_id': 0, 'name': '全体連絡'})
    if a.staff:
        chs.append({'channel': 'staff', 'team_id': 0, 'name': '事務局内'})
    chs += [{'channel': 'team', 'team_id': t['id'], 'name': t['name']} for t in ts]
    read = {(r['channel'], r['team_id']): r['last_post_id'] for r in
            S.q("SELECT channel, team_id, last_post_id FROM stl_mgmt_reads WHERE user_id = %s AND fiscal_year = %s", (a.uid, fy))}
    new = {}
    for r in S.q("SELECT p.channel, p.team_id, COUNT(*) AS n FROM stl_mgmt_posts p LEFT JOIN stl_mgmt_reads r ON r.user_id = %s "
                 "AND r.fiscal_year = p.fiscal_year AND r.channel = p.channel AND r.team_id = p.team_id "
                 "WHERE p.fiscal_year = %s AND p.deleted_at IS NULL AND p.id > COALESCE(r.last_post_id, 0) "
                 "AND (p.user_id IS NULL OR p.user_id <> %s) GROUP BY p.channel, p.team_id", (a.uid, fy, a.uid)):
        new[(r['channel'], r['team_id'])] = r['n']
    for c in chs:
        k = (c['channel'], c['team_id'])
        c.update(key=c['channel'] + (f'-{c["team_id"]}' if c['team_id'] else ''), last_read=read.get(k, 0), unread=new.get(k, 0))
    return chs


def _sees_channel(fy, channel, team_id):
    a = g.stlm
    if a.staff:
        return True
    if channel == 'team':
        return team_id in a.teams
    return channel == 'all' and any(t['fiscal_year'] == fy for t in S.teams(ids=list(a.teams)))


def _system_post(cur, t, cid, name, body):
    """請求の動きを，その団体のチャンネルに自動で書く（動かした本人には未読にならない）"""
    cur.execute("SELECT MIN(id) AS id FROM stl_mgmt_posts WHERE claim_id = %s AND kind = 'system' AND parent_id IS NULL "
                "AND deleted_at IS NULL", (cid,))
    root = cur.fetchone()['id']                      # 1つの請求の動きは1つの記事にまとめ，2回目からは返信として連ねる
    cur.execute("INSERT INTO stl_mgmt_posts (fiscal_year, channel, team_id, parent_id, kind, claim_id, user_id, author_name, "
                "body_md, created_at) VALUES (%s,'team',%s,%s,'system',%s,%s,%s,%s,%s)",
                (t['fiscal_year'], t['id'], root, cid, g.stlm.uid, name, body, S.now_jst()))


def _head(md, n=80):
    t = re.sub(r'<[^>]+>|[*`]', '', md or '')
    t = re.sub(r'!?\[([^\]]*)\]\([^)]*\)', r'\1', t)
    t = next((ln.strip().lstrip('#>- ').strip() for ln in t.splitlines() if ln.strip().strip('#>- ')), '')
    return t[:n] + ('…' if len(t) > n else '')


def _rest(md, n=90):
    """一覧の2行目：最初の行を除いた続き"""
    ls = [ln.strip().lstrip('#>- ').strip() for ln in (md or '').splitlines()]
    t = re.sub(r'<[^>]+>|[*`]', '', ' '.join([ln for ln in ls if ln][1:]))
    return t[:n] + ('…' if len(t) > n else '')


@bp.route('/messages')
@login_required
def messages():
    a = g.stlm
    _need(a.staff or a.member)
    fy = _fy_arg()
    chs = _channels(fy)
    key = request.args.get('ch') or ''
    ch = next((c for c in chs if c['key'] == key), None)
    if key and not ch:
        return _deny('このチャンネルを見る権限がないか，チャンネルがありません')
    ctx = dict(tab='messages', fy=fy, years=S.fiscal_years() if a.staff else
               sorted({t['fiscal_year'] for t in S.teams(ids=list(a.teams))}, reverse=True),
               chs=chs, ch=ch, posts=[], thread=None, word='', page=0, more=False)
    if not ch:
        return render_template('stl_management/messages.html', **ctx)
    word, page = (request.args.get('q') or '').strip()[:100], max(0, min(S.parse_int(request.args.get('page')) or 0, 9999))
    pid = S.parse_int(request.args.get('p'))
    where = "p.fiscal_year = %s AND p.channel = %s AND p.team_id = %s AND p.parent_id IS NULL AND p.deleted_at IS NULL"
    args = [fy, ch['channel'], ch['team_id']]
    if word:
        w = '%' + re.sub(r'([\\%_])', r'\\\1', word) + '%'
        where += " AND (p.body_md LIKE %s OR p.author_name LIKE %s OR EXISTS (SELECT 1 FROM stl_mgmt_posts r " \
                 "WHERE r.parent_id = p.id AND r.deleted_at IS NULL AND r.body_md LIKE %s))"
        args += [w, w, w]
    rows = S.q("SELECT p.*, (SELECT COUNT(*) FROM stl_mgmt_posts r WHERE r.parent_id = p.id AND r.deleted_at IS NULL) AS n_rep, "
               "GREATEST(p.id, COALESCE((SELECT MAX(r.id) FROM stl_mgmt_posts r WHERE r.parent_id = p.id "
               "AND r.deleted_at IS NULL), 0)) AS last_id, "
               "(SELECT COUNT(*) FROM stl_mgmt_posts n WHERE (n.id = p.id OR n.parent_id = p.id) AND n.deleted_at IS NULL "
               "AND n.id > %s AND (n.user_id IS NULL OR n.user_id <> %s)) AS n_new "
               f"FROM stl_mgmt_posts p WHERE {where} ORDER BY last_id DESC LIMIT %s OFFSET %s",
               (ch['last_read'], a.uid, *args, PAGE + 1, page * PAGE))
    ctx.update(word=word, page=page, more=len(rows) > PAGE,
               posts=[dict(r, head=_head(r['body_md']) or '（本文なし）', sum=_rest(r['body_md']), at=S.s_dt(r['created_at']))
                      for r in rows[:PAGE]])
    if pid:
        th = S.q("SELECT * FROM stl_mgmt_posts WHERE (id = %s OR parent_id = %s) AND fiscal_year = %s AND channel = %s "
                 "AND team_id = %s AND deleted_at IS NULL ORDER BY parent_id IS NOT NULL, id",
                 (pid, pid, fy, ch['channel'], ch['team_id']))
        if th and th[0]['id'] == pid and th[0]['parent_id'] is None:
            ctx['thread'] = _dress(th)
        else:
            flash('この記事はもうありません', 'error')
    # 開いたらこのチャンネルは既読にする（確認ビューでは付けない）
    if not a.view and ch['unread']:
        S.x("INSERT INTO stl_mgmt_reads (user_id, fiscal_year, channel, team_id, last_post_id, read_at) "
            "SELECT %s, %s, %s, %s, COALESCE(MAX(id),0), %s FROM stl_mgmt_posts WHERE fiscal_year = %s AND channel = %s "
            "AND team_id = %s ON DUPLICATE KEY UPDATE last_post_id = VALUES(last_post_id), read_at = VALUES(read_at)",
            (a.uid, fy, ch['channel'], ch['team_id'], S.now_jst(), fy, ch['channel'], ch['team_id']))
    return render_template('stl_management/messages.html', **ctx)


def _dress(rows):
    ids = [r['id'] for r in rows]
    fl, rx = {}, {}
    for f in S.q(f"SELECT * FROM stl_mgmt_files WHERE owner_kind = 'post' AND owner_id IN ({S.ph(ids)}) ORDER BY id", tuple(ids)):
        fl.setdefault(f['owner_id'], []).append(f)
    for r in S.q(f"SELECT * FROM stl_mgmt_reactions WHERE post_id IN ({S.ph(ids)}) ORDER BY id", tuple(ids)):
        d = rx.setdefault(r['post_id'], {}).setdefault(r['rx'], {'names': [], 'mine': False})
        d['names'].append(r['reactor_name'])
        d['mine'] |= r['user_id'] == g.stlm.uid
    return [dict(r, html=_md(r['body_md']), files=fl.get(r['id'], []), rx=rx.get(r['id'], {}), at=S.s_dt(r['created_at']),
                 can_edit=r['kind'] == 'user' and (r['user_id'] == g.stlm.uid or g.stlm.role == 'admin')) for r in rows]


def _post_or_stop(pid):
    p = S.q("SELECT * FROM stl_mgmt_posts WHERE id = %s AND deleted_at IS NULL", (pid or 0,), one=True)
    if not p:
        abort(Response(render_template('stl_management/deny.html', msg='記事がありません'), 404))
    _need(_sees_channel(p['fiscal_year'], p['channel'], p['team_id']))
    return p


def _ch_key(p):
    return p['channel'] + (f'-{p["team_id"]}' if p['team_id'] else '')


def _to_post(p):
    root = p['parent_id'] or p['id']
    return redirect(url_for('.messages', fy=p['fiscal_year'], ch=_ch_key(p), p=root) + f'#m{p["id"]}')


@bp.route('/messages/write')
@login_required
def message_write():
    """新しい記事（ch=）と編集（post=）の画面．返信は記事の下の欄で書く"""
    a, pid = g.stlm, S.parse_int(request.args.get('post'))
    _need(a.staff or a.member)
    if pid:
        p = _post_or_stop(pid)
        _need(p['kind'] == 'user' and (p['user_id'] == a.uid or a.role == 'admin'), '直せるのは書いた本人と管理者です')
        fy, key = p['fiscal_year'], _ch_key(p)
    else:
        p, fy, key = None, _fy_arg(), request.args.get('ch') or ''
    ch = next((c for c in _channels(fy) if c['key'] == key), None)
    if not ch:
        return _deny('チャンネルがありません', 404)
    return render_template('stl_management/message_write.html', tab='messages', fy=fy, ch=ch, post=p,
                           body=p['body_md'] if p else '', files=_files('post', pid) if p else [])


@bp.route('/messages/save', methods=['POST'])
@login_required
def message_save():
    a, f = g.stlm, request.form
    _need(a.staff or a.member)
    body = (f.get('body') or '').replace('\r\n', '\n').strip()[:100000]
    pid, parent = S.parse_int(f.get('post')), S.parse_int(f.get('parent'))
    old = up = None
    if pid:
        old = _post_or_stop(pid)
        _need(old['kind'] == 'user' and (old['user_id'] == a.uid or a.role == 'admin'), '直せるのは書いた本人と管理者です')
        fy, key = old['fiscal_year'], _ch_key(old)
    elif parent:
        up = _post_or_stop(parent)
        if up['parent_id']:                               # 返信への返信は親の記事にぶら下げる
            up = _post_or_stop(up['parent_id'])
        fy, key = up['fiscal_year'], _ch_key(up)
    else:
        fy, key = S.parse_int(f.get('fy')) or 0, f.get('ch') or ''
    ch = next((c for c in _channels(fy) if c['key'] == key), None)
    if not ch:
        return _deny('このチャンネルには書けません')
    ups, errs = _read_uploads(tuple(FILE_TYPES))
    if not body:
        errs.append('本文を書いてください')
    if errs:
        for e in errs:
            flash(e, 'error')
        # 返信のときも書きかけが消えないよう，編集画面に入れて返す
        return render_template('stl_management/message_write.html', tab='messages', fy=fy, ch=ch, post=old, body=body,
                               parent=up, files=_files('post', pid) if old else []), 422
    drop, now, saved = [i for i in (S.parse_int(v) for v in f.getlist('drop_file')) if i], S.now_jst(), []
    gone = []
    try:
        with S.tx() as cur:
            if old:
                cur.execute("UPDATE stl_mgmt_posts SET body_md = %s, edited_at = %s WHERE id = %s", (body, now, pid))
                gone = _drop_files(cur, 'post', pid, drop)
            else:
                cur.execute("INSERT INTO stl_mgmt_posts (fiscal_year, channel, team_id, parent_id, kind, user_id, author_name, "
                            "body_md, created_at) VALUES (%s,%s,%s,%s,'user',%s,%s,%s,%s)",
                            (fy, ch['channel'], ch['team_id'], up['id'] if up else None, a.uid, _my_name(), body, now))
                pid = cur.lastrowid
            saved = _save_uploads(cur, 'post', pid, ups)
    except Exception:
        _unlink(saved)
        raise
    _unlink(gone)
    return _to_post({'id': pid, 'parent_id': old['parent_id'] if old else (up['id'] if up else None), 'fiscal_year': fy,
                     'channel': ch['channel'], 'team_id': ch['team_id']})


@bp.route('/messages/<int:pid>/delete', methods=['POST'])
@login_required
def message_delete(pid):
    p = _post_or_stop(pid)
    _need(p['kind'] == 'user' and (p['user_id'] == g.stlm.uid or g.stlm.role == 'admin'), '消せるのは書いた本人と管理者です')
    with S.tx() as cur:
        cur.execute("UPDATE stl_mgmt_posts SET deleted_at = %s WHERE (id = %s OR parent_id = %s) AND deleted_at IS NULL",
                    (S.now_jst(), pid, pid))
    flash('削除しました', 'ok')
    if p['parent_id']:
        return _to_post(dict(p, id=p['parent_id'], parent_id=None))
    return redirect(url_for('.messages', fy=p['fiscal_year'], ch=_ch_key(p)))


@bp.route('/messages/<int:pid>/react', methods=['POST'])
@login_required
def message_react(pid):
    p, k = _post_or_stop(pid), request.form.get('rx')
    if k not in RX:
        abort(400)
    with S.tx() as cur:
        cur.execute("DELETE FROM stl_mgmt_reactions WHERE post_id = %s AND user_id = %s AND rx = %s", (pid, g.stlm.uid, k))
        if not cur.rowcount:
            cur.execute("INSERT IGNORE INTO stl_mgmt_reactions (post_id, user_id, reactor_name, rx, created_at) "
                        "VALUES (%s,%s,%s,%s,%s)", (pid, g.stlm.uid, _my_name(), k, S.now_jst()))
    return _to_post(p)


@bp.route('/preview', methods=['POST'])
@login_required
def preview():
    _need(g.stlm.staff or g.stlm.member)
    return jsonify({'html': _md((request.get_json(silent=True) or {}).get('md') or '')})


# ── 概況報告 ──────────────────────────────────

@bp.route('/briefs')
@login_required
def briefs():
    a = g.stlm
    _need(a.office)
    rows = S.q("SELECT b.*, u.full_name AS who FROM stl_mgmt_briefs b LEFT JOIN users u ON u.id = b.updated_by "
               + ('' if a.staff else "WHERE b.status = 'published' ") + "ORDER BY b.as_of DESC, b.id DESC")
    return render_template('stl_management/briefs.html', tab='briefs', years=S.fiscal_years(), fy=S.current_fy(),
                           rows=[dict(r, as_of=S.s_date(r['as_of']), pub=S.s_dt(r['published_at'])) for r in rows])


@bp.route('/briefs/new', methods=['POST'])
@login_required
def brief_new():
    _need(g.stlm.staff)
    fy = S.parse_int(request.form.get('fy')) or S.current_fy()
    now = S.now_jst()
    bid = S.x("INSERT INTO stl_mgmt_briefs (fiscal_year, as_of, title, body_md, status, updated_by, created_at, updated_at) "
              "VALUES (%s,%s,%s,%s,'draft',%s,%s,%s)",
              (fy, now.date(), f'STL {fy}年度 概況報告（{now.year}年{now.month}月）', S.brief_draft(fy), g.stlm.uid, now, now))
    flash('いまの数字で下書きを作りました．「事務局から」を書き足してください', 'ok')
    return redirect(url_for('.brief', bid=bid, edit=1))


def _brief_or_stop(bid):
    b = S.q("SELECT * FROM stl_mgmt_briefs WHERE id = %s", (bid,), one=True)
    if not b or not (g.stlm.staff or (g.stlm.office and b['status'] == 'published')):
        abort(Response(render_template('stl_management/deny.html', msg='概況報告がないか，見る権限がありません'), 404))
    return dict(b, as_of=S.s_date(b['as_of']), pub=S.s_dt(b['published_at']))


@bp.route('/briefs/<int:bid>')
@login_required
def brief(bid):
    b = _brief_or_stop(bid)
    edit = g.stlm.staff and b['status'] == 'draft' and bool(request.args.get('edit'))
    return render_template('stl_management/brief.html', tab='briefs', b=b, edit=edit, html=_md(b['body_md']))


@bp.route('/briefs/<int:bid>/save', methods=['POST'])
@login_required
def brief_save(bid):
    _need(g.stlm.staff)
    b, f = _brief_or_stop(bid), request.form
    title, day = (f.get('title') or '').strip()[:255], S.parse_date(f.get('as_of'))
    body = (f.get('body') or '').replace('\r\n', '\n')[:200000]
    ver = S.parse_int(f.get('version'))
    err = None if title and day else '題名と日付を入れてください'
    if not err:
        with S.tx() as cur:
            cur.execute("UPDATE stl_mgmt_briefs SET title=%s, as_of=%s, body_md=%s, version=version+1, updated_by=%s, updated_at=%s "
                        "WHERE id=%s AND version=%s AND status='draft'", (title, day, body, g.stlm.uid, S.now_jst(), bid, ver))
            if cur.rowcount != 1:
                err = 'あなたが開いたあとで，ほかの人がこの報告を変えました．上書きはしていません．下の入力を写してから開き直してください'
    if err:
        flash(err, 'error')
        return render_template('stl_management/brief.html', tab='briefs', edit=True, html='',
                               b=dict(b, title=title, body_md=body, as_of=f.get('as_of') or '', version=ver or 0)), 409
    flash('保存しました', 'ok')
    return redirect(url_for('.brief', bid=bid))


@bp.route('/briefs/<int:bid>/act', methods=['POST'])
@login_required
def brief_act(bid):
    _need(g.stlm.staff)
    b, act, now = _brief_or_stop(bid), request.form.get('act'), S.now_jst()
    ver = S.parse_int(request.form.get('version'))
    if act not in ('publish', 'unpublish', 'delete'):
        abort(400)
    with S.tx() as cur:
        if act == 'delete':
            cur.execute("DELETE FROM stl_mgmt_briefs WHERE id=%s AND status='draft' AND version=%s", (bid, ver))
        elif act == 'publish':
            cur.execute("UPDATE stl_mgmt_briefs SET status='published', published_at=%s, published_by=%s, version=version+1 "
                        "WHERE id=%s AND status='draft' AND version=%s", (now, g.stlm.uid, bid, ver))
        else:
            cur.execute("UPDATE stl_mgmt_briefs SET status='draft', published_at=NULL, published_by=NULL, version=version+1 "
                        "WHERE id=%s AND status='published' AND version=%s", (bid, ver))
        ok = cur.rowcount == 1
    flash({'publish': '公開しました．キターレ_管理運営のカードにも出ます', 'unpublish': '下書きに戻しました',
           'delete': '下書きを削除しました'}[act] if ok else 'ほかの人が先に操作しました．いまの内容を確かめてください', 'ok' if ok else 'error')
    return redirect(url_for('.briefs') if ok and act == 'delete' else url_for('.brief', bid=b['id']))


# ── カード台帳 ────────────────────────────────

@bp.route('/cards')
@login_required
def cards():
    _need(g.stlm.staff)
    rows = [dict(r, href=_resolve(r['target'])[0], priority=f"{r['priority']:.2f}")
            for r in S.q("SELECT * FROM stl_mgmt_cards ORDER BY priority, id")]
    return render_template('stl_management/cards.html', tab='cards', rows=rows, audiences=S.CARD_AUDIENCES,
                           edit=S.parse_int(request.args.get('edit')), guide_md=S.get_setting('claim_guide', S.DEFAULT_GUIDE))


@bp.route('/cards/save', methods=['POST'])
@login_required
def card_save():
    _need(g.stlm.staff)
    f, cid = request.form, S.parse_int(request.form.get('id'))
    label, target = (f.get('label') or '').strip()[:128], S.clean_target(f.get('target'))
    if not label or not target:
        flash('名前と飛び先を入れてください．飛び先は https://…，このサイトの中の /…，またはアプリの endpoint（例 stl.index）です', 'error')
        return redirect(url_for('.cards', edit=cid))
    vals = (label, (f.get('icon') or '').strip()[:16], (f.get('description') or '').strip()[:500], target,
            f.get('audience') if f.get('audience') in S.CARD_AUDIENCES else 'staff', S.parse_priority(f.get('priority')),
            0 if f.get('is_active') == '0' else 1, g.stlm.uid, S.now_jst())
    if cid:
        S.x("UPDATE stl_mgmt_cards SET label=%s, icon=%s, description=%s, target=%s, audience=%s, priority=%s, is_active=%s, "
            "updated_by=%s, updated_at=%s WHERE id=%s", (*vals, cid))
    else:
        S.x("INSERT INTO stl_mgmt_cards (label, icon, description, target, audience, priority, is_active, updated_by, updated_at, "
            "created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", (*vals, S.now_jst()))
    flash('カードを保存しました', 'ok')
    return redirect(url_for('.cards'))


@bp.route('/cards/<int:cid>/delete', methods=['POST'])
@login_required
def card_delete(cid):
    _need(g.stlm.staff)
    S.x("DELETE FROM stl_mgmt_cards WHERE id = %s", (cid,))
    flash('カードを削除しました', 'ok')
    return redirect(url_for('.cards'))


# ── ビュー（admin） ────────────────────────────

@bp.route('/views')
@login_required
def views():
    _need(g.stlm.role == 'admin', 'ビューの設定は admin（「管理者」の表示）だけが使えます')
    try:
        groups = [r['name'] for r in S.q("SELECT name FROM user_groups ORDER BY name")]
    except mysql.connector.Error:
        groups = []
    cats = [r['category'] for r in S.q("SELECT DISTINCT category FROM users") if r['category'] and r['category'] != 'admin']
    try:
        staff = S.q("SELECT u.full_name, u.email FROM stl_staff s LEFT JOIN users u ON u.id = s.user_id WHERE s.active = 1 "
                    "ORDER BY s.display_order, u.full_name")
    except mysql.connector.Error:
        staff = []
    return render_template('stl_management/views.html', tab='views', kinds=S.VIEW_KINDS, roles=S.VIEW_ROLES, staff=staff,
                           rows=[dict(r, priority=f"{r['priority']:.2f}") for r in
                                 S.q("SELECT * FROM stl_mgmt_views ORDER BY priority, id")],
                           groups=groups, cats=sorted(cats))


@bp.route('/views/save', methods=['POST'])
@login_required
def view_save():
    _need(g.stlm.role == 'admin')
    f, vid = request.form, S.parse_int(request.form.get('id'))
    kind = 'category' if f.get('principal_kind') == 'category' else 'group'
    name = (f.get('principal_name') or '').strip()[:128]
    if not name or (kind == 'category' and name == 'admin'):
        flash('ユーザグループ名かカテゴリ名を入れてください（カテゴリ admin はつねに管理者です）', 'error')
        return redirect(url_for('.views'))
    vals = ((f.get('label') or '').strip()[:128] or name, kind, name, 'staff' if f.get('role') == 'staff' else 'reader',
            S.parse_priority(f.get('priority')), 0 if f.get('is_active') == '0' else 1, g.stlm.uid, S.now_jst())
    try:
        if vid:
            S.x("UPDATE stl_mgmt_views SET label=%s, principal_kind=%s, principal_name=%s, role=%s, priority=%s, is_active=%s, "
                "updated_by=%s, updated_at=%s WHERE id=%s", (*vals, vid))
        else:
            S.x("INSERT INTO stl_mgmt_views (label, principal_kind, principal_name, role, priority, is_active, updated_by, "
                "updated_at, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)", (*vals, S.now_jst()))
        flash('ビューを保存しました', 'ok')
    except mysql.connector.IntegrityError:
        flash(f'{S.VIEW_KINDS[kind]}「{name}」のビューは既にあります', 'error')
    return redirect(url_for('.views'))


@bp.route('/views/<int:vid>/delete', methods=['POST'])
@login_required
def view_delete(vid):
    _need(g.stlm.role == 'admin')
    S.x("DELETE FROM stl_mgmt_views WHERE id = %s", (vid,))
    flash('ビューを削除しました', 'ok')
    return redirect(url_for('.views'))


# ── データ（admin）：このアプリの表の書き出し・取り込み ──

EXPORT_TYPE = 'stl_management_data'


@bp.route('/data')
@login_required
def data():
    _need(g.stlm.role == 'admin', 'データの書き出し・取り込みは admin（「管理者」の表示）だけが使えます')
    return render_template('stl_management/data.html', tab='data',
                           counts=[(t, S.q(f"SELECT COUNT(*) AS n FROM `{t}`", one=True)['n']) for t in S.OWN_TABLES])


@bp.route('/data/export')
@login_required
def data_export():
    _need(g.stlm.role == 'admin')

    def j(v):
        if isinstance(v, datetime.datetime):
            return v.strftime('%Y-%m-%d %H:%M:%S')
        return v.isoformat() if isinstance(v, datetime.date) else (str(v) if isinstance(v, Decimal) else v)
    now = S.now_jst()
    doc = {'export_type': EXPORT_TYPE, 'format_version': 1, 'exported_at': S.s_dt(now),
           'tables': {t: [{k: j(v) for k, v in r.items()} for r in S.q(f"SELECT * FROM `{t}` ORDER BY id")]
                      for t in S.OWN_TABLES}}
    fn = f'stl_management_data_{now:%Y%m%d_%H%M%S}.json'
    return Response(json.dumps(doc, ensure_ascii=False, indent=1), mimetype='application/json',
                    headers={'Content-Disposition': f"attachment; filename={fn}; filename*=UTF-8''{quote(fn)}"})


@bp.route('/data/import', methods=['POST'])
@login_required
def data_import():
    _need(g.stlm.role == 'admin')
    try:
        doc = json.loads(request.files['file'].read().decode('utf-8'))
        assert doc['export_type'] == EXPORT_TYPE and isinstance(doc['tables'], dict)
        cols = {t: {r['c'] for r in S.q("SELECT column_name AS c FROM information_schema.columns WHERE table_schema = DATABASE() "
                                        "AND table_name = %s", (t,))} for t in S.OWN_TABLES}
        for t in S.OWN_TABLES:
            for r in doc['tables'][t]:
                assert set(r) <= cols[t]
    except Exception:
        flash('えすてぃマの書き出しファイルではないか，中身が壊れています（何も変えていません）', 'error')
        return redirect(url_for('.data'))
    try:
        with S.tx() as cur:
            for t in S.OWN_TABLES:
                cur.execute(f"DELETE FROM `{t}`")
                for r in doc['tables'][t]:
                    ks = list(r)
                    cur.execute(f"INSERT INTO `{t}` ({','.join('`' + k + '`' for k in ks)}) VALUES ({S.ph(ks)})", [r[k] for k in ks])
        flash('取り込みました（このアプリの表を，書き出しの内容で置き換えました）', 'ok')
    except mysql.connector.Error as e:
        flash(f'取り込めませんでした（何も変えていません）：{e}', 'error')
    return redirect(url_for('.data'))
