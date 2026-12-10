"""Voice endpoints: speech → text and text → speech."""

from typing import Any, Literal

from fastapi import APIRouter, File, HTTPException, Query, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field

from app.services import auth, voice

router = APIRouter(prefix="/api/voice", tags=["voice"])

#: Audio playback: opened by the app's audio player with a signed link.
audio_router = APIRouter(prefix="/api/voice", tags=["voice"])


def _fail(exc: voice.VoiceError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=exc.message)


@router.get("/status")
async def voice_status() -> dict[str, Any]:
    return voice.status()


@router.post("/transcribe")
async def transcribe(file: UploadFile = File(...)) -> dict[str, Any]:
    """Audio upload (m4a, webm, wav, ogg, mp3, …) → ``{text, language, duration}``."""
    data = await file.read()
    try:
        transcript = await voice.transcribe(data, file.filename)
    except voice.VoiceError as exc:
        raise _fail(exc) from exc
    return transcript.to_dict()


class SpeakRequest(BaseModel):
    text: str = Field(min_length=1, max_length=20000)
    #: The language to speak in (e.g. the one the user spoke); guessed if omitted.
    language: Literal["nl", "en"] | None = None


@router.post("/speak")
async def speak(body: SpeakRequest) -> dict[str, Any]:
    """Text → speech. Returns a short-lived signed ``url`` to the WAV audio."""
    try:
        speech = await voice.speak(body.text, body.language)
    except voice.VoiceError as exc:
        raise _fail(exc) from exc
    key = f"voice:{speech.id}"
    return {
        "id": speech.id,
        "language": speech.language,
        "seconds": round(speech.seconds, 2),
        "url": f"/api/voice/audio/{speech.id}.wav?{auth.signed_query(key)}",
    }


@audio_router.get("/audio/{speech_id}.wav")
async def audio(speech_id: str, expires: int = Query(...), sig: str = Query(...)) -> Response:
    if not auth.verify_content_signature(f"voice:{speech_id}", expires, sig):
        raise HTTPException(status_code=401, detail="The link has expired")
    speech = voice.cached_speech(speech_id)
    if speech is None:
        raise HTTPException(status_code=404, detail="Audio no longer available")
    return Response(content=speech.audio, media_type="audio/wav")
