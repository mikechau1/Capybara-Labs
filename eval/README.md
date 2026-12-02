# Golden questions (card M5-01)

A repeatable check of whether answers find the right sources. Run it by hand before each
milestone demo. It asks the real model about 50 times, so it isn't in CI.

| File | What it is |
|---|---|
| `questions.toml` | 25 questions: who asks, the documents that hold the answer, the pools that must be denied, facts the answer should contain, and words it must never contain |
| `run.py` | Asks each question through the running API and prints a markdown report |
| `scoring.py` | How each reply is scored (no network) |
| `test_*.py` | Tests of the scoring and the runner, a check of `questions.toml` against `seed/`, and of the scoring against how the API writes answers |

## Running it

1. Start the API on a **freshly seeded** demo company: seed, ingest, no grants (README, "Loading
   company data"). Use `AUTH_MODE=dev`, the real embedder, and `LLM_PROVIDER=claude_code` (see
   [docs/llm-provider.md](../docs/llm-provider.md)). Turn the chat rate limit off with
   `CHAT_RATE_LIMIT_PER_MINUTE=0` (card M5-03). A run asks about 12 questions a minute, and
   several come from the same asker.
2. From the repo root, with the API's environment:

   ```bash
   api/.venv/bin/python eval/run.py --api http://localhost:8000 \
       --database-url "$DATABASE_URL" --label "claude-opus-5-5, real embedder" \
       --out eval-results.json > eval-report.md
   ```

   - `--only rate-limit,books-close` runs some questions.
   - `--database-url` is optional. It is only read, to tell "missing data" from "bad chunking".
   - Run it on the machine that runs the database. Audit events are matched by asker, question
     and time.
3. Paste the report's summary and misses into [docs/retrieval-check.md](../docs/retrieval-check.md).

The run exits 1 if an answer leaked a word from a pool its asker can't read, or cited such a
chunk.

## What the report measures

| Measure | How |
|---|---|
| Retrieval hit rate | Questions where at least one expected document was among the chunks retrieved (from the chat audit event, read as `app.admin`) |
| Retrieval recall | Expected documents retrieved, out of all expected |
| Expected documents cited | ...and among the answer's sources (questions that got an answer) |
| Citation validity | Answers where every `[n]` outside code has a source, and every cited chunk is from a pool the asker may read |
| Denials named | Expected denied pools that the reply's `denied` list shows |
| Facts | Expected words found in the answer (whole words, any case) |
| Leaks | `never` words found in an answer. Should always be 0 |
| Ticket counts | Count questions where the planner picked a fitting metric |

Each missed document gets a reason:

| Reason | Meaning |
|---|---|
| missing data | The document isn't in the database (needs `--database-url`) |
| bad plan | Its pool wasn't searched: the planner aimed elsewhere. A count with no metric, or the wrong one, too |
| bad chunking | Its pool was searched, but none of its chunks ranked high enough |
| not cited | It was retrieved, but the answer didn't cite it |
| no audit event | The request failed before retrieval, or its event couldn't be read |

## Changing the questions

`questions.toml` explains each field. Run the tests after any change:

```bash
api/.venv/bin/python -m pytest eval
```

They check that every document is in `seed/` in the pool given (Discord documents as the API's
own connector makes them from the saved demo server), and that its asker may read it. Each ticket
count's metric and parameters must be ones the API accepts, written as it records them.
They also check that every fact is in an expected document, and every `never` word is only in
pools the asker can't read.
