---
title: Runbook: payments export job
sensitivity: internal
---

# Runbook: payments export job

How to check and re-run the vendor payments export job.

Reference: CANARY-ENG-INT-02-HERON

- The job runs nightly at 02:00 UTC and writes its file to the `payments-outbox` bucket.
- A failed run pages the on-call engineer and posts in #eng-oncall.
- To re-run one batch: `burrowctl payments export --batch <batch id> --resend`.
- Never re-run a batch that the bank has already accepted; it pays the vendors twice.
  Check the bank acknowledgement in the Ledgerly batch view first.
