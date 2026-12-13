"""Optional report columns chosen from the cloud device list."""

from sigenergy2mqtt.cloud.reports import ReportDevice
from sigenergy2mqtt.devices.cloud.control import _report_devices
from sigenergy2mqtt.devices.cloud.discovery import CloudDiscovery


def _discovery(*device_types: str) -> CloudDiscovery:
    return CloudDiscovery(device_list=[{"deviceType": device_type, "serialNumber": f"SN{i}"} for i, device_type in enumerate(device_types)])


def test_chargers_add_their_columns() -> None:
    assert _report_devices(_discovery("Inverter", "DcCharger", "AcCharger")) == {ReportDevice.EVDC, ReportDevice.EVAC, ReportDevice.THIRD_PARTY_INVERTER}


def test_plant_without_chargers_has_only_the_third_party_inverter_column() -> None:
    assert _report_devices(_discovery("Aio", "Battery", "Gateway")) == {ReportDevice.THIRD_PARTY_INVERTER}


def test_each_charger_type_is_independent() -> None:
    assert ReportDevice.EVAC not in _report_devices(_discovery("DcCharger"))
    assert ReportDevice.EVDC not in _report_devices(_discovery("AcCharger"))
