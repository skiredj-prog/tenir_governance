# IRON OMEGA R5 — Implementation Package
## TENIR 2C: Neuro-Symbolic Governance Platform

**Status:** R5 Implementation Complete  
**Date:** April 2026  
**Author:** A. Skiredj — TENIR Architecte-Stratège  

---

## What R5 Implements

| Component | V42CIron (MVP) | R5 (This Package) |
|:---|:---|:---|
| **NSL Parsing** | Regex keyword matching | Formal LALR(1) grammar + LLM fine-tuning pipeline |
| **State Storage** | In-memory Python lists | Neo4j graph database with full ontology |
| **VPS Engine** | Standalone browser simulation | Live WebSocket-driven Three.js 3D topography |
| **Cryptography** | UUID mock hashes | Merkle tree epochs + hash chain + KeyCeremony |

---

## File Map

```
R5_IRON_OMEGA/
├── r5_neuro_symbolic/
│   ├── grammar/
│   │   └── nsl_grammar.py          # LALR(1) NSL parser, AST, compiler
│   ├── training/
│   │   └── dataset_generator.py    # QLoRA training data + Axolotl config
│   └── inference/
│       └── nsl_inference.py        # Ollama wrapper + grammar fallback
│
├── r5_graph_ontology/
│   └── neo4j_graph.py              # Schema, Cypher library, async driver, seed
│
├── r5_websocket/
│   ├── hub/
│   │   └── ws_hub.py               # WebSocket hub, frame protocol, VPS coord mapping
│   └── vps_live/
│       └── vps_r5_live.html        # Three.js live VPS engine
│
├── r5_distributed_crypto/
│   └── merkle/
│       └── distributed_ledger.py   # Merkle tree, hash chain, peer consensus, KeyCeremony
│
├── r5_server.py                    # Unified FastAPI server (replaces api/server.py)
├── test_r5_all.py                  # R5 test suite (55 tests)
└── requirements_r5.txt
```

---

## Deployment

### 1. Prerequisites

```bash
# Neo4j (local or Docker), published on loopback only, with a generated password
export NEO4J_PASSWORD="$(python -c 'import secrets; print(secrets.token_hex(16))')"
docker run -d --name neo4j-tenir \
  -p 127.0.0.1:7474:7474 -p 127.0.0.1:7687:7687 \
  -e NEO4J_AUTH="neo4j/$NEO4J_PASSWORD" \
  neo4j:5.17

# Ollama (for LLM inference, optional)
curl -fsSL https://ollama.com/install.sh | sh
# Load the fine-tuned NSL model after training:
# ollama create tenir-nsl -f Modelfile
```

### 2. Install

```bash
# From the repository root. The repository package provides tenir_kernel and
# tenir_governance, which the server imports; requirements_r5.txt does not install it.
python -m pip install -e '.[r5,test]'
```

### 3. Environment

```bash
export NEO4J_URI=bolt://localhost:7687
export NEO4J_USER=neo4j
# NEO4J_PASSWORD comes from step 1 (same shell). To run without the graph, skip the
# Neo4j container of step 1 and run: unset NEO4J_PASSWORD
export NEO4J_DATABASE=tenir
export NEO4J_SEED=true          # Seed partner_a/partner_b ontology on first run
export OLLAMA_MODEL=grammar     # Use "grammar" until fine-tune is done
export LEDGER_PATH=ledger/tenir_ledger.jsonl
export OATH_SECRET="$(python -c 'import secrets; print(secrets.token_hex(32))')"
export TENIR_API_TOKEN="$(python -c 'import secrets; print(secrets.token_hex(32))')"
export TENIR_OPERATOR_ID=op-aziz
export PEER_NODES=              # Leave empty for single-node mode
```

### 4. Run

```bash
# From the repository root, in the shell of step 3. uvicorn imports r5_server
# and its packages from this directory.
cd r5_hardened/IRON_OMEGA_R5
uvicorn r5_server:app --host 127.0.0.1 --port 8000 --no-proxy-headers
```

Bind to loopback. The server answers only requests whose `Host` is `localhost`, `127.0.0.1` or `[::1]`, plus the names listed in `TENIR_ALLOWED_HOSTS`.
`--no-proxy-headers` stops uvicorn from taking the client address and scheme from `X-Forwarded-For` and `X-Forwarded-Proto`, which any local client can set: no proxy sits in front of this server.

### 5. Operator cockpit and VPS engine

Open `http://127.0.0.1:8000/` for the operator cockpit (see `docs/GETTING_STARTED.md`).
`r5_websocket/vps_live/vps_r5_live.html` opened from disk is refused: its `Origin` is not loopback, and `/ws/vps` needs the token subprotocol.

---

## API Reference

### `POST /api/v1/adjudicate`

Accepts **natural language or JSON**:

```bash
# Natural language (routed through NSL engine)
curl -X POST http://127.0.0.1:8000/api/v1/adjudicate \
  -H "Authorization: Bearer $TENIR_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"raw_input": "Accelerate the partner_b-H2-2026 R&D project urgently due to budget risk"}'

# Canonical TENIR 2.0 runtime_object (the only form ENFORCE accepts), run from the repository root
curl -X POST http://127.0.0.1:8000/api/v1/adjudicate \
  -H "Authorization: Bearer $TENIR_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d "{\"runtime_object\": $(cat tenir_kernel/examples/quickstart_runtime_object.json)}"
```

### `POST /api/v1/oath/sign`

```bash
curl -X POST http://127.0.0.1:8000/api/v1/oath/sign \
  -H "Authorization: Bearer $TENIR_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"operator_id": "op-aziz"}'
```

### `POST /api/v1/transition`

```bash
# Use the signature, nonce and timestamp from /api/v1/oath/sign, unchanged.
# ENFORCE is accepted only after a recorded SHADOW_CRITICAL transition.
curl -X POST http://127.0.0.1:8000/api/v1/transition \
  -H "Authorization: Bearer $TENIR_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "operator_id": "op-aziz",
    "target_mode": "SHADOW_CRITICAL",
    "oath_text": "J'\''assume la friction. Je préserve le TAU.",
    "oath_signature": "<from sign endpoint>",
    "nonce": "<from sign endpoint>",
    "timestamp": "<from sign endpoint>"
  }'
```

### `GET /api/v1/ledger/verify`

Returns chain integrity report.

### `GET /api/v1/ledger/proof/{entry_id}`

Returns Merkle inclusion proof for an entry in a sealed epoch.

### `WS ws://127.0.0.1:8000/ws/vps`

Live WebSocket stream. It needs the token, as `Authorization: Bearer` or as the subprotocol `bearer.b64url.<base64url token>`, and refuses a browser `Origin` that is not loopback.

---

## NSL Fine-Tuning Guide

### Generate Training Data

```bash
python -m r5_neuro_symbolic.training.dataset_generator
# Creates: r5_neuro_symbolic/training/data/nsl_train.jsonl
# Creates: r5_neuro_symbolic/training/data/axolotl_nsl_config.yaml
```

### Fine-Tune (GPU required, 24GB+ VRAM for 8B model)

```bash
pip install axolotl
accelerate launch -m axolotl.cli.train \
  r5_neuro_symbolic/training/data/axolotl_nsl_config.yaml
```

### Load into Ollama

```bash
# Create Modelfile
echo "FROM ./nsl_lora_model\nSYSTEM \"$(cat r5_neuro_symbolic/training/data/system_prompt.txt)\"" > Modelfile
ollama create tenir-nsl -f Modelfile

# Update env
export OLLAMA_MODEL=tenir-nsl:latest
```

### Without Fine-Tuning (Grammar-Only Mode)

Set `OLLAMA_MODEL=grammar`. The LALR(1) grammar parser handles all inputs
deterministically. No GPU, no Ollama, no network required.

---

## Distributed Multi-Node Deployment

```bash
# Before starting any node, provision TENIR_API_TOKEN from your secret manager.
# It must be at least 32 characters and the SAME shared peer credential on all
# nodes; do not generate a different token per node or commit it to source control.
# The examples assume the secret manager injects TENIR_API_TOKEN into each process.
#
# Node 1
# PEER_NODES must point to HTTPS endpoints backed by valid certificates.
# Peer validation traffic carries bearer credentials and therefore requires HTTPS
# with certificate verification. Terminate TLS at a trusted proxy or configure
# a TLS-enabled peer endpoint; the HTTP API examples above are local API examples,
# not valid PEER_NODES values.

# Each node binds 127.0.0.1:8000 and is reached only through its TLS endpoint
# (https://<node>:8443, a proxy on the same host that forwards to 127.0.0.1:8000).
# Never publish port 8000 itself: every request carries the shared bearer token,
# which plain HTTP sends across the network in clear.
# One server process per node and per ledger: a second process on the same
# LEDGER_PATH, such as a second uvicorn worker, refuses to start.
# Each node accepts only the Host names it knows: list the names peers use to call it.
# Without them, the epoch check gets 400 'Host not allowed' and is logged as an error.
# Multi-node stays restricted to development and test while FM-20 is open.
# --no-proxy-headers: the access log keeps the address that connected, not one a client claims.
# Run each node from r5_hardened/IRON_OMEGA_R5, as in step 4.
export TENIR_ALLOWED_HOSTS=node1
export PEER_NODES=https://node2:8443,https://node3:8443
uvicorn r5_server:app --host 127.0.0.1 --port 8000 --no-proxy-headers

# Node 2
export TENIR_ALLOWED_HOSTS=node2
export PEER_NODES=https://node1:8443,https://node3:8443
uvicorn r5_server:app --host 127.0.0.1 --port 8000 --no-proxy-headers

# Node 3
export TENIR_ALLOWED_HOSTS=node3
export PEER_NODES=https://node1:8443,https://node2:8443
uvicorn r5_server:app --host 127.0.0.1 --port 8000 --no-proxy-headers
```

When an epoch (100 entries) is sealed, all nodes automatically broadcast
the Merkle root to peers. A disagreement is logged as `CONSENSUS FAILURE`; it does not stop the node or block appends. A peer that refuses the request is logged as an error.

---

## Running Tests

```bash
# From r5_hardened/IRON_OMEGA_R5, as in step 4, after step 2.
# `python -m pytest` (not `pytest`) puts this directory on the import path.
python -m pytest test_r5_all.py -v
```

Expected: **55 tests passing**

---

## Architecture Decisions

### Why LALR(1) Grammar + LLM Dual Backend?

The grammar provides deterministic, auditable, zero-hallucination parsing.
The LLM (when fine-tuned) provides broader coverage of edge cases.
The system **always falls back to grammar** if the LLM output fails JSON validation.
This means governance decisions are **never blocked by LLM failure**.

### Why Merkle Epochs (not rolling)?

Epoch-based Merkle trees allow:
- O(1) append performance within an epoch
- O(log n) inclusion proofs after epoch sealing
- Efficient peer broadcast (one root per epoch, not per entry)
- Independent epoch verification without downloading full chain

### Why Neo4j for the Ontology?

The CP-Net structure (who governs whom) is a directed acyclic graph.
SQL is inefficient for multi-hop graph queries.
Neo4j GDS algorithms (centrality, fragility scoring) run natively on the same store.

### TAU Floor and SHADOW→ENFORCE

The KeyCeremony epoch-binds oath signatures.
After every 100 events (one epoch), the operator must re-sign.
This implements the Jubilee Cryptographic Protocol from the Genesis Artifact:
*"forces each generation to physically and morally re-sign the founding pact."*

---

*TENIR 2C — L'architecture est prête.*  
*"Le Kernel gouverne les agents ; l'Humain gouverne le Kernel."*
