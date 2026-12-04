"""离线 Windows SAPI 语音适配（TASK-028 / Issue #36）。

只负责“音频字节 ↔ 文本”的本地引擎边界，不保存原始音频：

- ``transcribe_wav``：把浏览器/录音端生成的 PCM WAV 交给 Windows
  ``System.Speech`` 识别；可传命令候选短语（choices）或留空使用听写语法。
- ``synthesize``：用已安装的离线中文语音合成 WAV，交由前端播放；语速映射到
  SAPI 的 -10..10。
- 实际调用 ``scripts/voice/windows_sapi.ps1``，通过 stdin/stdout 传 JSON；
  音频只在内存中，不落盘、不写日志。

非 Windows、缺少 PowerShell/System.Speech 或脚本不存在时，适配器明确返回
不可用，而不是伪造识别/播报成功。测试可注入 ``runner`` 替换真实进程。
"""

from __future__ import annotations

import base64
import json
import platform
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SCRIPT = PROJECT_ROOT / "scripts" / "voice" / "windows_sapi.ps1"
MAX_AUDIO_BYTES = 2_000_000
MAX_TEXT_LENGTH = 500
MAX_PHRASES = 64
MAX_PHRASE_LENGTH = 80

Runner = Callable[[dict[str, Any]], dict[str, Any]]


class VoiceUnavailable(RuntimeError):
    """当前主机没有可用的离线语音引擎。"""


class VoiceInputError(ValueError):
    """调用方传入的音频、文本或短语不合法。"""


class VoiceEngineError(RuntimeError):
    """SAPI 子进程返回了错误。"""


def _powershell() -> str | None:
    if platform.system() != "Windows":
        return None
    return shutil.which("powershell.exe") or shutil.which("powershell") or shutil.which("pwsh")


def _validate_wav(audio: bytes) -> None:
    if not isinstance(audio, (bytes, bytearray)):
        raise VoiceInputError("audio 必须是 WAV 字节。")
    if len(audio) < 44:
        raise VoiceInputError("音频太短，无法识别。")
    if len(audio) > MAX_AUDIO_BYTES:
        raise VoiceInputError(f"音频超过 {MAX_AUDIO_BYTES} 字节上限。")
    if audio[:4] != b"RIFF" or audio[8:12] != b"WAVE":
        raise VoiceInputError("音频必须是 RIFF/WAVE 格式。")


def _validate_phrases(phrases: list[str] | tuple[str, ...]) -> list[str]:
    if phrases is None:
        return []
    if not isinstance(phrases, (list, tuple)):
        raise VoiceInputError("phrases 必须是字符串列表。")
    if len(phrases) > MAX_PHRASES:
        raise VoiceInputError(f"命令候选最多 {MAX_PHRASES} 条。")
    cleaned: list[str] = []
    for phrase in phrases:
        if not isinstance(phrase, str):
            raise VoiceInputError("phrases 只能包含字符串。")
        value = phrase.strip()
        if not value:
            continue
        if len(value) > MAX_PHRASE_LENGTH:
            raise VoiceInputError(f"单条命令候选不能超过 {MAX_PHRASE_LENGTH} 字。")
        if value not in cleaned:
            cleaned.append(value)
    return cleaned


class SapiEngine:
    """Windows SAPI 的薄适配器；真实进程可用 ``runner`` 替换。"""

    def __init__(self, *, runner: Runner | None = None, script: Path | None = None) -> None:
        self.script = Path(script or DEFAULT_SCRIPT)
        self._runner = runner or self._run_script

    def capabilities(self) -> dict[str, Any]:
        powershell = _powershell()
        available = bool(powershell and self.script.is_file())
        reason = None
        if platform.system() != "Windows":
            reason = "仅 Windows 提供 System.Speech 离线引擎。"
        elif not powershell:
            reason = "找不到 Windows PowerShell。"
        elif not self.script.is_file():
            reason = f"缺少语音脚本：{self.script.name}。"
        return {
            "available": available,
            "engine": "windows-sapi",
            "platform": platform.system(),
            "reason": reason,
            "audio_persisted": False,
        }

    def _run_script(self, payload: dict[str, Any]) -> dict[str, Any]:
        powershell = _powershell()
        if not powershell:
            raise VoiceUnavailable("Windows SAPI 不可用。")
        if not self.script.is_file():
            raise VoiceUnavailable("缺少 Windows SAPI 脚本。")
        requested = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            process = subprocess.run(
                [powershell, "-NoLogo", "-NoProfile", "-NonInteractive",
                 "-ExecutionPolicy", "Bypass", "-File", str(self.script)],
                input=requested, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=30, cwd=str(PROJECT_ROOT),
            )
        except subprocess.TimeoutExpired as error:
            raise VoiceEngineError("语音引擎超时。") from error
        except OSError as error:
            raise VoiceUnavailable("无法启动 Windows PowerShell。") from error
        stdout = process.stdout.decode("utf-8", errors="replace").strip()
        stderr = process.stderr.decode("utf-8", errors="replace").strip()
        if not stdout:
            raise VoiceEngineError(stderr[-300:] or "语音引擎没有返回结果。")
        line = stdout.splitlines()[-1]
        try:
            result = json.loads(line)
        except ValueError as error:
            raise VoiceEngineError("语音引擎返回了无法解析的结果。") from error
        if not isinstance(result, dict):
            raise VoiceEngineError("语音引擎返回格式错误。")
        if result.get("ok") is not True:
            raise VoiceEngineError(str(result.get("error") or "语音引擎失败。"))
        return result

    def transcribe_wav(
        self, audio: bytes, *, phrases: list[str] | tuple[str, ...] = (),
        locale: str = "zh-CN",
    ) -> dict[str, Any]:
        _validate_wav(audio)
        clean_phrases = _validate_phrases(phrases)
        if not isinstance(locale, str) or not locale.strip():
            raise VoiceInputError("locale 不能为空。")
        result = self._runner({
            "mode": "recognize",
            "audio_base64": base64.b64encode(audio).decode("ascii"),
            "phrases": clean_phrases,
            "locale": locale.strip(),
        })
        if result.get("ok") is not True:
            raise VoiceEngineError(str(result.get("error") or "语音引擎失败。"))
        text = result.get("text")
        confidence = result.get("confidence")
        if not isinstance(text, str) or not isinstance(confidence, (int, float)):
            raise VoiceEngineError("识别结果缺少 text/confidence。")
        alternatives = result.get("alternatives")
        if not isinstance(alternatives, list):
            alternatives = []
        return {
            "text": text,
            "confidence": max(0.0, min(1.0, float(confidence))),
            "alternatives": alternatives[:5],
            "locale": result.get("locale", locale),
            "grammar": result.get("grammar", "choices" if clean_phrases else "dictation"),
            "engine": "windows-sapi",
        }

    def synthesize(self, text: str, *, rate: int = 0, locale: str = "zh-CN") -> dict[str, Any]:
        if not isinstance(text, str) or not text.strip():
            raise VoiceInputError("播报文本不能为空。")
        if len(text) > MAX_TEXT_LENGTH:
            raise VoiceInputError(f"播报文本不能超过 {MAX_TEXT_LENGTH} 字。")
        if type(rate) is not int or rate < -10 or rate > 10:
            raise VoiceInputError("rate 必须是 -10..10 的整数。")
        if not isinstance(locale, str) or not locale.strip():
            raise VoiceInputError("locale 不能为空。")
        result = self._runner({
            "mode": "synthesize", "text": text, "rate": rate,
            "locale": locale.strip(),
        })
        if result.get("ok") is not True:
            raise VoiceEngineError(str(result.get("error") or "语音引擎失败。"))
        encoded = result.get("audio_base64")
        if not isinstance(encoded, str) or not encoded:
            raise VoiceEngineError("合成结果缺少音频。")
        try:
            audio = base64.b64decode(encoded, validate=True)
        except (ValueError, TypeError) as error:
            raise VoiceEngineError("合成音频不是有效 base64。") from error
        _validate_wav(audio)
        return {
            "audio": audio,
            "mime": "audio/wav",
            "voice": result.get("voice"),
            "rate": rate,
            "engine": "windows-sapi",
        }

    def voices(self) -> list[dict[str, Any]]:
        result = self._runner({"mode": "voices"})
        voices = result.get("voices")
        return voices if isinstance(voices, list) else []


engine = SapiEngine()
sapi_engine = engine