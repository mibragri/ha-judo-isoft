"""HTTP client for the JUDO connectivity module."""

import asyncio
import base64
from contextlib import suppress
from dataclasses import dataclass, field
from ipaddress import IPv6Address
import itertools
import json
import logging
import re
import time
from typing import Any

import aiohttp
from yarl import URL

from .const import (
    CMD_VACATION_START,
    CMD_VALVE_CLOSE,
    CMD_VALVE_OPEN,
    MIN_API_GAP,
    REQUEST_TIMEOUT,
)
from .models import SAFE, Family
from .registers import DEVICE_NUMBER, DEVICE_TYPE, Register

_LOGGER = logging.getLogger(__name__)

# Closing the valve is tried this often before the user is told that it failed.
ATTEMPTS = 3
# Commands that are repeated, and the later commands that make a repeat wrong:
# after "close" and "open" the water must not go off again. A close is given up
# for nothing else, also not for a vacation mode that leaves the water on.
ENDED_BY = {
    CMD_VALVE_CLOSE: {CMD_VALVE_OPEN},
    CMD_VALVE_OPEN: {CMD_VALVE_CLOSE, CMD_VACATION_START},
    CMD_VACATION_START: {CMD_VALVE_CLOSE, CMD_VALVE_OPEN},
}
# The module asks for 2 seconds (Retry-After); nothing it sends may stop us for long.
MAX_RETRY_AFTER = 60.0
# What a failing read returns instead of the device type and number.
NO_TYPE = (0, 0xFF)
NO_NUMBER = (0, 0xFFFFFFFF)
# An answer is a few hundred bytes.
MAX_ANSWER = 64 * 1024
# How much of an answer goes into an error text.
_SHOWN = 40

_HEX = re.compile(r"(?:[0-9A-Fa-f]{2})*")


class JudoApiError(Exception):
    """A request to the module failed."""


class JudoApiAuthError(JudoApiError):
    """The module rejected the username or password (HTTP 401)."""


class JudoApiConnectionError(JudoApiError):
    """The module did not answer (timeout or connection error)."""


class JudoApiEmptyError(JudoApiError):
    """The module answered without data (unsupported register or rate limit)."""


class JudoApiUnsupportedError(JudoApiError):
    """The unit does not know the command (HTTP 400)."""


class JudoApiRefusedError(JudoApiError):
    """The unit answered with an error code instead of data."""


class JudoApiBusyError(JudoApiError):
    """The unit had no time for the request (HTTP 429 or 503)."""


def module_url(address: str) -> URL:
    """The root URL of a module; ValueError if the address cannot be used.

    The module speaks plain HTTP. An i-soft Pro with a newer firmware is
    reported to answer only on HTTPS: only an explicit https:// means that.
    """
    text = address.strip()
    with suppress(ValueError):
        text = f"[{IPv6Address(text)}]"
    url = URL(text if "://" in text else f"http://{text}")
    if url.scheme not in ("http", "https") or not url.host or " " in url.host:
        raise ValueError(f"not an address: {address!r}")
    return url.origin()


def clean_address(address: str) -> str:
    """The address as it is stored: host and port, with the scheme only for HTTPS."""
    return str(module_url(address)).removeprefix("http://")


async def read_json(resp: aiohttp.ClientResponse, limit: int) -> Any:
    """Decode a JSON answer of at most limit bytes; ValueError if it is none."""
    body = bytearray()
    async for chunk in resp.content.iter_chunked(8192):
        body += chunk
        if len(body) > limit:
            raise ValueError("the answer is too long")
    try:
        # Everything that is used is ASCII: other bytes need not be valid.
        return json.loads(body.decode("utf-8-sig", errors="replace"))
    except (ValueError, RecursionError):
        raise ValueError("the answer is not JSON") from None


def _error_code(data: bytes) -> int | None:
    """The code of an error frame: FF and two bytes; 5 means formally correct."""
    if len(data) == 3 and data[0] == 0xFF:
        code = int.from_bytes(data[1:], "big")
        return code if code < 5 else None
    return None


def _retry_after(resp: aiohttp.ClientResponse) -> float:
    try:
        seconds = float(resp.headers.get("Retry-After", 0))
    except ValueError:
        return 0
    return min(seconds, MAX_RETRY_AFTER)


@dataclass(eq=False, slots=True)
class _Ticket:
    """A request that waits for its turn."""

    order: tuple[bool, int]  # urgent requests first, then as they came
    wake: asyncio.Event = field(default_factory=asyncio.Event)


class Throttle:
    """One request at a time to a module, with its rate-limit gap in between.

    Every client that talks to the same module must share one Throttle
    (see coordinator.async_get_api), or their requests would interleave.
    """

    def __init__(self) -> None:
        """Initialize the throttle."""
        self._numbers = itertools.count()
        self._waiting: list[_Ticket] = []
        self._busy = False
        self._free_at = 0.0  # monotonic seconds

    async def acquire(self, *, urgent: bool) -> None:
        """Wait for the turn of one request; release must follow."""
        ticket = _Ticket((not urgent, next(self._numbers)))
        self._waiting.append(ticket)
        try:
            while True:
                ready = not self._busy and self._first() is ticket
                wait = self._free_at - time.monotonic()
                if ready and wait <= 0:
                    self._busy = True
                    return
                ticket.wake.clear()
                with suppress(TimeoutError):
                    async with asyncio.timeout(wait if ready else None):
                        await ticket.wake.wait()
        finally:
            self._waiting.remove(ticket)
            self._wake_first()

    def release(self, pause: float) -> None:
        """End the turn; the next request starts after pause seconds."""
        self._busy = False
        self._free_at = time.monotonic() + pause
        self._wake_first()

    def _first(self) -> _Ticket | None:
        return min(self._waiting, key=lambda ticket: ticket.order, default=None)

    def _wake_first(self) -> None:
        if (first := self._first()) is not None:
            first.wake.set()


class JudoApi:
    """Async client for the JUDO connectivity module.

    The module honors only requests at least about 10 seconds apart; the
    throttle serializes the calls and keeps that gap.
    """

    def __init__(
        self,
        address: str,
        username: str,
        password: str,
        session: aiohttp.ClientSession,
        throttle: Throttle,
    ) -> None:
        """Initialize the client."""
        self._root = module_url(address) / "api" / "rest"
        credentials = f"{username}:{password}"
        try:
            raw = credentials.encode("latin-1")
        except UnicodeEncodeError:
            raw = credentials.encode()
        self._headers = {"Authorization": f"Basic {base64.b64encode(raw).decode()}"}
        self._session = session
        self.throttle = throttle
        # When each command was last given, as a running number (see ENDED_BY).
        self._numbers = itertools.count(1)
        self._given: dict[str, int] = {}

    async def _send(self, method: str, command: str, *, urgent: bool) -> bytes:
        """Send one request and return the data of the answer."""
        await self.throttle.acquire(urgent=urgent)
        pause = MIN_API_GAP
        try:
            async with (
                asyncio.timeout(REQUEST_TIMEOUT),
                self._session.request(
                    method,
                    self._root / command,
                    headers=self._headers,
                    allow_redirects=False,
                ) as resp,
            ):
                if resp.status in (429, 503):
                    pause = max(pause, _retry_after(resp))
                _check_status(resp.status, command)
                payload = await read_json(resp, MAX_ANSWER)
        except TimeoutError as err:
            raise JudoApiConnectionError(f"no answer to {command} in time") from err
        except (aiohttp.ClientError, OSError) as err:
            raise JudoApiConnectionError(
                f"no connection for {command}: {err or type(err).__name__}"
            ) from err
        except ValueError as err:
            raise JudoApiError(f"{command}: {err}") from err
        finally:
            self.throttle.release(pause)
        return _data(payload, command)

    async def read[T](
        self, register: Register[T], family: Family, *, urgent: bool = False
    ) -> T:
        """Read a register; a unit that was busy is asked once more."""
        command = register.command
        try:
            data = await self._send("GET", command, urgent=urgent)
        except JudoApiBusyError as err:
            _LOGGER.debug("%s, asking again", err)
            data = await self._send("GET", command, urgent=urgent)
        if not data:
            raise JudoApiEmptyError(f"empty answer for {command}")
        try:
            return register.decode(data, family)
        except ValueError as err:
            raise JudoApiError(
                f"unexpected value for {command}: {data.hex()[:_SHOWN]}"
            ) from err

    async def get_type(self, *, urgent: bool = False) -> int:
        """The device type, to be known before any other command is sent."""
        code = await self.read(DEVICE_TYPE, SAFE, urgent=urgent)
        if code in NO_TYPE:
            raise JudoApiError("the unit tells no device type")
        return code

    async def get_number(self, *, urgent: bool = False) -> int:
        """The number that identifies the unit (see Family.serial_number)."""
        number = await self.read(DEVICE_NUMBER, SAFE, urgent=urgent)
        if number in NO_NUMBER:
            raise JudoApiError("the unit tells no device number")
        return number

    async def act(self, command: str) -> None:
        """Let the unit do something.

        The commands in ENDED_BY do no harm when they arrive twice: they go
        before all waiting reads and are repeated until they work. Any other
        command (a regeneration) is sent once, because it may have worked.
        """
        self._given[command] = number = next(self._numbers)
        ended_by = ENDED_BY.get(command)
        attempt = 1
        while True:
            try:
                await self._send("POST", command, urgent=ended_by is not None)
            except JudoApiUnsupportedError:
                raise
            except JudoApiError as err:
                if (
                    ended_by is None
                    or attempt == ATTEMPTS
                    or any(self._given.get(newer, 0) > number for newer in ended_by)
                ):
                    raise
                _LOGGER.warning("%s, trying again", err)
                attempt += 1
            else:
                return


def _check_status(status: int, command: str) -> None:
    """Raise the error that an HTTP status stands for."""
    if status == 200:
        return
    message = f"HTTP {status} for {command}"
    if status == 401:
        raise JudoApiAuthError(message)
    if status == 400:
        raise JudoApiUnsupportedError(message)
    if status in (429, 503):
        raise JudoApiBusyError(message)
    raise JudoApiError(message)


def _data(payload: Any, command: str) -> bytes:
    """The data field as bytes; an error code in it is an error."""
    if not isinstance(payload, dict):
        raise JudoApiError(f"unexpected answer for {command}")
    data = payload.get("data")
    if data is None:
        return b""
    if not isinstance(data, str) or not _HEX.fullmatch(data):
        raise JudoApiError(f"unexpected data for {command}: {str(data)[:_SHOWN]}")
    raw = bytes.fromhex(data)
    if (code := _error_code(raw)) is not None:
        raise JudoApiRefusedError(f"the unit answered {command} with error {code}")
    return raw
