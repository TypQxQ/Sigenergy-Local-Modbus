"""Select coherent, unit-aware restore values for local PV energy integrators."""
from __future__ import annotations

from dataclasses import dataclass
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal, DecimalException, InvalidOperation
import logging
from time import monotonic
from threading import Lock
from typing import Any


_LOGGER = logging.getLogger(__name__)

ENERGY_TO_KWH = {
    "mWh": Decimal("0.000001"), "Wh": Decimal("0.001"),
    "kWh": Decimal("1"), "MWh": Decimal("1000"),
    "GWh": Decimal("1000000"), "TWh": Decimal("1000000000"),
}


def _number(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return number if number.is_finite() and number >= 0 else None


def energy_in_kwh(value: Any, unit: str | None) -> Decimal | None:
    """Interpret a persisted value in its own unit, never today's display unit."""
    number = _number(value)
    factor = ENERGY_TO_KWH.get(unit) if isinstance(unit, str) else None
    if number is None or factor is None:
        return None
    try:
        return number * factor
    except DecimalException:
        return None


@dataclass(frozen=True)
class EnergySample:
    value: Decimal
    updated: datetime
    source: str


@dataclass(frozen=True)
class RecorderRestore:
    sample: EnergySample | None
    # The counter has recorded energy, even if no sample could be read from it.
    # Rows that only say unknown or unavailable are not recorded energy.
    has_history: bool
    queue_wait: float | None = None
    query_time: float | None = None
    latest_state_rejection: dict[str, Any] | None = None


class RecorderJobProgress:
    """Worker-owned measurements, safely sampled by the HA event loop.

    No entity/HA references are retained. A late worker can finish after unload
    without updating another entity's status or calling back into a stopped HA.
    """

    def __init__(self, queued_at: float) -> None:
        self._lock = Lock()
        self._queued_at = queued_at
        self._started_at: float | None = None
        self._finished_at: float | None = None
        self._cancelled_at: float | None = None
        self._error_type: str | None = None
        self._rejection: dict[str, Any] | None = None

    def started(self, at: float) -> None:
        with self._lock:
            self._started_at = at

    def finished(self, at: float, error_type: str | None = None) -> None:
        with self._lock:
            self._finished_at = at
            self._error_type = error_type

    def rejected_latest(self, rejection: dict[str, Any]) -> None:
        with self._lock:
            self._rejection = deepcopy(rejection)

    def future_cancelled(self, at: float) -> None:
        with self._lock:
            self._cancelled_at = at

    def diagnostics(self, now: float) -> dict[str, Any]:
        with self._lock:
            started, finished = self._started_at, self._finished_at
            end = (finished if finished is not None else
                   self._cancelled_at if started is None and self._cancelled_at is not None else now)
            queue_end = started if started is not None else end
            query_elapsed = max(0.0, end - started) if started is not None else None
            phase = ("failed" if self._error_type else "complete") if finished is not None else (
                "querying" if started is not None else
                "cancelled" if self._cancelled_at is not None else "queued")
            return {
                "recorder_job_phase": phase,
                "recorder_queue_wait": max(0.0, started - self._queued_at) if started is not None else None,
                "recorder_queue_elapsed": max(0.0, queue_end - self._queued_at),
                "recorder_query_time": query_elapsed if finished is not None else None,
                "recorder_query_elapsed": query_elapsed,
                "recorder_job_error_type": self._error_type,
                "recorder_future_cancelled": self._cancelled_at is not None,
                "recorder_latest_state_rejection": deepcopy(self._rejection),
            }


def _latest_state_rejection(state: Any, cutoff: datetime) -> dict[str, Any]:
    """Explain every rejecting condition without recording arbitrary state text."""
    reasons = []
    if state.last_updated >= cutoff:
        reasons.append("at_or_after_cutoff")
    number = _number(state.state)
    if state.state in ("unknown", "unavailable"):
        reasons.append(f"{state.state}_state")
    elif number is None:
        reasons.append("invalid_value")
    unit = state.attributes.get("unit_of_measurement")
    if not isinstance(unit, str) or unit not in ENERGY_TO_KWH:
        reasons.append("invalid_unit")
    elif number is not None and energy_in_kwh(state.state, unit) is None:
        reasons.append("invalid_value")
    return {
        "reasons": reasons, "latest_updated": state.last_updated.isoformat(),
        "cutoff": cutoff.isoformat(),
    }


def sample_from_state(state: Any) -> EnergySample | None:
    """Reject nonnumeric states and unknown units without substituting zero."""
    if state is None:
        return None
    value = energy_in_kwh(state.state, state.attributes.get("unit_of_measurement"))
    updated = state.last_updated
    if value is None or updated is None or updated.utcoffset() is None:
        return None
    return EnergySample(value, updated, "recorder")


def snapshot_sample(native_data: Any, state: Any) -> EnergySample | None:
    """Pair HA's native extra data with the numeric state's snapshot timestamp."""
    # An unavailable state's timestamp does not date its last valid native
    # value. Do not let it outrank newer numeric Recorder data.
    if state is None or _number(state.state) is None:
        _LOGGER.debug("PV restore snapshot rejected: missing or invalid numeric state")
        return None
    updated = state.last_updated
    if updated is None or updated.utcoffset() is None:
        _LOGGER.debug("PV restore snapshot rejected: missing timezone-aware timestamp")
        return None
    value = (energy_in_kwh(native_data.native_value, native_data.native_unit_of_measurement)
             if native_data is not None else None)
    if value is None:
        _LOGGER.debug("PV restore snapshot native value/unit unavailable; trying stored state")
        candidate = sample_from_state(state)
        value = candidate.value if candidate else None
    if value is None:
        _LOGGER.debug("PV restore snapshot rejected: invalid energy value or unit")
    return EnergySample(value, updated, "snapshot") if value is not None else None


def read_recorder_restore(hass, entity_id: str, cutoff: datetime,
                          snapshot: EnergySample | None,
                          queued_at: float | None = None,
                          progress: RecorderJobProgress | None = None) -> RecorderRestore:
    """Measure executor queue time separately from the history query itself."""
    started = monotonic()
    queue_wait = max(0.0, started - queued_at) if queued_at is not None else None
    if progress is not None:
        progress.started(started)
    try:
        result = _read_recorder_restore(hass, entity_id, cutoff, snapshot, progress)
    except Exception as error:
        finished = monotonic()
        if progress is not None:
            progress.finished(finished, type(error).__name__)
        _LOGGER.debug(
            "PV restore Recorder query failed for %s: queue_wait=%s s, query_time=%.3f s",
            entity_id, queue_wait, finished - started, exc_info=True,
        )
        raise
    finished = monotonic()
    query_time = finished - started
    if progress is not None:
        progress.finished(finished)
    _LOGGER.debug(
        "PV restore Recorder query completed for %s: queue_wait=%s s, "
        "query_time=%.3f s, has_history=%s, sample=%s",
        entity_id, queue_wait, query_time, result.has_history, result.sample,
    )
    return RecorderRestore(result.sample, result.has_history, queue_wait, query_time,
                           result.latest_state_rejection)


def _read_recorder_restore(hass, entity_id: str, cutoff: datetime,
                           snapshot: EnergySample | None,
                           progress: RecorderJobProgress | None = None) -> RecorderRestore:
    """Run in Recorder's executor; normally one indexed last-state query.

    Only a trailing unavailable/invalid record requires a bounded history read.
    Long-term statistics are read only when neither that nor the snapshot has a
    value: they are up to an hour old, but they are never purged.
    No post-start state is allowed to become this attempt's restore baseline.
    """
    from homeassistant.components.recorder.history import (
        get_last_state_changes, state_changes_during_period,
    )

    latest = get_last_state_changes(hass, 1, entity_id).get(entity_id, [])
    prior = [state for state in latest if state.last_updated < cutoff]
    for state in prior:
        if (candidate := sample_from_state(state)) is not None:
            return RecorderRestore(candidate, True)
    if not latest:
        _LOGGER.debug("PV restore Recorder has no history for %s", entity_id)
        if snapshot is not None:
            return RecorderRestore(None, False)
        return _read_statistics_restore(hass, entity_id, cutoff)

    rejection = _latest_state_rejection(latest[0], cutoff)
    if progress is not None:
        progress.rejected_latest(rejection)
    _LOGGER.debug(
        "PV restore Recorder latest state unusable for %s "
        "(reasons=%s, latest_updated=%s, cutoff=%s); searching bounded pre-start history",
        entity_id, rejection["reasons"], rejection["latest_updated"], rejection["cutoff"],
    )
    # Snapshots are normally minutes old. Without one, cover two recent days
    # for daily counters without scanning a lifetime of high-frequency states.
    start = snapshot.updated - timedelta(microseconds=1) if snapshot else cutoff - timedelta(days=2)
    states = state_changes_during_period(
        hass, start, cutoff, entity_id, no_attributes=False,
        include_start_time_state=False,
    ).get(entity_id, [])
    candidates = [candidate for state in states
                  if state.last_updated < cutoff
                  and (candidate := sample_from_state(state)) is not None]
    if not candidates and snapshot is None:
        # A counter that stands still writes no new rows, so its last number can
        # be older than the period above, or already purged.
        result = _read_statistics_restore(hass, entity_id, cutoff)
        return RecorderRestore(result.sample, result.has_history,
                               latest_state_rejection=rejection)
    return RecorderRestore(max(candidates, key=lambda item: item.updated, default=None),
                           bool(candidates), latest_state_rejection=rejection)


def _read_statistics_restore(hass, entity_id: str, cutoff: datetime) -> RecorderRestore:
    """Read the counter's last hourly value from long-term statistics."""
    from homeassistant.components.recorder.statistics import (
        get_last_statistics, get_metadata,
    )

    rows = get_last_statistics(hass, 1, entity_id, False, {"state"}).get(entity_id)
    if not rows:
        _LOGGER.debug("PV restore found no long-term statistics for %s", entity_id)
        return RecorderRestore(None, False)
    # Statistics keep their own unit, which can differ from the sensor's.
    metadata = get_metadata(hass, statistic_ids={entity_id}).get(entity_id)
    unit = metadata[1].get("unit_of_measurement") if metadata else None
    value = energy_in_kwh(rows[0].get("state"), unit)
    # The start of the hour also keeps yesterday's last hour out of today.
    start = datetime.fromtimestamp(rows[0]["start"], timezone.utc)
    if value is None or start >= cutoff:
        _LOGGER.debug("PV restore rejected long-term statistics for %s: "
                      "invalid value or unit, or not from before the start", entity_id)
        return RecorderRestore(None, True)
    return RecorderRestore(EnergySample(value, start, "statistics"), True)


def choose_restore(snapshot: EnergySample | None, recorder: RecorderRestore,
                   last_native: Decimal | None, cutoff: datetime, now: datetime,
                   daily: bool, *, entity_id: str | None = None) -> EnergySample:
    """Use the newest valid sample, with the snapshot winning an exact tie.

    ``last_native`` is the kWh value the counter held at the last shutdown. It has
    no reliable time when the sensor was unavailable then, so it can't outrank a
    recorded state or be used for a daily counter. It is exact, while statistics
    are hourly, so it goes before them.
    """
    label = entity_id or "<unknown>"
    _LOGGER.debug(
        "PV restore candidates for %s: snapshot=%s, recorder=%s, cutoff=%s, "
        "now=%s, daily=%s, last_native=%s, recorder_has_history=%s; values in kWh",
        label, snapshot, recorder.sample, cutoff.isoformat(), now.isoformat(),
        daily, last_native, recorder.has_history,
    )
    candidates = []
    for source, sample in (("recorder", recorder.sample), ("snapshot", snapshot)):
        if sample is None:
            _LOGGER.debug("PV restore rejected %s candidate for %s: missing or invalid sample",
                          source, label)
        elif sample.updated > cutoff:
            _LOGGER.debug("PV restore rejected %s candidate for %s: timestamp after startup cutoff",
                          source, label)
        else:
            candidates.append(sample)
    if (not daily and last_native is not None and snapshot is None
            and (not candidates or candidates[0].source == "statistics")):
        _LOGGER.debug("PV restore decision for %s: last_native, %s kWh; "
                      "no valid recorded state", label, last_native)
        return EnergySample(last_native, cutoff, "last_native")
    if not candidates:
        # A daily counter without a value from today correctly starts at zero,
        # but a snapshot dated after the startup means the clock has moved.
        if snapshot is not None or (recorder.has_history and not daily):
            _LOGGER.debug("PV restore decision for %s: no valid existing data; refusing zero",
                          label)
            raise ValueError("Existing PV energy has no valid restore sample")
        source = "new_day" if recorder.has_history else "new_sensor"
        _LOGGER.debug("PV restore decision for %s: %s, 0 kWh; no prior counter data",
                      label, source)
        return EnergySample(Decimal(0), now, source)
    sample = max(candidates, key=lambda item: (item.updated, item.source == "snapshot"))
    if daily and sample.updated.astimezone(now.tzinfo).date() < now.date():
        _LOGGER.debug(
            "PV restore decision for %s: new_day, 0 kWh; newest sample %s "
            "belongs to a previous local day (%s)", label, sample, now.tzinfo,
        )
        return EnergySample(Decimal(0), now, "new_day")
    reason = "only valid candidate"
    if len(candidates) > 1:
        reason = ("snapshot preferred at equal timestamp"
                  if candidates[0].updated == candidates[1].updated else "newest timestamp")
    _LOGGER.debug("PV restore decision for %s: %s, %s kWh, timestamp=%s; %s",
                  label, sample.source, sample.value, sample.updated.isoformat(), reason)
    return sample
