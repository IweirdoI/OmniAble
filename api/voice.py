"""离线语音 API（TASK-028 / Issue #36）。

只暴露本机 Windows SAPI 的识别与合成边界：

- ``POST /voice/transcribe``：PCM WAV（base64）→ 文本/置信度/候选。
- ``POST /voice/speak``：文本 + 语速 → WAV（base64），由前端播放和打断。
- ``GET /voice/capabilities``：当前平台是否有可用离线引擎及原因。

音频只在请求内存中处理；路由不写磁盘、不打印音频，也不把无法识别的结果
伪造成成功。非 Windows 环境返回 503 与明确原因。
"""

from __future__ import annotations

import base64
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from src.voice.windows_sapi import (
    MAX_AUDIO_BYTES,
    MAX_PHRASES,
    MAX_TEXT_LENGTH,
    VoiceEngineError,
    VoiceInputError,
    VoiceUnavailable,
    sapi_engine,
)

router = APIRouter(prefix="/voice", tags=["voice"])
engine = sapi_engine


class VoiceTranscribeRequest(BaseModel):
    audio_base64: str = Field(min_length=4, max_length=(MAX_AUDIO_BYTES * 4 // 3) + 64)
    phrases: list[str] = Field(default_factory=list, max_length=MAX_PHRASES)
    locale: str = Field(default="zh-CN", min_length=2, max_length=16)


class VoiceSpeakRequest(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_TEXT_LENGTH)
    rate: int = Field(default=0, ge=-10, le=10)
    locale: str = Field(default="zh-CN", min_length=2, max_length=16)


def _decode_audio(encoded: str) -> bytes:
    try:
        audio = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError) as error:
        raise HTTPException(status_code=422, detail="audio_base64 不是有效 base64。") from error
    if len(audio) > MAX_AUDIO_BYTES:
        raise HTTPException(status_code=413, detail=f"音频超过 {MAX_AUDIO_BYTES} 字节上限。")
    return audio


def _map_voice_error(error: Exception) -> HTTPException:
    if isinstance(error, VoiceInputError):
        return HTTPException(status_code=422, detail=str(error))
    if isinstance(error, VoiceUnavailable):
        return HTTPException(status_code=503, detail=str(error))
    if isinstance(error, VoiceEngineError):
        return HTTPException(status_code=502, detail=str(error))
    return HTTPException(status_code=500, detail="语音引擎失败。")


@router.get("/capabilities")
def voice_capabilities() -> dict[str, Any]:
    """返回本机离线语音引擎状态；不可用时也返回 200 和原因，便于前端降级。

    可用性不仅看 Windows/PowerShell，还检查是否安装了中文 SAPI voice；没有中文
    voice 时提前返回不可用，避免合成阶段才失败。
    """
    capabilities = engine.capabilities()
    if capabilities.get("available"):
        try:
            voices = engine.voices()
        except (VoiceInputError, VoiceUnavailable, VoiceEngineError) as error:
            capabilities = {**capabilities, "available": False,
                            "reason": f"无法读取 SAPI 语音：{error}"}
        else:
            chinese = [item for item in voices
                       if str(item.get("culture", "")).lower().startswith("zh-cn")
                       and item.get("enabled", True)]
            if not chinese:
                capabilities = {**capabilities, "available": False,
                                "reason": "未安装可用的中文 SAPI 语音。"}
            else:
                capabilities = {**capabilities, "chineseVoice": chinese[0].get("name")}
    return capabilities


@router.get("/voices")
def voice_voices() -> dict[str, Any]:
    try:
        return {"voices": engine.voices(), "engine": "windows-sapi", "audio_persisted": False}
    except (VoiceInputError, VoiceUnavailable, VoiceEngineError) as error:
        raise _map_voice_error(error) from error


@router.post("/transcribe")
def voice_transcribe(req: VoiceTranscribeRequest) -> dict[str, Any]:
    audio = _decode_audio(req.audio_base64)
    try:
        result = engine.transcribe_wav(audio, phrases=req.phrases, locale=req.locale)
    except (VoiceInputError, VoiceUnavailable, VoiceEngineError) as error:
        raise _map_voice_error(error) from error
    return {
        **result,
        "audio_persisted": False,
        "audio_bytes": len(audio),
    }


@router.post("/speak")
def voice_speak(req: VoiceSpeakRequest) -> dict[str, Any]:
    try:
        result = engine.synthesize(req.text, rate=req.rate, locale=req.locale)
    except (VoiceInputError, VoiceUnavailable, VoiceEngineError) as error:
        raise _map_voice_error(error) from error
    audio = result.pop("audio")
    return {
        **result,
        "audio_base64": base64.b64encode(audio).decode("ascii"),
        "audio_bytes": len(audio),
        "audio_persisted": False,
    }