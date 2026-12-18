"""应用装配：数据库、引擎工厂、认证与调度器。"""

from __future__ import annotations

import asyncio
import secrets
import threading
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime
from typing import Any, Iterator

from ..config import Settings
from ..domain.engine import DomainEngine
from ..domain.params import ParamSet
from ..logging_setup import get_logger
from ..security import QR_SECRET_KEY
from ..storage.analytics_queries import TTLCache
from ..storage.database import Database
from ..storage.repository import SqliteRepository
from ..storage.seed import (
    DEMO_USER_IDS,
    bootstrap_admin,
    seed_demo,
    seed_if_empty,
)
from .auth import AuthService
from .scheduler import Scheduler

logger = get_logger(__name__)


class AsyncWriteGate:
    """进程内异步串行写门闸。

    高并发写请求在事件循环上排队，只放一个请求进入同步线程池执行
    ``BEGIN IMMEDIATE``，避免等待写锁的同步依赖占满 AnyIO 默认线程池并
    让持锁请求拿不到线程。仍保留 SQLite ``BEGIN IMMEDIATE`` 应对外部进程、
    后台线程与跨进程写入。锁按当前运行事件循环惰性绑定，兼容测试中不同
    TestClient/事件循环复用同一 AppContext；未加锁时切换事件循环会重建锁。
    """

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock: asyncio.Lock | None = None

    def _lock_for_current_loop(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        with self._guard:
            if self._lock is None or self._loop is not loop:
                self._lock = asyncio.Lock()
                self._loop = loop
            return self._lock

    @asynccontextmanager
    async def hold(self):
        lock = self._lock_for_current_loop()
        async with lock:
            yield


class AppContext:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.db = Database(settings.db_path)
        self.auth = AuthService(self.db, settings)
        self.write_gate = AsyncWriteGate()
        ttl = int(settings.analytics_cache_ttl_seconds)
        self.analytics_cache = TTLCache(max_size=128, ttl_seconds=ttl) if ttl > 0 else None
        self.started_at = datetime.now()
        self.scheduler: Scheduler | None = None
        if settings.scheduler_enabled:
            self.scheduler = Scheduler(self, settings.scheduler_interval_seconds)

    # ------------------------------------------------------------------
    def initialize(self, *, demo: bool = False, demo_password: str | None = None) -> None:
        applied = self.db.migrate()
        self.db.ensure_writable()
        self._ensure_qr_secret()
        if applied:
            logger.info("database migrated: %s", applied)
        if demo:
            created = seed_if_empty(self.db, datetime.now(), password=demo_password)
            if created:
                logger.info("demo data seeded")

    def _ensure_qr_secret(self) -> None:
        """首次启动生成座位二维码签名密钥；之后保持不变，已打印的桌贴继续有效。"""
        with self.db.transaction() as conn:
            repo = SqliteRepository(conn)
            if repo.get_secret(QR_SECRET_KEY) is None:
                repo.put_secret(QR_SECRET_KEY, secrets.token_urlsafe(32), datetime.now())
                logger.info("generated seat QR signing secret")

    def bootstrap_admin(self, password: str | None = None) -> str | None:
        """正式库首次初始化管理员；返回一次性初始密码（仅创建时）。"""
        return bootstrap_admin(self.db, datetime.now(), password=password)

    @contextmanager
    def engine(self, *, write: bool = True) -> Iterator[DomainEngine]:
        try:
            with self.db.transaction(write=write) as conn:
                repo = SqliteRepository(conn)
                yield DomainEngine(repo, repo.load_params(), analytics_cache=self.analytics_cache)
        finally:
            if write and self.analytics_cache is not None:
                self.analytics_cache.clear()

    @contextmanager
    def engine_on_connection(
        self, conn, *, write: bool = True
    ) -> Iterator[DomainEngine]:
        """在已创建的连接上开启引擎事务（HTTP 写门闸只覆盖事务本身）。"""
        try:
            with self.db.transaction_on(conn, write=write) as active:
                repo = SqliteRepository(active)
                yield DomainEngine(
                    repo, repo.load_params(), analytics_cache=self.analytics_cache
                )
        finally:
            if write and self.analytics_cache is not None:
                self.analytics_cache.clear()

    def params(self) -> ParamSet:
        with self.db.read() as conn:
            return SqliteRepository(conn).load_params()

    def seed_demo(self, now: datetime | None = None, *, password: str | None = None) -> dict[str, Any]:
        return seed_demo(self.db, now or datetime.now(), password=password)

    def start_background_jobs(self) -> None:
        if self.scheduler is not None:
            self.scheduler.start()

    def stop_background_jobs(self) -> None:
        if self.scheduler is not None:
            self.scheduler.stop()

    def health(self) -> dict[str, object]:
        return {
            "status": "ok" if self.db.ping() else "degraded",
            "version": __import__("seat_reservation").__version__,
            "env": self.settings.env,
            "demo": self.settings.demo_mode,
            "db": {
                "schema_version": self.db.schema_version(),
                "size_bytes": self.db.size_bytes(),
            },
            "uptime_seconds": int((datetime.now() - self.started_at).total_seconds()),
            "scheduler": self.scheduler.status() if self.scheduler else {"running": False},
        }

    def demo_data_loaded(self) -> bool:
        """当前库是否已写入标准演示数据。

        不依赖 ``SEAT_DEMO_MODE``：服务默认以正式模式启动，管理员可在「系统」
        页面一键初始化演示数据，此后 ``settings.demo_mode`` 仍为 False。
        """
        placeholders = ",".join("?" for _ in DEMO_USER_IDS)
        with self.db.read() as conn:
            row = conn.execute(
                f"SELECT COUNT(*) AS c FROM users WHERE id IN ({placeholders})",
                DEMO_USER_IDS,
            ).fetchone()
        return int(row["c"]) == len(DEMO_USER_IDS)

    def system_status(self) -> dict[str, object]:
        """系统管理页所需的完整运行状态。

        ``/api/health`` 按 L-02 只暴露可用性；管理员需要版本、Schema、库大小与
        调度器详情，因此单独提供带权限校验的聚合视图。
        """
        health = self.health()
        scheduler = (
            {**self.scheduler.status(), "enabled": True}
            if self.scheduler is not None
            else {
                "enabled": False,
                "running": False,
                "interval_seconds": 0,
                "runs": 0,
                "last_run_at": None,
                "last_summary": {},
                "last_error": None,
            }
        )
        db = health["db"]
        assert isinstance(db, dict)
        with self.db.read() as conn:
            user_count = int(conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"])
        return {
            "status": health["status"],
            "version": health["version"],
            "env": health["env"],
            "demo_mode": health["demo"],
            "demo_data": self.demo_data_loaded(),
            "db": {**db, "users": user_count, "lock_metrics": self.db.metrics_snapshot()},
            "uptime_seconds": health["uptime_seconds"],
            "scheduler": scheduler,
        }
