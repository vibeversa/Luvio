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
from app.gemini import GeminiTranslator, _classify_gemini_error, _sanitize_error_detail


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
        # Receiver finished before chunk1 finished pacing/sending, so chunks_sent
        # accurately reflects only completed send_realtime_input() calls.
        assert stats.chunks_sent == 0
        assert state["closed"] is True


class _V7FakeServerContent:
    def __init__(
        self,
        *,
        audio: bytes | None = None,
        audio_parts: list[bytes] | None = None,
        input_text: str | None = None,
        output_text: str | None = None,
        turn_complete: bool = False,
        generation_complete: bool = False,
        interrupted: bool = False,
    ):
        self.input_transcription = type("T", (), {"text": input_text})() if input_text is not None else None
        self.output_transcription = type("T", (), {"text": output_text})() if output_text is not None else None
        self.turn_complete = turn_complete
        self.generation_complete = generation_complete
        self.interrupted = interrupted
        raw_parts = list(audio_parts) if audio_parts is not None else ([audio] if audio is not None else [])
        self.model_turn = type("M", (), {"parts": [_FakePart(b) for b in raw_parts]})() if raw_parts else None


class _V7FakeSession:
    def __init__(
        self,
        responses: list[_FakeResponse],
        *,
        fail_send_on_chunk: int | None = None,
        fail_stream_end: Exception | None = None,
        cancel_stream_end: bool = False,
        delay_per_response: float = 0.0,
    ):
        self._responses = responses
        self.fail_send_on_chunk = fail_send_on_chunk
        self.fail_stream_end = fail_stream_end
        self.cancel_stream_end = cancel_stream_end
        self.delay_per_response = delay_per_response
        self.send_count = 0
        self.stream_end_called = False

    async def send_realtime_input(self, audio=None, audio_stream_end=False):
        import asyncio as _asyncio

        if audio_stream_end:
            self.stream_end_called = True
            if self.cancel_stream_end:
                raise _asyncio.CancelledError("simulated cancel on stream end")
            if self.fail_stream_end is not None:
                raise self.fail_stream_end
            return
        self.send_count += 1
        if self.fail_send_on_chunk is not None and self.send_count == self.fail_send_on_chunk:
            raise RuntimeError("send failed API_KEY=AIzaSySecretKeyValue123456")

    async def receive(self):
        import asyncio as _asyncio

        for resp in self._responses:
            if self.delay_per_response > 0:
                await _asyncio.sleep(self.delay_per_response)
            yield resp


def _patch_v7_session(monkeypatch, session: _V7FakeSession):
    def _client_factory(*args, **kwargs):
        return _FakeClient(session)

    fake_genai = type("G", (), {"Client": staticmethod(_client_factory)})()
    monkeypatch.setattr(
        GeminiTranslator,
        "_import_genai",
        staticmethod(lambda: (fake_genai, _FakeTypes)),
    )


class TestV71PayloadBeforeTerminalFlag:
    @pytest.mark.asyncio
    async def test_audio_and_turn_complete_in_same_message_preserves_audio(self, monkeypatch):
        """V7.1: audio payload coexisting with turn_complete=True must be persisted before return."""
        final_audio = b"\x00\x05\x00\x06\x00\x07\x00\x08"
        extra_part = b"\x00\x09\x00\x0a"
        session = _V7FakeSession(
            [
                _FakeResponse(
                    _V7FakeServerContent(
                        audio_parts=[final_audio, extra_part],
                        turn_complete=True,
                    )
                )
            ]
        )
        _patch_v7_session(monkeypatch, session)
        sink = io.BytesIO()
        sink.path = None
        diag: dict = {}

        async def chunks():
            yield b"\x00\x00" * 100

        tr = GeminiTranslator("fake-key")
        stats = await tr.translate_stream(chunks(), sink, diagnostics_out=diag, expected_input_chunks=1)
        assert sink.getvalue() == final_audio + extra_part
        assert stats.chunks_received == 2
        assert stats.output_bytes == len(final_audio) + len(extra_part)
        assert diag["receiver_end_reason"] == "turn_complete"
        assert diag["total_output_chunks"] == 2
        assert diag["total_output_bytes"] == len(final_audio) + len(extra_part)

    @pytest.mark.asyncio
    async def test_transcript_and_turn_complete_in_same_message_preserved(self, monkeypatch):
        session = _V7FakeSession(
            [
                _FakeResponse(
                    _V7FakeServerContent(
                        input_text="hello world",
                        output_text="سلام دنیا",
                        turn_complete=True,
                    )
                )
            ]
        )
        _patch_v7_session(monkeypatch, session)
        sink = io.BytesIO()
        sink.path = None
        diag: dict = {}

        async def chunks():
            yield b"\x00\x00" * 100

        tr = GeminiTranslator("fake-key")
        await tr.translate_stream(chunks(), sink, diagnostics_out=diag)
        assert tr.last_input_transcript == "hello world"
        assert tr.last_output_transcript == "سلام دنیا"
        assert diag["first_input_transcript_ms"] is not None
        assert diag["first_output_transcript_ms"] is not None
        assert diag["receiver_end_reason"] == "turn_complete"

    @pytest.mark.asyncio
    async def test_audio_and_generation_complete_preserves_audio_and_continues(self, monkeypatch):
        """generation_complete must not drop audio and must not prematurely terminate receiver."""
        chunk1 = b"\x00\x04" * 10
        chunk2 = b"\x00\x05" * 10
        session = _V7FakeSession(
            [
                _FakeResponse(_V7FakeServerContent(audio=chunk1, generation_complete=True)),
                _FakeResponse(_V7FakeServerContent(audio=chunk2, turn_complete=True)),
            ]
        )
        _patch_v7_session(monkeypatch, session)
        sink = io.BytesIO()
        sink.path = None

        async def chunks():
            yield b"\x00\x00" * 100

        tr = GeminiTranslator("fake-key")
        stats = await tr.translate_stream(chunks(), sink)
        assert sink.getvalue() == chunk1 + chunk2
        assert stats.chunks_received == 2

    @pytest.mark.asyncio
    async def test_audio_and_interrupted_preserves_audio_and_continues(self, monkeypatch):
        """interrupted=True is logged only: payload is persisted and receiver continues."""
        chunk1 = b"\x00\x04" * 8
        chunk2 = b"\x00\x06" * 8
        session = _V7FakeSession(
            [
                _FakeResponse(_V7FakeServerContent(audio=chunk1, interrupted=True)),
                _FakeResponse(_V7FakeServerContent(audio=chunk2, turn_complete=True)),
            ]
        )
        _patch_v7_session(monkeypatch, session)
        sink = io.BytesIO()
        sink.path = None

        async def chunks():
            yield b"\x00\x00" * 100

        tr = GeminiTranslator("fake-key")
        stats = await tr.translate_stream(chunks(), sink)
        assert sink.getvalue() == chunk1 + chunk2
        assert stats.chunks_received == 2

    @pytest.mark.asyncio
    async def test_message_without_server_content_does_not_corrupt_or_terminate(self, monkeypatch):
        chunk = b"\x00\x07" * 6
        session = _V7FakeSession(
            [
                _FakeResponse(None),  # e.g., usage_metadata / go_away frame with no server_content
                _FakeResponse(_V7FakeServerContent(audio=chunk, turn_complete=True)),
            ]
        )
        _patch_v7_session(monkeypatch, session)
        sink = io.BytesIO()
        sink.path = None
        diag: dict = {}

        async def chunks():
            yield b"\x00\x00" * 100

        tr = GeminiTranslator("fake-key")
        stats = await tr.translate_stream(chunks(), sink, diagnostics_out=diag)
        assert sink.getvalue() == chunk
        assert stats.chunks_received == 1
        assert diag["first_server_message_ms"] is not None
        assert diag["first_output_audio_received_ms"] is not None
        assert diag["receiver_end_reason"] == "turn_complete"


class TestV72LifecycleDiagnostics:
    @pytest.mark.asyncio
    async def test_successful_diagnostics_schema_and_final_send_summary(self, monkeypatch):
        session = _V7FakeSession(
            [_FakeResponse(_V7FakeServerContent(audio=b"\x00\x04" * 20, turn_complete=True))],
            delay_per_response=0.05,
        )
        _patch_v7_session(monkeypatch, session)
        sink = io.BytesIO()
        sink.path = None
        diag: dict = {}

        async def chunks():
            yield b"\x01\x02" * 100
            yield b"\x03\x04" * 100
            yield b"\x05\x06" * 100

        tr = GeminiTranslator("fake-key")
        stats = await tr.translate_stream(chunks(), sink, diagnostics_out=diag, expected_input_chunks=3)
        assert stats.chunks_sent == 3
        assert diag["expected_input_chunks"] == 3
        assert diag["chunks_attempted"] == 3
        assert diag["chunks_sent_ok"] == 3
        assert diag["input_bytes_attempted"] == 600
        assert diag["input_bytes_sent_ok"] == 600
        assert diag["first_send_attempt_ms"] is not None
        assert diag["first_source_audio_sent_ms"] is not None
        assert diag["sender_end_reason"] == "completed"
        assert diag["sender_completed_ms"] is not None
        assert diag["audio_stream_end_attempted_ms"] is not None
        assert diag["audio_stream_end_sent_ms"] is not None
        assert diag["audio_stream_end_status"] == "completed"
        assert diag["audio_stream_end_error"] is None
        assert diag["sender_task_completed_ms"] is not None
        assert diag["receiver_task_completed_ms"] is not None
        assert diag["session_closed_ms"] is not None
        assert diag["send_summary"][-1]["chunk_index"] == 2
        assert diag["last_nonzero_output_audio_ms"] is not None
        assert diag["silent_chunk_count"] == 0

    @pytest.mark.asyncio
    async def test_failed_send_counts_attempted_not_sent_ok(self, monkeypatch):
        session = _V7FakeSession(
            [_FakeResponse(_V7FakeServerContent(audio=b"\x00\x04" * 10, turn_complete=True))],
            fail_send_on_chunk=2,
            delay_per_response=0.2,
        )
        _patch_v7_session(monkeypatch, session)
        sink = io.BytesIO()
        sink.path = None
        diag: dict = {}

        async def chunks():
            yield b"\x01\x02" * 50
            yield b"\x03\x04" * 50

        tr = GeminiTranslator("fake-key")
        with pytest.raises(GeminiError):
            await tr.translate_stream(chunks(), sink, diagnostics_out=diag, expected_input_chunks=2)
        assert diag["chunks_attempted"] == 2
        assert diag["chunks_sent_ok"] == 1
        assert diag["input_bytes_attempted"] == 200
        assert diag["input_bytes_sent_ok"] == 100
        assert diag["sender_end_reason"] == "error"
        assert "AIza" not in (diag["sender_error"] or "")
        assert "[REDACTED" in (diag["sender_error"] or "")
        assert diag["session_closed_ms"] is not None

    @pytest.mark.asyncio
    async def test_audio_stream_end_failed_status_recorded(self, monkeypatch):
        session = _V7FakeSession(
            [_FakeResponse(_V7FakeServerContent(audio=b"\x00\x04" * 10, turn_complete=True))],
            fail_stream_end=RuntimeError("ws closed"),
            delay_per_response=0.05,
        )
        _patch_v7_session(monkeypatch, session)
        sink = io.BytesIO()
        sink.path = None
        diag: dict = {}

        async def chunks():
            yield b"\x01\x02" * 50

        tr = GeminiTranslator("fake-key")
        await tr.translate_stream(chunks(), sink, diagnostics_out=diag)
        assert diag["audio_stream_end_status"] == "failed"
        assert diag["audio_stream_end_attempted_ms"] is not None
        assert diag["audio_stream_end_sent_ms"] is None
        assert "ws closed" in (diag["audio_stream_end_error"] or "")

    @pytest.mark.asyncio
    async def test_audio_stream_end_cancelled_status_recorded(self, monkeypatch):
        import asyncio as _asyncio

        session = _V7FakeSession(
            [_FakeResponse(_V7FakeServerContent(audio=b"\x00\x04" * 10, turn_complete=True))],
            cancel_stream_end=True,
            delay_per_response=0.05,
        )
        _patch_v7_session(monkeypatch, session)
        sink = io.BytesIO()
        sink.path = None
        diag: dict = {}

        async def chunks():
            yield b"\x01\x02" * 50

        tr = GeminiTranslator("fake-key")
        with pytest.raises(_asyncio.CancelledError):
            await tr.translate_stream(chunks(), sink, diagnostics_out=diag)
        assert diag["audio_stream_end_status"] == "cancelled"
        assert diag["audio_stream_end_attempted_ms"] is not None
        assert diag["audio_stream_end_sent_ms"] is None

    def test_sanitize_error_detail_redacts_keys(self):
        exc = RuntimeError("bad key AIzaSyAbCdEfGhIjKlMnOpQrStUv and token=secret123")
        sanitized = _sanitize_error_detail(exc)
        assert "AIzaSy" not in sanitized
        assert "secret123" not in sanitized
        assert "[REDACTED_KEY]" in sanitized
        assert "token=[REDACTED]" in sanitized
