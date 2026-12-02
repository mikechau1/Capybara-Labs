"""Card M3-02: the Claude Code adapter (`llm/claude_code.py`).

The CLI is replaced by a fake `claude` script in a temporary folder. It records its arguments,
stdin, environment and working folder, and answers the way `mode.json` next to it says. The one
test that runs the real CLI is skipped unless LLM_LIVE_TEST=1 (it needs a credential in the
environment, see docs/llm-provider.md).
"""

import json
import logging
import os
import stat
import sys
import time
from pathlib import Path

import pytest

from app.config import Settings
from app.modules.llm import RetryingLLM, get_llm
from app.modules.llm.base import DraftAnswer, LLMBadOutput, LLMUnavailable, Plan, Turn
from app.modules.llm.claude_code import _LOGIN_ENV, ClaudeCodeLLM, render_messages
from app.modules.llm.prompts import ANSWER_RULES, PLAN_RULES, Prompt
from app.modules.retrieval.gateway import RetrievedChunk
from app.shared.types import Sensitivity, SourceType

POOLS = {
    "engineering/docs": "Engineering documents",
    "finance/tickets": "Finance tickets: payment and vendor issues",
}
PLAN = {
    "sub_queries": [
        {"query": "vendor payments", "department": "finance", "source_type": "tickets"}
    ],
    "metric": None,
    "metric_params": {},
}
ANSWER = {"text": "37 invoices are on hold [1].", "cited": [1]}
CHUNK = RetrievedChunk(
    chunk_id="c-1",
    document_id="d-1",
    text="SECRET-CHUNK 37 invoices are on hold.",
    document_title="Q4 vendor payments hold",
    department="finance",
    source_type=SourceType.DOCS,
    sensitivity=Sensitivity.INTERNAL,
    link="https://docs.example.com/1",
)

FAKE_CLI = """\
#!{python}
import json, os, pathlib, sys, time
here = pathlib.Path(__file__).parent
mode = json.loads((here / "mode.json").read_text())
call = {{"argv": sys.argv[1:], "stdin": sys.stdin.read(), "env": dict(os.environ),
        "cwd": os.getcwd(), "cwd_files": os.listdir(".")}}
with open(here / "calls.jsonl", "a") as log:
    log.write(json.dumps(call) + "\\n")
time.sleep(mode.get("sleep", 0))
sys.stderr.write(mode.get("stderr", ""))
sys.stdout.write(mode["stdout"])
sys.exit(mode.get("exit", 0))
"""


def envelope(structured=None, result="", **fields) -> str:
    reply = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": result,
        "usage": {
            "input_tokens": 2,
            "output_tokens": 139,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 2163,
        },
        "duration_ms": 2000,
        "api_error_status": None,
    }
    if structured is not None:
        reply["structured_output"] = structured
    reply.update(fields)
    return json.dumps(reply)


class FakeCli:
    def __init__(self, folder: Path) -> None:
        folder.mkdir()
        self.path = folder / "claude"
        self.path.write_text(FAKE_CLI.format(python=sys.executable), encoding="utf-8")
        self.path.chmod(self.path.stat().st_mode | stat.S_IXUSR)
        self.reply(envelope(PLAN))

    def reply(self, stdout: str, **mode) -> None:
        (self.path.parent / "mode.json").write_text(json.dumps({"stdout": stdout, **mode}))

    @property
    def calls(self) -> list[dict]:
        log = self.path.parent / "calls.jsonl"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]


@pytest.fixture
def cli(tmp_path: Path) -> FakeCli:
    return FakeCli(tmp_path / "bin")


def settings(cli: FakeCli, **fields) -> Settings:
    values = {
        "environment": "test",
        "llm_provider": "claude_code",
        "claude_code_command": str(cli.path),
        "llm_timeout_seconds": 5,
    } | fields
    return Settings(**values)


def flag(argv: list[str], name: str) -> str:
    return argv[argv.index(name) + 1]


# Both operations


def test_plan_sends_the_planner_prompt_and_reads_the_structured_reply(cli):
    plan = ClaudeCodeLLM(settings(cli)).plan("Why are vendor payments late?", POOLS, {})

    assert plan == Plan.model_validate(PLAN)
    [call] = cli.calls
    assert flag(call["argv"], "--system-prompt") == PLAN_RULES
    assert flag(call["argv"], "--model") == "claude-opus-5-5"
    assert json.loads(flag(call["argv"], "--json-schema")) == Plan.model_json_schema()
    assert "Why are vendor payments late?" in call["stdin"]
    assert "finance/tickets" in call["stdin"]


def test_answer_sends_the_answer_prompt_with_history_and_reads_the_reply(cli):
    cli.reply(envelope(ANSWER))
    history = [Turn(role="user", text="Hi there"), Turn(role="assistant", text="Hello.")]

    draft = ClaudeCodeLLM(settings(cli)).answer("What is on hold?", [CHUNK], history)

    assert draft == DraftAnswer.model_validate(ANSWER)
    [call] = cli.calls
    assert flag(call["argv"], "--system-prompt") == ANSWER_RULES
    assert json.loads(flag(call["argv"], "--json-schema")) == DraftAnswer.model_json_schema()
    stdin = call["stdin"]
    assert stdin.index("User: Hi there") < stdin.index("Assistant: Hello.")
    assert stdin.index("Assistant: Hello.") < stdin.index("BEGIN SOURCES")
    assert "SECRET-CHUNK" in stdin and "What is on hold?" in stdin


def test_the_text_reply_is_used_when_there_is_no_structured_one(cli):
    cli.reply(envelope(result=json.dumps(ANSWER)))
    assert ClaudeCodeLLM(settings(cli)).answer("q", [CHUNK], []).cited == [1]


def test_a_single_message_goes_to_stdin_as_it_is():
    prompt = Prompt(system="s", messages=[{"role": "user", "content": "only this"}])
    assert render_messages(prompt) == "only this"


# Isolation: no tools, no local setup, nothing from the parent's environment


def _assert_locked_down(argv: list[str]) -> None:
    assert argv[0] == "--print" and flag(argv, "--output-format") == "json"
    assert flag(argv, "--tools") == ""
    # No setting sources: no settings, hooks or plugins, and no personal ~/.claude/CLAUDE.md.
    assert flag(argv, "--setting-sources") == ""
    for option in ("--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence"):
        assert option in argv
    assert "--bare" not in argv  # bare mode refuses plan (OAuth) logins


IGNORED = {"PWD", "SHLVL", "_", "LC_CTYPE"}  # set by the shell that runs the fake script


def test_by_default_the_cli_uses_the_machines_own_login(cli, monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USER", "dev")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql://secret@db/x")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "parent-key")  # not a setting: never passed on
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)  # this one *is* a setting

    ClaudeCodeLLM(settings(cli)).plan("q", POOLS, {})

    [call] = cli.calls
    _assert_locked_down(call["argv"])
    env = call["env"]
    # The login lives in the real home folder; no credential and no API secret is passed.
    assert env["HOME"] == str(home) and env["USER"] == "dev"
    allowed = {"PATH", *_LOGIN_ENV, "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"}
    assert set(env) - IGNORED <= allowed
    for secret in ("DATABASE_URL", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
        assert secret not in env
    # The working folder is still an empty throwaway one, never the home folder.
    assert call["cwd"] != str(home) and call["cwd_files"] == []
    assert not Path(call["cwd"]).exists()


def test_a_custom_claude_config_folder_is_passed_through(cli, monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    ClaudeCodeLLM(settings(cli)).plan("q", POOLS, {})
    assert cli.calls[0]["env"]["CLAUDE_CONFIG_DIR"] == str(tmp_path / "claude-config")


@pytest.mark.parametrize("blank", [{"claude_code_oauth_token": ""}, {"llm_api_key": ""}])
def test_a_blank_credential_means_the_machines_own_login(cli, monkeypatch, blank):
    monkeypatch.setenv("HOME", "/home/someone")
    ClaudeCodeLLM(settings(cli, **blank)).plan("q", POOLS, {})
    env = cli.calls[0]["env"]
    assert env["HOME"] == "/home/someone"
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env and "ANTHROPIC_API_KEY" not in env


def test_with_a_token_the_cli_sees_nothing_of_the_machine(cli, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://secret@db/x")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "parent-key")

    ClaudeCodeLLM(settings(cli, claude_code_oauth_token="oauth-token-1")).plan("q", POOLS, {})

    [call] = cli.calls
    argv = call["argv"]
    assert argv[0] == "--print" and flag(argv, "--output-format") == "json"
    assert flag(argv, "--tools") == ""
    assert flag(argv, "--setting-sources") == ""
    for option in ("--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence"):
        assert option in argv
    assert "--bare" not in argv  # bare mode refuses plan (OAuth) logins
    # Only PATH, the folder variables and the credential reach the child.
    env = call["env"]
    assert set(env) - IGNORED == {
        "PATH",
        "HOME",
        "CLAUDE_CONFIG_DIR",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
    }
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "oauth-token-1"
    # An empty throwaway folder is the working folder, HOME and config folder.
    assert env["HOME"] == env["CLAUDE_CONFIG_DIR"] == call["cwd"]
    assert call["cwd_files"] == []
    assert not Path(call["cwd"]).exists()  # removed afterwards


def test_an_api_key_is_passed_as_anthropic_api_key(cli):
    llm = ClaudeCodeLLM(settings(cli, claude_code_oauth_token=None, llm_api_key="api-key-1"))
    llm.plan("q", POOLS, {})
    env = cli.calls[0]["env"]
    assert env["ANTHROPIC_API_KEY"] == "api-key-1"
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env


def test_the_question_never_goes_on_the_command_line(cli):
    cli.reply(envelope(ANSWER))
    ClaudeCodeLLM(settings(cli)).answer("SECRET-QUESTION", [CHUNK], [])
    argv = " ".join(cli.calls[0]["argv"])
    assert "SECRET-QUESTION" not in argv and "SECRET-CHUNK" not in argv


# Failures


def _raises_cleanly(error, *secrets: str) -> None:
    for secret in secrets:
        assert secret not in str(error.value)
    # No chained error: a chained one could carry the CLI's output into logged tracebacks.
    assert error.value.__cause__ is None
    assert error.value.__context__ is None or error.value.__suppress_context__


def test_a_slow_model_is_cut_off_at_the_timeout(cli):
    cli.reply(envelope(PLAN), sleep=5)
    started = time.monotonic()
    with pytest.raises(LLMUnavailable) as error:
        ClaudeCodeLLM(settings(cli, llm_timeout_seconds=0.5)).plan("q", POOLS, {})
    assert time.monotonic() - started < 3
    _raises_cleanly(error)


def test_the_deadline_shortens_the_timeout(cli):
    cli.reply(envelope(PLAN), sleep=5)
    started = time.monotonic()
    with pytest.raises(LLMUnavailable):
        ClaudeCodeLLM(settings(cli, llm_timeout_seconds=8)).plan(
            "q", POOLS, {}, deadline=time.monotonic() + 0.5
        )
    assert time.monotonic() - started < 3


def test_no_time_left_means_no_call(cli):
    with pytest.raises(LLMUnavailable):
        ClaudeCodeLLM(settings(cli)).plan("q", POOLS, {}, deadline=time.monotonic() - 1)
    assert cli.calls == []


def test_a_failed_command_raises_without_its_output(cli):
    cli.reply("SECRET-STDOUT not json", exit=1, stderr="SECRET-STDERR quoting the prompt")
    with pytest.raises(LLMUnavailable) as error:
        ClaudeCodeLLM(settings(cli)).plan("q", POOLS, {})
    _raises_cleanly(error, "SECRET")


@pytest.mark.parametrize(
    "reply",
    [
        envelope(result="SECRET rate limited", is_error=True, api_error_status=429),
        envelope(result="SECRET overloaded", subtype="error_during_execution"),
        envelope(PLAN, is_error=True),
    ],
)
def test_an_error_reply_is_unavailable_and_never_quoted(cli, reply):
    cli.reply(reply)
    with pytest.raises(LLMUnavailable) as error:
        ClaudeCodeLLM(settings(cli)).plan("q", POOLS, {})
    _raises_cleanly(error, "SECRET")


def test_an_error_reply_with_exit_status_zero_is_still_an_error(cli):
    cli.reply(envelope(result="x", is_error=True), exit=0)
    with pytest.raises(LLMUnavailable):
        ClaudeCodeLLM(settings(cli)).answer("q", [CHUNK], [])


def test_a_non_zero_exit_is_an_error_even_with_a_good_reply(cli):
    cli.reply(envelope(PLAN), exit=1)
    with pytest.raises(LLMUnavailable):
        ClaudeCodeLLM(settings(cli)).plan("q", POOLS, {})


@pytest.mark.parametrize(
    "structured",
    [
        {"sub_queries": [{"query": "q", "department": "legal"}]},  # a pool it wasn't given
        {"sub_queries": []},
    ],
)
def test_a_plan_in_the_wrong_shape_is_bad_output(cli, structured):
    cli.reply(envelope(structured))
    with pytest.raises(LLMBadOutput):
        ClaudeCodeLLM(settings(cli)).plan("q", POOLS, {})


def test_an_answer_in_the_wrong_shape_is_bad_output(cli):
    cli.reply(envelope(result="SECRET plain text, not JSON"))
    with pytest.raises(LLMBadOutput) as error:
        ClaudeCodeLLM(settings(cli)).answer("q", [CHUNK], [])
    _raises_cleanly(error, "SECRET")


def test_a_missing_command_is_refused_when_the_adapter_is_built(cli, tmp_path):
    with pytest.raises(ValueError, match="LLM_PROVIDER=stub"):
        ClaudeCodeLLM(settings(cli, claude_code_command=str(tmp_path / "no-such-claude")))


# Logs: token use, never content


def test_each_call_logs_its_token_use_and_no_content(cli, caplog):
    caplog.set_level(logging.DEBUG, logger="app.modules.llm")
    cli.reply(envelope(ANSWER))

    llm = ClaudeCodeLLM(settings(cli, claude_code_oauth_token="oauth-token-1"))
    llm.answer("SECRET-QUESTION", [CHUNK], [])

    [record] = [r for r in caplog.records if r.getMessage() == "LLM answer"]
    assert record.model == "claude-opus-5-5"
    assert (record.input_tokens, record.output_tokens) == (2, 139)
    assert record.cache_creation_input_tokens == 2163
    assert isinstance(record.duration_ms, int)
    for logged in caplog.records:
        text = logged.getMessage() + json.dumps(
            {k: str(v) for k, v in logged.__dict__.items() if k not in {"args", "msg"}}
        )
        assert "SECRET" not in text
        assert "oauth-token-1" not in text


def test_a_failure_logs_the_status_but_no_content(cli, caplog):
    caplog.set_level(logging.WARNING, logger="app.modules.llm")
    cli.reply(envelope(result="SECRET", is_error=True, api_error_status=529), exit=1)
    with pytest.raises(LLMUnavailable):
        ClaudeCodeLLM(settings(cli)).plan("q", POOLS, {})
    [record] = [r for r in caplog.records if r.getMessage() == "LLM plan failed"]
    assert (record.api_error_status, record.exit) == (529, 1)
    assert "SECRET" not in record.getMessage()


# Settings: switching between the stub and Claude is configuration only


def test_claude_code_is_chosen_by_the_setting_and_wrapped_in_the_retry(cli):
    llm = get_llm(settings(cli))
    assert isinstance(llm, RetryingLLM) and isinstance(llm.inner, ClaudeCodeLLM)
    assert llm.timeout_seconds == 5
    assert get_llm(Settings(environment="test")).inner.__class__.__name__ == "StubLLM"


def test_claude_code_needs_no_credential_in_the_settings():
    settings = Settings(environment="test", llm_provider="claude_code")
    assert settings.claude_code_oauth_token is None and settings.llm_api_key is None


def test_the_credential_never_shows_in_the_settings_repr(cli):
    assert "oauth-token-1" not in repr(settings(cli, claude_code_oauth_token="oauth-token-1"))


# The real CLI (opt-in)


@pytest.mark.skipif(os.environ.get("LLM_LIVE_TEST") != "1", reason="set LLM_LIVE_TEST=1")
def test_the_real_cli_plans_and_answers():
    """Runs headless Claude Code for real: the machine's own login, or a credential from the
    environment if one is set."""
    llm = get_llm(Settings(environment="test", llm_provider="claude_code"))
    plan = llm.plan("What's blocking the Q4 vendor payments?", POOLS, {})
    assert plan.sub_queries
    draft = llm.answer("What is on hold?", [CHUNK], [])
    assert draft.text and set(draft.cited) <= {1}
