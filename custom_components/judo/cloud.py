"""Cloud client for myjudo.eu.

The local API of the connectivity module does not tell everything: live flow,
regeneration counter, emergency battery, maintenance and the state of the valve
are only shown by JUDO's cloud. It is optional and used only with the user's
myjudo.eu account.

The protocol was first described by github.com/danielegger1/
Judo-i-soft-save-plus-appdaemon; what the values mean follows JUDO's own web app.
"""

import asyncio
from collections.abc import Iterator
from dataclasses import dataclass, field
import hashlib
import logging
import time
from typing import Any

import aiohttp

from .api import read_json
from .const import CLOUD_BASE_URL, CLOUD_RELOGIN_BACKOFF_S, REQUEST_TIMEOUT
from .models import ISOFT, SAFE, SOFTENERS, SOFTWELL, Family, Model

_LOGGER = logging.getLogger(__name__)

# The answer grows with the units of the account; one takes about 4 KB.
MAX_ANSWER = 1024 * 1024
# JUDO's app warns that the values are not current above this (register "df").
MAX_AGE = 10
# Registers that hold a table of 32 bytes, sent as "<n>:<hex>".
TABLE_SIZE = 32


class JudoCloudError(Exception):
    """Generic cloud-side failure."""


class JudoCloudAuthError(JudoCloudError):
    """myjudo.eu rejected the credentials."""


class JudoCloudOutdatedError(JudoCloudError):
    """The account has the unit, but the unit has stopped sending values."""


@dataclass(frozen=True, slots=True)
class CloudState:
    """What the cloud knows about the unit; None: not told for this model."""

    live_flow_l_per_h: int | None = None
    input_hardness_dh: int | None = None
    regeneration_count: int | None = None
    battery_percent: int | None = None
    days_until_maintenance: int | None = None
    status: str | None = None
    # The bytes that status and battery are derived from, for diagnostics only.
    raw: dict[str, str] = field(default_factory=dict)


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

    A token is obtained on first use. When the backend answers a request made
    with an older token with status=error, the client logs in once more and
    repeats the request; while errors persist, at most every
    CLOUD_RELOGIN_BACKOFF_S. A token obtained in the same call is not
    replaced at once.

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
                # A redirect would take the account along to another server.
                self._session.get(url, params=params, allow_redirects=False) as resp,
            ):
                if resp.status != 200:
                    raise JudoCloudError(f"{what}: HTTP {resp.status}")
                return await read_json(resp, MAX_ANSWER)
        # "from None": a chained aiohttp error may carry the URL with the
        # password hash or token into a traceback.
        except TimeoutError:
            raise JudoCloudError(f"{what}: timed out") from None
        except (aiohttp.ClientError, OSError) as err:
            raise JudoCloudError(
                f"{what}: connection error ({type(err).__name__})"
            ) from None
        except ValueError as err:
            raise JudoCloudError(f"{what}: {err}") from None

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

    async def get_state(self, number: int | None, model: Model | None) -> CloudState:
        """The values of one unit: the one with the device number, if known.

        model is what the unit itself reports; without it the cloud's type counts.
        """
        async with self._lock:
            fresh = self._token is None
            token = await self._login() if self._token is None else self._token
            payload = await self._get(DEVICE_DATA_URL, {"token": token}, "device data")

            now = time.monotonic()
            if (
                not fresh
                and isinstance(payload, dict)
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
                payload = await self._get(
                    DEVICE_DATA_URL, {"token": token}, "device data"
                )

            if not isinstance(payload, dict) or payload.get("status") != "ok":
                status = payload.get("status") if isinstance(payload, dict) else None
                raise JudoCloudError(f"unexpected cloud response (status {status!r})")

            self._relogin_at = None
            return parse_state(payload, number, model)


def _is_rejection(payload: dict[str, Any]) -> bool:
    """Whether a login answer rejects the credentials."""
    text = str(payload.get("data", "")).lower()
    return payload.get("status") == "error" and (
        "login failed" in text or "login fehlgeschlagen" in text
    )


# --- reading the answer -------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Unit:
    """One unit of the account: data[i] describes its module, data[i].data[j] itself."""

    online: bool
    model: Model | None
    registers: dict[str, Any]

    def register(self, index: int) -> str | None:
        """The data of a register; None if it is missing or no text."""
        entry = self.registers.get(str(index))
        data = entry.get("data") if isinstance(entry, dict) else None
        return data if isinstance(data, str) else None

    def raw(self, index: int) -> bytes:
        """The bytes of a register; none if it is missing or no hex."""
        try:
            return bytes.fromhex(self.register(index) or "")
        except ValueError:
            return b""

    def table(self, index: int) -> bytes | None:
        """One of the registers 790 to 792; None unless it is complete."""
        try:
            table = bytes.fromhex((self.register(index) or "").rpartition(":")[2])
        except ValueError:
            return None
        return table if len(table) == TABLE_SIZE else None

    @property
    def outdated(self) -> bool:
        """Whether the unit has stopped sending; the cloud repeats the last values."""
        try:
            age = int(str(self.registers.get("df")))
        except ValueError:
            age = 0
        tables = [self.register(index) for index in (790, 791, 792)]
        cut = any(table is not None and len(table) < 4 for table in tables)
        return not self.online or age > MAX_AGE or cut


def _dicts(value: Any) -> Iterator[dict[str, Any]]:
    """The dicts in a list; nothing if it is none."""
    if isinstance(value, list):
        yield from (item for item in value if isinstance(item, dict))


def _model(code: Any) -> Model | None:
    """The model of a type code such as "0x42"."""
    try:
        return SOFTENERS.get(int(str(code), 16))
    except ValueError:
        return None


def _units(payload: dict[str, Any]) -> list[_Unit]:
    return [
        _Unit(
            str(module.get("status")).lower() != "offline",
            _model(device.get("dt")),
            device["data"] if isinstance(device.get("data"), dict) else {},
        )
        for module in _dicts(payload.get("data"))
        for device in _dicts(module.get("data"))
    ]


def _find(units: list[_Unit], number: int | None, model: Model | None) -> _Unit:
    """The unit of this entry; an error rather than the values of another one."""
    if number is not None:
        # The number of an i-soft Pro may be stored either way round.
        ours = number.to_bytes(4, "little")
        named = [unit for unit in units if unit.raw(3) in (ours, ours[::-1])]
        if named:
            # After its module was replaced the account may hold the unit twice.
            return min(named, key=lambda unit: unit.outdated)
    candidates = [
        unit
        for unit in units
        if model is not None
        and unit.model == model
        # A unit that tells a different number is another one. What an i-soft Pro
        # tells there is not known.
        and (number is None or not unit.raw(3) or model.family.big_endian)
    ]
    if len(candidates) != 1:
        raise JudoCloudError("this unit is not in the account, or cannot be told apart")
    return candidates[0]


def parse_state(
    payload: dict[str, Any], number: int | None, model: Model | None
) -> CloudState:
    """The values of a device-data answer, as JUDO's app reads them.

    7    maintenance: 2 bytes little-endian, hours
    93   emergency battery: byte 3, percent
    790  byte 1 bit 1: battery fitted; bytes 16-17: flow in l/h; byte 26: raw
         water hardness in °dH
    791  byte 0 bit 0: regenerating; bytes 30-31: regenerations
    792  valve and vacation mode, see _status

    The i-soft Pro has a layout of its own, of which only the number of
    regenerations and the battery are used here: byte 0 of 232, percent. 93 has the
    same bytes from the last battery test.
    """
    unit = _find(_units(payload), number, model)
    model = model or unit.model
    if model is None:
        raise JudoCloudError("the type of the unit is not known yet")
    if unit.outdated:
        raise JudoCloudOutdatedError("the unit has no connection to myjudo.eu")
    family = model.family
    t790, t791, t792 = unit.table(790), unit.table(791), unit.table(792)
    raw = {
        "93": unit.raw(93).hex(),
        "790": t790[:2].hex() if t790 else "",
        "791": t791[:1].hex() if t791 else "",
        "792": t792[:19].hex() if t792 else "",
    }
    regenerations = int.from_bytes(t791[30:32], "little") if t791 else None
    if family.big_endian:
        batteries = [unit.raw(index) for index in (232, 93)]
        return CloudState(
            regeneration_count=regenerations,
            battery_percent=next(
                (data[0] for data in batteries if len(data) == 5 and any(data)), None
            ),
            raw=raw | {"232": batteries[0].hex()},
        )
    hours = unit.raw(7)
    return CloudState(
        live_flow_l_per_h=int.from_bytes(t790[16:18], "little") if t790 else None,
        input_hardness_dh=t790[26] if t790 else None,
        regeneration_count=regenerations,
        battery_percent=_battery(unit.raw(93), t790) if family != SOFTWELL else None,
        days_until_maintenance=(
            int.from_bytes(hours[:2], "little") // 24 if len(hours) >= 2 else None
        ),
        status=_status(family, t791, t792),
        raw=raw,
    )


def _battery(data: bytes, t790: bytes | None) -> int | None:
    """Percent of the emergency battery; None if none is fitted (then all is 0)."""
    fitted = t790 is not None and bool(t790[1] & 0x02)
    return data[3] if fitted and len(data) >= 4 and any(data) else None


def _status(family: Family, t791: bytes | None, t792: bytes | None) -> str | None:
    """The state of the unit, one of const.STATUS_OPTIONS; None if it is not told.

    792 byte 0: 0x80 valve closed, on units without a valve the leakage alarm;
    0x01 vacation mode running. Byte 18 is the variant of it that is set, whether
    it runs or not; 0x08 is the one that closes the valve.
    """
    regenerating = None if t791 is None else bool(t791[0] & 0x01)
    if family in (SAFE, ISOFT):
        if t792 is None:
            return "regenerating" if regenerating else None
        if t792[0] & 0x80:
            return "valve_locked" if family == SAFE else "leakage_alarm"
        vacation = family == SAFE and bool(t792[0] & 0x01)
        if vacation and t792[18] & 0x08:
            return "valve_locked"
        if vacation and not regenerating:
            return "vacation"
    elif regenerating is None:
        return None
    return "regenerating" if regenerating else "normal"
