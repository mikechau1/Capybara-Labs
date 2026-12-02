-- The mock ticketing system (card M4-07): a stand-in for the company's ticket tracker, in a
-- database of its own (`ticketing`). Capybara Labs only reads it, as the tickets connector's
-- read-only login, and never writes to it.
--
-- Safe to run again: it creates what is missing and changes nothing else. tickets.sql then puts
-- the seed tickets back. See seed/tickets/README.md.

CREATE SCHEMA IF NOT EXISTS ticketing;

CREATE TABLE IF NOT EXISTS ticketing.tickets (
    id          text PRIMARY KEY CHECK (id ~ '^[A-Z]+-[0-9]+$'),  -- e.g. FIN-1042
    title       text NOT NULL,
    body        text NOT NULL DEFAULT '',
    status      text NOT NULL CHECK (status IN ('open', 'in_progress', 'resolved', 'closed')),
    priority    text NOT NULL CHECK (priority IN ('low', 'medium', 'high', 'urgent')),
    assignee    text,
    -- The ticket system's own team field. Which Capybara department a ticket belongs to is
    -- decided by the source registration that reads it, never by this column alone.
    department  text NOT NULL,
    -- Empty means unlabelled, which Capybara Labs treats as restricted.
    sensitivity text CHECK (sensitivity IN ('public', 'internal', 'restricted')),
    created_at  timestamptz NOT NULL,
    updated_at  timestamptz NOT NULL,
    closed_at   timestamptz,  -- set exactly when the ticket is resolved or closed
    CHECK (updated_at >= created_at),
    CHECK ((closed_at IS NOT NULL) = (status IN ('resolved', 'closed'))),
    CHECK (closed_at IS NULL OR closed_at >= created_at)
);

CREATE INDEX IF NOT EXISTS tickets_department_updated_at
    ON ticketing.tickets (department, updated_at);

-- Like a real tracker, any edit moves updated_at, which the connector uses as its cursor.
CREATE OR REPLACE FUNCTION ticketing.touch_updated_at() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    NEW.updated_at := greatest(now(), NEW.created_at);
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS tickets_touch_updated_at ON ticketing.tickets;
CREATE TRIGGER tickets_touch_updated_at
    BEFORE UPDATE ON ticketing.tickets
    FOR EACH ROW EXECUTE FUNCTION ticketing.touch_updated_at();
