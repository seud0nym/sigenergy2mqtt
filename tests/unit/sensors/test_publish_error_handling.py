"""Sensor.publish error handling for failures that are not Modbus exceptions."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sigenergy2mqtt.sensors.base.sanity_check import SanityCheckException
from sigenergy2mqtt.sensors.plant.read_only import PlantPVPower


def _sensor() -> PlantPVPower:
    sensor = PlantPVPower(0)
    sensor.configure_mqtt_topics("dev")
    return sensor


@pytest.mark.asyncio
async def test_sanity_check_failure_without_transport_is_counted_not_raised():
    sensor = _sensor()
    sensor._attempt_publish = AsyncMock(side_effect=SanityCheckException("out of range"))

    with patch("sigenergy2mqtt.sensors.base.sensor.active_config.sanity_check_failures_increment", True, create=True):
        assert await sensor.publish(MagicMock(), None) is False

    assert sensor._failures == 1


@pytest.mark.asyncio
async def test_oserror_with_connected_transport_is_counted_as_a_failure():
    sensor = _sensor()
    sensor._attempt_publish = AsyncMock(side_effect=ConnectionResetError("reset"))
    transport = MagicMock()
    transport.connected = True
    transport.outage = None

    assert await sensor.publish(MagicMock(), transport) is False
    assert sensor._failures == 1


@pytest.mark.asyncio
async def test_oserror_with_disconnected_transport_is_raised_for_the_poller_to_reconnect():
    sensor = _sensor()
    sensor._attempt_publish = AsyncMock(side_effect=ConnectionResetError("reset"))
    transport = MagicMock()
    transport.connected = False
    transport.outage = None

    with pytest.raises(ConnectionResetError):
        await sensor.publish(MagicMock(), transport)
    assert sensor._failures == 0


@pytest.mark.asyncio
async def test_timeout_is_left_to_the_caller():
    sensor = _sensor()
    sensor._attempt_publish = AsyncMock(side_effect=TimeoutError("slow"))
    transport = MagicMock()
    transport.connected = True

    with pytest.raises(TimeoutError):
        await sensor.publish(MagicMock(), transport)
    assert sensor._failures == 0


def test_sanity_check_failures_increment_defaults_to_true():
    from sigenergy2mqtt.config import Config

    assert Config().sanity_check_failures_increment is True


@pytest.mark.asyncio
async def test_repeated_sanity_check_failures_disable_publishing_until_restart():
    """With the default sanity_check_failures_increment=True, sanity check failures put the sensor in error (#374)."""
    sensor = _sensor()
    sensor._attempt_publish = AsyncMock(side_effect=SanityCheckException("out of range"))
    mqtt_client = MagicMock()

    with patch("sigenergy2mqtt.sensors.base.sensor.active_config.sanity_check_failures_increment", True, create=True):
        for _ in range(sensor._max_failures - 1):
            assert await sensor.publish(mqtt_client, None) is False
        assert sensor.sanity_check_failing is True
        assert sensor._should_attempt_publish() is True

        assert await sensor.publish(mqtt_client, None) is False

    assert sensor._failures == sensor._max_failures
    assert sensor._next_retry is None  # until restart
    assert sensor.sanity_check_failing is True  # so the monitor does not report degraded health
    assert sensor._should_attempt_publish() is False
    calls = sensor._attempt_publish.await_count
    assert await sensor.publish(mqtt_client, None) is False
    assert sensor._attempt_publish.await_count == calls


@pytest.mark.asyncio
async def test_sanity_check_failures_do_not_disable_when_increment_is_false():
    sensor = _sensor()
    sensor._attempt_publish = AsyncMock(side_effect=SanityCheckException("out of range"))

    with patch("sigenergy2mqtt.sensors.base.sensor.active_config.sanity_check_failures_increment", False, create=True):
        for _ in range(sensor._max_failures * 2):
            assert await sensor.publish(MagicMock(), None) is False

    assert sensor._failures == 0
    assert sensor.sanity_check_failing is True
    assert sensor._should_attempt_publish() is True


@pytest.mark.asyncio
async def test_other_failure_clears_sanity_check_failing():
    sensor = _sensor()
    sensor._attempt_publish = AsyncMock(side_effect=SanityCheckException("out of range"))
    await sensor.publish(MagicMock(), None)
    assert sensor.sanity_check_failing is True

    sensor._attempt_publish = AsyncMock(side_effect=ConnectionResetError("reset"))
    transport = MagicMock()
    transport.connected = True
    transport.outage = None
    await sensor.publish(MagicMock(), transport)
    assert sensor.sanity_check_failing is False


@pytest.mark.asyncio
async def test_sanity_check_failure_count_resets_on_valid_state():
    sensor = _sensor()
    sensor._attempt_publish = AsyncMock(side_effect=SanityCheckException("out of range"))
    with patch("sigenergy2mqtt.sensors.base.sensor.active_config.sanity_check_failures_increment", True, create=True):
        for _ in range(sensor._max_failures - 1):
            await sensor.publish(MagicMock(), None)
    assert sensor._sanity_check_failures == sensor._max_failures - 1
    assert sensor._failures == sensor._max_failures - 1

    del sensor._attempt_publish  # use the real implementation
    sensor.get_state = AsyncMock(return_value=1.0)
    sensor._publish_message = MagicMock(return_value=True)
    await sensor.publish(MagicMock(), None)
    assert sensor._sanity_check_failures == 0
    assert sensor._failures == 0
    assert sensor.sanity_check_failing is False


def test_failed_read_without_exception_clears_sanity_check_failing():
    """A timeout after a sanity check failure must not keep the topic hidden from health checks."""
    sensor = _sensor()
    sensor._sanity_check_failures = 3
    assert sensor.sanity_check_failing is True

    sensor.mark_read_failed()
    assert sensor.sanity_check_failing is False
