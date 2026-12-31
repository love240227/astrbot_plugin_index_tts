# -*- coding: utf-8 -*-
"""插件离线自检：不需要 AstrBot 运行、不需要语音服务（假 HTTP 服务）。

覆盖：配置归一与夹紧、schema 与默认值一致、token 解析四条路径、文本清洗、
情绪判定、三道闸、错误文案、朗读规范注入（E1：文案/判重/开关/优先级）、
HTTP 契约（含超时/非 JSON/状态码）、自动朗读下限/屏蔽词（O-TTS-01）、
失败摘要的私聊目标与限频（O-TTS-02）、main.py 导入。
断言数下限 240，低于就是有覆盖被删掉了。
"""
import asyncio
import contextlib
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
from core import audio as AU  # noqa: E402
from core import cache as CA  # noqa: E402
from core import ratelimit as RL  # noqa: E402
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

    # AUD-008：显式入口权限与共享限流的默认值/归一/夹紧
    ok(cfg.explicit_admin_only is False, "默认显式入口全员可用（admin_only=false）")
    eq(cfg.explicit_whitelist, (), "默认白名单为空")
    eq(cfg.explicit_cooldown_seconds, 90.0, "默认显式冷却 90s")
    eq(cfg.explicit_queue_limit, 2, "默认显式排队上限 2")
    ok(C.Config({"explicit_admin_only": "off"}).explicit_admin_only is False,
       "explicit_admin_only 吃字符串 off")
    ok(C.Config({"explicit_admin_only": "on"}).explicit_admin_only is True,
       "explicit_admin_only 吃字符串 on")
    eq(C.Config({"explicit_whitelist": [" 1001 ", "1001", "", "1002"]}).explicit_whitelist,
       ("1001", "1002"), "白名单去空白去重")
    eq(C.Config({"explicit_whitelist": "1001, 1002\n1001"}).explicit_whitelist,
       ("1001", "1002"), "白名单认逗号/换行字符串")
    eq(C.Config({"explicit_whitelist": None}).explicit_whitelist, (), "白名单 None 视为空")
    eq(C.Config({"explicit_cooldown_seconds": 0}).explicit_cooldown_seconds, 0.0,
       "显式冷却 0 = 关闭")
    eq(C.Config({"explicit_cooldown_seconds": 99999}).explicit_cooldown_seconds, 3600.0,
       "显式冷却上夹紧 3600")
    eq(C.Config({"explicit_cooldown_seconds": -1}).explicit_cooldown_seconds, 0.0,
       "显式冷却下夹紧 0")
    eq(C.Config({"explicit_cooldown_seconds": "abc"}).explicit_cooldown_seconds, 90.0,
       "显式冷却非法值回落 90")
    eq(C.Config({"explicit_queue_limit": 999}).explicit_queue_limit, 100,
       "显式排队上限上夹紧 100")
    eq(C.Config({"explicit_queue_limit": -3}).explicit_queue_limit, 0,
       "显式排队上限下夹紧 0")
    eq(C.Config({"cache_max_files": 999999}).cache_max_files, 100000,
       "缓存文件数上限上夹紧")
    eq(C.Config({"cache_max_files": 0}).cache_max_files, 0, "缓存文件数 0=不限制")
    eq(C.Config({"cache_max_files": -1}).cache_max_files, 0, "缓存文件数下夹紧 0")
    eq(C.Config({"cache_max_mb": 99999999}).cache_max_mb, 1000000,
       "缓存字节上限上夹紧")
    eq(C.Config({"cache_max_mb": 0}).cache_max_mb, 0, "缓存字节 0=不限制")
    eq(C.Config({"cache_max_age_days": 99999}).cache_max_age_days, 3650,
       "缓存年龄上限上夹紧")
    eq(C.Config({"cache_max_age_days": 0}).cache_max_age_days, 0, "缓存年龄 0=不限制")
    eq(C.Config({"cache_max_age_days": -2}).cache_max_age_days, 0, "缓存年龄下夹紧 0")
    eq(C.Config({"cache_max_files": 3, "cache_max_mb": 4, "cache_max_age_days": 5}).cache_max_files,
       3, "缓存文件限额可配置")
    eq(C.Config({"cache_max_files": 3, "cache_max_mb": 4, "cache_max_age_days": 5}).cache_max_mb,
       4, "缓存字节限额可配置")
    eq(C.Config({"cache_max_files": 3, "cache_max_mb": 4, "cache_max_age_days": 5}).cache_max_age_days,
       5, "缓存年龄限额可配置")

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
                "emotion_judge_enabled", "emotion_judge_timeout", "emotion_judge_provider_id",
                "explicit_admin_only", "explicit_whitelist", "explicit_cooldown_seconds",
                "explicit_queue_limit", "cache_max_files", "cache_max_mb", "cache_max_age_days"):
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
    ok("不是成品时长上限" in schema["text_max_chars"]["description"],
       "schema 写明 text_max_chars 不是成品时长上限")
    ok("58 秒" in schema["text_max_chars"]["description"], "schema 说明成品超 58 秒改发文件")
    for key in ("cache_max_files", "cache_max_mb", "cache_max_age_days"):
        ok("0=不限制" in schema[key]["description"], f"schema 说明 {key} 的 0 语义")
    ok("0=关闭冷却" in schema["explicit_cooldown_seconds"]["description"],
       "schema 说明 explicit_cooldown_seconds 的 0 语义")
    ok("0=不限制" in schema["explicit_queue_limit"]["description"],
       "schema 说明 explicit_queue_limit 的 0 语义")
    ok("管理员始终允许" in schema["explicit_admin_only"]["description"],
       "schema 说明管理员始终允许")

    # README 必须同步新配置、缓存清单与时长口径
    readme = (PLUGIN / "README.md").read_text(encoding="utf-8")
    for needle in ("explicit_admin_only", "explicit_whitelist", "explicit_cooldown_seconds",
                   "explicit_queue_limit", "cache_max_files", "cache_max_mb",
                   "cache_max_age_days", "cache_manifest.json", "58 秒"):
        ok(needle in readme, f"README 说明 {needle}")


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
    def __init__(self, text="", umo="selftest:length", sender_id="", is_admin=False,
                 admin_raises=False):
        self.message_str = text
        self.unified_msg_origin = umo
        self.extra = {}
        self._sender_id = sender_id
        self._is_admin = is_admin
        self._admin_raises = admin_raises
        chain = [_MAIN_MODULE.Plain(text)] if text else []
        self.result = _LenResult(chain)

    def get_sender_id(self):
        return self._sender_id

    def is_admin(self):
        if self._admin_raises:
            raise RuntimeError("identity unavailable")
        return self._is_admin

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


@contextlib.contextmanager
def _temp_dir(name: str):
    """仓库内一次性临时目录（沿用现有测试做法，避免依赖系统 Temp 权限）。"""
    path = PLUGIN / name
    shutil.rmtree(path, ignore_errors=True)
    path.mkdir(parents=True, exist_ok=True)
    try:
        yield str(path)
    finally:
        shutil.rmtree(path, ignore_errors=True)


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


# ---------------------------------------------------------------- 显式入口限流（AUD-008）

class _ScriptClient:
    """可编排的合成客户端：返回指定 WAV、可失败、可阻塞（并发用例）。"""

    def __init__(self, wav=None, fail=False, block_event=None):
        self.calls = 0
        self.texts = []
        self.wav = wav
        self.fail = fail
        self.block_event = block_event

    async def synth(self, text, emotion, strength, allow_pause=False,
                    speed=1.0, interval_silence_ms=None):
        self.calls += 1
        self.texts.append(text)
        if self.block_event is not None:
            await self.block_event.wait()
        if self.fail:
            raise _MAIN_MODULE.TTSError("connect_error", "boom")
        return self.wav if self.wav is not None else _wav_bytes()

    async def prewarm(self):
        raise _MAIN_MODULE.TTSError("unavailable", "boom")


def _mk_plugin(module, cls, cfg_values, client):
    plugin = object.__new__(cls)
    base = {
        "emotion_enabled": False,
        "emotion_judge_enabled": False,
        "auto_tts_prob": 1.0,
        "auto_cooldown_seconds": 0,
        "auto_min_chars": 5,
        "auto_max_msg_len": 300,
    }
    base.update(cfg_values)
    plugin.cfg = C.Config(base)
    plugin._sem = asyncio.Semaphore(1)
    plugin._counter = 0
    plugin._judge_cache = {}
    plugin._cache_error = ""
    plugin.client = client
    return plugin


def test_explicit_limiter():
    """AUD-008 纯限流器：冷却（用户+会话）、成功刷新、失败退款、排队上限、GC。"""
    clock = [1000.0]
    lim = RL.RateLimiter(cooldown=90, queue_limit=0, clock=lambda: clock[0])
    lease, reason, retry = lim.acquire("p:u1", "s1")
    ok(lease is not None and reason == "" and retry == 0.0, "首次放行")
    lim.release(lease, True)
    clock[0] = 1030.0
    lease, reason, retry = lim.acquire("p:u1", "s2")
    eq(reason, "cooldown", "同用户不同会话被用户桶拦")
    ok(abs(retry - 60.0) < 1e-6, "用户桶剩余冷却 60s")
    ok(lease is None, "被拦时不返回租约")
    lease, reason, retry = lim.acquire("p:u2", "s1")
    eq(reason, "cooldown", "同会话不同用户被会话桶拦")
    ok(abs(retry - 60.0) < 1e-6, "会话桶剩余冷却 60s")
    clock[0] = 1090.0
    lease, reason, _ = lim.acquire("p:u1", "s2")
    ok(lease is not None and reason == "", "冷却到期放行")
    lim.release(lease, True)

    # 成功刷新：冷却从完成时刻起算
    clock = [2000.0]
    lim2 = RL.RateLimiter(cooldown=90, queue_limit=0, clock=lambda: clock[0])
    lease, _, _ = lim2.acquire("p:u", "s")
    clock[0] = 2050.0
    lim2.release(lease, True)
    lease, reason, retry = lim2.acquire("p:u", "s2")
    eq(reason, "cooldown", "成功后从完成时刻起算冷却")
    ok(abs(retry - 90.0) < 1e-6, "完成后冷却 90s")
    clock[0] = 2080.0
    lease, reason, retry = lim2.acquire("p:u", "s3")
    eq(reason, "cooldown", "完成后 30s 仍在冷却")
    ok(abs(retry - 60.0) < 1e-6, "完成后 30s 剩余 60s")
    clock[0] = 2140.0
    lease, reason, _ = lim2.acquire("p:u", "s3")
    ok(lease is not None and reason == "", "完成 90s 后放行")
    lim2.release(lease, True)

    # 失败退款：可立即重试
    clock = [3000.0]
    lim3 = RL.RateLimiter(cooldown=90, queue_limit=0, clock=lambda: clock[0])
    lease, _, _ = lim3.acquire("p:u", "s")
    clock[0] = 3005.0
    lim3.release(lease, False)
    lease, reason, _ = lim3.acquire("p:u", "s")
    ok(lease is not None and reason == "", "失败退款后可立即重试")
    lim3.release(lease, True)

    # 失败回滚不覆盖他人后续预占
    clock = [4000.0]
    lim4 = RL.RateLimiter(cooldown=90, queue_limit=0, clock=lambda: clock[0])
    lease_a, _, _ = lim4.acquire("p:u", "s")
    clock[0] = 4091.0
    lease_b, reason_b, _ = lim4.acquire("p:u", "s2")
    ok(lease_b is not None and reason_b == "", "冷却过后 B 可预占")
    lim4.release(lease_a, False)
    clock[0] = 4092.0
    lease_c, reason_c, _ = lim4.acquire("p:u", "s3")
    eq(reason_c, "cooldown", "A 的失败回滚不覆盖 B 的预占")
    lim4.release(lease_b, False)
    lim4.release(lease_c, False)

    # cooldown=0：不限制、不记录时间戳
    lim5 = RL.RateLimiter(cooldown=0, queue_limit=0, clock=lambda: 5000.0)
    for _ in range(3):
        lease, reason, _ = lim5.acquire("p:u", "s")
        ok(lease is not None and reason == "", "cooldown=0 连续放行")
        lim5.release(lease, True)
    eq(lim5._last_user, {}, "cooldown=0 不记录用户时间戳")
    eq(lim5._last_session, {}, "cooldown=0 不记录会话时间戳")

    # 排队上限：queue_limit=2
    lim6 = RL.RateLimiter(cooldown=0, queue_limit=2, clock=lambda: 6000.0)
    l1, r1, _ = lim6.acquire("p:a", "s")
    l2, r2, _ = lim6.acquire("p:b", "s")
    l3, r3, retry3 = lim6.acquire("p:c", "s")
    ok(l1 is not None and l2 is not None, "排队上限 2：前两条放行")
    ok(l3 is None and r3 == "queue" and retry3 == 0.0, "第三条被排队上限拒绝")
    lim6.release(l1, False)
    l4, r4, _ = lim6.acquire("p:d", "s")
    ok(l4 is not None and r4 == "", "释放后可以再入")
    lim6.release(l4, True)
    lim6.release(l2, True)
    eq(lim6._active, {}, "全部释放后在途表清空")
    # queue_limit=0：不限在途数
    lim7 = RL.RateLimiter(cooldown=0, queue_limit=0, clock=lambda: 7000.0)
    leases = [lim7.acquire(f"p:u{i}", "s")[0] for i in range(5)]
    ok(all(item is not None for item in leases), "queue_limit=0 不限在途数")
    for item in leases:
        lim7.release(item, True)
    # 两键皆空：直接放行、不占任何表
    lease, reason, retry = lim7.acquire("", "")
    ok(lease is not None and reason == "" and retry == 0.0, "两键皆空直接放行")
    lim7.release(lease, False)
    eq(lim7._active, {}, "空键租约不占在途表")
    # 只有 session 时仍按会话桶限
    lim8 = RL.RateLimiter(cooldown=90, queue_limit=0, clock=lambda: 8000.0)
    lease, _, _ = lim8.acquire("", "s-only")
    lim8.release(lease, True)
    lease, reason, retry = lim8.acquire("", "s-only")
    ok(lease is None and reason == "cooldown" and abs(retry - 90.0) < 1e-6,
       "只有会话键时仍按会话桶限")

    # GC：表超过 256 时清掉过期项
    clock = [0.0]
    lim9 = RL.RateLimiter(cooldown=10, queue_limit=0, clock=lambda: clock[0])
    for i in range(300):
        lease, _, _ = lim9.acquire(f"p:u{i}", f"s{i}")
        lim9.release(lease, True)
    ok(len(lim9._last_user) == 300, "GC 前保留 300 条")
    clock[0] = 20.0
    lease, reason, _ = lim9.acquire("p:new", "s-new")
    ok(lease is not None and reason == "", "过期后放行")
    eq(len(lim9._last_user), 1, "GC 清掉过期的用户时间戳")
    eq(len(lim9._last_session), 1, "GC 清掉过期的会话时间戳")
    lim9.release(lease, True)


def test_explicit_access_and_paths():
    """AUD-008：权限（/说+工具）、共享冷却/排队、拒绝标记、失败退款、并发准入。"""
    global _MAIN_MODULE
    module = _import_main_module()
    _MAIN_MODULE = module
    cls = module.IndexTTSPlugin
    old_dir = module.DATA_DIR
    with _temp_dir("_selftest_explicit") as tmp:
        module.DATA_DIR = Path(tmp)
        try:
            base0 = {"explicit_cooldown_seconds": 0, "explicit_queue_limit": 0}

            # 默认全员：普通成员 /说 成功
            client = _ScriptClient()
            plugin = _mk_plugin(module, cls, base0, client)
            ev = _LenEvent("/说 你好", umo="selftest:GroupMessage:100",
                           sender_id="2001", is_admin=False)
            out = asyncio.run(_collect_agen(cls.on_command(plugin, ev)))
            eq(len(out), 1, "默认全员 /说 返回一个结果")
            ok(out and out[0][0] == "chain", "默认全员 /说 产出语音链")
            payload = out[0][1]
            ok(len(payload) == 1 and isinstance(payload[0], module.Record),
               "默认 /说 返回单个 Record")
            eq(client.calls, 1, "默认全员 /说 合成一次")

            # admin_only：普通成员 /说 被拒且不合成、不占冷却
            client2 = _ScriptClient()
            plugin2 = _mk_plugin(module, cls, {
                **base0, "explicit_admin_only": True, "explicit_whitelist": ["2002"]}, client2)
            ev_deny = _LenEvent("/说 你好", umo="selftest:GroupMessage:101",
                                sender_id="2001", is_admin=False)
            out = asyncio.run(_collect_agen(cls.on_command(plugin2, ev_deny)))
            eq(out[0], ("plain", "语音指令当前仅对管理员/白名单开放。"), "/说 无权限文案")
            eq(client2.calls, 0, "无权限不合成")
            # 管理员始终允许
            ev_admin = _LenEvent("/说 管理员", umo="selftest:GroupMessage:101",
                                 sender_id="9999", is_admin=True)
            out = asyncio.run(_collect_agen(cls.on_command(plugin2, ev_admin)))
            ok(out and out[0][0] == "chain" and isinstance(out[0][1][0], module.Record),
               "管理员 /说 始终允许")
            eq(client2.calls, 1, "管理员 /说 合成一次")
            # 白名单成员允许
            ev_wl = _LenEvent("/说 白名单", umo="selftest:GroupMessage:101",
                              sender_id="2002", is_admin=False)
            out = asyncio.run(_collect_agen(cls.on_command(plugin2, ev_wl)))
            ok(out and out[0][0] == "chain", "白名单成员 /说 允许")
            eq(client2.calls, 2, "白名单成员 /说 合成一次")
            # 没 sender 的非管理员 fail-closed；is_admin 抛错按非管理员
            ev_anon = _LenEvent("/说 匿名", umo="selftest:GroupMessage:101",
                                sender_id="", is_admin=False)
            out = asyncio.run(_collect_agen(cls.on_command(plugin2, ev_anon)))
            eq(out[0], ("plain", "语音指令当前仅对管理员/白名单开放。"),
               "无 sender 的非管理员被拒（fail-closed）")
            ev_err = _LenEvent("/说 身份异常", umo="selftest:GroupMessage:101",
                               sender_id="2001", admin_raises=True)
            out = asyncio.run(_collect_agen(cls.on_command(plugin2, ev_err)))
            eq(out[0], ("plain", "语音指令当前仅对管理员/白名单开放。"),
               "is_admin 抛异常按非管理员处理")
            eq(client2.calls, 2, "被拒请求都不合成")

            # 白名单为空时仅管理员可；字符串白名单去空白后生效
            client2b = _ScriptClient()
            plugin2b = _mk_plugin(module, cls, {
                **base0, "explicit_admin_only": True, "explicit_whitelist": []}, client2b)
            ev_m = _LenEvent("/说 hi", umo="selftest:GroupMessage:102",
                             sender_id="2002", is_admin=False)
            out = asyncio.run(_collect_agen(cls.on_command(plugin2b, ev_m)))
            eq(out[0][0], "plain", "白名单为空时普通成员被拒")
            ev_a = _LenEvent("/说 hi", umo="selftest:GroupMessage:102",
                             sender_id="9999", is_admin=True)
            out = asyncio.run(_collect_agen(cls.on_command(plugin2b, ev_a)))
            ok(out and out[0][0] == "chain", "白名单为空时管理员仍可")
            plugin2c = _mk_plugin(module, cls, {
                **base0, "explicit_admin_only": True, "explicit_whitelist": " 2003 , 2004, 2003"},
                _ScriptClient())
            ev_wl2 = _LenEvent("/说 hi", umo="selftest:GroupMessage:103",
                               sender_id="2003", is_admin=False)
            out = asyncio.run(_collect_agen(cls.on_command(plugin2c, ev_wl2)))
            ok(out and out[0][0] == "chain", "白名单字符串配置去空白后匹配")

            # 工具同样受权限约束；被拒置 blocked；同事件再调不再合成
            ev_tool = _LenEvent("", umo="selftest:GroupMessage:101",
                                sender_id="2001", is_admin=False)
            got = asyncio.run(cls.aemeath_tts(plugin2, ev_tool, message="念一下"))
            eq(got, "当前没有发语音的权限，这条用文字回就好。", "工具无权限文案")
            ok(ev_tool.get_extra("_index_tts_tool_blocked") is True,
               "工具被拒置 _index_tts_tool_blocked")
            ok(not ev_tool.get_extra("_index_tts_tool_failed"), "权限拒绝不置失败标记")
            got2 = asyncio.run(cls.aemeath_tts(plugin2, ev_tool, message="再念一下"))
            eq(got2, "这一轮先不发语音了，用文字回复。", "同一事件再次调用直接短句")
            eq(client2.calls, 2, "再次调用不合成")
            ev_tool_new = _LenEvent("", umo="selftest:GroupMessage:101",
                                    sender_id="2001", is_admin=False)
            got3 = asyncio.run(cls.aemeath_tts(plugin2, ev_tool_new, message="念"))
            eq(got3, "当前没有发语音的权限，这条用文字回就好。", "新事件重新判定权限")
            # 白名单成员工具可用
            ev_tool_wl = _LenEvent("", umo="selftest:GroupMessage:104",
                                   sender_id="2002", is_admin=False)
            got4 = asyncio.run(cls.aemeath_tts(plugin2, ev_tool_wl, message="白名单念"))
            ok(isinstance(got4, tuple) and got4[0] == "chain", "白名单成员工具可用")
            eq(client2.calls, 3, "白名单工具合成一次")

            # 共享冷却：/说 成功后同会话工具被拦
            client3 = _ScriptClient()
            plugin3 = _mk_plugin(module, cls, {
                "explicit_cooldown_seconds": 90, "explicit_queue_limit": 0}, client3)
            ev_cmd = _LenEvent("/说 第一条", umo="selftest:GroupMessage:500", sender_id="3001")
            out = asyncio.run(_collect_agen(cls.on_command(plugin3, ev_cmd)))
            ok(out and out[0][0] == "chain", "/说 首条成功")
            ev_tool_cd = _LenEvent("", umo="selftest:GroupMessage:500", sender_id="3002")
            got = asyncio.run(cls.aemeath_tts(plugin3, ev_tool_cd, message="第二条"))
            ok(got.startswith("刚发过一条语音，") and "秒后再念新的" in got
               and "别再调用这个工具" in got, "同会话工具被 /说 冷却拦截")
            ok(ev_tool_cd.get_extra("_index_tts_tool_blocked") is True,
               "冷却拒绝置 blocked 标记")
            eq(client3.calls, 1, "被冷却拦的工具不合成")
            # 工具成功后 /说 被拦（共享桶）
            client4 = _ScriptClient()
            plugin4 = _mk_plugin(module, cls, {
                "explicit_cooldown_seconds": 90, "explicit_queue_limit": 0}, client4)
            ev_tool_ok = _LenEvent("", umo="selftest:GroupMessage:501", sender_id="3003")
            got = asyncio.run(cls.aemeath_tts(plugin4, ev_tool_ok, message="工具先念"))
            ok(isinstance(got, tuple) and got[0] == "chain", "工具首条成功")
            ev_cmd_cd = _LenEvent("/说 第二条", umo="selftest:GroupMessage:501", sender_id="3004")
            out = asyncio.run(_collect_agen(cls.on_command(plugin4, ev_cmd_cd)))
            eq(out[0][0], "plain", "工具成功后 /说 被冷却拦")
            ok(str(out[0][1]).startswith("刚发过一条语音，") and str(out[0][1]).endswith("秒后再试。"),
               "/说 冷却文案")
            eq(client4.calls, 1, "被冷却拦的 /说 不合成")
            # 不同用户不同会话可各自发
            ev_other = _LenEvent("/说 别人", umo="selftest:GroupMessage:502", sender_id="3005")
            out = asyncio.run(_collect_agen(cls.on_command(plugin4, ev_other)))
            ok(out and out[0][0] == "chain", "不同用户不同会话不受冷却影响")
            # 同用户不同群被用户桶拦
            ev_tool_cross = _LenEvent("", umo="selftest:GroupMessage:503", sender_id="3003")
            got = asyncio.run(cls.aemeath_tts(plugin4, ev_tool_cross, message="跨群"))
            ok(got.startswith("刚发过一条语音，") and "秒后再念新的" in got,
               "同用户不同群被用户桶拦")
            eq(client4.calls, 2, "跨群被拦不合成")

            # 失败退款：/说 失败后立即重试成功
            client5 = _ScriptClient(fail=True)
            plugin5 = _mk_plugin(module, cls, {
                "explicit_cooldown_seconds": 90, "explicit_queue_limit": 0}, client5)
            ev_fail = _LenEvent("/说 失败", umo="selftest:GroupMessage:700", sender_id="4001")
            out = asyncio.run(_collect_agen(cls.on_command(plugin5, ev_fail)))
            eq(out[0], ("plain", ER.MESSAGES["connect_error"]), "/说 失败回文字")
            eq(client5.calls, 1, "失败合成一次")
            client5.fail = False
            ev_retry = _LenEvent("/说 重试", umo="selftest:GroupMessage:700", sender_id="4001")
            out = asyncio.run(_collect_agen(cls.on_command(plugin5, ev_retry)))
            ok(out and out[0][0] == "chain", "失败退款后立即重试成功")
            eq(client5.calls, 2, "重试真的合成")
            # 工具失败退款
            client6 = _ScriptClient(fail=True)
            plugin6 = _mk_plugin(module, cls, {
                "explicit_cooldown_seconds": 90, "explicit_queue_limit": 0}, client6)
            ev_tf = _LenEvent("", umo="selftest:GroupMessage:701", sender_id="4002")
            got = asyncio.run(cls.aemeath_tts(plugin6, ev_tf, message="失败"))
            eq(got, ER.MESSAGES["connect_error"], "工具失败返回文案")
            ok(ev_tf.get_extra("_index_tts_tool_failed") is True, "工具失败置失败标记")
            client6.fail = False
            ev_tf2 = _LenEvent("", umo="selftest:GroupMessage:701", sender_id="4002")
            got = asyncio.run(cls.aemeath_tts(plugin6, ev_tf2, message="重试"))
            ok(isinstance(got, tuple) and got[0] == "chain", "工具失败退款后立即重试成功")
            eq(client6.calls, 2, "工具重试合成一次")

            # disabled：/说 与工具都给关闭文案且不占冷却
            client7 = _ScriptClient()
            plugin7 = _mk_plugin(module, cls, {**base0, "enabled": False}, client7)
            ev_dis = _LenEvent("/说 你好", umo="selftest:GroupMessage:800", sender_id="4003")
            out = asyncio.run(_collect_agen(cls.on_command(plugin7, ev_dis)))
            eq(out[0], ("plain", "语音功能当前是关闭状态。"), "关闭时 /说 文案")
            ev_dis_tool = _LenEvent("", umo="selftest:GroupMessage:800", sender_id="4003")
            got = asyncio.run(cls.aemeath_tts(plugin7, ev_dis_tool, message="你好"))
            eq(got, "语音功能当前是关闭状态。", "关闭时工具文案")
            ok(not ev_dis_tool.get_extra("_index_tts_tool_blocked"), "关闭不置 blocked 标记")
            eq(client7.calls, 0, "关闭时不合成")
            plugin7.cfg.enabled = True
            out = asyncio.run(_collect_agen(cls.on_command(plugin7, ev_dis)))
            ok(out and out[0][0] == "chain", "关闭时的 /说 拒绝不占冷却")
            got = asyncio.run(cls.aemeath_tts(plugin7, ev_dis_tool, message="你好"))
            ok(isinstance(got, tuple) and got[0] == "chain", "关闭时的工具拒绝不占冷却")
            eq(client7.calls, 2, "开启后两次都合成")

            # 超长拒绝不占限流
            client8 = _ScriptClient()
            plugin8 = _mk_plugin(module, cls, {**base0, "text_max_chars": 10}, client8)
            ev_tl = _LenEvent("", umo="selftest:GroupMessage:801", sender_id="4004")
            got = asyncio.run(cls.aemeath_tts(plugin8, ev_tl, message="字" * 11))
            ok(got.startswith("太长了，没念"), "工具超长拒绝")
            ok(not ev_tl.get_extra("_index_tts_tool_blocked"), "超长拒绝不置 blocked 标记")
            eq(client8.calls, 0, "超长不合成")
            ev_tl2 = _LenEvent("/说 你好", umo="selftest:GroupMessage:801", sender_id="4004")
            out = asyncio.run(_collect_agen(cls.on_command(plugin8, ev_tl2)))
            ok(out and out[0][0] == "chain", "超长拒绝不占冷却（随后 /说 可发）")
            eq(client8.calls, 1, "随后 /说 合成一次")

            # 并发：cooldown=0, queue_limit=1 → 一个成功一个排队拒绝
            async def run_queue():
                block = asyncio.Event()
                cl = _ScriptClient(block_event=block)
                p = _mk_plugin(module, cls, {
                    "explicit_cooldown_seconds": 0, "explicit_queue_limit": 1}, cl)
                ev1 = _LenEvent("/说 第一条", umo="selftest:GroupMessage:900", sender_id="5001")
                ev2 = _LenEvent("/说 第二条", umo="selftest:GroupMessage:900", sender_id="5002")

                async def collect(e):
                    return [x async for x in cls.on_command(p, e)]

                t1 = asyncio.create_task(collect(ev1))
                await asyncio.sleep(0.02)
                out2 = await collect(ev2)
                eq(out2[0], ("plain", "这个会话排队的语音太多了，稍后再试。"),
                   "并发第二条被排队上限拒绝")
                block.set()
                out1 = await t1
                ok(out1 and out1[0][0] == "chain", "并发第一条成功")
                eq(cl.calls, 1, "排队拒绝不合成")
                ev3 = _LenEvent("/说 第三条", umo="selftest:GroupMessage:900", sender_id="5003")
                out3 = await collect(ev3)
                ok(out3 and out3[0][0] == "chain", "释放后可再入")

            asyncio.run(run_queue())

            # 并发：cooldown=90, queue_limit=2，慢 client → 第二个被冷却拒绝（预占原子性）
            async def run_preempt():
                block = asyncio.Event()
                cl = _ScriptClient(block_event=block)
                p = _mk_plugin(module, cls, {
                    "explicit_cooldown_seconds": 90, "explicit_queue_limit": 2}, cl)
                ev1 = _LenEvent("/说 第一条", umo="selftest:GroupMessage:901", sender_id="5004")
                ev2 = _LenEvent("/说 第二条", umo="selftest:GroupMessage:901", sender_id="5005")

                async def collect(e):
                    return [x async for x in cls.on_command(p, e)]

                t1 = asyncio.create_task(collect(ev1))
                await asyncio.sleep(0.02)
                out2 = await collect(ev2)
                eq(out2[0][0], "plain", "第二条被冷却拒绝（不是排队）")
                text2 = str(out2[0][1])
                ok(text2.startswith("刚发过一条语音，") and text2.endswith("秒后再试。")
                   and "排队" not in text2, "预占后立即冷却（文案不是排队）")
                block.set()
                out1 = await t1
                ok(out1 and out1[0][0] == "chain", "第一条最终成功")
                eq(cl.calls, 1, "冷却拒绝不合成")

            asyncio.run(run_preempt())
        finally:
            module.DATA_DIR = old_dir


# ---------------------------------------------------------------- 语音时长与 File 回退（AUD-120）

def _wav_of_seconds(seconds: float, rate: int = 1000) -> bytes:
    buf = io.BytesIO()
    frames = int(round(seconds * rate))
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * frames)
    return buf.getvalue()


def test_voice_duration_and_note():
    eq(AU.VOICE_MAX_SECONDS, 58.0, "语音条阈值固定 58s")
    for sec in (0.5, 1.0, 58.0, 58.1):
        got = AU.wav_duration_seconds(_wav_of_seconds(sec))
        ok(got is not None and abs(got - sec) <= 1e-6,
           f"WAV {sec}s 时长读取精确（got={got!r}）")
    got58 = AU.wav_duration_seconds(_wav_of_seconds(58.0))
    ok(got58 is not None and got58 <= AU.VOICE_MAX_SECONDS, "58.0s 恰好可发语音条")
    got581 = AU.wav_duration_seconds(_wav_of_seconds(58.1))
    ok(got581 is not None and got581 > AU.VOICE_MAX_SECONDS, "58.1s 超过阈值")
    eq(AU.wav_duration_seconds(b"not a wav"), None, "非 RIFF 返回 None")
    eq(AU.wav_duration_seconds(b""), None, "空字节返回 None")
    eq(AU.wav_duration_seconds(b"RIFF" + (4).to_bytes(4, "little") + b"WEBP" + b"\x00" * 32),
       None, "RIFF/WEBP 非 WAV 返回 None")
    good = _wav_of_seconds(1.0)
    eq(AU.wav_duration_seconds(good[:20]), None, "截断头返回 None")
    eq(AU.wav_duration_seconds(good[:44]), None, "只有头部没有数据返回 None")
    eq(AU.wav_duration_seconds(good[:-10]), None, "数据截断返回 None")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(1000)
        w.writeframes(b"")
    eq(AU.wav_duration_seconds(buf.getvalue()), None, "0 帧返回 None")

    note = AU.file_fallback_note(65.4)
    ok("约 65 秒" in note and "58 秒" in note and "改发音频文件" in note,
       "超限说明含时长、阈值与改发文件")
    note_none = AU.file_fallback_note(None)
    ok("无法确认时长" in note_none and "改发音频文件" in note_none,
       "量不出时长的说明")
    ok("超过语音条 58 秒上限" in AU.file_fallback_note(58.1)
       and "改发音频文件" in AU.file_fallback_note(58.1), "刚过阈值也说明上限与改发文件")


def test_voice_file_fallback_paths():
    """AUD-120：<=58s 发 Record；>58s 或量不出时长 → [Plain(说明), File]（三条入口）。"""
    global _MAIN_MODULE
    module = _import_main_module()
    _MAIN_MODULE = module
    cls = module.IndexTTSPlugin
    old_dir = module.DATA_DIR
    with _temp_dir("_selftest_voice") as tmp:
        root = Path(tmp)
        module.DATA_DIR = root
        try:
            def mk(wav, **extra):
                cfg = {
                    "explicit_cooldown_seconds": 0, "explicit_queue_limit": 0,
                    "emotion_enabled": False, "emotion_judge_enabled": False,
                    "auto_tts_prob": 1.0, "auto_cooldown_seconds": 0,
                    "auto_min_chars": 5, "auto_max_msg_len": 300,
                }
                cfg.update(extra)
                plugin = object.__new__(cls)
                plugin.cfg = C.Config(cfg)
                plugin._sem = asyncio.Semaphore(1)
                plugin._counter = 0
                plugin._judge_cache = {}
                plugin._cache_error = ""
                plugin.client = _ScriptClient(wav=wav)
                return plugin

            # 1) 短音频（<=58s）：三条入口都发 Record
            p_short = mk(_wav_of_seconds(0.1))
            ev_cmd = _LenEvent("/说 你好", umo="selftest:Voice:1", sender_id="7001")
            out = asyncio.run(_collect_agen(cls.on_command(p_short, ev_cmd)))
            ok(out and out[0][0] == "chain" and len(out[0][1]) == 1
               and isinstance(out[0][1][0], module.Record),
               "短语音 /说 发单个 Record")
            ev_tool = _LenEvent("", umo="selftest:Voice:2", sender_id="7002")
            got = asyncio.run(cls.aemeath_tts(p_short, ev_tool, message="你好"))
            ok(isinstance(got, tuple) and got[0] == "chain" and len(got[1]) == 1
               and isinstance(got[1][0], module.Record), "短语音 工具 发单个 Record")
            ev_auto = _LenEvent("今天天气真不错，我们出去走走吧。", umo="selftest:Voice:3")
            asyncio.run(cls.on_decorating_result(p_short, ev_auto))
            chain_auto = ev_auto.result.chain
            ok(len(chain_auto) == 1 and isinstance(chain_auto[0], module.Record),
               "短语音 自动朗读 发单个 Record")
            eq(len(list(root.glob("tts_*.wav"))), 3, "三条入口各写一个缓存 WAV")

            # 2) 边界：58.0s 是语音条，58.1s 改发文件
            p_edge = mk(_wav_of_seconds(58.0))
            ev_edge = _LenEvent("/说 刚好五十八秒", umo="selftest:Voice:4", sender_id="7003")
            out = asyncio.run(_collect_agen(cls.on_command(p_edge, ev_edge)))
            ok(out and out[0][0] == "chain" and len(out[0][1]) == 1
               and isinstance(out[0][1][0], module.Record), "58.0s 仍发语音条")
            p_edge.client.wav = _wav_of_seconds(58.1)
            ev_edge2 = _LenEvent("/说 稍微超过", umo="selftest:Voice:4", sender_id="7003")
            out = asyncio.run(_collect_agen(cls.on_command(p_edge, ev_edge2)))
            ok(len(out[0][1]) == 2 and isinstance(out[0][1][0], module.Plain)
               and isinstance(out[0][1][1], module.File), "58.1s 改发文件（说明 + File）")

            # 3) 超 58s（70s）：三条入口都发 [Plain(说明), File]，缓存仍保存整段 WAV
            root_long = root / "long"
            root_long.mkdir()
            module.DATA_DIR = root_long
            long_wav = _wav_of_seconds(70.0)
            p_long = mk(long_wav)
            ev_cmd = _LenEvent("/说 很长的内容", umo="selftest:Voice:10", sender_id="7010")
            out = asyncio.run(_collect_agen(cls.on_command(p_long, ev_cmd)))
            eq(len(out), 1, "超长 /说 仍只返回一个结果")
            payload = out[0][1]
            eq(len(payload), 2, "超长 /说 返回两个组件")
            ok(isinstance(payload[0], module.Plain) and isinstance(payload[1], module.File),
               "超长 /说 组件为 Plain+File")
            ok("约 70 秒" in payload[0].text and "58 秒" in payload[0].text
               and "改发音频文件" in payload[0].text, "超长 /说 说明含时长与原因")
            f = payload[1]
            ok(f.name.endswith(".wav"), "超长 /说 File 名称")
            ok(Path(f.file_).is_file() and Path(f.file_).parent == root_long,
               "超长 /说 File 指向缓存文件")
            d = AU.wav_duration_seconds(Path(f.file_).read_bytes())
            ok(d is not None and abs(d - 70.0) <= 1e-6, "超长 /说 缓存保存整段 70s WAV")
            # 工具
            ev_tool = _LenEvent("", umo="selftest:Voice:11", sender_id="7011")
            got = asyncio.run(cls.aemeath_tts(p_long, ev_tool, message="很长的内容"))
            ok(isinstance(got, tuple) and got[0] == "chain", "超长 工具 返回链结果")
            payload = got[1]
            ok(len(payload) == 2 and isinstance(payload[0], module.Plain)
               and isinstance(payload[1], module.File), "超长 工具 组件为 Plain+File")
            ok("约 70 秒" in payload[0].text, "超长 工具 说明含时长")
            ok(not ev_tool.get_extra("_index_tts_tool_failed"), "超长改发文件不算失败")
            ok(not ev_tool.get_extra("_index_tts_tool_blocked"), "超长改发文件不算被拒")
            # 自动
            ev_auto = _LenEvent("今天天气真不错，我们出去走走吧。", umo="selftest:Voice:12")
            asyncio.run(cls.on_decorating_result(p_long, ev_auto))
            chain = ev_auto.result.chain
            ok(len(chain) == 2 and isinstance(chain[0], module.Plain)
               and isinstance(chain[1], module.File), "超长 自动 组件为 Plain+File")
            ok("约 70 秒" in chain[0].text, "超长 自动 也带说明")
            ok(ev_auto.get_extra("_index_tts_spoken") is True, "超长 自动 标记已出声")
            files = sorted(root_long.glob("tts_*.wav"))
            eq(len(files), 3, "超长三条入口各缓存一个 WAV")
            for path in files:
                dur = AU.wav_duration_seconds(path.read_bytes())
                ok(dur is not None and abs(dur - 70.0) <= 1e-6,
                   f"缓存里的超长 WAV 是完整 70s 整段（{path.name}）")

            # 4) 量不出时长：三条入口都发 [Plain(无法确认时长), File]，缓存原字节
            root_bad = root / "bad"
            root_bad.mkdir()
            module.DATA_DIR = root_bad
            p_bad = mk(b"RIFF" + b"\x00" * 32)
            ev_bad = _LenEvent("/说 坏音频", umo="selftest:Voice:20", sender_id="7020")
            out = asyncio.run(_collect_agen(cls.on_command(p_bad, ev_bad)))
            payload = out[0][1]
            ok(len(payload) == 2 and isinstance(payload[0], module.Plain)
               and isinstance(payload[1], module.File), "量不出时长 /说 改发文件")
            ok("无法确认时长" in payload[0].text and "改发音频文件" in payload[0].text,
               "量不出时长 /说 说明")
            eq((root_bad / payload[1].name).read_bytes(), b"RIFF" + b"\x00" * 32,
               "量不出时长仍按原字节缓存")
            p_bad.client.wav = _wav_of_seconds(1.0)[:60]
            ev_tool = _LenEvent("", umo="selftest:Voice:21", sender_id="7021")
            got = asyncio.run(cls.aemeath_tts(p_bad, ev_tool, message="截断音频"))
            ok(len(got[1]) == 2 and isinstance(got[1][0], module.Plain)
               and isinstance(got[1][1], module.File), "截断 WAV 工具改发文件")
            ok("无法确认时长" in got[1][0].text, "截断 WAV 说明无法确认时长")
            p_bad.client.wav = b"not-a-wav"
            ev_auto = _LenEvent("今天天气真不错，我们出去走走吧。", umo="selftest:Voice:22")
            asyncio.run(cls.on_decorating_result(p_bad, ev_auto))
            ok(len(ev_auto.result.chain) == 2
               and isinstance(ev_auto.result.chain[0], module.Plain)
               and isinstance(ev_auto.result.chain[1], module.File),
               "非 WAV 自动路径改发文件")
            ok("无法确认时长" in ev_auto.result.chain[0].text, "非 WAV 自动说明无法确认时长")
        finally:
            module.DATA_DIR = old_dir


# ---------------------------------------------------------------- 缓存保留策略（AUD-011）

def test_cache_limits():
    """prune_cache/cache_stats 纯函数：只碰 tts_*.wav、年龄/个数/字节、保护与失败计数。"""
    now = time.time()
    with _temp_dir("_selftest_cache") as tmp:
        base = Path(tmp)
        missing = base / "missing"
        eq(CA.cache_stats(missing)["files"], 0, "缺失目录统计 files=0")
        eq(CA.cache_stats(missing)["bytes"], 0, "缺失目录统计 bytes=0")
        eq(CA.prune_cache(missing, max_files=1, max_mb=1, max_age_days=1)["deleted"], 0,
           "缺失目录 prune 不抛、不删")

        # 只统计/删除 tts_*.wav；其他文件一律不动
        d0 = base / "only"
        d0.mkdir()
        (d0 / "tts_a.wav").write_bytes(b"aaaa")
        (d0 / "keep.txt").write_bytes(b"keep")
        (d0 / "cache_manifest.json").write_text("{}", encoding="utf-8")
        (d0 / "cache_manifest.json.bad-20260101-000000").write_text("bad", encoding="utf-8")
        (d0 / ".cache_manifest.json.tmp-1-2").write_bytes(b"tmp")
        sub = d0 / "sub"
        sub.mkdir()
        (sub / "tts_sub.wav").write_bytes(b"xxxxxxxx")
        st = CA.prune_cache(d0, max_files=0, max_mb=0.000001, max_age_days=1,
                            now=now + 40 * 86400, min_age_seconds=0)
        eq(st["deleted"], 1, "只删 tts_*.wav")
        ok(not (d0 / "tts_a.wav").exists(), "顶层 tts_*.wav 被删")
        ok((d0 / "keep.txt").is_file(), "keep.txt 不动")
        ok((d0 / "cache_manifest.json").is_file(), "清单不动")
        ok((d0 / "cache_manifest.json.bad-20260101-000000").is_file(), ".bad-* 不动")
        ok((d0 / ".cache_manifest.json.tmp-1-2").is_file(), "清单临时文件不动")
        ok((sub / "tts_sub.wav").is_file(), "子目录不参与统计/清理")
        cs0 = CA.cache_stats(d0, max_files=5, max_mb=6, max_age_days=7)
        eq(cs0["files"], 0, "只统计顶层 tts_*.wav（子目录不算）")
        eq(cs0["max_files"], 5, "cache_stats 透传 max_files")
        eq(cs0["max_mb"], 6, "cache_stats 透传 max_mb")
        eq(cs0["max_age_days"], 7, "cache_stats 透传 max_age_days")

        # 年龄：8 天删、6 天与现在保留；0=不限
        d1 = base / "age"
        d1.mkdir()
        p_old = d1 / "tts_old.wav"
        p_old.write_bytes(b"1" * 10)
        p_mid = d1 / "tts_mid.wav"
        p_mid.write_bytes(b"2" * 10)
        p_now = d1 / "tts_now.wav"
        p_now.write_bytes(b"3" * 10)
        os.utime(p_old, (now - 8 * 86400, now - 8 * 86400))
        os.utime(p_mid, (now - 6 * 86400, now - 6 * 86400))
        os.utime(p_now, (now, now))
        st = CA.prune_cache(d1, max_age_days=7, now=now, min_age_seconds=0)
        eq(st["deleted"], 1, "年龄超限删 1 个")
        ok(not p_old.exists(), "8 天前的被删")
        ok(p_mid.exists() and p_now.exists(), "7 天内保留")
        eq(st["files"], 2, "年龄清理后 files=2")
        eq(st["bytes"], 20, "年龄清理后 bytes=20")
        eq(st["freed_bytes"], 10, "freed_bytes 正确")
        st = CA.prune_cache(d1, max_age_days=0, now=now, min_age_seconds=0)
        eq(st["deleted"], 0, "max_age_days=0 不按年龄删")
        eq(st["files"], 2, "0 语义下文件保留")

        # 个数：5 → max_files=3 删最旧 2 个；0=不限
        d2 = base / "count"
        d2.mkdir()
        paths = []
        for i in range(5):
            p = d2 / f"tts_{i}.wav"
            p.write_bytes(bytes([i]) * 10)
            os.utime(p, (now - (10 - i), now - (10 - i)))
            paths.append(p)
        st = CA.prune_cache(d2, max_files=3, now=now, min_age_seconds=0)
        eq(st["deleted"], 2, "max_files 超限删 2 个")
        ok(not paths[0].exists() and not paths[1].exists(), "最旧 2 个被删")
        ok(paths[2].exists() and paths[4].exists(), "较新 3 个保留")
        eq(st["files"], 3, "个数清理后 files=3")
        eq(st["bytes"], 30, "个数清理后 bytes=30")
        st = CA.prune_cache(d2, max_files=0, now=now, min_age_seconds=0)
        eq(st["deleted"], 0, "max_files=0 不限")

        # 字节：max_mb 传浮点 0.00001 ≈ 10.49B；3×10B 删到 ≤ 上限
        d3 = base / "bytes"
        d3.mkdir()
        bpaths = []
        for i in range(3):
            p = d3 / f"tts_b{i}.wav"
            p.write_bytes(b"x" * 10)
            os.utime(p, (now - (10 - i), now - (10 - i)))
            bpaths.append(p)
        limit = 0.00001 * 1048576
        st = CA.prune_cache(d3, max_mb=0.00001, now=now, min_age_seconds=0)
        eq(st["deleted"], 2, "字节超限删到上限内")
        eq(st["files"], 1, "剩 1 个 10B 文件")
        eq(st["bytes"], 10, "最终字节 10")
        ok(bpaths[2].exists() and not bpaths[0].exists() and not bpaths[1].exists(),
           "字节清理保留最新、删最旧")
        ok(st["bytes"] <= limit, "最终字节 ≤ 上限")
        st = CA.prune_cache(d3, max_mb=0, now=now, min_age_seconds=0)
        eq(st["deleted"], 0, "max_mb=0 不限")

        # 保护：10 分钟内的 fresh 与显式 protect 都不删
        d4 = base / "protect"
        d4.mkdir()
        f_old = d4 / "tts_old.wav"
        f_old.write_bytes(b"o" * 10)
        os.utime(f_old, (now - 1000, now - 1000))
        f_prot = d4 / "tts_prot.wav"
        f_prot.write_bytes(b"p" * 10)
        os.utime(f_prot, (now - 500, now - 500))
        f_new = d4 / "tts_new.wav"
        f_new.write_bytes(b"n" * 10)
        os.utime(f_new, (now - 10, now - 10))
        st = CA.prune_cache(d4, max_files=1, now=now, min_age_seconds=600, protect=(f_prot,))
        eq(st["deleted"], 1, "只删未受保护的最旧文件")
        ok(not f_old.exists(), "旧且未受保护的被删")
        ok(f_new.exists() and f_prot.exists(), "fresh 与 protect 的文件保留")
        eq(st["files"], 2, "受保护超过上限时暂不删")
        eq(st["skipped_protected"], 2, "skipped_protected 记录受保护跳过数")
        # 仅 fresh：超限也不删
        d5 = base / "fresh"
        d5.mkdir()
        g1 = d5 / "tts_g1.wav"
        g1.write_bytes(b"1")
        g2 = d5 / "tts_g2.wav"
        g2.write_bytes(b"2")
        os.utime(g1, (now - 20, now - 20))
        os.utime(g2, (now - 10, now - 10))
        st = CA.prune_cache(d5, max_files=1, now=now, min_age_seconds=600)
        eq(st["deleted"], 0, "10 分钟内新文件即使超限也不删")
        eq(st["files"], 2, "fresh 文件全保留")
        ok(st["skipped_protected"] >= 1, "fresh 跳过计数")

        # 组合：年龄先删，余下再按个数
        d6 = base / "combo"
        d6.mkdir()
        combo = []
        for i, age in enumerate((8 * 86400, 5000, 4000, 3000)):
            p = d6 / f"tts_c{i}.wav"
            p.write_bytes(b"c" * 10)
            os.utime(p, (now - age, now - age))
            combo.append(p)
        st = CA.prune_cache(d6, max_age_days=7, max_files=2, now=now, min_age_seconds=0)
        eq(st["deleted"], 2, "年龄+个数组合共删 2 个")
        ok(not combo[0].exists() and not combo[1].exists(), "8 天文件与最旧旧文件被删")
        ok(combo[2].exists() and combo[3].exists(), "较新 2 个保留")
        eq(st["files"], 2, "组合清理后 files=2")

        # unlink 失败：计 failed、不抛、其余继续
        d7 = base / "fail"
        d7.mkdir()
        f1 = d7 / "tts_1.wav"
        f2 = d7 / "tts_2.wav"
        f3 = d7 / "tts_3.wav"
        for p, age in ((f1, 100), (f2, 50), (f3, 10)):
            p.write_bytes(b"x" * 10)
            os.utime(p, (now - age, now - age))
        orig_unlink = Path.unlink
        state = {"hit": 0}

        def flaky_unlink(self, *args, **kwargs):
            if self.name == "tts_1.wav" and state["hit"] == 0:
                state["hit"] += 1
                raise OSError("模拟文件被占用")
            return orig_unlink(self, *args, **kwargs)

        Path.unlink = flaky_unlink
        try:
            st = CA.prune_cache(d7, max_files=1, now=now, min_age_seconds=0)
        finally:
            Path.unlink = orig_unlink
        eq(st["failed"], 1, "unlink 失败计数 1")
        eq(st["deleted"], 2, "其余文件继续删")
        ok(f1.exists(), "删除失败的文件保留（下轮重试）")
        ok(not f2.exists() and not f3.exists(), "其余超限文件已删")
        eq(st["files"], 1, "最终统计只算实际剩余")

        # cache_stats：删除后数字更新
        cs = CA.cache_stats(d2, max_files=3, max_mb=5, max_age_days=7)
        eq(cs["files"], 3, "cache_stats files=3")
        eq(cs["bytes"], 30, "cache_stats bytes=30")
        eq(cs["max_files"], 3, "cache_stats max_files 透传")
        CA.prune_cache(d2, max_files=2, now=now, min_age_seconds=0)
        eq(CA.cache_stats(d2)["files"], 2, "删除后统计 files 更新")
        eq(CA.cache_stats(d2)["bytes"], 20, "删除后统计 bytes 更新")


def test_cache_manifest():
    """AUD-005：清单 v1 读取/迁移/隔离/fail-closed 与原子写。"""
    good_payload = {
        "schema_version": CA.CACHE_SCHEMA_VERSION,
        "owner": CA.CACHE_OWNER,
        "kind": CA.CACHE_KIND,
    }
    with _temp_dir("_selftest_manifest") as tmp:
        base = Path(tmp)
        # migrate_manifest 纯函数
        src = {}
        out = CA.migrate_manifest(src, 0)
        eq(out, good_payload, "v0→v1 建档内容")
        eq(src, {}, "migrate_manifest 不改入参")
        eq(CA.migrate_manifest({}, 0), good_payload, "v0→v1 幂等")
        eq(set(CA.migrate_manifest({"legacy": 1}, 0)), {"schema_version", "owner", "kind"},
           "v0→v1 只输出当前版本元数据")
        old_ver, old_migs = CA.CACHE_SCHEMA_VERSION, dict(CA.MIGRATIONS)
        try:
            CA.CACHE_SCHEMA_VERSION = 2
            CA.MIGRATIONS[1] = lambda d: {**d, "extra": 1}
            v1 = {"schema_version": 1, "owner": CA.CACHE_OWNER, "kind": CA.CACHE_KIND}
            out2 = CA.migrate_manifest(v1, 1)
            eq(out2["schema_version"], 2, "链式迁移到 v2")
            eq(out2["extra"], 1, "注册的迁移步骤生效")
            eq(out2["owner"], CA.CACHE_OWNER, "迁移强制 owner")
            eq(out2["kind"], CA.CACHE_KIND, "迁移强制 kind")
            eq(v1["schema_version"], 1, "链式迁移不改入参")
            CA.MIGRATIONS.pop(1)
            try:
                CA.migrate_manifest(v1, 1)
                ok(False, "缺迁移步骤应抛错")
            except CA.ManifestMigrationError:
                ok(True, "缺迁移步骤抛 ManifestMigrationError")

            def _boom(_data):
                raise RuntimeError("boom")

            CA.MIGRATIONS[1] = _boom
            try:
                CA.migrate_manifest(v1, 1)
                ok(False, "迁移步骤抛错应转异常")
            except CA.ManifestMigrationError:
                ok(True, "迁移步骤抛错抛 ManifestMigrationError")
            CA.MIGRATIONS[1] = lambda d: ["bad"]
            try:
                CA.migrate_manifest(v1, 1)
                ok(False, "迁移返回非 dict 应抛错")
            except CA.ManifestMigrationError:
                ok(True, "迁移返回非 dict 抛 ManifestMigrationError")
            try:
                CA.migrate_manifest({"schema_version": 3}, 3)
                ok(False, "from_version 高于当前不应迁移")
            except CA.ManifestMigrationError:
                ok(True, "from_version 高于当前不迁移")
        finally:
            CA.CACHE_SCHEMA_VERSION = old_ver
            CA.MIGRATIONS.clear()
            CA.MIGRATIONS.update(old_migs)

        # read_manifest
        missing_dir = base / "missing"
        missing_dir.mkdir()
        eq(CA.read_manifest(missing_dir), ("missing", None), "缺失 → missing")
        ok_dir = base / "ok"
        ok_dir.mkdir()
        CA.write_manifest_atomic(ok_dir, good_payload)
        status, data = CA.read_manifest(ok_dir)
        eq(status, "ok", "合法 v1 → ok")
        eq(data, good_payload, "读取数据一致")
        text = (ok_dir / CA.MANIFEST_NAME).read_text(encoding="utf-8")
        ok(text.endswith("\n"), "清单以换行结尾")
        ok(len(text.encode("utf-8")) < 200, "清单小于 200B")
        eq(list(ok_dir.glob("*.tmp-*")), [], "原子写不残留临时文件")

        newer_dir = base / "newer"
        newer_dir.mkdir()
        newer_payload = {**good_payload, "schema_version": 2}
        (newer_dir / CA.MANIFEST_NAME).write_text(json.dumps(newer_payload), encoding="utf-8")
        before = (newer_dir / CA.MANIFEST_NAME).read_bytes()
        eq(CA.read_manifest(newer_dir), ("newer", newer_payload), "更高版本 → newer")
        eq((newer_dir / CA.MANIFEST_NAME).read_bytes(), before, "newer 不写不删")
        eq(list(newer_dir.glob("cache_manifest.json.bad-*")), [], "newer 不隔离")

        bad_cases = {
            "坏 JSON": "{not json",
            "顶层列表": "[]",
            "版本是字符串": json.dumps({**good_payload, "schema_version": "1"}),
            "版本是 bool": json.dumps({**good_payload, "schema_version": True}),
            "版本是 0": json.dumps({**good_payload, "schema_version": 0}),
            "缺 owner": json.dumps({"schema_version": 1, "kind": CA.CACHE_KIND}),
            "owner 不符": json.dumps({**good_payload, "owner": "other"}),
            "kind 不符": json.dumps({**good_payload, "kind": "other"}),
        }
        for index, (label, content) in enumerate(bad_cases.items()):
            d = base / f"bad{index}"
            d.mkdir()
            (d / CA.MANIFEST_NAME).write_text(content, encoding="utf-8")
            eq(CA.read_manifest(d), ("corrupt", None), f"损坏：{label} → corrupt")
            ok(not (d / CA.MANIFEST_NAME).exists(), f"损坏：{label} 原文件被隔离")
            ok(len(list(d.glob("cache_manifest.json.bad-*"))) == 1,
               f"损坏：{label} 生成 .bad-*")

        mig_dir = base / "migfail"
        mig_dir.mkdir()
        (mig_dir / CA.MANIFEST_NAME).write_text(json.dumps(good_payload), encoding="utf-8")
        old_ver, old_migs = CA.CACHE_SCHEMA_VERSION, dict(CA.MIGRATIONS)
        try:
            CA.CACHE_SCHEMA_VERSION = 2
            CA.MIGRATIONS.pop(1, None)
            eq(CA.read_manifest(mig_dir), ("migrate_failed", None), "缺步骤 → migrate_failed")
            ok((mig_dir / CA.MANIFEST_NAME).exists(), "迁移失败保留原清单")
            eq(list(mig_dir.glob("cache_manifest.json.bad-*")), [], "迁移失败不隔离")
        finally:
            CA.CACHE_SCHEMA_VERSION = old_ver
            CA.MIGRATIONS.clear()
            CA.MIGRATIONS.update(old_migs)

        dir_case = base / "isdir"
        (dir_case / CA.MANIFEST_NAME).mkdir(parents=True)
        eq(CA.read_manifest(dir_case), ("unreadable", None), "读失败（是目录）→ unreadable")

        qf_dir = base / "quarantine_fail"
        qf_dir.mkdir()
        (qf_dir / CA.MANIFEST_NAME).write_text("{bad", encoding="utf-8")
        orig_q = CA._quarantine

        def _q_fail(_path):
            raise OSError("模拟占用")

        CA._quarantine = _q_fail
        try:
            eq(CA.read_manifest(qf_dir), ("unreadable", None), "隔离失败 → unreadable")
        finally:
            CA._quarantine = orig_q
        ok((qf_dir / CA.MANIFEST_NAME).exists(), "隔离失败保留原文件")

        # ensure_manifest
        ens = base / "ensure"
        ens.mkdir()
        old_wav = ens / "tts_old.wav"
        old_wav.write_bytes(b"old-wav")
        status, detail = CA.ensure_manifest(ens)
        eq(status, "created", "missing → created")
        ok(bool(detail), "created 返回说明")
        eq(json.loads((ens / CA.MANIFEST_NAME).read_text(encoding="utf-8")), good_payload,
           "新清单内容为 v1（无 entries）")
        eq(old_wav.read_bytes(), b"old-wav", "补清单保留旧 WAV")
        write_calls = {"n": 0}
        real_write = CA.write_manifest_atomic

        def _counting_write(directory, payload):
            write_calls["n"] += 1
            return real_write(directory, payload)

        CA.write_manifest_atomic = _counting_write
        try:
            status, _ = CA.ensure_manifest(ens)
        finally:
            CA.write_manifest_atomic = real_write
        eq(status, "ok", "再次检查 → ok")
        eq(write_calls["n"], 0, "ok 时不重写清单")

        qd = base / "quarantined"
        qd.mkdir()
        (qd / CA.MANIFEST_NAME).write_text("[]", encoding="utf-8")
        (qd / "tts_keep.wav").write_bytes(b"wav")
        status, detail = CA.ensure_manifest(qd)
        eq(status, "quarantined", "损坏 → quarantined")
        ok(len(list(qd.glob("cache_manifest.json.bad-*"))) == 1, "隔离件存在")
        eq(json.loads((qd / CA.MANIFEST_NAME).read_text(encoding="utf-8"))["schema_version"], 1,
           "隔离后重建 v1")
        eq((qd / "tts_keep.wav").read_bytes(), b"wav", "隔离重建不动 WAV")

        nd = base / "ensure_newer"
        nd.mkdir()
        npayload = {**good_payload, "schema_version": 2}
        (nd / CA.MANIFEST_NAME).write_text(json.dumps(npayload), encoding="utf-8")
        (nd / "tts_newer.wav").write_bytes(b"w")
        before = (nd / CA.MANIFEST_NAME).read_bytes()
        status, detail = CA.ensure_manifest(nd)
        eq(status, "newer", "更高版本 → newer")
        ok(detail.startswith("cache_schema_newer:"), "detail 以 cache_schema_newer 开头")
        ok("移走" in detail and "重载" in detail, "detail 含恢复提示")
        eq((nd / CA.MANIFEST_NAME).read_bytes(), before, "newer 不改写清单")
        eq((nd / "tts_newer.wav").read_bytes(), b"w", "newer 不动 WAV")

        # 迁移链：模拟当前 v2，磁盘 v1 → migrated 写回 v2
        md = base / "migrate"
        md.mkdir()
        (md / CA.MANIFEST_NAME).write_text(json.dumps(good_payload), encoding="utf-8")
        (md / "tts_m.wav").write_bytes(b"m")
        old_ver, old_migs = CA.CACHE_SCHEMA_VERSION, dict(CA.MIGRATIONS)
        try:
            CA.CACHE_SCHEMA_VERSION = 2
            CA.MIGRATIONS[1] = lambda d: {**d, "extra": 1}
            status, _detail = CA.ensure_manifest(md)
            eq(status, "migrated", "旧版本 → migrated")
            stored = json.loads((md / CA.MANIFEST_NAME).read_text(encoding="utf-8"))
            eq(stored["schema_version"], 2, "写回当前版本 2")
            eq(stored["extra"], 1, "迁移步骤结果写回")
            eq(stored["owner"], CA.CACHE_OWNER, "迁移后 owner 保留")
            eq(stored["kind"], CA.CACHE_KIND, "迁移后 kind 保留")
            eq((md / "tts_m.wav").read_bytes(), b"m", "迁移不动 WAV")
        finally:
            CA.CACHE_SCHEMA_VERSION = old_ver
            CA.MIGRATIONS.clear()
            CA.MIGRATIONS.update(old_migs)

        # 迁移失败：fail-closed，原清单不动
        mf = base / "migrate_failed_ensure"
        mf.mkdir()
        (mf / CA.MANIFEST_NAME).write_text(json.dumps(good_payload), encoding="utf-8")
        before = (mf / CA.MANIFEST_NAME).read_bytes()
        old_ver, old_migs = CA.CACHE_SCHEMA_VERSION, dict(CA.MIGRATIONS)
        try:
            CA.CACHE_SCHEMA_VERSION = 2
            CA.MIGRATIONS.pop(1, None)
            status, detail = CA.ensure_manifest(mf)
            eq(status, "failed", "迁移失败 → failed")
            ok(detail.startswith("cache_manifest_error:"), "迁移失败 detail 前缀")
            eq((mf / CA.MANIFEST_NAME).read_bytes(), before, "迁移失败原清单不动")
            eq(list(mf.glob("cache_manifest.json.bad-*")), [], "迁移失败不隔离原清单")
        finally:
            CA.CACHE_SCHEMA_VERSION = old_ver
            CA.MIGRATIONS.clear()
            CA.MIGRATIONS.update(old_migs)

        # 读取/隔离失败 → failed（fail-closed）
        fd = base / "read_failed_ensure"
        fd.mkdir()
        (fd / CA.MANIFEST_NAME).mkdir()
        status, detail = CA.ensure_manifest(fd)
        eq(status, "failed", "读失败 → failed")
        ok(detail.startswith("cache_manifest_error:"), "读失败 detail 前缀")

        # 写清单失败 → failed
        wf = base / "write_failed_ensure"
        wf.mkdir()
        orig_write2 = CA.write_manifest_atomic

        def _write_fail(_directory, _payload):
            raise OSError("模拟磁盘满")

        CA.write_manifest_atomic = _write_fail
        try:
            status, detail = CA.ensure_manifest(wf)
        finally:
            CA.write_manifest_atomic = orig_write2
        eq(status, "failed", "写清单失败 → failed")
        ok(detail.startswith("cache_manifest_error:"), "写清单失败 detail 前缀")

        # 原子写失败：清理临时文件、不产生目标文件
        ad = base / "atomic"
        ad.mkdir()
        orig_replace = CA.os.replace

        def _replace_fail(_src, _dst):
            raise OSError("模拟 replace 失败")

        CA.os.replace = _replace_fail
        try:
            try:
                CA.write_manifest_atomic(ad, good_payload)
                ok(False, "replace 失败应抛 OSError")
            except OSError:
                ok(True, "原子写失败抛 OSError")
        finally:
            CA.os.replace = orig_replace
        eq(list(ad.glob(".cache_manifest.json.tmp-*")), [], "原子写失败清理临时文件")
        ok(not (ad / CA.MANIFEST_NAME).exists(), "原子写失败不产生目标清单")


def test_cache_store_and_cleanup():
    """AUD-011 插件接线：_store_wav 触发清理、fresh/批保护、统计/清理内部 API、写失败。"""
    module = _import_main_module()
    cls = module.IndexTTSPlugin
    old_dir = module.DATA_DIR
    with _temp_dir("_selftest_store") as tmp:
        root = Path(tmp)
        module.DATA_DIR = root
        try:
            def mk(**cfg_values):
                p = object.__new__(cls)
                cfg = {"emotion_enabled": False, "explicit_cooldown_seconds": 0,
                       "explicit_queue_limit": 0}
                cfg.update(cfg_values)
                p.cfg = C.Config(cfg)
                p._sem = asyncio.Semaphore(1)
                p._counter = 0
                p._judge_cache = {}
                p._cache_error = ""
                p.client = None
                return p

            now = time.time()
            old1 = root / "tts_0001_1.wav"
            old2 = root / "tts_0002_2.wav"
            old3 = root / "tts_0003_3.wav"
            for p, age in ((old1, 7200), (old2, 3600), (old3, 1800)):
                p.write_bytes(_wav_bytes())
                os.utime(p, (now - age, now - age))
            p = mk(cache_max_files=2, cache_max_mb=0, cache_max_age_days=0)
            path = asyncio.run(p._store_wav(_wav_bytes()))
            ok(path.is_file(), "新 WAV 写入缓存")
            names = {x.name for x in root.glob("tts_*.wav")}
            eq(names, {old3.name, path.name}, "cache_max_files=2 写后只剩最新旧文件+新文件")

            # fresh/同批保护：上限 1，连续写 2 个都还在（10 分钟内不删）
            root2 = root / "fresh"
            root2.mkdir()
            module.DATA_DIR = root2
            p2 = mk(cache_max_files=1, cache_max_mb=0, cache_max_age_days=0)
            n1 = asyncio.run(p2._store_wav(_wav_bytes()))
            n2 = asyncio.run(p2._store_wav(_wav_bytes()))
            eq({x.name for x in root2.glob("tts_*.wav")}, {n1.name, n2.name},
               "10 分钟内 fresh/同批文件不被上限删掉")

            # 全部上限为 0：不删旧文件；cache_stats/cache_cleanup 可用
            root3 = root / "nolimit"
            root3.mkdir()
            module.DATA_DIR = root3
            for i in range(3):
                f = root3 / f"tts_{i}.wav"
                f.write_bytes(_wav_bytes())
                os.utime(f, (now - 1000 + i, now - 1000 + i))
            p3 = mk(cache_max_files=0, cache_max_mb=0, cache_max_age_days=0)
            asyncio.run(p3._store_wav(_wav_bytes()))
            eq(len(list(root3.glob("tts_*.wav"))), 4, "全部上限为 0 不删旧文件")
            cs = p3.cache_stats()
            eq(cs["files"], 4, "cache_stats 统计文件数")
            eq(cs["max_files"], 0, "cache_stats 带当前 max_files")
            eq(cs["max_mb"], 0, "cache_stats 带当前 max_mb")
            eq(cs["max_age_days"], 0, "cache_stats 带当前 max_age_days")
            ok(cs["bytes"] > 0, "cache_stats 统计字节")
            st = asyncio.run(p3.cache_cleanup())
            eq(st.get("deleted"), 0, "cache_cleanup 无事可做返回统计")
            eq(st.get("files"), 4, "cache_cleanup 返回最终文件数")

            # 年龄：_store_wav 触发清理
            root4 = root / "age"
            root4.mkdir()
            module.DATA_DIR = root4
            stale = root4 / "tts_stale.wav"
            stale.write_bytes(_wav_bytes())
            os.utime(stale, (now - 8 * 86400, now - 8 * 86400))
            p4 = mk(cache_max_files=0, cache_max_mb=0, cache_max_age_days=7)
            newp = asyncio.run(p4._store_wav(_wav_bytes()))
            ok(not stale.exists(), "cache_max_age_days 到期文件被 _store_wav 触发清理")
            ok(newp.exists(), "新文件保留")
            eq(p4.cache_stats()["files"], 1, "清理后统计更新")

            # 写失败：TTSError cache_error + _cache_error=cache_not_writable
            root5 = root / "writefail"
            root5.mkdir()
            module.DATA_DIR = root5
            p5 = mk(cache_max_files=10, cache_max_mb=0, cache_max_age_days=0)
            orig_write = module._write_wav_file

            def _boom(_path, _raw):
                raise OSError("模拟磁盘满")

            module._write_wav_file = _boom
            try:
                try:
                    asyncio.run(p5._store_wav(_wav_bytes()))
                    ok(False, "写缓存失败应抛 TTSError")
                except module.TTSError as exc:
                    eq(exc.kind, "cache_error", "写缓存失败抛 cache_error")
                ok(p5._cache_error.startswith("cache_not_writable:"),
                   "写缓存失败置 cache_not_writable")
            finally:
                module._write_wav_file = orig_write
        finally:
            module.DATA_DIR = old_dir


def test_cache_status_and_init():
    """AUD-005/011 插件集成：initialize 清单+启动清理+周期任务、fail-closed、恢复；/语音状态。"""
    global _MAIN_MODULE
    module = _import_main_module()
    _MAIN_MODULE = module
    cls = module.IndexTTSPlugin
    old_dir = module.DATA_DIR
    with _temp_dir("_selftest_init") as tmp:
        root = Path(tmp) / "main"
        root.mkdir()
        module.DATA_DIR = root
        cfg = {
            "token_file": str(root / "missing-token.txt"),
            "emotion_enabled": False,
            "emotion_judge_enabled": False,
            "cache_max_files": 2,
            "cache_max_mb": 200,
            "cache_max_age_days": 7,
            "explicit_cooldown_seconds": 0,
            "explicit_queue_limit": 0,
        }

        def fake_synth(plugin):
            calls = {"n": 0}

            async def synth(*_a, **_kw):
                calls["n"] += 1
                return _wav_bytes()

            plugin.client.synth = synth
            return calls

        async def run():
            now = time.time()
            old = root / "tts_1000_1.wav"
            old.write_bytes(b"old")
            os.utime(old, (now - 8 * 86400, now - 8 * 86400))
            r1 = root / "tts_2000_2.wav"
            r1.write_bytes(b"r1")
            os.utime(r1, (now - 7200, now - 7200))
            r2 = root / "tts_3000_3.wav"
            r2.write_bytes(b"r2")
            os.utime(r2, (now - 3600, now - 3600))
            (root / "keep.txt").write_text("keep", encoding="utf-8")

            plugin = cls(context=None, config=cfg)
            await plugin.initialize()
            ok((root / CA.MANIFEST_NAME).is_file(), "initialize 生成 cache_manifest.json")
            eq(json.loads((root / CA.MANIFEST_NAME).read_text(encoding="utf-8"))["schema_version"],
               1, "initialize 写出 v1 清单")
            ok(not old.exists(), "启动清理删除超过 7 天的旧 WAV")
            ok(r1.exists() and r2.exists(), "7 天内的旧 WAV 保留")
            ok((root / "keep.txt").is_file(), "非 tts_*.wav 不动")
            eq(plugin._cache_error, "", "正常初始化无 _cache_error")
            task = getattr(plugin, "_cache_task", None)
            ok(task is not None and not task.done(), "initialize 启动周期清理任务")
            await plugin.terminate()
            ok(task.done(), "terminate 取消周期清理任务")

            # 更高版本清单 → fail-closed
            manifest = root / CA.MANIFEST_NAME
            manifest.write_text(
                json.dumps({"schema_version": 2, "owner": CA.CACHE_OWNER, "kind": CA.CACHE_KIND}),
                encoding="utf-8",
            )
            before_manifest = manifest.read_bytes()
            before_wavs = {p.name for p in root.glob("tts_*.wav")}
            plugin2 = cls(context=None, config=cfg)
            calls = fake_synth(plugin2)
            await plugin2.initialize()
            ok(plugin2._cache_error.startswith("cache_schema_newer"),
               "更高版本清单 → _cache_error=cache_schema_newer")
            eq(manifest.read_bytes(), before_manifest, "fail-closed 不写高版本清单")
            eq({p.name for p in root.glob("tts_*.wav")}, before_wavs, "fail-closed 不删 WAV")
            ev = _LenEvent("/说 你好", umo="selftest:Blocked:1", sender_id="8001")
            out = await _collect_agen(cls.on_command(plugin2, ev))
            eq(out[0], ("plain", ER.MESSAGES["cache_blocked"]),
               "fail-closed /说 返回 cache_blocked 文案")
            ev_t = _LenEvent("", umo="selftest:Blocked:2", sender_id="8002")
            got = await cls.aemeath_tts(plugin2, ev_t, message="你好")
            eq(got, ER.MESSAGES["cache_blocked"], "fail-closed 工具返回 cache_blocked 文案")
            eq(calls["n"], 0, "fail-closed 不调用合成服务")
            try:
                await plugin2._record("你好")
                ok(False, "fail-closed 时 _record 应抛错")
            except module.TTSError as exc:
                eq(exc.kind, "cache_blocked", "fail-closed 时 _record 抛 cache_blocked")
            stale = root / "tts_4000_4.wav"
            stale.write_bytes(b"stale")
            os.utime(stale, (now - 30 * 86400, now - 30 * 86400))
            await plugin2._maintenance_once()
            await plugin2.cache_cleanup()
            ok(stale.exists(), "fail-closed 时周期维护/清理不删文件")
            eq(manifest.read_bytes(), before_manifest, "fail-closed 后高版本清单仍在")
            await plugin2.terminate()

            # 移走清单后重新 initialize 恢复
            manifest.unlink()
            calls = fake_synth(plugin2)
            await plugin2.initialize()
            ok((root / CA.MANIFEST_NAME).is_file(), "移走清单后重新 initialize 重建 v1")
            eq(plugin2._cache_error, "", "移走清单后恢复 _cache_error 为空")
            ev_ok = _LenEvent("/说 恢复", umo="selftest:Blocked:3", sender_id="8003")
            out = await _collect_agen(cls.on_command(plugin2, ev_ok))
            ok(out and out[0][0] == "chain" and isinstance(out[0][1][0], module.Record),
               "恢复后 /说 正常合成")
            eq(calls["n"], 1, "恢复后合成一次")
            await plugin2.terminate()

            # 损坏清单：隔离 + 重建后立即可用
            root2 = Path(tmp) / "corrupt"
            root2.mkdir()
            module.DATA_DIR = root2
            (root2 / CA.MANIFEST_NAME).write_text("{bad json", encoding="utf-8")
            old_wav = root2 / "tts_5000_5.wav"
            old_wav.write_bytes(b"old")
            p3 = cls(context=None, config=cfg)
            calls3 = fake_synth(p3)
            await p3.initialize()
            eq(p3._cache_error, "", "坏清单隔离重建后无缓存错误")
            ok(len(list(root2.glob("cache_manifest.json.bad-*"))) == 1, "坏清单被隔离为 .bad-*")
            ok((root2 / CA.MANIFEST_NAME).is_file(), "坏清单重建 v1")
            ok(old_wav.exists(), "坏清单恢复不动旧 WAV")
            ev3 = _LenEvent("/说 恢复", umo="selftest:Corrupt:1", sender_id="8004")
            out = await _collect_agen(cls.on_command(p3, ev3))
            ok(out and out[0][0] == "chain", "坏清单恢复后 /说 可合成")
            eq(calls3["n"], 1, "坏清单恢复后合成一次")
            await p3.terminate()

        try:
            asyncio.run(run())
        finally:
            module.DATA_DIR = old_dir

    # /语音状态：管理员加缓存统计行；既有错误行统一“不可用”；普通成员不加行
    class _StatusClient:
        async def health(self, force=False):
            return {"ready": True, "state": "ready", "queue": 0, "gpu_mib": 1}

    def mk_status_plugin(cache_error=""):
        p = object.__new__(cls)
        p.cfg = C.Config({})
        p.cfg._token = "tok"
        p.cfg.token_source = "配置 token_file"
        p.client = _StatusClient()
        p._cache_error = cache_error
        p._limiter = module.RateLimiter()
        return p

    async def status_text(p, is_admin):
        ev = _LenEvent("/语音状态", umo="selftest:Status:1", sender_id="1000",
                       is_admin=is_admin)
        out = await _collect_agen(cls.status_command(p, ev))
        return out[0][1]

    async def run_status():
        text_admin = await status_text(mk_status_plugin(""), True)
        ok("缓存：0 个 / 0.0MB" in text_admin, "管理员状态含缓存统计行")
        ok("上限 100 个 / 200MB / 7 天" in text_admin, "缓存统计行含上限")
        ok("服务：http://127.0.0.1:9883" in text_admin, "管理员状态含服务地址")
        ok("token：" in text_admin, "管理员状态含 token 来源")
        ok("state=ready" in text_admin, "管理员状态含服务 state")
        text_user = await status_text(mk_status_plugin(""), False)
        ok("缓存：" not in text_user, "普通成员输出不含缓存统计行")
        ok("服务：" not in text_user and "token：" not in text_user,
           "普通成员不含服务地址/token")
        ok("状态：正常" in text_user, "普通成员仍显示状态正常")

        p_err = mk_status_plugin("cache_schema_newer: x")
        text_admin_err = await status_text(p_err, True)
        ok("缓存：不可用[cache_schema_newer]" in text_admin_err,
           "管理员缓存错误行用‘不可用’")
        text_user_err = await status_text(p_err, False)
        ok("缓存：不可用[cache_schema_newer]" in text_user_err,
           "普通成员既有错误行也统一为‘不可用’")
        ok("缓存：0 个" not in text_user_err, "普通成员不显示缓存统计")

        p_stat_fail = mk_status_plugin("")

        def _stats_boom():
            raise RuntimeError("boom")

        p_stat_fail.cache_stats = _stats_boom
        text_fail = await status_text(p_stat_fail, True)
        ok("缓存：统计失败" in text_fail, "统计失败给兜底行")

    with _temp_dir("_selftest_status") as status_tmp:
        module.DATA_DIR = Path(status_tmp)
        try:
            asyncio.run(run_status())
        finally:
            module.DATA_DIR = old_dir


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
    eq(getattr(module, "__version__", ""), "0.7.8", "版本号")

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
    ok("改发音频文件" in doc, "工具 docstring 说明超 58 秒改发音频文件")
    ok("58 秒" in doc, "工具 docstring 写明 58 秒阈值")
    cmd_doc = module.IndexTTSPlugin.on_command.__doc__ or ""
    ok("58 秒" in cmd_doc and "改发音频文件" in cmd_doc,
       "/说 docstring 说明超 58 秒改发音频文件")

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
    test_explicit_limiter()
    test_explicit_access_and_paths()
    test_voice_duration_and_note()
    test_voice_file_fallback_paths()
    test_cache_limits()
    test_cache_manifest()
    test_cache_store_and_cleanup()
    test_cache_status_and_init()
    test_import_main()
    test_private_api_deps()
    ok(PASS >= MIN_PASS, f"断言数下限（{PASS} >= {MIN_PASS}）")
    print(f"\nPASS {PASS} / FAIL {FAIL}")
    sys.exit(1 if FAIL else 0)
