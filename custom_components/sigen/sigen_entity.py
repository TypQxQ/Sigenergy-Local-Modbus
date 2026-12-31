"""Base entity for Sigenergy ESS integration."""
from __future__ import annotations

import logging
from typing import Any, Optional

from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_registry import (
    RegistryEntryHider,
    async_get as async_get_entity_registry,
)
from homeassistant.helpers.update_coordinator import CoordinatorEntity  # pylint: disable=syntax-error

from .const import (
    DOMAIN,
    DEVICE_TYPE_PLANT,
    DEVICE_TYPE_INVERTER,
    DEVICE_TYPE_AC_CHARGER,
    DEVICE_TYPE_DC_CHARGER,
)
from .coordinator import SigenergyDataUpdateCoordinator
from .device_registry_compat import parent_device_info
from .entity_language import translated_entity_name
from .common import (
    ac_charger_control_values,
    generate_device_id,
    generate_unique_entity_id,
    get_entity_register_support,
)
from .pv_string_names import (
    ATTR_PV_STRING_NAME,
    apply_to_device,
    pv_string_device_name,
)

_LOGGER = logging.getLogger(__name__)


def _generate_device_info(
    device_type: str,
    device_name: str,
    coordinator: SigenergyDataUpdateCoordinator,
) -> DeviceInfo:
    """Generate device information for a Sigenergy entity."""
    config_entry_id = coordinator.hub.config_entry.entry_id
    plant_device_identifier = (DOMAIN, f"{config_entry_id}_plant")

    if device_type == DEVICE_TYPE_PLANT:
        return DeviceInfo(
            identifiers={plant_device_identifier},
            name=device_name,
            manufacturer="Sigenergy",
            model="Energy Storage System",
        )

    device_info_data = {
        "identifiers": {(DOMAIN, f"{config_entry_id}_{generate_device_id(device_name)}")},
        "name": device_name,
        "manufacturer": "Sigenergy",
        **parent_device_info(
            coordinator.hass,
            config_entry_id,
            plant_device_identifier,
        ),
    }

    if device_type == DEVICE_TYPE_INVERTER:
        inverter_data = (coordinator.data or {}).get("inverters", {}).get(device_name, {})
        device_info_data.update(
            {
                "model": inverter_data.get("inverter_model_type", "Sigen Inverter"),
                "serial_number": inverter_data.get("inverter_serial_number"),
                "sw_version": inverter_data.get("inverter_machine_firmware_version"),
            }
        )
    elif device_type == DEVICE_TYPE_AC_CHARGER:
        device_info_data["model"] = "AC Charger"
    elif device_type == DEVICE_TYPE_DC_CHARGER:
        device_info_data["model"] = "DC Charger"
    else:
        _LOGGER.warning("Unknown device type '%s' for device '%s'", device_type, device_name)
        device_info_data["model"] = "Unknown Device"

    return DeviceInfo(**device_info_data)


class SigenergyEntity(CoordinatorEntity):
    """Base representation of a Sigenergy entity."""

    _attr_has_entity_name = True  # Use default HA entity naming
    # The supplied PV string name is for cards and other integrations to read
    # live; history doesn't need a copy of it.
    _unrecorded_attributes = frozenset({ATTR_PV_STRING_NAME})

    def __init__(
        self,
        coordinator: SigenergyDataUpdateCoordinator,
        description: Any,  # Use Any for broader compatibility initially
        name: str,
        device_type: str,
        device_id: Optional[str] = None,  # Changed from int to str for consistency
        device_name: str = "",
        device_info: Optional[DeviceInfo] = None,
        pv_string_idx: Optional[int] = None,
    ) -> None:
        """Initialize the base entity."""
        super().__init__(coordinator)
        self.entity_description = description
        self.hub = coordinator.hub
        # Keep legacy description names as a fallback and for identity generation.
        # Automatic uses HA's server language; the optional override is applied
        # before registry setup. User-defined names remain owned by the registry.
        self._attr_translation_key = (
            getattr(description, "translation_key", None) or description.key
        )
        self._device_type = device_type
        self._device_id = device_id  # Store original ID (e.g., slave ID for AC charger)
        self._device_name = device_name  # Store device name (e.g., "Inverter 1", "Plant", "AC Charger 1")
        self._pv_string_idx = pv_string_idx
        self._device_info_override = device_info
        self._unsupported_removal_requested = False

        # Set unique ID
        self._attr_unique_id = generate_unique_entity_id(
            device_type, device_name, coordinator, description.key, pv_string_idx
        )

        # Set device info
        if device_info:
            self._attr_device_info = device_info
        else:
            self._attr_device_info = _generate_device_info(
                device_type, device_name, coordinator
            )

    async def async_prepare_to_add_to_hass(self) -> None:
        """Apply the selected display language before registry/name resolution."""
        await super().async_prepare_to_add_to_hass()
        translations = getattr(self.coordinator, "entity_name_translations", None)
        if not translations:
            return
        name = translated_entity_name(
            translations, self.platform_data.domain, self.translation_key,
            self.translation_placeholders,
        )
        if name is None:
            return
        # Keep HA's normal suggested ID even for newly discovered entities.
        # Setting _attr_name alone would also localize ID generation.
        if not hasattr(self, "_language_suggested_object_id"):
            self._language_suggested_object_id = super().suggested_object_id
        self._attr_name = name

    @property
    def suggested_object_id(self) -> str | None:
        """Keep display-language overrides out of entity ID generation."""
        if hasattr(self, "_language_suggested_object_id"):
            return self._language_suggested_object_id
        return super().suggested_object_id

    def _supplied_pv_string_name(self) -> str | None:
        """Return the name set by sigen.set_pv_string_names for this PV string."""
        if self._pv_string_idx is None:
            return None
        names = getattr(self.coordinator, "pv_string_names", None)
        if names is None:
            return None
        return names.name_for_inverter(
            self.coordinator.data, self._device_name, self._pv_string_idx
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Add the supplied PV string name, so readers needn't parse the device name."""
        attributes = super().extra_state_attributes
        name = self._supplied_pv_string_name()
        if name is None:
            return attributes
        return {**(attributes or {}), ATTR_PV_STRING_NAME: name}

    def _is_registered(self) -> bool:
        """Return whether this entity already has an entity registry entry."""
        hass = getattr(self, "hass", None)
        platform = getattr(self, "platform", None)
        if hass is None or platform is None or self._attr_unique_id is None:
            return False
        return async_get_entity_registry(hass).async_get_entity_id(
            platform.domain, platform.platform_name, self._attr_unique_id
        ) is not None

    @property
    def device_info(self) -> DeviceInfo | None:
        """Return device info, with a supplied PV string name in the default name.

        Home Assistant builds a new entity's ID from its device's name, so an
        entity that is not registered yet keeps "<inverter> PV<n>" here. The
        supplied name is applied in async_added_to_hass.
        """
        info = self._attr_device_info
        if info is None:
            return None
        name = self._supplied_pv_string_name()
        if name is None or not self._is_registered():
            return info
        return DeviceInfo(**{**info, "name": pv_string_device_name(
            self._device_name, self._pv_string_idx, name)})

    async def async_added_to_hass(self) -> None:
        """Give a PV string device its supplied name once the entity is added."""
        await super().async_added_to_hass()
        if self._pv_string_idx is None:
            return
        names = getattr(self.coordinator, "pv_string_names", None)
        if names is None or not names.names:
            return
        entry = self.registry_entry
        wanted = pv_string_device_name(
            self._device_name, self._pv_string_idx, self._supplied_pv_string_name()
        )
        apply_to_device(
            dr.async_get(self.hass), entry.device_id if entry else None, wanted
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data and remove newly confirmed unsupported entities."""
        if self._unsupported_removal_requested:
            return

        register_support, register_support_keys = get_entity_register_support(
            self.hub,
            self._device_type,
            self._device_name,
            self.entity_description,
            self._pv_string_idx,
        )

        registry_entry = self.registry_entry
        if (
            register_support is True
            and registry_entry is not None
            and registry_entry.hidden_by is RegistryEntryHider.INTEGRATION
        ):
            entity_registry = async_get_entity_registry(self.hass)
            entity_registry.async_update_entity(
                self.entity_id,
                hidden_by=None,
            )
            _LOGGER.info(
                "Unhid entity %s after backing register(s) '%s' were confirmed "
                "supported",
                self.entity_id,
                ", ".join(register_support_keys),
            )

        if register_support is False:
            if registry_entry is not None:
                if registry_entry.hidden_by is None:
                    entity_registry = async_get_entity_registry(self.hass)
                    entity_registry.async_update_entity(
                        self.entity_id,
                        hidden_by=RegistryEntryHider.INTEGRATION,
                    )
            if getattr(self.hub, "incremental_discovery", False):
                # Keep the runtime entity so rediscovery can revive it without
                # losing identity/history or overriding a user's disabled flag.
                super()._handle_coordinator_update()
                return
            self._unsupported_removal_requested = True
            if registry_entry is not None:
                self.hass.async_create_task(self.async_remove())
            else:
                self.hass.async_create_task(self.async_remove(force_remove=True))
            _LOGGER.info(
                "Unloaded unsupported entity %s while preserving its registry entry "
                "after backing register(s) '%s' were confirmed unsupported",
                self.entity_id,
                ", ".join(register_support_keys),
            )
            return

        super()._handle_coordinator_update()

    def _control_reading_available(self) -> bool:
        """Require live backing values for readable controls, preserving zero.

        Register support is a capability, not proof of a successful current
        read. Explicitly dependency-free write-only controls retain their own
        availability rules. Calculated sensors do not use this control guard.
        """
        data = self.coordinator.data
        if data is None:
            return False
        if self._device_type == DEVICE_TYPE_PLANT:
            values = data.get("plant", {})
        elif self._device_type == DEVICE_TYPE_INVERTER:
            values = data.get("inverters", {}).get(self._device_name, {})
        elif self._device_type == DEVICE_TYPE_AC_CHARGER:
            values = ac_charger_control_values(data, self._device_name)
        elif self._device_type == DEVICE_TYPE_DC_CHARGER:
            name = self._device_name.replace(" DC Charger", "").strip()
            values = data.get("dc_chargers", {}).get(name, {})
        else:
            return False
        keys = getattr(self.entity_description, "register_support_keys", None)
        if keys is None:
            keys = (self.entity_description.key,)
        return all(values.get(key) is not None for key in keys)

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        if not self.coordinator.last_update_success or self.coordinator.data is None:
            return False

        if getattr(self.hub, "incremental_discovery", False):
            support, _keys = get_entity_register_support(
                self.hub, self._device_type, self._device_name,
                self.entity_description, self._pv_string_idx,
            )
            dependencies = (
                getattr(self.entity_description, "register_support_keys", None)
                or getattr(self.entity_description, "register_support_alternatives", None)
                or getattr(self.entity_description, "source_key", None)
                or any(self.hub.has_register(self._device_type, self._device_name, key)
                       for key in _keys)
            )
            if support is False or (support is None and dependencies):
                return False

        data = self.coordinator.data
        if self._device_type == DEVICE_TYPE_PLANT:
            return "plant" in data
        if self._device_type == DEVICE_TYPE_INVERTER:
            return self._device_name in data.get("inverters", {})
        if self._device_type == DEVICE_TYPE_AC_CHARGER:
            return self._device_name in data.get("ac_chargers", {})
        if self._device_type == DEVICE_TYPE_DC_CHARGER:
            parent_inverter_name = self._device_name.replace(" DC Charger", "").strip()
            return parent_inverter_name in data.get("inverters", {})

        return True
