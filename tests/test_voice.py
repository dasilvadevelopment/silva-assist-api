"""Voice: language guessing, markdown → speech text, and the endpoints
(whisper and Piper replaced by fakes — the real models download on use)."""

from __future__ import annotations

import io
import wave

import pytest

from app.services import voice
from tests.test_db_ingest import _db_reachable, api_client, session_factory  # noqa: F401


def _wav(seconds: float = 0.5, rate: int = 16000) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(b"\x00\x00" * int(seconds * rate))
    return buffer.getvalue()


class TestHelpers:
    def test_guess_language(self) -> None:
        assert voice.guess_language("Wat staat er morgen op mijn agenda?", ["nl", "en"]) == "nl"
        assert voice.guess_language("What is on my calendar tomorrow?", ["nl", "en"]) == "en"
        # Nothing recognisable: the first allowed language.
        assert voice.guess_language("Tandarts 14:00", ["nl", "en"]) == "nl"

    def test_speakable_strips_markdown(self) -> None:
        text = (
            "## Vandaag\n\n- **Tandarts** om 14:00\n- Huur betalen ([factuur](https://x/y))\n\n"
            "```json\n{\"a\": 1}\n```\n| Datum | Bedrag |\n|---|---|\n| 1 mei | €12 |\nZie https://example.com"
        )
        spoken = voice.speakable(text)
        assert spoken == (
            "Vandaag. Tandarts om 14:00. Huur betalen (factuur). Datum, Bedrag. 1 mei, €12. Zie."
        )
        assert "```" not in spoken and "http" not in spoken and "*" not in spoken

    def test_voice_names_from_settings(self, monkeypatch) -> None:
        settings = voice.get_settings()
        monkeypatch.setattr(settings, "piper_voice_nl", "a-b-medium, c-d-low")
        assert voice.voice_names("nl") == ["a-b-medium", "c-d-low"]


@pytest.mark.skipif(not _db_reachable(), reason="database not reachable")
class TestEndpoints:
    async def test_transcribe(self, api_client, monkeypatch) -> None:
        seen = {}

        def fake(path: str) -> voice.Transcript:
            seen["suffix"] = path.rsplit(".", 1)[-1]
            return voice.Transcript(text="Wat moet ik vandaag doen?", language="nl", duration=1.234)

        monkeypatch.setattr(voice, "_transcribe_file", fake)
        response = await api_client.post(
            "/api/voice/transcribe", files={"file": ("rec.m4a", b"fake-audio", "audio/m4a")}
        )
        assert response.status_code == 200, response.text
        assert response.json() == {"text": "Wat moet ik vandaag doen?", "language": "nl", "duration": 1.23}
        assert seen["suffix"] == "m4a"

    async def test_transcribe_rejects_empty_and_disabled(self, api_client, monkeypatch) -> None:
        response = await api_client.post(
            "/api/voice/transcribe", files={"file": ("rec.m4a", b"", "audio/m4a")}
        )
        assert response.status_code == 400
        monkeypatch.setattr(voice.get_settings(), "voice_enabled", False)
        response = await api_client.post(
            "/api/voice/transcribe", files={"file": ("rec.m4a", b"x", "audio/m4a")}
        )
        assert response.status_code == 503 and "VOICE_ENABLED" in response.json()["detail"]

    async def test_speak_and_fetch_audio(self, api_client, monkeypatch) -> None:
        calls = []

        def fake(text: str, language: str) -> bytes:
            calls.append((text, language))
            return _wav(0.5)

        monkeypatch.setattr(voice, "_synthesize", fake)
        response = await api_client.post(
            "/api/voice/speak", json={"text": "**Morgen** heb je om 9 uur een afspraak."}
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["language"] == "nl" and body["seconds"] == 0.5
        assert calls == [("Morgen heb je om 9 uur een afspraak.", "nl")]

        # The signed link works without the bearer token…
        audio = await api_client.get(body["url"])
        assert audio.status_code == 200 and audio.headers["content-type"] == "audio/wav"
        assert audio.content.startswith(b"RIFF")
        # …but not with a tampered signature.
        bad = await api_client.get(body["url"].replace("sig=", "sig=0"))
        assert bad.status_code == 401

    async def test_speak_uses_given_language(self, api_client, monkeypatch) -> None:
        monkeypatch.setattr(voice, "_synthesize", lambda text, language: _wav(0.1))
        response = await api_client.post(
            "/api/voice/speak", json={"text": "Morgen om negen uur.", "language": "en"}
        )
        assert response.json()["language"] == "en"

    async def test_status(self, api_client) -> None:
        response = await api_client.get("/api/voice/status")
        assert response.status_code == 200
        data = response.json()
        assert data["speech_to_text"]["model"] == "small"
        assert data["languages"] == ["nl", "en"]
