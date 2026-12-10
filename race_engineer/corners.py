"""Corner position mapping (v7, Phase 2).

The ledger knows corner NAMES and how much time was lost in each, but
not where on the lap they are. This module bridges that gap:

  * Calibration: drive a lap with --calibrate. Every braking zone
    (brake pedal crossing 0.5 at speed) is recorded by LapDistPct, and
    the zones -- in lap order -- are matched to the ledger's corner
    order for that track. The result is saved to
    corners_calibration.json and can be hand-edited afterwards.
  * Runtime: with a calibration in place, the mapper knows which
    corner the car is in, measures the pedal-blank (coasting) time per
    corner per lap, and warns just BEFORE a focus corner (one of the
    ledger's two biggest-loss corners) arrives.

Best-effort throughout: no calibration file simply means no corner
features. Zone-to-name matching is positional, so if the sim detects
more/fewer braking zones than the ledger has corners, the first N
zones take the first N names -- check the saved file after calibrating.
"""
from __future__ import annotations

import json
from pathlib import Path

from .personal import _norm
from .telemetry import Snapshot

PEDAL_EPS = 0.05
PRECALL_WINDOW_PCT = 0.02     # warn when a focus corner starts within 2% of lap


def default_calibration_path() -> Path:
    return Path(__file__).resolve().parent.parent / "corners_calibration.json"


def detect_braking_zones(samples, min_speed_kmh: float = 60.0,
                         brake_on: float = 0.5,
                         min_gap_pct: float = 0.01) -> list[float]:
    """LapDistPct of each braking-zone entry in one lap, in lap order."""
    zones: list[float] = []
    prev_brake = 0.0
    for snap in samples:
        if (snap.brake >= brake_on and prev_brake < brake_on
                and snap.speed_kmh > min_speed_kmh):
            pct = min(0.999, max(0.0, snap.lap_dist_pct))
            if not zones or pct - zones[-1] >= min_gap_pct:
                zones.append(pct)
        prev_brake = snap.brake
    return zones


def build_mapping(corner_names: list[str], zones: list[float]) -> list[dict]:
    """Pair corner names (ledger order) with braking zones (lap order).

    Each corner gets a window: from halfway to the previous zone to
    halfway to the next zone, so the windows tile the lap.
    """
    pairs = list(zip(corner_names, zones))
    corners = []
    for i, (name, zone) in enumerate(pairs):
        if i > 0:
            start = (pairs[i - 1][1] + zone) / 2.0
        else:
            start = max(0.0, zone - 0.05)
        if i + 1 < len(pairs):
            end = (zone + pairs[i + 1][1]) / 2.0
        else:
            end = min(1.0, zone + 0.08)
        corners.append({"name": name,
                        "brake_pct": round(zone, 4),
                        "start_pct": round(start, 4),
                        "end_pct": round(end, 4)})
    return corners


class CornerMapper:
    def __init__(self, path=None):
        self.path = Path(path) if path else default_calibration_path()
        self.data: dict = {}
        try:
            if self.path.exists():
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data = loaded
        except Exception:
            self.data = {}
        self.track_name = ""
        self.corners: list[dict] = []
        self.focus_names: set[str] = set()
        self._lap = -1
        self._announced: set[str] = set()
        self._current: str | None = None
        self._last_ts: float | None = None
        # lap number -> {corner name: measured coasting seconds}
        self.lap_corner_coast: dict[int, dict[str, float]] = {}
        # calibration state
        self._calib_buffer: list[Snapshot] = []
        self._calib_lap: int | None = None

    # -- calibration store -------------------------------------------------
    def entry_for(self, track_name: str) -> dict | None:
        if not track_name:
            return None
        t = _norm(track_name)
        for entry in self.data.values():
            if not isinstance(entry, dict):
                continue
            et = _norm(entry.get("track", ""))
            if et and (et in t or t in et):
                return entry
        return None

    def save_entry(self, track_name: str, car_name: str, corners: list[dict]):
        key = track_name or "unknown track"
        self.data[key] = {"track": track_name, "car": car_name,
                          "corners": corners}
        try:
            self.path.write_text(
                json.dumps(self.data, ensure_ascii=False, indent=1),
                encoding="utf-8")
        except Exception:
            pass

    # -- session setup -------------------------------------------------------
    def set_session(self, track_name: str, focus_names=()):
        """Arm the mapper for a track from the saved calibration."""
        self.track_name = track_name or ""
        self.focus_names = set(focus_names or ())
        self.corners = []
        entry = self.entry_for(track_name)
        if entry:
            corners = entry.get("corners") or []
            self.corners = [c for c in corners if isinstance(c, dict)
                            and "start_pct" in c and "end_pct" in c]
        self._announced = set()
        self._current = None
        return bool(self.corners)

    @property
    def active(self) -> bool:
        return bool(self.corners)

    def _corner_at(self, pct: float) -> dict | None:
        for corner in self.corners:
            if corner["start_pct"] <= pct < corner["end_pct"]:
                return corner
        return None

    # -- runtime -------------------------------------------------------------
    def collect(self, snap: Snapshot) -> list[tuple[str, str]]:
        """Feed one sample; returns [(key, text)] pre-call events."""
        events: list[tuple[str, str]] = []
        if not self.active:
            return events
        if snap.lap_completed != self._lap:
            self._lap = snap.lap_completed
            self._announced = set()
        pct = snap.lap_dist_pct
        # Pre-call: a focus corner whose window starts just ahead.
        for corner in self.corners:
            name = corner.get("name", "")
            if name not in self.focus_names or name in self._announced:
                continue
            ahead = corner["start_pct"] - pct
            if 0.0 < ahead <= PRECALL_WINDOW_PCT:
                self._announced.add(name)
                events.append(("corner_precall",
                               f"まもなく{name}。重点コーナーだよ。空白に注意して。"))
        # Per-corner coasting measurement (both pedals released).
        current = self._corner_at(pct)
        dt = 0.0
        if self._last_ts is not None:
            dt = max(0.0, min(1.0, snap.timestamp - self._last_ts))
        self._last_ts = snap.timestamp
        if current is not None and dt > 0:
            if snap.throttle < PEDAL_EPS and snap.brake < PEDAL_EPS:
                lap_map = self.lap_corner_coast.setdefault(snap.lap_completed, {})
                name = current.get("name", "")
                lap_map[name] = lap_map.get(name, 0.0) + dt
        self._current = current.get("name") if current else None
        return events

    def corner_coast_for_lap(self, lap: int) -> dict[str, float]:
        return dict(self.lap_corner_coast.get(lap) or {})

    # -- calibration -----------------------------------------------------------
    def calibration_feed(self, snap: Snapshot, corner_names: list[str],
                         track_name: str, car_name: str) -> dict | None:
        """Collect one lap of samples; on the lap crossing, build and
        return the calibration entry (also saved via save_entry by the
        caller), or None while still collecting."""
        if self._calib_lap is None:
            self._calib_lap = snap.lap_completed
            self._calib_buffer = []
        if snap.lap_completed != self._calib_lap:
            finished_lap = self._calib_lap
            buffer = self._calib_buffer
            self._calib_lap = snap.lap_completed
            self._calib_buffer = []
            if finished_lap is not None and finished_lap >= 1 and buffer:
                zones = detect_braking_zones(buffer)
                if zones and corner_names:
                    corners = build_mapping(corner_names, zones)
                    return {"track": track_name, "car": car_name,
                            "corners": corners, "zones": zones}
            return None
        if snap.on_track:
            self._calib_buffer.append(snap)
        return None
