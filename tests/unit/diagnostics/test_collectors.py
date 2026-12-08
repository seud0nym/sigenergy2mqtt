from unittest.mock import MagicMock

import pytest

from sigenergy2mqtt.cloud.vendor.solidfox.sigenergy_cloud import MYSIGEN_APP_VERSION
from sigenergy2mqtt.config import active_config
from sigenergy2mqtt.diagnostics.collectors import DiagnosticsCollectors


@pytest.mark.asyncio
async def test_collect_modbus_metrics(monkeypatch):
    monkeypatch.setattr(active_config, "modbus", [MagicMock(disable_chunking=False, timeout=5, retries=3)], raising=False)
    metrics = await DiagnosticsCollectors._diagnostics_collect_modbus_metrics()
    assert "Physical Reads_pct" in metrics
    assert "config" in metrics
    assert metrics["config"]["disable_chunking"] == "no"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ha_enabled, use_simplified_topics, expected_simplified_topics",
    [
        (True, False, "no"),
        (True, True, "yes"),
        (False, False, "yes"),
        (False, True, "yes"),
    ],
)
async def test_collect_mqtt_metrics(monkeypatch, ha_enabled, use_simplified_topics, expected_simplified_topics):
    monkeypatch.setattr(active_config.home_assistant, "enabled", ha_enabled, raising=False)
    monkeypatch.setattr(active_config.home_assistant, "use_simplified_topics", use_simplified_topics, raising=False)
    metrics = await DiagnosticsCollectors._diagnostics_collect_mqtt_metrics()
    assert "Physical Publishes_pct" in metrics
    assert "config" in metrics
    assert metrics["config"]["simplified_topics"] == expected_simplified_topics


@pytest.mark.asyncio
async def test_collect_influxdb_metrics_without_history(monkeypatch):
    monkeypatch.setattr(active_config.influxdb, "write_timeout", 10, raising=False)
    monkeypatch.setattr(active_config.influxdb, "load_hass_history", False, raising=False)
    metrics = await DiagnosticsCollectors._diagnostics_collect_influxdb_metrics()
    assert "Write Errors" in metrics
    assert "config" in metrics
    assert "Query Count" not in metrics
    assert "Query Errors" not in metrics


@pytest.mark.asyncio
async def test_collect_influxdb_metrics_with_history(monkeypatch):
    from sigenergy2mqtt.metrics import Metrics

    monkeypatch.setattr(active_config.influxdb, "write_timeout", 10, raising=False)
    monkeypatch.setattr(active_config.influxdb, "load_hass_history", True, raising=False)
    Metrics.sigenergy2mqtt_influxdb_query_errors = 3
    metrics = await DiagnosticsCollectors._diagnostics_collect_influxdb_metrics()
    assert "Write Errors" in metrics
    assert "Retries" in metrics
    assert "Rate Limit Waits" in metrics
    assert "config" in metrics
    assert metrics.get("Query Errors") == 3


@pytest.mark.asyncio
async def test_collect_state_store_metrics(monkeypatch):
    monkeypatch.setattr(active_config.persistence, "mqtt_redundancy", True, raising=False)
    metrics = await DiagnosticsCollectors._diagnostics_collect_state_store_metrics()
    assert "Save Max_ms" in metrics
    assert "config" in metrics


@pytest.mark.asyncio
async def test_collect_pvoutput_metrics(monkeypatch):
    # active_config.pvoutput
    monkeypatch.setattr(active_config.pvoutput, "exports", True, raising=False)
    monkeypatch.setattr(active_config.pvoutput, "imports", True, raising=False)
    monkeypatch.setattr(active_config.pvoutput, "consumption", MagicMock(value="Consumption"), raising=False)
    monkeypatch.setattr(active_config.pvoutput, "voltage", MagicMock(value="Voltage"), raising=False)
    monkeypatch.setattr(active_config.pvoutput, "output_hour", -1, raising=False)

    # pvoutput.PVOutputSettings
    class FakePVOutputSettings:
        donator = True
        interval = 5

    monkeypatch.setattr("sigenergy2mqtt.pvoutput.PVOutputSettings", FakePVOutputSettings)

    metrics = await DiagnosticsCollectors._diagnostics_collect_pvoutput_metrics()
    assert "Upload Errors" in metrics
    assert "config" in metrics
    assert metrics["config"]["end_of_day"] == "@ status interval"


@pytest.mark.asyncio
async def test_collect_runtime_config():
    from sigenergy2mqtt.config.service import SettingsService
    from sigenergy2mqtt.devices.base.registry import DeviceRegistry

    DeviceRegistry.clear()
    try:
        _ = SettingsService()
        payload = await DiagnosticsCollectors._diagnostics_collect_runtime_config()
        assert "controls" in payload
        controls = payload["controls"]
        assert "log_level" in controls
        assert controls["log_level"]["type"] == "select"
        assert "modbus_log_level" in controls
        assert controls["modbus_log_level"]["type"] == "select"
        assert controls["modbus_log_level"]["value"] != ""
        assert "repeated_state_publish_interval" in controls
        assert controls["repeated_state_publish_interval"]["type"] == "number"
        assert "persistence_debug" in controls
        assert controls["persistence_debug"]["type"] == "switch"
    finally:
        DeviceRegistry.clear()


@pytest.mark.asyncio
async def test_collect_runtime_config_with_metrics_reset():
    from sigenergy2mqtt.common import ProtocolVersion
    from sigenergy2mqtt.config.service import SettingsService
    from sigenergy2mqtt.devices.base.registry import DeviceRegistry
    from sigenergy2mqtt.metrics.service import MetricsService

    DeviceRegistry.clear()
    try:
        _ = SettingsService()
        _ = MetricsService(ProtocolVersion.N_A)
        payload = await DiagnosticsCollectors._diagnostics_collect_runtime_config()
        assert "controls" in payload
        controls = payload["controls"]
        assert "metrics_reset" in controls
        reset_ctrl = controls["metrics_reset"]
        assert reset_ctrl["type"] == "button"
        assert reset_ctrl["label"] == "Reset Metrics"
        assert reset_ctrl["endpoint"] == "metrics_reset"
        assert reset_ctrl["value"] == "Reset"
    finally:
        DeviceRegistry.clear()


@pytest.mark.asyncio
async def test_collect_cloud_metrics(monkeypatch):
    from sigenergy2mqtt.metrics import Metrics

    monkeypatch.setattr(active_config.cloud, "region", "eu", raising=False)
    monkeypatch.setattr(active_config.cloud, "scan_interval", 30, raising=False)
    monkeypatch.setattr(active_config.cloud, "accept_unofficial_api_risk", True, raising=False)
    monkeypatch.setattr(Metrics, "sigenergy2mqtt_cloud_connected", True)
    monkeypatch.setattr(Metrics, "sigenergy2mqtt_cloud_available", True)
    monkeypatch.setattr(Metrics, "sigenergy2mqtt_cloud_queries", 3)
    monkeypatch.setattr(Metrics, "sigenergy2mqtt_cloud_query_min", 12.5)

    metrics = await DiagnosticsCollectors._diagnostics_collect_cloud_metrics()

    assert metrics["status"] == "healthy"
    assert metrics["Available"] is True
    assert metrics["Query Min_ms"] == 12.5
    assert metrics["config"] == {
        "region": "eu",
        "scan_interval_secs": 30,
        "mySigen_app_version": MYSIGEN_APP_VERSION,
    }

    monkeypatch.setattr(Metrics, "sigenergy2mqtt_cloud_available", False)
    degraded = await DiagnosticsCollectors._diagnostics_collect_cloud_metrics()
    assert degraded["status"] == "degraded"
    assert degraded["Connected"] is True


@pytest.mark.asyncio
async def test_collect_sensor_debug_includes_unpublishable_reasons(monkeypatch):
    from types import SimpleNamespace

    from sigenergy2mqtt.devices.base.registry import DeviceRegistry

    sensors = {
        "publishable-id": SimpleNamespace(unique_id="publishable-id", name="Publishable", debug_logging=True, publishable=True),
        "config-id": SimpleNamespace(unique_id="config-id", name="Config disabled", debug_logging=False, publishable=False, illegal_data_address=False),
        "unsupported-id": SimpleNamespace(unique_id="unsupported-id", name="Unsupported", debug_logging=True, publishable=False, illegal_data_address=True),
    }
    device = SimpleNamespace(unique_id="device-id", name="Test device", sensors=sensors)
    monkeypatch.setattr(DeviceRegistry, "_devices", {0: [device]})

    result = await DiagnosticsCollectors._diagnostics_collect_sensor_debug()
    controls = result["device-id"]["sensors"]

    assert controls["publishable-id"]["type"] == "switch"
    assert controls["publishable-id"]["status"] == "Publishable"
    assert controls["config-id"]["type"] == "status"
    assert controls["config-id"]["status"] == "Disabled by configuration"
    assert controls["config-id"]["unpublishable_reason"] == "configuration"
    assert controls["unsupported-id"]["type"] == "status"
    assert controls["unsupported-id"]["status"] == "Unsupported"
    assert controls["unsupported-id"]["unpublishable_reason"] == "unsupported"
