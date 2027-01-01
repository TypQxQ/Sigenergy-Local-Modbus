import unittest
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.core import State

from custom_components.sigen import calculated_sensor as calc


class HistoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_midnight_history_in_kwh(self):
        midnight = datetime(2026, 1, 2, tzinfo=timezone(timedelta(hours=2)))
        source = "sensor.lifetime"
        sensor = calc.SigenergyLifetimeDailySensor(
            Mock(), calc.SigenergyCalculatedSensors.PLANT_LIFETIME_DAILY_SENSORS[0],
            "Plant", calc.DEVICE_TYPE_PLANT, device_info={"name": "Plant"},
        )
        sensor.hass = Mock()
        sensor.entity_id = "sensor.daily"
        recorder = Mock()
        recorder.async_add_executor_job = AsyncMock(return_value={source: [
            State(source, "42", {}, last_updated=midnight),
            State(source, "12", {"unit_of_measurement": "kW"}, last_updated=midnight),
            State(source, "1", {"unit_of_measurement": "MWh"},
                  last_updated=midnight + timedelta(seconds=5)),
        ]})
        for minute, end in ((2, 2), (45, 30)):
            with (
                patch.object(calc.dt_util, "now", return_value=midnight + timedelta(minutes=minute)),
                patch.object(calc.SigenergyCalculations, "_construct_source_entity_id", return_value=source),
                patch.object(calc, "get_instance", return_value=recorder),
            ):
                value = await sensor._get_lifetime_value_at_midnight()
            self.assertEqual(value, 1000)
            start_time, end_time = recorder.async_add_executor_job.await_args.args[2:4]
            self.assertEqual(start_time, midnight - timedelta(minutes=30))
            self.assertEqual(end_time, midnight + timedelta(minutes=end))
            self.assertEqual(start_time.utcoffset(), timedelta(0))
            self.assertEqual(end_time.utcoffset(), timedelta(0))
