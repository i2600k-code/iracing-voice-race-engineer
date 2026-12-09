import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from race_engineer.advice import AdviceEngine
from race_engineer.engineer import RaceEngineer
from race_engineer.telemetry import Snapshot


def snap(**kw):
    base = dict(timestamp=1000.0, is_connected=True, on_track=True,
                fuel_level_l=10.0, water_temp_c=100.0, oil_press_bar=3.5,
                lap_completed=1, laps_remain=9)
    base.update(kw)
    return Snapshot(**base)


class FakeEngineer:
    """Minimal pit_plan provider for advice tests."""
    def __init__(self, needs_pit=False):
        self._plan = {"known": True, "needs_pit": needs_pit, "add_litres": 3.0,
                      "laps_until_pit": 4.0, "tire_change": False, "worst_tire": None}

    def pit_plan(self, s):
        return self._plan


class TestAdvice(unittest.TestCase):
    def test_tire_heat_trend(self):
        adv = AdviceEngine()
        adv.on_lap_crossing(snap(tire_temp_c={"RF": 112.0}), FakeEngineer())
        text = adv.on_lap_crossing(snap(lap_completed=2, tire_temp_c={"RF": 119.0}), FakeEngineer())
        self.assertIsNotNone(text)
        self.assertIn("右フロント", text)

    def test_tire_life_projection(self):
        adv = AdviceEngine()
        adv.on_lap_crossing(snap(tire_wear={"LF": 0.50}, laps_remain=10), FakeEngineer())
        text = adv.on_lap_crossing(snap(lap_completed=2, tire_wear={"LF": 0.46}, laps_remain=9),
                                    FakeEngineer())
        self.assertIsNotNone(text)
        self.assertIn("フィニッシュ前", text)

    def test_fuel_save_advice(self):
        adv = AdviceEngine()
        text = adv.on_lap_crossing(snap(), FakeEngineer(needs_pit=True))
        self.assertIsNotNone(text)
        self.assertIn("リフト＆コースト", text)

    def test_brake_steer_advice(self):
        adv = AdviceEngine()
        for _ in range(20):
            adv.collect(snap(brake=0.9, steering_rad=2.0))
        text = adv.on_lap_crossing(snap(), FakeEngineer())
        self.assertIsNotNone(text)
        self.assertIn("ブレーキ", text)

    def test_catching_eta(self):
        adv = AdviceEngine()
        adv.on_lap_crossing(snap(gap_ahead_s=3.0), FakeEngineer())
        text = adv.on_lap_crossing(snap(lap_completed=2, gap_ahead_s=2.4), FakeEngineer())
        self.assertIsNotNone(text)
        self.assertIn("追いつく", text)

    def test_consistency_advice(self):
        adv = AdviceEngine()
        eng = FakeEngineer()
        adv.on_lap_crossing(snap(last_lap_time=90.0), eng)
        adv.on_lap_crossing(snap(lap_completed=2, last_lap_time=93.5), eng)
        text = adv.on_lap_crossing(snap(lap_completed=3, last_lap_time=90.5), eng)
        self.assertIsNotNone(text)
        self.assertIn("ばらつき", text)

    def test_cooldown_blocks_repeat(self):
        adv = AdviceEngine()
        eng = FakeEngineer(needs_pit=True)
        first = adv.on_lap_crossing(snap(), eng)
        second = adv.on_lap_crossing(snap(lap_completed=2), eng)
        self.assertIsNotNone(first)
        self.assertIsNone(second)  # same advice within 3 laps -> silent

    def test_engineer_integration_off_by_default_on_with_flag(self):
        off = RaceEngineer()
        self.assertIsNone(off.advice)
        on = RaceEngineer({"advice_enabled": True})
        self.assertIsNotNone(on.advice)
        # Drive a crossing with a fuel-short scenario; an advice message
        # must be present alongside the normal reports.
        on.evaluate(snap(timestamp=1000.0, lap_completed=1, fuel_level_l=12.0, laps_remain=8))
        msgs = on.evaluate(snap(timestamp=1090.0, lap_completed=2, fuel_level_l=10.0,
                                laps_remain=7, last_lap_time=92.0))
        self.assertTrue(any(m.key == "advice" for m in msgs))


if __name__ == "__main__":
    unittest.main()
