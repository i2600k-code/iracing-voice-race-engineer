import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from race_engineer.engineer import RaceEngineer
from race_engineer.qa import answer, parse_intent
from race_engineer.telemetry import Snapshot


def snap(**kw):
    base = dict(timestamp=1000.0, is_connected=True, on_track=True,
                fuel_level_l=10.0, water_temp_c=100.0, oil_press_bar=3.5)
    base.update(kw)
    return Snapshot(**base)


def trained_engineer():
    """Engineer that has learned 2.0 L/lap from two crossings."""
    eng = RaceEngineer()
    eng.evaluate(snap(timestamp=1000.0, lap_completed=1, fuel_level_l=12.0, laps_remain=8))
    eng.evaluate(snap(timestamp=1090.0, lap_completed=2, fuel_level_l=10.0, laps_remain=7))
    assert abs(eng.fuel_per_lap_l - 2.0) < 1e-9
    return eng


class TestPitPlan(unittest.TestCase):
    def test_needs_pit_and_amount(self):
        eng = trained_engineer()
        # 7 laps remain, 2.0 L/lap + 1 lap reserve = 16 L needed, have 10 L
        plan = eng.pit_plan(snap(fuel_level_l=10.0, laps_remain=7))
        self.assertTrue(plan["known"])
        self.assertTrue(plan["needs_pit"])
        self.assertEqual(plan["add_litres"], 6.0)
        self.assertAlmostEqual(plan["laps_until_pit"], 4.0)  # 5 laps of fuel - 1 reserve

    def test_no_pit_needed(self):
        eng = trained_engineer()
        plan = eng.pit_plan(snap(fuel_level_l=30.0, laps_remain=7))
        self.assertTrue(plan["known"])
        self.assertFalse(plan["needs_pit"])

    def test_unknown_until_trained(self):
        eng = RaceEngineer()
        plan = eng.pit_plan(snap(fuel_level_l=10.0, laps_remain=7))
        self.assertFalse(plan["known"])

    def test_tire_change_recommendation(self):
        eng = trained_engineer()
        plan = eng.pit_plan(snap(fuel_level_l=10.0, laps_remain=7,
                                 tire_wear={"LF": 0.9, "RF": 0.40, "LR": 0.9, "RR": 0.9}))
        self.assertTrue(plan["tire_change"])
        self.assertEqual(plan["worst_tire"][0], "RF")

    def test_unlimited_session_no_pit_plan_and_lap_report_survives(self):
        # Practice/timed sessions can report laps_remain=32767: pit planning
        # must stay silent AND the lap report at the same crossing must work.
        eng = trained_engineer()
        msgs = eng.evaluate(snap(timestamp=3000.0, lap_completed=3, fuel_level_l=10.0,
                                 laps_remain=32767, last_lap_time=91.0, position=2))
        self.assertTrue(any(m.key == "lap_report" for m in msgs))
        self.assertFalse(any(m.key in ("pit_plan", "pit_now", "no_pit_needed") for m in msgs))
        plan = eng.pit_plan(snap(fuel_level_l=10.0, laps_remain=float("inf")))
        self.assertFalse(plan["known"])

    def test_huge_laps_remain_not_announced(self):
        eng = trained_engineer()
        msgs = eng.evaluate(snap(timestamp=4000.0, lap_completed=3, fuel_level_l=10.0,
                                 laps_remain=32767, last_lap_time=91.0, position=2))
        reports = [m.text for m in msgs if m.key == "lap_report"]
        self.assertTrue(reports)
        self.assertNotIn("32767", reports[0])

    def test_no_lap_report_off_track(self):
        eng = RaceEngineer()
        msgs = eng.evaluate(snap(timestamp=1000.0, lap_completed=5, on_track=False,
                                 last_lap_time=91.0, laps_remain=3))
        self.assertFalse(any(m.key == "lap_report" for m in msgs))

    def test_engine_warning_needs_running_engine(self):
        # Fault bit 0x04 (oil pressure). NOTE: the pre-v3.1 version of this
        # test used 16 -- that is 0x10, the pit limiter bit, which is not a
        # fault at all; the test itself encoded the false-positive bug.
        eng = RaceEngineer()
        silent = eng.evaluate(snap(engine_warnings=4, rpm=0))
        self.assertFalse(any(m.key == "engine_warning" for m in silent))
        eng2 = RaceEngineer()
        warned = False
        for i in range(12):  # sustained 3 s with the engine running
            msgs = eng2.evaluate(snap(timestamp=1000.0 + i * 0.25,
                                      engine_warnings=4, rpm=4500))
            warned = warned or any(m.key == "engine_warning" for m in msgs)
        self.assertTrue(warned)

    def test_pit_window_message(self):
        eng = trained_engineer()
        # 2 laps of fuel, 7 laps remain -> must pit within 1 lap (minus reserve)
        msgs = []
        eng._pit_messages(snap(fuel_level_l=4.0, laps_remain=7), msgs, now=2000.0)
        self.assertTrue(any(m.key == "pit_now" and "リットル" in m.text for m in msgs))


class TestQA(unittest.TestCase):
    def test_intents(self):
        self.assertEqual(parse_intent("燃料あと何周？"), "fuel")
        self.assertEqual(parse_intent("タイヤどう？"), "tire")
        self.assertEqual(parse_intent("ピットした方がいい？"), "pit")
        self.assertEqual(parse_intent("後ろは？"), "gap_behind")
        self.assertEqual(parse_intent("順位は？"), "position")
        self.assertEqual(parse_intent("今日の天気は？"), "unknown")

    def test_fuel_answer(self):
        eng = trained_engineer()
        text = answer("燃料あと何周？", snap(fuel_level_l=10.0, laps_remain=7), eng)
        self.assertIn("5.0周分", text)

    def test_pit_answer(self):
        eng = trained_engineer()
        text = answer("ピットした方がいい？", snap(fuel_level_l=10.0, laps_remain=7), eng)
        self.assertIn("6リットル", text)

    def test_tire_answer(self):
        eng = trained_engineer()
        text = answer("タイヤどう？",
                      snap(tire_temp_c={"LF": 100.0, "RF": 121.0},
                           tire_wear={"LF": 0.9, "RF": 0.5}), eng)
        self.assertIn("右フロント", text)

    def test_summary_answer(self):
        eng = trained_engineer()
        text = answer("状況を教えて",
                      snap(fuel_level_l=10.0, laps_remain=7, position=3,
                           gap_ahead_s=1.5, gap_behind_s=2.5), eng)
        self.assertIn("3位", text)
        self.assertIn("残り7周", text)

    def test_disconnected_answer(self):
        eng = trained_engineer()
        text = answer("燃料は？", Snapshot(is_connected=False), eng)
        self.assertIn("接続", text)


if __name__ == "__main__":
    unittest.main()
