import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))

from race_engineer.advice import AdviceEngine
from race_engineer.corners import CornerMapper, build_mapping, detect_braking_zones
from race_engineer.engineer import RaceEngineer
from race_engineer.personal import (briefing_text, find_session, focus_corners,
                                    ledger_coast_baseline, load_personal_data)
from race_engineer.presets import load_presets, match_preset
from race_engineer.qa import answer, parse_intent
from race_engineer.telemetry import Snapshot


def snap(**kw):
    base = dict(timestamp=1000.0, is_connected=True, on_track=True,
                speed_kmh=120.0, lap_completed=1,
                fuel_level_l=10.0, water_temp_c=100.0)
    base.update(kw)
    return Snapshot(**base)


def keys(msgs):
    return [m.key for m in msgs]


def stub_engineer(**cfg):
    base = {"coast_warn_s": 1.6, "power_delay_warn_s": 2.5}
    base.update(cfg)
    return SimpleNamespace(cfg=base)


def feed(advice, eng, samples):
    """samples: list of (timestamp, kwargs) fed through realtime_messages."""
    out = []
    for ts, kw in samples:
        out += advice.realtime_messages(snap(timestamp=ts, **kw), eng)
    return out


def blank_run(t0, seconds, step=0.25):
    """(ts, kwargs) blank-pedal samples from t0 for `seconds`."""
    n = int(seconds / step) + 1
    return [(t0 + i * step, dict(brake=0.0, throttle=0.0)) for i in range(n)]


class TestCoastDetection(unittest.TestCase):
    def setUp(self):
        self.adv = AdviceEngine()
        self.eng = stub_engineer()

    def test_fires_at_threshold_boundary(self):
        msgs = feed(self.adv, self.eng,
                    [(1000.0, dict(brake=0.9, throttle=0.0))]
                    + blank_run(1000.25, 1.5))     # blank reaches 1.5 s
        self.assertEqual(msgs, [])                  # below 1.6 s: silent
        msgs = feed(self.adv, self.eng, blank_run(1002.0, 0.25))
        self.assertEqual([k for k, _ in msgs], ["coast_warn"])
        self.assertIn("いつもより長め", msgs[0][1])

    def test_no_brake_before_no_call(self):
        # Long blank with no braking before it (e.g. lift on a straight).
        msgs = feed(self.adv, self.eng, blank_run(1000.0, 4.0))
        self.assertEqual(msgs, [])

    def test_at_most_two_calls_per_lap(self):
        samples = []
        t = 1000.0
        for _ in range(3):
            samples.append((t, dict(brake=0.9, throttle=0.0)))
            samples += blank_run(t + 0.25, 2.0)
            t += 3.0
            samples.append((t, dict(brake=0.0, throttle=0.9)))  # close episode
            t += 0.25
        msgs = feed(self.adv, self.eng, samples)
        coast = [m for m in msgs if m[0] == "coast_warn"]
        self.assertEqual(len(coast), 2)
        self.assertIn("続いてる", coast[1][1])

    def test_pit_road_disables(self):
        msgs = feed(self.adv, self.eng,
                    [(1000.0, dict(brake=0.9, throttle=0.0, on_pit_road=True))]
                    + [(ts, dict(kw, on_pit_road=True))
                       for ts, kw in blank_run(1000.25, 3.0)])
        self.assertEqual(msgs, [])

    def test_out_lap_and_after_finish_disable(self):
        for kw in (dict(lap_completed=0), dict(session_flags=0x1)):
            adv = AdviceEngine()
            msgs = feed(adv, self.eng,
                        [(1000.0, dict(brake=0.9, throttle=0.0, **kw))]
                        + [(ts, dict(k2, **kw)) for ts, k2 in blank_run(1000.25, 3.0)])
            self.assertEqual(msgs, [], kw)

    def test_power_delay_detection(self):
        samples = [(1000.0, dict(steering_rad=1.5, throttle=0.0, brake=0.0))]
        samples += [(1000.25 + i * 0.25,
                     dict(steering_rad=0.2, throttle=0.0, brake=0.0))
                    for i in range(14)]            # unwound, throttle shut 3.5 s
        msgs = feed(self.adv, self.eng, samples)
        power = [m for m in msgs if m[0] == "power_delay"]
        self.assertEqual(len(power), 1)

    def test_power_delay_short_is_silent(self):
        samples = [(1000.0, dict(steering_rad=1.5, throttle=0.0, brake=0.0))]
        samples += [(1000.25 + i * 0.25,
                     dict(steering_rad=0.2, throttle=0.0, brake=0.0))
                    for i in range(6)]             # only 1.5 s
        samples.append((1002.0, dict(steering_rad=0.1, throttle=0.9, brake=0.0)))
        msgs = feed(self.adv, self.eng, samples)
        self.assertEqual([m for m in msgs if m[0] == "power_delay"], [])


class TestCoastPresets(unittest.TestCase):
    def test_thresholds_per_car(self):
        presets = load_presets()
        cases = {"Mercedes-AMG W13 E Performance": 1.6,
                 "Super Formula SF23 - Toyota": 0.8,
                 "Dallara IR01": 1.8,
                 "FIA F4": 0.8,
                 "Porsche 911 GT3 R": 1.4}
        for car, expected in cases.items():
            preset = match_preset(car, presets)
            self.assertIsNotNone(preset, car)
            self.assertEqual(preset["overrides"].get("coast_warn_s"), expected, car)


class TestPersonalData(unittest.TestCase):
    def setUp(self):
        self.data = load_personal_data()

    def test_bundled_file_has_16_sessions(self):
        self.assertIsNotNone(self.data)
        self.assertEqual(len(self.data["sessions"]), 16)

    def test_find_interlagos_w13(self):
        session = find_session(self.data, "Autodromo Jose Carlos Pace",
                               "Mercedes-AMG W13 E Performance")
        self.assertIsNotNone(session)
        self.assertEqual(session["best_lap_s"], 101.939)
        focus = focus_corners(session, 2)
        self.assertEqual([c["name"] for c in focus], ["Turn 1", "Turn 4"])
        text = briefing_text(session)
        self.assertIn("インテルラゴス", text)
        self.assertIn("Turn 1", text)

    def test_no_data_no_briefing(self):
        self.assertIsNone(find_session(self.data, "Nowhere Circuit", "Unknown Car"))
        self.assertIsNone(briefing_text(None))
        self.assertIsNone(briefing_text(find_session(self.data, "", "")))

    def test_corrupt_file_returns_none(self):
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "personal_data.json"
            bad.write_text("{ this is not json", encoding="utf-8")
            self.assertIsNone(load_personal_data(bad))
            self.assertIsNone(load_personal_data(Path(td) / "missing.json"))

    def test_ledger_baseline(self):
        session = find_session(self.data, "Interlagos",
                               "Mercedes-AMG W13 E Performance")
        total, counted = ledger_coast_baseline(session)
        self.assertEqual(counted, 6)
        self.assertAlmostEqual(total, 10.3, places=1)


class TestBriefingIntegration(unittest.TestCase):
    def eng(self, **cfg):
        base = {"history_enabled": False, "advice_enabled": True}
        base.update(cfg)
        return RaceEngineer(base)

    def test_briefing_fires_once(self):
        with tempfile.TemporaryDirectory() as td:
            e = self.eng(calibration_file=str(Path(td) / "cal.json"))
            s = snap(car_name="Mercedes-AMG W13 E Performance",
                     track_name="Autodromo Jose Carlos Pace")
            msgs = e.evaluate(s)
            self.assertIn("briefing", keys(msgs))
            text = [m.text for m in msgs if m.key == "briefing"][0]
            self.assertIn("Turn 1", text)
            msgs = e.evaluate(snap(timestamp=1001.0,
                                   car_name="Mercedes-AMG W13 E Performance",
                                   track_name="Autodromo Jose Carlos Pace"))
            self.assertNotIn("briefing", keys(msgs))

    def test_no_data_combo_stays_silent(self):
        e = self.eng()
        msgs = e.evaluate(snap(car_name="Unknown Car", track_name="Nowhere"))
        self.assertNotIn("briefing", keys(msgs))

    def test_corrupt_personal_file_engine_still_runs(self):
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "personal_data.json"
            bad.write_text("not json at all", encoding="utf-8")
            e = self.eng(personal_data_file=str(bad))
            self.assertIsNone(e.personal)
            msgs = e.evaluate(snap(car_name="Mercedes-AMG W13 E Performance",
                                   track_name="Autodromo Jose Carlos Pace"))
            self.assertNotIn("briefing", keys(msgs))
            self.assertIn("start", keys(msgs))   # normal operation continues


class TestReportComparison(unittest.TestCase):
    def test_report_includes_ledger_comparison(self):
        with tempfile.TemporaryDirectory() as td:
            e = RaceEngineer({"history_enabled": False, "advice_enabled": True,
                              "calibration_file": str(Path(td) / "cal.json")})
            car = "Mercedes-AMG W13 E Performance"
            track = "Autodromo Jose Carlos Pace"
            e.evaluate(snap(car_name=car, track_name=track))       # briefing
            # One long blank on lap 1, then close it with throttle.
            e.evaluate(snap(timestamp=1000.25, car_name=car, track_name=track,
                            brake=0.9, throttle=0.0))
            for i in range(1, 10):
                e.evaluate(snap(timestamp=1000.25 + i * 0.25, car_name=car,
                                track_name=track, brake=0.0, throttle=0.0))
            e.evaluate(snap(timestamp=1003.0, car_name=car, track_name=track,
                            brake=0.0, throttle=0.9))
            # Lap crossing with a valid lap time.
            e.evaluate(snap(timestamp=1004.0, car_name=car, track_name=track,
                            lap_completed=2, last_lap_time=100.5,
                            best_lap_time=100.5))
            text, _summary = e.build_report()
            self.assertIn("台帳", text)
            self.assertIn("ベストラップ: 台帳", text)
            self.assertIn("ペダルの空白（1ラップ平均）", text)
            self.assertIn("長い空白の回数（1ラップ平均）", text)


class TestCornerMapping(unittest.TestCase):
    def test_detect_braking_zones(self):
        samples = []
        for i in range(100):
            pct = i / 100.0
            brake = 0.9 if any(abs(pct - z) < 0.01 for z in (0.10, 0.35, 0.60)) else 0.0
            samples.append(snap(lap_dist_pct=pct, brake=brake, throttle=0.0))
        zones = detect_braking_zones(samples)
        self.assertEqual(len(zones), 3)
        self.assertAlmostEqual(zones[0], 0.10, places=2)

    def test_build_mapping_order(self):
        corners = build_mapping(["Turn 1", "Turn 2", "Turn 3"], [0.1, 0.35, 0.6])
        self.assertEqual([c["name"] for c in corners],
                         ["Turn 1", "Turn 2", "Turn 3"])
        self.assertEqual([c["brake_pct"] for c in corners], [0.1, 0.35, 0.6])
        for a, b in zip(corners, corners[1:]):
            self.assertLessEqual(a["end_pct"], b["start_pct"] + 1e-9)

    def test_precall_and_measurement(self):
        with tempfile.TemporaryDirectory() as td:
            mapper = CornerMapper(Path(td) / "cal.json")
            corners = build_mapping(["Turn 1", "Turn 2"], [0.10, 0.50])
            mapper.save_entry("Autodromo Jose Carlos Pace", "W13", corners)
            self.assertTrue(mapper.set_session("Autodromo Jose Carlos Pace",
                                               ["Turn 1"]))
            events = mapper.collect(snap(lap_dist_pct=0.04))
            self.assertEqual([k for k, _ in events], ["corner_precall"])
            self.assertIn("Turn 1", events[0][1])
            events = mapper.collect(snap(timestamp=1000.25, lap_dist_pct=0.045))
            self.assertEqual(events, [])            # once per lap
            # Measure blank time inside Turn 1's window [0.05, 0.30).
            # Continuous 4 Hz samples: 3 intervals of 0.25 s accumulate.
            for i in range(3):
                mapper.collect(snap(timestamp=1000.5 + i * 0.25,
                                    lap_dist_pct=0.10, brake=0.0, throttle=0.0))
            measured = mapper.corner_coast_for_lap(1)
            self.assertAlmostEqual(measured.get("Turn 1", 0.0), 0.75, places=2)

    def test_calibration_feed_assigns_names_in_order(self):
        mapper = CornerMapper()
        names = ["Turn 1", "Turn 2"]
        result = None
        t = 2000.0
        for i in range(100):
            pct = i / 100.0
            brake = 0.9 if any(abs(pct - z) < 0.01 for z in (0.10, 0.50)) else 0.0
            result = mapper.calibration_feed(
                snap(timestamp=t + i * 0.25, lap_dist_pct=pct, brake=brake,
                     throttle=0.0, lap_completed=1),
                names, "Interlagos", "W13")
            self.assertIsNone(result)
        result = mapper.calibration_feed(
            snap(timestamp=t + 30.0, lap_completed=2), names, "Interlagos", "W13")
        self.assertIsNotNone(result)
        self.assertEqual([c["name"] for c in result["corners"]], names)
        self.assertEqual(len(result["zones"]), 2)


class TestQaFocus(unittest.TestCase):
    def test_intent(self):
        self.assertEqual(parse_intent("今日の重点は？"), "focus")

    def test_answer_with_data(self):
        e = RaceEngineer({"history_enabled": False})
        s = snap(car_name="Mercedes-AMG W13 E Performance",
                 track_name="Autodromo Jose Carlos Pace")
        text = answer("今日の重点は？", s, e)
        self.assertIn("Turn 1", text)

    def test_answer_without_data(self):
        e = RaceEngineer({"history_enabled": False, "personal_data_enabled": False})
        text = answer("今日の重点は？", snap(), e)
        self.assertIn("台帳にまだデータがない", text)


if __name__ == "__main__":
    unittest.main()
