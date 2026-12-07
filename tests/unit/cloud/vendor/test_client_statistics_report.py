"""Statistics report endpoint, captured from the mySigen web app report export."""

from datetime import date
from unittest.mock import AsyncMock

import pytest

from sigenergy2mqtt.cloud.vendor.solidfox.sigenergy_cloud import SigenergyCloudClient

ENERGY_KEYS = ["solarEnergy", "loadConsumption", "batteryCharge", "batteryDischarge", "gridBuy", "gridSell", "tpInverterEnergy", "profit"]
ENERGY_TITLES = [
    "Date",
    "Solar Production Energy (kWh)",
    "Load Consumed Energy (kWh)",
    "Battery Charge Energy (kWh)",
    "Battery Discharge Energy (kWh)",
    "Grid Imported Energy (kWh)",
    "Grid Exported Energy (kWh)",
    "3rd Inv Production Energy (kWh)",
    "Revenue(A$)",
]

# POST data-process/station/data/send/statistics/data/new, as captured (station and email replaced)
CAPTURED_ENERGY_REQUEST = {
    "stationId": 123,
    "startDate": "20261207",
    "endDate": "20261208",
    "email": "owner@example.com",
    "titles": ENERGY_TITLES,
    "dateFlag": "1",
    "key": ENERGY_KEYS,
    "queryType": 2,
}


@pytest.fixture
def client() -> SigenergyCloudClient:
    instance = SigenergyCloudClient("user", "password")
    instance.station_id = "123"
    instance._data = AsyncMock(return_value=True)  # type: ignore[method-assign]
    return instance


async def test_send_statistics_report_sends_the_captured_request(client: SigenergyCloudClient) -> None:
    accepted = await client.send_statistics_report(
        email="owner@example.com",
        start_date=date(2026, 12, 7),
        end_date=date(2026, 12, 8),
        date_flag=1,
        query_type=2,
        keys=tuple(ENERGY_KEYS),
        titles=tuple(ENERGY_TITLES),
    )

    assert accepted is True
    client._data.assert_awaited_once_with(  # type: ignore[attr-defined]
        "POST",
        "data-process/station/data/send/statistics/data/new",
        json=CAPTURED_ENERGY_REQUEST,
    )


@pytest.mark.parametrize("data", [False, None, {"unexpected": True}, "true"])
async def test_send_statistics_report_is_accepted_only_when_data_is_true(client: SigenergyCloudClient, data: object) -> None:
    client._data.return_value = data  # type: ignore[attr-defined]

    assert await client.send_statistics_report(
        email="owner@example.com",
        start_date=date(2026, 12, 7),
        end_date=date(2026, 12, 7),
        date_flag=1,
        query_type=2,
        keys=ENERGY_KEYS,
        titles=ENERGY_TITLES,
    ) is False


@pytest.mark.parametrize(
    ("keys", "titles", "start", "end", "message"),
    [
        ([], ["Date"], date(2026, 12, 7), date(2026, 12, 7), "at least one"),
        (["solarEnergy"], ["Solar"], date(2026, 12, 7), date(2026, 12, 7), "titles"),
        (["solarEnergy"], ["Date", "Solar"], date(2026, 12, 8), date(2026, 12, 7), "end_date"),
    ],
)
async def test_send_statistics_report_rejects_malformed_requests(client: SigenergyCloudClient, keys, titles, start, end, message) -> None:
    with pytest.raises(ValueError, match=message):
        await client.send_statistics_report(email="owner@example.com", start_date=start, end_date=end, date_flag=1, query_type=2, keys=keys, titles=titles)
    client._data.assert_not_awaited()  # type: ignore[attr-defined]
