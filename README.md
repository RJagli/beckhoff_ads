# Beckhoff ADS Multi Controller

This is a fork of [marcinwadon/beckhoff_ads](https://github.com/marcinwadon/beckhoff_ads) maintained by [RJagli](https://github.com/RJagli). It adds controller-specific entity configuration for installations with multiple TwinCAT 2 or TwinCAT 3 PLCs.

## Fork-specific changes

- Supports multiple PLC controllers by assigning every YAML entity to an AMS Net ID.
- Uses ADS port 801 as the default for new TwinCAT 2 controller entries.
- Simplifies migration from the built-in Home Assistant `ads` integration (see [Migrating from the built-in `ads` integration](#migrating-from-the-built-in-ads-integration)).
- This fork was adapted with AI-assisted development. The maintainer is responsible for reviewing, testing, and maintaining all changes.

A Home Assistant custom integration for connecting to Beckhoff TwinCAT PLCs using the ADS (Automation Device Specification) protocol. Monitor and control PLC variables in real-time with automatic reconnection and comprehensive error handling.

## Features

- **Real-time monitoring** with ADS notifications for instant updates
- **Multiple entity types**: sensors, binary sensors, switches, number inputs, and select dropdowns
- **Automatic reconnection** with exponential backoff when PLC connection is lost
- **YAML-based configuration** for easy entity management
- **Value scaling and formatting** for sensors (factor, offset, precision)
- **Comprehensive error handling** with timeout management
- **Live YAML reload** without restarting Home Assistant

## Prerequisites

- Home Assistant Core 2023.1 or newer
- Beckhoff PLC with TwinCAT runtime
- Network connectivity between Home Assistant and PLC
- ADS route configured on the PLC (if required by your setup)

## Installation

### Manual Installation

1. Copy this entire folder to your `custom_components` directory:
   ```
   config/custom_components/beckhoff_ads/
   ```

2. Restart Home Assistant

3. Go to **Settings** > **Devices & Services** > **Add Integration**

4. Search for "Beckhoff ADS" and configure your PLC connection

### HACS Installation

1. In HACS, open **Integrations** and select the three-dot menu.
2. Select **Custom repositories**.
3. Add `https://github.com/RJagli/beckhoff_ads` with category **Integration**.
4. Install **Beckhoff ADS Multi Controller** and restart Home Assistant.

## Configuration

### Initial Setup

Configure the PLC connection through the Home Assistant UI:

- **Host**: IP address of your Beckhoff PLC
- **Port**: ADS port (default: 801 for TwinCAT 2; normally 851 for TwinCAT 3)
- **AMS Net ID**: Your PLC's AMS Net ID (e.g., "5.151.200.65.1.1")

### Entity Configuration

Create a `beckhoff_ads.yaml` file in your Home Assistant configuration directory to define your PLC variables. For a single controller, `controller` is optional. When more than one controller is configured, every entity must set `controller` to the AMS Net ID of the controller that owns the variable:

```yaml
beckhoff_ads:
  entities:
    # Temperature sensor with scaling
    - name: "Reactor Temperature"
      type: sensor
      controller: "5.151.200.65.1.1"
      plc_address: "GVL.rReactorTemp"
      plc_type: "REAL"
      unit_of_measurement: "°C"
      device_class: "temperature"
      factor: 0.1  # Scale by factor of 0.1
      precision: 1  # One decimal place
      scan_interval: 2  # Update every 2 seconds

    # Process running status
    - name: "Process Running"
      type: binary_sensor
      controller: "5.151.200.65.1.1"
      plc_address: "MAIN.bProcessRunning"
      plc_type: "BOOL"
      device_class: "running"

    # Motor control
    - name: "Main Motor"
      type: switch
      controller: "5.151.200.65.1.1"
      plc_address: "IO.bMotorStart"
      plc_type: "BOOL"

    # Speed setpoint
    - name: "Motor Speed"
      type: number
      controller: "5.151.200.65.1.1"
      plc_address: "MAIN.iMotorSpeed"
      plc_type: "INT"
      min_value: 0
      max_value: 3000
      step: 10
      unit_of_measurement: "RPM"

    # Operating mode selection
    - name: "Operating Mode"
      type: select
      controller: "5.151.200.65.1.1"
      plc_address: "MAIN.eOperatingMode"
      plc_type: "INT"
      options:
        - "Manual"
        - "Automatic"
        - "Maintenance"
```

### Configuration Options

#### Required Fields
- `name`: Display name for the entity
- `type`: Entity type (`sensor`, `binary_sensor`, `switch`, `number`, `select`)
- `plc_address`: PLC variable address

#### Optional Fields
- `controller`: AMS Net ID of the controller that owns the entity. Required for every entity when multiple controllers are configured (or use a `controllers:` group, see below).
- `default_entity_id`: Entity ID used when the entity is created for the first time (e.g. `sensor.hall_temperature`). Entries written with `adsvar` default to the ID the built-in `ads` integration would have created from `name`.
- `plc_type`: PLC data type (default: "REAL")
- `scan_interval`: Update frequency in seconds (default: 5)
- `use_notifications`: Enable real-time updates (default: true)
- `unit_of_measurement`: Unit for display
- `device_class`: Home Assistant device class
- `icon`: Custom icon (e.g., "mdi:thermometer")

#### Sensor-Specific Options
- `factor`: Scaling factor (default: 1.0)
- `offset`: Offset value (default: 0.0)
- `precision`: Decimal places (default: none)
- `state_class`: Home Assistant state class (e.g. `measurement`)

#### Number-Specific Options
- `min_value`: Minimum value (default: 0)
- `max_value`: Maximum value (default: 100)
- `step`: Step size (default: 1)
- `mode`: UI mode - "slider" or "box" (default: "slider")

#### Select-Specific Options
- `options`: Array of string options for dropdown

## Supported PLC Data Types

| Type | Description | Example Use |
|------|-------------|-------------|
| BOOL | Boolean | Digital inputs/outputs |
| BYTE | 8-bit unsigned | Status codes |
| SINT | 8-bit signed | Small integers |
| USINT | 8-bit unsigned | Small positive values |
| INT | 16-bit signed | Standard integers |
| UINT | 16-bit unsigned | Counters |
| WORD | 16-bit | Raw data |
| DINT | 32-bit signed | Large integers |
| UDINT | 32-bit unsigned | Large counters |
| DWORD | 32-bit | Raw data |
| REAL | 32-bit float | Measurements |
| LREAL | 64-bit float | High precision |
| STRING | Text | Alarms, messages |
| TIME | Time duration | Timers |

## Services

The integration provides several services for management:

### `beckhoff_ads.reload_yaml`
Reloads entity configuration from YAML without restarting Home Assistant.

### `beckhoff_ads.write_data_by_name`
Writes a value to a PLC variable. Same fields as the built-in `ads.write_data_by_name` plus an optional `controller` (AMS Net ID), which is required only when multiple controllers are configured. `adstype` accepts `bool`, `byte`, `sint`, `usint`, `int`, `uint`, `word`, `dint`, `udint`, `dword`, `real`, `lreal`, `string`, `time`, `date`, `date_and_time` and `tod` (upper case PLC names such as `INT` work too).

```yaml
action: beckhoff_ads.write_data_by_name
data:
  controller: "5.151.200.65.1.1"  # optional with a single controller
  adsvar: .Lighting_Bedroom
  adstype: bool
  value: 1
```

## Migrating from the built-in `ads` integration

1. Back up Home Assistant.
2. Install this integration and add the controller in the UI (same AMS Net ID, IP address and port as `ads:` → `device`, `ip_address`, `port`). The existing ADS route on the PLC keeps working.
3. Create `beckhoff_ads.yaml` and paste your existing `binary_sensor`, `sensor`, `switch` and `select` entries with `platform: ads` unchanged under `beckhoff_ads:`:

   ```yaml
   beckhoff_ads:
     binary_sensor:
       - platform: ads          # optional, may be kept
         name: Hall MLight
         adsvar: .MLight_Hall
         device_class: running
     sensor:
       - platform: ads
         name: Hall MSetTemp
         adsvar: .MSetTemp_Hall
         adstype: int
         unit_of_measurement: °C
   ```

   Entries written with `adsvar` keep the legacy meaning: `adstype` is accepted, sensors default to `int`, and `factor` divides the raw value exactly like the built-in integration.

   With multiple controllers, group the entries per controller instead of adding `controller` to each entry:

   ```yaml
   beckhoff_ads:
     controllers:
       - controller: "192.168.1.10.1.1"
         binary_sensor:
           - platform: ads
             name: Hall MLight
             adsvar: .MLight_Hall
       - controller: "192.168.1.11.1.1"
         sensor:
           - platform: ads
             name: Ventilation Stage
             adsvar: .wR_Stage
             adstype: word
   ```
4. Replace `ads.write_data_by_name` with `beckhoff_ads.write_data_by_name` in templates, scripts and automations. All other fields stay unchanged; with multiple controllers add `controller: "<AMS Net ID>"` to the action data.
5. Remove `ads:` and all `platform: ads` entries from `configuration.yaml` and restart Home Assistant.

On that restart the integration takes over the entity registry entries of the legacy entities (matched by ADS variable name). Entity IDs, names, areas, customizations and history are kept, so templates, dashboards and automations continue to work. While `ads:` is still configured, entities that belong to the legacy integration are skipped to avoid duplicate `_2` entity IDs; the write action can already be tested in parallel. To roll back, restore the backup.

Moving a legacy configuration to a different Home Assistant instance also works: entries written with `adsvar` get the same entity IDs the built-in integration would have created, so copied templates keep working. Their history stays on the old instance.

Not supported: legacy `cover`, `light` and `valve` platforms.

### `beckhoff_ads.force_reconnect`
Forces a reconnection to the PLC when the integration becomes unresponsive. Optional `controller` (AMS Net ID) selects one controller; without it all controllers reconnect.

## Usage Examples

### Automation Example

```yaml
automation:
  - alias: "Start Process When Temperature OK"
    trigger:
      platform: numeric_state
      entity_id: sensor.reactor_temperature
      above: 80
      below: 120
    action:
      service: switch.turn_on
      entity_id: switch.main_motor
```

### Dashboard Card Example

```yaml
type: entities
title: "PLC Status"
entities:
  - sensor.reactor_temperature
  - binary_sensor.process_running
  - switch.main_motor
  - number.motor_speed
  - select.operating_mode
```

## Troubleshooting

### Connection Issues

1. **Verify network connectivity**: Ping the PLC IP address
2. **Check ADS port**: TwinCAT 2 PLC Runtime 1 normally uses 801; TwinCAT 3 normally uses 851
3. **AMS Net ID**: Must match exactly what's configured in TwinCAT
4. **Firewall**: Ensure the ADS Router port (48898) is open
5. **ADS Route**: May need to add route in TwinCAT

### Debug Logging

Add to `configuration.yaml`:

```yaml
logger:
  default: warning
  logs:
    custom_components.beckhoff_ads: debug
    pyads: debug
```

### Common Issues

**"PLC not connected" errors**:
- Check if PLC is running and accessible
- Verify ADS service is running on PLC
- Use `beckhoff_ads.force_reconnect` service

**"Timeout reading/writing" errors**:
- PLC may be overloaded
- Network latency issues
- Reduce scan frequency or number of entities

**Entity not updating**:
- Check PLC variable address spelling
- Verify PLC data type matches configuration
- Enable debug logging to see detailed error messages

### Multiple TwinCAT 2 Controllers

1. Add one **Beckhoff ADS** config entry for each controller, using its own IP address, AMS Net ID, and port 801.
2. Configure an ADS route from the Home Assistant host to each controller.
3. Set `controller` on every YAML entity to the owning controller's AMS Net ID. Variables with identical PLC addresses can therefore be used on different controllers without conflict.

### Performance Tips

- Use notifications (`use_notifications: true`) for best performance
- Increase `scan_interval` for less critical variables
- Group related variables with similar scan intervals
- Monitor PLC CPU usage if many entities are configured

## Technical Details

### Connection Management
- Automatic reconnection with exponential backoff (5s to 60s)
- Connection health monitoring with failure thresholds
- Thread-safe PLC operations using locks

### Notification System
- Real-time updates via ADS device notifications
- Automatic notification re-establishment after reconnection
- Fallback to polling if notifications fail

### Data Type Handling
- Automatic type conversion based on PLC data type
- Support for all common Beckhoff/TwinCAT data types
- Proper handling of strings, timestamps, and raw data

## Contributing

Report issues for this fork at: https://github.com/RJagli/beckhoff_ads/issues

Changes unrelated to multiple-controller support should be contributed to the upstream project: https://github.com/marcinwadon/beckhoff_ads

## License

This project is licensed under the MIT License.

## Acknowledgments

- Built on the excellent [pyads](https://github.com/stlehmann/pyads) library
- Inspired by the Home Assistant community's industrial automation needs
