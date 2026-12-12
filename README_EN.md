# Hospital IT Ticket & Channel Self-Healing Operations

> Pull tickets from corporate mail / WeCom / HIS channel alerts in → auto-classify and dispatch + channel auto-recovery → traceable across the audit pack, resumable with a single click.

## 1. Product Overview

A production-grade operations console for hospital IT (Information Technology / 信息科) teams. It ingests tickets through IMAP IDLE, HTTP POST `/intake`, and WeCom webhook with three-key deduplication; routes each ticket through a strict 6-state machine (`intake → classified → dispatched → acknowledged → resolved → archived`); concurrently runs a 5-state channel self-healing subsystem over real MLLP over TCP, HL7 v2, and FHIR R4 protocols. A FastAPI dashboard with three swim lanes pushes events through Server-Sent Events (SSE), weekly reports are drafted then sent only after an explicit `--confirm`, and an audit pack exports a hash-chained (`prev_hash`) record covering all state transitions, tool calls, LLM invocations, and channel changes for compliance review.

## 2. Core Capabilities

- **6-state ticket lifecycle**: `intake → classified → dispatched → acknowledged → resolved → archived`; illegal transitions throw `StateTransitionError` and write to `alerts` (no silent state corruption).
- **Multi-channel intake**: IMAP IDLE / HTTP POST `/intake` / WeCom bot webhook with triple-key deduplication `(source, message_id, intake_uuid)` so reconnects neither drop nor duplicate.
- **Multi-tool coordinator**: rule classifier (no LLM) + LLM semantic classification (falls back to rules when the model is unreachable) + vendor attribution + priority scoring + optional OCR + 30-day dedupe; enabled tools are governed by `config/tools.yaml`.
- **5-state channel self-healing**: `healthy / degraded / failed / resuming / recovered`; `ResumeDaemon` uses exponential backoff `60 → 120 → 300 s`, resuming from the persisted `last_ack_message_id`.
- **Real protocol layer**: MLLP over TCP (FS=0x0C / CR=0x0D, ACK=0x06 / NACK=0x15) + HL7 v2 (via `hl7apy`, including Z-segment parsing) + FHIR R4 (OAuth2 `client_credentials` with TTL token cache).
- **Single ModelGateway**: one OpenAI-compatible protocol entry point; unreachable / timeout / JSON-validation failure falls back to deterministic `config/tools.yaml::fallback`; full call metadata (`prompt_hash`, `latency`, `status`, `error_code`) is retained.
- **Three-lane dashboard with SSE**: open `http://<host>:<port>/` directly in a browser; 30-second sliding-window deduplication, no event lost on reconnect.
- **Draft-then-confirm email**: SMTP only writes drafts; the user must run an explicit `--confirm` to send; never auto-signs or auto-sends.
- **Hash-chained audit pack**: state transitions, tool calls, LLM traces, and channel changes are linked by `prev_hash`; any tampering is detectable.

## 3. Quick Start

### Install

```bash
cd hospital-it-ops
python -m venv .venv && . .venv/Scripts/activate   # Windows Git Bash
pip install -U pip
pip install -r requirements.txt
cp .env.example .env                                # at minimum set DB_PATH
```

### Run

```bash
# Terminal 1: launch dashboard (defaults to 127.0.0.1:8080; auto draft_mode if MODEL_API_KEY unset)
python -m itops dashboard
# Open http://127.0.0.1:8080/ in a browser
```

### Verify

```bash
# Tests + integration coverage (MLLP / HL7 / FHIR / SMTP draft / SSE / state machine / dedupe)
pytest -q
# CLI ticket injection (lands on the dashboard)
python -m itops ticket ingest --source cli --message-id "DEMO-001" \
    --subject "Outpatient cashier suspected stuck" --raw-text "Window 5 unresponsive at 10:30"
# Weekly report draft → confirm
python -m itops report weekly --draft       # writes var/weekly_draft.md
python -m itops report weekly --confirm     # sends via SMTP after human review
```

## 4. Repository Layout

```
hospital-it-ops/
├── README.md                  # full Chinese product doc (this file is its English summary)
├── pyproject.toml, requirements.txt
├── .env.example, .gitignore
├── config/                    # fields.yaml, channels.yaml, tools.yaml (SSOT)
├── itops/                     # main package
│   ├── common/                # config, db, log, pii, state_guard, hash_chain, llm_gateway
│   ├── ticket/                # ingest, adapters/, tools/, state_machine, store, weekly_report
│   ├── channel/               # mllp, hl7, fhir, failure, state_machine, resume, store
│   └── dashboard/             # FastAPI app, routes/, templates/, static/
├── tests/                     # state machine, idempotency, ingest, model gateway, SSE,
│                              # MLLP resume, FHIR auth, SMTP draft, weekly report,
│                              # audit export, end-to-end
├── docs/                      # concepts/, screenshots/, api.md, architecture.md, runbook.md
├── var/                       # runtime data (state.sqlite, intake/, queue/, drafts/)  [gitignored]
└── logs/                      # structured jsonl logs                                       [gitignored]
```

Full documentation: see [README.md](README.md) (Chinese).

---

## Follow Us

Scan the QR code to follow our official account for updates and community access:

![Follow Us](qrcode.jpg)