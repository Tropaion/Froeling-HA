"""Config flow for the Fröling Heater integration.

Setup flow:
  1. async_step_user          -> menu: network / serial
  2. async_step_network       -> form: host, port, name
  3. async_step_discover_sensors -> progress spinner + background task
  4. async_step_sensors       -> form: select sensors
  5. async_step_access_mode   -> form: write mode checkbox
  6. async_step_discover_params -> progress spinner + background task (if write)
  7. async_step_parameters    -> form: select parameters
  8. entry created

IMPORTANT: Every async_show_progress(step_id=X) requires a method
async_step_X. Every async_show_progress_done(next_step_id=Y) requires
a method async_step_Y.

One connection per heater: while a config entry is loaded, its coordinator
owns the (only) connection to the bridge.  The options flow and reconfigure
borrow that connection instead of opening a second one, and adding an
already configured heater aborts before any discovery traffic.
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import AsyncIterator, Callable, Collection, Coroutine, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    # Home Assistant 2026.10+ validates with probatio and aliases
    # ``import voluptuous`` to it at runtime, so its flow APIs are typed with
    # probatio schemas.  Type-check against that; importing probatio at
    # runtime would break older Home Assistant versions that do not ship it.
    import probatio as vol
else:
    import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .const import (
    CONF_CONNECTION_TYPE,
    CONF_DEVICE_NAME,
    CONF_HOST,
    CONF_PARAMETER_TITLES,
    CONF_PORT,
    CONF_SCAN_INTERVAL,
    CONF_SELECTED_PARAMETERS,
    CONF_SELECTED_SENSORS,
    CONF_SENSOR_SPECS,
    CONF_SERIAL_DEVICE,
    CONF_WRITE_ENABLED,
    CONN_TYPE_NETWORK,
    CONN_TYPE_SERIAL,
    DEFAULT_DEVICE_NAME,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
)
from .coordinator import cached_parameter_titles, cached_specs, create_client
from .pyfroeling import FroelingClient, FroelingConnectionError, ValueSpec, WritableParameter

_LOGGER = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Discovery helpers
# ---------------------------------------------------------------------------

@dataclass
class DiscoveredSensor:
    spec: ValueSpec
    value: float | None
    readable: bool


async def _validate_and_discover(
    client: FroelingClient, specs: list[ValueSpec] | None = None
) -> list[DiscoveredSensor]:
    """Single-connection sensor discovery (proven v0.5.1 approach).

    Non-empty ``specs`` (e.g. cached in the config entry) skip the slow
    value-list walk; only the current values are read then.
    """
    if not specs:
        specs = await client.discover_sensors()
    discovered: list[DiscoveredSensor] = []
    failure_count = 0

    for spec in specs:
        try:
            sv = await client.get_value(spec.address, spec)
            discovered.append(DiscoveredSensor(spec=spec, value=sv.value, readable=True))
            failure_count = 0
        except Exception as exc:
            failure_count += 1
            discovered.append(DiscoveredSensor(spec=spec, value=None, readable=False))
            if failure_count >= 5:
                raise FroelingConnectionError(
                    f"Connection lost after reading {len(discovered)} of {len(specs)} sensors: {exc}"
                )
    return discovered


def _sensors_to_select_options(sensors: list[DiscoveredSensor]) -> tuple[list[SelectOptionDict], list[str]]:
    title_counts = Counter(s.spec.title for s in sensors)
    options: list[SelectOptionDict] = []
    preselected: list[str] = []

    for sensor in sensors:
        title = sensor.spec.title
        addr_hex = f"0x{sensor.spec.address:04X}"
        unit = sensor.spec.unit.strip() if sensor.spec.unit else ""

        if sensor.readable and sensor.value is not None:
            val_str = str(int(sensor.value)) if sensor.value == int(sensor.value) else f"{sensor.value:.1f}"
            label = f"{title} = {val_str} {unit}".rstrip() if unit else f"{title} = {val_str}"
        elif unit:
            label = f"{title} ({unit})"
        else:
            label = title

        if title_counts[title] > 1:
            label = f"{label}  [{addr_hex}]"

        options.append(SelectOptionDict(value=addr_hex, label=label))
        if sensor.readable and sensor.value is not None and sensor.value != 0.0:
            preselected.append(addr_hex)

    return options, preselected


def _format_number(value: float, digits: int) -> str:
    """Format ``value`` the way the controller shows it: with ``digits`` decimals.

    A value finer than that (22.5 with no decimals shown) keeps the decimals
    it needs instead of being rounded away.
    """
    if round(value, digits) == value:
        return f"{value:.{digits}f}"
    return f"{value:g}"


def _format_param_value(param: WritableParameter) -> str:
    """Format a parameter's current value with known labels where possible.

    Uses the address-based lookup from known_params.py.
    """
    from .known_params import get_option_labels

    int_val = int(param.value) if param.value == int(param.value) else None
    labels = get_option_labels(param.address)

    if labels and int_val is not None and int_val in labels:
        return labels[int_val]

    # No known label -- show the number with the controller's decimals
    return _format_number(param.value, param.digits)


def _duplicate_titles(titles: Collection[str]) -> set[str]:
    """Return the titles that occur more than once in ``titles``.

    A controller repeats its settings for every heating circuit, boiler and
    buffer under the same title (13 times "Maximale Vorlauftemperatur" on a
    P1 Pellet); those need their address to be told apart.
    """
    return {title for title, count in Counter(titles).items() if count > 1}


def _params_to_select_options(
    params: list[WritableParameter], duplicate_titles: Collection[str] | None = None
) -> list[SelectOptionDict]:
    """Convert writable parameters to select options with readable labels.

    A label reads ``title = value unit  (min: x, max: y)``; a title in
    ``duplicate_titles`` also gets its address (``[0x006E]``).  Pass the
    duplicates of the *whole* parameter set when ``params`` is only a part of
    it (basic or expert), so a title repeated across both parts is still
    marked.  By default they are taken from ``params`` itself.
    """
    if duplicate_titles is None:
        duplicate_titles = _duplicate_titles([p.title for p in params])

    options: list[SelectOptionDict] = []
    for param in params:
        addr_hex = f"0x{param.address:04X}"
        val_str = _format_param_value(param)
        min_str = _format_number(param.min_value, param.digits)
        max_str = _format_number(param.max_value, param.digits)
        unit = param.unit.strip() if param.unit else ""
        label = f"{param.title} = {val_str}"
        if unit:
            label += f" {unit}"
        label += f"  (min: {min_str}, max: {max_str})"
        if param.title in duplicate_titles:
            label += f"  [{addr_hex}]"
        options.append(SelectOptionDict(value=addr_hex, label=label))
    return options


def _is_expert_param(param: WritableParameter) -> bool:
    """Check if a parameter is an expert/internal setting.

    Uses address-based lookup from known_params.py. Parameters NOT in the
    known basic table are automatically categorized as expert and hidden
    by default.
    """
    from .known_params import is_basic_param
    return not is_basic_param(param.address)


def _unique_id(data: Mapping[str, Any]) -> str:
    """Return the config entry unique ID for the connection described by ``data``."""
    if data.get(CONF_CONNECTION_TYPE, CONN_TYPE_NETWORK) == CONN_TYPE_SERIAL:
        return f"serial:{data.get(CONF_SERIAL_DEVICE, '')}"
    return f"{data.get(CONF_HOST, '')}:{data.get(CONF_PORT, '')}"


# Seconds a bridge may need after one session closed before the heater
# answers on the next one (the EE10 in particular).
_BRIDGE_SETTLE: float = 1.0


@asynccontextmanager
async def _temporary_client(data: Mapping[str, Any]) -> AsyncIterator[FroelingClient]:
    """Open a connection for the ``async with`` block, verified with CHECK.

    The first CHECK on a fresh session can go unanswered while the bridge is
    still settling after a previous session, so one more attempt is made on
    a new connection after ``_BRIDGE_SETTLE``.

    Raises
    ------
    FroelingConnectionError
        If the bridge cannot be reached or the heater does not answer.
    """
    client = create_client(data)
    try:
        await client.connect()
        if not await client.check_connection():
            await asyncio.sleep(_BRIDGE_SETTLE)
            await client.ensure_connected()
            if not await client.check_connection():
                raise FroelingConnectionError("Heater did not respond to CHECK command")
        yield client
    finally:
        await client.disconnect()


@asynccontextmanager
async def _entry_client(entry: ConfigEntry) -> AsyncIterator[FroelingClient]:
    """Yield a client for ``entry``'s heater without opening a second connection.

    A second connection to the same bridge would either kick the
    coordinator's session (bridges allowing one client) or receive and steal
    its replies (bridges forwarding to all clients), and a serial port must
    not be read by two owners.  So:

      - entry loaded: borrow the coordinator's live client.  Its requests
        interleave with polls one exchange at a time, which is safe: every
        request/response pair, write sequence and paginated list walk holds
        the client's lock.
      - entry being set up, unloaded, or waiting to retry setup: its
        connection is in use or about to be opened by Home Assistant, so
        raise FroelingConnectionError instead.
      - otherwise nothing else is connected: open a temporary connection.
    """
    if entry.state is ConfigEntryState.LOADED:
        client: FroelingClient = entry.runtime_data.client
        await client.ensure_connected()
        yield client
    elif entry.state in (
        ConfigEntryState.SETUP_IN_PROGRESS,
        ConfigEntryState.SETUP_RETRY,
        ConfigEntryState.UNLOAD_IN_PROGRESS,
    ):
        raise FroelingConnectionError(
            "The integration is connecting to the heater; try again in a moment."
        )
    else:
        async with _temporary_client(entry.data) as client:
            yield client


# ---------------------------------------------------------------------------
# Config flow
# ---------------------------------------------------------------------------

class FroelingConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._device_name: str = DEFAULT_DEVICE_NAME
        self._conn_type: str = CONN_TYPE_NETWORK
        self._host: str = ""
        self._port: int = 0
        self._serial_device: str = ""
        self._discovered: list[DiscoveredSensor] = []
        self._write_enabled: bool = False
        self._writable_params: list[WritableParameter] = []
        self._selected_sensors: list[str] = []
        self._selected_basic_params: list[str] = []
        # Background tasks for progress steps
        self._task: asyncio.Task | None = None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> FroelingOptionsFlow:
        return FroelingOptionsFlow(config_entry)

    def _connection_data(self) -> dict[str, Any]:
        """Return the connection settings entered so far, as stored in entry data."""
        if self._conn_type == CONN_TYPE_SERIAL:
            return {CONF_CONNECTION_TYPE: CONN_TYPE_SERIAL, CONF_SERIAL_DEVICE: self._serial_device}
        return {CONF_CONNECTION_TYPE: CONN_TYPE_NETWORK, CONF_HOST: self._host, CONF_PORT: self._port}

    # ------------------------------------------------------------------
    # Step 1: Connection type menu
    # ------------------------------------------------------------------

    async def async_step_user(self, user_input=None) -> ConfigFlowResult:
        return self.async_show_menu(step_id="user", menu_options=["network", "serial"])

    # ------------------------------------------------------------------
    # Step 2a: Network form
    # ------------------------------------------------------------------

    async def async_step_network(self, user_input=None) -> ConfigFlowResult:
        if user_input is not None:
            self._conn_type = CONN_TYPE_NETWORK
            self._device_name = user_input[CONF_DEVICE_NAME]
            self._host = user_input[CONF_HOST]
            self._port = user_input[CONF_PORT]
            # Abort before discovery opens a second connection to a bridge
            # that a loaded entry is already using.
            await self.async_set_unique_id(_unique_id(self._connection_data()))
            self._abort_if_unique_id_configured()
            # Go to sensor discovery progress step
            return await self.async_step_discover_sensors()

        schema = vol.Schema({
            vol.Required(CONF_DEVICE_NAME, default=DEFAULT_DEVICE_NAME): str,
            vol.Required(CONF_HOST): str,
            vol.Required(CONF_PORT): int,
        })
        return self.async_show_form(step_id="network", data_schema=schema)

    # ------------------------------------------------------------------
    # Step 2b: Serial form
    # ------------------------------------------------------------------

    async def async_step_serial(self, user_input=None) -> ConfigFlowResult:
        if user_input is not None:
            self._conn_type = CONN_TYPE_SERIAL
            self._device_name = user_input[CONF_DEVICE_NAME]
            self._serial_device = user_input[CONF_SERIAL_DEVICE]
            # Abort before discovery opens a configured serial port twice.
            await self.async_set_unique_id(_unique_id(self._connection_data()))
            self._abort_if_unique_id_configured()
            return await self.async_step_discover_sensors()

        schema = vol.Schema({
            vol.Required(CONF_DEVICE_NAME, default=DEFAULT_DEVICE_NAME): str,
            vol.Required(CONF_SERIAL_DEVICE): str,
        })
        return self.async_show_form(step_id="serial", data_schema=schema)

    # ------------------------------------------------------------------
    # Step 3: Sensor discovery with progress spinner
    # Method name = async_step_discover_sensors -> step_id = "discover_sensors"
    # ------------------------------------------------------------------

    async def _do_sensor_discovery(self) -> None:
        """Background task for sensor discovery."""
        async with _temporary_client(self._connection_data()) as client:
            self._discovered = await _validate_and_discover(client)

    async def async_step_discover_sensors(self, user_input=None) -> ConfigFlowResult:
        """Show progress spinner while discovering sensors."""
        # Start background task on first call
        if self._task is None:
            self._task = self.hass.async_create_task(self._do_sensor_discovery())

        # If task is still running, show the progress spinner
        if not self._task.done():
            return self.async_show_progress(
                step_id="discover_sensors",
                progress_action="discover_sensors",
                progress_task=self._task,
            )

        # Task finished -- check result
        try:
            await self._task
        except Exception as exc:
            _LOGGER.error("Sensor discovery failed: %s", exc)
            self._task = None
            return self.async_show_progress_done(next_step_id="discover_sensors_failed")

        self._task = None

        if not self._discovered:
            return self.async_show_progress_done(next_step_id="discover_sensors_failed")

        return self.async_show_progress_done(next_step_id="sensors")

    async def async_step_discover_sensors_failed(self, user_input=None) -> ConfigFlowResult:
        """Discovery failed -- abort with message."""
        return self.async_abort(reason="discover_failed")

    # ------------------------------------------------------------------
    # Step 4: Sensor selection
    # ------------------------------------------------------------------

    async def async_step_sensors(self, user_input=None) -> ConfigFlowResult:
        if user_input is not None:
            self._selected_sensors = user_input.get(CONF_SELECTED_SENSORS, [])
            return await self.async_step_access_mode()

        readable = sum(1 for s in self._discovered if s.readable)
        options, preselected = _sensors_to_select_options(self._discovered)
        schema = vol.Schema({
            vol.Required(CONF_SELECTED_SENSORS, default=preselected): SelectSelector(
                SelectSelectorConfig(options=options, multiple=True, mode=SelectSelectorMode.LIST)
            ),
        })
        return self.async_show_form(
            step_id="sensors",
            data_schema=schema,
            description_placeholders={"count": str(readable)},
        )

    # ------------------------------------------------------------------
    # Step 5: Access mode (checkbox form)
    # ------------------------------------------------------------------

    async def async_step_access_mode(self, user_input=None) -> ConfigFlowResult:
        if user_input is not None:
            self._write_enabled = user_input.get(CONF_WRITE_ENABLED, False)
            if self._write_enabled:
                return await self.async_step_discover_params()
            return await self._create_config_entry()

        schema = vol.Schema({
            vol.Required(CONF_WRITE_ENABLED, default=False): bool,
        })
        return self.async_show_form(step_id="access_mode", data_schema=schema)

    # ------------------------------------------------------------------
    # Step 6: Parameter discovery with progress spinner
    # Method name = async_step_discover_params -> step_id = "discover_params"
    # ------------------------------------------------------------------

    async def _do_param_discovery(self) -> None:
        """Background task for parameter discovery."""
        async with _temporary_client(self._connection_data()) as client:
            menu_items = await client.discover_menu()
            self._writable_params = await client.get_writable_parameters(menu_items)

    async def async_step_discover_params(self, user_input=None) -> ConfigFlowResult:
        """Show progress spinner while discovering parameters."""
        if self._task is None:
            self._task = self.hass.async_create_task(self._do_param_discovery())

        if not self._task.done():
            return self.async_show_progress(
                step_id="discover_params",
                progress_action="discover_params",
                progress_task=self._task,
            )

        try:
            await self._task
        except Exception as exc:
            _LOGGER.error("Parameter discovery failed: %s", exc)
            self._task = None
            self._write_enabled = False
            return self.async_show_progress_done(next_step_id="discover_params_done")

        self._task = None

        if not self._writable_params:
            self._write_enabled = False

        return self.async_show_progress_done(next_step_id="discover_params_done")

    async def async_step_discover_params_done(self, user_input=None) -> ConfigFlowResult:
        """Route after parameter discovery completes."""
        if self._writable_params:
            return await self.async_step_parameters()
        return await self._create_config_entry()

    # ------------------------------------------------------------------
    # Step 7: Parameter selection
    # ------------------------------------------------------------------

    async def async_step_parameters(self, user_input=None) -> ConfigFlowResult:
        """Step 7a: Basic parameter selection."""
        if user_input is not None:
            self._selected_basic_params = user_input.get(CONF_SELECTED_PARAMETERS, [])
            # Go to expert choice menu
            return await self.async_step_expert_choice()

        basic_params = [p for p in self._writable_params if not _is_expert_param(p)]
        expert_count = sum(1 for p in self._writable_params if _is_expert_param(p))

        # Duplicates are counted over basic and expert parameters together.
        options = _params_to_select_options(
            basic_params, _duplicate_titles([p.title for p in self._writable_params])
        )
        schema = vol.Schema({
            vol.Required(CONF_SELECTED_PARAMETERS, default=[]): SelectSelector(
                SelectSelectorConfig(options=options, multiple=True, mode=SelectSelectorMode.LIST)
            ),
        })

        return self.async_show_form(
            step_id="parameters",
            data_schema=schema,
            description_placeholders={
                "count": str(len(basic_params)),
                "hidden": str(expert_count),
            },
        )

    # ------------------------------------------------------------------
    # Step 7b: Expert choice menu
    # ------------------------------------------------------------------

    async def async_step_expert_choice(self, user_input=None) -> ConfigFlowResult:
        """Ask user if they want to configure expert parameters."""
        return self.async_show_menu(
            step_id="expert_choice",
            menu_options=["finish_setup", "show_expert"],
        )

    async def async_step_finish_setup(self, user_input=None) -> ConfigFlowResult:
        """User chose to skip expert parameters -- create entry with basic only."""
        return await self._create_config_entry(
            selected_parameters=self._selected_basic_params
        )

    async def async_step_show_expert(self, user_input=None) -> ConfigFlowResult:
        """Step 7c: Expert parameter selection."""
        if user_input is not None:
            expert_selected = user_input.get("selected_expert_parameters", [])
            basic_selected = self._selected_basic_params
            all_selected = basic_selected + expert_selected
            return await self._create_config_entry(selected_parameters=all_selected)

        expert_params = [p for p in self._writable_params if _is_expert_param(p)]
        options = _params_to_select_options(
            expert_params, _duplicate_titles([p.title for p in self._writable_params])
        )

        # Hundreds of entries: a dropdown, which can be searched by typing.
        schema = vol.Schema({
            vol.Required("selected_expert_parameters", default=[]): SelectSelector(
                SelectSelectorConfig(options=options, multiple=True, mode=SelectSelectorMode.DROPDOWN)
            ),
        })
        return self.async_show_form(
            step_id="show_expert",
            data_schema=schema,
            description_placeholders={"count": str(len(expert_params))},
        )

    # ------------------------------------------------------------------
    # Entry creation
    # ------------------------------------------------------------------

    async def _create_config_entry(self, selected_parameters: list[str] | None = None) -> ConfigFlowResult:
        # The unique ID was set in the network/serial step; re-check it in case
        # the same heater was added by another flow in the meantime.
        self._abort_if_unique_id_configured()

        data: dict[str, Any] = {
            CONF_DEVICE_NAME: self._device_name,
            **self._connection_data(),
            CONF_SELECTED_SENSORS: self._selected_sensors,
            CONF_WRITE_ENABLED: self._write_enabled,
            CONF_SELECTED_PARAMETERS: selected_parameters or [],
        }

        # -----------------------------------------------------------------------
        # Bug 1 fix: store writable parameter titles so the coordinator can label
        # parameters by their real names (e.g. "Betriebsart") instead of showing
        # the generic "Parameter 0x02F5" fallback.  The title mapping survives
        # across HA restarts because it is embedded in the config entry data.
        # -----------------------------------------------------------------------
        param_titles: dict[str, str] = {}
        for param in self._writable_params:
            addr_hex = f"0x{param.address:04X}"
            param_titles[addr_hex] = param.title
        data[CONF_PARAMETER_TITLES] = param_titles

        # -----------------------------------------------------------------------
        # Bug 4 / Bug 5 fix: cache the discovered sensor specs in the config entry
        # so the coordinator can skip the slow GET_VALUE_LIST_FIRST/NEXT exchange
        # on every startup.  If the coordinator finds cached specs it uses them
        # directly; otherwise it falls back to live discovery (old entries without
        # this field will continue to work after a one-time upgrade).
        # -----------------------------------------------------------------------
        sensor_specs_data: list[dict] = []
        for sensor in self._discovered:
            # Only store readable (successfully polled) specs; unreadable sensors
            # should not be offered as entities because they produce no data.
            if sensor.readable:
                sensor_specs_data.append({
                    "address":   sensor.spec.address,
                    "factor":    sensor.spec.factor,
                    "unit":      sensor.spec.unit,
                    "title":     sensor.spec.title,
                    "menu_type": sensor.spec.menu_type,
                })
        data[CONF_SENSOR_SPECS] = sensor_specs_data

        return self.async_create_entry(title=self._device_name, data=data)

    # ------------------------------------------------------------------
    # Reconfigure
    # ------------------------------------------------------------------

    async def async_step_reconfigure(self, user_input=None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry = self._get_reconfigure_entry()
        conn_type = entry.data.get(CONF_CONNECTION_TYPE, CONN_TYPE_NETWORK)

        if user_input is not None:
            new_data = {**entry.data, **user_input}
            uid = _unique_id(new_data)
            # Unchanged settings: validate over the entry's live connection
            # rather than opening a second one to the same bridge.
            if uid == _unique_id(entry.data):
                client_cm = _entry_client(entry)
            else:
                # A heater another entry already owns: abort before connecting
                # to it (and before two entries end up sharing one heater).
                await self.async_set_unique_id(uid)
                self._abort_if_unique_id_configured()
                client_cm = _temporary_client(new_data)
            try:
                async with client_cm as client:
                    reachable = await client.check_connection()
            except Exception:
                reachable = False
            if not reachable:
                errors["base"] = "cannot_connect"
            else:
                return self.async_update_reload_and_abort(
                    entry, unique_id=uid, title=new_data.get(CONF_DEVICE_NAME, entry.title), data=new_data)

        if conn_type == CONN_TYPE_SERIAL:
            schema = vol.Schema({vol.Required(CONF_SERIAL_DEVICE, default=entry.data.get(CONF_SERIAL_DEVICE, "")): str})
        else:
            schema = vol.Schema({
                vol.Required(CONF_HOST, default=entry.data.get(CONF_HOST, "")): str,
                vol.Required(CONF_PORT, default=entry.data.get(CONF_PORT, 0)): int,
            })
        return self.async_show_form(step_id="reconfigure", data_schema=schema, errors=errors)


# ---------------------------------------------------------------------------
# Options flow
# ---------------------------------------------------------------------------

class FroelingOptionsFlow(OptionsFlow):
    """Options: polling interval, sensor selection and writable parameters.

    The flow opens with a menu and reads from the heater only what the chosen
    entry needs.  A controller has hundreds of writable parameters; reading
    them all (and every sensor) before showing one long form took the better
    part of a minute, during which polls and writes had to wait.

    Steps:
      - ``general``: the polling interval.  Reads nothing.
      - ``sensors``: the sensors that get entities, with their current values.
      - ``parameters``: the basic writable settings (see known_params.py), as
        a short tick list.  Only offered in write mode.
      - ``expert_parameters``: all other writable settings, as a dropdown
        that can be searched by typing.  Only offered in write mode.

    The three lists are read behind a progress spinner.  Nothing in this flow
    writes to the heater: it only changes which entities exist.
    """

    def __init__(self, config_entry: ConfigEntry) -> None:
        """Remember the entry; nothing is read before a menu entry is chosen."""
        self._config_entry = config_entry
        # The read running behind the progress spinner, if any.
        self._task: asyncio.Task[None] | None = None
        # What the last read found, for the form that follows it.
        self._sensor_options: list[SelectOptionDict] = []
        self._param_options: list[SelectOptionDict] = []

    # ------------------------------------------------------------------
    # Menu
    # ------------------------------------------------------------------

    async def async_step_init(self, user_input=None) -> ConfigFlowResult:
        """Show the menu; the parameter lists only exist in write mode."""
        menu_options = ["general", "sensors"]
        if self._config_entry.data.get(CONF_WRITE_ENABLED, False):
            menu_options += ["parameters", "expert_parameters"]
        return self.async_show_menu(step_id="init", menu_options=menu_options)

    # ------------------------------------------------------------------
    # Polling interval
    # ------------------------------------------------------------------

    async def async_step_general(self, user_input=None) -> ConfigFlowResult:
        """Change the polling interval."""
        if user_input is not None:
            return self.async_create_entry(title="", data={
                **self._config_entry.options,
                CONF_SCAN_INTERVAL: user_input.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
            })

        current_interval = self._config_entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        schema = vol.Schema({
            vol.Required(CONF_SCAN_INTERVAL, default=current_interval): vol.All(
                vol.Coerce(int), vol.Range(min=MIN_SCAN_INTERVAL, max=MAX_SCAN_INTERVAL)),
        })
        return self.async_show_form(step_id="general", data_schema=schema)

    # ------------------------------------------------------------------
    # Reading from the heater behind a progress spinner
    # ------------------------------------------------------------------

    async def _async_read_step(
        self, step_id: str, read: Callable[[], Coroutine[Any, Any, None]], next_step_id: str
    ) -> ConfigFlowResult:
        """Run ``read`` behind a spinner, then continue with ``next_step_id``.

        Home Assistant calls the step again when the task is done.  A failed
        read ends the flow with a message instead of showing an empty form.
        """
        if self._task is None:
            self._task = self.hass.async_create_task(read())

        if not self._task.done():
            return self.async_show_progress(
                step_id=step_id,
                progress_action=step_id,
                progress_task=self._task,
            )

        task, self._task = self._task, None
        try:
            await task
        except Exception as exc:  # noqa: BLE001 - any failure ends the flow the same way
            _LOGGER.warning("Options flow: could not read from the heater: %s", exc)
            return self.async_show_progress_done(next_step_id="read_failed")
        return self.async_show_progress_done(next_step_id=next_step_id)

    async def async_step_read_failed(self, user_input=None) -> ConfigFlowResult:
        """End the flow after a failed read."""
        return self.async_abort(reason="cannot_read")

    # ------------------------------------------------------------------
    # Sensors
    # ------------------------------------------------------------------

    async def _read_sensors(self) -> None:
        """Read every known sensor's current value for the selection list."""
        async with _entry_client(self._config_entry) as client:
            # Prefer what setup cached: walking the controller's value list
            # takes minutes on a P1 and, on a loaded entry, holds the shared
            # connection (polls and writes wait).  The coordinator only polls
            # cached specs anyway.
            discovered = await _validate_and_discover(
                client, cached_specs(self._config_entry.data)
            )
        self._sensor_options, _ = _sensors_to_select_options(discovered)

    async def async_step_sensors(self, user_input=None) -> ConfigFlowResult:
        """Read the sensors, then show their selection."""
        return await self._async_read_step("sensors", self._read_sensors, "select_sensors")

    async def async_step_select_sensors(self, user_input=None) -> ConfigFlowResult:
        """Choose the sensors that get entities."""
        if user_input is not None:
            self._save_selection(
                CONF_SELECTED_SENSORS, self._sensor_options, user_input[CONF_SELECTED_SENSORS]
            )
            return self.async_create_entry(title="", data=dict(self._config_entry.options))

        return self._selection_form(
            "select_sensors", CONF_SELECTED_SENSORS, self._sensor_options,
            SelectSelectorMode.DROPDOWN,
        )

    # ------------------------------------------------------------------
    # Writable parameters
    # ------------------------------------------------------------------

    async def _read_parameters(self, expert: bool) -> None:
        """Read the current values of the basic or the expert parameters."""
        async with _entry_client(self._config_entry) as client:
            # All writable parameters found during setup, by title.
            titles = cached_parameter_titles(self._config_entry.data)
            if titles:
                from .known_params import is_basic_param

                all_titles = list(titles.values())
                wanted = {
                    address: title for address, title in titles.items()
                    if is_basic_param(address) != expert
                }
                writable = await client.read_parameters(wanted) if wanted else []
            else:
                # An entry from before the title cache: walk the menu.
                found = await client.get_writable_parameters(await client.discover_menu())
                all_titles = [p.title for p in found]
                writable = [p for p in found if _is_expert_param(p) == expert]
        # A title repeated anywhere in the whole set gets its address.
        self._param_options = _params_to_select_options(writable, _duplicate_titles(all_titles))

    async def _read_basic_parameters(self) -> None:
        """Read the basic parameters (bound for use as a progress task)."""
        await self._read_parameters(expert=False)

    async def _read_expert_parameters(self) -> None:
        """Read the expert parameters (bound for use as a progress task)."""
        await self._read_parameters(expert=True)

    async def async_step_parameters(self, user_input=None) -> ConfigFlowResult:
        """Read the basic parameters, then show their selection."""
        return await self._async_read_step(
            "parameters", self._read_basic_parameters, "select_parameters"
        )

    async def async_step_expert_parameters(self, user_input=None) -> ConfigFlowResult:
        """Read the expert parameters, then show their selection."""
        return await self._async_read_step(
            "expert_parameters", self._read_expert_parameters, "select_expert_parameters"
        )

    async def async_step_select_parameters(self, user_input=None) -> ConfigFlowResult:
        """Choose the basic parameters that get entities (a short tick list)."""
        if user_input is not None:
            self._save_selection(
                CONF_SELECTED_PARAMETERS, self._param_options, user_input[CONF_SELECTED_PARAMETERS]
            )
            return self.async_create_entry(title="", data=dict(self._config_entry.options))

        return self._selection_form(
            "select_parameters", CONF_SELECTED_PARAMETERS, self._param_options,
            SelectSelectorMode.LIST,
        )

    async def async_step_select_expert_parameters(self, user_input=None) -> ConfigFlowResult:
        """Choose the expert parameters that get entities (searchable dropdown)."""
        if user_input is not None:
            self._save_selection(
                CONF_SELECTED_PARAMETERS, self._param_options, user_input[CONF_SELECTED_PARAMETERS]
            )
            return self.async_create_entry(title="", data=dict(self._config_entry.options))

        return self._selection_form(
            "select_expert_parameters", CONF_SELECTED_PARAMETERS, self._param_options,
            SelectSelectorMode.DROPDOWN,
        )

    # ------------------------------------------------------------------
    # Shared by the three selection forms
    # ------------------------------------------------------------------

    def _selection_form(
        self,
        step_id: str,
        key: str,
        options: list[SelectOptionDict],
        mode: SelectSelectorMode,
    ) -> ConfigFlowResult:
        """Show a multi-select of ``options`` with the entry's selection ticked."""
        offered = {option["value"] for option in options}
        # Only what this form offers can be preselected; the rest of the
        # selection is kept by _save_selection.
        current = [value for value in self._config_entry.data.get(key, []) if value in offered]
        schema = vol.Schema({
            vol.Required(key, default=current): SelectSelector(
                SelectSelectorConfig(options=options, multiple=True, mode=mode)
            ),
        })
        return self.async_show_form(
            step_id=step_id,
            data_schema=schema,
            description_placeholders={"count": str(len(options))},
        )

    def _save_selection(
        self, key: str, options: list[SelectOptionDict], selected: list[str]
    ) -> None:
        """Store ``selected`` under ``key``, keeping what the form did not offer.

        The basic and the expert form each show a part of the writable
        parameters, and a value that could not be read is in neither.  Those
        stay selected; only the offered ones are replaced.  The entry reloads
        itself when its data changes.
        """
        offered = {option["value"] for option in options}
        kept = [value for value in self._config_entry.data.get(key, []) if value not in offered]
        new_data = {**self._config_entry.data, key: kept + list(selected)}
        self.hass.config_entries.async_update_entry(self._config_entry, data=new_data)
