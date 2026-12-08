"""Monitor service for tracking expected sensor MQTT updates and service health."""

import asyncio
import json
import logging
import time
from collections.abc import Awaitable
from dataclasses import replace
from typing import Any
from urllib.parse import urlsplit

import paho.mqtt.client as mqtt
from paho.mqtt import MQTTException

from sigenergy2mqtt.common import (
    ProtocolVersion,
    service_health_registry,
)
from sigenergy2mqtt.common.outage import OutageTracker, active_outages
from sigenergy2mqtt.config import active_config, is_docker
from sigenergy2mqtt.devices import Device
from sigenergy2mqtt.diagnostics import diagnostics_registry
from sigenergy2mqtt.i18n import _t
from sigenergy2mqtt.modbus import ModbusClientFactory
from sigenergy2mqtt.mqtt import (
    MqttHandler,
    mqtt_health_registry,
    mqtt_setup,
    mqtt_teardown,
)
from sigenergy2mqtt.sensors.base import DerivedSensor, ReadableSensorMixin, Sensor
from sigenergy2mqtt.sensors.base.cloud import CloudSensor
from sigenergy2mqtt.sensors.monitor import MonitoredSensor

from .dashboard import extract_dashboard_state

logger = logging.getLogger(__name__)

# Outages of these external dependencies cannot be fixed by restarting, so health
# check failures during them do not count towards an automatic restart.
RESTART_BLOCKING_OUTAGES = ("modbus://", "mqtt://", "InfluxDB ")
# Outages that make sensor topics overdue (InfluxDB does not affect topic updates).
TOPIC_AFFECTING_OUTAGES = ("modbus://", "mqtt://")
# After a Modbus outage has lasted this long, a host that accepts TCP connections
# suggests the client itself is stuck, so a restart is allowed again.
MODBUS_STUCK_AFTER = 300.0


def _first_outage(prefixes: tuple[str, ...]) -> OutageTracker | None:
    """Return the first active outage whose resource starts with one of *prefixes*."""
    for prefix in prefixes:
        outages = active_outages(prefix)
        if outages:
            return outages[0]
    return None


def _warn(message: str, outage: OutageTracker | None) -> None:
    """Log *message* as a WARNING unless it is a symptom of an outage already reported."""
    if outage is None or not outage.suppress(message):
        logger.warning(message)


class MonitorService(Device):
    """Background service that monitors system health."""

    def __init__(self, devices: list[Device]):
        """Initialize the monitor service and internal topic registry.

        Args:
            devices: Devices that expose sensors to subscribe to.
        """
        logger.setLevel(active_config.diagnostics.log_level)

        super().__init__("Sigenergy Monitor", -1, f"{active_config.home_assistant.unique_id_prefix}_monitor", "sigenergy2mqtt", "Monitor", ProtocolVersion.N_A)
        self._devices: list[Device] = devices
        self._lock = asyncio.Lock()
        self._topics: dict[str, MonitoredSensor] = {}
        self._topic_sensors: dict[str, Sensor] = {}
        self._topics_snapshot: dict[str, Any] = {"timestamp": time.monotonic(), "snapshot": None}
        self._health_state_topic = "sigenergy2mqtt/health/state"
        self._health_attributes_topic = "sigenergy2mqtt/health/attributes"
        self._health_payload: dict[str, Any] = {"status": "unknown"}
        self._monitor_topic_updates = active_config.monitor_topic_updates
        self._current_status = "unknown"
        self._health_contributors: dict[str, bool] = {}
        # Health publication should remain reasonably frequent and independent
        # of repeated-state payload cadence so Docker HEALTHCHECKs remain timely.
        self._health_publish_interval = active_config.health_check.interval
        self._health_check_failures = 0
        self._restart_deferred_for: str | None = None
        self._restart_allowed_for: str | None = None
        self._started = time.monotonic()
        self._last_published_at: float = 0.0  # 0 = never published; guaranteed stale until first _publish_health call
        self._no_alarm_i18n = _t("AlarmSensor.no_alarm")  # Can't use constant because it gets initialised before i18n is available

        diagnostics_registry.register("monitor", self._collect_diagnostics)

    def _check_modbus(self) -> tuple[bool, int]:
        """Checks that all Modbus Client instances are connected"""
        clients = ModbusClientFactory._clients.values()
        if not clients:
            return False, 0
        now = time.monotonic()
        modbus_healthy_connections = 0
        for client in clients:
            health = client.snapshot()
            cid = health.client_id
            outage = getattr(client, "outage", None)
            outage = outage if isinstance(outage, OutageTracker) else None
            if not client.connected:
                _warn(f"{self.log_identity} Modbus connection {cid} disconnected ({getattr(health, 'disconnect_count', 0)}x total)", outage)
            elif health.last_read_at and (now - health.last_read_at) > self._health_publish_interval:
                _warn(f"{self.log_identity} Modbus connection {cid} connected but no reads for {self._health_publish_interval}s", outage)
            else:
                logger.debug(f"{self.log_identity} Modbus connection {cid} healthy (connected {health.connect_count}x)")
                modbus_healthy_connections += 1
        return bool(modbus_healthy_connections == len(clients)), len(clients)

    def _check_mqtt(self, mqtt_client: mqtt.Client) -> tuple[bool, int]:
        """Checks that all MQTT client connections are healthy"""
        mqtt_snapshot = mqtt_health_registry.snapshot()
        if not mqtt_snapshot:
            return False, 0
        now = time.monotonic()
        mqtt_healthy_connections = 0
        for cid, health in mqtt_snapshot.items():
            is_monitor = bool(cid.encode("utf-8") == mqtt_client._client_id)
            max = 2 * self._health_publish_interval if is_monitor else self._health_publish_interval
            # Timestamps alone cannot tell whether a QoS 1/2 publish is still
            # awaiting its ACK (callbacks can arrive before publish() returns).
            # Only the registry's per-message pending state is authoritative.
            oldest_pending = getattr(health, "oldest_pending_publish_at", None)
            if not health.connected:
                _warn(f"{self.log_identity} MQTT Client ID {cid} disconnected ({health.disconnect_count}x total)", _first_outage(("mqtt://",)))
            elif is_monitor and (self._started + self._health_publish_interval) > now:
                logger.debug(f"{self.log_identity} MQTT Client ID {cid} not checked (first interval)")
                mqtt_healthy_connections += 1
            elif oldest_pending is not None and (now - oldest_pending) > max:
                logger.warning(
                    f"{self.log_identity} MQTT Client ID {cid} connected but no publish acknowledgement received for {(now - oldest_pending):0.2f}s"
                )
            else:
                if logging.getLogger().isEnabledFor(logging.DEBUG):
                    last_pub = getattr(health, "last_publish_at", None)
                    last_ack = getattr(health, "last_publish_ack_at", None)
                    if last_pub and last_ack:
                        logger.debug(
                            f"{self.log_identity} MQTT Client ID {cid} healthy (connected {health.connect_count}x, last publish {now - last_pub:0.2f}s ago, last ack {now - last_ack:0.2f}s ago)"
                        )
                    else:
                        logger.debug(f"{self.log_identity} MQTT Client ID {cid} healthy (connected {health.connect_count}x)")
                mqtt_healthy_connections += 1
        return bool(mqtt_healthy_connections == len(mqtt_snapshot)), len(mqtt_snapshot)

    def _check_service_health(self) -> tuple[bool, dict[str, bool]]:
        """Evaluate optional service health contributors.

        Cloud control is deliberately excluded: it is an optional remote control
        path, is not required for telemetry, and transient Internet/vendor API
        failures should not restart an otherwise healthy local service. Cloud
        connectivity remains visible through the diagnostics metrics card.
        """
        contributors: dict[str, bool] = {}
        healthy = True

        if active_config.pvoutput.enabled and active_config.pvoutput.health_monitoring:
            pvoutput_healthy = service_health_registry.get_health("pvoutput", True)
            contributors["pvoutput"] = bool(pvoutput_healthy)
            healthy = healthy and pvoutput_healthy

        if active_config.influxdb.enabled and active_config.influxdb.health_monitoring:
            keys_to_check = []
            if active_config.modbus:
                keys_to_check.extend(f"influxdb_{i}" for i in range(len(active_config.modbus)))
            snapshot = service_health_registry.snapshot()
            if "influxdb" in snapshot or not keys_to_check:
                keys_to_check.append("influxdb")

            for key in keys_to_check:
                plant_healthy = service_health_registry.get_health(key, True)
                contributors[key] = bool(plant_healthy)
                healthy = healthy and plant_healthy

        self._health_contributors = contributors
        return healthy, contributors

    async def _check_topic_health(self) -> int:
        """Checks for overdue topics (sensors that haven't been seen in their scan_interval)"""
        if time.monotonic() < (self._started + self._health_publish_interval):
            logger.debug(
                f"{self.log_identity} Topic health check not due yet (only started {time.monotonic() - self._started:0.2f}s ago) - next check in {self._health_publish_interval - (time.monotonic() - self._started):0.2f}s"
            )
            return 0
        async with self._lock:
            overdue: dict[str, MonitoredSensor] = {
                t: s for t, s in self._topics.items()
                if self._monitor_topic_updates and self._is_health_relevant(t) and s.is_overdue
            }
            still_degraded: dict[str, MonitoredSensor] = {
                t: s for t, s in self._topics.items()
                if self._monitor_topic_updates and self._is_health_relevant(t) and s.notified
            }
        if any(overdue):
            # While Modbus or MQTT is down every affected topic goes overdue, as do cloud topics while
            # the cloud API is down; the outage has already been reported
            outage = _first_outage(TOPIC_AFFECTING_OUTAGES)
            cloud_outage = outage or _first_outage(("cloud://",))
            for topic, sensor in overdue.items():
                sensor.notified = True
                source = self._topic_sensors.get(topic)
                _warn(
                    f"{self.log_identity} '{sensor.name}' has not been seen for {sensor.overdue}s (scan_interval={sensor.scan_interval}s {topic=})",
                    cloud_outage if isinstance(source, CloudSensor) else outage,
                )
        return len(overdue) + len(still_degraded)

    def _is_health_relevant(self, topic: str) -> bool:
        """Return whether an overdue *topic* should count against the service health.

        A topic is not relevant if its sensor is not monitorable, or if its sensor
        (or, for a derived sensor, any sensor in its chain of source sensors) is
        failing its sanity check. A value rejected by the sanity check is a problem with the value the
        device reported, not with the health of the service, and a restart cannot fix
        it. The sensor itself is marked unavailable, and (when
        ``sanity_check_failures_increment`` is enabled) is disabled once its
        failures reach ``max_failures``.
        """
        sensor = self._topic_sensors.get(topic)
        if sensor is None:
            return True
        if not sensor.monitorable:
            return False
        pending: list[Sensor] = [sensor]
        seen: set[int] = set()
        while pending:
            current = pending.pop()
            if id(current) in seen:
                continue
            seen.add(id(current))
            if current.sanity_check_failing:
                return False
            if isinstance(current, DerivedSensor):
                pending.extend(current.bound_source_sensors)
        return True

    async def _collect_dashboard_states(self) -> dict[str, Any]:
        """Diagnostics provider callback: exposes the latest selected plant states."""
        if self._topics_snapshot["snapshot"] is None or self._topics_snapshot["timestamp"] + active_config.diagnostics.refresh_interval < time.monotonic():
            async with self._lock:
                snapshot = {topic: replace(sensor) for topic, sensor in self._topics.items()}
            self._topics_snapshot = {"timestamp": time.monotonic(), "snapshot": snapshot}
        else:
            snapshot = self._topics_snapshot["snapshot"]

        state = extract_dashboard_state(snapshot)
        logger.debug(f"{self.log_identity} Dashboard state snapshot: {state}")
        return state

    async def _collect_diagnostics(self) -> dict[str, Any]:
        """Diagnostics provider callback: exposes the latest health payload.

        Registered with the ``diagnostics_registry`` so the web dashboard,
        WebSocket feed, and JSON export all surface this without the web
        layer needing any knowledge of MQTT/Modbus/health-check internals.

        If the monitor loop has stopped or hung — detected by ``_last_published_at``
        being older than two ``_health_publish_interval`` periods — the cached
        payload's status is overridden with ``"unknown"`` so a dead monitor is
        not falsely reported as healthy.
        """
        payload = dict(self._health_payload)
        age = time.monotonic() - self._last_published_at
        if age > 2 * self._health_publish_interval:
            payload["status"] = "unknown"
            payload["Stale"] = True
        payload["Monitored Topics"] = len(self._topics)
        payload["config"] = {
            "health_check_interval_secs": active_config.health_check.interval,
            "sigenergy2mqtt_version": active_config.version,
        }
        return payload

    async def _monitor(self, mqtt_client: mqtt.Client) -> None:
        """Check for overdue topics and log warning/recovery events.

        Args:
            mqtt_client: MQTT client instance.
        """

        logger.info(f"{self.log_identity} Sleeping for 5s before commencing...")
        try:
            task = asyncio.create_task(asyncio.sleep(5))
            self.sleeper_task = task
            await task
        except asyncio.CancelledError:
            logger.debug(f"{self.log_identity} sleep interrupted")
            return
        finally:
            self.sleeper_task = None

        while self.online:
            await self._publish_health(mqtt_client)
            try:
                task = asyncio.create_task(asyncio.sleep(self._health_publish_interval))
                self.sleeper_task = task
                await task
            except asyncio.CancelledError:
                logger.debug(f"{self.log_identity} sleep interrupted")
                break
            finally:
                self.sleeper_task = None

    async def _publish_health(self, mqtt_client: mqtt.Client) -> None:
        """Publishes the health status to the JSON file and MQTT.

        Args:
            mqtt_client: MQTT client instance.
        """
        is_enabled = active_config.health_check.enabled or is_docker()  # is_docker() is cached so safe to call repeatedly
        if not is_enabled:
            self._health_payload = {"status": "disabled"}
            if self._monitor_topic_updates:
                await self._check_topic_health()
            return

        # Sync checks: fast lock-protected snapshots, not interruptible by asyncio.timeout
        # but cannot stall meaningfully, so no executor needed.
        modbus_connected, modbus_connections = self._check_modbus()
        mqtt_connected, mqtt_connections = self._check_mqtt(mqtt_client)
        services_healthy, service_contributors = self._check_service_health()
        try:
            async with asyncio.timeout(active_config.health_check.timeout):
                overdue_count = await self._check_topic_health()
        except TimeoutError:
            logger.warning(f"{self.log_identity} Overdue topic health check timed out after {active_config.health_check.timeout}s")
            overdue_count = -1

        if overdue_count == 0 and mqtt_connected and modbus_connected and services_healthy:
            status = "healthy"
            if self._current_status != status:
                logger.info(f"{self.log_identity} Status is HEALTHY")
            else:
                logger.debug(f"{self.log_identity} Status is HEALTHY (topic_{overdue_count=} {mqtt_connected=} {modbus_connected=} {service_contributors=})")
        else:
            status = "degraded"
            if self._current_status != status:
                logger.warning(f"{self.log_identity} Status is DEGRADED (topic_{overdue_count=} {mqtt_connected=} {modbus_connected=} {service_contributors=})")
            else:
                logger.debug(f"{self.log_identity} Status is DEGRADED (topic_{overdue_count=} {mqtt_connected=} {modbus_connected=} {service_contributors=})")

        payload = {
            "status": status,
            "Uptime_secs": time.monotonic() - self._started,
            "Modbus Connections": modbus_connections,
            "MQTT Connections": mqtt_connections,
            "Monitored Topics": len(self._topics),
            "Overdue Topics": overdue_count,
            "Modbus Connected": modbus_connected,
            "MQTT Connected": mqtt_connected,
        }
        if len(service_contributors) > 0:
            payload["Services Healthy"] = services_healthy
            for key, value in service_contributors.items():
                payload[f"Service '{key}' Healthy"] = value
        self._last_published_at = time.monotonic()
        self._health_payload = payload
        try:
            if mqtt_client:
                mqtt_client.publish(self._health_state_topic, status, qos=1, retain=True)
                mqtt_client.publish(self._health_attributes_topic, json.dumps(payload), qos=1, retain=True)
                logger.debug(f"{self.log_identity} Published health payload to mqtt://{active_config.mqtt.broker}:{active_config.mqtt.port} {self._health_attributes_topic}")
        except (OSError, UnicodeError, MQTTException, TypeError, ValueError) as ex:
            logger.warning(f"{self.log_identity} Failed to publish health payload: {ex}")
        self._current_status = status

        if not is_docker():  # is_docker() is cached so safe to call repeatedly
            if status == "healthy":
                self._health_check_failures = 0
                self._restart_deferred_for = None
                self._restart_allowed_for = None
            else:
                if time.monotonic() - self._started > active_config.health_check.start_period and not await self._restart_deferred():
                    self._health_check_failures += 1
                    logger.warning(f"{self.log_identity} Health check failure count: {self._health_check_failures}/{active_config.health_check.retries}")
                    if self._health_check_failures >= active_config.health_check.retries:
                        from sigenergy2mqtt.main.restart import (
                            restart_controller,  # lazy import to avoid circular dependency
                        )

                        restart_controller.request("Health check failed repeatedly")
                        self._health_check_failures = 0  # reset to suppress repeat calls until restart completes

    async def _restart_deferred(self) -> bool:
        """Return ``True`` if health check failures should not count towards a restart.

        A restart cannot fix an outage of an external dependency (an unreachable
        Modbus host or MQTT broker, or InfluxDB being down), and the affected
        clients already reconnect on their own. Restarting during one also risks
        the restarted runtime being unable to start. The status is still reported
        as degraded; only the restart is deferred.

        The exception is a Modbus outage lasting :data:`MODBUS_STUCK_AFTER` seconds
        while the host accepts TCP connections, which suggests the client itself
        is stuck, so a restart is allowed.
        """
        for prefix in RESTART_BLOCKING_OUTAGES:
            for outage in active_outages(prefix):
                if prefix == "modbus://" and outage.duration >= MODBUS_STUCK_AFTER and await self._is_reachable(outage.resource):
                    if self._restart_allowed_for != outage.resource:
                        self._restart_allowed_for = outage.resource
                        logger.warning(f"{self.log_identity} {outage.resource} accepts connections but has not recovered after {outage.duration:.0f}s; health check failures now count towards a restart")
                    continue
                if self._restart_deferred_for != outage.resource:
                    self._restart_deferred_for = outage.resource
                    logger.info(f"{self.log_identity} Health check failures will not trigger a restart while {outage.resource} is unavailable (a restart cannot fix it)")
                self._health_check_failures = 0
                return True
        self._restart_deferred_for = None
        return False

    @staticmethod
    async def _is_reachable(resource: str) -> bool:
        """Return ``True`` if the ``scheme://host:port`` *resource* accepts a TCP connection."""
        parts = urlsplit(resource)
        if not parts.hostname or not parts.port:
            return False
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(parts.hostname, parts.port), timeout=active_config.health_check.timeout)
        except (OSError, TimeoutError):
            return False
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass
        return True

    @classmethod
    async def clean(cls) -> None:
        """Clean up the monitor service (clears retained MQTT health topics)."""
        service = cls([])
        try:
            client_id = f"{active_config.mqtt.client_id_prefix}_Monitor"
            client, handler = await mqtt_setup(client_id, None, asyncio.get_running_loop())
            try:
                for topic in (service._health_state_topic, service._health_attributes_topic):
                    logger.debug(f"MonitorService: Removing topic {topic}")
                    info = client.publish(topic, b"", qos=1, retain=True)
                    if info.rc == mqtt.MQTT_ERR_SUCCESS:
                        info.wait_for_publish(timeout=5.0)
                        logger.info(f"MonitorService: Topic {topic} removed successfully")
                    else:
                        logger.error(f"MonitorService: Failed to clean topic {topic}")
            except (OSError, UnicodeError, MQTTException, TypeError, ValueError) as exc:
                logger.warning(f"MonitorService: Failed to clean topics: {exc}")
            finally:
                await mqtt_teardown(client, handler)
        except (OSError, UnicodeError, MQTTException, TypeError, ValueError) as exc:
            logger.warning(f"MonitorService: MQTT connection failed ({exc}) — cleaned disk only")
            return

    async def on_ha_state_change(self, transport: Any, mqtt_client: mqtt.Client, ha_state: str, source: str, mqtt_handler: MqttHandler) -> bool:
        """Handle Home Assistant state updates.

        Args:
            transport: Optional Modbus client instance.
            mqtt_client: MQTT client instance.
            ha_state: Home Assistant state payload.
            source: MQTT topic source for the update.
            mqtt_handler: MQTT handler coordinating subscriptions and dispatch.

        Returns:
            Always ``True`` for this service.
        """

        return True

    async def on_topic_update(self, transport: Any, mqtt_client: mqtt.Client, value: str, source: str, mqtt_handler: MqttHandler) -> bool:
        """Update the ``last_seen`` timestamp for a monitored topic.

        Args:
            transport: Optional Modbus client instance.
            mqtt_client: MQTT client instance.
            value: Received MQTT payload.
            source: Topic that emitted the payload.
            mqtt_handler: MQTT handler coordinating subscriptions and dispatch.

        Returns:
            ``True`` if the topic is known and was updated; otherwise ``False``.
        """

        if source in self._topics:
            sensor = self._topics[source]
            if sensor.notified:
                logger.info(f"{self.log_identity} '{sensor.name}' seen after {sensor.overdue}s (scan_interval={sensor.scan_interval}s {source=})")
            state: float | str | None
            if value == "":
                state = sensor.last_state
            else:
                try:
                    state = float(value)
                except ValueError:
                    state = value
            async with self._lock:
                sensor.last_seen = time.time()
                sensor.last_state = state
                sensor.notified = False
            return True
        else:
            logger.warning(f"{self.log_identity} updated from  topic {source}, but topic is not registered !!!")
        return False

    def on_commencement(self, transport: Any, mqtt_client: mqtt.Client) -> None:
        """Log when the monitor service has started.

        Args:
            transport: Optional Modbus client instance.
            mqtt_client: MQTT client instance.
        """
        diagnostics_registry.register("solar", self._collect_dashboard_states)

    def on_completion(self, transport: Any, mqtt_client: mqtt.Client) -> None:
        """Log when the monitor service has stopped and clear stale health messages.

        Args:
            transport: Optional Modbus client instance.
            mqtt_client: MQTT client instance.
        """

        logger.info(f"{self.log_identity} Service Completed: Flagged as offline ({self.online=})")
        try:
            if mqtt_client:
                mqtt_client.publish(self._health_state_topic, b"", qos=1, retain=True)
                mqtt_client.publish(self._health_attributes_topic, b"", qos=1, retain=True)
                logger.debug(f"{self.log_identity} Cleared health topics on completion")
        except (OSError, UnicodeError, MQTTException, TypeError, ValueError) as ex:
            logger.warning(f"{self.log_identity} Failed to clear health payload: {ex}")

    def publish_availability(
        self,
        mqtt_client: mqtt.Client,
        ha_state: bytes | str,
        qos: int = 2,
        *,
        propagate: bool = True,
    ) -> None:
        """No-op availability publisher for the monitor service.

        Args:
            mqtt_client: MQTT client instance.
            ha_state: Optional Home Assistant state.
            qos: Requested MQTT quality-of-service level.
            propagate: Whether to publish availability for child devices.
        """

    def publish_discovery(self, mqtt_client: mqtt.Client, clean: bool = False) -> mqtt.MQTTMessageInfo | None:
        """No-op discovery publisher for the monitor service.

        Args:
            mqtt_client: MQTT client instance.
            clean: Whether discovery messages should be removed.

        Returns:
            ``None`` because discovery is not published for this service.
        """

    async def publish_discovery_async(self, mqtt_client: mqtt.Client, clean: bool = False) -> mqtt.MQTTMessageInfo | None:
        """No-op: discovery is not published for this service."""
        return None

    def schedule(self, transport: Any, mqtt_client: mqtt.Client) -> list[Awaitable[None]]:
        """Return the monitor coroutine(s) to schedule for this service.

        Args:
            modbus_client: Modbus client instance (unused).
            mqtt_client: MQTT client instance.

        Returns:
            A list with a single monitor coroutine, or an empty list if performing no functions.
        """
        is_enabled = active_config.health_check.enabled or is_docker()
        if not is_enabled and not self._monitor_topic_updates:
            return []
        return [self._monitor(mqtt_client)]

    def subscribe(self, mqtt_client: mqtt.Client, mqtt_handler: MqttHandler) -> None:
        """Subscribe to all publishable readable sensor state topics and clear health checks if disabled.

        Args:
            mqtt_client: MQTT client used for subscriptions.
            mqtt_handler: Helper used to register topic callbacks.
        """
        is_enabled = active_config.health_check.enabled or is_docker()
        if not is_enabled:
            logger.info(f"{self.log_identity} Health check disabled, clearing retained health messages")
            try:
                mqtt_client.publish(self._health_state_topic, b"", qos=1, retain=True)
                mqtt_client.publish(self._health_attributes_topic, b"", qos=1, retain=True)
            except (OSError, UnicodeError, MQTTException, TypeError, ValueError) as ex:
                logger.warning(f"{self.log_identity} Failed to clear health payload on subscribe: {ex}")
        if not self._monitor_topic_updates:
            logger.debug(
                f"{self.log_identity} Topic-overdue monitoring disabled (monitor_topic_updates={active_config.monitor_topic_updates} repeated_state_publish_interval={active_config.repeated_state_publish_interval})"
            )
            return

        for d in self._devices:
            device = d.log_identity
            sensors = 0
            for s in [sensor for sensor in d.get_all_sensors().values() if isinstance(sensor, (DerivedSensor, ReadableSensorMixin)) and sensor.publishable]:  # non-monitorable sensors are still tracked for the dashboard; _is_health_relevant excludes them from overdue checks
                sensor = s.log_identity
                scan_interval = s.scan_interval if isinstance(s, ReadableSensorMixin) else max([src.scan_interval for src in s.bound_source_sensors if isinstance(src, ReadableSensorMixin)], default=600)
                unit = s.unit
                topic = s.state_topic
                if topic in self._topics:
                    logger.error(f"{self.log_identity} Sensor '{device} - {sensor}' has the same topic as '{self._topics[topic].name}' ({topic=}) ????")
                else:
                    self._topics[topic] = MonitoredSensor(
                        device_name=device,
                        sensor_name=sensor,
                        description=s.name,
                        scan_interval=scan_interval,
                        unit=str(unit) if unit else None,
                    )
                    self._topic_sensors[topic] = s
                    sensors += 1
                    mqtt_handler.register(mqtt_client, topic, handler=self.on_topic_update)
            if sensors > 0:
                logger.debug(f"{self.log_identity} Monitoring {sensors} topic{'s' if sensors > 1 else ''} for {d.log_identity}")
        logger.info(f"{self.log_identity} Subscribed to {len(self._topics)} topics")
