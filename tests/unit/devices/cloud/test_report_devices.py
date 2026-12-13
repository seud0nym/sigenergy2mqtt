"""Optional report columns chosen from the station summary and device list."""

from typing import Any
from unittest.mock import AsyncMock

import pytest

from sigenergy2mqtt.cloud.exceptions import CloudControlUnavailableError
from sigenergy2mqtt.cloud.reports import ReportDevice
from sigenergy2mqtt.devices.cloud.control import _report_devices
from sigenergy2mqtt.devices.cloud.discovery import CloudDiscovery, discover_cloud
from tests.unit.sensors.test_cloud_sensors import FakeCloudControlPort

# The station home fields the app reads, for a plant with a third-party inverter and no chargers
HOME_THIRD_PARTY = {"hasThirdInverter": True, "hasAcCharger": False, "hasEv": False, "acSnList": [], "dcSnList": [], "currencyCode": "A$"}
# A plant with DC and AC chargers and no third-party inverter
HOME_CHARGERS = {"hasThirdInverter": False, "hasAcCharger": True, "hasEv": True, "acSnList": ["AC-1"], "dcSnList": ["DC-1"], "currencyCode": "A$"}


def _discovery(*device_types: str, home: dict[str, Any] | None = None) -> CloudDiscovery:
    return CloudDiscovery(device_list=[{"deviceType": device_type, "serialNumber": f"SN{i}"} for i, device_type in enumerate(device_types)], station_home=home)


def test_third_party_inverter_plant_gets_only_its_column() -> None:
    assert _report_devices(_discovery("Aio", "Battery", home=HOME_THIRD_PARTY)) == {ReportDevice.THIRD_PARTY_INVERTER}


def test_charger_plant_gets_charger_columns_and_no_third_party_column() -> None:
    assert _report_devices(_discovery("Aio", home=HOME_CHARGERS)) == {ReportDevice.EVDC, ReportDevice.EVAC}


def test_has_ac_charger_flag_alone_adds_evac() -> None:
    home = HOME_THIRD_PARTY | {"hasAcCharger": True, "hasThirdInverter": False}
    assert _report_devices(_discovery(home=home)) == {ReportDevice.EVAC}


def test_device_list_chargers_count_when_the_summary_omits_them() -> None:
    home = {"hasThirdInverter": False}
    assert _report_devices(_discovery("DcCharger", "AcCharger", home=home)) == {ReportDevice.EVDC, ReportDevice.EVAC}


def test_without_a_summary_the_third_party_column_is_kept() -> None:
    assert _report_devices(_discovery("DcCharger")) == {ReportDevice.EVDC, ReportDevice.THIRD_PARTY_INVERTER}


def test_currency_comes_from_the_summary() -> None:
    assert _discovery(home=HOME_THIRD_PARTY).currency == "A$"
    assert _discovery(home={"currencyCode": ""}).currency is None
    assert _discovery().currency is None


def _port(home: Any) -> FakeCloudControlPort:
    port = FakeCloudControlPort()
    port.gateway_info = AsyncMock(return_value={})
    port.device_list = AsyncMock(return_value=[{"deviceType": "Aio", "serialNumber": "AIO-1"}])
    port.station_home = home
    return port


@pytest.mark.asyncio
async def test_discovery_reads_the_station_summary() -> None:
    discovery = await discover_cloud(_port(AsyncMock(return_value=HOME_CHARGERS)))  # type: ignore[arg-type]

    assert discovery is not None
    assert discovery.station_home == HOME_CHARGERS


@pytest.mark.asyncio
async def test_discovery_continues_without_the_station_summary() -> None:
    discovery = await discover_cloud(_port(AsyncMock(side_effect=CloudControlUnavailableError("offline"))))  # type: ignore[arg-type]

    assert discovery is not None
    assert discovery.station_home is None
    assert discovery.device_list == [{"deviceType": "Aio", "serialNumber": "AIO-1"}]
