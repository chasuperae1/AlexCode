# Changelog

Format based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versioning follows
Semantic Versioning.

## [Unreleased]

### Added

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
