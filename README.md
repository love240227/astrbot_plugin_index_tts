# astrbot_plugin_index_tts

把 AstrBot 的文字回复转换成 **IndexTTS** 语音（通过 `aemeath-tts` 兼容 HTTP 服务），支持自动朗读、手动合成与 LLM 工具调用。

- 当前版本：**v0.7.7**
- 许可证：MIT License（见 [LICENSE](LICENSE)）
- 包名：`astrbot_plugin_index_tts`

## 功能

- **自动朗读**：满足条件（纯文本、长度、概率、冷却）的回复自动转成语音发出；可配置字数范围与屏蔽词。
- **手动合成**：`/说 <内容>` 立刻合成一条语音。
- **LLM 工具**：模型可调用 `aemeath_tts(message, emotion?, strength?, speed?)` 自己决定朗读内容。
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
| `text_max_chars` | `380` | 硬上限；超长直接拒绝，不静默截断 |
| `emotion_judge_enabled` / `emotion_judge_provider_id` | 见配置页 | 是否用 LLM 判情绪；provider id 留空用当前会话模型 |

完整项见 WebUI 插件配置页或 `_conf_schema.json`。

## 指令与工具

| 入口 | 说明 |
|---|---|
| `/说 <内容>` | 手动合成一条语音并发出（支持 `[停顿x秒]`） |
| `/语音状态` | 查看服务地址、token 来源、服务 state / queue 等 |
| LLM 工具 `aemeath_tts` | 参数：`message`（文本），可选 `emotion`、`strength`（15–100）、`speed`（0.8–1.5） |

## 自检

```powershell
python -m pip install "astrbot==4.30.5"
python -X utf8 -B tests/selftest.py
```

当前自检：**PASS 535 / FAIL 0**。`tests/e2e_local.py` 需要真实 9883 服务，不在 CI 中运行。

## 数据与隐私

- 插件不保存用户数据；合成音频缓存位于 AstrBot 插件数据目录，由 AstrBot 管理。
- token 不写入日志；不要把真实 token 提交到仓库或 issue。

## 已知限制

- 音色由服务端决定（单一音色），插件不能换声；点名别的音色时会按当前音色说明。
- 长文本会被拒绝而不是截断；按约 0.5 秒/字估算耗时，超时取决于你的机器与服务端实现。
- 开发记录与历史设计见 [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md)。

## 许可证

本项目使用 **MIT License**，详见 [LICENSE](LICENSE)。
