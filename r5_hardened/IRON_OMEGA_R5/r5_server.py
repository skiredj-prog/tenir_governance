"""
R5 IRON OMEGA: Unified FastAPI Server
======================================
Integrates all four R5 components into the V42CIron API:

  R5.1 Neuro-Symbolic  → /api/v1/adjudicate now routes through NSL inference engine
  R5.2 Graph Ontology  → All state persisted to Neo4j (replaces in-memory lists)
  R5.3 WebSocket VPS   → /ws/vps broadcasts live trajectory to 3D VPS engine
  R5.4 Distributed Crypto → Merkle ledger with consensus broadcast

Usage (loopback only — the cockpit is served from this same origin), from the
repository root, after python -m pip install -e '.[r5]' and with the variables
of docs/GETTING_STARTED.md set:
  PYTHONPATH=r5_hardened/IRON_OMEGA_R5 uvicorn r5_hardened.IRON_OMEGA_R5.r5_server:app --host 127.0.0.1 --port 8000 --no-proxy-headers
  Then open http://127.0.0.1:8000/
  Run one process per ledger: a second process (for example a second uvicorn
  worker from --workers) finds the ledger lock taken and refuses to start.

Environment variables:
  NEO4J_URI          bolt://localhost:7687
  NEO4J_USER         neo4j
  NEO4J_PASSWORD     <required when enabling Neo4j; the .env.example placeholder refuses to start>
  NEO4J_DATABASE     tenir
  NEO4J_SEED         true  (seed partner_a/partner_b ontology on first run)
  OLLAMA_MODEL       tenir-nsl:latest  (or "grammar" for grammar-only mode)
  OLLAMA_URL         http://localhost:11434
  LEDGER_PATH        ledger/tenir_ledger.jsonl
  OATH_SECRET        <production secret>
  PEER_NODES         https://node2:8443,https://node3:8443 (comma-separated; valid TLS certificates required;
                     each peer must list the name used to call it in its TENIR_ALLOWED_HOSTS)
  TENIR_ALLOWED_HOSTS  extra host names accepted in Host (comma-separated, no port; loopback is always accepted)
  TENIR_CORS_ORIGINS   loopback origins allowed by CORS, as a browser sends them (comma-separated,
                     e.g. http://localhost:5173); empty by default, anything else refuses to start
"""

import errno
import os
import re
import json
import logging
import base64
import hashlib
import hmac
import ipaddress
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Optional, List
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import FastAPI, WebSocket, HTTPException, Depends, Header, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, PlainTextResponse
from pydantic import BaseModel, Field
from tenir_kernel import KernelPolicy, TenirKernel
from tenir_kernel.schema import validate_runtime_object

# R5 components
from r5_neuro_symbolic.inference.nsl_inference import (
    NSLInferenceEngine, NSLInferenceConfig, get_inference_engine
)
from r5_graph_ontology.neo4j_graph import (
    Neo4jGraphDB, startup as db_startup, shutdown as db_shutdown, get_db
)
from r5_websocket.hub.ws_hub import (
    WebSocketHub, get_hub, handle_client
)
from r5_distributed_crypto.merkle.distributed_ledger import (
    DistributedLedger, KeyCeremony, PeerNode, ConsensusBroadcast,
    get_ledger, get_ceremony
)

# Kernel (unchanged from V42CIron)
from core.trajectory import TrajectoryKernel
from core.ces_matrix import CESMatrix, CESState
from tenir_governance.policy_engine import PolicyEngine
from tenir_governance.nomenclature import MembraneDecisionNames, OperatingModeNames

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("r5.server")


# ─── LIFESPAN ─────────────────────────────────────────────────────────────────

# The secrets shipped in .env.example are public. A copy left unchanged must
# not start a server whose only access control is that token.
_PLACEHOLDER_SECRET_MARKER = "replace-with"


def _is_placeholder_secret(value: str) -> bool:
    return _PLACEHOLDER_SECRET_MARKER in value.strip().lower()


# The used oath nonces and the current mode live in this process's memory,
# rebuilt from the ledger at start, and the ledger file has no lock of its
# own. Two processes on one ledger would each accept the same oath once and
# write interleaved hash chains. The lock file below is held for the life of
# the process, so a second process (a second uvicorn worker, or a second
# server started on the same LEDGER_PATH) refuses to start.
# The lock file is named after the ledger's real path, so a symlink to the
# ledger, or to its directory, names the same lock. A hard link to the
# ledger file does not.
def _ledger_lock_path(ledger_path: str) -> Path:
    return Path(os.path.realpath(ledger_path) + ".lock")


def _acquire_ledger_lock(ledger_path: str):
    lock_path = _ledger_lock_path(ledger_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "a+b")
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES, errno.EDEADLK):
            raise RuntimeError(
                f"Another process holds the ledger lock {lock_path}. Run one server "
                "process per ledger: no --workers above 1, and no second server on "
                "the same LEDGER_PATH."
            ) from None
        raise RuntimeError(f"Could not lock the ledger at {lock_path}: {exc}") from exc
    return handle


def _release_ledger_lock(handle) -> None:
    # Closing the file releases the lock on every platform.
    handle.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("[R5] Starting IRON OMEGA R5 server…")

    api_token = os.getenv("TENIR_API_TOKEN", "")
    if len(api_token) < 32:
        raise RuntimeError("TENIR_API_TOKEN must be configured with at least 32 characters.")
    if _is_placeholder_secret(api_token):
        raise RuntimeError("TENIR_API_TOKEN still holds the .env.example placeholder. Generate a random secret.")
    app.state.api_token = api_token
    app.state.operator_id = os.getenv("TENIR_OPERATOR_ID", "").strip()
    if not app.state.operator_id:
        raise RuntimeError("TENIR_OPERATOR_ID is required for signed mode transitions.")

    # Initialize Neo4j
    neo4j_uri = os.getenv("NEO4J_URI", "bolt://localhost:7687")
    neo4j_user = os.getenv("NEO4J_USER", "neo4j")
    neo4j_pass = os.getenv("NEO4J_PASSWORD", "").strip()
    neo4j_db = os.getenv("NEO4J_DATABASE", "tenir")
    neo4j_seed = os.getenv("NEO4J_SEED", "false").lower() == "true"
    # Checked before the try below, which turns any Neo4j error into a warning.
    if neo4j_pass and _is_placeholder_secret(neo4j_pass):
        raise RuntimeError(
            "NEO4J_PASSWORD still holds the .env.example placeholder. "
            "Generate a random password (or, when you start the server directly, "
            "not with docker compose, leave it empty to run without the graph)."
        )

    try:
        if not neo4j_pass:
            raise RuntimeError("NEO4J_PASSWORD is unset; graph features are disabled")
        await db_startup(
            uri=neo4j_uri,
            auth=(neo4j_user, neo4j_pass),
            database=neo4j_db,
            seed=neo4j_seed,
        )
        logger.info("[R5] Neo4j connected")
    except Exception as e:
        logger.warning(f"[R5] Neo4j unavailable ({e}) — graph features disabled")

    # Initialize NSL inference engine
    ollama_model = os.getenv("OLLAMA_MODEL", "tenir-nsl:latest")
    grammar_only = ollama_model.lower() == "grammar"
    nsl_config = NSLInferenceConfig(
        model_name=ollama_model,
        grammar_only_mode=grammar_only,
        ollama_base_url=os.getenv("OLLAMA_URL", "http://localhost:11434"),
    )
    get_inference_engine(nsl_config)
    logger.info(f"[R5] NSL inference: {'grammar-only' if grammar_only else f'LLM={ollama_model}'}")

    # Kernel 5.7.6 exposes PolicyEngine.default() only. Older profile names
    # (um6p_shadow_v4, ocp_sovereign_pilot) are not factories on this package.
    # Docker Compose already defaults TENIR_POLICY_PROFILE to "default".
    policy_profile = os.getenv("TENIR_POLICY_PROFILE", "default").strip().lower()
    if policy_profile not in {"default", "canonical"}:
        raise RuntimeError(
            "TENIR_POLICY_PROFILE must be 'default' or 'canonical' on kernel 5.7.6. "
            f"Received {policy_profile!r}."
        )
    app.state.policy = PolicyEngine.default()
    app.state.policy.validate()
    logger.info(f"[R5] Governance policy: {app.state.policy.version}")

    # Initialize distributed ledger + key ceremony
    ledger_path = os.getenv("LEDGER_PATH", "ledger/tenir_ledger.jsonl")
    oath_secret = os.getenv("OATH_SECRET", "").strip()
    if len(oath_secret) < 32:
        raise RuntimeError(
            "OATH_SECRET environment variable is required and must contain at least 32 characters. "
            "This secret signs the SHADOW->ENFORCE oath ceremony (KeyCeremony). "
            "There is no safe default: starting with an unset or short "
            "signing secret would allow forged mode-transition oaths."
        )
    if _is_placeholder_secret(oath_secret):
        raise RuntimeError("OATH_SECRET still holds the .env.example placeholder. Generate a random secret.")
    ledger_lock = _acquire_ledger_lock(ledger_path)
    try:
        async with _holding_ledger(app, ledger_path, oath_secret):
            yield
    finally:
        _release_ledger_lock(ledger_lock)

    # Shutdown
    await db_shutdown()
    logger.info("[R5] Shutdown complete")


@asynccontextmanager
async def _holding_ledger(app: FastAPI, ledger_path: str, oath_secret: str):
    """The part of the start that runs with the ledger lock held."""
    ledger = get_ledger(ledger_path)
    used_nonces = ledger.recover_used_nonces()
    ceremony = get_ceremony(oath_secret, used_nonces=used_nonces)
    logger.info(
        "[R5] Oath freshness: max_age=%ss future_skew=%ss",
        ceremony.max_age_seconds,
        ceremony.future_skew_seconds,
    )
    logger.info(f"[R5] Distributed ledger: {ledger_path}")

    # Initialize peer nodes for consensus
    peer_urls = [u.strip() for u in os.getenv("PEER_NODES", "").split(",") if u.strip()]
    if peer_urls:
        peers = [PeerNode(node_id=f"peer-{i}", url=url, public_key="") for i, url in enumerate(peer_urls)]
        app.state.consensus = ConsensusBroadcast(peers, api_token=app.state.api_token)
        logger.info(f"[R5] Consensus peers: {peer_urls}")
    else:
        app.state.consensus = ConsensusBroadcast([], api_token=app.state.api_token)
        logger.info("[R5] Single-node mode (no peers)")

    # Initialize kernel (stateful trajectory engine)
    app.state.kernel = TrajectoryKernel(epsilon=app.state.policy.epsilon)
    app.state.tenir_kernel = TenirKernel(
        KernelPolicy(
            version=f"tenir-kernel-adapter-2.0:{app.state.policy.version}",
            epsilon=app.state.policy.epsilon,
            hard_veto_below=app.state.policy.s_block_floor,
            flag_below=app.state.policy.s_alert_floor,
        )
    )
    app.state.ces = CESMatrix()
    configured_mode = os.getenv("TENIR_MODE", OperatingModeNames.SHADOW_PASSIVE).upper()
    if configured_mode not in {"SHADOW_OFF", "SHADOW_PASSIVE", "SHADOW_CRITICAL", "ENFORCE"}:
        raise RuntimeError("TENIR_MODE must be SHADOW_OFF, SHADOW_PASSIVE, SHADOW_CRITICAL, or ENFORCE")
    if ledger.entry_count == 0 and configured_mode in {"SHADOW_CRITICAL", "ENFORCE"}:
        raise RuntimeError(
            "An empty ledger must bootstrap in SHADOW_OFF or SHADOW_PASSIVE; "
            "use signed transitions to enter SHADOW_CRITICAL and then ENFORCE."
        )
    # The ledger is authoritative: after a restart the mode recorded by its
    # last entry that records one (the target of a transition, or the mode an
    # adjudication was recorded under, see recover_last_mode) wins over
    # TENIR_MODE, which applies only to a ledger with no such entry, such as
    # an empty one.
    app.state.mode = ledger.recover_last_mode(default=configured_mode)
    if app.state.mode != configured_mode:
        logger.warning(
            "[R5] Mode %s recovered from the ledger; TENIR_MODE=%s is ignored.",
            app.state.mode,
            configured_mode,
        )
    app.state.tenant_id = os.getenv("TENANT_ID", "partner_a")

    logger.info("[R5] IRON OMEGA R5 ready")
    yield


# ─── HOST ALLOWLIST ───────────────────────────────────────────────────────────

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_HOST_FORBIDDEN_CHARACTERS = frozenset("@/\\?#*% \t\r\n")
_HOST_NAME = re.compile(r"[a-z0-9_](?:[a-z0-9_-]*[a-z0-9_])?(?:\.[a-z0-9_](?:[a-z0-9_-]*[a-z0-9_])?)*")


def _split_authority(value: str) -> tuple[Optional[str], Optional[int]]:
    """Return the lower-case hostname and the port of ``host[:port]``.

    A value a browser would not send as Host (userinfo, a path, a wildcard,
    whitespace, a port that is not a number) gives ``(None, None)``.
    """
    if not value or any(ch in _HOST_FORBIDDEN_CHARACTERS for ch in value):
        return None, None
    try:
        parts = urlsplit("//" + value)
        port = parts.port
    except ValueError:
        return None, None
    return parts.hostname or None, port


def _parse_allowed_hosts(raw: str) -> frozenset[str]:
    """Loopback names plus the comma-separated names of ``TENIR_ALLOWED_HOSTS``.

    Each entry is a host name or an IP address, without scheme, port, path
    or wildcard. A malformed entry stops the process instead of widening
    the list.
    """
    names = set(_LOOPBACK_HOSTS)
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        name, port = _split_authority(item)
        valid = name is not None and port is None and ":" not in item.replace(f"[{name}]", "")
        if valid:
            try:
                ipaddress.ip_address(name)
            except ValueError:
                valid = _HOST_NAME.fullmatch(name) is not None
        if not valid:
            raise RuntimeError(
                "TENIR_ALLOWED_HOSTS takes host names or IP addresses separated by commas, "
                f"without scheme, port, path or wildcard. Received {item!r}."
            )
        names.add(name)
    return frozenset(names)


# An origin exactly as a browser sends it in Origin, on a loopback name.
_CORS_ORIGIN = re.compile(r"(https?)://(localhost|127\.0\.0\.1|\[::1\])(?::([1-9][0-9]{0,4}))?")
_DEFAULT_PORTS = {"http": 80, "https": 443}


def _parse_cors_origins(raw: str) -> list[str]:
    """The comma-separated origins of ``TENIR_CORS_ORIGINS``, loopback only.

    Each entry is written as a browser sends ``Origin``: ``http://`` or
    ``https://``, then ``localhost``, ``127.0.0.1`` or ``[::1]``, then an
    optional port that is not the scheme's default, in lower case, with no
    path and no trailing slash. CORSMiddleware compares that text exactly,
    so another spelling would never match. Such an entry, a wildcard or a
    name that is not loopback stops the process instead of widening the
    list. Empty (the default) gives no cross-origin page CORS access to the
    HTTP API. /ws/vps does not use CORS: it accepts a handshake that carries
    the token from any loopback Origin (or none), whatever this list holds.
    """
    origins: list[str] = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        match = _CORS_ORIGIN.fullmatch(item)
        valid = match is not None
        if valid and match.group(3) is not None:
            port = int(match.group(3))
            valid = port <= 65535 and port != _DEFAULT_PORTS[match.group(1)]
        if not valid:
            raise RuntimeError(
                "TENIR_CORS_ORIGINS takes loopback origins separated by commas, written as a browser "
                "sends them: http:// or https://, then localhost, 127.0.0.1 or [::1], then an optional "
                f"port, in lower case, without path, trailing slash or wildcard. Received {item!r}."
            )
        if item not in origins:
            origins.append(item)
    return origins


class HostAllowlistMiddleware:
    """Refuse HTTP requests and WebSocket handshakes whose Host is not allowed.

    A page on another site that rebinds its own name to 127.0.0.1 talks to
    this process as if it were same-origin, but its requests still carry
    that name in Host. The bearer token stays the access control; this check
    keeps such a page from reaching any route, including the cockpit page
    and /health. A request without exactly one Host header is refused.
    """

    def __init__(self, app, allowed_hosts: frozenset[str]) -> None:
        self.app = app
        self.allowed_hosts = allowed_hosts

    def _allowed(self, scope) -> bool:
        values = [value for key, value in scope.get("headers") or () if key.lower() == b"host"]
        if len(values) != 1:
            return False
        try:
            text = values[0].decode("ascii")
        except UnicodeDecodeError:
            return False
        name, _ = _split_authority(text.strip())
        return name is not None and name in self.allowed_hosts

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] not in ("http", "websocket") or self._allowed(scope):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008, "reason": "Host not allowed"})
            return
        response = PlainTextResponse(
            "Host not allowed", status_code=400, headers={"Cache-Control": "no-store"}
        )
        await response(scope, receive, send)


# ─── REQUEST BODY LIMIT ───────────────────────────────────────────────────────

# The largest body a client of this API sends is a schema 1.2 runtime object
# (the quickstart example is under 2 KB). Routes parse their body before the
# bearer check runs, so this limit bounds the body a client without the token
# can make one request read. It does not bound the request headers: uvicorn
# parses them before any middleware runs, and its httptools parser (the
# default with uvicorn[standard]) sets no limit on their size; h11 refuses a
# header block once more than 16 KiB of it is buffered unfinished.
MAX_REQUEST_BODY_BYTES = 64 * 1024
# A Content-Length with more digits than this is refused without converting
# it (int() refuses strings over 4,300 digits).
_MAX_CONTENT_LENGTH_DIGITS = 20


def _too_large_response() -> PlainTextResponse:
    return PlainTextResponse(
        "Request body too large", status_code=413, headers={"Cache-Control": "no-store"}
    )


class RequestBodyLimitMiddleware:
    """Refuse an HTTP request body larger than ``max_bytes`` with 413.

    A declared Content-Length above the limit, or one that is not a plain
    number, is refused before any byte of the body is read. A body sent
    without a length (chunked) is counted as it arrives: once it passes the
    limit the client gets 413, the application is told the client left, and
    whatever the application still sends is dropped.
    """

    def __init__(self, app, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    def _declared_too_large(self, scope) -> bool:
        for key, value in scope.get("headers") or ():
            if key.lower() != b"content-length":
                continue
            text = value.decode("latin-1").strip()
            if (
                not text.isascii()
                or not text.isdigit()
                or len(text) > _MAX_CONTENT_LENGTH_DIGITS
                or int(text) > self.max_bytes
            ):
                return True
        return False

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if self._declared_too_large(scope):
            await _too_large_response()(scope, receive, send)
            return

        received = 0
        refused = False
        response_started = False

        async def limited_receive():
            nonlocal received, refused
            if refused:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    refused = True
                    if not response_started:
                        await _too_large_response()(scope, receive, send)
                    return {"type": "http.disconnect"}
            return message

        async def guarded_send(message):
            nonlocal response_started
            if refused:
                return
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        await self.app(scope, limited_receive, guarded_send)


# ─── APP ──────────────────────────────────────────────────────────────────────

app = FastAPI(
    title="TENIR 2C — IRON OMEGA R5",
    version="5.0.0",
    description="Neuro-Symbolic Governance Platform: NSL + Neo4j + Live VPS + Distributed Crypto",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
cors_origins = _parse_cors_origins(os.getenv("TENIR_CORS_ORIGINS", ""))
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Authorization", "Content-Type"],
)
# Middleware added later runs earlier. Order of a request: Host check, then
# the body limit, then CORS, then the route.
app.add_middleware(RequestBodyLimitMiddleware, max_bytes=MAX_REQUEST_BODY_BYTES)
# Added last, so it runs first: a refused Host never reaches CORS or a route.
_ALLOWED_HOSTS = _parse_allowed_hosts(os.getenv("TENIR_ALLOWED_HOSTS", ""))
app.add_middleware(HostAllowlistMiddleware, allowed_hosts=_ALLOWED_HOSTS)


def _secret_equals(supplied: str, expected: str) -> bool:
    """Constant-time comparison that accepts any text.

    ``hmac.compare_digest`` raises TypeError on a str with non-ASCII
    characters, which surfaced as a 500. Comparing UTF-8 bytes keeps the
    constant-time property and turns such input into an ordinary mismatch.
    ``surrogatepass`` covers a lone surrogate sent through JSON.
    """
    return hmac.compare_digest(
        supplied.encode("utf-8", "surrogatepass"),
        expected.encode("utf-8", "surrogatepass"),
    )


async def require_api_token(authorization: Optional[str] = Header(default=None)) -> None:
    expected = getattr(app.state, "api_token", "") or os.getenv("TENIR_API_TOKEN", "")
    scheme, _, supplied = (authorization or "").partition(" ")
    if len(expected) < 32:
        raise HTTPException(status_code=503, detail="TENIR API token is not configured")
    if scheme.lower() != "bearer" or not _secret_equals(supplied, expected):
        raise HTTPException(status_code=401, detail="Bearer token required")


async def require_operator(operator_id: str) -> None:
    configured = getattr(app.state, "operator_id", "") or os.getenv("TENIR_OPERATOR_ID", "")
    if not configured or not _secret_equals(operator_id, configured):
        raise HTTPException(status_code=403, detail="Operator identity is not authorized")


# The cockpit is one static file. It is not a directory mount, so the API
# process cannot be asked to read arbitrary paths out of the repository.
_COCKPIT_PATH = (
    Path(__file__).resolve().parents[2] / "interface" / "TENIR_Interface_2cIronOmega_v1.html"
)


def _cockpit_file() -> HTMLResponse:
    """Serve the cockpit with a per-response script nonce.

    The page is one HTML file with a static stylesheet and script. The nonce
    allows those two blocks and nothing else: no unsafe-eval, no extra inline
    script. Style attributes already written in the file stay allowed;
    connect-src is this origin only, so a link or a typed base cannot send
    the bearer token to another local port.
    """
    if not _COCKPIT_PATH.is_file():
        raise HTTPException(status_code=404, detail="Operator cockpit HTML is not installed")
    raw = _COCKPIT_PATH.read_text(encoding="utf-8")
    nonce = secrets.token_urlsafe(18)
    html = raw.replace("<style>", f'<style nonce="{nonce}">', 1)
    html = html.replace("<script>", f'<script nonce="{nonce}">', 1)
    policy = (
        "default-src 'none'; "
        f"script-src 'nonce-{nonce}'; "
        "script-src-attr 'none'; "
        f"style-src 'nonce-{nonce}'; "
        "style-src-attr 'unsafe-inline'; "
        "img-src data:; "
        "connect-src 'self'; "
        "base-uri 'none'; form-action 'none'; object-src 'none'; frame-ancestors 'none'"
    )
    return HTMLResponse(
        html,
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": policy,
            "Cross-Origin-Opener-Policy": "same-origin",
            "Cross-Origin-Resource-Policy": "same-origin",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/", include_in_schema=False)
async def operator_cockpit():
    """Operator cockpit, forensics, and ceremony UI. Same origin as the API."""
    return _cockpit_file()


@app.get("/cockpit", include_in_schema=False)
async def operator_cockpit_alias():
    return _cockpit_file()


_B64URL_UNPADDED = re.compile(r"[A-Za-z0-9_-]+")


def _decode_b64url_token(raw: str) -> str:
    """Decode a token carried in a WebSocket subprotocol.

    Browsers cannot set an Authorization header on WebSocket, and a raw
    secret is not always a legal subprotocol token. base64url (no padding)
    stays inside the RFC 6455 token alphabet. The decoded value is still
    compared with the configured bearer secret.
    """
    if not raw or len(raw) % 4 == 1 or _B64URL_UNPADDED.fullmatch(raw) is None:
        return ""
    padded = raw + ("=" * (-len(raw) % 4))
    try:
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
        token = decoded.decode("utf-8")
    except (ValueError, UnicodeError):
        return ""
    # Only the canonical spelling is accepted, so one token has one
    # subprotocol string (unused trailing bits must be zero).
    if base64.urlsafe_b64encode(decoded).rstrip(b"=").decode("ascii") != raw:
        return ""
    return token


# A client that also offers this name gets it back in the 101 response,
# instead of the token-bearing protocol. Older clients that offer only
# ``bearer.<token>`` still get it echoed: a browser that offered protocols
# fails a handshake whose response selects none.
WS_SELECTED_PROTOCOL = "tenir.cockpit.v1"

def _websocket_origin_allowed(ws: WebSocket) -> bool:
    """Refuse a browser handshake that comes from a non-loopback page.

    Non-browser clients send no Origin and are judged on the token alone.
    An opaque ``null`` origin has no host and is refused. Names added with
    ``TENIR_ALLOWED_HOSTS`` do not widen this: the cockpit page itself runs
    only on a loopback name.
    """
    origin = ws.headers.get("origin")
    if origin is None:
        return True
    try:
        host = urlsplit(origin.strip()).hostname
    except ValueError:
        return False
    return host in _LOOPBACK_HOSTS


def _websocket_credentials(ws: WebSocket) -> tuple[str, Optional[str]]:
    """Return the supplied bearer secret and the subprotocol to select, if any."""
    scheme, _, header_token = (ws.headers.get("authorization") or "").partition(" ")
    if scheme.lower() == "bearer" and header_token:
        return header_token, None
    # RFC 6455 11.3.4: the header may repeat; all lines form one list.
    joined = ",".join(ws.headers.getlist("sec-websocket-protocol"))
    offered = [p.strip() for p in joined.split(",") if p.strip()]
    supplied = ""
    selected: Optional[str] = None
    for protocol in offered:
        if protocol.startswith("bearer.b64url."):
            supplied = _decode_b64url_token(protocol[len("bearer.b64url."):])
            selected = protocol
            break
        if protocol.startswith("bearer."):
            supplied = protocol[len("bearer."):]
            selected = protocol
            break
    if selected is not None and WS_SELECTED_PROTOCOL in offered:
        selected = WS_SELECTED_PROTOCOL
    return supplied, selected


# ─── REQUEST / RESPONSE MODELS ────────────────────────────────────────────────

class AdjudicationRequest(BaseModel):
    """
    R5 accepts EITHER:
      - Strict JSON EventSample (legacy V42CIron format)
      - Raw natural language (routed through NSL inference engine)
    """
    raw_input: Optional[str] = Field(None, description="Legacy natural language or JSON; shadow modes only")
    runtime_object: Optional[dict] = Field(None, description="Canonical TENIR 2.0 schema 1.2 object")
    case_id: Optional[str] = Field(None, description="Optional case identifier")
    actor_ref: Optional[str] = Field(None, description="Operator ID or service ref")


class AdjudicationResponse(BaseModel):
    entry_id: Optional[str]
    timestamp: str
    s_score: Optional[float]
    ds_de: Optional[float]
    d2s_de2: Optional[float]
    horizon_events: Optional[int]
    ces_state: str
    membrane_decision: str
    rationale: str
    operating_mode: str
    nsl_backend: Optional[str]  # "llm" | "grammar" | "json" | "schema-1.2"
    nsl_confidence: Optional[float]
    entry_hash: Optional[str]
    merkle_epoch: Optional[int]
    execution_allowed: bool = True
    execution_disposition: str = "allow"
    constraint_geometry: Optional[dict] = None
    schema_version: Optional[str] = None


class TransitionRequest(BaseModel):
    operator_id: str
    target_mode: str = Field(..., pattern="^(SHADOW_OFF|SHADOW_PASSIVE|SHADOW_CRITICAL|ENFORCE)$")
    oath_text: str
    oath_signature: str
    nonce: str
    timestamp: str


class OathSignRequest(BaseModel):
    operator_id: str


class LedgerVerifyResponse(BaseModel):
    valid: bool
    entry_count: int
    broken_links: int
    epoch_count: int
    sealed_epochs: int
    epoch_roots: List[dict]


class EpochValidateRequest(BaseModel):
    """Peer consensus validation endpoint payload."""
    epoch_id: int
    merkle_root: str
    entry_count: int
    broadcaster: str


# ─── ADJUDICATE ───────────────────────────────────────────────────────────────

@app.post("/api/v1/adjudicate", response_model=AdjudicationResponse, dependencies=[Depends(require_api_token)])
async def adjudicate(req: AdjudicationRequest):
    """
    R5 main adjudication endpoint.

    Pipeline:
      1. NSL inference (LLM → JSON → Grammar fallback)
      2. Trajectory kernel computation
      3. CES state evaluation
      4. Distributed ledger append (Merkle + hash chain)
      5. Neo4j graph persist
      6. WebSocket broadcast to all VPS clients
    """
    # Read once: a transition that commits while this request awaits the
    # ledger, Neo4j or the WebSocket broadcast must not change the mode this
    # decision reports.
    mode = app.state.mode
    if mode == "SHADOW_OFF":
        return AdjudicationResponse(
            entry_id=None,
            timestamp=datetime.now(timezone.utc).isoformat(),
            s_score=None,
            ds_de=None,
            d2s_de2=None,
            horizon_events=None,
            ces_state="NOT_EVALUATED",
            membrane_decision=MembraneDecisionNames.NOT_EVALUATED,
            rationale="Governance evaluation is disabled in SHADOW_OFF; no input was parsed or recorded.",
            operating_mode=mode,
            nsl_backend=None,
            nsl_confidence=None,
            entry_hash=None,
            merkle_epoch=None,
            execution_allowed=True,
            execution_disposition="allow_unobserved",
            schema_version=None,
        )

    if (req.runtime_object is None) == (req.raw_input is None):
        raise HTTPException(status_code=422, detail="Provide exactly one of runtime_object or raw_input.")

    geometry_result = None
    if req.runtime_object is not None:
        try:
            runtime_object = validate_runtime_object(req.runtime_object)
            kernel_result = app.state.tenir_kernel.adjudicate_runtime_object(
                runtime_object,
                mode=mode,
            )
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        params = runtime_object["scores"]
        pressure = float(params["pressure"])
        velocity = float(params["velocity"])
        capacity = float(params["capacity"])
        option_space = float(params["option_space"])
        geometry_result = kernel_result["constraint_geometry"]
        record = SimpleNamespace(
            inference_backend="schema-1.2",
            confidence=float(runtime_object["epistemic"]["evidence_quality"]),
            final_ast=runtime_object,
        )
    else:
        if mode == "ENFORCE":
            raise HTTPException(
                status_code=422,
                detail="ENFORCE requires a canonical TENIR 2.0 schema 1.2 runtime_object.",
            )
        record = get_inference_engine().infer(req.raw_input or "")
        if not record.validation_passed or not record.compiled_params:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "NSL_PARSE_FAILURE",
                    "message": record.error or "Could not parse input",
                    "input": (req.raw_input or "")[:200],
                    "backend": record.inference_backend,
                },
            )
        params = record.compiled_params
        pressure = float(params.get("pressure", 0.5))
        velocity = float(params.get("velocity", 0.5))
        capacity = float(params.get("capacity", 0.85))
        option_space = float(params.get("option_space", 0.75))

    ledger = get_ledger()
    hub = get_hub()

    # ── Step 2: Trajectory Kernel ─────────────────────────────────────────────
    trajectory = app.state.kernel.compute(pressure, velocity, capacity)

    # ── Step 3: CES State + Shared Policy Membrane ───────────────────────────
    ces_state = _scalar_to_ces_state(trajectory.s_score, trajectory.ds_de, option_space)
    membrane_decision, policy_rationale, alert, intended_block = app.state.policy.evaluate_membrane(
        s_score=trajectory.s_score,
        ds_de=trajectory.ds_de,
        d2s_de2=trajectory.d2s_de2,
        option_space=option_space,
        projected_events_to_zero=trajectory.horizon_events,
        operating_mode=_policy_mode(mode),
    )
    if geometry_result:
        policy_rationale = (
            f"{policy_rationale} Geometry={geometry_result['geometry_id']}"
            f"/{geometry_result['policy_version']} feasible={geometry_result['feasible']}"
            f" minimum_signed_margin={geometry_result['minimum_signed_margin']}."
        )
        if kernel_result["decision"] == "HARD_VETO":
            intended_block = True
            alert = True
            membrane_decision = (
                MembraneDecisionNames.BLOCK
                if mode == "ENFORCE"
                else MembraneDecisionNames.ALLOW_WITH_INTENDED_BLOCK
            )
            policy_rationale = f"{policy_rationale} TENIR 2.0 runtime gates: {kernel_result['rationale']}"
        elif kernel_result["decision"] == "FLAG" and membrane_decision == MembraneDecisionNames.ALLOW:
            alert = True
            membrane_decision = MembraneDecisionNames.ALLOW_WITH_ALERT
            policy_rationale = f"{policy_rationale} Constraint geometry: {kernel_result['rationale']}"
    rationale = _build_rationale(trajectory, ces_state, membrane_decision, record, policy_rationale)

    # ── Step 4: Distributed Ledger Append ────────────────────────────────────
    nsl_ast_hash = hashlib.sha256(
        json.dumps(record.final_ast or {}, sort_keys=True).encode()
    ).hexdigest() if record.final_ast else "NO_AST"

    ast = record.final_ast or {}
    identity = ast.get("identity", {}) if isinstance(ast, dict) else {}
    workflow_id = req.case_id or ast.get("entity_identifier") or identity.get("unit_name") or "WF-UNKNOWN"

    entry = await ledger.append(
        tenant_id=app.state.tenant_id,
        workflow_id=str(workflow_id),
        membrane_decision=membrane_decision,
        operating_mode=mode,
        s_score=trajectory.s_score,
        ds_de=trajectory.ds_de,
        ces_state=ces_state,
        rationale=rationale,
        nsl_ast_hash=nsl_ast_hash,
        policy_version=app.state.policy.version,
    )

    # Broadcast Merkle root if epoch just sealed
    current_epoch = ledger.current_epoch
    sealed_epoch = None
    for ep in ledger._epochs[:-1]:
        if ep.sealed and ep.epoch_id == current_epoch.epoch_id - 1:
            sealed_epoch = ep
            break
    if sealed_epoch and hasattr(app.state, "consensus"):
        import asyncio
        asyncio.create_task(
            app.state.consensus.broadcast_epoch_root(
                sealed_epoch.epoch_id,
                sealed_epoch.merkle_root,
                len(sealed_epoch.entries),
            )
        )

    # ── Step 5: Neo4j Persist ─────────────────────────────────────────────────
    try:
        db = await get_db()
        await db.append_ledger_entry(
            event_id=str(uuid4()),
            s_score=trajectory.s_score,
            ds_de=trajectory.ds_de,
            d2s_de2=trajectory.d2s_de2,
            horizon_events=trajectory.horizon_events,
            operating_mode=mode,
            membrane_decision=membrane_decision,
            rationale=rationale,
            previous_entry_id=None,
            previous_hash=entry.previous_hash,
            ces_state=ces_state,
        )
    except Exception as e:
        logger.warning(f"[R5] Neo4j persist failed (non-fatal): {e}")

    # ── Step 6: WebSocket Broadcast ───────────────────────────────────────────
    await hub.broadcast_trajectory(
        s_score=trajectory.s_score,
        ds_de=trajectory.ds_de,
        d2s_de2=trajectory.d2s_de2,
        horizon=trajectory.horizon_events,
        ces_state=ces_state,
        operating_mode=mode,
        membrane_decision=membrane_decision,
        workflow_id=str(workflow_id),
    )

    # Also broadcast ledger append
    await hub.broadcast_ledger_append(
        entry_id=entry.entry_id,
        entry_hash=entry.entry_hash,
        previous_hash=entry.previous_hash,
        membrane_decision=membrane_decision,
    )

    return AdjudicationResponse(
        entry_id=entry.entry_id,
        timestamp=entry.timestamp,
        s_score=trajectory.s_score,
        ds_de=trajectory.ds_de,
        d2s_de2=trajectory.d2s_de2,
        horizon_events=trajectory.horizon_events,
        ces_state=ces_state,
        membrane_decision=membrane_decision,
        rationale=rationale,
        operating_mode=mode,
        nsl_backend=record.inference_backend,
        nsl_confidence=record.confidence,
        entry_hash=entry.entry_hash,
        merkle_epoch=entry.epoch,
        execution_allowed=membrane_decision != MembraneDecisionNames.BLOCK,
        execution_disposition=(
            "block" if membrane_decision == MembraneDecisionNames.BLOCK
            else "allow_with_intended_block" if membrane_decision == MembraneDecisionNames.ALLOW_WITH_INTENDED_BLOCK
            else "allow_with_alert" if membrane_decision == MembraneDecisionNames.ALLOW_WITH_ALERT
            else "allow"
        ),
        constraint_geometry=geometry_result,
        schema_version="1.2" if req.runtime_object is not None else None,
    )


# ─── MODE TRANSITION ─────────────────────────────────────────────────────────

@app.post("/api/v1/transition", dependencies=[Depends(require_api_token)])
async def request_transition(req: TransitionRequest):
    """
    R5 sovereign transition endpoint.
    Validates oath signature via KeyCeremony before allowing mode transitions.
    """
    await require_operator(req.operator_id)
    from_mode = app.state.mode
    if req.target_mode == "ENFORCE" and from_mode != "SHADOW_CRITICAL":
        raise HTTPException(
            status_code=409,
            detail="ENFORCE requires a prior transition to SHADOW_CRITICAL.",
        )
    if req.target_mode == from_mode:
        raise HTTPException(status_code=409, detail="The requested mode is already active.")
    ceremony = get_ceremony()
    ledger = get_ledger()
    hub = get_hub()
    current_epoch = ledger.current_epoch.epoch_id

    # Verify oath
    valid = ceremony.verify_oath(
        oath_text=req.oath_text,
        signature=req.oath_signature,
        epoch_id=current_epoch,
        operator_id=req.operator_id,
        nonce=req.nonce,
        timestamp=req.timestamp,
    )

    if not valid:
        raise HTTPException(
            status_code=403,
            detail={
                "error": "OATH_VERIFICATION_FAILED",
                "message": "The oath signature is invalid or expired.",
            }
        )

    transition_id = str(uuid4())

    try:
        transition_entry = ledger.append_control_transition(
            transition=f"{from_mode}_TO_{req.target_mode}",
            from_mode=from_mode,
            to_mode=req.target_mode,
            operator_id=req.operator_id,
            reason="operator-authenticated oath transition",
            policy_version=app.state.policy.version,
            override_signature=req.oath_signature,
            override_operator=req.operator_id,
            override_nonce=req.nonce,
        )
    except Exception as exc:
        logger.error("[R5] Mode transition ledger append failed; active mode unchanged")
        raise HTTPException(status_code=503, detail="Transition could not be recorded; mode unchanged.") from exc

    # The local append-only ledger is authoritative; only advance live mode once
    # it has durably accepted the signed control transition.
    # This flag is the R5 process mode. It does not call DualKernelGovernor,
    # the operation registry, or the 5.7.x SDK, and it grants them no authority.
    app.state.mode = req.target_mode
    logger.info(
        f"[R5] Mode transition: {from_mode} → {req.target_mode} "
        f"by operator={req.operator_id}"
    )

    # Persist transition to Neo4j
    try:
        db = await get_db()
        await db.run(
            """
            CREATE (t:ControlTransition {
              transition_id: $tid, timestamp: $ts,
              from_mode: $fm, to_mode: $tm,
              operator_id: $op, oath_hash: $oh
            })
            """,
            tid=transition_id,
            ts=datetime.now(timezone.utc).isoformat(),
            fm=from_mode, tm=req.target_mode,
            op=req.operator_id,
            oh=hashlib.sha256(req.oath_text.encode()).hexdigest(),
        )
    except Exception as e:
        logger.warning(f"[R5] Neo4j transition persist failed: {e}")

    # Broadcast to VPS
    await hub.broadcast_mode_transition(
        from_mode=from_mode,
        to_mode=req.target_mode,
        operator_id=req.operator_id,
        transition_id=transition_id,
    )

    return {
        "status": "success",
        "transition_id": transition_id,
        "from_mode": from_mode,
        "to_mode": req.target_mode,
        "epoch": current_epoch,
        "ledger_entry_id": transition_entry.get("entry_id"),
        "ledger_entry_hash": transition_entry.get("entry_hash"),
    }


# ─── OATH SIGNING ─────────────────────────────────────────────────────────────

@app.post("/api/v1/oath/sign", dependencies=[Depends(require_api_token)])
async def sign_oath(req: OathSignRequest):
    """Signs an oath for the current epoch. Call before requesting a transition."""
    await require_operator(req.operator_id)
    ceremony = get_ceremony()
    ledger = get_ledger()
    epoch_id = ledger.current_epoch.epoch_id
    signed = ceremony.sign_oath(
        oath_text=KeyCeremony.OATH_TEXT,
        epoch_id=epoch_id,
        operator_id=req.operator_id,
    )
    return {"oath_text": KeyCeremony.OATH_TEXT, **signed}


# ─── LEDGER ENDPOINTS ─────────────────────────────────────────────────────────

@app.get("/api/v1/ledger/verify", response_model=LedgerVerifyResponse, dependencies=[Depends(require_api_token)])
async def verify_ledger():
    ledger = get_ledger()
    return ledger.verify_full_chain()


# n below 1 is refused (422): 0 used to return the whole ledger and a
# negative n all but its first entries. Above the cap, n is clamped to 200.
LEDGER_RECENT_MAX = 200


@app.get("/api/v1/ledger/recent", dependencies=[Depends(require_api_token)])
async def get_recent_entries(n: int = Query(50, ge=1)):
    ledger = get_ledger()
    return ledger.get_recent_entries(min(n, LEDGER_RECENT_MAX))


@app.get("/api/v1/ledger/proof/{entry_id}", dependencies=[Depends(require_api_token)])
async def get_merkle_proof(entry_id: str):
    ledger = get_ledger()
    proof = ledger.get_merkle_proof(entry_id)
    if not proof:
        raise HTTPException(404, "Entry not found in a sealed epoch")
    return proof


@app.post("/api/v1/ledger/validate_epoch", dependencies=[Depends(require_api_token)])
async def validate_epoch(req: EpochValidateRequest):
    """Peer consensus endpoint — validates a claimed Merkle root against local ledger."""
    ledger = get_ledger()
    for epoch in ledger._epochs:
        if epoch.epoch_id == req.epoch_id and epoch.sealed:
            agrees = epoch.merkle_root == req.merkle_root
            return {"agrees": agrees, "local_root": epoch.merkle_root}
    return {"agrees": False, "reason": "Epoch not found or not yet sealed"}


# ─── GRAPH ENDPOINTS ──────────────────────────────────────────────────────────

@app.get("/api/v1/graph/cp_net", dependencies=[Depends(require_api_token)])
async def get_cp_net():
    """Returns the live CP-Net graph for VPS 3D rendering."""
    try:
        db = await get_db()
        return await db.get_cp_net_state()
    except Exception as e:
        return {"edges": [], "conflicts": [], "error": str(e)}


@app.get("/api/v1/graph/fragility", dependencies=[Depends(require_api_token)])
async def get_fragility():
    """Returns structural fragility scores per domain."""
    try:
        db = await get_db()
        return await db.run(
            """
            MATCH (d:Domain)-[:CONTAINS]->(c:CaseObject)
            RETURN d.name AS domain, d.domain_type, count(c) AS case_count
            ORDER BY case_count DESC
            """
        )
    except Exception as e:
        return {"error": str(e)}


# ─── STATE ────────────────────────────────────────────────────────────────────

@app.get("/api/v1/state", dependencies=[Depends(require_api_token)])
async def get_state():
    ledger = get_ledger()
    hub = get_hub()
    recent = ledger.get_recent_entries(1)
    last = recent[0] if recent else {}
    return {
        "mode": app.state.mode,
        "s_score": last.get("s_score", 1.0),
        "ds_de": last.get("ds_de", 0.0),
        "ces_state": last.get("ces_state", "REST"),
        "entry_count": ledger.entry_count,
        "current_epoch": ledger.current_epoch.epoch_id,
        "websocket_clients": hub.connection_count,
        "chain_valid": ledger.verify_full_chain()["valid"],
    }


@app.get("/health")
async def health():
    return {"status": "ok"}


# ─── WEBSOCKET ────────────────────────────────────────────────────────────────

@app.websocket("/ws/vps")
async def vps_websocket(ws: WebSocket):
    """
    Live WebSocket endpoint for the operator cockpit. The 3D VPS page
    (r5_websocket/vps_live/vps_r5_live.html) connects only when it is served
    from a loopback origin and given the token: opened from disk, it sends
    Origin null and the handshake is refused.
    The cockpit authenticates with the ``bearer.b64url.<token>`` subprotocol;
    the VPS page sends a raw ``bearer.<token>``. Browsers cannot set an
    Authorization header on WebSocket.
    """
    if not _websocket_origin_allowed(ws):
        await ws.close(code=1008, reason="Origin not allowed")
        return
    expected = getattr(app.state, "api_token", "") or os.getenv("TENIR_API_TOKEN", "")
    supplied, selected = _websocket_credentials(ws)
    if len(expected) < 32 or not supplied or not _secret_equals(supplied, expected):
        await ws.close(code=1008, reason="Bearer token required")
        return
    hub = get_hub()
    await handle_client(ws, hub, subprotocol=selected)


# ─── HELPERS ──────────────────────────────────────────────────────────────────

def _scalar_to_ces_state(s: float, ds_de: float, option_space: float) -> str:
    if s >= 1.5 and abs(ds_de) < 0.05:
        return "REST"
    if s >= 0.8:
        return "TENSION" if abs(ds_de) > 0.1 else "METABOLIZING"
    if s >= 0.4:
        return "METABOLIZING"
    if option_space < 0.1 and ds_de < -0.2:
        return "COLLAPSE"
    return "SCHIZOPHRENIA" if ds_de > 0.3 and s < 0.6 else "COLLAPSE"


def _policy_mode(mode: str) -> str:
    if mode == "ENFORCE":
        return OperatingModeNames.ENFORCE
    if mode == "SHADOW_CRITICAL":
        return OperatingModeNames.SHADOW_CRITICAL
    if mode == "SHADOW_OFF":
        return OperatingModeNames.SHADOW_OFF
    return OperatingModeNames.SHADOW_PASSIVE



def _build_rationale(trajectory, ces_state: str, decision: str, record, policy_rationale: str) -> str:
    parts = [
        f"S={trajectory.s_score:.3f}",
        f"dS/de={trajectory.ds_de:.3f}",
        f"CES={ces_state}",
        f"Decision={decision}",
        f"Policy={policy_rationale}",
        f"NSL={record.inference_backend}(conf={record.confidence:.2f})",
    ]
    if trajectory.horizon_events:
        parts.append(f"Horizon={trajectory.horizon_events}ev")
    return " | ".join(parts)
