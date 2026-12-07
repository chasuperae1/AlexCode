# Changelog

Format based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versioning follows
Semantic Versioning.

## [Unreleased]

### Changed

- Context compaction now uses opencode's checkpoint prompt and format: one Markdown summary with
  `Objective` / `Requirements` / `Decisions` / `Work State` / `Next Move` / `Relevant Files` /
  `Important Context` headings, injected as
  `<conversation-checkpoint><summary>…</summary></conversation-checkpoint>`. An existing
  checkpoint is updated in place instead of rewritten from scratch. Applies to the main agent,
  sub-agents, and manual `/compact`.

### Added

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

- Model calls now retry transient failures (HTTP 408/409/425/429/5xx, connection resets, and
  streams that die before emitting anything) up to 10 attempts with exponential backoff and
  `retry-after` / `retry-after-ms` support. Auth errors, quota errors, content-policy refusals and
  context-overflow are never retried. A stream that already emitted text is not replayed, so the
  UI never shows duplicated output. The status bar shows
  `Retrying n/10 in Ns · reason` while waiting, and the new knobs live under `model.retry_*`.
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
