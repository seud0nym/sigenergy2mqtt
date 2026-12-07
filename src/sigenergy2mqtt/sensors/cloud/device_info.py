"""Sensors backed by the per-device cloud information endpoints."""

import math
import re
from datetime import date, time
from typing import Any

from sigenergy2mqtt.cloud.port import CloudControlPort
from sigenergy2mqtt.common import (
    DeviceClass,
    ProtocolVersion,
    ScanIntervalDefault,
    StateClass,
)
from sigenergy2mqtt.config import active_config
from sigenergy2mqtt.sensors.base import CloudSensor, DiscoveryKeys
from sigenergy2mqtt.sensors.cloud.functions import _identity

from .read_only import gateway_sensor_suffix

_UNIT_CLASSES = {
    "A": DeviceClass.CURRENT,
    "V": DeviceClass.VOLTAGE,
    "Hz": DeviceClass.FREQUENCY,
    "kW": DeviceClass.POWER,
    "kVar": DeviceClass.REACTIVE_POWER,
    "kWh": DeviceClass.ENERGY,
    "MWh": DeviceClass.ENERGY,
    "%": DeviceClass.BATTERY,
    "℃": DeviceClass.TEMPERATURE,
    "℉": DeviceClass.TEMPERATURE,
    "°C": DeviceClass.TEMPERATURE,
    "°F": DeviceClass.TEMPERATURE,
}

_NORMALIZED_UNITS = {"kVar": "kvar", "℃": "°C", "℉": "°F"}
_DATE_FORMAT = re.compile(r"(?:yyyy|yy)", re.IGNORECASE)
_DATE_VALUE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CLOCK_VALUE = re.compile(r"^\d{2}:\d{2}(?::\d{2})?$")


class DeviceInfoSnapshot:
    def __init__(self, device_type: int, sn_code: str, static: bool, *, pack_merge: bool = False) -> None:
        self.device_type, self.sn_code, self.static = device_type, sn_code, static
        self.pack_merge = pack_merge
        self._payload: dict[str, Any] | None = None
        self._error: Exception | None = None

    def begin_refresh(self) -> None:
        self._payload = None
        self._error = None

    async def read(self, port: CloudControlPort) -> dict[str, Any]:
        if self._error is not None:
            raise self._error
        if self._payload is None:
            try:
                if self.pack_merge:
                    self._payload = await port.battery_pack_merge_info(self.sn_code)
                else:
                    method = port.device_static_info if self.static else port.device_dynamic_info
                    self._payload = await method(self.device_type, self.sn_code)
            except Exception as exc:
                self._error = exc
                raise
        return self._payload


class DeviceInfoSensor(CloudSensor):
    def __init__(
        self,
        plant_index: int,
        station_id: str,
        sn_code: str,
        param_key: str,
        unit: str,
        snapshot: DeviceInfoSnapshot,
        *,
        static: bool,
    ) -> None:
        suffix = f"{snapshot.device_type}_{sn_code}_{gateway_sensor_suffix(param_key)}"
        object_id, unique_id = _identity(plant_index, station_id, suffix)
        # Some cloud parameters return a date/time format in paramValueUnit.
        # That describes the text value; it is not a numeric unit for HA.
        self._clock_unit = bool(unit and _CLOCK_VALUE.fullmatch(unit))
        self._textual_unit = self._clock_unit or bool(unit and _DATE_FORMAT.search(unit))
        self._param_value_unit = unit
        normalized_unit = None if self._textual_unit else (_NORMALIZED_UNITS.get(unit, unit) or None)
        device_class = None if self._textual_unit else _UNIT_CLASSES.get(unit)
        if self._textual_unit:
            state_class = None
        elif param_key == "Rated Battery Capacity":
            state_class = None
        elif param_key == "Total Discharge Amount":
            state_class = StateClass.TOTAL_INCREASING
        elif unit and not self._textual_unit:
            state_class = StateClass.MEASUREMENT
        else:
            state_class = None
        super().__init__(
            name=param_key,
            object_id=object_id,
            unique_id=unique_id,
            scan_interval=ScanIntervalDefault.LOW if static else active_config.cloud.scan_interval,
            unit=normalized_unit,
            device_class=device_class,
            state_class=state_class,
            icon=None,
            gain=None,
            precision=None,
            protocol_version=ProtocolVersion.N_A,
        )
        self.param_key, self._snapshot, self._polling_coordinator = (
            param_key,
            snapshot,
            snapshot,
        )
        self._static = static
        if static:
            self[DiscoveryKeys.ENTITY_CATEGORY] = "diagnostic"
        else:
            self[DiscoveryKeys.ENABLED_BY_DEFAULT] = True

    async def _read_cloud_state(self, port: CloudControlPort) -> float | str | None:
        payload = await self._snapshot.read(port)
        entries = payload.get("paramInfoVOList" if self._static or self._snapshot.pack_merge else "realTimeInfo", [])
        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, dict) and entry.get("paramKey") == self.param_key:
                value = entry.get("paramValueText")
                if self._textual_unit:
                    if not isinstance(value, str) or not _DATE_VALUE.fullmatch(value):
                        return None
                    try:
                        date.fromisoformat(value)
                    except ValueError:
                        return None
                    if self._clock_unit:
                        clock = entry.get("paramValueUnit")
                        if not isinstance(clock, str) or not _CLOCK_VALUE.fullmatch(clock):
                            return None
                        try:
                            time.fromisoformat(clock)
                        except ValueError:
                            return None
                        return f"{value} {clock}"
                    return value
                if self.unit is not None:
                    if not isinstance(value, (int, float, str)):
                        return None
                    try:
                        number = float(value)
                    except (TypeError, ValueError):
                        return None
                    return number if math.isfinite(number) else None
                return str(value) if value is not None else None
        return None
