"""语音服务可用性熔断器（纯状态机，不依赖 AstrBot / httpx，便于自检）。

## 为什么需要

AstrBot 的工具调用是**同步等待**：服务没起时每次调用都要等连接超时，一轮对话能被
拖成几十秒，而且失败结果会作为 tool 消息写进上下文 —— 几轮之后模型会「学到」这个
工具不好用、干脆不再调用。熔断把「不可用」变成一次内存判断（微秒级），同时给上层
一个「现在要不要把工具露给模型」的开关（`on_llm_request` 里据此摘工具）。

## 只对连接/超时类失败计数

`unauthorized`、`bad_emotion`、`too_long` 这些是配置或参数问题，不代表服务不可用。
拿它们熔断的后果很坏：用户一次把强度填错，功能被锁 10 分钟。

## 状态机

    closed ──连续 N 次连接失败──> open（冷却 T 秒，期间 allow()=False）
      ↑                              │ 冷却到期
      │                              ↓
      └──────── 成功 ────────── half_open（放一次探测）
                                     │ 失败
                                     └─> open（冷却 T*2，封顶 MAX）
"""
import time

# 算作「服务不可用」的错误码。`unavailable` 是本插件自己合成的（熔断中直接拒绝），
# 放在这里是为了让「熔断期间又失败」也走同一条计数路径，不会把状态搞乱。
CONNECT_FAILURES = frozenset({"connect_error", "timeout", "unavailable"})

FAILURE_THRESHOLD = 3      # 连续失败几次开始熔断
OPEN_SECONDS = 60.0        # 首次熔断时长
MAX_OPEN_SECONDS = 600.0   # 冷却翻倍上限（连续探测失败不会无限拉长）


class Breaker:
    """线程/协程无关的小状态机；`clock` 可注入，便于自检把时间拨快。"""

    def __init__(self, threshold: int = FAILURE_THRESHOLD,
                 open_seconds: float = OPEN_SECONDS,
                 max_open_seconds: float = MAX_OPEN_SECONDS,
                 clock=time.monotonic):
        self._threshold = max(1, int(threshold))
        self._base_open = max(0.1, float(open_seconds))
        self._max_open = max(self._base_open, float(max_open_seconds))
        self._clock = clock
        self._failures = 0
        self._open_until = 0.0        # 0 = 从未熔断
        self._cooldown = self._base_open

    # ── 状态 ────────────────────────────────────────────────────────────────

    def state(self) -> str:
        if self._open_until <= 0.0:
            return "closed"
        return "open" if self._clock() < self._open_until else "half_open"

    def allow(self) -> bool:
        """现在能不能发请求。open 期间为 False（调用方应直接拒绝，不碰网络）。"""
        return self.state() != "open"

    @property
    def failures(self) -> int:
        return self._failures

    @property
    def cooldown(self) -> float:
        """**下一次**熔断将使用的冷却时长（首次熔断后即翻倍，供日志与测试看趋势）。"""
        return self._cooldown

    def remaining(self) -> float:
        """本次熔断还剩多少秒（closed 时为 0）。"""
        return max(0.0, self._open_until - self._clock())

    # ── 计数 ────────────────────────────────────────────────────────────────

    def record_success(self) -> None:
        self._failures = 0
        self._open_until = 0.0
        self._cooldown = self._base_open

    def record_failure(self, kind: str) -> bool:
        """记一次失败；返回本次是否触发了熔断（调用方可用于打日志）。"""
        if kind not in CONNECT_FAILURES:
            return False
        if self.state() == "open":
            # 熔断期间正常不会走到这里（调用方先 allow() 拦住了）。真走到了也不重复延长，
            # 否则一个后台重试就能把冷却无限拉长。
            return False
        was_half_open = self.state() == "half_open"
        self._failures += 1
        if was_half_open or self._failures >= self._threshold:
            self._open_until = self._clock() + self._cooldown
            self._cooldown = min(self._max_open, self._cooldown * 2)
            self._failures = self._threshold
            return True
        return False
