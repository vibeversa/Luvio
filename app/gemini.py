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
import uuid
import wave
from collections.abc import AsyncIterator, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO, Literal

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
CLEANUP_WARN_TIMEOUT_S = 10.0

_VALID_CANCEL_ORIGINS = (
    "receiver_protocol_terminated",
    "peer_error",
    "peer_cancelled",
    "drain_timeout",
    "external_cancelled",
)
_VALID_ACTIVE_DISPOSITIONS = ("cancel", "await_naturally")
_EOS_SKIP_ORIGINS = frozenset(
    {
        "receiver_protocol_terminated",
        "external_cancelled",
        "peer_error",
        "peer_cancelled",
    }
)
_CLEANUP_CANCELLED_SUMMARY = "[cleanup_cancelled] pcm_chunks.aclose() raised CancelledError"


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
        expected_input_bytes: int | None = None,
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
                    "session_state": "connecting",
                    "session_termination_reason": None,
                    "session_setup_started_ms": _rel_ms(),
                    "session_setup_completed_ms": None,
                    "sender_task_completed_ms": None,
                    "receiver_task_completed_ms": None,
                    "session_closed_ms": None,
                    "cleanup_stuck_child": False,
                    "cancellation_events": diag_cancellations,
                    "timeout_events": diag_timeouts,
                    # Completion (frozen at shutdown)
                    "input_send_complete": False,
                    "input_stream_finalized": False,
                    "saw_valid_turn_complete": False,
                    "translation_output_complete": False,
                    "translation_output_unknown": False,
                    "translation_incomplete": False,
                    # Sender diagnostics
                    "expected_input_chunks": expected_input_chunks,
                    "expected_input_bytes": expected_input_bytes,
                    "chunks_attempted": 0,
                    "chunks_sent_ok": 0,
                    "input_bytes_attempted": 0,
                    "input_bytes_sent_ok": 0,
                    "unsent_input_chunks": None,
                    "unsent_input_bytes": None,
                    "first_send_attempt_ms": None,
                    "first_source_audio_sent_ms": None,
                    "sender_completed_ms": None,
                    "sender_end_reason": None,
                    "sender_cancelled_ms": None,
                    "sender_cancel_origin": None,
                    "sender_error": None,
                    # audio_stream_end diagnostics
                    "audio_stream_end_attempted_ms": None,
                    "audio_stream_end_sent_ms": None,
                    "audio_stream_end_status": "not_attempted",
                    "audio_stream_end_cancel_origin": None,
                    "audio_stream_end_error": None,
                    "aclose_cancelled": False,
                    # Receiver diagnostics
                    "first_server_message_ms": None,
                    "first_input_transcript_ms": None,
                    "first_output_transcript_ms": None,
                    "first_output_audio_received_ms": None,
                    "first_nonzero_output_audio_received_ms": None,
                    "total_output_chunks": 0,
                    "total_output_bytes": 0,
                    "silent_chunk_count": 0,
                    "silent_duration_ms": 0.0,
                    "last_nonzero_output_audio_ms": None,
                    "receiver_finished_ms": None,
                    "receiver_end_reason": None,
                    "receiver_error": None,
                    "receiver_cancel_origin": None,
                    # Cancellation, errors & warnings
                    "ext_cancel_count_seen": 0,
                    "ext_cancel_batch_id": 0,
                    "cancel_requests_issued_by_role": {"sender": 0, "receiver": 0},
                    "sender_body_error_summary": None,
                    "primary_error_summary": None,
                    "secondary_errors": [],
                    "quality_warnings": [],
                    # Detailed events (preserved for V6 compatibility)
                    "chunks": diag_chunks,
                    "transcript_events": diag_transcripts,
                    "send_summary": diag_send_events,
                }
            )

        # V7.3 parent-owned lifecycle events & state bookkeeping
        input_send_done = asyncio.Event()
        audio_stream_end_done = asyncio.Event()
        sender_task_done = asyncio.Event()

        send_error: BaseException | None = None
        sender_body_error: BaseException | None = None
        sender_end_reason: str | None = None
        receiver_end_reason: str | None = None
        receiver_protocol_terminated = False
        saw_valid_turn_complete = False
        aclose_cancelled = False
        eos_finalized = False
        audio_stream_end_status = "not_attempted"
        audio_stream_end_attempted_ms: float | None = None
        audio_stream_end_sent_ms: float | None = None
        audio_stream_end_cancel_origin: str | None = None
        audio_stream_end_error: str | None = None
        cleanup_stuck_child = False
        session_state = "connecting"
        session_termination_reason: str | None = None
        parent_task = asyncio.current_task()
        parent_cancelling_seen = parent_task.cancelling() if parent_task is not None else 0
        ext_cancel: asyncio.CancelledError | None = None
        ext_cancel_count_seen = 0
        ext_cancel_batch_id = 0
        ext_cancel_issued_batch_by_task: dict[asyncio.Task[Any], int] = {}
        non_external_cancel_issued_tasks: set[asyncio.Task[Any]] = set()
        cancel_requests_issued_by_role: dict[str, int] = {"sender": 0, "receiver": 0}
        assigned_cancel_origin: dict[asyncio.Task[Any], str] = {}
        cancel_origin_by_task: dict[asyncio.Task[Any], str] = {}
        disposition: dict[asyncio.Task[Any], Literal["cancel", "await_naturally", "already_done"]] = {}
        inspected_tasks: set[asyncio.Task[Any]] = set()
        results_errors: dict[str, BaseException] = {}
        secondary_records: list[tuple[int, int, int, BaseException | None, str]] = []
        secondary_seq = 0
        secondary_insert_idx = 0
        secondary_errors: list[str] = []
        quality_warnings: list[str] = []
        completion_frozen = False
        primary_error: BaseException | None = None
        sender_task: asyncio.Task[Any] | None = None
        receiver_task: asyncio.Task[Any] | None = None

        def _append_secondary_diag(
            *,
            category: str,
            text: str,
            exc: BaseException | None = None,
            seq_override: int | None = None,
        ) -> None:
            nonlocal secondary_seq, secondary_insert_idx
            rank_map = {"sender": 1, "receiver": 2, "cleanup": 3, "other": 4}
            rank = rank_map.get(category, 4)
            if seq_override is None:
                secondary_seq += 1
                seq_val = secondary_seq
            else:
                seq_val = seq_override
            secondary_insert_idx += 1
            secondary_records.append((rank, seq_val, secondary_insert_idx, exc, text))

        def _build_secondary_errors(primary: BaseException | None) -> list[str]:
            seen_exc_ids: set[int] = {id(primary)} if primary is not None else set()
            candidates: list[tuple[int, int, int, BaseException | None, str]] = []
            # Rank 1: sender error
            s_err = sender_body_error if sender_body_error is not None else results_errors.get("sender")
            if s_err is not None:
                candidates.append((1, 0, 0, s_err, _sanitize_error_detail(s_err)))
            # Rank 2: receiver error
            r_err = results_errors.get("receiver")
            if r_err is not None:
                candidates.append((2, 0, 0, r_err, _sanitize_error_detail(r_err)))
            # Ranks 3 & 4: cleanup/cancel & remaining diagnostics
            candidates.extend(secondary_records)
            surviving: list[tuple[int, int, int, str]] = []
            for rank, seq_val, ins_idx, exc_obj, fmt_text in candidates:
                if exc_obj is not None:
                    eid = id(exc_obj)
                    if eid in seen_exc_ids:
                        continue
                    seen_exc_ids.add(eid)
                surviving.append((rank, seq_val, ins_idx, fmt_text))
            surviving.sort(key=lambda item: (item[0], item[1], item[2]))
            return [item[3] for item in surviving]

        try:
            async with client.aio.live.connect(model=active_model, config=config) as session:
                if diagnostics_out is not None:
                    diagnostics_out["session_setup_completed_ms"] = _rel_ms()

                def _resolve_eos_skip_origin() -> str | None:
                    if aclose_cancelled:
                        return cancel_origin_by_task.get(sender_task, "unknown") if sender_task is not None else "unknown"
                    if receiver_protocol_terminated:
                        return "receiver_protocol_terminated"
                    if sender_task is not None:
                        origin = cancel_origin_by_task.get(sender_task)
                        if origin in _EOS_SKIP_ORIGINS:
                            return origin
                    return None

                async def sender():
                    nonlocal chunks_sent, input_bytes, sender_body_error, sender_end_reason
                    nonlocal aclose_cancelled, eos_finalized
                    nonlocal audio_stream_end_status, audio_stream_end_attempted_ms
                    nonlocal audio_stream_end_sent_ms, audio_stream_end_cancel_origin
                    nonlocal audio_stream_end_error
                    _debug("sender: starting")
                    loop = asyncio.get_event_loop()
                    stream_start = loop.time()
                    bytes_for_pacing = 0
                    chunks_attempted_local = 0
                    bytes_attempted_local = 0
                    BYTES_PER_SECOND_16K_MONO_S16 = 32000
                    try:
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
                            # Normal loop exhaustion: mark input_send_done BEFORE entering finally/EOS.
                            input_send_done.set()
                            sender_end_reason = "completed"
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
                            if sender_body_error is None and not input_send_done.is_set():
                                sender_end_reason = "cancelled"
                                if diagnostics_out is not None:
                                    diagnostics_out["sender_end_reason"] = "cancelled"
                                    diagnostics_out["sender_cancelled_ms"] = _rel_ms()
                                    diagnostics_out["sender_cancel_origin"] = (
                                        cancel_origin_by_task.get(sender_task, "unknown")
                                        if sender_task is not None
                                        else "unknown"
                                    )
                            raise
                        except Exception as e:
                            # Capture sender_body_error BEFORE entering finally/aclose cleanup.
                            sender_body_error = e
                            sender_end_reason = "error"
                            if diagnostics_out is not None:
                                sanitized = _sanitize_error_detail(e)
                                diagnostics_out["sender_end_reason"] = "error"
                                diagnostics_out["sender_error"] = sanitized
                                diagnostics_out["sender_body_error_summary"] = sanitized
                            raise
                        finally:
                            # Close pcm_chunks inside the running event loop; ordinary exceptions
                            # are secondary diagnostics and must not skip EOS. CancelledError during
                            # aclose() skips EOS and still exits through the shared eos_finalized block.
                            aclose = getattr(pcm_chunks, "aclose", None)
                            if callable(aclose):
                                try:
                                    await aclose()
                                except asyncio.CancelledError:
                                    aclose_cancelled = True
                                    if diagnostics_out is not None:
                                        diagnostics_out["aclose_cancelled"] = True
                                    _append_secondary_diag(
                                        category="cleanup",
                                        text=_CLEANUP_CANCELLED_SUMMARY,
                                        exc=None,
                                    )
                                    # Still finalize EOS phase via the shared block without attempting EOS.
                                    if not eos_finalized:
                                        try:
                                            audio_stream_end_status = "not_attempted"
                                            audio_stream_end_cancel_origin = _resolve_eos_skip_origin()
                                        finally:
                                            eos_finalized = True
                                            if diagnostics_out is not None:
                                                diagnostics_out["audio_stream_end_status"] = audio_stream_end_status
                                                diagnostics_out["audio_stream_end_cancel_origin"] = (
                                                    audio_stream_end_cancel_origin
                                                )
                                            audio_stream_end_done.set()
                                    raise
                                except Exception as e:
                                    _append_secondary_diag(
                                        category="cleanup",
                                        text=_sanitize_error_detail(e),
                                        exc=e,
                                    )
                                    _debug(f"sender: pcm_chunks.aclose() failed: {e!r}")

                            if not eos_finalized:
                                try:
                                    skip_origin = _resolve_eos_skip_origin()
                                    if skip_origin is not None:
                                        audio_stream_end_status = "not_attempted"
                                        audio_stream_end_cancel_origin = skip_origin
                                    else:
                                        audio_stream_end_attempted_ms = _rel_ms()
                                        audio_stream_end_status = "attempted"
                                        if diagnostics_out is not None:
                                            diagnostics_out["audio_stream_end_attempted_ms"] = (
                                                audio_stream_end_attempted_ms
                                            )
                                            diagnostics_out["audio_stream_end_status"] = "attempted"
                                        await session.send_realtime_input(audio_stream_end=True)
                                        audio_stream_end_sent_ms = _rel_ms()
                                        audio_stream_end_status = "completed"
                                        if diagnostics_out is not None:
                                            diagnostics_out["audio_stream_end_sent_ms"] = audio_stream_end_sent_ms
                                            diagnostics_out["audio_stream_end_status"] = "completed"
                                        _debug("sender: send_realtime_input(audio_stream_end=True) completed")
                                except asyncio.CancelledError as e:
                                    audio_stream_end_status = "cancelled"
                                    audio_stream_end_cancel_origin = (
                                        cancel_origin_by_task.get(sender_task, "unknown")
                                        if sender_task is not None
                                        else "unknown"
                                    )
                                    audio_stream_end_error = _sanitize_error_detail(e)
                                    if diagnostics_out is not None:
                                        diagnostics_out["audio_stream_end_status"] = "cancelled"
                                        diagnostics_out["audio_stream_end_cancel_origin"] = (
                                            audio_stream_end_cancel_origin
                                        )
                                        diagnostics_out["audio_stream_end_error"] = audio_stream_end_error
                                    raise
                                except Exception as e:
                                    audio_stream_end_status = "failed"
                                    audio_stream_end_error = _sanitize_error_detail(e)
                                    if diagnostics_out is not None:
                                        diagnostics_out["audio_stream_end_status"] = "failed"
                                        diagnostics_out["audio_stream_end_error"] = audio_stream_end_error
                                    _append_secondary_diag(
                                        category="cleanup",
                                        text=audio_stream_end_error,
                                        exc=e,
                                    )
                                    _debug(f"sender: audio_stream_end send failed: {e!r}")
                                finally:
                                    eos_finalized = True
                                    if diagnostics_out is not None:
                                        diagnostics_out["audio_stream_end_status"] = audio_stream_end_status
                                        diagnostics_out["audio_stream_end_cancel_origin"] = (
                                            audio_stream_end_cancel_origin
                                        )
                                        diagnostics_out["audio_stream_end_error"] = audio_stream_end_error
                                    audio_stream_end_done.set()
                    finally:
                        if diagnostics_out is not None:
                            diagnostics_out["sender_completed_ms"] = _rel_ms()
                        # Guaranteed strictly AFTER audio_stream_end_done.set().
                        sender_task_done.set()

                async def receiver():
                    nonlocal chunks_received, output_bytes, receiver_end_reason, saw_valid_turn_complete
                    _debug("receiver: starting")
                    # Silence-based end detection (V7.3: gated strictly on sender_task_done).
                    SAMPLE_WIDTH = 2  # s16
                    SILENCE_AMPLITUDE_THRESHOLD = 200  # out of 32767; near-zero noise floor
                    TRAILING_SILENCE_SECONDS = 3.0
                    OUTPUT_SAMPLE_RATE = 24000
                    trailing_silence_bytes = 0
                    silence_byte_threshold = int(TRAILING_SILENCE_SECONDS * OUTPUT_SAMPLE_RATE * SAMPLE_WIDTH)
                    received_real_audio = False
                    silent_chunk_count = 0
                    silent_duration_ms = 0.0
                    armed_post_input_silence = False
                    trailing_silence_hit = False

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
                            # Step 1: check external cancel token.
                            if cancel_token and hasattr(cancel_token, "check_cancelled"):
                                cancel_token.check_cancelled()
                            # Step 2: arm post-input trailing-silence window once after sender_task_done.
                            if sender_task_done.is_set() and not armed_post_input_silence:
                                trailing_silence_bytes = 0
                                trailing_silence_hit = False
                                armed_post_input_silence = True
                            if diagnostics_out is not None and diagnostics_out["first_server_message_ms"] is None:
                                diagnostics_out["first_server_message_ms"] = _rel_ms()

                            # Step 3: skip frame if no server_content.
                            server_content = getattr(response, "server_content", None)
                            if not server_content:
                                _debug(f"receiver: response with no server_content: {response!r}")
                                continue

                            # Step 4: process input transcription.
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

                            # Step 5: process output transcription.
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

                            # Step 6: process EVERY available model_turn.parts audio payload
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
                                            trailing_silence_hit = False

                                        if diagnostics_out is not None:
                                            diagnostics_out["total_output_chunks"] = chunks_received
                                            diagnostics_out["total_output_bytes"] = output_bytes
                                            diagnostics_out["silent_chunk_count"] = silent_chunk_count
                                            diagnostics_out["silent_duration_ms"] = silent_duration_ms
                                            if diagnostics_out["first_output_audio_received_ms"] is None:
                                                diagnostics_out["first_output_audio_received_ms"] = now_ms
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

                            # Step 7: evaluate terminal/status conditions AFTER all payloads in
                            # the current message have been processed (V7.1 + V7.3).
                            if interrupted:
                                _debug("receiver: server_content.interrupted=True")
                            if turn_complete:
                                saw_valid_turn_complete = True
                                receiver_end_reason = "turn_complete"
                                if diagnostics_out is not None:
                                    diagnostics_out["receiver_end_reason"] = "turn_complete"
                                    diagnostics_out["receiver_finished_ms"] = _rel_ms()
                                _debug("receiver: server_content.turn_complete=True — model signaled it is done")
                                return
                            if trailing_silence_hit and sender_task_done.is_set():
                                receiver_end_reason = "trailing_silence"
                                if diagnostics_out is not None:
                                    diagnostics_out["receiver_end_reason"] = "trailing_silence"
                                    diagnostics_out["receiver_finished_ms"] = _rel_ms()
                                _debug(
                                    f"receiver: {TRAILING_SILENCE_SECONDS:.1f}s of trailing silence "
                                    f"detected after sender completion — treating as end of output"
                                )
                                return
                        receiver_end_reason = "stream_ended"
                        if diagnostics_out is not None:
                            diagnostics_out["receiver_end_reason"] = "stream_ended"
                            diagnostics_out["receiver_finished_ms"] = _rel_ms()
                        _debug(
                            f"receiver: session.receive() generator ended naturally — "
                            f"{chunks_received} chunks, {output_bytes} bytes total"
                        )
                    except asyncio.CancelledError:
                        if receiver_end_reason is None:
                            receiver_end_reason = "cancelled"
                        if diagnostics_out is not None:
                            if diagnostics_out["receiver_end_reason"] is None:
                                diagnostics_out["receiver_end_reason"] = receiver_end_reason
                            if diagnostics_out["receiver_finished_ms"] is None:
                                diagnostics_out["receiver_finished_ms"] = _rel_ms()
                        raise
                    except Exception as e:
                        receiver_end_reason = "error"
                        if diagnostics_out is not None:
                            diagnostics_out["receiver_end_reason"] = "error"
                            diagnostics_out["receiver_error"] = _sanitize_error_detail(e)
                            diagnostics_out["receiver_finished_ms"] = _rel_ms()
                        raise

                def _record_cancelled_origin(role: str, origin: str) -> None:
                    if role == "sender":
                        if diagnostics_out is not None:
                            diagnostics_out["sender_cancel_origin"] = origin
                    else:
                        if diagnostics_out is not None:
                            diagnostics_out["receiver_cancel_origin"] = origin
                    if diagnostics_out is not None:
                        diag_cancellations.append(
                            {"task": role, "at_ms": _rel_ms(), "reason": origin}
                        )

                def _collect_task_result(task: asyncio.Task[Any], role: str) -> None:
                    if not task.done() or task in inspected_tasks:
                        return
                    inspected_tasks.add(task)
                    if task.cancelled():
                        _record_cancelled_origin(role, cancel_origin_by_task.get(task, "unknown"))
                        return
                    exc = task.exception()
                    if exc is not None:
                        results_errors[role] = exc

                def _request_child_cancel(
                    child: asyncio.Task[Any],
                    role: str,
                    origin: str,
                    *,
                    batch_id: int | None = None,
                ) -> bool:
                    if child.done():
                        disposition[child] = "already_done"
                        # Do NOT overwrite historical cancel_origin_by_task or call .cancel().
                        return False
                    if disposition.get(child) != "cancel":
                        raise RuntimeError(
                            f"V7.3 invariant violation: _request_child_cancel called for {role} "
                            f"with disposition={disposition.get(child)!r}"
                        )
                    if origin not in _VALID_CANCEL_ORIGINS:
                        raise RuntimeError(
                            f"V7.3 invariant violation: invalid cancel origin {origin!r} for {role}"
                        )
                    if origin == "external_cancelled":
                        if batch_id is None:
                            raise RuntimeError(
                                f"V7.3 invariant violation: missing batch_id for external cancel on {role}"
                            )
                        if ext_cancel_issued_batch_by_task.get(child) == batch_id:
                            return False  # Idempotent: already issued for this batch
                        cancel_origin_by_task[child] = "external_cancelled"
                        ext_cancel_issued_batch_by_task[child] = batch_id
                    else:
                        if child in non_external_cancel_issued_tasks:
                            return False
                        cancel_origin_by_task[child] = origin
                        non_external_cancel_issued_tasks.add(child)
                    child.cancel()
                    cancel_requests_issued_by_role[role] += 1
                    return True

                def _record_parent_cancel(ce: asyncio.CancelledError, *, from_parent_except: bool) -> None:
                    nonlocal parent_cancelling_seen, ext_cancel_count_seen, ext_cancel_batch_id
                    nonlocal ext_cancel, session_termination_reason, primary_error
                    cur = parent_task.cancelling() if parent_task is not None else 0
                    delta = 0
                    if cur > parent_cancelling_seen:
                        delta = cur - parent_cancelling_seen
                        parent_cancelling_seen = cur
                    elif from_parent_except and ext_cancel is None:
                        # Observed parent CancelledError fallback count (not counter-confirmed)
                        delta = 1
                    if delta > 0:
                        ext_cancel_count_seen += delta
                        ext_cancel_batch_id += 1  # Exactly ONE batch ID per newly observed batch
                    if ext_cancel is None:
                        ext_cancel = ce
                    # Confirmed external cancellation overrides any ordinary session_termination_reason.
                    # Sole exception: locked "early_protocol_termination" must never be overwritten.
                    if session_termination_reason != "early_protocol_termination":
                        session_termination_reason = "external_cancelled"
                    if completion_frozen:
                        primary_error = ext_cancel
                        if diagnostics_out is not None:
                            diagnostics_out["session_termination_reason"] = session_termination_reason
                            diagnostics_out["primary_error_summary"] = _sanitize_error_detail(primary_error)
                            diagnostics_out["ext_cancel_count_seen"] = ext_cancel_count_seen
                            diagnostics_out["ext_cancel_batch_id"] = ext_cancel_batch_id
                            diagnostics_out["cancel_requests_issued_by_role"] = dict(cancel_requests_issued_by_role)

                def _escalate_all_active_to_external_cancel() -> None:
                    assert sender_task is not None and receiver_task is not None
                    for child, role in ((sender_task, "sender"), (receiver_task, "receiver")):
                        if child.done():
                            disposition[child] = "already_done"
                            # Do NOT rewrite historical cancellation origin of an already-completed child
                        else:
                            disposition[child] = "cancel"
                            assigned_cancel_origin[child] = "external_cancelled"
                            _request_child_cancel(
                                child,
                                role,
                                "external_cancelled",
                                batch_id=ext_cancel_batch_id,
                            )

                def _determine_primary_error() -> BaseException | None:
                    if ext_cancel is not None:
                        return ext_cancel
                    if sender_body_error is not None:
                        return sender_body_error
                    if "sender" in results_errors:
                        return results_errors["sender"]
                    if "receiver" in results_errors:
                        return results_errors["receiver"]
                    return None

                def _finalize_completion_metadata() -> None:
                    nonlocal completion_frozen, primary_error, secondary_errors
                    nonlocal session_termination_reason, session_state
                    if completion_frozen:
                        return
                    SC = input_send_done.is_set()
                    SF = audio_stream_end_status == "completed"
                    TC = saw_valid_turn_complete
                    OC = SC and SF and TC
                    OU = SC and not OC
                    TI = (
                        not SC
                        or not SF
                        or receiver_end_reason in ("drain_timeout", "error", "cancelled")
                    )

                    unsent_chunks: int | None = None
                    unsent_bytes: int | None = None
                    if expected_input_chunks is not None:
                        unsent_chunks = max(0, expected_input_chunks - chunks_sent)
                    if expected_input_bytes is not None:
                        unsent_bytes = max(0, expected_input_bytes - input_bytes)

                    primary_error = _determine_primary_error()
                    secondary_errors = _build_secondary_errors(primary_error)

                    if session_termination_reason is None:
                        if SC and audio_stream_end_status == "failed":
                            session_termination_reason = "stream_finalization_failed"
                        elif ext_cancel is not None:
                            session_termination_reason = "external_cancelled"
                        else:
                            session_termination_reason = "normal_completed"

                    if receiver_end_reason == "trailing_silence" and not TC:
                        quality_warnings.append(
                            "receiver ended on trailing_silence without server turn_complete; "
                            "output completeness unknown"
                        )
                    if receiver_end_reason == "stream_ended" and not TC:
                        quality_warnings.append(
                            "receiver stream ended without server turn_complete; output completeness unknown"
                        )
                    if audio_stream_end_status == "failed":
                        quality_warnings.append(
                            "audio_stream_end failed; input stream not finalized and "
                            "final utterance flush may be incomplete"
                        )
                    if audio_stream_end_status == "cancelled":
                        origin_label = audio_stream_end_cancel_origin or "unknown"
                        quality_warnings.append(
                            f"audio_stream_end cancelled ({origin_label}); input stream not finalized"
                        )
                    if receiver_end_reason == "drain_timeout":
                        quality_warnings.append(
                            "receiver drain timed out; already-received audio preserved "
                            "but output completeness unknown"
                        )
                    if session_termination_reason == "early_protocol_termination":
                        n_chunks = unsent_chunks if unsent_chunks is not None else "unknown"
                        n_bytes = unsent_bytes if unsent_bytes is not None else "unknown"
                        quality_warnings.append(
                            f"early protocol termination before all input sent "
                            f"(unsent_chunks={n_chunks}, unsent_bytes={n_bytes})"
                        )

                    session_state = "failed" if primary_error is not None else "closed"
                    completion_frozen = True

                    if diagnostics_out is not None:
                        diagnostics_out["session_state"] = session_state
                        diagnostics_out["session_termination_reason"] = session_termination_reason
                        diagnostics_out["cleanup_stuck_child"] = cleanup_stuck_child
                        diagnostics_out["input_send_complete"] = SC
                        diagnostics_out["input_stream_finalized"] = SF
                        diagnostics_out["saw_valid_turn_complete"] = TC
                        diagnostics_out["translation_output_complete"] = OC
                        diagnostics_out["translation_output_unknown"] = OU
                        diagnostics_out["translation_incomplete"] = TI
                        diagnostics_out["unsent_input_chunks"] = unsent_chunks
                        diagnostics_out["unsent_input_bytes"] = unsent_bytes
                        diagnostics_out["sender_end_reason"] = sender_end_reason
                        diagnostics_out["receiver_end_reason"] = receiver_end_reason
                        diagnostics_out["audio_stream_end_status"] = audio_stream_end_status
                        diagnostics_out["audio_stream_end_cancel_origin"] = audio_stream_end_cancel_origin
                        diagnostics_out["audio_stream_end_error"] = audio_stream_end_error
                        diagnostics_out["aclose_cancelled"] = aclose_cancelled
                        diagnostics_out["ext_cancel_count_seen"] = ext_cancel_count_seen
                        diagnostics_out["ext_cancel_batch_id"] = ext_cancel_batch_id
                        diagnostics_out["cancel_requests_issued_by_role"] = dict(cancel_requests_issued_by_role)
                        diagnostics_out["sender_body_error_summary"] = (
                            _sanitize_error_detail(sender_body_error) if sender_body_error is not None else None
                        )
                        diagnostics_out["primary_error_summary"] = (
                            _sanitize_error_detail(primary_error) if primary_error is not None else None
                        )
                        diagnostics_out["secondary_errors"] = list(secondary_errors)
                        diagnostics_out["quality_warnings"] = list(quality_warnings)

                def _run_cleanup_validation_and_wait_sync_check() -> None:
                    assert sender_task is not None and receiver_task is not None
                    for t, role in ((sender_task, "sender"), (receiver_task, "receiver")):
                        if t.done():
                            disposition[t] = "already_done"
                            continue
                        if t not in disposition:
                            raise RuntimeError(f"V7.3 invariant violation: missing disposition for {role} task")
                        if disposition[t] not in _VALID_ACTIVE_DISPOSITIONS:
                            raise RuntimeError(
                                f"V7.3 invariant violation: invalid active disposition "
                                f"{disposition[t]!r} for {role} task"
                            )
                        if disposition[t] == "cancel":
                            origin = assigned_cancel_origin.get(t)
                            if origin not in _VALID_CANCEL_ORIGINS:
                                raise RuntimeError(
                                    f"V7.3 invariant violation: missing or invalid origin "
                                    f"{origin!r} for active cancel {role} task"
                                )
                        elif disposition[t] == "await_naturally":
                            if ext_cancel is not None or t in assigned_cancel_origin:
                                raise RuntimeError(
                                    f"V7.3 invariant violation: pending cancellation on "
                                    f"await_naturally {role} task"
                                )

                session_state = "connected"
                if diagnostics_out is not None:
                    diagnostics_out["session_state"] = session_state
                sender_task = asyncio.create_task(sender())
                receiver_task = asyncio.create_task(receiver())
                loop = asyncio.get_event_loop()

                # Section 9: FIRST_COMPLETED coordination (single owner).
                try:
                    done, pending = await asyncio.wait(
                        {sender_task, receiver_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                except asyncio.CancelledError as ce:
                    _record_parent_cancel(ce, from_parent_except=True)
                    for t, role in ((sender_task, "sender"), (receiver_task, "receiver")):
                        if t.done():
                            disposition[t] = "already_done"
                            _collect_task_result(t, role)
                    _escalate_all_active_to_external_cancel()
                else:
                    for t in done:
                        _collect_task_result(t, "sender" if t is sender_task else "receiver")

                    s_done = sender_task in done
                    r_done = receiver_task in done
                    s_err = sender_body_error if sender_body_error is not None else results_errors.get("sender")
                    r_err = results_errors.get("receiver")
                    s_cancelled = s_done and sender_task.cancelled() and sender_body_error is None
                    r_cancelled = r_done and receiver_task.cancelled()

                    if s_done and r_done:
                        disposition[sender_task] = "already_done"
                        disposition[receiver_task] = "already_done"
                        if s_err is not None and r_err is not None:
                            session_termination_reason = "both_error_sender_primary"
                        elif s_err is not None:
                            session_termination_reason = "sender_error"
                        elif r_err is not None:
                            session_termination_reason = "receiver_error"
                        elif s_cancelled or r_cancelled:
                            if ext_cancel is None:
                                session_termination_reason = "cancelled"
                    elif s_done and not r_done:
                        disposition[sender_task] = "already_done"
                        if s_err is not None:
                            disposition[receiver_task] = "cancel"
                            assigned_cancel_origin[receiver_task] = "peer_error"
                            session_termination_reason = "sender_error"
                        elif s_cancelled:
                            disposition[receiver_task] = "cancel"
                            assigned_cancel_origin[receiver_task] = "peer_cancelled"
                            if ext_cancel is None:
                                session_termination_reason = "cancelled"
                        else:
                            # S ok, R pending -> Section 12 bounded receiver drain (asyncio.wait).
                            disposition[receiver_task] = "await_naturally"
                            session_state = "draining"
                            if diagnostics_out is not None:
                                diagnostics_out["session_state"] = session_state
                            input_seconds = input_bytes / 32000.0
                            drain_timeout = max(30.0, input_seconds * 2.0 + 15.0)
                            _debug(
                                f"orchestrator: sender done ({input_seconds:.2f}s of input sent), "
                                f"draining receiver up to {drain_timeout:.1f}s via asyncio.wait"
                            )
                            try:
                                drain_done, drain_pending = await asyncio.wait(
                                    {receiver_task}, timeout=drain_timeout
                                )
                            except asyncio.CancelledError as ce:
                                _record_parent_cancel(ce, from_parent_except=True)
                                _escalate_all_active_to_external_cancel()
                            else:
                                if receiver_task in drain_pending:
                                    session_termination_reason = "drain_timeout"
                                    receiver_end_reason = "drain_timeout"
                                    disposition[receiver_task] = "cancel"
                                    assigned_cancel_origin[receiver_task] = "drain_timeout"
                                    if diagnostics_out is not None:
                                        diagnostics_out["receiver_end_reason"] = "drain_timeout"
                                        diagnostics_out["receiver_finished_ms"] = _rel_ms()
                                        diag_timeouts.append(
                                            {
                                                "kind": "drain_timeout",
                                                "at_ms": _rel_ms(),
                                                "timeout_seconds": round(drain_timeout, 2),
                                            }
                                        )
                                    _request_child_cancel(receiver_task, "receiver", "drain_timeout")
                                else:
                                    disposition[receiver_task] = "already_done"
                                    _collect_task_result(receiver_task, "receiver")
                                    if "receiver" in results_errors:
                                        session_termination_reason = "receiver_error"
                                    elif receiver_task.cancelled() and ext_cancel is None:
                                        session_termination_reason = "cancelled"
                    elif r_done and not s_done:
                        disposition[receiver_task] = "already_done"
                        if r_err is not None:
                            disposition[sender_task] = "cancel"
                            assigned_cancel_origin[sender_task] = "peer_error"
                            session_termination_reason = "receiver_error"
                        elif r_cancelled:
                            disposition[sender_task] = "cancel"
                            assigned_cancel_origin[sender_task] = "peer_cancelled"
                            if ext_cancel is None:
                                session_termination_reason = "cancelled"
                        elif not input_send_done.is_set():
                            # Case A: early protocol termination before all input sent.
                            receiver_protocol_terminated = True
                            session_termination_reason = "early_protocol_termination"
                            disposition[sender_task] = "cancel"
                            assigned_cancel_origin[sender_task] = "receiver_protocol_terminated"
                        else:
                            # Case B: input already complete, EOS in flight -> wait naturally.
                            disposition[sender_task] = "await_naturally"

                # Section 8: validate dispositions/origins, execute cancellations, and await children.
                session_state = "closing"
                if diagnostics_out is not None:
                    diagnostics_out["session_state"] = session_state
                _run_cleanup_validation_and_wait_sync_check()

                if ext_cancel is not None:
                    _escalate_all_active_to_external_cancel()
                else:
                    for t, role in ((sender_task, "sender"), (receiver_task, "receiver")):
                        if not t.done() and disposition[t] == "cancel":
                            _request_child_cancel(t, role, assigned_cancel_origin[t])

                for t, role in ((sender_task, "sender"), (receiver_task, "receiver")):
                    cleanup_wait_started = loop.time()
                    while not t.done():
                        try:
                            _, pending_wait = await asyncio.wait({t}, timeout=CLEANUP_WARN_TIMEOUT_S)
                            if t in pending_wait and not cleanup_stuck_child:
                                cleanup_stuck_child = True
                                logger.warning(
                                    "V7.3 cleanup waiting >%.1fs for %s task "
                                    "(disposition=%s, origin=%s); keeping WS open for safety",
                                    loop.time() - cleanup_wait_started,
                                    role,
                                    disposition[t],
                                    cancel_origin_by_task.get(t, "unknown"),
                                )
                        except asyncio.CancelledError as ce:
                            _record_parent_cancel(ce, from_parent_except=False)
                            _escalate_all_active_to_external_cancel()
                    _collect_task_result(t, role)
                    if diagnostics_out is not None:
                        key = "sender_task_completed_ms" if role == "sender" else "receiver_task_completed_ms"
                        if diagnostics_out[key] is None:
                            diagnostics_out[key] = _rel_ms()

                # Reconcile late errors discovered while awaiting children (e.g., Case B EOS failure
                # or Scenario 11c where EOS fails before cancel applies).
                if ext_cancel is None and session_termination_reason is None:
                    if sender_body_error is not None or "sender" in results_errors:
                        if "receiver" in results_errors:
                            session_termination_reason = "both_error_sender_primary"
                        else:
                            session_termination_reason = "sender_error"
                    elif "receiver" in results_errors:
                        session_termination_reason = "receiver_error"
                    elif (
                        (sender_task.cancelled() and sender_body_error is None)
                        or receiver_task.cancelled()
                    ):
                        session_termination_reason = "cancelled"

                # Section 14: freeze completion metadata once after both children are done.
                _finalize_completion_metadata()
                send_error = primary_error

            if diagnostics_out is not None:
                diagnostics_out["session_closed_ms"] = _rel_ms()

            if ext_cancel is not None:
                raise ext_cancel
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

        except asyncio.CancelledError as ce:
            if completion_frozen:
                # Scenario 17b: external cancel inside WS __aexit__ after metadata freeze.
                _record_parent_cancel(ce, from_parent_except=True)
            raise
        except Exception as e:
            raise _classify_gemini_error(e) from e
        finally:
            # Parent fallback guarantee for a never-started sender coroutine (Section 6).
            if sender_task is not None and sender_task.done() and not sender_task_done.is_set():
                if sender_end_reason is None:
                    sender_end_reason = "never_started"
                    if diagnostics_out is not None:
                        diagnostics_out["sender_end_reason"] = "never_started"
                if not audio_stream_end_done.is_set():
                    audio_stream_end_status = "not_attempted"
                    audio_stream_end_cancel_origin = cancel_origin_by_task.get(sender_task, "unknown")
                    if diagnostics_out is not None:
                        diagnostics_out["audio_stream_end_status"] = "not_attempted"
                        diagnostics_out["audio_stream_end_cancel_origin"] = audio_stream_end_cancel_origin
                    audio_stream_end_done.set()
                sender_task_done.set()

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
                accepts_expected_bytes = "expected_input_bytes" in ts_sig.parameters or any(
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
                    if accepts_expected_bytes:
                        call_kwargs["expected_input_bytes"] = len(stream_pcm)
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
                    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
                    run_id = f"{stamp}_{os.getpid()}_{uuid.uuid4().hex[:8]}"
                    diag_payload = json.dumps(safe_diag, indent=2, ensure_ascii=False)
                    for attempt in range(2):
                        suffix = run_id if attempt == 0 else f"{stamp}_{os.getpid()}_{uuid.uuid4().hex[:8]}"
                        diag_path = ckpt_dir / f"live-chunk-{idx:03d}.{suffix}.diagnostics.json"
                        try:
                            with open(diag_path, "x", encoding="utf-8") as df:
                                df.write(diag_payload)
                            break
                        except FileExistsError:
                            continue
                        except OSError as exc:
                            logger.debug("Failed to write chunk diagnostics %s: %s", diag_path, exc)
                            break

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
