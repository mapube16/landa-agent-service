"""LangGraph ``AsyncPostgresSaver`` async-context-manager factory for the lifespan.

Per CONTEXT.md D-06 (Two-Pool model) + RESEARCH.md Pattern 1 + Pitfall 1:

- The checkpointer connects to the SAME Postgres database as the SQLAlchemy
  app engine, but via the **psycopg 3** driver (the only driver LangGraph
  ships against for ``AsyncPostgresSaver``). The two pools are independent
  by design (D-06) — pool exhaustion in one doesn't poison the other.

- ``build_checkpointer_cm`` returns an async context manager over a psycopg
  pool with connection checks (NOT ``from_conn_string``: one connection that
  never reconnects after a Postgres restart). The lifespan must use it with
  **explicit** ``__aenter__`` / ``__aexit__`` (NOT the textbook
  ``async with`` block). The textbook pattern traps long-running servers
  because the surrounding scope never exits — the Medium write-up "I Built
  a LangGraph + FastAPI Agent... and Spent Days Fighting Postgres"
  documents the exact failure mode.

  The lifespan idiom in ``main.py`` (plan 01-04) is therefore::

      cm = build_checkpointer_cm()
      app.state.checkpointer = await cm.__aenter__()
      app.state._checkpointer_cm = cm  # retained for shutdown
      yield
      await app.state._checkpointer_cm.__aexit__(None, None, None)

- ``setup()`` (creation of ``checkpoints``, ``checkpoint_blobs``,
  ``checkpoint_writes``, ``checkpoint_migrations`` tables) is handled by the
  alembic migration ``0001_initial_schema`` so bootstrap order is deterministic.
  ``setup()`` is idempotent — re-running it after alembic has already created
  the tables is safe (LangGraph maintains its own ``checkpoint_migrations``
  table to skip already-applied DDL).

- The conn string passed here is the RAW Postgres URL (``postgresql://…``),
  NOT the ``postgresql+asyncpg://`` SQLAlchemy variant. psycopg 3 understands
  the raw scheme directly; ``+asyncpg`` would break the parser.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from app.config.settings import settings


def build_checkpointer_cm() -> AbstractAsyncContextManager[AsyncPostgresSaver]:
    """Return the (not-yet-entered) async context manager for ``AsyncPostgresSaver``.

    The lifespan owns entering/exiting this context manager exactly once —
    see module docstring for the canonical idiom.

    Connection-count budget (paired with ``app.config.db.create_db_engine``,
    per CONTEXT.md D-06): psycopg's connection management here is internal to
    LangGraph's saver — under v1 traffic it holds at most a handful of conns,
    leaving the asyncpg pool (15 conns) the dominant contributor to the
    ~30-conn budget vs Postgres ``max_connections=100``.
    """
    # statement_timeout: sin esto, una query colgada en este pool (que respalda
    # CADA turno del grafo de LangGraph) no tiene límite. libpq/psycopg leen
    # `options=-c statement_timeout=<ms>` como GUC de conexión.
    conn_string = settings.postgres.url.get_secret_value()
    sep = "&" if "?" in conn_string else "?"
    conn_string = f"{conn_string}{sep}options=-c%20statement_timeout%3D20000"
    return _pooled_saver(conn_string)


@asynccontextmanager
async def _pooled_saver(conn_string: str) -> AsyncIterator[AsyncPostgresSaver]:
    # Pool con check en vez de from_conn_string: este abre UNA conexión para
    # toda la vida del proceso y no reconecta. El 13-dic-2026 Railway reinició
    # Postgres (vuln-remediation) y cada turno del grafo falló con
    # OperationalError hasta reiniciar el servicio. check_connection descarta
    # la conexión muerta y abre otra antes de prestarla.
    # kwargs = los mismos que from_conn_string (autocommit lo exige setup()).
    pool = AsyncConnectionPool(
        conninfo=conn_string,
        min_size=1,
        max_size=5,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        check=AsyncConnectionPool.check_connection,
        open=False,
    )
    await pool.open()
    try:
        yield AsyncPostgresSaver(conn=pool)
    finally:
        await pool.close()


__all__ = [
    "build_checkpointer_cm",
]
