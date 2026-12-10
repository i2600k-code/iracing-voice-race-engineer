"""Personal ledger data (v7).

Loads personal_data.json (exported from the TrackThirtyTwo coach ledger
by export_ledger.py) and matches the current car @ track against it.
Everything is best-effort and fully offline: a missing or corrupt file
just means "no personal data", and the engineer stays silent about
briefings and ledger comparisons. Nothing here ever guesses -- when
there is no matching record, there is no briefing.
"""
from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path


def default_personal_path() -> Path:
    return Path(__file__).resolve().parent.parent / "personal_data.json"


def load_personal_data(path=None) -> dict | None:
    """Load personal_data.json; None on any problem (missing/corrupt)."""
    p = Path(path) if path else default_personal_path()
    try:
        if not p.exists():
            return None
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("sessions"), list):
        return None
    return data


def _norm(text: str) -> str:
    """Lowercase, strip accents, keep only alphanumerics as separators."""
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", str(text))
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", stripped.lower()).strip()


def _contains(a: str, b: str) -> bool:
    """Substring relation in either direction (both pre-normalised)."""
    return bool(a) and bool(b) and (a in b or b in a)


def _track_keys(session: dict) -> list[str]:
    keys = {_norm(session.get("track", ""))}
    for alias in session.get("track_aliases") or []:
        keys.add(_norm(alias))
    track = session.get("track", "")
    if "—" in track:
        for part in track.split("—"):
            keys.add(_norm(part))
    return [k for k in keys if len(k) >= 3]


def _car_keys(session: dict) -> list[str]:
    keys = {_norm(session.get("car", ""))}
    car = session.get("car", "")
    # "Super Formula SF23 - Toyota" also matches the shorter sim name
    # "Super Formula SF23", so keep the part before a trailing " - X".
    if " - " in car:
        keys.add(_norm(car.split(" - ")[0]))
    for alias in session.get("car_aliases") or []:
        keys.add(_norm(alias))
    return [k for k in keys if len(k) >= 2]


def find_session(data: dict | None, track_name: str, car_name: str) -> dict | None:
    """The ledger session for this car @ track, or None.

    Matching is a normalised substring test in both directions, because
    the sim's display names and the ledger's names differ in detail
    (e.g. track "Autodromo Jose Carlos Pace" vs ledger "Interlagos").
    Both track AND car must match; a partial match stays silent.
    """
    if not data or not track_name or not car_name:
        return None
    t = _norm(track_name)
    c = _norm(car_name)
    if not t or not c:
        return None
    for session in data.get("sessions") or []:
        if not isinstance(session, dict):
            continue
        if not any(_contains(k, t) for k in _track_keys(session)):
            continue
        if not any(_contains(k, c) for k in _car_keys(session)):
            continue
        return session
    return None


def focus_corners(session: dict | None, n: int = 2) -> list[dict]:
    """The n corners with the biggest recorded time loss."""
    if not session:
        return []
    corners = [c for c in session.get("corners") or []
               if isinstance(c, dict) and (c.get("loss_s") or 0) > 0.05]
    corners.sort(key=lambda c: -(c.get("loss_s") or 0))
    return corners[:n]


def briefing_text(session: dict | None) -> str | None:
    """Session-start briefing from the ledger record, or None."""
    if not session:
        return None
    focus = focus_corners(session, 2)
    if not focus:
        return None
    track = session.get("track_short") or session.get("track") or "このコース"
    car = session.get("car_short") or session.get("car") or ""
    names = [c.get("name", "") for c in focus if c.get("name")]
    if not names:
        return None
    if len(names) >= 2:
        focus_part = f"重点は{names[0]}と{names[1]}"
    else:
        focus_part = f"重点は{names[0]}"
    head = f"{track}、{car}。" if car else f"{track}。"
    return (f"{head}前回のデータだと{focus_part}。"
            "ペダルの空白に気をつけて。")


def ledger_coast_baseline(session: dict | None) -> tuple[float, int] | None:
    """(total coasting seconds, corners with a coasting value) on the
    ledger's recorded best lap -- the baseline for report comparisons."""
    if not session:
        return None
    total = 0.0
    counted = 0
    for corner in session.get("corners") or []:
        if not isinstance(corner, dict):
            continue
        value = corner.get("coasting_s")
        if value is not None:
            total += float(value)
            counted += 1
    if counted == 0:
        return None
    return total, counted


def ledger_long_coast_count(session: dict | None, threshold_s: float) -> int:
    """Corners on the ledger lap whose coasting met/exceeded the warn
    threshold -- the 'long blank' baseline count for one lap."""
    if not session:
        return 0
    count = 0
    for corner in session.get("corners") or []:
        if not isinstance(corner, dict):
            continue
        value = corner.get("coasting_s")
        if value is not None and float(value) >= threshold_s:
            count += 1
    return count
