# Operations (card M5-03)

How to tell what the running system is doing, and the limits it puts on itself.

## Tracing one request

Every call from the UI sends a new `X-Request-ID`. The API accepts it (or makes one), and:

- puts it on every log line written for that call (`request_id` in the JSON logs);
- stores it on any audit event the call writes (`audit_events.request_id`);
- returns it in the `X-Request-ID` header and in every error body (`request_id`).

When a page shows an error, it shows the ID under it as **Reference: …**. To find what happened:

```bash
docker compose logs api | grep <reference>
```

Then one line says how the call ended (`"POST /api/v1/chat 503"`), and the lines before it say
why (for example `"chat answer failed"` with the error's type).

## When the model is down

`POST /chat` answers 503: "The assistant couldn't answer right now. Please try again in a
minute." The page shows that sentence and the reference. Neither the provider's message nor
the question reaches the logs: the API logs the error's type (`LLMUnavailable`,
`LLMOutOfTime`, …) under the request's ID. The question still gets a chat audit event, with
status `failed` and the same type, because the sources may have reached the model.

## Chat rate limit

`CHAT_RATE_LIMIT_PER_MINUTE` (default 10, 0 = off) is how many questions one user may ask in
any 60 seconds. The next one gets 429 with `Retry-After`, before anything is planned or searched,
so no model call is spent. The page shows it as a warning saying when to try again.

The count is kept in memory per API process and starts again when the API restarts. Run one
process (the default); with several, each counts on its own. Set it to 0 for a load test or an
unusually fast eval run.

## Health and readiness

| Endpoint | Answers 200 when | Use it for |
|---|---|---|
| `GET /health` | the process is up | "is it running?" (Compose's health check) |
| `GET /ready` | the database answers, and with `AUTH_MODE=oidc` Keycloak's signing keys can be fetched | "can it serve users?" (a deployment's health check, card M5-02) |

`/ready` answers 503 otherwise, saying which check failed:

```json
{"status": "not_ready", "checks": {"database": "ok", "keycloak": "failed"}}
```

It never says why. The reason is logged, by its type, under the request's ID. The model isn't
checked: that would cost a call, and a question fails cleanly without it.

## Secrets scan

The CI job `secrets` runs [gitleaks](https://github.com/gitleaks/gitleaks) 8.30.1 on the
repo's files and on every commit a pull request adds, with its own rules and
`.gitleaks.toml`. A finding fails the job.

- **A real secret:** don't allowlist it. Remove it, rewrite the branch only if it never left
  your machine, and rotate the secret either way.
- **A false positive:** add the narrowest allowlist entry to `.gitleaks.toml`, with a
  description saying why.

To run it locally, as CI does:

```bash
docker run --rm -v "$PWD:/repo:ro" -w /repo zricethezav/gitleaks:v8.30.1 dir . --no-banner --redact --config .gitleaks.toml
```

## Dependency pins

Every dependency in `api/pyproject.toml` and `ui/pyproject.toml` is pinned to an exact version,
and each image installs a lock file of its full tree, exactly as listed (`--no-deps`), then
runs `pip check`:
- `api/requirements-lock.txt`, checked by `api/tests/test_embeddings.py`;
- `ui/requirements-lock.txt`, checked by `ui/tests/test_lock.py`.

Each lock's header says how to remake it after a `pyproject.toml` change.
