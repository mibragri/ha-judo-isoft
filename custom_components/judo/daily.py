"""Plausibility of counter readings and the daily water consumption.

Counters that feed long-term statistics (total and soft water, regenerations)
must never publish a bad read: Home Assistant would add the whole jump to the
statistics. A reading is accepted at once when it lies between the last
accepted value and what the counter can plausibly have gained since the last
read. Anything else is held back as a pending series:

- 0 and the all-ones value of the register width are never accepted; they are
  what a failing read returns;
- a rise beyond the allowance is accepted when the next reading confirms it;
- a drop is accepted only when it has been stable for DROP_CONFIRM_S and
  DROP_CONFIRM_READS consecutive consistent readings: within one config entry
  a counter practically never goes back (a replaced unit answers with another
  device number and is refused by the config flow);
- without an accepted value (first start, lost storage) the first reading
  waits for one consistent confirmation.

The device's own day statistics (FB00) are not reliable while the day is still
running, so today's consumption is counted from the accepted total counter
(register 2800) instead.

This module has no Home Assistant imports, which keeps it testable on its own.
"""

from dataclasses import dataclass, field, replace
from typing import Any, Self

# The allowance is rate x time since the last accepted read, at least over
# MIN_WINDOW_S and at most over MAX_WINDOW_S (after a long gap a second,
# consistent reading confirms a larger rise).
MIN_WINDOW_S = 600.0
MAX_WINDOW_S = 24 * 3600.0
# A drop needs to be stable this long and over this many consecutive reads.
DROP_CONFIRM_S = 3600.0
DROP_CONFIRM_READS = 6
# Readings in a pending series needed before a rise (or a first value) counts.
RISE_CONFIRM_READS = 2


@dataclass(frozen=True, slots=True)
class Counter:
    """The state of one counter.

    value          last accepted reading, None until one was accepted
    at             when the last accepted reading was taken (epoch seconds)
    pending        latest reading of a series waiting for confirmation
    pending_at     when that reading was taken
    pending_since  when the series started
    pending_reads  consecutive consistent readings in the series
    """

    value: int | None
    at: float | None
    pending: int | None = None
    pending_at: float | None = None
    pending_since: float | None = None
    pending_reads: int = 0

    def as_stored(self) -> dict[str, Any]:
        """Return the counter as JSON-serialisable data."""
        return {
            "value": self.value,
            "at": self.at,
            "pending": self.pending,
            "pending_at": self.pending_at,
            "pending_since": self.pending_since,
            "pending_reads": self.pending_reads,
        }

    @classmethod
    def from_stored(cls, data: Any) -> Self | None:
        """Rebuild the counter from stored data, or None if the data is unusable.

        A pending series that is stored incompletely is dropped.
        """
        if not isinstance(data, dict):
            return None
        value = data.get("value") if _is_int(data.get("value")) else None
        pending = data.get("pending")
        pending_at = _time(data.get("pending_at"))
        pending_since = _time(data.get("pending_since"))
        reads: Any = data.get("pending_reads")
        if (
            _is_int(pending)
            and pending_at is not None
            and pending_since is not None
            and _is_int(reads)
        ):
            return cls(
                value, _time(data.get("at")), pending, pending_at, pending_since, reads
            )
        if value is None:
            return None
        return cls(value, _time(data.get("at")))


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
    window = min(max(elapsed, MIN_WINDOW_S), MAX_WINDOW_S)
    return prev <= value <= prev + max_per_s * window


def _confirmed(value: int | None, reading: int, reads: int, duration: float) -> bool:
    """Whether a pending series is long enough to replace value."""
    if value is not None and reading < value:
        return reads >= DROP_CONFIRM_READS and duration >= DROP_CONFIRM_S
    return reads >= RISE_CONFIRM_READS


def step(
    counter: Counter | None,
    reading: int,
    at: float,
    max_per_s: float,
    width: int,
) -> tuple[Counter, bool]:
    """Return the counter after a reading taken at time at (epoch seconds).

    max_per_s is the most the counter can gain per second, width the register
    width in bytes. The published value is always Counter.value. The flag is
    True when a confirmed jump or drop replaced the value, i.e. the change is
    not consumption.
    """
    counter = counter or Counter(None, None)
    if reading in (0, (1 << (8 * width)) - 1):
        # What a failing read returns: never a value, never part of a series.
        return counter, False
    if counter.value is not None and _plausible(
        counter.value, counter.at, reading, at, max_per_s
    ):
        return Counter(reading, at), False
    if (
        counter.pending is not None
        and counter.pending_since is not None
        and _plausible(counter.pending, counter.pending_at, reading, at, max_per_s)
    ):
        reads, since = counter.pending_reads + 1, counter.pending_since
    else:
        reads, since = 1, at
    if _confirmed(counter.value, reading, reads, at - since):
        return Counter(reading, at), counter.value is not None
    return replace(
        counter,
        pending=reading,
        pending_at=at,
        pending_since=since,
        pending_reads=reads,
    ), False


def check(
    counter: Counter | None, reading: int, at: float, max_per_s: float, width: int
) -> Counter:
    """The counter after a reading; see step()."""
    return step(counter, reading, at, max_per_s, width)[0]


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
    meter: DayMeter | None,
    today: str,
    total_l: int,
    started: str | None = None,
    *,
    jumped: bool = False,
) -> DayMeter:
    """Return the meter after an accepted counter reading on the local day today.

    The reading must have passed step(); jumped is its flag. A confirmed jump
    or drop is not consumption: today's litres stay. started is the time of
    the reading; a count that begins without earlier state keeps it, because
    it did not begin at midnight.
    """
    if meter is None:
        return DayMeter(today, total_l, total_l, since=started)
    if meter.date != today:
        # Whatever was used since the last accepted reading belongs to the new day.
        meter = replace(meter, date=today, base_l=meter.last_l, since=None)
    if jumped or total_l < meter.last_l:
        return replace(meter, base_l=total_l - meter.litres, last_l=total_l)
    return replace(meter, last_l=total_l)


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
