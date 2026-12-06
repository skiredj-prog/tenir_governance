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


def _launch(port: int, ledger: Path) -> subprocess.Popen:
    env = os.environ.copy()
    env.update(
        {
            "TENIR_API_TOKEN": TOKEN,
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

