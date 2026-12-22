# AlexCode

> A terminal AI assistant that gets smarter every session.

[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/)
[![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20Linux%20%7C%20macOS-lightgrey.svg)](#quick-start)

AlexCode is an AI coding and office assistant that lives in your terminal: a Textual TUI,
tool calls guarded by inline permission prompts, concurrent sub-agents, session snapshots you
can rewind to, and a memory pipeline that **reflects after every context compaction**. Each
time the context is compressed, it distills what went wrong into reusable lessons and starts
the next turn with them.

Built on [AgentScope](https://github.com/agentscope-ai/agentscope) and
[Textual](https://github.com/Textualize/textual). Default model: DeepSeek.

## Features

| Capability | What it does |
|---|---|
| **Reflection after compaction** | When the context hits the compaction threshold (80% by default), AlexCode asynchronously reviews the turn and writes reusable experience to `LESSONS.md`, which is injected into the next system prompt |
| **Long-term memory** | Every turn is logged per day, then merged in the background into `MEMORY.md`; you can clear, trim, or browse memory by date |
| **Permission modes** | `accept` / `bypass` / `explore`; dangerous commands are matched against a regex table, and file edits are shown as an inline diff before confirmation |
| **Goal mode** | `/goal <goal>` starts an executor + independent verifier loop that keeps fixing until the verifier passes |
| **Task queue** | `/queue taskA; taskB` splits a request into tasks — one per deliverable that can be verified and judged on its own — and runs them one after another with progress in the top bar |
| **Sub-agents** | The main agent can dispatch self-contained sub-agents; multiple calls in one reply run concurrently with isolated context. The list opens in the chat area (click the `◐ N subagents` chip), `↑↓` picks one, `Enter` opens its read-only session, `Ctrl+X` stops just that one |
| **Model retries** | Transient failures (429 / 5xx / dropped streams) are retried up to 10 times with exponential backoff and `retry-after` support; the status bar shows `Retrying n/10 in Ns · reason`, and a stream that already printed text is never replayed |
| **Finishing the job** | Same rule as opencode: when a compaction happens mid-turn, the model is nudged with `Continue if you have next steps, or stop and ask for clarification if you are unsure how to proceed.` — once per compaction, no task-list enforcement. `model.continue_mode: "tasks"` switches to the stricter variant (keep going while the list has `pending` / `in_progress`, up to `max_auto_continues`) |
| **MCP** | Connects to local/remote servers from `~/.alex/mcp_servers.json` concurrently with a per-server timeout; a failing server is reported, not fatal, and a dropped pipe is reconnected once |
| **Code Mode (`Execute`)** | One `Execute` tool runs a short Python script that orchestrates any number of tool calls (MCP and built-in) in order or with `parallel(...)`; intermediate results stay in script variables, only the final value enters the context, and every nested call still goes through the normal permission and secret checks |
| **Skills / rules** | `skills/*/SKILL.md` is loaded on demand, `rules/*.md` is injected into the system prompt; both can be toggled and deleted in Settings, next to memory entries |
| **Snapshots** | A workspace snapshot per turn; click a past message to restore files and conversation to that moment |
| **Five themes** | Crimson / Dark / Light / Mono / Ember — pick one on the Settings → Preference card, or cycle with `Ctrl+T`; the choice is persisted |
| **Image input** | `/image <path>`, a pasted image path, or `Ctrl+V` to grab a screenshot from the clipboard |
| **Multiple models** | deepseek / openai / openai-compatible / custom gateway, with adjustable reasoning effort |
| **Notification chime** | A short WAV plays when a reply finishes or the agent is waiting for approval / an answer, so you can look away and still know when it needs you |

## A look at the UI

```
┌────────────────────────────────────────────────────────────────┐
│ deepseek-flash · high     accept      queue 0/0      Crimson   │
├────────────────────────────────────────────────────────────────┤
│ you  make the default workspace path relative, no drive letter │
│                                                                │
│ AlexCode  ├ Read alex/config.py                                │
│           ├ Edit alex/config.py  (+2 −2)                       │
│           └ Cmd py -3 -m compileall -q alex                    │
│           compile OK                                           │
├────────────────────────────────────────────────────────────────┤
│ > /                                                            │
└────────────────────────────────────────────────────────────────┘
```

## Quick start

Python 3.10+ is required (3.11–3.13 recommended). The default model is DeepSeek, so you need
an API key. The `Grep` tool needs `ripgrep`: on Windows run
`winget install BurntSushi.ripgrep.MSVC` (macOS `brew install ripgrep`, Debian/Ubuntu
`apt install ripgrep`). AlexCode resolves the binary from PATH, `tools/rg.exe`, the
`ALEXCODE_RG` variable, and the usual winget/scoop/chocolatey locations, so an already
running install is picked up without a PATH refresh.

```powershell
git clone https://github.com/chasuperae1/AlexCode.git
cd AlexCode

py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

Copy-Item .env.example .env     # then put your API_KEY in it
```

On Windows, double-click `start.bat` (it locates the interpreter itself). Or run directly:

```powershell
python -m alex.tui    # TUI
python -m alex.cli    # plain REPL
```

On Linux / macOS use `python -m alex.tui`; swap the interpreter detection in `start.bat`
for your own shell script.

The first launch creates `agent_workspace/` for the files the model may edit, and the data
root — `~/.alex` by default, override with `ALEX_HOME` — for runtime state. Nothing is
written into the source tree, so re-cloning or reinstalling keeps your conversations.

```
~/.alex/
├── sessions/<workspace key>/   # conversation state + display history, one folder per workspace
├── snapshots/<workspace key>/  # per-turn file snapshots
├── pasted/                     # images pasted into the prompt
├── shell/                      # full shell output offloaded from the transcript
├── subagents/                  # sub-agent transcripts
├── logs/                       # alex.log, mcp.log
├── run/<install key>/          # single-instance lock, daemon session file
├── rules/  skills/             # user-level scopes
└── tui.json                    # UI state (theme and the like)
```

Switching workspace switches the session folder too, so two workspaces never share one
conversation. Move `ALEX_HOME` to a different disk or a synced folder to relocate everything.

## Configuration

### `.env`

```ini
API_KEY=sk-xxx          # provider key — never commit this
MODEL_NAME=deepseek-flash
```

Secrets live only in `.env` (already git-ignored). `~/.alex/config.json` stores just the
**variable name** in `api_key_env`.

### `~/.alex/config.json`

Model and machine settings live with the rest of your data, not in the code tree. The repo
tracks only the template, `config/config.example.json`; on first run the app copies it to
`~/.alex/config.json` (`ALEX_HOME` overrides the directory). An older `config/config.json`
inside the code tree is moved there once on startup. Delete the file to fall back to the
defaults again.

| Field | Purpose |
|---|---|
| `model.provider` / `name` / `base_url` | Active model; `model_profiles` holds presets you can switch to |
| `model.context_size` / `context_trigger_ratio` | Context window and compaction threshold (0.8 by default) |
| `model.retry_attempts` / `retry_base_seconds` / `retry_max_seconds` | Transient-failure retry: total attempts (10), exponential backoff start (2s) and cap (30s) |
| `model.retry_max_after_seconds` | Cap for a provider's `retry-after` hint (900s, i.e. 15 minutes) |
| `model.continue_mode` | `opencode` (default): after a compaction, nudge the model once with opencode's continue prompt. `tasks`: also keep going while the task list has unfinished items |
| `model.max_auto_continues` | Only used by `continue_mode: "tasks"` — how many extra rounds a turn gets (3; 0 disables) |
| `workdir` | Workspace; relative paths resolve against the project root, defaults to `agent_workspace` |
| `permission_mode` | `accept` / `bypass` / `explore` |
| `notify.*` | Desktop chime switches; see _Notification sound_ below |
| `dangerous_commands` | Regex table for dangerous commands; a match forces a confirmation (except in `bypass`) |
| `memory_dir` | Memory directory name inside `<workdir>/.alex/` (memory stays per workspace) |
| `memory_consolidation_minutes` | Background merge interval (30 minutes by default) |
| `skills_dir` / `rules_dir` / `mcp_config` | Extension points |

Editing an existing field takes effect after `/reload`; adding new fields or changing code
under `alex/` requires a restart.

### Notification sound

The TUI plays a short WAV when it needs you back: a reply finishes, a permission card
appears, or a question is waiting for an answer. The repo ships a single default tone,
`assets/sounds/06_chord_soft.wav`; to use your own, drop any PCM WAV into `assets/sounds/`
and point `notify.sound` at it.

| Field | Default | Purpose |
|---|---|---|
| `notify.enabled` | `true` | Master switch |
| `notify.sound` | `assets/sounds/06_chord_soft.wav` | Path relative to the project root |
| `notify.reply_end` / `permission` / `ask` | `true` | Per-event switches |
| `notify.repeat` | `1` | How many times to play |
| `notify.cooldown` | `2.0` | Seconds before the same event may chime again |

Playback uses the Windows `winsound` API on a background thread: nothing extra to install and
the UI never blocks. A chime is skipped while a `/queue` still has tasks to run, when you
stopped the reply yourself, and on non-Windows platforms. If the configured file is missing,
the chime is skipped without any error — check the path first when a fresh clone is silent.

The **Reply chime** switch on the Preference tab is the same as `notify.enabled`: flipping it
writes the field back to `~/.alex/config.json` immediately, so the next reply in the running
session is already silent (or audible) without a restart.

### MCP

The repository ships no MCP server configuration. Create `~/.alex/mcp_servers.json` yourself —
it lives outside the code tree, so absolute paths and tokens stay out of commits:

```json
{
  "mcpServers": {
    "remote-tools": {
      "type": "http",
      "url": "https://example.com/mcp",
      "headers": {"Authorization": "Bearer xxx"}
    }
  }
}
```

- Both spellings work: `local`/`remote` (opencode style) or the older `stdio`/`http`. `command`
  accepts a string (plus `args`) or a single array like `["npx", "-y", "pkg"]`; `environment`
  (alias `env`) and `cwd` apply to local servers.
- `enabled: false` skips a server without logging an error; `timeout` is milliseconds (default
  30000) and covers both connecting and tool calls; `disable_tools` / `enable_tools` filter tools.
- Use short lowercase names; they become the tool prefix `mcp__<name>__<tool>`.
- A dropped stdio pipe is reconnected once and the tool call retried before the turn fails.
- Save, then `/reload`. Connection status shows up under MCP in Settings; servers that failed to
  start are named in the startup panel and in the `/reload` notice.
- **Code Mode (`Execute`)** — for multi-step work (fetch → filter → write → verify) the model can
  write one Python script instead of issuing separate tool calls: `await call("mcp__x__y", ...)`
  or `await tools.<name>(...)` in order, `await parallel([...])` for independent calls,
  `catalog()` to inspect every callable tool's schema, and `return` for the value the model sees.
  Intermediate tool outputs never reach the conversation. Scripts run in a restricted sandbox
  (no imports, filesystem or network access of their own; `json`, `re`, `math`, `datetime`,
  `statistics`, `collections` are preloaded) with a 60s default timeout (300s max), 40 nested
  calls, and 20000 chars of returned output. Each nested call is validated and permission-checked
  exactly like a direct call; denial or failure raises `ToolError`, which the script may catch.
  Sub-agents get the same `Execute` tool.

## Why it gets smarter

```
one turn ──► <workdir>/.alex/Memory/memory/YYYY-MM-DD.md    per-turn log
                  │
                  ├─ periodic merge ──► MEMORY.md        factual long-term memory
                  │
                  └─ context compaction ──► reflection ──► LESSONS.md   reusable lessons
                                                            │
next system prompt ◄────────────────────────────────────────┘
```

- **Log** — what was done and changed each turn, archived per day; answering "what did we do
  recently" reads from here.
- **Merge** — the background job compresses the log into `MEMORY.md` every
  `memory_consolidation_minutes` to keep it bounded.
- **Reflect** — compaction is where information is most likely to be lost, so AlexCode asks
  the model to review that turn asynchronously and keeps only "what to do differently next
  time", written to `LESSONS.md`.

The compaction prompt itself follows opencode: the model writes one Markdown checkpoint with
the same section headings (`Objective`, `Requirements`, `Decisions`, `Work State`,
`Next Move`, `Relevant Files`, `Important Context`), and the next request receives it as a
`<conversation-checkpoint><summary>…</summary></conversation-checkpoint>` block. Rewriting an
existing checkpoint updates it instead of starting over.
- **Act** — `MEMORY.md` and `LESSONS.md` both go into the next system prompt, so behaviour
  is calibrated by actual usage.

Memory is per workspace: everything lives under `<workdir>/.alex/Memory`, so `/cd` gives the
new workspace its own `MEMORY.md`, `LESSONS.md` and daily logs instead of sharing one pile.

`/init memory` clears the current workspace's long-term memory and starts over.

## Slash commands

| Command | Action | Command | Action |
|---|---|---|---|
| `/model` | Pick model and reasoning effort | `/queue` | Run several tasks sequentially |
| `/permission` | Switch permission mode | `/goal` | Goal mode (execute + verify loop) |
| `/subagent` | Sub-agent policy: `off` / `balanced` / `always` | `/image` | Send an image |
| `/settings` | Settings (Tokens/Rules/Skills/MCP/Memory/Preference) | `/compact` | Compact context manually |
| `/cd` | Change workspace | `/init memory` | Clear long-term memory |
| `/reload` | Reload config, skills, rules, MCP | `/clear` | Clear the current session |
| `/help` | Command cheat sheet |  |  |
| `/exit` | Quit |  |  |

Keys: `Enter` sends, `Shift+Enter` newline, `Ctrl+T` cycles themes, `Ctrl+L` clears,
`Ctrl+O` toggles debug logs, `Ctrl+Q` quits, `Esc` interrupts generation or closes
a modal, `Ctrl+X` (inside the sub-agent list) stops the selected sub-agent.

`skills/alexcode` is a read-only manual bundled with the project — you can simply ask it
"how do I configure an MCP server".

## Repository layout

```
alex/            session core, tools, memory, permissions, TUI assembly
termui/          terminal widget library (panels, progress, status bar, spinner)
config/          config.example.json template and the legacy MCP config location
rules/           local long-term rules, empty by default (.gitkeep placeholder)
skills/alexcode/ read-only manual, the only bundled skill
start.bat        one-click launcher for Windows
```

## Permissions and safety

- `accept` (default): file edits and dangerous commands need confirmation, everything else runs.
- `explore`: read-only; every write is rejected. Good for unfamiliar repositories.
- `bypass`: everything runs — **only when you fully trust the task**.

Confirmation cards offer allow once / always allow / deny. Commands matching
`dangerous_commands` (deletes, formatting, force pushes, registry writes, …) never run
silently. File edits made through tools are shown as an inline diff first.

Please report vulnerabilities privately per [SECURITY.md](SECURITY.md) instead of opening
a public issue.

## Extending

- **Skills**: create `skills/<name>/SKILL.md` with `name` and `description` in the
  frontmatter, then `/reload`.
- **Rules**: add `rules/<topic>.md` as plain Markdown; keep it short, one rule per file.
- **MCP**: edit `~/.alex/mcp_servers.json` and `/reload`; status appears in Settings.
- **Models**: change the `model` section of `~/.alex/config.json`; keys still live only in `.env`.

## Local development

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
python -m alex.tui
```

- Code changes or new `~/.alex/config.json` fields require a restart; skills, rules and MCP
  only need `/reload`.
- Commit messages use `feat:` / `fix:` / `refactor:` / `chore:` prefixes, see
  [CONTRIBUTING.md](CONTRIBUTING.md).
- Test suites are maintained locally by the author and are not published. When changing core
  logic, describe how you verified it in the pull request.

## Known limitations

- The TUI targets Windows terminals first; Linux/macOS share the same code, but key bindings
  and clipboard behaviour may differ slightly.
- Only one instance may run per machine (a lock file enforces this); a second launch exits.
- The `playwright` MCP example needs Node.js installed locally.
- No pip package yet — run from source with `requirements.txt`.

## License

Released under the [Apache License 2.0](LICENSE), Copyright 2026 Alex CHA.

The repository contains exactly one bundled skill, `skills/alexcode`, and no third-party
code. Runtime dependencies (agentscope / textual / python-dotenv) are installed by `pip`
and remain under their own upstream licenses.
