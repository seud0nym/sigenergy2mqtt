"""Statistics reports the cloud can email, as offered by the mySigen app."""

from datetime import date, timedelta
from enum import IntEnum

from .models import StatisticsReport


class ReportPeriod(IntEnum):
    """Report period; the values are the API's ``dateFlag``."""

    DAY = 1
    WEEK = 2
    MONTH = 3
    YEAR = 4


class ReportType(IntEnum):
    """Report content; the values are the API's ``queryType``."""

    POWER = 1
    ENERGY = 2


# Series keys and column headings, as sent by the mySigen app
_COLUMNS: dict[ReportType, tuple[tuple[str, str], ...]] = {
    ReportType.POWER: (
        ("solarPower", "Solar Production (kW)"),
        ("loadPower", "Load Consumed Power (kW)"),
        ("batteryPower", "From/To Battery (kW)"),
        ("gridPower", "From/To Grid (kW)"),
        ("tpInverterPower", "3rd Inv Production Power (kW)"),
    ),
    ReportType.ENERGY: (
        ("solarEnergy", "Solar Production Energy (kWh)"),
        ("loadConsumption", "Load Consumed Energy (kWh)"),
        ("batteryCharge", "Battery Charge Energy (kWh)"),
        ("batteryDischarge", "Battery Discharge Energy (kWh)"),
        ("gridBuy", "Grid Imported Energy (kWh)"),
        ("gridSell", "Grid Exported Energy (kWh)"),
        ("tpInverterEnergy", "3rd Inv Production Energy (kWh)"),
        ("profit", "Revenue"),
    ),
}


def previous_period(period: ReportPeriod, today: date) -> tuple[date, date]:
    """Return the first and last days (inclusive) of the last complete *period* before *today*.

    Weeks run Monday to Sunday.
    """
    match period:
        case ReportPeriod.DAY:
            day = today - timedelta(days=1)
            return day, day
        case ReportPeriod.WEEK:
            end = today - timedelta(days=today.weekday() + 1)  # last Sunday
            return end - timedelta(days=6), end
        case ReportPeriod.MONTH:
            end = today.replace(day=1) - timedelta(days=1)
            return end.replace(day=1), end
        case ReportPeriod.YEAR:
            return date(today.year - 1, 1, 1), date(today.year - 1, 12, 31)
    raise ValueError(f"unknown report period {period!r}")


def statistics_report(period: ReportPeriod, report_type: ReportType, email: str, today: date) -> StatisticsReport:
    """Build the request for the last complete *period* before *today*."""
    start, end = previous_period(period, today)
    columns = _COLUMNS[report_type]
    return StatisticsReport(
        email=email,
        start_date=start,
        end_date=end,
        date_flag=int(period),
        query_type=int(report_type),
        keys=tuple(key for key, _ in columns),
        titles=("Date", *(title for _, title in columns)),
    )
