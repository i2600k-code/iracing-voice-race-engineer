"""Telemetry sources for the iRacing Race Engineer MVP.

Real source: pyirsdk (pip install pyirsdk) reading iRacing's shared memory.
Mock source: generates a plausible, deterministic race so the engineer logic
and speech can be demoed / tested on any PC without iRacing running.

Variable names verified against pyirsdk's vars.txt reference:
FuelLevel (l), FuelUsePerHour (kg/h), LapLastLapTime / LapBestLapTime (s),
LFtempCL/CM/CR (C), LFwearL/M/R (fraction remaining), CarIdxPosition,
CarIdxF2Time (s behind leader), SessionLapsRemainEx, WaterTemp, OilPress.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field


CORNERS = ("LF", "RF", "LR", "RR")
CORNER_JA = {"LF": "左フロント", "RF": "右フロント", "LR": "左リア", "RR": "右リア"}


@dataclass
class Snapshot:
    """One normalised telemetry sample (SI units as delivered by iRacing)."""
    timestamp: float = 0.0
    is_connected: bool = False
    on_track: bool = False
    speed_kmh: float = 0.0
    rpm: float = 0.0
    gear: int = 0
    throttle: float = 0.0
    brake: float = 0.0
    steering_rad: float = 0.0
    lap: int = 0
    lap_completed: int = 0
    lap_dist_pct: float = 0.0
    last_lap_time: float = 0.0      # s, 0/invalid until a lap is completed
    best_lap_time: float = 0.0
    fuel_level_l: float = 0.0
    fuel_use_per_hour: float = 0.0  # kg/h, instantaneous
    laps_remain: float = -1.0       # -1 = unknown / timed race
    time_remain_s: float = -1.0
    position: int = 0               # overall position, 0 = unknown
    gap_ahead_s: float | None = None   # seconds to the car in front
    gap_behind_s: float | None = None  # seconds to the car behind
    tire_temp_c: dict = field(default_factory=dict)   # corner -> mean temp C
    tire_wear: dict = field(default_factory=dict)     # corner -> fraction remaining 0..1
    water_temp_c: float = 0.0
    oil_press_bar: float = 0.0
    engine_warnings: int = 0
    on_pit_road: bool = False
    session_flags: int = 0
    # v4 extras
    incident_count: int = -1        # PlayerCarMyIncidentCount, -1 = unknown
    track_surface: int = 3          # irsdk_TrkLoc: -1 world外, 0 オフトラック, 1 ピット, 2 接近, 3 オン
    lap_current_time: float = 0.0   # LapCurrentLapTime (s into the current lap)
    car_name: str = ""              # session DriverInfo CarScreenName / CarPath
    # v5 extras
    track_name: str = ""            # WeekendInfo TrackDisplayName / TrackName
    lap_dist_m: float = 0.0         # LapDist, metres from start/finish
    pit_speed_limit_kmh: float | None = None   # WeekendInfo TrackPitSpeedLimit
    ers_soc: float | None = None    # hybrid battery 0..1 when the sim exposes it
    manual_boost: bool | None = None           # ManualBoost when present
    ers_mode: int | None = None     # dcMGUKDeployMode setting, when present
    ers_regen_gain: float | None = None   # dcMGUKRegenGain setting, when present
    # v6 extras
    drs_status: int | None = None   # DRS_Status: 0 inactive, 1 available next zone,
                                    # 2 available & in zone, 3 active (SDK docs)
    tire_compound: int | None = None        # PlayerTireCompound index
    tire_compound_name: str = ""            # resolved via DriverInfo.DriverTires
    track_temp_c: float | None = None       # TrackTempCrew
    brake_bias: float | None = None         # dcBrakeBias (%)
    diff_entry: float | None = None         # dcDiffEntry
    diff_middle: float | None = None        # dcDiffMiddle
    diff_exit: float | None = None          # dcDiffExit
    engine_braking: float | None = None     # dcEngineBraking


def _mean(values):
    vals = [v for v in values if v is not None]
    return sum(vals) / len(vals) if vals else None


def gaps_from_f2time(player_idx, positions, f2times):
    """Gap (s) to car ahead / behind from CarIdxF2Time.

    CarIdxF2Time is each car's race time behind the leader, so the
    difference between two cars is their gap on track.
    Returns (gap_ahead, gap_behind); None when not determinable.
    """
    if player_idx is None or not positions or not f2times:
        return None, None
    try:
        my_pos = positions[player_idx]
        my_time = f2times[player_idx]
    except (IndexError, TypeError):
        return None, None
    if not my_pos:
        return None, None
    ahead = behind = None
    for idx, pos in enumerate(positions):
        if not pos or idx == player_idx:
            continue
        try:
            t = f2times[idx]
        except (IndexError, TypeError):
            continue
        if pos == my_pos - 1:
            ahead = max(0.0, my_time - t)
        elif pos == my_pos + 1:
            behind = max(0.0, t - my_time)
    return ahead, behind


class IRacingSource:
    """Live telemetry via pyirsdk. Windows + iRacing running."""

    def __init__(self):
        try:
            import irsdk  # pyirsdk
        except ImportError as exc:
            raise RuntimeError(
                "pyirsdk がインストールされていません。 "
                "Windows側で `pip install pyirsdk` を実行してください。"
            ) from exc
        self._ir = irsdk.IRSDK()
        self._started = False
        self._car_name = ""
        self._car_name_next_try = 0.0
        self._track_name = ""
        self._pit_limit_kmh: float | None = None
        self._vars_dumped = False
        self._ers_var: str | None = None
        self._ers_probed = False
        self._compound_names: dict[int, str] = {}
        self._compound_next_try = 0.0

    # TireCompoundType strings from the session string -> spoken Japanese.
    _COMPOUND_JA = {"Soft": "ソフト", "Medium": "ミディアム", "Hard": "ハード",
                    "Wet": "ウェット", "Dry": "ドライ", "Qualifying": "予選用",
                    "All-Purpose": "オールパーパス", "Primary": "プライマリ",
                    "Alternate": "オルタネート"}

    def _detect_compound_name(self, idx) -> str:
        """Compound name for a PlayerTireCompound index (best-effort).

        Since the 2025 Season 3 build the session string carries the
        official mapping: DriverInfo.DriverTires[] entries with
        TireIndex and TireCompoundType.
        """
        if idx is None:
            return ""
        if idx in self._compound_names:
            return self._compound_names[idx]
        now = time.time()
        if now < self._compound_next_try:
            return ""
        self._compound_next_try = now + 10.0
        try:
            info = self._ir["DriverInfo"] or {}
            for entry in info.get("DriverTires") or []:
                ti = entry.get("TireIndex")
                tt = entry.get("TireCompoundType")
                if ti is not None and tt:
                    self._compound_names[int(ti)] = self._COMPOUND_JA.get(str(tt), str(tt))
        except Exception:
            pass
        return self._compound_names.get(idx, "")

    def _detect_car_name(self, player_idx) -> str:
        """Car display name from the session string (DriverInfo).

        pyirsdk exposes session info through the same dict-style access.
        Everything here is best-effort: any shape mismatch just leaves the
        name empty and the default thresholds stay in use.
        """
        if self._car_name:
            return self._car_name
        now = time.time()
        if now < self._car_name_next_try:
            return ""
        self._car_name_next_try = now + 10.0
        try:
            drivers = (self._ir["DriverInfo"] or {}).get("Drivers") or []
            for d in drivers:
                if player_idx is not None and d.get("CarIdx") != player_idx:
                    continue
                name = d.get("CarScreenName") or d.get("CarPath") or ""
                if name:
                    self._car_name = str(name)
                    break
        except Exception:
            pass
        return self._car_name

    def _detect_track_info(self):
        """Track name + pit speed limit from WeekendInfo (best-effort).

        WeekendInfo values arrive as display strings, e.g.
        TrackPitSpeedLimit: '60.00 kph'. Parsed once and cached.
        """
        if self._track_name and self._pit_limit_kmh is not None:
            return
        try:
            weekend = self._ir["WeekendInfo"] or {}
            if not self._track_name:
                name = (weekend.get("TrackDisplayName")
                        or weekend.get("TrackName") or "")
                if name:
                    self._track_name = str(name)
            if self._pit_limit_kmh is None:
                raw = str(weekend.get("TrackPitSpeedLimit") or "")
                num = ""
                for ch in raw:
                    if ch.isdigit() or ch == ".":
                        num += ch
                    elif num:
                        break
                if num:
                    value = float(num)
                    if "mph" in raw.lower():
                        value *= 1.60934
                    if 5.0 <= value <= 200.0:
                        self._pit_limit_kmh = value
        except Exception:
            pass

    def _dump_var_names_once(self):
        """Write every telemetry variable this session exposes to a file.

        Newer iRacing builds add car-specific variables (e.g. hybrid/ERS)
        that are not in the classic pyirsdk vars.txt list. Dumping the live
        header list next to the script tells us exactly what a given car
        offers, which is how the ERS probe below gets verified on track.
        """
        if self._vars_dumped:
            return
        self._vars_dumped = True
        try:
            from pathlib import Path
            headers = getattr(self._ir, "_var_headers", None) or []
            names = sorted({str(getattr(h, "name", "")) for h in headers} - {""})
            if names:
                path = Path(__file__).resolve().parent.parent / "telemetry_vars.txt"
                path.write_text("\n".join(names) + "\n", encoding="utf-8")
                print(f"[telemetry] {len(names)} variables -> telemetry_vars.txt")
        except Exception:
            pass

    # Candidate names for a hybrid state-of-charge readout. The classic
    # pyirsdk variable list has none, but a real W13 session (verified
    # 2026-11-23 via telemetry_vars.txt) exposes EnergyERSBatteryPct,
    # so that is probed first; the rest are fallbacks for other hybrids.
    _ERS_CANDIDATES = ("EnergyERSBatteryPct", "EnergyERSBattery",
                       "EnergyERS", "ERSLevel", "ERSCharge", "BatterySOC",
                       "SOC", "MGUKSOC", "EnergyMGUH", "EnergyMGUK")

    def _probe_ers(self, g):
        if not self._ers_probed:
            self._ers_probed = True
            for name in self._ERS_CANDIDATES:
                if g(name) is not None:
                    self._ers_var = name
                    print(f"[telemetry] ERS variable found: {name}")
                    break
        if self._ers_var is None:
            return None
        v = g(self._ers_var)
        if v is None:
            return None
        try:
            soc = float(v)
        except (TypeError, ValueError):
            return None
        if soc > 1.5:      # delivered as percent
            soc /= 100.0
        return min(1.0, max(0.0, soc))

    def read(self) -> Snapshot:
        ir = self._ir
        if not self._started:
            self._started = ir.startup()
            if not self._started:
                return Snapshot(timestamp=time.time(), is_connected=False)
        if not ir.is_initialized or not ir.is_connected:
            self._started = False
            return Snapshot(timestamp=time.time(), is_connected=False)
        ir.freeze_var_buffer_latest()

        def g(name, default=None):
            try:
                v = ir[name]
            except Exception:
                return default
            return default if v is None else v

        player_idx = g("PlayerCarIdx")
        positions = g("CarIdxPosition") or []
        f2times = g("CarIdxF2Time") or []
        gap_ahead, gap_behind = gaps_from_f2time(player_idx, positions, f2times)

        temps, wears = {}, {}
        for c in CORNERS:
            t = _mean([g(f"{c}tempCM"), g(f"{c}tempCL"), g(f"{c}tempCR")])
            if t is None:
                t = g(f"{c}tempM")
            if t is not None:
                temps[c] = float(t)
            w = _mean([g(f"{c}wearM"), g(f"{c}wearL"), g(f"{c}wearR")])
            if w is not None:
                wears[c] = float(w)

        position = 0
        if player_idx is not None and positions:
            try:
                position = int(positions[player_idx] or 0)
            except (IndexError, TypeError):
                position = 0

        self._dump_var_names_once()
        self._detect_track_info()
        ers_soc = self._probe_ers(g)
        boost = g("ManualBoost")
        deploy_mode = g("dcMGUKDeployMode")
        regen_gain = g("dcMGUKRegenGain")
        compound_idx = g("PlayerTireCompound")
        compound_idx = int(compound_idx) if compound_idx is not None else None
        track_temp = g("TrackTempCrew")
        if track_temp is None:
            track_temp = g("TrackTemp")

        laps_remain = g("SessionLapsRemainEx", -1)
        # Practice / timed / unlimited sessions report 32767 laps remaining.
        # Normalise anything absurd to "unknown" (-1) so displays, pit
        # planning and Q&A never talk about "32767 laps to go".
        try:
            if laps_remain is None or float(laps_remain) > 10000:
                laps_remain = -1
        except (TypeError, ValueError):
            laps_remain = -1
        return Snapshot(
            timestamp=time.time(),
            is_connected=True,
            on_track=bool(g("IsOnTrack", False)),
            speed_kmh=float(g("Speed", 0.0) or 0.0) * 3.6,
            rpm=float(g("RPM", 0.0) or 0.0),
            gear=int(g("Gear", 0) or 0),
            throttle=float(g("Throttle", 0.0) or 0.0),
            brake=float(g("Brake", 0.0) or 0.0),
            steering_rad=float(g("SteeringWheelAngle", 0.0) or 0.0),
            lap=int(g("Lap", 0) or 0),
            lap_completed=int(g("LapCompleted", 0) or 0),
            lap_dist_pct=float(g("LapDistPct", 0.0) or 0.0),
            last_lap_time=float(g("LapLastLapTime", 0.0) or 0.0),
            best_lap_time=float(g("LapBestLapTime", 0.0) or 0.0),
            fuel_level_l=float(g("FuelLevel", 0.0) or 0.0),
            fuel_use_per_hour=float(g("FuelUsePerHour", 0.0) or 0.0),
            laps_remain=float(laps_remain) if laps_remain is not None else -1.0,
            time_remain_s=float(g("SessionTimeRemain", -1) or -1),
            position=position,
            gap_ahead_s=gap_ahead,
            gap_behind_s=gap_behind,
            tire_temp_c=temps,
            tire_wear=wears,
            water_temp_c=float(g("WaterTemp", 0.0) or 0.0),
            oil_press_bar=float(g("OilPress", 0.0) or 0.0),
            engine_warnings=int(g("EngineWarnings", 0) or 0),
            on_pit_road=bool(g("OnPitRoad", False)),
            session_flags=int(g("SessionFlags", 0) or 0),
            incident_count=(lambda v: int(v) if v is not None else -1)(g("PlayerCarMyIncidentCount")),
            track_surface=(lambda v: int(v) if v is not None else 3)(g("PlayerTrackSurface")),
            lap_current_time=float(g("LapCurrentLapTime", 0.0) or 0.0),
            car_name=self._detect_car_name(player_idx),
            track_name=self._track_name,
            lap_dist_m=float(g("LapDist", 0.0) or 0.0),
            pit_speed_limit_kmh=self._pit_limit_kmh,
            ers_soc=ers_soc,
            manual_boost=(bool(boost) if boost is not None else None),
            ers_mode=(int(deploy_mode) if deploy_mode is not None else None),
            ers_regen_gain=(float(regen_gain) if regen_gain is not None else None),
            drs_status=(lambda v: int(v) if v is not None else None)(g("DRS_Status")),
            tire_compound=compound_idx,
            tire_compound_name=self._detect_compound_name(compound_idx),
            track_temp_c=(float(track_temp) if track_temp is not None else None),
            brake_bias=(lambda v: float(v) if v is not None else None)(g("dcBrakeBias")),
            diff_entry=(lambda v: float(v) if v is not None else None)(g("dcDiffEntry")),
            diff_middle=(lambda v: float(v) if v is not None else None)(g("dcDiffMiddle")),
            diff_exit=(lambda v: float(v) if v is not None else None)(g("dcDiffExit")),
            engine_braking=(lambda v: float(v) if v is not None else None)(g("dcEngineBraking")),
        )

    def close(self):
        try:
            self._ir.shutdown()
        except Exception:
            pass


class MockSource:
    """Deterministic simulated race for demos and tests (no iRacing needed).

    Story arc: 12-lap race, P4. Right-front tyre runs hot from lap 3,
    fuel gets tight in the closing laps, car behind closes in late.
    With fast=True one lap takes ~18 s of wall time; otherwise ~90 s.
    """

    def __init__(self, fast: bool = True, total_laps: int = 12):
        self.fast = fast
        self.lap_seconds = 18.0 if fast else 90.0
        self.total_laps = total_laps
        self._t0 = time.time()
        self._fuel0 = 18.0          # litres
        self._fuel_per_lap = 1.55   # litres / lap

    def read(self) -> Snapshot:
        elapsed = time.time() - self._t0
        lap_float = elapsed / self.lap_seconds
        lap_completed = min(int(lap_float), self.total_laps)
        dist_pct = lap_float - int(lap_float)
        lap_time = 92.0 + 1.8 * math.sin(lap_completed * 1.7)  # ~90-94 s laps

        fuel = max(0.0, self._fuel0 - self._fuel_per_lap * lap_float)
        temps, wears = {}, {}
        for i, c in enumerate(CORNERS):
            base = 96 + 6 * math.sin(elapsed / 20.0 + i)
            if c == "RF":
                base += min(28.0, lap_float * 5.0)   # RF overheats progressively
            temps[c] = base
            wears[c] = max(0.35, 1.0 - 0.045 * lap_float - (0.012 * lap_float if c == "RF" else 0.0))

        gap_ahead = 1.6 + 0.5 * math.sin(elapsed / 25.0)
        gap_behind = max(0.4, 2.8 - 0.16 * lap_float + 0.3 * math.sin(elapsed / 17.0))

        # v4 mock story: local yellow early in lap 3 (with a brief off-track
        # and +1 incident), a +2 contact later, white flag on the last lap,
        # checkered at the end.
        flags = 0x4  # green
        if lap_completed == 2 and dist_pct < 0.4:
            flags = 0x8  # local yellow
        elif lap_completed >= self.total_laps:
            flags = 0x1  # checkered
        elif self.total_laps - lap_completed == 1:
            flags = 0x2  # white
        incidents = 0
        if lap_float >= 2.2:
            incidents = 1
        if lap_float >= 6.5:
            incidents = 3
        surface = 0 if (2.2 <= lap_float < 2.35) else 3  # brief off-track

        return Snapshot(
            timestamp=time.time(),
            is_connected=True,
            on_track=lap_completed < self.total_laps,
            speed_kmh=165 + 75 * math.sin(dist_pct * math.pi * 4),
            rpm=5200 + 1800 * abs(math.sin(dist_pct * math.pi * 4)),
            gear=4,
            # Four braking zones per lap; steering sweeps through corners.
            throttle=0.15 if (dist_pct * 4) % 1 < 0.18 else 0.85,
            brake=0.92 if (dist_pct * 4) % 1 < 0.15 else 0.0,
            steering_rad=2.0 * math.sin(dist_pct * math.pi * 4),
            lap=lap_completed + 1,
            lap_completed=lap_completed,
            lap_dist_pct=dist_pct,
            last_lap_time=lap_time if lap_completed > 0 else 0.0,
            best_lap_time=90.4,
            fuel_level_l=fuel,
            fuel_use_per_hour=32.0,
            laps_remain=float(max(0, self.total_laps - lap_completed)),
            time_remain_s=-1,
            position=4,
            gap_ahead_s=gap_ahead,
            gap_behind_s=gap_behind,
            tire_temp_c=temps,
            tire_wear=wears,
            water_temp_c=104 + 3 * math.sin(elapsed / 30.0),
            oil_press_bar=3.9,
            engine_warnings=0,
            on_pit_road=False,
            session_flags=flags,
            incident_count=incidents,
            track_surface=surface,
            lap_current_time=dist_pct * lap_time,
            car_name="Mock GT3 Cup",
            track_name="Mock Circuit",
            lap_dist_m=dist_pct * 5200.0,
            pit_speed_limit_kmh=60.0,
            tire_compound=1,
            tire_compound_name="ミディアム",
            track_temp_c=38.0 + 2.0 * math.sin(elapsed / 60.0),
        )

    def close(self):
        pass
