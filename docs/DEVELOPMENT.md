# astrbot_plugin_index_tts（v0.7.8）

把 AstrBot 的文字回复换成示例音色 V5（IndexTTS2）的语音。后端是 `projects/aemeath-tts`（端口 9883），
插件只做编排：清洗文本 → 选情绪 → 调服务拿 WAV → 换成语音条。

## 接口

| 入口 | 触发 | 行为 |
|---|---|---|
| 提示词 | `on_llm_request(priority=25)` | 往 `system_prompt` 追加「朗读规范」：让模型直接写成好念的样子（E1） |
| 自动 | `on_decorating_result(priority=14)` | 纯文字回复 + 三道闸通过 → 换成语音（**不切段；停顿标记与所有方括号内容先剥掉**） |
| 指令 | `/说 <内容>`、`/v5 <内容>` | 手动合成；空内容给提示不合成；支持 `[停顿x秒]`（E2a）；成品 >58s/量不出时长改发音频文件并说明 |
| 指令 | `/语音状态` | 打印服务地址、token 来源、服务 state/queue/显存；管理员详情另含缓存统计行，错误行统一为 `缓存：不可用[...]` |
| LLM 工具 | `aemeath_tts(message, emotion?, strength?, speed?)` | 模型自己决定朗读；可传六档情绪、强度（15–100）与语速（0.8–1.5）；支持 `[停顿x秒]`；成品 >58s/量不出时长改发音频文件并说明 |

指令名写在装饰器里（AstrBot 不支持运行时改指令名），所以没有 `command_name` 配置项。

## 配置（面板里改）

| 键 | 默认 | 说明 |
|---|---|---|
| `enabled` | true | 总开关 |
| `base_url` | `http://127.0.0.1:9883` | 笔记本填 `http://198.51.100.10:9883` |
| `token_file` | "" | 留空走下面的自动解析 |
| `request_timeout` | 240 | 秒，与服务端 `request_timeout_seconds` 对齐（2026-12-03 实测 RTF≈1.9：0.52 s/字，240 秒只够约 390 字；改短会出现「插件报错但服务还在算」） |
| `auto_enabled` | true | 自动把回复换成语音 |
| `auto_tts_prob` | 0.2 | 每轮出声概率（同一轮只掷一次） |
| `auto_max_msg_len` | 120 | 超过保持文字 |
| `auto_cooldown_seconds` | 60 | 同会话两条语音的最小间隔 |
| `auto_filter_enabled` | true | 自动朗读文字筛选总开关；关掉后 5 字下限与屏蔽词都不生效（工具/指令本来就不受约束） |
| `auto_min_chars` | 5 | 自动朗读最小**字符数**（不是字节）：低于此数不念（「嗯」「好」）。填 0 单独关下限 |
| `blocked_words` | [] | 自动朗读屏蔽词，子串匹配、忽略大小写；命中整条不念。默认空，不预置 |
| `emotion_enabled` | true | 是否按内容选情绪 |
| `emotion_default` | 日常 | 兜底情绪 |
| `emotion_strength` | 45 | 兜底强度（15–100） |
| `text_max_chars` | 380 | 输入字数硬上限：工具与 `/说` 超过直接回「太长了，没念」，自动语音超过则静默不出声（不再截断念一半）；380 与 240 秒超时预算对齐。按合成耗时预算设定，不是成品时长上限（成品 >58s 改发文件） |
| `voice_style_enabled` | true | 是否注入朗读规范（关掉后模型容易写 emoji / 括号旁白 / 语气指令） |
| `voice_style_text` | "" | 朗读规范正文；留空用内置六条（`core/prompt.py`，第 6 条的字数上限自动取 `auto_max_msg_len`） |
| `pause_markers_enabled` | true | 允许 `/说` 与 LLM 工具用 `[停顿x秒]`（服务端切段合成；自动语音始终不切段） |
| `emotion_judge_enabled` | true | 用 LLM 判情绪；关掉就回关键词表 |
| `emotion_judge_timeout` | 8 | 判情绪超时（秒），超时就回关键词 |
| `emotion_judge_provider_id` | "" | 判情绪用的模型 id；留空用当前会话模型 |
| `speed_enabled` | true | 按情绪微调语速（活泼/激烈略快、哽咽/压住情绪略慢，±10% 以内）；关掉恒为 1.0 |
| `interval_silence_ms` | 200 | 引擎句间静音（0–1000，随请求下发）；只影响超 120 字被引擎内部切段的长文本 |
| `explicit_admin_only` | false | 显式入口（`/说` 与 LLM 工具）仅管理员/白名单可用；默认全员；管理员始终允许；自动朗读不受约束 |
| `explicit_whitelist` | [] | 允许使用显式语音的用户 ID；仅 `explicit_admin_only=true` 时生效；按用户 ID 跨会话匹配 |
| `explicit_cooldown_seconds` | 90 | 同一用户、同一会话两条显式语音的最小间隔（秒）；`/说` 与工具共用；0=关闭冷却 |
| `explicit_queue_limit` | 2 | 同一会话同时排队/合成的显式语音上限（含正在合成的一条）；0=不限制 |
| `cache_max_files` | 100 | `tts_*.wav` 最多保留个数；0=不限制 |
| `cache_max_mb` | 200 | `tts_*.wav` 总大小上限（MB）；0=不限制 |
| `cache_max_age_days` | 7 | `tts_*.wav` 最大保留天数；0=不限制；启动与每小时清理时删除超龄文件 |

`token_file` 留空时的解析顺序（先到先用，日志会打印**来源**，不打印内容）：

1. `token_file` 指定的绝对路径；
2. 环境变量 `AEMEATH_TOKEN`；
3. `<AstrBot 工作目录>/data/aemeath-tts/token.txt`（笔记本约定位置）；
4. `<AstrBot 工作目录>/../aemeath-tts/token.txt`（本机 `projects/` 下自测位置）。

布尔配置也接受字符串（`"no"` / `"0"` / `"off"` 视为关），避免面板传字符串时 `bool("no") == True`。

## 三条不可拆的约束

1. `chain.clear()` 在 `Record` 构造成功之后，否则构造失败连文字一起丢。
2. 三道闸顺序：本轮已出声 → 冷却 → 掷骰子；顺序错会让空文本也消耗随机数。
3. 插件侧 `Semaphore(1)`：服务是单模型串行，并发只会排队到超时。

## 缓存目录与自检（v0.7.3）

- 缓存目录是**绝对路径**：`<插件目录>/../../plugin_data/astrbot_plugin_index_tts`，
  由 `__file__` 反推，不跟启动 cwd 走；从工作区根、从 `projects/astrbot` 或计划任务启动都落同一处。
- 启动时把旧版本相对目录（`<cwd>/data/plugin_data/astrbot_plugin_index_tts`）里的
  `tts_*.wav` 搬过来，日志写「搬走 N、已存在 N、失败 N」；**搬不动就保留旧目录**给人工找回，
  不会删旧文件。
- 启动自检会实际写一个探针文件检查目录可写；不可写时 `/语音状态` 显示
  `cache_not_writable`，合成入口返回可读错误文案而不是裸 `OSError`。
- `/health` 统一按 `ready` 判断：TCP 通但模型 `loading` 仍算未就绪，
  启动探活日志会写 `ready=false state=...`；首条合成走预热并留下预热日志。

## v0.7.8 行为说明（AUD-008 / AUD-120 / AUD-011 / AUD-005-IT）

### 显式入口权限与共享限流（AUD-008）

- `core/ratelimit.py::RateLimiter` 是纯内存限流器（可注入时钟）：`/说` 与 LLM 工具共用同一实例与同一权限判断
  `_explicit_allowed()`；自动朗读不检查 `explicit_admin_only`、不占配额。
- 冷却：同一用户（`平台:用户ID`，取不到 sender 时退化为会话）与同一会话各一个桶，共用一个
  `explicit_cooldown_seconds`。放行时同步预占时间戳（中间无 await），成功 `release(ok=True)` 刷新为完成
  时刻，失败/取消 `release(ok=False)` 回滚预占（仅当时间戳仍是本次预占值），不覆盖他人后续预占。
- 排队上限：同一会话“已准入未结束”的请求数（正在合成 + 等待 `Semaphore(1)`）达到
  `explicit_queue_limit` 时拒绝；`0` 不限。准入顺序：`enabled` → 权限 → 空文本/超长（不占冷却/排队）→
  限流 `acquire` → 合成 → `release` → 发送。
- 工具被权限/冷却/排队拒绝时置 `_index_tts_tool_blocked`，同一事件内后续调用直接返回“这一轮先不发语音了，
  用文字回复。”；服务失败仍用 `_index_tts_tool_failed`，两者不混用。拒绝只在 `logger.debug` 记录原因，不推管理员摘要。
- 拒绝文案：
  - `/说` 无权限：`语音指令当前仅对管理员/白名单开放。`；冷却：`刚发过一条语音，{ceil(剩余)} 秒后再试。`；排队：`这个会话排队的语音太多了，稍后再试。`
  - 工具无权限：`当前没有发语音的权限，这条用文字回就好。`；冷却：`刚发过一条语音，{ceil(剩余)} 秒后再念新的；这一轮先用文字，别再调用这个工具。`；排队：`这个会话排队的语音太多了，这条先用文字，别再调用这个工具。`
- 兼容 `object.__new__` 构造的旧测试桩：没有 `_limiter` 时 `_get_limiter()` 按当前配置现建；事件两键皆空时不限流。

### 语音条时长与音频文件兜底（AUD-120）

- `core/audio.py`：`VOICE_MAX_SECONDS=58.0`、`wav_duration_seconds()`（标准库 `wave` 读头 + 校验数据完整，
  不依赖 ffprobe；非 WAV / 截断 / 0 帧 / 非法采样率 / 非有限值 / >24h → `None`）、
  `file_fallback_note()`（超限/无法确认时长的说明文案）。
- `_record_payload()`：合成 → 量成品时长 → 整段 WAV 写入缓存（与旧逻辑一致）→ `<=58.0s` 返回 `[Record]`；
  `>58.0s` 或 `None` 返回 `[Plain(说明), File(name=path.name, file=str(path))]`。**不切分、不多条语音、不新增错误码**。
- 三条入口都走 `_record_payload()`：`/说` 与工具 `yield/return event.chain_result(payload)`；自动朗读
  `chain.clear(); chain.extend(payload)`。工具返回链由 `tool_executor` 以一次 `event.send` 发出，aiocqhttp
  在链含 `File` 时逐条发送（先 Plain 说明、再 File），因此说明与文件都能送达；`/说`/自动由 RespondStage
  发送（Record 单独发，Plain+File 由适配器逐条发）。
- 旧 `_record()` 保留（返回单个 Record、不做时长判断），只用于兼容旧调用/测试；三个对外入口不再直接调用它。
- 阈值固定 `58.0s`（与 link_parse 的 `_VOICE_SECONDS_CAP` 同口径，留 2 秒余量）；未来要调整只改常量与 README/测试。

### 缓存保留策略（AUD-011 / IT-12）

- `core/cache.py`：`CACHE_MIN_AGE_SECONDS=600`（10 分钟 fresh 保护）、`CACHE_CLEANUP_INTERVAL_SECONDS=3600`
  （每小时周期清理）；`cache_stats()`、`prune_cache()` 只统计/删除顶层 `tts_*.wav`，`cache_manifest.json`、
  `.bad-*`、临时文件、子目录与其他文件一律不碰。`prune_cache` 用模块级 `threading.Lock` 串行化同进程清理。
- 顺序：年龄（`mtime < now - max_age_days*86400`）→ 个数（存活数 > `max_files`）→ 字节（存活总字节 >
  `max_mb*1048576`）；每轮都从最旧开始删，跳过 10 分钟内修改的文件与 `protect` 指定的当前批次/正在写入
  文件（计入 `skipped_protected`）；`unlink` 失败计入 `failed`（下轮重试），不抛、不中断其余删除。
- 线程化：`_migrate_legacy_cache`、`cache_dir_error`、`ensure_manifest`、`prune_cache`、`_write_wav_file`
  全部 `asyncio.to_thread`；`initialize()` 启动时迁移旧缓存 → 目录自检 → 清单检查 → 通过后清一次 →
  创建 `_cache_janitor`（每小时 `_maintenance_once`）；`terminate()` 取消并等待 `_cache_task` 后再关客户端。
- 内部 API：`cache_stats()`（只读统计）与 `cache_cleanup()`（按当前配置清理一次）；不新建 views / Web API，
  不新增 QQ 命令。`/语音状态` 仅管理员详情增加缓存统计行；既有错误行统一 `缓存：不可用[...]`（覆盖
  `cache_schema_newer` / `cache_manifest_error` / `cache_not_writable`）。
- 首启会删超过 7 天或超上限的旧 WAV（缓存可再生、不可恢复）；需要保留先备份 `plugin_data/astrbot_plugin_index_tts`。

### 缓存清单/版本治理（AUD-005 / IT）

- 清单 `cache_manifest.json` 只作版本/归属声明（`schema_version=1`、`owner=astrbot_plugin_index_tts`、
  `kind=tts_wav_cache`，无 entries），UTF-8、键顺序稳定、末尾换行、<200B；WAV 文件仍是唯一数据条目。
- 状态机（`ensure_manifest` → `(status, detail)`）：
  - `missing` → 纯函数 `migrate_manifest({}, 0)` 建档 v1，返回 `created`，旧 `tts_*.wav` 原样保留；
  - `ok` → 不重写，返回 `ok`；
  - 旧版本 → `migrate_manifest` 逐级迁移并原子写回，返回 `migrated`；
  - `corrupt`（坏 JSON/顶层非 dict/version 非正整数含 bool/owner 或 kind 不符）→ 先改名隔离为
    `cache_manifest.json.bad-<yyyymmdd-hhmmss>`（重名加序号）再写新 v1，返回 `quarantined`；
  - `newer`（版本高于当前）→ 不写不删不改名，返回 `newer`，detail 以 `cache_schema_newer:` 开头；
  - `migrate_failed` / `unreadable`（读失败或隔离失败）/ 写盘失败 → 返回 `failed`，detail 以
    `cache_manifest_error:` 开头，保留原文件。
- 插件接线：`initialize()` 里 `status in ("newer", "failed")` 时把 detail 写入 `_cache_error`；`_ensure_ready()`
  把 `cache_schema_newer*` / `cache_manifest_error*` 映射为 `TTSError("cache_blocked")`（其它如
  `cache_not_writable` 仍是 `cache_error`）；`_prune_async()`/`_maintenance_once()` 在 `_cache_error` 非空时
  直接返回不删；`_store_wav()` 只在 `_ensure_ready()` 通过后被调用，因此 fail-closed 时不合成、不写、不删。
  `/语音状态` 显示 `缓存：不可用[cache_schema_newer]` 等。
- 恢复：管理员移走或删除 `cache_manifest.json`（或整个缓存目录）后重载插件（`initialize()` 会清空并重评
  `_cache_error`）；新清单重新生成，旧 WAV 仍保留。`.bad-*` 隔离件由管理员自行清理。
- **未来升级步骤**：结构/语义变化时 `CACHE_SCHEMA_VERSION += 1`，在 `core/cache.py` 的 `MIGRATIONS`
  注册纯函数 `v -> v+1`（不改入参、返回 dict；失败抛 `ManifestMigrationError`），`read_manifest` 自动
  串行迁移、`ensure_manifest` 写回；升级前备份缓存目录。
- **降级限制**：首次引入清单的固有限制 —— v0.7.8 之前（≤v0.7.7）的代码不读 `cache_manifest.json`，
  只按 `tts_*.wav` glob 清理；降级回旧代码不会 fail-closed，也没有版本保护（旧 WAV 仍可用/会被旧规则清理，
  新清单留在目录里对旧代码无影响）。若需降级安全，从 v0.7.8 起算；必要时先备份/回退代码。
- 回滚：撤回代码即可；`cache_manifest.json` 可保留或删除；缓存目录按旧规则（100 个文件）继续工作。

## 朗读规范（E1，v0.3.0 起；v0.5.0 加停顿三档）

`on_llm_request(priority=25)` 会往 `req.system_prompt` 追加一段规范，核心是「这段字会被原样念出来」：

1. 按完整语意写整句、用标点断句，别逐词加逗号（作者速查表第 7 条）；
2. 不用 emoji / markdown / 列表 / 代码块；
3. 不写括号旁白 —— **`core/text.py` 剥不掉全角括号，会被念出来**；
4. 需要停顿写 `[停顿0.5秒]`，按三档用：短促 0.2–0.3 / 正常 0.5–0.7 / 迟疑 0.9–1.2，
   同一段别重复同一个数；**标点后不要再叠**（标点本身已有停顿）；
5. 不写「用××语气说」—— 会被当台词念（速查表第 5 条），情绪只走 `emotion` 参数；
6. 日常回复 ≤120 字（超过 `auto_max_msg_len` 就不自动转语音）。

按标题 `# 你的回复可能会被读出来` 判重，重复调用不会叠加。全工作区钩子编号：
`30 chat_tuning → 25 本插件 → 20 link_parse → 15/10/5 rvc_sing → -10 memory_growth`。

## 情绪强度（v0.5.0）

工具只点名情绪时，强度按该情绪的默认档给（不再是「一律 45」）：

| 情绪 | 默认强度 |
|---|---|
| 激烈 | 75 |
| 哽咽 | 60 |
| 活泼 | 55 |
| 自信 / 日常 | 45 |
| 压住情绪 | 40 |

`strength` 参数（15–100）可显式覆盖；关键词判定路径仍用 `core/emotion.py` 里的规则强度。
**为什么改**：原来 `_record()` 里只要传了情绪就取配置的 `emotion_strength`（45），
「激烈」和「日常」出来一个强度——这是最伤真人感的一条（实测）。

## 停顿标记（E2a，v0.4.0 起）

`/说` 与 LLM 工具支持 `[停顿0.5秒]` / `[停顿300毫秒]`（0–10 秒），由服务端切段合成后补静音：

- **只对这两个入口开**；自动语音永远不切段 —— 切段有固有开销（引擎对短片段语速更慢，
  实测两段比整段长约 +1.38s），长回复切多了会又慢又长；
  所以自动入口会先用 `strip_pause()` 把标记剥掉再合成（否则服务端 400，整条降级成文字）；
- 文本清洗只剥 `【】`，**方括号 `[停顿…]` 会原样保留**；没闭合的半个标记会被 `drop_broken_pause()` 删掉；
- 关掉 `pause_markers_enabled` 后插件不传 `allow_pause_markers`，服务端对含方括号的请求直接 400；
- 判据（真模型）：同一份切段结构下 `[停顿0秒]` vs `[停顿1秒]` 差 **1.000s**（见服务端 `tests/verify_pause.py`）。

## 自动朗读下限与屏蔽词（O-TTS-01，v0.7.6）

自动路径（`on_decorating_result`）在清洗之后、合成之前多一道筛选：

- **下限 5 字**（`auto_min_chars`）：按**字符数**算（Python `len(str)`，一个汉字算 1，
  不是 UTF-8 字节数），所以「嗯」「好」这类 1–4 字的回复不念；恰好 5 字照念；
- **屏蔽词**（`blocked_words`）：子串匹配、忽略大小写，命中任一词整条不念；默认空列表；
- **总开关**（`auto_filter_enabled`）：关掉后下限与屏蔽词都不生效；`auto_min_chars=0`
  也能只关下限。

⚠️ **只作用于自动朗读**。LLM 工具 `aemeath_tts` 与 `/说` 是模型/用户**显式要求出声**，
不受 5 字下限与屏蔽词影响，只受 `text_max_chars=380` 上限 —— 否则「用语音说个嗯」会被
静默吞掉。该判据在 `core/text.py::auto_skip_reason()`，自检覆盖字符数/字节数、屏蔽词、
空默认、开关关闭与工具路径豁免。

## 失败摘要（O-TTS-02，v0.7.6）

合成失败时（`TTSError`）分两条路走：

- **当前会话**：群聊里**一条都不多发** —— 自动朗读保持原文字，工具路径把错误文案交回模型，
  `/说` 回一条文字说明；
- **管理员私聊**：通过 `context.send_message` 发一条诊断摘要，含错误码、中文文案、
  失败发生的会话、熔断/探活状态。目标 umo 只由 `<平台>:FriendMessage:<admins_id>` 拼成，
  **群 umo 永远不会成为目标**。

限频规则（`core/notice.py::FailureNotice`）：同一错误码 1 小时内只推一条，被压下的次数
合并进下一条；不同错误码之间另有 5 分钟最小间隔（一次故障常先报 `connect_error`、
紧接着报 `unavailable`，不能让同一个事故连响两声）。**中间成功一次也不清空冷却** ——
服务抖动时「失败→成功→失败」不能退化成「每失败一条推一次」。`too_long_estimate`、
`too_long`、情绪/语速参数错这类「输入问题」不推摘要，避免把真正的服务故障淹掉。
管理员名单直接读框架 `cmd_config.json` 的 `admins_id`（不另设配置，避免两份名单漂移）；
取不到名单就跳过，**不猜**。

## 情绪判定（v0.6.0）

优先级从高到低，`_record()` 一次定档：

| 情况 | 情绪来源 |
|---|---|
| LLM 工具传了 `emotion` | 用它（只认六档），**不问模型** |
| 自动语音 / `/说` | **先问 LLM**（`core/judge.py` 的 prompt，只输出六档之一） |
| 判失败 / 超时 / 关闭开关 | 回退关键词表 `core/emotion.py` |
| `emotion_enabled=false` | 一律「日常」 |

关键约束：

- **只在确定要出声时调用**：judge 在 `_record()` 里、三道闸之后，所以不会为「这轮不发语音」白花一次调用；
- 超时 `emotion_judge_timeout`（默认 8s），失败一律回退关键词表——宁可语气平一点，不能因为判断出错不出声；
- 同一文本只问一次（`_judge_cache`，上限 256 条），重试与多段重复调用不再花钱；
- 判出情绪后，强度按 `DEFAULT_STRENGTH` 给该档默认值（见上表）；
- `context` 为空（`e2e_local.py` 的 `context=None`）时直接回退关键词。

## 自检与端到端

```powershell
# 离线自检（不需要 AstrBot 运行、不需要服务）：943 条
& <astrbot-venv>\Scripts\python.exe -X utf8 -B `
    .\tests\selftest.py

# 本机端到端（需要 9883 已 ready；不在 CI；v0.7.8 仅适配配置，本次未运行）
& <astrbot-venv>\Scripts\python.exe -X utf8 -B `
    .\tests\e2e_local.py
```

`e2e_local.py` 走三条入口各合成一次，校验 RIFF、采样率 22050、时长 > 0.5 s，产物落在 `tmp/e2e-tts/`。
读时长用 `wave` 模块，不按「data 在 44 字节处」硬解析：服务端 `speed≠1.0` 时产物经 ffmpeg atempo，
会在 `fmt ` 与 `data` 之间多一个 `LIST` 块，硬解析会把时长读成 0.0。

## 语速（v0.7.0）

服务端 `speed`（0.8–1.5，ffmpeg `atempo` 实现）此前从没被下放过。现在按情绪给默认档：

| 情绪 | 默认语速 |
|---|---|
| 激烈 | 1.10 |
| 活泼 | 1.08 |
| 自信 | 1.03 |
| 日常 | 1.00 |
| 压住情绪 / 哽咽 | 0.95 |

- 工具可显式传 `speed` 覆盖；`speed_enabled=false` 时恒为 1.0；
- 实测线性且精确：同一句 1.0 → 4.644s、0.9 → 5.146s、1.15 → 4.040s（理论 4.038）；
  e2e 用同一句 0.9 vs 1.1 断言时长比 ≈ 1.22；
- 服务端缓存键含 `speed`，不同语速不会串缓存。

## 句间静音（v0.7.0）

`interval_silence_ms`（0–1000，默认 200）逐请求下发给引擎的 `interval_silence`。
它只作用于**被引擎按 120 token 切开的长文本**（自动语音本来就把 >120 字挡在语音外），
所以日常短回复听不出差别；`/说` 长篇觉得拖时把它调小即可——这比事后削静音（`cap_silence`）更根治，后者会连换气一起削掉。

## 朗读规范的已知偏差

规范第 4 条让模型写 `[停顿x秒]`，但**自动语音路径会把标记剥掉**（不切段是有意的）——
即模型写的停顿只在 `/说` 与 LLM 工具里生效。这是刻意取舍，不是遗漏：
自动回复切段会让每条更长更慢（两段 +1.38s），所以那条路上宁可不切。

## 运行环境要求

| 项 | 要求 | 现状（2026-12-03） |
|---|---|---|
| AstrBot | **4.30.2**；工具 docstring 只认 Google `Args:`，参数类型只用 `string/number/object/array/boolean` | 运行端 + 桌面测试 venv 均 4.30.2 |
| Python | **>=3.12** | 桌面 3.14.7 / 运行端 3.14.10 |
| `docstring_parser` | **0.18.0** | 0.18.0 |
| 第三方包 | `httpx`（AstrBot 自带）；本插件**没有** `requirements.txt`，换环境时靠框架依赖树 | 0.28.1 |
| 服务 | 9883 `aemeath-tts`；`GET /health` **要带 `X-Aemeath-Token`**，无 token 会返回 **401**（别当成服务挂了）；就绪看 `ok` / `state=ready` | 本机 9883 `ok=true`、`state=ready`、`model=v5`、`version=0.3.0` |
| 凭据 | token 文件路径由 `token_file` 配置指定，token 值不写进文档/日志 | 文件存在 |

完整依赖清单、锁文件与复现步骤见 `依赖说明（开发期内部记录）`。

## 已知限制

- `[停顿x秒]` 只在 `/说` 与 LLM 工具里可用；自动语音会把标记与所有方括号内容剥掉再合成（不切段是故意的）。
- 朗读规范只约束「生成」，不保证模型一定听话；真机判据（emoji/括号旁白归零）未验。
- LLM 判情绪是**额外一次调用**（默认 8s 超时），自动语音路径因此多 1–3 秒；关键词表仍是兜底。
- 未做插件侧音频缓存（服务端已有缓存，键含参考音频指纹）。
- 输入超过 `text_max_chars=380` 的工具/指令直接拒绝、自动路径静默跳过，不截断；成品超过约 58 秒或量不出时长时改发音频文件（不是语音条、不切分多条、不新增错误码）。
- 缓存保留策略首启可能删除超 7 天/超上限的旧 WAV（不可恢复，缓存可再生）；`cache_manifest.json` 版本过高/迁移或读取失败时 fail-closed，需移走清单后重载恢复；≤v0.7.7 旧代码不读清单，降级无版本保护。
- QQ 真机（语音条上行）未验证，只验证了本机真框架端到端。
- `trim_breath`（服务端默认开）会按「最后一个语音帧 + 40ms」裁尾，**裁掉的量随内容变化**，
  所以「两个文件时长差」这类判据必须留容差（实测 `[停顿0.5秒]` 差 0.575s，关掉 trim 才是精确 0.500s）。

---

## 许可证

本项目使用 **MIT License**，详见 [LICENSE](LICENSE)。
