"""
my_calendar (まいかれ) - ルート定義
========================================
個人カレンダーアプリ。FUJIN-P実装ガイドの作法に準拠。

ビュー:
    GET  /my_calendar/              トップ画面（セル/フロー切替）
APIs:
    GET  /my_calendar/api/events/month?year=YYYY&month=MM
    GET  /my_calendar/api/events/range?start=YYYY-MM-DD&end=YYYY-MM-DD
    GET  /my_calendar/api/event/<id>
    POST /my_calendar/api/event/save     新規/更新（id があれば更新）
    POST /my_calendar/api/event/delete/<id>
"""
import datetime
import logging
import calendar as cal_module
from pytz import timezone

from flask import render_template, request, jsonify, session
import mysql.connector

from config import Config
from db import DatabaseConfig, Tables
from decorators import login_required
from . import my_calendar_bp

# ------------------------------------------------------------
# 外部ソース統合
# ------------------------------------------------------------
# ふうこ（f_cordinator）からの「出口」を取り込む。
# 取得失敗してもまいかれ本体は動くよう、import 自体は防御的に。
try:
    from ..f_cordinator.routes import _fuko_get_calendar_events_for_user
    _HAS_FUKO = True
except Exception as _e:
    logging.warning("my_calendar: f_cordinator 統合は無効です: %s", _e)
    _HAS_FUKO = False
    def _fuko_get_calendar_events_for_user(user_id, start_dt, end_dt):
        return []

# ------------------------------------------------------------
# タイムゾーン
# ------------------------------------------------------------
JST = timezone('Asia/Tokyo')


def get_jst_now():
    """現在の日時をJSTで取得（naive datetime）"""
    return datetime.datetime.now(JST).replace(tzinfo=None)


def get_db():
    """DB接続"""
    return mysql.connector.connect(**DatabaseConfig.default())


# ------------------------------------------------------------
# ユーティリティ
# ------------------------------------------------------------
def _parse_dt(s):
    """ISO風文字列を naive datetime に変換。失敗時 None。

    受理形式: 'YYYY-MM-DD', 'YYYY-MM-DDTHH:MM', 'YYYY-MM-DD HH:MM', 'YYYY-MM-DD HH:MM:SS'
    """
    if not s:
        return None
    s = s.strip().replace('T', ' ')
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y-%m-%d'):
        try:
            return datetime.datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _serialize_event(ev):
    """DB行 → フロントエンド用 dict に整形（まいかれ本来のイベント）"""
    start = ev.get('start_at')
    end = ev.get('end_at')
    return {
        'id':         ev['id'],
        'title':      ev.get('title') or '',
        'content':    ev.get('content') or '',
        'start_at':   start.isoformat() if start else None,
        'end_at':     end.isoformat()   if end   else None,
        'date_str':   start.strftime('%Y-%m-%d') if start else None,
        'time_str':   start.strftime('%H:%M')     if start else None,
        'end_time_str': end.strftime('%H:%M') if end else None,
        'all_day':    bool(ev.get('all_day')),
        'event_type': ev.get('event_type') or 'note',
        'color':      ev.get('color') or '',
        'location':   ev.get('location') or '',
        # 外部ソース系フィールド（まいかれ本来は my）
        'source':       'my',
        'source_url':   None,
        'source_icon':  None,
        'source_label': None,
        'read_only':    False,
    }


# ============================================================
# 画面
# ============================================================
@my_calendar_bp.route('/')
@login_required
def index():
    """まいかれ メイン画面"""
    user_name = session.get('user_name') or session.get('name') or ''
    return render_template('my_calendar/index.html', user_name=user_name)


# ============================================================
# API: 月単位取得（セルビュー用）
# ============================================================
@my_calendar_bp.route('/api/events/month', methods=['GET'])
@login_required
def api_events_month():
    """
    指定年月のイベントを返す。

    Query:
        year, month （省略時は今月）
    """
    user_id = session.get('user_id')
    year  = request.args.get('year',  type=int)
    month = request.args.get('month', type=int)

    if not year or not month:
        now = get_jst_now()
        year, month = now.year, now.month

    # 月の範囲（端日を含めるため翌月1日未満で取得）
    first_day = datetime.datetime(year, month, 1)
    _, last_d = cal_module.monthrange(year, month)
    last_day  = datetime.datetime(year, month, last_d, 23, 59, 59)

    try:
        conn = get_db()
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
            SELECT id, title, content, start_at, end_at,
                   all_day, event_type, color, location
            FROM my_calendar_events
            WHERE user_id = %s
              AND start_at BETWEEN %s AND %s
            ORDER BY start_at ASC
        """, (user_id, first_day, last_day))
        rows = cursor.fetchall()
        events = [_serialize_event(r) for r in rows]

        # ふうこからの外部イベントを統合
        try:
            fuko_events = _fuko_get_calendar_events_for_user(
                user_id, first_day, last_day)
            events.extend(fuko_events)
        except Exception as fe:
            logging.warning("month: fuko fetch failed: %s", fe)

        # 開始日時順にソート
        events.sort(key=lambda e: (e.get('start_at') or ''))

        return jsonify({'success': True, 'year': year, 'month': month, 'events': events})

    except Exception as e:
        logging.error("api_events_month error: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        if 'conn' in locals() and conn.is_connected():
            cursor.close()
            conn.close()


# ============================================================
# API: 範囲指定取得（フロービュー用）
# ============================================================
@my_calendar_bp.route('/api/events/range', methods=['GET'])
@login_required
def api_events_range():
    """
    任意の日付範囲のイベントを返す。フロービュー（ストリップ）から呼ばれる想定。

    Query:
        start : 'YYYY-MM-DD'  (含む)
        end   : 'YYYY-MM-DD'  (含む)
        省略時は「今日 〜 60日後」
    """
    user_id = session.get('user_id')
    start_s = request.args.get('start')
    end_s   = request.args.get('end')

    start_dt = _parse_dt(start_s) if start_s else None
    end_dt   = _parse_dt(end_s)   if end_s   else None

    if not start_dt:
        today = get_jst_now().date()
        start_dt = datetime.datetime(today.year, today.month, today.day)
    if not end_dt:
        end_dt = start_dt + datetime.timedelta(days=60)

    # end は当日終わりまで
    end_dt = end_dt.replace(hour=23, minute=59, second=59)

    try:
        conn = get_db()
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
            SELECT id, title, content, start_at, end_at,
                   all_day, event_type, color, location
            FROM my_calendar_events
            WHERE user_id = %s
              AND start_at BETWEEN %s AND %s
            ORDER BY start_at ASC
        """, (user_id, start_dt, end_dt))
        rows = cursor.fetchall()
        events = [_serialize_event(r) for r in rows]

        # ふうこからの外部イベントを統合
        try:
            fuko_events = _fuko_get_calendar_events_for_user(
                user_id, start_dt, end_dt)
            events.extend(fuko_events)
        except Exception as fe:
            logging.warning("range: fuko fetch failed: %s", fe)

        # 開始日時順にソート
        events.sort(key=lambda e: (e.get('start_at') or ''))

        return jsonify({
            'success': True,
            'start':   start_dt.strftime('%Y-%m-%d'),
            'end':     end_dt.strftime('%Y-%m-%d'),
            'events':  events,
        })

    except Exception as e:
        logging.error("api_events_range error: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        if 'conn' in locals() and conn.is_connected():
            cursor.close()
            conn.close()


# ============================================================
# API: 単一イベント取得（編集用）
# ============================================================
@my_calendar_bp.route('/api/event/<int:event_id>', methods=['GET'])
@login_required
def api_event_get(event_id):
    """単一イベント取得"""
    user_id = session.get('user_id')
    try:
        conn = get_db()
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
            SELECT id, title, content, start_at, end_at,
                   all_day, event_type, color, location
            FROM my_calendar_events
            WHERE id = %s AND user_id = %s
        """, (event_id, user_id))
        row = cursor.fetchone()
        if not row:
            return jsonify({'success': False, 'error': 'not found'}), 404
        return jsonify({'success': True, 'event': _serialize_event(row)})

    except Exception as e:
        logging.error("api_event_get error: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        if 'conn' in locals() and conn.is_connected():
            cursor.close()
            conn.close()


# ============================================================
# API: 保存（新規 or 更新）
# ============================================================
@my_calendar_bp.route('/api/event/save', methods=['POST'])
@login_required
def api_event_save():
    """
    イベント保存API。id を指定すれば更新、無ければ新規作成。

    JSON body:
        id          : int (optional)
        title       : str (required)
        content     : str
        start_at    : 'YYYY-MM-DD HH:MM' or 'YYYY-MM-DD'
        end_at      : 同上 (optional)
        all_day     : bool
        event_type  : 'meeting'|'task'|'milestone'|'note'
        color       : str
        location    : str
    """
    user_id = session.get('user_id')
    try:
        data = request.json or {}

        event_id = data.get('id')
        title    = (data.get('title') or '').strip()
        content  = data.get('content') or ''
        all_day  = 1 if data.get('all_day') else 0
        ev_type  = data.get('event_type') or 'note'
        if ev_type not in ('meeting', 'task', 'milestone', 'note'):
            ev_type = 'note'
        color    = (data.get('color') or '').strip()[:20]
        location = (data.get('location') or '').strip()[:200]

        if not title:
            return jsonify({'success': False, 'error': 'タイトルは必須です'}), 400

        start_at = _parse_dt(data.get('start_at'))
        end_at   = _parse_dt(data.get('end_at'))

        if not start_at:
            return jsonify({'success': False, 'error': '開始日時が不正です'}), 400

        # 終日なら時刻を 00:00 に正規化
        if all_day:
            start_at = start_at.replace(hour=0, minute=0, second=0, microsecond=0)
            if end_at:
                end_at = end_at.replace(hour=23, minute=59, second=0, microsecond=0)

        # end < start なら end を None に
        if end_at and end_at < start_at:
            end_at = None

        now = get_jst_now()
        conn = get_db()
        cursor = conn.cursor()

        if event_id:
            # 更新（自分のものだけ）
            cursor.execute("""
                UPDATE my_calendar_events
                SET title=%s, content=%s, start_at=%s, end_at=%s,
                    all_day=%s, event_type=%s, color=%s, location=%s,
                    updated_at=%s
                WHERE id=%s AND user_id=%s
            """, (title, content, start_at, end_at,
                  all_day, ev_type, color, location,
                  now, event_id, user_id))
            if cursor.rowcount == 0:
                conn.rollback()
                return jsonify({'success': False, 'error': '対象が見つかりません'}), 404
        else:
            # 新規
            cursor.execute("""
                INSERT INTO my_calendar_events
                    (user_id, title, content, start_at, end_at,
                     all_day, event_type, color, location,
                     created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (user_id, title, content, start_at, end_at,
                  all_day, ev_type, color, location,
                  now, now))
            event_id = cursor.lastrowid

        conn.commit()
        return jsonify({'success': True, 'id': event_id})

    except Exception as e:
        logging.error("api_event_save error: %s", e)
        if 'conn' in locals():
            try: conn.rollback()
            except Exception: pass
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        if 'conn' in locals() and conn.is_connected():
            cursor.close()
            conn.close()


# ============================================================
# API: 削除
# ============================================================
@my_calendar_bp.route('/api/event/delete/<int:event_id>', methods=['POST'])
@login_required
def api_event_delete(event_id):
    """イベント削除（自分のものだけ）"""
    user_id = session.get('user_id')
    try:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("""
            DELETE FROM my_calendar_events
            WHERE id=%s AND user_id=%s
        """, (event_id, user_id))
        conn.commit()
        if cursor.rowcount == 0:
            return jsonify({'success': False, 'error': '対象が見つかりません'}), 404
        return jsonify({'success': True})

    except Exception as e:
        logging.error("api_event_delete error: %s", e)
        if 'conn' in locals():
            try: conn.rollback()
            except Exception: pass
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        if 'conn' in locals() and conn.is_connected():
            cursor.close()
            conn.close()
