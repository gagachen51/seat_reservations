"""FastAPI 依赖：上下文、会话、引擎事务与响应封装。

关键约定：路由**不抛业务异常**来表达“结果失败”。``Result.failure`` 直接渲染为
409 响应并正常结束事务，从而保留引擎已经写入的后果（如超窗签到判违约）。
只有真正的参数/权限错误才抛 ``AppError``，事务回滚，保证“拒绝无副作用”。
"""

from __future__ import annotations

from typing import AsyncIterator, Iterator

from fastapi import Depends, Request
from fastapi.concurrency import contextmanager_in_threadpool, run_in_threadpool
from fastapi.responses import JSONResponse

from ..domain.engine import DomainEngine
from ..domain.models import Actor, Page, Result, Role
from ..errors import Forbidden, Unauthenticated
from ..service.auth import AuthSession, actor_of
from ..service.container import AppContext

# 首次登录/密码重置后，必须先改密；仅放行完成认证闭环所需的最小接口。
_PASSWORD_CHANGE_ALLOWED = frozenset(
    {"/api/auth/me", "/api/auth/change-password", "/api/auth/logout"}
)


def get_context(request: Request) -> AppContext:
    return request.app.state.ctx


def get_session(request: Request, ctx: AppContext = Depends(get_context)) -> AuthSession:
    token = request.cookies.get(ctx.settings.cookie_name)
    session = ctx.auth.authenticate(token)
    if session is None:
        raise Unauthenticated("登录状态已失效，请重新登录")
    path = request.url.path.rstrip("/") or "/"
    if (session.user.role != Role.SYS_ADMIN.value and session.user.must_change_password
            and path not in _PASSWORD_CHANGE_ALLOWED):
        raise Forbidden(
            "首次登录或密码重置后必须先修改密码",
            code="PASSWORD_CHANGE_REQUIRED",
        )
    return session


def get_actor(session: AuthSession = Depends(get_session)) -> Actor:
    return actor_of(session.user)


def client_ip(request: Request) -> str:
    """来源 IP：默认取直连地址；只有显式开启 SEAT_TRUST_PROXY 时才信任 XFF。"""
    settings = request.app.state.ctx.settings
    if settings.trust_proxy:
        forwarded = request.headers.get("X-Forwarded-For", "")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return request.client.host if request.client else ""


async def write_engine(request: Request) -> AsyncIterator[DomainEngine]:
    """高并发写请求先在事件循环的串行门闸排队，再进线程池执行写事务。

    * 连接创建与 PRAGMA 在门闸外完成，门闸内只覆盖 ``BEGIN IMMEDIATE``、
      业务逻辑与 ``COMMIT``，避免把建连开销串行化。
    * 同一时刻只有一个写请求进入同步线程池执行写事务，其余在事件循环等待，
      既避免 AnyIO 40-token 线程池饥饿自锁，又保留 SQLite 的
      ``BEGIN IMMEDIATE`` 写保护。
    """
    ctx: AppContext = request.app.state.ctx
    conn = await run_in_threadpool(ctx.db.connect)
    transferred = False
    try:
        async with ctx.write_gate.hold():
            async with contextmanager_in_threadpool(
                ctx.engine_on_connection(conn, write=True)
            ) as engine:
                transferred = True
                yield engine
    finally:
        if not transferred:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 - 释放预创建连接
                pass


def read_engine(request: Request) -> Iterator[DomainEngine]:
    ctx: AppContext = request.app.state.ctx
    with ctx.engine(write=False) as engine:
        yield engine


def success(data: object = None, message: str = "OK") -> JSONResponse:
    return JSONResponse({"ok": True, "data": data, "message": message})


def render(result: Result, *, status_code: int = 200) -> JSONResponse:
    """成功渲染 data；业务拒绝渲染 409 并携带规则编号。"""
    if result.ok:
        return JSONResponse(
            {"ok": True, "data": result.data, "message": result.message},
            status_code=status_code,
        )
    return JSONResponse(
        {
            "ok": False,
            "error": {
                "code": result.code,
                "message": result.message,
                "rule": result.rule,
                "details": result.data,
            },
        },
        status_code=409,
    )


def render_page(page: Page) -> JSONResponse:
    return JSONResponse({"ok": True, "data": page.as_dict()})
