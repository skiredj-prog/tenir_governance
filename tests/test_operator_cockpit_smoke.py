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

if os.environ.get("TENIR_REQUIRE_R5") == "1":
    # Gate 3 sets TENIR_REQUIRE_R5=1: a missing dependency fails the run
    # instead of skipping this module while the gate stays green.
    import fastapi  # noqa: F401
    import httpx  # noqa: F401
else:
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


# ─── Final review of #148: findings closed in this branch ────────────────────


def _transition(client, target):
    oath = client.post("/api/v1/oath/sign", headers=_auth(), json={"operator_id": OPERATOR}).json()
    response = client.post(
        "/api/v1/transition",
        headers=_auth(),
        json={
            "operator_id": OPERATOR,
            "target_mode": target,
            "oath_text": oath["oath_text"],
            "oath_signature": oath["signature"],
            "nonce": oath["nonce"],
            "timestamp": oath["timestamp"],
        },
    )
    return oath, response


def test_a_ledger_with_a_signed_transition_reloads_after_a_restart(client):
    current = client.get("/api/v1/state", headers=_auth()).json()["mode"]
    oath, response = _transition(client, "SHADOW_PASSIVE" if current == "SHADOW_CRITICAL" else "SHADOW_CRITICAL")
    assert response.status_code == 200, response.text
    lines = [json.loads(line) for line in Path(os.environ["LEDGER_PATH"]).read_text().splitlines() if line.strip()]
    signed = [entry for entry in lines if entry.get("override_signature")]
    assert signed, "the ledger must hold at least one signed transition for this check"
    # The server builds its ledger this way at startup.
    reloaded = r5_server.DistributedLedger(ledger_path=os.environ["LEDGER_PATH"])
    assert reloaded.recover_last_mode(default="SHADOW_OFF") == signed[-1]["transition_to_mode"]
    assert signed[-1]["transition_to_mode"] == response.json()["to_mode"]
    used = reloaded.recover_used_nonces()
    assert {entry["override_nonce"] for entry in signed} <= used
    restarted = r5_server.KeyCeremony(SECRET, used_nonces=used)
    replay = dict(oath)
    assert restarted.verify_oath(
        oath_text=replay["oath_text"],
        signature=replay["signature"],
        epoch_id=int(replay["epoch_id"]),
        operator_id=OPERATOR,
        nonce=signed[-1]["override_nonce"],
        timestamp=replay["timestamp"],
    ) is False


@pytest.mark.parametrize("timestamp", ["0001-01-01T00:00:00+00:01", "9999-12-31T23:59:59-00:01"])
def test_out_of_range_oath_timestamp_is_403_not_500(client, timestamp):
    current = client.get("/api/v1/state", headers=_auth()).json()["mode"]
    response = client.post(
        "/api/v1/transition",
        headers=_auth(),
        json={
            "operator_id": OPERATOR,
            "target_mode": "SHADOW_PASSIVE" if current == "SHADOW_CRITICAL" else "SHADOW_CRITICAL",
            "oath_text": "x",
            "oath_signature": "0" * 64,
            "nonce": "edge-" + timestamp[:4],
            "timestamp": timestamp,
        },
    )
    assert response.status_code == 403, response.text


@pytest.mark.parametrize("variable", ["TENIR_API_TOKEN", "OATH_SECRET"])
def test_the_published_placeholder_secrets_refuse_to_start(tmp_path, variable):
    import subprocess

    env = dict(os.environ)
    env[variable] = "replace-with-a-random-secret-at-least-32-characters"
    env["LEDGER_PATH"] = str(tmp_path / "ledger.jsonl")
    env["PYTHONPATH"] = str(_R5_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    script = (
        "import asyncio\n"
        "from r5_hardened.IRON_OMEGA_R5 import r5_server\n"
        "async def main():\n"
        "    async with r5_server.lifespan(r5_server.app):\n"
        "        pass\n"
        "asyncio.run(main())\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(Path(__file__).resolve().parents[1]),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode != 0
    assert f"{variable} still holds the .env.example placeholder" in result.stderr
    assert not (tmp_path / "ledger.jsonl").exists()


def test_cockpit_page_cannot_be_held_by_its_opener(client):
    response = client.get("/")
    assert response.headers["Cross-Origin-Opener-Policy"] == "same-origin"
    assert response.headers["Cross-Origin-Resource-Policy"] == "same-origin"


def _ws_scope(protocol_lines):
    headers = [(b"host", b"127.0.0.1:8000")]
    headers += [(b"sec-websocket-protocol", line.encode("ascii")) for line in protocol_lines]
    return {"type": "websocket", "path": "/ws/vps", "headers": headers, "query_string": b""}


@pytest.mark.parametrize("order", ["bearer-first", "plain-first"])
def test_a_protocol_offer_split_over_two_header_lines_is_one_list(order):
    from starlette.websockets import WebSocket

    lines = [_ws_protocol(TOKEN), r5_server.WS_SELECTED_PROTOCOL]
    if order == "plain-first":
        lines.reverse()

    async def receive():
        return {"type": "websocket.connect"}

    async def send(message):
        return None

    socket = WebSocket(_ws_scope(lines), receive, send)
    supplied, selected = r5_server._websocket_credentials(socket)
    assert supplied == TOKEN
    assert selected == r5_server.WS_SELECTED_PROTOCOL


def test_only_the_canonical_base64url_spelling_of_the_token_is_accepted():
    canonical = _ws_protocol(TOKEN)[len("bearer.b64url."):]
    assert r5_server._decode_b64url_token(canonical) == TOKEN
    variants = [
        canonical[:10] + "!!" + canonical[10:],
        canonical + "=",
        canonical + "A",
        " " + canonical,
        "",
    ]
    for variant in variants:
        assert r5_server._decode_b64url_token(variant) == "", variant
    # "YWI" is the canonical spelling of "ab"; "YWJ" sets unused trailing bits.
    assert r5_server._decode_b64url_token("YWI") == "ab"
    assert r5_server._decode_b64url_token("YWJ") == ""


def test_a_non_canonical_token_spelling_cannot_open_the_websocket(client):
    canonical = _ws_protocol(TOKEN)
    variant = canonical[:24] + "!!" + canonical[24:]
    with pytest.raises(WebSocketDisconnect) as refused:
        with client.websocket_connect("/ws/vps", subprotocols=[variant]) as socket:
            socket.receive_json()
    assert refused.value.code == 1008


@pytest.mark.parametrize(
    "frame",
    ["[]", "1", '"text"', '{"type":"OPERATOR_NOTE","payload":"x"}', '{"type":"OPERATOR_NOTE","payload":{"note":{"a":1}}}'],
)
def test_a_frame_that_is_not_an_object_gets_an_error_and_the_socket_stays_open(client, frame):
    with client.websocket_connect("/ws/vps", subprotocols=[_ws_protocol(TOKEN)]) as socket:
        assert socket.receive_json()["type"] == "CONNECTED"
        socket.send_text(frame)
        if "OPERATOR_NOTE" in frame and "payload\":{" in frame:
            # A non-string note is ignored without a broadcast.
            pass
        else:
            assert socket.receive_json()["type"] == "ERROR"
        socket.send_text('{"type":"PING","payload":{}}')
        assert socket.receive_json()["type"] == "PONG"


def test_adjudicate_reports_the_mode_it_decided_under(client, monkeypatch):
    hub = r5_server.get_hub()
    original = hub.broadcast_trajectory
    before = r5_server.app.state.mode

    async def transition_during_broadcast(**kwargs):
        r5_server.app.state.mode = "ENFORCE"
        return await original(**kwargs)

    monkeypatch.setattr(hub, "broadcast_trajectory", transition_during_broadcast)
    try:
        response = client.post(
            "/api/v1/adjudicate",
            headers=_auth(),
            json={"runtime_object": _runtime_object(), "actor_ref": OPERATOR, "case_id": "mode-race"},
        )
    finally:
        r5_server.app.state.mode = before
    assert response.status_code == 200, response.text
    assert response.json()["operating_mode"] == before


def test_binary_or_deeply_nested_frames_get_an_error_and_the_socket_stays_open(client):
    with client.websocket_connect("/ws/vps", subprotocols=[_ws_protocol(TOKEN)]) as socket:
        assert socket.receive_json()["type"] == "CONNECTED"
        socket.send_bytes(b"\x00\x01binary")
        assert socket.receive_json()["type"] == "ERROR"
        # Deeper than json's recursion limit, and under MAX_CLIENT_MESSAGE_SIZE.
        socket.send_text("[" * 4000)
        assert socket.receive_json()["type"] == "ERROR"
        socket.send_text('{"type":"PING","payload":{}}')
        assert socket.receive_json()["type"] == "PONG"


def test_ping_still_works_whatever_its_payload(client):
    with client.websocket_connect("/ws/vps", subprotocols=[_ws_protocol(TOKEN)]) as socket:
        assert socket.receive_json()["type"] == "CONNECTED"
        for frame in ('{"type":"PING"}', '{"type":"PING","payload":"x"}', '{"type":"PING","payload":[1]}'):
            socket.send_text(frame)
            assert socket.receive_json()["type"] == "PONG"


# ─── Round 3 of the review of #148 ───────────────────────────────────────────


@pytest.mark.parametrize("n", ["0", "-1", "-3"])
def test_ledger_recent_refuses_n_below_one(client, n):
    # 0 returned the whole ledger and a negative n all but its first entries.
    response = client.get(f"/api/v1/ledger/recent?n={n}", headers=_auth())
    assert response.status_code == 422, response.text


def test_ledger_recent_passes_n_and_clamps_it_to_200(client, monkeypatch):
    # Guard: the cap was already there on 7170917. A value above it is
    # clamped, not refused.
    asked = []
    monkeypatch.setattr(r5_server.get_ledger(), "get_recent_entries", lambda n: asked.append(n) or [])
    for query in ("", "?n=1", "?n=200", "?n=201", "?n=500"):
        response = client.get("/api/v1/ledger/recent" + query, headers=_auth())
        assert response.status_code == 200, response.text
    assert asked == [50, 1, 200, 200, 200]


def test_cors_origins_setting_accepts_loopback_origins_as_a_browser_sends_them():
    raw = " http://localhost:5173 , https://127.0.0.1:8443,http://[::1]:8000, http://localhost, http://localhost:5173 "
    assert r5_server._parse_cors_origins(raw) == [
        "http://localhost:5173",
        "https://127.0.0.1:8443",
        "http://[::1]:8000",
        "http://localhost",
    ]
    assert r5_server._parse_cors_origins("") == []
    assert r5_server._parse_cors_origins(" , ") == []


@pytest.mark.parametrize(
    "raw",
    [
        "*",
        "null",
        "http://*.localhost",
        "https://evil.example",
        "http://127.0.0.1.evil.example:8000",
        "http://10.0.0.5:8000",
        "http://localhost:8000/",
        "http://localhost:8000/path",
        "http://localhost:8000?x=1",
        "HTTP://LOCALHOST:8000",
        "http://localhost:80",
        "https://localhost:443",
        "http://localhost:0",
        "http://localhost:65536",
        "http://localhost:08000",
        "localhost:8000",
        "ws://localhost:8000",
        "file://",
        "http://user@localhost:8000",
        "http://[::1",
        "http://::1:8000",
        "http://localhost.:8000",
        "http://localhost:8000,*",
    ],
)
def test_cors_origins_setting_refuses_wildcards_public_names_and_other_spellings(raw):
    with pytest.raises(RuntimeError, match="TENIR_CORS_ORIGINS"):
        r5_server._parse_cors_origins(raw)


def _run_server_code(tmp_path, env_updates, code):
    """Run ``code`` in a fresh interpreter with the smoke environment plus ``env_updates``."""
    import subprocess

    env = dict(os.environ)
    env.update(env_updates)
    env["LEDGER_PATH"] = str(tmp_path / "ledger.jsonl")
    env["PYTHONPATH"] = str(_R5_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(Path(__file__).resolve().parents[1]),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_a_wildcard_cors_origin_refuses_to_start(tmp_path):
    result = _run_server_code(
        tmp_path, {"TENIR_CORS_ORIGINS": "*"}, "from r5_hardened.IRON_OMEGA_R5 import r5_server\n"
    )
    assert result.returncode != 0
    assert "TENIR_CORS_ORIGINS takes loopback origins" in result.stderr


def test_a_configured_loopback_cors_origin_is_still_allowed(tmp_path):
    # Guard: the wiring to CORSMiddleware is unchanged by the validation.
    code = (
        "from fastapi.testclient import TestClient\n"
        "from r5_hardened.IRON_OMEGA_R5 import r5_server\n"
        "client = TestClient(r5_server.app, base_url='http://127.0.0.1:8000')\n"
        "for origin in ('http://localhost:5173', 'https://evil.example'):\n"
        "    r = client.options('/api/v1/state', headers={'Origin': origin,\n"
        "        'Access-Control-Request-Method': 'GET', 'Access-Control-Request-Headers': 'authorization'})\n"
        "    print(origin, r.status_code, r.headers.get('access-control-allow-origin'))\n"
    )
    result = _run_server_code(tmp_path, {"TENIR_CORS_ORIGINS": "http://localhost:5173"}, code)
    assert result.returncode == 0, result.stderr
    assert "http://localhost:5173 200 http://localhost:5173" in result.stdout
    assert "https://evil.example 400 None" in result.stdout


def _env_example_value(name):
    path = Path(__file__).resolve().parents[1] / ".env.example"
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith(name + "="):
            return line.split("=", 1)[1]
    raise AssertionError(f"{name} is not in .env.example")


@pytest.mark.parametrize("spelling", ["as shipped", "upper case"])
def test_the_published_neo4j_placeholder_refuses_to_start(tmp_path, spelling):
    placeholder = _env_example_value("NEO4J_PASSWORD")
    assert "replace-with" in placeholder
    if spelling == "upper case":
        placeholder = placeholder.upper()
    code = (
        "import asyncio\n"
        "from r5_hardened.IRON_OMEGA_R5 import r5_server\n"
        "async def main():\n"
        "    async with r5_server.lifespan(r5_server.app):\n"
        "        pass\n"
        "asyncio.run(main())\n"
    )
    result = _run_server_code(tmp_path, {"NEO4J_PASSWORD": placeholder}, code)
    assert result.returncode != 0
    assert "NEO4J_PASSWORD still holds the .env.example placeholder" in result.stderr
    # docker compose refuses an empty NEO4J_PASSWORD even without the graph
    # profile, so the message offers the empty value for a direct start only.
    assert (
        "Generate a random password (or, when you start the server directly, "
        "not with docker compose, leave it empty to run without the graph)."
    ) in result.stderr
    assert not (tmp_path / "ledger.jsonl").exists()


_STATE_SET_BY_LIFESPAN = (
    "api_token", "operator_id", "policy", "consensus", "kernel", "tenir_kernel", "ces", "mode", "tenant_id",
)


@pytest.mark.parametrize("history", ["signed transition", "observations only"])
@pytest.mark.parametrize("same_mode", [False, True], ids=["TENIR_MODE differs", "TENIR_MODE equal"])
def test_restart_takes_the_ledger_mode_and_logs_an_ignored_tenir_mode(client, tmp_path, monkeypatch, caplog, history, same_mode):
    # Guard, not a counter-tested fix: the warning exists on 7170917.
    import asyncio
    import logging

    ledger_module = sys.modules[r5_server.get_ledger.__module__]
    path = tmp_path / "ledger.jsonl"
    seeded = ledger_module.DistributedLedger(ledger_path=str(path))
    if history == "signed transition":
        seeded.append_control_transition(
            transition="SHADOW_PASSIVE_TO_SHADOW_CRITICAL",
            from_mode="SHADOW_PASSIVE",
            to_mode="SHADOW_CRITICAL",
            operator_id=OPERATOR,
            reason="restart test",
            policy_version="test",
            override_signature="0" * 64,
            override_operator=OPERATOR,
            override_nonce="restart-test-nonce",
        )
        recorded, other = "SHADOW_CRITICAL", "SHADOW_PASSIVE"
    else:
        # A ledger of observations and no transition: the mode of the last
        # observation still wins over TENIR_MODE.
        asyncio.run(
            seeded.append(
                tenant_id="partner_a",
                workflow_id="restart-test",
                membrane_decision="ALLOW",
                operating_mode="SHADOW_PASSIVE",
                s_score=1.0,
                ds_de=0.0,
                ces_state="REST",
                rationale="restart test",
            )
        )
        recorded, other = "SHADOW_PASSIVE", "SHADOW_OFF"
    configured = recorded if same_mode else other

    # Start a second lifespan on a fresh ledger singleton, then put the
    # module fixture's ledger, ceremony and app state back. (monkeypatch
    # cannot restore State attributes: they are not in the instance dict.)
    monkeypatch.setattr(ledger_module, "_ledger", None)
    monkeypatch.setattr(ledger_module, "_ceremony", None)
    monkeypatch.setenv("LEDGER_PATH", str(path))
    monkeypatch.setenv("TENIR_MODE", configured)
    caplog.set_level(logging.WARNING, logger="r5.server")
    saved_state = {key: getattr(r5_server.app.state, key) for key in _STATE_SET_BY_LIFESPAN}

    async def start():
        async with r5_server.lifespan(r5_server.app):
            return r5_server.app.state.mode

    try:
        mode = asyncio.run(start())
    finally:
        for key, value in saved_state.items():
            setattr(r5_server.app.state, key, value)
    warnings = [r.getMessage() for r in caplog.records if "recovered from the ledger" in r.getMessage()]
    assert mode == recorded
    if same_mode:
        assert warnings == []
    else:
        assert warnings == [f"[R5] Mode {recorded} recovered from the ledger; TENIR_MODE={configured} is ignored."]


# ─── Round 7 of the review of #148: resource limits and one process ─────────


def _too_large_body(size):
    """A JSON body of exactly ``size`` bytes."""
    head, tail = '{"raw_input":"', '"}'
    return (head + "a" * (size - len(head) - len(tail)) + tail).encode("ascii")


@pytest.mark.parametrize("with_token", [False, True])
def test_a_body_over_the_limit_is_413_before_the_token_check(client, with_token):
    # Routes parse their body before require_api_token runs: without this
    # limit a client with no token chose how much memory one request took.
    headers = {"Content-Type": "application/json"}
    if with_token:
        headers.update(_auth())
    body = _too_large_body(r5_server.MAX_REQUEST_BODY_BYTES + 1)
    response = client.post("/api/v1/adjudicate", content=body, headers=headers)
    assert response.status_code == 413
    assert response.text == "Request body too large"
    assert response.headers["cache-control"] == "no-store"


def test_a_body_at_the_limit_still_reaches_the_token_check(client):
    body = _too_large_body(r5_server.MAX_REQUEST_BODY_BYTES)
    response = client.post(
        "/api/v1/adjudicate", content=body, headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 401


def test_a_body_sent_without_a_length_is_counted_and_refused(client):
    chunk = b"a" * 8192
    count = r5_server.MAX_REQUEST_BODY_BYTES // len(chunk) + 2

    def chunks():
        yield b'{"raw_input":"'
        for _ in range(count):
            yield chunk
        yield b'"}'

    response = client.post(
        "/api/v1/adjudicate",
        content=chunks(),
        headers={"Content-Type": "application/json", **_auth()},
    )
    assert response.status_code == 413
    assert response.text == "Request body too large"


def _run_body_limit(headers, chunks, max_bytes=16):
    """Drive RequestBodyLimitMiddleware directly; return (sent, app_saw)."""
    import asyncio

    app_saw = {"called": False, "messages": []}

    async def app(scope, receive, send):
        app_saw["called"] = True
        while True:
            message = await receive()
            app_saw["messages"].append(message["type"])
            if message["type"] != "http.request" or not message.get("more_body"):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"app reply"})

    inbox = [
        {"type": "http.request", "body": part, "more_body": index < len(chunks) - 1}
        for index, part in enumerate(chunks)
    ]
    sent = []

    async def receive():
        return inbox.pop(0) if inbox else {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "POST", "path": "/", "headers": headers}
    middleware = r5_server.RequestBodyLimitMiddleware(app, max_bytes=max_bytes)
    asyncio.run(middleware(scope, receive, send))
    return sent, app_saw


@pytest.mark.parametrize(
    "length",
    [b"17", b"abc", b"-1", b"1e3", "١٢".encode("utf-8"), b"\xb2", b"1" * 30, b"0" * 21 + b"1"],
)
def test_a_declared_length_over_the_limit_or_not_a_number_is_refused_unread(length):
    sent, app_saw = _run_body_limit([(b"content-length", length)], [b"x"])
    assert app_saw["called"] is False
    assert sent[0]["type"] == "http.response.start" and sent[0]["status"] == 413


def test_a_stream_past_the_limit_gets_one_413_and_the_app_reply_is_dropped():
    sent, app_saw = _run_body_limit([], [b"0123456789", b"0123456789", b"tail"])
    assert app_saw["messages"] == ["http.request", "http.disconnect"]
    assert [m["type"] for m in sent] == ["http.response.start", "http.response.body"]
    assert sent[0]["status"] == 413
    assert b"app reply" not in b"".join(m.get("body", b"") for m in sent)


def test_a_body_within_the_limit_reaches_the_app_unchanged():
    sent, app_saw = _run_body_limit([(b"content-length", b"16")], [b"01234567", b"89abcdef"])
    assert app_saw["messages"] == ["http.request", "http.request"]
    assert sent[0]["status"] == 200 and sent[1]["body"] == b"app reply"


def test_a_second_server_on_the_same_ledger_refuses_to_start(tmp_path):
    code = (
        "import asyncio\n"
        "from r5_hardened.IRON_OMEGA_R5 import r5_server\n"
        "async def main():\n"
        "    async with r5_server.lifespan(r5_server.app):\n"
        "        print('started')\n"
        "asyncio.run(main())\n"
    )
    held = r5_server._acquire_ledger_lock(str(tmp_path / "ledger.jsonl"))
    try:
        refused = _run_server_code(tmp_path, {}, code)
    finally:
        r5_server._release_ledger_lock(held)
    assert refused.returncode != 0
    assert "Another process holds the ledger lock" in refused.stderr
    assert "no --workers above 1" in refused.stderr
    assert "started" not in refused.stdout
    # Once the first holder is gone the same ledger starts again.
    started = _run_server_code(tmp_path, {}, code)
    assert started.returncode == 0, started.stderr
    assert "started" in started.stdout


def test_two_uvicorn_workers_on_one_ledger_cannot_both_serve(tmp_path):
    # With --workers 2 each worker held its own nonces and mode: one oath was
    # accepted once per worker, and their appends forked the hash chain.
    import socket as socket_module
    import subprocess
    import time

    with socket_module.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = dict(os.environ)
    env["LEDGER_PATH"] = str(tmp_path / "ledger.jsonl")
    env["PYTHONPATH"] = str(_R5_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    log_path = tmp_path / "uvicorn.log"
    with open(log_path, "w") as log:
        process = subprocess.Popen(
            [
                sys.executable, "-m", "uvicorn", "r5_hardened.IRON_OMEGA_R5.r5_server:app",
                "--host", "127.0.0.1", "--port", str(port), "--workers", "2",
            ],
            cwd=str(Path(__file__).resolve().parents[1]),
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.time() + 30
            while time.time() < deadline:
                if "Another process holds the ledger lock" in log_path.read_text():
                    break
                time.sleep(0.1)
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
    output = log_path.read_text()
    assert "Another process holds the ledger lock" in output
    assert output.count("[R5] IRON OMEGA R5 ready") <= 1


def test_a_websocket_message_at_the_size_limit_is_handled_and_one_over_is_closed_1009(client):
    from fastapi import WebSocketDisconnect
    from r5_websocket.hub import ws_hub as hub_module

    limit = hub_module.MAX_CLIENT_MESSAGE_SIZE
    ping = '{"type":"PING","payload":{"pad":"%s"}}'
    at_limit = ping % ("x" * (limit - len(ping % "")))
    assert len(at_limit) == limit
    with client.websocket_connect("/ws/vps", subprotocols=[_ws_protocol(TOKEN)]) as socket:
        assert socket.receive_json()["type"] == "CONNECTED"
        socket.send_text(at_limit)
        assert socket.receive_json()["type"] == "PONG"
        socket.send_text(at_limit + " ")
        with pytest.raises(WebSocketDisconnect) as closed:
            socket.receive_json()
    assert closed.value.code == 1009


def test_a_websocket_client_sending_faster_than_its_budget_is_closed_1008(client):
    from fastapi import WebSocketDisconnect
    from r5_websocket.hub import ws_hub as hub_module

    sent = 4 * hub_module.CLIENT_MESSAGE_BURST
    pongs = 0
    with client.websocket_connect("/ws/vps", subprotocols=[_ws_protocol(TOKEN)]) as socket:
        assert socket.receive_json()["type"] == "CONNECTED"
        for _ in range(sent):
            socket.send_text('{"type":"PING","payload":{}}')
        # At most one reply per message sent: a server that never closes
        # fails here instead of leaving the loop waiting.
        with pytest.raises(WebSocketDisconnect) as closed:
            for _ in range(sent):
                assert socket.receive_json()["type"] == "PONG"
                pongs += 1
    assert closed.value.code == 1008
    assert hub_module.CLIENT_MESSAGE_BURST <= pongs < sent


def test_the_documented_limits_are_the_ones_in_the_code():
    from r5_websocket.hub import ws_hub as hub_module

    assert r5_server.MAX_REQUEST_BODY_BYTES == 64 * 1024
    assert hub_module.MAX_CLIENT_MESSAGE_SIZE == 4096
    assert (hub_module.CLIENT_MESSAGE_BURST, hub_module.CLIENT_MESSAGES_PER_SECOND) == (10, 2.0)
    assert (hub_module.NOTE_BROADCAST_BURST, hub_module.NOTE_BROADCASTS_PER_SECOND) == (10, 2.0)


def test_a_foreign_host_with_an_oversized_body_gets_400_from_the_host_check(client):
    body = _too_large_body(r5_server.MAX_REQUEST_BODY_BYTES + 1)
    response = client.post(
        "/api/v1/adjudicate",
        content=body,
        headers={"Host": "evil.example", "Content-Type": "application/json"},
    )
    assert response.status_code == 400
    assert response.text == "Host not allowed"


def test_a_symlink_to_a_held_ledger_names_the_same_lock(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "linked-dir").symlink_to(real, target_is_directory=True)
    (real / "link.jsonl").symlink_to(real / "ledger.jsonl")
    held = r5_server._acquire_ledger_lock(str(real / "ledger.jsonl"))
    try:
        for spelling in (real / "link.jsonl", tmp_path / "linked-dir" / "ledger.jsonl"):
            with pytest.raises(RuntimeError, match="Another process holds the ledger lock"):
                r5_server._acquire_ledger_lock(str(spelling))
    finally:
        r5_server._release_ledger_lock(held)
    again = r5_server._acquire_ledger_lock(str(real / "link.jsonl"))
    r5_server._release_ledger_lock(again)


def test_a_lock_error_other_than_contention_is_not_reported_as_another_process(tmp_path, monkeypatch):
    import errno
    import fcntl

    def no_locks(fd, operation):
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(fcntl, "flock", no_locks)
    with pytest.raises(RuntimeError) as refused:
        r5_server._acquire_ledger_lock(str(tmp_path / "ledger.jsonl"))
    assert "Could not lock the ledger" in str(refused.value)
    assert "Another process" not in str(refused.value)
