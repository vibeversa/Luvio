"""Persistent daily quota ledger (.dub/quota/YYYY-MM-DD.json)."""
from __future__ import annotations
import json
from pathlib import Path
from dataclasses import dataclass, field

@dataclass
class QuotaLedger:
    date: str = ""
    used: int = 0
    reserved_for_retry: int = 2
    daily_limit: int = 10

    def available_for_plan(self) -> int:
        return max(0, self.daily_limit - self.reserved_for_retry - self.used)

    def path_for(self, base: Path = Path(".dub/quota")) -> Path:
        return base / f"{self.date}.json"

    def save(self, base: Path = Path(".dub/quota")) -> None:
        p = self.path_for(base)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"date": self.date, "models": {"gemini-3.1-flash-tts-preview": {"daily_limit": self.daily_limit, "used": self.used, "reserved_for_retry": self.reserved_for_retry, "available_for_plan": self.available_for_plan()}}}, indent=2))
