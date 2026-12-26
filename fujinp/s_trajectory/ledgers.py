# This file is part of FUJIN-P.
# SPDX-FileCopyrightText: 2024-2026 Toyoaki Nishida
# SPDX-License-Identifier: AGPL-3.0-or-later
# Source: https://github.com/u-fukuchiyama/fujin-p
"""
s_trajectory.ledgers - 3つの台帳（公認団体・学生プロジェクト・STL）（2026-12-21 追加）

公式データ集の3つの表を，行ごとに Sトラの台帳へ写して持つ（Eトラの外部資金台帳と同じ考え方）．
  公認団体台帳        s_trajectory_club_ledger  ← T_05_04_学生公認団体概況
  学生プロジェクト台帳 s_trajectory_proj_ledger  ← T_05_04_01_学生プロジェクト一覧
  STL台帳             s_trajectory_stl_ledger   ← T_08_02_04_STL
いまは公式の表が正本で，台帳はその控え．「公式テーブルから取り込む」（点検 → 取り込む）で公式の表に合わせて
書き直す．あとで会員名簿や経理をこの行にぶら下げるので，行は主キー（id）を持ち，取り込み直しても同じ行が
同じ id のままになるよう，公式の行を次の鍵で見分ける（source_key）．
  公認団体       年度｜団体名
  学生プロジェクト 年度｜No
  STL           年度｜団体名｜事業名
  （団体名・事業名は照合用に正規化した形．序列は並べ替えで変わるので鍵に使わない）
公式の表から消えた行は台帳から消さず「公式の表に無い」（is_gone）にする（ぶら下がったものを失わないため）．
戻ってきたら元に戻す．各行は団体台帳の団体に名前の照合で結び付ける（org_id．学生プロジェクトはプロジェクト名で）．
Sトラの既存の画面・表には手を付けない（追加の作業）．
権限：見るのは構成員（regular）と編集者・admin，取り込むのは編集者・admin．
"""
import logging

from flask import render_template, request, jsonify, abort

from . import s_trajectory_bp
from .routes import (q, Tx, q_official, jv, fmt_date, fmt_datetime, get_jst_now, norm_name, name_index, load_orgs,
                     p_members, can_edit, can_view, current_user_id,
                     OFFICIAL_CLUBS, OFFICIAL_PROJ, OFFICIAL_STL)

# 台帳の定義：kind → 表・公式の表・列（台帳の列, 公式の列, 種類）・鍵・名前の列
LEDGERS = {
    'clubs': {
        'label': '公認団体', 'icon': '🏷', 'table': 's_trajectory_club_ledger', 'official': OFFICIAL_CLUBS,
        'cols': [('fiscal_year', '年度', 'int'), ('org_name', '団体名', 'str'), ('activity', '活動内容', 'str'),
                 ('members_raw', '人数', 'str'), ('grant_amount', '活動援助金', 'int'), ('src_order', '序列', 'dec'),
                 ('note', '備考', 'str')],
        'key': lambda r: f"{r['年度']}|{norm_name(r['団体名'])}", 'name_col': 'org_name', 'amount_col': 'grant_amount',
        'amount_label': '活動援助金', 'order': '`年度`, `序列`'},
    'proj': {
        'label': '学生プロジェクト', 'icon': '🧪', 'table': 's_trajectory_proj_ledger', 'official': OFFICIAL_PROJ,
        'cols': [('fiscal_year', '年度', 'int'), ('src_no', 'No', 'int'), ('term', '学期', 'str'),
                 ('project_name', 'プロジェクト名', 'str'), ('members_raw', '人数', 'str'), ('advisor', '顧問', 'str'),
                 ('grant_amount', '採択額', 'int'), ('note', '備考', 'str')],
        'key': lambda r: f"{r['年度']}|{jv(r['No'])}", 'name_col': 'project_name', 'amount_col': 'grant_amount',
        'amount_label': '採択額', 'order': '`年度`, `No`'},
    'stl': {
        'label': 'STL', 'icon': '🚀', 'table': 's_trajectory_stl_ledger', 'official': OFFICIAL_STL,
        'cols': [('fiscal_year', '年度', 'int'), ('frame', '応募枠', 'str'), ('project_name', '事業名', 'str'),
                 ('org_name', '団体名', 'str'), ('summary', '活動概要', 'str'), ('members_raw', '人数', 'str'),
                 ('grant_amount', '支援金額', 'int'), ('start_date', '開始日', 'date'), ('end_date', '終了日', 'date'),
                 ('src_order', '序列', 'dec'), ('note', '備考', 'str')],
        'key': lambda r: f"{r['年度']}|{norm_name(r['団体名'])}|{norm_name(r['事業名'])}", 'name_col': 'org_name',
        'amount_col': 'grant_amount', 'amount_label': '支援金額', 'order': '`年度`, `序列`'},
}
KIND_ORDER = ['clubs', 'proj', 'stl']

_COMMON_HEAD = """  `id` int NOT NULL AUTO_INCREMENT,
  `source_key` varchar(400) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '公式の行を見分ける鍵',
  `fiscal_year` int NOT NULL COMMENT '年度',"""
_COMMON_TAIL = """  `members` int DEFAULT NULL COMMENT '人数（数字だけを取り出したもの．元の書き方は members_raw）',
  `org_id` int DEFAULT NULL COMMENT '結び付いた団体台帳の団体（s_trajectory_orgs.id）',
  `memo` text COLLATE utf8mb4_unicode_ci COMMENT 'Sトラのメモ（公式の表には無い列．取り込みで変えない）',
  `is_gone` tinyint(1) NOT NULL DEFAULT '0' COMMENT '公式の表に無くなった',
  `synced_at` datetime DEFAULT NULL COMMENT '最後に公式の表と合わせた日時',
  `created_at` datetime DEFAULT NULL,
  `updated_at` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_%(t)s_key` (`source_key`),
  KEY `idx_%(t)s_year` (`fiscal_year`),
  KEY `idx_%(t)s_org` (`org_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"""
_COLTYPE = {'int': 'bigint DEFAULT NULL', 'str': 'text COLLATE utf8mb4_unicode_ci', 'dec': 'decimal(10,2) DEFAULT NULL',
            'date': 'date DEFAULT NULL'}


def ddl(kind):
    L = LEDGERS[kind]
    body = [_COMMON_HEAD]
    for col, src, typ in L['cols']:
        if col == 'fiscal_year':
            continue
        ctype = 'varchar(100) COLLATE utf8mb4_unicode_ci DEFAULT NULL' if col == 'members_raw' else _COLTYPE[typ]
        body.append(f"  `{col}` {ctype} COMMENT '{src}',")
    body.append(_COMMON_TAIL % {'t': L['table']})
    return f"CREATE TABLE IF NOT EXISTS `{L['table']}` (\n" + '\n'.join(body)


_ready = set()


def ensure_tables():
    todo = [k for k in KIND_ORDER if k not in _ready]
    if not todo:
        return
    with Tx() as cur:
        for k in todo:
            cur.execute(ddl(k))
    _ready.update(todo)


def _val(v, typ):
    if v is None:
        return None
    if typ == 'int':
        v = jv(v)
        try:
            return int(v) if v not in ('', None) else None
        except (TypeError, ValueError):
            return p_members(v)
    if typ == 'dec':
        v = jv(v)
        return None if v in ('', None) else str(v)
    if typ == 'date':
        return fmt_date(v) or None
    s = str(v).strip()
    return s or None


def _same(a, b):
    return (str(a) if a is not None else '') == (str(b) if b is not None else '')


def run_import(kind, dry_run=True):
    """公式の表を台帳に取り込む．戻り値 report"""
    ensure_tables()
    L = LEDGERS[kind]
    cols = [c for c, _, _ in L['cols']]
    src_rows = q_official(f"SELECT {', '.join('`%s`' % s for _, s, _ in L['cols'])} FROM `{L['official']}` "
                          f"ORDER BY {L['order']}")
    idx, _clash = name_index(load_orgs(visible_only=False))
    want, dup = {}, []
    for r in src_rows:
        if r.get('年度') in (None, ''):
            continue
        key = L['key'](r)
        vals = {c: _val(r[s], t) for c, s, t in L['cols']}
        vals['members'] = p_members(r['人数'])
        vals['org_id'] = idx.get(norm_name(vals.get(L['name_col'])))
        if key in want:
            n = 2
            while f'{key}#{n}' in want:
                n += 1
            dup.append(f"{key}（{n} 行目）")
            key = f'{key}#{n}'
        want[key] = vals
    have = {r['source_key']: r for r in q(f"SELECT * FROM `{L['table']}`")}
    created = [k for k in want if k not in have]
    revived = [k for k in want if k in have and have[k]['is_gone']]
    changed = [k for k in want if k in have and not have[k]['is_gone']
               and any(not _same(want[k][c], (fmt_date(have[k][c]) if c in ('start_date', 'end_date') else jv(have[k][c])))
                       for c in cols + ['members', 'org_id'])]
    gone = [k for k in have if k not in want and not have[k]['is_gone']]
    report = {'kind': kind, 'label': L['label'], 'official': L['official'], 'rows': len(want),
              'created': len(created), 'updated': len(changed), 'revived': len(revived), 'gone': len(gone),
              'unchanged': len(want) - len(created) - len(changed) - len(revived),
              'unmatched': len({norm_name(v.get(L['name_col'])) for v in want.values() if v['org_id'] is None}),
              'duplicates': dup[:20], 'gone_keys': gone[:20], 'dry_run': dry_run}
    if dry_run:
        return report
    now = get_jst_now()
    allc = cols + ['members', 'org_id']
    with Tx() as cur:
        for k in created:
            v = want[k]
            cur.execute(f"INSERT INTO `{L['table']}` (source_key, {', '.join('`%s`' % c for c in allc)}, is_gone, "
                        f"synced_at, created_at, updated_at) VALUES (%s, {', '.join(['%s'] * len(allc))}, 0, %s, %s, %s)",
                        [k] + [v[c] for c in allc] + [now, now, now])
        for k in changed + revived:
            v = want[k]
            cur.execute(f"UPDATE `{L['table']}` SET {', '.join('`%s`=%%s' % c for c in allc)}, is_gone=0, synced_at=%s, "
                        f"updated_at=%s WHERE source_key=%s", [v[c] for c in allc] + [now, now, k])
        for k in gone:
            cur.execute(f"UPDATE `{L['table']}` SET is_gone=1, updated_at=%s WHERE source_key=%s", (now, k))
        rest = [k for k in want if k not in created and k not in changed and k not in revived]
        if rest:
            cur.execute(f"UPDATE `{L['table']}` SET synced_at=%s WHERE is_gone=0", (now,))
    logging.info('s_trajectory ledger import %s by %s: %s', kind, current_user_id(),
                 {k: report[k] for k in ('created', 'updated', 'revived', 'gone')})
    return report


def can_view_ledgers():
    return can_view('domestic', [])


def ledger_rows(kind, fy=None, word='', with_gone=False):
    ensure_tables()
    L = LEDGERS[kind]
    where, params = [], []
    if fy:
        where.append('l.fiscal_year = %s'); params.append(fy)
    if not with_gone:
        where.append('l.is_gone = 0')
    sql = (f"SELECT l.*, o.name AS org_label FROM `{L['table']}` l LEFT JOIN s_trajectory_orgs o ON o.id = l.org_id "
           + ('WHERE ' + ' AND '.join(where) if where else '')
           + f" ORDER BY l.fiscal_year DESC, " + ('l.src_order, l.id' if kind != 'proj' else 'l.src_no, l.id'))
    rows = q(sql, tuple(params))
    if word:
        w = word.lower()
        rows = [r for r in rows if w in ' '.join(str(r.get(c) or '') for c, _, _ in L['cols']).lower()]
    return rows


@s_trajectory_bp.route('/ledgers')
def ledgers_page():
    """3つの台帳（タブ）．?kind=clubs|proj|stl&fy=&q="""
    if not can_view_ledgers():
        abort(403)
    kind = request.args.get('kind') if request.args.get('kind') in LEDGERS else 'stl'
    fy = request.args.get('fy', type=int)
    word = (request.args.get('q') or '').strip()
    rows = ledger_rows(kind, fy, word, with_gone=request.args.get('gone') == '1')
    L = LEDGERS[kind]
    years = [r['fiscal_year'] for r in q(f"SELECT DISTINCT fiscal_year FROM `{L['table']}` ORDER BY fiscal_year DESC")]
    counts = {k: q(f"SELECT COUNT(*) AS n FROM `{LEDGERS[k]['table']}` WHERE is_gone = 0")[0]['n'] for k in KIND_ORDER}
    view = []
    for r in rows:
        d = {c: (fmt_date(r[c]) if t == 'date' else jv(r[c])) for c, _, t in L['cols']}
        d.update(id=r['id'], members=r['members'], org_label=r.get('org_label') or '', is_gone=bool(r['is_gone']),
                 memo=r.get('memo') or '', synced_at=fmt_datetime(r['synced_at']) if r.get('synced_at') else '')
        view.append(d)
    return render_template('s_trajectory/ledgers.html', kind=kind, L=L, ledgers=LEDGERS, kind_order=KIND_ORDER,
                           rows=view, years=years, fy=fy, word=word, counts=counts, can_edit=can_edit(),
                           show_gone=request.args.get('gone') == '1',
                           n_members=sum(r['members'] or 0 for r in view),
                           n_amount=sum(r['grant_amount'] or 0 for r in view if isinstance(r['grant_amount'], int)))


# 集約結果に出す列（台帳ごと）．序列は並べるのに使い，表示はしない
SUMMARY_COLS = {
    'stl':   [('project_name', '事業名'), ('org_name', '団体名'), ('summary', '活動概要'), ('members', '人数'),
              ('grant_amount', '支援金額')],
    'clubs': [('org_name', '団体名'), ('activity', '活動内容'), ('members', '人数'), ('grant_amount', '活動援助金')],
    'proj':  [('project_name', 'プロジェクト名'), ('term', '学期'), ('members', '人数'), ('grant_amount', '採択額')],
}
# 年度をまたぐつながり（サンキー図の帯）の決め方
#   STL      単年度の助成．応募枠に「継続」とある行だけを，前の年度の同じ団体の行につなぐ
#   公認団体  同じ団体が続けて公認されていれば，前の年度の行につなぐ
#   学生プロジェクト 同じプロジェクト名が前の年度にあれば，その行につなぐ
CONT_RULE = {'stl': '応募枠に「継続」とある行を，前の年度の同じ団体の行につなぎます（STL は単年度の助成なので，ほかはつなぎません）',
             'clubs': '同じ団体が前の年度にもあれば，その行につなぎます',
             'proj': '同じプロジェクト名が前の年度にもあれば，その行につなぎます'}


def _who(r, kind):
    """つながりを見る名前：団体台帳と照合できていれば団体，できていなければ正規化した名前"""
    nm = r.get('project_name') if kind == 'proj' else r.get('org_name')
    return ('o', r['org_id']) if r.get('org_id') else ('n', norm_name(nm))


@s_trajectory_bp.route('/ledgers/summary')
def ledgers_summary_page():
    """集約結果：求められた年度について，台帳に近い一覧を年度ごとに積み上げ，年度をまたぐ変遷をサンキー図で示す．
    ?kind=stl|clubs|proj&from=&to=&v=amount|members（v はサンキー図の帯の太さ）"""
    if not can_view_ledgers():
        abort(403)
    kind = request.args.get('kind') if request.args.get('kind') in LEDGERS else 'stl'
    L = LEDGERS[kind]
    measure = 'members' if request.args.get('v') == 'members' else 'amount'
    rows = ledger_rows(kind)
    ys = sorted({r['fiscal_year'] for r in rows})
    lo = request.args.get('from', type=int) or (ys[0] if ys else None)
    hi = request.args.get('to', type=int) or (ys[-1] if ys else None)
    if lo and hi and lo > hi:
        lo, hi = hi, lo
    years = [y for y in range(lo, hi + 1)] if lo and hi else []
    okey = (lambda r: (r.get('src_no') or 0, r['id'])) if kind == 'proj' else \
        (lambda r: (r.get('src_order') if r.get('src_order') is not None else 9999, r['id']))
    by_year = {y: sorted([r for r in rows if r['fiscal_year'] == y], key=okey) for y in years}
    sections, nodes, links = [], [], []
    prev_idx = {}
    for y in years:
        cur_idx = {}
        items = []
        for r in by_year[y]:
            frame = r.get('frame') or ''
            cont = '継続' in frame if kind == 'stl' else True
            who = _who(r, kind)
            prev = prev_idx.get(who) if cont else None
            val = r['grant_amount'] if measure == 'amount' else r['members']
            label = (r.get('project_name') if kind == 'proj' else r.get('org_name')) or '（名前なし）'
            nodes.append({'id': r['id'], 'year': y, 'label': label, 'value': int(val or 0),
                          'sub': (r.get('project_name') or '') if kind == 'stl' else '', 'prev': prev})
            if prev:
                links.append({'from': prev, 'to': r['id']})
            cur_idx.setdefault(who, r['id'])
            items.append({'cells': [jv(r.get(c)) for c, _ in SUMMARY_COLS[kind]], 'cont': kind == 'stl' and '継続' in frame,
                          'frame': frame, 'linked': bool(prev), 'gone': bool(r['is_gone'])})
        prev_idx = cur_idx
        sections.append({'year': y, 'items': items, 'n': len(items),
                         'members': sum(r['members'] or 0 for r in by_year[y]),
                         'amount': sum(int(r['grant_amount'] or 0) for r in by_year[y])})
    return render_template('s_trajectory/ledgers_summary.html', kind=kind, L=L, ledgers=LEDGERS, kind_order=KIND_ORDER,
                           years=years, lo=lo, hi=hi, have=ys, sections=sections, cols=SUMMARY_COLS[kind],
                           nodes=nodes, links=links, measure=measure, rule=CONT_RULE[kind])


@s_trajectory_bp.route('/api/ledgers/import', methods=['POST'])
def api_ledgers_import():
    """{kind: clubs|proj|stl|all, dry_run: true|false}"""
    if not can_edit():
        return jsonify({'success': False, 'error': '編集の権限がありません'}), 403
    d = request.get_json(silent=True) or {}
    kinds = KIND_ORDER if d.get('kind') == 'all' else ([d.get('kind')] if d.get('kind') in LEDGERS else [])
    if not kinds:
        return jsonify({'success': False, 'error': '台帳の指定が正しくありません'}), 400
    dry = d.get('dry_run', True) is not False
    out = []
    for k in kinds:
        try:
            out.append(run_import(k, dry_run=dry))
        except Exception as e:
            logging.error('s_trajectory ledger import %s: %s', k, e)
            out.append({'kind': k, 'label': LEDGERS[k]['label'], 'error': '取り込めませんでした：%s' % getattr(e, 'msg', e)})
    return jsonify({'success': True, 'dry_run': dry, 'reports': out})


@s_trajectory_bp.route('/api/ledgers/<kind>/<int:rid>/memo', methods=['POST'])
def api_ledgers_memo(kind, rid):
    """Sトラのメモ（公式の表に無い列）を書く"""
    if kind not in LEDGERS:
        abort(404)
    if not can_edit():
        return jsonify({'success': False, 'error': '編集の権限がありません'}), 403
    ensure_tables()
    memo = ((request.get_json(silent=True) or {}).get('memo') or '').strip()[:4000]
    with Tx() as cur:
        cur.execute(f"UPDATE `{LEDGERS[kind]['table']}` SET memo=%s, updated_at=%s WHERE id=%s",
                    (memo or None, get_jst_now(), rid))
    return jsonify({'success': True})
