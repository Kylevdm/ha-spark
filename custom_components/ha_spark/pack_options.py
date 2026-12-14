"""Owner pack mapping for pack telemetry (#968 D1, D2): validated types only, no I/O.

The mapping lives in its own `pack_telemetry` option. It never touches the
topology or its revision. Invalid input gives None, so collection stops and a
repair is raised. Validation errors and rejected values are never exposed.
"""

from typing import Annotated, Literal, Self

from pydantic import Field, ValidationError, model_validator

from .topology import EntityId, FrozenModel, SafeId, Topology

# Bounds the spec leaves open (orchestrator ruling, 2026-12-13): a pack is at most
# 2000 Ah, and a freshness limit is 10 s to a day. The owner's SoC age policy caps
# the limit both on save and at read time (pack_trust.effective_max_age).
CapacityAh = Annotated[float, Field(strict=True, gt=0, le=2000, allow_inf_nan=False)]
MaxAgeSeconds = Annotated[float, Field(strict=True, ge=10, le=86400, allow_inf_nan=False)]


class PackMap(FrozenModel):
    """One battery pack's entities. Current is normalised to charge-positive."""

    id: SafeId
    soc_entity: EntityId
    voltage_entity: EntityId
    current_entity: EntityId
    max_cell_entity: EntityId | None = None
    min_cell_entity: EntityId | None = None
    current_sign: Literal["charge_positive", "discharge_positive"] = "charge_positive"
    capacity_ah: CapacityAh
    max_age_s: MaxAgeSeconds
    link_entity: EntityId | None = None
    link_good: Annotated[str, Field(strict=True, min_length=1, max_length=64)] | None = None
    problem_entities: tuple[EntityId, ...] = ()

    @model_validator(mode="after")
    def _link_pair(self) -> Self:
        if (self.link_entity is None) != (self.link_good is None):
            raise ValueError("link entity and good value go together")
        return self

    def entities(self) -> tuple[str, ...]:
        """Every entity this pack maps, for the mapped-once check."""
        optional = (self.max_cell_entity, self.min_cell_entity, self.link_entity)
        return (self.soc_entity, self.voltage_entity, self.current_entity,
                *(e for e in optional if e is not None), *self.problem_entities)


class BankPacks(FrozenModel):
    """The packs of one topology bank, plus its bus-level problem entities."""

    bank_id: SafeId
    packs: Annotated[tuple[PackMap, ...], Field(min_length=1, max_length=16)]
    bus_problem_entity: EntityId | None = None
    problem_entities: tuple[EntityId, ...] = ()


class PackTelemetry(FrozenModel):
    """The whole mapping. No banks means pack telemetry is off."""

    banks: tuple[BankPacks, ...] = ()

    @model_validator(mode="after")
    def _unique(self) -> Self:
        bank_ids = [b.bank_id for b in self.banks]
        pack_ids = [p.id for b in self.banks for p in b.packs]
        entities = [e for b in self.banks for p in b.packs for e in p.entities()]
        bank_level = [e for b in self.banks for e in (
            *([b.bus_problem_entity] if b.bus_problem_entity else []), *b.problem_entities)]
        if (len(set(bank_ids)) != len(bank_ids) or len(set(pack_ids)) != len(pack_ids)
                or len(set(entities)) != len(entities) or set(entities) & set(bank_level)
                or len(set(bank_level)) != len(bank_level)):
            raise ValueError("duplicate bank, pack or entity")
        return self


def validate_pack_telemetry(raw: object, topology: Topology | None) -> PackTelemetry | None:
    """Untrusted-input seam. An absent option is an empty mapping. None means invalid."""
    if raw is None:
        return PackTelemetry()
    try:
        mapping = PackTelemetry.model_validate(raw)
    except (ValidationError, ValueError, TypeError):
        return None
    if mapping.banks and topology is None:
        return None
    known = {b.id for b in topology.banks} if topology is not None else set()
    if any(b.bank_id not in known for b in mapping.banks):
        return None
    return mapping
