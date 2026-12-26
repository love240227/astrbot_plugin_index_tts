"""LLM 侧朗读规范：让回复天生好念，不靠事后清洗（治理清单 E1）。

为什么必须有这一段：`core/text.py` 只能剥掉 emoji、markdown 符号与 `【…】`，
**剥不掉中文括号旁白（（小声））和「用××语气说」这类指令** —— 这两类会被原样念出来。
依据是作者速查表 `E:\\AI\\model\\index-tts\\提示词速查表.txt`：

- 第 5 条：普通文字「用愤怒语气说」会被当作台词读出；不支持 SSML/未知标记。
- 第 7 条：想要流利，先按完整语意写句子，不要在每个词之间加逗号或停顿。

本模块**不 import astrbot**：纯函数，离线自检直接可测。
"""

# 判重标记。main.py 用它判断本轮 system_prompt 里是否已经有这段
# （`on_llm_request` 会被多个插件叠加，重复注入只会让提示词越来越长）。
HEADING = "# 你的回复可能会被读出来"

DEFAULT_VOICE_STYLE = """\
# 你的回复可能会被读出来

你的文字有时会被直接念成语音发出去（原样念，不是先改写再念）。所以写回复时按下面六条来：

1. 按完整意思写句子，用，。？！… 断句；不要为了停顿在每个词后面加逗号。
2. 不用 emoji、颜文字、markdown（星号、井号、反引号、短横线列表）、代码块、表格、网址。
3. 不写括号里的动作或旁白（包括心理描写），比如（小声）（叹气）（笑）；括号里的字会被原样念出来。
4. 回复正文里不要写 [停顿0.5秒] 这类标记 —— 它只在语音里有用，正文里会原样露出来；
   停顿靠标点就够。只有给语音工具的念稿（message 参数）才可以按工具说明写停顿标记。
5. 不写"用××语气说""请用××的声音念"这类指令；情绪由语音参数控制，写进正文会被当成台词念。
6. 想让这句话被念出来，就尽量控制在 {max_len} 字以内（超过就只会发文字）；对方明确要长篇时不受这条限制。
"""


def build(custom: str = "", max_len: int = 120) -> str:
    """返回要注入的规范文本：配置里写了就用配置，留空用内置默认。

    `max_len` 由调用方传入 `auto_max_msg_len`，**不要在这里再写一个 120**：
    同一默认值写两处，改配置后提示词就会开始说谎（工作区教训 #11）。
    自定义文案原样返回，不套占位符（用户可能在里面写花括号）。
    """
    text = str(custom or "").strip()
    if text:
        return text
    try:
        limit = int(max_len)
    except (TypeError, ValueError):
        limit = 120
    return DEFAULT_VOICE_STYLE.format(max_len=limit)


def already_injected(system_prompt: str = "") -> bool:
    """本轮 system_prompt 里是否已经有这段（按标题判，不用整段比对）。"""
    return HEADING in str(system_prompt or "")
