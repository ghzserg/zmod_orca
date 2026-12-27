# Spoolman filament presets

For a Z-Mod printer with AFC and Spoolman, name compatible user filament presets with the spool ID prefix, e.g. `(#032) PLA Scarlet` for spool 32. PipSpool uses this convention.

1. Select the connected Z-Mod printer and use Filament & Color synchronization.
2. Run **Sync Spoolman presets** from Plugins → Z-Mod Printer Agent (or Speed Dial where available).
3. On current OrcaSlicer builds the action offers native synchronization first (map for existing objects, overwrite for an empty project). Grant the Orca tools permission if requested, then run the action again. On OrcaSlicer 2.5.4, synchronize manually first.
4. Review the proposed preset selections and confirm. Check the resulting filament list and slice again.

The action matches the loaded AFC spool ID and verifies the material and project colour. Ambiguous colour/material mappings, missing spool IDs and duplicate compatible preset names for the same ID are skipped. A verified native overwrite can use the physical slot order, including empty slots. It does not write user preset files or change printer settings. No Spoolman integration is required for normal printing.

If the command reports an unfinished native sync, finish or cancel it in OrcaSlicer and check the project before retrying.
