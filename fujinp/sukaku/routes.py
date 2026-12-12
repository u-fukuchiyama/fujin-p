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
# Source: https://github.com/nishida-toyoaki/fujin-p

"""
すうかく（sukaku）ルート定義

画面
  GET  /sukaku/                       文書の一覧と登録
  GET  /sukaku/doc/<id>               文書ごとの作業画面（プロンプト・取り込み・チェック表・改訂・版）
API（JSON．すべて文書の持ち主だけ）
  POST /sukaku/doc/new                文書の登録（本文は貼り付けかファイル）
  GET  /sukaku/api/doc/<id>/items     チェック表
  POST /sukaku/api/doc/<id>/meta      題・資料の優先順位の更新
  POST /sukaku/api/doc/<id>/delete    文書の削除（件・版・記録ごと）
  POST /sukaku/api/doc/<id>/item_add  行の追加
  POST /sukaku/api/item/<iid>         1件の欄の更新
  POST /sukaku/api/item/<iid>/delete  行の削除
  GET  /sukaku/api/doc/<id>/prompt/checklist   ① 点検リスト作成用プロンプト
  POST /sukaku/api/doc/<id>/import             ③ チェックリスト生成データの取り込み
  GET  /sukaku/api/doc/<id>/prompt/revision    ⑦ 改訂依頼プロンプト
  POST /sukaku/api/doc/<id>/revised            ⑧ 改訂版と改訂記録の取り込み
  POST /sukaku/api/doc/<id>/version            版の手動登録
  GET  /sukaku/doc/<id>/version/<round>        版の本文のダウンロード
  GET  /sukaku/doc/<id>/markdown               チェック表の Markdown ダウンロード

日時は FUJIN-P 日時3層ルールに従う：DB には JST の naive DATETIME を入れ，
バックエンドで文字列にしてから画面へ渡す．
"""

import re
import json
import datetime
import logging
from contextlib import contextmanager
from decimal import Decimal

import mysql.connector
from flask import render_template, request, jsonify, session, redirect, url_for, Response, abort

from auth import redirect_to_dashboard
from config import Config  # noqa: F401  （設定の参照口．現在は使う定数なし）
from db import DatabaseConfig
from decorators import login_required
from . import sukaku_bp

JST = datetime.timezone(datetime.timedelta(hours=9))

FORMAT_CHECKLIST = 'sukaku_checklist'
FORMAT_CHANGES = 'sukaku_changes'
FORMAT_VERSION = 1

VERDICTS = {
    'A': '一致',
    'B': '計算で一致',
    'R': '参考資料と一致',
    'C': '未照合',
    'X': '食い違い・要確認',
}

# 1件で利用者が書き換えられる欄と，その型
EDITABLE = {
    'sort_order': 'decimal', 'place': 'text', 'value_text': 'text', 'basis': 'text',
    'method': 'text', 'memo': 'text', 'verdict': 'verdict',
    'checked': 'bool', 'needs_revision': 'bool',
}

MAX_TEXT = 4_000_000  # 本文の上限（LONGTEXT に収まり，プロンプトに貼れる程度）


# ============================================
# 共通
# ============================================

def _now():
    """JST の naive datetime（DB に入れる形）"""
    return datetime.datetime.now(JST).replace(tzinfo=None, microsecond=0)


def _fmt(dt, fmt='%Y-%m-%d %H:%M'):
    if not dt:
        return ''
    if isinstance(dt, str):
        return dt
    return dt.strftime(fmt)


@contextmanager
def _db():
    conn = mysql.connector.connect(**DatabaseConfig.default())
    cur = conn.cursor(dictionary=True, buffered=True)
    try:
        yield cur, conn
    finally:
        try:
            cur.close()
        finally:
            conn.close()


def _uid():
    return session.get('user_id')


def _own_doc(cur, doc_id):
    cur.execute("SELECT * FROM sukaku_docs WHERE id=%s AND owner_id=%s", (doc_id, _uid()))
    return cur.fetchone()


def _own_item(cur, item_id):
    cur.execute("""SELECT i.* FROM sukaku_items i JOIN sukaku_docs d ON d.id=i.doc_id
                   WHERE i.id=%s AND d.owner_id=%s""", (item_id, _uid()))
    return cur.fetchone()


def _log(cur, doc_id, round_no, kind, summary):
    cur.execute("""INSERT INTO sukaku_log (doc_id, round_no, kind, summary, created_by, created_at)
                   VALUES (%s,%s,%s,%s,%s,%s)""", (doc_id, round_no, kind, summary[:2000], _uid(), _now()))


def _touch(cur, doc_id):
    cur.execute("UPDATE sukaku_docs SET updated_at=%s WHERE id=%s", (_now(), doc_id))


def _num(v):
    if isinstance(v, Decimal):
        f = float(v)
        return int(f) if f == int(f) else f
    return v


def _item_out(r):
    return {
        'id': r['id'], 'key': r['item_key'], 'order': _num(r['sort_order']),
        'place': r['place'] or '', 'value': r['value_text'] or '', 'basis': r['basis'] or '',
        'method': r['method'] or '', 'verdict': r['verdict'] or 'C', 'claude_note': r['claude_note'] or '',
        'checked': bool(r['checked']), 'checked_at': _fmt(r['checked_at']),
        'memo': r['memo'] or '', 'needs_revision': bool(r['needs_revision']),
        'status': r['status'], 'first_round': r['first_round'], 'last_round': r['last_round'],
    }


def _items(cur, doc_id, include_dropped=False):
    q = "SELECT * FROM sukaku_items WHERE doc_id=%s"
    if not include_dropped:
        q += " AND status<>'dropped'"
    q += " ORDER BY sort_order, id"
    cur.execute(q, (doc_id,))
    return cur.fetchall()


def _latest_version(cur, doc_id):
    cur.execute("SELECT * FROM sukaku_versions WHERE doc_id=%s ORDER BY round_no DESC LIMIT 1", (doc_id,))
    return cur.fetchone()


def _append_memo(memo, line):
    memo = (memo or '').rstrip()
    return (memo + '\n' + line) if memo else line


def _extract_block(text, start, ends):
    """start 記号の後ろから，ends のどれかの記号の手前までを返す（無ければ None）"""
    i = text.find(start)
    if i < 0:
        return None
    body = text[i + len(start):]
    cut = len(body)
    for e in ends:
        j = body.find(e)
        if 0 <= j < cut:
            cut = j
    return body[:cut]


def _parse_json_loose(s):
    """コードフェンスや前後の文を取り除いて JSON を読む"""
    s = (s or '').strip()
    s = re.sub(r'^```[a-zA-Z]*\s*', '', s)
    s = re.sub(r'\s*```\s*$', '', s)
    try:
        return json.loads(s)
    except Exception:
        pass
    a, b = s.find('{'), s.rfind('}')
    if a >= 0 and b > a:
        return json.loads(s[a:b + 1])
    raise ValueError('JSON を読み取れませんでした')


def _s(v, n=None):
    if v is None:
        return ''
    v = str(v).strip()
    return v[:n] if n else v


def _norm_key(v):
    k = re.sub(r'[^0-9A-Za-z_\-]', '', _s(v))
    return k[:40]


# ============================================
# 画面
# ============================================

@sukaku_bp.route('/')
@login_required
def index():
    with _db() as (cur, conn):
        cur.execute("""SELECT d.*,
                (SELECT COUNT(*) FROM sukaku_items i WHERE i.doc_id=d.id AND i.status<>'dropped') AS n_items,
                (SELECT COUNT(*) FROM sukaku_items i WHERE i.doc_id=d.id AND i.status<>'dropped' AND i.checked=1) AS n_checked,
                (SELECT COUNT(*) FROM sukaku_items i WHERE i.doc_id=d.id AND i.status<>'dropped' AND i.needs_revision=1) AS n_rev
            FROM sukaku_docs d WHERE d.owner_id=%s ORDER BY d.updated_at DESC, d.id DESC""", (_uid(),))
        docs = cur.fetchall()
    for d in docs:
        d['updated_s'] = _fmt(d['updated_at'])
    return render_template('sukaku_index.html', docs=docs, error=request.args.get('error', ''))


@sukaku_bp.route('/doc/<int:doc_id>')
@login_required
def doc_page(doc_id):
    with _db() as (cur, conn):
        d = _own_doc(cur, doc_id)
        if not d:
            abort(404)
        v = _latest_version(cur, doc_id)
        cur.execute("SELECT round_no, label, content_type, CHAR_LENGTH(content) AS n, created_at FROM sukaku_versions WHERE doc_id=%s ORDER BY round_no DESC", (doc_id,))
        versions = cur.fetchall()
        cur.execute("SELECT * FROM sukaku_log WHERE doc_id=%s ORDER BY id DESC LIMIT 200", (doc_id,))
        logs = cur.fetchall()
    for x in versions:
        x['created_s'] = _fmt(x['created_at'])
    for x in logs:
        x['created_s'] = _fmt(x['created_at'])
    return render_template('sukaku_doc.html', doc=d, has_text=bool(v and v['content']),
                           versions=versions, logs=logs, verdicts=VERDICTS)


@sukaku_bp.route('/return_to_fujin')
@login_required
def return_to_fujin():
    """FUJIN-P ダッシュボードに戻る"""
    return redirect_to_dashboard()


# ============================================
# 文書
# ============================================

def _read_upload():
    f = request.files.get('file')
    if not f or not f.filename:
        return None, None
    raw = f.read(MAX_TEXT + 1)
    for enc in ('utf-8-sig', 'cp932', 'euc-jp'):
        try:
            txt = raw.decode(enc)
            break
        except UnicodeDecodeError:
            txt = None
    if txt is None:
        raise ValueError('テキストとして読めないファイルです（.txt／.md／.html を使ってください）')
    ext = f.filename.rsplit('.', 1)[-1].lower() if '.' in f.filename else 'txt'
    ctype = 'html' if ext in ('html', 'htm') else ('md' if ext in ('md', 'markdown') else 'txt')
    return txt, ctype


@sukaku_bp.route('/doc/new', methods=['POST'])
@login_required
def doc_new():
    title = _s(request.form.get('title'), 500)
    sources_note = _s(request.form.get('sources_note'))
    text = request.form.get('text') or ''
    ctype = request.form.get('content_type') or 'txt'
    try:
        up, upt = _read_upload()
    except ValueError as e:
        return redirect(url_for('sukaku.index', error=str(e)))
    if up is not None:
        text, ctype = up, upt
        if not title:
            title = request.files['file'].filename
    if not title:
        title = '（無題の文書）'
    now = _now()
    with _db() as (cur, conn):
        cur.execute("""INSERT INTO sukaku_docs (owner_id, title, sources_note, current_round, created_at, updated_at)
                       VALUES (%s,%s,%s,1,%s,%s)""", (_uid(), title, sources_note, now, now))
        doc_id = cur.lastrowid
        cur.execute("""INSERT INTO sukaku_versions (doc_id, round_no, label, content, content_type, created_by, created_at)
                       VALUES (%s,1,%s,%s,%s,%s,%s)""", (doc_id, '登録時', text[:MAX_TEXT], ctype, _uid(), now))
        _log(cur, doc_id, 1, 'register', f'文書を登録した（本文 {len(text)} 字）')
        conn.commit()
    return redirect(url_for('sukaku.doc_page', doc_id=doc_id))


@sukaku_bp.route('/api/doc/<int:doc_id>/meta', methods=['POST'])
@login_required
def doc_meta(doc_id):
    p = request.get_json(silent=True) or {}
    with _db() as (cur, conn):
        if not _own_doc(cur, doc_id):
            return jsonify(ok=False, error='文書が見つかりません'), 404
        sets, vals = [], []
        if 'title' in p:
            sets.append('title=%s'); vals.append(_s(p['title'], 500) or '（無題の文書）')
        if 'sources_note' in p:
            sets.append('sources_note=%s'); vals.append(_s(p['sources_note']))
        if sets:
            sets.append('updated_at=%s'); vals.append(_now())
            cur.execute(f"UPDATE sukaku_docs SET {', '.join(sets)} WHERE id=%s", (*vals, doc_id))
            conn.commit()
    return jsonify(ok=True)


@sukaku_bp.route('/api/doc/<int:doc_id>/delete', methods=['POST'])
@login_required
def doc_delete(doc_id):
    with _db() as (cur, conn):
        if not _own_doc(cur, doc_id):
            return jsonify(ok=False, error='文書が見つかりません'), 404
        for t in ('sukaku_items', 'sukaku_versions', 'sukaku_log'):
            cur.execute(f"DELETE FROM {t} WHERE doc_id=%s", (doc_id,))
        cur.execute("DELETE FROM sukaku_docs WHERE id=%s", (doc_id,))
        conn.commit()
    return jsonify(ok=True)


@sukaku_bp.route('/api/doc/<int:doc_id>/version', methods=['POST'])
@login_required
def version_add(doc_id):
    """版の手動登録（Claude の外で直した版を次の巡の材料にする）"""
    try:
        up, upt = _read_upload()
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    text = up if up is not None else (request.form.get('text') or '')
    ctype = upt or request.form.get('content_type') or 'txt'
    label = _s(request.form.get('label'), 200) or '手動登録'
    with _db() as (cur, conn):
        d = _own_doc(cur, doc_id)
        if not d:
            return jsonify(ok=False, error='文書が見つかりません'), 404
        rnd = d['current_round'] + 1
        cur.execute("""INSERT INTO sukaku_versions (doc_id, round_no, label, content, content_type, created_by, created_at)
                       VALUES (%s,%s,%s,%s,%s,%s,%s)""", (doc_id, rnd, label, text[:MAX_TEXT], ctype, _uid(), _now()))
        cur.execute("UPDATE sukaku_docs SET current_round=%s, updated_at=%s WHERE id=%s", (rnd, _now(), doc_id))
        _log(cur, doc_id, rnd, 'version', f'第{rnd}版を登録した（{label}，本文 {len(text)} 字）')
        conn.commit()
    return jsonify(ok=True, round=rnd)


@sukaku_bp.route('/doc/<int:doc_id>/version/<int:rnd>')
@login_required
def version_download(doc_id, rnd):
    with _db() as (cur, conn):
        d = _own_doc(cur, doc_id)
        if not d:
            abort(404)
        cur.execute("SELECT * FROM sukaku_versions WHERE doc_id=%s AND round_no=%s", (doc_id, rnd))
        v = cur.fetchone()
    if not v:
        abort(404)
    ext = {'html': 'html', 'md': 'md'}.get(v['content_type'], 'txt')
    mime = {'html': 'text/html', 'md': 'text/markdown'}.get(v['content_type'], 'text/plain')
    fname = f"sukaku_{doc_id}_v{rnd}.{ext}"
    return Response(v['content'] or '', mimetype=mime + '; charset=utf-8',
                    headers={'Content-Disposition': f'attachment; filename="{fname}"'})


# ============================================
# チェック表
# ============================================

@sukaku_bp.route('/api/doc/<int:doc_id>/items')
@login_required
def items_get(doc_id):
    with _db() as (cur, conn):
        d = _own_doc(cur, doc_id)
        if not d:
            return jsonify(ok=False, error='文書が見つかりません'), 404
        rows = _items(cur, doc_id)
    return jsonify(ok=True, round=d['current_round'], items=[_item_out(r) for r in rows])


@sukaku_bp.route('/api/item/<int:item_id>', methods=['POST'])
@login_required
def item_update(item_id):
    p = request.get_json(silent=True) or {}
    with _db() as (cur, conn):
        it = _own_item(cur, item_id)
        if not it:
            return jsonify(ok=False, error='行が見つかりません'), 404
        sets, vals = [], []
        for k, typ in EDITABLE.items():
            if k not in p:
                continue
            v = p[k]
            if typ == 'decimal':
                try:
                    v = round(float(v), 2)
                except (TypeError, ValueError):
                    return jsonify(ok=False, error='順は数で入れてください'), 400
                sets.append('order_locked=1')
            elif typ == 'bool':
                v = 1 if v else 0
            elif typ == 'verdict':
                v = _s(v)[:1].upper()
                if v not in VERDICTS:
                    return jsonify(ok=False, error='判定は A／B／R／C／X のどれかです'), 400
            else:
                v = _s(v)
            sets.append(f'{k}=%s'); vals.append(v)
            if k == 'checked':
                sets.append('checked_at=%s'); vals.append(_now() if v else None)
        if not sets:
            return jsonify(ok=True)
        sets.append('updated_at=%s'); vals.append(_now())
        cur.execute(f"UPDATE sukaku_items SET {', '.join(sets)} WHERE id=%s", (*vals, item_id))
        _touch(cur, it['doc_id'])
        conn.commit()
        cur.execute("SELECT * FROM sukaku_items WHERE id=%s", (item_id,))
        r = cur.fetchone()
    return jsonify(ok=True, item=_item_out(r))


@sukaku_bp.route('/api/doc/<int:doc_id>/item_add', methods=['POST'])
@login_required
def item_add(doc_id):
    with _db() as (cur, conn):
        d = _own_doc(cur, doc_id)
        if not d:
            return jsonify(ok=False, error='文書が見つかりません'), 404
        cur.execute("SELECT COALESCE(MAX(sort_order),0) AS m FROM sukaku_items WHERE doc_id=%s", (doc_id,))
        m = float(cur.fetchone()['m']) + 1
        cur.execute("SELECT item_key FROM sukaku_items WHERE doc_id=%s AND item_key LIKE 'u%%'", (doc_id,))
        used = {r['item_key'] for r in cur.fetchall()}
        n = 1
        while f'u{n:03d}' in used:
            n += 1
        now = _now()
        cur.execute("""INSERT INTO sukaku_items (doc_id, item_key, sort_order, order_locked, verdict, status,
                         first_round, last_round, created_at, updated_at)
                       VALUES (%s,%s,%s,1,'C','open',%s,%s,%s,%s)""",
                    (doc_id, f'u{n:03d}', m, d['current_round'], d['current_round'], now, now))
        iid = cur.lastrowid
        _touch(cur, doc_id)
        conn.commit()
        cur.execute("SELECT * FROM sukaku_items WHERE id=%s", (iid,))
        r = cur.fetchone()
    return jsonify(ok=True, item=_item_out(r))


@sukaku_bp.route('/api/item/<int:item_id>/delete', methods=['POST'])
@login_required
def item_delete(item_id):
    with _db() as (cur, conn):
        it = _own_item(cur, item_id)
        if not it:
            return jsonify(ok=False, error='行が見つかりません'), 404
        cur.execute("DELETE FROM sukaku_items WHERE id=%s", (item_id,))
        _touch(cur, it['doc_id'])
        conn.commit()
    return jsonify(ok=True)


def _markdown(d, rows):
    esc = lambda s: (s or '').replace('|', '｜').replace('\r', '').replace('\n', '<br>')
    out = [f"# {d['title']}　数値確認表（第{d['current_round']}巡）", '',
           '| 順 | 確認 | 改訂 | 箇所 | 数値・記述 | 判定 | 根拠 | 検算の仕方 | 対応メモ |',
           '|---:|:---:|:---:|---|---|:---:|---|---|---|']
    for r in rows:
        out.append('| {o} | {c} | {v} | {p} | {val} | {j} | {b} | {m} | {memo} |'.format(
            o=_num(r['sort_order']), c='☑' if r['checked'] else '☐', v='要' if r['needs_revision'] else '',
            p=esc(r['place']), val=esc(r['value_text']), j=r['verdict'] or '',
            b=esc(r['basis']), m=esc(r['method']), memo=esc(r['memo'])))
    return '\n'.join(out) + '\n'


@sukaku_bp.route('/doc/<int:doc_id>/markdown')
@login_required
def markdown_download(doc_id):
    with _db() as (cur, conn):
        d = _own_doc(cur, doc_id)
        if not d:
            abort(404)
        rows = _items(cur, doc_id)
    return Response(_markdown(d, rows), mimetype='text/markdown; charset=utf-8',
                    headers={'Content-Disposition': f'attachment; filename="sukaku_{doc_id}_checklist.md"'})


# ============================================
# ① 点検リスト作成用プロンプト
# ============================================

def _verdict_lines():
    return '\n'.join(f'- `{k}`：{v}' for k, v in VERDICTS.items())


def _checklist_prompt(d, version, rows, include_text):
    rnd = d['current_round']
    has_prev = bool(rows)
    L = []
    L.append(f"# すうかく：点検リスト作成の依頼（第{rnd}巡）")
    L.append('')
    L.append(f"文書「{d['title']}」（第{rnd}版）に出てくる数値と，数値に準じる事実を，1件ずつ確かめられるチェックリストにしてください．"
             "出力は FUJIN-P のアプリ「すうかく」が取り込み，人が1件ずつ根拠資料にあたって確認します．")
    L.append('')
    L.append('## 材料')
    L.append('')
    if include_text and version and version['content']:
        L.append('- 点検対象の文書：この依頼の末尾に本文を載せています．同じ文書が添付されていれば，図や表の値は添付の方で確かめてください．')
    else:
        L.append('- 点検対象の文書：この依頼と一緒に添付された文書です．')
    L.append('- 根拠資料：一緒に添付された資料を使ってください．添付で確かめられないものは，調べて確かめられる公開資料を使い，その出典を書いてください．')
    if d.get('sources_note'):
        L.append('')
        L.append('資料の優先順位と注意（利用者の指定）：')
        L.append('')
        L.append(d['sources_note'].strip())
    L.append('')
    L.append('## 拾うもの')
    L.append('')
    L.append('年・年度・日付，人数・件数・金額・面積・比率・倍率・順位，「初の」「唯一の」「最大の」のような比較の主張，'
             '固有名とその数（2学部・1研究科など）を拾います．図・表・注・キャプションの数値も拾います．')
    L.append('同じ数値が複数の箇所に出るときは，箇所ごとに別の件にします（図の値と本文の値は別の件）．'
             '計算で出した値（比率・倍率・合計・増減）は，元の値と計算式を「検算の仕方」に書きます．')
    L.append('')
    L.append('## 1件の項目')
    L.append('')
    L.append('- `key`：件を識別する記号（英数字．例 `i001`）．巡をまたいで同じ件を指すのに使います．')
    L.append('- `order`：並び順（小数点以下2桁までの数．文書に出てくる順に1，2，3…）．')
    L.append('- `place`：文書の中の箇所（頁・節・図番号など，人が探し当てられる書き方）．')
    L.append('- `value`：確かめる数値・記述（文書の書き方のまま．主語が要るなら「（在籍学生数が）935人」のように補う）．')
    L.append('- `basis`：根拠．どの資料のどこに何と書いてあるか．見つからないときは「未発見」と書き，探した資料を書きます．')
    L.append('- `method`：人が自分で確かめる手順．どの資料のどこを開いて何を見るか．計算が要るなら式．')
    L.append('- `verdict`：あなたの照合結果．次の記号のどれか．')
    L.append(_verdict_lines())
    L.append('- `note`：利用者への申し送り（食い違いの中身，資料の間の差，直し方の案など）．無ければ空文字．')
    L.append('')
    if has_prev:
        L.append('## 前の巡までのチェック表')
        L.append('')
        L.append('すうかくには前の巡までのチェック表があります．下の JSON がその一覧です（`checked` は人が確認済みにした件，`memo` は人の書き込み）．'
                 '次の規則で key を引き継いでください．')
        L.append('')
        L.append('- 同じ数値・事実を指す件には同じ key を使います．改訂で文言や数値が変わっていても，指している事柄が同じなら同じ key です．')
        L.append('- 文書から消えた件は `{"key": "…", "gone": true}` だけを出します．')
        L.append('- 新しく拾った件には，一覧にない key を付けます（例 `n001` から）．')
        L.append('- 確認済みの件も省かずに出します．すうかくは数値が変わった件だけ確認を外し，それ以外は人の記録を残します．')
        L.append('- `u` で始まる key は人が手で足した件です．文書の中に当たる箇所があれば同じ key で中身を埋めてください．')
        L.append('')
        prev = [{'key': r['item_key'], 'order': _num(r['sort_order']), 'place': r['place'] or '',
                 'value': r['value_text'] or '', 'verdict': r['verdict'] or 'C',
                 'checked': bool(r['checked']), 'memo': r['memo'] or ''} for r in rows]
        L.append('```json')
        L.append(json.dumps(prev, ensure_ascii=False, indent=0))
        L.append('```')
        L.append('')
    L.append('## 出力の形式')
    L.append('')
    L.append('次の区切り記号の行を含めて，そのまま出力してください．区切りの外に説明を書かないでください．'
             'JSON は厳密な JSON にします（コメントや末尾のカンマを入れない）．長くなっても全件を1回で出してください．')
    L.append('')
    L.append('```')
    L.append('<<<SUKAKU>>>')
    sample = {'format': FORMAT_CHECKLIST, 'format_version': FORMAT_VERSION, 'doc_title': d['title'], 'round': rnd,
              'items': [{'key': 'i001', 'order': 1, 'place': 'p1 骨子', 'value': '（在籍学生数が）935人',
                         'basis': '大学概要2026 p.3 学生数：935', 'method': '大学概要2026の学生数の頁で学部・研究科の合計を見る．',
                         'verdict': 'A', 'note': ''}]}
    L.append(json.dumps(sample, ensure_ascii=False, indent=1))
    L.append('<<<END>>>')
    L.append('```')
    if include_text and version and version['content']:
        L.append('')
        L.append(f'## 点検対象の文書（第{version["round_no"]}版の本文）')
        L.append('')
        L.append('<<<DOCUMENT>>>')
        L.append(version['content'])
        L.append('<<<END-DOCUMENT>>>')
    return '\n'.join(L) + '\n'


@sukaku_bp.route('/api/doc/<int:doc_id>/prompt/checklist')
@login_required
def prompt_checklist(doc_id):
    include_text = request.args.get('include_text', '1') == '1'
    with _db() as (cur, conn):
        d = _own_doc(cur, doc_id)
        if not d:
            return jsonify(ok=False, error='文書が見つかりません'), 404
        v = _latest_version(cur, doc_id)
        rows = _items(cur, doc_id)
        _log(cur, doc_id, d['current_round'], 'prompt_checklist',
             f'点検リスト作成用プロンプトを作った（既存 {len(rows)} 件，本文{"を含む" if include_text else "は添付"}）')
        conn.commit()
    return jsonify(ok=True, prompt=_checklist_prompt(d, v, rows, include_text))


# ============================================
# ③ チェックリスト生成データの取り込み（冪等）
# ============================================

@sukaku_bp.route('/api/doc/<int:doc_id>/import', methods=['POST'])
@login_required
def import_checklist(doc_id):
    p = request.get_json(silent=True) or {}
    raw = p.get('text') or ''
    dry = bool(p.get('dry_run'))
    block = _extract_block(raw, '<<<SUKAKU>>>', ['<<<END>>>'])
    try:
        data = _parse_json_loose(block if block is not None else raw)
    except Exception as e:
        return jsonify(ok=False, error=f'読み取れません：{e}'), 400
    if isinstance(data, list):
        data = {'items': data}
    if data.get('format') not in (None, FORMAT_CHECKLIST):
        return jsonify(ok=False, error=f"形式が違います（format={data.get('format')}）"), 400
    src = data.get('items')
    if not isinstance(src, list):
        return jsonify(ok=False, error='items がありません'), 400

    stats = {'added': 0, 'updated': 0, 'unchanged': 0, 'unchecked': 0, 'gone': 0, 'skipped': 0}
    with _db() as (cur, conn):
        d = _own_doc(cur, doc_id)
        if not d:
            return jsonify(ok=False, error='文書が見つかりません'), 404
        rnd = d['current_round']
        cur.execute("SELECT * FROM sukaku_items WHERE doc_id=%s", (doc_id,))
        exist = {r['item_key']: r for r in cur.fetchall()}
        seen = set()
        now = _now()
        for n, it in enumerate(src, 1):
            if not isinstance(it, dict):
                stats['skipped'] += 1
                continue
            key = _norm_key(it.get('key'))
            if not key or key in seen:
                stats['skipped'] += 1
                continue
            seen.add(key)
            old = exist.get(key)
            if it.get('gone'):
                if old and old['status'] != 'dropped':
                    stats['gone'] += 1
                    if not dry:
                        cur.execute("UPDATE sukaku_items SET status='dropped', memo=%s, updated_at=%s WHERE id=%s",
                                    (_append_memo(old['memo'], f'【第{rnd}巡】文書から消えたため外した'), now, old['id']))
                continue
            try:
                order = round(float(it.get('order', n)), 2)
            except (TypeError, ValueError):
                order = float(n)
            verdict = _s(it.get('verdict'))[:1].upper()
            if verdict not in VERDICTS:
                verdict = 'C'
            f = {'place': _s(it.get('place')), 'value_text': _s(it.get('value')), 'basis': _s(it.get('basis')),
                 'method': _s(it.get('method')), 'verdict': verdict, 'claude_note': _s(it.get('note'))}
            if old is None:
                stats['added'] += 1
                if not dry:
                    cur.execute("""INSERT INTO sukaku_items (doc_id, item_key, sort_order, order_locked, place, value_text,
                                     basis, method, verdict, claude_note, checked, memo, needs_revision, status,
                                     first_round, last_round, created_at, updated_at)
                                   VALUES (%s,%s,%s,0,%s,%s,%s,%s,%s,%s,0,'',0,'open',%s,%s,%s,%s)""",
                                (doc_id, key, order, f['place'], f['value_text'], f['basis'], f['method'],
                                 f['verdict'], f['claude_note'], rnd, rnd, now, now))
                continue
            changed = any((old[k] or '') != v for k, v in f.items()) or old['status'] == 'dropped'
            value_changed = (old['value_text'] or '') != f['value_text']
            if not changed and (old['order_locked'] or float(old['sort_order']) == order):
                stats['unchanged'] += 1
                if not dry and old['last_round'] != rnd:
                    cur.execute("UPDATE sukaku_items SET last_round=%s WHERE id=%s", (rnd, old['id']))
                continue
            stats['updated'] += 1
            memo, checked, checked_at = old['memo'], old['checked'], old['checked_at']
            if value_changed and old['checked']:
                stats['unchecked'] += 1
                checked, checked_at = 0, None
                memo = _append_memo(memo, f"【第{rnd}巡】記述が「{old['value_text']}」から変わったため確認を外した")
            if not dry:
                cur.execute("""UPDATE sukaku_items SET place=%s, value_text=%s, basis=%s, method=%s, verdict=%s,
                                 claude_note=%s, sort_order=%s, checked=%s, checked_at=%s, memo=%s, status='open',
                                 last_round=%s, updated_at=%s WHERE id=%s""",
                            (f['place'], f['value_text'], f['basis'], f['method'], f['verdict'], f['claude_note'],
                             float(old['sort_order']) if old['order_locked'] else order,
                             checked, checked_at, memo, rnd, now, old['id']))
        missing = [k for k, r in exist.items() if r['status'] != 'dropped' and k not in seen and not k.startswith('u')]
        summary = ('取り込み：追加 {added}，更新 {updated}（うち確認を外した {unchecked}），変化なし {unchanged}，'
                   '消えた {gone}，読み飛ばし {skipped}').format(**stats)
        if missing:
            summary += f'，出力に無かった既存の件 {len(missing)}（そのまま残した）'
        if not dry:
            _log(cur, doc_id, rnd, 'import', summary)
            _touch(cur, doc_id)
            conn.commit()
    return jsonify(ok=True, dry_run=dry, stats=stats, missing=missing, summary=summary)


# ============================================
# ⑦ 改訂依頼プロンプト
# ============================================

def _revision_prompt(d, version, rows, include_text):
    rnd = d['current_round']
    L = [f"# すうかく：改訂の依頼（第{rnd}版 → 第{rnd + 1}版）", '']
    L.append(f"文書「{d['title']}」（第{rnd}版）の数値と記述を，下の改訂要求に従って直してください．"
             "改訂要求は，利用者がすうかくのチェック表で1件ずつ根拠資料にあたって確かめた結果です．")
    L.append('')
    L.append('## 直し方')
    L.append('')
    L.append('- 改訂要求のある箇所を直します．それ以外の文言・体裁・構成はそのまま残します．')
    L.append('- 数値を直したら，同じ数値やそこから計算した値を使う他の箇所（図・表・本文・注・骨子）も揃え，その箇所も記録に書きます．')
    L.append('- 改訂要求が根拠資料と合わないと考えるときは直さずに，理由を記録に書きます．')
    L.append('- 元の形式（HTML・Markdown など）のまま全文を返します．全文を返せない形式（PDF など）のときは `<<<REVISED>>>` の中を空にし，直した箇所と新しい記述を記録に書きます．')
    if d.get('sources_note'):
        L.append('')
        L.append('資料の優先順位と注意（利用者の指定）：')
        L.append('')
        L.append(d['sources_note'].strip())
    L.append('')
    L.append(f'## 改訂要求（{len(rows)} 件）')
    for r in rows:
        L.append('')
        L.append(f"### [{r['item_key']}] {r['place'] or '（箇所未記入）'}")
        L.append('')
        L.append(f"- 現在の記述：{r['value_text'] or '（未記入）'}")
        if r['basis']:
            L.append(f"- 根拠：{r['basis']}")
        L.append(f"- 判定：{r['verdict']}（{VERDICTS.get(r['verdict'], '')}）")
        L.append('- 改訂要求：' + ((r['memo'] or '').strip().replace('\n', '\n  ') or '（メモなし．根拠に合わせて直す）'))
    L.append('')
    L.append('## 出力の形式')
    L.append('')
    L.append('次の区切り記号の行を含めて，この順にそのまま出力してください．区切りの外に説明を書かないでください．記録の JSON は厳密な JSON にします．')
    L.append('')
    L.append('```')
    L.append('<<<REVISED>>>')
    L.append('（改訂版の全文）')
    L.append('<<<CHANGES>>>')
    sample = {'format': FORMAT_CHANGES, 'format_version': FORMAT_VERSION, 'round': rnd + 1,
              'changes': [{'key': rows[0]['item_key'] if rows else 'i001', 'done': True,
                           'new_value': '（直した後の記述）', 'note': '本文と図2の2か所を直した'}],
              'others': [{'place': '（改訂要求の外で揃えた箇所）', 'new_value': '…', 'note': '…'}]}
    L.append(json.dumps(sample, ensure_ascii=False, indent=1))
    L.append('<<<END>>>')
    L.append('```')
    L.append('')
    L.append('`changes` には改訂要求の全件を入れます．直したら `done: true`，直さなかったら `done: false` にして理由を `note` に書きます．'
             '`others` には改訂要求の外で揃えた箇所を入れます（無ければ空の配列）．')
    if include_text and version and version['content']:
        L.append('')
        L.append(f'## 改訂する文書（第{version["round_no"]}版の本文）')
        L.append('')
        L.append('<<<DOCUMENT>>>')
        L.append(version['content'])
        L.append('<<<END-DOCUMENT>>>')
    return '\n'.join(L) + '\n'


@sukaku_bp.route('/api/doc/<int:doc_id>/prompt/revision')
@login_required
def prompt_revision(doc_id):
    include_text = request.args.get('include_text', '1') == '1'
    with _db() as (cur, conn):
        d = _own_doc(cur, doc_id)
        if not d:
            return jsonify(ok=False, error='文書が見つかりません'), 404
        cur.execute("""SELECT * FROM sukaku_items WHERE doc_id=%s AND status<>'dropped' AND needs_revision=1
                       ORDER BY sort_order, id""", (doc_id,))
        rows = cur.fetchall()
        if not rows:
            return jsonify(ok=False, error='「要改訂」の印が付いた行がありません'), 400
        v = _latest_version(cur, doc_id)
        _log(cur, doc_id, d['current_round'], 'prompt_revision', f'改訂依頼プロンプトを作った（{len(rows)} 件）')
        conn.commit()
    return jsonify(ok=True, count=len(rows), prompt=_revision_prompt(d, v, rows, include_text))


# ============================================
# ⑧ 改訂版と改訂記録の取り込み
# ============================================

@sukaku_bp.route('/api/doc/<int:doc_id>/revised', methods=['POST'])
@login_required
def import_revised(doc_id):
    p = request.get_json(silent=True) or {}
    raw = p.get('text') or ''
    revised = _extract_block(raw, '<<<REVISED>>>', ['<<<CHANGES>>>', '<<<END>>>'])
    changes_s = _extract_block(raw, '<<<CHANGES>>>', ['<<<END>>>'])
    if changes_s is None:
        return jsonify(ok=False, error='<<<CHANGES>>> の区切りが見つかりません'), 400
    try:
        ch = _parse_json_loose(changes_s)
    except Exception as e:
        return jsonify(ok=False, error=f'改訂記録を読み取れません：{e}'), 400
    if ch.get('format') not in (None, FORMAT_CHANGES):
        return jsonify(ok=False, error=f"形式が違います（format={ch.get('format')}）"), 400
    revised = (revised or '').strip('\n')
    if revised.strip() in ('', '（改訂版の全文）'):
        revised = ''
    ctype = p.get('content_type') or ''
    stats = {'done': 0, 'kept': 0, 'unknown': 0, 'others': 0}
    with _db() as (cur, conn):
        d = _own_doc(cur, doc_id)
        if not d:
            return jsonify(ok=False, error='文書が見つかりません'), 404
        prev = _latest_version(cur, doc_id)
        rnd = d['current_round'] + 1
        now = _now()
        cur.execute("SELECT * FROM sukaku_items WHERE doc_id=%s", (doc_id,))
        exist = {r['item_key']: r for r in cur.fetchall()}
        for c in ch.get('changes') or []:
            key = _norm_key(c.get('key'))
            r = exist.get(key)
            if not r:
                stats['unknown'] += 1
                continue
            note = _s(c.get('note'))
            if c.get('done'):
                stats['done'] += 1
                newv = _s(c.get('new_value'))
                memo = _append_memo(r['memo'], f'【第{rnd}版】改訂済み' + (f'：{note}' if note else '') + '（要再確認）')
                cur.execute("""UPDATE sukaku_items SET needs_revision=0, checked=0, checked_at=NULL, memo=%s,
                                 value_text=%s, last_round=%s, updated_at=%s WHERE id=%s""",
                            (memo, newv or r['value_text'], rnd, now, r['id']))
            else:
                stats['kept'] += 1
                memo = _append_memo(r['memo'], f'【第{rnd}版】改訂見送り' + (f'：{note}' if note else ''))
                cur.execute("UPDATE sukaku_items SET memo=%s, updated_at=%s WHERE id=%s", (memo, now, r['id']))
        others = ch.get('others') or []
        stats['others'] = len(others)
        if revised:
            text = revised
            if not ctype:
                ctype = 'html' if re.search(r'<(html|body|div|p|section)\b', text[:3000], re.I) else (prev['content_type'] if prev else 'txt')
            label = 'Claude による改訂'
        else:
            text, ctype, label = '', ctype or (prev['content_type'] if prev else 'txt'), 'Claude による改訂（本文は外部）'
        cur.execute("""INSERT INTO sukaku_versions (doc_id, round_no, label, content, content_type, changes_json, created_by, created_at)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (doc_id, rnd, label, text[:MAX_TEXT], ctype, json.dumps(ch, ensure_ascii=False), _uid(), now))
        cur.execute("UPDATE sukaku_docs SET current_round=%s, updated_at=%s WHERE id=%s", (rnd, now, doc_id))
        summary = (f'第{rnd}版を取り込んだ（本文 {len(text)} 字）．改訂済み {stats["done"]}，見送り {stats["kept"]}，'
                   f'要求外で揃えた箇所 {stats["others"]}，一覧に無い key {stats["unknown"]}')
        _log(cur, doc_id, rnd, 'revised', summary)
        conn.commit()
    return jsonify(ok=True, round=rnd, stats=stats, others=others, summary=summary)
