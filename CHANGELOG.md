# Changelog

## [Unreleased] — Hardened R5 server: local operator cockpit

Not a release: no version number, tag or publication. Every change below is in the hardened R5 server (`r5_hardened/IRON_OMEGA_R5`), its page, its tests and its CI job. The `tenir_governance` package, the 5.7.6 kernel and its guarantees are unchanged.

### Scope

- `ENFORCE` on this server is the R5 process flag (`app.state.mode`). Setting it calls neither `DualKernelGovernor`, the operation registry, the 5.7.x SDK nor native dispatch, and grants no admission, dispatch, budget or attestation authority on them.
- The cockpit is a local tool on a loopback name. Its identity is one shared bearer token and one configured operator id, not a personal identity. It is not to be published or exposed to a network.
- Nothing here is a qualification. The reg-conformance harness was not run on this code.

### Behaviour change

- **Policy profile.** `TENIR_POLICY_PROFILE` defaults to `default` and accepts only `default` or `canonical`, both `PolicyEngine.default()`. Any other name refuses to start, including `partner_a`, `partner_b`, `um6p_shadow_v4`, `ocp_sovereign` and `ocp_sovereign_pilot`. Those names used to call `PolicyEngine.um6p_shadow_v4()` or `PolicyEngine.ocp_sovereign_pilot()`, which this package does not define. Docker Compose already set `default`.
- **Oath freshness.** `KeyCeremony.verify_oath` refuses an oath whose timestamp is missing, naive or unparseable, older than `TENIR_OATH_MAX_AGE_SECONDS` (default 300, at most 3600) or further ahead than `TENIR_OATH_FUTURE_SKEW_SECONDS` (default 30, at most 300). Both edges are included. A value out of range refuses to start. The nonce is stored only after the signature and the window both succeed.
- **Host allowlist.** An HTTP request or WebSocket handshake whose `Host` is not `localhost`, `127.0.0.1` or `[::1]` (any port), or a name in `TENIR_ALLOWED_HOSTS`, gets `400 Host not allowed` or a refused handshake before any route, `/health` included. So does a request without exactly one `Host`. A malformed `TENIR_ALLOWED_HOSTS` entry, a wildcard or a port refuses to start.
- **WebSocket `/ws/vps`.** A browser handshake whose `Origin` is not loopback is refused, even with the token. The token is also accepted as the subprotocol `bearer.b64url.<base64url>`. A client that also offers `tenir.cockpit.v1` gets that name back instead of the token-bearing protocol; a client that offers only a `bearer.` protocol still gets it echoed.
- **Non-ASCII credentials.** A non-ASCII bearer token, operator id or oath field is an ordinary mismatch: `401` or `403`, no longer a `500`. So is an oath timestamp outside the datetime range, which is read only after the signature matches.
- **Placeholder secrets.** A `TENIR_API_TOKEN` or `OATH_SECRET` that still holds the `.env.example` placeholder refuses to start.
- **WebSocket token spelling.** Only the canonical base64url spelling of the token is accepted in the subprotocol, and an offer split over several `Sec-WebSocket-Protocol` lines is read as one list. A frame that is binary, not valid JSON, nested too deeply or not a JSON object gets an `ERROR` frame instead of dropping the connection.
- `.env.example` leaves `TENIR_CORS_ORIGINS` empty: the page is same-origin.
- **CORS origins.** `TENIR_CORS_ORIGINS` accepts only loopback origins written as a browser sends `Origin`: `http://` or `https://`, then `localhost`, `127.0.0.1` or `[::1]`, then an optional port that is not the scheme's default, in lower case, with no path and no trailing slash (for example `http://localhost:5173`). A wildcard, another name or another spelling refuses to start; CORSMiddleware compares the text exactly, so another spelling would never have matched. Empty stays the default.
- **Neo4j placeholder.** A `NEO4J_PASSWORD` that still holds the `.env.example` placeholder (in any case) refuses to start. An empty `NEO4J_PASSWORD` still runs the server without the graph when it is started directly; `docker compose` refuses an empty one, even without the graph profile.
- **`GET /api/v1/ledger/recent`.** `n` below 1 gets `422`. `n=0` used to return the whole ledger and a negative `n` all but its first entries. Above 200, `n` is still clamped to 200.
- **Slow WebSocket clients.** A `/ws/vps` client whose socket buffers are full and that has not taken a broadcast frame within 2 seconds (`BROADCAST_SEND_TIMEOUT_SECONDS` in `ws_hub.py`), or whose send fails, is dropped from the hub. The 2 seconds start only once its buffers are full: a client that stops reading is not dropped until the frames it has not read fill them (here about 3,300 notes of 500 characters, about 2 MB, for a raw client with a 2 KB receive buffer; the number depends on the server's TCP send buffer). A dropped client gets no further broadcast, and nothing it sends is handled any more: its `PING` gets no `PONG` and its `OPERATOR_NOTE` reaches no one. The hub closes it with code `1011` in the background and does not give up on that close. On uvicorn 0.55's default WebSocket implementation (websockets-sansio) the close frame waits behind the frames already queued, so a client that reads again gets them and then the close, and uvicorn ends the connection when the client answers or after its own 10-second close timeout. With `--ws websockets` the close frame is queued at once and websockets' own close timeouts end the connection. A client that never reads again is covered under Known limits.
- **Request body limit.** An HTTP request body over 64 KiB (`MAX_REQUEST_BODY_BYTES` in `r5_server.py`) gets `413 Request body too large`, after the `Host` check and before CORS, any route and the bearer check. A declared `Content-Length` over the limit, one that is not a plain number, or one longer than 20 digits (a zero-padded small value included) is refused before the body is read; a body sent without a length is counted as it arrives and refused once it passes 64 KiB. The largest body the cockpit sends, a schema 1.2 runtime object, is under 2 KB.
- **WebSocket client messages.** A `/ws/vps` message over 4,096 characters (or bytes, for a binary frame; `MAX_CLIENT_MESSAGE_SIZE` in `ws_hub.py`) closes the connection with `1009`. Each connection may send 10 messages at once and 2 a second after that (`CLIENT_MESSAGE_BURST`, `CLIENT_MESSAGES_PER_SECOND`); a connection that sends faster is closed with `1008`. A refused client leaves the hub before its close is sent. Because a token holder can open any number of connections, `OPERATOR_NOTE` broadcasts also share one budget for the whole hub, 10 at once and 2 a second after that (`NOTE_BROADCAST_BURST`, `NOTE_BROADCASTS_PER_SECOND`): a note past it is not broadcast, and its sender gets an `ERROR` frame. The cockpit and the VPS page send nothing over the socket. Smaller frames that are binary, not valid JSON, nested too deeply or not an object still get an `ERROR` frame and the socket stays open.
- **One process per ledger.** The server holds an exclusive lock on `<LEDGER_PATH>.lock`, named after the ledger's real path (symlinks resolved), from before it loads the ledger until it stops, and refuses to start when another process holds it: `Another process holds the ledger lock …`. The used oath nonces and the mode live in each process's memory and the ledger file has no other lock, so two processes on one ledger each accepted the same oath once and wrote two hash chains from the same parent. Shown on this branch before the change, with uvicorn 0.56 and `--workers 2`: the same signed `SHADOW_CRITICAL` transition succeeded twice, and the ledger then failed to reload (`Hash chain broken`). After it, with `--workers 2` the second worker refuses to start, and uvicorn 0.56 then stops the whole server, after the first worker has served requests for a few seconds, and exits with code 0; uvicorn versions that restart a worker that failed to start were not run. The lock is `fcntl.flock` on POSIX and `msvcrt.locking` on Windows; the Windows path was not run. A lock error other than contention says `Could not lock the ledger …`.
- **uvicorn command.** `docker-compose.yml` and the `README_R5.md` run commands (single node and multi-node) pass `--no-proxy-headers`, so a local client can no longer set the logged client address or scheme with `X-Forwarded-For` or `X-Forwarded-Proto`. uvicorn 0.55 and 0.54 accept the flag; 0.29, the Docker pin, was not run here.

### Fixed

- **Restart after a signed transition.** Reloading a ledger that holds a signed mode transition failed with `LedgerIntegrityError` (`Tampering detected`), because the reload did not hash the signature and operator fields that the append and `verify_full_chain` hash. The server could not restart after the documented ceremony, so the mode and the used nonces were never recovered from the ledger. The reload now hashes the same fields. This was already the case before this branch.
- **Mode after a restart.** Because the ledger now reloads, a restart resumes the mode recorded by the ledger's last entry: the target of a signed transition (including `SHADOW_OFF` or `ENFORCE`), or the mode the last adjudication was recorded under. `TENIR_MODE` applies only to an empty ledger, and a mismatch is logged.
- **Mode reported by `/api/v1/adjudicate`.** The handler reads the mode once, so a transition that commits while it awaits the ledger, Neo4j or the broadcast no longer changes the mode the response reports.
- **A WebSocket client that stops reading stalled the server.** The hub held its lock while it sent a frame to each client in turn. One `/ws/vps` client with the token that stopped reading blocked every later broadcast: `/api/v1/adjudicate` and `/api/v1/transition` hung (a transition after the mode had already changed), and a new client got no `CONNECTED` frame. The hub now copies its clients under the lock and sends outside it, to all clients at once, with the bounds above. Frame format and sequence numbers are unchanged. On a real uvicorn 0.55 with a client that never reads: before, the next adjudication and a transition were still blocked after 20 s and a second client got no `CONNECTED` within 20 s; after, each request that broadcast while the client was still in the hub waited 2 s for it, counted from that request's own send, and the first of them to give up dropped it. In each run the request that filled the client's buffers did not answer within 1 s (the test client gave up on it), the next one, sent during those 2 s, answered after 2.0 s, whether an adjudication or a transition, the request after that answered in 0.02 to 0.10 s, and the second client got `CONNECTED` at once. This was already the case before this branch.
- **A WebSocket client lost before its `CONNECTED` frame stayed in the hub.** The hub added a client before it sent `CONNECTED`, and the handler's cleanup did not cover that send, so a client that went away during it (or whose handler was cancelled there) stayed in the hub until a later broadcast failed on it. The hub now removes it when that send fails, then raises the error again. This was already the case before this branch.
- **Docs.** `README_R5.md` step 1 published Neo4j on all interfaces with the password `tenir_password`; it now binds `127.0.0.1` and generates the password, which step 3 reuses. Its install step did not install the repository package, which provides `tenir_kernel` and `tenir_governance`, so the server failed to import; it now installs it from the repository root, and the run step says which directory to start from. Its test command named a `tests/` directory that does not hold `test_r5_all.py` and expected 56 tests; it now runs `python -m pytest test_r5_all.py` from `r5_hardened/IRON_OMEGA_R5`, the directory of the run step (55 tests). Its strict-JSON `curl` example was answered with `422`; an example that sends a `runtime_object` replaces it. Its multi-node example started each node with plain HTTP on `0.0.0.0:8000`, which sends the shared token across the network in clear; each node now binds `127.0.0.1:8000` behind the TLS endpoint its peers call (`https://<node>:8443`). The root `README.md` uvicorn command now sets `PYTHONPATH` and passes `--no-proxy-headers`, as `docs/GETTING_STARTED.md` does. The `/ws/vps` docstring now names the operator cockpit as its client and says that the 3D VPS page connects only when it is served from a loopback origin and given the token.
- **Cockpit at phone width.** At 375 px the cockpit header overflowed the page horizontally (by 216 px, 264 px with the stream connected), and the slider grid by 22 px, which put the last tabs and the stream status off screen. Below 721 px the header now has two rows, logo and stream status then the tabs across the full width, and the sliders one column. The layout from 721 px up is unchanged. This was already the case before this branch.
- **VPS live page.** `r5_websocket/vps_live/vps_r5_live.html` built its frame stream with `innerHTML`, so the note or declared author of an `OPERATOR_NOTE`, or the `case_id` of an adjudication, sent by any token holder could run script in that page when it is served from a loopback origin. Frame fields are now written as text. Its token handling is unchanged (see Known limits). This was already the case before this branch.

### Added

- The cockpit page (`interface/TENIR_Interface_2cIronOmega_v1.html`) is served at `/` and `/cockpit` with a per-response nonce CSP (`connect-src 'self'`), `Cache-Control: no-store` and `Referrer-Policy: no-referrer`. It talks only to the origin that served it: the `api` and `ws` URL parameters are ignored and a typed base on another origin is refused. Ledger, WebSocket and error text is written as text, and a value that cannot be converted does not hide the others. The page keeps the token in memory only (unless the browser's password manager is allowed to save it). Only Apply, or Enter in one of the four connection fields, reads the connection fields: one Apply sends one poll and one WebSocket handshake, and an edited field is not sent or used until the next Apply. A held Enter applies once: a repeated keydown, or the one that confirms an IME composition, does not apply again. Emptying the Bearer field does not wait for Apply: the token in use is cleared, the stream is closed, every automatic request stops, and the page says `API token cleared. Paste it and press Apply.`. The token may contain spaces and Latin-1 characters such as `é`; a token with a character above U+00FF, or a control character other than tab, is refused before anything is sent. uvicorn refuses such a control character in a header when it parses HTTP with httptools (`uvicorn[standard]`); h11 accepts most of them, but the page refuses them whatever the server's parser. A reply that arrives after a new Apply, or after the Bearer field is emptied, is not shown; the page says `Reply ignored after the session changed (Apply or a cleared token); the server may have processed the request.`, because neither cancels a request already sent. It polls with the token only while the live stream opened by the last Apply is open, and after a lost connection it stops every automatic request until Apply. When the server drops the page because it fell behind the live stream (close code `1011` with the hub's reason `Client did not keep up`), the page says so and shows the close reason as text; it also stops every automatic request, and Apply reconnects. For any other close of an open stream, uvicorn's own `1011` keepalive timeout included, it shows the code and reason as text and still asks the operator to check that the R5 server is running. The response carries `Cross-Origin-Opener-Policy: same-origin`. A line under the posture bar states the scope above.
- Tests: `tests/test_operator_cockpit_smoke.py`, `tests/test_oath_freshness.py` and `tests/test_ws_hub_backpressure.py`, run by Gate 3, and `tests/test_operator_cockpit_browser.py` and `tests/test_vps_page_frames_stay_text.py`, run by the job `Operator cockpit browser (Playwright + Chromium)` on the exact pull-request head with a read-only token and pinned actions. That job uses the Chromium installed by the pinned Playwright, prints its version even on failure, uploads the JUnit report, and fails if a case is skipped or fewer than nineteen ran.
- Gate 3 (`r5-suite` in `tenir-ci.yml`) runs with a read-only token, `actions/checkout` and `actions/setup-python` pinned to the same commits as the browser job, and no persisted checkout credentials. It sets `TENIR_REQUIRE_R5=1`, so the smoke module imports FastAPI and httpx outright instead of skipping itself, writes a JUnit report, and fails if a case of the smoke, oath or hub module is skipped or if fewer cases ran than the module holds today (147, 34, 16). Its line in the all-clear summary gives the real count: 255 cases in the suite step and 12 in the wired step. Its job name, `Gate 3 — R5 Test Suite`, carries no count, so adding a case does not rename the check. The all-clear summary no longer prints a total: the static figure it printed did not match the cases that run.

### Known limits, not fixed here

- The oath binds the operator id, nonce and signing time, not the target mode: an oath requested for one transition can be spent on any legal transition within its window. It adds no factor beyond the shared token and the configured operator id.
- The nonce is marked used in memory before the ledger append. If the append fails and the server restarts, the same oath is accepted again inside its window.
- A transition entry in the ledger does not store the oath timestamp, so freshness cannot be re-checked from the ledger afterwards.
- Request bodies are still read and parsed before the bearer check, now at most 64 KiB each. Request headers are not bounded by the server: uvicorn parses them before any middleware runs, and its httptools parser, the default with `uvicorn[standard]` (which `.[r5]` and the Docker image install), sets no limit on their size. A client without the token can make one request's headers take as much memory as it sends (with uvicorn 0.56 and httptools 0.9, 100 MB of headers sent as 1 KB lines on one connection took the server's resident memory from 55 MB to 169 MB while the connection was open). With `--http h11`, uvicorn answers `400` once more than 16 KiB of a header block that has not finished arriving is buffered; a larger block that arrives in one read is accepted. This repository's commands keep uvicorn's default parser.
- The server bounds neither the number of concurrent requests nor the number of WebSocket connections a token holder opens. uvicorn's `--limit-concurrency` does not refuse a WebSocket handshake, but it counts open sockets: with it set, a token holder's open sockets make every HTTP request get `503`.
- The `OPERATOR_NOTE` budget of the hub is first come, first served: one token holder that keeps sending notes, each connection within its own budget, can use all of it, and other clients' notes then get `ERROR` and are not broadcast. The frames that `/api/v1/adjudicate` broadcasts are not rate-limited; that route needs the token.
- uvicorn reads a WebSocket message whole before the hub sees it, up to its own `--ws-max-size` (16 MiB by default, not changed here); only then does the hub close a client whose message is over 4,096 characters.
- The ledger append writes and closes the file without `fsync`: an append that returned can still be lost if the machine (not only the process) stops right after it.
- The process lock covers processes that share one file system; it says nothing of two hosts, or of a ledger on a network file system whose `flock` does not reach other hosts. A hard link to the ledger file names another lock.
- `OPERATOR_NOTE` frames carry the operator id the client declares; it is not verified.
- The server binds 127.0.0.1. On a host where `localhost` resolves to `::1`, another local process can listen on `[::1]` with the same port. Open the cockpit at `http://127.0.0.1:<port>/`.
- The page cannot tell the R5 server from another process on the same port; a request already in flight when the server stops can reach that process.
- The VPS live page (`r5_websocket/vps_live/vps_r5_live.html`) is not served by the hardened server and keeps its own token handling: the token is stored in `localStorage` and requested with `prompt()` when none is stored. It is sent as a raw `bearer.<token>` subprotocol to the fixed address `ws://localhost:8000`. Its NSL console also tries `http://localhost:8000` with the token; the browser sends that request only if `TENIR_CORS_ORIGINS` lists the page's origin (by default it refuses the preflight and nothing carrying the token is sent). The page has no CSP. Its mode badge shows `ENFORCE` for every mode other than the literal `SHADOW`, so `SHADOW_PASSIVE` appears as `ENFORCE`.
- The legacy `r5_wired/` server and its own ledger copy are unchanged: no Host check, no WebSocket `Origin` check, no oath window, and the same reload defect. Its copy of the VPS live page still builds the frame stream with `innerHTML`, and its `README_R5.md` still publishes Neo4j on all interfaces with the password `tenir_password`.
- **Absolute-form request target.** With uvicorn's httptools parser (`uvicorn[standard]`, used by the Docker image), `GET http://other.name/ HTTP/1.1` with a loopback `Host` is routed by its path. The ASGI scope is the same as for `GET /` (`path`, `raw_path`, `query_string` and headers), so the Host check cannot see the other name; with h11 the whole target becomes the path and gets `404`. A browser cannot send it with a loopback `Host`, so it gives nothing beyond what a direct loopback client already gets.
- A dropped client that never reads again keeps its connection on uvicorn 0.55's default WebSocket implementation: the hub's close of it waits for its buffers, so that connection, the close and the client's handler last until the client closes its socket or the connection is lost. uvicorn's keepalive cannot end it while the buffers stay full. A server shutdown waits for that connection, as it did before this change (uvicorn's `--timeout-graceful-shutdown` bounds the wait; this repository does not set it); once the client closed its socket, uvicorn exited within about 0.2 s, as before. With `--timeout-graceful-shutdown`, uvicorn cancels that client's handler, which is still waiting for the close, when the timeout passes, and logs the cancellation as an `Exception in ASGI application` traceback. With `--ws websockets`, websockets' close timeouts end such a connection about 30 seconds after the drop, and the shutdown no longer waits for it.
- The hub's slow-client handling (the drop, the `1011` close, the messages it ignores from a dropped client, the shutdown) and the removal of a client whose `CONNECTED` frame cannot be sent are tested in CI with fake sockets only (`tests/test_ws_hub_backpressure.py`). Its other paths also run in CI without fake sockets: through Starlette's TestClient in Gate 3, and against a real uvicorn in the browser job. On a real uvicorn, the slow-client handling (the `1011` close once the client reads again, a dropped client's notes that reach no one, the shutdown) was shown with manual scripts that drive a raw client, not in CI.
- The Docker image pins FastAPI 0.111 and uvicorn 0.29, and through FastAPI Starlette 0.37. The server and the new suites were not run on those versions; they were run with FastAPI 0.165, Starlette 1.10 and uvicorn 0.55: the Gate 3 suites and the wired suite on Python 3.11 and 3.13, the browser suites on Python 3.13 with Chromium 158.
- In `tenir-ci.yml`, Gates 0, 1, 2, 4, 5 and EP-01 keep tag-pinned actions and the repository's default token permissions (the all-clear job uses no action); only Gate 3 there is pinned by commit and read-only. In the other workflows, the browser job, the `build` job of `release.yml` and the `packaging-preflight` job of `raft-backend-tests.yml` are pinned by commit and read-only, and the `publish` job of `release.yml` is pinned by commit with only `id-token: write`; `raft-regressions` in `raft-backend-tests.yml` and `deploy-pitch-deck.yml` keep tag-pinned actions.
- The browser job is a separate workflow (`operator-cockpit-browser.yml`) and is not in the all-clear job's `needs`. It blocks a merge only if branch protection requires it.
- `docker compose --profile graph up` starts the `neo4j` service with any `NEO4J_PASSWORD` that Neo4j accepts (8 characters or more, according to the Neo4j image documentation; not run here), the `.env.example` placeholder included, published on `127.0.0.1`. Only the R5 server refuses the placeholder.

### Upgrading

- Unset `TENIR_POLICY_PROFILE` or set it to `default`.
- A non-browser client that calls the API by a name other than loopback needs that name in `TENIR_ALLOWED_HOSTS`.
- A client that submits oaths must submit them within the window after the server signed them.
- On a multi-node setup, each node must list the names its peers use to call it in `TENIR_ALLOWED_HOSTS`; otherwise the epoch check is refused with `400` and logged as an error.
- Replace the `.env.example` secrets before the first start, `NEO4J_PASSWORD` included: generate one. An empty `NEO4J_PASSWORD` runs the R5 server without the graph when it is started directly, but `docker compose` refuses to load `docker-compose.yml` with it, even without the graph profile.
- A `TENIR_CORS_ORIGINS` entry that is not a loopback origin written as a browser sends it now refuses to start. Remove it, or write it as `http://localhost:<port>`.
- A client that asked `/api/v1/ledger/recent` for `n=0` or a negative `n` gets `422`; ask for 1 to 200 entries.
- A WebSocket client must keep reading. One that falls behind until its socket buffers are full, and then does not take a frame within 2 seconds, is dropped: it gets no further frame, what it sends is ignored, and it is sent close `1011`, which it receives once it reads again. It has to reconnect.
- A deployment that puts a proxy in front of uvicorn and wants the forwarded client address in the log replaces `--no-proxy-headers` with `--forwarded-allow-ips=<proxy address>`.

## [5.7.6] — 2026-11-20 — Single-host pilot line: the three 5.7.5 trust boundaries closed, #141 fixed

Second release of the 5.7.5 single-host pilot line. 5.7.5 was merged on `main` (`42513bf`) and held there by its release decision: three of the limits its own "Scope, known limits and trust boundaries" states were judged blocking for a pilot (a proof of non-execution asserted by its caller, FLAG conditions declared but not enforced, no re-validation of the mandate before dispatch), and #141 held its qualification. No v5.7.5 tag and no PyPI publication were made; its entry below stays as the record of that unpublished candidate. 5.7.6 closes those four points on the same code line, with no other change of scope. FM-20 stays Open and multi-host stays disabled; remediation target 5.8.0, as announced in 5.7.0.

**What this release is.** A technical release of the single-host line, with bounded guarantees, for a controlled pilot on one host. It is not a REG certification (the reg-conformance harness has not been re-run on this code; see "Scope, known limits and trust boundaries"), not a general production qualification, and not the completion of the "Auditable Evidence & Pilot Readiness" milestone.

**Not a strict-semver patch.** This release adds public API on top of 5.7.5 (`tenir_governance.operations.attestation`, an `attestation_verifier` on the governor and the client, `CompositionPolicy.revalidate_mandate_at_dispatch`, a `flag_conditions_met` keyword on `dispatch` and `dispatch_and_execute`, new `OperationRecord` and `NonExecutionAttestation` fields) and changes documented behaviour; each change is listed under "Behaviour change" below. A 5.7.5 caller does not run unchanged on 5.7.6: with the default policy every FLAG is now held, a dispatch needs the acknowledgement of the declared FLAG conditions, an unsigned attestation is no longer proof, and a call without `option_space` is held. Read "Upgrading from 5.7.5".

### Upgrading from 5.7.5 (and from 5.7.0)

- **Declare the conditions under which a FLAG authorizes**: `CompositionPolicy(flag_conditions=("...",))`. With the default policy (no condition) a FLAG now composes to `HOLD`. Because four axes are never measured, the scoring kernel gives `FLAG` at best on the default path, so a deployment that declares no condition admits nothing: this is RFC-0 §4 applied, not a defect.
- **Acknowledge them at dispatch**: `dispatch(key, ..., flag_conditions_met={"<condition>": "<how it was met>"})` (same keyword on `dispatch_and_execute` and on `DualKernelCompositionClient.dispatch`). The mapping must name exactly the declared conditions, each with a non-empty string; otherwise the dispatch is refused and the operation stays `RESERVED`. A `PASS` admission needs no acknowledgement. `resume_existing` returns `action = "acknowledge_flag_conditions"` for a FLAG-admitted operation not yet acknowledged.
- **Pass `option_space`**: a call without it is now held (`HOLD`, `INSUFFICIENT_EVIDENCE`), not admitted on the neutral `0.5`.
- **Configure a verifier and sign the attestations**: `DualKernelGovernor(..., attestation_verifier=HmacAttestationVerifier({"<key_id>": <secret>}))` (or `Ed25519AttestationVerifier`), and build the proof with `sign_non_execution_attestation(attestation, "<key_id>", <secret>)`. An attestation that does not authenticate is refused: `fail()` returns `False` and a `DISPATCHING` operation moves to `UNKNOWN`, budget kept. Without a configured verifier, no caller-supplied attestation is accepted after dispatch; the runtime's own paths (`dispatch_and_execute`, `reconcile_unknown`) are unaffected.
- **Mandate re-validation is on by default** (`CompositionPolicy.revalidate_mandate_at_dispatch = True`). A dispatch whose mandate changed since admission is refused fail-closed (reservation released, `FAILED`). Setting it to `False` restores the 5.7.5 behaviour and is a documented weakening.

### Scope, known limits and trust boundaries

Read before deploying. Each limit below was observed on this code by a script or a test; none is inferred.

- **Deployment scope.** Unchanged from 5.7.5: one controlled host and one governor process, with the in-memory, JSON-file or SQLite WAL registry on that host (Profile S). Raft stays restricted to development/test loopback nodes while FM-20 is Open. Not exercised: the SQLite WAL backend under concurrent processes, and clock skew between processes.
- **The proof of non-execution is authenticated under a key the deployment declares; the runtime still does not observe the provider.** A caller attestation is proof once its signature verifies under the `key_id` it names, among the keys given to `attestation_verifier`. The trust boundary moves from "whoever can call `fail()`" to "whoever holds a declared key": the deployment declares which reconciling components may attest, and keeps their keys. A valid signature says that a key holder attested; it does not say that the key holder observed the provider.
- **A FLAG's conditions are enforced as an acknowledgement, not verified.** The runtime refuses a dispatch until the caller acknowledges every declared condition with a non-empty statement, persists and ledgers the acknowledgement, and refuses a FLAG that states no condition. It does not check that the acknowledged condition was actually met: that remains the deployment's supervision.
- **`option_space` missing gives `HOLD`, not `HARD_VETO`.** The HOLD is resolvable by re-adjudication with the measure (`resolve_hold`); a conclusive veto on the other inputs still governs. The REG harness vector PX-REG-STATE-010, which failed on 5.7.5 for this axis, has not been re-run on this code.
- **The mandate re-validated before dispatch is the governor's own state.** Checked: the acting agent is still registered (when it was at admission), the delegation in scope is still trusted, the in-memory budget limit still covers the amount (only when no consensus backend is configured: with a backend the limit lives in the backend, which refuses a re-registration with another capacity and enforces I8 on every reserve), and the composition policy version is unchanged. Not checked: anything outside the governor (an external authorization system, a provider-side limit). A `RESERVED` record written before 5.7.6, or through direct registry access, carries no admission terms: it dispatches as a `PASS` admission, with no FLAG acknowledgement to check. The re-check under the dispatch gate performs no I/O and refuses without a claim; the fail-closed settlement happens on the next `dispatch()` call.
- **A budget HOLD now resolves whatever its share of the remaining capacity (#141, fixed).** A HOLD at or above `budget_escalation_threshold` (85 % of the capacity by default) still composes to `HOLD` on re-adjudication: that is the escalation rule of the policy, not the #141 defect, and a deployment lifts it by declaring a higher threshold.
- **REG conformance is not demonstrated.** The reg-conformance harness has not been re-run on 5.7.6. Its last result on this line is the one stated in the 5.7.5 entry (`NOT_CERTIFIABLE`, from the unmerged draft skiredj-prog/reg-conformance#81; REG v0.7.0 is the normative reference). To exercise this code, that port must declare `flag_conditions`, pass `option_space`, acknowledge the conditions at dispatch and sign its attestations.

### Proof of non-execution is authenticated (first 5.7.5 boundary)

#### Added
- `tenir_governance.operations.attestation`: the `AttestationVerifier` protocol (`verify(attestation) -> str | None`, never raises), `HmacAttestationVerifier(keys)` (HMAC-SHA256 with the standard library; a verified attestation is recorded with `verification = "hmac-sha256:<key_id>"`), `Ed25519AttestationVerifier(public_keys)` (needs the optional `cryptography` package; `"ed25519:<key_id>"`), `sign_non_execution_attestation(attestation, key_id, secret)`, `sign_non_execution_attestation_ed25519` and `hmac_signature`. Keys shorter than 16 bytes are refused. Exported from `tenir_governance.operations` and `tenir_governance`.
- `NonExecutionAttestation.key_id`, `.signature` and `.verification`; `signing_payload()` (the canonical bytes a signature covers: the four facts and `observed_effect_count`, never the signature or the runtime fields); `verified(method)` (the runtime's copy, `verified_by_runtime = True` with the method named).
- `DualKernelGovernor(attestation_verifier=...)` and `DualKernelCompositionClient(attestation_verifier=...)`.

#### Changed
- `DurableOperationRegistry.record_non_execution_attested` persists only a verified attestation (`verified_by_runtime = True` with a named `verification`) and raises `ValueError` otherwise. The runtime's own channels record `verification = "provider-channel"` (`dispatch_and_execute`) and `"provider-reconciliation-channel"` (`reconcile_unknown`).
- `governor.fail(..., non_execution_attested=...)` authenticates a caller attestation under `attestation_verifier` before recording it, and records the verified copy (same facts, method named), not the caller's object.

#### Behaviour change (5.7.6)
- **An attestation that does not authenticate is not proof.** Unsigned, signed under an undeclared `key_id`, with a signature that does not verify, or carrying a caller-set `verified_by_runtime` or `verification`: `fail()` returns `False`, a `DISPATCHING` operation moves to `UNKNOWN` with its budget kept, an `UNKNOWN` one is unchanged, and the ledger records a `HOLD` entry `NON_EXECUTION_ATTESTATION_REFUSED (<why>)`. With no verifier configured, every caller attestation after dispatch is refused this way. On 5.7.5 the same well-formed attestation was accepted from any caller.
- The restart test (`tests/test_fail_after_dispatch_needs_proof.py`) now compares the persisted record with the verified copy.

### A FLAG admits only under declared conditions, acknowledged at dispatch (RFC-0 §4, decision 3; second 5.7.5 boundary)

#### Changed
- Composition (`adjudicate` and `resolve_hold`): a composed `FLAG` under a policy that declares no `flag_conditions` becomes `HOLD`, with the rationale `FLAG states no condition: the policy declares no flag_conditions, so the conditional authorization cannot be stated (RFC-0 §4, decision 3); held, not admitted. Declare CompositionPolicy.flag_conditions or re-adjudicate.` With conditions declared, the FLAG stands and names them, as in 5.7.5.
- A FLAG admission persists its terms on the operation: `OperationRecord.composed_decision` and `OperationRecord.flag_conditions` are written in the same persist as the `RESERVED` transition (`DurableOperationRegistry.transition_to(..., admission_terms=...)`; a `PASS` admission records an empty list). `OperationRecord.flag_conditions_met` holds the acknowledgement once given.
- `dispatch(..., flag_conditions_met=None)` and `dispatch_and_execute(..., flag_conditions_met=None)` (and `DualKernelCompositionClient.dispatch`): a FLAG-admitted operation dispatches only when the mapping names exactly the declared conditions, each with a non-empty string. The acknowledgement is persisted (`DurableOperationRegistry.record_flag_conditions_met`) and ledgered once (`FLAG conditions acknowledged at dispatch: ...`); a replay with the same acknowledgement is accepted, a different one is refused. The check runs again under the dispatch gate, before any claim.
- `resume_existing` returns `action = "acknowledge_flag_conditions"`, with the conditions, for a FLAG-admitted `RESERVED` operation without acknowledgement.

#### Behaviour change (5.7.6)
- **With the default `CompositionPolicy`, a FLAG is held, not admitted.** On 5.7.5 (and 5.7.0) it was admitted with no condition stated. Every deployment, test and example now declares its conditions: `demo.py`, `tenir_governance/quickstart.py`, the guide and the test suite (`flag_conditions=("test supervision",)`, acknowledged at dispatch).
- **A FLAG-admitted operation is not dispatched without the acknowledgement**, whatever the caller; the refusal names the missing conditions and the operation stays `RESERVED`.

### `option_space` is required for admission (decision 2 applied to the seventh axis)

#### Changed
- The scoring adapter holds a call whose `option_space` is `None` when the result would otherwise be `PASS` or `FLAG`: `HOLD`, rationale `INSUFFICIENT_EVIDENCE: option_space unmeasured; held, not admitted (re-adjudicate with the option-space measure).` A conclusive veto on the other inputs still governs, and `declared_unmeasured` still lists the axis. On 5.7.5 the neutral `0.5` let the call reach `PASS` or `FLAG` (the last favourable default of the seven axes).

#### Behaviour change (5.7.6)
- A caller that omitted `option_space` now gets `HOLD` and a `HOLD` operation (budget reserved), resolvable with `resolve_hold(..., option_space=...)`. The guide shows the held call and its resolution.

### The mandate is re-validated before dispatch (third 5.7.5 boundary)

#### Added
- `CompositionPolicy.revalidate_mandate_at_dispatch` (bool, default `True`).
- `OperationRecord.delegating_agent_id`, `.delegatee_agent_id`, `.agent_registered_at_admission` and `.policy_version`, written at admission and persisted: the mandate the dispatch re-validates against.
- Dispatch results carry `mandate_revalidation_failed`, `mandate_changes` (one sentence per change, e.g. `acting agent 'alice' is no longer registered`, `budget limit of 'budget' no longer covers the amount (...)`, `composition policy version changed from 'composition-v1.0.0' to 'composition-v1.0.1' since admission`) and, on the fail-closed path, `execution_record = "CONFIRMED_NONEXECUTION"`.

#### Changed
- `dispatch` and `dispatch_and_execute` on a `RESERVED` operation re-check the mandate under the settlement lock, before any dispatch claim: acting agent, delegation, in-memory budget limit (when no consensus backend is configured) and policy version, as listed under "Scope". On a change the reservation is released first, the operation reaches `FAILED` with no effect, and the ledger records a `HARD_VETO` entry `MANDATE_REVALIDATION_FAILED at dispatch (<changes>)`. If the release cannot be proven, the operation is left as it is with `budget_reconciliation_required = True`.
- Under the quarantine gate the mandate is re-checked once more without I/O; a change refuses without a claim (`MANDATE_REVALIDATION_FAILED under the dispatch gate (...)`), and the next `dispatch()` call settles fail-closed.

#### Behaviour change (5.7.6)
- **A dispatch whose mandate changed since admission is refused.** On 5.7.5 it dispatched (documented there as a limit). The guide shows a budget limit lowered under the reservation and a removed acting agent, both refused with the change named.

### Fixed
- **#141: a budget HOLD above half the remaining capacity could not be resolved.** `resolve_hold` let I8 count the operation's own reservation a second time; it now declares that reservation to the membrane (`existing_reservation_amount`), as `adjudicate` already did. With capacity 100, held amounts 50.5, 60 and 84 now resolve and dispatch (10 and 50 as before); another operation's reservation still bounds the budget. `tests/test_issue141_hold_budget_resolution.py` fails on the previous code.

### Guide, demo and quickstart
- `docs/agentic-governance-guide.md` (v5.7.6): the client of §2 declares its FLAG condition and its attestation verifier; `option_space` is passed everywhere, with a held call without it; §4 shows a dispatch refused without the acknowledgement, then accepted, and an unsigned attestation refused (`UNKNOWN`, budget kept), then a signed one accepted on the same operation; a new subsection shows the mandate re-validation; §6 shows the `acknowledge_flag_conditions` resumption; §11 lists the new keywords. `tests/test_guide_examples.py` runs every block.
- `demo.py` and `tenir_governance/quickstart.py` declare a FLAG condition, acknowledge it at dispatch and pass `option_space`; the quickstart's evidence file records `flag_conditions` and `flag_conditions_met`, and `verify_demo` checks them.

### Verification scope
- 73 new tests in four files: `tests/test_attestation_verification.py` (32), `tests/test_flag_conditions_enforced.py` (18), `tests/test_mandate_revalidation_at_dispatch.py` (15), `tests/test_issue141_hold_budget_resolution.py` (8). Run against the 5.7.5 code (`42513bf`): the attestation file does not import (the module does not exist there) and 40 of the 41 tests of the three other files fail; the one that passes checks that an unmeasured `option_space` masks no conclusive veto, which 5.7.5 already guaranteed.
- Full suite: 1457 passed (1384 existing tests adapted or unchanged, 73 new) on Python 3.12, single process; in-memory, JSON-file and SQLite registries; `SingleHostLockBackend` for the backend release path of the mandate re-validation. Not exercised: the SQLite WAL backend under concurrent processes, Raft, clock skew between processes.
- The Ed25519 tests run with the `cryptography` package of the `raft` extra (the release workflow installs it) and are skipped without it.
- The reg-conformance harness has not been re-run on this code.

---

## [5.7.5] — 2026-11-20 — Single-host pilot line: fail-closed hardening of 5.7.0 (merged on `main`, unpublished)

**Status.** Merged on `main` on 2026-11-20 (`42513bf`, PR #142) and held there by the release decision of the same day: no v5.7.5 tag, no PyPI publication. Three of the limits listed under "Scope, known limits and trust boundaries" were judged blocking for a pilot (the caller-asserted attestation, the unenforced FLAG conditions, the missing re-validation of the mandate before dispatch) and #141 held the qualification. 5.7.6, above, closes them on the same code line; this entry is kept unchanged as the record of that candidate, except for the two wording corrections noted in place.

First release of the 5.7.5 single-host pilot line (ROADMAP_90_DAYS, "5.7.5 — Auditable Evidence & Pilot Readiness"). It hardens 5.7.0: no favorable default for an unmeasured axis, no conclusive veto masked by an invalid measure, no `fail()` after dispatch without a persisted proof of non-execution, and a HOLD bound (τ_K) that a deployment can declare and that refuses alone. FM-20 stays Open and multi-host stays disabled; remediation target 5.8.0, as announced in 5.7.0.

**What this release is.** A technical release of the single-host line, with bounded guarantees, for a controlled pilot on one host. It is not a REG certification (the REG harness result on this code is `NOT_CERTIFIABLE`, see "Scope, known limits and trust boundaries"), not a general production qualification, and not the completion of the "Auditable Evidence & Pilot Readiness" milestone: the evidence package, the report exports, the rehearsals and the pilot acceptance that ROADMAP_90_DAYS lists for 5.7.5 are not in it.

**Not a strict-semver patch.** This release adds public API on top of 5.7.0: the policy fields and HoldRecord fields below, `NonExecutionAttestation`, `cancel_escalation`, `DualKernelCompositionClient.mark_unknown`, and `tenir_governance/quickstart.py` (with `tests/test_quickstart.py`), merged on `main` after the v5.7.0 tag. It also changes documented behaviour; each change is listed under "Behaviour change" below. A 5.7.0 caller that relied on the axis defaults, on `fail()` after dispatch without proof, or on an early `expire_escalated` does not run unchanged on 5.7.5: read "Upgrading from 5.7.0".

### Upgrading from 5.7.0

- Pass measured `authority`, `context_fit` and `evidence_quality`, and `pressure`, `velocity` and `capacity`: a call without them is now refused with `HARD_VETO`.
- After dispatch, `fail()` needs a `NonExecutionAttestation` (`non_execution_attested=`). Without it, `fail()` returns `False` and a `DISPATCHING` operation moves to `UNKNOWN` with its budget kept. `authoritative_non_execution=True` alone is deprecated and is no longer proof.
- `expire_escalated` now refuses before τ_K is exhausted, and when no τ_K is set. An authority ends an escalation early with `cancel_escalation`.
- Inputs that produced a fail-closed `HOLD` with `scoring_decision = None` (a non-finite or out-of-range measure) now give `scoring_decision = HOLD`, or `HARD_VETO` when a conclusive veto applies.

### Scope, known limits and trust boundaries

Read before deploying. Each limit below was observed on this code by a script; the lowered budget limit and the removed acting agent were set through internal access, because no API allows them. (Wording corrected in 5.7.6: the entry first said "by a script driving the public API".)

- **Deployment scope.** One controlled host and one governor process, with the in-memory, JSON-file or SQLite WAL registry on that host (Profile S). Raft stays restricted to development/test loopback nodes while FM-20 is Open. Not exercised: the SQLite WAL backend under concurrent processes, and clock skew between processes.
- **The proof of non-execution is asserted by its caller; the runtime does not authenticate it.** `NonExecutionAttestation` is checked for form (the four fields, an ISO 8601 time, `observed_effect_count = 0`) and for the attempt it names; `verified_by_runtime` is always `False`. Any caller that can call `fail()` releases the budget of a dispatched operation with a well-formed attestation, whatever its `source` says: the runtime does not check that the source observed the provider. The trust boundary is the deployment's: restrict `fail(..., non_execution_attested=...)` to the component that reconciles against the provider, and prefer the runtime's own paths (`dispatch_and_execute` and `reconcile_unknown` record their attestation from the provider's answer). Against 5.7.0, which released the budget after dispatch with no proof at all, this is a stronger gate, not an end-to-end guarantee.
- **A FLAG's conditions are declared, not enforced.** `CompositionPolicy.flag_conditions` is carried on every FLAG result and named in the ledger; the runtime does not check that they are met before dispatch, and the default policy declares none. Under RFC-0 §4 a FLAG that states no condition is an implementation gap, which the deployment's policy has to fill.
- **`option_space` is not a hard gate.** When absent it is replaced by a neutral `0.5`, listed in `declared_unmeasured` with a soft gate reason, and the call can still reach `PASS` or `FLAG`; the six axes under "Upgrading from 5.7.0" are hard gates. The REG harness vector PX-REG-STATE-010 fails for this reason (on 5.7.0 it failed for four axes).
- **No re-validation of the mandate between admission and dispatch on the default path.** `dispatch` and `dispatch_and_execute` re-check the payload digest, the quarantine lock and the presence of the budget reservation. They do not re-check a budget limit lowered below the amount, the removal of the acting agent, a withdrawn delegation, or a change of the governor's `CompositionPolicy` version after admission: the operation dispatches. 5.7.5 does not guarantee the dynamic revocation of a mandate up to dispatch. The experimental Profile S commit gate (`require_commit_authorization=True`, off by default) refuses on any change of the signed trust state, but not on the governor's own policy version.
- **A budget HOLD above half the remaining capacity cannot be resolved (#141, open, unchanged from 5.7.0).** On re-adjudication, I8 counts the operation's own reservation: with capacity 100, held amounts 50.5, 60 and 90 are refused with `HARD_VETO` ("Aggregate budget violation"), the reservation is released and the operation reaches `FAILED`, whatever the new evidence; 10 and 50 resolve and dispatch. The failure is closed (no effect), and `resolve_hold` still returns `hold_resolved = True` on that path.
- **REG conformance is not demonstrated.** The reg-conformance harness, run from skiredj-prog/reg-conformance#81 (`7ee03ab`, level 2; an unmerged draft extension of the harness, not the released REG v0.7.0, which is the normative reference), gives `NOT_CERTIFIABLE` on this code. (Wording corrected in 5.7.6: the entry first cited #81 as if it were the released harness.) With the default port, its 61 vectors, 4 effect probes and 17 property checks give the same results as on 5.7.0 (10 PASS and 50 ADAPTER_REQUIRED among the vectors; one FAIL among the property checks, PX-REG-STATE-010, above). With the τ_K port (τ_K = 1 s), CT-R4-004b passes with the reserve that its FLAG states no condition, and CT-R4-005 is INCONCLUSIVE: a refusal under quarantine lock states neither a terminal disposition nor a resumption condition, and the adapter contract has no field for one.

### No favorable default for an unmeasured axis; a FLAG states its declared conditions (decisions 2 and 3, 19 Nov)

#### Behaviour change (5.7.5)
- **A call that does not supply `authority`, `context_fit` and `evidence_quality` (or `pressure`, `velocity`, `capacity`) is now refused with `HARD_VETO`**, and the operation reaches `FAILED`. On 5.7.0 the same call was admitted on the `1.0` / `0.5` defaults. The scoring rationale names each missing axis (`"authority missing: cannot adjudicate without authority assessment"`, ...), and `declared_unmeasured` lists them.
- `docs/agentic-governance-guide.md` and `demo.py` now pass these axes explicitly. The guide shows a call without them (`HARD_VETO`, with its reason) and states the observed decision: `FLAG`, not `PASS` (§2, §4, §9, §10). Its "PASS" was already wrong on 5.7.0, which returned `FLAG` because four axes are never measured.

#### Changed
- `DualKernelCompositionClient.adjudicate`: `authority`, `context_fit` and `evidence_quality` default to `None` (were `1.0`). An axis that is not supplied now reaches the scoring adapter as missing, which is a hard gate there: the request is not admitted. Callers that relied on the `1.0` defaults must now pass measured values.
- `Agent.authority_score` defaults to `None` (was `1.0`). No kernel reads it.
- Same rule applied to S: `pressure`, `velocity` and `capacity` of `DualKernelGovernor.adjudicate`, `resolve_hold` and `DualKernelCompositionClient.adjudicate` default to `None` (were `0.5`, `0.5`, `1.0`, which give S ≈ 4, far above τ). A missing one is a hard gate and is listed in `declared_unmeasured`.
- `Relationship.trust_score` defaults to `None` (was `1.0`). No kernel reads it.

#### Added
- Scoring and composed results carry `declared_unmeasured`: the axes the score did not measure (`option_space` when absent, the four axes with no measurement input, and any missing mandatory axis). Their neutral placeholders keep the geometry complete; they are declared, not measured.
- `CompositionPolicy.flag_conditions` (tuple of non-empty strings, default empty): the conditions under which a FLAG authorizes (RFC-0 §4), declared by the deployment. Every FLAG result carries them in `flag_conditions`, and the composed ledger rationale names them. With the default policy a FLAG states no condition, as in 5.7.0; the runtime invents none and does not enforce them.

#### Not changed
- `confidence = 1.0` in the post-execution value assessment (`assessment/evp.py`, `assessor.py`, `assess_post_execution`) is unchanged: it weighs the expected value of an operation already terminal, not its admission.

### A non-finite measure is insufficient evidence and masks no veto (decision 5)

#### Fixed
- A non-finite measure (NaN, ±inf, or a non-number) made the scoring kernel raise; the governor then composed a fail-closed `HOLD`, which masked a conclusive `HARD_VETO` the other inputs supported (e.g. TAU breach with unknown evidence quality). The scoring adapter now checks finiteness at entry: the measure is reported as `null`, listed in `unmeasured_axes` and `declared_unmeasured`, and replaced by a neutral placeholder; every conclusive veto is still evaluated and governs (RFC-0 §4). Without a veto the result is `HOLD` with `INSUFFICIENT_EVIDENCE`, never `PASS` or `FLAG`. A non-finite pressure, velocity or capacity leaves S uncomputed: `HOLD`, except a veto that holds without S (missing mandatory measure, option space at its block floor, capacity 0).
- Composition dropped a scoring `HOLD` when the membrane passed (`compose("HOLD", "PASS")` gave `PASS`). The adapter never produced a scoring `HOLD` before, so this was latent; it would have admitted on non-finite evidence with the guard above. New lattice rule: a scoring `HOLD` composes to `HOLD`.
- `tests/test_non_finite_measure_guard.py` fails on the previous code.
- Two cases were still masked after the guard (reproduced by a 63-row veto-masking script on this branch): (a) a finite value outside [0, 1] (1.5, -0.1) passed the guard, then made the kernel raise, so the fail-closed `HOLD` masked a TAU breach; it is now invalid like a non-finite value (`null`, `unmeasured_axes`, `HOLD` unless a veto governs). (b) With P, V or C invalid, authority 0 or context_fit 0 was not evaluated, so the result was `HOLD` and a later favourable `resolve_hold` could admit; every hard geometry facet whose axes are all validly measured is now evaluated on that path. A facet that reads an invalid axis is not used. New tests in the same file.

#### Behaviour change
- Inputs that used to produce a fail-closed `HOLD` with `scoring_decision = None` now produce `scoring_decision = HOLD` (or `HARD_VETO` when a conclusive veto applies) with the reason. Not documented in the guide before; no example changes.

### Proof of non-execution is a persisted attestation, not a boolean (RFC-4 v0.3 §2.3, T7)

#### Changed
- Proof that a dispatched effect did not occur is now a `NonExecutionAttestation` (`tenir_governance.operations`): `idempotency_key`, `source`, `attestation`, `attested_at` (ISO 8601), `observed_effect_count = 0`, `verified_by_runtime = False`. It is validated, then persisted on the operation record as `OperationRecord.non_execution_attested` before the record leaves `DISPATCHING` or `UNKNOWN`. It survives a restart with `store_path`. A recorded attestation is never replaced; a replay for the same attempt keeps the first one.
- `governor.fail(..., non_execution_attested=...)` takes the attestation (object or dict). It is refused when malformed, when it names another attempt, or when the record is not `DISPATCHING` / `UNKNOWN`.
- The provider path (`dispatch_and_execute`, provider outcome `FAILED`) records an attestation with source `provider`; `reconcile_unknown` records one with source `provider-reconciliation` before `FAILED`, and leaves the operation and budget unchanged if it cannot be persisted.

#### Behaviour change (5.7.5)
- **`authoritative_non_execution=True` is no longer proof.** Passed alone to `governor.fail`, it emits a `DeprecationWarning`; after dispatch the call returns `False` and a `DISPATCHING` operation moves to `UNKNOWN`, budget kept (the B3 rule below, with the attestation as the only proof).
- `DualKernelCompositionClient.fail(..., non_execution_attested=None)` replaces the `authoritative_non_execution` keyword added earlier on this branch (never released).
- Guide §4 (step 3b) and the API table show the attestation.

### A failure after dispatch needs proof of non-execution (decision B3)

#### Fixed
- Without a consensus backend, `fail()` on a dispatched operation (`DISPATCHING`) moved it to `FAILED` and gave its budget back with no proof that the effect did not occur (fail-open). It now requires proof of non-execution (since the section above, a persisted attestation) once the operation is `DISPATCHING` or `UNKNOWN`. Without it, a `DISPATCHING` operation moves to `UNKNOWN` (reconciliation), keeps its budget, and `fail()` returns `False`; an `UNKNOWN` one is left unchanged. The backend path already refused. `tests/test_fail_after_dispatch_needs_proof.py` fails on the previous code.
- **Behaviour change**: a caller that called `fail()` after dispatch, without proof, now gets `False` and an `UNKNOWN` operation. Documented in the guide (§4, API table) before this release as "→ FAILED + libère le budget"; both are updated. `tests/test_fault_injection.py::test_reconciliation_finds_no_effect` now passes the proof its reconciliation established.

#### Added
- `DualKernelCompositionClient.fail` passes the proof through (now `non_execution_attested`), and `DualKernelCompositionClient.mark_unknown(key)` exposes the governor's method (DISPATCHING → UNKNOWN, budget kept).

### Guide and demo examples run as written

Three guide examples and one demo step already failed on 5.7.0. Each is rewritten and its result written as observed:
- §4 (lifecycle): confirm, fail and the uncertain outcome were chained on one operation; each now runs on its own. An UNKNOWN operation counts its amount as consumed until reconciliation.
- §7 (budget escalation): the new client registered no agent or budget, so the first payment was vetoed. It now registers them; 40 on 100 gives `FLAG`, then 20 more (60 % ≥ 50 %) escalates to `HOLD`.
- §8 (schema 1.2): `adjudicate_schema` requires an explicit `canonical_context`; the example supplies one and prints the observed fields (`CAUTION`, `allow_with_alert`).
- `demo.py`: an approved authorized exit returns the operation to `HOLD` (fresh re-adjudication required), as `authorize_exit` documents; the demo expected `RESERVED` or `FAILED`.
- `tests/test_guide_examples.py` runs every Python block of the guide in order.

### τ_K as a policy-declared fail-safe bound on HOLD (fixes #140)

The τ_K checks below (Added, Fixed) act only when the deployment's policy declares a τ_K; with the default policy no HOLD carries a bound and they do nothing. The escalation changes under "Changed" apply to every deployment.

#### Added
- `CompositionPolicy.hold_tau_k_seconds` (default `None`) and `CompositionPolicy.hold_tau_k_source`. When the policy declares a τ_K, every HOLD created by `DualKernelGovernor.adjudicate` carries it, with its source. A τ_K without a source is rejected at policy validation. The governor still invents no τ_K when the policy declares none.
- `HoldRecord.resolved_at`: time at which re-adjudication resolved the HOLD to admission.
- `HoldRecord.exhaustion_disposition`, `exhausted_at`, `execution_record`: the disposition applied at the bound, the advance point, and the canonical record (`CONFIRMED_NONEXECUTION`), persisted with the operation.

#### Fixed
- An exhausted τ_K now refuses alone wherever a held operation could advance, without a timer (RN-001 §2a, RFC-5 §2):
  - `resolve_hold`: no re-adjudication after the bound, whatever the new evidence;
  - `escalate_hold`: a HOLD past its bound is closed, not escalated;
  - `authorize_exit(approve=True)`: a late approval is not accepted;
  - `dispatch` / `dispatch_and_execute`: a HOLD still unanswered past the bound, or a RESERVED operation whose HOLD was resolved after the bound (or at an unrecorded time), is not dispatched.
  In each case the reservation is released first, the operation reaches `FAILED` with `exit_reason="expired"`, and the ledger records a `HARD_VETO` entry naming the bound, its source and the advance point. If the release cannot be proven, the operation stays open for reconciliation and the ledger records the refusal with `budget reconciliation required`. In `resolve_hold` the bound is checked before identity and payload: a late call closes the attempt whoever makes it.
- The bound counts from HOLD entry. An escalation or an authorized exit does not restart it.
- The refusal is terminal for that attempt identity; a later effect needs a new attempt. Every advance point checks before any dispatch claim, so the attempt was never dispatched: the result carries `execution_record="CONFIRMED_NONEXECUTION"` and the ledger entry says so. `FAILED` stays the runtime's label.

#### Changed (decision B2/B3, 19 Nov)
- `expire_escalated` is time-driven like `expire_hold`: it refuses before τ_K is exhausted, and when no τ_K is set. Past the bound it still gives `UNKNOWN` (runtime label, v7.1 §19) and now records `execution_record="CONFIRMED_NONEXECUTION"`: an escalation never reached dispatch. The reservation is still left to reconciliation.
- New `cancel_escalation(key, cancelled_by, reason, decision)` (HoldManager and governor): an authority ends an escalation early. All three fields are required and kept in an `ExitReceipt`; the reservation is released first; the attempt reaches `FAILED` with `exit_reason="cancelled"` and `CONFIRMED_NONEXECUTION`. Calling `expire_escalated` early is no longer a way to end an escalation.
- A denied exit (`authorize_exit(approve=False)`) from `ESCALATED` now records `execution_record="CONFIRMED_NONEXECUTION"` on the hold record and in its result, like the τ_K and `cancel_escalation` paths; the escalated attempt was never dispatched. It left the field empty before.
- An explicit `expire_hold` past τ_K now records `exhaustion_disposition="fail-closed"`, `exhausted_at="expire_hold"` and `execution_record="CONFIRMED_NONEXECUTION"` on the hold record and returns `execution_record`, like the advance points and `expire_escalated`; a HOLD is never dispatched. It recorded only `exit_reason="expired"` before.
- `test_hold_manager_expire_escalated`, which expired an escalation without waiting, is rewritten.

#### Not changed
- `expire_hold` keeps its transition (HOLD → `FAILED`, `exit_reason="expired"`); only its record is completed (see "Changed" above). `expire_escalated` still yields `UNKNOWN` per v7.1 §19 (see "Changed" above).
- A late denial (`authorize_exit(approve=False)`) still denies.
- No τ_K default anywhere; a HOLD created without a declared bound carries `tau_k_seconds = 0.0` as before.

#### Verification scope
- 29 tests in `tests/test_hold_tau_k_fail_safe.py` (28 at the τ_K fix, one added with the `expire_hold` record); the enforcement ones fail when the advance-point check is disabled. Time is moved through the governor's clock, not by editing a HOLD record.
- Single process, in-memory and JSON-file registries. Not exercised: the SQLite WAL backend under concurrent processes, and clock skew between processes.

---

## [5.7.0] — Single-host safety, durable accounting and deployment evidence

This version targets single-host deployments with explicitly bounded guarantees. Any Harv activity is an independent review, not a certification.

### Added
- Single-host SQLite WAL consensus backend with atomic budget/reservation transactions, rollback, and validated migration from legacy JSON state.
- Deployment manifest schema and verifier, with explicit restrictions for unsafe production configurations.
- Canonical payload hashing in permits and dispatch-time payload verification.
- Fail-closed HOLD handling when provider failure conflicts with an S3 `HYPOTHESIS_VIOLATED` signal.

### Changed
- Raft replicated state uses deterministic inputs and a replicated logical clock; reservation identifiers are created outside replicated methods.
- Budget and membrane boundaries reject non-positive and non-finite amounts.
- Cross-process persistence uses platform-aware locks and atomic file replacement.
- Recovery and reconciliation preserve reservation ownership and idempotency across retries and restart.

### Fixed
- A late external effect after reservation release can no longer mutate `RELEASED` to `COMMITTED`; it records an idempotent compensation transaction instead.
- Unknown provider outcomes remain unresolved until evidence supports a safe reconciliation decision.

### Security and deployment limits
- FM-20 remains **Open**: PySyncObj command transport still uses pickle. `production_allowed` is fixed to `false`; v5.7.0 rejects `HOST_SCOPE=multi-host`, rejects production manifests with Raft enabled, and requires a verified manifest for production startup. Remediation target: 5.8.0. This is a hard-disable mitigation, not a transport fix.
- Use the SQLite WAL backend for the bounded single-host deployment profile.
- This package does not claim Byzantine fault tolerance or exactly-once external provider effects.

### Verification scope
- Source integration into `main` was recorded at commit `fb9355cc55fae14e88190650694a2cc32513e3c4`. Governance CI on that commit completed successfully; final release verification is independently required against the exact tagged commit.
- The release workflow installs `.[api,test,raft]`, requires PySyncObj, runs the Raft suite explicitly, then runs the full suite and rejects skipped Raft tests. Passing CI is not a formal guarantee.
- Raft integration tests use local loopback clusters and do not constitute a physical multi-host network or production security test.

### Compatibility note
- v5.7.0 extends the separately published 5.6.1 patch (2026-10-20); the latter remains its own release entry.
- `admissible_structural` describes catalog coherence only and does not imply `effective_guarantee_demonstrated`.

---


All notable changes to TENIR-Gov are documented in this file.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).
Versioning follows [Semantic Versioning](https://semver.org/).

---

## [5.6.1] — 2026-10-20 — Published patch: Budget safety and deterministic Raft state

### Corrected in this branch
- Reject `reconcile_commit()` unless the reservation is `RESERVED`; repeated commits remain idempotent, while a late effect after `RELEASED` returns `RECONCILE_CONFLICT` and records a deterministic incident.
- Replace replicated wall-clock timestamps with a replicated logical clock.
- Validate finite, positive reservation amounts and non-negative finite capacities; preserve decimal arithmetic in the replicated budget and fractional values in read results.
- Return the actual reservation state on idempotent replay.
- Make resource registration non-destructive; reject implicit capacity changes.

### Additional safety corrections under review
- Preserve compatibility with five-argument legacy Raft reserve commands and normalize restored float accounting before Decimal arithmetic.
- Preserve exact Decimal values in Raft state reads and fractional values in the shared consensus state contract.
- Validate governor amounts before budget gating; bind dispatch resource and amount to the adjudicated durable record; block dispatch under QUARANTINE_LOCK and serialize quarantine transitions against dispatch/provider execution.
- Add regression tests for legacy state/journal compatibility, large-capacity decimal precision, invalid amounts, dispatch identity mismatch, pre-reserved operations under quarantine, empty Stripe search, concurrent reconciliation, and linearizability-checker branch isolation.
- Keep Stripe reconciliation UNKNOWN when search returns no result; an empty search is not proof of non-execution. Serialize reconciliation state transitions with budget release/refund to prevent duplicate refunds.
- Prevent live resource replacement from orphaning reservations or swapping the resource lock; correct the sequential oracle so COMMITTED cannot follow RELEASED, bind concrete reservation IDs across replay/commit, and exercise the actual concurrent Raft history.
- Normalize Decimal input before the single-host backend persists reservation JSON; add regressions for Decimal idempotency, HOLD identity preservation, and preventing a HOLD veto from releasing another operation’s reservation.
- Replace fixed leader-failover sleeps with bounded polling across the three- and five-node tests; release reserved accounting when an UNKNOWN reservation is explicitly reconciled as non-executed.
- Allow recovery reconciliation to start from DISPATCHING after a crash; normalize indeterminate outcomes to UNKNOWN and check terminal transition success before reporting reconciliation.

### Release metadata / DOI provenance
- Software citation DOI: `10.5281/zenodo.21277138` (consistent with
  `pyproject.toml` and the existing public software citation).
- The legacy `10.5281/zenodo.21264803` claim is not asserted as a
  peer-reviewed article pending confirmation of its publication details.
- Python 3.12 wheel/sdist and full-test preflight runs as a **non-publishing**
  PR CI job; no release tag is created by this process.

### FM-20 release boundary (mandatory while unresolved)
- PySyncObj uses pickle command transport. Raft in 5.6.1 is **experimental only**:
  constructors reject production, staging, missing environment declarations,
  multi-host scope, remote addresses, and wildcard bindings before network startup.
- Explicit `TENIR_ENV=test` or `TENIR_ENV=development` and loopback-only peers
  are required for local integration tests; this does **not** demonstrate
  physical multi-host security or resolve FM-20.
- The tag-triggered release workflow must install `.[test,raft]` and execute
  the Raft suite explicitly before PyPI publishing; no tag is authorized by
  this release-candidate preparation.

### Test perimeter
- Reproduction: `TENIR_ENV=test python -m pip install -e ".[test,raft]" && TENIR_ENV=test pytest -q tests/test_raft_backend.py`
- Included: local `pysyncobj` Raft integration tests, I8 regressions, invalid-amount cases, idempotent replay, resource re-registration, logical-clock replication and fractional-budget accounting.
- Environment: test cluster nodes use `localhost` and separate ports; this is not a physical multi-host network test.
- Excluded: Byzantine tolerance, hardened peer transport/authentication, third-party attestation, and proof of exactly-once external effects.
- Raft regression suite result for the original implementation snapshot: **46 collected, 46 passed, 0 failed, 0 skipped** in 119.01 s on GitHub Actions `ubuntu-latest`, Python 3.11.17, pytest 8.4.2, `pysyncobj` 0.3.17. Tested implementation commit: `82037052556c5bfd731bd59fe958cf4df61d21b6`; CI run: [#39205580977](https://github.com/skiredj-prog/tenir_governance/actions/runs/39205580977). For current-branch validation, first install the dependencies shown in the reproduction command above, then run `pytest -q tests/test_raft_backend.py`.

### Status
- Release status: published as v5.6.1 on 2026-10-20; historical test counts retain their original commit and run identifiers.
- `admissible_structural` describes catalog coherence only and does not imply `effective_guarantee_demonstrated`.


---

## [5.6.0] — 2026-10-19 — Minor: Multi-Host Raft Consensus Backend

This minor release adds `RaftConsensusBackend`, a multi-host `ConsensusBackend` implementation using the Raft consensus algorithm (via pysyncobj). This closes the C3 (cross-host fault tolerance) gap identified in the REG-Conformance audit: the cluster tolerates crash-stops of up to `f` nodes with `n ≥ 2f+1`, while maintaining C1 (safety/linearizability), I8 (budget conservation), and C2 (liveness) across hosts.

### Added
- **`RaftConsensusBackend`** (`tenir_governance/operations/raft_backend.py`) — Multi-host `ConsensusBackend` using Raft (pysyncobj). State (budget capacity, reserved, committed, reservations registry) is replicated across all nodes via `@replicated` commands. I8 is enforced on the leader before replication. Satisfies C1, C2, C3 (crash-stop), and I8 for multi-host deployments.
  - **Key design decision**: Reservation IDs are generated client-side and passed as command arguments, not generated inside the `@replicated` method. This ensures deterministic replication — a fundamental Raft requirement (all state machine commands must produce identical results on all nodes).
- **Tests: Raft multi-node** (`tests/test_raft_backend.py`) — 29 tests across 5 categories:
  - Multi-node reserve/commit/release (10 tests): operations from leader and followers, idempotency, insufficient budget, full lifecycle from mixed nodes.
  - I8 invariant (5 tests): I8 holds after multiple reserves, mixed commit/release, overcommit rejection, on followers, and under concurrent reserves.
  - Leader election and failover (5 tests): leader exists, failover after crash, 5-node failover, exactly one leader, state preservation after failover.
  - Liveness (4 tests): operations terminate under quorum, from all nodes, concurrent, and under minority failure.
  - Linearizability (5 tests): sequential history, concurrent history, mixed ops, after failover, and Wing-Gong checker on Raft histories.

### Changed
- Version bumped to 5.6.0 in `pyproject.toml`.
- `pysyncobj` added as optional dependency (required only for `RaftConsensusBackend`).

### Tests
- Total: **787 tests** passing (697 in `tests/` + 61 in `r4/tests/` + 29 new Raft tests = 787).
- Raft backend: 29 tests pass (10 multi-node + 5 I8 + 5 failover + 4 liveness + 5 linearizability).

### Conformance
- C1 (safety/linearizability): ✓ — Raft provides linearizability for committed commands. Verified by Wing-Gong checker on Raft histories.
- C2 (liveness): ✓ — operations terminate under healthy quorum. Verified by liveness tests.
- C3 (cross-host fault tolerance): ✓ — tolerates `f` crash-stops with `n ≥ 2f+1`. Verified by failover tests (3-node and 5-node).
- I8 (budget conservation): ✓ — enforced on leader before replication, holds on all nodes. Verified by I8 tests.
- Byzantine fault tolerance: ✗ — not implemented (Raft is crash-only).

### Limitations
- `RaftConsensusBackend` does not provide byzantine fault tolerance (Raft is a crash-fault-tolerant protocol).
- Network partitions: safety is maintained (Raft prevents split-brain), but liveness requires a quorum of connected nodes.
- `pysyncobj` uses pickle for serialization (not cryptographically signed). For production deployments with untrusted nodes, consider adding authentication/encryption via `SyncObjConf(password=...)`.
- The Wing-Gong linearizability checker is exponential in the worst case; it is tractable for small histories used in tests but would need a more efficient algorithm for large-scale verification.

---

## [5.5.0] — 2026-10-19 — Minor: Cross-Process Budget, Consensus Backend, Liveness

This minor release adds the `DurableBudgetCoordinator` for cross-process budget conservation (I8), a reference `ConsensusBackend` adapter implementing the REG-Conformance interface, a linearizability checker, and liveness tests. These components close the implementation gaps identified in the REG-Conformance audit: cross-process I8, consensus interface conformance, and liveness verification.

### Added
- **`DurableBudgetCoordinator`** (`tenir_governance/operations/budget.py`) — Cross-process budget coordination using `fcntl.flock` + durable JSON state. Extends I8 enforcement from single-process (`threading.Lock`) to multi-process on a single host. All read-check-write sequences are serialized via exclusive file lock. I8 (`reserved + consumed ≤ capacity`) is maintained atomically under the lock at all times.
- **`SingleHostLockBackend`** (`tenir_governance/operations/consensus_backend.py`) — Reference adapter implementing the `ConsensusBackend` interface defined in `reg-conformance/specs/consensus-interface-v1.json`. Wraps `DurableBudgetCoordinator` and adds a reservation registry with `reserve/commit/release/reconcile/get_state` operations. Conforms to C1 (safety), I8 (budget), C2 (liveness) for single-host deployments. The `ConsensusBackend` Protocol is defined as a `runtime_checkable` Protocol for implementation-neutral conformance.
- **`LinearizabilityChecker`** (`tenir_governance/operations/linearizability_checker.py`) — Wing-Gong algorithm for concurrent history validation. Takes a history of invocation/response events and verifies that a valid linearization exists respecting real-time precedence. Includes `consensus_sequential_spec` for the ConsensusBackend operations.
- **Tests: cross-process I8** (`tests/test_durable_budget_cross_process.py`) — 10 tests: two processes reserve same budget (one fails), multiple processes reserve within budget, cross-process reserve then commit, I8 under concurrent reserve and release, plus 6 unit tests for DurableBudgetCoordinator.
- **Tests: liveness** (`tests/test_liveness.py`) — 15 tests: termination within T_max for all operations, concurrent operations all terminate, max latency under load, reconciliation liveness (confirmed/failed/unresolved/not-found), liveness conditional (insufficient budget returns immediately), linearizability with liveness under concurrent load.

### Changed
- Version bumped to 5.5.0 in `__init__.py`, `tenir_kernel/__init__.py`, `pyproject.toml`, `CITATION.cff`, `.zenodo.json`, `SECURITY.md`, `demo.py`.

### Tests
- Total: **758 tests** passing, 0 failures, 0 regressions (687 in `tests/`, 61 in `r4/tests/`, 10 new cross-process I8 + 15 new liveness = 758).
- Cross-process I8: 10 tests pass (4 subprocess-based + 6 unit).
- Liveness: 15 tests pass (termination, reconciliation, conditional, linearizability).

### Limitations
- `DurableBudgetCoordinator` is single-host only (`fcntl.flock` does not cross host boundaries). Cross-host requires a `DurableBudgetCoordinator` backed by a transactional database or distributed coordination service.
- `SingleHostLockBackend` satisfies C1 (safety) and I8 for single-host, multi-process deployments. It does NOT satisfy C3 (fault tolerance across hosts) or byzantine tolerance.
- `LinearizabilityChecker` uses the Wing-Gong recursive search, which is tractable for small histories but exponential in the worst case. For large histories, a more efficient algorithm (e.g., PO-Check) would be needed.

---

## [5.4.4] — 2026-10-19 — Patch: Test Coverage, Attribution Fixes

This patch adds missing regression tests for authorize_exit budget paths, adds mutation-test documentation for the _reserve_budget lock, corrects the repository test count from 669 to 733 (669 in `tests/` + 61 in `r4/tests/` + 3 new), and fixes budget fix attribution in documentation.

### Added
- `test_authorize_exit_deny_releases_reservation` — verifies that authorize_exit(deny) releases the budget reservation and clears `budget_reserved`/`budget_committed` flags. Previously untested path.
- `test_authorize_exit_approve_keeps_reservation` — verifies that authorize_exit(approve) keeps the existing reservation without re-reserving. Previously untested path.
- `test_concurrent_adjudication_fails_without_lock` — mutation-test documentation verifying the `_reserve_budget` lock is load-bearing: without it, two concurrent threads would both reserve, violating I8.

### Fixed
- **Test count corrected** — README, docs/manuscript.md, and CHANGELOG previously stated 669 as "Repository total". The actual total is 733 (669 in `tests/` + 61 in `r4/tests/` + 3 new tests). The 669 figure was the `tests/` directory only.
- **Budget fix attribution** — 5.4.3 CHANGELOG now states "The I8 budget coordination fix was introduced in 5.4.2; this release consolidates it doctrinally and fixes documentation only." Previously, documentation could be read as implying the fix was new in 5.4.3.

### Tests
- Total: 733 tests passing, 0 failures, 0 regressions (672 in `tests/`, 61 in `r4/tests/`).
- authorize_exit deny: reservation released, flags cleared — verified.
- authorize_exit approve: reservation kept, no double-reserve — verified.
- _reserve_budget lock: concurrency test passes with lock, mutation documentation explains why it would fail without it.

---

## [5.4.3] — 2026-10-19 — Patch: CAVE Doctrinal Alignment, Metadata Fixes

This patch aligns the CAVE acronym to the doctrinal definition (Control / Aim / Veto / Epistemics), fixes stale metadata across the corpus, and updates documentation references. The I8 budget coordination fix was introduced in 5.4.2; this release consolidates it doctrinally and fixes documentation only.

### Changed
- **CAVE canonical definition flipped** — `CAVEFieldNames.EXPANSION` is now `Control · Aim · Veto · Epistemics` (doctrinal definition). The former runtime definition `Context · Action · Value · Effect` is now in `FORBIDDEN_EXPANSIONS`. The copy-lint CI step now blocks the old variant.
- **`.zenodo.json`** — description and notes updated from 5.2.0 references to 5.4.3, including I8 budget fix and CAVE alignment.
- **`CITATION.cff`** — version bumped to 5.4.3, date to 2026-10-19, abstract updated from 5.2.0 reference.
- **`SECURITY.md`** — all pip install examples updated from 5.4.1 to 5.4.3.
- **`README.md`** — proof paragraph updated to v5.4.2 with I8 budget fix and 733 tests; test count table updated from 663 to 733 (672 in `tests/`, 61 in `r4/tests/`).
- **`demo.py`** — install instructions updated to 5.4.3.
- **`tenir_kernel/__init__.py`** — version bumped from 5.2.0 to 5.4.3.
- **`tenir_governance/__init__.py`` — module docstring version updated from 5.2.0 to 5.4.3.
- **`tenir_governance/composition/governor.py`** — comments referencing "5.2.0's TenirKernel" cleaned to remove stale version.
- **`tests/test_cross_process.py`**, **`tests/test_fault_injection.py`** — skip reasons updated from "5.2.0 repo" to "kernel repo".
- **`docs/manuscript.md`** — test count updated from 663 to 733, version references updated to v5.4.3, changelog table extended with 5.4.2 and 5.4.3 entries.
- **`HARDENING_REPORT_v1.0.0-rc2.md`** — CAVE definition and NOM-001 check updated to Control/Aim/Veto/Epistemics.
- **`CONTRIBUTING.md`** — NOM-001 invariant updated to Control / Aim / Veto / Epistemics.

### Tests
- Total: 730 tests passing, 0 failures, 0 regressions (669 in tests/, 61 in r4/tests/).
- CAVE flip verified: `test_cave_canonical_definition` and `test_deprecated_cave_always_blocks` both pass with the new definitions.

---

## [5.4.2] — 2026-10-18 — Patch: Budget Coordination Fix

This patch fixes two bugs in the I8 aggregate budget invariant and hardens the budget lifecycle.

### Fixed
- **Double-reservation on HOLD resolve** — The membrane's I8 check no longer mutates the budget (pure `available >= amount` check). Reservation ownership moved entirely to the governor's `_reserve_budget()`, which is idempotent via the `budget_reserved` flag. `resolve_hold()` no longer re-reserves.
- **Phantom reservation after ESCALATED→UNKNOWN→FAILED** — `reconcile_unknown()` and `fail()` now use the durable `budget_committed` flag to choose `refund()` (if committed) vs `release()` (if only reserved), instead of inferring from the previous state.
- **`authorize_exit` approve double-reservation** — Approve no longer re-reserves the budget already held by the HOLD; it keeps the existing reservation.
- **`authorize_exit` deny budget leak** — Deny now releases the reservation and clears the `budget_reserved` flag.
- **`revalidate_budget_at_dispatch` now applied** — Budget is rechecked at the dispatch boundary (policy declared `True` but it was never read). The revalidation checks that the operation's reservation is still held (`reserved >= amount`), fail-closed to FAILED if not.
- **`dispatch()` silent commit failure** — If `resource.commit()` returns `False`, the governor now fail-closes to FAILED instead of silently proceeding to DISPATCHING with no budget consumed.
- **`fail()` and `expire_hold()` flag cleanup** — Both now clear `budget_reserved` and `budget_committed` flags after releasing/refunding the budget.

### Added
- `budget_reserved` and `budget_committed` fields on `OperationRecord` (persisted).
- `set_budget_flags()` method on `DurableOperationRegistry`.
- `_prospective_utilization()` method on `DualKernelGovernor` — counts the operation's own amount until it holds a reservation, so the policy sees the same load it would see after the reservation is taken.
- `_reserve_budget()` method on `DualKernelGovernor` — idempotent, under lock, fail-closed.
- `tests/test_hold_budget_regression.py` — 5 regression tests: double-reservation on HOLD resolve, phantom reservation after ESCALATED→UNKNOWN→FAILED, concurrent adjudication reserves budget once, authorize_exit deny releases reservation and clears flags, authorize_exit approve keeps reservation (no double-reserve). Plus mutation-test documentation verifying the _reserve_budget lock is load-bearing.

### Changed
- `tests/test_membrane.py` — Updated for pure membrane behavior (no budget mutation). Concurrency test moved to governor level.

### Tests
- Total: 733 tests passing, 0 failures, 0 regressions (672 in `tests/`, 61 in `r4/tests/`).
- I8 invariant verified on 9 paths: PASS/FLAG, HARD_VETO, HOLD→resolve, ESCALATED→UNKNOWN→FAILED, authorize_exit deny, concurrent, aggregate, fail from RESERVED, expire_hold.

### Known Limitations
- Budget coordination is single-process only (`InProcessBudgetCoordinator` with `threading.Lock`). Cross-process requires a `DurableBudgetCoordinator` backed by `fcntl.flock` or a database transaction.
- Legacy HOLD operations created before this patch have `budget_reserved = False` by default; the reservation from the old membrane code is in `resource.reserved` but not tracked by the flag. Migration is needed if persistent registries contain old HOLD operations.

---

## [5.4.1] — 2026-10-13 — Patch: Assessment Semantics Hardening

This patch corrects two semantic issues in the τ⁻¹ classifier identified during the v5.4.0 hardening review.

### Fixed
- **Callback exception now returns INDETERMINATE, not IRREVERSIBLE** — If the return-transition callback raises an exception, the classifier previously reported IRREVERSIBLE. A failed assessment does not prove that no authorized inverse exists; it means the assessment could not be completed. Both deterministic and non-deterministic callback paths now return INDETERMINATE.
- **Numeric input validation** — distance_q, return_cost, and λ must be finite and non-negative. NaN, infinite, or negative values from the callback now return INDETERMINATE instead of producing meaningless classifications or loss calculations.

### Tests
- 10 new tests for numeric validation (NaN, infinite, negative distance/cost/λ)
- 2 existing tests updated to expect INDETERMINATE instead of IRREVERSIBLE for callback exceptions
- Total: 663 tests passing, 0 failures, 0 regressions (pytest tests/ now runs without --ignore)

---

## [5.4.0] — 2026-10-13 — Minor: τ⁻¹ (Partial Tau Inversion) and EVP (Intended Value Preservation) Assessment Layer

This minor release adds the post-execution assessment layer: τ⁻¹ (partial tau inversion) and EVP (intended value preservation). Both are **ex-post** assessment concepts — they run AFTER execution, not before. Neither is an input to the admissibility function. Both are **opt-in** — `dispatch_and_execute()` does not auto-trigger assessment.

### Added
- **`tenir_governance/assessment/tau_inversion.py`** — `TauInversionClassifier` with 5 classifications: `PRE_COMMIT` (cancelled before effect), `EXACT_INVERSE` (property-preserving return on Q), `COMPENSATION` (partial recovery with loss), `IRREVERSIBLE` (no valid return transition), `INDETERMINATE` (insufficient information). Loss function: L_Q(s, τ, ρ) = distance_Q(ρ(τ(s)), s) + λ · cost(ρ).
- **`tenir_governance/assessment/evp.py`** — `EVPAssessor` with frozen equations: EVP Gross = intended × confidence; EVP Net = realized_value − execution_loss; EVP Ratio = EVP Net / EVP Gross. Friction costs reported **separately** (not subtracted from EVP Net). `FrictionCost` and `GovernanceDebt` dataclasses.
- **`tenir_governance/assessment/assessor.py`** — `PostExecutionAssessor` composing τ⁻¹ and EVP into a single `AssessmentReport`. Documents: opt-in lifecycle (not auto-triggered), in-memory storage limitation (no restart persistence, no tamper evidence), `return_transition` is assessment-only (not a compensating action).
- **Governor integration** — `assess_post_execution()` method on `DualKernelGovernor`. Assessor is opt-in via constructor parameter.
- **SDK integration** — `enable_assessor=True` parameter on `DualKernelCompositionClient`. `assess_post_execution()` convenience method.
- **Tests** — 110 assessment tests: 48 in `test_tau_inversion.py`, 37 in `test_evp.py`, 25 in `test_assessor.py`. Total: 643 tests passing, 0 failures, 0 regressions.

### P1 Semantic Fixes (from peer review)
- **P1-1: Absence of evidence is not evidence of non-execution** — `no_external_effect` defaults to `None` (indeterminate), not `True`. FAILED operations without explicit confirmation return `INDETERMINATE`, not `PRE_COMMIT`.
- **P1-2: Empty Q is vacuous** — Empty/missing `retained_properties` returns `INDETERMINATE`. A zero-distance callback with empty Q does not establish meaningful reversibility.
- **P1-3: EVP equations frozen** — `EVP Net = realized_value − execution_loss`. Friction reported **separately**, not subtracted from EVP Net. Definition, formula, ratio, and examples all agree. 6 hand-calculated EVP tests added.

### Doctrine Compliance
- τ⁻¹ is a partial, conditional, property-relative inverse — NOT a full mathematical inverse (Property-Preserving Crossing manuscript, pp. 11–12).
- EVP measures intended value protection as an **outcome** of governance discipline — EVP ∉ Admissibility Function. High expected value never justifies an otherwise inadmissible transition (TENIR Property-Preserving Transitions Manuscript, Layer 4).
- τ⁻¹ and EVP do not imply each other — a transition can have τ⁻¹ but poor EVP, or vice versa.
- Both are ex-post (post-execution) — v7.1 explicitly defers EVP: "Downstream value measurement is not treated."

---

## [5.3.1] — 2026-10-13 — Patch: Provider Integration, Security, Demo

### Added
- **`tenir_governance/operations/hold.py`** — `HoldManager` class implementing the full HOLD lifecycle: `enter_hold()`, `resolve_hold()`, `escalate_hold()`, `authorize_exit()`, `expire_hold()`, `expire_escalated()`, `check_tau_k_expiry()`, `find_holds()`, `find_escalated()`, `find_unresolved_holds()`.
- **`HoldRecord`** dataclass (hold_start, tau_k_seconds, tau_k_source, escalated_at, escalated_by, exit_reason, exit_receipt) with durable persistence across restarts.
- **`ExitReceipt`** dataclass (authorized_by, scope, timestamp, authorization, reason) for authenticated exit from ESCALATED state.
- **`OperationState.HOLD`** and **`OperationState.ESCALATED`** states with legal transitions: CREATED→HOLD, HOLD→RESERVED|FAILED|ESCALATED, ESCALATED→RESERVED|FAILED|UNKNOWN.
- **`tenir_governance/composition/hold_strategy.py`** — `CompositionHoldManager` with 5 strategies (Priority-Enforce, Serialize, Pareto-Restore, Escalate, Fail-Closed-Collectif) and progressive unblock (Déblocage progressif post Fail-Closed).
- **QUARANTINE_LOCK** in membrane — `lock_quarantine()` / `release_quarantine()` with authenticated authorization and receipt. Distinct from HOLD: blocks ALL admission/dispatch for an LEI until authorized release.
- **Governor HOLD integration** — `adjudicate()` transitions to HOLD state; `resolve_hold()` re-adjudicates with new evidence; `resume_existing()` returns `resolve_or_escalate` for HOLD and `await_authorized_exit` for ESCALATED; `recover()` includes HOLD and ESCALATED operations.
- **Tests** — 59 new tests in `test_hold_lifecycle.py` covering HOLD lifecycle, authorized exit, τ_K expiry, governor integration, QUARANTINE_LOCK, composition-level HOLD, state transitions, and persistence. Total: 501 tests passing.

### Doctrine Compliance
- HOLD is a designed suspension of agency, not a system failure (v7.1 §6).
- ESCALATED is absorbing — no time-based exit; τ_K expiry → UNKNOWN, not resolution (v7.1 §19).
- QUARANTINE_LOCK is distinct from HOLD — blocks everything until authorized release (v7.1 §6).
- τ_K is derived from existing org SLAs, never invented (Blueprint v4.4 §0.5).
- Progressive unblock verifies invariants before each TAU release (Blueprint v4.4 §8).

---

## [5.3.0] — 2026-10-12 — Two-Kernel Composition (Agentic Governance Profile v1.0.0)

### Added
- **`tenir_governance/objects/`** — Governed object types for object-centric governance: `Agent`, `Passage`, `Trajectory`, `Resource`, `Relationship`, `MissionInvariant`. These are the domain objects the composition layer operates on.
- **`tenir_governance/composition/`** — Two-kernel composition layer:
  - `decisions.py` — `Decision` enum (PASS/FLAG/HOLD/HARD_VETO), `ExecutionStatus`, `CheckType` with KB3 posture mapping (PASS→NORMAL, FLAG→CAUTION, HOLD→HOLDING-FIRST, HARD_VETO→HOLDING-FIRST).
  - `policy.py` — `CompositionPolicy` (frozen, versioned, configurable budget escalation threshold, default 85%).
  - `lattice.py` — Decision lattice `compose()` function and `HashChainedLedger` with tamper-evident hash chaining.
  - `governor.py` — `DualKernelGovernor` bridging the continuous risk monitor (`TenirKernel` via `ScoringKernelAdapter`) with the discrete invariant enforcer (`TransitionMembrane`). Durable dispatch state machine: CREATED→RESERVED→DISPATCHING→CONFIRMED|FAILED|UNKNOWN. `resume_existing()` for crash recovery. Fail-closed: kernel exceptions → HOLD, never PASS.
  - `schema_adapter.py` — `conform_to_schema()` mapping governor outputs to TENIR 2.0 schema 1.2 canonical fields (posture, execution_mode, compliance_class, degraded_mode, synthesis, trace, disclosure metadata).
- **`tenir_governance/membrane/`** — `TransitionMembrane` and `MembraneState` implementing discrete invariant enforcement (I3–I9: delegation trust, budget limits, quarantine, terminality, trajectory, temporal constraints).
- **`tenir_governance/operations/`** — Durable operation infrastructure:
  - `budget.py` — `BudgetCoordinator` protocol + `InProcessBudgetCoordinator`.
  - `registry.py` — `DurableOperationRegistry` with `fcntl.flock` cross-process locking, atomic `transition_to()` returning `(bool, prev_state)`, directory fsync for power-loss durability.
- **`tenir_governance/_profile_meta.py`** — `ProfileDisclosure` dataclass declaring `agentic-governance-profile-v1.0.0`, `profile-bound` compliance class, TENIR 2.0 schema 1.2.
- **`DualKernelCompositionClient`** in `sdk.py` — Optional SDK client wrapping the governor for consumers that need two-kernel agentic governance. The standard `TENIRGovernanceClient.adjudicate()` path is unchanged.
- **Validator checks** — `COMP-001` (composition lattice rules: fail-closed, escalation, veto) and `DISC-001` (profile disclosure metadata compliance per versioning policy §6).
- **Tests** — 65 composition tests, 15 membrane tests, 13 fault injection tests, 6 cross-process tests, 17 object tests (116 new tests total).

### Changed
- Package version bumped to `5.3.0` (minor, additive — no breaking changes).
- `__init__.py` exports updated to include composition layer, objects, membrane, and operations packages.
- Validator `validate_all()` now includes composition lattice and profile disclosure checks.

### Compliance
- **KB3**: Posture and execution mode are separate output fields, never collapsed. Implementation states (OperationState, Decision enum) are not rendered as doctrine. Degraded status and compliance class remain visible. No overconfident wording — all guarantees scoped explicitly.
- **TENIR 2.0 schema 1.2**: All module outputs conform to the canonical schema via `conform_to_schema()`. Schema field names are stable; new modules add fields but don't rename existing ones.
- **Versioning policy**: New modules are Profile/Module namespace (§2.3), not canon. `profile-bound` compliance class. Platform version 5.3.0 (minor bump). Profile version `agentic-governance-profile-v1.0.0`. Disclosure metadata per §6. Hard prohibitions §3 observed: no module imitates canonical version line, no API implies authority it doesn't hold.

### Guarantee Boundary
- **Locally guaranteed (in-process)**: At-most-once dispatch through the governance gate, fail-closed composition, mandatory invariant checks not skippable by healthy score, atomic budget reservations, hash-chained ledger integrity.
- **Requires distributed infrastructure**: Cross-host budget coordination, distributed idempotency key registry, exactly-once external effects across service boundaries.
- **Depends on external provider behavior**: Provider-side idempotency key support for exactly-once external effects.

---

## [5.2.0] — 2026-10-07 — TENIR 2.0 Kernel & Security Hardening

### Added
- `tenir_kernel` dependency-light execution kernel with schema 1.2 validation, constraint geometry, CLI, API wrapper, and Python/HTTP connectors.
- Secure-schema12 runtime object path and browser-compatible WebSocket authentication.

### Changed
- Package version and public API metadata updated to `5.2.0`.
- R5 HTTP services require bearer authentication and operator/oath secrets; Docker network bindings are localhost-only by default.
- Mode recovery and signed transition recording are aligned across wired and hardened R5 surfaces.

### Fixed
- SHADOW_OFF now returns `NOT_EVALUATED` without evaluating inputs.
- Malformed connector authorization responses fail closed.
- Unknown geometry severities fail closed.
- CAUTION posture is surfaced as a `FLAG` rather than silently passing.
- Legacy wired transition ledger calls use the canonical nonce field.

### Validation
- Release branch validation is performed through the repository CI gate and kernel/runtime regression suites.

---

## [5.1.0] — 2026-07-01 — Coverage Uplift & Governance Kernel

### Added
- **tenir-kernel/** — lightweight governance kernel (Tier 1): six-file reference
  implementation of S = K/(P×V+ε) with YAML policy engine, FastAPI adjudication
  endpoint, and append-only SHA-256 Merkle ledger. Operates without Neo4j.
  Thresholds (hard_veto=0.75, flag=0.90) mirror R5 full middleware defaults.
- **tests/test_coverage_uplift.py** — 118 new tests covering SDK public interface
  (TENIRGovernanceClient, GovernanceEvent, GovernanceResult), Validator CLI and
  ledger-chain checks, CopyLinter document scanning and CLI, LedgerMigrate
  pipeline and verification flow, and all regression corpus helper functions.
- **tenir-kernel/tests/test_tenir_kernel.py** — 8 targeted kernel validation tests
  (K1–K8) covering all verdict branches, epsilon guard, formula numerics,
  determinism, and Merkle ledger chain integrity.

### Changed
- Statement coverage: 72% → 96% across tenir_governance package (no source changes)
- Total test suite: 431 → 557 (549 middleware + 8 kernel; 555 passing, 2 skipped)
- README: complete rewrite documenting two-tier architecture, updated counts,
  threshold correspondence table, per-profile policy documentation

### Fixed
- CITATION.cff: updated abstract, full manuscript title, correct test counts
- Manuscript test count reconciliation: previous drafts reported 445/422;
  definitive figures are 557 total / 555 passing / 2 skipped / 96% coverage

---

## [5.0.0] — 2026-06-29 (IRON OMEGA R5) — Current Release

### Summary
Full production release of TENIR-Gov as an integrated governance middleware.
Merges R4 (partner_a Shadow v4) and R5 (IRON OMEGA) into a single installable package with a shared canonical contract.

### Added — Governance Package (`tenir_governance`)
- **Sprint 0** — `nomenclature.py`: single canonical term registry for R4+R5 vocabularies, three-register language system (Canonical / Operator / Public)
- **Sprint 1** — `policy_engine.py`: frozen `PolicyEngine` dataclass with three factory profiles (default, partner_a Shadow v4, partner_b Sovereign Pilot); `evaluate_membrane()` as the sole membrane decision function
- **Sprint 2** — `__init__.py`: clean public API boundary; installable via `pip install -e .`
- **Sprint 3** — `validator.py`: `TENIRValidator` with 9 named invariant checks (POL-001 → NOM-002); CLI (`tenir-validate`) and pytest fixture
- **Sprint 4** — `regression_corpus.py`: 281 golden `GoldenCase` fixtures across 16 scenario groups
- **Sprint 5** — `sdk.py`: `TENIRGovernanceClient` public API for both R4 (`adjudicate()`) and R5 (`adjudicate_from_nsl()`) paths
- **Sprint 6** — Plain-language hardening: `SCHIZOPHRENIA → SIGNAL_CONFLICT`, `WHALE_RESONANCE → DEEP_PATTERN_SIGNAL` with backward-compat aliases
- **Sprint 7** — CES classifier extended with `pressure` and `velocity` parameters; 14 corpus fixtures updated to reflect activity-based classification
- **Sprint 8** — Expanded posture family: `ROAM`, `LEARN`, `TRANSMIT`, `REST`, `SLEEP`, `STOP`; `AdmissibilityClass` added
- **Sprint 9** — `copy_lint.py`: CI-gated public-safe lexicon enforcement for `.md`, `.html`, `.txt`
- **Sprint 10** — `polymorphic_surface.py`: V5 Persona/Workflow surface contract (4 states, Two-Glass bridge, `requires_ceremony()`)
- **Sprint 11** — `ledger_migrate.py`: forensic JSONL ledger migration with migration-genesis hash and chain continuity

### Added — R5 Runtime (`r5_hardened/`, `r5_wired/`)
- LALR(1) NSL grammar parser with LLM fine-tuning pipeline (QLoRA / Axolotl)
- Neo4j 5.x graph ontology for CP-Net policy representation
- Merkle epoch audit ledger with inclusion proofs and peer broadcast
- `KeyCeremony` protocol for operator oath epoch-binding
- FastAPI server (`r5_server.py`) with `/adjudicate`, `/oath/sign`, `/transition`, `/ledger/verify`, `/ledger/proof/{id}` endpoints
- WebSocket hub (`ws_hub.py`) + Three.js VPS live engine

### Added — Infrastructure
- `Dockerfile` reproducibility container (Python 3.11-slim)
- `docker-compose.yml` with profile-gated Neo4j (`--profile graph`)
- 6-gate blocking GitHub Actions CI pipeline (`tenir-ci.yml`)
- `CITATION.cff`, `.zenodo.json` for Zenodo and GitHub citation metadata

### Validation
- 445 tests passing (100%): 313 governance package · 61 R4 · 56 R5 hardened · 15 R5 integration
- 70% statement coverage on `tenir_governance`
- 9/9 policy invariant checks across default, partner_a, and partner_b profiles
- Policy fingerprint (default): `d083e0b82a16c04d`

### Known Limitations
- Multi-tenant / multi-organisation isolation not benchmarked
- Distributed ledger replication out of scope
- Administrative override records disabled (fail-closed posture)
- NSL grammars require domain-specific schema definitions

---

## [4.0.0] — 2026-01 (partner_a Shadow v4)

### Summary
R4 release: internal UAT package for partner_a Shadow-mode deployment.
Introduced `TenirMonitor`, `HashChainedLedger`, `OperatorRegistry`, `PolicyBundle`, CAVE adjudication framework, and burn-cost estimation.
R4 runtime known issues (G1–G6) documented in `HARDENING_REPORT_v1.0.0-rc2.md`; these are addressed by construction in R5 through the shared `PolicyEngine.evaluate_membrane()` contract.
