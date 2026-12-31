"""显式语音入口（`/说` 与 LLM 工具）共享的限流器（AUD-008）。

纯内存、无 I/O、可注入时钟：同一用户与同一会话各有一个冷却桶，另一个按会话
统计"已准入但未结束"的请求数（排队上限）。`/说` 与工具共用同一个实例，
自动朗读路径不经过这里。

`acquire` 在放行时就同步预占时间戳（中间没有 `await`，事件循环内原子），
合成结束后由调用方 `release(lease, ok)`：成功把冷却刷新为完成时刻；失败/取消
回滚预占（仅当时间戳仍是本次预占值），与旧工具"失败不占冷却"一致。
"""
from __future__ import annotations

import time
from dataclasses import dataclass


@dataclass(slots=True)
class Lease:
    """一次已准入的显式语音请求。空键（user/session 皆空）为不限流的放行。"""

    user: str
    session: str
    admitted_at: float
    prev_user: float | None
    prev_session: float | None


class RateLimiter:
    """每用户 + 每会话冷却、每会话排队上限。"""

    _GC_THRESHOLD = 256

    def __init__(self, cooldown: float = 0.0, queue_limit: int = 0,
                 clock=time.monotonic):
        self.cooldown = max(0.0, float(cooldown))
        self.queue_limit = max(0, int(queue_limit))
        self._clock = clock
        self._last_user: dict[str, float] = {}
        self._last_session: dict[str, float] = {}
        self._active: dict[str, int] = {}

    def _gc(self, now: float) -> None:
        """低频清理过期时间戳，避免长跑进程里用户/会话表无限增长。"""
        if self.cooldown <= 0:
            return
        if len(self._last_user) > self._GC_THRESHOLD:
            self._last_user = {
                key: ts for key, ts in self._last_user.items()
                if now - ts < self.cooldown
            }
        if len(self._last_session) > self._GC_THRESHOLD:
            self._last_session = {
                key: ts for key, ts in self._last_session.items()
                if now - ts < self.cooldown
            }

    def acquire(self, user: str, session: str) -> tuple[Lease | None, str, float]:
        """尝试准入，返回 `(lease, reason, retry_after)`。

        - 两键皆空：直接放行（`Lease("", "", ...)`），不限流；用于无会话上下文的
          测试桩/异常事件，保持旧行为。
        - 排队满：`(None, "queue", 0.0)`。
        - 冷却中：`(None, "cooldown", 剩余秒数)`。
        - 通过：预占时间戳并让会话在途数 +1。
        """
        now = self._clock()
        user = str(user or "")
        session = str(session or "")
        self._gc(now)
        if not user and not session:
            return Lease("", "", now, None, None), "", 0.0
        if (
            self.queue_limit > 0
            and session
            and self._active.get(session, 0) >= self.queue_limit
        ):
            return None, "queue", 0.0
        if self.cooldown > 0:
            left = 0.0
            if user:
                last = self._last_user.get(user)
                if last is not None:
                    left = max(left, self.cooldown - (now - last))
            if session:
                last = self._last_session.get(session)
                if last is not None:
                    left = max(left, self.cooldown - (now - last))
            if left > 0:
                return None, "cooldown", left
        prev_user = self._last_user.get(user) if user else None
        prev_session = self._last_session.get(session) if session else None
        if self.cooldown > 0:
            if user:
                self._last_user[user] = now
            if session:
                self._last_session[session] = now
        if session:
            self._active[session] = self._active.get(session, 0) + 1
        return Lease(user, session, now, prev_user, prev_session), "", 0.0

    def release(self, lease: Lease | None, ok: bool) -> None:
        """结束租约：成功刷新冷却起点，失败/取消回滚预占；会话在途数 -1。"""
        if lease is None:
            return
        now = self._clock()
        if lease.session:
            count = self._active.get(lease.session, 0) - 1
            if count > 0:
                self._active[lease.session] = count
            else:
                self._active.pop(lease.session, None)
        if not lease.user and not lease.session:
            return
        if self.cooldown <= 0:
            return
        if ok:
            if lease.user:
                self._last_user[lease.user] = now
            if lease.session:
                self._last_session[lease.session] = now
            return
        # 失败退款：只回滚仍然是本次预占值的时间戳，别覆盖别人后续的预占。
        if lease.user and self._last_user.get(lease.user) == lease.admitted_at:
            if lease.prev_user is None:
                self._last_user.pop(lease.user, None)
            else:
                self._last_user[lease.user] = lease.prev_user
        if lease.session and self._last_session.get(lease.session) == lease.admitted_at:
            if lease.prev_session is None:
                self._last_session.pop(lease.session, None)
            else:
                self._last_session[lease.session] = lease.prev_session
