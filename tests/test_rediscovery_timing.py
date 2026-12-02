"""How many polls rediscovery takes after a firmware change, on a simulated clock."""
from __future__ import annotations

import asyncio
import types
import unittest
from unittest.mock import patch

from modbus_connection.exceptions import IllegalDataAddressError

import test_incremental_discovery as _discovery

#: Simulated time per Modbus request. DEV (wired, about 12 requests per poll)
#: answers a full poll in about 0.4 s; 0.2 s stands for a slow or Wi-Fi link.
FAST_LINK = 0.05
SLOW_LINK = 0.2
INTERVAL = 5
GRID_FIELDS = tuple(f"plant_grid_sensor_phase_{p}_{m}" for m in ("current", "voltage") for p in "abc")


class TestRediscoveryTiming(unittest.IsolatedAsyncioTestCase):
    setUp = _discovery.TestHubDiscoveryCache.setUp
    cache = _discovery.TestHubDiscoveryCache.cache

    def _reject_like_dev(self):
        """Reject what a SigenStor EC 15.0 TP on SPC117 rejects (exception 0x02)."""
        rejected = [
            (self.inv_unit, "input", self.defs.DC_CHARGER_RUNNING_INFO_REGISTERS.values()),
            (self.inv_unit, "holding", self.defs.DC_CHARGER_PARAMETER_REGISTERS.values()),
            (self.plant_unit, "holding", self.defs.PLANT_ESS_PREHEATING_REGISTERS.values()),
            (self.plant_unit, "holding", [self.defs.PLANT_PARAMETER_REGISTERS[key] for key in (
                "plant_pcc_power_factor_grid_import", "plant_pcc_power_factor_grid_export",
                "plant_reactive_power_regulation_gradient")]),
        ]
        for unit, space, definitions in rejected:
            for definition in definitions:
                for offset in range(definition.count):
                    unit.fail_read(definition.address + offset, IllegalDataAddressError(2),
                                   register_type=space)

    def _clocked(self, request_seconds):
        """Patch both modules' clocks and the unit reads onto one fake clock."""
        self.request_seconds = request_seconds
        clock = [1000.0]
        fake_time = types.SimpleNamespace(monotonic=lambda: clock[0], time=lambda: clock[0],
                                          perf_counter=lambda: clock[0])
        devices = self.hub._plant._group.__class__.__module__
        real_sleep = asyncio.sleep
        self.requests = {"poll": 0, "discovery": 0}
        self.phase = "poll"

        async def fake_sleep(seconds, *args, **kwargs):
            clock[0] += max(0.0, seconds)
            await real_sleep(0)

        def wrap(unit, name):
            original = getattr(unit, name)

            async def read(address, count):
                clock[0] += self.request_seconds
                self.requests[self.phase] += 1
                return await original(address, count)
            return patch.object(unit, name, read)

        patches = [
            patch.object(self.modbus, "time", fake_time),
            patch.object(__import__("sys").modules[devices], "time", fake_time),
            patch.object(self.modbus.asyncio, "sleep", fake_sleep),
            wrap(self.plant_unit, "read_input_registers"),
            wrap(self.plant_unit, "read_holding_registers"),
            wrap(self.inv_unit, "read_input_registers"),
            wrap(self.inv_unit, "read_holding_registers"),
        ]
        return clock, patches

    async def _run_polls(self, clock, limit, until_grid=False):
        """Poll and discover every INTERVAL seconds; return (first grid support, queues empty)."""
        endpoint = ("test", 502)
        plant = self.hub._plant._group
        grid_at = done_at = None
        for poll in range(1, limit + 1):
            self.phase = "poll"
            await self.hub.async_read_inverter_data("Inverter")
            await self.hub.async_read_plant_data()
            # Like async_schedule_discovery, which runs after the poll, and HA,
            # which schedules the next poll one interval after this one ends.
            poll_end = clock[0]
            self.phase = "discovery"
            await self.hub._async_discover_endpoint(endpoint, poll_end + INTERVAL - 1, INTERVAL)
            if grid_at is None and all(plant.is_supported(f) is True for f in GRID_FIELDS):
                grid_at = poll
                if until_grid:
                    break
            if not any(group._probe_queue for _k, _e, _r, group in self.hub._bindings):
                done_at = poll
                break
            clock[0] = max(clock[0], poll_end + INTERVAL)
        return grid_at, done_at

    async def _start(self, request_seconds):
        self._reject_like_dev()
        clock, patches = self._clocked(request_seconds)
        for item in patches:
            item.start()
        self.addCleanup(lambda: [item.stop() for item in reversed(patches)])
        return clock

    async def _startup_after_firmware_change(self, request_seconds, until_grid=False):
        # A changed identity at startup discards the cache, so this is a full
        # discovery from nothing, as on a first start or a definitions change.
        clock = await self._start(request_seconds)
        holding = dict(self.plant_unit.holding), dict(self.inv_unit.holding)
        await self.hub.async_initialize(self.cache())
        result = await self._run_polls(clock, 250, until_grid)
        self.assertEqual(holding, (dict(self.plant_unit.holding), dict(self.inv_unit.holding)),
                         "rediscovery must not write")
        return result

    async def _runtime_firmware_change(self, request_seconds, until_grid=False):
        plant = self.hub._plant._group
        addresses = [plant._readable["running_info"].declared_fields[f].address for f in GRID_FIELDS]
        for address in addresses:
            self.plant_unit.fail_read(address, IllegalDataAddressError(2), register_type="input")
        # Reach the steady state quickly; only the rediscovery uses the link speed.
        clock = await self._start(FAST_LINK)
        await self.hub.async_initialize(self.cache())
        _grid, done = await self._run_polls(clock, 250)
        self.assertIsNotNone(done)
        self.request_seconds = request_seconds
        self.assertTrue(all(plant.is_supported(f) is False for f in GRID_FIELDS))

        # The firmware update adds the grid registers and changes the version.
        for address in addresses:
            self.plant_unit.fail_read(address, None, register_type="input")
        version = self.hub._inverters["Inverter"].running_info.declared_fields[
            "inverter_machine_firmware_version"]
        self.inv_unit.load_raw({"input": {version.address + i: word
                                for i, word in enumerate(version.encode("new-firmware"))}})
        holding = dict(self.plant_unit.holding), dict(self.inv_unit.holding)
        result = await self._run_polls(clock, 250, until_grid)
        self.assertEqual("identity_changed", plant.cache_status)
        self.assertEqual(holding, (dict(self.plant_unit.holding), dict(self.inv_unit.holding)),
                         "rediscovery must not write")
        return result

    # Measured 2026-12-02 with DEV-like rejections at 5 s polling:
    #   fast link: grid sensors by poll 1-2, discovery done by poll 10-11;
    #   slow link: grid sensors by poll 6-14, discovery done by poll 71-76.
    # On DEV (SigenStor EC 15.0 TP, SPC117, wired) the real cache edits gave:
    #   firmware change: grid sensors after 10.2 s (poll 3), done after ~24 s;
    #   definitions change: grid sensors after 5.2 s (poll 2), done after ~18 s.
    # The bounds leave room for small changes and catch large regressions. The
    # slow-link tests stop once the grid sensors are back to keep the suite fast.

    async def test_startup_on_a_fast_link_restores_grid_sensors_within_three_polls(self):
        grid_at, done_at = await self._startup_after_firmware_change(FAST_LINK)
        self.assertLessEqual(grid_at, 3)
        self.assertLessEqual(done_at, 20)

    async def test_runtime_change_on_a_fast_link_restores_grid_sensors_within_three_polls(self):
        grid_at, done_at = await self._runtime_firmware_change(FAST_LINK)
        self.assertLessEqual(grid_at, 3)
        self.assertLessEqual(done_at, 20)

    async def test_startup_on_a_slow_link_restores_grid_sensors_within_forty_polls(self):
        grid_at, _done_at = await self._startup_after_firmware_change(SLOW_LINK, until_grid=True)
        self.assertLessEqual(grid_at, 40)

    async def test_runtime_change_on_a_slow_link_restores_grid_sensors_within_forty_polls(self):
        grid_at, _done_at = await self._runtime_firmware_change(SLOW_LINK, until_grid=True)
        self.assertLessEqual(grid_at, 40)


if __name__ == "__main__":
    unittest.main()
