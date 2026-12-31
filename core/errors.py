"""错误码 → 中文文案（服务端返回的 kind）。"""

MESSAGES = {
    "empty_text": "没有可朗读的文字。",
    "too_long": "这段太长了，超过 1200 字。",
    "too_long_estimate": "这段念完太久（超出单次合成预算），分几段发吧。",
    "bad_emotion": "情绪名不认识。",
    "bad_vector": "情绪向量不合法。",
    "bad_strength": "情绪强度需在 15–100。",
    "bad_speed": "语速需在 0.8–1.5。",
    "bad_model": "语音模型只支持 v5。",
    "unsupported_markup": "文本里不支持【】或停顿标记。",
    "emotion_vector_conflict": "情绪和向量只能二选一。",
    "unauthorized": "语音服务鉴权失败，检查 token。",
    "forbidden_client": "当前机器不在语音服务白名单里。",
    "not_ready": "语音模型在重新加载（空闲后会卸载），稍等一下再试。",
    "busy": "语音队列忙，稍后再试。",
    "timeout": "语音生成超时。",
    "synthesis_failed": "语音生成失败。",
    "connect_error": "连不上语音服务。",
    # 缓存目录不可写：以前这里是裸 OSError，工具路径直接炸成框架错误。
    "cache_error": "语音缓存目录不可写，检查 data/plugin_data 的权限与磁盘空间。",
    # 缓存清单版本过高/迁移或读取失败时 fail-closed：不合成、不写不删缓存。
    "cache_blocked": "语音缓存暂时不可用（正在保护缓存或清单异常），请联系管理员。",
    # 熔断期间的自合成错误码：服务连不上、本轮不再真打网络。
    # 文案刻意写「先用文字」，让模型知道这次是降级而不是自己用错了工具。
    "unavailable": "语音服务暂时连不上，这条先用文字了。",
}


class TTSError(Exception):
    def __init__(self, kind: str, detail: str = ""):
        self.kind = kind
        self.detail = detail
        super().__init__(MESSAGES.get(kind, "语音服务出错。"))

    @property
    def text(self) -> str:
        return MESSAGES.get(self.kind, "语音服务出错。")
