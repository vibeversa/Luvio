import asyncio
import hashlib
import inspect
import json
import logging
import os
import re
import struct
import sys
import time
import wave
from collections.abc import AsyncIterator, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, BinaryIO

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
from app.orchestration.model_catalog import (
    DEFAULT_LIVE_TRANSLATE_FALLBACKS,
    DEFAULT_LIVE_TRANSLATE_MODEL,
)
from app.util.process_manager import current_cancel_token

logger = logging.getLogger("app.gemini")


def _sanitize_error_detail(exc: BaseException) -> str:
    """Return a concise, secret-redacted description of an exception."""
    text = f"{type(exc).__name__}: {exc}"
    text = re.sub(r"AIza[0-9A-Za-z\-_]{10,}", "[REDACTED_KEY]", text)
    text = re.sub(r"(?i)(api[_-]?key|token|authorization)\s*[:=]\s*\S+", r"\1=[REDACTED]", text)
    text = " ".join(text.split())
    return text[:300]


def _gemini_debug_enabled() -> bool:
    return os.getenv("DUB_GEMINI_DEBUG", "").strip().lower() in {"1", "true", "yes"}


def _debug(msg: str) -> None:
    # Opt-in only (DUB_GEMINI_DEBUG=1). Transcripts can contain user speech;
    # never print them in normal runs.
    if _gemini_debug_enabled():
        print(f"[gemini-debug {time.monotonic():.2f}] {msg}", file=sys.stderr)


DEFAULT_MODEL = DEFAULT_LIVE_TRANSLATE_MODEL
DEFAULT_FALLBACK_MODELS = list(DEFAULT_LIVE_TRANSLATE_FALLBACKS)
DEFAULT_TARGET_LANGUAGE = "fa"
DEFAULT_LIVE_TRANSLATE_SYSTEM_INSTRUCTION = (
    "You are a professional voice-dubbing translator. "
    "Translate into natural, everyday spoken Iranian Persian (محاوره‌ای طبیعی و امروزی), "
    "NOT formal written Persian (e.g. say 'اگه' not 'اگر', 'می‌شه' not 'می‌توانید', "
    "'چشماتو ببند' not 'چشمانت را ببند', 'انجام می‌دیم' not 'انجام می‌دهیم', "
    "'هیچ کاری نمی‌شه کرد' not 'نمی‌شود کرد'). "
    "Keep the speaker's pacing tightly aligned with the source audio, preserve pauses "
    "and sentence boundaries instead of speaking continuously across silences, and make "
    "sure the final sentence is translated completely without cutting off early."
)

INPUT_SAMPLE_RATE = 16000
OUTPUT_SAMPLE_RATE = 24000
SAMPLE_WIDTH_BYTES = 2
MAX_CHUNK_SECONDS = 480.0  # <= 8 minutes per Live API session
DEFAULT_DRIFT_WARN_RATIO = 0.10


@dataclass(frozen=True)
class LiveChunkCheckpoint:
    chunk_index: int
    input_start_ms: int
    input_end_ms: int
    output_duration_ms: int
    model_used: str
    target_language: str
    voice_mode: str = "mirror"
    voice_name: str = ""
    context_hash: str = ""
    source_sha256: str = ""
    wav_path: str = ""
    input_transcript: str = ""
    output_transcript: str = ""

    @property
    def input_duration_ms(self) -> int:
        return max(0, self.input_end_ms - self.input_start_ms)

    @property
    def drift_ms(self) -> int:
        return self.output_duration_ms - self.input_duration_ms


def split_wav_silence_boundaries(
    wav_path: Path,
    *,
    max_chunk_seconds: float = MAX_CHUNK_SECONDS,
    silence_threshold: int = 300,
    search_window_seconds: float = 15.0,
) -> list[tuple[int, int]]:
    """Split a 16kHz mono s16 WAV into bounded (start_ms, end_ms) windows.

    Prefers the quietest 100ms frame inside the trailing search window before
    ``max_chunk_seconds`` so chunks do not cut mid-syllable.
    """
    with wave.open(str(wav_path), "rb") as wf:
        rate = wf.getframerate()
        nframes = wf.getnframes()
        width = wf.getsampwidth()
        channels = wf.getnchannels()
        if rate <= 0 or nframes <= 0:
            return []
        max_frames = max(1, int(max_chunk_seconds * rate))
        if nframes <= max_frames:
            return [(0, int(round(nframes * 1000.0 / rate)))]

        window_frames = max(1, int(min(search_window_seconds, max_chunk_seconds * 0.25) * rate))
        frame_block = max(1, int(0.1 * rate))  # 100ms RMS/peak blocks
        spans: list[tuple[int, int]] = []
        cursor = 0

        while cursor < nframes:
            if nframes - cursor <= max_frames:
                spans.append((int(round(cursor * 1000.0 / rate)), int(round(nframes * 1000.0 / rate))))
                break
            target_end = cursor + max_frames
            search_start = max(cursor + frame_block, target_end - window_frames)
            wf.setpos(search_start)
            raw = wf.readframes(target_end - search_start)
            best_pos = target_end
            best_peak = None

            if width == 2 and channels >= 1 and raw:
                bytes_per_frame = width * channels
                block_bytes = frame_block * bytes_per_frame
                for offset in range(0, len(raw) - bytes_per_frame + 1, block_bytes):
                    chunk = raw[offset : offset + block_bytes]
                    nsamp = len(chunk) // 2
                    if nsamp == 0:
                        continue
                    samples = struct.unpack(f"<{nsamp}h", chunk[: nsamp * 2])
                    peak = max(abs(s) for s in samples)
                    if best_peak is None or peak < best_peak:
                        best_peak = peak
                        best_pos = search_start + (offset // bytes_per_frame) + frame_block // 2
                        if peak < silence_threshold:
                            break
            best_pos = min(nframes, max(cursor + 1, best_pos))
            spans.append((int(round(cursor * 1000.0 / rate)), int(round(best_pos * 1000.0 / rate))))
            cursor = best_pos
        return spans


class _ByteBufferSink:
    """In-memory sink capturing raw PCM bytes for chunked checkpointing."""

    def __init__(self, path: Path | None = None) -> None:
        self._buf = bytearray()
        self.path = path

    def write(self, data: bytes) -> int:
        self._buf.extend(data)
        return len(data)

    def getvalue(self) -> bytes:
        return bytes(self._buf)


class GeminiTranslator:
    def __init__(
        self,
        api_key: str | Sequence[str] | ApiKeyPool,
        model_name: str = DEFAULT_MODEL,
        target_language: str = DEFAULT_TARGET_LANGUAGE,
        *,
        fallback_models: list[str] | tuple[str, ...] | None = None,
        voice_name: str | None = None,
        system_instruction: str | None = None,
    ):
        """Initialize the translator with API key and optional live settings."""
        self.key_pool = ApiKeyPool.ensure(api_key)
        self.model_name = model_name or DEFAULT_MODEL
        self.fallback_models = list(fallback_models) if fallback_models is not None else list(DEFAULT_FALLBACK_MODELS)
        self.target_language = target_language or DEFAULT_TARGET_LANGUAGE
        self.voice_name = (voice_name or "").strip() or None
        self.system_instruction = (system_instruction or "").strip() or None
        self.model_used = self.model_name
        self.last_input_transcript = ""
        self.last_output_transcript = ""

    @property
    def api_key(self) -> str:
        return self.key_pool.current_key

    def _build_live_config(self, types: Any) -> Any:
        cfg_kwargs: dict[str, Any] = {
            "response_modalities": ["AUDIO"],
            "input_audio_transcription": types.AudioTranscriptionConfig(),
            "output_audio_transcription": types.AudioTranscriptionConfig(),
            "translation_config": types.TranslationConfig(
                target_language_code=self.target_language,
                echo_target_language=False,
            ),
        }
        # Q5: preset voice via speech_config when explicitly chosen; omit for speaker mirroring.
        if self.voice_name and self.voice_name.lower() not in ("mirror", "auto", "default"):
            cfg_kwargs["speech_config"] = types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=self.voice_name)
                )
            )
        # Q5: global context passed at session setup time.
        if self.system_instruction:
            cfg_kwargs["system_instruction"] = self.system_instruction
        return types.LiveConnectConfig(**cfg_kwargs)

    async def translate_stream(
        self,
        pcm_chunks: AsyncIterator[bytes],
        output_sink: BinaryIO,
        *,
        model_override: str | None = None,
        diagnostics_out: dict[str, Any] | None = None,
        expected_input_chunks: int | None = None,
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
        active_model = model_override or self.model_name
        self.model_used = active_model
        cancel_token = current_cancel_token.get()

        try:
            genai, types = self._import_genai()
        except ImportError as e:
            raise ImportError("google-genai library is required for Gemini translation") from e

        client = genai.Client(api_key=self.api_key)
        config = self._build_live_config(types)

        input_transcript_parts: list[str] = []
        output_transcript_parts: list[str] = []
        diag_chunks: list[dict[str, Any]] = []
        diag_transcripts: list[dict[str, Any]] = []
        diag_send_events: list[dict[str, Any]] = []
        diag_cancellations: list[dict[str, Any]] = []
        diag_timeouts: list[dict[str, Any]] = []
        diag_origin = asyncio.get_event_loop().time()

        def _rel_ms() -> float:
            return round((asyncio.get_event_loop().time() - diag_origin) * 1000.0, 2)

        if diagnostics_out is not None:
            diagnostics_out.update(
                {
                    "model": active_model,
                    "target_language": self.target_language,
                    "voice_name": self.voice_name,
                    "system_instruction": self.system_instruction,
                    # Session lifecycle
                    "session_setup_started_ms": _rel_ms(),
                    "session_setup_completed_ms": None,
                    "sender_task_completed_ms": None,
                    "receiver_task_completed_ms": None,
                    "session_closed_ms": None,
                    "cancellation_events": diag_cancellations,
                    "timeout_events": diag_timeouts,
                    # Sender diagnostics
                    "expected_input_chunks": expected_input_chunks,
                    "chunks_attempted": 0,
                    "chunks_sent_ok": 0,
                    "input_bytes_attempted": 0,
                    "input_bytes_sent_ok": 0,
                    "first_send_attempt_ms": None,
                    "first_source_audio_sent_ms": None,
                    "sender_completed_ms": None,
                    "sender_end_reason": None,
                    "sender_cancelled_ms": None,
                    "sender_cancel_reason": None,
                    "sender_error": None,
                    # audio_stream_end diagnostics
                    "audio_stream_end_attempted_ms": None,
                    "audio_stream_end_sent_ms": None,
                    "audio_stream_end_status": "not_attempted",
                    "audio_stream_end_error": None,
                    # Receiver diagnostics
                    "first_server_message_ms": None,
                    "first_input_transcript_ms": None,
                    "first_output_transcript_ms": None,
                    "first_output_audio_received_ms": None,
                    "first_nonzero_output_audio_received_ms": None,
                    "first_output_audio_played_ms": None,
                    "total_output_chunks": 0,
                    "total_output_bytes": 0,
                    "silent_chunk_count": 0,
                    "silent_duration_ms": 0.0,
                    "last_nonzero_output_audio_ms": None,
                    "receiver_finished_ms": None,
                    "receiver_end_reason": None,
                    "receiver_error": None,
                    # Detailed events (preserved for V6 compatibility)
                    "chunks": diag_chunks,
                    "transcript_events": diag_transcripts,
                    "send_summary": diag_send_events,
                }
            )

        send_error: BaseException | None = None
        sender_cancel_reason: str | None = None
        receiver_cancel_reason: str | None = None

        try:
            async with client.aio.live.connect(model=active_model, config=config) as session:
                if diagnostics_out is not None:
                    diagnostics_out["session_setup_completed_ms"] = _rel_ms()

                async def sender():
                    nonlocal chunks_sent, input_bytes
                    _debug("sender: starting")
                    loop = asyncio.get_event_loop()
                    stream_start = loop.time()
                    bytes_for_pacing = 0
                    chunks_attempted_local = 0
                    bytes_attempted_local = 0
                    BYTES_PER_SECOND_16K_MONO_S16 = 32000
                    try:
                        async for chunk in pcm_chunks:
                            if cancel_token and hasattr(cancel_token, "check_cancelled"):
                                cancel_token.check_cancelled()
                            bytes_for_pacing += len(chunk)

                            target_elapsed = bytes_for_pacing / BYTES_PER_SECOND_16K_MONO_S16
                            actual_elapsed = loop.time() - stream_start
                            sleep_for = target_elapsed - actual_elapsed
                            if sleep_for > 0:
                                await asyncio.sleep(sleep_for)

                            chunks_attempted_local += 1
                            bytes_attempted_local += len(chunk)
                            if diagnostics_out is not None:
                                diagnostics_out["chunks_attempted"] = chunks_attempted_local
                                diagnostics_out["input_bytes_attempted"] = bytes_attempted_local
                                if diagnostics_out["first_send_attempt_ms"] is None:
                                    diagnostics_out["first_send_attempt_ms"] = _rel_ms()

                            await session.send_realtime_input(
                                audio=types.Blob(data=chunk, mime_type="audio/pcm;rate=16000")
                            )

                            # Increment successful-send counters ONLY after await returns.
                            chunks_sent += 1
                            input_bytes += len(chunk)
                            if diagnostics_out is not None:
                                diagnostics_out["chunks_sent_ok"] = chunks_sent
                                diagnostics_out["input_bytes_sent_ok"] = input_bytes
                                if diagnostics_out["first_source_audio_sent_ms"] is None:
                                    diagnostics_out["first_source_audio_sent_ms"] = _rel_ms()
                                if chunks_sent == 1 or chunks_sent % 50 == 0:
                                    diag_send_events.append(
                                        {
                                            "chunk_index": chunks_sent - 1,
                                            "sent_at_ms": _rel_ms(),
                                            "input_timeline_ms": round(input_bytes * 1000.0 / 32000.0, 1),
                                        }
                                    )
                        if diagnostics_out is not None:
                            diagnostics_out["sender_end_reason"] = "completed"
                            if chunks_sent > 0 and (
                                not diag_send_events or diag_send_events[-1]["chunk_index"] != chunks_sent - 1
                            ):
                                diag_send_events.append(
                                    {
                                        "chunk_index": chunks_sent - 1,
                                        "sent_at_ms": _rel_ms(),
                                        "input_timeline_ms": round(input_bytes * 1000.0 / 32000.0, 1),
                                    }
                                )
                        _debug(
                            f"sender: input exhausted — {chunks_sent}/{chunks_attempted_local} chunks sent ok, "
                            f"{input_bytes} bytes (~{input_bytes / 32000.0:.2f}s of 16kHz mono s16 audio), "
                            f"paced send took {loop.time() - stream_start:.2f}s wall-clock"
                        )
                    except asyncio.CancelledError:
                        if diagnostics_out is not None:
                            diagnostics_out["sender_end_reason"] = "cancelled"
                            diagnostics_out["sender_cancelled_ms"] = _rel_ms()
                            diagnostics_out["sender_cancel_reason"] = sender_cancel_reason or "cancelled"
                        raise
                    except Exception as e:
                        if diagnostics_out is not None:
                            diagnostics_out["sender_end_reason"] = "error"
                            diagnostics_out["sender_error"] = _sanitize_error_detail(e)
                        raise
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
                        # Note: this records SDK call completion, NOT server receipt ack.
                        if diagnostics_out is not None:
                            diagnostics_out["audio_stream_end_attempted_ms"] = _rel_ms()
                            diagnostics_out["audio_stream_end_status"] = "attempted"
                        try:
                            await session.send_realtime_input(audio_stream_end=True)
                            if diagnostics_out is not None:
                                diagnostics_out["audio_stream_end_sent_ms"] = _rel_ms()
                                diagnostics_out["audio_stream_end_status"] = "completed"
                            _debug("sender: send_realtime_input(audio_stream_end=True) completed")
                        except asyncio.CancelledError as e:
                            if diagnostics_out is not None:
                                diagnostics_out["audio_stream_end_status"] = "cancelled"
                                diagnostics_out["audio_stream_end_error"] = _sanitize_error_detail(e)
                            raise
                        except Exception as e:
                            if diagnostics_out is not None:
                                diagnostics_out["audio_stream_end_status"] = "failed"
                                diagnostics_out["audio_stream_end_error"] = _sanitize_error_detail(e)
                            _debug(f"sender: audio_stream_end send failed: {e!r}")
                        finally:
                            if diagnostics_out is not None:
                                diagnostics_out["sender_completed_ms"] = _rel_ms()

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
                    silent_chunk_count = 0
                    silent_duration_ms = 0.0

                    def _is_silent(data: bytes) -> bool:
                        # Cheap check: max absolute sample amplitude in this chunk.
                        if len(data) < 2:
                            return True
                        import struct as _struct

                        count = len(data) // 2
                        samples = _struct.unpack(f"<{count}h", data[: count * 2])
                        return max(abs(s) for s in samples) < SILENCE_AMPLITUDE_THRESHOLD

                    prev_arrival_ms: float | None = None
                    try:
                        async for response in session.receive():
                            if cancel_token and hasattr(cancel_token, "check_cancelled"):
                                cancel_token.check_cancelled()
                            if diagnostics_out is not None and diagnostics_out["first_server_message_ms"] is None:
                                diagnostics_out["first_server_message_ms"] = _rel_ms()

                            server_content = getattr(response, "server_content", None)
                            if not server_content:
                                _debug(f"receiver: response with no server_content: {response!r}")
                                continue

                            # 1. Process input transcription
                            input_transcription = getattr(server_content, "input_transcription", None)
                            if input_transcription is not None:
                                text = getattr(input_transcription, "text", None)
                                if text:
                                    input_transcript_parts.append(text)
                                    if diagnostics_out is not None:
                                        now_tx_ms = _rel_ms()
                                        if diagnostics_out["first_input_transcript_ms"] is None:
                                            diagnostics_out["first_input_transcript_ms"] = now_tx_ms
                                        diag_transcripts.append(
                                            {"kind": "input", "at_ms": now_tx_ms, "text": text}
                                        )
                                    _debug(f"receiver: [SOURCE TRANSCRIPT] {text!r}")

                            # 2. Process output transcription
                            output_transcription = getattr(server_content, "output_transcription", None)
                            if output_transcription is not None:
                                text = getattr(output_transcription, "text", None)
                                if text:
                                    output_transcript_parts.append(text)
                                    if diagnostics_out is not None:
                                        now_tx_ms = _rel_ms()
                                        if diagnostics_out["first_output_transcript_ms"] is None:
                                            diagnostics_out["first_output_transcript_ms"] = now_tx_ms
                                        diag_transcripts.append(
                                            {"kind": "output", "at_ms": now_tx_ms, "text": text}
                                        )
                                    _debug(f"receiver: [TRANSLATED TRANSCRIPT] {text!r}")

                            # 3. Process EVERY available model_turn.parts audio payload
                            # BEFORE evaluating terminal flags (V7.1).
                            model_turn = getattr(server_content, "model_turn", None)
                            turn_complete = getattr(server_content, "turn_complete", None)
                            interrupted = getattr(server_content, "interrupted", None)
                            trailing_silence_hit = False

                            parts = getattr(model_turn, "parts", None) if model_turn else None
                            if parts:
                                for part in parts:
                                    inline_data = getattr(part, "inline_data", None)
                                    if inline_data and inline_data.data:
                                        data = inline_data.data
                                        now_ms = _rel_ms()
                                        silent = _is_silent(data)
                                        pre_bytes = output_bytes
                                        output_sink.write(data)
                                        chunks_received += 1
                                        output_bytes += len(data)
                                        dur_ms = round(len(data) * 1000.0 / (OUTPUT_SAMPLE_RATE * SAMPLE_WIDTH), 2)

                                        if silent:
                                            silent_chunk_count += 1
                                            silent_duration_ms = round(silent_duration_ms + dur_ms, 2)
                                            trailing_silence_bytes += len(data)
                                        else:
                                            if not received_real_audio:
                                                received_real_audio = True
                                                _debug("receiver: first non-silent audio received")
                                            trailing_silence_bytes = 0

                                        if diagnostics_out is not None:
                                            diagnostics_out["total_output_chunks"] = chunks_received
                                            diagnostics_out["total_output_bytes"] = output_bytes
                                            diagnostics_out["silent_chunk_count"] = silent_chunk_count
                                            diagnostics_out["silent_duration_ms"] = silent_duration_ms
                                            if diagnostics_out["first_output_audio_received_ms"] is None:
                                                diagnostics_out["first_output_audio_received_ms"] = now_ms
                                                diagnostics_out["first_output_audio_played_ms"] = now_ms
                                            if not silent:
                                                if diagnostics_out["first_nonzero_output_audio_received_ms"] is None:
                                                    diagnostics_out["first_nonzero_output_audio_received_ms"] = now_ms
                                                diagnostics_out["last_nonzero_output_audio_ms"] = now_ms
                                            import math as _math
                                            import struct as _struct

                                            cnt = len(data) // 2
                                            if cnt > 0:
                                                smps = _struct.unpack(f"<{cnt}h", data[: cnt * 2])
                                                max_abs = max(abs(s) for s in smps)
                                                rms = _math.sqrt(sum(s * s for s in smps) / cnt)
                                                rms_db = round(20.0 * _math.log10(rms / 32768.0), 1) if rms > 0 else -120.0
                                            else:
                                                max_abs = 0
                                                rms_db = -120.0
                                            tl_start_ms = round(pre_bytes * 1000.0 / (OUTPUT_SAMPLE_RATE * SAMPLE_WIDTH), 2)
                                            diag_chunks.append(
                                                {
                                                    "chunk_index": chunks_received - 1,
                                                    "arrival_ms": now_ms,
                                                    "inter_arrival_ms": (
                                                        round(now_ms - prev_arrival_ms, 2)
                                                        if prev_arrival_ms is not None
                                                        else 0.0
                                                    ),
                                                    "duration_ms": dur_ms,
                                                    "timeline_start_ms": tl_start_ms,
                                                    "timeline_end_ms": round(tl_start_ms + dur_ms, 2),
                                                    "max_abs": max_abs,
                                                    "rms_db": rms_db,
                                                    "is_silent": silent,
                                                }
                                            )
                                            prev_arrival_ms = now_ms

                                        if chunks_received % 20 == 0:
                                            _debug(
                                                f"receiver: {chunks_received} chunks, "
                                                f"{output_bytes} bytes so far "
                                                f"(~{output_bytes / 48000.0:.2f}s of 24kHz mono s16 audio), "
                                                f"trailing silence ~{trailing_silence_bytes / 48000.0:.2f}s"
                                            )

                                        if received_real_audio and trailing_silence_bytes >= silence_byte_threshold:
                                            trailing_silence_hit = True

                            # 4. Only after processing ALL payload belonging to the current
                            # message, evaluate terminal/status conditions (V7.1).
                            if interrupted:
                                _debug("receiver: server_content.interrupted=True")
                            if turn_complete:
                                if diagnostics_out is not None:
                                    diagnostics_out["receiver_end_reason"] = "turn_complete"
                                    diagnostics_out["receiver_finished_ms"] = _rel_ms()
                                _debug("receiver: server_content.turn_complete=True — model signaled it is done")
                                return
                            if trailing_silence_hit:
                                if diagnostics_out is not None:
                                    diagnostics_out["receiver_end_reason"] = "trailing_silence"
                                    diagnostics_out["receiver_finished_ms"] = _rel_ms()
                                _debug(
                                    f"receiver: {TRAILING_SILENCE_SECONDS:.1f}s of trailing silence "
                                    f"detected after real audio — treating as end of output"
                                )
                                return
                        if diagnostics_out is not None:
                            diagnostics_out["receiver_end_reason"] = "stream_ended"
                            diagnostics_out["receiver_finished_ms"] = _rel_ms()
                        _debug(
                            f"receiver: session.receive() generator ended naturally — "
                            f"{chunks_received} chunks, {output_bytes} bytes total"
                        )
                    except asyncio.CancelledError:
                        if diagnostics_out is not None:
                            if diagnostics_out["receiver_end_reason"] is None:
                                diagnostics_out["receiver_end_reason"] = "cancelled"
                            if diagnostics_out["receiver_finished_ms"] is None:
                                diagnostics_out["receiver_finished_ms"] = _rel_ms()
                            diag_cancellations.append(
                                {
                                    "task": "receiver",
                                    "at_ms": _rel_ms(),
                                    "reason": receiver_cancel_reason or "cancelled",
                                }
                            )
                        raise
                    except Exception as e:
                        if diagnostics_out is not None:
                            diagnostics_out["receiver_end_reason"] = "error"
                            diagnostics_out["receiver_error"] = _sanitize_error_detail(e)
                            diagnostics_out["receiver_finished_ms"] = _rel_ms()
                        raise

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
                    if diagnostics_out is not None:
                        diagnostics_out["sender_task_completed_ms"] = _rel_ms()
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
                            timeout_at_ms = _rel_ms()
                            receiver_cancel_reason = "drain_timeout"
                            if diagnostics_out is not None:
                                diagnostics_out["receiver_end_reason"] = "drain_timeout"
                                diagnostics_out["receiver_finished_ms"] = timeout_at_ms
                                diag_timeouts.append(
                                    {
                                        "kind": "drain_timeout",
                                        "at_ms": timeout_at_ms,
                                        "timeout_seconds": round(drain_timeout, 2),
                                    }
                                )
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
                    if diagnostics_out is not None:
                        diagnostics_out["receiver_task_completed_ms"] = _rel_ms()
                elif receiver_task in done and send_error is None:
                    if diagnostics_out is not None:
                        diagnostics_out["receiver_task_completed_ms"] = _rel_ms()
                    # Receiver finished (e.g. server closed the stream) before
                    # the sender did — treat that as done too; cancel sender.
                    if sender_task in pending:
                        sender_cancel_reason = "receiver_finished_first"
                        if diagnostics_out is not None:
                            diag_cancellations.append(
                                {
                                    "task": "sender",
                                    "at_ms": _rel_ms(),
                                    "reason": sender_cancel_reason,
                                }
                            )
                        sender_task.cancel()
                        try:
                            await sender_task
                        except (asyncio.CancelledError, Exception):
                            pass
                    if diagnostics_out is not None:
                        diagnostics_out["sender_task_completed_ms"] = _rel_ms()
                else:
                    # One side raised; stop the other.
                    sender_cancel_reason = "peer_error"
                    receiver_cancel_reason = "peer_error"
                    for task in pending:
                        if diagnostics_out is not None:
                            diag_cancellations.append(
                                {
                                    "task": "sender" if task is sender_task else "receiver",
                                    "at_ms": _rel_ms(),
                                    "reason": "peer_error",
                                }
                            )
                        task.cancel()
                        try:
                            await task
                        except (asyncio.CancelledError, Exception):
                            pass
                    if diagnostics_out is not None:
                        now_done_ms = _rel_ms()
                        if diagnostics_out["sender_task_completed_ms"] is None:
                            diagnostics_out["sender_task_completed_ms"] = now_done_ms
                        if diagnostics_out["receiver_task_completed_ms"] is None:
                            diagnostics_out["receiver_task_completed_ms"] = now_done_ms

            if diagnostics_out is not None:
                diagnostics_out["session_closed_ms"] = _rel_ms()

            if send_error is not None:
                raise send_error

            # Print full transcripts for QA: what was said vs. what was
            # translated. Also write sidecar .txt files next to the output
            # WAV so these persist past the terminal scrollback.
            full_input_transcript = " ".join(input_transcript_parts).strip()
            full_output_transcript = " ".join(output_transcript_parts).strip()
            self.last_input_transcript = full_input_transcript
            self.last_output_transcript = full_output_transcript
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

    async def translate_wav_chunked(
        self,
        input_wav: Path,
        output_wav: Path,
        *,
        checkpoint_dir: Path | None = None,
        max_chunk_seconds: float = MAX_CHUNK_SECONDS,
        stream_chunk_bytes: int = 3200,
        drift_warn_ratio: float = DEFAULT_DRIFT_WARN_RATIO,
        trim_trailing_silence: bool = True,
        ffmpeg_path: Path | None = None,
        max_live_atempo: float = 1.25,
        trailing_source_silence_ms: int = 0,
    ) -> dict[str, Any]:
        """Translate a 16kHz mono s16 WAV using bounded, checkpointed chunks.

        - Splits input at silence boundaries (<= ``max_chunk_seconds``).
        - Saves ``live-chunk-XXX.wav`` + ``live-chunk-XXX.json`` sidecars.
        - On resume/retry, skips already-checkpointed valid chunks.
        - Trims trailing detection silence emitted while awaiting end-of-stream.
        - When ``ffmpeg_path`` is provided and a trimmed chunk still exceeds its
          input window, applies gentle pitch-preserving ``atempo`` (bounded by
          ``max_live_atempo``) so output matches the video timeline.
        - Falls back across ``fallback_models`` at chunk boundaries.
        - Places 24kHz mono s16 output chunks at ``input_start_ms`` offsets into
          ``output_wav`` and computes drift metadata.
        """
        from app.media.mixing import fit_wav_to_duration, trim_pcm_silence, wav_duration_ms

        input_wav = Path(input_wav)
        output_wav = Path(output_wav)
        ckpt_dir = Path(checkpoint_dir) if checkpoint_dir is not None else output_wav.parent / "live-chunks"
        ckpt_dir.mkdir(parents=True, exist_ok=True)
        cancel_token = current_cancel_token.get()

        spans = split_wav_silence_boundaries(input_wav, max_chunk_seconds=max_chunk_seconds)
        if not spans:
            raise InvalidAudioError(f"Input audio is empty: {input_wav}")

        voice_mode = (
            "preset" if (self.voice_name and self.voice_name.lower() not in ("mirror", "auto", "default")) else "mirror"
        )
        eff_voice_name = (self.voice_name or "").strip().lower() if voice_mode == "preset" else ""
        context_hash = hashlib.sha256((self.system_instruction or "").encode("utf-8")).hexdigest()[:16]
        source_sha256 = hashlib.sha256(input_wav.read_bytes()).hexdigest()[:16]
        candidate_models = [self.model_name] + [m for m in self.fallback_models if m != self.model_name]
        checkpoints: list[LiveChunkCheckpoint] = []
        total_input_ms = 0
        total_output_ms = 0
        drift_warnings: list[str] = []

        with wave.open(str(input_wav), "rb") as in_wf:
            in_rate = in_wf.getframerate()
            in_width = in_wf.getsampwidth()
            in_channels = in_wf.getnchannels()

            for idx, (start_ms, end_ms) in enumerate(spans):
                if cancel_token and hasattr(cancel_token, "check_cancelled"):
                    cancel_token.check_cancelled()
                chunk_wav = ckpt_dir / f"live-chunk-{idx:03d}.wav"
                chunk_meta = ckpt_dir / f"live-chunk-{idx:03d}.json"
                input_dur_ms = max(0, end_ms - start_ms)

                # Reuse valid checkpointed chunk on resume/reconnect.
                if chunk_wav.is_file() and chunk_wav.stat().st_size > 44 and chunk_meta.is_file():
                    try:
                        saved = json.loads(chunk_meta.read_text(encoding="utf-8"))
                        if (
                            saved.get("input_start_ms") == start_ms
                            and saved.get("input_end_ms") == end_ms
                            and saved.get("target_language") == self.target_language
                            and saved.get("voice_mode") == voice_mode
                            and saved.get("voice_name", "") == eff_voice_name
                            and saved.get("context_hash", "") == context_hash
                            and saved.get("source_sha256", "") == source_sha256
                        ):
                            ckpt = LiveChunkCheckpoint(
                                chunk_index=idx,
                                input_start_ms=start_ms,
                                input_end_ms=end_ms,
                                output_duration_ms=int(saved.get("output_duration_ms", 0)),
                                model_used=str(saved.get("model_used", self.model_name)),
                                target_language=self.target_language,
                                voice_mode=voice_mode,
                                voice_name=eff_voice_name,
                                context_hash=context_hash,
                                source_sha256=source_sha256,
                                wav_path=str(chunk_wav),
                                input_transcript=str(saved.get("input_transcript", "")),
                                output_transcript=str(saved.get("output_transcript", "")),
                            )
                            checkpoints.append(ckpt)
                            total_input_ms += input_dur_ms
                            total_output_ms += ckpt.output_duration_ms
                            continue
                    except (OSError, json.JSONDecodeError, ValueError):
                        pass

                start_frame = int(round(start_ms * in_rate / 1000.0))
                end_frame = int(round(end_ms * in_rate / 1000.0))
                in_wf.setpos(min(start_frame, in_wf.getnframes()))
                raw_pcm = in_wf.readframes(max(0, end_frame - start_frame))
                if in_channels > 1 and in_width == 2:
                    # Ensure mono s16 PCM for Live API
                    samples = struct.unpack(f"<{len(raw_pcm) // 2}h", raw_pcm)
                    raw_pcm = struct.pack(f"<{len(samples) // in_channels}h", *samples[::in_channels])

                # Append trailing digital silence to the *input stream only* so
                # the simultaneous Live Translate model receives a clean pause
                # to finish transcribing and translating the final utterance
                # before audio_stream_end=True arrives. Does not alter input_end_ms.
                stream_pcm = raw_pcm
                if trailing_source_silence_ms > 0 and idx == len(spans) - 1:
                    pad_frames = int(round(trailing_source_silence_ms * in_rate / 1000.0))
                    stream_pcm = raw_pcm + (b"\x00" * (pad_frames * SAMPLE_WIDTH_BYTES))

                async def _iter_pcm(data: bytes = stream_pcm) -> AsyncIterator[bytes]:
                    for off in range(0, len(data), stream_chunk_bytes):
                        if cancel_token and hasattr(cancel_token, "check_cancelled"):
                            cancel_token.check_cancelled()
                        yield data[off : off + stream_chunk_bytes]
                        await asyncio.sleep(0)

                expected_chunk_count = (
                    (len(stream_pcm) + stream_chunk_bytes - 1) // stream_chunk_bytes if stream_pcm else 0
                )
                ts_sig = inspect.signature(self.translate_stream)
                accepts_diag = "diagnostics_out" in ts_sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in ts_sig.parameters.values()
                )
                accepts_expected = "expected_input_chunks" in ts_sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in ts_sig.parameters.values()
                )

                last_exc: Exception | None = None
                pcm_out = b""
                used_model = self.model_name
                chunk_diag: dict[str, Any] = {}
                for cand in candidate_models:
                    sink = _ByteBufferSink(path=chunk_wav)
                    chunk_diag = {}
                    call_kwargs: dict[str, Any] = {"model_override": cand}
                    if accepts_diag:
                        call_kwargs["diagnostics_out"] = chunk_diag
                    if accepts_expected:
                        call_kwargs["expected_input_chunks"] = expected_chunk_count
                    try:
                        await self.translate_stream(_iter_pcm(), sink, **call_kwargs)  # type: ignore[arg-type]
                        pcm_out = sink.getvalue()
                        used_model = cand
                        last_exc = None
                        break
                    except Exception as exc:
                        last_exc = exc
                        logger.warning(
                            "Live translate chunk %d failed on %s (%s); trying next fallback at chunk boundary",
                            idx,
                            cand,
                            exc,
                        )
                        continue
                if last_exc is not None:
                    raise last_exc

                if chunk_diag:
                    safe_diag = {
                        k: v
                        for k, v in chunk_diag.items()
                        if k not in ("system_instruction", "transcript_events", "chunks")
                    }
                    diag_path = ckpt_dir / f"live-chunk-{idx:03d}.diagnostics.json"
                    try:
                        diag_path.write_text(json.dumps(safe_diag, indent=2, ensure_ascii=False), encoding="utf-8")
                    except OSError as exc:
                        logger.debug("Failed to write chunk diagnostics %s: %s", diag_path, exc)

                raw_out_dur_ms = int(round(len(pcm_out) * 1000.0 / (OUTPUT_SAMPLE_RATE * SAMPLE_WIDTH_BYTES)))
                if trim_trailing_silence:
                    trimmed_pcm = trim_pcm_silence(
                        pcm_out,
                        OUTPUT_SAMPLE_RATE,
                        threshold=200,
                        leading=False,
                        trailing=True,
                        pad_ms=150,
                    )
                    trimmed_ms = raw_out_dur_ms - int(
                        round(len(trimmed_pcm) * 1000.0 / (OUTPUT_SAMPLE_RATE * SAMPLE_WIDTH_BYTES))
                    )
                    if trimmed_ms > 0:
                        logger.info(
                            "Live translate chunk %d trimmed %dms trailing silence (%dms -> %dms)",
                            idx,
                            trimmed_ms,
                            raw_out_dur_ms,
                            raw_out_dur_ms - trimmed_ms,
                        )
                    pcm_out = trimmed_pcm

                out_dur_ms = int(round(len(pcm_out) * 1000.0 / (OUTPUT_SAMPLE_RATE * SAMPLE_WIDTH_BYTES)))
                chunk_wav.parent.mkdir(parents=True, exist_ok=True)
                with wave.open(str(chunk_wav), "wb") as out_wf:
                    out_wf.setnchannels(1)
                    out_wf.setsampwidth(SAMPLE_WIDTH_BYTES)
                    out_wf.setframerate(OUTPUT_SAMPLE_RATE)
                    out_wf.writeframes(pcm_out)

                if ffmpeg_path is not None and input_dur_ms > 0 and out_dur_ms > input_dur_ms + 50:
                    pre_fit_ms = out_dur_ms
                    _, applied_ratio = fit_wav_to_duration(
                        ffmpeg_path,
                        chunk_wav,
                        chunk_wav,
                        input_dur_ms,
                        max_atempo=max_live_atempo,
                    )
                    out_dur_ms = int(wav_duration_ms(chunk_wav))
                    if applied_ratio > 1.0:
                        logger.info(
                            "Live translate chunk %d duration-fitted with pitch-preserving atempo %.3fx (%dms -> %dms, input=%dms)",
                            idx,
                            applied_ratio,
                            pre_fit_ms,
                            out_dur_ms,
                            input_dur_ms,
                        )

                ckpt = LiveChunkCheckpoint(
                    chunk_index=idx,
                    input_start_ms=start_ms,
                    input_end_ms=end_ms,
                    output_duration_ms=out_dur_ms,
                    model_used=used_model,
                    target_language=self.target_language,
                    voice_mode=voice_mode,
                    voice_name=eff_voice_name,
                    context_hash=context_hash,
                    source_sha256=source_sha256,
                    wav_path=str(chunk_wav),
                    input_transcript=self.last_input_transcript,
                    output_transcript=self.last_output_transcript,
                )
                chunk_meta.write_text(json.dumps(asdict(ckpt), indent=2, ensure_ascii=False), encoding="utf-8")
                checkpoints.append(ckpt)
                total_input_ms += input_dur_ms
                total_output_ms += out_dur_ms

                if input_dur_ms > 0:
                    drift_ratio = abs(ckpt.drift_ms) / float(input_dur_ms)
                    if drift_ratio > drift_warn_ratio:
                        msg = (
                            f"Chunk {idx} drift {ckpt.drift_ms:+d}ms "
                            f"({drift_ratio * 100:.1f}% vs {input_dur_ms}ms input) exceeds {drift_warn_ratio * 100:.0f}%"
                        )
                        logger.warning(msg)
                        drift_warnings.append(msg)

        # Place each chunk at its input_start_ms offset so drift cannot accumulate
        # across chunk boundaries; warn if a chunk overruns its slot.
        output_wav.parent.mkdir(parents=True, exist_ok=True)
        bytes_per_frame = SAMPLE_WIDTH_BYTES  # mono s16
        cursor_frame = 0
        with wave.open(str(output_wav), "wb") as final_wf:
            final_wf.setnchannels(1)
            final_wf.setsampwidth(SAMPLE_WIDTH_BYTES)
            final_wf.setframerate(OUTPUT_SAMPLE_RATE)
            for idx, ckpt in enumerate(checkpoints):
                target_start_frame = int(round(ckpt.input_start_ms * OUTPUT_SAMPLE_RATE / 1000.0))
                if target_start_frame > cursor_frame:
                    pad_frames = target_start_frame - cursor_frame
                    final_wf.writeframes(b"\x00" * (pad_frames * bytes_per_frame))
                    cursor_frame = target_start_frame
                elif target_start_frame < cursor_frame:
                    overrun_ms = int(round((cursor_frame - target_start_frame) * 1000.0 / OUTPUT_SAMPLE_RATE))
                    msg = (
                        f"Chunk {idx} starts {overrun_ms}ms late because previous chunk overran "
                        f"input_start_ms={ckpt.input_start_ms}ms"
                    )
                    logger.warning(msg)
                    drift_warnings.append(msg)
                with wave.open(ckpt.wav_path, "rb") as cw:
                    pcm_data = cw.readframes(cw.getnframes())
                    final_wf.writeframes(pcm_data)
                    cursor_frame += len(pcm_data) // bytes_per_frame

        total_output_ms = int(round(cursor_frame * 1000.0 / OUTPUT_SAMPLE_RATE)) if checkpoints else 0
        total_drift_ms = total_output_ms - total_input_ms
        if total_input_ms > 0 and abs(total_drift_ms) / float(total_input_ms) > drift_warn_ratio:
            logger.warning(
                "Live translate total drift %+dms (%.1f%% of %dms source)",
                total_drift_ms,
                (abs(total_drift_ms) / float(total_input_ms)) * 100.0,
                total_input_ms,
            )

        self.model_used = checkpoints[-1].model_used if checkpoints else self.model_name
        combined_input_transcript = " ".join(c.input_transcript for c in checkpoints if c.input_transcript).strip()
        combined_output_transcript = " ".join(c.output_transcript for c in checkpoints if c.output_transcript).strip()
        return {
            "path": str(output_wav),
            "sample_rate": OUTPUT_SAMPLE_RATE,
            "channels": 1,
            "duration_ms": total_output_ms,
            "input_duration_ms": total_input_ms,
            "total_drift_ms": total_drift_ms,
            "drift_warnings": drift_warnings,
            "model_used": self.model_used,
            "target_language": self.target_language,
            "voice_mode": voice_mode,
            "input_transcript": combined_input_transcript,
            "output_transcript": combined_output_transcript,
            "chunks": [asdict(c) for c in checkpoints],
        }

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
