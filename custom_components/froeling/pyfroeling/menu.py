"""Where a setting sits in the controller's menu.

The controller repeats its settings under the same title for every heating
circuit, boiler and buffer: a P1 Pellet lists "Maximale Vorlauftemperatur" 13
times.  On its display they are told apart by the menu they are in ("Heizen",
"Heizkreis 2", "Temperaturen").  The menu list (GET_MENU_LIST_FIRST / NEXT)
carries that structure in two IDs per entry, used here the way linux-p4d
shows its menu (specific.c, performMenuByParent):

  - a menu has an own ID, ``child``; the entries shown inside it are those
    whose ``parent`` is that ID;
  - a setting holds no entries, its ``child`` is 0.

Nothing here talks to the heater; it only reads a list already fetched.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable

from .models import MenuItem

# Text between two menu names of a path: "Heizen › Heizkreis 2".
MENU_PATH_SEPARATOR: str = " › "


def _menu_title(title: str) -> str:
    """Return a menu's title as shown: trimmed, without a trailing colon."""
    return title.strip().removesuffix(":").strip()


def menu_paths(
    items: Iterable[MenuItem], kinds: Collection[int] | None = None
) -> dict[int, str]:
    """Return the menu path of every setting in a menu list, by address.

    A path names the menus that lead to the setting, outermost first, joined
    with :data:`MENU_PATH_SEPARATOR` ("Heizen › Heizkreis 2 › Temperaturen").

    Parameters
    ----------
    items:
        The menu list as returned by ``FroelingClient.discover_menu``, in any
        order.
    kinds:
        The menu types whose entries get a path, e.g.
        ``WRITABLE_MENU_TYPES`` for the writable parameters.  Sensors and
        parameters are numbered independently, so an address only names one
        entry within such a group.  ``None`` takes every entry that is not a
        menu.

    Returns
    -------
    dict[int, str]
        Register address -> path, for the settings that sit in at least one
        named menu.  A setting whose menu is not in the list is left out
        rather than guessed, and one listed in several menus keeps the path
        of its first listing.
    """
    entries = list(items)

    # Own ID -> menu, for the entries that hold other entries.  The first
    # listing of an ID wins, as in linux-p4d.
    menus: dict[int, MenuItem] = {}
    for entry in entries:
        if entry.child != 0:
            menus.setdefault(entry.child, entry)

    paths: dict[int, str] = {}
    for entry in entries:
        if entry.child != 0 or entry.address in paths:
            # A menu itself, or a setting that already has its path.
            continue
        if kinds is not None and entry.menu_type not in kinds:
            continue

        # Walk up from the setting's menu to the top, collecting the names.
        names: list[str] = []
        seen: set[int] = set()
        menu = menus.get(entry.parent)
        while menu is not None and menu.child not in seen:
            # `seen` ends the walk if the IDs form a loop.
            seen.add(menu.child)
            name = _menu_title(menu.title)
            if name:
                names.append(name)
            menu = menus.get(menu.parent)

        if names:
            paths[entry.address] = MENU_PATH_SEPARATOR.join(reversed(names))

    return paths
