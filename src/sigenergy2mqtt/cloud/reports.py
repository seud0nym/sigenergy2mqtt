"""Statistics reports the cloud can email, as offered by the mySigen app."""

from datetime import date, timedelta
from enum import IntEnum

from .models import StatisticsReport


class ReportPeriod(IntEnum):
    """Period a report covers, in the order offered to the user."""

    TODAY = 0
    YESTERDAY = 1
    THIS_WEEK = 2
    LAST_WEEK = 3
    THIS_MONTH = 4
    LAST_MONTH = 5
    THIS_YEAR = 6
    LAST_YEAR = 7


class ReportType(IntEnum):
    """Report content; the values are the API's ``queryType``."""

    POWER = 1
    ENERGY = 2


# The API's dateFlag: 0=Hour, 1=Day, 2=Week, 3=Month, 4=Year, 5=Lifetime
_DATE_FLAGS: dict[ReportPeriod, int] = {
    ReportPeriod.TODAY: 0,
    ReportPeriod.YESTERDAY: 1,
    ReportPeriod.THIS_WEEK: 2,
    ReportPeriod.LAST_WEEK: 2,
    ReportPeriod.THIS_MONTH: 3,
    ReportPeriod.LAST_MONTH: 3,
    ReportPeriod.THIS_YEAR: 4,
    ReportPeriod.LAST_YEAR: 4,
}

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


def report_dates(period: ReportPeriod, today: date) -> tuple[date, date]:
    """Return the first and last days (inclusive) of *period*, relative to *today*.

    "This" periods run from the start of the current period to today; "last"
    periods are the previous complete period. Weeks run Monday to Sunday.
    """
    week_start = today - timedelta(days=today.weekday())
    month_start = today.replace(day=1)
    match period:
        case ReportPeriod.TODAY:
            return today, today
        case ReportPeriod.YESTERDAY:
            day = today - timedelta(days=1)
            return day, day
        case ReportPeriod.THIS_WEEK:
            return week_start, today
        case ReportPeriod.LAST_WEEK:
            return week_start - timedelta(days=7), week_start - timedelta(days=1)
        case ReportPeriod.THIS_MONTH:
            return month_start, today
        case ReportPeriod.LAST_MONTH:
            end = month_start - timedelta(days=1)
            return end.replace(day=1), end
        case ReportPeriod.THIS_YEAR:
            return date(today.year, 1, 1), today
        case ReportPeriod.LAST_YEAR:
            return date(today.year - 1, 1, 1), date(today.year - 1, 12, 31)
    raise ValueError(f"unknown report period {period!r}")


def statistics_report(period: ReportPeriod, report_type: ReportType, email: str, today: date) -> StatisticsReport:
    """Build the request for *period*, relative to *today*."""
    start, end = report_dates(period, today)
    columns = _COLUMNS[report_type]
    return StatisticsReport(
        email=email,
        start_date=start,
        end_date=end,
        date_flag=_DATE_FLAGS[period],
        query_type=int(report_type),
        keys=tuple(key for key, _ in columns),
        titles=("Date", *(title for _, title in columns)),
    )
