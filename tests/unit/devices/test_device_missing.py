import types
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sigenergy2mqtt.common import HybridInverter, ProtocolVersion
from sigenergy2mqtt.config import Config, _swap_active_config
from sigenergy2mqtt.devices import Device, DeviceRegistry, ModbusDevice
from sigenergy2mqtt.modbus import ModbusClient
from sigenergy2mqtt.sensors.base import (
    AlarmCombinedSensor,
    ObservableMixin,
    ReadableSensorMixin,
    Sensor,
    WriteableSensorMixin,
    WriteOnlySensor,
)

# --- Helper Classes ---


class DummyReadable(ReadableSensorMixin, Sensor):
    def __init__(self, unique_id, publishable=True, address=1, count=1):
        self.unique_id = unique_id
        self["unique_id"] = unique_id
        object.__setattr__(self, "unique_id", unique_id)
        object.__setattr__(self, "_publishable", publishable)
        object.__setattr__(self, "address", address)
        object.__setattr__(self, "count", count)
        object.__setattr__(self, "device_address", 1)
        object.__setattr__(self, "scan_interval", 10)
        object.__setattr__(self, "input_type", "holding")
        object.__setattr__(self, "_states", [])
        object.__setattr__(self, "derived_sensors", {})
        object.__setattr__(self, "sleeper_task", None)
        object.__setattr__(self, "debug_logging", False)
        object.__setattr__(self, "force_publish", False)

    async def _update_internal_state(self, **kwargs):
        return False

    def configure_mqtt_topics(self, device_id):
        self["state_topic"] = f"state/{device_id}/{self.unique_id}"
        return self["state_topic"]

    async def publish(self, mqtt_client, modbus_client=None, republish=False):
        return True

    def observable_topics(self):
        return []


class DummyWriteable(WriteableSensorMixin, Sensor):
    def __init__(self, unique_id, command_topic="cmd"):
        self.unique_id = unique_id
        self["unique_id"] = unique_id
        self["object_id"] = unique_id
        self["command_topic"] = command_topic
        object.__setattr__(self, "unique_id", unique_id)
        object.__setattr__(self, "debug_logging", False)
        object.__setattr__(self, "address", 1)
        object.__setattr__(self, "input_type", "holding")
        object.__setattr__(self, "protocol_version", ProtocolVersion.V1_8)
        object.__setattr__(self, "parent_device", None)
        object.__setattr__(self, "_publishable", True)

    async def set_value(self, client, userdata, message):
        pass

    def apply_sensor_overrides(self, registers):
        pass

    def configure_mqtt_topics(self, device_id):
        pass


class DummyWriteOnly(WriteOnlySensor):
    def __init__(self, unique_id):
        self.unique_id = unique_id
        self["unique_id"] = unique_id
        self["object_id"] = unique_id
        self["command_topic"] = f"cmd/{unique_id}"
        object.__setattr__(self, "unique_id", unique_id)
        object.__setattr__(self, "address", 1)
        object.__setattr__(self, "input_type", "holding")
        object.__setattr__(self, "protocol_version", ProtocolVersion.V1_8)
        object.__setattr__(self, "debug_logging", False)
        object.__setattr__(self, "_publishable", True)
        self._values = {"off": 0, "on": 1}

    async def set_value(self, client, userdata, message):
        pass

    def apply_sensor_overrides(self, registers):
        return None

    def configure_mqtt_topics(self, device_id):
        return ""


class DummyObservable(ObservableMixin, ReadableSensorMixin, Sensor):
    def __init__(self, unique_id, topic):
        self.unique_id = unique_id
        self["unique_id"] = unique_id
        self["object_id"] = unique_id
        self.topic = topic
        object.__setattr__(self, "unique_id", unique_id)
        object.__setattr__(self, "_publishable", False)
        object.__setattr__(self, "derived_sensors", {})
        object.__setattr__(self, "sleeper_task", None)
        object.__setattr__(self, "debug_logging", False)
        object.__setattr__(self, "scan_interval", 10)

    def observable_topics(self):
        return [self.topic]

    async def notify(self, modbus_client, mqtt_client, value, source, handler):
        pass

    async def _update_internal_state(self, **kwargs):
        return False

    def configure_mqtt_topics(self, device_id):
        return ""

    async def publish(self, mqtt_client, modbus_client=None, republish=False):
        return True


class ConcreteModbusDevice(ModbusDevice):
    pass


# --- Fixtures ---


@pytest.fixture
def mock_config():
    cfg = Config()
    mock_modbus = MagicMock()
    mock_modbus.registers = {}
    mock_modbus.disable_chunking = False
    mock_modbus.scan_interval.high = 60
    cfg.modbus = [mock_modbus]
    cfg.home_assistant.device_name_prefix = ""
    cfg.home_assistant.unique_id_prefix = "sigen"
    cfg.home_assistant.discovery_prefix = "homeassistant"
    cfg.home_assistant.enabled = True
    cfg.home_assistant.republish_discovery_interval = 60
    cfg.origin = {}
    cfg.persistent_state_path = "."

    with _swap_active_config(cfg):
        yield cfg
    DeviceRegistry._devices.clear()


@pytest.fixture
def device(mock_config):
    return Device("TestDev", 0, "uid_1", "mf", "model", ProtocolVersion.V1_8)


# --- Tests ---


@pytest.mark.asyncio
async def test_device_schedule(device):
    s1 = DummyReadable("s1", publishable=True, address=100)
    s2 = DummyReadable("s2", publishable=False, address=101)

    device._add_sensor(s1)
    device._add_sensor(s2)

    modbus = MagicMock()
    mqtt = MagicMock()

    s3 = DummyReadable("s3", publishable=False, address=200)
    device._add_sensor(s3)

    tasks = device.schedule(modbus, mqtt)

    # 1. Group (s1, s2) -> Task (because s1 is publishable)
    # 2. Group (s3) -> No Task
    # 3. Republish Discovery -> Task
    assert len(tasks) == 2
    for t in tasks:
        t.close()


def test_device_subscribe(device):
    handler = MagicMock()
    mqtt_client = MagicMock()

    writable = DummyWriteable("w1", command_topic="cmd/w1")
    device.all_sensors[writable.unique_id] = writable

    observable = DummyObservable("o1", topic="obs/o1")
    device.all_sensors[observable.unique_id] = observable

    device.subscribe(mqtt_client, handler)

    handler.register.assert_any_call(mqtt_client, "homeassistant/status", device.on_ha_state_change)
    handler.register.assert_any_call(mqtt_client, "cmd/w1", writable.set_value)

    # Observable callback needs to match. Device.subscribe passes sensor.notify
    handler.register.assert_any_call(mqtt_client, "obs/o1", observable.notify)


def test_child_device_does_not_handle_ha_status(device):
    """Only the top-level device handles HA status: its handler republishes its children too."""
    handler = MagicMock()
    mqtt_client = MagicMock()

    child = Device("Child", 0, "child_uid", "mf", "model", ProtocolVersion.V1_8)
    child._add_sensor(DummyReadable("s_child", publishable=True))
    device._add_child_device(child)
    grandchild = Device("Grandchild", 0, "grandchild_uid", "mf", "model", ProtocolVersion.V1_8)
    grandchild._add_sensor(DummyReadable("s_grandchild", publishable=True))
    child._add_child_device(grandchild)

    device.subscribe(mqtt_client, handler)

    status_handlers = [c.args[2] for c in handler.register.call_args_list if c.args[1] == "homeassistant/status"]
    assert status_handlers == [device.on_ha_state_change]


@pytest.mark.asyncio
async def test_device_on_ha_state_change(device):
    mqtt_client = MagicMock()
    mqtt_handler = AsyncMock()
    modbus_client = MagicMock(spec=ModbusClient)

    s1 = DummyReadable("s1")
    s1.publish = AsyncMock()
    device._add_sensor(s1)

    with patch("asyncio.sleep", new_callable=AsyncMock), patch.object(device, "publish_discovery", return_value=None):
        res = await device.on_ha_state_change(modbus_client, mqtt_client, "online", "src", mqtt_handler)

        assert res is True
        mqtt_handler.wait_for.assert_awaited()
        s1.publish.assert_awaited_with(mqtt_client, modbus_client, republish=True)

        res_off = await device.on_ha_state_change(modbus_client, mqtt_client, "offline", "src", mqtt_handler)
        assert res_off is False


@pytest.mark.asyncio
async def test_ha_online_failure_does_not_stop_sibling_republish(device):
    """The top-level handler republishes the whole tree, so one failure must not stop the rest."""
    from sigenergy2mqtt.cloud.exceptions import CloudControlUnavailableError

    mqtt_client = MagicMock()
    mqtt_handler = AsyncMock()
    mqtt_handler.wait_for.side_effect = RuntimeError("discovery failed")
    modbus_client = MagicMock(spec=ModbusClient)

    first = Device("First", 0, "first_uid", "mf", "model", ProtocolVersion.V1_8)
    failing = DummyReadable("s_failing", publishable=True)
    first._add_sensor(failing)
    device._add_child_device(first)
    second = Device("Second", 0, "second_uid", "mf", "model", ProtocolVersion.V1_8)
    healthy = DummyReadable("s_healthy", publishable=True)
    second._add_sensor(healthy)
    device._add_child_device(second)
    object.__setattr__(failing, "_log_identity", "Failing[plant=0]")
    failing.publish = AsyncMock(side_effect=CloudControlUnavailableError("no response within 30s"))
    healthy.publish = AsyncMock()

    with patch("asyncio.sleep", new_callable=AsyncMock):
        res = await device.on_ha_state_change(modbus_client, mqtt_client, "online", "src", mqtt_handler)

    assert res is True
    failing.publish.assert_awaited_once_with(mqtt_client, modbus_client, republish=True)
    healthy.publish.assert_awaited_once_with(mqtt_client, modbus_client, republish=True)


def test_device_get_sensor(device):
    child = Device("Child", 0, "child_uid", "mf", "model", ProtocolVersion.V1_8)
    s_child = DummyReadable("s_child", publishable=True)
    child._add_sensor(s_child)
    device._add_child_device(child)

    s_parent = DummyReadable("s_parent", publishable=True)
    device._add_sensor(s_parent)

    assert device.get_sensor("s_parent") == s_parent
    assert device.get_sensor("s_child", search_children=True) == s_child
    assert device.get_sensor("s_child", search_children=False) is None

    # Mock behavior of AlarmCombinedSensor
    # We must inherit from AlarmCombinedSensor for isinstance check
    class MockAlarmCombinedSensor(AlarmCombinedSensor):
        def __init__(self, unique_id):
            self.unique_id = unique_id
            self.alarms = [types.SimpleNamespace(unique_id="alarm_1")]

    # Patch AlarmCombinedSensor.__init__ to avoid complex setup
    with patch.object(AlarmCombinedSensor, "__init__", return_value=None):
        alarm_sensor = MockAlarmCombinedSensor("ac")
        device.all_sensors[alarm_sensor.unique_id] = alarm_sensor

        found = device.get_sensor("alarm_1")
        assert found is not None
        assert found.unique_id == "alarm_1"


def test_device_get_sensor_by_type_and_child_alarm(device):
    class ParentReadable(DummyReadable):
        pass

    class ChildReadable(DummyReadable):
        pass

    s_parent = ParentReadable("parent_by_type", publishable=True)
    device._add_sensor(s_parent)

    child = Device("ChildType", 0, "child_uid_type", "mf", "model", ProtocolVersion.V1_8)
    s_child = ChildReadable("child_by_type", publishable=True)
    child._add_sensor(s_child)
    device._add_child_device(child)

    # Type-based lookup should return parent's matching sensor first.
    assert device.get_sensor(DummyReadable) is s_parent
    # Child lookup should work when parent does not have matching subclass.
    assert device.get_sensor(ChildReadable, search_children=True) is s_child

    class MockAlarmCombinedSensor(AlarmCombinedSensor):
        def __init__(self, unique_id):
            self.unique_id = unique_id
            self.alarms = [types.SimpleNamespace(unique_id="child_alarm")]

    with patch.object(AlarmCombinedSensor, "__init__", return_value=None):
        child_alarm_sensor = MockAlarmCombinedSensor("child_ac")
        child.all_sensors[child_alarm_sensor.unique_id] = child_alarm_sensor

        found = device.get_sensor("child_alarm", search_children=True)
        assert found is not None
        assert found.unique_id == "child_alarm"


def test_device_add_sensor(device):
    wo = DummyWriteOnly("wo1")
    device._add_sensor(wo)

    assert "wo1" in device.write_sensors
    assert "wo1" in device.all_sensors

    not_wo = DummyWriteable("not_wo")
    device._add_sensor(not_wo)
    assert "not_wo" not in device.write_sensors


def test_modbus_device_checks():
    class InverterDevice(ModbusDevice):
        def __init__(self, *args, **kwargs):
            super().__init__(HybridInverter(), *args, **kwargs)

    dev = InverterDevice("Inv", 0, 1, "model", ProtocolVersion.V1_8)

    s_plain = DummyReadable("s_plain")
    assert dev._add_sensor(s_plain) is False

    class ValidInverterSensor(DummyReadable, HybridInverter):
        def __init__(self, uid):
            super().__init__(uid)

    s_valid = ValidInverterSensor("s_valid")
    s_valid.protocol_version = ProtocolVersion.V1_8

    assert dev._add_sensor(s_valid) is True

    s_future = ValidInverterSensor("s_future")
    s_future.protocol_version = ProtocolVersion.V2_4
    assert dev._add_sensor(s_future) is False


def test_device_registry():
    DeviceRegistry._devices.clear()

    d1 = Device("d1", 0, "uid1", "mf", "md", ProtocolVersion.V1_8)
    d2 = Device("d2", 0, "uid2", "mf", "md", ProtocolVersion.V1_8)
    d3 = Device("d3", 1, "uid3", "mf", "md", ProtocolVersion.V1_8)

    l0 = DeviceRegistry.get(0)
    assert d1 in l0
    assert d2 in l0
    assert d3 not in l0

    l1 = DeviceRegistry.get(1)
    assert d3 in l1

    l2 = DeviceRegistry.get(99)
    assert l2 == []


def test_device_get_sensor_searches_grandchildren(device):
    child = Device("Child", 0, "child_uid2", "mf", "model", ProtocolVersion.V1_8)
    grandchild = Device("Grandchild", 0, "grandchild_uid", "mf", "model", ProtocolVersion.V1_8)
    s_deep = DummyReadable("s_deep", publishable=True)
    grandchild._add_sensor(s_deep)
    child._add_child_device(grandchild)
    device._add_child_device(child)

    assert device.get_sensor("s_deep", search_children=True) == s_deep
    assert device.get_sensor(DummyReadable, search_children=True) is s_deep
    assert device.get_sensor("s_deep") is None
