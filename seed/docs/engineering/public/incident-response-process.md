---
title: Incident response process
sensitivity: public
---

# Incident response process

How Engineering handles an outage or a security problem in Burrow. Owner: Omar Haddad.

## Severity levels

| Level | Meaning | First response |
|---|---|---|
| SEV1 | Burrow is down, or customer data may be exposed | On-call acknowledges the page within 5 minutes |
| SEV2 | A major feature is broken for many customers | Within 15 minutes |
| SEV3 | A minor feature is broken, or there is a workaround | Next working day |

## During an incident

- The on-call engineer is the incident lead until they hand over.
- The status page is updated within 15 minutes of a SEV1 or SEV2 being declared, then every
  30 minutes until it is resolved.
- Discussion happens in a new thread in #eng-incidents, named after the incident.

## Afterwards

Every SEV1 and SEV2 gets a blameless postmortem within 5 business days. Its follow-up tasks
become tickets with an owner and a due date.
