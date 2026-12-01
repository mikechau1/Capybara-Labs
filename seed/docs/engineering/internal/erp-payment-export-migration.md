---
title: ERP payment export migration
sensitivity: internal
---

# ERP payment export migration

Status of moving the nightly vendor payment export from the old ERP to Ledgerly.

Reference: CANARY-ENG-INT-01-OTTER

## Current blocker

The bank rejects the new export file. Ledgerly writes ISO 20022 pain.001 version 09, and the
bank's gateway only accepts version 03 until its upgrade on December 3. Every Q4 vendor
payment batch since November 4 has failed validation at the bank, so Finance has put Q4
vendor payments on hold.

## Plan

1. Add a version 03 writer to the export job (ticket ENG-412, owner: Eli Park).
2. Re-run the held batches once the bank accepts a test file.
3. Remove the version 03 writer after the bank's upgrade.

Target date for the fix: November 28.
