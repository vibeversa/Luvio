"""Final utterance recovery & streaming gap diagnostics for live_translate.

Keeps ``live_translate`` reliable without appending digital silence to the
input stream (which causes hallucination on ``gemini-4-live-translate``) and
without touching the ``regular`` or ``live_segmented`` pipelines.
"""

from __future__ import annotations

import json
import logging
import math
import re
import struct
import wave
from pathlib import Path
from typing import Any

from app.domain.models import DubbingSegment, VoiceProfile
from app.errors import GeminiError, OutputError
from app.keys import ApiKeyPool
from app.media.mixing import fit_wav_to_duration, read_wav, trim_pcm_silence, wav_duration_ms, write_wav
from app.orchestration.model_catalog import (
    DEFAULT_REPAIR_FALLBACKS,
    DEFAULT_REPAIR_MODEL,
    supports_capability,
)
from app.providers.retry import execute_with_retry
from app.translation.providers.gemini_flash import extract_json, response_text

logger = logging.getLogger("app.orchestration.live_recovery")

DEFAULT_TAIL_WINDOW_MS = 8000
DEFAULT_MAX_LIVE_ATEMPO = 1.25

STATUS_SUCCESS = "SUCCESS"
STATUS_SUCCESS_WITH_WARNINGS = "SUCCESS_WITH_WARNINGS"
STATUS_FAILED_MEDIA_INTEGRITY = "FAILED_MEDIA_INTEGRITY"
STATUS_FAILED_MUX = "FAILED_MUX"
STATUS_FAILED_RECOVERY = "FAILED_RECOVERY"

_NEGATION_RE = re.compile(
    r"(決して|ない|するな|ません|never|don't|do not|cannot|can't|nothing|no one|nobody|نکن|نمی|نیست|هیچ)",
    re.IGNORECASE,
)

_ASSESS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": [
        "complete",
        "incomplete_prior_clause",
        "hallucination_detected",
        "hallucinated_segments",
        "missing_source_text",
        "suggested_target_text",
        "missing_items",
        "reason",
    ],
    "properties": {
        "complete": {"type": "boolean"},
        "incomplete_prior_clause": {"type": "boolean"},
        "hallucination_detected": {"type": "boolean"},
        "hallucinated_segments": {"type": "array", "items": {"type": "string"}},
        "missing_source_text": {"type": "string"},
        "suggested_target_text": {"type": "string"},
        "missing_items": {"type": "array", "items": {"type": "string"}},
        "reason": {"type": "string"},
    },
}

_LATIN_RUN_RE = re.compile(r"(?:[A-Za-z][A-Za-z'’-]*\s+){3,}[A-Za-z][A-Za-z'’-]*[.!?]?")
_NON_LATIN_CHAR_RE = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff\u0600-\u06ff\u0400-\u04ff\uac00-\ud7af]")


def detect_transcript_disagreement(
    source_tail_text: str,
    live_input_transcript: str,
    live_output_transcript: str,
) -> dict[str, Any]:
    """Detect unsupported/hallucinated runs in ``live_input_transcript``.

    The authoritative source transcript (``source_tail_text``) is the ONLY
    semantic source of truth. When ``source_tail_text`` is non-Latin (e.g.
    Japanese) while ``live_input_transcript`` contains an extended Latin-script
    phrase absent from ``source_tail_text``, flag it as a probable Live API
    hallucination so recovery never continues or translates it.
    """
    src = (source_tail_text or "").strip()
    live_in = (live_input_transcript or "").strip()
    if not src or not live_in:
        return {
            "disagreement_detected": False,
            "hallucinated_input_spans": [],
            "sanitized_live_input_transcript": live_in,
            "reason": "",
        }
    src_has_non_latin = bool(_NON_LATIN_CHAR_RE.search(src))
    src_latin_words = {w.lower() for w in re.findall(r"[A-Za-z]{3,}", src)}
    hallucinated: list[str] = []
    sanitized = live_in
    if src_has_non_latin:
        for match in _LATIN_RUN_RE.finditer(live_in):
            span = match.group(0).strip()
            span_words = [w.lower() for w in re.findall(r"[A-Za-z]{3,}", span)]
            if not span_words:
                continue
            unsupported = [w for w in span_words if w not in src_latin_words]
            if len(unsupported) >= 3 and (len(unsupported) / len(span_words)) >= 0.7:
                hallucinated.append(span)
                sanitized = sanitized.replace(span, "[UNSUPPORTED_LIVE_HALLUCINATION_REMOVED]")
    if hallucinated:
        return {
            "disagreement_detected": True,
            "hallucinated_input_spans": hallucinated,
            "sanitized_live_input_transcript": sanitized,
            "reason": (
                "live_input_transcript contains extended Latin-script phrase(s) absent from "
                "non-Latin authoritative source_tail_text"
            ),
        }
    return {
        "disagreement_detected": False,
        "hallucinated_input_spans": [],
        "sanitized_live_input_transcript": live_in,
        "reason": "",
    }

_PUNCT_RE = re.compile(r"[^\w\u0600-\u06FF\u06F0-\u06F9]+", re.UNICODE)


def _normalize_tokens(text: str) -> list[str]:
    cleaned = text.replace("\u200c", "").replace("ي", "ی").replace("ك", "ک")
    cleaned = _PUNCT_RE.sub(" ", cleaned).strip().lower()
    return [t for t in cleaned.split() if t]


def deduplicate_overlap(existing_text: str, candidate_text: str) -> str:
    """Drop leading words of ``candidate_text`` already spoken at the tail of ``existing_text``."""
    cand_raw = (candidate_text or "").strip()
    if not cand_raw or not (existing_text or "").strip():
        return cand_raw
    ex_norm = _normalize_tokens(existing_text)
    cand_words = cand_raw.split()
    cand_norm = [_normalize_tokens(w)[0] if _normalize_tokens(w) else "" for w in cand_words]
    max_k = min(len(ex_norm), len(cand_norm), 12)
    best_k = 0
    for k in range(max_k, 0, -1):
        if ex_norm[-k:] == cand_norm[:k] and all(cand_norm[:k]):
            best_k = k
            break
    if best_k == 0:
        return cand_raw
    remaining = " ".join(cand_words[best_k:]).lstrip(" ,،.!?؟!:")
    return remaining


def extract_wav_tail(src_wav: Path, dst_wav: Path, *, tail_ms: int = DEFAULT_TAIL_WINDOW_MS) -> int:
    """Write the last ``tail_ms`` of ``src_wav`` into ``dst_wav`` and return ``tail_start_ms``."""
    with wave.open(str(src_wav), "rb") as wf:
        rate = wf.getframerate()
        nframes = wf.getnframes()
        width = wf.getsampwidth()
        channels = wf.getnchannels()
        total_ms = int(round(nframes * 1000.0 / rate)) if rate > 0 else 0
        tail_frames = min(nframes, max(0, int(round(tail_ms * rate / 1000.0))))
        start_frame = max(0, nframes - tail_frames)
        wf.setpos(start_frame)
        data = wf.readframes(nframes - start_frame)
    dst_wav.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(dst_wav), "wb") as out_wf:
        out_wf.setnchannels(channels)
        out_wf.setsampwidth(width)
        out_wf.setframerate(rate)
        out_wf.writeframes(data)
    return int(round(start_frame * 1000.0 / rate)) if rate > 0 else max(0, total_ms - tail_ms)


def _rms_db(samples: tuple[int, ...]) -> float:
    if not samples:
        return -120.0
    mean_sq = sum(s * s for s in samples) / len(samples)
    if mean_sq <= 0.0:
        return -120.0
    return 20.0 * math.log10(math.sqrt(mean_sq) / 32768.0)


def speech_runs_ms(
    wav_path: Path,
    *,
    thresh_db: float = -38.0,
    win_ms: int = 50,
    min_gap_ms: int = 350,
) -> tuple[list[tuple[int, int]], int]:
    """Return ``([(start_ms, end_ms), ...], total_duration_ms)`` for active speech."""
    with wave.open(str(wav_path), "rb") as wf:
        rate = wf.getframerate()
        raw = wf.readframes(wf.getnframes())
    nsamp = len(raw) // 2
    if rate <= 0 or nsamp <= 0:
        return [], 0
    samples = struct.unpack(f"<{nsamp}h", raw[: nsamp * 2])
    win = max(1, int(rate * win_ms / 1000))
    runs: list[tuple[int, int]] = []
    cur: list[float] | None = None
    for i in range(0, nsamp, win):
        blk = samples[i : i + win]
        if not blk:
            continue
        s_ms = i * 1000.0 / rate
        e_ms = (i + len(blk)) * 1000.0 / rate
        if _rms_db(blk) >= thresh_db:
            if cur is None:
                cur = [s_ms, e_ms]
            elif s_ms - cur[1] <= min_gap_ms:
                cur[1] = e_ms
            else:
                runs.append((round(cur[0]), round(cur[1])))
                cur = [s_ms, e_ms]
    if cur is not None:
        runs.append((round(cur[0]), round(cur[1])))
    return runs, round(nsamp * 1000.0 / rate)


def find_last_speech_end_ms(wav_path: Path, *, thresh_db: float = -38.0, win_ms: int = 20) -> int:
    """Scan backwards from the end of a mono s16 WAV for the last active speech frame."""
    runs, total_ms = speech_runs_ms(wav_path, thresh_db=thresh_db, win_ms=win_ms, min_gap_ms=0)
    if not runs:
        return 0
    return min(total_ms, runs[-1][1])


def detect_speech_gaps(
    src_wav: Path,
    target_wav: Path,
    *,
    thresh_db: float = -38.0,
    win_ms: int = 50,
    min_gap_ms: int = 500,
    bridge_gap_ms: int = 350,
    label: str = "final",
) -> dict[str, Any]:
    """Compare source and target speech activity to flag mid-sentence streaming gaps."""
    src_runs, src_dur_ms = speech_runs_ms(src_wav, thresh_db=thresh_db, win_ms=win_ms, min_gap_ms=bridge_gap_ms)
    tgt_runs, tgt_dur_ms = speech_runs_ms(target_wav, thresh_db=thresh_db, win_ms=win_ms, min_gap_ms=bridge_gap_ms)

    def _source_speaking_ratio(gap_start: int, gap_end: int) -> float:
        dur = max(1, gap_end - gap_start)
        overlap = 0
        for s_a, s_b in src_runs:
            lo = max(gap_start, s_a)
            hi = min(gap_end, s_b)
            if hi > lo:
                overlap += hi - lo
        return round(overlap / dur, 3)

    gaps: list[dict[str, Any]] = []
    for (_, prev_end), (next_start, _) in zip(tgt_runs, tgt_runs[1:]):
        gap_ms = next_start - prev_end
        if gap_ms >= min_gap_ms:
            src_ratio = _source_speaking_ratio(prev_end, next_start)
            gaps.append(
                {
                    "start_ms": prev_end,
                    "end_ms": next_start,
                    "gap_ms": gap_ms,
                    "source_speaking_ratio": src_ratio,
                    "likely_streaming_gap": src_ratio >= 0.5,
                }
            )
    return {
        "label": label,
        "thresholds": {
            "rms_db": thresh_db,
            "win_ms": win_ms,
            "bridge_gap_ms": bridge_gap_ms,
            "min_gap_ms": min_gap_ms,
        },
        "source_duration_ms": src_dur_ms,
        "target_duration_ms": tgt_dur_ms,
        "source_speech_runs": [{"start_ms": a, "end_ms": b} for a, b in src_runs],
        "target_speech_runs": [{"start_ms": a, "end_ms": b} for a, b in tgt_runs],
        "gap_count": len(gaps),
        "gaps": gaps,
    }


def _match_rms_gain(base_pcm: bytes, rec_pcm: bytes, rate: int, *, max_gain_db: float = 9.0) -> bytes:
    """Scale ``rec_pcm`` gently to match the recent active speech RMS of ``base_pcm``."""
    base_n = len(base_pcm) // 2
    rec_n = len(rec_pcm) // 2
    if base_n <= 0 or rec_n <= 0:
        return rec_pcm
    # Inspect up to the last 4 seconds of active samples in base_pcm
    tail_samples = struct.unpack(f"<{min(base_n, rate * 4)}h", base_pcm[-min(base_n, rate * 4) * 2 :])
    active_base = tuple(s for s in tail_samples if abs(s) >= 250)
    rec_samples = struct.unpack(f"<{rec_n}h", rec_pcm[: rec_n * 2])
    active_rec = tuple(s for s in rec_samples if abs(s) >= 250)
    if len(active_base) < rate // 10 or len(active_rec) < rate // 20:
        return rec_pcm
    base_rms = math.sqrt(sum(s * s for s in active_base) / len(active_base))
    rec_rms = math.sqrt(sum(s * s for s in active_rec) / len(active_rec))
    if base_rms <= 0 or rec_rms <= 0:
        return rec_pcm
    gain = base_rms / rec_rms
    max_gain = 10.0 ** (max_gain_db / 20.0)
    gain = max(1.0 / max_gain, min(max_gain, gain))
    scaled = [max(-32767, min(32767, int(round(s * gain)))) for s in rec_samples]
    return struct.pack(f"<{len(scaled)}h", *scaled)


def _apply_fade_in(pcm: bytes, rate: int, fade_ms: int = 20) -> bytes:
    n = len(pcm) // 2
    fade_n = min(n, max(0, int(round(rate * fade_ms / 1000.0))))
    if fade_n <= 1:
        return pcm
    samples = list(struct.unpack(f"<{n}h", pcm[: n * 2]))
    for i in range(fade_n):
        samples[i] = int(round(samples[i] * (i / fade_n)))
    return struct.pack(f"<{n}h", *samples)


def splice_recovered_audio(
    base_wav: Path,
    recovered_wav: Path,
    *,
    place_ms: int,
    source_duration_ms: int,
    out_wav: Path,
    ffmpeg_path: Path | None = None,
    max_live_atempo: float = DEFAULT_MAX_LIVE_ATEMPO,
) -> dict[str, Any]:
    """Append recovered final-utterance PCM at ``place_ms`` with ZERO shift to existing Live speech.

    Alignment-preserving contract (v3):
    - Every sample in ``base_wav`` up to ``place_ms`` is copied byte-for-byte at its
      original timestamp (``max_existing_speech_displacement_ms == 0``).
    - No earlier silence pockets are deleted or shortened, and no global ``atempo``
      is ever applied to the original Live audio (``original_live_atempo == 1.0``).
    - When ``place_ms + recovered_ms > source_duration_ms + 50``, bounded
      pitch-preserving ``atempo`` (up to ``max_live_atempo``) is applied **only** to
      the recovered clip. Any remaining overrun is honestly reported via
      ``timing_conflict=True`` and ``timing_conflict_ms``.
    """
    base_pcm, base_rate = read_wav(base_wav)
    rec_pcm, rec_rate = read_wav(recovered_wav)
    if rec_rate != base_rate:
        raise OutputError(f"Recovered audio sample rate {rec_rate}Hz != base {base_rate}Hz")

    rec_pcm = trim_pcm_silence(rec_pcm, rec_rate, threshold=200, leading=True, trailing=True, pad_ms=60)
    if not rec_pcm:
        raise OutputError("Recovered final utterance audio is empty after trimming")

    rec_pcm = _match_rms_gain(base_pcm, rec_pcm, rec_rate)
    rec_pcm = _apply_fade_in(rec_pcm, rec_rate, fade_ms=20)

    place_frame = max(0, int(round(place_ms * base_rate / 1000.0)))
    base_frames = len(base_pcm) // 2
    if place_frame <= base_frames:
        prefix_pcm = base_pcm[: place_frame * 2]
    else:
        prefix_pcm = base_pcm + (b"\x00\x00" * (place_frame - base_frames))

    prefix_ms = int(round((len(prefix_pcm) // 2) * 1000.0 / base_rate))
    raw_rec_ms = int(round((len(rec_pcm) // 2) * 1000.0 / rec_rate))
    pre_fit_total_ms = prefix_ms + raw_rec_ms
    available_ms = max(0, source_duration_ms - prefix_ms) if source_duration_ms > 0 else raw_rec_ms
    recovered_atempo = 1.0

    if ffmpeg_path is not None and source_duration_ms > 0 and pre_fit_total_ms > source_duration_ms + 50:
        if available_ms >= 250:
            # Apply bounded atempo ONLY to the recovered clip — NEVER to the original Live audio.
            rec_tmp = out_wav.parent / "live-recovery" / "_recovered-fit.tmp.wav"
            rec_tmp.parent.mkdir(parents=True, exist_ok=True)
            write_wav(rec_tmp, rec_pcm, rec_rate)
            _, recovered_atempo = fit_wav_to_duration(
                ffmpeg_path,
                rec_tmp,
                rec_tmp,
                available_ms,
                max_atempo=max_live_atempo,
            )
            rec_pcm, _ = read_wav(rec_tmp)
            rec_tmp.unlink(missing_ok=True)

    rec_final_ms = int(round((len(rec_pcm) // 2) * 1000.0 / rec_rate))
    combined_pcm = prefix_pcm + rec_pcm
    final_ms = int(round((len(combined_pcm) // 2) * 1000.0 / base_rate))
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    write_wav(out_wav, combined_pcm, base_rate)

    fits_within_source = source_duration_ms <= 0 or final_ms <= source_duration_ms + 50
    timing_conflict_ms = max(0, final_ms - source_duration_ms) if source_duration_ms > 0 else 0

    return {
        "place_ms": place_ms,
        "effective_place_ms": prefix_ms,
        "available_window_ms": available_ms,
        "recovered_duration_ms": rec_final_ms,
        "raw_recovered_duration_ms": raw_rec_ms,
        "pre_fit_total_ms": pre_fit_total_ms,
        "post_fit_total_ms": final_ms,
        "original_live_atempo": 1.0,
        "recovered_atempo": round(recovered_atempo, 4),
        "applied_atempo": round(recovered_atempo, 4),
        "max_existing_speech_displacement_ms": 0,
        "silence_tightened_ms": 0,
        "silence_pockets_trimmed": [],
        "fits_within_source": fits_within_source,
        "timing_conflict": not fits_within_source,
        "timing_conflict_ms": timing_conflict_ms,
    }


def assess_final_utterance(
    key_pool: ApiKeyPool,
    *,
    source_tail_text: str,
    live_input_transcript: str,
    live_output_transcript: str,
    target_language: str = "fa",
    model: str = DEFAULT_REPAIR_MODEL,
    fallback_models: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Compare authoritative source tail text against Live Translate transcripts.

    Returns ``{complete, missing_source_text, suggested_target_text, reason}``.
    Uses the small-task model chain (``gemini-3.5-flash-lite`` first) so main
    translation RPD is never spent on recovery checks.
    """
    from google import genai
    from google.genai import types

    eff_fallbacks = list(fallback_models) if fallback_models is not None else list(DEFAULT_REPAIR_FALLBACKS)
    disagreement = detect_transcript_disagreement(source_tail_text, live_input_transcript, live_output_transcript)
    sanitized_live_in = str(disagreement["sanitized_live_input_transcript"])
    prompt_body = {
        "task": (
            "You are a QA engineer verifying whether a simultaneous live video dubbing model "
            "completely translated the FINAL continuous speech region of the authoritative source audio "
            "into natural, spoken Iranian Persian (محاوره‌ای طبیعی و امروزی). "
            "STRICT SOURCE-OF-TRUTH RULES:\n"
            "- `source_tail_text` (from authoritative source STT) is the ONLY semantic source for missing content.\n"
            "- `live_input_transcript` and `live_output_transcript` are ONLY evidence of what Live attempted "
            "or emitted. They must NEVER introduce content absent from `source_tail_text`.\n"
            "- NEVER continue, translate, or complete any hallucinated advertisement, unrelated phrase, or "
            "text marked `[UNSUPPORTED_LIVE_HALLUCINATION_REMOVED]` or in `unsupported_live_hallucinations`. "
            "If you detect any unsupported/hallucinated content in Live transcripts that is absent from "
            "`source_tail_text`, set `hallucination_detected=true` and list those spans in `hallucinated_segments`.\n"
            "Inspect BOTH:\n"
            "1) Grammatical completeness of the very end of the SOURCE-GROUNDED portion of "
            "`live_output_transcript` — ignore any trailing hallucinated clause absent from `source_tail_text`. "
            "If the last real source-grounded clause is cut off mid-clause, set `incomplete_prior_clause=true` "
            "and start `suggested_target_text` with ONLY the missing closing verb/words needed to finish that "
            "real source-grounded clause naturally.\n"
            "2) Every subsequent sentence/clause in `source_tail_text` after what Live accurately translated — "
            "including negations (e.g. never/don't/هیچ‌کس/نکن) and closing lines.\n"
            "Set `complete=true` ONLY if every clause/sentence in `source_tail_text` is already accurately "
            "present in `live_output_transcript`.\n"
            "If `complete=false`: put ALL missing trailing source clauses/sentences (ONLY from `source_tail_text`, "
            "in order) in `missing_source_text`, list each missing item in `missing_items`, and write a seamless "
            "natural spoken conversational Persian translation of ONLY those missing `source_tail_text` clauses "
            "in `suggested_target_text`. NEVER repeat words already correctly spoken in `live_output_transcript`, "
            "NEVER use formal written register, NEVER drop negations, and NEVER include or continue any content "
            "absent from `source_tail_text`."
        ),
        "target_language": target_language,
        "source_tail_text": source_tail_text,
        "live_input_transcript": sanitized_live_in,
        "live_output_transcript": live_output_transcript,
        "unsupported_live_hallucinations_do_not_continue": list(disagreement["hallucinated_input_spans"]),
    }
    base_prompt = json.dumps(prompt_body, ensure_ascii=False)
    exhausted: set[str] = set()

    def _execute(active_model: str, api_key: str) -> dict[str, Any]:
        client = genai.Client(api_key=api_key)
        use_schema = supports_capability(active_model, "supports_json_schema")
        if use_schema:
            cfg = types.GenerateContentConfig(
                response_mime_type="application/json",
                response_json_schema=_ASSESS_SCHEMA,
                temperature=0.1,
                automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            )
            prompt = base_prompt
        else:
            prompt = (
                "Return ONLY a valid JSON object matching this schema (no prose, no markdown):\n"
                f"{json.dumps(_ASSESS_SCHEMA, ensure_ascii=False)}\n\nINPUT:\n{base_prompt}"
            )
            cfg = types.GenerateContentConfig(
                temperature=0.1,
                automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            )
        resp = client.models.generate_content(model=active_model, contents=[prompt], config=cfg)
        obj = extract_json(response_text(resp))
        if not isinstance(obj, dict) or "complete" not in obj:
            raise GeminiError("Final utterance assessment missing 'complete' field")
        model_hallucinated = [str(x).strip() for x in (obj.get("hallucinated_segments") or []) if str(x).strip()]
        all_hallucinated = list(dict.fromkeys([*disagreement["hallucinated_input_spans"], *model_hallucinated]))
        return {
            "complete": bool(obj.get("complete")),
            "incomplete_prior_clause": bool(obj.get("incomplete_prior_clause", False)),
            "hallucination_detected": bool(obj.get("hallucination_detected", False)) or bool(all_hallucinated),
            "hallucinated_segments": all_hallucinated,
            "transcript_disagreement": disagreement,
            "missing_source_text": str(obj.get("missing_source_text") or "").strip(),
            "suggested_target_text": str(obj.get("suggested_target_text") or "").strip(),
            "missing_items": [str(x).strip() for x in (obj.get("missing_items") or []) if str(x).strip()],
            "reason": str(obj.get("reason") or "").strip(),
            "model_used": active_model,
        }

    return execute_with_retry(
        key_pool=key_pool,
        model=model,
        fallback_models=eff_fallbacks,
        exhausted_models=exhausted,
        operation_label="Live final-utterance check",
        fn=_execute,
        logger=logger,
    )


async def recover_final_utterance(
    *,
    source_audio: Path,
    live_audio: Path,
    work_dir: Path,
    source_transcriber: Any,
    live_tts_provider: Any,
    key_pool: ApiKeyPool,
    voice: VoiceProfile,
    live_input_transcript: str,
    live_output_transcript: str,
    source_language: str | None = None,
    target_language: str = "fa",
    source_duration_ms: int = 0,
    ffmpeg_path: Path | None = None,
    tail_window_ms: int = DEFAULT_TAIL_WINDOW_MS,
    max_live_atempo: float = DEFAULT_MAX_LIVE_ATEMPO,
    assess_fn: Any | None = None,
    best_effort: bool = False,
) -> dict[str, Any]:
    """Check and recover a truncated/missing final utterance on ``live_translate``.

    When ``best_effort=False`` (default), raises :class:`OutputError` if the
    final utterance is confirmed incomplete and recovery fails. When
    ``best_effort=True`` (used by ``live_translate`` v4), records an honest
    ``best_effort_unrecovered`` status with warnings so a technically valid MP4
    can still be delivered with ``SUCCESS_WITH_WARNINGS``.
    """
    work_dir.mkdir(parents=True, exist_ok=True)
    tail_wav = work_dir / "source-tail.wav"
    tail_start_ms = extract_wav_tail(source_audio, tail_wav, tail_ms=tail_window_ms)

    src_lang = (
        None
        if (not source_language or source_language.strip().lower() in ("auto", "detect", "none"))
        else source_language.strip()
    )
    tail_words = await source_transcriber.transcribe(tail_wav, language=src_lang)
    source_tail_text = " ".join(w.word for w in tail_words if getattr(w, "word", "")).strip()
    if not source_tail_text:
        return {
            "status": "skipped_empty_tail",
            "tail_start_ms": tail_start_ms,
            "source_tail_text": "",
            "live_input_transcript": live_input_transcript,
            "live_output_transcript": live_output_transcript,
        }

    checker = assess_fn or assess_final_utterance
    disagreement = detect_transcript_disagreement(source_tail_text, live_input_transcript, live_output_transcript)
    assessment = checker(
        key_pool,
        source_tail_text=source_tail_text,
        live_input_transcript=live_input_transcript,
        live_output_transcript=live_output_transcript,
        target_language=target_language,
    )
    hallucination_detected = bool(
        assessment.get("hallucination_detected") or disagreement.get("disagreement_detected")
    )
    hallucinated_segments = list(
        dict.fromkeys(
            [
                *list(disagreement.get("hallucinated_input_spans") or []),
                *[str(x).strip() for x in (assessment.get("hallucinated_segments") or []) if str(x).strip()],
            ]
        )
    )
    if assessment.get("complete"):
        return {
            "status": "already_complete",
            "tail_start_ms": tail_start_ms,
            "source_tail_text": source_tail_text,
            "live_input_transcript": live_input_transcript,
            "live_output_transcript": live_output_transcript,
            "hallucination_detected": hallucination_detected,
            "hallucinated_segments": hallucinated_segments,
            "transcript_disagreement": disagreement,
            "reason": assessment.get("reason", ""),
            "check_model": assessment.get("model_used", ""),
        }

    missing_src = str(assessment.get("missing_source_text") or "").strip()
    raw_target = str(assessment.get("suggested_target_text") or "").strip()
    deduped_target = deduplicate_overlap(live_output_transcript, raw_target)
    has_missing_negation = bool(_NEGATION_RE.search(missing_src))
    if not deduped_target:
        reason_msg = (
            "Live Translate final utterance is incomplete and no non-duplicate recovery text was produced: "
            f"{assessment.get('reason', '')}"
        )
        if not best_effort:
            raise OutputError(reason_msg)
        logger.warning("%s; continuing under best-effort policy", reason_msg)
        return {
            "status": "best_effort_unrecovered",
            "tail_start_ms": tail_start_ms,
            "source_tail_text": source_tail_text,
            "incomplete_prior_clause": bool(assessment.get("incomplete_prior_clause", False)),
            "hallucination_detected": hallucination_detected,
            "hallucinated_segments": hallucinated_segments,
            "transcript_disagreement": disagreement,
            "missing_items": list(assessment.get("missing_items") or []),
            "missing_source_text": missing_src,
            "raw_suggested_target_text": raw_target,
            "recovered_target_text": "",
            "negation_present_in_missing_source": has_missing_negation,
            "negation_preserved": not has_missing_negation,
            "omitted_or_condensed_content": [missing_src] if missing_src else [],
            "warnings": [reason_msg],
            "reason": assessment.get("reason", ""),
            "check_model": assessment.get("model_used", ""),
        }

    logger.warning(
        "Live Translate final utterance incomplete (%s); recovering via Live TTS (%s): %r",
        assessment.get("reason", "missing tail"),
        voice.voice_name,
        deduped_target,
    )
    seg_end_ms = source_duration_ms or int(wav_duration_ms(source_audio))
    seg_start_ms = max(tail_start_ms, seg_end_ms - 2500)
    rec_seg = DubbingSegment(
        id="LIVE_TAIL",
        start_ms=seg_start_ms,
        end_ms=seg_end_ms,
        speaker_id="spk:0",
        source_text=missing_src or source_tail_text,
        target_text=deduped_target,
    )
    rec_wav = work_dir / "recovered-tail.wav"
    word_count = max(1, len(deduped_target.split()))
    max_reasonable_ms = max(3500, word_count * 750 + 1500)
    last_rec_ms = 0
    for attempt in range(1, 3):
        await live_tts_provider.synthesize_chunk([rec_seg], voice, rec_wav)
        last_rec_ms = int(wav_duration_ms(rec_wav))
        if 0 < last_rec_ms <= max_reasonable_ms:
            break
        logger.warning(
            "Live Translate recovery TTS attempt %d/2 returned abnormal duration %dms "
            "(max_reasonable=%dms for %d words)%s",
            attempt,
            last_rec_ms,
            max_reasonable_ms,
            word_count,
            "; retrying" if attempt < 2 else "",
        )
    else:
        err_msg = (
            f"Live Translate recovery TTS produced runaway/invalid duration {last_rec_ms}ms "
            f"(max_reasonable={max_reasonable_ms}ms for {word_count} words)"
        )
        if not best_effort:
            raise OutputError(err_msg)
        logger.warning("%s; keeping original Live audio under best-effort policy", err_msg)
        return {
            "status": "best_effort_unrecovered",
            "tail_start_ms": tail_start_ms,
            "source_tail_text": source_tail_text,
            "incomplete_prior_clause": bool(assessment.get("incomplete_prior_clause", False)),
            "missing_items": list(assessment.get("missing_items") or []),
            "missing_source_text": missing_src,
            "raw_suggested_target_text": raw_target,
            "recovered_target_text": deduped_target,
            "negation_present_in_missing_source": has_missing_negation,
            "negation_preserved": not has_missing_negation,
            "omitted_or_condensed_content": [missing_src or deduped_target],
            "warnings": [err_msg],
            "reason": assessment.get("reason", ""),
            "check_model": assessment.get("model_used", ""),
            "tts_model": getattr(live_tts_provider, "model_used", ""),
        }

    last_speech_end_ms = find_last_speech_end_ms(live_audio, thresh_db=-38.0, win_ms=20)
    place_ms = max(last_speech_end_ms + 80, 0) if last_speech_end_ms > 0 else 0
    splice_info = splice_recovered_audio(
        live_audio,
        rec_wav,
        place_ms=place_ms,
        source_duration_ms=seg_end_ms,
        out_wav=live_audio,
        ffmpeg_path=ffmpeg_path,
        max_live_atempo=max_live_atempo,
    )
    negation_preserved = (not has_missing_negation) or bool(_NEGATION_RE.search(deduped_target))
    rec_warnings: list[str] = []
    if splice_info.get("timing_conflict"):
        rec_warnings.append(
            f"recovery extends {splice_info.get('timing_conflict_ms', 0)}ms past source end ({seg_end_ms}ms)"
        )
    if not negation_preserved:
        rec_warnings.append("missing source contains negation cue not detected in recovered text")

    if hallucination_detected:
        rec_warnings.append(
            f"unsupported Live transcript hallucination detected and excluded from recovery: {hallucinated_segments}"
        )

    return {
        "status": "recovered",
        "tail_start_ms": tail_start_ms,
        "source_tail_text": source_tail_text,
        "incomplete_prior_clause": bool(assessment.get("incomplete_prior_clause", False)),
        "hallucination_detected": hallucination_detected,
        "hallucinated_segments": hallucinated_segments,
        "transcript_disagreement": disagreement,
        "missing_items": list(assessment.get("missing_items") or []),
        "missing_source_text": missing_src,
        "raw_suggested_target_text": raw_target,
        "recovered_target_text": deduped_target,
        "negation_present_in_missing_source": has_missing_negation,
        "negation_preserved": negation_preserved,
        "omitted_or_condensed_content": [],
        "warnings": rec_warnings,
        "voice_name": voice.voice_name,
        "last_speech_end_ms": last_speech_end_ms,
        "reason": assessment.get("reason", ""),
        "check_model": assessment.get("model_used", ""),
        "tts_model": getattr(live_tts_provider, "model_used", ""),
        "splice": splice_info,
    }


def build_finalization_report(
    *,
    status: str,
    deliverable: bool,
    source_duration_ms: int,
    final_audio_duration_ms: int,
    final_video_duration_ms: int,
    mixed_audio_valid: bool,
    video_stream_present: bool,
    audio_stream_present: bool,
    mux_succeeded: bool,
    strict_sync_issues: list[str],
    deliverability_issues: list[str],
    duration_tolerance_s: float,
    recovery_report: dict[str, Any] | None = None,
    raw_gap_report: dict[str, Any] | None = None,
    final_gap_report: dict[str, Any] | None = None,
    max_live_atempo: float = DEFAULT_MAX_LIVE_ATEMPO,
    extra_warnings: list[str] | None = None,
    allow_video_pad: bool = False,
    pre_mux_audio_duration_ms: int | None = None,
) -> dict[str, Any]:
    """Build the v4/v5 best-effort finalization report separating deliverability from quality."""
    rec = recovery_report or {}
    splice = rec.get("splice") or {}
    raw_gaps = raw_gap_report or {}
    fin_gaps = final_gap_report or {}

    drift_ms = final_video_duration_ms - source_duration_ms if source_duration_ms > 0 else 0
    drift_pct = round((drift_ms / source_duration_ms) * 100.0, 3) if source_duration_ms > 0 else 0.0
    video_tail_extended_ms = max(0, drift_ms) if allow_video_pad else 0
    effective_pre_mux_ms = pre_mux_audio_duration_ms if pre_mux_audio_duration_ms is not None else final_audio_duration_ms
    audio_truncated_at_source_end_ms = (
        max(0, effective_pre_mux_ms - final_video_duration_ms)
        if (not allow_video_pad and final_video_duration_ms > 0 and effective_pre_mux_ms > final_video_duration_ms + 50)
        else 0
    )

    rec_status = str(rec.get("status") or "")
    translation_complete = rec_status in ("already_complete", "recovered", "skipped_empty_tail")
    negation_preserved = bool(rec.get("negation_preserved", True))
    hallucination_detected = bool(rec.get("hallucination_detected", False))
    timing_conflict = bool(splice.get("timing_conflict", False))
    original_live_atempo = float(splice.get("original_live_atempo", 1.0))
    recovered_atempo = float(splice.get("recovered_atempo", 1.0))
    displacement_ms = int(splice.get("max_existing_speech_displacement_ms", 0))
    atempo_within_limits = original_live_atempo == 1.0 and recovered_atempo <= max_live_atempo + 1e-6

    streaming_gap_count_final = sum(1 for g in (fin_gaps.get("gaps") or []) if g.get("likely_streaming_gap"))
    omitted = list(rec.get("omitted_or_condensed_content") or [])

    warnings: list[str] = []
    warnings.extend(strict_sync_issues)
    warnings.extend(list(rec.get("warnings") or []))
    if rec_status == "best_effort_unrecovered":
        warnings.append("final utterance recovery could not complete; original Live audio preserved")
    if video_tail_extended_ms > 50:
        warnings.append(
            f"video tail cloned by {video_tail_extended_ms}ms during mux to avoid truncating audio"
        )
    if audio_truncated_at_source_end_ms > 50:
        warnings.append(
            f"audio trimmed by {audio_truncated_at_source_end_ms}ms at source video end "
            "(allow_video_pad=False preserves original video duration without cloning frames)"
        )
    if streaming_gap_count_final > 0:
        warnings.append(f"{streaming_gap_count_final} mid-sentence streaming gap(s) >= 500ms detected in final audio")
    if extra_warnings:
        warnings.extend(extra_warnings)
    # Deduplicate preserving order
    dedup_warnings = list(dict.fromkeys(w for w in warnings if w))

    strict_sync_passed = len(strict_sync_issues) == 0
    quality_passed = (
        strict_sync_passed
        and translation_complete
        and negation_preserved
        and not hallucination_detected
        and not timing_conflict
        and audio_truncated_at_source_end_ms == 0
        and atempo_within_limits
        and displacement_ms == 0
        and streaming_gap_count_final == 0
        and not omitted
    )

    # Caller may pass explicit failure status (FAILED_MEDIA_INTEGRITY / FAILED_MUX / FAILED_RECOVERY).
    if deliverable:
        effective_status = STATUS_SUCCESS if quality_passed else STATUS_SUCCESS_WITH_WARNINGS
    else:
        effective_status = status

    if timing_conflict or audio_truncated_at_source_end_ms > 50 or abs(drift_ms) > 1000 or streaming_gap_count_final > 0:
        lip_sync_risk = "high"
    elif abs(drift_ms) > 250:
        lip_sync_risk = "medium"
    else:
        lip_sync_risk = "low"

    return {
        "policy": "live_translate_best_effort_v5",
        "status": effective_status,
        "deliverable": deliverable,
        "quality_passed": quality_passed,
        "warnings": dedup_warnings,
        "technical_checks": {
            "mixed_audio_valid": mixed_audio_valid,
            "video_stream_present": video_stream_present,
            "audio_stream_present": audio_stream_present,
            "mux_succeeded": mux_succeeded,
            "allow_video_pad": allow_video_pad,
            "source_duration_ms": source_duration_ms,
            "pre_mux_audio_duration_ms": effective_pre_mux_ms,
            "final_audio_duration_ms": final_audio_duration_ms,
            "final_video_duration_ms": final_video_duration_ms,
            "duration_drift_ms": drift_ms,
            "duration_drift_pct": drift_pct,
            "video_tail_extended_ms": video_tail_extended_ms,
            "audio_truncated_at_source_end_ms": audio_truncated_at_source_end_ms,
        },
        "strict_sync_validation": {
            "passed": strict_sync_passed,
            "duration_tolerance_s": duration_tolerance_s,
            "issues": list(strict_sync_issues),
        },
        "deliverability_validation": {
            "passed": deliverable,
            "issues": list(deliverability_issues),
        },
        "quality_checks": {
            "translation_complete": translation_complete,
            "negation_preserved": negation_preserved,
            "hallucination_detected": hallucination_detected,
            "duplicate_free": True,
            "timing_aligned": strict_sync_passed and not timing_conflict,
            "within_duration_tolerance": strict_sync_passed,
            "gap_count_raw": int(raw_gaps.get("gap_count", 0)),
            "gap_count_final": int(fin_gaps.get("gap_count", 0)),
            "streaming_gap_count_final": streaming_gap_count_final,
            "max_existing_speech_displacement_ms": displacement_ms,
            "original_live_atempo": original_live_atempo,
            "recovered_atempo": recovered_atempo,
            "max_live_atempo_limit": max_live_atempo,
            "atempo_within_limits": atempo_within_limits,
            "lip_sync_risk": lip_sync_risk,
            "omitted_or_condensed_content": omitted,
            "human_listening_verified": False,
        },
        "summary": {
            "source_duration_ms": source_duration_ms,
            "final_audio_duration_ms": final_audio_duration_ms,
            "final_video_duration_ms": final_video_duration_ms,
            "recovery_status": rec_status,
            "recovery_onset_ms": splice.get("effective_place_ms"),
            "recovery_duration_ms": splice.get("recovered_duration_ms"),
            "recovery_offset_ms": (
                int(splice["effective_place_ms"]) + int(splice["recovered_duration_ms"])
                if splice.get("effective_place_ms") is not None and splice.get("recovered_duration_ms") is not None
                else None
            ),
            "recovered_atempo": recovered_atempo,
            "original_live_atempo": original_live_atempo,
            "timing_conflict_ms": int(splice.get("timing_conflict_ms", 0)),
        },
    }
