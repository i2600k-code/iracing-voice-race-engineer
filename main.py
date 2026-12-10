#!/usr/bin/env python3
"""iRacing Race Engineer MVP - entry point.

Real race (Windows, iRacing running):
    python main.py                      # pyttsx3 voice if installed, else console
    python main.py --speech voicevox    # VOICEVOX voice

Demo / development (any OS, no iRacing):
    python main.py --mock               # simulated 12-lap race, console output
    python main.py --mock --speech pyttsx3

Keys: Ctrl+C to quit.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from race_engineer.engineer import INFO, WARNING, RaceEngineer
from race_engineer.qa import answer as qa_answer
from race_engineer.speech import Speaker
from race_engineer.telemetry import IRacingSource, MockSource
from race_engineer.voice_input import VoiceListener

POLL_HZ = 4          # engineer evaluation rate; telemetry itself is 60 Hz
                     # but radio calls only need a few checks per second


def load_config(path: str | None) -> dict:
    if not path:
        default = Path(__file__).parent / "config.json"
        path = str(default) if default.exists() else None
    if path:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return {}


def main() -> int:
    ap = argparse.ArgumentParser(description="iRacing Race Engineer MVP")
    ap.add_argument("--mock", action="store_true", help="use simulated telemetry (demo)")
    ap.add_argument("--speech", choices=["console", "pyttsx3", "powershell", "voicevox"], default=None,
                    help="speech backend (default: pyttsx3 for real, console for mock)")
    ap.add_argument("--config", default=None, help="path to config.json")
    ap.add_argument("--duration", type=float, default=0,
                    help="stop after N seconds (0 = run until Ctrl+C / race end)")
    ap.add_argument("--qa", action="store_true",
                    help="enable driver Q&A (ask questions, engineer answers by voice)")
    ap.add_argument("--qa-backend", choices=["auto", "console", "speech"], default="auto",
                    help="Q&A input: auto = microphone if available, else console typing")
    ap.add_argument("--advice", action="store_true",
                    help="enable the v3 advice edition (one driving advice per lap)")
    ap.add_argument("--calibrate", action="store_true",
                    help="v7 Phase 2: record a corner calibration lap -- braking "
                         "zones are matched to the ledger corner order and saved "
                         "to corners_calibration.json (implies --advice)")
    ap.add_argument("--qa-recognizer", choices=["google", "vosk"], default="google",
                    help="speech recogniser: google (online) or vosk (offline, needs a model folder)")
    ap.add_argument("--speech-device", default=None,
                    help="voice output device: number from --list-devices, or part of its name "
                         "(default: Windows default device; also settable as speech_device in config.json)")
    ap.add_argument("--list-devices", action="store_true",
                    help="list audio output devices and exit")
    args = ap.parse_args()

    if args.list_devices:
        try:
            from race_engineer.speech import list_output_devices
            devices = list_output_devices()
        except Exception as exc:
            print(f"デバイス一覧を取得できませんでした: {exc}")
            print("sounddevice が必要です: pip install sounddevice")
            return 1
        print("音声の出力先デバイス:")
        for idx, name in devices:
            print(f"  [{idx}] {name}")
        print("使う番号を --speech-device 番号 で指定するか、config.json の speech_device に番号か名前の一部を書いてください。")
        return 0

    speech = args.speech or ("console" if args.mock else "pyttsx3")
    source = MockSource(fast=True) if args.mock else IRacingSource()
    config = load_config(args.config)
    if args.advice:
        config["advice_enabled"] = True
    if args.calibrate:
        config["advice_enabled"] = True
        config["calibrate_corners"] = True
        print("Corner calibration mode (v7): drive a full lap at speed; the "
              "braking zones will be matched to the ledger corner order and "
              "saved to corners_calibration.json.")
    engineer = RaceEngineer(config)
    speech_device = args.speech_device or config.get("speech_device") or None
    speaker = Speaker(backend=speech, output_device=speech_device)
    if speech_device:
        print(f"Voice output device selector: {speech_device}")

    latest = {"snap": None}
    listener = None
    if args.qa:
        backend = args.qa_backend
        if backend == "auto":
            try:
                import speech_recognition  # noqa: F401
                backend = "speech"
            except ImportError:
                backend = "console"

        def on_question(text: str):
            speaker.say(WARNING, qa_answer(text, latest["snap"], engineer))

        listener = VoiceListener(backend=backend, on_question=on_question,
                                 recognizer=args.qa_recognizer)
        listener.start()
        print(f"Q&A enabled (input={backend}, recognizer={args.qa_recognizer})")

    print(f"Race Engineer starting (source={'mock' if args.mock else 'iRacing'}, speech={speech})")
    print("Waiting for telemetry... Ctrl+C to quit.")

    # Diagnostic log next to this script: lap crossings, messages and errors.
    # If announcements stop, this file shows exactly where it stopped.
    log_path = Path(__file__).parent / "race_engineer.log"
    log_file = open(log_path, "a", encoding="utf-8")

    def log(text: str):
        line = f"{time.strftime('%H:%M:%S')} {text}"
        try:
            log_file.write(line + "\n")
            log_file.flush()
        except Exception:
            pass

    log(f"=== start source={'mock' if args.mock else 'iRacing'} speech={speech} qa={args.qa} advice={args.advice} ===")
    started = time.time()
    announced_wait = False
    last_logged_lap = -1
    last_regen_gain = None   # v5.3 diagnostic: does the recharge switch move this?
    try:
        while True:
            snap = source.read()
            if not snap.is_connected:
                if not announced_wait:
                    print("iRacingに接続できません。セッションに入ってから待ってください...")
                    announced_wait = True
                time.sleep(1.0)
                continue
            announced_wait = False
            latest["snap"] = snap
            # v5.3 diagnostic: log every dcMGUKRegenGain change so a test
            # run can show whether the separate recharge rotary switch
            # shows up in this value (no dedicated recharge variable
            # exists in the session's telemetry list).
            if snap.ers_regen_gain is not None:
                if last_regen_gain is None:
                    log(f"ers_regen_gain initial: {snap.ers_regen_gain}")
                elif abs(snap.ers_regen_gain - last_regen_gain) > 1e-9:
                    log(f"ers_regen_gain changed: {last_regen_gain} -> {snap.ers_regen_gain}")
                    print(f"[telemetry] dcMGUKRegenGain: {last_regen_gain} -> {snap.ers_regen_gain}",
                          flush=True)
                last_regen_gain = snap.ers_regen_gain
            if snap.lap_completed != last_logged_lap:
                last_logged_lap = snap.lap_completed
                log(f"lap_completed={snap.lap_completed} last_lap={snap.last_lap_time:.2f} "
                    f"laps_remain={snap.laps_remain} fuel={snap.fuel_level_l:.2f} "
                    f"position={snap.position} on_track={snap.on_track} "
                    f"rpm={snap.rpm:.0f} engine_warnings={snap.engine_warnings} "
                    f"track={snap.track_name!r} ers_soc={snap.ers_soc} "
                    f"ers_mode={snap.ers_mode} pit_limit={snap.pit_speed_limit_kmh} "
                    f"drs={snap.drs_status} compound={snap.tire_compound_name!r} "
                    f"track_temp={snap.track_temp_c} bb={snap.brake_bias}")
            try:
                messages = engineer.evaluate(snap)
            except Exception as exc:  # one bad sample must not end the race
                log(f"evaluate error (ignored): {exc!r}")
                print(f"[engineer error, continuing] {exc}", flush=True)
                messages = []
            for msg in messages:
                log(f"say[{msg.key}]: {msg.text}")
                speaker.say(msg.priority, msg.text)
            if args.mock and snap.lap_completed >= 12:
                time.sleep(2.0)
                print("Mock race finished.")
                break
            if args.duration and time.time() - started >= args.duration:
                break
            time.sleep(1.0 / POLL_HZ)
    except KeyboardInterrupt:
        print("\nRace Engineer stopped.")
    finally:
        # Post-run review (v5): write the report file next to this script
        # and read a one-line summary aloud before shutting down.
        try:
            report_text, report_summary = engineer.build_report()
            if report_text:
                rp = Path(__file__).parent / f"report_{time.strftime('%Y%m%d_%H%M%S')}.txt"
                rp.write_text(report_text, encoding="utf-8")
                print(report_text)
                print(f"走行レポートを保存しました: {rp.name}")
                log(f"report saved: {rp.name}")
                if report_summary:
                    speaker.say(INFO, report_summary)
                    speaker.wait_idle(15)
        except Exception as exc:
            print(f"[report error, ignored] {exc}", flush=True)
        if listener is not None:
            listener.stop()
        speaker.close()
        source.close()
        try:
            log_file.close()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
