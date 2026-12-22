# The integration's identity is a generated site id, never the discovery uuid

Status: accepted (2026-10-15, [#321](https://github.com/Kylevdm/ha-spark/issues/321)). Implemented as of 0.51.2, except the serial check ([#1030](https://github.com/Kylevdm/ha-spark/issues/1030)) and standalone adoption. Changed on 2026-10-24 (the config flow enforces the single entry) and by an audit against 0.51.2 (2026-12-22, [#1032](https://github.com/Kylevdm/ha-spark/issues/1032)), which records the id formats that shipped.

The companion integration has exactly one config entry per site. Its `unique_id` is a site uuid generated once when the entry is created. It is never the Supervisor discovery uuid. No id contains a hardware serial, host or port in readable form.

The obvious choice, keying a discovery-created entry on the discovery uuid, is a trap. When an add-on is uninstalled, Home Assistant deletes every `hassio`-source entry whose `unique_id` equals the discovery uuid (Core `hassio/discovery.py:142-160`). That would delete the integration's entry and its authority store, which breaks integration-owned authority ([ADR-0005](0005-integration-authority-and-operating-modes.md)) and the removal handover ([ADR-0008](0008-operating-mode-and-authority-lifecycle.md)). We also rejected one entry per bus, because the site is the unit of authority (one mode, one epoch, one store), and per-bus entries would split that store.

One entry per site is enforced by the config flow, not the manifest's `single_config_entry` flag. Home Assistant applies that flag before the hassio step runs, which would block the per-boot discovery refresh.

## Shipped id formats

| Thing | Device identifier |
|---|---|
| Site | the site uuid |
| Gateway | a uuid derived from the config entry id, host and port |
| Inverter | the gateway id plus the Modbus unit id |
| Battery bank | a uuid derived from the config entry id and the bank id |

Changing one of these formats would orphan the device and entity registry and its statistics, so treat them as permanent. The original decision gave inverters `solis_<serial>`; that didn't ship. Because the gateway id includes host and port, changing either creates new entities and leaves the old statistics behind.

## Consequences

- Discovery only links the add-on. For an entry that already links this add-on, the per-boot discovery refreshes host, port and token silently. Standalone adoption is not built: setup needs the add-on. When it is, switching such an entry to a discovered add-on needs an HA admin's confirmation, because it changes who may command the hardware.
- **An inverter whose serial can't be read must not be adopted, and a changed serial at a known address must block writes until the owner confirms the replacement. Neither is built ([#1030](https://github.com/Kylevdm/ha-spark/issues/1030)).** A generated id must not stand in for an unreadable serial, because it would silently defeat the check. What an unreadable serial does to an inverter already adopted is still open in #1030. The integration identifies an inverter by model, inverter type and TOU version only, so a replacement that matches on all three keeps the old one's claim, limits and export ratings. "Before replacing an inverter", at the end of [Export during events](../../ha_spark_addon/DOCS.md#export-during-events), has the owner's steps until then.
