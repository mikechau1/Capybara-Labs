"""retrieval: the ONLY code that reads chunks. The policy enforcement point. Card M2-07.

Every read takes a Scope, and the scope goes inside the SQL WHERE clause. Changes here need
review from two teammates and must keep the leakage tests (card M2-08) green.

- gateway.py     search: the best chunks within the scope (card M2-07)
- metrics.py     ticket counts within the scope (card M4-08)
- documents.py   one whole document within the scope, for the viewer (issue #56)
- router.py      GET /documents/{id}: the viewer's endpoint, the module's only router; each
                 view is audited
"""
