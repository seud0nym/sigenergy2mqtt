"""PVOutput addoutput service implementation.

This service aggregates daily import/export/consumption/generation metrics and
uploads them to PVOutput via ``addoutput.jsp``.
"""

import asyncio
import logging
import re
import time
from collections.abc import Awaitable
from datetime import datetime, timedelta
from random import randint
from typing import Any

import paho.mqtt.client as mqtt
import requests

from sigenergy2mqtt.common.output_field import OutputField
from sigenergy2mqtt.config import active_config
from sigenergy2mqtt.metrics import Metrics
from sigenergy2mqtt.mqtt import MqttHandler

from .service import Service
from .service_topics import Calculation, ServiceTopics, TimePeriodServiceTopics
from .settings import PVOutputSettings
from .topic import Topic

logger = logging.getLogger(__name__)


class PVOutputOutputService(Service):
    """Upload daily PVOutput output records from aggregated MQTT topic state."""

    def __init__(self, topics: dict[OutputField, list[Topic]]):
        """Build output field aggregators and register configured MQTT topics.

        Args:
            topics: Mapping of PVOutput output fields to source MQTT topics.
        """
        super().__init__("PVOutput Add Output Service", unique_id="pvoutput_output", model="PVOutput.AddOutput")

        # c and g are intentionally disabled: daily consumption and generation are derived by PVOutput from the v2/v4
        # power uploaded by the status service. Topics routed to them are registered but never subscribed to or uploaded.
        _c = ServiceTopics(self, False, value_key=OutputField.CONSUMPTION)  # Disable EoD consumption update because it is updated via the status service
        _eh = TimePeriodServiceTopics(self, active_config.pvoutput.exports, value_key=OutputField.EXPORT_HIGH_SHOULDER)
        _eo = TimePeriodServiceTopics(self, active_config.pvoutput.exports, value_key=OutputField.EXPORT_OFF_PEAK)
        _ep = TimePeriodServiceTopics(self, active_config.pvoutput.exports, value_key=OutputField.EXPORT_PEAK)
        _es = TimePeriodServiceTopics(self, active_config.pvoutput.exports, value_key=OutputField.EXPORT_SHOULDER)
        _e = ServiceTopics(self, active_config.pvoutput.exports, value_key=OutputField.EXPORTS, periods=[_eh, _eo, _ep, _es])
        _g = ServiceTopics(self, False, value_key=OutputField.GENERATION)  # Disable EoD generation update because it is updated via the status service
        _ih = TimePeriodServiceTopics(self, active_config.pvoutput.imports, value_key=OutputField.IMPORT_HIGH_SHOULDER)
        _io = TimePeriodServiceTopics(self, active_config.pvoutput.imports, value_key=OutputField.IMPORT_OFF_PEAK)
        _ip = TimePeriodServiceTopics(self, active_config.pvoutput.imports, value_key=OutputField.IMPORT_PEAK)
        _is = TimePeriodServiceTopics(self, active_config.pvoutput.imports, value_key=OutputField.IMPORT_SHOULDER)
        _i = ServiceTopics(self, active_config.pvoutput.imports, value_key=OutputField.IMPORTS, periods=[_ih, _io, _ip, _is])  # Dummy parent for import periods
        _pp = ServiceTopics(self, True, value_key=OutputField.PEAK_POWER, datetime_key="pt", calc=Calculation.SUM | Calculation.PEAK)

        self._latest_peak_at: str | None = None
        self._previous_payload: dict | None = None
        self._service_topics: dict[str, ServiceTopics] = {
            OutputField.GENERATION: _g,
            OutputField.IMPORTS: _i,
            OutputField.EXPORTS: _e,
            OutputField.PEAK_POWER: _pp,
            OutputField.CONSUMPTION: _c,
            OutputField.IMPORT_PEAK: _ip,
            OutputField.IMPORT_OFF_PEAK: _io,
            OutputField.IMPORT_SHOULDER: _is,
            OutputField.IMPORT_HIGH_SHOULDER: _ih,
            OutputField.EXPORT_PEAK: _ep,
            OutputField.EXPORT_OFF_PEAK: _eo,
            OutputField.EXPORT_SHOULDER: _es,
            OutputField.EXPORT_HIGH_SHOULDER: _eh,
        }

        for field, topic_list in topics.items():
            if field in self._service_topics:
                for topic in topic_list:
                    self._service_topics[field].register(topic)
            else:
                logger.debug(f"{self.log_identity} IGNORED unrecognized {field}")

    def _create_payload(self, now_struct: time.struct_time, interval: int) -> dict[str, float | int | str]:
        """Create a dated output payload from currently aggregated topic values.

        Args:
            now_struct: Current local timestamp.
            interval: PVOutput interval (minutes) used for calculations.
        """
        payload: dict[str, float | int | str] = {"d": time.strftime("%Y%m%d", now_struct)}
        for topic in [t for t in self._service_topics.values() if t.enabled]:
            topic.add_to_payload(payload, interval, now_struct)
        return payload

    def _is_payload_changed(self, payload: dict[str, float | int | str]) -> bool:
        """Return ``True`` when payload differs from the last uploaded payload.

        Args:
            payload: Candidate payload to compare against cached payload.
        """
        if payload and self._previous_payload and len(payload) == len(self._previous_payload):
            for key, value in self._previous_payload.items():
                if key not in payload or payload[key] != value:
                    break
            else:
                return False
        return True

    async def _next_output_upload(self, minute: int = 58) -> float:
        """Calculate the next timestamp when output data should be uploaded.

        Args:
            minute: Minute within the configured hour for end-of-day uploads.
        """
        # Local timezone-aware current datetime
        now_dt = datetime.now().astimezone()

        if active_config.pvoutput.output_hour == -1:  # Update at status interval
            interval, _ = await self.seconds_until_status_upload(rand_min=16, rand_max=30)
            # Wait 2 minutes plus the interval to ensure status upload has completed
            next_dt = now_dt + timedelta(seconds=120 + interval)
        elif active_config.pvoutput.testing:
            next_dt = now_dt + timedelta(seconds=60)
        else:
            # Construct target time today in local timezone
            next_dt = now_dt.replace(
                hour=active_config.pvoutput.output_hour,
                minute=minute,
                second=0,
                microsecond=0,
            )

            # If today's target time has already passed, advance to tomorrow
            if next_dt <= now_dt:
                next_dt += timedelta(days=1)

            # Add a random offset of up to 15 seconds for variability
            next_dt += timedelta(seconds=randint(-15, 15))

        return next_dt.timestamp()

    async def _verify(self, payload: dict[str, float | int | str], force: bool = False) -> bool:
        """Verify uploaded output data by reading it back from PVOutput.

        Args:
            payload: Payload that was uploaded.
            force: Whether to retry verification aggressively.
        """
        logger.debug(f"{self.log_identity} Verifying uploaded {payload=}")
        url = f"https://pvoutput.org/service/r2/getoutput.jsp?df={payload['d']}&dt={payload['d']}{'&timeofexport=1' if active_config.pvoutput.exports else ''}"
        verify_retries: int = 3 if force else 1
        initial_wait: float = 0.1 if not force or active_config.pvoutput.testing else 120.0
        subsequent_wait: float = 0.1 if active_config.pvoutput.testing else 60.0
        matches: bool = False
        for validate in range(1, verify_retries + 1, 1):
            wait: float = initial_wait if validate == 1 else subsequent_wait
            logger.debug(f"{self.log_identity} Waiting for {wait}s before checking that the upload has been processed successfully...")
            await asyncio.sleep(wait)
            result = {}
            try:
                if active_config.pvoutput.testing:
                    logger.debug(f"{self.log_identity} Verification attempt #{validate} simulation for testing mode, not sending request to {url=}")
                    if validate > 1:
                        v = re.split(
                            r"[,]",
                            f"{payload['d']},{payload.get('g', 'NaN')},{payload.get('c', 'NaN')},{payload.get('e', 'NaN')},0,{payload.get('pp', 'NaN')},{payload.get('pt', '')},Showers,12,16,{payload.get('ip', 'NaN')},{payload.get('io', 'NaN')},{payload.get('is', 'NaN')},{payload.get('ih', 'NaN')},{payload.get('ep', 'NaN')},{payload.get('eo', 'NaN')},{payload.get('es', 'NaN')},{payload.get('eh', 'NaN')}",
                        )
                        matches = True
                    else:
                        logger.debug(f"{self.log_identity} Verification attempt #{validate} simulation FAILED")
                        matches = False
                else:
                    logger.debug(f"{self.log_identity} Verification attempt #{validate} to {url=}...")
                    response = await asyncio.to_thread(requests.get, url, headers=self.request_headers, timeout=10)
                    limit, remaining, at, reset = self.get_response_headers(response)
                    if response.status_code == 200:
                        logger.debug(
                            f"{self.log_identity} Verification attempt #{validate} OKAY status_code={response.status_code} {limit=} {remaining=} reset={time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(at))} ({reset}s) response={response.text}"
                        )
                        v = re.split(r"[,]", response.text)
                        result["d"] = v[0]
                        verification_fields = {
                            "e": (3, active_config.pvoutput.exports),
                            "pp": (5, True),
                            "ip": (10, active_config.pvoutput.imports),
                            "io": (11, active_config.pvoutput.imports),
                            "is": (12, active_config.pvoutput.imports),
                            "ih": (13, active_config.pvoutput.imports),
                            "ep": (14, active_config.pvoutput.exports),
                            "eo": (15, active_config.pvoutput.exports),
                            "es": (16, active_config.pvoutput.exports),
                            "eh": (17, active_config.pvoutput.exports),
                        }
                        for key, (index, enabled) in verification_fields.items():
                            if enabled and len(v) > index and v[index] != "NaN":
                                result[key] = int(v[index])
                        matches = True
                    else:
                        logger.debug(f"{self.log_identity} Verification attempt #{validate} FAILED status_code={response.status_code} reason={response.reason}")
                        matches = False
                if matches:
                    for topic in [t for t in self._service_topics.values() if t.enabled]:
                        key = topic._value_key.value
                        if key in payload and key in result and payload[key] != result[key]:
                            logger.debug(f"{self.log_identity} Verification FAILED: payload['{key}']={payload[key]} != result['{key}']={result[key]}")
                            matches = False
                if matches:
                    try:
                        logger.info(f"{self.log_identity} Verification SUCCESS {payload=} downloaded={result} ({response.text})")  # type: ignore # pyrefly: ignore
                    except NameError:
                        logger.info(f"{self.log_identity} Verification SUCCESS {payload=} downloaded={result}")
                    break
                elif validate < verify_retries:
                    logger.debug(f"{self.log_identity} Verification attempt #{validate} of uploaded {payload=} FAILED, retrying...")
                else:
                    try:
                        logger.error(f"{self.log_identity} Verification FAILED after {validate} attempts for uploaded {payload=} ({response.text})")  # type: ignore # pyrefly: ignore
                    except NameError:
                        logger.error(f"{self.log_identity} Verification FAILED after {validate} attempts for uploaded {payload=}")
            except requests.exceptions.HTTPError as exc:
                logger.error(f"{self.log_identity} HTTP Error: {exc}")
            except requests.exceptions.Timeout as exc:
                logger.error(f"{self.log_identity} Timeout Error: {exc}")
            except requests.RequestException as exc:
                logger.error(f"{self.log_identity} Error Connecting: {exc}")
            except (OSError, TimeoutError) as exc:
                logger.error(f"{self.log_identity} {exc}")
            except (ValueError, LookupError) as exc:
                # A response body that is not the expected comma-separated output record
                matches = False
                logger.error(f"{self.log_identity} Verification attempt #{validate} could not interpret the response: {exc!r}")
        if not matches and not active_config.pvoutput.testing:
            await Metrics.pvoutput_upload_error()
        return matches

    async def _upload(self, payload: dict[str, float | int | str], last_upload_of_day: bool = False) -> None:
        """Upload output payload and optionally verify the final daily upload.

        Args:
            payload: Output payload to upload.
            last_upload_of_day: Whether this is the final daily upload.
        """
        upload_retries: int = 5 if last_upload_of_day else 2
        uploaded: bool = False
        changed: bool = self._is_payload_changed(payload)
        matches: bool = False
        skipped: bool = False
        attempt: int = 0
        for i in range(1, upload_retries + 1, 1):
            attempt = i
            if changed:
                uploaded = await self.upload_payload("https://pvoutput.org/service/r2/addoutput.jsp", payload)
                skipped = False
            else:
                uploaded = False
                skipped = True
            if last_upload_of_day:
                matches = await self._verify(payload, force=last_upload_of_day)
                if matches:
                    break
                else:
                    changed = True  # Force re-upload if verification failed
                    if last_upload_of_day and attempt > 1:
                        break
            elif uploaded:
                break
        if skipped:
            await Metrics.pvoutput_upload_skipped()
            logger.log(active_config.pvoutput.upload_log_level, f"{self.log_identity} Skipped uploading unchanged {payload=}")
        logger.debug(f"{self.log_identity} Upload completed for {payload=}: {changed=} {uploaded=} attempts={attempt} verified={matches} ({last_upload_of_day=})")
        if changed and active_config.pvoutput.output_hour == -1:
            self._previous_payload = payload

    def schedule(self, transport: Any, mqtt_client: mqtt.Client) -> list[Awaitable[None]]:
        """Return asyncio tasks that periodically generate and upload output.

        Args:
            transport: Transport reference (unused).
            mqtt_client: MQTT client reference (unused).
        """

        async def publish_updates(transport: Any, mqtt_client: Any, *sensors: Any) -> None:
            minute: int = randint(56, 59)
            next: float = await self._next_output_upload(minute)
            last: float | None = None
            logger.info(f"{self.log_identity} Commenced (Updating at {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(next))})")
            while self.online:
                try:
                    now_struct: time.struct_time = time.localtime()
                    now: float = time.mktime(now_struct)
                    if now >= next:
                        async with self.lock(timeout=5):
                            payload = self._create_payload(now_struct, PVOutputSettings.interval)
                        tomorrow = await self._next_output_upload(minute)
                        last_update_of_day: bool = time.localtime(tomorrow).tm_yday != now_struct.tm_yday  # Bypass verification except on last upload of the day
                        await self._upload(payload, last_update_of_day)
                        next = tomorrow
                        logger.debug(f"{self.log_identity} Next update at {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(next))} ({next - now:.2f}s)")
                    elif int(now) % (30 if active_config.pvoutput.testing else 900) == 0:
                        for topic in [t for k, t in self._service_topics.items() if t.enabled and k != OutputField.PEAK_POWER]:
                            topic.check_is_updating(5, now_struct)
                        total, at, _ = self._service_topics[OutputField.PEAK_POWER].aggregate(exclude_zero=False)
                        if total is not None and total > 0 and self._latest_peak_at != at:
                            self._latest_peak_at = at
                            logger.log(active_config.pvoutput.upload_log_level, f"{self.log_identity} Peak Power {total:.0f}W recorded at {at}")
                    if last:
                        was = time.localtime(last)
                        if was.tm_yday != now_struct.tm_yday:
                            logger.info(f"{self.log_identity} Resetting service topic states to 0.0 because the day has changed ({was.tm_yday} -> {now_struct.tm_yday})")
                            self._previous_payload = None
                            async with self.lock(timeout=5):
                                for topic in self._service_topics.values():
                                    topic.reset()
                    last = now
                    sleep: float = min(next - now, 1)
                    if sleep > 0:
                        task = asyncio.create_task(asyncio.sleep(sleep))
                        self.sleeper_task = task
                        try:
                            await task
                        finally:
                            self.sleeper_task = None
                except asyncio.CancelledError:
                    logger.info(f"{self.log_identity} Sleep interrupted")
                except TimeoutError:
                    logger.warning(f"{self.log_identity} Failed to acquire lock within timeout")
                except RuntimeError as e:
                    logger.error(f"{self.log_identity}  Sleeping for 60s after exception: {e}")
                    await asyncio.sleep(60)
                except Exception:  # Nothing else uploads output; an unexpected error must not end this loop
                    # The tasks are gathered with return_exceptions=True, so an exception that
                    # escaped would stop the uploads without a word until the next restart.
                    logger.exception(f"{self.log_identity} Unexpected error; retrying in 60s")
                    try:
                        await asyncio.sleep(60)
                    except asyncio.CancelledError:
                        logger.info(f"{self.log_identity} Sleep interrupted")
            logger.info(f"{self.log_identity} Completed: Flagged as offline ({self.online=})")

        tasks: list[Awaitable[None]] = [publish_updates(transport, mqtt_client)]
        return tasks

    def subscribe(self, mqtt_client: mqtt.Client, mqtt_handler: MqttHandler) -> None:
        """Subscribe all enabled output topic groups to MQTT updates.

        Args:
            mqtt_client: MQTT client used to create subscriptions.
            mqtt_handler: MQTT handler used to register callbacks.
        """
        for topic in [t for t in self._service_topics.values() if t.enabled]:
            topic.subscribe(mqtt_client, mqtt_handler)
