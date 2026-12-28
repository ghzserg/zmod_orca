# Spoolman filament presets

For a Z-Mod printer with AFC and Spoolman, name compatible user filament presets with the spool ID prefix, e.g. `(#032) PLA Scarlet` for spool 32. PipSpool uses this convention.

1. Select the connected Z-Mod printer and set the sync mode to **Filament & Color**.
2. On current builds, enable **Plugins → Z-Mod Printer Agent → Permissions → OrcaSlicer tools** if needed. Even if you sync manually, the action may need this permission to restore the synced colours after selecting presets.
3. Run **Sync Spoolman presets** from Plugins → Z-Mod Printer Agent. Choose **Yes** to sync first (map for existing objects, overwrite for an empty project) or **No** if you already synced manually. On OrcaSlicer 2.5.4, sync manually before running the action.
4. Review the proposed presets, confirm and slice again.

**After a regular OrcaSlicer sync**, a preset based on a brand profile such as SUNLU PETG may revert to Generic PETG. Run **Sync Spoolman presets** again and choose **No** if prompted to sync first.

The action matches the loaded AFC spool ID and verifies the material and project colour. Ambiguous colour/material mappings, missing spool IDs and duplicate compatible preset names for the same ID are skipped. A verified native overwrite can use the physical slot order, including empty slots. It does not write user preset files or change printer settings. No Spoolman integration is required for normal printing.

If the command reports an unfinished native sync, finish or cancel it in OrcaSlicer and check the project before retrying.
