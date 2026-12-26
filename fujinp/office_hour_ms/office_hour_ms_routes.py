"""
オフィスアワー管理システム (Office Hour Management System)
Blueprint定義ファイル - 新プラットフォーム対応版

作成日: 2025-11-14
更新日: 2025-12-12
説明: 教員のオフィスアワー設定・管理、学生の出席意向表明を管理するシステム
変更点: users/features/user_featuresテーブルに対応
"""

import logging
from flask import Blueprint, render_template, request, session, flash, redirect, url_for, jsonify
import mysql.connector
from datetime import datetime, timedelta, timezone, date, time
from functools import wraps
from decorators import login_required
from db import default_db_config
from auth import redirect_to_dashboard

from . import office_hour_ms_bp

# JST定義
JST = timezone(timedelta(hours=+9))


# ユーティリティ関数
def get_user_features(user_id):
    """ユーザーの機能一覧を取得"""
    conn = mysql.connector.connect(**default_db_config)
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute("""
            SELECT f.feature_code
            FROM user_features uf
            JOIN features f ON uf.feature_id = f.id
            WHERE uf.user_id = %s AND f.is_active = 1
        """, (user_id,))
        return [row['feature_code'] for row in cursor.fetchall()]
    finally:
        cursor.close()
        conn.close()

def is_office_hour_manager(user_id):
    """オフィスアワー管理者かどうかを判定"""
    features = get_user_features(user_id)
    return 'office_hour_manager' in features

def is_faculty(user_id):
    """教員かどうかを判定"""
    features = get_user_features(user_id)
    return 'faculty' in features

def is_student(user_id):
    """学生かどうかを判定"""
    features = get_user_features(user_id)
    return 'student' in features

def get_user_fullname(user_id):
    """ユーザーのフルネームを取得"""
    conn = mysql.connector.connect(**default_db_config)
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute("SELECT full_name FROM users WHERE id = %s", (user_id,))
        user = cursor.fetchone()
        return user['full_name'] if user else 'Unknown'
    finally:
        cursor.close()
        conn.close()

def get_active_semesters():
    """有効な学期一覧を取得"""
    conn = mysql.connector.connect(**default_db_config)
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute("""
            SELECT * FROM 学期マスタ
            WHERE 有効フラグ = 1
            ORDER BY 年度 DESC, 学期区分
        """)
        return cursor.fetchall()
    finally:
        cursor.close()
        conn.close()

def get_periods_by_year(year):
    """指定年度の時限マスタを取得"""
    conn = mysql.connector.connect(**default_db_config)
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute("""
            SELECT * FROM 時限マスタ
            WHERE 年度 = %s
            ORDER BY 時限
        """, (year,))
        return cursor.fetchall()
    finally:
        cursor.close()
        conn.close()

def get_weekday_japanese(date_obj):
    """日付から日本語の曜日を取得"""
    weekdays = ['月', '火', '水', '木', '金', '土', '日']
    return weekdays[date_obj.weekday()]

def get_current_semester(semesters):
    """現在の日時を含む学期を取得"""
    if not semesters:
        return None

    current_jst = datetime.now(JST).date()

    # 現在の日時を含む学期を探す
    for semester in semesters:
        start_date = semester['開始日']
        end_date = semester['終了日']

        # date型に変換（必要に応じて）
        if isinstance(start_date, str):
            start_date = datetime.strptime(start_date, '%Y-%m-%d').date()
        if isinstance(end_date, str):
            end_date = datetime.strptime(end_date, '%Y-%m-%d').date()

        if start_date <= current_jst <= end_date:
            return semester['ID']

    # 該当する学期がない場合は最初の学期
    return semesters[0]['ID']

# ==================== メインダッシュボード ====================

@office_hour_ms_bp.route('/')
@login_required
def index():
    """メインダッシュボード - ユーザーの権限に応じてリダイレクト"""
    user_id = session.get('user_id')

    if is_office_hour_manager(user_id):
        return redirect(url_for('office_hour_ms.manager_dashboard'))
    elif is_faculty(user_id):
        return redirect(url_for('office_hour_ms.faculty_dashboard'))
    elif is_student(user_id):
        return redirect(url_for('office_hour_ms.student_dashboard'))
    else:
        return redirect(url_for('office_hour_ms.public_dashboard'))

@office_hour_ms_bp.route('/return_to_fujin')
@login_required
def return_to_fujin():
    """FUJIN-P のダッシュボードへ戻る（利用者の区分に応じた画面へ）"""
    return redirect_to_dashboard()

# ==================== 管理者機能 ====================

@office_hour_ms_bp.route('/manager')
@login_required
def manager_dashboard():
    """管理者ダッシュボード"""
    user_id = session.get('user_id')

    if not is_office_hour_manager(user_id):
        flash('この機能にアクセスする権限がありません。', 'error')
        return redirect(url_for('office_hour_ms.index'))

    fullname = get_user_fullname(user_id)
    semesters = get_active_semesters()

    return render_template('office_hour_ms/manager_dashboard.html',
                         fullname=fullname,
                         semesters=semesters)

@office_hour_ms_bp.route('/manager/semester_list')
@login_required
def manager_semester_list():
    """学期マスタ管理"""
    user_id = session.get('user_id')

    if not is_office_hour_manager(user_id):
        flash('この機能にアクセスする権限がありません。', 'error')
        return redirect(url_for('office_hour_ms.index'))

    conn = mysql.connector.connect(**default_db_config)
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute("""
            SELECT * FROM 学期マスタ
            ORDER BY 年度 DESC, 学期区分
        """)
        semesters = cursor.fetchall()
    finally:
        cursor.close()
        conn.close()

    return render_template('office_hour_ms/manager_semester_list.html',
                         semesters=semesters)

@office_hour_ms_bp.route('/manager/semester/add', methods=['GET', 'POST'])
@login_required
def manager_add_semester():
    """学期追加"""
    user_id = session.get('user_id')

    if not is_office_hour_manager(user_id):
        flash('この機能にアクセスする権限がありません。', 'error')
        return redirect(url_for('office_hour_ms.index'))

    if request.method == 'POST':
        year = int(request.form['year'])
        semester_type = request.form['semester_type']
        start_date = request.form['start_date']
        end_date = request.form['end_date']
        active = int(request.form.get('active', 1))

        semester_name = f"{year}年度{semester_type}"

        conn = mysql.connector.connect(**default_db_config)
        cursor = conn.cursor()
        try:
            current_jst = datetime.now(JST)
            cursor.execute("""
                INSERT INTO 学期マスタ (年度, 学期区分, 学期名, 開始日, 終了日, 有効フラグ, 作成日時)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
            """, (year, semester_type, semester_name, start_date, end_date, active, current_jst))
            conn.commit()
            flash(f'{semester_name}を追加しました。', 'success')
            return redirect(url_for('office_hour_ms.manager_semester_list'))
        except mysql.connector.IntegrityError:
            flash('この年度・学期はすでに登録されています。', 'error')
        except Exception as e:
            flash(f'エラーが発生しました: {str(e)}', 'error')
        finally:
            cursor.close()
            conn.close()

    return render_template('office_hour_ms/manager_add_semester.html')

@office_hour_ms_bp.route('/manager/period_list')
@login_required
def manager_period_list():
    """時限マスタ管理"""
    user_id = session.get('user_id')

    if not is_office_hour_manager(user_id):
        flash('この機能にアクセスする権限がありません。', 'error')
        return redirect(url_for('office_hour_ms.index'))

    # 年度一覧取得
    conn = mysql.connector.connect(**default_db_config)
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute("SELECT DISTINCT 年度 FROM 時限マスタ ORDER BY 年度 DESC")
        years = [row['年度'] for row in cursor.fetchall()]

        # 各年度の時限データ取得
        periods_by_year = {}
        for year in years:
            cursor.execute("""
                SELECT * FROM 時限マスタ
                WHERE 年度 = %s
                ORDER BY 時限
            """, (year,))
            periods_by_year[year] = cursor.fetchall()
    finally:
        cursor.close()
        conn.close()

    return render_template('office_hour_ms/manager_period_list.html',
                         years=years,
                         periods_by_year=periods_by_year)

@office_hour_ms_bp.route('/manager/period/add', methods=['GET', 'POST'])
@login_required
def manager_add_period():
    """時限追加"""
    user_id = session.get('user_id')

    if not is_office_hour_manager(user_id):
        flash('この機能にアクセスする権限がありません。', 'error')
        return redirect(url_for('office_hour_ms.index'))

    if request.method == 'POST':
        year = int(request.form['year'])
        period = int(request.form['period'])
        start_time = request.form['start_time']
        end_time = request.form['end_time']

        conn = mysql.connector.connect(**default_db_config)
        cursor = conn.cursor()
        try:
            current_jst = datetime.now(JST)
            cursor.execute("""
                INSERT INTO 時限マスタ (年度, 時限, 開始時刻, 終了時刻, 作成日時)
                VALUES (%s, %s, %s, %s, %s)
            """, (year, period, start_time, end_time, current_jst))
            conn.commit()
            flash(f'{year}年度 第{period}時限を追加しました。', 'success')
            return redirect(url_for('office_hour_ms.manager_period_list'))
        except mysql.connector.IntegrityError:
            flash('この年度・時限はすでに登録されています。', 'error')
        except Exception as e:
            flash(f'エラーが発生しました: {str(e)}', 'error')
        finally:
            cursor.close()
            conn.close()

    return render_template('office_hour_ms/manager_add_period.html')

@office_hour_ms_bp.route('/manager/faculty_list')
@login_required
def manager_faculty_list():
    """教員一覧表示（学期ごと）"""
    user_id = session.get('user_id')

    if not is_office_hour_manager(user_id):
        flash('この機能にアクセスする権限がありません。', 'error')
        return redirect(url_for('office_hour_ms.index'))

    semester_id = request.args.get('semester_id', type=int)

    semesters = get_active_semesters()

    if not semester_id:
        semester_id = get_current_semester(semesters)

    faculty_list = []
    selected_semester = None

    if semester_id:
        conn = mysql.connector.connect(**default_db_config)
        cursor = conn.cursor(dictionary=True)
        try:
            # 学期情報取得
            cursor.execute("SELECT * FROM 学期マスタ WHERE ID = %s", (semester_id,))
            selected_semester = cursor.fetchone()

            if selected_semester:
                # 教員一覧取得（facultyフィーチャーを持つユーザー）
                cursor.execute("""
                    SELECT DISTINCT u.id, u.full_name as 氏名
                    FROM users u
                    JOIN user_features uf ON u.id = uf.user_id
                    JOIN features f ON uf.feature_id = f.id
                    WHERE f.feature_code = 'faculty'
                        AND f.is_active = 1
                        AND u.is_active = 1
                    ORDER BY u.full_name
                """)
                faculty_members = cursor.fetchall()

                for faculty in faculty_members:
                    # オフィスアワー取得
                    cursor.execute("""
                        SELECT
                            実施日, 曜日, 時限, 開始時刻, 終了時刻,
                            実施方法, 状態, キャンセル理由, 回数, ID
                        FROM オフィスアワー
                        WHERE 教員ユーザID = %s AND 学期名 = %s
                        ORDER BY 実施日, 時限
                    """, (faculty['id'], selected_semester['学期名']))
                    office_hours = cursor.fetchall()

                    # scheduledのみに連番を付与
                    display_number = 1
                    for oh in office_hours:
                        if oh['状態'] == 'scheduled':
                            oh['表示回数'] = display_number
                            display_number += 1
                        else:
                            oh['表示回数'] = None

                    # 出席意向者数を各オフィスアワーについて取得
                    for oh in office_hours:
                        cursor.execute("""
                            SELECT COUNT(*) as count
                            FROM オフィスアワー出席意向
                            WHERE オフィスアワーID = %s AND 取下日時 IS NULL
                        """, (oh['ID'],))
                        count_result = cursor.fetchone()
                        oh['出席意向者数'] = count_result['count'] if count_result else 0

                    scheduled_count = display_number - 1

                    faculty_list.append({
                        'id': faculty['id'],
                        '氏名': faculty['氏名'],
                        'office_hours': office_hours,
                        '開催回数': scheduled_count
                    })
        finally:
            cursor.close()
            conn.close()

    return render_template('office_hour_ms/manager_faculty_list.html',
                         semesters=semesters,
                         selected_semester=selected_semester,
                         faculty_list=faculty_list)


@office_hour_ms_bp.route('/manager/faculty_display_settings')
@login_required
def manager_faculty_display_settings():
    """教員表示設定管理"""
    user_id = session.get('user_id')

    if not is_office_hour_manager(user_id):
        flash('この機能にアクセスする権限がありません。', 'error')
        return redirect(url_for('office_hour_ms.index'))

    semester_id = request.args.get('semester_id', type=int)
    semesters = get_active_semesters()

    if not semester_id:
        semester_id = get_current_semester(semesters)

    selected_semester = None
    faculty_settings = []

    if semester_id:
        conn = mysql.connector.connect(**default_db_config)
        cursor = conn.cursor(dictionary=True)
        try:
            # 学期情報取得
            cursor.execute("SELECT * FROM 学期マスタ WHERE ID = %s", (semester_id,))
            selected_semester = cursor.fetchone()

            if selected_semester:
                # 教員一覧取得（facultyフィーチャーを持つユーザー）
                cursor.execute("""
                    SELECT DISTINCT u.id, u.full_name as 氏名
                    FROM users u
                    JOIN user_features uf ON u.id = uf.user_id
                    JOIN features f ON uf.feature_id = f.id
                    WHERE f.feature_code = 'faculty'
                        AND f.is_active = 1
                        AND u.is_active = 1
                    ORDER BY u.full_name
                """)
                faculty_members = cursor.fetchall()

                # 各教員の表示設定を取得
                for faculty in faculty_members:
                    cursor.execute("""
                        SELECT 表示フラグ, 表示順序
                        FROM オフィスアワー教員表示設定
                        WHERE 教員ユーザID = %s AND 学期名 = %s
                    """, (faculty['id'], selected_semester['学期名']))
                    setting = cursor.fetchone()

                    faculty_settings.append({
                        'id': faculty['id'],
                        '氏名': faculty['氏名'],
                        '表示フラグ': setting['表示フラグ'] if setting else 1,
                        '表示順序': setting['表示順序'] if setting else 0
                    })

                # 表示順序でソート
                faculty_settings.sort(key=lambda x: (x['表示順序'], x['氏名']))
        finally:
            cursor.close()
            conn.close()

    return render_template('office_hour_ms/manager_faculty_display_settings.html',
                         semesters=semesters,
                         selected_semester=selected_semester,
                         faculty_settings=faculty_settings)

@office_hour_ms_bp.route('/manager/faculty_display_settings/update', methods=['POST'])
@login_required
def manager_update_faculty_display_settings():
    """教員表示設定更新"""
    user_id = session.get('user_id')

    if not is_office_hour_manager(user_id):
        return jsonify({'success': False, 'error': '権限がありません'}), 403

    try:
        data = request.get_json()
        semester_name = data['semester_name']
        faculty_id = data['faculty_id']
        display_flag = data['display_flag']
        display_order = data['display_order']

        conn = mysql.connector.connect(**default_db_config)
        cursor = conn.cursor()
        try:
            current_jst = datetime.now(JST)

            # 既存設定をチェック
            cursor.execute("""
                SELECT ID FROM オフィスアワー教員表示設定
                WHERE 教員ユーザID = %s AND 学期名 = %s
            """, (faculty_id, semester_name))
            existing = cursor.fetchone()

            if existing:
                # 更新
                cursor.execute("""
                    UPDATE オフィスアワー教員表示設定
                    SET 表示フラグ = %s, 表示順序 = %s, 更新日時 = %s
                    WHERE 教員ユーザID = %s AND 学期名 = %s
                """, (display_flag, display_order, current_jst, faculty_id, semester_name))
            else:
                # 新規作成
                cursor.execute("""
                    INSERT INTO オフィスアワー教員表示設定
                    (教員ユーザID, 学期名, 表示フラグ, 表示順序, 作成日時, 更新日時)
                    VALUES (%s, %s, %s, %s, %s, %s)
                """, (faculty_id, semester_name, display_flag, display_order, current_jst, current_jst))

            conn.commit()
            return jsonify({'success': True, 'message': '設定を更新しました'})
        finally:
            cursor.close()
            conn.close()
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

# ==================== 教員機能 ====================

@office_hour_ms_bp.route('/faculty')
@login_required
def faculty_dashboard():
    """教員ダッシュボード"""
    user_id = session.get('user_id')

    if not is_faculty(user_id):
        flash('この機能は教員のみがアクセスできます。', 'error')
        return redirect(url_for('office_hour_ms.index'))

    fullname = get_user_fullname(user_id)
    semesters = get_active_semesters()

    return render_template('office_hour_ms/faculty_dashboard.html',
                         fullname=fullname,
                         semesters=semesters)

@office_hour_ms_bp.route('/faculty/calendar')
@login_required
def faculty_calendar():
    """教員カレンダー表示・オフィスアワー設定"""
    user_id = session.get('user_id')

    if not is_faculty(user_id):
        flash('この機能は教員のみがアクセスできます。', 'error')
        return redirect(url_for('office_hour_ms.index'))

    semester_id = request.args.get('semester_id', type=int)

    semesters = get_active_semesters()

    if not semester_id:
        semester_id = get_current_semester(semesters)

    selected_semester = None
    periods = []
    office_hours = []
    calendar_data = []
    scheduled_count = 0

    if semester_id:
        conn = mysql.connector.connect(**default_db_config)
        cursor = conn.cursor(dictionary=True)
        try:
            # 学期情報取得
            cursor.execute("SELECT * FROM 学期マスタ WHERE ID = %s", (semester_id,))
            selected_semester = cursor.fetchone()

            if selected_semester:
                # 時限マスタ取得
                periods = get_periods_by_year(selected_semester['年度'])

                # オフィスアワー取得
                cursor.execute("""
                    SELECT * FROM オフィスアワー
                    WHERE 教員ユーザID = %s AND 学期名 = %s
                    ORDER BY 実施日, 時限
                """, (user_id, selected_semester['学期名']))
                office_hours = cursor.fetchall()

                # scheduledのみに連番を付与
                display_number = 1
                for oh in office_hours:
                    if oh['状態'] == 'scheduled':
                        oh['表示回数'] = display_number
                        display_number += 1
                    else:
                        oh['表示回数'] = None

                scheduled_count = display_number - 1

                # 各オフィスアワーの出席意向者数を取得
                for oh in office_hours:
                    cursor.execute("""
                        SELECT COUNT(*) as count
                        FROM オフィスアワー出席意向
                        WHERE オフィスアワーID = %s AND 取下日時 IS NULL
                    """, (oh['ID'],))
                    count_result = cursor.fetchone()
                    oh['出席意向者数'] = count_result['count'] if count_result else 0

                # カレンダーデータ生成
                start_date = datetime.strptime(str(selected_semester['開始日']), '%Y-%m-%d').date()
                end_date = datetime.strptime(str(selected_semester['終了日']), '%Y-%m-%d').date()

                current_date = start_date
                while current_date <= end_date:
                    if current_date.weekday() < 5:  # 月-金のみ
                        calendar_data.append({
                            'date': current_date,
                            'weekday': get_weekday_japanese(current_date)
                        })
                    current_date += timedelta(days=1)
        finally:
            cursor.close()
            conn.close()

    return render_template('office_hour_ms/faculty_calendar.html',
                         semesters=semesters,
                         selected_semester=selected_semester,
                         periods=periods,
                         office_hours=office_hours,
                         scheduled_count=scheduled_count,
                         calendar_data=calendar_data)


@office_hour_ms_bp.route('/faculty/office_hour/add', methods=['POST'])
@login_required
def faculty_add_office_hour():
    """オフィスアワー追加（回数自動採番版）"""
    user_id = session.get('user_id')

    if not is_faculty(user_id):
        return jsonify({'success': False, 'error': '権限がありません'}), 403

    try:
        data = request.get_json()
        semester_name = data['semester_name']
        year = int(data['year'])
        # ★session_numberはフロントから受け取らない
        date_str = data['date']
        period = int(data['period'])
        method = data.get('method', '')

        # 日付チェック: 1週間以上先かどうか
        office_date = datetime.strptime(date_str, '%Y-%m-%d').date()
        today = datetime.now(JST).date()
        days_ahead = (office_date - today).days

        if days_ahead < 7:
            return jsonify({'success': False, 'error': 'オフィスアワーは1週間以上先の日付に設定する必要があります'}), 400

        conn = mysql.connector.connect(**default_db_config)
        cursor = conn.cursor(dictionary=True)
        try:
            # ★★★ 回数を自動計算（scheduled のみカウント） ★★★
            cursor.execute("""
                SELECT COUNT(*) as count
                FROM オフィスアワー
                WHERE 教員ユーザID = %s
                  AND 学期名 = %s
                  AND 状態 = 'scheduled'
            """, (user_id, semester_name))

            count_result = cursor.fetchone()
            session_number = count_result['count'] + 1  # 次の回数

            # 時限情報取得
            cursor.execute("""
                SELECT 開始時刻, 終了時刻 FROM 時限マスタ
                WHERE 年度 = %s AND 時限 = %s
            """, (year, period))
            period_info = cursor.fetchone()

            if not period_info:
                return jsonify({'success': False, 'error': '時限情報が見つかりません'}), 400

            # 曜日取得
            weekday = get_weekday_japanese(office_date)
            current_jst = datetime.now(JST)

            cursor.execute("""
                INSERT INTO オフィスアワー (
                    教員ユーザID, 学期名, 年度, 回数, 実施日, 曜日, 時限,
                    開始時刻, 終了時刻, 実施方法, 状態, 作成日時, 更新日時
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'scheduled', %s, %s)
            """, (user_id, semester_name, year, session_number, date_str, weekday, period,
                  period_info['開始時刻'], period_info['終了時刻'], method, current_jst, current_jst))
            conn.commit()

            return jsonify({
                'success': True,
                'message': f'第{session_number}回オフィスアワーを追加しました',
                'session_number': session_number  # フロントに返す
            })
        finally:
            cursor.close()
            conn.close()
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

@office_hour_ms_bp.route('/faculty/office_hour/update', methods=['POST'])
@login_required
def faculty_update_office_hour():
    """オフィスアワー更新"""
    user_id = session.get('user_id')

    if not is_faculty(user_id):
        return jsonify({'success': False, 'error': '権限がありません'}), 403

    try:
        data = request.get_json()
        oh_id = data.get('oh_id')

        conn = mysql.connector.connect(**default_db_config)
        cursor = conn.cursor(dictionary=True)
        try:
            # 既存データ確認
            cursor.execute("""
                SELECT * FROM オフィスアワー
                WHERE ID = %s AND 教員ユーザID = %s
            """, (oh_id, user_id))
            office_hour = cursor.fetchone()

            if not office_hour:
                return jsonify({'success': False, 'error': 'オフィスアワーが見つかりません'}), 404

            # 日付チェック
            office_date = office_hour['実施日']
            today = datetime.now(JST).date()
            days_ahead = (office_date - today).days

            if days_ahead < 7:
                return jsonify({'success': False, 'error': '1週間以内のオフィスアワーは変更できません'}), 400

            # 更新処理
            if 'new_date' in data and 'new_period' in data:
                new_date_str = data['new_date']
                new_period = int(data['new_period'])
                new_method = data.get('new_method', office_hour['実施方法'])

                # 新しい日付チェック
                new_office_date = datetime.strptime(new_date_str, '%Y-%m-%d').date()
                new_days_ahead = (new_office_date - today).days

                if new_days_ahead < 7:
                    return jsonify({'success': False, 'error': '新しい日付は1週間以上先に設定する必要があります'}), 400

                # 時限情報取得
                cursor.execute("""
                    SELECT 開始時刻, 終了時刻 FROM 時限マスタ
                    WHERE 年度 = %s AND 時限 = %s
                """, (office_hour['年度'], new_period))
                period_info = cursor.fetchone()

                if not period_info:
                    return jsonify({'success': False, 'error': '時限情報が見つかりません'}), 400

                weekday = get_weekday_japanese(new_office_date)
                current_jst = datetime.now(JST)

                cursor.execute("""
                    UPDATE オフィスアワー SET
                    実施日 = %s, 曜日 = %s, 時限 = %s,
                    開始時刻 = %s, 終了時刻 = %s, 実施方法 = %s,
                    更新日時 = %s
                    WHERE ID = %s
                """, (new_date_str, weekday, new_period,
                      period_info['開始時刻'], period_info['終了時刻'], new_method,
                      current_jst, oh_id))
                conn.commit()

                return jsonify({'success': True, 'message': 'オフィスアワーを更新しました'})

            # 実施方法のみ更新
            elif 'method' in data:
                current_jst = datetime.now(JST)
                cursor.execute("""
                    UPDATE オフィスアワー SET
                    実施方法 = %s, 更新日時 = %s
                    WHERE ID = %s
                """, (data['method'], current_jst, oh_id))
                conn.commit()

                return jsonify({'success': True, 'message': '実施方法を更新しました'})

        finally:
            cursor.close()
            conn.close()
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

@office_hour_ms_bp.route('/faculty/office_hour/cancel/<int:oh_id>', methods=['POST'])
@login_required
def faculty_cancel_office_hour(oh_id):
    """オフィスアワーキャンセル"""
    user_id = session.get('user_id')

    if not is_faculty(user_id):
        return jsonify({'success': False, 'error': '権限がありません'}), 403

    try:
        data = request.get_json()
        reason = data.get('reason', '')

        conn = mysql.connector.connect(**default_db_config)
        cursor = conn.cursor(dictionary=True)
        try:
            # 既存データ確認
            cursor.execute("""
                SELECT * FROM オフィスアワー
                WHERE ID = %s AND 教員ユーザID = %s
            """, (oh_id, user_id))
            office_hour = cursor.fetchone()

            if not office_hour:
                return jsonify({'success': False, 'error': 'オフィスアワーが見つかりません'}), 404

            # キャンセル処理
            current_jst = datetime.now(JST)
            cursor.execute("""
                UPDATE オフィスアワー SET
                状態 = 'cancelled', キャンセル理由 = %s, 更新日時 = %s
                WHERE ID = %s
            """, (reason, current_jst, oh_id))
            conn.commit()

            return jsonify({'success': True, 'message': 'オフィスアワーをキャンセルしました'})
        finally:
            cursor.close()
            conn.close()
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

# ==================== 学生機能 ====================

@office_hour_ms_bp.route('/student')
@login_required
def student_dashboard():
    """学生ダッシュボード"""
    user_id = session.get('user_id')

    if not is_student(user_id):
        flash('この機能は学生のみがアクセスできます。', 'error')
        return redirect(url_for('office_hour_ms.index'))

    fullname = get_user_fullname(user_id)
    semesters = get_active_semesters()

    return render_template('office_hour_ms/student_dashboard.html',
                         fullname=fullname,
                         semesters=semesters)

@office_hour_ms_bp.route('/student/office_hours')
@login_required
def student_office_hours():
    """学生用オフィスアワー一覧"""
    user_id = session.get('user_id')

    if not is_student(user_id):
        flash('この機能は学生のみがアクセスできます。', 'error')
        return redirect(url_for('office_hour_ms.index'))

    semester_id = request.args.get('semester_id', type=int)

    semesters = get_active_semesters()

    if not semester_id:
        semester_id = get_current_semester(semesters)

    selected_semester = None
    faculty_list = []

    if semester_id:
        conn = mysql.connector.connect(**default_db_config)
        cursor = conn.cursor(dictionary=True)
        try:
            # 学期情報取得
            cursor.execute("SELECT * FROM 学期マスタ WHERE ID = %s", (semester_id,))
            selected_semester = cursor.fetchone()

            if selected_semester:
                # 教員一覧取得（facultyフィーチャーを持つユーザー、表示設定を考慮）
                cursor.execute("""
                    SELECT DISTINCT u.id, u.full_name as 氏名
                    FROM users u
                    JOIN user_features uf ON u.id = uf.user_id
                    JOIN features f ON uf.feature_id = f.id
                    LEFT JOIN オフィスアワー教員表示設定 ds
                        ON u.id = ds.教員ユーザID AND ds.学期名 = %s
                    WHERE f.feature_code = 'faculty'
                        AND f.is_active = 1
                        AND u.is_active = 1
                        AND COALESCE(ds.表示フラグ, 1) = 1
                    ORDER BY COALESCE(ds.表示順序, 999), u.full_name
                """, (selected_semester['学期名'],))
                faculty_members = cursor.fetchall()

                for faculty in faculty_members:
                    cursor.execute("""
                        SELECT * FROM オフィスアワー
                        WHERE 教員ユーザID = %s AND 学期名 = %s
                        ORDER BY 実施日, 時限
                    """, (faculty['id'], selected_semester['学期名']))
                    office_hours = cursor.fetchall()

                    # scheduledのみに連番を付与
                    display_number = 1
                    for oh in office_hours:
                        if oh['状態'] == 'scheduled':
                            oh['表示回数'] = display_number
                            display_number += 1
                        else:
                            oh['表示回数'] = None

                    # 各オフィスアワーの出席意向状況を取得
                    for oh in office_hours:
                        # 出席意向者数
                        cursor.execute("""
                            SELECT COUNT(*) as count
                            FROM オフィスアワー出席意向
                            WHERE オフィスアワーID = %s AND 取下日時 IS NULL
                        """, (oh['ID'],))
                        count_result = cursor.fetchone()
                        oh['出席意向者数'] = count_result['count'] if count_result else 0

                        # 自分の意向表明状況
                        cursor.execute("""
                            SELECT ID FROM オフィスアワー出席意向
                            WHERE オフィスアワーID = %s AND 学生ユーザID = %s AND 取下日時 IS NULL
                        """, (oh['ID'], user_id))
                        oh['自分の意向表明'] = cursor.fetchone() is not None

                    faculty_list.append({
                        'id': faculty['id'],
                        '氏名': faculty['氏名'],
                        'office_hours': office_hours
                    })
        finally:
            cursor.close()
            conn.close()

    return render_template('office_hour_ms/student_office_hours.html',
                         semesters=semesters,
                         selected_semester=selected_semester,
                         faculty_list=faculty_list)


@office_hour_ms_bp.route('/student/attendance/add/<int:oh_id>', methods=['POST'])
@login_required
def student_add_attendance(oh_id):
    """出席意向表明"""
    user_id = session.get('user_id')

    if not is_student(user_id):
        return jsonify({'success': False, 'error': '権限がありません'}), 403

    try:
        conn = mysql.connector.connect(**default_db_config)
        cursor = conn.cursor(dictionary=True)
        try:
            # 既に表明済みかチェック
            cursor.execute("""
                SELECT ID FROM オフィスアワー出席意向
                WHERE オフィスアワーID = %s AND 学生ユーザID = %s AND 取下日時 IS NULL
            """, (oh_id, user_id))

            if cursor.fetchone():
                return jsonify({'success': False, 'error': '既に出席意向を表明しています'}), 400

            current_jst = datetime.now(JST)
            cursor.execute("""
                INSERT INTO オフィスアワー出席意向 (オフィスアワーID, 学生ユーザID, 表明日時)
                VALUES (%s, %s, %s)
            """, (oh_id, user_id, current_jst))
            conn.commit()

            return jsonify({'success': True, 'message': '出席意向を表明しました'})
        finally:
            cursor.close()
            conn.close()
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

@office_hour_ms_bp.route('/student/attendance/remove/<int:oh_id>', methods=['POST'])
@login_required
def student_remove_attendance(oh_id):
    """出席意向取り下げ"""
    user_id = session.get('user_id')

    if not is_student(user_id):
        return jsonify({'success': False, 'error': '権限がありません'}), 403

    try:
        conn = mysql.connector.connect(**default_db_config)
        cursor = conn.cursor(dictionary=True)
        try:
            current_jst = datetime.now(JST)
            cursor.execute("""
                UPDATE オフィスアワー出席意向
                SET 取下日時 = %s
                WHERE オフィスアワーID = %s AND 学生ユーザID = %s AND 取下日時 IS NULL
            """, (current_jst, oh_id, user_id))

            if cursor.rowcount == 0:
                return jsonify({'success': False, 'error': '出席意向が見つかりません'}), 404

            conn.commit()
            return jsonify({'success': True, 'message': '出席意向を取り下げました'})
        finally:
            cursor.close()
            conn.close()
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

# ==================== 一般ユーザー機能 ====================

@office_hour_ms_bp.route('/public')
@login_required
def public_dashboard():
    """一般ユーザーダッシュボード"""
    user_id = session.get('user_id')
    fullname = get_user_fullname(user_id)
    semesters = get_active_semesters()

    return render_template('office_hour_ms/public_dashboard.html',
                         fullname=fullname,
                         semesters=semesters)

@office_hour_ms_bp.route('/public/office_hours')
@login_required
def public_office_hours():
    """一般ユーザー用オフィスアワー一覧（出席意向表明なし）"""
    semester_id = request.args.get('semester_id', type=int)

    semesters = get_active_semesters()

    if not semester_id:
        semester_id = get_current_semester(semesters)

    selected_semester = None
    faculty_list = []

    if semester_id:
        conn = mysql.connector.connect(**default_db_config)
        cursor = conn.cursor(dictionary=True)
        try:
            # 学期情報取得
            cursor.execute("SELECT * FROM 学期マスタ WHERE ID = %s", (semester_id,))
            selected_semester = cursor.fetchone()

            if selected_semester:
                # 教員一覧取得（facultyフィーチャーを持つユーザー、表示設定を考慮）
                cursor.execute("""
                    SELECT DISTINCT u.id, u.full_name as 氏名
                    FROM users u
                    JOIN user_features uf ON u.id = uf.user_id
                    JOIN features f ON uf.feature_id = f.id
                    LEFT JOIN オフィスアワー教員表示設定 ds
                        ON u.id = ds.教員ユーザID AND ds.学期名 = %s
                    WHERE f.feature_code = 'faculty'
                        AND f.is_active = 1
                        AND u.is_active = 1
                        AND COALESCE(ds.表示フラグ, 1) = 1
                    ORDER BY COALESCE(ds.表示順序, 999), u.full_name
                """, (selected_semester['学期名'],))
                faculty_members = cursor.fetchall()

                for faculty in faculty_members:
                    cursor.execute("""
                        SELECT * FROM オフィスアワー
                        WHERE 教員ユーザID = %s AND 学期名 = %s
                        ORDER BY 実施日, 時限
                    """, (faculty['id'], selected_semester['学期名']))
                    office_hours = cursor.fetchall()

                    # scheduledのみに連番を付与
                    display_number = 1
                    for oh in office_hours:
                        if oh['状態'] == 'scheduled':
                            oh['表示回数'] = display_number
                            display_number += 1
                        else:
                            oh['表示回数'] = None

                    # 各オフィスアワーの出席意向者数を取得
                    for oh in office_hours:
                        cursor.execute("""
                            SELECT COUNT(*) as count
                            FROM オフィスアワー出席意向
                            WHERE オフィスアワーID = %s AND 取下日時 IS NULL
                        """, (oh['ID'],))
                        count_result = cursor.fetchone()
                        oh['出席意向者数'] = count_result['count'] if count_result else 0

                    faculty_list.append({
                        'id': faculty['id'],
                        '氏名': faculty['氏名'],
                        'office_hours': office_hours
                    })
        finally:
            cursor.close()
            conn.close()

    return render_template('office_hour_ms/public_office_hours.html',
                         semesters=semesters,
                         selected_semester=selected_semester,
                         faculty_list=faculty_list)
