"""Topic aggregation helpers used by PVOutput services.

This module defines calculation modes and mutable topic collections that
aggregate MQTT samples into PVOutput payload fields.
"""

import json
import logging
import math
import time
from datetime import timedelta
from enum import Flag, auto
from typing import Any, cast

import paho.mqtt.client as mqtt

from sigenergy2mqtt.common.output_field import OutputField
from sigenergy2mqtt.common.status_field import StatusField
from sigenergy2mqtt.config import active_config
from sigenergy2mqtt.mqtt import MqttHandler
from sigenergy2mqtt.persistence import Category, state_store

from .service import Service
from .topic import Topic

logger = logging.getLogger(__name__)

# The service holds its lock across the hourly request for PVOutput system information
# (10s timeout). Waiting for less than that would drop every update that arrives meanwhile.
UPDATE_LOCK_TIMEOUT = 15


class Calculation(Flag):
    """Bitwise flags describing how topic values are aggregated."""

    SUM = auto()
    AVERAGE = auto()  # Excludes zero values
    DIFFERENCE = auto()
    PEAK = auto()
    CONVERT_TO_WATTS = auto()
    L_L_AVG = auto()
    MEAN = auto()  # Includes zero values


class ServiceTopics(dict[str, Topic]):
    """Collection of MQTT topics aggregated into one PVOutput field."""

    def __init__(
        self,
        service: Service,
        enabled: bool,
        value_key: OutputField | StatusField,
        datetime_key: str | None = None,
        calc: Calculation = Calculation.SUM,
        decimals: int = 0,
        negative: bool = False,
        donation: bool = False,
        periods: list["TimePeriodServiceTopics"] | None = None,
        persist: bool = False,
    ):
        """Initialize aggregation behaviour for one PVOutput payload field.

        Args:
            service: Parent PVOutput service owning this topic group.
            enabled: Whether this topic group is active.
            value_key: PVOutput payload key represented by this group.
            datetime_key: Optional companion payload key for timestamps.
            calc: Aggregation strategy flags.
            decimals: Decimal precision for rounded payload values.
            negative: Whether negative values are allowed in payload output.
            donation: Whether this field requires PVOutput donation status.
            periods: Optional child groups for tariff/time-period breakout.
            persist: Whether state should always be persisted to disk.
        """
        super().__init__()
        self._allow_negative = negative
        self._always_persist = persist
        self._bypass_updating_check = Calculation.PEAK in calc
        self._calculation = calc
        self._datetime_key = datetime_key
        self._decimals = decimals
        self._enabled = enabled
        self._last_update_warning: float | None = None
        self._missing_phase_logged = False
        self._name = value_key.name
        self._persistence_key: str | None = None
        self.requires_donation = donation
        self._service = service
        self._value_key = value_key
        self._time_periods = periods or []

    @property
    def calculation(self) -> Calculation:
        """Return active calculation flags for this topic group.

        Args:
            None.
        """
        return self._calculation

    @calculation.setter
    def calculation(self, value: Calculation) -> None:
        """Set calculation flags used to aggregate topic values.

        Args:
            value: New aggregation flags.
        """
        assert isinstance(value, Calculation), "Calculation must be a Calculation enum value"
        self._calculation = value

    @property
    def decimals(self) -> int:
        """Return configured decimal precision for payload rounding.

        Args:
            None.
        """
        return self._decimals

    @decimals.setter
    def decimals(self, value: int) -> None:
        """Set decimal precision for generated payload values.

        Args:
            value: Number of decimal places to keep.
        """
        assert isinstance(value, int), "Decimals must be an integer value"
        self._decimals = value

    @property
    def enabled(self) -> bool:
        """Return whether this topic group participates in uploads.

        Args:
            None.
        """
        return self._enabled

    @enabled.setter
    def enabled(self, value: bool) -> None:
        """Enable or disable this topic group.

        Args:
            value: New enabled state.
        """
        assert isinstance(value, bool), "Enabled must be a boolean value"
        self._enabled = value

    def _average_into(self, payload: dict[str, float | int | str], value_key: OutputField | StatusField, datetime_key: str | None = None, exclude_zero: bool = True) -> bool:
        """Write an averaged value into *payload* when valid data exists.

        Args:
            payload: Payload being assembled.
            value_key: Target payload field for the numeric value.
            datetime_key: Optional payload field for the timestamp.
            exclude_zero: Whether to exclude zero-valued states from the average.
        """
        total, at, count = self.aggregate(exclude_zero=exclude_zero)
        if count > 0 and total is not None and (self._allow_negative or total >= 0.0):
            payload[value_key.value] = round(total / count, self.decimals if self.decimals > 0 else None)
            if datetime_key is not None and at is not None:
                payload[datetime_key] = at
                if active_config.pvoutput.calc_debug_logging:
                    logger.debug(
                        f"{self._service.log_identity} Averaged {self._name}: {total} / {count} = {payload[value_key.value]} into {value_key.value=} ({datetime_key}={at}) {[(v.state, time.strftime('%H:%M', v.timestamp) if v.timestamp else None) for v in self.values()]}"
                    )
            elif active_config.pvoutput.calc_debug_logging:
                logger.debug(
                    f"{self._service.log_identity} Averaged {self._name}: {total} / {count} = {payload[value_key.value]} into {value_key.value=} {[(v.state, time.strftime('%H:%M', v.timestamp) if v.timestamp else None) for v in self.values()]}"
                )
            return True
        else:
            if value_key.value in payload:
                del payload[value_key.value]
                logger.info(f"{self._service.log_identity} Removed '{value_key.value}' from payload because {count=} and {total=} (allow_negative={self._allow_negative})")
            return False

    def _line_to_line_into(
        self,
        payload: dict[str, float | int | str],
        value_key: OutputField | StatusField,
        datetime_key: str | None = None,
        interval_minutes: int | None = None,
        now: time.struct_time | None = None,
    ) -> bool:
        """Write the average line-to-line voltage into *payload*.

        The registered topics carry phase (line-to-neutral) voltages. For phases
        120° apart, the voltage between two lines is ``sqrt(Va² + Vb² + Va·Vb)``;
        the three pairs (AB, BC, CA) are averaged. For a balanced system this
        reduces to ``√3 × V`` (230 V → 398.4 V). When several inverters report
        the same phase, their readings are averaged first.

        If any of the three phases has no current value the field is omitted for
        this upload (and the omission logged once) rather than sending a wrong
        figure. A reading is current when it is positive and, if *interval_minutes*
        is given, was updated recently enough: a phase that has stopped updating
        must not keep contributing its last voltage just because the others are
        fresh. Topic timestamps only advance when MQTT delivers a message, and an
        unchanged value is only re-published every
        ``repeated_state_publish_interval`` seconds, so the allowed age is the
        longest of the upload, scan and repeat intervals plus one scan of slack.
        If unchanged values are never re-published (a negative repeat interval),
        a quiet topic cannot be told from a failed one and age is not checked.

        Args:
            payload: Payload being assembled.
            value_key: Target payload field for the numeric value.
            datetime_key: Optional payload field for the timestamp.
            interval_minutes: Upload interval used to decide whether a reading is current.
            now: Current time for that check (defaults to the present).
        """
        readings: dict[str, list[float]] = {"A": [], "B": [], "C": []}
        at: str | None = None
        now_seconds = time.mktime(now) if now is not None else time.time()
        repeat_interval = active_config.repeated_state_publish_interval
        check_age = interval_minutes is not None and isinstance(repeat_interval, (int, float)) and repeat_interval >= 0
        if self.enabled:
            for topic in self.values():
                if topic.phase in readings and topic.timestamp is not None and topic.state is not None and topic.state > 0.0:
                    if check_age:
                        updated = topic.timestamp if topic.restore_timestamp is None or topic.timestamp > topic.restore_timestamp else topic.restore_timestamp
                        scan_interval = topic.scan_interval or 0
                        if now_seconds - time.mktime(updated) > max(scan_interval, cast(int, interval_minutes) * 60, repeat_interval) + scan_interval:
                            continue  # stale
                    readings[cast(str, topic.phase)].append(topic.state * topic.gain)
                    at = time.strftime("%H:%M", topic.timestamp)
        missing = [phase for phase, values in readings.items() if not values]
        if missing:
            if value_key.value in payload:
                del payload[value_key.value]
            if not self._missing_phase_logged:
                logger.warning(f"{self._service.log_identity} Omitting {self._name} ('{value_key.value}') because phase {'/'.join(missing)} voltage has no current value - line to line average requires all three phases")
                self._missing_phase_logged = True
            return False
        self._missing_phase_logged = False
        va, vb, vc = (sum(values) / len(values) for values in readings.values())
        line_voltages = [math.sqrt(x * x + y * y + x * y) for x, y in ((va, vb), (vb, vc), (vc, va))]
        payload[value_key.value] = round(sum(line_voltages) / 3, self.decimals if self.decimals > 0 else None)
        at_desc = ""
        if datetime_key is not None and at is not None:
            payload[datetime_key] = at
            at_desc = f" ({datetime_key}={at})"
        if active_config.pvoutput.calc_debug_logging:
            logger.debug(
                f"{self._service.log_identity} L-L Averaged {self._name}: phases A={va} B={vb} C={vc} -> lines AB={line_voltages[0]} BC={line_voltages[1]} CA={line_voltages[2]} = {payload[value_key.value]} into {value_key.value=}{at_desc}"
            )
        return True

    def _sum_into(self, payload: dict[str, float | int | str], value_key: OutputField | StatusField, datetime_key: str | None = None, now: float | None = None, interval_seconds: float = 0) -> bool:
        """Write a summed or differential value into *payload*.

        Args:
            payload: Payload being assembled.
            value_key: Target payload field for the numeric value.
            datetime_key: Optional payload field for the timestamp.
            now: Current time in seconds, used to exclude stale instantaneous samples (defaults to the present).
            interval_seconds: Upload interval, the age fallback for topics with no scan interval.
        """
        total, at, count = self.aggregate(exclude_zero=False, now=now, interval_seconds=interval_seconds)
        if count > 0 and total is not None and (self._allow_negative or total >= 0.0):
            payload[value_key.value] = round(total, self.decimals if self.decimals > 0 else None)
            if datetime_key is not None and at is not None:
                payload[datetime_key] = at
                if active_config.pvoutput.calc_debug_logging:
                    logger.debug(
                        f"{self._service.log_identity} Summed {self._name}: {total} into {value_key.value=} ({datetime_key}={at}) {[(v.state, time.strftime('%H:%M', v.timestamp) if v.timestamp else None) for v in self.values()]}"
                    )
            elif active_config.pvoutput.calc_debug_logging:
                logger.debug(
                    f"{self._service.log_identity} Summed {self._name}: {total} into {value_key.value=} {[(v.state, time.strftime('%H:%M', v.timestamp) if v.timestamp else None) for v in self.values()]}"
                )
            return True
        else:
            if value_key.value in payload:
                del payload[value_key.value]
                logger.info(f"{self._service.log_identity} Removed '{value_key.value}' from payload because {count=} and {total=} (allow_negative={self._allow_negative})")
            return False

    def add_to_payload(self, payload: dict[str, float | int | str], interval_minutes: int, now: time.struct_time) -> bool:
        """Add this field's current aggregate to the outbound payload.

        Args:
            payload: Payload being assembled.
            interval_minutes: Expected update interval for staleness checks.
            now: Current timestamp used for staleness checks.
        """
        if self._value_key not in (None, "") and (self._bypass_updating_check or self.check_is_updating(interval_minutes, now)):
            if self.calculation & (Calculation.AVERAGE | Calculation.MEAN):
                return self._average_into(payload, self._value_key, self._datetime_key, exclude_zero=(Calculation.AVERAGE in self.calculation))
            elif Calculation.L_L_AVG in self.calculation:
                return self._line_to_line_into(payload, self._value_key, self._datetime_key, interval_minutes, now)
            else:  # SUM
                return self._sum_into(payload, self._value_key, self._datetime_key, time.mktime(now), interval_minutes * 60)
        else:
            return False

    def aggregate(self, exclude_zero: bool, never_return_none: bool = False, now: float | None = None, interval_seconds: float = 0) -> tuple[float | None, str | None, int]:
        """Aggregate topic states and return total, latest time, and count.

        Args:
            exclude_zero: Whether to ignore zero-valued states.
            never_return_none: Whether to return ``0.0`` instead of ``None``.
            now: Current time in seconds, used to exclude stale instantaneous samples (defaults to the present).
            interval_seconds: Upload interval, the age fallback for topics with no scan interval.
        """
        if not self.enabled:
            return 0.0 if never_return_none else None, None, 0
        if len(self) == 0:
            logger.debug(f"{self._service.log_identity} No {self._name} topics registered, skipping aggregation")
            return 0.0 if never_return_none else None, None, 0
        at: str = "00:00"
        count: int = 0
        total: float = 0.0
        instantaneous = self._is_instantaneous_battery_power()
        now_seconds = now if now is not None else time.time()
        for topic in self.values():
            if instantaneous and self._is_stale_instantaneous(topic, now_seconds, interval_seconds):
                continue  # A plant that has stopped reporting must not keep contributing its last reading
            if topic.timestamp is not None and (not exclude_zero or (topic.state is not None and topic.state > 0.0) or Calculation.DIFFERENCE in self.calculation):
                state: float = topic.state if topic.state is not None and (self._allow_negative or topic.state >= 0.0) else 0.0
                if active_config.pvoutput.calc_debug_logging and state != topic.state:
                    logger.debug(f"{self._service.log_identity} Using {state=} for {self._value_key.name} because {topic.state=} (allow_negative={self._allow_negative})")
                if Calculation.DIFFERENCE in self.calculation:
                    state_was: float | None = topic.previous_state if topic.previous_state is None or self._allow_negative or topic.previous_state >= 0.0 else 0.0
                    time_was: time.struct_time | None = topic.previous_timestamp
                    topic.previous_state = state
                    topic.previous_timestamp = topic.timestamp
                    if active_config.pvoutput.calc_debug_logging and state_was != topic.previous_state:
                        logger.debug(f"{self._service.log_identity} Using {state_was=} for {self._value_key.name} because {topic.previous_state=} (allow_negative={self._allow_negative})")
                    if state_was is not None and time_was is not None and (topic.timestamp.tm_yday == time_was.tm_yday or 0 < (time.mktime(topic.timestamp) - time.mktime(time_was)) < 3600):
                        if active_config.pvoutput.calc_debug_logging:
                            logger.debug(f"{self._service.log_identity} Calculated difference for {self._name}: (current-previous=state) {state}-{state_was}={state - state_was} ({topic.topic})")
                        state -= state_was
                        if Calculation.CONVERT_TO_WATTS in self.calculation:
                            hours = (time.mktime(topic.timestamp) - time.mktime(time_was)) / 3600.0
                            if hours > 0:
                                if active_config.pvoutput.calc_debug_logging:
                                    logger.debug(f"{self._service.log_identity} Converted {self._name}: (energy/hours=power) {state}/{hours:.3f}={state / hours} ({topic.topic})")
                                state /= hours
                            elif active_config.pvoutput.calc_debug_logging:
                                logger.warning(f"{self._service.log_identity} Skipped converting {self._name} energy to power: {hours:.3f} ({topic.topic}) ????")
                    else:
                        continue
                total += state * topic.gain
                if active_config.pvoutput.calc_debug_logging:
                    logger.debug(f"{self._service.log_identity} Applied gain to {self._name}: {state}*{topic.gain}={state * topic.gain} ({topic.topic}) and added to running {total=}")
                at = time.strftime("%H:%M", topic.timestamp)
                count += 1
        if count > 0:
            return total, at, count
        else:
            return 0.0 if never_return_none else None, None, count

    def _is_instantaneous_battery_power(self) -> bool:
        """Return True when this is b1 sourced from instantaneous battery power (not lifetime energy)."""
        return self._value_key == StatusField.BATTERY_POWER and Calculation.DIFFERENCE not in self.calculation

    def _is_stale_instantaneous(self, topic: Topic, now_seconds: float, interval_seconds: float = 0) -> bool:
        """Return True if an instantaneous battery power topic has not been updated within its allowed age.

        Uses the same clock (*now_seconds*) as :meth:`check_is_updating`, so a sample the update gate accepted is not
        then dropped from the sum. A topic with no scan interval (a direct MQTT topic) falls back to
        *interval_seconds* (the upload interval), as :meth:`check_is_updating` does.
        """
        repeat_interval = active_config.repeated_state_publish_interval
        if topic.timestamp is None or not isinstance(repeat_interval, (int, float)) or repeat_interval < 0:
            return False
        if now_seconds - active_config.pvoutput.started < 120:
            return False
        updated = topic.timestamp if topic.restore_timestamp is None or topic.timestamp > topic.restore_timestamp else topic.restore_timestamp
        return now_seconds - time.mktime(updated) > (topic.scan_interval if topic.scan_interval is not None else interval_seconds) + repeat_interval

    def check_is_updating(self, interval_minutes: int, now_struct: time.struct_time) -> bool:
        """Warn when topic updates appear stale for the configured interval.

        Args:
            interval_minutes: Expected update interval for this metric.
            now_struct: Current timestamp used for age calculations.
        """
        if self.enabled:
            now = time.mktime(now_struct)
            if now - active_config.pvoutput.started < 120:
                if active_config.pvoutput.update_debug_logging:
                    logger.debug(f"{self._service.log_identity} Skipping updating check for {self._name} because service just started")
                return True
            interval_seconds = interval_minutes * 60
            repeat_interval = active_config.repeated_state_publish_interval
            min_warning_minutes = max(0, round(repeat_interval / 60))  # zero or positive repeated state publish interval in minutes
            updated = 0
            for topic in self.values():
                scan_interval = topic.scan_interval if topic.scan_interval is not None else interval_seconds
                if topic.timestamp is not None:
                    seconds = int(now - time.mktime(topic.timestamp if topic.restore_timestamp is None or topic.timestamp > topic.restore_timestamp else topic.restore_timestamp))
                    minutes = int(seconds / 60.0)
                    max_age = scan_interval
                    if self._is_instantaneous_battery_power():
                        # Unchanged values are only re-published every repeat interval (on the first scan after
                        # it elapses). If repeats are disabled, a quiet topic cannot be told from a failed one.
                        max_age = scan_interval + repeat_interval if repeat_interval >= 0 else math.inf
                    elif Calculation.DIFFERENCE in self.calculation and repeat_interval >= 0:
                        # A lifetime counter that is not changing (no import while self-sufficient, no generation
                        # at night) is also only re-published every repeat interval. Allow for that so the flat
                        # counter reports 0 rather than being omitted. With repeats disabled, keep the scan limit.
                        max_age = scan_interval + repeat_interval
                    if seconds <= max_age:
                        if active_config.pvoutput.update_debug_logging:
                            logger.debug(f"{self._service.log_identity} Topic {topic.topic} for {self._name} last updated {seconds}s ago ({max_age=}s)")
                        updated += 1
                    elif (self._last_update_warning is None or (now - self._last_update_warning) > 3600) and minutes > min_warning_minutes:
                        logger.warning(f"{self._service.log_identity} Topic {topic.topic} for {self._name} has not been updated for {minutes}m??? ({max_age=}s)")
                        self._last_update_warning = now
                elif not isinstance(self, TimePeriodServiceTopics) and (self._last_update_warning is None or (now - self._last_update_warning) > 3600):
                    logger.warning(f"{self._service.log_identity} Topic {topic.topic} for {self._name} has never been updated??? ({scan_interval=}s)")
                    self._last_update_warning = now
            if updated == 0 and self._last_update_warning != now:
                logger.debug(f"{self._service.log_identity} {self._name} failed updating check (topics {updated=} now={now_struct} {interval_seconds=}): {self}")
            return updated > 0
        else:
            return False

    def register(self, topic: Topic) -> None:
        """Register a topic and immediately restore persisted state.

        Args:
            topic: Topic descriptor to track and restore.
        """
        if self.enabled:
            if topic is None or topic.topic == "" or topic.topic.isspace():
                logger.warning(f"{self._service.log_identity} IGNORED subscription request for empty topic")
            else:
                self[topic.topic] = topic
                logger.debug(f"{self._service.log_identity} Registered {self._name} topic: {topic.topic} ({self.calculation} gain={topic.gain} scan_interval={topic.scan_interval})")
                if self.calculation & (Calculation.DIFFERENCE | Calculation.PEAK) or len(self._time_periods) > 0:
                    self.restore_state(topic)
                if self._time_periods:
                    for child in self._time_periods:
                        child.register(Topic(topic.topic, gain=topic.gain, precision=topic.precision, scan_interval=topic.scan_interval))
        else:
            logger.debug(f"{self._service.log_identity} IGNORED subscription request for '{topic.topic}' because {self._name} uploading is disabled")

    def restore_state(self, topic):
        """Restore persisted topic state from StateStore.

        Args:
            topic: Topic descriptor that determines the persistence key.
        """
        sid = str(self._service.unique_id)
        if sid.startswith("<MagicMock"):
            sid = "mock_service"
        name = str(self._name)
        if name.startswith("<MagicMock"):
            name = "mock_name"

        key = f"{sid}-{name}.state"
        self._persistence_key = key

        content = state_store.load_sync(Category.PVOUTPUT, key, stale_after=timedelta(hours=24))
        if content is not None:
            try:
                saved = json.loads(content, object_hook=Topic.json_decoder)
                if topic.topic in saved:
                    topic = saved[topic.topic]
                    self[topic.topic] = topic
                    logger.debug(
                        f"{self._service.log_identity} Restored {self._name} topic {topic.topic} (gain={topic.gain}) with {topic.state=} at {time.strftime('%H:%M', topic.timestamp) if topic.timestamp else 'None'}"
                    )
            except (json.JSONDecodeError, ValueError) as error:
                logger.warning(f"{self._service.log_identity} Failed to decode persisted state for {key}: {error}")
        else:
            logger.debug(f"{self._service.log_identity} No persisted state found for {key}")

    def reset(self) -> None:
        """Reset all tracked topic states and clear persistence files.

        Args:
            None.
        """
        for topic in self.values():
            topic.state = 0.0
            topic.timestamp = time.localtime()
            topic.previous_state = None
            topic.previous_timestamp = None
        for child in self._time_periods:
            child.reset()
        if self._persistence_key:
            state_store.delete_sync(Category.PVOUTPUT, self._persistence_key)

    def subscribe(self, mqtt_client: mqtt.Client, mqtt_handler: MqttHandler) -> None:
        """Subscribe each registered topic to MQTT updates.

        Args:
            mqtt_client: MQTT client used to create subscriptions.
            mqtt_handler: MQTT handler used to register callbacks.
        """
        for topic in self.keys():
            if self.enabled:
                if topic.startswith("__ha_sensor__:"):
                    logger.debug(f"{self._service.log_identity} Skipping MQTT subscription for Home Assistant Supervisor source {topic} ({self._name})")
                    continue
                result = mqtt_handler.register(mqtt_client, topic, self.handle_update)
                logger.debug(f"{self._service.log_identity} Subscribed to topic {topic} to record {self._name} ({result=})")
            else:
                logger.debug(f"{self._service.log_identity} Not subscribing to topic {topic} because {self._name} uploading is disabled")

    async def handle_update(self, transport: Any, mqtt_client: mqtt.Client | None, value: float | str, topic: str, handler: MqttHandler | None) -> bool:
        """Handle a new MQTT value and update aggregate state.

        Args:
            transport: Transport layer reference (unused).
            mqtt_client: MQTT client reference (unused).
            value: Raw value received from MQTT.
            topic: MQTT topic that produced the value.
            handler: MQTT handler instance (unused).
        """
        if self.enabled:
            state = value if isinstance(value, float) else float(value)
            if Calculation.PEAK not in self.calculation or (self[topic].state is not None and state > cast(float, self[topic].state)):
                if active_config.pvoutput.update_debug_logging:
                    logger.debug(f"{self._service.log_identity} Updating {self._name} from topic {topic} {value=}")
                async with self._service.lock(timeout=UPDATE_LOCK_TIMEOUT):
                    state_was = self[topic].state
                    self[topic].state = state
                    self[topic].timestamp = time.localtime()
                    if self._persistence_key and ((self._always_persist and state_was != state) or (self.calculation & (Calculation.DIFFERENCE | Calculation.PEAK)) or len(self._time_periods) > 0):
                        payload = json.dumps(self, default=Topic.json_encoder)
                        await state_store.save(Category.PVOUTPUT, self._persistence_key, payload)
            elif active_config.pvoutput.update_debug_logging and state and Calculation.PEAK in self.calculation:
                ts = self[topic].timestamp
                if self[topic].restore_timestamp is not None and (ts is None or cast(time.struct_time, ts) < cast(time.struct_time, self[topic].restore_timestamp)):  # pyrefly: ignore
                    ts = self[topic].restore_timestamp

                if ts is not None:
                    seconds = time.time() - time.mktime(cast(time.struct_time, ts))  # pyrefly: ignore
                    if int(seconds) % 60 == 0:
                        logger.debug(f"{self._service.log_identity} Ignoring {self._name} from topic {topic}: {state=} (<= Previous peak={self[topic].state})")
            if self._time_periods:
                current_period = active_config.pvoutput.current_time_period
                other_periods_total = sum((child.aggregate(True, never_return_none=True)[0] or 0.0) for child in self._time_periods if child._value_key not in current_period) / self[topic].gain
                this_period_state = max(state - other_periods_total, 0.0)
                if active_config.pvoutput.update_debug_logging:
                    cp_log = f"{current_period[0].value if len(current_period) > 0 and current_period[0] is not None else '-'}/{current_period[1].value if len(current_period) > 1 else '-'}"
                    logger.debug(f"{self._service.log_identity} Updating {self._name} children: {state=} {other_periods_total=} {this_period_state=} current_period={cp_log} {topic=}")
                for child in self._time_periods:
                    if child._value_key in current_period:
                        await child.handle_update(transport, mqtt_client, this_period_state, topic, handler)
                    else:
                        await child.handle_update(transport, mqtt_client, max(cast(float, child[topic].state) if child[topic].state is not None else 0.0, 0.0), topic, handler)
            return True
        else:
            return False


class TimePeriodServiceTopics(ServiceTopics):
    """ServiceTopics variant used for tariff time-period subfields."""

    def __init__(
        self,
        service: Service,
        enabled: bool,
        value_key: OutputField | StatusField,
        datetime_key: str | None = None,
        calc: Calculation = Calculation.SUM,
        decimals: int = 0,
        donation: bool = False,
    ):
        """Initialize a persistent child topic group for one tariff period.

        Args:
            service: Parent PVOutput service owning this topic group.
            enabled: Whether this period group is active.
            value_key: PVOutput payload key for this period.
            datetime_key: Optional companion payload key for timestamps.
            calc: Aggregation strategy flags.
            decimals: Decimal precision for rounded payload values.
            donation: Whether this field requires PVOutput donation status.
        """
        super().__init__(service, enabled, value_key, datetime_key, calc, decimals, donation, persist=True)

    def register(self, topic: Topic) -> None:
        """Register a topic and immediately restore persisted state.

        Args:
            topic: Topic descriptor to track and restore.
        """
        if self.enabled:
            super().register(topic)
            self.restore_state(topic)

    def subscribe(self, mqtt_client: mqtt.Client, mqtt_handler: MqttHandler) -> None:
        """No-op: parent topic groups perform MQTT subscription.

        Args:
            mqtt_client: MQTT client instance (unused).
            mqtt_handler: MQTT handler instance (unused).
        """
