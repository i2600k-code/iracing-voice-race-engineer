import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from race_engineer.voice_input import VoiceListener


class FakeKeyboard:
    """is_pressed returns True starting from the Nth poll."""
    def __init__(self, press_on_poll):
        self.press_on_poll = press_on_poll
        self.polls = 0

    def is_pressed(self, key):
        self.polls += 1
        return self.polls >= self.press_on_poll


class TestWaitForPress(unittest.TestCase):
    def test_detects_press(self):
        vl = VoiceListener("speech", lambda q: None)
        self.assertTrue(vl._wait_for_press(FakeKeyboard(press_on_poll=3)))

    def test_stop_interrupts_wait(self):
        vl = VoiceListener("speech", lambda q: None)
        vl.stop()
        self.assertFalse(vl._wait_for_press(FakeKeyboard(press_on_poll=10 ** 9)))

    def test_no_keyboard_wait_api_used(self):
        # Regression guard for the v3.1 real-machine crash:
        # keyboard.wait() has no `timeout` argument.
        import inspect
        from race_engineer import voice_input
        self.assertNotIn("keyboard.wait(", inspect.getsource(voice_input))


if __name__ == "__main__":
    unittest.main()
