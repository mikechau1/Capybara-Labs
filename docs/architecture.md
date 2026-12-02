# Architecture

## What we are building

A chatbot that answers questions from company data across departments, while each department
controls who can read its data. The demo company has two departments (Engineering, Finance) and
three kinds of source (docs, tickets, Discord). The demo walkthrough is in
[demo.md](demo.md).

## Components

```mermaid
flowchart LR
    browser([Browser])
    subgraph compose [docker compose]
        ui[ui<br/>Streamlit]
        api[api<br/>FastAPI]
        scheduler[scheduler<br/>ingestion every 5 min]
        migrate[migrate<br/>alembic upgrade head]
        idp[idp<br/>Keycloak, --profile sso]
        subgraph db [db: PostgreSQL + pgvector]
            appdb[(app database)]
            ticketing[(ticketing database<br/>the mock ticket system)]
        end
    end
    cli[Claude Code CLI<br/>plan and answer]
    discord[Discord API<br/>or its saved copy]
    docs[seed/docs folders]
    webhook[Discord webhook<br/>per department]

    browser --> ui
    browser -. single sign-on .-> idp
    ui -->|/api/v1, token, X-Request-ID| api
    api -->|signing keys| idp
    api -->|API login, row-level security| appdb
    api -->|read-only login: counts| ticketing
    api --> cli
    api -->|new access request| webhook
    api -->|Sync now| discord
    scheduler --> appdb
    scheduler --> discord
    scheduler --> docs
    scheduler --> ticketing
    migrate -->|owner login| appdb
```

| Service | What it does | Cards |
|---|---|---|
| `ui` | Streamlit pages. No logic and no database connection; it talks only to the API | M1-07, M3-08, M4-02, M4-03, M4-05, M4-10 |
| `api` | FastAPI, everything under `/api/v1`. All logic lives here | M1-03 and most cards |
| `db` | PostgreSQL with pgvector. The app's database holds everything, embeddings included. The mock ticketing system is a second database in the same server | M1-02, M4-07 |
| `idp` | Keycloak: single sign-on over OIDC. Users, departments and roles live here. Only with `--profile sso`; otherwise `AUTH_MODE=dev` | M1-05, M1-06 |
| `migrate` | Runs the migrations, then exits. The only service with the owner's login | M1-04, M3-07 |
| `scheduler` | The API's image, ingesting every registered source every `SYNC_INTERVAL_SECONDS` | M4-10 |

**The model:**
- The API calls Claude through the Claude Code CLI (`LLM_PROVIDER=claude_code`, docs/llm-provider.md), with no tools, no MCP servers and no settings of its own.
- `LLM_PROVIDER=stub` answers without a model, for tests and for a stack with no login.
- The API image doesn't contain the CLI yet, so a demo with the real model runs the API outside Docker (demo.md).

## API modules

Each module's `__init__.py` says what it owns and which cards built it.

| Module | Owns |
|---|---|
| `auth` | Token validation (or dev users), the current user and their department and role |
| `policies` | Grants, the scope (what a user may read), access requests |
| `sources` | Registered sources, the connectors (docs, Discord, tickets), ingestion and chunking, the scheduler, the seed and the demo reset |
| `retrieval` | The gateway, the only code that reads chunks, the ticket metrics, and the document viewer (one whole document, within the reader's scope; each view audited) |
| `llm` | The model interface, the Claude Code adapter, the stub, and the two prompts |
| `chat` | The question pipeline, the planner and answer steps, conversations |
| `audit` | The append-only audit log, and the API that reads it per department |
| `notify` | Telling a department's owners about a new access request (a Discord webhook) |

## Glossary

- **Sensitivity**: every item is `public`, `internal` or `restricted`.
- **Pool**: one combination of department + source type + sensitivity. Access is decided per pool, never per document.
- **Scope**: the set of pools a user may read, worked out fresh on every question.
- **Baseline**: access everyone gets without a grant. Public everywhere; internal in your own department; restricted in your own department if you are a manager or owner.
- **Grant**: a row created by a department owner that adds pools for a department + minimum role, or for one named user, until an expiry. Grants only add access; there are no deny rules. A grant is revoked, never deleted.
- **Roles**: member < manager < owner, plus a separate app-admin flag. App admins run the system but get no data access from that flag.
- **Canary**: a unique made-up string planted in non-public seed data so tests can detect leaks.

## How a question is answered (a fixed pipeline, in code)

The steps always run in this order; the model never chooses what runs next
(`chat/pipeline.py`).

```mermaid
sequenceDiagram
    participant UI as ui
    participant P as chat pipeline
    participant S as policies
    participant M as model (CLI)
    participant G as retrieval gateway
    participant DB as PostgreSQL

    UI->>P: POST /chat (question, conversation)
    P->>S: scope_for(user): baseline + grants, fresh each time
    P->>M: plan: the question and pool names, never content
    M-->>P: up to 3 sub-queries, maybe a ticket metric
    P->>P: denied = suggested pools the user can't read at internal
    P->>G: search each sub-query inside the scope
    G->>DB: vector search filtered by the scope, with app.scope_pools set
    DB-->>G: only chunks in the scope (row-level security)
    P->>DB: count tickets the user may read (if a metric was planned)
    P->>M: answer from these numbered sources only
    M-->>P: answer with [n] markers
    P->>P: check every citation against the sources sent
    P->>DB: audit event + conversation turn, one commit
    P-->>UI: answer, sources, denied pools, status
```

1. **Scope.** Baseline plus active grants, resolved per question, so a grant or revoke applies to the very next question.
2. **Plan (model call 1).** Up to three sub-queries, each naming a department and source type or "any", and optionally one predefined ticket metric. The planner sees pool names, never content. A follow-up question is planned together with the previous question (card M3-06).
3. **Denied pools.** Pools the plan suggests that the user can't read at the internal level. The decision is made from the plan and the scope, before any data is read. The page shows "You don't have access to X" with **Request access**.
4. **Retrieve.** The gateway searches only inside the scope and requires one. Under it, PostgreSQL's row-level security hides every chunk outside the pools the transaction declared (card ST-01, migration 0008): a second layer against a bug in our own code.
5. **Count.** A metric counts only tickets the user may read, in the ticketing database.
6. **Answer (model call 2).** Written only from the numbered sources. Code checks every citation. A marker for a source that wasn't sent is removed and logged, and only the sources cited are shown.
7. **Audit.** One append-only event per question, in the same commit as the conversation turn:
   - the question;
   - the pools searched, denied and used;
   - the chunks retrieved and cited;
   - the grants relied on.

   Owners see their department's part of each event; admins see all of it.

## Access requests

1. A user denied a pool presses **Request access** and says why.
2. The department's owners are notified (a Discord webhook, best effort).
3. An owner approves in the app: up to which label, until when. That creates a grant for that one user. Or the owner denies the request with a note.
4. The next question uses the new scope. An owner or an admin can revoke the grant on the Policies page; access ends on the next question.

Every step is an audit event.

## Ingestion

- **Each source is registered with a department and type.** Every item gets its sensitivity from the source or the channel, never from its text. Unknown means `restricted`.
- **Runs:** the scheduler runs ingestion every five minutes; **Sync now** on the Sources page runs one source at once. A per-source lock keeps the two from running the same source together.
- **Changes:** only changed items are re-embedded. A removed item takes its chunks with it.
- **Discord:** read over the REST API, or from a saved copy of the demo server (`seed/discord/`), so the demo needs no token (docs/discord-setup.md).

## Operations

- **Request IDs:** every request carries an `X-Request-ID`. It appears on every log line, in error replies, and on the audit event.
- **Readiness:** `/health` says the API is up. With #53 (card M5-03):
  - `/ready` also checks the database and Keycloak;
  - the UI sends a request ID and shows it as a reference under errors;
  - chat has a per-user rate limit;
  - CI scans for secrets.

  See docs/operations.md there.
- **Demo reset:** `python -m app.modules.sources.reset` recreates the app's database at the latest migration (demo.md). Grants and audit events can't be deleted row by row.

## Rules that must never be broken

- Only the `retrieval` module reads chunks, and it always requires a scope.
- The LLM has no tools and never sees text outside the user's scope.
- Department and sensitivity come from how a source is registered, never from content. Unknown sensitivity means `restricted`.
- The leakage tests must pass before anything merges.
