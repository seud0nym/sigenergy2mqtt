import asyncio
import json
import logging
import os
import signal
import sys
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from aiohttp import ServerDisconnectedError
from pymodbus import ModbusException

from sigenergy2mqtt.cloud.exceptions import (
    CloudControlAuthError,
    CloudControlError,
    CloudControlRateLimitedError,
    CloudControlUnavailableError,
)
from sigenergy2mqtt.cloud.mysigen_adapter import MySigenCloudAdapter
from sigenergy2mqtt.common import (
    ConsumptionMethod,
    DeviceClass,
    FirmwareVersion,
    InputType,
    ProtocolVersion,
    StateClass,
    UnitOfPower,
)
from sigenergy2mqtt.config import _swap_active_config, active_config
from sigenergy2mqtt.devices import DeviceRegistry, Inverter
from sigenergy2mqtt.devices.cloud.discovery import (
    CloudDiscovery,
    _discover_cloud_device_list,
    _discover_cloud_gateway_info,
    discover_cloud,
    discover_operational_modes,
)
from sigenergy2mqtt.main import main as main_mod
from sigenergy2mqtt.main.device_factories import (
    get_state,
    make_ac_charger,
    make_dc_charger,
    make_plant_and_inverter,
)
from sigenergy2mqtt.main.device_setup import (
    _cloud_control_plant_index,
    _is_grid_outage,
    _setup_ac_chargers,
    _setup_cloud_control,
    _setup_dc_chargers,
    setup_devices,
)
from sigenergy2mqtt.main.logging_setup import _configure_logger, configure_logging
from sigenergy2mqtt.main.main import async_main, thread_config_registry
from sigenergy2mqtt.main.modbus_helpers import get_modbus_url, read_registers
from sigenergy2mqtt.main.protocol_probe import probe_optional_interface, probe_protocol
from sigenergy2mqtt.main.restart import restart_controller
from sigenergy2mqtt.main.service_setup import setup_services, setup_signals
from sigenergy2mqtt.main.thread_config import ThreadConfig
from sigenergy2mqtt.main.validation import (
    _ILLEGAL_ADDRESS_ATTEMPTS,
    _PUBLISHABLE_SENSOR_VALIDATION_CACHE_VERSION,
    _inverter_firmware_payload,
    _validation_hash,
    validate_publishable_sensors,
)
from sigenergy2mqtt.sensors.base import Sensor
from sigenergy2mqtt.sensors.ev.ac_charger_read_only import ACChargerRunningState
from sigenergy2mqtt.sensors.inverter.read_only import InverterFirmwareVersion
from sigenergy2mqtt.sensors.plant.read_only import SystemTimeZone


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prior_state", "expected"),
    [(True, "legacy"), (False, "fresh"), (None, None)],
)
async def test_ensure_installation_cohort(prior_state, expected, monkeypatch):
    load = AsyncMock(return_value=None)
    has_persisted_entries = MagicMock(return_value=prior_state)
    save = AsyncMock()
    monkeypatch.setattr(main_mod.state_store, "load", load)
    monkeypatch.setattr(main_mod.state_store, "has_persisted_entries", has_persisted_entries)
    monkeypatch.setattr(main_mod.state_store, "save", save)

    cohort = await main_mod._ensure_installation_cohort()

    assert cohort == expected
    if expected is None:
        save.assert_not_awaited()
    else:
        save.assert_awaited_once_with(main_mod.Category.CONFIG, "installation-cohort", expected)


class FmtMock(MagicMock):
    def __format__(self, format_spec):
        return str(self)


class FmtAsyncMock(AsyncMock):
    def __format__(self, format_spec):
        return str(self)


class IllegalAddressResponse:
    exception_code = 0x02

    def isError(self):
        return True


def _registered_inverter(plant_index: int, **attributes: str) -> Inverter:
    inverter = dict.__new__(Inverter)
    dict.__init__(inverter, attributes)
    inverter.plant_index = plant_index
    DeviceRegistry.add(plant_index, inverter)
    return inverter


@pytest.mark.parametrize("serial_key", ["sn", "serial_number"])
def test_cloud_control_plant_index_matches_local_inverter(serial_key):
    _registered_inverter(3, **{serial_key: "LOCAL-SN"})

    assert (
        _cloud_control_plant_index([
            {"deviceType": "Battery", "serialNumber": "LOCAL-SN"},
            {"deviceType": "Inverter", "serialNumber": "LOCAL-SN"},
        ])
        == 3
    )


def test_cloud_control_plant_index_disables_unmatched_cloud(caplog):
    _registered_inverter(2, sn="OTHER-SN")

    with caplog.at_level(logging.WARNING):
        assert _cloud_control_plant_index([{"deviceType": "Inverter", "serialNumber": "CLOUD-SN"}]) is None

    assert "Cloud API disabled" in caplog.text


def test_cloud_control_plant_index_disables_single_unreadable_serial(caplog):
    _registered_inverter(2)

    with caplog.at_level(logging.WARNING):
        assert _cloud_control_plant_index([{"deviceType": "Inverter", "serialNumber": "CLOUD-SN"}]) is None

    assert "serial numbers are unavailable for plant indexes [2]" in caplog.text
    assert "cannot be matched safely" in caplog.text


def test_cloud_control_plant_index_disables_ambiguous_unreadable_serials(caplog):
    _registered_inverter(1)
    _registered_inverter(2)

    with caplog.at_level(logging.WARNING):
        assert _cloud_control_plant_index([{"deviceType": "Inverter", "serialNumber": "CLOUD-SN"}]) is None

    assert "cannot be matched safely" in caplog.text
    assert "will be disabled" in caplog.text


@pytest.mark.asyncio
async def test_unmatched_cloud_control_is_not_configured() -> None:
    _registered_inverter(2, sn="OTHER-SN")
    cloud_port = MagicMock()
    cloud_port.station_home = AsyncMock(return_value={})
    cloud_port.device_list = AsyncMock(return_value=[{"deviceType": "Inverter", "serialNumber": "CLOUD-SN"}])

    device_list = cast(list[dict[str, Any]], await _discover_cloud_device_list(cloud_port))
    assert _cloud_control_plant_index(device_list) is None


@pytest.mark.asyncio
async def test_matched_cloud_control_discovery_returns_device_list() -> None:
    _registered_inverter(2, sn="CLOUD-SN")
    cloud_port = MagicMock()
    cloud_port.station_home = AsyncMock(return_value={})
    cloud_port.device_list = AsyncMock(return_value=[{"deviceType": "Inverter", "serialNumber": "CLOUD-SN"}])

    device_list = cast(list[dict[str, Any]], await _discover_cloud_device_list(cloud_port))
    assert _cloud_control_plant_index(device_list) == 2


@pytest.mark.asyncio
async def test_unreadable_local_serial_does_not_bind_cloud_control() -> None:
    _registered_inverter(2)
    cloud_port = MagicMock()
    cloud_port.station_home = AsyncMock(return_value={})
    cloud_port.device_list = AsyncMock(return_value=[{"deviceType": "Inverter", "serialNumber": "CLOUD-SN"}])

    device_list = cast(list[dict[str, Any]], await _discover_cloud_device_list(cloud_port))
    assert _cloud_control_plant_index(device_list) is None


@pytest.mark.asyncio
async def test_cloud_control_discovery_failure_disables_cloud_control(caplog):
    cloud_port = MagicMock()
    cloud_port.station_home = AsyncMock(return_value={})
    cloud_port.device_list = AsyncMock(side_effect=CloudControlAuthError("bad credentials"))

    with caplog.at_level(logging.WARNING):
        assert await _discover_cloud_device_list(cloud_port) is None

    assert "Cloud inverter discovery failed" in caplog.text
    assert "Cloud API will be disabled" in caplog.text
    assert "bad credentials" in caplog.text


@pytest.mark.asyncio
async def test_cloud_discovery_keeps_inverter_for_matching_when_disabled(monkeypatch):
    monkeypatch.setattr(active_config.cloud, "discover_inverters", False, raising=False)
    _registered_inverter(2, sn="INV-1")
    cloud_port = MagicMock()
    cloud_port.station_home = AsyncMock(return_value={})
    cloud_port.gateway_info = AsyncMock(return_value={"snCode": "GATEWAY"})
    cloud_port.device_list = AsyncMock(
        return_value=[
            {"deviceType": "Inverter", "serialNumber": "INV-1"},
            {"deviceType": "Battery", "serialNumber": "BAT-1"},
        ]
    )
    cloud_port.device_dynamic_info = AsyncMock(return_value={})
    cloud_port.device_static_info = AsyncMock(return_value={})
    cloud_port.battery_pack_merge_info = AsyncMock(return_value={})

    discovery = await discover_cloud(cloud_port)

    assert discovery is not None
    assert [device["deviceType"] for device in discovery.device_list] == ["Inverter", "Battery"]
    assert _cloud_control_plant_index(discovery.device_list) == 2
    cloud_port.battery_pack_merge_info.assert_awaited_once_with("BAT-1")


@pytest.mark.asyncio
async def test_gateway_discovery_retries_transient_failures() -> None:
    cloud_port = MagicMock()
    cloud_port.station_home = AsyncMock(return_value={})
    cloud_port.gateway_info = AsyncMock(
        side_effect=[
            CloudControlUnavailableError("temporary failure"),
            {"snCode": "GATEWAY"},
        ]
    )

    with patch("sigenergy2mqtt.devices.cloud.discovery.asyncio.sleep", new_callable=AsyncMock) as sleep:
        assert await _discover_cloud_gateway_info(cloud_port) == {"snCode": "GATEWAY"}

    assert cloud_port.gateway_info.await_count == 2
    sleep.assert_awaited_once_with(1.0)


@pytest.mark.asyncio
async def test_gateway_discovery_gives_up_after_bounded_retries(caplog) -> None:
    cloud_port = MagicMock()
    cloud_port.station_home = AsyncMock(return_value={})
    cloud_port.gateway_info = AsyncMock(side_effect=CloudControlUnavailableError("persistent failure"))

    with (
        patch("sigenergy2mqtt.devices.cloud.discovery.asyncio.sleep", new_callable=AsyncMock) as sleep,
        caplog.at_level(logging.WARNING),
    ):
        assert await _discover_cloud_gateway_info(cloud_port) is None

    assert cloud_port.gateway_info.await_count == 3
    assert sleep.await_count == 2
    assert "failed after 3 attempts" in caplog.text


@pytest.mark.parametrize(
    "error",
    [
        CloudControlAuthError("authentication failed"),
        CloudControlRateLimitedError("rate limited", retry_after=60),
    ],
)
@pytest.mark.asyncio
async def test_gateway_discovery_does_not_retry_auth_or_rate_limits(
    error: CloudControlError,
) -> None:
    cloud_port = MagicMock()
    cloud_port.station_home = AsyncMock(return_value={})
    cloud_port.gateway_info = AsyncMock(side_effect=error)

    with patch("sigenergy2mqtt.devices.cloud.discovery.asyncio.sleep", new_callable=AsyncMock) as sleep:
        assert await _discover_cloud_gateway_info(cloud_port) is None

    cloud_port.gateway_info.assert_awaited_once_with()
    sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_operational_mode_discovery_returns_options() -> None:
    cloud_port = MagicMock()
    cloud_port.station_home = AsyncMock(return_value={})
    modes = {
        "defaultWorkingModes": [{"label": "Self Consumption", "value": "2"}],
        "energyProfileItems": [],
    }
    cloud_port.available_operational_modes = AsyncMock(return_value=modes)

    assert (await discover_operational_modes(cloud_port, CloudDiscovery(device_list=[]))).operational_modes == modes


@pytest.mark.asyncio
async def test_operational_mode_discovery_leaves_payload_validation_to_device() -> None:
    cloud_port = MagicMock()
    cloud_port.station_home = AsyncMock(return_value={})
    cloud_port.available_operational_modes = AsyncMock(return_value={"defaultWorkingModes": [], "energyProfileItems": []})

    assert (await discover_operational_modes(cloud_port, CloudDiscovery(device_list=[]))).operational_modes == {
        "defaultWorkingModes": [],
        "energyProfileItems": [],
    }


def test_cloud_control_discovery_replaces_session_across_event_loops():
    _registered_inverter(0, sn="CLOUD-SN")
    cloud_port = MySigenCloudAdapter("user", "password", "eu")
    cloud_port.device_list = AsyncMock(  # type: ignore[method-assign]
        return_value=[{"deviceType": "Inverter", "serialNumber": "CLOUD-SN"}]
    )

    async def discover():
        startup_session = await cloud_port._client._http_session()
        cloud_port._connected = True
        device_list = cast(list[dict[str, Any]], await _discover_cloud_device_list(cloud_port))
        assert _cloud_control_plant_index(device_list) == 0
        # Caller is now responsible for closing; do it here so the session is replaced.
        await cloud_port.close()
        assert startup_session.closed
        return startup_session

    startup_session = asyncio.run(discover())

    async def open_polling_session():
        polling_session = await cloud_port._client._http_session()
        try:
            assert polling_session is not startup_session
            assert polling_session._loop is asyncio.get_running_loop()
        finally:
            await cloud_port.close()

    asyncio.run(open_polling_session())


@pytest.mark.asyncio
async def test_cloud_control_transport_failure_disables_cloud_control() -> None:
    cloud_port = MagicMock()
    cloud_port.station_home = AsyncMock(return_value={})
    cloud_port.device_list = AsyncMock(side_effect=ServerDisconnectedError())

    assert await _discover_cloud_device_list(cloud_port) is None


@pytest.mark.asyncio
async def test_cloud_control_close_failure_does_not_abort_startup(caplog):
    cloud_port = MagicMock()
    cloud_port.station_home = AsyncMock(return_value={})
    cloud_port.gateway_info = AsyncMock(return_value=None)
    cloud_port.device_list = AsyncMock(return_value=[{"deviceType": "Inverter", "serialNumber": "SN-1"}])
    cloud_port.device_dynamic_info = AsyncMock(return_value={})
    cloud_port.device_static_info = AsyncMock(return_value={})
    cloud_port.available_operational_modes = AsyncMock(return_value={})
    cloud_port.close = AsyncMock(side_effect=OSError("close failed"))

    with (
        patch("sigenergy2mqtt.main.device_setup.cloud_control_registry") as registry,
        patch("sigenergy2mqtt.main.device_setup.ThreadConfig.create") as mock_create_thread,
        caplog.at_level(logging.ERROR),
    ):
        registry.configure = MagicMock()
        registry.active = cloud_port
        _registered_inverter(0, sn="SN-1")
        await _setup_cloud_control()

    assert "Failed to close cloud adapter after discovery" in caplog.text
    assert "Cloud API will be disabled" in caplog.text
    mock_create_thread.assert_not_called()


@pytest.mark.asyncio
async def test_cloud_control_successful_setup_closes_once():
    from unittest.mock import call

    cloud_port = MagicMock()
    cloud_port.station_home = AsyncMock(return_value={})
    cloud_port.gateway_info = AsyncMock(return_value=None)
    cloud_port.device_list = AsyncMock(return_value=[{"deviceType": "Inverter", "serialNumber": "SN-1"}])
    cloud_port.device_dynamic_info = AsyncMock(return_value={})
    cloud_port.device_static_info = AsyncMock(return_value={})
    cloud_port.available_operational_modes = AsyncMock(return_value={})
    cloud_port.close = AsyncMock()

    manager = MagicMock()
    manager.attach_mock(cloud_port.device_list, "device_list")
    manager.attach_mock(cloud_port.available_operational_modes, "modes")
    manager.attach_mock(cloud_port.close, "close")

    with (
        patch("sigenergy2mqtt.main.device_setup.cloud_control_registry") as registry,
        patch("sigenergy2mqtt.main.device_setup.ThreadConfig.create") as mock_create_thread,
    ):
        registry.configure = MagicMock()
        registry.active = cloud_port
        _registered_inverter(0, sn="SN-1")
        await _setup_cloud_control()

    # Verify close count and that it happened exactly once after discovery
    manager.assert_has_calls([
        call.device_list(),
        call.modes(),
        call.close(),
    ])
    cloud_port.close.assert_awaited_once()
    mock_create_thread.assert_called_once()


def make_validation_sensor(suffix: str, address: int = 30001):
    from sigenergy2mqtt.modbus import ModbusDataType
    from sigenergy2mqtt.sensors.base import ReadOnlySensor

    return ReadOnlySensor(
        name=f"Test RO {suffix}",
        object_id=f"sigen_test_ro_{suffix}",
        input_type=InputType.HOLDING,
        plant_index=0,
        device_address=1,
        address=address,
        count=1,
        data_type=ModbusDataType.UINT16,
        scan_interval=10,
        unit=None,
        device_class=None,
        state_class=None,
        icon="mdi:power",
        gain=1.0,
        precision=0,
        protocol_version=ProtocolVersion.V2_4,
        unique_id_override=f"sigen_validation_{suffix}",
    )


def make_validation_device(sensor, unique_id: str = "sigen_validation_device"):
    device = MagicMock()
    device.unique_id = unique_id
    device.log_identity = f"Device[{unique_id}]"
    device.get_all_sensors.return_value = {sensor.unique_id: sensor}
    return device


def validation_payload(firmware_versions, modbus_hash, sensor_ids, validated_ids=None):
    firmware_payload = _inverter_firmware_payload(firmware_versions)
    return json.dumps(
        {
            "cache_version": _PUBLISHABLE_SENSOR_VALIDATION_CACHE_VERSION,
            "inverter_firmware_versions": firmware_payload,
            "inverter_firmware_hash": _validation_hash(firmware_payload),
            "modbus_config_hash": modbus_hash,
            "illegal_sensor_unique_ids": sensor_ids,
            "validated_sensor_unique_ids": sensor_ids if validated_ids is None else validated_ids,
        },
        sort_keys=True,
    )


@pytest.fixture
def clean_config(monkeypatch):
    """Fixture to ensure Config is clean and mocked appropriately for tests."""
    from sigenergy2mqtt.config import Config

    cfg = Config()
    mock_modbus = MagicMock()
    mock_modbus.scan_interval = MagicMock()
    mock_modbus.scan_interval.__int__ = lambda s: 30
    mock_modbus.scan_interval.low = 600
    mock_modbus.scan_interval.medium = 60
    mock_modbus.scan_interval.high = 10
    mock_modbus.scan_interval.realtime = 5
    cfg.modbus = [mock_modbus]
    cfg.pvoutput.enabled = False
    cfg.home_assistant.enabled = False
    cfg.metrics_enabled = False
    cfg.clean = False
    cfg.log_level = logging.INFO
    cfg.persistent_state_path = Path("/tmp")
    cfg.mqtt.anonymous = True

    with _swap_active_config(cfg):
        # Mock validation and logging config to avoid side effects
        monkeypatch.setattr("sigenergy2mqtt.main.main.configure_logging", lambda: None)
        yield cfg


class ConcreteSensor(Sensor):
    """Concrete implementation of Sensor for testing."""

    async def _update_internal_state(self, **kwargs):
        if "value" in kwargs:
            self.set_state(kwargs["value"])
        return True


class TestFirmwareVersion:
    def test_parses_full_firmware_version(self):
        parsed = FirmwareVersion("V122R001C00SPC113B717A")

        assert parsed.platform == 122
        assert parsed.release == 1
        assert parsed.variant == 0
        assert parsed.service_pack == 113
        assert parsed.build == 717
        assert parsed.special_id == "A"

    def test_parses_optional_groups_absent(self):
        parsed = FirmwareVersion("V122R001C00SPC112")

        assert parsed.build is None
        assert parsed.special_id is None

    def test_repr_includes_all_components(self):
        parsed = FirmwareVersion("V122R001C00SPC113B717A")

        assert repr(parsed) == "FirmwareVersion(Platform=122, Release=1, Variant=0, SPC=113, Build=717, SpecialID='A')"

    def test_raises_for_invalid_firmware_version(self):
        with pytest.raises(ValueError, match="Invalid firmware format"):
            FirmwareVersion("invalid")


class TestConfigureLogging:
    """Tests for the configure_logging function."""

    def test_configure_logging_sets_root_level(self):
        """Test that configure_logging sets the root logger level."""
        with (
            patch.object(active_config, "log_level", logging.DEBUG),
            patch.object(type(active_config), "modbus_log_level", new_callable=PropertyMock, return_value=logging.INFO),
            patch.object(active_config.mqtt, "log_level", logging.WARNING),
            patch.object(active_config.pvoutput, "log_level", logging.ERROR),
        ):
            # Reset loggers to known state
            logging.getLogger().setLevel(logging.NOTSET)
            logging.getLogger("pymodbus.logging").setLevel(logging.NOTSET)
            logging.getLogger("paho.mqtt").setLevel(logging.NOTSET)
            logging.getLogger("sigenergy2mqtt.pvoutput").setLevel(logging.NOTSET)

            configure_logging()

            assert logging.getLogger().level == logging.DEBUG
            assert logging.getLogger("pymodbus.logging").level == logging.INFO
            assert logging.getLogger("paho.mqtt").level == logging.WARNING
            assert logging.getLogger("sigenergy2mqtt.pvoutput").level == logging.ERROR

    def test_configure_logging_tty_format(self, monkeypatch):
        """Test the TTY logging format branch."""
        monkeypatch.setattr(os, "isatty", lambda fd: True)
        monkeypatch.setattr(sys.stdout, "fileno", lambda: 1)
        monkeypatch.setattr(active_config, "log_fmt", "")

        with patch("logging.basicConfig") as mock_basic:
            configure_logging()
            fmt_calls = [call for call in mock_basic.call_args_list if "format" in call.kwargs]
            assert fmt_calls, "logging.basicConfig was not called with a 'format' kwarg"
            assert "sigenergy2mqtt:" in fmt_calls[0].kwargs["format"]

    def test_configure_logging_docker_format(self, monkeypatch):
        """Test the Docker logging format branch."""
        monkeypatch.setattr(os, "isatty", lambda fd: False)
        monkeypatch.setattr(sys.stdout, "fileno", lambda: 1)
        monkeypatch.setattr(active_config, "log_fmt", "")
        with patch("sigenergy2mqtt.config.config.Path") as mock_path:
            # Mocking /.dockerenv existance
            mock_path.return_value.is_file.return_value = True
            with patch("logging.basicConfig") as mock_basic:
                configure_logging()
                fmt_calls = [call for call in mock_basic.call_args_list if "format" in call.kwargs]
                assert fmt_calls, "logging.basicConfig was not called with a 'format' kwarg"
                assert "{asctime}" in fmt_calls[0].kwargs["format"]
                assert "sigenergy2mqtt:" not in fmt_calls[0].kwargs["format"]

    def test_configure_logger_level_change_log(self):
        """Test that _configure_logger logs level changes."""
        logger = logging.getLogger("test_logger")
        logger.setLevel(logging.INFO)
        with patch.object(logger, "log") as mock_log:
            _configure_logger("test_logger", logging.DEBUG)
            assert mock_log.called

    def test_configure_logging_adds_noskippedfilter(self):
        """Test that configure_logging adds NoSkippedFilter when appropriate."""
        # Create a mock device to put in active_config.modbus
        mock_device = MagicMock()

        with (
            patch.object(active_config, "log_level", logging.DEBUG),
            patch.object(type(active_config), "modbus_log_level", new_callable=PropertyMock, return_value=logging.ERROR),
            patch.object(active_config.mqtt, "log_level", logging.WARNING),
            patch.object(active_config.pvoutput, "log_level", logging.ERROR),
            patch.object(active_config, "modbus", [mock_device]),
        ):
            # Reset loggers to known state
            logger = logging.getLogger("pymodbus.logging")
            logger.filters = []

            configure_logging()
            filter_obj = next((f for f in logger.filters if f.__class__.__name__ == "_FramerSkipFilter"), None)
            assert filter_obj is not None
            assert isinstance(filter_obj, logging.Filter)

            record1 = logging.LogRecord("name", logging.ERROR, "pathname", 1, "ERROR: request ask for transaction_id=2560 but got id=2559, Skipping.", None, None)

            # With log_skipped = True, message should NOT be filtered out (filter returns True)
            mock_device.log_skipped = True
            assert filter_obj.filter(record1) is True

            # With log_skipped = False, message SHOULD be filtered out (filter returns False)
            mock_device.log_skipped = False
            assert filter_obj.filter(record1) is False

            record2 = logging.LogRecord("name", logging.ERROR, "pathname", 1, "Some other error", None, None)
            assert filter_obj.filter(record2) is True

    def test_framer_skip_filter_repeating_suppressed_through_transport_records(self):
        """Repeating.... after a suppressed Skipping is filtered even when transport-dump
        DEBUG records (send:/recv:/extra:) appear between them."""
        from sigenergy2mqtt.main.logging_setup import _FramerSkipFilter

        mock_device = MagicMock()
        mock_device.log_skipped = False

        with patch.object(active_config, "modbus", [mock_device]):
            f = _FramerSkipFilter()

            skip_record = logging.LogRecord(
                "pymodbus.logging",
                logging.ERROR,
                "base.py",
                82,
                "ERROR: request ask for id=1 but got id=2, Skipping.",
                None,
                None,
            )
            send_record = logging.LogRecord(
                "pymodbus.logging",
                logging.DEBUG,
                "logging.py",
                124,
                "send: 0xe3 0xaa 0x00 0x00 0x00 0x06 0x01 0x04 0x79 0x18 0x00 0x05",
                None,
                None,
            )
            recv_record = logging.LogRecord(
                "pymodbus.logging",
                logging.DEBUG,
                "logging.py",
                124,
                "recv: 0xe3 0xaa 0x00 0x00 0x00 0x0d 0x01 0x04 0x0a extra data: ",
                None,
                None,
            )
            extra_record = logging.LogRecord(
                "pymodbus.logging",
                logging.DEBUG,
                "logging.py",
                124,
                "extra: 0x01 0x02 unexpected data: 0x03",
                None,
                None,
            )
            repeat_record = logging.LogRecord(
                "pymodbus.logging",
                logging.ERROR,
                "base.py",
                82,
                "Repeating....",
                None,
                None,
            )
            unrelated_record = logging.LogRecord(
                "pymodbus.logging",
                logging.ERROR,
                "base.py",
                99,
                "Some completely different error",
                None,
                None,
            )

            # Skipping is suppressed → chain becomes active
            assert f.filter(skip_record) is False
            assert f._chain_active is True

            # Transport-dump records pass through without resetting the chain
            assert f.filter(send_record) is True
            assert f._chain_active is True

            assert f.filter(recv_record) is True
            assert f._chain_active is True

            assert f.filter(extra_record) is True
            assert f._chain_active is True

            # Repeating.... is still suppressed because chain is still active
            assert f.filter(repeat_record) is False
            assert f._chain_active is True  # chain stays open for further repeats

            # An unrelated record ends the chain
            assert f.filter(unrelated_record) is True
            assert f._chain_active is False

    def test_framer_skip_filter_transport_records_do_not_start_chain(self):
        """Transport-dump records that arrive when no chain is active do not start one."""
        from sigenergy2mqtt.main.logging_setup import _FramerSkipFilter

        mock_device = MagicMock()
        mock_device.log_skipped = False

        with patch.object(active_config, "modbus", [mock_device]):
            f = _FramerSkipFilter()

            send_record = logging.LogRecord(
                "pymodbus.logging",
                logging.DEBUG,
                "logging.py",
                124,
                "send: 0xe3 0xaa 0x00 0x00",
                None,
                None,
            )
            repeat_record = logging.LogRecord(
                "pymodbus.logging",
                logging.ERROR,
                "base.py",
                82,
                "Repeating....",
                None,
                None,
            )

            # Transport record with no active chain: passes through, no chain started
            assert f.filter(send_record) is True
            assert f._chain_active is False

            # Repeating.... with no active chain: passes through (not a Skipping repeat)
            assert f.filter(repeat_record) is True
            assert f._chain_active is False


class TestGetState:
    """Tests for the get_state helper function and related sensor behaviors."""

    @pytest.mark.asyncio
    async def test_get_state_success(self):
        """Test successful state retrieval."""
        mock_sensor = MagicMock()
        mock_sensor.get_state = AsyncMock(return_value=42.5)
        mock_sensor.__class__.__name__ = "TestSensor"

        mock_modbus = MagicMock()
        mock_modbus.comm_params.host = "192.168.1.1"
        mock_modbus.comm_params.port = 502

        state = await get_state(mock_sensor, mock_modbus, "test_device")

        assert state == 42.5

    @pytest.mark.asyncio
    async def test_get_state_exception_returns_default(self):
        """Test that exceptions return the default value."""
        mock_sensor = MagicMock()
        mock_sensor.get_state = AsyncMock(side_effect=RuntimeError("Connection failed"))
        mock_sensor.__class__.__name__ = "TestSensor"

        mock_modbus = MagicMock()
        mock_modbus.comm_params.host = "192.168.1.1"
        mock_modbus.comm_params.port = 502

        state = await get_state(mock_sensor, mock_modbus, "test_device", default_value=999)
        assert state == 999

    @pytest.mark.asyncio
    async def test_sensor_get_state_republish(self, clean_config):
        """Test get_state with republish=True."""
        with patch.dict(Sensor._used_unique_ids, clear=True), patch.dict(Sensor._used_object_ids, clear=True):
            sensor = ConcreteSensor(
                name="Test", unique_id="sigen_u1", object_id="sigen_o1", unit=UnitOfPower.WATT, device_class=DeviceClass.POWER, state_class=StateClass.MEASUREMENT, icon="mdi:test", gain=1.0, precision=2
            )
            await sensor.get_state(value=10.1234)
            assert sensor.latest_raw_state == 10.1234
            assert await sensor.get_state(republish=True) == 10.12
            assert await sensor.get_state(republish=True, raw=True) == 10.1234

    @pytest.mark.asyncio
    async def test_ac_charger_running_state_get_state(self):
        """Test AC charger running state mapping."""
        with (
            patch.dict(Sensor._used_unique_ids, clear=True),
            patch.dict(Sensor._used_object_ids, clear=True),
            patch("sigenergy2mqtt.sensors.base.ReadOnlySensor.get_state", new_callable=AsyncMock) as mock_super,
        ):
            sensor = ACChargerRunningState(plant_index=0, device_address=1)
            mock_super.return_value = 5
            assert await sensor.get_state() == "Charging"
            mock_super.return_value = 1
            assert await sensor.get_state() == "EV not connected"

    @pytest.mark.asyncio
    async def test_system_time_zone_get_state(self):
        """Test system timezone conversion."""
        with (
            patch.dict(Sensor._used_unique_ids, clear=True),
            patch.dict(Sensor._used_object_ids, clear=True),
            patch("sigenergy2mqtt.sensors.base.ReadOnlySensor.get_state", new_callable=AsyncMock) as mock_super,
        ):
            sensor = SystemTimeZone(plant_index=0)
            mock_super.return_value = 600  # 10 hours
            assert await sensor.get_state() == "UTC+10:00"
            mock_super.return_value = -300  # -5 hours
            assert await sensor.get_state() == "UTC-05:00"

    @pytest.mark.asyncio
    async def test_inverter_firmware_version_triggers_restart_on_service_pack_change(self):
        """Test that any parsed firmware identity change triggers full restart."""
        with (
            patch.dict(Sensor._used_unique_ids, clear=True),
            patch.dict(Sensor._used_object_ids, clear=True),
            patch("sigenergy2mqtt.sensors.base.ReadOnlySensor.get_state", new_callable=AsyncMock) as mock_super,
        ):
            sensor = InverterFirmwareVersion(plant_index=0, device_address=1)
            mock_device = MagicMock()
            sw = {"value": "V1R1C1SPC1"}

            def _getitem(key):
                if key == "sw":
                    return sw["value"]
                return None

            def _setitem(key, value):
                if key == "sw":
                    sw["value"] = value

            mock_device.__getitem__.side_effect = _getitem
            mock_device.__setitem__.side_effect = _setitem
            mock_device.device_address = 1
            sensor.parent_device = mock_device

            restart_controller.reset()
            mock_super.return_value = "V1R1C1SPC1"
            await sensor.get_state()
            assert not hasattr(mock_device, "rediscover") or mock_device.rediscover is not True
            assert restart_controller.requested is False

            mock_super.return_value = "V1R1C1SPC2"
            await sensor.get_state()
            assert restart_controller.requested is True

    @pytest.mark.asyncio
    async def test_inverter_firmware_version_triggers_restart_on_non_service_pack_change(self):
        """Test that build changes trigger a full restart."""
        with (
            patch.dict(Sensor._used_unique_ids, clear=True),
            patch.dict(Sensor._used_object_ids, clear=True),
            patch("sigenergy2mqtt.sensors.base.ReadOnlySensor.get_state", new_callable=AsyncMock) as mock_super,
        ):
            sensor = InverterFirmwareVersion(plant_index=0, device_address=1)
            mock_device = MagicMock()
            sw = {"value": "V1R1C1SPC1B1"}

            def _getitem(key):
                if key == "sw":
                    return sw["value"]
                return None

            def _setitem(key, value):
                if key == "sw":
                    sw["value"] = value

            mock_device.__getitem__.side_effect = _getitem
            mock_device.__setitem__.side_effect = _setitem
            mock_device.device_address = 1
            sensor.parent_device = mock_device

            restart_controller.reset()
            mock_super.return_value = "V1R1C1SPC1B2"
            await sensor.get_state()
            assert restart_controller.requested is True

    @pytest.mark.asyncio
    async def test_inverter_firmware_version_triggers_restart_on_unparseable_change(self):
        """Test that an unparseable changed firmware value triggers recovery."""
        with (
            patch.dict(Sensor._used_unique_ids, clear=True),
            patch.dict(Sensor._used_object_ids, clear=True),
            patch("sigenergy2mqtt.sensors.base.ReadOnlySensor.get_state", new_callable=AsyncMock) as mock_super,
        ):
            sensor = InverterFirmwareVersion(plant_index=0, device_address=1)
            mock_device = MagicMock()
            sw = {"value": "V1R1C1SPC1"}

            def _getitem(key):
                if key == "sw":
                    return sw["value"]
                return None

            def _setitem(key, value):
                if key == "sw":
                    sw["value"] = value

            mock_device.__getitem__.side_effect = _getitem
            mock_device.__setitem__.side_effect = _setitem
            mock_device.device_address = 1
            sensor.parent_device = mock_device

            restart_controller.reset()
            mock_super.return_value = "firmware-not-parseable"
            await sensor.get_state()
            assert restart_controller.requested is True


class TestModbusHelpers:
    """Tests for Modbus helper functions."""

    def test_get_modbus_url_unknown(self):
        """Test get_modbus_url with unknown client."""
        assert get_modbus_url(None) == "modbus://unknown"  # type: ignore[arg-type]
        assert get_modbus_url(object()) == "modbus://unknown"  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_read_registers_input(self):
        """Test read_registers with INPUT type."""
        mock_client = AsyncMock()
        await read_registers(mock_client, 100, 2, 1, InputType.INPUT)
        mock_client.read_input_registers.assert_called_with(100, count=2, device_id=1)

    @pytest.mark.asyncio
    async def test_read_registers_none_client(self):
        """Test read_registers with None client."""
        with pytest.raises(ValueError, match="modbus_client cannot be None"):
            await read_registers(None, 0, 1, 1, InputType.HOLDING)  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_read_registers_invalid_type(self):
        """Test read_registers with invalid type."""
        mock_client = AsyncMock()
        with pytest.raises(ValueError, match="Unknown input type"):
            await read_registers(mock_client, 0, 1, 1, "INVALID")  # type: ignore[arg-type]


class TestDiscovery:
    """Tests for discovery and probing functions."""

    @pytest.mark.asyncio
    async def test_probe_protocol_success(self, monkeypatch):
        """Test successful protocol probing on first candidate."""
        mock_client = AsyncMock()

        class RR:
            def isError(self):
                return False

        mock_read = AsyncMock(return_value=RR())
        monkeypatch.setattr("sigenergy2mqtt.main.protocol_probe.read_registers", mock_read)

        version = await probe_protocol(mock_client)
        # Verify it tried only the first candidate (succeeded immediately)
        assert mock_read.await_count == 1
        # Verify it returns a valid ProtocolVersion (not the fallback)
        assert isinstance(version, ProtocolVersion)
        assert version != ProtocolVersion.V1_8

    @pytest.mark.asyncio
    async def test_probe_protocol_fallback(self, monkeypatch):
        """Test protocol probing fallback to V1.8."""
        mock_client = AsyncMock()

        class RR:
            def isError(self):
                return True

            exception_code = 0x02

        monkeypatch.setattr("sigenergy2mqtt.main.protocol_probe.read_registers", AsyncMock(return_value=RR()))

        version = await probe_protocol(mock_client)
        assert version == ProtocolVersion.V1_8

    @pytest.mark.asyncio
    async def test_probe_optional_interface_error(self, monkeypatch):
        """Test probe_optional_interface with Modbus error."""
        mock_client = AsyncMock()

        class RR:
            def isError(self):
                return True

            exception_code = 0x02

        monkeypatch.setattr("sigenergy2mqtt.main.protocol_probe.read_registers", AsyncMock(return_value=RR()))

        assert await probe_optional_interface(mock_client, 1, "Test") is False

    @pytest.mark.asyncio
    async def test_probe_optional_interface_exception(self, monkeypatch):
        """Test probe_optional_interface with Exception."""
        mock_client = AsyncMock()
        monkeypatch.setattr("sigenergy2mqtt.main.protocol_probe.read_registers", AsyncMock(side_effect=ModbusException("BOOM")))

        assert await probe_optional_interface(mock_client, 1, "Test") is False


class TestFactories:
    """Tests for device and service factories."""

    @pytest.mark.asyncio
    async def test_make_ac_charger(self):
        """Test make_ac_charger factory."""
        mock_client = AsyncMock()
        mock_plant = MagicMock(unique_id="plant_id", protocol_version=ProtocolVersion.V2_8)
        with patch("sigenergy2mqtt.devices.ACCharger.create", new_callable=AsyncMock) as mock_create:
            mock_create.return_value = MagicMock()
            charger = await make_ac_charger(0, 1, mock_client, mock_plant)
            assert charger.via_device == "plant_id"

    @pytest.mark.asyncio
    async def test_make_dc_charger(self):
        """Test make_dc_charger factory."""
        mock_client = AsyncMock()
        mock_plant = MagicMock()
        mock_plant.protocol_version = ProtocolVersion.V2_8
        with patch("sigenergy2mqtt.devices.DCCharger.create", new_callable=AsyncMock) as mock_create:
            mock_create.return_value = MagicMock()
            charger = await make_dc_charger(
                plant_index=0,
                device_address=1,
                modbus_client=mock_client,
                plant=mock_plant,
                inverter_unique_id="inverter_id",
            )
            assert charger.via_device == "inverter_id"

    @pytest.mark.asyncio
    async def test_make_plant_and_inverter_duplicate_sn(self):
        """Test make_plant_and_inverter with duplicate SN."""
        mock_client = AsyncMock()
        seen = {"SN123"}
        with patch("sigenergy2mqtt.main.device_factories.get_state", AsyncMock(return_value="SN123")):
            inv, plant = await make_plant_and_inverter(0, mock_client, 1, None, seen)
            assert inv is None
            assert plant is None

    @pytest.mark.asyncio
    async def test_make_plant_and_inverter_missing_model(self):
        """Test make_plant_and_inverter missing model ID error."""
        mock_client = AsyncMock()
        seen = set()
        with patch("sigenergy2mqtt.main.device_factories.get_state", side_effect=["SN123", None]), pytest.raises(ValueError, match="Model ID cannot be None"):
            await make_plant_and_inverter(0, mock_client, 1, None, seen)

    @pytest.mark.asyncio
    async def test_make_plant_and_inverter_pv_inverter(self):
        """Test make_plant_and_inverter detection of PVInverter."""
        mock_client = AsyncMock()
        seen = set()
        # SN, Model, PACKBCUCount (0 for PVInverter), SystemTimeZone, InverterFirmwareVersion, OutputType, ESSPreHeatingEnable
        with (
            patch("sigenergy2mqtt.main.device_factories.get_state", side_effect=["SN1", "MDL1", 0, 600, "V122R001C00SPC112B701P", 1, None]),
            patch("sigenergy2mqtt.main.device_factories.probe_protocol", AsyncMock(return_value=ProtocolVersion.V2_8)),
            patch("sigenergy2mqtt.main.device_factories.probe_optional_interface", AsyncMock(return_value=False)),
            patch("sigenergy2mqtt.devices.PowerPlant.create", AsyncMock(return_value=MagicMock(protocol_version=ProtocolVersion.V2_8, unique_id="p1"))),
            patch("sigenergy2mqtt.devices.Inverter.create", AsyncMock(return_value=MagicMock())),
        ):
            inv, plant = await make_plant_and_inverter(0, mock_client, 1, None, seen)
            assert inv is not None
            assert plant is not None

    @pytest.mark.asyncio
    async def test_make_plant_and_inverter_spc113_keeps_ems_mode_check_config(self, clean_config):
        """ems_mode_check is a shared setting, so it is not changed for SPC113 to SPC116 (the plant leaves the limits ungated instead)."""
        mock_client = AsyncMock()
        mock_client.comm_params.host = "h"
        mock_client.comm_params.port = 502
        seen = set()
        clean_config.ems_mode_check = True
        with (
            patch("sigenergy2mqtt.main.device_factories.get_state", side_effect=["SN1", "MDL1", 1, 600, "V122R001C00SPC113B717A", 1, None]),
            patch("sigenergy2mqtt.main.device_factories.probe_protocol", AsyncMock(return_value=ProtocolVersion.V2_8)),
            patch("sigenergy2mqtt.main.device_factories.probe_optional_interface", AsyncMock(return_value=False)),
            patch("sigenergy2mqtt.devices.PowerPlant.create", AsyncMock(return_value=MagicMock(protocol_version=ProtocolVersion.V2_8, unique_id="p1"))),
            patch("sigenergy2mqtt.sensors.inverter.read_only.InverterFirmwareVersion.get_state", AsyncMock(return_value="V122R001C00SPC113B717A")),
            patch("sigenergy2mqtt.sensors.inverter.read_only.InverterModel.get_state", AsyncMock(return_value="MDL1")),
            patch("sigenergy2mqtt.sensors.inverter.read_only.PACKBCUCount.get_state", AsyncMock(return_value=1)),
            patch("sigenergy2mqtt.sensors.inverter.read_only.PVStringCount.get_state", AsyncMock(return_value=1)),
            patch("sigenergy2mqtt.sensors.inverter.read_only.InverterSerialNumber.get_state", AsyncMock(return_value="SN1")),
            patch("sigenergy2mqtt.sensors.inverter.read_only.OutputType.get_state", AsyncMock(return_value=1)),
        ):
            await make_plant_and_inverter(0, mock_client, 1, None, seen)
            assert clean_config.ems_mode_check is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("firmware", ["V122R001C00SPC112B701P", "V122R001C00SPC117", "V122R001C00SPC118"])
    async def test_make_plant_and_inverter_keeps_ems_mode_check_config(self, clean_config, firmware):
        """Test ems_mode_check remains as configured whatever the firmware."""
        mock_client = AsyncMock()
        mock_client.comm_params.host = "h"
        mock_client.comm_params.port = 502
        seen = set()
        clean_config.ems_mode_check = True
        with (
            patch("sigenergy2mqtt.main.device_factories.get_state", side_effect=["SN1", "MDL1", 1, 600, firmware, 1, None]),
            patch("sigenergy2mqtt.main.device_factories.probe_protocol", AsyncMock(return_value=ProtocolVersion.V2_8)),
            patch("sigenergy2mqtt.main.device_factories.probe_optional_interface", AsyncMock(return_value=False)),
            patch("sigenergy2mqtt.devices.PowerPlant.create", AsyncMock(return_value=MagicMock(protocol_version=ProtocolVersion.V2_8, unique_id="p1"))),
            patch("sigenergy2mqtt.sensors.inverter.read_only.InverterFirmwareVersion.get_state", AsyncMock(return_value=firmware)),
            patch("sigenergy2mqtt.sensors.inverter.read_only.InverterModel.get_state", AsyncMock(return_value="MDL1")),
            patch("sigenergy2mqtt.sensors.inverter.read_only.PACKBCUCount.get_state", AsyncMock(return_value=1)),
            patch("sigenergy2mqtt.sensors.inverter.read_only.PVStringCount.get_state", AsyncMock(return_value=1)),
            patch("sigenergy2mqtt.sensors.inverter.read_only.InverterSerialNumber.get_state", AsyncMock(return_value="SN1")),
            patch("sigenergy2mqtt.sensors.inverter.read_only.OutputType.get_state", AsyncMock(return_value=1)),
        ):
            await make_plant_and_inverter(0, mock_client, 1, None, seen)
            assert clean_config.ems_mode_check is True

    async def test_make_plant_and_inverter_old_protocol_consumption_reset(self, clean_config):
        """Test consumption reset for old protocols."""
        mock_client = AsyncMock()
        mock_client.comm_params.host = "h"
        mock_client.comm_params.port = 502
        mock_client.__format__ = lambda f: "h:502"  # type: ignore[assignment]
        seen = set()
        clean_config.consumption = ConsumptionMethod.CALCULATED
        # SN, Model, PACKBCUCount, SystemTimeZone, InverterFirmwareVersion, OutputType, ESSPreHeatingEnable
        with (
            patch("sigenergy2mqtt.main.device_factories.get_state", side_effect=["SN1", "MDL1", 1, 600, "V122R001C00SPC112B701P", 1, None]),
            patch("sigenergy2mqtt.main.device_factories.probe_protocol", AsyncMock(return_value=ProtocolVersion.V1_8)),
            patch("sigenergy2mqtt.main.device_factories.probe_optional_interface", AsyncMock(return_value=False)),
            patch("sigenergy2mqtt.devices.PowerPlant.create", AsyncMock(return_value=MagicMock(protocol_version=ProtocolVersion.V1_8, unique_id="p1"))),
            patch("sigenergy2mqtt.devices.Inverter.create", AsyncMock(return_value=MagicMock())),
        ):
            await make_plant_and_inverter(0, mock_client, 1, None, seen)
            assert clean_config.consumption == ConsumptionMethod.CALCULATED

    def test_make_plant_and_inverter_passes_firmware_to_powerplant_create(self):
        """Ensure firmware read from inverter is forwarded to PowerPlant.create."""
        mock_client = AsyncMock()
        seen = set()
        mock_plant = MagicMock(protocol_version=ProtocolVersion.V2_8, unique_id="p1")

        with (
            patch("sigenergy2mqtt.main.device_factories.get_state", side_effect=["SN1", "MDL1", 1, 600, "V122R001C00SPC113B717A", 1, None]),
            patch("sigenergy2mqtt.main.device_factories.probe_protocol", AsyncMock(return_value=ProtocolVersion.V2_8)),
            patch("sigenergy2mqtt.main.device_factories.probe_optional_interface", AsyncMock(return_value=False)),
            patch("sigenergy2mqtt.devices.PowerPlant.create", AsyncMock(return_value=mock_plant)) as mock_plant_create,
            patch("sigenergy2mqtt.devices.Inverter.create", AsyncMock(return_value=MagicMock())),
        ):
            asyncio.run(make_plant_and_inverter(0, mock_client, 1, None, seen))

            assert mock_plant_create.await_count == 1
            assert mock_plant_create.await_args is not None
            assert str(mock_plant_create.await_args.args[2]) == "V122R001C00SPC113B717A"

    def test_make_plant_and_inverter_existing_plant_skips_output_type_and_firmware_reads(self):
        """When plant already exists, only inverter is created and no plant-only reads occur."""
        mock_client = AsyncMock()
        seen = set()
        existing_plant = MagicMock(protocol_version=ProtocolVersion.V2_8, unique_id="p-existing")

        with (
            patch("sigenergy2mqtt.main.device_factories.get_state", side_effect=["SN1", "MDL1", 1, 600]) as mock_get_state,
            patch("sigenergy2mqtt.main.device_factories.probe_optional_interface", AsyncMock(return_value=False)),
            patch("sigenergy2mqtt.devices.Inverter.create", AsyncMock(return_value=MagicMock())),
            patch("sigenergy2mqtt.devices.PowerPlant.create", AsyncMock()) as mock_plant_create,
        ):
            asyncio.run(make_plant_and_inverter(0, mock_client, 1, existing_plant, seen))

            assert mock_get_state.await_count == 4
            mock_plant_create.assert_not_called()

    @pytest.mark.asyncio
    async def test_make_plant_and_inverter_missing_output_type(self, clean_config):
        """Test make_plant_and_inverter missing OutputType error."""
        mock_client = AsyncMock()
        mock_client.comm_params.host = "h"
        mock_client.comm_params.port = 502
        mock_client.__format__ = lambda f: "h:502"  # type: ignore[assignment]
        seen = set()
        # SN, Model, PACKBCUCount, SystemTimeZone, InverterFirmwareVersion, OutputType (returns None)
        with (
            patch("sigenergy2mqtt.main.device_factories.get_state", side_effect=["SN1", "MDL1", 1, 600, "V122R001C00SPC112B701P", None]),
            patch("sigenergy2mqtt.main.device_factories.probe_protocol", AsyncMock(return_value=ProtocolVersion.V2_8)),
            patch("sigenergy2mqtt.main.device_factories.probe_optional_interface", AsyncMock(return_value=False)),
            pytest.raises(ValueError, match="OutputType cannot be None"),
        ):
            await make_plant_and_inverter(0, mock_client, 1, None, seen)


@pytest.mark.asyncio
async def test_probe_protocol_candidates_and_error(monkeypatch):
    """Test protocol probing through candidates with errors/exceptions."""
    mock_client = AsyncMock()
    mock_client.comm_params.host = "h"
    mock_client.comm_params.port = 502

    class RR:
        def __init__(self, error):
            self._error = error

        def isError(self):
            return self._error

        def __format__(self, format_spec):
            return "RR"

        def __str__(self):
            return "RR"

        exception_code = 0x02

    # Mocking read_registers to fail first 3 and succeed on the 4th candidate
    responses = [RR(True), RR(True), RuntimeError("BOOM"), RR(False)]
    mock_read = AsyncMock(side_effect=responses)
    monkeypatch.setattr("sigenergy2mqtt.main.protocol_probe.read_registers", mock_read)

    # Should skip first 3 candidates (fail, fail, exception) and succeed on 4th
    version = await probe_protocol(mock_client)
    # Verify it tried exactly 4 candidates before succeeding
    assert mock_read.await_count == 4
    # Verify it returns a valid ProtocolVersion (not the fallback)
    assert isinstance(version, ProtocolVersion)
    assert version != ProtocolVersion.V1_8

    # Test complete failure fallback to V1_8
    monkeypatch.setattr("sigenergy2mqtt.main.protocol_probe.read_registers", AsyncMock(return_value=RR(True)))
    version = await probe_protocol(mock_client)
    assert version == ProtocolVersion.V1_8


@pytest.mark.asyncio
async def test_probe_optional_interface_success(monkeypatch):
    """Test successful probe_optional_interface."""
    mock_client = AsyncMock()
    mock_client.comm_params.host = "h"
    mock_client.comm_params.port = 502

    class RR:
        def isError(self):
            return False

        def __str__(self):
            return "RR"

        def __format__(self, format_spec):
            return "RR"

    monkeypatch.setattr("sigenergy2mqtt.main.protocol_probe.read_registers", AsyncMock(return_value=RR()))
    assert await probe_optional_interface(mock_client, 1, "Test") is True


@pytest.mark.asyncio
async def test_setup_devices_ignored_host(clean_config):
    """Test branch where Modbus host is ignored (no registers enabled)."""
    clean_config.modbus[0].registers.read_only = False
    clean_config.modbus[0].registers.read_write = False
    clean_config.modbus[0].registers.write_only = False
    seen = set()
    thread_config_registry.clear()
    configs, _proto = await setup_devices(seen)
    assert len(configs) == 0


@pytest.mark.asyncio
async def test_setup_devices_omits_cloud_control_when_discovery_fails(clean_config):
    clean_config.modbus[0].registers.read_only = False
    clean_config.modbus[0].registers.read_write = False
    clean_config.modbus[0].registers.write_only = False
    cloud_port = MagicMock()
    cloud_port.station_home = AsyncMock(return_value={})
    cloud_port.gateway_info = AsyncMock(return_value=None)
    cloud_port.device_list = AsyncMock(side_effect=CloudControlAuthError("bad credentials"))
    cloud_port.close = AsyncMock()
    thread_config_registry.clear()

    with patch("sigenergy2mqtt.main.device_setup.cloud_control_registry") as registry:
        registry.active = cloud_port
        configs, _ = await setup_devices(set())

    assert configs == []
    cloud_port.close.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_setup_devices_connection_failure(clean_config, monkeypatch):
    """Test connection failure in setup_devices."""
    mock_client = FmtAsyncMock(connected=False)
    # Ensure nested attributes used in f-strings are also FmtMocks
    mock_client.comm_params = FmtMock()
    mock_client.comm_params.host = "h"
    mock_client.comm_params.port = 502
    mock_client.__str__ = lambda: "h:502"  # type: ignore[assignment]
    mock_client.__aenter__.return_value = mock_client
    monkeypatch.setattr("sigenergy2mqtt.main.device_setup.ModbusClient", lambda *a, **k: mock_client)

    # Also need to mock active_config.modbus[plant_index] attributes
    clean_config.modbus[0] = FmtMock(wraps=clean_config.modbus[0])
    clean_config.modbus[0].host = "h"
    clean_config.modbus[0].port = 502

    # A failed connection no longer exits: setup waits for the host to become reachable
    wait = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr("sigenergy2mqtt.main.device_setup._wait_for_modbus", wait)
    with pytest.raises(asyncio.CancelledError):
        await setup_devices(set())
    wait.assert_awaited_once_with(mock_client, "h", 502)


@pytest.mark.asyncio
async def test_coverage_gap_closers(clean_config, monkeypatch):
    """Test specific lines and branches identified as missing coverage."""
    # Line 246-247: consumption reset warning
    mock_client = AsyncMock()
    mock_client.comm_params.host = "h"
    mock_client.comm_params.port = 502
    seen = set()
    clean_config.consumption = ConsumptionMethod.TOTAL
    with (
        patch("sigenergy2mqtt.main.device_factories.get_state", side_effect=["SN1", "MDL1", 1, 600, "V122R001C00SPC112B701P", 1, None]),
        patch("sigenergy2mqtt.main.device_factories.probe_protocol", AsyncMock(return_value=ProtocolVersion.V1_8)),
        patch("sigenergy2mqtt.main.device_factories.probe_optional_interface", AsyncMock(return_value=False)),
        patch("sigenergy2mqtt.devices.PowerPlant.create", AsyncMock(return_value=MagicMock(protocol_version=ProtocolVersion.V1_8, unique_id="p1"))),
        patch("sigenergy2mqtt.devices.Inverter.create", AsyncMock(return_value=MagicMock())),
        patch("sigenergy2mqtt.main.device_factories.logger.warning") as mock_warn,
    ):
        await make_plant_and_inverter(0, mock_client, 1, None, seen)
        assert clean_config.consumption == ConsumptionMethod.CALCULATED
        assert mock_warn.called

    # Line 254: plant already exists branch
    mock_plant = MagicMock(protocol_version=ProtocolVersion.V2_8, unique_id="p1")
    with (
        patch("sigenergy2mqtt.main.device_factories.get_state", side_effect=["SN2", "MDL1", 1, 600]),
        patch("sigenergy2mqtt.main.device_factories.probe_protocol", AsyncMock(return_value=ProtocolVersion.V2_8)),
        patch("sigenergy2mqtt.main.device_factories.probe_optional_interface", AsyncMock(return_value=False)),
        patch("sigenergy2mqtt.devices.Inverter.create", AsyncMock(return_value=MagicMock())),
    ):
        _inv, plant = await make_plant_and_inverter(0, mock_client, 1, mock_plant, seen)
        assert plant is mock_plant

    from sigenergy2mqtt.modbus import ModbusDataType
    from sigenergy2mqtt.sensors.base import ReadOnlySensor

    sensor = ReadOnlySensor(
        name="Test RO",
        object_id="sigen_test_ro",
        input_type=InputType.HOLDING,
        plant_index=0,
        device_address=1,
        address=30001,
        count=1,
        data_type=ModbusDataType.UINT16,
        scan_interval=10,
        unit=None,
        device_class=None,
        state_class=None,
        icon="mdi:power",
        gain=1.0,
        precision=0,
        protocol_version=ProtocolVersion.V2_4,
    )
    device = MagicMock()
    device.get_all_sensors.return_value = {"sensor": sensor}

    class RR:
        def isError(self):
            return True

        exception_code = 0x02

    monkeypatch.setattr("sigenergy2mqtt.main.validation.read_registers", AsyncMock(return_value=RR()))
    await validate_publishable_sensors(mock_client, device)
    assert sensor.publishable is False
    assert sensor.illegal_data_address is True


@pytest.mark.asyncio
async def test_validate_publishable_sensors_saves_illegal_address_cache(clean_config, monkeypatch):
    import sigenergy2mqtt.main.validation as main_mod

    sensor = make_validation_sensor("cache_save", 30011)
    device = make_validation_device(sensor, "sigen_validation_cache_save_device")
    firmware_versions = {1: "V100R001C00SPC112B107G", 2: "V100R001C00SPC113"}
    mock_client = AsyncMock()

    load = AsyncMock(return_value=None)
    save = AsyncMock()
    monkeypatch.setattr(main_mod.state_store, "load", load)
    monkeypatch.setattr(main_mod.state_store, "save", save)
    monkeypatch.setattr(main_mod, "read_registers", AsyncMock(return_value=IllegalAddressResponse()))
    monkeypatch.setattr(main_mod, "_current_modbus_config_hash", lambda: "modbus-a")

    await main_mod.validate_publishable_sensors(mock_client, device, firmware_versions)

    assert sensor.publishable is False
    assert sensor.illegal_data_address is True
    assert main_mod.read_registers.await_count == main_mod._ILLEGAL_ADDRESS_ATTEMPTS  # type: ignore[union-attr]
    main_mod.state_store.save.assert_awaited_once()  # type: ignore[union-attr]
    assert main_mod.state_store.save.await_args is not None  # type: ignore[union-attr]
    saved_payload = json.loads(main_mod.state_store.save.await_args.args[2])  # type: ignore[union-attr]
    assert saved_payload["inverter_firmware_versions"] == {"1": firmware_versions[1], "2": firmware_versions[2]}
    assert saved_payload["modbus_config_hash"] == "modbus-a"
    assert saved_payload["illegal_sensor_unique_ids"] == [sensor.unique_id]
    assert saved_payload["validated_sensor_unique_ids"] == [sensor.unique_id]


@pytest.mark.asyncio
async def test_validate_publishable_sensors_cache_hit_still_illegal_is_applied_without_resaving(clean_config, monkeypatch, caplog):
    sensor = make_validation_sensor("cache_hit", 30012)
    device = make_validation_device(sensor, "sigen_validation_cache_hit_device")
    firmware_versions = {1: "V100R001C00SPC112B107G"}
    mock_client = AsyncMock()

    monkeypatch.setattr("sigenergy2mqtt.main.validation._current_modbus_config_hash", lambda: "modbus-a")
    monkeypatch.setattr(
        "sigenergy2mqtt.main.validation.state_store.load",
        AsyncMock(return_value=validation_payload(firmware_versions, "modbus-a", [sensor.unique_id])),
    )
    save = AsyncMock()
    monkeypatch.setattr("sigenergy2mqtt.main.validation.state_store.save", save)
    read_registers = AsyncMock(return_value=IllegalAddressResponse())
    monkeypatch.setattr("sigenergy2mqtt.main.validation.read_registers", read_registers)

    with caplog.at_level(logging.DEBUG):
        await validate_publishable_sensors(mock_client, device, firmware_versions)

    assert sensor.publishable is False
    assert sensor.illegal_data_address is True
    assert read_registers.await_count == _ILLEGAL_ADDRESS_ATTEMPTS  # a cached verdict is re-confirmed, never trusted blindly
    save.assert_not_awaited()  # nothing changed, so the persisted entry is left alone
    assert "not supported on this device/firmware: ILLEGAL DATA ADDRESS 30012" in caplog.text


@pytest.mark.asyncio
async def test_validate_publishable_sensors_rescans_when_any_inverter_firmware_changes(clean_config, monkeypatch):
    sensor = make_validation_sensor("firmware_change", 30013)
    device = make_validation_device(sensor, "sigen_validation_firmware_change_device")
    persisted_firmware_versions = {1: "V100R001C00SPC112B107G", 2: "V100R001C00SPC113"}
    current_firmware_versions = {1: "V100R001C00SPC112B107G", 2: "V100R001C00SPC114"}
    mock_client = AsyncMock()

    monkeypatch.setattr("sigenergy2mqtt.main.validation._current_modbus_config_hash", lambda: "modbus-a")
    monkeypatch.setattr(
        "sigenergy2mqtt.main.validation.state_store.load",
        AsyncMock(return_value=validation_payload(persisted_firmware_versions, "modbus-a", [sensor.unique_id])),
    )
    save = AsyncMock()
    monkeypatch.setattr("sigenergy2mqtt.main.validation.state_store.save", save)
    read_registers = AsyncMock(return_value=IllegalAddressResponse())
    monkeypatch.setattr("sigenergy2mqtt.main.validation.read_registers", read_registers)

    await validate_publishable_sensors(mock_client, device, current_firmware_versions)

    assert read_registers.await_count == _ILLEGAL_ADDRESS_ATTEMPTS
    save.assert_awaited_once()


@pytest.mark.asyncio
async def test_validate_publishable_sensors_rescans_when_modbus_config_changes(clean_config, monkeypatch):
    sensor = make_validation_sensor("modbus_change", 30014)
    device = make_validation_device(sensor, "sigen_validation_modbus_change_device")
    firmware_versions = {1: "V100R001C00SPC112B107G"}
    mock_client = AsyncMock()

    monkeypatch.setattr("sigenergy2mqtt.main.validation._current_modbus_config_hash", lambda: "modbus-b")
    monkeypatch.setattr(
        "sigenergy2mqtt.main.validation.state_store.load",
        AsyncMock(return_value=validation_payload(firmware_versions, "modbus-a", [sensor.unique_id])),
    )
    save = AsyncMock()
    monkeypatch.setattr("sigenergy2mqtt.main.validation.state_store.save", save)
    read_registers = AsyncMock(return_value=IllegalAddressResponse())
    monkeypatch.setattr("sigenergy2mqtt.main.validation.read_registers", read_registers)

    await validate_publishable_sensors(mock_client, device, firmware_versions)

    assert read_registers.await_count == _ILLEGAL_ADDRESS_ATTEMPTS
    save.assert_awaited_once()


@pytest.mark.asyncio
async def test_validate_publishable_sensors_ignores_non_inverter_device_attributes(clean_config, monkeypatch):
    sensor = make_validation_sensor("device_attrs_ignored", 30015)
    device = make_validation_device(sensor, "sigen_validation_device_attrs_ignored_device")
    device["hw"] = "device-hardware-that-is-not-firmware"
    device["sw"] = "device-software-that-is-not-firmware"
    firmware_versions = {1: "V100R001C00SPC112B107G"}
    mock_client = AsyncMock()

    monkeypatch.setattr("sigenergy2mqtt.main.validation._current_modbus_config_hash", lambda: "modbus-a")
    monkeypatch.setattr(
        "sigenergy2mqtt.main.validation.state_store.load",
        AsyncMock(return_value=validation_payload(firmware_versions, "modbus-a", [sensor.unique_id])),
    )
    save = AsyncMock()
    monkeypatch.setattr("sigenergy2mqtt.main.validation.state_store.save", save)
    read_registers = AsyncMock(return_value=IllegalAddressResponse())
    monkeypatch.setattr("sigenergy2mqtt.main.validation.read_registers", read_registers)

    await validate_publishable_sensors(mock_client, device, firmware_versions)

    assert sensor.publishable is False
    save.assert_not_awaited()  # the cache was a hit: device attributes are not part of the firmware hash


class _ScriptedReads:
    """read_registers stand-in answering each address from a script of responses, in order.

    The last response is repeated once the script is used up.
    """

    def __init__(self, script: dict[int, list]):
        self.script = {address: list(responses) for address, responses in script.items()}
        self.calls: list[int] = []

    async def __call__(self, client, address, count, device_id, input_type):
        self.calls.append(address)
        responses = self.script[address]
        response = responses.pop(0) if len(responses) > 1 else responses[0]
        if isinstance(response, BaseException):
            raise response
        return response


class OkResponse:
    exception_code = 0

    def isError(self):
        return False


def _multi_sensor_device(*sensors, unique_id="sigen_validation_multi_device"):
    device = MagicMock()
    device.unique_id = unique_id
    device.log_identity = f"Device[{unique_id}]"
    device.get_all_sensors.return_value = {s.unique_id: s for s in sensors}
    return device


@pytest.mark.asyncio
async def test_validate_publishable_sensors_transient_illegal_address_is_not_flagged_or_cached(clean_config, monkeypatch):
    """A 0x02 that clears on a retry must neither disable the sensor nor be persisted."""
    import sigenergy2mqtt.main.validation as main_mod

    sensor = make_validation_sensor("transient", 30021)
    device = make_validation_device(sensor, "sigen_validation_transient_device")
    reads = _ScriptedReads({30021: [IllegalAddressResponse(), IllegalAddressResponse(), OkResponse()]})
    save = AsyncMock()
    monkeypatch.setattr(main_mod.state_store, "load", AsyncMock(return_value=None))
    monkeypatch.setattr(main_mod.state_store, "save", save)
    monkeypatch.setattr(main_mod, "read_registers", reads)
    monkeypatch.setattr(main_mod, "_current_modbus_config_hash", lambda: "modbus-a")

    await main_mod.validate_publishable_sensors(AsyncMock(), device, {1: "fw"})

    assert sensor.publishable is True
    assert sensor.illegal_data_address is False
    assert reads.calls == [30021, 30021, 30021]
    saved = json.loads(save.await_args.args[2])
    assert saved["illegal_sensor_unique_ids"] == []
    assert saved["validated_sensor_unique_ids"] == [sensor.unique_id]


@pytest.mark.asyncio
async def test_validate_publishable_sensors_retries_only_suspect_sensors_with_a_single_delay(clean_config, monkeypatch):
    import sigenergy2mqtt.main.validation as main_mod

    good = make_validation_sensor("retry_good", 30031)
    bad_a = make_validation_sensor("retry_bad_a", 30032)
    bad_b = make_validation_sensor("retry_bad_b", 30033)
    device = _multi_sensor_device(good, bad_a, bad_b)
    reads = _ScriptedReads({30031: [OkResponse()], 30032: [IllegalAddressResponse()], 30033: [IllegalAddressResponse()]})
    sleeps: list[float] = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(main_mod.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(main_mod.state_store, "load", AsyncMock(return_value=None))
    monkeypatch.setattr(main_mod.state_store, "save", AsyncMock())
    monkeypatch.setattr(main_mod, "read_registers", reads)
    monkeypatch.setattr(main_mod, "_current_modbus_config_hash", lambda: "modbus-a")

    await main_mod.validate_publishable_sensors(AsyncMock(), device, {1: "fw"})

    assert reads.calls.count(30031) == 1  # a readable sensor is never re-read
    assert reads.calls.count(30032) == _ILLEGAL_ADDRESS_ATTEMPTS
    assert reads.calls.count(30033) == _ILLEGAL_ADDRESS_ATTEMPTS
    assert len(sleeps) == _ILLEGAL_ADDRESS_ATTEMPTS - 1  # one delay per retry pass, however many sensors are suspect
    assert good.publishable is True
    assert bad_a.publishable is False
    assert bad_b.publishable is False


@pytest.mark.asyncio
async def test_validate_publishable_sensors_timeout_during_retry_leaves_sensor_publishable_and_uncached(clean_config, monkeypatch):
    import sigenergy2mqtt.main.validation as main_mod

    sensor = make_validation_sensor("retry_timeout", 30041)
    device = make_validation_device(sensor, "sigen_validation_retry_timeout_device")
    reads = _ScriptedReads({30041: [IllegalAddressResponse(), TimeoutError("timed out")]})
    save = AsyncMock()
    monkeypatch.setattr(main_mod.state_store, "load", AsyncMock(return_value=None))
    monkeypatch.setattr(main_mod.state_store, "save", save)
    monkeypatch.setattr(main_mod, "read_registers", reads)
    monkeypatch.setattr(main_mod, "_current_modbus_config_hash", lambda: "modbus-a")

    await main_mod.validate_publishable_sensors(AsyncMock(), device, {1: "fw"})

    assert sensor.publishable is True
    assert sensor.illegal_data_address is False
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_validate_publishable_sensors_cached_illegal_sensor_that_is_now_readable_recovers(clean_config, monkeypatch, caplog):
    """A wrong cached verdict is corrected on the next startup and the cache rewritten."""
    import sigenergy2mqtt.main.validation as main_mod

    sensor = make_validation_sensor("recovers", 30051)
    other = make_validation_sensor("recovers_other", 30052)
    device = _multi_sensor_device(sensor, other)
    firmware_versions = {1: "fw"}
    reads = _ScriptedReads({30051: [OkResponse()], 30052: [OkResponse()]})
    save = AsyncMock()
    monkeypatch.setattr(main_mod, "_current_modbus_config_hash", lambda: "modbus-a")
    monkeypatch.setattr(
        main_mod.state_store,
        "load",
        AsyncMock(return_value=validation_payload(firmware_versions, "modbus-a", [sensor.unique_id], [sensor.unique_id, other.unique_id])),
    )
    monkeypatch.setattr(main_mod.state_store, "save", save)
    monkeypatch.setattr(main_mod, "read_registers", reads)

    with caplog.at_level(logging.INFO):
        await main_mod.validate_publishable_sensors(AsyncMock(), device, firmware_versions)

    assert sensor.publishable is True
    assert sensor.illegal_data_address is False
    assert reads.calls == [30051]  # only the cached-illegal sensor is probed; the validated one is trusted
    saved = json.loads(save.await_args.args[2])
    assert saved["illegal_sensor_unique_ids"] == []
    assert sorted(saved["validated_sensor_unique_ids"]) == sorted([sensor.unique_id, other.unique_id])
    assert "now supported" in caplog.text


@pytest.mark.asyncio
async def test_validate_publishable_sensors_cached_illegal_sensor_unreadable_keeps_verdict_without_resaving(clean_config, monkeypatch):
    import sigenergy2mqtt.main.validation as main_mod

    sensor = make_validation_sensor("unreadable", 30061)
    device = make_validation_device(sensor, "sigen_validation_unreadable_device")
    firmware_versions = {1: "fw"}
    save = AsyncMock()
    monkeypatch.setattr(main_mod, "_current_modbus_config_hash", lambda: "modbus-a")
    monkeypatch.setattr(main_mod.state_store, "load", AsyncMock(return_value=validation_payload(firmware_versions, "modbus-a", [sensor.unique_id])))
    monkeypatch.setattr(main_mod.state_store, "save", save)
    monkeypatch.setattr(main_mod, "read_registers", _ScriptedReads({30061: [ConnectionError("down")]}))

    await main_mod.validate_publishable_sensors(AsyncMock(), device, firmware_versions)

    assert sensor.publishable is False  # no new evidence, so the cached verdict stands for this run
    assert sensor.illegal_data_address is True
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_validate_publishable_sensors_cache_hit_probes_sensors_the_cache_has_not_seen(clean_config, monkeypatch):
    """A sensor added by a software update on unchanged firmware is probed, not assumed supported."""
    import sigenergy2mqtt.main.validation as main_mod

    known = make_validation_sensor("known", 30071)
    new = make_validation_sensor("brand_new", 30072)
    device = _multi_sensor_device(known, new)
    firmware_versions = {1: "fw"}
    reads = _ScriptedReads({30072: [IllegalAddressResponse()]})
    save = AsyncMock()
    monkeypatch.setattr(main_mod, "_current_modbus_config_hash", lambda: "modbus-a")
    monkeypatch.setattr(main_mod.state_store, "load", AsyncMock(return_value=validation_payload(firmware_versions, "modbus-a", [], [known.unique_id])))
    monkeypatch.setattr(main_mod.state_store, "save", save)
    monkeypatch.setattr(main_mod, "read_registers", reads)

    await main_mod.validate_publishable_sensors(AsyncMock(), device, firmware_versions)

    assert set(reads.calls) == {30072}
    assert known.publishable is True
    assert new.publishable is False
    saved = json.loads(save.await_args.args[2])
    assert saved["illegal_sensor_unique_ids"] == [new.unique_id]
    assert sorted(saved["validated_sensor_unique_ids"]) == sorted([known.unique_id, new.unique_id])


@pytest.mark.asyncio
async def test_validate_publishable_sensors_cache_hit_with_nothing_to_probe_reads_nothing(clean_config, monkeypatch):
    import sigenergy2mqtt.main.validation as main_mod

    sensor = make_validation_sensor("all_good", 30081)
    device = make_validation_device(sensor, "sigen_validation_all_good_device")
    firmware_versions = {1: "fw"}
    reads = AsyncMock()
    save = AsyncMock()
    monkeypatch.setattr(main_mod, "_current_modbus_config_hash", lambda: "modbus-a")
    monkeypatch.setattr(main_mod.state_store, "load", AsyncMock(return_value=validation_payload(firmware_versions, "modbus-a", [], [sensor.unique_id])))
    monkeypatch.setattr(main_mod.state_store, "save", save)
    monkeypatch.setattr(main_mod, "read_registers", reads)

    await main_mod.validate_publishable_sensors(AsyncMock(), device, firmware_versions)

    assert sensor.publishable is True
    reads.assert_not_awaited()
    save.assert_not_awaited()


def test_is_valid_validation_cache_payload_rejects_version_1_payload():
    """Version 1 entries predate validated_sensor_unique_ids and are discarded, forcing one full rescan."""
    from sigenergy2mqtt.main.validation import _is_valid_validation_cache_payload

    v1 = {
        "cache_version": 1,
        "inverter_firmware_versions": {},
        "inverter_firmware_hash": "h",
        "modbus_config_hash": "m",
        "illegal_sensor_unique_ids": [],
    }
    assert _is_valid_validation_cache_payload(json.dumps(v1)) is False
    v2 = {**v1, "cache_version": _PUBLISHABLE_SENSOR_VALIDATION_CACHE_VERSION, "validated_sensor_unique_ids": []}
    assert _is_valid_validation_cache_payload(json.dumps(v2)) is True
    assert _is_valid_validation_cache_payload(json.dumps({**v2, "validated_sensor_unique_ids": [1]})) is False


@pytest.mark.asyncio
async def test_clear_validation_cache_deletes_all_validation_entries(monkeypatch):
    import sigenergy2mqtt.main.validation as main_mod
    from sigenergy2mqtt.persistence import Category

    delete_matching = AsyncMock(return_value=2)
    monkeypatch.setattr(main_mod.state_store, "delete_matching", delete_matching)

    assert await main_mod.clear_validation_cache() == 2

    delete_matching.assert_awaited_once_with(Category.CONFIG, "publishable-sensor-validation.")


@pytest.mark.asyncio
async def test_setup_services_comprehensive(clean_config):
    """Test setup_services with various enabled/disabled parts."""
    clean_config.metrics_enabled = True
    clean_config.runtime_config_enabled = True
    clean_config.pvoutput.enabled = True
    clean_config.influxdb.enabled = True
    clean_config.log_level = logging.DEBUG
    clean_config.clean = False

    configs = [ThreadConfig.create(name="Test", host="host", port=502)]

    with (
        patch("sigenergy2mqtt.main.service_setup.get_pvoutput_services", return_value=[MagicMock()]),
        patch("sigenergy2mqtt.main.service_setup.get_influxdb_services", return_value=[MagicMock()]),
    ):
        result = setup_services(configs, ProtocolVersion.V2_8)
        # Should have Monitor thread at 0 and Services thread at end
        assert result[0].name == "Monitor"
        assert result[-1].name == "Services"
        assert len(result) == 3


def test_exit_on_signal(clean_config):
    """Test exit_on_signal logic."""
    mock_config = MagicMock()
    configs = [mock_config]
    setup_signals(cast(list, configs))

    with patch("signal.signal") as mock_sig:
        setup_signals(cast(list, configs))
        # Find SIGINT handler
        handler = next(call.args[1] for call in mock_sig.call_args_list if call.args[0] == signal.SIGINT)
        handler(signal.SIGINT, None)
        assert mock_config.offline.called


@pytest.mark.asyncio
async def test_setup_dc_chargers_missing_inverter(clean_config):
    """Test DC charger with no associated inverter warning."""
    mock_modbus_cfg = MagicMock(dc_chargers=[2], host="h", port=502)
    mock_plant = MagicMock()
    mock_config = MagicMock()
    with patch("sigenergy2mqtt.main.device_setup.logger.warning") as mock_warn:
        await _setup_dc_chargers(0, mock_modbus_cfg, mock_plant, AsyncMock(), {1: "inv1"}, mock_config, 0, 1)
        assert mock_warn.called


@pytest.mark.asyncio
async def test_setup_ac_chargers_older_protocol(clean_config):
    """Test AC Chargers not supported warning."""
    mock_modbus_cfg = MagicMock(ac_chargers=[1], host="h", port=502)
    mock_plant = MagicMock()
    mock_config = MagicMock()
    with patch("sigenergy2mqtt.main.device_setup.logger.warning") as mock_warn:
        await _setup_ac_chargers(0, mock_modbus_cfg, mock_plant, AsyncMock(), mock_config, ProtocolVersion.V1_8, 0, 1)
        assert mock_warn.called


@pytest.mark.asyncio
async def test_is_grid_outage_true(clean_config, monkeypatch):
    mock_grid_sensor = MagicMock()
    mock_grid_sensor.get_state = AsyncMock(return_value=1)
    monkeypatch.setattr("sigenergy2mqtt.main.device_setup.GridStatus", MagicMock(return_value=mock_grid_sensor))

    assert await _is_grid_outage(0, AsyncMock()) is True


@pytest.mark.asyncio
async def test_setup_ac_chargers_outage_failure_skips_and_continues(clean_config, monkeypatch):
    mock_modbus_cfg = MagicMock(ac_chargers=[1, 2], host="h", port=502)
    mock_plant = MagicMock()
    mock_config = MagicMock()

    monkeypatch.setattr("sigenergy2mqtt.main.device_setup.make_ac_charger", AsyncMock(side_effect=[RuntimeError("unreachable"), MagicMock()]))
    monkeypatch.setattr("sigenergy2mqtt.main.device_setup._is_grid_outage", AsyncMock(return_value=True))
    mock_schedule = MagicMock()
    monkeypatch.setattr("sigenergy2mqtt.main.device_setup._schedule_restart_on_grid_restore", mock_schedule)

    with patch("sigenergy2mqtt.main.device_setup.logger.warning") as mock_warn:
        next_seq = await _setup_ac_chargers(0, mock_modbus_cfg, mock_plant, AsyncMock(), mock_config, ProtocolVersion.V2_8, 0, 2)

    assert next_seq == 2
    assert mock_config.add_device.call_count == 1
    assert mock_warn.called
    assert mock_schedule.called


@pytest.mark.asyncio
async def test_setup_ac_chargers_non_outage_failure_logs_error(clean_config, monkeypatch):
    mock_modbus_cfg = MagicMock(ac_chargers=[1], host="h", port=502)
    mock_plant = MagicMock()
    mock_config = MagicMock()

    monkeypatch.setattr("sigenergy2mqtt.main.device_setup.make_ac_charger", AsyncMock(side_effect=RuntimeError("boom")))
    monkeypatch.setattr("sigenergy2mqtt.main.device_setup._is_grid_outage", AsyncMock(return_value=False))

    with patch("sigenergy2mqtt.main.device_setup.logger.error") as mock_err:
        next_seq = await _setup_ac_chargers(0, mock_modbus_cfg, mock_plant, AsyncMock(), mock_config, ProtocolVersion.V2_8, 0, 1)

    assert next_seq == 1
    mock_config.add_device.assert_not_called()
    assert mock_err.called


class TestSignals:
    """Tests for signal handlers."""

    def test_configure_for_restart(self, clean_config):
        """Test configure_for_restart signal handler."""
        clean_config.home_assistant.enabled = True
        with patch("signal.signal") as mock_sig:
            mock_config = MagicMock()
            setup_signals([mock_config])
            handler = next(call.args[1] for call in mock_sig.call_args_list if call.args[0] == signal.SIGUSR1)
            handler(signal.SIGUSR1, None)
            assert active_config.home_assistant.enabled is False
            mock_config.offline.assert_called_once()

    def test_reload_on_signal(self, clean_config):
        """SIGHUP requests a restart; the configuration is reloaded by async_main once the threads have stopped."""
        with patch("signal.signal") as mock_sig, patch.object(active_config, "reload") as mock_reload, patch.object(restart_controller, "request") as mock_request:
            setup_signals([MagicMock()])
            handler = next(call.args[1] for call in mock_sig.call_args_list if call.args[0] == signal.SIGHUP)
            handler(signal.SIGHUP, None)
            mock_reload.assert_not_called()
            mock_request.assert_called_once_with("signal SIGHUP")


@pytest.mark.asyncio
async def test_async_main_with_full_device_flow(clean_config, monkeypatch):
    mock_device = MagicMock()
    mock_device.host = "1.2.3.4"
    mock_device.port = 502
    mock_device.timeout = 1
    mock_device.retries = 0
    mock_device.inverters = [1]
    mock_device.dc_chargers = [1]  # Match inverter address to avoid KeyError
    mock_device.ac_chargers = [1]
    mock_device.registers.read_only = True
    mock_device.device_address = 247
    active_config.mqtt.anonymous = True
    active_config.modbus.clear()
    active_config.modbus.extend([mock_device])

    mock_thread_config = MagicMock()
    monkeypatch.setattr("sigenergy2mqtt.main.device_setup.ThreadConfig.create", lambda *a, **kw: mock_thread_config)
    monkeypatch.setattr("sigenergy2mqtt.main.device_setup.ModbusClient", lambda *a, **k: AsyncMock(__aenter__=AsyncMock(return_value=AsyncMock(connected=True))))

    mock_plant = MagicMock(protocol_version=ProtocolVersion.V2_8, has_battery=True, unique_id="p_uid", device_address=247)
    mock_plant.name = "Plant"
    mock_plant.sensors = {f"{active_config.home_assistant.unique_id_prefix}_0_247_40029": MagicMock()}

    mock_inverter = MagicMock(unique_id="i_uid", device_address=1)
    mock_inverter.name = "Inverter"
    monkeypatch.setattr("sigenergy2mqtt.main.device_setup.make_plant_and_inverter", AsyncMock(return_value=(mock_inverter, mock_plant)))
    monkeypatch.setattr("sigenergy2mqtt.main.device_setup.validate_publishable_sensors", AsyncMock())
    monkeypatch.setattr("sigenergy2mqtt.main.device_setup.make_dc_charger", AsyncMock(return_value=MagicMock()))
    monkeypatch.setattr("sigenergy2mqtt.main.device_setup.make_ac_charger", AsyncMock(return_value=MagicMock()))
    monkeypatch.setattr(main_mod, "start", AsyncMock())
    monkeypatch.setattr(signal, "signal", lambda *a: None)

    await async_main()
    assert mock_thread_config.add_device.called


@pytest.mark.asyncio
async def test_async_main_with_no_battery(clean_config, monkeypatch):
    mock_device = MagicMock()
    mock_device.host = "1.2.3.4"
    mock_device.port = 502
    mock_device.timeout = 1
    mock_device.retries = 0
    mock_device.device_address = 247
    mock_device.inverters = [1]
    mock_device.dc_chargers = []
    mock_device.ac_chargers = []
    mock_device.registers.read_only = True
    active_config.mqtt.anonymous = True
    active_config.modbus.clear()
    active_config.modbus.extend([mock_device])

    mock_plant = MagicMock(has_battery=False, protocol_version=ProtocolVersion.V1_8, device_address=247)
    mock_plant.name = "Plant"
    mock_plant.sensors = {f"{active_config.home_assistant.unique_id_prefix}_0_247_40029": MagicMock()}
    mock_si_sensor = MagicMock(publishable=True)
    mock_plant.get_sensor.return_value = mock_si_sensor

    mock_thread_config = MagicMock()
    monkeypatch.setattr("sigenergy2mqtt.main.device_setup.ThreadConfig.create", lambda *a, **kw: mock_thread_config)

    monkeypatch.setattr("sigenergy2mqtt.main.device_setup.ModbusClient", lambda *a, **k: AsyncMock(__aenter__=AsyncMock(return_value=AsyncMock(connected=True))))
    mock_inverter = MagicMock(unique_id="i_uid", device_address=1)
    mock_inverter.name = "Inverter"
    monkeypatch.setattr("sigenergy2mqtt.main.device_setup.make_plant_and_inverter", AsyncMock(return_value=(mock_inverter, mock_plant)))
    monkeypatch.setattr("sigenergy2mqtt.main.device_setup.validate_publishable_sensors", AsyncMock())
    monkeypatch.setattr(main_mod, "start", AsyncMock())
    monkeypatch.setattr(signal, "signal", lambda *a: None)

    await async_main()
    assert mock_si_sensor.publishable is False


@pytest.mark.asyncio
async def test_async_main_restarts_when_requested(clean_config, monkeypatch):
    mock_device = MagicMock()
    mock_device.host = "1.2.3.4"
    mock_device.port = 502
    mock_device.inverters = [1]
    mock_device.dc_chargers = []
    mock_device.ac_chargers = []
    mock_device.registers.read_only = True
    active_config.modbus.clear()
    active_config.modbus.extend([mock_device])

    monkeypatch.setattr(signal, "signal", lambda *a: None)

    calls = {"start": 0}

    async def _start(_):
        calls["start"] += 1
        if calls["start"] == 1:
            restart_controller.request("test")

    start_mock = AsyncMock(side_effect=_start)
    monkeypatch.setattr(main_mod, "start", start_mock)

    clear_mock = MagicMock()
    monkeypatch.setattr("sigenergy2mqtt.main.device_setup.thread_config_registry.clear", clear_mock)

    monkeypatch.setattr("sigenergy2mqtt.main.device_setup.ModbusClient", lambda *a, **h: AsyncMock(__aenter__=AsyncMock(return_value=AsyncMock(connected=True))))
    mock_plant = MagicMock(protocol_version=ProtocolVersion.V1_8, device_address=247, name="Plant")
    mock_plant.sensors = {f"{active_config.home_assistant.unique_id_prefix}_0_247_40029": MagicMock()}
    mock_inverter = MagicMock(unique_id="i_uid", device_address=1, name="Inverter")
    monkeypatch.setattr("sigenergy2mqtt.main.device_setup.make_plant_and_inverter", AsyncMock(return_value=(mock_inverter, mock_plant)))

    active_config.home_assistant.enabled = True
    await async_main()

    assert start_mock.await_count == 2
    assert clear_mock.call_count == 2
    assert active_config.home_assistant.enabled is False


@pytest.mark.asyncio
async def test_async_main_sighup_reload_suppresses_ha_during_restart(clean_config, monkeypatch):
    """Test SIGHUP restart keeps HA suppressed during restart cycle shutdown."""
    mock_device = MagicMock()
    mock_device.host = "1.2.3.4"
    mock_device.port = 502
    mock_device.inverters = [1]
    mock_device.dc_chargers = []
    mock_device.ac_chargers = []
    mock_device.registers.read_only = True
    active_config.modbus.clear()
    active_config.modbus.extend([mock_device])

    handlers = {}

    def mock_signal(sig, h):
        handlers.update({sig: h})

    monkeypatch.setattr(signal, "signal", mock_signal)

    loop = asyncio.get_running_loop()

    def mock_add_handler(sig, h, *args):
        handlers.update({sig: h})
        # We don't call original to avoid actual signal registration in test

    monkeypatch.setattr(loop, "add_signal_handler", mock_add_handler)

    calls = {"count": 0}

    async def _start(_):
        calls["count"] += 1
        if calls["count"] == 1:
            active_config.home_assistant.enabled = False

            async def _reload(*args, **kwargs):
                active_config.home_assistant.enabled = True

            with patch("sigenergy2mqtt.config.config.Config.reload", side_effect=_reload):
                handlers[signal.SIGHUP](signal.SIGHUP, None)
                await asyncio.sleep(0)  # Let the created task run

            assert active_config.home_assistant.enabled is False

    monkeypatch.setattr(main_mod, "start", AsyncMock(side_effect=_start))
    monkeypatch.setattr("sigenergy2mqtt.main.device_setup.ModbusClient", lambda *a, **h: AsyncMock(__aenter__=AsyncMock(return_value=AsyncMock(connected=True))))

    mock_plant = MagicMock(protocol_version=ProtocolVersion.V1_8, device_address=247, name="Plant")
    mock_plant.sensors = {f"{active_config.home_assistant.unique_id_prefix}_0_247_40029": MagicMock()}
    mock_inverter = MagicMock(unique_id="i_uid", device_address=1, name="Inverter")
    monkeypatch.setattr("sigenergy2mqtt.main.device_setup.make_plant_and_inverter", AsyncMock(return_value=(mock_inverter, mock_plant)))
    monkeypatch.setattr(main_mod, "initialize_async", AsyncMock())

    active_config.home_assistant.enabled = True
    await async_main()

    assert calls["count"] == 2
    assert active_config.home_assistant.enabled is False


@pytest.mark.asyncio
async def test_async_main_registers_signal_handlers(clean_config, monkeypatch):
    """Test that async_main registers expected signal handlers."""
    # Ensure at least one Modbus device is configured to pass validation
    mock_device = MagicMock()
    mock_device.host = "1.2.3.4"
    mock_device.port = 502
    mock_device.inverters = [1]
    mock_device.dc_chargers = []
    mock_device.ac_chargers = []
    mock_device.registers.read_only = True
    mock_device.device_address = 247
    active_config.modbus.clear()
    active_config.modbus.extend([mock_device])

    handlers = {}
    monkeypatch.setattr(signal, "signal", lambda sig, h: handlers.update({sig: h}))
    monkeypatch.setattr(main_mod, "start", AsyncMock())
    monkeypatch.setattr("sigenergy2mqtt.main.device_setup.ModbusClient", lambda *a, **h: AsyncMock(__aenter__=AsyncMock(return_value=AsyncMock(connected=True))))

    mock_plant = MagicMock(protocol_version=ProtocolVersion.V1_8, device_address=247, name="Plant")
    mock_plant.sensors = {f"{active_config.home_assistant.unique_id_prefix}_0_247_40029": MagicMock()}
    mock_inverter = MagicMock(unique_id="i_uid", device_address=1)
    mock_inverter.name = "Inverter"
    monkeypatch.setattr("sigenergy2mqtt.main.device_setup.make_plant_and_inverter", AsyncMock(return_value=(mock_inverter, mock_plant)))

    await async_main()
    assert signal.SIGINT in handlers
    assert signal.SIGTERM in handlers
    assert signal.SIGHUP in handlers
    assert signal.SIGUSR1 in handlers


def test_plant_grid_status_finds_the_published_sensor_for_the_plant() -> None:
    from sigenergy2mqtt.main.device_setup import _plant_grid_status

    wanted = MagicMock(publishable=True)
    other_plant = MagicMock(plant_index=1)
    no_sensor = MagicMock(plant_index=0)
    no_sensor.get_sensor.return_value = None
    matching = MagicMock(plant_index=0)
    matching.get_sensor.return_value = wanted

    with patch("sigenergy2mqtt.main.device_setup.DeviceRegistry.all", return_value=[other_plant, no_sensor, matching]):
        assert _plant_grid_status(0) is wanted

    other_plant.get_sensor.assert_not_called()


def test_plant_grid_status_ignores_a_sensor_that_is_not_published() -> None:
    from sigenergy2mqtt.main.device_setup import _plant_grid_status

    device = MagicMock(plant_index=0)
    device.get_sensor.return_value = MagicMock(publishable=False)

    with patch("sigenergy2mqtt.main.device_setup.DeviceRegistry.all", return_value=[device]):
        assert _plant_grid_status(0) is None


@pytest.mark.asyncio
async def test_cloud_setup_links_plant_grid_status_to_gateway_buttons() -> None:
    from sigenergy2mqtt.sensors.cloud.read_write import GatewayGridConnectionControl

    cloud_port = MagicMock()
    cloud_port.station_home = AsyncMock(return_value={})
    cloud_port.station_id = "station-123"
    cloud_port.model = "Test Cloud"
    cloud_port.gateway_info = AsyncMock(return_value={"deviceModel": "Gateway", "snCode": "GW"})
    cloud_port.device_list = AsyncMock(return_value=[{"deviceType": "Inverter", "serialNumber": "SN-1"}])
    cloud_port.device_dynamic_info = AsyncMock(return_value={})
    cloud_port.device_static_info = AsyncMock(return_value={})
    cloud_port.available_operational_modes = AsyncMock(return_value={})
    cloud_port.close = AsyncMock()
    grid_status = MagicMock(publishable=True)

    with (
        patch("sigenergy2mqtt.main.device_setup.cloud_control_registry") as registry,
        patch("sigenergy2mqtt.main.device_setup.ThreadConfig.create") as create_thread,
        patch("sigenergy2mqtt.main.device_setup._plant_grid_status", return_value=grid_status) as find_grid_status,
    ):
        registry.configure = MagicMock()
        registry.active = cloud_port
        _registered_inverter(0, sn="SN-1")
        await _setup_cloud_control()

    find_grid_status.assert_called_once_with(0)
    cloud_control = create_thread.return_value.add_device.call_args.args[0]
    control = cloud_control.get_sensor(GatewayGridConnectionControl, search_children=True)
    assert control is not None
    assert control._plant_grid_status is grid_status


@pytest.mark.asyncio
async def test_validate_publishable_sensors_illegal_address_exception_disables_but_is_not_cached(clean_config, monkeypatch):
    """A 0x02 raised as an exception (not returned as a response) is not retried or persisted."""
    from pymodbus.exceptions import ModbusException

    import sigenergy2mqtt.main.validation as main_mod

    sensor = make_validation_sensor("raised_0x02", 30091)
    device = make_validation_device(sensor, "sigen_validation_raised_device")
    reads = _ScriptedReads({30091: [ModbusException("0x02 ILLEGAL DATA ADDRESS")]})
    save = AsyncMock()
    monkeypatch.setattr(main_mod.state_store, "load", AsyncMock(return_value=None))
    monkeypatch.setattr(main_mod.state_store, "save", save)
    monkeypatch.setattr(main_mod, "read_registers", reads)
    monkeypatch.setattr(main_mod, "_current_modbus_config_hash", lambda: "modbus-a")

    await main_mod.validate_publishable_sensors(AsyncMock(), device, {1: "fw"})

    assert sensor.publishable is False
    assert sensor.illegal_data_address is True
    assert reads.calls == [30091]
    save.assert_not_awaited()


class DeviceFailureResponse:
    exception_code = 0x04

    def isError(self):
        return True


@pytest.mark.asyncio
async def test_validate_publishable_sensors_cached_illegal_sensor_error_response_keeps_verdict_without_resaving(clean_config, monkeypatch):
    """A non-0x02 error response is not evidence the register is supported, so the cached verdict stands."""
    import sigenergy2mqtt.main.validation as main_mod

    sensor = make_validation_sensor("error_response", 30101)
    device = make_validation_device(sensor, "sigen_validation_error_response_device")
    firmware_versions = {1: "fw"}
    save = AsyncMock()
    monkeypatch.setattr(main_mod, "_current_modbus_config_hash", lambda: "modbus-a")
    monkeypatch.setattr(main_mod.state_store, "load", AsyncMock(return_value=validation_payload(firmware_versions, "modbus-a", [sensor.unique_id])))
    monkeypatch.setattr(main_mod.state_store, "save", save)
    monkeypatch.setattr(main_mod, "read_registers", _ScriptedReads({30101: [DeviceFailureResponse()]}))

    await main_mod.validate_publishable_sensors(AsyncMock(), device, firmware_versions)

    assert sensor.publishable is False
    assert sensor.illegal_data_address is True
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_validate_publishable_sensors_error_response_during_retry_leaves_sensor_publishable_and_uncached(clean_config, monkeypatch):
    import sigenergy2mqtt.main.validation as main_mod

    sensor = make_validation_sensor("retry_error_response", 30111)
    device = make_validation_device(sensor, "sigen_validation_retry_error_response_device")
    reads = _ScriptedReads({30111: [IllegalAddressResponse(), DeviceFailureResponse()]})
    save = AsyncMock()
    monkeypatch.setattr(main_mod.state_store, "load", AsyncMock(return_value=None))
    monkeypatch.setattr(main_mod.state_store, "save", save)
    monkeypatch.setattr(main_mod, "read_registers", reads)
    monkeypatch.setattr(main_mod, "_current_modbus_config_hash", lambda: "modbus-a")

    await main_mod.validate_publishable_sensors(AsyncMock(), device, {1: "fw"})

    assert sensor.publishable is True
    assert sensor.illegal_data_address is False
    assert reads.calls == [30111, 30111]
    save.assert_not_awaited()
