"""Lifetime counter (DIFFERENCE) topics allow for repeat-publish spacing when checking freshness."""

import time
from unittest.mock import MagicMock, patch

import pytest

from sigenergy2mqtt.common import StatusField
from sigenergy2mqtt.config import active_config
from sigenergy2mqtt.pvoutput.service import Service
from sigenergy2mqtt.pvoutput.service_topics import Calculation, ServiceTopics
from sigenergy2mqtt.pvoutput.status import PVOutputStatusService
from sigenergy2mqtt.pvoutput.topic import Topic

NOW = time.mktime((2024, 6, 1, 12, 0, 0, 0, 0, -1))
LIFETIME = Calculation.SUM | Calculation.DIFFERENCE | Calculation.CONVERT_TO_WATTS


def _group(calc, age):
    service = MagicMock(spec=Service)
    service.unique_id = "test_service"
    group = ServiceTopics(service, True, value_key=StatusField.CONSUMPTION_POWER, calc=calc)
    group["t/1"] = Topic("t/1", scan_interval=60, gain=1.0, state=10.0, timestamp=time.localtime(NOW - age))
    return group


def _is_updating(calc, age, repeat):
    with (
        patch.object(active_config, "repeated_state_publish_interval", repeat),
        patch.object(active_config.pvoutput, "started", NOW - 7200),
    ):
        return _group(calc, age).check_is_updating(5, time.localtime(NOW))


@pytest.mark.parametrize(("age", "expected"), [(300, True), (370, True), (371, False)])
def test_lifetime_counter_allows_scan_plus_repeat_interval(age, expected):
    assert _is_updating(LIFETIME, age, repeat=310) is expected


def test_non_lifetime_topic_keeps_the_scan_interval_limit():
    assert _is_updating(Calculation.SUM, 300, repeat=310) is False


def test_lifetime_counter_keeps_the_scan_interval_limit_when_repeats_are_disabled():
    assert _is_updating(LIFETIME, 61, repeat=-1) is False
    assert _is_updating(LIFETIME, 60, repeat=-1) is True


def test_flat_imported_counter_reports_zero_consumption_power_between_repeats():
    published = time.localtime(NOW - 300)  # unchanged, so not re-published since the previous upload
    topic = Topic("raw/imported", scan_interval=60, gain=1000.0, state=10.5, timestamp=published)
    topic.previous_state = 10.5
    topic.previous_timestamp = published
    status = PVOutputStatusService({StatusField.CONSUMPTION_POWER: [topic]}, {})
    v4 = status._service_topics[StatusField.CONSUMPTION_POWER]
    v4.enabled = True
    v4["raw/imported"] = topic
    with (
        patch.object(active_config, "repeated_state_publish_interval", 310),
        patch.object(active_config.pvoutput, "started", NOW - 7200),
    ):
        payload, _ = status._create_payload(time.localtime(NOW))
    assert payload[StatusField.CONSUMPTION_POWER.value] == 0
