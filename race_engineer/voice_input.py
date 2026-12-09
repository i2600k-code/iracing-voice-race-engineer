"""Driver voice input (push-to-talk) + console fallback.

Backends:
- "console": questions are typed lines on stdin. Zero dependencies; this is
  how Q&A is demoed (qa_demo.py) and it also works as a fallback in the car
  if a co-driver / second keyboard is used.
- "speech": microphone push-to-talk. Hold the hotkey (default F9, needs
  the `keyboard` package) and speak; release to send. Recording uses
  `sounddevice` -- deliberately NOT PyAudio: PyAudio has no prebuilt wheel
  for current Python versions and its source build fails on a stock
  Windows PC (needs Visual C++ Build Tools), which is exactly what
  happened on the first real-machine trial of v3. `sounddevice` ships
  wheels with the PortAudio library bundled. Recognition itself is
  SpeechRecognition's Google Web Speech (online, ja-JP) over the recorded
  WAV, so no PyAudio is involved anywhere.

Any failure degrades to a printed notice, never a crash: the engineer loop
keeps announcing regardless of the microphone.
"""
from __future__ import annotations

import threading


class VoiceListener:
    def __init__(self, backend: str, on_question, hotkey: str = "f9",
                 recognizer: str = "google", vosk_model_path: str | None = None):
        self.backend = backend
        self.on_question = on_question
        self.hotkey = hotkey
        self.recognizer = recognizer          # "google" (online) | "vosk" (offline)
        self.vosk_model_path = vosk_model_path
        self._vosk_model = None
        self._vosk_failed = False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="voice-input")

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _run(self):
        if self.backend == "speech":
            try:
                self._run_speech()
                return
            except Exception as exc:
                # Microphone / recogniser problems must not kill Q&A:
                # fall back to typing questions in this window.
                print(f"[voice-input] microphone unavailable ({exc}); "
                      "falling back to typing questions in this window.", flush=True)
        try:
            self._run_console()
        except Exception as exc:
            print(f"[voice-input disabled] {exc}", flush=True)

    # -- console ---------------------------------------------------------
    def _run_console(self):
        print("Q&A ready: type a question and press Enter (e.g. 燃料あと何周？)", flush=True)
        while not self._stop.is_set():
            try:
                line = input()
            except EOFError:
                return
            if line.strip():
                self.on_question(line.strip())

    def _wait_for_press(self, keyboard) -> bool:
        """Poll for the hotkey (the `keyboard` package's wait() has no
        timeout parameter -- passing one crashed v3.1 on the real machine).
        Returns False when stopping."""
        while not self._stop.is_set():
            if keyboard.is_pressed(self.hotkey):
                return True
            if self._stop.wait(0.05):
                return False
        return False

    # -- recognition ---------------------------------------------------------
    def _find_vosk_model(self) -> str | None:
        from pathlib import Path
        roots = [Path.cwd(), Path(__file__).resolve().parent.parent]
        for root in roots:
            for name in ("vosk-model-ja", "vosk-model-small-ja-0.22", "vosk-model-ja-0.22"):
                if (root / name).is_dir():
                    return str(root / name)
        return None

    def _recognize_vosk(self, pcm: bytes) -> str:
        """Offline recognition with Vosk (Japanese small model)."""
        import json

        import vosk

        if self._vosk_model is None:
            path = self.vosk_model_path or self._find_vosk_model()
            if not path:
                raise FileNotFoundError(
                    "Voskモデルフォルダ（vosk-model-ja）が見つかりません")
            vosk.SetLogLevel(-1)
            self._vosk_model = vosk.Model(path)
        rec = vosk.KaldiRecognizer(self._vosk_model, 16000)
        rec.AcceptWaveform(pcm)
        result = json.loads(rec.FinalResult())
        return (result.get("text") or "").strip()

    def _recognize(self, pcm: bytes, wav_buf) -> str:
        """Vosk first when selected; any Vosk problem switches permanently
        to Google (online), and if that is unavailable the caller falls
        back to typing. The driver always ends up with a working input."""
        if self.recognizer == "vosk" and not self._vosk_failed:
            try:
                return self._recognize_vosk(pcm)
            except Exception as exc:
                self._vosk_failed = True
                print(f"[voice-input] offline recognition unavailable ({exc}); "
                      "switching to online recognition.", flush=True)
        import speech_recognition as sr
        recogniser = sr.Recognizer()
        with sr.AudioFile(wav_buf) as source:
            audio = recogniser.record(source)
        return recogniser.recognize_google(audio, language="ja-JP")

    # -- microphone --------------------------------------------------------
    def _run_speech(self):
        import io
        import wave

        import keyboard
        import sounddevice as sd

        # Fail fast (and fall back to typing) when there is no input device.
        sd.query_devices(kind="input")

        sample_rate = 16000
        print(f"Q&A ready: hold {self.hotkey.upper()} and speak (e.g. 燃料あと何周？)", flush=True)
        while not self._stop.is_set():
            if not self._wait_for_press(keyboard):
                return

            # Record raw 16-bit mono while the key is held (max ~8 s).
            frames: list[bytes] = []

            def _cb(indata, n_frames, time_info, status):
                frames.append(bytes(indata))

            with sd.RawInputStream(samplerate=sample_rate, channels=1,
                                   dtype="int16", callback=_cb):
                waited = 0.0
                while keyboard.is_pressed(self.hotkey) and waited < 8.0:
                    if self._stop.wait(0.05):
                        return
                    waited += 0.05
            pcm = b"".join(frames)
            if len(pcm) < sample_rate // 2:  # shorter than ~0.25 s: accidental tap
                continue

            buf = io.BytesIO()
            with wave.open(buf, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sample_rate)
                wf.writeframes(pcm)
            buf.seek(0)
            try:
                text = self._recognize(pcm, buf)
            except Exception:
                print("[voice-input] could not understand that; try again.", flush=True)
                continue
            if text:
                print(f"[DRIVER] {text}", flush=True)
                self.on_question(text)
