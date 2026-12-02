# Retrieval check (card M5-01)

How well answers find the right sources, measured with the 25 golden questions in
[eval/questions.toml](../eval/questions.toml). [eval/README.md](../eval/README.md) says how to
run it and what each measure means. Run it before each milestone demo and add the numbers here,
newest first, so a change in chunking, the planner or the model shows up as a change in these.

## Baseline

Not run yet. It needs the real model (`LLM_PROVIDER=claude_code`, about 50 calls), the real
embedder, and a freshly seeded and ingested demo company.

## Before the baseline: a check of the runner itself

On 2026-12-02 the runner ran against the API's own code, in process, on the test database. The
seed was ingested with the fake embedder and the stub model answered. This tests the plumbing,
not the quality:

- All 25 questions were answered, and each one's chat audit event was found and read.
- All 23 documents the questions expect are in the database under exactly those titles.
- Citation validity was 25 of 25, with no leaks.

What the stub can't do showed up as expected: it never plans a ticket count (2 "bad plan"
misses) and never names a department, so no denial was shown. Its retrieval numbers mean
nothing with the fake embedder, so they aren't recorded as a baseline.
