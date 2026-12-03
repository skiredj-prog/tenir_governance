"""Local operator-cockpit smoke test for the hardened R5 server.

Covers the unauthenticated health check, a 401 on /api/v1/state without a
bearer token, a 200 on that route with the token, and the cockpit page
served from the API origin. The extra cases lock the shadow, ledger,
ceremony, and ENFORCE contracts the page depends on.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

TOKEN = "cockpit-smoke-token-0123456789abcdef"
OPERATOR = "operator-1"
SECRET = "cockpit-smoke-oath-secret-0123456789"

_LEDGER_DIR = tempfile.mkdtemp(prefix="tenir-cockpit-smoke-")
os.environ["TENIR_API_TOKEN"] = TOKEN
os.environ["TENIR_OPERATOR_ID"] = OPERATOR
os.environ["OATH_SECRET"] = SECRET
os.environ["TENIR_MODE"] = "SHADOW_PASSIVE"
os.environ["LEDGER_PATH"] = str(Path(_LEDGER_DIR) / "ledger.jsonl")
os.environ["NEO4J_PASSWORD"] = ""
os.environ["OLLAMA_MODEL"] = "grammar"
os.environ["TENIR_CORS_ORIGINS"] = ""
# TestClient sends Host: testserver, also on WebSocket. Loopback is always allowed.
os.environ["TENIR_ALLOWED_HOSTS"] = "testserver"

_R5_ROOT = Path(__file__).resolve().parents[1] / "r5_hardened" / "IRON_OMEGA_R5"
sys.path.insert(0, str(_R5_ROOT))
try:
    from r5_hardened.IRON_OMEGA_R5 import r5_server
finally:
    try:
        sys.path.remove(str(_R5_ROOT))
    except ValueError:
        pass

from fastapi.testclient import TestClient


def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKEN}"}


def _runtime_object() -> dict:
    path = Path(__file__).resolve().parents[1] / "tenir_kernel" / "examples" / "quickstart_runtime_object.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["scores"]["pressure"] = 0.5
    payload["scores"]["velocity"] = 0.5
    payload["scores"]["capacity"] = 0.8
    payload["scores"]["option_space"] = 0.75
    payload["identity"]["unit_name"] = OPERATOR
    payload["trace"]["trace_id"] = "cockpit-smoke"
    payload["timestamp_utc"] = "2026-11-25T00:00:00Z"
    return payload


def _ws_protocol(token: str) -> str:
    encoded = base64.urlsafe_b64encode(token.encode("utf-8")).decode("ascii").rstrip("=")
    return f"bearer.b64url.{encoded}"


@pytest.fixture(scope="module")
def client():
    with TestClient(r5_server.app) as test_client:
        yield test_client


def test_health_is_open(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_state_requires_bearer_token(client):
    missing = client.get("/api/v1/state")
    assert missing.status_code == 401
    wrong = client.get("/api/v1/state", headers={"Authorization": "Bearer not-the-token"})
    assert wrong.status_code == 401
    assert TOKEN not in missing.text


def test_state_with_token(client):
    response = client.get("/api/v1/state", headers=_auth())
    assert response.status_code == 200
    body = response.json()
    assert body["mode"] == "SHADOW_PASSIVE"
    assert "entry_count" in body


def test_cockpit_page_is_served_from_the_api_origin(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    page = response.text
    assert "Cockpit" in page
    assert "Forensics" in page
    assert "Ceremony" in page
    assert "TENIR_API_TOKEN" in page
    assert "TENIR_OPERATOR_ID" in page
    assert "runtime_object" in page
    assert "http://localhost:8000" not in page
    assert "innerHTML" not in page
    assert "insertAdjacentHTML" not in page
    policy = response.headers["content-security-policy"]
    assert "script-src 'nonce-" in policy
    assert "unsafe-eval" not in policy
    assert "connect-src 'self';" in policy
    for other_port in ("127.0.0.1:*", "localhost:*", "[::1]:*"):
        assert other_port not in policy
    nonce = policy.split("nonce-", 1)[1].split("'", 1)[0]
    assert f'nonce="{nonce}"' in page
    remembered = page.split("function rememberSession()", 1)[1].split("function loadSession()", 1)[0]
    assert "jwtInp" not in remembered
    alias = client.get("/cockpit")
    assert alias.status_code == 200
    assert "Operator Cockpit" in alias.text or "Cockpit" in alias.text


def test_shadow_passive_adjudication_ledger_and_ceremony(client):
    adjudicated = client.post(
        "/api/v1/adjudicate",
        headers=_auth(),
        json={"runtime_object": _runtime_object(), "actor_ref": OPERATOR, "case_id": "cockpit-smoke"},
    )
    assert adjudicated.status_code == 200, adjudicated.text
    verdict = adjudicated.json()
    assert verdict["operating_mode"] == "SHADOW_PASSIVE"
    assert verdict["schema_version"] == "1.2"
    assert verdict["entry_id"]

    narrative = client.post(
        "/api/v1/adjudicate",
        headers=_auth(),
        json={"raw_input": "query the research project status"},
    )
    assert narrative.status_code == 200, narrative.text

    recent = client.get("/api/v1/ledger/recent?n=10", headers=_auth())
    assert recent.status_code == 200
    entries = recent.json()
    assert isinstance(entries, list) and entries
    assert entries[-1]["entry_hash"]

    verified = client.get("/api/v1/ledger/verify", headers=_auth())
    assert verified.status_code == 200
    report = verified.json()
    assert report["valid"] is True
    assert report["entry_count"] >= 1

    rejected = client.post(
        "/api/v1/oath/sign",
        headers=_auth(),
        json={"operator_id": "someone-else"},
    )
    assert rejected.status_code == 403

    signed = client.post(
        "/api/v1/oath/sign",
        headers=_auth(),
        json={"operator_id": OPERATOR},
    )
    assert signed.status_code == 200, signed.text
    oath = signed.json()
    assert oath["nonce"] and oath["timestamp"] and oath["signature"]

    transition = client.post(
        "/api/v1/transition",
        headers=_auth(),
        json={
            "operator_id": OPERATOR,
            "target_mode": "SHADOW_CRITICAL",
            "oath_text": oath["oath_text"],
            "oath_signature": oath["signature"],
            "nonce": oath["nonce"],
            "timestamp": oath["timestamp"],
        },
    )
    assert transition.status_code == 200, transition.text
    assert transition.json()["to_mode"] == "SHADOW_CRITICAL"
    assert client.get("/api/v1/state", headers=_auth()).json()["mode"] == "SHADOW_CRITICAL"


def test_enforce_rejects_raw_input_and_accepts_runtime_object(client):
    previous = r5_server.app.state.mode
    r5_server.app.state.mode = "ENFORCE"
    try:
        rejected = client.post(
            "/api/v1/adjudicate",
            headers=_auth(),
            json={"raw_input": "query the research project status"},
        )
        assert rejected.status_code == 422
        assert "runtime_object" in rejected.text
        accepted = client.post(
            "/api/v1/adjudicate",
            headers=_auth(),
            json={"runtime_object": _runtime_object(), "actor_ref": OPERATOR},
        )
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["operating_mode"] == "ENFORCE"
        assert accepted.json()["schema_version"] == "1.2"
    finally:
        r5_server.app.state.mode = previous


def test_websocket_requires_the_bearer_subprotocol(client):
    with pytest.raises(Exception):
        with client.websocket_connect("/ws/vps") as socket:
            socket.receive_json()

    with client.websocket_connect("/ws/vps", subprotocols=[_ws_protocol(TOKEN)]) as socket:
        frame = socket.receive_json()
    assert frame["type"] == "CONNECTED"


# --- Review fixes (CH-10, 2/12/2026): non-ASCII credentials, WebSocket Origin
# and subprotocol selection. None of these cases may answer 500.

from starlette.websockets import WebSocketDisconnect  # noqa: E402


def test_non_ascii_bearer_is_401_not_500(client):
    response = client.get(
        "/api/v1/state",
        headers={"Authorization": b"Bearer \xe9" + b"x" * 40},
    )
    assert response.status_code == 401


@pytest.mark.parametrize("operator_id", ["op\u00e9rateur", "\ud800"])
def test_non_ascii_operator_is_403_not_500(client, operator_id):
    body = json.dumps({"operator_id": operator_id})
    response = client.post(
        "/api/v1/oath/sign",
        headers={**_auth(), "Content-Type": "application/json"},
        content=body.encode("utf-8"),
    )
    assert response.status_code == 403, response.text


def test_transition_with_non_ascii_oath_fields_is_403_not_500(client):
    current = client.get("/api/v1/state", headers=_auth()).json()["mode"]
    target = "SHADOW_OFF" if current != "SHADOW_OFF" else "SHADOW_PASSIVE"
    response = client.post(
        "/api/v1/transition",
        headers={**_auth(), "Content-Type": "application/json"},
        content=json.dumps(
            {
                "operator_id": OPERATOR,
                "target_mode": target,
                "oath_text": "\ud800",
                "oath_signature": "sign\u00e9\ud800",
                "nonce": "nonce-\u00e9",
                "timestamp": "2026-11-25T00:00:00Z",
            }
        ).encode("utf-8"),
    )
    assert response.status_code == 403, response.text
    assert client.get("/api/v1/state", headers=_auth()).json()["mode"] == current


def test_websocket_non_ascii_token_is_refused_not_500(client):
    with pytest.raises(WebSocketDisconnect) as refused:
        with client.websocket_connect("/ws/vps", subprotocols=[_ws_protocol("\u00e9" * 40)]) as socket:
            socket.receive_json()
    assert refused.value.code == 1008


@pytest.mark.parametrize("origin", ["http://evil.example", "null", "https://127.0.0.1.evil.example"])
def test_websocket_refuses_a_non_loopback_origin_even_with_the_token(client, origin):
    with pytest.raises(WebSocketDisconnect) as refused:
        with client.websocket_connect(
            "/ws/vps", subprotocols=[_ws_protocol(TOKEN)], headers={"Origin": origin}
        ) as socket:
            socket.receive_json()
    assert refused.value.code == 1008


@pytest.mark.parametrize("origin", ["http://127.0.0.1:8000", "http://localhost:9", "http://[::1]:8000"])
def test_websocket_accepts_a_loopback_origin(client, origin):
    with client.websocket_connect(
        "/ws/vps", subprotocols=[_ws_protocol(TOKEN)], headers={"Origin": origin}
    ) as socket:
        assert socket.receive_json()["type"] == "CONNECTED"


def test_websocket_selects_the_plain_protocol_so_the_token_is_not_echoed(client):
    with client.websocket_connect(
        "/ws/vps", subprotocols=[r5_server.WS_SELECTED_PROTOCOL, _ws_protocol(TOKEN)]
    ) as socket:
        assert socket.accepted_subprotocol == r5_server.WS_SELECTED_PROTOCOL
        assert socket.receive_json()["type"] == "CONNECTED"


def test_websocket_still_echoes_a_lone_bearer_protocol_for_older_clients(client):
    protocol = _ws_protocol(TOKEN)
    with client.websocket_connect("/ws/vps", subprotocols=[protocol]) as socket:
        assert socket.accepted_subprotocol == protocol


def test_websocket_does_not_accept_the_plain_protocol_without_a_token(client):
    with pytest.raises(WebSocketDisconnect) as refused:
        with client.websocket_connect(
            "/ws/vps", subprotocols=[r5_server.WS_SELECTED_PROTOCOL]
        ) as socket:
            socket.receive_json()
    assert refused.value.code == 1008


# Host allowlist: a page on another name that resolves to 127.0.0.1 (DNS
# rebinding) is refused before any route, even with the right token.
_FOREIGN_HOSTS = [
    "attacker.example",
    "attacker.example:8000",
    "127.0.0.1.attacker.example",
    "localhost.attacker.example:8000",
    "localhost.",
    "evil@127.0.0.1",
    "127.0.0.1:notaport",
    "127.0.0.1:8000/path",
    "*",
]


@pytest.mark.parametrize("host", _FOREIGN_HOSTS)
@pytest.mark.parametrize("path", ["/", "/health", "/api/v1/state"])
def test_foreign_host_is_refused_before_any_route(client, host, path):
    response = client.get(path, headers={**_auth(), "Host": host})
    assert response.status_code == 400
    assert response.text == "Host not allowed"
    assert "Content-Security-Policy" not in response.headers


@pytest.mark.parametrize(
    "host", ["127.0.0.1:8000", "localhost", "LOCALHOST:8000", "[::1]:8000", "testserver"]
)
def test_loopback_and_configured_hosts_are_accepted(client, host):
    response = client.get("/api/v1/state", headers={**_auth(), "Host": host})
    assert response.status_code == 200


def test_foreign_host_cannot_open_the_websocket_even_with_the_token(client):
    with pytest.raises(WebSocketDisconnect) as refused:
        with client.websocket_connect(
            "/ws/vps",
            subprotocols=[_ws_protocol(TOKEN)],
            headers={"Host": "attacker.example:8000"},
        ) as socket:
            socket.receive_json()
    assert refused.value.code == 1008
    assert refused.value.reason == "Host not allowed"


def test_a_configured_host_does_not_widen_the_websocket_origin_check(client):
    with pytest.raises(WebSocketDisconnect) as refused:
        with client.websocket_connect(
            "/ws/vps", subprotocols=[_ws_protocol(TOKEN)], headers={"Origin": "http://testserver"}
        ) as socket:
            socket.receive_json()
    assert refused.value.code == 1008
    assert refused.value.reason == "Origin not allowed"


async def _drive_host_check(headers, scope_type="http"):
    reached = []

    async def inner(scope, receive, send):
        reached.append(scope["type"])

    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    middleware = r5_server.HostAllowlistMiddleware(inner, r5_server._parse_allowed_hosts(""))
    await middleware({"type": scope_type, "headers": headers}, receive, send)
    return reached, sent


@pytest.mark.parametrize(
    "headers",
    [
        [],
        [(b"host", b"127.0.0.1:8000"), (b"host", b"127.0.0.1:8000")],
        [(b"host", b"127.0.0.1:8000"), (b"host", b"attacker.example")],
        [(b"host", "l\u043ecalhost".encode("utf-8"))],
        [(b"host", b"")],
    ],
    ids=["missing", "duplicate", "conflicting", "non-ascii", "empty"],
)
def test_host_check_refuses_missing_duplicate_or_non_ascii_host(headers):
    import asyncio

    reached, sent = asyncio.run(_drive_host_check(headers))
    assert reached == []
    assert sent[0]["type"] == "http.response.start" and sent[0]["status"] == 400
    reached, sent = asyncio.run(_drive_host_check(headers, scope_type="websocket"))
    assert reached == []
    assert sent == [{"type": "websocket.close", "code": 1008, "reason": "Host not allowed"}]


def test_host_check_passes_lifespan_and_an_allowed_host_through():
    import asyncio

    reached, sent = asyncio.run(_drive_host_check([(b"host", b"[::1]:8000")]))
    assert reached == ["http"] and sent == []
    reached, sent = asyncio.run(_drive_host_check([], scope_type="lifespan"))
    assert reached == ["lifespan"] and sent == []


def test_allowed_hosts_setting_adds_names_to_loopback():
    allowed = r5_server._parse_allowed_hosts(" Tenir-Middleware , 10.0.0.5, [fd00::1] ")
    assert allowed == r5_server._LOOPBACK_HOSTS | {"tenir-middleware", "10.0.0.5", "fd00::1"}
    assert r5_server._parse_allowed_hosts("") == r5_server._LOOPBACK_HOSTS


@pytest.mark.parametrize(
    "raw", ["*", "*.example", "http://tenir", "tenir:8000", "tenir/x", "a..b", "-tenir", "fd00::1", "[::1"]
)
def test_allowed_hosts_setting_refuses_wildcards_ports_and_malformed_names(raw):
    with pytest.raises(RuntimeError, match="TENIR_ALLOWED_HOSTS"):
        r5_server._parse_allowed_hosts(raw)
