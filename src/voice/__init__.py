"""离线语音能力（TASK-028）：Windows SAPI 适配与语音交互契约。"""

from src.voice.windows_sapi import (
    SapiEngine,
    VoiceEngineError,
    VoiceInputError,
    VoiceUnavailable,
    engine as sapi_engine,
)

__all__ = [
    "SapiEngine",
    "VoiceEngineError",
    "VoiceInputError",
    "VoiceUnavailable",
    "sapi_engine",
]