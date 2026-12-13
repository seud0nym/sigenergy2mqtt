"""Contract tests for CloudControlPort implementations."""

import asyncio
import time
from datetime import date, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import ClientPayloadError, ServerDisconnectedError

from sigenergy2mqtt.cloud.exceptions import (
    CloudControlAuthError,
    CloudControlRateLimitedError,
    CloudControlRejectedError,
    CloudControlUnavailableError,
    CloudControlUnsupportedError,
)
from sigenergy2mqtt.cloud.models import (
    ControlFeature,
    InstantControlMode,
    InstantOverrideCommand,
    StatisticsReport,
)
from sigenergy2mqtt.cloud.mysigen_adapter import MySigenCloudAdapter
from sigenergy2mqtt.cloud.port import CloudControlPort
from sigenergy2mqtt.cloud.registry import CloudControlRegistry
from sigenergy2mqtt.cloud.vendor.solidfox.sigenergy_cloud import (
    InstantManualMode,
    SigenergyCloudClient,
)
from sigenergy2mqtt.cloud.vendor.solidfox.sigenergy_cloud.errors import (
    SigenergyCloudAPIError,
    SigenergyCloudAuthError,
    SigenergyCloudError,
    SigenergyCloudRateLimitError,
)
from sigenergy2mqtt.config.models.cloud import CloudConfig


@pytest.fixture
def mysigen_adapter() -> MySigenCloudAdapter:
    adapter = MySigenCloudAdapter("delegated@example.com", "secret", "eu")
    adapter._client = SimpleNamespace(  # type: ignore[reportPrivateUsage]
        base_url="https://api.sigenergy.cloud/",
        region="testing",
        station_id="123",
        connect=AsyncMock(),
        close=AsyncMock(),
        set_instant_manual_control=AsyncMock(),
        disable_instant_manual_control=AsyncMock(),
        instant_manual_control=AsyncMock(
            return_value=SimpleNamespace(
                enabled=True,
                mode=InstantManualMode.DISCHARGING,
                end_time=1_800_000_000,
            )
        ),
        device_topology=AsyncMock(
            return_value={
                "stationId": 123,
                "nodeList": [
                    {
                        "stationId": 123,
                        "snCode": "AIO",
                        "deviceType": 2,
                        "deviceStatus": 1,
                        "communicateStatus": 2,
                        "nodeList": [
                            {
                                "stationId": 123,
                                "snCode": "INV",
                                "deviceType": 3,
                                "deviceStatus": 1,
                                "communicateStatus": 2,
                                "deviceCode": "PN1",
                                "modelVersionStr": "FW1",
                                "ratedActivePower": 8.0,
                                "nodeList": [],
                            },
                            {
                                "stationId": 123,
                                "snCode": "BAT",
                                "deviceType": 4,
                                "deviceStatus": 4,
                                "communicateStatus": 1,
                                "modelVersionStr": "FW2",
                                "nodeList": [],
                            },
                        ],
                    }
                ],
            }
        ),
        gateway_info=AsyncMock(return_value={"snCode": "GATEWAY"}),
        station_home=AsyncMock(return_value={"stationId": 123, "hasThirdInverter": True}),
        gateway_status=AsyncMock(return_value={"onOffGridStatus": 0}),
        set_gateway_off_grid=AsyncMock(return_value={"code": 0, "data": 0}),
        send_statistics_report=AsyncMock(return_value=True),
        device_dynamic_info=AsyncMock(return_value={"realTimeInfo": []}),
        device_static_info=AsyncMock(return_value={"paramInfoVOList": []}),
        iter_topology_nodes=SigenergyCloudClient.iter_topology_nodes,
        topology_node_is_offline=SigenergyCloudClient.topology_node_is_offline,
        available_operational_modes=AsyncMock(return_value={"defaultWorkingModes": [], "energyProfileItems": []}),
        get_operational_mode=AsyncMock(return_value=(2, -1)),
        set_operational_mode=AsyncMock(return_value={"ok": True}),
        grid_export_limit=AsyncMock(return_value={"enable": True}),
        set_grid_export_limit=AsyncMock(return_value={"ok": True}),
        grid_import_limit=AsyncMock(return_value={"enable": True}),
        set_grid_import_limit=AsyncMock(return_value={"ok": True}),
        grid_connection_limit=AsyncMock(return_value={"enable": True}),
        set_grid_connection_limit=AsyncMock(return_value={"ok": True}),
        battery_power_limit=AsyncMock(return_value={"batteryMaxChargingPower": "5"}),
        set_battery_power_limit=AsyncMock(return_value={"ok": True}),
        solar_power_limit=AsyncMock(return_value={"powerLimit": "6"}),
        set_solar_power_limit=AsyncMock(return_value={"ok": True}),
        battery_export_limitation=AsyncMock(
            return_value={
                "currentEnable": False,
                "ownerSetEnable": None,
                "installerSetEnable": None,
                "nearModify": None,
            }
        ),
        set_battery_export_limitation=AsyncMock(return_value={"ok": True}),
    )
    return adapter


@pytest.mark.asyncio
async def test_connect_normalizes_aiohttp_transport_errors(
    mysigen_adapter: MySigenCloudAdapter,
) -> None:
    mysigen_adapter._client.connect.side_effect = ServerDisconnectedError()  # type: ignore[reportPrivateUsage]

    with pytest.raises(CloudControlUnavailableError):
        await mysigen_adapter.connect()


@pytest.mark.asyncio
async def test_connect_records_login_timing(
    mysigen_adapter: MySigenCloudAdapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 10.0
    pauses: list[float] = []

    async def fake_sleep(delay: float) -> None:
        nonlocal now
        pauses.append(delay)
        now += delay

    async def slow_connect() -> None:
        nonlocal now
        now += 0.25

    mysigen_adapter._rate_limit_until = 40.0  # type: ignore[reportPrivateUsage]
    mysigen_adapter._client.connect.side_effect = slow_connect  # type: ignore[reportPrivateUsage]
    monkeypatch.setattr(
        "sigenergy2mqtt.cloud.mysigen_adapter.time",
        SimpleNamespace(monotonic=lambda: now),
    )
    monkeypatch.setattr("sigenergy2mqtt.cloud.mysigen_adapter.asyncio.sleep", fake_sleep)
    with (
        patch("sigenergy2mqtt.cloud.mysigen_adapter.Metrics.cloud_connection", new_callable=AsyncMock) as connection_metric,
        patch("sigenergy2mqtt.cloud.mysigen_adapter.Metrics.cloud_connection_attempt", new_callable=AsyncMock) as timing_metric,
    ):
        await mysigen_adapter.connect()

    connection_metric.assert_awaited_once_with(connected=True)
    timing_metric.assert_awaited_once_with(0.25)
    assert pauses == [30.0]


@pytest.mark.asyncio
async def test_operation_normalizes_aiohttp_transport_errors(
    mysigen_adapter: MySigenCloudAdapter,
) -> None:
    mysigen_adapter._connected = True  # type: ignore[reportPrivateUsage]
    mysigen_adapter._client.get_operational_mode.side_effect = ClientPayloadError(  # type: ignore[reportPrivateUsage]
        "truncated response"
    )

    with patch("sigenergy2mqtt.cloud.mysigen_adapter.Metrics.cloud_availability", new_callable=AsyncMock) as availability_metric, pytest.raises(CloudControlUnavailableError, match="truncated response"):
        await mysigen_adapter.get_operational_mode()

    assert mysigen_adapter._connected is True  # type: ignore[reportPrivateUsage]
    availability_metric.assert_awaited_once_with(False)

    mysigen_adapter._client.get_operational_mode.side_effect = None  # type: ignore[reportPrivateUsage]
    mysigen_adapter._client.get_operational_mode.return_value = (2, -1)  # type: ignore[reportPrivateUsage]
    assert await mysigen_adapter.get_operational_mode() == (2, -1)
    mysigen_adapter._client.connect.assert_not_awaited()  # type: ignore[reportPrivateUsage]


@pytest.mark.asyncio
async def test_unexpected_operation_error_is_counted(
    mysigen_adapter: MySigenCloudAdapter,
) -> None:
    mysigen_adapter._connected = True  # type: ignore[reportPrivateUsage]
    mysigen_adapter._client.get_operational_mode.side_effect = KeyError("missing field")  # type: ignore[reportPrivateUsage]

    with (
        patch("sigenergy2mqtt.cloud.mysigen_adapter.Metrics.cloud_query", new_callable=AsyncMock) as query_metric,
        patch("sigenergy2mqtt.cloud.mysigen_adapter.Metrics.cloud_query_error", new_callable=AsyncMock) as error_metric,
        pytest.raises(KeyError, match="missing field"),
    ):
        await mysigen_adapter.get_operational_mode()

    query_metric.assert_awaited_once()
    error_metric.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_operation_logs_underlying_method_name(
    mysigen_adapter: MySigenCloudAdapter,
) -> None:
    mysigen_adapter._connected = True  # type: ignore[reportPrivateUsage]

    with patch("sigenergy2mqtt.cloud.mysigen_adapter.logger.debug") as debug_log:
        await mysigen_adapter.device_dynamic_info(3, "INV")

    logged_messages = [str(call.args[0]) for call in debug_log.call_args_list]
    assert any("device_dynamic_info" in message for message in logged_messages)
    assert not any("<lambda>" in message for message in logged_messages)


async def test_device_list_uses_official_api_shape(
    mysigen_adapter: MySigenCloudAdapter,
) -> None:
    assert await mysigen_adapter.device_list() == [
        {
            "systemId": "123",
            "serialNumber": "AIO",
            "deviceType": "Aio",
            "status": "Normal",
            "pn": "",
            "firmwareVersion": "",
            "attrMap": {},
        },
        {
            "systemId": "123",
            "serialNumber": "INV",
            "deviceType": "Inverter",
            "status": "Normal",
            "pn": "PN1",
            "firmwareVersion": "FW1",
            "attrMap": {"ratedActivePower": 8.0},
        },
        {
            "systemId": "123",
            "serialNumber": "BAT",
            "deviceType": "Battery",
            "status": "Offline",
            "pn": "",
            "firmwareVersion": "FW2",
            "attrMap": {},
        },
    ]


def test_mysigen_adapter_satisfies_port_and_reports_capabilities(
    mysigen_adapter: MySigenCloudAdapter,
) -> None:
    assert isinstance(mysigen_adapter, CloudControlPort)
    assert mysigen_adapter.model == "mySigen Cloud (unofficial)"
    assert mysigen_adapter.capabilities.features == frozenset()
    assert mysigen_adapter.capabilities.min_duration == timedelta(minutes=1)
    assert mysigen_adapter.capabilities.max_duration == timedelta(minutes=1440)
    assert not mysigen_adapter.capabilities.supports(ControlFeature.SCHEDULING)


@pytest.mark.asyncio
async def test_station_home_delegates_to_cloud_client(
    mysigen_adapter: MySigenCloudAdapter,
) -> None:
    assert await mysigen_adapter.station_home() == {"stationId": 123, "hasThirdInverter": True}
    mysigen_adapter._client.station_home.assert_awaited_once_with()  # type: ignore[reportPrivateUsage]


@pytest.mark.asyncio
@pytest.mark.parametrize("home", [None, {}, []])
async def test_malformed_station_home_is_reported_as_unavailable(
    mysigen_adapter: MySigenCloudAdapter,
    home: Any,
) -> None:
    mysigen_adapter._client.station_home.return_value = home  # type: ignore[reportPrivateUsage]

    with patch("sigenergy2mqtt.cloud.mysigen_adapter.Metrics.cloud_query_error", new_callable=AsyncMock) as query_error, pytest.raises(CloudControlUnavailableError, match="malformed station summary"):
        await mysigen_adapter.station_home()
    query_error.assert_awaited_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [KeyError("stationId"), TypeError("'NoneType' object is not subscriptable")])
async def test_station_home_reconnect_errors_are_reported_as_unavailable(
    mysigen_adapter: MySigenCloudAdapter,
    error: Exception,
) -> None:
    # A reconnect during the read re-runs refresh_station(), which indexes the summary.
    mysigen_adapter._client.station_home.side_effect = error  # type: ignore[reportPrivateUsage]

    with pytest.raises(CloudControlUnavailableError, match="malformed station summary"):
        await mysigen_adapter.station_home()


@pytest.mark.asyncio
async def test_station_home_after_a_login_to_another_station_is_reported_as_unavailable(
    mysigen_adapter: MySigenCloudAdapter,
) -> None:
    client = mysigen_adapter._client  # type: ignore[reportPrivateUsage]

    async def relogin_to_another_station() -> dict[str, Any]:
        client.station_id = "456"
        return {"stationId": 456, "hasThirdInverter": False}

    client.station_home.side_effect = relogin_to_another_station

    with pytest.raises(CloudControlUnavailableError, match="not the connected station '123'"):
        await mysigen_adapter.station_home()


@pytest.mark.asyncio
@pytest.mark.parametrize("station_id", [None, 456, "456"])
async def test_station_home_for_another_station_is_reported_as_unavailable(
    mysigen_adapter: MySigenCloudAdapter,
    station_id: Any,
) -> None:
    mysigen_adapter._client.station_home.return_value = {"stationId": station_id, "hasThirdInverter": False}  # type: ignore[reportPrivateUsage]

    with patch("sigenergy2mqtt.cloud.mysigen_adapter.Metrics.cloud_query_error", new_callable=AsyncMock) as query_error, pytest.raises(CloudControlUnavailableError, match="not the connected station"):
        await mysigen_adapter.station_home()
    query_error.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_gateway_info_delegates_to_cloud_client(
    mysigen_adapter: MySigenCloudAdapter,
) -> None:
    assert await mysigen_adapter.gateway_info() == {"snCode": "GATEWAY"}
    mysigen_adapter._client.gateway_info.assert_awaited_once_with()  # type: ignore[reportPrivateUsage]


@pytest.mark.asyncio
async def test_device_info_delegates_device_identity_to_cloud_client(
    mysigen_adapter: MySigenCloudAdapter,
) -> None:
    assert await mysigen_adapter.device_dynamic_info(3, "INV") == {"realTimeInfo": []}
    assert await mysigen_adapter.device_static_info(4, "BAT") == {"paramInfoVOList": []}
    mysigen_adapter._client.device_dynamic_info.assert_awaited_once_with(3, "INV")  # type: ignore[reportPrivateUsage]
    mysigen_adapter._client.device_static_info.assert_awaited_once_with(4, "BAT")  # type: ignore[reportPrivateUsage]


@pytest.mark.asyncio
async def test_port_lifecycle_is_idempotent(
    mysigen_adapter: MySigenCloudAdapter,
) -> None:
    await mysigen_adapter.connect()
    await mysigen_adapter.connect()
    mysigen_adapter._client.connect.assert_awaited_once()  # type: ignore[reportPrivateUsage]

    await mysigen_adapter.close()
    mysigen_adapter._client.close.assert_awaited_once()  # type: ignore[reportPrivateUsage]


@pytest.mark.asyncio
async def test_port_translates_command_and_authoritative_status(
    mysigen_adapter: MySigenCloudAdapter,
) -> None:
    await mysigen_adapter.set_instant_override(
        InstantOverrideCommand(
            InstantControlMode.CHARGE,
            timedelta(minutes=75),
        )
    )
    mysigen_adapter._client.set_instant_manual_control.assert_awaited_once_with(  # type: ignore[reportPrivateUsage]
        InstantManualMode.CHARGING,
        duration_minutes=75,
    )

    status = await mysigen_adapter.instant_control_status()
    assert status.enabled is True
    assert status.mode is InstantControlMode.DISCHARGE
    assert status.ends_at == 1_800_000_000.0
    assert await mysigen_adapter.available_operational_modes() == {
        "defaultWorkingModes": [],
        "energyProfileItems": [],
    }
    assert await mysigen_adapter.get_operational_mode() == (2, -1)
    assert await mysigen_adapter.set_operational_mode(9, 7) == {"ok": True}
    mysigen_adapter._client.set_operational_mode.assert_awaited_once_with(9, 7)  # type: ignore[reportPrivateUsage]


@pytest.mark.asyncio
async def test_port_clears_override(mysigen_adapter: MySigenCloudAdapter) -> None:
    await mysigen_adapter.clear_instant_override()
    mysigen_adapter._client.disable_instant_manual_control.assert_awaited_once()  # type: ignore[reportPrivateUsage]


@pytest.mark.asyncio
async def test_port_delegates_all_limit_operations(
    mysigen_adapter: MySigenCloudAdapter,
) -> None:
    assert await mysigen_adapter.grid_export_limit() == {"enable": True}
    assert await mysigen_adapter.set_grid_export_limit(4.5, enabled=False) == {"ok": True}
    assert await mysigen_adapter.grid_import_limit() == {"enable": True}
    assert await mysigen_adapter.set_grid_import_limit(6.5) == {"ok": True}
    assert await mysigen_adapter.grid_connection_limit() == {"enable": True}
    assert await mysigen_adapter.set_grid_connection_limit(32.0) == {"ok": True}
    assert await mysigen_adapter.battery_power_limit() == {"batteryMaxChargingPower": "5"}
    assert await mysigen_adapter.set_battery_power_limit(max_charge_kw=3.0, max_discharge_kw=None) == {"ok": True}
    assert await mysigen_adapter.solar_power_limit() == {"powerLimit": "6"}
    assert await mysigen_adapter.set_solar_power_limit(None) == {"ok": True}
    assert await mysigen_adapter.battery_export_limitation() == {
        "currentEnable": False,
        "ownerSetEnable": None,
        "installerSetEnable": None,
        "nearModify": None,
    }
    assert await mysigen_adapter.set_battery_export_limitation(False) == {"ok": True}

    mysigen_adapter._client.set_grid_export_limit.assert_awaited_once_with(  # type: ignore[reportPrivateUsage]
        4.5, enabled=False
    )
    mysigen_adapter._client.set_grid_import_limit.assert_awaited_once_with(  # type: ignore[reportPrivateUsage]
        6.5, enabled=True
    )
    mysigen_adapter._client.set_grid_connection_limit.assert_awaited_once_with(  # type: ignore[reportPrivateUsage]
        32.0, enabled=True
    )
    mysigen_adapter._client.set_battery_power_limit.assert_awaited_once_with(  # type: ignore[reportPrivateUsage]
        max_charge_kw=3.0, max_discharge_kw=None
    )
    mysigen_adapter._client.set_battery_export_limitation.assert_awaited_once_with(  # type: ignore[reportPrivateUsage]
        False
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command",
    [
        InstantOverrideCommand(
            InstantControlMode.CHARGE,
            timedelta(minutes=30),
            power_kw=5,
        ),
        InstantOverrideCommand(
            InstantControlMode.CHARGE,
            timedelta(minutes=30),
            starts_at=1_800_000_000,
        ),
        InstantOverrideCommand(
            InstantControlMode.CHARGE,
            timedelta(minutes=30),
            charge_priority="pv",
        ),
    ],
)
async def test_port_rejects_unsupported_features(
    mysigen_adapter: MySigenCloudAdapter,
    command: InstantOverrideCommand,
) -> None:
    with pytest.raises(CloudControlUnsupportedError):
        await mysigen_adapter.set_instant_override(command)


@pytest.mark.asyncio
@pytest.mark.parametrize("minutes", [0, 1441])
async def test_port_rejects_duration_outside_capabilities(
    mysigen_adapter: MySigenCloudAdapter,
    minutes: int,
) -> None:
    with pytest.raises(CloudControlRejectedError):
        await mysigen_adapter.set_instant_override(
            InstantOverrideCommand(
                InstantControlMode.HOLD,
                timedelta(minutes=minutes),
            )
        )


def test_registry_requires_explicit_unofficial_api_opt_in() -> None:
    registry = CloudControlRegistry()
    config = CloudConfig(username="user", password="password", region="eu")  # pyright: ignore[reportCallIssue]

    registry.configure(config)
    assert registry.active is None


@pytest.mark.asyncio
async def test_registry_owns_selected_adapter_lifecycle() -> None:
    registry = CloudControlRegistry()
    registry.configure(
        CloudConfig(
            username="user",
            password="password",
            region="eu",
            **{"accept-unofficial-api-risk": True},  # pyright: ignore[reportArgumentType]
        )
    )
    assert registry.provider == "mysigen"
    assert registry.active is not None
    registry.active.connect = AsyncMock()  # type: ignore[method-assign]
    registry.active.close = AsyncMock()  # type: ignore[method-assign]

    assert await registry.transport_factory() is registry.active
    registry.active.connect.assert_awaited_once()
    await registry.close()
    registry.active.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_registry_closes_partially_connected_adapter() -> None:
    registry = CloudControlRegistry()
    registry.configure(
        CloudConfig(
            username="user",
            password="password",
            region="eu",
            **{"accept-unofficial-api-risk": True},  # pyright: ignore[reportArgumentType]
        )
    )
    assert registry.active is not None
    registry.active.connect = AsyncMock(side_effect=RuntimeError("discovery failed"))  # type: ignore[method-assign]
    registry.active.close = AsyncMock()  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="discovery failed"):
        await registry.transport_factory()

    registry.active.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("vendor_error", "domain_error"),
    [
        (SigenergyCloudAuthError("bad credentials"), CloudControlAuthError),
        (SigenergyCloudRateLimitError("slow down"), CloudControlRateLimitedError),
        (SigenergyCloudError("offline"), CloudControlUnavailableError),
        (OSError("network"), CloudControlUnavailableError),
    ],
)
async def test_connect_translates_vendor_errors(
    mysigen_adapter: MySigenCloudAdapter,
    vendor_error: Exception,
    domain_error: type[Exception],
) -> None:
    mysigen_adapter._client.connect.side_effect = vendor_error  # type: ignore[reportPrivateUsage]

    with pytest.raises(domain_error):
        await mysigen_adapter.connect()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method_name", "vendor_error", "domain_error"),
    [
        (
            "set_instant_manual_control",
            SigenergyCloudRateLimitError("limited"),
            CloudControlRateLimitedError,
        ),
        (
            "set_instant_manual_control",
            SigenergyCloudAuthError("expired"),
            CloudControlAuthError,
        ),
        (
            "set_instant_manual_control",
            SigenergyCloudAPIError("rejected"),
            CloudControlRejectedError,
        ),
        (
            "set_instant_manual_control",
            SigenergyCloudError("offline"),
            CloudControlUnavailableError,
        ),
        (
            "disable_instant_manual_control",
            SigenergyCloudRateLimitError("limited"),
            CloudControlRateLimitedError,
        ),
        (
            "disable_instant_manual_control",
            SigenergyCloudAuthError("expired"),
            CloudControlAuthError,
        ),
        (
            "disable_instant_manual_control",
            SigenergyCloudError("offline"),
            CloudControlUnavailableError,
        ),
        (
            "instant_manual_control",
            SigenergyCloudRateLimitError("limited"),
            CloudControlRateLimitedError,
        ),
        (
            "instant_manual_control",
            SigenergyCloudAuthError("expired"),
            CloudControlAuthError,
        ),
        (
            "instant_manual_control",
            SigenergyCloudError("offline"),
            CloudControlUnavailableError,
        ),
        (
            "get_operational_mode",
            SigenergyCloudRateLimitError("limited"),
            CloudControlRateLimitedError,
        ),
        (
            "get_operational_mode",
            SigenergyCloudAuthError("expired"),
            CloudControlAuthError,
        ),
        (
            "get_operational_mode",
            SigenergyCloudError("offline"),
            CloudControlUnavailableError,
        ),
    ],
)
async def test_operations_translate_vendor_errors(
    mysigen_adapter: MySigenCloudAdapter,
    method_name: str,
    vendor_error: Exception,
    domain_error: type[Exception],
) -> None:
    mysigen_adapter._connected = True  # type: ignore[reportPrivateUsage]
    getattr(mysigen_adapter._client, method_name).side_effect = vendor_error  # type: ignore[reportPrivateUsage]

    with pytest.raises(domain_error):
        if method_name == "set_instant_manual_control":
            await mysigen_adapter.set_instant_override(InstantOverrideCommand(InstantControlMode.CHARGE, timedelta(minutes=30)))
        elif method_name == "disable_instant_manual_control":
            await mysigen_adapter.clear_instant_override()
        elif method_name == "instant_manual_control":
            await mysigen_adapter.instant_control_status()
        else:
            await mysigen_adapter.get_operational_mode()

    if isinstance(vendor_error, SigenergyCloudAuthError):
        assert mysigen_adapter._connected is False  # type: ignore[reportPrivateUsage]


@pytest.mark.asyncio
async def test_rate_limits_pause_requests_with_exponential_backoff(
    mysigen_adapter: MySigenCloudAdapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 100.0
    pauses: list[float] = []

    async def fake_sleep(delay: float) -> None:
        nonlocal now
        pauses.append(delay)
        now += delay

    monkeypatch.setattr(
        "sigenergy2mqtt.cloud.mysigen_adapter.time",
        SimpleNamespace(monotonic=lambda: now),
    )
    monkeypatch.setattr("sigenergy2mqtt.cloud.mysigen_adapter.asyncio.sleep", fake_sleep)
    query_metric = AsyncMock()
    monkeypatch.setattr("sigenergy2mqtt.cloud.mysigen_adapter.Metrics.cloud_query", query_metric)
    mysigen_adapter._connected = True  # type: ignore[reportPrivateUsage]
    mysigen_adapter._client.get_operational_mode.side_effect = [  # type: ignore[reportPrivateUsage]
        SigenergyCloudRateLimitError("limited"),
        SigenergyCloudRateLimitError("still limited"),
        (2, -1),
    ]

    with pytest.raises(CloudControlRateLimitedError) as first:
        await mysigen_adapter.get_operational_mode()
    with pytest.raises(CloudControlRateLimitedError) as second:
        await mysigen_adapter.get_operational_mode()
    assert await mysigen_adapter.get_operational_mode() == (2, -1)

    assert first.value.retry_after == pytest.approx(30.0)
    assert second.value.retry_after == pytest.approx(60.0)
    assert pauses == [30.0, 60.0]
    assert mysigen_adapter._client.get_operational_mode.await_count == 3  # type: ignore[reportPrivateUsage]
    assert [call.args[0] for call in query_metric.await_args_list] == [0.0, 0.0, 0.0]


@pytest.mark.asyncio
async def test_rate_limit_waiter_rechecks_deadline_extended_while_sleeping(
    mysigen_adapter: MySigenCloudAdapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 100.0
    pauses: list[float] = []
    sensor_request_time: list[float] = []
    mysigen_adapter._rate_limit_streak = 1  # type: ignore[reportPrivateUsage]
    mysigen_adapter._rate_limit_generation = 1  # type: ignore[reportPrivateUsage]
    mysigen_adapter._rate_limit_until = 130.0  # type: ignore[reportPrivateUsage]

    async def fake_sleep(delay: float) -> None:
        nonlocal now
        pauses.append(delay)
        now += delay
        if len(pauses) == 1:
            # Simulate another in-flight request reporting a 429 as this task
            # reaches the original deadline.
            mysigen_adapter._record_rate_limit()  # type: ignore[reportPrivateUsage]

    monkeypatch.setattr(
        "sigenergy2mqtt.cloud.mysigen_adapter.time",
        SimpleNamespace(monotonic=lambda: now),
    )
    monkeypatch.setattr("sigenergy2mqtt.cloud.mysigen_adapter.asyncio.sleep", fake_sleep)
    mysigen_adapter._connected = True  # type: ignore[reportPrivateUsage]

    async def request() -> tuple[int, int]:
        sensor_request_time.append(now)
        return (2, -1)

    mysigen_adapter._client.get_operational_mode.side_effect = request  # type: ignore[reportPrivateUsage]

    assert await mysigen_adapter.get_operational_mode() == (2, -1)

    assert pauses == [30.0, 60.0]
    assert sensor_request_time == [190.0]


@pytest.mark.asyncio
async def test_late_success_does_not_clear_a_newer_rate_limit(
    mysigen_adapter: MySigenCloudAdapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    calls = 0
    mysigen_adapter._connected = True  # type: ignore[reportPrivateUsage]
    monkeypatch.setattr(mysigen_adapter, "_wait_for_rate_limit", AsyncMock())  # type: ignore[reportPrivateUsage]

    async def request() -> tuple[int, int]:
        nonlocal calls
        calls += 1
        if calls == 1:
            first_started.set()
            await release_first.wait()
            return (2, -1)
        raise SigenergyCloudRateLimitError("limited")

    mysigen_adapter._client.get_operational_mode.side_effect = request  # type: ignore[reportPrivateUsage]
    late_success = asyncio.create_task(mysigen_adapter.get_operational_mode())
    await first_started.wait()

    with pytest.raises(CloudControlRateLimitedError):
        await mysigen_adapter.get_operational_mode()
    release_first.set()
    assert await late_success == (2, -1)
    assert mysigen_adapter._rate_limit_streak == 1  # type: ignore[reportPrivateUsage]

    with pytest.raises(CloudControlRateLimitedError) as repeated_limit:
        await mysigen_adapter.get_operational_mode()
    assert repeated_limit.value.retry_after == pytest.approx(60.0)


@pytest.mark.asyncio
async def test_rejected_command_keeps_cloud_available(
    mysigen_adapter: MySigenCloudAdapter,
) -> None:
    mysigen_adapter._connected = True  # type: ignore[reportPrivateUsage]
    mysigen_adapter._client.set_instant_manual_control.side_effect = SigenergyCloudAPIError(  # type: ignore[reportPrivateUsage]
        "rejected", status_code=400, response_body='{"code": 123, "message": "rejected"}'
    )

    with patch("sigenergy2mqtt.cloud.mysigen_adapter.Metrics.cloud_availability", new_callable=AsyncMock) as availability_metric, pytest.raises(CloudControlRejectedError, match="rejected"):
        await mysigen_adapter.set_instant_override(InstantOverrideCommand(InstantControlMode.CHARGE, timedelta(minutes=30)))

    availability_metric.assert_awaited_once_with(True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "vendor_error",
    [
        SigenergyCloudAPIError("server error", status_code=503, response_body='{"error": "unavailable"}'),
        SigenergyCloudAPIError("invalid JSON", status_code=200, response_body="not-json"),
        SigenergyCloudAPIError("bad request with HTML", status_code=400, response_body="<html>bad gateway</html>"),
        SigenergyCloudAPIError("application server error", status_code=200, response_body='{"code": 500, "message": "unavailable"}'),
        SigenergyCloudAPIError("string application server error", status_code=200, response_body='{"code": "503", "message": "unavailable"}'),
    ],
)
async def test_failed_command_marks_cloud_unavailable(
    mysigen_adapter: MySigenCloudAdapter,
    vendor_error: SigenergyCloudAPIError,
) -> None:
    mysigen_adapter._connected = True  # type: ignore[reportPrivateUsage]
    mysigen_adapter._client.set_instant_manual_control.side_effect = vendor_error  # type: ignore[reportPrivateUsage]

    with patch("sigenergy2mqtt.cloud.mysigen_adapter.Metrics.cloud_availability", new_callable=AsyncMock) as availability_metric, pytest.raises(CloudControlRejectedError):
        await mysigen_adapter.set_instant_override(InstantOverrideCommand(InstantControlMode.CHARGE, timedelta(minutes=30)))

    availability_metric.assert_awaited_once_with(False)


@pytest.mark.asyncio
async def test_application_error_from_read_keeps_cloud_available(
    mysigen_adapter: MySigenCloudAdapter,
) -> None:
    mysigen_adapter._connected = True  # type: ignore[reportPrivateUsage]
    mysigen_adapter._client.get_operational_mode.side_effect = SigenergyCloudAPIError(  # type: ignore[reportPrivateUsage]
        "application error", status_code=200, response_body='{"code": 123, "message": "not ready"}'
    )

    with patch("sigenergy2mqtt.cloud.mysigen_adapter.Metrics.cloud_availability", new_callable=AsyncMock) as availability_metric, pytest.raises(CloudControlUnavailableError, match="application error"):
        await mysigen_adapter.get_operational_mode()

    availability_metric.assert_awaited_once_with(True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method_name", "invoke", "recovered_value"),
    [
        (
            "set_instant_manual_control",
            lambda adapter: adapter.set_instant_override(InstantOverrideCommand(InstantControlMode.CHARGE, timedelta(minutes=30))),
            None,
        ),
        (
            "instant_manual_control",
            lambda adapter: adapter.instant_control_status(),
            SimpleNamespace(
                enabled=True,
                mode=InstantManualMode.CHARGING,
                end_time=1_800_000_001,
            ),
        ),
        (
            "get_operational_mode",
            lambda adapter: adapter.get_operational_mode(),
            (2, -1),
        ),
    ],
)
async def test_operations_reauthenticate_and_retry_after_session_termination(
    mysigen_adapter: MySigenCloudAdapter,
    method_name: str,
    invoke,
    recovered_value,
) -> None:
    mysigen_adapter._connected = True  # type: ignore[reportPrivateUsage]
    mysigen_adapter._connection_generation = 1  # type: ignore[reportPrivateUsage]
    operation = getattr(mysigen_adapter._client, method_name)  # type: ignore[reportPrivateUsage]
    operation.side_effect = [SigenergyCloudAuthError("session terminated"), recovered_value]

    result = await invoke(mysigen_adapter)

    assert mysigen_adapter._connected is True  # type: ignore[reportPrivateUsage]
    assert mysigen_adapter._connection_generation == 2  # type: ignore[reportPrivateUsage]
    mysigen_adapter._client.connect.assert_awaited_once()  # type: ignore[reportPrivateUsage]
    assert operation.await_count == 2
    if method_name == "instant_manual_control":
        assert result.mode is InstantControlMode.CHARGE
        assert result.ends_at == 1_800_000_001.0
    else:
        assert result == recovered_value


@pytest.mark.asyncio
async def test_stale_authentication_failure_does_not_invalidate_new_connection(
    mysigen_adapter: MySigenCloudAdapter,
) -> None:
    mysigen_adapter._connected = True  # type: ignore[reportPrivateUsage]
    mysigen_adapter._connection_generation = 1  # type: ignore[reportPrivateUsage]
    stale_retry_started = asyncio.Event()
    allow_stale_retry_to_fail = asyncio.Event()
    call_count = 0

    async def get_operational_mode() -> tuple[int, int]:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise SigenergyCloudAuthError("old session terminated")
        if call_count == 2:
            stale_retry_started.set()
            await allow_stale_retry_to_fail.wait()
            raise SigenergyCloudAuthError("stale retry rejected")
        if call_count == 3:
            raise SigenergyCloudAuthError("replacement session terminated")
        return (2, -1)

    mysigen_adapter._client.get_operational_mode.side_effect = (  # type: ignore[reportPrivateUsage]
        get_operational_mode
    )
    stale_operation = asyncio.create_task(mysigen_adapter.get_operational_mode())
    await stale_retry_started.wait()

    assert await mysigen_adapter.get_operational_mode() == (2, -1)
    allow_stale_retry_to_fail.set()
    with pytest.raises(CloudControlAuthError, match="stale retry rejected"):
        await stale_operation

    assert mysigen_adapter._connected is True  # type: ignore[reportPrivateUsage]
    assert mysigen_adapter._connection_generation == 3  # type: ignore[reportPrivateUsage]
    assert mysigen_adapter._client.connect.await_count == 2  # type: ignore[reportPrivateUsage]


def test_official_adapter_is_explicitly_unavailable() -> None:
    from sigenergy2mqtt.cloud.official_adapter import OfficialCloudAdapter

    with pytest.raises(NotImplementedError, match="not available"):
        OfficialCloudAdapter()


@pytest.mark.asyncio
@pytest.mark.parametrize("off_grid", [True, False])
async def test_gateway_grid_control_delegates_to_client(mysigen_adapter: MySigenCloudAdapter, off_grid: bool) -> None:
    assert await mysigen_adapter.gateway_status() == {"onOffGridStatus": 0}
    assert await mysigen_adapter.set_gateway_off_grid(off_grid) == {"code": 0, "data": 0}

    mysigen_adapter._client.gateway_status.assert_awaited_once_with()  # type: ignore[reportPrivateUsage]
    mysigen_adapter._client.set_gateway_off_grid.assert_awaited_once_with(off_grid)  # type: ignore[reportPrivateUsage]


@pytest.mark.asyncio
async def test_gateway_grid_control_command_rejection_is_normalized(mysigen_adapter: MySigenCloudAdapter) -> None:
    mysigen_adapter._client.set_gateway_off_grid.side_effect = SigenergyCloudAPIError("refused", status_code=200, response_body='{"code":1}')  # type: ignore[reportPrivateUsage]

    with pytest.raises(CloudControlRejectedError):
        await mysigen_adapter.set_gateway_off_grid(True)


_REPORT = StatisticsReport(
    email="owner@example.com",
    start_date=date(2026, 12, 7),
    end_date=date(2026, 12, 7),
    date_flag=1,
    query_type=2,
    keys=("solarEnergy",),
    titles=("Date", "Solar Production Energy (kWh)"),
)


@pytest.mark.asyncio
async def test_statistics_report_delegates_to_client(mysigen_adapter: MySigenCloudAdapter) -> None:
    assert await mysigen_adapter.send_statistics_report(_REPORT) is True

    mysigen_adapter._client.send_statistics_report.assert_awaited_once_with(  # type: ignore[reportPrivateUsage]
        email="owner@example.com",
        start_date=date(2026, 12, 7),
        end_date=date(2026, 12, 7),
        date_flag=1,
        query_type=2,
        keys=("solarEnergy",),
        titles=("Date", "Solar Production Energy (kWh)"),
    )


@pytest.mark.asyncio
async def test_statistics_report_rejection_is_normalized(mysigen_adapter: MySigenCloudAdapter) -> None:
    mysigen_adapter._client.send_statistics_report.side_effect = SigenergyCloudAPIError("refused", status_code=200, response_body='{"code":1}')  # type: ignore[reportPrivateUsage]

    with pytest.raises(CloudControlRejectedError):
        await mysigen_adapter.send_statistics_report(_REPORT)


@pytest.mark.asyncio
async def test_gateway_command_is_dropped_not_delayed_during_cooldown(mysigen_adapter: MySigenCloudAdapter) -> None:
    await mysigen_adapter.connect()
    mysigen_adapter._rate_limit_until = time.monotonic() + 900.0  # type: ignore[reportPrivateUsage]

    # The timeout turns an accidental wait for the cooldown into a test failure.
    async with asyncio.timeout(1):
        with pytest.raises(CloudControlRateLimitedError) as exc_info:
            await mysigen_adapter.set_gateway_off_grid(True)

    assert exc_info.value.retry_after is not None
    assert 0 < exc_info.value.retry_after <= 900.0
    mysigen_adapter._client.set_gateway_off_grid.assert_not_awaited()  # type: ignore[reportPrivateUsage]


@pytest.mark.asyncio
async def test_gateway_status_can_fail_fast_during_cooldown(mysigen_adapter: MySigenCloudAdapter) -> None:
    await mysigen_adapter.connect()
    mysigen_adapter._rate_limit_until = time.monotonic() + 900.0  # type: ignore[reportPrivateUsage]

    async with asyncio.timeout(1):
        with pytest.raises(CloudControlRateLimitedError):
            await mysigen_adapter.gateway_status(wait_for_rate_limit=False)

    mysigen_adapter._client.gateway_status.assert_not_awaited()  # type: ignore[reportPrivateUsage]


@pytest.mark.asyncio
async def test_polled_gateway_status_still_waits_out_the_cooldown(mysigen_adapter: MySigenCloudAdapter) -> None:
    await mysigen_adapter.connect()
    mysigen_adapter._rate_limit_until = time.monotonic() + 0.01  # type: ignore[reportPrivateUsage]

    assert await mysigen_adapter.gateway_status() == {"onOffGridStatus": 0}


@pytest.mark.asyncio
async def test_gateway_command_proceeds_once_cooldown_has_passed(mysigen_adapter: MySigenCloudAdapter) -> None:
    await mysigen_adapter.connect()
    mysigen_adapter._rate_limit_until = time.monotonic() - 1.0  # type: ignore[reportPrivateUsage]

    assert await mysigen_adapter.set_gateway_off_grid(False) == {"code": 0, "data": 0}


@pytest.mark.asyncio
async def test_gateway_command_reauthentication_fails_fast_during_cooldown(mysigen_adapter: MySigenCloudAdapter) -> None:
    mysigen_adapter._connected = True  # type: ignore[reportPrivateUsage]
    mysigen_adapter._connection_generation = 1  # type: ignore[reportPrivateUsage]

    async def terminated_while_a_poll_is_rate_limited(_off_grid: bool) -> dict[str, int]:
        # A concurrent poll records a 429 while this command is in flight.
        mysigen_adapter._rate_limit_until = time.monotonic() + 900.0  # type: ignore[reportPrivateUsage]
        raise SigenergyCloudAuthError("session terminated")

    mysigen_adapter._client.set_gateway_off_grid.side_effect = terminated_while_a_poll_is_rate_limited  # type: ignore[reportPrivateUsage]

    async with asyncio.timeout(1):
        with pytest.raises(CloudControlRateLimitedError):
            await mysigen_adapter.set_gateway_off_grid(True)

    mysigen_adapter._client.connect.assert_not_awaited()  # type: ignore[reportPrivateUsage]
    assert mysigen_adapter._client.set_gateway_off_grid.await_count == 1  # type: ignore[reportPrivateUsage]


@pytest.mark.asyncio
async def test_gateway_command_login_fails_fast_during_cooldown(mysigen_adapter: MySigenCloudAdapter) -> None:
    mysigen_adapter._rate_limit_until = time.monotonic() + 900.0  # type: ignore[reportPrivateUsage]

    async with asyncio.timeout(1):
        with pytest.raises(CloudControlRateLimitedError):
            await mysigen_adapter.connect(wait_for_rate_limit=False)

    mysigen_adapter._client.connect.assert_not_awaited()  # type: ignore[reportPrivateUsage]


@pytest.mark.asyncio
async def test_dc_charger_operations_delegate_to_cloud_client() -> None:
    adapter = MySigenCloudAdapter("delegated@example.com", "secret", "eu")
    adapter._client = SimpleNamespace(  # type: ignore[reportPrivateUsage]
        base_url="https://api.sigenergy.cloud/",
        region="testing",
        connect=AsyncMock(),
        close=AsyncMock(),
        dc_charge_mode_supported=AsyncMock(return_value=True),
        dc_supported_charge_modes=AsyncMock(return_value=[0, 1, 3]),
        dc_charge_mode_soc_range=AsyncMock(return_value={"socUpperLimit": 100.0}),
        dc_charge_mode=AsyncMock(return_value={"chargeMode": 1}),
        set_dc_charge_mode=AsyncMock(return_value={"code": 0}),
        set_dc_charge_enabled=AsyncMock(return_value={"code": 0, "msg": "success", "data": {"successful": True, "errorCode": None, "chargeStartTime": None}}),
        energy_profile_setting=AsyncMock(return_value={"pvPriority": []}),
        set_surplus_pv_priority=AsyncMock(return_value={"code": 0}),
        dc_status=AsyncMock(return_value=0),
        dc_energy_totals=AsyncMock(return_value={"lifetimeEnergy": 1.0}),
        dc_charge_realtime=AsyncMock(return_value={"seccRunState": 0}),
        dc_ocpp_status=AsyncMock(return_value={"ocppLinkStatus": 0}),
        v2x_discharge_settings=AsyncMock(return_value={"dischargeEnable": 0}),
        dc_vehicles=AsyncMock(return_value=[]),
    )
    client = adapter._client  # type: ignore[reportPrivateUsage]

    assert await adapter.dc_charge_mode_supported("DC1") is True
    assert await adapter.dc_supported_charge_modes("DC1") == [0, 1, 3]
    assert await adapter.dc_charge_mode_soc_range() == {"socUpperLimit": 100.0}
    assert await adapter.dc_charge_mode("DC1") == {"chargeMode": 1}
    await adapter.set_dc_charge_mode(1, dc_sn="DC1", enable_from_pack=True, cutoff_soc_from_pack=5)
    client.set_dc_charge_mode.assert_awaited_once_with(1, dc_sn="DC1", enable_from_pack=True, cutoff_soc_from_pack=5)
    await adapter.set_dc_charge_enabled(False, dc_sn="DC1")
    client.set_dc_charge_enabled.assert_awaited_once_with(False, dc_sn="DC1")
    assert await adapter.energy_profile_setting() == {"pvPriority": []}
    await adapter.set_surplus_pv_priority(4)
    client.set_surplus_pv_priority.assert_awaited_once_with(4)
    assert await adapter.dc_status("DC1") == 0
    assert await adapter.dc_energy_totals("DC1") == {"lifetimeEnergy": 1.0}
    assert await adapter.dc_ocpp_status("DC1") == {"ocppLinkStatus": 0}
    assert await adapter.dc_charge_realtime("DC1") == {"seccRunState": 0}
    assert await adapter.v2x_discharge_settings("DC1") == {"dischargeEnable": 0}
    assert await adapter.dc_vehicles("DC1") == []
    for name in ("dc_charge_mode_supported", "dc_supported_charge_modes", "dc_charge_mode", "dc_status", "dc_energy_totals", "dc_charge_realtime", "dc_ocpp_status", "v2x_discharge_settings", "dc_vehicles"):
        getattr(client, name).assert_awaited_once_with("DC1")


@pytest.mark.asyncio
async def test_rejected_dc_charger_writes_raise_rejected_error() -> None:
    adapter = MySigenCloudAdapter("delegated@example.com", "secret", "eu")
    adapter._client = SimpleNamespace(  # type: ignore[reportPrivateUsage]
        base_url="https://api.sigenergy.cloud/",
        region="testing",
        connect=AsyncMock(),
        set_dc_charge_mode=AsyncMock(side_effect=SigenergyCloudAPIError("rejected", status_code=200, response_body='{"code": 1}')),
        set_surplus_pv_priority=AsyncMock(side_effect=ValueError("sgDeviceType 6 is not in the list")),
        set_dc_charge_enabled=AsyncMock(side_effect=SigenergyCloudAPIError("rejected", status_code=200, response_body='{"code": 1}')),
    )
    with pytest.raises(CloudControlRejectedError):
        await adapter.set_dc_charge_mode(9, dc_sn="DC1", enable_from_pack=False, cutoff_soc_from_pack=5)
    with pytest.raises(CloudControlRejectedError):
        await adapter.set_surplus_pv_priority(6)
    with pytest.raises(CloudControlRejectedError):
        await adapter.set_dc_charge_enabled(True, dc_sn="DC1")


@pytest.mark.asyncio
@pytest.mark.parametrize(("error_code", "vendor_code"), [("E42", "E42"), (None, None)])
async def test_unsuccessful_dc_charge_start_stop_raises_rejected_error(error_code, vendor_code) -> None:
    adapter = MySigenCloudAdapter("delegated@example.com", "secret", "eu")
    adapter._client = SimpleNamespace(  # type: ignore[reportPrivateUsage]
        base_url="https://api.sigenergy.cloud/",
        region="testing",
        connect=AsyncMock(),
        set_dc_charge_enabled=AsyncMock(return_value={"code": 0, "msg": "success", "data": {"successful": False, "errorCode": error_code, "chargeStartTime": None}}),
    )
    with (
        patch("sigenergy2mqtt.cloud.mysigen_adapter.Metrics.cloud_query_error", new_callable=AsyncMock) as error_metric,
        patch("sigenergy2mqtt.cloud.mysigen_adapter.Metrics.cloud_availability", new_callable=AsyncMock) as availability_metric,
        pytest.raises(CloudControlRejectedError, match="did not start charging") as raised,
    ):
        await adapter.set_dc_charge_enabled(True, dc_sn="DC1")
    assert raised.value.vendor_code == vendor_code
    error_metric.assert_awaited_once_with()
    availability_metric.assert_awaited_once_with(True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method_name", "call"),
    [
        ("set_grid_export_limit", lambda adapter: adapter.set_grid_export_limit(5.0)),
        ("set_grid_import_limit", lambda adapter: adapter.set_grid_import_limit(5.0)),
        ("set_battery_power_limit", lambda adapter: adapter.set_battery_power_limit(max_charge_kw=3.0, max_discharge_kw=None)),
        ("set_solar_power_limit", lambda adapter: adapter.set_solar_power_limit(4.0)),
    ],
)
async def test_energy_profile_limit_writes_wait_for_surplus_pv_priority_write(method_name, call) -> None:
    """A limit written during a priority write's profile read/PUT window would be reverted by the PUT."""
    adapter = MySigenCloudAdapter("delegated@example.com", "secret", "eu")
    priority_started = asyncio.Event()
    release_priority = asyncio.Event()
    order: list[str] = []

    async def set_surplus_pv_priority(first_sg_device_type: int) -> dict:
        order.append("priority read")
        priority_started.set()
        await release_priority.wait()
        order.append("priority write")
        return {"code": 0}

    async def set_limit(*args, **kwargs) -> dict:
        order.append("limit")
        return {"code": 0}

    adapter._client = SimpleNamespace(  # type: ignore[reportPrivateUsage]
        base_url="https://api.sigenergy.cloud/",
        region="testing",
        connect=AsyncMock(),
        set_surplus_pv_priority=set_surplus_pv_priority,
        **{method_name: set_limit},
    )

    priority = asyncio.create_task(adapter.set_surplus_pv_priority(4))
    await priority_started.wait()
    limit = asyncio.create_task(call(adapter))
    await asyncio.sleep(0.01)
    assert order == ["priority read"]  # the limit write is held back

    release_priority.set()
    await asyncio.gather(priority, limit)
    assert order == ["priority read", "priority write", "limit"]
