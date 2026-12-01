# LLM provider (card M3-02)

## Decision

**Claude, through headless Claude Code (`claude -p`), model `claude-opus-5-5`.**
The code is in `api/app/modules/llm/claude_code.py`. Set `LLM_PROVIDER=claude_code` to use it,
or `LLM_PROVIDER=stub` (the default) to go back to the stub. Nothing else changes.

## Why

- **It bills a plan we already have.** Headless Claude Code with a token from `claude
  setup-token` uses a Claude subscription's limits, not a pay-per-token API key, so a class
  project has no API bill. The same adapter also takes an API key (`LLM_API_KEY`). A shared
  deployment that serves many users should use a key, because plan limits are for the
  subscriber's own use.
- **Structured output.** `--json-schema` makes Claude Code return a JSON object in the shape
  `parse_plan` and `parse_answer` read, under `structured_output`. Both operations are
  validated by the same parsers as every provider, so a malformed reply is `LLMBadOutput`.
- **Fast enough.** Measured on 2026-12-01 with the real planner and answer prompts
  (`plan_prompt`, `answer_prompt` with three chunks), Claude Code 2.1.333:

  | Model | plan | answer |
  |---|---|---|
  | `claude-opus-5-5` | 2.3 s, 2.3 s | 3.4 s, 2.3 s |
  | sonnet | 2.3 s | 2.0 s |
  | haiku | 2.0 s | 3.5 s |

  Every call is well under `LLM_TIMEOUT_SECONDS=8`, so the M3-01 time budget (33 s worst case,
  under the UI's 60 s) holds with the most capable model. `LLM_MODEL` picks another one.

## How it's kept safe

The model gets no tools and sees nothing of the machine it runs on:

- `--tools ""`, `--strict-mcp-config` (no MCP servers), `--setting-sources ""`,
  `--disable-slash-commands`, `--no-session-persistence`.
- Each call runs in an empty temporary folder that is also `HOME` and `CLAUDE_CONFIG_DIR`. So
  the host's own Claude Code setup (CLAUDE.md, settings, hooks, plugins, memory, login) is never
  loaded. This matters on a developer's laptop, where `~/.claude/CLAUDE.md` holds personal
  instructions.
- The child gets no environment except `PATH`, the folder variables, the credential and
  `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`. The database URL and every other secret stay
  in the API process.
- The question and document text go on stdin, never on the command line (where `ps` shows them).
- `--bare` is not used: it refuses plan (OAuth) logins.
- Errors carry fixed text and no chained exception, so stderr or a reply can't reach the logs.
  Each call logs its model, duration and token counts only.

## Setting it up

1. Install Claude Code where the API runs, and check that `claude --version` works.
2. Run `claude setup-token`, and put the token in `.env` as `CLAUDE_CODE_OAUTH_TOKEN=...`.
   Never commit it. An Anthropic API key in `LLM_API_KEY` works instead.
3. Set `LLM_PROVIDER=claude_code`, then restart the API.
4. Optional check, which makes two real calls:
   `cd api && LLM_LIVE_TEST=1 LLM_PROVIDER=claude_code pytest -q tests/test_llm_claude_code.py -k real_cli`

## Not done yet

- **Docker:** the API image doesn't contain Claude Code. Under `docker compose`, keep
  `LLM_PROVIDER=stub` until the image installs it, or run the API outside Docker for the demo.
  This belongs with deployment (M5-02).
- **Codex:** a second CLI provider was suggested. `run_headless` in `claude_code.py` is the part
  it would share; it would be one more adapter file and one more `LLM_PROVIDER` value.
- **Token use per question:** each call is logged on its own. The chat endpoint (M3-05) can add
  up the plan and answer calls of one request.
