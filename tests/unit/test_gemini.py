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
        await tr.translate_stream(chunks(), sink, diagnostics_out=diag)
        assert diag["audio_stream_end_status"] == "cancelled"
        assert diag["audio_stream_end_cancel_origin"] == "unknown"
        assert diag["audio_stream_end_attempted_ms"] is not None
        assert diag["audio_stream_end_sent_ms"] is None
        assert diag["input_send_complete"] is True
        assert diag["input_stream_finalized"] is False
        assert diag["translation_output_unknown"] is True
        assert diag["translation_incomplete"] is True
        assert diag["session_termination_reason"] == "cancelled"
        assert diag["primary_error_summary"] is None

    def test_sanitize_error_detail_redacts_keys(self):
        exc = RuntimeError("bad key AIzaSyAbCdEfGhIjKlMnOpQrStUv and token=secret123")
        sanitized = _sanitize_error_detail(exc)
        assert "AIzaSy" not in sanitized
        assert "secret123" not in sanitized
        assert "[REDACTED_KEY]" in sanitized
        assert "token=[REDACTED]" in sanitized


def _make_pcm(amplitude: int, duration_ms: int, sample_rate: int = 24000) -> bytes:
    """Build deterministic mono s16 PCM bytes for silence/non-silence tests."""
    import struct as _struct

    frames = max(1, int(round(sample_rate * duration_ms / 1000.0)))
    return _struct.pack(f"<{frames}h", *([amplitude] * frames))


class _V73FakeLive:
    def __init__(self, session, *, aexit_cancel: bool = False):
        self._session = session
        self._aexit_cancel = aexit_cancel
        self.exited = False

    @asynccontextmanager
    async def connect(self, model=None, config=None):
        try:
            yield self._session
        finally:
            self.exited = True
            if self._aexit_cancel:
                import asyncio as _asyncio

                raise _asyncio.CancelledError("simulated cancel inside WS __aexit__")


def _patch_v73(monkeypatch, session, *, aexit_cancel: bool = False):
    live = _V73FakeLive(session, aexit_cancel=aexit_cancel)

    def _client_factory(*args, **kwargs):
        return type("C", (), {"aio": type("A", (), {"live": live})()})()

    fake_genai = type("G", (), {"Client": staticmethod(_client_factory)})()
    monkeypatch.setattr(
        GeminiTranslator,
        "_import_genai",
        staticmethod(lambda: (fake_genai, _FakeTypes)),
    )
    return live


def _make_sink():
    sink = io.BytesIO()
    sink.path = None
    return sink


class _ScriptedSession:
    """Fully deterministic event-driven Live API session double for V7.3 tests."""

    def __init__(self, send_fn=None, receive_fn=None):
        self._send_fn = send_fn
        self._receive_fn = receive_fn
        self.sent_chunks: list[bytes] = []
        self.eos_calls = 0

    async def send_realtime_input(self, audio=None, audio_stream_end=False):
        if audio_stream_end:
            self.eos_calls += 1
        elif audio is not None:
            self.sent_chunks.append(audio.data if hasattr(audio, "data") else audio)
        if self._send_fn is not None:
            return await self._send_fn(audio=audio, audio_stream_end=audio_stream_end)

    async def receive(self):
        if self._receive_fn is not None:
            async for item in self._receive_fn():
                yield item


class TestV73Group1SilenceGating:
    @pytest.mark.asyncio
    async def test_t01_mid_stream_silence_does_not_terminate_or_cancel_sender(self, monkeypatch):
        import asyncio as _asyncio

        release_sender = _asyncio.Event()
        received_silence = _asyncio.Event()

        async def _recv():
            yield _FakeResponse(_V7FakeServerContent(audio=_make_pcm(1000, 100)))
            yield _FakeResponse(_V7FakeServerContent(audio=_make_pcm(0, 3200)))
            received_silence.set()
            await release_sender.wait()
            yield _FakeResponse(_V7FakeServerContent(audio=_make_pcm(1200, 100), turn_complete=True))

        session = _ScriptedSession(receive_fn=_recv)
        _patch_v73(monkeypatch, session)
        diag: dict = {}

        async def chunks():
            yield b"\x01\x00" * 50
            await received_silence.wait()
            yield b"\x02\x00" * 50
            release_sender.set()

        tr = GeminiTranslator("fake-key")
        stats = await tr.translate_stream(chunks(), _make_sink(), diagnostics_out=diag, expected_input_chunks=2)
        assert stats.chunks_sent == 2
        assert diag["input_send_complete"] is True
        assert diag["sender_end_reason"] == "completed"
        assert diag["receiver_end_reason"] == "turn_complete"
        assert diag["translation_output_complete"] is True
        assert diag["translation_output_unknown"] is False
        assert diag["translation_incomplete"] is False

    @pytest.mark.asyncio
    async def test_t02_post_input_silence_window_resets_after_sender_task_done(self, monkeypatch):
        import asyncio as _asyncio

        pre_silence_done = _asyncio.Event()
        sender_finished = _asyncio.Event()

        async def _recv():
            yield _FakeResponse(_V7FakeServerContent(audio=_make_pcm(1000, 100)))
            yield _FakeResponse(_V7FakeServerContent(audio=_make_pcm(0, 2800)))
            pre_silence_done.set()
            await sender_finished.wait()
            await _asyncio.sleep(0)
            # Only 0.5s after sender_task_done: must NOT hit 3.0s threshold after reset.
            yield _FakeResponse(_V7FakeServerContent(audio=_make_pcm(0, 500)))
            yield _FakeResponse(_V7FakeServerContent(audio=_make_pcm(1500, 100), turn_complete=True))

        async def _send(audio=None, audio_stream_end=False):
            if audio_stream_end:
                sender_finished.set()

        session = _ScriptedSession(send_fn=_send, receive_fn=_recv)
        _patch_v73(monkeypatch, session)
        diag: dict = {}

        async def chunks():
            yield b"\x01\x00" * 50
            await pre_silence_done.wait()

        tr = GeminiTranslator("fake-key")
        await tr.translate_stream(chunks(), _make_sink(), diagnostics_out=diag)
        assert diag["receiver_end_reason"] == "turn_complete"
        assert diag["translation_output_complete"] is True
        assert diag["quality_warnings"] == []

    @pytest.mark.asyncio
    async def test_t03_same_message_non_silent_part_resets_trailing_silence_hit(self, monkeypatch):
        import asyncio as _asyncio

        sender_finished = _asyncio.Event()

        async def _send(audio=None, audio_stream_end=False):
            if audio_stream_end:
                sender_finished.set()

        async def _recv():
            await sender_finished.wait()
            await _asyncio.sleep(0)
            # Part 1 non-silent sets received_real_audio; Part 2 hits 3.1s silence;
            # Part 3 non-silent MUST reset trailing_silence_hit = False.
            yield _FakeResponse(
                _V7FakeServerContent(
                    audio_parts=[_make_pcm(1000, 100), _make_pcm(0, 3100), _make_pcm(1200, 100)]
                )
            )
            yield _FakeResponse(_V7FakeServerContent(audio=_make_pcm(1400, 100), turn_complete=True))

        session = _ScriptedSession(send_fn=_send, receive_fn=_recv)
        _patch_v73(monkeypatch, session)
        diag: dict = {}

        async def chunks():
            yield b"\x01\x00" * 50

        tr = GeminiTranslator("fake-key")
        await tr.translate_stream(chunks(), _make_sink(), diagnostics_out=diag)
        assert diag["receiver_end_reason"] == "turn_complete"
        assert diag["saw_valid_turn_complete"] is True
        assert diag["translation_output_complete"] is True

    @pytest.mark.asyncio
    async def test_t04_post_input_trailing_silence_without_turn_complete_marks_unknown(self, monkeypatch):
        import asyncio as _asyncio

        sender_finished = _asyncio.Event()

        async def _send(audio=None, audio_stream_end=False):
            if audio_stream_end:
                sender_finished.set()

        async def _recv():
            yield _FakeResponse(_V7FakeServerContent(audio=_make_pcm(1200, 100)))
            await sender_finished.wait()
            await _asyncio.sleep(0)
            yield _FakeResponse(_V7FakeServerContent(audio=_make_pcm(0, 3100)))

        session = _ScriptedSession(send_fn=_send, receive_fn=_recv)
        _patch_v73(monkeypatch, session)
        diag: dict = {}

        async def chunks():
            yield b"\x01\x00" * 50

        tr = GeminiTranslator("fake-key")
        await tr.translate_stream(chunks(), _make_sink(), diagnostics_out=diag)
        assert diag["input_send_complete"] is True
        assert diag["input_stream_finalized"] is True
        assert diag["saw_valid_turn_complete"] is False
        assert diag["translation_output_complete"] is False
        assert diag["translation_output_unknown"] is True
        assert diag["translation_incomplete"] is False
        assert diag["receiver_end_reason"] == "trailing_silence"
        assert diag["session_termination_reason"] == "normal_completed"
        assert diag["quality_warnings"] == [
            "receiver ended on trailing_silence without server turn_complete; output completeness unknown"
        ]


class TestV73Group2EarlyTerminationCaseBDrain:
    @pytest.mark.asyncio
    async def test_t05_case_a_early_turn_complete_locks_reason_and_skips_eos(self, monkeypatch):
        import asyncio as _asyncio

        gate = _asyncio.Event()
        chunk1_sent = _asyncio.Event()

        async def _send(audio=None, audio_stream_end=False):
            if not audio_stream_end:
                chunk1_sent.set()

        async def _recv():
            await chunk1_sent.wait()
            yield _FakeResponse(_V7FakeServerContent(audio=_make_pcm(1000, 50), turn_complete=True))

        session = _ScriptedSession(send_fn=_send, receive_fn=_recv)
        _patch_v73(monkeypatch, session)
        diag: dict = {}

        async def chunks():
            yield b"\x01\x00" * 10
            await gate.wait()
            yield b"\x02\x00" * 10  # pragma: no cover

        tr = GeminiTranslator("fake-key")
        await tr.translate_stream(
            chunks(),
            _make_sink(),
            diagnostics_out=diag,
            expected_input_chunks=2,
            expected_input_bytes=40,
        )
        assert session.eos_calls == 0
        assert diag["session_termination_reason"] == "early_protocol_termination"
        assert diag["audio_stream_end_status"] == "not_attempted"
        assert diag["audio_stream_end_cancel_origin"] == "receiver_protocol_terminated"
        assert diag["sender_cancel_origin"] == "receiver_protocol_terminated"
        assert diag["sender_end_reason"] == "cancelled"
        assert diag["input_send_complete"] is False
        assert diag["input_stream_finalized"] is False
        assert diag["saw_valid_turn_complete"] is True
        assert diag["translation_output_complete"] is False
        assert diag["translation_output_unknown"] is False
        assert diag["translation_incomplete"] is True
        assert diag["unsent_input_chunks"] == 1
        assert diag["unsent_input_bytes"] == 20
        assert diag["quality_warnings"] == [
            "early protocol termination before all input sent (unsent_chunks=1, unsent_bytes=20)"
        ]

    @pytest.mark.asyncio
    async def test_t06_case_b_turn_complete_while_eos_in_flight_awaits_naturally(self, monkeypatch):
        import asyncio as _asyncio

        eos_started = _asyncio.Event()
        release_eos = _asyncio.Event()

        async def _send(audio=None, audio_stream_end=False):
            if audio_stream_end:
                eos_started.set()
                await release_eos.wait()

        async def _recv():
            await eos_started.wait()
            # Release EOS shortly after receiver returns on turn_complete so parent enters Case B natural wait.
            _asyncio.get_running_loop().call_later(0.02, release_eos.set)
            yield _FakeResponse(_V7FakeServerContent(audio=_make_pcm(1000, 50), turn_complete=True))

        session = _ScriptedSession(send_fn=_send, receive_fn=_recv)
        _patch_v73(monkeypatch, session)
        diag: dict = {}

        async def chunks():
            yield b"\x01\x00" * 10

        tr = GeminiTranslator("fake-key")
        await tr.translate_stream(chunks(), _make_sink(), diagnostics_out=diag, expected_input_chunks=1)
        assert session.eos_calls == 1
        assert diag["input_send_complete"] is True
        assert diag["input_stream_finalized"] is True
        assert diag["saw_valid_turn_complete"] is True
        assert diag["translation_output_complete"] is True
        assert diag["translation_output_unknown"] is False
        assert diag["translation_incomplete"] is False
        assert diag["sender_end_reason"] == "completed"
        assert diag["audio_stream_end_status"] == "completed"
        assert diag["session_termination_reason"] == "normal_completed"
        assert diag["cancel_requests_issued_by_role"]["sender"] == 0
        assert diag["quality_warnings"] == []

    @pytest.mark.asyncio
    async def test_t07_stream_ended_case_b_and_case_c_full_field_assertions(self, monkeypatch):
        import asyncio as _asyncio

        # T07-A: Scenario 6A — Case B: stream_ended while EOS still in flight.
        eos_started = _asyncio.Event()
        release_eos = _asyncio.Event()

        async def _send_a(audio=None, audio_stream_end=False):
            if audio_stream_end:
                eos_started.set()
                await release_eos.wait()

        async def _recv_a():
            await eos_started.wait()
            yield _FakeResponse(_V7FakeServerContent(audio=_make_pcm(900, 50)))
            await _asyncio.sleep(0.01)
            release_eos.set()

        session_a = _ScriptedSession(send_fn=_send_a, receive_fn=_recv_a)
        _patch_v73(monkeypatch, session_a)
        diag_a: dict = {}

        async def chunks_a():
            yield b"\x01\x00" * 10

        await GeminiTranslator("fake-key").translate_stream(chunks_a(), _make_sink(), diagnostics_out=diag_a)
        assert diag_a["input_send_complete"] is True
        assert diag_a["input_stream_finalized"] is True
        assert diag_a["audio_stream_end_status"] == "completed"
        assert diag_a["sender_end_reason"] == "completed"
        assert diag_a["receiver_end_reason"] == "stream_ended"
        assert diag_a["saw_valid_turn_complete"] is False
        assert diag_a["translation_output_complete"] is False
        assert diag_a["translation_output_unknown"] is True
        assert diag_a["translation_incomplete"] is False
        assert diag_a["session_termination_reason"] == "normal_completed"
        assert diag_a["primary_error_summary"] is None
        assert diag_a["secondary_errors"] == []
        assert diag_a["cancel_requests_issued_by_role"]["sender"] == 0
        assert diag_a["quality_warnings"] == [
            "receiver stream ended without server turn_complete; output completeness unknown"
        ]

        # T07-B: Scenario 6B — Case C: stream_ended after sender & EOS already completed.
        eos_done = _asyncio.Event()

        async def _send_b(audio=None, audio_stream_end=False):
            if audio_stream_end:
                eos_done.set()

        async def _recv_b():
            await eos_done.wait()
            await _asyncio.sleep(0.02)
            yield _FakeResponse(_V7FakeServerContent(audio=_make_pcm(900, 50)))

        session_b = _ScriptedSession(send_fn=_send_b, receive_fn=_recv_b)
        _patch_v73(monkeypatch, session_b)
        diag_b: dict = {}

        async def chunks_b():
            yield b"\x01\x00" * 10

        await GeminiTranslator("fake-key").translate_stream(chunks_b(), _make_sink(), diagnostics_out=diag_b)
        assert diag_b["input_send_complete"] is True
        assert diag_b["input_stream_finalized"] is True
        assert diag_b["audio_stream_end_status"] == "completed"
        assert diag_b["sender_end_reason"] == "completed"
        assert diag_b["receiver_end_reason"] == "stream_ended"
        assert diag_b["saw_valid_turn_complete"] is False
        assert diag_b["translation_output_complete"] is False
        assert diag_b["translation_output_unknown"] is True
        assert diag_b["translation_incomplete"] is False
        assert diag_b["session_termination_reason"] == "normal_completed"
        assert diag_b["primary_error_summary"] is None
        assert diag_b["secondary_errors"] == []
        assert diag_b["quality_warnings"] == [
            "receiver stream ended without server turn_complete; output completeness unknown"
        ]

    @pytest.mark.asyncio
    async def test_t08_drain_timeout_uses_asyncio_wait_and_preserves_audio(self, monkeypatch):
        import asyncio as _asyncio

        never_set = _asyncio.Event()
        real_wait = _asyncio.wait
        seen_wait_timeouts: list[float | None] = []

        async def _spy_wait(fs, *, timeout=None, return_when=_asyncio.ALL_COMPLETED):
            seen_wait_timeouts.append(timeout)
            if timeout is not None and timeout >= 30.0:
                return await real_wait(fs, timeout=0.02, return_when=return_when)
            return await real_wait(fs, timeout=timeout, return_when=return_when)

        monkeypatch.setattr(_asyncio, "wait", _spy_wait)

        async def _recv():
            yield _FakeResponse(_V7FakeServerContent(audio=_make_pcm(900, 50)))
            await never_set.wait()

        session = _ScriptedSession(receive_fn=_recv)
        _patch_v73(monkeypatch, session)
        sink = _make_sink()
        diag: dict = {}

        async def chunks():
            yield b"\x01\x00" * 10

        await GeminiTranslator("fake-key").translate_stream(chunks(), sink, diagnostics_out=diag)
        assert any(t is not None and t >= 30.0 for t in seen_wait_timeouts)
        assert sink.getvalue() == _make_pcm(900, 50)
        assert diag["receiver_end_reason"] == "drain_timeout"
        assert diag["receiver_cancel_origin"] == "drain_timeout"
        assert diag["session_termination_reason"] == "drain_timeout"
        assert diag["input_send_complete"] is True
        assert diag["input_stream_finalized"] is True
        assert diag["translation_output_complete"] is False
        assert diag["translation_output_unknown"] is True
        assert diag["translation_incomplete"] is True
        assert diag["quality_warnings"] == [
            "receiver drain timed out; already-received audio preserved but output completeness unknown"
        ]

    @pytest.mark.asyncio
    async def test_t09_simultaneous_ok_completion_with_turn_complete(self, monkeypatch):
        import asyncio as _asyncio

        eos_done = _asyncio.Event()

        async def _send(audio=None, audio_stream_end=False):
            if audio_stream_end:
                eos_done.set()

        async def _recv():
            await eos_done.wait()
            yield _FakeResponse(_V7FakeServerContent(audio=_make_pcm(800, 50), turn_complete=True))

        session = _ScriptedSession(send_fn=_send, receive_fn=_recv)
        _patch_v73(monkeypatch, session)
        diag: dict = {}

        async def chunks():
            yield b"\x01\x00" * 10

        await GeminiTranslator("fake-key").translate_stream(chunks(), _make_sink(), diagnostics_out=diag)
        assert diag["input_send_complete"] is True
        assert diag["input_stream_finalized"] is True
        assert diag["saw_valid_turn_complete"] is True
        assert diag["translation_output_complete"] is True
        assert diag["translation_output_unknown"] is False
        assert diag["translation_incomplete"] is False
        assert diag["session_termination_reason"] == "normal_completed"


class TestV73Group3SenderAndEosLifecycle:
    @pytest.mark.asyncio
    async def test_t10_eos_ordinary_failure_after_input_complete(self, monkeypatch):
        import asyncio as _asyncio

        eos_done = _asyncio.Event()

        async def _send(audio=None, audio_stream_end=False):
            if audio_stream_end:
                eos_done.set()
                raise RuntimeError("eos boom")

        async def _recv():
            await eos_done.wait()
            yield _FakeResponse(_V7FakeServerContent(audio=_make_pcm(800, 50), turn_complete=True))

        session = _ScriptedSession(send_fn=_send, receive_fn=_recv)
        _patch_v73(monkeypatch, session)
        diag: dict = {}

        async def chunks():
            yield b"\x01\x00" * 10

        await GeminiTranslator("fake-key").translate_stream(chunks(), _make_sink(), diagnostics_out=diag)
        assert diag["input_send_complete"] is True
        assert diag["input_stream_finalized"] is False
        assert diag["audio_stream_end_status"] == "failed"
        assert diag["session_termination_reason"] == "stream_finalization_failed"
        assert diag["translation_output_complete"] is False
        assert diag["translation_output_unknown"] is True
        assert diag["translation_incomplete"] is True
        assert any("eos boom" in e for e in diag["secondary_errors"])
        assert (
            "audio_stream_end failed; input stream not finalized and final utterance flush may be incomplete"
            in diag["quality_warnings"]
        )

    @pytest.mark.asyncio
    async def test_t11_eos_cancelled_by_external_parent_cancel(self, monkeypatch):
        import asyncio as _asyncio

        eos_started = _asyncio.Event()
        never = _asyncio.Event()

        async def _send(audio=None, audio_stream_end=False):
            if audio_stream_end:
                eos_started.set()
                await never.wait()

        async def _recv():
            await never.wait()
            if False:
                yield None

        session = _ScriptedSession(send_fn=_send, receive_fn=_recv)
        _patch_v73(monkeypatch, session)
        diag: dict = {}

        async def chunks():
            yield b"\x01\x00" * 10

        task = _asyncio.create_task(
            GeminiTranslator("fake-key").translate_stream(chunks(), _make_sink(), diagnostics_out=diag)
        )
        await eos_started.wait()
        task.cancel()
        with pytest.raises(_asyncio.CancelledError):
            await task
        assert diag["input_send_complete"] is True
        assert diag["input_stream_finalized"] is False
        assert diag["sender_end_reason"] == "completed"
        assert diag["audio_stream_end_status"] == "cancelled"
        assert diag["audio_stream_end_cancel_origin"] == "external_cancelled"
        assert diag["session_termination_reason"] == "external_cancelled"
        assert diag["translation_output_unknown"] is True
        assert diag["translation_incomplete"] is True
        assert "audio_stream_end cancelled (external_cancelled); input stream not finalized" in diag["quality_warnings"]

    @pytest.mark.asyncio
    async def test_t12_aclose_ordinary_exception_logged_and_eos_attempted(self, monkeypatch):
        import asyncio as _asyncio

        eos_done = _asyncio.Event()

        class _BadCloseChunks:
            def __init__(self):
                self._done = False

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self._done:
                    raise StopAsyncIteration
                self._done = True
                return b"\x01\x00" * 10

            async def aclose(self):
                raise RuntimeError("aclose boom")

        async def _send(audio=None, audio_stream_end=False):
            if audio_stream_end:
                eos_done.set()

        async def _recv():
            await eos_done.wait()
            yield _FakeResponse(_V7FakeServerContent(audio=_make_pcm(800, 50), turn_complete=True))

        session = _ScriptedSession(send_fn=_send, receive_fn=_recv)
        _patch_v73(monkeypatch, session)
        diag: dict = {}

        await GeminiTranslator("fake-key").translate_stream(_BadCloseChunks(), _make_sink(), diagnostics_out=diag)
        assert session.eos_calls == 1
        assert diag["input_stream_finalized"] is True
        assert any("aclose boom" in e for e in diag["secondary_errors"])
        assert diag["primary_error_summary"] is None

    @pytest.mark.asyncio
    async def test_t13_aclose_cancelled_error_skips_eos_and_sets_both_events(self, monkeypatch):
        import asyncio as _asyncio

        class _CancelCloseChunks:
            def __init__(self):
                self._done = False

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self._done:
                    raise StopAsyncIteration
                self._done = True
                return b"\x01\x00" * 10

            async def aclose(self):
                raise _asyncio.CancelledError("aclose cancelled")

        async def _recv():
            yield _FakeResponse(_V7FakeServerContent(audio=_make_pcm(800, 50), turn_complete=True))

        session = _ScriptedSession(receive_fn=_recv)
        _patch_v73(monkeypatch, session)
        diag: dict = {}

        await GeminiTranslator("fake-key").translate_stream(_CancelCloseChunks(), _make_sink(), diagnostics_out=diag)
        assert session.eos_calls == 0
        assert diag["aclose_cancelled"] is True
        assert diag["audio_stream_end_status"] == "not_attempted"
        assert "[cleanup_cancelled] pcm_chunks.aclose() raised CancelledError" in diag["secondary_errors"]

    @pytest.mark.asyncio
    async def test_t14_scenario_10a_sender_error_aclose_ok_eos_ok(self, monkeypatch):
        import asyncio as _asyncio

        never = _asyncio.Event()

        async def _send(audio=None, audio_stream_end=False):
            if not audio_stream_end:
                raise RuntimeError("sender-Es")

        async def _recv():
            await never.wait()
            if False:
                yield None

        session = _ScriptedSession(send_fn=_send, receive_fn=_recv)
        _patch_v73(monkeypatch, session)
        diag: dict = {}

        async def chunks():
            yield b"\x01\x00" * 10

        with pytest.raises(GeminiError, match="sender-Es"):
            await GeminiTranslator("fake-key").translate_stream(chunks(), _make_sink(), diagnostics_out=diag)
        assert session.eos_calls == 1
        assert diag["input_send_complete"] is False
        assert diag["input_stream_finalized"] is True
        assert diag["translation_incomplete"] is True
        assert diag["session_termination_reason"] == "sender_error"
        assert "sender-Es" in (diag["primary_error_summary"] or "")
        assert diag["secondary_errors"] == []

    @pytest.mark.asyncio
    async def test_t15_scenario_10b_sender_error_aclose_fails_eos_ok(self, monkeypatch):
        import asyncio as _asyncio

        never = _asyncio.Event()

        class _ErrCloseChunks:
            def __init__(self):
                self._done = False

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self._done:
                    raise StopAsyncIteration
                self._done = True
                return b"\x01\x00" * 10

            async def aclose(self):
                raise RuntimeError("aclose-Ec")

        async def _send(audio=None, audio_stream_end=False):
            if not audio_stream_end:
                raise RuntimeError("sender-Es")

        async def _recv():
            await never.wait()
            if False:
                yield None

        session = _ScriptedSession(send_fn=_send, receive_fn=_recv)
        _patch_v73(monkeypatch, session)
        diag: dict = {}

        with pytest.raises(GeminiError, match="sender-Es"):
            await GeminiTranslator("fake-key").translate_stream(_ErrCloseChunks(), _make_sink(), diagnostics_out=diag)
        assert session.eos_calls == 1
        assert diag["input_stream_finalized"] is True
        assert "sender-Es" in (diag["primary_error_summary"] or "")
        assert len(diag["secondary_errors"]) == 1
        assert "aclose-Ec" in diag["secondary_errors"][0]

    @pytest.mark.asyncio
    async def test_t16_scenario_10c_sender_error_eos_fails(self, monkeypatch):
        import asyncio as _asyncio

        never = _asyncio.Event()

        async def _send(audio=None, audio_stream_end=False):
            if not audio_stream_end:
                raise RuntimeError("sender-Es")
            raise RuntimeError("eos-Ee")

        async def _recv():
            await never.wait()
            if False:
                yield None

        session = _ScriptedSession(send_fn=_send, receive_fn=_recv)
        _patch_v73(monkeypatch, session)
        diag: dict = {}

        async def chunks():
            yield b"\x01\x00" * 10

        with pytest.raises(GeminiError, match="sender-Es"):
            await GeminiTranslator("fake-key").translate_stream(chunks(), _make_sink(), diagnostics_out=diag)
        assert diag["input_stream_finalized"] is False
        assert diag["audio_stream_end_status"] == "failed"
        assert "sender-Es" in (diag["primary_error_summary"] or "")
        assert len(diag["secondary_errors"]) == 1
        assert "eos-Ee" in diag["secondary_errors"][0]
        assert any("audio_stream_end failed" in w for w in diag["quality_warnings"])

    @pytest.mark.asyncio
    async def test_t17_scenario_10d1_sender_cancelled_before_eos_receiver_protocol_terminated(self, monkeypatch):
        import asyncio as _asyncio

        gate = _asyncio.Event()

        async def _recv():
            yield _FakeResponse(_V7FakeServerContent(audio=_make_pcm(800, 50), turn_complete=True))

        session = _ScriptedSession(receive_fn=_recv)
        _patch_v73(monkeypatch, session)
        diag: dict = {}

        async def chunks():
            yield b"\x01\x00" * 10
            await gate.wait()

        await GeminiTranslator("fake-key").translate_stream(chunks(), _make_sink(), diagnostics_out=diag)
        assert session.eos_calls == 0
        assert diag["sender_end_reason"] == "cancelled"
        assert diag["sender_cancel_origin"] == "receiver_protocol_terminated"
        assert diag["audio_stream_end_status"] == "not_attempted"
        assert diag["receiver_end_reason"] == "turn_complete"

    @pytest.mark.asyncio
    async def test_t18_scenario_10d2_sender_cancelled_before_eos_peer_cancelled(self, monkeypatch):
        import asyncio as _asyncio

        gate = _asyncio.Event()

        async def _recv():
            raise _asyncio.CancelledError("receiver self-cancel")
            if False:
                yield None

        session = _ScriptedSession(receive_fn=_recv)
        _patch_v73(monkeypatch, session)
        diag: dict = {}

        async def chunks():
            yield b"\x01\x00" * 10
            await gate.wait()

        await GeminiTranslator("fake-key").translate_stream(chunks(), _make_sink(), diagnostics_out=diag)
        assert session.eos_calls == 0
        assert diag["sender_cancel_origin"] == "peer_cancelled"
        assert diag["audio_stream_end_status"] == "not_attempted"
        assert diag["receiver_end_reason"] == "cancelled"
        assert diag["session_termination_reason"] == "cancelled"

    @pytest.mark.asyncio
    async def test_t19_scenario_10d3_sender_cancelled_before_eos_external_cancelled(self, monkeypatch):
        import asyncio as _asyncio

        started = _asyncio.Event()
        never = _asyncio.Event()

        async def _send(audio=None, audio_stream_end=False):
            if not audio_stream_end:
                started.set()
                await never.wait()

        async def _recv():
            await never.wait()
            if False:
                yield None

        session = _ScriptedSession(send_fn=_send, receive_fn=_recv)
        _patch_v73(monkeypatch, session)
        diag: dict = {}

        async def chunks():
            yield b"\x01\x00" * 10

        task = _asyncio.create_task(
            GeminiTranslator("fake-key").translate_stream(chunks(), _make_sink(), diagnostics_out=diag)
        )
        await started.wait()
        task.cancel()
        with pytest.raises(_asyncio.CancelledError):
            await task
        assert session.eos_calls == 0
        assert diag["sender_cancel_origin"] == "external_cancelled"
        assert diag["audio_stream_end_status"] == "not_attempted"
        assert diag["receiver_end_reason"] == "cancelled"
        assert diag["session_termination_reason"] == "external_cancelled"

    @pytest.mark.asyncio
    async def test_t20_scenario_10e_sender_body_error_then_aclose_cancelled(self, monkeypatch):
        import asyncio as _asyncio

        never = _asyncio.Event()

        class _CancelCloseChunks:
            def __init__(self):
                self._done = False

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self._done:
                    raise StopAsyncIteration
                self._done = True
                return b"\x01\x00" * 10

            async def aclose(self):
                raise _asyncio.CancelledError("aclose cancel after Es")

        async def _send(audio=None, audio_stream_end=False):
            if not audio_stream_end:
                raise RuntimeError("sender-Es-10e")

        async def _recv():
            await never.wait()
            if False:
                yield None

        session = _ScriptedSession(send_fn=_send, receive_fn=_recv)
        _patch_v73(monkeypatch, session)
        diag: dict = {}

        with pytest.raises(GeminiError, match="sender-Es-10e"):
            await GeminiTranslator("fake-key").translate_stream(_CancelCloseChunks(), _make_sink(), diagnostics_out=diag)
        assert session.eos_calls == 0
        assert diag["sender_end_reason"] == "error"
        assert "sender-Es-10e" in (diag["sender_body_error_summary"] or "")
        assert "sender-Es-10e" in (diag["primary_error_summary"] or "")
        assert diag["aclose_cancelled"] is True
        assert diag["audio_stream_end_status"] == "not_attempted"
        assert diag["secondary_errors"] == ["[cleanup_cancelled] pcm_chunks.aclose() raised CancelledError"]


class TestV73Group4ReceiverAndCombinedErrors:
    @pytest.mark.asyncio
    async def test_t21_scenario_11a_receiver_error_skips_eos_before_start(self, monkeypatch):
        import asyncio as _asyncio

        started = _asyncio.Event()
        never = _asyncio.Event()

        async def _send(audio=None, audio_stream_end=False):
            if not audio_stream_end:
                started.set()
                await never.wait()

        async def _recv():
            await started.wait()
            raise RuntimeError("receiver-Er")
            if False:
                yield None

        session = _ScriptedSession(send_fn=_send, receive_fn=_recv)
        _patch_v73(monkeypatch, session)
        diag: dict = {}

        async def chunks():
            yield b"\x01\x00" * 10

        with pytest.raises(GeminiError, match="receiver-Er"):
            await GeminiTranslator("fake-key").translate_stream(chunks(), _make_sink(), diagnostics_out=diag)
        assert session.eos_calls == 0
        assert diag["audio_stream_end_status"] == "not_attempted"
        assert diag["audio_stream_end_cancel_origin"] == "peer_error"
        assert diag["session_termination_reason"] == "receiver_error"
        assert "receiver-Er" in (diag["primary_error_summary"] or "")

    @pytest.mark.asyncio
    async def test_t22_scenario_11b_receiver_error_cancels_in_flight_eos(self, monkeypatch):
        import asyncio as _asyncio

        eos_started = _asyncio.Event()
        never = _asyncio.Event()

        async def _send(audio=None, audio_stream_end=False):
            if audio_stream_end:
                eos_started.set()
                await never.wait()

        async def _recv():
            await eos_started.wait()
            raise RuntimeError("receiver-Er-mid-eos")
            if False:
                yield None

        session = _ScriptedSession(send_fn=_send, receive_fn=_recv)
        _patch_v73(monkeypatch, session)
        diag: dict = {}

        async def chunks():
            yield b"\x01\x00" * 10

        with pytest.raises(GeminiError, match="receiver-Er-mid-eos"):
            await GeminiTranslator("fake-key").translate_stream(chunks(), _make_sink(), diagnostics_out=diag)
        assert diag["input_send_complete"] is True
        assert diag["input_stream_finalized"] is False
        assert diag["sender_end_reason"] == "completed"
        assert diag["sender_cancel_origin"] == "peer_error"
        assert diag["audio_stream_end_status"] == "cancelled"
        assert diag["audio_stream_end_cancel_origin"] == "peer_error"
        assert "receiver-Er-mid-eos" in (diag["primary_error_summary"] or "")

    @pytest.mark.asyncio
    async def test_t23_scenario_11c_receiver_error_with_eos_ordinary_failure(self, monkeypatch):
        import asyncio as _asyncio

        eos_started = _asyncio.Event()
        fail_eos = _asyncio.Event()

        async def _send(audio=None, audio_stream_end=False):
            if audio_stream_end:
                eos_started.set()
                # Shield from cancellation check by raising synchronously once signalled
                # after receiver fails (simulates Ee raised before cancel applies).
                try:
                    await fail_eos.wait()
                finally:
                    raise RuntimeError("eos-Ee-11c")

        async def _recv():
            await eos_started.wait()
            fail_eos.set()
            raise RuntimeError("receiver-Er-11c")
            if False:
                yield None

        session = _ScriptedSession(send_fn=_send, receive_fn=_recv)
        _patch_v73(monkeypatch, session)
        diag: dict = {}

        async def chunks():
            yield b"\x01\x00" * 10

        with pytest.raises(GeminiError, match="receiver-Er-11c"):
            await GeminiTranslator("fake-key").translate_stream(chunks(), _make_sink(), diagnostics_out=diag)
        assert diag["input_send_complete"] is True
        assert diag["input_stream_finalized"] is False
        assert diag["sender_end_reason"] == "completed"
        assert diag["receiver_end_reason"] == "error"
        assert diag["audio_stream_end_status"] == "failed"
        assert "receiver-Er-11c" in (diag["primary_error_summary"] or "")
        assert any("eos-Ee-11c" in e for e in diag["secondary_errors"])

    @pytest.mark.asyncio
    async def test_t24_scenario_11d_receiver_error_during_drain_after_eos_ok(self, monkeypatch):
        import asyncio as _asyncio

        eos_done = _asyncio.Event()

        async def _send(audio=None, audio_stream_end=False):
            if audio_stream_end:
                eos_done.set()

        async def _recv():
            await eos_done.wait()
            await _asyncio.sleep(0.02)
            raise RuntimeError("receiver-Er-drain")
            if False:
                yield None

        session = _ScriptedSession(send_fn=_send, receive_fn=_recv)
        _patch_v73(monkeypatch, session)
        diag: dict = {}

        async def chunks():
            yield b"\x01\x00" * 10

        with pytest.raises(GeminiError, match="receiver-Er-drain"):
            await GeminiTranslator("fake-key").translate_stream(chunks(), _make_sink(), diagnostics_out=diag)
        assert diag["input_send_complete"] is True
        assert diag["input_stream_finalized"] is True
        assert diag["sender_end_reason"] == "completed"
        assert diag["receiver_end_reason"] == "error"
        assert "receiver-Er-drain" in (diag["primary_error_summary"] or "")

    @pytest.mark.asyncio
    async def test_t25_scenario_12a_both_error_with_aclose_cancelled_canonical_order(self, monkeypatch):
        import asyncio as _asyncio

        sender_failed = _asyncio.Event()
        receiver_failed = _asyncio.Event()

        class _CancelCloseChunks:
            def __init__(self):
                self._done = False

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self._done:
                    raise StopAsyncIteration
                self._done = True
                return b"\x01\x00" * 10

            async def aclose(self):
                await receiver_failed.wait()
                raise _asyncio.CancelledError("aclose cancel")

        async def _send(audio=None, audio_stream_end=False):
            if not audio_stream_end:
                sender_failed.set()
                raise RuntimeError("sender-Es-12a")

        async def _recv():
            await sender_failed.wait()
            receiver_failed.set()
            raise RuntimeError("receiver-Er-12a")
            if False:
                yield None

        session = _ScriptedSession(send_fn=_send, receive_fn=_recv)
        _patch_v73(monkeypatch, session)
        diag: dict = {}

        with pytest.raises(GeminiError, match="sender-Es-12a"):
            await GeminiTranslator("fake-key").translate_stream(_CancelCloseChunks(), _make_sink(), diagnostics_out=diag)
        assert diag["session_termination_reason"] == "both_error_sender_primary"
        assert "sender-Es-12a" in (diag["primary_error_summary"] or "")
        assert len(diag["secondary_errors"]) == 2
        # Canonical order: Rank 2 (receiver error) before Rank 3 (cleanup cancelled).
        assert "receiver-Er-12a" in diag["secondary_errors"][0]
        assert diag["secondary_errors"][1] == "[cleanup_cancelled] pcm_chunks.aclose() raised CancelledError"

    # T26 is RETIRED (contradictory Scenario 12b removed per V7.3 plan).

    @pytest.mark.asyncio
    async def test_t27_scenario_12c_both_error_eos_failed_canonical_order(self, monkeypatch):
        import asyncio as _asyncio

        eos_done = _asyncio.Event()

        async def _send(audio=None, audio_stream_end=False):
            if not audio_stream_end:
                raise RuntimeError("sender-Es-12c")
            eos_done.set()
            raise RuntimeError("eos-Ee-12c")

        async def _recv():
            await eos_done.wait()
            raise RuntimeError("receiver-Er-12c")
            if False:
                yield None

        session = _ScriptedSession(send_fn=_send, receive_fn=_recv)
        _patch_v73(monkeypatch, session)
        diag: dict = {}

        async def chunks():
            yield b"\x01\x00" * 10

        with pytest.raises(GeminiError, match="sender-Es-12c"):
            await GeminiTranslator("fake-key").translate_stream(chunks(), _make_sink(), diagnostics_out=diag)
        assert diag["session_termination_reason"] == "both_error_sender_primary"
        assert diag["audio_stream_end_status"] == "failed"
        assert "sender-Es-12c" in (diag["primary_error_summary"] or "")
        assert len(diag["secondary_errors"]) == 2
        assert "receiver-Er-12c" in diag["secondary_errors"][0]
        assert "eos-Ee-12c" in diag["secondary_errors"][1]

    @pytest.mark.asyncio
    async def test_t28_scenario_12d_both_error_eos_completed(self, monkeypatch):
        import asyncio as _asyncio

        eos_done = _asyncio.Event()

        async def _send(audio=None, audio_stream_end=False):
            if not audio_stream_end:
                raise RuntimeError("sender-Es-12d")
            eos_done.set()

        async def _recv():
            await eos_done.wait()
            raise RuntimeError("receiver-Er-12d")
            if False:
                yield None

        session = _ScriptedSession(send_fn=_send, receive_fn=_recv)
        _patch_v73(monkeypatch, session)
        diag: dict = {}

        async def chunks():
            yield b"\x01\x00" * 10

        with pytest.raises(GeminiError, match="sender-Es-12d"):
            await GeminiTranslator("fake-key").translate_stream(chunks(), _make_sink(), diagnostics_out=diag)
        assert diag["session_termination_reason"] == "both_error_sender_primary"
        assert diag["input_stream_finalized"] is True
        assert "sender-Es-12d" in (diag["primary_error_summary"] or "")
        assert len(diag["secondary_errors"]) == 1
        assert "receiver-Er-12d" in diag["secondary_errors"][0]


class TestV73Group5CancellationAndFinalization:
    @pytest.mark.asyncio
    async def test_t29_scenario_14_unknown_receiver_self_cancel_after_sender_done(self, monkeypatch):
        import asyncio as _asyncio

        eos_done = _asyncio.Event()

        async def _send(audio=None, audio_stream_end=False):
            if audio_stream_end:
                eos_done.set()

        async def _recv():
            await eos_done.wait()
            await _asyncio.sleep(0.02)
            raise _asyncio.CancelledError("receiver self-cancel")
            if False:
                yield None

        session = _ScriptedSession(send_fn=_send, receive_fn=_recv)
        _patch_v73(monkeypatch, session)
        diag: dict = {}

        async def chunks():
            yield b"\x01\x00" * 10

        await GeminiTranslator("fake-key").translate_stream(chunks(), _make_sink(), diagnostics_out=diag)
        assert diag["input_send_complete"] is True
        assert diag["input_stream_finalized"] is True
        assert diag["receiver_cancel_origin"] == "unknown"
        assert diag["session_termination_reason"] == "cancelled"
        assert diag["translation_output_unknown"] is True
        assert diag["translation_incomplete"] is True

    @pytest.mark.asyncio
    async def test_t30_scenario_15_external_parent_cancel_precedence_and_invariants(self, monkeypatch):
        import asyncio as _asyncio

        sender_started = _asyncio.Event()
        never = _asyncio.Event()

        async def _send(audio=None, audio_stream_end=False):
            if not audio_stream_end:
                sender_started.set()
                await never.wait()

        async def _recv():
            await never.wait()
            if False:
                yield None

        session = _ScriptedSession(send_fn=_send, receive_fn=_recv)
        _patch_v73(monkeypatch, session)
        diag: dict = {}

        async def chunks():
            yield b"\x01\x00" * 10

        task = _asyncio.create_task(
            GeminiTranslator("fake-key").translate_stream(chunks(), _make_sink(), diagnostics_out=diag)
        )
        await sender_started.wait()
        task.cancel()
        with pytest.raises(_asyncio.CancelledError):
            await task
        assert diag["session_termination_reason"] == "external_cancelled"
        assert diag["sender_cancel_origin"] == "external_cancelled"
        assert diag["receiver_cancel_origin"] == "external_cancelled"
        assert diag["ext_cancel_count_seen"] >= 1
        assert diag["ext_cancel_batch_id"] == 1
        assert diag["cancel_requests_issued_by_role"]["sender"] == 1
        assert diag["cancel_requests_issued_by_role"]["receiver"] == 1

    @pytest.mark.asyncio
    async def test_t31_scenario_16_repeated_external_cancel_batch_idempotency(self, monkeypatch):
        import asyncio as _asyncio

        sender_started = _asyncio.Event()
        second_cancel_sent = _asyncio.Event()
        release_sender = _asyncio.Event()

        async def _send(audio=None, audio_stream_end=False):
            if not audio_stream_end:
                sender_started.set()
                try:
                    await release_sender.wait()
                except _asyncio.CancelledError:
                    # Wait briefly until second cancel batch arrives during cleanup.
                    await second_cancel_sent.wait()
                    raise

        async def _recv():
            await _asyncio.Event().wait()
            if False:
                yield None

        session = _ScriptedSession(send_fn=_send, receive_fn=_recv)
        _patch_v73(monkeypatch, session)
        diag: dict = {}

        async def chunks():
            yield b"\x01\x00" * 10

        task = _asyncio.create_task(
            GeminiTranslator("fake-key").translate_stream(chunks(), _make_sink(), diagnostics_out=diag)
        )
        await sender_started.wait()
        task.cancel()
        await _asyncio.sleep(0.01)
        # Second genuinely new external cancel batch while parent awaits sender cleanup.
        task.cancel()
        second_cancel_sent.set()
        with pytest.raises(_asyncio.CancelledError):
            await task
        assert diag["session_termination_reason"] == "external_cancelled"
        assert diag["ext_cancel_batch_id"] >= 2
        assert diag["ext_cancel_count_seen"] >= 2
        # Active sender received at most one cancel per batch; completed receiver is not re-cancelled.
        assert diag["cancel_requests_issued_by_role"]["sender"] >= 1
        assert diag["cancel_requests_issued_by_role"]["receiver"] == 1

    @pytest.mark.asyncio
    async def test_t32_scenario_18_never_started_sender_parent_fallback(self, monkeypatch):
        import asyncio as _asyncio

        session = _ScriptedSession()
        _patch_v73(monkeypatch, session)
        diag: dict = {}

        async def chunks():
            yield b"\x01\x00" * 10

        task = _asyncio.create_task(
            GeminiTranslator("fake-key").translate_stream(chunks(), _make_sink(), diagnostics_out=diag)
        )
        # Cancel before task even gets a chance to execute its first step.
        task.cancel()
        with pytest.raises(_asyncio.CancelledError):
            await task
        assert diag == {}  # Parent coroutine itself never started; must cancel cleanly.

    @pytest.mark.asyncio
    async def test_t33_post_freeze_immutability_under_external_cancel(self, monkeypatch):
        # Verify frozen completion flags stay immutable when external cancel hits in __aexit__.
        import asyncio as _asyncio

        eos_done = _asyncio.Event()

        async def _send(audio=None, audio_stream_end=False):
            if audio_stream_end:
                eos_done.set()

        async def _recv():
            await eos_done.wait()
            yield _FakeResponse(_V7FakeServerContent(audio=_make_pcm(900, 50), turn_complete=True))

        session = _ScriptedSession(send_fn=_send, receive_fn=_recv)
        live = _patch_v73(monkeypatch, session, aexit_cancel=True)
        diag: dict = {}

        async def chunks():
            yield b"\x01\x00" * 10

        with pytest.raises(_asyncio.CancelledError):
            await GeminiTranslator("fake-key").translate_stream(chunks(), _make_sink(), diagnostics_out=diag)
        assert live.exited is True
        assert diag["input_send_complete"] is True
        assert diag["input_stream_finalized"] is True
        assert diag["saw_valid_turn_complete"] is True
        assert diag["translation_output_complete"] is True
        assert diag["translation_output_unknown"] is False
        assert diag["translation_incomplete"] is False
        assert diag["session_termination_reason"] == "external_cancelled"

    @pytest.mark.asyncio
    async def test_t34_scenario_17b_external_cancel_during_ws_aexit(self, monkeypatch):
        import asyncio as _asyncio

        eos_done = _asyncio.Event()

        async def _send(audio=None, audio_stream_end=False):
            if audio_stream_end:
                eos_done.set()

        async def _recv():
            await eos_done.wait()
            yield _FakeResponse(_V7FakeServerContent(audio=_make_pcm(1000, 60), turn_complete=True))

        session = _ScriptedSession(send_fn=_send, receive_fn=_recv)
        live = _patch_v73(monkeypatch, session, aexit_cancel=True)
        diag: dict = {}

        async def chunks():
            yield b"\x01\x00" * 10

        with pytest.raises(_asyncio.CancelledError):
            await GeminiTranslator("fake-key").translate_stream(chunks(), _make_sink(), diagnostics_out=diag)
        assert live.exited is True
        assert diag["translation_output_complete"] is True
        assert diag["translation_output_unknown"] is False
        assert diag["translation_incomplete"] is False
        assert diag["session_termination_reason"] == "external_cancelled"


class TestV73Group6DiagnosticsFileSafety:
    @pytest.mark.asyncio
    async def test_t35_exclusive_diagnostics_filenames_and_sanitization(self, monkeypatch, tmp_path):
        import json as _json
        import wave as _wave

        in_wav = tmp_path / "in.wav"
        with _wave.open(str(in_wav), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(_make_pcm(500, 200, sample_rate=16000))

        ckpt_dir = tmp_path / "ckpt"
        out1 = tmp_path / "out1.wav"
        out2 = tmp_path / "out2.wav"

        async def _fake_translate_stream(self, pcm_chunks, output_sink, **kwargs):
            async for _ in pcm_chunks:
                pass
            output_sink.write(_make_pcm(700, 200, sample_rate=24000))
            diag_out = kwargs.get("diagnostics_out")
            if diag_out is not None:
                diag_out.update(
                    {
                        "system_instruction": "secret system instruction",
                        "transcript_events": [{"text": "secret transcript"}],
                        "chunks": [{"chunk_index": 0}],
                        "first_output_audio_received_ms": 12.5,
                        "input_send_complete": True,
                    }
                )
            from app.models import TranslationStats

            return TranslationStats(chunks_sent=1, chunks_received=1, input_bytes=100, output_bytes=100)

        monkeypatch.setattr(GeminiTranslator, "translate_stream", _fake_translate_stream)
        tr = GeminiTranslator("fake-key")
        await tr.translate_wav_chunked(in_wav, out1, checkpoint_dir=ckpt_dir)
        # Remove checkpoint meta so the second run executes translate_stream again in same ckpt_dir.
        for meta in ckpt_dir.glob("live-chunk-*.json"):
            if ".diagnostics." not in meta.name:
                meta.unlink()
        await tr.translate_wav_chunked(in_wav, out2, checkpoint_dir=ckpt_dir)

        diag_files = sorted(ckpt_dir.glob("live-chunk-000.*.diagnostics.json"))
        assert len(diag_files) == 2
        assert diag_files[0].name != diag_files[1].name
        for f in diag_files:
            data = _json.loads(f.read_text(encoding="utf-8"))
            assert "system_instruction" not in data
            assert "transcript_events" not in data
            assert "chunks" not in data
            assert "first_output_audio_played_ms" not in data
            assert data["first_output_audio_received_ms"] == 12.5
