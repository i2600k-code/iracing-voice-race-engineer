import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from race_engineer.advice import AdviceEngine
from race_engineer.engineer import RaceEngineer
from race_engineer.history import HistoryStore
from race_engineer.qa import answer, parse_intent
from race_engineer.telemetry import Snapshot


def snap(**kw):
    base = dict(timestamp=1000.0, is_connected=True, on_track=True,
                fuel_level_l=10.0, water_temp_c=100.0)
    base.update(kw)
    return Snapshot(**base)


def keys(msgs):
    return [m.key for m in msgs]


def eng():
    return RaceEngineer({"history_enabled": False})


class TestDrsCalls(unittest.TestCase):
    def test_zone_and_open(self):
        e = eng()
        msgs = e.evaluate(snap(drs_status=0))
        self.assertNotIn("drs_zone", keys(msgs))       # baseline silent
        msgs = e.evaluate(snap(timestamp=1001.0, drs_status=2))
        self.assertIn("drs_zone", keys(msgs))
        msgs = e.evaluate(snap(timestamp=1002.0, drs_status=3))
        self.assertIn("drs_open", keys(msgs))
        msgs = e.evaluate(snap(timestamp=1003.0, drs_status=0))
        self.assertNotIn("drs_open", keys(msgs))       # closing is silent

    def test_next_zone_is_silent(self):
        e = eng()
        e.evaluate(snap(drs_status=0))
        msgs = e.evaluate(snap(timestamp=1001.0, drs_status=1))
        self.assertNotIn("drs_zone", keys(msgs))
        self.assertNotIn("drs_open", keys(msgs))


class TestSetupCalls(unittest.TestCase):
    def test_brake_bias_change_announced_and_recorded(self):
        e = eng()
        e.evaluate(snap(brake_bias=52.0))
        msgs = e.evaluate(snap(timestamp=1001.0, brake_bias=53.5))
        self.assertIn("setup_bb", keys(msgs))
        text = [m.text for m in msgs if m.key == "setup_bb"][0]
        self.assertIn("53.5パーセント", text)
        self.assertEqual(len(e.setup_changes), 1)

    def test_no_change_no_call(self):
        e = eng()
        e.evaluate(snap(brake_bias=52.0, diff_entry=4.0))
        msgs = e.evaluate(snap(timestamp=1001.0, brake_bias=52.0, diff_entry=4.0))
        self.assertNotIn("setup_bb", keys(msgs))
        self.assertNotIn("setup_diff", keys(msgs))
        self.assertEqual(e.setup_changes, [])

    def test_diff_change(self):
        e = eng()
        e.evaluate(snap(diff_middle=3.0))
        msgs = e.evaluate(snap(timestamp=1001.0, diff_middle=5.0))
        self.assertIn("setup_diff", keys(msgs))
        text = [m.text for m in msgs if m.key == "setup_diff"][0]
        self.assertIn("ミドル", text)


class TestTrackTemp(unittest.TestCase):
    def test_big_change_called_small_not(self):
        e = eng()
        e.evaluate(snap(track_temp_c=35.0))
        msgs = e.evaluate(snap(timestamp=1001.0, track_temp_c=36.5))
        self.assertNotIn("track_temp", keys(msgs))
        msgs = e.evaluate(snap(timestamp=1002.0, track_temp_c=39.0))
        self.assertIn("track_temp", keys(msgs))
        text = [m.text for m in msgs if m.key == "track_temp"][0]
        self.assertIn("上がった", text)


class TestCompound(unittest.TestCase):
    def test_first_announce_and_change(self):
        e = eng()
        msgs = e.evaluate(snap(tire_compound_name="ソフト"))
        self.assertIn("tire_compound", keys(msgs))
        msgs = e.evaluate(snap(timestamp=1001.0, tire_compound_name="ソフト"))
        self.assertNotIn("tire_compound_change", keys(msgs))
        msgs = e.evaluate(snap(timestamp=1002.0, tire_compound_name="ハード"))
        self.assertIn("tire_compound_change", keys(msgs))

    def test_qa(self):
        e = eng()
        self.assertEqual(parse_intent("コンパウンドは？"), "compound")
        self.assertIn("ミディアム", answer("コンパウンドは？",
                                           snap(tire_compound_name="ミディアム"), e))
        self.assertIn("取得できていない", answer("コンパウンドは？", snap(), e))


class TestReportV6(unittest.TestCase):
    def test_prev_best_comparison(self):
        with tempfile.TemporaryDirectory() as td:
            hfile = str(Path(td) / "history.json")
            store = HistoryStore(hfile)
            store.update("Car X", "Track Y", best_lap_s=95.0)
            e = RaceEngineer({"history_file": hfile})
            e.evaluate(snap(car_name="Car X", track_name="Track Y", fuel_level_l=20.0))
            for i, t in enumerate([94.0, 93.0], start=1):
                e.evaluate(snap(timestamp=1000.0 + i * 100, lap_completed=i,
                                last_lap_time=t, best_lap_time=93.0,
                                fuel_level_l=20.0 - 1.5 * i,
                                car_name="Car X", track_name="Track Y"))
            text, summary = e.build_report()
            self.assertIn("前回までのベスト", text)
            self.assertIn("-2.0秒", text)
            self.assertIn("前回より2.0秒速くなった", summary)

    def test_setup_changes_in_report(self):
        e = eng()
        e.evaluate(snap(brake_bias=52.0, car_name="Car X"))
        e.evaluate(snap(timestamp=1001.0, brake_bias=54.0, car_name="Car X"))
        e.evaluate(snap(timestamp=1090.0, lap_completed=1, last_lap_time=90.0,
                        best_lap_time=90.0, car_name="Car X"))
        text, _ = e.build_report()
        self.assertIn("セッティング変更履歴", text)
        self.assertIn("ブレーキバイアス", text)


class TestErsStrategyAdvice(unittest.TestCase):
    def _cross(self, adv, **kw):
        base = dict(lap_completed=1)
        base.update(kw)
        return adv.on_lap_crossing(snap(**base), eng())

    def test_build_suggestion(self):
        adv = AdviceEngine()
        self._cross(adv, ers_soc=0.85, ers_mode=2)
        text = self._cross(adv, lap_completed=2, ers_soc=0.55, ers_mode=2)
        self.assertIsNotNone(text)
        self.assertIn("ビルドモード", text)

    def test_attack_suggestion(self):
        adv = AdviceEngine()
        text = self._cross(adv, ers_soc=0.95, ers_mode=2, gap_ahead_s=1.5)
        self.assertIsNotNone(text)
        self.assertIn("アタックモード", text)

    def test_back_to_balanced_suggestion(self):
        adv = AdviceEngine()
        text = self._cross(adv, ers_soc=0.97, ers_mode=3)
        self.assertIsNotNone(text)
        self.assertIn("バランスモードに戻して", text)

    def test_no_ers_data_no_advice(self):
        adv = AdviceEngine()
        text = self._cross(adv)
        self.assertTrue(text is None or "モード" not in text)


if __name__ == "__main__":
    unittest.main()
