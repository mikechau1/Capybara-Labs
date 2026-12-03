# Demo script (card M5-04)

A walkthrough anyone on the team can run: six scenes on the mock company, from a fresh reset.

- **Long version:** about 11 minutes, every scene.
- **Short version:** about 5 minutes, scenes 1, 2, 3 and 6, marked **(short)**.

Each scene says who is logged in, what to click, the exact question, what the audience should
see, one line to say, and what to do if it goes wrong.

Rehearsed on 2026-12-02, twice in a row from a fresh reset. The rehearsal made the same API
calls the pages make, with Sonnet planning and answering (docs/retrieval-check.md). All 15 checks
held in both runs. A question took 3.6 to 7.7 seconds, and the six scenes spent 42.5 and 43.0
seconds waiting on the model.

## Before the demo (15 minutes earlier)

### 1. Start the stack with the real model

The API image doesn't contain Claude Code yet (docs/llm-provider.md, "Not done yet"). So under
plain `docker compose up`, the stub model answers, and the demo makes no sense. Run the
database in Docker, and the API and the UI on the laptop:

```bash
docker compose up -d db
```

**The API**, from `api/`, in a venv with `pip install -e ".[dev,embeddings]"` (CPU torch first,
see docs/embeddings.md):

```bash
export AUTH_MODE=dev EMBEDDER=local LLM_PROVIDER=claude_code LLM_MODEL=sonnet
export DATABASE_URL=postgresql+psycopg://capybara_api:capybara_api@localhost:5432/capybara
export TICKETS_DATABASE_URL=postgresql+psycopg://tickets_reader:tickets_reader@localhost:5432/ticketing
uvicorn app.main:app --port 8000
```

**The UI**, from `ui/`, in its own venv:

```bash
AUTH_MODE=dev API_BASE_URL=http://localhost:8000 streamlit run app.py
```

Notes:
- **The model:** the laptop must be logged in to Claude Code (`claude` once, then `/login`). Close any interactive Claude Code session on the same login while the demo runs (docs/llm-provider.md).
- **Dev mode:** it lets you switch users from the sidebar's **Dev login** list in one click, which keeps the demo moving. To show single sign-on as well, open with one Keycloak login (README, "With single sign-on"), then switch to the dev-mode tab.
- **Check:** `curl localhost:8000/health` should say `{"status":"ok"}`. Once card M5-03 (#53) is in, `curl localhost:8000/ready` should say `"status":"ready"`: it also checks the database and Keycloak.

### 2. Reset to the starting state

Run this before every demo and dry run, from `api/` with the same environment. It takes about 6
seconds.

```bash
rm -f ../seed/docs/engineering/public/engineering-offsite.md   # scene 4's file, if left over
# The owner's login, for this command only: the API itself never gets it (card M3-07).
MIGRATION_DATABASE_URL=postgresql+psycopg://capybara:capybara@localhost:5432/capybara \
    python -m app.modules.sources.reset --drop capybara
python -m app.modules.sources.seed
python -m app.modules.sources.cli --all
```

Reset recreates the app's database, empty, at the latest migration. Grants and the audit log
can't be deleted row by row, by design. The API can stay running: it reconnects on its own.
Under Compose, the same steps are, from the repo root (`--build` picks up a reset tool newer
than your images):

```bash
rm -f seed/docs/engineering/public/engineering-offsite.md   # scene 4's file, if left over
docker compose run --rm --build migrate python -m app.modules.sources.reset --drop capybara
docker compose run --rm api python -m app.modules.sources.seed
docker compose run --rm api python -m app.modules.sources.cli --all
```

**On the machine with the live Discord server:** run `discord connect` for both Discord
sources after the seed, then ingest again (docs/discord-setup.md, step 6). Reset brings them
back reading the saved copy.

### 3. Open the browser

- One tab on `http://localhost:8501`, zoomed to 125%.
- Pick `eng.member` (Eli Park, Engineering member) in **Dev login**.
- Users and what they can read: docs/demo-users.md.

## The demo

### Scene 1: the same question under three logins (short; 2.5 min)

**Logins:** `eng.member`, then `fin.member`, then `app.admin`. **Page:** Ask.

**Question,** the same each time: `What's blocking the Q4 vendor payments?`

**What the audience sees:**
- **Eli (Engineering member):** the sources don't say what's blocking it. He sees only Finance's public items (an announcement, ticket FIN-1047). Below, **You don't have access to Finance discord** and **Finance tickets**, each with **Request access**.
- **Fiona (Finance member):** the whole story, with citations: the bank rejected the payment file format, Engineering's fix went live on November 20, all 37 invoices (412,800 dollars) cleared, and FIN-1042 is still open.
- **Ada (app admin):** the same partial answer and lock as Eli.

**Say:** "Same question, same model. What changes is what each person may read, and that is
checked in code before the model sees anything. The admin runs the system but gets no data from
that."

**If it goes wrong:** the planner may choose other kinds of source, and the lock may name other pools. That's fine: the point is the difference between Eli and Fiona.

### Scene 2: denied, request, approve, re-ask (short; 2.5 min)

1. **As `eng.member`, ask:** `What does Finance's Q4 vendor payments hold document say?`
   - **Expected:** the sources don't include it, plus **You don't have access to Finance docs**.
   - Naming "Finance's ... document" makes the planner name the department, so the notice shows reliably (docs/retrieval-check.md, "What this run says").
2. **Request access** → justification `I'm fixing the payments export and need Finance's side of the hold.` → **Send request**.
3. **Switch to `fin.owner`** (Olivia Grant):
   - **Access requests inbox (1)** → the request;
   - leave **Internal or below** and the end date (30 days from today) → **Approve**;
   - point at the sentence under it, which says exactly what becomes readable and until when.
4. **Switch back to `eng.member`, ask the same question again.**
   - **Expected:** the document's content: on hold since November 4, 37 invoices, 412,800 dollars, Northwind Hosting the largest at 96,500. One source: **Q4 vendor payments hold**.

**Say:** "Access is per pool, never per document. The owner decided, in two clicks, with an
expiry. The very next question uses it."

**If it goes wrong:** if no notice shows in step 1, ask `Show me Finance's Q4 vendor payments hold document.`

### Scene 3: revoke, and access disappears on the next question (short; 1 min)

1. **As `fin.owner`:** **Policies** → **Revoke a grant** → Eli's grant → **Revoke** → confirm.
2. **As `eng.member`, ask scene 2's question again.**
   - **Expected:** back to "the sources don't include it", and the Finance docs lock is back.

**Say:** "No cache, no waiting for a token to expire. The scope is worked out fresh for every
question."

### Scene 4: new content, Sync now, ask (1.5 min)

**Live Discord** (the machine with the bot token and the connected sources):
1. In the demo Discord server, start a thread in `#eng-general` (public) named `Engineering offsite`, with the message `January 21-22, 2027, at Seabright Hall in Santa Cruz. Organizer: Maya Chen.`
2. **As `eng.owner`** (Omar Haddad): **Sources** → `engineering-discord` → **Sync now**. Wait for the new item count and **ok**.

**No Discord token** (the fallback, rehearsed):
1. From the repo root: `cp docs/demo/engineering-offsite.md seed/docs/engineering/public/`.
2. **As `eng.owner`:** **Sources** → `engineering-docs` → **Sync now**. The item count goes from 9 to 10.

**Then, as `fin.member`, ask:** `When and where is the Engineering offsite?`
- **Expected:** January 21 and 22, 2027, Seabright Hall in Santa Cruz, organizer Maya Chen, cited from the new item.
- Fiona is also shown locks for Engineering's Discord and docs. That's right: she reads only Engineering's public items.

**Say:** "Nothing is indexed in real time. A schedule syncs every few minutes, and Sync now
does it on demand. Labels come from where the source is registered, never from the text."

### Scene 5: a counting question on tickets (45 s)

**As `fin.member`, ask:** `How many open tickets does Finance have?`

**Expected:** 3 open tickets (FIN-1042, FIN-1045, FIN-1047). It says the count covers only
public and internal tickets, the ones Fiona may read, and cites a **Ticket count** source.

**Say:** "Counts are computed by code from the ticket system, not guessed by the model. They
only count what the asker may read."

### Scene 6: the audit log as an admin and as an owner (short; 1.5 min)

1. **As `app.admin`:** **Audit log**.
   - Every question from the demo, one row each, with the columns **Searched**, **Denied** and **Cited**.
   - Also the access request, its approval, and the grant created and revoked.
   - Find scene 4's question: **Searched** includes Engineering's pools.
2. **As `fin.owner`:** **Audit log**.
   - The caption reads "Events that touched Finance, showing only Finance's part of each".
   - On scene 4's row, Engineering's pools are left out.

**Say:** "Every question leaves one append-only record. Owners oversee their own department;
only the admin sees everything."

## After the demo

- Run the reset again (section 2). Its first line removes the scene 4 file, if you ran its fallback.
- If you ran scene 4 on the live Discord server, delete the `Engineering offsite` thread there. The reset can't: after it, `discord connect` and ingest would bring the thread straight back, and the next demo's scene 4 would be answered before **Sync now**.

## Timings from the rehearsal

Model time only. Add about a minute of clicking and talking per scene.

| Scene | Questions | Model time, run 1 | Run 2 |
|---|---|---|---|
| 1 | 3 | 20.9 s | 17.7 s |
| 2 | 2 | 8.2 s | 9.8 s |
| 3 | 1 | 3.6 s | 5.0 s |
| 4 | 1, plus a sync | 5.9 s | 5.6 s |
| 5 | 1 | 3.9 s | 4.8 s |
| 6 | 0 | none | none |

Not rehearsed: scene 4's live Discord path, which needs the bot token and connected sources,
and a Keycloak login.

## Known limits worth knowing on stage

- **The planner sometimes searches too narrowly** (docs/retrieval-check.md, "Second run").
  - A question that doesn't name a department may show no lock.
  - A question may skip the docs that hold the answer.
  - The questions above were chosen and rehearsed with that in mind; stick to them.
- **Each question takes 4 to 8 seconds.** Talk while it thinks.
- **If the model is down,** the page says so, and with #53 (card M5-03) it adds a reference ID. Switch to the audit log scene and come back.
