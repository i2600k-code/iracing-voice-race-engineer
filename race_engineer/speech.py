"""Speech output backends.

- console  : prints [ENGINEER] ... (default; works everywhere, used in demos)
- powershell: Windows-native System.Speech in a fresh process per utterance.
             Most robust route on Windows; used by the v2.2 Q&A launcher.
- pyttsx3  : offline TTS. On Windows this uses SAPI5, so a Japanese voice
             installed in Windows is spoken with no network and low latency.
- voicevox : POSTs to a local VOICEVOX engine (default http://127.0.0.1:50021)
             and plays the WAV. Nicer Japanese voice, slightly more latency.

Speech runs on a worker thread with a priority queue: a CRITICAL message
jumps ahead of queued INFO messages so warnings are never stuck behind a
routine lap report.

Output device selection (v4.2): System.Speech can only play to the
Windows default device, so when the user picks a device the PowerShell
route synthesises to a WAV file instead and the WAV is played through
`sounddevice` (PortAudio) to the chosen output. VOICEVOX WAVs take the
same path when a device is set. With no device selected, behaviour is
exactly as before (default device).
"""
from __future__ import annotations

import heapq
import itertools
import threading


def list_output_devices() -> list[tuple[int, str]]:
    """[(index, name)] of audio OUTPUT devices, via sounddevice."""
    import sounddevice as sd
    return [(i, d.get("name", ""))
            for i, d in enumerate(sd.query_devices())
            if d.get("max_output_channels", 0) > 0]


def resolve_output_device(sd, selector) -> int | None:
    """Resolve a user selector (index number or name fragment) to a
    sounddevice output index. None selector -> None (default device).
    Raises ValueError when the selector matches nothing."""
    if selector is None or str(selector).strip() == "":
        return None
    outputs = [(i, d) for i, d in enumerate(sd.query_devices())
               if d.get("max_output_channels", 0) > 0]
    s = str(selector).strip()
    if s.isdigit():
        idx = int(s)
        if any(i == idx for i, _ in outputs):
            return idx
        raise ValueError(f"output device index {idx} not found")
    for i, d in outputs:
        if s.lower() in str(d.get("name", "")).lower():
            return i
    raise ValueError(f"no output device matching {selector!r}")


class Speaker:
    def __init__(self, backend: str = "console", voicevox_speaker: int = 3,
                 output_device=None):
        self.backend = backend
        self.voicevox_speaker = voicevox_speaker
        self.output_device = output_device  # None | index | name fragment
        self._device_index: int | None = None
        self._device_resolved = False
        self._queue: list = []
        self._counter = itertools.count()
        self._cv = threading.Condition()
        self._stop = False
        self._pending = 0        # queued + currently-speaking utterances
        self._engine = None
        self._thread = threading.Thread(target=self._run, daemon=True, name="speech")
        self._thread.start()

    def say(self, priority: int, text: str):
        with self._cv:
            self._pending += 1
            heapq.heappush(self._queue, (priority, next(self._counter), text))
            self._cv.notify()

    def wait_idle(self, timeout: float = 10.0):
        """Block until every queued utterance has been spoken (or timeout).

        Used at shutdown so the post-run report summary is actually heard
        before the process exits.
        """
        import time as _time
        end = _time.time() + timeout
        while _time.time() < end:
            with self._cv:
                if self._pending <= 0:
                    return
            _time.sleep(0.1)

    def _run(self):
        while True:
            with self._cv:
                while not self._queue and not self._stop:
                    self._cv.wait(timeout=0.5)
                if self._stop:
                    return
                if not self._queue:
                    continue
                _, _, text = heapq.heappop(self._queue)
            try:
                self._speak(text)
                self._log_result("OK", text)
            except Exception as exc:  # never let TTS kill the engineer loop
                print(f"[speech error] {exc} :: {text}", flush=True)
                self._log_result(f"ERROR {exc!r}", text)
                try:
                    with open("speech_errors.log", "a", encoding="utf-8") as f:
                        f.write(f"{exc!r} :: {text}\n")
                except Exception:
                    pass
            finally:
                with self._cv:
                    self._pending = max(0, self._pending - 1)

    def _log_result(self, status: str, text: str):
        """Append the outcome of every utterance to speech.log.

        This is the decisive record for 'text shown but no voice' reports:
        OK means the Windows speech call completed, ERROR means it failed
        (and says why). Written to the folder the app was launched from.
        """
        try:
            import time
            with open("speech.log", "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%H:%M:%S')} [{self.backend}] {status} :: {text}\n")
        except Exception:
            pass

    def _speak(self, text: str):
        # Always echo to the window (and any redirected log) so the user can
        # SEE that a message was produced even if the voice cannot be heard.
        print(f"[ENGINEER] {text}", flush=True)
        if self.backend == "console":
            return
        if self.backend == "pyttsx3":
            if self._engine is None:
                import pyttsx3
                self._engine = pyttsx3.init()
                self._engine.setProperty("rate", 185)
                self._engine.setProperty("volume", 1.0)
            self._engine.say(text)
            self._engine.runAndWait()
        elif self.backend == "powershell":
            self._speak_powershell(text)
        elif self.backend == "voicevox":
            self._speak_voicevox(text)

    # -- output device (v4.2) ---------------------------------------------
    def _resolved_device(self):
        """sounddevice index for the chosen output, resolved once.

        On any problem (sounddevice missing, selector unmatched) this
        prints one notice and returns None, i.e. the default device --
        device selection must never silence the engineer.
        """
        if not self._device_resolved:
            self._device_resolved = True
            if self.output_device is not None:
                try:
                    import sounddevice as sd
                    self._device_index = resolve_output_device(sd, self.output_device)
                    if self._device_index is not None:
                        name = sd.query_devices(self._device_index).get("name", "")
                        print(f"[speech] output device: [{self._device_index}] {name}", flush=True)
                except Exception as exc:
                    print(f"[speech] output device selection failed ({exc}); "
                          "using the Windows default device.", flush=True)
                    self._device_index = None
        return self._device_index

    def _play_wav_bytes(self, wav_bytes: bytes):
        """Play WAV bytes to the selected output device via sounddevice."""
        import io
        import wave

        import sounddevice as sd

        device = self._resolved_device()
        with wave.open(io.BytesIO(wav_bytes)) as w:
            dtype = {1: "uint8", 2: "int16", 4: "int32"}.get(w.getsampwidth(), "int16")
            with sd.RawOutputStream(samplerate=w.getframerate(),
                                    channels=w.getnchannels(),
                                    dtype=dtype, device=device) as stream:
                while True:
                    frames = w.readframes(4096)
                    if not frames:
                        break
                    stream.write(frames)

    @staticmethod
    def _powershell_script(to_wav_file: bool) -> str:
        script = (
            "Add-Type -AssemblyName System.Speech; "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            "foreach ($v in $s.GetInstalledVoices()) { "
            "  if ($v.VoiceInfo.Culture.Name -like 'ja*') { $s.SelectVoice($v.VoiceInfo.Name); break } "
            "}; "
            "$s.Volume = 100; $s.Rate = 1; "
        )
        if to_wav_file:
            script += "$s.SetOutputToWaveFile($env:ENGINEER_WAV); "
        script += "$s.Speak($env:ENGINEER_TEXT); $s.Dispose()"
        return script

    def _speak_powershell(self, text: str):
        """Windows-native speech via PowerShell / System.Speech.

        Each utterance runs in its own process, so it cannot be affected by
        the pyttsx3 in-thread engine state (a known source of 'text is
        queued but nothing is heard' failures). The text is passed through
        an environment variable, never interpolated into the command, so
        quoting cannot break it. Picks a Japanese voice when installed.

        When an output device is selected, synthesis goes to a WAV file
        (System.Speech cannot address a non-default device) and the WAV
        is played to the chosen device via sounddevice.
        """
        import os
        import subprocess
        import tempfile

        use_device = self.output_device is not None and self._resolved_device() is not None
        env = dict(os.environ)
        env["ENGINEER_TEXT"] = text
        wav_path = None
        if use_device:
            fd, wav_path = tempfile.mkstemp(suffix=".wav")
            os.close(fd)
            env["ENGINEER_WAV"] = wav_path
        try:
            result = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 self._powershell_script(to_wav_file=use_device)],
                env=env, capture_output=True, text=True, timeout=30,
            )
            if result.returncode != 0:
                raise RuntimeError(f"PowerShell speech failed: {result.stderr.strip()[:300]}")
            if use_device and wav_path:
                with open(wav_path, "rb") as f:
                    self._play_wav_bytes(f.read())
        finally:
            if wav_path:
                try:
                    os.unlink(wav_path)
                except OSError:
                    pass

    def _speak_voicevox(self, text: str):
        import io
        import urllib.parse
        import urllib.request
        import wave

        base = "http://127.0.0.1:50021"
        q = urllib.parse.urlencode({"text": text, "speaker": self.voicevox_speaker})
        req = urllib.request.Request(f"{base}/audio_query?{q}", method="POST")
        with urllib.request.urlopen(req, timeout=10) as r:
            query = r.read()
        req = urllib.request.Request(
            f"{base}/synthesis?speaker={self.voicevox_speaker}",
            data=query, method="POST",
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            wav_bytes = r.read()
        # Play to the selected device when one is set; otherwise via
        # winsound on Windows; elsewhere just report the size.
        if self.output_device is not None and self._resolved_device() is not None:
            self._play_wav_bytes(wav_bytes)
            return
        try:
            import winsound
            winsound.PlaySound(wav_bytes, winsound.SND_MEMORY)
        except ImportError:
            with wave.open(io.BytesIO(wav_bytes)) as w:
                print(f"[ENGINEER/voicevox] ({w.getnframes() / w.getframerate():.1f}s) {text}", flush=True)

    def close(self):
        with self._cv:
            self._stop = True
            self._cv.notify()
