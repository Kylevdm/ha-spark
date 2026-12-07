"""Successful sends expose only a closed kind to the daemon observer."""

import ast
import asyncio
import json
import logging
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import get_args

import httpx
import pytest
import respx

from ha_spark.api.server import AppState
from ha_spark.energy.activity import ActivityRecorder
from ha_spark.energy.dst_clock_sync import _notify
from ha_spark.energy.export_notifications import ExportNotice, ExportNotificationStore, send_once
from ha_spark.energy.forecast import load_timezone
from ha_spark.ha.notices import NoticeKind, send_notice, set_observer
from ha_spark.ha.notifier import send_notification
from ha_spark.ha.rest import HomeAssistantRest, HomeAssistantRestError
from tests.test_activity_view import client_for
from tests.ui_preview import preview_settings


@pytest.mark.parametrize("path", ["target", "persistent", "direct", "export", "clock"])
@pytest.mark.parametrize("status", ["success", "refused", "write_failed"])
async def test_notification_content_never_reaches_activity(tmp_path, caplog, path, status):
    caplog.set_level(logging.DEBUG, logger="ha_spark")
    service = "test_service" if path != "persistent" else ""
    settings = preview_settings(tmp_path).model_copy(update={"notify_service": service})
    state = AppState(settings, tmp_path / "options.json")
    db_path = Path(settings.db_path)
    writer = ActivityRecorder(str(db_path), lambda: settings)
    writer.start()
    # Leave a readable table even when the next write fails; a repeated kind is its own row.
    writer.notification("other")
    writer.notification("other")
    await writer.stop()
    if status == "write_failed":
        writer = ActivityRecorder(str(tmp_path), lambda: settings)
    writer.start()
    title, body = "notice_title_canary", "notice_body_canary"
    code = {"target": "hold_remapped", "persistent": "hold_degraded", "direct": "v2l_request",
            "export": "export_started", "clock": "clock_synced"}[path]
    observed = []
    endpoint = f"notify/{service}" if service else "persistent_notification/create"
    store = ExportNotificationStore(str(db_path))
    error = ""

    def observe(kind):
        assert route.called
        observed.append(kind)
        writer.notification(kind)

    set_observer(observe)
    try:
        with respx.mock:
            route = respx.post(f"http://ha.test/api/services/{endpoint}").respond(
                500 if status == "refused" else 200, json=[],
            )
            async with HomeAssistantRest("http://ha.test/api", "") as rest:
                if path in {"target", "persistent"}:
                    await send_notification(settings, rest, title, body, code)
                elif path == "direct":
                    if status == "refused":
                        with pytest.raises(HomeAssistantRestError) as exc:
                            await send_notice(rest, service, title, body, code)
                        error = str(exc.value)
                    else:
                        await send_notice(rest, service, title, body, code)
                elif path == "export":
                    assert await send_once(store, rest, service,
                                           ExportNotice("event", "started", title, body)) == (
                        status != "refused"
                    )
                else:
                    await _notify(settings, rest, title, body, code)
            assert route.call_count == 1
            sent = json.loads(route.calls.last.request.content)
            assert (sent["title"], sent["message"]) == (title, body)
    finally:
        set_observer(None)
        await writer.stop()
    assert observed == ([] if status == "refused" else [code])
    if status == "write_failed":
        assert "Activity write failed" in caplog.messages
    expected = ["other"] * 2 + ([code] if status == "success" else [])
    with closing(sqlite3.connect(db_path)) as db:
        rows = db.execute("SELECT * FROM activity ORDER BY id").fetchall()
    assert [row[3] for row in rows] == expected
    today = datetime.now(load_timezone(settings.timezone)).date()
    with client_for(state) as client:
        response = client.get(f"/api/activity?day={today}")
    assert response.status_code == 200
    assert [event["code"] for event in response.json()["events"]] == expected[::-1]
    for canary in (title, body):
        assert all(canary not in str(cell) for row in rows for cell in row)
        for file in tmp_path.glob(f"{db_path.name}*"):
            assert canary.encode() not in file.read_bytes()
        assert all(canary not in text for text in (response.text, caplog.text, error))


@pytest.mark.parametrize(("transition", "kind"), [
    ("accepted", "export_accepted"), ("started", "export_started"),
    ("cleanup", "export_cleanup"), ("clock", "export_clock"),
    ("aborted", "export_aborted"), ("unverified", "export_unverified"),
])
async def test_send_once_records_only_success_even_when_observer_raises(
    tmp_path, caplog, transition, kind,
):
    store = ExportNotificationStore(str(tmp_path / "db"))
    notice = ExportNotice("event", transition, "Title", "Message")
    observed = []

    def observe(code):
        assert route.call_count == 2
        observed.append(code)
        raise RuntimeError("capture_canary")

    set_observer(observe)
    try:
        with respx.mock:
            route = respx.post("http://ha.test/api/services/notify/test_service").mock(
                side_effect=[httpx.Response(500), httpx.Response(200, json=[])],
            )
            async with HomeAssistantRest("http://ha.test/api", "") as rest:
                assert not await send_once(store, rest, "test_service", notice)
                assert not observed and not await store.sent("event", transition)
                assert await send_once(store, rest, "test_service", notice)
                assert await store.sent("event", transition)
                assert not await send_once(store, rest, "test_service", notice)
            assert route.call_count == 2
            assert observed == [kind]
            assert "Activity capture failed" in caplog.messages
            assert "capture_canary" not in caplog.text
    finally:
        set_observer(None)


async def test_cancelled_send_does_not_record(observed_notices):
    entered, release = asyncio.Event(), asyncio.Event()

    async def blocked(_):
        entered.set()
        await release.wait()
        return httpx.Response(200, json=[])

    with respx.mock:
        respx.post("http://ha.test/api/services/notify/test_service").mock(side_effect=blocked)
        async with HomeAssistantRest("http://ha.test/api", "") as rest:
            task = asyncio.create_task(send_notice(rest, "test_service", "Title", "Body", "other"))
            await asyncio.wait_for(entered.wait(), timeout=2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    assert observed_notices == []


def test_daemon_notify_imports_and_kind_arguments_are_closed():
    root = Path(__file__).resolve().parents[1] / "ha_spark"
    importers = set()
    kinds = set(get_args(NoticeKind))
    positions = {"send_notice": 4, "send_notification": 4, "notice_sent": 0, "_notify": 4}
    for path in root.rglob("*.py"):
        tree = ast.parse(path.read_text())
        relative = path.relative_to(root).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "ha_spark.ha.rest":
                if any(alias.name == "notify" for alias in node.names):
                    importers.add(relative)
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                if node.target.id == "_NOTICE_KINDS":
                    assert isinstance(node.value, ast.Dict)
                    assert {ast.literal_eval(value) for value in node.value.values} <= kinds
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                continue
            if node.func.id not in positions:
                continue
            if node.func.id == "_notify" and relative != "energy/dst_clock_sync.py":
                continue
            arg = node.args[positions[node.func.id]]
            if isinstance(arg, ast.Name):
                assert arg.id == "kind" and relative in {
                    "energy/dst_clock_sync.py", "ha/notifier.py", "ha/notices.py",
                }
            elif isinstance(arg, ast.Call):
                assert ast.unparse(arg.func) == "_NOTICE_KINDS.get"
                assert ast.literal_eval(arg.args[1]) in kinds
            else:
                assert ast.literal_eval(arg) in kinds
    assert importers == {"ha/notices.py", "cli.py"}
