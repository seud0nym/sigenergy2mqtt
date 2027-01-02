<!-- git log [since tag]..HEAD --oneline -->
# Changelog 

## [Unreleased]

### Changed

- Updated pycryptodome from 4.8.0 to 4.8.1
- Updated pymodbus from 3.16.3 to 3.17.0
- Updated pydantic-settings from 2.16.4 to 2.17.0

---

## [2027.1.1] - 2027-01-01

### Added

- Added the `pvoutput.battery-power` option. Set it to `instantaneous` to send the plant Battery Power as PVOutput b1 instead of calculating it from the lifetime charged/discharged energy (useful when those counters are unavailable)

### Changed

- Updated pycryptodome from 4.7.0 to 4.8.0

### Fixed

- Statistics reports sent with the Send Report button now have the same columns as reports emailed by the mySigen app, which chooses them from the plant's equipment. The From EVDC and To EVDC columns (From/To EVDC in power reports) are included when the plant has a DC charger, To EVAC (EVAC Charging Power) when it has an AC charger, and 3rd Inv Production only when it has a third-party inverter, in the app's column order. The Revenue heading now shows the station currency, e.g. `Revenue(A$)`
- Environment variables and command line options now override the same setting in the configuration file, as documented. Previously, the configuration file value was used for most hyphenated settings (e.g. `pvoutput.output-hour`, `home-assistant.discovery-prefix`, `mqtt.tls-insecure`, `influxdb.batch-size`) and for every Home Assistant and Health Check setting. Sensor overrides from `SIGENERGY2MQTT_SENSOR_OVERRIDES_JSON` or `--debug-sensor` are now merged with those in the configuration file for each sensor, rather than being replaced by them (#397)
- PVOutput generation, consumption and battery power calculated from lifetime energy counters are no longer omitted while the counter is unchanged (e.g. no grid import while self-sufficient). An unchanged value is only re-published every `repeated-state-publish-interval`, so when that is longer than the scan interval the counter was treated as not updating, and the value was left out instead of being sent as 0
- PVOutput consumption is now uploaded when `pvoutput.consumption` is `imported`. Previously no consumption value was sent with this setting, because the lifetime imported energy was not used to calculate consumption power (v4) (#399)
- Command line options that accept multiple values (`--modbus-inverter-device-id`, `--modbus-accharger-device-id`, `--modbus-dccharger-device-id`, `--influxdb-include`, `--influxdb-exclude` and `--diagnostics-allowed-ips`) can now be repeated. Previously, only the values from the last occurrence were used (e.g. `--modbus-inverter-device-id=1 --modbus-inverter-device-id=2` only used inverter 2). If you repeat one of these options to override an earlier value, remove the earlier occurrence before upgrading, particularly for `--diagnostics-allowed-ips`, as all of the addresses specified will now be allowed

---

## [2026.12.13b3] - 2026-12-13

### Fixed

- Statistics reports sent with the Send Report button now have the same columns as reports emailed by the mySigen app, which chooses them from the plant's equipment. The From EVDC and To EVDC columns (From/To EVDC in power reports) are included when the plant has a DC charger, To EVAC (EVAC Charging Power) when it has an AC charger, and 3rd Inv Production only when it has a third-party inverter, in the app's column order. The Revenue heading now shows the station currency, e.g. `Revenue(A$)`

---

## [2026.12.12] - 2026-12-12

### Added

- Added the undocumented Inverter Running State 9 (Dormancy), reported when the battery is depleted and there is no PV (#374)
- Added a Send Report button, with Report Period (Today, Yesterday, This/Last Week, This/Last Month or This/Last Year) and Report Type (Energy or Power) selects, to the Cloud API Sigenergy Cloud device. It asks Sigenergy to email the statistics report, as the mySigen app does, so reports can be emailed automatically by a Home Assistant automation. Reports go to the new `cloud.report-email` option, and the report controls are only published when it is set
- Added Start Charging and Stop Charging buttons to the Sigenergy Cloud DC Charger device. They send the same mySigen cloud command as the app's Start/Stop button, as an alternative to the Modbus DC Charger Stop/Start buttons, which with some vehicles end the session so that charging cannot be restarted without replugging (#384)

### Changed

- Updated pycryptodome from 4.5.0 to 4.7.0
- Updated pydantic-settings from 2.16.3 to 2.16.4
- Updated pymodbus from 3.16.2 to 3.16.3
- Cloud API requests now identify as mySigen web app 4.4.0 (was 4.2.0) with current browser headers, and send a per-session `Sg-Session` identifier as the app does
- `sanity-check-failures-increment` now defaults to `true`, so sensors that repeatedly fail their sanity check are disabled once they reach their `max-failures` threshold. Set it to `false` if excessive sanity check failures are causing sensors to be disabled (#374)

### Fixed

- Fixed parent/child discovery cleanup ordering: empty-parent rediscovery updates children before parent attribute cleanup, while explicit cleanup pre-clears descendant availability (#379)
- Fixed MQTT health checks treating old publish and ACK timestamps as proof of an unacknowledged publish; checks now use tracked pending publishes (#379)
- Fixed cloud date/time readings being dropped or misclassified; valid dates and clocks from the same response are published as text without numeric metadata (#379)
- Sensors failing their sanity check no longer cause the health status to become degraded (#374)
- The /health endpoint always returned mqtt_connected and modbus_connected as null instead of actual state (#378)
- Writes to the PCS power dispatch registers (Active/Reactive Power Fixed Adjustment, Active Power Percentage Adjustment, Q/S Adjustment, Power Factor Adjustment and their per-phase equivalents) were refused when Remote EMS Control Mode *was* PCS Remote Control Mode, and accepted in every other mode. They are now accepted in PCS Remote Control Mode, refused in other modes unless `no-ems-mode-check` is set, and a successful write to Remote EMS Control Mode is used for this check immediately rather than waiting for the next scan (#382)
- DC Charger vehicle sensors are no longer monitored so that they do not report as overdue when vehicle not connected
- Spurious `no acknowledgement of publish_discovery_async received??` warnings when Home Assistant comes online. Acknowledgements that arrived late in the wait were reported as missing, child devices republished discovery and sensor states that their parent device had already republished, and per-sensor availability and attribute publishes blocked the event loop while waiting for the broker (#389)

---

## [2026.11.26] - 2026-11-26

> [!IMPORTANT]
> **Note for Cloud DC Charger Beta testers** The Cloud API Surplus PV Priority setting has moved from the DC Charger device to the Sigenergy Cloud device and is renamed Site PV Surplus Priority, because it applies to the entire site rather than one charger (the mySigen app warns of this when it is changed). It replaces the previous entity, which can be deleted from Home Assistant (Thanks @sam-ward)

### Added

- Modbus Protocol V2.10 additions:
  - Added Phase A/B/C Current and Phase A/B/C Voltage sensors to the Grid Sensor device, measured at the grid sensor (registers 30292-30302). Only SigenStor and Sigen Hybrid systems support these, so they are not published for PV inverter plants
  - Added the Reactive Power Regulation Gradient setting (register 40160), the percentage of rated power adjusted per second for reactive power
  - Added the Remote EMS Power Limit Global Enable switch (register 40162, hybrid inverter plants only). It is hidden when `no-remote-ems` is set, like the Remote EMS switch
- Added a Cloud API DC Charger device for each DC charger, with mySigen charging settings, weekly/monthly/lifetime energy, status, OCPP connection and server details, V2X discharge settings and primary vehicle (#355)
- Added Cloud API DC Charger live charging sensors for charging power, vehicle SOC, session energy and SECC run state (#355)
- Added `--clear-validation-cache` and `SIGENERGY2MQTT_CLEAR_VALIDATION_CACHE` to clear the persisted sensor validation cache at startup and probe every sensor again
- Added support for Sigenergy Modbus Protocol V2.10 (2026-11-03), which is detected automatically from any of its new registers, as firmware may not support them all (for example, register 40160)
- Added MQTT client online/offline Last Will status topics and included them in Home Assistant entity availability, so entities become unavailable when sigenergy2mqtt loses its connection or stops unexpectedly

### Changed

- New Instant Manual Control Mode and Duration values are published immediately when written instead of waiting for the next repeated-state publish interval (#362)
- The `modbus-auto-discovery-exclude` option now excludes nothing by default. `PID` and `PSS` are no longer valid values; they are ignored with a warning
- A second `SIGINT` or `SIGTERM` during shutdown now forces an immediate exit
- Updated the Docker base Python image from 3.14-alpine3.24 to 3.15-alpine3.24 and updated pycryptodome, pydantic and other dependencies
- On Modbus Protocol V2.10 systems whose firmware supports the Remote EMS Power Limit Global Enable register, Max Charging Limit, Max Discharging Limit and PV Max Power Limit are available in Home Assistant when either Remote EMS or Remote EMS Power Limit Global Enable is on, which is when Sigenergy applies them. The Remote EMS Control Mode no longer matters. Otherwise the values are kept but not applied. On earlier protocol versions, or when the firmware does not support that register, they are only available when Remote EMS is enabled and in the matching Remote EMS control mode, except on firmware SPC113 to SPC116 where they apply globally
- Max Charging Limit, Max Discharging Limit and PV Max Power Limit once again require Remote EMS (and the matching Remote EMS control mode) on firmware SPC117 and later that does not support Remote EMS Power Limit Global Enable. Sigenergy reverted the global behaviour introduced in SPC113 in SPC117, so the limits were shown as writeable but had no effect. The `no-ems-mode-check` option is no longer ignored on these firmware versions

### Fixed

- Fixed transient Modbus validation errors permanently marking sensors unsupported; cached unsupported sensors are now probed again, and validation requires repeated confirmation
- Fixed the dashboard Cell Temperature gauge being empty when plant-level Average Cell Temperature is unavailable; it now falls back to inverter averages (#363)
- Fixed Cloud API requests hanging for up to five minutes, and made Cloud API outages report promptly with a useful error
- Fixed DC charger weekly/monthly charged energy getting stuck after a period reset when the first new reading was not exactly zero (#355)
- Fixed sensor scan groups stopping permanently after non-Modbus errors, worker threads crashing when Modbus became unreachable during startup, and DC charger initialization failures preventing startup
- Fixed startup and recovery failures with unavailable Modbus hosts or MQTT brokers, refused MQTT reconnects, shutdown signals received during device creation/restart, and `SIGHUP` reloading configuration before worker threads stopped
- Fixed worker-thread crashes and MQTT connection failures exiting with success status, so restart-on-failure service managers can recover them
- Fixed MQTT command handling errors being discarded without logging and removed excess pymodbus frame dumps from error logs
- Fixed PVOutput uploads stopping after unexpected responses, and corrected `l/l-avg` to report calculated line-to-line voltage (omitting it when a phase voltage is unavailable)
- Fixed daily accumulation sensors carrying the previous day's total across a restart on a later day, and made persistent state writes atomic with MQTT fallback for empty or corrupt files
- Fixed Home Assistant discovery blocking device event loops on persistent-state operations; runtime discovery now uses the asynchronous state-store API
- Fixed Inverter Power Factor being read as unsigned instead of signed, and fixed inverter writes truncating values instead of rounding them
- Fixed Active/Reactive Power Fixed Adjustment Target Value ranges, which were off by orders of magnitude
- Fixed energy-profile limit writes interleaving with Site PV Surplus Priority writes, and unlocked grid sensor registers after a simulated grid outage
- Fixed InfluxDB backlog handling so oversized retries can drain in batch-sized chunks; writes are serialized and bounded, in-flight batches survive cancellation, shutdown flushes pending data, and initialization failures are reported as outages
- Fixed saved timer state using the time a queued write eventually ran instead of the time the save was requested; ordered timer flushes with resets and preserved queued writes when a newer save was held back

### Removed

- Removed the PSS and PID devices, which Sigenergy has removed from Modbus Protocol V2.10. These were commercial products. The `--modbus-pss-device-id` and `--modbus-pid-device-id` command line options have been removed (using them is now an error), and the `SIGENERGY2MQTT_MODBUS_PSS_DEVICE_ID`/`SIGENERGY2MQTT_MODBUS_PID_DEVICE_ID` environment variables and the `pss`/`pid` YAML keys are ignored with a warning. Auto-discovery no longer probes for PSS or PID devices

---

## [2026.11.23b2] - 2026-11-23

### Added

- Added Charging Power (negative while discharging to the vehicle), Vehicle SOC, Session Charged Energy and SECC Run State sensors to the Cloud API DC Charger device. These come from an endpoint that has not yet been captured during a charging session, so their meanings follow another integration using the same API and may need correcting (#355)

### Changed

- The Cloud API DC Charger Status Code sensor is now named Status and shows the state (Idle, Charging, etc.) using the same codes as the Modbus DC charger Running State, instead of the raw number. Only codes 0-3 have been corroborated for the cloud value (#355)
- The Cloud API DC Charger OCPP Link Status sensor now shows Disconnected, Connected or Connecting instead of the raw number (#355)

### Fixed

- Fixed the Cloud API DC Charger Weekly and Monthly Charged Energy sensors stopping updating after the week or month rolled over, if the first reading after the reset was not exactly zero (for example, when charging across the reset or after a Cloud API outage). They stayed stuck until the new total passed the previous one (#355)

## [2026.11.23b1] - 2026-11-23

### Added

- Added the `--clear-validation-cache` command line option and `SIGENERGY2MQTT_CLEAR_VALIDATION_CACHE` environment variable (not available in the YAML configuration file) to delete the persisted sensor validation cache from both disk and the MQTT broker at startup, so that every sensor is probed again. Remove it once it has been used, otherwise the cache is deleted on every startup
- Added a Cloud API DC Charger device for each DC charger, with the Charging Mode (Fast Charging, PV Surplus Charging or Sigen AI Mode), Battery Boost, Battery Boost Cut-off SOC and Surplus PV Priority (DC Charger First or Battery First) settings from the mySigen app, and the charger's weekly, monthly and lifetime charged energy, status code, OCPP link status and server URL, V2X discharge settings and primary vehicle (#355)

### Fixed

- Fixed a sensor being permanently marked as unsupported (and shown as "Unsupported" on the Diagnostics page, with dashboard gauges such as Cell Temperature left empty) after the device returned a transient ILLEGAL DATA ADDRESS response during startup validation. A response is now only believed if it is repeated on up to three reads, and the result is no longer trusted blindly on later startups: sensors cached as unsupported are read again, so a wrong result corrects itself, as are sensors that the cache has not seen before (for example, those added by a software update). The cache is rewritten once on the first startup after upgrading
- Fixed the dashboard Cell Temperature gauge being empty on systems whose firmware does not support the plant-level Average Cell Temperature register; it now shows the average of the inverters' Average Cell Temperature sensors instead (#363). Each inverter's average cell temperature is also shown in its device details
- Fixed a stalled Cloud API request blocking cloud sensor updates for up to 5 minutes without any error being reported, while every cloud topic was logged as overdue. Cloud API requests now time out after 30 seconds (10 seconds to connect), so the outage is reported promptly, and its message is no longer empty (`CloudControlUnavailableError('')`)
- Overdue cloud topics are logged at DEBUG level while a Cloud API outage is being reported
- Fixed a new Instant Manual Control Mode or Duration value taking about a minute (the `repeated-state-publish-interval`) to appear in Home Assistant, which caused scripts waiting for the value before turning on Instant Manual Control to time out. A value replaced within that minute was never published at all. New values are now published as soon as they are set, without waiting for the Cloud API (#362)
- Fixed a sensor scan group silently and permanently stopping its updates when a sensor raised an error other than a Modbus exception. The error is now logged and the group retried
- Fixed PVOutput uploads stopping until the next restart when PVOutput (or a proxy in front of it) returned a response without rate-limit headers or with an unexpected body
- Fixed the process exiting with a success status when a worker thread crashed or the MQTT broker refused the connection, which stopped service managers using restart-on-failure (such as the supplied systemd unit) from restarting it. It now exits with status 1
- Fixed a worker thread crashing if the Modbus host became unreachable between device discovery and the thread starting; it now waits for the host
- Fixed a shutdown signal being ignored when it was received while devices were being created, or during a restart
- Fixed a refused MQTT connection shutting down sigenergy2mqtt after it had previously connected successfully (for example while the broker is restarting); this is now treated as an outage and retried
- Fixed errors raised while handling an MQTT command being discarded without being logged
- Fixed a DC charger that failed to initialise preventing startup, rather than being skipped like other device types
- Fixed `SIGHUP` reloading the configuration underneath the running threads before they had been stopped
- Fixed the range of the Active/Reactive Power Fixed Adjustment Target Value controls (plant and per-phase), which was wrong by orders of magnitude. The active power targets are now limited to ± the total rated active power of the plant, and the reactive power targets to ±60% of it
- Fixed values written to the inverter being truncated instead of rounded (for example, setting 2.01 kW wrote 2.009 kW)
- Fixed the PVOutput `l/l-avg` voltage option, which reported the line to neutral average. It now reports the true line to line voltage calculated from the three phase voltages (a balanced 230V system reports approximately 398V), and omits the voltage from an upload if a phase voltage is unavailable
- Fixed daily accumulation sensors (such as Daily Self-Consumed Energy) continuing from the previous day's total when restarted on a later day
- Fixed persistent state files being left empty if a write was interrupted (for example, by power loss), which reset accumulated totals to zero. State files are now written atomically, and an empty or corrupt state file falls back to the copy stored on the MQTT broker
- Fixed Home Assistant discovery blocking device event loops while waiting for persistent-state reads, writes, or deletes; runtime discovery now uses the asynchronous state-store API
- Fixed Inverter Power Factor incorrectly read as an unsigned integer, when Protocol specifies as signed

### Changes

- Each MQTT client now registers a Last Will on the retained topic `sigenergy2mqtt/status/{unique_id_prefix}/{client}` (where `{client}` is the client ID without its prefix, so that the topic is the same on every start) (`offline` if the connection is lost without a clean disconnect, `online` on every connect). Home Assistant discovery includes this topic in the availability of every entity, so that entities become unavailable if sigenergy2mqtt crashes, is killed or loses power, instead of showing stale values indefinitely
- A second `SIGINT`/`SIGTERM` during shutdown now forces an immediate exit
- Bumped Docker base python image from 3.14-alpine3.24 to 3.15-alpine3.24
- Updated pycryptodome from 4.3.0 to 4.5.0
- Updated pydantic from 2.14.3 to 2.14.4

---

## [2026.11.11] - 2026-11-11

> [!IMPORTANT]
> **New opt-in option: Home Assistant child devices** (`home-assistant.child-devices`, default `false`). When enabled, the logical parts of a device (for example PV strings, ESS and the plant grid sensor) appear as child devices of their parent in Home Assistant instead of as separate linked devices. Existing devices are converted in place, keeping entity history, entity IDs, device IDs and automations.
>
> **Requires Home Assistant 2026.11.0 or later.** sigenergy2mqtt can't check the version outside the add-on, so do not enable this option on older releases.
>
> **Action required if you enable it:** back up Home Assistant first. After restarting sigenergy2mqtt with the option enabled, reload the MQTT integration in Home Assistant (*Settings > Devices & services > MQTT > ⋮ > Reload*) or restart Home Assistant. Switching the option off again needs extra steps; see the [configuration README](https://github.com/seud0nym/sigenergy2mqtt/blob/main/resources/configuration/README.md#opt_home_assistant_child_devices).

### Added

- Added additional individual battery sensors from Cloud API (Total Discharge Amount and Average Cell Voltage/Temperature)
- Added battery export limitation control from Cloud API
- Added Go Off-Grid and Go On-Grid buttons and a Grid Connection Status sensor to the Cloud API Gateway device
- Added Reset button to Diagnostics web page
- Added visibility of unpublishable and unsupported sensors to Diagnostics sensor debug logging page
- Added opt-in Home Assistant child-device discovery via `home-assistant.child-devices` (requires Home Assistant 2026.11.0+; legacy `via_device` hierarchy remains the default). Existing devices are converted in place after an MQTT integration reload, preserving entity history, device IDs and automations
- Added a persistent installation-cohort marker to support a future safe child-device default change

### Fixed

- Added a cool down on cloud rate limit errors with exponential backoff
- Fixed logging identity for cloud devices
- Reduced log spamming from every device when Home Assistant goes offline/online
- Fixed PVOutput upload verification logic for non-donators and error counting in diagnostics
- Improved pymodbus 'Skipping' logging filter to catch the send:/recv: DEBUG level transport dump records before subsequent 'Repeating'  messages
- Fixed handling of alarms that return invalid values
- Implemented ±50 W power dead band logic in BatteryStatus to prevent flapping at extremes (#346)
- Fixed accumulation sensors using stale source samples when repeated publishes were suppressed; daily resets now follow successful read times across midnight
- Fixed sensor scan groups retrying every 0.1 seconds (and logging an error each time) while the MQTT broker was unreachable; failed sensors now wait for their next scan interval
- Fixed every pymodbus log message being written twice (once in pymodbus' own format)
- Removed the hex frame dump that pymodbus appends to every error message (~20 extra log lines per Modbus timeout)
- Fixed a restart loop when a thread closed its MQTT connection deliberately (e.g. the Services thread with `diagnostics.enabled: false`): the closed client stayed in the MQTT health registry and was reported as disconnected, so health checks failed and triggered a restart every few intervals
- Fixed the process exiting when the MQTT broker was unreachable at startup (each thread gave up after 3 attempts and crashed); the device threads and persistence now wait, retrying every `mqtt.retry_delay` seconds, and the wait is reported as a single broker outage
- Fixed the process exiting when the Modbus host was unreachable at startup, including after an automatic restart triggered by health check failures; startup now waits and retries (5s doubling to 60s) until the host is reachable
- Fixed health check failures caused by an unreachable Modbus host, MQTT broker or InfluxDB server triggering an automatic restart that could not fix the problem; the status is still reported as degraded, but failures only count towards a restart once the dependency is available again (or, for Modbus, after 5 minutes if the host accepts connections but the client has not recovered)
- Fixed the Modbus "disconnected (Nx total)" health check message always reporting 0 when pymodbus closed the connection itself
- Fixed a Cloud API outage not being reported as ended until every sensor that failed had read successfully again, which could take up to 15 minutes (the slowest scan group's retry backoff) or never happen after a restart

### Changed

- Sensors now publish individual availability to Home Assistant, and will be marked unavailable if state publishing fails
- Unchanged states are now only published every 60 seconds to reduce network traffic and MQTT broker load
- MQTT broker, Modbus, InfluxDB and Cloud API connectivity failures are now reported as a single "outage started" error and a single "outage ended" message (with duration and count of suppressed messages), instead of one error per sensor, scan group and client. Repeated messages during an outage are logged at DEBUG level, a new kind of error is still reported once, and a reminder is logged at ERROR level every 5 minutes while the outage continues
- Updated aiohttp from 3.14.4 to 3.14.5
- Updated paho-mqtt from 2.1.0 to 2.2.0
- Updated pycryptodome from 3.24.0 to 4.3.0
- Updated pymodbus from 3.15.0 to 3.16.2
- Updated pydantic-settings from 2.15.0 to 2.16.2

---

## [2026.10.10] - 2026-10-10

### Added

- Optional Sigenergy Cloud access using the unofficial mySigen API to expose controls and sensors not available via local Modbus
- MQTT Connection metrics

### Fixed

- Fixed "DiagnosticsRegistry Provider 'pvoutput' failed: 'NoneType' object has no attribute 'value'" error message (#323)
- Improved pymodbus 'Skipping' logging filter to catch subsequent 'Repeating'  messages

### Changed

- Refactored former monolithic main module into separate concerns modules
- Removed the SensorProtocol Protocol from the sensor implementation and exports, and stop inheriting the Protocol from Sensor
- Converted Device and ModbusDevice to concrete base classes by removing the ABCMeta metaclass
- Removed needless ABC inheritance from several sensor base classes such as RemoteEMSLimit and ESSPreHeatingTOUTime
- Refactored the InfluxDB query methods into the Home Assistant backfill workflow to keep core functionality focussed on writes
- Removed InfluxDB query metrics when HA sync disabled
- Updated docker/build-push-action from 7.3.0 to 7.4.0
- Metrics and Runtime Configuration publishing to MQTT now require explicit opt-in (both are still available through the diagnostics web UI)
- Changed the state store persistence default to prefer MQTT over local disk storage

---

## [2026.9.15] - 2026-09-15

### Fixed

- Fixed crash risk in InfluxDB _matches_filter service.py
- Fixed startup sequence race condition that caused command-line logging level options to be ignored (exposed in logs for #269)

### Changed

- Enhance escaping in InfluxDB line protocol for tags and fields
- Refactored InfluxDB writer logic to prepare for v3 implementation
- Restored the documented precedence so explicit command-line options override existing environment variables (exposed in logs for #269)
- Added undocumented 2-phase OutputType "Double Live Wire" (L1/L2?) to prevent start-up crash (#269)

---

## [2026.9.10] - 2026-09-10

### Fixed

- Fixed startup crash when probing Protocol V2.9 DC Charger sensors on firmware supporting only V2.8 or lower (#264)

### Changed

- Refactored WriteableSensorMixin and derived classes to use transport-agnostic pattern

---

## [2026.9.9] - 2026-09-09

### Added

- Added configuration of runtime settings via MQTT and the diagnostics web UI
- Added ability to set sensor debug logging state via MQTT and the diagnostics web UI
- Added enhanced logging for unconsumed source values in derived sensors
- Added derived sensor that estimates the remaining battery duration in hours (negative values indicate time to discharge; positive time to charge)

### Fixed

- Fixed state class validation for energy sensors and update DC Charger capacity sensors to correct state class (#238)
- Fixed index out of range error during MQTT state store retries drain
- Fixed bug that allowed derived sensors to bind to stale devices on restart, causing them to fail to update
- Fixed Home Assistant start-up log message "No device components to cleanup for sigen_diagnostics, node_id 'None'"
- Reduced log level for expected WebSocket timeout errors in diagnostics server
- Ensured WriteOnlySensorMixin sensors are correctly seeded in Modbus test server to prevent ILLEGAL_ADDRESS errors

### Changed

- Added Lifetime RTE, Plant Active Power, Plant PV power and Third-party PV Power gauges to dashboard
- Refactored writeable sensor mixins to separate transport from entity behaviour
- Refactored Protocol class name to ProtocolVersion because it shadowed typing.Protocol
- Implemented improved firmware update detection and subsequent restart policy
- Implemented stale state solutions for Derived Sensors
- Simplified Metrics sensors by removing the need for _update_internal_state to be overridden in most cases
- Set maximum value for DC Charger Max Charging/Discharging Power Limit from Rated Charging/Discharging Power
- Upgraded `pydantic-settings` from 2.14.2 to 2.15.0
- Upgraded `pymodbus` from 3.14.0 to 3.15.0

---

## [2026.8.8] - 2026-08-08

### Added

- Added diagnostics and health-monitoring web-server endpoint available at http://[IP_ADDRESS]:8502/diagnostics/
- Added simple dashboard at http://[IP_ADDRESS]:8502/diagnostics/solar/
- Added health monitoring of InfluxDB writes and PVOutput uploads (if these services are enabled)
- Added monitorable state property to allow health monitoring to be disabled for specific sensors via sensor overrides
- Added the ability to over-ride the MQTT QoS and retain flags via sensor overrides
- Added derived sensor for battery status ('Charging', 'Discharging', 'Full', 'Empty', 'Cutoff', 'Idle', and 'Unknown')
- Added derived sensor for grid activity ('Importing', 'Exporting', 'Idle', and 'Unknown')

### Fixed

- Fixed infinite tight loop in PVOutput status service when lock times out
- Fixed "Task was destroyed but it is pending!" warning during restart after firmware upgrade (or other restart event)
- Fixed missing device classes and state classes for Home Assistant (#219)
- Fixed DerivedSensors did not respect the repeated state publishing interval setting
- Ignored accumulation intervals of two hours or longer to avoid clock-jump spikes
- Reset daily energy sensors when their upstream lifetime counter decreases
- InfluxDBService was not properly shutdown-aware
- The `no-metrics` configuration flags now only disable metric publishing to MQTT as documented but metrics are still recorded for the diagnostics web UI
- Always use sigenergy2mqtt object_id for topic naming when `sigenergy_local_modbus_naming` enabled otherwise dashboard presentation is broken (#236)

### Changed

- Health monitoring of topic updates are now enabled by default (previously only enabled during debugging)
- Docker health checks now use the new diagnostics and health-monitoring web-server endpoint (http://127.0.0.1:8502/health)
- Cached `is_docker()` result to optimize configuration checks
- Upgraded `pymodbus` from 3.13.1 to 3.14.0

---

## [2026.7.4] - 2026.07.04

### Added

- Added automatic restart of the main loop (when not running in Docker) if the health check fails (Docker containers are automatically restarted by the Docker daemon using the health check of the container)
- Added a `log_skipped` configuration option to selectively suppress noisy pymodbus framer error messages
- Added signal-based interruption for MQTT reconnection attempts during shutdown
- Added `reset_mqtt_reconnection_interrupt` to enable clean state resets when restarting the main loop
- Added a warning log when operating in read-only mode
- Added automatic cleanup of stale health files
- Added scripts to:
  - Analyze test coverage
  - Generate unit test skeletons from uncovered source lines

### Changed

- Simplified application initialization and configuration handling by:
  - Removing redundant auto-discovery configuration modules and settings
  - Removing the unused `skip_auto_discovery` parameter
  - Simplifying configuration validation and logging
  - Improving `ConfigProxy` string representation and configuration log readability
  - Making `Config.reload()` asynchronous
- Improved shutdown handling by replacing `run_coroutine_threadsafe()` with `create_task()` for SIGHUP processing
- Reduced log verbosity by:
  - Removing unnecessary startup messages
  - Lowering several informational messages to debug level
  - Moving validation logging into the validation layer
- Increased the default Modbus auto-discovery timeout from **0.25 s** to **0.5 s**
- Improved CI by updating badges and enabling multi-threaded pytest execution by default
- Simplified MQTT client health checks to prioritize last message timing and improve logging clarity

### Fixed

- Removed duplicate pymodbus logging configuration in the main loop
- Relaxed PV power sanity checking to allow small negative values and removed the zero minimum restriction. (#207)
- Clamped negative self-consumed power values to zero
- Improved MQTT reconnection state handling during restarts
- Implemented defensive futures cancellation and proper async persistence offloading to mitigate StateStore TimeoutErrors (#207)
- Prevented race conditions when creating persistent state directory by using parents and exist_ok flags
- Allow variable warning threshold based on repeated state publish interval when checking if PVOutput state topics have been updated
- Fixed PowerFactor fallback calculation to correctly handle when active/reactive power are not publishable or not yet acquired
- Added missing DC-Charger Running State options

### Tests

- Expanded unit test coverage, including:
  - Main application logic and entry point
  - Configuration loading and validation
  - Monitoring services and health registry
  - Health file cleanup
  - Timestamp sensor functionality
  - ESS preheating sensors
  - PID read-only alarm bit decoding
  - `ModbusClientFactory` clear, remove, and fallback behaviour
- Consolidated and modernized existing test suites
- Fixed and updated tests for:
  - Logging
  - Configuration proxy
  - Validation
  - Initialization timing
  - MQTT connection retry logic
  - Publishable sensor validation

---

## [2026.6.21] - 2026-06-21

### Added

- Added metrics tracking for PVOutput uploads, errors, and skipped uploads, including localized metric labels
- Added configurable log level control for PVOutput upload payload logging
- Added support for publishing Docker images for alpha releases, including tag validation logic
- Added Docker image vulnerability scanning to the CI pipeline
- Added sanity-check limits for SystemTime and SystemTimeZone Modbus entities
- Added client identifiers to connection and disconnection logging for improved diagnostics

### Changed

- Standardized client disconnection handling across all client types
- Centralized Modbus validation logic and replaced Pydantic ValidationError usage with a custom ConfigurationError
- Upgraded Docker base image to Python 3.14 on Alpine 3.24
- Upgraded `pydantic-settings` from 2.14.1 to 2.14.2
- Upgraded `pymodbus` from 3.13.0 to 3.13.1
- Reduced application log verbosity and general log noise
- Improved device discovery logging detail
- Deferred PVOutput metrics reporting and skipped-upload logging until processing completion
- Standardized default log level naming to the technical value INFO across translations
- Updated release workflow to pull the latest changes before dependency checks
- Updated checkout action from v6 to v7

### Fixed

- Fixed PV generation sensor state_class values to prevent sanity-check validation issues (#200)
- Fixed ConfigurationError raised for valid Modbus configurations with auto-discovery cache (#203)
- PV Total Generation Today and PV Total Generation Yesterday were incorrectly marked as enabled by default in Home Assistant
- Corrected unsigned integer sanity-check range validation logic
- Corrected minimum delta validation for unsigned integer values
- Improved Modbus test server unsigned integer boundary handling
- Fixed double-counting of PVOutput upload errors on HTTP failures
- Reset PVOutput skipped status when payload changes are detected
- Corrected Japanese translations affected by an unintended replacement of the term "情報"
- Improved handling of timezone retrieval failures by defaulting to UTC
- Added handling for missing timezone offset values
- Refined timezone-related logging and error reporting
- Adjusted PVCurrentSensor minimum sane value to allow for measurement errors (or potential wiring issues?) (#203)

### Documentation

- Removed an incorrect reference to InfluxDB sensor registration from the MetricsService documentation
- Clarified PVOutput upload log level behaviour in the documentation

---

## [2026.6.14] - 2026-06-14

### Added

- Added Inverter and Plant estimated self-consumed power and daily energy sensors (thanks to @swainstm https://whrl.pl/RgV4Rd)
- Added health check for Docker to MonitorService and also published it to MQTT for other potential monitoring services
- Added default suppression of Modbus "ERROR: request ask for ... Skipping." log messages and added count of skipped messages to Metrics
- Added `SIGENERGY2MQTT_MODBUS_LOG_SKIPPED` configuration setting so that Modbus "ERROR: request ask for ... Skipping." log messages can be logged if required
- Added `SIGENERGY2MQTT_LOG_FMT` configuration setting and CLI argument to allow override of the log message format
- Added `SIGENERGY2MQTT_MODBUS_AUTO_DISCOVERY_NETWORKS` configuration setting and CLI argument to allow scanning of specific CIDR networks during auto-discovery
- Added `SIGENERGY2MQTT_MODBUS_AUTO_DISCOVERY_EXCLUDE` configuration setting to exclude devices from auto-discovery
- Added `SIGENERGY2MQTT_MODBUS_AUTO_DISCOVERY_MAX_DEVICE_ID` configuration setting to limit the number of device IDs (default=10) that auto-discovery will scan
- Added new sensors defined in Modbus Protocol V2.9 (sensors may not be available depending on device/firmware):
  - New PSS and PID devices, and configuration/auto-discovery changes to support them (these are commercial/enterprise products, not residential)
  - DC Charger:
    - Discharging Current
    - Current Discharging Capacity
    - Current Discharging Duration
    - Total Charging Capacity
    - Total Discharging Capacity
    - Rated Charging Power
    - Rated Discharging Power
    - Max Charging Power Limit
    - Max Discharging Power Limit
  - Plant
    - PV Total Generation Today
    - PV Total Generation Yesterday
    - Average Cell Temperature
    - PCC Power Factor Adjustment Target Value (Grid Import) - Sigen PV M1-HYB series _only_
    - PCC Power Factor Adjustment Target Value (Grid Export) - Sigen PV M1-HYB series _only_
    - Grid Power Loss Lockout Alarm Clear
    - New ESS Preheating Device - Sigen PV M1-HYA/HYB series _only_

### Changed

- Auto-discovery now prioritizes statically configured Modbus hosts and unions newly discovered Modbus device IDs with existing configurations (fixes #191)
- Improved Modbus auto-discovery with detailed per-host device ID logging and fixed stale serial number tracking during re-scans
- Improved Modbus auto-discovery with quiet connection handling and sequential device scanning
- Increased Modbus auto-discovery timeout to 5 minutes
- Reimplemented Modbus test server using Pymodbus SimDevice and custom latency tracking to support device communication failures simulation
- Removed legacy add-sensor helpers and migrated to declared derived sources
- Created `AccumulationSensor` base class and refactored `ResettableAccumulationSensor` to inherit from it
- Enabled cross-device derived sensors pattern for delayed sensor binding
- Simplified `set_source_values` method signature across sensor classes
- Restored debug guard for monitor topic update tracking
- AC Chargers not connected to backup circuit caused startup to fail during a grid outage, so they are now skipped and will be retried when the grid restores
- Upgraded `pydantic-settings` to 2.14.1 
- Upgraded `requests` to 2.34.2
- Aligned zlib remediation with targeted package patch style in Dockerfile
- Derived sensors now declare source dependencies via constructor injection
- Implemented asynchronous configuration loading and auto-discovery support to improve startup performance
- When Power Factor is calculated because the Modbus interface provides an insane value, the log message will now only be visible if debug logging is enabled for that sensor
- Metrics reads now count physical reads rather than imputing the time to read a single register 
- Simplified PlantConsumedPower when using calculated consumption method to use new CrossDeviceDerivedSensor logic rather than relying on MQTT notifications
- Modified early detection of Modbus 0x02 ILLEGAL_DATA_ADDRESS exceptions to use a pre-scan approach rather than hard-coding known problematic registers
- SystemTime, StartupTime and ShutdownTime sensors now return correct date/time adjusted to the SystemTimeZone
- Default logging level is now INFO instead or WARNING
- MonitorService now longer starts if only doing a --clean execution
- As of Modbus Protocol V2.9, power dispatch sensors require Remote EMS to be enabled and the EMS to be in PCS Remote Control Mode for them to take effect. The affected sensors are:
  - Active Power Fixed Adjustment Target Value
  - Reactive Power Fixed Adjustment Target Value
  - Active Power Percentage Adjustment Target Value
  - Q/S Adjustment Target Value
  - Power Factor Adjustment Target Value
  - Phase A/B/C Active Power Fixed Adjustment Target Value
  - Phase A/B/C Reactive Power Fixed Adjustment Target Value
  - Phase A/B/C Active Power Percentage Adjustment Target Value
  - Phase A/B/C Q/S Fixed Adjustment Target Value


### Fixed

- Fixed incorrect popping of aliased device ID keys during discovery merge which led to device config loss
- Fixed the Phase Current and Phase Voltage sensors object_id when the inverter is a single-phase inverter
- Fixed `RuntimeWarning: coroutine was never awaited` warnings during testing
- Fixed `grid_status_initial_state` lacking a default value when configured via environment variable in Modbus test server
- Fixed the implementation of the `DerivedSensor` pattern
- Fixed various type errors and test failures related to `latest_raw_state` assignments and `set_source_values` refactoring
- Fixed deadlock when running auto-discovery (#177)
- Fixed min/max for Active/Reactive Power Fixed Adjustment Target Value sensors to use total Rated Active Power of attached inverters as the base for calculation
- Fixed invalid state when a TimestampSensor had a raw value of 0
- Fixed pymodbus logging namespace
- Fixed issue where auto-discovery would attempt to restore its cache from MQTT even if MQTT persistence was disabled
- Fixed handling of missing Modbus hosts during validation
- Fixed logic for store_false MQTT persistence redundancy flag in configuration parser
- Fixed sanity check errors on daily counter resets for TOTAL_INCREASING sensors

### Removed

- BREAKING CHANGE: Removed sensors which are sourced by direct access to third-party PV generation devices (e.g. Enphase) and related "smart-port" configuration in config files, environment variables and command line options

---

## [2026.4.16] - 2026-04-16

### Fixed

- Fixed the PVOutput extended fields (V7-V12) to allow zero values to be included in the payload

---

## [2026.4.15] - 2026-04-15

### Changed

- Modified the PVOutput extended fields (V7-V12) to allow up to 4 decimal places (even though the API Specification indicates that the values are integers) so that they can be used for tariff rates

---

## [2026.4.14] - 2026-04-14

### Added

- Created `scripts/yaml_to_env.py` helper script to convert YAML configuration files into equivalent environment variables
- Added `SIGENERGY2MQTT_HASS_SENSORS_ENABLED_BY_DEFAULT` environment variable for setting initial state of Home Assistant sensors
- Added `SIGENERGY2MQTT_SENSOR_OVERRIDES_JSON` environment variable to allow complex sensor overrides via JSON strings

### Changed

- Refactored state persistence (where transient states are saved to disk and restored after a restart) to use MQTT retained messages so that state can be restored even if the app is moved to another host after, for example, a hardware failure, or to migrate more easily from one installation method to another such as a Linux install to Docker, or Docker to Home Assistant add-on, without having to find and restore the state directory
- Allow PVOutput extended v7-v12 fields and the temperature source to be backed by Home Assistant sensors when running as a Home Assistant add-on, or by explicit MQTT topics (in addition to using sensor class names or entity ids for v7-v12) ([#168](https://github.com/seud0nym/sigenergy2mqtt/discussions/168))
- Reorganised unit tests into domain-specific packages
- Upgraded `pymodbus` from 3.12.1 to 3.13.0

### Fixed

- Use zero-length payload rather than None when deleting retained MQTT messages
- The reset controls for daily accumulation sensors in Home Assistant were incorrectly marked as enabled by default (only affects new or cleaned installations)

---

## [2026.4.4] - 2026-04-04

_NOTE: Includes all changes from the 2026.3.21bx beta releases_

### Changed

- Simplified Inverter naming to use unchanged model and serial number acquired via the Modbus registers
- Set sanity check min/max values for PV string current (0-50A) and voltage (0-1000V) sensors
- Expanded DeviceClass and StateClass enums with comprehensive Home Assistant standard definitions and validation logic
- Set PYTHONUNBUFFERED=1 environment variable in Dockerfile
- Standardised logging prefixes across devices and sensors using new log_identity field
- Consolidated low-volume unit test modules by domain
- Refactored sensor base tests into scoped modules
- Renamed unit test files to behaviour-centric naming
- Docker build test added to build script
- Dockerfile updated to use python:3.14-alpine3.23 and no-cache pip install across both native Docker and Home Assistant app, with mitigation for CVE-2026-27171
- Upgraded `requests` from 2.32.5 to 2.33.1

### Fixed

- Updated and renamed several environment variables in documentation, and added unit test to verify documentation coverage for constants. (#151)
- Return None instead of 0 when no state is available for derived sensors
- Fixed naming convention for multiple Modbus host installations

## [2026.3.21b2] - 2026-03-21

### Fixed

- Dockerfile fixed to build from Python 3.12/Alpine with pre-built wheels for pydantic-core

## [2026.3.21b1] - 2026-03-21

### Added

- Internationalisation framework supporting translations of device names, sensor names, sensor attributes, enumeration sensor options, and alarm descriptions
- Translations for German, Spanish, French, Italian, Dutch, Portuguese, Japanese, Korean, and Simplified Chinese (generated by Claude Opus 4.5 LLM)
- New configuration options to automatically publish all sensor data to InfluxDB (v1/2), with the ability to import historical `sigenergy2mqtt` sensor data from an existing InfluxDB `homeassistant` database
- New options to control the interval at which repeated state publishes are sent to MQTT
- New environment variable `SIGENERGY2MQTT_STATE_DIR` to allow the persistent state directory to be configured
- New metric for Modbus physical reads percentage
- New metrics for MQTT publish failures count and physical publish percentage
- New metrics for InfluxDB activity (when enabled)
- Ability to reset metrics counters
- Automatic effective restart when a firmware upgrade is detected, to ensure firmware and protocol version dependent configuration is correctly applied
- New option to use Sigenergy-Local-Modbus naming, gain and unit conventions for mapped Modbus sensors
- New `--validate` option to validate the configuration (including configuration file, command line options and environment variables) then exit

### Changed

- On firmware SPC113 and later, ESS Max Charging/Discharging and PV Max Power limits are now globally available; the validation override option added in 2026.1.20 is ignored for these firmware versions
- Improved Modbus read sanity checking to better target the requirements of specific sensors
- PVOutput output uploads are now only verified at end-of-day upload (previously also verified when the upload was unchanged from the previous upload)
- Refactored config module to use Pydantic to reduce complexity and improve testability
- Migrated Metrics to `threading.Lock`, resolving stalls caused by cross-event-loop lock sharing
- Metrics are now updated in a worker thread to remove potential delays
- Improved readability of alarm messages by removing the numeric prefix
- Trigger Modbus auto-discovery by default when no hosts are explicitly configured via command line, environment variables or YAML
- Improved operating system signal handling
- Upgraded `psutil` from 7.2.1 to 7.2.2
- Upgraded `pymodbus` from 3.11.4 to 3.12.1

### Deprecated

- Sensors which are sourced by direct access to third-party PV generation devices (e.g. Enphase) will be removed in a future release

### Removed

- HA discovery-only option from config file and ENV (only makes sense as a CLI option)

### Fixed

- MPPT Count was misspelt
- Per-sensor scan jitter that could defeat read-ahead optimisation
- Dockerfile fixed to reduce vulnerabilities

---

## [2026.1.20] - 2026-01-20

### Fixed
- Maximum PV string assertion for new inverter models (up to 36 strings).  
- Incorrect unit for Plant Max Apparent Power (kVA vs kVar).  
- Auto‑discovery edge‑case server assumption.  
- Premature exit when serial retrieval fails.  
- Updatable sensors not publishing after failed writes.  
- Metrics publishing even when disabled.  
- Derived sensors added despite protocol mismatch.  
- Compatibility issues with older firmware (#96).  
- UI minimum scan interval mismatch (#93)

### Changed
- Minimum Python version is now 3.12.  
- Default Consumed Power source is “Total Load” for protocol ≥ V2.8.  
- Added undocumented EMSWorkMode for VPP Scheduling.  
- Increased Modbus pre‑read sizes.  
- Refactored Sensor hierarchy, Metrics service, and common classes.  
- Test coverage increased to 90%+

### Added
- Option to disable validation blocking ESS/PV limit changes when Remote EMS enabled (#78).  
- New Monitor service for debugging MQTT publishes

---

## [2026.1.5] - 2026-01-05

### Fixed
- Child‑device sensor attributes not published when HA discovery disabled (#89)

### Changed
- Power Factor workaround now derives Active/Reactive Power from last published states

---

## [2026.1.4] - 2026-01-04

### Changed
- Always publish sensor attributes, including name and unit (#89).  
- Accept empty configuration file.  
- Additional MQTT debugging

### Added
- Option to select MQTT transport (TCP/WebSockets)

---

## [2026.1.3] - 2026-01-03

### Fixed
- Individual alarm topics not published (#89).  
- `publish-raw` override not recognized (#89).  
- Float validation accepted integers (#89).  
- Cleaned sample config; removed duplicates.  
- Minor test‑revealed bugs

### Changed
- Minor integration/unit‑test support changes.  
- Removed unused classes.  
- Dependency upgrades: psutil 7.2.0→7.2.1, scapy 2.6.1→2.7.0, ruamel‑yaml 0.18.17→0.19.1

---

## [2025.12.29] - 2025-12-29

### Fixed
- Un‑awaited coroutine breaking PVOutput uploads (#84).  
- Sanity check for sensors missing gain=1000 (#85).  
- Occasional variable‑scope error (#84).  
- Max Modbus registers per scan corrected to 124

### Changed
- Removed Grid Phase Current/Voltage sensors from pre‑release V2.8

---

## [2025.12.27] - 2025-12-27

### Fixed
- Write‑only controls not working (#83).  
- AC‑Charger Total Energy Consumed state class corrected (#83)

---

## [2025.12.25] - 2025-12-25

### Fixed
- Min/max validation issues.  
- HA float‑validation error (#81).  
- Battery sensor creation issues with Hybrid + PV inverter

### Changed
- LVRT Negative Sequence Reactive Power Compensation Factor max updated (#80).  
- Upgraded psutil 7.1.3→7.2.0.  
- Removed deprecated CLI options/env variables

---

## [2025.12.23] - 2025-12-23

### Fixed
- Removed device cleanup on upgrade (#77).  
- Prevented scan group task start when all sensors unpublishable (#79).  
- Handling systems without battery modules (#80)

### Changed
- Further Modbus pre‑read optimizations.  
- Removed unnecessary properties

### Added
- Option to replace sliders with number inputs in Home Assistant

---

## [2025.12.20] - 2025-12-20

### Fixed
- DC‑Charger power missing from consumption (#74).  
- UnboundLocalError when second inverter detected

### Changed
- Handling of ILLEGAL DATA ADDRESS sensors.  
- Upgraded ruamel‑yaml 0.18.16→0.18.17

### Added
- Option to use new V2.8 Total/General Load Power sensors.  
- Cache‑hit percentage metric

---

## [2025.12.18] - 2025-12-18

### Fixed
- Switch sensors not toggling.  
- Register count calculation for non‑contiguous reads

---

## [2025.12.16] - 2025-12-16

### Fixed
- Non‑contiguous multi‑register scan performance.  
- Write performance and post‑write read/publish.  
- Missing PVOutput data (#65).  
- PVOutput period sums incorrect.  
- Incorrect decimals on max values for several Plant sensors.  
- Incorrect DC‑Charger entity IDs.  
- EMS‑mode‑dependent controls in HA.  
- Independent Phase Power Control UI logic

### Changed
- All sensors now protocol‑version aware.  
- Write operations validated before commit.  
- Upgraded pymodbus 3.11.3→3.11.4

### Added
- Full Modbus Protocol V2.8 support.  
- Support for new inverter models with up to 36 PV strings

---

## [2025.11.23] - 2025-11-23

### Fixed
- Multiple Modbus decoding errors

### Added
- Options for selecting PVOutput voltage source (#61)

---

## [2025.11.19] - 2025-11-19

### Fixed
- Invalid Power Factor values now recalculated

### Added
- Time‑period‑based PVOutput uploads

---

## [2025.11.11‑1] - 2025-11-11

### Fixed
- Decimal handling for PVOutput extended data (#59)

---

## [2025.11.11] - 2025-11-11

### Fixed
- Missing device class for enumerations.  
- Missing data type in derived sensors (#59)

### Changed
- PVOutput end‑of‑day verification improvements.  
- Upgraded psutil and ruamel‑yaml

### Added
- New timeout/retry configuration options

---

## [2025.10.21] - 2025-10-21

### Fixed
- PVOutput donation detection.  
- PVOutput error handling.  
- AC/DC charger handling during grid outage

### Changed
- Minimum scan interval now 1s.  
- PVOutput uploads now use power over interval.  
- Entity ID allowed for PVOutput extended data.  
- Added NET_OF_BATTERY option.  
- Upgraded psutil

### Added
- Battery data uploads for PVOutput donors.  
- Raw data publishing option

---

## [2025.10.15] - 2025-10-15

### Fixed
- Graceful exit when auto‑discovery fails (#49)

### Changed
- Minimum scan interval now 1s

### Added
- MQTT keepalive override (#47)

---

## [2025.10.14] - 2025-10-14

### Added
- Modbus timeout/retry overrides (#47)

---

## [2025.10.13] - 2025-10-13

### Fixed
- MQTT Client ID generation in low‑entropy environments (#47)

---

## [2025.10.12] - 2025-10-12

### Fixed
- Missing platform prefix in HA auto‑discovery (#44/#45)

### Changed
- PVOutput service refactoring

---

## [2025.10.5] - 2025-10-05

### Known Issues
- Invalid inverter Power Factor values outside 0.0–1.0 ignored (warnings only).  
- PVOutput end‑of‑day uploads sometimes fail silently

### Fixed
- Correct state class for Total Consumption on Smart Load ports (#39).  
- HA MQTT auto‑discovery now uses `default_entity_id`

### Changed
- Reworked PVOutput upload logic (scheduling, drift, enabling exports/imports, mid‑day visibility).  
- Auto‑discovery improvements (latency preference, duplicate serial filtering).  
- Retry MQTT connection 3× at 30‑second intervals.  
- Upgraded `pymodbus` 3.11.2 → 3.11.3

### Added
- Modbus packet tracing when debugging enabled

---

## [2025.9.24] - 2025-09-24

### Fixed
- Auto‑discovery duplication when Ethernet + Wi‑Fi connected (#36).  
- AC/DC Charger Start/Stop reversed.  
- MQTT subscriptions not renewed after reconnection.  
- PVOutput status uploads only sent when sensors update

### Added
- PVOutput extended data (up to six numeric classes).  
- Verification + retry of daily uploads

### Changed
- Refactored Phase sensors, locking strategy, Modbus handling.  
- Added sanity checks to power factor + temperature sensors.  
- Upgraded builder + dependencies (`pymodbus`, `psutil`).  
- Dependabot bumps (#32, #33, #35).  
- Development updates (#37)

---

## [2025.8.31] - 2025-08-31

### Fixed
- Resetting calculated daily sensors on restart.  
- Incorrect AC/DC Charger button names

### Changed
- Upgraded `requests`, `ruamel.yaml`.  
- Alarm sensor value length capped at 255 chars.  
- `.yaml` files excluded from stale cleanup

---

## [2025.8.17] - 2025-08-17

### Added
- Auto‑discovery of Sigenergy hosts + device IDs.  
- Option to upload grid imports instead of consumption

### Changed
- Upgraded `pymodbus` to 3.11.1

---

## [2025.8.15] - 2025-08-15

### Fixed
- AssertionError when creating AC Charger device

---

## [2025.8.12] - 2025-08-12

### Added
- Support for self‑signed MQTT TLS certificates (#21)

---

## [2025.8.11] - 2025-08-11

### Fixed
- Smart Load Power sensors had incorrect units + device class (#20)

### Changed
- Sensor attributes include derived‑source metadata.  
- Consumed Power includes AC/DC Charger output.  
- Alarms + charger power refresh at realtime interval.  
- Upgraded to `pymodbus` 3.11.0

### Added
- MQTT TLS/SSL support (#19)

---

## [2025.8.5] - 2025-08-05

### Fixed
- PVOutput iteration errors (#16).  
- Infinite loop on PVOutput error (#16).  
- Incorrect device/state class for Reactive Power Adjustment Feedback.  
- Event‑loop binding error during metrics publish.  
- MQTT connection failures now logged

### Changed
- Improved scan interval accuracy.  
- Improved exception logging.  
- PVOutput warnings limited to once per hour

---

## [2025.8.2‑1] - 2025-08-02

### Fixed
- CLI option handling bug introduced in 2025.8.2 (#15)

---

## [2025.8.2] - 2025-08-02

### Fixed
- Max Charge/Discharge/PV Max Power limits unavailable with Remote EMS (#12).  
- Incorrect publishing of unpublishable sensors.  
- Warning logs for `None` state files.  
- Incorrect Modbus Protocol version in HA.  
- Inverter hardware version not updating.  
- Alarm list workaround.  
- Modbus connection failure handling improved

### Changed
- Upgraded dependencies (`paho-mqtt`, `pymodbus`, `requests`, `ruamel.yaml`).  
- Cleaned debug‑only messages.  
- Removed stale state files

### Added
- Modbus read/write metrics.  
- Online/offline status topic.  
- New inverter sensors previously returning ILLEGAL DATA ADDRESS.  
- Update topic included in updatable sensor attributes.  
- Warning if PVOutput source topics stale

### Removed
- Deprecated PVOutput interval options.  
- Charger statistics when no chargers defined

---

## [2025.7.26‑1] - 2025-07-26

### Fixed
- Docker build

---

## [2025.7.26] - 2025-07-26

### Fixed
- Alarm values returned as list.  
- systemd offline behaviour.  
- Warning logs for `None` state files.  
- Removed stale persistent state files.  
- Incorrect Modbus protocol version in Plant Device Info

### Changed
- Simplified MQTT topic structure option.  
- Upgraded paho‑mqtt, pymodbus, requests, ruamel.yaml

---

## [2025.7.20] - 2025-07-20

### Fixed
- Write operation failures (#9)

### Added
- Average PV string voltage to PVOutput.  
- Optional temperature upload

---

## [2025.7.13‑1] - 2025-07-13

### Fixed
- Daily energy sensors disabled at midnight

---

## [2025.7.13] - 2025-07-13

### Fixed
- PVOutput peak‑power reporting.  
- PVOutput values off by factor of 10

---

## [2025.7.10] - 2025-07-10

### Fixed
- Slider stepping.  
- Sanity checks for power/energy sensors.  
- Negative consumption handling.  
- Modbus protocol updates (V2.6, V2.7).  
- Many new Modbus sensors

---

## [2025.6.14] - 2025-06-14

### Added
- EMS Work Mode “Time‑Based Control”

### Fixed
- Inverter Device Info not updating.  
- Spurious PVOutput peak values.  
- Empty MQTT payload handling (#4)

---

## [2025.6.11] - 2025-06-11

### Added
- Scan interval override options

### Fixed
- PVOutput peak‑power scheduling

---

## [2025.6.5] - 2025-06-05

### Fixed
- PVOutput daily peak power loss.  
- Modbus locking improvements

---

## [2025.6.1] - 2025-06-01

### Fixed
- PV string power calculation (#2).  
- Remote EMS availability logic.  
- Daily accumulation resets.  
- Enphase Smart‑Port daily PV energy.  
- Negative lifetime statistics (#2)

### Added
- Remote‑EMS sensor hiding.  
- Per‑sensor debug logging

---

## [2025.5.30‑1] - 2025-05-30

### Fixed
- Fix for failed start on 3‑phase installations (#3)

---

## [2025.5.30] - 2025-05-30

### Fixed
- Multiple Modbus write, sensor applicability, precision, PVOutput config, CLI/env handling, and exit‑path bugs.  
- Logging level corrections (#2)

### Added
- Sanity‑checking limits for Modbus values.  
- Sanity check on GridSensorActivePower (±100 kW) (#1)

---

## [2025.5.24] - 2025-05-24

### Changed
- Daily Peak PV Power auto‑update at 21:45.  
- Minor bug fixes and testing improvements.  
- Improved debugging of configuration overrides

### Added
- Documentation of MQTT topics

---

## [2025.5.18] - 2025-05-18

### Fixed
- Device sensor publishable overrides.  
- AC‑Charger initialisation

### Added
- `--modbus-read-only` and related environment variables

---

## [2025.5.16‑1] - 2025-05-16
### Fixed
- Validation issues

---

## [2025.5.16] - 2025-05-16

### Fixed
- MQTT config processed twice

---

## [2025.5.15] - 2025-05-15

### Fixed
- Handling of overrides producing lists

### Changed
- Added override key to exception messages

---

## [2025.5.13] - 2025-05-13

### Fixed
- Publishing issues

---

## [2025.5.12] - 2025-05-12

### Fixed
- Various bug fixes

### Added
- Environment variable configuration.  
- Python & Docker build publishing

---

## [2025.5.10] - 2025-05-11

### Note
- Installation now via `pip`

### Bug Fixes
- Task sleep interval.  
- Smart‑port CLI option.  
- AC Charger handling.  
- MQTT initial connection handling.  
- Config filename whitespace.  
- Retry‑interval minimum

### Improvements
- Environment variable support.  
- Modbus Protocol version shown in Plant

---

## [2025.5.8] - 2025-05-08

### Fixed
- Retry‑on‑failure logic

---

## [2025.5.7] - 2025-05-07

- First public release

---
