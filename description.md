Connect your Flashforge printer running Z-Mod directly to OrcaSlicer over your local network using Moonraker.

**Supported printers:** Adventurer 5M / 5M Pro, AD5X, Creator 5 / Creator 5 Pro.

- Native filament mapping with Z-Mod/AFC colors and materials, including IFS Jacker (up to 16 slots).
- G-code and sliced 3MF upload and print startup with plate selection and tool mapping.
- Live printer status, camera, progress, temperatures and basic printer controls.
- Filament selection, loading, unloading and Auto Refill group display on supported models.
- Bed leveling and Creator 5 / Pro Auto PA options before printing.

No additional Python packages or separate interface are required. Requires Z-Mod firmware and OrcaSlicer 2.5.3 or later with Python printer agents enabled. Intended for Windows, Linux and macOS.

**First public experimental release.** Basic integration has been tested on Creator 5 Pro; full hardware testing is still in progress. Check the selected printer address and filament mapping before printing. Some features (upload directories, measured chamber temperature, hiding Ext and the mapping popup fix) require newer OrcaSlicer builds containing the relevant changes.

[Source code and installation guide](https://github.com/ghzserg/zmod_orca) · [Русская документация](https://github.com/ghzserg/zmod_orca/blob/main/README_ru.md) · [Z-Mod documentation](https://wiki.zmod.link/) · [Report an issue](https://github.com/ghzserg/zmod_orca/issues)

License: Apache 2.0.
