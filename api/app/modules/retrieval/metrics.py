"""Ticket metrics: counting questions that text search can't answer. Card M4-08 owns this file.

"How many open Finance tickets?" needs a count over every ticket, not the ten best passages.
These are predefined, parameterized queries written here; the planner (card M3-03) may name one
and fill its parameters as text, and this module checks and converts them. The model never
writes SQL, and nothing it sends is put into a query except as a bound value from a fixed list.

    descriptions()                          # {name: description}, for the planner
    result = compute(db, scope, name, params)
    result.sources()                        # one citable RetrievedChunk per department counted
    result.unreadable                       # departments asked about the user can't read at all

The scope is applied per department: a department's tickets are counted only at the
sensitivity levels the user's scope allows for (department, tickets, level). Each ticket's level
is worked out the way ingestion works it out (card M2-04): its own label, else its source's
default, else restricted. Which tickets belong to a department is the tickets source's
registration (`config["department"]`, card M4-07), as for ingestion. So a count covers exactly
the tickets the user could read, and its text says which levels were counted.

A department whose tickets the user can't read at any level is not counted at all: it is
listed in `unreadable` (the pipeline shows the denial notice), never reported as a zero, which
would tell the user something about tickets they can't see.

Counts are read live from the ticket system, so they can include a ticket updated since the
last sync. Raises MetricError for an unknown metric or bad parameters, and ConnectorError
(card M4-07) when the ticket system can't be read; the pipeline drops the metric either way.
"""

import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, ValidationInfo, field_validator
from sqlalchemy import Connection, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.modules.policies.scope import Scope
from app.modules.retrieval.gateway import RetrievedChunk
from app.modules.sources.connectors.base import ConnectorError
from app.modules.sources.connectors.tickets import STATUS_LABELS, TEAM, Connect, connect_to
from app.modules.sources.models import Department, Source
from app.shared.types import SENSITIVITY_RANK, Pool, Sensitivity, SourceType

STATUSES = ("open", "in_progress", "resolved", "closed")
PRIORITIES = ("urgent", "high", "medium", "low")
# Status words a parameter may use, and the statuses each means.
STATUS_FILTERS: dict[str, tuple[str, ...]] = {
    **{status: (status,) for status in STATUSES},
    "unresolved": ("open", "in_progress"),
    "done": ("resolved", "closed"),
}
MAX_DAYS = 365
QUERY_TIMEOUT_SECONDS = 5.0  # longest the counting queries may run, whatever the deadline
METRIC_ID_PREFIX = "metric:"  # chunk and document ids of metric sources start with this


class MetricError(ValueError):
    """An unknown metric or bad parameters. The message is fixed text, never a parameter value
    (they come from the model, and so from the question)."""


# Parameters. Each metric's parameters are a model that refuses unknown keys; values arrive as
# text from the planner and are normalized ("In progress" -> "in_progress") before checking.


class _Params(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    department: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9-]{0,49}$")

    @field_validator("*", mode="before")
    @classmethod
    def _normalize(cls, value: object, info: ValidationInfo) -> object:
        if not isinstance(value, str):
            return value
        if info.field_name == "department":
            return value.strip().lower()
        return re.sub(r"[\s-]+", "_", value.strip().lower())


Status = Literal["open", "in_progress", "resolved", "closed", "unresolved", "done"]
Priority = Literal["urgent", "high", "medium", "low"]


class ByStatusParams(_Params):
    priority: Priority | None = None


class ByPriorityParams(_Params):
    status: Status | None = None


class WindowParams(_Params):
    event: Literal["opened", "closed"]
    days: int = Field(default=30, ge=1, le=MAX_DAYS)

    @field_validator("event", mode="before")
    @classmethod
    def _event(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        value = value.strip().lower()
        return {"created": "opened", "new": "opened", "resolved": "closed"}.get(value, value)

    @field_validator("days", mode="before")
    @classmethod
    def _days(cls, value: object) -> object:
        # Whole numbers only, as text ("30") or a number; never "30.5", "1e3" or "3 0".
        if isinstance(value, str):
            if not re.fullmatch(r"\d{1,4}", value):
                raise ValueError("days must be a whole number")
            return int(value)
        return value


class ByDepartmentParams(_Params):
    department: None = None  # one count per department: it takes no department
    status: Status | None = None
    priority: Priority | None = None


@dataclass(frozen=True)
class Metric:
    name: str
    description: str  # what the planner sees: fixed text, no company content
    params: type[_Params]
    group_by: Literal["status", "priority"] | None


METRICS = {
    metric.name: metric
    for metric in (
        Metric(
            "ticket_count_by_status",
            "Number of tickets in each status (open, in_progress, resolved, closed), per "
            "department. Parameters, all optional: department; priority (urgent, high, medium, "
            "low).",
            ByStatusParams,
            "status",
        ),
        Metric(
            "ticket_count_by_priority",
            "Number of tickets at each priority (urgent, high, medium, low), per department. "
            "Parameters, all optional: department; status (open, in_progress, resolved, closed, "
            "unresolved = open or in_progress, done = resolved or closed).",
            ByPriorityParams,
            "priority",
        ),
        Metric(
            "tickets_opened_or_closed",
            "Number of tickets opened, or closed, in the last N days, per department. "
            "Parameters: event (opened or closed, required); days (1 to 365, default 30); "
            "department (optional).",
            WindowParams,
            None,
        ),
        Metric(
            "ticket_count_by_department",
            "Total number of tickets in each department. Parameters, all optional: status "
            "(open, in_progress, resolved, closed, unresolved, done); priority (urgent, high, "
            "medium, low).",
            ByDepartmentParams,
            None,
        ),
    )
}


def descriptions() -> dict[str, str]:
    """Every metric's name and description, as the planner is given them."""
    return {name: metric.description for name, metric in METRICS.items()}


def parse(name: str, params: Mapping[str, str]) -> tuple[Metric, _Params]:
    """The metric called `name` and its checked parameters, or MetricError."""
    metric = METRICS.get(name) if isinstance(name, str) else None
    if metric is None:
        raise MetricError("there is no such metric")
    invalid = MetricError(f"the parameters for {metric.name} are not valid")
    try:
        # Names as a model writes them ("Department ") are the names here; two that become the
        # same name are refused rather than one silently winning.
        keys = {key.strip().lower(): value for key, value in params.items()}
        if len(keys) != len(params):
            raise invalid
        return metric, metric.params.model_validate(keys)
    except (ValidationError, TypeError, AttributeError):
        raise invalid from None


# Results


@dataclass(frozen=True)
class DepartmentCount:
    department: str
    department_name: str
    counted: tuple[Sensitivity, ...]  # the levels counted, lowest first: what the user may read
    groups: tuple[tuple[str, int], ...]  # (status or priority, count), every one, zeros too
    total: int

    @property
    def pools(self) -> frozenset[Pool]:
        return frozenset(
            Pool(department=self.department, source_type=SourceType.TICKETS, sensitivity=level)
            for level in self.counted
        )


@dataclass(frozen=True)
class MetricResult:
    metric: str
    params: dict[str, str]  # as checked and normalized, for the audit log
    counts: tuple[DepartmentCount, ...]
    unreadable: tuple[str, ...]  # departments asked about whose tickets the user can't read
    counted_at: datetime
    window: tuple[datetime, datetime] | None = field(default=None)
    # Readable departments not counted, by name, because of `max_departments` (see compute).
    omitted: tuple[str, ...] = ()

    def sources(self) -> list[RetrievedChunk]:
        """One citable source per department counted, for the answer step."""
        return [self._source(count) for count in self.counts]

    def pools_for(self, source: RetrievedChunk) -> frozenset[Pool]:
        """Every pool a metric source counted (its own `pool` is only the highest level)."""
        for count in self.counts:
            if _source_id(self.metric, count.department) == source.chunk_id:
                return count.pools
        return frozenset()

    def _source(self, count: DepartmentCount) -> RetrievedChunk:
        source_id = _source_id(self.metric, count.department)
        return RetrievedChunk(
            chunk_id=source_id,
            document_id=source_id,
            text=self._text(count),
            document_title=f"Ticket count: {count.department_name} ({self.metric})",
            department=count.department,
            source_type=SourceType.TICKETS,
            sensitivity=max(count.counted, key=SENSITIVITY_RANK.__getitem__),
            link="",
        )

    def _text(self, count: DepartmentCount) -> str:
        levels = " and ".join(level.value for level in count.counted)
        skipped = [s.value for s in Sensitivity if s not in count.counted]
        lines = [
            f"{count.department_name} tickets, counted from the ticket system at "
            f"{self.counted_at.strftime('%Y-%m-%d %H:%M')} UTC.",
            f"Counted: {levels} tickets only, the ones you can read."
            + (f" Not counted: {' and '.join(skipped)} tickets." if skipped else ""),
        ]
        filters = _describe_filters(self.params, self.window)
        if filters:
            lines.append(f"Only tickets {filters}.")
        lines += [f"{_label(group)}: {number}." for group, number in count.groups]
        lines.append(f"Total: {count.total}.")
        if self.omitted:
            lines.append(
                f"Not counted, to keep the answer short: {len(self.omitted)} more departments "
                f"({', '.join(self.omitted)}). This is not every department's count."
            )
        return "\n".join(lines)


def _source_id(metric: str, department: str) -> str:
    return f"{METRIC_ID_PREFIX}{metric}:{department}"


def _label(group: str) -> str:
    return STATUS_LABELS.get(group, group).capitalize()


def _describe_filters(params: Mapping[str, str], window: tuple[datetime, datetime] | None) -> str:
    parts = []
    if "status" in params:
        statuses = STATUS_FILTERS[params["status"]]
        parts.append("with status " + " or ".join(STATUS_LABELS[s] for s in statuses))
    if "priority" in params:
        parts.append(f"with priority {params['priority']}")
    if window is not None:
        verb = "opened" if params.get("event") == "opened" else "resolved or closed"
        parts.append(
            f"{verb} in the last {params['days']} days "
            f"(since {window[0].strftime('%Y-%m-%d %H:%M')} UTC)"
        )
    return ", ".join(parts)


# Counting


def compute(
    db: Session,
    scope: Scope,
    name: str,
    params: Mapping[str, str],
    *,
    now: datetime | None = None,
    connect: Connect | None = None,
    deadline: float | None = None,
    max_departments: int | None = None,
    prefer: str | None = None,
) -> MetricResult:
    """Run one metric for the user whose scope this is. See the module docstring.

    `deadline` is the request's (a `time.monotonic()` value). Connecting and every counting
    statement together get at most QUERY_TIMEOUT_SECONDS, and never past the deadline: each
    statement's timeout is what is left, so a slow ticket system can't hold a chat request past
    its deadline however many statements a count needs.

    `max_departments` counts at most that many departments: `prefer` (the asker's own) first,
    then the rest by name. The ones left out aren't queried at all, so the result (and the
    audit) covers exactly what was read, and every count's text names them, so the model knows
    the list is partial."""
    if not isinstance(scope, Scope):  # the same guard as the gateway: never a hand-made list
        raise TypeError("compute needs a Scope from policies.service.scope_for")
    metric, checked = parse(name, params)
    now = (now or datetime.now(UTC)).astimezone(UTC)

    sources = db.scalars(
        select(Source).where(Source.source_type == SourceType.TICKETS).order_by(Source.name)
    ).all()
    by_department: dict[str, list[Source]] = {}
    for source in sources:
        by_department.setdefault(source.department_id, []).append(source)
    if checked.department is not None:
        if checked.department not in by_department:
            raise MetricError(f"the parameters for {metric.name} are not valid")
        by_department = {checked.department: by_department[checked.department]}
    names = dict(db.execute(select(Department.id, Department.name)).tuples().all())

    window = None
    if isinstance(checked, WindowParams):
        window = (now - timedelta(days=checked.days), now)

    readable = {
        department: tuple(
            level
            for level in sorted(Sensitivity, key=SENSITIVITY_RANK.__getitem__)
            if scope.allows(department, SourceType.TICKETS, level)
        )
        for department in by_department
    }
    unreadable = tuple(sorted(d for d, levels in readable.items() if not levels))
    order = sorted(
        (d for d in by_department if readable[d]),
        key=lambda d: (d != prefer, (names.get(d) or d).lower(), d),
    )
    kept = order if max_departments is None else order[:max_departments]
    omitted = tuple(names.get(d) or d for d in order[len(kept) :])
    counts: list[DepartmentCount] = []
    to_count = {d: by_department[d] for d in kept}
    if to_count:
        ends = time.monotonic() + _time_left(deadline)  # connecting and every statement
        connect = connect or _default_connect(ends - time.monotonic())
        try:
            with connect() as tickets:
                for department, department_sources in to_count.items():
                    # Ticket id -> group: a ticket two sources of the department both read
                    # (the same team registered twice) is counted once.
                    found: dict[str, str] = {}
                    for source in department_sources:
                        found |= _tickets(
                            tickets, metric, checked, source, readable[department], window, ends
                        )
                    tally: dict[str, int] = {}
                    for group in found.values():
                        tally[group] = tally.get(group, 0) + 1
                    counts.append(
                        DepartmentCount(
                            department=department,
                            department_name=names.get(department) or department,
                            counted=readable[department],
                            groups=_ordered(metric, tally),
                            total=sum(tally.values()),
                        )
                    )
        except DBAPIError as exc:
            raise ConnectorError(f"the ticket system failed ({type(exc.orig).__name__})") from None
    return MetricResult(
        metric=metric.name,
        params=checked.model_dump(exclude_none=True, exclude_defaults=False)
        | ({"days": str(checked.days)} if isinstance(checked, WindowParams) else {}),
        counts=tuple(counts),
        unreadable=unreadable,
        counted_at=now,
        window=window,
        omitted=omitted,
    )


def _time_left(deadline: float | None) -> float:
    """Seconds the counting queries may take: QUERY_TIMEOUT_SECONDS, or less by the deadline."""
    if deadline is None:
        return QUERY_TIMEOUT_SECONDS
    left = deadline - time.monotonic()
    if left <= 0.05:
        raise ConnectorError("no time was left to count tickets")
    return min(QUERY_TIMEOUT_SECONDS, left)


def _default_connect(seconds_left: float) -> Connect:
    from app.config import get_settings

    return connect_to(get_settings().tickets_database_url, connect_timeout=seconds_left)


def _limit(tickets: Connection, ends: float) -> None:
    """Give the next statement only the time left before `ends`, or give up if there is none."""
    left = ends - time.monotonic()
    if left <= 0.05:
        raise ConnectorError("no time was left to count tickets")
    tickets.execute(
        text("SELECT set_config('statement_timeout', :ms, true)"), {"ms": str(int(left * 1000))}
    )


# The group column and every filter come from these fixed fragments; values are bound.
_GROUP_SQL = {"status": "status", "priority": "priority", None: "'total'"}


def _tickets(
    tickets: Connection,
    metric: Metric,
    params: _Params,
    source: Source,
    levels: tuple[Sensitivity, ...],
    window: tuple[datetime, datetime] | None,
    ends: float,
) -> dict[str, str]:
    """{ticket id: group} for one tickets source's team, only tickets at `levels`.

    A source ingestion would refuse (no team, a team with no tickets at all, card M4-07) is
    refused here too: a misconfigured source must not be reported as zero tickets."""
    team = (source.config or {}).get("department")
    if not isinstance(team, str) or not TEAM.fullmatch(team):
        raise ConnectorError(f"tickets source {source.name!r} has no valid team setting")
    _limit(tickets, ends)
    if not tickets.scalar(_TEAM_EXISTS, {"team": team}):
        raise ConnectorError(f"the ticket system has no tickets for {source.name!r}'s team")
    where = [
        "department = :team",
        # The ticket's level as ingestion derives it: its label, else the source default, else
        # restricted (pipeline.derive_sensitivity).
        "COALESCE(sensitivity, CAST(:source_default AS text), 'restricted') = ANY(:levels)",
    ]
    values: dict[str, object] = {
        "team": team,
        "source_default": source.default_sensitivity.value if source.default_sensitivity else None,
        "levels": [level.value for level in levels],
    }
    status = getattr(params, "status", None)
    if status is not None:
        where.append("status = ANY(:statuses)")
        values["statuses"] = list(STATUS_FILTERS[status])
    priority = getattr(params, "priority", None)
    if priority is not None:
        where.append("priority = :priority")
        values["priority"] = priority
    if isinstance(params, WindowParams) and window is not None:
        column = "created_at" if params.event == "opened" else "closed_at"
        where.append(f"{column} >= :since AND {column} < :until")
        values["since"], values["until"] = window
    group = _GROUP_SQL[metric.group_by]
    sql = text(
        f"SELECT id, {group} AS grp FROM ticketing.tickets "  # noqa: S608 - fixed parts
        f"WHERE {' AND '.join(where)}"
    )
    _limit(tickets, ends)
    return {row.id: row.grp for row in tickets.execute(sql, values)}


_TEAM_EXISTS = text("SELECT EXISTS (SELECT 1 FROM ticketing.tickets WHERE department = :team)")


def _ordered(metric: Metric, tally: Mapping[str, int]) -> tuple[tuple[str, int], ...]:
    if metric.group_by == "status":
        return tuple((s, tally.get(s, 0)) for s in STATUSES)
    if metric.group_by == "priority":
        return tuple((p, tally.get(p, 0)) for p in PRIORITIES)
    return ()  # a single total, shown as "Total"
