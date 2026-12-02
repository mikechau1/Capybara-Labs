# LLM provider (card M3-02)

## Decision

**Claude, through the Claude Code CLI (`claude -p`), model `claude-opus-5-5`.**
The code is in `api/app/modules/llm/claude_code.py`. Set `LLM_PROVIDER=claude_code` to use it,
or `LLM_PROVIDER=stub` (the default) to go back to the stub. Nothing else changes.

## Why

- **Everyone already has it.** Each of us has Claude Code installed and logged in. The API runs
  the same CLI with the same login, so there is no key to hand around and no API bill. The calls
  count against the logged-in person's Claude plan, like their own use of Claude Code.
- **Structured output.** `--json-schema` makes Claude Code return a JSON object in the shape
  `parse_plan` and `parse_answer` read, under `structured_output`. Both operations are
  validated by the same parsers as every provider, so a malformed reply is `LLMBadOutput`.
- **Fast enough.** Measured on 2026-12-01 with the real planner and answer prompts
  (`plan_prompt`, and `answer_prompt` with three chunks), Claude Code 2.1.333:

  | Model | plan | answer |
  |---|---|---|
  | `claude-opus-5-5` | 2.3 s, 2.3 s | 3.4 s, 2.3 s |
  | sonnet | 2.3 s | 2.0 s |
  | haiku | 2.0 s | 3.5 s |

  Every call is well under `LLM_TIMEOUT_SECONDS=8`. So the M3-01 time budget (33 s worst case,
  under the UI's 60 s) holds even with the most capable model. `LLM_MODEL` picks another one.
- **A model per step.** Planning only routes the question, so it can use a cheaper model and
  less thinking than answering, which has to cite its sources. `LLM_PLAN_MODEL` and
  `LLM_ANSWER_MODEL` override `LLM_MODEL` for one step; `LLM_PLAN_EFFORT` and
  `LLM_ANSWER_EFFORT` (`low`, `medium`, `high`, `xhigh`, `max`) are passed as `--effort`. Empty
  means `LLM_MODEL` and the CLI's own effort. Each call's log line names its model and effort.

## Two ways to log in

| | When | What the CLI sees |
|---|---|---|
| **The machine's own login** (default) | Your laptop, with Claude Code logged in | Your home folder, for the login only. The flags below keep everything else of yours out |
| **A credential** (opt-in) | Docker, CI, a server: anywhere with no login | `CLAUDE_CODE_OAUTH_TOKEN` (from `claude setup-token`, plan limits) or `LLM_API_KEY` (an Anthropic API key, billed per token). Home and config folder are an empty temp folder |

## How it's kept safe

The model gets no tools and none of the machine's setup:

- **Flags:**
  - `--tools ""`: no tools;
  - `--strict-mcp-config`: no MCP servers;
  - `--disable-slash-commands`;
  - `--no-session-persistence`;
  - **`--setting-sources ""`**: no settings files, so no hooks and no plugins, and no personal
    `~/.claude/CLAUDE.md`.
- **Checked on 2026-12-01:**
  - A marker line was put in a real `~/.claude/CLAUDE.md`. With the flag, the model never saw
    it, and the call used the same input tokens as without the marker (567). Without the flag,
    it did see it (702 tokens).
  - `tests/test_llm_claude_code.py` fails if the flag is ever dropped.
- **Working folder:** each call runs in an empty temporary folder, so no project CLAUDE.md or
  memory applies.
- **Environment:** the CLI gets `PATH`, the variables it needs to find the login (home folder
  and locale; see `_LOGIN_ENV`), the network and certificate settings in `PASSED_THROUGH` (see
  "Proxies and certificates"; a proxy URL can hold its own password) and the credential if one
  is set. `DATABASE_URL` and every other API secret stay in the API process.
- **No secrets on the command line:** the question and document text go on stdin, so `ps`
  never shows them.
- **No `--bare`:** it refuses plan logins.
- **Logs:** errors carry fixed text and no chained exception, so stderr or a reply can't reach
  the logs. Each call logs its model, effort, duration and token counts only.
- **Earlier turns of a conversation** go to the CLI as one JSON array before the current
  message, and the system prompt says they are data. A stored answer can quote a document;
  as JSON it can't start a line that poses as a new message or a sources block.

## Errors and retries

| What happens | Error | Retried? |
|---|---|---|
| Timeout, CLI crash, 408, 429, 5xx | `LLMUnavailable` | Once, by `RetryingLLM` |
| The CLI can't fit the reply to the schema (`error_max_structured_output_retries`), or the reply has the wrong shape | `LLMBadOutput` | No; the planner falls back to a plain search |
| Any other 4xx: an expired login (401, 403) or a bad `LLM_MODEL` (400, 404). Also an error with no status whose text is about the login ("Not logged in", "Invalid API key", an expired OAuth token, "Unauthorized") | `LLMError` | No; logged as "refused: check the login and LLM_MODEL" |
| The `claude` command is missing, or is a `.cmd`/`.bat` shim (on Windows, cmd.exe would cut the multi-line prompt) | `LLMError` | No; logged with what to fix. The API still starts, and each question fails with "can't answer right now" |

The CLI would also retry 429 and 5xx on its own (10 times by default). The adapter sets
`CLAUDE_CODE_MAX_RETRIES=0`, so `RetryingLLM`'s one retry is the only one.

## Several questions at once

- **With the machine's own login,** every run writes your Claude Code state (`~/.claude.json`),
  and runs at the same time can corrupt it. So the calls of one API process take turns, in no
  set order: a question waits until no other call is running, and gives up (`LLMUnavailable`) if
  its time runs out first; the wait counts against its time. This doesn't cover other writers:
  run one API process (the default) on a login, and don't use your interactive Claude Code on
  the same login while a demo is running.
- **With a credential,** each run has its own empty home folder, so calls run side by side.

Text to and from the CLI is UTF-8 whatever the machine's locale, so a question in Japanese
works on Windows too.

**Proxies and certificates:** `HTTPS_PROXY`, `HTTP_PROXY`, `NO_PROXY`, `ALL_PROXY`,
`NODE_EXTRA_CA_CERTS`, `SSL_CERT_FILE` and `SSL_CERT_DIR` reach the CLI in both modes, as does
`SYSTEMROOT` on Windows. Logins that rely on Claude Code's own settings files (an `apiKeyHelper`,
Bedrock or Vertex) aren't supported: `--setting-sources ""` keeps those files out.

A working folder that can't be deleted after a call (a helper process the CLI left behind is
still writing in it, or holds it open on Windows) is left in the system's temporary folder; the
call's own result or error stands.

**Not handled yet (Windows):**
- A timeout kills `claude`, but a helper process the npm shim started can keep the pipes open,
  so the call can outlast its timeout. Point `CLAUDE_CODE_COMMAND` at `claude.exe`, which also
  avoids the `.cmd` shim above.
- `TEMP`, `TMP`, `COMSPEC`, `PATHEXT` and `CLAUDE_CODE_GIT_BASH_PATH` don't reach the CLI. Node
  and Claude Code use them on Windows, so a CLI that finds Git Bash through that variable exits
  at startup.
- With a credential, Node takes the home folder from `USERPROFILE`, which isn't the throwaway
  folder there (only `HOME` and `CLAUDE_CONFIG_DIR` are). Setting `USERPROFILE`, `APPDATA` and
  `LOCALAPPDATA` to it as well would close that.

## Setting it up

1. Have Claude Code installed and logged in on the machine that runs the API. Check that
   `claude -p "hi"` works in a terminal.
2. Set `LLM_PROVIDER=claude_code` in `.env`, then restart the API.
3. Optional check, which makes two real calls:
   `cd api && LLM_PROVIDER=claude_code LLM_LIVE_TEST=1 pytest -q tests/test_llm_claude_code.py -k real_cli`

No login on that machine (Docker, CI)? Run `claude setup-token` where you are logged in, and
put the token in that machine's `.env` as `CLAUDE_CODE_OAUTH_TOKEN=...`. Never commit it.

## Not done yet

- **Docker:** the API image doesn't contain Claude Code. Under `docker compose`, keep
  `LLM_PROVIDER=stub` until the image installs it (then use a token), or run the API outside
  Docker for the demo. This belongs with deployment (M5-02).
- **Codex:** a second CLI provider was suggested. `run_headless` in `claude_code.py` is the part
  it would share; it would be one more adapter file and one more `LLM_PROVIDER` value.
- **Token use per question:** each call is logged on its own. The chat endpoint (M3-05) can add
  up the plan and answer calls of one request.
