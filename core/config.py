"""插件配置：扁平结构，默认值只写这一处（schema 必须与之一致，自检会断言）。

token 解析顺序（先到先用，找到即停）：
1. 配置里的 `token_file`（绝对路径）；
2. 环境变量 `AEMEATH_TOKEN`；
3. AstrBot 工作目录下 `data/aemeath-tts/token.txt`（笔记本默认位置）；
4. 工作目录旁 `../aemeath-tts/token.txt`（本机 `projects/` 下自测位置）。

第 3、4 条是为了「解压即用」：笔记本上只要把 token 放到约定位置，面板里不用再填绝对路径。
解析结果会缓存，并在日志里打印**来源**（不打印内容）。
"""
import os
from pathlib import Path

DEFAULTS = {
    "enabled": True,
    "base_url": "http://127.0.0.1:9883",
    "token_file": "",
    "request_timeout": 240.0,
    "auto_enabled": True,
    "auto_tts_prob": 0.2,
    "auto_max_msg_len": 120,
    "auto_cooldown_seconds": 60.0,
    # 自动朗读的文字筛选（O-TTS-01）。**只作用于自动路径**，工具/指令是显式要求，不受影响。
    "auto_filter_enabled": True,
    "auto_min_chars": 5,
    "blocked_words": [],
    "emotion_enabled": True,
    "emotion_default": "日常",
    "emotion_strength": 45.0,
    "text_max_chars": 380,
    "voice_style_enabled": True,
    "voice_style_text": "",
    "pause_markers_enabled": True,
    "emotion_judge_enabled": True,
    "emotion_judge_timeout": 8.0,
    "emotion_judge_provider_id": "",
    "speed_enabled": True,
    "interval_silence_ms": 200,
    # 显式语音入口（/说 与 LLM 工具）权限与共享限流（AUD-008）。
    # 自动朗读不检查 explicit_admin_only、不占 explicit_* 配额（它有自己的冷却）。
    "explicit_admin_only": False,
    "explicit_whitelist": [],
    "explicit_cooldown_seconds": 90.0,
    "explicit_queue_limit": 2,
    # WAV 缓存保留策略（AUD-011）：只清理 tts_*.wav；0 = 关闭该项限制。
    "cache_max_files": 100,
    "cache_max_mb": 200,
    "cache_max_age_days": 7,
}

EMOTIONS = ("日常", "活泼", "压住情绪", "哽咽", "激烈", "自信")

# 自动探测的相对位置（相对 AstrBot 工作目录），顺序即优先级
TOKEN_CANDIDATES = (
    ("data/aemeath-tts/token.txt", ("data", "aemeath-tts", "token.txt")),
    ("../aemeath-tts/token.txt", ("..", "aemeath-tts", "token.txt")),
)


def _num(value, default, low, high):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return float(default)
    return max(low, min(high, v))


_FALSE_WORDS = ("false", "0", "no", "off", "disabled", "none")
_TRUE_WORDS = ("true", "1", "yes", "on", "enabled")


def _words(value) -> tuple[str, ...]:
    """屏蔽词归一：列表或「逗号/换行分隔的字符串」都认，去空、去重、保持顺序。

    面板的 `list` 一般传数组，但旧配置/手写配置可能是一整行文本；两种都收，
    免得「填了屏蔽词却不生效」这种没有报错的失效。
    """
    if isinstance(value, str):
        items = value.replace("，", ",").replace("\n", ",").split(",")
    elif isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        items = []
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        word = str(item or "").strip()
        if not word:
            continue
        key = word.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(word)
    return tuple(out)


def _bool(value, default):
    """面板/环境可能把布尔传成字符串，按字面语义解析，别用 bool("no")。"""
    if isinstance(value, str):
        word = value.strip().lower()
        if word in _FALSE_WORDS:
            return False
        if word in _TRUE_WORDS:
            return True
        return bool(default)
    return bool(value)


class Config:
    """把 AstrBot 传来的配置字典归一成带类型的属性。"""

    def __init__(self, data=None):
        raw = dict(DEFAULTS)
        for key, value in (data or {}).items():
            if key in DEFAULTS and value is not None and value != "":
                raw[key] = value
        self.enabled = _bool(raw["enabled"], True)
        self.base_url = str(raw["base_url"]).rstrip("/")
        self.token_file = str(raw["token_file"] or "")
        # 与服务端 request_timeout_seconds 一致：比服务短会导致「插件已报错、服务还在算」
        self.request_timeout = _num(raw["request_timeout"], 240, 5, 600)
        self.auto_enabled = _bool(raw["auto_enabled"], True)
        self.auto_tts_prob = _num(raw["auto_tts_prob"], 0.2, 0.0, 1.0)
        self.auto_max_msg_len = int(_num(raw["auto_max_msg_len"], 120, 1, 5000))
        self.auto_cooldown_seconds = _num(raw["auto_cooldown_seconds"], 60, 0, 3600)
        # 自动朗读筛选（O-TTS-01）：总开关关掉 = 5 字下限与屏蔽词都不生效；
        # `auto_min_chars=0` 也能单独关下限；`blocked_words` 默认空（不预置词）。
        self.auto_filter_enabled = _bool(raw["auto_filter_enabled"], True)
        self.auto_min_chars = int(_num(raw["auto_min_chars"], 5, 0, 200))
        self.blocked_words = _words(raw["blocked_words"])
        self.emotion_enabled = _bool(raw["emotion_enabled"], True)
        self.emotion_default = raw["emotion_default"] if raw["emotion_default"] in EMOTIONS else "日常"
        self.emotion_strength = _num(raw["emotion_strength"], 45, 15, 100)
        self.text_max_chars = int(_num(raw["text_max_chars"], 380, 1, 5000))
        # 朗读规范（E1）：注入到 LLM 的 system_prompt；文案留空用 core/prompt.py 的内置默认
        self.voice_style_enabled = _bool(raw["voice_style_enabled"], True)
        self.voice_style_text = str(raw["voice_style_text"] or "").strip()
        # `[停顿x秒]`（E2a）：只对 `/说` 与 LLM 工具生效；自动语音永远不切段
        self.pause_markers_enabled = _bool(raw["pause_markers_enabled"], True)
        # LLM 判情绪：只在确定要出声时调用；失败回退关键词表
        self.emotion_judge_enabled = _bool(raw["emotion_judge_enabled"], True)
        self.emotion_judge_timeout = _num(raw["emotion_judge_timeout"], 8, 1, 60)
        self.emotion_judge_provider_id = str(raw["emotion_judge_provider_id"] or "").strip()
        # 按情绪微调语速：服务端已支持 speed（0.8–1.5，atempo 实现），默认表在 core/emotion.py
        self.speed_enabled = _bool(raw["speed_enabled"], True)
        # 引擎句间静音：只对超长文本被引擎内部切段时生效（请求级参数，服务端 0–1000）
        self.interval_silence_ms = int(_num(raw["interval_silence_ms"], 200, 0, 1000))
        # 显式语音入口（/说 与 LLM 工具）权限与共享限流（AUD-008）
        self.explicit_admin_only = _bool(raw["explicit_admin_only"], False)
        self.explicit_whitelist = _words(raw["explicit_whitelist"])
        self.explicit_cooldown_seconds = _num(
            raw["explicit_cooldown_seconds"], 90, 0, 3600
        )
        self.explicit_queue_limit = int(_num(raw["explicit_queue_limit"], 2, 0, 100))
        # WAV 缓存保留策略（AUD-011）：0 = 关闭该项限制
        self.cache_max_files = int(_num(raw["cache_max_files"], 100, 0, 100000))
        self.cache_max_mb = int(_num(raw["cache_max_mb"], 200, 0, 1000000))
        self.cache_max_age_days = int(_num(raw["cache_max_age_days"], 7, 0, 3650))
        self._token = None
        self.token_source = ""

    # ── token ──────────────────────────────────────────────────────────────

    def resolve_token(self) -> tuple[str, str]:
        """返回 (token, 来源说明)。找不到就返回 ("", 原因)。"""
        if self.token_file:
            path = Path(self.token_file)
            try:
                value = path.read_text(encoding="utf-8").strip()
            except OSError:
                return "", f"token_file 读不到：{path}"
            return (value, str(path)) if value else ("", f"token_file 是空文件：{path}")

        env = (os.environ.get("AEMEATH_TOKEN") or "").strip()
        if env:
            return env, "环境变量 AEMEATH_TOKEN"

        cwd = Path.cwd()
        for _, parts in TOKEN_CANDIDATES:
            path = cwd.joinpath(*parts)
            try:
                value = path.read_text(encoding="utf-8").strip()
            except OSError:
                continue
            if value:
                return value, str(path)
        return "", "未找到 token：token_file 为空、AEMEATH_TOKEN 为空、常见位置也没有 token.txt"

    def token(self) -> str:
        if self._token is None:
            self._token, self.token_source = self.resolve_token()
        return self._token
