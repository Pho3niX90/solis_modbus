# Solis Modbus Integration for Home Assistant

## Description

The Solis Modbus Integration for Home Assistant is a streamlined solution to connect your Solis inverter with Home Assistant. This integration was inspired by [fboundy's ha_solis_modbus](https://github.com/fboundy/ha_solis_modbus/tree/main). However, it enhances the native Modbus integration in Home Assistant by consolidating multiple register queries into single calls, eliminating unnecessary overhead.
## Documentation
https://solis-modbus.readthedocs.io/

## Solis cloud
With older datalogger firmware, Solis Cloud loses its connection while this integration is polling the inverter.
Recent datalogger firmware (for example `100121cf`, `100121d0` and the `100141dx` releases on the S2-WL-ST) lets
Solis Cloud and Modbus work at the same time. If you are affected, ask Solis support to update your datalogger firmware;
they may need to be asked for a version that supports Modbus alongside the cloud.

Alternatively, use a Waveshare (or similar RS485) device. You will still have the option to disable the modbus when
updates are required. See https://github.com/Pho3niX90/solis_modbus/discussions/154 for user reports.

## Installation
[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=Pho3niX90&repository=solis_modbus&category=integration)

To install the Solis Modbus Integration, follow these steps:

1. Open your Home Assistant instance.
2. Navigate to the "HACS".
3. Click the 3 dots menu
![img.png](https://raw.githubusercontent.com/Pho3niX90/solis_modbus/master/img.png)
4. Click on "Custom Repositories"
![img_1.png](https://raw.githubusercontent.com/Pho3niX90/solis_modbus/master/img_1.png)
5. Fill in the repository "https://github.com/Pho3niX90/solis_modbus", and category "Integration"
6. Now search for "Solis Modbus"
![img_2.png](https://raw.githubusercontent.com/Pho3niX90/solis_modbus/master/img_2.png)
7. Click on Download

## Total Sensors
Whilst the solis inverters do provide total sensors for today, yesterday, month and year. I highly suggest to create a utility meter in HA, as a time difference between HA and Solis might have the values reset before midnight, causing issues in charts.

## Manual Installation
1. Copy the "solis_modbus" folder into your "custom_components" folder

## Setup
1. Navigate to Settings -> Devices & Services
2. Click on "+ Add Integration"
3. Search for "Solis Modbus"
4. Follow the configuration steps:

### Configuration
**Connection Type**:
- **TCP (WiFi Dongle)**: Native Modbus TCP connection, typically used with Solis Data Logging Sticks (DLS), WiFi dongles, or Ethernet gateways that convert Modbus RTU to Modbus TCP. Requires an IP address and port (default: 502)
- **Serial (RS485)**: Modbus RTU connection using a directly connected USB-RS485 adapter or supported serial proxy. Requires a serial port or device path, which can be selected from a list or entered manually on Home Assistant 2026.5+. Also supports `socket://` and `rfc2217://` serial gateways, although `socket://` connections may not reliably recover following network interruptions.  ESPHome serial proxies such as **Home Assistant Connect AUX-2** are supported too; see the [Connect AUX-2 guide](https://solis-modbus.readthedocs.io/en/latest/connect-aux-2.html). On Home Assistant 2026.9+ the port also shows up under **Settings → Connectivity → Serial** as used by Solis Modbus.
- **RTU over TCP (RS485 Ethernet Gateway)**: Modbus RTU communication over a TCP connection, intended for transparent RS485-to-Ethernet gateways that forward raw Modbus RTU frames without converting them to Modbus TCP. Requires an IP address and port (default: 502).

**Inverter Serial**: (Required)
- Enter your inverter's serial number. This is now **mandatory** for generating unique entity IDs and ensuring configuration stability.

**Poll Interval**:
- Customize how frequently sensors update. Faster polling provides more real-time data but increases Modbus load.

**Number of MPPTs** (under *Configure*):
- How many DC voltage, current and power sensors to create, one set per MPPT. Most models report up to 4, and existing setups keep all 4 until you lower it.
- Multi-MPPT string inverters (`3P(80-110)K-5G` up to 15, `S5-GC` up to 6) also get a current sensor for each PV string, two per MPPT. Setup reads the count from the inverter (DC input type and string layout); if the read fails it uses the model default (10 for `3P(80-110)K-5G`, 4 for `S5-GC`), which you can correct here. Existing `S5-GC` setups keep DC 1-4: set the count here, for example 3 on a 25-33K.

### What's new in 4.2.3

**Fix for [#452](https://github.com/Pho3niX90/solis_modbus/issues/452)** — v4.2.0 could create duplicate entities (original `Unavailable`, new live copy often with a location prefix in the `entity_id`) when sensor definition dicts changed.

- **4.1.6 → 4.2.3**: no duplicates; `entity_id`s stay the same; only internal `unique_id`s are rewritten.
- **4.2.0–4.2.2 → 4.2.3**: original `entity_id`s restored; orphan duplicates removed. Recorder history from the live duplicate is *intended* to follow via Home Assistant’s entity rename (see caveats in the [Migration Guide](https://solis-modbus.readthedocs.io/en/latest/migration.html)).
- Sensors that only existed from v4.2.0 onward (no pre-duplicate twin) keep their current `entity_id`, including any location prefix from the device name at first registration.
- If Energy dashboard was pointed at a location-prefixed duplicate, re-select the restored original once.

### What's new in 4.2.0

**New features**
- **Remote Dispatch** (dispatch-capable firmware, register 34502 = 0xAA55): `solis_modbus.solis_dispatch` commands real-time goal-seeking control — *"hold grid import at 6 kW"*, *"charge battery at 3 kW"*, PV shutdown, per-dispatch SOC windows — with an **inverter-side failsafe** (the inverter reverts by itself if HA goes silent). `solis_dispatch_schedule` programs up to six **inverter-resident** daily periods that keep executing even if Home Assistant dies. Dispatch state is exposed as sensors (44100-44112).
- **New telemetry**: fault/status bitfield words (33116-33123), battery/backup settings mirrors + fast (<1 s) battery current (33200-33217), EPM live state (33246-33250), inverting/rectifying bridge power (33157), remote-dispatch capability flags (34502/34503).
- **Instant output clamp** (GrugBus-verified 43081 + 43070 gate): watt-level AC output limiting — number entity is registry-disabled by default; enable it to use.
- **Storage Mode select** (renamed from "Work Mode", issue #413): mode changes now clear all conflicting mode bits — switching Self-Use ↔ Peak Shaving ↔ Feed-in writes exactly the values SolisCloud uses (grid-charge and wakeup bits are preserved). New *Reserve / Backup* options. The raw register value is exposed as a state attribute for debugging.
- **Dual-meter support** (issue #425): enable *"Second smart meter installed"* to poll the Meter 2 block (33300-33337) on "Grid + PV Inverter" installs — per-phase V/A/W, total power, PF, frequency and lifetime import/export counters.
- **Direct-meter grid energy for string inverters** (issue #410): grid import/export lifetime counters read from the attached meter (registers 3283-3286), for S5-GR3P-style installs without an EPM.
- **Read-only mode completed** (issue #149): under either reduced **poll profile**, control entities (numbers/switches/selects/times) are no longer created.
- **Poll profiles** (issue #457): the *"Essential sensors only"* toggle is now a **Poll profile** select — *Full*, *Essential* or *Extreme*. Extreme polls only the live meter/CT and PV groups (plus the one-off identity groups), which is few enough Modbus frames that the fast-interval floor drops from 10s to **2s** — for tight control loops such as export limiting against grid voltage rise (issue #451). An opt-in toggle adds the battery/load group (SOC, household load, battery and grid-port power) for battery-aware automations, and another adds the Smart Port AC power group (phase A/B/C active power, registers 34391–34393) for AC-coupled PV behind the Smart Port (issue #501; Smart Port models only). Existing `essential_only` settings migrate automatically. Entities outside the chosen profile are **not created**, rather than created and left unavailable.
  Extreme mode is an optimisation, **not** a protection or compliance mechanism: a Home Assistant control loop cannot satisfy G100's requirement that an export limitation scheme hold its limit through component or communications failure.
- **Diagnostics**: download a redacted support dump from the integration's menu.
- **Repairs**: a repair issue is raised when the datalogger is unreachable for a sustained period, and auto-clears on reconnect.
- New AC-grid-port lifetime energy sensors (registers 33186-33189, protocol Ver3.4).

**Fixes** (highlights)
- "Solis Modbus Enabled" switch actually enables/disables polling again.
- Leaving a "+ TOU" work mode via the select is possible again.
- Options changes now apply immediately (no restart needed).
- Reduced Modbus retry storms on S2-WL sticks (issues #395/#406) — pymodbus retries lowered; the integration's own watchdog handles recovery.
- Lifetime energy counters decode as unsigned (can no longer wrap negative and corrupt the Energy dashboard).
- Grid-TOU time entities are no longer created for grid/string inverters.

**Monthly grid energy** (issue #400): the inverter's Modbus map has no monthly grid import/export registers (SolisCloud computes those server-side). Use a [utility meter helper](https://www.home-assistant.io/integrations/utility_meter/) instead:

```yaml
utility_meter:
  monthly_grid_import:
    source: sensor.solis_inverter_today_energy_imported_from_grid
    cycle: monthly
```

### Version 4.0+ Migration (Important)
As of version 4.0+, the integration uses the **Inverter Serial Number** to generate unique IDs for all entities.
- **New Installs**: Will use Serial Number automatically.
- **Existing Installs**:
    - The integration will attempt to migrate your existing entities (which might use Host ID or the deprecated "Identification" string) to the new Serial Number format automatically on startup.
    - If your configuration is missing the Serial Number, migration will be **deferred**, and a persistent notification will ask you to Reconfigure the integration to add it.
    - **No history is lost** during this migration.

See also **v4.2.3** above and the full [Migration Guide](https://solis-modbus.readthedocs.io/en/latest/migration.html) for the [#452](https://github.com/Pho3niX90/solis_modbus/issues/452) duplicate-entity fix.

**Deprecated Settings**:
- **Identification**: This field has been removed from the setup form. If you previously used it, the integration will still read it internally to migrate your old entities, but it is no longer user-configurable.

`Connection Type`: S2 is the default option, only select waveshare if you are using a waveshare device, and some sensors are higher than normal, see here https://solis-modbus.readthedocs.io/en/latest/sensors.html#waveshare

# [JK BMS](https://github.com/Pho3niX90/jk-bms-card)
Get the card here : https://github.com/Pho3niX90/jk-bms-card
![img_jk_bms.png](images/img_jk_bms.png)

# [Solar card setup](https://github.com/slipx06/sunsynk-power-flow-card):
![img_solar_card.png](images/img_solar_card.png)
```yaml
type: custom:sunsynk-power-flow-card
view_layout:
  grid-area: flow
cardstyle: lite
large_font: true
show_solar: true
panel_mode: true
card_height: 415px
inverter:
  model: solis
  modern: false
  colour: '#959595'
  autarky: 'no'
solar:
  mppts: 2
  show_daily: false
  colour: '#F4C430'
  animation_speed: 9
  max_power: 9600
  pv1_name: West
  pv2_name: North
battery:
  energy: 14280
  shutdown_soc: 20
  show_daily: true
  colour: pink
  animation_speed: 6
  max_power: 6000
load:
  show_aux: false
  show_daily: true
  animation_speed: 8
  max_power: 6000
  additional_loads: 2
  load2_name: Geyser
  load2_icon: mdi:heating-coil
  load1_name: Pool
  load1_icon: mdi:pool
grid:
  show_daily_buy: true
  no_grid_colour: red
  animation_speed: 8
  max_power: 6000
  invert_grid: true
entities:
  dc_transformer_temp_90: sensor.solis_temperature
  day_battery_charge_70: sensor.solis_today_battery_charge_energy
  day_battery_discharge_71: sensor.solis_today_battery_discharge_energy
  day_load_energy_84: sensor.solis_today_energy_consumption
  day_grid_import_76: sensor.solis_today_energy_imported_from_grid
  day_grid_export_77: sensor.solis_today_energy_fed_into_grid
  day_pv_energy_108: sensor.solis_pv_today_energy_generation
  inverter_voltage_154: sensor.solis_a_phase_voltage
  load_frequency_192: sensor.solis_grid_frequency
  inverter_current_164: sensor.solis_a_phase_current
  inverter_power_175: sensor.solis_backup_load_power
  grid_power_169: sensor.solis_ac_grid_port_power
  battery_voltage_183: sensor.solis_battery_voltage
  battery_soc_184: sensor.solis_battery_soc
  battery_power_190: sensor.solis_battery_power
  battery_current_191: sensor.solis_battery_current
  essential_power: sensor.solis_backup_load_power
  grid_ct_power_172: sensor.solis_meter_total_active_power
  pv1_voltage_109: sensor.solis_dc_voltage_1
  pv1_current_110: sensor.solis_dc_current_1
  pv1_power_186: sensor.solis_dc_power_1
  pv2_power_187: sensor.solis_dc_power_2
  pv_total: sensor.solis_total_dc_output
  pv2_voltage_111: sensor.solis_dc_voltage_2
  pv2_current_112: sensor.solis_dc_voltage_2
  grid_voltage: sensor.solis_a_phase_voltage
  battery_current_direction: sensor.solis_battery_current_direction
  inverter_status_59: sensor.solis_current_status
  remaining_solar: sensor.solcast_pv_forecast_forecast_remaining_today
```

## Settings Card Example
![img_4.png](images/img_4.png)
```yaml
type: vertical-stack
cards:
  - type: horizontal-stack
    cards:
      - type: entities
        entities:
          - entity: number.solis_time_charging_charge_current
            name: Charge Current
        state_color: true
  - type: horizontal-stack
    cards:
      - type: entities
        entities:
          - entity: number.solis_time_charging_discharge_current
            name: Discharge Current
        state_color: true
  - type: entities
    entities:
      - entity: switch.solis_time_of_use_mode
        type: custom:multiple-entity-row
        name: Charge Slot 1
        toggle: true
        state_header: TOU
        state_color: true
        icon: mdi:timer
        entities:
          - entity: time.solis_time_charging_charge_start_slot_1
            name: Charge From
          - entity: time.solis_time_charging_charge_end_slot_1
            name: Charge To
      - entity: switch.solis_time_of_use_mode
        type: custom:multiple-entity-row
        name: Discharge Slot 1
        toggle: true
        state_header: TOU
        state_color: true
        icon: mdi:timer
        entities:
          - entity: time.solis_time_charging_discharge_start_slot_1
            name: Charge From
          - entity: time.solis_time_charging_discharge_end_slot_1
            name: Charge To
      - entity: switch.solis_time_of_use_mode
        type: custom:multiple-entity-row
        name: Charge Slot 2
        toggle: true
        state_header: TOU
        state_color: true
        icon: mdi:timer
        entities:
          - entity: time.solis_time_charging_charge_start_slot_2
            name: Charge From
          - entity: time.solis_time_charging_charge_end_slot_2
            name: Charge To
      - entity: switch.solis_time_of_use_mode
        type: custom:multiple-entity-row
        name: Discharge Slot 2
        toggle: true
        state_header: TOU
        state_color: true
        icon: mdi:timer
        entities:
          - entity: time.solis_time_charging_discharge_start_slot_2
            name: Charge From
          - entity: time.solis_time_charging_discharge_end_slot_2
            name: Charge To
      - entity: switch.solis_time_of_use_mode
        type: custom:multiple-entity-row
        name: Charge Slot 3
        toggle: true
        state_header: TOU
        state_color: true
        icon: mdi:timer
        entities:
          - entity: time.solis_time_charging_charge_start_slot_3
            name: Charge From
          - entity: time.solis_time_charging_charge_end_slot_3
            name: Charge To
      - entity: switch.solis_time_of_use_mode
        type: custom:multiple-entity-row
        name: Discharge Slot 3
        toggle: true
        state_header: TOU
        state_color: true
        icon: mdi:timer
        entities:
          - entity: time.solis_time_charging_discharge_start_slot_3
            name: Charge From
          - entity: time.solis_time_charging_discharge_end_slot_3
            name: Charge To
    state_color: true
view_layout:
  grid-area: a
```
Card inspiration from https://github.com/slipx06/Sunsynk-Home-Assistant-Dash

## Model notes

- [S6-EA1P6K-L compatibility and validation status](https://solis-modbus.readthedocs.io/en/latest/s6-ea1p6k-l.html)

## Tested
### Inverters
Solis and equivalent Axitec and Zonneplan inverters that users have confirmed working. **Setup model** is the model to pick in the config flow.

| Inverter | Setup model | Notes | Report |
|-|-|-|-|
| **Hybrid** | | | |
| S6-EH3P(12-20)K-H, incl. S6-EH3P12K-H, S6-EH3P15K-H, S6-EH3P20K-H | `S6-EH3P` | | [#93](https://github.com/Pho3niX90/solis_modbus/issues/93), [#474](https://github.com/Pho3niX90/solis_modbus/issues/474) |
| S6-EH3P(8-15)K02-NV-YD-L, incl. S6-EH3P8K02-NV-YD-L, S6-EH3P15K02-NV-YD-L | `S6-EH3P` | Low-voltage (48 V) battery model | [#234](https://github.com/Pho3niX90/solis_modbus/issues/234), [#404](https://github.com/Pho3niX90/solis_modbus/issues/404), [#516](https://github.com/Pho3niX90/solis_modbus/issues/516), [#600](https://github.com/Pho3niX90/solis_modbus/issues/600) |
| S6-EH3P10K-H-EU | `S6-EH3P` | | [#202](https://github.com/Pho3niX90/solis_modbus/issues/202) |
| S6-EH3P10K-H-ZP (Zonneplan) | `S6-EH3P10K-H-ZP` | Some firmware sends battery energy and AC grid port totals 10x/100x too high; the *Zonneplan battery energy correction* option fixes that. New setups on firmware DSP 0x15 / HMI 0x22 or newer get it switched off; turn it off if battery energy reads 10x too low, then correct the jump in the battery totals under Developer Tools → Statistics | [#191](https://github.com/Pho3niX90/solis_modbus/issues/191), [#563](https://github.com/Pho3niX90/solis_modbus/issues/563) |
| S6-EH1P6K-L-PRO | `S6-EH1P` | | |
| S6-EH1P6K-L-PLUS | `S6-EH1P` | In a parallel pair, use Modbus slave ID 1 to reach the master | [#208](https://github.com/Pho3niX90/solis_modbus/pull/208), [#489](https://github.com/Pho3niX90/solis_modbus/issues/489) |
| S6-EH1P8K-L-PLUS | `S6-EH1P` | AC-coupling sensors may read 0 | [#423](https://github.com/Pho3niX90/solis_modbus/issues/423) |
| S5-EH1P(3-6)K-L, incl. S5-EH1P5K-L, S5-EH1P6K-L | `S5-EH1P` | Some control registers revert on some firmware | [#89](https://github.com/Pho3niX90/solis_modbus/issues/89), [#94](https://github.com/Pho3niX90/solis_modbus/issues/94), [#475](https://github.com/Pho3niX90/solis_modbus/issues/475) |
| RHI-3K-48ES-5G | `RHI-1P` | Other single-phase 48ES-5G sizes should work the same way | [#97](https://github.com/Pho3niX90/solis_modbus/issues/97#issuecomment-2639807764), [#529](https://github.com/Pho3niX90/solis_modbus/issues/529) |
| RHI-3P10K-HVES-5G | `RHI-3P` | Inverter ignores the per-slot TOU charge current | [#249](https://github.com/Pho3niX90/solis_modbus/issues/249), [#393](https://github.com/Pho3niX90/solis_modbus/issues/393) |
| **Energy storage (AC-coupled)** | | | |
| S6-EA1P5K-L | `S6-EA1P` | | [#433](https://github.com/Pho3niX90/solis_modbus/discussions/433), [#514](https://github.com/Pho3niX90/solis_modbus/issues/514) |
| S6-EA1P6K-L | `S6-EA1P` | Disable direct PV input; see the [model notes](https://solis-modbus.readthedocs.io/en/latest/s6-ea1p6k-l.html) | [#531](https://github.com/Pho3niX90/solis_modbus/pull/531) |
| RAI-3K-48ES-5G | `RAI-3K-48ES-5G` | Monitoring confirmed; controls not yet tested | [#174](https://github.com/Pho3niX90/solis_modbus/issues/174), [#539](https://github.com/Pho3niX90/solis_modbus/issues/539) |
| **Grid-tied (string)** | | | |
| S6-GR1P4K | `S6-GR1P` | | [#84](https://github.com/Pho3niX90/solis_modbus/issues/84) |
| S5-GR1P8K | `S5-GR1P` | Reading works; power-limit control not confirmed | [#321](https://github.com/Pho3niX90/solis_modbus/issues/321) |
| S5-GR3P | `S5-GR3P` | Has no EPM; grid totals come from the attached meter | [#410](https://github.com/Pho3niX90/solis_modbus/issues/410), [#466](https://github.com/Pho3niX90/solis_modbus/issues/466) |
| S5-GC30K, S5-GC60K | `S5-GC` | 3-6 MPPTs (25-33K 3, 36-40K 4, 50K 5, 60K 6) and a current sensor per PV string. The string and MPPT 5-6 registers are untested on this model | [#173](https://github.com/Pho3niX90/solis_modbus/issues/173), [#180](https://github.com/Pho3niX90/solis_modbus/issues/180#issuecomment-2887414843) |
| Solis-100K-5G | `3P(80-110)K-5G` | 10 MPPTs and 20 PV string currents, plus total PV voltage/current. Other 80-110K-5G and -5G-PRO sizes have 6-10 MPPTs and should work with the count read at setup, but are untested | [#570](https://github.com/Pho3niX90/solis_modbus/issues/570), [#571](https://github.com/Pho3niX90/solis_modbus/pull/571) |
| 3P6K-4G | `3P(3-20)K-4G` | Some energy totals and clock entities unavailable | [#210](https://github.com/Pho3niX90/solis_modbus/issues/210) |
| 1P3.6K-4G | `1P(2.5-6)K-4G` | | [#230](https://github.com/Pho3niX90/solis_modbus/issues/230) |

Have a model that works but isn't listed? Open an issue or discussion so it can be added.

### Connections
| Connection | Works | Notes |
|-|-|-|
| Solis S2-WL-ST WiFi stick | ✅ | Some newer firmware closes local port 502; see [Troubleshooting](#troubleshooting) |
| Waveshare RS485-to-Ethernet | ✅ | Original metal-cased version uses RTU-over-TCP. Later RS485 TO ETH (B)/(C) models, including PoE variants, support Modbus TCP-to-RTU protocol conversion and can be configured to use native Modbus TCP |
| Elfin EW11 RS485-to-WiFi | ✅ | [#179](https://github.com/Pho3niX90/solis_modbus/issues/179), [#432](https://github.com/Pho3niX90/solis_modbus/issues/432) |
| USB-RS485 adapter | ✅ | [#410](https://github.com/Pho3niX90/solis_modbus/issues/410) |
| ESPHome serial proxy, e.g. Home Assistant Connect AUX-2 | ✅ | [Connect AUX-2 guide](https://solis-modbus.readthedocs.io/en/latest/connect-aux-2.html) |
| Solis S5-WiFi-ST | ⚠️ | Worked until firmware updates closed port 502; see [Troubleshooting](#troubleshooting) |
| Solis S3-WIFI-ST | ❌ | No Modbus TCP; replace it or [modify it](https://github.com/Pho3niX90/solis_modbus/discussions/39) ([#265](https://github.com/Pho3niX90/solis_modbus/issues/265), [#347](https://github.com/Pho3niX90/solis_modbus/issues/347)) |
| Solis DLS-W | ❌ | [#242](https://github.com/Pho3niX90/solis_modbus/issues/242) |

## Troubleshooting

### ⚠️ "Cannot connect" — datalogger firmware closing local port 502

Several Solis dataloggers (**S5-WiFi-ST**, and reports on **S2-WL-ST** too) have stopped
serving Modbus TCP after a firmware/OTA update. SolisCloud keeps working, so the inverter
looks perfectly healthy while Home Assistant can no longer reach it.

Check it from any PC on the same LAN — **no Home Assistant involved**:

```powershell
Test-NetConnection 192.168.1.50 -Port 502
```
```bash
nc -vz 192.168.1.50 502
```

If ping succeeds but the TCP test fails, the port is closed on the device and **no
integration setting will fix it** — nothing can reopen a port the logger has shut. Port 80
(the logger's own web UI) is usually dead too, which is a good confirmation.

Known workarounds:

* Raise it with Solis support — the more reports the better. Note that the S2-WL-ST
  product page does advertise Modbus TCP support, which gives you something to point at.
* Use an RS485-to-TCP bridge on the inverter's RS485 port instead of the logger's WiFi
  stick — an **Elfin EW11** and a **Waveshare RS485-to-Ethernet** have both been confirmed
  working by users who hit this. The integration then works normally.
* A direct USB RS485 adapter with the **serial** connection type also bypasses the logger.

See [issue #432](https://github.com/Pho3niX90/solis_modbus/issues/432) for the thread.

If the TCP test passes but setup still fails, or the port only stops answering after a few
tries, the logger may be out of connections rather than closed. Stop any other Modbus client
using it (another integration, a LAN scanner), reboot the logger and try once more. See
[issue #545](https://github.com/Pho3niX90/solis_modbus/issues/545).

### Restoring Sensor History
If a sensor's entity ID changes (e.g., during migration) and you lose its history, you can manually restore it using Home Assistant's statistics tool:

1. Navigate to **Developer Tools** -> **Statistics**.
2. Search for the sensor name (e.g., "Today Battery Charge Energy").
3. You will likely see two entries:
    - The **current** sensor (new ID, working).
    - The **historic** sensor (old ID, typically "Status: Recalculate", missing state, or similar issue). Note down it's ID
4. Click on the **current** sensor, click the gear icon, and now rename the "Entity ID" to the old one

Alternatively, this integration makes it much easier https://github.com/mayerwin/HA-Merge-Sensor-History

#### ⚠️ Note on Reconfiguration
If the reconfiguration flow does not ask for your **Serial Number**, please delete the device and re-add it as a new device.
* **Tip:** Rename the new device to match your old device's name and select **"Recreate Entity IDs"** during setup. This will ensure your history and dashboards remain functional. as mentioned here [Comment by 0rangutan](https://github.com/Pho3niX90/solis_modbus/pull/309#issuecomment-3638890631)

