"""Reading myjudo.eu, independent of whether the module answers."""

from datetime import datetime, timedelta
import logging

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .cloud import CloudState, JudoCloud, JudoCloudAuthError, JudoCloudError
from .const import DEFAULT_SCAN_INTERVAL, DOMAIN, MAX_REGENERATIONS_PER_S
from .coordinator import UNREACHABLE, JudoConfigEntry, JudoCoordinator

_LOGGER = logging.getLogger(__name__)

SCAN_INTERVAL = timedelta(seconds=DEFAULT_SCAN_INTERVAL)
# Rejected credentials are tried again after an hour and then once a day: JUDO
# rejected valid ones for hours during its own maintenance.
RETRY_REJECTED = (timedelta(hours=1), timedelta(days=1))
# The unit reports to the cloud with a delay: ask once more after an action.
FOLLOW_UP_S = 60
REGENERATIONS_WIDTH = 2  # bytes


def cloud_issue_id(entry_id: str) -> str:
    """The repair issue raised when myjudo.eu rejects the entry's credentials."""
    return f"cloud_auth_failed_{entry_id}"


class JudoCloudCoordinator(DataUpdateCoordinator[CloudState]):
    """Reads what only myjudo.eu tells about the unit."""

    config_entry: JudoConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: JudoConfigEntry,
        cloud: JudoCloud,
        unit: JudoCoordinator,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN} cloud",
            update_interval=SCAN_INTERVAL,
        )
        self.unit = unit
        self._cloud = cloud
        self._rejections = 0
        self._cancel_follow_up: CALLBACK_TYPE | None = None
        config_entry.async_on_unload(self._end_follow_up)

    async def _async_update_data(self) -> CloudState:
        try:
            state = await self._cloud.get_state(self.unit.number, self.unit.model)
        except JudoCloudAuthError as err:
            self._rejected()
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="cloud_invalid_auth"
            ) from err
        except JudoCloudError as err:
            raise UNREACHABLE(
                translation_domain=DOMAIN,
                translation_key="cloud_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        self._rejections = 0
        self.update_interval = SCAN_INTERVAL
        # Also one left by the coordinator before a reload.
        ir.async_delete_issue(
            self.hass, DOMAIN, cloud_issue_id(self.config_entry.entry_id)
        )
        if state.regeneration_count is not None:
            self.unit.counters.accept(
                "regenerations",
                state.regeneration_count,
                dt_util.utcnow(),
                MAX_REGENERATIONS_PER_S,
                REGENERATIONS_WIDTH,
                zero=True,
            )
        return state

    def _rejected(self) -> None:
        """Ask less often; the user is told when it is not over after an hour."""
        # Also not by the second request after a press.
        self._end_follow_up()
        self.update_interval = RETRY_REJECTED[min(self._rejections, 1)]
        self._rejections += 1
        if self._rejections > 1:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                cloud_issue_id(self.config_entry.entry_id),
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="cloud_auth_failed",
                translation_placeholders={"title": self.config_entry.title},
            )

    @callback
    def async_follow_up(self) -> None:
        """Show what an action did: no register of the module tells it.

        In the background: an action must not wait for myjudo.eu.
        """
        if self._rejections:
            return
        self._end_follow_up()
        self._cancel_follow_up = async_call_later(
            self.hass, FOLLOW_UP_S, self._follow_up
        )
        self._refresh_soon()

    @callback
    def _follow_up(self, _now: datetime) -> None:
        self._cancel_follow_up = None
        self._refresh_soon()

    @callback
    def _end_follow_up(self) -> None:
        if self._cancel_follow_up is not None:
            self._cancel_follow_up()
            self._cancel_follow_up = None

    def _refresh_soon(self) -> None:
        self.config_entry.async_create_background_task(
            self.hass, self.async_refresh(), "judo cloud refresh"
        )
