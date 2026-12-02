"""eval/scoring.py, on made-up replies and audit events. Card M5-01."""

import pytest
import scoring
from scoring import Pool, Question

ENG_MEMBER = {"user_id": "u-1", "department": "engineering", "role": "member", "is_admin": False}
RUNBOOK = Pool("engineering", "docs", "internal")
HOLD = Pool("finance", "docs", "internal")
HANDBOOK = Pool("engineering", "docs", "public")
DOCUMENTS = {"Runbook": RUNBOOK, "Hold": HOLD, "Handbook": HANDBOOK}
ASK = Question(id="q", user="eng.member", question="When?", expected=("Runbook",))


def reply(answer="Nightly [1]\\.", sources=("Runbook",), denied=(), status="answered") -> dict:
    return {
        "conversation_id": "c",
        "answer": answer,
        "sources": [{"number": i, "title": t} for i, t in enumerate(sources, 1)],
        "denied": [{"department": d, "source_type": t} for d, t in denied],
        "status": status,
    }


def event(retrieved=("Runbook",), searched=(RUNBOOK,), cited=(RUNBOOK,), detail=None) -> dict:
    ids = {title: f"doc-{i}" for i, title in enumerate(DOCUMENTS)}
    return {
        "question": "When?",
        "pools_searched": [vars(p) for p in searched],
        "chunks_retrieved": [{"document_id": ids[t], **vars(DOCUMENTS[t])} for t in retrieved],
        "chunks_cited": [vars(p) for p in cited],
        "document_titles": {ids[t]: t for t in retrieved},
        "detail": detail or {},
    }


def score(question=ASK, response=None, audit=None, ingested=None, **kwargs) -> scoring.Result:
    response = reply() if response is None else response
    audit = event() if audit is None else audit
    return scoring.score(question, ENG_MEMBER, response, audit, DOCUMENTS, ingested, **kwargs)


# Retrieval, and why a document was missed


def test_a_document_retrieved_and_cited_is_a_hit():
    result = score()
    assert result.retrieved == ["Runbook"] and result.cited == ["Runbook"]
    assert result.misses == [] and result.citation_problems == []


def test_a_document_retrieved_but_not_cited_was_not_cited():
    result = score(response=reply(answer="Nightly\\.", sources=()), audit=event(cited=()))
    assert result.retrieved == ["Runbook"] and result.cited == []
    assert result.misses == [("Runbook", "not cited")]


def test_a_document_whose_pool_was_never_searched_is_a_bad_plan():
    result = score(audit=event(retrieved=(), searched=(HOLD,), cited=()))
    assert result.misses == [("Runbook", "bad plan")]


def test_a_document_whose_pool_was_searched_but_didnt_rank_is_bad_chunking():
    result = score(audit=event(retrieved=("Handbook",), searched=(RUNBOOK, HANDBOOK), cited=()))
    assert result.misses == [("Runbook", "bad chunking")]


def test_a_broad_search_never_blames_the_plan():
    # A broad search records only the pools its chunks came from (M3-05's follow-up).
    detail = {"pools_searched_broadly": 9}
    result = score(audit=event(retrieved=(), searched=(), cited=(), detail=detail))
    assert result.misses == [("Runbook", "bad chunking")]


def test_a_document_not_in_the_database_is_missing_data():
    audit = event(retrieved=(), searched=(RUNBOOK,), cited=())
    assert score(audit=audit, ingested={"Hold"}).misses == [("Runbook", "missing data")]
    assert score(audit=audit, ingested={"Runbook"}).misses == [("Runbook", "bad chunking")]


def test_without_an_audit_event_nothing_is_guessed():
    result = scoring.score(ASK, ENG_MEMBER, reply(), None, DOCUMENTS)
    assert result.misses == [("Runbook", "no audit event")]


# Citations


def test_a_marker_without_a_source_is_an_invalid_citation():
    # [2] has no source; \[3\] is a bracket the model wrote, escaped, so not a marker.
    result = score(response=reply(answer="Nightly [1] or [2], see \\[3\\]\\."))
    assert result.citation_problems == ["[2] has no source"]


def test_citing_a_chunk_the_asker_cant_read_is_invalid():
    result = score(audit=event(cited=(RUNBOOK, HOLD)))
    assert result.citation_problems == ["cites a finance/docs/internal chunk the asker can't read"]


# Facts and leaks


@pytest.mark.parametrize(
    ("answer", "words", "found"),
    [
        ("The budget is 4\\.5 percent\\.", ("4.5",), True),  # markdown escapes are undone
        ("The budget is 14\\.5 percent\\.", ("4.5",), False),  # whole words only
        ("The budget is 4\\.55 percent\\.", ("4.5",), False),
        ("Look\\-alike northwind\\-hosting\\.co\\.", ("northwind-hosting.co",), True),
        ("Moved to V03 tonight\\.", ("version 03", "v03"), True),  # any alternative, any case
        ("Moved to v033 tonight\\.", ("version 03", "v03"), False),
    ],
)
def test_facts_are_whole_words_in_the_answers_plain_text(answer, words, found):
    question = Question(id="q", user="eng.member", question="?", facts=(words,))
    assert score(question, reply(answer=answer, sources=())).facts_found == int(found)


def test_a_never_word_in_the_answer_is_a_leak():
    question = Question(id="q", user="eng.member", question="?", never=(("412,800",), ("37",)))
    result = score(question, reply(answer="About 412,800 dollars\\.", sources=()))
    assert result.leaks == ["412,800"]


# Denials and ticket counts


def test_every_expected_denial_must_be_shown():
    question = Question(
        id="q", user="eng.member", question="?", denied=("finance/docs", "finance/tickets")
    )
    shown = reply(denied=[("finance", "docs"), ("finance", "discord")])
    result = score(question, shown)
    assert result.denied_missing == ["finance/tickets"]
    assert result.denied_extra == ["finance/discord"]


@pytest.mark.parametrize(
    ("detail", "ok"),
    [
        ({"metric": {"name": "ticket_count_by_status"}}, True),
        ({"metric": {"name": "tickets_opened_or_closed"}}, False),
        ({}, False),
    ],
)
def test_a_ticket_count_needs_a_fitting_metric(detail, ok):
    question = Question(id="q", user="eng.member", question="?", metric=("ticket_count_by_status",))
    result = score(question, audit=event(detail=detail))
    assert result.metric_ok is ok
    assert result.misses == ([] if ok else [("ticket count", "bad plan")])


def test_a_failed_request_still_scores_retrieval_but_not_the_answer():
    question = Question(
        id="q", user="eng.member", question="?", expected=("Runbook",), facts=(("02:00",),)
    )
    result = scoring.score(question, ENG_MEMBER, None, event(), DOCUMENTS, error="HTTP 503: x")
    assert result.status == "error" and result.retrieved == ["Runbook"]
    assert result.misses == [] and result.facts_found == 0
    summary = scoring.summarize([result])
    assert summary["errors"] == 1 and summary["facts"] == (0, 0)  # not counted as wrong


# The demo's access rules


@pytest.mark.parametrize(
    ("department", "role", "pool", "readable"),
    [
        ("engineering", "member", "finance/docs/public", True),
        ("engineering", "member", "engineering/discord/internal", True),
        ("engineering", "member", "finance/docs/internal", False),
        ("engineering", "member", "engineering/docs/restricted", False),
        ("engineering", "manager", "engineering/docs/restricted", True),
        ("finance", "owner", "finance/tickets/restricted", True),
        ("finance", "owner", "engineering/docs/restricted", False),
        ("finance", "owner", "engineering/docs/internal", False),
    ],
)
def test_who_reads_what_without_grants(department, role, pool, readable):
    me = {"department": department, "role": role}
    assert scoring.can_read(me, Pool.parse(pool)) is readable


# The whole run


def test_the_summary_and_report():
    hit = score()
    missed = score(audit=event(retrieved=(), searched=(HOLD,), cited=()))
    no_docs = score(Question(id="q2", user="eng.member", question="?"))
    summary = scoring.summarize([hit, missed, no_docs])
    assert summary["hit"] == (1, 2) and summary["recall"] == (1, 2)
    assert summary["reasons"] == {"bad plan": 1}
    text = scoring.report(summary, [hit, missed, no_docs], label="stub")
    assert text.startswith("# Retrieval check: stub")
    hit_rate = "Retrieval hit rate (questions where an expected document was retrieved)"
    assert f"| {hit_rate} | 1/2 (50%) |" in text
    assert "| q | eng.member | Runbook | bad plan |" in text
    assert "| Ticket counts with a fitting metric | none asked |" in text


def test_a_file_with_mistakes_lists_them_all(tmp_path):
    path = tmp_path / "questions.toml"
    path.write_text(
        """
[[question]]
id = "a"
user = "eng.member"
question = "?"
expected = ["Nowhere"]
denied = ["finance"]

[[question]]
id = "a"
user = "eng.member"
question = "?"
colour = "blue"

[documents]
"Somewhere" = "finance/wiki/internal"
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError) as error:
        scoring.load(path)
    problems = str(error.value).splitlines()
    assert len(problems) == 4
    assert any("'Somewhere'" in p and "department/source_type/sensitivity" in p for p in problems)
    assert any("unknown keys ['colour']" in p for p in problems)
    assert any("no document 'Nowhere'" in p for p in problems)
    assert any("denied 'finance'" in p for p in problems)


# Found in review of #46

OPEN_FINANCE = Question(
    id="q",
    user="fin.member",
    question="How many open Finance tickets?",
    metric=(
        scoring.MetricChoice("ticket_count_by_status", (("department", "finance"),)),
        scoring.MetricChoice("ticket_count_by_department", (("status", "open"),)),
    ),
)


@pytest.mark.parametrize(
    ("used", "ok"),
    [
        ({"name": "ticket_count_by_status", "params": {"department": "finance"}}, True),
        ({"name": "ticket_count_by_department", "params": {"status": "Open"}}, True),
        # The right metric, but it ignores the question's filter: not a fitting count.
        ({"name": "ticket_count_by_department", "params": {}}, False),
        ({"name": "ticket_count_by_status"}, False),
        # An extra filter narrows the count, so it no longer answers the question.
        ({"name": "ticket_count_by_department", "params": {"status": "open", "priority": "low"}},
         False),
    ],
)  # fmt: skip
def test_a_ticket_count_must_also_use_the_questions_filters(used, ok):
    result = score(OPEN_FINANCE, audit=event(detail={"metric": used}))
    assert result.metric_ok is ok
    assert (("ticket count", "bad plan") in result.misses) is not ok


def test_a_ticket_count_without_its_audit_event_isnt_blamed_on_the_plan():
    result = scoring.score(OPEN_FINANCE, ENG_MEMBER, reply(), None, DOCUMENTS)
    assert result.misses == [("ticket count", "no audit event")]
    assert result.metric_ok is None  # unknown, not wrong


def test_metric_choices_load_from_the_file(tmp_path):
    path = tmp_path / "q.toml"
    path.write_text(
        '[[question]]\nid = "c"\nuser = "fin.member"\nquestion = "How many?"\n'
        'metric = ["ticket_count_by_department",'
        ' {name = "ticket_count_by_status", params = {department = "finance"}}]\n',
        encoding="utf-8",
    )
    [question], _ = scoring.load(path)
    assert question.metric == (
        scoring.MetricChoice("ticket_count_by_department"),
        scoring.MetricChoice("ticket_count_by_status", (("department", "finance"),)),
    )


# Follow-ups from the review of #46


def test_brackets_in_code_are_not_citations():
    # As the answer step writes it: inline code and a code block, unescaped, with one source.
    answer = "Read `rows[2]` first [1]\\.\n\n```python\nx = items[3]\n```\n\nThen stop\\."
    result = score(response=reply(answer=answer), audit=event())
    assert result.citation_problems == []
    assert scoring.markers(answer) == [1]


def test_a_marker_after_an_escaped_backslash_is_still_a_marker():
    assert scoring.markers("C:\\\\[2]") == [2]  # the text "C:\" then the marker [2]
    assert scoring.markers("\\[2\\]") == []  # brackets the model wrote: escaped, not a marker


def test_words_are_matched_as_the_answer_step_writes_them():
    # Word joiners around "@" and after ":", a line-break mark, a backtick written &#96;.
    answer = (
        "Mail ops\u2060\\@\u2060northwind\\-hosting\\.co\\\nor see flag\\:\u2060V03 "
        "and &#96;code&#96;\\."
    )
    text = scoring.plain(answer)
    assert scoring.mentions(text, ("ops@northwind-hosting.co",))
    assert scoring.mentions(text, ("flag:V03",))
    assert "hosting.co\nor see" in text  # the mark is gone, the line break stays
    assert "`code`" in text


def test_code_is_read_as_it_is():
    # Code isn't escaped by the answer step, so a backslash in it is the code's own.
    answer = 'Run `copy C:\\x\\_y` then\\:\n\n```\nprint("a\\_b")\n```'
    text = scoring.plain(answer)
    assert "copy C:\\x\\_y" in text and 'print("a\\_b")' in text
    assert "then:" in text  # the text around it is still unescaped


def test_the_cited_share_leaves_out_failed_requests():
    answered = score(response=reply(), audit=event())
    failed = score(response=None, audit=event(), error="503 busy")
    summary = scoring.summarize([answered, failed])
    assert summary["cited"] == (1, 1)  # the failed one isn't a missed citation
    assert summary["recall"] == (2, 2)  # but its retrieval still counts


def test_free_text_cannot_break_the_report_tables():
    failed = score(response=None, audit=None, error="422 [{'loc': 'a|b'},\n {'msg': 'x'}]")
    text = scoring.report(scoring.summarize([failed]), [failed], label="two\nlines | here")
    row = next(line for line in text.splitlines() if line.startswith("| q | eng.member | error"))
    assert row.count(" | ") == 3  # four cells, the "|" inside escaped
    assert "a\\|b" in row
    assert text.splitlines()[0] == "# Retrieval check: two lines \\| here"


def test_empty_params_means_a_count_with_no_filter(tmp_path):
    path = tmp_path / "q.toml"
    path.write_text(
        '[[question]]\nid = "c"\nuser = "fin.member"\nquestion = "How many in all?"\n'
        'metric = [{name = "ticket_count_by_department", params = {}}]\n',
        encoding="utf-8",
    )
    [question], _ = scoring.load(path)
    [choice] = question.metric
    assert choice.fits({"name": "ticket_count_by_department", "params": {}})
    assert not choice.fits({"name": "ticket_count_by_department", "params": {"status": "open"}})
