"""Cloud client for myjudo.eu.

The local connectivity-module API exposes most of the device state, but a
handful of values (live flow rate, regeneration counter, battery backup
status, maintenance interval) are only surfaced through the JUDO cloud
endpoint at https://www.myjudo.eu. Cloud access is optional and disabled
unless the user supplies their myjudo.eu account credentials.

Wire protocol reverse-engineered from
github.com/danielegger1/Judo-i-soft-save-plus-appdaemon (appdaemon script
for i-soft SAFE+).
"""

import asyncio
import hashlib
import logging
import time
from typing import Any

import aiohttp

from .const import CLOUD_BASE_URL, CLOUD_RELOGIN_BACKOFF_S, REQUEST_TIMEOUT

_LOGGER = logging.getLogger(__name__)


class JudoCloudError(Exception):
    """Generic cloud-side failure."""


class JudoCloudAuthError(JudoCloudError):
    """myjudo.eu rejected the credentials."""


# Fixed parts of the query are written out exactly as the backend expects
# them; the variable parts (user, password hash, token) are passed as params,
# so they are URL-encoded and never pasted into a string.
LOGIN_URL = (
    f"{CLOUD_BASE_URL}/interface/?group=register&command=login&name=login"
    "&nohash=Service&role=customer"
)
DEVICE_DATA_URL = (
    f"{CLOUD_BASE_URL}/interface/?group=register&command=get%20device%20data"
)


class JudoCloud:
    """Async client for the myjudo.eu cloud relay.

    Tokens are obtained on first use. When the backend answers a request
    with status=error, the client logs in once more and repeats it.

    The password hash and the token travel in the query string. Error
    messages therefore never include a URL or an aiohttp exception text.
    """

    def __init__(
        self,
        username: str,
        password: str,
        session: aiohttp.ClientSession,
    ) -> None:
        """Initialize the client."""
        self._user = username
        # The cloud API expects the MD5 hex digest, not the plaintext.
        self._pw_md5 = hashlib.md5(password.encode("utf-8")).hexdigest()
        self._session = session
        self._token: str | None = None
        self._lock = asyncio.Lock()
        # When an error answer last caused a fresh login (monotonic seconds).
        self._relogin_at: float | None = None

    async def _get(self, url: str, params: dict[str, str], what: str) -> Any:
        """GET one interface URL and return the decoded JSON."""
        try:
            async with (
                asyncio.timeout(REQUEST_TIMEOUT),
                self._session.get(url, params=params) as resp,
            ):
                if resp.status != 200:
                    raise JudoCloudError(f"{what}: HTTP {resp.status}")
                return await resp.json(content_type=None)
        # "from None": a chained aiohttp error may carry the URL with the
        # password hash or token into a traceback.
        except TimeoutError:
            raise JudoCloudError(f"{what}: timed out") from None
        except aiohttp.ClientError as err:
            raise JudoCloudError(
                f"{what}: connection error ({type(err).__name__})"
            ) from None
        except ValueError:
            raise JudoCloudError(f"{what}: answer is not JSON") from None

    async def _login(self) -> str:
        payload = await self._get(
            LOGIN_URL, {"user": self._user, "password": self._pw_md5}, "login"
        )
        if not isinstance(payload, dict):
            raise JudoCloudError("login: unexpected answer")
        if payload.get("token"):
            token = str(payload["token"])
        elif _is_rejection(payload):
            raise JudoCloudAuthError("login rejected by myjudo.eu")
        else:
            raise JudoCloudError(f"login: no token (status {payload.get('status')!r})")
        _LOGGER.debug("cloud login successful")
        self._token = token
        return token

    async def _ensure_token(self) -> str:
        if self._token is None:
            return await self._login()
        return self._token

    async def _request_device_data(self, token: str) -> Any:
        return await self._get(DEVICE_DATA_URL, {"token": token}, "device data")

    async def get_state(self) -> dict[str, Any]:
        """Fetch the cloud device-data payload and return the parsed values.

        On stale/expired tokens this transparently re-logs in once. While
        errors persist, it logs in again at most every CLOUD_RELOGIN_BACKOFF_S.
        """
        async with self._lock:
            token = await self._ensure_token()
            payload = await self._request_device_data(token)

            now = time.monotonic()
            if (
                isinstance(payload, dict)
                and payload.get("status") == "error"
                and (
                    self._relogin_at is None
                    or now - self._relogin_at >= CLOUD_RELOGIN_BACKOFF_S
                )
            ):
                # The expired-token text is not documented; an error gets one
                # fresh token before it counts.
                _LOGGER.debug("cloud answered with an error, logging in again")
                self._relogin_at = now
                self._token = None
                token = await self._login()
                payload = await self._request_device_data(token)

            if not isinstance(payload, dict) or payload.get("status") != "ok":
                status = payload.get("status") if isinstance(payload, dict) else None
                raise JudoCloudError(f"unexpected cloud response (status {status!r})")

            self._relogin_at = None
            return _parse_state(payload)


def _is_rejection(payload: dict[str, Any]) -> bool:
    """Whether a login answer rejects the credentials (status=error / "login failed")."""
    return (
        payload.get("status") == "error"
        and "login failed" in str(payload.get("data", "")).lower()
    )


# --- parser -----------------------------------------------------------------


def _le_int(hexstr: str, start: int, end: int) -> int | None:
    """Parse a little-endian unsigned integer from a hex sub-string."""
    try:
        return int.from_bytes(bytes.fromhex(hexstr[start:end]), "little")
    except ValueError:
        return None


def _index_data(payload: dict[str, Any], index: int) -> str | None:
    """Walk the deeply nested cloud payload to extract one register's hex."""
    try:
        data = payload["data"][0]["data"][0]["data"][str(index)]["data"]
    except (KeyError, IndexError, TypeError):
        return None
    if not isinstance(data, str) or not data:
        return None
    return data


def _parse_state(payload: dict[str, Any]) -> dict[str, Any]:
    """Map the cloud payload onto a flat dict of values used by entities.

    Index map verified against danielegger1's appdaemon code (i-soft SAFE+):
        7  : days_until_maintenance (uint16 LE, value is hours -> /24)
        93 : [6:8] battery_backup_percent (uint8)
        790: [34:38] live_flow_l_per_h (uint16 LE)
             [54:56] input_hardness_dh (uint8)
        791: [2:4]   regeneration_active (uint8)
             [62:66] regeneration_count (uint16 LE)
        792: [2:4]   water_lock (uint8)
             [38:40] holiday_mode (uint8)
    """
    result: dict[str, Any] = {}

    # Maintenance interval
    h = _index_data(payload, 7)
    if h is not None:
        hours = _le_int(h, 0, 4)
        if hours is not None:
            result["days_until_maintenance"] = int(hours / 24)

    # Battery backup
    h = _index_data(payload, 93)
    if h is not None and len(h) >= 8:
        result["battery_backup_percent"] = _le_int(h, 6, 8)

    # Live readings
    h = _index_data(payload, 790)
    if h is not None and len(h) >= 56:
        result["live_flow_l_per_h"] = _le_int(h, 34, 38)
        ih = _le_int(h, 54, 56)
        if ih is not None:
            result["input_hardness_dh"] = ih

    # Regeneration
    h = _index_data(payload, 791)
    if h is not None and len(h) >= 66:
        result["regeneration_count"] = _le_int(h, 62, 66)
        active = _le_int(h, 2, 4)
        if active is not None:
            result["regeneration_active"] = bool(active & 0x0F)

    # Operating mode
    h = _index_data(payload, 792)
    if h is not None and len(h) >= 40:
        result["index_792_hex"] = h
        wl = _le_int(h, 2, 4)
        if wl is not None:
            result["water_lock_raw"] = wl
            result["water_lock_active"] = wl > 0
        hm = _le_int(h, 38, 40)
        if hm is not None:
            result["holiday_mode_raw"] = hm

    result["status_text"] = _status(result)
    return result


def _status(values: dict[str, Any]) -> str | None:
    """The status derived from the parsed values; None when none of them was read.

    The byte at register 792 [38:40] encodes the active operating-mode on
    i-soft K SAFE+: 0=off, 3=leakage protection / limited usage (mode 1),
    5=mode 2, 9=valve fully locked. On older i-soft SAFE+ models the same
    byte was labelled "vacation mode" — empirically on i-soft K SAFE+ it
    also reflects leakage protection, so we use a generic label.
    """
    if not values.keys() & {
        "regeneration_active",
        "water_lock_active",
        "holiday_mode_raw",
    }:
        # Nothing is known about the valve: no all-clear.
        return None
    mode_raw = values.get("holiday_mode_raw")
    if values.get("regeneration_active"):
        return "regenerating"
    if mode_raw == 9 or values.get("water_lock_active"):
        return "valve_locked"
    if mode_raw in (3, 5):
        return "leakage_protection"
    return "normal"
