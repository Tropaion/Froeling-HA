"""Client tests for the writable parameters and the menu list they come from.

Run against the fake heater (fake_heater.py).  The cases are things a real
P1 Pellet does: its sensors and its parameters are numbered independently, so
address 0x0000 is both "Kesseltemperatur" (a sensor) and a parameter, and the
menu list contains both.
"""

from __future__ import annotations

import struct

import pytest

from custom_components.froeling.pyfroeling import FroelingClient, FroelingProtocolError
from custom_components.froeling.pyfroeling.const import Command, MenuStructType

from .fake_heater import FakeHeater

# Menu type codes as the controller reports them (linux-p4d service.h).
SENSOR = MenuStructType.MESSWERT   # a measured value
PAR = MenuStructType.PAR           # a numeric setting
PAR_SET = 0x32                     # mstParSet: another kind of setting


def _reply_for(address: int) -> bytes:
    """A GET_PARAMETER reply that describes the parameter at ``address``."""
    return (
        b"\x00" + struct.pack(">H", address) + b"\xB0" + struct.pack(">BH", 0, 1)
        + struct.pack(">hhhh", 1, 0, 3, 0) + b"\x00\x00\x00"
    )


async def test_parameter_reply_for_another_address_is_rejected(
    heater: FakeHeater, client: FroelingClient
) -> None:
    """A reply that names another parameter is not taken for the one asked.

    Its limits would decide whether the parameter is a number or a select,
    and its value would be shown and stepped from.  The next read works
    again: the client re-synchronises after the rejected reply.
    """
    heater.on_next(Command.GET_PARAMETER, address=0x0100, payload=_reply_for(0x0101))

    with pytest.raises(FroelingProtocolError):
        await client.get_parameter(0x0100)

    param = await client.get_parameter(0x0100)
    assert (param.address, param.value, param.max_value) == (0x0100, 65.0, 90.0)


async def test_write_is_not_confirmed_by_a_reply_for_another_address(
    heater: FakeHeater, client: FroelingClient
) -> None:
    """The value read back after a write has to be the written parameter's."""
    heater.on_next(Command.GET_PARAMETER, address=0x0100, payload=_reply_for(0x0101))

    with pytest.raises(FroelingProtocolError):
        await client.set_parameter(0x0100, 70.0, 10)

    # The write itself arrived; the next read shows it.
    assert (await client.get_parameter(0x0100)).value == 70.0


async def test_menu_keeps_a_parameter_at_the_address_of_a_sensor(
    heater: FakeHeater, client: FroelingClient
) -> None:
    """A sensor listed first does not hide the parameter with the same address."""
    heater.menu_extra = [(SENSOR, 0, 0, 0x0100, "Kesseltemperatur")]

    items = await client.discover_menu()
    params = await client.get_writable_parameters(items)

    assert [(i.menu_type, i.address, i.title) for i in items] == [
        (SENSOR, 0x0100, "Kesseltemperatur"),
        (PAR, 0x0100, "Kesselsolltemperatur"),
        (PAR, 0x0101, "Betriebsart"),
    ]
    assert [(p.address, p.title) for p in params] == [
        (0x0100, "Kesselsolltemperatur"),
        (0x0101, "Betriebsart"),
    ]


async def test_parameter_listed_in_two_menus_is_read_once(
    heater: FakeHeater, client: FroelingClient
) -> None:
    """The same parameter in a second menu, also as another kind, stays one."""
    heater.menu_extra = [
        (PAR, 0, 0, 0x0101, "Betriebsart"),
        (PAR_SET, 0, 0, 0x0100, "Kesselsolltemperatur"),
    ]

    params = await client.get_writable_parameters(await client.discover_menu())

    assert sorted(p.address for p in params) == [0x0100, 0x0101]
    assert heater.requests.count(Command.GET_PARAMETER) == 2


async def test_menu_longer_than_a_thousand_entries_is_read_to_its_end(
    heater: FakeHeater, client: FroelingClient
) -> None:
    """A real P1 Pellet lists more than 1000 menu entries.

    The walk used to stop at 1000 with a warning: the parameters behind
    that point were missing, and so were the menus that name the heating
    circuits listed there.
    """
    heater.menu = {0x1000 + i: f"Parameter {i}" for i in range(1500)}

    items = await client.discover_menu()

    assert len(items) == 1500
    assert items[-1].title == "Parameter 1499"
