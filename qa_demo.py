#!/usr/bin/env python3
"""Q&A demo without iRacing or a microphone.

A simulated race runs in the background. Type a question, press Enter,
and the engineer answers in the console:

    燃料あと何周？
    タイヤどう？
    ピットした方がいい？
    状況を教えて

Type 終了 (or Ctrl+C) to quit. The demo pre-seeds the learned fuel
consumption (1.55 L/lap, the mock's true value) so fuel and pit answers
work from the first lap; the real app learns it after two laps.
"""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from race_engineer.engineer import RaceEngineer
from race_engineer.qa import answer
from race_engineer.telemetry import MockSource


def main() -> int:
    source = MockSource(fast=True)
    engineer = RaceEngineer()
    engineer.fuel_per_lap_l = 1.55  # demo preset, see docstring
    latest = {"snap": None}

    def pump():
        while True:
            snap = source.read()
            engineer.evaluate(snap)  # keeps fuel learning / state fresh
            latest["snap"] = snap
            time.sleep(0.25)

    threading.Thread(target=pump, daemon=True).start()
    print("Q&A demo started. Ask things like: 燃料あと何周？ / タイヤどう？ / ピットした方がいい？ / 状況を教えて")
    try:
        while True:
            q = input("DRIVER> ").strip()
            if q in ("終了", "exit", "quit"):
                break
            if q:
                print(f"[ENGINEER] {answer(q, latest['snap'], engineer)}")
    except (KeyboardInterrupt, EOFError):
        pass
    print("Q&A demo finished.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
