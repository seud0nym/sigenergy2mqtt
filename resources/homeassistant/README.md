# Home Assistant

## Install Mosquitto Broker

Follow [these instructions](https://github.com/home-assistant/addons/blob/master/mosquitto/DOCS.md) to install the Mosquitto MQTT Broker app, if you have not already done so (unless you already have an MQTT broker available).

## Set up Repository

You need to add my Home Assistant Apps repository first, and then you will be able to add the `sigenergy2mqtt` app.

### Automatically Add Repository

[![Open your Home Assistant instance and show the add app repository dialogue with a specific repository URL pre-filled.](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fseud0nym%2Fhome-assistant-addons)

### Manually Add Repository

Follow these steps to get the app repository installed on your Home Assistant system:

1. Navigate in your Home Assistant frontend to **Settings** -> **Apps** -> **App store**.
1. Click the three vertical dots in the top-right corner and select **Repositories**.
1. Enter https://github.com/seud0nym/home-assistant-addons and click the **ADD** button.
1. Close the Repositories window and refresh.

## Minimum Requirements

- A Sigenergy ESS or PV Inverter, with the Modbus-TCP server enabled by your installer
- The Home Assistant [Mosquitto broker app](https://github.com/home-assistant/addons/blob/master/mosquitto/DOCS.md) or an existing MQTT broker that you have already integrated with Home Assistant.

## Installation

1. Select the `sigenergy2mqtt` app in the Home Assistant Apps Store
1. Enter the configuration details on the Configuration tab, and save.
1. Start the app from the Info tab.

> [!IMPORTANT]
> For **new** installs that will be used by Home Assistant 2026.11.0 and later, you should ensure that you _enable_ child devices in the Advanced Configuration section.
> See the configuration [README.md](../configuration/README.md#child-devices) for more information.

## Post-Installation

You can set the current values for daily accumulation sensors from the mySigen app through the MQTT device screen. The screen contains controls for inputting the values.

## Diagnostics and Solar Dashboard

`sigenergy2mqtt` provides a simple diagnostics web server accessible from the `Open Web UI` button in the app configuration where system metrics can be found. There is also a simple Solar & Battery dashboard available via the diagnostics Web UI.

## Statistics Reports

If Cloud API access is enabled and a [Report Email](../configuration/README.md#opt_cloud_report_email) address is configured, the `Sigenergy Cloud` device has a **Send Report** button that asks Sigenergy to email a statistics report to that address, in the same way as requesting a report in the mySigen app.

Two selects choose the report:

- **Report Period**:
  - `Today`: hourly figures for today so far.
  - `Yesterday`.
  - `This Week`, `This Month` or `This Year`: from the start of the current week (Monday), month or year to today.
  - `Last Week` (Monday to Sunday), `Last Month` or `Last Year`: the previous complete period.
- **Report Type**: `Energy` (solar, load, battery charge/discharge, grid import/export and third-party inverter energy, plus revenue) or `Power` (solar, load, battery, grid and third-party inverter power readings).

The selects default to `Yesterday` and `Energy` each time `sigenergy2mqtt` starts. Only the `Yesterday` report has been confirmed against the mySigen app so far.

To have reports emailed automatically, use an automation that sets the selects, waits for them to show the new values, and then presses the button. For example, a daily energy report every morning, and a monthly summary on the 1st:

```yaml
alias: Email Sigenergy reports
triggers:
  - trigger: time
    at: "06:00:00"
actions:
  - action: select.select_option
    target:
      entity_id: select.sigen_0_cloud_statistics_report_type
    data:
      option: Energy
  - action: select.select_option
    target:
      entity_id: select.sigen_0_cloud_statistics_report_period
    data:
      option: Yesterday
  - wait_template: "{{ is_state('select.sigen_0_cloud_statistics_report_period', 'Yesterday') and is_state('select.sigen_0_cloud_statistics_report_type', 'Energy') }}"
    timeout: "00:00:30"
    continue_on_timeout: false
  - action: button.press
    target:
      entity_id: button.sigen_0_cloud_statistics_report_send
  - if:
      - condition: template
        value_template: "{{ now().day == 1 }}"
    then:
      - delay: "00:01:00"
      - action: select.select_option
        target:
          entity_id: select.sigen_0_cloud_statistics_report_period
        data:
          option: Last Month
      - wait_template: "{{ is_state('select.sigen_0_cloud_statistics_report_period', 'Last Month') }}"
        timeout: "00:00:30"
        continue_on_timeout: false
      - action: button.press
        target:
          entity_id: button.sigen_0_cloud_statistics_report_send
mode: single
```

The entity IDs above assume the default entity ID prefix and the first plant; check the `Sigenergy Cloud` device for yours.

The select options are shown in the language `sigenergy2mqtt` is configured to use. If that is not English, replace `Energy`, `Yesterday` and `Last Month` (in both the `option` values and the `wait_template` checks) with the labels the selects show in your language, otherwise the automation times out without sending a report.

## MQTT Devices

For each Sigenergy host, an MQTT device will be created in Home Assistant. A host can be configured in the app Configuration tab, or it can be discovered automatically.

The first host will be called `Sigenergy Plant` (plant is the terminology used in the "Sigenergy Modbus Protocol", and is in the context of a power plant). Each plant will have one or more related MQTT devices, such as `Sigenergy Plant Grid Sensor` and `Sigenergy Plant Statistics`. Plants will also have associated inverters, and their names will include the model and serial number (e.g. `SigenStor CMUxxxxxxxxxx Energy Controller`). Each inverter will have an an Energy Storage System device (e.g. `SigenStor CMUxxxxxxxxxx ESS`) and as many PV String devices as the inverter supports. Chargers will be named `Sigenergy AC Charger` and `Sigenergy DC Charger`.

If Cloud API access is enabled, the Cloud and Gateway devices will also be created, along with a device for each battery and, optionally, a device for each inverter.

Example:
```
Sigenergy Plant
   ├─ Sigenergy Cloud
   │    ├─ SigenStor BAT 8.0 1
   │    ├─ SigenStor BAT 8.0 2
   │    ├─ SigenStor xxxxxxxxxx Energy Controller
   │    └─ Sigen Gateway SP AU
   ├─ Sigenergy Plant ESS Pre-Heating
   ├─ Sigenergy Plant Grid Code
   ├─ Sigenergy Plant Grid Sensor
   ├─ Sigenergy Plant Statistics
   ├─ Sigenergy AC Charger
   ├─ SigenStor CMUxxxxxxxxxx Energy Controller (ID 1)
   │    ├─ SigenStor CMUxxxxxxxxxx ESS
   │    ├─ SigenStor CMUxxxxxxxxxx PV String 1
   │    ├─ SigenStor CMUxxxxxxxxxx PV String 2
   │    ├─ SigenStor CMUxxxxxxxxxx PV String 3
   │    ├─ SigenStor CMUxxxxxxxxxx PV String 4
   │    └─ Sigenergy DC Charger
   └─ SigenStor CMUyyyyyyyyyy Energy Controller (ID 2)
        ├─ SigenStor CMUyyyyyyyyyy ESS
        ├─ SigenStor CMUyyyyyyyyyy PV String 1
        ├─ SigenStor CMUyyyyyyyyyy PV String 2
        └─ Sigenergy DC Charger
```

> [!IMPORTANT]
> Not all devices will be created for every installation. The `ESS Pre-Heating` device, for example, is only applicable to the Sigen PV M1-HYA/HYB series. AC and DC Charger devices are only created if you have a charger installed.

## Beta Channel

A beta channel is available for testing new features and bug fixes before stable releases. Beta apps require **Advanced Mode** enabled in your Home Assistant profile.

> [!WARNING]
> Running both stable and beta versions simultaneously is not recommended. The app can _not_ detect or prevent this.
> It is up to _you_ to ensure that you do not run both the stable and beta releases simultaneously!


### Automatic

[![Open your Home Assistant instance and show the add app repository dialogue with a specific repository URL pre-filled.](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fseud0nym%2Fhome-assistant-addons%23beta)

### Manual

1. Navigate in your Home Assistant frontend to **Settings** -> **Apps** -> **App store**.
1. Click the three vertical dots in the top-right corner and select **Repositories**.
1. Enter https://github.com/seud0nym/home-assistant-addons#beta and click the **ADD** button.
1. Close the Repositories window and refresh.
