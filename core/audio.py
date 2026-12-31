"""语音成品时长检查（AUD-120）。

只用标准库 `wave` 读 WAV 头判断成品时长，不依赖 ffprobe / 外部进程：

- `<= VOICE_MAX_SECONDS` → 发语音条（Record）；
- `> VOICE_MAX_SECONDS` 或量不出时长（非 WAV / 截断 / 0 帧等）→ 改发音频文件（File），
  并在可附文字处给出简短说明。

阈值 58 秒与 link_parse 的语音条口径一致：QQ 语音条约 60 秒上限且不可靠，留 2 秒余量。
`text_max_chars` 仍是输入字数上限，不是成品时长上限。
"""
import io
import math
import wave

VOICE_MAX_SECONDS = 58.0
_MAX_PLAUSIBLE_SECONDS = 86400.0  # >24h 视为头信息异常


def wav_duration_seconds(raw: bytes) -> float | None:
    """用标准库 `wave` 读 WAV 头算时长（秒）。

    非 WAV、头部截断、数据截断（不足声明帧数）、0 帧、采样率/声道/位宽不合法、
    非有限值或超过 24 小时，一律返回 None；不抛异常。
    """
    if not raw:
        return None
    try:
        with wave.open(io.BytesIO(raw), "rb") as wav:
            rate = wav.getframerate()
            frames = wav.getnframes()
            channels = wav.getnchannels()
            width = wav.getsampwidth()
            if rate <= 0 or frames <= 0 or channels <= 0 or width <= 0:
                return None
            seconds = frames / float(rate)
            if (
                not math.isfinite(seconds)
                or seconds <= 0
                or seconds > _MAX_PLAUSIBLE_SECONDS
            ):
                return None
            expected = frames * channels * width
            if expected > len(raw):
                return None
            data = wav.readframes(frames)
    except (wave.Error, EOFError, OSError, ValueError, TypeError):
        return None
    if len(data) < expected:
        return None
    return seconds


def file_fallback_note(seconds: float | None) -> str:
    """成品不能按语音条发送时给用户的简短说明。"""
    if seconds is None:
        return "无法确认时长，已改发音频文件。"
    return (
        f"这段语音约 {seconds:.0f} 秒，超过语音条 {VOICE_MAX_SECONDS:.0f} 秒上限，"
        "已改发音频文件。"
    )
