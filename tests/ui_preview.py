"""Read-only, loopback ingress preview backed by synthetic API responses."""

import argparse
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.responses import JSONResponse
from starlette.datastructures import QueryParams
from starlette.types import ASGIApp, Receive, Scope, Send
from uvicorn import Server

from ha_spark.api.server import AppState, _PeerGate, build_app, make_server
from ha_spark.config import Settings

HOST = "127.0.0.1"
FIXTURE_ROOT = Path(__file__).parent / "fixtures" / "ui"
FIXED_TIME = datetime(2026, 1, 16, 12, tzinfo=UTC)
TIMEZONE = "Europe/London"
PREVIOUS_DAY = (FIXED_TIME.date() - timedelta(days=1)).isoformat()
PREVIOUS_WEEK = (FIXED_TIME.date() - timedelta(days=FIXED_TIME.weekday() + 7)).isoformat()


def scenarios() -> tuple[str, ...]:
    return tuple(sorted(path.name for path in FIXTURE_ROOT.iterdir() if path.is_dir()))


_GET_FIXTURES = {
    "/api/health": "health",
    "/api/status": "status",
    "/api/activity": "activity",
    "/api/savings": "savings",
    "/api/plan": "plan",
    "/api/mode": "mode",
    "/api/carbon": "carbon",
    # A file named config.json anywhere else looks like a stray add-on manifest.
    "/api/config": "configuration",
    "/api/facts": "facts",
    "/api/api-clients": "api-clients",
    "/api/meter-history": "meter-history",
    "/api/statistics/repair": "statistics-repair",
}


def _history_fixture(query: QueryParams, horizon_start: str | None) -> str | None:
    # Match complete queries, including bounds: never show the same data under a different date.
    match sorted(query.multi_items()):
        case [("resolution", "slot")]:
            return "history-slot"
        case [("resolution", "slot"), ("to", end)] if end == horizon_start:
            return "history-slot"
        case [("range", "day"), ("resolution", "hour")]:
            return "history-day"
        case [("range", "day"), ("resolution", "slot")]:
            return "history-day-slot"
        case [("range", "week")]:
            return "history-week"
        case [("at", at), ("range", "week")] if at == PREVIOUS_WEEK:
            return "history-previous-week"
        case _:
            return None


def preview_settings(directory: Path) -> Settings:
    # Only code-owned constants and model defaults: bypass BaseSettings' source loading
    # entirely, including .env (equivalent to env_file=None) and process credentials.
    return Settings.model_construct(
        ha_url="http://ha.test", ha_token="preview-dummy", db_path=str(directory / "preview.db"),
        timezone=TIMEZONE,
    )


def build_preview(directory: Path, scenario: str = "base") -> ASGIApp:
    if scenario not in scenarios():
        raise ValueError("unknown preview scenario")
    payloads = {
        path.stem: json.loads(path.read_bytes())
        for source in dict.fromkeys(("base", scenario))
        for path in (FIXTURE_ROOT / source).glob("*.json")
    }
    # Both fixtures cover the same elapsed half-hours. Reuse the Day range metadata
    # with the half-hour measurements used in Plan, rather than duplicate the rows.
    payloads.setdefault("history-day-slot", {**payloads["history-day"], **payloads["history-slot"]})
    timeline = payloads["plan"].get("timeline")
    horizon_start = timeline["horizon_start"] if timeline is not None else None
    state = AppState(preview_settings(directory), directory / "options.json")
    ingress = build_app(state, ingress_peer=HOST)

    async def fixtures(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith("/api/"):
            await ingress(scope, receive, send)
            return
        headers = {"Cache-Control": "no-store"}
        if scope["method"] != "GET":
            response = JSONResponse({"error": "preview is read-only"}, 405, headers=headers)
        else:
            path = scope["path"]
            query = QueryParams(scope["query_string"])
            if path == "/api/history":
                name = _history_fixture(query, horizon_start)
            elif path == "/api/activity" and query.multi_items() == [("day", PREVIOUS_DAY)]:
                name = "activity-previous-day"
            else:
                name = _GET_FIXTURES.get(path) if not query else None
            preview = None
            if path == "/api/mode/manual-preview" and list(query) == ["duration"]:
                durations = query.getlist("duration")
                if len(durations) == 1:
                    preview = payloads.get("manual-preview", {}).get(durations[0])
            if preview is not None:
                response = JSONResponse(preview, headers=headers)
            elif name is not None and name in payloads:
                response = JSONResponse(payloads[name], headers=headers)
            else:
                response = JSONResponse(
                    {"error": "preview fixture not found"}, 404, headers=headers,
                )
        await response(scope, receive, send)

    return _PeerGate(fixtures, peer=HOST)


def preview_server(directory: Path, scenario: str, port: int) -> Server:
    server = make_server(build_preview(directory, scenario), HOST, port)
    # Uvicorn must not rewrite the socket peer before the ingress gates see it.
    server.config.proxy_headers = False
    return server


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=scenarios(), default="base")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="ha-spark-ui-") as tmp:
        server = preview_server(Path(tmp), args.scenario, args.port)
        print(f"ha-spark UI preview ({args.scenario}): http://{HOST}:{args.port}/", flush=True)
        server.run()


if __name__ == "__main__":
    main()
