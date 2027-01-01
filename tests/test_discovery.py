"""Tests for modules that ask the router for an address."""

import asyncio
from collections.abc import AsyncGenerator, Generator
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.judo.api import clean_address
from custom_components.judo.const import CONF_CLOUD_USER, CONF_MODEL, DOMAIN
from custom_components.judo.coordinator import async_get_api
from homeassistant.config_entries import (
    SOURCE_DHCP,
    SOURCE_IGNORE,
    SOURCE_USER,
    ConfigEntryDisabler,
    ConfigEntryState,
    ConfigFlowResult,
)
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo

from .conftest import (
    CLOUD_USER,
    HOST,
    UNIQUE_ID,
    FakeCloud,
    FakeJudo,
    Reply,
    default_registers,
    le,
    make_entry,
)
from .harness import AiohttpClientMocker, MockConfigEntry

BEFORE = "192.0.2.99"  # where nobody answers, unless a test puts a module there
USER_INPUT = {CONF_HOST: HOST, CONF_USERNAME: "admin", CONF_PASSWORD: "pw"}
MAC = "0200000000aa"
OTHER_NUMBER = 87654321


@pytest.fixture(autouse=True)
async def no_setup(hass: HomeAssistant) -> AsyncGenerator[None]:
    """Do not set up the entry; a scheduled reload runs before the patch ends."""
    with patch("custom_components.judo.async_setup_entry", return_value=True):
        yield
        await hass.async_block_till_done()


@pytest.fixture(autouse=True)
def names(hass: HomeAssistant) -> Generator[dict[str, str]]:
    """What the names in the network lead to; all others are unknown."""
    known: dict[str, str] = {}

    async def look_up(host: str, port: None) -> list[tuple[Any, ...]]:
        if host not in known:
            raise OSError("unknown name")
        return [(2, 1, 6, "", (known[host], 0))]

    with patch.object(hass.loop, "getaddrinfo", look_up):
        yield known


@pytest.fixture
def old(aioclient_mock: AiohttpClientMocker) -> FakeJudo:
    """Who answers at the address the module had before: nobody at first."""
    module = FakeJudo(aioclient_mock, BEFORE)
    module.broken |= set(default_registers())
    return module


def _other(module: FakeJudo) -> None:
    """Another unit than that of the entry."""
    module.broken.clear()
    module.registers["0600"] = le(OTHER_NUMBER)


async def _lease(
    hass: HomeAssistant, ip: str = HOST, mac: str = MAC, name: str = "connectivity-0"
) -> ConfigFlowResult:
    """A module asks for an address."""
    return await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_DHCP},
        data=DhcpServiceInfo(ip=ip, hostname=name, macaddress=mac),
    )


async def _enter(
    hass: HomeAssistant, flow_id: str | None = None, **values: str
) -> ConfigFlowResult:
    """Fill in the offered card, or a form opened by hand."""
    flows = hass.config_entries.flow
    if flow_id is None:
        form = await flows.async_init(DOMAIN, context={"source": SOURCE_USER})
        flow_id = form["flow_id"]
    return await flows.async_configure(flow_id, USER_INPUT | values)


def _cards(hass: HomeAssistant) -> list[str]:
    """The addresses of the modules that are offered."""
    return [
        flow["context"]["title_placeholders"]["host"]
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    ]


# --- a new module -------------------------------------------------------------


async def test_a_found_module_only_needs_its_password(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """The address is filled in; nothing is sent before the user agrees."""
    result = await _lease(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    suggested = {
        str(key): (key.description or {}).get("suggested_value")
        for key in result["data_schema"].schema
    }
    assert suggested[CONF_HOST] == HOST
    defaults = {
        str(key): key.default()
        for key in result["data_schema"].schema
        if callable(key.default)
    }
    assert defaults == {CONF_USERNAME: "admin", CONF_PASSWORD: "Connectivity"}
    assert _cards(hass) == [HOST]
    assert judo.reads == []
    assert (await _lease(hass))["reason"] == "already_in_progress"
    result = await _enter(hass, result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == UNIQUE_ID
    assert _cards(hass) == []


async def test_the_card_goes_when_the_module_is_added_by_hand(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """It would only end in "already configured"; that of another module stays."""
    await _lease(hass)
    await _lease(hass, "192.0.2.50", "0200000000bb")
    assert (await _enter(hass))["type"] is FlowResultType.CREATE_ENTRY
    assert _cards(hass) == ["192.0.2.50"]


async def test_the_card_goes_when_an_entry_gets_its_address(
    hass: HomeAssistant, judo: FakeJudo, old: FakeJudo
) -> None:
    """The user entered the new address under Reconfigure."""
    judo.broken.add("FF00")
    entry = make_entry(data={CONF_HOST: BEFORE})
    entry.add_to_hass(hass)
    await _lease(hass)
    assert _cards(hass) == [HOST]
    judo.broken.clear()
    form = await entry.start_reconfigure_flow(hass)
    await hass.config_entries.flow.async_configure(form["flow_id"], USER_INPUT)
    assert entry.data[CONF_HOST] == HOST
    assert _cards(hass) == []


async def test_a_unit_is_only_added_once(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud
) -> None:
    """Of two forms the slower one must not replace the entry of the other."""
    cloud.hold = asyncio.Event()
    slow = hass.async_create_task(
        _enter(hass, cloud_user=CLOUD_USER, cloud_password="x")
    )
    while not any("token" in url.query for url in cloud.urls):
        await asyncio.sleep(0)
    first = (await _enter(hass))["result"]
    cloud.hold.set()
    assert (await slow)["reason"] == "already_configured"
    assert hass.config_entries.async_entries(DOMAIN) == [first]


async def test_a_card_has_the_latest_address(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """The module may get another one before the user opens the card."""
    await _lease(hass, "192.0.2.50")
    await _lease(hass, "192.0.2.51", "0200000000bb")
    await _lease(hass)
    assert sorted(_cards(hass)) == [HOST, "192.0.2.51"]


async def test_a_card_can_be_ignored_after_an_error(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud
) -> None:
    """It is recognised by its MAC address the next time."""
    cloud.down = True
    card = await _lease(hass)
    result = await _enter(
        hass, card["flow_id"], cloud_user=CLOUD_USER, cloud_password="x"
    )
    assert result["errors"] == {"base": "cloud_cannot_connect"}
    (flow,) = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_IGNORE},
        data={"unique_id": flow["context"]["unique_id"], "title": "module"},
    )
    assert (await _lease(hass))["reason"] == "already_configured"
    assert _cards(hass) == []


# --- a known module -----------------------------------------------------------


@pytest.mark.parametrize("address", [HOST, f"https://{HOST}", f"{HOST}:8080"])
@pytest.mark.parametrize("disabled_by", [None, ConfigEntryDisabler.USER])
async def test_a_module_at_its_known_address(
    hass: HomeAssistant,
    judo: FakeJudo,
    address: str,
    disabled_by: ConfigEntryDisabler | None,
) -> None:
    """Happens with every lease: nobody is bothered, the module neither."""
    entry = make_entry(data={CONF_HOST: address}, disabled_by=disabled_by)
    entry.add_to_hass(hass)
    assert (await _lease(hass))["reason"] == "already_configured"
    assert judo.reads == []


@pytest.mark.parametrize("name", ["connectivity-0", "Connectivity-0.fritz.box"])
async def test_a_module_known_by_its_name(
    hass: HomeAssistant, judo: FakeJudo, name: str
) -> None:
    """The name follows by itself, whether the module answers just now or not."""
    entry = make_entry(data={CONF_HOST: name})
    entry.add_to_hass(hass)
    assert (await _lease(hass))["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == name
    assert judo.reads == []


@pytest.mark.parametrize(
    ("address", "result"),
    [
        (HOST, FlowResultType.ABORT),
        (BEFORE, FlowResultType.FORM),
        (None, FlowResultType.FORM),
    ],
)
async def test_a_module_with_another_name(
    hass: HomeAssistant,
    judo: FakeJudo,
    aioclient_mock: AiohttpClientMocker,
    names: dict[str, str],
    address: str | None,
    result: FlowResultType,
) -> None:
    """One the user gave it: it leads to this module, to another or nowhere."""
    FakeJudo(aioclient_mock, "softener.example")
    if address is not None:
        names["softener.example"] = address
    make_entry(data={CONF_HOST: "softener.example"}).add_to_hass(hass)
    assert (await _lease(hass))["type"] is result
    assert judo.reads == []


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (BEFORE, HOST),
        (f"https://{BEFORE}", f"https://{HOST}"),
        (f"{BEFORE}:8080", f"{HOST}:8080"),
    ],
)
async def test_a_known_module_with_a_new_address(
    hass: HomeAssistant, judo: FakeJudo, old: FakeJudo, before: str, after: str
) -> None:
    """The entry follows at once, whatever the last cycle said.

    Home Assistant tells a new address only once, mostly before a cycle fails.
    """
    entry = make_entry(data={CONF_HOST: before})
    entry.add_to_hass(hass)
    throttle = async_get_api(hass, entry.data).throttle
    assert (await _lease(hass))["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == after
    assert clean_address(str(judo.urls[0])) == after
    # The module has just been asked: the next request has to wait for that.
    assert async_get_api(hass, entry.data).throttle is throttle
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


async def test_a_module_that_is_still_starting(
    hass: HomeAssistant, judo: FakeJudo, old: FakeJudo
) -> None:
    """Home Assistant tells the address when the module asks for it, before it has it."""
    judo.once["FF00"] = [Reply(exc=OSError("unreachable")), Reply()]
    entry = make_entry(data={CONF_HOST: BEFORE})
    entry.add_to_hass(hass)
    assert (await _lease(hass))["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == HOST


@pytest.mark.parametrize("account", [None, {"cloud_user": "b", "cloud_password": "c"}])
async def test_what_the_user_changes_meanwhile_stays(
    hass: HomeAssistant,
    judo: FakeJudo,
    old: FakeJudo,
    account: dict[str, str] | None,
) -> None:
    """The cloud account under Reconfigure, while the module is still starting."""
    entry = make_entry(cloud=True, data={CONF_HOST: BEFORE})
    entry.add_to_hass(hass)
    changed = make_entry(data={CONF_HOST: BEFORE, **(account or {})}).data
    judo.hold["FF00"] = asyncio.Event()
    lease = hass.async_create_task(_lease(hass))
    while not judo.reads:
        await asyncio.sleep(0)
    hass.config_entries.async_update_entry(entry, data=changed)
    judo.hold["FF00"].set()
    assert (await lease)["reason"] == "already_configured"
    assert entry.data == {**changed, CONF_HOST: HOST}


@pytest.mark.parametrize("by", ["lease", "form"])
async def test_an_entry_that_is_deleted_meanwhile(
    hass: HomeAssistant, judo: FakeJudo, old: FakeJudo, by: str
) -> None:
    """Its module is a new one again."""
    entry = make_entry(data={CONF_HOST: BEFORE})
    entry.add_to_hass(hass)
    waiting = judo if by == "lease" else old
    waiting.hold["FF00"] = asyncio.Event()
    flow = hass.async_create_task(_lease(hass) if by == "lease" else _enter(hass))
    while not waiting.reads:
        await asyncio.sleep(0)
    await hass.config_entries.async_remove(entry.entry_id)
    waiting.hold["FF00"].set()
    if by == "lease":
        assert (await flow)["type"] is FlowResultType.FORM
        assert _cards(hass) == [HOST]
    else:
        assert (await flow)["type"] is FlowResultType.CREATE_ENTRY


async def test_a_module_that_takes_too_long_is_offered(
    hass: HomeAssistant, judo: FakeJudo, old: FakeJudo, waited: AsyncMock
) -> None:
    """Who fills in the card repairs the entry; its cloud account stays."""
    judo.broken.add("FF00")
    entry = make_entry(cloud=True, data={CONF_HOST: BEFORE, CONF_MODEL: "i-soft K"})
    entry.add_to_hass(hass)
    card = await _lease(hass)
    assert card["type"] is FlowResultType.FORM
    assert judo.reads == ["FF00"] * 4
    assert sum(call.args[0] for call in waited.await_args_list) == 45
    judo.broken.clear()
    result = await _enter(hass, card["flow_id"], password="new")
    assert result["reason"] == "address_updated"
    assert entry.data[CONF_HOST] == HOST
    assert entry.data[CONF_PASSWORD] == "new"
    assert entry.data[CONF_CLOUD_USER] == CLOUD_USER
    assert entry.data[CONF_MODEL] == "i-soft K"


async def test_adding_a_known_unit_again_leaves_a_working_entry_alone(
    hass: HomeAssistant, judo: FakeJudo, old: FakeJudo, waited: AsyncMock
) -> None:
    """A name, or a module with cable and Wi-Fi: what the user entered stays.

    It may be the same module: asked at once, it would not answer.
    """
    old.broken.clear()
    entry = make_entry(data={CONF_HOST: BEFORE})
    entry.add_to_hass(hass)
    assert (await _enter(hass))["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == BEFORE
    waited.assert_awaited_once_with(11)


async def test_an_address_that_works_again_stays(
    hass: HomeAssistant, judo: FakeJudo, old: FakeJudo
) -> None:
    """Another name of the module, which was only restarting."""
    old.broken.clear()
    old.once["FF00"] = [Reply(exc=OSError("unreachable"))]
    entry = make_entry(data={CONF_HOST: BEFORE})
    entry.add_to_hass(hass)
    assert (await _lease(hass))["reason"] == "already_configured"
    assert judo.reads
    assert entry.data[CONF_HOST] == BEFORE


async def test_an_ignored_card_does_not_keep_an_entry_from_following(
    hass: HomeAssistant, judo: FakeJudo, old: FakeJudo
) -> None:
    """The user ignored the card and added the module by hand."""
    ignored = MockConfigEntry(
        domain=DOMAIN, source=SOURCE_IGNORE, unique_id="02:00:00:00:00:aa"
    )
    ignored.add_to_hass(hass)
    entry = make_entry(data={CONF_HOST: BEFORE})
    entry.add_to_hass(hass)
    await _lease(hass)
    assert entry.data[CONF_HOST] == HOST


# --- more than one module -----------------------------------------------------


@pytest.mark.parametrize(
    "answer", [{"registers": {"0600": le(OTHER_NUMBER)}}, {"status": {"FF00": 401}}]
)
async def test_a_second_module_is_offered(
    hass: HomeAssistant, judo: FakeJudo, old: FakeJudo, answer: dict[str, Any]
) -> None:
    """It is not the unit of the entry, which keeps its address.

    It is asked only once, and the two do not share a rate limit from then on.
    """
    for attr, values in answer.items():
        getattr(judo, attr).update(values)
    entry = make_entry(data={CONF_HOST: BEFORE})
    entry.add_to_hass(hass)
    first = async_get_api(hass, entry.data)
    assert (await _lease(hass))["type"] is FlowResultType.FORM
    assert judo.reads.count("FF00") == 1
    assert entry.data[CONF_HOST] == BEFORE
    second = async_get_api(hass, {**entry.data, CONF_HOST: HOST})
    assert second.throttle is not first.throttle


@pytest.mark.parametrize("disabled_by", [None, ConfigEntryDisabler.USER])
async def test_nobody_else_gets_the_password(
    hass: HomeAssistant,
    judo: FakeJudo,
    old: FakeJudo,
    disabled_by: ConfigEntryDisabler | None,
) -> None:
    """Any device can have such a name; the password opens the valve.

    It is not sent while the entry's own module answers, nor for a disabled entry.
    """
    if disabled_by is None:
        old.broken.clear()
    entry = make_entry(data={CONF_HOST: BEFORE}, disabled_by=disabled_by)
    entry.add_to_hass(hass)
    assert (await _lease(hass))["type"] is FlowResultType.FORM
    assert judo.urls == []


async def test_a_second_unit_gets_an_entry_of_its_own(
    hass: HomeAssistant, judo: FakeJudo, old: FakeJudo
) -> None:
    """The first one is neither asked nor changed."""
    first = make_entry(data={CONF_HOST: BEFORE}, unique_id=f"judo-{OTHER_NUMBER}")
    first.add_to_hass(hass)
    result = await _enter(hass)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == UNIQUE_ID
    assert old.reads == []
    assert first.data[CONF_HOST] == BEFORE


async def test_two_modules_that_swapped_their_addresses(
    hass: HomeAssistant, judo: FakeJudo, old: FakeJudo
) -> None:
    """A new router may do that."""
    _other(old)
    one = make_entry(data={CONF_HOST: BEFORE})
    one.add_to_hass(hass)
    two = make_entry(data={CONF_HOST: HOST}, unique_id=f"judo-{OTHER_NUMBER}")
    two.add_to_hass(hass)
    assert (await _lease(hass))["reason"] == "already_configured"
    assert one.data[CONF_HOST] == HOST
    result = await _lease(hass, BEFORE, "0200000000bb")
    assert result["reason"] == "already_configured"
    assert two.data[CONF_HOST] == BEFORE


async def test_an_entry_without_a_real_number_does_not_follow(
    hass: HomeAssistant, judo: FakeJudo, old: FakeJudo
) -> None:
    """Nobody could tell whether it is its unit."""
    entry = make_entry(data={CONF_HOST: BEFORE}, unique_id="judo-0")
    entry.add_to_hass(hass)
    assert (await _lease(hass))["type"] is FlowResultType.FORM
    assert judo.urls == old.urls == []
