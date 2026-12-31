# -*- coding: utf-8 -*-
"""本机端到端：真实 AstrBot 框架对象 + 真实 9883 服务（不需要 QQ、不需要 AstrBot 进程）。

前提：`projects/aemeath-tts/start-tts.ps1 start -Prewarm` 已就绪（/health 返回 ready）。

做法：用 AstrBot 自己的 AstrMessageEvent / MessageEventResult / Record / MessageType，
构造一个真实的私聊事件，然后分别走三个入口：
1. `on_decorating_result`（自动把回复换成语音，概率强制 1.0）；
2. `/说` 指令；
3. `aemeath_tts` LLM 工具。
每个入口都必须拿到 RIFF WAV、时长 > 0.5 秒、文件真实存在。

跑法：
    & projects\\astrbot\\.venv\\Scripts\\python.exe -X utf8 -B <plugin>\\tests\\e2e_local.py
服务没起会直接报 not_ready / connect_error 并以非零码退出。
"""
import asyncio
import shutil
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLUGIN = HERE.parent
TOKEN = Path.cwd() / "projects" / "aemeath-tts" / "token.txt"

sys.path.insert(0, str(PLUGIN.parent))
sys.path.insert(0, str(Path.cwd()))

from astrbot.core.message.components import Plain, Record  # noqa: E402
from astrbot.core.message.message_event_result import MessageEventResult  # noqa: E402
from astrbot.core.platform import AstrMessageEvent, AstrBotMessage, PlatformMetadata  # noqa: E402
from astrbot.core.platform.astrbot_message import MessageMember  # noqa: E402
from astrbot.core.platform.message_type import MessageType  # noqa: E402

import importlib  # noqa: E402

mod = importlib.import_module(f"{PLUGIN.name}.main")
OUT = Path.cwd() / "tmp" / "e2e-tts"

PASS = 0
FAIL = 0


def ok(cond, label):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {label}")
    else:
        FAIL += 1
        print(f"  FAIL {label}")


def eq(got, want, label):
    ok(got == want, f"{label}: got={got!r} want={want!r}")


def wav_info(path: Path):
    """用 wave 模块读，不按「data 在 44 字节处」硬解析。

    ffmpeg 处理过的产物（speed≠1.0 时服务端用 atempo 重采样）会在 `fmt ` 与 `data`
    之间插一个 `LIST` 块，硬解析会把时长读成 0.0（实测踩过）。
    """
    raw = path.read_bytes()
    if len(raw) < 44 or raw[:4] != b"RIFF":
        return {"riff": False, "bytes": len(raw), "seconds": 0.0}
    import wave
    try:
        with wave.open(str(path), "rb") as w:
            rate, channels, bits, n = w.getframerate(), w.getnchannels(), w.getsampwidth() * 8, w.getnframes()
    except (wave.Error, EOFError):
        return {"riff": False, "bytes": len(raw), "seconds": 0.0}
    return {"riff": True, "bytes": len(raw), "rate": rate, "channels": channels,
            "bits": bits, "seconds": round(n / rate, 2) if rate else 0.0}


def make_event(text: str) -> AstrMessageEvent:
    msg = AstrBotMessage()
    msg.type = MessageType.FRIEND_MESSAGE
    msg.self_id = "3000000000"
    msg.session_id = "1000001551"
    msg.message_id = "e2e-1"
    msg.sender = MessageMember(user_id="1000001551", nickname="本机自测")
    msg.message = [Plain(text)]
    msg.message_str = text
    msg.raw_message = None
    meta = PlatformMetadata(name="local-e2e", id="local_e2e", description="本地自测平台")
    event = AstrMessageEvent(message_str=text, message_obj=msg, platform_meta=meta,
                             session_id="1000001551")
    event.set_result(MessageEventResult().message(text))
    return event


def rec_file(rec: Record) -> Path:
    return Path(rec.path or rec.file)


def records_of(result) -> list[Record]:
    return [seg for seg in (result.chain if result else []) if isinstance(seg, Record)]


async def main() -> int:
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)
    mod.DATA_DIR = OUT  # 产物落到 tmp，不污染插件目录

    cfg = {
        "base_url": "http://127.0.0.1:9883",
        "token_file": str(TOKEN),
        "request_timeout": 180,
        "auto_tts_prob": 1.0,
        "auto_cooldown_seconds": 0,
        "auto_max_msg_len": 200,
        # v0.7.8：显式入口默认有 90 秒冷却与每会话 2 条上限；e2e 同一会话连续 /说 与工具调用，
        # 这里关闭冷却/排队限制（否则会被限流拒绝）。
        "explicit_cooldown_seconds": 0,
        "explicit_queue_limit": 0,
    }
    plugin = mod.IndexTTSPlugin(context=None, config=cfg)

    print("== 0. initialize（真服务探活）==")
    t0 = time.time()
    await plugin.initialize()
    print(f"  用时 {time.time() - t0:.1f}s，token 来源={plugin.cfg.token_source}")
    ok(bool(plugin.cfg.token()), "token 解析成功")
    ok(plugin.cfg.auto_tts_prob == 1.0, "概率 1.0 生效")
    ok(plugin.cfg.auto_cooldown_seconds == 0.0, "冷却 0 生效")

    print("== 1. 自动出声（on_decorating_result）==")
    event = make_event("今天的风好舒服，我想在海边多待一会儿。")
    before = event.get_result().chain
    ok(all(isinstance(seg, Plain) for seg in before), "初始链是纯文字")
    t0 = time.time()
    await plugin.on_decorating_result(event)
    used = time.time() - t0
    chain = event.get_result().chain
    recs = records_of(event.get_result())
    eq(len(recs), 1, "自动入口产出 1 条语音")
    ok(all(not isinstance(seg, Plain) for seg in chain), "文字已被语音替换（clear 生效）")
    ok(bool(event.get_extra("_index_tts_spoken")), "本轮已出声标记已置位")
    path = rec_file(recs[0])
    info = wav_info(path)
    ok(info["riff"], "自动产物是 RIFF WAV")
    ok(info["seconds"] > 0.5, f"自动产物时长 {info['seconds']}s > 0.5s")
    eq(info["rate"], 22050, "采样率 22050")
    print(f"  用时 {used:.1f}s，{path.name} {info['bytes']} 字节 {info['seconds']}s")

    print("== 1b. 同一轮再来一次：必须被第一道闸挡住 ==")
    chain_before = [type(seg).__name__ for seg in event.get_result().chain]
    await plugin.on_decorating_result(event)  # 此时链里不是 Plain，直接返回
    eq([type(seg).__name__ for seg in event.get_result().chain], chain_before, "第二次不改动结果")

    print("== 1c. 自动路径遇到停顿标记：剥掉标记照常出声（不能 400 掉）==")
    ev_pause = make_event("第一句。[停顿0.5秒]第二句。")
    await plugin.on_decorating_result(ev_pause)
    recs_auto = records_of(ev_pause.get_result())
    eq(len(recs_auto), 1, "带停顿标记的自动回复仍出声（strip_pause 生效）")
    info_auto = wav_info(rec_file(recs_auto[0]))
    ok(info_auto["riff"] and info_auto["seconds"] > 0.5,
       f"自动产物有效 {info_auto['seconds']}s（标记没被念出来也没报错）")

    print("== 2. /说 指令 ==")
    cmd_event = make_event("/说 你好呀，我是小鲸鱼，这条是本地端到端测试。")
    t0 = time.time()
    chunks = [c async for c in plugin.on_command(cmd_event)]
    used = time.time() - t0
    eq(len(chunks), 1, "指令返回 1 个结果")
    recs = records_of(chunks[0])
    eq(len(recs), 1, "指令产出 1 条语音")
    info = wav_info(rec_file(recs[0]))
    ok(info["riff"] and info["seconds"] > 0.5, f"指令产物有效 {info['seconds']}s")
    print(f"  用时 {used:.1f}s，{rec_file(recs[0]).name} {info['bytes']} 字节")

    print("== 2b. /说 空内容：要提示而不是合成 ==")
    empty_event = make_event("/说")
    chunks = [c async for c in plugin.on_command(empty_event)]
    text = chunks[0].chain[0].text if chunks and chunks[0].chain else ""
    ok("要说啥" in text, f"空内容给提示：{text}")

    print("== 2c. /语音状态 ==")
    status_event = make_event("/语音状态")
    chunks = [c async for c in plugin.status_command(status_event)]
    text = chunks[0].chain[0].text if chunks and chunks[0].chain else ""
    ok("9883" in text, "状态里有服务地址")
    ok("ready" in text or "state=" in text, f"状态里有服务状态：{text.splitlines()[-1] if text else ''}")

    print("== 2d. /说 停顿标记：真的切段（E2a）==")
    # 判据必须用「同一切段结构」：整段 vs 切段不可比（切段本身会让内容时长变化）
    zero_chunks = [c async for c in plugin.on_command(
        make_event("/说 第一句。[停顿0秒]第二句。"))]
    half_chunks = [c async for c in plugin.on_command(
        make_event("/说 第一句。[停顿0.5秒]第二句。"))]
    recs_z = records_of(zero_chunks[0])
    recs_p = records_of(half_chunks[0])
    eq(len(recs_z), 1, "0 秒停顿的 /说 产出 1 条语音")
    eq(len(recs_p), 1, "0.5 秒停顿的 /说 产出 1 条语音")
    d_zero = wav_info(rec_file(recs_z[0]))["seconds"]
    info_p = wav_info(rec_file(recs_p[0]))
    ok(info_p["riff"], "带停顿的 /说 返回 RIFF WAV")
    ok(abs((info_p["seconds"] - d_zero) - 0.5) <= 0.10,
       f"0.5 秒停顿增量 = 0.5s ± 0.10（{d_zero}s → {info_p['seconds']}s）")
    # 容差为什么是 0.10 而不是 0.06：服务端默认 trim_breath=true，会按「最后一个语音帧
    # +40ms」裁尾，两次裁掉的量不同（实测 0.177s 与 0.102s，差 0.075s）。关掉 trim 时
    # 增量精确为 0.500s。标记若被当台词念出来会多 0.86s，这个容差照样能抓到。

    print("== 3. aemeath_tts LLM 工具（指定情绪 活泼）==")
    tool_event = make_event("随便说点什么")
    t0 = time.time()
    result = await plugin.aemeath_tts(tool_event, message="太好了，我们成功啦！", emotion="活泼")
    used = time.time() - t0
    recs = records_of(result)
    eq(len(recs), 1, "工具产出 1 条语音")
    info = wav_info(rec_file(recs[0]))
    ok(info["riff"] and info["seconds"] > 0.5, f"工具产物有效 {info['seconds']}s")
    print(f"  用时 {used:.1f}s，{rec_file(recs[0]).name} {info['bytes']} 字节")

    print("== 3b. 工具显式 strength（默认档之外的手动强度）==")
    r_strong = await plugin.aemeath_tts(make_event("x"), message="这一句我要说得更用力一点。",
                                        emotion="激烈", strength=85)
    recs_strong = records_of(r_strong)
    eq(len(recs_strong), 1, "带 strength 的工具产出 1 条语音")
    ok(wav_info(rec_file(recs_strong[0]))["riff"], "strength=85 产物有效")

    print("== 3c. 工具语速：同一句 0.9 vs 1.1（服务端 atempo 真的生效）==")
    speed_msg = "这一句专门用来试语速，得长一点才看得出快慢的差别。"
    r_slow = await plugin.aemeath_tts(make_event("x"), message=speed_msg,
                                      emotion="日常", speed=0.9)
    r_fast = await plugin.aemeath_tts(make_event("x"), message=speed_msg,
                                      emotion="日常", speed=1.1)
    d_slow = wav_info(rec_file(records_of(r_slow)[0]))["seconds"]
    d_fast = wav_info(rec_file(records_of(r_fast)[0]))["seconds"]
    ratio = d_slow / d_fast if d_fast else 0
    ok(1.15 <= ratio <= 1.32,
       f"0.9/1.1 时长比≈1.22（慢 {d_slow}s / 快 {d_fast}s = {ratio:.2f}）")

    print("== 4. 工具门禁：关闭开关后返回关闭文案 ==")
    plugin.cfg.enabled = False
    blocked = await plugin.aemeath_tts(make_event("x"), message="不该出声")
    ok(blocked == "语音功能当前是关闭状态。", "开关关闭时工具不出声并返回关闭文案")
    plugin.cfg.enabled = True

    print("== 5. 失败路径：错误 token 必须抛 unauthorized ==")
    bad = mod.IndexTTSPlugin(context=None, config={**cfg, "token_file": ""})
    bad.cfg._token = "x" * 64
    try:
        await bad._record("你好")
        ok(False, "错误 token 应抛 TTSError")
    except mod.TTSError as exc:
        eq(exc.kind, "unauthorized", "错误 token 映射 unauthorized")
    await bad.client.close()

    await plugin.terminate()
    files = sorted(OUT.glob("tts_*.wav"))
    ok(len(files) >= 3, f"产物文件数 {len(files)} >= 3")
    print(f"\n产物目录：{OUT}")
    print(f"PASS {PASS} / FAIL {FAIL}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf8")
    raise SystemExit(asyncio.run(main()))
