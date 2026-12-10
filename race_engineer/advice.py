"""Driving advice (v3 'advice edition').

Collects per-lap aggregates from every telemetry sample while the driver
is on track, then at each lap crossing picks AT MOST ONE piece of advice --
the highest-priority one whose cooldown has expired. One per lap is a
deliberate design rule: advice that talks every lap stops being advice.

Rules (all computed from measured data, in priority order):
  1. tyre heat trend   a corner gained >= 5 C in one lap and is > 110 C
  2. tyre life         projected wear reaches 20% before the finish
  3. fuel save         pit plan says fuel is short -> lift & coast advice
  4. brake + steering  braking while steering a lot on > 30% of braking
                       samples -> finish braking in a straight line
  5. catching / caught gap trend over the lap -> catch ETA or pressure trend
  6. consistency       last 3 valid lap times spread over > 2.0 s
"""
from __future__ import annotations

from .sectors import SectorTracker
from .telemetry import CORNER_JA, Snapshot

ADVICE_COOLDOWN_LAPS = 3

# --- v7 personal coaching -------------------------------------------------
FLAG_CHECKERED_BIT = 0x00000001   # SessionFlags: race finished
PEDAL_EPS = 0.05                  # below this a pedal counts as released
BRAKE_MARK = 0.3                  # brake input that arms a coasting episode
POWER_MARK = 0.2                  # throttle input that ends a coasting episode
MAX_COACH_CALLS_PER_LAP = 2       # user decision: at most 2 advice calls / lap


class CoastTracker:
    """Real-time coasting / late-power detection (v7, feature A).

    Watches the pedals sample by sample. A "blank" (both pedals
    released) only counts when the driver braked shortly before it --
    that is the ledger's 'Stop coasting' pattern. A lift on a straight
    with no braking before it is deliberate (fuel saving etc.) and is
    ignored. Thresholds are per-car (cars.json coast_warn_s), because
    the ledger shows a 'normal' blank is ~0.5 s in an SF23 but ~1.1 s
    in the W13.

    Also detects late power: steering unwinding after its peak while
    the throttle stays shut for longer than power_delay_s (2.5 s).
    """

    def __init__(self):
        self._lap: int | None = None
        self._calls = 0
        self._braked = False
        self._blank_start: float | None = None
        self._blank_braked = False
        self._blank_fired = False
        self._coast_total = 0.0
        self._long_count = 0
        self.lap_stats: dict[int, dict] = {}
        # late-power state
        self._steer_peak = 0.0
        self._unwind_since: float | None = None
        self._power_fired = False

    # -- lap bookkeeping ---------------------------------------------------
    def _rollover(self, lap: int):
        if self._lap is not None:
            self.lap_stats[self._lap] = {
                "coast_total_s": self._coast_total,
                "long_coast_count": self._long_count,
                "calls": self._calls,
            }
        self._lap = lap
        self._calls = 0
        self._coast_total = 0.0
        self._long_count = 0
        self._blank_start = None
        self._blank_fired = False
        self._braked = False
        self._steer_peak = 0.0
        self._unwind_since = None
        self._power_fired = False

    def current_stats(self) -> dict:
        return {"coast_total_s": self._coast_total,
                "long_coast_count": self._long_count,
                "calls": self._calls}

    def summary(self) -> dict | None:
        """Per-lap averages over finished laps plus the current one."""
        rows = list(self.lap_stats.values())
        current = self.current_stats()
        if current["coast_total_s"] > 0 or current["calls"] > 0:
            rows.append(current)
        if not rows:
            return None
        n = len(rows)
        return {
            "laps": n,
            "avg_coast_total_s": sum(r["coast_total_s"] for r in rows) / n,
            "avg_long_coast": sum(r["long_coast_count"] for r in rows) / n,
        }

    # -- main feed -------------------------------------------------------------
    def collect(self, snap: Snapshot, *, threshold_s: float,
                power_delay_s: float, enabled: bool) -> list[tuple[str, str]]:
        msgs: list[tuple[str, str]] = []
        if snap.lap_completed != self._lap:
            self._rollover(snap.lap_completed)
        if not enabled:
            self._blank_start = None
            self._blank_fired = False
            self._unwind_since = None
            return msgs
        now = snap.timestamp
        blank = snap.throttle < PEDAL_EPS and snap.brake < PEDAL_EPS

        # --- coasting episode -------------------------------------------
        if snap.brake >= BRAKE_MARK:
            self._close_blank(now)
            self._braked = True
        elif snap.throttle >= POWER_MARK:
            self._close_blank(now)
            self._braked = False
        elif blank:
            if self._blank_start is None:
                self._blank_start = now
                self._blank_braked = self._braked
                self._blank_fired = False
            duration = now - self._blank_start
            if (self._blank_braked and not self._blank_fired
                    and duration >= threshold_s
                    and self._calls < MAX_COACH_CALLS_PER_LAP):
                self._blank_fired = True
                self._long_count += 1
                self._calls += 1
                if self._calls <= 1:
                    msgs.append(("coast_warn",
                                 f"今の空白、{duration:.1f}秒。いつもより長めだよ。"))
                else:
                    msgs.append(("coast_warn",
                                 "空白が続いてる。ブレーキ離したらすぐ足を置いて。"))

        # --- late power after the steering peak -------------------------
        steer = abs(snap.steering_rad)
        if steer > self._steer_peak:
            self._steer_peak = steer
            self._unwind_since = None
            self._power_fired = False
        if self._steer_peak >= 0.8 and steer < 0.35 * self._steer_peak:
            if snap.throttle >= 0.3:
                self._steer_peak = 0.0
                self._unwind_since = None
            elif snap.throttle < 0.1:
                if self._unwind_since is None:
                    self._unwind_since = now
                elif (now - self._unwind_since >= power_delay_s
                        and not self._power_fired
                        and self._calls < MAX_COACH_CALLS_PER_LAP):
                    self._power_fired = True
                    self._calls += 1
                    msgs.append(("power_delay",
                                 "アクセルが遅れてる。ステアリングが戻り始めたら、"
                                 "早めに踏んでいって。"))
        return msgs

    def _close_blank(self, now: float):
        if self._blank_start is not None:
            if self._blank_braked:
                self._coast_total += now - self._blank_start
            self._blank_start = None
            self._blank_fired = False


def _fmt_lap(seconds: float) -> str:
    m = int(seconds // 60)
    s = seconds - m * 60
    return f"{m}分{s:04.1f}秒"


class AdviceEngine:
    def __init__(self, sectors: SectorTracker | None = None):
        self.sectors = sectors if sectors is not None else SectorTracker()
        self.coast = CoastTracker()   # v7 real-time coasting detection
        self._reset_lap()
        self._lap_times: list[float] = []
        self._prev_temps: dict = {}
        self._prev_wear: dict = {}
        self._prev_gap_ahead: float | None = None
        self._prev_gap_behind: float | None = None
        self._last_advice_lap: dict[str, int] = {}
        # Braking-point consistency (v5): brake onset positions (LapDist
        # metres) grouped into 12 lap zones, kept across laps.
        self._brake_onsets: dict[int, list[float]] = {}
        self._prev_brake = 0.0
        self._prev_soc: float | None = None   # ERS strategy (v6)

    def _reset_lap(self):
        self._samples = 0
        self._brake_samples = 0
        self._brake_steer_samples = 0

    # Called for every snapshot while on track.
    def collect(self, snap: Snapshot):
        self.sectors.collect(snap)
        self._collect_braking(snap)

    # v7: real-time coaching messages (coasting / late power). Called by
    # the engineer on every evaluation; returns [(key, text), ...]. The
    # per-car threshold comes from the engineer's config (cars.json
    # presets land there), and detection is disabled on pit road, at low
    # speed, before the first completed lap (out / pace lap proxy) and
    # after the chequered flag (cool-down lap).
    def realtime_messages(self, snap: Snapshot, engineer) -> list[tuple[str, str]]:
        cfg = engineer.cfg if engineer is not None else {}
        try:
            threshold = float(cfg.get("coast_warn_s", 1.2))
        except (TypeError, ValueError):
            threshold = 1.2
        try:
            power_delay = float(cfg.get("power_delay_warn_s", 2.5))
        except (TypeError, ValueError):
            power_delay = 2.5
        enabled = (snap.on_track and not snap.on_pit_road
                   and snap.speed_kmh >= 40.0 and snap.lap_completed >= 1
                   and not (snap.session_flags & FLAG_CHECKERED_BIT))
        return self.coast.collect(snap, threshold_s=threshold,
                                  power_delay_s=power_delay, enabled=enabled)

    def coast_summary(self) -> dict | None:
        return self.coast.summary()

    def _collect_braking(self, snap: Snapshot):
        self._samples += 1
        if snap.brake > 0.3:
            self._brake_samples += 1
            if abs(snap.steering_rad) > 1.2:
                self._brake_steer_samples += 1
        # Brake onset = pedal crosses 0.5 rising, at speed, on a flying
        # lap position. Recorded in metres so the spread is meaningful.
        if (snap.brake >= 0.5 and self._prev_brake < 0.5
                and snap.speed_kmh > 60.0 and snap.lap_dist_m > 0):
            zone = int(min(0.999, snap.lap_dist_pct) * 12)
            onsets = self._brake_onsets.setdefault(zone, [])
            onsets.append(snap.lap_dist_m)
            del onsets[:-12]
        self._prev_brake = snap.brake

    def _ready(self, key: str, lap: int) -> bool:
        return lap - self._last_advice_lap.get(key, -10 ** 9) >= ADVICE_COOLDOWN_LAPS

    # Called at a lap crossing. `engineer` is the RaceEngineer (for the
    # fuel/pit plan). Returns one advice string, or None.
    def on_lap_crossing(self, snap: Snapshot, engineer) -> str | None:
        lap = snap.lap_completed
        candidates: list[tuple[str, str]] = []

        # 1. Tyre heat trend
        for corner, temp in snap.tire_temp_c.items():
            prev = self._prev_temps.get(corner)
            if prev is not None and temp - prev >= 5.0 and temp > 110.0:
                candidates.append(("tire_heat",
                                   f"アドバイス。{CORNER_JA.get(corner, corner)}タイヤが1周で{temp - prev:.0f}度上がって{temp:.0f}度。"
                                   "そのタイヤを使うコーナーでは、入り口の速度を少しだけ落として負荷を減らしてみて。"))
                break

        # 2. Tyre life projection (needs a known finish)
        if 0 <= snap.laps_remain <= 1000 and snap.tire_wear:
            for corner, wear in snap.tire_wear.items():
                prev = self._prev_wear.get(corner)
                if prev is not None:
                    rate = prev - wear
                    if rate > 0.005 and wear - rate * snap.laps_remain < 0.20:
                        candidates.append(("tire_life",
                                           f"アドバイス。{CORNER_JA.get(corner, corner)}タイヤは今のペースだとフィニッシュ前に残り20パーセントを切る見込み。"
                                           "ロックアップと無理なスライドを避けて、タイヤを労わって。"))
                        break

        # 3. Fuel save
        plan = engineer.pit_plan(snap)
        if plan["known"] and plan["needs_pit"]:
            candidates.append(("fuel_save",
                               "アドバイス。燃料が足りない見込みだよ。ピットしないなら、ストレートの終わりで少し早めにアクセルを抜くリフト＆コーストで消費を抑えて。"))

        # 4. Braking while steering
        if self._brake_samples >= 10:
            ratio = self._brake_steer_samples / self._brake_samples
            if ratio > 0.30:
                candidates.append(("brake_steer",
                                   f"アドバイス。ブレーキ中の約{ratio * 100:.0f}パーセントでステアリングを大きく切っている。"
                                   "ブレーキはできるだけ直線で終えてから切り始めると、タイヤの負担とロックが減るよ。"))

        # 4c. Braking-point consistency (v5): same braking zone, onsets
        # scattered over >= 15 m across laps -> pick a fixed marker.
        worst_zone, worst_spread = None, 0.0
        for zone, onsets in self._brake_onsets.items():
            if len(onsets) >= 4:
                spread = max(onsets) - min(onsets)
                if spread > worst_spread:
                    worst_zone, worst_spread = zone, spread
        if worst_zone is not None and worst_spread >= 15.0:
            mid_pct = (worst_zone + 0.5) / 12 * 100
            candidates.append(("brake_consistency",
                               f"アドバイス。コースの約{mid_pct:.0f}パーセント地点のブレーキ開始位置が、"
                               f"周によって最大{worst_spread:.0f}メートルずれている。"
                               "ブレーキングの目印を1つ決めて、毎周同じ場所で踏んでみて。"))

        # 4b. Sector analysis (v4): biggest loss vs your own best sector,
        # and the theoretical best when the gap is worth chasing.
        weak = self.sectors.weakest_sector()
        if weak and weak[1] > 0.3:
            candidates.append(("sector",
                               f"アドバイス。セクター{weak[0]}で自分のベストより{weak[1]:.1f}秒落としている。"
                               "そこが一番の伸びしろだよ。その区間のブレーキングと立ち上がりを見直してみて。"))
        theo = self.sectors.theoretical_best()
        if (theo and snap.best_lap_time > 0 and self.sectors.valid_laps >= 3
                and snap.best_lap_time - theo > 0.5):
            candidates.append(("theoretical",
                               f"アドバイス。ベストセクターをつなげると{_fmt_lap(theo)}が出る計算で、"
                               f"今のベストより{snap.best_lap_time - theo:.1f}秒速い。1周まとめ切るのが課題だね。"))

        # 4e. ERS strategy (v6): mode + battery trend + gap, W13-style.
        if snap.ers_soc is not None and snap.ers_mode is not None:
            if snap.ers_mode == 3 and snap.ers_soc >= 0.95:
                candidates.append(("ers_balanced",
                                   "アドバイス。バッテリーがほぼ満タンになった。"
                                   "バランスモードに戻して大丈夫だよ。"))
            if (snap.ers_mode == 2 and self._prev_soc is not None
                    and self._prev_soc - snap.ers_soc >= 0.25
                    and snap.ers_soc < 0.60):
                candidates.append(("ers_build",
                                   f"アドバイス。バッテリーが1周で大きく減って、残り{snap.ers_soc * 100:.0f}パーセント。"
                                   "次の周はビルドモードで貯め直すのも手だよ。"))
            if (snap.ers_soc >= 0.90 and snap.gap_ahead_s is not None
                    and snap.gap_ahead_s <= 2.0 and snap.ers_mode != 1):
                candidates.append(("ers_attack",
                                   "アドバイス。バッテリーはほぼ満タンで、前とのギャップも小さい。"
                                   "アタックモードで仕掛けるチャンスだよ。"))

        # 5. Gap trends
        if snap.gap_ahead_s is not None and self._prev_gap_ahead is not None:
            closing = self._prev_gap_ahead - snap.gap_ahead_s
            if closing >= 0.3 and snap.gap_ahead_s > 0:
                eta = snap.gap_ahead_s / closing
                if eta <= 20:
                    candidates.append(("catching",
                                       f"アドバイス。前の車に1周で{closing:.1f}秒近づいている。このペースなら約{eta:.0f}周で追いつく計算。焦らず今の走りを続けて。"))
        if snap.gap_behind_s is not None and self._prev_gap_behind is not None:
            closing = self._prev_gap_behind - snap.gap_behind_s
            if closing >= 0.3 and snap.gap_behind_s > 0:
                eta = snap.gap_behind_s / closing
                if eta <= 10:
                    candidates.append(("caught",
                                       f"アドバイス。後ろが1周で{closing:.1f}秒近づいてきている。約{eta:.0f}周で届くペース。"
                                       "ミスを減らして、立ち上がりを優先してみて。"))

        # 6. Consistency
        if snap.last_lap_time > 0:
            self._lap_times.append(snap.last_lap_time)
            self._lap_times = self._lap_times[-3:]
        if len(self._lap_times) == 3:
            spread = max(self._lap_times) - min(self._lap_times)
            if spread > 2.0:
                candidates.append(("consistency",
                                   f"アドバイス。直近3周のタイムのばらつきが{spread:.1f}秒と大きい。"
                                   "ブレーキングポイントの目印を1つ決めて、毎周同じ場所で踏むことを意識してみて。"))

        # Update baselines for the next lap, then pick one.
        self._prev_temps = dict(snap.tire_temp_c)
        self._prev_wear = dict(snap.tire_wear)
        self._prev_gap_ahead = snap.gap_ahead_s
        self._prev_gap_behind = snap.gap_behind_s
        self._prev_soc = snap.ers_soc
        self._reset_lap()

        for key, text in candidates:
            if self._ready(key, lap):
                self._last_advice_lap[key] = lap
                return text
        return None
