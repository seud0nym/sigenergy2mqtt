"""Base PVOutput service helpers shared by status and output uploaders."""

import asyncio
import logging
import re
import time
from contextlib import asynccontextmanager
from random import randint
from typing import Any

import paho.mqtt.client as mqtt
import requests
from requests.structures import CaseInsensitiveDict

from sigenergy2mqtt.common import ProtocolVersion, service_health_registry
from sigenergy2mqtt.config import active_config
from sigenergy2mqtt.devices import Device
from sigenergy2mqtt.metrics import Metrics

from .settings import PVOutputSettings

logger = logging.getLogger(__name__)

MAX_UPLOAD_ATTEMPTS = 3


class Service(Device):
    """Common PVOutput device behaviour for API timing and uploads."""

    def __init__(self, name: str, unique_id: str, model: str):
        """Initialize the shared service wrapper and synchronization lock.

        Args:
            name: Human-readable service name exposed through the device model.
            unique_id: Stable unique identifier for this virtual device.
            model: Model string used for metadata/logging.
        """
        super().__init__(name, -1, unique_id, "sigenergy2mqtt", model, ProtocolVersion.N_A)
        self._lock = asyncio.Lock()
        self._set_health_status(True)

    def _set_health_status(self, healthy: bool) -> None:
        """Record the latest PVOutput service health state for the shared monitor."""
        service_health_registry.set_health("pvoutput", healthy)

    @property
    def request_headers(self) -> dict[str, str]:
        """Return HTTP headers required by the PVOutput API.

        Args:
            None.
        """
        return {
            "X-Pvoutput-Apikey": active_config.pvoutput.api_key,
            "X-Pvoutput-SystemId": active_config.pvoutput.system_id,
            "X-Rate-Limit": "1",
        }

    @asynccontextmanager
    async def lock(self, timeout=None):
        """Acquire and release the service lock with an optional timeout.

        Args:
            timeout: Optional number of seconds to wait for the lock.
        """
        acquired: bool = False
        try:
            if timeout is None:
                acquired = await self._lock.acquire()
            else:
                acquired = await asyncio.wait_for(self._lock.acquire(), timeout)
                if not acquired:
                    raise TimeoutError("Failed to acquire lock within the timeout period.")
            yield
        finally:
            if acquired and self._lock.locked():
                self._lock.release()

    # region Device overrides

    def publish_availability(
        self,
        mqtt_client: mqtt.Client,
        ha_state: bytes | str,
        qos: int = 2,
        *,
        propagate: bool = True,
    ) -> None:
        """No-op override: PVOutput services do not publish availability topics.

        Args:
            mqtt_client: MQTT client instance (unused).
            ha_state: Home Assistant availability state (unused).
            qos: MQTT QoS level (unused).
            propagate: Whether to publish availability for child devices (unused).
        """

    def publish_discovery(self, mqtt_client: mqtt.Client, clean=False) -> mqtt.MQTTMessageInfo | None:
        """No-op override: PVOutput services are not Home Assistant entities.

        Args:
            mqtt_client: MQTT client instance (unused).
            clean: Cleanup mode flag (unused).
        """

    async def publish_discovery_async(self, mqtt_client: mqtt.Client, clean=False) -> mqtt.MQTTMessageInfo | None:
        """No-op override: PVOutput services are not Home Assistant entities."""
        return None

    # endregion

    def get_response_headers(self, response: requests.Response) -> tuple[int | None, int | None, float | None, float | None]:
        """Extract PVOutput rate-limit metadata from an HTTP response.

        The headers are absent when the response did not come from the PVOutput
        API itself (e.g. a 502/503 from a proxy in front of it), so every value
        is ``None`` when it is missing or malformed rather than an error.

        Args:
            response: HTTP response returned by a PVOutput endpoint.

        Returns:
            ``(limit, remaining, reset_at, seconds_until_reset)``.
        """

        def header(name: str, convert: type) -> Any:
            try:
                return convert(response.headers[name])
            except (KeyError, TypeError, ValueError):
                return None

        limit = header("X-Rate-Limit-Limit", int)
        remaining = header("X-Rate-Limit-Remaining", int)
        at = header("X-Rate-Limit-Reset", float)
        reset = None if at is None else round(at - time.time())
        return limit, remaining, at, reset

    async def seconds_until_status_upload(self, rand_min: int = 1, rand_max: int = 15) -> tuple[float, int]:
        """Compute the next status upload slot and refresh interval metadata.

        Args:
            rand_min: Minimum random offset (seconds) added to the upload slot.
            rand_max: Maximum random offset (seconds) added to the upload slot.
        """
        url = "https://pvoutput.org/service/r2/getsystem.jsp?donations=1"
        current_time = time.time()  # Current time in seconds since epoch
        async with self._lock:
            if PVOutputSettings.interval_updated is None or (PVOutputSettings.interval_updated + 3600) < current_time:
                logger.debug(
                    f"{self.log_identity} Service cache needs updating: {PVOutputSettings.donator=} {PVOutputSettings.interval=} {PVOutputSettings.interval_updated=} {current_time=} next_update={(PVOutputSettings.interval_updated + 3600) if PVOutputSettings.interval_updated is not None else current_time}"
                )
                if active_config.pvoutput.testing:
                    PVOutputSettings.interval = 5
                    PVOutputSettings.interval_updated = current_time
                    PVOutputSettings.donator = True
                    logger.info(
                        f"{self.log_identity} Testing mode, not sending request to {url=} - using default/previous interval of {PVOutputSettings.interval} minutes and donator status {PVOutputSettings.donator}"
                    )
                else:
                    logger.debug(f"{self.log_identity} Acquiring System Information from PVOutput ({url=})")
                    try:
                        response = await asyncio.to_thread(requests.get, url, headers=self.request_headers, timeout=10)
                        limit, remaining, at, reset = self.get_response_headers(response)
                        if response.status_code == 200:
                            section = re.split(r"[;]", response.text)
                            interval = int(re.split(r"[,]", section[0])[15])
                            donations = int(section[2])
                            logger.debug(
                                f"{self.log_identity} Acquired {interval=} {donations=} OKAY status_code={response.status_code} {limit=} {remaining=} reset={time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(at))} ({reset}s)"
                            )
                            PVOutputSettings.interval_updated = current_time
                            if PVOutputSettings.interval != interval:
                                logger.info(f"{self.log_identity} Status Interval changed from {PVOutputSettings.interval} to {interval} minutes")
                                PVOutputSettings.interval = interval
                            if PVOutputSettings.donator != (donations != 0):
                                logger.info(f"{self.log_identity} Donation Status changed from {PVOutputSettings.donator} to {donations != 0}")
                                PVOutputSettings.donator = donations != 0
                        else:
                            logger.warning(f"{self.log_identity} FAILED to acquire System Information status_code={response.status_code} reason={response.reason}")
                    except (OSError, requests.RequestException, TimeoutError, ValueError, AttributeError, LookupError) as exc:
                        PVOutputSettings.interval = 5  # Default interval in minutes if not set
                        PVOutputSettings.donator = False  # Default donator status if not set
                        logger.warning(
                            f"{self.log_identity} Failed to acquire System Information from PVOutput: {exc} - using default/previous interval of {PVOutputSettings.interval} minutes and donator status {PVOutputSettings.donator}"
                        )
        minutes = int(current_time // 60)  # Total minutes since epoch
        next_boundary = (minutes // PVOutputSettings.interval + 1) * PVOutputSettings.interval  # Next interval boundary
        next_time = (next_boundary * 60) + randint(rand_min, rand_max)  # Convert back to seconds with a random offset for variability
        seconds = 60 if active_config.pvoutput.testing else float(next_time - current_time)
        return seconds, next_time

    async def upload_payload(self, url: str, payload: dict[str, Any]) -> bool:
        """Upload one payload to PVOutput with retries and limit-aware backoff.

        Args:
            url: PVOutput endpoint URL.
            payload: Form payload to submit.
        """
        logger.log(active_config.pvoutput.upload_log_level, f"{self.log_identity} Uploading {payload=}")
        uploaded: bool = False
        response: requests.Response = requests.Response()
        attempts: int = 0
        for i in range(1, MAX_UPLOAD_ATTEMPTS + 1, 1):
            attempts = i
            attempt_start_time = time.monotonic()
            try:
                if active_config.pvoutput.testing:
                    uploaded = True
                    logger.info(f"{self.log_identity} Testing mode, not sending upload to {url=}")
                    cid = CaseInsensitiveDict()
                    cid["X-Rate-Limit-Remaining"] = "60"
                    response.status_code = 200
                    response.headers = cid
                    break
                else:
                    logger.debug(f"{self.log_identity} Attempt #{i} to {url=}...")
                    response = await asyncio.to_thread(requests.post, url, headers=self.request_headers, data=payload, timeout=10)
                    limit, remaining, at, reset = self.get_response_headers(response)
                    if response.status_code == 200:
                        uploaded = True
                        self._set_health_status(True)
                        await Metrics.pvoutput_upload(time.monotonic() - attempt_start_time)
                        logger.debug(f"{self.log_identity} Attempt #{i} OKAY status_code={response.status_code} {limit=} {remaining=} reset={time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(at))} ({reset}s)")
                        break
                    elif response.status_code < 400 or response.status_code >= 600:  # response.raise_for_status() handles 400 <= status_code < 600 and raises HTTPError
                        self._set_health_status(False)
                        await Metrics.pvoutput_upload_error()
                        logger.error(
                            f"{self.log_identity} Attempt #{i} FAILED status_code={response.status_code} reason={response.reason} text={response.text} ({limit=} {remaining=} reset={time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(at))})"
                        )
                    else:
                        # Metrics.pvoutput_upload_error() will be handled by requests.exceptions.HTTPError below
                        response.raise_for_status()
                        break
            except requests.exceptions.HTTPError as exc:
                self._set_health_status(False)
                await Metrics.pvoutput_upload_error()
                if exc.response is None:
                    logger.error(f"{self.log_identity} Attempt #{i} HTTP Error: {exc}")
                else:
                    response = exc.response
                    limit, remaining, at, reset = self.get_response_headers(response)
                    if response.status_code == 400:
                        logger.error(f"{self.log_identity} Attempt #{i} Bad Request 400: {response.text} ({limit=} {remaining=} reset={time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(at))})")
                        break
                    else:
                        logger.error(f"{self.log_identity} Attempt #{i} HTTP Error: {exc} ({limit=} {remaining=} reset={time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(at))})")
            except requests.exceptions.Timeout as exc:
                self._set_health_status(False)
                await Metrics.pvoutput_upload_error()
                logger.error(f"{self.log_identity} Attempt #{i} Timeout Error: {exc}")
            except requests.RequestException as exc:
                self._set_health_status(False)
                await Metrics.pvoutput_upload_error()
                logger.error(f"{self.log_identity} Attempt #{i} Error Connecting: {exc}")
            except (ValueError, OSError, AttributeError, LookupError) as exc:
                self._set_health_status(False)
                await Metrics.pvoutput_upload_error()
                logger.error(f"{self.log_identity} Attempt #{i} {exc!r}")
            limit, remaining, at, reset = self.get_response_headers(response) if hasattr(response, "headers") else (None, None, None, None)
            if i >= MAX_UPLOAD_ATTEMPTS:
                # No retry follows, so there is nothing to wait for: let the caller have the failure
                continue
            if response.status_code is not None and response.status_code != 200 and remaining is not None and remaining < 10 and reset is not None:
                logger.warning(f"{self.log_identity} Only {remaining} requests left, sleeping until {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(at))} ({reset}s)")
                try:
                    await asyncio.sleep(max(reset, 0))
                except asyncio.CancelledError:
                    logger.debug(f"{self.log_identity} reset sleep interrupted")
                    break
            else:
                logger.info(f"{self.log_identity} Retrying in 10 seconds")
                try:
                    await asyncio.sleep(10)
                except asyncio.CancelledError:
                    logger.debug(f"{self.log_identity} retry sleep interrupted")
                    break
        else:
            logger.error(f"{self.log_identity} Failed to upload to {url} after {attempts} attempts")
        return uploaded
