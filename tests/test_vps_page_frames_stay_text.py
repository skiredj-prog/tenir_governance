"""Headless Chrome check that the VPS live page writes frame fields as text.

r5_websocket/vps_live/vps_r5_live.html shows WebSocket frames in its frame
stream. Any holder of the API token can put text in those frames: the note
and author of an OPERATOR_NOTE, or the case_id of an adjudication, which the
server sends back as the workflow_id of TRAJECTORY_UPDATE. The page is served
here from a loopback HTTP server and connected to a real R5 server. Its
WebSocket URL is fixed to ws://localhost:8000, so Chromium maps that address
to the test server's port. The Three.js scripts it loads from a CDN are
replaced by a small stub, so the test needs no network, and the token is put
in localStorage before load, so no prompt() opens.

The skip and require rules are those of test_operator_cockpit_browser.py.
The page's token handling (localStorage, prompt, a bearer.<token>
subprotocol) is unchanged and not covered here.
"""

from __future__ import annotations

import base64
import functools
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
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

TOKEN = "vps-page-browser-token-0123456789abcdef"
OPERATOR = "operator-1"
SECRET = "vps-page-browser-oath-secret-0123456789"
NOTE = "note-marker <img src=x onerror=window.__xss=1>"
AUTHOR = "<img src=x onerror=window.__xss=2>"
CASE_ID = "case-marker <svg/onload=window.__xss=3><script>window.__xss=4</script>"
REPO = Path(__file__).resolve().parents[1]
R5_ROOT = REPO / "r5_hardened" / "IRON_OMEGA_R5"
VPS_DIR = R5_ROOT / "r5_websocket" / "vps_live"
VPS_PAGE = "vps_r5_live.html"
_ARTIFACT_ENV = os.environ.get("COCKPIT_ARTIFACT_DIR", "")

_EXPLICIT_CHROME = os.environ.get("CHROME_PATH", "")
if REQUIRE_BROWSER:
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

# Enough of THREE for the page's scene code to run without WebGL: every
# property, call and construction returns the stub, a number is 0, and the
# renderer's domElement is a real canvas.
THREE_STUB = """(() => {
  const canvas = document.createElement('canvas');
  let stub;
  const handler = {
    get(target, key) {
      if (key === Symbol.toPrimitive) return () => 0;
      if (key === 'then') return undefined;
      if (key === 'domElement') return canvas;
      return stub;
    },
    set() { return true; },
    apply() { return stub; },
    construct() { return stub; },
  };
  stub = new Proxy(function () {}, handler);
  window.THREE = stub;
})();"""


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
            raise RuntimeError(f"R5 server exited early:\n{output}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return process
        except OSError:
            time.sleep(0.1)
    process.kill()
    raise RuntimeError("R5 server did not accept connections")


def _stop(process: subprocess.Popen) -> None:
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002 - signature of the base class
        pass


def _serve(directory: Path) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_QuietHandler, directory=str(directory)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_vps_page_writes_operator_notes_and_frame_fields_as_text(tmp_path):
    port = _free_port()
    process = _launch(port, tmp_path / "ledger.jsonl")
    static = _serve(VPS_DIR)
    page_origin = f"http://127.0.0.1:{static.server_address[1]}"
    api_origin = f"http://127.0.0.1:{port}"
    try:
        with sync_playwright() as playwright:
            args = [
                "--no-sandbox",
                "--disable-gpu",
                "--no-proxy-server",
                # The page always connects to ws://localhost:8000/ws/vps.
                f"--host-resolver-rules=MAP localhost:8000 127.0.0.1:{port}",
            ]
            if CHROME:
                browser = playwright.chromium.launch(executable_path=CHROME, args=args)
            else:
                browser = playwright.chromium.launch(args=args)
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 800})
                context.add_init_script(
                    "try { localStorage.setItem('tenir_api_token', %s); } catch (_) {}" % json.dumps(TOKEN)
                )

                def offline(route):
                    url = route.request.url
                    if url.startswith(page_origin + "/") or url.startswith(api_origin + "/"):
                        route.continue_()
                    elif url.endswith("/three.min.js"):
                        route.fulfill(status=200, content_type="text/javascript", body=THREE_STUB)
                    elif url.endswith("/OrbitControls.js"):
                        route.fulfill(status=200, content_type="text/javascript", body="")
                    else:
                        route.abort()

                context.route("**/*", offline)
                page = context.new_page()
                page.set_default_timeout(15000)
                dialogs: list[str] = []
                page.on("dialog", lambda dialog: (dialogs.append(dialog.message), dialog.dismiss()))
                page.goto(f"{page_origin}/{VPS_PAGE}", wait_until="domcontentloaded")
                page.wait_for_function("() => document.getElementById('ws-label').textContent === 'CONNECTED'")

                # A second client with the token sends a note to every client.
                other = context.new_page()
                other.goto(api_origin + "/health")
                protocol = "bearer.b64url." + base64.urlsafe_b64encode(TOKEN.encode()).decode().rstrip("=")
                outcome = other.evaluate(
                    """([url, protocol, frame]) => new Promise((resolve) => {
                        const ws = new WebSocket(url, [protocol]);
                        ws.onopen = () => { ws.send(frame); setTimeout(() => { ws.close(); resolve('sent'); }, 300); };
                        ws.onclose = (event) => resolve('closed:' + event.code);
                    })""",
                    [
                        f"ws://127.0.0.1:{port}/ws/vps",
                        protocol,
                        json.dumps({"type": "OPERATOR_NOTE", "payload": {"note": NOTE, "operator_id": AUTHOR}}),
                    ],
                )
                assert outcome == "sent"
                # Any token holder also chooses the case_id of an adjudication.
                response = page.request.post(
                    api_origin + "/api/v1/adjudicate",
                    headers={"Authorization": "Bearer " + TOKEN},
                    data={"raw_input": "query the research project status", "case_id": CASE_ID},
                )
                assert response.ok, response.text()

                stream = "() => document.getElementById('frame-stream').textContent"
                page.wait_for_function(f"() => ({stream})().includes('note-marker')")
                page.wait_for_function(f"() => ({stream})().includes('case-marker')")
                page.wait_for_timeout(500)  # time for an onerror or onload to run
                for tag in ("script", "img", "svg"):
                    assert page.locator(f"#frame-stream {tag}").count() == 0, tag
                assert page.evaluate("() => window.__xss") is None
                text = page.evaluate(stream)
                assert AUTHOR + ": " + NOTE in text
                assert CASE_ID in text
                assert dialogs == []
                if _ARTIFACT_ENV:
                    Path(_ARTIFACT_ENV).mkdir(parents=True, exist_ok=True)
                    page.screenshot(path=str(Path(_ARTIFACT_ENV) / "vps_frames_as_text.png"))
                else:
                    page.screenshot(path=str(Path(tempfile.mkdtemp(prefix="tenir-vps-browser-")) / "vps_frames_as_text.png"))
            finally:
                browser.close()
    finally:
        static.shutdown()
        static.server_close()
        _stop(process)
