"""Pack telemetry repairs and latched findings, independent of SoC trust."""

from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN
from .native_hold import fresh
from .pack_preset import unmapped_packs
from .pack_trust import effective_max_age, owned

if TYPE_CHECKING:
    from .coordinator import SparkCoordinator

_GRACE = timedelta(minutes=15)
_KEYS = ("pack_mapping_invalid", "pack_untrusted", "pack_unmapped", "pack_finding",
         "pack_problem_unavailable", "pack_disagreement")


def clear_pack_issues(hass: HomeAssistant, entry_id: str, keep: set[str]) -> None:
    ids = tuple(f"{key}_{entry_id}_" for key in _KEYS)
    for domain, issue_id in tuple(ir.async_get(hass).issues):
        if domain == DOMAIN and issue_id.startswith(ids) and issue_id not in keep:
            ir.async_delete_issue(hass, DOMAIN, issue_id)


class PackHealth:
    """Keep a finding until a fresh off, never until merely unavailable."""

    def __init__(self, coordinator: "SparkCoordinator") -> None:
        self.coordinator = coordinator
        self._untrusted_since: dict[str, datetime] = {}
        self._findings: set[str] = set()

    @property
    def findings(self) -> frozenset[str]:
        """Entity ids with a held finding; bus problems are health, not findings."""
        return frozenset(self._findings) if owned(self.coordinator) else frozenset()

    def check(self, now: datetime) -> None:
        c = self.coordinator
        entry_id = c.entry.entry_id
        keep: set[str] = set()
        if not owned(c):
            self._untrusted_since.clear()
            clear_pack_issues(c.hass, entry_id, keep)
            return

        def issue(key: str, target: str, **placeholders: str) -> None:
            issue_id = f"{key}_{entry_id}_{target}"
            keep.add(issue_id)
            existing = ir.async_get(c.hass).async_get_issue(DOMAIN, issue_id)
            # HA restores issues after a restart as inactive; recreate to reactivate them.
            if existing is None or not existing.active:
                fixable = key == "pack_unmapped"
                ir.async_create_issue(
                    c.hass, DOMAIN, issue_id, is_fixable=fixable,
                    severity=ir.IssueSeverity.WARNING, translation_key=key,
                    translation_placeholders=placeholders,
                    data={"entry_id": entry_id} if fixable else None,
                )

        def check_problem(entity: str, scope: str, name: str, age_s: float, *, bus: bool) -> None:
            state = c.hass.states.get(entity)
            unavailable = state is None or state.state not in ("on", "off")
            if not bus and state is not None and fresh(state.last_reported, now, age_s):
                if state.state == "on":
                    self._findings.add(entity)
                elif state.state == "off":
                    self._findings.discard(entity)
            target = f"{scope}:{name}:{entity}"
            if entity in self._findings:
                issue("pack_finding", target, name=name, entity=entity)
            elif unavailable:
                issue("pack_problem_unavailable", target, name=name, entity=entity)

        mapping = c.packs.mapping
        policy = c.packs.policy
        if mapping is None:
            issue("pack_mapping_invalid", "mapping")
        for pack_id in unmapped_packs(c.hass, mapping):
            issue("pack_unmapped", pack_id, pack=pack_id)
        if mapping is not None and policy is not None:
            evidence = c.packs.banks(now)
            for bank in mapping.banks:
                if c.soc.disagreement(bank.bank_id):
                    issue("pack_disagreement", bank.bank_id, bank=bank.bank_id)
                for view in evidence[bank.bank_id].packs:
                    if view.trusted:
                        self._untrusted_since.pop(view.pack_id, None)
                    else:
                        since = min(now, self._untrusted_since.setdefault(view.pack_id, now))
                        self._untrusted_since[view.pack_id] = since
                        if now - since >= _GRACE:
                            issue("pack_untrusted", view.pack_id, pack=view.pack_id)
                for pack in bank.packs:
                    age_s = effective_max_age(pack, policy).total_seconds()
                    for entity in pack.problem_entities:
                        check_problem(entity, "pack", pack.id, age_s, bus=False)
                bank_age_s = min(effective_max_age(p, policy).total_seconds() for p in bank.packs)
                for entity in bank.problem_entities:
                    check_problem(entity, "bank", bank.bank_id, bank_age_s, bus=False)
                if bank.bus_problem_entity is not None:
                    check_problem(bank.bus_problem_entity, "bus", bank.bank_id, bank_age_s,
                                  bus=True)
        clear_pack_issues(c.hass, entry_id, keep)
