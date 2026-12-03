# Capybara Labs

CMPE 272 project: a chatbot that answers questions from company data across departments, while each department controls who can read its data.

- Project abstract: [docs/project-abstract.md](docs/project-abstract.md)
- Design: [docs/architecture.md](docs/architecture.md)
- Demo script: [docs/demo.md](docs/demo.md)
- How we work: [CONTRIBUTING.md](CONTRIBUTING.md)
- Course rubric: [docs/course-rubric.md](docs/course-rubric.md)
- Test cases and results, with screenshots: [docs/test-results.md](docs/test-results.md)
- Tasks: [project board](https://github.com/users/mikechau1/projects/2)

## Run it

Commands are given for **Windows (PowerShell)** and **macOS / Linux (bash)**. Run them from the repo root unless a step says otherwise.

### With Docker

Needs Docker Desktop running (on Linux, Docker Engine with the Compose plugin also works).

Windows (PowerShell):

```powershell
Copy-Item .env.example .env
docker compose up --build
```

macOS / Linux (bash):

```bash
cp .env.example .env
docker compose up --build
```

- UI: http://localhost:8501 (pick a demo user from the sidebar dropdown)
- API docs: http://localhost:8000/docs
- Stop with Ctrl+C, or `docker compose down`. Next time, `docker compose up` is enough; add `--build` again after changing a Dockerfile or a `pyproject.toml`, or after pulling a new database migration.

Database migrations apply automatically on `up` (the short-lived `migrate` service). Migrations are built into the image, so after pulling a teammate's migration use `docker compose up --build`. See [api/migrations/README.md](api/migrations/README.md) to add one.

#### With single sign-on (Keycloak)

Dev mode is enough for most cards. To log in through Keycloak instead:

1. In `.env`, set `AUTH_MODE=oidc`.
2. Copy `ui/.streamlit/secrets.toml.example` to `ui/.streamlit/secrets.toml` and replace `cookie_secret` as its comments say.
3. `docker compose --profile sso up --build`, then open http://localhost:8501 and log in as a [demo user](docs/demo-users.md) (password `capybara`).

Keycloak's admin console is on http://localhost:8080. A session lasts 30 minutes; after that the UI asks you to log in again. If Safari shows Keycloak's "Cookie not found" page, use Chrome or Firefox: Keycloak's cookies need a browser that treats `http://localhost` as secure. Set `AUTH_MODE=dev` again to go back.

### Without Docker

Needs Python 3.12. Use one terminal per service.

Windows (PowerShell):

```powershell
cd api
py -3.12 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
$env:AUTH_MODE="dev"; $env:EMBEDDER="fake"; uvicorn app.main:app --reload
```

```powershell
cd ui
py -3.12 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
$env:AUTH_MODE="dev"; streamlit run app.py
```

If PowerShell says running scripts is disabled, run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once, then activate again.

macOS / Linux (bash):

```bash
cd api
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
AUTH_MODE=dev EMBEDDER=fake uvicorn app.main:app --reload
```

```bash
cd ui
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
AUTH_MODE=dev streamlit run app.py
```

### Loading company data

With the stack running, register the demo company's sources (card M2-06), then ingest them (cards M2-04, M2-05, M4-07, M4-09):

```bash
docker compose run --rm api python -m app.modules.sources.seed
docker compose run --rm api python -m app.modules.sources.cli --all
```

To return the demo to its starting state first (card M5-04), run the reset before those two
commands:

```bash
rm -f seed/docs/engineering/public/engineering-offsite.md   # the demo's scene 4 file, if left over
docker compose run --rm --build migrate python -m app.modules.sources.reset --drop capybara
```

It drops the app's database and creates it again, empty, at the latest migration:
conversations, grants, access requests and the audit log all go. Grants and audit events can't
be deleted row by row, by design. It runs only as the database owner, which only the `migrate`
service has, and only when `--drop` names the database. The ticketing database and Keycloak
are left alone. See [docs/demo.md](docs/demo.md).

- Ingestion reads every registered source and fills the search tables. The seed docs come from `seed/docs/`, which Compose mounts into the API container.
- The demo's Discord sources replay a saved copy of the demo server (`seed/discord/`), so no bot token is needed. To connect a live server, see [docs/discord-setup.md](docs/discord-setup.md).
- The tickets sources read a mock ticketing system, a database of its own that the `db` service creates from `seed/tickets/` on a new volume. On an older volume, add it once with `docker compose up -d db`, then `docker compose exec db sh /docker-entrypoint-initdb.d/02-ticketing.sh`. See [seed/tickets/README.md](seed/tickets/README.md).
- `--source finance-docs` runs one source; `--full` ignores the stored cursor and fetches everything again.
- It prints one line per source and exits 1 if any failed. Running it again reads only files that changed.
- After that you don't need to run it yourself. The `scheduler` service runs the same thing every five minutes (`SYNC_INTERVAL_SECONDS` in `.env`). One failing source doesn't stop the others.
- The **Sources** page shows each source's item count, last sync and last error, for department owners (their own department) and app admins (everything). **Sync now** brings one source up to date straight away. A source is never synced twice at the same time, whether by the scheduler or by Sync now.

Without Docker, run the same commands from `api/` with your virtual environment active. Set `DATABASE_URL` to `postgresql+psycopg://capybara:capybara@localhost:5432/capybara`, and `EMBEDDER=fake` unless you installed the `embeddings` extra.

### Checks

Lint from the repo root, with a virtual environment from above activated. Then run `pytest` inside `api/` and `ui/`.

Windows (PowerShell):

```powershell
ruff check .
ruff format --check .
```

macOS / Linux (bash):

```bash
ruff check . && ruff format --check .
```

## Where your card goes

### API (`api/app/`)

| Path | What | Cards |
|---|---|---|
| `main.py`, `config.py` | App factory, settings | M1-03 |
| `shared/types.py` | Roles, sensitivity, pools, the user type | shared |
| `shared/embeddings.py` | Text to vectors | M2-03 |
| `shared/readiness.py` | `GET /ready`: database and Keycloak ([docs/operations.md](docs/operations.md)) | M5-03 |
| `modules/auth/` | Token validation, demo users, `/me` | M1-05, M1-06 |
| `modules/policies/scope.py` | Who may read which pools | M2-02 |
| `modules/policies/router.py` | Grants API; access requests API | M4-01; M4-04 |
| `modules/sources/connectors/` | `docs.py`, `tickets.py`, `discord.py` | M2-05, M4-07, M4-09 |
| `modules/sources/pipeline.py`, `chunking.py`, `cli.py` | Ingestion pipeline, chunking and command | M2-04 |
| `modules/sources/router.py` | Sources list, Sync now | M4-10 |
| `modules/sources/reset.py` | Returns the demo to its starting state | M5-04 |
| `modules/retrieval/gateway.py` | The only reader of chunks | M2-07 |
| `modules/retrieval/documents.py`, `router.py` | Document viewer: a whole cited document, only within the reader's scope (`GET /documents/{id}`) | #56 |
| `modules/llm/` | Model interface, stub, provider adapter | M3-01, M3-02 |
| `modules/llm/prompts.py` | What the model is sent to plan and to answer | M3-03, M3-04 |
| `modules/chat/planner.py` | Planner step: where to search, checked | M3-03 |
| `modules/chat/answering.py` | Answer step: checks every citation | M3-04 |
| `modules/chat/pipeline.py` | The fixed question pipeline | M3-03, M3-05 |
| `modules/chat/router.py` | `/chat`, conversations | M3-05, M3-06 |
| `modules/chat/rate_limit.py` | Questions per user per minute | M5-03 |
| `modules/audit/` | Audit writer; audit API | M3-07; M4-03 |
| `modules/notify/` | Discord webhook to department owners | M4-06 |
| `*/models.py` | Database tables (after M1-04) | M2-01 and the module's cards |

### UI (`ui/`)

Each page is one file in `views/`, and each piece of a page that a different card builds is its own file in `components/`. Two people can work on the chat page at once without touching the same file.

| Path | What | Cards |
|---|---|---|
| `app.py`, `core/` | Entry point, login, API client, page list | M1-07 |
| `views/home.py` | Landing page | M1-07 |
| `views/chat.py` | Chat page layout | M3-08 |
| `components/conversation_list.py` | Chat sidebar: conversations | M3-06, M3-08 |
| `components/answer.py` | One answer with citations | M3-08 |
| `components/sources_panel.py` | Chat right column: sources | M3-08 |
| `components/denial_notice.py` | "You don't have access to ..." | M3-08, M4-05 |
| `components/request_access.py` | Request access dialog | M4-05 |
| `views/my_requests.py` | My access requests | M4-05 |
| `views/access_inbox.py` | Owner's request inbox | M4-05 |
| `views/policies.py` | Owner's grants | M4-02 |
| `views/audit.py` | Audit log | M4-03 |
| `views/sources.py` | Sync status, Sync now | M4-10 |

The chat page layout:

```
+------------------+------------------------------------+-------------------------+
| sidebar          | messages                           | sources panel           |
|  page navigation |  question                          |  [1] title              |
|  signed-in user  |  answer with [1] citations         |      dept · type        |
|  conversations   |  denial notice + Request access    |      snippet, link      |
|                  |  [ ask a question ]                |                         |
+------------------+------------------------------------+-------------------------+
```

Pages each role sees (hiding is a convenience; the API enforces permissions):

| Page | Member | Manager | Owner | App admin |
|---|---|---|---|---|
| Home, Ask, My access requests | yes | yes | yes | yes |
| Access requests inbox | | | yes | |
| Policies | | | yes | yes |
| Audit log, Sources | | | yes | yes |

### Everything else

| Path | What | Cards |
|---|---|---|
| `docker-compose.yml` | Local stack | M1-02 |
| `infra/keycloak/` | Realm export | M1-05 |
| `seed/` | Mock company data and the canary inventory | M2-06, M4-07, M4-09 |
| `docs/demo.md`, `docs/demo/` | The demo script, and the file its Sync now scene adds | M5-04 |
| `eval/` | Golden questions and the retrieval check, run by hand ([docs/retrieval-check.md](docs/retrieval-check.md)) | M5-01 |
| `.github/workflows/ci.yml` | Lint, dependency scan, secrets scan and tests on every pull request | M1-08, M1-09, M5-03 |
| `.gitleaks.toml` | The secrets scan's allowlist ([docs/operations.md](docs/operations.md)) | M5-03 |
| `.github/workflows/dependency-scan.yml` | Daily scan of Python packages and Docker images | M1-09 |

## Demo users (dev mode)

| Username | Department | Role |
|---|---|---|
| `eng.member` | Engineering | member |
| `eng.manager` | Engineering | manager |
| `eng.owner` | Engineering | owner |
| `fin.member` | Finance | member |
| `fin.manager` | Finance | manager |
| `fin.owner` | Finance | owner |
| `app.admin` | Engineering | member, app admin |
