"""Quick, bounded retries for AC charger reads on a shared Modbus link (#450)."""
from __future__ import annotations

import asyncio
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from modbus_connection import ModbusConnectionError, ModbusTcpParams, ModbusTimeoutError
from modbus_connection.mock import MockModbusConnection
from modbus_connection.model import Component, gauge
from modbus_connection.tmodbus import ModbusConnection as TmodbusConnection

from test_modbus_hub import _ConfigEntry, _load_sigen_module


class Charger(Component):
    register_space = "input"
    first = gauge(100, 1.0)
    last = gauge(200, 1.0)


class Plant(Component):
    register_space = "input"
    power = gauge(300, 1.0)


class Commands(Component):
    register_space = "holding"
    limit = gauge(400, 1.0, writable=True)


class ChargerParameters(Component):
    register_space = "holding"
    current = gauge(500, 1.0, writable=True)


class TestLearnedWait(TestCase):
    def setUp(self):
        self.modbus = _load_sigen_module("modbus")
        self.replies = self.modbus._ChargerReplies()

    def learn(self, latency, samples=10):
        for _ in range(samples):
            self.replies.record_reply(latency)

    def test_starts_cautiously_until_enough_replies_are_measured(self):
        self.assertEqual(5.0, self.replies.wait)
        self.learn(0.04, 9)
        self.assertEqual(5.0, self.replies.wait)
        self.learn(0.04, 1)
        self.assertEqual(1.5, self.replies.wait)

    def test_wait_is_one_and_a_half_times_the_longest_reply_within_limits(self):
        for longest, expected in ((0.9, 1.5), (2.0, 3.0), (4.0, 6.0), (19.0, 20.0)):
            with self.subTest(longest=longest):
                self.setUp()
                self.learn(0.04)
                self.replies.record_reply(longest)
                self.assertAlmostEqual(expected, self.replies.wait)

    def test_old_slow_replies_are_forgotten(self):
        self.replies.record_reply(4.0)
        self.learn(0.04, 200)
        self.assertEqual(1.5, self.replies.wait)

    def test_silence_lengthens_the_wait_then_starts_over(self):
        self.learn(0.04)
        waits = []
        for update in range(6):
            self.replies.record_silence(update)
            waits.append(self.replies.wait)
        self.assertEqual([3.0, 6.0, 12.0, 20.0, 1.5, 3.0], waits)

    def test_a_reply_returns_to_the_measured_wait(self):
        self.learn(0.04)
        self.replies.record_silence(1)
        self.replies.record_reply(None)
        self.assertEqual(1.5, self.replies.wait)
        self.replies.record_silence(2)
        self.replies.record_reply(2.0)
        self.assertEqual(3.0, self.replies.wait)

    def test_diagnostics_report_the_wait_and_reply_times(self):
        self.learn(0.04)
        self.assertEqual({
            "requests": 0, "timeouts": 0, "recovered_reads": 0, "failed_reads": 0,
            "reply_wait_seconds": 1.5,
            "write_requests": 0, "write_timeouts": 0, "confirmed_by_readback": 0,
            "confirmed_after_resend": 0, "not_applied": 0, "write_reply_wait_seconds": 2.0,
            "reply_latency_seconds": {"samples": 10, "p50": 0.04, "p90": 0.04, "max": 0.04},
        }, self.replies.diagnostics())


class RetryCase(IsolatedAsyncioTestCase):
    """Millisecond waits; the order of events is what matters."""

    def setUp(self):
        self.modbus = _load_sigen_module("modbus")
        self.devices = _load_sigen_module("sigen_devices")
        for name, value in (("_CHARGER_MIN_WAIT", 0.05), ("_CHARGER_INITIAL_WAIT", 0.05),
                            ("_CHARGER_RETRY_WINDOW", 0.2)):
            patcher = patch.object(self.modbus, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def make_group(self, endpoint, unit, component, replies=None):
        group = self.devices._ComponentGroup({"readings": component(unit)}, {"commands": Commands(unit)})
        group.enable_incremental({}, lambda: None, "test")
        for field in group._readable["readings"].declared_fields:
            group._field_support["readings"][field] = True
        group._endpoint_poll = endpoint
        group._endpoint_writes = endpoint.writes
        group._charger_replies = replies
        group._identity_snapshot = lambda: {"fixture": "stable"}
        group._confirm_endpoint_identity = AsyncMock(return_value=True)
        return group


class TestChargerRetry(RetryCase):
    def setUp(self):
        super().setUp()
        self.endpoint = self.modbus._EndpointPoll(("10.12.0.9", 502), self.devices._EndpointWrites())
        self.connection = connection = MockModbusConnection()
        self.unit = connection.for_unit(2)
        self.plant_unit = connection.for_unit(247)
        self.plant_unit.load_raw({"input": {300: 7}})
        self.replies = self.modbus._ChargerReplies()
        self.charger = self.make_group(self.endpoint, self.unit, Charger, self.replies)
        self.plant = self.make_group(self.endpoint, self.plant_unit, Plant)
        groups = (self.charger, self.plant)

        def reset():
            for group in groups:
                group.reset_poll_progress(reason="write")
        for group in groups:
            group._on_write = reset
        self.events = []
        self.disconnect = AsyncMock()
        for patcher in (patch.object(self.unit, "disconnect", self.disconnect),
                        patch.object(self.plant_unit, "disconnect", self.disconnect)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.endpoint.begin_update()

    async def asyncSetUp(self):
        await self.connection.connect()

    def answer(self, *lost):
        """Serve charger reads, never answering the given request numbers."""
        async def read(address, count):
            self.events.append(address)
            if "all" in lost or len([e for e in self.events if isinstance(e, int)]) in lost:
                await asyncio.Event().wait()
            return [address // 100]
        return patch.object(self.unit, "read_input_registers", read)

    async def test_lost_request_is_repeated_without_reconnecting(self):
        with self.answer(1):
            self.assertEqual({"first": 1, "last": 2}, await self.charger.async_update())
        self.assertEqual([100, 100, 200], self.events)
        self.disconnect.assert_not_awaited()
        self.assertEqual("success", self.charger.poll_diagnostics()["status"])
        self.assertEqual((3, 1, 1, 0), (self.replies.requests, self.replies.timeouts,
                                        self.replies.recovered_reads, self.replies.failed_reads))
        self.assertFalse(self.endpoint.stopped)

    async def test_timeout_from_the_library_is_also_repeated(self):
        with patch.object(self.unit, "read_input_registers",
                          side_effect=[ModbusTimeoutError("no reply"), [1], [2]]):
            self.assertEqual({"first": 1, "last": 2}, await self.charger.async_update())

    async def test_silent_charger_is_given_up_once_per_update_and_held(self):
        await self.plant.async_update()
        with self.answer("all"):
            self.assertEqual({"first": None, "last": None}, await self.charger.async_update())
            self.assertGreaterEqual(len(self.events), 4)
            self.assertEqual({100}, set(self.events))
            self.disconnect.assert_not_awaited()
            # The shared link keeps serving the plant in the same update.
            self.assertFalse(self.endpoint.stopped)
            self.assertEqual({"power": 7}, await self.plant.async_update())
        # These two failure kinds are the ones the coordinator holds over.
        self.assertEqual(
            [("read", "ModbusTimeoutError"), ("skipped", "EndpointStopped")],
            [(b["stage"], b["error_type"]) for b in self.charger.poll_diagnostics()["failed_blocks"]])
        self.endpoint.begin_update()
        with self.answer():
            self.assertEqual({"first": 1, "last": 2}, await self.charger.async_update())

    async def test_link_without_any_reply_is_recycled(self):
        with self.answer("all"), self.assertLogs(self.modbus.__name__, "WARNING") as logs:
            await self.charger.async_update()
        self.disconnect.assert_awaited_once_with()
        self.assertEqual(1, self.endpoint.reconnects)
        self.assertIn("Recycling Modbus connection", logs.output[0])

    async def test_lost_connection_is_not_repeated(self):
        with patch.object(self.unit, "read_input_registers",
                          side_effect=ModbusConnectionError("gone")) as read:
            with self.assertRaises(ModbusConnectionError):
                await self.charger.async_update()
        self.assertEqual(1, read.await_count)

    async def test_waiting_write_goes_before_the_next_attempt(self):
        async def write(register, value):
            self.events.append("write")

        with self.answer(1), patch.object(self.plant._commands["commands"], "write", write):
            poll = asyncio.create_task(self.charger.async_update())
            while not self.events:
                await asyncio.sleep(0)
            await self.plant.async_write("limit", 4)
            # Readings taken before a write are discarded, so the round restarts.
            self.assertEqual({"first": 1, "last": 2}, await poll)
        self.assertEqual([100, "write", 100, 200], self.events)
        self.assertEqual("acknowledged", self.endpoint.writes.history[-1]["outcome"])

    async def test_other_reads_go_before_the_next_attempt(self):
        plant_read = self.plant_unit.read_input_registers

        async def read(address, count):
            self.events.append("plant")
            return await plant_read(address, count)

        with self.answer(1), patch.object(self.plant_unit, "read_input_registers", read):
            poll = asyncio.create_task(self.charger.async_update())
            while not self.events:
                await asyncio.sleep(0)
            await self.plant.async_update()
            await poll
        self.assertEqual([100, "plant", 100, 200], self.events)

    async def test_cancelled_update_stops_asking(self):
        with self.answer("all"):
            poll = asyncio.create_task(self.charger.async_update())
            while not self.events:
                await asyncio.sleep(0)
            poll.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await poll
            await asyncio.gather(*self.charger._pending_requests, return_exceptions=True)
        self.assertEqual([100], self.events)

    async def test_plant_reads_keep_the_long_wait(self):
        async def slow(address, count):
            await asyncio.sleep(0.15)
            return [7]
        with patch.object(self.plant_unit, "read_input_registers", slow):
            self.assertEqual({"power": 7}, await self.plant.async_update())
        self.assertEqual(0, self.endpoint.timeouts)

    async def test_connecting_does_not_count_as_a_reply_time(self):
        connected = [False]

        async def read(address, count):
            if not connected[0]:
                await asyncio.sleep(0.1)  # Longer than the charger's own wait.
                connected[0] = True
            return [address // 100]
        with (patch.object(type(self.unit), "connected", property(lambda _self: connected[0])),
              patch.object(self.unit, "read_input_registers", read)):
            self.assertEqual({"first": 1, "last": 2}, await self.charger.async_update())
        self.assertEqual((0, 1), (self.replies.timeouts, len(self.replies.latencies)))


class TestChargerWrites(RetryCase):
    """A lost charger write frees the link quickly and is checked by reading it back."""

    def setUp(self):
        super().setUp()
        import sys
        self.lifecycle = sys.modules[self.devices._EndpointWrites.__module__]
        for name, value in (("CHARGER_WRITE_MIN_WAIT", 0.05), ("CHARGER_READBACK_WINDOW", 0.2)):
            patcher = patch.object(self.lifecycle, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.endpoint = self.modbus._EndpointPoll(("10.12.0.9", 502), self.devices._EndpointWrites())
        self.connection = connection = MockModbusConnection()
        self.unit = connection.for_unit(2)
        self.unit.load_raw({"holding": {500: 10}})
        self.plant_unit = connection.for_unit(247)
        self.replies = self.modbus._ChargerReplies()
        for _ in range(10):
            self.replies.record_reply(0.001)
        self.charger = self.make_group(self.endpoint, self.unit, ChargerParameters, self.replies)
        self.plant = self.make_group(self.endpoint, self.plant_unit, Plant)
        self.events = []
        self.disconnect = AsyncMock()
        for patcher in (patch.object(self.unit, "disconnect", self.disconnect),
                        patch.object(self.plant_unit, "disconnect", self.disconnect)):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def asyncSetUp(self):
        await self.connection.connect()

    def charger_writes(self, *applied, reply=False):
        """Lose the reply to every charger write; apply only the listed attempts."""
        async def write(address, value):
            self.events.append(("write", value))
            attempt = len([e for e in self.events if e[0] == "write"])
            if attempt in applied:
                self.unit.holding[address] = value
            if not reply:
                await asyncio.Event().wait()
        return patch.object(self.unit, "write_register", write)

    def readbacks(self, silent=False, answered=None, during=None):
        """Serve readbacks; after `answered` of them, go silent."""
        read = self.unit.read_holding_registers

        async def readback(address, count):
            self.events.append(("read", address))
            if during is not None:
                during()
            reads = len([e for e in self.events if e[0] == "read"])
            if silent or (answered is not None and reads > answered):
                await asyncio.Event().wait()
            return await read(address, count)
        return patch.object(self.unit, "read_holding_registers", readback)

    def outcomes(self):
        return [row["outcome"] for row in self.endpoint.writes.history]

    async def test_applied_write_is_confirmed_by_reading_it_back(self):
        with self.charger_writes(1), self.readbacks():
            await self.charger.async_write("current", 16)
        self.assertEqual([("write", 16), ("read", 500)], self.events)
        self.assertEqual(["confirmed_by_readback"], self.outcomes())
        self.disconnect.assert_not_awaited()
        self.assertEqual((1, 1, 1), (self.replies.write_requests, self.replies.write_timeouts,
                                     self.replies.confirmed_by_readback))

    async def test_old_value_is_written_once_more(self):
        with self.charger_writes(2), self.readbacks():
            await self.charger.async_write("current", 16)
        self.assertEqual([("write", 16), ("read", 500), ("write", 16), ("read", 500)], self.events)
        self.assertEqual(["confirmed_after_resend"], self.outcomes())
        self.assertEqual(1, self.replies.confirmed_after_resend)

    async def test_answered_resend_counts_as_done_without_another_readback(self):
        async def write(address, value):
            self.events.append(("write", value))
            if len([e for e in self.events if e[0] == "write"]) == 1:
                await asyncio.Event().wait()
            self.unit.holding[address] = value
        with patch.object(self.unit, "write_register", write), self.readbacks():
            await self.charger.async_write("current", 16)
        self.assertEqual([("write", 16), ("read", 500), ("write", 16)], self.events)
        self.assertEqual(["acknowledged_after_resend"], self.outcomes())
        self.assertEqual(1, self.replies.confirmed_after_resend)

    async def test_value_kept_after_two_writes_fails_without_a_third(self):
        with self.charger_writes(), self.readbacks():
            with self.assertRaises(self.lifecycle.CommandRejected) as caught:
                await self.charger.async_write("current", 16)
        self.assertEqual("command_not_applied", caught.exception.translation_key)
        self.assertEqual(2, len([e for e in self.events if e[0] == "write"]))
        self.assertEqual(["not_applied"], self.outcomes())
        self.assertEqual(1, self.replies.not_applied)
        self.disconnect.assert_not_awaited()

    async def test_silent_readback_leaves_the_outcome_unknown(self):
        with self.charger_writes(1), self.readbacks(silent=True):
            with self.assertRaises(ModbusTimeoutError):
                await self.charger.async_write("current", 16)
        self.assertEqual(1, len([e for e in self.events if e[0] == "write"]))
        self.assertGreaterEqual(len([e for e in self.events if e[0] == "read"]), 2)
        self.assertEqual(["outcome_unknown"], self.outcomes())
        self.disconnect.assert_not_awaited()

    async def test_write_only_register_is_not_read_back(self):
        with self.charger_writes(1), self.readbacks():
            with self.assertRaises(ModbusTimeoutError):
                await self.charger.async_write("limit", 1)
        self.assertEqual([("write", 1)], self.events)
        self.assertEqual(["outcome_unknown"], self.outcomes())
        self.disconnect.assert_not_awaited()

    async def test_answered_write_is_not_read_back(self):
        with self.charger_writes(1, reply=True), self.readbacks():
            await self.charger.async_write("current", 16)
        self.assertEqual([("write", 16)], self.events)
        self.assertEqual(["acknowledged"], self.outcomes())
        self.assertEqual(11, len(self.replies.latencies))

    async def test_queued_command_goes_before_the_readback(self):
        async def plant_write(register, value):
            self.events.append(("plant", value))

        with (self.charger_writes(1), self.readbacks(),
              patch.object(self.plant._commands["commands"], "write", plant_write)):
            charger = asyncio.create_task(self.charger.async_write("current", 16))
            while not self.events:
                await asyncio.sleep(0)
            await self.plant.async_write("limit", 4)
            await charger
        self.assertEqual([("write", 16), ("plant", 4), ("read", 500)], self.events)
        self.assertEqual(["confirmed_by_readback", "acknowledged"],
                         sorted(self.outcomes(), key=lambda o: o != "confirmed_by_readback"))

    async def test_newer_command_for_the_register_is_never_overwritten(self):
        with self.charger_writes(), self.readbacks(silent=True):
            first = asyncio.create_task(self.charger.async_write("current", 16))
            while not self.events:
                await asyncio.sleep(0)
            second = asyncio.create_task(self.charger.async_write("current", 20))
            results = await asyncio.gather(first, second, return_exceptions=True)
        self.assertEqual([16, 20], [value for kind, value in self.events if kind == "write"])
        self.assertTrue(all(isinstance(r, ModbusTimeoutError) for r in results))

    async def test_silent_readback_after_resend_says_it_was_resent(self):
        with self.charger_writes(), self.readbacks(answered=1):
            with self.assertRaises(self.lifecycle.CommandRejected) as caught:
                await self.charger.async_write("current", 16)
        self.assertEqual("command_unknown_after_resend", caught.exception.translation_key)
        self.assertEqual(2, len([e for e in self.events if e[0] == "write"]))
        self.assertEqual(["outcome_unknown_after_resend"], self.outcomes())

    async def test_retired_command_is_not_resent(self):
        def retire():
            self.charger._command_epoch = getattr(self.charger, "_command_epoch", 0) + 1
        with self.charger_writes(), self.readbacks(during=retire):
            with self.assertRaises(ModbusTimeoutError):
                await self.charger.async_write("current", 16)
        self.assertEqual(1, len([e for e in self.events if e[0] == "write"]))
        self.assertEqual(["outcome_unknown"], self.outcomes())

    async def test_rejected_charger_write_is_recorded_as_rejected(self):
        from modbus_connection.exceptions import ModbusExceptionError
        with patch.object(self.unit, "write_register",
                          side_effect=ModbusExceptionError.from_code(2, "illegal address")):
            with self.assertRaises(ModbusExceptionError):
                await self.charger.async_write("current", 16)
        self.assertEqual(["device_rejected"], self.outcomes())
        self.disconnect.assert_not_awaited()

    async def test_plant_write_timeout_still_recycles_the_link(self):
        with patch.object(self.plant._commands["commands"], "write",
                          side_effect=ModbusTimeoutError("no reply")):
            with self.assertRaises(ModbusTimeoutError):
                await self.plant.async_write("limit", 4)
        self.disconnect.assert_awaited_once()
        self.assertEqual(0, self.replies.write_requests)


class TestRetryOverTCP(RetryCase):
    """Abandoned requests must leave the tmodbus backend, which HA uses, usable."""

    def setUp(self):
        super().setUp()
        # Real sockets need more room than the mock when the computer is busy.
        for name, value in (("_CHARGER_MIN_WAIT", 0.5), ("_CHARGER_INITIAL_WAIT", 0.5),
                            ("_CHARGER_RETRY_WINDOW", 5.0)):
            patcher = patch.object(self.modbus, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_tmodbus(self):
        await self.exercise(TmodbusConnection)

    async def exercise(self, connection_class):
        connections = 0
        requests = []
        handlers = set()

        def reply(header, body, value):
            payload = bytes((body[0], 2)) + value.to_bytes(2, "big")
            return header[:4] + (len(payload) + 1).to_bytes(2, "big") + header[6:7] + payload

        async def serve(reader, writer):
            nonlocal connections
            connections += 1
            handlers.add(asyncio.current_task())
            late = None
            try:
                while True:
                    header = await reader.readexactly(7)
                    body = await reader.readexactly(int.from_bytes(header[4:6], "big") - 1)
                    address = int.from_bytes(body[1:3], "big")
                    requests.append((header[6], address))
                    if len(requests) == 1:
                        continue  # Lost for good.
                    if len(requests) == 2:
                        late = reply(header, body, 99)  # Arrives during the next request.
                        continue
                    if late is not None:
                        writer.write(late)
                        late = None
                        await writer.drain()
                        await asyncio.sleep(0.01)
                    writer.write(reply(header, body, address // 100))
                    await writer.drain()
            except (asyncio.IncompleteReadError, ConnectionError):
                pass
            finally:
                writer.close()
                handlers.discard(asyncio.current_task())

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        connection = connection_class(ModbusTcpParams(host="127.0.0.1", port=port), timeout=5)
        endpoint = self.modbus._EndpointPoll(("127.0.0.1", port), self.devices._EndpointWrites())
        charger = self.make_group(endpoint, connection.for_unit(2), Charger, self.modbus._ChargerReplies())
        plant = self.make_group(endpoint, connection.for_unit(247), Plant)
        try:
            await connection.connect()
            endpoint.begin_update()
            self.assertEqual({"first": 1, "last": 2}, await charger.async_update())
            self.assertEqual({"power": 3}, await plant.async_update())
            self.assertEqual([(2, 100)] * 3 + [(2, 200), (247, 300)], requests)
            self.assertEqual((1, 0), (connections, endpoint.reconnects))
        finally:
            await connection.close()
            server.close()
            if handlers:
                await asyncio.gather(*handlers, return_exceptions=True)


class TestHubWiring(TestCase):
    def test_only_ac_chargers_get_quick_retries_and_reply_diagnostics(self):
        modbus = _load_sigen_module("modbus")
        connection = {"host": "10.12.0.9", "port": 502}
        hub = modbus.SigenergyModbusHub(object(), _ConfigEntry({
            "plant_connection": {**connection, "slave_id": 247},
            "inverter_connections": {"Inverter": {**connection, "slave_id": 1}},
            "ac_charger_connections": {
                "Wired": {**connection, "slave_id": 2},
                "Remote": {"host": "10.12.0.10", "port": 502, "slave_id": 1},
            },
        }))
        self.assertEqual(
            {"ac_charger"},
            {role for role, _info, group in hub._all_groups() if group._charger_replies is not None})
        replies = {row["endpoint"]["host"]: row["ac_charger_replies"]
                   for row in hub.poll_endpoint_diagnostics()}
        self.assertEqual({"10.12.0.9": ["Wired"], "10.12.0.10": ["Remote"]},
                         {host: list(rows) for host, rows in replies.items()})
        self.assertEqual(5.0, replies["10.12.0.9"]["Wired"]["reply_wait_seconds"])
