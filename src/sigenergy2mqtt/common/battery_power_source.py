from enum import StrEnum


class BatteryPowerSource(StrEnum):
    LIFETIME = "lifetime"  # derived from lifetime charged/discharged energy
    INSTANTANEOUS = "instantaneous"  # plant Battery Power register
