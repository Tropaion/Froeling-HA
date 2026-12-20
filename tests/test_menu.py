"""Tests for pyfroeling.menu: where a menu entry sits in the controller's menu.

The controller repeats its settings for every heating circuit, boiler and
buffer under the same title.  The menu list links its entries with two IDs
(linux-p4d, specific.c performMenuByParent): the entries shown inside a menu
are those whose ``parent`` is that menu's ``child`` ID, and a setting itself
has ``child`` 0.
"""

from __future__ import annotations

from custom_components.froeling.pyfroeling.const import MenuStructType
from custom_components.froeling.pyfroeling.menu import menu_paths
from custom_components.froeling.pyfroeling.models import MenuItem

# Menu type codes as the controller reports them (linux-p4d service.h).
MENU = 0x2A   # mstMenuChoice: a menu that holds other entries
PAR = MenuStructType.PAR   # a numeric setting


def _menu(parent: int, child: int, title: str) -> MenuItem:
    """A menu that holds other entries (it has no register address)."""
    return MenuItem(menu_type=MENU, parent=parent, child=child, address=0, title=title)


def _setting(parent: int, address: int, title: str) -> MenuItem:
    """A setting inside the menu with ID ``parent``."""
    return MenuItem(menu_type=PAR, parent=parent, child=0, address=address, title=title)


# Two heating circuits with the same setting, as on a real controller.
HEATING = [
    _menu(1, 10, "Heizen"),
    _menu(10, 20, "Heizkreis 1"),
    _menu(20, 21, "Temperaturen"),
    _setting(21, 0x006E, "Maximale Vorlauftemperatur"),
    _menu(10, 30, "Heizkreis 2"),
    _menu(30, 31, "Temperaturen"),
    _setting(31, 0x007C, "Maximale Vorlauftemperatur"),
]


def test_path_names_the_menus_from_the_top() -> None:
    """A setting's path lists the menus that lead to it, outermost first."""
    assert menu_paths(HEATING) == {
        0x006E: "Heizen › Heizkreis 1 › Temperaturen",
        0x007C: "Heizen › Heizkreis 2 › Temperaturen",
    }


def test_order_of_the_list_does_not_matter() -> None:
    """A setting may be listed before the menus it sits in."""
    assert menu_paths(list(reversed(HEATING))) == menu_paths(HEATING)


def test_setting_at_address_zero_has_a_path() -> None:
    """Address 0 is a real setting; menus are told apart by their child ID."""
    items = [_menu(1, 10, "Kessel"), _setting(10, 0x0000, "Abstellen wenn ...")]
    assert menu_paths(items) == {0x0000: "Kessel"}


def test_setting_without_a_known_menu_has_no_path() -> None:
    """No menu with that ID: the setting is left out instead of guessed."""
    assert menu_paths([_setting(99, 0x0100, "Kesselsolltemperatur")]) == {}


def test_trailing_colon_and_blank_titles_are_left_out() -> None:
    """Menu titles are tidied the way linux-p4d shows them."""
    items = [
        _menu(1, 10, "Heizen:"),
        _menu(10, 20, "  "),
        _setting(20, 0x0100, "Kesselsolltemperatur"),
    ]
    assert menu_paths(items) == {0x0100: "Heizen"}


def test_first_place_of_a_setting_wins() -> None:
    """A setting listed in two menus keeps the path of its first listing."""
    items = [
        _menu(1, 10, "Kessel"),
        _menu(1, 20, "Anlage"),
        _setting(10, 0x0100, "Kesselsolltemperatur"),
        _setting(20, 0x0100, "Kesselsolltemperatur"),
    ]
    assert menu_paths(items) == {0x0100: "Kessel"}


def test_only_entries_of_the_given_kinds_get_a_path() -> None:
    """Sensors and settings are numbered independently; asked for settings,
    a sensor with the same address neither gets a path nor lends its own."""
    sensor = MenuItem(menu_type=MenuStructType.MESSWERT, parent=10, child=0, address=0x0071, title="Füllstand")
    items = [
        _menu(1, 10, "Zustand"),
        _menu(1, 20, "Einstellungen"),
        sensor,
        _setting(20, 0x0071, "Maximale Vorlauftemperatur"),
    ]
    assert menu_paths(items, kinds={PAR}) == {0x0071: "Einstellungen"}
    # Without a restriction the first listing of the address wins.
    assert menu_paths(items) == {0x0071: "Zustand"}


def test_menus_that_contain_each_other_do_not_hang() -> None:
    """A loop in the IDs ends the path instead of running forever."""
    items = [
        _menu(20, 10, "A"),
        _menu(10, 20, "B"),
        _setting(20, 0x0100, "Kesselsolltemperatur"),
    ]
    assert menu_paths(items) == {0x0100: "A › B"}
