import sys
sys.path.insert(0, '/home/nishida')

import requests
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse
import hashlib, os, re, time, logging, mysql.connector
from db import default_db_config

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(message)s',
    handlers=[
        logging.FileHandler('/home/nishida/fujinp/migrate_local.log'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger('migrate')

STATIC_IMAGES_DIR = '/home/nishida/fujinp/my_univ_news/static/images'
STATIC_IMAGES_URL = 'https://nishida.pythonanywhere.com/my_univ_news/static/images'
ARTICLE_DELAY = 0.5

os.makedirs(STATIC_IMAGES_DIR, exist_ok=True)

REQ_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                  'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
}

def download_image(img_url, news_id):
    if not img_url or img_url.startswith('data:'):
        return img_url
    try:
        url_hash = hashlib.md5(img_url.encode()).hexdigest()[:10]
        _, ext = os.path.splitext(urlparse(img_url).path)
        ext = ext or '.jpg'
        filename = f"{news_id}_{url_hash}{ext}"
        local_path = os.path.join(STATIC_IMAGES_DIR, filename)
        if os.path.exists(local_path):
            return f"{STATIC_IMAGES_URL}/{filename}"
        resp = requests.get(img_url, headers=REQ_HEADERS, timeout=15, stream=True)
        if resp.status_code != 200:
            return img_url
        with open(local_path, 'wb') as f:
            for chunk in resp.iter_content(8192):
                f.write(chunk)
        return f"{STATIC_IMAGES_URL}/{filename}"
    except Exception as e:
        logger.error(f"画像DLエラー ({img_url}): {e}")
        return img_url

def fetch_and_localize_article(news_id, article_url):
    try:
        resp = requests.get(article_url, headers=REQ_HEADERS, timeout=30)
        if resp.status_code != 200:
            return None
        soup = BeautifulSoup(resp.text, 'html5lib')
        for img in soup.find_all('img'):
            src = img.get('src', '')
            if not src:
                continue
            img['src'] = download_image(urljoin(article_url, src), news_id)
            if 'srcset' in img.attrs:
                del img['srcset']
        for a in soup.find_all('a', href=True):
            if re.search(r'\.(jpg|jpeg|png|gif|webp|svg)(\?.*)?$', a['href'], re.I):
                a['href'] = download_image(urljoin(article_url, a['href']), news_id)
        return str(soup)
    except Exception as e:
        logger.error(f"記事取得エラー ({article_url}): {e}")
        return None

def run(start_year=None, start_month=None, end_year=None, end_month=None):
    conn = mysql.connector.connect(**default_db_config)
    cursor = conn.cursor(dictionary=True)

    # WHERE句を構築
    conditions = ["content IS NULL"]
    params = []

    if start_year and start_month:
        # dateは '2025.08.01' 形式なので文字列比較
        start_str = f"{start_year}.{start_month:02d}.01"
        conditions.append("date >= %s")
        params.append(start_str)

    if end_year and end_month:
        # 月末を含めるため翌月頭未満で比較
        if end_month == 12:
            end_str = f"{end_year + 1}.01.01"
        else:
            end_str = f"{end_year}.{end_month + 1:02d}.01"
        conditions.append("date < %s")
        params.append(end_str)

    where = " AND ".join(conditions)

    cursor.execute(
        f"SELECT COUNT(*) as cnt FROM nishida$fujinp.news_articles WHERE {where}",
        params
    )
    total = cursor.fetchone()['cnt']
    logger.info(f"処理対象合計: {total} 件")

    cursor.execute(
        f"SELECT id, url FROM nishida$fujinp.news_articles WHERE {where} ORDER BY date DESC",
        params
    )
    articles = cursor.fetchall()

    success = error = 0
    for i, art in enumerate(articles, 1):
        logger.info(f"({i}/{total}) 取得中: {art['url']}")
        html = fetch_and_localize_article(art['id'], art['url'])
        if html:
            cursor.execute(
                "UPDATE nishida$fujinp.news_articles SET content=%s WHERE id=%s",
                (html, art['id'])
            )
            conn.commit()
            success += 1
        else:
            error += 1
            logger.warning(f"取得失敗: {art['url']}")
        time.sleep(ARTICLE_DELAY)

    logger.info(f"全件完了: 成功={success}, 失敗={error}")
    cursor.close()
    conn.close()

if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description='ニュース記事をローカルにマイグレート')
    parser.add_argument('--start-year',  type=int, help='開始年 例: 2025')
    parser.add_argument('--start-month', type=int, help='開始月 例: 8')
    parser.add_argument('--end-year',    type=int, help='終了年 例: 2026')
    parser.add_argument('--end-month',   type=int, help='終了月 例: 2')
    args = parser.parse_args()

    run(
        start_year=args.start_year,
        start_month=args.start_month,
        end_year=args.end_year,
        end_month=args.end_month
    )
