"""Local command admission; handoff deliberately precedes opaque broker I/O."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter, deque
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

_LOGGER = logging.getLogger(__name__)

#: AC chargers lose single replies (#450). A charger write waits as long as its
#: reads do, at least this long, instead of the link's 20 s, so it doesn't
#: hold the shared connection while other commands expire.
CHARGER_WRITE_MIN_WAIT = 2.0
#: How long a lost charger write may keep asking for its readback.
CHARGER_READBACK_WINDOW = 7.0
#: Outcomes where the device has the written value.
ACKNOWLEDGED_OUTCOMES = frozenset(
    {"acknowledged", "confirmed_by_readback", "confirmed_by_state",
     "acknowledged_after_resend", "confirmed_after_resend"})

#: Start (0) and stop (1) are write-only, so a lost one is confirmed from the
#: charger's state in its next polls instead (#450).
CHARGER_START_STOP = "ac_charger_start_stop"
CHARGER_STATE = "ac_charger_system_state"
CHARGER_POWER = "ac_charger_charging_power"
#: ACChargerSystemState.C2.
CHARGER_CHARGING = 5
#: kW; below this the charger is taken as not charging.
CHARGER_POWER_THRESHOLD = 0.1
#: Testers saw the power reach 0 within 7-9 s of a stop, and rise 36-42 s
#: after a start.
CHARGER_STOP_WINDOW = 15.0
CHARGER_START_WINDOW = 60.0
#: Every start/stop records the charger's state in the polls after it, so
#: the windows above can be checked against real chargers.
CHARGER_TRACE_WINDOW = 60.0
CHARGER_TRACE_POLLS = 30
#: With no poll for this long, the check reads the charger's state itself,
#: so a long scan interval cannot run out the window.
CHARGER_STATE_INTERVAL = 2.0


def charger_reached(value, state, power) -> bool | None:
    """Whether a charger in `state` at `power` kW did what start/stop asked.

    None when the readings that arrived cannot tell.
    """
    charging = (state == CHARGER_CHARGING
                or (power is not None and power >= CHARGER_POWER_THRESHOLD))
    if state is None or power is None:
        # One reading can show charging, but only both show not charging.
        if not charging:
            return None
        return value == 0
    return charging if value == 0 else not charging


class CommandRejected(Exception):
    """Local command rejection, translated by the hub into an HA service error."""

    def __init__(self, message, key="command_invalidated"):
        super().__init__(message)
        self.translation_key = key


@dataclass
class Command:
    caller: asyncio.Task
    deadline: float
    phase: str = "local"
    worker: asyncio.Task | None = None
    refresh: Any = None
    refresh_requested: bool = False
    detached: bool = False
    on_handoff: Any = None
    generation: int | None = None
    acknowledged_at: float | None = None

    def request_refresh(self):
        if self.refresh is not None and not self.refresh_requested:
            self.refresh_requested = True
            self.refresh()


CURRENT_COMMAND: ContextVar[Command | None] = ContextVar("sigen_command", default=None)


class WriteAdmission:
    """Endpoint-local ownership, independent of service caller lifetime."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.local: set[asyncio.Task] = set()
        self.pending: set[asyncio.Task] = set()
        self.waiting = 0
        self.last_warning = float('-inf')
        self.counts = Counter()
        self.history = deque(maxlen=20)
        # Handoffs per (group, register), so a lost write never resends over
        # a newer command for the same register.
        self.handoffs: Counter = Counter()
        # Callbacks for each group's completed polls, by id(group).
        self.observers: dict[int, set] = {}
        self.last_seen: dict[int, dict] = {}

    def observe(self, group, values) -> None:
        """Pass a group's completed poll to the commands waiting on it."""
        if values.get(CHARGER_STATE) is not None:
            self.last_seen[id(group)] = {"state": values.get(CHARGER_STATE),
                                         "power": values.get(CHARGER_POWER)}
        for callback in tuple(self.observers.get(id(group), ())):
            callback(values)

    def _add_observer(self, group, callback) -> None:
        self.observers.setdefault(id(group), set()).add(callback)

    def _remove_observer(self, group, callback) -> None:
        callbacks = self.observers.get(id(group))
        if callbacks is not None:
            callbacks.discard(callback)
            if not callbacks:
                del self.observers[id(group)]

    @contextmanager
    def _observing(self, group, callback):
        self._add_observer(group, callback)
        try:
            yield
        finally:
            self._remove_observer(group, callback)

    def _start_trace(self, group) -> dict:
        """Record the charger's state and power in the polls after a start/stop."""
        trace = {"before": self.last_seen.get(id(group)), "polls": []}
        started = time.monotonic()

        def record(values):
            after = time.monotonic() - started
            if after > CHARGER_TRACE_WINDOW or len(trace["polls"]) >= CHARGER_TRACE_POLLS:
                self._remove_observer(group, record)
                return
            trace["polls"].append({"after_seconds": round(after, 1),
                                   "state": values.get(CHARGER_STATE),
                                   "power": values.get(CHARGER_POWER)})
        self._add_observer(group, record)
        return trace

    async def _charger_watch(self, group, replies, value, is_current):
        """Watch the charger's state after a lost start/stop.

        Uses the group's polls, and reads the state itself when no poll came
        for a while. True once a reading shows the charger did it, False if
        readings showed it didn't within the window, None if none could tell
        or the command was retired.
        """
        window = CHARGER_START_WINDOW if value == 0 else CHARGER_STOP_WINDOW
        seen: asyncio.Queue = asyncio.Queue()
        deadline = time.monotonic() + window
        observed = False
        with self._observing(group, seen.put_nowait):
            while (remaining := deadline - time.monotonic()) > 0:
                if not is_current():
                    return None
                try:
                    async with asyncio.timeout(min(remaining, CHARGER_STATE_INTERVAL)):
                        values = await seen.get()
                except TimeoutError:
                    values = await self._read_charger_state(group, replies, is_current)
                if not is_current():
                    return None
                reached = charger_reached(
                    value, values.get(CHARGER_STATE), values.get(CHARGER_POWER))
                if reached is None:
                    continue
                observed = True
                if reached:
                    return True
        return False if observed else None

    async def _read_charger_state(self, group, replies, is_current) -> dict:
        """Read the charger's state and power directly; {} without a reply.

        A field the charger does not support is left out, so the other one
        can still tell.
        """
        from modbus_connection import ModbusError, ModbusTimeoutError
        component = next((c for c in group._readable.values()
                          if CHARGER_STATE in c.declared_fields), None)
        if component is None:
            return {}
        fields = {name: component.resolved_fields[name] for name in (CHARGER_STATE, CHARGER_POWER)
                  if name in component.resolved_fields and group.is_supported(name) is not False}
        if not fields:
            return {}
        start = min(f.address for f in fields.values())
        count = max(f.address + f.count for f in fields.values()) - start
        unit = component.modbus_unit
        read = (unit.read_input_registers if component.register_space == "input"
                else unit.read_holding_registers)
        async with self.lock:
            if not is_current():
                return {}
            connected = unit.connected
            wait = max(replies.wait, CHARGER_WRITE_MIN_WAIT) if connected else None
            replies.requests += 1
            sent = time.perf_counter()
            try:
                async with asyncio.timeout(wait):
                    words = list(await read(start, count))
            except (TimeoutError, ModbusTimeoutError):
                replies.timeouts += 1
                return {}
            except ModbusError:
                # A lost link or a refused read: the polls may still tell.
                return {}
            replies.record_reply(time.perf_counter() - sent if connected else None)
        return {name: f.field.decode(words[f.address - start:f.address - start + f.count])
                for name, f in fields.items()}

    async def _charger_write(self, replies, component, register, value, track=None) -> bool:
        """Write once with the charger's short wait; False if no reply came.

        `track` makes the group's polls wait for the request while it is on
        the wire, but not for the checks after it.
        """
        from modbus_connection import ModbusTimeoutError
        unit = component.modbus_unit
        connected = unit.connected
        # A new connection's setup is not part of the charger's reply.
        wait = max(replies.wait, CHARGER_WRITE_MIN_WAIT) if connected else None
        replies.write_requests += 1
        sent = time.perf_counter()
        from modbus_connection.exceptions import ModbusExceptionError
        request = asyncio.ensure_future(component.write(register, value))
        if track is not None:
            track(request)
        try:
            # Shutdown may cancel this command; a request already on the wire
            # finishes, and shutdown waits for it through `track`.
            async with asyncio.timeout(wait):
                await asyncio.shield(request)
        except TimeoutError:
            request.cancel()
            replies.write_timeouts += 1
            return False
        except ModbusTimeoutError:
            replies.write_timeouts += 1
            return False
        except ModbusExceptionError as ex:
            if ex.exception_code not in (5, 6):
                ex.sigen_write_rejected = True
            raise
        replies.record_reply(time.perf_counter() - sent if connected else None)
        return True

    async def _async_charger_command(self, replies, component, register, value,
                                     readable, is_newest, may_resend, release,
                                     watch=None, track=None):
        """Run one AC charger write; return its outcome and any error to raise.

        Called holding the lock. A missed reply doesn't recycle the shared link:
        it says nothing about the other devices on it. A readable register is
        read back, and written once more if it still has the old value. A
        start/stop with a `watch` is checked against the charger's next polls
        the same way.
        """
        from modbus_connection import ModbusTimeoutError
        if await self._charger_write(replies, component, register, value, track):
            return "acknowledged", None
        lost = ModbusTimeoutError(f"No reply from the AC charger to the write of {register}")
        if not readable and watch is None:
            return "outcome_unknown", lost
        if not readable:
            return await self._async_confirm_by_state(
                replies, component, register, value, lost, watch, is_newest,
                may_resend, release, track)
        release()

        def is_current():
            # Retired by a newer command, an identity change or shutdown.
            return is_newest() and may_resend()
        match = await self._charger_readback(replies, component, register, value, is_current)
        if match:
            replies.confirmed_by_readback += 1
            _LOGGER.info("AC charger applied %s without replying; confirmed by reading it back", register)
            return "confirmed_by_readback", None
        if match is None:
            return "outcome_unknown", lost
        async with self.lock:
            # Identity changes and shutdown retire a command; so does a newer
            # one for the same register.
            if not is_newest() or not may_resend():
                return "outcome_unknown", lost
            _LOGGER.info("AC charger kept its old %s after a lost write; sending it once more", register)
            if await self._charger_write(replies, component, register, value, track):
                # A normal reply is the same success as for a first write.
                replies.confirmed_after_resend += 1
                return "acknowledged_after_resend", None
        match = await self._charger_readback(replies, component, register, value, is_current)
        if match:
            replies.confirmed_after_resend += 1
            return "confirmed_after_resend", None
        if match is None:
            return "outcome_unknown_after_resend", CommandRejected(
                "The AC charger answered neither write; its value could not be read back",
                "command_unknown_after_resend")
        replies.not_applied += 1
        _LOGGER.warning("AC charger did not apply %s, also after sending it a second time", register)
        return "not_applied", CommandRejected(
            "The AC charger did not apply the write", "command_not_applied")

    async def _async_confirm_by_state(self, replies, component, register, value, lost,
                                      watch, is_newest, may_resend, release, track):
        """Confirm a lost start/stop from the charger's polls; resend it once."""
        action = "start" if value == 0 else "stop"
        release()
        reached = await watch()
        if reached:
            replies.confirmed_by_state += 1
            _LOGGER.info("AC charger did %s without replying; confirmed by its state", action)
            return "confirmed_by_state", None
        if reached is None:
            return "outcome_unknown", lost
        async with self.lock:
            if not is_newest() or not may_resend():
                return "outcome_unknown", lost
            _LOGGER.info("AC charger did not %s after a lost command; sending it once more", action)
            answered = await self._charger_write(replies, component, register, value, track)
            if answered:
                replies.confirmed_after_resend += 1
                return "acknowledged_after_resend", None
        reached = await watch()
        if reached:
            replies.confirmed_after_resend += 1
            return "confirmed_after_resend", None
        if reached is None:
            return "outcome_unknown_after_resend", CommandRejected(
                "The AC charger answered neither command; its state could not be read",
                "charger_state_unknown_after_resend")
        replies.not_applied += 1
        if value == 0:
            _LOGGER.warning("AC charger did not start charging, also after a second start; "
                            "the car may have declined to charge")
            return "not_applied", CommandRejected(
                "The AC charger did not start charging", "charger_start_not_applied")
        _LOGGER.warning("AC charger kept charging, also after a second stop")
        return "not_applied", CommandRejected(
            "The AC charger kept charging", "charger_stop_not_applied")

    async def _charger_readback(self, replies, component, register, value, is_current):
        """Read a lost write's register: True/False for match, None if unknown.

        The lock is taken per attempt, so queued commands and reads go first.
        """
        from modbus_connection import ModbusTimeoutError
        resolved = component.resolved_fields.get(register)
        unit = component.modbus_unit
        read = (unit.read_input_registers if component.register_space == "input"
                else unit.read_holding_registers)
        expected = resolved.field.encode(value)
        deadline = time.monotonic() + CHARGER_READBACK_WINDOW
        while True:
            async with self.lock:
                if not is_current():
                    return None
                connected = unit.connected
                wait = max(replies.wait, CHARGER_WRITE_MIN_WAIT) if connected else None
                replies.requests += 1
                sent = time.perf_counter()
                try:
                    async with asyncio.timeout(wait):
                        words = await read(resolved.address, resolved.count)
                except (TimeoutError, ModbusTimeoutError):
                    replies.timeouts += 1
                    if time.monotonic() >= deadline:
                        return None
                    continue
                replies.record_reply(time.perf_counter() - sent if connected else None)
                if not is_current():
                    return None
                return list(words) == list(expected)

    async def async_drain(self):
        while pending := {t for t in self.pending if not t.done()}:
            await asyncio.wait(pending)

    async def write(self, group, component, register, value):
        ctx = CURRENT_COMMAND.get() or Command(
            asyncio.current_task(), asyncio.get_running_loop().time() + 10)
        if self.waiting >= 16:
            self.counts["rejected_queue_full"] += 1
            raise CommandRejected("Sigenergy command queue is full; write was not sent", "command_queue_full")
        self.waiting += 1
        self.counts["admitted"] += 1
        epoch = getattr(group, "_command_epoch", 0)

        started = False

        async def run():
            nonlocal started
            started = True
            acquired = handed = False

            def release():
                """Let queued work use the link while a lost write is checked."""
                nonlocal acquired
                if acquired:
                    acquired = False
                    self.lock.release()

            task = asyncio.current_task()
            outcome = "not_sent"
            handed_off_at = None
            trace = None
            try:
                try:
                    async with asyncio.timeout_at(ctx.deadline):
                        await self.lock.acquire()
                        acquired = True
                except TimeoutError as ex:
                    outcome = "expired_not_sent"
                    raise CommandRejected("Sigenergy write expired before handoff; not sent", "command_expired") from ex
                if ctx.caller.cancelling():
                    raise asyncio.CancelledError
                if asyncio.get_running_loop().time() >= ctx.deadline:
                    outcome = "expired_not_sent"
                    raise CommandRejected("Sigenergy write expired before handoff; not sent", "command_expired")
                if (epoch != getattr(group, "_command_epoch", 0)
                        or not group._write_allowed()
                        or group.is_supported(register) is False):
                    raise CommandRejected("Sigenergy write invalidated before handoff; not sent")
                ctx.phase = "handed_off"
                handed = True
                self.waiting -= 1
                if ctx.on_handoff is not None:
                    ctx.on_handoff()
                self.pending.add(task)
                group._pending_requests.add(task)
                group._on_write()
                outcome = "outcome_unknown"
                handed_off_at = datetime.now(timezone.utc).isoformat()
                replies = getattr(group, "_charger_replies", None)
                if replies is not None:
                    key = (id(group), register)
                    self.handoffs[key] += 1
                    mine = self.handoffs[key]
                    readable = any(component is c for c in group._readable.values())

                    def is_newest():
                        return self.handoffs[key] == mine

                    def may_resend():
                        return (epoch == getattr(group, "_command_epoch", 0)
                                and group._write_allowed()
                                and group.is_supported(register) is not False)
                    watch = None
                    if (register == CHARGER_START_STOP and value in (0, 1)
                            and group.is_supported(CHARGER_STATE) is not False
                            and any(CHARGER_STATE in c.declared_fields
                                    for c in group._readable.values())):
                        trace = self._start_trace(group)

                        def watch():
                            return self._charger_watch(
                                group, replies, value, lambda: is_newest() and may_resend())

                    # Polls wait for each charger request on the wire, not for
                    # this whole command: its checks wait for polls.
                    self.pending.discard(task)
                    group._pending_requests.discard(task)

                    def track(request):
                        self.pending.add(request)
                        group._pending_requests.add(request)

                        def untrack(done):
                            self.pending.discard(done)
                            group._pending_requests.discard(done)
                            if not done.cancelled():
                                done.exception()
                        request.add_done_callback(untrack)
                    try:
                        outcome, error = await self._async_charger_command(
                            replies, component, register, value, readable,
                            is_newest, may_resend, release, watch, track)
                    except Exception as ex:
                        if getattr(ex, "sigen_write_rejected", False):
                            outcome = "device_rejected"
                        raise
                    if error is not None:
                        raise error
                    ctx.phase = "acknowledged"
                    ctx.acknowledged_at = asyncio.get_running_loop().time()
                    return
                try:
                    await component.write(register, value)
                except Exception as ex:
                    from modbus_connection import ModbusTimeoutError
                    from modbus_connection.exceptions import ModbusExceptionError
                    if isinstance(ex, ModbusExceptionError) and ex.exception_code not in (5, 6):
                        outcome = "device_rejected"
                    if isinstance(ex, ModbusTimeoutError) and group._endpoint_poll is not None:
                        await group._endpoint_poll.async_recycle_locked(component.modbus_unit)
                    raise
                ctx.phase = "acknowledged"
                ctx.acknowledged_at = asyncio.get_running_loop().time()
                outcome = "acknowledged"
            except asyncio.CancelledError:
                if not handed:
                    outcome = "cancelled_not_sent"
                raise
            finally:
                if not handed:
                    self.waiting -= 1
                else:
                    group._on_write()
                self.pending.discard(task)
                group._pending_requests.discard(task)
                if acquired:
                    self.lock.release()
                if (outcome in ("outcome_unknown", "outcome_unknown_after_resend")
                        and time.monotonic() - self.last_warning >= 30):
                    self.last_warning = time.monotonic()
                    if outcome == "outcome_unknown":
                        _LOGGER.warning("Write to %s has unknown outcome; no automatic retry", register)
                    else:
                        _LOGGER.warning("Write to %s has unknown outcome after one resend", register)
                self.counts[outcome] += 1
                entry = {"register": register, "outcome": outcome,
                         "handed_off_at": handed_off_at,
                         "completed_at": datetime.now(timezone.utc).isoformat()}
                if trace is not None:
                    # Filled in by the polls after the command.
                    entry["charger_state"] = trace
                self.history.append(entry)
                if outcome in ACKNOWLEDGED_OUTCOMES and (ctx.detached or ctx.caller.cancelling()):
                    ctx.request_refresh()

        task = asyncio.create_task(run(), name=f"Sigenergy write {register}")
        ctx.worker = task
        self.local.add(task)

        def done(t):
            if not started:
                self.waiting -= 1
                self.counts["cancelled_not_sent"] += 1
            if ctx.worker is t:
                ctx.worker = None
            self.local.discard(t)
            if not t.cancelled():
                t.exception()

        task.add_done_callback(done)
        try:
            await asyncio.wait({task})
            return task.result()
        except asyncio.CancelledError:
            ctx.detached = True
            if ctx.phase == "local":
                task.cancel()
            elif ctx.phase == "acknowledged":
                ctx.request_refresh()
            raise
