"""
オフィスアワー管理システム
"""
from flask import Blueprint

office_hour_ms_bp = Blueprint('office_hour_ms', __name__,
                              template_folder='templates',
                              static_folder='static')

from . import office_hour_ms_routes
