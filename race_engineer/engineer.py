"""Race-engineer decision logic (pure, unit-testable).

Rules are evaluated on each Snapshot. Every message has a priority and a
per-key cooldown so the engineer never talks over itself:

    CRITICAL (0)  engine / safety warnings  -- always first
    WARNING  (1)  fuel & tyre problems
    STRATEGY (2)  gaps, pit window, laps remaining
    INFO     (3)  lap times and routine reports (only at the start/finish line)

Fuel-per-lap is learned from the fuel drop between lap crossings
(exponential moving average), not from the instantaneous FuelUsePerHour.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .advice import AdviceEngine
from .corners import CornerMapper
from .history import HistoryStore
from .personal import (briefing_text, find_session, focus_corners,
                       ledger_coast_baseline, ledger_long_coast_count,
                       load_personal_data)
from .presets import load_presets, match_preset
from .sectors import SectorTracker
from .telemetry import CORNER_JA, Snapshot

# SessionFlags (irsdk_Flags) bits used for flag calls (v4).
FLAG_CHECKERED = 0x00000001
FLAG_WHITE = 0x00000002
FLAG_GREEN = 0x00000004
FLAG_YELLOW = 0x00000008
FLAG_RED = 0x00000010
FLAG_BLUE = 0x00000020
FLAG_DEBRIS = 0x00000040
FLAG_YELLOW_WAVING = 0x00000100
FLAG_CAUTION = 0x00004000
FLAG_CAUTION_WAVING = 0x00008000
FLAG_BLACK = 0x00010000
FLAG_DISQUALIFY = 0x00020000
FLAG_REPAIR = 0x00100000
FLAG_ANY_YELLOW = FLAG_YELLOW | FLAG_YELLOW_WAVING | FLAG_CAUTION | FLAG_CAUTION_WAVING

CRITICAL, WARNING, STRATEGY, INFO = 0, 1, 2, 3

# EngineWarnings fault bits only: water temp, fuel pressure, oil pressure,
# engine stalled, oil temp. Excludes pit limiter (0x10) and rev limiter (0x20).
ENGINE_FAULT_MASK = 0x01 | 0x02 | 0x04 | 0x08 | 0x40
ENGINE_WARN_SUSTAIN_S = 2.0  # fault must persist this long before the call

# dcMGUKDeployMode -> spoken name (W13 mapping confirmed by the user on
# the real car, 2026-11-23). Values outside this map are called by number.
ERS_MODE_NAMES = {0: "予選モード", 1: "アタックモード",
                  2: "バランスモード", 3: "ビルドモード"}


@dataclass
class Message:
    priority: int
    key: str
    text: str


DEFAULT_CONFIG = {
    "tire_temp_warn_c": 118.0,     # mean carcass temp per corner
    "tire_temp_critical_c": 128.0,
    "tire_wear_warn": 0.60,        # fraction remaining (1.0 = new tyre)
    "fuel_warn_laps": 3.0,         # warn when fuel covers <= this many laps
    "fuel_critical_laps": 1.6,
    "water_temp_warn_c": 118.0,
    "gap_report_min_change_s": 0.4,
    "gap_behind_close_s": 1.0,     # car behind within this = pressure call
    # --- pit strategy (v2) ---
    "fuel_reserve_laps": 1.0,      # keep this many laps of fuel as reserve at the finish
    "tire_change_wear": 0.45,      # recommend a tyre change at a stop at/below this remaining
    "pit_window_laps": 2.0,        # "pit within N laps" call when the deadline is this close
    "advice_enabled": False,       # v3 advice edition: --advice turns this on
    # --- v7 personal coaching (TrackThirtyTwo ledger) ---
    "coast_warn_s": 1.2,           # coasting blank that earns a call (per-car
                                   # presets in cars.json override this)
    "power_delay_warn_s": 2.5,     # throttle still shut this long after the
                                   # steering unwinds -> late-power call
    "personal_data_enabled": True, # session briefing + ledger comparison
    "personal_data_file": None,    # default: personal_data.json next to main.py
    "corner_mapping_enabled": True,  # Phase 2: corner position mapping
    "calibration_file": None,      # default: corners_calibration.json
    "calibrate_corners": False,    # --calibrate: record a calibration lap
    # --- v5 extras ---
    "live_delta_enabled": True,    # sector delta vs best, called mid-lap
    "pit_assist_enabled": True,    # pit-road entry / limiter / speed calls
    "history_enabled": True,       # persist learning per car @ track
    "history_file": None,          # default: history.json next to main.py
    "cooldowns_s": {
        "tire_temp": 90, "tire_wear": 180, "fuel_warn": 120,
        "fuel_critical": 45, "water_temp": 60, "gap_behind_close": 60,
        "gap_report": 1, "lap_report": 1, "laps_remain": 1,
        "pit_plan": 300, "pit_now": 120, "no_pit_needed": 10 ** 9,
        "tire_change": 300, "advice": 1,
        "flag_yellow": 120, "flag_caution": 120, "flag_blue": 120,
        "flag_black": 600, "flag_disqualify": 600, "flag_red": 600,
        "flag_white": 600, "flag_checkered": 600, "flag_green": 120,
        "flag_debris": 180, "flag_repair": 300, "incident": 30,
        "car_preset": 10 ** 9,
        "delta_sector": 1, "pit_speed": 20, "pit_limiter": 120,
        "pit_road": 120, "pit_exit": 120, "ers_low": 180, "ers_mode": 5,
        "ers_recharge": 5, "history_loaded": 10 ** 9,
        "setup_bb": 3, "setup_diff": 3, "setup_eb": 3,
        "drs_zone": 10, "drs_open": 10, "track_temp": 300,
        "tire_compound": 10 ** 9, "tire_compound_change": 60,
        "briefing": 10 ** 9, "coast_warn": 1, "power_delay": 1,
        "corner_precall": 1, "corner_calibration": 10 ** 9,
    },
}


def format_lap_time(seconds: float) -> str:
    if not seconds or seconds <= 0:
        return "---"
    m = int(seconds // 60)
    s = seconds - m * 60
    return f"{m}分{s:04.1f}秒"


class RaceEngineer:
    def __init__(self, config: dict | None = None):
        self.cfg = dict(DEFAULT_CONFIG)
        if config:
            self.cfg.update({k: v for k, v in config.items() if k != "cooldowns_s"})
            if "cooldowns_s" in config:
                merged = dict(DEFAULT_CONFIG["cooldowns_s"])
                merged.update(config["cooldowns_s"])
                self.cfg["cooldowns_s"] = merged
        self._last_sent: dict[str, float] = {}
        self._last_lap_completed = -1
        self._fuel_at_lap_start: float | None = None
        self.fuel_per_lap_l: float | None = None   # learned, litres/lap
        self._last_gap_ahead: float | None = None
        self._announced_start = False
        self._engine_warn_since: float | None = None
        # v4: sectors are tracked always (Q&A uses them too); the advice
        # engine shares the same tracker. Car presets apply once per car.
        self.sectors = SectorTracker()
        self._presets = load_presets()
        self._preset_done = False
        self.preset_name: str | None = None
        self._prev_flags = 0
        self._last_incidents: int | None = None
        self.advice = (AdviceEngine(sectors=self.sectors)
                       if self.cfg.get("advice_enabled") else None)
        # v5: persistence, lap records for the post-run report, pit assist.
        self.history: HistoryStore | None = None
        if self.cfg.get("history_enabled"):
            hpath = self.cfg.get("history_file") or str(
                Path(__file__).resolve().parent.parent / "history.json")
            self.history = HistoryStore(hpath)
        self._history_done = False
        self.lap_records: list[dict] = []
        self._last_fuel_used: float | None = None
        self._wear_start: dict | None = None
        self._wear_last: dict = {}
        self._incidents_start: int | None = None
        self._car_seen = ""
        self._track_seen = ""
        self._prev_on_pit_road = False
        self._pit_no_limiter_since: float | None = None
        self._ers_seen = False
        self._ers_mode_prev: int | None = None
        self._recharge_prev: bool | None = None
        # v6: in-car setup changes, DRS, track temperature, compound,
        # and the previous session's best for the report comparison.
        self._setup_prev: dict[str, float] = {}
        self.setup_changes: list[tuple[int, str]] = []
        self._drs_prev: int | None = None
        self._track_temp_first: float | None = None
        self._track_temp_base: float | None = None
        self._track_temp_last: float | None = None
        self._compound_name_prev: str = ""
        self._prev_best_lap: float | None = None
        # v7: personal ledger data, session briefing, corner mapping.
        self.personal: dict | None = None
        if self.cfg.get("personal_data_enabled"):
            try:
                self.personal = load_personal_data(self.cfg.get("personal_data_file"))
            except Exception:
                self.personal = None
        self._personal_session: dict | None = None
        self._briefing_done = False
        self.mapper: CornerMapper | None = None
        if self.cfg.get("corner_mapping_enabled"):
            try:
                self.mapper = CornerMapper(self.cfg.get("calibration_file"))
            except Exception:
                self.mapper = None
        self._mapper_done = False
        self._calibrated = False

    # -- helpers ---------------------------------------------------------
    def _ready(self, key: str, now: float) -> bool:
        cd = self.cfg["cooldowns_s"].get(key, 60)
        return now - self._last_sent.get(key, -1e18) >= cd

    def _emit(self, out, priority, key, text, now):
        if self._ready(key, now):
            self._last_sent[key] = now
            out.append(Message(priority, key, text))

    def fuel_laps_remaining(self, snap: Snapshot) -> float | None:
        if self.fuel_per_lap_l and self.fuel_per_lap_l > 0:
            return snap.fuel_level_l / self.fuel_per_lap_l
        return None

    # -- pit strategy (v2) -------------------------------------------------
    def pit_plan(self, snap: Snapshot) -> dict:
        """Fuel/tyre pit plan from the learned per-lap consumption.

        Returns a dict with:
          known            False until fuel-per-lap and laps-remaining are known
          needs_pit        fuel (incl. reserve) is not enough to finish
          add_litres       fuel to add at the stop (rounded up), 0 if none
          laps_until_pit   laps you can still run before you MUST pit
                           (fuel laps minus the reserve); None if no pit needed
          tire_change      a tyre change is recommended at the stop
          worst_tire       (corner, remaining fraction) of the most worn tyre
        """
        plan = {"known": False, "needs_pit": False, "add_litres": 0.0,
                "laps_until_pit": None, "tire_change": False, "worst_tire": None}
        if snap.tire_wear:
            worst = min(snap.tire_wear.items(), key=lambda kv: kv[1])
            plan["worst_tire"] = worst
            plan["tire_change"] = worst[1] <= self.cfg["tire_change_wear"]
        # Timed / practice / unlimited sessions report a huge or non-finite
        # laps-remaining (e.g. 32767). There is no finish to plan fuel for,
        # so treat those as unknown instead of computing a nonsense plan.
        import math
        if (not self.fuel_per_lap_l or snap.laps_remain < 0
                or not math.isfinite(snap.laps_remain) or snap.laps_remain > 1000):
            return plan
        plan["known"] = True
        reserve_l = self.cfg["fuel_reserve_laps"] * self.fuel_per_lap_l
        needed_l = snap.laps_remain * self.fuel_per_lap_l + reserve_l
        shortfall = needed_l - snap.fuel_level_l
        if shortfall > 0:
            import math
            plan["needs_pit"] = True
            plan["add_litres"] = float(math.ceil(shortfall))
            laps_of_fuel = snap.fuel_level_l / self.fuel_per_lap_l
            plan["laps_until_pit"] = max(0.0, laps_of_fuel - self.cfg["fuel_reserve_laps"])
        return plan

    def _pit_messages(self, snap: Snapshot, out: list[Message], now: float):
        plan = self.pit_plan(snap)
        if not plan["known"]:
            # Tyre-only recommendation can still be made at a crossing.
            if plan["tire_change"] and plan["worst_tire"]:
                corner, wear = plan["worst_tire"]
                self._emit(out, STRATEGY, "tire_change",
                           f"ピット戦略。{CORNER_JA.get(corner, corner)}タイヤの残りが{wear * 100:.0f}パーセント。"
                           "次にピットに入るならタイヤ交換を推奨するよ。", now)
            return
        if not plan["needs_pit"]:
            self._emit(out, STRATEGY, "no_pit_needed",
                       "ピット戦略。燃料はフィニッシュまで足りる計算。ノーピットでいけるよ。", now)
            return
        tire_note = ""
        if plan["tire_change"] and plan["worst_tire"]:
            corner, wear = plan["worst_tire"]
            tire_note = f"ついでにタイヤ交換も推奨。{CORNER_JA.get(corner, corner)}の残りが{wear * 100:.0f}パーセント。"
        if plan["laps_until_pit"] is not None and plan["laps_until_pit"] <= self.cfg["pit_window_laps"]:
            self._emit(out, WARNING, "pit_now",
                       f"ピットウィンドウ。あと{plan['laps_until_pit']:.1f}周以内にピットインして。"
                       f"給油は{plan['add_litres']:.0f}リットル必要。{tire_note}", now)
        else:
            self._emit(out, STRATEGY, "pit_plan",
                       f"ピット戦略。このままでは燃料が足りない。あと{plan['laps_until_pit']:.1f}周走れる。"
                       f"ピットで{plan['add_litres']:.0f}リットル給油が必要。{tire_note}", now)

    # -- car presets (v4) --------------------------------------------------
    def _apply_preset(self, snap: Snapshot, out: list[Message], now: float):
        if self._preset_done or not snap.car_name:
            return
        self._preset_done = True
        preset = match_preset(snap.car_name, self._presets)
        if not preset:
            return
        self.cfg.update(preset["overrides"])
        self.preset_name = preset["name"]
        self._emit(out, INFO, "car_preset",
                   f"車種プリセット「{preset['name']}」を適用したよ。", now)

    # -- flags & incidents (v4) ---------------------------------------------
    def _flag_messages(self, snap: Snapshot, out: list[Message], now: float):
        flags = snap.session_flags
        prev = self._prev_flags
        self._prev_flags = flags
        rising = flags & ~prev

        if rising & FLAG_DISQUALIFY:
            self._emit(out, CRITICAL, "flag_disqualify",
                       "失格フラッグが出ている。セッションの指示を確認して。", now)
        if rising & FLAG_BLACK:
            self._emit(out, CRITICAL, "flag_black",
                       "ブラックフラッグ。ペナルティだよ。ピットインの指示を確認して。", now)
        if rising & FLAG_RED:
            self._emit(out, CRITICAL, "flag_red",
                       "レッドフラッグ。レース中断だよ。慎重に止まって。", now)
        if rising & (FLAG_CAUTION | FLAG_CAUTION_WAVING):
            self._emit(out, WARNING, "flag_caution",
                       "フルコースコーション。全体がスローダウンだよ。追い越しは禁止。", now)
        elif rising & (FLAG_YELLOW | FLAG_YELLOW_WAVING):
            self._emit(out, WARNING, "flag_yellow",
                       "イエローフラッグ。前方で何かあったよ。ペースを落として注意して。", now)
        if rising & FLAG_REPAIR:
            self._emit(out, WARNING, "flag_repair",
                       "ミートボールフラッグ。車両修復の指示が出ている。ピットインを検討して。", now)
        if rising & FLAG_DEBRIS:
            self._emit(out, WARNING, "flag_debris",
                       "デブリフラッグ。前方に破片があるかもしれない。注意して。", now)
        if rising & FLAG_BLUE:
            self._emit(out, INFO, "flag_blue",
                       "ブルーフラッグ。後ろから速い車が来ている。無理にブロックしないで。", now)
        if rising & FLAG_WHITE:
            self._emit(out, INFO, "flag_white",
                       "ホワイトフラッグ。ファイナルラップだよ。", now)
        if rising & FLAG_CHECKERED:
            self._emit(out, INFO, "flag_checkered",
                       "チェッカーフラッグ。お疲れさま、レース終了だよ。", now)
        if (rising & FLAG_GREEN) and (prev & FLAG_ANY_YELLOW):
            self._emit(out, INFO, "flag_green",
                       "グリーンフラッグ。再開だよ。", now)

        # Incident points: first sighting is the silent baseline.
        if snap.incident_count >= 0:
            if self._last_incidents is None:
                self._last_incidents = snap.incident_count
                self._incidents_start = snap.incident_count
            elif snap.incident_count > self._last_incidents:
                self._last_incidents = snap.incident_count
                self._emit(out, INFO, "incident",
                           f"インシデントが記録されたよ。現在{snap.incident_count}ポイント。", now)

    # -- history / persistence (v5) -----------------------------------------
    def _history_load(self, snap: Snapshot, out: list[Message], now: float):
        """Seed learned values from previous sessions of this car @ track."""
        if self._history_done or self.history is None or not snap.car_name:
            return
        self._history_done = True
        try:
            self.history.mark_session(snap.car_name, snap.track_name)
            rec = self.history.get(snap.car_name, snap.track_name)
        except Exception:
            return
        if not rec:
            return
        if rec.get("best_lap_s"):
            try:
                self._prev_best_lap = float(rec["best_lap_s"])
            except (TypeError, ValueError):
                pass
        seeded = False
        if self.fuel_per_lap_l is None and rec.get("fuel_per_lap_l"):
            try:
                self.fuel_per_lap_l = float(rec["fuel_per_lap_l"])
                seeded = True
            except (TypeError, ValueError):
                pass
        if rec.get("best_sectors"):
            self.sectors.seed_best(rec["best_sectors"])
            seeded = seeded or self.sectors.best_sectors is not None
        if seeded:
            where = snap.track_name or "このコース"
            self._emit(out, INFO, "history_loaded",
                       f"前回の学習データを読み込んだよ。{where}での燃料消費とベストセクターは、最初から使えるよ。", now)

    def _history_save(self, snap: Snapshot):
        if self.history is None or not snap.car_name:
            return
        try:
            self.history.update(
                snap.car_name, snap.track_name,
                fuel_per_lap_l=self.fuel_per_lap_l,
                best_sectors=self.sectors.best_sectors,
                best_lap_s=snap.best_lap_time if snap.best_lap_time > 0 else None)
        except Exception:
            pass

    # -- personal ledger: briefing & corner mapping (v7) ----------------------
    def personal_briefing(self, snap: Snapshot) -> str | None:
        """Briefing text for this car @ track from the ledger, or None.

        Used by the automatic session-start briefing and by Q&A
        ('今日の重点は？'). No matching record -> None (stay silent).
        """
        if self.personal is None:
            return None
        session = self._personal_session
        if session is None:
            session = find_session(self.personal, snap.track_name, snap.car_name)
            if session is not None:
                self._personal_session = session
        return briefing_text(session)

    def _briefing(self, snap: Snapshot, out: list[Message], now: float):
        """Automatic session-start briefing (user decision: automatic).

        Fires once, as soon as car and track names are known. When the
        ledger has no record for the combination, nothing is said.
        Also arms the corner mapper (Phase 2) for this track.
        """
        if not self._mapper_done and snap.car_name and snap.track_name:
            self._mapper_done = True
            if self.mapper is not None:
                focus = [c.get("name", "")
                         for c in focus_corners(self._personal_session, 2)]
                try:
                    self.mapper.set_session(snap.track_name, focus)
                except Exception:
                    pass
        if self._briefing_done:
            return
        if not snap.car_name or not snap.track_name:
            return
        self._briefing_done = True
        try:
            text = self.personal_briefing(snap)
        except Exception:
            text = None
        if text:
            self._emit(out, INFO, "briefing", text, now)
            # Focus corners may only become known now; re-arm the mapper.
            if self.mapper is not None and self._personal_session is not None:
                focus = [c.get("name", "")
                         for c in focus_corners(self._personal_session, 2)]
                try:
                    self.mapper.set_session(snap.track_name, focus)
                except Exception:
                    pass

    def _corner_mapping(self, snap: Snapshot, out: list[Message], now: float):
        """Phase 2: calibration recording, or focus-corner pre-calls."""
        if self.mapper is None or not snap.on_track:
            return
        if self.cfg.get("calibrate_corners"):
            if self._calibrated or self._personal_session is None:
                return
            names = self._personal_session.get("corner_order") or []
            if not names:
                return
            try:
                result = self.mapper.calibration_feed(
                    snap, names, snap.track_name, snap.car_name)
            except Exception:
                return
            if result:
                self._calibrated = True
                try:
                    self.mapper.save_entry(result["track"], result["car"],
                                           result["corners"])
                    self.mapper.set_session(
                        snap.track_name,
                        [c.get("name", "") for c in
                         focus_corners(self._personal_session, 2)])
                except Exception:
                    pass
                self._emit(out, INFO, "corner_calibration",
                           f"コーナーの位置合わせを保存したよ。"
                           f"{len(result['corners'])}か所のコーナーを対応付けた。", now)
            return
        if not self.mapper.active:
            return
        try:
            events = self.mapper.collect(snap)
        except Exception:
            return
        if self.advice is None:
            return   # measurement still ran; pre-calls are advice-edition only
        for key, text in events:
            self._emit(out, INFO, key, text, now)

    # -- pit lane assist (v5) -------------------------------------------------
    def _pit_assist(self, snap: Snapshot, out: list[Message], now: float):
        was = self._prev_on_pit_road
        self._prev_on_pit_road = snap.on_pit_road
        if not self.cfg.get("pit_assist_enabled"):
            return
        if snap.on_pit_road and not was:
            self._emit(out, INFO, "pit_road", "ピットロードに入ったよ。", now)
        if was and not snap.on_pit_road:
            self._pit_no_limiter_since = None
            self._emit(out, INFO, "pit_exit", "ピットアウト。コースに戻ったよ。", now)
        if not snap.on_pit_road:
            return
        limit = snap.pit_speed_limit_kmh
        if limit and snap.speed_kmh > limit + 3.0:
            self._emit(out, WARNING, "pit_speed",
                       f"ピットロードで速度超過気味。制限{limit:.0f}キロに対して、今{snap.speed_kmh:.0f}キロだよ。", now)
        # EngineWarnings bit 0x10 = pit speed limiter active.
        limiter_on = bool(snap.engine_warnings & 0x10)
        if not limiter_on and snap.speed_kmh > 25.0:
            if self._pit_no_limiter_since is None:
                self._pit_no_limiter_since = now
            elif now - self._pit_no_limiter_since >= 3.0:
                self._emit(out, INFO, "pit_limiter",
                           "ピットリミッターが入っていないみたい。ボタンと速度を確認して。", now)
        else:
            self._pit_no_limiter_since = None

    # -- in-car setup change calls (v6) ---------------------------------------
    def _setup_calls(self, snap: Snapshot, out: list[Message], now: float):
        """Confirm in-car adjustments aloud and record them for the report.

        First sighting of each setting is the silent baseline. Every real
        change is written to setup_changes even when the voice call is
        still cooling down, so the report history stays complete.
        """
        checks = [
            ("brake_bias", snap.brake_bias, "setup_bb", 0.05,
             lambda v: f"ブレーキバイアス、{v:.1f}パーセントにしたよ。"),
            ("diff_entry", snap.diff_entry, "setup_diff", 0.001,
             lambda v: f"デフ（エントリー）、{v:g}にしたよ。"),
            ("diff_middle", snap.diff_middle, "setup_diff", 0.001,
             lambda v: f"デフ（ミドル）、{v:g}にしたよ。"),
            ("diff_exit", snap.diff_exit, "setup_diff", 0.001,
             lambda v: f"デフ（エグジット）、{v:g}にしたよ。"),
            ("engine_braking", snap.engine_braking, "setup_eb", 0.001,
             lambda v: f"エンジンブレーキ、{v:g}にしたよ。"),
        ]
        for attr, val, key, eps, fmt in checks:
            if val is None:
                continue
            prev = self._setup_prev.get(attr)
            self._setup_prev[attr] = val
            if prev is None or abs(val - prev) < eps:
                continue
            text = fmt(val)
            self.setup_changes.append((snap.lap_completed, text))
            self._emit(out, INFO, key, text, now)

    # -- DRS calls (v6) ---------------------------------------------------------
    def _drs_calls(self, snap: Snapshot, out: list[Message], now: float):
        # DRS_Status (SDK): 0 inactive, 1 available in next zone,
        # 2 available and in a DRS zone, 3 active.
        if snap.drs_status is None:
            return
        prev = self._drs_prev
        self._drs_prev = snap.drs_status
        if prev is None or snap.drs_status == prev:
            return
        if snap.drs_status == 2:
            self._emit(out, INFO, "drs_zone",
                       "DRSゾーンに入ったよ。DRSが使える。", now)
        elif snap.drs_status == 3:
            self._emit(out, INFO, "drs_open", "DRS、開いたよ。", now)

    # -- track temperature calls (v6) -------------------------------------------
    def _track_temp_calls(self, snap: Snapshot, out: list[Message], now: float):
        if snap.track_temp_c is None:
            return
        if self._track_temp_first is None:
            self._track_temp_first = snap.track_temp_c
            self._track_temp_base = snap.track_temp_c
        self._track_temp_last = snap.track_temp_c
        d = snap.track_temp_c - self._track_temp_base
        if abs(d) >= 3.0:
            self._track_temp_base = snap.track_temp_c
            direction = "上がった" if d > 0 else "下がった"
            self._emit(out, INFO, "track_temp",
                       f"路面温度が{snap.track_temp_c:.0f}度に{direction}よ。"
                       "グリップ感が変わるかもしれない。", now)

    # -- tire compound calls (v6) -------------------------------------------------
    def _compound_call(self, snap: Snapshot, out: list[Message], now: float):
        name = snap.tire_compound_name
        if not name:
            return
        if not self._compound_name_prev:
            self._compound_name_prev = name
            self._emit(out, INFO, "tire_compound",
                       f"装着中のタイヤは{name}コンパウンドだよ。", now)
        elif name != self._compound_name_prev:
            self._compound_name_prev = name
            self._emit(out, INFO, "tire_compound_change",
                       f"タイヤが{name}コンパウンドに変わったよ。", now)

    # -- post-run report (v5) -------------------------------------------------
    def build_report(self) -> tuple[str, str]:
        """(full report text, one-line spoken summary) for session end."""
        times = [r["time"] for r in self.lap_records if r.get("time")]
        if not times and self.sectors.valid_laps == 0:
            return "", ""
        lines = ["=== 走行レポート ==="]
        car = self._car_seen or "不明な車"
        track = self._track_seen or "不明なコース"
        lines.append(f"車: {car}")
        lines.append(f"コース: {track}")
        lines.append(f"完了ラップ: {len(times)}周（セクター有効 {self.sectors.valid_laps}周）")
        summary_bits = []
        if times:
            best = min(times)
            avg = sum(times) / len(times)
            spread = max(times) - min(times)
            lines.append(f"ベストラップ: {format_lap_time(best)}")
            lines.append(f"平均ラップ: {format_lap_time(avg)}")
            lines.append(f"タイムのばらつき: 最大{spread:.1f}秒")
            summary_bits.append(f"今日のベストは{format_lap_time(best)}")
        if times and self._prev_best_lap:
            sess_best = min(times)
            diff = sess_best - self._prev_best_lap
            lines.append(f"前回までのベスト: {format_lap_time(self._prev_best_lap)}"
                         f" → 今回 {format_lap_time(sess_best)}（{diff:+.1f}秒）")
            if diff <= -0.05:
                summary_bits.append(f"前回より{-diff:.1f}秒速くなったよ")
        weakest_txt = ""
        hist = self.sectors.lap_history
        if self.sectors.best_sectors and len(hist) >= 2:
            n = len(self.sectors.best_sectors)
            losses = []
            for i in range(n):
                avg_i = sum(lap[i] for lap in hist) / len(hist)
                losses.append(avg_i - self.sectors.best_sectors[i])
            wi = max(range(n), key=lambda i: losses[i])
            if losses[wi] > 0.1:
                weakest_txt = (f"一番ロスしていたのはセクター{wi + 1}"
                               f"（平均{losses[wi]:.1f}秒）")
                lines.append(f"セクター分析: {weakest_txt}")
                summary_bits.append(f"一番ロスしていたのはセクター{wi + 1}で、平均{losses[wi]:.1f}秒")
            theo = self.sectors.theoretical_best()
            if theo:
                lines.append(f"理論ベスト（ベストセクター合算）: {format_lap_time(theo)}")
        if self.fuel_per_lap_l:
            lines.append(f"燃料消費: 1周あたり{self.fuel_per_lap_l:.2f}リットル")
        if self._incidents_start is not None and self._last_incidents is not None:
            gained = self._last_incidents - self._incidents_start
            lines.append(f"インシデント: {self._incidents_start} → {self._last_incidents}"
                         f"（このセッションで+{gained}）")
        if self._wear_start and self._wear_last:
            worst_c = min(self._wear_last, key=lambda c: self._wear_last[c])
            start_v = self._wear_start.get(worst_c)
            if start_v is not None:
                lines.append(f"タイヤ摩耗（{CORNER_JA.get(worst_c, worst_c)}）: "
                             f"{start_v * 100:.0f}% → {self._wear_last[worst_c] * 100:.0f}%")
        if self._compound_name_prev:
            lines.append(f"タイヤ: {self._compound_name_prev}コンパウンド")
        if self._track_temp_first is not None and self._track_temp_last is not None:
            lines.append(f"路面温度: {self._track_temp_first:.0f}度 → {self._track_temp_last:.0f}度")
        if self.setup_changes:
            lines.append("セッティング変更履歴:")
            for lap_no, text in self.setup_changes[:15]:
                lines.append(f"  ラップ{lap_no}: {text}")
        if self._ers_seen:
            lines.append("ERS: バッテリー残量データを取得できた")
        # v7: comparison against the TrackThirtyTwo ledger record.
        if self._personal_session is not None:
            ps = self._personal_session
            lines.append("--- 台帳（TrackThirtyTwo）との比較 ---")
            ledger_best = ps.get("best_lap_s")
            if times and ledger_best:
                try:
                    sess_best = min(times)
                    diff = sess_best - float(ledger_best)
                    lines.append(f"ベストラップ: 台帳 {format_lap_time(float(ledger_best))}"
                                 f" → 今回 {format_lap_time(sess_best)}（{diff:+.1f}秒）")
                    if diff <= -0.05:
                        summary_bits.append(f"台帳のベストより{-diff:.1f}秒速くなったよ")
                except (TypeError, ValueError):
                    pass
            baseline = ledger_coast_baseline(ps)
            coast = self.advice.coast_summary() if self.advice is not None else None
            if baseline is not None and coast is not None:
                base_total, _ = baseline
                threshold = float(self.cfg.get("coast_warn_s", 1.2))
                base_long = ledger_long_coast_count(ps, threshold)
                avg_total = coast["avg_coast_total_s"]
                avg_long = coast["avg_long_coast"]
                lines.append(f"ペダルの空白（1ラップ平均）: 台帳 {base_total:.1f}秒"
                             f" → 今回 {avg_total:.1f}秒")
                lines.append(f"長い空白の回数（1ラップ平均）: 台帳 {base_long}回"
                             f" → 今回 {avg_long:.1f}回")
                if base_total - avg_total >= 0.5:
                    summary_bits.append("ペダルの空白が前回データより減ってきたよ")
            # Phase 2: per-corner comparison on this session's best lap,
            # when a corner calibration was active.
            if (self.mapper is not None and self.mapper.active and times
                    and self.lap_records):
                best_rec = min((r for r in self.lap_records if r.get("time")),
                               key=lambda r: r["time"], default=None)
                if best_rec is not None:
                    # Mapper samples are keyed by lap_completed DURING the
                    # lap, which is one less than the lap number the
                    # crossing records for that same lap.
                    measured = (self.mapper.corner_coast_for_lap(best_rec["lap"] - 1)
                                or self.mapper.corner_coast_for_lap(best_rec["lap"]))
                    ledger_by_name = {c.get("name"): c.get("coasting_s")
                                      for c in ps.get("corners") or []
                                      if isinstance(c, dict)}
                    for corner in focus_corners(ps, 2):
                        name = corner.get("name", "")
                        before = ledger_by_name.get(name)
                        after = measured.get(name)
                        if before is not None and after is not None:
                            lines.append(f"{name}の空白: 台帳 {float(before):.1f}秒"
                                         f" → 今回 {after:.1f}秒（{after - float(before):+.1f}秒）")
        text = "\n".join(lines)
        summary = ""
        if summary_bits:
            summary = "お疲れさま。" + "。".join(summary_bits) + "。詳しくはレポートファイルを見てね。"
        return text, summary

    # -- main evaluation ---------------------------------------------------
    def evaluate(self, snap: Snapshot) -> list[Message]:
        out: list[Message] = []
        if not snap.is_connected:
            return out
        now = snap.timestamp

        if snap.on_track and not self._announced_start:
            self._announced_start = True
            out.append(Message(INFO, "start", "レースエンジニア、無線チェック。走行を開始したよ。"))

        # Sector tracker is fed FIRST so its transition events (live
        # delta, v5) are captured here; the advice engine's own feed of
        # the same tracker then sees no duplicate transitions.
        sector_events: list[tuple] = []
        if snap.on_track:
            sector_events = self.sectors.collect(snap)
            self._apply_preset(snap, out, now)
            self._history_load(snap, out, now)
            self._briefing(snap, out, now)   # v7: automatic ledger briefing
            if snap.car_name:
                self._car_seen = snap.car_name
            if snap.track_name:
                self._track_seen = snap.track_name
            if snap.tire_wear:
                if self._wear_start is None:
                    self._wear_start = dict(snap.tire_wear)
                self._wear_last = dict(snap.tire_wear)

        if self.advice is not None and snap.on_track:
            self.advice.collect(snap)
            # v7 feature A: real-time coasting / late-power coaching.
            # Failures here must never affect the standard calls.
            try:
                for key, text in self.advice.realtime_messages(snap, self):
                    self._emit(out, INFO, key, text, now)
            except Exception as exc:
                print(f"[engineer] coaching error (ignored): {exc}", flush=True)

        # v7 Phase 2: corner position mapping (calibration / pre-calls).
        if snap.on_track:
            try:
                self._corner_mapping(snap, out, now)
            except Exception as exc:
                print(f"[engineer] corner mapping error (ignored): {exc}", flush=True)

        # Live delta (v5): at each sector boundary, this lap's cumulative
        # time vs the best-sector cumulative time.
        if snap.on_track and self.cfg.get("live_delta_enabled"):
            for ev in sector_events:
                if ev and ev[0] == "delta":
                    _, sector_no, delta = ev
                    if abs(delta) >= 0.05:
                        if delta < 0:
                            text = f"セクター{sector_no}通過。ベストより{-delta:.1f}秒速いペース。"
                        else:
                            text = f"セクター{sector_no}通過。ベストより{delta:.1f}秒遅いペース。"
                        self._emit(out, STRATEGY, "delta_sector", text, now)

        # Lap crossing: learn fuel use, report lap time / gaps / laps left.
        # Crossings seen while NOT on track (garage, replay, session change)
        # only update the tracking baseline -- they must not produce a
        # report for a lap the driver did not just drive.
        if snap.lap_completed != self._last_lap_completed and snap.lap_completed > 0:
            if snap.on_track:
                self._on_lap_crossing(snap, out, now)
            else:
                self._fuel_at_lap_start = snap.fuel_level_l
        self._last_lap_completed = snap.lap_completed

        if not snap.on_track:
            return sorted(out, key=lambda m: m.priority)

        # Flags & incidents (v4): edge-triggered calls.
        self._flag_messages(snap, out, now)

        # CRITICAL: engine
        if snap.water_temp_c >= self.cfg["water_temp_warn_c"]:
            self._emit(out, CRITICAL, "water_temp",
                       f"警告、水温が{ snap.water_temp_c:.0f}度まで上がっている。冷却を優先して。", now)
        # EngineWarnings is a bitfield, and two of its bits are NOT faults:
        # pit speed limiter (0x10) and rev limiter (0x20) are on all the
        # time in the pits / at the redline. Warn only on the fault bits
        # (water temp 0x01, fuel pressure 0x02, oil pressure 0x04, engine
        # stalled 0x08, oil temp 0x40), only with the engine running, and
        # only when they persist -- real-machine logs showed a warning call
        # right at session start from the limiter bits.
        fault = snap.engine_warnings & ENGINE_FAULT_MASK
        if fault and snap.rpm >= 1000:
            if self._engine_warn_since is None:
                self._engine_warn_since = now
            elif now - self._engine_warn_since >= ENGINE_WARN_SUSTAIN_S:
                self._emit(out, CRITICAL, "engine_warning",
                           "エンジン警告が出ている。ダッシュボードを確認して。", now)
        else:
            self._engine_warn_since = None

        # WARNING: tyres
        for corner, temp in snap.tire_temp_c.items():
            name = CORNER_JA.get(corner, corner)
            if temp >= self.cfg["tire_temp_critical_c"]:
                self._emit(out, CRITICAL, "tire_temp",
                           f"{name}タイヤが{temp:.0f}度と危険な温度。ペースを落として冷やして。", now)
            elif temp >= self.cfg["tire_temp_warn_c"]:
                self._emit(out, WARNING, "tire_temp",
                           f"{name}タイヤが熱い、{temp:.0f}度。そのコーナーへの負荷を少し抑えて。", now)
        for corner, wear in snap.tire_wear.items():
            if wear <= self.cfg["tire_wear_warn"]:
                name = CORNER_JA.get(corner, corner)
                self._emit(out, WARNING, "tire_wear",
                           f"{name}タイヤの残りが{wear * 100:.0f}パーセント。摩耗が進んでいるよ。", now)

        # WARNING: fuel
        laps_of_fuel = self.fuel_laps_remaining(snap)
        if laps_of_fuel is not None:
            if laps_of_fuel <= self.cfg["fuel_critical_laps"]:
                self._emit(out, WARNING, "fuel_critical",
                           f"燃料が厳しい。あと{laps_of_fuel:.1f}周分しかない。ピットインを検討して。", now)
            elif laps_of_fuel <= self.cfg["fuel_warn_laps"]:
                self._emit(out, WARNING, "fuel_warn",
                           f"燃料はあと{laps_of_fuel:.1f}周分。セーブ走行を始めるか判断して。", now)

        # STRATEGY: pressure from behind
        if snap.gap_behind_s is not None and snap.gap_behind_s <= self.cfg["gap_behind_close_s"]:
            self._emit(out, STRATEGY, "gap_behind_close",
                       f"後ろが{snap.gap_behind_s:.1f}秒まで迫っている。ディフェンスラインを意識して。", now)

        # Pit lane assist (v5) and ERS battery (v5, only when the sim
        # actually exposes a state-of-charge variable for this car).
        self._pit_assist(snap, out, now)
        # v6: in-car setup confirmations, DRS, track temperature, compound.
        self._setup_calls(snap, out, now)
        self._drs_calls(snap, out, now)
        self._track_temp_calls(snap, out, now)
        self._compound_call(snap, out, now)
        if snap.ers_soc is not None:
            self._ers_seen = True
            if snap.ers_soc <= 0.15:
                self._emit(out, WARNING, "ers_low",
                           f"ERSのバッテリーが残り{snap.ers_soc * 100:.0f}パーセント。"
                           "デプロイが弱くなるよ。回生を意識して。", now)
        # Deploy mode changes (dcMGUKDeployMode): first sighting is the
        # silent baseline; later changes are called out BY NAME using the
        # number->name mapping the user confirmed on the real W13
        # (2026-11-23): 0=Qual, 1=Attack, 2=Balanced, 3=Build. Any other
        # value (e.g. a possible No Deploy) is still called by number.
        if snap.ers_mode is not None:
            self._ers_seen = True
            if self._ers_mode_prev is None:
                self._ers_mode_prev = snap.ers_mode
            elif snap.ers_mode != self._ers_mode_prev:
                self._ers_mode_prev = snap.ers_mode
                name = ERS_MODE_NAMES.get(snap.ers_mode)
                if name:
                    text = f"ERS、{name}に変わったよ。"
                else:
                    text = f"ERSのデプロイモードが{snap.ers_mode}番に変わったよ。"
                self._emit(out, INFO, "ers_mode", text, now)
        # Recharge on/off (v5.4): on the W13 the separate recharge rotary
        # shows up in dcMGUKRegenGain as a binary 1.0 = on / 0.0 = off
        # (verified on the real car + confirmed by the user, 2026-11-23).
        # Only binary-looking transitions are announced, so cars with a
        # continuous regen-gain setting never trigger false calls.
        if snap.ers_regen_gain is not None:
            v = snap.ers_regen_gain
            if v <= 0.05 or v >= 0.95:
                state = v >= 0.5
                if self._recharge_prev is None:
                    self._recharge_prev = state
                elif state != self._recharge_prev:
                    self._recharge_prev = state
                    self._emit(out, INFO, "ers_recharge",
                               "リチャージ、オンになったよ。" if state
                               else "リチャージ、オフになったよ。", now)

        return sorted(out, key=lambda m: m.priority)

    def _on_lap_crossing(self, snap: Snapshot, out: list[Message], now: float):
        # Learn fuel per lap from the drop since the previous crossing.
        self._last_fuel_used = None
        if self._fuel_at_lap_start is not None:
            used = self._fuel_at_lap_start - snap.fuel_level_l
            if 0.1 < used < 20.0:  # ignore refuels / resets
                self._last_fuel_used = used
                if self.fuel_per_lap_l is None:
                    self.fuel_per_lap_l = used
                else:
                    self.fuel_per_lap_l = 0.6 * self.fuel_per_lap_l + 0.4 * used
        self._fuel_at_lap_start = snap.fuel_level_l

        # v5: record the lap for the post-run report, and persist what
        # has been learned so far (fuel / best sectors / best lap).
        self.lap_records.append({
            "lap": snap.lap_completed,
            "time": snap.last_lap_time if snap.last_lap_time > 0 else None,
            "sectors": (list(self.sectors.last_sectors)
                        if self.sectors.last_lap_valid else None),
            "fuel_used": self._last_fuel_used,
            "incidents": snap.incident_count,
        })
        self._history_save(snap)

        # INFO: lap report (time, position, gaps, laps/fuel remaining)
        parts = []
        if snap.last_lap_time > 0:
            parts.append(f"ラップタイム {format_lap_time(snap.last_lap_time)}")
            if snap.best_lap_time > 0:
                delta = snap.last_lap_time - snap.best_lap_time
                if abs(delta) >= 0.05:
                    parts.append(f"ベストと{delta:+.1f}秒差")
        if snap.position:
            parts.append(f"現在{snap.position}位")
        if snap.gap_ahead_s is not None:
            parts.append(f"前とのギャップ{snap.gap_ahead_s:.1f}秒")
        if 0 <= snap.laps_remain <= 1000:
            parts.append(f"残り{snap.laps_remain:.0f}周")
        laps_of_fuel = self.fuel_laps_remaining(snap)
        if laps_of_fuel is not None:
            parts.append(f"燃料あと{laps_of_fuel:.1f}周分")
        if parts:
            self._emit(out, INFO, "lap_report", "。".join(parts) + "。", now)

        # STRATEGY: pit plan is only re-evaluated at the line, where the
        # learned consumption and laps-remaining are freshest.
        # A pit-strategy failure must never take the lap report (already
        # collected in `out`) down with it.
        try:
            self._pit_messages(snap, out, now)
        except Exception as exc:
            print(f"[engineer] pit strategy error (ignored): {exc}", flush=True)

        # ADVICE (v3): at most one piece of advice per lap, after the
        # factual reports. Its own failures must not affect anything else.
        if self.advice is not None:
            try:
                text = self.advice.on_lap_crossing(snap, self)
                if text:
                    self._emit(out, STRATEGY, "advice", text, now)
            except Exception as exc:
                print(f"[engineer] advice error (ignored): {exc}", flush=True)
