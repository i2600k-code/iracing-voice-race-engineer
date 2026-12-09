import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from race_engineer.advice import AdviceEngine
from race_engineer.engineer import RaceEngineer
from race_engineer.history import HistoryStore
from race_engineer.qa import answer, parse_intent
from race_engineer.sectors import SectorTracker
from race_engineer.speech import Speaker
from race_engineer.telemetry import Snapshot


def snap(**kw):
    base = dict(timestamp=1000.0, is_connected=True, on_track=True,
                fuel_level_l=10.0, water_temp_c=100.0)
    base.update(kw)
    return Snapshot(**base)


def keys(msgs):
    return [m.key for m in msgs]


def drive_lap_events(tracker, lap_completed, sector_times, steps=60):
    """drive_lap from test_v4, but returns all collect() events."""
    events = []
    total = sum(sector_times)
    cum = [0.0]
    for s in sector_times:
        cum.append(cum[-1] + s)
    for i in range(steps + 1):
        pct = i / steps
        seg = min(2, int(pct * 3))
        frac = (pct - seg / 3) / (1 / 3)
        t = cum[seg] + frac * sector_times[seg]
        events += tracker.collect(snap(lap_completed=lap_completed,
                                       lap_dist_pct=pct, lap_current_time=t,
                                       last_lap_time=0.0))
    events += tracker.collect(snap(lap_completed=lap_completed + 1,
                                   lap_dist_pct=0.0, lap_current_time=0.1,
                                   last_lap_time=total))
    return events


class TestLiveDelta(unittest.TestCase):
    def test_delta_events_vs_best(self):
        tr = SectorTracker()
        ev1 = drive_lap_events(tr, 0, [30.0, 30.0, 30.0])
        self.assertEqual([e for e in ev1 if e[0] == "delta"], [])  # no best yet
        ev2 = drive_lap_events(tr, 1, [31.0, 30.0, 30.0])
        deltas = [(e[1], e[2]) for e in ev2 if e[0] == "delta"]
        self.assertEqual([d[0] for d in deltas], [1, 2])
        self.assertAlmostEqual(deltas[0][1], 1.0, places=1)   # +1.0 in S1
        self.assertAlmostEqual(deltas[1][1], 1.0, places=1)   # still +1.0 cum.

    def test_engineer_delta_message(self):
        eng = RaceEngineer({"history_enabled": False})
        eng.sectors.seed_best([30.0, 30.0, 30.0])
        eng.evaluate(snap(lap_dist_pct=0.0, lap_current_time=0.0, lap_completed=0))
        msgs = eng.evaluate(snap(timestamp=1031.0, lap_dist_pct=0.34,
                                 lap_current_time=31.0, lap_completed=0))
        self.assertIn("delta_sector", keys(msgs))
        text = [m.text for m in msgs if m.key == "delta_sector"][0]
        self.assertIn("1.0秒遅い", text)

    def test_seed_best_validation(self):
        tr = SectorTracker()
        tr.seed_best([30.0, 30.0])            # wrong length: ignored
        self.assertIsNone(tr.best_sectors)
        tr.seed_best([30.0, 31.0, 29.0])
        self.assertEqual(tr.best_sectors, [30.0, 31.0, 29.0])
        tr.seed_best([29.0, 32.0, 29.5])      # min-merge
        self.assertEqual(tr.best_sectors, [29.0, 31.0, 29.0])


class TestHistory(unittest.TestCase):
    def test_store_roundtrip_and_min_best(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "history.json"
            store = HistoryStore(path)
            store.update("Car A", "Track B", fuel_per_lap_l=1.5,
                         best_sectors=[30.0, 30.0, 30.0], best_lap_s=95.0)
            store.update("Car A", "Track B", best_lap_s=93.0)
            again = HistoryStore(path)
            rec = again.get("Car A", "Track B")
            self.assertEqual(rec["fuel_per_lap_l"], 1.5)
            self.assertEqual(rec["best_lap_s"], 93.0)
            self.assertIsNone(again.get("Other", "Track B"))

    def test_corrupt_file_tolerated(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "history.json"
            path.write_text("{broken", encoding="utf-8")
            store = HistoryStore(path)
            self.assertIsNone(store.get("Car A", "Track B"))

    def test_engineer_learns_then_next_engineer_loads(self):
        with tempfile.TemporaryDirectory() as td:
            hfile = str(Path(td) / "history.json")
            cfg = {"history_file": hfile}
            a = RaceEngineer(cfg)
            a.evaluate(snap(car_name="Car X", track_name="Track Y", fuel_level_l=20.0))
            a.evaluate(snap(timestamp=1090.0, lap_completed=1, last_lap_time=90.0,
                            best_lap_time=90.0, fuel_level_l=18.5,
                            car_name="Car X", track_name="Track Y"))
            # Lap 1 crossing only sets the fuel baseline; lap 2 teaches it.
            a.evaluate(snap(timestamp=1180.0, lap_completed=2, last_lap_time=90.0,
                            best_lap_time=90.0, fuel_level_l=17.0,
                            car_name="Car X", track_name="Track Y"))
            self.assertAlmostEqual(a.fuel_per_lap_l, 1.5)
            b = RaceEngineer(cfg)
            msgs = b.evaluate(snap(car_name="Car X", track_name="Track Y"))
            self.assertAlmostEqual(b.fuel_per_lap_l, 1.5)   # seeded, lap 0
            self.assertIn("history_loaded", keys(msgs))


class TestPitAssist(unittest.TestCase):
    def setUp(self):
        self.eng = RaceEngineer({"history_enabled": False})

    def test_entry_and_exit(self):
        self.eng.evaluate(snap(on_pit_road=False))
        msgs = self.eng.evaluate(snap(timestamp=1001.0, on_pit_road=True))
        self.assertIn("pit_road", keys(msgs))
        msgs = self.eng.evaluate(snap(timestamp=1002.0, on_pit_road=False))
        self.assertIn("pit_exit", keys(msgs))

    def test_speeding(self):
        msgs = self.eng.evaluate(snap(on_pit_road=True, speed_kmh=82.0,
                                      pit_speed_limit_kmh=60.0))
        self.assertIn("pit_speed", keys(msgs))

    def test_limiter_sustained(self):
        self.eng.evaluate(snap(on_pit_road=True, speed_kmh=40.0,
                               engine_warnings=0))
        self.eng.evaluate(snap(timestamp=1001.0, on_pit_road=True,
                               speed_kmh=40.0, engine_warnings=0))
        msgs = self.eng.evaluate(snap(timestamp=1004.0, on_pit_road=True,
                                      speed_kmh=40.0, engine_warnings=0))
        self.assertIn("pit_limiter", keys(msgs))

    def test_limiter_on_no_call(self):
        msgs = self.eng.evaluate(snap(on_pit_road=True, speed_kmh=40.0,
                                      engine_warnings=0x10))
        self.assertNotIn("pit_limiter", keys(msgs))


class TestErs(unittest.TestCase):
    def test_low_soc_call(self):
        eng = RaceEngineer({"history_enabled": False})
        msgs = eng.evaluate(snap(ers_soc=0.10))
        self.assertIn("ers_low", keys(msgs))

    def test_ok_soc_no_call(self):
        eng = RaceEngineer({"history_enabled": False})
        msgs = eng.evaluate(snap(ers_soc=0.60))
        self.assertNotIn("ers_low", keys(msgs))

    def test_qa(self):
        eng = RaceEngineer({"history_enabled": False})
        self.assertEqual(parse_intent("バッテリーは？"), "ers")
        self.assertIn("42パーセント", answer("バッテリーは？", snap(ers_soc=0.42), eng))
        self.assertIn("取得できていない", answer("ERSは？", snap(), eng))


class TestErsV51(unittest.TestCase):
    def test_probe_priority_is_the_verified_w13_variable(self):
        from race_engineer.telemetry import IRacingSource
        self.assertEqual(IRacingSource._ERS_CANDIDATES[0], "EnergyERSBatteryPct")

    def test_mode_change_announced_once(self):
        eng = RaceEngineer({"history_enabled": False})
        msgs = eng.evaluate(snap(ers_mode=2))
        self.assertNotIn("ers_mode", keys(msgs))          # baseline is silent
        msgs = eng.evaluate(snap(timestamp=1010.0, ers_mode=3))
        self.assertIn("ers_mode", keys(msgs))
        text = [m.text for m in msgs if m.key == "ers_mode"][0]
        self.assertIn("ビルドモード", text)                # named, not numbered
        msgs = eng.evaluate(snap(timestamp=1020.0, ers_mode=3))
        self.assertNotIn("ers_mode", keys(msgs))          # no change, no call

    def test_unknown_mode_called_by_number(self):
        eng = RaceEngineer({"history_enabled": False})
        eng.evaluate(snap(ers_mode=2))
        msgs = eng.evaluate(snap(timestamp=1010.0, ers_mode=7))
        text = [m.text for m in msgs if m.key == "ers_mode"][0]
        self.assertIn("7番", text)

    def test_qa_mode_only_and_soc_and_mode(self):
        eng = RaceEngineer({"history_enabled": False})
        ans = answer("ERSは？", snap(ers_mode=4), eng)
        self.assertIn("デプロイモードは4番", ans)          # unknown -> number
        ans = answer("バッテリーは？", snap(ers_soc=0.42, ers_mode=1), eng)
        self.assertIn("42パーセント", ans)
        self.assertIn("アタックモード（1番）", ans)


class TestRechargeCalls(unittest.TestCase):
    def test_on_off_announced_baseline_silent(self):
        eng = RaceEngineer({"history_enabled": False})
        msgs = eng.evaluate(snap(ers_regen_gain=1.0))
        self.assertNotIn("ers_recharge", keys(msgs))       # baseline
        msgs = eng.evaluate(snap(timestamp=1010.0, ers_regen_gain=0.0))
        self.assertIn("ers_recharge", keys(msgs))
        text = [m.text for m in msgs if m.key == "ers_recharge"][0]
        self.assertIn("オフになった", text)
        msgs = eng.evaluate(snap(timestamp=1020.0, ers_regen_gain=1.0))
        text = [m.text for m in msgs if m.key == "ers_recharge"][0]
        self.assertIn("オンになった", text)

    def test_continuous_gain_change_not_announced(self):
        eng = RaceEngineer({"history_enabled": False})
        eng.evaluate(snap(ers_regen_gain=0.3))
        msgs = eng.evaluate(snap(timestamp=1010.0, ers_regen_gain=0.7))
        self.assertNotIn("ers_recharge", keys(msgs))

    def test_qa_includes_recharge_state(self):
        eng = RaceEngineer({"history_enabled": False})
        ans = answer("バッテリーは？", snap(ers_soc=0.5, ers_regen_gain=1.0), eng)
        self.assertIn("リチャージはオン", ans)
        ans = answer("バッテリーは？", snap(ers_soc=0.5, ers_regen_gain=0.0), eng)
        self.assertIn("リチャージはオフ", ans)


class TestRegenGainDiagnostic(unittest.TestCase):
    def test_snapshot_field(self):
        self.assertIsNone(snap().ers_regen_gain)
        self.assertEqual(snap(ers_regen_gain=0.5).ers_regen_gain, 0.5)

    def test_source_reads_and_logs_regen_gain(self):
        tel = (Path(__file__).parent.parent / "race_engineer" / "telemetry.py").read_text(encoding="utf-8")
        self.assertIn("dcMGUKRegenGain", tel)
        main_src = (Path(__file__).parent.parent / "main.py").read_text(encoding="utf-8")
        self.assertIn("ers_regen_gain changed", main_src)


class TestBrakingAdvice(unittest.TestCase):
    def _feed_onsets(self, adv, onsets_m):
        for m in onsets_m:
            adv.collect(snap(brake=0.0, speed_kmh=150.0, lap_dist_pct=0.29,
                             lap_dist_m=m - 40.0))
            adv.collect(snap(brake=0.9, speed_kmh=150.0, lap_dist_pct=0.30,
                             lap_dist_m=m))

    def test_scattered_braking_point_advice(self):
        adv = AdviceEngine()
        self._feed_onsets(adv, [1560.0, 1570.0, 1580.0, 1590.0])  # 30 m spread
        eng = RaceEngineer({"history_enabled": False})
        text = adv.on_lap_crossing(snap(lap_completed=4), eng)
        self.assertIsNotNone(text)
        self.assertIn("メートルずれている", text)

    def test_consistent_braking_point_no_advice(self):
        adv = AdviceEngine()
        self._feed_onsets(adv, [1560.0, 1561.0, 1560.0, 1562.0])
        eng = RaceEngineer({"history_enabled": False})
        text = adv.on_lap_crossing(snap(lap_completed=4), eng)
        self.assertTrue(text is None or "メートルずれている" not in text)


class TestReport(unittest.TestCase):
    def test_empty_engineer_no_report(self):
        eng = RaceEngineer({"history_enabled": False})
        self.assertEqual(eng.build_report(), ("", ""))

    def test_report_contents(self):
        eng = RaceEngineer({"history_enabled": False})
        for i, t in enumerate([92.0, 90.0, 91.0], start=1):
            eng.evaluate(snap(timestamp=1000.0 + i * 100, lap_completed=i,
                              last_lap_time=t, best_lap_time=90.0,
                              fuel_level_l=20.0 - 1.5 * i,
                              car_name="Car X", track_name="Track Y"))
        eng.sectors.lap_history = [[30.0, 32.0, 30.0], [30.0, 31.0, 30.0]]
        eng.sectors.best_sectors = [30.0, 30.0, 30.0]
        eng.sectors.valid_laps = 2
        text, summary = eng.build_report()
        self.assertIn("ベストラップ: 1分30.0秒", text)
        self.assertIn("セクター2", text)
        self.assertIn("お疲れさま", summary)
        self.assertIn("セクター2", summary)


class TestSpeechWaitIdle(unittest.TestCase):
    def test_wait_idle(self):
        sp = Speaker(backend="console")
        sp.say(3, "テスト")
        sp.wait_idle(5.0)
        self.assertEqual(sp._pending, 0)
        sp.close()


if __name__ == "__main__":
    unittest.main()
