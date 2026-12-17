Native OrcaSlicer integration for Flashforge printers running Z-Mod. Connect, monitor and control your printer directly over your local network using Moonraker.

[Русский README](https://github.com/ghzserg/zmod_orca/blob/main/README_ru.md) · [Z-Mod documentation](https://wiki.zmod.link/) · [Report an issue](https://github.com/ghzserg/zmod_orca/issues)

The plugin uses OrcaSlicer's native print dialog and Device tab without external dependencies. Orca Cloud is only used for distribution. Local Moonraker access requires no printer passwords or API keys. Use a trusted network; do not expose Moonraker to the Internet.

## Compatibility

- Flashforge Adventurer 5M and 5M Pro, AD5X, Creator 5 and Creator 5 Pro with Z-Mod.
- Recommended: OrcaSlicer 2.6.0 or later (once released). Until then, use a current [nightly build](https://github.com/OrcaSlicer/OrcaSlicer/releases/tag/nightly-builds). OrcaSlicer 2.5.3 is supported with limitations.
- Universal Python script (`_any.py`): Windows, Linux and macOS. Hardware and platform coverage is not yet complete.

Experimental release: basic integration tested on Creator 5 Pro; other models and new features need hardware testing. Check printer IP and filament mapping before printing. Stock firmware is not supported.

## Features

- Native filament mapping with Z-Mod/AFC material and color data, including IFS Jacker configurations with up to 16 slots.
- Upload G-code or sliced 3MF and optionally start printing, preserving the selected plate and tool mapping. Single-tool operation on Adventurer 5M / 5M Pro.
- Bed leveling before print on all supported models; Flow Control / Auto PA before print on Creator 5 / Pro.
- Device status, temperatures, progress, layer counts, estimated remaining time, thumbnails, MJPEG camera and web interface.
- Pause, resume, cancel, movement, nozzle/bed temperature, print speed, part cooling and chamber light controls with state checks.
- Physical tool selection, filament load/unload and slot refresh on supported multicolor printers.
- Auto Refill group display for matching native filament types and colors on Creator 5 / Pro and AD5X with IFS. Automatic replacement is handled by the firmware; the plugin does not change the mode.
- No automatic repeat of print-start requests after a timeout.

## Installation

### 1. Install and activate the plugin

**Orca Plugin Hub:** Subscribe to **Z-Mod Printer Agent** in the catalog, sign in to OrcaSlicer with the same Orca Cloud account, open **Plugins** from the main menu, click **Refresh** if needed, and activate the plugin.

**Manual installation:** Download the built `zmod_orca_any.py` from [the latest release](https://github.com/ghzserg/zmod_orca/releases/latest). In **Plugins**, choose **Install plugin**, select the file, and activate the plugin. Restart OrcaSlicer if required. The source file in the repository uses the development version (`0.0.0`); install the release asset instead.

![Activated Z-Mod Printer Agent in the Plugins window](https://raw.githubusercontent.com/ghzserg/zmod_orca/main/docs/screenshots/03_plugins_window.jpg)

### 2. Configure the printer connection

Select the correct Flashforge printer profile and configure the Moonraker connection using its local IP address and port (usually `7125`). Save your user preset. If the connection settings are unavailable, temporarily disable the experimental printer-agent setting described below, configure the connection and save the preset.

### 3. Enable printer agents — required

Open **Preferences** from the main menu.

![Preferences in the OrcaSlicer main menu](https://raw.githubusercontent.com/ghzserg/zmod_orca/main/docs/screenshots/01_preferences_menu.jpg)

Open **Developer → Experimental Features** and enable **Use printer agents instead of print hosts**.

![Enable Use printer agents instead of print hosts](https://raw.githubusercontent.com/ghzserg/zmod_orca/main/docs/screenshots/02_enable_printer_agents.jpg)

### 4. Select the Z-Mod printer agent

The plugin automatically selects **Z-Mod (Moonraker)** for eligible user presets after checking Z-Mod macros. Otherwise select it manually in the printer preset (Expert mode). Save and grant the requested file, thread and network permissions.

### 5. Start printing

Slice a model and click **Print plate** or **Send to printer**. Verify the selected printer address, filament colors, materials, mapping and available calibration options before sending.

![Native print job dialog with Z-Mod filament mapping](https://raw.githubusercontent.com/ghzserg/zmod_orca/main/docs/screenshots/04_send_print_job.jpg)

### 6. Monitor and control the printer

Open the **Device** tab to see the camera, temperatures, filament slots, print progress and supported printer controls.

![Creator 5 Pro in the OrcaSlicer Device tab](https://raw.githubusercontent.com/ghzserg/zmod_orca/main/docs/screenshots/05_device_tab.jpg)

*Screenshots show the earlier Orca interface; some controls and measured chamber temperature depend on the OrcaSlicer build.*

Automatic assignment skips system presets, unrelated models, explicitly selected agents and unverified printers. If offline, reconnect and reselect the preset. Enable the experimental setting manually.

Supports old and new Flashforge profile IDs, including OPC v2 metadata.

## Device and print behavior

Slot count is reported by `zmod_color.color_limit`; configurations exceeding 16 slots are rejected rather than truncated. Printing is refused if the required filament mapping is invalid, a selected slot is unavailable, or the reported slots change during submission.

Bed leveling and Auto PA options update the Z-Mod variables `print_leveling` and `print_autopa` only when starting a print. Upload-only operations do not change these variables. KAMP versus full-bed leveling follows Z-Mod settings.

Camera: `/webcam/?action=stream`, normally HTTP port 80 for Moonraker on 7125. Temperature limits: nozzle 280°C, bed 110°C, chamber 0–65°C (Creator 5 / Pro with heater and `_T_HEATER`).

Filament operations are asynchronous and allowed only while idle. Conflicting commands are blocked while a filament operation is in progress. Slot refresh reads Moonraker state without moving a tool. On AD5X, selecting a slot does not itself load filament. Auto Refill groups use the printer's native color/type, which can differ from an AFC spool's displayed color.

Print startup is asynchronous via Moonraker with `plateindex` and `tools`. If unconfirmed, check the printer before retrying.

## Automatic G-code setup

Select a saved user printer preset with its IP configured. The printer running Z-Mod must be reachable.

1. Open **Plugins** and expand **Z-Mod Printer Agent** using the triangle to the left of its name.
2. Click the green ▶ button to the right of **Configure Z-Mod G-code**.
3. Review and confirm the changes, save the printer preset and slice the model again.

![Configure Z-Mod G-code](https://raw.githubusercontent.com/ghzserg/zmod_orca/main/docs/screenshots/06_configure_gcode.jpg)

The plugin applies the [documented Z-Mod settings](https://wiki.zmod.link/Setup/): start G-code with bed mesh selection by temperature, end G-code, before-layer-change G-code, file header, timelapse and 3MF upload. Changed fields are replaced after confirmation. Repeat for each printer preset you use.

## Z-Mod Preprocess

When sending G-code or 3MF through Z-Mod Printer Agent, missing `zmod_color_data` and MD5 headers are added automatically. All 3MF plates are processed and archive MD5 checksums for modified plates are recalculated. Files with both headers are sent unchanged. Original files are preserved. No additional OrcaSlicer configuration is required. Local export without the agent is not processed.

## Related OrcaSlicer changes

The following improvements are expected in OrcaSlicer 2.6.0 and are not included in the stable 2.5.3 release. Updating the plugin alone is not sufficient.

| OrcaSlicer change | Feature |
| --- | --- |
| [#18224](https://github.com/OrcaSlicer/OrcaSlicer/pull/18224) | Filament mapping popup fix for single-extruder agents |
| [#18225](https://github.com/OrcaSlicer/OrcaSlicer/pull/18225) | Relative upload directories such as `Models/PETG/Cube` |
| [#18247](https://github.com/OrcaSlicer/OrcaSlicer/pull/18247) | Built-in Moonraker Printer Agent: start prints via `/printer/print/start` instead of `SDCARD_PRINT_FILE` (not required by Z-Mod Printer Agent) |
| [#18248](https://github.com/OrcaSlicer/OrcaSlicer/pull/18248) | Measured chamber temperature and hiding Ext on Creator 5 / Pro and AD5X with IFS |
| [#18259](https://github.com/OrcaSlicer/OrcaSlicer/pull/18259) | Fix AMS material selection for third-party printer agents, including 0.25 mm nozzles |

Without the relevant changes, OrcaSlicer retains its older behavior. Chamber temperature target control is independent of the current-temperature display fix.

Direct external-spool control, the native storage tab, timelapse, additional fan controls, and standalone hardware calibration are not implemented. Use the Z-Mod web interface or printer UI for those operations. Arbitrary G-code is not forwarded by the agent.

## Feedback

Please include your printer model, OrcaSlicer version, Z-Mod version, plugin version, reproduction steps and relevant `[zmod]` log messages (remove API keys and passwords). To return to regular Moonraker Print Host operation, disable the experimental printer-agent setting.

## License

[Apache License 2.0](https://github.com/ghzserg/zmod_orca/blob/main/LICENSE).

API references: [OrcaSlicer](https://github.com/OrcaSlicer/OrcaSlicer), [Snapmaker U1 Agent](https://github.com/dr-apple/orca-snapmaker-u1-agent), [Z-Mod Moonraker](https://github.com/ghzserg/zmod_moonraker/blob/main/components/klippy_apis.py) and [Fluidd](https://github.com/ghzserg/fluidd).

The printer profile option **Use 3MF instead of G-code** controls the upload format. When disabled, the agent extracts and preprocesses only the selected plate and uploads plain G-code.
