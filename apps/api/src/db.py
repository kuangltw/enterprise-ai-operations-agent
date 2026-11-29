"""共用 Agent 應用資料庫連線池。"""

from sqlalchemy import create_engine

from .settings import settings

# 取用連線前先探測是否仍有效；索引 Worker 的專用脫敏連線不應沿用此共用 Engine。
engine = create_engine(settings.database_url, pool_pre_ping=True)
