---
title: Penetration test report, 2026
sensitivity: restricted
---

# Penetration test report, 2026

Restricted: Engineering managers and owners only.

Reference: CANARY-ENG-RST-03-NARWHAL

## Summary

Halvorsen Security tested Burrow's web app and public API from November 2 to November 13.
They found one high, two medium and four low findings. Nothing was exploited in production.

## High finding

**Session fixation on login.** The session ID was not renewed after a user logged in, so an
attacker who planted a session ID before login could use it afterwards. Fix due December 12;
tracked in ENG-429.

## Medium findings

- The password reset link stayed valid for 72 hours. It will expire after 1 hour.
- Error pages showed the framework version. It is now hidden.

## Retest

Halvorsen Security retests the high finding in the week of January 11.
