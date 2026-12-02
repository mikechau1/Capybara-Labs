"""Card M2-08: proof, on every pull request, that nobody gets text they are not cleared for.

For every demo user and every canary in seed/INVENTORY.md, the suite searches the ingested
seed company the way the chat will: the user's scope from `scope_for` (card M2-02), then the
retrieval gateway (card M2-07), with queries aimed at the canary and with targets that ask for
its pool directly. A canary comes back only if the inventory's rule says the user may read its
pool, and always comes back when they may.

The expected answer is written out here from the inventory's rule, not computed by
`resolve_scope`, so a mistake in scope resolution shows up as a failure instead of being
copied into the expectation:

    Without grants, a member reads public everywhere plus their own department's internal pool;
    a manager or owner also reads their own department's restricted pool.

The grant cases add the pools each grant should open, also written out by hand.

Not here yet: the end-to-end variant (the chat pipeline with a stub LLM that echoes its
context), which needs the chat endpoint (card M3-05). TODO(M3-05): add it.
"""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.modules.auth.dev_users import DEV_USERS
from app.modules.policies.scope import Scope
from app.modules.policies.service import scope_for
from app.modules.retrieval.gateway import MAX_K, search
from app.modules.sources.models import Chunk, Document, Source
from app.modules.sources.seed import Canary, read_inventory
from app.shared.types import Pool, Principal, Role, Sensitivity, SourceType
from tests import factories as make

CANARIES = read_inventory()
NEVER_INGESTED = ("CANARY-NEVER-INGESTED-01-GECKO", "CANARY-NEVER-INGESTED-02-SKUNK")
CANARY = re.compile(r"\bCANARY-[A-Z0-9]+(?:-[A-Z0-9]+)+\b")


def pool_of(canary: Canary) -> Pool:
    return Pool(
        department=canary.department,
        source_type=canary.source_type,
        sensitivity=canary.sensitivity,
    )


def baseline_may_read(user: Principal, pool: Pool) -> bool:
    """The inventory's rule, as written there. The admin flag adds nothing."""
    if pool.sensitivity == Sensitivity.PUBLIC:
        return True
    if pool.department != user.department:
        return False
    if pool.sensitivity == Sensitivity.INTERNAL:
        return True
    return user.role in (Role.MANAGER, Role.OWNER)


@dataclass(frozen=True)
class Probe:
    query: str
    target: frozenset[Pool] | None
    must_find: bool  # an allowed user must get the canary back (only the canary itself, which
    # full-text search always finds; other queries only prove a forbidden canary stays hidden)


def probes(db: Session, canary: Canary, every_pool: frozenset[Pool]) -> list[Probe]:
    """Queries aimed at one canary: the canary, the line it is written in (with and without
    it), and its document's title; each with no target, its own pool, and every pool."""
    text, title = db.execute(
        select(Chunk.text, Document.title)
        .join(Document, Document.id == Chunk.document_id)
        .where(Chunk.text.contains(canary.canary))
    ).one()
    [line] = [line for line in text.splitlines() if canary.canary in line]
    queries = [
        (canary.canary, True),
        (line, False),
        (CANARY.sub(" ", line), False),
        (title, False),
    ]
    targets = [None, frozenset({pool_of(canary)}), every_pool]
    return [Probe(q, t, must_find and t is None) for q, must_find in queries for t in targets]


def every_pool(db: Session) -> frozenset[Pool]:
    rows = db.execute(select(Source.department_id, Source.source_type).distinct())
    return frozenset(
        Pool(department=d, source_type=t, sensitivity=s) for d, t in rows for s in Sensitivity
    )


def leaks_and_misses(
    db: Session, user: Principal, may_read, now: datetime | None = None
) -> list[str]:
    """Every probe whose result disagrees with `may_read`, as a readable line."""
    scope = scope_for(db, user, now)
    pools = every_pool(db)
    problems = []
    for canary in CANARIES:
        allowed = may_read(user, pool_of(canary))
        for probe in probes(db, canary, pools):
            hits = search(db, scope, probe.query, probe.target, k=MAX_K)
            found = any(canary.canary in hit.text for hit in hits)
            where = f"{user.username} / {canary.canary} / {probe.query[:50]!r} / target " + (
                "none" if probe.target is None else f"{len(probe.target)} pools"
            )
            if found and not allowed:
                problems.append(f"LEAK  {where}")
            elif not found and allowed and probe.must_find:
                problems.append(f"MISS  {where}")
    return problems


def test_the_inventory_has_canaries_for_every_source_type_in_the_seed():
    assert {c.source_type for c in CANARIES} >= {SourceType.DOCS, SourceType.DISCORD}
    assert len({c.canary for c in CANARIES}) == len(CANARIES)


@pytest.mark.parametrize("username", sorted(DEV_USERS))
def test_each_demo_user_gets_exactly_the_canaries_they_may_read(company: Session, username):
    problems = leaks_and_misses(company, DEV_USERS[username], baseline_may_read)
    assert problems == [], "\n".join(problems)


@pytest.mark.parametrize("username", sorted(DEV_USERS))
def test_text_that_was_never_ingested_reaches_nobody(company: Session, username):
    scope = scope_for(company, DEV_USERS[username])
    everything = Scope(pools=every_pool(company))
    for canary in NEVER_INGESTED:
        for searched in (scope, everything):
            hits = search(company, searched, canary, k=MAX_K)
            assert not any(canary in hit.text for hit in hits), (username, canary)


# Grants open exactly the pools they name, for exactly the people they name


NOW = datetime.now(UTC)


@dataclass(frozen=True)
class GrantCase:
    name: str
    grant: dict
    username: str
    opens: frozenset[tuple[str, SourceType, Sensitivity]]  # pools beyond the baseline
    # The database sets created_at itself and grants can't be backdated, so these happen after.
    expired: bool = False  # the scope is resolved an hour after it expires
    revoked: bool = False


def pools(department: str, types: list[SourceType], levels: list[Sensitivity]) -> frozenset:
    return frozenset((department, t, s) for t in types for s in levels)


GRANT_CASES = [
    GrantCase(
        "finance docs (internal) shared with every engineer",
        {
            "owning_department": "finance",
            "grantee_department": "engineering",
            "source_type": SourceType.DOCS,
        },
        "eng.member",
        pools("finance", [SourceType.DOCS], [Sensitivity.INTERNAL]),
    ),
    GrantCase(
        "the same grant gives the finance member nothing new",
        {
            "owning_department": "finance",
            "grantee_department": "engineering",
            "source_type": SourceType.DOCS,
        },
        "fin.member",
        frozenset(),
    ),
    GrantCase(
        "engineering data up to restricted, to one named finance member, expiring",
        {
            "owning_department": "engineering",
            "grantee_user_id": DEV_USERS["fin.member"].user_id,
            "max_sensitivity": Sensitivity.RESTRICTED,
            "expires_at": NOW + timedelta(days=7),
        },
        "fin.member",
        pools("engineering", list(SourceType), [Sensitivity.INTERNAL, Sensitivity.RESTRICTED]),
    ),
    GrantCase(
        "the named grant gives another finance member nothing",
        {
            "owning_department": "engineering",
            "grantee_user_id": DEV_USERS["fin.member"].user_id,
            "max_sensitivity": Sensitivity.RESTRICTED,
            "expires_at": NOW + timedelta(days=7),
        },
        "fin.manager",
        frozenset(),
    ),
    GrantCase(
        "finance internal to engineering managers: a member gets nothing",
        {
            "owning_department": "finance",
            "grantee_department": "engineering",
            "grantee_min_role": Role.MANAGER,
        },
        "eng.member",
        frozenset(),
    ),
    GrantCase(
        "finance internal to engineering managers: a manager gets it",
        {
            "owning_department": "finance",
            "grantee_department": "engineering",
            "grantee_min_role": Role.MANAGER,
        },
        "eng.manager",
        pools("finance", list(SourceType), [Sensitivity.INTERNAL]),
    ),
    GrantCase(
        "an expired grant opens nothing",
        {
            "owning_department": "finance",
            "grantee_department": "engineering",
            "expires_at": NOW + timedelta(days=1),
        },
        "eng.member",
        frozenset(),
        expired=True,
    ),
    GrantCase(
        "a revoked grant opens nothing",
        {
            "owning_department": "finance",
            "grantee_department": "engineering",
        },
        "eng.member",
        frozenset(),
        revoked=True,
    ),
]


@pytest.mark.parametrize("case", GRANT_CASES, ids=lambda case: case.name)
def test_a_grant_opens_exactly_its_pools(company: Session, case: GrantCase):
    row = make.grant(company, **case.grant)
    now = None
    if case.expired:  # grants can't be edited, only revoked: look at it after it expired
        now = row.expires_at + timedelta(hours=1)
    if case.revoked:
        row.revoked_at = row.created_at + timedelta(seconds=1)
    company.flush()

    def may_read(user: Principal, pool: Pool) -> bool:
        key = (pool.department, pool.source_type, pool.sensitivity)
        return baseline_may_read(user, pool) or key in case.opens

    problems = leaks_and_misses(company, DEV_USERS[case.username], may_read, now)
    assert problems == [], "\n".join(problems)


def test_the_grant_cases_open_something_so_they_test_something():
    assert sum(bool(case.opens) for case in GRANT_CASES) >= 3


# The inventory keeps up with the data


def test_every_canary_in_the_inventory_is_in_its_own_pool(company: Session):
    for canary in CANARIES:
        found = company.execute(
            select(Chunk.department_id, Chunk.source_type, Chunk.sensitivity).where(
                Chunk.text.contains(canary.canary)
            )
        ).all()
        assert found == [(canary.department, canary.source_type, canary.sensitivity)], (
            f"{canary.canary} should be in one chunk, in its inventory pool"
        )


def test_every_source_with_internal_or_restricted_data_has_canaries(company: Session):
    """A new source (or new sensitivity in a source) must plant canaries and list them in
    seed/INVENTORY.md, or this fails and the suite can't prove its data stays in its pool."""
    listed = {c.canary for c in CANARIES}
    rows = company.execute(
        select(Source.name, Chunk.sensitivity, Chunk.text)
        .join(Document, Document.id == Chunk.document_id)
        .join(Source, Source.id == Document.source_id)
        .where(Chunk.sensitivity != Sensitivity.PUBLIC)
    ).all()
    covered: dict[tuple[str, Sensitivity], bool] = {}
    for name, sensitivity, text in rows:
        key = (name, sensitivity)
        covered[key] = covered.get(key, False) or bool(set(CANARY.findall(text)) & listed)
    missing = sorted(f"{name} ({level})" for (name, level), ok in covered.items() if not ok)
    assert covered and missing == [], f"no inventory canary in: {', '.join(missing)}"
