---
title: Security incident postmortem: staging API key
sensitivity: restricted
---

# Security incident postmortem: staging API key

Restricted: Engineering managers and owners only.

Reference: CANARY-ENG-RST-01-BADGER

## Summary

On November 10 a staging API key for the Ledgerly sandbox was committed to a public gist by
mistake. It was found by secret scanning 40 minutes later.

## Actions

- The key was revoked and rotated on November 12.
- No production data was reachable with it; sandbox logs show no use from unknown addresses.
- Follow-up: secret scanning now blocks pushes instead of only alerting (owner: Omar Haddad).
