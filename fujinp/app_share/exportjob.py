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
app_share.exportjob — 全アプリパッケージの書き出しをジョブ方式で行う（2026-11-27）

なぜ：PythonAnywhere の uWSGI は1リクエストを 300 秒で打ち切る（HARAKIRI．signal 9 で
ワーカーを殺すので Python の例外にならず，error.log に何も残らない）．全アプリパッケージを
1リクエストで組み立てていた旧方式は，アプリやファイルが増えたある日，前触れなく 504 になる．
そこで SQL Saver と同じく start → step×N → finalize → download に分け，
1回のリクエストの仕事量に，全体の大きさと無関係な上限（STEP_BUDGET_SEC）を設ける．

  POST /app_share/package/export_job/start      ジョブを作る（mode=gated：点検つき，admin／mode=public：点検なし，全員）
  POST /app_share/package/export_job/step       作業項目を予算まで進める（少なくとも1単位）
  POST /app_share/package/export_job/finalize   断片を連結して1ファイルにする（これも予算で区切る）
  GET  /app_share/package/export_job/download/<job_id>   組み立て済みのファイル（send_file）
  GET  /app_share/package/export_job/current    このユーザの未完了ジョブ（画面の「続きから再開」）
  GET  /app_share/package/export_job/status/<job_id>     状態と進捗，step ごとの所要時間
  POST /app_share/package/export_job/cancel     このユーザのジョブを捨てる
  POST /app_share/package/export_job/clear_all  作業ディレクトリを全部消す（admin．進行中があれば force が要る）

作業ディレクトリ：fujinp/app_share/export_jobs/<job_id>/（static の外．収集・整形・関所・版のハッシュ・
取り込み時の退避の対象から外してある．manage.EXPORT_JOBS_DIRNAME）
  job_state.json        ジョブ状態（小さく保つ．作業項目ごとの大きな一覧は items/ に置く）
  .lock                 step の同時実行を防ぐ（fcntl.flock）
  items/<NNN>/          作業項目ごとの断片 head.txt・files.txt・tail.txt と files.json（ファイルの一覧）
  fujinp_apps_overview_<日時>.json   完成品

作業項目（items[]）と単位：
  kind=kernel     prep（対象の一覧）→ file×N → static（件数を数える．ディレクトリ単位）→ close（content_hash と見出し）
  kind=platform   prep だけ（_platform 行のパッケージ．files は空）
  kind=app        prep（たどり1回・整形・判定・ゲート・見出し）→ file×N → close
                  （bootstrap の admin・app_share もこれ）
step は単位ごとにジョブ状態を保存する．step が途中で殺されても，次の step は最後に保存した単位から
やり直す（断片は記録した大きさに切り詰めてから書き足す）．同じ単位で 3 回続けて止まったら，
その単位を「書き出しが中断したため除外」として記録して先へ進む（同じ所で永久に止まらない）．

出力は旧方式（package_export_all_download／package_export_all_public）と同じ構造・同じ
format_version 3・同じ書式（json.dumps(indent=2)）になる．断片は単独の json.dumps(indent=2) の書式で
作り，連結のときに改行ごとに字下げを足して埋め込む（JSON の文字列の中に生の改行は無いので安全）．
アプリ1本の組み立てで例外が出たときは，そのアプリを apps[] に入れず，トップに export_errors[] を
足して記録する（取り込み側は知らない欄を読まない）．bootstrap の項目の失敗はジョブを止める．

所要時間：各 step・各作業項目の所要時間を logging.info で server.log に残す．
step が STEP_WARN_SEC（上限 300 秒の半分）を超えたら logging.warning を出す．
  grep "app_share export_job" /var/log/<サイト>.server.log
"""

import os
import re
import json
import time
import shutil
import fcntl
import logging
import datetime

from flask import request, jsonify, session, send_file

from . import app_share_bp
from . import manage as _m
from . import routes as _routes
from . import package as _p
from . import gitsync as _g
from . import tidy as _t
from config import Config
from decorators import login_required

log = logging.getLogger(__name__)

# ------------------------------------------------------------
# 定数
# ------------------------------------------------------------
HARAKIRI_SEC = 300               # PythonAnywhere の1リクエストの上限（uWSGI harakiri）
STEP_BUDGET_SEC = 60             # 1回の step（finalize）でこの秒数を超えたら次の単位に進まない
STEP_WARN_SEC = HARAKIRI_SEC / 2 # これを超えた step は警告（崖に近づいている）
STALE_HOURS = 24                 # これより古いジョブは start 時に掃除
MAX_UNIT_ATTEMPTS = 3            # 同じ単位で続けて止まったら除外して先へ進む
COPY_CHUNK = 4 * 1024 * 1024     # finalize で1回に写すバイト数
STATIC_DIRS_PER_UNIT = 200       # static/ の件数を数えるとき，1単位で読むディレクトリ数
JOB_PREFIX = 'job_'
_JOB_ID_RE = re.compile(r'^job_\d{8}_\d{6}$')
JOBS_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), _m.EXPORT_JOBS_DIRNAME)
JST = _m.JST
SENT = '__fujinp_export_fragment_%s__'
INDENT_APP = '    '              # apps[] の要素・bootstrap の値の字下げ（overview の中で深さ2）
INDENT_FILE = '    '             # 単独のパッケージの中の files[] の要素の字下げ

# アプシャの before_request（既定は admin 必須）から外すもの．関数の中でジョブの持ち主と mode を確かめる
_routes._NON_ADMIN_ENDPOINTS = frozenset(set(_routes._NON_ADMIN_ENDPOINTS) | {
    'export_job_start', 'export_job_step', 'export_job_finalize', 'export_job_download',
    'export_job_current', 'export_job_status', 'export_job_cancel'})


# ============================================================
# 共通
# ============================================================

def _now():
    return datetime.datetime.now(JST)


def _stamp():
    return _now().strftime('%Y%m%d_%H%M%S')


def _err(msg, code=400, **kw):
    kw.update({'success': False, 'error': msg})
    return jsonify(kw), code


def _safe_job_id(raw):
    job_id = os.path.basename(str(raw or ''))
    if not _JOB_ID_RE.match(job_id):
        raise ValueError('不正な job_id です')
    return job_id


def _job_dir(job_id):
    return os.path.join(JOBS_ROOT, job_id)


def _state_path(job_id):
    return os.path.join(_job_dir(job_id), 'job_state.json')


def _load_state(job_id):
    try:
        with open(_state_path(job_id), encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _save_state(st):
    p = _state_path(st['job_id'])
    tmp = p + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(st, f, ensure_ascii=False)
    os.replace(tmp, p)


def _item_dir(st, i):
    return os.path.join(_job_dir(st['job_id']), 'items', '%03d' % i)


def _write(path, text):
    with open(path, 'w', encoding='utf-8') as f:
        f.write(text)


def _append(path, text):
    """追記して，追記後の大きさ（バイト）を返す"""
    with open(path, 'a', encoding='utf-8') as f:
        f.write(text)
    return os.path.getsize(path)


def _truncate(path, size):
    """step が途中で殺されたときの書きかけを，最後に保存した大きさまで戻す"""
    try:
        if os.path.getsize(path) > size:
            with open(path, 'r+b') as f:
                f.truncate(size)
    except OSError:
        pass


def _dumps(obj):
    return json.dumps(obj, ensure_ascii=False, indent=2)


def _indented(text, prefix):
    """単独の json.dumps(indent=2) の書式を，入れ子の深さに合わせて字下げする（先頭行はそのまま）"""
    return text.replace('\n', '\n' + prefix)


def _is_admin():
    return _routes.check_admin_permission(session.get('user_id'))


def _user_full_name(cur, user_id):
    cur.execute("SELECT full_name FROM users WHERE id=%s", (user_id,))
    return (cur.fetchone() or {}).get('full_name')


def _lock(job_id):
    """step・finalize の同時実行を防ぐ．取れなければ None（プロセスが死ねば OS が外す）"""
    fd = os.open(os.path.join(_job_dir(job_id), '.lock'), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError:
        os.close(fd)
        return None


def _unlock(fd):
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _jobs():
    """作業ディレクトリにあるジョブの状態の一覧"""
    out = []
    try:
        names = sorted(os.listdir(JOBS_ROOT))
    except OSError:
        return out
    for n in names:
        if _JOB_ID_RE.match(n) and os.path.isdir(_job_dir(n)):
            st = _load_state(n)
            out.append((n, st))
    return out


def _cleanup_stale():
    """24時間を超えた古いジョブを消す（完成品を含む）"""
    cutoff = time.time() - STALE_HOURS * 3600
    for n, st in _jobs():
        p = _state_path(n) if st else _job_dir(n)
        try:
            if os.path.getmtime(p) < cutoff:
                shutil.rmtree(_job_dir(n), ignore_errors=True)
                log.info("app_share export_job %s: removed (older than %dh)", n, STALE_HOURS)
        except OSError:
            pass


def _owned(job_id):
    """(state, エラー応答)．持ち主でなければ 403"""
    try:
        job_id = _safe_job_id(job_id)
    except ValueError as e:
        return None, _err(str(e), 400)
    st = _load_state(job_id)
    if st is None:
        return None, _err('ジョブが見つかりません（掃除されたか，削除されました）', 404)
    if st.get('user_id') != session.get('user_id'):
        return None, _err('このジョブは別の利用者が開始したものです', 403)
    return st, None


def _progress(st):
    items = st['items']
    n_done = sum(1 for it in items if it['state'] in ('done', 'error'))
    cur = next((it for it in items if it['state'] not in ('done', 'error')), None)
    unit = None
    if cur and cur.get('n_files'):
        unit = '%d / %d ファイル' % (cur.get('file_pos', 0), cur['n_files'])
    elif cur and cur['kind'] == 'kernel' and cur.get('phase') == 'static':
        unit = 'static/ の件数を数えています（%d 件）' % cur.get('static_count', 0)
    asm = st.get('assemble') or {}
    return {
        'phase': st['phase'], 'total': len(items), 'done': n_done,
        'current': (cur or {}).get('label'), 'current_unit': unit,
        'apps_total': sum(1 for it in items if it['kind'] == 'app' and not it.get('bootstrap')),
        'errors': [{'label': it['label'], 'error': it.get('error')} for it in items if it['state'] == 'error'],
        'blocked': st.get('blocked'),
        'assemble': {'parts': len(st.get('parts') or []), 'part': asm.get('part', 0),
                     'bytes': asm.get('out_size', 0)} if st['phase'] in ('assemble', 'done') else None,
        'out_name': st.get('out_name') if st['phase'] == 'done' else None,
        'out_size': st.get('out_size') if st['phase'] == 'done' else None,
        'steps': len(st.get('steps') or []),
        'killed': len(st.get('killed') or []),
        'skipped_units': st.get('skipped_units') or [],
        'max_step_sec': max([s['sec'] for s in st.get('steps') or []] or [0]),
        'last_steps': (st.get('steps') or [])[-5:],
    }


# ============================================================
# start
# ============================================================

def _gated_targets(cur):
    """点検つきで書き出す行（bootstrap の3行＋ kind=app）．点検ページと同じ並び"""
    cur.execute("""SELECT app_name, display_name, icon FROM app_share_registry
                   WHERE kind='kernel'""")
    kr = {r['app_name']: r for r in cur.fetchall()}
    cur.execute("""SELECT app_name, display_name, icon FROM app_share_registry
                   WHERE kind='app' ORDER BY sort_order, id""")
    apps = list(cur.fetchall())
    return [kr[n] for n in _p.BOOTSTRAP_ROWS if n in kr], apps


def _public_targets(cur):
    cur.execute("""SELECT app_name, display_name, icon FROM app_share_registry
                   WHERE kind='kernel'""")
    kr = {r['app_name']: r for r in cur.fetchall()}
    try:
        cur.execute("""SELECT app_name, display_name, icon FROM app_share_registry
                       WHERE kind='app' AND COALESCE(disclosed,1)=1 ORDER BY sort_order, id""")
    except Exception:
        cur.execute("""SELECT app_name, display_name, icon FROM app_share_registry
                       WHERE kind='app' ORDER BY sort_order, id""")
    return [kr[n] for n in _p.BOOTSTRAP_ROWS if n in kr], list(cur.fetchall())


def _label(r):
    return '%s %s（%s）' % (r.get('icon') or '📦', r.get('display_name') or r['app_name'], r['app_name'])


@app_share_bp.route('/package/export_job/start', methods=['POST'])
@login_required
def export_job_start():
    """ジョブを作る．body {mode: 'gated'|'public', decisions?: {app: ok|later}, discard_existing?: bool}．
    gated は admin だけ．同じ利用者の未完了ジョブがあれば 409（画面で再開か破棄を選ぶ）"""
    d = request.get_json(silent=True) or {}
    mode = d.get('mode') or 'gated'
    if mode not in ('gated', 'public'):
        return _err('mode が不正です')
    user_id = session.get('user_id')
    admin = _is_admin()
    if mode == 'gated' and not admin:
        return _err('管理者権限が必要です', 403)
    decisions = d.get('decisions') or {}
    if not isinstance(decisions, dict):
        return _err('選択の形式が不正です')

    os.makedirs(JOBS_ROOT, exist_ok=True)
    _cleanup_stale()
    for n, st in _jobs():
        if st and st.get('user_id') == user_id and st.get('phase') != 'done':
            if d.get('discard_existing'):
                shutil.rmtree(_job_dir(n), ignore_errors=True)
                log.info("app_share export_job %s: discarded for a new job", n)
            else:
                return _err('途中の書き出しがあります．続きから再開するか，破棄してから始めてください', 409,
                            existing={'job_id': n, 'progress': _progress(st), 'mode': st.get('mode')})

    t0 = time.time()
    with _m._db() as (cur, conn):
        by = _user_full_name(cur, user_id)
        boot, apps = (_gated_targets if mode == 'gated' else _public_targets)(cur)
        if mode == 'gated':
            # 点検ページで決めた選択を受け取る．全部の行に ok／later が付いていなければ書き出さない．
            # 「ok と申告されたのに古い」の判定は，そのアプリを書き出す直前に step で行う（その時点の状態で確かめる）
            problems = []
            dec = {}
            for r in boot + apps:
                v = (decisions.get(r['app_name']) or '').lower()
                if v not in ('ok', 'later'):
                    problems.append({'app_name': r['app_name'], 'reason': '未確認'})
                dec[r['app_name']] = v
            if problems:
                return _err('点検が済んでいないアプリがあります', 409, problems=problems)
        else:
            dec = {}

    items = [{'kind': 'kernel', 'name': '_kernel', 'label': '🧩 カーネル（ホーム直下・templates・配布用静的ファイル）',
              'bootstrap': True, 'key': 'kernel'}]
    for r in boot:
        kind = 'platform' if r['app_name'] == '_platform' else 'app'
        key = {'_platform': 'platform', 'admin': 'admin', 'app_share': 'app_share'}[r['app_name']]
        items.append({'kind': kind, 'name': r['app_name'], 'label': _label(r), 'bootstrap': True, 'key': key})
    for r in apps:
        items.append({'kind': 'app', 'name': r['app_name'], 'label': _label(r), 'bootstrap': False})
    for it in items:
        it.update({'state': 'pending', 'phase': 'prep', 'sec': 0.0})

    # job_id は JST の秒まで．同じ秒に別のジョブがあれば次の秒まで待つ（先のジョブは消さない）
    job_id = None
    for _ in range(3):
        cand = JOB_PREFIX + _stamp()
        try:
            os.makedirs(os.path.join(_job_dir(cand), 'items'))
            job_id = cand
            break
        except FileExistsError:
            time.sleep(1.05)
    if not job_id:
        return _err('ジョブを作れませんでした（同じ時刻のジョブがあります．少し待ってから押してください）', 409)

    st = {
        'job_id': job_id, 'format': 1, 'mode': mode, 'user_id': user_id, 'generated_by': by,
        'public_kernel': (mode == 'public' and not admin),
        'site_name': getattr(Config, 'DB_ACCOUNT', ''),
        'site_url': request.host_url.rstrip('/'),
        'created_at': _now().strftime('%Y-%m-%d %H:%M:%S'),
        'decisions': dec, 'items': items, 'phase': 'build', 'steps': [], 'inflight': None,
    }
    _save_state(st)
    log.info("app_share export_job %s: start mode=%s user=%s items=%d (%.1fs)",
             job_id, mode, user_id, len(items), time.time() - t0)
    return jsonify({'success': True, 'job_id': job_id, 'progress': _progress(st),
                    'budget_sec': STEP_BUDGET_SEC})


# ============================================================
# 作業項目の単位
# ============================================================

class _Blocked(Exception):
    """点検ゲートで止める（ok と申告されたのに文書がコードと合っていない）"""


def _files_text_begin(n):
    return '[]' if n == 0 else '['


def _unit_app_prep(st, i, it, cur):
    """アプリ1本の下ごしらえ：たどり1回 → （点検つきなら）整形 → 判定 → ゲート → 見出しと末尾の断片"""
    name = it['name']
    d = _item_dir(st, i)
    os.makedirs(d, exist_ok=True)
    scope = _g._site_app_files(name)                       # たどりはここの1回だけ
    if st['mode'] == 'gated':
        tidied = _t.tidy_app(name, scope)
        if tidied['changed']:
            log.info("app_share export_job %s: tidy %s changed=%d", st['job_id'], name, len(tidied['changed']))
    scanned = _t.scan(name, scope)
    stt = _p._doc_status(cur, name, scanned=scanned)
    if st['mode'] == 'gated':
        choice = st['decisions'].get(name)
        if choice == 'ok' and stt['any_stale']:
            raise _Blocked('「一致」と申告されたが文書がコードと合っていない／未登録')
    else:
        choice = 'later' if stt['any_stale'] else 'ok'
        if it.get('bootstrap'):
            choice = _p._public_choice(cur, name)
    rels = sorted(scope)
    placeholder = [None] * len(rels)
    pkg = _p.build_package(cur, name, generated_by=st['generated_by'], site_url=st['site_url'],
                           docs_choice=choice, files=placeholder, st=stt)
    if pkg is None:
        raise RuntimeError('レジストリにありません')
    if st['mode'] == 'public' and not it.get('bootstrap'):
        pkg['doc_update']['public_download'] = True
    sent = SENT % ('files_%03d' % i)
    pkg['files'] = sent
    head, tail = _dumps(pkg).split('"%s"' % sent)
    _write(os.path.join(d, 'head.txt'), head)
    _write(os.path.join(d, 'tail.txt'), tail)
    _write(os.path.join(d, 'files.txt'), _files_text_begin(len(rels)))
    with open(os.path.join(d, 'files.json'), 'w', encoding='utf-8') as f:
        json.dump(rels, f, ensure_ascii=False)
    it.update({'choice': choice, 'n_files': len(rels), 'file_pos': 0,
               'files_size': os.path.getsize(os.path.join(d, 'files.txt')),
               'phase': 'files' if rels else 'close', 'stale': bool(stt['any_stale'])})


def _unit_platform_prep(st, i, it, cur):
    """_platform 行のパッケージ（files は空．カーネル側に入っている）"""
    name = it['name']
    d = _item_dir(st, i)
    os.makedirs(d, exist_ok=True)
    if st['mode'] == 'gated':
        _t.tidy_app(name)
    stt = _p._doc_status(cur, name)
    if st['mode'] == 'gated':
        choice = st['decisions'].get(name)
        if choice == 'ok' and stt['any_stale']:
            raise _Blocked('「一致」と申告されたが文書がコードと合っていない／未登録')
    else:
        choice = _p._public_choice(cur, name)
    pkg = _p.build_package(cur, name, generated_by=st['generated_by'], site_url=st['site_url'],
                           docs_choice=choice, files=[], st=stt)
    if pkg is None:
        raise RuntimeError('レジストリにありません')
    pkg['files'] = []
    pkg['file_count'] = 0
    _write(os.path.join(d, 'head.txt'), _dumps(pkg))
    _write(os.path.join(d, 'files.txt'), '')
    _write(os.path.join(d, 'tail.txt'), '')
    it.update({'choice': choice, 'phase': 'done', 'stale': bool(stt['any_stale'])})


def _unit_app_file(st, i, it):
    """ファイル1本を files[] に足す"""
    d = _item_dir(st, i)
    with open(os.path.join(d, 'files.json'), encoding='utf-8') as f:
        rels = json.load(f)
    pos = it['file_pos']
    rel = rels[pos]
    entry = _p.file_entry(rel, os.path.join(_m._app_path(it['name']), rel))
    _add_file_entry(d, it, entry)


def _add_file_entry(d, it, entry):
    pos = it['file_pos']
    text = ('\n' if pos == 0 else ',\n') + INDENT_FILE + _indented(_dumps(entry), INDENT_FILE)
    it['files_size'] = _append(os.path.join(d, 'files.txt'), text)
    it['file_pos'] = pos + 1
    it['bytes'] = it.get('bytes', 0) + len(text.encode('utf-8'))
    if it['file_pos'] >= it['n_files']:
        it['phase'] = 'close'


def _skip_file_entry(d, it, rel, reason):
    """同じファイルで続けて止まったとき：既存の形（skipped と reason）で記録して先へ"""
    _add_file_entry(d, it, {'path': rel, 'skipped': True, 'reason': reason})


def _unit_app_close(st, i, it):
    d = _item_dir(st, i)
    if it.get('n_files'):
        it['files_size'] = _append(os.path.join(d, 'files.txt'), '\n  ]')
    it['phase'] = 'done'


# ---- カーネル ----

def _unit_kernel_prep(st, i, it):
    d = _item_dir(st, i)
    os.makedirs(d, exist_ok=True)
    plan = _routes.kernel_file_plan(st['public_kernel'])
    with open(os.path.join(d, 'plan.json'), 'w', encoding='utf-8') as f:
        json.dump(plan, f, ensure_ascii=False)
    _write(os.path.join(d, 'files.txt'), _files_text_begin(len(plan)))
    _write(os.path.join(d, 'hash.jsonl'), '')
    sd = _routes.kernel_static_root()
    it.update({'n_files': len(plan), 'file_pos': 0, 'n_entries': 0,
               'files_size': os.path.getsize(os.path.join(d, 'files.txt')), 'hash_size': 0,
               'warnings': [], 'latest_mtime': None, 'config_keys_used': [], 'required': [],
               'static_root': sd, 'static_queue': [sd] if sd else [], 'static_count': 0,
               'phase': 'files' if plan else 'static'})


def _unit_kernel_file(st, i, it):
    d = _item_dir(st, i)
    with open(os.path.join(d, 'plan.json'), encoding='utf-8') as f:
        plan = json.load(f)
    ap, rel, block = plan[it['file_pos']]
    entry, hits, mt = _routes.kernel_file_entry(ap, rel, block)
    _kernel_take(d, it, entry, hits, mt)


def _kernel_take(d, it, entry, hits, mt):
    if entry is not None:
        if mt is not None and (it['latest_mtime'] is None or mt > it['latest_mtime']):
            it['latest_mtime'] = mt
        it['warnings'].extend(hits)
        used = set(it['config_keys_used']) | set(_routes._config_keys_used([entry]))
        it['config_keys_used'] = sorted(used)
        if entry['path'] == 'app.py':
            it['required'] = _routes._kernel_required_modules(entry.get('content') or '')
        pos_e = it['n_entries']
        text = ('\n' if pos_e == 0 else ',\n') + INDENT_FILE + _indented(_dumps(entry), INDENT_FILE)
        it['files_size'] = _append(os.path.join(d, 'files.txt'), text)
        it['bytes'] = it.get('bytes', 0) + len(text.encode('utf-8'))
        # content_hash（パス順の sha1）を後で計算するための控え（1行1件）
        line = json.dumps({'p': entry['path'], 'c': str(entry.get('content') or '')}, ensure_ascii=False) + '\n'
        off = it['hash_size']
        it['hash_size'] = _append(os.path.join(d, 'hash.jsonl'), line)
        it.setdefault('hash_index', []).append([entry['path'], off])
        it['n_entries'] = pos_e + 1
    it['file_pos'] += 1
    if it['file_pos'] >= it['n_files']:
        it['phase'] = 'static'


def _unit_kernel_static(st, i, it):
    """static/ の件数を数える（配布しない．件数だけ static_excluded に載せる）．
    os.walk と同じ数え方（ファイル名の数．ディレクトリへのシンボリックリンクは降りない）を，
    ディレクトリ STATIC_DIRS_PER_UNIT 個ずつに区切って行う"""
    q = it['static_queue']
    n = 0
    while q and n < STATIC_DIRS_PER_UNIT:
        dpath = q.pop(0)
        n += 1
        try:
            with os.scandir(dpath) as entries:
                for e in entries:
                    try:
                        if e.is_dir():
                            if not e.is_symlink():
                                q.append(e.path)
                        else:
                            it['static_count'] += 1
                    except OSError:
                        it['static_count'] += 1
        except OSError:
            continue
    if not q:
        it['phase'] = 'close'


def _unit_kernel_close(st, i, it):
    """content_hash を控えからパス順に計算し，見出しと末尾を作る．
    sha1 の途中状態は保存できないので，ここは1単位で行う（カーネルの大きさに比例．所要時間はログに残る）"""
    import hashlib
    d = _item_dir(st, i)
    h = hashlib.sha1()
    first = True
    with open(os.path.join(d, 'hash.jsonl'), 'rb') as f:
        for path, off in sorted(it.get('hash_index') or [], key=lambda x: x[0]):
            f.seek(off)
            rec = json.loads(f.readline().decode('utf-8'))
            for part in (rec['p'], rec['c']):
                h.update(((b'' if first else b'\n') + part.encode('utf-8', 'replace')))
                first = False
    content_hash = h.hexdigest()[:6]
    static_excluded = []
    if it.get('static_root'):
        static_excluded.append({'path': 'static', 'file_count': it['static_count']})
    sent = SENT % ('files_%03d' % i)
    pkg = _routes.kernel_package_dict((sent, it['n_entries']), it['warnings'], it['latest_mtime'],
                                      static_excluded, it['config_keys_used'], it['required'], content_hash,
                                      generated_by=st['generated_by'], site_url=st['site_url'],
                                      public=st['public_kernel'])
    head, tail = _dumps(pkg).split('"%s"' % sent)
    if it['n_entries'] == 0:
        # 目印の位置に入るのは "[]"．files.txt は '[' で始めたので作り直す
        _write(os.path.join(d, 'files.txt'), '[]')
    else:
        it['files_size'] = _append(os.path.join(d, 'files.txt'), '\n  ]')
    _write(os.path.join(d, 'head.txt'), head)
    _write(os.path.join(d, 'tail.txt'), tail)
    for k in ('warnings', 'hash_index'):
        it.pop(k, None)
    try:
        os.remove(os.path.join(d, 'hash.jsonl'))
    except OSError:
        pass
    it['phase'] = 'done'


def _unit_sig(i, it):
    return '%d:%s:%s' % (i, it.get('phase'), it.get('file_pos', it.get('static_count', 0)))


def _restore_sizes(st):
    """書きかけの断片を，最後に保存した大きさまで戻す"""
    for i, it in enumerate(st['items']):
        if it['state'] == 'pending' and it.get('phase') != 'prep' and 'files_size' in it:
            _truncate(os.path.join(_item_dir(st, i), 'files.txt'), it['files_size'])
            if it['kind'] == 'kernel' and 'hash_size' in it:
                _truncate(os.path.join(_item_dir(st, i), 'hash.jsonl'), it['hash_size'])


def _run_unit(st, i, it):
    """作業項目 i の次の1単位を行う"""
    kind, phase = it['kind'], it['phase']
    if kind == 'kernel':
        if phase == 'prep':
            _unit_kernel_prep(st, i, it)
        elif phase == 'files':
            _unit_kernel_file(st, i, it)
        elif phase == 'static':
            _unit_kernel_static(st, i, it)
        elif phase == 'close':
            _unit_kernel_close(st, i, it)
    elif kind == 'platform':
        with _m._db() as (cur, conn):
            _unit_platform_prep(st, i, it, cur)
    else:
        if phase == 'prep':
            with _m._db() as (cur, conn):
                _unit_app_prep(st, i, it, cur)
        elif phase == 'files':
            _unit_app_file(st, i, it)
        elif phase == 'close':
            _unit_app_close(st, i, it)
    if it['phase'] == 'done':
        it['state'] = 'done'


def _give_up_unit(st, i, it, reason):
    """同じ単位で MAX_UNIT_ATTEMPTS 回続けて止まった単位を除外して先へ進む"""
    d = _item_dir(st, i)
    if it['phase'] == 'files':
        if it['kind'] == 'kernel':
            with open(os.path.join(d, 'plan.json'), encoding='utf-8') as f:
                ap, rel, block = json.load(f)[it['file_pos']]
            _kernel_take(d, it, {'path': rel, 'skipped': True, 'reason': reason}, [], None)
        else:
            with open(os.path.join(d, 'files.json'), encoding='utf-8') as f:
                rel = json.load(f)[it['file_pos']]
            _skip_file_entry(d, it, rel, reason)
        return
    if it.get('bootstrap'):
        raise RuntimeError(reason)
    it['state'] = 'error'
    it['error'] = reason


@app_share_bp.route('/package/export_job/step', methods=['POST'])
@login_required
def export_job_step():
    """未処理の単位を，STEP_BUDGET_SEC に達するまで進める（少なくとも1単位）．body {job_id}"""
    st, bad = _owned((request.get_json(silent=True) or {}).get('job_id'))
    if bad:
        return bad
    job_id = st['job_id']
    if st['phase'] != 'build':
        return jsonify({'success': True, 'job_id': job_id, 'progress': _progress(st)})
    fd = _lock(job_id)
    if fd is None:
        return _err('この書き出しは別の画面（タブ）で進行中です', 409)
    t0 = time.time()
    done_units, bytes0, touched = 0, 0, []
    try:
        st = _load_state(job_id)          # 錠を取ってから読み直す
        _restore_sizes(st)
        bytes0 = sum(it.get('bytes', 0) for it in st['items'])
        st.pop('blocked', None)
        while True:
            idx = next((k for k, it in enumerate(st['items']) if it['state'] == 'pending'), None)
            if idx is None:
                st['phase'] = 'assemble'
                break
            it = st['items'][idx]
            sig = _unit_sig(idx, it)
            # 前の step がこの単位で殺されていれば数える（state は単位ごとに保存しているので，
            # 殺された step の inflight が残っている）
            prev = st.get('inflight') or {}
            attempts = (prev.get('attempts', 0) + 1) if prev.get('sig') == sig else 1
            if prev.get('sig'):
                # 前の step は単位の途中で終わった（HARAKIRI などで殺された）．原因を後から追えるよう記録する
                log.warning("app_share export_job %s: previous step was KILLED during unit %s of %s "
                            "(started %s, attempt %d). Likely HARAKIRI (%ds). See HARAKIRI lines in server.log",
                            job_id, prev['sig'], st['items'][int(prev['sig'].split(':')[0])]['name'],
                            prev.get('at'), prev.get('attempts', 1), HARAKIRI_SEC)
                st.setdefault('killed', []).append({'unit': prev['sig'], 'started': prev.get('at'),
                                                    'found_at': _now().strftime('%Y-%m-%d %H:%M:%S')})
            if attempts > MAX_UNIT_ATTEMPTS:
                reason = '書き出しが %d 回続けて中断したため除外（%s）' % (MAX_UNIT_ATTEMPTS, sig)
                log.warning("app_share export_job %s: SKIP unit %s of %s after %d interrupted steps "
                            "(HARAKIRI or crash each time)", job_id, sig, it['name'], MAX_UNIT_ATTEMPTS)
                st.setdefault('skipped_units', []).append({'item': it['name'], 'unit': sig,
                                                           'at': _now().strftime('%Y-%m-%d %H:%M:%S')})
                _give_up_unit(st, idx, it, reason)
                st['inflight'] = None
                _save_state(st)
                continue
            st['inflight'] = {'sig': sig, 'attempts': attempts, 'at': _now().strftime('%H:%M:%S')}
            _save_state(st)
            u0 = time.time()
            try:
                _run_unit(st, idx, it)
            except _Blocked as e:
                st['blocked'] = {'app_name': it['name'], 'label': it['label'], 'reason': str(e)}
                st['inflight'] = None
                _save_state(st)
                log.info("app_share export_job %s: blocked by doc gate at %s", job_id, it['name'])
                return _err('点検が済んでいないアプリがあります．文書を揃えてから「続きから再開」を押してください', 409,
                            job_id=job_id, problems=[{'app_name': it['name'], 'reason': str(e)}],
                            progress=_progress(st))
            except Exception as e:
                log.exception("app_share export_job %s: ERROR in %s phase=%s", job_id, it['name'], it.get('phase'))
                if it.get('bootstrap'):
                    st['phase'] = 'failed'
                    st['failed'] = {'label': it['label'], 'error': str(e)}
                    st['inflight'] = None
                    _save_state(st)
                    return _err('立ち上げ用の項目（%s）を書き出せませんでした：%s' % (it['label'], e), 500,
                                job_id=job_id, progress=_progress(st))
                it['state'] = 'error'
                it['error'] = '%s: %s' % (type(e).__name__, e)
            us = time.time() - u0
            it['sec'] = round(it.get('sec', 0) + us, 3)
            if it['name'] not in touched:
                touched.append(it['name'])
            if it['state'] in ('done', 'error'):
                log.info("app_share export_job %s: %s %s %.2fs files=%s bytes=%s",
                         job_id, it['name'], it['state'], it['sec'], it.get('n_files', 0), it.get('bytes', 0))
            st['inflight'] = None
            done_units += 1
            if time.time() - t0 >= STEP_BUDGET_SEC:
                _save_state(st)
                break
            _save_state(st)
        sec = round(time.time() - t0, 3)
        nbytes = sum(it.get('bytes', 0) for it in st['items']) - bytes0
        st['steps'].append({'n': len(st['steps']) + 1, 'kind': 'step', 'sec': sec, 'units': done_units,
                            'bytes': nbytes, 'items': touched[:5], 'at': _now().strftime('%H:%M:%S')})
        _save_state(st)
        _log_step(job_id, 'step', sec, done_units, nbytes, touched)
        return jsonify({'success': True, 'job_id': job_id, 'progress': _progress(st),
                        'step_sec': sec})
    finally:
        _unlock(fd)


def _log_step(job_id, kind, sec, units, nbytes, touched):
    msg = "app_share export_job %s: %s %.2fs units=%d bytes=%d items=%s" % (
        job_id, kind, sec, units, nbytes, ','.join(touched[:5]))
    if sec > STEP_WARN_SEC:
        log.warning(msg + "  SLOW: one %s took more than %.0fs = half of the HARAKIRI limit %ds "
                    "(STEP_BUDGET_SEC=%s). A single unit (a huge file?) or a slow server is near the cliff." % (
                        kind, STEP_WARN_SEC, HARAKIRI_SEC, STEP_BUDGET_SEC))
    else:
        log.info(msg)


# ============================================================
# finalize（連結）
# ============================================================

def _overview_skeleton(st):
    """全体の骨組み（旧方式と同じ dict）の JSON を作り，断片の目印で切った部品の並びを返す"""
    items = st['items']
    by_key = {it['key']: (k, it) for k, it in enumerate(items) if it.get('bootstrap')}
    app_items = [(k, it) for k, it in enumerate(items) if not it.get('bootstrap') and it['state'] == 'done']
    now = _now().strftime('%Y-%m-%d %H:%M:%S')
    apps = [SENT % ('item_%03d' % k) for k, _ in app_items]
    boot = {'kernel': SENT % ('item_%03d' % by_key['kernel'][0])}
    for key in ('platform', 'admin', 'app_share'):
        if key in by_key and by_key[key][1]['state'] == 'done':
            boot[key] = SENT % ('item_%03d' % by_key[key][0])
    boot['note'] = ('立ち上げに要るもの．kernel=カーネルパッケージ（fujinp_kernel_package），'
                    'platform=共通テーブルの DDL を持つ _platform 行，admin・app_share=アプリパッケージ．'
                    'config.py は入らない．')
    later = [it['name'] for _, it in app_items if it.get('choice') == 'later']
    out = {'export_type': _p.OVERVIEW_TYPE, 'format_version': _p.FORMAT_VERSION,
           'site_name': st['site_name'], 'site_url': st['site_url'],
           'generated_at': now, 'generated_by': st['generated_by'],
           'app_count': len(app_items), 'apps': apps, 'bootstrap': boot,
           'excluded': [], 'excluded_note': _p.EXCLUDED_NOTE}
    if st['mode'] == 'gated':
        out['doc_review'] = {'reviewed': True, 'reviewed_at': now,
                             'current': len(app_items) - len(later), 'deferred': len(later),
                             'deferred_apps': later,
                             'bootstrap': {it['name']: st['decisions'].get(it['name'])
                                           for it in items if it.get('bootstrap') and it['kind'] != 'kernel'}}
    else:
        out['public_download'] = True
        out['doc_review'] = {'reviewed': False, 'reviewed_at': None,
                             'note': '点検を経ずに書き出した版．文書の新旧はサーバの判定による．',
                             'current': len(app_items) - len(later), 'deferred': len(later),
                             'deferred_apps': later}
    errs = [{'app_name': it['name'], 'error': it.get('error')} for it in items if it['state'] == 'error']
    if errs:
        # 旧方式には無い欄（取り込み側は読まない）．組み立てに失敗したアプリは apps[] に入れずここに記録する
        out['export_errors'] = errs
    text = _dumps(out)
    parts = []
    pos = 0
    for m in re.finditer(r'"__fujinp_export_fragment_item_(\d{3})__"', text):
        parts.append(['text', text[pos:m.start()]])
        parts.append(['item', int(m.group(1))])
        pos = m.end()
    parts.append(['text', text[pos:]])
    return parts


@app_share_bp.route('/package/export_job/finalize', methods=['POST'])
@login_required
def export_job_finalize():
    """断片を連結して1ファイルを作る．全体をメモリに載せず，COPY_CHUNK ずつ書き足す．
    大きいときは何回かに分かれる（応答の progress.phase が done になるまで呼ぶ）"""
    st, bad = _owned((request.get_json(silent=True) or {}).get('job_id'))
    if bad:
        return bad
    job_id = st['job_id']
    if st['phase'] == 'done':
        return jsonify({'success': True, 'job_id': job_id, 'progress': _progress(st)})
    if st['phase'] != 'assemble':
        return _err('まだ書き出しの途中です（step を先に）', 400, progress=_progress(st))
    fd = _lock(job_id)
    if fd is None:
        return _err('この書き出しは別の画面（タブ）で進行中です', 409)
    t0 = time.time()
    try:
        st = _load_state(job_id)
        if not st.get('parts'):
            st['parts'] = _overview_skeleton(st)
            st['out_name'] = 'fujinp_apps_overview_%s.json' % _stamp()
            st['assemble'] = {'part': 0, 'sub': 0, 'offset': 0, 'out_size': 0}
            _write(os.path.join(_job_dir(job_id), st['out_name']), '')
            _save_state(st)
        out_path = os.path.join(_job_dir(job_id), st['out_name'])
        a = st['assemble']
        _truncate(out_path, a['out_size'])
        units = 0
        subs = ('head.txt', 'files.txt', 'tail.txt')
        with open(out_path, 'ab') as out:
            while a['part'] < len(st['parts']):
                kind, val = st['parts'][a['part']]
                if kind == 'text':
                    out.write(val.encode('utf-8'))
                    a['part'] += 1
                else:
                    src = os.path.join(_item_dir(st, val), subs[a['sub']])
                    pre = ('\n' + INDENT_APP).encode('utf-8')
                    with open(src, 'rb') as f:
                        f.seek(a['offset'])
                        buf = f.read(COPY_CHUNK)
                    if buf:
                        out.write(buf.replace(b'\n', pre))
                        a['offset'] += len(buf)
                    if not buf or len(buf) < COPY_CHUNK:
                        a['sub'] += 1
                        a['offset'] = 0
                        if a['sub'] >= len(subs):
                            a['part'] += 1
                            a['sub'] = 0
                out.flush()
                a['out_size'] = out.tell()
                units += 1
                _save_state(st)
                if time.time() - t0 >= STEP_BUDGET_SEC:
                    break
        if a['part'] >= len(st['parts']):
            st['phase'] = 'done'
            st['out_size'] = os.path.getsize(out_path)
            shutil.rmtree(os.path.join(_job_dir(job_id), 'items'), ignore_errors=True)
            log.info("app_share export_job %s: DONE %s %d bytes (steps=%d, longest=%.1fs, killed=%d, skipped=%d)",
                     job_id, st['out_name'], st['out_size'], len(st['steps']),
                     max([s['sec'] for s in st['steps']] or [0]), len(st.get('killed') or []),
                     len(st.get('skipped_units') or []))
        sec = round(time.time() - t0, 3)
        st['steps'].append({'n': len(st['steps']) + 1, 'kind': 'finalize', 'sec': sec, 'units': units,
                            'bytes': a['out_size'], 'items': [], 'at': _now().strftime('%H:%M:%S')})
        _save_state(st)
        _log_step(job_id, 'finalize', sec, units, a['out_size'], [])
        return jsonify({'success': True, 'job_id': job_id, 'progress': _progress(st), 'step_sec': sec,
                        'download_url': ('/app_share/package/export_job/download/' + job_id)
                        if st['phase'] == 'done' else None})
    finally:
        _unlock(fd)


# ============================================================
# ダウンロード・状態・取り消し・掃除
# ============================================================

@app_share_bp.route('/package/export_job/download/<job_id>')
@login_required
def export_job_download(job_id):
    """組み立て済みのファイルを添付で返す．送信は uWSGI のオフロード（あれば）に任せる．
    完成品は 24 時間残る（再ダウンロード可）．消すのは「作業ファイルを全て削除」か次の掃除"""
    st, bad = _owned(job_id)
    if bad:
        return bad
    if st['phase'] != 'done':
        return _err('まだ組み立てが終わっていません', 400, progress=_progress(st))
    path = os.path.join(_job_dir(st['job_id']), st['out_name'])
    if not os.path.isfile(path):
        return _err('ファイルが見つかりません', 404)
    log.info("app_share export_job %s: download %s %d bytes", st['job_id'], st['out_name'],
             os.path.getsize(path))
    return send_file(path, mimetype='application/json', as_attachment=True,
                     download_name=st['out_name'], max_age=0)


@app_share_bp.route('/package/export_job/current')
@login_required
def export_job_current():
    """このユーザの最新のジョブ（未完了を優先）．画面を開いたときに「続きから再開」を出すため"""
    mine = [(n, st) for n, st in _jobs() if st and st.get('user_id') == session.get('user_id')]
    mine = [x for x in mine if not request.args.get('mode') or x[1].get('mode') == request.args.get('mode')]
    open_ = [x for x in mine if x[1].get('phase') != 'done']
    pick = (open_ or mine or [None])[-1]
    if not pick:
        return jsonify({'success': True, 'job': None})
    n, st = pick
    return jsonify({'success': True, 'job': {'job_id': n, 'mode': st.get('mode'), 'created_at': st.get('created_at'),
                                             'progress': _progress(st)}})


@app_share_bp.route('/package/export_job/status/<job_id>')
@login_required
def export_job_status(job_id):
    st, bad = _owned(job_id)
    if bad:
        return bad
    return jsonify({'success': True, 'job_id': st['job_id'], 'mode': st['mode'], 'progress': _progress(st),
                    'steps': st.get('steps') or [],
                    'items': [{'label': it['label'], 'state': it['state'], 'sec': it.get('sec'),
                               'files': it.get('n_files'), 'error': it.get('error')} for it in st['items']]})


@app_share_bp.route('/package/export_job/cancel', methods=['POST'])
@login_required
def export_job_cancel():
    st, bad = _owned((request.get_json(silent=True) or {}).get('job_id'))
    if bad:
        return bad
    fd = _lock(st['job_id'])
    if fd is None:
        return _err('この書き出しは別の画面（タブ）で進行中です', 409)
    try:
        shutil.rmtree(_job_dir(st['job_id']), ignore_errors=True)
    finally:
        os.close(fd)
    log.info("app_share export_job %s: cancelled", st['job_id'])
    return jsonify({'success': True})


@app_share_bp.route('/package/export_job/clear_all', methods=['POST'])
@login_required
def export_job_clear_all():
    """作業ディレクトリの中身を全部消す（admin．SQL Saver の「作業ファイルを全て削除」と同じ）．
    未完了のジョブがあれば force が要る"""
    d = request.get_json(silent=True) or {}
    jobs = _jobs()
    running = [n for n, st in jobs if st and st.get('phase') != 'done']
    if running and not d.get('force'):
        return _err('未完了の書き出しが %d 件あります．削除すると再開できなくなります' % len(running), 409,
                    need_force=True, running=running)
    removed, freed = 0, 0
    try:
        names = os.listdir(JOBS_ROOT)
    except OSError:
        names = []
    for n in names:
        p = os.path.join(JOBS_ROOT, n)
        try:
            if os.path.isdir(p):
                for dp, _dn, fs in os.walk(p):
                    for fn in fs:
                        try:
                            freed += os.path.getsize(os.path.join(dp, fn))
                        except OSError:
                            pass
                shutil.rmtree(p, ignore_errors=True)
            else:
                freed += os.path.getsize(p)
                os.remove(p)
            removed += 1
        except OSError as e:
            log.warning("app_share export_job clear_all: %s: %s", p, e)
    log.info("app_share export_job clear_all: removed=%d bytes=%d", removed, freed)
    return jsonify({'success': True, 'removed': removed, 'freed': freed,
                    'message': '作業ファイルを全て削除しました（%d 項目）' % removed})
