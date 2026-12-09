"""Headless Chrome coverage for the local operator cockpit.

Without TENIR_REQUIRE_BROWSER=1 the module skips when Playwright or a
system Chrome binary is missing, so a plain kernel run stays green.
The CI job sets that variable, installs Playwright Chromium, and fails
if any case is skipped. The security case feeds ledger, WebSocket, and
error bodies that contain markup and checks that the page shows them
as text.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

REQUIRE_BROWSER = os.environ.get("TENIR_REQUIRE_BROWSER") == "1"
try:
    import fastapi  # noqa: F401
except ImportError:
    if REQUIRE_BROWSER:
        raise
    pytest.importorskip("fastapi")
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    if REQUIRE_BROWSER:
        raise
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright

TOKEN = "cockpit-browser-token-0123456789abcdef"
OPERATOR = "operator-1"
SECRET = "cockpit-browser-oath-secret-0123456789"
XSS = "<script>window.__xss=1</script><img src=x onerror=\"window.__xss=2\">\"'><svg/onload=window.__xss=3>"
# The browser fixture maps this reserved name (RFC 2606) to 127.0.0.1 with
# --host-resolver-rules, as a DNS rebinding attack would with a public name.
REBOUND_NAME = "rebind.test"
REPO = Path(__file__).resolve().parents[1]
R5_ROOT = REPO / "r5_hardened" / "IRON_OMEGA_R5"
# Without COCKPIT_ARTIFACT_DIR, screenshots go to a new private directory
# (mkdtemp), never to a fixed shared path.
_ARTIFACT_ENV = os.environ.get("COCKPIT_ARTIFACT_DIR", "")
_artifacts: Path | None = Path(_ARTIFACT_ENV) if _ARTIFACT_ENV else None


def _artifact_dir() -> Path:
    global _artifacts
    if _artifacts is None:
        _artifacts = Path(tempfile.mkdtemp(prefix="tenir-cockpit-browser-"))
    _artifacts.mkdir(parents=True, exist_ok=True)
    return _artifacts
_EXPLICIT_CHROME = os.environ.get("CHROME_PATH", "")
if REQUIRE_BROWSER:
    # The required run uses the Chromium that the pinned Playwright installs,
    # not whatever Chrome the machine carries, unless CHROME_PATH names one.
    CHROME = _EXPLICIT_CHROME if _EXPLICIT_CHROME and Path(_EXPLICIT_CHROME).exists() else ""
else:
    CHROME = next(
        (
            candidate
            for candidate in (
                _EXPLICIT_CHROME,
                "/usr/bin/google-chrome",
                "/usr/bin/google-chrome-stable",
                shutil.which("google-chrome") or "",
            )
            if candidate and Path(candidate).exists()
        ),
        "",
    )

if not REQUIRE_BROWSER and not CHROME:
    pytest.skip(
        "system Chrome is not installed; CI sets TENIR_REQUIRE_BROWSER=1 and uses Playwright Chromium",
        allow_module_level=True,
    )


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _launch(port: int, ledger: Path, token: str = TOKEN) -> subprocess.Popen:
    env = os.environ.copy()
    env.update(
        {
            "TENIR_API_TOKEN": token,
            "TENIR_OPERATOR_ID": OPERATOR,
            "OATH_SECRET": SECRET,
            "TENIR_MODE": "SHADOW_PASSIVE",
            "TENIR_POLICY_PROFILE": "default",
            "LEDGER_PATH": str(ledger),
            "OLLAMA_MODEL": "grammar",
            "NEO4J_PASSWORD": "",
            "PYTHONPATH": str(R5_ROOT) + os.pathsep + env.get("PYTHONPATH", ""),
        }
    )
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "r5_hardened.IRON_OMEGA_R5.r5_server:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=str(REPO),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    deadline = time.time() + 20
    while time.time() < deadline:
        if process.poll() is not None:
            output = process.stdout.read() if process.stdout else ""
            raise RuntimeError(f"cockpit server exited early:\n{output}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return process
        except OSError:
            time.sleep(0.1)
    process.kill()
    raise RuntimeError("cockpit server did not accept connections")


def _stop(process: subprocess.Popen) -> None:
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


@pytest.fixture(scope="module")
def cockpit_origin(tmp_path_factory):
    port = _free_port()
    process = _launch(port, tmp_path_factory.mktemp("ledger") / "ledger.jsonl")
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        _stop(process)


@pytest.fixture(scope="module")
def browser(record_testsuite_property):
    with sync_playwright() as playwright:
        args = [
            "--no-sandbox",
            "--disable-gpu",
            f"--host-resolver-rules=MAP {REBOUND_NAME} 127.0.0.1",
            "--no-proxy-server",
        ]
        if CHROME:
            launched = playwright.chromium.launch(executable_path=CHROME, args=args)
        else:
            launched = playwright.chromium.launch(args=args)
        record_testsuite_property(
            "browser_under_test", f"{launched.version} ({CHROME or 'Playwright Chromium'})"
        )
        try:
            yield launched
        finally:
            launched.close()


def _shot(page, name: str) -> None:
    page.screenshot(path=str(_artifact_dir() / name), full_page=True)


def _connect(page, token=TOKEN, operator=OPERATOR):
    page.fill("#jwtInp", token)
    page.fill("#opSession", operator)
    page.fill("#apiBase", "")
    page.fill("#wsBase", "")
    page.click("#btnApplyConn")


def _assert_inert(page, root: str) -> None:
    assert page.locator(f"{root} script").count() == 0
    assert page.locator(f"{root} img").count() == 0
    assert page.locator(f"{root} svg").count() == 0
    assert page.evaluate("() => window.__xss") is None


def test_three_surfaces_errors_and_reload(cockpit_origin, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 1100})
    page.goto(cockpit_origin + "/", wait_until="domcontentloaded")
    nonce = page.evaluate("() => document.querySelector('script').nonce")
    assert nonce
    response_policy = page.request.get(cockpit_origin + "/").headers["content-security-policy"]
    assert "script-src 'nonce-" in response_policy
    assert "unsafe-eval" not in response_policy

    page.evaluate("() => sessionStorage.setItem('tenir.cockpit.token', 'leftover-secret')")
    page.reload(wait_until="domcontentloaded")
    assert page.evaluate("() => sessionStorage.getItem('tenir.cockpit.token')") is None
    assert page.locator("#jwtInp").input_value() == ""
    assert "API token" in page.locator("#connHint").inner_text()

    _connect(page, token="wrong-token-wrong-token-wrong-token")
    page.wait_for_function("() => document.getElementById('connHint').textContent.includes('401')")

    _connect(page)
    page.wait_for_function(
        "() => document.getElementById('connHint').textContent.startsWith('Connected')"
    )
    assert "SHADOW_PASSIVE" in page.locator("#connHint").inner_text()
    _shot(page, "pr148_cockpit_connected.png")

    page.evaluate(
        """() => {
          window.__build = buildRuntimeObject;
          buildRuntimeObject = () => ({nope: true, trace: {trace_id: 'bad-object'}});
        }"""
    )
    page.click("#adjBtn")
    page.wait_for_function("() => document.getElementById('adjDetail').innerText.includes('422')")
    detail = page.locator("#adjDetail").inner_text()
    assert "runtime_object" in detail
    assert page.locator("#adjDetail script").count() == 0
    page.evaluate("() => { buildRuntimeObject = window.__build; }")
    _shot(page, "pr148_error_422.png")

    page.click("#adjBtn")
    page.wait_for_function("() => document.getElementById('adjBadge').textContent.length > 0")
    assert "SHADOW_PASSIVE" in page.locator("#adjDetail").inner_text()

    page.click(".tab[data-tab='forensics']")
    page.click("#btnLoad")
    page.wait_for_selector("#timeline .tl-row")
    page.click("#btnVerify")
    page.wait_for_function("() => document.getElementById('chainLbl').textContent.includes('Chain valid')")
    _shot(page, "pr148_forensics.png")

    _connect(page, operator="someone-else")
    page.click(".tab[data-tab='ceremony']")
    page.click("#btnOath")
    page.wait_for_function("() => document.getElementById('oathRes').innerText.includes('403')")
    assert "TENIR_OPERATOR_ID" in page.locator("#oathRes").inner_text()
    _shot(page, "pr148_ceremony_403.png")

    _connect(page, operator=OPERATOR)
    page.click(".tab[data-tab='ceremony']")
    page.evaluate("() => { document.getElementById('tNonce').value = ''; }")
    page.click("#btnOath")
    page.wait_for_function("() => document.getElementById('oathRes').innerText.includes('Oath signed')")
    page.select_option("#tMode", "ENFORCE")
    page.click("#btnTrans")
    page.wait_for_function("() => document.getElementById('transRes').innerText.includes('409')")
    _shot(page, "pr148_ceremony_409.png")

    page.evaluate("() => { document.getElementById('tNonce').value = ''; }")
    page.click("#btnOath")
    page.wait_for_function("() => document.getElementById('tNonce').value.length > 0")
    page.select_option("#tMode", "SHADOW_CRITICAL")
    page.click("#btnTrans")
    page.wait_for_function("() => document.getElementById('transRes').innerText.includes('SHADOW_CRITICAL')")
    page.evaluate("() => { document.getElementById('tNonce').value = ''; }")
    page.click("#btnOath")
    page.wait_for_function("() => document.getElementById('tNonce').value.length > 0")
    page.select_option("#tMode", "ENFORCE")
    page.click("#btnTrans")
    page.wait_for_function("() => document.getElementById('transRes').innerText.includes('ENFORCE')")
    assert "5.7.x" in page.locator("#transRes").inner_text()
    page.click(".tab[data-tab='cockpit']")
    page.click("#adjBtn")
    page.wait_for_function("() => document.getElementById('pbMode').textContent === 'ENFORCE'")
    _shot(page, "pr148_cockpit_enforce.png")

    page.reload(wait_until="domcontentloaded")
    assert page.locator("#jwtInp").input_value() == ""
    assert page.locator("#opSession").input_value() == OPERATOR
    assert page.evaluate("() => sessionStorage.getItem('tenir.cockpit.token')") is None
    assert "API token" in page.locator("#connHint").inner_text()
    _shot(page, "pr148_reload_token_cleared.png")
    page.close()


def test_untrusted_ledger_ws_and_error_stay_text(cockpit_origin, browser):
    payload = [{
        "entry_type": XSS,
        "ces_state": XSS,
        "membrane_decision": XSS,
        "override_operator": XSS,
        "entry_hash": XSS,
        "previous_hash": XSS,
        "rationale": XSS,
        "timestamp": "2026-11-25T00:00:00Z",
    }]
    page = browser.new_page(viewport={"width": 1440, "height": 1100})

    def recent(route):
        route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))

    def adjudicate(route):
        route.fulfill(status=422, content_type="application/json", body=json.dumps({"detail": XSS}))

    def socket(ws):
        ws.send(json.dumps({
            "type": "TRAJECTORY_UPDATE",
            "payload": {
                "s_score": 1.25,
                "ds_de": 0.0,
                "d2s_de2": 0.0,
                "ces_state": XSS,
                "membrane_decision": XSS,
                "operating_mode": "SHADOW_PASSIVE",
            },
        }))

    page.route("**/api/v1/ledger/recent**", recent)
    page.route("**/api/v1/adjudicate", adjudicate)
    page.route_web_socket("**/ws/vps", socket)
    page.goto(cockpit_origin + "/", wait_until="domcontentloaded")
    _connect(page)
    page.wait_for_function(
        "() => document.getElementById('connHint').textContent.startsWith('Connected')"
    )
    page.wait_for_function("() => document.getElementById('estream').innerText.includes('<script>')")
    _assert_inert(page, "#estream")
    assert "<img" in page.locator("#estream").inner_text()

    page.click(".tab[data-tab='forensics']")
    page.click("#btnLoad")
    page.wait_for_function("() => document.getElementById('timeline').innerText.includes('<script>')")
    _assert_inert(page, "#timeline")
    assert "<img" in page.locator("#timeline").inner_text()
    _shot(page, "pr148_xss_rendered_as_text.png")

    page.click(".tab[data-tab='cockpit']")
    page.click("#adjBtn")
    page.wait_for_function("() => document.getElementById('adjDetail').innerText.includes('<script>')")
    _assert_inert(page, "#adjDetail")
    page.close()


class _LoopbackListener:
    """A local process on another loopback port, as an attacker would run it.

    It records every request and answers CORS preflights permissively, so a
    leak through fetch() would complete. It must receive nothing.
    """

    def __init__(self, port: int | None = None) -> None:
        self.port = port or _free_port()
        self.requests: list[str] = []
        self._server = socket.socket()
        self._server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server.bind(("127.0.0.1", self.port))
        self._server.listen(16)
        self._server.settimeout(0.2)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._server.accept()
            except OSError:
                continue
            with conn:
                try:
                    conn.settimeout(1)
                    data = conn.recv(65536).decode("latin-1")
                except OSError:
                    data = ""
                self.requests.append(data)
                try:
                    conn.sendall(
                        b"HTTP/1.1 204 No Content\r\nAccess-Control-Allow-Origin: *\r\n"
                        b"Access-Control-Allow-Headers: Authorization, Content-Type\r\n"
                        b"Access-Control-Allow-Methods: GET, POST\r\nContent-Length: 0\r\n\r\n"
                    )
                except OSError:
                    pass

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2)
        self._server.close()


def test_url_parameters_and_other_ports_never_receive_the_token(cockpit_origin, browser):
    listener = _LoopbackListener()
    elsewhere = f"127.0.0.1:{listener.port}"
    try:
        page = browser.new_page(viewport={"width": 1440, "height": 1100})
        page.goto(
            cockpit_origin + f"/?api=http://{elsewhere}&ws=ws://{elsewhere}",
            wait_until="domcontentloaded",
        )
        assert page.locator("#apiBase").input_value() == ""
        assert page.locator("#wsBase").input_value() == ""
        assert "ignored" in page.locator("#connHint").inner_text()
        scope = page.locator("#pbScope").inner_text()
        assert "no authority" in scope and "ENFORCE" in scope

        page.fill("#jwtInp", TOKEN)
        page.fill("#opSession", OPERATOR)
        page.click("#btnApplyConn")
        page.wait_for_function(
            "() => document.getElementById('connHint').textContent.startsWith('Connected')"
        )
        # The live stream reaches the page's own origin under connect-src 'self'.
        page.wait_for_function("() => document.getElementById('wsDot').classList.contains('live')")
        assert page.locator("#wsLbl").inner_text() == cockpit_origin.split("://", 1)[1] + "/ws/vps"

        for field, value in (("#apiBase", f"http://{elsewhere}"), ("#wsBase", f"ws://{elsewhere}")):
            page.fill("#apiBase", "")
            page.fill("#wsBase", "")
            page.fill(field, value)
            page.click("#btnApplyConn")
            page.wait_for_function(
                "() => document.getElementById('connHint').textContent.includes('own origin')"
            )
        page.wait_for_timeout(1500)
        _shot(page, "ch10_other_port_refused.png")
        page.close()
    finally:
        listener.close()
    assert listener.requests == []


def test_a_name_rebound_to_loopback_gets_neither_the_page_nor_the_api(cockpit_origin, browser):
    port = cockpit_origin.rsplit(":", 1)[1]
    rebound = f"http://{REBOUND_NAME}:{port}"
    protocol = "bearer.b64url." + base64.urlsafe_b64encode(TOKEN.encode()).decode().rstrip("=")
    page = browser.new_page(viewport={"width": 1000, "height": 400})
    response = page.goto(rebound + "/", wait_until="domcontentloaded")
    assert response is not None and response.status == 400
    assert page.locator("body").inner_text().strip() == "Host not allowed"
    _shot(page, "ch10_rebound_host_refused.png")
    # A script on that origin is same-origin with the server, and even with
    # the token it reaches no route.
    statuses = page.evaluate(
        """async (token) => {
            const out = [];
            for (const path of ['/health', '/api/v1/state']) {
                const r = await fetch(path, {headers: {Authorization: 'Bearer ' + token}});
                out.push(r.status);
            }
            return out;
        }""",
        TOKEN,
    )
    assert statuses == [400, 400]
    outcome = page.evaluate(
        """([url, protocol]) => new Promise((resolve) => {
            const ws = new WebSocket(url, [protocol]);
            ws.onopen = () => { resolve('open'); ws.close(); };
            ws.onclose = (event) => resolve('closed:' + event.code);
        })""",
        [f"ws://{REBOUND_NAME}:{port}/ws/vps", protocol],
    )
    assert outcome == "closed:1006"
    # The loopback name in the same browser still gets the cockpit.
    loopback = page.goto(cockpit_origin + "/", wait_until="domcontentloaded")
    assert loopback is not None and loopback.status == 200
    page.close()


def test_a_lost_connection_stops_every_request_that_carries_the_token(browser, tmp_path):
    port = _free_port()
    process = _launch(port, tmp_path / "ledger.jsonl")
    origin = f"http://127.0.0.1:{port}"
    listener = None
    try:
        page = browser.new_page(viewport={"width": 1440, "height": 1100})
        page.goto(origin + "/", wait_until="domcontentloaded")
        _connect(page)
        page.wait_for_function(
            "() => document.getElementById('connHint').textContent.startsWith('Connected')"
        )
        page.wait_for_function("() => document.getElementById('wsDot').classList.contains('live')")
        _stop(process)
        page.wait_for_function(
            "() => document.getElementById('connHint').textContent.includes('Automatic retries are stopped')",
            timeout=15000,
        )
        # Another local process takes the same port, as it could after a crash.
        listener = _LoopbackListener(port=port)
        page.wait_for_timeout(7000)  # longer than the poll period and the first retry delay
        assert page.locator("#wsLbl").inner_text() == "stopped"
        _shot(page, "ch10_lost_connection_stopped.png")
        # Editing a connection field does not resume; only Apply does.
        page.fill("#opSession", OPERATOR)
        page.dispatch_event("#opSession", "change")
        page.click(".tab[data-tab='forensics']")
        page.click("#btnLoad")
        page.wait_for_timeout(1500)
        assert "Automatic retries are stopped" in page.locator("#connHint").inner_text()
        page.close()
    finally:
        if process.poll() is None:
            _stop(process)
        if listener is not None:
            listener.close()
    assert listener.requests == []


def test_a_page_the_server_dropped_for_falling_behind_says_so_and_stops(cockpit_origin, browser):
    # The hub drops a client that does not take broadcast frames in time and
    # closes it with code 1011 and the reason "Client did not keep up".
    # Chromium reads too fast to be dropped here, so the stream goes through
    # Playwright's WebSocket route: the handshake reaches the real server,
    # and the test closes the page's side with that code and reason.
    page = browser.new_page(viewport={"width": 1440, "height": 1100})
    page.set_default_timeout(15000)
    routes = []

    def through_to_server(ws):
        ws.connect_to_server()
        routes.append(ws)

    page.route_web_socket("**/ws/vps", through_to_server)
    sent: list[tuple[float, str]] = []
    page.on("request", lambda request: sent.append((time.time(), request.url)) if "/api/" in request.url else None)
    page.goto(cockpit_origin + "/", wait_until="domcontentloaded")
    _connect(page)
    page.wait_for_function("() => document.getElementById('wsDot').classList.contains('live')")
    page.wait_for_function(
        "() => document.getElementById('connHint').textContent.startsWith('Connected')"
    )
    assert len(routes) == 1
    routes[0].close(code=1011, reason="Client did not keep up")
    dropped = time.time()
    page.wait_for_function("() => document.getElementById('wsLbl').textContent === 'stopped'")
    hint = page.locator("#connHint").inner_text()
    assert hint == (
        "The server dropped this page because it fell behind the live stream "
        '(code 1011, reason "Client did not keep up"). '
        "Automatic requests are stopped. Press Apply to reconnect."
    ), hint
    # The server is running: the page does not send the operator to check it.
    assert "R5 server is running" not in hint
    # The page halted: the hint is the halt text, not a status written beside it.
    assert page.evaluate("() => st.halted") == hint
    page.wait_for_timeout(7000)  # longer than the poll period and the first retry delay
    assert [url for at, url in sent if at > dropped] == []
    assert len(routes) == 1
    _shot(page, "ch10_dropped_for_falling_behind.png")
    # Apply reconnects.
    page.click("#btnApplyConn")
    page.wait_for_function("() => document.getElementById('wsDot').classList.contains('live')")
    page.wait_for_function(
        "() => document.getElementById('connHint').textContent.startsWith('Connected')"
    )
    assert len(routes) == 2
    # uvicorn also closes with 1011 ('keepalive ping timeout'): only the hub's
    # reason means the page fell behind. Any other reason gets the generic
    # text, and a reason with markup is written as text.
    routes[1].close(code=1011, reason="keepalive <b>ping</b> timeout")
    closed = time.time()
    page.wait_for_function("() => document.getElementById('wsLbl').textContent === 'stopped'")
    hint = page.locator("#connHint").inner_text()
    assert hint.startswith(
        'The live stream closed (code 1011, reason "keepalive <b>ping</b> timeout").'
    ), hint
    assert "fell behind" not in hint
    assert "R5 server is running" in hint
    assert page.locator("#connHint *").count() == 0
    assert page.evaluate("() => st.halted") == hint
    page.wait_for_timeout(7000)
    assert [url for at, url in sent if at > closed] == []
    assert len(routes) == 2
    page.close()


def test_a_ledger_value_that_cannot_be_converted_hides_nothing(cockpit_origin, browser):
    hostile = {"toString": 1, "valueOf": 1}
    entries = [
        {
            "entry_type": "observation",
            "ces_state": "REST",
            "membrane_decision": "allow",
            "entry_hash": "a" * 64,
            "timestamp": "2026-11-25T00:00:00Z",
        },
        {
            "entry_type": hostile,
            "ces_state": hostile,
            "membrane_decision": hostile,
            "override_operator": hostile,
            "entry_hash": hostile,
            "previous_hash": hostile,
            "timestamp": hostile,
        },
    ]
    page = browser.new_page(viewport={"width": 1440, "height": 1100})
    page.route(
        "**/api/v1/ledger/recent**",
        lambda route: route.fulfill(status=200, content_type="application/json", body=json.dumps(entries)),
    )
    page.route(
        "**/api/v1/state",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"mode": "SHADOW_PASSIVE", "ces_state": hostile, "s_score": hostile, "epoch_id": hostile}),
        ),
    )

    def socket(ws):
        ws.send(json.dumps({"type": "TRAJECTORY_UPDATE", "payload": {"s_score": hostile, "ces_state": hostile}}))

    page.route_web_socket("**/ws/vps", socket)
    page.goto(cockpit_origin + "/", wait_until="domcontentloaded")
    _connect(page)
    page.wait_for_function(
        "() => document.getElementById('connHint').textContent.startsWith('Connected')"
    )
    page.click(".tab[data-tab='forensics']")
    page.click("#btnLoad")
    page.wait_for_function("() => document.querySelectorAll('#timeline .tl-row').length === 2")
    assert "toString" in page.locator("#timeline").inner_text()
    page.close()


def test_token_in_the_url_is_detected_by_parameter_name_only(cockpit_origin, browser):
    page = browser.new_page(viewport={"width": 1000, "height": 700})
    page.goto(cockpit_origin + "/?TOKEN=x", wait_until="domcontentloaded")
    assert "Do not put the API token in the URL" in page.locator("#connHint").inner_text()
    page.goto(cockpit_origin + "/?notoken=1", wait_until="domcontentloaded")
    _connect(page)
    page.wait_for_function(
        "() => document.getElementById('connHint').textContent.startsWith('Connected')"
    )
    page.close()


def test_without_a_live_stream_nothing_is_polled_with_the_token(browser, tmp_path):
    port = _free_port()
    process = _launch(port, tmp_path / "ledger.jsonl")
    origin = f"http://127.0.0.1:{port}"
    listener = None
    try:
        page = browser.new_page(viewport={"width": 1440, "height": 1100})
        page.goto(origin + "/", wait_until="domcontentloaded")
        _connect(page, token="wrong-token-wrong-token-wrong-token")
        page.wait_for_function("() => document.getElementById('connHint').textContent.includes('401')")
        page.wait_for_function("() => document.getElementById('wsLbl').textContent === 'refused'")
        _stop(process)
        listener = _LoopbackListener(port=port)
        page.wait_for_timeout(11000)  # two poll periods
        assert "401" in page.locator("#connHint").inner_text()
        page.close()
    finally:
        if process.poll() is None:
            _stop(process)
        if listener is not None:
            listener.close()
    assert listener.requests == []



# A token the server accepts (at least 32 characters) with inner spaces and a
# Latin-1 letter. fetch sends the header as Latin-1 bytes and the WebSocket
# carries base64url of the UTF-8 bytes; both reach the same comparison.
SPACED_TOKEN = "cockpit token with spaces and é 0123456789abcdef"
WRONG_TOKEN = "wrong-token-wrong-token-wrong-token"


def _wait_until(page, condition, timeout: float = 10.0) -> None:
    """Let Playwright dispatch route handlers until condition() holds."""
    deadline = time.time() + timeout
    while not condition():
        if time.time() > deadline:
            raise AssertionError("condition not met in time")
        page.wait_for_timeout(50)


def _entry_count(page, origin: str) -> int:
    response = page.request.get(origin + "/api/v1/state", headers={"Authorization": "Bearer " + TOKEN})
    assert response.ok
    return response.json()["entry_count"]


def test_a_token_with_spaces_and_latin1_letters_connects(browser, tmp_path):
    port = _free_port()
    process = _launch(port, tmp_path / "ledger.jsonl", token=SPACED_TOKEN)
    origin = f"http://127.0.0.1:{port}"
    try:
        page = browser.new_page(viewport={"width": 1440, "height": 1100})
        page.set_default_timeout(15000)
        page.goto(origin + "/", wait_until="domcontentloaded")
        _connect(page, token=SPACED_TOKEN)
        page.wait_for_function(
            "() => document.getElementById('connHint').textContent.startsWith('Connected')"
        )
        page.wait_for_function("() => document.getElementById('wsDot').classList.contains('live')")
        page.click("#adjBtn")
        page.wait_for_function("() => document.getElementById('adjBadge').textContent.length > 0")
        assert "SHADOW_PASSIVE" in page.locator("#adjDetail").inner_text()
        assert page.locator("#adjDetail .err-box").count() == 0
        page.close()
    finally:
        _stop(process)


def test_a_token_the_page_cannot_send_is_refused_before_any_request(cockpit_origin, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 1100})
    page.set_default_timeout(15000)
    sent: list[str] = []
    page.on("request", lambda request: sent.append(request.url) if "/api/" in request.url else None)
    page.on("websocket", lambda ws: sent.append(ws.url))
    page.goto(cockpit_origin + "/", wait_until="domcontentloaded")
    page.fill("#opSession", OPERATOR)
    cases = (
        ("cockpit-token-€-0123456789abcdef0123456789", "above U+00FF"),
        ("cockpit-token-\U0001F600-0123456789abcdef012345", "above U+00FF"),
        ("cockpit-token-\x01-0123456789abcdef0123456789", "control character"),
        ("cockpit-token-\x7f-0123456789abcdef0123456789", "control character"),
    )
    for token, reason in cases:
        # Set as a paste would; typing cannot enter every character.
        page.evaluate("(value) => { document.getElementById('jwtInp').value = value; }", token)
        page.click("#btnApplyConn")
        page.wait_for_function(
            "(reason) => document.getElementById('connHint').textContent.includes(reason)", arg=reason
        )
        hint = page.locator("#connHint").inner_text()
        assert "nothing is sent" in hint
        assert "again" not in hint  # it says what is wrong, not to paste the same token again
        assert token not in hint
        assert page.locator("#wsLbl").inner_text() == "token required"
    page.wait_for_timeout(1000)
    assert sent == []
    page.close()


# What the page says about a reply, or a failed request, that it drops after
# the session changed. Neither Apply nor emptying the Bearer field cancels a
# request already sent, so the message names both and blames neither.
STALE_REPLY = (
    "Reply ignored after the session changed (Apply or a cleared token); "
    "the server may have processed the request."
)
STALE_NO_REPLY = (
    "No reply came before the session changed (Apply or a cleared token); "
    "the server may have processed the request."
)


def test_a_reply_held_across_apply_or_a_cleared_token_is_ignored_and_the_entry_stays_in_the_ledger(
    cockpit_origin, browser
):
    page = browser.new_page(viewport={"width": 1440, "height": 1100})
    page.set_default_timeout(15000)
    page.goto(cockpit_origin + "/", wait_until="domcontentloaded")

    def connected():
        page.wait_for_function(
            "() => document.getElementById('connHint').textContent.startsWith('Connected')"
        )
        page.wait_for_function("() => document.getElementById('wsDot').classList.contains('live')")

    def adjudication_error():
        page.wait_for_function("() => document.querySelector('#adjDetail .err-box') !== null")
        return page.locator("#adjDetail").inner_text()

    _connect(page)
    connected()
    held = []

    def hold(route):
        # The server receives and records the adjudication now; only its
        # reply to the page is held until the session has changed.
        held.append((route, route.fetch()))

    page.route("**/api/v1/adjudicate", hold)
    before = _entry_count(page, cockpit_origin)

    # Across a new Apply.
    page.click("#adjBtn")
    _wait_until(page, lambda: held)
    page.click("#btnApplyConn")
    route, response = held.pop()
    route.fulfill(response=response)
    detail = adjudication_error()
    assert detail == STALE_REPLY, detail
    assert "cancelled" not in detail
    assert _entry_count(page, cockpit_origin) == before + 1

    # Across an emptied Bearer field, which is not an Apply.
    connected()
    page.click("#adjBtn")
    _wait_until(page, lambda: held)
    page.fill("#jwtInp", "")
    page.wait_for_function(
        "() => document.getElementById('connHint').textContent === 'API token cleared. Paste it and press Apply.'"
    )
    route, response = held.pop()
    route.fulfill(response=response)
    detail = adjudication_error()
    assert detail == STALE_REPLY, detail
    assert _entry_count(page, cockpit_origin) == before + 2

    # A request that fails after the session changed gets the no-reply text,
    # and does not stop the new session.
    page.unroute("**/api/v1/adjudicate")
    page.route("**/api/v1/adjudicate", lambda route: held.append((route, None)))
    _connect(page)
    connected()
    page.click("#adjBtn")
    _wait_until(page, lambda: held)
    page.click("#btnApplyConn")
    route, _ = held.pop()
    route.abort()
    detail = adjudication_error()
    assert detail == STALE_NO_REPLY, detail
    connected()
    assert "Automatic retries are stopped" not in page.locator("#connHint").inner_text()
    page.unroute("**/api/v1/adjudicate")
    page.close()


def test_a_stale_poll_reply_does_not_replace_the_connection_hint(cockpit_origin, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 1100})
    page.set_default_timeout(15000)
    held = []

    def hold_first(route):
        if not held:
            held.append(route)  # answered only after the next Apply
        else:
            route.continue_()

    page.route("**/api/v1/state", hold_first)
    page.goto(cockpit_origin + "/", wait_until="domcontentloaded")
    _connect(page, token=WRONG_TOKEN)
    _wait_until(page, lambda: held)
    page.click("#btnApplyConn")
    page.wait_for_function("() => document.getElementById('connHint').textContent.includes('401')")
    page.wait_for_function("() => document.getElementById('wsLbl').textContent === 'refused'")
    held[0].continue_()
    page.wait_for_timeout(1500)
    hint = page.locator("#connHint").inner_text()
    assert hint.startswith("401 — Bearer token required"), hint
    page.unroute("**/api/v1/state")
    page.close()


# The page polls every 5 seconds while the stream is open. This case counts
# what one Apply sends, so the init script keeps that timer from starting.
_NO_AUTOMATIC_POLL = """(() => {
  const original = window.setInterval;
  window.setInterval = function (fn, ms, ...rest) {
    return ms === 5000 ? 0 : original.call(window, fn, ms, ...rest);
  };
})();"""


def test_one_apply_sends_one_poll_and_one_handshake(cockpit_origin, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 1100})
    page.set_default_timeout(15000)
    page.add_init_script(_NO_AUTOMATIC_POLL)
    polls: list[str] = []
    handshakes: list[str] = []
    page.on("request", lambda request: polls.append(request.url) if "/api/v1/state" in request.url else None)
    page.on("websocket", lambda ws: handshakes.append(ws.url))
    page.goto(cockpit_origin + "/", wait_until="domcontentloaded")

    def live_and_settled():
        page.wait_for_function("() => document.getElementById('wsDot').classList.contains('live')")
        page.wait_for_function(
            "() => document.getElementById('connHint').textContent.startsWith('Connected')"
        )
        page.wait_for_timeout(1000)

    # As a person does it: type into the fields, then click Apply. Leaving a
    # field fires its change event; that must not apply on its own.
    page.click("#opSession")
    page.keyboard.type(OPERATOR)
    page.click("#jwtInp")
    page.keyboard.type(TOKEN)
    page.click("#btnApplyConn")
    live_and_settled()
    assert (len(polls), len(handshakes)) == (1, 1)

    # Editing a field and leaving it sends nothing.
    page.click("#opSession")
    page.keyboard.press("End")
    page.keyboard.type("x")
    page.keyboard.press("Backspace")
    page.keyboard.press("Tab")
    page.wait_for_timeout(1000)
    assert (len(polls), len(handshakes)) == (1, 1)

    # Keyboard users apply with Enter in a connection field.
    page.click("#jwtInp")
    page.keyboard.press("Enter")
    live_and_settled()
    assert (len(polls), len(handshakes)) == (2, 2)
    page.close()


def test_emptying_the_bearer_field_stops_every_request_that_carries_the_token(cockpit_origin, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 1100})
    page.set_default_timeout(15000)
    sent: list[tuple[float, str]] = []
    page.on("request", lambda request: sent.append((time.time(), request.url)) if "/api/" in request.url else None)
    page.on("websocket", lambda ws: sent.append((time.time(), ws.url)))
    page.goto(cockpit_origin + "/", wait_until="domcontentloaded")
    _connect(page)
    page.wait_for_function("() => document.getElementById('wsDot').classList.contains('live')")
    page.wait_for_function(
        "() => document.getElementById('connHint').textContent.startsWith('Connected')"
    )
    # The next automatic poll is answered by the server now, but its reply
    # reaches the page only after the field is emptied.
    held = []

    def hold_one(route):
        if held:
            route.continue_()
        else:
            held.append((route, route.fetch()))

    page.route("**/api/v1/state", hold_one)
    _wait_until(page, lambda: held)
    # A token edited to another value still waits for Apply.
    page.click("#jwtInp")
    page.keyboard.press("End")
    page.keyboard.type("x")
    page.wait_for_timeout(500)
    assert page.evaluate("() => st.ws !== null && st.ws.readyState === WebSocket.OPEN")
    # Select all and type a space: the field is empty once trimmed.
    page.keyboard.press("Control+A")
    page.keyboard.type(" ")
    cleared = time.time()
    page.wait_for_function(
        "() => document.getElementById('connHint').textContent === 'API token cleared. Paste it and press Apply.'"
    )
    assert page.evaluate("() => st.ws === null && session.token === ''")
    assert page.locator("#wsLbl").inner_text() == "token required"
    assert "live" not in (page.get_attribute("#wsDot", "class") or "")
    # The held reply is a 200 with the server state; it must not bring back
    # "Connected" over the cleared hint.
    route, response = held[0]
    assert response.status == 200
    route.fulfill(response=response)
    page.wait_for_timeout(1500)
    assert page.locator("#connHint").inner_text() == "API token cleared. Paste it and press Apply."
    page.wait_for_timeout(11000)  # two poll periods
    assert [url for at, url in sent if at > cleared] == []
    assert page.locator("#connHint").inner_text() == "API token cleared. Paste it and press Apply."
    page.unroute("**/api/v1/state")
    page.close()


def test_a_held_enter_applies_once(cockpit_origin, browser):
    page = browser.new_page(viewport={"width": 1440, "height": 1100})
    page.set_default_timeout(15000)
    page.add_init_script(_NO_AUTOMATIC_POLL)
    polls: list[str] = []
    handshakes: list[str] = []
    page.on("request", lambda request: polls.append(request.url) if "/api/v1/state" in request.url else None)
    page.on("websocket", lambda ws: handshakes.append(ws.url))
    page.goto(cockpit_origin + "/", wait_until="domcontentloaded")
    page.fill("#opSession", OPERATOR)
    page.fill("#jwtInp", TOKEN)
    page.evaluate(
        """() => {
            window.__enter = [];
            document.getElementById('jwtInp').addEventListener('keydown', (event) => {
                window.__enter.push([event.repeat, event.keyCode]);
            }, true);
        }"""
    )
    page.focus("#jwtInp")
    page.keyboard.down("Enter")
    page.wait_for_function("() => document.getElementById('wsDot').classList.contains('live')")
    page.wait_for_function(
        "() => document.getElementById('connHint').textContent.startsWith('Connected')"
    )
    # Held down, the key repeats its keydown with repeat set.
    for _ in range(5):
        page.keyboard.down("Enter")
    page.keyboard.up("Enter")
    # The same as synthetic events, and the keydown Safari sends when Enter
    # confirms an IME composition (keyCode 229).
    page.evaluate(
        """() => {
            const field = document.getElementById('jwtInp');
            for (let i = 0; i < 5; i++) {
                field.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', repeat: true, bubbles: true, cancelable: true}));
            }
            const ime = new KeyboardEvent('keydown', {key: 'Enter', bubbles: true, cancelable: true});
            Object.defineProperty(ime, 'keyCode', {get: () => 229});
            field.dispatchEvent(ime);
        }"""
    )
    page.wait_for_timeout(1500)
    seen = page.evaluate("() => window.__enter")
    assert seen[0][0] is False and len(seen) == 12
    assert all(repeat for repeat, _ in seen[1:11]) and seen[11] == [False, 229]
    assert (len(polls), len(handshakes)) == (1, 1)
    assert page.locator("#wsDot").get_attribute("class") == "ws-dot live"
    page.close()


def test_an_object_valued_trajectory_field_hides_no_later_event(cockpit_origin, browser):
    # Guard: the defect was fixed in 7170917, so this passes there; it fails
    # on 63264bc (no frame-after in the stream).
    hostile = {"toString": 1, "valueOf": 1}
    page = browser.new_page(viewport={"width": 1440, "height": 1100})
    page.set_default_timeout(15000)

    def frame(marker, value):
        return json.dumps({
            "type": "TRAJECTORY_UPDATE",
            "payload": {
                "s_score": value,
                "pressure": value,
                "velocity": value,
                "capacity": value,
                "ds_de": 0.0,
                "d2s_de2": 0.0,
                "ces_state": "REST",
                "membrane_decision": marker,
                "operating_mode": "SHADOW_PASSIVE",
            },
        })

    def socket(ws):
        ws.send(frame("frame-before", 1.1))
        ws.send(frame("frame-hostile", hostile))
        ws.send(frame("frame-after", 1.2))

    page.route_web_socket("**/ws/vps", socket)
    page.route(
        "**/api/v1/state",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"mode": "SHADOW_PASSIVE", "s_score": hostile, "pressure": hostile, "capacity": hostile}),
        ),
    )
    page.goto(cockpit_origin + "/", wait_until="domcontentloaded")
    _connect(page)
    page.wait_for_function(
        "() => document.getElementById('connHint').textContent.startsWith('Connected')"
    )
    page.wait_for_function("() => document.getElementById('estream').innerText.includes('frame-after')")
    stream = page.locator("#estream").inner_text()
    assert "frame-before" in stream and "frame-hostile" in stream
    page.unroute("**/api/v1/state")
    page.click("#adjBtn")
    page.wait_for_function("() => document.getElementById('adjBadge').textContent.length > 0")
    page.wait_for_function("() => document.getElementById('adjDetail').innerText.startsWith('S=')")
    assert page.locator("#adjDetail .err-box").count() == 0
    page.close()


def test_the_header_fits_a_375_px_screen_and_keeps_one_row_at_1280(cockpit_origin, browser):
    page = browser.new_page(viewport={"width": 375, "height": 812})
    page.set_default_timeout(15000)
    page.goto(cockpit_origin + "/", wait_until="domcontentloaded")
    _connect(page)
    page.wait_for_function("() => document.getElementById('wsDot').classList.contains('live')")
    overflow = "() => document.scrollingElement.scrollWidth - window.innerWidth"
    controls = (
        ".tab[data-tab='cockpit']",
        ".tab[data-tab='forensics']",
        ".tab[data-tab='ceremony']",
        "#wsDot",
        "#wsLbl",
        "#apiBase",
        "#wsBase",
        "#opSession",
        "#jwtInp",
        "#btnApplyConn",
    )
    for tab in ("forensics", "ceremony", "cockpit"):
        page.click(f".tab[data-tab='{tab}']")
        assert page.locator(f"#tab-{tab}").is_visible()
        assert page.evaluate(overflow) <= 0
        page.evaluate("() => window.scrollTo(0, 0)")
        for selector in controls:
            box = page.locator(selector).bounding_box()
            assert box is not None and box["width"] > 0, selector
            assert box["x"] >= 0 and box["x"] + box["width"] <= 375 + 0.5, (selector, box)
            hit = page.evaluate(
                """(selector) => {
                    const el = document.querySelector(selector);
                    const r = el.getBoundingClientRect();
                    const top = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
                    return el === top || el.contains(top);
                }""",
                selector,
            )
            assert hit, selector
    label = page.locator("#wsLbl")
    assert label.inner_text() == cockpit_origin.split("://", 1)[1] + "/ws/vps"
    assert label.evaluate("(el) => el.scrollWidth <= el.clientWidth")  # not cut off
    _shot(page, "pr148_header_375.png")

    page.set_viewport_size({"width": 1280, "height": 900})
    header = page.locator(".hdr").bounding_box()
    assert header is not None and header["height"] == 44
    for selector in (".logo", ".tabs", ".hdr-r"):
        box = page.locator(selector).bounding_box()
        assert box is not None and box["y"] >= header["y"] and box["y"] + box["height"] <= header["y"] + 44, selector
    assert page.evaluate(overflow) <= 0
    _shot(page, "pr148_header_1280.png")
    page.close()
