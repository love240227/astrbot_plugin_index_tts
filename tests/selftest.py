# -*- coding: utf-8 -*-
"""插件离线自检：不需要 AstrBot 运行、不需要语音服务（假 HTTP 服务）。

覆盖：配置归一与夹紧、schema 与默认值一致、token 解析四条路径、文本清洗、
情绪判定、三道闸、错误文案、朗读规范注入（E1：文案/判重/开关/优先级）、
HTTP 契约（含超时/非 JSON/状态码）、自动朗读下限/屏蔽词（O-TTS-01）、
失败摘要的私聊目标与限频（O-TTS-02）、main.py 导入。
断言数下限 240，低于就是有覆盖被删掉了。
"""
import asyncio
import importlib
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLUGIN = HERE.parent
sys.path.insert(0, str(PLUGIN))

from core import config as C  # noqa: E402
from core import backoff as BK  # noqa: E402
from core import text as T  # noqa: E402
from core import emotion as E  # noqa: E402
from core import gate as G  # noqa: E402
from core import errors as ER  # noqa: E402
from core import breaker as BR  # noqa: E402
from core import client as CL  # noqa: E402
from core import judge as J  # noqa: E402
from core import prompt as P  # noqa: E402
from core.client import TTSClient  # noqa: E402

PASS = 0
FAIL = 0
MIN_PASS = 240
_MAIN_MODULE = None


def ok(cond, label):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print(f"FAIL: {label}")


def eq(got, want, label):
    ok(got == want, f"{label}: got={got!r} want={want!r}")


# ---------------------------------------------------------------- 配置

def test_config():
    cfg = C.Config({})
    eq(cfg.base_url, "http://127.0.0.1:9883", "默认地址")
    eq(cfg.auto_tts_prob, 0.2, "默认概率")
    eq(cfg.auto_cooldown_seconds, 60.0, "默认冷却")
    eq(cfg.emotion_default, "日常", "默认情绪")
    eq(cfg.emotion_strength, 45.0, "默认强度")
    eq(cfg.text_max_chars, 380, "默认长度")
    eq(cfg.auto_max_msg_len, 120, "默认消息上限")
    eq(cfg.request_timeout, 240.0, "默认超时")
    ok(cfg.enabled is True, "默认开关")
    ok(cfg.auto_enabled is True, "默认自动")
    ok(cfg.emotion_enabled is True, "默认情绪开关")
    eq(cfg.token_file, "", "默认 token_file")
    ok(cfg.auto_filter_enabled is True, "默认自动朗读筛选开")
    eq(cfg.auto_min_chars, 5, "默认自动朗读下限 5 字")
    eq(cfg.blocked_words, (), "屏蔽词默认空（不预置）")
    ok(C.Config({"auto_filter_enabled": "off"}).auto_filter_enabled is False, "筛选总开关吃字符串")
    eq(C.Config({"auto_min_chars": 0}).auto_min_chars, 0, "下限 0 = 关闭")
    eq(C.Config({"auto_min_chars": 999}).auto_min_chars, 200, "下限上夹紧")
    eq(C.Config({"auto_min_chars": -3}).auto_min_chars, 0, "下限下夹紧")
    eq(C.Config({"blocked_words": ["广告", " 广告 ", "", "SPAM", "spam"]}).blocked_words,
       ("广告", "SPAM"), "屏蔽词去空去重（忽略大小写）")
    eq(C.Config({"blocked_words": "广告，刷屏\n广告"}).blocked_words, ("广告", "刷屏"),
       "屏蔽词也认逗号/换行分隔的字符串")
    eq(C.Config({"blocked_words": None}).blocked_words, (), "屏蔽词 None 视为空")

    cfg2 = C.Config({"auto_tts_prob": 2, "emotion_strength": 5, "emotion_default": "生气",
                     "text_max_chars": "99999", "base_url": "http://x:1/",
                     "request_timeout": 1, "auto_cooldown_seconds": 99999,
                     "auto_max_msg_len": 0, "enabled": 0, "auto_enabled": "no"})
    eq(cfg2.auto_tts_prob, 1.0, "概率上夹紧")
    eq(C.Config({"auto_tts_prob": -1}).auto_tts_prob, 0.0, "概率下夹紧")
    eq(cfg2.emotion_strength, 15.0, "强度下夹紧")
    eq(C.Config({"emotion_strength": 999}).emotion_strength, 100.0, "强度上夹紧")
    eq(cfg2.emotion_default, "日常", "非法情绪回落")
    eq(cfg2.text_max_chars, 5000, "长度上夹紧")
    eq(cfg2.base_url, "http://x:1", "去掉尾斜杠")
    eq(cfg2.request_timeout, 5.0, "超时下夹紧")
    eq(cfg2.auto_cooldown_seconds, 3600.0, "冷却上夹紧")
    eq(cfg2.auto_max_msg_len, 1, "消息上限下夹紧")
    eq(cfg2.enabled, False, "enabled 数字转布尔")
    ok(C.Config({}).voice_style_enabled is True, "默认注入朗读规范")
    eq(C.Config({}).voice_style_text, "", "默认规范文案为空（用内置）")
    ok(C.Config({"voice_style_enabled": "off"}).voice_style_enabled is False, "朗读规范开关吃字符串")
    eq(C.Config({"voice_style_text": "  只回一个字。 "}).voice_style_text,
       "只回一个字。", "规范文案去首尾空白")
    ok(C.Config({}).pause_markers_enabled is True, "默认允许停顿标记")
    ok(C.Config({"pause_markers_enabled": "off"}).pause_markers_enabled is False,
       "停顿开关吃字符串")
    ok(C.Config({}).emotion_judge_enabled is True, "默认用 LLM 判情绪")
    eq(C.Config({}).emotion_judge_timeout, 8.0, "默认判断超时")
    eq(C.Config({"emotion_judge_timeout": 999}).emotion_judge_timeout, 60.0, "判断超时上夹紧")
    eq(C.Config({"emotion_judge_timeout": 0}).emotion_judge_timeout, 1.0, "判断超时下夹紧")
    eq(C.Config({}).emotion_judge_provider_id, "", "默认用当前会话模型")
    eq(cfg2.auto_enabled, False, "auto_enabled 字符串转布尔")
    eq(C.Config({"auto_tts_prob": "abc"}).auto_tts_prob, 0.2, "非数字回落默认")
    eq(C.Config({"unknown_key": 1}).auto_tts_prob, 0.2, "未知键被忽略")
    eq(C.Config({"enabled": False}).enabled, False, "关闭开关")

    # schema 与 DEFAULTS 必须一一对应
    schema = json.loads((PLUGIN / "_conf_schema.json").read_text(encoding="utf-8-sig"))
    eq(set(schema), set(C.DEFAULTS), "schema 键集合与默认值一致")
    ok("command_name" not in schema, "schema 无失效的 command_name")
    for key, value in C.DEFAULTS.items():
        eq(schema[key]["default"], value, f"schema 默认值 {key}")
    for key in ("enabled", "base_url", "token_file", "request_timeout", "auto_enabled",
                "auto_tts_prob", "auto_max_msg_len", "auto_cooldown_seconds",
                "emotion_enabled", "emotion_default", "emotion_strength", "text_max_chars",
                "voice_style_enabled", "voice_style_text", "pause_markers_enabled",
                "emotion_judge_enabled", "emotion_judge_timeout", "emotion_judge_provider_id"):
        ok(key in schema and schema[key].get("description"), f"schema 有说明 {key}")
    # AstrBot 的 AstrBotConfig 只认这些 type；写 "number" 会让插件加载直接失败
    allowed = {"int", "float", "bool", "string", "text", "list", "file", "object",
               "template_list", "dict"}
    for key, node in schema.items():
        ok(node.get("type") in allowed, f"schema 类型受支持 {key}={node.get('type')}")
    ok(schema["text_max_chars"]["type"] == "int", "字数上限是 int")
    ok(schema["auto_tts_prob"]["type"] == "float", "概率是 float")
    ok(schema["enabled"]["type"] == "bool", "开关是 bool")
    # T-TTS-03：面板描述必须与代码/README 一致，写「五条」会让人以为内置规范少一条
    desc = schema["voice_style_text"]["description"]
    ok("六条" in desc, "schema 朗读规范描述是六条")
    ok("五条" not in desc, "schema 不再写五条")
    ok("截断" not in schema["text_max_chars"]["description"].replace("不再静默截断", ""),
       "schema 不再承诺静默截断")


def test_token():
    tmp = Path.cwd() / "tmp" / "_index_tts_selftest"
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    try:
        _token_cases(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _token_cases(tmp):
    good = tmp / "token.txt"
    good.write_text("  abc123  \n", encoding="utf-8")
    empty = tmp / "empty.txt"
    empty.write_text("   \n", encoding="utf-8")

    value, source = C.Config({"token_file": str(good)}).resolve_token()
    eq(value, "abc123", "token_file 去空白")
    eq(source, str(good), "token 来源是文件路径")

    value, source = C.Config({"token_file": str(tmp / "nope.txt")}).resolve_token()
    eq(value, "", "token_file 不存在返回空")
    ok("读不到" in source, "不存在时说明原因")

    value, source = C.Config({"token_file": str(empty)}).resolve_token()
    eq(value, "", "空文件返回空")
    ok("空文件" in source, "空文件时说明原因")

    old_env = os.environ.get("AEMEATH_TOKEN")
    os.environ["AEMEATH_TOKEN"] = " from-env "
    try:
        value, source = C.Config({}).resolve_token()
        eq(value, "from-env", "读环境变量")
        eq(source, "环境变量 AEMEATH_TOKEN", "环境变量来源")
    finally:
        if old_env is None:
            os.environ.pop("AEMEATH_TOKEN", None)
        else:
            os.environ["AEMEATH_TOKEN"] = old_env

    # 文件优先于环境变量
    os.environ["AEMEATH_TOKEN"] = "env-token"
    try:
        value, _ = C.Config({"token_file": str(good)}).resolve_token()
        eq(value, "abc123", "token_file 优先于环境变量")
    finally:
        os.environ.pop("AEMEATH_TOKEN", None)

    # 工作目录自动探测
    cwd = Path.cwd()
    probe = tmp / "bot"
    (probe / "data" / "aemeath-tts").mkdir(parents=True)
    (probe / "data" / "aemeath-tts" / "token.txt").write_text("cwd-token", encoding="utf-8")
    sibling = tmp / "aemeath-tts"
    sibling.mkdir()
    (sibling / "token.txt").write_text("sibling-token", encoding="utf-8")
    os.chdir(probe)
    try:
        value, source = C.Config({}).resolve_token()
        eq(value, "cwd-token", "自动探测 data/aemeath-tts/token.txt")
        ok(source.endswith("token.txt"), "探测来源是路径")
    finally:
        os.chdir(cwd)

    (probe / "data" / "aemeath-tts" / "token.txt").unlink()
    os.chdir(probe)
    try:
        value, _ = C.Config({}).resolve_token()
        eq(value, "sibling-token", "data 位置没了回落到 ../aemeath-tts/token.txt")
    finally:
        os.chdir(cwd)

    (sibling / "token.txt").unlink()
    os.chdir(probe)
    try:
        value, _ = C.Config({}).resolve_token()
        eq(value, "", "两处都没有就找不到")
    finally:
        os.chdir(cwd)

    none_dir = tmp / "empty-home"
    none_dir.mkdir()
    os.chdir(none_dir)
    try:
        value, source = C.Config({}).resolve_token()
        eq(value, "", "找不到 token 返回空")
        ok("未找到" in source, "找不到时说明原因")
    finally:
        os.chdir(cwd)

    # token() 结果缓存
    cfg = C.Config({"token_file": str(good)})
    eq(cfg.token(), "abc123", "token() 读取")
    good.unlink()
    eq(cfg.token(), "abc123", "token() 命中缓存")
    ok(cfg.token_source.endswith("token.txt"), "token_source 记录来源")


# ---------------------------------------------------------------- 文本与情绪

def test_text():
    eq(T.clean("你好😊【活泼】"), "你好", "去 emoji 与【】")
    eq(T.clean("`code` 正常"), "正常", "去行内代码")
    eq(T.clean("```py\nprint(1)\n```\n正文"), "正文", "去代码块")
    eq(T.clean("~~~\ncode\n~~~\n尾巴"), "尾巴", "去波浪线代码块")
    eq(T.clean("看 [链接](https://a.b) 和 https://c.d/e"), "看 链接 和", "去链接与 URL")
    eq(T.clean("![图](https://a.b/i.png)真话"), "真话", "去图片")
    eq(T.clean("  a \n\n b  "), "a\nb", "压缩空白与空行")
    eq(T.clean("a\t\tb"), "a b", "压缩制表符")
    eq(T.clean("a\x07b"), "ab", "去控制字符")
    eq(T.clean(""), "", "空串")
    eq(T.clean(None), "", "None 转空串")
    eq(T.clean("第一行\n第二行"), "第一行\n第二行", "保留单换行")
    eq(T.clean("【停顿1秒】你好"), "你好", "去【】标记")
    eq(T.clean("正常句子。"), "正常句子。", "正常句子不动")
    # E2a：方括号 [停顿x秒] 必须原样保留（服务端靠它切段），只有【】才是标签
    eq(T.clean("你好[停顿0.5秒]再见"), "你好[停顿0.5秒]再见", "方括号停顿不被清洗")
    eq(T.drop_broken_pause("你好[停顿0.5秒]再见"), "你好[停顿0.5秒]再见", "成对标记不动")
    eq(T.drop_broken_pause("你好[停顿0."), "你好", "截断留下的半个标记被删")
    eq(T.drop_broken_pause("a[b]c[d"), "a[b]c", "只删最后一个未闭合")
    eq(T.drop_broken_pause("没有方括号"), "没有方括号", "无标记不动")
    eq(T.drop_broken_pause(""), "", "空串")
    eq(T.strip_pause("第一句。[停顿0.5秒]第二句。"), "第一句。第二句。", "自动路径剥掉停顿")
    eq(T.strip_pause("一[停顿300毫秒]二"), "一二", "毫秒写法也剥")
    eq(T.strip_pause("没有标记"), "没有标记", "无标记原样")
    eq(T.strip_pause("半个[停顿0."), "半个[停顿0.", "半个标记不动（交给 drop_broken_pause）")

    # D：自动路径必须一个方括号都不剩，否则服务端 400 → 整条静默降级成文字（实测）
    eq(T.strip_brackets("她说[笑]这样啊。"), "她说这样啊。", "剥掉 [笑]")
    eq(T.strip_brackets("[音乐]来了。"), "来了。", "剥掉行首 [音乐]")
    eq(T.strip_brackets("【这是一段超过十二个字的旁白内容】正文"), "正文",
       "超长【】也剥（clean 只管 ≤12 字）")
    eq(T.strip_brackets("你好[停顿0.5秒]再见"), "你好再见", "停顿标记同样剥掉")
    eq(T.strip_brackets("半截[停顿"), "半截", "半截标记连着括号一起删")
    eq(T.strip_brackets("没有括号"), "没有括号", "无括号原样")
    eq(T.strip_brackets(""), "", "空串")
    eq(T.strip_brackets(None), "", "None 转空串")
    ok("[" not in T.strip_brackets("a[1]b[2]c") and "]" not in T.strip_brackets("a[1]b[2]c"),
       "残留单个括号也删干净")
    eq(T.strip_brackets("a [笑] b"), "a b", "删完不留双空格")

    long = "第一句。第二句。" * 200
    out = T.truncate(long, 20)
    ok(len(out) <= 20, "截断不超限")
    ok(out.endswith("。"), "截断落在句末")
    eq(T.truncate("短句", 20), "短句", "不超限原样返回")
    eq(T.truncate("没有句号的超长句子啊啊啊", 5), "没有句号的", "无句末标点时硬切")
    eq(T.truncate("好。", 1), "好", "limit=1 不越界")
    eq(T.truncate("", 5), "", "空串截断")

    # O-TTS-01：自动朗读下限按**字符数**（不是字节），命中屏蔽词也不念。
    # 工具/指令路径不调用这个函数，因此不受 5 字下限与屏蔽词影响。
    eq(T.auto_skip_reason("嗯", min_chars=5), "too_short", "「嗯」低于 5 字不念")
    eq(T.auto_skip_reason("好", min_chars=5), "too_short", "「好」低于 5 字不念")
    eq(len("嗯".encode("utf-8")), 3, "「嗯」是 3 字节（证明按字符数不是字节）")
    eq(T.auto_skip_reason("好的我知道了", min_chars=5), "", "6 个字符照念")
    eq(T.auto_skip_reason("字字字字字", min_chars=5), "", "恰好 5 字照念")
    eq(T.auto_skip_reason("字字字字", min_chars=5), "too_short", "4 字不念")
    eq(T.auto_skip_reason("嗯", min_chars=0), "", "下限 0 关闭")
    eq(T.auto_skip_reason("嗯", min_chars=5, enabled=False), "", "总开关关掉后不再判下限")
    eq(T.auto_skip_reason("这是广告内容", min_chars=1, blocked_words=["广告"]), "blocked",
       "命中屏蔽词不念")
    eq(T.auto_skip_reason("buy SPAM now", min_chars=1, blocked_words=["spam"]), "blocked",
       "屏蔽词忽略大小写")
    eq(T.auto_skip_reason("这是广告内容", min_chars=1, blocked_words=[]), "",
       "屏蔽词为空不误伤")
    eq(T.auto_skip_reason("这是广告内容", min_chars=1, blocked_words=["广告"], enabled=False), "",
       "总开关关掉后屏蔽词也不生效")


def test_emotion():
    eq(E.detect("我生气了")[0], "激烈", "激烈")
    eq(E.detect("好难过，想哭")[0], "哽咽", "哽咽")
    eq(E.detect("太好了，开心")[0], "活泼", "活泼")
    eq(E.detect("交给我吧")[0], "自信", "自信")
    eq(E.detect("算了，没事")[0], "压住情绪", "压住情绪")
    eq(E.detect("今天吃了面")[0], "日常", "兜底日常")
    eq(E.detect("今天吃了面", "活泼", 50), ("活泼", 50.0), "自定义兜底")
    eq(E.detect("今天吃了面", "生气", 50), ("日常", 45.0), "非法兜底回落")
    eq(E.detect(None)[0], "日常", "None 输入")
    for emotion, level, keys in E.RULES:
        ok(level > 0, f"规则强度为正 {emotion}")
        eq(E.detect(f"前缀{keys[0]}后缀")[0], emotion, f"规则命中 {emotion}")
        eq(E.detect(f"前缀{keys[0]}后缀")[1], float(level), f"规则强度 {emotion}")
    ok(E.detect("我生气了") is not None, "命中返回元组")
    eq(len(E.detect("随便")), 2, "返回二元组")
    for name in C.EMOTIONS:
        eq(E.detect("无关键词", name, 60), (name, 60.0), f"六档兜底 {name}")

    # 每档默认强度：LLM 只点名情绪时必须按档给，否则「激烈」和「日常」一样平（最伤真人感）
    eq(set(E.DEFAULT_STRENGTH), set(E.TONES), "默认强度表覆盖六档")
    eq(E.default_strength("激烈"), 75.0, "激烈默认 75")
    eq(E.default_strength("哽咽"), 60.0, "哽咽默认 60")
    eq(E.default_strength("活泼"), 55.0, "活泼默认 55")
    eq(E.default_strength("压住情绪"), 40.0, "压住情绪默认 40")
    eq(E.default_strength("日常"), 45.0, "日常默认 45")
    eq(E.default_strength("不存在", 50), 50.0, "未知情绪回落配置值")

    # 每档默认语速：服务端 speed 0.8–1.5，实测线性（1.0→4.644s / 0.9→5.146s / 1.15→4.040s）
    eq(set(E.DEFAULT_SPEED), set(E.TONES), "默认语速表覆盖六档")
    eq(E.default_speed("日常"), 1.0, "日常语速 1.0")
    ok(E.default_speed("激烈") > 1.0, "激烈快于基准")
    ok(E.default_speed("活泼") > 1.0, "活泼快于基准")
    ok(E.default_speed("哽咽") < 1.0, "哽咽慢于基准")
    ok(E.default_speed("压住情绪") < 1.0, "压住情绪慢于基准")
    eq(E.default_speed("不存在"), 1.0, "未知情绪回落 1.0")
    for name in E.TONES:
        ok(E.SPEED_MIN <= E.DEFAULT_SPEED[name] <= E.SPEED_MAX, f"默认语速在服务端区间 {name}")
    eq(E.clamp_speed(1.2), 1.2, "合法语速原样")
    eq(E.clamp_speed(9), E.SPEED_MAX, "超上限夹紧")
    eq(E.clamp_speed(0.1), E.SPEED_MIN, "超下限夹紧")
    eq(E.clamp_speed("坏值"), 1.0, "非法值回落 1.0")
    eq(E.clamp_speed("1.05"), 1.05, "字符串数字可用")


def test_gate():
    ok(not G.decide(True, 0, True), "本轮已出声")
    ok(not G.decide(True, 10, True), "已出声且冷却")
    ok(not G.decide(False, 10, True), "冷却中")
    ok(G.decide(False, 0, True), "通过")
    ok(not G.decide(False, 0, False), "没掷中")
    ok(not G.decide(True, 0, False), "已出声且没掷中")
    ok(G.decide(False, -1, True), "负冷却视为已过（仅记录行为）")


def test_errors():
    eq(ER.TTSError("not_ready").text, "语音模型在重新加载（空闲后会卸载），稍等一下再试。", "错误文案")
    eq(ER.TTSError("weird-kind").text, "语音服务出错。", "未知错误码兜底")
    eq(ER.TTSError("weird-kind", "raw").detail, "raw", "保留 detail")
    eq(str(ER.TTSError("busy")), "语音队列忙，稍后再试。", "str 用中文文案")
    for kind, text in ER.MESSAGES.items():
        ok(bool(text), f"文案非空 {kind}")
        eq(ER.TTSError(kind).text, text, f"文案一致 {kind}")
    ok("unavailable" in ER.MESSAGES, "有 unavailable 文案（熔断用）")


# ---------------------------------------------------------------- 熔断

def test_breaker():
    t = [0.0]
    br = BR.Breaker(threshold=3, open_seconds=60, max_open_seconds=600,
                    clock=lambda: t[0])
    eq(br.state(), "closed", "熔断初始 closed")
    ok(br.allow(), "初始放行")
    eq(br.failures, 0, "初始失败计数 0")

    # 配置/参数类失败不计数：用户填错一次不该把功能锁死
    ok(not br.record_failure("unauthorized"), "鉴权失败不触发熔断")
    ok(not br.record_failure("bad_emotion"), "参数错误不触发熔断")
    eq(br.failures, 0, "非连接类失败不计数")
    eq(br.state(), "closed", "非连接类失败后仍 closed")

    ok(not br.record_failure("connect_error"), "第 1 次连接失败不熔断")
    ok(not br.record_failure("timeout"), "第 2 次连接失败不熔断")
    eq(br.failures, 2, "两次失败都计数")
    ok(br.record_failure("connect_error"), "第 3 次失败触发熔断")
    eq(br.state(), "open", "熔断中")
    ok(not br.allow(), "熔断期间不放行")
    eq(br.remaining(), 60.0, "首次熔断 60s")

    # 冷却期间重复记失败不延长（否则后台重试能把冷却拉到无限长）
    cooldown_before = br.cooldown
    ok(not br.record_failure("connect_error"), "熔断期间再失败不算触发")
    eq(br.cooldown, cooldown_before, "熔断期间失败不让冷却翻倍")
    eq(br.remaining(), 60.0, "熔断期间失败不延长本次冷却")

    t[0] = 61.0
    eq(br.state(), "half_open", "冷却到期进入半开")
    ok(br.allow(), "半开允许一次探测")
    ok(br.record_failure("connect_error"), "半开探测失败重新熔断")
    eq(br.state(), "open", "半开失败后 open")
    eq(br.remaining(), 120.0, "第二次熔断时长翻倍到 120s")

    t[0] = 61.0 + 121.0
    eq(br.state(), "half_open", "第二次冷却到期")
    br.record_success()
    eq(br.state(), "closed", "成功后恢复 closed")
    ok(br.allow(), "恢复后放行")
    eq(br.cooldown, 60.0, "冷却时长复位")
    eq(br.failures, 0, "成功后失败计数清零")

    # 阈值 1：立即熔断；冷却封顶
    t2 = [0.0]
    br2 = BR.Breaker(threshold=1, open_seconds=10, max_open_seconds=25, clock=lambda: t2[0])
    ok(br2.record_failure("connect_error"), "阈值 1 立即熔断")
    eq(br2.state(), "open", "阈值 1 状态 open")
    eq(br2.remaining(), 10.0, "首次熔断 10s")
    t2[0] = 11.0
    ok(br2.record_failure("connect_error"), "半开再失败")
    eq(br2.remaining(), 20.0, "熔断时长翻倍到 20s")
    t2[0] = 11.0 + 21.0
    ok(br2.record_failure("connect_error"), "再次半开失败")
    eq(br2.remaining(), 25.0, "熔断时长封顶 25s（不超过 max_open_seconds）")


# ---------------------------------------------------------------- 客户端

class FakeHandler(BaseHTTPRequestHandler):
    last_payload = None  # 最近一次 /tts 的请求体，供断言

    def log_message(self, *a):
        pass

    def _send(self, code, body=b"", ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (ConnectionError, OSError):
            pass  # 超时用例里客户端会主动断开，属预期，别把 traceback 当失败

    def do_GET(self):
        if self.path == "/health":
            return self._send(200, json.dumps({"ok": True, "state": "ready"}).encode())
        self._send(404, b"{}")

    def do_POST(self):
        size = int(self.headers.get("Content-Length") or 0)
        data = json.loads(self.rfile.read(size) or b"{}")
        if self.path == "/tts":
            FakeHandler.last_payload = data
        if self.headers.get("X-Aemeath-Token") != "tok":
            return self._send(401, json.dumps({"kind": "unauthorized"}).encode())
        if self.path == "/prewarm":
            return self._send(200, json.dumps({"ok": True, "state": "ready"}).encode())
        text = data.get("text", "")
        if text == "empty":
            return self._send(400, json.dumps({"kind": "empty_text"}).encode())
        if text == "busy":
            return self._send(429, json.dumps({"kind": "busy"}).encode())
        if text == "notready":
            return self._send(503, json.dumps({"kind": "not_ready"}).encode())
        if text == "forbidden":
            return self._send(403, json.dumps({"kind": "forbidden_client"}).encode())
        if text == "crazyname":
            return self._send(500, json.dumps({"kind": "totally_unknown"}).encode())
        if text == "html":
            return self._send(500, b"<html>boom</html>", "text/html")
        if text == "detail":
            return self._send(400, json.dumps({"kind": "too_long",
                                               "detail": "1200 上限"}).encode())
        if text == "notwav":
            return self._send(200, b"NOPE", "audio/wav")
        if text == "slow":
            time.sleep(1.0)
            return self._send(200, b"RIFF....WAVE", "audio/wav")
        self._send(200, b"RIFF....WAVE", "audio/wav")


def _serve(handler):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def test_client():
    httpd = _serve(FakeHandler)
    port = httpd.server_address[1]
    cfg = C.Config({"base_url": f"http://127.0.0.1:{port}"})
    cfg.token = lambda: "tok"  # type: ignore

    async def run():
        client = TTSClient(cfg)
        try:
            ok(client._get().trust_env is False,
               "HTTP 客户端不走系统代理（否则本机/局域网请求会被代理接走）")
            h = await client.health()
            eq(h.get("ok"), True, "health")
            eq(h.get("state"), "ready", "health 字段")
            eq(h.get("ready"), True, "health 归一出 ready=true")
            warmed = await client.prewarm()
            eq(warmed.get("ready"), True, "prewarm 已就绪也带 ready=true")
            raw = await client.synth("你好")
            eq(raw[:4], b"RIFF", "合成返回 WAV")
            ok("allow_pause_markers" not in (FakeHandler.last_payload or {}),
               "默认请求不带停顿开关")
            # 语速是服务端现成能力（atempo），默认档也要显式下发；句间静音只在指定时才发
            eq((FakeHandler.last_payload or {}).get("speed"), 1.0, "默认语速 1.0 也下发")
            ok("interval_silence_ms" not in (FakeHandler.last_payload or {}),
               "不传时不发句间静音")
            await client.synth("你好", speed=1.1, interval_silence_ms=120)
            eq((FakeHandler.last_payload or {}).get("speed"), 1.1, "语速已下发")
            eq((FakeHandler.last_payload or {}).get("interval_silence_ms"), 120,
               "句间静音已下发")
            await client.synth("你好[停顿0.5秒]再见", allow_pause=True)
            eq((FakeHandler.last_payload or {}).get("allow_pause_markers"), True,
               "开启后请求带停顿开关")
            await client.synth("你好")
            ok("allow_pause_markers" not in (FakeHandler.last_payload or {}),
               "关掉时请求里不带该键（不是 false）")
            cases = [("empty", "empty_text"), ("busy", "busy"), ("notready", "not_ready"),
                     ("forbidden", "forbidden_client"), ("crazyname", "synthesis_failed"),
                     ("html", "synthesis_failed"), ("notwav", "synthesis_failed")]
            for text, kind in cases:
                try:
                    await client.synth(text)
                    ok(False, f"{kind} 应该抛错")
                except ER.TTSError as exc:
                    eq(exc.kind, kind, f"{kind} 映射")
            try:
                await client.synth("detail")
            except ER.TTSError as exc:
                ok("1200" in exc.detail, "保留服务端 detail")
            h2 = await client.prewarm()
            eq(h2.get("state"), "ready", "prewarm 已就绪直接返回")
        finally:
            await client.close()
            cfg.request_timeout = 240.0

        cfg.request_timeout = 0.2
        httpd2 = _serve(FakeHandler)
        cfg.base_url = f"http://127.0.0.1:{httpd2.server_address[1]}"
        try:
            await TTSClient(cfg).synth("slow")
            ok(False, "第二个超时应该抛错")
        except ER.TTSError as exc:
            eq(exc.kind, "timeout", "超时映射（独立客户端）")
        finally:
            httpd2.shutdown()
            cfg.request_timeout = 240.0

    asyncio.run(run())
    httpd.shutdown()

    # 缺 token 必须先报 unauthorized，而不是去打网络
    cfg3 = C.Config({"base_url": "http://127.0.0.1:9"})
    cfg3.token = lambda: ""  # type: ignore

    async def run3():
        client = TTSClient(cfg3)
        try:
            try:
                await client.synth("你好")
                ok(False, "空 token 应抛错")
            except ER.TTSError as exc:
                eq(exc.kind, "unauthorized", "空 token 映射")
        finally:
            await client.close()

    asyncio.run(run3())

    cfg2 = C.Config({"base_url": "http://127.0.0.1:9"})
    cfg2.token = lambda: "tok"  # type: ignore

    async def run2():
        client = TTSClient(cfg2)
        try:
            try:
                await client.synth("你好")
                ok(False, "连不上应抛错")
            except ER.TTSError as exc:
                eq(exc.kind, "connect_error", "连接失败映射")
            try:
                await client.health()
                ok(False, "health 连不上应抛错")
            except ER.TTSError as exc:
                eq(exc.kind, "connect_error", "health 连接失败")
        finally:
            await client.close()

    asyncio.run(run2())


def test_health_ready():
    """T-TTS-04：TCP 通但模型还在 loading 时必须算未就绪（ready=false）。"""
    class LoadingHandler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            body = json.dumps({"ok": True, "state": "loading"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    httpd = _serve(LoadingHandler)
    cfg = C.Config({"base_url": f"http://127.0.0.1:{httpd.server_address[1]}"})
    cfg.token = lambda: "tok"  # type: ignore

    async def run():
        client = TTSClient(cfg)
        try:
            h = await client.health()
            eq(h.get("state"), "loading", "loading 状态原样返回")
            eq(h.get("ready"), False, "loading 时 ready=false（不能只看 TCP 通）")
        finally:
            await client.close()

    asyncio.run(run())
    httpd.shutdown()


def test_length_budget():
    """按实测 RTF 的合成预算：超预算当场拒，别让插件等满超时（服务那时还在算）。"""
    def refused(text, timeout):
        try:
            CL.check_length(text, timeout)
            return ""
        except ER.TTSError as exc:
            return exc.kind

    eq(refused("字" * 100, 240), "", "短文本放行")
    eq(refused("字" * 1200, 240), "too_long_estimate", "1200 字/240s 被预算拒")
    eq(refused("字" * 900, 600), "", "调大超时后放行（900 字约 468s < 510s 预算）")
    eq(refused("字" * 8, 5), "", "短文本不被 5s 下限误杀")
    eq(refused("字" * 300, 60), "too_long_estimate", "300 字/60s 被拒（约 156s）")


# ---------------------------------------------------------------- 预热轮询

class WarmingHandler(BaseHTTPRequestHandler):
    """模拟「空闲卸载后预热」：/prewarm 回 202，/health 前两次 loading，之后 ready。"""
    polls = 0

    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        WarmingHandler.polls += 1
        state = "ready" if WarmingHandler.polls > 2 else "loading"
        self._send(200, {"ok": state == "ready", "state": state})

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self._send(202, {"ok": True, "state": "loading"})


def test_prewarm_polling():
    httpd = _serve(WarmingHandler)
    cfg = C.Config({"base_url": f"http://127.0.0.1:{httpd.server_address[1]}"})
    cfg.token = lambda: "tok"  # type: ignore
    old = CL.PREWARM_POLL_SECONDS
    CL.PREWARM_POLL_SECONDS = 0.01
    try:
        async def run():
            client = TTSClient(cfg)
            try:
                h = await client.prewarm()
                eq(h.get("state"), "ready", "轮询到 ready")
                ok(WarmingHandler.polls >= 3, "确实轮询了 /health")
            finally:
                await client.close()

        WarmingHandler.polls = 0
        asyncio.run(run())

        async def run2():
            client = TTSClient(cfg)
            try:
                try:
                    await client.prewarm(wait=0.05)
                    ok(False, "预热等不到 ready 应抛错")
                except ER.TTSError as exc:
                    eq(exc.kind, "not_ready", "预热超时映射")
            finally:
                await client.close()

        WarmingHandler.polls = -10000  # 永远 loading
        asyncio.run(run2())
    finally:
        CL.PREWARM_POLL_SECONDS = old
        httpd.shutdown()


# ---------------------------------------------------------------- 朗读规范（E1）

def test_voice_style():
    ok(P.HEADING.startswith("#"), "判重标记是标题行")
    eq(P.build(), P.DEFAULT_VOICE_STYLE.format(max_len=120), "留空用内置默认（默认上限 120）")
    eq(P.build("   "), P.DEFAULT_VOICE_STYLE.format(max_len=120), "只有空白也用内置默认")
    eq(P.build("只回一个字。"), "只回一个字。", "自定义文案覆盖内置")
    eq(P.build(max_len=200), P.DEFAULT_VOICE_STYLE.format(max_len=200), "上限可传")
    eq(P.build(max_len="坏值"), P.DEFAULT_VOICE_STYLE.format(max_len=120), "坏上限回落 120")

    text = P.build()
    for phrase, label in (
        ("不要为了停顿", "要求按语意断句（速查表第 7 条）"),
        ("emoji", "禁止 emoji"),
        ("括号里的动作或旁白", "禁止括号旁白（清洗剥不掉，会被念出来）"),
        ("用××语气说", "禁止语气指令（会被当台词念，速查表第 5 条）"),
        ("120 字", "给出长度上限（与 auto_max_msg_len 对齐）"),
        ("[停顿0.5秒]", "只放开停顿这一种方括号标记（E2a）"),
    ):
        ok(phrase in text, f"内置规范含：{label}")

    # 条数与正文对得上：写「五条」但列了六条，模型会以为漏了一条
    ok("六条" in text, "条数与正文一致（六条）")
    ok("五条" not in text, "不再出现「五条」")
    # 上限必须来自入参，不是写死在文案里
    ok("200 字" in P.build(max_len=200), "上限跟随 auto_max_msg_len")

    ok(P.already_injected(f"人格\n{P.DEFAULT_VOICE_STYLE}"), "整段在时判为已注入")
    ok(P.already_injected(P.HEADING), "只有标题也判为已注入")
    ok(not P.already_injected(""), "空提示词判为未注入")
    ok(not P.already_injected("人格卡里没有这段"), "普通提示词判为未注入")


# ---------------------------------------------------------------- LLM 判情绪

def test_judge():
    eq(J.parse("活泼"), "活泼", "干净单词")
    eq(J.parse("  激烈 \n"), "激烈", "带空白")
    eq(J.parse("我选哽咽"), "哽咽", "句子里的词")
    eq(J.parse("压住情绪。原因是这句在硬撑。"), "压住情绪", "带解释")
    eq(J.parse("日常"), "日常", "默认档")
    eq(J.parse("开心"), None, "非六档词返回 None")
    eq(J.parse(""), None, "空串")
    eq(J.parse(None), None, "None")
    ok("六种" in J.SYSTEM_PROMPT, "prompt 说明只能六种")
    ok("只输出" in J.SYSTEM_PROMPT, "prompt 要求只输出词")
    ok("日常" in J.SYSTEM_PROMPT and "哽咽" in J.SYSTEM_PROMPT, "prompt 列全六档")
    eq(set(J.TONES), set(E.TONES), "两处六档一致")


# ---------------------------------------------------------------- 数据目录（T-TTS-01）

def _import_main_module():
    sys.path.insert(0, str(PLUGIN.parent))
    return importlib.import_module(f"{PLUGIN.name}.main")


def test_data_dir():
    module = _import_main_module()
    expected = PLUGIN.parent.parent / "plugin_data" / PLUGIN.name
    ok(module.DATA_DIR.is_absolute(), "DATA_DIR 是绝对路径")
    eq(module.DATA_DIR, expected, "DATA_DIR 按插件位置反推（不再跟 cwd）")

    # 同一份代码从两个不同 cwd 启动，DATA_DIR 必须一致
    root = PLUGIN / "_selftest_cache"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True, exist_ok=True)
    try:
        cwd_a = root / "cwd-a"
        cwd_b = root / "cwd-b"
        cwd_a.mkdir()
        cwd_b.mkdir()
        code = (
            "import sys;"
            f"sys.path.insert(0, {str(PLUGIN.parent)!r});"
            f"import {PLUGIN.name}.main as m;"
            "print('DATA_DIR=' + str(m.DATA_DIR))"
        )
        outs = []
        for cwd in (cwd_a, cwd_b):
            proc = subprocess.run(
                [sys.executable, "-X", "utf8", "-c", code],
                cwd=str(cwd), capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=120,
            )
            eq(proc.returncode, 0, f"从 {cwd.name} 启动可导入 main.py")
            lines = [ln for ln in (proc.stdout or "").splitlines() if ln.startswith("DATA_DIR=")]
            ok(bool(lines), f"从 {cwd.name} 启动能打印 DATA_DIR")
            outs.append(lines[-1] if lines else "")
        eq(outs[0], outs[1], "两个 cwd 的 DATA_DIR 相同")
        ok(expected.is_absolute() and outs[0].endswith(str(expected)),
           "子进程 DATA_DIR 落在插件数据目录")

        # 旧缓存迁移：只搬 tts_*.wav，旧目录保留，计数正确
        old = root / "old"
        new = root / "new"
        old.mkdir()
        (old / "tts_1.wav").write_bytes(b"one")
        (old / "tts_2.wav").write_bytes(b"two")
        (old / "keep.txt").write_text("不要动", encoding="utf-8")
        stats = module._migrate_legacy_cache(new, old)
        eq(stats["moved"], 2, "旧缓存搬走 2 个")
        eq(stats["failed"], 0, "旧缓存迁移无失败")
        ok(old.is_dir(), "旧目录仍保留")
        ok((old / "keep.txt").is_file(), "非缓存文件不动")
        ok((new / "tts_1.wav").is_file() and (new / "tts_2.wav").is_file(), "新目录拿到缓存")

        # 新目录已有同名文件：跳过，不覆盖
        (old / "tts_1.wav").write_bytes(b"old")
        (new / "tts_1.wav").write_bytes(b"new")
        stats2 = module._migrate_legacy_cache(new, old)
        eq(stats2["skipped"], 1, "同名缓存跳过")
        eq((new / "tts_1.wav").read_bytes(), b"new", "不覆盖新目录已有缓存")
        ok((old / "tts_1.wav").is_file(), "跳过的旧文件还在")

        # 迁移失败：保留旧文件，不假装成功
        (old / "tts_2.wav").write_bytes(b"two")
        (new / "tts_2.wav").unlink(missing_ok=True)

        def _boom(*_a, **_kw):
            raise OSError("模拟跨盘失败")

        stats3 = module._migrate_legacy_cache(new, old, move=_boom)
        eq(stats3["failed"], 1, "迁移失败计数正确")
        ok((old / "tts_2.wav").is_file(), "失败时旧文件保留")
        ok(not (new / "tts_2.wav").exists(), "失败时不产生半个新文件")

        # 缓存目录可写自检
        eq(module.cache_dir_error(new), "", "可写目录自检通过")
        not_dir = root / "not-a-dir"
        not_dir.write_text("x", encoding="utf-8")
        err = module.cache_dir_error(not_dir)
        ok(err.startswith("cache_not_writable:"), "不可写时返回可读错误码")
    finally:
        shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------- 长度口径（T-TTS-02）

def _wav_bytes() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(22050)
        w.writeframes(b"\x00\x00" * 2205)
    return buf.getvalue()


class _LenClient:
    def __init__(self):
        self.calls = 0

    async def synth(self, text, emotion, strength, allow_pause=False,
                    speed=1.0, interval_silence_ms=None):
        self.calls += 1
        return _wav_bytes()


class _LenResult:
    def __init__(self, chain):
        self.chain = chain


class _LenEvent:
    def __init__(self, text="", umo="selftest:length"):
        self.message_str = text
        self.unified_msg_origin = umo
        self.extra = {}
        chain = [_MAIN_MODULE.Plain(text)] if text else []
        self.result = _LenResult(chain)

    def get_extra(self, key, default=None):
        return self.extra.get(key, default)

    def set_extra(self, key, value):
        self.extra[key] = value

    def get_result(self):
        return self.result

    def plain_result(self, text):
        return ("plain", text)

    def chain_result(self, chain):
        return ("chain", chain)


async def _collect_agen(agen):
    return [item async for item in agen]


def test_length_policy():
    global _MAIN_MODULE
    module = _import_main_module()
    _MAIN_MODULE = module
    cls = module.IndexTTSPlugin
    root = PLUGIN / "_selftest_length"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True, exist_ok=True)
    old_dir = module.DATA_DIR
    module.DATA_DIR = root
    try:
        plugin = object.__new__(cls)
        plugin.cfg = C.Config({"text_max_chars": 10, "auto_max_msg_len": 10,
                               "auto_tts_prob": 1.0, "auto_cooldown_seconds": 0})
        plugin._sem = asyncio.Semaphore(1)
        plugin._counter = 0
        plugin._judge_cache = {}
        plugin._cache_error = ""
        plugin.client = _LenClient()

        # 工具路径：等于上限照念，超过上限明确拒绝且不合成
        ev_ok = _LenEvent(umo="selftest:len-tool-ok")
        got = asyncio.run(cls.aemeath_tts(plugin, ev_ok, message="字" * 10))
        ok(not (isinstance(got, str) and got.startswith("太长了")), "工具路径等于上限照念")
        eq(plugin.client.calls, 1, "边界值真的合成了一次")

        ev_long = _LenEvent(umo="selftest:len-tool-long")
        got = asyncio.run(cls.aemeath_tts(plugin, ev_long, message="字" * 11))
        ok(isinstance(got, str) and got.startswith("太长了，没念"),
           "工具路径超长明确回「太长了，没念」")
        eq(plugin.client.calls, 1, "工具路径超长不合成、不静默截断")

        # 自动路径：超长静默（链保持文字，不合成、不报错）
        ev_auto_long = _LenEvent("字" * 11, umo="selftest:len-auto-long")
        asyncio.run(cls.on_decorating_result(plugin, ev_auto_long))
        eq(plugin.client.calls, 1, "自动路径超长不合成")
        ok(isinstance(ev_auto_long.result.chain[0], module.Plain), "自动路径超长保持文字")

        ev_auto_ok = _LenEvent("字" * 10, umo="selftest:len-auto-ok")
        asyncio.run(cls.on_decorating_result(plugin, ev_auto_ok))
        eq(plugin.client.calls, 2, "自动路径边界值照念")

        # /说 指令：超长明确拒绝
        ev_cmd = _LenEvent("/说" + "字" * 11, umo="selftest:len-cmd")
        out = asyncio.run(_collect_agen(cls.on_command(plugin, ev_cmd)))
        ok(bool(out) and isinstance(out[0], tuple) and out[0][0] == "plain",
           "/说 超长给文字回复")
        ok(out and str(out[0][1]).startswith("太长了，没念"), "/说 超长文案明确")
        eq(plugin.client.calls, 2, "/说 超长不合成")

        # 缓存不可写：给可读错误码，不抛裸 OSError
        plugin._cache_error = "cache_not_writable: test"
        ev_cache = _LenEvent(umo="selftest:len-cache")
        got = asyncio.run(cls.aemeath_tts(plugin, ev_cache, message="短句"))
        eq(got, ER.MESSAGES["cache_error"], "缓存不可写返回可读错误码")
    finally:
        module.DATA_DIR = old_dir
        shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------- 自动筛选与失败摘要（O-TTS-01/02）

def test_auto_filter_and_failure_notice():
    """自动朗读下限/屏蔽词只拦自动路径；失败摘要只进管理员私聊且限频。"""
    global _MAIN_MODULE
    module = _import_main_module()
    _MAIN_MODULE = module
    cls = module.IndexTTSPlugin
    from core.notice import FailureNotice, admin_targets, render_failure_summary

    # ── 纯函数：限频器 ──
    now = [1000.0]
    fn = FailureNotice(cooldown=60, min_gap=0, clock=lambda: now[0])
    eq(fn.take("connect_error"), (True, 0), "首次失败放行")
    eq(fn.take("connect_error"), (False, 0), "冷却内不再推")
    now[0] += 61
    eq(fn.take("connect_error"), (True, 1), "冷却后重推并带合并次数")
    eq(fn.take("timeout"), (True, 0), "不同错误码单独计时")

    # 不同错误码之间的最小间隔：一次事故别连响两声
    now2 = [1000.0]
    gap = FailureNotice(cooldown=3600, min_gap=300, clock=lambda: now2[0])
    eq(gap.take("connect_error"), (True, 0), "事故第一条摘要放行")
    eq(gap.take("unavailable"), (False, 0), "5 分钟内不同错误码不连推")
    now2[0] += 301
    eq(gap.take("unavailable"), (True, 1), "过最小间隔后补推并带合并次数")

    # ── 纯函数：只发管理员私聊 ──
    eq(admin_targets("snowluma", ["123", "123", "456"]),
       ["snowluma:FriendMessage:123", "snowluma:FriendMessage:456"],
       "管理员私聊 umo 去重")
    eq(admin_targets("", ["123"]), [], "平台未知不猜")
    eq(admin_targets("snowluma", []), [], "名单为空不猜")
    eq(admin_targets("snowluma", ["snowluma:GroupMessage:100002122"]), [],
       "群 umo 绝不会成为通知目标")

    text = render_failure_summary(scene="自动朗读", kind="connect_error",
                                  detail="boom\n第二行", status="熔断=open",
                                  origin="snowluma:GroupMessage:1", merged=2)
    ok("connect_error" in text and "连不上语音服务" in text, "摘要含错误码与中文文案")
    ok("熔断=open" in text, "摘要含服务状态")
    ok("合并 2 次" in text, "摘要含合并次数")
    ok("boom 第二行" in text, "详情压成单行")

    root = PLUGIN / "_selftest_notice"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True, exist_ok=True)
    old_dir = module.DATA_DIR
    module.DATA_DIR = root
    try:
        class _Client:
            def __init__(self):
                self.fail = False
                self.calls = 0

            async def synth(self, *a, **kw):
                self.calls += 1
                if self.fail:
                    raise module.TTSError("connect_error", "boom")
                return _wav_bytes()

            async def health(self, force=False):
                return {"ready": False, "state": "loading", "queue": 1}

        class _Ctx:
            def __init__(self, admins):
                self.sent = []
                self.admins = admins

            def get_config(self, umo=None):
                return {"admins_id": self.admins}

            async def send_message(self, target, chain):
                self.sent.append((target, chain.chain[0].text))
                return True

        class _Ev:
            def __init__(self, text="", umo="selftest:notice"):
                self.message_str = text
                self.unified_msg_origin = umo
                self.extra = {}
                self.result = _LenResult(
                    [_MAIN_MODULE.Plain(text)] if text else []
                )

            def get_extra(self, key, default=None):
                return self.extra.get(key, default)

            def set_extra(self, key, value):
                self.extra[key] = value

            def get_result(self):
                return self.result

            def plain_result(self, text):
                return ("plain", text)

            def chain_result(self, chain):
                return ("chain", chain)

        plugin = object.__new__(cls)
        plugin.cfg = C.Config({
            "auto_tts_prob": 1.0, "auto_cooldown_seconds": 0,
            "auto_min_chars": 5, "auto_filter_enabled": True,
            "emotion_enabled": False, "emotion_judge_enabled": False,
        })
        plugin._sem = asyncio.Semaphore(1)
        plugin._counter = 0
        plugin._judge_cache = {}
        plugin._cache_error = ""
        plugin.breaker = module.Breaker(threshold=99, open_seconds=1)
        plugin.client = _Client()
        # 假时钟：冷却按秒推进，自检不真等一小时
        now = [1000.0]
        plugin._fail_notice = FailureNotice(
            cooldown=60, min_gap=0, clock=lambda: now[0])
        plugin.context = _Ctx(["1000001551"])

        # ── 自动路径：嗯/好 不念；屏蔽词不念 ──
        ev_short = _Ev("嗯", umo="selftest:notice-short")
        asyncio.run(cls.on_decorating_result(plugin, ev_short))
        eq(plugin.client.calls, 0, "自动路径「嗯」不合成")
        ok(isinstance(ev_short.result.chain[0], _MAIN_MODULE.Plain), "自动路径「嗯」保持文字")

        plugin.cfg.blocked_words = ("广告",)
        ev_blocked = _Ev("这是广告内容", umo="selftest:notice-blocked")
        asyncio.run(cls.on_decorating_result(plugin, ev_blocked))
        eq(plugin.client.calls, 0, "自动路径命中屏蔽词不合成")

        # ── 开关关掉：下限与屏蔽词都不生效 ──
        plugin.cfg.auto_filter_enabled = False
        ev_off = _Ev("嗯", umo="selftest:notice-off")
        asyncio.run(cls.on_decorating_result(plugin, ev_off))
        eq(plugin.client.calls, 1, "筛选总开关关掉后「嗯」也照念")

        # ── 工具路径不受下限/屏蔽词影响（只受 380 上限） ──
        # 这里把筛选开着、且把「嗯」加进屏蔽词，工具仍然照念 —— 证明显式要求
        # 出声的路径不读自动筛选配置。
        plugin.cfg.auto_filter_enabled = True
        plugin.cfg.blocked_words = ("嗯",)
        ev_tool_short = _Ev(umo="selftest:notice-tool-short")
        got = asyncio.run(cls.aemeath_tts(plugin, ev_tool_short, message="嗯"))
        eq(plugin.client.calls, 2, "工具路径 1 个字也合成（不受 5 字下限/屏蔽词影响）")
        ok(isinstance(got, tuple) and got[0] == "chain", "工具路径成功返回语音链")

        # ── 失败摘要：群聊静默、只发管理员私聊、重复失败不刷 ──
        plugin.client.fail = True
        ev_fail = _Ev(umo="selftest:GroupMessage:999")
        got = asyncio.run(cls.aemeath_tts(plugin, ev_fail, message="测试语音"))
        eq(got, ER.MESSAGES["connect_error"], "工具失败返回文案而不是 None")
        eq(len(plugin.context.sent), 1, "失败后管理员私聊收到一条摘要")
        target, body = plugin.context.sent[0]
        eq(target, "selftest:FriendMessage:1000001551", "摘要发到管理员私聊 umo")
        ok("connect_error" in body and "连不上语音服务" in body, "摘要含错误码")
        ok("探活=ready:False" in body, "摘要含服务状态（探活）")
        ok("GroupMessage" in body, "摘要标记失败发生的会话（便于定位，不进群）")

        # 线上 cmd_config.json 的 admins_id 是字符串，不是列表
        plugin.context.admins = "1000001551, 999"
        eq(plugin._admin_ids(), ["1000001551", "999"], "admins_id 字符串也认")
        plugin.context.admins = ["1000001551"]

        # 同一错误码第二次失败：不重复推
        ev_fail2 = _Ev(umo="selftest:GroupMessage:999")
        asyncio.run(cls.aemeath_tts(plugin, ev_fail2, message="再试一次"))
        eq(len(plugin.context.sent), 1, "同一错误重复失败不再刷私聊")

        # 中间成功一次也不清空冷却：服务抖动时不能退化成「每失败一条推一次」
        plugin.client.fail = False
        ev_ok = _Ev(umo="selftest:FriendMessage:777")
        asyncio.run(cls.aemeath_tts(plugin, ev_ok, message="恢复测试"))
        eq(len(plugin.context.sent), 1, "成功合成不推摘要")
        plugin.client.fail = True
        ev_fail3 = _Ev(umo="selftest:FriendMessage:778")
        asyncio.run(cls.aemeath_tts(plugin, ev_fail3, message="再次失败"))
        eq(len(plugin.context.sent), 1, "成功一次也不清空失败摘要冷却")

        # 冷却到期后可以再推：自动路径失败同样只进管理员私聊，群里保持文字
        now[0] += 61
        ev_auto_fail = _Ev("今天天气还不错", umo="selftest:GroupMessage:888")
        asyncio.run(cls.on_decorating_result(plugin, ev_auto_fail))
        eq(len(plugin.context.sent), 2, "冷却到期后自动朗读失败再推一条")
        ok("自动朗读" in plugin.context.sent[1][1], "摘要标记失败场景")
        ok(isinstance(ev_auto_fail.result.chain[0], _MAIN_MODULE.Plain),
           "自动失败群聊保持文字、不额外发消息")
        ok(plugin.context.sent[1][0].endswith(":FriendMessage:1000001551"),
           "自动失败摘要仍只进私聊")

        # /说 指令失败：当前会话只给一条文字说明，管理员另收摘要
        now[0] += 61
        ev_cmd_fail = _Ev("/说测试语音", umo="selftest:GroupMessage:887")
        out = asyncio.run(_collect_agen(cls.on_command(plugin, ev_cmd_fail)))
        ok(bool(out) and isinstance(out[0], tuple) and out[0][0] == "plain",
           "/说 失败给文字说明、不额外发消息")
        eq(len(plugin.context.sent), 3, "/说 失败也给管理员推一条")
        ok("指令 /说" in plugin.context.sent[2][1], "摘要标记 /说 场景")

        # 输入类错误（太长）不算服务故障，不推摘要
        before = len(plugin.context.sent)
        asyncio.run(cls._notify_admin_failure(
            plugin, module.TTSError("too_long_estimate", "x"), ev_auto_fail, "测试"))
        eq(len(plugin.context.sent), before, "输入类错误不推管理员摘要")
    finally:
        module.DATA_DIR = old_dir
        shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------- 私有 API 依赖体检（U-X-02）

# 这些是 AstrBot 的版本敏感私有 API（4.30.2 上 `astr_main_agent` 已经整体挪走）。
# 本插件**一个都不该用**：用了要么加 compat 懒加载，要么在清单里写明理由。
_PRIVATE_APIS = (
    "astrbot.core.star.filter.command",
    "astrbot.core.star.filter.command_group",
    "astrbot.core.star.star_handler",
    "astrbot.core.persona_error_reply",
    "astrbot.core.astr_main_agent",
)


def _private_api_hits(path: Path) -> list[str]:
    """扫一个 .py 文件（AST，不看注释/字符串）里出现的私有 API import。"""
    import ast

    tree = ast.parse(path.read_text(encoding="utf-8"))
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            modules.append(node.module)
        elif isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
    hits = []
    for module in modules:
        for api in _PRIVATE_APIS:
            if module == api or module.startswith(f"{api}."):
                hits.append(f"{path.name}: {module}")
    return hits


def test_private_api_deps():
    """U-X-02：本插件不依赖版本敏感的私有 API（静态 + 人为失败两路验证）。

    清单与判断见 `私有 API 清单（开发期内部记录）`：
    本插件只用 `astrbot.core` 下的消息/平台/ProviderRequest 数据类 ——
    它们是任何 handler 都绕不开的基础类型，缺了插件本来就没法工作，
    没有「降级还能用」的空间；真正容易移位的 5 个私有 API 一个都没用。
    """
    files = [PLUGIN / "main.py", *sorted((PLUGIN / "core").glob("*.py"))]
    hits = [hit for path in files for hit in _private_api_hits(path)]
    eq(hits, [], "插件代码里没有版本敏感私有 API 的 import（不 deep import）")

    # 人为失败：框架先正常起来，再让 5 个私有模块的 import 抛 ImportError，
    # 整包仍可导入。将来谁加了顶层私有 import，这条会红。
    blocked = [
        "astrbot.core.star.filter.command",
        "astrbot.core.star.filter.command_group",
        "astrbot.core.star.star_handler",
        "astrbot.core.persona_error_reply",
        "astrbot.core.astr_main_agent",
        "astrbot.core.astr_agent_runtime.main_agent",
    ]
    child = (
        "import builtins, json, sys\n"
        "import astrbot.api  # 框架正常（模拟运行时私有模块被挪走）\n"
        "blocked = json.loads(sys.argv[2])\n"
        "orig = builtins.__import__\n"
        "def hook(name, globals=None, locals=None, fromlist=(), level=0):\n"
        "    if name in blocked or any(name.startswith(b + '.') for b in blocked):\n"
        "        raise ImportError('模拟缺失：' + name)\n"
        "    return orig(name, globals, locals, fromlist, level)\n"
        "builtins.__import__ = hook\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import importlib\n"
        "m = importlib.import_module(sys.argv[3])\n"
        "print('RESULT=' + str(bool(getattr(m, 'IndexTTSPlugin', None))))\n"
    )
    proc = subprocess.run(
        [
            sys.executable, "-X", "utf8", "-c", child,
            str(PLUGIN.parent), json.dumps(blocked), f"{PLUGIN.name}.main",
        ],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
    )
    eq(proc.returncode, 0, "5 个私有模块全缺：插件模块仍可导入（子进程）")
    ok(
        "RESULT=True" in (proc.stdout or ""),
        "5 个私有模块全缺：插件类仍可导入",
    )


# ---------------------------------------------------------------- 框架导入

def test_import_main():
    sys.path.insert(0, str(PLUGIN.parent))  # 让插件目录作为包被导入
    try:
        module = importlib.import_module(f"{PLUGIN.name}.main")
    except ImportError as exc:
        print(f"SKIP: 没有 AstrBot 环境，跳过 main.py 导入检查（{exc}）")
        return
    cls = module.IndexTTSPlugin
    ok(hasattr(cls, "on_decorating_result"), "有自动入口")
    ok(hasattr(cls, "on_command"), "有指令入口")
    ok(hasattr(cls, "aemeath_tts"), "有 LLM 工具")
    ok(hasattr(cls, "status_command"), "有状态指令")
    ok(hasattr(cls, "inject_voice_style"), "有朗读规范注入钩子")
    eq(getattr(module, "__version__", ""), "0.7.7", "版本号")

    # metadata.yaml 与 __version__ 必须一致（AstrBot 面板按 metadata 显示版本）
    meta_lines = [ln for ln in (PLUGIN / "metadata.yaml").read_text(encoding="utf-8").splitlines()
                  if ln.startswith("version:")]
    ok(bool(meta_lines), "metadata 有 version 行")
    if meta_lines:
        eq(meta_lines[0].split(":", 1)[1].strip(), module.__version__, "metadata 版本与代码一致")
    doc = module.IndexTTSPlugin.aemeath_tts.__doc__ or ""
    ok("日常" in doc, "工具 docstring 写了情绪取值")
    ok("Args:" in doc, "工具 docstring 可被解析出参数")
    ok("括号" in doc and "用××语气说" in doc, "工具 docstring 写了朗读注意（双保险）")
    ok("不要自己分段" in doc and "超过 380 字" in doc.replace("**", ""),
       "工具 docstring 明确禁止模型自行分段（台账 #59 复测失败）")
    ok("strength(number)" in doc, "工具 docstring 有 strength 参数（类型必须是 number）")
    ok("speed(number)" in doc, "工具 docstring 有 speed 参数（类型必须是 number）")
    ok("[停顿0.5秒]" in doc, "工具 docstring 说明停顿标记")

    # ── 注入行为：用框架真实的 ProviderRequest 走一遍真实方法 ────────────────
    # 不用假对象：`system_prompt` 是 `ProviderRequest` 的 dataclass 字段，
    # 假对象测不出「字段名写错」这类静默失败。
    from astrbot.core.provider.entities import ProviderRequest  # noqa: E402

    plugin = object.__new__(cls)
    plugin.cfg = C.Config({})
    req = ProviderRequest(system_prompt="原有人格")
    asyncio.run(cls.inject_voice_style(plugin, None, req))
    ok(P.HEADING in req.system_prompt, "默认注入朗读规范")
    ok(req.system_prompt.startswith("原有人格"), "不覆盖原有人格")
    before = req.system_prompt
    asyncio.run(cls.inject_voice_style(plugin, None, req))
    eq(req.system_prompt, before, "重复调用不重复注入（按标题判重）")

    plugin.cfg = C.Config({"voice_style_enabled": False})
    req_off = ProviderRequest(system_prompt="原有人格")
    asyncio.run(cls.inject_voice_style(plugin, None, req_off))
    eq(req_off.system_prompt, "原有人格", "规范开关关闭时不注入")

    plugin.cfg = C.Config({"enabled": False})
    req_off2 = ProviderRequest(system_prompt="原有人格")
    asyncio.run(cls.inject_voice_style(plugin, None, req_off2))
    eq(req_off2.system_prompt, "原有人格", "总开关关闭时不注入")

    plugin.cfg = C.Config({"voice_style_text": "只回一个字。"})
    req_custom = ProviderRequest(system_prompt="原有人格")
    asyncio.run(cls.inject_voice_style(plugin, None, req_custom))
    ok("只回一个字。" in req_custom.system_prompt, "自定义文案生效")
    ok(P.HEADING not in req_custom.system_prompt, "自定义文案不掺入内置标题")

    # ── 钩子优先级必须显式声明（默认 0 时顺序随 os.listdir 漂移）────────────
    from astrbot.core.star.star_handler import star_handlers_registry  # noqa: E402
    hit = [h for h in star_handlers_registry
           if getattr(h, "handler_name", "") == "inject_voice_style"]
    ok(bool(hit), "inject_voice_style 已注册到框架")
    if hit:
        eq(hit[0].extras_configs.get("priority"), module._LLM_PRIO_VOICE_STYLE,
           "inject_voice_style 显式 priority")
        ok(module._LLM_PRIO_VOICE_STYLE > 0, "priority 为正（排在 memory_growth -10 之前）")

    # ── 情绪强度：只点名情绪时按档给，显式 strength 可覆盖 ──────────────────
    class _FakeClient:
        def __init__(self):
            self.calls = []

        async def synth(self, text, emotion, strength, allow_pause=False,
                        speed=1.0, interval_silence_ms=None):
            self.calls.append((emotion, strength, allow_pause, speed, interval_silence_ms))
            buf = io.BytesIO()
            with wave.open(buf, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(22050)
                w.writeframes(b"\x00\x00" * 2205)
            return buf.getvalue()

    tmpdir = PLUGIN / "_selftest_tts"
    shutil.rmtree(tmpdir, ignore_errors=True)
    old_dir = module.DATA_DIR
    module.DATA_DIR = tmpdir
    try:
        plugin2 = object.__new__(cls)
        plugin2.cfg = C.Config({})
        plugin2._sem = asyncio.Semaphore(1)
        plugin2._counter = 0
        plugin2.client = _FakeClient()
        asyncio.run(plugin2._record("随便说点什么", "激烈"))
        eq(plugin2.client.calls[-1][:2], ("激烈", 75.0), "只点名情绪 → 按默认档给强度")
        asyncio.run(plugin2._record("随便说点什么", "激烈", strength=90))
        eq(plugin2.client.calls[-1][:2], ("激烈", 90.0), "显式 strength 覆盖默认档")
        asyncio.run(plugin2._record("今天的云挺好看"))
        eq(plugin2.client.calls[-1][0], "日常", "不传情绪走关键词兜底")
        asyncio.run(plugin2._record("随便说点什么", "日常", strength=200))
        eq(plugin2.client.calls[-1][1], 100.0, "强度上夹紧 100")

        # ── 语速：按情绪给默认档，显式传入覆盖，关掉开关恒为 1.0 ────────────
        asyncio.run(plugin2._record("随便说点什么", "激烈"))
        eq(plugin2.client.calls[-1][3], 1.1, "激烈默认语速 1.1")
        asyncio.run(plugin2._record("随便说点什么", "哽咽"))
        eq(plugin2.client.calls[-1][3], 0.95, "哽咽默认语速 0.95")
        asyncio.run(plugin2._record("随便说点什么", "日常", speed=1.25))
        eq(plugin2.client.calls[-1][3], 1.25, "显式语速覆盖默认档")
        asyncio.run(plugin2._record("随便说点什么", "日常", speed=9))
        eq(plugin2.client.calls[-1][3], 1.5, "语速上夹紧 1.5")
        eq(plugin2.client.calls[-1][4], 200, "句间静音按配置下发")
        plugin_off = object.__new__(cls)
        plugin_off.cfg = C.Config({"speed_enabled": False})
        plugin_off._sem = asyncio.Semaphore(1)
        plugin_off._counter = 0
        plugin_off.client = _FakeClient()
        asyncio.run(plugin_off._record("随便说点什么", "激烈"))
        eq(plugin_off.client.calls[-1][3], 1.0, "关掉开关语速恒为 1.0")

        # ── LLM 判情绪：拿得到模型才问，失败/超时/关闭都回退关键词 ──────────
        class _Resp:
            def __init__(self, text):
                self.completion_text = text

        class _Provider:
            def __init__(self, text="", fail=False, delay=0.0):
                self.text = text
                self.fail = fail
                self.delay = delay
                self.calls = 0

            async def text_chat(self, **kwargs):
                self.calls += 1
                if self.delay:
                    await asyncio.sleep(self.delay)
                if self.fail:
                    raise RuntimeError("boom")
                return _Resp(self.text)

        class _Ctx:
            def __init__(self, provider):
                self.provider = provider

            def get_provider_by_id(self, pid):
                return None

            async def get_using_provider_async(self, umo):
                return self.provider

        class _Ev:
            unified_msg_origin = "test:FriendMessage:1"

        def _mk(provider, **conf):
            p = object.__new__(cls)
            p.cfg = C.Config(conf)
            p._sem = asyncio.Semaphore(1)
            p._counter = 0
            p._judge_cache = {}
            p.context = _Ctx(provider) if provider is not None else None
            p.client = _FakeClient()
            return p

        prov = _Provider("活泼")
        pl = _mk(prov)
        asyncio.run(pl._record("今天的云挺好看", event=_Ev()))
        eq(pl.client.calls[-1][0], "活泼", "LLM 判出的情绪生效")
        eq(pl.client.calls[-1][1], 55.0, "按判出情绪的默认档给强度")
        eq(prov.calls, 1, "调了一次判断模型")
        asyncio.run(pl._record("今天的云挺好看", event=_Ev()))
        eq(prov.calls, 1, "同一文本命中缓存不重复调用")

        fail_p = _Provider(fail=True)
        pl2 = _mk(fail_p)
        asyncio.run(pl2._record("今天吃了面", event=_Ev()))
        eq(pl2.client.calls[-1][0], "日常", "判断失败回退关键词")

        slow = _Provider("活泼", delay=2)
        pl3 = _mk(slow, emotion_judge_timeout=1)
        asyncio.run(pl3._record("今天吃了面", event=_Ev()))
        eq(pl3.client.calls[-1][0], "日常", "判断超时回退关键词")

        off = _Provider("活泼")
        pl4 = _mk(off, emotion_judge_enabled=False)
        asyncio.run(pl4._record("今天吃了面", event=_Ev()))
        eq(off.calls, 0, "关掉后不问模型")
        eq(pl4.client.calls[-1][0], "日常", "关掉后走关键词")

        pl5 = _mk(None)
        asyncio.run(pl5._record("今天吃了面", event=_Ev()))
        eq(pl5.client.calls[-1][0], "日常", "没有 context 时回退关键词")

        pl6 = _mk(_Provider("活泼"))
        asyncio.run(pl6._record("今天吃了面", "激烈", event=_Ev()))
        eq(pl6.client.calls[-1][0], "激烈", "显式情绪优先，不问模型")

        # ── 熔断：失败快速返回、熔断期不碰网络、摘工具 ─────────────────────
        class _FailClient:
            def __init__(self):
                self.calls = 0

            async def synth(self, *a, **kw):
                self.calls += 1
                # ⚠️ 必须抛 main.py 用的那个 TTSError（astrbot_plugin_index_tts.core.errors），
                # 不能抛自检里 `from core import errors` 的那个 —— 两个模块实例的
                # TTSError 不是同一个类，except 匹配不上，异常会直接逃出去。
                raise module.TTSError("connect_error", "boom")

            async def prewarm(self, *a, **kw):
                raise module.TTSError("unavailable", "boom")

        class _ToolEv:
            def __init__(self):
                self.extra = {}

            def get_extra(self, key, default=None):
                return self.extra.get(key, default)

            def set_extra(self, key, value):
                self.extra[key] = value

            def chain_result(self, chain):
                return ("chain", chain)

        def _mk_tool_plugin(threshold=2):
            p = object.__new__(cls)
            p.cfg = C.Config({})
            p._sem = asyncio.Semaphore(1)
            p._counter = 0
            p._judge_cache = {}
            p.context = None
            p.breaker = BR.Breaker(threshold=threshold, open_seconds=30)
            p.client = _FailClient()
            return p

        pt = _mk_tool_plugin()
        ev_t = _ToolEv()
        r1 = asyncio.run(cls.aemeath_tts(pt, ev_t, message="测试语音"))
        eq(r1, ER.MESSAGES["connect_error"], "工具失败返回文案而不是 None")
        eq(pt.client.calls, 1, "失败只尝试一次")
        eq(pt.breaker.failures, 1, "失败计入熔断")
        # 同一轮收到失败标记后不再重试（工具循环会重试，重试只会再占一次信号量）
        r2 = asyncio.run(cls.aemeath_tts(pt, ev_t, message="再试一次"))
        eq(pt.client.calls, 1, "同一轮失败后不再碰网络")
        eq(r2, "语音服务暂时不可用，这条已经用文字回了。", "同轮重复调用给明确提示")
        # 新一轮再失败 → 达到阈值熔断
        asyncio.run(cls.aemeath_tts(pt, _ToolEv(), message="第二轮"))
        eq(pt.breaker.state(), "open", "达到阈值后熔断")
        calls = pt.client.calls
        r3 = asyncio.run(cls.aemeath_tts(pt, _ToolEv(), message="熔断后再试"))
        eq(pt.client.calls, calls, "熔断期间完全不发请求")
        eq(r3, ER.MESSAGES["unavailable"], "熔断返回可用性文案")

        # 熔断时摘工具 + 短提示，且不注入朗读规范
        class _Tools:
            def __init__(self):
                self.removed = []

            def remove_tool(self, name):
                self.removed.append(name)

        req_br = ProviderRequest(system_prompt="原有人格")
        req_br.func_tool = _Tools()
        asyncio.run(cls.inject_voice_style(pt, None, req_br))
        eq(req_br.func_tool.removed, ["aemeath_tts"], "熔断时从本轮工具表摘掉工具")
        ok("语音服务暂时不可用" in req_br.system_prompt, "熔断时给模型一句短提示")
        ok(P.HEADING not in req_br.system_prompt, "熔断时不注入朗读规范")

        # 恢复后工具回来、提示消失
        pt.breaker.record_success()
        req_ok = ProviderRequest(system_prompt="原有人格")
        req_ok.func_tool = _Tools()
        asyncio.run(cls.inject_voice_style(pt, None, req_ok))
        eq(req_ok.func_tool.removed, [], "恢复后不再摘工具")
        ok(P.HEADING in req_ok.system_prompt, "恢复后重新注入朗读规范")
        ok("语音服务暂时不可用" not in req_ok.system_prompt, "恢复后不再有降级提示")
    finally:
        module.DATA_DIR = old_dir
        shutil.rmtree(tmpdir, ignore_errors=True)


# ---------------------------------------------------------------- 探活退避

def test_backoff():
    """探活失败退避：5s→15s→60s 封顶，成功即复位。"""
    now = [100.0]
    b = BK.Backoff(clock=lambda: now[0])
    eq(b.blocked(), False, "初始不拦探活")
    eq(b.record_failure(), 5.0, "第 1 次失败等 5s")
    eq(round(b.remaining()), 5, "退避剩余 5s")
    ok(b.blocked(), "退避期内拦住")
    now[0] += 5
    ok(not b.blocked(), "5s 后放行")
    eq(b.record_failure(), 15.0, "第 2 次失败等 15s")
    now[0] += 15
    eq(b.record_failure(), 60.0, "第 3 次失败等 60s")
    now[0] += 60
    eq(b.record_failure(), 60.0, "之后封顶 60s")
    b.record_success()
    eq(b.blocked(), False, "成功即复位")
    eq(b.record_failure(), 5.0, "复位后回到 5s")


def test_health_backoff():
    """health 失败进入退避，退避期内快速失败（不再打满连接超时）。"""
    cfg = C.Config({"base_url": "http://127.0.0.1:9"})
    cfg.token = lambda: "tok"  # type: ignore

    async def run():
        client = TTSClient(cfg)
        try:
            try:
                await client.health()
                ok(False, "首次探活应打网络并失败")
            except ER.TTSError as exc:
                eq(exc.kind, "connect_error", "首次探活真的打了网络")
            ok(client.backoff.blocked(), "失败后进入退避")
            started = time.monotonic()
            try:
                await client.health()
                ok(False, "退避期内应直接失败")
            except ER.TTSError as exc:
                eq(exc.kind, "unavailable", "退避期内快速失败（不再打满超时）")
            # 2s 阈值在慢机器上也稳：退避若失效，这里会撞满 5s 的 connect 超时。
            ok(time.monotonic() - started < 2.0, "快速失败耗时 < 2s（没打满 5s 超时）")
            try:
                await client.health(force=True)
                ok(False, "force 探活应打网络并失败")
            except ER.TTSError as exc:
                eq(exc.kind, "connect_error", "force=True 绕过退避、真的打网络")
        finally:
            await client.close()

    asyncio.run(run())


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf8")
    test_config()
    test_token()
    test_text()
    test_emotion()
    test_gate()
    test_errors()
    test_breaker()
    test_client()
    test_length_budget()
    test_prewarm_polling()
    test_backoff()
    test_health_backoff()
    test_health_ready()
    test_voice_style()
    test_data_dir()
    test_length_policy()
    test_auto_filter_and_failure_notice()
    test_import_main()
    test_private_api_deps()
    ok(PASS >= MIN_PASS, f"断言数下限（{PASS} >= {MIN_PASS}）")
    print(f"\nPASS {PASS} / FAIL {FAIL}")
    sys.exit(1 if FAIL else 0)
