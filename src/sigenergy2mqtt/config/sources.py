"""
Custom pydantic-settings sources.

Three sources are registered, in priority order:
  1. EnvSettingsSource                  — SIGENERGY2MQTT_* environment variables
  2. RuamelYamlSettingsSource           — main YAML config file
  3. AutoDiscoveryYamlSettingsSource    — auto-discovery output YAML
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from pydantic import BaseModel
from pydantic.fields import FieldInfo
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource

from sigenergy2mqtt.config.coerce import (
    _bool,
    _float,
    _int,
    _int_list,
    _invert_bool,
    _set,
    _str_list,
)

from . import const

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# YAML sources
# ---------------------------------------------------------------------------


class RuamelYamlSettingsSource(PydanticBaseSettingsSource):
    """
    Loads settings from a YAML file using ruamel.yaml.

    File path resolution order:
      1. SIGENERGY2MQTT_CONFIG environment variable
      2. yaml_file kwarg passed at construction
      3. 'sigenergy2mqtt.yaml' in the current working directory
    """

    def __init__(
        self,
        settings_cls: type[BaseSettings],
        yaml_file: str | Path | None = None,
    ):
        super().__init__(settings_cls)
        self._yaml_file = yaml_file

    def _resolve_yaml_path(self) -> Path | None:
        path = os.environ.get(const.SIGENERGY2MQTT_CONFIG) or self._yaml_file or "sigenergy2mqtt.yaml"
        p = Path(path)
        return p if p.exists() else None

    def get_field_value(self, field: Any, field_name: str) -> tuple[Any, str, bool]:
        return None, field_name, False

    def __call__(self) -> dict[str, Any]:
        path = self._resolve_yaml_path()
        if path is None:
            return {}
        from ruamel.yaml import YAML

        yaml = YAML()
        with open(path, "r") as f:
            data = yaml.load(f)
        payload = dict(data) if data else {}
        return payload


# ---------------------------------------------------------------------------
# Environment variable source
# ---------------------------------------------------------------------------


class EnvSettingsSource(PydanticBaseSettingsSource):
    """
    Maps SIGENERGY2MQTT_* environment variables onto the nested Settings model
    using the typed constants from const.py as the canonical key names.
    """

    def get_field_value(self, field: Any, field_name: str) -> tuple[Any, str, bool]:
        return None, field_name, False

    def __call__(self) -> dict[str, Any]:
        g = os.environ.get
        result: dict[str, Any] = {}

        # ── Top-level ────────────────────────────────────────────────────────
        _set(result, "log_level", g(const.SIGENERGY2MQTT_LOG_LEVEL))
        _set(result, "log_fmt", g(const.SIGENERGY2MQTT_LOG_FMT))
        _set(result, "language", g(const.SIGENERGY2MQTT_LANGUAGE))
        _set(result, "consumption", g(const.SIGENERGY2MQTT_CONSUMPTION))
        _set(result, "repeated_state_publish_interval", _int(g(const.SIGENERGY2MQTT_REPEATED_STATE_PUBLISH_INTERVAL)))
        _set(result, "monitor_topic_updates", _bool(g(const.SIGENERGY2MQTT_TOPIC_UPDATE_MONITORING)))
        _set(result, "sanity_check_default_kw", _float(g(const.SIGENERGY2MQTT_SANITY_CHECK_DEFAULT_KW)))
        _set(result, "sanity_check_failures_increment", _bool(g(const.SIGENERGY2MQTT_SANITY_CHECK_FAILURES_INCREMENT)))
        _set(result, "ems_mode_check", _invert_bool(g(const.SIGENERGY2MQTT_NO_EMS_MODE_CHECK)))
        _set(result, "metrics_enabled", _invert_bool(g(const.SIGENERGY2MQTT_NO_METRICS)))
        if const.SIGENERGY2MQTT_NO_METRICS in os.environ:
            logger.warning("%s is deprecated; metrics publishing is disabled by default. Use %s to enable it.", const.SIGENERGY2MQTT_NO_METRICS, const.SIGENERGY2MQTT_PUBLISH_METRICS)
        _set(result, "metrics_enabled", _bool(g(const.SIGENERGY2MQTT_PUBLISH_METRICS)))
        _set(result, "runtime_config_enabled", _bool(g(const.SIGENERGY2MQTT_PUBLISH_RUNTIME_CONFIG)))
        _set(result, "sensor_debug_logging", _bool(g(const.SIGENERGY2MQTT_DEBUG_SENSOR)))

        debug_sensor_name = g(const.SIGENERGY2MQTT_DEBUG_SENSOR)
        if debug_sensor_name and debug_sensor_name.lower() not in ("none", ""):
            overrides = result.get("sensor_overrides", {})
            overrides[debug_sensor_name] = {"debug-logging": True}
            result["sensor_overrides"] = overrides
            result["log_level"] = logging.DEBUG

        overrides_json = g(const.SIGENERGY2MQTT_SENSOR_OVERRIDES_JSON)
        if overrides_json:
            o = json.loads(overrides_json)
            merged = result.get("sensor_overrides", {})
            for sensor, settings in o.items():
                if sensor in merged:
                    merged[sensor] = {**merged[sensor], **settings}
                else:
                    merged[sensor] = settings
            result["sensor_overrides"] = merged

        # ── Home Assistant ───────────────────────────────────────────────────
        hass: dict[str, Any] = {}
        _set(hass, "enabled", _bool(g(const.SIGENERGY2MQTT_HASS_ENABLED)))
        _set(hass, "child_devices", _bool(g(const.SIGENERGY2MQTT_HASS_CHILD_DEVICES)))
        _set(hass, "device_name_prefix", g(const.SIGENERGY2MQTT_HASS_DEVICE_NAME_PREFIX))
        _set(hass, "discovery_prefix", g(const.SIGENERGY2MQTT_HASS_DISCOVERY_PREFIX))
        _set(hass, "entity_id_prefix", g(const.SIGENERGY2MQTT_HASS_ENTITY_ID_PREFIX))
        _set(hass, "unique_id_prefix", g(const.SIGENERGY2MQTT_HASS_UNIQUE_ID_PREFIX))
        _set(hass, "sigenergy_local_modbus_naming", _bool(g(const.SIGENERGY2MQTT_HASS_SIGENERGY_LOCAL_MODBUS_NAMING)))
        _set(hass, "use_simplified_topics", _bool(g(const.SIGENERGY2MQTT_HASS_USE_SIMPLIFIED_TOPICS)))
        _set(hass, "edit_percentage_with_box", _bool(g(const.SIGENERGY2MQTT_HASS_EDIT_PCT_BOX)))
        _set(hass, "enabled_by_default", _bool(g(const.SIGENERGY2MQTT_HASS_SENSORS_ENABLED_BY_DEFAULT)))
        if hass:
            result["home_assistant"] = hass

        # ── MQTT ─────────────────────────────────────────────────────────────
        mqtt: dict[str, Any] = {}
        _set(mqtt, "broker", g(const.SIGENERGY2MQTT_MQTT_BROKER))
        _set(mqtt, "port", _int(g(const.SIGENERGY2MQTT_MQTT_PORT)))
        _set(mqtt, "keepalive", _int(g(const.SIGENERGY2MQTT_MQTT_KEEPALIVE)))
        _set(mqtt, "tls", _bool(g(const.SIGENERGY2MQTT_MQTT_TLS)))
        _set(mqtt, "tls_insecure", _bool(g(const.SIGENERGY2MQTT_MQTT_TLS_INSECURE)))
        _set(mqtt, "transport", g(const.SIGENERGY2MQTT_MQTT_TRANSPORT))
        _set(mqtt, "anonymous", _bool(g(const.SIGENERGY2MQTT_MQTT_ANONYMOUS)))
        _set(mqtt, "username", g(const.SIGENERGY2MQTT_MQTT_USERNAME))
        _set(mqtt, "password", g(const.SIGENERGY2MQTT_MQTT_PASSWORD))
        _set(mqtt, "log_level", g(const.SIGENERGY2MQTT_MQTT_LOG_LEVEL))
        if mqtt:
            result["mqtt"] = mqtt

        # ── Modbus ───────────────────────────────────────────────────────────
        modbus: dict[str, Any] = {}
        _set(modbus, "host", g(const.SIGENERGY2MQTT_MODBUS_HOST))
        _set(modbus, "port", _int(g(const.SIGENERGY2MQTT_MODBUS_PORT)))
        _set(modbus, "timeout", _float(g(const.SIGENERGY2MQTT_MODBUS_TIMEOUT)))
        _set(modbus, "retries", _int(g(const.SIGENERGY2MQTT_MODBUS_RETRIES)))
        _set(modbus, "disable_chunking", _bool(g(const.SIGENERGY2MQTT_MODBUS_DISABLE_CHUNKING)))
        _set(modbus, "log_level", g(const.SIGENERGY2MQTT_MODBUS_LOG_LEVEL))
        _set(modbus, "log_skipped", _bool(g(const.SIGENERGY2MQTT_MODBUS_LOG_SKIPPED)))
        _set(modbus, "read_only", _bool(g(const.SIGENERGY2MQTT_MODBUS_READ_ONLY)))
        _set(modbus, "read_write", _bool(g(const.SIGENERGY2MQTT_MODBUS_READ_WRITE)))
        _set(modbus, "write_only", _bool(g(const.SIGENERGY2MQTT_MODBUS_WRITE_ONLY)))
        _set(modbus, "no_remote_ems", _bool(g(const.SIGENERGY2MQTT_MODBUS_NO_REMOTE_EMS)))
        _set(modbus, "inverters", _int_list(g(const.SIGENERGY2MQTT_MODBUS_INVERTER_DEVICE_ID)))
        _set(modbus, "ac_chargers", _int_list(g(const.SIGENERGY2MQTT_MODBUS_ACCHARGER_DEVICE_ID)))
        _set(modbus, "dc_chargers", _int_list(g(const.SIGENERGY2MQTT_MODBUS_DCCHARGER_DEVICE_ID)))
        for removed in ("SIGENERGY2MQTT_MODBUS_PSS_DEVICE_ID", "SIGENERGY2MQTT_MODBUS_PID_DEVICE_ID"):
            if removed in os.environ:
                logger.warning("Ignoring %s: PSS and PID devices are no longer supported (removed from Sigenergy Modbus Protocol V2.10)", removed)
        _set(modbus, "scan_interval_low", _int(g(const.SIGENERGY2MQTT_SCAN_INTERVAL_LOW)))
        _set(modbus, "scan_interval_medium", _int(g(const.SIGENERGY2MQTT_SCAN_INTERVAL_MEDIUM)))
        _set(modbus, "scan_interval_high", _int(g(const.SIGENERGY2MQTT_SCAN_INTERVAL_HIGH)))
        _set(modbus, "scan_interval_realtime", _int(g(const.SIGENERGY2MQTT_SCAN_INTERVAL_REALTIME)))

        if modbus:
            result["modbus_env_override"] = modbus

        # ── PVOutput ─────────────────────────────────────────────────────────
        pvo: dict[str, Any] = {}
        _set(pvo, "enabled", _bool(g(const.SIGENERGY2MQTT_PVOUTPUT_ENABLED)))
        _set(pvo, "api_key", g(const.SIGENERGY2MQTT_PVOUTPUT_API_KEY))
        _set(pvo, "system_id", g(const.SIGENERGY2MQTT_PVOUTPUT_SYSTEM_ID))
        _set(pvo, "consumption", g(const.SIGENERGY2MQTT_PVOUTPUT_CONSUMPTION))
        _set(pvo, "exports", _bool(g(const.SIGENERGY2MQTT_PVOUTPUT_EXPORTS)))
        _set(pvo, "imports", _bool(g(const.SIGENERGY2MQTT_PVOUTPUT_IMPORTS)))
        _set(pvo, "output_hour", _int(g(const.SIGENERGY2MQTT_PVOUTPUT_OUTPUT_HOUR)))
        _set(pvo, "temperature_topic", g(const.SIGENERGY2MQTT_PVOUTPUT_TEMP_TOPIC))
        _set(pvo, "voltage", g(const.SIGENERGY2MQTT_PVOUTPUT_VOLTAGE))
        _set(pvo, "battery-power", g(const.SIGENERGY2MQTT_PVOUTPUT_BATTERY_POWER))
        _set(pvo, "v7", g(const.SIGENERGY2MQTT_PVOUTPUT_EXT_V7))
        _set(pvo, "v8", g(const.SIGENERGY2MQTT_PVOUTPUT_EXT_V8))
        _set(pvo, "v9", g(const.SIGENERGY2MQTT_PVOUTPUT_EXT_V9))
        _set(pvo, "v10", g(const.SIGENERGY2MQTT_PVOUTPUT_EXT_V10))
        _set(pvo, "v11", g(const.SIGENERGY2MQTT_PVOUTPUT_EXT_V11))
        _set(pvo, "v12", g(const.SIGENERGY2MQTT_PVOUTPUT_EXT_V12))
        _set(pvo, "log_level", g(const.SIGENERGY2MQTT_PVOUTPUT_LOG_LEVEL))
        _set(pvo, "upload_log_level", g(const.SIGENERGY2MQTT_PVOUTPUT_UPLOAD_LOG_LEVEL))
        _set(pvo, "calc_debug_logging", _bool(g(const.SIGENERGY2MQTT_PVOUTPUT_CALC_DEBUG_LOGGING)))
        _set(pvo, "update_debug_logging", _bool(g(const.SIGENERGY2MQTT_PVOUTPUT_UPDATE_DEBUG_LOGGING)))
        _set(pvo, "health_monitoring", _bool(g(const.SIGENERGY2MQTT_PVOUTPUT_HEALTH_MONITORING)))
        periods_json = g(const.SIGENERGY2MQTT_PVOUTPUT_PERIODS_JSON)
        if periods_json:
            pvo["time-periods"] = json.loads(periods_json)
        if pvo:
            result["pvoutput"] = pvo

        # ── InfluxDB ─────────────────────────────────────────────────────────
        influx: dict[str, Any] = {}
        _set(influx, "enabled", _bool(g(const.SIGENERGY2MQTT_INFLUX_ENABLED)))
        _set(influx, "host", g(const.SIGENERGY2MQTT_INFLUX_HOST))
        _set(influx, "port", _int(g(const.SIGENERGY2MQTT_INFLUX_PORT)))
        _set(influx, "username", g(const.SIGENERGY2MQTT_INFLUX_USERNAME))
        _set(influx, "password", g(const.SIGENERGY2MQTT_INFLUX_PASSWORD))
        _set(influx, "database", g(const.SIGENERGY2MQTT_INFLUX_DATABASE))
        _set(influx, "org", g(const.SIGENERGY2MQTT_INFLUX_ORG))
        _set(influx, "token", g(const.SIGENERGY2MQTT_INFLUX_TOKEN))
        _set(influx, "bucket", g(const.SIGENERGY2MQTT_INFLUX_BUCKET))
        _set(influx, "default_measurement", g(const.SIGENERGY2MQTT_INFLUX_DEFAULT_MEASUREMENT))
        _set(influx, "load_hass_history", _bool(g(const.SIGENERGY2MQTT_INFLUX_LOAD_HASS_HISTORY)))
        _set(influx, "include", _str_list(g(const.SIGENERGY2MQTT_INFLUX_INCLUDE)))
        _set(influx, "exclude", _str_list(g(const.SIGENERGY2MQTT_INFLUX_EXCLUDE)))
        _set(influx, "log_level", g(const.SIGENERGY2MQTT_INFLUX_LOG_LEVEL))
        _set(influx, "health_monitoring", _bool(g(const.SIGENERGY2MQTT_INFLUX_HEALTH_MONITORING)))
        _set(influx, "write_timeout", _float(g(const.SIGENERGY2MQTT_INFLUX_WRITE_TIMEOUT)))
        _set(influx, "read_timeout", _float(g(const.SIGENERGY2MQTT_INFLUX_READ_TIMEOUT)))
        _set(influx, "batch_size", _int(g(const.SIGENERGY2MQTT_INFLUX_BATCH_SIZE)))
        _set(influx, "flush_interval", _float(g(const.SIGENERGY2MQTT_INFLUX_FLUSH_INTERVAL)))
        _set(influx, "query_interval", _float(g(const.SIGENERGY2MQTT_INFLUX_QUERY_INTERVAL)))
        _set(influx, "max_retries", _int(g(const.SIGENERGY2MQTT_INFLUX_MAX_RETRIES)))
        _set(influx, "pool_connections", _int(g(const.SIGENERGY2MQTT_INFLUX_POOL_CONNECTIONS)))
        _set(influx, "pool_maxsize", _int(g(const.SIGENERGY2MQTT_INFLUX_POOL_MAXSIZE)))
        _set(influx, "sync_chunk_size", _int(g(const.SIGENERGY2MQTT_INFLUX_SYNC_CHUNK_SIZE)))
        _set(influx, "max_sync_workers", _int(g(const.SIGENERGY2MQTT_INFLUX_MAX_SYNC_WORKERS)))
        if influx:
            result["influxdb"] = influx

        # ── Persistence ──────────────────────────────────────────────────────
        persist: dict[str, Any] = {}
        _set(persist, "mqtt_redundancy", _bool(g(const.SIGENERGY2MQTT_PERSISTENCE_MQTT_REDUNDANCY)))
        _set(persist, "mqtt_state_prefix", g(const.SIGENERGY2MQTT_PERSISTENCE_MQTT_STATE_PREFIX))
        _set(persist, "disk_primary", _bool(g(const.SIGENERGY2MQTT_PERSISTENCE_DISK_PRIMARY)))
        _set(persist, "cache_warmup_timeout", _float(g(const.SIGENERGY2MQTT_PERSISTENCE_CACHE_WARMUP_TIMEOUT)))
        _set(persist, "debug", _bool(g(const.SIGENERGY2MQTT_PERSISTENCE_DEBUG)))
        if persist:
            result["persistence"] = persist

        # ── Health Check ─────────────────────────────────────────────────────
        health_check: dict[str, Any] = {}
        _set(health_check, "enabled", _bool(g(const.SIGENERGY2MQTT_HEALTH_CHECK_ENABLED)))
        _set(health_check, "interval", _int(g(const.SIGENERGY2MQTT_HEALTH_CHECK_INTERVAL)))
        _set(health_check, "timeout", _int(g(const.SIGENERGY2MQTT_HEALTH_CHECK_TIMEOUT)))
        _set(health_check, "start_period", _int(g(const.SIGENERGY2MQTT_HEALTH_CHECK_START_PERIOD)))
        _set(health_check, "retries", _int(g(const.SIGENERGY2MQTT_HEALTH_CHECK_RETRIES)))
        if health_check:
            result["health_check"] = health_check

        # ── Diagnostics ──────────────────────────────────────────────────────
        diagnostics: dict[str, Any] = {}
        _set(diagnostics, "enabled", _bool(g(const.SIGENERGY2MQTT_DIAGNOSTICS_ENABLED)))
        _set(diagnostics, "host", g(const.SIGENERGY2MQTT_DIAGNOSTICS_HOST))
        _set(diagnostics, "port", _int(g(const.SIGENERGY2MQTT_DIAGNOSTICS_PORT)))
        _set(diagnostics, "refresh_interval", _float(g(const.SIGENERGY2MQTT_DIAGNOSTICS_REFRESH_INTERVAL)))
        _set(diagnostics, "allowed_ips", _str_list(g(const.SIGENERGY2MQTT_DIAGNOSTICS_ALLOWED_IPS)))
        _set(diagnostics, "log_level", g(const.SIGENERGY2MQTT_DIAGNOSTICS_LOG_LEVEL))
        if diagnostics:
            result["diagnostics"] = diagnostics

        # ── Cloud ────────────────────────────────────────────────────────────
        cloud: dict[str, Any] = {}
        _set(cloud, "username", g(const.SIGENERGY2MQTT_CLOUD_USERNAME))
        _set(cloud, "password", g(const.SIGENERGY2MQTT_CLOUD_PASSWORD))
        _set(cloud, "region", g(const.SIGENERGY2MQTT_CLOUD_REGION))
        _set(cloud, "discover_inverters", _bool(g(const.SIGENERGY2MQTT_CLOUD_DISCOVER_INVERTERS)))
        _set(cloud, "log_level", g(const.SIGENERGY2MQTT_CLOUD_LOG_LEVEL))
        _set(cloud, "scan_interval", _int(g(const.SIGENERGY2MQTT_SCAN_INTERVAL_CLOUD)))
        _set(cloud, "accept_unofficial_api_risk", _bool(g(const.SIGENERGY2MQTT_CLOUD_ACCEPT_UNOFFICIAL_API_RISK)))
        # The YAML key, so that this value replaces one from the configuration file rather than losing to it
        _set(cloud, "report-email", g(const.SIGENERGY2MQTT_CLOUD_REPORT_EMAIL))
        _set(cloud, "testing_url", g(const.SIGENERGY2MQTT_CLOUD_TESTING_URL))
        if cloud:
            result["cloud"] = cloud

        # ── Auto-discovery ───────────────────────────────────────────────────
        result.update(_auto_discovery_env_values(g, include_modbus_port=True))

        return _use_yaml_keys(self.settings_cls, result)


def _yaml_key(field_name: str, field: FieldInfo) -> str:
    return field.alias or field_name


def _use_yaml_keys(settings_cls: type[BaseSettings], result: dict[str, Any]) -> dict[str, Any]:
    """
    Rename the keys of sections and nested values to the keys used in the YAML file.

    The YAML file uses the hyphenated aliases of the model fields (e.g. ``output-hour``), so a value
    emitted under the field name (e.g. ``output_hour``) would sit beside the YAML value after the
    sources are merged, and pydantic would select the alias (YAML) value. Emitting the YAML keys
    makes the environment value replace the YAML value, as the documented precedence requires.

    Top-level scalars keep their field names: ``Settings.handle_negated_flags`` gives a field name
    precedence over its alias and over the negated YAML options.
    """
    for field_name, field in settings_cls.model_fields.items():
        section_cls = field.annotation
        if not (isinstance(section_cls, type) and issubclass(section_cls, BaseModel)):
            if field_name == "sensor_overrides" and field_name in result:
                # Merge with the YAML sensor overrides per sensor, rather than replacing them wholesale
                result[_yaml_key(field_name, field)] = result.pop(field_name)
            continue
        section = result.pop(field_name, None)
        if not isinstance(section, dict):
            if section is not None:
                result[field_name] = section
            continue
        result[_yaml_key(field_name, field)] = {_yaml_key(key, section_cls.model_fields[key]) if key in section_cls.model_fields else key: value for key, value in section.items()}
    return result


def _auto_discovery_env_values(getenv: Any, include_modbus_port: bool = False) -> dict[str, Any]:
    result: dict[str, Any] = {}
    _set(result, "modbus_auto_discovery", getenv(const.SIGENERGY2MQTT_MODBUS_AUTO_DISCOVERY))
    _set(result, "modbus_auto_discovery_exclude", getenv(const.SIGENERGY2MQTT_MODBUS_AUTO_DISCOVERY_EXCLUDE))
    _set(result, "modbus_auto_discovery_timeout", _float(getenv(const.SIGENERGY2MQTT_MODBUS_AUTO_DISCOVERY_TIMEOUT)))
    _set(result, "modbus_auto_discovery_ping_timeout", _float(getenv(const.SIGENERGY2MQTT_MODBUS_AUTO_DISCOVERY_PING_TIMEOUT)))
    _set(result, "modbus_auto_discovery_retries", _int(getenv(const.SIGENERGY2MQTT_MODBUS_AUTO_DISCOVERY_RETRIES)))
    _set(result, "modbus_auto_discovery_networks", _str_list(getenv(const.SIGENERGY2MQTT_MODBUS_AUTO_DISCOVERY_NETWORKS)))
    _set(result, "modbus_auto_discovery_max_device_id", _int(getenv(const.SIGENERGY2MQTT_MODBUS_AUTO_DISCOVERY_MAX_DEVICE_ID)))
    if include_modbus_port:
        _set(result, "modbus_port", _int(getenv(const.SIGENERGY2MQTT_MODBUS_PORT)))
    return result
