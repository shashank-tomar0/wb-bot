"""SIE speech-to-text for WhatsApp voice notes.

WhatsApp sends voice notes as audio/ogg (opus). SIE speech models take one `audio` item on `extract` and return
the transcript in `result["data"]["text"]`. Parakeet reads 16 kHz mono wav, so anything that is not already wav
is converted with ffmpeg first;
16 kHz mono 16-bit wav is sent as is.

Runtime dependency: the `ffmpeg` binary on PATH (e.g. `apt install ffmpeg`). 16 kHz mono wav input skips it.
"""

from __future__ import annotations

import io
import shutil
import subprocess
import tempfile
import wave
from pathlib import Path

from sie_sdk import SIEClient

_WAV_CONTENT_TYPES = {"audio/wav", "audio/x-wav", "audio/wave", "audio/vnd.wave"}


class TranscriptionError(RuntimeError):
    """The voice note could not be turned into a non-empty transcript."""


class FfmpegNotFoundError(TranscriptionError):
    """ffmpeg is needed to convert the voice note to wav and is not installed."""


class SieTranscriber:
    """`ports.Transcriber` backed by SIE `extract` with an audio item."""

    def __init__(self, client: SIEClient, model: str, *, ffmpeg: str = "ffmpeg", ffmpeg_timeout_s: float = 30.0):
        self._client = client
        self._model = model
        self._ffmpeg = ffmpeg
        self._ffmpeg_timeout_s = ffmpeg_timeout_s

    def transcribe(self, audio: bytes, content_type: str) -> str:
        if not audio:
            raise TranscriptionError("empty audio")
        wav = audio if _is_16k_mono_wav(audio, content_type) else self._to_wav(audio)
        result = self._client.extract(self._model, {"audio": {"data": wav, "format": "wav"}})
        error = result.get("error")
        if error:
            raise TranscriptionError(f"SIE {self._model} failed: {error.get('code')}: {error.get('message')}")
        text = (result.get("data") or {}).get("text")
        if not isinstance(text, str) or not text.strip():
            raise TranscriptionError(f"SIE {self._model} returned no transcript")
        return text.strip()

    def _to_wav(self, audio: bytes) -> bytes:
        binary = shutil.which(self._ffmpeg)
        if binary is None:
            raise FfmpegNotFoundError(
                f"ffmpeg not found ({self._ffmpeg!r}); install it to transcribe non-wav voice notes, "
                "e.g. `apt install ffmpeg`"
            )
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "audio.wav"
            cmd = [binary, "-nostdin", "-hide_banner", "-loglevel", "error", "-i", "pipe:0"]
            cmd += ["-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", "-f", "wav", "-y", str(out)]
            try:
                proc = subprocess.run(cmd, input=audio, capture_output=True, timeout=self._ffmpeg_timeout_s)
            except subprocess.TimeoutExpired as e:
                raise TranscriptionError(f"ffmpeg timed out after {self._ffmpeg_timeout_s}s") from e
            if proc.returncode != 0 or not out.exists():
                detail = proc.stderr.decode(errors="replace").strip()[-500:]
                raise TranscriptionError(f"ffmpeg could not convert audio (exit {proc.returncode}): {detail}")
            return out.read_bytes()


def _is_16k_mono_wav(audio: bytes, content_type: str) -> bool:
    if content_type.split(";", 1)[0].strip().lower() not in _WAV_CONTENT_TYPES:
        return False
    try:
        with wave.open(io.BytesIO(audio)) as w:
            return (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (16000, 1, 2)
    except (wave.Error, EOFError):
        return False
