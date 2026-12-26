"""
my_calendar (まいかれ) - 個人カレンダーアプリ
user_accountから見たシンプルな個人カレンダー。
セルビュー（月格子）とフロービュー（時系列ストリップ）の2モードを提供する。
"""
from flask import Blueprint

my_calendar_bp = Blueprint(
    'my_calendar',
    __name__,
    template_folder='templates',
    url_prefix='/my_calendar'
)

from . import routes
