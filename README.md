# JUDO Water Treatment — Home Assistant Integration

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![HACS Custom](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://hacs.xyz/)
[![Validate](https://github.com/mibragri/ha-judo-isoft/actions/workflows/validate.yml/badge.svg)](https://github.com/mibragri/ha-judo-isoft/actions/workflows/validate.yml)

Home Assistant custom component for **JUDO water softeners** (i-soft, i-soft K, i-soft SAFE+, i-soft Pro, Softwell, …; see [Supported models](#supported-models)) over the **JUDO Connectivity Module** (P/N 2202271).

> **Local-first.** The integration talks directly to the connectivity module's REST API on your LAN/Wi-Fi. A handful of values that the local API doesn't tell, or not on every unit (live flow, raw water hardness, regeneration counter, emergency battery, maintenance interval, state of the valve), can optionally be retrieved from the JUDO cloud relay if you provide your `myjudo.eu` credentials — but the core integration works fully offline.

## Features

| Area | Entities |
|---|---|
| **Consumption** | Total water (m³), Soft water (m³), Daily water consumption (L) |
| **Salt** | Salt remaining (kg), Salt range (days) |
| **Plant** | Days in service (with your own commissioning date) |
| **Buttons** | Start regeneration; on units with a shut-off valve (the SAFE models and the i-soft Pro) also Close water supply and Open water supply; on the SAFE models also Start vacation mode |
| **Diagnostic** | Connected, Target water hardness (°dH), Salt warning threshold (days), Service contact, Installation date, Operating time; device info (model, serial number, software version) |
| **Cloud (optional)** | Live flow (L/h), Input water hardness (°dH), Regenerations, Battery backup (%), Days until maintenance, Status |

A unit only gets the entities it has values or commands for; what that is for your model stands under [Supported models](#supported-models). *Service contact*, *Operating time* and, without a commissioning date, *Installation date* are disabled by default: the first is rarely entered, the device's own dates are not reliable (see [Known firmware quirks](#known-firmware-quirks)). You can enable them under the entity's settings.

UI translations: **English** and **German**.

## Use cases

- See the daily and long-term water consumption in the energy dashboard (*Total water* is a water meter with plausibility filtering; on a Softwell, whose total counter stays at 0, use *Soft water*).
- Get a notification when the salt runs low, for example when *Salt range* drops below 7 days.
- Close the water supply from an automation, for example when a leak sensor reports water (see [Closing the valve](#closing-the-valve)).
- Start the unit's vacation mode when you leave, for example from your holiday calendar (see [Vacation mode](#vacation-mode) for how to end it).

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

### Closing the valve

*Close water supply* shuts off the water, *Open water supply* turns it on again. This needs a unit with a shut-off valve: a SAFE model (i-soft SAFE, SAFE+, K SAFE+, C SAFE) or an i-soft Pro or Pro XL. An i-soft, i-soft K or i-soft C without SAFE can only set an alarm, so it does not have these buttons.

- **It takes a few seconds.** The module accepts one request about every 11 seconds. The command goes before all waiting reads, but the gap after the last request remains: usually up to 11 seconds, about half a minute if the module is just answering slowly. After a start, a reload or a failure the integration first asks whether it is still the right unit, because the command means something else on other units: then it takes about 20 to 30 seconds, and up to 75 if the module answers slowly. If it does not answer at all after a start, the error comes after about two minutes.
- **It is repeated.** If the module does not answer, is busy or refuses the command, it is sent up to three times. If that does not help, the button reports an error. An automation stops at that point, so send your notification *before* the press, or set `continue_on_error: true`.
- **The integration cannot confirm it from the module.** With the cloud configured, *Status* of a SAFE model shows *Water shut off* as soon as the unit has reported it to myjudo.eu; the integration asks right after the press and again a minute later. An i-soft Pro has no *Status* here. Test your automation once at the unit.

### Vacation mode

*Start vacation mode* starts the vacation mode of a SAFE model with the settings on the unit. That is one of three variants: U1 and U2 allow less water than usual before the unit shuts it off, U3 closes the shut-off valve at once.

JUDO documents no command that ends the vacation mode and leaves everything else as it is. End it at the unit, in the JUDO app, or with *Open water supply*: JUDO's app sends the same command for both.

*Open water supply* opens the shut-off valve **even if the unit closed it because of a leak while you were away**. Check for a leak first, and do not press it from an automation that runs when you come home.

## How it works

- **Every 5 minutes** the integration reads the salt and the two water counters. What changes only when someone edits it on the unit (target hardness and its unit, salt warning threshold, service contact) and the software version are read once an hour. *Operating time* and *Service contact* are read only while their sensors are enabled.
- **API throttling**: the connectivity module silently drops back-to-back requests. The integration sends one at a time, **11 s apart**, also across the setup dialogs, so a usual cycle takes about half a minute and the first one up to two minutes. When Home Assistant starts, the entities appear at once and fill in when the first cycle is done.
- **One failed read does not matter**: a value stays for an hour after it should have been read again (so up to two hours for what is read hourly) and is asked again in the next cycle. Only when the module answers nothing at all do its sensors become unavailable; those from the cloud and from your own commissioning date stay. What a unit has never answered is left out and tried again later.
- **Is it still the same unit?** Device type and number are read at start, every hour, after a cycle that failed as a whole and before a counter that jumped is believed. As soon as another unit is found at the address, its values are not shown, no command is sent to it, and a repair issue tells you.
- **The cloud is independent**: if it is configured, it is asked every 5 minutes and after every button, whether the module answers or not.
- **Counters are checked before they are published.** Total water, soft water and regenerations feed Home Assistant's long-term statistics, where one bad read would add the whole meter reading. A reading is accepted when it lies between the last accepted value and what the counter can have gained since the last successful read (6 m³/h for water, at most one day's worth at once). 0 and the all-ones value of the register (e.g. 4294967295) are what a failed read returns and are never published; only the regenerations of a new unit start at 0. A larger jump is published when the next reading confirms it; a lower reading only when it has been stable for an hour over at least six consecutive readings, because a counter practically never goes back. *Daily water consumption* excludes confirmed jumps and drops. *Total water* and *Soft water* follow the accepted meter readings, so Home Assistant's long-term statistics count a confirmed jump as consumption and treat a confirmed drop as a meter reset. After a fresh installation the counters appear after the second cycle (about seven minutes), because the first reading has nothing to be checked against.

## Requirements

- Home Assistant **2025.5** or newer
- JUDO Connectivity Module (P/N 2202271) on your home network, set up via the JUDO app or its web interface ([see below](#connectivity-module-first-time-setup))
- The **REST interface switched on** in the settings of the unit

## Installation

### Option A — Marketplace (Home Assistant 2026.11 or newer)

The Marketplace is the built-in successor of HACS and takes over an existing HACS installation.

1. *Settings → Marketplace*. Connect your GitHub account there if you have not done so: the Marketplace needs it for repositories that are not in its own list, also to find their updates
2. **Add from link** (top right): `https://github.com/mibragri/ha-judo-isoft`
3. Install *JUDO Water Treatment* and **restart** Home Assistant
4. *Settings → Devices & services → Add integration → JUDO*, or use the discovered card there (see below)

### Option B — HACS (Home Assistant 2025.5 to 2026.10)

1. HACS → three-dot menu → **Custom repositories**
2. Repository: `https://github.com/mibragri/ha-judo-isoft`, category: **Integration**
3. Install *JUDO Water Treatment*
4. **Restart** Home Assistant
5. *Settings → Devices & services → Add integration → JUDO*

### Option C — manual

1. Copy `custom_components/judo/` to `<config>/custom_components/judo/`
2. Restart Home Assistant
3. Add the integration via the UI

## Configuration

Home Assistant finds the module by its network name (`connectivity-XXXXX`) when it gets an address and offers it under *Settings → Devices & services*. You can also add it by hand.

| Field | Default | Description |
|---|---|---|
| **IP address / hostname** | – | The connectivity module's address on your LAN. Enter `https://` in front of it only if the module answers on HTTPS alone; its self-signed certificate is then accepted. |
| **Username** | `admin` | API user on the module |
| **Password** | `Connectivity` | Default password — **change this on the module itself!** |
| **myjudo.eu account** | – | Optional, see [cloud relay](#optional-cloud-relay-myjudoeu) |
| **myjudo.eu password** | – | Required when an account is entered |
| **Commissioning date** | – | Optional, also available later under **Configure** (see below) |

**Options** (*Settings → Devices & services → JUDO → Configure*):

| Option | Description |
|---|---|
| **Commissioning date** | The date your unit was installed. The *Installation date* sensor then shows it (it is enabled again if the integration had disabled it for lack of a date; a sensor you disabled yourself stays disabled), and a *Days in service* sensor counts from it. Clear the field to remove both. |

**Changing the connection:** if the module gets another address (DHCP), the integration notices it and follows, provided that Home Assistant sees the module asking for it. Otherwise, or when you change a password, use the integration's **Reconfigure** option — no need to delete and re-add. A module that is connected by cable and by Wi-Fi at once may be offered a second time; choose *Ignore* on that card. Only the part you change is checked, so a new address can be saved while myjudo.eu is down. Password fields stay empty there; leave them blank to keep the stored passwords. If a different unit answers at the address, Reconfigure refuses it; add that unit as a new device instead.

**Rejected credentials:** when the module keeps answering with *401 Unauthorized*, Home Assistant asks you to sign in again (*Settings → Devices & services*). The integration goes on trying with the stored password and withdraws the request when it works again. When myjudo.eu rejects the cloud account, it is tried again after an hour and then once a day, because JUDO has rejected valid accounts during its own maintenance; from the second time on a repair issue appears under *Settings → System → Repairs*. The local values keep working.

### Optional: cloud relay (myjudo.eu)

The two cloud fields in the form are optional. Leave them blank to run the integration fully offline. If you fill them in, the integration additionally asks `myjudo.eu` for values that the local API does not tell, or not on every unit:

- **Live flow** (current water draw, L/h)
- **Input water hardness** (°dH, raw value before softening)
- **Regenerations** — total counter
- **Battery backup** — level of the emergency battery; unknown when none is fitted
- **Days until maintenance**
- **Status** — `normal`, `regenerating`, `vacation` (vacation mode), `valve_locked` (water shut off) or, on units without a valve, `leakage_alarm`

The unit with the same device number is used; if the cloud does not tell one, the only unit of the same model. Otherwise nothing is shown rather than the values of another unit. Values the cloud only repeats because the unit has no connection to it are not shown.

Credentials are stored in Home Assistant's config entry (in plain text in `.storage/core.config_entries`, like every integration's credentials; protect your configuration directory and backups accordingly). The cloud API is called over HTTPS, and only the MD5 hash of the password is sent (the cloud API itself accepts only the hash). Sessions auto-renew on token expiry. When you reconfigure the integration, password fields stay empty: leave them blank to keep the stored password.

## Removal

1. *Settings → Devices & services → JUDO →* three-dot menu → **Delete**. This removes the device, its entities and the integration's stored counters.
2. If you no longer need the integration, remove the download where you installed it: in the Marketplace, or under HACS → *JUDO Water Treatment* → three-dot menu → **Remove**. Then restart Home Assistant.

Long-term statistics of the removed entities stay in the recorder database until you delete them under *Developer tools → Statistics*.

## Troubleshooting

- **Setup fails:** the dialog shows what the module answered. Check that the REST interface is switched on at the unit, and that the address opens the module's web interface in a browser.
- **All entities unavailable, *Connected* is off:** the module does not answer. Check that its IP address has not changed (DHCP) and use **Reconfigure** if it has. Opening the module's web interface at the same time can trip its rate limit; close it and wait one cycle.
- **Module unreachable when Home Assistant starts:** the integration loads anyway; *Connected* shows off and the values of the module are unavailable until it answers. Buttons stay usable and report an error if the module does not answer.
- **Cloud sensors unavailable:** myjudo.eu did not answer, rejected the account (see *Repairs*), or has no current values because the unit has no connection to it. Local sensors are not affected.
- **Status unknown:** the cloud answered without the register that tells the state of the valve. A running regeneration is still shown.
- **A repair issue says that a removed entity is still used:** one of your automations or scripts refers to an entity that an update removed (see *Upgrading*), or that went with the cloud account or the commissioning date. Correct it there and confirm the message. Dashboards, templates and groups are not checked.
- **Diagnostics:** *Settings → Devices & services → JUDO →* three-dot menu → **Download diagnostics**. Addresses, credentials, the device number and the service contact are removed from the file, also from error texts; please attach it to bug reports.
- **Debug logging:** add `custom_components.judo: debug` under `logger: logs:` in `configuration.yaml`.

## Upgrading from 0.3.x

Entities keep their ids and history. What changed in 0.4.0:

- **Buttons renamed**: *Activate leakage protection* is now *Close water supply*, *Deactivate leakage protection* is *Open water supply*. That is what they always did. Their entity ids stay.
- **The vacation mode switch is gone.** It could be turned on but never off, because the command it sent does not exist. Use the button *Start vacation mode*, see [Vacation mode](#vacation-mode). Its entity id is a new one.
- ***Salt storage capacity* is now *Salt remaining***: the value always was the salt that is left. The entity id stays.
- **Status** has other states: `vacation` and `leakage_alarm` are new, `leakage_protection` is gone. That one only told which vacation variant was *set*, not that anything was closed. Automations that compare it need the new values.
- **Softwell, QuickSoft, OptiLine, Aqua Tenera**: sensors and buttons for which these units have no command are removed (salt, target hardness, salt warning threshold, service contact, battery, regeneration). *Daily water consumption* is counted from the soft water there.
- **i-soft Pro**: version, serial number, dates, salt and battery are read the way these units store them; the vacation button and the cloud values JUDO's own app does not show are removed.

If an automation or script still uses a removed entity, a repair issue names both.

**Going back to 0.3.x** works, but the new vacation button stays behind as unavailable, and on a Softwell *Daily water consumption* shows a wrong value for that day.

## Upgrading from 0.2.x

**From 0.2.2, 0.2.3 or 0.2.4:** these versions showed the water counters a thousand times too low. With the update the meter reading becomes the right one, and Home Assistant adds the difference to the long-term statistics once. Correct that day under *Developer tools → Statistics*.

0.3.0 needs Home Assistant **2025.5.0** or newer. Existing installations are migrated automatically when Home Assistant starts; entities, entity ids and history are kept. Visible changes:

- **Device:** earlier versions registered every unit under the same device identifier. Each unit now has its own device, identified by its device number, with model, serial number and software version. The device keeps its area; its name becomes "JUDO" plus the model (just "JUDO" until the module has told its model, if Home Assistant starts while the module is unreachable).
- **Commissioning date:** moved from the connection settings to the integration's options (**Configure**).
- **Status:** the states are keys such as `valve_locked` (earlier: texts with spaces, such as `valve locked`). Automations comparing the old texts need the new values.
- **Status attributes:** `index_792_hex`, `holiday_mode_raw`, `water_lock_raw`, `water_lock_active` and `regeneration_active` are no longer attributes of the status sensor; they are in the diagnostics download.
- **Operating time:** a number of days (a duration) instead of the text "Xd Yh Zmin".
- **Entity categories:** Connected, Target water hardness, Operating time and Installation date are diagnostic entities now, so they appear under *Diagnostic* on the device page.
- **Soft water and Regenerations** may appear one cycle (about five minutes) late after the first start: 0.2.x stored no earlier value for them to be checked against. *Total water* continues at once.

**Downgrading to 0.2.x is not supported.** 0.2.x does load the migrated entry, but it does not see the commissioning date (now an option), and it registers its device under the old shared identifier again, a new device without the area you assigned.

## Quality

The integration follows Home Assistant's [integration quality scale](https://developers.home-assistant.io/docs/core/integration-quality-scale/) up to Gold; the status of every rule, with the reason where a rule does not apply, is in [`custom_components/judo/quality_scale.yaml`](custom_components/judo/quality_scale.yaml). The tests cover every line and branch and run against the oldest supported Home Assistant release and the newest one at the time of the release; the code is checked with ruff (Home Assistant core's rules), `ruff format` and `mypy --strict`.

## Connectivity module first-time setup

If the module is brand new and not yet on your network:

1. Power up the module (LAN cable optional). For about 10 minutes it offers an open Wi-Fi of its own, **`Connectivity-XXXXX`** (the last five digits of its serial number)
2. Join that Wi-Fi from a phone or laptop
3. Browse to `http://192.168.4.1`
4. Log in: `admin` / `Connectivity`
5. *Settings → enable Wi-Fi* → enter your home SSID + password → save
6. Optionally enable the portal at `myjudo.eu:8585` (for the JU-Control mobile app)
7. Replace the default `Connectivity` password
8. Reboot the module — it will join your LAN and pick up a DHCP address
9. Switch on the REST interface in the settings of the unit

## Known firmware quirks

- **HTTPS**: the module of an i-soft redirects it to HTTP, so the integration uses HTTP. An i-soft Pro with a newer firmware has been reported to answer only on HTTPS; enter its address with `https://`.
- **Rate limit**: requests less than ~10 s apart return empty bodies. The integration enforces an 11 s gap.
- **Installation date** (`/api/rest/0E00`) returns junk on some models (e.g. i-soft K). Values before 2000 or in the future are discarded → sensor stays `unknown`.
- **Salt** (`/api/rest/5600`) is the salt that is left, not the size of the container: 2 bytes of grams (4 on the i-soft Pro XL) and 2 bytes of remaining days, all little-endian. JUDO's example: `f6541100` is 21.75 kg and 17 days.
- **Errors come as data**: an answer of `FF` and a two-byte code with HTTP 200 (e.g. `FF0001`) means that the unit refused the command.
- **Hardness** (`/api/rest/5100`) is in the unit set on the device (`/api/rest/2300`). The integration converts it to °dH; only °dH itself has been checked on a unit.
- **Operating time** (`/api/rest/2500`) and **installation date** (`/api/rest/0E00`) often do **not** reflect when you installed the unit. `operating_time` in days is exactly the calendar-day delta between today and `installation_date`, so only one of the two is a real value and the other is derived, and `installation_date` can be off by years. Why a unit reports that particular date is unknown. It is not a firmware build date: the value stayed the same across a firmware update of both the control unit and the connectivity module. If you want the time since installation, enter your commissioning date in the integration's options (*Configure*). The *Installation date* sensor then shows that date, and a *Days in service* sensor counts from it.
- **Day statistics** (`/api/rest/FB00…`) are not reliable while the day is still running: the sum of its 3-hour slots can drop back during the day. The *Daily water consumption* sensor is therefore counted from the total counter (on a Softwell from the soft water counter): litres since midnight in Home Assistant's time zone. The count is stored, so a restart does not reset it, and water used while the module was unreachable is added once it answers again. It uses the accepted counter, so failed reads, implausible jumps and drops never reach it.
- **Actions** (regeneration, valve, vacation mode) cannot be read back on a SAFE model. For the i-soft Pro JUDO's list has a register that tells the state of the valve (`/api/rest/6900`); the integration does not use it yet. An action the module refuses is reported as an error; an empty answer is the normal one, but the module also answers empty when it drops a request.
- **Water counters are litres, not millilitres.** `/api/rest/2800` (total) and `/api/rest/2900` (soft) return a 4-byte little-endian counter in litres; divide by 1000 for m³. Versions 0.2.2–0.2.4 divided by 1,000,000 and reported everything 1000× too low — fixed in 0.2.5. Verified two ways: over complete days the counter rises by about as many units as the day statistics (`FB00`) report in litres, and the raw value divided by 1000 matches the m³ figure shown in the JU-Control app.
- **Absolute counter values carry an offset on some units**, and this is a device trait, not a bug. Such a unit reports far more total water than it can have treated since it was installed, and the vendor app shows the identical figure. The same applies to the regeneration and maintenance counters. The offset is a constant pedestal: it cancels out in `total_water − soft_water`, which leaves only the bypass (hard) water, and that difference is plausible for the time in service. **Consumption rates are unaffected.** If you want a counter starting from your own commissioning date, put a [`utility_meter`](https://www.home-assistant.io/integrations/utility_meter/) helper on top of the sensor.

## Supported models

The integration is for JUDO water softeners with the Connectivity Module. It asks for the device type and then uses the commands JUDO lists for it:

| Family | Models | Entities | Checked with |
|---|---|---|---|
| SAFE | i-soft SAFE, SAFE+, K SAFE+, C SAFE | all | real units (SAFE+, K SAFE+); the others JUDO's lists and app |
| i-soft | i-soft, i-soft K, i-soft C, i-soft TGA, i-soft@home | all but valve and vacation mode | JUDO's lists and app, recorded answers |
| i-soft Pro | i-soft Pro, Pro S, Pro L | all but the vacation mode; from the cloud only *Regenerations* and *Battery backup* | JUDO's lists and app, recorded answers of one unit |
| i-soft Pro XL | i-soft Pro XL 70, XL 140 | as i-soft Pro | JUDO's list only |
| Softwell | Softwell P, S, K, KP, KS, QuickSoft, OptiLine, Aqua Tenera, ScanSoft, FineSky WHS, HydroSoftConnect | water, operating time and dates; from the cloud all but *Battery backup* | JUDO's lists and app, the report of one Softwell P |

On a Softwell *Total water* is disabled by default, because the unit that was reported answers it with 0, and nobody has confirmed *Live flow* there yet.

If something is wrong with a model that is not marked as checked with real units, please open an issue and attach the diagnostics.

**Not supported: other JUDO units**, such as the ZEWA i-SAFE and PROM-i-SAFE leakage protection, the i-fill or the i-dos eco. The same command means something else there: reading the target hardness of a softener (`5100`) closes the valve of a ZEWA i-SAFE. The integration therefore asks for the device type first and reads nothing else from a unit that is not a known softener. Versions up to 0.3.2 did not check this; do not use them with such a unit.

If your softener is refused, please open an issue with the type code the dialog shows. Known softeners are listed in `models.py`.

## Related projects

- [OStrama/judo_rest_api](https://github.com/OStrama/judo_rest_api) — Another HA integration with the most thorough register reverse-engineering. We cross-referenced our register layout and device-type table against this project. Key differences in our integration: daily consumption counted from the total counter, more permissive plausibility checks for installation date.
- [iobroker.judoisoft (arteck)](https://github.com/arteck/iobroker.judoisoft) — ioBroker adapter with detailed data converter and register documentation.
- [iobroker forum script (Bert)](https://forum.iobroker.net/topic/78777/) — Community script with formulas confirmed by JUDO support.
- [danielegger1/Judo-i-soft-save-plus-appdaemon](https://github.com/danielegger1/Judo-i-soft-save-plus-appdaemon) — appdaemon script using the `myjudo.eu` cloud relay, a fork of [www-ShapeLabs-de/Judo-i-soft-save-plus-to-mqtt-bridge](https://github.com/www-ShapeLabs-de/Judo-i-soft-save-plus-to-mqtt-bridge) by Henning Schaper (MIT). Our cloud sensors started from its index map.
- [stephanseitz/judo_rest_api](https://github.com/stephanseitz/judo_rest_api) — recorded answers of an i-soft and an i-soft Pro, which our tests use as examples.

## Contributing

Issues and pull requests welcome. Useful sources for further register exploration:

- JUDO's manual "JUDO Connectivity-Modul" (1702574, chapter 7) and the command lists "JUDO REST API" on [judo.eu](https://judo.eu)
- The repos above
- KNX-User-Forum thread on [JUDO i-soft](https://knx-user-forum.de/forum/projektforen/edomi/1453632-lbs19002090-judo-i-soft-wasserenth%C3%A4rtungsanlage)

## Trademarks

This is an independent community project. It is not affiliated with, endorsed by or supported by JUDO Wasseraufbereitung GmbH. "JUDO" and the product names mentioned here are trademarks of their respective owners and are used only to say which devices the integration works with. The integration icon is original artwork made for this project (drawn by `tools/brand_icon.py`), not the manufacturer's logo.

## License

[MIT](LICENSE)
