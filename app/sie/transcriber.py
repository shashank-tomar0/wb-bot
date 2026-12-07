"""SIE speech-to-text for WhatsApp voice notes.

WhatsApp sends voice notes as audio/ogg (opus). SIE speech models take one `audio` item on `extract`
(`{"data": <original bytes>, "format": <file extension>}`) and return the transcript in `result["data"]["text"]`.
The default model, Whisper (openai/whisper-large-v3-turbo), reads ogg, mp3, m4a, wav and webm, so those are sent
as is. Any other content type (e.g. audio/amr, audio/3gpp) is converted with ffmpeg to 16 kHz mono wav first.

Runtime dependency: the `ffmpeg` binary on PATH (e.g. `apt install ffmpeg`), only for content types outside
`_DIRECT_FORMATS`.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

from sie_sdk import SIEClient

# content type (lowercase, parameters stripped) -> SIE audio format the model reads without conversion
_DIRECT_FORMATS = {
    "audio/ogg": "ogg",
    "audio/mpeg": "mp3",
    "audio/mp4": "m4a",
    "audio/x-m4a": "m4a",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/vnd.wave": "wav",
    "audio/webm": "webm",
}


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
        fmt = _DIRECT_FORMATS.get(content_type.split(";", 1)[0].strip().lower())
        if fmt is None:
            audio, fmt = self._to_wav(audio), "wav"
        result = self._client.extract(self._model, {"audio": {"data": audio, "format": fmt}})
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
                f"ffmpeg not found ({self._ffmpeg!r}); install it to convert audio the model cannot read, "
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
