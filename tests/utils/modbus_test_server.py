"""Async Modbus TCP test server for sigenergy2mqtt integration testing.

This module starts a pymodbus TCP server that simulates a Sigenergy device.
It pre-populates register values either from a live Modbus source (when a
``.debug_modbus_server.yaml`` config file is present) or from synthesised
random values that fall within each sensor's declared valid range.

When an MQTT broker is configured, the server also subscribes to each sensor's
state topic so that register values track live MQTT updates from a real
installation, enabling mixed live/synthetic test scenarios.

Run directly for manual testing::

    python tests/modbus_test_server.py

or import :func:`run_async_server` and :func:`wait_for_server_start` from
automated test fixtures.

The following environment variables control the operation of the test server:

MODBUS_TEST_SERVER_CLOUD_PASSWORD
    - The password for authenticating to the test Cloud API server
MODBUS_TEST_SERVER_CLOUD_PORT
    - The port on which the test Cloud API server will listen
MODBUS_TEST_SERVER_CLOUD_USERNAME
    - The username for authenticating to the test Cloud API server
MODBUS_TEST_SERVER_FORCE_SENSOR_VALUES_JSON
    - Force the Modbus test server to return the specified values
      e.g. {"PVVoltageSensor": -3, "PVCurrentSensor": -3}
MODBUS_TEST_SERVER_GRID_OUTAGE_DURATION
    - The duration in seconds of a simulated grid outages for testing the Modbus Test server (default: 30 seconds)
MODBUS_TEST_SERVER_GRID_OUTAGE_INITIAL_DELAY (default: 30 seconds)
    - The initial delay in seconds after Modbus test server startup before the grid outage is simulated (default: 30 seconds)
MODBUS_TEST_SERVER_GRID_OUTAGE_REPEATED
    - True if grid outages are to be repeated; False if it is only to occur once (default: True)
MODBUS_TEST_SERVER_GRID_STATUS_INITIAL_STATE
    - The initial state of the grid: 0=On Grid, 1=Off Grid (auto), 2=Off Grid (manual), None=source/random (default: 0)
MODBUS_TEST_SERVER_HOST
    - The interface IP address on which the Modbus test server will listen (default: 0.0.0.0)
MODBUS_TEST_SERVER_INITIAL_FIRMWARE
    - The initial firmware version returned by the test servers
MODBUS_TEST_SERVER_INTERNET_OUTAGE_DURATION
    - The duration in seconds of a simulated internet outage for testing the Cloud API server (default: 30 seconds)
MODBUS_TEST_SERVER_INTERNET_OUTAGE_INITIAL_DELAY
    - The initial delay in seconds after test Cloud API server startup before the internet outage is simulated (default: 30 seconds)
MODBUS_TEST_SERVER_INTERNET_OUTAGE_REPEATED
    - True if internet outages are to be repeated; False if it is only to occur once (default: True)
MODBUS_TEST_SERVER_INTERNET_OUTAGE_STATUS_CODE
    - The status to be returned to clients during the Cloud API simulated internet outage (default: 503)
MODBUS_TEST_SERVER_LOG_LEVEL
    - The Modbus Test server logging level (default: INFO)
MODBUS_TEST_SERVER_MODBUS_HOST
    - The host address of the Modbus server that will be used to populate the test Modbus server, or None if MQTT/random values are to be used
MODBUS_TEST_SERVER_MODBUS_PORT
    - The listening port of the Modbus server that will be used to populate the test Modbus server
MODBUS_TEST_SERVER_MQTT_BROKER
    - The host address of the MQTT broker that will be used to populate the test Modbus server, or None if Modbus/random values are to be used
MODBUS_TEST_SERVER_MQTT_LOG_LEVEL
    - The logging level applied to MQTT messages handle by the CustomMqttHandler (default: INFO)
MODBUS_TEST_SERVER_MQTT_PASSWORD
    - The password for the MQTT broker that will be used to populate the test Modbus server
MODBUS_TEST_SERVER_MQTT_PORT
    - The listening port of the MQTT broker that will be used to populate the test Modbus server (default: 1883)
MODBUS_TEST_SERVER_MQTT_USERNAME
    - The username for the MQTT broker that will be used to populate the test Modbus server
MODBUS_TEST_SERVER_PORT
    - The port on which the Modbus test server will listen (default: 502)
MODBUS_TEST_SERVER_PROTOCOL_VERSION
    - The protocol version that will be applied to the Modbus test server (default: latest version)
MODBUS_TEST_SERVER_REGISTERS_TO_DEBUG
    - A comma separated list of register numbers that will be logged when accessed or updated
MODBUS_TEST_SERVER_SIMULATE_FIRMWARE_UPGRADE
    - True if a firmware upgrade is to be simulated; otherwise False (default: False)
MODBUS_TEST_SERVER_SIMULATE_GRID_OUTAGES
    - True if grid outages are to be simulated; otherwise False (default: False)
MODBUS_TEST_SERVER_SIMULATE_INTERNET_OUTAGE
    - True if an internet outage is to be simulated; otherwise False (default: False)
MODBUS_TEST_SERVER_SIMULATE_POWER_FACTOR_ERRORS
    - True if invalid power factor values are to be returned by the Modbus Test server; otherwise False (default: False)
MODBUS_TEST_SERVER_UPGRADE_FIRMWARE
    - The firmware version that will be returned returned by the test servers after a simulated firmware upgrade
MODBUS_TEST_SERVER_USE_SIMPLIFIED_TOPICS
    - True if simplified topics are used on the source MQTT broker

"""

import asyncio
import copy
import json
import logging
import os
import secrets
import string
import sys
import threading
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, ClassVar

# Need to set a Modbus host otherwise configuration initialisation will launch auto-discovery
os.environ["SIGENERGY2MQTT_MODBUS_HOST"] = "127.0.0.1"
# sys.path manipulation must precede all project-relative imports so that
# running the file directly (python modbus_test_server.py) resolves them correctly.
if __name__ == "__main__":
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from datetime import datetime
from random import randint, uniform

import paho.mqtt.client as mqtt
from aiohttp import web
from paho.mqtt.enums import CallbackAPIVersion, MQTTErrorCode
from pymodbus import FramerType, ModbusControlBlock, ModbusDeviceIdentification
from pymodbus import __version__ as pymodbus_version
from pymodbus.client.mixin import ModbusClientMixin
from pymodbus.constants import ExcCodes
from pymodbus.server import ModbusTcpServer
from pymodbus.simulator import DataType, SimData, SimDevice

from sigenergy2mqtt.common import Constants, DeviceClass, ProtocolVersion
from sigenergy2mqtt.modbus.client import ModbusClient
from sigenergy2mqtt.sensors.base import WriteOnlySensorMixin
from sigenergy2mqtt.sensors.ev.ac_charger_read_only import (
    ACChargerChargingPower,
    ACChargerInputBreaker,
    ACChargerRatedCurrent,
)
from sigenergy2mqtt.sensors.inverter.read_only import (
    DCChargerOutputPower,
    InverterFirmwareVersion,
    InverterModel,
    InverterSerialNumber,
    OutputType,
    PhaseCurrent,
    PhaseVoltage,
    PowerFactor,
    RatedActivePower,
)
from sigenergy2mqtt.sensors.plant.read_only import (
    GridPhaseCurrent,
    GridPhaseVoltage,
    GridStatus,
)
from sigenergy2mqtt.sensors.plant.read_write import RemoteEMS
from tests.utils import get_sensor_instances
from tests.utils.modbus_sensors import (
    AC_CHARGER_SERIAL,
    DC_CHARGER_SERIAL,
    FIRMWARE_VERSION,
    HYBRID_INVERTER_MODEL,
    HYBRID_INVERTER_RATED_ACTIVE_POWER,
    HYBRID_INVERTER_SERIAL,
    PV_INVERTER_MODEL,
    PV_INVERTER_RATED_ACTIVE_POWER,
    PV_INVERTER_SERIAL,
)

logging.getLogger("asyncio").setLevel(logging.CRITICAL)
logging.getLogger("pymodbus.logging").setLevel(logging.CRITICAL)

_logger = logging.getLogger(__name__)
_logger.setLevel(logging.INFO)

# Simulated Modbus response latency bounds (milliseconds).
# _make_trace_pdu targets DELAY_AVG on average, clamping to DELAY_MIN when
# ahead of budget and sampling uniformly up to DELAY_MAX when behind.
DELAY_AVG: int = 15
DELAY_MIN: int = 5
DELAY_MAX: int = 50

# Protocol V2.10 grid sensor phase current/voltage registers (30292~30302).
GRID_SENSOR_PHASE_CURRENT_ADDRESSES = (GridPhaseCurrent.PHASE_A_ADDRESS, GridPhaseCurrent.PHASE_B_ADDRESS, GridPhaseCurrent.PHASE_C_ADDRESS)
GRID_SENSOR_PHASE_VOLTAGE_ADDRESSES = (GridPhaseVoltage.PHASE_A_ADDRESS, GridPhaseVoltage.PHASE_B_ADDRESS, GridPhaseVoltage.PHASE_C_ADDRESS)

UNSIGNED_DATA_TYPES = (ModbusClientMixin.DATATYPE.UINT16, ModbusClientMixin.DATATYPE.UINT32, ModbusClientMixin.DATATYPE.UINT64)

CLOUD_TEST_SERVER_DEFAULT_PORT = 8080
CLOUD_TEST_STATION_ID = 10000000000001
CLOUD_TEST_GATEWAY_SERIAL = "110G12BR00001"
CLOUD_TEST_STATIC_DIR = Path(__file__).parent / "static"
SYNTHESIZED_INVERTER_VALUES = {
    1: {
        InverterModel.ADDRESS: HYBRID_INVERTER_MODEL,
        InverterSerialNumber.ADDRESS: HYBRID_INVERTER_SERIAL,
        RatedActivePower.ADDRESS: HYBRID_INVERTER_RATED_ACTIVE_POWER,
    },
    3: {
        InverterModel.ADDRESS: PV_INVERTER_MODEL,
        InverterSerialNumber.ADDRESS: PV_INVERTER_SERIAL,
        RatedActivePower.ADDRESS: PV_INVERTER_RATED_ACTIVE_POWER,
    },
}


class CloudApiTestServer:
    """Stateful facsimile of the cloud endpoints used by MySigenCloudAdapter."""

    # Gateway transition times, from a mySigen app capture on real hardware
    # (2026-11-07, app polling gateway-status every 2s): going off-grid reached
    # onOffGridStatus 2 between 2.8s and 4.8s after the command, and returning
    # reached onOffGridStatus 0 between 16.8s and 18.8s after it. The plant's
    # Modbus GridStatus changed within one poll of the cloud status each time.
    gateway_off_grid_seconds: ClassVar[float] = 4.0
    gateway_on_grid_seconds: ClassVar[float] = 18.0

    @staticmethod
    def _device_parameters(sn: str, model: str, rating: str, unit: str) -> list[dict[str, str]]:
        rating_name = "Rated Power" if unit == "kW" else "Rated Battery Capacity"
        return [
            {"paramKey": "Device SN", "paramValue": sn, "paramValueText": sn, "paramValueUnit": ""},
            {"paramKey": "Software Version", "paramValue": FIRMWARE_VERSION, "paramValueText": FIRMWARE_VERSION, "paramValueUnit": ""},
            {"paramKey": "Device Model", "paramValue": model, "paramValueText": model, "paramValueUnit": ""},
            {"paramKey": rating_name, "paramValue": f"{rating} {unit}", "paramValueText": rating, "paramValueUnit": unit},
        ]

    def __init__(self, username: str | None, password: str | None) -> None:
        self.internet_available = True
        self.internet_outage_status = web.HTTPServiceUnavailable.status_code
        self.username = username
        self.encrypted_password = None
        if password is not None:
            from sigenergy2mqtt.cloud.vendor.solidfox.sigenergy_cloud.auth import (
                encrypt_password,
            )

            self.encrypted_password = encrypt_password(password)
        self.access_token: str | None = None
        self.refresh_token: str | None = None
        self.operational_mode = 0
        self.profile_id = -1
        self.instant_control: dict[str, Any] = {
            "enable": False,
            "mode": "1",
            "endTime": 1790727664,
        }
        self.station_home_data = {
            "stationId": CLOUD_TEST_STATION_ID,
            "acSnList": [AC_CHARGER_SERIAL],
            "dcSnList": [DC_CHARGER_SERIAL],
        }
        self.available_modes_data = {
            "defaultWorkingModes": [
                {"label": label, "sortOrder": 0, "remarks": "", "value": value}
                for label, value in (
                    ("Maximum Self-Powered", "0"),
                    ("Sigen AI Mode", "1"),
                    ("TOU", "2"),
                    ("Fully Fed to Grid", "5"),
                    ("Remote EMS Mode", "7"),
                )
            ],
            "energyProfileItems": [],
        }
        self.device_topology = {
            "stationId": CLOUD_TEST_STATION_ID,
            "stationStatus": 1,
            "nodeList": [
                {
                    "stationId": CLOUD_TEST_STATION_ID,
                    "snCode": HYBRID_INVERTER_SERIAL,
                    "deviceName": "",
                    "deviceType": 2,
                    "deviceModel": "",
                    "deviceCode": "",
                    "deviceTypeDesc": "Aio",
                    "deviceStatus": 1,
                    "communicateStatus": 2,
                    "batPosition": None,
                    "nodeList": [
                        {
                            "stationId": CLOUD_TEST_STATION_ID,
                            "snCode": HYBRID_INVERTER_SERIAL[3:],
                            "deviceName": "",
                            "deviceType": 3,
                            "deviceModel": "",
                            "deviceCode": "1104002600",
                            "deviceTypeDesc": "Inverter",
                            "deviceStatus": 1,
                            "communicateStatus": 2,
                            "batPosition": 0,
                            "nodeList": [],
                            "deviceOrder": 1,
                            "ratedActivePower": HYBRID_INVERTER_RATED_ACTIVE_POWER,
                            "hasDcCharger": None,
                            "dcRunStatus": None,
                        },
                        {
                            "stationId": CLOUD_TEST_STATION_ID,
                            "snCode": "987B65BC1238",
                            "deviceName": "",
                            "deviceType": 4,
                            "deviceModel": "",
                            "deviceCode": "",
                            "deviceTypeDesc": "Battery",
                            "deviceStatus": 1,
                            "communicateStatus": 2,
                            "batPosition": 1,
                            "nodeList": [],
                            "deviceOrder": 4,
                            "ratedActivePower": None,
                            "hasDcCharger": None,
                        },
                        {
                            "stationId": CLOUD_TEST_STATION_ID,
                            "snCode": "987B65BC1237",
                            "deviceType": 4,
                            "deviceModel": "",
                            "deviceCode": "",
                            "deviceTypeDesc": "Battery",
                            "deviceStatus": 1,
                            "communicateStatus": 2,
                            "batPosition": 2,
                            "nodeList": [],
                            "deviceOrder": 4,
                            "ratedActivePower": None,
                            "hasDcCharger": None,
                            "dcRunStatus": None,
                        },
                        {
                            "stationId": CLOUD_TEST_STATION_ID,
                            "snCode": "987B65BC1236",
                            "deviceType": 4,
                            "deviceModel": "",
                            "deviceCode": "",
                            "deviceTypeDesc": "Battery",
                            "deviceStatus": 1,
                            "communicateStatus": 2,
                            "batPosition": 3,
                            "nodeList": [],
                            "deviceOrder": 4,
                            "ratedActivePower": None,
                            "hasDcCharger": None,
                            "dcRunStatus": None,
                        },
                        {
                            "stationId": CLOUD_TEST_STATION_ID,
                            "snCode": DC_CHARGER_SERIAL,
                            "deviceType": 5,
                            "deviceModel": "",
                            "deviceCode": "Sigen EV DC Charging Module",
                            "deviceTypeDesc": "DC Charger",
                            "deviceStatus": 1,
                            "communicateStatus": 2,
                            "nodeList": [],
                            "deviceOrder": None,
                            "ratedActivePower": None,
                            "hasDcCharger": None,
                            "dcRunStatus": None,
                        },
                        {
                            "stationId": CLOUD_TEST_STATION_ID,
                            "snCode": CLOUD_TEST_GATEWAY_SERIAL,
                            "deviceType": 8,
                            "deviceModel": "",
                            "deviceCode": "",
                            "deviceTypeDesc": "Gateway",
                            "deviceStatus": 1,
                            "communicateStatus": 2,
                            "batPosition": 0,
                            "nodeList": [],
                            "deviceOrder": 5,
                            "ratedActivePower": None,
                            "hasDcCharger": None,
                            "dcRunStatus": None,
                        },
                    ],
                    "deviceOrder": None,
                    "ratedActivePower": HYBRID_INVERTER_RATED_ACTIVE_POWER,
                    "hasDcCharger": True,
                    "dcRunStatus": None,
                },
                {
                    "stationId": CLOUD_TEST_STATION_ID,
                    "snCode": PV_INVERTER_SERIAL,
                    "deviceName": "",
                    "deviceType": 2,
                    "deviceModel": "",
                    "deviceCode": "",
                    "deviceTypeDesc": "Aio",
                    "deviceStatus": 1,
                    "communicateStatus": 2,
                    "batPosition": None,
                    "nodeList": [
                        {
                            "stationId": CLOUD_TEST_STATION_ID,
                            "snCode": PV_INVERTER_SERIAL[3:],
                            "deviceType": 3,
                            "deviceStatus": 1,
                            "communicateStatus": 2,
                            "deviceCode": PV_INVERTER_MODEL,
                            "modelVersionStr": FIRMWARE_VERSION,
                            "ratedActivePower": PV_INVERTER_RATED_ACTIVE_POWER,
                            "nodeList": [],
                        },
                        {
                            "stationId": CLOUD_TEST_STATION_ID,
                            "snCode": AC_CHARGER_SERIAL,
                            "deviceType": 6,
                            "deviceStatus": 1,
                            "communicateStatus": 2,
                            "deviceCode": "Sigen EV AC Charger",
                            "modelVersionStr": FIRMWARE_VERSION,
                            "nodeList": [],
                        },
                    ],
                },
            ],
        }

        self.gateway_info = {
            "parallelNumType": 0,
            "gatewayCabinetType": 0,
            "gatewayDeviceCode": "1111001401",
            "machineModel": None,
            "snCode": CLOUD_TEST_GATEWAY_SERIAL,
            "showSnCode": CLOUD_TEST_GATEWAY_SERIAL,
            "deviceType": 8,
            "communicationStatus": 2,
            "deviceName": "",
            "softVersion": FIRMWARE_VERSION,
            "deviceModel": "Sigen Gateway TP",
            "modelTypeCode": "0",
            "gatewayMacAddress": "02-00-00-00-00-01",
            "deviceCode": "1111001401",
            "gridSideInfoList": [
                {
                    "paramKey": "Phase A Voltage",
                    "paramValue": "233.29 V",
                },
                {
                    "paramKey": "Phase B Voltage",
                    "paramValue": "232.81 V",
                },
                {
                    "paramKey": "Phase C Voltage",
                    "paramValue": "233.04 V",
                },
                {
                    "paramKey": "Phase A Current",
                    "paramValue": "10.76 A",
                },
                {
                    "paramKey": "Phase B Current",
                    "paramValue": "10.31 A",
                },
                {
                    "paramKey": "Phase C Current",
                    "paramValue": "10.54 A",
                },
                {
                    "paramKey": "Voltage Frequency",
                    "paramValue": "49.99 Hz",
                },
                {
                    "paramKey": "Total Active Power",
                    "paramValue": "7.250 kW",
                },
                {
                    "paramKey": "Total Reactive Power",
                    "paramValue": "-1.180 kVar",
                },
                {
                    "paramKey": "Grid Side Contactor Status",
                    "paramValue": "Close",
                },
                {
                    "paramKey": "Maximum Phase A voltage in the past minute",
                    "paramValue": "233.93 V",
                },
                {
                    "paramKey": "Minimum Phase A voltage in the past minute",
                    "paramValue": "231.38 V",
                },
                {
                    "paramKey": "Maximum Phase B voltage in the past minute",
                    "paramValue": "233.47 V",
                },
                {
                    "paramKey": "Minimum Phase B voltage in the past minute",
                    "paramValue": "231.12 V",
                },
                {
                    "paramKey": "Maximum Phase C voltage in the past minute",
                    "paramValue": "233.65 V",
                },
                {
                    "paramKey": "Minimum Phase C voltage in the past minute",
                    "paramValue": "231.26 V",
                },
            ],
            "realTimeInfoVOList": [],
            "newGridSideInfoList": [
                {
                    "paramKey": "Voltage Frequency",
                    "paramValue": "49.99 Hz",
                }
            ],
            "inverterSideInfoList": [],
            "generatorSideInfoList": [],
            "generatorRealTimeInfoVOList": [],
            "extraGeneratorInfoList": [],
            "extraInverterInfoList": [],
            "inverterRealTimeInfoVOList": [],
        }
        inverter_dynamic = [
            ("Active Power", "-6.6", "kW"),
            ("Reactive Power", "0.003", "kVar"),
            ("Phase A Voltage", "225.63", "V"),
            ("Phase B Voltage", "226.14", "V"),
            ("Phase C Voltage", "224.97", "V"),
            ("Phase A Current", "29.58", "A"),
            ("Phase B Current", "29.31", "A"),
            ("Phase C Current", "29.76", "A"),
            ("Grid Frequency", "50.0", "Hz"),
            ("PV Power", "0.53", "kW"),
            ("Internal Temperature", "55.8", "℃"),
        ]
        self.device_dynamic_info = {
            3: {"realTimeInfo": [{"paramKey": key, "paramValue": f"{value} {unit}", "paramValueText": value, "paramValueUnit": unit} for key, value, unit in inverter_dynamic], "dataCurrTimeStamp": ""},
            4: {
                "realTimeInfo": [
                    {"paramKey": key, "paramValue": f"{value}{unit}" if unit == "%" else f"{value} {unit}", "paramValueText": value, "paramValueUnit": unit}
                    for key, value, unit in (("Battery SOC", "72.3", "%"), ("Charging & Discharging Power", "2.236", "kW"), ("Battery Pack Voltage", "30.6", "V"), ("Heating status", "Off", ""))
                ],
                "dataCurrTimeStamp": "",
            },
        }
        self.device_static_info = {
            3: {
                "stationStatus": 1,
                "softwareVersion": FIRMWARE_VERSION,
                "runStatus": 1,
                "findCheck": None,
                "paramInfoVOList": self._device_parameters(HYBRID_INVERTER_SERIAL[3:], "SigenStor EC 6.0 TP", "6.0", "kW"),
            },
            4: {"stationStatus": 1, "softwareVersion": FIRMWARE_VERSION, "runStatus": 1, "findCheck": None, "paramInfoVOList": self._device_parameters("987B65BC1238", "SigenStor BAT 8.0", "8.06", "kWh")},
        }
        self.battery_pack_merge_info = {
            "paramInfoVOList": [
                {"paramKey": "Total Discharge Amount", "paramValue": "2.96 MWh", "paramValueText": "2.96", "paramValueUnit": "MWh"},
                {"paramKey": "Average Cell Voltage", "paramValue": "3.338 V", "paramValueText": "3.338", "paramValueUnit": "V"},
                {"paramKey": "Average Cell Temperature", "paramValue": "25.3 ℃", "paramValueText": "25.3", "paramValueUnit": "℃"},
            ]
        }

        self.grid_export_limit = {
            "enable": True,
            "maxLimitation": "10.000",
            "maxLimitationOwner": "10.000",
            "maxLimitationInstaller": "20.000",
            "isUltra": False,
        }
        self.grid_import_limit = {
            "enable": False,
            "maxLimitation": "",
            "maxLimitationOwner": "",
            "maxLimitationInstaller": "",
            "isUltra": False,
        }
        self.grid_connection_limit = {
            "enable": True,
            "currentLimitation": "32.0",
            "ownerSetLimitation": "32.0",
            "installerSetLimitation": "63.0",
        }
        self.battery_power_limit = {
            "batteryMaxChargingPower": "5.000",
            "batteryMaxDischargingPower": "5.000",
        }
        self.solar_power_limit = {"powerLimit": "6.000"}
        self.statistics_reports: list[dict[str, Any]] = []  # accepted report requests, oldest first
        self.gateway_status = {
            "onOffGridStatus": 0,
            "manualOffGridStatus": 0,
            "isSupportSignal": True,
            "doorStatus": None,
            "onOffGridControlMode": 0,
            "showButton": True,
        }
        self._clock = time.monotonic
        # Deadline, status fields and plant GridStatus applied when the transition in progress ends
        self._gateway_transition: tuple[float, dict[str, int], int] | None = None
        # Writes the plant's Modbus GridStatus register when both servers are running
        self.plant_grid_status_writer: Callable[[int], Awaitable[None]] | None = None
        # Completes a transition at its deadline, even when no cloud request arrives
        self._gateway_transition_timer: asyncio.Task[None] | None = None
        self.battery_export_limitation = {
            "currentEnable": False,
            "ownerSetEnable": None,
            "installerSetEnable": None,
            "nearModify": None,
        }
        # DC charger responses, from mySigen web app captures (issue #355)
        self.dc_charge_mode_supported = True
        self.dc_supported_charge_modes = ["0", "1", "3"]
        self.dc_charge_mode_soc_range = {"socUpperLimit": 100.0, "socLowerLimit": 0.0}
        self.dc_charge_mode = {
            "chargeMode": 1,
            "enableFromPack": False,
            "cutoffSocFromPack": 5.0,
            "allowsDischargePower": 12.5,
            "vehicleDischargeCutoffSoc": 20,
            "minimumDischargeCutoffSoc": 20,
            "maximumDischargeCutoffSoc": 99,
        }
        self.dc_status = 0
        # Fields as captured for issue #384; the values describe an idle charger
        # consistent with the other responses.
        self.dc_charge_realtime = {
            "seccRunState": 0,
            "singleChargePower": 0.0,
            "vehicleSoc": 0.0,
            "pileOutputPower": 0.0,
            "chargingOutputCurrent": 0.0,
            "batteryVoltage": 0.0,
            "timeRemainingOnCharging": 0,
            "timeRemainingStr": "00:00:00",
            "chargingStartTime": 0,
            "totalChargeEnergy": 781.68,
        }
        self.dc_energy_totals = {"monthlyEnergy": 128.24, "weeklyEnergy": 41.63, "lifetimeEnergy": 781.68}
        self.dc_ocpp_status = {
            "ocppLinkStatus": 0,
            "url": "",
            "urlList": [
                {"label": "", "sortOrder": 0, "remarks": "", "value": "wss://ocpp.example.net"},
                {"label": "", "sortOrder": 1, "remarks": "", "value": "ws://192.0.2.1:9000"},
            ],
        }
        self.v2x_discharge_settings = {"dischargeEnable": 0, "hasDisclaimer": False, "hasCar": True, "hasUsed": False}
        self.dc_vehicles = [
            {"id": 4100, "brand": "MG", "model": "MG4", "years": 2026, "batteryCapacity": 64.0, "chargingRatedPower": 0.0, "stationId": str(CLOUD_TEST_STATION_ID), "primaryCar": 1},
            {"id": 5468, "brand": "zeekr", "model": "7x", "years": 2026, "batteryCapacity": 70.0, "chargingRatedPower": 0.0, "stationId": str(CLOUD_TEST_STATION_ID), "primaryCar": 0},
        ]
        unlimited = "4294967.295"
        every_day = [{"whichDay": "1,2,3,4,5,6,7", "startTime": "00:00", "endTime": "24:00"}]

        def pv_priority_entry(loads_type: int, sg_device_type: int | None, priority: int, status: int) -> dict[str, Any]:
            return {
                "loadsType": loads_type,
                "sgDeviceType": sg_device_type,
                "smartLoadsPath": None,
                "smartLoadsName": "",
                "smartLoadsKey": None,
                "smartLoadsStatus": None,
                "priority": priority,
                "status": status,
                "isGroup": False,
                "priorityGroupList": [],
            }

        self.energy_profile_setting = {
            "profileId": None,
            "name": "remote ems",
            "note": "default",
            "batteryGlobalActive": False,
            "batteryAutomationGroupVOList": [
                {
                    "name": "Battery Automation",
                    "activeStatus": 1,
                    "maxChargePower": unlimited,
                    "maxDischargePower": unlimited,
                    "g2BMaxChargePower": unlimited,
                    "b2GMaxDischargePower": unlimited,
                    "chargeCutOffSoc": "100.0",
                    "dischargeCutOffSoc": "0.0",
                    "priorityList": ["pv", "grid"],
                    "winMode": 3,
                    "itemVOList": copy.deepcopy(every_day),
                }
            ],
            "gridGlobalActive": False,
            "gridAutomationGroupVOList": [
                {
                    "name": "Grid Automation",
                    "activeStatus": 1,
                    "maxBuyPower": unlimited,
                    "maxSellPower": unlimited,
                    "priorityList": ["pv", "battery"],
                    "winMode": 0,
                    "itemVOList": copy.deepcopy(every_day),
                }
            ],
            "activeStatus": 0,
            # sgDeviceType 5 is the DC charger and 4 the battery: the higher priority is served first
            "pvPriority": [
                pv_priority_entry(4, None, 5, 2),
                pv_priority_entry(3, None, 4, 2),
                pv_priority_entry(1, 5, 2, 0),
                pv_priority_entry(1, 4, 1, 0),
            ],
            "batteryDischargePriority": ["grid", "pv"],
            "exportLimitation": True,
            "importLimitation": False,
            "maxExportLimitation": "1.500",
            "maxImportLimitation": "",
            "powerLimit": unlimited,
            "chargeSOC": "100.0",
            "dischargeSOC": "0.0",
            "backupSOC": "0.0",
            "batteryMaxChargingPower": unlimited,
            "batteryMaxDischargingPower": unlimited,
            "peakShavingVO": {"controlMode": 0, "shavingSOC": 0.0, "settingList": []},
            "packPreheatingInfoVO": {
                "packPreheatingVOList": [],
                "packPreheatingSwitch": 0,
                "preheatingMode": 1,
                "preHeatingEnablesSwitch": None,
                "isIndustry": False,
                "isAutoModeValid": False,
            },
            "isIndustry": False,
        }

    _EDITABLE_STATE: ClassVar[dict[str, type | tuple[type, ...]]] = {
        "internet_available": bool,
        "internet_outage_status": int,
        "operational_mode": int,
        "profile_id": int,
        "instant_control": dict,
        "station_home_data": dict,
        "available_modes_data": dict,
        "device_topology": dict,
        "gateway_info": dict,
        "gateway_status": dict,
        "grid_export_limit": dict,
        "grid_import_limit": dict,
        "grid_connection_limit": dict,
        "battery_power_limit": dict,
        "solar_power_limit": dict,
        "battery_export_limitation": dict,
        "dc_charge_mode_supported": bool,
        "dc_supported_charge_modes": list,
        "dc_charge_mode_soc_range": dict,
        "dc_charge_mode": dict,
        "dc_status": int,
        "dc_charge_realtime": dict,
        "dc_energy_totals": dict,
        "dc_ocpp_status": dict,
        "v2x_discharge_settings": dict,
        "dc_vehicles": list,
        "energy_profile_setting": dict,
    }

    @staticmethod
    def _success(data: Any = None) -> web.Response:
        return web.json_response({"code": 0, "msg": "Success", "data": data})

    @web.middleware
    async def internet_outage_middleware(self, request: web.Request, handler: Any) -> web.StreamResponse:
        """Reject cloud API requests while an internet outage is active."""
        if not self.internet_available and not request.path.startswith("/cloud-api-test"):
            return web.json_response(
                {
                    "code": self.internet_outage_status,
                    "msg": "Cloud API unavailable due to simulated internet outage",
                },
                status=self.internet_outage_status,
            )
        return await handler(request)

    async def control_dashboard(self, request: web.Request) -> web.FileResponse:
        """Serve the browser UI used to inspect and edit simulated cloud state."""
        return web.FileResponse(CLOUD_TEST_STATIC_DIR / "cloud_api.html")

    async def control_dashboard_script(self, request: web.Request) -> web.FileResponse:
        """Serve testable dashboard behaviour as an ECMAScript module."""
        return web.FileResponse(CLOUD_TEST_STATIC_DIR / "cloud_api.mjs")

    async def get_control_state(self, request: web.Request) -> web.Response:
        """Return every response value that can be changed through the UI."""
        await self._settle_gateway_status()
        return web.json_response({name: getattr(self, name) for name in self._EDITABLE_STATE})

    async def set_control_state(self, request: web.Request) -> web.Response:
        """Replace one editable response value, rejecting unknown or invalid values."""
        name = request.match_info["name"]
        expected_type = self._EDITABLE_STATE.get(name)
        if expected_type is None:
            raise web.HTTPNotFound(text=f"Unknown cloud test value: {name}")
        try:
            value = (await request.json())["value"]
        except (json.JSONDecodeError, KeyError, TypeError):
            raise web.HTTPBadRequest(text='Expected JSON in the form {"value": ...}') from None
        # bool is an int subclass, but accepting it for integer settings makes
        # accidental checkbox updates particularly confusing.
        valid = isinstance(value, expected_type) and not (expected_type is int and isinstance(value, bool))
        if not valid:
            if isinstance(expected_type, tuple):
                expected_names = " or ".join(t.__name__ for t in expected_type)
                raise web.HTTPBadRequest(text=f"{name} must be a {expected_names}")
            raise web.HTTPBadRequest(text=f"{name} must be a {expected_type.__name__}")
        if name == "internet_outage_status" and not 500 <= value <= 599:
            raise web.HTTPBadRequest(text="internet_outage_status must be between 500 and 599")
        setattr(self, name, value)
        if name == "gateway_status":
            self._gateway_transition = None  # the edit replaces any transition in progress
        return web.json_response({"name": name, "value": value})

    async def authenticate(self, request: web.Request) -> web.Response:
        form = await request.post()
        grant_type = form.get("grant_type")
        if grant_type == "password":
            authenticated = self.username is not None and self.encrypted_password is not None and form.get("username") == self.username and form.get("password") == self.encrypted_password
        elif grant_type == "refresh_token":
            authenticated = self.refresh_token is not None and form.get("refresh_token") == self.refresh_token
        else:
            authenticated = False

        if not authenticated:
            return web.json_response(
                {"code": 401, "msg": "Invalid credentials or refresh token"},
                status=401,
            )

        # Rotate both tokens, matching the response shape consumed by OAuthSession
        # for password and refresh-token grants.
        self.access_token = secrets.token_urlsafe(24)
        self.refresh_token = secrets.token_urlsafe(24)
        return self._success({
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expires_in": 3600,
        })

    async def authorized(self, request: web.Request) -> web.Response | None:
        if request.headers.get("Authorization") != f"Bearer {self.access_token}":
            return web.json_response({"code": 401, "msg": "Unauthorized"}, status=401)
        return None

    async def station_home(self, request: web.Request) -> web.Response:
        if (response := await self.authorized(request)) is not None:
            return response
        return self._success(self.station_home_data)

    async def get_device_topology(self, request: web.Request) -> web.Response:
        if (response := await self.authorized(request)) is not None:
            return response
        return self._success(self.device_topology)

    async def get_gateway_info(self, request: web.Request) -> web.Response:
        if (response := await self.authorized(request)) is not None:
            return response
        await self._settle_gateway_status()
        return self._success(self.gateway_info)

    def _set_grid_side_contactor(self, closed: bool) -> None:
        """Report the gateway's grid side contactor as closed (on-grid) or open (off-grid)."""
        for entry in self.gateway_info.get("gridSideInfoList", []):
            if isinstance(entry, dict) and entry.get("paramKey") == "Grid Side Contactor Status":
                entry["paramValue"] = "Close" if closed else "Open"

    async def _write_plant_grid_status(self, value: int) -> None:
        if self.plant_grid_status_writer is not None:
            await self.plant_grid_status_writer(value)

    async def _settle_gateway_status(self) -> None:
        """Apply the final status of a gateway transition once its deadline passes."""
        if self._gateway_transition is not None and self._clock() >= self._gateway_transition[0]:
            _, fields, plant_grid_status = self._gateway_transition
            self.gateway_status.update(fields)
            self._gateway_transition = None
            if self.gateway_status["onOffGridStatus"] == 0:
                self._set_grid_side_contactor(closed=True)
            await self._write_plant_grid_status(plant_grid_status)

    def _start_gateway_transition_timer(self) -> None:
        """Settle the transition in progress at its deadline, independent of polling.

        Without this, the transition would only complete when a cloud request
        arrives, so a client reading only Modbus would never see GridStatus change.
        """
        if self._gateway_transition_timer is None or self._gateway_transition_timer.done():
            self._gateway_transition_timer = asyncio.get_running_loop().create_task(self._settle_gateway_status_when_due())

    async def _settle_gateway_status_when_due(self) -> None:
        while self._gateway_transition is not None:
            # Recheck after each sleep: the deadline belongs to whichever
            # transition is now in progress, and a fake clock may not have advanced.
            await asyncio.sleep(max(0.01, self._gateway_transition[0] - self._clock()))
            await self._settle_gateway_status()

    async def _stop_gateway_transition_timer(self, _app: web.Application | None = None) -> None:
        if (timer := self._gateway_transition_timer) is not None:
            self._gateway_transition_timer = None
            timer.cancel()
            with suppress(asyncio.CancelledError):
                await timer

    async def get_gateway_status(self, request: web.Request) -> web.Response:
        if (response := await self.authorized(request)) is not None:
            return response
        if request.query.get("stationId") != str(self.station_home_data["stationId"]):
            return web.json_response({"code": 400, "msg": "Unknown stationId"}, status=400)
        await self._settle_gateway_status()
        return self._success(self.gateway_status)

    async def send_statistics_report(self, request: web.Request) -> web.Response:
        """Accept a report request shaped like the mySigen app's, and record it."""
        if (response := await self.authorized(request)) is not None:
            return response
        payload = await request.json()
        if str(payload.get("stationId")) != str(self.station_home_data["stationId"]):
            return web.json_response({"code": 400, "msg": "Unknown stationId"}, status=400)
        keys, titles = payload.get("key"), payload.get("titles")
        valid = (
            all(isinstance(payload.get(field), str) and len(payload[field]) == 8 and payload[field].isdigit() for field in ("startDate", "endDate"))
            and payload["startDate"] <= payload["endDate"]
            and isinstance(payload.get("email"), str)
            and "@" in payload["email"]
            and payload.get("dateFlag") in ("0", "1", "2", "3", "4", "5")
            and payload.get("queryType") in (1, 2)
            and isinstance(keys, list)
            and keys
            and isinstance(titles, list)
            and len(titles) == len(keys) + 1
        )
        if not valid:
            return web.json_response({"code": 400, "msg": "Invalid statistics report request"}, status=400)
        self.statistics_reports.append(payload)
        return self._success(True)

    async def update_gateway_on_grid_state(self, request: web.Request) -> web.Response:
        """Start a manual transition: onGridState is 1 to go off-grid, 0 to go on-grid.

        A request that matches the current state, or arrives during a transition,
        succeeds without changing anything. The plant's GridStatus follows what was
        recorded on real hardware: 2 "Off Grid (manual)" while off-grid, 1 "Off Grid
        (auto)" during the return, then 0 "On Grid". The gateway's grid side
        contactor reports "Open" from the off-grid press until back on-grid.
        """
        if (response := await self.authorized(request)) is not None:
            return response
        payload = await request.json()
        if str(payload.get("stationId")) != str(self.station_home_data["stationId"]):
            return web.json_response({"code": 400, "msg": "Unknown stationId"}, status=400)
        on_grid_state = payload.get("onGridState")
        if type(on_grid_state) is not int or on_grid_state not in (0, 1):
            return web.json_response({"code": 400, "msg": "Invalid onGridState"}, status=400)
        await self._settle_gateway_status()
        if self._gateway_transition is None:
            grid_status = self.gateway_status["onOffGridStatus"]
            if on_grid_state == 1 and grid_status == 0:
                self.gateway_status["manualOffGridStatus"] = 1
                self._set_grid_side_contactor(closed=False)
                self._gateway_transition = (self._clock() + self.gateway_off_grid_seconds, {"onOffGridStatus": 2, "manualOffGridStatus": 2}, 2)
                self._start_gateway_transition_timer()
            elif on_grid_state == 0 and grid_status == 2:
                self.gateway_status["onOffGridStatus"] = 1
                self._gateway_transition = (self._clock() + self.gateway_on_grid_seconds, {"onOffGridStatus": 0}, 0)
                self._start_gateway_transition_timer()
                await self._write_plant_grid_status(1)
        return self._success(0)

    async def get_device_info(self, request: web.Request) -> web.Response:
        if (response := await self.authorized(request)) is not None:
            return response
        try:
            device_type = int(request.query["deviceType"])
            data = self.device_static_info if request.match_info["kind"] == "static" else self.device_dynamic_info
            payload = dict(data[device_type])
            if device_type == 4:
                # Each battery response identifies the serial requested by the client.
                payload = copy.deepcopy(payload)
                for entry in payload.get("paramInfoVOList", []):
                    if entry["paramKey"] == "Device SN":
                        entry["paramValue"] = entry["paramValueText"] = request.query.get("snCode", "")
            return self._success(payload)
        except (KeyError, ValueError):
            return web.json_response({"code": 400, "msg": "Invalid device"}, status=400)

    async def get_battery_pack_merge_info(self, request: web.Request) -> web.Response:
        if (response := await self.authorized(request)) is not None:
            return response
        if request.query.get("stationId") != str(self.device_topology["stationId"]) or not request.query.get("snCode"):
            return web.json_response({"code": 400, "msg": "Invalid battery"}, status=400)
        return self._success(copy.deepcopy(self.battery_pack_merge_info))

    async def available_modes(self, request: web.Request) -> web.Response:
        if (response := await self.authorized(request)) is not None:
            return response
        return self._success(self.available_modes_data)

    async def get_operational_mode(self, request: web.Request) -> web.Response:
        if (response := await self.authorized(request)) is not None:
            return response
        return self._success({"currentMode": self.operational_mode, "currentProfileId": self.profile_id})

    async def set_operational_mode(self, request: web.Request) -> web.Response:
        if (response := await self.authorized(request)) is not None:
            return response
        payload = await request.json()
        self.operational_mode = int(payload["operationMode"])
        self.profile_id = int(payload.get("profileId", -1))
        return self._success()

    async def get_instant_control(self, request: web.Request) -> web.Response:
        if (response := await self.authorized(request)) is not None:
            return response
        if self.instant_control["enable"] == True and self.instant_control["endTime"] is not None and self.instant_control["endTime"] < time.time():
            self.instant_control["enable"] = False
        _logger.info(f"get_instant_control: {self.instant_control}")
        return self._success(self.instant_control)

    async def set_instant_control(self, request: web.Request) -> web.Response:
        if (response := await self.authorized(request)) is not None:
            return response
        payload = await request.json()
        _logger.info(f"set_instant_control: {payload}")
        enabled = bool(payload.get("enable"))
        duration = int(payload.get("duration") or 0)
        self.instant_control = {
            "enable": enabled,
            "mode": payload.get("mode") or "1",
            "endTime": int(time.time() + (duration * 60)) if enabled and duration else None,
        }
        return self._success()

    async def get_limit(self, request: web.Request) -> web.Response:
        if (response := await self.authorized(request)) is not None:
            return response
        path = request.path
        setting = (
            "grid_export_limit"
            if "/grid/limitation/export/" in path
            else "grid_import_limit"
            if "/grid/limitation/import/" in path
            else "grid_connection_limit"
            if "/parallel/off/grid/" in path
            else "battery_power_limit"
            if "/battery/limit/" in path
            else "solar_power_limit"
            if "/solar/limit/" in path
            else "battery_export_limitation"
        )
        return self._success(getattr(self, setting))

    async def set_grid_limit(self, request: web.Request) -> web.Response:
        if (response := await self.authorized(request)) is not None:
            return response
        payload = await request.json()
        setting = f"grid_{request.match_info['direction']}_limit"
        state = getattr(self, setting)
        state.update(
            enable=bool(payload["enable"]),
            maxLimitation=payload["maxLimitationOwner"],
            maxLimitationOwner=payload["maxLimitationOwner"],
        )
        return self._success()

    async def set_grid_connection_limit(self, request: web.Request) -> web.Response:
        if (response := await self.authorized(request)) is not None:
            return response
        payload = await request.json()
        self.grid_connection_limit.update(
            enable=bool(payload["enable"]),
            currentLimitation=payload["ownerSetLimitation"],
            ownerSetLimitation=payload["ownerSetLimitation"],
        )
        return self._success()

    async def set_battery_power_limit(self, request: web.Request) -> web.Response:
        if (response := await self.authorized(request)) is not None:
            return response
        payload = await request.json()
        self.battery_power_limit.update(
            batteryMaxChargingPower=payload["batteryMaxChargingPower"],
            batteryMaxDischargingPower=payload["batteryMaxDischargingPower"],
        )
        return self._success()

    async def set_solar_power_limit(self, request: web.Request) -> web.Response:
        if (response := await self.authorized(request)) is not None:
            return response
        payload = await request.json()
        self.solar_power_limit["powerLimit"] = payload["powerLimit"]
        return self._success()

    async def set_battery_export_limitation(self, request: web.Request) -> web.Response:
        if (response := await self.authorized(request)) is not None:
            return response
        payload = await request.json()
        self.battery_export_limitation.update(
            currentEnable=payload["ownerSetEnable"],
            ownerSetEnable=payload["ownerSetEnable"],
        )
        return self._success()

    @staticmethod
    def _bad_request(message: str) -> web.Response:
        return web.json_response({"code": 400, "msg": message}, status=400)

    def _dc_request_error(self, station_id: object, sn: object) -> web.Response | None:
        """Reject requests that name another station or an unknown DC charger."""
        if str(station_id) != str(self.station_home_data["stationId"]):
            return self._bad_request("Unknown stationId")
        if sn not in self.station_home_data.get("dcSnList", []):
            return self._bad_request("Unknown snCode")
        return None

    async def _dc_query_error(self, request: web.Request, *, device_type: bool = False) -> web.Response | None:
        if (response := await self.authorized(request)) is not None:
            return response
        if device_type and request.query.get("deviceType") != "5":
            return self._bad_request("Invalid deviceType")
        return self._dc_request_error(request.query.get("stationId"), request.query.get("snCode"))

    def _surplus_pv_charge_mode(self) -> int:
        """1 while the DC charger is first for surplus PV, otherwise 2 (as observed)."""
        devices = [entry for entry in self.energy_profile_setting.get("pvPriority", []) if entry.get("loadsType") == 1]
        first = max(devices, key=lambda entry: entry.get("priority", 0), default={})
        return 1 if first.get("sgDeviceType") == 5 else 2

    async def get_dc_charge_mode_supported(self, request: web.Request) -> web.Response:
        if (response := await self._dc_query_error(request, device_type=True)) is not None:
            return response
        return self._success(self.dc_charge_mode_supported)

    async def get_dc_supported_charge_modes(self, request: web.Request) -> web.Response:
        if (response := await self._dc_query_error(request, device_type=True)) is not None:
            return response
        return self._success(self.dc_supported_charge_modes)

    async def get_dc_charge_mode_soc_range(self, request: web.Request) -> web.Response:
        if (response := await self.authorized(request)) is not None:
            return response
        if request.query.get("stationId") != str(self.station_home_data["stationId"]):
            return self._bad_request("Unknown stationId")
        return self._success(self.dc_charge_mode_soc_range)

    async def get_dc_charge_mode(self, request: web.Request) -> web.Response:
        if (response := await self._dc_query_error(request)) is not None:
            return response
        return self._success(self.dc_charge_mode)

    async def set_dc_charge_mode(self, request: web.Request) -> web.Response:
        """Apply a charging-mode write in the shape the app sends."""
        if (response := await self.authorized(request)) is not None:
            return response
        payload = await request.json()
        if (response := self._dc_request_error(payload.get("stationId"), payload.get("snCode"))) is not None:
            return response
        mode, enabled, cutoff = payload.get("chargeMode"), payload.get("enableFromPack"), payload.get("cutoffSocFromPack")
        if type(mode) is not int or str(mode) not in self.dc_supported_charge_modes:
            return self._bad_request("Unsupported chargeMode")
        if not isinstance(enabled, bool):
            return self._bad_request("Invalid enableFromPack")
        lower, upper = self.dc_charge_mode_soc_range["socLowerLimit"], self.dc_charge_mode_soc_range["socUpperLimit"]
        if isinstance(cutoff, bool) or not isinstance(cutoff, (int, float)) or not lower <= cutoff <= upper:
            return self._bad_request("Invalid cutoffSocFromPack")
        self.dc_charge_mode.update(chargeMode=mode, enableFromPack=enabled, cutoffSocFromPack=float(cutoff))
        return self._success(True)

    async def set_dc_charge_enabled(self, request: web.Request) -> web.Response:
        """Start (enable=0) or stop (enable=1) charging, as the app's Start/Stop button does.

        The request and response follow the mySigen web app captures supplied for
        issue #384. There, the charger reported Preparing (2) just after a start,
        then insulation detection (10), and Charging (3) about 40 seconds later.
        The response when there is nothing to start or stop has not been captured,
        so every valid request is accepted and simulated: starting reports
        Charging (3) at once, and stopping a charging session reports Ended (6).
        """
        if (response := await self._dc_query_error(request)) is not None:
            return response
        enable = request.query.get("enable")
        if enable not in ("0", "1"):
            return self._bad_request("Invalid enable")
        if enable == "0":
            state = 3
        elif self.dc_status == 3:
            state = 6
        else:
            state = self.dc_status
        self.dc_status = state
        self.dc_charge_realtime["seccRunState"] = state
        return self._success({"successful": True, "errorCode": None, "chargeStartTime": int(time.time()) if enable == "0" else None})

    async def get_dc_surplus_pv_charge_mode(self, request: web.Request) -> web.Response:
        if (response := await self._dc_query_error(request)) is not None:
            return response
        return self._success({"chargeMode": self._surplus_pv_charge_mode(), "maxPowerFromPack": -0.001})

    async def get_dc_status(self, request: web.Request) -> web.Response:
        if (response := await self._dc_query_error(request)) is not None:
            return response
        return self._success(self.dc_status)

    async def get_dc_charge_realtime(self, request: web.Request) -> web.Response:
        if (response := await self._dc_query_error(request)) is not None:
            return response
        return self._success(self.dc_charge_realtime)

    async def get_dc_energy_totals(self, request: web.Request) -> web.Response:
        if (response := await self._dc_query_error(request)) is not None:
            return response
        return self._success(self.dc_energy_totals)

    async def get_dc_ocpp_status(self, request: web.Request) -> web.Response:
        if (response := await self._dc_query_error(request)) is not None:
            return response
        return self._success(self.dc_ocpp_status)

    async def get_v2x_discharge_settings(self, request: web.Request) -> web.Response:
        if (response := await self._dc_query_error(request)) is not None:
            return response
        return self._success(self.v2x_discharge_settings)

    async def get_dc_vehicles(self, request: web.Request) -> web.Response:
        if (response := await self._dc_query_error(request)) is not None:
            return response
        return self._success(self.dc_vehicles)

    async def get_energy_profile_setting(self, request: web.Request) -> web.Response:
        if (response := await self.authorized(request)) is not None:
            return response
        if request.match_info["station_id"] != str(self.station_home_data["stationId"]):
            return self._bad_request("Unknown stationId")
        return self._success(self.energy_profile_setting)

    async def set_energy_profile_setting(self, request: web.Request) -> web.Response:
        """Replace the energy profile, keeping pvPriority entries the request omits.

        The app sends only the loadsType 1 entries of pvPriority; on real hardware
        the other entries were still present afterwards.
        """
        if (response := await self.authorized(request)) is not None:
            return response
        payload = await request.json()
        if str(payload.get("stationId")) != str(self.station_home_data["stationId"]):
            return self._bad_request("Unknown stationId")
        sent = payload.get("pvPriority")
        if not isinstance(sent, list) or not all(isinstance(entry, dict) for entry in sent):
            return self._bad_request("Invalid pvPriority")
        current = {(entry.get("loadsType"), entry.get("sgDeviceType")): entry for entry in self.energy_profile_setting.get("pvPriority", [])}
        if any((entry.get("loadsType"), entry.get("sgDeviceType")) not in current for entry in sent):
            return self._bad_request("Unknown pvPriority device")
        for entry in sent:
            current[(entry.get("loadsType"), entry.get("sgDeviceType"))]["priority"] = entry.get("priority")
        profile = copy.deepcopy(payload)
        profile.pop("stationId", None)
        profile["pvPriority"] = sorted(current.values(), key=lambda entry: (entry["loadsType"] == 1, -entry["priority"]))
        preheating = profile.get("packPreheatingInfoVO")
        previous_preheating = self.energy_profile_setting.get("packPreheatingInfoVO", {})
        if isinstance(preheating, dict) and preheating.get("preheatingMode") is None:
            preheating["preheatingMode"] = previous_preheating.get("preheatingMode")  # null leaves it unchanged
        profile["isIndustry"] = self.energy_profile_setting.get("isIndustry", False)
        self.energy_profile_setting = profile
        return self._success(True)

    def app(self) -> web.Application:
        app = web.Application(middlewares=[self.internet_outage_middleware])
        app.on_cleanup.append(self._stop_gateway_transition_timer)
        app.add_routes([
            web.get("/cloud-api-test", self.control_dashboard),
            web.get("/cloud-api-test/", self.control_dashboard),
            web.get("/cloud-api-test/cloud_api.mjs", self.control_dashboard_script),
            web.get("/cloud-api-test/state", self.get_control_state),
            web.put("/cloud-api-test/state/{name}", self.set_control_state),
            web.post("/auth/oauth/token", self.authenticate),
            web.get("/device/owner/station/home", self.station_home),
            web.get("/device/devicetreepanel/topology", self.get_device_topology),
            # Must precede the {station_id} route, which would otherwise match it.
            web.get("/device/gateway/gateway-status", self.get_gateway_status),
            web.post("/device/gateway/ongrid-state/update", self.update_gateway_on_grid_state),
            web.post("/data-process/station/data/send/statistics/data/new", self.send_statistics_report),
            web.get("/device/gateway/{station_id}", self.get_gateway_info),
            web.get("/device/sigen/device/{kind}/info", self.get_device_info),
            web.get("/device/device/pack/queryPackMergeInfo", self.get_battery_pack_merge_info),
            web.get(
                "/device/energy-profile/mode/all/{station_id}",
                self.available_modes,
            ),
            web.get(
                "/device/energy-profile/mode/current/{station_id}",
                self.get_operational_mode,
            ),
            web.put("/device/energy-profile/mode", self.set_operational_mode),
            web.get(
                "/device/energy-profile/instant/manunal/{station_id}",
                self.get_instant_control,
            ),
            web.put(
                "/device/energy-profile/instant/manunal",
                self.set_instant_control,
            ),
            web.get(
                "/device/energy-profile/grid/limitation/export/{station_id}",
                self.get_limit,
            ),
            web.get(
                "/device/energy-profile/grid/limitation/import/{station_id}",
                self.get_limit,
            ),
            web.put(
                "/device/energy-profile/grid/limitation/{direction}",
                self.set_grid_limit,
            ),
            web.get(
                "/device/energy-profile/parallel/off/grid/{station_id}",
                self.get_limit,
            ),
            web.put(
                "/device/energy-profile/parallel/off/grid",
                self.set_grid_connection_limit,
            ),
            web.get(
                "/device/energy-profile/battery/limit/{station_id}",
                self.get_limit,
            ),
            web.put(
                "/device/energy-profile/battery/limit",
                self.set_battery_power_limit,
            ),
            web.get(
                "/device/energy-profile/solar/limit/{station_id}",
                self.get_limit,
            ),
            web.put(
                "/device/energy-profile/solar/limit",
                self.set_solar_power_limit,
            ),
            web.get(
                "/device/energy-profile/battery/export/limitation/{station_id}",
                self.get_limit,
            ),
            web.put(
                "/device/energy-profile/battery/export/limitation",
                self.set_battery_export_limitation,
            ),
            web.get("/device/energy-profile/setting/{station_id}", self.get_energy_profile_setting),
            web.put("/device/energy-profile/setting", self.set_energy_profile_setting),
            web.get("/device/charge/mode/support", self.get_dc_charge_mode_supported),
            web.get("/device/charge/mode/support/mode", self.get_dc_supported_charge_modes),
            web.get("/device/charge/mode/soc/range", self.get_dc_charge_mode_soc_range),
            web.get("/device/charge/mode/dc", self.get_dc_charge_mode),
            web.post("/device/charge/mode/dc", self.set_dc_charge_mode),
            web.get("/device/dcevse/charge/mode", self.get_dc_surplus_pv_charge_mode),
            web.put("/device/dcevse/charge/start", self.set_dc_charge_enabled),
            web.get("/device/dcevse/status", self.get_dc_status),
            web.get("/device/dcevse/charge/realtime", self.get_dc_charge_realtime),
            web.get("/data-process/dcevse/energy", self.get_dc_energy_totals),
            web.get("/device/dcevse/ocpp/status", self.get_dc_ocpp_status),
            web.get("/device/station-v2x/select", self.get_v2x_discharge_settings),
            web.get("/device/user-car-info/select", self.get_dc_vehicles),
        ])
        return app


@asynccontextmanager
async def run_cloud_api_test_server(host: str, port: int):
    """Run the test cloud API for the lifetime of the context manager."""
    server = CloudApiTestServer(
        os.getenv("MODBUS_TEST_SERVER_CLOUD_USERNAME"),
        os.getenv("MODBUS_TEST_SERVER_CLOUD_PASSWORD"),
    )
    runner = web.AppRunner(server.app())
    await runner.setup()
    await web.TCPSite(runner, host, port).start()
    _logger.info(
        "Cloud API Testing Server listening on http://%s:%s/ (editor at /cloud-api-test)",
        host,
        port,
    )
    try:
        yield server
    finally:
        await runner.cleanup()


class TestConfig:
    log_level: int = logging.INFO

    initial_firmware: str = "V100R001C00SPC112B107G"
    upgrade_firmware: str = "V100R001C00SPC113"
    protocol_version: ProtocolVersion = ProtocolVersion(list(ProtocolVersion)[-1])

    use_simplified_topics: bool = False

    registers_to_debug: ClassVar[list[int]] = []

    simulate_grid_outages: bool = False
    grid_status_initial_state: int | None = None  # 0=On Grid, 1=Off Grid (auto), 2=Off Grid (manual), None=source/random
    grid_outage_initial_delay_seconds: int = 30
    grid_outage_duration_seconds: int = 30
    grid_outage_repeated: bool = True
    simulate_internet_outage: bool = False
    internet_outage_initial_delay_seconds: int = 30
    internet_outage_duration_seconds: int = 30
    internet_outage_repeated: bool = True
    internet_outage_status_code: int = web.HTTPServiceUnavailable.status_code
    simulate_firmware_upgrade: bool = False
    simulate_power_factor_errors: bool = False

    force_sensor_values: ClassVar[dict[str, Any]] = {}  # key: sensor class pattern, value: sensor value


class CustomMqttHandler:
    """Thread-safe MQTT event handler shared across all :class:`CustomDataBlock` instances.

    Paho-MQTT delivers callbacks on its own background thread.  This class
    dispatches incoming messages back onto the asyncio event loop via
    :pymeth:`asyncio.AbstractEventLoop.call_soon_threadsafe`, ensuring that all
    mutations to :class:`CustomDataBlock` state occur on the event-loop thread
    and are free of data races.

    Attributes:
        connected: ``True`` once the client has successfully connected to the
            broker (and re-connected after any disconnect).
    """

    def __init__(self, loop: asyncio.AbstractEventLoop, log_level: int = logging.INFO):
        """Initialise the handler.

        Args:
            loop: The running asyncio event loop.  Used to schedule message
                handler callbacks on the correct thread.
            log_level: Logging verbosity for this handler's private logger.
        """
        self.connected = False
        self._topics = {}
        self._loop = loop
        self._reconnect_lock = threading.Lock()
        self._logger = logging.getLogger("CustomMqttHandler")
        self._logger.setLevel(log_level)

    def on_reconnect(self, client: mqtt.Client) -> None:
        """Re-subscribe to all registered topics after a (re-)connection.

        Safe to call from any thread.  Uses a double-checked lock so that only
        the first caller after a disconnect performs the re-subscription work.

        Args:
            client: The connected Paho MQTT client.
        """
        if not self.connected:
            with self._reconnect_lock:
                if not self.connected:
                    self.connected = True
                    if len(self._topics) > 0:
                        self._logger.info("Reconnected to mqtt")
                        for topic in self._topics:
                            result = client.unsubscribe(topic)
                            self._logger.debug(f"on_reconnect: unsubscribe('{topic}') -> {result}")
                            result = client.subscribe(topic)
                            self._logger.debug(f"on_reconnect: subscribe('{topic}') -> {result}")

    def on_message(self, topic: str, payload: str) -> None:
        """Route an incoming MQTT message to all registered handlers for *topic*.

        Called from the Paho background thread.  Each handler is dispatched via
        :pymeth:`asyncio.AbstractEventLoop.call_soon_threadsafe` so that
        :class:`CustomDataBlock` state is only ever mutated on the event-loop
        thread.

        Args:
            topic: The MQTT topic on which the message arrived.
            payload: The decoded message payload as a string.
        """
        value = str(payload).strip()
        if value and topic in self._topics:
            for method in self._topics[topic]:
                self._logger.debug(f"on_message: {method.__func__.__qualname__}('{topic}', {value})")
                # Dispatch back onto the asyncio event loop so that all
                # access to CustomDataBlock state happens on a single thread,
                # eliminating data races between the MQTT thread and asyncio.
                self._loop.call_soon_threadsafe(method, topic, value, self._logger.isEnabledFor(logging.DEBUG))

    def register(self, client: mqtt.Client, topic: str, handler) -> tuple[MQTTErrorCode, int | None]:
        """Subscribe *client* to *topic* and register *handler* for incoming messages.

        Multiple handlers may be registered for the same topic; all will be
        called in registration order for each message.

        Args:
            client: The Paho MQTT client to subscribe.
            topic: The MQTT topic string to subscribe to.
            handler: A bound method with signature
                ``(topic: str, value: str, debug: bool) -> None``.

        Returns:
            The ``(MQTTErrorCode, mid)`` tuple returned by :pymeth:`mqtt.Client.subscribe`.
        """
        if topic not in self._topics:
            self._topics[topic] = []
        self._topics[topic].append(handler)
        return client.subscribe(topic)


class LatencyBudget:
    """Internal helper to track simulated latency across all devices on a server."""

    def __init__(self) -> None:
        self.total_sleep_ms: int = 0
        self.request_count: int = 0


def _make_trace_pdu(_context: dict[int, "CustomDataBlock"]) -> Any:
    """Return a synchronous ``trace_pdu`` callback for :class:`ModbusTcpServer`.

    In pymodbus 3.13.0 trace hooks called from the transport layer must be
    synchronous.  Latency simulation and write-lock tracking have been
    moved to the async ``SimDevice.action`` callback returned by
    :meth:`CustomDataBlock._make_device_action`.

    Returns:
        A synchronous callable with signature ``(is_response: bool, pdu) -> pdu``.
    """

    def trace_pdu(_is_response: bool, pdu: Any) -> Any:
        return pdu

    return trace_pdu


def _make_control_block() -> ModbusControlBlock:
    """Return a control block holding the identity of the test server.

    Since pymodbus 3.17.0 the identity (and the diagnostic counters) belong to
    each :class:`SimDevice` rather than to the server, so every device needs its
    own control block.
    """
    return ModbusControlBlock(
        identity=ModbusDeviceIdentification(
            info_name={
                "VendorName": "seud0nym",
                "ProductCode": "sigenergy2mqtt",
                "VendorUrl": "https://github.com/seud0nym/sigenergy2mqtt/",
                "ProductName": "sigenergy2mqtt Testing Modbus Server",
                "ModelName": "sigenergy2mqtt Testing Modbus Server",
                "MajorMinorRevision": pymodbus_version,
            }
        )
    )


class CustomDataBlock:
    """Modbus data store for a single device address.

    Wraps register storage with:

    * Sensor-aware reads and writes — register values are decoded and encoded
      using each sensor's own ``state2raw`` / ``convert_to_registers`` logic.
    * MQTT integration — when an MQTT client is supplied, each publishable
      sensor subscribes to its ``state_topic`` so that live values from a real
      installation flow into the simulated registers.
    * Simulated latency — injected globally via the server's ``trace_pdu``
      callback returned by :func:`_make_trace_pdu`.
    * Write-lock semantics — addresses written through the Modbus protocol are
      permanently shielded from MQTT overwrite (tracked in ``trace_pdu``),
      and addresses written by simulation helpers are locked via
      :meth:`force_set_registers`.
    * Phase mirroring — Phase A voltage and current are automatically mirrored
      to phases B and C via the :class:`SimDevice` ``action`` callback; the
      same mirroring occurs during initialisation in :meth:`_set_value`.
    * RemoteEMS write gate — when the RemoteEMS register is disabled (``0``),
      writes to availability-controlled sensors are rejected.  The
      :class:`SimDevice` ``action`` (see :meth:`_make_device_action`) returns
      :attr:`ExcCodes.ILLEGAL_ADDRESS` directly, which pymodbus translates into
      a Modbus exception response and prevents the write from being committed
      to the register store — matching the behaviour of the real device exactly.
    """

    def __init__(self, device_address: int, mqtt_client: mqtt.Client | None, latency_budget: LatencyBudget):
        """Initialise an empty data block for *device_address*.

        Args:
            device_address: The Modbus slave/unit ID this block represents.
            mqtt_client: A connected Paho MQTT client used to subscribe to
                sensor state topics, or ``None`` to disable MQTT integration.
            latency_budget: Shared state used to coordinate simulated latency
                across all devices on the same server.
        """
        # Raw uint16 register values used to seed SimData during build_sim_device().
        # Only mutated during the initialisation phase (before the server starts).
        self._initial_registers: dict[int, int] = {}
        self.device_address = device_address
        self.addresses: dict[int, Any] = {}
        self._topics: dict[str, Any] = {}
        # A set of addresses written via the Modbus protocol or test helpers.
        # Once an address is added it is kept for the server's lifetime so that
        # MQTT updates from the real data source never overwrite deliberately set values.
        self._written_addresses: set[int] = set()
        self._mqtt_client = mqtt_client
        self._latency_budget = latency_budget
        # Set to True immediately before internal async_setValues calls (MQTT
        # updates and simulation helpers) so that the SimDevice action bypasses
        # the RemoteEMS gate and does not perform mirroring that is already
        # applied explicitly by the caller.  Safe without locking because
        # asyncio is single-threaded and the call chain from async_setValues to
        # the action contains no I/O suspension points.
        self._internal_write: bool = False
        # Populated in run_async_server() after ModbusTcpServer is created but
        # before serve_forever() is called.  Required by _async_set_value() and
        # force_set_registers() so they can call server.context.async_setValues().
        self._server: ModbusTcpServer | None = None

    # ── SimData / SimDevice construction ──────────────────────────────────────

    def _make_device_action(self) -> Any:
        """Return the async ``action`` callable for the :class:`SimDevice`.

        In pymodbus 3.13.0 the ``action`` lives on :class:`SimDevice`, not on
        individual :class:`SimData` entries.  It is invoked for **every** read
        and write request addressed to the device, receiving the full register
        snapshot for the requested range.

        The action signature required by pymodbus is::

            async def action(
                func_code: int,            # Modbus function code of the request
                start_address: int,        # address of current_registers[0]
                address: int,              # address from the request
                count: int,                # register count from the request
                current_registers: list[int],         # live register values (mutable)
                set_values: list[int] | list[bool] | None,  # None for reads
            ) -> None | ExcCodes

        Returning :attr:`ExcCodes.ILLEGAL_ADDRESS` causes pymodbus to send a
        Modbus exception response to the client **and** discard the write.

        Responsibilities handled here (write path only, i.e. ``set_values is
        not None``):

        * **RemoteEMS write gate** — if the request address maps to a sensor
          that is availability-controlled by :class:`RemoteEMS` and the
          RemoteEMS register currently reads ``0``, returns
          :attr:`ExcCodes.ILLEGAL_ADDRESS`.  Internal writes (MQTT updates,
          simulation helpers) set :attr:`_internal_write` to ``True`` to
          bypass this gate.
        * **Phase A mirroring** — when Phase A voltage or current registers are
          written by an external Modbus client, the same values are replicated
          to the Phase B and C register addresses.  Internal writes skip this
          because :meth:`_async_set_value` performs the mirroring itself.
        * **PV-string mirroring** — PV-string 1 voltage/current writes are
          replicated to all 36 string addresses.  Same internal-write exemption
          applies.

        Returns:
            An async callable matching the pymodbus ``SimDevice.action``
            signature.
        """
        block = self
        dev_addr = self.device_address

        # Pre-compute address sets for fast membership tests inside the action.
        gated_addrs: set[int] = {addr for addr, sensor in block.addresses.items() if hasattr(sensor, "_availability_control_sensor") and isinstance(sensor._availability_control_sensor, RemoteEMS)}
        all_reserved_addrs: dict[int, Any] = {}
        for addr, sensor in block.addresses.items():
            if sensor.__class__.__name__.startswith("Reserved"):
                for i in range(sensor.count):
                    all_reserved_addrs[addr + i] = sensor

        async def _action(
            func_code: int,
            start_address: int,
            address: int,
            count: int,
            current_registers: list[int],
            set_values: list[int] | list[bool] | None,
        ) -> None | ExcCodes:
            # ── Internal writes ────────────────────────────────────────────
            # MQTT updates and simulation helpers bypass latency, write-locking,
            # and the RemoteEMS gate.
            if block._internal_write:
                return None

            # ── Debug logging ──────────────────────────────────────────────
            # Log external Modbus requests if they target a register specified for debugging.
            if _logger.isEnabledFor(logging.DEBUG) and (0 in TestConfig.registers_to_debug or any(addr in TestConfig.registers_to_debug for addr in range(address, address + count))):
                is_write = set_values is not None
                prefix = f"#{dev_addr} {'WRITE ' if is_write else 'READ  '} @{address}"
                if count > 1:
                    prefix += f"-{address + count - 1}"

                if is_write:
                    values_str = f" values={set_values}"
                else:
                    offset = address - start_address
                    values_str = f" values={current_registers[offset : offset + count]}"

                _logger.debug(f"{prefix} (count={count}){values_str}")

            # ── Reserved registers ─────────────────────────────────────────
            # Specific requests for reserved registers (not as part of a bulk
            # pre-read) must return ILLEGAL_ADDRESS.  A bulk read is assumed
            # if the request spans beyond the bounds of the reserved sensor.
            if address in all_reserved_addrs:
                sensor = all_reserved_addrs[address]
                # If the request is fully contained within this reserved sensor, reject it.
                if (address + count) <= (sensor.address + sensor.count):
                    return ExcCodes.ILLEGAL_ADDRESS

            # ── AC Charger Grid Outage Simulation ─────────────────────────
            # If the grid is down (initial state 1 or 2), AC charger registers
            # fail to respond, provided that the current GridStatus register
            # matches that initial state.
            if set_values is None and TestConfig.grid_status_initial_state in (1, 2) and any(32000 <= addr <= 32014 for addr in range(address, address + count)) and block._server is not None:
                grid_status = await block._server.context.async_getValues(Constants.PLANT_DEVICE_ADDRESS, 0x03, GridStatus.ADDRESS, 1)
                if isinstance(grid_status, list) and grid_status and grid_status[0] == TestConfig.grid_status_initial_state:
                    return ExcCodes.DEVICE_FAILURE

            # ── Simulated latency ──────────────────────────────────────────
            budget = block._latency_budget
            budget.request_count += 1
            if (budget.total_sleep_ms + DELAY_MIN) / budget.request_count > DELAY_AVG:
                sleep_ms = DELAY_MIN
            else:
                sleep_ms = randint(DELAY_MIN, DELAY_MAX)
            budget.total_sleep_ms += sleep_ms
            await asyncio.sleep(sleep_ms / 1000)

            # ── Write-lock tracking ────────────────────────────────────────
            # For external Modbus-protocol writes, lock the addresses so
            # subsequent MQTT updates cannot overwrite them.
            if set_values is not None:
                for i in range(count):
                    block._written_addresses.add(address + i)

            # ── RemoteEMS write gate ───────────────────────────────────────
            # For external Modbus-protocol writes to gated sensors, check
            # whether RemoteEMS is enabled.  If disabled, reject the write
            # and let pymodbus send ILLEGAL_ADDRESS to the client.
            if set_values is not None and address in gated_addrs and block._server is not None:
                ems = await block._server.context.async_getValues(dev_addr, 0x03, RemoteEMS.ADDRESS, 1)
                if isinstance(ems, list) and ems and ems[0] == 0:
                    return ExcCodes.ILLEGAL_ADDRESS

            # ── Phase / PV-string mirroring ────────────────────────────────
            # Replicate external Modbus-protocol writes to the mirror
            # addresses.  Internal writes bypass this (handled by the caller).
            if set_values is None or block._server is None:
                return None
            ctx = block._server.context
            reg_values = list(set_values)

            if address == PhaseVoltage.PHASE_A_ADDRESS:
                block._internal_write = True
                try:
                    for i, v in enumerate(reg_values):
                        await ctx.async_setValues(dev_addr, 0x10, PhaseVoltage.PHASE_B_ADDRESS + i, [v])
                        await ctx.async_setValues(dev_addr, 0x10, PhaseVoltage.PHASE_C_ADDRESS + i, [v])
                finally:
                    block._internal_write = False

            elif address == PhaseCurrent.PHASE_A_ADDRESS:
                block._internal_write = True
                try:
                    for i, v in enumerate(reg_values):
                        await ctx.async_setValues(dev_addr, 0x10, PhaseCurrent.PHASE_B_ADDRESS + i, [v])
                        await ctx.async_setValues(dev_addr, 0x10, PhaseCurrent.PHASE_C_ADDRESS + i, [v])
                finally:
                    block._internal_write = False

            elif address == 31027:
                block._internal_write = True
                try:
                    for target_addr, target_sensor in block.addresses.items():
                        if target_addr != address and "PV" in target_sensor.name and "Voltage" in target_sensor.name:
                            await ctx.async_setValues(dev_addr, 0x10, target_addr, reg_values[:1])
                finally:
                    block._internal_write = False

            elif address == 31028:
                block._internal_write = True
                try:
                    for target_addr, target_sensor in block.addresses.items():
                        if target_addr != address and "PV" in target_sensor.name and "Current" in target_sensor.name:
                            await ctx.async_setValues(dev_addr, 0x10, target_addr, reg_values[:1])
                finally:
                    block._internal_write = False

            return None

        return _action

    def build_sim_device(self) -> SimDevice:
        """Build and return a :class:`SimDevice` from all registered sensors.

        Each non-reserved sensor becomes a :class:`SimData` entry using
        ``DataType.REGISTERS`` (raw uint16 register storage) with initial
        values pre-populated from :attr:`_initial_registers`.

        Reserved addresses are intentionally omitted so that pymodbus returns a
        Modbus ``ILLEGAL_ADDRESS`` exception for any client request targeting them.

        The device-level ``action`` callback (produced by
        :meth:`_make_device_action`) is attached to handle RemoteEMS write
        gating and phase/PV-string mirroring for externally-sourced writes.

        Returns:
            A :class:`SimDevice` configured with a shared register block
            covering all non-reserved sensors for this device address.
        """
        sim_data_list: list[SimData] = []
        for address, sensor in self.addresses.items():
            # DataType.REGISTERS packs each value with struct.pack(">H", v),
            # i.e. unsigned uint16 (0–65535).  _initial_registers already holds
            # raw uint16 values in that range, so no conversion is needed.
            # count is intentionally omitted (defaults to 1) because it means
            # "repeat the values list N times", not "number of registers" — the
            # values list already contains exactly sensor.count register words.
            values = [self._initial_registers.get(address + i, 0) for i in range(sensor.count)]
            sim_data_list.append(
                SimData(
                    address,
                    datatype=DataType.REGISTERS,
                    values=values,
                )
            )
        return SimDevice(
            id=self.device_address,
            simdata=sim_data_list,
            action=self._make_device_action(),
            mcb=_make_control_block(),
        )

    # ── Value encoding / writing ──────────────────────────────────────────────

    def _set_value(self, sensor: Any, value: float | str, source: str = "", debug: bool = False) -> None:
        """Encode *value* using *sensor*'s conversion logic and cache it in :attr:`_initial_registers`.

        Called only during the **initialisation** phase (inside :meth:`add_sensor`)
        before the server has started.  The cached values are baked into
        :class:`SimData` objects when :meth:`build_sim_device` is called.

        Post-initialisation writes (MQTT updates, simulation helpers) use
        :meth:`_async_set_value` and :meth:`force_set_registers` respectively,
        both of which write through ``server.context.async_setValues``.

        Addresses that were previously written through the test interface
        (i.e. present in :attr:`_written_addresses`) are silently skipped so
        that MQTT updates from the real data source cannot overwrite test values.

        For :attr:`PhaseVoltage.PHASE_A_ADDRESS` and
        :attr:`PhaseCurrent.PHASE_A_ADDRESS` the encoded registers are also
        mirrored to phases B and C in the initial cache.

        Args:
            sensor: The sensor descriptor whose encoding rules to use.
            value: The human-readable state value to store.
            source: An optional label included in debug log messages to
                identify where the value originated (e.g. ``"mqtt::some/topic"``).
            debug: When ``True``, emit a debug log entry even if the sensor's
                own ``debug_logging`` flag is not set.
        """
        address = sensor.address
        if address in self._written_addresses:
            return
        if sensor.data_type == ModbusClientMixin.DATATYPE.STRING:
            registers = ModbusClientMixin.convert_to_registers(value, sensor.data_type)
            if len(registers) < sensor.count:
                registers.extend([0] * (sensor.count - len(registers)))
            elif len(registers) > sensor.count:
                registers = registers[: sensor.count]
        else:
            raw = sensor.state2raw(value)
            registers = ModbusClientMixin.convert_to_registers(raw, sensor.data_type)
        if len(registers) != sensor.count:
            raise ValueError(
                f"#{self.device_address} _set_value({sensor.name}, {value}) [{registers=} address={sensor.address} {source=}] Expected {sensor.count} registers for sensor {sensor.name}, got {len(registers)}"
            )
        if debug or sensor.debug_logging:
            prefix = f"#{self.device_address} UPDATE @{sensor.address}"
            if sensor.count > 1:
                prefix += f"-{sensor.address + sensor.count - 1}"
            _logger.debug(f"{prefix} (count={sensor.count}) values={registers} {source=}")
        for i in range(sensor.count):
            self.setValues(address + i, registers[i])

        # Phase mirroring in the initial register cache.  At runtime this is
        # handled by the SimDevice action returned from _make_device_action().
        if address == PhaseVoltage.PHASE_A_ADDRESS:
            for i in range(sensor.count):
                self.setValues(PhaseVoltage.PHASE_B_ADDRESS + i, registers[i])
                self.setValues(PhaseVoltage.PHASE_C_ADDRESS + i, registers[i])
        elif address == PhaseCurrent.PHASE_A_ADDRESS:
            for i in range(sensor.count):
                self.setValues(PhaseCurrent.PHASE_B_ADDRESS + i, registers[i])
                self.setValues(PhaseCurrent.PHASE_C_ADDRESS + i, registers[i])

        # PV string mirroring in the initial register cache.  Safely targets
        # only other PV string sensors using name-based matching.
        if address == 31027:
            for target_addr, target_sensor in self.addresses.items():
                if target_addr != address and "PV" in target_sensor.name and "Voltage" in target_sensor.name:
                    self.setValues(target_addr, registers[0])
        elif address == 31028:
            for target_addr, target_sensor in self.addresses.items():
                if target_addr != address and "PV" in target_sensor.name and "Current" in target_sensor.name:
                    self.setValues(target_addr, registers[0])

    async def _async_set_value(self, sensor: Any, value: float | str, source: str = "", debug: bool = False) -> None:
        """Async counterpart to :meth:`_set_value` for **post-initialisation** writes.

        Used exclusively by the MQTT message handler (:meth:`_handle_mqtt_message`)
        to propagate live register values from the real installation into the
        running server's SimData store.

        Skips the write if *sensor*'s address is in :attr:`_written_addresses`
        (i.e. has been written by a Modbus-protocol client or a simulation
        helper) so that test-controlled values are never overwritten.

        Sets :attr:`_internal_write` to ``True`` around the
        ``context.async_setValues`` calls so that the :class:`SimDevice` action
        bypasses the RemoteEMS gate (MQTT updates must always go through) and
        does not re-apply mirroring (handled explicitly below).

        Phase and PV-string mirroring is applied directly here so that the
        mirror addresses are also updated atomically in the same event-loop
        turn as the primary write.

        Args:
            sensor: The sensor descriptor whose encoding rules to use.
            value: The human-readable state value received from MQTT.
            source: Label included in debug log messages (e.g. ``"mqtt::topic"``).
            debug: When ``True``, emit a debug log entry.
        """
        address = sensor.address
        if address in self._written_addresses:
            return
        if self._server is None:
            return
        ctx = self._server.context
        if sensor.data_type == ModbusClientMixin.DATATYPE.STRING:
            registers = ModbusClientMixin.convert_to_registers(value, sensor.data_type)
            if len(registers) < sensor.count:
                registers.extend([0] * (sensor.count - len(registers)))
            elif len(registers) > sensor.count:
                registers = registers[: sensor.count]
        else:
            raw = sensor.state2raw(value)
            registers = ModbusClientMixin.convert_to_registers(raw, sensor.data_type)
        if len(registers) != sensor.count:
            raise ValueError(
                f"#{self.device_address} _async_set_value({sensor.name}, {value}) [{registers=} address={sensor.address} {source=}]"
                f" Expected {sensor.count} registers for sensor {sensor.name}, got {len(registers)}"
            )
        if debug or sensor.debug_logging:
            prefix = f"#{self.device_address} UPDATE @{sensor.address}"
            if sensor.count > 1:
                prefix += f"-{sensor.address + sensor.count - 1}"
            _logger.debug(f"{prefix} (count={sensor.count}) values={registers} {source=}")
        self._internal_write = True
        try:
            await ctx.async_setValues(self.device_address, 0x10, address, registers)
            # Phase / PV-string mirroring for MQTT-sourced updates.
            if address == PhaseVoltage.PHASE_A_ADDRESS:
                for i in range(sensor.count):
                    await ctx.async_setValues(self.device_address, 0x10, PhaseVoltage.PHASE_B_ADDRESS + i, [registers[i]])
                    await ctx.async_setValues(self.device_address, 0x10, PhaseVoltage.PHASE_C_ADDRESS + i, [registers[i]])
            elif address == PhaseCurrent.PHASE_A_ADDRESS:
                for i in range(sensor.count):
                    await ctx.async_setValues(self.device_address, 0x10, PhaseCurrent.PHASE_B_ADDRESS + i, [registers[i]])
                    await ctx.async_setValues(self.device_address, 0x10, PhaseCurrent.PHASE_C_ADDRESS + i, [registers[i]])

            if address == 31027:
                for target_addr, target_sensor in self.addresses.items():
                    if target_addr != address and "PV" in target_sensor.name and "Voltage" in target_sensor.name:
                        await ctx.async_setValues(self.device_address, 0x10, target_addr, [registers[0]])
            elif address == 31028:
                for target_addr, target_sensor in self.addresses.items():
                    if target_addr != address and "PV" in target_sensor.name and "Current" in target_sensor.name:
                        await ctx.async_setValues(self.device_address, 0x10, target_addr, [registers[0]])
        finally:
            self._internal_write = False

    async def get_registers(self, address: int, count: int) -> list[int] | None:
        """Return the *count* raw registers at *address*, or ``None`` if unavailable."""
        if self._server is None:
            return None
        values = await self._server.context.async_getValues(self.device_address, 0x03, address, count)
        return list(values) if isinstance(values, list) else None

    async def force_set_registers(self, address: int, values: list[int]) -> None:
        """Write *values* to *address* directly, bypassing all write-lock checks.

        Intended for test simulation helpers (:func:`simulate_grid_outage`,
        :func:`simulate_firmware_version_upgrade`) that need to override register
        values unconditionally.  The address is added to :attr:`_written_addresses`
        so that subsequent MQTT updates from the live data source do not overwrite it.

        Sets :attr:`_internal_write` to ``True`` around the write so the
        :class:`SimDevice` action bypasses the RemoteEMS gate.

        Args:
            address: Starting register address.
            values: Raw uint16 register values to write.
        """
        if self._server is None:
            _logger.warning(f"#{self.device_address} force_set_registers({address}, {values}) called before server is initialised")
            return
        self._written_addresses.add(address)
        if self.addresses.get(address) and self.addresses[address].debug_logging:
            _logger.debug(f"#{self.device_address} force_set_registers({address}, {values})")
        self._internal_write = True
        try:
            await self._server.context.async_setValues(self.device_address, 0x10, address, values)
        finally:
            self._internal_write = False

    def _handle_mqtt_message(self, topic: str, value: str, debug: bool = False) -> None:
        """Update the register for *topic*'s sensor from an incoming MQTT message.

        Called on the asyncio event-loop thread via
        :pymeth:`CustomMqttHandler.on_message`.  Schedules :meth:`_async_set_value`
        as an asyncio task so the coroutine can await ``server.context.async_setValues``.

        Args:
            topic: The MQTT topic that received a message.
            value: The decoded payload string.
            debug: Forwarded to :meth:`_async_set_value` to control debug logging.
        """
        sensor = self._topics.get(topic)
        if sensor is None:
            return
        asyncio.ensure_future(self._async_set_value(sensor, value, f"mqtt::{topic}", debug=debug))

    def setValues(self, address: int, values: int | list[int] | list[bool]) -> None:
        """Cache raw uint16 values in :attr:`_initial_registers` during initialisation."""
        if not isinstance(values, list):
            values = [values]
        for i, v in enumerate(values):
            self._initial_registers[address + i] = v

    def _get_initial_value(self, sensor: Any) -> tuple[Any, str]:
        """Determine the initial register value and its source label for *sensor*.

        Applies the following priority order:

        1. Write-only sensors (:class:`WriteOnlySensorMixin`) — always returns the
           ``value_off`` payload value (default ``0``) so that the register is
           seeded with a valid, encodeable initial value in :class:`SimData`.
           Without this the generic path would call ``state2raw`` with an
           arbitrary float, producing garbage or an exception, and leave the
           address absent from :attr:`_initial_registers` — causing pymodbus to
           return ``ILLEGAL_ADDRESS`` for any subsequent Modbus write.
        2. String sensors — uses ``latest_raw_state`` if available, otherwise a
           placeholder string.
        3. Sensor-specific overrides — ``OutputType``, ``PowerFactor``,
           ``ACChargerRatedCurrent``, ``ACChargerInputBreaker``, and alarm sensors
           each have fixed test values (see inline comments for rationale).
        4. ``sensor.latest_raw_state`` — used when already populated by
           :func:`prepopulate`.
        5. Sensor metadata — ``options``, ``min``/``max`` bounds, sanity-check
           bounds, or data-type limits, sampled randomly in that order.

        Args:
            sensor: A publishable sensor descriptor.

        Returns:
            A ``(value, source)`` tuple where *value* is the initial state and
            *source* is a short label used in debug log messages.
        """
        if isinstance(sensor, WriteOnlySensorMixin):
            # Default to the "off" value (0 unless overridden) so the register is
            # always seeded with a valid uint16 value in SimData.
            return (sensor._values.get("off", 0), "write_only_sensor")

        if sensor.address == InverterFirmwareVersion.ADDRESS:
            return (TestConfig.initial_firmware, "inverter_firmware_version")

        if sensor.address in SYNTHESIZED_INVERTER_VALUES.get(sensor.device_address, {}):
            return (
                SYNTHESIZED_INVERTER_VALUES[sensor.device_address][sensor.address],
                "inverter_identity",
            )

        if sensor.data_type == ModbusClientMixin.DATATYPE.STRING:
            return ("string value" if not sensor.latest_raw_state else sensor.latest_raw_state, "string")

        if sensor.address == OutputType.ADDRESS:
            return (2, "output_type")
        if TestConfig.simulate_power_factor_errors and sensor.address == PowerFactor.ADDRESS:
            # Force a value outside the valid range to exercise sanity-check failure handling.
            return (randint(64572, 65534) / sensor.gain, "power_factor")
        if sensor.address == ACChargerRatedCurrent.ADDRESS:
            return (63, "rated_current")
        if sensor.address == ACChargerInputBreaker.ADDRESS:
            return (64, "input_breaker")
        if hasattr(sensor, "decode_alarm_bit"):  # AlarmSensor
            return (0, "alarm_sensor")
        if sensor.address == ACChargerChargingPower.ADDRESS:
            return (randint(0, 7000) / sensor.gain, "charging_power")
        if sensor.address == DCChargerOutputPower.ADDRESS:
            return (randint(0, 11000) / sensor.gain, "output_power")
        if sensor.device_address == Constants.PLANT_DEVICE_ADDRESS and sensor.address in GRID_SENSOR_PHASE_VOLTAGE_ADDRESSES:
            return (round(uniform(225.0, 245.0), 2), "grid_sensor_phase_voltage")
        if sensor.device_address == Constants.PLANT_DEVICE_ADDRESS and sensor.address in GRID_SENSOR_PHASE_CURRENT_ADDRESSES:
            return (round(uniform(-20.0, 20.0), 2), "grid_sensor_phase_current")
        if sensor.latest_raw_state is not None and isinstance(sensor.latest_raw_state, (int, float)):
            return (sensor.latest_raw_state / sensor.gain, "latest_raw_state")
        if sensor.device_class == DeviceClass.TIMESTAMP:
            return (datetime.now().astimezone().isoformat(), "timestamp")
        if sensor.device_class == DeviceClass.ENUM:
            return (0, "options")
        if hasattr(sensor, "state_off") and hasattr(sensor, "state_on"):  # SwitchSensor
            return (0, "switch_sensor")
        if "min" in sensor and "max" in sensor:
            lo = sensor["min"][0] if isinstance(sensor["min"], (tuple, list)) else sensor["min"]
            hi = sensor["max"][1] if isinstance(sensor["max"], (tuple, list)) else sensor["max"]
            return (uniform(float(lo), float(hi)), "min_max")
        if sensor.sanity_check.min_raw is not None and sensor.sanity_check.max_raw is not None:
            lo = max(0, int(sensor.sanity_check.min_raw)) if sensor.data_type in UNSIGNED_DATA_TYPES else int(sensor.sanity_check.min_raw)
            hi = int(sensor.sanity_check.max_raw)
            half_hi = lo + (hi - lo) // 2
            if sensor.sanity_check.delta:
                raw = lo + randint(0, (hi - lo) // 2)
            else:
                raw = randint(lo, half_hi)
            return (raw / sensor.gain, "sanity_check")
        if sensor.unit == "kWh" in sensor.name:
            return (randint(0, 26000) / 1000, "kwh")

        # Fall back to a sensible subset of the sensor's data type, capped at half the
        # available range to prevent derived summing sensors from exceeding their limits.
        # To prevent unreasonably large energy values and always-negative temperatures
        # when sanity limits are missing, we apply sensible defaults for the test server.
        lo_raw = sensor.sanity_check.min_raw
        hi_raw = sensor.sanity_check.max_raw
        match sensor.data_type:
            case ModbusClientMixin.DATATYPE.INT16:
                lo = 0 if lo_raw is None else int(lo_raw)
                hi = 1000 if hi_raw is None else int(hi_raw)
                raw = randint(lo, lo + (hi - lo) // 2)
            case ModbusClientMixin.DATATYPE.UINT16:
                hi = 1000 if hi_raw is None else int(hi_raw)
                raw = randint(0, hi // 2)
            case ModbusClientMixin.DATATYPE.INT32:
                lo = 0 if lo_raw is None else int(lo_raw)
                hi = 100000 if hi_raw is None else int(hi_raw)
                raw = randint(lo, lo + (hi - lo) // 2)
            case ModbusClientMixin.DATATYPE.UINT32:
                hi = 100000 if hi_raw is None else int(hi_raw)
                raw = randint(0, hi // 2)
            case ModbusClientMixin.DATATYPE.INT64:
                lo = 0 if lo_raw is None else int(lo_raw)
                hi = 1000000 if hi_raw is None else int(hi_raw)
                raw = randint(lo, lo + (hi - lo) // 2)
            case ModbusClientMixin.DATATYPE.UINT64:
                hi = 1000000 if hi_raw is None else int(hi_raw)
                raw = randint(0, hi // 2)
            case _:
                raw = randint(0, 127)
        return (raw / sensor.gain, "data_type_default")

    def _register_mqtt_topic(self, sensor: Any, source: str) -> None:
        """Subscribe to *sensor*'s MQTT state topic if appropriate.

        Sensors whose initial value comes from a fixed override (``output_type``,
        ``pv_string_count``, ``mppt_count``, ``alarm_sensor``, ``power_factor``)
        are excluded because live MQTT updates would replace the carefully chosen
        test value.

        Args:
            sensor: A publishable, non-string sensor descriptor.
            source: The source label returned by :meth:`_get_initial_value`.
                Used to determine whether MQTT subscription is appropriate.
        """
        _MQTT_EXCLUDED_SOURCES = {"output_type", "pv_string_count", "mppt_count", "alarm_sensor", "power_factor", "write_only_sensor"}
        if not self._mqtt_client or not sensor.address or source in _MQTT_EXCLUDED_SOURCES:
            return
        if "state_topic" in sensor:
            self._topics[sensor.state_topic] = sensor
            self._mqtt_client.user_data_get().register(self._mqtt_client, sensor.state_topic, self._handle_mqtt_message)
        else:
            _logger.warning(f"Sensor {sensor['name']} does not have a state_topic and cannot be updated via MQTT.")

    def add_sensor(self, sensor: Any) -> None:
        """Register *sensor* with this data block and write its initial value.

        Delegates value selection to :meth:`_get_initial_value` and MQTT
        subscription to :meth:`_register_mqtt_topic`, then writes the result
        to :attr:`_initial_registers` via :meth:`_set_value`.

        Args:
            sensor: A sensor descriptor object.  Must have at least ``address``,
                ``device_address``, ``publishable``, and ``data_type`` attributes.
        """
        self.addresses[sensor.address] = sensor
        if not sensor.publishable:
            return
        value, source = self._get_initial_value(sensor)
        if sensor.data_type != ModbusClientMixin.DATATYPE.STRING:
            self._register_mqtt_topic(sensor, source)
        self._set_value(sensor, value, source)


async def simulate_firmware_version_upgrade(data_block: CustomDataBlock, wait_for_seconds: int) -> None:
    """Simulate inverter firmware version upgrade on *data_block*.

    Args:
        data_block: The inverter device's data block.
        wait_for_seconds: Idle time before simulating firmware
            update, in seconds.
    """
    try:
        _logger.info(f"Waiting for {wait_for_seconds} seconds before simulating inverter firmware update for device address {data_block.device_address}...")
        await asyncio.sleep(wait_for_seconds)
        _logger.info(f"Simulating inverter firmware update for device address {data_block.device_address}")
        await data_block.force_set_registers(
            InverterFirmwareVersion.ADDRESS,
            ModbusClientMixin.convert_to_registers(TestConfig.upgrade_firmware, ModbusClientMixin.DATATYPE.STRING),
        )
    except asyncio.CancelledError:
        pass


async def simulate_grid_outage(data_block: CustomDataBlock, wait_for_seconds: int, duration_seconds: int, repeated: bool = True) -> None:
    """Repeatedly simulate grid outages on *data_block*.

    Waits *wait_for_seconds*, sets the ``GridStatus`` register to ``1``
    (outage), holds for *duration_seconds*, then restores it to ``0``.  Loops
    indefinitely until cancelled.

    While the grid is down, the grid sensor phase current and voltage registers
    (protocol V2.10, when present) read ``0`` and are restored afterwards.

    Args:
        data_block: The plant device's data block (unit ID
            ``Constants.PLANT_DEVICE_ADDRESS``).
        wait_for_seconds: Idle time between outage cycles, in seconds.
        duration_seconds: Duration of each simulated outage, in seconds.
        repeated: Whether to repeat the grid outage simulation.
    """
    while True:
        try:
            _logger.info(f"Waiting for {wait_for_seconds} seconds before simulating grid outage for device address {data_block.device_address}...")
            await asyncio.sleep(wait_for_seconds)
            _logger.info(f"Simulating grid outage for device address {data_block.device_address} for {duration_seconds} seconds...")
            await data_block.force_set_registers(GridStatus.ADDRESS, [1])
            saved: dict[int, tuple[list[int], bool]] = {}  # address -> (registers, previously write-locked)
            for address in GRID_SENSOR_PHASE_CURRENT_ADDRESSES + GRID_SENSOR_PHASE_VOLTAGE_ADDRESSES:
                sensor = data_block.addresses.get(address)
                if sensor is not None and sensor.publishable:
                    registers = await data_block.get_registers(address, sensor.count)
                    if registers is not None:
                        saved[address] = (registers, address in data_block._written_addresses)
                        await data_block.force_set_registers(address, [0] * sensor.count)
            await asyncio.sleep(duration_seconds)
            for address, (registers, was_locked) in saved.items():
                await data_block.force_set_registers(address, registers)
                if not was_locked:
                    # force_set_registers write-locks the address; unlock it so live MQTT updates resume after the outage
                    data_block._written_addresses.discard(address)
            await data_block.force_set_registers(GridStatus.ADDRESS, [0])
            _logger.info(f"Grid outage simulation ended for device address {data_block.device_address}.")
            if not repeated:
                break
        except asyncio.CancelledError:
            break


async def simulate_internet_outage(
    server: CloudApiTestServer,
    wait_for_seconds: int,
    duration_seconds: int,
    repeated: bool = True,
    status_code: int = web.HTTPServiceUnavailable.status_code,
) -> None:
    """Periodically make the test cloud API return a server error.

    The listener remains reachable so clients receive a realistic HTTP failure
    rather than hanging indefinitely. ``status_code`` permits testing gateway
    failures such as 502 as well as the default 503 service-unavailable case.
    Normal request handling is restored when the outage ends or the task is
    cancelled.

    Args:
        server: Cloud API test server whose requests should be rejected.
        wait_for_seconds: Idle time between outage cycles, in seconds.
        duration_seconds: Duration of each simulated outage, in seconds.
        repeated: Whether to repeat the internet outage simulation.
        status_code: HTTP error returned during an outage.
    """
    if not 500 <= status_code <= 599:
        raise ValueError("internet outage status code must be between 500 and 599")

    server.internet_outage_status = status_code
    try:
        while True:
            _logger.info(
                "Waiting for %s seconds before simulating internet outage...",
                wait_for_seconds,
            )
            await asyncio.sleep(wait_for_seconds)
            _logger.info(
                "Simulating internet outage for %s seconds (HTTP %s)...",
                duration_seconds,
                status_code,
            )
            server.internet_available = False
            await asyncio.sleep(duration_seconds)
            server.internet_available = True
            _logger.info("Internet outage simulation ended.")
            if not repeated:
                break
    except asyncio.CancelledError:
        pass
    finally:
        server.internet_available = True


async def prepopulate(modbus_client: ModbusClient, groups: dict[int, list]) -> None:
    """Pre-populate register values from a live Modbus source.

    Reads each sensor group from *modbus_client* in bulk, then calls each
    sensor's ``get_state`` to populate ``latest_raw_state``.  Devices that
    fail to respond are skipped for the remainder of the call; the connection
    is re-established if it drops mid-run.

    Args:
        modbus_client: An initialised :class:`~sigenergy2mqtt.modbus.client.ModbusClient`.
        groups: Sensor groups as produced by :func:`run_async_server` — a
            ``dict`` mapping a sequential integer index to a list of sensors
            that share a contiguous register range.
    """
    _logger.info(f"Pre-populating sensor values from modbus://{modbus_client.comm_params.host}:{modbus_client.comm_params.port}...")
    skip_devices: list[int] = []
    try:
        await modbus_client.connect()
        for group_sensors in groups.values():
            if len(group_sensors) == 1 and (group_sensors[0].device_address in skip_devices or group_sensors[0].__class__.__name__.startswith("Reserved")):
                continue
            first_address: int = min([s.address for s in group_sensors if hasattr(s, "address") and not s.__class__.__name__.startswith("Reserved")])
            last_address: int = max([s.address + s.count - 1 for s in group_sensors if hasattr(s, "address") and not s.__class__.__name__.startswith("Reserved")])
            count: int = sum([s.count for s in group_sensors if hasattr(s, "count") and first_address <= s.address <= last_address])
            assert first_address and last_address and (last_address - first_address + 1) == count
            device_address = group_sensors[0].device_address
            try:
                if await modbus_client.read_ahead_registers(first_address, count, device_id=device_address, input_type=group_sensors[0].input_type) == 0:
                    for sensor in group_sensors:
                        if sensor.publishable:
                            await sensor.get_state(modbus_client=modbus_client)
            except Exception as e:
                _logger.debug(f"Failed to pre-populate device {device_address}, skipping: {e}", exc_info=True)
                if device_address not in skip_devices:
                    skip_devices.append(device_address)
                if not modbus_client.connected:
                    await modbus_client.connect()
    finally:
        if modbus_client.connected:
            modbus_client.close()


async def run_async_server(
    mqtt_client: Any,
    modbus_client: ModbusClient | None,
    use_simplified_topics: bool,
    host: str = "0.0.0.0",
    port: int = 502,
    protocol_version: ProtocolVersion = list(ProtocolVersion)[-1],
    log_level: int = logging.INFO,
    cloud_port: int | None = None,
) -> None:
    """Build and run the async Modbus TCP test server.

    Performs the following steps:

    1. Instantiates all sensor objects via :func:`~tests.utils.get_sensor_instances`.
    2. Groups sensors into contiguous register ranges for bulk reads.
    3. Optionally pre-populates values from a live *modbus_client*.
    4. Creates a :class:`CustomDataBlock` per device address and calls
       :meth:`~CustomDataBlock.add_sensor` for every sensor.
    5. Calls :meth:`~CustomDataBlock.build_sim_device` to produce a
       :class:`SimDevice` per device address.
    6. Starts :class:`ModbusTcpServer` with a ``trace_pdu`` hook that injects
       latency and tracks write-locked addresses.
    7. Sets :attr:`CustomDataBlock._server` on every data block so that
       post-initialisation writes (MQTT, simulation helpers) can reach the
       server's :class:`SimDevice` context.
    8. Optionally co-schedules :func:`simulate_grid_outage` for the plant device.
    9. Optionally co-schedules :func:`simulate_internet_outage` for the cloud
       API server.
    10. Optionally co-schedules :func:`simulate_firmware_version_upgrade` for the
       inverter device.

    Args:
        mqtt_client: A started Paho MQTT client, or ``None`` to disable MQTT
            integration.
        modbus_client: A live :class:`~sigenergy2mqtt.modbus.client.ModbusClient`
            to pre-populate register values from, or ``None`` to use
            synthesised data only.
        use_simplified_topics: When ``False``, sensor topics include
            Home Assistant-style prefixes.
        host: TCP host address for the server to bind to.
        port: TCP port for the server to listen on.
        protocol_version: Sigenergy protocol version to emulate.
        log_level: Logging verbosity for this module's logger.
        cloud_port: Port for the companion cloud API server. When omitted in
            imported tests, an ephemeral port is selected unless configured by
            ``MODBUS_TEST_SERVER_CLOUD_PORT``.
    """
    if cloud_port is None:
        # Imported tests commonly run in parallel, so use an ephemeral port unless
        # explicitly configured. The command-line entry point supplies port 8080.
        cloud_port = int(os.getenv("MODBUS_TEST_SERVER_CLOUD_PORT", "0"))

    context: dict[int, CustomDataBlock] = {}
    groups: dict[int, list] = {}
    group_index: int = -1
    address: int | None = None
    count: int | None = None
    device_address: int | None = None
    input_type = None

    _logger.setLevel(log_level)

    _logger.info("Getting sensor instances...")
    sensors: dict = await get_sensor_instances(
        home_assistant_enabled=not use_simplified_topics,
        protocol_version=protocol_version,
        pv_inverter_device_address=3,
        concrete_sensor_check=False,
    )
    sorted_sensors: list = sorted(
        [s for s in sensors.values() if hasattr(s, "address") and not hasattr(s, "alarms")],
        key=lambda x: (x.device_address, x.address),
    )
    devices: dict[int, str] = {}
    for sensor in sorted_sensors:
        if (
            device_address != sensor.device_address
            or (address is None or count is None or sensor.address != address + count)
            or input_type != sensor.input_type
            or (group_index != -1 and (sum(s.count for s in groups[group_index]) + sensor.count) > Constants.MAX_MODBUS_REGISTERS_PER_REQUEST)
        ):
            group_index = group_index + 1
            groups[group_index] = []
        groups[group_index].append(sensor)
        if sensor.address in TestConfig.registers_to_debug or 0 in TestConfig.registers_to_debug:
            sensor.debug_logging = True
        address = sensor.address
        count = sensor.count
        device_address = sensor.device_address
        input_type = sensor.input_type
        if device_address is not None and device_address not in devices:
            devices[device_address] = sensor.parent_device.name

    if modbus_client is not None:
        await prepopulate(modbus_client, groups)

    if any(TestConfig.registers_to_debug):
        _logger.info(f"Enabling debug logging because registers {TestConfig.registers_to_debug} were specified for debugging...")
        _logger.setLevel(logging.DEBUG)

    _logger.info("Creating data blocks...")
    latency_budget = LatencyBudget()
    inverter_device_address: list[int] = []
    forced_values: dict[int, dict[int, Any]] = {}
    for sensor in sorted_sensors:
        if hasattr(sensor, "device_address"):
            if sensor.device_address not in context:
                context[sensor.device_address] = CustomDataBlock(sensor.device_address, mqtt_client, latency_budget)
            if sensor.address == InverterFirmwareVersion.ADDRESS:
                inverter_device_address.append(sensor.device_address)
            context[sensor.device_address].add_sensor(sensor)
            for sensor_class_name, value in TestConfig.force_sensor_values.items():
                if sensor.__class__.__name__ == sensor_class_name:
                    if sensor.device_address not in forced_values:
                        forced_values[sensor.device_address] = {}
                    registers = ModbusClientMixin.convert_to_registers(value, sensor.data_type)
                    forced_values[sensor.device_address][sensor.address] = registers
                    sensor.debug_logging = True
                    _logger.debug(f"Forcing sensor {sensor.name} at address {sensor.address} to {value} ({registers}) on device {sensor.device_address} and debugging enabled")

    _logger.info("Data blocks created:")
    for device_address, data_block in context.items():
        _logger.info(f"  Device {device_address:>3}: {devices[device_address]} ({len(data_block.addresses)} addresses)")

    _logger.info("Building SimDevice objects...")
    sim_devices: list[SimDevice] = [block.build_sim_device() for block in context.values()]
    # Add a dummy catch-all device at ID 0, which pymodbus falls back to for unknown unit IDs
    # (e.g. during auto-discovery), so that they respond with ILLEGAL_ADDRESS.
    sim_devices.append(SimDevice(id=0, simdata=[SimData(0, datatype=DataType.REGISTERS, values=[0])], mcb=_make_control_block()))

    def _read_build_date() -> str:
        try:
            with open("/app/build_date.txt", "r") as f:
                return f.read().strip()
        except FileNotFoundError:
            return datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")

    BUILD_DATE = await asyncio.to_thread(_read_build_date)

    _logger.info(f"Starting ASYNC Modbus TCP Testing Server (build date: {BUILD_DATE})...")
    if log_level <= logging.INFO:
        logging.getLogger("pymodbus.logging").setLevel(logging.INFO)
    try:
        # ModbusTcpServer is instantiated (not started) first so that we can hand
        # a reference to each CustomDataBlock before serve_forever() is called.
        # The trace_pdu hook handles latency injection and write-lock tracking.
        server = ModbusTcpServer(
            context=sim_devices,
            address=(host, port),
            framer=FramerType.SOCKET,
            trace_pdu=_make_trace_pdu(context),
        )

        # Hand every data block a server reference so that post-initialisation
        # writes (MQTT updates, simulation helpers) can reach the SimDevice context
        # via server.context.async_setValues().
        for block in context.values():
            block._server = server

        if Constants.PLANT_DEVICE_ADDRESS in context and TestConfig.grid_status_initial_state is not None:
            initial_grid_status_map = {
                0: "On Grid",
                1: "Off Grid (auto)",
                2: "Off Grid (manual)",
            }
            if TestConfig.grid_status_initial_state not in initial_grid_status_map:
                _logger.warning(f"Invalid initial grid status: {TestConfig.grid_status_initial_state}. Defaulting to None (source/random).")
            else:
                _logger.info(f"Setting initial grid status to {initial_grid_status_map[TestConfig.grid_status_initial_state]}")
                await context[Constants.PLANT_DEVICE_ADDRESS].force_set_registers(GridStatus.ADDRESS, [TestConfig.grid_status_initial_state])

        for device_address, device_forced_values in forced_values.items():
            for address, registers in device_forced_values.items():
                await context[device_address].force_set_registers(address, registers)

        tasks = [server.serve_forever()]
        if TestConfig.simulate_grid_outages:
            tasks.append(
                simulate_grid_outage(
                    context[Constants.PLANT_DEVICE_ADDRESS],
                    wait_for_seconds=TestConfig.grid_outage_initial_delay_seconds,
                    duration_seconds=TestConfig.grid_outage_duration_seconds,
                    repeated=TestConfig.grid_outage_repeated,
                )
                if Constants.PLANT_DEVICE_ADDRESS in context
                else asyncio.sleep(0)
            )
        if TestConfig.simulate_firmware_upgrade:
            for idx in inverter_device_address:
                tasks.append(simulate_firmware_version_upgrade(context[idx], wait_for_seconds=randint(30, 60)))
        async with run_cloud_api_test_server(host, cloud_port) as cloud_server:
            if Constants.PLANT_DEVICE_ADDRESS in context:
                plant_block = context[Constants.PLANT_DEVICE_ADDRESS]

                async def write_plant_grid_status(value: int) -> None:
                    await plant_block.force_set_registers(GridStatus.ADDRESS, [value])

                cloud_server.plant_grid_status_writer = write_plant_grid_status
            if TestConfig.simulate_internet_outage:
                tasks.append(
                    simulate_internet_outage(
                        cloud_server,
                        wait_for_seconds=TestConfig.internet_outage_initial_delay_seconds,
                        duration_seconds=TestConfig.internet_outage_duration_seconds,
                        repeated=TestConfig.internet_outage_repeated,
                        status_code=TestConfig.internet_outage_status_code,
                    )
                )
            await asyncio.gather(*tasks)
    except asyncio.CancelledError as e:
        _logger.debug(f"Modbus TCP Testing Server cancelled: {e}")
        # Ensure we don't leave the port bound
        await asyncio.sleep(0.1)


async def wait_for_server_start(host: str, port: int, timeout: float = 10.0) -> bool:
    """Poll until the TCP server at *host*:*port* accepts a connection.

    Intended for use in test fixtures that start :func:`run_async_server` in a
    background task and need to wait before issuing test requests.

    Args:
        host: Server hostname or IP address.
        port: Server TCP port.
        timeout: Maximum time to wait, in seconds.

    Returns:
        ``True`` if the server accepted a connection within *timeout* seconds,
        ``False`` otherwise.
    """
    start_time = time.monotonic()
    while time.monotonic() - start_time < timeout:
        try:
            _, writer = await asyncio.open_connection(host, port)
            writer.close()
            await writer.wait_closed()
            return True
        except (OSError, ConnectionRefusedError):
            await asyncio.sleep(0.1)
    return False


def on_connect(client: mqtt.Client, userdata: CustomMqttHandler, flags, reason_code, properties) -> None:
    """Paho ``on_connect`` callback.

    Triggers :meth:`CustomMqttHandler.on_reconnect` on success, or terminates
    the process with exit code ``2`` if the broker refuses the connection.

    Args:
        client: The Paho MQTT client instance.
        userdata: The :class:`CustomMqttHandler` set as client user-data.
        flags: Connection flags (unused).
        reason_code: MQTT reason / return code.
        properties: MQTT v5 properties (unused).
    """
    if reason_code == 0:
        userdata.on_reconnect(client)
    else:
        _logger.critical(f"Connection to mqtt REFUSED - {reason_code}")
        os._exit(2)


def on_disconnect(client: mqtt.Client, userdata: CustomMqttHandler, flags, reason_code, properties) -> None:
    """Paho ``on_disconnect`` callback.

    Marks the handler as disconnected and logs unexpected disconnections.

    Args:
        client: The Paho MQTT client instance.
        userdata: The :class:`CustomMqttHandler` set as client user-data.
        flags: Disconnect flags (unused).
        reason_code: MQTT reason code; non-zero indicates an unexpected drop.
        properties: MQTT v5 properties (unused).
    """
    userdata.connected = False
    if reason_code != 0:
        _logger.error(f"Failed to disconnect from mqtt (Reason Code = {reason_code})")


def on_message(client: mqtt.Client, userdata: CustomMqttHandler, message) -> None:
    """Paho ``on_message`` callback.

    Forwards the decoded payload to :meth:`CustomMqttHandler.on_message` and
    triggers reconnect logic in case this message arrived after an implicit
    reconnection that bypassed the ``on_connect`` callback.

    Args:
        client: The Paho MQTT client instance.
        userdata: The :class:`CustomMqttHandler` set as client user-data.
        message: The received :class:`paho.mqtt.client.MQTTMessage`.
    """
    userdata.on_message(message.topic, str(message.payload, "utf-8"))
    userdata.on_reconnect(client)


async def async_helper() -> None:
    """Entry point for running the server from the command line.

    Reads configuration from environment variables and uses it to optionally
    configure an MQTT client and a live Modbus client for register
    pre-population. Falls back to a fully synthetic server (no MQTT, no live
    Modbus source) when no data-source values are provided.

    The MQTT client is always cleanly shut down in a ``finally`` block,
    regardless of how the server exits.
    """

    def _env(name: str) -> str | None:
        value = os.getenv(name)
        return value.strip() if value else None

    def _env_bool(name: str, default: bool) -> bool:
        value = _env(name)
        if value is None:
            return default
        return value.lower() in ("1", "true", "yes", "on")

    def _env_json(name: str) -> dict[str, Any]:
        value = _env(name)
        if value is None:
            return {}
        return json.loads(value)

    def _env_int(name: str, default: int) -> int:
        value = _env(name)
        if value is None:
            return default
        return int(value)

    def _env_log_level(name: str, default: int) -> int:
        value = _env(name)
        if value is None:
            return default
        return logging.getLevelNamesMapping()[value.upper()]

    def _env_protocol(name: str) -> ProtocolVersion:
        value = _env(name)
        if value is None:
            return ProtocolVersion(list(ProtocolVersion)[-1])
        normalized = value.upper()
        if not normalized.startswith("V"):
            normalized = f"V{normalized.replace('.', '_')}"
        return ProtocolVersion[normalized]

    def _env_registers(name: str) -> list[int]:
        value = _env(name)
        if value is None:
            return []
        return [int(r) for segment in value.split(",") if segment.strip() for r in (range(int(segment.split("-")[0]), int(segment.split("-")[1]) + 1) if "-" in segment.strip() else [segment.strip()])]

    mqtt_client = None
    modbus_client = None

    mqtt_broker = _env("MODBUS_TEST_SERVER_MQTT_BROKER")
    if mqtt_broker:
        mqtt_port = _env_int("MODBUS_TEST_SERVER_MQTT_PORT", 1883)
        mqtt_username = _env("MODBUS_TEST_SERVER_MQTT_USERNAME")
        mqtt_password = _env("MODBUS_TEST_SERVER_MQTT_PASSWORD")
        mqtt_log_level = _env_log_level("MODBUS_TEST_SERVER_MQTT_LOG_LEVEL", logging.INFO)

        mqtt_client = mqtt.Client(
            CallbackAPIVersion.VERSION2,
            client_id=f"sigenergy2mqtt_modbus_test_server_{''.join(secrets.choice(string.ascii_letters + string.digits) for _ in range(4))}",
            userdata=CustomMqttHandler(asyncio.get_running_loop(), log_level=mqtt_log_level),
        )
        mqtt_client.username_pw_set(mqtt_username, mqtt_password)
        mqtt_client.connect(mqtt_broker, mqtt_port, 60)
        _logger.info(f"Connected to MQTT broker mqtt://{mqtt_broker}:{mqtt_port} as data source")
        mqtt_client.on_disconnect = on_disconnect
        mqtt_client.on_connect = on_connect
        mqtt_client.on_message = on_message
        mqtt_client.loop_start()

    modbus_host = _env("MODBUS_TEST_SERVER_MODBUS_HOST")
    if modbus_host:
        modbus_port = _env_int("MODBUS_TEST_SERVER_MODBUS_PORT", 502)
        modbus_client = ModbusClient(modbus_host, port=modbus_port, timeout=1, retries=0)
        _logger.info(f"Using Modbus source modbus://{modbus_host}:{modbus_port}")

    TestConfig.log_level = _env_log_level("MODBUS_TEST_SERVER_LOG_LEVEL", logging.INFO)
    TestConfig.initial_firmware = _env("MODBUS_TEST_SERVER_INITIAL_FIRMWARE") or "V100R001C00SPC112B107G"
    TestConfig.upgrade_firmware = _env("MODBUS_TEST_SERVER_UPGRADE_FIRMWARE") or "V100R001C00SPC113"
    TestConfig.protocol_version = _env_protocol("MODBUS_TEST_SERVER_PROTOCOL_VERSION")
    TestConfig.registers_to_debug = _env_registers("MODBUS_TEST_SERVER_REGISTERS_TO_DEBUG")
    TestConfig.use_simplified_topics = _env_bool("MODBUS_TEST_SERVER_USE_SIMPLIFIED_TOPICS", True)
    TestConfig.simulate_grid_outages = _env_bool("MODBUS_TEST_SERVER_SIMULATE_GRID_OUTAGES", False)
    TestConfig.grid_status_initial_state = _env_int("MODBUS_TEST_SERVER_GRID_STATUS_INITIAL_STATE", 0)  # 0=On Grid, 1=Off Grid (auto), 2=Off Grid (manual), None=source/random
    TestConfig.grid_outage_initial_delay_seconds = _env_int("MODBUS_TEST_SERVER_GRID_OUTAGE_INITIAL_DELAY", 30)
    TestConfig.grid_outage_duration_seconds = _env_int("MODBUS_TEST_SERVER_GRID_OUTAGE_DURATION", 30)
    TestConfig.grid_outage_repeated = _env_bool("MODBUS_TEST_SERVER_GRID_OUTAGE_REPEATED", True)
    TestConfig.simulate_internet_outage = _env_bool("MODBUS_TEST_SERVER_SIMULATE_INTERNET_OUTAGE", False)
    TestConfig.internet_outage_initial_delay_seconds = _env_int("MODBUS_TEST_SERVER_INTERNET_OUTAGE_INITIAL_DELAY", 30)
    TestConfig.internet_outage_duration_seconds = _env_int("MODBUS_TEST_SERVER_INTERNET_OUTAGE_DURATION", 30)
    TestConfig.internet_outage_repeated = _env_bool("MODBUS_TEST_SERVER_INTERNET_OUTAGE_REPEATED", True)
    TestConfig.internet_outage_status_code = _env_int("MODBUS_TEST_SERVER_INTERNET_OUTAGE_STATUS_CODE", web.HTTPServiceUnavailable.status_code)
    TestConfig.simulate_firmware_upgrade = _env_bool("MODBUS_TEST_SERVER_SIMULATE_FIRMWARE_UPGRADE", False)
    TestConfig.simulate_power_factor_errors = _env_bool("MODBUS_TEST_SERVER_SIMULATE_POWER_FACTOR_ERRORS", False)
    TestConfig.force_sensor_values = _env_json("MODBUS_TEST_SERVER_FORCE_SENSOR_VALUES_JSON")

    server_host = _env("MODBUS_TEST_SERVER_HOST") or "0.0.0.0"
    server_port = _env_int("MODBUS_TEST_SERVER_PORT", 502)
    cloud_port = _env_int("MODBUS_TEST_SERVER_CLOUD_PORT", CLOUD_TEST_SERVER_DEFAULT_PORT)

    try:
        await run_async_server(
            mqtt_client,
            modbus_client,
            use_simplified_topics=TestConfig.use_simplified_topics,
            protocol_version=TestConfig.protocol_version,
            log_level=TestConfig.log_level,
            host=server_host,
            port=server_port,
            cloud_port=cloud_port,
        )
    finally:
        if mqtt_client is not None:
            mqtt_client.loop_stop()
            mqtt_client.disconnect()


if __name__ == "__main__":
    # Configure a root StreamHandler so that _logger records are not silently
    # discarded when the server is run directly.  test fixtures that import this
    # module will have already attached their own handlers; basicConfig() is a
    # no-op in that case.
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    asyncio.run(async_helper(), debug=True)
