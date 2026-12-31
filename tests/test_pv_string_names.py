"""sigen.set_pv_string_names: stored names become PV string default names."""
from __future__ import annotations

import __future__
import ast
from pathlib import Path
import sys
import types
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_sigen_components import _load_sigen_module

COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "sigen"
ENTRY = "entry1"
SERIAL = "SN-A"
OTHER = "SN-B"
LOADED = object()


def device_id(name):
    """The integration's generate_device_id for named devices."""
    return str(name).lower().replace(" ", "_")


class Device(SimpleNamespace):
    pass


class DeviceRegistry:
    """Just the device registry calls the action and entities make."""

    def __init__(self):
        self.devices = {}
        self.updates = []

    def add(self, inverter, pv_idx, name_by_user=None):
        identifier = ("sigen", f"{ENTRY}_{device_id(inverter)}_pv{pv_idx}")
        device = Device(id=f"dev-{inverter}-{pv_idx}", identifiers={identifier},
                        name=f"{inverter} PV{pv_idx}", name_by_user=name_by_user)
        self.devices[device.id] = device
        return device

    def async_get(self, device_id_):
        return self.devices.get(device_id_)

    def async_get_device_by_identifier(self, identifier, config_entry_id):
        # Only the lookup scoped to a config entry: async_get_device is
        # deprecated (HA 2026.12) and stops working in 2027.8.
        if config_entry_id != ENTRY:
            return None
        return next((d for d in self.devices.values() if identifier in d.identifiers), None)

    def async_update_device(self, device_id_, **changes):
        self.updates.append((device_id_, changes))
        for key, value in changes.items():
            setattr(self.devices[device_id_], key, value)


class Store:
    """In-memory stand-in for homeassistant.helpers.storage.Store."""

    saved: dict = {}

    def __init__(self, _hass, version, key):
        self.version, self.key = version, key
        self.saves = 0

    async def async_load(self):
        return Store.saved.get(self.key)

    async def async_save(self, data):
        self.saves += 1
        Store.saved[self.key] = data

    async def async_remove(self):
        Store.saved.pop(self.key, None)


def storage_modules():
    helpers = types.ModuleType("homeassistant.helpers")
    storage = types.ModuleType("homeassistant.helpers.storage")
    storage.Store = Store
    return {"homeassistant.helpers": helpers, "homeassistant.helpers.storage": storage}


class Error(Exception):
    def __init__(self, **kwargs):
        super().__init__(kwargs.get("translation_key"))
        self.kwargs = kwargs


class PlantTest(unittest.IsolatedAsyncioTestCase):
    """A loaded plant: inverter "Sigen Inverter" (two strings) and "Second" (one)."""

    async def asyncSetUp(self):
        self.mod = _load_sigen_module("pv_string_names")
        Store.saved = {}
        self.modules = patch.dict(sys.modules, storage_modules())
        self.modules.start()
        self.addCleanup(self.modules.stop)
        self.registry = DeviceRegistry()
        self.pv1 = self.registry.add("Sigen Inverter", 1)
        self.pv2 = self.registry.add("Sigen Inverter", 2)
        self.other = self.registry.add("Second", 1)
        self.coordinator = SimpleNamespace(
            data={"inverters": {
                "Sigen Inverter": {"inverter_serial_number": f" {SERIAL} ",
                                   "inverter_pv_string_count": 2},
                "Second": {"inverter_serial_number": OTHER, "inverter_pv_string_count": 1},
            }},
            hub=SimpleNamespace(inverter_connections={"Sigen Inverter": {}, "Second": {}}),
        )
        await self.load()

    async def load(self):
        """Set up (or restart) the entry: load the stored names."""
        self.names = await self.mod.PVStringNames.async_load(object(), ENTRY)
        self.store = self.names._store
        self.entry = SimpleNamespace(domain="sigen", state=LOADED, title="Plant")
        self.hass = SimpleNamespace(
            config_entries=SimpleNamespace(
                async_get_entry=lambda entry_id: self.entry if entry_id == ENTRY else None),
            data={"sigen": {ENTRY: {"coordinator": self.coordinator,
                                    "pv_string_names": self.names}}},
        )

    async def call(self, names, previous=None, entry_id=ENTRY):
        data = {"config_entry_id": entry_id, "names": names}
        if previous is not None:
            data["previous_names"] = previous
        await self.mod.async_apply_pv_string_names(
            self.hass, data, self.registry, device_id, LOADED, Error)


class TestSetPVStringNames(PlantTest):
    async def test_set_names_as_default_name_with_string_keys_or_integers(self):
        await self.call({SERIAL: {"1": "Rear roof", 2: " Garage "}})
        self.assertEqual("Sigen Inverter PV Rear roof", self.pv1.name)
        self.assertEqual("Sigen Inverter PV Garage", self.pv2.name)
        self.assertIsNone(self.pv1.name_by_user)
        self.assertEqual("Second PV1", self.other.name)
        self.assertEqual({"names": {SERIAL: {"1": "Rear roof", "2": "Garage"}}},
                         Store.saved["sigen.pv_string_names.entry1"])

    async def test_leading_pv_word_is_not_doubled_in_the_device_name(self):
        await self.call({SERIAL: {1: "PV North", 2: "pv-2"}, OTHER: {1: "PVC roof"}})
        self.assertEqual("Sigen Inverter PV North", self.pv1.name)
        self.assertEqual("Sigen Inverter PV 2", self.pv2.name)
        self.assertEqual("Second PV PVC roof", self.other.name)
        # The supplied name itself is stored as given.
        self.assertEqual({SERIAL: {1: "PV North", 2: "pv-2"}, OTHER: {1: "PVC roof"}},
                         self.names.names)

    def test_a_bare_pv_name_is_kept(self):
        self.assertEqual("Sigen Inverter PV PV", self.mod.pv_string_device_name(
            "Sigen Inverter", 1, "PV"))
        self.assertEqual("Sigen Inverter PV1", self.mod.pv_string_device_name(
            "Sigen Inverter", 1, None))

    async def test_same_name_on_two_inverters_keeps_each_inverter_in_the_name(self):
        await self.call({SERIAL: {1: "North"}, OTHER: {1: "North"}})
        self.assertEqual("Sigen Inverter PV North", self.pv1.name)
        self.assertEqual("Second PV North", self.other.name)

    async def test_replace_resets_strings_left_out_and_leaves_other_inverters(self):
        await self.call({SERIAL: {"1": "Rear roof", "2": "Garage"}, OTHER: {"1": "Shed"}})
        await self.call({SERIAL: {"2": "Carport"}})
        self.assertEqual("Sigen Inverter PV1", self.pv1.name)
        self.assertEqual("Sigen Inverter PV Carport", self.pv2.name)
        self.assertEqual("Second PV Shed", self.other.name)
        self.assertEqual({SERIAL: {2: "Carport"}, OTHER: {1: "Shed"}}, self.names.names)

    async def test_empty_map_and_blank_names_restore_the_default_names(self):
        await self.call({SERIAL: {"1": "Rear roof", "2": "Garage"}, OTHER: {"1": "Shed"}})
        await self.call({SERIAL: {"1": "  ", "2": None}, OTHER: {}})
        self.assertEqual(["Sigen Inverter PV1", "Sigen Inverter PV2", "Second PV1"],
                         [self.pv1.name, self.pv2.name, self.other.name])
        self.assertEqual({}, self.names.names)
        self.assertEqual({"names": {}}, Store.saved["sigen.pv_string_names.entry1"])

    async def test_unchanged_call_writes_neither_storage_nor_registry(self):
        await self.call({SERIAL: {"1": "Rear roof"}}, previous={SERIAL: {"1": "Rear roof"}})
        saves, updates = self.store.saves, len(self.registry.updates)
        for _ in range(3):
            await self.call({SERIAL: {1: "Rear roof"}})
            await self.call({SERIAL: {"1": "Rear roof"}}, previous={SERIAL: {"1": "Rear roof"}})
        self.assertEqual(saves, self.store.saves)
        self.assertEqual(updates, len(self.registry.updates))

    async def test_names_survive_a_restart_and_setup_applies_them(self):
        await self.call({SERIAL: {"1": "Rear roof"}})
        self.pv1.name = "Sigen Inverter PV1"  # DeviceInfo default before entities apply names
        await self.load()
        self.assertEqual({SERIAL: {1: "Rear roof"}}, self.names.names)
        inverters = self.mod.known_inverters(self.coordinator.data,
                                             self.coordinator.hub.inverter_connections)
        self.mod.apply_to_devices(self.registry, ENTRY, inverters, self.names.names, device_id)
        self.assertEqual("Sigen Inverter PV Rear roof", self.pv1.name)
        self.assertEqual("Sigen Inverter PV2", self.pv2.name)
        updates = len(self.registry.updates)
        self.mod.apply_to_devices(self.registry, ENTRY, inverters, self.names.names, device_id)
        self.assertEqual(updates, len(self.registry.updates))

    async def test_user_name_wins_and_is_kept(self):
        self.pv1.name_by_user = "My own name"
        await self.call({SERIAL: {"1": "Rear roof"}}, previous={SERIAL: {"1": "Old add-on name"}})
        self.assertEqual("Sigen Inverter PV Rear roof", self.pv1.name)
        self.assertEqual("My own name", self.pv1.name_by_user)

    async def test_handover_clears_only_the_matching_user_name_in_the_same_call(self):
        self.pv1.name_by_user = "Rear roof"
        self.pv2.name_by_user = "Renamed by user"
        self.other.name_by_user = "Shed"
        await self.call({SERIAL: {"1": "Rear roof", "2": "Garage"}},
                        previous={SERIAL: {"1": "Rear roof", "2": "Garage"}, OTHER: {"1": "Shed"}})
        self.assertEqual(("Sigen Inverter PV Rear roof", None), (self.pv1.name, self.pv1.name_by_user))
        self.assertEqual(("Sigen Inverter PV Garage", "Renamed by user"), (self.pv2.name, self.pv2.name_by_user))
        # A handover for an inverter not in names clears only the user name.
        self.assertEqual(("Second PV1", None), (self.other.name, self.other.name_by_user))
        self.assertEqual(1, sum(1 for device_id_, changes in self.registry.updates
                                if device_id_ == self.pv1.id))

    async def test_unknown_serials_and_strings_are_ignored_with_a_debug_log(self):
        with self.assertLogs("sigen.pv_string_names", level="DEBUG") as logs:
            await self.call({"UNKNOWN": {"1": "Nowhere"}, SERIAL: {"3": "No string", "x": "Bad",
                                                                  "0": "Zero", "1": "Rear roof"}})
        self.assertEqual({SERIAL: {1: "Rear roof"}}, self.names.names)
        self.assertEqual("Sigen Inverter PV Rear roof", self.pv1.name)
        text = "\n".join(logs.output)
        self.assertIn("UNKNOWN", text)
        self.assertIn("PV string 3", text)

    async def test_unread_string_count_keeps_the_stored_names(self):
        await self.call({SERIAL: {"1": "Rear roof", "2": "Garage"}})
        del self.coordinator.data["inverters"]["Sigen Inverter"]["inverter_pv_string_count"]
        await self.call({SERIAL: {"1": "Rear roof", "2": "Garage"}})
        self.assertEqual({SERIAL: {1: "Rear roof", 2: "Garage"}}, self.names.names)
        self.assertEqual(("Sigen Inverter PV Rear roof", "Sigen Inverter PV Garage"), (self.pv1.name, self.pv2.name))

    async def test_invalid_entry_raises_service_validation_error(self):
        cases = {
            "missing": ("config_entry_not_found", "nope"),
            "other domain": ("config_entry_not_found", ENTRY),
            "not loaded": ("config_entry_not_loaded", ENTRY),
            "no runtime data": ("config_entry_not_loaded", ENTRY),
        }
        for case, (key, entry_id) in cases.items():
            with self.subTest(case=case):
                await self.load()
                if case == "other domain":
                    self.entry.domain = "other"
                elif case == "not loaded":
                    self.entry.state = object()
                elif case == "no runtime data":
                    self.hass.data["sigen"].pop(ENTRY)
                with self.assertRaises(Error) as raised:
                    await self.call({SERIAL: {"1": "Rear roof"}}, entry_id=entry_id)
                self.assertEqual("sigen", raised.exception.kwargs["translation_domain"])
                self.assertEqual(key, raised.exception.kwargs["translation_key"])
        self.assertEqual([], self.registry.updates)
        self.assertEqual({}, Store.saved)

    async def test_wrong_shape_raises_service_validation_error(self):
        for names in ([], {SERIAL: ["Rear roof"]}, {SERIAL: "Rear roof"}):
            with self.subTest(names=names), self.assertRaises(Error) as raised:
                await self.call(names)
            self.assertEqual("invalid_pv_string_names", raised.exception.kwargs["translation_key"])

    async def test_removed_entry_deletes_its_store(self):
        await self.call({SERIAL: {"1": "Rear roof"}})
        self.assertIn("sigen.pv_string_names.entry1", Store.saved)
        await self.mod.async_remove_store(object(), ENTRY)
        self.assertEqual({}, Store.saved)


def entity_scope(entity_registry, device_registry):
    """Load SigenergyEntity with stubs for the HA parts it touches."""
    mod = _load_sigen_module("pv_string_names")

    class CoordinatorEntity:
        hass = None
        platform = None
        registry_entry = None

        def __init__(self, coordinator):
            self.coordinator = coordinator

        async def async_added_to_hass(self):
            self.base_added = True

        @property
        def extra_state_attributes(self):
            return getattr(self, "_attr_extra_state_attributes", None)

    scope = {
        "CoordinatorEntity": CoordinatorEntity, "callback": lambda f: f, "DeviceInfo": dict,
        "async_get_entity_registry": lambda _hass: entity_registry,
        "apply_to_device": mod.apply_to_device,
        "pv_string_device_name": mod.pv_string_device_name,
        "ATTR_PV_STRING_NAME": mod.ATTR_PV_STRING_NAME,
        "DOMAIN": "sigen",
        "dr": SimpleNamespace(async_get=lambda _hass: device_registry),
    }
    common = ast.parse((COMPONENT / "common.py").read_text(encoding="utf-8"))
    nodes = [n for n in common.body if isinstance(n, ast.FunctionDef)
             and n.name in {"generate_unique_entity_id", "generate_device_id"}]
    tree = ast.parse((COMPONENT / "sigen_entity.py").read_text(encoding="utf-8"))
    nodes += [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "SigenergyEntity"]
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "sigen_entity.py", "exec",
                 flags=__future__.annotations.compiler_flag), scope)
    return mod, scope["SigenergyEntity"]


class EntityRegistry:
    def __init__(self):
        self.registered = set()

    def async_get_entity_id(self, domain, platform, unique_id):
        return f"{domain}.x" if (domain, platform, unique_id) in self.registered else None


class TestPVStringEntities(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.entities = EntityRegistry()
        self.devices = DeviceRegistry()
        self.device = self.devices.add("Sigen Inverter", 1)
        self.mod, self.cls = entity_scope(self.entities, self.devices)
        self.names = self.mod.PVStringNames(None, {})
        self.coordinator = SimpleNamespace(
            pv_string_names=self.names,
            data={"inverters": {"Sigen Inverter": {"inverter_serial_number": SERIAL}}},
            hub=SimpleNamespace(config_entry=SimpleNamespace(entry_id=ENTRY)),
        )

    def entity(self, pv_idx=1):
        description = SimpleNamespace(key="pv_power", translation_key=None, name="Power")
        info = {"identifiers": {("sigen", f"{ENTRY}_sigen_inverter_pv{pv_idx}")},
                "name": f"Sigen Inverter PV{pv_idx}", "model": "PV String"}
        entity = self.cls(self.coordinator, description, f"Sigen Inverter PV{pv_idx} Power",
                          "inverter", device_id="sigen_inverter_pv1", device_name="Sigen Inverter",
                          device_info=info, pv_string_idx=pv_idx)
        entity.hass = object()
        entity.platform = SimpleNamespace(domain="sensor", platform_name="sigen")
        return entity

    def test_without_any_call_device_info_is_unchanged(self):
        entity = self.entity()
        self.entities.registered.add(("sensor", "sigen", entity._attr_unique_id))
        self.assertIs(entity._attr_device_info, entity.device_info)

    def test_new_entity_gets_pv_based_name_so_its_id_stays_pv_based(self):
        self.names.names = {SERIAL: {1: "Rear roof"}}
        entity = self.entity()
        unique_id = entity._attr_unique_id
        # Not registered yet: HA derives the new entity ID from this device name.
        self.assertEqual("Sigen Inverter PV1", entity.device_info["name"])
        self.entities.registered.add(("sensor", "sigen", unique_id))
        self.assertEqual("Sigen Inverter PV Rear roof", entity.device_info["name"])
        self.assertEqual({("sigen", f"{ENTRY}_sigen_inverter_pv1")},
                         entity.device_info["identifiers"])
        self.assertEqual(unique_id, self.entity()._attr_unique_id)
        self.assertNotIn("rear", unique_id.lower())
        self.assertIn("pv1", unique_id.lower())

    async def test_added_entity_applies_the_supplied_name_once(self):
        self.names.names = {SERIAL: {1: "Rear roof"}}
        entity = self.entity()
        entity.registry_entry = SimpleNamespace(device_id=self.device.id)
        await entity.async_added_to_hass()
        await entity.async_added_to_hass()
        self.assertTrue(entity.base_added)
        self.assertEqual("Sigen Inverter PV Rear roof", self.device.name)
        self.assertEqual(1, len(self.devices.updates))

    def test_supplied_name_is_an_unrecorded_attribute(self):
        entity = self.entity()
        self.assertIsNone(entity.extra_state_attributes)
        entity._attr_extra_state_attributes = {"other": 1}
        self.assertEqual({"other": 1}, entity.extra_state_attributes)
        self.names.names = {SERIAL: {1: "PV North"}}
        self.assertEqual({"other": 1, "pv_string_name": "PV North"},
                         entity.extra_state_attributes)
        self.assertIsNone(self.entity(pv_idx=2).extra_state_attributes)
        self.assertIn("pv_string_name", self.cls._unrecorded_attributes)

    def test_renamed_device_still_exposes_the_supplied_name(self):
        self.names.names = {SERIAL: {1: "North"}}
        self.device.name_by_user = "Roof, north side"
        self.assertEqual({"pv_string_name": "North"}, self.entity().extra_state_attributes)

    def test_entities_outside_pv_strings_get_no_name_attribute(self):
        self.names.names = {SERIAL: {1: "North"}}
        entity = self.entity()
        entity._pv_string_idx = None
        self.assertIsNone(entity.extra_state_attributes)

    async def test_other_entities_never_touch_device_names(self):
        self.names.names = {SERIAL: {1: "Rear roof"}}
        entity = self.entity()
        entity._pv_string_idx = None
        entity.registry_entry = SimpleNamespace(device_id=self.device.id)
        await entity.async_added_to_hass()
        self.assertIs(entity._attr_device_info, entity.device_info)
        self.assertEqual([], self.devices.updates)


class TestRegistration(unittest.TestCase):
    def test_action_is_registered_in_async_setup_and_store_removed_with_entry(self):
        tree = ast.parse((COMPONENT / "__init__.py").read_text(encoding="utf-8"))
        functions = {n.name: n for n in tree.body if isinstance(n, ast.AsyncFunctionDef)}
        setup = ast.unparse(functions["async_setup"])
        self.assertIn("hass.services.async_register", setup)
        self.assertIn("SERVICE_SET_PV_STRING_NAMES", setup)
        self.assertIn("async_remove_pv_string_names", ast.unparse(functions["async_remove_entry"]))
        # The add-on calls hourly: the action must never reload the entry.
        self.assertNotIn("reload", (COMPONENT / "pv_string_names.py").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
