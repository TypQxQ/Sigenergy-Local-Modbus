import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from homeassistant.core import State

from custom_components.sigen.calculated_sensor import SigenergyCalculatedSensors, SigenergyLifetimeDailySensor
from custom_components.sigen.const import DEVICE_TYPE_PLANT


class DailyTests(unittest.IsolatedAsyncioTestCase):
    async def test_daily_counter_recovery(self):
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
            assert [read(v) for v in (0, 1004, 1006)] == [5, 5, 6]
            assert [read(v) for v in (0, 0, 1, 1, 4)] == [6, 6, 6, 6, 10]
            assert read(2) == 10
            sensor._get_current_date_str = lambda: "2026-01-03"
            assert read(0) == 0
            assert read(5) == 1
            sensor._get_current_date_str = lambda: "2026-01-04"
            assert read(6) == 0
            assert read(8) == 2
            assert [read(v) for v in (3, 4, 5)] == [2, 2, 4]
            assert sensor.extra_state_attributes["start_of_day_lifetime"] == "3"

    async def test_cold_start_without_baseline(self):
        description = SigenergyCalculatedSensors.PLANT_LIFETIME_DAILY_SENSORS[0]
        key = description.extra_params["register_name"]
        coordinator = SimpleNamespace(
            hub=SimpleNamespace(config_entry=SimpleNamespace(entry_id="test")),
            data={"plant": {}}, async_add_listener=Mock(),
        )
        stale = State("sensor.daily", "8", {
            "last_reset_date": "2026-01-01", "start_of_day_lifetime": "990"
        })
        for saved in (None, stale):
            coordinator.data["plant"][key] = 0
            sensor = SigenergyLifetimeDailySensor(
                coordinator, description, "Plant", DEVICE_TYPE_PLANT, device_info={"name": "Plant"}
            )
            sensor.entity_id = f"sensor.{description.key}"
            sensor._get_current_date_str = lambda: "2026-01-02"
            sensor._setup_midnight_reset = Mock()
            sensor.async_get_last_state = AsyncMock(return_value=saved)
            sensor._get_lifetime_value_at_midnight = AsyncMock(return_value=None)
            await sensor.async_added_to_hass()
            self.assertIsNone(sensor.native_value)
            for value, expected in ((None, None), (0, None), (1005, 0), (1006, 1)):
                coordinator.data["plant"][key] = value
                sensor._update_from_coordinator()
                self.assertEqual(sensor.native_value, expected)

    async def test_confirmed_reset_preserves_daily_total_across_restart(self):
        description = SigenergyCalculatedSensors.PLANT_LIFETIME_DAILY_SENSORS[0]
        key = description.extra_params["register_name"]
        coordinator = SimpleNamespace(
            hub=SimpleNamespace(config_entry=SimpleNamespace(entry_id="test")),
            data={"plant": {key: 1001}}, async_add_listener=Mock(),
        )

        async def restore(state):
            entity = SigenergyLifetimeDailySensor(
                coordinator, description, "Plant", DEVICE_TYPE_PLANT, device_info={"name": "Plant"}
            )
            entity.entity_id = state.entity_id
            entity._get_current_date_str = lambda: "2026-01-02"
            entity._setup_midnight_reset = Mock()
            entity.async_get_last_state = AsyncMock(return_value=state)
            await entity.async_added_to_hass()
            return entity

        sensor = await restore(State("sensor.daily", "1", {
            "last_reset_date": "2026-01-02", "start_of_day_lifetime": "1000"
        }))
        for reading, expected in ((0, 1), (1, 1), (2, 3)):
            coordinator.data["plant"][key] = reading
            sensor._update_from_coordinator()
            self.assertEqual(sensor.native_value, expected)

        attrs = sensor.extra_state_attributes
        attrs.pop("current_lifetime", None)
        coordinator.data["plant"][key] = 3
        sensor = await restore(State(sensor.entity_id, "3", attrs))
        self.assertEqual(sensor.native_value, 4)
        sensor._get_current_date_str = lambda: "2026-01-03"
        sensor._update_from_coordinator()
        self.assertEqual(sensor.native_value, 0)
        coordinator.data["plant"][key] = 4
        sensor._update_from_coordinator()
        self.assertEqual(sensor.native_value, 1)
