"""关键词 → 六档情绪。先纯关键词（零成本）；需要更准时再考虑 LLM 判定。"""

RULES = [
    ("激烈", 75, ("生气", "愤怒", "凭什么", "滚", "别碰", "住手", "混蛋", "不行！", "我受够")),
    ("哽咽", 60, ("难过", "伤心", "委屈", "想哭", "舍不得", "对不起", "抱歉", "呜", "好疼")),
    ("活泼", 55, ("开心", "高兴", "太好了", "好耶", "哈哈", "嘿嘿", "耶", "兴奋", "好吃", "漂亮")),
    ("压住情绪", 40, ("算了", "没事", "随便", "不知道", "无所谓", "沉默", "别问了", "我一个人")),
    ("自信", 45, ("交给我", "一定", "当然", "没问题", "放心", "我会", "肯定的")),
]

DEFAULT = ("日常", 45)

TONES = ("日常", "活泼", "压住情绪", "哽咽", "激烈", "自信")

# 每档情绪的默认强度。LLM 只点名情绪（`emotion="激烈"`）时用它，
# 否则所有情绪都会被配置里的 `emotion_strength`（45）拉平成同一个强度 —— 实测这最伤真人感。
DEFAULT_STRENGTH = {
    "日常": 45,
    "活泼": 55,
    "压住情绪": 40,
    "哽咽": 60,
    "激烈": 75,
    "自信": 45,
}


def default_strength(emotion: str, fallback: float = 45.0) -> float:
    """某档情绪的默认强度；不认识的档回落到配置值。"""
    return float(DEFAULT_STRENGTH.get(str(emotion or ""), fallback))


# 每档情绪的默认语速（服务端 `speed`，允许 0.8–1.5）。
# 真人说话本来就有快慢：激动、兴奋会快，低落、哽咽会慢。
# 实测线性且精确（同一句：1.0 → 4.644s、0.9 → 5.146s、1.15 → 4.040s，理论 4.038），
# 所以这里只给很小的偏离量（±10% 以内），别一耳朵听出「被调过速」。
DEFAULT_SPEED = {
    "日常": 1.0,
    "活泼": 1.08,
    "压住情绪": 0.95,
    "哽咽": 0.95,
    "激烈": 1.10,
    "自信": 1.03,
}

SPEED_MIN, SPEED_MAX = 0.8, 1.5


def default_speed(emotion: str, fallback: float = 1.0) -> float:
    """某档情绪的默认语速；不认识的档回落到 1.0。"""
    return float(DEFAULT_SPEED.get(str(emotion or ""), fallback))


def clamp_speed(value, fallback: float = 1.0) -> float:
    """把外部传来的语速夹到服务端接受区间；非法值回落。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return round(float(fallback), 3)
    return round(max(SPEED_MIN, min(SPEED_MAX, v)), 3)


def detect(text: str, default: str = "日常", strength: float = 45) -> tuple[str, float]:
    """返回 (情绪, 强度)。命中即返回；不命中用兜底。"""
    s = str(text or "")
    for emotion, level, keys in RULES:
        if any(k in s for k in keys):
            return emotion, float(level)
    if default in TONES:
        return default, float(strength)
    return DEFAULT
