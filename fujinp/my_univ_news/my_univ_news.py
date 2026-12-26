from flask import Flask, Blueprint, render_template, request, jsonify, abort, Response, stream_with_context, session
from flask import redirect, send_file, url_for
import requests
from bs4 import BeautifulSoup
import datetime
import pytz
import mysql.connector
from db import DatabaseConfig
import re
import logging
import time
from urllib.parse import urljoin, urlparse
import threading
import queue
import hashlib
import os, mimetypes
from pathlib import Path
from config import Config
import zipfile
import io
from fujinp.my_univ_news.drive_news_helper import upload_html_to_drive, get_or_create_news_folder, get_drive_credentials
from googleapiclient.discovery import build
from .salvage_helper import salvage_html, delete_drive_file
from auth import redirect_to_dashboard
from decorators import login_required


# Logging configuration
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[logging.StreamHandler()]
)
logger = logging.getLogger('news_scraper')

# Blueprint configuration
my_univ_news_bp = Blueprint('my_univ_news', __name__, url_prefix='/my_univ_news',
    template_folder='templates')

# Scraping configuration
BASE_URL = "https://www.fukuchiyama.ac.jp/"
NEWS_URL = "https://www.fukuchiyama.ac.jp/news/"
SCRAPE_DELAY = 1  # Delay between scraping requests (seconds)

_UPLOAD_BASE = getattr(Config, 'UPLOAD_BASE_DIR', None) or os.path.expanduser('~')
_SITE_URL    = getattr(Config, 'BASE_URL', '') or ''
STATIC_IMAGES_DIR = f"{_UPLOAD_BASE}/fujinp/my_univ_news/static/images"
STATIC_IMAGES_URL = f"{_SITE_URL}/my_univ_news/static/images"
ARTICLE_DELAY = 0.5

try:
    Path(STATIC_IMAGES_DIR).mkdir(parents=True, exist_ok=True)
except Exception as _e:
    logging.warning("my_univ_news: 画像ディレクトリを作れません: %s", _e)

# ======================================================
# テーブル名定数（スキーマ修飾なし・fujinp DB内）
# ======================================================
TBL_SCRAPE_INDEX    = "scrape_index"
TBL_NEWS_ARTICLES   = "news_articles"
TBL_NEWS_CATEGORIES = "news_categories"

# Background processing queue
task_queue = queue.Queue()
task_results = {}
current_task_id = 0
task_lock = threading.Lock()


# ======================================================
# DB接続（fujinp DB）
# ======================================================
def get_db_connection():
    """fujinp DBへの接続を返す"""
    return mysql.connector.connect(**DatabaseConfig.fujinp())


# ======================================================
# ユーティリティ
# ======================================================

def get_jst_now():
    jst = pytz.timezone('Asia/Tokyo')
    return datetime.datetime.now(jst)

def format_date(value, format_str):
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.strftime(format_str)
    elif isinstance(value, str):
        return value
    else:
        return str(value)

def is_admin():
    user_id = session.get('user_id')
    conn = mysql.connector.connect(**DatabaseConfig.default())
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT id, category FROM users WHERE id = %s", (user_id,))
    user = cursor.fetchone()
    cursor.close()
    conn.close()
    if not user:
        return False
    return user['category'] in ['admin']

def admin_required(f):
    """取得・削除・初期化などの操作は admin に限る（閲覧は login_required のまま）"""
    from functools import wraps
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not is_admin():
            return jsonify({'status': 'error', 'message': 'この操作は管理者のみ実行できます'}), 403
        return f(*args, **kwargs)
    return wrapper


def extract_news_id(url):
    pattern = r'/news/(\d+)/'
    match = re.search(pattern, url)
    if match:
        return match.group(1)
    return None

def convert_category_to_code(category_text):
    category_map = {
        "重要なお知らせ": "important",
        "お知らせ": "notice",
        "レポート": "report",
        "入札・公募": "bid",
        "採用情報": "recruit",
        "入学者選抜": "admission"
    }
    return category_map.get(category_text, "other")


# ======================================================
# テーブル作成
# ======================================================

def setup_database_tables():
    """Create necessary database tables if they don't exist"""
    conn = cursor = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        cursor.execute(
            f"CREATE TABLE IF NOT EXISTS `{TBL_SCRAPE_INDEX}` ("
            "  year INT NOT NULL,"
            "  month INT NOT NULL,"
            "  page INT NOT NULL,"
            "  url VARCHAR(255) NOT NULL,"
            "  status VARCHAR(20) DEFAULT 'pending',"
            "  note TEXT,"
            "  created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,"
            "  updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,"
            "  PRIMARY KEY (year, month, page)"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
        )

        cursor.execute(
            f"CREATE TABLE IF NOT EXISTS `{TBL_NEWS_ARTICLES}` ("
            "  id VARCHAR(20) PRIMARY KEY,"
            "  title VARCHAR(255) NOT NULL,"
            "  date VARCHAR(20) NOT NULL,"
            "  url VARCHAR(255) NOT NULL,"
            "  is_important BOOLEAN DEFAULT FALSE,"
            "  drive_url TEXT,"
            "  created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,"
            "  updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
        )

        cursor.execute(
            f"CREATE TABLE IF NOT EXISTS `{TBL_NEWS_CATEGORIES}` ("
            "  id INT AUTO_INCREMENT PRIMARY KEY,"
            "  news_id VARCHAR(20) NOT NULL,"
            "  category_text VARCHAR(50) NOT NULL,"
            "  category_code VARCHAR(20) NOT NULL,"
            f"  FOREIGN KEY (news_id) REFERENCES `{TBL_NEWS_ARTICLES}`(id) ON DELETE CASCADE"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
        )

        conn.commit()
        logger.info("Database tables setup complete")

    except Exception as e:
        logger.error(f"Database setup error: {e}")
        if conn:
            conn.rollback()
    finally:
        if cursor: cursor.close()
        if conn:   conn.close()


# ======================================================
# インデックス生成
# ======================================================

def generate_scrape_index(start_year=2016, start_month=4,
                          end_year=None, end_month=None):
    """
    指定期間のスクレイピングインデックスを生成する（差分追加版）。
    既にインデックス済みのエントリは INSERT IGNORE で保持される。
    """
    conn = cursor = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        now = get_jst_now()
        if end_year is None:
            end_year = now.year
        if end_month is None:
            end_month = now.month

        total_entries = 0

        for year in range(start_year, end_year + 1):
            for month in range(1, 13):
                if year == start_year and month < start_month:
                    continue
                if year == end_year and month > end_month:
                    continue

                base_url = f"https://www.fukuchiyama.ac.jp/news/date/{year}/{month:02d}/"

                try:
                    logger.info(f"月別ページの確認: {base_url}")
                    response = requests.get(base_url, timeout=10)

                    if response.status_code != 200:
                        logger.warning(f"ページが見つかりません: {base_url} ({response.status_code})")
                        continue

                    soup = BeautifulSoup(response.text, 'html.parser')

                    cursor.execute(
                        f"INSERT IGNORE INTO `{TBL_SCRAPE_INDEX}` "
                        "(year, month, page, url, status) VALUES (%s, %s, %s, %s, %s)",
                        (year, month, 1, base_url, 'pending')
                    )
                    total_entries += cursor.rowcount

                    max_page = 1
                    pagination = soup.find('div', class_='wp-pagenavi')
                    if pagination:
                        for link in pagination.find_all('a'):
                            page_text = link.text.strip()
                            if page_text.isdigit():
                                max_page = max(max_page, int(page_text))
                            if 'last' in link.get('class', []):
                                href = link.get('href', '')
                                m = re.search(r'/page/(\d+)/', href)
                                if m:
                                    max_page = max(max_page, int(m.group(1)))

                    for page in range(2, max_page + 1):
                        page_url = f"{base_url}page/{page}/"
                        cursor.execute(
                            f"INSERT IGNORE INTO `{TBL_SCRAPE_INDEX}` "
                            "(year, month, page, url, status) VALUES (%s, %s, %s, %s, %s)",
                            (year, month, page, page_url, 'pending')
                        )
                        total_entries += cursor.rowcount

                    logger.info(f"{year}年{month}月: {max_page}ページ確認")
                    time.sleep(SCRAPE_DELAY)

                except Exception as e:
                    logger.error(f"{year}年{month}月の確認中にエラー: {e}")
                    cursor.execute(
                        f"INSERT IGNORE INTO `{TBL_SCRAPE_INDEX}` "
                        "(year, month, page, url, status) VALUES (%s, %s, %s, %s, %s)",
                        (year, month, 1, base_url, 'pending')
                    )
                    total_entries += cursor.rowcount

        conn.commit()
        logger.info(f"スクレイプインデックス追加完了: {total_entries}件追加")
        return {
            "status": "success",
            "message": f"インデックスを追加しました（新規: {total_entries}件）",
            "data": {"added": total_entries}
        }

    except Exception as e:
        logger.error(f"インデックス生成中にエラー: {e}")
        if conn:
            conn.rollback()
        return {"status": "error", "message": f"インデックス生成中にエラー: {str(e)}"}
    finally:
        if cursor: cursor.close()
        if conn:   conn.close()


def update_scrape_index_entry(year, month, page, url, status):
    """Update a single scrape index entry"""
    conn = cursor = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            f"UPDATE `{TBL_SCRAPE_INDEX}` SET url = %s, status = %s "
            "WHERE year = %s AND month = %s AND page = %s",
            (url, status, year, month, page)
        )
        conn.commit()
        return {"status": "success", "message": f"Updated entry for {year}-{month:02d} page {page}"}
    except Exception as e:
        logger.error(f"Error updating scrape index entry: {e}")
        if conn: conn.rollback()
        return {"status": "error", "message": f"Error updating entry: {str(e)}"}
    finally:
        if cursor: cursor.close()
        if conn:   conn.close()


def get_scrape_index_entries():
    """Get all entries from the scrape_index table"""
    conn = cursor = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        cursor.execute(
            f"SELECT year, month, page, url, status FROM `{TBL_SCRAPE_INDEX}` "
            "ORDER BY year DESC, month DESC, page ASC"
        )
        return cursor.fetchall()
    except Exception as e:
        logger.error(f"Error fetching scrape index: {e}")
        return []
    finally:
        if cursor: cursor.close()
        if conn:   conn.close()


# ======================================================
# ニュース取得
# ======================================================

# ======================================================
# 修正版: get_all_news_from_db（N+1解消 + ページネーション）
# ======================================================

def get_all_news_from_db(category=None, important_only=False, sort_order='desc',
                          page=1, per_page=100):
    """
    N+1クエリを解消（JOINで一括取得）し、ページネーションを追加。
    戻り値: (news_list, total_count)
    """
    conn = cursor = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)

        # ---- WHERE句の組み立て ----
        where_clauses = []
        params = []

        if category:
            where_clauses.append(
                f"EXISTS (SELECT 1 FROM `{TBL_NEWS_CATEGORIES}` c "
                "WHERE c.news_id = n.id AND c.category_code = %s)"
            )
            params.append(category)
        if important_only:
            where_clauses.append("n.is_important = 1")

        where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
        order_sql = "ASC" if sort_order == "asc" else "DESC"

        # ---- 総件数（ページネーション用） ----
        cursor.execute(
            f"SELECT COUNT(*) AS cnt FROM `{TBL_NEWS_ARTICLES}` n {where_sql}",
            params
        )
        total_count = cursor.fetchone()['cnt']

        # ---- ページネーション ----
        offset = (page - 1) * per_page

        # ---- メインクエリ（カテゴリをGROUP_CONCATで一括取得） ----
        main_query = f"""
            SELECT
                n.id, n.title, n.date, n.url, n.is_important,
                GROUP_CONCAT(
                    CONCAT(c.category_text, '|', c.category_code)
                    ORDER BY c.id SEPARATOR '##'
                ) AS cat_raw
            FROM `{TBL_NEWS_ARTICLES}` n
            LEFT JOIN `{TBL_NEWS_CATEGORIES}` c ON c.news_id = n.id
            {where_sql}
            GROUP BY n.id, n.title, n.date, n.url, n.is_important
            ORDER BY n.date {order_sql}, n.id {order_sql}
            LIMIT %s OFFSET %s
        """
        cursor.execute(main_query, params + [per_page, offset])
        rows = cursor.fetchall()

        # ---- カテゴリの展開 ----
        news_items = []
        for row in rows:
            cats = []
            if row['cat_raw']:
                for part in row['cat_raw'].split('##'):
                    text, code = part.split('|', 1)
                    cats.append({'text': text, 'code': code})
            news_items.append({
                'id':         row['id'],
                'title':      row['title'],
                'date':       row['date'],
                'url':        row['url'],
                'important':  bool(row['is_important']),
                'categories': cats
            })

        logger.info(
            f"Retrieved {len(news_items)}/{total_count} news items "
            f"(page={page}, per_page={per_page}, sort={sort_order})"
        )
        return news_items, total_count

    except Exception as e:
        logger.error(f"Error fetching news from database: {e}")
        return [], 0
    finally:
        if cursor: cursor.close()
        if conn:   conn.close()



# ======================================================
# HTMLパース＆DB保存
# ======================================================

def parse_news_page(html_text, year, month, page, url):
    """
    html5lib パーサで DOM を修復し、ニュース一覧を抽出して DB に保存する。
    """
    conn = cursor = None
    try:
        soup = BeautifulSoup(html_text, 'html5lib')

        selector = "#container section#main section.contents ul.list"
        list_ul = soup.select_one(selector)
        if not list_ul:
            raise RuntimeError(f"ニュースリストが見つかりません（{selector}）")

        seen = set()
        items = []
        for title_div in list_ul.select('div.title'):
            li = title_div.find_parent('li')
            if not li or li in seen:
                continue
            seen.add(li)
            items.append(li)
        logger.info(f"抽出対象の<li>が {len(items)} 件見つかりました")

        conn   = get_db_connection()
        cursor = conn.cursor(dictionary=True)

        inserted = updated = 0

        for li in items:
            important = 'important' in li.get('class', [])

            a = li.select_one('div.title a')
            if not a or not a.has_attr('href'):
                logger.warning("タイトルリンクが不正: %s", li)
                continue
            title    = a.get_text(strip=True)
            news_url = a['href']

            ds = li.select_one('div.data span.time')
            date = ds.get_text(strip=True) if ds else ""

            cats = []
            for cli in li.select('div.data ul.cat li'):
                text = cli.get_text(strip=True)
                cats.append((text, convert_category_to_code(text)))
            if not cats:
                cats.append(("カテゴリ不明", "unknown"))

            nid = extract_news_id(news_url)
            if not nid:
                nid = hashlib.md5(news_url.encode('utf-8')).hexdigest()[:10]

            cursor.execute(
                f"SELECT id FROM `{TBL_NEWS_ARTICLES}` WHERE id = %s", (nid,)
            )
            if cursor.fetchone():
                cursor.execute(
                    f"UPDATE `{TBL_NEWS_ARTICLES}` "
                    "SET title=%s, date=%s, url=%s, is_important=%s WHERE id=%s",
                    (title, date, news_url, important, nid)
                )
                updated += 1
            else:
                cursor.execute(
                    f"INSERT INTO `{TBL_NEWS_ARTICLES}` (id, title, date, url, is_important) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (nid, title, date, news_url, important)
                )
                inserted += 1

            cursor.execute(f"DELETE FROM `{TBL_NEWS_CATEGORIES}` WHERE news_id = %s", (nid,))
            for text, code in cats:
                cursor.execute(
                    f"INSERT INTO `{TBL_NEWS_CATEGORIES}` (news_id, category_text, category_code) "
                    "VALUES (%s, %s, %s)",
                    (nid, text, code)
                )

        cursor.execute(
            f"UPDATE `{TBL_SCRAPE_INDEX}` SET status='scraped', updated_at=%s "
            "WHERE year=%s AND month=%s AND page=%s",
            (get_jst_now(), year, month, page)
        )
        conn.commit()

        total = inserted + updated
        logger.info(f"{url} から {total} 件を処理しました (inserted={inserted}, updated={updated})")
        return {
            "status":  "success",
            "message": f"{url} から {total} 件のニュースを処理しました",
            "data": {"inserted": inserted, "updated": updated, "total": total}
        }

    except Exception as e:
        logger.error("parse_news_page 例外", exc_info=True)
        if conn and cursor:
            cursor.execute(
                f"UPDATE `{TBL_SCRAPE_INDEX}` SET status='error' "
                "WHERE year=%s AND month=%s AND page=%s",
                (year, month, page)
            )
            conn.commit()
        return {"status": "error", "message": str(e)}
    finally:
        if cursor: cursor.close()
        if conn:   conn.close()


# ======================================================
# 1ページスクレイプ
# ======================================================

def scrape_index_page(year, month, page):
    """Scrape a single page from the index"""
    conn = cursor = None
    try:
        logger.info(f"====== スクレイプ処理開始: {year}年{month}月 ページ{page} ======")
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)

        cursor.execute(
            f"SELECT url FROM `{TBL_SCRAPE_INDEX}` WHERE year = %s AND month = %s AND page = %s",
            (year, month, page)
        )
        result = cursor.fetchone()
        if not result:
            return {"status": "error", "message": f"No index entry found for {year}-{month:02d} page {page}"}

        url = result['url']
        logger.info(f"インデックスからURL取得成功: {url}")

        cursor.execute(
            f"UPDATE `{TBL_SCRAPE_INDEX}` SET status = 'in_progress' "
            "WHERE year = %s AND month = %s AND page = %s",
            (year, month, page)
        )
        conn.commit()
        cursor.close()
        conn.close()
        conn = cursor = None

        # HTTP取得
        req_headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                          'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
        }
        try:
            response = requests.get(url, headers=req_headers, timeout=30)
        except requests.exceptions.Timeout:
            return {"status": "error", "message": f"Request timeout for URL: {url}"}
        except requests.exceptions.ConnectionError:
            return {"status": "error", "message": f"Connection error for URL: {url}"}
        except requests.exceptions.RequestException as e:
            return {"status": "error", "message": f"Request error: {str(e)}"}

        if response.status_code != 200:
            conn2 = get_db_connection()
            cur2  = conn2.cursor()
            cur2.execute(
                f"UPDATE `{TBL_SCRAPE_INDEX}` SET status = 'error' "
                "WHERE year = %s AND month = %s AND page = %s",
                (year, month, page)
            )
            conn2.commit()
            cur2.close(); conn2.close()
            return {"status": "error", "message": f"Failed to fetch URL: {url}, status code: {response.status_code}"}

        logger.info(f"データ取得成功: 文字数={len(response.text)}, エンコーディング={response.encoding}")

        # HTML解析（html5libで不正HTML/余分な</li>を正しく修復）
        soup = BeautifulSoup(response.text, 'html5lib')
        news_items = soup.select('ul.list > li')
        logger.info(f"ニュース項目数: {len(news_items)}個")

        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)

        if not news_items:
            status = 'not_found' if ("ページが見つかりませんでした" in response.text or "404 Not Found" in response.text) else 'no_news'
            cursor.execute(
                f"UPDATE `{TBL_SCRAPE_INDEX}` SET status = %s "
                "WHERE year = %s AND month = %s AND page = %s",
                (status, year, month, page)
            )
            conn.commit()
            return {"status": "warning", "message": f"No news items found on: {url}"}

        # 各ニュース項目を処理
        news_list = []
        for i, item in enumerate(news_items):
            try:
                title_div = item.find('div', class_='title')
                if not title_div:
                    continue
                title_element = title_div.find('a')
                title    = title_element.text.strip() if title_element else "タイトル不明"
                news_url = title_element.get('href', '#') if title_element else "#"
                news_id  = extract_news_id(news_url) or hashlib.md5(news_url.encode()).hexdigest()[:10]

                data_div = item.find('div', class_='data')
                if not data_div:
                    continue
                date_element = data_div.find('span', class_='time')
                date = date_element.text.strip() if date_element else "日付不明"

                cat_ul = data_div.find('ul', class_='cat')
                categories = []
                if cat_ul:
                    for elem in cat_ul.find_all('li'):
                        ct = elem.text.strip()
                        categories.append({'text': ct, 'code': convert_category_to_code(ct)})
                if not categories:
                    categories.append({'text': "カテゴリ不明", 'code': "unknown"})

                news_list.append({
                    'id': news_id, 'date': date, 'title': title,
                    'url': news_url, 'categories': categories,
                    'important': 'important' in item.get('class', [])
                })
            except Exception as e:
                logger.error(f"項目 #{i} 処理エラー: {e}")

        # DB保存
        inserted = updated = 0
        for news in news_list:
            nid = news['id']
            cursor.execute(f"SELECT id FROM `{TBL_NEWS_ARTICLES}` WHERE id = %s", (nid,))
            if cursor.fetchone():
                cursor.execute(
                    f"UPDATE `{TBL_NEWS_ARTICLES}` SET title=%s, date=%s, url=%s, is_important=%s WHERE id=%s",
                    (news['title'], news['date'], news['url'], news['important'], nid)
                )
                updated += 1
            else:
                cursor.execute(
                    f"INSERT INTO `{TBL_NEWS_ARTICLES}` (id, title, date, url, is_important) VALUES (%s,%s,%s,%s,%s)",
                    (nid, news['title'], news['date'], news['url'], news['important'])
                )
                inserted += 1

            cursor.execute(f"DELETE FROM `{TBL_NEWS_CATEGORIES}` WHERE news_id = %s", (nid,))
            for cat in news['categories']:
                cursor.execute(
                    f"INSERT INTO `{TBL_NEWS_CATEGORIES}` (news_id, category_text, category_code) VALUES (%s,%s,%s)",
                    (nid, cat['text'], cat['code'])
                )

        cursor.execute(
            f"UPDATE `{TBL_SCRAPE_INDEX}` SET status = 'scraped' WHERE year=%s AND month=%s AND page=%s",
            (year, month, page)
        )
        conn.commit()

        next_link = soup.find('a', class_='nextpostslink')
        return {
            "status": "success",
            "message": f"Scraped {len(news_list)} news items from {url}",
            "data": {
                "inserted": inserted, "updated": updated,
                "total": len(news_list),
                "has_next_page": bool(next_link and next_link.has_attr('href'))
            }
        }

    except Exception as e:
        import traceback
        logger.error(f"Error scraping page: {e}\n{traceback.format_exc()}")
        if conn and cursor:
            cursor.execute(
                f"UPDATE `{TBL_SCRAPE_INDEX}` SET status = 'error' WHERE year=%s AND month=%s AND page=%s",
                (year, month, page)
            )
            conn.commit()
        return {"status": "error", "message": f"Error scraping page: {str(e)}"}
    finally:
        if cursor: cursor.close()
        if conn:   conn.close()


# ======================================================
# バックグラウンドタスク
# ======================================================

def process_tasks():
    logger.info("Starting background task processor")
    while True:
        try:
            task = task_queue.get()
            if task is None:
                break
            task_id   = task['id']
            task_type = task['type']
            task_params = task['params']
            logger.info(f"Processing task {task_id}: {task_type}")

            if task_type == 'initialize_db':
                result = initialize_database()
            elif task_type == 'generate_index':
                result = generate_scrape_index()
            elif task_type == 'scrape_page':
                result = scrape_index_page(task_params['year'], task_params['month'], task_params['page'])
            elif task_type == 'scrape_all':
                entries = get_scrape_index_entries()
                pending = [e for e in entries if e['status'] == 'pending']
                results = []
                for entry in pending:
                    results.append(scrape_index_page(entry['year'], entry['month'], entry['page']))
                    time.sleep(SCRAPE_DELAY)
                result = {"status": "success", "message": f"Processed {len(pending)} pages",
                          "data": {"total": len(pending), "results": results}}
            else:
                result = None

            with task_lock:
                task_results[task_id] = {
                    'status': 'completed', 'result': result,
                    'completed_at': get_jst_now().isoformat()
                }
            logger.info(f"Task {task_id} completed")

        except Exception as e:
            logger.error(f"Error processing task: {e}")
            if 'task_id' in locals():
                with task_lock:
                    task_results[task_id] = {
                        'status': 'error', 'error': str(e),
                        'completed_at': get_jst_now().isoformat()
                    }
        finally:
            if 'task' in locals():
                task_queue.task_done()

task_thread = threading.Thread(target=process_tasks)
task_thread.daemon = True
task_thread.start()

def add_task(task_type, params=None):
    global current_task_id
    with task_lock:
        current_task_id += 1
        task_id = str(current_task_id)
    task = {'id': task_id, 'type': task_type, 'params': params or {},
            'submitted_at': get_jst_now().isoformat()}
    with task_lock:
        task_results[task_id] = {'status': 'pending', 'submitted_at': task['submitted_at']}
    task_queue.put(task)
    return task_id

def check_if_user_can_scrape(user_id):
    return is_admin()


# ======================================================
# DB初期化
# ======================================================

def initialize_database():
    logger.info('initialize_database: initializing_tables')
    conn = cursor = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SET FOREIGN_KEY_CHECKS = 0")
        cursor.execute(f"DROP TABLE IF EXISTS `{TBL_NEWS_CATEGORIES}`")
        cursor.execute(f"DROP TABLE IF EXISTS `{TBL_NEWS_ARTICLES}`")
        cursor.execute(f"DROP TABLE IF EXISTS `{TBL_SCRAPE_INDEX}`")
        cursor.execute("SET FOREIGN_KEY_CHECKS = 1")
        conn.commit()
        logger.info("既存のテーブルを削除しました")
        setup_database_tables()
        return {"status": "success", "message": "データベースを初期化しました"}
    except Exception as e:
        logger.error(f"データベース初期化中にエラー: {e}")
        if conn: conn.rollback()
        return {"status": "error", "message": f"データベース初期化中にエラー: {str(e)}"}
    finally:
        if cursor: cursor.close()
        if conn:   conn.close()


# ======================================================
# 画像スクレイピング関係
# ======================================================

def ensure_content_column():
    conn = cursor = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(f"ALTER TABLE `{TBL_NEWS_ARTICLES}` MODIFY COLUMN content LONGTEXT")
        conn.commit()
    except Exception:
        pass
    finally:
        if cursor: cursor.close()
        if conn:   conn.close()


def download_image(img_url, news_id):
    if not img_url or img_url.startswith('data:'):
        return img_url
    req_headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                      'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
    }
    try:
        url_hash   = hashlib.md5(img_url.encode()).hexdigest()[:10]
        _, ext     = os.path.splitext(urlparse(img_url).path)
        ext        = ext or '.jpg'
        filename   = f"{news_id}_{url_hash}{ext}"
        local_path = os.path.join(STATIC_IMAGES_DIR, filename)
        if os.path.exists(local_path):
            return f"{STATIC_IMAGES_URL}/{filename}"
        resp = requests.get(img_url, headers=req_headers, timeout=15, stream=True)
        if resp.status_code != 200:
            return img_url
        with open(local_path, 'wb') as f:
            for chunk in resp.iter_content(8192):
                f.write(chunk)
        return f"{STATIC_IMAGES_URL}/{filename}"
    except Exception as e:
        logger.error(f"画像DLエラー ({img_url}): {e}")
        return img_url


def fetch_article_html(article_url):
    """
    記事URLからHTMLを取得する（画像DLなし・第1弾）
    戻り値: html文字列 or None
    """
    req_headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                      'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
    }
    try:
        import requests
        resp = requests.get(article_url, headers=req_headers, timeout=30)
        if resp.status_code != 200:
            return None
        return resp.text
    except Exception as e:
        logger.error(f"記事取得エラー ({article_url}): {e}")
        return None


# ======================================================
# Routes
# ======================================================

@my_univ_news_bp.route('/')
@login_required
def index():
    """入口（ランチャのカードから）．閲覧と管理を兼ねるダッシュボードへ"""
    return redirect(url_for('my_univ_news.dashboard'))


@my_univ_news_bp.route('/dashboard')
@login_required
def dashboard():
    user_id = session.get('user_id')
    user_can_scrape = check_if_user_can_scrape(user_id)
    return render_template('my_univ_news_dashboard_2.html', user_can_scrape=user_can_scrape)


# ======================================================
# 修正版: api_get_news（ページネーション対応）
# ======================================================

@my_univ_news_bp.route('/api/news')
@login_required
def api_get_news():
    category       = request.args.get('category', '')
    important_only = request.args.get('important', '0') == '1'
    sort_order     = request.args.get('sort', 'desc')
    page           = int(request.args.get('page', 1))
    per_page       = int(request.args.get('per_page', 100))

    if sort_order not in ['asc', 'desc']:
        sort_order = 'desc'
    if page < 1:
        page = 1
    if per_page < 1:
        per_page = 100

    news_list, total_count = get_all_news_from_db(
        category, important_only, sort_order, page, per_page
    )
    total_pages = (total_count + per_page - 1) // per_page

    return jsonify({
        'status': 'success',
        'data': {
            'news':        news_list,
            'count':       len(news_list),
            'total':       total_count,
            'page':        page,
            'per_page':    per_page,
            'total_pages': total_pages,
            'sort_order':  sort_order
        }
    })

@my_univ_news_bp.route('/api/scrape-index')
@login_required
@admin_required
def api_get_scrape_index():
    try:
        entries = get_scrape_index_entries()
        logger.info(f"Retrieved {len(entries)} index entries")
        return jsonify({'status': 'success', 'data': {'entries': entries, 'count': len(entries)}})
    except Exception as e:
        logger.error(f"Error retrieving scrape index: {e}")
        return jsonify({'status': 'error', 'message': str(e)}), 500


@my_univ_news_bp.route('/api/scrape-index', methods=['POST'])
@login_required
@admin_required
def api_update_scrape_index():
    data   = request.json
    year   = data.get('year')
    month  = data.get('month')
    page   = data.get('page')
    url    = data.get('url')
    status = data.get('status', 'pending')
    note   = data.get('note', '')

    if not all([year, month, page, url]):
        return jsonify({'status': 'error', 'message': 'Missing required fields'}), 400

    conn = cursor = None
    try:
        conn   = get_db_connection()
        cursor = conn.cursor()

        # note列がなければ追加
        try:
            cursor.execute(f"SELECT note FROM `{TBL_SCRAPE_INDEX}` LIMIT 1")
        except Exception:
            cursor.execute(f"ALTER TABLE `{TBL_SCRAPE_INDEX}` ADD COLUMN note TEXT")

        cursor.execute(
            f"SELECT * FROM `{TBL_SCRAPE_INDEX}` WHERE year=%s AND month=%s AND page=%s",
            (year, month, page)
        )
        if cursor.fetchone():
            cursor.execute(
                f"UPDATE `{TBL_SCRAPE_INDEX}` SET url=%s, status=%s, note=%s "
                "WHERE year=%s AND month=%s AND page=%s",
                (url, status, note, year, month, page)
            )
            message = f"Updated entry for {year}-{month:02d} page {page}"
        else:
            cursor.execute(
                f"INSERT INTO `{TBL_SCRAPE_INDEX}` (year, month, page, url, status, note) VALUES (%s,%s,%s,%s,%s,%s)",
                (year, month, page, url, status, note)
            )
            message = f"Added new entry for {year}-{month:02d} page {page}"

        conn.commit()
        return jsonify({"status": "success", "message": message})

    except Exception as e:
        logger.error(f"Error updating scrape index entry: {e}")
        if conn: conn.rollback()
        return jsonify({"status": "error", "message": f"Error updating entry: {str(e)}"}), 500
    finally:
        if cursor: cursor.close()
        if conn:   conn.close()


@my_univ_news_bp.route('/api/generate-index', methods=['POST'])
@login_required
@admin_required
def api_generate_index():
    try:
        data        = request.json or {}
        now         = get_jst_now()
        start_year  = int(data.get('start_year',  2016))
        start_month = int(data.get('start_month', 4))
        end_year    = int(data.get('end_year',    now.year))
        end_month   = int(data.get('end_month',   now.month))

        if not (1 <= start_month <= 12 and 1 <= end_month <= 12):
            return jsonify({'status': 'error', 'message': '月は1〜12で指定してください'}), 400
        if (start_year, start_month) > (end_year, end_month):
            return jsonify({'status': 'error', 'message': '開始年月が終了年月より後になっています'}), 400

        result = generate_scrape_index(start_year, start_month, end_year, end_month)
        return jsonify({'status': 'success', 'message': result.get('message', 'インデックスを生成しました'), 'result': result})
    except Exception as e:
        logger.error(f"インデックス生成中にエラー: {e}")
        return jsonify({'status': 'error', 'message': str(e)}), 500


@my_univ_news_bp.route('/api/scrape-page', methods=['POST'])
@login_required
@admin_required
def api_scrape_page():
    data  = request.json
    year  = int(data.get('year'))
    month = int(data.get('month'))
    page  = int(data.get('page'))

    if not all([year, month, page]):
        return jsonify({'status': 'error', 'message': 'Missing required fields'}), 400

    conn = cursor = None
    try:
        conn   = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        logger.info(f"URLの検索: year={year}, month={month}, page={page}")
        cursor.execute(
            f"SELECT url FROM `{TBL_SCRAPE_INDEX}` WHERE year=%s AND month=%s AND page=%s",
            (year, month, page)
        )
        result = cursor.fetchone()
        if not result:
            return jsonify({'status': 'error', 'message': f"No index entry found for {year}-{month:02d} page {page}"}), 404

        url = result['url']
        cursor.execute(
            f"UPDATE `{TBL_SCRAPE_INDEX}` SET status='in_progress' WHERE year=%s AND month=%s AND page=%s",
            (year, month, page)
        )
        conn.commit()
        cursor.close(); conn.close()
        conn = cursor = None

        req_headers = {'User-Agent': 'Mozilla/5.0'}
        response = requests.get(url, headers=req_headers, timeout=30)
        if response.status_code != 200:
            return jsonify({'status': 'error', 'message': f"Failed to fetch URL: {url}, status code: {response.status_code}"}), 500

        return jsonify(parse_news_page(response.text, year, month, page, url))

    except requests.exceptions.RequestException as e:
        return jsonify({'status': 'error', 'message': f"Request error: {str(e)}"}), 500
    except Exception as e:
        import traceback
        logger.error(f"スクレイピング中にエラー: {e}\n{traceback.format_exc()}")
        return jsonify({'status': 'error', 'message': f"Error during scraping: {str(e)}"}), 500
    finally:
        if cursor: cursor.close()
        if conn:   conn.close()


@my_univ_news_bp.route('/api/scrape-all', methods=['POST'])
@login_required
@admin_required
def api_scrape_all():
    try:
        entries = get_scrape_index_entries()
        pending = [e for e in entries if e['status'] == 'pending']
        if not pending:
            return jsonify({'status': 'success', 'message': '保留中のページはありません', 'data': {'total': 0, 'inserted': 0, 'updated': 0}})

        total_inserted = total_updated = 0
        for entry in pending:
            result = scrape_index_page(entry['year'], entry['month'], entry['page'])
            if result.get('status') == 'success' and result.get('data'):
                total_inserted += result['data'].get('inserted', 0)
                total_updated  += result['data'].get('updated', 0)
            time.sleep(SCRAPE_DELAY)

        return jsonify({
            'status': 'success',
            'message': f'{len(pending)}ページをスクレイプしました（新規: {total_inserted}件, 更新: {total_updated}件）',
            'data': {'total': len(pending), 'inserted': total_inserted, 'updated': total_updated}
        })
    except Exception as e:
        logger.error(f"scrape_all エラー: {e}")
        return jsonify({'status': 'error', 'message': str(e)}), 500


@my_univ_news_bp.route('/api/scrape-all/progress')
@login_required
@admin_required
def api_scrape_all_progress():
    sse_headers = {'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'}

    @stream_with_context
    def generate():
        try:
            entries = get_scrape_index_entries()
            pending = [e for e in entries if e['status'] == 'pending']
            total   = len(pending)
            if total == 0:
                yield 'data: {"type":"complete","total":0,"inserted":0,"updated":0}\n\n'
                return
            yield f'data: {{"type":"start","total":{total}}}\n\n'
            total_inserted = total_updated = 0
            for i, entry in enumerate(pending, 1):
                year, month, page = entry['year'], entry['month'], entry['page']
                percent = int(i / total * 100)
                yield (f'data: {{"type":"progress","percent":{percent},"year":{year},"month":{month},'
                       f'"page":{page},"current":{i},"total":{total}}}\n\n')
                yield ' ' * 8 + '\n\n'
                result = scrape_index_page(year, month, page)
                if result.get('status') == 'success' and result.get('data'):
                    ins = result['data'].get('inserted', 0)
                    upd = result['data'].get('updated', 0)
                    total_inserted += ins
                    total_updated  += upd
                    yield (f'data: {{"type":"done","year":{year},"month":{month},'
                           f'"page":{page},"inserted":{ins},"updated":{upd}}}\n\n')
                else:
                    msg = result.get('message', 'エラー').replace('"', '\\"')
                    yield (f'data: {{"type":"error_item","year":{year},"month":{month},'
                           f'"page":{page},"message":"{msg}"}}\n\n')
                yield ' ' * 8 + '\n\n'
                time.sleep(SCRAPE_DELAY)
            yield (f'data: {{"type":"complete","total":{total},'
                   f'"inserted":{total_inserted},"updated":{total_updated}}}\n\n')
        except Exception as e:
            msg = str(e).replace('"', '\\"')
            yield f'data: {{"type":"error","message":"{msg}"}}\n\n'

    return Response(generate(), mimetype='text/event-stream', headers=sse_headers)

@my_univ_news_bp.route('/api/task/<task_id>', methods=['GET'])
@login_required
@admin_required
def api_get_task_status(task_id):
    with task_lock:
        task = task_results.get(task_id)
    if not task:
        return jsonify({'status': 'error', 'message': f'Task {task_id} not found'}), 404
    return jsonify({'status': 'success', 'data': task})


@my_univ_news_bp.route('/api/initialize-db', methods=['POST'])
@login_required
@admin_required
def api_initialize_db():
    try:
        result = initialize_database()
        return jsonify({'status': 'success', 'message': 'データベースを初期化しました', 'result': result})
    except Exception as e:
        logger.error(f"データベース初期化中にエラー: {e}")
        return jsonify({'status': 'error', 'message': f'データベース初期化中にエラー: {str(e)}'}), 500


@my_univ_news_bp.route('/api/scrape-index/search')
@login_required
@admin_required
def api_search_scrape_index():
    year   = request.args.get('year')
    month  = request.args.get('month')
    status = request.args.get('status')

    conn = cursor = None
    try:
        conn   = get_db_connection()
        cursor = conn.cursor(dictionary=True)

        query  = f"SELECT year, month, page, url, status, note FROM `{TBL_SCRAPE_INDEX}` WHERE 1=1"
        params = []
        if year:
            query += " AND year = %s"; params.append(int(year))
        if month:
            query += " AND month = %s"; params.append(int(month))
        if status:
            query += " AND status = %s"; params.append(status)
        query += " ORDER BY year DESC, month DESC, page ASC"

        cursor.execute(query, params)
        entries = cursor.fetchall()
        return jsonify({'status': 'success', 'data': {'entries': entries, 'count': len(entries)}})

    except Exception as e:
        logger.error(f"インデックスエントリ検索中にエラー: {e}")
        return jsonify({'status': 'error', 'message': f"検索中にエラー: {str(e)}"}), 500
    finally:
        if cursor: cursor.close()
        if conn:   conn.close()


@my_univ_news_bp.route('/api/scrape-index/delete', methods=['POST'])
@login_required
@admin_required
def api_delete_scrape_index():
    data    = request.json
    entries = data.get('entries', [])
    if not entries:
        return jsonify({'status': 'error', 'message': '削除するエントリが指定されていません'}), 400

    conn = cursor = None
    try:
        conn   = get_db_connection()
        cursor = conn.cursor()
        deleted_count = 0
        for entry in entries:
            y, m, p = entry.get('year'), entry.get('month'), entry.get('page')
            if not all([y, m, p]):
                continue
            cursor.execute(
                f"DELETE FROM `{TBL_SCRAPE_INDEX}` WHERE year=%s AND month=%s AND page=%s", (y, m, p)
            )
            deleted_count += cursor.rowcount
        conn.commit()
        return jsonify({'status': 'success', 'message': f"{deleted_count}件のエントリを削除しました", 'data': {'deleted': deleted_count}})
    except Exception as e:
        logger.error(f"インデックスエントリ削除中にエラー: {e}")
        if conn: conn.rollback()
        return jsonify({'status': 'error', 'message': f"削除中にエラー: {str(e)}"}), 500
    finally:
        if cursor: cursor.close()
        if conn:   conn.close()


@my_univ_news_bp.route('/api/scrape-index/delete-pending', methods=['POST'])
@login_required
@admin_required
def api_delete_pending():
    conn = cursor = None
    try:
        conn   = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(f"DELETE FROM `{TBL_SCRAPE_INDEX}` WHERE status = 'pending'")
        deleted = cursor.rowcount
        conn.commit()
        return jsonify({'status': 'success', 'message': f'保留中のエントリを {deleted} 件削除しました'})
    except Exception as e:
        if conn: conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if cursor: cursor.close()
        if conn:   conn.close()


@my_univ_news_bp.route('/api/generate-index/progress')
@login_required
@admin_required
def api_generate_index_progress():
    sse_headers = {
        'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache',
        'Connection': 'keep-alive', 'X-Accel-Buffering': 'no'
    }

    @stream_with_context
    def generate():
        conn = cursor = None
        try:
            yield 'event: message\ndata: {"type": "progress", "percent": 0, "message": "インデックス生成を開始しています...", "level": "info"}\n\n'
            yield ' ' * 2048 + '\n\n'

            conn   = get_db_connection()
            cursor = conn.cursor(dictionary=True)

            now           = get_jst_now()
            current_year  = now.year
            current_month = now.month
            start_year    = 2016
            start_month   = 4
            total_months  = (current_year - start_year) * 12 + current_month - (start_month - 1)
            processed_months = 0

            yield 'event: message\ndata: {"type": "progress", "percent": 1, "message": "既存のインデックスを削除中...", "level": "info"}\n\n'
            yield ' ' * 8 + '\n\n'
            time.sleep(0.01)

            cursor.execute(f"DELETE FROM `{TBL_SCRAPE_INDEX}`")
            conn.commit()

            for year in range(start_year, current_year + 1):
                for month in range(1, 13):
                    if (year == start_year and month < start_month) or (year == current_year and month > current_month):
                        continue

                    processed_months += 1
                    progress_percent = int(processed_months / total_months * 100)

                    yield f'event: message\ndata: {{"type": "progress", "percent": {progress_percent}, "message": "{year}年{month}月のページを確認中...", "level": "info"}}\n\n'
                    yield ' ' * 8 + '\n\n'
                    time.sleep(0.01)

                    base_url = f"https://www.fukuchiyama.ac.jp/news/date/{year}/{month:02d}/"

                    try:
                        yield f'event: message\ndata: {{"type": "progress", "percent": {progress_percent}, "message": "{base_url} にアクセス中...", "level": "info"}}\n\n'
                        yield ' ' * 8 + '\n\n'
                        time.sleep(0.01)

                        response = requests.get(base_url, timeout=10)
                        if response.status_code != 200:
                            yield f'event: message\ndata: {{"type": "progress", "percent": {progress_percent}, "message": "{year}年{month}月: ページが見つかりません ({response.status_code})", "level": "warning"}}\n\n'
                            yield ' ' * 8 + '\n\n'
                            time.sleep(0.01)
                            continue

                        yield f'event: message\ndata: {{"type": "progress", "percent": {progress_percent}, "message": "{year}年{month}月: ページ内容を解析中...", "level": "info"}}\n\n'
                        yield ' ' * 8 + '\n\n'
                        time.sleep(0.01)

                        soup = BeautifulSoup(response.text, 'html.parser')
                        cursor.execute(
                            f"INSERT INTO `{TBL_SCRAPE_INDEX}` (year, month, page, url, status) VALUES (%s,%s,%s,%s,%s)",
                            (year, month, 1, base_url, 'pending')
                        )

                        max_page   = 1
                        pagination = soup.find('div', class_='wp-pagenavi')
                        if pagination:
                            for link in pagination.find_all('a'):
                                pt = link.text.strip()
                                if pt.isdigit():
                                    max_page = max(max_page, int(pt))
                                if 'last' in link.get('class', []):
                                    m2 = re.search(r'/page/(\d+)/', link.get('href', ''))
                                    if m2:
                                        max_page = max(max_page, int(m2.group(1)))

                        if max_page > 1:
                            yield f'event: message\ndata: {{"type": "progress", "percent": {progress_percent}, "message": "{year}年{month}月: {max_page}ページ見つかりました", "level": "info"}}\n\n'
                            yield ' ' * 8 + '\n\n'
                            time.sleep(0.01)

                        for p in range(2, max_page + 1):
                            cursor.execute(
                                f"INSERT INTO `{TBL_SCRAPE_INDEX}` (year, month, page, url, status) VALUES (%s,%s,%s,%s,%s)",
                                (year, month, p, f"{base_url}page/{p}/", 'pending')
                            )

                        msg = f"{year}年{month}月: {max_page}ページ追加しました"
                        yield f'event: message\ndata: {{"type": "progress", "percent": {progress_percent}, "message": "{msg}", "level": "success"}}\n\n'
                        yield ' ' * 8 + '\n\n'
                        time.sleep(0.01)
                        conn.commit()
                        time.sleep(SCRAPE_DELAY)

                    except Exception as e:
                        err = str(e).replace('"', '\\"').replace('\n', ' ')
                        yield f'event: message\ndata: {{"type": "progress", "percent": {progress_percent}, "message": "{year}年{month}月: エラー - {err}", "level": "error"}}\n\n'
                        yield ' ' * 8 + '\n\n'
                        time.sleep(0.01)
                        cursor.execute(
                            f"INSERT INTO `{TBL_SCRAPE_INDEX}` (year, month, page, url, status) VALUES (%s,%s,%s,%s,%s)",
                            (year, month, 1, base_url, 'pending')
                        )
                        conn.commit()

            cursor.execute(f"SELECT COUNT(*) AS cnt FROM `{TBL_SCRAPE_INDEX}`")
            row = cursor.fetchone()
            total_entries = row['cnt'] if row else 0
            yield f'event: message\ndata: {{"type": "complete", "message": "インデックス生成が完了しました（{total_entries}件）"}}\n\n'

        except Exception as e:
            err = str(e).replace('"', '\\"').replace('\n', ' ')
            yield f'data: {{"type": "error", "message": "{err}"}}\n\n'
        finally:
            if cursor: cursor.close()
            if conn:   conn.close()

    return Response(generate(), mimetype='text/event-stream', headers=sse_headers)

@my_univ_news_bp.route('/api/migrate-to-local/progress')
@login_required
@admin_required
def api_migrate_to_local_progress():
    start_year  = request.args.get('start_year',  type=int)
    start_month = request.args.get('start_month', type=int)
    end_year    = request.args.get('end_year',    type=int)
    end_month   = request.args.get('end_month',   type=int)

    sse_headers = {
        'Content-Type': 'text/event-stream',
        'Cache-Control': 'no-cache',
        'X-Accel-Buffering': 'no'
    }

    @stream_with_context
    def generate():
        conn = cursor = None
        drive_folder_id = None
        try:
            # Drive認証確認
            from config import Config
            creds, err = get_drive_credentials(Config)
            if err:
                yield f'data: {{"type":"error","message":"Drive認証エラー: {err}"}}\n\n'
                return

            service = build('drive', 'v3', credentials=creds)
            drive_folder_id = get_or_create_news_folder(service)
            if not drive_folder_id:
                yield 'data: {"type":"error","message":"Driveフォルダの取得に失敗しました"}\n\n'
                return

            conn   = get_db_connection()
            cursor = conn.cursor(dictionary=True)

            # 対象: drive_url が NULL のもの
            conditions = ["drive_url IS NULL"]
            params     = []
            if start_year and start_month:
                conditions.append("date >= %s")
                params.append(f"{start_year}.{start_month:02d}.01")
            if end_year and end_month:
                if end_month == 12:
                    conditions.append("date < %s")
                    params.append(f"{end_year + 1}.01.01")
                else:
                    conditions.append("date < %s")
                    params.append(f"{end_year}.{end_month + 1:02d}.01")

            where = " AND ".join(conditions)
            cursor.execute(
                f"SELECT id, title, url FROM `{TBL_NEWS_ARTICLES}` WHERE {where} ORDER BY date DESC",
                params
            )
            articles = cursor.fetchall()
            total    = len(articles)
            yield f'data: {{"type":"start","total":{total}}}\n\n'

            success = error = skipped = 0
            for i, art in enumerate(articles, 1):
                news_id     = art['id']
                article_url = art['url']
                title       = art['title']
                percent     = int(i / total * 100)

                # すでにdrive_urlがあればスキップ
                cursor.execute(
                    f"SELECT drive_url FROM `{TBL_NEWS_ARTICLES}` WHERE id=%s", (news_id,)
                )
                row = cursor.fetchone()
                if row and row.get('drive_url'):
                    skipped += 1
                    yield (f'data: {{"type":"progress","percent":{percent},'
                           f'"message":"スキップ: {news_id}","level":"info"}}\n\n')
                    yield ' ' * 8 + '\n\n'
                    continue

                yield (f'data: {{"type":"progress","percent":{percent},'
                       f'"message":"取得中 ({i}/{total}): {article_url}","level":"info"}}\n\n')
                yield ' ' * 8 + '\n\n'

                # HTML取得（画像DLなし）
                html_content = fetch_article_html(article_url)
                if not html_content:
                    error += 1
                    yield (f'data: {{"type":"progress","percent":{percent},'
                           f'"message":"取得失敗: {article_url}","level":"error"}}\n\n')
                    yield ' ' * 8 + '\n\n'
                    continue

                # Google Driveにアップロード
                result = upload_html_to_drive(
                    Config, news_id, title, html_content,
                    folder_id=drive_folder_id
                )

                if result['ok']:
                    cursor.execute(
                        f"UPDATE `{TBL_NEWS_ARTICLES}` SET drive_url=%s WHERE id=%s",
                        (result['file_url'], news_id)
                    )
                    conn.commit()
                    success += 1
                    yield (f'data: {{"type":"progress","percent":{percent},'
                           f'"message":"Drive保存完了: {news_id}","level":"success"}}\n\n')
                else:
                    error += 1
                    err_msg = result['error'].replace('"', '\\"')
                    yield (f'data: {{"type":"progress","percent":{percent},'
                           f'"message":"Drive保存失敗: {err_msg}","level":"error"}}\n\n')

                yield ' ' * 8 + '\n\n'
                time.sleep(ARTICLE_DELAY)

            yield f'data: {{"type":"complete","success":{success},"error":{error},"skipped":{skipped}}}\n\n'

        except Exception as e:
            msg = str(e).replace('"', '\\"')
            yield f'data: {{"type":"error","message":"{msg}"}}\n\n'
        finally:
            if cursor: cursor.close()
            if conn:   conn.close()

    return Response(generate(), mimetype='text/event-stream', headers=sse_headers)


@my_univ_news_bp.route('/local_dashboard')
@login_required
def local_dashboard():
    user_id = session.get('user_id')
    user_can_scrape = check_if_user_can_scrape(user_id)
    return render_template('my_univ_news_local_dashboard.html',
                           user_can_scrape=user_can_scrape)


@my_univ_news_bp.route('/api/local-news')
@login_required
def api_get_local_news():
    category       = request.args.get('category', '')
    important_only = request.args.get('important', '0') == '1'
    sort_order     = request.args.get('sort', 'desc')
    if sort_order not in ['asc', 'desc']:
        sort_order = 'desc'

    conn = cursor = None
    try:
        conn   = get_db_connection()
        cursor = conn.cursor(dictionary=True)

        query  = (
            f"SELECT n.id, n.title, n.date, n.url, n.is_important, "
            f"(n.drive_url IS NOT NULL) AS has_local "
            f"FROM `{TBL_NEWS_ARTICLES}` n WHERE n.drive_url IS NOT NULL"
        )
        params = []
        if category:
            query += (
                f" AND EXISTS (SELECT 1 FROM `{TBL_NEWS_CATEGORIES}` c "
                "WHERE c.news_id = n.id AND c.category_code = %s)"
            )
            params.append(category)
        if important_only:
            query += " AND n.is_important = 1"
        query += f" ORDER BY n.date {'ASC' if sort_order == 'asc' else 'DESC'}"

        cursor.execute(query, params)
        articles = cursor.fetchall()

        for art in articles:
            cursor.execute(
                f"SELECT category_text, category_code FROM `{TBL_NEWS_CATEGORIES}` WHERE news_id = %s",
                (art['id'],)
            )
            art['categories'] = [
                {'text': r['category_text'], 'code': r['category_code']}
                for r in cursor.fetchall()
            ]
            art['important'] = bool(art['is_important'])
            del art['is_important']

        return jsonify({'status': 'success', 'data': {'news': articles, 'count': len(articles)}})

    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if cursor: cursor.close()
        if conn:   conn.close()


@my_univ_news_bp.route('/article/<news_id>')
@login_required
def view_local_article(news_id):
    conn = cursor = None
    try:
        conn   = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        cursor.execute(
            f"SELECT title, date, url, drive_url FROM `{TBL_NEWS_ARTICLES}` WHERE id=%s",
            (news_id,)
        )
        art = cursor.fetchone()
        if not art:
            abort(404)
        if not art.get('drive_url'):
            return redirect(art['url'])

        # DriveのファイルIDを抽出してコンテンツを直接取得
        import re
        from config import Config
        from fujinp.my_univ_news.drive_news_helper import get_drive_credentials
        from googleapiclient.discovery import build

        m = re.search(r'/d/([a-zA-Z0-9_-]+)/', art['drive_url'])
        if not m:
            return redirect(art['url'])
        file_id = m.group(1)

        creds, err = get_drive_credentials(Config)
        if err:
            return redirect(art['url'])

        service = build('drive', 'v3', credentials=creds)
        content = service.files().get_media(fileId=file_id).execute()
        html = content.decode('utf-8')

        # 記事本文部分だけ抽出してテンプレートで表示
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html, 'html5lib')
        entry = soup.select_one('section.entry')
        entry_html = str(entry) if entry else '<p>本文が見つかりません</p>'

        return render_template('my_univ_news_article.html',
            title=art['title'], date=art['date'],
            original_url=art['url'], entry_html=entry_html)

    except Exception:
        abort(500)
    finally:
        if cursor: cursor.close()
        if conn:   conn.close()


@my_univ_news_bp.route('/api/clear-local', methods=['POST'])
@login_required
@admin_required
def api_clear_local():
    conn = cursor = None
    try:
        conn   = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(f"UPDATE `{TBL_NEWS_ARTICLES}` SET drive_url = NULL")
        updated = cursor.rowcount
        conn.commit()
        return jsonify({
            'status': 'success',
            'message': f'{updated} 件のDrive URLをクリアしました（Driveのファイルは残ります）'
        })
    except Exception as e:
        if conn: conn.rollback()
        return jsonify({'status': 'error', 'message': str(e)}), 500
    finally:
        if cursor: cursor.close()
        if conn:   conn.close()



@my_univ_news_bp.route('/api/download-images-zip')
@login_required
@admin_required
def api_download_images_zip():
    try:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
            if os.path.exists(STATIC_IMAGES_DIR):
                for f in os.listdir(STATIC_IMAGES_DIR):
                    zf.write(os.path.join(STATIC_IMAGES_DIR, f), f)
        buf.seek(0)
        return send_file(buf, mimetype='application/zip', as_attachment=True, download_name='univ_news_images.zip')
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500


# ======================================================
# T_12_01_大学お知らせページ 機能
# ======================================================

TBL_T1201 = "T_12_01_大学お知らせページ"


def parse_article_date(date_str):
    """
    スクレイプ日付文字列（例: "2024.01.15"）を datetime に変換。
    パース失敗時は None を返す。
    """
    for fmt in ('%Y.%m.%d', '%Y/%m/%d', '%Y-%m-%d', '%Y年%m月%d日'):
        try:
            return datetime.datetime.strptime(date_str.strip(), fmt)
        except (ValueError, AttributeError):
            continue
    return None


def setup_t1201_table():
    """
    T_12_01_大学お知らせページ テーブルを fujinp DB に作成する。
    DatabaseConfig.fujinp() を使用しているため、サイト移行時も config.py の
    DB_FUJINP を変えるだけで追従できる。
    url に UNIQUE 制約を設け、INSERT IGNORE で重複を DB レベルで防止する。
    """
    conn = cursor = None
    try:
        conn = get_db_connection()   # fujinp DB
        cursor = conn.cursor()
        cursor.execute(
            f"CREATE TABLE IF NOT EXISTS `{TBL_T1201}` ("
            "  id        INT AUTO_INCREMENT PRIMARY KEY,"
            "  url       VARCHAR(512) NOT NULL,"
            "  日付      DATETIME,"
            "  カテゴリ  VARCHAR(255),"
            "  タイトル  TEXT,"
            "  html      LONGTEXT,"
            "  備考      TEXT,"
            "  created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,"
            "  updated_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP"
            "               ON UPDATE CURRENT_TIMESTAMP,"
            "  UNIQUE KEY uq_url (url(191))"   # utf8mb4 safe index prefix
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
        )
        conn.commit()
        logger.info(f"テーブル '{TBL_T1201}' 確認完了")
        return {"status": "success", "message": f"テーブル '{TBL_T1201}' を確認しました"}
    except Exception as e:
        logger.error(f"'{TBL_T1201}' テーブル作成エラー: {e}")
        if conn:
            conn.rollback()
        return {"status": "error", "message": str(e)}
    finally:
        if cursor: cursor.close()
        if conn:   conn.close()


@my_univ_news_bp.route('/api/setup-t1201', methods=['POST'])
@login_required
@admin_required
def api_setup_t1201():
    """T_12_01テーブルを作成（または確認）するエンドポイント"""
    result = setup_t1201_table()
    status_code = 200 if result['status'] == 'success' else 500
    return jsonify(result), status_code


@my_univ_news_bp.route('/api/export-to-t1201/progress')
@login_required
@admin_required
def api_export_to_t1201_progress():
    """
    news_articles（content IS NOT NULL のもの）を T_12_01_大学お知らせページ へ
    SSE ストリームでエクスポートする。
    url の UNIQUE 制約 + INSERT IGNORE により重複レコードはスキップされる。
    """
    sse_headers = {
        'Content-Type':    'text/event-stream',
        'Cache-Control':   'no-cache',
        'X-Accel-Buffering': 'no'
    }

    @stream_with_context
    def generate():
        src_conn = src_cur = dst_conn = dst_cur = None
        try:
            # ── テーブル保証 ──────────────────────────
            setup_result = setup_t1201_table()
            if setup_result['status'] != 'success':
                err = setup_result['message'].replace('"', '\\"')
                yield f'data: {{"type":"error","message":"テーブル作成失敗: {err}"}}\n\n'
                return

            # ── ソース取得（fujinp DB） ────────────────
            src_conn = get_db_connection()
            src_cur  = src_conn.cursor(dictionary=True)

            src_cur.execute(f"""
                SELECT
                    n.id, n.title, n.date, n.url, NULL AS content,
                    GROUP_CONCAT(
                        c.category_text
                        ORDER BY c.id SEPARATOR ','
                    ) AS categories
                FROM `{TBL_NEWS_ARTICLES}` n
                LEFT JOIN `{TBL_NEWS_CATEGORIES}` c ON c.news_id = n.id
                GROUP BY n.id, n.title, n.date, n.url
                ORDER BY n.date DESC
            """)
            articles = src_cur.fetchall()
            total = len(articles)

            if total == 0:
                yield 'data: {"type":"complete","total":0,"inserted":0,"skipped":0,"error":0}\n\n'
                return

            yield f'data: {{"type":"start","total":{total}}}\n\n'

            dst_conn = get_db_connection()
            dst_cur  = dst_conn.cursor()

            req_headers = {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                              'AppleWebKit/537.36 (KHTML, like Gecko) '
                              'Chrome/91.0.4472.124 Safari/537.36'
            }

            inserted = skipped = error = 0

            for i, art in enumerate(articles, 1):
                percent = int(i / total * 100)
                try:
                    # ── 既にT_12_01に存在すればスキップ（HTML取得しない）──
                    dst_cur.execute(
                        f"SELECT id FROM `{TBL_T1201}` WHERE url = %s", (art['url'],)
                    )
                    if dst_cur.fetchone():
                        skipped += 1
                        level = 'info'
                        msg   = f"スキップ（既存）: {art['title'][:30]}"
                        msg_esc = msg.replace('"', '\\"')
                        yield (
                            f'data: {{"type":"progress","percent":{percent},'
                            f'"current":{i},"total":{total},'
                            f'"message":"{msg_esc}","level":"{level}"}}\n\n'
                        )
                        yield ' ' * 8 + '\n\n'
                        continue

                    html_content = art['content']  # None の場合もある

                    if not html_content:
                        # content 未取得 → サーバから直接取得
                        try:
                            resp = requests.get(
                                art['url'], headers=req_headers, timeout=30
                            )
                            if resp.status_code == 200:
                                html_content = resp.text
                            else:
                                html_content = None
                                logger.warning(
                                    f"T1201 fetch failed [{resp.status_code}]: {art['url']}"
                                )
                        except Exception as fe:
                            html_content = None
                            logger.error(f"T1201 fetch error [{art['url']}]: {fe}")
                        time.sleep(ARTICLE_DELAY)

                    parsed_dt = parse_article_date(art['date'])
                    cats      = art['categories'] or ''

                    dst_cur.execute(
                        f"INSERT IGNORE INTO `{TBL_T1201}` "
                        "(url, 日付, カテゴリ, タイトル, html, 備考) "
                        "VALUES (%s, %s, %s, %s, %s, %s)",
                        (art['url'], parsed_dt, cats, art['title'], html_content, '')
                    )
                    dst_conn.commit()

                    if dst_cur.rowcount == 1:
                        inserted += 1
                        level = 'success'
                        msg   = f"挿入: {art['title'][:30]}"
                    else:
                        skipped += 1
                        level = 'info'
                        msg   = f"スキップ（既存）: {art['title'][:30]}"

                except Exception as e:
                    error += 1
                    level = 'error'
                    msg   = f"エラー: {str(e)[:60]}"
                    logger.error(f"T1201 エクスポートエラー [{art.get('url')}]: {e}")

                msg_esc = msg.replace('"', '\\"')
                yield (
                    f'data: {{"type":"progress","percent":{percent},'
                    f'"current":{i},"total":{total},'
                    f'"message":"{msg_esc}","level":"{level}"}}\n\n'
                )
                yield ' ' * 8 + '\n\n'

            yield (
                f'data: {{"type":"complete",'
                f'"total":{total},"inserted":{inserted},'
                f'"skipped":{skipped},"error":{error}}}\n\n'
            )

        except Exception as e:
            err = str(e).replace('"', '\\"').replace('\n', ' ')
            yield f'data: {{"type":"error","message":"{err}"}}\n\n'
        finally:
            if src_cur:  src_cur.close()
            if src_conn: src_conn.close()
            if dst_cur:  dst_cur.close()
            if dst_conn: dst_conn.close()

    return Response(generate(), mimetype='text/event-stream', headers=sse_headers)
# ======================================================
# Application factory
# ======================================================

def create_app():
    app = Flask(__name__)
    with app.app_context():
        setup_database_tables()
    app.register_blueprint(my_univ_news_bp, url_prefix='/my_univ_news')
    return app

@my_univ_news_bp.route('/api/salvage-images/progress')
@login_required
@admin_required
def api_salvage_images_progress():
    """
    画像サルベージ第2弾
    - 記事HTMLを取得（DriveまたはWeb）
    - img src / a href の画像・PDFをいめくらに登録
    - URLを置換した新HTMLをDriveに上書き保存
    """
    start_year  = request.args.get('start_year',  type=int)
    start_month = request.args.get('start_month', type=int)
    end_year    = request.args.get('end_year',    type=int)
    end_month   = request.args.get('end_month',   type=int)

    sse_headers = {
        'Content-Type': 'text/event-stream',
        'Cache-Control': 'no-cache',
        'X-Accel-Buffering': 'no'
    }

    @stream_with_context
    def generate():
        conn = cursor = None
        drive_folder_id = None
        try:
            from config import Config
            from fujinp.my_univ_news.drive_news_helper import (
                get_drive_credentials, get_or_create_news_folder,
                upload_html_to_drive
            )
            from googleapiclient.discovery import build

            # Drive認証
            creds, err = get_drive_credentials(Config)
            if err:
                yield f'data: {{"type":"error","message":"Drive認証エラー: {err}"}}\n\n'
                return

            service = build('drive', 'v3', credentials=creds)
            drive_folder_id = get_or_create_news_folder(service)
            if not drive_folder_id:
                yield 'data: {"type":"error","message":"Driveフォルダの取得に失敗しました"}\n\n'
                return

            conn   = get_db_connection()
            cursor = conn.cursor(dictionary=True)

            # 対象: drive_url が NOT NULL（第1弾完了済み）のもの
            conditions = ["drive_url IS NOT NULL"]
            params     = []
            if start_year and start_month:
                conditions.append("date >= %s")
                params.append(f"{start_year}.{start_month:02d}.01")
            if end_year and end_month:
                if end_month == 12:
                    conditions.append("date < %s")
                    params.append(f"{end_year + 1}.01.01")
                else:
                    conditions.append("date < %s")
                    params.append(f"{end_year}.{end_month + 1:02d}.01")

            where = " AND ".join(conditions)
            cursor.execute(
                f"SELECT id, title, url, drive_url FROM `{TBL_NEWS_ARTICLES}` "
                f"WHERE {where} ORDER BY date DESC",
                params
            )
            articles = cursor.fetchall()
            total    = len(articles)
            yield f'data: {{"type":"start","total":{total}}}\n\n'

            success = error = skipped = 0

            for i, art in enumerate(articles, 1):
                news_id     = art['id']
                article_url = art['url']
                title       = art['title']
                drive_url   = art['drive_url']
                percent     = int(i / total * 100)

                yield (f'data: {{"type":"progress","percent":{percent},'
                       f'"message":"処理中 ({i}/{total}): {news_id}","level":"info"}}\n\n')
                yield ' ' * 8 + '\n\n'

                try:
                    # DriveからファイルIDを抽出
                    m = re.search(r'/d/([a-zA-Z0-9_-]+)/', drive_url or '')
                    old_file_id = m.group(1) if m else None

                    # DriveからHTMLを取得（上書きのため）
                    html_content = None
                    if old_file_id:
                        try:
                            req = service.files().get_media(fileId=old_file_id)
                            import io as _io
                            buf = _io.BytesIO()
                            from googleapiclient.http import MediaIoBaseDownload
                            dl = MediaIoBaseDownload(buf, req)
                            done = False
                            while not done:
                                _, done = dl.next_chunk()
                            buf.seek(0)
                            html_content = buf.read().decode('utf-8')
                        except Exception as e:
                            logger.warning(f"Drive HTML取得失敗 ({news_id}): {e}")

                    # Drive取得失敗時は元サイトから再取得
                    if not html_content:
                        html_content = fetch_article_html(article_url)

                    if not html_content:
                        error += 1
                        yield (f'data: {{"type":"progress","percent":{percent},'
                               f'"message":"HTML取得失敗: {news_id}","level":"error"}}\n\n')
                        yield ' ' * 8 + '\n\n'
                        continue

                    # 画像サルベージ＆URL置換
                    replaced_html, stats = salvage_html(html_content, article_url, Config)

                    msg = (f"画像サルベージ完了: {news_id} "
                           f"(見つかった:{stats['found']} 成功:{stats['salvaged']} "
                           f"失敗:{stats['failed']})")
                    yield (f'data: {{"type":"progress","percent":{percent},'
                           f'"message":"{msg}","level":"info"}}\n\n')
                    yield ' ' * 8 + '\n\n'

                    # 旧DriveファイルをDriveから削除
                    if old_file_id:
                        delete_drive_file(Config, old_file_id)

                    # 置換済みHTMLをDriveに新規アップロード
                    result = upload_html_to_drive(
                        Config, news_id, title, replaced_html,
                        folder_id=drive_folder_id
                    )

                    if result['ok']:
                        # drive_url を更新
                        cursor.execute(
                            f"UPDATE `{TBL_NEWS_ARTICLES}` SET drive_url=%s WHERE id=%s",
                            (result['file_url'], news_id)
                        )
                        conn.commit()
                        success += 1
                        yield (f'data: {{"type":"progress","percent":{percent},'
                               f'"message":"Drive保存完了: {news_id}","level":"success"}}\n\n')
                    else:
                        error += 1
                        err_msg = result['error'].replace('"', '\\"')
                        yield (f'data: {{"type":"progress","percent":{percent},'
                               f'"message":"Drive保存失敗: {err_msg}","level":"error"}}\n\n')

                except Exception as e:
                    error += 1
                    err_msg = str(e).replace('"', '\\"')
                    yield (f'data: {{"type":"progress","percent":{percent},'
                           f'"message":"エラー ({news_id}): {err_msg}","level":"error"}}\n\n')

                yield ' ' * 8 + '\n\n'
                time.sleep(ARTICLE_DELAY)

            yield (f'data: {{"type":"complete",'
                   f'"success":{success},"error":{error},"skipped":{skipped}}}\n\n')

        except Exception as e:
            msg = str(e).replace('"', '\\"')
            yield f'data: {{"type":"error","message":"{msg}"}}\n\n'
        finally:
            if cursor: cursor.close()
            if conn:   conn.close()

    return Response(generate(), mimetype='text/event-stream', headers=sse_headers)


@my_univ_news_bp.route('/return_to_fujin')
@login_required
def return_to_fujin():
    """FUJIN-Pダッシュボードに戻る"""
    return redirect_to_dashboard()
