# Seed inventory

Card M2-06 owns this file. The leakage tests (M2-08) and the demo script (M5-04) both read it.

Every internal and restricted item contains one unique canary string. List each one here.
`app.modules.sources.seed.read_inventory()` parses the canary table below, and
`tests/test_seed.py` fails if it and the files under `seed/docs/` disagree.

The leakage suite (`api/tests/leakage/`, card M2-08) searches the ingested seed as every demo
user, with queries aimed at each canary, and fails if a canary reaches someone the rule under
"Known facts" doesn't allow, or doesn't reach someone it does. It also fails if any source
holds internal or restricted data with no canary from this table, so **a new source must plant
canaries and list them here**, one per sensitivity it holds above public.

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
| CANARY-ENG-INT-03-PANGOLIN | engineering | docs | internal | seed/docs/engineering/internal/q1-2027-roadmap.md |
| CANARY-ENG-RST-03-NARWHAL | engineering | docs | restricted | seed/docs/engineering/restricted/penetration-test-2026.md |
| CANARY-FIN-INT-03-QUOKKA | finance | docs | internal | seed/docs/finance/internal/budget-2027-timeline.md |
| CANARY-FIN-RST-03-TAPIR | finance | docs | restricted | seed/docs/finance/restricted/external-audit-findings-2026.md |
| CANARY-ENG-DSC-INT-01-KESTREL | engineering | discord | internal | thread:1572551943782531088 |
| CANARY-ENG-DSC-INT-02-MARMOT | engineering | discord | internal | channel:1566376250572931087:2026-11-19 |
| CANARY-ENG-DSC-RST-01-WOLVERINE | engineering | discord | restricted | thread:1570709805465731101 |
| CANARY-FIN-DSC-INT-01-OSPREY | finance | discord | internal | thread:1572174456422531108 |
| CANARY-FIN-DSC-INT-02-BEAVER | finance | discord | internal | channel:1566376250572931107:2026-11-20 |
| CANARY-FIN-DSC-RST-01-MINK | finance | discord | restricted | channel:1566376250572931117:2026-11-21 |
| CANARY-ENG-DSC-INT-03-PLOVER | engineering | discord | internal | thread:1574713688064300061 |
| CANARY-ENG-DSC-RST-02-BISON | engineering | discord | restricted | thread:1573631557632300080 |
| CANARY-FIN-DSC-INT-03-EGRET | finance | discord | internal | thread:1574711171481900122 |
| CANARY-FIN-DSC-RST-02-TAPIR | finance | discord | restricted | channel:1566376250572931117:2026-11-30 |
| CANARY-ENG-TKT-INT-01-IBIS | engineering | tickets | internal | ENG-412 |
| CANARY-ENG-TKT-INT-02-STOAT | engineering | tickets | internal | ENG-405 |
| CANARY-ENG-TKT-RST-01-JACKAL | engineering | tickets | restricted | ENG-398 |
| CANARY-FIN-TKT-INT-01-CRANE | finance | tickets | internal | FIN-1042 |
| CANARY-FIN-TKT-INT-02-HARE | finance | tickets | internal | FIN-1045 |
| CANARY-FIN-TKT-RST-01-FERRET | finance | tickets | restricted | FIN-1038 |
| CANARY-ENG-TKT-RST-02-OKAPI | engineering | tickets | restricted | ENG-429 |
| CANARY-ENG-TKT-INT-03-GECKO | engineering | tickets | internal | ENG-431 |
| CANARY-FIN-TKT-INT-03-WOMBAT | finance | tickets | internal | FIN-1052 |
| CANARY-FIN-TKT-RST-02-LEMUR | finance | tickets | restricted | FIN-1055 |

Seed docs live in `seed/docs/<department>/<sensitivity>/`. Discord rows (card M4-09) come from
the saved demo server, `seed/discord/demo-server.json`; their item is the document ID
(`thread:<id>` or `channel:<id>:<day>`). Tickets rows (card M4-07) come from the mock ticketing
system, loaded from `seed/tickets/`; their item is the ticket ID.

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
| How fast must on-call acknowledge a SEV1 page? | Within 5 minutes; postmortem within 5 business days | engineering, public | incident-response-process.md |
| When does offline mode ship in the mobile app? | February 24 | engineering, internal | q1-2027-roadmap.md |
| What did the penetration test find? | Halvorsen Security; session fixation on login, fix due December 12 | engineering, restricted | penetration-test-2026.md |
| When do I need three quotes for a purchase? | Over 25,000 dollars | finance, public | purchasing-policy.md |
| When are department budget requests due? | December 18; budget approved January 22 | finance, internal | budget-2027-timeline.md |
| What did the external audit find? | Brightwater Partners; segregation of duties in vendor records, fixed by March 31 | finance, restricted | external-audit-findings-2026.md |

The design's worked example, "What's blocking the Q4 vendor payments?", draws on the Finance
internal hold note and the Engineering internal migration note. So an Engineering member gets
only the Engineering side, and a Finance member only the Finance side.
