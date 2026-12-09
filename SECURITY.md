# Security Policy

## Supported Versions

| Version / Line                         | Supported | Notes |
|----------------------------------------|-----------|-------|
| 5.7.0 (published 2026-10-24) | Conditional | Single-host only, with verified production manifest and durable registry. Raft restricted to development/test loopback; FM-20 open. No C3 multi-host or external exactly-once guarantee. |
| 5.6.1 (published)                      | ✅        | Released 2026-10-20; Raft limited to declared development/test environments and loopback. |
| 5.6.0 (published GitHub release)       | ⚠️ Limited | Experimental PySyncObj transport; FM-20 open; not approved for production or physical multi-host. |
| 5.5.x (Agentic Governance Profile)     | ✅        | Prior published line; single-host operational guarantees only. |
| 5.4.x (Agentic Governance Profile)     | ✅        | Prior supported release line, including HOLD lifecycle and post-execution assessment. |
| 5.3.x (Agentic Governance Profile)     | ✅        | Supported prior line. Includes two-kernel composition, DurableOperationRegistry, and schema 1.2 conformance; it does not include the v5.4.x assessment layer. |
| 5.2.x (TENIR 2.0 kernel + R5 hardening)| ✅        | Still supported. |
| 5.1.x / 5.0.x (IRON OMEGA R5)          | ⚠️ Limited | Security fixes only; migrate to 5.2+ recommended. |
| Pre-R5 / 4.x and earlier               | ❌        | No longer supported. |

Only the latest patch release within a supported minor line receives security updates.

The following commands install the published v5.7.0 distribution. Installation does not imply production suitability; configure the required manifest, durable store, security controls and environment independently:

```bash
pip install "tenir-governance==5.7.0"
# or with extras
pip install "tenir-governance[api]==5.7.0"
pip install "tenir-governance[r5]==5.7.0"
```

### FM-20: Raft execution boundary (v5.6.1 and v5.7.0)

PySyncObj uses pickle command serialization and has not been approved for
production or physical multi-host use. The 5.6.1 released backend and the 5.7.0 source line require an
explicit `TENIR_ENV=test` or `TENIR_ENV=development` and all node endpoints
on loopback (`localhost`, `127.0.0.0/8`, or `::1`). Missing/production/staging
environment declarations, multi-host scope, wildcard bindings and remote peer
addresses are rejected by the backend constructor before network startup.
Loopback restrictions do not establish transport security against malicious
co-resident processes or a compromised host. FM-20 remains OPEN.

## Reporting a Vulnerability

**Do not open public GitHub issues for unpatched vulnerabilities.**

Preferred channels (in order):

1. GitHub Security Advisories (confidential) — open a private advisory against the repository.
2. Direct contact with maintainers (see `CITATION.cff` / `pyproject.toml`).
3. If the above are unavailable, email the primary maintainer with the subject line `[SECURITY]`.

Please include:

- Affected version(s) and component(s) (kernel, composition layer, membrane, registry, R5 HTTP surface, PyPI package metadata, etc.)
- Clear reproduction steps or proof-of-concept (if safe to share)
- Impact assessment (confidentiality, integrity, availability, or governance bypass)
- Whether the issue is already being exploited
- How the package was obtained (PyPI, GitHub source, wheel hash, etc.)

We will acknowledge receipt within 5 business days and aim to provide an initial assessment within 14 days. Coordinated disclosure is preferred; we request a reasonable embargo period (typically 30–90 days) depending on severity and complexity.

## Threat Model Overview

TENIR-Gov is an **execution-control plane** that sits between agent decision-making and consequential action. It enforces deterministic, fail-closed admissibility decisions and produces tamper-evident records.

### In Scope

- Runtime adjudication (scoring kernel + transition membrane)
- Fail-closed composition of continuous risk signals and discrete invariants
- Local durability of operation state (idempotency key claim, dispatch state machine)
- Integrity of the local hash-chained / Merkle decision ledger
- Correct enforcement of mandatory invariants
- Schema conformance and disclosure metadata
- Integrity of the published PyPI artifacts (sdist / wheel) corresponding to a signed Git tag

### Out of Scope (Explicit Non-Guarantees)

TENIR-Gov does **not** provide, and must not be relied upon as, the sole source of:

- Network-level protection (TLS termination, mTLS, firewalling, DDoS mitigation)
- Identity & Access Management (per-principal authentication, fine-grained authorization, credential rotation)
- Distributed consensus or multi-host durability
- Exactly-once delivery of external side-effects (depends on the downstream provider's idempotency support)
- Protection against a fully compromised host, privileged administrator, or supply-chain attack on the runtime or the Python packaging ecosystem itself
- Content moderation, prompt injection defense, or model-level safety
- Compliance certification (SOC 2, ISO 27001, EU AI Act conformity assessment, etc.)

Deployments **must** place TENIR-Gov behind infrastructure that supplies the missing controls.

## PyPI / Supply-Chain Considerations

Because the package is distributed via PyPI, the following additional controls and limitations apply:

### Trusted Installation Practices

- Always pin the exact version in production requirements or lock files.
- Prefer installing from a verified wheel or sdist whose hash matches the release artifacts published on GitHub (when available).
- Use a private package index, Artifactory, or `pip` with `--require-hashes` / `uv` lockfiles for high-assurance environments.
- Verify the package name is exactly `tenir-governance` (hyphen) to avoid typosquatting.
- Review the project metadata on PyPI (homepage, repository, DOI, maintainer) before first use.

### What the Project Does and Does Not Guarantee on PyPI

| Property                              | Status / Scope                                      |
|---------------------------------------|-----------------------------------------------------|
| Source code matches a Git tag         | Intended; verify via GitHub release assets          |
| Wheel / sdist integrity               | Relies on PyPI + TLS; project may publish hashes    |
| Reproducible builds                   | Not formally claimed; best-effort from tagged source|
| Automated Trusted Publishing          | Recommended for maintainers (GitHub Actions → PyPI) |
| Signature / attestations (Sigstore)   | Not currently claimed; may be added in future       |
| Protection against PyPI account compromise | Out of scope for the library itself             |

Maintainers should enable **Trusted Publishing** (OIDC) from GitHub Actions to PyPI so that releases do not require long-lived API tokens.

### Optional Extras and Dependency Surface

- Core package depends only on `jsonschema`.
- `[api]` and `[r5]` extras pull in FastAPI, Pydantic, uvicorn, Neo4j driver, etc.
- Treat optional extras as part of the attack surface: pin them and monitor advisories for those transitive dependencies.

## Component-Specific Boundaries

### Dual-Kernel Composition (v5.3.0+)

- Both kernels always execute. Exceptions or missing data produce `HOLD`, never `PASS`.
- Mandatory membrane invariants cannot be skipped by a healthy scoring result.
- Decision lattice is fail-closed by construction.
- Guarantee scope is **local** (single process / single host).

### DurableOperationRegistry

- Idempotency key is claimed **before** any kernel evaluation.
- State machine: `CREATED → HOLD → RESERVED → DISPATCHING → CONFIRMED | FAILED | UNKNOWN | ESCALATED`.
- Atomic claim of the `DISPATCHING` transition (at-most-once on a single host).
- Durability model: file-backed store with atomic rename + directory fsync + `fcntl.flock`.
- **Limitations**:
  - Single-host only. `fcntl.flock` does not coordinate across hosts.
  - No write-ahead log. A crash during persistence can lose the most recent in-memory transition (recovery path via `resume_existing()` exists).
  - Budget coordinator remains in-process (`threading.Lock`). Cross-process budget safety is not provided by the registry alone.
  - **In-memory default (operation registry)**: If `store_path` is not provided, the registry is in-memory only. Idempotency claims are lost on restart. Use `require_persistence=True` or pass `store_path` in production.

### Local Ledger (Hash Chain / Merkle)

- Provides **tamper evidence**, not resistance against a compromised host or administrator.
- Neo4j (when used) is a projection only; it is never the authoritative transition ledger.
- External anchoring, peer replication, or consensus are out of scope.

### R5 HTTP / API Surface

- Requires `TENIR_API_TOKEN`, `OATH_SECRET`, and `TENIR_OPERATOR_ID` at startup. On the hardened server, a `TENIR_API_TOKEN`, `OATH_SECRET` or `NEO4J_PASSWORD` that still holds the `.env.example` placeholder refuses to start; an empty `NEO4J_PASSWORD` runs without the graph when the server is started directly (`docker compose` refuses an empty one, even without the graph profile). The `neo4j` service of `docker-compose.yml` (profile `graph`) has no such check: it starts with any `NEO4J_PASSWORD` that Neo4j accepts (8 characters or more, according to the Neo4j image documentation; not run here), the placeholder included, published on `127.0.0.1`. Only the R5 server refuses the placeholder.
- API token is a shared bearer credential, not per-user IAM.
- Mode transitions are operator- and oath-bound, ordered through `SHADOW_CRITICAL` before `ENFORCE`, and recorded in the local ledger before the live mode changes. The oath does not bind the target mode, and it adds no factor beyond the shared token and the configured operator id.
- A hardened-server oath is also time-bound. `KeyCeremony.verify_oath` accepts it only when the signature matches, the signed timestamp carries an explicit offset (converted to UTC), and its age is within `TENIR_OATH_MAX_AGE_SECONDS` (default 300, inclusive, at most 3600) and not further in the future than `TENIR_OATH_FUTURE_SKEW_SECONDS` (default 30, inclusive, at most 300). The nonce is stored only after the HMAC and that window both succeed. This does not change who may transition, or what `ENFORCE` authorizes: the mode remains the R5 process flag.
- On the hardened server, every HTTP request and WebSocket handshake must carry exactly one `Host` naming `localhost`, `127.0.0.1`, or `[::1]`, or a name listed in `TENIR_ALLOWED_HOSTS`; otherwise the server answers `400` (HTTP) or refuses the handshake (WebSocket) before any route. This is a defence against DNS rebinding, in addition to the token. It does not authenticate the client. The check reads the `Host` header only: with uvicorn's httptools parser, an absolute-form target (`GET http://other.name/ HTTP/1.1`) with a loopback `Host` is routed by its path, because the ASGI scope carries the same path, raw path and headers as for `GET /`. A browser cannot send that with a loopback `Host`, so it gives nothing beyond a direct loopback client. The legacy wired server (`r5_wired/`) has neither this check, nor the WebSocket `Origin` check, nor the oath window.
- `TENIR_CORS_ORIGINS` on the hardened server accepts only loopback origins written as a browser sends them (`http://` or `https://`, then `localhost`, `127.0.0.1` or `[::1]`, an optional port); a wildcard, another name or a malformed entry refuses to start. Empty, the default, gives no cross-origin page CORS access to the HTTP API. `/ws/vps` does not use CORS: it accepts a handshake that carries the token from any loopback `Origin` (or none), whatever `TENIR_CORS_ORIGINS` holds.
- A `/ws/vps` client whose socket buffers are full and that has not taken a broadcast frame within 2 seconds, or whose send fails, is dropped: it gets no further broadcast, nothing it sends is handled (its `PING` gets no `PONG`, its `OPERATOR_NOTE` reaches no one), and the hub closes it with code `1011`, a close the client receives once it reads again. The 2 seconds start only once its buffers are full. A request that broadcasts while it is still in the hub (an adjudication, a transition or an operator note) waits 2 seconds for it, counted from that request's own send: the first broadcasting request after that, and any that started broadcasting during those 2 seconds. Requests that broadcast after it is dropped and other clients are not delayed by it, and new clients connect at once. On uvicorn 0.55's default WebSocket implementation (websockets-sansio), a dropped client that never reads again keeps its connection until it closes it or the connection is lost, and a server shutdown waits for that connection; with `--ws websockets`, the server closes it about 30 seconds after the drop.
- On the hardened server, a request body over 64 KiB gets `413` before any route and before the bearer check; a `/ws/vps` message over 4,096 characters closes its client with `1009`, and a connection that sends more than 10 messages at once or 2 a second after that is closed with `1008`; `OPERATOR_NOTE` broadcasts share one budget for the whole hub (10 at once, 2 a second). uvicorn still reads a WebSocket message whole (up to 16 MiB by default) before the hub sees it. Request headers are not bounded with uvicorn's default httptools parser (with `--http h11`, uvicorn refuses a header block once more than 16 KiB of it is buffered unfinished, not a larger block that arrives in one read). Nothing bounds the number of concurrent requests or connections; uvicorn's `--limit-concurrency` lets WebSocket handshakes through but counts open sockets, so a token holder's sockets can make HTTP requests get `503`. The note budget is first come, first served: one token holder can use all of it.
- Run one hardened server process per ledger. The server holds an exclusive lock on `<LEDGER_PATH>.lock` (named after the ledger's real path, symlinks resolved) while it runs and refuses to start when another process holds it, so a second worker from `--workers` above 1, or a second server on the same `LEDGER_PATH`, does not start (uvicorn 0.56 then stops the whole server after a few seconds). Used nonces and the mode are kept per process: two processes on one ledger would each accept the same oath once and fork the hash chain. The lock covers one host and one local file system, and a hard link to the ledger file names another lock.
- Do not expose the R5 port in plain HTTP. The bearer token is sent with every request; a node reached over a network must sit behind TLS (the multi-node example in `README_R5.md` binds each node to `127.0.0.1` behind its TLS endpoint).
- Run uvicorn with `--no-proxy-headers`, as `docker-compose.yml` and `README_R5.md` do. With uvicorn's default, any local client can set the logged client address and the scheme with `X-Forwarded-For` and `X-Forwarded-Proto`.
- The cockpit page cannot tell the R5 server from another local process that takes the same port after the server stops: both are the same origin. It polls with the token only while the live stream opened by the last Apply is open, and stops every automatic request when that stream closes or a request gets no answer, so only a request already in flight can reach such a process. Only Apply (or a fresh Enter in a connection field; a repeated keydown does not count) starts a session, so one Apply sends the token in one poll and one WebSocket handshake; an edited field is not used before Apply. Emptying the Bearer field clears the token in use at once and stops every automatic request. Neither Apply nor emptying the Bearer field cancels a request already sent, so an adjudication in flight across either is still recorded. The token stays a shared secret on one host. The server binds 127.0.0.1; on a host where `localhost` resolves to `::1`, open the page at `http://127.0.0.1:<port>/`.
- The VPS live page (`r5_hardened/IRON_OMEGA_R5/r5_websocket/vps_live/vps_r5_live.html`) writes WebSocket frame fields as text, so text that a token holder puts in an `OPERATOR_NOTE` or a `case_id` cannot run script in it. Its token handling is not hardened: the token is kept in `localStorage` and requested with `prompt()`, and it is sent as a raw `bearer.<token>` subprotocol to `ws://localhost:8000`. The NSL console also tries `http://localhost:8000` with the token; the browser sends that request only if `TENIR_CORS_ORIGINS` lists the page's origin (by default it refuses the preflight). The page has no CSP, and its mode badge shows `ENFORCE` for every mode other than the literal `SHADOW`, so `SHADOW_PASSIVE` appears as `ENFORCE`. Serve it only from a loopback origin, and remove `tenir_api_token` from that origin's storage after use. The copy under `r5_wired/` still renders frames with `innerHTML`, and the `r5_wired/README_R5.md` deployment step still publishes Neo4j on all interfaces with the password `tenir_password`.
- Known limits of the hardened R5 server, not fixed: request bodies are read before the bearer check (at most 64 KiB each); the ledger append does not `fsync`, so a machine stop right after an append can lose it; the oath nonce is marked used before the ledger append, so a failed append followed by a restart accepts the same oath again inside its window; a transition entry does not store the oath timestamp; `OPERATOR_NOTE` carries an unverified, client-declared operator id; the Docker image pins FastAPI 0.111 and uvicorn 0.29 (Starlette 0.37), on which the hardened server and its suites were not run; Gate 3, which runs the R5 suites, pins its actions by commit with a read-only token, but the other CI gates keep tag-pinned actions and the default token permissions.
- Docker bindings default to localhost. Production deployments must not expose the service directly to untrusted networks.
- Legacy R5 "wired" mode can accept `ENFORCE` transitions; treat it with the same operator, oath, and network controls as the hardened surface.

## Cryptographic & Integrity Properties

| Property                        | Mechanism                              | Scope / Limitation                          |
|---------------------------------|----------------------------------------|---------------------------------------------|
| Decision integrity              | SHA-256 hash chain / Merkle structure  | Local evidence only                         |
| Operation durability            | Atomic rename + fsync + file lock      | Single host                                 |
| Fail-closed composition         | Explicit lattice + exception handling  | Local                                       |
| Mandatory invariant enforcement | TransitionMembrane (I3–I9 family)      | Local                                       |
| Schema & disclosure integrity   | `conform_to_schema()` + ProfileDisclosure | Prevents authority over-claim             |
| Package distribution integrity  | PyPI + TLS (+ optional hashes)         | Depends on packaging ecosystem              |

No claim is made of resistance to a privileged attacker who can modify process memory, the filesystem, or the underlying OS.

## Deployment Recommendations

1. **Pin versions** — Always install a specific release from PyPI (`tenir-governance==5.7.0`).
2. **Network isolation** — Bind to localhost or a private interface; terminate TLS at a reverse proxy.
3. **Secrets management** — Inject tokens and secrets via a secrets manager; never hard-code.
4. **Least privilege** — Run under a dedicated low-privilege user; restrict filesystem permissions on ledger and registry store.
5. **Monitoring** — Alert on unexpected `HARD_VETO`/`HOLD` rates, ledger verification failures, and registry recovery events.
6. **Backup & recovery** — Regularly back up the ledger and registry store. Test the `resume_existing()` / `recover()` paths.
7. **Multi-host** — Replace the file-backed registry and in-process budget coordinator with a transactional store that provides cross-host atomicity.
8. **Supply-chain hygiene** — Use lock files / hash pinning, monitor advisories for core and optional dependencies, prefer Trusted Publishing for releases.

## Historical Guarantee Boundary Summary (v5.5.0)

This table describes prior file-backed/in-process behavior, not every v5.7.0 backend. The v5.7.0 SQLite WAL budget backend has separately scoped local atomicity; the operation registry still requires durable configuration. Do not transfer either backend's guarantees to the other or to multiple hosts.

| Guarantee                                      | Level                                      |
|------------------------------------------------|--------------------------------------------|
| At-most-once dispatch through the governance gate | Local (in-process / single-host)        |
| Fail-closed composition                        | Local                                      |
| Mandatory invariants not skippable             | Local                                      |
| Atomic budget reservations                     | Local (`threading.Lock`)                   |
| Cross-process serialization (single host)      | Local (`fcntl.flock`)                      |
| Cross-host budget / idempotency coordination   | Requires distributed infrastructure        |
| Exactly-once external effects                  | Depends on downstream provider             |
| Integrity of PyPI artifacts                    | Relies on packaging ecosystem + verification practices |

## Contact & Updates

This policy is versioned with the project. Significant changes to the threat model, guarantee boundaries, or distribution practices will be noted in the CHANGELOG and, where appropriate, announced via a security advisory.

For non-security questions, open a regular issue or discussion.
