"""IndexTTS 语音插件（v0.7.8）。

对接 aemeath-tts 兼容 HTTP 服务（默认 http://127.0.0.1:9883），把 LLM 的文字回复换成语音。
三条硬约束（都会静默失败，别拆）：

1. `chain.clear()` 必须在 Record 构造成功之后——先清再构造，构造一失败文字也没了。
2. 自动出声的三道闸顺序固定：本轮已出声 → 会话冷却 → 才掷骰子。
3. 插件侧 `Semaphore(1)`：服务是单模型串行，别让并发把队列打满。
"""
import asyncio
import hashlib
import math
import os
import random
import shutil
import time
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import filter
from astrbot.api.star import Context, Star
from astrbot.core.message.components import File, Plain, Record
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform import AstrMessageEvent
from astrbot.core.provider.entities import ProviderRequest

from .core import cache as cache_store
from .core.audio import VOICE_MAX_SECONDS, file_fallback_note, wav_duration_seconds
from .core.breaker import Breaker
from .core.cache import CACHE_CLEANUP_INTERVAL_SECONDS
from .core.client import TTSClient
from .core.config import Config
from .core.emotion import TONES, clamp_speed, default_speed, default_strength, detect
from .core.errors import TTSError
from .core.gate import decide
from .core.judge import SYSTEM_PROMPT as JUDGE_SYSTEM_PROMPT
from .core.judge import parse as parse_emotion
from .core.notice import FailureNotice, admin_targets, render_failure_summary
from .core.prompt import already_injected, build as build_voice_style
from .core.ratelimit import RateLimiter
from .core.text import (
    auto_skip_reason,
    clean,
    drop_broken_pause,
    strip_brackets,
    strip_pause,
)

# 缓存目录必须是**绝对路径**：以前是 `Path("data/plugin_data/...")`，跟着 cwd 走，
# 换个启动方式（从工作区根、从 projects/astrbot、计划任务）就写到别处，
# 表现是「昨天念过的语音今天找不到」而且没人报错（审计 T-8 / 决策 Q22）。
# 这里按 `__file__` 反推：插件固定位于 `<AstrBot根>/data/plugins/<插件名>/`，
# 所以 `<插件目录>/../../plugin_data/<插件名>` 就是运行端的数据目录，与 cwd 无关。
PLUGIN_DIR = Path(__file__).resolve().parent
DATA_DIR = PLUGIN_DIR.parent.parent / "plugin_data" / PLUGIN_DIR.name
_LEGACY_DATA_PARTS = ("data", "plugin_data", "astrbot_plugin_index_tts")
_last_spoken: dict[str, float] = {}

# LLM 判情绪的缓存上限：同一文本只问一次（重试、多段重复调用都不再花钱）
_JUDGE_CACHE_MAX = 256

# 显式语音入口（/说 与 LLM 工具）的权限/限流拒绝文案：简洁，不暴露内部参数与名单。
_EXPLICIT_DENIED_TEXT = "语音指令当前仅对管理员/白名单开放。"
_TOOL_EXPLICIT_DENIED_TEXT = "当前没有发语音的权限，这条用文字回就好。"
_TOOL_BLOCKED_TEXT = "这一轮先不发语音了，用文字回复。"


def _explicit_deny_text(reason: str, retry_after: float, *, tool: bool = False) -> str:
    """限流拒绝文案（`reason` ∈ {"queue", "cooldown"}）。"""
    if reason == "queue":
        if tool:
            return "这个会话排队的语音太多了，这条先用文字，别再调用这个工具。"
        return "这个会话排队的语音太多了，稍后再试。"
    wait = max(1, math.ceil(retry_after or 0.0))
    if tool:
        return (
            f"刚发过一条语音，{wait} 秒后再念新的；"
            "这一轮先用文字，别再调用这个工具。"
        )
    return f"刚发过一条语音，{wait} 秒后再试。"

# 这些错误码是「用户输入/参数不对」，不是服务故障：不给管理员推失败摘要，
# 否则每发一篇长文、每填错一次情绪都要报一次，真正的服务故障反而被淹掉（O-TTS-02）。
_NOTICE_SKIP_KINDS = frozenset({
    "empty_text", "too_long", "too_long_estimate",
    "bad_emotion", "bad_vector", "bad_strength", "bad_speed",
})

# `on_llm_request` 钩子的显式优先级。**必须显式声明，不能靠默认 0**：
# 框架对所有没写 priority 的钩子一律置 0，并用稳定排序 ⇒ 执行顺序 = 注册顺序
# = `os.listdir()` 的顺序，换台机器就可能变（详见 chat_tuning/main.py:171-194）。
#
# 全工作区统一编号（数值大 = 先执行）：
#     30  chat_tuning.inject_context        铺本轮语境
#     25  本插件 inject_voice_style         朗读规范（人格之后、资料旁白之前）
#     20  link_parse.annotate_card_links
#     15  rvc_sing.annotate_links
#     10  rvc_sing.annotate_audio_attachments
#      5  rvc_sing.annotate_voice_memory
#    -10  memory_growth._INJECT_PRIORITY   记忆旁白贴用户消息
_LLM_PRIO_VOICE_STYLE = 25


def _legacy_data_dir() -> Path:
    """旧版本（相对 cwd）会写到的目录：`<cwd>/data/plugin_data/astrbot_plugin_index_tts`。"""
    return Path.cwd().joinpath(*_LEGACY_DATA_PARTS)


def _migrate_legacy_cache(new_dir: Path, old_dir: Path | None = None,
                         move=None) -> dict[str, int]:
    """把旧相对目录里的 `tts_*.wav` 搬到新的绝对目录，**只搬不删旧目录**。

    失败不清场：搬不动的文件留在旧目录，用户还能手动找回；日志写明数量与原目录。
    返回 `{"moved": n, "skipped": n, "failed": n}`，调用方负责打日志。
    """
    if move is None:
        move = shutil.move
    old = Path(old_dir) if old_dir is not None else _legacy_data_dir()
    stats = {"moved": 0, "skipped": 0, "failed": 0}
    try:
        if old.resolve(strict=False) == Path(new_dir).resolve(strict=False) or not old.is_dir():
            return stats
    except OSError:
        return stats
    try:
        Path(new_dir).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning(f"[index_tts] 旧缓存迁移失败：新目录建不出来 {new_dir}：{exc}")
        stats["failed"] = len(list(old.glob("tts_*.wav")))
        return stats
    for src in sorted(old.glob("tts_*.wav")):
        dst = Path(new_dir) / src.name
        if dst.exists():
            stats["skipped"] += 1
            continue
        try:
            move(str(src), str(dst))
            stats["moved"] += 1
        except OSError as exc:
            stats["failed"] += 1
            logger.warning(f"[index_tts] 旧缓存迁移失败，保留原文件 {src}：{exc}")
    if stats["moved"] or stats["skipped"] or stats["failed"]:
        logger.info(
            f"[index_tts] 旧缓存迁移：搬走 {stats['moved']}、已存在 {stats['skipped']}、"
            f"失败 {stats['failed']}（旧目录 {old} → {new_dir}）"
        )
    if stats["failed"]:
        logger.warning(f"[index_tts] 旧缓存未搬完，旧目录保留：{old}")
    return stats


def cache_dir_error(path: Path) -> str:
    """缓存目录可写自检：成功返回空串，失败返回可读错误码与原因。"""
    probe = None
    try:
        Path(path).mkdir(parents=True, exist_ok=True)
        probe = Path(path) / f".write_test_{os.getpid()}"
        probe.write_bytes(b"ok")
        return ""
    except OSError as exc:
        return f"cache_not_writable: {path}（{exc}）"
    finally:
        if probe is not None:
            try:
                probe.unlink(missing_ok=True)
            except OSError:
                pass


def _write_wav_file(path: Path, raw: bytes) -> None:
    """把 WAV 字节写到缓存路径（阻塞 I/O，放线程里跑）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)


class IndexTTSPlugin(Star):
    def __init__(self, context: Context, config=None):
        super().__init__(context)
        # U-X-05：启动时做一次配置审阅（只读 + 纯函数迁移），失败不影响加载。
        try:
            from pathlib import Path

            from .core.config_migrate import log_config_audit

            log_config_audit(
                config or {},
                logger,
                Path(__file__).resolve().parent / "_conf_schema.json",
            )
        except Exception as exc:  # noqa: BLE001 - 审阅失败不影响插件加载
            logger.warning("[config] 审阅失败（不影响插件加载）: %s", exc)
        self.cfg = Config(config)
        self.client = TTSClient(self.cfg)
        self._sem = asyncio.Semaphore(1)
        self._counter = 0
        self._judge_cache: dict[str, str] = {}
        # 服务可用性熔断：连续连不上就短时封锁，避免每次对话都等连接超时，
        # 也避免把失败记录写进上下文（`on_llm_request` 据此摘掉工具）
        self.breaker = Breaker()
        # 启动探活的后台任务。探活本身要等连接超时（服务日常不在线），
        # **不能挂在插件加载链上同步等**，所以放 create_task 里跑。
        self._probe_task: asyncio.Task | None = None
        # 缓存目录自检失败时记下可读原因，合成入口直接拒绝，不再抛裸 OSError。
        self._cache_error = ""
        # 失败摘要的限频状态（O-TTS-02）：只给管理员私聊推，同一错误码一小时内一条。
        self._fail_notice = FailureNotice()
        # 显式入口（/说 与 LLM 工具）共享的权限/限流状态（AUD-008）。
        self._limiter = RateLimiter(
            cooldown=self.cfg.explicit_cooldown_seconds,
            queue_limit=self.cfg.explicit_queue_limit,
        )
        # 周期缓存清理任务（AUD-011）：initialize 里创建，terminate 里取消。
        self._cache_task: asyncio.Task | None = None

    async def initialize(self):
        # 每次初始化都重新评估缓存状态：管理员移走坏/高版本清单后重载即可恢复。
        self._cache_error = ""
        # 1) 先把旧 cwd 相对目录里的缓存搬过来（只搬 tts_*.wav，旧目录保留）。
        await asyncio.to_thread(_migrate_legacy_cache, DATA_DIR)
        # 2) 新目录必须可写：不可写就记错误码，让 `/语音状态` 与工具失败文案能看懂。
        err = await asyncio.to_thread(cache_dir_error, DATA_DIR)
        if err:
            self._cache_error = err
            logger.error(f"[index_tts] 缓存目录不可写[{err.split(':', 1)[0]}]：{err}")
        else:
            logger.info(f"[index_tts] 缓存目录：{DATA_DIR}（可写）")
            # 3) 清单/版本治理（AUD-005）：缺失补 v1、旧版走迁移链、损坏隔离重建；
            #    > 当前 / 迁移失败 / 读失败 → fail-closed（不写、不删、不合成）。
            status, detail = await asyncio.to_thread(cache_store.ensure_manifest, DATA_DIR)
            if status in ("newer", "failed"):
                self._cache_error = detail
                logger.error(f"[index_tts] 缓存清单检查失败（{status}）：{detail}")
            else:
                logger.info(
                    f"[index_tts] 缓存清单 {status}：{detail}"
                    f"（schema_version={cache_store.CACHE_SCHEMA_VERSION}，"
                    f"owner={cache_store.CACHE_OWNER}）"
                )
        token = self.cfg.token()
        if not token:
            logger.warning(f"[index_tts] token 为空：{self.cfg.token_source}")
        else:
            logger.info(f"[index_tts] token 来源：{self.cfg.token_source}")
        logger.info(f"[index_tts] 已加载 v{__version__}，服务={self.cfg.base_url} "
                    f"概率={self.cfg.auto_tts_prob} 冷却={self.cfg.auto_cooldown_seconds}s")
        if token:
            # 启动期探活异步化：桌面机 198.51.100.10 的 9883 只有手动开时才在线，
            # 同步等它失败一次就是 5 秒（日志里 17 次探活失败即每次启动白等一次）。
            # 现在加载完成不等待探测结果，探测只用于内部状态与日志。
            self._probe_task = asyncio.create_task(self._probe_health())
        # 4) 缓存健康时按当前上限清一次；之后每小时清理（fail-closed 时任务空转不删）。
        if not getattr(self, "_cache_error", ""):
            await self._prune_async()
        old_task = getattr(self, "_cache_task", None)
        if old_task is not None and not old_task.done():
            old_task.cancel()
            try:
                await old_task
            except asyncio.CancelledError:
                pass
        self._cache_task = asyncio.create_task(self._cache_janitor())

    async def _probe_health(self):
        """后台探活：结果只进日志，失败不影响插件加载与任何功能开关。

        `/health` 只有 `TCP 通` 不够：模型空闲卸载时 `ok=false / state=loading`，
        必须按 `ready` 判断（服务端 `ok` 即 ready 的旧口径也兼容）。
        """
        try:
            h = await self.client.health()
            if h.get("ready"):
                logger.info(f"[index_tts] 服务就绪 ready=true state={h.get('state')} "
                            f"queue={h.get('queue')} gpu={h.get('gpu_mib')}MiB")
            else:
                logger.warning(
                    f"[index_tts] 服务未就绪[ERR_NOT_READY]：ready=false "
                    f"state={h.get('state')} error={h.get('error')}；"
                    f"首条合成会走预热重试"
                )
        except TTSError as exc:
            logger.warning(f"[index_tts] 探活失败（{exc.kind}）：{self.cfg.base_url} {exc.detail}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[index_tts] 探活异常：{exc}")

    async def terminate(self):
        # 先取消还在路上的探活，再关连接：否则关客户端时后台请求会报错刷日志。
        task = getattr(self, "_probe_task", None)
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        cache_task = getattr(self, "_cache_task", None)
        if cache_task is not None and not cache_task.done():
            cache_task.cancel()
            try:
                await cache_task
            except asyncio.CancelledError:
                pass
        await self.client.close()

    # ── 缓存保留与清单（AUD-011 / AUD-005-IT）────────────────────────────────

    def _cache_limits(self) -> dict:
        return {
            "max_files": self.cfg.cache_max_files,
            "max_mb": self.cfg.cache_max_mb,
            "max_age_days": self.cfg.cache_max_age_days,
        }

    async def _prune_async(self, protect: tuple[Path, ...] = ()) -> dict:
        """按当前配置阈值清理旧缓存（线程里扫描/删除，不阻塞事件循环）。"""
        # fail-closed：缓存清单异常/版本过高时绝不删除任何缓存文件。
        if getattr(self, "_cache_error", ""):
            return {}
        try:
            stats = await asyncio.to_thread(
                cache_store.prune_cache,
                DATA_DIR,
                protect=tuple(protect),
                **self._cache_limits(),
            )
        except Exception as exc:  # noqa: BLE001 - 清理失败不影响合成
            logger.warning(f"[index_tts] 清理旧缓存失败[ERR_CACHE_PRUNE]：{exc}")
            return {}
        if stats.get("deleted") or stats.get("failed"):
            logger.info(
                f"[index_tts] 缓存清理：删 {stats.get('deleted', 0)} 个 / "
                f"{stats.get('freed_bytes', 0) / 1048576:.1f}MB"
                + (f"，失败 {stats.get('failed')} 个（下轮重试）" if stats.get("failed") else "")
                + f"，剩 {stats.get('files', 0)} 个 / {stats.get('bytes', 0) / 1048576:.1f}MB"
            )
        return stats

    async def _maintenance_once(self):
        """周期维护一次；fail-closed（_cache_error 非空）时什么都不删。"""
        if getattr(self, "_cache_error", ""):
            return
        await self._prune_async()

    async def _cache_janitor(self):
        while True:
            await asyncio.sleep(CACHE_CLEANUP_INTERVAL_SECONDS)
            try:
                await self._maintenance_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[index_tts] 周期缓存清理异常：{exc}")

    def cache_stats(self) -> dict:
        """内部只读缓存统计（给 `/语音状态` 与测试复用；不新开 Web API）。"""
        return cache_store.cache_stats(DATA_DIR, **self._cache_limits())

    async def cache_cleanup(self) -> dict:
        """按当前配置阈值清理一次缓存（内部 API；不新增 QQ 命令）。"""
        return await self._prune_async()

    # ── 合成 ────────────────────────────────────────────────────────────────

    async def _judge_provider(self, event: AstrMessageEvent):
        """判情绪用的 provider：配置了 id 就用它，否则用当前会话模型。

        `context` 为空（`e2e_local.py` 用 `context=None` 造插件）时返回 None，
        调用方回退关键词表 —— 不能因为拿不到模型就出不了声。
        """
        ctx = getattr(self, "context", None)
        if ctx is None:
            return None
        pid = self.cfg.emotion_judge_provider_id
        if pid:
            try:
                provider = ctx.get_provider_by_id(pid)
            except Exception:  # noqa: BLE001
                provider = None
            if provider is not None:
                return provider
            logger.warning(f"[index_tts] 情绪判断模型 {pid} 不存在，退回当前会话模型")
        try:
            return await ctx.get_using_provider_async(event.unified_msg_origin)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[index_tts] 取不到判断模型：{exc}")
            return None

    async def _judge_emotion(self, event: AstrMessageEvent, text: str) -> str | None:
        """问 LLM「这段用哪种语气念」，失败/超时一律返回 None（调用方回退关键词）。

        **只在正要出声时调用**（三道闸已过），所以不会为「这轮不发语音」白花一次调用。
        """
        if not self.cfg.emotion_judge_enabled:
            return None
        key = hashlib.sha1(text.encode("utf-8")).hexdigest()
        cached = self._judge_cache.get(key)
        if cached:
            return cached
        provider = await self._judge_provider(event)
        if provider is None:
            return None
        try:
            resp = await asyncio.wait_for(
                provider.text_chat(
                    prompt=f"【要念的文字】\n{text}",
                    system_prompt=JUDGE_SYSTEM_PROMPT,
                    contexts=[],
                ),
                timeout=self.cfg.emotion_judge_timeout,
            )
        except asyncio.TimeoutError:
            logger.warning(
                f"[index_tts] 情绪判断超时（>{self.cfg.emotion_judge_timeout:.0f}s），回退关键词表"
            )
            return None
        except Exception as exc:  # noqa: BLE001 - 判断失败一律回退关键词
            logger.warning(f"[index_tts] 情绪判断失败，回退关键词表：{exc}")
            return None
        kind = parse_emotion(getattr(resp, "completion_text", ""))
        if kind:
            if len(self._judge_cache) >= _JUDGE_CACHE_MAX:
                self._judge_cache.pop(next(iter(self._judge_cache)))
            self._judge_cache[key] = kind
        return kind

    async def _ensure_ready(self) -> None:
        """合成前检查缓存清单/目录状态与熔断状态；都不满足时抛可读 TTSError。"""
        cache_err = getattr(self, "_cache_error", "")
        if cache_err:
            # 清单版本过高/损坏/读失败 → fail-closed（cache_blocked）；
            # 缓存目录不可写仍沿用旧错误码 cache_error。
            if cache_err.startswith(("cache_schema_newer", "cache_manifest_error")):
                raise TTSError("cache_blocked", cache_err)
            raise TTSError("cache_error", cache_err)
        # 熔断中直接拒绝，**不进信号量、不碰网络、也不问判情绪模型**：
        # 否则一个卡住的请求会占住 sem=1，后面的调用全部排队，表现出来还是「一直在等」。
        breaker = getattr(self, "breaker", None)
        if breaker is not None and not breaker.allow():
            raise TTSError("unavailable", f"breaker={breaker.state()}")

    async def _resolve_voice(self, text: str, emotion: str | None = None,
                             strength: float | None = None, speed: float | None = None,
                             event: AstrMessageEvent | None = None):
        """决定情绪、强度与语速；判情绪模型只在确定出声后调用一次。"""
        if emotion and self.cfg.emotion_enabled:
            kind = emotion
            # 只点名情绪时按该情绪的默认档给强度；否则「激烈」和「日常」会一样平（实测最伤真人感）
            level = strength or default_strength(emotion, self.cfg.emotion_strength)
        elif self.cfg.emotion_enabled:
            judged = await self._judge_emotion(event, text) if event is not None else None
            if judged:
                kind = judged
                level = strength or default_strength(judged, self.cfg.emotion_strength)
            else:
                kind, level = detect(text, self.cfg.emotion_default, self.cfg.emotion_strength)
                level = strength or level
        else:
            kind = self.cfg.emotion_default
            level = strength or self.cfg.emotion_strength
        level = max(15.0, min(100.0, float(level)))
        # 语速：显式传入优先；否则按情绪取默认档（激动略快、低落略慢），关掉开关就恒为 1.0。
        # 服务端用 ffmpeg atempo 实现（0.8–1.5），实测精确：1.0→4.644s / 0.9→5.146s / 1.15→4.040s。
        if speed:
            rate = clamp_speed(speed)
        elif self.cfg.speed_enabled:
            rate = clamp_speed(default_speed(kind))
        else:
            rate = 1.0
        return kind, level, rate

    async def _synth(self, text: str, kind: str, level: float, rate: float,
                     allow_pause: bool = False) -> bytes:
        """调服务合成 WAV 字节（Semaphore(1) 串行；not_ready 自动预热后重试一次）。"""
        breaker = getattr(self, "breaker", None)
        try:
            async with self._sem:
                try:
                    raw = await self.client.synth(text, kind, level, allow_pause=allow_pause,
                                                  speed=rate,
                                                  interval_silence_ms=self.cfg.interval_silence_ms)
                except TTSError as exc:
                    if exc.kind != "not_ready":
                        raise
                    # 空闲 30 分钟后模型会被卸载（state=idle），不自动唤醒就永久哑掉（治理清单 A1）。
                    logger.warning(f"[index_tts] 服务未就绪，自动预热后重试（{exc.detail or exc.kind}）")
                    h = await self.client.prewarm()  # 失败会抛 TTSError，由调用方降级成文字
                    logger.info(f"[index_tts] 预热完成 state={h.get('state')}，重试合成")
                    raw = await self.client.synth(text, kind, level, allow_pause=allow_pause,
                                                  speed=rate,
                                                  interval_silence_ms=self.cfg.interval_silence_ms)
        except TTSError as exc:
            if breaker is not None and breaker.record_failure(exc.kind):
                # 打「本次还剩多久」，不是 `cooldown`（那是翻倍后留给下一次的值，
                # 直接打会让人以为这次要锁 120 秒）。
                logger.warning(
                    f"[index_tts] 语音服务连续失败，熔断 {breaker.remaining():.0f}s"
                    f"（{exc.kind}）：{exc.detail}"
                )
            raise
        else:
            if breaker is not None:
                breaker.record_success()
            # 注意：**不**因一次成功就清空失败摘要的限频。服务抖动时
            # 「失败 → 成功 → 失败」会把冷却重置掉，等于回到「每失败一条推一次」。
            # 冷却固定 1 小时，期间同类失败只合并计数，到点才再推一条。
        return raw

    async def _store_wav(self, raw: bytes, protect: tuple[Path, ...] = ()) -> Path:
        """把整段 WAV 写入缓存（线程写盘）并按保留策略清理旧缓存。"""
        self._counter += 1
        path = DATA_DIR / f"tts_{int(time.time() * 1000)}_{self._counter}.wav"
        try:
            await asyncio.to_thread(_write_wav_file, path, raw)
        except OSError as exc:
            # 写缓存失败要变成可读错误码，不要抛裸 OSError
            # （工具路径只 catch TTSError，裸异常会变成框架级错误）。
            self._cache_error = f"cache_not_writable: {DATA_DIR}（{exc}）"
            logger.error(f"[index_tts] 写缓存失败[cache_error]：{path}：{exc}")
            raise TTSError("cache_error", str(exc)) from exc
        await self._prune_async(protect=tuple(protect) + (path,))
        return path

    async def _record(self, text: str, emotion: str | None = None,
                      allow_pause: bool = False, strength: float | None = None,
                      speed: float | None = None,
                      event: AstrMessageEvent | None = None) -> Record:
        """旧接口（兼容旧调用/测试）：合成并返回 Record，不做成品时长判断。

        三个对外入口用 `_record_payload`（成品 >58s 或量不出时长会改发 File）。
        """
        await self._ensure_ready()
        kind, level, rate = await self._resolve_voice(text, emotion, strength, speed, event)
        raw = await self._synth(text, kind, level, rate, allow_pause)
        path = await self._store_wav(raw)
        return Record.fromFileSystem(str(path))

    async def _record_payload(self, text: str, emotion: str | None = None,
                              allow_pause: bool = False, strength: float | None = None,
                              speed: float | None = None,
                              event: AstrMessageEvent | None = None):
        """合成一次并按成品时长决定发送组件（AUD-120）。

        返回 `(seconds, payload)`：seconds 为用标准库 wave 量出的成品时长（量不出为 None）；
        payload 在 `<= VOICE_MAX_SECONDS` 时是 `[Record]`；超过上限或量不出时长时是
        `[Plain(说明), File]`（不切分、不发多条语音）。整段 WAV 始终保存进缓存。
        """
        await self._ensure_ready()
        kind, level, rate = await self._resolve_voice(text, emotion, strength, speed, event)
        raw = await self._synth(text, kind, level, rate, allow_pause)
        seconds = wav_duration_seconds(raw)
        path = await self._store_wav(raw)
        if seconds is not None and seconds <= VOICE_MAX_SECONDS:
            logger.debug(f"[index_tts] 语音 {seconds:.1f}s → {path.name}")
            return seconds, [Record.fromFileSystem(str(path))]
        note = file_fallback_note(seconds)
        duration = "未知" if seconds is None else f"{seconds:.1f}s"
        logger.info(
            f"[index_tts] 成品时长 {duration}，不满足语音条 ≤{VOICE_MAX_SECONDS:.0f}s，"
            f"改发音频文件 {path.name}"
        )
        return seconds, [Plain(note), File(name=path.name, file=str(path))]

    # ── 失败摘要（O-TTS-02）─────────────────────────────────────────────────

    @staticmethod
    def _platform_of(event: AstrMessageEvent) -> str:
        """当前事件的平台前缀（umo 第一段，如 `snowluma`）。取不到就返回空串。"""
        umo = getattr(event, "unified_msg_origin", "") or ""
        if ":" in umo:
            return umo.split(":", 1)[0]
        try:
            return str(event.get_platform_id() or "")
        except Exception:  # noqa: BLE001 - 平台适配器形态不一
            return ""

    def _admin_ids(self) -> list[str]:
        """AstrBot 主配置里的管理员 QQ（`cmd_config.json` 顶层 `admins_id`）。

        管理员身份是**框架级**概念（`event.is_admin()` 也用它），这里不另设配置，
        否则两份名单必然漂移。取不到就返回空列表 —— 调用方据此跳过，**绝不猜**。
        """
        try:
            cfg = self.context.get_config()
            raw = cfg.get("admins_id") if cfg is not None else None
        except Exception as exc:  # noqa: BLE001 - 读不到名单不配发通知
            logger.debug(f"[index_tts] 读取管理员名单失败：{exc}")
            return []
        if isinstance(raw, (list, tuple, set)):
            return [str(x).strip() for x in raw if str(x).strip()]
        if isinstance(raw, str):
            return [x.strip() for x in raw.replace("\n", ",").split(",") if x.strip()]
        return []

    async def _notice_status(self) -> str:
        """失败摘要里的服务状态：熔断状态 + 一次短探活（最多 3 秒，失败不抛）。

        探活超时必须截断：失败摘要不能反过来把一轮对话再拖 5 秒。
        """
        parts: list[str] = []
        breaker = getattr(self, "breaker", None)
        if breaker is not None:
            state = breaker.state()
            if state == "open":
                parts.append(f"熔断=open（剩 {breaker.remaining():.0f}s）")
            else:
                parts.append(f"熔断={state}")
        client = getattr(self, "client", None)
        if client is not None and hasattr(client, "health"):
            try:
                h = await asyncio.wait_for(client.health(force=True), timeout=3.0)
                parts.append(
                    f"探活=ready:{bool(h.get('ready'))} "
                    f"state:{h.get('state') or '?'} queue:{h.get('queue')}"
                )
            except asyncio.TimeoutError:
                parts.append("探活=超时（3s）")
            except TTSError as exc:
                parts.append(f"探活=失败（{exc.kind}）")
            except Exception as exc:  # noqa: BLE001 - 探活只是附加信息
                parts.append(f"探活=异常（{type(exc).__name__}）")
        return "；".join(parts) or "无"

    async def _notify_admin_failure(self, exc: TTSError, event: AstrMessageEvent,
                                    scene: str) -> None:
        """合成失败时给管理员私聊发一条摘要；群里**一条都不多发**。

        - 目标只由 `platform:FriendMessage:<管理员QQ>` 拼成，群 umo 永远不会成为目标；
        - 同一错误码一小时内只推一条，被压下的次数合并进下一条（`FailureNotice`）；
        - 任何异常（名单读不到、平台没匹配上、发送失败）都只记日志，不影响本轮回复。
        """
        if exc.kind in _NOTICE_SKIP_KINDS:
            return
        context = getattr(self, "context", None)
        notice = getattr(self, "_fail_notice", None)
        if context is None or notice is None:
            return
        try:
            targets = admin_targets(self._platform_of(event), self._admin_ids())
        except Exception as exc2:  # noqa: BLE001
            logger.debug(f"[index_tts] 失败摘要跳过：{exc2}")
            return
        if not targets:
            logger.debug(f"[index_tts] 没有可用的管理员私聊会话，失败摘要跳过（{exc.kind}）")
            return
        send, merged = notice.take(exc.kind)
        if not send:
            logger.debug(f"[index_tts] 失败摘要限频中（{exc.kind}），本次不推")
            return
        status = await self._notice_status()
        text = render_failure_summary(
            scene=scene,
            kind=exc.kind,
            detail=exc.detail,
            status=status,
            origin=getattr(event, "unified_msg_origin", "") or "",
            merged=merged,
        )
        logger.info(f"[index_tts] 合成失败，向管理员私聊推送摘要（{exc.kind}）")
        for target in targets:
            try:
                sent = await context.send_message(target, MessageChain().message(text))
                if sent is False:
                    logger.warning(f"[index_tts] 失败摘要发送失败：平台没匹配上（{target}）")
            except Exception as exc2:  # noqa: BLE001 - 通知失败不该带崩合成链路
                logger.warning(f"[index_tts] 失败摘要发送失败（{target}）：{exc2}")

    # ── 显式入口权限与共享限流（AUD-008）────────────────────────────────────

    def _sender_id(self, event) -> str:
        try:
            return str(event.get_sender_id() or "").strip()
        except Exception:  # noqa: BLE001 - 平台适配器/测试桩形态不一
            return ""

    def _explicit_allowed(self, event) -> bool:
        """显式语音权限：默认全员；开启 admin_only 后仅管理员或白名单用户。"""
        if not self.cfg.explicit_admin_only:
            return True
        try:
            is_admin = bool(event.is_admin())
        except Exception:  # noqa: BLE001 - 拿不到身份按非管理员处理
            is_admin = False
        if is_admin:
            return True
        sender_id = self._sender_id(event)
        return bool(sender_id) and sender_id in self.cfg.explicit_whitelist

    def _get_limiter(self) -> RateLimiter:
        # 兼容 object.__new__ 构造的旧测试桩：没有 _limiter 时按当前配置现建。
        limiter = getattr(self, "_limiter", None)
        if limiter is None:
            limiter = RateLimiter(
                cooldown=self.cfg.explicit_cooldown_seconds,
                queue_limit=self.cfg.explicit_queue_limit,
            )
            self._limiter = limiter
        return limiter

    def _event_keys(self, event) -> tuple[str, str]:
        session = str(getattr(event, "unified_msg_origin", "") or "")
        sender_id = self._sender_id(event)
        platform = self._platform_of(event)
        user = f"{platform}:{sender_id}" if sender_id else session
        return user, session

    def _acquire_explicit(self, event):
        user, session = self._event_keys(event)
        return self._get_limiter().acquire(user, session)

    def _release_explicit(self, lease, ok: bool) -> None:
        self._get_limiter().release(lease, ok)

    # ── 提示词修补 ──────────────────────────────────────────────────────────

    @filter.on_llm_request(priority=_LLM_PRIO_VOICE_STYLE)
    async def inject_voice_style(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        """告诉模型「你的回复会被念出来」，让它直接写成好念的样子（治理清单 E1）。

        ⚠️ 必须挂 `on_llm_request`，不能只在 `on_decorating_result` 里清洗：
        到那一步模型已经把 emoji、括号旁白、「用××语气说」写出来了，
        `core/text.py` 只能删符号，删不掉旁白与语气指令，它们会被原样念出来。

        ⚠️ 按标题判重：`on_llm_request` 上还有 chat_tuning / memory_growth 等钩子在改
        `system_prompt`，同一段不能重复追加，否则提示词越跑越长。

        ⚠️ 同一个钩子还负责**熔断时摘工具**（见下）：服务连不上时把 `aemeath_tts`
        从本轮工具表移除，模型看不见就不会调，也就不会在上下文留下失败记录。
        """
        if not self.cfg.enabled:
            return
        breaker = getattr(self, "breaker", None)
        if breaker is not None and not breaker.allow():
            # `req.func_tool` 是每请求新建的副本（func_tool_manager.get_full_tool_set
            # 每次 new ToolSet），摘掉只影响本轮，不动插件注册；熔断恢复后自然回来。
            tools = getattr(req, "func_tool", None)
            if tools is not None:
                try:
                    tools.remove_tool("aemeath_tts")
                except Exception:  # noqa: BLE001 - 工具表形态变了不该带崩整轮
                    pass
            # 再给一句短提示，免得模型嘴上承诺「我发语音给你」却发不出来。
            # 这是 system_prompt，不进会话历史，所以不会长期污染上下文。
            hint = "（语音服务暂时不可用，这一轮别承诺发语音，用文字说就好。）"
            if hint not in (req.system_prompt or ""):
                req.system_prompt = f"{req.system_prompt or ''}\n{hint}\n"
            return
        if not self.cfg.voice_style_enabled:
            return
        if already_injected(getattr(req, "system_prompt", "")):
            return
        text = build_voice_style(self.cfg.voice_style_text, self.cfg.auto_max_msg_len)
        if text:
            req.system_prompt = f"{req.system_prompt or ''}\n{text}\n"

    # ── 自动转语音 ──────────────────────────────────────────────────────────

    def _should_speak(self, event: AstrMessageEvent) -> bool:
        if event.get_extra("_index_tts_spoken"):
            return False
        umo = getattr(event, "unified_msg_origin", "") or ""
        left = 0.0
        if self.cfg.auto_cooldown_seconds > 0:
            last = _last_spoken.get(umo, 0.0) if umo else 0.0
            left = max(0.0, self.cfg.auto_cooldown_seconds - (time.monotonic() - last))
        rolled = event.get_extra("_index_tts_rolled")
        if rolled is None:
            rolled = random.random() <= self.cfg.auto_tts_prob
            event.set_extra("_index_tts_rolled", rolled)
        return decide(False, left, bool(rolled))

    @filter.on_decorating_result(priority=14)
    async def on_decorating_result(self, event: AstrMessageEvent):
        if not self.cfg.enabled or not self.cfg.auto_enabled:
            return
        result = event.get_result()
        if not result or not result.chain:
            return
        chain = result.chain
        if not all(isinstance(seg, Plain) for seg in chain):
            return
        # 自动语音不切段（切段有固有开销）⇒ 先剥掉停顿标记，别让服务端 400 把整条降级成文字。
        # 再剥掉所有方括号内容：`[笑]`、超长 `【…】`、半截 `[停顿` 都会让服务端 400（实测）。
        text = strip_brackets(strip_pause(clean("\n".join(seg.text for seg in chain)))).strip()
        if not text:
            return
        # O-TTS-01：自动朗读下限 5 字 + 屏蔽词。**只拦自动路径**：
        # 模型显式调 aemeath_tts、用户 `/说` 是「明确要求出声」，不受这条约束，
        # 只受 text_max_chars 上限。按字符数算（`len`），不是字节。
        skip = auto_skip_reason(
            text,
            min_chars=self.cfg.auto_min_chars,
            blocked_words=self.cfg.blocked_words,
            enabled=self.cfg.auto_filter_enabled,
        )
        if skip:
            logger.debug(f"[index_tts] 自动朗读跳过[{skip}]：{len(text)} 字")
            return
        if len(text) > self.cfg.auto_max_msg_len:
            return
        if len(text) > self.cfg.text_max_chars:
            return
        if not self._should_speak(event):
            return
        try:
            _seconds, payload = await self._record_payload(text, event=event)
        except TTSError as exc:
            logger.error(f"[index_tts] 自动合成失败：{exc.kind} {exc.detail}")
            # 群聊里保持静默降级（原文字回复不动）；只给管理员私聊推一条摘要。
            await self._notify_admin_failure(exc, event, "自动朗读")
            return
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[index_tts] 自动合成异常：{exc}")
            return
        chain.clear()
        # 正常是 [Record]；成品超 58s/量不出时长时是 [Plain(说明), File]（自动路径尽量带说明）。
        chain.extend(payload)
        event.set_extra("_index_tts_spoken", True)
        umo = getattr(event, "unified_msg_origin", "") or ""
        if umo:
            _last_spoken[umo] = time.monotonic()

    # ── 指令 ────────────────────────────────────────────────────────────────

    def _too_long_message(self, text: str) -> str:
        """工具/指令路径的统一超长回复：明确拒绝，不截断（T-TTS-02 / Q23）。"""
        limit = int(self.cfg.text_max_chars)
        if len(text) <= limit:
            return ""
        return (
            f"太长了，没念：这段 {len(text)} 字，超过上限 {limit} 字；"
            "分两段发吧，念一半不如不念。"
        )

    @filter.command("说", alias={"v5", "V5"})
    async def on_command(self, event: AstrMessageEvent):
        """说 <内容>：直接合成语音；成品超过约 58 秒或量不出时长时改发音频文件。"""
        if not self.cfg.enabled:
            yield event.plain_result("语音功能当前是关闭状态。")
            return
        if not self._explicit_allowed(event):
            logger.debug("[index_tts] /说 被权限拒绝")
            yield event.plain_result(_EXPLICIT_DENIED_TEXT)
            return
        raw = (event.message_str or "").strip().lstrip("/")
        for name in ("说", "v5", "V5"):
            if raw.startswith(name):
                raw = raw[len(name):]
                break
        text = drop_broken_pause(clean(raw).strip())
        if not text:
            yield event.plain_result("要说啥？格式：/说 <内容>")
            return
        too_long = self._too_long_message(text)
        if too_long:
            yield event.plain_result(too_long)
            return
        lease, reason, retry_after = self._acquire_explicit(event)
        if lease is None:
            logger.debug(f"[index_tts] /说 被限流拒绝（{reason}）")
            yield event.plain_result(_explicit_deny_text(reason, retry_after))
            return
        ok = False
        error: TTSError | None = None
        payload = None
        try:
            _seconds, payload = await self._record_payload(
                text, allow_pause=self.cfg.pause_markers_enabled, event=event)
            ok = True
        except TTSError as exc:
            error = exc
        finally:
            # 先释放租约再回复（不占着租约等框架发送）；失败/取消自动退款。
            self._release_explicit(lease, ok)
        if error is not None:
            # 指令是用户显式要求：失败给文字说明（群里也不多发），管理员另收摘要。
            await self._notify_admin_failure(error, event, "指令 /说")
            yield event.plain_result(error.text)
            return
        # 正常是 [Record]；成品超 58s/量不出时长时是 [Plain(说明), File]。
        yield event.chain_result(payload)

    @filter.command("语音状态")
    async def status_command(self, event: AstrMessageEvent):
        """语音状态：检查服务地址、token 来源与服务就绪情况"""
        # 地址与 token 路径属于部署内情，群里不展示：以前对所有人开放等于泄露面。
        try:
            is_admin = bool(event.is_admin())
        except Exception:  # noqa: BLE001 - 拿不到身份就按非管理员处理
            is_admin = False
        token = self.cfg.token()
        lines = [
            f"开关：{'开' if self.cfg.enabled else '关'}，自动出声：{'开' if self.cfg.auto_enabled else '关'}",
        ]
        if is_admin:
            lines.extend([
                f"服务：{self.cfg.base_url}",
                f"token：{self.cfg.token_source or '未解析'}",
                f"概率 {self.cfg.auto_tts_prob}，冷却 {self.cfg.auto_cooldown_seconds:.0f}s，"
                f"上限 {self.cfg.auto_max_msg_len} 字",
            ])
            try:
                stats = await asyncio.to_thread(self.cache_stats)
                lines.append(
                    f"缓存：{stats['files']} 个 / {stats['bytes'] / 1048576:.1f}MB"
                    f"（上限 {stats['max_files'] or '不限'} 个 / "
                    f"{stats['max_mb'] or '不限'}MB / {stats['max_age_days'] or '不限'} 天）"
                )
            except Exception:  # noqa: BLE001 - 统计失败不影响状态查询
                lines.append("缓存：统计失败")
        if not token:
            lines.append("状态：token 缺失，无法合成" if is_admin else "状态：未就绪")
            yield event.plain_result("\n".join(lines))
            return
        cache_error = getattr(self, "_cache_error", "")
        if cache_error:
            lines.append(f"缓存：不可用[{cache_error.split(':', 1)[0]}]")
        try:
            # 用户主动查状态时必须绕过探活退避：服务刚被打开时不能还显示「连不上」。
            h = await self.client.health(force=True)
            if is_admin:
                lines.append(f"状态：ready={bool(h.get('ready'))} state={h.get('state')} "
                             f"queue={h.get('queue')} gpu={h.get('gpu_mib')}MiB")
            if not h.get("ready"):
                if is_admin and h.get("state") == "idle":
                    lines.append("未就绪[ERR_NOT_READY]：模型已空闲卸载（下一次合成会自动重载，约 2 分钟）")
                elif is_admin:
                    lines.append(f"未就绪[ERR_NOT_READY]：{h.get('error') or '模型加载中'}")
                else:
                    lines.append("状态：未就绪，稍等再试")
            elif not is_admin:
                lines.append("状态：正常")
        except TTSError as exc:
            lines.append(
                f"状态：连不上（{exc.kind}）{exc.text}" if is_admin else "状态：连不上，稍后再试"
            )
        yield event.plain_result("\n".join(lines))

    # ── LLM 工具 ────────────────────────────────────────────────────────────

    @filter.llm_tool()
    async def aemeath_tts(self, event: AstrMessageEvent, message: str = "",
                          emotion: str = "", strength: float = 0,
                          speed: float = 0):
        """用当前配置的 IndexTTS 音色把一段文字念成语音，直接发到当前对话里。

        什么时候用：
        - 对方要语音（「用语音说」「念出来」「发条语音」「读一下」）时一定要调，别只打字。
        - 对方没点名、但你觉得这句话用声音更合适时，也可以调；发不发语音由你判断。
        - 对方只想看文字，或这条内容不适合出声时，正常打字就好。

        这是「说」，不是「唱」也不是「提取」：
        - 换声唱歌（有音频/链接、想用你的声音唱）用 rvc_sing，先搜歌用 song_search。
        - 从 B站 / 抖音 作品里取音轨发文件用 link_audio；发表情图用 send_meme。
        本工具使用服务端配置的单一声色，不能换声；对方点名别的音色时就用当前音色，别假装换了。

        写 message 的规矩（写错就念错）：
        - 写成能直接读的纯文字：不要 emoji、markdown（星号、井号、反引号、列表符号）、网址、代码块。
        - 不要写括号里的动作、旁白、心理描写（（小声）（叹气）（笑）这类），也不要写「用××语气说」——
          它们会被当成台词念出来。要什么情绪，用 emotion 参数传。
        - 只有 [停顿0.5秒] 这一种方括号能用（0–10 秒）；除此之外任何方括号或【】都会让这次合成失败。
          标点本身已有停顿，不要连着再写。

        调用成功后语音条会立刻发出去：用一两句自然的话收尾就行，不要把念过的内容再打一遍。
        同一段文字不要重复调用；第一次合成可能要等几十秒，等结果就好，别以为失败了又调一次。
        成品超过约 58 秒（或量不出时长）时，插件不会切分，而是改发音频文件并附一句说明；
        这仍算发送成功，照常收尾即可，别因此重复调用。
        如果这次返回的是一段文字而不是语音，说明没发出去：用你自己的话带过，不要向对方解释服务、
        接口、参数或错误码，也不要说「语音服务不可用」。

        Args:
            message(string): **必须传**。要念的文字，**原文原样传**。
                对方一次发来超过 380 字（以插件配置的 `text_max_chars` 为准）时：
                **不要自己分段、不要切成多条分别调用、不要截断或只挑一段**，
                即使对方说「念完 / 全文 / 整段」也一样 —— 整段原样传进来，
                插件会立刻拒绝并回「太长了，没念：这段 X 字，超过上限 Y 字」，
                你就把这句转告对方、请对方分两段发，别再自己拆开念。
                380 字以内但成品超过约 58 秒时：插件会把整段音频作为文件发出（不会拆成多条
                语音条，也不会拒绝），仍是一次调用；不要因此自己分段、切条或重复调用。
                空着调用等于什么都没做。
            emotion(string): 可选，情绪六档之一：日常 / 活泼 / 压住情绪 / 哽咽 / 激烈 / 自信。
                留空 = 按文字内容自动判断；写其它词会被忽略。
            strength(number): 可选，情绪强度 15–100。留空按情绪取默认
                （激烈 75 / 哽咽 60 / 活泼 55 / 自信 45 / 日常 45 / 压住情绪 40）。
            speed(number): 可选，语速 0.8–1.5。留空按情绪取默认（活泼、激烈略快，哽咽、压住情绪略慢）。
        """
        if not self.cfg.enabled:
            return "语音功能当前是关闭状态。"
        # 同一轮里已经失败过一次就别再撞：工具循环可能重试，重试只会再占一次信号量。
        if event.get_extra("_index_tts_tool_failed"):
            return "语音服务暂时不可用，这条已经用文字回了。"
        # 被权限/冷却/排队拒绝过也别再撞；新事件重新判定（不混用失败标记）。
        if event.get_extra("_index_tts_tool_blocked"):
            return _TOOL_BLOCKED_TEXT
        if not self._explicit_allowed(event):
            logger.debug("[index_tts] 工具被权限拒绝")
            event.set_extra("_index_tts_tool_blocked", True)
            return _TOOL_EXPLICIT_DENIED_TEXT
        text = drop_broken_pause(clean(message).strip())
        if not text:
            return "没念成：message 是空的，把要念的文字放进 message 再调一次。"
        # 超长先判：它根本不合成，不该被上一条语音的冷却挡住，也不能静默截断。
        too_long = self._too_long_message(text)
        if too_long:
            return too_long
        # 显式入口共享限流：/说 与工具共用同一限流器与权限判断，防止绕过与刷屏。
        lease, reason, retry_after = self._acquire_explicit(event)
        if lease is None:
            logger.debug(f"[index_tts] 工具被限流拒绝（{reason}）")
            event.set_extra("_index_tts_tool_blocked", True)
            return _explicit_deny_text(reason, retry_after, tool=True)
        chosen = emotion if emotion in TONES else None
        level = None
        try:
            value = float(strength or 0)
            if 15 <= value <= 100:
                level = value
        except (TypeError, ValueError):
            level = None
        rate = None
        try:
            value = float(speed or 0)
            if value:
                rate = clamp_speed(value)
        except (TypeError, ValueError):
            rate = None
        ok = False
        error: TTSError | None = None
        payload = None
        try:
            _seconds, payload = await self._record_payload(
                text, chosen, allow_pause=self.cfg.pause_markers_enabled,
                strength=level, speed=rate, event=event)
            ok = True
        except TTSError as exc:
            error = exc
            event.set_extra("_index_tts_tool_failed", True)
        finally:
            # 先释放租约再回复；失败/取消自动退款（失败不占冷却）。
            self._release_explicit(lease, ok)
        if error is not None:
            # 用 warning 不用 error：服务没起是可预期的降级，不是插件 bug；
            # 打 error 会被日志告警规则当成故障。
            logger.warning(f"[index_tts] 工具合成失败：{error.kind} {error.detail}")
            # 群聊里不加消息（文字由模型接着回）；管理员私聊收一条摘要（限频）。
            await self._notify_admin_failure(error, event, "语音工具")
            # ⚠️ 不能 return None：框架会把 None 记成「工具没有返回值」，模型分不清
            # 「失败」和「已直接发送」。给一句明确、可恢复的短话，模型才知道这轮该怎么办。
            return error.text
        # 正常是 [Record]；成品超 58s/量不出时长时是 [Plain(说明), File]（框架按 File 分段发送）。
        return event.chain_result(payload)


__version__ = "0.7.8"
