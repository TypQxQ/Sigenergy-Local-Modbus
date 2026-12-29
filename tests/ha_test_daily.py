import unittest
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

    async def test_midnight_zero_uses_only_recent_live_counter(self):
        midnight = datetime(2026, 1, 2, tzinfo=UTC)
        for desc in SigenergyCalculatedSensors.PLANT_LIFETIME_DAILY_SENSORS:
            key = desc.extra_params["register_name"]
            for reading, age, success, rollover in (
                (0, 9, True, True), (0, 11, True, False),
                (0, 65, True, False), (0, 5, False, False), (None, 5, True, False),
                (1, 5, True, True),
            ):
                with (
                    self.subTest(key=key, reading=reading, age=age, success=success),
                    patch.object(calc.dt_util, "now", return_value=midnight - timedelta(seconds=age)) as clock,
                    patch.object(calc, "monotonic", return_value=100) as tick,
                    patch.object(calc, "async_track_point_in_time") as timer,
                ):
                    plant = {key: 1000}
                    coordinator = Mock(data={"plant": plant}, last_update_success=True,
                                       update_interval=timedelta(seconds=5))
                    sensor = SigenergyLifetimeDailySensor(
                        coordinator, desc, "Plant", DEVICE_TYPE_PLANT, device_info={"name": "Plant"}
                    )
                    sensor.entity_id = f"sensor.{desc.key}"
                    sensor.hass = Mock()
                    sensor.async_get_last_state = AsyncMock(return_value=None)
                    sensor.async_write_ha_state = Mock()
                    await sensor.async_added_to_hass()
                    coordinator.data["_plant_read_at"] = 100
                    plant[key] = 1010
                    sensor._handle_coordinator_update()
                    # A slow charger can cause a second publication of the same plant read.
                    tick.return_value = 100 + age - 2
                    sensor._handle_coordinator_update()
                    coordinator.data["_plant_read_at"] = 100 + age - 1
                    plant[key] = reading
                    tick.return_value = 100 + age - 1
                    coordinator.last_update_success = success
                    sensor._handle_coordinator_update()
                    sensor.async_write_ha_state.reset_mock()
                    clock.return_value = midnight
                    tick.return_value += 1
                    timer.call_args.args[1](midnight)
                    self.assertEqual(sensor.async_write_ha_state.call_count, int(rollover))
                    self.assertEqual(sensor.native_value, 0 if rollover else 10)
                    self.assertEqual(timer.call_args.args[2], midnight + timedelta(days=1))
                    coordinator.last_update_success = True
                    plant[key] = 2 if reading == 1 else 1011
                    sensor._handle_coordinator_update()
                    self.assertEqual(sensor.native_value, 1 if rollover else 0)
