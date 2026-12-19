"""Every sensor routed to a PVOutput topic group must reach an enabled group, unless that group is intentionally inert."""

import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from sigenergy2mqtt.common import ConsumptionSource, OutputField, StatusField
from sigenergy2mqtt.config import active_config
from sigenergy2mqtt.pvoutput import get_pvoutput_services
from sigenergy2mqtt.pvoutput.service_topics import ServiceTopics
from sigenergy2mqtt.sensors.inverter.read_only import DailyChargeEnergy, DailyDischargeEnergy
from sigenergy2mqtt.sensors.plant.derived import (
    GridSensorDailyExportEnergy,
    GridSensorDailyImportEnergy,
    TotalDailyPVEnergy,
    TotalLifetimePVEnergy,
)
from sigenergy2mqtt.sensors.plant.read_only import (
    ESSTotalChargedEnergy,
    ESSTotalDischargedEnergy,
    PlantTotalImportedEnergy,
    TotalLoadConsumption,
    TotalLoadDailyConsumption,
)

# Groups that are disabled by design: generation and consumption are uploaded as power (v2/v4) and PVOutput
# derives the energy from it, so topics routed here are dropped: not stored, subscribed to or uploaded.
INTENTIONALLY_INERT = {
    StatusField.GENERATION_ENERGY,
    StatusField.CONSUMPTION_ENERGY,
    OutputField.CONSUMPTION,
    OutputField.GENERATION,
}

SENSOR_CLASSES = {
    "charge": DailyChargeEnergy,
    "discharge": DailyDischargeEnergy,
    "charged": ESSTotalChargedEnergy,
    "discharged": ESSTotalDischargedEnergy,
    "export": GridSensorDailyExportEnergy,
    "import": GridSensorDailyImportEnergy,
    "imported": PlantTotalImportedEnergy,
    "daily_pv": TotalDailyPVEnergy,
    "lifetime_pv": TotalLifetimePVEnergy,
    "load": TotalLoadConsumption,
    "daily_load": TotalLoadDailyConsumption,
}


def _sensor(cls, name):
    sensor = MagicMock(spec=cls)
    sensor.publishable = True
    sensor.scan_interval = 60
    sensor.state_topic = f"state/{name}"
    sensor.raw_state_topic = f"raw/{name}"
    sensor.gain = 1000.0
    sensor.unit = "kWh"
    sensor.publish_raw = False
    return sensor


def _build(consumption):
    device = MagicMock()
    device.name = "Plant 0"
    device.plant_index = 0
    device.power_phases = None
    device.get_all_sensors.return_value = {name: _sensor(cls, name) for name, cls in SENSOR_CLASSES.items()}
    configs = [SimpleNamespace(devices=[device])]

    routed: list[tuple[ServiceTopics, str]] = []
    original = ServiceTopics.register

    def spy(self, topic):
        routed.append((self, topic.topic))
        return original(self, topic)

    with (
        patch.object(active_config.pvoutput, "enabled", True),
        patch.object(active_config.pvoutput, "consumption", consumption),
        patch.object(active_config.pvoutput, "exports", True),
        patch.object(active_config.pvoutput, "imports", True),
        patch.object(ServiceTopics, "register", spy),
    ):
        status, output = get_pvoutput_services(configs)
    return status, output, routed


@pytest.mark.parametrize("consumption", [None, *ConsumptionSource])
def test_routed_topics_reach_enabled_groups_or_documented_inert_groups(consumption):
    _, _, routed = _build(consumption)
    assert routed
    dropped = {(group._value_key, topic) for group, topic in routed if not group.enabled and group._value_key not in INTENTIONALLY_INERT}
    assert dropped == set()


@pytest.mark.parametrize("consumption", list(ConsumptionSource))
def test_enabled_consumption_has_a_consumption_power_source(consumption):
    status, _, _ = _build(consumption)
    v4 = status._service_topics[StatusField.CONSUMPTION_POWER]
    assert v4.enabled
    assert len(v4) > 0


def test_imported_consumption_uses_lifetime_imported_energy():
    status, _, _ = _build(ConsumptionSource.IMPORTED)
    assert set(status._service_topics[StatusField.CONSUMPTION_POWER].keys()) == {"raw/imported"}


def test_imported_consumption_produces_a_consumption_value_in_the_payload():
    status, _, _ = _build(ConsumptionSource.IMPORTED)
    now = time.mktime((2024, 6, 1, 12, 0, 0, 0, 0, -1))
    topic = status._service_topics[StatusField.CONSUMPTION_POWER]["raw/imported"]
    topic.state = 10.5
    topic.timestamp = time.localtime(now)
    topic.previous_state = 8.5
    topic.previous_timestamp = time.localtime(now - 3600)
    with patch.object(active_config.pvoutput, "started", now - 3600):
        payload, _ = status._create_payload(time.localtime(now))
    assert payload[StatusField.CONSUMPTION_POWER.value] == pytest.approx(2000.0, rel=1e-3)  # 2 kWh over 1 h (gain 1000 Wh/kWh)
