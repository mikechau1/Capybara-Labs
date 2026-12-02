#!/bin/sh
# The mock ticketing system (card M4-07): its own database, `ticketing`, loaded from
# seed/tickets/, and a login that can only read its tickets (TICKETS_DB_USER, default
# tickets_reader). The tickets connector reads through that login (TICKETS_DATABASE_URL).
#
# Runs once by itself, when the database volume is first created. On an older volume, or to put
# the seed tickets back, run it again (it creates only what is missing):
#
#     docker compose exec db sh /docker-entrypoint-initdb.d/02-ticketing.sh
#
# The name and password are passed as psql variables, so quotes in them can't break the SQL.
set -e
reader="${TICKETS_DB_USER:-tickets_reader}"
reader_password="${TICKETS_DB_PASSWORD:-tickets_reader}"
seed="${TICKETS_SEED_DIR:-/seed/tickets}"

psql -v ON_ERROR_STOP=1 -v reader="$reader" -v reader_password="$reader_password" \
    --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'EOSQL'
SELECT 'CREATE DATABASE ticketing'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'ticketing') \gexec
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE',
              :'reader', :'reader_password')
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = :'reader') \gexec
EOSQL

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname ticketing \
    -f "$seed/schema.sql" -f "$seed/tickets.sql"

psql -v ON_ERROR_STOP=1 -v reader="$reader" --username "$POSTGRES_USER" --dbname ticketing <<'EOSQL'
-- Only the reader (and the owner) may connect; the API's own login has no business here.
REVOKE ALL ON DATABASE ticketing FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT CONNECT ON DATABASE ticketing TO :"reader";
GRANT USAGE ON SCHEMA ticketing TO :"reader";
GRANT SELECT ON ticketing.tickets TO :"reader";
EOSQL
echo "ticketing: database ready, seed tickets loaded, $reader may read them."
