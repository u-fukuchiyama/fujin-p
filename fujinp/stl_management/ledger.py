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
stl_management - 経費管理台帳（Excel）の読み取り・突き合わせ・取り込み・書き出し

台帳の形（STL助成金2026台帳.xlsx）
  1枚目 … No・応募枠・団体名・事業名・申請額・採択額・執行済額・執行率
  2枚目から「No.団体名」… A 請求書提出日，B 月日，C 精算内訳，D 金額，F2 申請額，G2 採択額．
    A に日付がある行から次の日付の手前までが1件の請求．B・C の空きは上の行と同じ（セル結合）．
    「合計⇒」の行で終わる．

取り込みは冪等．請求は（団体，請求書提出日，その日の何件目か）で照合し，
  無いものを足す／中身が違えば明細を台帳に合わせる／同じなら何もしない．
  アプリで入力した請求（source='app'）には触れない．
"""
import datetime
import difflib
import io
import re

from . import store as S

HEAD1 = ['No', '応募枠', '団体名', '事業名', '申請額', '採択額', '執行済額', '執行率']
HEAD2 = ['請求書提出日', '月日', '精算内訳', '金額', None, '申請額', '採択額', '執行済額', '残予算', '執行率']


class LedgerError(Exception):
    pass


def _date(v):
    if isinstance(v, datetime.datetime):
        return v.date()
    if isinstance(v, datetime.date):
        return v
    if isinstance(v, (int, float)) and 30000 < v < 80000:
        return datetime.date(1899, 12, 30) + datetime.timedelta(days=int(v))
    return S.parse_date(v) if v is not None else None


def _yen(v):
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return int(round(v))
    return S.parse_yen(v)[0]


def _norm(v):
    return re.sub(r'\s+', '', S.nfkc(v)).lower()


def parse(data):
    """台帳のバイト列 → {'fy', 'teams': [{no, kind, name, project, applied, granted, claims:[{key, submitted, items}], warnings}]}"""
    import openpyxl
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True)      # 式のセルは最後に計算された値を読む
    except Exception as e:
        raise LedgerError('Excel ファイル（.xlsx）として読めません') from e
    top = wb.worksheets[0]
    if [S.nfkc(c.value) for c in top[1][:4]] != HEAD1[:4]:
        raise LedgerError('1枚目の見出しが「No・応募枠・団体名・事業名…」ではありません．STL助成金の台帳を選んでください')
    sheets = {}
    for ws in wb.worksheets[1:]:
        m = re.match(r'\s*(\d+)\s*[.．]', ws.title)
        if m:
            sheets[int(m.group(1))] = ws
    out = []
    for row in top.iter_rows(min_row=2, max_col=8, values_only=True):
        no = S.parse_int(row[0])
        if no is None or not S.nfkc(row[2]):
            continue
        t = {'no': no, 'kind': S.nfkc(row[1]), 'name': str(row[2]).strip(), 'project': str(row[3] or '').strip(),
             'applied': None, 'granted': None, 'claims': [], 'warnings': []}
        ws = sheets.get(no)
        if ws is None:
            t['warnings'].append(f'「{no}.」で始まるシートが見つかりません')
        else:
            _sheet(ws, t)
        out.append(t)
    if not out:
        raise LedgerError('台帳に団体の行がありません')
    if len({t['no'] for t in out}) != len(out):
        raise LedgerError('1枚目の No が重複しています．台帳を直してからやり直してください')
    m = re.search(r'(20\d\d)', S.nfkc(top.title))
    days = [S.parse_date(c['submitted']) for t in out for c in t['claims']]
    fy = int(m.group(1)) if m else (S.fy_of(min(days)) if days else S.current_fy())
    return {'fy': fy, 'teams': out}


def _sheet(ws, t):
    t['applied'], t['granted'] = _yen(ws['F2'].value), _yen(ws['G2'].value)
    if t['applied'] is None:
        t['warnings'].append('申請額が空です')
    cur, day, label, seen = None, None, '', {}
    for r in range(2, ws.max_row + 1):
        a, b, c, d = (ws.cell(r, k).value for k in (1, 2, 3, 4))
        if '合計' in S.nfkc(c):
            total = _yen(d)
            got = sum(i['amount'] for x in t['claims'] for i in x['items'])
            if total is not None and total != got:
                t['warnings'].append(f'「合計」は {total:,} 円ですが，読み取った明細の合計は {got:,} 円です')
            return
        if a is not None and S.nfkc(a):
            sub = _date(a)
            if not sub:
                t['warnings'].append(f'{r} 行目：請求書提出日「{a}」を日付として読めません．この請求は読み飛ばします')
                cur, day, label = None, None, ''
                continue
            seen[sub] = seen.get(sub, 0) + 1
            cur = {'key': f'{sub.isoformat()}#{seen[sub]}', 'submitted': sub.isoformat(), 'items': []}
            t['claims'].append(cur)
            day, label = None, ''
        if b is not None and S.nfkc(b):
            nd = _date(b)
            if not nd:
                t['warnings'].append(f'{r} 行目：月日「{b}」を日付として読めません（空にします）')
            day = nd
        if c is not None and S.nfkc(c):
            label = re.sub(r'[\s　]+', ' ', str(c)).strip()
        if d is None or S.nfkc(d) == '':
            continue
        amt = _yen(d)
        if amt is None:
            t['warnings'].append(f'{r} 行目：金額「{d}」を読めません．この行は読み飛ばします')
        elif cur is None:
            t['warnings'].append(f'{r} 行目：請求書提出日がないので読み飛ばします')
        else:
            cur['items'].append({'on': day.isoformat() if day else '', 'label': label[:500], 'amount': amt})


def check(doc):
    """画面から戻ってきた読み取り結果を，信じずに形をそろえる"""
    try:
        out = {'fy': int(doc['fy']), 'teams': []}
        if not 2000 <= out['fy'] <= 2100:
            raise ValueError
        for t in doc['teams']:
            cs = []
            for c in t['claims']:
                sub = S.parse_date(c['submitted'])
                m = re.fullmatch(r'\d{4}-\d\d-\d\d#(\d{1,3})', c['key'])
                if not sub or not m:
                    raise ValueError
                items = []
                for i in c['items']:
                    amt = int(i['amount'])
                    if abs(amt) > S.YEN_MAX:
                        raise ValueError
                    d = S.parse_date(i['on'])
                    items.append({'on': d.isoformat() if d else '', 'label': str(i['label'])[:500], 'amount': amt})
                cs.append({'key': f'{sub.isoformat()}#{int(m.group(1))}', 'submitted': sub.isoformat(), 'items': items})
            out['teams'].append({'no': int(t['no']), 'kind': str(t['kind'])[:32], 'name': str(t['name'])[:255],
                                 'project': str(t['project'])[:500],
                                 'applied': None if t['applied'] is None else int(t['applied']),
                                 'granted': None if t['granted'] is None else int(t['granted']),
                                 'claims': cs, 'warnings': [str(w) for w in t.get('warnings', [])]})
        return out
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise LedgerError('読み取り結果が壊れています．もう一度ファイルを選んでください') from e


def _sig(items):
    return [(i['on'], i['label'], i['amount']) for i in items]


def _have(team_id):
    cs = S.q("SELECT id, ledger_key, status FROM stl_mgmt_claims WHERE team_id = %s AND source = 'ledger'", (team_id,))
    its = S.items_of([c['id'] for c in cs])
    return {c['ledger_key']: {'id': c['id'], 'status': c['status'],
                              'sig': [(S.s_date(i['spent_on']), i['label'], i['amount_yen']) for i in its[c['id']]]} for c in cs}


def plan(doc):
    """取り込み前の点検．台帳の団体ごとに，対応する団体の候補と，足す・直す件数を返す"""
    have = S.teams(doc['fy'])
    by = {_norm(t['name']): t for t in have}
    by_no = {t['team_no']: t for t in have if t['team_no']}           # 前に取り込んだときの No（名前が違っても引き当てる）
    out = []
    for t in doc['teams']:
        hit, near = by.get(_norm(t['name'])) or by_no.get(t['no']), None
        if not hit:
            g = difflib.get_close_matches(_norm(t['name']), list(by), n=1, cutoff=0.6)
            near = by[g[0]] if g else None
        p = dict(t, total=sum(i['amount'] for c in t['claims'] for i in c['items']),
                 n_items=sum(len(c['items']) for c in t['claims']),
                 match=hit['id'] if hit else None, near=near['id'] if near else None,
                 new=len(t['claims']), changed=0, same=0, gone=0, app=0)
        if hit:
            old = _have(hit['id'])
            p['new'] = sum(1 for c in t['claims'] if c['key'] not in old)
            p['same'] = sum(1 for c in t['claims'] if c['key'] in old and old[c['key']]['sig'] == _sig(c['items']))
            p['changed'] = len(t['claims']) - p['new'] - p['same']
            p['gone'] = len(set(old) - {c['key'] for c in t['claims']})
            p['app'] = S.q("SELECT COUNT(*) AS n FROM stl_mgmt_claims WHERE team_id = %s AND source = 'app' "
                           "AND status IN ('submitted','approved')", (hit['id'],), one=True)['n']
        out.append(p)
    return out, have


def apply(doc, choice, uid, name):
    """取り込む．choice = {No: 'skip' | 'new' | team_id}．全部で1つの取引（失敗したら何も変わらない）"""
    st = dict(teams=0, created=0, new=0, changed=0, same=0)
    have = {t['id'] for t in S.teams(doc['fy'])}
    used, now = set(), S.now_jst()
    old_all = {}
    for t in doc['teams']:
        ch = choice.get(t['no'], 'skip')
        if ch not in ('skip', 'new'):
            if ch not in have:
                raise LedgerError(f'{t["name"]}：選んだ団体が {doc["fy"]} 年度にありません')
            if ch in used:
                raise LedgerError(f'{t["name"]}：同じ団体が2つの行で選ばれています')
            used.add(ch)
            old_all[ch] = _have(ch)
    with S.tx() as cur:
        for t in doc['teams']:
            ch = choice.get(t['no'], 'skip')
            if ch == 'skip':
                continue
            if ch == 'new':
                cur.execute("SELECT id FROM stl_team WHERE fiscal_year = %s AND name = %s", (doc['fy'], t['name']))
                if cur.fetchall():
                    raise LedgerError(f'{t["name"]}：同じ名前の団体が えすてぃマネ にあります．「新しく登録」ではなくその団体を選んでください')
                cur.execute("INSERT INTO stl_team (fiscal_year, name, summary, active, display_order, created_at) "
                            "VALUES (%s,%s,%s,1,%s,%s)", (doc['fy'], t['name'], t['project'], t['no'], now))
                ch = cur.lastrowid
                st['created'] += 1
            st['teams'] += 1
            status = 'active' if t['granted'] else 'none'
            # 金額・No・応募枠・事業名は台帳に合わせる．状態は，はじめて入れるときだけ採択額から決める
            cur.execute("INSERT INTO stl_mgmt_awards (team_id, team_no, entry_kind, project, applied_yen, granted_yen, status, "
                        "priority, updated_by, created_at, updated_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                        "ON DUPLICATE KEY UPDATE team_no=VALUES(team_no), entry_kind=VALUES(entry_kind), project=VALUES(project), "
                        "applied_yen=VALUES(applied_yen), granted_yen=VALUES(granted_yen), updated_by=VALUES(updated_by), "
                        "updated_at=VALUES(updated_at)",
                        (ch, t['no'], t['kind'], t['project'], t['applied'], t['granted'], status, t['no'], uid, now, now))
            old = old_all.get(ch, {})
            for c in sorted(t['claims'], key=lambda c: (c['submitted'], int(c['key'].split('#')[1]))):
                o = old.get(c['key'])
                if o and o['sig'] == _sig(c['items']):
                    st['same'] += 1
                    continue
                sub = datetime.datetime.fromisoformat(c['submitted'])
                if o:
                    cid = o['id']
                    cur.execute("UPDATE stl_mgmt_claims SET version = version + 1, updated_at = %s WHERE id = %s", (now, cid))
                    cur.execute("DELETE FROM stl_mgmt_claim_items WHERE claim_id = %s", (cid,))
                    st['changed'] += 1
                else:
                    cur.execute("INSERT INTO stl_mgmt_claims (team_id, fiscal_year, title, status, source, ledger_key, submitted_at, "
                                "decided_at, decided_by, created_by, created_at, updated_at) "
                                "VALUES (%s,%s,NULL,'approved','ledger',%s,%s,%s,%s,%s,%s,%s)",
                                (ch, doc['fy'], c['key'], sub, now, uid, uid, now, now))
                    cid = cur.lastrowid
                    S.give_number(cur, {'id': cid, 'team_id': ch, 'fiscal_year': doc['fy'], 'seq': None}, t['no'])
                    st['new'] += 1
                for n, i in enumerate(c['items'], 1):
                    cur.execute("INSERT INTO stl_mgmt_claim_items (claim_id, line_no, spent_on, label, amount_yen) "
                                "VALUES (%s,%s,%s,%s,%s)", (cid, n, i['on'] or None, i['label'], i['amount']))
                cur.execute("SELECT version FROM stl_mgmt_claims WHERE id = %s", (cid,))
                S.log_claim(cur, cid, cur.fetchone()['version'], 'import_update' if o else 'import', uid, name)
    return st


def _safe(v):
    """学生が書いた文字列を Excel が式として読まないようにする"""
    v = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', '', str(v or ''))
    return "'" + v if v[:1] in ('=', '+', '-', '@') else v


def export(fy):
    """確定した請求を，いまの台帳と同じ形の Excel にする"""
    import openpyxl
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    rows = [t for t in S.teams(fy) if t['award_id']]
    wb = openpyxl.Workbook()
    top = wb.active
    top.title = f'STL助成金{fy}台帳'
    fill, bold = PatternFill('solid', fgColor='DDEBE6'), Font(bold=True)
    line = Side(style='thin', color='BFBFBF')
    box = Border(left=line, right=line, top=line, bottom=line)

    def head(ws, names):
        for k, h in enumerate(names, 1):
            if h:
                c = ws.cell(1, k, h)
                c.fill, c.font, c.border = fill, bold, box
                c.alignment = Alignment(horizontal='center')

    def widths(ws, ws_):
        for k, w in enumerate(ws_, 1):
            ws.column_dimensions[get_column_letter(k)].width = w

    head(top, HEAD1)
    widths(top, [6, 9, 36, 60, 13, 13, 13, 10])
    top.freeze_panes = 'A2'
    used, no_used = set(), {t['team_no'] for t in rows if t['team_no']}
    for r, t in enumerate(rows, 2):
        no = t['team_no']
        if not no:                                   # No の無い団体には空き番号を当てる（シート名に要る）
            no = max(no_used, default=0) + 1
            no_used.add(no)
        name = base = re.sub(r"[\[\]:*?/\\']", '_', f"{no}.{t['name']}")[:31]
        k = 2
        while name.lower() in used:
            name = f'{base[:27]}({k})'; k += 1
        used.add(name.lower())
        ws = wb.create_sheet(name)
        head(ws, HEAD2)
        widths(ws, [15, 13, 46, 12, 3, 12, 12, 12, 12, 10])
        ws.freeze_panes = 'A2'
        cs = sorted(S.claims("c.team_id = %s AND c.status = 'approved'", (t['id'],)),
                    key=lambda c: (c['submitted_at'] or datetime.datetime.min, c['seq'] or 0))
        its, n = S.items_of([c['id'] for c in cs]), 2
        for c in cs:
            n0 = n
            for i in its[c['id']]:
                if n == n0 and c['submitted_at']:
                    d = c['submitted_at']
                    ws.cell(n, 1, f'{d.year}.{d.month}.{d.day}')
                if i['spent_on']:
                    ws.cell(n, 2, i['spent_on']).number_format = 'yyyy/m/d'
                ws.cell(n, 3, _safe(i['label'])).alignment = Alignment(wrap_text=True, vertical='top')
                ws.cell(n, 4, i['amount_yen'] or 0).number_format = '#,##0'
                n += 1
            if n - n0 > 1:
                ws.merge_cells(start_row=n0, end_row=n - 1, start_column=1, end_column=1)
                ws.cell(n0, 1).alignment = Alignment(vertical='top')
        end = max(n + 1, 5)
        ws.cell(end, 3, '合計⇒').alignment = Alignment(horizontal='right')
        ws.cell(end, 4, f'=SUM(D2:D{end - 1})').number_format = '#,##0'
        ws.cell(end, 3).font = ws.cell(end, 4).font = bold
        ws['F2'], ws['G2'] = t['applied_yen'], t['granted_yen']
        ws['H2'], ws['I2'], ws['J2'] = f'=D{end}', f'=G2-D{end}', '=IF(G2=0,"",H2/G2)'
        for a in 'FGHI':
            ws[f'{a}2'].number_format = '#,##0'
        ws['J2'].number_format = '0.0%'
        ref = "'" + name + "'!"
        for k, v in enumerate([no, t['entry_kind'], _safe(t['name']), _safe(t['project']), f'={ref}F2', f'={ref}G2',
                               f'={ref}H2', f'=IFERROR(G{r}/F{r},"")'], 1):
            c = top.cell(r, k, v)
            c.border = box
            if 5 <= k <= 7:
                c.number_format = '#,##0'
            elif k == 8:
                c.number_format = '0.0%'
    e = len(rows) + 2
    top.cell(e, 3, '合計').font = bold
    if rows:
        for k in (5, 6, 7):
            L = get_column_letter(k)
            c = top.cell(e, k, f'=SUM({L}2:{L}{e - 1})')
            c.number_format, c.font = '#,##0', bold
        c = top.cell(e, 8, f'=IFERROR(G{e}/F{e},"")')
        c.number_format, c.font = '0.0%', bold
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
