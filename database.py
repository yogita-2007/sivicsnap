from pathlib import Path
import logging

_engine = None
_database_path = None


def configure_database(path: Path) -> None:
    global _engine, _database_path
    resolved_path = path.resolve()
    if _database_path == resolved_path and _engine is not None:
        return
    if _engine is not None:
        _engine.dispose()
    _database_path = resolved_path
    _engine = None
    try:
        from sqlalchemy import create_engine, event

        from models import Base

        _engine = create_engine(
            f"sqlite:///{resolved_path.as_posix()}",
            connect_args={"check_same_thread": False},
        )

        @event.listens_for(_engine, "connect")
        def enable_foreign_keys(dbapi_connection, _):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        Base.metadata.create_all(_engine)
    except ImportError as exc:
        # Some Windows environments block SQLAlchemy's optional native extension.
        # The SQLite schema and app continue to work through sqlite3 in that case.
        logging.getLogger("civicsnap.database").warning(
            "SQLAlchemy could not load; using the SQLite compatibility backend: %s", exc
        )
        _engine = None
