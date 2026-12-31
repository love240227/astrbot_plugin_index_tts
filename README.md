# astrbot_plugin_index_tts

把 AstrBot 的文字回复转换成 **IndexTTS** 语音（通过 `aemeath-tts` 兼容 HTTP 服务），支持自动朗读、手动合成与 LLM 工具调用。

- 当前版本：**v0.7.8**
- 许可证：MIT License（见 [LICENSE](LICENSE)）
- 包名：`astrbot_plugin_index_tts`

## 功能

- **自动朗读**：满足条件（纯文本、长度、概率、冷却）的回复自动转成语音发出；可配置字数范围与屏蔽词。
- **手动合成**：`/说 <内容>` 立刻合成一条语音；成品超过约 58 秒或量不出时长时改发音频文件并说明原因，不截断、不切分。
- **LLM 工具**：模型可调用 `aemeath_tts(message, emotion?, strength?, speed?)` 自己决定朗读内容。
- **显式入口权限与限流**：`/说` 与 LLM 工具共用权限判断与限流器（默认全员可用，可切到仅管理员/白名单；默认每用户 + 每会话 90 秒冷却、每会话最多 2 条在途）；自动朗读不占配额。
- **缓存治理**：WAV 缓存带版本清单 `cache_manifest.json`，按个数/字节/天数保留（默认 100 个 / 200MB / 7 天），写入与清理在线程里执行。
- **情绪与语速**：六档情绪（日常 / 活泼 / 压住情绪 / 哽咽 / 激烈 / 自信），可选用 LLM 判情绪（失败回退关键词）。
- **朗读规范注入**：可让模型直接写成适合朗读的文字；自动路径不切段，`/说` 与工具支持 `[停顿x秒]`。
- **熔断与退避**：语音服务不可用时不会拖垮正常文字回复。

## 前置条件：`aemeath-tts` 兼容服务（不在本仓库）

本插件只做编排，不含模型与 TTS 引擎。需要你自行准备一个实现以下接口的服务（项目里使用的实现叫 `aemeath-tts`，IndexTTS2 音色）：

| 接口 | 说明 |
|---|---|
| `GET /health` | 返回 JSON 状态；就绪看 `state=ready`（或对应 ready 字段） |
| `POST /tts` | 传入文本等参数，返回 WAV 音频字节 |
| `POST /prewarm` | 可选：让服务提前加载模型 |

请求带 `X-Aemeath-Token` 头。token 的查找顺序：

1. 插件配置 `token_file`（绝对路径）；
2. 环境变量 `AEMEATH_TOKEN`；
3. `AstrBot/data/aemeath-tts/token.txt`；
4. `../aemeath-tts/token.txt`（相对 AstrBot 工作目录）。

服务默认地址：`http://127.0.0.1:9883`。**把服务跑起来、放好 token、确保 `/health` 就绪后再启用自动朗读。**

## 环境与依赖

- AstrBot ≥ 4.0.0（在 4.30.5 上验证），Python ≥ 3.12。
- 无额外 requirements（使用 AstrBot 自带的 `httpx` 等）。
- 服务端需要自己的 GPU/模型环境，由你的 TTS 服务负责。

## 安装

1. AstrBot WebUI → 插件 → 从 GitHub 安装 `https://github.com/love240227/astrbot_plugin_index_tts`；或把仓库放到 `AstrBot/data/plugins/astrbot_plugin_index_tts/`。
2. 重启 / 重载插件。
3. 在插件配置页填 `base_url`（和需要时的 `token_file`），先用 `/语音状态` 确认服务就绪。

## 关键配置

| 配置键 | 默认 | 说明 |
|---|---|---|
| `enabled` | `true` | 总开关 |
| `base_url` | `http://127.0.0.1:9883` | aemeath-tts 兼容服务地址 |
| `token_file` | 空 | token 文件绝对路径；留空按上面顺序自动查找 |
| `request_timeout` | `240` | 单次合成超时（秒）；冷启动可能要 20~50 秒 |
| `auto_enabled` | 见配置页 | 是否自动把文字回复转成语音 |
| `auto_tts_prob` | `0.2` | 自动朗读概率（同一轮只掷一次） |
| `auto_max_msg_len` / `auto_min_chars` | 见配置页 | 自动朗读的字数上下限 |
| `auto_cooldown_seconds` | 见配置页 | 同一会话两条语音的最小间隔 |
| `blocked_words` | 空 | 回复含这些词就整条不朗读（工具/指令不受限） |
| `emotion_enabled` / `emotion_default` | 见配置页 | 是否按情绪选音色风格 / 默认情绪「日常」 |
| `text_max_chars` | `380` | 输入字数硬上限；超长直接拒绝，不静默截断。按合成耗时预算设定，**不是成品时长上限**（成品超 58 秒改发文件） |
| `emotion_judge_enabled` / `emotion_judge_provider_id` | 见配置页 | 是否用 LLM 判情绪；provider id 留空用当前会话模型 |
| `explicit_admin_only` | `false` | 显式语音入口（`/说` 与工具）仅管理员/白名单可用；默认关闭 = 全员可用。管理员始终允许，自动朗读不受约束 |
| `explicit_whitelist` | `[]` | 允许使用显式语音的用户 ID 列表；仅 `explicit_admin_only=true` 时生效（按用户 ID 跨会话匹配，管理员始终允许） |
| `explicit_cooldown_seconds` | `90` | 同一用户、同一会话两条显式语音的最小间隔（秒）；`/说` 与工具共用，`0`=关闭冷却；自动朗读有独立冷却 |
| `explicit_queue_limit` | `2` | 同一会话同时排队/合成的显式语音上限（含正在合成的一条）；`0`=不限制 |
| `cache_max_files` | `100` | `tts_*.wav` 最多保留个数；`0`=不限制 |
| `cache_max_mb` | `200` | `tts_*.wav` 总大小上限（MB）；`0`=不限制 |
| `cache_max_age_days` | `7` | `tts_*.wav` 最大保留天数；`0`=不限制；启动与每小时清理时删除超龄文件 |

完整项见 WebUI 插件配置页或 `_conf_schema.json`。

## 指令与工具

| 入口 | 说明 |
|---|---|
| `/说 <内容>` | 手动合成一条语音并发出（支持 `[停顿x秒]`）；成品超过约 58 秒或量不出时长时改发音频文件并附说明 |
| `/语音状态` | 查看服务地址、token 来源、服务 state / queue 等；管理员详情额外显示缓存统计（文件数/大小/上限） |
| LLM 工具 `aemeath_tts` | 参数：`message`（文本），可选 `emotion`、`strength`（15–100）、`speed`（0.8–1.5） |

### 显式入口权限与限流（v0.7.8）

- **权限**：默认全员可用；`explicit_admin_only=true` 时仅框架管理员或 `explicit_whitelist` 中的用户 ID 可用（管理员始终允许）。`/说` 与 LLM 工具共用同一判断，防止只限 `/说` 时模型调用工具绕过；自动朗读不检查该权限。
- **冷却**：同一用户（`平台:用户ID`）与同一会话（群聊整群一个桶、私聊各自一个桶）都受 `explicit_cooldown_seconds` 限制（默认 90 秒，`0` 关闭）。`/说` 与工具共用；成功从完成时刻起算，失败/取消不占冷却。
- **排队上限**：同一会话“已准入但未结束”的显式请求达到 `explicit_queue_limit`（默认 2，`0` 不限）时，新请求直接收到稍后再试的提示。
- 工具被权限/冷却/排队拒绝时，同一轮对话内后续再调用会直接收到“这一轮先不发语音了”的短句，不再触发合成；新一轮重新判定。

### 语音条时长与音频文件兜底（v0.7.8）

- 合成后用标准库 `wave` 读成品 WAV 头量时长，**不用 ffprobe**。阈值固定 `58.0` 秒（与 link_parse 的语音条口径一致，留出 QQ 约 60 秒上限的余量，不提供配置项）。
- `<= 58.0` 秒：发语音条（Record）；`> 58.0` 秒：**不切分、不发多条语音**，改发音频文件（File），并在 `/说` / 工具的消息链与自动朗读的回复链里附一句说明（如“这段语音约 70 秒，超过语音条 58 秒上限，已改发音频文件”）。
- 量不出时长（非 WAV / 截断 / 0 帧等）：同样改发音频文件，说明“无法确认时长，已改发音频文件”。
- 整段 WAV 仍按原逻辑保存进缓存（即使改发文件），由缓存保留策略清理。

## 自检

```powershell
python -m pip install "astrbot==4.30.5"
python -X utf8 -B tests/selftest.py
```

当前自检：**PASS 943 / FAIL 0**。`tests/e2e_local.py` 需要真实 9883 服务，不在 CI 中运行。

## 数据与隐私

- 插件不保存用户数据；合成音频缓存位于 AstrBot 插件数据目录（`data/plugin_data/astrbot_plugin_index_tts/`，`tts_*.wav`），由 AstrBot 管理。
- **缓存保留**：默认最多保留 `cache_max_files=100` 个、总大小 `cache_max_mb=200` MB、最长 `cache_max_age_days=7` 天，任一超限即从最旧删起；任一值设为 `0` 表示关闭该项限制。启动与每小时各清理一次，只处理 `tts_*.wav`；最近 **10 分钟**内修改的文件与当前批次/正在写入的文件受保护，不删。**升级到 v0.7.8 后首次启动可能立即删除超过 7 天（或超过个数/字节上限）的旧 WAV**，缓存可再生、删除不可恢复；需要保留旧文件请先备份该目录。极端情况下平台发送队列积压超过 10 分钟并恰好触发清理，待发送文件仍可能被删（低概率）。
- **清单与版本**：缓存目录下有 `cache_manifest.json`，声明 `schema_version`（当前为 `1`）、`owner=astrbot_plugin_index_tts`、`kind=tts_wav_cache`；不列逐文件 entries，统计/清理实时扫描。清单缺失（旧缓存/首次运行）自动补 v1 并保留全部旧 `tts_*.wav`；损坏的清单会先隔离为 `cache_manifest.json.bad-<时间>` 再重建 v1；清单版本高于当前、迁移失败或读取失败时 **fail-closed**：停用缓存读写与清理（不合成、不写不删、保留原文件），`/说` 与工具返回“语音缓存暂时不可用”文案，`/语音状态` 显示 `缓存：不可用[cache_schema_newer]` / `缓存：不可用[cache_manifest_error]` 等。
- **故障恢复**：管理员移走（或删除）`cache_manifest.json` 后重载插件即可重建 v1 清单；旧 WAV 仍保留。`.bad-*` 隔离件是故障证据，不参与统计/清理，由管理员自行处理。
- **降级限制**：v0.7.8 之前的旧代码（≤v0.7.7）不读 `cache_manifest.json`，只按 `tts_*.wav` glob 清理；降级回旧版本时没有清单版本保护（不会停用缓存），必要时请备份缓存目录或回退代码。未来结构变化时递增 `CACHE_SCHEMA_VERSION` 并在 `core/cache.py` 的 `MIGRATIONS` 注册纯函数迁移（见 docs/DEVELOPMENT.md）。
- token 不写入日志；不要把真实 token 提交到仓库或 issue。

## 已知限制

- 音色由服务端决定（单一音色），插件不能换声；点名别的音色时会按当前音色说明。
- 输入超过 `text_max_chars=380` 字会被明确拒绝而不是截断；按约 0.5 秒/字估算耗时，超时取决于你的机器与服务端实现。
- 成品超过约 58 秒或量不出时长时会改发音频文件（不是语音条，也不切分多条）；音频文件能否正常接收取决于平台适配器（aiocqhttp 会逐条发送）。平台发送队列积压超过 10 分钟且触发清理时，待发送缓存文件仍可能被删（低概率）。
- 限流状态是插件实例内存态：配置保存/重载后清零，不支持跨进程/多实例共享；管理员不豁免冷却（需要豁免请设 `explicit_cooldown_seconds=0`）。
- 开发记录与历史设计见 [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md)。

## 许可证

本项目使用 **MIT License**，详见 [LICENSE](LICENSE)。
