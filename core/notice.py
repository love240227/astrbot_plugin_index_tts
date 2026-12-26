"""合成失败的管理员私聊摘要与限频（O-TTS-02）。

**不 import astrbot**，发送由 `main.py` 做，这里只提供可离线自检的判据与文本。

## 为什么要有

合成失败时群聊必须保持安静（文字回复照旧，不多发一条），但管理员需要知道
「哪类失败、服务现在什么状态」—— 否则群里只会表现为「她今天没声音」，没人能定位。

## 三条硬约束

1. **只发管理员私聊**：目标 umo 由平台前缀 + `FriendMessage:<管理员QQ>` 拼成，
   当前会话的群 umo 永远不会成为目标，摘要不会漏进群里。
2. **同一错误限频**：同一错误码在 `cooldown` 内只推一条，被压下的次数合并进下一条；
   不同错误码之间另有 `min_gap` 最小间隔，避免一次事故连响两声。
   **成功一次不清空冷却** —— 服务抖动时「失败→成功→失败」不能把限频重置成
   「每失败一条推一次」。
3. **不带正文**：摘要只含错误码、服务端详情、探活状态与会话标识，**不包含**
   用户要朗读的正文，避免把私聊/群聊内容带进通知。
"""

from __future__ import annotations

import time
from datetime import datetime

from .errors import MESSAGES

# 同一错误码默认 1 小时只推一条。服务持续故障一整天 ≈ 24 条私聊，仍可接受；
# 比「每次失败一条」或「10 分钟一条」克制得多。
DEFAULT_NOTICE_COOLDOWN = 3600.0

# 不同错误码之间的最小间隔：一次故障常常先报 connect_error、紧接着熔断后报
# unavailable，两条只差几秒。5 分钟内只允许第一条出去，后面的合并进各自错误码，
# 避免同一个事故在私聊里连响两声。
DEFAULT_NOTICE_MIN_GAP = 300.0


class FailureNotice:
    """失败摘要限频器：同一错误码冷却期内只放行一次，被压下的次数合并上报。"""

    def __init__(self, cooldown: float = DEFAULT_NOTICE_COOLDOWN,
                 min_gap: float = DEFAULT_NOTICE_MIN_GAP,
                 clock=time.monotonic):
        self.cooldown = max(0.0, float(cooldown))
        self.min_gap = max(0.0, float(min_gap))
        self._clock = clock
        self._last: dict[str, float] = {}
        self._suppressed: dict[str, int] = {}
        self._last_any: float | None = None

    def take(self, key: str) -> tuple[bool, int]:
        """申请一条摘要配额。

        返回 `(是否发送, 期间被压下的同类次数)`：发送时把合并次数一并带出去；
        不发时只累加计数，调用方应静默返回。`key` 一般是 `TTSError.kind`。
        """
        key = str(key or "")
        now = self._clock()
        last = self._last.get(key)
        if last is not None and now - last < self.cooldown:
            self._suppressed[key] = self._suppressed.get(key, 0) + 1
            return False, 0
        # 不同错误码也遵守全局最小间隔：同一事故别连推两条。
        if self._last_any is not None and now - self._last_any < self.min_gap:
            self._suppressed[key] = self._suppressed.get(key, 0) + 1
            return False, 0
        merged = self._suppressed.pop(key, 0)
        self._last[key] = now
        self._last_any = now
        return True, merged


def admin_targets(platform: str, admin_ids) -> list[str]:
    """把管理员 QQ 列表转成私聊 umo；**绝不**返回群会话。

    - `platform` 取当前事件 umo 的平台前缀（如 `snowluma`）；
    - 单个管理员值如果本身已是完整 umo，只接受 `*:FriendMessage:*`；
    - 名单为空 / 平台未知 → 返回空列表（调用方据此跳过，不猜）。
    """
    prefix = str(platform or "").strip()
    if not prefix:
        return []
    targets: list[str] = []
    for raw in admin_ids or []:
        value = str(raw or "").strip()
        if not value:
            continue
        if ":" in value:
            parts = value.split(":", 2)
            if len(parts) != 3 or parts[1] != "FriendMessage" or not parts[2].strip():
                continue
            target = value
        else:
            target = f"{prefix}:FriendMessage:{value}"
        if target not in targets:
            targets.append(target)
    return targets


def render_failure_summary(*, scene: str, kind: str, detail: str = "",
                           status: str = "", origin: str = "",
                           merged: int = 0, now: datetime | None = None) -> str:
    """拼一条给管理员看的失败摘要。只写诊断信息，不写朗读正文。"""
    at = now or datetime.now()
    friendly = MESSAGES.get(str(kind), "语音服务出错。").rstrip("。")
    lines = [f"【语音失败】{at.strftime('%m-%d %H:%M')} · {str(scene or '合成')}"]
    lines.append(f"错误码：{kind}（{friendly}）")
    if origin:
        lines.append(f"会话：{origin}")
    text = " ".join(str(detail or "").split())
    if text:
        lines.append(f"详情：{text[:300]}")
    if status:
        lines.append(f"状态：{status}")
    if int(merged or 0) > 0:
        lines.append(f"期间同类失败已合并 {int(merged)} 次，只报这一条。")
    return "\n".join(lines)
