"""Home Assistant-level tests: config/options flows and the coordinator.

These run the real integration inside a real Home Assistant instance (via
pytest-homeassistant-custom-component) against :class:`FakeHeater` over
localhost TCP.  They are skipped when Home Assistant is not installed.

Run with ``python -m pytest tests/test_ha_integration.py`` (pytest.ini sets
the ``asyncio_mode = auto`` that pytest-homeassistant-custom-component needs).

What they pin down:
  - One connection per heater: while the entry is loaded, the options flow
    and reconfigure borrow the coordinator's live connection instead of
    opening a second one (which bridges allowing one client answer by
    kicking the live session, and bridges forwarding to all clients answer
    by crossing the two sessions' replies).
  - Adding an already configured heater aborts before any discovery traffic.
  - Discovery and polls never interleave on the wire.
  - The original bug end to end: a stray byte after a heater restart no
    longer leaves the integration unavailable until a reload.
"""

from __future__ import annotations

import asyncio
import functools

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.config_entries import SOURCE_USER, ConfigEntryState  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.data_entry_flow import FlowResultType  # noqa: E402
from homeassistant.helpers import entity_registry as er  # noqa: E402
from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

from custom_components.froeling.const import (  # noqa: E402
    CONF_CONNECTION_TYPE,
    CONF_DEVICE_NAME,
    CONF_HOST,
    CONF_PARAMETER_PATHS,
    CONF_PARAMETER_TITLES,
    CONF_PORT,
    CONF_SELECTED_PARAMETERS,
    CONF_SELECTED_SENSORS,
    CONF_SENSOR_SPECS,
    CONF_WRITE_ENABLED,
    CONN_TYPE_NETWORK,
    DOMAIN,
)
from custom_components.froeling.pyfroeling import FroelingClient  # noqa: E402
from custom_components.froeling.pyfroeling.const import Command  # noqa: E402

from .fake_heater import FakeHeater, expected_value  # noqa: E402

ADDRESSES = [0x0001, 0x0002, 0x0003]


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Let Home Assistant load custom_components/froeling from this repo."""
    yield


@pytest.fixture(autouse=True)
def fast_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give the integration's clients short protocol timeouts.

    The production defaults (5 s timeout, 0.25 s resync drain) would make
    every failure path in these tests wait seconds.  All clients are built by
    coordinator.create_client, so patching the name there covers setup and
    the config/options flows.
    """
    monkeypatch.setattr(
        "custom_components.froeling.coordinator.FroelingClient",
        functools.partial(FroelingClient, timeout=0.5, resync_quiet=0.05),
    )
    # No real wait before retrying a fresh session's unanswered CHECK.
    monkeypatch.setattr("custom_components.froeling.config_flow._BRIDGE_SETTLE", 0)


def _entry_for(
    heater: FakeHeater,
    write: bool = False,
    cached_specs: bool = True,
    selected: list[str] | None = None,
    paths: dict[str, str] | None = None,
    sensor_unit: str = "°C",
) -> MockConfigEntry:
    """A config entry for the fake heater, with cached sensor specs.

    With ``write=True`` it also enables write mode for all parameters in the
    fake's menu (by default a numeric setpoint and a 0-3 choice); ``selected``
    narrows the parameters that get entities to those addresses.  With
    ``cached_specs=False`` it looks like an entry from before the spec cache,
    so setup and the options flow have to walk the sensor list.  ``paths``
    are cached menu paths (none: an entry from before they were stored) and
    ``sensor_unit`` is the unit the cached specs carry.
    """
    params = {f"0x{a:04X}": title for a, title in heater.menu.items()} if write else {}
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"127.0.0.1:{heater.port}",
        title="Fröling",
        data={
            CONF_DEVICE_NAME: "Fröling",
            CONF_CONNECTION_TYPE: CONN_TYPE_NETWORK,
            CONF_HOST: "127.0.0.1",
            CONF_PORT: heater.port,
            CONF_SELECTED_SENSORS: [f"0x{a:04X}" for a in ADDRESSES],
            CONF_WRITE_ENABLED: write,
            CONF_SELECTED_PARAMETERS: list(params) if selected is None else selected,
            CONF_PARAMETER_TITLES: params,
            **({} if paths is None else {CONF_PARAMETER_PATHS: paths}),
            CONF_SENSOR_SPECS: [
                {"address": a, "factor": 1, "unit": sensor_unit,
                 "title": f"Sensor {a:02X}", "menu_type": 3}
                for a in ADDRESSES
            ] if cached_specs else [],
        },
    )


@pytest.fixture
async def setup_entry(hass: HomeAssistant, heater: FakeHeater):
    """Factory: create and set up a config entry, unloaded after the test.

    Call as ``await setup_entry(fake=None, prepare=None, **kwargs)``; ``fake``
    defaults to the ``heater`` fixture and ``kwargs`` go to :func:`_entry_for`.
    ``prepare(entry)`` runs after the entry was added and before it is set
    up, e.g. to put entities of an earlier run into the registry.  Entries
    are unloaded at teardown even if the test failed half-way.
    """
    entries: list[MockConfigEntry] = []

    async def _setup(
        fake: FakeHeater | None = None, prepare=None, **kwargs
    ) -> MockConfigEntry:
        entry = _entry_for(fake or heater, **kwargs)
        entry.add_to_hass(hass)
        entries.append(entry)
        if prepare is not None:
            prepare(entry)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        return entry

    yield _setup
    for entry in entries:
        if entry.state is ConfigEntryState.LOADED:
            await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.fixture
async def loaded_entry(setup_entry, heater: FakeHeater) -> MockConfigEntry:
    """The default config entry, set up (one live connection)."""
    entry = await setup_entry()
    assert heater.connections == 1
    return entry


def _schema_keys(result) -> set[str]:
    """Names of the fields in a flow result's form."""
    return {str(key) for key in result["data_schema"].schema}


def _selector(result, field: str):
    """The selector behind ``field`` in a flow result's form."""
    return next(sel for key, sel in result["data_schema"].schema.items() if str(key) == field)


def _labels(result, field: str) -> dict[str, str]:
    """Option value -> label of the multi-select ``field`` in a form."""
    return {o["value"]: o["label"] for o in _selector(result, field).config["options"]}


async def _open_options(hass: HomeAssistant, entry: MockConfigEntry, step: str):
    """Open the options menu, pick ``step`` and wait for what follows its spinner."""
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": step}
    )
    while result["type"] in (FlowResultType.SHOW_PROGRESS, FlowResultType.SHOW_PROGRESS_DONE):
        await hass.async_block_till_done()
        result = await hass.config_entries.options.async_configure(result["flow_id"])
    return result


def _add_heating_parameters(heater: FakeHeater) -> None:
    """Give the fake a real controller's mix of basic and expert parameters.

    0x004C (room setpoint) and 0x006E are basic settings, 0x007C is the same
    title for another heating circuit (an expert setting), and the fake's own
    0x0100 / 0x0101 are expert settings too.  Raw values and limits are the
    ones a real P1 Pellet reports: half degrees (factor 2), no decimals.
    """
    heater.menu.update({
        0x004C: "Gewünschte Raumtemperatur während des Heizbetriebs",
        0x006E: "Maximale Vorlauftemperatur",
        0x007C: "Maximale Vorlauftemperatur",
    })
    heater.params.update({0x004C: 44, 0x006E: 150, 0x007C: 150})
    heater.param_meta.update({
        0x004C: (0, 2, 10, 30),
        0x006E: (0, 2, 20, 110),
        0x007C: (0, 2, 20, 110),
    })


def _add_heating_menus(heater: FakeHeater) -> None:
    """Sort the heating parameters into the menus of two heating circuits."""
    heater.menu_groups = [(1, 10, "Heizen"), (10, 20, "Heizkreis 1"), (10, 30, "Heizkreis 2")]
    heater.menu_parent = {0x004C: 20, 0x006E: 20, 0x007C: 30}


def _registered(hass: HomeAssistant, entry: MockConfigEntry) -> set[str]:
    """Kind and address of the entry's registered entities, e.g. ``NR_0x004c``.

    That is the end of an entity's unique ID: VA is a sensor, NR a number, SR
    a select; UD and ERR are the fixed state and error entities.
    """
    return {
        e.unique_id.removeprefix(f"{entry.entry_id}_")
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    }


# The state and error entities every entry has, whatever is selected.
FIXED_ENTITIES = {
    "UD_0x0001", "UD_0x0002", "ERR_0x0000", "ERR_0x0001", "ERR_0x0002", "ERR_0x0003",
}
# The entities of the sensors an entry of _entry_for has selected.
SENSOR_ENTITIES = {f"VA_0x{a:04x}" for a in ADDRESSES}


def _assert_values_current(entry: MockConfigEntry, heater: FakeHeater) -> None:
    """The coordinator's data holds every sensor's value from the latest poll."""
    data = entry.runtime_data.data
    assert {a: sv.raw_value for a, sv in data.values.items()} == {
        a: expected_value(a, heater.poll_no) for a in ADDRESSES
    }


# ---------------------------------------------------------------------------
# The reported bug, end to end
# ---------------------------------------------------------------------------

async def test_stray_byte_after_heater_restart_recovers(
    hass: HomeAssistant, heater: FakeHeater, loaded_entry: MockConfigEntry
) -> None:
    """A stray 0x00 on the open stream no longer makes every later poll fail."""
    coordinator = loaded_entry.runtime_data
    _assert_values_current(loaded_entry, heater)

    await heater.inject(b"\x00")
    for _ in range(3):
        await coordinator.async_refresh()
        assert coordinator.last_update_success
        _assert_values_current(loaded_entry, heater)
    assert heater.connections == 1


# ---------------------------------------------------------------------------
# One connection per heater
# ---------------------------------------------------------------------------

async def test_options_flow_borrows_live_connection(
    hass: HomeAssistant, heater: FakeHeater, loaded_entry: MockConfigEntry
) -> None:
    """Options-flow discovery runs over the coordinator's connection."""
    result = await _open_options(hass, loaded_entry, "sensors")

    assert result["type"] is FlowResultType.FORM
    assert CONF_SELECTED_SENSORS in _schema_keys(result)   # discovery succeeded
    assert heater.connections == 1                     # ...without a 2nd session
    assert loaded_entry.runtime_data.client.is_connected


async def test_options_flow_uses_cached_specs_and_titles(
    hass: HomeAssistant, heater: FakeHeater, setup_entry
) -> None:
    """With cached specs and parameter titles, no list walk blocks the connection."""
    entry = await setup_entry(write=True)
    heater.requests.clear()

    sensors = await _open_options(hass, entry, "sensors")
    params = await _open_options(hass, entry, "expert_parameters")

    assert CONF_SELECTED_SENSORS in _schema_keys(sensors)
    assert CONF_SELECTED_PARAMETERS in _schema_keys(params)
    assert Command.GET_VALUE_LIST_FIRST not in heater.requests
    assert Command.GET_MENU_LIST_FIRST not in heater.requests


async def test_options_flow_discovery_is_not_interleaved_with_polls(
    hass: HomeAssistant, heater: FakeHeater, setup_entry
) -> None:
    """Without cached specs the list is walked; a poll waits until it is done."""
    entry = await setup_entry(cached_specs=False)
    heater.latency = 0.01
    heater.requests.clear()
    options_task = hass.async_create_task(_open_options(hass, entry, "sensors"))
    await heater.wait_for_request(Command.GET_VALUE_LIST_FIRST)
    poll_task = hass.async_create_task(entry.runtime_data.async_refresh())
    await options_task
    await poll_task

    first = heater.requests.index(Command.GET_VALUE_LIST_FIRST)
    state = heater.requests.index(Command.GET_STATE)
    last_list = max(i for i, c in enumerate(heater.requests)
                    if c == Command.GET_VALUE_LIST_NEXT)
    assert state > last_list > first
    assert entry.runtime_data.last_update_success


async def test_options_flow_without_loaded_entry_uses_own_connection(
    hass: HomeAssistant, heater: FakeHeater
) -> None:
    """With nothing connected, the options flow opens (and closes) its own session."""
    entry = _entry_for(heater)
    entry.add_to_hass(hass)

    result = await _open_options(hass, entry, "sensors")

    assert result["type"] is FlowResultType.FORM
    assert CONF_SELECTED_SENSORS in _schema_keys(result)
    assert heater.connections == 1


async def test_reconfigure_unchanged_settings_borrows_live_connection(
    hass: HomeAssistant, heater: FakeHeater, loaded_entry: MockConfigEntry
) -> None:
    """Validating unchanged settings does not open a second session."""
    result = await loaded_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "127.0.0.1", CONF_PORT: heater.port}
    )
    connections_during_validation = heater.connections
    await hass.async_block_till_done()                 # the reload reconnects

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert connections_during_validation == 1


async def test_reconfigure_rejects_device_that_fails_check(
    hass: HomeAssistant, heater: FakeHeater, loaded_entry: MockConfigEntry
) -> None:
    """A device that accepts TCP but does not echo CHECK is not accepted."""
    other = FakeHeater()
    other.reply_payload[Command.CHECK] = b"not a heater"
    await other.start()
    try:
        result = await loaded_entry.start_reconfigure_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: "127.0.0.1", CONF_PORT: other.port}
        )
    finally:
        await other.stop()

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}
    assert loaded_entry.data[CONF_PORT] == heater.port


async def test_adding_configured_heater_aborts_before_discovery(
    hass: HomeAssistant, heater: FakeHeater, loaded_entry: MockConfigEntry
) -> None:
    """Re-adding a configured heater aborts without touching its bridge."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "network"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_DEVICE_NAME: "Again", CONF_HOST: "127.0.0.1", CONF_PORT: heater.port},
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert heater.connections == 1


async def test_options_flow_reconnects_lost_session(
    hass: HomeAssistant, heater: FakeHeater, loaded_entry: MockConfigEntry
) -> None:
    """Borrowing the client after the bridge dropped the session reconnects it once."""
    await heater.close_fin()

    result = await _open_options(hass, loaded_entry, "sensors")

    assert CONF_SELECTED_SENSORS in _schema_keys(result)
    assert heater.connections == 2
    assert heater.open_sessions == 1


@pytest.mark.parametrize(
    "state", [ConfigEntryState.SETUP_IN_PROGRESS, ConfigEntryState.SETUP_RETRY]
)
async def test_options_flow_during_setup_does_not_connect(
    hass: HomeAssistant, heater: FakeHeater, state: ConfigEntryState
) -> None:
    """While setup owns (or is about to retry) the connection, do not open another.

    The list cannot be read then; the flow says so instead of showing an
    empty form.
    """
    entry = _entry_for(heater)
    entry.add_to_hass(hass)
    entry.mock_state(hass, state)

    result = await _open_options(hass, entry, "sensors")

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "cannot_read"
    assert heater.connections == 0


# ---------------------------------------------------------------------------
# The options menu and its lists
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("write", "expected"),
    [
        (False, ["general", "sensors"]),
        (True, ["general", "sensors", "parameters", "expert_parameters", "rescan_parameters"]),
    ],
)
async def test_options_menu_offers_parameters_only_in_write_mode(
    hass: HomeAssistant, heater: FakeHeater, setup_entry, write: bool, expected: list[str]
) -> None:
    """Options open with a menu; opening it reads nothing from the heater."""
    entry = await setup_entry(write=write)
    heater.requests.clear()

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] is FlowResultType.MENU
    assert list(result["menu_options"]) == expected
    assert heater.requests == []


async def test_options_general_changes_only_the_interval(
    hass: HomeAssistant, heater: FakeHeater, setup_entry
) -> None:
    """The interval form reads nothing and leaves the selections alone."""
    entry = await setup_entry(write=True)
    data_before = dict(entry.data)
    heater.requests.clear()

    result = await _open_options(hass, entry, "general")
    assert _schema_keys(result) == {"scan_interval"}
    assert heater.requests == []
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"scan_interval": 120}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {"scan_interval": 120}
    assert dict(entry.data) == data_before


async def test_options_split_basic_and_expert_parameters(
    hass: HomeAssistant, heater: FakeHeater, setup_entry
) -> None:
    """Basic settings are a short tick list, expert settings a searchable one.

    A title that occurs more than once carries its address in both lists,
    and each list reads only its own parameters from the heater.
    """
    _add_heating_parameters(heater)
    entry = await setup_entry(write=True, selected=[])

    heater.requests.clear()
    basic = await _open_options(hass, entry, "parameters")
    basic_reads = heater.requests.count(Command.GET_PARAMETER)
    heater.requests.clear()
    expert = await _open_options(hass, entry, "expert_parameters")
    expert_reads = heater.requests.count(Command.GET_PARAMETER)

    assert _labels(basic, CONF_SELECTED_PARAMETERS) == {
        "0x004C": "Gewünschte Raumtemperatur während des Heizbetriebs = 22 °C  (min: 10, max: 30)",
        "0x006E": "Maximale Vorlauftemperatur = 75 °C  (min: 20, max: 110)  [0x006E]",
    }
    assert _selector(basic, CONF_SELECTED_PARAMETERS).config["mode"] == "list"
    assert _labels(expert, CONF_SELECTED_PARAMETERS) == {
        "0x007C": "Maximale Vorlauftemperatur = 75 °C  (min: 20, max: 110)  [0x007C]",
        "0x0100": "Kesselsolltemperatur = 65.0 °C  (min: 0.0, max: 90.0)",
        "0x0101": "Betriebsart = 1 °C  (min: 0, max: 3)",
    }
    assert _selector(expert, CONF_SELECTED_PARAMETERS).config["mode"] == "dropdown"
    assert (basic_reads, expert_reads) == (2, 3)


async def test_options_saving_one_parameter_list_keeps_the_other(
    hass: HomeAssistant, heater: FakeHeater, setup_entry
) -> None:
    """Each list changes only its own part of the selection, and never the heater."""
    _add_heating_parameters(heater)
    entry = await setup_entry(write=True, selected=["0x006E", "0x0100"])
    heater.requests.clear()

    basic = await _open_options(hass, entry, "parameters")
    assert basic["data_schema"]({}) == {CONF_SELECTED_PARAMETERS: ["0x006E"]}
    await hass.config_entries.options.async_configure(
        basic["flow_id"], {CONF_SELECTED_PARAMETERS: ["0x004C"]}
    )
    await hass.async_block_till_done()
    assert entry.data[CONF_SELECTED_PARAMETERS] == ["0x0100", "0x004C"]

    expert = await _open_options(hass, entry, "expert_parameters")
    assert expert["data_schema"]({}) == {CONF_SELECTED_PARAMETERS: ["0x0100"]}
    await hass.config_entries.options.async_configure(
        expert["flow_id"], {CONF_SELECTED_PARAMETERS: []}
    )
    await hass.async_block_till_done()
    assert entry.data[CONF_SELECTED_PARAMETERS] == ["0x004C"]

    assert Command.SET_PARAMETER not in heater.requests
    # The entry reloaded with the new selection, and the entities of the
    # deselected parameters are gone instead of staying behind unavailable.
    (number,) = hass.states.async_all("number")
    assert number.attributes["friendly_name"].endswith(
        "Gewünschte Raumtemperatur während des Heizbetriebs"
    )
    assert _registered(hass, entry) - FIXED_ENTITIES == SENSOR_ENTITIES | {"NR_0x004c"}


async def test_options_sensors_are_searchable_and_saved(
    hass: HomeAssistant, heater: FakeHeater, setup_entry
) -> None:
    """The sensor list is a searchable multi-select; saving it keeps the rest."""
    entry = await setup_entry(write=True)

    result = await _open_options(hass, entry, "sensors")
    assert _selector(result, CONF_SELECTED_SENSORS).config["mode"] == "dropdown"
    assert set(_labels(result, CONF_SELECTED_SENSORS)) == {"0x0001", "0x0002", "0x0003"}
    await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SELECTED_SENSORS: ["0x0002"]}
    )
    await hass.async_block_till_done()

    assert entry.data[CONF_SELECTED_SENSORS] == ["0x0002"]
    assert entry.data[CONF_SELECTED_PARAMETERS] == ["0x0100", "0x0101"]
    # The two deselected sensors lost their entities; nothing else did.
    assert _registered(hass, entry) == FIXED_ENTITIES | {"VA_0x0002", "NR_0x0100", "SR_0x0101"}
    # One selected sensor plus the four fixed sensors that are enabled.
    assert len(hass.states.async_all("sensor")) == 1 + 4


def _register(hass: HomeAssistant, entry: MockConfigEntry, domain: str, kind: str) -> None:
    """Put an entity of an earlier run into the registry."""
    er.async_get(hass).async_get_or_create(
        domain, DOMAIN, f"{entry.entry_id}_{kind}", config_entry=entry
    )


async def test_entity_of_the_other_kind_is_removed(
    hass: HomeAssistant, heater: FakeHeater, setup_entry
) -> None:
    """A choice that turns out to be a number loses its old select entity.

    Up to 1.1.1 the room setpoint was decoded with limits 5-15 and became a
    select; with its real limits of 10-30 it is a number.
    """
    _add_heating_parameters(heater)
    entry = await setup_entry(
        write=True, selected=["0x004C"],
        prepare=lambda entry: _register(hass, entry, "select", "SR_0x004c"),
    )

    assert _registered(hass, entry) - FIXED_ENTITIES == SENSOR_ENTITIES | {"NR_0x004c"}


async def test_entity_of_selected_parameter_that_could_not_be_read_is_kept(
    hass: HomeAssistant, heater: FakeHeater, setup_entry
) -> None:
    """A parameter that is still selected keeps its entity through a bad read.

    Its entity cannot be created without a first value, but removing it from
    the registry would throw away its name, area and history link over a
    hiccup on the line.
    """
    heater.on_next(Command.GET_PARAMETER, address=0x0100, delay=1.0)   # > client timeout
    entry = await setup_entry(
        write=True,
        prepare=lambda entry: _register(hass, entry, "number", "NR_0x0100"),
    )

    assert 0x0100 not in entry.runtime_data.data.parameters
    assert {"NR_0x0100", "SR_0x0101"} <= _registered(hass, entry)


async def test_parameter_entities_are_removed_without_write_mode(
    hass: HomeAssistant, heater: FakeHeater, setup_entry
) -> None:
    """With write mode off no parameter gets an entity, so none stays behind."""
    entry = await setup_entry(
        write=False,
        prepare=lambda entry: _register(hass, entry, "number", "NR_0x0100"),
    )

    assert _registered(hass, entry) == FIXED_ENTITIES | SENSOR_ENTITIES


async def test_all_sensors_keep_their_entities_without_a_selection(
    hass: HomeAssistant, heater: FakeHeater, setup_entry
) -> None:
    """An entry without a sensor selection has an entity for every sensor."""
    entry = await setup_entry(
        prepare=lambda entry: hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_SELECTED_SENSORS: []}
        ),
    )

    assert _registered(hass, entry) == FIXED_ENTITIES | SENSOR_ENTITIES


async def test_parameter_units(hass: HomeAssistant, heater: FakeHeater, setup_entry) -> None:
    """Minutes are shown as "min" and the air setpoint as "m/s", not as "m"."""
    air = "Luftmenge welche im Vorbereiten bei der P4 Pellet 8/15 erreicht werden soll"
    heater.menu.update({0x0032: "Maximale Zünddauer", 0x02CF: air})
    # Raw values, limits and factors as a real P1 Pellet reports them:
    # minutes stored in seconds (factor 60) and a speed with two decimals.
    heater.params.update({0x0032: 600, 0x02CF: 150})
    heater.param_meta.update({0x0032: (0, 60, 0, 500), 0x02CF: (2, 100, 0, 500)})
    heater.param_unit.update({0x0032: b"m", 0x02CF: b"m"})
    await setup_entry(write=True, selected=["0x0032", "0x02CF"])

    numbers = {
        s.attributes["friendly_name"]: (float(s.state), s.attributes["unit_of_measurement"])
        for s in hass.states.async_all("number")
    }
    assert numbers == {"Maximale Zünddauer": (10.0, "min"), air: (1.5, "m/s")}


async def test_sensor_unit_cached_with_a_control_character_is_cleaned(
    hass: HomeAssistant, heater: FakeHeater, setup_entry
) -> None:
    """Units stored by an earlier version lose their leading non-text byte."""
    await setup_entry(sensor_unit="\x02A")

    units = {
        s.attributes.get("unit_of_measurement")
        for s in hass.states.async_all("sensor") if "Sensor 0" in s.name
    }
    assert units == {"A"}


async def test_options_rescan_stores_titles_and_menu_paths(
    hass: HomeAssistant, heater: FakeHeater, setup_entry
) -> None:
    """Reading the parameter list again adds the menu each parameter sits in.

    An entry set up before the paths were stored only knows the titles; the
    lists then tell repeated titles apart by their menu (the heating
    circuit) instead of by their address.  Nothing is written to the heater.
    """
    entry = await setup_entry(write=True, selected=["0x0100"])
    assert CONF_PARAMETER_PATHS not in entry.data
    _add_heating_parameters(heater)
    _add_heating_menus(heater)
    heater.requests.clear()

    result = await _open_options(hass, entry, "rescan_parameters")
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "rescan_done"
    assert result["description_placeholders"] == {"count": "5"}
    assert entry.data[CONF_PARAMETER_TITLES] == {
        f"0x{address:04X}": title for address, title in heater.menu.items()
    }
    assert entry.data[CONF_PARAMETER_PATHS] == {
        "0x004C": "Heizen › Heizkreis 1",
        "0x006E": "Heizen › Heizkreis 1",
        "0x007C": "Heizen › Heizkreis 2",
    }
    assert entry.data[CONF_SELECTED_PARAMETERS] == ["0x0100"]
    assert Command.SET_PARAMETER not in heater.requests

    basic = await _open_options(hass, entry, "parameters")
    expert = await _open_options(hass, entry, "expert_parameters")
    assert _labels(basic, CONF_SELECTED_PARAMETERS)["0x006E"] == (
        "Maximale Vorlauftemperatur = 75 °C  (min: 20, max: 110)  [Heizen › Heizkreis 1]"
    )
    assert _labels(expert, CONF_SELECTED_PARAMETERS)["0x007C"] == (
        "Maximale Vorlauftemperatur = 75 °C  (min: 20, max: 110)  [Heizen › Heizkreis 2]"
    )
    # A title that occurs only once needs no hint.
    assert _labels(basic, CONF_SELECTED_PARAMETERS)["0x004C"].endswith("(min: 10, max: 30)")


async def test_options_rescan_keeps_a_selected_parameter_it_could_not_read(
    hass: HomeAssistant, heater: FakeHeater, setup_entry
) -> None:
    """One unanswered read during the long rescan does not unname an entity.

    A parameter that is in use keeps its title and menu path; without them
    its entity would be called "Parameter 0x0100" and it could no longer be
    found in the lists to deselect it.
    """
    entry = await setup_entry(
        write=True, selected=["0x0100"], paths={"0x0100": "Kessel", "0x0101": "Anlage"}
    )
    heater.on_next(Command.GET_PARAMETER, address=0x0100, delay=1.0)   # > client timeout

    result = await _open_options(hass, entry, "rescan_parameters")
    await hass.async_block_till_done()

    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "rescan_done")
    assert entry.data[CONF_PARAMETER_TITLES] == {
        "0x0100": "Kesselsolltemperatur", "0x0101": "Betriebsart",
    }
    # The fake lists its parameters in no menu, so only the kept path is left.
    assert entry.data[CONF_PARAMETER_PATHS] == {"0x0100": "Kessel"}


async def test_options_rescan_finds_a_parameter_at_the_address_of_a_sensor(
    hass: HomeAssistant, heater: FakeHeater, setup_entry
) -> None:
    """The sensor's menu entry neither hides the parameter nor names its menu."""
    entry = await setup_entry(write=True, selected=[])
    heater.menu_groups = [(1, 10, "Zustand"), (1, 20, "Einstellungen")]
    heater.menu_extra = [(0x03, 10, 0, 0x0200, "Füllstand im Pelletsbehälter")]
    heater.menu[0x0200] = "Kesselsolltemperatur"
    heater.menu_parent = {0x0200: 20}

    await _open_options(hass, entry, "rescan_parameters")
    await hass.async_block_till_done()

    assert entry.data[CONF_PARAMETER_TITLES]["0x0200"] == "Kesselsolltemperatur"
    assert entry.data[CONF_PARAMETER_PATHS] == {"0x0200": "Einstellungen"}


async def test_options_rescan_that_finds_nothing_keeps_the_cache(
    hass: HomeAssistant, heater: FakeHeater, setup_entry
) -> None:
    """An empty menu list (a failed walk) does not wipe the known parameters."""
    entry = await setup_entry(write=True)
    titles = dict(entry.data[CONF_PARAMETER_TITLES])
    heater.menu.clear()

    result = await _open_options(hass, entry, "rescan_parameters")

    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "cannot_read")
    assert entry.data[CONF_PARAMETER_TITLES] == titles


async def test_options_same_title_in_the_same_menu_keeps_its_address(
    hass: HomeAssistant, heater: FakeHeater, setup_entry
) -> None:
    """Where the menu does not tell two parameters apart, the address does."""
    _add_heating_parameters(heater)
    entry = await setup_entry(write=True, selected=[], paths={
        "0x006E": "Heizen › Heizkreis 1",
        "0x007C": "Heizen › Heizkreis 1",
    })

    basic = await _open_options(hass, entry, "parameters")
    expert = await _open_options(hass, entry, "expert_parameters")

    assert _labels(basic, CONF_SELECTED_PARAMETERS)["0x006E"].endswith(
        "[Heizen › Heizkreis 1, 0x006E]"
    )
    assert _labels(expert, CONF_SELECTED_PARAMETERS)["0x007C"].endswith(
        "[Heizen › Heizkreis 1, 0x007C]"
    )


async def test_number_takes_limits_and_step_from_the_heater(
    hass: HomeAssistant, heater: FakeHeater, setup_entry
) -> None:
    """A setpoint in half degrees is a number with the controller's own limits.

    Its limits arrive in °C; dividing them by the factor (the old behaviour)
    made it a choice of 5-15 below its own value of 22.
    """
    _add_heating_parameters(heater)
    await setup_entry(write=True, selected=["0x004C"])

    (number,) = hass.states.async_all("number")
    assert hass.states.async_all("select") == []
    assert float(number.state) == 22.0
    assert (number.attributes["min"], number.attributes["max"], number.attributes["step"]) == (
        10.0, 30.0, 1.0,
    )

    await hass.services.async_call(
        "number", "set_value", {"entity_id": number.entity_id, "value": 21},
        blocking=True,
    )
    assert heater.params[0x004C] == 42


async def test_failed_setup_closes_its_connection(
    hass: HomeAssistant, heater: FakeHeater
) -> None:
    """A heater that does not answer during setup must not leave a session open."""
    heater.silent = True
    entry = _entry_for(heater)
    entry.add_to_hass(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await asyncio.sleep(0.05)                          # let the fake see the close

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert heater.connections == 1
    assert heater.open_sessions == 0


# ---------------------------------------------------------------------------
# Write mode
# ---------------------------------------------------------------------------

async def test_number_and_select_write_to_heater(
    hass: HomeAssistant, heater: FakeHeater, setup_entry
) -> None:
    """Number and select entities show the heater's values and write new ones."""
    await setup_entry(write=True)

    (number,) = hass.states.async_all("number")
    (select,) = hass.states.async_all("select")
    assert float(number.state) == 65.0
    assert select.state == "1"

    await hass.services.async_call(
        "number", "set_value", {"entity_id": number.entity_id, "value": 70.5},
        blocking=True,
    )
    await hass.services.async_call(
        "select", "select_option", {"entity_id": select.entity_id, "option": "3"},
        blocking=True,
    )

    assert heater.params == {0x0100: 705, 0x0101: 3}
    assert float(hass.states.get(number.entity_id).state) == 70.5
    assert hass.states.get(select.entity_id).state == "3"


async def test_reconfigure_to_other_configured_heater_aborts(
    hass: HomeAssistant, heater: FakeHeater, loaded_entry: MockConfigEntry, setup_entry
) -> None:
    """Pointing an entry at a heater another entry owns aborts without connecting."""
    other = FakeHeater()
    await other.start()
    try:
        await setup_entry(other)
        result = await loaded_entry.start_reconfigure_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: "127.0.0.1", CONF_PORT: other.port}
        )

        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "already_configured"
        assert other.connections == 1                  # only its own entry's
        assert loaded_entry.data[CONF_PORT] == heater.port
    finally:
        await other.stop()


async def _advance(hass: HomeAssistant, result):
    """Drive a config flow through its progress (spinner) steps."""
    while result["type"] in (FlowResultType.SHOW_PROGRESS, FlowResultType.SHOW_PROGRESS_DONE):
        await hass.async_block_till_done()
        result = await hass.config_entries.flow.async_configure(result["flow_id"])
    return result


async def test_user_flow_with_write_mode_retries_unanswered_check(
    hass: HomeAssistant, heater: FakeHeater
) -> None:
    """Full setup with write mode; parameter discovery survives one missed CHECK.

    The bridge may still be recovering from the sensor-discovery session when
    parameter discovery connects.  An unanswered CHECK must lead to a retry,
    not to write mode being switched off silently.
    """
    heater.menu_groups = [(1, 10, "Kessel"), (10, 11, "Temperaturen")]
    heater.menu_parent = {0x0100: 11}
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "network"}
    )
    result = await _advance(hass, await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_DEVICE_NAME: "Fröling", CONF_HOST: "127.0.0.1", CONF_PORT: heater.port},
    ))
    assert result["step_id"] == "sensors"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SELECTED_SENSORS: ["0x0001"]}
    )
    assert result["step_id"] == "access_mode"

    heater.on_next(Command.CHECK, delay=1.0)           # longer than the client timeout
    result = await _advance(hass, await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_WRITE_ENABLED: True}
    ))

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "parameters"
    # The fake's addresses are not in the known "basic" table, so they are
    # offered on the expert page.
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SELECTED_PARAMETERS: []}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "show_expert"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"selected_expert_parameters": ["0x0100"]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_WRITE_ENABLED] is True
    assert result["data"][CONF_SELECTED_PARAMETERS] == ["0x0100"]
    assert result["data"][CONF_PARAMETER_TITLES]["0x0100"] == "Kesselsolltemperatur"
    # The menu each parameter sits in is stored with it (0x0101 is in none).
    assert result["data"][CONF_PARAMETER_PATHS] == {"0x0100": "Kessel › Temperaturen"}

    entry = result["result"]
    await hass.async_block_till_done()
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
