"""Names for PV string devices supplied by another integration.

The ``sigen.set_pv_string_names`` action stores names per config entry and uses
them in the PV string device's default ``name`` as "<inverter> PV <name>", so
each string stays tied to its inverter. A leading "PV" in the name is left out
of the device name. The name as supplied is also the ``pv_string_name``
attribute of the string's entities, for cards and other integrations. A name the user gives the device
(``name_by_user``) always wins. Entity IDs keep the "<inverter> PV<n>"
form: an entity that is not registered yet is added while its device carries
the default name, and the stored name is applied right after.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
import logging
import re
from typing import Any

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

ATTR_CONFIG_ENTRY_ID = "config_entry_id"
ATTR_NAMES = "names"
ATTR_PREVIOUS_NAMES = "previous_names"
RUNTIME_KEY = "pv_string_names"
STORAGE_VERSION = 1
# State attribute that carries the supplied name on a PV string's entities.
ATTR_PV_STRING_NAME = "pv_string_name"

# A leading "PV" word in a supplied name, e.g. "PV North", "PV-2" or "pv1".
# "PVC roof" keeps its letters.
_LEADING_PV = re.compile(r"^pv(?:[\s\-_:]+|(?=\d))", re.IGNORECASE)

# {inverter serial: {string number: name}}
PVNames = dict[str, dict[int, str]]


class InvalidPVStringNames(ValueError):
    """A names field does not have the {serial: {string: name}} shape."""


def storage_key(entry_id: str) -> str:
    """Return the storage key that holds one config entry's names."""
    return f"{DOMAIN}.{RUNTIME_KEY}.{entry_id}"


def default_pv_string_name(device_name: str, pv_idx: int) -> str:
    """Return the built-in PV string device name used for names and IDs."""
    return f"{device_name} PV{pv_idx}"


def _without_leading_pv(supplied: str) -> str:
    """Drop a leading "PV" word so the device name doesn't say "PV PV"."""
    stripped = _LEADING_PV.sub("", supplied, count=1).strip()
    return stripped or supplied


def pv_string_device_name(device_name: str, pv_idx: int, supplied: str | None) -> str:
    """Return the default device name: "<inverter> PV <supplied>" or "<inverter> PV<n>"."""
    if supplied:
        return f"{device_name} PV {_without_leading_pv(supplied)}"
    return default_pv_string_name(device_name, pv_idx)


def pv_string_identifier(entry_id: str, inverter_device_id: str, pv_idx: int) -> tuple[str, str]:
    """Return the device registry identifier of one PV string device."""
    return (DOMAIN, f"{entry_id}_{inverter_device_id}_pv{pv_idx}")


def _string_number(value: Any) -> int | None:
    """Return a PV string number given as an integer or a digit string."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and value.strip().isdigit():
        number = int(value.strip())
    else:
        return None
    return number if number >= 1 else None


def normalize_names(value: Any, field: str = ATTR_NAMES) -> PVNames:
    """Return {trimmed serial: {string number: name}} without blank names.

    An empty or null map for an inverter stays in the result as an empty map,
    which means "use the default name for every string".
    """
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise InvalidPVStringNames(field)
    result: PVNames = {}
    for raw_serial, strings in value.items():
        serial = str(raw_serial).strip() if raw_serial is not None else ""
        if not serial:
            _LOGGER.debug("Ignoring a blank inverter serial in %s", field)
            continue
        if strings is None:
            strings = {}
        if not isinstance(strings, Mapping):
            raise InvalidPVStringNames(field)
        names = result.setdefault(serial, {})
        for raw_idx, raw_name in strings.items():
            pv_idx = _string_number(raw_idx)
            if pv_idx is None:
                _LOGGER.debug("Ignoring PV string %r of inverter %s in %s", raw_idx, serial, field)
                continue
            name = raw_name.strip() if isinstance(raw_name, str) else ""
            if name:
                names[pv_idx] = name
            else:
                names.pop(pv_idx, None)
    return result


def known_inverters(
    coordinator_data: Mapping[str, Any] | None,
    inverter_names: Iterable[str],
) -> dict[str, tuple[str, int]]:
    """Return {serial: (inverter device name, PV string count)} for this entry."""
    inverters = (coordinator_data or {}).get("inverters", {}) or {}
    result: dict[str, tuple[str, int]] = {}
    for device_name in inverter_names:
        data = inverters.get(device_name) or {}
        serial = data.get("inverter_serial_number")
        count = data.get("inverter_pv_string_count")
        if not isinstance(serial, str) or not serial.strip():
            continue
        if isinstance(count, bool) or not isinstance(count, (int, float)) or count < 1:
            count = 0
        result[serial.strip()] = (device_name, int(count))
    return result


def keep_known(names: PVNames, inverters: Mapping[str, tuple[str, int]], field: str) -> PVNames:
    """Drop unknown serials and string numbers, with a debug log for each."""
    result: PVNames = {}
    for serial, strings in names.items():
        if serial not in inverters:
            _LOGGER.debug("Ignoring unknown inverter serial %s in %s", serial, field)
            continue
        count = inverters[serial][1]
        kept = {}
        for pv_idx, name in strings.items():
            # An unread string count says nothing about this string. Keep it,
            # so a failed read never clears stored names.
            if count and pv_idx > count:
                _LOGGER.debug("Ignoring unknown PV string %s of inverter %s in %s",
                              pv_idx, serial, field)
                continue
            kept[pv_idx] = name
        result[serial] = kept
    return result


def merge_names(current: PVNames, update: PVNames) -> PVNames:
    """Replace the whole set of names of each inverter in update."""
    merged = {serial: dict(strings) for serial, strings in current.items()}
    for serial, strings in update.items():
        if strings:
            merged[serial] = dict(strings)
        else:
            merged.pop(serial, None)
    return merged


def _from_storage(data: Any) -> PVNames:
    if not isinstance(data, Mapping):
        return {}
    try:
        names = normalize_names(data.get("names"), "storage")
    except InvalidPVStringNames:
        _LOGGER.warning("Ignoring stored PV string names with an unexpected format")
        return {}
    return {serial: strings for serial, strings in names.items() if strings}


def _to_storage(names: PVNames) -> dict[str, Any]:
    return {"names": {serial: {str(idx): name for idx, name in sorted(strings.items())}
                      for serial, strings in sorted(names.items())}}


class PVStringNames:
    """Names for one config entry's PV string devices, kept in storage."""

    def __init__(self, store: Any = None, names: PVNames | None = None) -> None:
        self._store = store
        self.names: PVNames = names or {}

    @classmethod
    async def async_load(cls, hass: Any, entry_id: str) -> PVStringNames:
        """Load the stored names of a config entry."""
        from homeassistant.helpers.storage import Store

        store = Store(hass, STORAGE_VERSION, storage_key(entry_id))
        return cls(store, _from_storage(await store.async_load()))

    def name_for(self, serial: Any, pv_idx: int) -> str | None:
        """Return the stored name of a string, or None for the default name."""
        if not isinstance(serial, str):
            return None
        return self.names.get(serial.strip(), {}).get(pv_idx)

    def name_for_inverter(
        self, coordinator_data: Mapping[str, Any] | None, device_name: str, pv_idx: int,
    ) -> str | None:
        """Return the stored name of a string of the named inverter."""
        inverter = ((coordinator_data or {}).get("inverters", {}) or {}).get(device_name) or {}
        return self.name_for(inverter.get("inverter_serial_number"), pv_idx)

    async def async_replace(self, names: PVNames) -> bool:
        """Keep names and save them, writing storage only when they changed."""
        names = {serial: dict(strings) for serial, strings in names.items() if strings}
        if names == self.names:
            return False
        self.names = names
        if self._store is not None:
            await self._store.async_save(_to_storage(names))
        return True


def apply_to_devices(
    device_registry: Any,
    entry_id: str,
    inverters: Mapping[str, tuple[str, int]],
    names: PVNames,
    device_id_fn: Callable[[str], str],
    *,
    serials: Iterable[str] | None = None,
    previous: PVNames | None = None,
) -> int:
    """Set the default name of PV string devices and hand over user names.

    Only inverters in serials get a new default name (all when None). Where
    previous holds a string's earlier name and the device's name_by_user still
    equals it, name_by_user is cleared. The registry is written only for an
    actual change. Returns the number of updated devices.
    """
    previous = previous or {}
    named = set(inverters) if serials is None else set(serials)
    updated = 0
    for serial, (device_name, count) in inverters.items():
        if serial not in named and serial not in previous:
            continue
        inverter_device_id = device_id_fn(device_name)
        for pv_idx in range(1, count + 1):
            # Identifiers are unique per config entry only (HA 2026.10+).
            device = device_registry.async_get_device_by_identifier(
                pv_string_identifier(entry_id, inverter_device_id, pv_idx), entry_id
            )
            if device is None:
                continue
            changes: dict[str, Any] = {}
            if serial in named:
                wanted = pv_string_device_name(
                    device_name, pv_idx, names.get(serial, {}).get(pv_idx)
                )
                if device.name != wanted:
                    changes["name"] = wanted
            earlier = previous.get(serial, {}).get(pv_idx)
            user_name = device.name_by_user
            if earlier and isinstance(user_name, str) and user_name.strip() == earlier:
                changes["name_by_user"] = None
            if changes:
                device_registry.async_update_device(device.id, **changes)
                updated += 1
    return updated


def apply_to_device(device_registry: Any, device_id: str | None, wanted: str) -> bool:
    """Give one device the wanted default name if it has another."""
    if device_id is None:
        return False
    device = device_registry.async_get(device_id)
    if device is None or device.name == wanted:
        return False
    device_registry.async_update_device(device.id, name=wanted)
    return True


async def async_remove_store(hass: Any, entry_id: str) -> None:
    """Delete a removed config entry's stored names."""
    from homeassistant.helpers.storage import Store

    await Store(hass, STORAGE_VERSION, storage_key(entry_id)).async_remove()


async def async_set_pv_string_names(hass: Any, data: Mapping[str, Any]) -> None:
    """Handle sigen.set_pv_string_names."""
    from homeassistant.config_entries import ConfigEntryState
    from homeassistant.exceptions import ServiceValidationError
    from homeassistant.helpers import device_registry as dr

    from .common import generate_device_id

    await async_apply_pv_string_names(
        hass, data, dr.async_get(hass), generate_device_id,
        ConfigEntryState.LOADED, ServiceValidationError,
    )


async def async_apply_pv_string_names(
    hass: Any,
    data: Mapping[str, Any],
    device_registry: Any,
    device_id_fn: Callable[[str], str],
    loaded_state: Any,
    error_cls: type[Exception],
) -> None:
    """Validate the call, store the names and apply them to the devices."""
    entry_id = data[ATTR_CONFIG_ENTRY_ID]
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.domain != DOMAIN:
        raise error_cls(
            translation_domain=DOMAIN,
            translation_key="config_entry_not_found",
            translation_placeholders={"config_entry_id": str(entry_id)},
        )
    runtime = hass.data.get(DOMAIN, {}).get(entry_id) or {}
    store = runtime.get(RUNTIME_KEY)
    coordinator = runtime.get("coordinator")
    if entry.state is not loaded_state or store is None or coordinator is None:
        raise error_cls(
            translation_domain=DOMAIN,
            translation_key="config_entry_not_loaded",
            translation_placeholders={"config_entry_id": str(entry_id)},
        )
    try:
        names = normalize_names(data[ATTR_NAMES], ATTR_NAMES)
        previous = normalize_names(data.get(ATTR_PREVIOUS_NAMES), ATTR_PREVIOUS_NAMES)
    except InvalidPVStringNames as err:
        raise error_cls(
            translation_domain=DOMAIN,
            translation_key="invalid_pv_string_names",
            translation_placeholders={"field": str(err)},
        ) from err

    inverters = known_inverters(coordinator.data, coordinator.hub.inverter_connections)
    names = keep_known(names, inverters, ATTR_NAMES)
    previous = keep_known(previous, inverters, ATTR_PREVIOUS_NAMES)
    if await store.async_replace(merge_names(store.names, names)):
        _LOGGER.debug("Stored PV string names for %d inverter(s)", len(names))
    apply_to_devices(
        device_registry, entry_id, inverters, store.names, device_id_fn,
        serials=names, previous=previous,
    )
