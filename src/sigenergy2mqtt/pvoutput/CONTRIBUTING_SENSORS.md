# PVOutput Sensor Usage – 2026-12-19

Method: built the real sensor graph with the repo's dummy-Modbus harness
(`tests/utils/modbus_sensors.py`), then ran the real `get_pvoutput_services()`
under 12 configuration variants and checked each PVOutput group's `enabled`
and `requires_donation` flags. Protocol version used: V2_10 (latest).

Columns:
- **Register** – Modbus start address.
- **Dev** – Modbus device address (247 = plant; 1 = inverter; real inverters use their own address).
- **Count** – register count.
- **Type** – data type.
- **Proto** – ProtocolVersion that defines the register.
- **Unit** – the sensor's unit.
- **Gain** – the sensor's gain (raw register value is divided by this).

Derived sensors have no register of their own, so the source sensors are listed.

## 1. Contributes in the default configuration

| PVOutput key | Sensor | Register | Dev | Count | Type | Proto | Unit | Gain | Condition |
|---|---|---|---|---|---|---|---|---|---|
| v6 Voltage | PhaseVoltage A | 31011 | 1 | 2 | UINT32 | V1_8 | V | 100 | `voltage` = `l/n-avg` (default) |
| v6 Voltage | PhaseVoltage B | 31013 | 1 | 2 | UINT32 | V1_8 | V | 100 | `voltage` = `l/n-avg` (default) |
| v6 Voltage | PhaseVoltage C | 31015 | 1 | 2 | UINT32 | V1_8 | V | 100 | `voltage` = `l/n-avg` (default) |
| v2 Generation power | TotalLifetimePVEnergy ← PlantPVTotalGeneration | 30088 | 247 | 4 | UINT64 | V2_6 | kWh | 100 | always |
| v2 Generation power | TotalLifetimePVEnergy ← ThirdPartyLifetimePVEnergy | 30196 | 247 | 4 | UINT64 | V2_7 | kWh | 100 | always (protocol ≥ V2_7) |
| pp Peak power | TotalPVPower ← PlantPVPower | 30035 | 247 | 2 | INT32 | V1_8 | W | 1 | always |
| pp Peak power | TotalPVPower ← ThirdPartyPVPower | 30194 | 247 | 2 | INT32 | V2_7 | W | 1 | always (protocol ≥ V2_7) |

## 2. Conditional contributors

### Consumption (`consumption`) – key v4

| Sensor | Register | Dev | Count | Type | Proto | Unit | Gain | Required option |
|---|---|---|---|---|---|---|---|---|
| TotalLoadConsumption | 30094 | 247 | 4 | UINT64 | V2_6 | kWh | 100 | `consumption` = `consumption` or `net-of-battery` |
| ESSTotalChargedEnergy (+) | 30200 | 247 | 4 | UINT64 | V2_7 | kWh | 100 | `consumption` = `net-of-battery` |
| ESSTotalDischargedEnergy (−) | 30204 | 247 | 4 | UINT64 | V2_7 | kWh | 100 | `consumption` = `net-of-battery` |
| PlantTotalImportedEnergy | 30216 | 247 | 4 | UINT64 | V2_7 | kWh | 100 | `consumption` = `imported` |

`consumption = imported` now feeds v4 from `PlantTotalImportedEnergy` (change merged from main).

### Voltage (`voltage`) – key v6

| Sensor | Register(s) | Dev | Count | Type | Proto | Unit | Gain | Required option |
|---|---|---|---|---|---|---|---|---|
| PhaseVoltage A | 31011 | 1 | 2 | UINT32 | V1_8 | V | 100 | `voltage` = `l/n-avg` (default), `l/l-avg` (three-phase only), or `phase-a` |
| PhaseVoltage B | 31013 | 1 | 2 | UINT32 | V1_8 | V | 100 | `voltage` = `l/n-avg`, `l/l-avg`, or `phase-b` |
| PhaseVoltage C | 31015 | 1 | 2 | UINT32 | V1_8 | V | 100 | `voltage` = `l/n-avg`, `l/l-avg`, or `phase-c` |
| PVVoltageSensor PV1–PV4 | 31027, 31029, 31031, 31033 | 1 | 1 | INT16 | V1_8 | V | 10 | `voltage` = `pv` |
| PVVoltageSensor PV5–PV16 | 31042–31064 (step 2) | 1 | 1 | INT16 | V2_4 | V | 10 | `voltage` = `pv` |
| PVVoltageSensor PV17–PV36 | 31066–31104 (step 2) | 1 | 1 | INT16 | V2_8 | V | 10 | `voltage` = `pv` |

PV string sensors exist only for strings the inverter reports. The 36 above is the maximum for the test model.

### Export and import (`exports`, `imports`)

| PVOutput key | Sensor | Register | Dev | Count | Type | Proto | Unit | Gain | Required option |
|---|---|---|---|---|---|---|---|---|---|
| e (plus ep/eo/es/eh by tariff period) | GridSensorDailyExportEnergy ← PlantTotalExportedEnergy | 30220 | 247 | 4 | UINT64 | V2_7 | kWh | 100 | `exports` = `true` |
| ip (plus io/is/ih by tariff period) | GridSensorDailyImportEnergy ← PlantTotalImportedEnergy | 30216 | 247 | 4 | UINT64 | V2_7 | kWh | 100 | `imports` = `true` |

With no tariffs configured, imports go to `ip`. The parent `IMPORTS` group has an empty payload key and never writes a value itself.

### Battery (`battery-power`) – donation required, keys b1–b5

| PVOutput key | Sensor | Register | Dev | Count | Type | Proto | Unit | Gain | Required option |
|---|---|---|---|---|---|---|---|---|---|
| b1 Battery power | ESSTotalChargedEnergy (+) / ESSTotalDischargedEnergy (−) | 30200 / 30204 | 247 | 4 | UINT64 | V2_7 | kWh | 100 | `battery-power` = `lifetime` (default); donator |
| b1 Battery power | BatteryPower | 30037 | 247 | 2 | INT32 | V1_8 | W | 1 | `battery-power` = `instantaneous`; donator |
| b2 Battery SoC | PlantBatterySoC | 30014 | 247 | 1 | UINT16 | V1_8 | % | 10 | donator |
| b3 Battery capacity | PlantRatedEnergyCapacity | 30083 | 247 | 2 | UINT32 | V2_5 | kWh | 100 | donator |
| b4 Battery charged | ESSTotalChargedEnergy | 30200 | 247 | 4 | UINT64 | V2_7 | kWh | 100 | donator |
| b5 Battery discharged | ESSTotalDischargedEnergy | 30204 | 247 | 4 | UINT64 | V2_7 | kWh | 100 | donator |

b6 (Battery state) has no source sensor and is never uploaded.

### Extended fields v7–v12 (`extended.v7` … `extended.v12`) – donation required

Any numeric, publishable sensor can be selected: 581 sensors across 247 classes. Match on class name (e.g. `PlantPVPower`), object id, or `sensor.<object_id>`. Each uses that sensor's own unit and gain. Example: `PlantPVPower` (30035, count 2, INT32, V1_8, dev 247, W, gain 1).

### Temperature (`temperature-topic`) – key v5

Not a Sigenergy register. It takes an external MQTT topic or Home Assistant entity, so it has no register, unit or gain of its own.

## 3. Intentionally not uploaded (per comments on main)

These groups are deliberately disabled. Topics routed to them are dropped (not stored, subscribed to or uploaded).

| Sensor | Register | Dev | Count | Type | Proto | Unit | Gain | Routed to (disabled) |
|---|---|---|---|---|---|---|---|---|
| TotalLifetimePVEnergy | (derived) | – | – | UINT32 | V2_7 | kWh | 100 | v1 Generation energy. Its v2 path is live. |
| TotalLoadConsumption | 30094 | 247 | 4 | UINT64 | V2_6 | kWh | 100 | v3 Consumption energy. Its v4 path is live. |
| ESSTotalChargedEnergy / ESSTotalDischargedEnergy | 30200 / 30204 | 247 | 4 | UINT64 | V2_7 | kWh | 100 | v3. Their v4 and b-path uses are live. |
| TotalLoadDailyConsumption | 30092 | 247 | 2 | UINT32 | V2_6 | kWh | 100 | output `c` (daily consumption) |
| DailyChargeEnergy | 30566 | 1 | 2 | UINT32 | V1_8 | kWh | 100 | output `c` (only under `net-of-battery`) |
| DailyDischargeEnergy | 30572 | 1 | 2 | UINT32 | V1_8 | kWh | 100 | output `c` (only under `net-of-battery`) |
| TotalDailyPVEnergy | (derived) | – | – | UINT32 | V2_7 | kWh | 100 | output `g` (daily generation) |

Rationale from main: v1 and v3 are disabled because generation and consumption are uploaded as power (v2/v4), and PVOutput derives energy from them. `c` and `g` are derived by PVOutput from the power uploads.

## 4. Source sensors of derived sensors with no register

Derived sensors take their value from other sensors, not from a register. The sources
below are wired in `devices/plant/plant.py` (~L266–293) and `devices/plant/grid_sensor.py`
(~L54–64). Each row is a Modbus sensor the derived sensor reads from.

**TotalLifetimePVEnergy** (derived; UINT32, V2_7, kWh, gain 100) → v2 Generation power
(sum of the two sources)

| Source sensor | Register | Dev | Count | Type | Input | Proto | Unit | Gain |
|---|---|---|---|---|---|---|---|---|
| PlantPVTotalGeneration ("Lifetime PV Production") | 30088 | 247 | 4 | UINT64 | INPUT | V2_6 | kWh | 100 |
| ThirdPartyLifetimePVEnergy ("Lifetime Third-Party PV Production") | 30196 | 247 | 4 | UINT64 | INPUT | V2_7 | kWh | 100 |

**TotalPVPower** (derived; INT32, W, gain 1) → pp Peak power

| Source sensor | Register | Dev | Count | Type | Input | Proto | Unit | Gain |
|---|---|---|---|---|---|---|---|---|
| PlantPVPower ("PV Power") | 30035 | 247 | 2 | INT32 | INPUT | V1_8 | W | 1 |
| ThirdPartyPVPower ("Third-Party PV Power") | 30194 | 247 | 2 | INT32 | INPUT | V2_7 | W | 1 |

ThirdPartyPVPower is only added when the protocol is V2_7 or later. Below that, TotalPVPower
uses PlantPVPower alone.

**TotalDailyPVEnergy** (derived; UINT32, V2_7, kWh, gain 100) → output `g` (disabled)
Source is TotalLifetimePVEnergy, so its registers are those listed above (30088, 30196).

**GridSensorDailyExportEnergy** (derived; UINT64, V2_7, kWh, gain 100) → `e`, ep/eo/es/eh

| Source sensor | Register | Dev | Count | Type | Input | Proto | Unit | Gain |
|---|---|---|---|---|---|---|---|---|
| PlantTotalExportedEnergy ("Lifetime Exported Energy") | 30220 | 247 | 4 | UINT64 | INPUT | V2_7 | kWh | 100 |

**GridSensorDailyImportEnergy** (derived; UINT64, V2_7, kWh, gain 100) → ip/io/is/ih

| Source sensor | Register | Dev | Count | Type | Input | Proto | Unit | Gain |
|---|---|---|---|---|---|---|---|---|
| PlantTotalImportedEnergy ("Lifetime Imported Energy") | 30216 | 247 | 4 | UINT64 | INPUT | V2_7 | kWh | 100 |

## 5. Protocol version probe

`main/protocol_probe.py::probe_protocol` reads the plant (device 247) and tests the
candidates below in order. The first read that succeeds sets the protocol version. If
none succeed, the version falls back to V1_8.

| Order | Sensor | Address | Dev | Count | Input | Version probed | Type | Unit | Gain |
|---|---|---|---|---|---|---|---|---|---|
| 1 | ReactivePowerRegulationGradient | 40160 | 247 | 2 | HOLDING | V2_10 | UINT32 | %/s | 1000 |
| 2 | RemoteEMSPowerLimitGlobalEnable | 40162 | 247 | 1 | HOLDING | V2_10 | UINT16 | – | 1 |
| 3 | GridPhaseCurrent (Phase A) | 30292 | 247 | 2 | INPUT | V2_10 | INT32 | A | 100 |
| 4 | PlantPVTotalGenerationToday | 30272 | 247 | 2 | INPUT | V2_9 | UINT32 | kWh | 100 |
| 5 | TotalLoadPower | 30284 | 247 | 2 | INPUT | V2_8 | INT32 | W | 1 |
| 6 | ThirdPartyPVPower | 30194 | 247 | 2 | INPUT | V2_7 | INT32 | W | 1 |
| 7 | TotalLoadDailyConsumption | 30092 | 247 | 2 | INPUT | V2_6 | UINT32 | kWh | 100 |
| 8 | PlantBatterySoH | 30087 | 247 | 1 | INPUT | V2_5 | UINT16 | % | 10 |

Fallback: V1_8 when all eight fail. Each candidate's address matches the sensor's own
address. GridPhaseCurrent's phase-A constant is `PHASE_A_ADDRESS` (30292), which the probe reads.

## 6. Caveats

- A sensor exists only when the device's protocol supports its register. Below V2_7, `TotalPVPower` uses `PlantPVPower` alone.
- Inverter-level sensors use each inverter's own Modbus address. All inverters' sensors are matched, so multi-inverter systems average across them.
- Gain is the sensor attribute. The PVOutput topics do not use it directly: `get_gain()` in `pvoutput/__init__.py` maps kWh sensors with gain 100 to a multiplier of 10, and other sensors keep their gain. The upload unit is set by PVOutput's own field definition, not by the sensor unit.
- Verified with the dummy-Modbus test harness, not on hardware.
