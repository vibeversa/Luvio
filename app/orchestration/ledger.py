"""Persistent daily quota ledger (.dub/quota/YYYY-MM-DD.json)."""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from app.orchestration.model_catalog import DEFAULT_BATCH_TTS_MODEL, get_model_spec

DEFAULT_TTS_MODEL = DEFAULT_BATCH_TTS_MODEL


@dataclass
class QuotaLedger:
    date: str = ""
    used: int = 0
    reserved_for_retry: int = 2
    daily_limit: int = 10
    model_usage: dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.date:
            self.date = date.today().isoformat()

    def available_for_plan(self) -> int:
        return max(0, self.daily_limit - self.reserved_for_retry - self.used)

    def remaining_for(self, model: str = DEFAULT_TTS_MODEL) -> int:
        if model == DEFAULT_TTS_MODEL:
            return max(0, self.daily_limit - self.used)
        spec = get_model_spec(model)
        if spec is not None and spec.rpd > 0 and not spec.rpd_unlimited:
            return max(0, spec.rpd - self.model_usage.get(model, 0))
        return max(0, 1000 - self.model_usage.get(model, 0))

    def record_usage(self, model: str, count: int = 1, base: Path = Path(".dub/quota")) -> None:
        self.used += count
        self.model_usage[model] = self.model_usage.get(model, 0) + count
        self.save(base)

    def path_for(self, base: Path = Path(".dub/quota")) -> Path:
        return Path(base) / f"{self.date}.json"

    def save(self, base: Path = Path(".dub/quota")) -> None:
        p = self.path_for(base)
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "date": self.date,
            "models": {
                DEFAULT_TTS_MODEL: {
                    "daily_limit": self.daily_limit,
                    "used": self.used,
                    "reserved_for_retry": self.reserved_for_retry,
                    "available_for_plan": self.available_for_plan(),
                },
                **{m: {"used": count} for m, count in self.model_usage.items() if m != DEFAULT_TTS_MODEL},
            },
        }
        tmp = p.with_name(f"{p.name}.{uuid.uuid4().hex[:8]}.tmp")
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(payload, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)

    @classmethod
    def load(cls, base: Path = Path(".dub/quota"), ledger_date: str | None = None) -> QuotaLedger:
        d = ledger_date or date.today().isoformat()
        p = Path(base) / f"{d}.json"
        if not p.exists():
            return cls(date=d)
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            models = data.get("models", {})
            tts_info = models.get(DEFAULT_TTS_MODEL, {})
            used = int(tts_info.get("used", 0))
            reserved = int(tts_info.get("reserved_for_retry", 2))
            limit = int(tts_info.get("daily_limit", 10))
            usage = {m: info.get("used", 0) for m, info in models.items()}
            return cls(date=d, used=used, reserved_for_retry=reserved, daily_limit=limit, model_usage=usage)
        except Exception:
            return cls(date=d)
