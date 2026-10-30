"""数据库连接层。

运行时统一使用只读账号（nl2sql_readonly），配合 SQL 校验形成双层防线：
即使 LLM 生成的 SQL 通过了 AST 校验，也天然无法执行任何写操作。
"""
import pymysql
from pymysql.cursors import DictCursor

from app.config import settings


def get_readonly_conn() -> pymysql.connections.Connection:
    """建立只读账号连接，带超时保护。"""
    return pymysql.connect(
        host=settings.db_host,
        port=settings.db_port,
        user=settings.db_user,
        password=settings.db_password,
        database=settings.db_name,
        charset="utf8mb4",
        cursorclass=DictCursor,
        connect_timeout=5,
        read_timeout=settings.execute_timeout,  # 执行超时保护
        write_timeout=5,
        autocommit=True,
    )


def get_admin_conn() -> pymysql.connections.Connection:
    """建立管理员连接，仅用于初始化建库/建表/灌数据（scripts/init_db.py）。"""
    return pymysql.connect(
        host=settings.db_host,
        port=settings.db_port,
        user=settings.db_admin_user,
        password=settings.db_admin_password,
        charset="utf8mb4",
        cursorclass=DictCursor,
        connect_timeout=5,
        read_timeout=30,
        write_timeout=30,
        autocommit=True,
    )
