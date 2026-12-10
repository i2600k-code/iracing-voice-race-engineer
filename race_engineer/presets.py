"""Per-car threshold presets (v4).

cars.json (project root) maps car-name fragments to threshold overrides.
The car name comes from the session's DriverInfo (CarScreenName / CarPath,
e.g. "Porsche 911 GT3 R" or "mazda mx5"). Matching is a case-insensitive
substring test; the first matching preset wins. No match -> the defaults
from config.json stay in use. Edit cars.json to tune or add your own car.
"""
from __future__ import annotations

import json
from pathlib import Path

# Only these config keys may be overridden by a preset.
ALLOWED_KEYS = {"tire_temp_warn_c", "tire_temp_critical_c", "tire_wear_warn",
                "water_temp_warn_c", "tire_change_wear",
                "coast_warn_s"}   # v7: per-car coasting warning threshold


def load_presets(path: str | Path | None = None) -> list[dict]:
    if path is None:
        path = Path(__file__).resolve().parent.parent / "cars.json"
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        presets = data.get("presets", [])
        return [p for p in presets if isinstance(p, dict) and p.get("match")]
    except Exception:
        return []


def match_preset(car_name: str, presets: list[dict]) -> dict | None:
    if not car_name:
        return None
    lowered = car_name.lower()
    for preset in presets:
        for fragment in preset.get("match", []):
            if str(fragment).lower() in lowered:
                overrides = {k: v for k, v in preset.get("overrides", {}).items()
                             if k in ALLOWED_KEYS}
                return {"name": preset.get("name", "カスタム"), "overrides": overrides}
    return None
