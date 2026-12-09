# Changelog

Format based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versioning follows
Semantic Versioning.

## [Unreleased]

### Changed

- The `Grep` tool now resolves `ripgrep` itself instead of assuming `rg` is on PATH: it checks
  `ALEXCODE_RG`, `tools/rg.exe`, PATH, then the winget / scoop / chocolatey install locations.
  A missing binary now raises a one-line install hint (`winget install
  BurntSushi.ripgrep.MSVC`) rather than the opaque `WinError 2`, so Windows sessions no longer
  burn turns retrying Grep or fall back to `findstr`.

- Context compaction now uses opencode's checkpoint prompt and format: one Markdown summary with
  `Objective` / `Requirements` / `Decisions` / `Work State` / `Next Move` / `Relevant Files` /
  `Important Context` headings, injected as
  `<conversation-checkpoint><summary>…</summary></conversation-checkpoint>`. An existing
  checkpoint is updated in place instead of rewritten from scratch. Applies to the main agent,
  sub-agents, and manual `/compact`.

- Replies are typeset while they stream, the way opencode renders its transcript: text is cut at
  Markdown block boundaries (paragraph, list, table, fence), every block that has settled is
  rendered once into its own widget and cached by `RenderContext`, and only the block still
  growing is re-rendered on the 0.15 s tick. Raw Markdown no longer flashes first and flips into
  a layout when the reply ends; settled blocks are never dropped, so a long answer keeps its
  opening on screen; an open code fence stays plain until its closing fence arrives and is then
  highlighted once; tables appear when their delimiter row shows up. Oversized tails (a single
  block past 2 000 characters, an open fence past 16 lines, and long lists) drop to plain text
  for that frame only, so per-frame cost stays bounded.

### Added

- Settings can delete rules, skills and memory in place: `✕` sits at the right edge of each
  row, built-in or locked items show `⊘` instead, and a confirmation dialog with `Cancel`
  focused guards every removal (`Del` works from the row too). Removing a rule or skill also
  drops its exclusion entry, removing a memory block leaves the rest of the file intact, and
  the current section refreshes in place afterwards (the settings page is never closed and
  reopened, so confirming a delete no longer flashes back to the chat screen).

- `/subagent` sets how readily the main agent delegates work: `off` / `balanced` (default) /
  `always`, persisted as `subagent_level`. The policy is a single short line appended to the end
  of each turn's user message rather than an edit to the system prompt or tool set: the cached
  prefix stays valid, the setting applies from the next turn, and no agent rebuild is needed.
  The top bar only shows `sub · <level>` when it differs from the default.

- Long tasks no longer stop at the first "here is what I did" message, using the same rule as
  opencode: when a compaction happens mid-turn and the model then wraps up, the end-of-turn event
  is withheld and
  `Continue if you have next steps, or stop and ask for clarification if you are unsure how to proceed.`
  is injected into the running reply — once per compaction, with no task-list enforcement.
  `model.continue_mode: "tasks"` opts into the stricter variant that also keeps going while the
  task list has `pending` / `in_progress` items (up to `model.max_auto_continues`, default 3).
- The system prompt asks the model to track multi-step work in the task list and to treat an error
  as information rather than an ending — guidance only, the harness does not enforce it.
- `Bash` / `Cmd` default timeout raised from 120s to 300s, and a timeout now tells the model to
  rerun with a larger timeout instead of reading it as a command failure.
- `goal_max_iters` default raised from 3 to 10 so `/goal` keeps fixing instead of giving up.

- Model retries were rebuilt to opencode's shape (`packages/ai/src/schema/errors.ts`,
  `packages/ai/src/provider-error.ts`, `packages/core/src/model-retry.ts`). `alex/core/ai_errors.py`
  first classifies every failure into a reason — rate-limit, quota, auth, content-policy,
  context-overflow, payload-too-large, invalid-reasoning, provider, transport, incomplete-stream,
  invalid-request, unknown — in the same priority order as `provider-error.ts`. A 429 whose body
  says "too many tokens" stays a rate limit instead of being read as context overflow, and
  `x-should-retry` overrides every other rule. Scheduling then uses four separate budgets:
  10 attempts / 2s base / 10s gap cap / `retry-after` honoured up to 15 minutes; network
  unreachable (`ENOTFOUND`, `EAI_AGAIN`, `ENETUNREACH`, `EHOSTUNREACH`, `ENETDOWN`) gets its own
  1-hour window with a 30s gap cap (`ECONNREFUSED` deliberately excluded); timeouts are capped at
  3 attempts. Jitter is 0.8–1.2. "Output started" now means real text or a tool call, so a
  metadata-only reasoning or usage chunk no longer blocks a retry. Knobs:
  `model.retry_attempts`, `retry_base_seconds`, `retry_max_seconds`, `retry_max_after_seconds`,
  `retry_unreachable_seconds`, `retry_unreachable_max_seconds`, `retry_timeout_attempts`.
- The session layer now retries the case it used to drop: a stream that died after emitting text.
  The half answer stays as its own assistant message, `retry_start` closes the stream block in the
  UI and starts the countdown, and the next attempt runs `reply_stream(None)` so the user message is
  not injected twice. No retry while a tool call is still in flight (that would run the tool
  again), and none for terminal reasons.
- MCP config now accepts opencode's shape alongside the old one: `type` may be `local`/`remote`
  (or `stdio`/`http`), `command` may be an array, and `environment` / `cwd` / `enabled` /
  `timeout` (ms, default 30000) are honoured. `timeout` bounds both connecting and tool calls.
- MCP calls reconnect once after a dropped stdio pipe and retry the tool before failing the turn;
  servers that fail to start are named in the startup panel and in the `/reload` notice instead of
  being silently dropped.

- Multi-workspace tabs: one daemon per workspace, `Ctrl+T` opens a workspace, `Ctrl+W` closes it,
  `Alt+1…9` / `Alt+←→` switch, `/ws` lists and switches. The tab row is always visible: clicking a
  tab switches to it, the trailing `+` opens a workspace, `+N` lists the tabs that did not fit.
  Switching away never stops a running reply: the daemon keeps working without a client and the
  tab badge shows running / needs-you / unread / failed. Tabs and the active one are remembered
  across restarts.
- Each tab carries its own `×` (only when there is more than one workspace) to close that specific
  workspace; closing a tab that is still running is refused, same as `Ctrl+W`.
- Badge glyphs are explicit now: braille spinner while running, `?` when the workspace is waiting for
  a choice or a confirmation, filled `●` once it finished and you have not looked at it yet, `✗` on
  failure.
- `--workspace` for `python -m alex.daemon`; session registration, single-instance lock and event
  logs are keyed per workspace, so several workspaces can run at the same time.

### Changed

- `/cd` now opens or switches to a workspace tab instead of rebuilding the current session's
  working directory; theme cycling moved from `Ctrl+T` to `F2`.
- The tab strip got a readable active state: the current workspace is drawn as a solid accent
  block with dark text, the others stay muted, one space between name and `×`, two between tabs.
- The workspace tab strip moved out of the top info box: it now sits directly under the
  window edge as its own layer, and the box only wraps the model / approval / path row.
  Same chrome height, clearer hierarchy (tabs are the window shell, the box is state).
- The bottom chrome no longer reserves blank rows: the gap above `Jump to latest`, the gap
  around the status bar and the gap under it are gone, so the chat log gains three rows on the
  same terminal height (24 → 27 rows on a 40-row window).

### Fixed

- The final reply can no longer be stored twice. The Responses API often appends a metadata-only
  reasoning block after the body; that `thinking_start` made the already-streamed text look like an
  intermediate answer and it was saved, then the end of turn appended the same text again — after a
  reload the reply (and its trailing table) appeared twice. The turn now remembers which text it
  already wrote: when the final answer is that same paragraph it only fixes the record's kind
  instead of appending a second row, and that duplicate is no longer replayed to the UI either.
  Text that was already spoken *before* a tool call is excluded from this check, so genuinely
  repeating yourself after a tool still produces two records.
- Tab badges follow their own session now. The focused tab used to update only the global busy flag,
  so a running agent could show no spinner at all and a tab you switched back to reused its cached
  state. Braille frames advance while any tab is running, not only the selected one, and `reply_end`
  no longer clears the busy state before the queue or the turn has actually finished.
- The background daemon is spawned with a hidden console (`CREATE_NO_WINDOW` instead of
  `DETACHED_PROCESS`), so the stdio MCP servers it starts inherit that console instead of each
  getting a brand-new console window. Launching Alex (or opening a new workspace tab) no longer
  leaves extra black `cmd` windows on screen.
- Daemon shutdown no longer races its own cleanup. Setting the exit event used to be the whole
  signal: `run()` returned as soon as it fired and `asyncio.run()` then cancelled the still-running
  session save, MCP teardown and log flush. `shutdown()` now only notifies, a single cleanup task
  does the closing, and `run()` waits for that same task before returning — a repeat request from
  the idle watchdog, a client restart or a failed init all join it instead of starting a second one.
- `config.json` can no longer be emptied by a bad read or clobbered by a stale copy.
  `reload_config()` loads and validates the candidate first, so malformed JSON raises while the
  in-memory config keeps its previous values instead of becoming `{}`. `save_config()` writes a
  temporary file and `os.replace`s it, holding a short cross-process lock, and merges only the keys
  this process changed into the file's latest contents — another workspace's daemon can no longer
  be silently overwritten. The lock and temp files are git-ignored.
- Switching models commits the runtime and the file together. The old order saved the new model
  before assembling it, so a failed `build_model` / `build_agent` left the config pointing at a
  model the session never adopted. The candidate config is now applied in memory, the agent is
  assembled, the config is persisted, and only then is the runtime swapped; any failure restores
  the previous model block (and reasoning choices) without touching disk. `change_workspace` also
  restores its workspace override on failure, and `rebuild_agent` rolls the reloaded config back —
  including the save baseline — when the rebuild fails.
- Two same-named shell calls no longer trade results. A session kept a single
  `_shell_card_index`, so with two `Cmd` cards open the first result landed in the second card and
  the first card stayed `allowed` forever. Cards are now keyed by `tool_call_id` (bound at confirm
  time by tool name + command, or claimed in order at completion when ambiguous), the result event
  fills the card it belongs to, and a denied card still refuses to be rewritten as `failed`.

## [0.1.0] - 2026-11-23

First public release. Development had been local and private until now; this version adds the
structure and documentation needed to open source it.

### Added

- Terminal UI (Textual): startup screen, status bar, inline diff cards, five themes, clipboard screenshots.
- Session core: streaming replies, context compaction, manual `/compact`, `/clear`.
- Memory pipeline: per-day turn log → background merge into `MEMORY.md` → post-compaction reflection into `LESSONS.md`.
- Permissions: `accept` / `bypass` / `explore` modes, dangerous-command regex guard, confirmation cards with allow once / always allow / deny.
- Goal mode `/goal`: executor plus independent verifier loop.
- Task queue `/queue`: sequential independent tasks that do not overlap after an interruption.
- Sub-agent dispatch: concurrent within one reply, isolated context.
- MCP support: stdio and http, concurrent connections, per-server failure isolation.
- Snapshots and rewind: per-turn workspace snapshot, restore files and conversation from a past message.
- Skills and rules: `skills/*/SKILL.md` loaded on demand, `rules/*.md` injected into the system prompt, toggleable in Settings.
- Multiple models: deepseek / openai / openai-compatible / custom gateway, with reasoning effort levels.
- Built-in `skills/alexcode`: read-only manual covering the app's commands, configuration and extension points.

### Changed

- `workdir` in `config/config.json` now defaults to the relative path `agent_workspace`; the repository no longer contains any machine-specific absolute paths.
- MCP configuration, personal rules and personal skills stay local only: no `config/mcp_servers.json` is shipped and `rules/` is an empty placeholder.
- The repository keeps only `skills/alexcode`; other directories under `skills/` are not tracked.
- `.gitignore` rewritten: it tracks itself and keeps excluding `.env`, `data/`, `agent_workspace/`, `design/`, `tests/` and other local state.

### Notes

- No pip package yet; run from source.
- Windows terminals are the primary target platform.
- Test suites are maintained locally by the author and are not published.
