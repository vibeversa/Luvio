import io
from contextlib import asynccontextmanager

import pytest

from app.errors import (
    AuthenticationError,
    ConnectionError,
    GeminiError,
    InvalidAudioError,
    InvalidModelError,
    QuotaExceededError,
    RateLimitError,
)
from app.gemini import GeminiTranslator, _classify_gemini_error


class _FakeBlob:
    def __init__(self, data=None, mime_type=None):
        self.data = data
        self.mime_type = mime_type


class _FakeTypes:
    Blob = _FakeBlob

    class AudioTranscriptionConfig:
        pass

    class TranslationConfig:
        def __init__(self, target_language_code=None, echo_target_language=False):
            self.target_language_code = target_language_code

    class LiveConnectConfig:
        def __init__(self, **kwargs):
            self.kwargs = kwargs


class _FakePart:
    def __init__(self, data: bytes | None):
        self.inline_data = type("D", (), {"data": data})() if data is not None else None


class _FakeServerContent:
    def __init__(self, audio: bytes | None = None, turn_complete: bool = False):
        self.input_transcription = None
        self.output_transcription = None
        self.turn_complete = turn_complete
        self.interrupted = False
        self.model_turn = type("T", (), {"parts": [_FakePart(audio)]})() if audio is not None else None


class _FakeResponse:
    def __init__(self, server_content):
        self.server_content = server_content


class _FakeSession:
    """Minimal stand-in for a google-genai live session."""

    def __init__(self, audio_chunks: list[bytes]):
        self.audio_chunks = audio_chunks
        self.sent: list[bytes] = []
        self.stream_end_sent = False

    async def send_realtime_input(self, audio=None, audio_stream_end=False):
        if audio_stream_end:
            self.stream_end_sent = True
            return
        self.sent.append(audio.data if hasattr(audio, "data") else audio)

    async def receive(self):
        import asyncio as _asyncio

        for chunk in self.audio_chunks:
            await _asyncio.sleep(0.01)  # let sender finish first (real net is slower)
            yield _FakeResponse(_FakeServerContent(audio=chunk))
        yield _FakeResponse(_FakeServerContent(turn_complete=True))


class _FakeLive:
    def __init__(self, session: _FakeSession):
        self._session = session

    @asynccontextmanager
    async def connect(self, model=None, config=None):
        yield self._session


class _FakeClient:
    last_instance = None

    def __init__(self, session: _FakeSession):
        self.aio = type("A", (), {"live": _FakeLive(session)})()
        _FakeClient.last_instance = self


def _patch_genai(monkeypatch, audio_chunks: list[bytes]):
    session = _FakeSession(audio_chunks)

    def _client_factory(*args, **kwargs):
        return _FakeClient(session)

    fake_genai = type("G", (), {"Client": staticmethod(_client_factory)})()
    monkeypatch.setattr(
        GeminiTranslator,
        "_import_genai",
        staticmethod(lambda: (fake_genai, _FakeTypes)),
    )
    return session


class TestGeminiTranslator:
    @pytest.mark.asyncio
    async def test_successful_fake_translation(self, monkeypatch):
        session = _patch_genai(monkeypatch, [b"\x01\x02", b"\x03\x04"])

        class Sink(io.BytesIO):
            path = None

        translator = GeminiTranslator("fake-key")

        async def fake_chunks():
            yield b"chunk1"
            yield b"chunk2"

        stats = await translator.translate_stream(fake_chunks(), Sink())
        assert stats.chunks_sent == 2
        assert stats.chunks_received == 2
        assert stats.output_bytes == 4
        assert session.stream_end_sent is True

    @pytest.mark.asyncio
    async def test_empty_input_rejected_by_gemini(self, monkeypatch):
        # Empty live output -> turn_complete with no audio is still a
        # successful (if empty) session; the pipeline treats missing audio
        # downstream. Here we just assert it does not hang/crash.
        _patch_genai(monkeypatch, [])

        class Sink(io.BytesIO):
            path = None

        translator = GeminiTranslator("fake-key")

        async def fake_chunks():
            return
            yield  # pragma: no cover - empty async generator

        stats = await translator.translate_stream(fake_chunks(), Sink())
        assert stats.chunks_sent == 0
        assert stats.chunks_received == 0

    def test_rejects_empty_api_key(self):
        with pytest.raises(AuthenticationError):
            GeminiTranslator("")

    def test_error_mapping(self):
        assert isinstance(_classify_gemini_error(Exception("401 unauthenticated")), AuthenticationError)
        assert isinstance(_classify_gemini_error(Exception("quota exceeded for model")), QuotaExceededError)
        assert isinstance(_classify_gemini_error(Exception("429 resource exhausted, rate limited")), RateLimitError)
        assert isinstance(_classify_gemini_error(Exception("model not found: foo")), InvalidModelError)
        assert isinstance(_classify_gemini_error(Exception("connection timeout lost")), ConnectionError)
        assert isinstance(_classify_gemini_error(Exception("invalid audio format")), InvalidAudioError)
        assert isinstance(_classify_gemini_error(Exception("something weird")), GeminiError)

    def test_bare_model_word_not_misclassified(self):
        # Regression: old code mapped ANY error containing "model" to
        # InvalidModelError (e.g. "model transcript failed").
        err = _classify_gemini_error(Exception("model transcript failed"))
        assert not isinstance(err, InvalidModelError)
        assert isinstance(err, GeminiError)

    @pytest.mark.asyncio
    async def test_sender_closes_pcm_chunks_on_receiver_first_finish(self, monkeypatch):
        """Regression: cancelling sender must aclose() the FFmpeg iterator.

        Otherwise iter_pcm_chunks stays suspended with the child transport
        open and CPython logs 'Event loop is closed' after asyncio.run().
        """
        import asyncio as _asyncio

        # Receiver wins immediately: no output audio, just turn_complete.
        _patch_genai(monkeypatch, [])

        class Sink(io.BytesIO):
            path = None

        translator = GeminiTranslator("fake-key")
        gate = _asyncio.Event()
        state = {"closed": False}

        async def pcm_chunks():
            try:
                yield b"chunk1"
                await gate.wait()  # sender parks here until cancelled
                yield b"chunk2"  # pragma: no cover
            finally:
                state["closed"] = True

        stats = await translator.translate_stream(pcm_chunks(), Sink())
        assert stats.chunks_sent == 1
        assert state["closed"] is True
