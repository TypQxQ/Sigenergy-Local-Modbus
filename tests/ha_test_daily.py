import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from homeassistant.core import State

from custom_components.sigen.calculated_sensor import SigenergyCalculatedSensors, SigenergyLifetimeDailySensor
from custom_components.sigen.const import DEVICE_TYPE_PLANT


class DailyTests(unittest.IsolatedAsyncioTestCase):
    async def test_lifetime_zero_guard(self):
        """Only ignore zeros after a positive lifetime reading."""
        for description in SigenergyCalculatedSensors.PLANT_LIFETIME_DAILY_SENSORS:
            key = description.extra_params["register_name"]
            coordinator = SimpleNamespace(
                hub=SimpleNamespace(config_entry=SimpleNamespace(entry_id="test")),
                data={"plant": {key: 0}},
                async_add_listener=Mock(),
            )

            async def start(saved=None):
                coordinator.data["plant"][key] = 0
                sensor = SigenergyLifetimeDailySensor(
                    coordinator, description, "Plant", DEVICE_TYPE_PLANT, device_info={"name": "Plant"}
                )
                sensor.entity_id = f"sensor.{description.key}"
                sensor._get_current_date_str = lambda: "2026-01-02"
                sensor._setup_midnight_reset = Mock()
                sensor.async_get_last_state = AsyncMock(return_value=saved)
                await sensor.async_added_to_hass()
                return sensor

            sensor = await start()
            self.assertEqual(sensor.native_value, 0)

            def read(value):
                coordinator.data["plant"][key] = value
                sensor._update_from_coordinator()
                return sensor.native_value

            with self.subTest(sensor=key):
                self.assertEqual([read(v) for v in (2, 0, 3)], [2, 2, 3])
                attrs = {"last_reset_date": "2026-01-02", "start_of_day_lifetime": "1000"}
                saved = State(sensor.entity_id, "5", attrs)
                sensor = await start(saved)
                self.assertEqual(sensor.native_value, 5)
                self.assertEqual([read(v) for v in (1005, 0, 0, 1006)], [5, 5, 5, 6])
                self.assertEqual([read(v) for v in (1, 4)], [0, 3])
