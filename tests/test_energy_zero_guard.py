"""Regression tests for protected energy zero-bounce handling."""

from __future__ import annotations

import ast
import unittest
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from types import MethodType, SimpleNamespace
from unittest.mock import Mock


SOURCE_PATH = (
    Path(__file__).resolve().parents[1]
    / "custom_components"
    / "sigen"
    / "sensor.py"
)
STATIC_SENSOR_PATH = SOURCE_PATH.with_name("static_sensor.py")


def _source_tree() -> ast.Module:
    return ast.parse(SOURCE_PATH.read_text(encoding="utf-8"))


def _assigned_string_set(tree: ast.Module, name: str) -> set[str]:
    assignment = next(
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == name for target in node.targets)
    )
    module = ast.fix_missing_locations(ast.Module(body=[assignment], type_ignores=[]))
    namespace: dict[str, object] = {}
    exec(compile(module, SOURCE_PATH, "exec"), namespace)
    values = namespace[name]
    assert all(isinstance(value, str) for value in values)
    return set(values)


def _assigned_float(tree: ast.Module, name: str) -> float:
    assignment = next(
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == name for target in node.targets)
    )
    return float(ast.literal_eval(assignment.value))


def _static_energy_state_classes() -> dict[str, str]:
    """Return the state class of every energy sensor read from registers."""
    tree = ast.parse(STATIC_SENSOR_PATH.read_text(encoding="utf-8"))
    state_classes: dict[str, str] = {}
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "SigenergySensorEntityDescription"
        ):
            continue
        keywords = {keyword.arg: keyword.value for keyword in node.keywords}
        device_class = keywords.get("device_class")
        state_class = keywords.get("state_class")
        if (
            isinstance(device_class, ast.Attribute)
            and device_class.attr == "ENERGY"
            and isinstance(state_class, ast.Attribute)
        ):
            state_classes[keywords["key"].value] = state_class.attr
    return state_classes


def _guard_for(
    key: str, *, last: Decimal | None, near_reset: bool, clock: list[float] | None = None
):
    """Load the guard in isolation so these tests do not require Home Assistant."""
    tree = _source_tree()
    sensor_class = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "SigenergySensor"
    )
    guard = next(
        node
        for node in sensor_class.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "_apply_energy_zero_guard"
    )
    module = ast.fix_missing_locations(ast.Module(body=[guard], type_ignores=[]))
    namespace = {
        "Any": object,
        "Decimal": Decimal,
        "InvalidOperation": ArithmeticError,
        "_LOGGER": Mock(),
        "_PROTECTED_DAILY_ENERGY_KEYS": _assigned_string_set(
            tree, "_PROTECTED_DAILY_ENERGY_KEYS"
        ),
        "_PROTECTED_LIFETIME_ENERGY_KEYS": _assigned_string_set(
            tree, "_PROTECTED_LIFETIME_ENERGY_KEYS"
        ),
        "dt_util": SimpleNamespace(now=lambda: datetime(2026, 9, 3, 12, 0)),
        "monotonic": lambda: (clock or [0.0])[0],
        "_LIFETIME_ZERO_CONFIRM_SECONDS": _assigned_float(
            tree, "_LIFETIME_ZERO_CONFIRM_SECONDS"
        ),
    }
    exec(compile(module, SOURCE_PATH, "exec"), namespace)

    sensor = SimpleNamespace(
        entity_description=SimpleNamespace(key=key),
        entity_id=f"sensor.{key}",
        _last_valid_daily_energy_value=last,
        _last_valid_daily_energy_date=datetime(2026, 9, 3).date(),
        _is_near_daily_reset=lambda: near_reset,
        _lifetime_zero_since=None,
        _lifetime_reading_fresh=True,
    )
    return MethodType(namespace["_apply_energy_zero_guard"], sensor), sensor


_POLL_METHODS = (
    "_apply_energy_zero_guard",
    "_get_raw_value",
    "_restart_lifetime_zero_confirmation_if_missing",
)


def _polled_sensor(key: str, device_type: str, clock: list[float]):
    """Load the guard with the poll-side methods, still without Home Assistant."""
    tree = _source_tree()
    sensor_class = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "SigenergySensor"
    )
    methods = [
        node
        for node in sensor_class.body
        if isinstance(node, ast.FunctionDef) and node.name in _POLL_METHODS
    ]
    module = ast.fix_missing_locations(ast.Module(body=methods, type_ignores=[]))
    namespace = {
        "Any": object,
        "Decimal": Decimal,
        "InvalidOperation": ArithmeticError,
        "_LOGGER": Mock(),
        "_PROTECTED_DAILY_ENERGY_KEYS": _assigned_string_set(
            tree, "_PROTECTED_DAILY_ENERGY_KEYS"
        ),
        "_PROTECTED_LIFETIME_ENERGY_KEYS": _assigned_string_set(
            tree, "_PROTECTED_LIFETIME_ENERGY_KEYS"
        ),
        "dt_util": SimpleNamespace(now=lambda: datetime(2026, 9, 3, 12, 0)),
        "monotonic": lambda: clock[0],
        "_LIFETIME_ZERO_CONFIRM_SECONDS": _assigned_float(
            tree, "_LIFETIME_ZERO_CONFIRM_SECONDS"
        ),
        "DEVICE_TYPE_PLANT": "plant",
        "DEVICE_TYPE_INVERTER": "inverter",
        "DEVICE_TYPE_AC_CHARGER": "ac_charger",
        "DEVICE_TYPE_DC_CHARGER": "dc_charger",
    }
    exec(compile(module, SOURCE_PATH, "exec"), namespace)

    sensor = SimpleNamespace(
        entity_description=SimpleNamespace(key=key),
        entity_id=f"sensor.{key}",
        coordinator=SimpleNamespace(last_update_success=True, data=None),
        _device_type=device_type,
        _device_name="Device",
        _last_valid_daily_energy_value=None,
        _last_valid_daily_energy_date=datetime(2026, 9, 3).date(),
        _is_near_daily_reset=lambda: False,
        _lifetime_zero_since=None,
        _lifetime_reading_fresh=True,
    )
    for name in _POLL_METHODS:
        setattr(sensor, name, MethodType(namespace[name], sensor))

    def poll(data: dict | None, *, success: bool = True):
        """Run one coordinator update the way the entity handles it."""
        sensor.coordinator.last_update_success = success
        sensor.coordinator.data = data
        sensor._restart_lifetime_zero_confirmation_if_missing()
        if not success:
            return None  # Unavailable entities are not evaluated.
        return sensor._apply_energy_zero_guard(sensor._get_raw_value())

    return sensor, poll


class TestEnergyZeroGuard(unittest.TestCase):
    """Ensure lifetime and daily energy counters keep distinct reset rules."""

    def test_dc_charger_total_is_protected_as_lifetime_energy(self) -> None:
        tree = _source_tree()

        self.assertIn(
            "dc_charger_total_charging_capacity",
            _assigned_string_set(tree, "_PROTECTED_LIFETIME_ENERGY_KEYS"),
        )
        self.assertNotIn(
            "dc_charger_total_charging_capacity",
            _assigned_string_set(tree, "_PROTECTED_DAILY_ENERGY_KEYS"),
        )

    def test_lifetime_counters_are_total_increasing_and_protected(self) -> None:
        """A meter replacement is a reset; a transient zero is not (#549, #414)."""
        state_classes = _static_energy_state_classes()
        lifetime = _assigned_string_set(_source_tree(), "_PROTECTED_LIFETIME_ENERGY_KEYS")

        for key in (
            "plant_accumulated_pv_energy",
            "plant_accumulated_battery_charge_energy",
            "plant_accumulated_battery_discharge_energy",
            "plant_accumulated_grid_import_energy",
            "plant_accumulated_grid_export_energy",
            "plant_smart_load_24_total_consumption",
            "inverter_accumulated_pv_energy",
        ):
            self.assertEqual("TOTAL_INCREASING", state_classes[key], key)
        self.assertEqual(
            {
                key
                for key, state_class in state_classes.items()
                if state_class == "TOTAL_INCREASING" and "daily" not in key
            },
            lifetime,
        )

    def test_lifetime_zero_after_positive_is_suppressed(self) -> None:
        guard, sensor = _guard_for(
            "dc_charger_total_charging_capacity",
            last=Decimal("121.56"),
            near_reset=False,
        )

        self.assertIsNone(guard(0))
        self.assertEqual(Decimal("121.56"), sensor._last_valid_daily_energy_value)

    def test_startup_lifetime_zero_is_held_until_confirmed(self) -> None:
        """A zero right after a restart is not a meter reset yet (#550 review)."""
        clock = [1000.0]
        guard, sensor = _guard_for(
            "plant_accumulated_pv_energy", last=None, near_reset=False, clock=clock
        )

        self.assertIsNone(guard(0))
        clock[0] += 299.0
        self.assertIsNone(guard(0))
        clock[0] += 1.0
        self.assertEqual(0, guard(0))
        clock[0] += 30.0
        self.assertEqual(0, guard(0))
        self.assertIsNone(sensor._last_valid_daily_energy_value)

    def test_startup_zero_then_old_total_never_publishes_zero(self) -> None:
        clock = [1000.0]
        guard, sensor = _guard_for(
            "plant_accumulated_grid_import_energy", last=None, near_reset=False, clock=clock
        )

        self.assertIsNone(guard(0))
        clock[0] += 60.0
        self.assertEqual(Decimal("4210.5"), guard(Decimal("4210.5")))
        self.assertIsNone(sensor._lifetime_zero_since)
        clock[0] += 600.0
        self.assertIsNone(guard(0))

    def test_missing_reading_restarts_zero_confirmation(self) -> None:
        """Zero, missed poll, zero, old total never publishes zero (#552 review)."""
        key = "plant_accumulated_grid_import_energy"
        clock = [1000.0]
        sensor, poll = _polled_sensor(key, "plant", clock)

        self.assertIsNone(poll({"plant": {key: 0}}))
        clock[0] += 60.0
        self.assertIsNone(poll({"plant": {}}))
        self.assertIsNone(sensor._lifetime_zero_since)
        clock[0] += 360.0
        self.assertIsNone(poll({"plant": {key: 0}}))
        clock[0] += 60.0
        self.assertEqual(Decimal("4210.5"), poll({"plant": {key: Decimal("4210.5")}}))

    def test_failed_update_restarts_zero_confirmation(self) -> None:
        key = "inverter_accumulated_pv_energy"
        clock = [1000.0]
        data = {"inverters": {"Device": {key: 0}}}
        sensor, poll = _polled_sensor(key, "inverter", clock)

        self.assertIsNone(poll(data))
        clock[0] += 60.0
        poll(data, success=False)
        self.assertIsNone(sensor._lifetime_zero_since)
        clock[0] += 360.0
        self.assertIsNone(poll(data))

    def test_held_charger_value_restarts_zero_confirmation(self) -> None:
        """A held value is a missed read, so it does not confirm a zero."""
        key = "ac_charger_total_energy_consumed"
        clock = [1000.0]
        sensor, poll = _polled_sensor(key, "ac_charger", clock)

        self.assertIsNone(poll({"ac_chargers": {"Device": {key: 0}}}))
        clock[0] += 360.0
        held = {"ac_chargers": {"Device": {}}, "_ac_charger_held": {"Device": {key: 0}}}
        self.assertIsNone(poll(held))
        self.assertEqual(0, sensor._get_raw_value())
        self.assertIsNone(sensor._lifetime_zero_since)

    def test_early_publication_does_not_restart_charger_confirmation(self) -> None:
        """A charger read still running at early publication is not a miss."""
        key = "ac_charger_total_energy_consumed"
        clock = [1000.0]
        sensor, poll = _polled_sensor(key, "ac_charger", clock)

        for _ in range(5):
            self.assertIsNone(poll({"ac_chargers": {"Device": {key: 0}}}))
            clock[0] += 2.0
            early = {
                "ac_chargers": {"Device": {}},
                "_ac_charger_held": {"Device": {key: 0}},
                "_ac_chargers_waiting": ["Device"],
            }
            self.assertIsNone(poll(early))
            self.assertEqual(1000.0, sensor._lifetime_zero_since)
            clock[0] += 58.0
        self.assertEqual(0, poll({"ac_chargers": {"Device": {key: 0}}}))

    def test_held_zero_at_early_publication_does_not_complete_confirmation(self) -> None:
        """Only the finished read can publish a confirmed zero (#552 review)."""
        key = "ac_charger_total_energy_consumed"
        clock = [1000.0]
        sensor, poll = _polled_sensor(key, "ac_charger", clock)
        early = {
            "ac_chargers": {"Device": {}},
            "_ac_charger_held": {"Device": {key: 0}},
            "_ac_chargers_waiting": ["Device"],
        }

        for _ in range(5):
            self.assertIsNone(poll({"ac_chargers": {"Device": {key: 0}}}))
            clock[0] += 60.0
        self.assertIsNone(poll(early))
        self.assertEqual(1000.0, sensor._lifetime_zero_since)
        clock[0] += 2.0
        self.assertEqual(
            Decimal("812.4"), poll({"ac_chargers": {"Device": {key: Decimal("812.4")}}})
        )

    def test_failed_update_after_early_publication_restarts_confirmation(self) -> None:
        """Early data left in place by a failed update does not skip the restart."""
        key = "ac_charger_total_energy_consumed"
        clock = [1000.0]
        sensor, poll = _polled_sensor(key, "ac_charger", clock)

        self.assertIsNone(poll({"ac_chargers": {"Device": {key: 0}}}))
        clock[0] += 60.0
        early = {"ac_chargers": {"Device": {}}, "_ac_chargers_waiting": ["Device"]}
        poll(early, success=False)
        self.assertIsNone(sensor._lifetime_zero_since)

    def test_zero_seen_on_every_poll_is_published_after_confirmation(self) -> None:
        key = "plant_accumulated_grid_import_energy"
        clock = [1000.0]
        _, poll = _polled_sensor(key, "plant", clock)

        for _ in range(5):
            self.assertIsNone(poll({"plant": {key: 0}}))
            clock[0] += 60.0
        self.assertEqual(0, poll({"plant": {key: 0}}))

    def test_daily_zero_is_not_held_after_startup(self) -> None:
        guard, _ = _guard_for("plant_daily_pv_energy", last=None, near_reset=False)

        self.assertEqual(0, guard(0))

    def test_lifetime_zero_is_suppressed_near_midnight(self) -> None:
        guard, _ = _guard_for(
            "dc_charger_total_charging_capacity",
            last=Decimal("121.56"),
            near_reset=True,
        )

        self.assertIsNone(guard(0))

    def test_daily_zero_is_accepted_near_midnight(self) -> None:
        guard, sensor = _guard_for(
            "plant_daily_pv_energy",
            last=Decimal("15.2"),
            near_reset=True,
        )

        self.assertEqual(0, guard(0))
        self.assertEqual(Decimal(0), sensor._last_valid_daily_energy_value)

    def test_positive_lifetime_value_passes_through_and_is_remembered(self) -> None:
        guard, sensor = _guard_for(
            "dc_charger_total_charging_capacity",
            last=None,
            near_reset=False,
        )

        self.assertEqual(121.56, guard(121.56))
        self.assertEqual(Decimal("121.56"), sensor._last_valid_daily_energy_value)


if __name__ == "__main__":
    unittest.main()
