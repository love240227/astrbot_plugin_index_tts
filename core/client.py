"""HTTP 客户端：POST /tts 拿 WAV 字节，POST /prewarm 让服务把模型叫醒。"""
import asyncio
import json
import time

import httpx

from .backoff import Backoff
from .errors import MESSAGES, TTSError

_KNOWN = set(MESSAGES)

# 冷启动实测约 130 s（配置解析 + 权重绑定 + 预热），留足余量；轮询间隔 2 s。
PREWARM_WAIT_SECONDS = 200.0
PREWARM_POLL_SECONDS = 2.0

# 预热轮询里连续几次「连不上」就放弃。
# ⚠️ 以前 `except TTSError: continue` 会把「服务进程已经死了」也当成「还在加载」，
# 每 2 s 撞一次、空转到 200 s 才失败 —— 这正是「干等超时」的最大来源。
PREWARM_MAX_CONNECT_FAILURES = 3

# 连接阶段单独给短超时：服务没起（端口拒绝）本来就是立即失败，但**防火墙丢包**
# 会让 connect 吃满整个 `request_timeout`（240 s），表现是「一轮对话卡四分钟」。
# 合成慢的是 read，那边保持 request_timeout。
#
# 2026-11-30 从 2.0 抬到 5.0：当天群里 20 分钟里撞到 2 次「连接超时（2s）」，
# 而服务端 /health 一直是 ready、queue=0。2 s 对「服务正在合成、accept 暂时排不上」
# 太紧；5 s 仍然远小于 request_timeout，卡死的连接照样会很快失败。
CONNECT_TIMEOUT = 5.0
# 只在「连接阶段就失败」时重试一次：此时请求根本没送出去，重试不会重复合成。
CONNECT_RETRIES = 1
CONNECT_RETRY_DELAY = 0.4

# 合成长度预算：2026-12-03 真机实测 782 字 → 209.7 s 音频 / 403.6 s 合成（0.516 s/字，RTF≈1.92）；
# 30 字短句 → 6.92 s 音频 / 15.6 s 合成（0.52 s/字）。11-11 标定的 0.216（RTF 0.94）已经过时：
# 240 s 超时按 0.52 算只够约 390 字，沿用旧值会放行 782 字这种必然超时的请求
# （真机 22:01 就是这样等满 240 s 后 timeout，用户端完全静默）。
# 超过超时预算就当场拒掉，别让插件等满 240 s 再失败（那时服务还在算，队列也被占住）。
SECONDS_PER_CHAR = 0.52
BUDGET_RATIO = 0.85


def check_length(text: str, timeout: float):
    """按实测 RTF 估算合成耗时，超出超时预算就抛 too_long_estimate。"""
    budget = max(5.0, float(timeout) * BUDGET_RATIO)
    est = len(text) * SECONDS_PER_CHAR
    if est > budget:
        raise TTSError("too_long_estimate",
                       f"预计 {est:.0f}s > 预算 {budget:.0f}s（{len(text)} 字）")


class TTSClient:
    def __init__(self, cfg):
        self.cfg = cfg
        self._client = None
        # 探活退避：服务日常不可达时，别让每次启动自检/状态查询都重新等满连接超时。
        # 只作用于 `health()`（探测），合成路径仍由 `Breaker` 管。
        self.backoff = Backoff()

    def _get(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            # `trust_env=False` 不能省：httpx 默认读系统代理（Windows 走注册表 Internet Settings），
            # 开了代理时连本机/局域网的语音服务会被代理接走，症状是「502」或「返回不是 WAV」，
            # 看起来完全不像代理问题（2026-11-11 自检实测：127.0.0.1:9 拿到 200 非 RIFF）。
            #
            # 超时拆成四段而不是给一个 total：connect 必须短（见 CONNECT_TIMEOUT），
            # read 才是真正要等模型推理的那一段。
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=CONNECT_TIMEOUT,
                                      read=self.cfg.request_timeout,
                                      write=10.0,
                                      pool=CONNECT_TIMEOUT),
                trust_env=False,
            )
        return self._client

    async def close(self):
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()

    def _headers(self) -> dict:
        token = self.cfg.token()
        if not token:
            raise TTSError("unauthorized", "token 为空")
        return {"X-Aemeath-Token": token, "Content-Type": "application/json"}

    async def health(self, force: bool = False) -> dict:
        # `force=True` 给用户可见入口（`/语音状态`、预热重试）用：用户刚把 9883 打开时
        # 不能被后台探活的退避挡住 —— 否则最长 60 秒都显示「连不上」，是假故障。
        # 后台探活（启动自检）走默认 False，受退避约束。
        if not force and self.backoff.blocked():
            raise TTSError("unavailable",
                           f"探活退避中，{self.backoff.remaining():.0f}s 后再试")
        try:
            h = await self._health_once()
        except TTSError:
            self.backoff.record_failure()
            raise
        self.backoff.record_success()
        return h

    async def _health_once(self) -> dict:
        try:
            r = await self._get().get(f"{self.cfg.base_url}/health", headers=self._headers())
        except httpx.ConnectTimeout as exc:
            # 连接阶段超时 = 连不上（不是「合成慢」）。两者要分开：
            # 上游据此判断服务在不在，映射错了会让可用性统计失真。
            raise TTSError("connect_error", f"连接超时（{CONNECT_TIMEOUT:.0f}s）：{exc}")
        except httpx.HTTPError as exc:
            raise TTSError("connect_error", str(exc))
        if r.status_code != 200:
            raise TTSError("connect_error", f"status={r.status_code}")
        try:
            data = r.json()
        except ValueError as exc:
            raise TTSError("synthesis_failed", f"/health 返回不是 JSON：{exc}") from exc
        if not isinstance(data, dict):
            raise TTSError("synthesis_failed", "/health 返回格式不认识")
        # 统一 ready 口径：服务端字段是 `ok`（state=ready 时 true），
        # 也有版本直接给 `ready`。只 TCP 通、模型还在 loading 时必须算未就绪（T-TTS-04）。
        state = str(data.get("state") or "")
        data["ready"] = bool(data.get("ready", data.get("ok"))) and state in ("", "ready")
        return data

    async def prewarm(self, wait: float = PREWARM_WAIT_SECONDS) -> dict:
        """让服务加载模型并轮询到 ready（已就绪/已在加载会直接复用）。

        为什么轮询而不是等 POST 返回：服务端是后台线程加载（约 130 s），POST 立刻
        回 202；死等一个长请求只会先撞客户端超时。
        """
        try:
            r = await self._get().post(
                f"{self.cfg.base_url}/prewarm",
                headers=self._headers(),
                content=b"{}",
                # connect 必须与日志里的「连接超时（Ns）」口径一致：以前这里给了
                # 一个 30 s 的整体超时，报错却写死 2 s，排障时会被这两个数字打架。
                timeout=httpx.Timeout(
                    connect=CONNECT_TIMEOUT, read=30.0, write=10.0, pool=CONNECT_TIMEOUT
                ),
            )
        except httpx.ConnectTimeout as exc:
            raise TTSError("connect_error", f"连接超时（{CONNECT_TIMEOUT:.0f}s）：{exc}")
        except httpx.TimeoutException as exc:
            raise TTSError("timeout", f"prewarm 超时：{exc}")
        except httpx.HTTPError as exc:
            raise TTSError("connect_error", str(exc))
        if r.status_code == 200:
            return {"ok": True, "state": "ready", "ready": True}
        if r.status_code != 202:
            raise TTSError("not_ready", f"prewarm status={r.status_code}")
        deadline = time.monotonic() + float(wait)
        connect_failures = 0
        while time.monotonic() < deadline:
            await asyncio.sleep(PREWARM_POLL_SECONDS)
            try:
                # 预热是用户/模型正在发起的合成链路（不是后台探活），必须绕过退避：
                # 服务刚被用户打开时，不能让退避窗口把这次唤醒也挡掉。
                h = await self.health(force=True)
            except TTSError as exc:
                # 只有「连不上 / 鉴权被拒」才累计；其余（500、非 JSON）交给总时限兜底。
                if exc.kind in ("connect_error", "forbidden_client", "unauthorized"):
                    connect_failures += 1
                    if connect_failures >= PREWARM_MAX_CONNECT_FAILURES:
                        raise TTSError(
                            "unavailable",
                            f"预热期间连续 {connect_failures} 次连不上：{exc.detail}",
                        )
                continue
            connect_failures = 0
            state = h.get("state")
            if state == "ready":
                return h
            if state == "failed":
                raise TTSError("synthesis_failed", h.get("error") or "模型加载失败")
        raise TTSError("not_ready", f"等待模型加载超过 {float(wait):.0f}s")

    async def synth(self, text: str, emotion: str = "日常", strength: float = 45,
                    allow_pause: bool = False, speed: float = 1.0,
                    interval_silence_ms: int | None = None) -> bytes:
        check_length(text, self.cfg.request_timeout)
        payload = {"text": text, "emotion": emotion, "strength": float(strength),
                   "speed": round(float(speed), 3)}
        if interval_silence_ms is not None:
            # 引擎句间静音（逐请求生效，服务端 0–1000ms）；不下发就用服务端配置默认
            payload["interval_silence_ms"] = int(interval_silence_ms)
        if allow_pause:
            # 服务端默认拒绝 `[停顿x秒]`（会当台词念）；只有明确开启才放开（E2a）
            payload["allow_pause_markers"] = True
        # 连接阶段失败才重试：请求还没送到服务端，重试不会让同一句话合成两遍。
        # read 阶段超时不重试 —— 那时服务端还在算，重试只会把队列压得更死。
        last_exc: Exception | None = None
        for attempt in range(CONNECT_RETRIES + 1):
            try:
                r = await self._get().post(
                    f"{self.cfg.base_url}/tts",
                    headers=self._headers(),
                    content=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                )
                break
            except httpx.ConnectTimeout as exc:
                last_exc = exc
                if attempt >= CONNECT_RETRIES:
                    # 连接阶段超时 = 连不上；read 阶段超时才是「合成超时」。
                    raise TTSError(
                        "connect_error",
                        f"连接超时（connect 预算 {CONNECT_TIMEOUT:.0f}s，已试 {attempt + 1} 次）：{exc}",
                    ) from exc
                await asyncio.sleep(CONNECT_RETRY_DELAY)
            except httpx.TimeoutException as exc:
                raise TTSError("timeout", str(exc)) from exc
            except httpx.HTTPError as exc:
                raise TTSError("connect_error", str(exc)) from exc
        else:  # pragma: no cover - 循环里必然 break 或 raise
            raise TTSError("connect_error", f"连接失败：{last_exc}")
        if r.status_code == 200:
            if r.content[:4] != b"RIFF":
                raise TTSError("synthesis_failed", "返回不是 WAV")
            # 合成成功 = 服务可达，探活退避立即复位（与 health 成功同口径）。
            self.backoff.record_success()
            return r.content
        kind, detail = "synthesis_failed", ""
        try:
            body = r.json()
            kind = body.get("kind") or body.get("error") or kind
            detail = str(body.get("detail") or body.get("error") or "")
        except ValueError:
            detail = r.text[:200]
        raise TTSError(kind if kind in _KNOWN else "synthesis_failed", detail)
