"""Environment variables (and CLI options, which are promoted to them) override the same key in the YAML file."""

from typing import Any

import pytest
from pydantic import BaseModel

from sigenergy2mqtt.config import const
from sigenergy2mqtt.config.settings import Settings
from sigenergy2mqtt.config.sources import EnvSettingsSource

_JSON_VARIABLES = {const.SIGENERGY2MQTT_SENSOR_OVERRIDES_JSON, const.SIGENERGY2MQTT_PVOUTPUT_PERIODS_JSON}


def _sections() -> dict[str, tuple[str, type[BaseModel]]]:
    sections: dict[str, tuple[str, type[BaseModel]]] = {}
    for field_name, field in Settings.model_fields.items():
        if isinstance(field.annotation, type) and issubclass(field.annotation, BaseModel):
            sections[field.alias or field_name] = (field_name, field.annotation)
    return sections


def test_every_section_key_from_the_environment_is_its_yaml_key(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in dir(const):
        if name.startswith("SIGENERGY2MQTT_") and name not in ("SIGENERGY2MQTT_CONFIG",) and getattr(const, name) not in _JSON_VARIABLES:
            monkeypatch.setenv(getattr(const, name), "1")

    result = EnvSettingsSource(Settings)()

    sections = _sections()
    for field_name, _ in sections.values():
        assert field_name not in result or field_name in sections, f"section {field_name} emitted under its field name"
    checked = 0
    for section_key, (_, model) in sections.items():
        for key in result.get(section_key, {}):
            field = model.model_fields.get(key)
            assert field is None or not field.alias or field.alias == key, f"{section_key}.{key} should be emitted as its YAML key {field.alias}"
            checked += 1
    assert checked > 50


@pytest.mark.parametrize(
    ("variable", "env_value", "yaml", "attribute", "expected"),
    [
        (const.SIGENERGY2MQTT_PVOUTPUT_OUTPUT_HOUR, "22", "pvoutput:\n  output-hour: 21\n", "pvoutput.output_hour", 22),
        (const.SIGENERGY2MQTT_PVOUTPUT_TEMP_TOPIC, "from/env", "pvoutput:\n  temperature-topic: from/yaml\n", "pvoutput.temperature_topic", "from/env"),
        (const.SIGENERGY2MQTT_PVOUTPUT_SYSTEM_ID, "222", "pvoutput:\n  system-id: '111'\n", "pvoutput.system_id", "222"),
        (const.SIGENERGY2MQTT_HASS_DISCOVERY_PREFIX, "envprefix", "home-assistant:\n  discovery-prefix: yamlprefix\n", "home_assistant.discovery_prefix", "envprefix"),
        (const.SIGENERGY2MQTT_HASS_ENABLED, "false", "home-assistant:\n  enabled: true\n", "home_assistant.enabled", False),
        (const.SIGENERGY2MQTT_MQTT_TLS_INSECURE, "true", "mqtt:\n  tls-insecure: false\n", "mqtt.tls_insecure", True),
        (const.SIGENERGY2MQTT_MQTT_LOG_LEVEL, "DEBUG", "mqtt:\n  log-level: WARNING\n", "mqtt.log_level", 10),
        (const.SIGENERGY2MQTT_INFLUX_BATCH_SIZE, "250", "influxdb:\n  batch-size: 100\n", "influxdb.batch_size", 250),
        (const.SIGENERGY2MQTT_PERSISTENCE_CACHE_WARMUP_TIMEOUT, "9", "persistence:\n  cache-warmup-timeout: 3\n", "persistence.cache_warmup_timeout", 9.0),
        (const.SIGENERGY2MQTT_HEALTH_CHECK_START_PERIOD, "77", "health-check:\n  start-period: 11\n", "health_check.start_period", 77),
        (const.SIGENERGY2MQTT_DIAGNOSTICS_REFRESH_INTERVAL, "7", "diagnostics:\n  refresh-interval: 3\n", "diagnostics.refresh_interval", 7.0),
        (const.SIGENERGY2MQTT_SCAN_INTERVAL_CLOUD, "42", "cloud:\n  scan-interval: 12\n", "cloud.scan_interval", 42),
        (const.SIGENERGY2MQTT_REPEATED_STATE_PUBLISH_INTERVAL, "120", "repeated-state-publish-interval: 30\n", "repeated_state_publish_interval", 120),
    ],
)
def test_environment_overrides_yaml(monkeypatch: pytest.MonkeyPatch, tmp_path, variable: str, env_value: str, yaml: str, attribute: str, expected: Any) -> None:
    config_file = tmp_path / "sigenergy2mqtt.yaml"
    config_file.write_text(yaml)
    monkeypatch.setenv(const.SIGENERGY2MQTT_CONFIG, str(config_file))
    monkeypatch.setenv(const.SIGENERGY2MQTT_MODBUS_HOST, "127.0.0.1")
    monkeypatch.setenv(variable, env_value)

    value: Any = Settings()
    for part in attribute.split("."):
        value = getattr(value, part)
    assert value == expected


def test_yaml_values_not_overridden_are_kept(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    config_file = tmp_path / "sigenergy2mqtt.yaml"
    config_file.write_text("pvoutput:\n  output-hour: 21\n  temperature-topic: from/yaml\n")
    monkeypatch.setenv(const.SIGENERGY2MQTT_CONFIG, str(config_file))
    monkeypatch.setenv(const.SIGENERGY2MQTT_MODBUS_HOST, "127.0.0.1")
    monkeypatch.setenv(const.SIGENERGY2MQTT_PVOUTPUT_OUTPUT_HOUR, "22")

    settings = Settings()
    assert settings.pvoutput.output_hour == 22
    assert settings.pvoutput.temperature_topic == "from/yaml"


@pytest.mark.parametrize("yaml_key", ["sensor-overrides", "sensor_overrides"])
def test_environment_sensor_overrides_merge_with_yaml_per_sensor(monkeypatch: pytest.MonkeyPatch, tmp_path, yaml_key: str) -> None:
    config_file = tmp_path / "sigenergy2mqtt.yaml"
    config_file.write_text(f"{yaml_key}:\n  PlantPVPower:\n    publishable: false\n    sanity-check-max-value: 1000\n")
    monkeypatch.setenv(const.SIGENERGY2MQTT_CONFIG, str(config_file))
    monkeypatch.setenv(const.SIGENERGY2MQTT_MODBUS_HOST, "127.0.0.1")
    monkeypatch.setenv(const.SIGENERGY2MQTT_SENSOR_OVERRIDES_JSON, '{"PlantPVPower": {"publishable": true}}')

    overrides = Settings().sensor_overrides["PlantPVPower"]
    assert overrides["publishable"] is True
    assert overrides["sanity-check-max-value"] == 1000


@pytest.mark.parametrize("yaml", ["sensor_overrides:\n", "sensor-overrides:\n", "sensor_overrides: []\n", "sensor-overrides: []\n"])
def test_environment_sensor_overrides_replace_an_empty_yaml_entry(monkeypatch: pytest.MonkeyPatch, tmp_path, yaml: str) -> None:
    config_file = tmp_path / "sigenergy2mqtt.yaml"
    config_file.write_text(yaml)
    monkeypatch.setenv(const.SIGENERGY2MQTT_CONFIG, str(config_file))
    monkeypatch.setenv(const.SIGENERGY2MQTT_MODBUS_HOST, "127.0.0.1")
    monkeypatch.setenv(const.SIGENERGY2MQTT_SENSOR_OVERRIDES_JSON, '{"PlantPVPower": {"publishable": false}}')

    assert Settings().sensor_overrides["PlantPVPower"]["publishable"] is False


def test_environment_values_fill_an_empty_snake_case_yaml_section(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    config_file = tmp_path / "sigenergy2mqtt.yaml"
    config_file.write_text("home_assistant:\n")
    monkeypatch.setenv(const.SIGENERGY2MQTT_CONFIG, str(config_file))
    monkeypatch.setenv(const.SIGENERGY2MQTT_MODBUS_HOST, "127.0.0.1")
    monkeypatch.setenv(const.SIGENERGY2MQTT_HASS_DISCOVERY_PREFIX, "envprefix")

    assert Settings().home_assistant.discovery_prefix == "envprefix"
