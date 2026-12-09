"""Sector analysis (v4).

iRacing does not publish sector splits in live telemetry, so the lap is
divided into N equal parts by LapDistPct and each part is timed with
LapCurrentLapTime. A lap's sectors are only kept when all parts were
timed cleanly and their sum matches the official lap time, which filters
out out-laps, pit laps and resets.
"""
from __future__ import annotations


class SectorTracker:
    def __init__(self, n_sectors: int = 3):
        self.n = n_sectors
        self._active = False        # timing a lap that started cleanly
        self._lap_id = -1           # lap_completed value of the timed lap
        self._sector = 0            # sector currently being driven
        self._sector_start = 0.0    # LapCurrentLapTime at the sector start
        self._cur: list[float] = []  # completed sector times of this lap
        self._prev_pct = 0.0
        self.last_sectors: list[float] | None = None
        self.best_sectors: list[float] | None = None
        self.valid_laps = 0
        self.lap_history: list[list[float]] = []  # valid sector splits, per lap
        self.last_lap_valid = False   # whether the lap that just ended was kept

    def seed_best(self, sectors):
        """Seed best sectors from saved history (v5 persistence).

        Lets sector analysis and live delta work from the first lap of a
        session instead of relearning. Element-wise min keeps it honest if
        this session already found something better.
        """
        if not sectors or len(sectors) != self.n:
            return
        try:
            vals = [float(s) for s in sectors]
        except (TypeError, ValueError):
            return
        if any(s <= 0 for s in vals):
            return
        if self.best_sectors is None:
            self.best_sectors = vals
        else:
            self.best_sectors = [min(b, s) for b, s in zip(self.best_sectors, vals)]

    def _start_lap(self, snap):
        self._active = True
        self._lap_id = snap.lap_completed
        self._sector = 0
        # Sector boundaries are read off the lap clock, whose zero is the
        # start/finish crossing -- so sector 1 always starts at 0.0, even
        # when the first sample arrives a little after the line.
        self._sector_start = 0.0
        self._cur = []

    def collect(self, snap):
        """Feed one sample. Returns live-delta events (v5):

        [("delta", sector_no, delta_s), ...] fired when a sector closes
        and a best-sector reference exists. delta_s is this lap's
        cumulative time minus the best cumulative time (negative = faster).
        """
        events: list[tuple] = []
        pct = snap.lap_dist_pct
        cur_t = snap.lap_current_time
        if cur_t < 0 or not (0.0 <= pct < 1.0):
            self._prev_pct = pct
            return events

        if self._active and snap.lap_completed != self._lap_id:
            self._finish_lap(snap)
            # Fall through: this same sample may start the next lap.
        if not self._active:
            wrapped = self._prev_pct > 0.9 and pct < 0.05
            fresh = self._lap_id < 0 and pct < 0.10 and cur_t < 5.0
            if wrapped or fresh:
                self._start_lap(snap)
            self._prev_pct = pct
            return events

        sector = min(self.n - 1, int(pct * self.n))
        while sector > self._sector:
            self._cur.append(cur_t - self._sector_start)
            self._sector_start = cur_t
            self._sector += 1
            if self.best_sectors:
                k = len(self._cur)
                delta = sum(self._cur) - sum(self.best_sectors[:k])
                events.append(("delta", k, delta))
        self._prev_pct = pct
        return events

    def _finish_lap(self, snap):
        # Final sector closes against the official lap time. Validity: all
        # sectors timed, none absurdly short, no sector taking twice
        # another (a disturbed lap -- traffic, pit entry, a spin), and the
        # lap not far off the session best when that is known. Disturbed
        # laps must not pollute the best-sector math.
        self.last_lap_valid = False
        if snap.last_lap_time > 0 and len(self._cur) == self.n - 1:
            final = snap.last_lap_time - sum(self._cur)
            sectors = self._cur + [final]
            sane = (all(s > 3.0 for s in sectors)
                    and max(sectors) / min(sectors) < 2.0
                    and not (snap.best_lap_time > 0
                             and snap.last_lap_time > snap.best_lap_time * 1.25))
            if sane:
                self.last_sectors = sectors
                self.last_lap_valid = True
                self.lap_history.append(list(sectors))
                self.valid_laps += 1
                if self.best_sectors is None:
                    self.best_sectors = list(sectors)
                else:
                    self.best_sectors = [min(b, s) for b, s in zip(self.best_sectors, sectors)]
        self._active = False
        self._cur = []
        self._sector = 0

    def theoretical_best(self) -> float | None:
        if not self.best_sectors:
            return None
        return sum(self.best_sectors)

    def weakest_sector(self) -> tuple[int, float] | None:
        """(sector number 1-based, seconds lost vs best) of the last lap."""
        if not self.last_sectors or not self.best_sectors or self.valid_laps < 2:
            return None
        deltas = [s - b for s, b in zip(self.last_sectors, self.best_sectors)]
        idx = max(range(self.n), key=lambda i: deltas[i])
        return idx + 1, deltas[idx]

    def summary(self) -> dict:
        return {"valid_laps": self.valid_laps,
                "last": self.last_sectors,
                "best": self.best_sectors,
                "theoretical_best": self.theoretical_best(),
                "weakest": self.weakest_sector()}
