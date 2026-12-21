"""Authority recovery, explicit inverter clock repair and the pack mapping checklist.

Uses HA's repairs issue_handler.ConfirmRepairFlow confirm-step contract and
helpers.issue_registry issue data to select the affected config entry.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import probatio
from homeassistant.components.repairs import RepairsFlow
from homeassistant.components.repairs.models import RepairsFlowResult
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN
from .pack_preset import checklist, unmapped_packs
from .pack_trust import owned

if TYPE_CHECKING:
    from . import SparkConfigEntry


def ownership_switch_refused(hass: HomeAssistant, entry_id: str, reason: str | None) -> None:
    """Expose fixed handover conditions, never topology or peer-entered values."""
    issue_id = f"ownership_switch_refused_{entry_id}"
    if reason is None:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
    else:
        ir.async_create_issue(
            hass, DOMAIN, issue_id, is_fixable=False, severity=ir.IssueSeverity.ERROR,
            translation_key=reason,
        )


class AuthorityRepairFlow(RepairsFlow):
    """A confirmation, not a mode selector or an escalation path."""

    def __init__(self, entry: SparkConfigEntry | None) -> None:
        super().__init__()
        self._entry = entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None,
    ) -> RepairsFlowResult:
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None,
    ) -> RepairsFlowResult:
        entry = self._entry
        if entry is None or not hasattr(entry, "runtime_data"):
            return self.async_abort(reason="entry_unavailable")
        store = entry.runtime_data.authority
        if store.status not in ("unknown", "save_failed"):
            return self.async_abort(reason="authority_known")
        errors: dict[str, str] = {}
        if user_input is not None:
            if await store.async_confirm_observe():
                return self.async_create_entry(data={})
            errors["base"] = "save_failed"
        return self.async_show_form(
            step_id="confirm", data_schema=probatio.Schema({}), errors=errors,
        )


class ClockRepairFlow(RepairsFlow):
    """HA's repairs endpoint requires an administrator; confirm one inverter sync."""

    def __init__(self, entry: SparkConfigEntry | None, inverter_id: str | None) -> None:
        super().__init__()
        self._entry = entry
        self._inverter_id = inverter_id

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None,
    ) -> RepairsFlowResult:
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None,
    ) -> RepairsFlowResult:
        entry = self._entry
        if entry is None or not hasattr(entry, "runtime_data"):
            return self.async_abort(reason="entry_unavailable")
        if self._inverter_id not in entry.runtime_data.native.inverters:
            return self.async_abort(reason="native_device_missing")
        errors: dict[str, str] = {}
        if user_input is not None:
            assert self._inverter_id is not None
            result = await entry.runtime_data.clock.async_sync(self._inverter_id)
            if result.outcome == "applied":
                return self.async_create_entry(data={})
            errors["base"] = result.reason or result.outcome
        return self.async_show_form(
            step_id="confirm", data_schema=probatio.Schema({}), errors=errors,
        )


class UnmappedPackRepairFlow(RepairsFlow):
    """Show the preset checklist without dismissing an unresolved mapping issue."""

    def __init__(self, entry: SparkConfigEntry | None) -> None:
        super().__init__()
        self._entry = entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None,
    ) -> RepairsFlowResult:
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None,
    ) -> RepairsFlowResult:
        entry = self._entry
        if entry is None or not hasattr(entry, "runtime_data") or not owned(entry.runtime_data):
            return self.async_abort(reason="entry_unavailable")
        packs = unmapped_packs(self.hass, entry.runtime_data.packs.mapping)
        if not packs:
            return self.async_abort(reason="pack_preset_empty")
        if user_input is not None:
            return self.async_abort(reason="mapping_required")
        return self.async_show_form(
            step_id="confirm", data_schema=probatio.Schema({}),
            description_placeholders=checklist(packs),
        )


class UnknownRepairFlow(RepairsFlow):
    """Abort rather than guess: an unclassifiable fixable id is never repaired."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None,
    ) -> RepairsFlowResult:
        return self.async_abort(reason="unknown_issue")

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None,
    ) -> RepairsFlowResult:
        return self.async_abort(reason="unknown_issue")


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, str | int | float | None] | None,
) -> AuthorityRepairFlow | ClockRepairFlow | UnmappedPackRepairFlow | UnknownRepairFlow:
    """Resolve the issue's entry without accepting owner-entered paths or modes.

    Only known prefixes get their own flow; any other fixable id aborts rather
    than falling through to the authority confirmation.
    """
    entry_id = data.get("entry_id") if data else None
    entry: SparkConfigEntry | None = (
        hass.config_entries.async_get_entry(entry_id) if isinstance(entry_id, str) else None
    )
    if issue_id.startswith("clock_drift_"):
        inverter_id = data.get("inverter_id") if data else None
        return ClockRepairFlow(entry, inverter_id if isinstance(inverter_id, str) else None)
    if issue_id.startswith("pack_unmapped_"):
        return UnmappedPackRepairFlow(
            entry if entry is not None and entry.domain == DOMAIN else None,
        )
    if issue_id.startswith("authority_unknown_"):
        return AuthorityRepairFlow(entry)
    return UnknownRepairFlow()
