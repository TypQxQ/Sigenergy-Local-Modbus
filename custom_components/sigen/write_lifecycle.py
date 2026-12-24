"""Local command admission; handoff deliberately precedes opaque broker I/O."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter, deque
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
    {"acknowledged", "confirmed_by_readback", "acknowledged_after_resend",
     "confirmed_after_resend"})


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

    async def _charger_write(self, replies, component, register, value) -> bool:
        """Write once with the charger's short wait; False if no reply came."""
        from modbus_connection import ModbusTimeoutError
        unit = component.modbus_unit
        connected = unit.connected
        # A new connection's setup is not part of the charger's reply.
        wait = max(replies.wait, CHARGER_WRITE_MIN_WAIT) if connected else None
        replies.write_requests += 1
        sent = time.perf_counter()
        from modbus_connection.exceptions import ModbusExceptionError
        try:
            async with asyncio.timeout(wait):
                await component.write(register, value)
        except (TimeoutError, ModbusTimeoutError):
            replies.write_timeouts += 1
            return False
        except ModbusExceptionError as ex:
            if ex.exception_code not in (5, 6):
                ex.sigen_write_rejected = True
            raise
        replies.record_reply(time.perf_counter() - sent if connected else None)
        return True

    async def _async_charger_command(self, replies, component, register, value,
                                     readable, is_newest, may_resend, release):
        """Run one AC charger write; return its outcome and any error to raise.

        Called holding the lock. A missed reply doesn't recycle the shared link:
        it says nothing about the other devices on it. A readable register is
        read back, and written once more if it still has the old value.
        """
        from modbus_connection import ModbusTimeoutError
        if await self._charger_write(replies, component, register, value):
            return "acknowledged", None
        lost = ModbusTimeoutError(f"No reply from the AC charger to the write of {register}")
        if not readable:
            # Write-only, like start/stop: the next poll shows the charger's state.
            return "outcome_unknown", lost
        release()
        match = await self._charger_readback(replies, component, register, value, is_newest)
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
            if await self._charger_write(replies, component, register, value):
                # A normal reply is the same success as for a first write.
                replies.confirmed_after_resend += 1
                return "acknowledged_after_resend", None
        match = await self._charger_readback(replies, component, register, value, is_newest)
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

    async def _charger_readback(self, replies, component, register, value, is_newest):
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
                if not is_newest():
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

                    def may_resend():
                        return (epoch == getattr(group, "_command_epoch", 0)
                                and group._write_allowed()
                                and group.is_supported(register) is not False)
                    try:
                        outcome, error = await self._async_charger_command(
                            replies, component, register, value, readable,
                            lambda: self.handoffs[key] == mine, may_resend, release)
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
                self.history.append({"register": register, "outcome": outcome,
                                     "handed_off_at": handed_off_at,
                                     "completed_at": datetime.now(timezone.utc).isoformat()})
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
