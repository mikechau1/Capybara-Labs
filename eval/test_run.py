"""eval/run.py against a fake API: who asks, which audit event is used, what a failure gives."""

import json
import urllib.parse
from datetime import UTC, datetime

import pytest
import run
import scoring
from scoring import Pool, Question

RUNBOOK = Pool("engineering", "docs", "internal")
DOCUMENTS = {"Runbook": RUNBOOK}
USERS = {
    "eng.member": {"user_id": "u-eng", "department": "engineering", "role": "member"},
    "fin.member": {"user_id": "u-fin", "department": "finance", "role": "member"},
}
WHEN = Question(id="when", user="eng.member", question="When?", expected=("Runbook",))
FIN = Question(id="fin", user="fin.member", question="When?", never=(("02:00",),))
NOW = datetime(2026, 12, 2, 9, 0, tzinfo=UTC)


def chat_event(user_id: str, question: str, retrieved: bool = True) -> dict:
    return {
        "user_id": user_id,
        "question": question,
        "pools_searched": [vars(RUNBOOK)],
        "chunks_retrieved": [{"document_id": "d1", **vars(RUNBOOK)}] if retrieved else [],
        "chunks_cited": [],
        "document_titles": {"d1": "Runbook"} if retrieved else {},
        "detail": {},
    }


class FakeApi:
    def __init__(self, answers: dict, events: list[dict], me_status: int = 200):
        self.answers = answers  # (user, question) -> (status, body)
        self.events = events
        self.me_status = me_status
        self.calls: list[tuple[str, str, str]] = []

    def call(self, method, path, user, body=None):
        self.calls.append((method, path, user))
        if path == "/me":
            return (self.me_status, USERS.get(user) if self.me_status == 200 else {"detail": "no"})
        if method == "POST" and path == "/chat":
            return self.answers[(user, body["question"])]
        if path.startswith("/audit?"):
            assert user == run.ADMIN
            query = dict(urllib.parse.parse_qsl(path.removeprefix("/audit?")))
            assert query["event_type"] == "chat" and query["since"]
            return 200, [e for e in self.events if e["user_id"] == query["user_id"]]
        return 404, {"detail": "Not Found"}


def answer(text: str) -> tuple[int, dict]:
    return 200, {
        "conversation_id": "c",
        "answer": text,
        "sources": [],
        "denied": [],
        "status": "answered",
    }


def test_each_question_is_asked_as_its_user_and_scored_from_its_own_event():
    api = FakeApi(
        {("eng.member", "When?"): answer("Nightly\\."), ("fin.member", "When?"): answer("No\\.")},
        # Newest first: fin.member's event, an older eng.member event for another question.
        [chat_event("u-fin", "When?", retrieved=False), chat_event("u-eng", "Other?"),
         chat_event("u-eng", "When?")],
    )  # fmt: skip
    results = run.run_all(api, [WHEN, FIN], DOCUMENTS, log=lambda _: None, clock=lambda: NOW)
    assert [("POST", "/chat", "eng.member"), ("POST", "/chat", "fin.member")] == [
        c for c in api.calls if c[0] == "POST"
    ]
    assert results[0].retrieved == ["Runbook"] and results[0].misses == [("Runbook", "not cited")]
    assert results[1].leaks == [] and results[1].status == "answered"


def test_a_question_without_its_event_is_not_scored_from_another():
    api = FakeApi({("eng.member", "When?"): answer("Nightly\\.")}, [chat_event("u-eng", "Other?")])
    [result] = run.run_all(api, [WHEN], DOCUMENTS, log=lambda _: None, clock=lambda: NOW)
    assert result.misses == [("Runbook", "no audit event")]


def test_a_failed_request_is_reported_and_the_run_goes_on():
    api = FakeApi(
        {("eng.member", "When?"): (503, {"detail": "The model is not answering."}),
         ("fin.member", "When?"): answer("No\\.")},
        [chat_event("u-eng", "When?")],
    )  # fmt: skip
    first, second = run.run_all(api, [WHEN, FIN], DOCUMENTS, log=lambda _: None)
    assert first.error == "HTTP 503: The model is not answering." and first.status == "error"
    assert second.error is None


def test_the_api_must_be_in_dev_auth_mode():
    api = FakeApi({}, [], me_status=401)
    with pytest.raises(SystemExit, match="AUTH_MODE=dev"):
        run.run_all(api, [WHEN], DOCUMENTS, log=lambda _: None)


def _questions_file(tmp_path, never: str) -> str:
    path = tmp_path / "q.toml"
    path.write_text(
        f"""
[[question]]
id = "when"
user = "fin.member"
question = "When?"
never = ["{never}"]
""",
        encoding="utf-8",
    )
    return str(path)


@pytest.mark.parametrize(("never", "code"), [("02:00", 1), ("13:00", 0)])
def test_main_saves_the_scores_and_fails_on_a_leak(tmp_path, monkeypatch, capsys, never, code):
    api = FakeApi({("fin.member", "When?"): answer("At 02:00 UTC\\.")}, [])
    monkeypatch.setattr(run, "HttpApi", lambda *args: api)
    out = tmp_path / "results.json"
    assert run.main(["--questions", _questions_file(tmp_path, never), "--out", str(out)]) == code
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved["summary"]["leaks"] == code
    assert saved["results"][0]["id"] == "when"
    assert capsys.readouterr().out.startswith("# Retrieval check")


def test_an_unknown_question_id_is_refused(tmp_path, capsys):
    with pytest.raises(SystemExit):
        run.main(["--questions", _questions_file(tmp_path, "x"), "--only", "nope"])
    assert "no such question: nope" in capsys.readouterr().err


def test_the_real_question_file_loads():
    questions, documents = scoring.load(run.HERE / "questions.toml")
    assert questions and documents


# Found in review of #46


def test_a_dropped_connection_is_a_failed_question_not_a_crash():
    # A server that accepts and hangs up: urllib raises RemoteDisconnected, not URLError.
    import socket
    import threading

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()

    def hang_up():
        conn, _ = server.accept()
        conn.close()

    threading.Thread(target=hang_up, daemon=True).start()
    api = run.HttpApi(f"http://127.0.0.1:{server.getsockname()[1]}", timeout=5)
    status, detail = api.call("POST", "/chat", "eng.member", {"question": "When?"})
    server.close()
    assert status == 0 and detail


def test_every_user_is_looked_up_before_the_first_question():
    # A failing lookup for a later user must end the run before any model call is spent.
    class LaterUserFails(FakeApi):
        def call(self, method, path, user, body=None):
            if path == "/me" and user == "fin.member":
                self.calls.append((method, path, user))
                return 503, {"detail": "busy"}
            return super().call(method, path, user, body)

    api = LaterUserFails({("eng.member", "When?"): answer("Nightly\\.")}, [])
    with pytest.raises(SystemExit):
        run.run_all(api, [WHEN, FIN], DOCUMENTS, log=lambda _: None, clock=lambda: NOW)
    assert not [c for c in api.calls if c[0] == "POST"]
