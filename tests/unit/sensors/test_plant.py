import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sigenergy2mqtt.common import ConsumptionMethod
from sigenergy2mqtt.config import Config, _swap_active_config
from sigenergy2mqtt.sensors.base import AvailabilityMixin, DiscoveryKeys, Sensor
from sigenergy2mqtt.sensors.base.sanity_check import SanityCheckException
from sigenergy2mqtt.sensors.plant.derived import PlantConsumedPower
from sigenergy2mqtt.sensors.plant.read_only import EMSWorkMode, SystemTimeZone
from sigenergy2mqtt.sensors.plant.read_write import (
    ActivePowerFixedAdjustmentTargetValue,
    ActivePowerPercentageAdjustmentTargetValue,
    IndependentPhasePowerControl,
    MaxChargingLimit,
    PlantStatus,
    QSAdjustmentTargetValue,
    ReactivePowerFixedAdjustmentTargetValue,
    RemoteEMSControlMode,
)


@pytest.fixture(autouse=True)
def clear_sensor_registry():
    with patch.dict(Sensor._used_unique_ids, clear=True), patch.dict(Sensor._used_object_ids, clear=True):
        yield


@pytest.fixture
def mock_config():
    cfg = Config()
    cfg.home_assistant.entity_id_prefix = "sigen"
    cfg.home_assistant.unique_id_prefix = "sigen"
    cfg.home_assistant.discovery_prefix = "homeassistant"
    cfg.home_assistant.enabled = True
    cfg.home_assistant.use_simplified_topics = False
    cfg.home_assistant.edit_percentage_with_box = False
    cfg.modbus = [MagicMock()]
    cfg.modbus[0].scan_interval.high = 10
    cfg.modbus[0].scan_interval.realtime = 5
    cfg.modbus[0].scan_interval.low = 600
    cfg.modbus[0].scan_interval.medium = 60

    with _swap_active_config(cfg):
        yield cfg


class TestPlantReadOnly:
    def test_system_time_zone(self, mock_config):
        sensor = SystemTimeZone(plant_index=0)
        # Test state2raw
        assert sensor.state2raw("UTC+10:00") == 600
        assert sensor.state2raw("UTC-05:00") == -300

        # Test get_state (mocking super)
        with patch("sigenergy2mqtt.sensors.base.ReadOnlySensor.get_state", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = 600
            assert asyncio.run(sensor.get_state()) == "UTC+10:00"

    @pytest.mark.asyncio
    async def test_ems_work_mode(self, mock_config):
        sensor = EMSWorkMode(plant_index=0)
        with patch("sigenergy2mqtt.sensors.base.ReadOnlySensor.get_state", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = 1
            assert await sensor.get_state() == "Sigen AI"
            mock_get.return_value = 9
            assert await sensor.get_state() == "Time-Based Control"


class TestPlantReadWrite:
    def test_plant_status(self, mock_config):
        sensor = PlantStatus(plant_index=0)
        sensor.configure_mqtt_topics("test_device")
        attrs = sensor.get_attributes()
        assert "comment" in attrs
        assert "0:Stop 1:Start" in attrs["comment"]

    def test_active_power_adjustment(self, mock_config):
        availability = MagicMock(spec=AvailabilityMixin)
        remote_ems_mode = MagicMock(spec=RemoteEMSControlMode)
        sensor = ActivePowerFixedAdjustmentTargetValue(plant_index=0, remote_ems=availability, remote_ems_mode=remote_ems_mode)
        assert sensor["unit_of_measurement"] == "kW"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "sensor_cls",
        [
            ActivePowerFixedAdjustmentTargetValue,
            ReactivePowerFixedAdjustmentTargetValue,
            ActivePowerPercentageAdjustmentTargetValue,
            QSAdjustmentTargetValue,
        ],
    )
    async def test_adjustment_target_values_coverage(self, mock_config, sensor_cls, caplog):
        availability = MagicMock(spec=AvailabilityMixin)
        availability.get.return_value = "test_device/state"
        availability.publish_raw = False
        remote_ems_mode = MagicMock(spec=RemoteEMSControlMode)
        remote_ems_mode.name = "Remote EMS Mode"
        remote_ems_mode.is_pcs_remote_control_mode_topic = "test_device/is_pcs_remote_control_mode"
        
        sensor = sensor_cls(plant_index=0, remote_ems=availability, remote_ems_mode=remote_ems_mode)
        sensor.configure_mqtt_topics("test_device")
        
        # Test get_attributes (lines 93-95, 141-143, 188-190, 235-237)
        attrs = sensor.get_attributes()
        assert "comment" in attrs
        assert "PCS Remote Control Mode" in attrs["comment"]
        
        # Refused when the EMS is in any mode other than PCS Remote Control Mode (raw 0)
        for mode in (1, 2, 3, 4, 5, 6, 8):
            remote_ems_mode.effective_mode = mode
            caplog.clear()
            result = await sensor.value_is_valid(MagicMock(), 50)
            assert result is False, f"mode={mode}"
            assert "is not in PCS Remote Control Mode" in caplog.text

        # Accepted in PCS Remote Control Mode (raw 0), or when the mode has not been read yet
        with patch("sigenergy2mqtt.sensors.base.NumericSensor.value_is_valid", return_value=True):
            for mode in (0, "0", None):
                remote_ems_mode.effective_mode = mode
                result = await sensor.value_is_valid(MagicMock(), 50)
                assert result is True, f"mode={mode!r}"

            # Mode check is skipped entirely when ems_mode_check is disabled
            mock_config.ems_mode_check = False
            remote_ems_mode.effective_mode = 2
            result = await sensor.value_is_valid(MagicMock(), 50)
            assert result is True

    @pytest.mark.asyncio
    async def test_remote_ems_control_mode_write_updates_effective_mode(self, mock_config):
        availability = MagicMock(spec=AvailabilityMixin)
        sensor = RemoteEMSControlMode(plant_index=0, remote_ems=availability)
        sensor.set_latest_state(2)
        assert sensor.effective_mode == 2

        with patch("sigenergy2mqtt.sensors.base.SelectSensor._write_value", new=AsyncMock(return_value=True)):
            assert await sensor._write_value(MagicMock(), MagicMock(), 0, "topic", MagicMock()) is True
        assert sensor.effective_mode == 0
        assert sensor.latest_raw_state == 2  # state history is not altered by the write

        with patch("sigenergy2mqtt.sensors.base.SelectSensor._write_value", new=AsyncMock(return_value=False)):
            assert await sensor._write_value(MagicMock(), MagicMock(), 1, "topic", MagicMock()) is False
        assert sensor.effective_mode == 0

        # A subsequent successful read takes precedence over the written mode, even if the clock has gone backwards
        with patch("sigenergy2mqtt.sensors.base.sensor.time.time", return_value=time.time() - 3600):
            sensor.mark_successful_read()
            sensor.set_latest_state(3)
        assert sensor.effective_mode == 3

    @pytest.mark.asyncio
    async def test_remote_ems_control_mode_written_mode_survives_rejected_read(self, mock_config):
        mock_config.repeated_state_publish_interval = -1
        availability = MagicMock(spec=AvailabilityMixin)
        sensor = RemoteEMSControlMode(plant_index=0, remote_ems=availability)
        sensor.mark_successful_read()
        sensor.set_latest_state(2)

        with patch("sigenergy2mqtt.sensors.base.SelectSensor._write_value", new=AsyncMock(return_value=True)):
            assert await sensor._write_value(MagicMock(), MagicMock(), 0, "topic", MagicMock()) is True
        assert sensor.effective_mode == 0

        # A read rejected by the sanity check does not discard the written mode
        sensor.mark_successful_read()
        with pytest.raises(SanityCheckException):
            sensor.set_latest_state(65535)
        assert sensor.latest_raw_state == 2
        assert sensor.effective_mode == 0

        # An accepted read expires it, even a repeated read whose publication is suppressed
        sensor.mark_successful_read()
        assert sensor.set_latest_state(2) is False
        assert sensor.effective_mode == 2

    @pytest.mark.asyncio
    async def test_remote_ems_control_mode_write_before_first_read(self, mock_config):
        mock_config.repeated_state_publish_interval = -1
        availability = MagicMock(spec=AvailabilityMixin)
        sensor = RemoteEMSControlMode(plant_index=0, remote_ems=availability)
        assert sensor.effective_mode is None

        with patch("sigenergy2mqtt.sensors.base.SelectSensor._write_value", new=AsyncMock(return_value=True)):
            assert await sensor._write_value(MagicMock(), MagicMock(), 2, "topic", MagicMock()) is True
        assert sensor.effective_mode == 2
        assert sensor.latest_raw_state is None

        target = ActivePowerFixedAdjustmentTargetValue(plant_index=0, remote_ems=availability, remote_ems_mode=sensor)
        assert await target.value_is_valid(MagicMock(), 50) is False

        # The first actual read of the same mode is still published (not suppressed as a repeat)
        assert sensor.set_latest_state(2) is True

    def test_max_charging_limit_configure_topics_without_remote_ems_mode(self, mock_config):
        mock_config.ems_mode_check = True
        remote_ems = MagicMock(spec=AvailabilityMixin)
        remote_ems.get.return_value = "sigenergy2mqtt/remote_ems/state"

        sensor = MaxChargingLimit(plant_index=0, remote_ems=remote_ems, remote_ems_mode=None, rated_charging_power=12.0)
        sensor.configure_mqtt_topics("test_device")

        availability = sensor[DiscoveryKeys.AVAILABILITY]
        assert isinstance(availability, list)
        topics = [item.get("topic") for item in availability]
        assert remote_ems.get.return_value in topics
        assert all("is_charging" not in str(topic) for topic in topics if topic)

    def test_max_charging_limit_configure_topics_with_remote_ems_mode_adds_mode_topic(self, mock_config):
        mock_config.ems_mode_check = True
        remote_ems = MagicMock(spec=AvailabilityMixin)
        remote_ems.get.return_value = "sigenergy2mqtt/remote_ems/state"
        remote_ems_mode = MagicMock()
        remote_ems_mode.is_charging_mode_topic = "sigenergy2mqtt/remote_ems/mode/is_charging"

        sensor = MaxChargingLimit(plant_index=0, remote_ems=remote_ems, remote_ems_mode=remote_ems_mode, rated_charging_power=12.0)
        sensor.configure_mqtt_topics("test_device")

        availability = sensor[DiscoveryKeys.AVAILABILITY]
        assert isinstance(availability, list)
        topics = [item["topic"] for item in availability]
        assert remote_ems.get.return_value in topics
        assert remote_ems_mode.is_charging_mode_topic in topics

    def test_max_charging_limit_no_mode_topic_when_ems_mode_check_disabled(self, mock_config):
        mock_config.ems_mode_check = False
        remote_ems = MagicMock(spec=AvailabilityMixin)
        remote_ems.get.return_value = "sigenergy2mqtt/remote_ems/state"
        remote_ems_mode = MagicMock()
        remote_ems_mode.is_charging_mode_topic = "sigenergy2mqtt/remote_ems/mode/is_charging"

        sensor = MaxChargingLimit(plant_index=0, remote_ems=remote_ems, remote_ems_mode=remote_ems_mode, rated_charging_power=12.0)
        sensor.configure_mqtt_topics("test_device")

        availability = sensor[DiscoveryKeys.AVAILABILITY]
        topics = [item["topic"] for item in availability]
        assert remote_ems.get.return_value in topics
        assert remote_ems_mode.is_charging_mode_topic not in topics

    def test_max_charging_limit_no_mode_topic_when_home_assistant_disabled(self, mock_config):
        mock_config.ems_mode_check = True
        mock_config.home_assistant.enabled = False
        remote_ems = MagicMock(spec=AvailabilityMixin)
        remote_ems.get.return_value = "sigenergy2mqtt/remote_ems/state"
        remote_ems_mode = MagicMock()
        remote_ems_mode.is_charging_mode_topic = "sigenergy2mqtt/remote_ems/mode/is_charging"

        sensor = MaxChargingLimit(plant_index=0, remote_ems=remote_ems, remote_ems_mode=remote_ems_mode, rated_charging_power=12.0)
        sensor.configure_mqtt_topics("test_device")

        with pytest.raises(KeyError):
            _ = sensor[DiscoveryKeys.AVAILABILITY]


class TestPlantDerived:
    @pytest.mark.asyncio
    async def test_plant_consumed_power(self, mock_config):
        sensor = PlantConsumedPower(plant_index=0, method=ConsumptionMethod.CALCULATED)
        sensor.configure_mqtt_topics("test_device")

        # Mock some source updates
        # source names are from the class itself: "battery", "grid", "pv"
        sensor._update_source("pv", 5000)
        sensor._update_source("battery", -1000)  # Discharging (it negates it internally)
        sensor._update_source("grid", 500)  # Importing

        sensor._set_latest_consumption()
        # Battery charging is positive, discharging is negative.
        # In CALCULATED: battery has negate=True.
        # grid has negate=False.
        # pv has negate=False.
        # battery.state = (-(-1000) if negate else -1000) * gain = 1000 * 1 = 1000
        # grid.state = 500 * 1 = 500
        # pv.state = 5000 * 1 = 5000
        # total = 5000 + 1000 + 500 = 6500.
        # Wait, the comment says: "PV Power + GridSensorActivePower - BatteryPower"
        # Let's re-read the code logic in _set_latest_consumption and _update_source.
        # _update_source: self._sources[source].state = (-value if self._sources[source].negate else value) * self._sources[source].gain
        # If battery power is discharging, it's negative (e.g., -1000).
        # Battery source has negate=True.
        # battery.state = (-(-1000)) * 1 = 1000.
        # If grid is importing, it's positive (e.g., 500).
        # Grid source has negate=False.
        # grid.state = 500 * 1 = 500.
        # If pv is producing, it's positive (e.g., 5000).
        # pv source has negate=False.
        # pv.state = 5000 * 1 = 5000.
        # sum = 5000 + 1000 + 500 = 6500.
        # This makes sense: 6500 is total consumption if PV is 5000, battery is supplying 1000, and grid is supplying 500.

        assert sensor._states[-1][1] == 6500

        # Test attributes
        attrs = sensor.get_attributes()
        assert "source" in attrs
        assert "TotalPVPower" in attrs["source"]

    @pytest.mark.asyncio
    async def test_remote_ems_control_mode_publish(self, mock_config):
        mock_config.ems_mode_check = True
        remote_ems = MagicMock(spec=AvailabilityMixin)
        remote_ems.get.return_value = "some/topic"
        remote_ems.latest_raw_state = 1
        sensor = RemoteEMSControlMode(plant_index=0, remote_ems=remote_ems)
        sensor.configure_mqtt_topics("test_device")

        mqtt_client = MagicMock()

        # Test Charging Case (mode 3)
        sensor.set_latest_state(3)
        await sensor.publish(mqtt_client, MagicMock(), republish=True)
        mqtt_client.publish.assert_any_call(sensor.is_charging_mode_topic, "1", 0, False)
        mqtt_client.publish.assert_any_call(sensor.is_discharging_mode_topic, "0", 0, False)
        mqtt_client.publish.assert_any_call(sensor.is_charging_discharging_topic, "1", 0, False)

        # Test Discharging Case (mode 5)
        sensor.set_latest_state(5)
        await sensor.publish(mqtt_client, MagicMock(), republish=True)
        mqtt_client.publish.assert_any_call(sensor.is_charging_mode_topic, "0", 0, False)
        mqtt_client.publish.assert_any_call(sensor.is_discharging_mode_topic, "1", 0, False)

    def test_independent_phase_power_control_publishable(self, mock_config):
        # Output type 2 = L1/L2/L3/N
        sensor_ok = IndependentPhasePowerControl(plant_index=0, output_type=2)
        assert sensor_ok.publishable is True

        # Other output type
        sensor_no = IndependentPhasePowerControl(plant_index=0, output_type=1)
        assert sensor_no.publishable is False
