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


def _fmt_lap(seconds: float) -> str:
    m = int(seconds // 60)
    s = seconds - m * 60
    return f"{m}分{s:04.1f}秒"


class AdviceEngine:
    def __init__(self, sectors: SectorTracker | None = None):
        self.sectors = sectors if sectors is not None else SectorTracker()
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
