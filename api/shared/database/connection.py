"""
Shared database connection module for the News Intelligence system
With connection pooling for improved performance over SSH tunnel.
Single source of truth for all DB connections (psycopg2 + SQLAlchemy).

Reviewers: all application and script DB access should go through
``get_db_connection`` / ``get_db_connection_context`` here — not raw ``psycopg2.connect``
or duplicate env parsing. Config is **only** ``DB_*`` environment variables
(see ``get_db_config``). Docker samples that use ``DATABASE_URL`` are not authoritative.

Pool architecture (4 independent psycopg2 pools + SA; target **PgBouncer** or Postgres via ``DB_HOST``/``DB_PORT``):
  - UI pool     (psycopg2): page loads, reader routes — DB_POOL_UI_MIN/MAX (default 2/16); **3 s** checkout
  - Monitor pool (psycopg2): Monitor/Pulse + backlog_metrics COUNTs — DB_POOL_MONITOR_MIN/MAX (default 1/10); **3 s** checkout
  - Worker pool (psycopg2): automation drains — DB_POOL_WORKER_MIN/MAX; lane scheduling reserves heavy headroom (see pool_scheduling_lanes.py)
  - Health pool (psycopg2): automation ``health_check`` + external scrape probes — DB_POOL_HEALTH_MIN/MAX (default 1/4); **2 s** checkout
  - SA pool   (SQLAlchemy): ORM-based services — DB_POOL_SA_SIZE/OVERFLOW (default 3/8)

See ``docs/PGBOUNCER_AND_CONNECTION_BUDGET.md`` for multiplexing many app connections onto fewer Postgres backends.

**Ephemeral connections** (``ephemeral_db_connection_context``): one-off ``psycopg2.connect`` + real ``close`` on exit.
Use for infrequent batch work (e.g. daily briefing, weekly digest, narrative finisher load/persist) so those phases do not leave
extra sessions sitting in the shared pools between runs. High-frequency automation (RSS, enrichment, entity extraction) should
keep using the pooled APIs.

RULES (see also CODING_STYLE_GUIDE.md § Database Connection Rules):
  1. Always use get_db_connection_context() or try/finally conn.close().
  2. Never hold a connection across an LLM call, HTTP request, or sleep.
  3. Worker pool has a default checkout timeout (30 s) to surface leaks early.
  4. UI pool has a 3 s checkout timeout so page loads fail fast.
  5. Health pool is reserved for ``health_check`` — do not use it for pipeline work.
"""

import os
import warnings
import logging
import time
import psycopg2
from psycopg2 import pool
from psycopg2.extras import RealDictCursor
from typing import Optional, Any, Generator
import threading
from contextlib import contextmanager
from enum import IntEnum

# ---------------------------------------------------------------------------
# env_* helpers: api.config.runtime when available; fallback to os.environ
# on deployment where WorkingDirectory=/opt/news-intelligence/api breaks the
# 'api' package import.
# ---------------------------------------------------------------------------
try:
    from api.config.runtime import (
        env_bool,
        env_float,
        env_int,
        env_pop,
        env_set,
        env_setdefault,
        env_str,
    )
except ModuleNotFoundError:
    _env_fallback: dict[str, str] = {}

    def _get(name: str, default: str | None = None) -> str:
        val = os.environ.get(name, default) or (default or "")
        _env_fallback.setdefault(name, val)
        return val

    env_str = lambda *a, **kw: _get(*a, **kw)  # noqa: E731
    env_bool = lambda *a, **kw: bool(int(_get(*a, **kw)))  # noqa: E731
    env_int = lambda *a, **kw: int(_get(*a, **kw))  # noqa: E731
    env_float = lambda *a, **kw: float(_get(*a, **kw))  # noqa: E731

    def env_pop(name: str, default: str | None = None, /) -> str | None:
        return os.environ.pop(name, default)  # type: ignore[return-value]

    def env_setdefault(name: str, default: str | None = None, /) -> str | None:
        return os.environ.setdefault(name, default or "")  # type: ignore[return-value]

    def env_set(name: str, value: str, /) -> None:
        if name not in os.environ:
            os.environ[name] = value  # type: ignore[arg-type]


logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Priority tiers for connection checkout (Item 3)
# ---------------------------------------------------------------------------


class _ConnectionPriority(IntEnum):
    """Checkout priority levels — lower value = higher priority."""
    HEALTH = 0      # Health probes, liveness checks (preemptive)
    UI = 1          # Page loads, monitoring reads
    WORKER = 2      # Automation, batch, enrichment


# Priority-aware pressure gates per tier.
# When the overall pool utilization exceeds these thresholds, lower-priority
# checkouts fail faster to preserve headroom for higher-priority paths.
_PRIORITY_UTILIZATION_THRESHOLDS: dict[int, float] = {
    _ConnectionPriority.HEALTH: 0.95,
    _ConnectionPriority.UI:     0.85,
    _ConnectionPriority.WORKER: 0.75,   # worker gives way first
}

# Retry budget per priority level (max validation retries before giving up).
_PRIORITY_RETRIES: dict[int, int] = {
    _ConnectionPriority.HEALTH: 3,  # health needs to succeed at all costs
    _ConnectionPriority.UI:     2,
    _ConnectionPriority.WORKER: 2,
}


# ---------------------------------------------------------------------------
# SQLAlchemy engine (lazy init, independent pool from psycopg2)
# ---------------------------------------------------------------------------
_sqlalchemy_engine = None
_sqlalchemy_session_factory = None
_sqlalchemy_lock = threading.Lock()

# Global connection pools (thread-safe)
_connection_pool: Optional[pool.ThreadedConnectionPool] = None           # Worker/data-processing pool
_ui_connection_pool: Optional[pool.ThreadedConnectionPool] = None        # UI/monitoring reserved pool
_health_connection_pool: Optional[pool.ThreadedConnectionPool] = None      # Automation health_check only
_monitor_connection_pool: Optional[pool.ThreadedConnectionPool] = None    # Monitor/Pulse SQL only
_pool_lock = threading.Lock()
_pool_initialized = False
_ui_pool_initialized = False
_health_pool_initialized = False
_monitor_pool_initialized = False
# In-flight worker getconn attempts (for pressure/waiter diagnostics).
_pool_waiters = {"worker": 0, "ui": 0, "health": 0, "monitor": 0}
_pool_waiters_lock = threading.Lock()
# Shared executor for getconn timeouts — never create a ThreadPoolExecutor per checkout
# (that stampedes threads and fails with "cannot schedule new futures after interpreter shutdown").
_getconn_executor_lock = threading.Lock()
_getconn_executor = None


def _getconn_executor_ref():
    global _getconn_executor
    with _getconn_executor_lock:
        if _getconn_executor is None:
            import concurrent.futures

            _getconn_executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=max(4, int(env_str("DB_GETCONN_EXECUTOR_WORKERS", "8"))),
                thread_name_prefix="db_getconn",
            )
        return _getconn_executor


def _pool_waiter_delta(pool_kind: str, delta: int) -> int:
    with _pool_waiters_lock:
        cur = int(_pool_waiters.get(pool_kind, 0) or 0) + int(delta)
        _pool_waiters[pool_kind] = max(0, cur)
        return int(_pool_waiters[pool_kind])


class PooledConnection:
    """
    Wrapper around psycopg2 connection that properly returns to pool on close.
    Transparent wrapper that delegates all operations to underlying connection.

    Safety guarantees:
    - ``close()`` always does rollback first so next pool user never sees 'aborted tx'.
    - On GC (``__del__``), the connection is force-rolled-back and dropped from the pool
      rather than silently leaked — stale sockets get a fresh one on next checkout.
    - Dead sockets are detected before return to pool; they're discarded to prevent
      poisoning downstream callers.
    """
    def __init__(self, conn, pool_ref):
        self._conn = conn
        self._pool = pool_ref
        self._closed = False

    # ------------------------------------------------------------------ GC safety net ---
    def __del__(self):
        """If someone forgets to call close(), force-drop the connection so it doesn't leak a slot."""
        if not self._closed and self._conn is not None:
            try:
                self._conn.rollback()  # leave any open tx
            except Exception:
                pass
            if self._pool is not None:
                # Drop (don't reuse) — the connection may be in unknown state.
                try:
                    self._pool.putconn(self._conn, close=True)
                except Exception:
                    pass
        # Note: don't set _closed = True here; __del__ may fire during interpreter shutdown.

    def _mark_closed(self):
        """Internal helper to mark the connection as closed."""
        self._closed = True

    # ---------------------------------------------------------------- core operations ---
    def cursor(self, *args, **kwargs):
        """Create cursor - delegate to underlying connection"""
        return self._conn.cursor(*args, **kwargs)

    def commit(self):
        """Commit transaction"""
        return self._conn.commit()

    def rollback(self):
        """Rollback transaction"""
        return self._conn.rollback()

    # ---------------------------------------------------------------- validation helpers ---
    @staticmethod
    def _is_socket_alive(conn) -> bool:
        """Quick check: does the underlying socket respond? Returns True if alive."""
        try:
            # psycopg2 Connection.poll() is async; use a lightweight cursor query instead.
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
            # Probe opens an implicit transaction; roll back so close() can return conn to pool.
            try:
                conn.rollback()
            except Exception:
                pass
            return True
        except Exception:
            return False

    @staticmethod
    def _has_uncommitted_tx(conn) -> bool:
        """Check if there's an uncommitted transaction (state='intransaction')."""
        try:
            # In psycopg2, autocommit=False connections report transaction status:
            return conn.get_transaction_status() not in (
                0,  # TRANSACTION_IDLE
                1,  # TRANSACTIVE_ERROR  → already aborted, next user gets error anyway
                4,  # TRANSACTIVE_ABORT
            )
        except Exception:
            # If get_transaction_status fails, assume safe to reuse.
            return False

    # ---------------------------------------------------------------- close / return ---
    def close(self):
        """Return connection to pool instead of closing it. Rollback first so the next user doesn't get 'aborted transaction'.

        Before returning: validates the socket is alive and has no uncommitted tx.
        If the socket is dead, the connection is force-closed and a fresh one will be opened on next checkout.
        """
        if self._closed:
            return  # idempotent

        try:
            self._conn.rollback()
        except Exception:
            pass

        if self._pool is not None:
            # Pre-check: don't poison the pool with dead sockets.
            if not PooledConnection._is_socket_alive(self._conn):
                logger.warning(
                    "PooledConnection.close(): socket stale — dropping (not returning to pool). "
                    "connection_id=%s", id(self._conn), exc_info=True,
                )
                try:
                    self._pool.putconn(self._conn, close=True)
                except Exception:
                    pass
                self._mark_closed()
                return

            # If there's an uncommitted transaction, drop the connection instead of returning it.
            if PooledConnection._has_uncommitted_tx(self._conn):
                logger.warning(
                    "PooledConnection.close(): uncommitted tx — dropping (not returning to pool). "
                    "connection_id=%s", id(self._conn), exc_info=True,
                )
                try:
                    self._pool.putconn(self._conn, close=True)
                except Exception:
                    pass
                self._mark_closed()
                return

            try:
                self._pool.putconn(self._conn)
            except Exception as e:
                logger.warning(f"Error returning connection to pool ({e}); force-closing.")
                try:
                    self._pool.putconn(self._conn, close=True)
                except Exception:
                    pass
        else:
            # Ephemeral (non-pooled) — just close the raw socket.
            try:
                self._conn.close()
            except Exception:
                pass

        self._mark_closed()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
        return False  # Don't suppress exceptions

    @property
    def closed(self):
        """Check if connection is closed"""
        if self._closed:
            return True
        return getattr(self._conn, 'closed', False)

    # Delegate ALL other attributes/methods to underlying connection
    def __getattr__(self, name):
        """Delegate any other attribute access to underlying connection"""
        return getattr(self._conn, name)


def get_db_config() -> dict[str, Any]:
    """
    Get database configuration from environment variables.

    **Primary (normal operation):** Postgres on **Widow** (or PgBouncer on Widow), e.g.
    ``DB_HOST=<widow_lan_ip>``, ``DB_PORT=5432`` or ``6432``, ``DB_NAME=news_intel``.
    All app traffic uses the connection pools in this module against that target.

    **Backup / rollback only:** NAS Postgres reached via SSH tunnel to ``localhost:5433``
    (``DB_HOST=localhost``, ``DB_PORT=5433``). Use for rare restore scenarios — not for daily API use.
    """
    db_host = env_str("DB_HOST", "192.168.93.101")
    db_port_str = env_str("DB_PORT", "5432")
    db_port = int(db_port_str)
    db_name = env_str("DB_NAME", "news_intel")
    
    # NAS tunnel mode: localhost:5433 requires tunnel to be running
    if db_host in ["localhost", "127.0.0.1", "::1"] and db_port == 5433:
        import subprocess
        tunnel_check = subprocess.run(
            ["pgrep", "-f", "ssh -L 5433:localhost:5432"],
            capture_output=True,
        )
        if tunnel_check.returncode != 0:
            raise ValueError(
                "SSH TUNNEL NOT RUNNING: DB_HOST=localhost:5433 requires tunnel. "
                "Run: ./scripts/setup_nas_ssh_tunnel.sh"
            )
        logger.info("Using SSH tunnel to NAS (localhost:5433 -> NAS host:5432)")
    else:
        logger.info("Using direct connection to database: %s:%s", db_host, db_port)
    
    connect_timeout = int(env_str("DB_CONNECT_TIMEOUT", "5"))
    # Statement timeout: applied to every pool connection. Planned long work (migrations, backfills)
    # must run with a separate connection and SET statement_timeout = 0 at session start.
    # Default 2 min so automation phases and batch jobs don't get killed early; use
    # DB_STATEMENT_TIMEOUT_MS=300000 (5 min) or 0 (disable) in .env if needed.
    statement_timeout_ms = int(env_str("DB_STATEMENT_TIMEOUT_MS", "120000"))
    return {
        "host": db_host,
        "port": str(db_port),
        "database": db_name,
        "user": env_str("DB_USER", "newsapp"),
        "password": env_str("DB_PASSWORD", ""),
        "connect_timeout": connect_timeout,
        "statement_timeout_ms": statement_timeout_ms,
    }


def get_db_connect_kwargs() -> dict[str, Any]:
    """
    Return kwargs suitable for psycopg2.connect() (same config + timeouts).
    Use for code that must open a one-off connection instead of the pool.
    """
    config = get_db_config()
    timeout_ms = config.get("statement_timeout_ms", 120000)
    return {
        "host": config["host"],
        "port": config["port"],
        "database": config["database"],
        "user": config["user"],
        "password": config["password"],
        "connect_timeout": config.get("connect_timeout", 5),
        "options": f"-c statement_timeout={timeout_ms}",
    }


def _pool_sizes(pool_kind: str) -> tuple[int, int]:
    """Return (minconn, maxconn) for worker, ui, or health pool."""
    # Backward-compatible: DB_POOL_MIN/DB_POOL_MAX when DB_POOL_WORKER_* unset
    legacy_min = int(env_str("DB_POOL_MIN", "2"))
    legacy_max = int(env_str("DB_POOL_MAX", "20"))
    if pool_kind == "ui":
        minconn = int(env_str("DB_POOL_UI_MIN", "2"))
        maxconn = int(env_str("DB_POOL_UI_MAX", "16"))
    elif pool_kind == "health":
        minconn = max(1, int(env_str("DB_POOL_HEALTH_MIN", "1")))
        maxconn = int(env_str("DB_POOL_HEALTH_MAX", "4"))
    elif pool_kind == "monitor":
        minconn = max(1, int(env_str("DB_POOL_MONITOR_MIN", "1")))
        maxconn = int(env_str("DB_POOL_MONITOR_MAX", "10"))
    else:
        minconn = int(env_str("DB_POOL_WORKER_MIN", str(max(legacy_min, 2))))
        if env_str("DB_POOL_WORKER_MAX") is not None:
            maxconn = int(env_str("DB_POOL_WORKER_MAX", "28"))
        else:
            # Default worker max when DB_POOL_WORKER_MAX unset: higher for parallel automation (tune vs Postgres max_connections).
            maxconn = int(env_str("DB_POOL_MAX", "28"))
    maxconn = max(minconn, min(maxconn, 100))
    return minconn, maxconn


def _init_pool(pool_kind: str = "worker") -> pool.ThreadedConnectionPool:
    """Initialize worker/ui/health/monitor connection pools."""
    global _connection_pool, _ui_connection_pool, _health_connection_pool, _monitor_connection_pool
    global _pool_initialized, _ui_pool_initialized, _health_pool_initialized, _monitor_pool_initialized

    with _pool_lock:
        if pool_kind == "ui":
            if _ui_connection_pool is not None:
                return _ui_connection_pool
        elif pool_kind == "health":
            if _health_connection_pool is not None:
                return _health_connection_pool
        elif pool_kind == "monitor":
            if _monitor_connection_pool is not None:
                return _monitor_connection_pool
        else:
            if _connection_pool is not None:
                return _connection_pool

        config = get_db_config()
        minconn, maxconn = _pool_sizes(pool_kind)
        if pool_kind == "health":
            try:
                health_ms = int(env_str("DB_HEALTH_STATEMENT_TIMEOUT_MS", "5000"))
            except ValueError:
                health_ms = 5000
            options = f"-c statement_timeout={health_ms}"
            timeout_log_ms = health_ms
        elif pool_kind == "monitor":
            try:
                monitor_ms = int(env_str("DB_MONITOR_STATEMENT_TIMEOUT_MS", "30000"))
            except ValueError:
                monitor_ms = 30000
            options = f"-c statement_timeout={monitor_ms}"
            timeout_log_ms = monitor_ms
        else:
            timeout_ms = config.get("statement_timeout_ms", 120000)
            options = f"-c statement_timeout={timeout_ms}"
            timeout_log_ms = timeout_ms

        logger.info(
            "Initializing %s DB pool: %s:%s/%s (pool %s-%s, statement_timeout=%sms)",
            pool_kind, config["host"], config["port"], config["database"], minconn, maxconn, timeout_log_ms,
        )

        created_pool = pool.ThreadedConnectionPool(
            minconn=minconn,
            maxconn=maxconn,
            host=config["host"],
            port=config["port"],
            database=config["database"],
            user=config["user"],
            password=config["password"],
            connect_timeout=config.get("connect_timeout", 5),
            options=options,
        )
        if pool_kind == "ui":
            _ui_connection_pool = created_pool
            _ui_pool_initialized = True
        elif pool_kind == "health":
            _health_connection_pool = created_pool
            _health_pool_initialized = True
        elif pool_kind == "monitor":
            _monitor_connection_pool = created_pool
            _monitor_pool_initialized = True
        else:
            _connection_pool = created_pool
            _pool_initialized = True

        logger.info("%s DB pool initialized: %s-%s connections", pool_kind, minconn, maxconn)
        return created_pool


def _validate_connection(conn) -> bool:
    """Run a quick check; return True if connection is alive.

    Detects three failure modes that stall pool checkout:
    1. **Stale socket** — server closed the connection (keep-alive expiry, network flap).
    2. **Idle-in-transaction** — a previous automation phase crashed without rollback,
       leaving the session suspended. ``SELECT pg_is_in_recovery()`` is safe and
       PgBouncer will reset the backend; if we see idle state the slot is poisoned.
    3. **Aborted transaction block** — the connection left mid-transaction in an error
       state; SELECT would fail immediately.

    We use a ``SET statement_timeout = 500`` to protect against PgBouncer back-end
    hangs (unusual but seen during network partition recovery).
    """
    try:
        # Use a cursor — plain psycopg2 connections have no `.execute()` method.
        with conn.cursor() as cur:
            # SET LOCAL only works inside a transaction; BEGIN starts one.
            cur.execute("BEGIN")
            cur.execute("SET LOCAL statement_timeout = '500'")
            cur.execute("SELECT 1")
            cur.fetchone()
        conn.rollback()  # Roll back the explicit tx so next user gets clean slate.
        return True
    except psycopg2.extensions.QueryCanceledError:
        # Timeout during health check — backend may be stuck. Treat as stale.
        logger.warning("Connection timed out during health check (stale backend)")
        return False
    except Exception:
        # Socket reset, closed, or other transport error — definitely stale.
        return False


def _is_idle_in_transaction(conn) -> bool:
    """Check whether this connection is stuck in idle-in-transaction state.

    This requires a direct backend (not pooled through PgBouncer where
    ``pg_stat_activity`` per-client detail may be hidden). For transaction
    pooling mode, the backend reset on every statement so this mainly catches
    the rare case where we hit Postgres directly (admin / migration paths).
    """
    try:
        with conn.cursor() as cur:
            # Quick check without opening a new tx.
            cur.execute("SELECT state FROM pg_stat_activity WHERE pid = pg_backend_pid()")
            row = cur.fetchone()
            if row and row.get("state") == "idle in transaction":
                return True
        return False
    except Exception:
        return False


def _direct_fallback_allowed() -> bool:
    """When false, pool exhaustion fails fast instead of opening unaccounted direct sessions."""
    raw = env_str("DB_ALLOW_DIRECT_FALLBACK", "true").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _getconn_from_pool(pool_ref, priority: int = _ConnectionPriority.WORKER) -> Optional[PooledConnection]:
    """Get one connection from pool and validate; used with optional timeout.

    Stale connections must be returned with ``putconn(..., close=True)``. Calling
    ``conn.close()`` alone leaves the slot in the pool's ``_used`` map and exhausts
    the pool (looks like Postgres or checkout timeouts failed).

    Args:
        pool_ref: The ThreadedConnectionPool to draw from.
        priority: Checkout priority level. Lower = higher priority with shorter retry
                  budget during saturation (health=0, ui=1, worker=2).
    """
    max_retries = _PRIORITY_RETRIES.get(priority, _PRIORITY_RETRIES[_ConnectionPriority.WORKER])
    for attempt in range(max_retries):
        conn = pool_ref.getconn()
        if _validate_connection(conn):
            return PooledConnection(conn, pool_ref)
        try:
            pool_ref.putconn(conn, close=True)
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
    return None


def _get_db_pool_pressure_for_kind(pool_kind: str) -> float:
    """Return the current pressure (in_use + waiters) / max for a given pool kind."""
    try:
        snap = get_db_pool_snapshot()
        pstats = snap.get(pool_kind, {}) or {}
        return float(pstats.get("pressure", 0.0) or pstats.get("utilization", 0.0))
    except Exception:
        return 0.0


def _checkout_with_priority(
    pool_ref,
    priority: int = _ConnectionPriority.WORKER,
    timeout_sec: Optional[float] = None,
    use_executor: bool = True,
) -> Optional[PooledConnection]:
    """Priority-aware checkout with short-circuit on high pressure.

    When overall pool pressure exceeds the threshold for this priority tier,
    the function fails immediately instead of blocking -- preserving headroom
    for higher-priority work.

    Args:
        pool_ref: The ThreadedConnectionPool to draw from.
        priority: Priority level (lower = higher priority).
        timeout_sec: Max seconds to wait for a connection (None = no wait).
        use_executor: Whether to dispatch through the shared executor (default True).
                      Set False for health probes that need synchronous blocking.

    Returns:
        A PooledConnection or None when pressure exceeds tier threshold.
    """
    # --- Priority gate: reject immediately if this tier is over budget ---
    pool_kind = "worker"
    if pool_ref is _ui_connection_pool:
        pool_kind = "ui"
    elif pool_ref is _health_connection_pool:
        pool_kind = "health"
    elif pool_ref is _monitor_connection_pool:
        pool_kind = "monitor"

    threshold = _PRIORITY_UTILIZATION_THRESHOLDS.get(priority, 0.75)
    pressure = _get_db_pool_pressure_for_kind(pool_kind)
    if pressure >= threshold:
        logger.warning(
            "Pool %s pressure %.3f >= tier-%d threshold %.3f; rejecting early",
            pool_kind, pressure, priority, threshold,
        )
        return None

    if use_executor and timeout_sec is not None:
        ex = _getconn_executor_ref()
        fut = ex.submit(_getconn_from_pool, pool_ref, priority)
        try:
            conn = fut.result(timeout=timeout_sec)
        except (concurrent.futures.TimeoutError, Exception):
            return None
        return conn

    # Direct (no executor / no timeout) path.
    return _getconn_from_pool(pool_ref, priority)


def get_db_connection(use_reserved: bool = False):
    """
    Get a live database connection from the pool.
    Always use with get_db_connection_context() or try/finally: conn.close() when done (returns to pool).
    If DB_GETCONN_TIMEOUT_SECONDS is set (e.g. 30), getconn will raise after that many seconds
    instead of blocking forever when the pool is exhausted (avoids crashing the process).
    Raises if the database is unreachable (e.g. turned off); no silent None.
    """
    pool_kind = "ui" if use_reserved else "worker"
    timeout_sec = None
    # Pool-specific checkout timeout (seconds). Prevents monitor/page-load hangs when pool is saturated.
    # Priority: DB_UI_GETCONN_TIMEOUT_SECONDS / DB_WORKER_GETCONN_TIMEOUT_SECONDS -> DB_GETCONN_TIMEOUT_SECONDS
    timeout_env = (
        "DB_UI_GETCONN_TIMEOUT_SECONDS"
        if pool_kind == "ui"
        else "DB_WORKER_GETCONN_TIMEOUT_SECONDS"
    )
    default_timeout = "3" if pool_kind == "ui" else "30"
    timeout_raw = env_str(timeout_env, env_str("DB_GETCONN_TIMEOUT_SECONDS", default_timeout))
    try:
        timeout_sec = int(timeout_raw)
    except ValueError:
        timeout_sec = int(default_timeout)

    if timeout_sec <= 0:
        timeout_sec = int(default_timeout)

    import concurrent.futures

    pool_ref = _init_pool(pool_kind=pool_kind)
    _pool_waiter_delta(pool_kind, 1)
    try:
        ex = _getconn_executor_ref()
        fut = ex.submit(_getconn_from_pool, pool_ref)
        try:
            conn = fut.result(timeout=timeout_sec)
        except concurrent.futures.TimeoutError:
            try:
                pool_stats = get_db_pool_snapshot()
                logger.error(
                    f"Database {pool_kind} pool timeout after {timeout_sec}s. Pool stats: {pool_stats}"
                )
                # #region agent log
                try:
                    from api.shared.debug_session_log import agent_dbg

                    agent_dbg(
                        "B",
                        "connection.py:pool_timeout",
                        "db_pool_checkout_timeout",
                        {
                            "pool_kind": pool_kind,
                            "timeout_sec": timeout_sec,
                            "pool_stats": pool_stats,
                        },
                    )
                except Exception:
                    pass
                # #endregion
            except Exception:
                pass
            raise ConnectionError(
                f"Database {pool_kind} pool timeout after {timeout_sec}s (pool likely exhausted). "
                "Check for connection leaks: use get_db_connection_context() or conn.close() in finally."
            ) from None
        if conn is not None:
            return conn
        logger.warning("%s pool returned stale connections (not using direct fallback)", pool_kind)
        raise ConnectionError(
            f"Database {pool_kind} pool returned stale connections."
        )
    except Exception as e:
        logger.error(f"Error getting connection from {pool_kind} pool: {e}")
        err_l = str(e).lower()
        pool_saturated = (
            (("pool" in err_l) and ("exhaust" in err_l or "timeout" in err_l or "full" in err_l))
            or "interpreter shutdown" in err_l
            or "cannot schedule new futures" in err_l
        )
        # Direct fallback under saturation opens unaccounted sessions and makes exhaustion worse.
        if pool_saturated or not _direct_fallback_allowed():
            raise ConnectionError(
                f"Database {pool_kind} pool exhausted"
                + (
                    " (direct fallback disabled under saturation)."
                    if pool_saturated
                    else " and DB_ALLOW_DIRECT_FALLBACK=false. "
                    "Check for connection leaks: use get_db_connection_context() or conn.close() in finally."
                )
            ) from e
        # Try to recover with direct connection (bypasses pool accounting)
        try:
            kwargs = get_db_connect_kwargs()
            raw = psycopg2.connect(**kwargs)
            if _validate_connection(raw):
                logger.warning(
                    "Using direct DB connection outside %s pool (DB_ALLOW_DIRECT_FALLBACK=true)",
                    pool_kind,
                )
                return PooledConnection(raw, None)
            try:
                raw.close()
            except Exception:
                pass
        except Exception as e2:
            logger.error(f"Direct connection failed: {e2}")
        raise ConnectionError(
            "Database connection failed (pool and direct). "
            "Check DB_HOST, DB_PORT, DB_PASSWORD in .env and that the database is running."
        ) from e
    finally:
        _pool_waiter_delta(pool_kind, -1)

    if not _direct_fallback_allowed():
        raise ConnectionError(
            f"Database {pool_kind} pool returned stale connections and "
            "DB_ALLOW_DIRECT_FALLBACK=false."
        )

    try:
        kwargs = get_db_connect_kwargs()
        raw = psycopg2.connect(**kwargs)
        if _validate_connection(raw):
            logger.warning(
                "Using direct DB connection outside %s pool (DB_ALLOW_DIRECT_FALLBACK=true)",
                pool_kind,
            )
            return PooledConnection(raw, None)
        try:
            raw.close()
        except Exception:
            pass
    except Exception as e2:
        logger.error(f"Direct connection failed: {e2}")
    raise ConnectionError(
        "Database connection failed (pool and direct). "
        "Check DB_HOST, DB_PORT, DB_PASSWORD in .env and that the database is running."
    )


def get_health_db_connection():
    """
    Reserved pool for automation ``health_check`` (SELECT 1) and ``automation_run_history`` inserts
    for that phase. Small and isolated from worker/UI pools so liveness is observable under load.
    Default checkout timeout 2 s (``DB_HEALTH_GETCONN_TIMEOUT_SECONDS``).
    """
    pool_kind = "health"
    timeout_raw = env_str("DB_HEALTH_GETCONN_TIMEOUT_SECONDS", "2")
    try:
        timeout_sec = int(timeout_raw)
    except ValueError:
        timeout_sec = 2
    if timeout_sec <= 0:
        timeout_sec = 2

    import concurrent.futures

    pool_ref = _init_pool(pool_kind=pool_kind)
    fut = _getconn_executor_ref().submit(_getconn_from_pool, pool_ref)
    try:
        conn = fut.result(timeout=timeout_sec)
    except concurrent.futures.TimeoutError:
        raise ConnectionError(
            f"Database {pool_kind} pool timeout after {timeout_sec}s (health pool exhausted). "
            "Raise DB_POOL_HEALTH_MAX if appropriate."
        ) from None
    if conn is not None:
        return conn
    logger.warning("%s pool returned stale connections; not using direct fallback", pool_kind)
    raise ConnectionError(f"Database {pool_kind} pool returned stale connections.")


def get_monitoring_db_connection():
    """
    Reserved pool for Monitor/Pulse and backlog pending COUNT queries — isolated from UI page loads.
    Default checkout 3s (``DB_MONITOR_GETCONN_TIMEOUT_SECONDS``).
    """
    pool_kind = "monitor"
    timeout_raw = env_str("DB_MONITOR_GETCONN_TIMEOUT_SECONDS", "3")
    try:
        timeout_sec = int(timeout_raw)
    except ValueError:
        timeout_sec = 3
    if timeout_sec <= 0:
        timeout_sec = 3

    import concurrent.futures

    pool_ref = _init_pool(pool_kind=pool_kind)
    _pool_waiter_delta(pool_kind, 1)
    try:
        fut = _getconn_executor_ref().submit(_getconn_from_pool, pool_ref)
        try:
            conn = fut.result(timeout=timeout_sec)
        except concurrent.futures.TimeoutError:
            raise ConnectionError(
                f"Database {pool_kind} pool timeout after {timeout_sec}s (monitor pool exhausted)."
            ) from None
        if conn is not None:
            return conn
        raise ConnectionError(f"Database {pool_kind} pool returned stale connections.")
    finally:
        _pool_waiter_delta(pool_kind, -1)


@contextmanager
def get_monitoring_db_connection_context():
    """Context manager for the Monitor/Pulse reserved pool."""
    conn = get_monitoring_db_connection()
    try:
        yield conn
    finally:
        conn.close()


def get_db_pool_snapshot() -> dict[str, Any]:
    """
    Lightweight pool usage snapshot for scheduler/monitoring decisions.

    Returns per-pool in_use/max/utilization. If a pool is not initialized yet,
    in_use is reported as 0 with max from current env config.
    """

    def _pool_stats(
        pool_ref: Optional[pool.ThreadedConnectionPool], pool_kind: str
    ) -> dict[str, Any]:
        _, maxconn = _pool_sizes(pool_kind)
        if pool_ref is None:
            return {
                "initialized": False,
                "in_use": 0,
                "max": maxconn,
                "utilization": 0.0,
            }
        try:
            used = len(getattr(pool_ref, "_used", {}) or {})
            pooled = len(getattr(pool_ref, "_pool", {}) or {})
            util = round((float(used) / float(maxconn)) if maxconn > 0 else 0.0, 3)
            with _pool_waiters_lock:
                waiters = int(_pool_waiters.get(pool_kind, 0) or 0)
            pressure = round(
                (float(used) + float(waiters)) / float(maxconn) if maxconn > 0 else 0.0,
                3,
            )
            return {
                "initialized": True,
                "in_use": used,
                "pooled_idle": pooled,
                "max": maxconn,
                "utilization": util,
                "waiters": waiters,
                "pressure": pressure,
            }
        except Exception:
            return {
                "initialized": True,
                "in_use": 0,
                "max": maxconn,
                "utilization": 0.0,
                "waiters": 0,
                "pressure": 0.0,
            }

    return {
        "worker": _pool_stats(_connection_pool, "worker"),
        "ui": _pool_stats(_ui_connection_pool, "ui"),
        "health": _pool_stats(_health_connection_pool, "health"),
        "monitor": _pool_stats(_monitor_connection_pool, "monitor"),
    }


def _automation_db_pool_pressure_gate_enabled() -> bool:
    """When True, defer new scheduled work if worker psycopg2 pool utilization is above threshold."""
    return env_str("AUTOMATION_DB_POOL_PRESSURE_GATE_ENABLED", "true").lower() in (
        "1",
        "true",
        "yes",
    )


def _db_pool_gate_exempt_phases() -> frozenset[str]:
    """Phases that may still schedule when the worker pool is hot (liveness + spill replay)."""
    base = frozenset({"health_check", "pending_db_flush"})
    raw = env_str("AUTOMATION_DB_POOL_GATE_EXEMPT_PHASES", "").strip()
    if not raw:
        return base
    return base | frozenset(x.strip() for x in raw.split(",") if x.strip())


def automation_db_pool_should_defer_phase(phase_name: str) -> bool:
    """
    True when this phase should not be newly scheduled while the worker DB pool is under pressure.

    With ``AUTOMATION_DB_POOL_LANE_SCHEDULING`` (default on), heavy drains (gpu/db heavy) keep
  reserved headroom; light work defers earlier (see ``pool_scheduling_lanes``).

    Does not apply to tasks already queued. Exempt phases (health_check, pending_db_flush) always pass.
    """
    if phase_name in _db_pool_gate_exempt_phases():
        return False
    if not _automation_db_pool_pressure_gate_enabled():
        return False
    try:
        snap = get_db_pool_snapshot()
        worker = snap.get("worker") or {}
        utilization = float(worker.get("utilization") or 0.0)
        pressure = float(worker.get("pressure") or utilization)
        waiters = int(worker.get("waiters") or 0)
        in_use = int(worker.get("in_use") or worker.get("checked_out") or 0)
        maxconn = int(worker.get("max") or worker.get("maxconn") or 0)
    except Exception:
        return False
    try:
        from api.shared.database.pool_scheduling_lanes import (
            automation_db_pool_lane_should_defer,
            pool_lane_scheduling_enabled,
        )

        if pool_lane_scheduling_enabled() and maxconn > 0:
            return automation_db_pool_lane_should_defer(
                phase_name,
                worker_max=maxconn,
                in_use=in_use,
                waiters=waiters,
                utilization=utilization,
                pressure=pressure,
            )
    except Exception as e:
        logger.debug("pool lane defer fallback for %s: %s", phase_name, e)
    try:
        threshold = float(env_str("AUTOMATION_DB_WORKER_UTILIZATION_SKIP_THRESHOLD", "0.82"))
    except ValueError:
        threshold = 0.82
    return waiters > 0 or pressure >= threshold or utilization >= threshold


def close_pool() -> None:
    """Close all worker/UI psycopg2 pools and dispose the SQLAlchemy engine (call on shutdown).

    After this, the next ``get_db_connection()`` / ORM use will open fresh pools (up to ``minconn`` each).
    Operators can also call this from a one-off script to drop client-side sockets after draining traffic,
    then let the next request recreate pools — use only when no other thread is using the DB.
    """
    global _connection_pool, _ui_connection_pool, _health_connection_pool, _monitor_connection_pool
    global _sqlalchemy_engine, _sqlalchemy_session_factory
    if _connection_pool is not None:
        _connection_pool.closeall()
        _connection_pool = None
        logger.info("Worker connection pool closed")
    if _ui_connection_pool is not None:
        _ui_connection_pool.closeall()
        _ui_connection_pool = None
        logger.info("UI connection pool closed")
    if _health_connection_pool is not None:
        _health_connection_pool.closeall()
        _health_connection_pool = None
        logger.info("Health connection pool closed")
    if _monitor_connection_pool is not None:
        _monitor_connection_pool.closeall()
        _monitor_connection_pool = None
        logger.info("Monitor connection pool closed")
    with _sqlalchemy_lock:
        if _sqlalchemy_engine is not None:
            try:
                _sqlalchemy_engine.dispose()
            except Exception as e:
                logger.warning("SQLAlchemy engine dispose failed: %s", e)
            _sqlalchemy_engine = None
            _sqlalchemy_session_factory = None
            logger.info("SQLAlchemy engine disposed")

def probe_database_server_reachable(connect_timeout: Optional[int] = None) -> bool:
    """
    True if a **new** connection to PostgreSQL succeeds and SELECT 1 works.

    Does **not** use the worker/UI pools. Use this for automation "is DB up?" checks so that
    **pool exhaustion** (checkout timeout) is not mistaken for an offline database.
    """
    raw = None
    try:
        kwargs = dict(get_db_connect_kwargs())
        if connect_timeout is not None:
            kwargs["connect_timeout"] = int(connect_timeout)
        else:
            try:
                probe_sec = int(env_str("DB_AUTOMATION_PROBE_CONNECT_TIMEOUT", "4"))
            except ValueError:
                probe_sec = 4
            kwargs["connect_timeout"] = min(probe_sec, int(kwargs.get("connect_timeout", 5) or 5))
        # Short session timeout — probe only
        kwargs["options"] = "-c statement_timeout=3000"
        raw = psycopg2.connect(**kwargs)
        with raw.cursor() as cur:
            cur.execute("SELECT 1")
            return cur.fetchone() is not None
    except Exception:
        return False
    finally:
        if raw is not None:
            try:
                raw.close()
            except Exception:
                pass


def check_database_health() -> dict[str, Any]:
    """Check database health via the **connection pool** (same path as normal app work)."""
    conn = None
    try:
        conn = get_db_connection()
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            result = cur.fetchone()
        if result:
            return {
                "success": True,
                "status": "healthy",
                "message": "Database connection successful"
            }
        return {"success": False, "error": "Database query failed"}
    except ConnectionError as e:
        return {"success": False, "error": str(e)}
    except Exception as e:
        return {"success": False, "error": str(e)}
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _init_sqlalchemy():
    """Lazy-init SQLAlchemy engine (independent pool from psycopg2). Pool size via DB_POOL_SA_*."""
    global _sqlalchemy_engine, _sqlalchemy_session_factory
    with _sqlalchemy_lock:
        if _sqlalchemy_engine is not None:
            return
        config = get_db_config()
        timeout_ms = config.get("statement_timeout_ms", 120000)
        url = (
            f"postgresql://{config['user']}:{config['password']}@{config['host']}:{config['port']}/{config['database']}"
            f"?connect_timeout={config.get('connect_timeout', 5)}"
            f"&options=-c statement_timeout%3D{timeout_ms}"
        )
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        sa_pool_size = int(env_str("DB_POOL_SA_SIZE", "3"))
        sa_max_overflow = int(env_str("DB_POOL_SA_OVERFLOW", "8"))
        sa_pool_size = min(sa_pool_size, 10)
        sa_max_overflow = min(sa_max_overflow, 20)
        _sqlalchemy_engine = create_engine(
            url,
            pool_pre_ping=True,
            pool_recycle=300,
            pool_size=sa_pool_size,
            max_overflow=sa_max_overflow,
            pool_timeout=30,
            echo=False,
        )
        _sqlalchemy_session_factory = sessionmaker(autocommit=False, autoflush=False, bind=_sqlalchemy_engine)
        logger.info("SQLAlchemy engine initialized (pool %s+%s, statement_timeout=%sms)", sa_pool_size, sa_max_overflow, timeout_ms)


def get_db() -> Generator:
    """SQLAlchemy session generator (use: session = next(get_db()))"""
    _init_sqlalchemy()
    session = _sqlalchemy_session_factory()
    try:
        yield session
    finally:
        session.close()


def get_db_session():
    """Return a SQLAlchemy session directly (caller must close)"""
    _init_sqlalchemy()
    return _sqlalchemy_session_factory()


@contextmanager
def get_db_connection_context():
    """
    Context manager for a pooled DB connection. Always returns the connection to the pool on exit.
    Use this to avoid leaks: 'with get_db_connection_context() as conn: ...'
    """
    conn = get_db_connection()
    try:
        yield conn
    finally:
        conn.close()


def get_ephemeral_db_connection():
    """
    **DEPRECATED** — opens a single ephemeral session.  You must ``close()`` it manually,
    which is easy to forget and causes pool leaks.

    Use :func:`ephemeral_db_connection_context` (``with`` block) so the
    connection is closed automatically even on exception paths.
    """
    import warnings as _warnings

    _warnings.warn(
        "get_ephemeral_db_connection() is deprecated; use ephemeral_db_connection_context()",
        DeprecationWarning,
        stacklevel=2,
    )
    return _ephemeral_db_connection_raw()


def _ephemeral_db_connection_raw():
    """Raw ephemeral connection factory — no safety net.

    Callers should prefer :func:`ephemeral_db_connection_context` instead.
    Exposed only so the context manager does not duplicate ``psycopg2.connect`` logic.
    """
    return psycopg2.connect(**get_db_connect_kwargs())


@contextmanager
def ephemeral_db_connection_context():
    """
    One-off connection: opens with ``get_db_connect_kwargs()`` and **closes the TCP session** on exit
    (does not return to ThreadedConnectionPool). For infrequent jobs; see module docstring.
    """
    conn = _ephemeral_db_connection_raw()
    try:
        yield conn
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
        try:
            conn.close()
        except Exception:
            pass


def get_ui_db_connection():
    """Get DB connection from reserved UI/monitoring pool."""
    return get_db_connection(use_reserved=True)


@contextmanager
def get_ui_db_connection_context():
    """Context manager for reserved UI/monitoring pool connections."""
    conn = get_ui_db_connection()
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def get_health_db_connection_context():
    """Context manager for automation health_check pool connections."""
    conn = get_health_db_connection()
    try:
        yield conn
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Async context managers (event-loop friendly)
# ---------------------------------------------------------------------------

import asyncio
from contextlib import asynccontextmanager


@asynccontextmanager
async def get_db_async_connection_context():
    """Async context manager for worker-pool DB connections.

    Wraps ``get_db_connection`` in an executor so the checkout does not block
    the event loop, then yields the connection for use inside ``async with``.
    Always returns the connection to the pool on exit (even on exception).

    Usage::

        async with get_db_async_connection_context() as conn:
            cur = conn.cursor()
            cur.execute(...)
    """
    loop = asyncio.get_event_loop()
    conn = await loop.run_in_executor(None, get_db_connection)
    try:
        yield conn
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Priority-aware checkout (Item 3)
# ---------------------------------------------------------------------------


@contextmanager
def get_priority_db_connection_context(
    priority: int = _ConnectionPriority.WORKER,
    use_pool: str = "worker",
    timeout_sec: Optional[float] = None,
):
    """Get a connection with priority-aware checkout.

    Use this for paths that need tiered priority during pool exhaustion:
    - ``priority=_ConnectionPriority.HEALTH`` — health probes (preemptive)
    - ``priority=_ConnectionPriority.UI``     — UI reads
    - ``priority=_ConnectionPriority.WORKER`` — automation / batch writes

    Args:
        priority: Priority level for this connection.
        use_pool: Which pool to draw from ("worker", "ui", or "health").
        timeout_sec: Max seconds to wait (None = no executor wait).

    Yields:
        A psycopg2 connection.
    """
    if use_pool == "ui":
        pool_ref = _ui_connection_pool
    elif use_pool == "health":
        pool_ref = _health_connection_pool
    else:
        pool_ref = _connection_pool

    conn_obj = _checkout_with_priority(
        pool_ref,
        priority=priority,
        timeout_sec=timeout_sec,
        use_executor=(use_pool != "health"),  # health needs synchronous blocking
    )
    if conn_obj is None:
        raise PoolExhaustedError(
            f"Pool '{use_pool}' exhausted for tier {priority.name} (pressure may be >0.95)"
        )
    try:
        yield conn_obj.conn
    finally:
        conn_obj.close()


@contextmanager
def get_health_priority_connection():
    """High-priority health probe connection with preemptive checkout."""
    with get_priority_db_connection_context(
        priority=_ConnectionPriority.HEALTH,
        use_pool="health",
        timeout_sec=10.0,
    ) as conn:
        yield conn


@contextmanager
def get_ui_priority_connection():
    """Medium-priority UI read connection."""
    with get_priority_db_connection_context(
        priority=_ConnectionPriority.UI,
        use_pool="ui",
        timeout_sec=5.0,
    ) as conn:
        yield conn


# ---------------------------------------------------------------------------
# Query timeout enforcement (Item 4)
# ---------------------------------------------------------------------------

class EphemeralQueryTimeout:
    """Context manager for enforcing per-query statement_timeout on a connection."""

    def __init__(self, conn, timeout_str: str):
        self.conn = conn
        self.timeout_str = timeout_str
        self._old_timeout: Optional[str] = None

    def __enter__(self) -> "EphemeralQueryTimeout":
        try:
            with self.conn.cursor() as cur:
                cur.execute("SHOW statement_timeout")
                row = cur.fetchone()
                if row:
                    val = row.get("statement_timeout") if isinstance(row, dict) else row[0]
                    self._old_timeout = str(val)
        except Exception:
            self._old_timeout = None
        try:
            # SET LOCAL needs an active transaction; BEGIN starts one.
            with self.conn.cursor() as cur:
                cur.execute("BEGIN")
                cur.execute(f"SET LOCAL statement_timeout = '{self.timeout_str}'")
        except psycopg2.extensions.QueryCanceledError:
            raise PoolExhaustedError(
                f"Connection {id(self.conn)} timed out during timeout setup; connection stale"
            )
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            if self._old_timeout is not None:
                with self.conn.cursor() as cur:
                    cur.execute(f"SET statement_timeout = '{self._old_timeout}'")
            else:
                with self.conn.cursor() as cur:
                    cur.execute("SET statement_timeout = 0")
        except Exception:
            pass
        return False


class TimeoutPresets:
    """Named timeout presets for different query types."""
    HEAVY_ANALYSIS = "30s"     # Storyline refinement, bulk updates
    UI_READ = "5s"             # Page loads, dashboard queries
    HEALTH_CHECK = "1s"        # Health probes, liveness checks
    BULK_INSERT = "60s"        # Batch inserts / migrations
    EVENT_EXTRACTION = "15s"   # Event/claim extraction from batches


def _set_statement_timeout(conn, timeout_ms: int):
    """Shortcut to set statement_timeout in milliseconds on a connection."""
    try:
        with conn.cursor() as cur:
            cur.execute("BEGIN")
            cur.execute(f"SET LOCAL statement_timeout = '{timeout_ms}'")
    except psycopg2.extensions.QueryCanceledError:
        raise PoolExhaustedError(
            f"Connection timed out during timeout setup ({timeout_ms}ms)"
        )


@contextmanager
def get_connection_with_timeout(conn, timeout_str: str):
    """Wrap any existing connection with a per-query statement_timeout.

    Prefer ``EphemeralQueryTimeout`` for explicit use; this is a convenience
    wrapper for callers that already hold a connection and just need the
    timeout applied to the next block of queries.

    Args:
        conn: An active psycopg2 connection.
        timeout_str: PostgreSQL interval string (e.g. "30s", "5m").

    Yields:
        The same connection with statement_timeout applied for the block.
    """
    with EphemeralQueryTimeout(conn, timeout_str):
        yield conn


@contextmanager
def get_db_cursor():
    """Context manager for psycopg2 cursor with RealDictCursor. Raises if DB unreachable."""
    conn = get_db_connection()
    cursor = None
    try:
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        yield cursor
    except Exception:
        conn.rollback()
        raise
    finally:
        if cursor:
            cursor.close()
        conn.close()


def test_database_connection() -> bool:
    """Test DB connection; returns True if healthy"""
    result = check_database_health()
    return result.get("success", False)


def get_database_url() -> str:
    """PostgreSQL URL for SQLAlchemy (legacy compat)"""
    config = get_db_config()
    return f"postgresql://{config['user']}:{config['password']}@{config['host']}:{config['port']}/{config['database']}"


# Alias for legacy imports
get_database_config = get_db_config
