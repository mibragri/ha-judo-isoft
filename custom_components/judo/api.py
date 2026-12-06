"""HTTP client for the JUDO connectivity module."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
import logging
import time
from typing import Any

import aiohttp

from .const import (
    DEVICE_TYPES,
    MIN_API_GAP,
    REG_DAILY_STATS,
    REG_DEVICE_NUMBER,
    REG_DEVICE_TYPE,
    REG_INSTALLATION_DATE,
    REG_LEAKAGE_CLOSE,
    REG_LEAKAGE_OPEN,
    REG_OPERATING_HOURS,
    REG_REGENERATION_START,
    REG_SALT_LEVEL,
    REG_SALT_WARNING_DAYS,
    REG_SERVICE_CONTACT,
    REG_SOFT_WATER,
    REG_SW_VERSION,
    REG_TARGET_HARDNESS,
    REG_TOTAL_WATER,
    REG_VACATION_MODE_OFF,
    REG_VACATION_MODE_ON,
    REQUEST_TIMEOUT,
)

_LOGGER = logging.getLogger(__name__)


class JudoApiError(Exception):
    """Raised when the API reports an error."""


class JudoApiAuthError(JudoApiError):
    """Authentication failed (HTTP 401)."""


def _le_int(hexstr: str) -> int:
    """Parse a hex string as a little-endian unsigned integer."""
    if not hexstr:
        raise ValueError("no data")
    return int.from_bytes(bytes.fromhex(hexstr), "little")


def _device_type(data: str) -> tuple[int, str]:
    code = int(data, 16)
    return code, DEVICE_TYPES.get(code, f"Unknown (0x{code:02X})")


def _software_version(data: str) -> str:
    # Format on i-soft K (verified against the device display "4.01"):
    #   byte 2 = major, byte 1 = minor (zero-padded), byte 0 = build/patch
    if len(data) >= 6:
        return f"{int(data[4:6], 16)}.{int(data[2:4], 16):02d}"
    return data


def _installation_date(data: str) -> datetime | None:
    """Big-endian timestamp; None when empty or implausible."""
    if not data:
        return None
    ts = int(data, 16)
    if not 946684800 <= ts <= time.time() + 86400:
        _LOGGER.debug("implausible installation date %s, ignored", ts)
        return None
    return datetime.fromtimestamp(ts, UTC)


def _salt(data: str) -> dict[str, int]:
    """Register 5600, 4 bytes little-endian.

    bytes 0-1 = configured storage mass in grams (the container size the user
                sets when refilling, typically 25000 = 25 kg), not the
                current consumption
    bytes 2-3 = remaining range in days (estimated by the device)
    """
    if len(data) < 8:
        raise ValueError("salt register too short")
    return {"storage_mass_g": _le_int(data[0:4]), "range_days": _le_int(data[4:8])}


def _operating_time(data: str) -> dict[str, int]:
    """Layout: byte0 = minutes, byte1 = hours, bytes 2-3 = days little-endian."""
    if len(data) < 8:
        raise ValueError("operating time register too short")
    return {
        "minutes": int(data[0:2], 16),
        "hours": int(data[2:4], 16),
        "days": _le_int(data[4:8]),
    }


def _service_contact(data: str) -> str | None:
    if not data:
        return None
    raw = bytes.fromhex(data)
    # Empty / unset slots are filled with 0xFF or 0x00.
    if all(b in (0x00, 0xFF) for b in raw):
        return None
    # Strip the padding before decoding: "replace" would turn 0xFF into U+FFFD.
    return raw.rstrip(b"\x00\xff ").decode("ascii", errors="replace") or None


def _first_byte(data: str) -> int:
    return int(data[:2], 16)


class Throttle:
    """Serializes the requests to one module and keeps its rate-limit gap.

    Every client that talks to the same module must share one Throttle
    (see coordinator.async_get_api), or their requests would interleave.
    """

    def __init__(self) -> None:
        """Initialize the throttle."""
        self.lock = asyncio.Lock()
        self.last_call = 0.0


class JudoApi:
    """Async client for the JUDO connectivity module.

    Firmware V2023+ accepts only HTTP and only honors requests at least
    ~10 seconds apart. Calls are serialized through the throttle.
    """

    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        session: aiohttp.ClientSession,
        throttle: Throttle | None = None,
    ) -> None:
        """Initialize the client."""
        self._base_url = f"http://{host}/api/rest"
        self._auth = aiohttp.BasicAuth(username, password)
        self._session = session
        self._throttle = throttle or Throttle()

    async def _request(
        self, method: str, register: str, *, expect_data: bool = True
    ) -> str:
        """Send one request; return the data field ("" when there is none)."""
        url = f"{self._base_url}/{register}"
        throttle = self._throttle
        async with throttle.lock:
            wait = MIN_API_GAP - (time.monotonic() - throttle.last_call)
            if wait > 0:
                _LOGGER.debug("Throttle: waiting %.1fs before %s", wait, register)
                await asyncio.sleep(wait)
            try:
                async with (
                    asyncio.timeout(REQUEST_TIMEOUT),
                    self._session.request(
                        method, url, auth=self._auth, allow_redirects=False
                    ) as resp,
                ):
                    if resp.status == 401:
                        raise JudoApiAuthError("HTTP 401 Unauthorized")
                    if resp.status != 200:
                        raise JudoApiError(f"HTTP {resp.status} on {method} {register}")
                    payload = await resp.json(content_type=None)
            except TimeoutError as err:
                raise JudoApiError(f"timeout on {method} {register}") from err
            except aiohttp.ClientError as err:
                raise JudoApiError(f"connection error: {err}") from err
            except ValueError as err:
                # JSONDecodeError and UnicodeDecodeError are ValueErrors.
                raise JudoApiError(f"invalid response for {register}") from err
            finally:
                throttle.last_call = time.monotonic()
        data = payload.get("data") if isinstance(payload, dict) else None
        if data is not None and not isinstance(data, str):
            raise JudoApiError(f"unexpected data for {register}: {data!r}")
        if expect_data and not data:
            # Empty response usually means rate-limit hit or unsupported
            # register on this model.
            raise JudoApiError(f"empty response for {register} (rate-limit?)")
        return data or ""

    async def _read[T](
        self, register: str, parse: Callable[[str], T], *, expect_data: bool = True
    ) -> T:
        """Read a register and parse it; a value that does not parse is an error."""
        data = await self._request("GET", register, expect_data=expect_data)
        try:
            return parse(data)
        except (ValueError, TypeError, IndexError) as err:
            raise JudoApiError(f"unexpected value for {register}: {data!r}") from err

    # --- read methods ---

    async def get_device_type(self) -> tuple[int, str]:
        """Device type code and name."""
        return await self._read(REG_DEVICE_TYPE, _device_type)

    async def get_device_number(self) -> str:
        """Device (serial) number, stored as 4 LE bytes, shown as decimal."""
        return str(await self._read(REG_DEVICE_NUMBER, _le_int))

    async def get_software_version(self) -> str:
        """Software version of the control unit."""
        return await self._read(REG_SW_VERSION, _software_version)

    async def get_installation_date(self) -> datetime | None:
        """Return the installation date, or None if empty or implausible.

        Timestamps are stored big-endian on the device (different from
        counter values). The value does not reflect the actual installation
        on all models.
        """
        return await self._read(
            REG_INSTALLATION_DATE, _installation_date, expect_data=False
        )

    async def get_target_hardness(self) -> int:
        """Target water hardness in °dH (1 byte)."""
        return await self._read(REG_TARGET_HARDNESS, _first_byte)

    async def get_salt(self) -> dict[str, int]:
        """Salt storage mass (g) and range (days)."""
        return await self._read(REG_SALT_LEVEL, _salt)

    async def get_total_water_l(self) -> int:
        """Total water counter in litres."""
        # 4 LE bytes counting litres (not millilitres).
        # Confirmed against OStrama/judo_rest_api's PARAMS_QBM_H (divider=1000)
        # and cross-checked against the vendor app's m³ figure.
        return await self._read(REG_TOTAL_WATER, _le_int)

    async def get_soft_water_l(self) -> int:
        """Soft water counter in litres (same format as the total counter)."""
        return await self._read(REG_SOFT_WATER, _le_int)

    async def get_operating_time(self) -> dict[str, int]:
        """Operating time as minutes, hours and days."""
        return await self._read(REG_OPERATING_HOURS, _operating_time)

    async def get_daily_stats(self, day: datetime | None = None) -> dict[str, Any]:
        """Return liters per 3-hour slot for the given day (default: today).

        Layout returned by the firmware: 8 × uint32 big-endian, one value per
        3-hour slot (00-03, 03-06, … 21-24). The endpoint encodes the year
        big-endian (DDMMYYYY).
        """
        d = day or datetime.now()
        # Endpoint: FB00 + DD + MM + YYYY (year big-endian)
        endpoint = f"{REG_DAILY_STATS}{d.day:02X}{d.month:02X}{d.year:04X}"
        data = await self._request("GET", endpoint, expect_data=False)
        if not data:
            return {"slots": [], "total": 0}
        slots: list[int] = []
        total = 0
        for i in range(0, len(data), 8):
            chunk = data[i : i + 8]
            if len(chunk) < 8:
                break
            v = int.from_bytes(bytes.fromhex(chunk), "big")
            slots.append(v)
            total += v
        return {"slots": slots, "total": total}

    async def get_salt_warning_days(self) -> int:
        """Salt warning threshold in days."""
        return await self._read(REG_SALT_WARNING_DAYS, _first_byte)

    async def get_service_contact(self) -> str | None:
        """Service contact stored on the device, if any."""
        return await self._read(
            REG_SERVICE_CONTACT, _service_contact, expect_data=False
        )

    # --- write methods ---

    async def start_regeneration(self) -> None:
        """Start a regeneration."""
        await self._request("POST", REG_REGENERATION_START, expect_data=False)

    async def close_leakage_valve(self) -> None:
        """Close water valve = leakage protection ACTIVE."""
        await self._request("POST", REG_LEAKAGE_CLOSE, expect_data=False)

    async def open_leakage_valve(self) -> None:
        """Open water valve = leakage protection INACTIVE (normal flow)."""
        await self._request("POST", REG_LEAKAGE_OPEN, expect_data=False)

    async def set_vacation_mode(self, enabled: bool) -> None:
        """Switch vacation mode on or off."""
        register = REG_VACATION_MODE_ON if enabled else REG_VACATION_MODE_OFF
        await self._request("POST", register, expect_data=False)

    async def set_target_hardness(self, dh: int) -> None:
        """Set the target hardness (1-25 °dH)."""
        if not 1 <= dh <= 25:
            raise ValueError("target hardness must be between 1 and 25 °dH")
        register = f"3000{dh:02X}00"
        await self._request("POST", register, expect_data=False)

    async def set_salt_warning_days(self, days: int) -> None:
        """Set the salt warning threshold (1-99 days)."""
        if not 1 <= days <= 99:
            raise ValueError("salt warning threshold must be between 1 and 99 days")
        register = f"5700{days:02X}"
        await self._request("POST", register, expect_data=False)
