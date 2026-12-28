import unittest
from types import SimpleNamespace


class HistoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_midnight_history(self):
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
            coordinator.data["plant"][key] = None if saved is None else 1006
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
                if saved is None:
                    coordinator.data["plant"][key] = 1006
                    sensor._update_from_coordinator()
            assert sensor.native_value == 6
            args = recorder.async_add_executor_job.await_args.args
            assert args[2] == midnight - timedelta(minutes=30)
            assert args[3] <= midnight + timedelta(minutes=2)
