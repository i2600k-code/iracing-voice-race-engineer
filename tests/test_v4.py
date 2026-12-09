import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from race_engineer.engineer import RaceEngineer
from race_engineer.presets import load_presets, match_preset
from race_engineer.qa import answer, parse_intent
from race_engineer.sectors import SectorTracker
from race_engineer.telemetry import Snapshot


def snap(**kw):
    base = dict(timestamp=1000.0, is_connected=True, on_track=True,
                fuel_level_l=10.0, water_temp_c=100.0, oil_press_bar=3.5,
                rpm=5000, lap_completed=1, laps_remain=9)
    base.update(kw)
    return Snapshot(**base)


def keys(msgs):
    return [m.key for m in msgs]


class TestFlags(unittest.TestCase):
    def test_yellow_rising_edge_only(self):
        eng = RaceEngineer()
        eng.evaluate(snap(session_flags=0x4))
        msgs = eng.evaluate(snap(timestamp=1001.0, session_flags=0x8))
        self.assertIn("flag_yellow", keys(msgs))
        msgs = eng.evaluate(snap(timestamp=1002.0, session_flags=0x8))
        self.assertNotIn("flag_yellow", keys(msgs))  # still up: no repeat

    def test_caution_beats_local_yellow(self):
        eng = RaceEngineer()
        msgs = eng.evaluate(snap(session_flags=0x4000 | 0x8))
        self.assertIn("flag_caution", keys(msgs))
        self.assertNotIn("flag_yellow", keys(msgs))

    def test_black_and_blue(self):
        eng = RaceEngineer()
        self.assertIn("flag_black", keys(eng.evaluate(snap(session_flags=0x10000))))
        eng2 = RaceEngineer()
        self.assertIn("flag_blue", keys(eng2.evaluate(snap(session_flags=0x20))))

    def test_white_then_checkered(self):
        eng = RaceEngineer()
        self.assertIn("flag_white", keys(eng.evaluate(snap(session_flags=0x2))))
        msgs = eng.evaluate(snap(timestamp=2000.0, session_flags=0x1))
        self.assertIn("flag_checkered", keys(msgs))

    def test_green_after_yellow_is_restart(self):
        eng = RaceEngineer()
        eng.evaluate(snap(session_flags=0x8))
        msgs = eng.evaluate(snap(timestamp=1001.0, session_flags=0x4))
        self.assertIn("flag_green", keys(msgs))
        eng2 = RaceEngineer()
        msgs = eng2.evaluate(snap(session_flags=0x4))  # green from nothing: silent
        self.assertNotIn("flag_green", keys(msgs))


class TestIncidents(unittest.TestCase):
    def test_first_sighting_is_baseline(self):
        eng = RaceEngineer()
        msgs = eng.evaluate(snap(incident_count=5))
        self.assertNotIn("incident", keys(msgs))

    def test_increase_announced(self):
        eng = RaceEngineer()
        eng.evaluate(snap(incident_count=0))
        msgs = eng.evaluate(snap(timestamp=1001.0, incident_count=2))
        self.assertIn("incident", keys(msgs))
        self.assertIn("2ポイント", msgs[[m.key for m in msgs].index("incident")].text)


class TestPresets(unittest.TestCase):
    def test_match_gt3(self):
        presets = load_presets()
        p = match_preset("Porsche 911 GT3 R (992)", presets)
        self.assertIsNotNone(p)
        self.assertEqual(p["name"], "GT3/GT4")
        self.assertEqual(p["overrides"]["water_temp_warn_c"], 112.0)

    def test_match_w13_users_main_car(self):
        presets = load_presets()
        p = match_preset("Mercedes-AMG W13 E Performance", presets)
        self.assertIsNotNone(p)
        self.assertEqual(p["name"], "Mercedes-AMG W13")
        # W13 must win over the generic Formula preset.
        self.assertEqual(p["overrides"]["tire_temp_warn_c"], 120.0)

    def test_match_mx5_japanese(self):
        presets = load_presets()
        self.assertIsNotNone(match_preset("Global Mazda MX-5 Cup", presets))

    def test_no_match(self):
        self.assertIsNone(match_preset("Unknown Car X", load_presets()))
        self.assertIsNone(match_preset("", load_presets()))

    def test_engineer_applies_once(self):
        eng = RaceEngineer()
        msgs = eng.evaluate(snap(car_name="Porsche 911 GT3 R"))
        self.assertIn("car_preset", keys(msgs))
        self.assertEqual(eng.cfg["water_temp_warn_c"], 112.0)
        msgs = eng.evaluate(snap(timestamp=1001.0, car_name="Porsche 911 GT3 R"))
        self.assertNotIn("car_preset", keys(msgs))


def drive_lap(tracker, lap_completed, sector_times, lap_time=None, steps=60):
    """Feed one synthetic lap with the given sector durations.

    Sectors are equal-distance thirds; the lap clock advances piecewise so
    each third of the distance takes exactly its sector duration.
    """
    total = sum(sector_times)
    lap_time = total if lap_time is None else lap_time
    cum = [0.0]
    for s in sector_times:
        cum.append(cum[-1] + s)
    for i in range(steps + 1):
        pct = i / steps
        seg = min(2, int(pct * 3))
        seg_start_pct = seg / 3
        frac = (pct - seg_start_pct) / (1 / 3)
        t = cum[seg] + frac * sector_times[seg]
        tracker.collect(snap(lap_completed=lap_completed, lap_dist_pct=pct,
                             lap_current_time=t, last_lap_time=0.0))
    # crossing sample: next lap begins, official lap time is reported
    tracker.collect(snap(lap_completed=lap_completed + 1, lap_dist_pct=0.0,
                         lap_current_time=0.1, last_lap_time=lap_time))


class TestSectors(unittest.TestCase):
    def test_two_laps_and_weakest(self):
        tr = SectorTracker()
        drive_lap(tr, 0, [30.0, 30.0, 30.0])
        self.assertEqual(tr.valid_laps, 1)
        drive_lap(tr, 1, [30.0, 32.5, 30.0])
        self.assertEqual(tr.valid_laps, 2)
        weak = tr.weakest_sector()
        self.assertIsNotNone(weak)
        self.assertEqual(weak[0], 2)
        self.assertAlmostEqual(weak[1], 2.5, places=1)
        self.assertAlmostEqual(tr.theoretical_best(), 90.0, places=1)

    def test_invalid_lap_rejected(self):
        tr = SectorTracker()
        drive_lap(tr, 0, [30.0, 30.0, 30.0], lap_time=120.0)  # sum mismatch
        self.assertEqual(tr.valid_laps, 0)


class TestQaV4(unittest.TestCase):
    def test_sector_intent_with_spaced_text(self):
        self.assertEqual(parse_intent("セクター タイムは？"), "sector")
        self.assertEqual(parse_intent("インシデントは？"), "incident")

    def test_sector_answer_no_data(self):
        eng = RaceEngineer()
        self.assertIn("まだ揃っていない", answer("セクターは？", snap(), eng))

    def test_incident_answer(self):
        eng = RaceEngineer()
        self.assertIn("3ポイント", answer("インシデントは？", snap(incident_count=3), eng))
        self.assertIn("クリーン", answer("インシデントは？", snap(incident_count=0), eng))


class TestVoskFallback(unittest.TestCase):
    def test_missing_model_switches_to_google_path(self):
        # No vosk module and no model here: _recognize must raise only
        # after marking vosk failed, so the caller can fall back cleanly.
        import io
        import wave
        from race_engineer.voice_input import VoiceListener
        vl = VoiceListener("speech", lambda q: None, recognizer="vosk",
                           vosk_model_path="/nonexistent/model")
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(16000)
            wf.writeframes(b"\x00\x00" * 1600)
        buf.seek(0)
        try:
            vl._recognize(b"\x00\x00" * 1600, buf)
        except Exception:
            pass  # google path also unavailable offline here; either way:
        self.assertTrue(vl._vosk_failed)


if __name__ == "__main__":
    unittest.main()
