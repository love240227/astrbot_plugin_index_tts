"""三道人闸的纯函数版本（不依赖 AstrBot，便于自检）。

顺序不能变：先看这一轮是否已出声 → 再看冷却 → 最后才掷骰子。
顺序错了会把空文本/超长文本也消耗一次随机数，实际出声率低于配置值。
"""


def decide(spoken_this_turn: bool, cooldown_left: float, rolled: bool) -> bool:
    if spoken_this_turn:
        return False
    if cooldown_left > 0:
        return False
    return bool(rolled)
