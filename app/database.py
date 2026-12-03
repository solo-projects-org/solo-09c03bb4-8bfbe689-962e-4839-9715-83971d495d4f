"""SQLite 引擎 / 会话 / 建表。"""
from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app import config


class Base(DeclarativeBase):
    pass


# SQLite 文件库的父目录可能尚不存在（如全新检出后的 data/），先建好。
if config.DATABASE_URL.startswith("sqlite:///"):
    _db_file = config.DATABASE_URL[len("sqlite:///"):]
    if _db_file and _db_file != ":memory:":
        Path(_db_file).expanduser().parent.mkdir(parents=True, exist_ok=True)

_connect_args = (
    {"check_same_thread": False}
    if config.DATABASE_URL.startswith("sqlite")
    else {}
)
engine = create_engine(
    config.DATABASE_URL,
    connect_args=_connect_args,
    future=True,
)


if config.DATABASE_URL.startswith("sqlite"):

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragmas(dbapi_conn, _record):  # noqa: ANN001
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.close()


SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)


def init_db() -> None:
    """创建所有表（导入模型以注册元数据）。"""
    from app import models  # noqa: F401  pylint: disable=import-outside-toplevel

    Base.metadata.create_all(engine)


def drop_all() -> None:
    from app import models  # noqa: F401  pylint: disable=import-outside-toplevel

    Base.metadata.drop_all(engine)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
