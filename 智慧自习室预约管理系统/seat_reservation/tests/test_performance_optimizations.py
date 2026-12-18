"""阶段二性能优化的单元/集成回归测试。

覆盖：异步写门闸、导出读写分离与审计、sweep 分批幂等与 M-04、Schema v6
迁移幂等、分析 SQL 等价性、TTL 缓存/ETag 304、退避重试与观测埋点、
authenticate() 遇忙跳过续期。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time as time_module
from contextlib import contextmanager
from datetime import datetime, time as datetime_time, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from seat_reservation.api.app import create_app
from seat_reservation.api.routes import admin_routes
from seat_reservation.config import Settings
from seat_reservation.domain.engine import run_timeout_sweep_batched
from seat_reservation.domain.models import Actor, Role
from seat_reservation.service.container import AsyncWriteGate
from seat_reservation.storage import database as database_module
from seat_reservation.storage.analytics_queries import TTLCache
from seat_reservation.storage.database import Database
from seat_reservation.storage.repository import SqliteRepository
from tests.helpers import D, NOW, PASSWORD, Env


def _login_client(client: TestClient, username: str) -> dict[str, str]:
    response = client.post(
        "/api/auth/login", json={"username": username, "password": PASSWORD}
    )
    assert response.status_code == 200, response.text
    return {"X-CSRF-Token": client.cookies.get("seat_csrf") or ""}


# ---------------------------------------------------------------------------
# 1. 异步写门闸
# ---------------------------------------------------------------------------
def test_async_write_gate_serializes_and_rebinds_event_loop() -> None:
    gate = AsyncWriteGate()

    async def first_loop() -> int:
        active = 0
        max_active = 0
        mutex = asyncio.Lock()

        async def task() -> None:
            nonlocal active, max_active
            async with gate.hold():
                async with mutex:
                    active += 1
                    max_active = max(max_active, active)
                await asyncio.sleep(0.01)
                async with mutex:
                    active -= 1

        await asyncio.gather(*(task() for _ in range(12)))

        async def boom() -> None:
            async with gate.hold():
                raise RuntimeError("boom")

        with pytest.raises(RuntimeError):
            await boom()
        # 异常后锁必须释放。
        async with gate.hold():
            pass
        return max_active

    assert asyncio.run(first_loop()) == 1

    async def second_loop() -> bool:
        async with gate.hold():
            return True

    # 同一个 AppContext 的 gate 在另一事件循环（如新的 TestClient）中仍可用。
    assert asyncio.run(second_loop()) is True


def test_http_write_engine_waiters_do_not_overlap_in_engine(ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app(Settings.for_tests(ctx.settings.db_path), context=ctx)
    original_engine = ctx.engine_on_connection
    state = {"active": 0, "max_active": 0}
    mutex = threading.Lock()

    @contextmanager
    def tracked_engine(conn, *, write: bool = True):
        if write:
            with mutex:
                state["active"] += 1
                if state["active"] > state["max_active"]:
                    state["max_active"] = state["active"]
            try:
                with original_engine(conn, write=True) as engine:
                    time_module.sleep(0.02)
                    yield engine
            finally:
                with mutex:
                    state["active"] -= 1
        else:
            with original_engine(conn, write=False) as engine:
                yield engine

    monkeypatch.setattr(ctx, "engine_on_connection", tracked_engine)

    async def run() -> list[int]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            login = await client.post(
                "/api/auth/login", json={"username": "S1", "password": PASSWORD}
            )
            assert login.status_code == 200, login.text
            csrf = client.cookies.get("seat_csrf") or ""
            headers = {"X-CSRF-Token": csrf}
            responses = await asyncio.gather(
                *(
                    client.post(
                        "/api/reservations",
                        headers=headers,
                        json={
                            "seat_id": f"R1-{(i % 6) + 1:03d}",
                            "date": D.isoformat(),
                            "start": "09:00",
                            "end": "10:00",
                        },
                    )
                    for i in range(12)
                )
            )
            return [response.status_code for response in responses]

    statuses = asyncio.run(run())
    assert all(code < 500 for code in statuses), statuses
    assert state["max_active"] == 1, state


# ---------------------------------------------------------------------------
# 2. export_csv 读写分离、序列化在事务外、拒绝仍留审计
# ---------------------------------------------------------------------------
def test_export_serialization_outside_write_tx_and_audit(ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app(Settings.for_tests(ctx.settings.db_path), context=ctx)
    serialized = {"calls": 0, "write_lock_free": False}
    original_serialize = admin_routes._serialize_csv_payload

    def wrapped_serialize(headers, rows):
        # 若序列化仍在写事务内，这里的新连接 BEGIN IMMEDIATE 会等待/报错。
        with ctx.db.transaction() as conn:
            conn.execute("UPDATE system_params SET value = value WHERE 0")
        serialized["write_lock_free"] = True
        serialized["calls"] += 1
        return original_serialize(headers, rows)

    monkeypatch.setattr(admin_routes, "_serialize_csv_payload", wrapped_serialize)

    with TestClient(app) as client:
        _login_client(client, "Y1")
        before = ctx.db.metrics_snapshot()
        response = client.get("/api/admin/export/reservations.csv")
        after = ctx.db.metrics_snapshot()
        assert response.status_code == 200
        assert serialized == {"calls": 1, "write_lock_free": True}
        # 写事务仅 2 次：测试探针 1 次 + 导出审计 1 次（取数走只读事务）。
        assert after["write_transactions"] - before["write_transactions"] == 2
        assert after["hold_total_ms"] >= before["hold_total_ms"]

    with ctx.db.read() as conn:
        row = conn.execute(
            "SELECT after_json FROM audit_logs WHERE action='export_csv' ORDER BY created_at DESC, id DESC LIMIT 1"
        ).fetchone()
    assert row is not None and json.loads(row["after_json"])["result"] == "success"

    # 拒绝导出仍必须写审计（读事务失败后独立短写事务留痕）。
    with TestClient(app) as client:
        _login_client(client, "S1")
        denied = client.get("/api/admin/export/reservations.csv")
        assert denied.status_code == 403
    with ctx.db.read() as conn:
        row = conn.execute(
            "SELECT actor_id, after_json FROM audit_logs WHERE action='export_csv' ORDER BY created_at DESC, id DESC LIMIT 1"
        ).fetchone()
    assert row is not None
    payload = json.loads(row["after_json"])
    assert row["actor_id"] == "S1" and payload["result"] == "denied"


# ---------------------------------------------------------------------------
# 3. run_timeout_sweep 分批、M-04 顺序与幂等
# ---------------------------------------------------------------------------
def test_batched_sweep_keeps_m04_order_and_is_idempotent(ctx) -> None:
    env = Env(ctx)
    resource = env.create("S1", "R1-002", datetime_time(9, 0),
                          datetime_time(10, 0)).data
    normal = env.create("S2", "R1-001", datetime_time(9, 0),
                        datetime_time(10, 0)).data
    # 模拟 B 模块/运维把座位停用（不经过 sweep 入口）。
    with ctx.db.transaction() as conn:
        conn.execute("UPDATE seats SET admin_status='disabled' WHERE id='R1-002'")

    sweep_at = datetime(2026, 5, 11, 10, 16)
    before = ctx.db.metrics_snapshot()
    first = run_timeout_sweep_batched(ctx.db, sweep_at, batch_size=1)
    after = ctx.db.metrics_snapshot()
    assert first["resource_unavailable"] == 1
    assert first["no_show"] == 1
    assert after["write_transactions"] - before["write_transactions"] >= 2

    cancelled = env.reservation(resource["id"])
    assert cancelled.status == "cancelled"
    assert cancelled.end_reason == "resource_unavailable"
    assert env.user("S1").credit == 100  # M-04：资源不可用不扣分
    assert env.reservation(normal["id"]).status == "no_show"
    assert env.user("S2").credit == 90
    assert not [v for v in env.violations("S1") if v.reservation_id == resource["id"]]

    second = run_timeout_sweep_batched(ctx.db, sweep_at, batch_size=1)
    assert all(value == 0 for value in second.values()), second
    assert env.reservation(resource["id"]).status == "cancelled"


# ---------------------------------------------------------------------------
# 4. Schema v6 迁移幂等与红线约束保持不变
# ---------------------------------------------------------------------------
def test_schema_v6_migration_idempotent_and_keeps_constraints(ctx) -> None:
    assert ctx.db.schema_version() == 6
    assert ctx.db.migrate() == []
    with ctx.db.read() as conn:
        names = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('index','trigger')"
            ).fetchall()
        }
        journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
        fk = conn.execute("PRAGMA foreign_keys").fetchone()[0]
        slot_pk = [
            row["name"]
            for row in conn.execute("PRAGMA table_info(reservation_slots)").fetchall()
            if row["pk"]
        ]
    for expected in (
        "ix_reservations_date_analytics",
        "ix_slots_date_slot_seat",
        "ix_waitlist_status_deadline",
        "ix_violations_occurred",
        "trg_audit_no_update",
        "trg_audit_no_delete",
        "trg_slots_parent_insert",
        "ux_slots_user",
        "ux_notifications_dedupe",
    ):
        assert expected in names, expected
    assert str(journal).lower() == "wal"
    assert int(fk) == 1
    assert set(slot_pk) == {"seat_id", "date", "slot"}


# ---------------------------------------------------------------------------
# 5. 运营分析 SQL 等价性与 TTL 缓存 / ETag 304
# ---------------------------------------------------------------------------
def test_analytics_sql_equivalence_with_reference_queries(ctx) -> None:
    env = Env(ctx)
    env.create("S1", "R1-001", datetime_time(9, 0),
               datetime_time(10, 0))
    env.create("S2", "R2-001", datetime_time(9, 0),
               datetime_time(10, 0))
    with ctx.engine(write=False) as engine:
        all_rooms = engine.admin_analytics(
            env.actor("Y1"), date_from=D, date_to=D, now=NOW
        )
        one_room = engine.admin_analytics(
            env.actor("Y1"), date_from=D, date_to=D, room_id="R1", now=NOW
        )
    with ctx.db.read() as conn:
        total = conn.execute(
            "SELECT COUNT(*) AS c FROM reservations WHERE date=?", (D.isoformat(),)
        ).fetchone()["c"]
        r1 = conn.execute(
            """
            SELECT COUNT(*) AS c FROM reservations r JOIN seats s ON s.id=r.seat_id
            WHERE r.date=? AND s.room_id='R1'
            """,
            (D.isoformat(),),
        ).fetchone()["c"]
        peak_slots = {
            row["slot"]: row["c"]
            for row in conn.execute(
                "SELECT start_slot AS slot, COUNT(*) AS c FROM reservations WHERE date=? GROUP BY start_slot",
                (D.isoformat(),),
            ).fetchall()
        }
    assert all_rooms["kpi"]["reservations"] == int(total)
    assert one_room["kpi"]["reservations"] == int(r1)
    assert {item["slot"]: item["count"] for item in all_rooms["peak_hours"]} == peak_slots
    # 房间过滤结果应与全量结果中对应房间一致
    r1_from_all = next(item for item in all_rooms["rooms"] if item["id"] == "R1")
    assert one_room["rooms"][0] == r1_from_all


def test_ttl_cache_bounds_ttl_and_eviction() -> None:
    clock = {"now": 0.0}
    cache = TTLCache(max_size=2, ttl_seconds=10, clock=lambda: clock["now"])
    cache.set("a", {"v": 1})
    cache.set("b", {"v": 2})
    assert cache.get("a") == {"v": 1}
    cache.set("c", {"v": 3})  # LRU 淘汰 b
    assert cache.get("b", None) is None
    snapshot = cache.snapshot()
    assert snapshot["evictions"] == 1
    clock["now"] = 11.0
    assert cache.get("a", None) is None
    assert cache.snapshot()["expirations"] >= 1


def test_analytics_etag_304_and_cache_hit(ctx) -> None:
    app = create_app(Settings.for_tests(ctx.settings.db_path), context=ctx)
    with TestClient(app) as client:
        _login_client(client, "Y1")
        params = {"date_from": D.isoformat(), "date_to": D.isoformat()}
        first = client.get("/api/admin/analytics", params=params)
        assert first.status_code == 200
        etag = first.headers.get("etag")
        assert etag
        assert ctx.analytics_cache is not None
        hits_before = ctx.analytics_cache.snapshot()["hits"]
        second = client.get("/api/admin/analytics", params=params)
        assert second.status_code == 200
        assert second.json() == first.json()
        assert second.headers.get("etag") == etag
        assert ctx.analytics_cache.snapshot()["hits"] > hits_before
        cached = client.get(
            "/api/admin/analytics", params=params, headers={"If-None-Match": etag}
        )
        assert cached.status_code == 304
        assert cached.content == b""

        # 写入事务后缓存失效，下一次请求重新计算并产生新内容/新 ETag。
        with ctx.engine(write=True) as engine:
            engine.create_reservation(
                env_actor("S1"), "R1-001", D,
                datetime_time(9, 0),
                datetime_time(10, 0),
                NOW,
            )
        third = client.get("/api/admin/analytics", params=params)
        assert third.status_code == 200
        assert third.json()["data"]["kpi"]["reservations"] >= 1
        assert third.headers.get("etag") != etag


def env_actor(user_id: str) -> Actor:
    return Actor(id=user_id, name=user_id, role=Role.STUDENT)


# ---------------------------------------------------------------------------
# 6. authenticate 遇忙跳过 + 数据库退避/观测埋点
# ---------------------------------------------------------------------------
def test_authenticate_renewal_skips_when_write_lock_busy(ctx) -> None:
    token, _csrf, _user = ctx.auth.login("S1", PASSWORD, now=NOW)
    old = NOW - timedelta(seconds=300)
    with ctx.db.transaction() as conn:
        conn.execute(
            "UPDATE sessions SET last_seen_at = ? WHERE token_hash = ?",
            (old.strftime("%Y-%m-%d %H:%M:%S"), __import__("hashlib").sha256(token.encode()).hexdigest()),
        )
    locker = ctx.db.connect()
    try:
        locker.execute("BEGIN IMMEDIATE")
        started = time_module.perf_counter()
        session = ctx.auth.authenticate(token, now=NOW)
        elapsed = time_module.perf_counter() - started
        assert session is not None and session.user.id == "S1"
        assert elapsed < 1.0, elapsed  # 短 busy_timeout + 零重试，遇忙跳过
        with ctx.db.read() as conn:
            row = conn.execute(
                "SELECT last_seen_at FROM sessions WHERE token_hash = ?",
                (__import__("hashlib").sha256(token.encode()).hexdigest(),),
            ).fetchone()
        assert row["last_seen_at"] == old.strftime("%Y-%m-%d %H:%M:%S")
    finally:
        locker.execute("ROLLBACK")
        locker.close()
    # 锁释放后再次请求成功续期。
    assert ctx.auth.authenticate(token, now=NOW) is not None
    with ctx.db.read() as conn:
        row = conn.execute(
            "SELECT last_seen_at FROM sessions WHERE token_hash = ?",
            (__import__("hashlib").sha256(token.encode()).hexdigest(),),
        ).fetchone()
    assert row["last_seen_at"] == NOW.strftime("%Y-%m-%d %H:%M:%S")


def test_database_retry_backoff_jitter_and_metrics(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = Database(tmp_path / "metrics.db")
    db.migrate()
    db.reset_metrics()
    sleeps: list[float] = []
    monkeypatch.setattr(database_module.time, "sleep", lambda value: sleeps.append(value))
    locker = db.connect()
    try:
        locker.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError):
            with db.touch_transaction(busy_timeout_ms=20) as conn:
                conn.execute("UPDATE system_params SET value=value WHERE 0")
        snap = db.metrics_snapshot()
        assert snap["busy_errors"] == 1
        assert snap["failed_write_begins"] == 1
        assert snap["write_retries"] == 0

        with pytest.raises(sqlite3.OperationalError):
            with db._transaction(write=True, busy_timeout_ms=10, max_attempts=3) as conn:
                conn.execute("UPDATE system_params SET value=value WHERE 0")
        snap = db.metrics_snapshot()
        assert snap["write_retries"] == 2
        assert snap["busy_errors"] == 4
        assert len(sleeps) == 2
        assert 0.01 <= sleeps[0] <= 0.03
        assert 0.02 <= sleeps[1] <= 0.06
    finally:
        locker.execute("ROLLBACK")
        locker.close()

    with db.transaction() as conn:
        conn.execute("UPDATE system_params SET value=value WHERE 0")
    snap = db.metrics_snapshot()
    assert snap["write_transactions"] == 1
    assert snap["hold_total_ms"] >= 0
    assert snap["begin_wait_total_ms"] >= 0
