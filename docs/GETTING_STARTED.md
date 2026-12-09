# TENIR-Gov developer quickstart

The quickstart ships with TENIR-Gov 5.7.6 (`tenir_governance/quickstart.py`, present since the unpublished 5.7.5 candidate); the 5.7.0 package predates it. The setup below installs from a checkout containing this guide.

## Setup

Use Python 3.10 or later, preferably in a virtual environment. From the repository root:

```sh
python -m pip install -e .
python -m tenir_governance.quickstart preflight
```

## See the benefit within five minutes after setup

```sh
python -m tenir_governance.quickstart run --output booking-demo
python -m tenir_governance.quickstart verify booking-demo
```

Use a fresh output directory for each run. The simulated booking is created and its response is lost. TENIR-Gov preserves UNKNOWN and refuses a repeat dispatch. One synthetic booking exists. A status lookup returns a correlated receipt and resolves the outcome.

To see how the operation stays UNKNOWN when the receipt is unavailable, run:

```sh
python -m tenir_governance.quickstart run --keep-unknown --output booking-unknown
python -m tenir_governance.quickstart verify booking-unknown
```

Open `booking-demo/evidence.json` or `booking-unknown/evidence.json` for the admission, operation state, dispatch count, budget and receipt. Verification checks local consistency and file hashes. The files contain unsigned synthetic evidence. Five minutes is the onboarding target, measured from preflight through evidence inspection.

For your own sandbox, start with the `SyntheticHotel` class in [quickstart.py](../tenir_governance/quickstart.py) and the [provider interface](../tenir_governance/operations/provider.py). Decide how the provider lets you look up the original effect and how it distinguishes uncertainty from confirmed non-execution before configuring dispatch.

## Operator cockpit (local only)

The operator cockpit, forensics console, and authority ceremony are one page, [interface/TENIR_Interface_2cIronOmega_v1.html](../interface/TENIR_Interface_2cIronOmega_v1.html). The hardened server serves that page and the API on the same origin. Do not open the file directly, and do not publish it. The page talks only to the origin that served it: the `api` and `ws` URL parameters are ignored, a typed API or WebSocket base on another origin is refused, and the page's `connect-src` is `'self'`. The WebSocket also refuses a browser handshake whose `Origin` is not `localhost`, `127.0.0.1`, or `::1`.

The server answers only requests whose `Host` names `localhost`, `127.0.0.1`, or `[::1]` (any port). Anything else gets `400 Host not allowed` before any route, `/health` and the page included, and a WebSocket handshake is refused. This stops a page on another site whose name resolves to 127.0.0.1 (DNS rebinding) from reading the page or calling the API through the browser, even if it guessed the token. A request with no `Host`, or with more than one, is refused too. To let a non-browser client reach the API by another name, for example a container calling it by service name, list that name in `TENIR_ALLOWED_HOSTS` (comma-separated, no scheme, port or wildcard; IPv6 in brackets). A malformed entry refuses to start. The list does not widen the WebSocket `Origin` check, and the page itself still runs only on a loopback name.

From the repository root, with Python 3.10 or later:

```sh
python -m pip install -e '.[r5]'
export TENIR_API_TOKEN="$(python -c 'import secrets; print(secrets.token_hex(32))')"
export TENIR_OPERATOR_ID="operator-1"
export OATH_SECRET="$(python -c 'import secrets; print(secrets.token_hex(32))')"
export TENIR_MODE="SHADOW_PASSIVE"   # used only on an empty ledger; on restart the last recorded entry's mode wins
export TENIR_POLICY_PROFILE="default"
export LEDGER_PATH="$PWD/ledger/tenir_ledger.jsonl"
export PYTHONPATH="r5_hardened/IRON_OMEGA_R5${PYTHONPATH:+:$PYTHONPATH}"
mkdir -p ledger
uvicorn r5_hardened.IRON_OMEGA_R5.r5_server:app --host 127.0.0.1 --port 8000 --no-proxy-headers
```

Run one server process per ledger: do not pass `--workers`, and do not start a second server on the same `LEDGER_PATH`. The server locks `<LEDGER_PATH>.lock` while it runs, and a second process refuses to start with `Another process holds the ledger lock …`. A request body over 64 KiB gets `413`, before the token is checked.

Open http://127.0.0.1:8000/ . Paste `TENIR_API_TOKEN` into Bearer and `TENIR_OPERATOR_ID` into Operator, then press Apply (or Enter in one of the four connection fields). Leave API and WS empty to use this origin. Only Apply reads the connection fields: an edited field is neither sent nor used until the next Apply. A held Enter applies once. Emptying the Bearer field is the exception: it clears the token in use at once, closes the live stream and stops every automatic request, and the hint says `API token cleared. Paste it and press Apply.` The operator id and the two base URLs stay in `sessionStorage` for the tab. The API token does not: the page keeps it in memory only, and it must be pasted again after every reload. Do not let the browser's password manager save it, and do not put it in the URL (a parameter named `token` or `api_token`, in any letter case, blocks the session).

The page accepts any token that a browser can send in a header and that uvicorn's httptools parser accepts (httptools comes with `uvicorn[standard]`, which `.[r5]` and the Docker image install). Spaces inside the token and Latin-1 characters such as `é` work, over HTTP and over the live stream alike; leading and trailing whitespace is removed when Apply reads the field. The page refuses, before it sends anything, a token that contains a character above U+00FF (such as `€` or an emoji), which a browser cannot put in the `Authorization` header, or a control character other than tab (U+0000 to U+001F, or U+007F), which httptools answers with `400`. h11, the parser uvicorn uses when httptools is not installed, accepts most of these control characters (it refuses U+0000, U+000B and U+000C, besides CR and LF); the page refuses them all the same. A token made with `secrets.token_hex`, as above, has none of these.

The page sends requests that carry the token in two cases only. The first is when you press a button: Apply (one `GET /api/v1/state` and one WebSocket handshake), Adjudicate (`POST /api/v1/adjudicate`), Load entries (`GET /api/v1/ledger/recent`), Verify chain (`GET /api/v1/ledger/verify`), Request oath (`POST /api/v1/oath/sign`), and Submit transition (`POST /api/v1/transition`, then one `GET /api/v1/state` after a committed transition). Editing a field sends nothing. The second is every 5 seconds while the live stream opened by the last Apply is open (`GET /api/v1/state`). That stream is a TCP connection to the server that answered Apply, so another process that takes the port later cannot join it. If the stream closes after it was open, or the server does not answer a request, the page stops all automatic requests and asks you to press Apply. When the server closed the stream with code `1011` and the reason `Client did not keep up`, because the page fell behind it, the page says so; the server is running, and Apply reconnects. For any other close, uvicorn's own `1011` keepalive timeout included, the page shows the code and reason; check that the R5 server is running before you press Apply. After the server stops, any local process can take its port, and the page cannot tell it from the server: it is the same origin. Press Apply only once the R5 server is running again. Replies that arrive after that stop, after a new Apply, or after the Bearer field is emptied are not shown. Neither Apply nor emptying the Bearer field cancels a request already sent: if an adjudication was in flight, the server may have recorded it, and the page says `Reply ignored after the session changed (Apply or a cleared token); the server may have processed the request.` (or `No reply came before the session changed (Apply or a cleared token); the server may have processed the request.` when the request failed). Check the ledger (Load entries) before you submit it again. A refused WebSocket handshake (wrong token) is not retried, and nothing is polled without the stream.

The ceremony is a limited local demo. It checks that shared `TENIR_API_TOKEN` and the single configured `TENIR_OPERATOR_ID`. It does not prove an independent personal identity, and it is not an account system. `ENFORCE` on this server is the R5 process mode (`app.state.mode` in `r5_hardened/IRON_OMEGA_R5/r5_server.py`, advanced only after `ledger.append_control_transition`). That handler does not call `DualKernelGovernor`, the operation registry, or `tenir_governance.sdk`. A mode change here grants no admission, dispatch, budget, or attestation authority on the 5.7.x governance kernel.

An oath is fresh only when its timestamp carries an explicit offset (it is converted to UTC) and `now - signed_at` is between `-TENIR_OATH_FUTURE_SKEW_SECONDS` and `TENIR_OATH_MAX_AGE_SECONDS`, both edges included. The defaults are 30 seconds of future skew and 300 seconds of age. The timestamp is the server's own signing time, covered by the signature, so the window measures the delay between Request oath and Submit. A naive, unparseable or out-of-range timestamp is rejected with 403, and it is read only after the signature matches. A request without the field is refused by request validation (422). The nonce is recorded only after the HMAC and the freshness check both succeed, so a stale oath does not burn the nonce. `TENIR_OATH_MAX_AGE_SECONDS` must be a finite number greater than 0 and at most 3600. `TENIR_OATH_FUTURE_SKEW_SECONDS` must be a finite number greater than or equal to 0 and at most 300. Any other value refuses to start.

## Operator cockpit — manual checks

Run the server with the command above. Use a fresh ledger. Expected results below are what the page shows, not a certification of the kernel.

1. Open http://127.0.0.1:8000/ with the token field empty. The hint asks for the API token. The WebSocket label stays `token required`. Reload: the token field is still empty. The operator id may still be filled if you saved it earlier.
2. Paste a wrong bearer value and the real `TENIR_OPERATOR_ID`, then Apply. The hint shows `401`. No cockpit data is trusted from that call.
3. Paste the real token and operator id, then Apply. The hint shows `Connected · SHADOW_PASSIVE · loopback only`. The WebSocket label shows `127.0.0.1:8000/ws/vps` (or the port you chose).
4. Set API to `https://example.com` and Apply. The hint says the base must be localhost or 127.0.0.1. Clear API and Apply again. The hint returns to Connected.
5. Cockpit: press Adjudicate. A badge appears (`allow` at the default sliders), with `S=`, `REST`, and `SHADOW_PASSIVE`. The trajectory gains a point.
6. Forensics: Load entries, then Verify chain. One observation row appears. The chain badge says `Chain valid`.
7. Ceremony: set the operator id to `someone-else` in the session field, Apply, open Ceremony, Request oath. The red box shows `403` and says the operator id must match `TENIR_OPERATOR_ID`. Put the real operator id back and Apply.
8. Request oath as the configured operator. The oath text, signature, nonce, and timestamp fill in. Set the target to `ENFORCE` and Submit. The red box shows `409` (ENFORCE needs `SHADOW_CRITICAL` first).
9. Request a new oath, set the target to `SHADOW_CRITICAL`, Submit. The green box names `SHADOW_CRITICAL`. Request another oath, set the target to `ENFORCE`, Submit. The green box names `ENFORCE` and says this R5 mode does not grant authority on the 5.7.x governance kernel. Cockpit Adjudicate still returns a verdict, now under `ENFORCE`.
10. In the browser console, `buildRuntimeObject` is the normal path. A hand-built `fetch` of `/api/v1/adjudicate` with `{ "raw_input": "query the research project status" }` while the mode is `ENFORCE` returns `422` and names `runtime_object`. The page itself always sends a schema 1.2 object, so its Adjudicate button does not take that path.

Browser coverage of the same steps, including a ledger and WebSocket payload that contains `<script>` and `<img onerror>`, is `tests/test_operator_cockpit_browser.py`. Without `TENIR_REQUIRE_BROWSER` it uses `CHROME_PATH` or a system Chrome when one exists, and skips when none does. With `TENIR_REQUIRE_BROWSER=1` it uses the Chromium installed by Playwright unless `CHROME_PATH` names another binary. The pull-request job `Operator cockpit browser (Playwright + Chromium)` checks out the exact PR head, installs Playwright 1.65.2 and its Chromium, sets `TENIR_REQUIRE_BROWSER=1`, prints the browser version, and fails if any case is skipped or if fewer than nineteen cases ran; the version and the JUnit report are kept even when a case fails. The same job runs `tests/test_vps_page_frames_stay_text.py`, which serves `r5_websocket/vps_live/vps_r5_live.html` from a loopback port with a stub in place of its Three.js CDN scripts, connects it to a real R5 server, and checks that an `OPERATOR_NOTE` and a `case_id` that contain markup are shown as text. Screenshots go to `COCKPIT_ARTIFACT_DIR`, or to a new private folder created under the system temporary directory. One case maps `rebind.test` to 127.0.0.1 inside Chromium and checks that this name gets `400` for the page, `/health`, and the API, and no WebSocket. Two others stop the server under an open page, one with the live stream open and one after a refused token, put a listener on the same port, and check that the listener receives nothing. Another closes the page's live stream with code `1011` and the hub's reason, through Playwright's WebSocket route, and checks that the page says it fell behind, sends nothing more, and reconnects on Apply; it then closes the new stream with `1011` and a reason that contains markup, and checks that the page uses the generic text, writes the reason as text, and halts. Others check that one Apply sends one poll and one handshake, that a held Enter applies once, that emptying the Bearer field stops every request that carries the token and that a poll reply held past it does not bring back `Connected`, that a token with spaces and `é` connects while a token with `€` or a control character sends nothing, that a reply held across Apply or a cleared token is not shown but its adjudication stays in the ledger, and that the header has no horizontal overflow at 375 px. The API smoke test does not need a browser:

```sh
python -m pytest tests/test_operator_cockpit_smoke.py tests/test_operator_cockpit_browser.py tests/test_vps_page_frames_stay_text.py -q
```

The ledger is authoritative for the mode: after a restart the server resumes the mode of the last entry it recorded (the target of a transition, or the mode an adjudication was recorded under), including `SHADOW_OFF` or `ENFORCE`, and logs a warning when that differs from `TENIR_MODE`. `TENIR_MODE` applies only to an empty ledger. To start again from `SHADOW_PASSIVE`, sign a transition, or start on a new ledger and keep the old one as a record.

`TENIR_POLICY_PROFILE` defaults to `default`, which is `PolicyEngine.default()`. On kernel 5.7.6 the server accepts only `default` and `canonical`. The older names `um6p_shadow_v4` and `ocp_sovereign_pilot` are not factories in this package; any other name refuses to start.

`docker compose up -d --build` is the same server. Copy `.env.example` to `.env`, replace the three secrets, and keep the published port on `127.0.0.1`. The container listens on all of its own interfaces so Docker can publish that loopback port. Neo4j is optional; without it the graph features stay disabled and the cockpit still runs.

What the page does against kernel 5.7.6:

- Cockpit submits a canonical TENIR 2.0 schema 1.2 `runtime_object` built from the sliders. `SHADOW_PASSIVE` records it. `ENFORCE` rejects `raw_input` and accepts only that schema. `SHADOW_OFF` does not record the submission.
- Forensics calls `GET /api/v1/ledger/recent?n=100` and `GET /api/v1/ledger/verify`.
- Ceremony posts `{"operator_id": ...}` to `/api/v1/oath/sign` and submits the returned signature, nonce, and timestamp unchanged. The operator id must match `TENIR_OPERATOR_ID`. That pair is a shared local secret plus one configured id. It is not a personal identity. `ENFORCE` is legal only after a recorded `SHADOW_CRITICAL` transition; otherwise the server returns 409 and the page shows that reason. The resulting mode is local to this R5 process.
- The live stream uses the WebSocket subprotocol `bearer.b64url.<token>` because a browser cannot set `Authorization` on WebSocket. The server still compares the decoded value with `TENIR_API_TOKEN`. The page also offers `tenir.cockpit.v1`, and the server selects that name, so the token is not echoed in the handshake response. A client that offers only a `bearer.` protocol still gets it echoed.

Check the wiring without a browser:

```sh
python -m pytest tests/test_operator_cockpit_smoke.py -q
```

The smoke test covers `/health`, a 401 on `/api/v1/state` without a bearer token, a 200 on that route with the token, and the cockpit HTML being served by the API. It also exercises shadow adjudication, the ledger, the oath, the `ENFORCE` `raw_input` rejection, and the `Host` allowlist. It sets `TENIR_ALLOWED_HOSTS=testserver` because the test client sends that name. It needs FastAPI, httpx and the kernel package; Neo4j is not needed. The kernel suite does not need any of them.
