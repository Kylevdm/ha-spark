"""Add-on HTTP API with separate ingress and integration auth on port 8099.

The companion integration uses a per-boot bearer credential on the isolated
``/integration`` surface, which refuses ingress headers. Ingress retains its
peer and owner-header checks, including for mounted apps. Runs in the daemon's
event loop (see :mod:`ha_spark.energy.scheduler`).

Auth: the ingress listener is not mapped to the host network, but other
containers on the Supervisor's internal network can reach it, so the handlers
do not trust their caller by default. In add-on mode the ingress app is built
with ``ingress_peer=INGRESS_PROXY_IP`` and answers 403 to ingress requests whose
socket peer is not HA's ingress proxy (which authenticates the user);
forwarding headers cannot bypass the peer check. In standalone/dev mode the listener binds to
loopback only. The optional published port serves only the read-only API,
authenticated with a credential for each API client.

Owner routes (including the app shell, ``/api/mode``, ``/api/mode/manual-preview``, ``/api/config``,
``/api/api-clients`` and ``/api/meter-history``) exist only on ingress, never on
the published port or the standalone listener: an agent token must never reach
an owner write (#457).

In configuration repair only the shell assets and mode status, the config read,
``POST /api/config/import`` and health answer; everything else is 503.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, cast, get_args

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictInt, StrictStr, ValidationError

from ha_spark.agent import auth, tools
from ha_spark.agent.api_clients import CLIENT_NAME_PATTERN, ApiClientStore, ApiClientStoreError
from ha_spark.agent.api_gate import ApiClientGate
from ha_spark.agent.exposure import PUBLISHED_ROUTES, allowed, principal_from
from ha_spark.api import site_pairing
from ha_spark.api.activity_view import read_activity
from ha_spark.api.commands import AwareInstant, CommandQueue, CommandResult, FetchRequest, Kind
from ha_spark.api.contract import (
    SUPPORTED_API_VERSIONS,
    AuthorityInputs,
    IntegrationLink,
    SiteSnapshot,
    dispatch_handover,
    link_view,
    major_load_observations,
    plan_summary,
    snapshot_acceptable,
    snapshot_evidence,
    version_refusal,
)
from ha_spark.api.history import (
    add_range_details,
    add_statistics,
    bucket_starts,
    history_payload,
    read_statistics_evidence,
)
from ha_spark.api.manual_deadline import manual_preview
from ha_spark.api.native_apply import snapshot_soc
from ha_spark.api.savings_view import PERIODS, SavingsRange, empty_range, savings_range
from ha_spark.api.site_pairing import load_pairing, save_pairing
from ha_spark.api.snapshot_v4 import parse_snapshot_v4
from ha_spark.api.static_assets import packaged_assets
from ha_spark.api.status_view import SocProjection, status_payload
from ha_spark.api.timeline import household_midnight, timeline_payload
from ha_spark.api.topology_intake import accept_topology, parse_major_loads, parse_supply_guard
from ha_spark.authority import (
    AuthorityStore,
    authority_view,
    load_authority,
    retirement_status,
    rollback_pending,
)
from ha_spark.config import ConfigError, Settings
from ha_spark.daemon_channel import (
    CONFIGURATION_REPAIR,
    DaemonChannel,
    Duration,
    ModeTarget,
    Reply,
    action_lines,
)
from ha_spark.daemon_channel import Request as DaemonRequest
from ha_spark.devices.execution import execution_context
from ha_spark.devices.outcomes import ActionLine, ActionOutcome
from ha_spark.energy import v2l
from ha_spark.energy.activity import ActivityRecorder
from ha_spark.energy.axle_events import AxleEvent, window_evidence
from ha_spark.energy.carbon import carbon_payload
from ha_spark.energy.context import ContextStore, read_context
from ha_spark.energy.db_path import table_present
from ha_spark.energy.derived_base_load import ComponentSpec
from ha_spark.energy.energy_ledger import (
    EnergyLedger,
    LedgerSlot,
    _configured_components,
    missing_ledger_components,
)
from ha_spark.energy.fact_input import FactInputError, save_fact
from ha_spark.energy.forecast import learned_away_factor, load_timezone
from ha_spark.energy.ledger_repair import claim_repair, last_repair, run_ledger_repair
from ha_spark.energy.meter_pull import (
    MeterPullOutcome,
    meter_history_configured,
    pull_meter_history,
    read_meter_history,
)
from ha_spark.energy.models import ChargePlan, ExportIntent
from ha_spark.energy.plan_run import StoredPlanRun
from ha_spark.energy.publish import plan_to_payload
from ha_spark.energy.readiness_measurements import HALF_HOUR
from ha_spark.energy.slot_measurements import day_bounds, slot_start
from ha_spark.energy.soc_integrity import SocMeasurement, SocStatus
from ha_spark.energy.solar_forecasts import recorded_solar
from ha_spark.energy.solar_measured import MeasuredSolar
from ha_spark.energy.solar_source import (
    ParsedSolarForecast,
    load_solar_source_kind,
    parse_native_forecast,
    save_solar_source_kind,
)
from ha_spark.energy.stats import Resolution, range_bounds, summarise
from ha_spark.energy.topology_record import TOPOLOGY_SAVE_FAILED, for_site, load_topology_record
from ha_spark.ha.rest import HomeAssistantRest
from ha_spark.integration_discovery import IntegrationDiscovery
from ha_spark.logging import get_logger
from ha_spark.mode_preconditions import entry_preconditions
from ha_spark.settings_service import OPTIONS_PATH as OPTIONS_PATH
from ha_spark.settings_service import RepairTokenConflict, RevisionConflict, SettingsService

log = get_logger(__name__)

# Add-on ingress serves on this fixed internal port (must match config.yaml
# `ingress_port`). Not mapped to the host network, but other containers on the
# Supervisor network can reach it, hence the peer check (see _PeerGate).
INGRESS_PORT = 8099
# The Supervisor's ingress proxy address on the internal hassio network. HA's
# add-on docs: "Only connections from 172.30.32.2 must be allowed."
INGRESS_PROXY_IP = "172.30.32.2"
# Optional read-only API port, mapped to the host when the owner opts in.
AGENT_PORT = 8098
STATE_ATTR = "ha_spark_state"


# Above one 60 s daemon tick, below HA's ingress proxy timeout.
_MODE_REPLY_TIMEOUT_S = 90
# Typed replan outcome (#639): a closed set of fixed reason constants. The
# route never copies reply text, line text or exception text into a reason.
_REPLAN_REFUSED_REASON = "a device action was refused"
_REPLAN_OBSERVE_REASON = "the run executed in observe"
_REPLAN_NOT_APPLIED_REASON = "not every plan line was read back as applied"
_PAGE_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; connect-src 'self'; "
        "frame-ancestors 'self'; object-src 'none'; base-uri 'none'; form-action 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


class ModeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: ModeTarget
    expected_epoch: int | None = Field(ge=1, strict=True)
    duration: Duration = "one_hour"
    keep_protection: bool = Field(default=True, strict=True)
    expected_deadline: AwareInstant | None = None


class ExportSuperviseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event: str | None = Field(default=None, max_length=256)
    ratings_w: dict[str, float]


class ExportEndBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    supervision_id: str = Field(min_length=1, max_length=128)


class ConfigBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(strict=True, ge=1)
    changes: dict[str, Any]


class ImportBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # The revision, or in configuration repair the repair token.
    expected: StrictInt | StrictStr = Field(union_mode="left_to_right")
    document: dict[str, Any]


# The routes configuration repair serves (method, path); everything else is 503.
_REPAIR_ROUTES = frozenset({
    ("GET", "/api/mode"), ("GET", "/api/config"),
    ("POST", "/api/config/import"), ("GET", "/api/health"),
})


_SavingsCacheKey = tuple[
    datetime, tuple[datetime, datetime | None] | None, str, str, dict[str, ComponentSpec],
]


class AppState:
    """Daemon/API state; settings operations delegate to the settings service.

    Intake lock: pairing, topology acceptance and ownership handover never
    interleave a replace.
    """

    def __init__(
        self,
        settings: Settings,
        options_path: Path,
        settings_service: SettingsService | None = None,
        plan: ChargePlan | None = None,
        plan_at: datetime | None = None,
        executor: DaemonChannel | None = None,
    ) -> None:
        self.settings_service = settings_service or SettingsService(options_path, settings=settings)
        self.plan = plan
        self.plan_run: StoredPlanRun | None = None
        self.plan_at = plan_at
        self.executor = executor
        self.activity: ActivityRecorder | None = None
        self.intake_lock = asyncio.Lock()
        self.savings_lock = asyncio.Lock()
        self.savings_cache: tuple[_SavingsCacheKey, bytes] | None = None
        self.refused_site: str | None = None
        self.integration_link = IntegrationLink(
            None, None, False, ParsedSolarForecast(load_solar_source_kind(settings)),
            topology=for_site(load_topology_record(settings), load_pairing(settings)[0]),
        )
        self.commands = CommandQueue("")
        self.loop_tick: datetime | None = None
        self.soc_observation_ok: bool = False
        # #854: display-only projections for the ingress status route, set where
        # the boolean above is set; never read by a planner, gate or write path.
        self.soc_projection: SocProjection | None = None
        # The last accepted heartbeat's guard verdict; False on add-on-owned
        # sites and before any heartbeat.
        self.guard_limited: bool = False
        # The running owner repair job, held so it is never garbage-collected.
        self.statistics_repair_task: asyncio.Task[None] | None = None
        self.meter_pull_task: asyncio.Task[MeterPullOutcome] | None = None
        self.meter_last_press: tuple[datetime, MeterPullOutcome] | None = None
        # Ids of export transitions already notified (or knowingly left unsent).
        self.acknowledged_exports: set[str] = set()
        if executor is not None:
            executor.pair_replace = self.replace_pairing
            executor.native_request = self.native_request
            executor.native_status = self.native_status

    def start_meter_pull(self, settings: Settings, now: datetime, *, pressed: bool) -> bool:
        """Claim the same task slot for the scheduler and ingress, without yielding."""
        if self.meter_pull_task is not None and not self.meter_pull_task.done():
            return False
        task = asyncio.create_task(pull_meter_history(settings, now, pressed=pressed))
        self.meter_pull_task = task
        if pressed:
            def record_press(done: asyncio.Task[MeterPullOutcome]) -> None:
                if not done.cancelled():
                    self.meter_last_press = (now, done.result())

            task.add_done_callback(record_press)
        return True

    async def replace_pairing(
        self, from_site: str, to_site: str,
    ) -> site_pairing.ReplaceReason | None:
        """Owner-only daemon operation; pairing never changes authority or limits."""
        async with self.intake_lock:
            refusal = site_pairing.replacement_refusal(self.settings, from_site, to_site)
            if refusal is not None:
                return refusal
            link = self.integration_link
            if (link.v4 is not None and link.v4.owner in ("pending_integration", "pending_addon")
                    or rollback_pending(self.settings)):
                return "handshake_pending"
            view = self.native_status()
            if view is None:
                loaded = load_authority(self.settings)
                view = authority_view(loaded.state, known=loaded.status == "known")
            if view["transition"] is not None:
                return "transition_pending"
            if view["mode"] not in ("observe", "authority_unknown"):
                return "mode_not_observe"
            refusal = site_pairing.replace_pairing(self.settings, from_site, to_site)
            # A failure after the commit point can leave the new pairing trusted on disk:
            # intake then follows the disk, never the old site's link or revision floor.
            if refusal is not None and load_pairing(self.settings) != (to_site, True):
                return refusal
            # The new pairing is committed: an earlier refusal no longer applies.
            self.refused_site = None
            # Replacing back to the site the record is bound to restores that site's floor.
            topology = load_topology_record(self.settings)
            if topology.site_id != to_site:
                topology = replace(link.topology, revision=None)
            self.integration_link = IntegrationLink(
                None, None, False, ParsedSolarForecast(load_solar_source_kind(self.settings)),
                topology=topology,
            )
            return refusal

    def manual_preview(self, duration: Duration) -> dict[str, str | None] | None:
        if self.native_status() is None:
            return None
        return manual_preview(self.integration_link, duration, _heartbeat_now())

    def native_status(self) -> dict[str, Any] | None:
        link = self.integration_link
        if link.v4 is None or link.v4.owner != "integration":
            return None
        # The mode page and health read the add-on view's keys; the integration
        # checks entry preconditions itself when it runs the request.
        unchecked = {"passed": False, "reasons": ["checked by the integration when requested"]}
        base: dict[str, Any] = {
            "authority_owner": "integration", "save_failed": False, "transition": None,
            "failing_actions": [], "holds": [], "last_changed_at": None, "requester_kind": None,
            "preconditions": {target: dict(unchecked)
                              for target in ("observe", "protect", "optimise")},
            "planned_export": self._planned_export_view(),
            "supervisions": [],
        }
        authority = link.v4.authority
        if (authority is None or link.received_at is None or link.skew
                or (_heartbeat_now() - link.received_at).total_seconds() > 90):
            return {**base, "mode": "authority_unknown", "epoch": None}
        view = {**base, **authority.model_dump(mode="json")}
        view["save_failed"] = authority.store_state == "save_failed"
        view["holds"] = [hold.model_dump(mode="json") for hold in link.v4.holds]
        if authority.transition is not None:
            view["failing_actions"] = list(authority.transition.failing_actions)
        if authority.store_state != "ok":
            view["mode"] = "authority_unknown"
        else:
            view["supervisions"] = [
                {"inverter_id": entry.inverter_id, "id": supervision.id,
                 "event": supervision.event.model_dump(mode="json", include={
                     "direction", "start", "end",
                 }),
                 "ends_at": supervision.ends_at.isoformat(),
                 "provenance": supervision.provenance}
                for entry in link.v4.export
                if (supervision := entry.supervision) is not None
            ]
        view["command_results"] = [r.model_dump(mode="json")
                                   for r in self.commands.results.values()]
        return view

    def _planned_export(self) -> tuple[ExportIntent, str] | None:
        """The current plan's export intent, or None when there is none."""
        plan = self.plan
        intent = plan.charge_intent if plan is not None else None
        export = intent.export if intent is not None else None
        if export is None:
            return None
        direction, start, end = export.event_identity
        identity = (f"{direction}|{start.astimezone(UTC).isoformat()}|"
                    f"{end.astimezone(UTC).isoformat()}")
        return export, identity

    def _planned_export_view(self) -> dict[str, Any] | None:
        planned = self._planned_export()
        if planned is None:
            return None
        export, identity = planned
        _direction, start, end = export.event_identity
        devices = self.integration_link.v4.devices if self.integration_link.v4 else ()
        return {"id": identity, "start": start.astimezone(UTC).isoformat(),
                "end": end.astimezone(UTC).isoformat(),
                "inverters": [d.id for d in devices if d.transport == "native"]}

    def export_notice_context(self, event_id: str) -> tuple[float | None, float | None]:
        """The add-on's own planned figures for this identity, else unknown."""
        planned = self._planned_export()
        if planned is None or planned[1] != event_id:
            return None, None
        export, _identity = planned
        return export.planned_export_kw, export.dno_export_limit_kw

    def export_acks(self) -> list[str]:
        """Acknowledge only ids still offered by the latest accepted snapshot."""
        link = self.integration_link
        if link.v4 is None:
            return []
        present = dict.fromkeys(row.id for entry in link.v4.export
                                for row in entry.transitions)
        return [row_id for row_id in present
                if row_id in self.acknowledged_exports][:512]

    async def native_request(self, request: DaemonRequest, user: str | None) -> Reply | None:
        view = self.native_status()
        if view is None:
            return None
        if view["mode"] == "authority_unknown":
            return Reply(error="authority_unknown")
        payload: dict[str, JsonValue] = {
            "requester_kind": "ingress" if user is not None else "cli", "user_id": user,
        }
        kind: Kind = "sync_clock"
        if request.op == "mode":
            if request.expected_epoch is None:
                return Reply(error="stale_epoch")
            kind = "manual" if request.target in ("manual", "resume") else "transition"
            payload.update(target=request.target, expected_epoch=request.expected_epoch)
            if kind == "manual":
                payload.update(duration=request.duration, keep_protection=request.keep_protection)
            if request.target == "manual":
                snapshot = self.integration_link.snapshot
                if snapshot is not None and snapshot.api_version >= 8:
                    if request.expected_deadline is not None:
                        payload["expected_deadline"] = request.expected_deadline.isoformat()
                elif request.duration == "until_tomorrow":
                    # Below 8 the integration can't check the deadline, and rejects the field.
                    return Reply(error="integration_update_required",
                                 text="update the ha-spark integration to use until tomorrow")
        elif request.op == "supervise_export":
            planned = self._planned_export()
            if planned is None or not request.ratings_w:
                return Reply(error="invalid_intent")
            export, identity = planned
            if request.event is not None and request.event != identity:
                return Reply(error="invalid_intent")
            direction, start, end = export.event_identity
            kind = "supervise_export"
            payload["event"] = {"direction": direction,
                                "start": start.astimezone(UTC).isoformat(),
                                "end": end.astimezone(UTC).isoformat()}
            payload["ratings_w"] = cast(JsonValue, request.ratings_w)
        elif request.op == "end_supervision":
            if request.supervision_id is None:
                return Reply(error="invalid_intent")
            kind = "end_supervision"
            payload.update(supervision_id=request.supervision_id)
        try:
            command = self.commands.enqueue(
                epoch=view["epoch"], kind=kind, payload=payload,
            )
        except ValueError:
            return Reply(error="not_available")
        try:
            async with asyncio.timeout(10):
                # The nudge has no command data and grants no permission.
                async with HomeAssistantRest(self.settings.ha_rest_url, self.settings.auth_token,
                                             timeout=1) as rest:
                    try:
                        await rest.call_service("ha_spark", "commands_pending")
                    except Exception:
                        pass
                result = await self.commands.wait(command.sequence)
        except TimeoutError:
            result = None
        if result is None:
            return Reply(error="pending", text="request queued; reload the mode status")
        if result.outcome not in ("applied", "unchanged"):
            return Reply(error=result.reason or result.outcome, reasons=list(result.reasons))
        reply = Reply(authority={**(self.native_status() or view),
                                 "command_result": result.model_dump(mode="json")})
        if kind == "sync_clock" and result.outcome == "applied":
            reply.synced = True
            reply.lines = action_lines([
                ActionLine("Native inverter clocks synced and verified", ActionOutcome.VERIFIED),
            ])
        return reply

    def integration_link_view(self, *, for_socket: bool = False) -> dict[str, object]:
        """Read the current link without affecting authority or planning."""
        now = datetime.now(UTC)
        measurement = (
            SocMeasurement(SocStatus.UNAVAILABLE, now)
            if self.settings_service.repair is not None
            else snapshot_soc(self.integration_link, now, self.settings)
        )
        try:
            timezone = self.settings.timezone
        except RuntimeError:
            # Configuration repair has only the bootstrap snapshot loaded.
            timezone = self.settings_service.bootstrap.timezone
        view = {**link_view(self.integration_link, now, timezone=timezone),
                "refused_site_id": self.refused_site,
                "native_soc_status": measurement.status.value,
                "native_soc_pct": measurement.value,
                "native_soc_age_s": (
                    int(measurement.age_s) if measurement.age_s is not None else None
                )}
        # Health reads the source entities itself. Keep their ids off HTTP diagnostics.
        if for_socket and retirement_status(self.settings) is not None:
            evidence = snapshot_evidence(self.integration_link, now)
            view["evidence_options"] = evidence.model_dump(mode="json") if evidence else None
            view["dispatch_handover"] = dispatch_handover(self.integration_link)
        return view

    @property
    def settings(self) -> Settings:
        return self.settings_service.settings

    @settings.setter
    def settings(self, settings: Settings) -> None:
        # Compatibility for tests; production publishes only through save.
        self.settings_service.settings = settings

    def set_plan(self, plan: ChargePlan, plan_run: StoredPlanRun | None = None) -> None:
        """Record the latest computed plan (called by the daemon each run).

        ``plan_run`` is the run the plan came from, kept for view-only readers
        (#496); plans from no run (synthetic startup or fallback plans, test
        fakes) store none, which later readers treat as "no timeline".
        """
        self.plan = plan
        self.plan_run = plan_run
        self.plan_at = datetime.now(UTC)

    def agent_mode(self) -> str:
        """Read the confirmed authority view, not the retired local mode."""
        v4 = self.integration_link.v4
        if (self.executor is None
                or (v4 is not None and v4.owner in ("pending_integration", "pending_addon"))
                or rollback_pending(self.settings)
                or (v4 is not None and v4.owner == "integration"
                    and retirement_status(self.settings) != "retired")):
            return "authority_unknown"
        view = self.executor.authority_status()
        mode = view.get("mode")
        if not view.get("save_failed") and isinstance(mode, str):
            return mode if mode in ("observe", "protect", "optimise") else "authority_unknown"
        return "authority_unknown"

    def current_options(self) -> dict[str, Any]:
        return self.settings_service.read_view()

    def apply_options(
        self, updates: dict[str, Any], expected_revision: int, actor: str,
    ) -> dict[str, Any]:
        return self.settings_service.save(updates, expected_revision, actor)


def _owner_request(request: Request, kind: str) -> str | JSONResponse:
    """The validated ingress user id, or the refusal: owner, request kind, then media type."""
    user = request.headers.get("X-Remote-User-Id", "")
    if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", user) is None:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    if request.headers.get("X-HA-Spark-Request") != kind:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    content_type = request.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        return JSONResponse({"error": "application/json required"}, status_code=415)
    return user


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt is not None else None


def _replan_outcome(reply: Reply) -> tuple[str, str | None]:
    """Steps 5-8 of the typed replan outcome (#639); error replies were answered above.

    Never "applied" without at least one line, every line verified, and the run
    not in Observe; never on a joined request (that is "combined").
    """
    if reply.operating_mode == "observe":
        # Whatever the lines say: Observe computes and writes nothing.
        return "computed_only", _REPLAN_OBSERVE_REASON
    verified = (ActionOutcome.VERIFIED, ActionOutcome.UNCHANGED_VERIFIED)
    applied = bool(reply.lines) and all(line.outcome in verified for line in reply.lines)
    if reply.joined:
        # One run, one shared reply, never a resubmit: the shared verdict is
        # the detail, carried as a fixed reason code.
        return "combined", "applied" if applied else "not_applied"
    if applied:
        return "applied", None
    return "not_applied", _REPLAN_NOT_APPLIED_REASON


def _state_of(request: Request) -> AppState:
    state: AppState = getattr(request.app.state, STATE_ATTR)
    return state


async def _request_replan(st: AppState, user: str) -> tuple[int, dict[str, Any]]:
    if st.executor is None:
        return 503, {"error": "no daemon executor"}
    try:
        # The channel logs the request under the validated user id only.
        reply = await asyncio.wait_for(
            st.executor.submit("replan", ingress_user=user),
            timeout=_MODE_REPLY_TIMEOUT_S,
        )
    except TimeoutError:
        return 504, {
            "error": "pending", "detail": "request queued; reload the plan", "outcome": "pending",
        }
    except Exception:  # noqa: BLE001 - fixed text; never the exception's own
        log.warning("Replan request failed")
        return 500, {"error": "replan failed"}
    if reply.error:
        if reply.error in ("daemon stopped", "daemon request queue full", CONFIGURATION_REPAIR):
            return 503, {"error": reply.error}
        if reply.error == "device action refused":
            # A refused line is never "applied"; fixed text only.
            return 500, {
                "error": "replan failed", "outcome": "not_applied",
                "reason": _REPLAN_REFUSED_REASON,
            }
        # Never pass through unrecognised daemon error text.
        return 500, {"error": "replan failed"}
    outcome, reason = _replan_outcome(reply)
    return 200, {
        "generated_at": _iso(st.plan_at),
        "lines": [line.text for line in reply.lines],
        "outcome": outcome,
        "reason": reason,
    }


_FACT_PATHS = frozenset(("/api/facts", "/api/facts/remove"))
_FACT_HEADERS = {"Cache-Control": "no-store"}


def _facts_response(payload: dict[str, Any], status: int = 200) -> JSONResponse:
    return JSONResponse(payload, status_code=status, headers=_FACT_HEADERS)


_API_CLIENT_PATHS = frozenset(("/api/api-clients", "/api/api-clients/revoke"))
_API_CLIENT_HEADERS = {"Cache-Control": "no-store"}
_API_CLIENT_UNAVAILABLE = "API clients unavailable"
_INVALID_CLIENT_NAME = "invalid client name"
_UNKNOWN_CLIENT = "unknown API client"
_DUPLICATE_CLIENT = "client name already exists"


def _table_genuinely_missing(path: str) -> bool:
    """Whether a false ``table_present`` really means no data, not a broken path (#903).

    ``db_exists`` counts a parent that is a regular file as missing, so the
    remove and revoke routes must not answer 404 for it. Other I/O errors
    propagate, so the caller reports the store as unavailable.
    """
    try:
        os.stat(path)
    except FileNotFoundError:
        return True
    except NotADirectoryError:
        return False
    return True


_METER_HISTORY_PATHS = frozenset(("/api/meter-history", "/api/meter-history/pull"))
_METER_HISTORY_HEADERS = {"Cache-Control": "no-store"}
_MANUAL_PREVIEW_PATH = "/api/mode/manual-preview"
_MANUAL_PREVIEW_HEADERS = {"Cache-Control": "no-store"}
# The one shared definition of the no-store paths (#910): every HTTP reply the
# ingress app produces for one of these paths carries the header, whichever
# layer produced it (handler, gate or router).
_NO_STORE_PATHS = (
    _FACT_PATHS | _API_CLIENT_PATHS | _METER_HISTORY_PATHS | frozenset((_MANUAL_PREVIEW_PATH,))
)
_NO_STORE_HEADERS = _FACT_HEADERS  # identical to every family's headers above


def _no_store(path: str) -> bool:
    """Whether a reply on ``path`` must carry no-store.

    A single trailing newline is ignored, because the router's ``$``-anchored
    route patterns still match it.
    """
    return path.removesuffix("\n") in _NO_STORE_PATHS


def _api_client_response(payload: dict[str, Any], status: int = 200) -> JSONResponse:
    return JSONResponse(payload, status_code=status, headers=_API_CLIENT_HEADERS)


async def _api_client_name(request: Request) -> str | JSONResponse:
    user = _owner_request(request, "api_clients")
    if isinstance(user, JSONResponse):
        user.headers.update(_API_CLIENT_HEADERS)
        return user
    try:
        # Keep object pairs so duplicate name keys cannot hide an extra field.
        body = json.loads(await request.body(), object_pairs_hook=tuple)
    except (ValueError, RecursionError):
        body = None
    except Exception:  # noqa: BLE001 - never log input
        return _api_client_response({"error": _API_CLIENT_UNAVAILABLE}, 503)
    if isinstance(body, tuple) and len(body) == 1 and body[0][0] == "name":
        name = body[0][1]
        if isinstance(name, str) and re.fullmatch(CLIENT_NAME_PATTERN, name):
            return name
    return _api_client_response({"error": _INVALID_CLIENT_NAME}, 400)


def _finite_factor(value: float) -> float | None:
    return value if math.isfinite(value) else None


def _ingress_hold(hold: dict[str, Any]) -> dict[str, Any]:
    """The hold facts the Mode screen reads; never a device entity id (#863)."""
    return {field: hold.get(field) for field in ("cause", "trusted_end", "confirmed", "device_id")}


def _ingress_authority_view(view: dict[str, Any]) -> dict[str, Any]:
    """Copy an authority view for an HTTP response, holds without entity ids (#863).

    Releasing a hold still needs its stored ``power_switch``, so internal
    readers keep the full view; only ingress payloads are projected, copied,
    never mutated. A hold state that is not a list stays exactly as it was:
    the Mode screen says "Hold state is unknown" for it, never "no holds".
    """
    holds = view.get("holds")
    if isinstance(holds, list):
        return {**view, "holds": [
            _ingress_hold(hold) if isinstance(hold, dict) else hold for hold in holds
        ]}
    return dict(view)


def _authority_status_view(st: AppState) -> dict[str, Any]:
    """The authority facts /api/health and /api/status share; read-only, ingress-shaped."""
    if st.executor is not None:
        return _ingress_authority_view(st.executor.authority_status())
    repair = st.settings_service.repair
    loaded = load_authority(st.settings if repair is None else st.settings_service.bootstrap)
    return _ingress_authority_view(
        authority_view(loaded.state, known=loaded.status == "known"))


def _register_agent_reads(app: FastAPI, state: AppState) -> None:
    """Register only the read set on the published listener."""

    async def read_gate(request: Request) -> None:
        if not allowed(state, principal_from(request.scope), "read"):
            raise HTTPException(status_code=404)

    dependencies = [Depends(read_gate)]

    @app.get("/agent/plan", dependencies=dependencies)
    async def plan() -> tools.PlanSnapshotResult:
        return tools.get_plan(
            state.settings, state.plan, state.plan_run, state.plan_at, state.agent_mode(),
        )

    @app.get("/agent/state", dependencies=dependencies)
    async def state_() -> tools.StateResult:
        return tools.get_state(state.settings, state.plan_run, state.plan_at, state.agent_mode())

    @app.get("/agent/forecast", dependencies=dependencies)
    async def forecast() -> tools.ForecastResult:
        return tools.get_forecast(state.plan_run, state.plan_at)

    @app.get("/agent/predictions", dependencies=dependencies)
    async def predictions() -> tools.PredictionsResult:
        return await tools.get_predictions(state.settings)

    @app.get("/agent/statistics", dependencies=dependencies)
    async def statistics(range: str, at: str | None = None) -> tools.StatisticsResult:
        try:
            return await tools.get_statistics(state.settings, range, at)
        except tools.StatisticsInputError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        except tools.StatisticsUnavailable:
            raise HTTPException(status_code=503, detail="statistics unavailable") from None

    @app.get("/agent/context", dependencies=dependencies)
    async def context() -> tools.ContextResult:
        return await tools.get_context(state.settings)


def _published_app(state: AppState, store: ApiClientStore) -> FastAPI:
    from ha_spark.agent.mcp_server import build_mcp

    # The mount's lifespan is not run automatically; adopt its session manager.
    mcp_app = build_mcp(state).streamable_http_app()
    app = FastAPI(title="ha-spark", docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=mcp_app.router.lifespan_context)
    _register_agent_reads(app, state)
    app.mount("/mcp", mcp_app)

    @app.get("/openapi.json", include_in_schema=False)
    async def openapi_schema() -> dict[str, Any]:
        # Every admitted principal has the same read level; the schema is static.
        return app.openapi()

    routes = frozenset(
        (method, route.path) for route in app.routes if isinstance(route, APIRoute)
        for method in route.methods or ()
    )
    if routes != PUBLISHED_ROUTES:
        raise RuntimeError("published API routes differ from the read-only allowlist")
    app.add_middleware(_RepairGate, state=state, ui_paths=set())
    app.add_middleware(ApiClientGate, state=state, store=store, routes=PUBLISHED_ROUTES)
    return app


def build_app(
    state: AppState,
    *,
    api_clients: ApiClientStore | None = None,
    ingress_peer: str | None = None,
    integration: IntegrationDiscovery | None = None,
    measured_solar: MeasuredSolar | None = None,
) -> FastAPI:
    """Build the FastAPI app with the API routes bound to ``state``.

    ``api_clients`` selects the isolated published listener. ``ingress_peer``
    restricts ingress to its socket peer, and ``integration`` isolates its
    heartbeat namespace behind the integration's per-boot bearer.
    """
    if integration is not None and (
        api_clients is not None or ingress_peer is None
        or state.settings_service.bootstrap.is_standalone
    ):
        raise ValueError("Integration requires the add-on ingress listener")
    if api_clients is not None:
        if ingress_peer is not None:
            raise ValueError("Published API and ingress require separate listeners")
        return _published_app(state, api_clients)

    app = FastAPI(title="ha-spark", docs_url=None, redoc_url=None, openapi_url=None)
    setattr(app.state, STATE_ATTR, state)
    ingress = ingress_peer is not None
    app.state.ingress = ingress
    if ingress:
        # A slash redirect would answer a UI path without the page headers.
        app.router.redirect_slashes = False
    solar_reader = measured_solar if measured_solar is not None else MeasuredSolar()
    assets = packaged_assets() if ingress else {}
    ui_paths = {"/", *(f"/static/{name}" for name in assets)} if ingress else set()
    if ingress:
        # Innermost, so the gates run first; it sees the router's replies, the
        # wrong-method 405 included, and only adds a missing header (#910).
        app.add_middleware(_NoStoreHeaders)
    # Added first so the ingress peer check runs before it.
    app.add_middleware(_RepairGate, state=state, ui_paths=ui_paths)
    if ingress_peer is not None:
        app.add_middleware(_PeerGate, peer=ingress_peer)
    if integration is not None:
        if state.commands.session_id != integration.session_id:
            state.commands = CommandQueue(integration.session_id)
        app.add_middleware(_IntegrationGate, state=state, integration=integration)

    @app.get("/openapi.json", include_in_schema=False)
    async def openapi_schema() -> dict[str, Any]:
        return app.openapi()

    if ingress:
        def register_asset(path: str, name: str, content: bytes) -> None:
            media_type = {
                ".html": "text/html", ".js": "text/javascript", ".css": "text/css",
            }.get(Path(name).suffix, "text/plain")

            async def asset() -> Response:
                return Response(content, media_type=media_type, headers=_PAGE_HEADERS)

            app.add_api_route(path, asset, methods=["GET"], include_in_schema=False)

        register_asset("/", "index.html", assets["index.html"])
        for name, content in assets.items():
            register_asset(f"/static/{name}", name, content)

        @app.get("/api/carbon")
        async def get_carbon(request: Request) -> JSONResponse:
            settings = _state_of(request).settings
            return JSONResponse(await carbon_payload(
                settings.db_path, settings.carbon_region, datetime.now(UTC),
            ), headers={"Cache-Control": "no-store"})

        @app.get("/api/status")
        async def get_status(request: Request) -> JSONResponse:
            """The Home screen's read-only status projection (#854).

            In-memory state only: no store is opened, nothing is written and no
            request reaches a device, the authority store, settings or facts.
            """
            st = _state_of(request)
            now = datetime.now(UTC)
            authority = _authority_status_view(st)
            if st.executor is not None:
                inputs = st.executor.authority_inputs()
            else:
                loaded = load_authority(st.settings)
                inputs = AuthorityInputs(loaded.state, loaded.status == "known", False)
            holds = inputs.state.holds if inputs.state is not None else ()
            link = st.integration_link_view()
            if link.get("native_soc_status") != SocStatus.OK.value:
                # Unlike /api/health, the Home payload never carries an untrusted
                # SoC figure: the value is masked before serialisation (#854).
                link = {**link, "native_soc_pct": None}
            payload = status_payload(
                plan=st.plan, plan_at=st.plan_at, soc_observation_ok=st.soc_observation_ok,
                soc=st.soc_projection, link=link, authority=authority,
                now=now, timezone=st.settings.timezone, holds=holds,
                guard_limited=st.guard_limited, min_soc=st.settings.min_soc,
            )
            return JSONResponse(payload, headers={"Cache-Control": "no-store"})

        @app.get("/api/savings")
        async def get_savings(request: Request) -> Response:
            """Read only the measured ledger and its Axle evidence for Home."""
            st = _state_of(request)
            settings = st.settings
            headers = {"Cache-Control": "no-store"}
            try:
                now = datetime.now(UTC)
                repair = await last_repair(settings.db_path)
                # Invalidate on both claim and completion, even within one half-hour.
                repair_key = (repair.started_at, repair.finished_at) if repair is not None else None
                key = (slot_start(now), repair_key, settings.db_path, settings.timezone,
                       _configured_components(settings))

                def cached_response() -> Response | None:
                    cached = st.savings_cache
                    if cached is not None and cached[0] == key:
                        return Response(cached[1], media_type="application/json", headers=headers)
                    return None

                if (cached := cached_response()) is not None:
                    return cached
                async with st.savings_lock:
                    if (cached := cached_response()) is not None:
                        return cached
                    if await asyncio.to_thread(
                        table_present, settings.db_path, "energy_ledger_slots",
                    ):
                        ledger = EnergyLedger(settings.db_path)
                        tz = load_timezone(settings.timezone)
                        today = now.astimezone(tz).date()
                        ranges: list[SavingsRange] = []
                        for period in PERIODS:
                            if period == "all":
                                first = await ledger.first_slot()
                                if first is None:
                                    ranges.append(empty_range(period))
                                    continue
                                if first.utcoffset() is None:
                                    raise ValueError("naive ledger instant")
                                start, end = first, now
                            else:
                                start, stop = range_bounds(period, today, tz)
                                end = min(stop, now)
                            # The previous half-hour can price a Happy Hour spanning the start.
                            rows = await ledger.slots(start - HALF_HOUR, end)
                            events, event_rows = await window_evidence(settings.db_path, start, end)
                            ranges.append(await asyncio.to_thread(
                                savings_range, period, rows, start, end, tz, events, event_rows,
                            ))
                        response = JSONResponse({
                            "ranges": ranges, "ledger": "ok",
                            "missing_components": await missing_ledger_components(settings, now),
                        }, headers=headers)
                        st.savings_cache = key, bytes(response.body)
                        return response
            except Exception:  # noqa: BLE001 - fail closed without exposing stored evidence
                pass
            log.warning("Savings read failed")
            return JSONResponse({
                "ranges": [empty_range(period) for period in PERIODS], "ledger": "unavailable",
                "missing_components": [],
            }, headers=headers)

        @app.get("/api/mode")
        async def get_mode(request: Request) -> JSONResponse:
            st = _state_of(request)
            if st.executor is None:
                return JSONResponse({"error": "no daemon executor"}, status_code=503)
            if st.settings_service.repair is not None:
                # The stored authority, read only; no settings to check entry against.
                return JSONResponse(
                    _ingress_authority_view(st.executor.authority_status()),
                    headers={"Cache-Control": "no-store"},
                )
            if st.native_status() is not None:
                return JSONResponse(
                    _ingress_authority_view(st.executor.authority_status()),
                    headers={"Cache-Control": "no-store"})
            preconditions = await entry_preconditions(st.settings)
            # Snapshot after the diagnostic reads; preconditions never grant authority.
            view = _ingress_authority_view(st.executor.authority_status())
            view["preconditions"] = preconditions
            return JSONResponse(view, headers={"Cache-Control": "no-store"})

        @app.get(_MANUAL_PREVIEW_PATH)
        async def get_manual_preview(request: Request) -> JSONResponse:
            st = _state_of(request)
            headers = _MANUAL_PREVIEW_HEADERS
            if st.executor is None:
                return JSONResponse(
                    {"error": "no daemon executor"}, status_code=503, headers=headers,
                )
            values = request.query_params.getlist("duration")
            if len(values) != 1 or values[0] not in get_args(Duration):
                return JSONResponse({"error": "invalid duration"}, status_code=400, headers=headers)
            preview = st.manual_preview(cast(Duration, values[0]))
            if preview is None:
                return JSONResponse({
                    "error": "manual control is only available when the integration owns the site",
                }, status_code=400, headers=headers)
            return JSONResponse(preview, headers=headers)

        @app.post("/api/mode")
        async def post_mode(request: Request) -> JSONResponse:
            user = _owner_request(request, "mode")
            if isinstance(user, JSONResponse):
                return user
            try:
                body = ModeBody.model_validate(await request.json())
            except (ValueError, ValidationError):
                return JSONResponse({"error": "invalid mode request"}, status_code=400)
            st = _state_of(request)
            if body.target in ("manual", "resume") and st.native_status() is None:
                return JSONResponse({"error": "invalid mode request"}, status_code=400)
            executor = st.executor
            if executor is None:
                return JSONResponse({"error": "no daemon executor"}, status_code=503)
            try:
                # Keep the legacy request signature and tick-sized timeout unchanged.
                if body.target in ("manual", "resume"):
                    submitted = executor.submit_mode(
                        body.target, body.expected_epoch, ingress_user=user,
                        duration=body.duration, keep_protection=body.keep_protection,
                        expected_deadline=body.expected_deadline,
                    )
                else:
                    submitted = executor.submit_mode(
                        body.target, body.expected_epoch, ingress_user=user,
                    )
                reply = await asyncio.wait_for(submitted, timeout=_MODE_REPLY_TIMEOUT_S)
            except TimeoutError:
                return JSONResponse(
                    {"error": "pending", "detail": "request queued; reload the mode status"},
                    status_code=504,
                )
            if reply.error:
                status = (504 if reply.error == "pending" else 409 if reply.error in (
                    "stale_epoch", "stale_authority", "transition_in_progress",
                    "deadline_changed") else 400)
                return JSONResponse(
                    {"error": reply.error, "detail": reply.text, "reasons": reply.reasons},
                    status_code=status,
                )
            return JSONResponse(_ingress_authority_view(reply.authority or {}))

        async def _submit_export(request: Request, body: object) -> JSONResponse:
            user = _owner_request(request, "export")
            if isinstance(user, JSONResponse):
                return user
            st = _state_of(request)
            executor = st.executor
            if executor is None:
                return JSONResponse({"error": "no daemon executor"}, status_code=503)
            try:
                if isinstance(body, ExportSuperviseBody):
                    submitted = executor.submit_export(
                        body.event, body.ratings_w, ingress_user=user)
                else:
                    assert isinstance(body, ExportEndBody)
                    submitted = executor.submit_end_supervision(
                        body.supervision_id, ingress_user=user)
                reply = await asyncio.wait_for(submitted, timeout=_MODE_REPLY_TIMEOUT_S)
            except TimeoutError:
                return JSONResponse(
                    {"error": "pending", "detail": "request queued; reload the mode status"},
                    status_code=504,
                )
            if reply.error:
                status = (504 if reply.error == "pending" else 409 if reply.error in (
                    "stale_epoch", "stale_authority", "transition_in_progress") else 400)
                return JSONResponse(
                    {"error": reply.error, "detail": reply.text, "reasons": reply.reasons},
                    status_code=status,
                )
            return JSONResponse(_ingress_authority_view(reply.authority or {}))

        @app.post("/api/export/supervise")
        async def post_export_supervise(request: Request) -> JSONResponse:
            user = _owner_request(request, "export")
            if isinstance(user, JSONResponse):
                return user
            try:
                body = ExportSuperviseBody.model_validate(await request.json())
            except (ValueError, ValidationError):
                return JSONResponse({"error": "invalid export request"}, status_code=400)
            return await _submit_export(request, body)

        @app.post("/api/export/end")
        async def post_export_end(request: Request) -> JSONResponse:
            user = _owner_request(request, "export")
            if isinstance(user, JSONResponse):
                return user
            try:
                body = ExportEndBody.model_validate(await request.json())
            except (ValueError, ValidationError):
                return JSONResponse({"error": "invalid export request"}, status_code=400)
            return await _submit_export(request, body)

        @app.post("/api/replan")
        async def post_replan(request: Request) -> JSONResponse:
            """Ask the daemon for a fresh plan: the CLI `run` path, gated alike."""
            user = _owner_request(request, "replan")
            if isinstance(user, JSONResponse):
                return user
            status, payload = await _request_replan(_state_of(request), user)
            return JSONResponse(payload, status_code=status)

        @app.get("/api/facts")
        async def get_facts(request: Request) -> JSONResponse:
            settings = _state_of(request).settings
            today = datetime.now(load_timezone(settings.timezone)).date()
            try:
                facts = await read_context(settings.db_path, strict=True)
            except Exception:  # noqa: BLE001 - distinguish unavailable from empty
                return _facts_response({"error": "facts unavailable"}, 503)
            learned = await learned_away_factor(settings, facts)
            away = learned if learned is not None else settings.away_load_factor
            payload = []
            for fact in facts:
                try:
                    factor = _finite_factor(away if fact.kind == "away" else fact.factor(settings))
                except OverflowError:  # An enormous integer in a legacy payload.
                    factor = None
                if fact.end_date < today:
                    when = "past"
                elif fact.start_date > today:
                    when = "upcoming"
                else:
                    when = "current"
                payload.append({
                    "id": fact.id, "kind": fact.kind, "start_date": fact.start_date.isoformat(),
                    "end_date": fact.end_date.isoformat(), "note": fact.note, "source": fact.source,
                    "factor": factor, "when": when,
                })
            return _facts_response({
                "today": today.isoformat(), "away_factor": _finite_factor(away),
                "away_learned": learned is not None,
                "guests_factor": _finite_factor(settings.guests_load_factor), "facts": payload,
            })

        @app.post("/api/facts")
        async def post_fact(request: Request) -> JSONResponse:
            user = _owner_request(request, "facts")
            if isinstance(user, JSONResponse):
                user.headers.update(_FACT_HEADERS)
                return user
            try:
                body = await request.json()
            except (ValueError, RecursionError):
                return _facts_response({"error": "invalid fact"}, 400)
            st = _state_of(request)
            settings = st.settings
            today = datetime.now(load_timezone(settings.timezone)).date()
            try:
                fact_id = await save_fact(settings, body, today=today, source="ingress")
            except FactInputError:
                return _facts_response({"error": "invalid fact"}, 400)
            except Exception:  # noqa: BLE001 - never log input or store errors
                return _facts_response({"error": "facts unavailable"}, 503)
            _, replan = await _request_replan(st, user)
            return _facts_response({"id": fact_id, "replan": replan})

        @app.post("/api/facts/remove")
        async def remove_fact(request: Request) -> JSONResponse:
            user = _owner_request(request, "facts")
            if isinstance(user, JSONResponse):
                user.headers.update(_FACT_HEADERS)
                return user
            invalid = {"error": "invalid fact id"}
            try:
                # Keep object pairs so duplicate id keys cannot hide an extra field.
                body = json.loads(await request.body(), object_pairs_hook=tuple)
            except (ValueError, RecursionError):
                return _facts_response(invalid, 400)
            if not isinstance(body, tuple) or len(body) != 1 or body[0][0] != "id":
                return _facts_response(invalid, 400)
            fact_id = body[0][1]
            if type(fact_id) is not int or not 1 <= fact_id <= 2**63 - 1:
                return _facts_response(invalid, 400)
            st = _state_of(request)
            path = st.settings.db_path
            try:
                removed = False
                if await asyncio.to_thread(table_present, path, "context"):
                    async with ContextStore(path) as store:
                        removed = await store.remove(fact_id)
                elif not await asyncio.to_thread(_table_genuinely_missing, path):
                    return _facts_response({"error": "facts unavailable"}, 503)
            except Exception:  # noqa: BLE001 - never log input or store errors
                return _facts_response({"error": "facts unavailable"}, 503)
            if not removed:
                return _facts_response({"error": "no such fact"}, 404)
            _, replan = await _request_replan(st, user)
            return _facts_response({"removed": fact_id, "replan": replan})

        @app.get("/api/api-clients")
        async def get_api_clients(request: Request) -> JSONResponse:
            settings = _state_of(request).settings
            try:
                clients = await ApiClientStore(settings.db_path).list()
            except Exception:  # noqa: BLE001 - never log store errors
                return _api_client_response({"error": _API_CLIENT_UNAVAILABLE}, 503)
            return _api_client_response({
                "agent_surface": settings.agent_surface,
                "agent_expose_port": settings.agent_expose_port,
                "clients": [{
                    "name": client.name, "level": client.level, "created_at": client.created_at,
                    "last_authenticated_at": client.last_authenticated_at,
                    "revoked_at": client.revoked_at,
                } for client in clients],
            })

        @app.post("/api/api-clients")
        async def create_api_client(request: Request) -> JSONResponse:
            name = await _api_client_name(request)
            if isinstance(name, JSONResponse):
                return name
            try:
                token = await ApiClientStore(_state_of(request).settings.db_path).create(name)
            except Exception as exc:  # noqa: BLE001 - fixed responses only
                if isinstance(exc, ApiClientStoreError):
                    if exc.args == (_DUPLICATE_CLIENT,):
                        return _api_client_response({"error": _DUPLICATE_CLIENT}, 409)
                    if exc.args == (_INVALID_CLIENT_NAME,):
                        return _api_client_response({"error": _INVALID_CLIENT_NAME}, 400)
                return _api_client_response({"error": _API_CLIENT_UNAVAILABLE}, 503)
            return _api_client_response({"name": name, "token": token})

        @app.post("/api/api-clients/revoke")
        async def revoke_api_client(request: Request) -> JSONResponse:
            name = await _api_client_name(request)
            if isinstance(name, JSONResponse):
                return name
            path = _state_of(request).settings.db_path
            try:
                if not await asyncio.to_thread(table_present, path, "api_clients"):
                    if await asyncio.to_thread(_table_genuinely_missing, path):
                        return _api_client_response({"error": _UNKNOWN_CLIENT}, 404)
                    return _api_client_response({"error": _API_CLIENT_UNAVAILABLE}, 503)
                await ApiClientStore(path).revoke(name)
            except Exception as exc:  # noqa: BLE001 - fixed responses only
                if isinstance(exc, ApiClientStoreError) and exc.args == (_UNKNOWN_CLIENT,):
                    return _api_client_response({"error": _UNKNOWN_CLIENT}, 404)
                return _api_client_response({"error": _API_CLIENT_UNAVAILABLE}, 503)
            return _api_client_response({"revoked": name})

        @app.get("/api/meter-history")
        async def get_meter_history(request: Request) -> JSONResponse:
            st = _state_of(request)
            settings = st.settings
            task = st.meter_pull_task
            was_running = task is not None and not task.done()
            try:
                history = await read_meter_history(settings.db_path)
                finished = st.meter_pull_task
                if (history.outcome == MeterPullOutcome.STARTED
                        and finished is not None and finished.done()
                        and (was_running or finished is not task)):
                    # Completion raced the read; don't report an old `started` as interrupted.
                    history = await read_meter_history(settings.db_path)
            except Exception:  # noqa: BLE001 - the store's error text is not safe to echo
                return JSONResponse(
                    {"error": "meter history unavailable"}, status_code=503,
                    headers=_METER_HISTORY_HEADERS,
                )
            running = st.meter_pull_task is not None and not st.meter_pull_task.done()
            press = st.meter_last_press
            return JSONResponse({
                "configured": meter_history_configured(settings),
                "running": running,
                "first_start": _iso(history.first_start),
                "latest_start": _iso(history.latest_start),
                "last_attempt": _iso(history.last_attempt),
                "last_success": _iso(history.last_success),
                "outcome": history.outcome,
                "interrupted": history.outcome == MeterPullOutcome.STARTED and not running,
                "last_press": {"at": _iso(press[0]), "outcome": press[1]} if press else None,
            }, headers=_METER_HISTORY_HEADERS)

        @app.post("/api/meter-history/pull")
        async def post_meter_pull(request: Request) -> JSONResponse:
            user = _owner_request(request, "meter_pull")
            if isinstance(user, JSONResponse):
                user.headers.update(_METER_HISTORY_HEADERS)
                return user
            st = _state_of(request)
            if not st.start_meter_pull(st.settings, datetime.now(UTC), pressed=True):
                return JSONResponse(
                    {"error": "pull already running"}, status_code=409,
                    headers=_METER_HISTORY_HEADERS,
                )
            return JSONResponse(
                {"status": "running"}, status_code=202, headers=_METER_HISTORY_HEADERS,
            )

        @app.get("/api/statistics/repair")
        async def get_statistics_repair(request: Request) -> JSONResponse:
            """The last repair run's status and counts, read-only."""
            try:
                run = await last_repair(_state_of(request).settings.db_path)
            except Exception:  # noqa: BLE001 - fixed text; the view degrades, never 500s
                # Unreadable history must not read as "never run": the section
                # shows the failure instead of asserting no run occurred.
                log.warning("Statistics repair read failed")
                return JSONResponse(
                    {"error": "repair status unavailable"}, status_code=503,
                    headers={"Cache-Control": "no-store"},
                )
            payload = None if run is None else {
                "status": run.status, "started_at": _iso(run.started_at),
                "finished_at": _iso(run.finished_at), "checked_days": run.checked_days,
                "fixed_slots": run.fixed_slots, "still_gaps": run.still_gaps,
            }
            return JSONResponse({"last_run": payload}, headers={"Cache-Control": "no-store"})

        @app.post("/api/statistics/repair")
        async def post_statistics_repair(request: Request) -> JSONResponse:
            """Start the owner's ledger repair as background work; one run at a time."""
            user = _owner_request(request, "repair_stats")
            if isinstance(user, JSONResponse):
                user.headers["Cache-Control"] = "no-store"
                return user
            st = _state_of(request)
            now = datetime.now(UTC)
            try:
                # The claim is one immediate local transaction: bounded, and a
                # second request is refused here rather than racing the job.
                repair_id = await claim_repair(st.settings.db_path, now)
            except Exception:  # noqa: BLE001 - fixed text; never the exception's own
                log.warning("Statistics repair could not start")
                return JSONResponse(
                    {"error": "repair failed"}, status_code=500,
                    headers={"Cache-Control": "no-store"},
                )
            if repair_id is None:
                return JSONResponse(
                    {"error": "repair already running"}, status_code=409,
                    headers={"Cache-Control": "no-store"},
                )
            # Never the control loop and never the daemon command channel: the
            # job runs as its own task, its I/O never delays a tick.
            async def _job() -> None:
                await run_ledger_repair(st.settings, repair_id, now)

            st.statistics_repair_task = asyncio.create_task(_job())
            return JSONResponse(
                {"status": "running"}, status_code=202,
                headers={"Cache-Control": "no-store"},
            )

        @app.get("/api/config")
        async def get_config(request: Request) -> dict[str, Any]:
            """Current user options."""
            return _state_of(request).current_options()

        @app.post("/api/config")
        async def post_config(request: Request) -> JSONResponse:
            """Commit a revisioned partial update and publish the daemon's new snapshot."""
            user = _owner_request(request, "config")
            if isinstance(user, JSONResponse):
                return user
            try:
                updates = await request.json()
            except Exception:  # noqa: BLE001 - malformed body is a client error
                return JSONResponse({"error": "invalid JSON body"}, status_code=400)
            try:
                body = ConfigBody.model_validate(updates)
            except ValidationError:
                return JSONResponse({"error": "invalid config envelope"}, status_code=400)
            try:
                result = _state_of(request).apply_options(
                    body.changes, body.expected_revision, f"ingress:{user}",
                )
            except RevisionConflict as exc:
                return JSONResponse(
                    {"error": "conflict", "revision": exc.revision}, status_code=409,
                )
            except ConfigError as exc:
                # ConfigError reasons name fields only, never an input value (#412).
                log.warning("Rejecting config update: %s", exc)
                return JSONResponse({"error": str(exc)}, status_code=400)
            except Exception as exc:  # noqa: BLE001 - save/reload failure -> client error
                # Any other exception's text could carry input; report its type only.
                log.warning("Config update failed: %s", type(exc).__name__)
                return JSONResponse({"error": "config update failed"}, status_code=400)
            return JSONResponse(result)

        @app.post("/api/config/import")
        async def post_config_import(request: Request) -> JSONResponse:
            """Replace the configuration; in repair the only write, with the repair token."""
            user = _owner_request(request, "config")
            if isinstance(user, JSONResponse):
                return user
            try:
                body = ImportBody.model_validate(await request.json())
            except Exception:  # noqa: BLE001 - malformed body is a client error
                return JSONResponse({"error": "invalid config import"}, status_code=400)
            try:
                result = _state_of(request).settings_service.import_document(
                    body.document, body.expected, f"ingress:{user}",
                )
            except RevisionConflict as exc:
                return JSONResponse(
                    {"error": "conflict", "revision": exc.revision}, status_code=409,
                )
            except RepairTokenConflict as exc:
                return JSONResponse(
                    {"error": "conflict", "repair_token": exc.token}, status_code=409,
                )
            except ConfigError as exc:
                # ConfigError reasons name fields only, never an input value (#412).
                log.warning("Rejecting config import: %s", exc)
                return JSONResponse({"error": str(exc)}, status_code=400)
            except Exception as exc:  # noqa: BLE001 - save failure -> client error
                log.warning("Config import failed: %s", type(exc).__name__)
                return JSONResponse({"error": "config import failed"}, status_code=400)
            return JSONResponse(result)

        @app.get("/api/activity")
        async def get_activity(request: Request) -> JSONResponse:
            """Read recorded plan asks and Axle events for a household-local day."""
            headers = {"Cache-Control": "no-store"}
            invalid = JSONResponse({"error": "invalid activity day"}, 400, headers=headers)
            params = request.query_params
            if set(params) - {"day"} or len(params.getlist("day")) > 1:
                return invalid
            settings = _state_of(request).settings
            tz = load_timezone(settings.timezone)
            now = datetime.now(UTC)
            today = now.astimezone(tz).date()
            try:
                raw = params.get("day", today.isoformat())
                day = date.fromisoformat(raw)
                if day.isoformat() != raw or day > today:
                    return invalid
                start, end = day_bounds(day, tz.key)
                # Check the bounds can also be represented on the household clock.
                start.astimezone(tz)
                end.astimezone(tz)
            except (ValueError, OverflowError):
                return invalid
            payload = await read_activity(settings.db_path, day, start, end, now, tz)
            return JSONResponse(payload, headers=headers)

        @app.get("/api/history")
        async def get_history(request: Request) -> JSONResponse:
            """Read-only ledger statistics, with the plan view's solar series at slot resolution."""
            params = request.query_params
            kind = params.get("range")
            requested = params.get("resolution")
            if kind is None and requested not in ("slot", "day", "month"):
                return JSONResponse({"error": "unsupported resolution"}, status_code=400)
            resolution = cast(Resolution, requested)
            invalid = JSONResponse({"error": "invalid history range"}, status_code=400)
            settings = _state_of(request).settings
            tz = load_timezone(settings.timezone)
            now = datetime.now(tz).astimezone(UTC)
            ledger = EnergyLedger(settings.db_path)
            ledger_failed = forecast_failed = False
            calendar = None
            if kind is not None:
                # Only the Day view sends a resolution: hourly by default, half-hourly on
                # request. Any other range keeps the rule that rejects stray params.
                stray = ("from", "to") if kind == "day" else ("resolution", "from", "to")
                if (kind not in ("day", "week", "month", "year", "all")
                        or any(key in params for key in stray)
                        or len(params.getlist("range")) > 1 or len(params.getlist("at")) > 1):
                    return invalid
                if kind == "day" and "resolution" in params and (
                        requested not in ("hour", "slot")
                        or len(params.getlist("resolution")) > 1):
                    return invalid
                today = now.astimezone(tz).date()
                try:
                    raw_at = params.get("at", today.isoformat())
                    at = date.fromisoformat(raw_at)
                    if at.isoformat() != raw_at or at > today:
                        return invalid
                    start, stop = range_bounds(kind, at, tz)
                    # The statistics read also uses the preceding slot as pricing context.
                    (start - HALF_HOUR).astimezone(tz)
                    if kind == "all":  # Like the CLI, All time always ends now.
                        at = today
                        start, stop = range_bounds(kind, at, tz)
                except (ValueError, OverflowError):
                    return invalid
                if kind == "all":
                    try:
                        first_slot = await ledger.first_slot()
                        if first_slot is not None and first_slot.utcoffset() is None:
                            raise ValueError("naive ledger instant")
                        first, stop = range_bounds(kind, at, tz, first_slot=first_slot)
                        (first - HALF_HOUR).astimezone(tz)
                        start = first
                    except Exception:  # noqa: BLE001 - fail closed on unreadable ledger bounds
                        log.warning("Energy ledger read failed")
                        ledger_failed = True
                end = min(stop, now)
                if kind == "day":
                    resolution = "slot" if requested == "slot" else "hour"
                else:
                    resolution = "day" if kind in ("week", "month", "year") else "month"
                calendar = {
                    "kind": kind, "at": at.isoformat(), "today": today.isoformat(),
                    "from": start.astimezone(tz).isoformat(), "to": end.astimezone(tz).isoformat(),
                }
            else:
                try:
                    if "from" in params:
                        start = datetime.fromisoformat(params["from"])
                    elif resolution == "slot":
                        # Preserve the plan view's implicit "today so far" request.
                        start = household_midnight(now.astimezone(tz))
                    else:
                        return invalid
                    end = datetime.fromisoformat(params["to"]) if "to" in params else now
                    if start.tzinfo is None or end.tzinfo is None:
                        return invalid
                    start, end = start.astimezone(UTC), end.astimezone(UTC)
                    if not start <= end <= now:
                        return invalid
                    local_start = start.astimezone(tz)
                    last_day = (end - timedelta(microseconds=1) if end > start else end
                                ).astimezone(tz).date()
                    days = (last_day - local_start.date()).days + 1
                    if (resolution == "slot" and days > 1) or (resolution == "day" and days > 366):
                        return invalid
                    # The household grid includes the half-hour holding `from`.
                    if start < end:
                        midnight = household_midnight(local_start).astimezone(UTC)
                        start = midnight + (start - midnight) // HALF_HOUR * HALF_HOUR
                    # The statistics read also uses the preceding slot as pricing context.
                    (start - HALF_HOUR).astimezone(tz)
                except (ValueError, OverflowError):
                    return invalid

            rows: list[LedgerSlot] = []
            events: list[AxleEvent] = []
            event_rows: list[LedgerSlot] = []
            if not ledger_failed:
                try:
                    # One slot earlier is pricing context for a Happy Hour spanning `from`.
                    rows = await ledger.slots(start - HALF_HOUR, end)
                    # Costs without the Axle credits they owe would be wrong: fail closed.
                    events, event_rows = await window_evidence(settings.db_path, start, end)
                except Exception:  # noqa: BLE001 - unreadable storage degrades the series
                    log.warning("Energy ledger read failed")
                    rows = []
                    ledger_failed = True
            starts = bucket_starts(start, end) if resolution == "slot" else []
            recorded: dict[datetime, float] = {}
            measured: dict[datetime, float] = {}
            measured_reason: str | None = "slot_resolution_only"
            if resolution == "slot" and calendar is not None:
                measured_reason = "plan_view_only"
            elif resolution == "slot":
                try:
                    recorded = await recorded_solar(settings.db_path, starts)
                except Exception:  # noqa: BLE001 - the series degrades, never 500s the view
                    log.warning("Recorded solar forecast read failed")
                    forecast_failed = True
                solar = await solar_reader.read(settings, start, end)
                measured, measured_reason = solar.values, solar.reason

            def render() -> JSONResponse:
                payload = history_payload(starts, recorded, tz, measured_reason, measured, now)
                stats = summarise(rows, start, end, tz, resolution, events, event_rows=event_rows)
                add_statistics(payload, stats, resolution, ledger_failed=ledger_failed,
                               forecast_failed=forecast_failed, calendar=calendar is not None)
                if calendar is not None:
                    # The readers decode their results after SQLite returns. Keep that work,
                    # which can span years for All time, off the daemon's loop too.
                    evidence = asyncio.run(
                        read_statistics_evidence(settings.db_path, start, end, tz),
                    )
                    payload["range"] = calendar
                    add_range_details(payload, stats, rows, start, end, tz, resolution, evidence)
                return JSONResponse(payload, headers={"Cache-Control": "no-store"})

            return await asyncio.to_thread(render)

    @app.get("/api/health")
    async def health(request: Request) -> dict[str, Any]:
        """Liveness + whether a plan has been computed yet (full doctor stays in the CLI)."""
        st = _state_of(request)
        repair = st.settings_service.repair
        authority = _authority_status_view(st)
        failed = authority["mode"] == "authority_unknown" or authority["save_failed"]
        result: dict[str, Any] = {
            "status": "fail" if failed or repair is not None else "ok",
            "plan_at": _iso(st.plan_at),
            "daemon": "running" if st.executor is not None else "unavailable",
            "integration_link": st.integration_link_view(),
            "operating_mode": authority["mode"], "authority": authority,
        }
        if repair is not None:
            result["configuration"] = {"status": "configuration_repair", "reasons": repair}
        return result

    @app.get("/api/plan")
    async def get_plan(request: Request) -> dict[str, Any]:
        """The latest plan as the same sensor payload the daemon would push.

        The current SoC observation gates the payload exactly as it gates
        /api/status: a plan computed while trusted is masked at serialisation
        when the observation has since failed, never by changing the stored
        plan or run, and an observation that is ok again unmasks it.
        """
        st = _state_of(request)
        result: dict[str, Any] = {"plan": None, "generated_at": None}
        if st.plan is not None:
            result = {
                "plan": [
                    {"entity_id": eid, "state": value, "attributes": attrs}
                    for eid, value, attrs in plan_to_payload(
                        st.plan, st.settings, soc_observation_ok=st.soc_observation_ok,
                    )
                ],
                "generated_at": _iso(st.plan_at),
            }
        if ingress:
            if st.executor is not None:
                mode = st.executor.authority_status()["mode"]
            else:
                loaded = load_authority(st.settings)
                mode = authority_view(loaded.state, known=loaded.status == "known")["mode"]
            # The projection is the display twin of the observation behind the
            # flag; its failure wording is the one source /api/status shows.
            projection = st.soc_projection
            result["timeline"] = (
                timeline_payload(
                    st.plan_run, mode, datetime.now(UTC),
                    soc_observation_ok=st.soc_observation_ok,
                    observed=(SocMeasurement(projection.status, projection.observed_at)
                              if projection is not None else None),
                )
                if st.plan is not None else None
            )
            result["cell_safety"] = st.integration_link_view()["cell_safety"]
        return result

    return app


_HEARTBEAT_MAX_BODY = 128 * 1024
# A body that never finishes must not hold the handler: bytes and time are both bounded.
_HEARTBEAT_BODY_TIMEOUT_S = 5.0


def _heartbeat_now() -> datetime:
    return datetime.now(UTC)


def _reject_constant(name: str) -> object:
    """``NaN`` and ``Infinity`` aren't JSON; ``json.loads`` accepts them by default."""
    raise ValueError(name)


def _integration_app(state: AppState, integration: IntegrationDiscovery) -> FastAPI:
    # No slash redirect: its Location would echo the request's query string.
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)

    async def command_body(request: Request, cap: int) -> object:
        length = request.headers.get("content-length")
        if length is not None and int(length) > cap:
            raise ValueError
        body = bytearray()
        async with asyncio.timeout(_HEARTBEAT_BODY_TIMEOUT_S):
            async for chunk in request.stream():
                if len(body) + len(chunk) > cap:
                    raise ValueError
                body.extend(chunk)
        return json.loads(body, parse_constant=_reject_constant)

    @app.post("/integration/commands/fetch")
    async def fetch_commands(request: Request) -> JSONResponse:
        try:
            body = FetchRequest.model_validate(await command_body(request, 65536))
            reply = state.commands.fetch(body)
        except Exception:  # fixed response, including disconnected or malformed streams
            return JSONResponse({"error": "invalid command request"}, status_code=400)
        return JSONResponse(reply.model_dump(), headers={"Cache-Control": "no-store"})

    @app.post("/integration/commands/result")
    async def command_result(request: Request) -> JSONResponse:
        try:
            result = CommandResult.model_validate(await command_body(request, 16384))
            command = state.commands.accept(result)
        except Exception:  # never expose a stream, validation or handler exception
            return JSONResponse({"error": "invalid command request"}, status_code=400)
        if state.activity is not None and command is not None:
            state.activity.command_result(command.kind, result)
        return JSONResponse({"accepted": True}, headers={"Cache-Control": "no-store"})

    @app.post("/integration/heartbeat")
    async def heartbeat(request: Request) -> JSONResponse:
        invalid = JSONResponse({"error": "invalid heartbeat"}, status_code=400)
        try:
            length = request.headers.get("content-length")
            if length is not None and int(length) > _HEARTBEAT_MAX_BODY:
                return invalid
            body = bytearray()
            async with asyncio.timeout(_HEARTBEAT_BODY_TIMEOUT_S):
                async for chunk in request.stream():
                    if len(body) + len(chunk) > _HEARTBEAT_MAX_BODY:
                        return invalid
                    body.extend(chunk)
            payload = json.loads(body, parse_constant=_reject_constant)
            if not isinstance(payload, dict):
                return invalid
        except (ValueError, RecursionError, TimeoutError):
            return invalid
        version = payload.get("api_version")
        release = payload.get("release_version")
        if (type(version) is not int or version < 1 or not isinstance(release, str)
                or not 1 <= len(release) <= 64):
            return invalid
        if version not in SUPPORTED_API_VERSIONS:
            previous = state.integration_link
            state.integration_link = replace(previous, skew=True)
            return JSONResponse(version_refusal(), status_code=409,
                                headers={"Cache-Control": "no-store"})
        try:
            snapshot = SiteSnapshot.model_validate(payload)
        except ValidationError:
            return invalid
        now = _heartbeat_now()
        async with state.intake_lock:
            previous = state.integration_link
            paired_site, pairing_ok = load_pairing(state.settings)
            # Unreadable pairing closes v4 only: preserve v1-v3's unusable-data-dir behaviour.
            if not pairing_ok and version >= 4:
                return invalid
            if pairing_ok and paired_site is not None and snapshot.site_id != paired_site:
                state.refused_site = snapshot.site_id
                return JSONResponse({
                    "error": site_pairing.SITE_NOT_PAIRED,
                    "detail": site_pairing.SITE_NOT_PAIRED_TEXT,
                }, status_code=400)
            if not snapshot_acceptable(previous, snapshot, now, paired_site=paired_site):
                return invalid
            v4 = None
            handshake_failed = False
            if version >= 4:
                # Validate against the topology that would be accepted, before any disk save.
                candidate, _ = accept_topology(
                    state.settings, previous.topology, payload.get("topology"), persist=False,
                )
                try:
                    v4 = parse_snapshot_v4(payload, candidate.topology)
                except (ValidationError, ValueError, TypeError):
                    return invalid
                if not snapshot_acceptable(previous, snapshot, now, paired_site=paired_site, v4=v4):
                    return invalid
                store = execution_context().authority or AuthorityStore(state.settings)
                if v4.owner == "integration" and retirement_status(state.settings) != "retired":
                    return invalid
                pending = v4.owner in ("pending_integration", "pending_addon")
                if pending:
                    native = (
                        candidate.topology is not None and bool(candidate.topology.inverters)
                        and all(i.transport == "native" for i in candidate.topology.inverters)
                    )
                    if (v4.owner == "pending_integration" and not native
                            or v4.owner == "pending_addon" and native):
                        return invalid
                # Pairing and handover must not proceed on an unsaved topology.
                topology, changed = accept_topology(
                    state.settings, previous.topology, payload.get("topology"),
                )
                if topology.reason == TOPOLOGY_SAVE_FAILED:
                    log.warning("Refusing heartbeat: topology save failed")
                    return invalid
                if paired_site is None and not save_pairing(state.settings, snapshot.site_id):
                    return invalid
                if pending and store.can_handover(v4.owner):
                    # A lost admission condition is not malformed: report the real
                    # authority so the integration can durably withdraw its request.
                    # Persistence failures never acknowledge the handshake.
                    handshake_failed = store.handover(v4.owner) is None
                elif v4.owner == "addon":
                    store.handover("addon")
            # Missing v2 is a field-local schema violation, never a legacy fallback.
            raw = payload.get("solar_forecast", {}) if version >= 2 else None
            parsed = parse_native_forecast(raw, received_at=now)
            if version < 4:
                topology, changed = accept_topology(
                    state.settings, previous.topology,
                    payload.get("topology") if version >= 3 else None,
                )
            readings, readings_reason = parse_major_loads(
                payload.get("major_loads") if version >= 3 else None, topology,
            )
            guard_raw = payload.get("supply_guard") if version >= 3 else None
            if version >= 4 and isinstance(guard_raw, dict):
                connections = guard_raw.get("connections")
                if isinstance(connections, list):
                    guard_raw = guard_raw | {"connections": [
                        {key: value for key, value in c.items() if key != "writer"}
                        if isinstance(c, dict) else c for c in connections
                    ]}
            guard, guard_reason = parse_supply_guard(guard_raw, topology)
            # #854: the last accepted heartbeat's guard verdict, kept for the
            # ingress status projection only; never a gate or planning input,
            # and False on add-on-owned sites and before any heartbeat.
            state.guard_limited = bool(
                guard is not None and guard.limiting
                and v4 is not None and v4.owner == "integration"
            )
            state.integration_link = IntegrationLink(
                snapshot, now, False, parsed, topology, readings, guard,
                readings_reason, guard_reason,
                v4=v4,
                authority_identity=(v4.authority.store_identity if v4 and v4.authority
                                    else previous.authority_identity),
                authority_epoch=(v4.authority.epoch if v4 and v4.authority
                                 else previous.authority_epoch),
            )
            if state.activity is not None:
                state.activity.native_snapshot(v4, now)
                state.activity.native_export(v4)
            # Planning inputs for the daemon and in-process agent previews (#542). A
            # changed record supersedes the limits any in-flight write was planned
            # under; never an authority change.
            execution_context().major_loads = major_load_observations(state.integration_link)
            if changed:
                execution_context().limits_record = topology
        if changed and state.executor is not None:
            state.executor.request_replan()
        if load_solar_source_kind(state.settings) != parsed.kind:
            save_solar_source_kind(state.settings, parsed.kind)
        if state.executor is not None:
            authority = state.executor.authority_inputs()
        else:
            loaded = load_authority(state.settings)
            authority = AuthorityInputs(loaded.state, loaded.status == "known", False)
        summary = plan_summary(
            api_version=version, session_id=integration.session_id,
            built_at=now, loop_tick=state.loop_tick,
            plan=state.plan, plan_at=state.plan_at, soc_observation_ok=state.soc_observation_ok,
            session=(v2l.load_session(state.settings) if state.settings.v2l_power_entity else None),
            settings=state.settings, authority=authority,
            guard_limited=guard is not None and guard.limiting, topology=topology,
            export_acks=state.export_acks(),
            plan_run=state.plan_run.run if state.plan_run else None,
        )
        if v4 is not None and v4.owner == "integration":
            summary["commands_pending"] = bool(state.commands.pending)
        elif v4 is not None and v4.owner in ("pending_integration", "pending_addon"):
            # An ownership handshake is not a source of protection evidence.
            summary.pop("addon_dispatches", None)
        if handshake_failed:
            summary["addon_authority"] = {
                "active": "active", "mode": "authority_unknown", "holds_present": False,
                "store_state": "save_failed",
            }
        return JSONResponse(summary, headers={"Cache-Control": "no-store"})

    return app


class _IntegrationGate:
    """Own the integration namespace before ingress peer and repair checks.

    Classifies on the raw ``scope["path"]``, as the router does only while
    ``root_path`` is empty; :func:`make_server` never sets one.
    """

    def __init__(self, app: Any, state: AppState, integration: IntegrationDiscovery) -> None:
        self.app = app
        self.state = state
        self.integration = integration
        self.heartbeat_app = _integration_app(state, integration)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] not in ("http", "websocket") or not (
            scope["path"] == "/integration" or scope["path"].startswith("/integration/")
        ):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        headers = [(k.lower(), v) for k, v in scope.get("headers", [])]
        authorization = next((v.decode("latin-1") for k, v in headers
                              if k == b"authorization"), None)
        if any(k in (b"x-ingress-path", b"x-hass-source") or k.startswith(b"x-remote-user-")
               for k, _ in headers):
            response = JSONResponse({"error": "forbidden"}, status_code=403)
        elif (authorization is not None and not authorization.isascii()) or not auth.verify(
            authorization, self.integration.auth_token,
        ):
            response = JSONResponse({"error": "invalid or missing token"}, status_code=401)
        elif self.state.settings_service.repair is not None:
            response = JSONResponse({"error": "configuration_repair"}, status_code=503)
        else:
            await self.heartbeat_app(scope, receive, send)
            return
        await response(scope, receive, send)


class _RepairGate:
    """ASGI middleware: in configuration repair, 503 everything but :data:`_REPAIR_ROUTES`."""

    def __init__(self, app: Any, state: AppState, ui_paths: set[str]) -> None:
        self.app = app
        self.state = state
        self.routes = _REPAIR_ROUTES | frozenset(("GET", path) for path in ui_paths)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if (
            scope["type"] in ("http", "websocket")
            and self.state.settings_service.repair is not None
            and (scope.get("method"), scope["path"]) not in self.routes
        ):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1013})
            else:
                headers = _NO_STORE_HEADERS if _no_store(scope["path"]) else None
                await JSONResponse(
                    {"error": "configuration_repair"}, status_code=503, headers=headers,
                )(scope, receive, send)
            return
        await self.app(scope, receive, send)


class _PeerGate:
    """ASGI middleware: only socket peer ``peer`` may make HTTP/WebSocket requests.

    Checks the connection's peer address (``scope["client"]``), never headers
    such as ``X-Forwarded-For``, which any caller can set. Lifespan passes through.
    """

    def __init__(self, app: Any, peer: str) -> None:
        self.app = app
        self.peer = peer

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] in ("http", "websocket"):
            client = scope.get("client")
            if not client or client[0] != self.peer:
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                else:
                    headers = _NO_STORE_HEADERS if _no_store(scope["path"]) else None
                    await JSONResponse(
                        {"error": "forbidden"}, status_code=403, headers=headers,
                    )(scope, receive, send)
                return
        await self.app(scope, receive, send)


class _NoStoreHeaders:
    """ASGI middleware: every HTTP reply on the no-store paths carries no-store (#910).

    The handlers and the gates set it on their own replies; this wrapper covers
    the router's, chiefly a wrong-method 405, and any future no-store path's
    router reply. It only ever adds the missing header: status, body and every
    other header pass through untouched, and websocket and lifespan scopes too.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or not _no_store(scope["path"]):
            await self.app(scope, receive, send)
            return

        async def send_no_store(message: Any) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                if not any(name.lower() == b"cache-control" for name, _ in headers):
                    headers.append((b"cache-control", b"no-store"))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_no_store)


def make_server(app: FastAPI, host: str, port: int) -> uvicorn.Server:
    config = uvicorn.Config(app, host=host, port=port, log_level="warning", access_log=False,
                            proxy_headers=port != AGENT_PORT,
                            ws="none" if port == AGENT_PORT else "auto")
    return uvicorn.Server(config)


async def _serve_or_raise(server: uvicorn.Server) -> None:
    """Run ``server.serve()``, converting a failed-bind ``SystemExit`` to a normal error.

    Uvicorn calls ``sys.exit(1)`` internally when the socket bind fails (e.g. the
    port is already in use). ``SystemExit`` is a ``BaseException``: if it escapes
    this task uncaught, asyncio re-raises it straight out of the event loop the
    moment the task is stepped -- before any poll loop watching ``task.done()``
    gets a chance to observe it -- which would crash the daemon instead of letting
    it degrade gracefully. Catching it here lets the task store a normal
    ``Exception`` that callers' ``except Exception`` can handle as usual.
    """
    try:
        await server.serve()
    except SystemExit as exc:
        raise RuntimeError(f"HTTP server exited before startup: {exc!r}") from exc


async def serve_in_background(server: uvicorn.Server) -> asyncio.Task[None]:
    task = asyncio.ensure_future(_serve_or_raise(server))
    while not server.started:  # noqa: ASYNC110 - uvicorn flips this once the socket is bound
        if task.done():
            # The serve task finished before binding -- raise its stored
            # exception now instead of polling forever.
            exc = task.exception()
            if exc is not None:
                raise exc
            return task
        await asyncio.sleep(0.01)
    return task


async def stop_server(server: uvicorn.Server, task: asyncio.Task[None]) -> None:
    server.should_exit = True
    await task
