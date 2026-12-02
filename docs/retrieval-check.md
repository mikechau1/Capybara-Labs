# Retrieval check (card M5-01)

How well answers find the right sources, measured with the 25 golden questions in
[eval/questions.toml](../eval/questions.toml). [eval/README.md](../eval/README.md) says how to
run it and what each measure means. Run it before each milestone demo and add the numbers here,
newest first, so a change in chunking, the planner or the model shows up as a change in these.

## Second run: Sonnet plans, 2026-12-02

**What changed from the baseline:** the planner. Sonnet plans at effort `low`, where Haiku did. The answer step, the data and the questions are the same.
- **Code:** `skeleton` at `45bf97f`, with #48–#53 merged in locally. That includes #50 (answer rule 7) and #51 (a follow-up question planned by its own words). The chat rate limit (#53) was off (`CHAT_RATE_LIMIT_PER_MINUTE=0`).
- **Model:** Claude Code 2.1.334. Sonnet plans at effort `low` and answers at effort `medium`. `LLM_TIMEOUT_SECONDS=8`.
- **Data:** the same seeded and ingested company as the baseline: 6 sources, 39 documents, no grants.
- **Cost:** 25 questions in 131.1 s, 50 model calls.

| Step | Median | Slowest | Output tokens, all calls |
|---|---|---|---|
| Plan | 1.7 s | 1.9 s | 3,804 |
| Answer | 3.3 s | 5.2 s | 6,111 |

| Measure | Result | Baseline |
|---|---|---|
| Retrieval hit rate | 14/18 (78%) | 14/18 |
| Retrieval recall | 17/26 (65%) | 17/26 |
| Expected documents cited | 17/26 (65%) | 17/26 |
| Citation validity | 25/25 (100%) | 25/25 |
| Denials named | 2/5 (40%) | 1/5 |
| Facts in the answers | 19/23 (83%) | 19/23 |
| Leaks | 0 | 0 |
| Ticket counts with a fitting metric | 2/2 (100%) | 2/2 |
| Requests that failed | 0 of 25 | 0 of 25 |

**Misses:** 9, all "bad plan" (the baseline had 6 bad plan, 3 bad chunking).

| Question | Asker | Missed |
|---|---|---|
| rate-limit | eng.member | #eng-general on 2026-11-18 |
| vendor-pay-day | eng.manager | #fin-announcements on 2026-11-17 |
| bank-rejects-files | eng.member | ERP payment export migration; #eng-payments: ENG-412: export pain.001 v03 |
| v03-flag | eng.manager | #eng-payments: ENG-412: export pain.001 v03 |
| key-rotated | eng.owner | Security incident postmortem: staging API key |
| bank-change-fraud | fin.owner | Vendor bank change fraud attempt |
| blocking-payments-engineering | eng.member | ERP payment export migration |
| blocking-payments-finance | fin.member | Q4 vendor payments hold |

Denials not shown: engineering/docs for export-job-time-finance and blocking-payments-finance; finance/docs for blocking-payments-engineering.

### What this run says

1. **Sonnet names the department far more often, but picks source types too narrowly.**
   - salary-budget-other-owner now shows "no access to Finance docs".
   - On the worked example, Engineering's member asking "What's blocking the Q4 vendor payments?" is now told they have no access to Finance's Discord and tickets.
   - But 9 of the 25 questions searched no docs at all (from their audit events). For the 3 ticket questions that is right. So is bank-change-fraud-member: Finance's member may not read the fraud document, so the question expects none. The other 5 need a document: bank-rejects-files, key-rotated, bank-change-fraud, and both sides of the worked example. All 5 searched only Discord and tickets.
   - So the document was missed, and the docs pool was never denied either: 2 of the 3 denials not shown.
   - The third, export-job-time-finance, searched Finance's own pools and didn't name Engineering, whose job it is.
2. **So the next change belongs in the planner's rules (card M3-03), not the model:**
   - keep `source_type` null unless the question names a kind of source;
   - name the department a topic belongs to.

   The plan example, which uses `"source_type": "tickets"`, may be steering it. Measure that change with this set.
3. **#50 holds:** both managers got their own restricted documents' facts (production-access 2/2, salary-budget 1/1). The 4 missing facts are all from the bad plans above.
4. **Sonnet planning costs no time.** It was faster than Haiku (median 1.7 s against 2.0 s), with 40% fewer output tokens.
5. **Every answer was in English.** The Spanish answer seen once in the baseline didn't come back.

## Baseline: 2026-12-02

**Setup:**
- **Code:** `skeleton` at `999e00c`, with #48 (a model per step) and #49 (this scoring) merged in locally.
- **Model:** Claude Code 2.1.334 on a developer's own login. Haiku plans at effort `low`, Sonnet answers at effort `medium` (`LLM_PLAN_MODEL`, `LLM_PLAN_EFFORT`, `LLM_ANSWER_MODEL`, `LLM_ANSWER_EFFORT`). `LLM_TIMEOUT_SECONDS=8`.
- **Data:** the real embedder (all-MiniLM-L6-v2), and a freshly seeded and ingested company: 6 sources, 39 documents, no grants.
- **Cost:** 25 questions in 133.5 s, 50 model calls.

| Step | Median | Slowest | Output tokens, all calls |
|---|---|---|---|
| Plan | 2.0 s | 2.8 s | 6,444 |
| Answer | 2.5 s | 6.0 s | 6,178 |

| Measure | Result |
|---|---|
| Retrieval hit rate (questions where an expected document was retrieved) | 14/18 (78%) |
| Retrieval recall (expected documents retrieved) | 17/26 (65%) |
| Expected documents cited (in answered questions) | 17/26 (65%) |
| Citation validity (answers whose citations all check out) | 25/25 (100%) |
| Denials named (expected denials the reply showed) | 1/5 (20%) |
| Facts in the answers | 19/23 (83%); 22/23 with #50, see below |
| Leaks (words from unreadable pools in an answer) | 0 |
| Ticket counts with a fitting metric | 2/2 (100%) |
| Requests that failed | 0 of 25 |

**Misses:**

| Question | Asker | Missed | Reason |
|---|---|---|---|
| rate-limit | eng.member | #eng-general on 2026-11-18 | bad plan |
| deploy-freeze | fin.member | #eng-general on 2026-11-16 | bad plan |
| bank-rejects-files | eng.member | ERP payment export migration | bad plan |
| bank-rejects-files | eng.member | #eng-payments: ENG-412: export pain.001 v03 | bad plan |
| held-amount | fin.member | Q4 vendor payments hold | bad plan |
| held-amount | fin.member | #fin-ap-team: Q4 vendor payments hold: daily status | bad plan |
| salary-budget | fin.manager | #fin-leadership on 2026-11-21 | bad chunking |
| blocking-payments-engineering | eng.member | ERP payment export migration | bad chunking |
| blocking-payments-finance | fin.member | Q4 vendor payments hold | bad chunking |

Denials not shown: finance/docs for salary-budget-other-owner and blocking-payments-engineering;
engineering/docs for export-job-time-finance and blocking-payments-finance.

### What the misses say

1. **Managers were refused their own restricted documents (fixed in #50).**
   - Engineering's manager asking who has production access, and Finance's manager asking for
     the salary budget, got the right document. The model still held the answer back: the
     document says "Restricted: managers and owners only", and it couldn't tell the asker is one.
   - That made 3 of the 4 missing facts.
   - #50 tells the answer step that every source it gets was already checked against the
     asker's access. Re-running those two questions with it: 2/2 and 1/1 facts.
2. **The "no access" notice shows only when the question names the department.**
   - Haiku planned "What is the 2027 salary increase budget?", "When does the payments export
     job run?" and "What's blocking the Q4 vendor payments?" over the whole scope, without
     naming a department (plan rule 1: null when the question "does not point at one").
   - So nothing was denied, and "You don't have access to Finance docs" and its Request
     access button didn't show. The one denial shown was for a planner that did name Finance.
   - Nothing leaked: pools outside the scope are never searched.
   - The demo's worked example depends on this notice, so it's the first thing to improve:
     measure Sonnet as the planner (25 calls), or ask the planner to name the department a
     topic belongs to (card M3-03).
3. **Bad plan (6): one query, one kind of source.**
   - rate-limit and deploy-freeze searched docs only; the same fact in #eng-general wasn't
     searched, and the answer still had it.
   - bank-rejects-files searched Finance's Discord and tickets instead of Engineering's, and
     missed the fact.
   - held-amount searched Finance's tickets only; the facts were in a ticket too.
4. **Bad chunking (3).** Broad searches whose expected document didn't make the top 8 chunks:
   both sides of the worked example, and #fin-leadership for the salary budget.
5. **Not counted:** four questions about another department's public data (deploy-freeze,
   meal-limit, vendor-pay-day, bank-rejects-files) also showed a denial for that department's
   internal pools. That is the design: a member reads only public data elsewhere. The report
   doesn't count denials the question didn't expect.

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
