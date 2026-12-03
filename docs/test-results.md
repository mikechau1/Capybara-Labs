# Test cases and results

Every push and pull request runs the CI workflow ([.github/workflows/ci.yml](../.github/workflows/ci.yml))
on GitHub Actions, so every change was tested before it merged. Live results:
[Actions](https://github.com/mikechau1/Capybara-Labs/actions/workflows/ci.yml).

## What each check tests

| Check | What it runs | Result (run #196) |
|---|---|---|
| `lint` | `ruff check` and `ruff format --check` over the whole repo | passed |
| `test-api` | Every API test (`api/tests/`), against a real PostgreSQL with pgvector: the data model and its database rules, grants and scope, the retrieval gateway, row-level security, ingestion and the three connectors, the planner and answer steps (citation checks), the chat pipeline, access requests, the audit log, ticket counts, rate limiting | 1860 passed, 12 skipped |
| `leakage` | The leakage suite (`api/tests/leakage/`) and the retrieval boundary tests: the seeded company is searched as every demo user, with queries aimed at each of the 32 canary strings planted in internal and restricted data, and the run fails if a canary reaches anyone the access rules don't allow | 94 passed |
| `test-ui` | Every UI test (`ui/tests/`): each page for each kind of user, the chat, access requests and the owners' inbox, Policies, the audit log, Sources, the document viewer | 224 passed |
| `secrets` | A secrets scan of the files and of the commits the change adds | passed |

The 12 skipped API tests are opt-in live tests: they call the real model or a real Discord
server, so they run only by hand with credentials.

The tests in `api/tests/` and `ui/tests/` say in their docstrings which card they cover and
what they check.

## Screenshots

All five checks passed on the final code (run #196, commit `13c758a` on `skeleton`; the same
commit passed again as run #197 on `main`):

![CI run #196: lint, test-api, leakage, test-ui and secrets all passed](test-results/ci-run-summary.png)

Recent runs, every one passing:

![The CI workflow's recent runs on main and skeleton, all passing](test-results/ci-run-history.png)

## With the real model

The CI tests use a stub in place of the model. How well the whole system answers with the real
model, on 25 golden questions with known answers, is measured by hand and recorded in
[retrieval-check.md](retrieval-check.md): every request answered, every citation valid, and no
leaks.
