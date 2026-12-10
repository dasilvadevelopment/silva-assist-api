"""Voice: speech-to-text with faster-whisper and text-to-speech with Piper.

Both run on the CPU inside the API process. Models are downloaded on first
use into ``VOICE_MODEL_DIR`` (whisper ``small`` ≈ 480 MB, each Piper voice
≈ 60 MB) and kept in memory afterwards; calls are serialised per model
because neither is meant to be used from several threads at once.

The spoken language is whisper's best guess among ``VOICE_LANGUAGES``
(Dutch and English by default). Text to speak gets the voice of its
language: given by the caller (the language the user spoke in) or guessed
from the text.
"""

from __future__ import annotations

import asyncio
import io
import logging
import re
import tempfile
import threading
import time
import uuid
import wave
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.config import get_settings

logger = logging.getLogger(__name__)


class VoiceError(Exception):
    """A voice request that cannot be served (status for the HTTP answer)."""

    def __init__(self, message: str, status: int = 503) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


@dataclass
class Transcript:
    text: str
    language: str
    duration: float

    def to_dict(self) -> dict[str, Any]:
        return {"text": self.text, "language": self.language, "duration": round(self.duration, 2)}


# --- language and text helpers -----------------------------------------------

_WORDS = {
    "nl": {
        "de", "het", "een", "en", "is", "van", "ik", "je", "jij", "u", "niet", "dat", "die", "op",
        "te", "voor", "met", "zijn", "er", "maar", "wat", "hoe", "heb", "heeft", "ook", "nog",
        "wel", "naar", "om", "kan", "morgen", "vandaag", "uur", "jouw", "mijn", "bij", "als",
        "geen", "dit", "deze", "wordt", "worden", "hebt", "gaat", "moet", "graag", "zo",
    },
    "en": {
        "the", "a", "an", "and", "is", "of", "i", "you", "not", "that", "this", "on", "to", "for",
        "with", "are", "there", "but", "what", "how", "have", "has", "also", "still", "it", "can",
        "tomorrow", "today", "your", "my", "at", "if", "no", "will", "be", "do", "does", "would",
        "should", "was", "were", "from", "by", "about",
    },
}


def guess_language(text: str, allowed: list[str] | None = None) -> str:
    """Dutch or English (or the first allowed language), by common words."""
    allowed = allowed or get_settings().voice_language_list or ["en"]
    words = re.findall(r"[a-zà-ÿ']+", text.lower())
    scores = {lang: sum(word in _WORDS.get(lang, ()) for word in words) for lang in allowed}
    best = max(allowed, key=lambda lang: scores[lang])
    return best if scores[best] > 0 else allowed[0]


_CODE_BLOCK = re.compile(r"```.*?```", re.DOTALL)
_LINK = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_URL = re.compile(r"https?://\S+")


def speakable(text: str) -> str:
    """Markdown answer → plain sentences worth reading aloud."""
    text = _CODE_BLOCK.sub(" ", text)
    text = _LINK.sub(r"\1", text)
    text = _URL.sub("", text)
    lines = []
    for line in text.splitlines():
        line = line.strip()
        if not line or set(line) <= set("-|:= "):
            continue
        line = re.sub(r"^#{1,6}\s*", "", line)
        line = re.sub(r"^([-*+]|\d+[.)])\s+", "", line)
        if "|" in line:  # table row
            line = ", ".join(cell.strip() for cell in line.strip("|").split("|") if cell.strip())
        line = re.sub(r"[*_`~>]+", "", line)
        if line and line[-1] not in ".!?:;,":
            line += "."
        lines.append(line)
    return re.sub(r"\s+", " ", " ".join(lines)).strip()


# --- speech to text ------------------------------------------------------------

_whisper_lock = threading.Lock()
_whisper: Any = None


def _model_dir(kind: str) -> Path:
    path = Path(get_settings().voice_model_dir) / kind
    path.mkdir(parents=True, exist_ok=True)
    return path


def _get_whisper() -> Any:
    global _whisper
    if _whisper is None:
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:  # pragma: no cover - dependency missing
            raise VoiceError("Speech recognition is not installed (faster-whisper).") from exc
        settings = get_settings()
        started = time.monotonic()
        logger.info("Loading whisper model %r (downloads on first use)", settings.whisper_model)
        _whisper = WhisperModel(
            settings.whisper_model,
            device="cpu",
            compute_type=settings.whisper_compute_type,
            download_root=str(_model_dir("whisper")),
        )
        logger.info("Whisper model ready in %.1fs", time.monotonic() - started)
    return _whisper


def _transcribe_file(path: str) -> Transcript:
    """Blocking: run whisper on an audio file (any format PyAV can read)."""
    allowed = get_settings().voice_language_list
    with _whisper_lock:
        model = _get_whisper()
        segments, info = model.transcribe(path, beam_size=5, vad_filter=True)
        language = info.language
        if allowed and language not in allowed:
            # Detected something else (short or noisy clip): take the most
            # likely of the allowed languages and transcribe in that one.
            probabilities = dict(info.all_language_probs or [])
            language = max(allowed, key=lambda lang: probabilities.get(lang, 0.0))
            segments, info = model.transcribe(
                path, language=language, beam_size=5, vad_filter=True
            )
        text = " ".join(segment.text.strip() for segment in segments).strip()
        return Transcript(text=text, language=language, duration=float(info.duration or 0.0))


async def transcribe(data: bytes, filename: str | None = None) -> Transcript:
    """Speech → text. ``filename`` only provides the extension."""
    settings = get_settings()
    if not settings.voice_enabled:
        raise VoiceError("Voice is turned off on the server (VOICE_ENABLED=false).")
    if not data:
        raise VoiceError("The recording is empty.", status=400)
    if len(data) > settings.voice_max_upload_mb * 1024 * 1024:
        raise VoiceError(f"The recording is larger than {settings.voice_max_upload_mb} MB.", 413)
    suffix = Path(filename or "audio.m4a").suffix or ".m4a"
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as handle:
        handle.write(data)
        path = handle.name
    try:
        return await asyncio.to_thread(_transcribe_file, path)
    except VoiceError:
        raise
    except Exception as exc:
        logger.exception("Transcription failed")
        raise VoiceError(f"Could not transcribe the recording: {exc}", status=500) from exc
    finally:
        Path(path).unlink(missing_ok=True)


# --- text to speech ------------------------------------------------------------

_piper_lock = threading.Lock()
_voices: dict[str, Any] = {}


def voice_names(language: str) -> list[str]:
    settings = get_settings()
    configured = getattr(settings, f"piper_voice_{language}", "") or settings.piper_voice_en
    return [name.strip() for name in configured.split(",") if name.strip()]


def _load_voice(language: str) -> Any:
    if language in _voices:
        return _voices[language]
    try:
        from piper_tts import PiperVoice
        from piper_tts.download_voices import download_voice
    except ImportError as exc:  # pragma: no cover - dependency missing
        raise VoiceError("Text to speech is not installed (piper-tts).") from exc
    directory = _model_dir("piper")
    errors = []
    for name in voice_names(language):
        model = directory / f"{name}.onnx"
        try:
            if not model.exists():
                logger.info("Downloading Piper voice %s", name)
                name = download_voice(name, directory)
                model = directory / f"{name}.onnx"
            _voices[language] = PiperVoice.load(model)
            logger.info("Piper voice %s ready for %r", name, language)
            return _voices[language]
        except Exception as exc:  # try the next voice
            logger.warning("Piper voice %s not usable: %s", name, exc)
            errors.append(f"{name}: {exc}")
    raise VoiceError(f"No usable voice for {language!r} ({'; '.join(errors) or 'none configured'}).")


def _synthesize(text: str, language: str) -> bytes:
    """Blocking: text → WAV bytes."""
    with _piper_lock:
        voice = _load_voice(language)
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as wav:
            voice.synthesize_wav(text, wav)
        return buffer.getvalue()


@dataclass
class Speech:
    id: str
    audio: bytes
    language: str
    created: float

    @property
    def seconds(self) -> float:
        try:
            with wave.open(io.BytesIO(self.audio), "rb") as wav:
                return wav.getnframes() / float(wav.getframerate() or 1)
        except Exception:
            return 0.0


#: Recently spoken answers, fetched once by the app's audio player.
_speech_cache: OrderedDict[str, Speech] = OrderedDict()
_CACHE_SIZE = 20
_CACHE_SECONDS = 15 * 60


def _remember(speech: Speech) -> None:
    now = time.time()
    for key in [k for k, v in _speech_cache.items() if now - v.created > _CACHE_SECONDS]:
        _speech_cache.pop(key, None)
    _speech_cache[speech.id] = speech
    while len(_speech_cache) > _CACHE_SIZE:
        _speech_cache.popitem(last=False)


def cached_speech(speech_id: str) -> Speech | None:
    speech = _speech_cache.get(speech_id)
    if speech is None or time.time() - speech.created > _CACHE_SECONDS:
        return None
    return speech


async def speak(text: str, language: str | None = None) -> Speech:
    """Text (markdown allowed) → spoken WAV, kept for a while for playback."""
    settings = get_settings()
    if not settings.voice_enabled:
        raise VoiceError("Voice is turned off on the server (VOICE_ENABLED=false).")
    plain = speakable(text)[: settings.voice_max_speak_chars]
    if not plain:
        raise VoiceError("Nothing to read aloud.", status=400)
    allowed = settings.voice_language_list or ["en"]
    language = language if language in allowed else guess_language(plain, allowed)
    try:
        audio = await asyncio.to_thread(_synthesize, plain, language)
    except VoiceError:
        raise
    except Exception as exc:
        logger.exception("Speech synthesis failed")
        raise VoiceError(f"Could not read the text aloud: {exc}", status=500) from exc
    speech = Speech(id=uuid.uuid4().hex, audio=audio, language=language, created=time.time())
    _remember(speech)
    return speech


def status() -> dict[str, Any]:
    """What is installed and loaded (for the app and for debugging)."""
    settings = get_settings()

    def installed(module: str) -> bool:
        import importlib.util

        return importlib.util.find_spec(module) is not None

    return {
        "enabled": settings.voice_enabled,
        "languages": settings.voice_language_list,
        "speech_to_text": {
            "installed": installed("faster_whisper"),
            "model": settings.whisper_model,
            "loaded": _whisper is not None,
        },
        "text_to_speech": {
            "installed": installed("piper_tts"),
            "voices": {lang: voice_names(lang) for lang in settings.voice_language_list},
            "loaded": sorted(_voices),
        },
    }
