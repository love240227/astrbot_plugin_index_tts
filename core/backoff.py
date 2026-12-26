"""探活失败退避（纯状态机，不依赖 AstrBot / httpx，便于自检）。

## 为什么需要

桌面机（198.51.100.10）上的 9883 只有用户手动打开时才在线，日常「不可达」是常态。
`TTSClient.health()` 每次探活都要等满连接超时（5 秒），状态指令与热重载频繁触发时
就是一次次白等。熔断器（`core/breaker.py`）面向的是**合成请求**热路径，启动探活与
`/语音状态` 这类**可延迟的探测**没有保护。

这里加一层轻量退避：失败后按 5s → 15s → 60s 递增推迟下一次探测，等待期内直接
快速失败、不碰网络；任何一次请求成功立即复位到 5s。

## 与熔断器的分工

- `Breaker`：连续 N 次连接失败后**封锁**（60s 起，翻倍到 600s），并据此把工具从
  模型面前摘掉 —— 面向「用户/模型正在发起合成」的主链路。
- `Backoff`：**每次**探测失败后只把下一次探测推迟一点（5/15/60），不改变任何功能
  开关 —— 面向启动自检、状态查询、音色信息这类后台探测。

两者独立计数，互不改写对方的阈值。
"""
import time

# 失败后等待的秒数序列，最后一档封顶。
DELAYS = (5.0, 15.0, 60.0)


class Backoff:
    """失败退避：`record_failure()` 返回本次等待秒数，`record_success()` 复位。

    `clock` 可注入，便于自检把时间拨快；与熔断器一样不碰任何全局状态。
    """

    def __init__(self, delays: tuple[float, ...] = DELAYS, clock=time.monotonic):
        cleaned = tuple(float(d) for d in delays if float(d) > 0)
        self._delays = cleaned or DELAYS
        self._clock = clock
        self._step = 0
        self._next_at = 0.0

    def remaining(self) -> float:
        """距离允许下一次探测还有多少秒，0 表示立刻可以探。"""
        return max(0.0, self._next_at - self._clock())

    def blocked(self) -> bool:
        return self.remaining() > 0.0

    @property
    def step(self) -> int:
        """已经连续失败几次（成功即归零），供日志/自检看趋势。"""
        return self._step

    @property
    def delay(self) -> float:
        """**下一次**失败将使用的等待秒数（未失败时是 5s）。"""
        return self._delays[min(self._step, len(self._delays) - 1)]

    def record_failure(self) -> float:
        """记一次失败，返回本次设置的等待秒数。"""
        delay = self.delay
        self._next_at = self._clock() + delay
        if self._step < len(self._delays) - 1:
            self._step += 1
        return delay

    def record_success(self) -> None:
        """成功即复位：等待清零、档位回到第一档。"""
        self._step = 0
        self._next_at = 0.0
