"""
urls - ウラルス
URLと関連メタデータを管理する個人・組織知識アーカイブシステム。
URLにタイムスタンプ・情報源・タグを関連付け、索引として機能する。
"""
from flask import Blueprint

urls_bp = Blueprint(
    'urls',
    __name__,
    template_folder='templates',
    url_prefix='/urls'
)

from . import routes
