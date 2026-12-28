"""Exercise Sigenergy forms with an installed Home Assistant Core."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import probatio
from homeassistant.core import State
from homeassistant.helpers import config_validation as cv

from custom_components.sigen.calculated_sensor import SigenergyCalculatedSensors, SigenergyLifetimeDailySensor
from custom_components.sigen.config_flow import SigenergyConfigFlow, SigenergyOptionsFlowHandler
from custom_components.sigen.const import (
    CONF_HOST,
    CONF_INVERTER_SLAVE_ID,
    CONF_PORT,
    CONF_READ_ONLY,
    CONF_SCAN_INTERVAL,
    DEVICE_TYPE_PLANT,
    DOMAIN,
)


def form_field_names(form):
    """Serialize fields using the same serializer as Home Assistant's flow view."""
    fields = probatio.to_field_list(form["data_schema"], custom_serializer=cv.custom_serializer)
    return {field["name"] for field in fields}


async def check_daily_counter_recovery():
    """A suspect lifetime reading must not become the day's baseline."""
    for description in SigenergyCalculatedSensors.PLANT_LIFETIME_DAILY_SENSORS:
        key = description.extra_params["register_name"]
        coordinator = SimpleNamespace(
            hub=SimpleNamespace(config_entry=SimpleNamespace(entry_id="test")),
            data={"plant": {key: 0}},
            async_add_listener=Mock(),
        )
        sensor = SigenergyLifetimeDailySensor(
            coordinator, description, "Plant", DEVICE_TYPE_PLANT, device_info={"name": "Plant"}
        )
        sensor.entity_id = f"sensor.{description.key}"
        sensor._get_current_date_str = lambda: "2026-01-02"
        sensor._setup_midnight_reset = Mock()
        attrs = {"last_reset_date": "2026-01-02", "start_of_day_lifetime": "1000"}
        attrs["unit_of_measurement"] = "Wh"
        sensor.async_get_last_state = AsyncMock(return_value=State(sensor.entity_id, "5000", attrs))
        await sensor.async_added_to_hass()
        assert sensor.native_value == 5

        def read(value):
            coordinator.data["plant"][key] = value
            sensor._update_from_coordinator()
            return sensor.native_value

        for low in (0, 999, 1003):
            assert read(1005) == read(low) == read(low) == 5
            assert read(None) == 5
        assert read(1006) == 6
        assert read(0) == read(0) == 6
        assert read(1) == 1
        assert read(4) == 4
        assert read(2) == 4
        sensor._get_current_date_str = lambda: "2026-01-03"
        assert read(0) == 0
        assert read(5) == 1
        sensor._get_current_date_str = lambda: "2026-01-04"
        assert read(6) == 0
        assert read(8) == 2
        assert read(3) == 2
        assert read(4) == 1


async def main():
    await check_daily_counter_recovery()
    setup = SigenergyConfigFlow()
    setup.flow_id = "sigen-setup-smoke"
    setup.handler = DOMAIN
    assert "device_type" in form_field_names(await setup.async_step_device_type())

    plant = await setup.async_step_plant_config()
    assert CONF_SCAN_INTERVAL in form_field_names(plant)
    schema = plant["data_schema"]
    plant_input = {
        CONF_HOST: "192.0.2.1",
        CONF_PORT: 502,
        CONF_INVERTER_SLAVE_ID: 1,
        CONF_READ_ONLY: False,
        CONF_SCAN_INTERVAL: "5",
    }
    assert schema(plant_input)[CONF_SCAN_INTERVAL] == 5
    try:
        schema({**plant_input, CONF_SCAN_INTERVAL: 0})
    except probatio.Invalid:
        pass
    else:
        raise AssertionError("Scan intervals below one second must be rejected")

    options = SigenergyOptionsFlowHandler()
    options.flow_id = "sigen-options-smoke"
    options.handler = "sigen-smoke-entry"
    options.hass = SimpleNamespace(config_entries=SimpleNamespace(
        async_get_known_entry=lambda _entry_id: SimpleNamespace(options={}),
    ))
    assert "entity_name_language" in form_field_names(await options.async_step_display_settings())
    assert "power_flow_on_w" in form_field_names(await options.async_step_power_flow_settings())
    print("Sigenergy imports and its setup and options forms pass on Home Assistant")


if __name__ == "__main__":
    asyncio.run(main())
