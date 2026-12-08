Native OrcaSlicer integration for Flashforge printers running Z-Mod. Connect, monitor and control your printer directly over your local network using Moonraker.

[Русский README](https://github.com/ghzserg/zmod_orca/blob/main/README_ru.md) · [Z-Mod documentation](https://wiki.zmod.link/) · [Report an issue](https://github.com/ghzserg/zmod_orca/issues)

**Experimental release.** A native Python printer agent for OrcaSlicer and Flashforge printers running [Z-Mod](https://github.com/ghzserg/zmod).

The plugin connects directly to your printer over the local network using Moonraker. It uses OrcaSlicer's built-in print dialog and Device tab, without external Python dependencies or a separate interface. Orca Cloud is only used for plugin distribution. The agent uses Z-Mod's unauthenticated local Moonraker API and does not read or send printer passwords or API keys. Use it only on a trusted network; do not expose Moonraker to the Internet.

## Compatibility

- Flashforge Adventurer 5M and 5M Pro, AD5X, Creator 5 and Creator 5 Pro with Z-Mod.
- OrcaSlicer 2.5.3 or later with Python printer-agent support.
- Universal Python script (`_any.py`): Windows, Linux and macOS. Hardware and platform coverage is not yet complete.

This release is experimental. Basic integration has been tested on Creator 5 Pro; other models and newer features still need hardware testing. Verify the selected printer address and filament mapping before starting a print. Stock Flashforge firmware without Z-Mod is not supported.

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

*Illustration from an earlier local installation; the displayed version and source may differ.*

### 2. Configure the printer connection

Select the correct Flashforge printer profile and configure the Moonraker connection using its local IP address and port (usually `7125`). Save your user preset. If the connection settings are unavailable, temporarily disable the experimental printer-agent setting described below, configure the connection and save the preset.

### 3. Enable printer agents — required

Open **Preferences** from the main menu.

![Preferences in the OrcaSlicer main menu](https://raw.githubusercontent.com/ghzserg/zmod_orca/main/docs/screenshots/01_preferences_menu.jpg)

Open **Developer → Experimental Features** and enable **Use printer agents instead of print hosts**.

![Enable Use printer agents instead of print hosts](https://raw.githubusercontent.com/ghzserg/zmod_orca/main/docs/screenshots/02_enable_printer_agents.jpg)

### 4. Select the Z-Mod printer agent

The plugin attempts to select **Z-Mod (Moonraker)** automatically for supported user presets after verifying the printer's Z-Mod macros. If automatic selection is unavailable, choose **Z-Mod (Moonraker)** as the Printer Agent in the printer preset settings (Expert mode). Save the preset and allow the requested permissions for sliced project files, background threads and the printer's network connection.

### 5. Start printing

Slice a model and click **Print plate** or **Send to printer**. Verify the selected printer address, filament colors, materials, mapping and available calibration options before sending.

![Native print job dialog with Z-Mod filament mapping](https://raw.githubusercontent.com/ghzserg/zmod_orca/main/docs/screenshots/04_send_print_job.jpg)

### 6. Monitor and control the printer

Open the **Device** tab to see the camera, temperatures, filament slots, print progress and supported printer controls.

![Creator 5 Pro in the OrcaSlicer Device tab](https://raw.githubusercontent.com/ghzserg/zmod_orca/main/docs/screenshots/05_device_tab.jpg)

*Screenshots show the earlier Orca interface; some controls and measured chamber temperature depend on the OrcaSlicer build.*

Automatic assignment does not modify system presets, unrelated printer models, presets with another explicitly selected agent, or printers that cannot be verified as running Z-Mod. If the printer was offline, reselect the preset after connecting. The global experimental setting must be enabled manually.

Model IDs are taken from the installed Flashforge profiles (including OPC v2 cache metadata), with a fallback to the explicit model ID or Orca version. The agent supports the old and new profile ID formats.

## Device and print behavior

Slot count is reported by `zmod_color.color_limit`; configurations exceeding 16 slots are rejected rather than truncated. Printing is refused if the required filament mapping is invalid, a selected slot is unavailable, or the reported slots change during submission.

Bed leveling and Auto PA options update the Z-Mod variables `print_leveling` and `print_autopa` only when starting a print. Upload-only operations do not change these variables. KAMP versus full-bed leveling follows Z-Mod settings.

The camera uses Z-Mod's MJPEG endpoint `/webcam/?action=stream`. For the usual unencrypted Moonraker connection on port 7125, the web interface and camera use HTTP port 80. The controls enforce conservative nozzle (280°C) and bed (110°C) limits. Chamber heating is available on Creator 5 / Pro only when the corresponding heater and `_T_HEATER` macro are present, with a 0–65°C target range.

Filament operations are asynchronous and allowed only while idle. Conflicting commands are blocked while a filament operation is in progress. Slot refresh reads Moonraker state without moving a tool. On AD5X, selecting a slot does not itself load filament. Auto Refill groups use the printer's native color/type, which can differ from an AFC spool's displayed color.

Print startup uses the Z-Mod Moonraker API with `plateindex` and `tools` when needed. After a start timeout, success is reported only if Moonraker confirms that the exact uploaded file is printing. If the result cannot be confirmed, check the printer before trying again, especially if a 3MF is renamed after extraction.

## Features depending on OrcaSlicer changes

The following improvements require an OrcaSlicer build containing the corresponding changes; they are not guaranteed in stock 2.5.3:

| OrcaSlicer change | Feature |
| --- | --- |
| [#18224](https://github.com/OrcaSlicer/OrcaSlicer/pull/18224) | Filament mapping popup fix for single-extruder agents |
| [#18225](https://github.com/OrcaSlicer/OrcaSlicer/pull/18225) | Relative upload directories such as `Models/PETG/Cube` |
| [#18248](https://github.com/OrcaSlicer/OrcaSlicer/pull/18248) | Measured chamber temperature and hiding Ext on Creator 5 / Pro and AD5X with IFS |

Without these changes, the plugin retains the older Orca behavior. Chamber temperature target control is independent of the current-temperature display fix.

Direct external-spool control, the native storage tab, timelapse, additional fan controls, and standalone hardware calibration are not implemented. Use the Z-Mod web interface or printer UI for those operations. Arbitrary G-code is not forwarded by the agent.

## Feedback

Please include your printer model, OrcaSlicer version, Z-Mod version, plugin version, reproduction steps and relevant `[zmod]` log messages (remove API keys and passwords). To return to regular Moonraker Print Host operation, disable the experimental printer-agent setting.

## Release build

Pushing a tag in the form `vX.Y.Z` starts the GitHub Actions release workflow. The tag is the only release version source: the build stamps both the Python plugin metadata and the runtime version, runs the tests against the generated file, and creates a GitHub Release with the plugin, listing image, description and changelog.

To build locally for a particular tag:

```sh
python scripts/build_release.py v0.1.2
```

The generated plugin is in `dist/zmod_orca_any.py`. The source is not modified. Publishing to Orca Cloud additionally requires a one-time manual listing and repository connection.

## License

[Apache License 2.0](https://github.com/ghzserg/zmod_orca/blob/main/LICENSE).

API references: [OrcaSlicer](https://github.com/OrcaSlicer/OrcaSlicer), [Snapmaker U1 Agent](https://github.com/dr-apple/orca-snapmaker-u1-agent), [Z-Mod Moonraker](https://github.com/ghzserg/zmod_moonraker/blob/main/components/klippy_apis.py) and [Fluidd](https://github.com/ghzserg/fluidd).
