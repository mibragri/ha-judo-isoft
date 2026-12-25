# JUDO Water Treatment — Home Assistant Integration

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![HACS Custom](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://hacs.xyz/)
[![Validate](https://github.com/mibragri/ha-judo-isoft/actions/workflows/validate.yml/badge.svg)](https://github.com/mibragri/ha-judo-isoft/actions/workflows/validate.yml)

Home Assistant custom component for **JUDO water softeners** (i-soft, i-soft K, i-soft Pro, Softwell, …) over the **JUDO Connectivity Module** (P/N 2202271).

> **Local-first.** The integration talks directly to the connectivity module's REST API on your LAN/Wi-Fi. A handful of values that the local API doesn't expose (live flow, regeneration counter, battery-backup status, maintenance interval) can optionally be retrieved from the JUDO cloud relay if you provide your `myjudo.eu` credentials — but the core integration works fully offline.

## Features

| Area | Entities |
|---|---|
| **Consumption** | Total water (m³), Soft water (m³), Daily water consumption (L) |
| **Plant** | Salt range (days), Days in service (with your own commissioning date) |
| **Buttons** | Start regeneration; on units with a shut-off valve (i-soft SAFE+, i-soft K SAFE+, i-soft Pro) also Activate leakage protection and Deactivate leakage protection |
| **Switch** | Vacation mode |
| **Diagnostic** | Connected, Target water hardness (°dH), Salt storage capacity (kg), Salt warning threshold (days), Service contact, Installation date, Operating time; device info (model, serial number, software version) |
| **Cloud (optional)** | Live flow (L/h), Input water hardness (°dH), Regenerations, Battery backup (%), Days until maintenance, Status |

*Operating time* and, without a commissioning date, *Installation date* are disabled by default because the device's own values are not reliable (see [Known firmware quirks](#known-firmware-quirks-v2023)); you can enable them under the entity's settings.

UI translations: **English** and **German**.

## Use cases

- See the daily and long-term water consumption in the energy dashboard (the *Total water* sensor is a water meter with plausibility filtering).
- Get a notification when the salt runs low, for example when *Salt range* drops below 7 days.
- Close the water supply (*Activate leakage protection*) from an automation, for example when a leak sensor reports water. This needs a unit with a shut-off valve: i-soft SAFE+, i-soft K SAFE+ or i-soft Pro. An i-soft or i-soft K without SAFE+ can only set an alarm, so it does not have this button.
- Switch the unit to vacation mode with your presence or holiday calendar.

### Example automation

```yaml
automation:
  - alias: "Water softener: salt is running low"
    triggers:
      - trigger: numeric_state
        entity_id: sensor.judo_i_soft_k_salt_range
        below: 7
    actions:
      - action: notify.notify
        data:
          message: "Refill the salt of the water softener ({{ trigger.to_state.state }} days left)."
```

Entity ids depend on your device's name; look them up under *Settings → Devices & services → JUDO*.

## How it works

- A single **`DataUpdateCoordinator`** fetches the values **every 5 minutes**; entities read from a shared in-memory snapshot. The optional cloud values are fetched in the same cycle.
- **Few requests per cycle**: every cycle reads the salt range and the two water counters. The settings (target hardness, salt warning threshold, service contact) change only when someone edits them on the unit; they are read at start and then once an hour. The device type is read before the settings each time. Software version and installation date are read until the module has answered them once. *Operating time* is read only while its sensor is enabled. An optional value (software version, salt warning threshold, operating time) whose register answers empty in three successful cycles in a row is taken as unsupported by your model and not read again until the integration is reloaded.
- **API throttling**: the connectivity module silently drops back-to-back requests. The integration serializes calls and enforces an **11 s minimum gap** between them, also across the setup dialogs, so a usual cycle takes about half a minute and the first one up to two minutes. When Home Assistant starts, the entities appear at once and fill in while the first cycle runs.
- **Start regeneration** asks myjudo.eu for the cloud values right after the press (if the cloud is configured), in the background, without reading the module again: no local value shows a started regeneration. *Status* shows *Regenerating* as soon as myjudo.eu reports it, at the latest in the next cycle.
- **HTTP only**: firmware V2023+ permanently redirects HTTPS to the HTTP root.
- **Plausibility filters** for fields that ship junk on some models (e.g. installation date on i-soft K).
- **Counters are checked before they are published.** Total water, soft water and regenerations feed Home Assistant's long-term statistics, where one bad read would add the whole meter reading. A reading is accepted when it lies between the last accepted value and what the counter can have gained since the last successful read (6 m³/h for water, at most one day's worth at once). 0 and the all-ones value of the register (e.g. 4294967295) are what a failed read returns and are never published. A larger jump is published when the next reading confirms it; a lower reading only when it has been stable for an hour over at least six consecutive readings, because a counter practically never goes back. *Daily water consumption* excludes confirmed jumps and drops. *Total water* and *Soft water* follow the accepted meter readings, so Home Assistant's long-term statistics count a confirmed jump as consumption and treat a confirmed drop as a meter reset. After a fresh installation the counters appear after the second cycle (about five minutes), because the first reading has nothing to be checked against.

## Requirements

- Home Assistant **2025.5** or newer
- JUDO Connectivity Module (P/N 2202271) on your home network, reachable over HTTP
- Initial Wi-Fi/LAN setup of the module already done via the JUDO app or web UI (see below)

## Installation

### Option A — HACS (recommended)

1. HACS → three-dot menu → **Custom repositories**
2. Repository: `https://github.com/mibragri/ha-judo-isoft`, category: **Integration**
3. Install *JUDO Water Treatment*
4. **Restart** Home Assistant
5. *Settings → Devices & services → Add integration → JUDO*

### Option B — manual

1. Copy `custom_components/judo/` to `<config>/custom_components/judo/`
2. Restart Home Assistant
3. Add the integration via the UI

## Configuration

| Field | Default | Description |
|---|---|---|
| **IP address / hostname** | – | The connectivity module's address on your LAN |
| **Username** | `admin` | API user on the module |
| **Password** | `Connectivity` | Default password — **change this on the module itself!** |
| **myjudo.eu account** | – | Optional, see [cloud relay](#optional-cloud-relay-myjudoeu) |
| **myjudo.eu password** | – | Required when an account is entered |
| **Commissioning date** | – | Optional, also available later under **Configure** (see below) |

**Options** (*Settings → Devices & services → JUDO → Configure*):

| Option | Description |
|---|---|
| **Commissioning date** | The date your unit was installed. The *Installation date* sensor then shows it (it is enabled again if the integration had disabled it for lack of a date; a sensor you disabled yourself stays disabled), and a *Days in service* sensor counts from it. Clear the field to remove it. |

**Changing the connection:** if the module's IP changes (DHCP rotation) or you change a password, use the integration's **Reconfigure** option — no need to delete and re-add. Password fields stay empty there; leave them blank to keep the stored passwords. If the address now answers with a different unit, Reconfigure refuses it; add that unit as a new device instead.

**Rejected credentials:** when the module answers with *401 Unauthorized*, Home Assistant asks you to sign in again (*Settings → Devices & services*, "Reconfigure required"). That dialog asks for and checks only the module's username and password, so it works while myjudo.eu is unreachable. When myjudo.eu rejects the cloud credentials, a repair issue appears under *Settings → System → Repairs*; the local values keep working, and myjudo.eu is not asked again until you enter working credentials via Reconfigure (or reload the integration), which also clears the issue.

### Optional: cloud relay (myjudo.eu)

The two cloud fields in the form are optional. Leave them blank to run the integration fully offline. If you fill them in, the coordinator additionally polls `myjudo.eu` once per refresh cycle to surface six values that the local API does not expose:

- **Live flow** (current water draw, L/h)
- **Input water hardness** (°dH, raw value before softening)
- **Regenerations** — total counter
- **Battery backup** — level of the optional emergency battery module
- **Days until maintenance**
- **Status** — one of *Normal*, *Regenerating*, *Valve locked*, *Leakage protection* (state values `normal`, `regenerating`, `valve_locked`, `leakage_protection`)

Credentials are stored in Home Assistant's config entry (in plain text in `.storage/core.config_entries`, like every integration's credentials; protect your configuration directory and backups accordingly). The cloud API is called over HTTPS, and only the MD5 hash of the password is sent (the cloud API itself accepts only the hash). Sessions auto-renew on token expiry. When you reconfigure the integration, password fields stay empty: leave them blank to keep the stored password.

## Removal

1. *Settings → Devices & services → JUDO →* three-dot menu → **Delete**. This removes the device, its entities and the integration's stored counters.
2. If you installed via HACS and no longer need the integration: HACS → *JUDO Water Treatment* → three-dot menu → **Remove**, then restart Home Assistant.

Long-term statistics of the removed entities stay in the recorder database until you delete them under *Developer tools → Statistics*.

## Troubleshooting

- **All entities unavailable, *Connected* is off:** the module does not answer. Check that its IP address has not changed (DHCP) and use **Reconfigure** if it has. Opening the module's web interface at the same time can trip its rate limit; close it and wait one cycle.
- **Module unreachable when Home Assistant starts:** the integration loads anyway; *Connected* shows off and the other entities are unavailable until the module answers. Buttons and the vacation switch stay usable and report an error if the module does not answer.
- **Cloud sensors unavailable:** myjudo.eu did not answer in the last cycle, or rejected the credentials (see *Repairs*). Local sensors are not affected.
- **Status unknown:** the cloud answered without a readable operating mode or water-lock value, or with a mode the integration does not know, so nothing is known about the valve. A running regeneration or a water lock reported by the cloud is still shown.
- **Diagnostics:** *Settings → Devices & services → JUDO →* three-dot menu → **Download diagnostics**. Addresses, credentials, the device number and the service contact are removed from the file; please attach it to bug reports.
- **Debug logging:** add `custom_components.judo: debug` under `logger: logs:` in `configuration.yaml`.

## Upgrading from 0.2.x

0.3.0 needs Home Assistant **2025.5.0** or newer. Existing installations are migrated automatically when Home Assistant starts; entities, entity ids and history are kept. Visible changes:

- **Device:** earlier versions registered every unit under the same device identifier. Each unit now has its own device, identified by its device number, with model, serial number and software version. The device keeps its area; its name becomes "JUDO" plus the model (just "JUDO" until the module has told its model, if Home Assistant starts while the module is unreachable).
- **Commissioning date:** moved from the connection settings to the integration's options (**Configure**).
- **Status:** the states are `normal`, `regenerating`, `valve_locked` and `leakage_protection` (earlier: texts with spaces, such as `valve locked`). Automations comparing the old texts need the new values.
- **Status attributes:** `index_792_hex`, `holiday_mode_raw`, `water_lock_raw`, `water_lock_active` and `regeneration_active` are no longer attributes of the status sensor; they are in the diagnostics download.
- **Operating time:** a number of days (a duration) instead of the text "Xd Yh Zmin".
- **Entity categories:** Connected, Target water hardness, Operating time and Installation date are diagnostic entities now, so they appear under *Diagnostic* on the device page.
- **Soft water and Regenerations** may appear one cycle (about five minutes) late after the first start of 0.3.0: 0.2.x stored no earlier value for them to be checked against. *Total water* continues at once.

**Downgrading to 0.2.x is not supported.** 0.2.x does load the migrated entry, but it does not see the commissioning date (now an option), and it registers its device under the old shared identifier again, a new device without the area you assigned.

## Quality

The integration follows Home Assistant's [integration quality scale](https://developers.home-assistant.io/docs/core/integration-quality-scale/) up to Gold; the status of every rule, with the reason where a rule does not apply, is in [`custom_components/judo/quality_scale.yaml`](custom_components/judo/quality_scale.yaml). The tests cover every line and branch and run against the oldest supported Home Assistant release and a current one; the code is checked with ruff (Home Assistant core's rules), `ruff format` and `mypy --strict`.

## Connectivity module first-time setup

If the module is brand new and not yet on your network:

1. Power up the module (LAN cable optional)
2. From a phone or laptop, join the open Wi-Fi **`Judo Connectivity`** (the module's hotspot)
3. Browse to `http://192.168.4.1`
4. Log in: `admin` / `Connectivity`
5. *Settings → enable Wi-Fi* → enter your home SSID + password → save
6. Optionally enable the portal at `myjudo.eu:8585` (for the JU-Control mobile app)
7. Replace the default `Connectivity` password
8. Reboot the module — it will join your LAN and pick up a DHCP address

## Known firmware quirks (V2023+)

- **HTTPS redirects to HTTP root.** The integration uses HTTP directly.
- **Rate limit**: requests less than ~10 s apart return empty bodies. The integration enforces an 11 s gap.
- **Installation date** (`/api/rest/0E00`) returns junk on some models (e.g. i-soft K). Values outside `[2000, now+1d]` are discarded → sensor stays `unknown`.
- **Salt level** (`/api/rest/5600`) is 4 bytes total: bytes 0–1 are weight in grams (big-endian), bytes 2–3 are remaining range in days (little-endian).
- **Operating time** (`/api/rest/2500`) and **installation date** (`/api/rest/0E00`) do **not** reflect when you installed the unit. `operating_time` in days is exactly the calendar-day delta between today and `installation_date`, so only one of the two is a real value and the other is derived, and `installation_date` can be off by years. Why a unit reports that particular date is unknown. It is not a firmware build date: the value stayed the same across a firmware update of both the control unit and the connectivity module. If you want the time since installation, enter your commissioning date in the integration's options (*Configure*). The *Installation date* sensor then shows that date, and a *Days in service* sensor counts from it.
- **Day statistics** (`/api/rest/FB00…`) are not reliable while the day is still running: the sum of its 3-hour slots can drop back during the day. The *Daily water consumption* sensor is therefore counted from the total counter: litres since midnight in Home Assistant's time zone. The count is stored, so a restart does not reset it, and water used while the module was unreachable is added once it answers again. It uses the accepted total counter, so failed reads, implausible jumps and drops never reach it.
- **Write actions** (regeneration, leakage protection, vacation mode) have no read-back on the local API. A write the module refuses is reported as an error; the vacation switch shows the last requested state (marked as assumed) and keeps it across restarts.
- **Water counters are litres, not millilitres.** `/api/rest/2800` (total) and `/api/rest/2900` (soft) return a 4-byte little-endian counter in litres; divide by 1000 for m³. Versions 0.2.2–0.2.4 divided by 1,000,000 and reported everything 1000× too low — fixed in 0.2.5. Verified two ways: over complete days the counter rises by about as many units as the day statistics (`FB00`) report in litres, and the raw value divided by 1000 matches the m³ figure shown in the JU-Control app.
- **Absolute counter values carry an offset on some units**, and this is a device trait, not a bug. Such a unit reports far more total water than it can have treated since it was installed, and the vendor app shows the identical figure. The same applies to the regeneration and maintenance counters. The offset is a constant pedestal: it cancels out in `total_water − soft_water`, which leaves only the bypass (hard) water, and that difference is plausible for the time in service. **Consumption rates are unaffected.** If you want a counter starting from your own commissioning date, put a [`utility_meter`](https://www.home-assistant.io/integrations/utility_meter/) helper on top of the sensor.

## Supported models

The integration is for JUDO water softeners with the Connectivity Module:

- JUDO i-soft / i-soft K / i-soft TGA
- JUDO i-soft Pro / i-soft Pro SAFE+ / i-soft K SAFE+
- JUDO Softwell P / S / K / KS / C

Currently tested with **i-soft K** (firmware V2023+).

**Not supported: other JUDO units**, such as the ZEWA i-SAFE and PROM-i-SAFE leakage protection, the i-fill or the i-dos eco. The same command means something else there: reading the target hardness of a softener (`5100`) closes the valve of a ZEWA i-SAFE. The integration therefore asks for the device type first and reads nothing else from a unit that is not a known softener. Versions up to 0.3.2 did not check this; do not use them with such a unit.

If your softener is refused, please open an issue with the type code from the log. Known softeners are listed in `const.py: SOFTENER_TYPES`.

## Related projects

- [OStrama/judo_rest_api](https://github.com/OStrama/judo_rest_api) — Another HA integration with the most thorough register reverse-engineering. We cross-referenced our register layout and device-type table against this project. Key differences in our integration: daily consumption counted from the total counter, vacation-mode switch, more permissive plausibility checks for installation date.
- [iobroker.judoisoft (arteck)](https://github.com/arteck/iobroker.judoisoft) — ioBroker adapter with detailed data converter and register documentation.
- [iobroker forum script (Bert)](https://forum.iobroker.net/topic/78777/) — Community script with formulas confirmed by JUDO support.
- [danielegger1/Judo-i-soft-save-plus-appdaemon](https://github.com/danielegger1/Judo-i-soft-save-plus-appdaemon) — appdaemon script using the `myjudo.eu` cloud relay; we ported its index map for the optional cloud sensors.

## Contributing

Issues and pull requests welcome. Useful sources for further register exploration:

- [JUDO Connectivity Module manual](https://judo.eu/app/downloads/files/de/8000000/manuals/1702929_202301.pdf)
- The repos above
- KNX-User-Forum thread on [JUDO i-soft](https://knx-user-forum.de/forum/projektforen/edomi/1453632-lbs19002090-judo-i-soft-wasserenth%C3%A4rtungsanlage)

## Trademarks

This is an independent community project. It is not affiliated with, endorsed by or supported by JUDO Wasseraufbereitung GmbH. "JUDO" and the product names mentioned here are trademarks of their respective owners and are used only to say which devices the integration works with. The integration icon is original artwork made for this project (drawn by `tools/brand_icon.py`), not the manufacturer's logo.

## License

[MIT](LICENSE)
