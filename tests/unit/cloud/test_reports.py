"""Statistics report periods and contents."""

from datetime import date

import pytest

from sigenergy2mqtt.cloud.reports import ReportPeriod, ReportType, previous_period, statistics_report


@pytest.mark.parametrize(
    ("period", "today", "expected"),
    [
        (ReportPeriod.DAY, date(2026, 12, 8), (date(2026, 12, 7), date(2026, 12, 7))),
        (ReportPeriod.DAY, date(2026, 1, 1), (date(2025, 12, 31), date(2025, 12, 31))),
        (ReportPeriod.DAY, date(2028, 3, 1), (date(2028, 2, 29), date(2028, 2, 29))),
        # 2026-12-07 is a Monday: the previous week is complete
        (ReportPeriod.WEEK, date(2026, 12, 7), (date(2026, 11, 30), date(2026, 12, 6))),
        (ReportPeriod.WEEK, date(2026, 12, 13), (date(2026, 11, 30), date(2026, 12, 6))),
        (ReportPeriod.WEEK, date(2026, 12, 14), (date(2026, 12, 7), date(2026, 12, 13))),
        (ReportPeriod.MONTH, date(2026, 12, 1), (date(2026, 11, 1), date(2026, 11, 30))),
        (ReportPeriod.MONTH, date(2026, 12, 31), (date(2026, 11, 1), date(2026, 11, 30))),
        (ReportPeriod.MONTH, date(2027, 1, 15), (date(2026, 12, 1), date(2026, 12, 31))),
        (ReportPeriod.MONTH, date(2028, 3, 1), (date(2028, 2, 1), date(2028, 2, 29))),
        (ReportPeriod.YEAR, date(2027, 1, 1), (date(2026, 1, 1), date(2026, 12, 31))),
        (ReportPeriod.YEAR, date(2026, 12, 31), (date(2025, 1, 1), date(2025, 12, 31))),
    ],
)
def test_previous_period_is_the_last_complete_period(period: ReportPeriod, today: date, expected: tuple[date, date]) -> None:
    assert previous_period(period, today) == expected


def test_period_and_type_values_are_the_api_values() -> None:
    # dateFlag: 0=Hour 1=Day 2=Week 3=Month 4=Year 5=Lifetime
    assert [int(p) for p in (ReportPeriod.DAY, ReportPeriod.WEEK, ReportPeriod.MONTH, ReportPeriod.YEAR)] == [1, 2, 3, 4]
    assert (int(ReportType.POWER), int(ReportType.ENERGY)) == (1, 2)


def test_energy_report_matches_the_app_request() -> None:
    report = statistics_report(ReportPeriod.MONTH, ReportType.ENERGY, "owner@example.com", date(2026, 12, 8))

    assert report.email == "owner@example.com"
    assert (report.start_date, report.end_date) == (date(2026, 11, 1), date(2026, 11, 30))
    assert (report.date_flag, report.query_type) == (3, 2)
    assert report.keys == ("solarEnergy", "loadConsumption", "batteryCharge", "batteryDischarge", "gridBuy", "gridSell", "tpInverterEnergy", "profit")
    assert report.titles[0] == "Date"
    assert len(report.titles) == len(report.keys) + 1


def test_power_report_matches_the_app_request() -> None:
    report = statistics_report(ReportPeriod.DAY, ReportType.POWER, "owner@example.com", date(2026, 12, 8))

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
