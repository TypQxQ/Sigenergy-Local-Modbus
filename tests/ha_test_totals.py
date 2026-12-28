import unittest
from types import SimpleNamespace

from custom_components.sigen.calculated_sensor import SigenergyCalculatedSensors
from custom_components.sigen.sensor import SigenergySensor
from custom_components.sigen.const import DEVICE_TYPE_PLANT


class TotalsTests(unittest.IsolatedAsyncioTestCase):
    def test_inverter_energy_totals(self):
        """Partial polls must not turn a plant total into one inverter's energy."""
        hub = SimpleNamespace(
            config_entry=SimpleNamespace(entry_id="test"), inverter_connections={"a": {}, "b": {}}
        )
        coordinator = SimpleNamespace(hub=hub, data={"_sensors_initialized": True})
        descriptions = [
            desc for desc in SigenergyCalculatedSensors.PLANT_SENSORS
            if getattr(desc, "register_support_scope", None) == "inverters"
        ]
        assert descriptions
        for description in descriptions:
            (key,) = description.register_support_keys
            sensor = SigenergySensor(
                coordinator, description, "Plant", DEVICE_TYPE_PLANT, device_info={"name": "Plant"}
            )
            sensor.entity_id = f"sensor.{description.key}"
            rows = coordinator.data["inverters"] = {"a": {key: 10}, "b": {key: 20}}
            hub.get_register_support = lambda *_: True
            assert sensor.native_value == 30
            for missing in (None, "invalid", "NaN"):
                rows["b"] = {key: missing}
                assert sensor.native_value is None
            rows["b"] = {}
            assert sensor.native_value is None
            del rows["b"]
            hub.get_register_support = lambda *_: None
            assert sensor.native_value is None
            hub.get_register_support = lambda _, name, key: name != "b"
            assert sensor.native_value == 10
            hub.get_register_support = lambda *_: True
            rows["b"] = {key: 0}
            assert sensor.native_value == 10
            rows["b"] = {key: 21}
            assert sensor.native_value == 31
            hub.get_register_support = lambda *_: False
            assert sensor.native_value is None
