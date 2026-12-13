"""Statistics report periods and contents."""

from datetime import date

import pytest

from sigenergy2mqtt.cloud.reports import ReportDevice, ReportPeriod, ReportType, report_dates, statistics_report


P = ReportPeriod


@pytest.mark.parametrize(
    ("period", "today", "expected"),
    [
        (P.TODAY, date(2026, 12, 8), (date(2026, 12, 8), date(2026, 12, 8))),
        (P.YESTERDAY, date(2026, 12, 8), (date(2026, 12, 7), date(2026, 12, 7))),
        (P.YESTERDAY, date(2026, 1, 1), (date(2025, 12, 31), date(2025, 12, 31))),
        (P.YESTERDAY, date(2028, 3, 1), (date(2028, 2, 29), date(2028, 2, 29))),
        # 2026-12-07 is a Monday
        (P.THIS_WEEK, date(2026, 12, 7), (date(2026, 12, 7), date(2026, 12, 7))),
        (P.THIS_WEEK, date(2026, 12, 13), (date(2026, 12, 7), date(2026, 12, 13))),
        (P.THIS_WEEK, date(2027, 1, 1), (date(2026, 12, 28), date(2027, 1, 1))),
        (P.LAST_WEEK, date(2026, 12, 7), (date(2026, 11, 30), date(2026, 12, 6))),
        (P.LAST_WEEK, date(2026, 12, 13), (date(2026, 11, 30), date(2026, 12, 6))),
        (P.LAST_WEEK, date(2026, 12, 14), (date(2026, 12, 7), date(2026, 12, 13))),
        (P.THIS_MONTH, date(2026, 12, 1), (date(2026, 12, 1), date(2026, 12, 1))),
        (P.THIS_MONTH, date(2026, 12, 8), (date(2026, 12, 1), date(2026, 12, 8))),
        (P.LAST_MONTH, date(2026, 12, 1), (date(2026, 11, 1), date(2026, 11, 30))),
        (P.LAST_MONTH, date(2026, 12, 31), (date(2026, 11, 1), date(2026, 11, 30))),
        (P.LAST_MONTH, date(2027, 1, 15), (date(2026, 12, 1), date(2026, 12, 31))),
        (P.LAST_MONTH, date(2028, 3, 1), (date(2028, 2, 1), date(2028, 2, 29))),
        (P.THIS_YEAR, date(2026, 1, 1), (date(2026, 1, 1), date(2026, 1, 1))),
        (P.THIS_YEAR, date(2026, 12, 8), (date(2026, 1, 1), date(2026, 12, 8))),
        (P.LAST_YEAR, date(2027, 1, 1), (date(2026, 1, 1), date(2026, 12, 31))),
        (P.LAST_YEAR, date(2026, 12, 31), (date(2025, 1, 1), date(2025, 12, 31))),
    ],
)
def test_report_dates(period: ReportPeriod, today: date, expected: tuple[date, date]) -> None:
    assert report_dates(period, today) == expected


@pytest.mark.parametrize(
    ("period", "date_flag"),
    [(P.TODAY, 0), (P.YESTERDAY, 1), (P.THIS_WEEK, 2), (P.LAST_WEEK, 2), (P.THIS_MONTH, 3), (P.LAST_MONTH, 3), (P.THIS_YEAR, 4), (P.LAST_YEAR, 4)],
)
def test_period_date_flag_is_the_api_value(period: ReportPeriod, date_flag: int) -> None:
    # dateFlag: 0=Hour 1=Day 2=Week 3=Month 4=Year 5=Lifetime
    assert statistics_report(period, ReportType.ENERGY, "owner@example.com", date(2026, 12, 8)).date_flag == date_flag


def test_type_values_are_the_api_values() -> None:
    assert (int(ReportType.POWER), int(ReportType.ENERGY)) == (1, 2)


def test_energy_report_matches_the_app_request() -> None:
    report = statistics_report(ReportPeriod.LAST_MONTH, ReportType.ENERGY, "owner@example.com", date(2026, 12, 8), {ReportDevice.THIRD_PARTY_INVERTER})

    assert report.email == "owner@example.com"
    assert (report.start_date, report.end_date) == (date(2026, 11, 1), date(2026, 11, 30))
    assert (report.date_flag, report.query_type) == (3, 2)
    assert report.keys == ("solarEnergy", "loadConsumption", "batteryCharge", "batteryDischarge", "gridBuy", "gridSell", "tpInverterEnergy", "profit")
    assert report.titles[0] == "Date"
    assert len(report.titles) == len(report.keys) + 1


def test_power_report_matches_the_app_request() -> None:
    report = statistics_report(ReportPeriod.YESTERDAY, ReportType.POWER, "owner@example.com", date(2026, 12, 8), {ReportDevice.THIRD_PARTY_INVERTER})

    assert (report.start_date, report.end_date) == (date(2026, 12, 7), date(2026, 12, 7))
    assert (report.date_flag, report.query_type) == (1, 1)
    assert report.keys == ("solarPower", "loadPower", "batteryPower", "gridPower", "tpInverterPower")
    assert report.titles == (
        "Date",
        "Solar Production (kW)",
        "Load Consumed Power (kW)",
        "From/To Battery (kW)",
        "From/To Grid (kW)",
        "3rd Inv Production Power (kW)",
    )


def test_energy_report_with_chargers_matches_the_app_columns() -> None:
    # As emailed by the app to a plant with DC and AC chargers and no third-party inverter
    report = statistics_report(ReportPeriod.LAST_MONTH, ReportType.ENERGY, "owner@example.com", date(2026, 12, 8), {ReportDevice.EVDC, ReportDevice.EVAC})

    assert report.keys == ("solarEnergy", "loadConsumption", "batteryCharge", "batteryDischarge", "evdcDischarge", "evdcCharge", "evacCharge", "gridBuy", "gridSell", "profit")
    assert report.titles == (
        "Date",
        "Solar Production Energy (kWh)",
        "Load Consumed Energy (kWh)",
        "Battery Charge Energy (kWh)",
        "Battery Discharge Energy (kWh)",
        "From EVDC (kWh)",
        "To EVDC (kWh)",
        "To EVAC (kWh)",
        "Grid Imported Energy (kWh)",
        "Grid Exported Energy (kWh)",
        "Revenue",
    )


def test_report_without_optional_devices_has_only_the_common_columns() -> None:
    energy = statistics_report(ReportPeriod.YESTERDAY, ReportType.ENERGY, "owner@example.com", date(2026, 12, 8))
    power = statistics_report(ReportPeriod.YESTERDAY, ReportType.POWER, "owner@example.com", date(2026, 12, 8))

    assert energy.keys == ("solarEnergy", "loadConsumption", "batteryCharge", "batteryDischarge", "gridBuy", "gridSell", "profit")
    assert power.keys == ("solarPower", "loadPower", "batteryPower", "gridPower")


def test_all_optional_devices_follow_the_app_order() -> None:
    every = set(ReportDevice)
    energy = statistics_report(ReportPeriod.YESTERDAY, ReportType.ENERGY, "owner@example.com", date(2026, 12, 8), every)
    power = statistics_report(ReportPeriod.YESTERDAY, ReportType.POWER, "owner@example.com", date(2026, 12, 8), every)

    assert energy.keys == (
        "solarEnergy",
        "loadConsumption",
        "batteryCharge",
        "batteryDischarge",
        "evdcDischarge",
        "evdcCharge",
        "generatorDischarge",
        "evacCharge",
        "gridBuy",
        "gridSell",
        "tpInverterEnergy",
        "profit",
    )
    assert power.keys == ("solarPower", "loadPower", "batteryPower", "evdcPower", "gridPower", "evacPower", "generatorPower", "tpInverterPower")
    assert len(energy.titles) == len(energy.keys) + 1
    assert len(power.titles) == len(power.keys) + 1


def test_revenue_heading_shows_the_currency_as_the_app_does() -> None:
    report = statistics_report(ReportPeriod.LAST_MONTH, ReportType.ENERGY, "owner@example.com", date(2026, 12, 8), currency="A$")

    assert report.titles[-1] == "Revenue(A$)"
    assert report.keys[-1] == "profit"
