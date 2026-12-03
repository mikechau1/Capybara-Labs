-- Seed tickets for the mock ticketing system (card M4-07). Run after schema.sql.
--
-- Running this again puts the seed tickets back exactly: it empties the table first.
--
-- Both departments have tickets at every sensitivity. Some internal and restricted tickets hold
-- one canary (CANARY-...), listed in seed/INVENTORY.md with the ticket's ID; public tickets
-- never hold one. Facts follow the same rule as the seed docs: a detail from a restricted pool
-- appears only in that department's restricted tickets.

BEGIN;

TRUNCATE ticketing.tickets;

INSERT INTO ticketing.tickets
    (id, department, sensitivity, status, priority, assignee, title, body,
     created_at, updated_at, closed_at)
VALUES

-- Engineering

('ENG-412', 'engineering', 'internal', 'in_progress', 'high', 'Eli Park',
 'Write pain.001 version 03 for the bank until its upgrade',
 $$The bank's gateway rejects every vendor payment file from Ledgerly, because Ledgerly writes
ISO 20022 pain.001 version 09 and the bank accepts version 03 until December 3.

Add a version 03 writer to the nightly export job behind a setting, send the bank a test file,
then re-run Finance's held batches.

Reference: CANARY-ENG-TKT-INT-01-IBIS$$,
 '2026-11-05 09:12:00+00', '2026-11-24 16:40:00+00', NULL),

('ENG-405', 'engineering', 'internal', 'open', 'medium', 'Eli Park',
 'Payments export alerts page on-call for every retried batch',
 $$The export job's alert fires on each retry, so one bad night pages on-call six times.
Alert only when the last retry fails, and include the batch ID in the message.

Reference: CANARY-ENG-TKT-INT-02-STOAT$$,
 '2026-11-08 07:30:00+00', '2026-11-20 11:05:00+00', NULL),

('ENG-417', 'engineering', 'internal', 'open', 'medium', 'Maya Chen',
 'Upgrade the PostgreSQL driver in the billing service',
 $$The billing service pins an old psycopg release. Upgrade it and run the integration tests
against a copy of last week's data before rolling out.$$,
 '2026-11-14 13:00:00+00', '2026-11-14 13:00:00+00', NULL),

('ENG-398', 'engineering', 'restricted', 'resolved', 'urgent', 'Omar Haddad',
 'Rotate the leaked Ledgerly sandbox key and check its use',
 $$A staging API key for the Ledgerly sandbox was pushed to a public gist on November 10.
Revoke and rotate it, then check the sandbox logs for use from unknown addresses.

Done: rotated on November 12; no unknown use found. Secret scanning now blocks pushes.

Reference: CANARY-ENG-TKT-RST-01-JACKAL$$,
 '2026-11-10 15:20:00+00', '2026-11-13 10:00:00+00', '2026-11-13 10:00:00+00'),

('ENG-423', 'engineering', 'restricted', 'open', 'high', 'Omar Haddad',
 'Production access review: remove two stale accounts',
 $$The quarterly review found two accounts with production access that no longer need it.
Remove them and record the change in the access review.$$,
 '2026-11-21 09:00:00+00', '2026-11-21 09:00:00+00', NULL),

('ENG-426', 'engineering', 'public', 'in_progress', 'urgent', 'Maya Chen',
 'Customer dashboard is slow for accounts with over 10,000 invoices',
 $$Loading the invoices tab takes more than 20 seconds for the largest accounts. Add
pagination to the invoices query and an index on (account_id, issued_at).$$,
 '2026-11-25 08:45:00+00', '2026-11-27 17:10:00+00', NULL),

('ENG-420', 'engineering', 'public', 'open', 'low', 'Maya Chen',
 'Document how to ask for an exception to the holiday deploy freeze',
 $$The handbook gives the freeze dates but not who approves an exception. Add the steps and
the approver to the engineering handbook.$$,
 '2026-11-19 10:15:00+00', '2026-11-19 10:15:00+00', NULL),

('ENG-371', 'engineering', 'public', 'closed', 'high', 'Eli Park',
 'Public API answers 500 instead of 429 when a key passes its rate limit',
 $$Requests over the limit got a server error instead of 429 Too Many Requests with a
Retry-After header. Fixed and covered by a test.$$,
 '2026-10-14 12:00:00+00', '2026-10-17 09:30:00+00', '2026-10-17 09:30:00+00'),

('ENG-389', 'engineering', 'public', 'closed', 'low', 'Eli Park',
 'Flaky checkout integration test',
 $$The checkout test fails about one run in twenty because it depends on the order of
results. Sort before comparing.$$,
 '2026-10-28 14:00:00+00', '2026-11-02 09:00:00+00', '2026-11-02 09:00:00+00'),

('ENG-429', 'engineering', 'restricted', 'in_progress', 'high', 'Maya Chen',
 'Renew the session ID after login (penetration test finding)',
 $$Halvorsen Security's high finding: the session ID is not renewed when a user logs in.
Issue a new session ID on every login and logout, then ask them to retest.

Reference: CANARY-ENG-TKT-RST-02-OKAPI$$,
 '2026-11-16 10:00:00+00', '2026-11-28 15:00:00+00', NULL),

('ENG-431', 'engineering', 'internal', 'resolved', 'medium', 'Eli Park',
 'Payments export worker pool runs out of memory on month-end batches',
 $$The new worker pool restarted twice on the October 31 batch: each worker held the whole
batch in memory. Stream the rows in chunks of 500 instead. Fixed; memory stays under 1 GB.

Reference: CANARY-ENG-TKT-INT-03-GECKO$$,
 '2026-11-03 08:00:00+00', '2026-11-11 13:20:00+00', '2026-11-11 13:20:00+00'),

('ENG-434', 'engineering', 'public', 'in_progress', 'high', 'Eli Park',
 'CSV export stops at 5,000 rows',
 $$Customers exporting invoices to CSV get only the first 5,000 rows, with no warning. Export
every row, in pages behind the scenes.$$,
 '2026-11-26 11:00:00+00', '2026-11-30 09:40:00+00', NULL),

-- Finance

('FIN-1042', 'finance', 'internal', 'open', 'urgent', 'Marco Rossi',
 'Pay the held Q4 vendor invoices in one manual run',
 $$Once Engineering confirms the bank accepts the payment file again, pay all 37 held Q4
invoices (412,800 dollars) in one manual run and tell each vendor the payment date.

Reference: CANARY-FIN-TKT-INT-01-CRANE$$,
 '2026-11-06 10:00:00+00', '2026-11-25 15:30:00+00', NULL),

('FIN-1045', 'finance', 'internal', 'open', 'medium', 'Fiona Walsh',
 'Q4 close: accrue the December hosting invoices',
 $$Hosting invoices for December arrive after the books close. Accrue them from the
contract amounts and reverse the accrual in January.

Reference: CANARY-FIN-TKT-INT-02-HARE$$,
 '2026-11-18 09:30:00+00', '2026-11-22 12:00:00+00', NULL),

('FIN-1049', 'finance', 'internal', 'in_progress', 'medium', 'Marco Rossi',
 'Get written confirmation of the Northwind late-fee waiver',
 $$Northwind Hosting agreed on a call to waive late fees on the held invoices until
December 12. Get it in writing before the manual payment run.$$,
 '2026-11-20 16:00:00+00', '2026-11-26 10:20:00+00', NULL),

('FIN-1033', 'finance', 'internal', 'resolved', 'medium', 'Fiona Walsh',
 'Reconcile the October corporate card statements',
 $$Match every October card transaction to a receipt or an expense report, and chase the
missing ones.$$,
 '2026-11-01 09:00:00+00', '2026-11-12 17:00:00+00', '2026-11-12 17:00:00+00'),

('FIN-1038', 'finance', 'restricted', 'closed', 'urgent', 'Olivia Grant',
 'Call back Northwind Hosting about the bank change request',
 $$An email asking to move Northwind's payments to a new bank account came from a look-alike
domain. Call Northwind on the number on file before changing anything.

Done: Northwind sent no such request. No payment was redirected; reported to the bank's fraud
team.

Reference: CANARY-FIN-TKT-RST-01-FERRET$$,
 '2026-11-18 11:00:00+00', '2026-11-19 14:00:00+00', '2026-11-19 14:00:00+00'),

('FIN-1050', 'finance', 'restricted', 'in_progress', 'high', 'Olivia Grant',
 'Sign off the 2027 salary increase budget',
 $$Collect each department head's proposal and agree the total with the CEO before the
January payroll run.$$,
 '2026-11-23 09:00:00+00', '2026-11-26 18:00:00+00', NULL),

('FIN-1047', 'finance', 'public', 'open', 'high', 'Fiona Walsh',
 'Answer vendor questions about the Friday payment run',
 $$Several vendors asked why they were not paid last Friday. Publish a short note on the
vendor portal explaining the delay and when to expect payment.$$,
 '2026-11-24 13:30:00+00', '2026-11-24 13:30:00+00', NULL),

('FIN-1021', 'finance', 'public', 'closed', 'low', 'Fiona Walsh',
 'Put the meal limit for travel on the expense policy page',
 $$The expense policy page did not say what the daily meal limit is when travelling.
Added.$$,
 '2026-10-09 10:00:00+00', '2026-10-10 15:00:00+00', '2026-10-10 15:00:00+00'),

('FIN-1029', 'finance', 'public', 'closed', 'low', 'Marco Rossi',
 'New vendor form has no tax ID field',
 $$Vendors could not enter a tax ID when signing up, so Finance asked for it by email.
Added the field and made it required.$$,
 '2026-10-22 11:00:00+00', '2026-10-30 16:00:00+00', '2026-10-30 16:00:00+00'),

('FIN-1052', 'finance', 'internal', 'in_progress', 'medium', 'Marco Rossi',
 'Renew the Ledgerly contract before it auto-renews',
 $$The Ledgerly contract auto-renews on February 1 at a 9 percent higher price. Ask for the
2026 price for two more years, or a 60-day notice period.

Reference: CANARY-FIN-TKT-INT-03-WOMBAT$$,
 '2026-11-27 10:00:00+00', '2026-11-30 16:30:00+00', NULL),

('FIN-1054', 'finance', 'public', 'resolved', 'low', 'Fiona Walsh',
 'Expense tool rejects receipts over 10 MB',
 $$Phone photos of long receipts were refused as too large. The upload limit is now 25 MB,
and large photos are shrunk on upload.$$,
 '2026-11-12 14:00:00+00', '2026-11-17 10:00:00+00', '2026-11-17 10:00:00+00'),

('FIN-1055', 'finance', 'restricted', 'in_progress', 'high', 'Olivia Grant',
 'Add a second approver for vendor bank detail changes',
 $$Brightwater Partners' significant audit finding: the same people can change a vendor's
bank details and approve its payments. Require a second approver in Ledgerly for every bank
detail change by March 31.

Reference: CANARY-FIN-TKT-RST-02-LEMUR$$,
 '2026-11-09 09:00:00+00', '2026-11-29 11:00:00+00', NULL);

COMMIT;
