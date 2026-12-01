"""The real model: Claude, through headless Claude Code (`claude -p`). Card M3-02 owns this file.

Why a CLI and not an SDK: the team runs on Claude subscription plans, and headless Claude Code
bills those plans instead of a pay-per-token API key. The reasons are in docs/llm-provider.md.

Each call starts one `claude -p` process:
- The system prompt and the messages come from `llm/prompts.py` (`plan_prompt`, `answer_prompt`),
  exactly as for any provider. The system prompt goes on the command line; the messages, which
  hold the question and document text, go on stdin, so they never show up in `ps`.
- `--json-schema` makes the reply a JSON object of the shape `parse_plan` / `parse_answer` read.
  The CLI returns it as `structured_output`; `result` (the text) is the fallback.
- No tools (`--tools ""`), no MCP servers, no slash commands, no saved session, and no setting
  sources (`--setting-sources ""`): no settings files, so no hooks or plugins, and no personal
  CLAUDE.md. Checked on 2026-12-01 with a marker line in ~/.claude/CLAUDE.md: with the flag the
  model never saw it; without it, it did.
- An empty temporary folder is the working directory, so no project CLAUDE.md or memory either.
- The child's environment is only PATH, what the login needs (see `_LOGIN_ENV`) and the
  credential, if any. DATABASE_URL and every other API secret stay in the API process.

Two ways to log in:
- The machine's own Claude Code login (the default: no credential set). Everyone on the team
  has Claude Code installed and logged in, so `LLM_PROVIDER=claude_code` is all it takes. The
  CLI reads its login from the user's home folder, which is why HOME is passed through.
- A credential, for machines without a login (Docker, CI, a server):
  CLAUDE_CODE_OAUTH_TOKEN (made by `claude setup-token`; a subscription plan's limits) or
  LLM_API_KEY (an Anthropic API key, billed per token). Then HOME and CLAUDE_CONFIG_DIR are an
  empty temporary folder too, so nothing of the machine's setup can be read at all.

Errors follow `llm/base.py`: a timeout, a CLI failure, a rate limit or an error reply raises
LLMUnavailable (RetryingLLM retries it once); a reply in the wrong shape raises LLMBadOutput.
Messages are fixed text, with no chained exception, so no model output or stderr reaches logs.

Each call logs its model, duration and token counts, never any content (card M3-02 "per-question
token use": one question makes a plan call and an answer call; the chat endpoint, M3-05, can sum
them per request).

Another CLI provider (for example Codex) would reuse `run_headless` and write its own adapter
next to this one.
"""

import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping
from typing import Any

from app.config import Settings
from app.modules.llm.base import (
    DraftAnswer,
    LLMUnavailable,
    Plan,
    Turn,
    parse_answer,
    parse_plan,
)
from app.modules.llm.prompts import Prompt, answer_prompt, plan_prompt
from app.modules.retrieval.gateway import RetrievedChunk

log = logging.getLogger(__name__)

# What the CLI needs to find the machine's own login and run, passed through only in that mode:
# the home folder (Linux and macOS, where the login and keychain live; Windows profile folders),
# a custom config folder, and the locale. Nothing here is an API secret.
_LOGIN_ENV = (
    "HOME",
    "USER",
    "LOGNAME",
    "CLAUDE_CONFIG_DIR",
    "XDG_CONFIG_HOME",
    "LANG",
    "LC_ALL",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "SYSTEMROOT",
)

# Keys of the CLI's JSON reply that are numbers about the call, safe to log.
_USAGE_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)


def run_headless(
    argv: list[str],
    stdin: str,
    env: Mapping[str, str],
    timeout: float,
    *,
    isolated: bool,
) -> subprocess.CompletedProcess[str]:
    """Run a model CLI once, with an empty temporary folder as its working directory.

    `isolated`: the folder is also HOME and CLAUDE_CONFIG_DIR (a credential is passed in `env`).
    Otherwise the login variables in `_LOGIN_ENV` are passed through, so the CLI uses the
    machine's own login. Either way the child gets PATH, those, and `env`, nothing else.
    Raises LLMUnavailable if the command can't start or doesn't finish within `timeout`; the
    process is killed then. A non-zero exit is returned, not raised: the caller decides.
    """
    with tempfile.TemporaryDirectory(prefix="capybara-llm-") as folder:
        if isolated:
            home = {"HOME": folder, "CLAUDE_CONFIG_DIR": folder}
        else:
            home = {name: os.environ[name] for name in _LOGIN_ENV if name in os.environ}
        child_env = {"PATH": os.environ.get("PATH", os.defpath), **home, **env}
        try:
            return subprocess.run(
                argv,
                input=stdin,
                capture_output=True,
                text=True,
                cwd=folder,
                env=child_env,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise LLMUnavailable("the model did not answer in time") from None
        except OSError:
            raise LLMUnavailable("the model command could not be started") from None


def render_messages(prompt: Prompt) -> str:
    """The prompt's messages as one text for stdin. A single message is sent as it is; earlier
    turns of a conversation are written out as a transcript before the last message."""
    *earlier, last = prompt.messages
    if not earlier:
        return last["content"]
    names = {"user": "User", "assistant": "Assistant"}
    transcript = "\n\n".join(f"{names[m['role']]}: {m['content']}" for m in earlier)
    return f"Earlier in this conversation:\n\n{transcript}\n\nCurrent message:\n\n{last['content']}"


class ClaudeCodeLLM:
    """`LLM` through headless Claude Code. Construct it with `Settings` (see `get_llm`)."""

    def __init__(self, settings: Settings, clock: Callable[[], float] = time.monotonic) -> None:
        command = shutil.which(settings.claude_code_command)
        if command is None:
            raise ValueError(
                f"LLM_PROVIDER=claude_code, but {settings.claude_code_command!r} is not installed "
                "or not on PATH. Install Claude Code, or set LLM_PROVIDER=stub."
            )
        self.command = command
        self.model = settings.llm_model
        self.timeout_seconds = settings.llm_timeout_seconds
        self._clock = clock
        # No credential: the machine's own Claude Code login (the usual case).
        self._credential: dict[str, str] = {}
        if settings.claude_code_oauth_token:
            token = settings.claude_code_oauth_token.get_secret_value()
            self._credential = {"CLAUDE_CODE_OAUTH_TOKEN": token}
        elif settings.llm_api_key:
            self._credential = {"ANTHROPIC_API_KEY": settings.llm_api_key.get_secret_value()}

    def plan(
        self,
        question: str,
        pool_descriptions: dict[str, str],
        metrics: dict[str, str],
        *,
        deadline: float | None = None,
    ) -> Plan:
        reply = self._call(
            "plan", plan_prompt(question, pool_descriptions, metrics), Plan, deadline
        )
        return parse_plan(reply, pool_descriptions)

    def answer(
        self,
        question: str,
        chunks: list[RetrievedChunk],
        history: list[Turn],
        *,
        deadline: float | None = None,
    ) -> DraftAnswer:
        reply = self._call(
            "answer", answer_prompt(question, chunks, history), DraftAnswer, deadline
        )
        return parse_answer(reply)

    def _timeout(self, deadline: float | None) -> float:
        if deadline is None:
            return self.timeout_seconds
        left = deadline - self._clock()
        if left <= 0:
            raise LLMUnavailable("no time left for the model call")
        return min(self.timeout_seconds, left)

    def _argv(self, prompt: Prompt, shape: type[Plan] | type[DraftAnswer]) -> list[str]:
        return [
            self.command,
            "--print",
            "--output-format",
            "json",
            "--model",
            self.model,
            "--tools",
            "",
            "--strict-mcp-config",
            "--setting-sources",
            "",
            "--disable-slash-commands",
            "--no-session-persistence",
            "--system-prompt",
            prompt.system,
            "--json-schema",
            json.dumps(shape.model_json_schema()),
        ]

    def _call(
        self,
        operation: str,
        prompt: Prompt,
        shape: type[Plan] | type[DraftAnswer],
        deadline: float | None,
    ) -> str | dict[str, Any]:
        """The reply's JSON object (or its text) for parse_plan / parse_answer."""
        timeout = self._timeout(deadline)
        started = self._clock()
        done = run_headless(
            self._argv(prompt, shape),
            render_messages(prompt),
            {**self._credential, "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"},
            timeout,
            isolated=bool(self._credential),
        )
        try:
            envelope = json.loads(done.stdout)
        except ValueError:
            envelope = None
        if not isinstance(envelope, dict):
            # No reply at all: the CLI failed before asking the model. stderr may quote the
            # prompt, so it is never logged or raised.
            log.warning(
                "LLM %s failed", operation, extra={"model": self.model, "exit": done.returncode}
            )
            raise LLMUnavailable("the model command failed")
        status = envelope.get("api_error_status")
        if done.returncode != 0 or envelope.get("is_error") or envelope.get("subtype") != "success":
            log.warning(
                "LLM %s failed",
                operation,
                extra={
                    "model": self.model,
                    "exit": done.returncode,
                    "api_error_status": status if isinstance(status, int) else None,
                },
            )
            raise LLMUnavailable("the model returned an error")
        usage = envelope.get("usage") if isinstance(envelope.get("usage"), dict) else {}
        log.info(
            "LLM %s",
            operation,
            extra={
                "model": self.model,
                "duration_ms": round((self._clock() - started) * 1000),
                **{key: usage.get(key) for key in _USAGE_KEYS if isinstance(usage.get(key), int)},
            },
        )
        structured = envelope.get("structured_output")
        if isinstance(structured, dict):
            return structured
        result = envelope.get("result")
        return result if isinstance(result, str) else ""
