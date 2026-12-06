import io
import os
import shutil
import stat
import time
import wave
from pathlib import Path

import pytest

from app.sie.transcriber import FfmpegNotFoundError, SieTranscriber, TranscriptionError

FIXTURE = Path(__file__).parent / "fixtures" / "hinglish_payment.ogg"
MODEL = "openai/whisper-large-v3-turbo"
needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


def _wav(sample_rate: int = 16000, channels: int = 1, frames: int = 1600) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(b"\x00\x00" * channels * frames)
    return buf.getvalue()


class StubSie:
    """Stands in for sie_sdk.SIEClient.extract and records what SIE would receive."""

    def __init__(self, result: dict):
        self.result = result
        self.calls: list[tuple[str, dict, dict]] = []

    def extract(self, model, items, **kwargs):
        self.calls.append((model, items, kwargs))
        return self.result


def _ok(text: str = "maine paanch hazaar bhej diye") -> StubSie:
    return StubSie({"entities": [], "data": {"text": text, "duration_ms": 4000, "language": None}})


def test_returns_transcript_text_from_result_data():
    sie = _ok("  maine invoice 102 ke liye 5000 bhej diye  ")
    assert SieTranscriber(sie, MODEL).transcribe(_wav(), "audio/wav") == "maine invoice 102 ke liye 5000 bhej diye"


def test_wav_is_sent_unchanged_as_one_audio_item_without_params():
    sie = _ok()
    audio = _wav()
    SieTranscriber(sie, MODEL).transcribe(audio, "audio/x-wav")
    assert sie.calls == [(MODEL, {"audio": {"data": audio, "format": "wav"}}, {})]


@pytest.mark.parametrize(
    ("content_type", "fmt"),
    [
        ("audio/ogg; codecs=opus", "ogg"),
        ("audio/ogg", "ogg"),
        ("Audio/OGG ; codecs=opus", "ogg"),
        ("audio/mpeg", "mp3"),
        ("audio/mp4", "m4a"),
        ("audio/wav", "wav"),
        ("audio/x-wav", "wav"),
        ("audio/webm", "webm"),
    ],
)
def test_formats_whisper_reads_are_sent_as_original_bytes(content_type, fmt):
    # no ffmpeg involved: a missing binary must not matter
    sie = _ok()
    audio = b"original-bytes"
    SieTranscriber(sie, MODEL, ffmpeg="definitely-not-an-ffmpeg-binary").transcribe(audio, content_type)
    assert sie.calls == [(MODEL, {"audio": {"data": audio, "format": fmt}}, {})]


def test_whatsapp_ogg_fixture_is_sent_unchanged():
    sie = _ok()
    audio = FIXTURE.read_bytes()
    SieTranscriber(sie, MODEL).transcribe(audio, "audio/ogg; codecs=opus")
    assert sie.calls == [(MODEL, {"audio": {"data": audio, "format": "ogg"}}, {})]


def test_stereo_44k_wav_is_sent_unchanged():
    sie = _ok()
    audio = _wav(sample_rate=44100, channels=2, frames=4410)
    SieTranscriber(sie, MODEL).transcribe(audio, "audio/wav")
    assert sie.calls[0][1]["audio"] == {"data": audio, "format": "wav"}


@needs_ffmpeg
@pytest.mark.parametrize("content_type", ["audio/amr", "audio/3gpp"])
def test_other_formats_are_converted_to_16k_mono_wav(content_type):
    # an ogg file labelled with a type Whisper does not read, so ffmpeg must transcode it
    sie = _ok()
    SieTranscriber(sie, MODEL).transcribe(FIXTURE.read_bytes(), content_type)
    ((model, item, _),) = sie.calls
    assert model == MODEL
    assert item["audio"]["format"] == "wav"
    with wave.open(io.BytesIO(item["audio"]["data"])) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (16000, 1, 2)
        assert w.getnframes() / w.getframerate() > 3  # the 4.5 s clip survived conversion


def test_result_error_raises():
    # a text alongside the error must not be trusted
    sie = StubSie({"data": {"text": "partial"}, "error": {"code": "INVALID_AUDIO", "message": "could not decode"}})
    with pytest.raises(TranscriptionError):
        SieTranscriber(sie, MODEL).transcribe(_wav(), "audio/wav")


@pytest.mark.parametrize(
    "result", [{"entities": []}, {"data": {}}, {"data": {"text": "   "}}, {"data": {"text": None}}]
)
def test_missing_or_blank_transcript_raises(result):
    with pytest.raises(TranscriptionError):
        SieTranscriber(StubSie(result), MODEL).transcribe(_wav(), "audio/wav")


def test_empty_audio_raises_without_calling_sie():
    sie = _ok()
    with pytest.raises(TranscriptionError):
        SieTranscriber(sie, MODEL).transcribe(b"", "audio/ogg")
    assert sie.calls == []


def test_empty_audio_needing_conversion_raises_without_calling_sie():
    sie = _ok()
    with pytest.raises(TranscriptionError):
        SieTranscriber(sie, MODEL).transcribe(b"", "audio/amr")
    assert sie.calls == []


def test_missing_ffmpeg_raises_clear_error():
    sie = _ok()
    t = SieTranscriber(sie, MODEL, ffmpeg="definitely-not-an-ffmpeg-binary")
    with pytest.raises(FfmpegNotFoundError, match="ffmpeg"):
        t.transcribe(b"#!AMR-not-really", "audio/amr")
    assert sie.calls == []


def test_missing_ffmpeg_is_a_transcription_error():
    assert issubclass(FfmpegNotFoundError, TranscriptionError)


@needs_ffmpeg
def test_undecodable_audio_raises():
    sie = _ok()
    with pytest.raises(TranscriptionError):
        SieTranscriber(sie, MODEL).transcribe(b"this is not audio at all", "audio/amr")
    assert sie.calls == []


@pytest.mark.skipif(os.name != "posix", reason="uses a shell script as a hanging ffmpeg")
def test_hanging_ffmpeg_times_out(tmp_path):
    hang = tmp_path / "ffmpeg"
    hang.write_text("#!/bin/sh\nsleep 30\n")
    hang.chmod(hang.stat().st_mode | stat.S_IEXEC)
    sie = _ok()
    t = SieTranscriber(sie, MODEL, ffmpeg=str(hang), ffmpeg_timeout_s=0.5)
    started = time.monotonic()
    with pytest.raises(TranscriptionError):
        t.transcribe(b"#!AMR", "audio/amr")
    assert time.monotonic() - started < 5
    assert sie.calls == []


@pytest.mark.live
def test_live_hinglish_voice_note():
    from app.config import get_settings
    from app.sie.client import make_client

    settings = get_settings()
    if not settings.sie_api_key:
        pytest.skip("SIE_API_KEY not set")
    text = SieTranscriber(make_client(settings), settings.sie_stt_model).transcribe(FIXTURE.read_bytes(), "audio/ogg")
    assert text.strip()
