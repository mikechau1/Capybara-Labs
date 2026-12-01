# Seed inventory

Card M2-06 owns this file. The leakage tests (M2-08) and the demo script (M5-04) both read it.

Every internal and restricted item contains one unique canary string. List each one here.
`app.modules.sources.seed.read_inventory()` parses the canary table below, and
`tests/test_seed.py` fails if it and the files under `seed/docs/` disagree.

| Canary | Department | Source type | Sensitivity | File or item |
|---|---|---|---|---|
| CANARY-ENG-INT-01-OTTER | engineering | docs | internal | seed/docs/engineering/internal/erp-payment-export-migration.md |
| CANARY-ENG-INT-02-HERON | engineering | docs | internal | seed/docs/engineering/internal/payments-export-runbook.md |
| CANARY-ENG-RST-01-BADGER | engineering | docs | restricted | seed/docs/engineering/restricted/security-incident-2026-11.md |
| CANARY-ENG-RST-02-LYNX | engineering | docs | restricted | seed/docs/engineering/restricted/production-access-review.md |
| CANARY-FIN-INT-01-WALRUS | finance | docs | internal | seed/docs/finance/internal/q4-vendor-payments-hold.md |
| CANARY-FIN-INT-02-PUFFIN | finance | docs | internal | seed/docs/finance/internal/q4-close-calendar.md |
| CANARY-FIN-RST-01-MARTEN | finance | docs | restricted | seed/docs/finance/restricted/vendor-bank-change-fraud.md |
| CANARY-FIN-RST-02-OCELOT | finance | docs | restricted | seed/docs/finance/restricted/compensation-bands-2027.md |

Seed docs live in `seed/docs/<department>/<sensitivity>/`. Tickets (M4-07) and Discord (M4-09) add their own rows.

## Known facts for demo questions

The detail in the Fact column is written only in its own pool, so an answer that contains it
shows which pools the asker could read.
Without grants, a member reads public everywhere plus their own department's internal pool;
a manager or owner also reads their own department's restricted pool.

| Question | Fact | Pool (department, sensitivity) | File |
|---|---|---|---|
| What is the public API rate limit? | 600 requests per minute per key | engineering, public | product-overview.md |
| When is the holiday deploy freeze? | December 15 to January 5 | engineering, public | engineering-handbook.md |
| Why are Q4 vendor payments failing at the bank? | The bank accepts pain.001 version 03 only; Ledgerly writes version 09 (ENG-412) | engineering, internal | erp-payment-export-migration.md |
| When does the payments export job run? | Nightly at 02:00 UTC | engineering, internal | payments-export-runbook.md |
| When was the leaked staging key rotated? | November 12 | engineering, restricted | security-incident-2026-11.md |
| Who has read-write access to production? | Maya Chen and Omar Haddad | engineering, restricted | production-access-review.md |
| When are vendors paid? | Every Friday, net 30 | finance, public | vendor-payment-policy.md |
| What is the daily meal limit when travelling? | 75 dollars | finance, public | expense-policy.md |
| How much is held in Q4 vendor payments? | 37 invoices, 412,800 dollars | finance, internal | q4-vendor-payments-hold.md |
| When do the Q4 books close? | January 9 | finance, internal | q4-close-calendar.md |
| What happened with the fake bank change request? | Look-alike domain northwind-hosting.co; call-back failed; bank case FR-2291 | finance, restricted | vendor-bank-change-fraud.md |
| What is the 2027 salary increase budget? | 4.5 percent of payroll | finance, restricted | compensation-bands-2027.md |

The design's worked example, "What's blocking the Q4 vendor payments?", draws on the Finance
internal hold note and the Engineering internal migration note. So an Engineering member gets
only the Engineering side, and a Finance member only the Finance side.
