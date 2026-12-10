"""Internal site authority persistence, owned by the daemon's write gate.

Only the daemon writer may initialise or save. Readers never create or
repair files. The separate marker binds a store UUID, not an epoch (which changes
on ordinary saves). Neither legacy proactive_mode nor device control is authority.
"""

from __future__ import annotations

import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Self
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from ha_spark.config import Settings

OperatingMode = Literal["observe", "protect", "optimise"]
RequesterKind = Literal["cli", "ingress", "system"]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Transition(_Record):
    target: OperatingMode
    started_at: AwareDatetime
    steps: tuple[str, ...] = ()
    failing_actions: tuple[str, ...] = ()


class HoldDevice(_Record):
    driver: str
    power_switch: str
    hub: str
    slave: int


class HoldRecord(_Record):
    """A durable request, never proof of a device write without read-back."""

    cause: Literal["ev", "dispatch"]
    started_at: AwareDatetime
    trusted_end: AwareDatetime | None = None
    device: HoldDevice
    requested: Literal["off"] = "off"
    confirmed: bool = False
    owned: bool = True
    pending_release: bool = False
    clear_count: int = Field(default=0, ge=0, le=5)
    last_clear_report_at: AwareDatetime | None = None
    evidence_stale_since: AwareDatetime | None = None
    degraded_notified: bool = False
    remap_notified: bool = False
    # #449: an owned release refused (Q2) since when, why, and whether the
    # once-per-episode notice went out. Cleared with the record on a verified On.
    release_refused_since: AwareDatetime | None = None
    release_refused_reason: Literal["switch_unreadable", "schedule_unverified"] | None = None
    release_refused_notified: bool = False
    # #446: an unconfirmed request found the switch Off, which may be the owner's
    # Off; never promoted, and the owner is told once to switch back On.
    unowned_notified: bool = False

    @model_validator(mode="after")
    def validate_cause_fields(self) -> Self:
        if (self.cause == "dispatch") != (self.trusted_end is not None):
            raise ValueError("trusted_end is required for dispatch only")
        if self.cause == "dispatch" and (self.clear_count or self.last_clear_report_at is not None):
            raise ValueError("Only EV holds have a clearance sequence")
        return self


# Phase 2 (#422): the only fallback cause is SoC measurement integrity. The
# daemon's write gate is the sole writer of fallback state; the SoC monitor
# stays the sole judge of this cause (counter, recovery, confirmation).
FALLBACK_CAUSE_SOC_INTEGRITY = "soc_integrity"


class FallbackState(_Record):
    """The authority-owned fallback verdict: active plus its causes.

    Written only by the daemon around the fallback apply/exit points (#422);
    it mirrors the SoC monitor's active verdict, which remains the sole judge
    of the cause.
    """

    active: bool = False
    causes: tuple[str, ...] = ()


class ReadinessNoticeState(_Record):
    notified: bool = False


class AuthorityState(_Record):
    schema_version: Literal[1]
    store_id: UUID
    committed_mode: OperatingMode
    transition: Transition | None
    epoch: int = Field(ge=1, strict=True)
    holds: tuple[HoldRecord, ...]
    fallback: FallbackState
    readiness_notice: ReadinessNoticeState
    last_changed_at: AwareDatetime
    requester_kind: RequesterKind


class _Marker(_Record):
    schema_version: Literal[1]
    store_id: UUID


class RetirementMarker(_Record):
    """Deliberately invalid to the legacy marker loader; no holds are imported."""

    schema_version: Literal[1] = 1
    store_id: UUID
    ownership: Literal["retired", "pending_addon"]
    candidate: AuthorityState | None = None

    @model_validator(mode="after")
    def valid_candidate(self) -> Self:
        state = self.candidate
        if self.ownership == "retired":
            if state is not None:
                raise ValueError("invalid retirement")
        elif (state is None or state.committed_mode != "observe" or state.epoch != 1
              or state.holds or state.transition is not None or state.fallback.active
              or state.store_id == self.store_id):
            raise ValueError("invalid rollback")
        return self


class AuthorityLoadResult(_Record):
    """Unknown and uninitialised carry no mode, never an Observe default."""

    status: Literal["known", "uninitialised", "authority_unknown"]
    state: AuthorityState | None = None


def resolve_data_dir(settings: Settings) -> Path:
    """Add-on private /data; standalone uses the configured database directory.

    This is the canonical resolution for new authority files, not a migration of
    existing sidecars. It does not touch the filesystem or read legacy gates.
    """
    return Path(settings.db_path).parent if settings.is_standalone else Path("/data")


def _present(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _load(store_path: Path, marker_path: Path) -> AuthorityLoadResult:
    try:
        store_exists, marker_exists = _present(store_path), _present(marker_path)
        if not store_exists and not marker_exists:
            return AuthorityLoadResult(status="uninitialised")
        if store_exists and marker_exists:
            state = AuthorityState.model_validate_json(store_path.read_text(encoding="utf-8"))
            marker = _Marker.model_validate_json(marker_path.read_text(encoding="utf-8"))
            if state.store_id == marker.store_id:
                return AuthorityLoadResult(status="known", state=state)
    except (OSError, ValueError):
        # Includes invalid JSON/schema/encoding. Do not expose file contents.
        pass
    return AuthorityLoadResult(status="authority_unknown")


def load_authority(settings: Settings) -> AuthorityLoadResult:
    """Read only, including on a missing directory; no initialisation or repair."""
    directory = resolve_data_dir(settings)
    return _load(directory / "authority.json", directory / "authority.marker.json")


def retirement_status(settings: Settings) -> Literal["active", "retired"] | None:
    """Report only independently verified handshake evidence, never a permission."""
    directory = resolve_data_dir(settings)
    try:
        marker = RetirementMarker.model_validate_json(
            (directory / "authority.marker.json").read_text(encoding="utf-8"),
        )
        state = AuthorityState.model_validate_json(
            (directory / "authority.json").read_text(encoding="utf-8"),
        )
        if marker.ownership == "retired" and marker.store_id == state.store_id:
            return "retired"
        if marker.ownership == "pending_addon" and marker.candidate == state:
            return "active"
    except (OSError, ValueError):
        pass
    return None


def rollback_pending(settings: Settings) -> bool:
    """Read-only reverse-handshake admission check, including before confirmation."""
    try:
        marker = RetirementMarker.model_validate_json(
            (resolve_data_dir(settings) / "authority.marker.json").read_text(encoding="utf-8"),
        )
        return marker.ownership == "pending_addon"
    except (OSError, ValueError):
        return False


def operating_mode(settings: Settings) -> str:
    """Read the committed site mode; missing or invalid authority stays unknown."""
    result = load_authority(settings)
    return result.state.committed_mode if result.state is not None else "authority_unknown"


def authority_view(
    state: AuthorityState | None, *, known: bool, save_failed: bool = False
) -> dict[str, Any]:
    """Public, secret-free authority status shared by sensors and health."""
    transition = state.transition if state is not None else None
    return {
        "mode": state.committed_mode if known and state is not None else "authority_unknown",
        "epoch": state.epoch if state is not None else None,
        "transition": transition.model_dump(mode="json") if transition else None,
        "transition_target": transition.target if transition else None,
        "transition_state": "pending" if transition else None,
        "failing_actions": list(transition.failing_actions) if transition else [],
        "holds": [hold.model_dump(mode="json") for hold in state.holds] if state else [],
        "fallback": state.fallback.model_dump(mode="json") if state else {
            "active": False, "causes": [],
        },
        "last_changed_at": state.last_changed_at.isoformat() if state else None,
        "requester_kind": state.requester_kind if state else None,
        "save_failed": save_failed,
    }


def _durable_write(path: Path, payload: str) -> None:
    """Replace atomically, then persist the directory entry; errors propagate.

    A failure after replace may already have changed disk. It is not reported as
    success and the caller must not advance its in-memory authority on that basis.
    """
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        Path(temporary).unlink(missing_ok=True)


class AuthorityStore:
    """Single-writer store. Save a new immutable state, then swap on success.

    Construction is read-only. Initialise explicitly, and refuse to save into an
    unknown/uninitialised store. Only explicit owner confirmation repairs unknown authority.
    """

    def __init__(self, settings: Settings) -> None:
        directory = resolve_data_dir(settings)
        self.store_path = directory / "authority.json"
        self.marker_path = directory / "authority.marker.json"
        self._state = _load(self.store_path, self.marker_path).state
        self.save_failed = False
        self._pending: AuthorityState | None = None
        self._initialising = False

    @property
    def state(self) -> AuthorityState | None:
        return self._state

    @property
    def known(self) -> bool:
        """Known only while disk holds exactly this writer's state; any divergence fails closed."""
        if self._state is None:
            return False
        loaded = _load(self.store_path, self.marker_path)
        return loaded.status == "known" and loaded.state == self._state

    def start_process(self) -> None:
        """Initialise Observe or fence work from an earlier daemon process."""
        if self.known:
            assert self.state is not None
            self._pending = self.state.model_copy(update={"epoch": self.state.epoch + 1})
            self.save(self._pending)
        else:
            self.initialise()

    def retry_pending(self) -> None:
        # Only this process's own failed candidate is retried; never re-initialise.
        if self._pending is not None:
            if self._initialising:
                self._persist_initial(self._pending)
            else:
                self.save(self._pending)

    def _persist_initial(self, state: AuthorityState) -> None:
        self._pending = state
        self._initialising = True
        try:
            self.store_path.parent.mkdir(parents=True, exist_ok=True)
            _durable_write(self.store_path, state.model_dump_json())
            marker = _Marker(schema_version=1, store_id=state.store_id)
            _durable_write(self.marker_path, marker.model_dump_json())
        except (OSError, ValueError):
            self.save_failed = True
            raise
        self._state = state
        self.save_failed = False
        self._pending = None
        self._initialising = False

    def initialise(self) -> AuthorityLoadResult:
        result = _load(self.store_path, self.marker_path)
        if result.status != "uninitialised":
            self._state = result.state
            return result
        state = AuthorityState(
            schema_version=1, store_id=uuid4(), committed_mode="observe", transition=None,
            epoch=1, holds=(), fallback=FallbackState(), readiness_notice=ReadinessNoticeState(),
            last_changed_at=datetime.now(UTC), requester_kind="system",
        )
        self._persist_initial(state)
        return AuthorityLoadResult(status="known", state=state)

    def can_handover(self, owner: str) -> bool:
        """Read-only admission, before accepting or pairing a pending snapshot."""
        try:
            state = AuthorityState.model_validate_json(
                self.store_path.read_text(encoding="utf-8"),
            )
            if (state.committed_mode != "observe" or state.holds
                    or state.transition is not None):
                return False
            try:
                marker = RetirementMarker.model_validate_json(
                    self.marker_path.read_text(encoding="utf-8"),
                )
            except ValueError:
                return owner == "pending_integration" and self.known and not self.save_failed
            original = state.store_id == marker.store_id
            if not original and state != marker.candidate:
                return False
            return (owner == "pending_addon" or owner == "pending_integration"
                    and marker.ownership == "retired" and original)
        except (OSError, ValueError):
            return False

    def handover(self, owner: str) -> Literal["active", "retired"] | None:
        """Advance the v4 handshake synchronously, verifying each independent reload.

        The retirement marker is rejected by the unchanged 0.30.0 loader. During
        rollback the new Observe state remains fenced by that marker until the
        integration has durably confirmed add-on ownership.
        """
        try:
            try:
                marker = RetirementMarker.model_validate_json(
                    self.marker_path.read_text(encoding="utf-8"),
                )
            except ValueError:
                marker = None
            if marker is None:
                if owner != "pending_integration" or not self.known or self.save_failed:
                    return None
                state = self.state
                if (state is None or state.committed_mode != "observe"
                        or state.holds or state.transition is not None):
                    return None
                marker = RetirementMarker(store_id=state.store_id, ownership="retired")
                _durable_write(self.marker_path, marker.model_dump_json())
                if RetirementMarker.model_validate_json(
                    self.marker_path.read_text(encoding="utf-8"),
                ) != marker:
                    raise ValueError("unverified ownership")
                self._pending = None
                self._state = None
            resident = AuthorityState.model_validate_json(
                self.store_path.read_text(encoding="utf-8"),
            )
            original = (resident.store_id == marker.store_id
                        and resident.committed_mode == "observe" and not resident.holds
                        and resident.transition is None)
            if not original and resident != marker.candidate:
                return None
            if owner in ("pending_integration", "integration"):
                if marker.ownership != "retired" or not original:
                    return None
                if self.save_failed:
                    _durable_write(self.marker_path, marker.model_dump_json())
                    if RetirementMarker.model_validate_json(
                        self.marker_path.read_text(encoding="utf-8"),
                    ) != marker:
                        return None
                self.save_failed = False
                return "retired"
            if owner == "pending_addon":
                if marker.ownership == "retired":
                    candidate = AuthorityState(
                        schema_version=1, store_id=uuid4(), committed_mode="observe",
                        transition=None, epoch=1, holds=(), fallback=FallbackState(),
                        readiness_notice=ReadinessNoticeState(),
                        last_changed_at=datetime.now(UTC), requester_kind="system",
                    )
                    marker = RetirementMarker(store_id=marker.store_id,
                                              ownership="pending_addon", candidate=candidate)
                    _durable_write(self.marker_path, marker.model_dump_json())
                    if RetirementMarker.model_validate_json(
                        self.marker_path.read_text(encoding="utf-8"),
                    ) != marker:
                        raise ValueError("unverified ownership")
                if marker.candidate is None:
                    return None
                _durable_write(self.store_path, marker.candidate.model_dump_json())
                if AuthorityState.model_validate_json(
                    self.store_path.read_text(encoding="utf-8"),
                ) != marker.candidate:
                    raise ValueError("unverified ownership")
                self.save_failed = False
                return "active"
            if owner == "addon" and marker.ownership == "pending_addon":
                restored = marker.candidate
                if restored is None or AuthorityState.model_validate_json(
                    self.store_path.read_text(encoding="utf-8"),
                ) != restored:
                    return None
                _durable_write(self.marker_path, _Marker(
                    schema_version=1, store_id=restored.store_id,
                ).model_dump_json())
                if _load(self.store_path, self.marker_path).state != restored:
                    raise ValueError("unverified ownership")
                self._state = restored
                self.save_failed = False
                return "active"
        except (OSError, ValueError):
            self.save_failed = True
        return None

    def confirm_observe(self, requester_kind: RequesterKind) -> None:
        """Explicit unknown-authority recovery: a new identity, never hardware writes."""
        try:
            RetirementMarker.model_validate_json(self.marker_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            pass
        except OSError:
            self.save_failed = True
            raise ValueError("authority unknown") from None
        else:
            raise ValueError("ownership handover required")
        if self.known:
            raise ValueError("authority known; use mode set observe")
        state = AuthorityState(
            schema_version=1, store_id=uuid4(), committed_mode="observe", transition=None,
            epoch=1, holds=(), fallback=FallbackState(), readiness_notice=ReadinessNoticeState(),
            last_changed_at=datetime.now(UTC), requester_kind=requester_kind,
        )
        self._persist_initial(state)

    def save_readiness_notice(self, notified: bool) -> None:
        """Persist only the readiness notice flag, without changing authority."""
        if self._state is None or self.save_failed or not self.known:
            raise ValueError("Cannot save readiness notice without known, durable authority")
        if self._state.readiness_notice.notified == notified:
            return
        self.save(self._state.model_copy(update={
            "readiness_notice": ReadinessNoticeState(notified=notified),
        }))

    def save_holds(self, holds: tuple[HoldRecord, ...]) -> None:
        """Persist before acting; failed saves leave the gate closed.

        Hold progress does not change mode permission or fence already planned
        work, so unlike a mode/fallback transition it keeps the current epoch.
        """
        if self._state is not None and holds == self._state.holds:
            return
        if self._state is None or self.save_failed or not self.known:
            raise ValueError("Cannot save holds without known, durable authority")
        self.save(self._state.model_copy(update={
            "holds": holds, "last_changed_at": datetime.now(UTC),
        }))

    def save_fallback(self, *, active: bool, cause: str | None = None) -> bool:
        """Persist fallback active + its causes with a bumped epoch (#422).

        The daemon's write gate is the only caller: it owns *when* (entry is
        saved before the fallback write is requested; exit only after the
        recovered plan applied and read back) while this owns the state shape.
        Returns whether this call changed the stored state; raises as `save`
        does (leaving `save_failed` set) when the durable write fails.
        """
        if self._state is None or self._state.fallback.active == active:
            return False
        candidate = self._state.model_copy(update={
            "fallback": FallbackState(
                active=active, causes=(cause,) if active else (),
            ),
            "epoch": self._state.epoch + 1,
            "last_changed_at": datetime.now(UTC),
        })
        self.save(candidate)
        return True

    def save(self, state: AuthorityState) -> None:
        # model_copy(update=...) deliberately bypasses pydantic validation, so
        # validate even a model instance before allowing anything onto disk.
        self._pending = state
        try:
            candidate = AuthorityState.model_validate_json(state.model_dump_json())
            current = _load(self.store_path, self.marker_path)
            if current.state is None or current.state.store_id != candidate.store_id:
                raise ValueError("Cannot save unknown or mismatched authority")
            _durable_write(self.store_path, candidate.model_dump_json())
        except (OSError, ValueError):
            self.save_failed = True
            raise
        self._state = candidate
        self.save_failed = False
        self._pending = None
