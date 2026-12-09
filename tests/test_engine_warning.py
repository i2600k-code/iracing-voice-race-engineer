import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from race_engineer.engineer import RaceEngineer
from race_engineer.telemetry import Snapshot


def snap(**kw):
    base = dict(timestamp=1000.0, is_connected=True, on_track=True,
                fuel_level_l=10.0, water_temp_c=100.0, oil_press_bar=3.5,
                rpm=5000, lap_completed=1, laps_remain=9)
    base.update(kw)
    return Snapshot(**base)


def has_warning(msgs):
    return any(m.key == "engine_warning" for m in msgs)


class TestEngineWarningBits(unittest.TestCase):
    def test_pit_limiter_only_never_warns(self):
        eng = RaceEngineer()
        for i in range(12):  # 3 s of samples, limiter bit only
            msgs = eng.evaluate(snap(timestamp=1000.0 + i * 0.25, engine_warnings=0x10))
        self.assertFalse(has_warning(msgs))

    def test_rev_limiter_only_never_warns(self):
        eng = RaceEngineer()
        for i in range(12):
            msgs = eng.evaluate(snap(timestamp=1000.0 + i * 0.25, engine_warnings=0x20))
        self.assertFalse(has_warning(msgs))

    def test_fault_bit_must_persist_two_seconds(self):
        eng = RaceEngineer()
        # 1 second of oil-pressure warning: not yet
        for i in range(4):
            msgs = eng.evaluate(snap(timestamp=1000.0 + i * 0.25, engine_warnings=0x04))
        self.assertFalse(has_warning(msgs))
        # sustained past 2 s: warns
        warned = False
        for i in range(4, 14):
            msgs = eng.evaluate(snap(timestamp=1000.0 + i * 0.25, engine_warnings=0x04))
            warned = warned or has_warning(msgs)
        self.assertTrue(warned)

    def test_fault_with_engine_off_never_warns(self):
        eng = RaceEngineer()
        for i in range(12):
            msgs = eng.evaluate(snap(timestamp=1000.0 + i * 0.25,
                                     engine_warnings=0x04, rpm=0))
        self.assertFalse(has_warning(msgs))

    def test_flickering_fault_resets_timer(self):
        eng = RaceEngineer()
        warned = False
        t = 1000.0
        for cycle in range(4):  # 1 s on, 0.25 s off, repeated: never 2 s sustained
            for _ in range(4):
                msgs = eng.evaluate(snap(timestamp=t, engine_warnings=0x04)); t += 0.25
                warned = warned or has_warning(msgs)
            msgs = eng.evaluate(snap(timestamp=t, engine_warnings=0x0)); t += 0.25
        self.assertFalse(warned)


if __name__ == "__main__":
    unittest.main()
