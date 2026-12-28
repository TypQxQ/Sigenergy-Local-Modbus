"""The Sigenergy ESS integration."""
from __future__ import annotations

import logging
import asyncio
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry  #pylint: disable=no-name-in-module, syntax-error
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PORT
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv, device_registry as dr, service
from homeassistant.helpers.typing import ConfigType
from homeassistant.loader import async_get_integration
import probatio

from .const import (
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    PLATFORMS,
    SERVICE_CLEAR_POWER_LIMIT,
    SERVICE_SET_PV_STRING_NAMES,
)
from .coordinator import STARTUP_TIMEOUT, SigenergyDataUpdateCoordinator
from .modbus import SigenergyModbusHub
from .const import CONF_PLANT_CONNECTION
from .common import generate_device_id
from .device_registry_compat import register_parent_devices
from .entity_language import async_load_entity_name_translations
from .pv_string_names import (
    ATTR_CONFIG_ENTRY_ID,
    ATTR_NAMES,
    ATTR_PREVIOUS_NAMES,
    RUNTIME_KEY as PV_STRING_NAMES,
    PVStringNames,
    apply_to_devices as apply_pv_string_names,
    async_remove_store as async_remove_pv_string_names,
    async_set_pv_string_names,
    known_inverters,
)

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

SET_PV_STRING_NAMES_SCHEMA = probatio.Schema(
    {
        probatio.Required(ATTR_CONFIG_ENTRY_ID): cv.string,
        probatio.Required(ATTR_NAMES): dict,
        probatio.Optional(ATTR_PREVIOUS_NAMES): dict,
    }
)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the Sigenergy ESS integration."""
    # Registered once for all entries; each number entity decides whether it
    # holds a clearable power limit.
    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_CLEAR_POWER_LIMIT,
        entity_domain="number",
        schema=None,
        func="async_clear_power_limit",
    )

    async def set_pv_string_names(call: ServiceCall) -> None:
        await async_set_pv_string_names(hass, call.data)

    # Lets another integration (the mySigen add-on) supply PV string names
    # without rewriting registry entries it does not own.
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_PV_STRING_NAMES,
        set_pv_string_names,
        schema=SET_PV_STRING_NAMES_SCHEMA,
    )
    try:
        integration = await async_get_integration(hass, DOMAIN)
        await integration.async_get_platform("diagnostics")
    except Exception as ex:  # noqa: BLE001 - preloading is best-effort
        _LOGGER.debug("Could not preload the diagnostics platform: %s", ex)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Sigenergy ESS from a config entry."""
    _LOGGER.debug("async_setup_entry: Starting setup for entry: %s", entry.title)
    scan_interval = entry.data.get(CONF_PLANT_CONNECTION,
                                    {}).get(CONF_SCAN_INTERVAL, 
                                            DEFAULT_SCAN_INTERVAL)
    host = entry.data[CONF_PLANT_CONNECTION][CONF_HOST]
    port = entry.data[CONF_PLANT_CONNECTION][CONF_PORT]

    _LOGGER.debug("async_setup_entry: Scan interval set to %s seconds", scan_interval)
    _LOGGER.debug("async_setup_entry: CONF_PLANT_CONNECTION: %s", entry.data[CONF_PLANT_CONNECTION])

    name_translations = await async_load_entity_name_translations(hass, entry)

    hub = SigenergyModbusHub(hass, entry)
    _LOGGER.debug("async_setup_entry: SigenergyModbusHub created: %s", hub)

    coordinator = SigenergyDataUpdateCoordinator(
        hass,
        _LOGGER,
        hub=hub,
        name=f"{DOMAIN}_{host}_{port}",
        scan_interval=scan_interval,
    )
    coordinator.entity_name_translations = name_translations
    _LOGGER.debug("async_setup_entry: SigenergyDataUpdateCoordinator created: %s", coordinator)

    try:
        _LOGGER.debug("async_setup_entry: Connecting to Modbus hub and performing first refresh...")
        async with asyncio.timeout(STARTUP_TIMEOUT):
            await hub.async_initialize()
            await coordinator.async_config_entry_first_refresh()
        _LOGGER.debug("async_setup_entry: Modbus hub connected and coordinator first refresh completed")
    except asyncio.CancelledError:
        await hub.async_close()
        raise
    except TimeoutError as ex:
        await hub.async_close()
        raise ConfigEntryNotReady("Sigenergy initialization exceeded the startup deadline") from ex
    except ConfigEntryNotReady:
        # This exception is already logged by the coordinator
        # We can optionally add more context here if needed
        _LOGGER.error("async_setup_entry: Initial data fetch failed. Deferring setup for %s.", entry.title)
        # The coordinator's first refresh will re-raise ConfigEntryNotReady, which is what we want.
        await hub.async_close()
        raise
    except Exception as ex:
        _LOGGER.error(
            "async_setup_entry: An unexpected error occurred during initial setup for %s: %s",
            entry.title,
            ex,
            exc_info=True
        )
        # Disconnect the hub before raising the exception
        await hub.async_close()
        raise ConfigEntryNotReady(f"Unexpected error during setup: {ex}") from ex


    try:
        pv_string_names = await PVStringNames.async_load(hass, entry.entry_id)
    except BaseException:
        await hub.async_close()
        raise
    coordinator.pv_string_names = pv_string_names

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = {
        "coordinator": coordinator,
        "hub": hub,
        PV_STRING_NAMES: pv_string_names,
    }

    register_parent_devices(
        hass,
        config_entry_id=entry.entry_id,
        domain=DOMAIN,
        plant_name=entry.data[CONF_NAME],
        inverter_connections=coordinator.hub.inverter_connections,
        coordinator_data=coordinator.data or {},
        device_id_fn=generate_device_id,
    )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # Entities apply stored names as they are added; this also covers PV
    # string devices whose entities are all disabled. Writes only changes.
    apply_pv_string_names(
        dr.async_get(hass),
        entry.entry_id,
        known_inverters(coordinator.data, coordinator.hub.inverter_connections),
        pv_string_names.names,
        generate_device_id,
    )
    hub.start_discovery(coordinator)

    entry.async_on_unload(entry.add_update_listener(async_update_options))
    _LOGGER.debug("async_setup_entry: Setup completed successfully for entry: %s", entry.title)
    return True


async def async_update_options(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Update options."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    hub = hass.data[DOMAIN][entry.entry_id]["hub"]
    was_stopping = hub._stopping
    hub._stopping = True
    unload_ok = False
    try:
        unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    finally:
        if not unload_ok:
            # Platform teardown did not finish; the retained hub still serves
            # any remaining entities. A completed teardown must stay stopped
            # even if the subsequent protected-request drain is interrupted.
            hub._stopping = was_stopping

    if unload_ok:
        hub = hass.data[DOMAIN][entry.entry_id]["hub"]
        await hub.async_close()
        hass.data[DOMAIN].pop(entry.entry_id)

    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete data kept for a removed config entry."""
    await async_remove_pv_string_names(hass, entry.entry_id)


async def async_migrate_entry(hass, entry: ConfigEntry):
    """Migrate old entry version."""
    _LOGGER.debug("Migrating configuration from version %s.%s", entry.version, entry.minor_version)

    if entry.version > 2 and entry.minor_version > 0:
        # This means the user has downgraded from a future version
        return False

    if entry.version == 1:
        new_data = {**entry.data}
        plant_connection = new_data.get(CONF_PLANT_CONNECTION, {}).copy()
        
        # Get the old high scan interval, or the default if not present
        scan_interval = plant_connection.get("scan_interval_high", DEFAULT_SCAN_INTERVAL)
        
        # Set the new scan interval
        plant_connection[CONF_SCAN_INTERVAL] = scan_interval
        
        # Remove old scan interval keys
        plant_connection.pop("scan_interval_high", None)
        plant_connection.pop("scan_interval_alarm", None)
        plant_connection.pop("scan_interval_medium", None)
        plant_connection.pop("scan_interval_low", None)
        
        new_data[CONF_PLANT_CONNECTION] = plant_connection

        hass.config_entries.async_update_entry(entry, data=new_data, minor_version=0, version=2)

    _LOGGER.debug("Migration to configuration version %s.%s successful", \
                  entry.version, entry.minor_version)

    return True
