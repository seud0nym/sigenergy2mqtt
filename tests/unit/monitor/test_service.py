import asyncio
import logging
import time
from unittest.mock import MagicMock, patch

import pytest
import requests

from sigenergy2mqtt.common import service_health_registry
from sigenergy2mqtt.config import active_config
from sigenergy2mqtt.influxdb.base import InfluxBase, V1HttpWriter
from sigenergy2mqtt.modbus import ModbusClientFactory
from sigenergy2mqtt.monitor.service import MonitorService
from sigenergy2mqtt.pvoutput.service import Service as PvOutputService
from sigenergy2mqtt.sensors.base import ReadableSensorMixin
from sigenergy2mqtt.sensors.monitor import MonitoredSensor


class DummyReadable(ReadableSensorMixin):
    def __init__(self, *, name: str, scan_interval: int, state_topic: str, publishable: bool = True, monitorable: bool = True):
        # Do not call base class __init__ to avoid heavy Sensor setup
        self.name = name
        self._log_identity = name
        self.scan_interval = scan_interval
        self.unit = ""
        self["state_topic"] = state_topic
        self._publishable = publishable
        self._monitorable = monitorable
        self._sanity_check_failures = 0


class DummyDevice:
    def __init__(self, name: str, sensors: dict):
        self.name = name
        self.log_identity = name
        self._sensors = sensors

    def get_all_sensors(self):
        return self._sensors


class FakeMqttHandler:
    def __init__(self):
        self.registered = []

    def register(self, mqtt_client, topic, handler=None):
        self.registered.append((mqtt_client, topic, handler))


class FakeMqttClient:
    def __init__(self, connected: bool = True):
        self._connected = connected
        self.published = []
        self._client_id = b"fake"

    def is_connected(self):
        return self._connected

    def publish(self, topic, payload, qos=0, retain=False):
        self.published.append((topic, payload, qos, retain))


def test_subscribe_registers_topics():
    active_config.log_level = logging.DEBUG
    s = DummyReadable(name="sensor1", scan_interval=5, state_topic="topic/1", publishable=True)
    d = DummyDevice("Device1", {"s1": s})
    handler = FakeMqttHandler()
    svc = MonitorService([d])

    svc.subscribe(None, handler)

    assert (None, "topic/1", svc.on_topic_update) in handler.registered
    assert "topic/1" in svc._topics
    ms = svc._topics["topic/1"]
    assert isinstance(ms, MonitoredSensor)
    assert ms.device_name == "Device1"
    assert ms.sensor_name == "sensor1"


def test_subscribe_registers_topics_even_when_repeated_negative(monkeypatch):
    monkeypatch.setattr(active_config, "log_level", logging.DEBUG)
    monkeypatch.setattr(active_config, "repeated_state_publish_interval", -1)
    s = DummyReadable(name="sensor1", scan_interval=5, state_topic="topic/1", publishable=True)
    d = DummyDevice("Device1", {"s1": s})
    handler = FakeMqttHandler()
    svc = MonitorService([d])

    svc.subscribe(None, handler)

    assert (None, "topic/1", svc.on_topic_update) in handler.registered
    assert "topic/1" in svc._topics


def test_schedule_returns_monitor_task_when_repeated_negative(monkeypatch):
    monkeypatch.setattr(active_config, "repeated_state_publish_interval", -1)
    svc = MonitorService([])

    tasks = svc.schedule(None, None)
    assert len(tasks) == 1
    tasks[0].close()


def test_monitored_sensor_last_seen_uses_creation_time_default():
    first = MonitoredSensor("Dev", "S1", "S1", 5, "")
    time.sleep(0.01)
    second = MonitoredSensor("Dev", "S2", "S2", 5, "")

    assert second.last_seen > first.last_seen


def test_monitored_sensor_is_overdue_uses_repeated_state_publish_interval_when_larger(monkeypatch):
    monkeypatch.setattr(active_config, "repeated_state_publish_interval", 60)
    ms = MonitoredSensor("Dev", "S", "S", 5, "", last_seen=time.time() - 20)

    # Would be overdue with scan_interval (5*3=15), but should not be overdue when
    # repeated_state_publish_interval is larger (60*3=180).
    assert ms.is_overdue is False


def test_monitored_sensor_is_overdue_uses_scan_interval_when_repeated_disabled(monkeypatch):
    monkeypatch.setattr(active_config, "repeated_state_publish_interval", 0)
    ms = MonitoredSensor("Dev", "S", "S", 5, "", last_seen=time.time() - 20)

    assert ms.is_overdue is True


def test_monitored_sensor_is_overdue_disabled_when_repeated_negative(monkeypatch):
    monkeypatch.setattr(active_config, "repeated_state_publish_interval", -1)
    ms = MonitoredSensor("Dev", "S", "S", 1, "", last_seen=time.time() - 10_000)

    assert ms.is_overdue is False


@pytest.mark.asyncio
async def test_on_topic_update_known_and_unknown():
    svc = MonitorService([])
    topic = "topic/known"
    ms = MonitoredSensor("Dev", "S", "S", 5, "")
    ms.notified = True
    old_last_seen = ms.last_seen
    svc._topics[topic] = ms

    # known topic
    res = await svc.on_topic_update(None, None, "val", topic, None)
    assert res is True
    assert ms.notified is False
    assert ms.last_seen >= old_last_seen

@pytest.mark.asyncio
async def test_monitor_service_maintains_degraded_status_until_recovery(monkeypatch):
    # This test checks overdue behavior against the sensor scan interval.
    monkeypatch.setattr(active_config, "repeated_state_publish_interval", 0)
    svc = MonitorService([])
    svc._started = 0
    topic = "topic/1"
    ms = MonitoredSensor("Dev", "S", "S", 5, "", last_seen=time.time() - 20)
    svc._topics[topic] = ms
    
    # First check: topic is overdue
    count = await svc._check_topic_health()
    assert count == 1
    assert ms.notified is True
    
    # Second check: topic is no longer "is_overdue" because it's notified,
    # but the service should still count it as degraded until it recovers.
    assert ms.is_overdue is False
    count2 = await svc._check_topic_health()
    assert count2 == 1
    
    # Topic recovers
    await svc.on_topic_update(None, None, "val", topic, None)
    assert ms.notified is False
    assert ms.is_overdue is False
    
    # Third check: fully healthy
    count3 = await svc._check_topic_health()
    assert count3 == 0


@pytest.mark.asyncio
async def test_topic_health_ignores_sensor_while_dynamically_unmonitorable(monkeypatch):
    # This test checks overdue behavior against the sensor scan interval.
    monkeypatch.setattr(active_config, "repeated_state_publish_interval", 0)
    svc = MonitorService([])
    svc._started = 0
    topic = "topic/cloud"
    sensor = DummyReadable(name="cloud", scan_interval=5, state_topic=topic)
    monitored = MonitoredSensor("Dev", "Cloud", "Cloud", 5, "", last_seen=time.time() - 20)
    svc._topics[topic] = monitored
    svc._topic_sensors[topic] = sensor

    sensor.monitorable = False
    assert await svc._check_topic_health() == 0
    assert monitored.notified is False

    sensor.monitorable = True
    assert await svc._check_topic_health() == 1
    assert monitored.notified is True


@pytest.mark.asyncio
async def test_topic_health_ignores_sensor_failing_sanity_check(monkeypatch):
    """A value rejected by the sanity check must not degrade the service health (#374)."""
    monkeypatch.setattr(active_config, "repeated_state_publish_interval", 0)
    svc = MonitorService([])
    svc._started = 0
    topic = "topic/running_state"
    sensor = DummyReadable(name="running_state", scan_interval=5, state_topic=topic)
    monitored = MonitoredSensor("Dev", "Running State", "Running State", 5, "", last_seen=time.time() - 20)
    svc._topics[topic] = monitored
    svc._topic_sensors[topic] = sensor

    sensor._sanity_check_failures = 3
    assert await svc._check_topic_health() == 0
    assert monitored.notified is False

    # Disabled after reaching max_failures: still ignored
    sensor._sanity_check_failures = 10
    assert await svc._check_topic_health() == 0

    # A sensor recovering from sanity check failures is monitored again
    sensor._sanity_check_failures = 0
    assert await svc._check_topic_health() == 1


@pytest.mark.asyncio
async def test_topic_health_ignores_derived_sensor_whose_source_fails_sanity_check(monkeypatch):
    from sigenergy2mqtt.sensors.base import DerivedSensor

    monkeypatch.setattr(active_config, "repeated_state_publish_interval", 0)
    svc = MonitorService([])
    svc._started = 0
    topic = "topic/derived"
    source = DummyReadable(name="source", scan_interval=5, state_topic="topic/source")
    derived = MagicMock(spec=DerivedSensor, monitorable=True, sanity_check_failing=False, bound_source_sensors=[source])
    svc._topics[topic] = MonitoredSensor("Dev", "Derived", "Derived", 5, "", last_seen=time.time() - 20)
    svc._topic_sensors[topic] = derived

    source._sanity_check_failures = 1
    assert await svc._check_topic_health() == 0

    source._sanity_check_failures = 0
    assert await svc._check_topic_health() == 1


@pytest.mark.asyncio
async def test_topic_health_ignores_derived_sensor_whose_indirect_source_fails_sanity_check(monkeypatch):
    """e.g. TotalDailyPVEnergy -> TotalLifetimePVEnergy -> PlantPVTotalGeneration."""
    from sigenergy2mqtt.sensors.base import DerivedSensor

    monkeypatch.setattr(active_config, "repeated_state_publish_interval", 0)
    svc = MonitorService([])
    svc._started = 0
    topic = "topic/daily"
    register = DummyReadable(name="register", scan_interval=5, state_topic="topic/register")
    lifetime = MagicMock(spec=DerivedSensor, monitorable=True, sanity_check_failing=False, bound_source_sensors=[register])
    daily = MagicMock(spec=DerivedSensor, monitorable=True, sanity_check_failing=False, bound_source_sensors=[lifetime])
    lifetime.bound_source_sensors.append(daily)  # a cycle must not loop forever
    svc._topics[topic] = MonitoredSensor("Dev", "Daily", "Daily", 5, "", last_seen=time.time() - 20)
    svc._topic_sensors[topic] = daily

    register._sanity_check_failures = 1
    assert await svc._check_topic_health() == 0

    register._sanity_check_failures = 0
    assert await svc._check_topic_health() == 1

@pytest.mark.asyncio
async def test_monitor_service_logs_degraded_only_on_transition(caplog: pytest.LogCaptureFixture):
    svc = MonitorService([])
    svc._current_status = "healthy"
    
    with caplog.at_level(logging.WARNING):
        caplog.clear()
        
        # Transition from healthy to degraded
        with patch.object(svc, "_check_topic_health", return_value=1):
            await svc._publish_health(FakeMqttClient())
            
        assert svc._current_status == "degraded"
        assert len([r for r in caplog.records if r.levelname == "WARNING" and "DEGRADED" in r.message]) == 1
        
        # Second interval, still degraded
        caplog.clear()
        with patch.object(svc, "_check_topic_health", return_value=1):
            await svc._publish_health(FakeMqttClient())
            
        assert svc._current_status == "degraded"
        # Should not log another WARNING because status hasn't changed
        assert len([r for r in caplog.records if r.levelname == "WARNING" and "DEGRADED" in r.message]) == 0

    # unknown topic
    res2 = await svc.on_topic_update(None, None, "val", "topic/unknown", None)
    assert res2 is False


@pytest.mark.asyncio
async def test_monitor_marks_overdue_and_stops(monkeypatch):
    monkeypatch.setattr(active_config, "log_level", logging.DEBUG)
    # This test checks overdue behavior against the sensor scan interval.
    monkeypatch.setattr(active_config, "repeated_state_publish_interval", 0)
    # Track sleep calls to allow first 30s sleep, then mock subsequent 1s sleeps
    original_sleep = asyncio.sleep
    sleep_count = 0

    async def mock_sleep(duration):
        nonlocal sleep_count
        sleep_count += 1
        if sleep_count == 1:
            # First call is the 30s startup delay - skip it
            await original_sleep(0)
        else:
            # Let the 1s loop sleep run briefly
            await original_sleep(0.05)

    monkeypatch.setattr(asyncio, "sleep", mock_sleep)

    svc = MonitorService([])
    svc._started = 0
    topic = "topic/overdue"
    # make last_seen well in the past so it's overdue
    ms = MonitoredSensor("Dev", "S", "S", 1, "", last_seen=time.time() - 100)
    svc._topics[topic] = ms

    # mark service as online by providing a Future
    loop = asyncio.get_running_loop()
    fut = loop.create_future()
    svc.online = fut

    task = asyncio.create_task(svc._monitor(FakeMqttClient()))

    # let the monitor run one iteration
    await original_sleep(0.2)

    # stop the service (this cancels the future and stops the loop)
    svc.online = False
    await task

    assert ms.notified is True


@pytest.mark.asyncio
async def test_publish_health_includes_modbus_and_mqtt_connectivity(monkeypatch, tmp_path):
    svc = MonitorService([])
    svc._health_file = tmp_path / "health.json"
    mqtt_client = FakeMqttClient(connected=True)

    class MockHealth:
        client_id = "127.0.0.1"
        close_count = 0
        connect_count = 1
        last_read_at = time.monotonic()

    class Modbus:
        connected = True

        def snapshot(self):
            return MockHealth()

    monkeypatch.setattr(ModbusClientFactory, "_clients", {("127.0.0.1", 502): Modbus()})

    class MockMqttHealth:
        connected = True
        last_message_at = time.monotonic()
        last_publish_at = time.monotonic()
        last_publish_ack_at = time.monotonic()
        connect_count = 1
        disconnect_count = 0

    monkeypatch.setattr("sigenergy2mqtt.monitor.service.mqtt_health_registry.snapshot", lambda: {"fake": MockMqttHealth()})

    with patch("sigenergy2mqtt.diagnostics.server.is_docker", return_value=False):
        await svc._publish_health(mqtt_client)

    assert any(t[0] == "sigenergy2mqtt/health/state" for t in mqtt_client.published)
    assert any(t[0] == "sigenergy2mqtt/health/attributes" for t in mqtt_client.published)


@pytest.mark.asyncio
async def test_pvoutput_upload_failure_marks_health_unhealthy(monkeypatch):
    monkeypatch.setattr(active_config.pvoutput, "enabled", True, raising=False)
    monkeypatch.setattr(active_config.pvoutput, "health_monitoring", True, raising=False)
    service_health_registry.set_health("pvoutput", True)
    monkeypatch.setattr(active_config.pvoutput, "testing", False, raising=False)

    class FakeResponse:
        status_code = 500
        reason = "Internal Server Error"
        text = "failed"

        def __init__(self):
            self.headers = {
                "X-Rate-Limit-Limit": "60",
                "X-Rate-Limit-Remaining": "59",
                "X-Rate-Limit-Reset": str(int(time.time()) + 60),
            }

        def raise_for_status(self):
            raise requests.RequestException("boom")

    monkeypatch.setattr("sigenergy2mqtt.pvoutput.service.requests.post", lambda *args, **kwargs: FakeResponse())

    service = PvOutputService("pvoutput", "pvoutput", "PVOutput")
    uploaded = await service.upload_payload("https://example.test", {"d": "20240101"})

    assert uploaded is False
    assert service_health_registry.get_health("pvoutput") is False


@pytest.mark.asyncio
async def test_influxdb_write_failure_marks_health_unhealthy(monkeypatch):
    monkeypatch.setattr(active_config.influxdb, "enabled", True, raising=False)
    monkeypatch.setattr(active_config.influxdb, "health_monitoring", True, raising=False)
    service_health_registry.set_health("influxdb_0", True)

    service = InfluxBase("influx", 0, "unique", "manufacturer", "model")
    loop = asyncio.get_running_loop()
    service.online = loop.create_future()
    service._writer_type = "v1_http"
    service._writers["v1_http"] = V1HttpWriter("https://example.test", "test_db", None, service.log_identity)

    class FakeResponse:
        status_code = 500
        text = "failed"

    monkeypatch.setattr(service._session, "post", lambda *args, **kwargs: FakeResponse())

    result = await service.execute_write(b"state value=1")

    assert result is False
    assert service_health_registry.get_health("influxdb_0") is False


@pytest.mark.asyncio
async def test_multi_plant_influxdb_health_isolation(monkeypatch):
    monkeypatch.setattr(active_config.influxdb, "enabled", True, raising=False)
    monkeypatch.setattr(active_config.influxdb, "health_monitoring", True, raising=False)
    monkeypatch.setattr(active_config, "modbus", [MagicMock(host="host1"), MagicMock(host="host2")])
    service_health_registry.clear()

    plant0_service = InfluxBase("influx0", 0, "unique0", "manufacturer", "model")
    plant1_service = InfluxBase("influx1", 1, "unique1", "manufacturer", "model")

    loop = asyncio.get_running_loop()
    plant0_service.online = loop.create_future()
    plant1_service.online = loop.create_future()

    plant0_service._writer_type = "v1_http"
    plant0_service._writers["v1_http"] = V1HttpWriter("https://example.test", "test_db", None, plant0_service.log_identity)
    plant1_service._writer_type = "v1_http"
    plant1_service._writers["v1_http"] = V1HttpWriter("https://example.test", "test_db", None, plant1_service.log_identity)

    # Plant 0 fails write
    monkeypatch.setattr(plant0_service._session, "post", lambda *args, **kwargs: MagicMock(status_code=500, text="error"))
    res0 = await plant0_service.execute_write(b"state value=1")
    assert res0 is False
    assert service_health_registry.get_health("influxdb_0") is False

    # Plant 1 succeeds write
    monkeypatch.setattr(plant1_service._session, "post", lambda *args, **kwargs: MagicMock(status_code=204))
    res1 = await plant1_service.execute_write(b"state value=1")
    assert res1 is True
    assert service_health_registry.get_health("influxdb_1") is True

    # Plant 0 should STILL be unhealthy despite plant 1 succeeding
    assert service_health_registry.get_health("influxdb_0") is False

    monitor = MonitorService([])
    healthy, contributors = monitor._check_service_health()
    assert healthy is False
    assert contributors == {"influxdb_0": False, "influxdb_1": True}


@pytest.mark.asyncio
async def test_publish_health_considers_all_modbus_clients(monkeypatch, tmp_path):
    svc = MonitorService([])
    svc._health_file = tmp_path / "health.json"
    mqtt_client = FakeMqttClient(connected=True)

    class MockHealth1:
        client_id = "127.0.0.1"
        close_count = 0
        connect_count = 1
        last_read_at = time.monotonic()

    class MockHealth2:
        client_id = "192.168.0.2"
        close_count = 1
        connect_count = 0
        last_read_at = time.monotonic()

    class ConnectedModbus:
        connected = True

        def snapshot(self):
            return MockHealth1()

    class DisconnectedModbus:
        connected = False

        def snapshot(self):
            return MockHealth2()

    monkeypatch.setattr(
        ModbusClientFactory,
        "_clients",
        {
            ("127.0.0.1", 502): ConnectedModbus(),
            ("192.168.0.2", 502): DisconnectedModbus(),
        },
    )

    class MockMqttHealth:
        connected = True
        last_message_at = time.monotonic()
        last_publish_at = time.monotonic()
        last_publish_ack_at = time.monotonic()
        connect_count = 1
        disconnect_count = 0

    monkeypatch.setattr("sigenergy2mqtt.monitor.service.mqtt_health_registry.snapshot", lambda: {"fake": MockMqttHealth()})

    with patch("sigenergy2mqtt.diagnostics.server.is_docker", return_value=False):
        await svc._publish_health(mqtt_client)

    assert any(t[0] == "sigenergy2mqtt/health/state" for t in mqtt_client.published)
    assert any(t[0] == "sigenergy2mqtt/health/attributes" for t in mqtt_client.published)


@pytest.mark.asyncio
async def test_influxdb_init_failure_registers_unhealthy(monkeypatch):
    """async_init must write health=False when the connection probe raises.

    Without this the ServiceHealthRegistry has no entry for the key and
    get_health(key, default=True) returns True, making a totally broken
    InfluxDB service look healthy and preventing the recovery restart.
    """
    monkeypatch.setattr(active_config.influxdb, "enabled", True, raising=False)
    monkeypatch.setattr(active_config.influxdb, "health_monitoring", True, raising=False)
    monkeypatch.setattr(active_config, "modbus", [MagicMock(host="host0")], raising=False)
    service_health_registry.clear()

    service = InfluxBase("influx", 0, "unique", "manufacturer", "model")

    # Make _init_connection raise unconditionally (simulates a completely
    # unreachable InfluxDB host).
    monkeypatch.setattr(service, "_init_connection", lambda: (_ for _ in ()).throw(RuntimeError("connection refused")))

    result = await service.async_init()

    assert result is False
    # The key must be present and explicitly False — not missing (which would
    # cause get_health to return the True default and hide the outage).
    assert service_health_registry.get_health("influxdb_0") is False

    # Confirm the monitor service sees the plant as unhealthy.
    monitor = MonitorService([])
    healthy, contributors = monitor._check_service_health()
    assert healthy is False
    assert contributors.get("influxdb_0") is False


def test_sensor_monitorable_default_and_override():

    from sigenergy2mqtt.sensors.base import Sensor

    class DummySensor(Sensor):
        pass

    dummy = DummySensor(
        "Dummy",
        "sigen_dummy_uid_unique_123",
        "sigen_dummy_oid_unique_123",
        None,  # unit
        None,  # device_class
        None,  # state_class
        None,  # icon
        None,  # gain
        None,  # precision
    )
    assert dummy.monitorable is True

    dummy._apply_override("override", {"monitorable": False})
    assert dummy.monitorable is False


def test_monitor_service_respects_monitorable():
    s1 = DummyReadable(name="sensor1", scan_interval=5, state_topic="topic/1", publishable=True, monitorable=True)
    s2 = DummyReadable(name="sensor2", scan_interval=5, state_topic="topic/2", publishable=True, monitorable=False)
    d = DummyDevice("Device1", {"s1": s1, "s2": s2})
    handler = FakeMqttHandler()
    svc = MonitorService([d])
    svc.subscribe(None, handler)

    # Both topics are tracked (so the dashboard can show them), but only s1 counts towards health
    registered_topics = [t[1] for t in handler.registered]
    assert "topic/1" in registered_topics
    assert "topic/2" in registered_topics
    assert svc._is_health_relevant("topic/1")
    assert not svc._is_health_relevant("topic/2")
