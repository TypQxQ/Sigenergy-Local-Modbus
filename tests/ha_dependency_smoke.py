"""Exercise Sigenergy forms with an installed Home Assistant Core."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import probatio
from homeassistant.helpers import config_validation as cv

from custom_components.sigen.config_flow import SigenergyConfigFlow, SigenergyOptionsFlowHandler
from custom_components.sigen.const import (
    CONF_HOST,
    CONF_INVERTER_SLAVE_ID,
    CONF_PORT,
    CONF_READ_ONLY,
    CONF_SCAN_INTERVAL,
    DOMAIN,
)


def form_field_names(form):
    """Serialize fields using the same serializer as Home Assistant's flow view."""
    fields = probatio.to_field_list(form["data_schema"], custom_serializer=cv.custom_serializer)
    return {field["name"] for field in fields}


async def check_midnight_history():
    """Recover today's baseline in kWh when the saved day is missing or stale."""
    from datetime import UTC, datetime, timedelta
    from unittest.mock import AsyncMock, Mock, patch

    from homeassistant.core import State

    from custom_components.sigen import calculated_sensor as calc

    midnight = datetime(2026, 1, 2, tzinfo=UTC)
    source = "sensor.lifetime"
    description = calc.SigenergyCalculatedSensors.PLANT_LIFETIME_DAILY_SENSORS[0]
    key = description.extra_params["register_name"]
    coordinator = SimpleNamespace(
        hub=SimpleNamespace(config_entry=SimpleNamespace(entry_id="test")),
        data={"plant": {key: 1006}},
        async_add_listener=Mock(),
    )
    for saved in (None, State("sensor.daily", "8", {
        "last_reset_date": "2026-01-01", "start_of_day_lifetime": "990"
    })):
        sensor = calc.SigenergyLifetimeDailySensor(
            coordinator, description, "Plant", calc.DEVICE_TYPE_PLANT, device_info={"name": "Plant"}
        )
        sensor.entity_id = "sensor.daily"
        sensor.hass = Mock()
        sensor._setup_midnight_reset = Mock()
        sensor.async_get_last_state = AsyncMock(return_value=saved)
        recorder = Mock()
        recorder.async_add_executor_job = AsyncMock(return_value={source: [
            State(source, "42", {}, last_updated=midnight),
            State(source, "1", {"unit_of_measurement": "MWh"},
                  last_updated=midnight + timedelta(seconds=5)),
        ]})
        with (
            patch.object(calc.dt_util, "now", return_value=midnight + timedelta(minutes=2)),
            patch.object(calc.SigenergyCalculations, "_construct_source_entity_id", return_value=source),
            patch.object(calc, "get_instance", return_value=recorder),
        ):
            await sensor.async_added_to_hass()
        assert sensor.native_value == 6
        args = recorder.async_add_executor_job.await_args.args
        assert args[2] == midnight - timedelta(minutes=30)
        assert args[3] <= midnight + timedelta(minutes=2)


async def main():
    await check_midnight_history()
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
