# Raft peer protocol v1 (`tenir-raft/1`)

**FM-20 is open.** This document describes the transport that replaces the one of PySyncObj in the 5.8 development line. The replacement is implemented and tested by its authors. It has not been reviewed independently, it has not been exercised between distinct machines, and nobody has decided to close FM-20. Until then the Raft backend refuses production, staging, the multi-host scope and every address other than loopback, in every version. [What is missing](#what-closing-fm-20-still-takes) is listed at the end.

Code: `tenir_governance/operations/raft_{codec,transport,link,store,engine,backend}.py`. The words "member" and "node" mean the same thing.

## What was replaced

PySyncObj 0.3.17 provides a consensus algorithm, and around it a network transport, a journal, a snapshot format and a command encoding. Everything around the algorithm uses `pickle`: whoever could write to a socket or a file of a member could run code in it. The only protection of the socket was one password shared by all members, which identifies none of them.

| Part | 5.6.0 to 5.7.x | 5.8 development line |
|---|---|---|
| Commands, frames, log, snapshots | `pickle` | JSON with a closed set of types, exact fields and limits (`raft_codec`) |
| Peer authentication | One password shared by the cluster | Mutual TLS 1.3, one key and one certificate per member (`raft_transport`) |
| Administration over the network | Status, membership, code version | None |
| Listening address | Every interface, whatever address was configured | The address of the member only |
| Log, term and vote | Pickled, not synchronized before an answer | Synchronized to disk before anything that depends on them is sent (`raft_store`) |
| Checks on what a member says | None | Rules applied before the engine sees a message (`raft_link`) |
| Consensus algorithm | PySyncObj | The same source, pinned by SHA-256 and run in a private copy of the module (`raft_engine`) |
| An error in the engine | Logged, then tried again forever | The member stops |

## Trust

The protocol protects a cluster against everybody who does not hold the key of one of its members. It does not protect the members against one another: Raft tolerates members that stop, not members that lie.

* The **authority** of the cluster decides who is a member. Whoever holds its key can become any member.
* Whoever holds the **key of one member** can submit any valid budget operation, disturb the cluster, and make its members diverge, until its certificate is revoked. A malformed or impossible message closes the connection, but a careful liar is not detected.
* **Everybody else** gets a TLS refusal. They can still make a member spend processor time on handshakes, and whoever opens a connection is shown the member's certificate, which names the cluster and the address. Keep the port reachable by the members only.

## Certificates

The identity of a member is the URI `tenir-raft://<cluster id>/<address>`, for example `tenir-raft://budget-eu/10.0.0.11:7000`. The address is the exact string that the configuration of every member uses for it. A member certificate must

* carry exactly one `tenir-raft` URI in its subject alternative names;
* be signed, directly or through an intermediate included after it in the certificate file, by an authority of the trust bundle, which holds self-signed authorities;
* not be an authority itself, and allow both `serverAuth` and `clientAuth` if it restricts its extended usage;
* satisfy the strict checks of OpenSSL (`X509_V_FLAG_X509_STRICT`).

Host names are not verified, because a name does not say to which cluster its owner belongs. The private key is not encrypted, and must not be readable by every user of the host.

With OpenSSL 3, for a member at `10.0.0.11:7000` of the cluster `budget-eu`:

```bash
# Once, on a machine that is not a member. authority.key never leaves it.
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -noenc -days 365 \
  -subj "/CN=budget-eu raft authority" \
  -addext "basicConstraints=critical,CA:TRUE,pathlen:0" \
  -addext "keyUsage=critical,keyCertSign,cRLSign" \
  -keyout authority.key -out authority.pem

# On the host of the member. node.key never leaves it.
(umask 077 && openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:P-256 -noenc \
  -subj "/CN=raft member" -keyout node.key -out node.csr)

# Back on the first machine, once it is certain where node.csr comes from.
cat > node.ext <<'END'
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature
extendedKeyUsage=serverAuth,clientAuth
subjectKeyIdentifier=hash
authorityKeyIdentifier=keyid
subjectAltName=URI:tenir-raft://budget-eu/10.0.0.11:7000
END
openssl x509 -req -in node.csr -days 30 -extfile node.ext \
  -CA authority.pem -CAkey authority.key -out node.pem
```

The member then gets `node.pem`, and `authority.pem` as its trust bundle:

```python
RaftConsensusBackend(
    "10.0.0.11:7000", ["10.0.0.12:7000", "10.0.0.13:7000"], store_dir="/var/lib/tenir/raft",
    credentials=RaftNodeCredentials(
        cluster_id="budget-eu", certificate_file="node.pem", private_key_file="node.key",
        trust_bundle_file="authority.pem", revoked_certificates_file="revoked.txt",
    ),
)
```

A member completes a handshake with itself before it starts or accepts new files, so a certificate that has expired, does not match its key or is not signed by its own trust bundle is reported at once.

### Replacing keys

`reload_credentials()` reads the files again, verifies them, then closes every connection and authenticates it again. If the files are not usable it raises, and the previous ones stay in use. Proceed one member at a time, and wait until `get_status()["authenticated_peers"]` is complete again.

* **A new key for a member**: replace `node.key` and `node.pem`, reload it.
* **A new authority**: put both authorities in the trust bundle of every member and reload each; give every member a certificate of the new authority and reload each; remove the old authority from every bundle and reload each.
* **A stolen key**: add the SHA-256 fingerprint of the certificate (`openssl x509 -in node.pem -noout -fingerprint -sha256`) to the revocation list of every *other* member, one per line, and reload each. A member is cut off from another one at the moment that other one reloads. Then give it a new key.

The revocation list covers member certificates. An authority is revoked by removing it from the trust bundles. A connection also ends when the certificate of the peer expires, which `get_status()["certificate_expires_at"]` announces for the member's own.

## Connections

Of two members, the one whose address string is greater opens the connection. Both sides must negotiate TLS 1.3 and the application protocol `tenir-raft/1`; there is no session resumption, so every connection proves its key. Each side then sends one greeting, which must agree with the certificate it has just presented.

| Limit | Value |
|---|---|
| Connection, handshake and greeting together | 5 s |
| Unauthenticated connections held at once | 64, the oldest is dropped first |
| Greeting | 4 KiB |
| Frame | 1 MiB, length checked before the content is read |
| Command | 16 KiB |
| Entries in one frame | 2 048, and about 256 KiB |
| Snapshot | 256 MiB, in parts of 64 KiB |
| Silence after which a member is given up | 3.5 s; a ping is sent after 1 s without traffic |
| Data waiting for a member that does not read | 16 MiB, then the connection is closed |

`get_status()["closed_connections"]` counts closed connections by reason: `tls`, `version`, `identity`, `revoked`, `direction`, `protocol`, `store`, `crowded`, `timeout`, `silent`, `expired`, `stalled`, `network`, `replaced`, `reloaded`, `stopped`, `error`. Anything unauthenticated is logged at most once per second.

### Frames

A frame is a 4-byte big-endian length and a JSON object. The object has a `type` and exactly the fields below. Floats, duplicate keys, integers beyond 2⁵³−1 and unknown types or fields are refused, and a refusal closes the connection.

| `type` | Fields | Sent by |
|---|---|---|
| `hello` | `cluster`, `node`, `peer`, `store`, `commands` | Both sides, once, first |
| `ping` | none | Any member |
| `vote_request` | `term`, `last_index`, `last_term` | A candidate |
| `vote_grant` | `term` | A voter |
| `append` | `term`, `commit`, `prev_index`, `prev_term`, `entries` | The leader |
| `append_reply` | `term`, `next`, `accepted` | A follower |
| `snapshot` | `term`, `index`, `index_term`, `size`, `data`, `first`, `last` | The leader |
| `snapshot_wait` | `term` | The leader, while the next part is not ready |
| `submit` | `request`, `command` | A follower, for one of its clients |
| `submit_accepted` | `request`, `index`, `term` | The leader |
| `submit_refused` | `request`, `code` | The leader, or a member that no longer leads |

### Commands

An entry of the log is the Raft no-op or one budget operation, `{"args": {…}, "op": …, "v": 1}`. The operations are `register_resource`, `reserve`, `commit`, `refund`, `release`, `reconcile_commit`, `reconcile_release` and `read_barrier`. Amounts are canonical decimal strings. A command has one valid encoding only: a member encodes again what it has decoded, and refuses any other spelling.

A command that a member does not know stops that member, because it could no longer hold the same state as the others. Hence the order of an upgrade:

1. install, on one member after the other, a version that applies command version *n*+1 and still submits version *n*;
2. once all the members run it, and not before, install a version that submits *n*+1.

The greeting lists the versions a member applies, and a member refuses the connection of one that does not apply its own. A change that an older member could misread needs a new protocol name.

## What a member checks

Beyond the shape of a message, `raft_link` checks it against the log and the term before the engine acts on it. The published engine trusts its transport completely, and these are the cases in which that would break a promise:

* entries that are already in the log do not cut what follows them;
* nothing that a member knows to be committed is replaced, by anybody;
* an acknowledgement or a vote counts once, for the term it was given in, and an acknowledgement only for entries that exist;
* a snapshot does not commit local entries that were never compared with those of the leader, and never takes back committed ones;
* two entries of the same index and term are the same entry, or the connection is closed.

## Durable state

A store directory belongs to one member of one cluster, and to one running process.

* `raft.log` holds the log, the term, the vote, the commit index and the store identity of every peer. Each record has a checksum, a sequence number and the length of the file that was known to be on disk.
* `raft.snapshot` holds the last snapshot, with its SHA-256. It is validated completely, including reserved + committed ≤ capacity, before it is adopted.

The log is synchronized before anything is sent, so what a member has told the others survives a power failure, provided that the disk keeps its promise when it is synchronized. An incomplete end, which nobody was told about, is dropped at the next start. Damage to anything older stops the member.

**A member that has lost its store cannot come back.** It has forgotten its votes and what it acknowledged; readmitting it could elect two leaders or lose operations. The others recognize the store by its identifier and refuse the member. The membership is fixed, so a lost member cannot be replaced either: the cluster goes on without it, as long as a majority remains.

The pickled files of 5.6.0 to 5.7.x are recognized by name and refused without being opened. There is no migration: start from an empty directory. A member of the 5.8 line cannot talk to an older one.

## What an answer means

* A result, whatever it says, is the one of the caller's own operation, applied in the same order on every member.
* `ERROR`, or `RaftUnavailable`, means that the outcome is **unknown**: the operation may have been applied, or may be applied later. Repeat a reservation with the same key, or call `reconcile()`.
* `get_state()` and `reconcile()` first obtain a place in the log for the read. They see everything that was acknowledged before they were called, on every member, and raise or answer `ERROR` if no majority confirms it within 5 seconds. A read therefore costs a round of consensus, a fraction of a second.

`get_status()["fault"]` tells why a member stopped, and `get_status()["snapshot_error"]` that the log can no longer be shortened.

Use IP literals as addresses. A name is resolved by the thread that runs the consensus, and a slow name server would delay it.

## Tests

| What | Where |
|---|---|
| Malformed, oversized and non-canonical messages | `tests/test_raft_codec.py` |
| Damaged, torn, foreign and pickled stores | `tests/test_raft_store.py` |
| Replayed, late, contradictory and impossible messages of members | `tests/test_raft_link.py` |
| Impersonation, replay, floods, expiry, rotation and revocation over real connections | `tests/test_raft_transport.py` |
| Isolation of the engine, fail-stop | `tests/test_raft_engine.py` |
| Whole clusters under simulated faults, reproducible by seed | `tests/test_raft_simulation.py`, `tests/raft_simulation.py` |
| Processes that are killed, frozen and restarted | `tests/test_raft_campaign.py` |
| The same in containers, with failures of the network between them | `tests/raft_campaign.py --containers` |

The simulation runs the real engine, rules, store and formats on a simulated clock, network and disk. It checks after every step that committed entries and results never differ, that every answer belongs to its command and takes its place after the earlier ones, that no promise is forgotten in a power failure, and that reserved + committed ≤ capacity. It does not cover the TLS transport, which only the other tests exercise.

```bash
python tests/raft_simulation.py --seeds 0:2000
python tests/raft_campaign.py --seconds 120
```

Results are not recorded here, because they are only valid for the commit they were obtained on.

## Known limitations

**A member that falls far behind may not rejoin, and meanwhile unsettles the leader.** The consensus engine has no pre-vote extension. A member that has fallen behind — for example one isolated during a long fault, which must receive a snapshot to catch up — will, if it times out before it has caught up, raise its term and stand for election. It cannot be elected, because its log is behind and the up-to-date-log rule makes the others refuse it; but its higher term makes the current leader step down for the time of a new election, and the member keeps timing out and repeating this, interrupted each time before it finishes catching up. The healthy majority keeps committing throughout, so the cluster stays available; the member that is behind, however, may never rejoin.

The deterministic simulation reproduces this at seed 2262: over the recovery window the two other members keep committing while the third stays at its old position and the term climbs without bound. **This is a liveness limitation, not a loss of safety.** Across the run no two members lead the same term, no committed entry differs between members, and reserved + committed ≤ capacity holds throughout; only the simulation's stricter expectation that *all three* members confirm a read once the faults are over is not met (`tests/test_raft_simulation.py::test_a_member_far_behind_may_not_rejoin_without_prevote`). The standard remedy is the pre-vote extension — a candidate first asks whether it could win, without raising its term. Adding it is a change to the consensus engine, so it is left to the independent review rather than made here.

## What closing FM-20 still takes

1. **An independent review** of the replacement transport, and of peer authentication and key rotation. The code above was written with the help of an AI system and reviewed by its authors only.
2. **A fault campaign on distinct machines**, independently reviewed. Containers on one machine share its kernel, its clock and its disk.
3. **A decision of the owner**, recorded with the two others in `FM20_CLOSURE` (`tenir_governance/deployment_safety.py`). No version number opens the multi-host scope.

Allowing Raft in production is a further, separate decision. Before it, operators would also need what this version lacks: replacing a lost member, and backing up and restoring the replicated state.
