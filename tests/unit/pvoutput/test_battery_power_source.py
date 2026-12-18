"""pvoutput.battery-power selects how PVOutput b1 (battery power) is produced."""

import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from sigenergy2mqtt.common import BatteryPowerSource, ConsumptionSource, StatusField
from sigenergy2mqtt.config import _promote_cli_to_env, active_config, cli, const
from sigenergy2mqtt.config.models.pvoutput import PvOutputConfig
from sigenergy2mqtt.config.settings import Settings
from sigenergy2mqtt.pvoutput import get_pvoutput_services
from sigenergy2mqtt.pvoutput.service_topics import Calculation
from sigenergy2mqtt.pvoutput.topic import Topic
from sigenergy2mqtt.sensors.plant.read_only import (
    BatteryPower,
    ESSTotalChargedEnergy,
    ESSTotalDischargedEnergy,
)

# --------------------------------------------------------------------------- config


def test_default_is_lifetime():
    assert PvOutputConfig().battery_power == BatteryPowerSource.LIFETIME


def test_instantaneous_accepted_from_yaml_alias():
    assert PvOutputConfig(**{"battery-power": "instantaneous"}).battery_power == BatteryPowerSource.INSTANTANEOUS


def test_validator_accepts_enum_and_rejects_invalid():
    assert PvOutputConfig.validate_battery_power(BatteryPowerSource.LIFETIME) == BatteryPowerSource.LIFETIME
    with pytest.raises(ValueError, match="pvoutput.battery-power must be one of: lifetime, instantaneous"):
        PvOutputConfig.validate_battery_power("average")


def test_invalid_value_rejected_by_model():
    with pytest.raises(ValueError, match="pvoutput.battery-power must be one of"):
        PvOutputConfig(**{"battery-power": "bogus"})


def test_cli_accepts_choices():
    assert const.SIGENERGY2MQTT_PVOUTPUT_BATTERY_POWER == "SIGENERGY2MQTT_PVOUTPUT_BATTERY_POWER"
    parser = cli.get_parser()
    args = parser.parse_args(["--pvoutput-battery-power", "instantaneous"])
    assert getattr(args, const.SIGENERGY2MQTT_PVOUTPUT_BATTERY_POWER) == "instantaneous"
    with pytest.raises(SystemExit):
        parser.parse_args(["--pvoutput-battery-power", "bogus"])


@pytest.mark.parametrize("use_cli", [False, True], ids=["env", "cli"])
def test_battery_power_override_wins_over_yaml(monkeypatch, tmp_path, use_cli):
    config_file = tmp_path / "config.yaml"
    config_file.write_text("pvoutput:\n  battery-power: lifetime\n")
    monkeypatch.setenv(const.SIGENERGY2MQTT_CONFIG, str(config_file))
    monkeypatch.delenv(const.SIGENERGY2MQTT_PVOUTPUT_BATTERY_POWER, raising=False)
    assert Settings().pvoutput.battery_power == BatteryPowerSource.LIFETIME

    if use_cli:
        _promote_cli_to_env(cli.get_parser().parse_args(["--pvoutput-battery-power", "instantaneous"]))
    else:
        monkeypatch.setenv(const.SIGENERGY2MQTT_PVOUTPUT_BATTERY_POWER, "instantaneous")
    assert Settings().pvoutput.battery_power == BatteryPowerSource.INSTANTANEOUS


# --------------------------------------------------------------------------- wiring


def _sensor(cls, name, publishable=True):
    sensor = MagicMock(spec=cls)
    sensor.publishable = publishable
    sensor.scan_interval = 60
    sensor.state_topic = f"state/{name}"
    sensor.raw_state_topic = f"raw/{name}"
    sensor.gain = None
    sensor.unit = "kWh" if cls is not BatteryPower else "W"
    sensor.publish_raw = False
    return sensor


def _plant(index: int):
    plant = MagicMock()
    plant.name = f"Plant {index}"
    plant.plant_index = index
    plant.power_phases = None
    sensors = {
        "charged": _sensor(ESSTotalChargedEnergy, f"charged{index}"),
        "discharged": _sensor(ESSTotalDischargedEnergy, f"discharged{index}"),
        "power": _sensor(BatteryPower, f"power{index}"),
    }
    for s in sensors.values():
        s.gain = 1000.0 if s is not sensors["power"] else None
    plant.get_all_sensors.return_value = sensors
    return plant, sensors


def _status(mode, consumption=None, plants=1):
    built = [_plant(i) for i in range(plants)]
    configs = [SimpleNamespace(devices=[p for p, _ in built])]
    with (
        patch.object(active_config.pvoutput, "enabled", True),
        patch.object(active_config.pvoutput, "battery_power", mode),
        patch.object(active_config.pvoutput, "consumption", consumption),
    ):
        status = get_pvoutput_services(configs)[0]
        calc = status._service_topics[StatusField.BATTERY_POWER].calculation
    return status, [s for _, s in built], calc


def _topics(status, field):
    return {t.topic for t in status._service_topics[field].values()}


def test_lifetime_wiring_uses_energy_topics_only():
    status, sensors, calc = _status(BatteryPowerSource.LIFETIME)
    assert _topics(status, StatusField.BATTERY_POWER) == {"raw/charged0", "raw/discharged0"}
    assert sensors[0]["power"].publish_raw is False
    assert calc == Calculation.SUM | Calculation.DIFFERENCE | Calculation.CONVERT_TO_WATTS


def test_instantaneous_wiring_uses_battery_power_only():
    status, sensors, calc = _status(BatteryPowerSource.INSTANTANEOUS)
    assert _topics(status, StatusField.BATTERY_POWER) == {"raw/power0"}
    assert sensors[0]["power"].publish_raw is True
    assert calc == Calculation.SUM
    assert _topics(status, StatusField.BATTERY_CHARGED) == {"raw/charged0"}
    assert _topics(status, StatusField.BATTERY_DISCHARGED) == {"raw/discharged0"}


def test_instantaneous_keeps_net_of_battery_consumption_power_topics():
    status, _, _ = _status(BatteryPowerSource.INSTANTANEOUS, consumption=ConsumptionSource.NET_OF_BATTERY)
    assert {"raw/charged0", "raw/discharged0"} <= _topics(status, StatusField.CONSUMPTION_POWER)


# --------------------------------------------------------------------------- payload


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("powers", "expected"),
    [([1500.0, -400.0], 1100.0), ([-800.0], -800.0), ([0.0], 0.0)],
)
async def test_instantaneous_payload_sums_plants_keeping_negative_and_zero(powers, expected):
    status, _, _ = _status(BatteryPowerSource.INSTANTANEOUS, plants=len(powers))
    b1 = status._service_topics[StatusField.BATTERY_POWER]
    with patch("sigenergy2mqtt.pvoutput.service.PVOutputSettings.donator", True):
        for i, power in enumerate(powers):
            await b1.handle_update(None, MagicMock(), power, f"raw/power{i}", MagicMock())
        payload, _ = status._create_payload(time.localtime())
    assert payload[StatusField.BATTERY_POWER.value] == pytest.approx(expected)


@pytest.mark.asyncio
async def test_unchanged_battery_power_stays_in_payload_until_next_repeat():
    status, _, _ = _status(BatteryPowerSource.INSTANTANEOUS)
    b1 = status._service_topics[StatusField.BATTERY_POWER]
    await b1.handle_update(None, MagicMock(), 0.0, "raw/power0", MagicMock())
    published_at = time.mktime(b1["raw/power0"].timestamp)

    with (
        patch.object(active_config, "repeated_state_publish_interval", 310),
        patch.object(active_config.pvoutput, "started", published_at - 120),
        patch("sigenergy2mqtt.pvoutput.service.PVOutputSettings.donator", True),
    ):
        payload, _ = status._create_payload(time.localtime(published_at + 310))
        assert payload[StatusField.BATTERY_POWER.value] == 0.0

        payload, _ = status._create_payload(time.localtime(published_at + 371))
        assert StatusField.BATTERY_POWER.value not in payload


def _age(topic, seconds):
    topic.timestamp = time.localtime(time.time() - seconds)


@pytest.mark.asyncio
async def test_stale_plant_excluded_from_instantaneous_sum():
    status, _, _ = _status(BatteryPowerSource.INSTANTANEOUS, plants=2)
    b1 = status._service_topics[StatusField.BATTERY_POWER]
    await b1.handle_update(None, MagicMock(), 1500.0, "raw/power0", MagicMock())
    await b1.handle_update(None, MagicMock(), 700.0, "raw/power1", MagicMock())
    _age(b1["raw/power1"], 3600)
    with (
        patch.object(active_config, "repeated_state_publish_interval", 60),
        patch.object(active_config.pvoutput, "started", time.time() - 7200),
        patch("sigenergy2mqtt.pvoutput.service.PVOutputSettings.donator", True),
    ):
        payload, _ = status._create_payload(time.localtime())
    assert payload[StatusField.BATTERY_POWER.value] == pytest.approx(1500.0)


@pytest.mark.asyncio
async def test_disabled_repeats_do_not_age_out_instantaneous_battery_power():
    status, _, _ = _status(BatteryPowerSource.INSTANTANEOUS)
    b1 = status._service_topics[StatusField.BATTERY_POWER]
    await b1.handle_update(None, MagicMock(), 900.0, "raw/power0", MagicMock())
    _age(b1["raw/power0"], 3600)
    with (
        patch.object(active_config, "repeated_state_publish_interval", -1),
        patch.object(active_config.pvoutput, "started", time.time() - 7200),
        patch("sigenergy2mqtt.pvoutput.service.PVOutputSettings.donator", True),
    ):
        payload, _ = status._create_payload(time.localtime())
    assert payload[StatusField.BATTERY_POWER.value] == pytest.approx(900.0)


def test_repeat_allowance_does_not_apply_to_lifetime_battery_power():
    lifetime, _, _ = _status(BatteryPowerSource.LIFETIME)
    instantaneous, _, _ = _status(BatteryPowerSource.INSTANTANEOUS)
    assert lifetime._service_topics[StatusField.BATTERY_POWER]._is_instantaneous_battery_power() is False
    assert instantaneous._service_topics[StatusField.BATTERY_POWER]._is_instantaneous_battery_power() is True


@pytest.mark.asyncio
async def test_sample_accepted_by_gate_is_not_dropped_by_the_sum_at_the_boundary():
    status, _, _ = _status(BatteryPowerSource.INSTANTANEOUS)
    b1 = status._service_topics[StatusField.BATTERY_POWER]
    await b1.handle_update(None, MagicMock(), 800.0, "raw/power0", MagicMock())
    _age(b1["raw/power0"], 125)  # the wall clock is now 125s after the sample...
    published_at = time.mktime(b1["raw/power0"].timestamp)
    with (
        patch.object(active_config, "repeated_state_publish_interval", 60),
        patch.object(active_config.pvoutput, "started", published_at - 7200),
        patch("sigenergy2mqtt.pvoutput.service.PVOutputSettings.donator", True),
    ):
        # ...but the payload clock is exactly at the limit (scan 60 + repeat 60), so the gate accepts the sample
        payload, _ = status._create_payload(time.localtime(published_at + 120))
    assert payload[StatusField.BATTERY_POWER.value] == pytest.approx(800.0)


@pytest.mark.asyncio
async def test_direct_topic_without_scan_interval_uses_upload_interval_in_the_sum():
    status, _, _ = _status(BatteryPowerSource.INSTANTANEOUS)
    b1 = status._service_topics[StatusField.BATTERY_POWER]
    b1.register(Topic("direct/power", scan_interval=None, gain=1.0))
    await b1.handle_update(None, MagicMock(), 600.0, "direct/power", MagicMock())
    _age(b1["direct/power"], 120)  # older than repeat (60) but within upload interval (300) + repeat
    b1.pop("raw/power0", None)
    published_at = time.mktime(b1["direct/power"].timestamp)
    with (
        patch.object(active_config, "repeated_state_publish_interval", 60),
        patch.object(active_config.pvoutput, "started", published_at - 7200),
        patch("sigenergy2mqtt.pvoutput.service.PVOutputSettings.donator", True),
    ):
        payload, _ = status._create_payload(time.localtime(published_at + 120))
    assert payload[StatusField.BATTERY_POWER.value] == pytest.approx(600.0)
