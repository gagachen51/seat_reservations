"""SQLite 连接、事务与迁移执行器。

关键点
------
* WAL + ``busy_timeout``：允许读写并发，写事务排队而不是立刻报错。
* 写事务统一 ``BEGIN IMMEDIATE``：预约创建先拿写锁再检查冲突，配合
  ``reservation_slots`` 的主键约束满足 NFR-03 的并发唯一性。
* 迁移按版本号顺序执行，记录在 ``schema_migrations``，可重复调用。
* 重试采用指数退避 + 随机抖动，避免高并发失败后同一时刻再次争锁；
  同时记录写事务/重试/BUSY/等待与持锁耗时等轻量观测指标。
"""

from __future__ import annotations

import logging
import random
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Sequence

from .migrations import MIGRATIONS, Migration

logger = logging.getLogger(__name__)

DEFAULT_BUSY_TIMEOUT_MS = 5000
DEFAULT_MAX_ATTEMPTS = 5


class LockMetrics:
    """线程安全的 SQLite 锁观测埋点（仅进程内统计，不参与业务判定）。"""

    def __init__(self) -> None:
        self._mutex = threading.Lock()
        self._values: dict[str, Any] = {}
        self.reset()

    def reset(self) -> None:
        with self._mutex:
            self._values = {
                "write_transactions": 0,
                "write_retries": 0,
                "busy_errors": 0,
                "failed_write_begins": 0,
                "begin_wait_total_ms": 0.0,
                "begin_wait_max_ms": 0.0,
                "hold_total_ms": 0.0,
                "hold_max_ms": 0.0,
                "read_transactions": 0,
            }

    def record_begin_error(self, message: str, *, will_retry: bool) -> None:
        lowered = message.lower()
        with self._mutex:
            if "locked" in lowered or "busy" in lowered:
                self._values["busy_errors"] += 1
            if will_retry:
                self._values["write_retries"] += 1

    def record_failed_begin(self, wait_ms: float) -> None:
        with self._mutex:
            self._values["failed_write_begins"] += 1
            total = self._values["begin_wait_total_ms"] + wait_ms
            self._values["begin_wait_total_ms"] = total
            if wait_ms > self._values["begin_wait_max_ms"]:
                self._values["begin_wait_max_ms"] = wait_ms

    def record_read(self) -> None:
        with self._mutex:
            self._values["read_transactions"] += 1

    def record_write(self, wait_ms: float, hold_ms: float) -> None:
        with self._mutex:
            self._values["write_transactions"] += 1
            self._values["begin_wait_total_ms"] += wait_ms
            if wait_ms > self._values["begin_wait_max_ms"]:
                self._values["begin_wait_max_ms"] = wait_ms
            self._values["hold_total_ms"] += hold_ms
            if hold_ms > self._values["hold_max_ms"]:
                self._values["hold_max_ms"] = hold_ms

    def snapshot(self) -> dict[str, Any]:
        with self._mutex:
            data = dict(self._values)
        for key in ("begin_wait_total_ms", "begin_wait_max_ms", "hold_total_ms", "hold_max_ms"):
            data[key] = round(float(data[key]), 3)
        return data


def _configure(conn: sqlite3.Connection, *, busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS) -> None:
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # journal_mode 是持久化属性，由 migrate() 在初始化时设置一次。
    # 每个连接都执行 ``journal_mode = WAL`` 会在并发写事务期间重复申请
    # 日志模式切换锁，文件锁受限的环境会误报 readonly。
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute(f"PRAGMA busy_timeout = {max(0, int(busy_timeout_ms))}")
    conn.execute("PRAGMA temp_store = MEMORY")


class Database:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.metrics = LockMetrics()

    def metrics_snapshot(self) -> dict[str, Any]:
        return self.metrics.snapshot()

    def reset_metrics(self) -> None:
        self.metrics.reset()

    def connect(self, *, busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.path,
            timeout=10.0,
            isolation_level=None,
            check_same_thread=False,
        )
        _configure(conn, busy_timeout_ms=busy_timeout_ms)
        return conn

    @contextmanager
    def _transaction(
        self,
        *,
        write: bool,
        busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        initial_conn: sqlite3.Connection | None = None,
    ) -> Iterator[sqlite3.Connection]:
        attempts = max(1, int(max_attempts))
        conn = (
            initial_conn
            if initial_conn is not None
            else self.connect(busy_timeout_ms=busy_timeout_ms)
        )
        loop_started = time.perf_counter()
        begun = False
        hold_started: float | None = None
        try:
            # 少数 Windows 环境会在并发建连的瞬间把新库判成只读（杀毒软件/
            # 云同步持有文件句柄）。只读状态绑定在连接的 WAL 索引上，重试同一
            # 连接无效，必须关掉重开；真正的只读文件仍会在重试耗尽后抛出。
            for attempt in range(attempts):
                try:
                    conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                    begun = True
                    break
                except sqlite3.OperationalError as exc:
                    message = str(exc).lower()
                    transient = "readonly" in message or "locked" in message or "busy" in message
                    will_retry = transient and attempt < attempts - 1
                    if write:
                        self.metrics.record_begin_error(str(exc), will_retry=will_retry)
                    if not will_retry:
                        if write:
                            self.metrics.record_failed_begin(
                                (time.perf_counter() - loop_started) * 1000.0
                            )
                        raise
                    conn.close()
                    # Exponential backoff + jitter: 0.02s, 0.04s, 0.08s, 0.16s (±50%).
                    base = min(0.02 * (2 ** attempt), 0.5)
                    time.sleep(base * random.uniform(0.5, 1.5))
                    conn = self.connect(busy_timeout_ms=busy_timeout_ms)
            wait_ms = (time.perf_counter() - loop_started) * 1000.0
            hold_started = time.perf_counter()
            if not write:
                self.metrics.record_read()
            try:
                yield conn
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:  # pragma: no cover - 连接已损坏
                    pass
                raise
            finally:
                if write and begun and hold_started is not None:
                    hold_ms = (time.perf_counter() - hold_started) * 1000.0
                    self.metrics.record_write(wait_ms, hold_ms)
        finally:
            conn.close()

    @contextmanager
    def transaction(self, *, write: bool = True) -> Iterator[sqlite3.Connection]:
        with self._transaction(write=write) as conn:
            yield conn

    @contextmanager
    def transaction_on(
        self, conn: sqlite3.Connection, *, write: bool = True
    ) -> Iterator[sqlite3.Connection]:
        """在已准备好的连接上开启事务（连接准备如 PRAGMA 不占应用级写门闸）。"""
        with self._transaction(write=write, initial_conn=conn) as active:
            yield active

    @contextmanager
    def touch_transaction(self, *, busy_timeout_ms: int = 75) -> Iterator[sqlite3.Connection]:
        """会话 last_seen_at 续期等尽力而为的极短写事务：遇忙立即跳过，不重试。"""
        with self._transaction(
            write=True,
            busy_timeout_ms=busy_timeout_ms,
            max_attempts=1,
        ) as conn:
            yield conn

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        with self.transaction(write=False) as conn:
            yield conn

    def migrate(self) -> list[int]:
        # WAL 只需在库上设置一次；之后所有连接自动沿用。
        conn = self.connect()
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            if str(mode).lower() != "wal":
                conn.execute("PRAGMA journal_mode = WAL")
        finally:
            conn.close()

        applied: list[int] = []
        with self.transaction() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    applied_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
                )
                """
            )
            current = {
                int(row["version"])
                for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
            }
            for migration in MIGRATIONS:
                if migration.version in current:
                    continue
                for statement in migration.statements:
                    conn.execute(statement)
                conn.execute(
                    "INSERT INTO schema_migrations(version, name) VALUES (?, ?)",
                    (migration.version, migration.name),
                )
                applied.append(migration.version)
                logger.info("applied migration %s %s", migration.version, migration.name)
        return applied

    def schema_version(self) -> int:
        with self.read() as conn:
            try:
                row = conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
            except sqlite3.OperationalError:
                return 0
        return int(row["v"] or 0)

    def ping(self) -> bool:
        try:
            with self.read() as conn:
                conn.execute("SELECT 1").fetchone()
            return True
        except sqlite3.Error:  # pragma: no cover - 仅故障时
            return False

    def ensure_writable(self) -> None:
        """启动自检：数据库必须可写。只读介质会导致所有写操作失败，应尽早暴露。"""
        try:
            with self.transaction() as conn:
                conn.execute("UPDATE system_params SET value = value WHERE 0")
        except sqlite3.OperationalError as exc:
            raise RuntimeError(
                f"数据库不可写：{self.path}（{exc}）。请检查目录权限、磁盘空间与文件是否被占用。"
            ) from exc

    def size_bytes(self) -> int:
        return self.path.stat().st_size if self.path.exists() else 0

    def vacuum(self) -> None:
        conn = self.connect()
        try:
            conn.execute("VACUUM")
        finally:
            conn.close()


def migration_statements(statements: Sequence[str]) -> tuple[str, ...]:
    """迁移语句保持显式列表，避免按分号切分触发 SQL 语法陷阱。"""
    return tuple(statement.strip() for statement in statements if statement.strip())
