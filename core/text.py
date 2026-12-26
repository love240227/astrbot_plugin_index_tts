"""文本清洗：去掉不该读出来的东西，并保证长度可控。

语音服务不接受 【】/停顿/字音标记，这里先剥掉，别让引擎把它们念出来。
"""
import re

_CODE_BLOCK = re.compile(r"```[\s\S]*?(?:```|$)|~~~[\s\S]*?(?:~~~|$)")
_INLINE_CODE = re.compile(r"`[^`\n]*`")
_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_URL = re.compile(r"(?:https?://|file:///)[^\s<>，。！？；）】]+", re.I)
_TAG = re.compile(r"【[^】]{0,12}】")
_EMOJI = re.compile(
    "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF"
    "\U0000FE0F\U0000200D\U00002190-\U000021FF\U00002B00-\U00002BFF]"
)
_CONTROL = re.compile(r"[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F]")
# `[停顿0.5秒]` / `[停顿300毫秒]`：自动语音不切段，留着会被服务端 400（E2a）
_PAUSE = re.compile(r"\[停顿\s*\d+(?:\.\d+)?\s*(?:毫秒|秒)\]")


def clean(text: str) -> str:
    s = str(text or "")
    s = _CODE_BLOCK.sub("", s)
    s = _INLINE_CODE.sub("", s)
    s = _IMAGE.sub("", s)
    s = _LINK.sub(lambda m: m.group(1), s)
    s = _URL.sub("", s)
    s = _TAG.sub("", s)
    s = _EMOJI.sub("", s)
    s = _CONTROL.sub("", s)
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r" *\n *", "\n", s)
    s = re.sub(r"\n{2,}", "\n", s)
    return s.strip()


def truncate(text: str, limit: int) -> str:
    """超长就截到最近的句末标点，避免切半个词。

    ⚠️ 语音链路**不再调用它**（T-TTS-02）：超长一律明确拒绝 / 自动路径静默跳过，
    不再无声念一半。保留这个函数只因自检与将来需要显式裁剪的场景还在用；
    新增入口不要再拿它当长度闸门。
    """
    if len(text) <= limit:
        return text
    head = text[:limit]
    cut = max(head.rfind(ch) for ch in "。！？…")
    return head[: cut + 1] if cut > 0 else head


def auto_skip_reason(text: str, min_chars: int = 0,
                     blocked_words=(), enabled: bool = True) -> str:
    """自动朗读「不念」判定：返回原因码，空串表示照念（O-TTS-01）。

    - `too_short`：按**字符数**低于下限。用 `len(str)` 数，一个汉字算 1，
      不是 UTF-8 字节数（「嗯」是 1 字 / 3 字节，不能按 3 算）；
    - `blocked`：命中屏蔽词。子串匹配、忽略大小写，中文本身没有大小写；
    - `enabled=False` 时一律返回空串：下限与屏蔽词同时关掉。

    ⚠️ **只给自动朗读用**。LLM 工具与 `/说` 是模型/用户显式要求出声，
    不受 5 字下限与屏蔽词影响，只受 `text_max_chars` 上限约束（O-TTS-01 定案）。
    """
    s = str(text or "")
    if not enabled:
        return ""
    try:
        floor = int(min_chars)
    except (TypeError, ValueError):
        floor = 0
    if floor > 0 and len(s) < floor:
        return "too_short"
    haystack = s.casefold()
    for word in blocked_words or ():
        needle = str(word or "").strip()
        if needle and needle.casefold() in haystack:
            return "blocked"
    return ""


def drop_broken_pause(text: str) -> str:
    """截断可能切在 `[停顿0.5秒]` 中间，把没闭合的尾巴删掉。

    服务端开了 `allow_pause_markers` 后，半个标记会 400（`[停顿0.` 既不是停顿、
    也不是合法文本）；这里只处理最后一个未闭合的 `[`，不影响成对标记。
    """
    s = str(text or "")
    cut = s.rfind("[")
    if cut >= 0 and "]" not in s[cut:]:
        return s[:cut].rstrip()
    return s


def strip_pause(text: str) -> str:
    """去掉成对的 `[停顿x秒]`。

    自动语音路径**故意不切段**（切段有固有开销），所以不能把标记传给服务端——
    传了就是 400 `unsupported_markup`，整条回复会静默降级成文字。这里剥掉再合成。
    """
    return _PAUSE.sub("", str(text or ""))


# 任何方括号内容（不限长度）+ 残留的单个括号。服务端对 `[` `]` `【` `】` 一律 400
# （`server.py` 的 MARKUP 与 `prepare_text`），所以自动路径必须保证一个都不剩。
_BRACKET_GROUP = re.compile(r"\[[^\[\]]*\]|【[^【】]*】")
_LOOSE_BRACKET = re.compile(r"[\[\]【】]")


def strip_brackets(text: str) -> str:
    """删掉所有方括号内容与残留括号，自动语音专用（D：防 400 静默降级）。

    `clean()` 只删 12 字以内的 `【…】`，`[笑]`、更长的旁白、半截 `[停顿` 都会漏过去，
    实测 `她说[笑]这样啊。` 直接 400 `unsupported_markup` ⇒ 整条回复退回文字。
    这里宁可多删：括号里的内容在聊天里几乎都是旁白/标注，念出来只会更怪。

    顺序有讲究：先砍掉「没闭合的 `[` 及其后全部」（截断产生的半截标记，
    否则会剩下 `停顿` 两个字被念出来），再删成对内容，最后清残留括号。
    """
    s = str(text or "")
    cut = s.rfind("[")
    if cut >= 0 and "]" not in s[cut:]:
        s = s[:cut]
    s = _BRACKET_GROUP.sub("", s)
    s = _LOOSE_BRACKET.sub("", s)
    return re.sub(r"[ \t]{2,}", " ", s).strip()
