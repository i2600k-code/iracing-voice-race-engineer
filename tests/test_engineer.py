import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from race_engineer.engineer import CRITICAL, RaceEngineer, format_lap_time
from race_engineer.telemetry import Snapshot, gaps_from_f2time


def snap(**kw):
    base = dict(timestamp=1000.0, is_connected=True, on_track=True,
                fuel_level_l=10.0, water_temp_c=100.0)
    base.update(kw)
    return Snapshot(**base)


class TestFormat(unittest.TestCase):
    def test_lap_time(self):
        self.assertEqual(format_lap_time(92.34), "1分32.3秒")
        self.assertEqual(format_lap_time(0), "---")


class TestGaps(unittest.TestCase):
    def test_gaps(self):
        # car idx: 0=P1 (100s behind leader=0), 1=player P2, 2=P3
        positions = [1, 2, 3]
        f2 = [0.0, 2.5, 4.0]
        ahead, behind = gaps_from_f2time(1, positions, f2)
        self.assertAlmostEqual(ahead, 2.5)
        self.assertAlmostEqual(behind, 1.5)

    def test_leader_has_no_ahead(self):
        ahead, behind = gaps_from_f2time(0, [1, 2], [0.0, 1.2])
        self.assertIsNone(ahead)
        self.assertAlmostEqual(behind, 1.2)


class TestEngineer(unittest.TestCase):
    def test_water_temp_is_critical(self):
        eng = RaceEngineer()
        msgs = eng.evaluate(snap(water_temp_c=125.0))
        self.assertTrue(any(m.priority == CRITICAL and m.key == "water_temp" for m in msgs))

    def test_tire_temp_warning_and_cooldown(self):
        eng = RaceEngineer()
        s = snap(tire_temp_c={"RF": 122.0})
        first = eng.evaluate(s)
        second = eng.evaluate(s)  # same instant -> cooldown blocks repeat
        self.assertTrue(any(m.key == "tire_temp" for m in first))
        self.assertFalse(any(m.key == "tire_temp" for m in second))

    def test_fuel_learning_and_warning(self):
        eng = RaceEngineer()
        # Lap 1 crossing at 10.0 L, lap 2 crossing at 8.4 L -> 1.6 L/lap learned
        eng.evaluate(snap(timestamp=1000.0, lap_completed=1, fuel_level_l=10.0, last_lap_time=92.0))
        msgs = eng.evaluate(snap(timestamp=1092.0, lap_completed=2, fuel_level_l=8.4, last_lap_time=92.0))
        self.assertAlmostEqual(eng.fuel_per_lap_l, 1.6)
        # keep burning until ~2.5 laps of fuel remain, well past cooldown
        msgs = eng.evaluate(snap(timestamp=1600.0, lap_completed=3, fuel_level_l=4.0, last_lap_time=92.0))
        self.assertTrue(any(m.key in ("fuel_warn", "fuel_critical") for m in msgs))

    def test_lap_report_on_crossing(self):
        eng = RaceEngineer()
        eng.evaluate(snap(timestamp=1000.0, lap_completed=0))
        msgs = eng.evaluate(snap(timestamp=1092.0, lap_completed=1, last_lap_time=91.5,
                                 best_lap_time=90.0, position=3, gap_ahead_s=1.2, laps_remain=9))
        self.assertTrue(any(m.key == "lap_report" and "1分31.5秒" in m.text for m in msgs))

    def test_disconnected_is_silent(self):
        eng = RaceEngineer()
        self.assertEqual(eng.evaluate(Snapshot(is_connected=False)), [])


if __name__ == "__main__":
    unittest.main()
