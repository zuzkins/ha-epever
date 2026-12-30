# Epever Integration for Home Assistant

Monitor Epever Tracer solar charge controllers and supported HP hybrid inverters
in Home Assistant. The integration reads solar generation, battery and load
measurements, and energy totals locally through an Epever WiFi adapter using
Modbus RTU over TCP.

## Compatibility

| Device | Tested hardware | Support |
| --- | --- | --- |
| Tracer solar charge controller | Tracer AN series | Monitoring and load-output controls |
| HP hybrid inverter | `HP5542-AH1050P2-A` | Experimental, read-only monitoring |

Both setups use the `EPEVER-WiFi-2.4G-RJ45-D` adapter. Compatibility with other
models and firmware may vary. [HP inverter testing](https://github.com/zuzkins/ha-epever/issues/9)

### Requirements

- Home Assistant 2025.12.0 or later
- An Epever device configured with Modbus unit ID `1`
- A compatible WiFi adapter configured as a **TCP Server**
- A 2.4 GHz WiFi network for the adapter
- Network connectivity from Home Assistant to the adapter
- A stable IP address for the adapter, preferably assigned with a DHCP reservation

## Set Up the Epever WiFi Adapter

### 1. Connect the adapter to WiFi

1. Connect the WiFi adapter to the device's RS485 communication port.
2. Use the Epever or Solar Guardian app to connect the adapter to your 2.4 GHz WiFi network.
3. Find the adapter's IP address in the app or your router's list of connected devices.
4. Reserve that address in your router so it does not change later.

### 2. Enable TCP Server mode

1. Open `http://<device-ip>/` in a browser, replacing `<device-ip>` with the adapter's IP address.
2. Select **English** if needed.
3. Open **Other Setting**.
4. Under **Network Parameters setting**, set **Protocol** to `TCP-Server`.
5. Set **Port ID** to `9999`.
6. Set **TCP Time Out Setting** to `0`.
7. Click **Save** in the Network Parameters section.
8. Restart the adapter if the new setting does not take effect immediately.

Do not change the serial port parameters.

<img src="docs/epever_wifi_setup.png" alt="Epever WiFi adapter configured as a TCP server on port 9999" width="900">

> [!NOTE]
> Changing the adapter from `TCP-Client` to `TCP-Server` may stop Solar
> Guardian cloud reporting.

<!-- ha-marketplace:exclude-start -->
## Install the Integration

[![Open Epever in the Marketplace or HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=zuzkins&repository=ha-epever&category=integration)

The button opens Epever in Marketplace on Home Assistant 2026.11 and later, or
in HACS on older versions with HACS installed. Follow the prompts to add the
repository if needed, then install it.

### Marketplace (Home Assistant 2026.11 and later)

1. Open **Settings > Marketplace** as an administrator and search for **Epever**.
2. If it does not appear, select **Add from link**, enter `https://github.com/zuzkins/ha-epever`, and select **Add**. Connect GitHub if prompted.
3. Open **Epever**, select **Install**, and follow the setup or restart prompt.

Existing HACS installations migrate automatically to Marketplace. [Marketplace documentation](https://www.home-assistant.io/integrations/marketplace/#coming-from-hacs)

### HACS (Home Assistant 2026.10 and earlier)

1. Open **HACS** in Home Assistant and search for **Epever**.
2. If it does not appear, open **Custom repositories** in the three-dot menu and add `https://github.com/zuzkins/ha-epever` under **Integration**.
3. Open **Epever**, select **Download**, and restart Home Assistant.

<details>
<summary>Manual installation</summary>

1. Download the latest archive from the [releases page](https://github.com/zuzkins/ha-epever/releases).
2. Copy `custom_components/zepever` into the `custom_components` directory in your Home Assistant configuration directory.
3. Restart Home Assistant.

</details>
<!-- ha-marketplace:exclude-end -->

## Add the Device to Home Assistant

If the setup form did not open after installation, go to **Settings > Devices &
services**, select **Add Integration**, and search for **Epever**. You can also
[open the Epever setup form in Home Assistant](https://my.home-assistant.io/redirect/config_flow_start/?domain=zepever).

| Field | Example | Description |
| --- | --- | --- |
| Device type | `Solar charge controller (Tracer)` | For an HP inverter, choose `HP series hybrid inverter (experimental, read-only)`. Each option uses a different register map. |
| Device name | `Caravan MPPT` | The name shown in Home Assistant |
| Device address | `192.168.1.100` | The reserved IP address of the WiFi adapter |
| Device port | `9999` | The adapter's TCP Server port. The default is `9999`. |

Select **Submit** to confirm Home Assistant can read data from the selected
device type before it creates the entry.

## What You Get

The integration polls both device types every five seconds. Use the energy
counters under **Settings > Dashboards > Energy**.

- **Tracer** reports PV, battery, and load measurements, charging and battery
  status, physical load-output status, and temperatures. It reports generated
  and consumed energy for today, this month, this year, and the lifetime total.
  Consumption covers only loads on the controller's load output.
- **HP** reports both PV inputs, total PV power, battery state and flow, grid
  and load measurements, operating status, and active faults. Daily and lifetime
  energy counters are reported in whole kWh. For solar production in the Energy
  dashboard, use **Total Generation** or the individual **PV1 Energy Total**
  and **PV2 Energy Total** counters to count the same generation only once.

<img src="docs/home_assistant_sensor_data.png" alt="Example Tracer sensor entities in Home Assistant" width="520">

### Tracer load output control

The **Load control mode** configuration select exposes the controller's four
documented modes **Manual control**, **Light on/off**, **Light on + timer**, and
**Time control**. Light and timer modes use the thresholds and schedules already
stored in the controller. Changing the mode can immediately switch connected
loads on or off.

The **Manual load** switch is available only in Manual control mode. Its state
comes from the controller's physical load-output status. A low-voltage disconnect
can block an on command if the battery is disconnected or below the controller's
reconnect voltage.

### Temperature readings

Some Tracer controllers report placeholder values for missing temperature
probes, such as a battery temperature fixed at `25.00 °C` or a remote battery
temperature fixed at `0.00 °C`.

### Experimental MPPT reacquire control

The Tracer-only **Force MPPT reacquire** button and
`zepever.force_mppt_reacquire` action attempt to trigger a new MPPT sweep by
lowering the controller's stored temperature limit, temporarily halting solar
charging. The original limit is saved to disk first. If Home Assistant stops
before restoring it, charging stays halted until the integration loads again
and puts the saved limit back. If the limit is still lowered and no saved value
exists, the integration writes nothing, and you must set the controller's inner
temperature upper limit yourself. Use this control manually and sparingly
because it writes to the controller's flash memory.

The button holds charging off for five seconds after protection trips. The
action accepts `off_seconds` from 2 to 15 (default 5). Specify `device_id`
when more than one Tracer is loaded. Allow at least a minute between runs.

## Remove the integration

In **Settings > Devices & services > Epever**, open the menu for the device
entry and select **Delete**. To remove the integration files, uninstall Epever
from Marketplace or HACS and follow the restart prompt. Removing the integration
leaves the adapter's TCP Server setting unchanged.

## Troubleshooting

### The integration cannot connect

- Confirm that the adapter's web interface opens at `http://<device-ip>/`.
- Confirm **Protocol** is `TCP-Server` and the configured port matches in both the adapter and Home Assistant.
- Check that **Device type** matches your hardware and the device uses Modbus unit ID `1`.
- Confirm that Home Assistant can reach the adapter's IP address across any VLANs or firewall rules.
- Check that the adapter's IP address has not changed.

### The device becomes intermittently unavailable

The Epever WiFi adapter accepts only one TCP client at a time. Close other apps,
scripts, or Modbus integrations that may be connected to the adapter.

### The integration does not appear in Home Assistant

Confirm that the integration is installed at
`config/custom_components/zepever` and restart Home Assistant. Refresh the
browser after the restart before searching for **Epever** again.

### Enable debug logging

Add the following to `configuration.yaml`, restart Home Assistant, and inspect
the logs while reproducing the problem:

```yaml
logger:
  logs:
    custom_components.zepever: debug
    pymodbus: debug
```

Remove the debug configuration after troubleshooting because Modbus logging is
verbose.

## Support

Report problems and unverified hardware results in the
[issue tracker](https://github.com/zuzkins/ha-epever/issues). Include the
device model, WiFi adapter model, Home Assistant version, and relevant debug
logs or diagnostics from the Epever integration entry.

## License

This project is licensed under the [MIT License](LICENSE).
