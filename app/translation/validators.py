"""Schema checks for translation output (PLAN sections 10, 12, 45)."""

from __future__ import annotations

from typing import Any

from app.domain.models import DubbingSegment, ensure_timeline_immutable

QUALITY_SYNONYMS: dict[str, str] = {
    "perfect": "good",
    "excellent": "good",
    "great": "good",
    "high": "good",
    "fine": "ok",
    "acceptable": "ok",
    "poor": "bad",
}
GLOBAL_QUALITY_VALUES = frozenset({"good", "ok", "needs_review", "bad"})
# Any flag at/above this severity routes the segment to the Flash-Lite
# single-batch repair path. "low" is advisory only.
REPAIR_SEVERITIES = frozenset({"medium", "high", "critical"})


def _as_int(value: Any, *, field: str, seg_id: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError(f"segment {seg_id}: {field} must be an integer") from None


def validate_translation_output(
    source: list[DubbingSegment], output: dict[str, Any]
) -> list[dict[str, Any]]:
    """Validate whole-script output. Returns the segment items.

    Checks (PLAN 45): segment count mismatch, ID missing, timestamp
    modified (immutable timeline), empty target, bad duration_target_ms.
    """
    if not isinstance(output, dict):
        raise ValueError("translation output must be an object")
    items = output.get("segments")
    if not isinstance(items, list):
        raise ValueError("translation output: missing 'segments' list")
    ensure_timeline_immutable(source, items)
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("translation output: segment entry must be an object")
        if not str(item.get("id", "")).strip():
            raise ValueError("translation output: ID missing")
        if not str(item.get("target", "")).strip():
            raise ValueError(f"segment {item.get('id')}: empty target")
        if "duration_target_ms" in item and item["duration_target_ms"] is not None:
            dur = _as_int(
                item["duration_target_ms"],
                field="duration_target_ms",
                seg_id=str(item.get("id")),
            )
            if dur <= 0:
                raise ValueError(
                    f"segment {item.get('id')}: duration_target_ms must be positive"
                )
        for flag in item.get("flags", []) or []:
            if isinstance(flag, dict) and "severity" in flag:
                if str(flag["severity"]).lower() not in (
                    "low",
                    "medium",
                    "high",
                    "critical",
                ):
                    raise ValueError(
                        f"segment {item.get('id')}: unknown flag severity "
                        f"{flag['severity']!r}"
                    )
    quality = output.get("global_quality")
    if quality is not None:
        q_str = str(quality).lower().strip()
        q_norm = QUALITY_SYNONYMS.get(q_str, q_str)
        if q_norm not in GLOBAL_QUALITY_VALUES:
            raise ValueError(f"translation output: unknown global_quality {quality!r}")
        output["global_quality"] = q_norm
    return items


def collect_repair_ids(output: dict[str, Any]) -> list[str]:
    """IDs needing the Flash-Lite repair batch (PLAN section 13).

    A segment needs repair when it carries a per-segment flag with
    severity medium+, or a top-level flag entry points at it with
    severity medium+.
    """
    items = {str(s.get("id")): s for s in output.get("segments", []) if isinstance(s, dict)}
    need: list[str] = []
    for seg_id, item in items.items():
        for flag in item.get("flags", []) or []:
            sev = str(flag.get("severity", "low")).lower() if isinstance(flag, dict) else "low"
            if sev in REPAIR_SEVERITIES:
                need.append(seg_id)
                break
    for flag in output.get("flags", []) or []:
        if not isinstance(flag, dict):
            continue
        sev = str(flag.get("severity", "low")).lower()
        target = str(flag.get("segment_id", flag.get("id", "")))
        if sev in REPAIR_SEVERITIES and target in items and target not in need:
            need.append(target)
    return need
