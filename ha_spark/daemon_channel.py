"""Private fixed-operation transport; only the scheduler consumes the work queue.

The owner-only socket authenticates CLI mode requests by kernel peer uid and
0600 permissions. Socket callers cannot claim an ingress identity. On add-on-owned
sites only the daemon loop persists grants or runs device work. Native owner requests
use the authenticated command queue; ordinary work requests add no permission.
Config requests call the shared settings service inline and never enter the work queue.
``rebuild_load`` runs outside the queue in a shielded task so a disconnected
caller cannot strand the recorder between clearing and importing statistics.
Replan requests that arrive while one is queued and not yet started join it: every
caller shares one run and one reply (CONTEXT.md "Replan request").
In configuration repair only ``config_show``, ``config_import`` and a read-only
``authority_status``, ``integration_link`` and ``manual_preview`` answer; everything else is refused
with ``configuration_repair``.
Request lines are capped at 256 KiB, including the JSON envelope and newline.
"""
from __future__ import annotations

import asyncio
import fcntl
import json
import os
import socket
import struct
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from ha_spark.agent.api_clients import CLIENT_NAME_PATTERN, ApiClientStore, ApiClientStoreError
from ha_spark.api.commands import AwareInstant
from ha_spark.api.contract import AuthorityInputs, IntegrationLink, link_view
from ha_spark.api.site_pairing import REPLACE_TEXT, ReplaceReason
from ha_spark.authority import (
    AuthorityState,
    AuthorityStore,
    authority_view,
    load_authority,
    resolve_data_dir,
)
from ha_spark.config import _SECRET_OPTION_KEYS, ConfigError, Settings
from ha_spark.devices.outcomes import ActionLine, ActionOutcome
from ha_spark.energy.derived_base_load import RebuildError, rebuild_derived_load
from ha_spark.logging import get_logger
from ha_spark.settings_service import RepairTokenConflict, RevisionConflict, SettingsService

log = get_logger(__name__)

MAX_CONFIG_BYTES = 256 * 1024
Op = Literal[
    "replan", "apply", "sync_clock", "authority_status", "integration_link", "mode",
    "manual_preview", "rebuild_load",
    "supervise_export", "end_supervision", "pair_replace",
    "config_show", "config_export", "config_save", "config_import", "config_set_secret",
    "api_client_create", "api_client_list", "api_client_revoke", "api_client_set_level",
]
REFUSED = "[REFUSED] no ha-spark daemon running; hardware writes happen only inside the daemon"
CONFIGURATION_REPAIR = "configuration_repair"
RESPONSE_UNAVAILABLE = "daemon response unavailable; request may have executed"
ModeTarget = Literal["observe", "protect", "optimise", "manual", "resume"]
Duration = Literal["one_hour", "until_tomorrow", "until_resumed"]


class DaemonAlreadyRunning(RuntimeError):
    """Another executor owns the data directory; startup must stop."""


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid")
    op: Op
    target: ModeTarget | None = None
    expected_epoch: int | None = Field(default=None, ge=1, strict=True)
    duration: Duration = "one_hour"
    keep_protection: bool = Field(default=True, strict=True)
    expected_deadline: AwareInstant | None = None

    expected_revision: int | None = Field(default=None, ge=0, strict=True)
    repair_token: str | None = Field(default=None, max_length=128)
    changes: dict[str, Any] | None = None
    document: dict[str, Any] | None = None
    field: str | None = None
    value: str | dict[str, bool] | None = None
    event: str | None = Field(default=None, max_length=256)
    ratings_w: dict[str, float] | None = None
    supervision_id: str | None = Field(default=None, max_length=128)
    from_site: str | None = Field(default=None, max_length=36)
    to_site: str | None = Field(default=None, max_length=36)
    client_name: str | None = Field(default=None, max_length=32, pattern=CLIENT_NAME_PATTERN)
    client_level: Literal["read"] | None = None

    @model_validator(mode="after")
    def validate_mode(self) -> Request:
        if self.op == "rebuild_load" and self.model_fields_set != {"op"}:
            raise ValueError("rebuild_load takes no fields")
        if self.op == "mode" and self.target is None:
            raise ValueError("mode requires target")
        if self.op != "mode" and self.model_fields_set & {"target", "expected_epoch"}:
            raise ValueError("mode fields require mode operation")
        if self.op == "manual_preview" and self.model_fields_set != {"op", "duration"}:
            raise ValueError("manual preview requires only duration")
        allowed = {
            "config_save": {"expected_revision", "changes"},
            "config_import": {"expected_revision", "document"},
            "config_set_secret": {"expected_revision", "field", "value"},
            "supervise_export": {"event", "ratings_w"},
            "end_supervision": {"supervision_id"},
            "pair_replace": {"from_site", "to_site"},
            "api_client_create": {"client_name"},
            "api_client_revoke": {"client_name"},
            "api_client_set_level": {"client_name", "client_level"},
        }.get(self.op, set())
        fields = {"expected_revision", "repair_token", "changes", "document", "field", "value",
                  "event", "ratings_w", "supervision_id", "from_site", "to_site",
                  "client_name", "client_level"}
        present = {key for key in fields if getattr(self, key) is not None}
        if self.op == "config_import" and present == {"repair_token", "document"}:
            allowed = {"repair_token", "document"}
        if self.op == "supervise_export" and "event" not in present:
            present.add("event")  # optional: the current plan's only export event
        if present != allowed:
            raise ValueError("invalid config operation fields")
        explicit_nulls = {key for key in self.model_fields_set & fields
                          if getattr(self, key) is None}
        if explicit_nulls - allowed:
            raise ValueError("invalid config operation fields")
        if self.op == "config_set_secret" and self.field not in _SECRET_OPTION_KEYS:
            raise ValueError("invalid secret field")
        if self.op == "config_save" and self.changes is not None:
            if self.changes.keys() & _SECRET_OPTION_KEYS:
                raise ValueError("use config_set_secret for secrets")
        return self


class Line(BaseModel):
    text: str
    outcome: ActionOutcome


def action_lines(lines: Sequence[str]) -> list[Line]:
    return [Line(text=str(line), outcome=(line.outcome if isinstance(line, ActionLine)
                                        else ActionOutcome.UNVERIFIED)) for line in lines]


class Reply(BaseModel):
    text: str = ""
    lines: list[Line] = Field(default_factory=list)
    plan: list[dict[str, object]] = Field(default_factory=list)
    synced: bool = False
    authority: dict[str, Any] | None = None
    integration_link: dict[str, Any] | None = None
    manual_preview: dict[str, str | None] | None = None
    config: dict[str, Any] | None = None
    error: str | None = None
    reasons: list[str] = Field(default_factory=list)
    # #639: the operating mode the run executed under, set by the scheduler
    # (never inferred from line text); None means it was not captured, which
    # the replan route treats as not Observe.
    operating_mode: str | None = None
    # #639: True only on the copy handed to a caller that joined a queued
    # replan. The shared reply object never carries it, and it holds no user id.
    joined: bool = False


def _peer_uid(writer: asyncio.StreamWriter) -> int | None:
    """Kernel-reported uid of the connecting process; None if unavailable."""
    sock = writer.get_extra_info("socket")
    try:
        creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        return int(struct.unpack("3i", creds)[1])
    except (AttributeError, OSError, struct.error):
        return None


@dataclass
class Pending:
    request: Request
    future: asyncio.Future[Reply]
    ingress_user: str | None = None


class DaemonChannel:
    def __init__(self, settings: Settings) -> None:
        self.path = resolve_data_dir(settings) / "ha_spark.sock"
        self.authority: AuthorityStore | None = None
        self.link_view: Callable[[], dict[str, object]] | None = None
        self.manual_preview: Callable[[Duration], dict[str, str | None] | None] | None = None
        self.authority_observer: Callable[[AuthorityState | None], None] | None = None
        self.native_request: Callable[[Request, str | None], Awaitable[Reply | None]] | None = None
        self.native_status: Callable[[], dict[str, Any] | None] | None = None
        self.pair_replace: Callable[[str, str], Awaitable[ReplaceReason | None]] | None = None
        self.settings_service: SettingsService | None = None
        self.queue: asyncio.Queue[Pending] = asyncio.Queue(maxsize=64)
        # Owner mode requests skip queued work so a reply reaches the owner in one tick.
        self.mode_queue: asyncio.Queue[Pending] = asyncio.Queue(maxsize=8)
        self._fd: int | None = None
        self._server: asyncio.AbstractServer | None = None
        self._handlers: set[asyncio.Task[None]] = set()
        self._rebuild: asyncio.Task[Reply] | None = None
        # A queued replan that has not been handed to the daemon yet; later
        # replans join it instead of creating new work.
        self._pending_replan: Pending | None = None

    async def __aenter__(self) -> DaemonChannel:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise DaemonAlreadyRunning("ha-spark daemon already running") from None
        self._fd = fd
        try:
            self.path.unlink(missing_ok=True)
            mask = os.umask(0o177)
            try:
                self._server = await asyncio.start_unix_server(
                    self._handle, path=self.path, limit=MAX_CONFIG_BYTES
                )
            finally:
                os.umask(mask)
            self.path.chmod(0o600)
        except BaseException:
            await self.__aexit__(None, None, None)
            raise
        return self

    async def __aexit__(self, *args: object) -> None:
        # A startup cancelled before its finally ran must not leave a departed AppState bound.
        self.link_view = None
        self.manual_preview = None
        self.authority_observer = None
        self.native_request = None
        self.native_status = None
        self.pair_replace = None
        if self._server is not None:
            # Stop accepting first so _submit refuses new work with "daemon stopped".
            self._server.close()
        # Settle queued requests before waiting on the connections: a handler
        # blocked on one of these futures would otherwise pin wait_closed()
        # (Python 3.12.1+ waits for open connections there) until its caller
        # disconnects. Work already taken off a queue is never settled here.
        for queue in (self.mode_queue, self.queue):
            while not queue.empty():
                pending = queue.get_nowait()
                if not pending.future.done():
                    pending.future.set_result(Reply(error="daemon stopped"))
        if self._handlers:
            # Woken handlers still owe their caller a reply; give them a brief
            # chance to write it, then cancel idlers and long-running work.
            handlers = tuple(self._handlers)
            _, stragglers = await asyncio.wait(handlers, timeout=0.2)
            for task in stragglers:
                task.cancel()
            await asyncio.gather(*handlers, return_exceptions=True)
        if self._rebuild is not None:
            await asyncio.shield(self._rebuild)
        if self._server is not None:
            await self._server.wait_closed()
        self._pending_replan = None
        if self._fd is not None:
            self.path.unlink(missing_ok=True)
            os.close(self._fd)
            self._fd = None

    def _repairing(self) -> bool:
        return self.settings_service is not None and self.settings_service.repair is not None

    def authority_inputs(self) -> AuthorityInputs:
        """The stored authority as read now; never initialises, saves or fences."""
        if self._repairing():
            assert self.settings_service is not None
            # Repair only reads the store: no initialisation, save or fence.
            loaded = load_authority(self.settings_service.bootstrap)
            return AuthorityInputs(loaded.state, loaded.status == "known", False)
        store = self.authority
        return AuthorityInputs(
            store.state if store else None, store.known if store else False,
            store.save_failed if store else False,
        )

    def authority_status(self) -> dict[str, Any]:
        repairing = self._repairing()
        if not repairing and self.native_status is not None:
            native = self.native_status()
            if native is not None:
                return native
        inputs = self.authority_inputs()
        view = authority_view(inputs.state, known=inputs.known, save_failed=inputs.save_failed)
        if repairing:
            view["suspended"] = CONFIGURATION_REPAIR
        return view

    async def submit_mode(
        self, target: ModeTarget, expected_epoch: int | None, *, ingress_user: str | None = None,
        duration: Duration = "one_hour", keep_protection: bool = True,
        expected_deadline: datetime | None = None,
    ) -> Reply:
        return await self._submit(
            Request(op="mode", target=target, expected_epoch=expected_epoch,
                    duration=duration, keep_protection=keep_protection,
                    expected_deadline=expected_deadline), ingress_user,
        )

    async def submit_export(
        self, event: str | None, ratings_w: dict[str, float], *,
        ingress_user: str | None = None,
    ) -> Reply:
        return await self._submit(
            Request(op="supervise_export", event=event, ratings_w=ratings_w), ingress_user,
        )

    async def submit_end_supervision(
        self, supervision_id: str, *, ingress_user: str | None = None,
    ) -> Reply:
        return await self._submit(
            Request(op="end_supervision", supervision_id=supervision_id), ingress_user,
        )

    def next_request(self) -> Pending | None:
        """The next request for this tick: an owner mode request before any work."""
        for queue in (self.mode_queue, self.queue):
            if not queue.empty():
                pending = queue.get_nowait()
                if pending is self._pending_replan:
                    # The replan work started; later requests create new work.
                    self._pending_replan = None
                return pending
        return None

    def _log_replan(self, requester: str) -> None:
        # Only a channel identity is logged: the route validates the user id
        # before submitting, and socket callers cannot claim one.
        log.info("Replan requested requester=%s", requester)

    def _join_pending_replan(self, requester: str) -> None:
        # A requester joining a queued, not-yet-started replan is logged under
        # its own id; the shared reply serves them all and nothing is retained.
        assert self._pending_replan is not None
        self._log_replan(requester)

    def request_replan(self) -> None:
        """Best-effort settings notification; ordinary queued work grants no authority."""
        if self._server is None or not self._server.is_serving() or self._repairing():
            return
        if self._pending_replan is not None:
            self._join_pending_replan("settings")
            return
        future: asyncio.Future[Reply] = asyncio.get_running_loop().create_future()
        pending = Pending(Request(op="replan"), future)
        try:
            self.queue.put_nowait(pending)
        except asyncio.QueueFull:
            return
        self._pending_replan = pending
        self._log_replan("settings")

    async def submit(self, op: Op, *, ingress_user: str | None = None) -> Reply:
        return await self._submit(Request(op=op), ingress_user)

    @staticmethod
    async def _rebuild_load(settings: Settings) -> Reply:
        try:
            result = await rebuild_derived_load(settings)
        except RebuildError as exc:
            return Reply(error=str(exc))
        return Reply(text="\n".join([
            f"Imported {result.rows_imported} hourly rows ({result.span})", *result.degradation,
        ]))

    async def _submit(self, request: Request, ingress_user: str | None = None) -> Reply:
        if request.op == "authority_status":
            return Reply(authority=self.authority_status())
        if request.op == "integration_link":
            return Reply(integration_link=(self.link_view() if self.link_view else
                         link_view(IntegrationLink(None, None, False), datetime.now(UTC))))
        if request.op == "manual_preview":
            preview = self.manual_preview(request.duration) if self.manual_preview else None
            if preview is None:
                return Reply(error="not_available")
            return Reply(manual_preview=preview)
        if self._server is None or not self._server.is_serving():
            return Reply(error="daemon stopped")
        if self._repairing() and request.op not in ("config_show", "config_import"):
            return Reply(error=CONFIGURATION_REPAIR,
                         text="configuration needs repair; import a valid configuration")
        if request.op == "rebuild_load":
            if ingress_user is not None or self.settings_service is None:
                return Reply(error="not_available")
            if self._rebuild is not None and not self._rebuild.done():
                return Reply(error="Base-load rebuild already running")
            self._rebuild = asyncio.create_task(self._rebuild_load(self.settings_service.settings))
            return await asyncio.shield(self._rebuild)
        if request.op in ("api_client_create", "api_client_list", "api_client_revoke",
                          "api_client_set_level"):
            if ingress_user is not None or self.settings_service is None:
                return Reply(error="API client management unavailable")
            clients = ApiClientStore(self.settings_service.settings.db_path)
            try:
                if request.op == "api_client_list":
                    rows = await clients.list()
                    return Reply(text=json.dumps([asdict(client) for client in rows]))
                assert request.client_name is not None
                if request.op == "api_client_create":
                    return Reply(text=await clients.create(request.client_name))
                if request.op == "api_client_revoke":
                    await clients.revoke(request.client_name)
                else:
                    assert request.client_level is not None
                    await clients.set_level(request.client_name, request.client_level)
                return Reply()
            except ApiClientStoreError as exc:
                return Reply(error=str(exc))
        if request.op == "pair_replace":
            if self.pair_replace is None:
                return Reply(error="not_available")
            assert request.from_site is not None and request.to_site is not None
            code = await self.pair_replace(request.from_site, request.to_site)
            if code is not None:
                return Reply(error=code, text=REPLACE_TEXT[code])
            return Reply(text="pairing replaced")
        if request.op.startswith("config_"):
            service = self.settings_service
            if service is None:
                return Reply(error="configuration unavailable")
            try:
                if request.op == "config_show":
                    result = service.read_view()
                elif request.op == "config_export":
                    result = service.export()
                elif request.op == "config_import":
                    expected = (request.repair_token if request.repair_token is not None
                                else request.expected_revision)
                    assert request.document is not None and expected is not None
                    result = service.import_document(request.document, expected, "import")
                else:
                    assert request.expected_revision is not None
                    changes = request.changes
                    if request.op == "config_set_secret":
                        assert request.field is not None
                        changes = {request.field: request.value}
                    assert changes is not None
                    result = service.save(changes, request.expected_revision, "cli")
                return Reply(config=result)
            except RevisionConflict as exc:
                return Reply(error="conflict", config={"revision": exc.revision})
            except RepairTokenConflict as exc:
                return Reply(error="conflict", config={"repair_token": exc.token})
            except ConfigError as exc:
                return Reply(error="invalid configuration", reasons=[str(exc)])
        if request.op in ("mode", "sync_clock", "supervise_export",
                          "end_supervision") and self.native_request is not None:
            native_reply = await self.native_request(request, ingress_user)
            if native_reply is not None:
                return native_reply
        if request.op in ("supervise_export", "end_supervision"):
            # Integration-owned sites only; never a legacy planning or apply cycle.
            return Reply(error="not_available")
        if request.target in ("manual", "resume"):
            return Reply(error="not_available")
        future = asyncio.get_running_loop().create_future()
        if request.op == "replan" and self._pending_replan is not None:
            # Close-together replans join the queued one: one run, one shared reply.
            shared = self._pending_replan
            self._join_pending_replan(ingress_user or "cli")
            reply = await asyncio.shield(shared.future)
            # Only this caller's copy says it joined (#639); the shared reply,
            # and so every other caller, never does. The work is never resubmitted.
            return reply.model_copy(update={"joined": True})
        pending = Pending(request, future, ingress_user)
        try:
            queue = self.mode_queue if request.op == "mode" else self.queue
            queue.put_nowait(pending)
        except asyncio.QueueFull:
            return Reply(error="daemon request queue full")
        if request.op == "replan":
            self._pending_replan = pending
            self._log_replan(ingress_user or "cli")
        # Disconnecting a caller must not cancel an in-flight device sequence.
        shielded: Reply = await asyncio.shield(future)
        return shielded

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._handlers.add(task)
        try:
            if _peer_uid(writer) != os.getuid():
                writer.write(Reply(error="daemon request refused").model_dump_json().encode()
                             + b"\n")
                await writer.drain()
                return
            try:
                raw = await asyncio.wait_for(reader.readline(), timeout=5)
                if len(raw) > MAX_CONFIG_BYTES or not raw.endswith(b"\n"):
                    raise ValueError
                request = Request.model_validate_json(raw)
            except (ValueError, ValidationError, TimeoutError):
                reply = Reply(error="invalid daemon request")
            else:
                reply = await self._submit(request)
            writer.write(reply.model_dump_json().encode() + b"\n")
            await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
            self._handlers.discard(task)


async def submit_socket(
    settings: Settings, op: Op, *, target: ModeTarget | None = None,
    expected_epoch: int | None = None, duration: Duration = "one_hour",
    keep_protection: bool = True, expected_deadline: datetime | None = None,
    expected_revision: int | None = None, changes: dict[str, Any] | None = None,
    document: dict[str, Any] | None = None, field: str | None = None,
    value: str | dict[str, bool] | None = None, repair_token: str | None = None,
    event: str | None = None, ratings_w: dict[str, float] | None = None,
    supervision_id: str | None = None,
    from_site: str | None = None, to_site: str | None = None,
    client_name: str | None = None, client_level: Literal["read"] | None = None,
) -> Reply | None:
    """None means unreachable. Never retry an accepted request after a lost reply."""
    path = resolve_data_dir(settings) / "ha_spark.sock"
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(str(path), limit=1024 * 1024), timeout=5
        )
    except (OSError, TimeoutError):
        return None
    try:
        optional = {
            "target": target, "expected_epoch": expected_epoch,
            "expected_deadline": expected_deadline,
            "expected_revision": expected_revision, "changes": changes, "document": document,
            "field": field, "value": value, "repair_token": repair_token,
            "event": event, "ratings_w": ratings_w, "supervision_id": supervision_id,
            "from_site": from_site, "to_site": to_site,
            "client_name": client_name, "client_level": client_level,
        }
        request = Request.model_validate({
            "op": op,
            **({"duration": duration} if op != "rebuild_load" else {}),
            **({"keep_protection": keep_protection}
               if op not in ("manual_preview", "rebuild_load") else {}),
            **{key: value for key, value in optional.items() if value is not None},
        })
        payload = request.model_dump_json(
            exclude_none=True, exclude_unset=op in ("manual_preview", "rebuild_load"),
        ).encode() + b"\n"
        if len(payload) > MAX_CONFIG_BYTES:
            return Reply(error="daemon request too large")
        writer.write(payload)
        await writer.drain()
        return Reply.model_validate_json(await reader.readline())
    except (OSError, ValueError):
        return Reply(error=RESPONSE_UNAVAILABLE)
    finally:
        writer.close()
        # The daemon may close first; the reply is already read or the failure reported (#490).
        try:
            await writer.wait_closed()
        except OSError:
            pass
