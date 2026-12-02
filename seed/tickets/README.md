# Mock ticketing system

Card M4-07. A stand-in for the company's ticket tracker: a PostgreSQL database of its own, `ticketing`, on the same server as the app's database. Capybara Labs never writes to it. The tickets connector (`api/app/modules/sources/connectors/tickets.py`) reads it over SQL as a login that can only read tickets, and ticket metrics (card M4-08) count from it.

- `schema.sql` creates the `ticketing.tickets` table. Running it again changes nothing.
- `tickets.sql` loads the seed tickets. Running it again puts them back exactly.

## Getting it

A new database volume gets it by itself: `infra/postgres/init/02-ticketing.sh` creates the database and the reader login, then loads both files. On a volume that is older than this, or to put the seed tickets back, run that script again. The first `up` recreates the `db` container so it sees `seed/tickets/` (the data volume is kept):

```bash
docker compose up -d db
docker compose exec db sh /docker-entrypoint-initdb.d/02-ticketing.sh
```

Then register and ingest the tickets sources with the usual two commands (see the README's "Loading company data"). Each department's tickets source reads the tickets of its own team: `config = {"department": "finance"}`.

The connector finds the database through `TICKETS_DATABASE_URL` (see `.env.example`). Running the API outside Docker, point it at `localhost` instead of `db`.

## The tickets

| Field | Values |
|---|---|
| `id` | `ENG-412`, `FIN-1042`: the external ID and the start of the document's title |
| `department` | the ticket system's team: `engineering` or `finance` |
| `sensitivity` | `public`, `internal`, `restricted`, or empty (treated as restricted) |
| `status` | `open`, `in_progress`, `resolved`, `closed` |
| `priority` | `low`, `medium`, `high`, `urgent` |
| `assignee`, `title`, `body` | text |
| `created_at`, `updated_at`, `closed_at` | `closed_at` is set exactly when the status is resolved or closed; any edit moves `updated_at`, which is the connector's cursor |

Both teams have tickets at every sensitivity. Some internal and restricted tickets hold a canary (`CANARY-...`), listed in `seed/INVENTORY.md` with the ticket ID; public tickets never do. A detail from a restricted pool appears only in that team's restricted tickets, as in the seed docs.

To change the demo data, edit `tickets.sql`, run the script above, then ingest. A new canary goes in the inventory too, or the leakage suite fails.
