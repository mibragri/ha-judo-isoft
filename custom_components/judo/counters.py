"""The counters of a unit, kept across restarts (see daily.py)."""

from dataclasses import replace
from datetime import datetime
import logging
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .daily import Counter, DayMeter, Ledger, advance, step

_LOGGER = logging.getLogger(__name__)

# The counters are written at most this often (and on unload and stop); an
# older time of the last read only widens the plausibility window.
SAVE_DELAY_S = 900


def _store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    return Store(hass, 1, f"{DOMAIN}.{entry_id}.daily_baseline")


async def async_remove_counters(hass: HomeAssistant, entry_id: str) -> None:
    """Remove what was stored for an entry."""
    await _store(hass, entry_id).async_remove()


class Counters:
    """Checks the readings of the counters and counts today's water."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Initialize the counters; async_load reads the stored ones."""
        self._store = _store(hass, entry_id)
        self._ledger = Ledger()
        self._save_scheduled = False
        self._closed = False

    async def async_load(self) -> None:
        """Read counters and today's count as they were before the restart."""
        try:
            stored = await self._store.async_load()
        except Exception:  # an unreadable file must not take every sensor down
            _LOGGER.warning(
                "stored counters could not be loaded, starting over", exc_info=True
            )
            stored = None
        self._ledger = Ledger.from_stored(stored, "total")

    @callback
    def seed(self, key: str, value: int, at: float) -> None:
        """A counter sensor's state before the restart.

        Used when nothing is stored for it (a lost storage file), so its first
        reading is checked against the last published value.
        """
        if key not in self._ledger.counters:
            self._set(key, Counter(value, at))

    @callback
    def accept(
        self,
        key: str,
        reading: int,
        now: datetime,
        max_per_s: float,
        width: int,
        *,
        zero: bool = False,
    ) -> bool:
        """Check a reading; whether it replaced the value without being consumption."""
        counter, jumped = step(
            self._ledger.counters.get(key),
            reading,
            now.timestamp(),
            max_per_s,
            width,
            zero=zero,
        )
        self._set(key, counter)
        return jumped

    def value(self, key: str) -> int | None:
        """The last plausible reading of a counter."""
        counter = self._ledger.counters.get(key)
        return counter.value if counter else None

    def jumped(self, key: str) -> bool:
        """Whether the last reading was the first that does not fit the value."""
        counter = self._ledger.counters.get(key)
        return (
            counter is not None
            and counter.value is not None
            and counter.pending_reads == 1
        )

    @callback
    def count_day(self, source: str, now: datetime, *, jumped: bool) -> None:
        """Count today's water from the counter that was just accepted."""
        if (value := self.value(source)) is not None:
            day = advance(
                self._ledger.day,
                now.date(),
                value,
                now.isoformat(),
                jumped=jumped,
                source=source,
            )
            self._ledger = replace(self._ledger, day=day)

    @property
    def day(self) -> DayMeter | None:
        """Where today's count stands."""
        return self._ledger.day

    def _set(self, key: str, counter: Counter) -> None:
        counters = self._ledger.counters | {key: counter}
        self._ledger = replace(self._ledger, counters=counters)
        self._schedule_save()

    def _schedule_save(self) -> None:
        """Write later; the counters change every cycle (time of the read).

        Nothing is written once the entry is unloaded: a refresh that outlives
        it would overwrite the newer counters of a reload, or bring back the
        file of a removed entry.
        """
        if not self._save_scheduled and not self._closed:
            self._save_scheduled = True
            self._store.async_delay_save(self._data_to_save, SAVE_DELAY_S)

    def _data_to_save(self) -> dict[str, Any]:
        """The data a (delayed) write stores: always the latest."""
        self._save_scheduled = False
        return self._ledger.as_stored()

    async def async_close(self) -> None:
        """Write the latest counters now, and nothing after that (unload)."""
        self._closed = True
        await self._store.async_save(self._data_to_save())
