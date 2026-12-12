from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Connection, Engine

from .config import Settings

ROOT = Path(__file__).resolve().parents[1]


def database(settings: Settings, target: str) -> Engine:
    settings.data.mkdir(parents=True, exist_ok=True, mode=0o700)
    engine = create_engine(settings.db_url(target), pool_pre_ping=True)
    if engine.dialect.name == "sqlite":

        @event.listens_for(engine, "connect")
        def pragmas(dbapi, _):
            dbapi.execute("PRAGMA busy_timeout=10000")
            dbapi.execute("PRAGMA foreign_keys=ON")
            dbapi.execute("PRAGMA journal_mode=WAL")
            dbapi.execute("PRAGMA synchronous=FULL")

    return engine


def config_for(target: str):
    if target not in ("cloud", "station"):
        raise ValueError("cloud or station")
    cfg = Config()
    cfg.set_main_option("path_separator", "os")
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.set_main_option("version_locations", str(ROOT / "migrations" / target))
    return cfg


@lru_cache(maxsize=2)
def schema_head(target: str):
    return ScriptDirectory.from_config(config_for(target)).get_current_head()


def migrate(settings: Settings, target: str, revision="head"):
    cfg = config_for(target)
    cfg.attributes.update(settings=settings, target=target)
    if revision == "base":
        command.downgrade(cfg, revision)
    else:
        command.upgrade(cfg, revision)


class DB:
    def __init__(self, conn: Connection):
        self.conn = conn
        self.postgres = conn.dialect.name == "postgresql"

    def run(self, sql: str, **params):
        return self.conn.execute(text(sql), params)

    def one(self, sql: str, **params):
        row = self.run(sql, **params).mappings().first()
        return dict(row) if row is not None else None

    def rows(self, sql: str, **params):
        return [dict(row) for row in self.run(sql, **params).mappings()]

    def value(self, sql: str, **params):
        return self.run(sql, **params).scalar()

    def insert(self, table: str, **values):
        # Table and column names are supplied only by the application.
        cols = ", ".join(values)
        binds = ", ".join(f":{col}" for col in values)
        self.run(f"INSERT INTO {table} ({cols}) VALUES ({binds})", **values)

    def lock(self, key: str):
        if self.postgres:
            self.run("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))", key=key)


@contextmanager
def tx(engine: Engine, *, read=False) -> Iterator[DB]:
    with engine.connect() as conn:
        with conn.begin():
            if engine.dialect.name == "sqlite":
                conn.exec_driver_sql("BEGIN" if read else "BEGIN IMMEDIATE")
            yield DB(conn)
