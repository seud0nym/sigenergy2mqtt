"""Statistics report controls on the Sigenergy Cloud device."""

from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sigenergy2mqtt.cloud.exceptions import CloudControlRejectedError
from sigenergy2mqtt.cloud.models import StatisticsReport
from sigenergy2mqtt.cloud.reports import ReportDevice, ReportPeriod, ReportType
from sigenergy2mqtt.config import active_config
from sigenergy2mqtt.config.models.cloud import CloudConfig
from sigenergy2mqtt.sensors.base import CloudWriteOnlySensor, DiscoveryKeys
from sigenergy2mqtt.sensors.base.cloud import cloud_outage_tracker
from sigenergy2mqtt.sensors.cloud.read_write import (
    SendStatisticsReport,
    StatisticsReportPeriod,
    StatisticsReportType,
)
from tests.unit.sensors.test_cloud_sensors import FakeCloudControlPort

STATION = FakeCloudControlPort.station_id


def _controls() -> tuple[StatisticsReportPeriod, StatisticsReportType, SendStatisticsReport]:
    period = StatisticsReportPeriod(0, STATION)
    report_type = StatisticsReportType(0, STATION)
    button = SendStatisticsReport(0, STATION, period, report_type)
    for sensor in (period, report_type, button):
        sensor.configure_mqtt_topics("cloud-device")
        sensor._publish_message = MagicMock(return_value=True)  # type: ignore[method-assign]
    return period, report_type, button


@pytest.fixture(autouse=True)
def cloud_credentials():
    previous = active_config.cloud
    active_config.cloud = CloudConfig(username="delegate@example.com", password="secret", region="aus", accept_unofficial_api_risk=True, report_email="reports@example.com")  # pyright: ignore[reportCallIssue]
    yield
    active_config.cloud = previous


class _Today(date):
    @classmethod
    def today(cls) -> "_Today":
        return cls(2026, 12, 8)


async def _press(button: SendStatisticsReport, port: FakeCloudControlPort, payload: str = "send") -> bool:
    with patch("sigenergy2mqtt.sensors.cloud.read_write.date", _Today):
        return await button.set_value(port, MagicMock(), payload, button.command_topic, MagicMock())


def _sent(port: FakeCloudControlPort) -> StatisticsReport:
    port.send_statistics_report.assert_awaited_once()
    return port.send_statistics_report.await_args.args[0]


def test_send_report_is_a_single_cloud_button() -> None:
    _, _, button = _controls()

    assert isinstance(button, CloudWriteOnlySensor)
    buttons = {key: value for key, value in button.get_discovery_components().items() if value.get(DiscoveryKeys.PLATFORM) == "button"}
    assert list(buttons) == [f"{button.unique_id}_on"]
    assert buttons[f"{button.unique_id}_on"]["name"] == "Send Report"
    assert buttons[f"{button.unique_id}_on"]["payload_press"] == "send"
    assert buttons[f"{button.unique_id}_on"][DiscoveryKeys.ENABLED_BY_DEFAULT] is True


def test_report_selects_default_to_yesterdays_energy_report(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(active_config.home_assistant, "enabled_by_default", False)
    period, report_type, _ = _controls()

    assert period[DiscoveryKeys.OPTIONS] == ["Today", "Yesterday", "This Week", "Last Week", "This Month", "Last Month", "This Year", "Last Year"]
    assert report_type[DiscoveryKeys.OPTIONS] == ["Energy", "Power"]
    assert (period.selected, report_type.selected) == (ReportPeriod.YESTERDAY, ReportType.ENERGY)
    assert period[DiscoveryKeys.ENABLED_BY_DEFAULT] is True
    assert report_type[DiscoveryKeys.ENABLED_BY_DEFAULT] is True


def test_report_controls_are_published_only_when_report_email_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(active_config.home_assistant, "enabled_by_default", False)
    assert all(sensor.publishable for sensor in _controls())

    active_config.cloud.report_email = ""
    controls = _controls()
    assert not any(sensor.publishable for sensor in controls)
    assert all(sensor[DiscoveryKeys.ENABLED_BY_DEFAULT] is False for sensor in controls[:2])


async def test_press_without_report_email_sends_nothing() -> None:
    _, _, button = _controls()
    active_config.cloud.report_email = ""
    port = FakeCloudControlPort()

    assert await _press(button, port) is False
    port.send_statistics_report.assert_not_awaited()


async def test_pressing_the_button_requests_yesterdays_energy_report_by_default() -> None:
    _, _, button = _controls()
    port = FakeCloudControlPort()

    assert await _press(button, port) is True

    report = _sent(port)
    assert report.email == "reports@example.com"
    assert (report.start_date, report.end_date) == (date(2026, 12, 7), date(2026, 12, 7))
    assert (report.date_flag, report.query_type) == (1, 2)


async def test_report_includes_the_plants_optional_device_columns() -> None:
    period = StatisticsReportPeriod(0, STATION)
    report_type = StatisticsReportType(0, STATION)
    button = SendStatisticsReport(0, STATION, period, report_type, {ReportDevice.EVDC})
    button.configure_mqtt_topics("cloud-device")
    button._publish_message = MagicMock(return_value=True)  # type: ignore[method-assign]
    port = FakeCloudControlPort()

    assert await _press(button, port) is True

    report = _sent(port)
    assert ("evdcDischarge", "evdcCharge") == report.keys[4:6]
    assert "evacCharge" not in report.keys
    assert "tpInverterEnergy" not in report.keys


async def test_selected_period_and_type_are_used_and_published_immediately() -> None:
    period, report_type, button = _controls()
    port = FakeCloudControlPort()
    mqtt_client = MagicMock()

    assert await period.set_value(port, mqtt_client, "Last Month", period.command_topic, AsyncMock()) is True
    assert await report_type.set_value(port, mqtt_client, "Power", report_type.command_topic, AsyncMock()) is True
    period._publish_message.assert_any_call(mqtt_client, period[DiscoveryKeys.STATE_TOPIC], "Last Month", period._qos, period._retain)
    report_type._publish_message.assert_any_call(mqtt_client, report_type[DiscoveryKeys.STATE_TOPIC], "Power", report_type._qos, report_type._retain)

    assert await _press(button, port) is True

    report = _sent(port)
    assert (report.start_date, report.end_date) == (date(2026, 11, 1), date(2026, 11, 30))
    assert (report.date_flag, report.query_type) == (3, 1)
    assert report.keys[0] == "solarPower"


@pytest.mark.parametrize(
    ("option", "start", "end", "date_flag"),
    [
        ("Today", date(2026, 12, 8), date(2026, 12, 8), 0),
        ("This Week", date(2026, 12, 7), date(2026, 12, 8), 2),
        ("This Month", date(2026, 12, 1), date(2026, 12, 8), 3),
        ("This Year", date(2026, 1, 1), date(2026, 12, 8), 4),
        ("Last Year", date(2025, 1, 1), date(2025, 12, 31), 4),
    ],
)
async def test_each_period_option_sends_its_dates(option: str, start: date, end: date, date_flag: int) -> None:
    period, _, button = _controls()
    port = FakeCloudControlPort()

    assert await period.set_value(port, MagicMock(), option, period.command_topic, AsyncMock()) is True
    assert await _press(button, port) is True

    report = _sent(port)
    assert (report.start_date, report.end_date, report.date_flag) == (start, end, date_flag)


async def test_other_payloads_are_ignored() -> None:
    _, _, button = _controls()
    port = FakeCloudControlPort()

    assert await _press(button, port, "none") is False
    assert await _press(button, port, "go") is False
    port.send_statistics_report.assert_not_awaited()


async def test_unaccepted_or_rejected_requests_fail_the_press() -> None:
    _, _, button = _controls()
    port = FakeCloudControlPort()
    port.send_statistics_report.return_value = False
    assert await _press(button, port) is False

    port.send_statistics_report.side_effect = CloudControlRejectedError("refused")
    assert await _press(button, port) is False


async def test_polling_a_report_select_does_not_contact_or_vouch_for_the_cloud() -> None:
    period, _, _ = _controls()
    port = MagicMock()
    with patch("sigenergy2mqtt.sensors.base.cloud.cloud_outage_tracker", wraps=cloud_outage_tracker) as tracker:
        assert await period._update_internal_state(modbus_client=port) is True
    tracker.assert_not_called()
    assert port.mock_calls == []
    assert period.latest_raw_state == ReportPeriod.YESTERDAY
