"""Cross-session learning persistence (v5).

What the engineer learns -- fuel per lap, best sectors, best lap -- used
to vanish when the program closed. This store keeps it per car @ track
in a small JSON file next to the script (history.json), so the next
session starts with pit strategy and sector analysis already armed.

Best-effort by design: a missing or corrupt file just means "no history
yet", and write failures never break a run.
"""
from __future__ import annotations

import json
from pathlib import Path


def history_key(car_name: str, track_name: str) -> str:
    return f"{car_name or 'unknown car'} @ {track_name or 'unknown track'}"


class HistoryStore:
    def __init__(self, path):
        self.path = Path(path)
        self.data: dict = {}
        try:
            if self.path.exists():
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data = loaded
        except Exception:
            self.data = {}

    def get(self, car_name: str, track_name: str) -> dict | None:
        rec = self.data.get(history_key(car_name, track_name))
        return rec if isinstance(rec, dict) else None

    def update(self, car_name: str, track_name: str, *,
               fuel_per_lap_l=None, best_sectors=None, best_lap_s=None):
        key = history_key(car_name, track_name)
        rec = dict(self.data.get(key) or {})
        if fuel_per_lap_l and fuel_per_lap_l > 0:
            rec["fuel_per_lap_l"] = float(fuel_per_lap_l)
        if best_sectors:
            rec["best_sectors"] = [float(s) for s in best_sectors]
        if best_lap_s and best_lap_s > 0:
            prev = rec.get("best_lap_s")
            rec["best_lap_s"] = float(best_lap_s if not prev
                                      else min(float(prev), float(best_lap_s)))
        rec["sessions"] = int(rec.get("sessions") or 0)
        self.data[key] = rec
        self.save()

    def mark_session(self, car_name: str, track_name: str):
        key = history_key(car_name, track_name)
        rec = dict(self.data.get(key) or {})
        rec["sessions"] = int(rec.get("sessions") or 0) + 1
        self.data[key] = rec
        self.save()

    def save(self):
        try:
            self.path.write_text(
                json.dumps(self.data, ensure_ascii=False, indent=1),
                encoding="utf-8")
        except Exception:
            pass
