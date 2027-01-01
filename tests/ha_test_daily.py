import unittest
from decimal import Decimal
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.core import State

from custom_components.sigen import calculated_sensor as calc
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

    async def test_midnight_falls_back_to_last_positive_lifetime(self):
        midnight = datetime(2026, 1, 2, tzinfo=UTC)
        for desc in SigenergyCalculatedSensors.PLANT_LIFETIME_DAILY_SENSORS:
            key = desc.extra_params["register_name"]
            for reading, expected in ((0, 5), (None, 5), (1013, 2)):
                with (
                    self.subTest(key=key, reading=reading),
                    patch.object(calc.dt_util, "now", return_value=midnight - timedelta(hours=2)) as clock,
                    patch.object(calc, "async_track_point_in_time") as timer,
                ):
                    plant = {key: 1000}
                    coordinator = Mock(data={"plant": plant}, last_update_success=True)
                    sensor = SigenergyLifetimeDailySensor(
                        coordinator, desc, "Plant", DEVICE_TYPE_PLANT, device_info={"name": "Plant"}
                    )
                    sensor.entity_id = f"sensor.{desc.key}"
                    sensor.hass = Mock()
                    sensor.async_get_last_state = AsyncMock(return_value=None)
                    sensor.async_write_ha_state = Mock()
                    await sensor.async_added_to_hass()
                    plant[key] = 1010
                    sensor._handle_coordinator_update()
                    plant[key] = reading
                    clock.return_value = midnight
                    timer.call_args.args[1](midnight)
                    self.assertEqual(sensor.native_value, 0)
                    clock.return_value += timedelta(hours=2)
                    plant[key] = 1015
                    sensor._handle_coordinator_update()
                    self.assertEqual(sensor.native_value, expected)

    async def test_first_start_takes_the_baseline_from_midnight_history(self):
        """A sensor without a saved state starts from today's midnight reading."""
        for desc in SigenergyCalculatedSensors.PLANT_LIFETIME_DAILY_SENSORS:
            key = desc.extra_params["register_name"]
            for saved, midnight_value, expected in (
                (None, Decimal("1000"), 15),
                (None, None, 0),
                # A state saved without a baseline also uses history.
                (State("sensor.x", "3", {"last_reset_date": "2026-01-01"}), Decimal("1000"), 15),
                # A saved baseline from yesterday still resets without history.
                (State("sensor.x", "3", {"last_reset_date": "2026-01-01",
                                         "start_of_day_lifetime": "990"}), Decimal("1000"), 0),
            ):
                with self.subTest(key=key, saved=saved, midnight=midnight_value):
                    coordinator = SimpleNamespace(
                        hub=SimpleNamespace(config_entry=SimpleNamespace(entry_id="test")),
                        data={"plant": {key: 1015}},
                        async_add_listener=Mock(),
                    )
                    sensor = SigenergyLifetimeDailySensor(
                        coordinator, desc, "Plant", DEVICE_TYPE_PLANT, device_info={"name": "Plant"}
                    )
                    sensor.entity_id = f"sensor.{desc.key}"
                    sensor._get_current_date_str = lambda: "2026-01-02"
                    sensor._setup_midnight_reset = Mock()
                    sensor.async_get_last_state = AsyncMock(return_value=saved)
                    history = AsyncMock(return_value=midnight_value)
                    sensor._get_lifetime_value_at_midnight = history
                    await sensor.async_added_to_hass()
                    self.assertEqual(sensor.native_value, expected)
                    self.assertEqual(sensor._last_reset_date, "2026-01-02")
                    if saved is not None and "start_of_day_lifetime" in saved.attributes:
                        history.assert_not_awaited()
                    else:
                        history.assert_awaited_once()
