"""Core Sensor class and foundational mixins."""

from __future__ import annotations

import abc
import asyncio
import html
import json
import logging
import re
import time
from collections import deque
from dataclasses import asdict, is_dataclass
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import TYPE_CHECKING, Any, ClassVar, cast

import paho.mqtt.client as mqtt
from pymodbus.exceptions import ModbusException
from pymodbus.pdu import ExceptionResponse

from sigenergy2mqtt.cloud.exceptions import CloudControlUnavailableError
from sigenergy2mqtt.common import DeviceClass, ProtocolVersion, StateClass
from sigenergy2mqtt.common.outage import OutageTracker
from sigenergy2mqtt.config import active_config
from sigenergy2mqtt.config.models import RegisterAccess
from sigenergy2mqtt.i18n import _t
from sigenergy2mqtt.modbus import ModbusDataType
from sigenergy2mqtt.mqtt import MqttHandler
from sigenergy2mqtt.persistence import Category, state_store

from .constants import (
    _DEFAULT_STATE_HISTORY_SIZE,
    DiscoveryKeys,
    SensorAttribute,
    SensorAttributeKeys,
    _sanitize_path_component,
)
from .sanity_check import SanityCheck, SanityCheckException

if TYPE_CHECKING:
    from .derived import DerivedSensor

logger = logging.getLogger(__name__)


def _transport_outage(transport: Any) -> OutageTracker | None:
    """Return the outage tracker of *transport*, if it has one."""
    outage = getattr(transport, "outage", None)
    return outage if isinstance(outage, OutageTracker) else None


# =============================================================================


class SensorDebuggingMixin:
    """Mixin that adds debug logging capability to sensors."""

    def __init__(self, **kwargs):
        self.debug_logging: bool = cast(bool, kwargs.get("debug_logging", active_config.sensor_debug_logging))
        super().__init__(**kwargs)


class TypedSensorMixin:
    """Mixin that adds Modbus data type validation to sensors.

    Ensures sensors specify a valid ModbusDataType during initialization.
    This mixin should be used before other sensor base classes in the MRO.
    """

    def __init__(self, **kwargs):
        if "data_type" not in kwargs:
            raise AssertionError("Missing required parameter: data_type")

        if kwargs["data_type"] not in ModbusDataType:
            raise AssertionError(f"Invalid data type {kwargs['data_type']}")

        self.data_type: ModbusDataType = kwargs.pop("data_type")
        super().__init__(**kwargs)


# =============================================================================
# Base Sensor Class
# =============================================================================


class Sensor(SensorDebuggingMixin, dict[str, SensorAttribute], abc.ABC):
    """Base class for all sensors in the Sigenergy2MQTT system.

    This class provides core functionality for:
    - MQTT topic configuration and discovery
    - State management and history
    - Sensor value validation and transformation
    - Publishing state to MQTT brokers
    - Attribute management for Home Assistant integration

    """

    #: The class whose translations supply this sensor's ``options`` labels, when
    #: it shares another sensor's options (e.g. the same enum read from the cloud).
    options_translation_class: ClassVar[str | None] = None

    @property
    def _options_translation_prefix(self) -> str:
        return f"{self.options_translation_class or self.__class__.__name__}.options"

    # Class-level tracking of used IDs (intentional shared state)
    _used_object_ids: ClassVar[dict[str, str]] = {}
    _used_unique_ids: ClassVar[dict[str, str]] = {}
    _individual_availability: ClassVar[bool] = True
    # Set when the last failure was suppressed because its transport reported an
    # outage, so that the recovery message is also demoted (instance-level once set).
    _failed_during_outage: bool = False

    def __init__(
        self,
        name: str,
        unique_id: str,
        object_id: str,
        unit: str | None,
        device_class: DeviceClass | None,
        state_class: StateClass | None,
        icon: str | None,
        gain: float | None,
        precision: int | None,
        protocol_version: ProtocolVersion = ProtocolVersion.V2_4,
        **kwargs,
    ):
        # Validate unique_id
        self._validate_unique_id(unique_id)

        # Validate object_id
        self._validate_object_id(object_id)

        # Validate icon format
        if icon is not None and not icon.startswith("mdi:"):
            raise AssertionError(f"{self.__class__.__name__} icon {icon} does not start with 'mdi:'")

        # Validate protocol version
        if not isinstance(protocol_version, ProtocolVersion):
            raise TypeError(f"{self.__class__.__name__} protocol_version '{protocol_version}' is invalid")

        super().__init__(**kwargs)

        # Register IDs
        self._used_unique_ids[unique_id] = self.__class__.__name__
        self._used_object_ids[object_id] = self.__class__.__name__

        self._protocol_version = protocol_version

        # Initialize dict properties
        self[DiscoveryKeys.PLATFORM] = "sensor"
        self[DiscoveryKeys.NAME] = _t(f"{self.__class__.__name__}.name", name, self.debug_logging, **kwargs)
        self[DiscoveryKeys.OBJECT_ID] = object_id
        self[DiscoveryKeys.UNIQUE_ID] = unique_id
        self[DiscoveryKeys.DEVICE_CLASS] = device_class
        self[DiscoveryKeys.ICON] = icon
        self[DiscoveryKeys.STATE_CLASS] = state_class
        self[DiscoveryKeys.UNIT_OF_MEASUREMENT] = unit
        self[DiscoveryKeys.DISPLAY_PRECISION] = precision
        self[DiscoveryKeys.ENABLED_BY_DEFAULT] = active_config.home_assistant.enabled_by_default

        self._gain: float | None = gain

        self._state_topic_dict_key: str | None = None

        # Publishing state
        self._attributes_published: bool = False
        self._publish_raw: bool = False
        self._publishable: bool = True
        self._monitorable: bool = True

        # Use sanitized unique_id for persistence key
        self._publish_persistence_key: str = f"{_sanitize_path_component(unique_id)}.publishable"

        # State history - use deque for efficient bounded collection
        self._states: deque[tuple[float, Any]] = deque(maxlen=_DEFAULT_STATE_HISTORY_SIZE)
        # State history accepted for MQTT publishing. `_states` also contains
        # unchanged successful readings so derived sensors can integrate each
        # acquired sample independently of repeat-publish suppression.
        self._published_states: deque[tuple[float, Any]] = deque(maxlen=_DEFAULT_STATE_HISTORY_SIZE)
        self._last_successful_read_time: float | None = None
        self._previous_successful_read_time: float | None = None
        self._update_generation: int = 0
        self._last_propagated_generation: int = 0
        self._read_failed: bool = False
        # Whether the latest read failed. Unlike `_read_failed`, which each publish
        # attempt resets, and `_failures`, which only a published state resets,
        # this is cleared by the next successful read and nothing else.
        self._read_error: bool = False

        # Failure tracking
        self._failures: int = 0
        self._max_failures: int = 10
        self._max_failures_retry_interval: int = 0
        self._next_retry: float | None = None
        # Consecutive sanity check failures. These are counted whether or not
        # sanity_check_failures_increment is enabled: once max_failures is
        # reached the sensor is in error and is not published until a restart.
        self._sanity_check_failures: int = 0
        self._sanity_check_disabled: bool = False

        # MQTT configuration
        self._qos: int = 0
        self._retain: bool = False

        # Public attributes
        self.availability_state: str | bytes | None = None
        self.availability_topic: str | None = None
        self.derived_sensors: dict[str, DerivedSensor] = {}
        self.force_publish: bool = False
        self.name: str = str(self[DiscoveryKeys.NAME])
        self.object_id: str = object_id
        self.parent_device: Any = None
        self.precision: int | None = precision
        self.sleeper_task: asyncio.Task[None] | None = None
        self.state_class: StateClass | None = state_class
        self.unit: str | None = unit
        self.unique_id: str = unique_id

        # Cached log identity (refreshed by subclasses/mixins when needed)
        self._log_identity: str = ""
        self.refresh_log_identity()

        # Sanity checking
        self.sanity_check: SanityCheck = SanityCheck(
            unit=unit,
            device_class=device_class,
            state_class=state_class,
            gain=gain,
            precision=precision,
            data_type=getattr(self, "data_type", None),
            delta=None,
        )

        # Have to apply sensor overrides AFTER sanity check because overrides can apply to it
        self.apply_sensor_overrides()
        if self.debug_logging:
            logger.debug(f"{self.log_identity} {self.sanity_check}")

        if device_class is not None:
            if device_class == DeviceClass.ENERGY and state_class == StateClass.MEASUREMENT:
                logger.error(f"{self.log_identity} state class '{state_class.name}' is not valid for device class '{device_class.name}'")
            if not DeviceClass.is_valid_unit(device_class, unit):
                logger.error(f"{self.log_identity} unit '{unit}' is not valid for device class '{device_class.name}'")

    def _validate_unique_id(self, unique_id: str) -> None:
        """Validate that unique_id is not duplicated and has correct prefix.

        Args:
            unique_id: The unique identifier to validate

        Raises:
            ValueError: If validation fails
        """
        if unique_id in self._used_unique_ids and self._used_unique_ids[unique_id] != self.__class__.__name__:
            raise AssertionError(f"{self.__class__.__name__} unique_id {unique_id} has already been used for class {self._used_unique_ids[unique_id]}")

        if not unique_id.startswith(active_config.home_assistant.unique_id_prefix):
            raise AssertionError(f"{self.__class__.__name__} unique_id {unique_id} does not start with '{active_config.home_assistant.unique_id_prefix}'")

    def _validate_object_id(self, object_id: str) -> None:
        """Validate that object_id is not duplicated and has correct prefix.

        Args:
            object_id: The object identifier to validate

        Raises:
            ValueError: If validation fails
        """
        if object_id in self._used_object_ids and self._used_object_ids[object_id] != self.__class__.__name__:
            raise AssertionError(f"{self.__class__.__name__} object_id {object_id} has already been used for class {self._used_object_ids[object_id]}")

        if not object_id.startswith(active_config.home_assistant.entity_id_prefix):
            raise AssertionError(f"{self.__class__.__name__} object_id {object_id} does not start with '{active_config.home_assistant.entity_id_prefix}'")

    # =========================================================================
    # Properties
    # =========================================================================

    @property
    def device_class(self) -> DeviceClass:
        """Get the device class of this sensor."""
        return cast(DeviceClass, self[DiscoveryKeys.DEVICE_CLASS])

    @property
    def gain(self) -> float:
        """Get the gain multiplier for this sensor (default 1.0)."""
        return 1.0 if self._gain is None else self._gain

    @gain.setter
    def gain(self, value: float | None):
        """Set the gain multiplier for this sensor."""
        self._gain = value

    @property
    def latest_interval(self) -> float | None:
        """Get time interval between last two states in seconds."""
        return None if len(self._states) < 2 else self._states[-1][0] - self._states[-2][0]

    @property
    def last_successful_read_time(self) -> float | None:
        """Get the timestamp of the most recent successful source read."""
        return self._last_successful_read_time

    @property
    def previous_successful_read_time(self) -> float | None:
        """Get the timestamp of the successful source read before the latest one."""
        return self._previous_successful_read_time

    @property
    def successful_read_interval(self) -> float | None:
        """Get the interval between the two most recent successful reads."""
        if self._last_successful_read_time is None or self._previous_successful_read_time is None:
            return None
        return self._last_successful_read_time - self._previous_successful_read_time

    @property
    def update_generation(self) -> int:
        """Get the monotonically increasing successful-update generation."""
        return self._update_generation

    def mark_successful_read(self) -> None:
        """Record a successful acquisition, including unchanged values."""
        now = time.time()
        self._previous_successful_read_time = self._last_successful_read_time
        self._last_successful_read_time = now
        self._update_generation += 1
        self._read_failed = False
        self._read_error = False

    def mark_read_failed(self) -> None:
        """Record an unsuccessful read that did not raise an exception."""
        self._read_failed = True
        self._read_error = True

    def is_read_current(self, max_age: float) -> bool:
        """Return whether the latest state comes from a healthy, recent read.

        The latest state is retained after a failed read, so it is only current
        when no read has failed since the last successful read, and that read
        happened within ``max_age`` seconds. This reflects read health only:
        it does not depend on whether the state was published.
        """
        if self._read_error or self._last_successful_read_time is None:
            return False
        return time.time() - self._last_successful_read_time <= max_age

    @property
    def latest_raw_state(self) -> Any:
        """Get the most recent raw state value."""
        return None if len(self._states) == 0 else self._states[-1][1]

    @latest_raw_state.setter
    def latest_raw_state(self, value: Any) -> None:
        """Update the most recent raw state value."""
        if len(self._states) > 0:
            latest = self._states.pop()
            self._states.append((latest[0], value))

    @property
    def latest_time(self) -> float:
        """Get timestamp of most recent state."""
        return 0 if len(self._states) == 0 else self._states[-1][0]

    @property
    def previous_time(self) -> float:
        """Get timestamp of previous state."""
        return 0 if len(self._states) < 2 else self._states[-2][0]

    @property
    def previous_raw_state(self) -> Any:
        """Get previous raw state value."""
        return None if len(self._states) < 2 else self._states[-2][1]

    @property
    def state_count(self) -> int:
        """Get number of currently buffered states."""
        return len(self._states)

    def _build_log_identity(self) -> str:
        """Build a stable sensor identity for log prefixes."""
        device_address = getattr(self, "device_address", "247")
        plant_index = getattr(self, "plant_index", "n/a")

        suffix_parts = [
            f"plant={plant_index}",
            f"dev={device_address}",
        ]

        phase = getattr(self, "phase", None)
        if phase is not None:
            suffix_parts.append(f"phase={str(phase).strip()}")

        slot = getattr(self, "slot", None)
        if slot is not None:
            suffix_parts.append(f"slot={slot}")

        sli = getattr(self, "smart_load_index", None)
        if sli is not None:
            suffix_parts.append(f"idx={sli}")

        string = getattr(self, "string_number", None)
        if string is not None:
            suffix_parts.append(f"string={string}")

        return f"{self.__class__.__name__}[{','.join(suffix_parts)}]"

    def refresh_log_identity(self) -> None:
        """Refresh cached log identity after discriminator attributes change."""
        self._log_identity = self._build_log_identity()

    @property
    def log_identity(self) -> str:
        """Get cached log identity for this sensor."""
        return self._log_identity

    @property
    def protocol_version(self) -> ProtocolVersion:
        """Get the protocol version this sensor was introduced in."""
        return self._protocol_version if self._protocol_version else ProtocolVersion.N_A

    @protocol_version.setter
    def protocol_version(self, protocol_version: ProtocolVersion | float):
        """Set the protocol version this sensor was introduced in."""
        if isinstance(protocol_version, ProtocolVersion):
            self._protocol_version = protocol_version
        elif isinstance(protocol_version, float):
            # Floats cannot distinguish e.g. 2.1 from 2.10; no V2.1 exists, so the mapping is unambiguous
            protocol = {float(p.value): p for p in ProtocolVersion}.get(protocol_version)
            if protocol is None:
                raise AssertionError(f"{self.log_identity}: Invalid protocol_version '{protocol_version}'")
            self._protocol_version = protocol
        else:
            raise TypeError(f"{self.log_identity}: protocol_version must be ProtocolVersion or float, got {type(protocol_version)}")

    @property
    def publishable(self) -> bool:
        """Check if this sensor should be published to MQTT."""
        return self._publishable

    @publishable.setter
    def publishable(self, value: bool):
        """Set whether this sensor should be published to MQTT."""
        if not isinstance(value, bool):
            raise TypeError(f"{self.log_identity}.publishable must be a bool")

        if self._publishable == value:
            if self.debug_logging:
                logger.debug(f"{self.log_identity}.publishable unchanged ({value})")
        else:
            self._publishable = value
            logger.debug(f"{self.log_identity}.publishable set to {value}")

    @property
    def monitorable(self) -> bool:
        """Check if this sensor should be registered for overdue health checks."""
        return self._monitorable

    @monitorable.setter
    def monitorable(self, value: bool):
        """Set whether this sensor should be registered for overdue health checks."""
        if not isinstance(value, bool):
            raise TypeError(f"{self.log_identity}.monitorable must be a bool")

        if self._monitorable == value:
            if self.debug_logging:
                logger.debug(f"{self.log_identity}.monitorable unchanged ({value})")
        else:
            self._monitorable = value
            logger.debug(f"{self.log_identity}.monitorable set to {value}")

    @property
    def sanity_check_failing(self) -> bool:
        """Whether the latest state acquisition(s) were rejected by the sanity check.

        True from the first sanity check failure until a valid state is acquired,
        and permanently (until restart) once the sensor has been disabled because
        of repeated sanity check failures. A value rejected by the sanity check
        says nothing about the health of the service, so the monitor does not
        treat the sensor's topic as overdue while this is True.
        """
        return self._sanity_check_failures > 0 or self._sanity_check_disabled

    @property
    def sanity_check_disabled(self) -> bool:
        """Whether publishing is disabled until restart because of repeated sanity check failures."""
        return self._sanity_check_disabled

    @property
    def publish_raw(self) -> bool:
        """Check if raw values should be published alongside processed values."""
        return self._publish_raw

    @publish_raw.setter
    def publish_raw(self, value: bool):
        """Set whether raw values should be published."""
        if not isinstance(value, bool):
            raise TypeError(f"{self.log_identity}.publish_raw must be a bool")

        if self._publish_raw == value:
            if self.debug_logging:
                logger.debug(f"{self.log_identity}.publish_raw unchanged ({value})")
        else:
            self._publish_raw = value
            logger.debug(f"{self.log_identity}.publish_raw set to {value}")

    @property
    def raw_state_topic(self) -> str:
        """Get the MQTT topic for publishing raw state values."""
        return cast(str, self[DiscoveryKeys.RAW_STATE_TOPIC])

    @property
    def state_topic(self) -> str:
        """Get the MQTT topic for publishing processed state values."""
        return cast(str, self[DiscoveryKeys.STATE_TOPIC])

    @property
    def state_topic_dict_key(self) -> str | None:
        """Get the name of the key in the state value dict that will be appended to the state topic for Home Assistant discovery."""
        return getattr(self, "_state_topic_dict_key", None)

    @state_topic_dict_key.setter
    def state_topic_dict_key(self, value: str | None):
        """Set the name of the key in the state value dict that will be appended to the state topic for Home Assistant discovery."""
        if not isinstance(value, str) and value is not None:
            raise TypeError(f"{self.log_identity}.state_topic_dict_key must be a string or None")

        if DiscoveryKeys.STATE_TOPIC in self:
            raise AssertionError(f"{self.log_identity}.state_topic_dict_key cannot be set when STATE_TOPIC has already been set")

        if self._state_topic_dict_key == value:
            if self.debug_logging:
                logger.debug(f"{self.log_identity}.state_topic_dict_key unchanged ({value})")
        else:
            self._state_topic_dict_key = value
            logger.debug(f"{self.log_identity}.state_topic_dict_key set to {value}")

    # =========================================================================
    # Abstract Methods
    # =========================================================================

    @abc.abstractmethod
    async def _update_internal_state(self, **kwargs) -> bool | Exception | ExceptionResponse:
        """Retrieve current state and update internal state history.

        Args:
            **kwargs: Implementation-specific arguments.

        Returns:
            True if state was updated, False otherwise, or Exception on error.
        """

    # =========================================================================
    # Public Methods
    # =========================================================================

    def add_derived_sensor(self, sensor: DerivedSensor) -> None:
        """Add a derived sensor that depends on this sensor's values.

        Args:
            sensor: The derived sensor to add
        """

        self.derived_sensors[sensor.unique_id or sensor.__class__.__name__] = sensor

    def apply_device_overrides(self, registers: RegisterAccess | None) -> None:
        """Apply device-level publishable overrides.

        Args:
            registers: Register access configuration for this device
        """
        if not self.publishable:
            if self.debug_logging:
                logger.debug(f"{self.log_identity} Device overrides not applied (publishable={self.publishable})")
        elif registers:
            # Check for remote EMS override
            if registers.no_remote_ems and (getattr(self, "_remote_ems", None) is not None or getattr(self, "address", None) in (40029, 40162)):  # Remote EMS (40029), Remote EMS power limit global enable (40162)
                if self.debug_logging:
                    logger.debug(f"{self.log_identity} Applying device 'no-remote-ems' override ({registers.no_remote_ems})")
                self.publishable = False
                return

            # Check read/write permissions via MRO class names to be robust against reimports and test mocks
            mro_names = {base.__name__ for base in self.__class__.__mro__}
            is_writable = "WriteableSensorMixin" in mro_names
            is_readable = "ReadableSensorMixin" in mro_names or "DerivedSensor" in mro_names
            is_write_only = "WriteOnlySensor" in mro_names

            if is_writable and not is_write_only:
                if not registers.read_write:
                    if self.debug_logging:
                        logger.debug(f"{self.log_identity} Applying device 'read-write' override ({registers.read_write})")
                    self.publishable = registers.read_write
            elif is_readable:
                if not registers.read_only:
                    if self.debug_logging:
                        logger.debug(f"{self.log_identity} Applying device 'read-only' override ({registers.read_only})")
                    self.publishable = registers.read_only
            elif is_write_only:
                if not registers.write_only:
                    if self.debug_logging:
                        logger.debug(f"{self.log_identity} Applying device 'write-only' override ({registers.write_only})")
                    self.publishable = registers.write_only
            else:
                logger.warning(f"{self.log_identity} Failed to determine superclass to apply device publishable overrides")
        elif self.debug_logging:
            logger.debug(f"{self.log_identity} Device overrides not applied (RegisterAccess=None)")

    def apply_sensor_overrides(self):
        """Apply configuration overrides"""
        # Pre-compile regex patterns for efficiency
        identifier_patterns = {identifier: re.compile(identifier) for identifier in active_config.sensor_overrides}

        for identifier, pattern in identifier_patterns.items():
            if self._matches_override_pattern(pattern):
                self._apply_override(identifier, active_config.sensor_overrides[identifier])

    def _matches_override_pattern(self, pattern: re.Pattern) -> bool:
        """Check if this sensor matches an override pattern.

        Args:
            pattern: Compiled regex pattern to match against

        Returns:
            True if pattern matches class name, object_id, or unique_id
        """
        return bool(pattern.search(self.__class__.__name__) or pattern.search(self.object_id) or pattern.search(self.unique_id))

    def _apply_override(self, identifier: str, overrides: dict) -> None:
        """Apply a specific override configuration.

        Args:
            identifier: The override identifier
            overrides: Dictionary of override values
        """
        override_handlers = {
            "debug-logging": self._override_debug_logging,
            "gain": self._override_gain,
            "icon": self._override_icon,
            "max-failures": self._override_max_failures,
            "max-failures-retry-interval": self._override_max_failures_retry_interval,
            "precision": self._override_precision,
            "monitorable": self._override_monitorable,
            "publishable": self._override_publishable,
            "publish-raw": self._override_publish_raw,
            "sanity-check-delta": self._override_sanity_check_delta,
            "sanity-check-max-value": self._override_sanity_check_max,
            "sanity-check-min-value": self._override_sanity_check_min,
            "unit-of-measurement": self._override_unit,
            "device-class": self._override_device_class,
            "state-class": self._override_state_class,
            "name": self._override_name,
            "qos": self._override_qos,
            "retain": self._override_retain,
        }

        for key, handler in override_handlers.items():
            if key in overrides:
                handler(identifier, overrides[key])

    def _override_debug_logging(self, identifier: str, value: bool) -> None:
        """Apply debug logging override."""
        if self.debug_logging != value:
            self.debug_logging = value
            logger.debug(f"{self.log_identity} Applying {identifier} 'debug-logging' override ({value})")

    def _override_gain(self, identifier: str, value: float) -> None:
        """Apply gain override."""
        if self._gain != value:
            logger.debug(f"{self.log_identity} Applying {identifier} 'gain' override ({value})")
            self._gain = value

    def _override_icon(self, identifier: str, value: str) -> None:
        """Apply icon override."""
        if self[DiscoveryKeys.ICON] != value:
            logger.debug(f"{self.log_identity} Applying {identifier} 'icon' override ({value})")
            self[DiscoveryKeys.ICON] = value

    def _override_max_failures(self, identifier: str, value: int) -> None:
        """Apply max failures override."""
        if self._max_failures != value:
            logger.debug(f"{self.log_identity} Applying {identifier} 'max-failures' override ({value})")
            self._max_failures = value

    def _override_max_failures_retry_interval(self, identifier: str, value: int) -> None:
        """Apply max failures retry interval override."""
        if self._max_failures_retry_interval != value:
            logger.debug(f"{self.log_identity} Applying {identifier} 'max-failures-retry-interval' override ({value})")
            self._max_failures_retry_interval = value

    def _override_precision(self, identifier: str, value: int) -> None:
        """Apply precision override."""
        if self.precision != value:
            logger.debug(f"{self.log_identity} Applying {identifier} 'precision' override ({value})")
            self.precision = value
            self[DiscoveryKeys.DISPLAY_PRECISION] = self.precision

    def _override_publishable(self, identifier: str, value: bool) -> None:
        """Apply publishable override."""
        if self.publishable != value:
            logger.debug(f"{self.log_identity} Applying {identifier} 'publishable' override ({value})")
            self.publishable = value

    def _override_monitorable(self, identifier: str, value: bool) -> None:
        """Apply monitorable override."""
        if self.monitorable != value:
            logger.debug(f"{self.log_identity} Applying {identifier} 'monitorable' override ({value})")
            self.monitorable = value

    def _override_publish_raw(self, identifier: str, value: bool) -> None:
        """Apply publish-raw override."""
        if self.publish_raw != value:
            logger.debug(f"{self.log_identity} Applying {identifier} 'publish-raw' override ({value})")
            self.publish_raw = value

    def _override_sanity_check_delta(self, identifier: str, value: bool) -> None:
        """Apply sanity check delta override."""
        if self.sanity_check.delta != value:
            logger.debug(f"{self.log_identity} Applying {identifier} 'sanity-check-delta' override ({value})")
            self.sanity_check.delta = value

    def _override_sanity_check_max(self, identifier: str, value: float) -> None:
        """Apply sanity check max value override."""
        if self.sanity_check.max_raw != value:
            logger.debug(f"{self.log_identity} Applying {identifier} 'sanity-check-max-value' override ({value})")
            self.sanity_check.max_raw = value

    def _override_sanity_check_min(self, identifier: str, value: float) -> None:
        """Apply sanity check min value override."""
        if self.sanity_check.min_raw != value:
            logger.debug(f"{self.log_identity} Applying {identifier} 'sanity-check-min-value' override ({value})")
            self.sanity_check.min_raw = value

    def _override_unit(self, identifier: str, value: str) -> None:
        """Apply unit of measurement override."""
        if self[DiscoveryKeys.UNIT_OF_MEASUREMENT] != value:
            logger.debug(f"{self.log_identity} Applying {identifier} 'unit-of-measurement' override ({value})")
            self[DiscoveryKeys.UNIT_OF_MEASUREMENT] = value

    def _override_device_class(self, identifier: str, value: DeviceClass) -> None:
        """Apply device class override."""
        if self[DiscoveryKeys.DEVICE_CLASS] != value:
            logger.debug(f"{self.log_identity} Applying {identifier} 'device-class' override ({value})")
            self[DiscoveryKeys.DEVICE_CLASS] = value

    def _override_state_class(self, identifier: str, value: StateClass) -> None:
        """Apply state class override."""
        if self[DiscoveryKeys.STATE_CLASS] != value:
            logger.debug(f"{self.log_identity} Applying {identifier} 'state-class' override ({value})")
            self[DiscoveryKeys.STATE_CLASS] = value

    def _override_name(self, identifier: str, value: str) -> None:
        """Apply name override."""
        if self[DiscoveryKeys.NAME] != value:
            logger.debug(f"{self.log_identity} Applying {identifier} 'name' override ({value})")
            self[DiscoveryKeys.NAME] = value

    def _override_qos(self, identifier: str, value: int) -> None:
        """Apply qos override."""
        if self._qos != value:
            logger.debug(f"{self.log_identity} Applying {identifier} 'qos' override ({value})")
            self._qos = value

    def _override_retain(self, identifier: str, value: bool) -> None:
        """Apply retain override."""
        if self._retain != value:
            logger.debug(f"{self.log_identity} Applying {identifier} 'retain' override ({value})")
            self._retain = value

    def configure_mqtt_topics(self, device_id: str) -> str:
        """Configure MQTT topics for this sensor.

        Args:
            device_id: The device identifier

        Returns:
            Base topic path
        """
        base = self._get_base_topic(device_id)

        self[DiscoveryKeys.STATE_TOPIC] = f"{base}/state" if self.state_topic_dict_key is None else f"{base}/state/{self.state_topic_dict_key}"
        self[DiscoveryKeys.RAW_STATE_TOPIC] = f"{base}/raw"
        self[DiscoveryKeys.JSON_ATTRIBUTES_TOPIC] = f"{base}/attributes"

        if active_config.home_assistant.enabled:
            self.availability_topic = f"{base}/availability" if self._individual_availability else None
            self[DiscoveryKeys.AVAILABILITY_MODE] = "all"
            availability: list[dict[str, str]] = [{"topic": f"{active_config.home_assistant.discovery_prefix}/device/{device_id}/availability"}]
            if self.availability_topic:
                availability.append({"topic": self.availability_topic})
            self[DiscoveryKeys.AVAILABILITY] = availability

        self._log_configured_topics()

        return base

    def _get_base_topic(self, device_id: str) -> str:
        """Get the base MQTT topic for this sensor.

        Args:
            device_id: The device identifier

        Returns:
            Base topic path
        """
        object_id = (
            getattr(  # Use original object_id for topic generation when active_config.home_assistant.enabled and active_config.home_assistant.sigenergy_local_modbus_naming, otherwise dashboard will be broken
                self,
                "_original_object_id",
                self.get(DiscoveryKeys.OBJECT_ID, getattr(self, "unique_id", "")),
            )
        )
        if active_config.home_assistant.enabled and not active_config.home_assistant.use_simplified_topics:
            platform = self.get(DiscoveryKeys.PLATFORM, "sensor")
            return f"{active_config.home_assistant.discovery_prefix}/{platform}/{device_id}/{object_id}"
        else:
            return f"sigenergy2mqtt/{object_id}"

    def _log_configured_topics(self) -> None:
        """Log the configured MQTT topics for debugging."""
        if self.debug_logging:
            logger.debug(f"{self.log_identity} Configured MQTT topics (HA={active_config.home_assistant.enabled} simplified={active_config.home_assistant.use_simplified_topics})")
            for key in (
                DiscoveryKeys.STATE_TOPIC,
                DiscoveryKeys.RAW_STATE_TOPIC,
                DiscoveryKeys.JSON_ATTRIBUTES_TOPIC,
                DiscoveryKeys.AVAILABILITY,
            ):
                if key in self:
                    logger.debug(f"{self.log_identity} >>> {key}={self[key]})")

    def clean_state(self, mqtt_client: mqtt.Client) -> None:
        """Clean up published sensor state."""
        for key in (DiscoveryKeys.STATE_TOPIC, DiscoveryKeys.RAW_STATE_TOPIC):
            if key in self:
                self._publish_message(mqtt_client, cast(str, self[key]), b"", qos=1)

    def get_attributes(self) -> dict[str, float | int | str]:
        """Get sensor attributes for MQTT publishing.

        Returns:
            Dictionary of sensor attributes
        """
        attributes: dict[str, float | int | str] = {}

        # Lazy imports to avoid circular dependencies
        from .mixins import ReadableSensorMixin, WriteableSensorMixin

        if not active_config.home_assistant.enabled:
            attributes[SensorAttributeKeys.NAME] = self.name
            if self.unit:
                attributes[SensorAttributeKeys.UNIT_OF_MEASUREMENT] = self.unit

        attributes[SensorAttributeKeys.SENSOR_CLASS] = self.__class__.__name__

        if self.protocol_version and self.protocol_version != ProtocolVersion.N_A:
            attributes[SensorAttributeKeys.SINCE_PROTOCOL] = f"V{self.protocol_version.value}"

        if self._gain:
            attributes[SensorAttributeKeys.GAIN] = self._gain

        if isinstance(self, ReadableSensorMixin):
            attributes[SensorAttributeKeys.SCAN_INTERVAL] = self.scan_interval

        if isinstance(self, WriteableSensorMixin):
            attributes[SensorAttributeKeys.UPDATE_TOPIC] = self.command_topic

        return attributes

    def get_discovery(self, mqtt_client: mqtt.Client) -> dict[str, dict[str, Any]]:
        """Get Home Assistant discovery configuration.

        Args:
            mqtt_client: MQTT client for publishing messages

        Returns:
            Dictionary of discovery configurations by unique_id
        """
        if DiscoveryKeys.STATE_TOPIC not in self:
            raise RuntimeError(f"{self.log_identity} MQTT topics are not configured")

        if self.debug_logging:
            logger.debug(f"{self.log_identity} Getting discovery")

        components = self._clean_discovery_components(self.get_discovery_components())

        # Handle unpublishable sensors
        if self.publishable and not active_config.clean:
            self._cleanup_persistent_state_file()
        else:
            components = self._handle_unpublishable_discovery(mqtt_client, components)

        return components

    async def get_discovery_async(self, mqtt_client: mqtt.Client) -> dict[str, dict[str, Any]]:
        """Build discovery configuration without blocking the device event loop."""
        if DiscoveryKeys.STATE_TOPIC not in self:
            raise RuntimeError(f"{self.log_identity} MQTT topics are not configured")

        if self.debug_logging:
            logger.debug(f"{self.log_identity} Getting discovery")

        components = self._clean_discovery_components(self.get_discovery_components())
        if self.publishable and not active_config.clean:
            await state_store.delete(Category.SENSOR, self._publish_persistence_key)
            if self.debug_logging:
                logger.debug(f"{self.log_identity} Removed persistence for {self._publish_persistence_key} (publishable={self.publishable} clean={active_config.clean})")
            return components

        return await self._handle_unpublishable_discovery_async(mqtt_client, components)

    @staticmethod
    def _clean_discovery_components(components: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """Remove internal keys and normalize component entity IDs."""
        for config in components.values():
            if DiscoveryKeys.OBJECT_ID in config:
                config[DiscoveryKeys.DEFAULT_ENTITY_ID] = f"{config[DiscoveryKeys.PLATFORM]}.{config[DiscoveryKeys.OBJECT_ID]}"
                del config[DiscoveryKeys.OBJECT_ID]
            if DiscoveryKeys.RAW_STATE_TOPIC in config:
                del config[DiscoveryKeys.RAW_STATE_TOPIC]
        return components

    async def _handle_unpublishable_discovery_async(self, mqtt_client: mqtt.Client, components: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """Apply persistence cleanup for an unpublishable sensor asynchronously."""
        self._clear_retained_attributes(mqtt_client)
        persisted = await state_store.load(Category.SENSOR, self._publish_persistence_key)
        components, save_marker = self._unpublishable_components(components, persisted)
        if save_marker:
            await state_store.save(Category.SENSOR, self._publish_persistence_key, "0")
            self._log_unpublished_components(components)
        return components

    def _clear_retained_attributes(self, mqtt_client: mqtt.Client) -> None:
        """Clear retained attributes of an unpublishable sensor."""
        if DiscoveryKeys.JSON_ATTRIBUTES_TOPIC in self:
            self._publish_message(mqtt_client, cast(str, self[DiscoveryKeys.JSON_ATTRIBUTES_TOPIC]), b"", qos=1, retain=True)
            if self.debug_logging:
                logger.debug(f"{self.log_identity} unpublished - removed any retained messages in topic {self[DiscoveryKeys.JSON_ATTRIBUTES_TOPIC]}")

    def _unpublishable_components(self, components: dict[str, dict[str, Any]], persisted: Any) -> tuple[dict[str, dict[str, Any]], bool]:
        """Decide the discovery components for an unpublishable sensor.

        Returns the components to publish and whether the persistence marker must now be saved.
        """
        if persisted is not None or active_config.clean:
            if self.debug_logging:
                logger.debug(f"{self.log_identity} unpublished - removed all discovery (persisted={persisted is not None} clean={active_config.clean})")
            return {}, False
        # Create minimal discovery to remove entity
        return {comp_id: {"p": self[DiscoveryKeys.PLATFORM]} for comp_id in components}, True

    def _log_unpublished_components(self, components: dict[str, dict[str, Any]]) -> None:
        if self.debug_logging:
            logger.debug(f"{self.log_identity} unpublished - removed all discovery except {components} (persistence handling)")

    def _cleanup_persistent_state_file(self) -> None:
        """Remove persistent state if sensor is publishable and not in clean mode."""
        state_store.delete_sync(Category.SENSOR, self._publish_persistence_key)

        if self.debug_logging:
            logger.debug(f"{self.log_identity} Removed persistence for {self._publish_persistence_key} (publishable={self.publishable} clean={active_config.clean})")

    def _handle_unpublishable_discovery(self, mqtt_client: mqtt.Client, components: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """Handle discovery for unpublishable sensors.

        Args:
            mqtt_client: MQTT client for publishing messages
            components: Current discovery components

        Returns:
            Updated discovery components (may be empty or minimal)
        """
        self._clear_retained_attributes(mqtt_client)
        persisted = state_store.load_sync(Category.SENSOR, self._publish_persistence_key)
        components, save_marker = self._unpublishable_components(components, persisted)
        if save_marker:
            state_store.save_sync(Category.SENSOR, self._publish_persistence_key, "0")
            self._log_unpublished_components(components)
        return components

    def get_discovery_components(self) -> dict[str, dict[str, Any]]:
        """Get individual discovery components for this sensor.

        Returns:
            Dictionary mapping component ID to configuration
        """
        components = {k: v for k, v in self.items() if v is not None}

        if DiscoveryKeys.OPTIONS in self:
            components[DiscoveryKeys.OPTIONS] = [
                _t(f"{self._options_translation_prefix}.{i}", x, self.debug_logging) for i, x in enumerate(cast(list[str], self[DiscoveryKeys.OPTIONS])) if x is not None and x != ""
            ]

        return {self.unique_id: dict(components)}

    async def get_state(self, raw: bool = False, republish: bool = False, **kwargs) -> Any:
        """Get current sensor state.

        Args:
            raw: If True, return raw unprocessed value
            republish: If True, return last known state without updating
            **kwargs: Additional arguments passed to _update_internal_state

        Returns:
            Current state value or None
        """
        state: Any = None

        if republish and (self._published_states or self._states):
            history = self._published_states or self._states
            state = history[-1][1]
            if self.debug_logging:
                timestamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(history[-1][0]))
                logger.debug(f"{self.log_identity} Republishing previous state (state={state} retrieved={timestamp})")
        else:
            result = await self._update_internal_state(**kwargs)
            if result:
                state = self._states[-1][1] if len(self._states) > 0 else None

        # Compute processed state
        result = state if raw or isinstance(state, str) else self._apply_gain_and_precision(state, raw)

        # Ensure integer type is returned when precision == 0 or None
        if not raw and not isinstance(result, str) and self.precision in (0, None) and isinstance(result, float) and result == int(result):
            return int(result)

        return result

    def on_added_to_device(self) -> None:
        """Called when the sensor is added to a device.

        Allows the sensor to do any one-time setup after being added to a device.

        It will be invoked after the sensor overrides have been applied and
        MQTT topics configured.

        Implementations should call :meth:`super().on_added_to_device()` if they
        override this method.

        The default implementation does nothing.
        """

    async def publish(self, mqtt_client: mqtt.Client, transport: Any, republish: bool = False) -> bool:
        """Publish the sensor state to MQTT.

        Args:
            mqtt_client: MQTT client for publishing
            transport: Transport object for reading values
            republish: If True, republish last known state without re-reading
            
        Returns:
            True if successfully published, False otherwise
        """
        from sigenergy2mqtt.metrics import Metrics

        if not self._should_attempt_publish():
            return False

        if not republish:
            self._read_failed = False
        read_generation = self._update_generation

        try:
            try:
                published = await self._attempt_publish(mqtt_client, transport, republish)
            except Exception:
                # The state could not be acquired (or was rejected, e.g. by the
                # sanity check), so the retained state is no longer current.
                if not republish:
                    self._read_error = True
                raise
            if published or self._update_generation > read_generation:
                if republish:
                    self.publish_availability(mqtt_client, "online", force=True)
                else:
                    self.publish_availability(mqtt_client, "online")
            elif self._read_failed and not republish:
                self.publish_availability(mqtt_client, "offline")
            await self._publish_derived_sensors(mqtt_client, transport, republish)
            return published
        except CloudControlUnavailableError:
            if active_config.home_assistant.enabled:
                self.publish_availability(mqtt_client, "offline")
            raise
        except TimeoutError:
            # Not an I/O failure of the transport (e.g. a lock or service timeout): leave it to the caller
            raise
        except (ModbusException, SanityCheckException, OSError) as e:
            await Metrics.mqtt_publish_attempt(physical_publish=False)
            await Metrics.mqtt_publish_failure()
            return self._handle_publish_error(mqtt_client, transport, e)
        finally:
            self.force_publish = False

    def _should_attempt_publish(self) -> bool:
        """Check if we should attempt to publish based on failure count.

        Returns:
            True if should attempt publish
        """
        if self._sanity_check_disabled:
            return False

        now = time.time()
        should_publish = self._failures < self._max_failures or (self._next_retry is not None and self._next_retry <= now)

        if not should_publish and self.debug_logging:
            logger.debug(f"{self.log_identity} failures={self._failures} max={self._max_failures} next_retry={self._next_retry} now={now}")

        return should_publish

    async def _pre_publish(self, state: Any, mqtt_client: mqtt.Client, transport: Any, republish: bool) -> None:
        """Extension point to allow sub-classes to participate in the publish process.

        Called after acquiring current state, but before passing to MQTT for publishing.

        Will NOT be called if state is not going to be published (i.e. if state is None).

        Args:
            state: The current state about to be published
            mqtt_client: MQTT client for publishing
            transport: Transport client for reading values
            republish: If True, last known state is being republished
        """

    async def _attempt_publish(self, mqtt_client: mqtt.Client, transport: Any, republish: bool) -> bool:
        """Attempt to publish sensor state.

        Args:
            mqtt_client: MQTT client for publishing
            transport: Transport client for reading values
            republish: If True, republish last known state

        Returns:
            True if successfully published
        """
        from sigenergy2mqtt.metrics import Metrics

        if not self.publishable:
            return False

        state = await self.get_state(modbus_client=transport, raw=False, republish=republish)

        if state is None:
            if self.debug_logging or self.force_publish:
                logger.debug(f"{self.log_identity} Publishing SKIPPED: State is None")
            await Metrics.mqtt_publish_attempt(physical_publish=False)
            return False

        if not isinstance(state, (str, int, float, dict)):
            logger.warning(f"{self.log_identity} Publishing SKIPPED: Unsupported state type {type(state).__name__} ({state=})")
            await Metrics.mqtt_publish_attempt(physical_publish=False)
            return False

        # Reset failure count on successful state acquisition
        if self._failures > 0:
            message = f"{self.log_identity} Resetting failure count from {self._failures} to 0 because valid state acquired (state={state})"
            if self._failed_during_outage:
                # Recovery is reported once by the outage tracker; per-sensor noise goes to DEBUG
                logger.debug(message)
            else:
                logger.info(message)
            self._failures = 0
            self._failed_during_outage = False
            self._next_retry = None
        if self._sanity_check_failures > 0:
            if self.debug_logging:
                logger.debug(f"{self.log_identity} Resetting sanity check failure count from {self._sanity_check_failures} to 0 because valid state acquired (state={state})")
            self._sanity_check_failures = 0

        # Pre-publish handling
        await self._pre_publish(state, mqtt_client, transport, republish)

        # Publish state. Structured dictionary states use one subtopic per key.
        state_topic = cast(str, self[DiscoveryKeys.STATE_TOPIC])
        if isinstance(state, dict):
            if self.state_topic_dict_key is not None:
                state_topic = state_topic.rsplit("/", 1)[0]
            publish_results: list[bool] = []
            for key, value in state.items():
                topic = f"{state_topic}/{key}"
                if self.debug_logging:
                    logger.debug(f"{self.log_identity} Publishing state={value} to topic {topic}")
                publish_results.append(
                    self._publish_message(
                        mqtt_client,
                        topic,
                        self._to_mqtt_payload(value),
                        self._qos,
                        self._retain,
                    )
                )
            published = bool(publish_results) and all(publish_results)
        else:
            if self.debug_logging:
                logger.debug(f"{self.log_identity} Publishing state={state} to topic {state_topic}")
            # Don't catch exceptions here - they will be handled by the caller
            published = self._publish_message(
                mqtt_client,
                state_topic,
                self._to_mqtt_payload(state),
                self._qos,
                self._retain,
            )

        await Metrics.mqtt_publish_attempt(physical_publish=published)
        if not published:
            await Metrics.mqtt_publish_failure()

        # Publish raw state if configured
        if self.publish_raw:
            if self.debug_logging:
                logger.debug(f"{self.log_identity} Publishing raw state={self.latest_raw_state} to topic {self[DiscoveryKeys.RAW_STATE_TOPIC]}")
            try:
                self._publish_message(
                    mqtt_client,
                    cast(str, self[DiscoveryKeys.RAW_STATE_TOPIC]),
                    self._to_mqtt_payload(self.latest_raw_state),
                    self._qos,
                    self._retain,
                    timeout=0.1,
                )
            except ValueError as e:
                logger.warning(f"{self.log_identity} Failed to publish raw state={self.latest_raw_state} to topic {self[DiscoveryKeys.RAW_STATE_TOPIC]} - Queue full ({e})")
            except RuntimeError as e:
                logger.warning(f"{self.log_identity} Failed to publish raw state={self.latest_raw_state} to topic {self[DiscoveryKeys.RAW_STATE_TOPIC]} - Other error ({e})")

        return published

    def _to_mqtt_payload(self, state: Any) -> str:
        """Convert the state to appropriate MQTT payload.

        Args:
            state: the state instance to be converted.

        Returns:
            The MQTT payload.
        """

        def _json_default(o):
            if isinstance(o, Enum):
                return o.value
            if isinstance(o, Decimal):
                return float(o)
            if isinstance(o, datetime):
                return o.isoformat()
            raise TypeError(f"Not serializable: {type(o)}")

        if isinstance(state, bool):
            value = "online" if state else "offline"
            if self.debug_logging:
                logger.debug(f"{self.log_identity} Converted {state=} ({type(state)}) to MQTT payload {value=}")
            return value
        if isinstance(state, (dict, list, tuple)):
            value = json.dumps(state, default=_json_default)
            if self.debug_logging:
                logger.debug(f"{self.log_identity} Converted  {state=} ({type(state)}) to MQTT payload {value=}")
            return value
        if is_dataclass(state) and not isinstance(state, type):
            value = json.dumps(asdict(state), default=_json_default)
            if self.debug_logging:
                logger.debug(f"{self.log_identity} Converted {state=} ({type(state)}) to MQTT payload {value=}")
            return value
        value = f"{state}"  # str/int/float unchanged
        if self.debug_logging:
            logger.debug(f"{self.log_identity} Converted {state=} ({type(state)}) to MQTT payload {value=}")
        return value

    def _publish_message(
        self,
        mqtt_client: mqtt.Client,
        topic: str,
        payload: bytes | str,
        qos: int = 0,
        retain: bool = False,
        timeout: float | None = 0.5,
    ) -> bool:
        """Publish a message to MQTT.

        Args:
            mqtt_client: MQTT client for publishing
            topic: The topic that the message should be published on.
            payload: The payload to publish
            qos: The quality of service level to use.
            retain: If set to true, the message will be set as the "last
                    known good"/retained message for the topic.
            timeout: The timeout in seconds to wait for the message to be
                     published. If None, it will never timeout. If negative,
                     it will not wait for the message to be published.
        Returns:
            True if successfully published


        :raises ValueError: if the message was not queued due to the outgoing
            queue being full.

        :raises RuntimeError: if the message was not published for another
            reason.
        """
        message = mqtt_client.publish(topic, payload, qos=qos, retain=retain)
        # QoS 0 messages are fire-and-forget: a successful hand-off to the paho queue
        # (rc == 0) is all that can be known, so do not stall the event loop waiting.
        queued_only = qos == 0 and timeout == 0.5 and message.rc == mqtt.MQTT_ERR_SUCCESS
        if queued_only:
            if self.debug_logging:
                logger.debug(f"{self.log_identity} Queued state={payload} to topic {topic} ({qos=} {retain=})")
            return True
        if timeout is None or timeout >= 0:
            message.wait_for_publish(timeout=timeout)
        if message.is_published():
            if self.debug_logging:
                logger.debug(f"{self.log_identity} Published  state={payload} to topic {topic} ({qos=} {retain=}) result={message.rc}")
        else:
            failed = f"{self.log_identity} Failed to publish state={payload} to topic {topic} result={message.rc}"
            outage = getattr(mqtt_client, "outage", None)
            # While the broker's outage is being reported, individual publish failures are logged at DEBUG
            if not (isinstance(outage, OutageTracker) and outage.suppress(failed)):
                logger.warning(failed)
        return message.is_published()

    async def _publish_derived_sensors(self, mqtt_client: mqtt.Client, transport: Any, republish: bool) -> None:
        """Publish all derived sensors.

        Args:
            mqtt_client: MQTT client for publishing
            modbus_client: Modbus client for reading values
            republish: If True, republish last known state
        """
        for sensor in self.derived_sensors.values():
            await sensor.publish(mqtt_client, transport, republish=republish)

    def _handle_publish_error(self, mqtt_client: mqtt.Client, transport: Any, error: Exception) -> bool:
        """Handle errors during publish.

        Args:
            mqtt_client: MQTT client
            modbus_client: Modbus client
            error: The exception that occurred

        Returns:
            False (publish failed)
        """
        message = f"{self.log_identity} Publishing SKIPPED: Failed to get state ({error!r})"
        outage = None if isinstance(error, SanityCheckException) else _transport_outage(transport)
        # If the transport has already reported an outage, log this sensor's failure at DEBUG only
        self._failed_during_outage = outage is not None and outage.suppress(message)
        if not self._failed_during_outage:
            logger.warning(message)

        if isinstance(error, SanityCheckException) or (transport and transport.connected):
            # A rejected value says nothing about the transport, so it is counted whether or
            # not there is one; sensors polled without a transport would otherwise raise.
            self._update_failure_count(error)
        else:
            raise error

        if active_config.home_assistant.enabled:
            self.publish_availability(mqtt_client, "offline")

        if self._sanity_check_disabled or self._failures >= self._max_failures:
            self._log_publish_disabled()

        return False

    def _update_failure_count(self, error: Exception) -> None:
        """Update failure count and next retry time.

        Args:
            error: The exception that occurred
        """
        if isinstance(error, SanityCheckException):
            self._sanity_check_failures += 1
            if self._sanity_check_failures >= self._max_failures:
                self._sanity_check_disabled = True
            if self.debug_logging:
                logger.debug(f"{self.log_identity} sanity_check_failures={self._sanity_check_failures} max_failures={self._max_failures} disabled={self._sanity_check_disabled}")
        if isinstance(error, SanityCheckException) and not active_config.sanity_check_failures_increment:
            if self.debug_logging:
                logger.debug(f"{self.log_identity} SanityCheck failure ignored for failure counting ({self._failures} failures)")
        else:
            self._failures += 1
            now = time.time()
            self._next_retry = (
                None if self._failures < self._max_failures or self._max_failures_retry_interval == 0 else (now + (self._max_failures_retry_interval * max(1, self._failures - self._max_failures)))
            )
            if self.debug_logging:
                logger.debug(f"{self.log_identity} failures={self._failures} max_failures={self._max_failures} next_retry={self._next_retry}")

    def _log_publish_disabled(self) -> None:
        """Log that publishing has been disabled due to too many failures."""
        affected = [s.__class__.__name__ for s in self.derived_sensors.values()]
        if self._sanity_check_disabled:
            logger.error(
                f"{self.log_identity} Publishing DISABLED until restart ({self._sanity_check_failures} consecutive sanity check failures >= {self._max_failures}) Affected derived sensors={','.join(affected)}"
            )
            return
        next_str = "restart" if self._next_retry is None else time.strftime("%c", time.localtime(self._next_retry))
        logger.warning(f"{self.log_identity} Publishing DISABLED until {next_str} ({self._failures} failures >= {self._max_failures}) Affected derived sensors={','.join(affected)}")

    def publish_availability(self, mqtt_client: mqtt.Client, payload: str | bytes, *, force: bool = False) -> None:
        """Publish sensor availability to MQTT.

        Args:
            mqtt_client: MQTT client for publishing
            payload: The payload to publish
            force: Publish even when the cached availability matches
        """
        if (
            self.availability_topic
            and (force or self.availability_state != payload)
            and self._publish_message(
                mqtt_client,
                self.availability_topic,
                payload,
                qos=1,
                retain=True,
            )
        ):
            self.availability_state = payload
            if self.debug_logging:
                logger.debug(f"{self.log_identity} Published availability '{payload}' to topic {self.availability_topic}")

    def publish_attributes(self, mqtt_client: mqtt.Client, clean: bool = False, **kwargs) -> None:
        """Publish sensor attributes to MQTT.

        Args:
            mqtt_client: MQTT client for publishing
            clean: If True, clear retained attributes
            **kwargs: Additional attributes to include
        """
        if not self._attributes_published or clean:
            if clean:
                self._clean_attributes_and_availability(mqtt_client)
            elif self.publishable:
                self._publish_current_attributes(mqtt_client, **kwargs)

        # Publish derived sensor attributes
        for sensor in self.derived_sensors.values():
            sensor.publish_attributes(mqtt_client, clean=clean)

    def _clean_attributes_and_availability(self, mqtt_client: mqtt.Client) -> None:
        """Clear retained attribute messages.

        Args:
            mqtt_client: MQTT client for publishing
        """
        if self.debug_logging:
            logger.debug(f"{self.log_identity} cleaning attributes and availability retained messages")

        self._publish_message(
            mqtt_client,
            cast(str, self[DiscoveryKeys.JSON_ATTRIBUTES_TOPIC]),
            b"",
            qos=1,
            retain=True,
        )
        self.publish_availability(mqtt_client, b"")

    def _publish_current_attributes(self, mqtt_client: mqtt.Client, **kwargs) -> None:
        """Publish current sensor attributes.

        Args:
            mqtt_client: MQTT client for publishing
            **kwargs: Additional attributes to include
        """
        attributes = {key: html.unescape(value) if isinstance(value, str) else value for key, value in self.get_attributes().items()}

        # Add any additional attributes from kwargs
        for k, v in kwargs.items():
            attributes[k] = v

        attributes_json = json.dumps(attributes)
        if self.debug_logging:
            logger.debug(f"{self.log_identity} Publishing attributes={attributes_json}")
        self._publish_message(
            mqtt_client,
            cast(str, self[DiscoveryKeys.JSON_ATTRIBUTES_TOPIC]),
            attributes_json,
            qos=1,
            retain=True,
        )

        self._attributes_published = True
        self.force_publish = False

    def _update_derived_sensors(self) -> None:
        """Update derived sensors."""
        if self._states:
            for sensor in self.derived_sensors.values():
                if self.debug_logging:
                    logger.debug(f"{self.log_identity} Setting derived sensor {sensor.log_identity} source values (latest_raw_state={self.latest_raw_state})")
                try:
                    sensor.update_from_source_sensor(self)
                except (ValueError, TypeError, RuntimeError) as error:
                    logger.warning(f"{self.log_identity} Failed to update derived sensor {sensor.log_identity} source values: {error!r}")

    def set_latest_state(self, state: Any) -> bool:
        """Update latest state and propagate to derived sensors.

        Args:
            state: The new state value

        Returns:
            True if state was updated and should be published, False if state was suppressed as a repeated
        """
        # Determine whether the incoming value is a repeat of the last recorded state.
        # Compare against the last state accepted for publishing. Acquired
        # samples are tracked separately in `_states` and may include repeats.
        publish_history = self._published_states or self._states
        previous_raw = publish_history[-1][1] if publish_history else None
        state_is_repeated = previous_raw is not None and state == previous_raw

        if not state_is_repeated:
            # Value has changed – always record and publish.
            updated = self.set_state(state)
        else:
            interval = active_config.repeated_state_publish_interval
            if interval == 0:
                # Always republish even when the value is unchanged.
                self.set_state(state)
                updated = True
            elif interval < 0:
                # Never republish an unchanged value.
                if self.debug_logging:
                    logger.debug(f"{self.log_identity} Repeated state suppressed (repeated_state_publish_interval={interval}): {state=}")
                updated = False
            else:
                # Republish only when a full interval (or multiple thereof) has elapsed
                # since the state was first recorded at this value.
                elapsed = time.time() - publish_history[-1][0]
                if elapsed >= interval:
                    if self.debug_logging:
                        logger.debug(f"{self.log_identity} Repeated state republished after {elapsed:.1f}s (repeated_state_publish_interval={interval}): {state=}")
                    updated = self.set_state(state)
                else:
                    if self.debug_logging:
                        logger.debug(f"{self.log_identity} Repeated state suppressed ({elapsed:.1f}s < repeated_state_publish_interval={interval}): {state=}")
                    updated = False

            if not updated and state is not None and (not isinstance(state, (int, float)) or self.sanity_check.is_sane(state, list(self._states))):
                # Suppression controls MQTT traffic only. Keep every sane
                # acquired value and timestamp for history and derived sensors.
                self._states.append((time.time(), state))

        # Propagate accepted state changes and successful repeated reads. A
        # suppressed callback without a new acquisition must not be consumed by
        # accumulators as another sample.
        if updated or self._update_generation > self._last_propagated_generation:
            self._update_derived_sensors()
            self._last_propagated_generation = self._update_generation

        return updated

    def _get_applicable_overrides(self, identifier: str) -> dict | None:
        """Get override configuration if identifier matches this sensor.

        Args:
            identifier: The override identifier pattern

        Returns:
            Override configuration dict or None
        """
        pattern = re.compile(identifier)
        if self._matches_override_pattern(pattern):
            return active_config.sensor_overrides[identifier]
        return None

    async def set_debug_logging(
        self,
        transport: Any,
        mqtt_client: mqtt.Client,
        value: float | str,
        source: str,
        handler: MqttHandler,
    ) -> bool:
        """Set debug logging value via MQTT.

        Args:
            modbus_client: Modbus client for reading values
            mqtt_client: MQTT client for publishing
            value: The new debug logging value
            source: The source of the value
            handler: MQTT handler for publishing

        Returns:
            True if value was updated and should be published, False if value was suppressed as a repeated
        """
        state: bool | None = None
        if isinstance(value, (int, float)) and value in (0, 1):
            state = bool(value)
        elif isinstance(value, str):
            match value.lower():
                case "y" | "true" | "1" | "yes":
                    state = True
                case "n" | "false" | "0" | "no":
                    state = False
        if state is not None:
            if self.debug_logging != state:
                self.debug_logging = state
                logger.info(f"{self.log_identity} changed debug logging setting to {self.debug_logging} ({value=})")
                return True
            else:
                logger.info(f"{self.log_identity} ignored attempt to change debug logging setting with value '{value}' - setting is already {self.debug_logging}")
                return False
        logger.warning(f"{self.log_identity} ignored attempt to change debug logging setting with value '{value}'")
        return False

    def set_state(self, state: Any) -> bool:
        """Update latest state without propagating to derived sensors.

        Args:
            state: The new state value
        """
        # Sanity ranges only apply to numeric states. Other state types are
        # deliberately retained unchanged so sensors can expose structured
        # values without the base class imposing a closed set of types.
        if state is not None and (not isinstance(state, (int, float)) or self.sanity_check.is_sane(state, list(self._states))):
            if self.debug_logging:
                logger.debug(f"{self.log_identity} Acquired raw state={state}")

            timestamp = time.time()
            self._states.append((timestamp, state))
            self._published_states.append((timestamp, state))
            return True
        return False

    # =========================================================================
    # Helper Methods
    # =========================================================================

    def _apply_gain_and_precision(self, state: Any, raw: bool = False) -> Any:
        """Apply gain and precision transformations to a state value.

        Args:
            state: The state value to transform
            raw: If True, skip transformations

        Returns:
            Transformed state value
        """
        if state is None or raw:
            if self.debug_logging:
                logger.debug(f"{self.log_identity} Skipped applying gain={self.gain} and precision={self.precision} to state={state} ({raw=} type={type(state)})")
            return state if raw else None

        if isinstance(state, dict):
            if self.debug_logging:
                logger.debug(f"{self.log_identity} Applying gain={self.gain} and precision={self.precision} to state={state} (type={type(state)} state_topic_dict_key={self.state_topic_dict_key})")
            return {key: self._apply_gain_and_precision(value) if key == self.state_topic_dict_key and isinstance(value, (int, float, dict)) else value for key, value in state.items()}

        if isinstance(state, bool) or not isinstance(state, (float, int)):
            if self.debug_logging:
                logger.debug(f"{self.log_identity} Skipped applying gain={self.gain} and precision={self.precision} to state={state} (type={type(state)})")
            return state

        if self.debug_logging:
            logger.debug(f"{self.log_identity} Applying gain={self.gain} and precision={self.precision} to state={state} (type={type(state)})")

        if self.gain is not None:
            state /= self.gain

        if isinstance(state, float) and self.precision is not None:
            state = round(state, self.precision)
            if self.precision == 0:
                state = int(state)

        return state

    def _get_option(self, index: int) -> str | None:
        """Get option value by index with translation.

        Args:
            index: The option index

        Returns:
            Translated option string or None if not found
        """
        if DiscoveryKeys.OPTIONS not in self:
            return None

        options = cast(list[str], self[DiscoveryKeys.OPTIONS])
        if not (0 <= index < len(options)):
            return None

        option = options[index]
        if option is None or option == "":
            return ""  # in-range but undocumented: return empty string, not None

        return _t(f"{self._options_translation_prefix}.{index}", option, self.debug_logging)

    def _get_option_index(self, value: str | float) -> int:
        """Get option index by value or translated value.

        Args:
            value: The option value or index

        Returns:
            The option index

        Raises:
            ValueError: If value is not a valid option
        """
        # Try as direct index
        try:
            index = int(float(value))
            if DiscoveryKeys.OPTIONS in self:
                options = cast(list[str], self[DiscoveryKeys.OPTIONS])
                if 0 <= index < len(options) and options[index] not in ("", None):
                    return index
        except (ValueError, TypeError):
            pass

        # Try matching translated option
        if DiscoveryKeys.OPTIONS in self:
            options = cast(list[str], self[DiscoveryKeys.OPTIONS])

            # Try translated strings
            for i, option in enumerate(options):
                if (
                    option != ""
                    and option is not None
                    and _t(
                        f"{self._options_translation_prefix}.{i}",
                        option,
                        self.debug_logging,
                    )
                    == str(value)
                ):
                    return i

            # Try raw English strings
            for i, option in enumerate(options):
                if option not in ("", None) and option == str(value):
                    return i

        raise ValueError(f"'{value}' is not a valid option")

    def state2raw(self, state: Any) -> Any:
        """Convert processed state back to raw value.

        Args:
            state: The processed state value

        Returns:
            Raw state value suitable for writing to device
        """
        if state is None:
            return None

        if isinstance(state, str):
            # Handle string data types
            if isinstance(self, TypedSensorMixin) and self.data_type == ModbusDataType.STRING:
                return state

            # Handle option strings
            if DiscoveryKeys.OPTIONS in self and state in cast(list[str], self[DiscoveryKeys.OPTIONS]):
                return cast(list[str], self[DiscoveryKeys.OPTIONS]).index(state)

            # Try parsing as number
            try:
                value = float(state) if "." in state else int(state)
            except ValueError:
                value = state
        else:
            value = state

        # Apply gain to numeric values
        if isinstance(value, (float, int)) and self.gain is not None and self.gain != 1:
            value *= self.gain

        # Preserve structured and other non-numeric state types. Numeric
        # values are converted to the nearest integer for Modbus writes
        # (rounded, not truncated: 0.29 * 100 is 28.999999999999996).
        return round(value) if isinstance(value, (float, int)) else value

    def __eq__(self, other: object) -> bool:
        """Check equality based on unique_id."""
        if isinstance(other, Sensor):
            return self[DiscoveryKeys.UNIQUE_ID] == other[DiscoveryKeys.UNIQUE_ID]
        return False

    def __hash__(self) -> int:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Hash based on unique_id."""
        return hash(self[DiscoveryKeys.UNIQUE_ID])

    # =========================================================================
    # String Representations
    # =========================================================================

    def __str__(self) -> str:
        """Return a human-readable string representation for logging."""
        state_str = f" (state={self.latest_raw_state})" if self._states else " (state=None)"
        return f"{self.log_identity}{state_str}"

    def __repr__(self) -> str:
        """Return a concise, unambiguous debug representation of the sensor."""
        return f"<{self.__class__.__name__} unique_id='{self.unique_id}' publishable={self.publishable} {self.sanity_check}>"


# =============================================================================
# Sensor subclasses with specific delta check requirements
# =============================================================================


class AvailabilityMixin(Sensor):
    """Mixin for sensors that control availability of other sensors."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)

    @property
    @abc.abstractmethod
    def payload_available(self) -> bool | int | float | str | None:
        """Return the state payload which indicates that controls are available."""

    @property
    @abc.abstractmethod
    def payload_not_available(self) -> bool | int | float | str | None:
        """Return the state payload which indicates that controls are unavailable."""
