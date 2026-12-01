from pathlib import Path

from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker

from .models import Base


def connect(url: str):
    if url.startswith("sqlite:///"):
        Path(url.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(url, pool_pre_ping=True, connect_args={"check_same_thread": False, "timeout": 30} if url.startswith("sqlite:") else {})
    if url.startswith("sqlite:"):
        @event.listens_for(engine, "connect")
        def sqlite_pragmas(connection, _):
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA journal_mode=WAL")
    return engine, sessionmaker(engine, expire_on_commit=False)


def initialize(engine):
    # Version 1 bootstrap. Only the explicit init command mutates the schema.
    # Serialize initialization so multiple starts cannot race in PostgreSQL.
    with engine.begin() as connection:
        if engine.dialect.name == "postgresql":
            connection.execute(text("SELECT pg_advisory_xact_lock(721953101)"))
        Base.metadata.create_all(connection)
        connection.execute(text("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY)"))
        existing = connection.execute(text("SELECT version FROM schema_version")).scalars().all()
        if existing and existing != [1]:
            raise RuntimeError("Unsupported database schema; migration required")
        if not existing:
            connection.execute(text("INSERT INTO schema_version(version) VALUES (1)"))


def check_schema(engine):
    with engine.connect() as connection:
        if connection.execute(text("SELECT version FROM schema_version")).scalars().all() != [1]:
            raise RuntimeError("Run ai-executor init before starting services")
