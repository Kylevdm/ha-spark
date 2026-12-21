"""Every reply on the ingress no-store paths carries Cache-Control: no-store (#910)."""

import pytest
from fastapi.testclient import TestClient

from ha_spark.api import server
from tests.api_helpers import agent_state

# (path, a method none of that path's routes supports)
WRONG_METHODS = (
    ("/api/facts", "DELETE"),
    ("/api/facts/remove", "GET"),
    ("/api/api-clients", "DELETE"),
    ("/api/api-clients/revoke", "GET"),
    ("/api/meter-history", "POST"),
    ("/api/meter-history/pull", "GET"),
    ("/api/mode/manual-preview", "POST"),
)


@pytest.fixture
def client(tmp_path):
    with TestClient(server.build_app(agent_state(tmp_path), ingress_peer="testclient")) as c:
        yield c


@pytest.mark.parametrize("path,method", WRONG_METHODS)
def test_wrong_method_405_is_no_store(client, path, method):
    """The router's 405 keeps its body and Allow header and gains the header."""
    response = client.request(method, path)
    assert response.status_code == 405
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json() == {"detail": "Method Not Allowed"}
    assert response.headers["allow"]


def test_router_matched_trailing_newline_405_is_no_store(client):
    """The router's ``$`` pattern matches before a trailing newline; so does the header."""
    response = client.request("DELETE", "/api/facts%0A")
    assert response.status_code == 405
    assert response.headers["Cache-Control"] == "no-store"


def test_other_api_paths_do_not_gain_the_header(client):
    """A wrong-method 405 elsewhere on /api still has no Cache-Control."""
    response = client.post("/api/health")
    assert response.status_code == 405
    assert "cache-control" not in response.headers


def test_peer_rejection_on_trailing_newline_path_is_no_store(tmp_path):
    """The gates classify the router-matched newline form the same way."""
    app = server.build_app(agent_state(tmp_path), ingress_peer="ingress-peer")
    with TestClient(app) as other_peer:
        response = other_peer.request("DELETE", "/api/facts%0A")
    assert response.status_code == 403
    assert response.json() == {"error": "forbidden"}
    assert response.headers["Cache-Control"] == "no-store"


def test_no_store_layer_is_innermost(tmp_path):
    """Every gate runs before the header layer, which only sees admitted requests."""
    app = server.build_app(agent_state(tmp_path), ingress_peer="testclient")
    assert [m.cls for m in app.user_middleware][-1] is server._NoStoreHeaders


async def test_one_shot_header_iterable_keeps_every_header():
    """A generator of headers is read once; order, duplicates and the original survive."""
    original = [(b"content-type", b"application/json"), (b"allow", b"GET"), (b"vary", b"a"),
                (b"vary", b"b")]
    start = {"type": "http.response.start", "status": 405, "headers": iter(original)}
    sent = []

    async def app(scope, receive, send):
        await send(start)

    async def send(message):
        sent.append(message)

    await server._NoStoreHeaders(app)({"type": "http", "path": "/api/facts"}, None, send)
    assert sent[0]["headers"] == [*original, (b"cache-control", b"no-store")]
    assert sent[0] is not start and start["status"] == 405
