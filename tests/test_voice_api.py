import base64
import platform

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import voice as voice_api
from src.voice.windows_sapi import (
    SapiEngine,
    VoiceEngineError,
    VoiceInputError,
    MAX_TEXT_LENGTH,
)


def _wav_bytes(frames: int = 160) -> bytes:
    data = b"\x00\x00" * frames
    header = bytearray(44)
    header[0:4] = b"RIFF"
    header[4:8] = (36 + len(data)).to_bytes(4, "little")
    header[8:12] = b"WAVE"
    header[12:16] = b"fmt "
    header[16:20] = (16).to_bytes(4, "little")
    header[20:22] = (1).to_bytes(2, "little")
    header[22:24] = (1).to_bytes(2, "little")
    header[24:28] = (16000).to_bytes(4, "little")
    header[28:32] = (32000).to_bytes(4, "little")
    header[32:34] = (2).to_bytes(2, "little")
    header[34:36] = (16).to_bytes(2, "little")
    header[36:40] = b"data"
    header[40:44] = len(data).to_bytes(4, "little")
    return bytes(header) + data


class FakeEngine:
    def __init__(self):
        self.payloads = []

    def capabilities(self):
        return {"available": True, "engine": "fake", "audio_persisted": False}

    def voices(self):
        return [{"name": "Fake Chinese", "culture": "zh-CN", "enabled": True}]

    def transcribe_wav(self, audio, *, phrases=(), locale="zh-CN"):
        assert audio.startswith(b"RIFF")
        return {
            "text": phrases[0] if phrases else "听写内容",
            "confidence": 0.93,
            "alternatives": [],
            "locale": locale,
            "grammar": "choices" if phrases else "dictation",
            "engine": "fake",
        }

    def synthesize(self, text, *, rate=0, locale="zh-CN"):
        self.payloads.append((text, rate))
        return {"audio": _wav_bytes(), "mime": "audio/wav", "voice": "Fake Chinese",
                "rate": rate, "engine": "fake"}


def test_sapi_engine_uses_injected_runner_and_never_returns_audio_metadata_only():
    calls = []

    def runner(payload):
        calls.append(payload)
        if payload["mode"] == "synthesize":
            return {
                "ok": True, "audio_base64": base64.b64encode(_wav_bytes()).decode(),
                "voice": "Fake", "rate": payload["rate"],
            }
        return {
            "ok": True, "text": "打开任务", "confidence": 0.98,
            "alternatives": [{"text": "打开任务", "confidence": 0.98}],
            "locale": payload["locale"], "grammar": "choices",
        }

    engine = SapiEngine(runner=runner)
    result = engine.transcribe_wav(_wav_bytes(), phrases=["打开任务", "停止执行"])
    assert result["text"] == "打开任务"
    assert result["confidence"] == 0.98
    assert calls[0]["mode"] == "recognize"
    assert calls[0]["audio_base64"] == base64.b64encode(_wav_bytes()).decode()
    spoken = engine.synthesize("请确认", rate=2)
    assert spoken["audio"] == _wav_bytes()
    assert result.get("audio") is None
    assert calls[1]["mode"] == "synthesize"


def test_sapi_engine_rejects_bad_inputs_before_starting_a_process():
    checked = []
    engine = SapiEngine(runner=lambda payload: checked.append(payload) or {"ok": True})
    with pytest.raises(VoiceInputError):
        engine.transcribe_wav(b"not-a-wav")
    with pytest.raises(VoiceInputError):
        engine.synthesize("")
    with pytest.raises(VoiceInputError):
        engine.synthesize("x" * (MAX_TEXT_LENGTH + 1))
    with pytest.raises(VoiceInputError):
        engine.synthesize("ok", rate=11)
    assert checked == []


def test_sapi_runner_error_is_visible_not_faked():
    def runner(payload):
        return {"ok": False, "error": "no audio device"}

    engine = SapiEngine(runner=runner)
    with pytest.raises(VoiceEngineError, match="no audio device"):
        engine.synthesize("你好")


def test_voice_api_transcribe_and_speak_round_trip_without_audio_persistence():
    fake = FakeEngine()
    original = voice_api.engine
    voice_api.engine = fake
    try:
        app = FastAPI()
        app.include_router(voice_api.router)
        client = TestClient(app)
        capabilities = client.get("/voice/capabilities")
        assert capabilities.status_code == 200
        assert capabilities.json()["available"] is True

        transcribed = client.post("/voice/transcribe", json={
            "audio_base64": base64.b64encode(_wav_bytes()).decode(),
            "phrases": ["打开任务"],
            "locale": "zh-CN",
        })
        assert transcribed.status_code == 200
        payload = transcribed.json()
        assert payload["text"] == "打开任务"
        assert payload["audio_persisted"] is False
        assert "audio_base64" not in payload

        spoken = client.post("/voice/speak", json={"text": "请确认", "rate": 2})
        assert spoken.status_code == 200
        assert base64.b64decode(spoken.json()["audio_base64"]).startswith(b"RIFF")
        assert spoken.json()["audio_persisted"] is False
        assert fake.payloads == [("请确认", 2)]
    finally:
        voice_api.engine = original


def test_voice_api_rejects_invalid_audio_as_422():
    fake = FakeEngine()
    original = voice_api.engine
    voice_api.engine = fake
    try:
        app = FastAPI()
        app.include_router(voice_api.router)
        client = TestClient(app)
        response = client.post("/voice/transcribe", json={
            "audio_base64": "not-base64!", "phrases": [], "locale": "zh-CN",
        })
        assert response.status_code == 422
    finally:
        voice_api.engine = original


def test_api_reports_unavailable_engine_as_503():
    class Unavailable:
        def capabilities(self):
            return {"available": False, "engine": "windows-sapi", "reason": "not windows"}

        def synthesize(self, *args, **kwargs):
            from src.voice.windows_sapi import VoiceUnavailable
            raise VoiceUnavailable("not windows")

        def transcribe_wav(self, *args, **kwargs):
            from src.voice.windows_sapi import VoiceUnavailable
            raise VoiceUnavailable("not windows")

    original = voice_api.engine
    voice_api.engine = Unavailable()
    try:
        app = FastAPI()
        app.include_router(voice_api.router)
        client = TestClient(app)
        response = client.post("/voice/speak", json={"text": "你好"})
        assert response.status_code == 503
        assert "not windows" in response.json()["detail"]
    finally:
        voice_api.engine = original


def test_capabilities_rejects_a_host_without_chinese_voice():
    class NoChinese(FakeEngine):
        def voices(self):
            return [{"name": "English", "culture": "en-US", "enabled": True}]

    original = voice_api.engine
    voice_api.engine = NoChinese()
    try:
        app = FastAPI()
        app.include_router(voice_api.router)
        response = TestClient(app).get("/voice/capabilities")
        assert response.status_code == 200
        assert response.json()["available"] is False
        assert "中文" in response.json()["reason"]
    finally:
        voice_api.engine = original


@pytest.mark.skipif(platform.system() != "Windows", reason="Windows SAPI only")
def test_real_windows_sapi_round_trip_with_synthetic_audio():
    engine = SapiEngine()
    if not engine.capabilities()["available"]:
        pytest.skip("Windows SAPI unavailable")
    try:
        voices = engine.voices()
    except VoiceEngineError as error:
        pytest.skip(f"Windows SAPI voices unavailable: {error}")
    if not any(str(item.get("culture", "")).lower().startswith("zh-cn") for item in voices):
        pytest.skip("Chinese SAPI voice unavailable")
    try:
        synthesized = engine.synthesize("打开任务", rate=0)
        result = engine.transcribe_wav(
            synthesized["audio"], phrases=["打开任务", "停止执行", "确认提交"],
        )
    except VoiceEngineError as error:
        pytest.skip(f"Windows SAPI audio device unavailable: {error}")
    assert result["text"].replace(" ", "") == "打开任务"
    assert result["confidence"] >= 0.6
    assert result["engine"] == "windows-sapi"