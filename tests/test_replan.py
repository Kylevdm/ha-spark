"""The ingress Replan route: the CLI's replan path, gated like every owner write."""
import asyncio
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from httpx import Response

from ha_spark.api.server import (
    _REPLAN_NOT_APPLIED_REASON,
    _REPLAN_OBSERVE_REASON,
    _REPLAN_REFUSED_REASON,
    AppState,
    build_app,
)
from ha_spark.config import Settings
from ha_spark.daemon_channel import DaemonChannel, Reply, action_lines
from ha_spark.devices.outcomes import ActionLine, ActionOutcome, unsupported
from tests.api_helpers import outside_ingress_client
from tests.authority_helpers import seed_authority, seed_settings
from tests.test_daemon_executor import await_result, running_daemon


def settings_at(path: Path) -> Settings:
    return Settings(ha_url="http://ha.test", ha_token="SECRET", db_path=str(path / "t.db"))


def ingress_state(tmp_path: Path, executor: DaemonChannel | None = None) -> AppState:
    return AppState(settings_at(tmp_path), tmp_path / "options.json", executor=executor)


@pytest.mark.parametrize("published", [False, True])
def test_replan_route_absent_outside_ingress(tmp_path: Path, published: bool) -> None:
    state = ingress_state(tmp_path)
    with outside_ingress_client(state, published) as client:
        response = client.post("/api/replan", json={}, headers={
            "X-Remote-User-Id": "owner",
            "X-HA-Spark-Request": "replan",
        })
    assert response.status_code == 404


@pytest.mark.parametrize("user", [None, "", "name with spaces", "a\nforged", "a" * 65])
def test_replan_requires_a_valid_user_id(tmp_path: Path, user: str | None) -> None:
    executor = AsyncMock(spec=DaemonChannel)
    app = build_app(ingress_state(tmp_path, executor), ingress_peer="testclient")
    # The custom header is valid, so the user id is the only reason to refuse.
    headers = {"X-HA-Spark-Request": "replan"}
    if user is not None:
        headers["X-Remote-User-Id"] = user
    with TestClient(app) as client:
        response = client.post("/api/replan", json={}, headers=headers)
    assert response.status_code == 403
    executor.submit.assert_not_called()


@pytest.mark.parametrize("headers,status", [
    ({}, 403),
    ({"X-HA-Spark-Request": "mode"}, 403),
    ({"X-HA-Spark-Request": "replan"}, 415),
    ({"X-HA-Spark-Request": "replan", "Content-Type": "text/plain"}, 415),
])
def test_replan_requires_the_custom_header_and_json(tmp_path: Path, headers: dict, status: int
                                                    ) -> None:
    executor = AsyncMock(spec=DaemonChannel)
    app = build_app(ingress_state(tmp_path, executor), ingress_peer="testclient")
    with TestClient(app) as client:
        response = client.post("/api/replan", content=b"{}",
                               headers={"X-Remote-User-Id": "owner", **headers})
    assert response.status_code == status
    executor.submit.assert_not_called()


async def test_replan_reaches_submit_with_the_ingress_user(tmp_path: Path) -> None:
    executor = AsyncMock(spec=DaemonChannel)
    executor.submit.return_value = Reply(lines=action_lines(["[SKIP] normal programming held"]))
    state = ingress_state(tmp_path, executor)
    state.plan_at = datetime(2026, 1, 1, 12, 30, tzinfo=UTC)
    app = build_app(state, ingress_peer="proxy")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("proxy", 1)),
                                 base_url="http://local") as client:
        response = await client.post("/api/replan", json={}, headers={
            "X-Remote-User-Id": "owner_1", "X-HA-Spark-Request": "replan",
        })
    assert response.status_code == 200
    assert response.json() == {
        "generated_at": state.plan_at.isoformat(),
        "lines": ["[SKIP] normal programming held"],
        # A plain [SKIP] string is an untyped line: unverified, never "applied".
        "outcome": "not_applied",
        "reason": _REPLAN_NOT_APPLIED_REASON,
    }
    executor.submit.assert_awaited_once_with("replan", ingress_user="owner_1")


async def test_replan_refuses_a_non_ingress_peer(tmp_path: Path) -> None:
    app = build_app(ingress_state(tmp_path), ingress_peer="proxy")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("spoof", 1)),
                                 base_url="http://local") as client:
        response = await client.post("/api/replan", json={}, headers={
            "X-Forwarded-For": "proxy", "X-Remote-User-Id": "owner",
            "X-HA-Spark-Request": "replan",
        })
    assert response.status_code == 403


def test_replan_without_an_executor_is_unavailable(tmp_path: Path) -> None:
    app = build_app(ingress_state(tmp_path), ingress_peer="testclient")
    with TestClient(app) as client:
        response = client.post("/api/replan", json={}, headers={
            "X-Remote-User-Id": "owner", "X-HA-Spark-Request": "replan",
        })
    assert response.status_code == 503
    assert response.json() == {"error": "no daemon executor"}


@pytest.mark.parametrize("error,status", [
    ("daemon stopped", 503),
    ("daemon request queue full", 503),
    ("configuration_repair", 503),
    ("daemon plan request failed", 500),
    ("device action refused", 500),
])
def test_replan_maps_channel_errors_to_fixed_text(tmp_path: Path, error: str, status: int) -> None:
    executor = AsyncMock(spec=DaemonChannel)
    executor.submit.return_value = Reply(error=error, text="SECRET-UPSTREAM", reasons=["SECRET"])
    app = build_app(ingress_state(tmp_path, executor), ingress_peer="testclient")
    with TestClient(app) as client:
        response = client.post("/api/replan", json={}, headers={
            "X-Remote-User-Id": "owner", "X-HA-Spark-Request": "replan",
        })
    assert response.status_code == status
    if error == "device action refused":
        # Step 4 of the precedence: a refused line is a typed not-applied.
        assert response.json() == {
            "error": "replan failed", "outcome": "not_applied",
            "reason": _REPLAN_REFUSED_REASON,
        }
    elif status == 500:
        # Any other error is fixed text; never the reply's own wording.
        assert response.json() == {"error": "replan failed"}
    else:
        assert response.json() == {"error": error}
    assert "SECRET-UPSTREAM" not in response.text


async def test_replan_reply_is_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ha_spark.api import server

    class Executor:
        async def submit(self, op, *, ingress_user=None):
            await asyncio.sleep(10)

    monkeypatch.setattr(server, "_MODE_REPLY_TIMEOUT_S", 0.01)
    app = build_app(ingress_state(tmp_path, Executor()), ingress_peer="proxy")  # type: ignore[arg-type]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("proxy", 1)),
                                base_url="http://local") as client:
        response = await client.post("/api/replan", json={}, headers={
            "X-Remote-User-Id": "owner_1", "X-HA-Spark-Request": "replan",
        })
    assert response.status_code == 504
    assert response.json() == {
        "error": "pending", "detail": "request queued; reload the plan", "outcome": "pending",
    }


@respx.mock
async def test_replan_through_the_route_writes_nothing_in_observe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    settings = Settings(
        ha_url="http://ha.test", ha_token="SECRET", db_path=str(tmp_path / "t.db"),
        agent_surface="on",
    )
    seed_settings(tmp_path, settings=settings)
    seed_authority(settings, "observe")
    respx.get(url__regex=r"http://ha.test/api/.*").mock(return_value=Response(200, json=[]))
    respx.post(url__regex=r"http://ha.test/api/.*").mock(return_value=Response(200, json=[]))
    with caplog.at_level("INFO"):
        async with running_daemon(settings, tmp_path, monkeypatch) as (state, calls, device, _):
            app = build_app(state, ingress_peer="proxy")
            before = len(calls)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=("proxy", 1)),
                base_url="http://local",
            ) as client:
                response = await await_result(client.post("/api/replan", json={}, headers={
                    "X-Remote-User-Id": "owner", "X-HA-Spark-Request": "replan",
                }), "Observe replan route reply")
            assert response.status_code == 200
            body = response.json()
            assert body["generated_at"] is not None
            assert any("[SIMULATE]" in line or "[SKIP]" in line for line in body["lines"])
            # A real scheduler reply from an Observe run: computed only,
            # whatever the [SKIP]/[SIMULATE] lines say (#639 step 5).
            assert body["outcome"] == "computed_only"
            assert body["reason"] == _REPLAN_OBSERVE_REASON
            # One request, one replan run; Observe writes nothing.
            assert len(calls) == before + 1
        device.apply.assert_not_called()
    # The request is logged under the HA user id, and nothing else of it.
    assert "Replan requested requester=owner" in caplog.text
    assert "SECRET" not in caplog.text


@respx.mock
async def test_replan_refused_line_is_a_typed_not_applied_through_the_real_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ha_spark.energy import scheduler

    settings = Settings(
        ha_url="http://ha.test", ha_token="SECRET", db_path=str(tmp_path / "t.db"),
        agent_surface="on",
    )
    seed_settings(tmp_path, settings=settings)
    seed_authority(settings, "optimise")
    respx.get(url__regex=r"http://ha.test/api/.*").mock(return_value=Response(200, json=[]))
    respx.post(url__regex=r"http://ha.test/api/.*").mock(return_value=Response(200, json=[]))
    async with running_daemon(settings, tmp_path, monkeypatch) as (state, calls, device, _):
        # The startup tick ran with fallback programming held, which leaves no
        # resident baseline; clear the held state so this replan reaches the
        # device, and make the device refuse the write it is asked for.
        monitor = scheduler.SocMonitor.load(settings)
        monitor.fallback_active = False
        monitor.recovery_blocked = False
        device.apply.return_value = [
            ActionLine("[REFUSED] charge window refused", ActionOutcome.REFUSED)
        ]
        app = build_app(state, ingress_peer="proxy")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("proxy", 1)),
            base_url="http://local",
        ) as client:
            response = await await_result(client.post("/api/replan", json={}, headers={
                "X-Remote-User-Id": "owner", "X-HA-Spark-Request": "replan",
            }), "refused replan route reply")
        assert response.status_code == 500
        assert response.json() == {
            "error": "replan failed", "outcome": "not_applied",
            "reason": _REPLAN_REFUSED_REASON,
        }
        device.apply.assert_awaited()


def _typed_replan_response(
    tmp_path: Path, reply: Reply
) -> tuple[int, dict[str, object]]:
    executor = AsyncMock(spec=DaemonChannel)
    executor.submit.return_value = reply
    app = build_app(ingress_state(tmp_path, executor), ingress_peer="testclient")
    with TestClient(app) as client:
        response = client.post("/api/replan", json={}, headers={
            "X-Remote-User-Id": "owner", "X-HA-Spark-Request": "replan",
        })
    return response.status_code, response.json()


def test_replan_outcome_is_applied_only_with_verified_lines(tmp_path: Path) -> None:
    reply = Reply(
        operating_mode="optimise",
        lines=action_lines([
            ActionLine("[APPLIED] charge window", ActionOutcome.VERIFIED),
            ActionLine("[SKIP] current unchanged", ActionOutcome.UNCHANGED_VERIFIED),
        ]),
    )
    status, body = _typed_replan_response(tmp_path, reply)
    assert status == 200
    assert body["outcome"] == "applied"
    assert body["reason"] is None
    # The 200 body keeps its existing lines field.
    assert body["lines"] == ["[APPLIED] charge window", "[SKIP] current unchanged"]


@pytest.mark.parametrize("mode", [None, "authority_unknown", "optimise"])
@pytest.mark.parametrize(
    "lines",
    [
        [],
        ["[SKIP] charge setpoint unchanged"],
        [ActionLine("[APPLIED] charge window", ActionOutcome.VERIFIED),
         ActionLine("[FAILED] read-back", ActionOutcome.FAILED)],
        [ActionLine("[SIMULATE] charge window", ActionOutcome.SIMULATED)],
        [ActionLine("[APPLIED] charge window", ActionOutcome.VERIFIED),
         ActionLine("[BLOCKED] hold", ActionOutcome.BLOCKED)],
    ],
    ids=["no-lines", "plain-skip", "mixed", "simulated", "blocked"],
)
def test_replan_outcome_is_not_applied_without_fully_verified_lines(
    tmp_path: Path, mode: str | None, lines: list
) -> None:
    # A missing or unknown mode is not Observe, so the lines decide (step 8);
    # never "applied" with no lines, an unverified line or a mixed reply.
    status, body = _typed_replan_response(
        tmp_path, Reply(operating_mode=mode, lines=action_lines(lines))
    )
    assert status == 200
    assert body["outcome"] == "not_applied"
    assert body["reason"] == _REPLAN_NOT_APPLIED_REASON


@pytest.mark.parametrize(
    "lines",
    [
        ["[SKIP] charge setpoint unchanged"],
        [ActionLine("[APPLIED] charge window", ActionOutcome.VERIFIED)],
    ],
    ids=["plain-skip", "verified"],
)
def test_replan_outcome_is_computed_only_in_observe_whatever_the_lines(
    tmp_path: Path, lines: list
) -> None:
    status, body = _typed_replan_response(
        tmp_path, Reply(operating_mode="observe", lines=action_lines(lines))
    )
    assert status == 200
    assert body["outcome"] == "computed_only"
    assert body["reason"] == _REPLAN_OBSERVE_REASON


@pytest.mark.parametrize("shared_lines", [
    [ActionLine("[APPLIED] charge window", ActionOutcome.VERIFIED)],
    [],
], ids=["shared-applied", "shared-not-applied"])
def test_replan_outcome_is_combined_for_a_joined_request(
    tmp_path: Path, shared_lines: list
) -> None:
    # Step 6: the join flag comes from the channel; the shared reply's own
    # verdict is the detail, and a joined request is never "applied" itself.
    status, body = _typed_replan_response(
        tmp_path, Reply(operating_mode="optimise", joined=True,
                        lines=action_lines(shared_lines))
    )
    assert status == 200
    assert body["outcome"] == "combined"
    assert body["reason"] == ("applied" if shared_lines else "not_applied")


@pytest.mark.parametrize(("joined", "outcome", "reason"), [
    (False, "not_applied", _REPLAN_NOT_APPLIED_REASON),
    (True, "combined", "not_applied"),
])
def test_replan_outcome_with_unsupported_line(
    tmp_path: Path, joined: bool, outcome: str, reason: str
) -> None:
    reply = Reply(operating_mode="optimise", joined=joined, lines=action_lines([unsupported("x")]))
    status, body = _typed_replan_response(tmp_path, reply)
    assert status == 200
    assert body["outcome"] == outcome
    assert body["reason"] == reason


def test_replan_observe_wins_over_a_joined_request(tmp_path: Path) -> None:
    # Step 5 precedes step 6: a joined run that executed in Observe is computed only.
    status, body = _typed_replan_response(
        tmp_path, Reply(operating_mode="observe", joined=True,
                        lines=action_lines(["[SKIP] charge setpoint unchanged"]))
    )
    assert status == 200
    assert body["outcome"] == "computed_only"


def test_replan_reason_never_copies_reply_text(tmp_path: Path) -> None:
    # The reason is a closed set of route constants; reply text, line text and
    # reply reasons never reach it. (The existing `lines` field still carries
    # the reply's line texts, unchanged.)
    reply = Reply(
        text="SECRET-UPSTREAM", reasons=["SECRET-REASON"], operating_mode="optimise",
        lines=action_lines([ActionLine("SECRET-LINE", ActionOutcome.VERIFIED)]),
    )
    status, body = _typed_replan_response(tmp_path, reply)
    assert status == 200
    assert body["outcome"] == "applied"
    assert body["reason"] is None
    reply = Reply(
        text="SECRET-UPSTREAM", reasons=["SECRET-REASON"], operating_mode="optimise",
        lines=action_lines(["SECRET-LINE"]),
    )
    status, body = _typed_replan_response(tmp_path, reply)
    assert status == 200
    assert body["outcome"] == "not_applied"
    assert body["reason"] == _REPLAN_NOT_APPLIED_REASON
    assert "SECRET" not in str(body["reason"])


@respx.mock
async def test_replan_mode_moving_during_the_run_leaves_the_lines_to_decide(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mode read after the run can call a verified write "nothing was written".

    The site mode moves to Observe while the replan run is in flight (an owner
    request, or the integration on a native site): the run's own mode is then
    not safely known, so the reply carries no mode and the lines decide — a
    verified line is never reported as computed only.
    """
    from ha_spark.energy import scheduler

    settings = Settings(
        ha_url="http://ha.test", ha_token="SECRET", db_path=str(tmp_path / "t.db"),
        agent_surface="on",
    )
    seed_settings(tmp_path, settings=settings)
    seed_authority(settings, "optimise")
    respx.get(url__regex=r"http://ha.test/api/.*").mock(return_value=Response(200, json=[]))
    respx.post(url__regex=r"http://ha.test/api/.*").mock(return_value=Response(200, json=[]))
    async with running_daemon(settings, tmp_path, monkeypatch) as (state, calls, device, _):
        # Clear the held state so this replan reaches the device and verifies.
        monitor = scheduler.SocMonitor.load(settings)
        monitor.fallback_active = False
        monitor.recovery_blocked = False
        device.apply.return_value = [
            ActionLine("[APPLIED] charge window", ActionOutcome.VERIFIED)
        ]
        # The startup tick ran unwrapped; the next run (this replan) flips the
        # committed mode to Observe before it returns to the tick.
        original = scheduler.run_once

        async def flip_mode_during_run(s, **kwargs):
            result = await original(s, **kwargs)
            store = state.executor.authority
            store.save(store.state.model_copy(update={"committed_mode": "observe"}))
            return result

        monkeypatch.setattr(scheduler, "run_once", flip_mode_during_run)
        app = build_app(state, ingress_peer="proxy")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("proxy", 1)),
            base_url="http://local",
        ) as client:
            response = await await_result(client.post("/api/replan", json={}, headers={
                "X-Remote-User-Id": "owner", "X-HA-Spark-Request": "replan",
            }), "mode-moved replan route reply")
        assert response.status_code == 200
        body = response.json()
        assert body["outcome"] == "applied"
        assert body["reason"] is None
        device.apply.assert_awaited()
