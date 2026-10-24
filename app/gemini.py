import asyncio
import logging
import os
import sys
import time
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import BinaryIO

from app.errors import (
    AuthenticationError,
    ConnectionError,
    GeminiError,
    InvalidAudioError,
    InvalidModelError,
    QuotaExceededError,
    RateLimitError,
)
from app.keys import ApiKeyPool
from app.models import TranslationStats

logger = logging.getLogger("app.gemini")


def _gemini_debug_enabled() -> bool:
    return os.getenv("DUB_GEMINI_DEBUG", "").strip().lower() in {"1", "true", "yes"}


def _debug(msg: str) -> None:
    # Opt-in only (DUB_GEMINI_DEBUG=1). Transcripts can contain user speech;
    # never print them in normal runs.
    if _gemini_debug_enabled():
        print(f"[gemini-debug {time.monotonic():.2f}] {msg}", file=sys.stderr)


DEFAULT_MODEL = "gemini-3.5-live-translate-preview"
DEFAULT_TARGET_LANGUAGE = "fa"


class GeminiTranslator:
    def __init__(
        self,
        api_key: str | Sequence[str] | ApiKeyPool,
        model_name: str = DEFAULT_MODEL,
        target_language: str = DEFAULT_TARGET_LANGUAGE,
    ):
        """Initialize the translator with API key."""
        self.key_pool = ApiKeyPool.ensure(api_key)
        self.model_name = model_name or DEFAULT_MODEL
        self.target_language = target_language or DEFAULT_TARGET_LANGUAGE

    @property
    def api_key(self) -> str:
        return self.key_pool.current_key

    async def translate_stream(
        self,
        pcm_chunks: AsyncIterator[bytes],
        output_sink: BinaryIO,
    ) -> TranslationStats:
        """Translate audio stream and write output to sink.

        Uses the Gemini Live API (google-genai) bidirectional streaming
        session: audio chunks are sent as they arrive while translated
        audio chunks are received concurrently, not one-request-per-chunk.
        """
        chunks_sent = 0
        chunks_received = 0
        input_bytes = 0
        output_bytes = 0
        start_time = asyncio.get_event_loop().time()

        try:
            genai, types = self._import_genai()
        except ImportError as e:
            raise ImportError("google-genai library is required for Gemini translation") from e

        client = genai.Client(api_key=self.api_key)
        config = types.LiveConnectConfig(
            response_modalities=["AUDIO"],
            input_audio_transcription=types.AudioTranscriptionConfig(),
            output_audio_transcription=types.AudioTranscriptionConfig(),
            translation_config=types.TranslationConfig(
                target_language_code=self.target_language,
                echo_target_language=False,
            ),
        )

        # Accumulated transcripts for QA: what the model heard (source) vs
        # what it produced (translated). Segments arrive incrementally as
        # the model transcribes, so we keep the text from the latest/fullest
        # message for each side rather than trying to diff/append fragments.
        input_transcript_parts: list[str] = []
        output_transcript_parts: list[str] = []

        send_error: BaseException | None = None

        try:
            async with client.aio.live.connect(model=self.model_name, config=config) as session:

                async def sender():
                    nonlocal chunks_sent, input_bytes
                    _debug("sender: starting")
                    # HYPOTHESIS TEST: this is a "realtime_input" API — pacing
                    # chunks to match real playback speed instead of sending
                    # them as fast as possible, in case the model's turn/VAD
                    # logic assumes wall-clock-paced audio. Observed without
                    # pacing: 244 chunks (24.36s of audio) sent in ~0.7s
                    # wall-clock, and the model's translated output went
                    # silent around 10s of output despite the source having
                    # real speech well past that point.
                    loop = asyncio.get_event_loop()
                    stream_start = loop.time()
                    bytes_sent_for_pacing = 0
                    BYTES_PER_SECOND_16K_MONO_S16 = 32000
                    try:
                        async for chunk in pcm_chunks:
                            chunks_sent += 1
                            input_bytes += len(chunk)
                            bytes_sent_for_pacing += len(chunk)

                            # Target wall-clock time for all audio sent so far
                            # to equal real playback duration of that audio.
                            target_elapsed = bytes_sent_for_pacing / BYTES_PER_SECOND_16K_MONO_S16
                            actual_elapsed = loop.time() - stream_start
                            sleep_for = target_elapsed - actual_elapsed
                            if sleep_for > 0:
                                await asyncio.sleep(sleep_for)

                            await session.send_realtime_input(
                                audio=types.Blob(data=chunk, mime_type="audio/pcm;rate=16000")
                            )
                        _debug(
                            f"sender: input exhausted — {chunks_sent} chunks, "
                            f"{input_bytes} bytes (~{input_bytes / 32000.0:.2f}s of 16kHz mono s16 audio), "
                            f"paced send took {loop.time() - stream_start:.2f}s wall-clock"
                        )
                    finally:
                        # If we are cancelled (receiver finished first) the
                        # FFmpeg async generator behind pcm_chunks would stay
                        # suspended with the child transport open, and its
                        # __del__ would fire after the loop closes. Close it
                        # here, while the loop is still running.
                        aclose = getattr(pcm_chunks, "aclose", None)
                        if callable(aclose):
                            try:
                                await aclose()
                            except Exception as e:
                                _debug(f"sender: pcm_chunks.aclose() failed: {e!r}")
                        # Signal end-of-audio-stream so the model can flush any
                        # remaining translated audio and the receiver can end.
                        try:
                            await session.send_realtime_input(audio_stream_end=True)
                            _debug("sender: sent audio_stream_end=True")
                        except Exception as e:
                            _debug(f"sender: audio_stream_end send failed: {e!r}")

                async def receiver():
                    nonlocal chunks_received, output_bytes
                    _debug("receiver: starting")
                    # Silence-based end detection. Observed behavior: this
                    # model streams real translated audio for a while, then
                    # continues streaming indefinitely (steady 1:1 real-time
                    # rate, no turn_complete) with the output apparently
                    # silent after the real content ends — confirmed by ear
                    # (audio audible to ~11s, file kept growing to 178s+).
                    # Since turn_complete never arrives, detect "done" as a
                    # sustained run of near-silent PCM after real audio has
                    # already been received.
                    SAMPLE_WIDTH = 2  # s16
                    SILENCE_AMPLITUDE_THRESHOLD = 200  # out of 32767; near-zero noise floor
                    TRAILING_SILENCE_SECONDS = 3.0
                    OUTPUT_SAMPLE_RATE = 24000
                    trailing_silence_bytes = 0
                    silence_byte_threshold = int(TRAILING_SILENCE_SECONDS * OUTPUT_SAMPLE_RATE * SAMPLE_WIDTH)
                    received_real_audio = False

                    def _is_silent(data: bytes) -> bool:
                        # Cheap check: max absolute sample amplitude in this chunk.
                        if len(data) < 2:
                            return True
                        import struct as _struct

                        count = len(data) // 2
                        samples = _struct.unpack(f"<{count}h", data[: count * 2])
                        return max(abs(s) for s in samples) < SILENCE_AMPLITUDE_THRESHOLD

                    async for response in session.receive():
                        server_content = getattr(response, "server_content", None)
                        if not server_content:
                            _debug(f"receiver: response with no server_content: {response!r}")
                            continue

                        input_transcription = getattr(server_content, "input_transcription", None)
                        if input_transcription is not None:
                            text = getattr(input_transcription, "text", None)
                            if text:
                                input_transcript_parts.append(text)
                                _debug(f"receiver: [SOURCE TRANSCRIPT] {text!r}")

                        output_transcription = getattr(server_content, "output_transcription", None)
                        if output_transcription is not None:
                            text = getattr(output_transcription, "text", None)
                            if text:
                                output_transcript_parts.append(text)
                                _debug(f"receiver: [TRANSLATED TRANSCRIPT] {text!r}")

                        model_turn = getattr(server_content, "model_turn", None)
                        turn_complete = getattr(server_content, "turn_complete", None)
                        interrupted = getattr(server_content, "interrupted", None)
                        if turn_complete:
                            _debug("receiver: server_content.turn_complete=True — model signaled it is done")
                            return
                        if interrupted:
                            _debug("receiver: server_content.interrupted=True")
                        if not model_turn:
                            continue
                        for part in model_turn.parts:
                            inline_data = getattr(part, "inline_data", None)
                            if inline_data and inline_data.data:
                                data = inline_data.data
                                output_sink.write(data)
                                chunks_received += 1
                                output_bytes += len(data)

                                if _is_silent(data):
                                    trailing_silence_bytes += len(data)
                                else:
                                    if not received_real_audio:
                                        received_real_audio = True
                                        _debug("receiver: first non-silent audio received")
                                    trailing_silence_bytes = 0

                                if chunks_received % 20 == 0:
                                    _debug(
                                        f"receiver: {chunks_received} chunks, "
                                        f"{output_bytes} bytes so far "
                                        f"(~{output_bytes / 48000.0:.2f}s of 24kHz mono s16 audio), "
                                        f"trailing silence ~{trailing_silence_bytes / 48000.0:.2f}s"
                                    )

                                if received_real_audio and trailing_silence_bytes >= silence_byte_threshold:
                                    _debug(
                                        f"receiver: {TRAILING_SILENCE_SECONDS:.1f}s of trailing silence "
                                        f"detected after real audio — treating as end of output"
                                    )
                                    return
                    _debug(
                        f"receiver: session.receive() generator ended naturally — "
                        f"{chunks_received} chunks, {output_bytes} bytes total"
                    )

                sender_task = asyncio.create_task(sender())
                receiver_task = asyncio.create_task(receiver())

                # Wait for whichever finishes first. sender() normally finishes
                # first (it stops once all PCM chunks are sent + flushed);
                # receiver() has no natural end signal from the server, so it
                # must be bounded by a timeout once sending is done — it will
                # never finish "on its own" for a short-input request/response
                # style exchange like this one.
                done, pending = await asyncio.wait(
                    {sender_task, receiver_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )

                for task in done:
                    exc = task.exception()
                    if exc is not None:
                        send_error = exc

                if sender_task in done and send_error is None:
                    # Primary end-of-output signal is now silence detection
                    # inside receiver() (see above) — confirmed via testing
                    # that this model streams real audio briefly then
                    # continues emitting silence indefinitely at real-time
                    # pace with no turn_complete. This timeout is now just a
                    # safety net in case silence detection somehow misses.
                    if receiver_task in pending:
                        input_seconds = input_bytes / 32000.0  # 16kHz mono s16
                        drain_timeout = max(30.0, input_seconds * 2.0 + 15.0)
                        _debug(
                            f"orchestrator: sender done ({input_seconds:.2f}s of input sent), "
                            f"waiting up to {drain_timeout:.1f}s (safety net; silence detection "
                            f"should end the receiver sooner in the normal case)"
                        )
                        try:
                            await asyncio.wait_for(receiver_task, timeout=drain_timeout)
                        except TimeoutError:
                            _debug(
                                f"orchestrator: receiver TIMED OUT after {drain_timeout:.1f}s (safety net "
                                f"triggered — silence detection did not fire) and was CANCELLED — "
                                f"{chunks_received} chunks / {output_bytes} bytes delivered"
                            )
                            receiver_task.cancel()
                            try:
                                await receiver_task
                            except (asyncio.CancelledError, Exception):
                                pass
                elif receiver_task in done and send_error is None:
                    # Receiver finished (e.g. server closed the stream) before
                    # the sender did — treat that as done too; cancel sender.
                    if sender_task in pending:
                        sender_task.cancel()
                        try:
                            await sender_task
                        except (asyncio.CancelledError, Exception):
                            pass
                else:
                    # One side raised; stop the other.
                    for task in pending:
                        task.cancel()
                        try:
                            await task
                        except (asyncio.CancelledError, Exception):
                            pass

            if send_error is not None:
                raise send_error

            # Print full transcripts for QA: what was said vs. what was
            # translated. Also write sidecar .txt files next to the output
            # WAV so these persist past the terminal scrollback.
            full_input_transcript = " ".join(input_transcript_parts).strip()
            full_output_transcript = " ".join(output_transcript_parts).strip()
            _debug(f"=== SOURCE TRANSCRIPT (full) ===\n{full_input_transcript or '(empty)'}")
            _debug(f"=== TRANSLATED TRANSCRIPT (full) ===\n{full_output_transcript or '(empty)'}")
            try:
                output_path = getattr(output_sink, "path", None)
                if output_path is not None:
                    transcript_path = Path(str(output_path) + ".transcript.txt")
                    transcript_path.write_text(
                        "=== SOURCE ===\n"
                        + full_input_transcript
                        + "\n\n=== TRANSLATED ===\n"
                        + full_output_transcript,
                        encoding="utf-8",
                    )
                    _debug(f"receiver: wrote transcript sidecar to {transcript_path}")
            except Exception as e:
                _debug(f"receiver: failed to write transcript sidecar: {e!r}")

            end_time = asyncio.get_event_loop().time()
            return TranslationStats(
                chunks_sent=chunks_sent,
                chunks_received=chunks_received,
                input_bytes=input_bytes,
                output_bytes=output_bytes,
                session_duration_seconds=end_time - start_time,
            )

        except Exception as e:
            raise _classify_gemini_error(e) from e

    @staticmethod
    def _import_genai():
        from google import genai
        from google.genai import types

        return genai, types


def _classify_gemini_error(e: Exception) -> GeminiError:
    """Map provider/SDK failures to the app error taxonomy.

    NOTE: a continuous live session cannot be transparently retried
    mid-stream (the input iterator is already consumed); resume needs
    segment checkpoints, which is future work. Callers must not assume
    this session is resumable.
    """
    error_msg = str(e).lower()
    if any(s in error_msg for s in ("auth", "unauthenticated", "api key", "permission", "forbidden", "401", "403")):
        return AuthenticationError(str(e))
    if "quota" in error_msg and "exceeded" in error_msg:
        return QuotaExceededError(str(e))
    if any(s in error_msg for s in ("rate", "resource_exhausted", "429")):
        return RateLimitError(str(e))
    if any(s in error_msg for s in ("model not found", "unknown model", "invalid model", "unsupported model")):
        return InvalidModelError(str(e))
    if any(s in error_msg for s in ("connection", "timeout", "closed", "unavailable", "503", "network")):
        return ConnectionError(str(e))
    if any(s in error_msg for s in ("invalid audio", "invalid blob", "audio format")):
        return InvalidAudioError(str(e))
    return GeminiError(str(e))
