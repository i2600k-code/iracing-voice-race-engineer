import io
import sys
import unittest
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from race_engineer.speech import Speaker, resolve_output_device

FAKE_DEVICES = [
    {"name": "Microphone (USB Headset)", "max_output_channels": 0, "max_input_channels": 1},
    {"name": "Speakers (Realtek Audio)", "max_output_channels": 2, "max_input_channels": 0},
    {"name": "Headset Earphone (USB Headset)", "max_output_channels": 2, "max_input_channels": 0},
]


class FakeSD:
    """Minimal stand-in for the sounddevice module."""
    def query_devices(self, idx=None):
        if idx is not None:
            return FAKE_DEVICES[idx]
        return FAKE_DEVICES

    class RawOutputStream:
        instances = []
        def __init__(self, samplerate, channels, dtype, device=None):
            self.samplerate, self.channels, self.dtype, self.device = samplerate, channels, dtype, device
            self.written = b""
            FakeSD.RawOutputStream.instances.append(self)
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def write(self, frames):
            self.written += frames


class TestResolve(unittest.TestCase):
    def test_none_selector(self):
        self.assertIsNone(resolve_output_device(FakeSD(), None))
        self.assertIsNone(resolve_output_device(FakeSD(), ""))

    def test_by_index_skips_input_only(self):
        self.assertEqual(resolve_output_device(FakeSD(), "2"), 2)
        with self.assertRaises(ValueError):
            resolve_output_device(FakeSD(), "0")  # input-only device

    def test_by_name_fragment(self):
        self.assertEqual(resolve_output_device(FakeSD(), "realtek"), 1)
        self.assertEqual(resolve_output_device(FakeSD(), "Earphone"), 2)

    def test_no_match_raises(self):
        with self.assertRaises(ValueError):
            resolve_output_device(FakeSD(), "nonexistent")


def make_wav_bytes(frames=8000):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x01\x00" * frames)
    return buf.getvalue()


class TestPlayback(unittest.TestCase):
    def setUp(self):
        FakeSD.RawOutputStream.instances = []
        self._real = sys.modules.get("sounddevice")
        sys.modules["sounddevice"] = FakeSD()

    def tearDown(self):
        if self._real is None:
            sys.modules.pop("sounddevice", None)
        else:
            sys.modules["sounddevice"] = self._real

    def test_play_wav_to_chosen_device(self):
        sp = Speaker(backend="powershell", output_device="2")
        sp._play_wav_bytes(make_wav_bytes())
        streams = FakeSD.RawOutputStream.instances
        self.assertEqual(len(streams), 1)
        self.assertEqual(streams[0].device, 2)
        self.assertEqual(streams[0].samplerate, 16000)
        self.assertEqual(len(streams[0].written), 16000)  # all frames streamed
        sp.close()

    def test_bad_selector_falls_back_to_default(self):
        sp = Speaker(backend="powershell", output_device="no-such-device")
        self.assertIsNone(sp._resolved_device())  # no exception, default device
        sp.close()

    def test_powershell_script_modes(self):
        self.assertIn("SetOutputToWaveFile", Speaker._powershell_script(to_wav_file=True))
        self.assertNotIn("SetOutputToWaveFile", Speaker._powershell_script(to_wav_file=False))
        self.assertIn("Speak($env:ENGINEER_TEXT)", Speaker._powershell_script(to_wav_file=False))


if __name__ == "__main__":
    unittest.main()
