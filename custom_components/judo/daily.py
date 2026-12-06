"""Plausibility of counter readings and the daily water consumption.

Counters that feed long-term statistics (total and soft water, regenerations)
must never publish a single bad read: Home Assistant would add the whole jump
to the statistics. A reading is accepted when it lies between the last
accepted value and what the counter can plausibly have gained since then. A
reading outside that range (a drop or an implausible rise) is held back and
only accepted when the next reading confirms it.

The device's own day statistics (FB00) are not reliable while the day is still
running, so today's consumption is counted from the accepted total counter
(register 2800) instead.

This module has no Home Assistant imports, which keeps it testable on its own.
"""

from dataclasses import dataclass, field, replace
from typing import Any, Self

# A reading after a long gap may have gained rate x elapsed; within this
# window (seconds) the allowance never drops below rate x window.
MIN_WINDOW_S = 600.0


@dataclass(frozen=True, slots=True)
class Counter:
    """The accepted state of one counter.

    value       last accepted reading
    at          when value last changed (epoch seconds), None if unknown
    pending     a reading outside the plausible range, waiting for confirmation
    pending_at  when the pending reading was taken
    """

    value: int
    at: float | None
    pending: int | None = None
    pending_at: float | None = None

    def as_stored(self) -> dict[str, Any]:
        """Return the counter as JSON-serialisable data."""
        return {
            "value": self.value,
            "at": self.at,
            "pending": self.pending,
            "pending_at": self.pending_at,
        }

    @classmethod
    def from_stored(cls, data: Any) -> Self | None:
        """Rebuild the counter from stored data, or None if the data is unusable."""
        if not isinstance(data, dict) or not _is_int(data.get("value")):
            return None
        at = _time(data.get("at"))
        pending, pending_at = data.get("pending"), _time(data.get("pending_at"))
        if _is_int(pending) and pending_at is not None:
            return cls(data["value"], at, pending, pending_at)
        return cls(data["value"], at)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _time(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _plausible(
    prev: int, prev_at: float | None, value: int, at: float, max_per_s: float
) -> bool:
    """Whether a counter that read prev at prev_at can read value at time at."""
    elapsed = at - prev_at if prev_at is not None else 0.0
    return prev <= value <= prev + max_per_s * max(elapsed, MIN_WINDOW_S)


def check(
    counter: Counter | None, reading: int, at: float, max_per_s: float
) -> Counter:
    """Return the counter after a reading taken at time at (epoch seconds).

    max_per_s is the most the counter can gain per second. The published value
    is always Counter.value: a reading outside the plausible range only
    replaces it when the next reading confirms it, so a drop (counter restart)
    and a real jump both take two consecutive reads.
    """
    if counter is None:
        return Counter(reading, at)
    if _plausible(counter.value, counter.at, reading, at, max_per_s):
        if reading == counter.value:
            return Counter(counter.value, counter.at)
        return Counter(reading, at)
    if counter.pending is not None and _plausible(
        counter.pending, counter.pending_at, reading, at, max_per_s
    ):
        return Counter(reading, at)
    return replace(counter, pending=reading, pending_at=at)


@dataclass(frozen=True, slots=True)
class DayMeter:
    """Where today's count stands.

    date    local day (ISO) the count belongs to
    base_l  counter value that corresponds to 0 litres today
    last_l  last accepted counter reading
    since   when the count started (ISO datetime) if that was not midnight
    """

    date: str
    base_l: int
    last_l: int
    since: str | None = None

    @property
    def litres(self) -> int:
        """Litres counted today."""
        return self.last_l - self.base_l

    def as_stored(self) -> dict[str, Any]:
        """Return the meter as JSON-serialisable data."""
        return {
            "date": self.date,
            "base_l": self.base_l,
            "last_l": self.last_l,
            "since": self.since,
        }

    @classmethod
    def from_stored(cls, data: Any) -> Self | None:
        """Rebuild the meter from stored data, or None if the data is unusable."""
        if not isinstance(data, dict) or not isinstance(data.get("date"), str):
            return None
        if "base_l" not in data and _is_int(data.get("total_l")):
            # Written before last_l existed: only the counter value at the start of the day.
            return cls(data["date"], data["total_l"], data["total_l"])
        if not _is_int(data.get("base_l")) or not _is_int(data.get("last_l")):
            return None
        since = data.get("since")
        return cls(
            data["date"],
            data["base_l"],
            data["last_l"],
            since if isinstance(since, str) else None,
        )


def advance(
    meter: DayMeter | None, today: str, total_l: int, started: str | None = None
) -> DayMeter:
    """Return the meter after an accepted counter reading on the local day today.

    The reading must have passed check(): a value below the last one is a
    confirmed counter restart. started is the time of the reading; a count
    that begins without earlier state keeps it, because it did not begin at
    midnight.
    """
    if meter is None:
        return DayMeter(today, total_l, total_l, since=started)
    if meter.date != today:
        # Whatever was used since the last accepted reading belongs to the new day.
        meter = replace(meter, date=today, base_l=meter.last_l, since=None)
    if total_l >= meter.last_l:
        return replace(meter, last_l=total_l)
    # The counter restarted. Keep what was counted today.
    return replace(meter, base_l=total_l - meter.litres, last_l=total_l)


@dataclass(frozen=True, slots=True)
class Ledger:
    """Everything the plausibility check and the day count keep across restarts."""

    day: DayMeter | None = None
    counters: dict[str, Counter] = field(default_factory=dict)

    def as_stored(self) -> dict[str, Any]:
        """Return the ledger as JSON-serialisable data.

        The day meter stays at the top level, where earlier versions stored it.
        """
        data = self.day.as_stored() if self.day is not None else {}
        data["counters"] = {k: c.as_stored() for k, c in self.counters.items()}
        return data

    @classmethod
    def from_stored(cls, data: Any, seed_key: str) -> Self:
        """Rebuild the ledger from stored data; unusable parts start over.

        Data written before counters were stored only has the day meter. Its
        last reading is the counter seed_key, which therefore starts from it
        instead of trusting its first reading blindly.
        """
        day = DayMeter.from_stored(data)
        counters: dict[str, Counter] = {}
        stored = data.get("counters") if isinstance(data, dict) else None
        if isinstance(stored, dict):
            for key, value in stored.items():
                if (counter := Counter.from_stored(value)) is not None:
                    counters[key] = counter
        elif day is not None:
            counters[seed_key] = Counter(day.last_l, None)
        return cls(day, counters)
