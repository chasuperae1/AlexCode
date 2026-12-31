---
name: alexcode
description: AlexCode feature manual: TUI commands and shortcuts, models and thinking effort, permission modes, Settings (Tokens/Rules/Skills/MCP/Memory/Preference), themes, queue and goal modes, memory, message rollback, subagent dispatch, and the three rule/skill scopes (builtin/global/workspace), plus how to add or modify MCP, Skill, Rule, and model configuration. Use when the user asks what AlexCode can do, how to use it, or how to configure or extend it.
---

# AlexCode Feature Manual

This skill is the complete feature manual for AlexCode (this project) and explains how to extend it through files.
Paths fall into three categories: **project root** (the level containing `alex/`, which holds code and the `config/config.example.json` template),
**user-level directory** `~/.alex/` (chat history, logs, skills, rules, plus `config.json` and `mcp_servers.json`),
and **workspace directory** `<workdir>/.alex/` (default `agent_workspace/.alex/`).
`ALEX_HOME` changes the location of the user-level directory; configurations previously stored in the code directory are migrated to `~/.alex/` at startup.
Do not hard-code usernames, drive letters, or install locations; when an absolute path is needed, first verify and assemble it with `Read`/`Glob`.

> **This skill is built in**: it is always enabled and cannot be turned off in Settings. `Write`/`Edit`/deletion and shell writes to it are rejected.
> Do not try to modify it; if an update is truly needed, tell the user to edit it manually.

## 0. Usage Conventions

- When the user asks "what can AlexCode do / how do I use a feature / how do I configure it", answer from this manual and do not guess.
- When the user asks to modify **other** skills, rules, MCP, or model configuration, follow Section 8; after editing, call `RequestReload` to schedule an automatic reload after this turn, and do not ask the user to type `/reload` manually.
- Do not modify `site-packages/agentscope` framework source code, and do not copy framework source code into the project.

## 1. Interface and Interaction

- **Startup screen**: AlexCode ASCII art at the top (gradient that follows the theme), followed by the five-stage progress display: Skills / Session / Daemon / Model / MCP. Input is locked until loading finishes.
- **Top bar**: shows the current model, thinking effort, permission mode, and queue status; the theme name appears in the status bar.
- **Input box**: `Enter` sends, `Shift+Enter` inserts a newline, and up to 6 lines are shown; type `/` to open the command palette.
- **Shortcuts**: `Ctrl+T` cycles themes, `Ctrl+L` clears the screen, `Ctrl+O` toggles debug logging, `Ctrl+Q` exits, and `Ctrl+V` / `Alt+V` / `F6` paste a clipboard screenshot.
- **Click interactions**: click a user message to restore the session to that point (you can copy it and edit); click the change summary below a reply to view the file diff.
- **Esc**: press Esc while generating to stop the reply; press Esc with a modal open to close it.
- Only one AlexCode instance may run on a machine at a time; a duplicate launch shows a notice and exits.

## 2. Slash Commands

| Command | Purpose |
|---|---|
| `/model` | Choose a model, then choose its thinking effort |
| `/permission` | Choose a permission mode (accept / bypass / explore) |
| `/settings` | Open Settings (Tokens / Rules / Skills / MCP / Memory / Preference) |
| `/cd` | Switch workspace (with a directory picker) |
| `/theme` | Switch theme (also `Ctrl+T`) |
| `/reload` | Reload config, skills, rules, MCP, and models |
| `/compact` | Compact context manually |
| `/queue` | Split a request into multiple tasks and run them serially, e.g. `/queue task A; task B` |
| `/goal` | Goal mode: an executor and an independent verifier loop until the goal passes verification |
| `/image` | Send an image, e.g. `/image <path> [caption]` |
| `/init memory` | Clear long-term memory |
| `/clear` | Clear the current session |
| `/help` | Show the command cheat sheet |
| `/exit` | Exit |

## 3. Models and Thinking Effort

- Three provider families are supported: `deepseek`, `openai` (and `openai-compatible`), and `custom` (company intranet gateways).
- Thinking effort levels follow provider presets:
  - deepseek: `off` / `high` / `max` (maps to `thinking_enable` and `reasoning_effort`)
  - openai: `none` / `minimal` / `low` / `medium` / `high` / `xhigh`
  - custom: defaults to `low` / `medium` / `high`, overridable via `reasoning.levels` in the profile
- If a gateway actually speaks the OpenAI protocol, add `"canonical": "openai"` to the profile so levels and parameters follow OpenAI.
- The top bar shows the current thinking level right after the model name (e.g. `deepseek-flash · high`); the level selected in `/model` is remembered per model name.
- Model configuration lives in the `model` section of `~/.alex/config.json`; available options are preset in `model_profiles`.

## 4. Permission Modes

- `accept`: file modifications and dangerous commands require confirmation; everything else is allowed automatically.
- `bypass`: everything is allowed automatically.
- `explore`: read-only; every modification is rejected.
- Dangerous commands are determined by the `dangerous_commands` regexes in `~/.alex/config.json`; confirmation dialogs offer allow once / always allow / deny.

## 5. Settings

Open with `/settings`; categories are always ordered **Tokens, Rules, Skills, MCP, Memory, Preference**.

- **Tokens**: context window, used ratio, and session cumulative input/output/cache counts.
- **Rules**: list rules grouped by scope; group headers show path, count, and priority. Rules can be enabled/excluded and opened to read in full.
  The `Merge order` card at the end shows the actual injection order.
- **Skills**: list skills grouped by scope; skills can be enabled/excluded and opened to read in full. `alexcode` is a read-only entry with its
  toggle locked and always enabled. The `Merge order` card at the end shows the registration result, with same-name skills shadowed by an inner scope struck through.
- **MCP**: server connection status and per-tool toggles.
- **Memory**: `MEMORY.md`, `LESSONS.md`, and daily logs, each openable for reading.
- **Preference**: display mode (Developer / Concise), theme, and notification toggles.

After closing Settings, skill/rule changes rebuild the agent; other changes go through `/reload`.

### 5.1 Three Scopes for Rules and Skills

| Scope | Path | Description |
|---|---|---|
| builtin | `alex/builtin/rules`, `alex/builtin/skills` | Shipped with the package, protected as read-only in the app (files remain writable so git updates work), always enabled, cannot be disabled in Settings |
| global | `~/.alex/rules`, `~/.alex/skills` | User-level, reused across workspaces; configurable via `global_dir` in `~/.alex/config.json` |
| workspace | `<workdir>/.alex/rules`, `<workdir>/.alex/skills` | Current workspace, highest priority |

Merge semantics:

- **Rules stack**: all three scopes are injected into the system prompt; same-name files do **not** override each other; workspace rules are injected later and take higher priority.
  Each block carries a `<rule scope="..." file="...">` source marker. In addition, `<workdir>/AGENTS.md` (configured via `extra_rules`)
  is injected together as an additional workspace-scope rule.
- **Same-name skills are overridden**: only the innermost is kept (workspace > global > builtin), avoiding two tools with the same name being registered in the Toolkit.
- Visibility toggles use the composite key `scope:name`. `global:` entries live in `excluded_rules` / `excluded_skills` in `~/.alex/config.json`;
  `workspace:` entries live in that workspace's own `~/.alex/sessions/<workspace-key>/settings.json`. Turning off `global:pdf` does not turn off `workspace:pdf`; builtin entries cannot be disabled.

Memory does not participate in scope merging: there is only one copy for the current workspace, under `<workdir>/.alex/Memory`.

Project-scoped settings (follow the workspace, not stored in shared `~/.alex/config.json`, and not stored in the repository):

| Key | Location | Semantics |
|---|---|---|
| `permission_mode` | `~/.alex/sessions/<workspace-key>/settings.json` | Permission posture; the copy in `~/.alex/config.json` is only the default for workspaces without an override |
| `subagent_level` | same | Subagent dispatch strength (off / balanced / always) |
| `snapshot_exclude` | same | Snapshot exclusions; fully replaces the global list |
| `excluded_rules` / `excluded_skills` | same | Exclusions in `workspace:name` form |
| `mcp` | same | MCP enablement: `{server: {"enabled": bool, "disable_tools": [...]}}` |
| `dangerous_commands` / `extra_rules` | same | Append-only; the global baseline is never reduced |

`~/.alex/mcp_servers.json` remains global (which servers exist and how to connect); which ones a project uses and which tools are disabled are controlled by `mcp`.
`/reload` re-reads shared config, so `apply_workspace_settings()` must run again after `reload_config()`.

### 5.2 Local Credential Store

The user fills in tokens, passwords, and accounts on their own machine; the model only gets handles and never sees the values.

| Item | Description |
|---|---|
| Storage | `<workdir>/.alex/secrets.json`, **one per project**; projects cannot see each other's entries |
| Encryption | Windows uses DPAPI (bound to the current user); Unix-like systems use Fernet (key at `~/.alex/keys/secrets.key`) |
| Handle syntax | `{{secret:NAME}}`, where `NAME` is `SHORT_UPPER_SNAKE`, e.g. `{{secret:GITHUB_TOKEN}}` |
| Entry fields | `kind`, `target`, `chars`, `created`, `updated`, `cipher`, encrypted `value`, optional `hosts` |
| One-time values | Never written to disk; live in process memory for about 5 minutes (`store: false`), **bucketed by project** (a new project cannot see values entered in another), masked the same way, and still approved per use; the handle can be reused within its lifetime, then expires |
| Corrupt file | An unreadable `secrets.json` is moved aside to `secrets.json.bad-<timestamp>` and the store starts empty — stored values are never silently overwritten, and every tool call does not start failing |

Four hard constraints (if any one fails, the design does not hold):

1. **One-way injection**: values only flow from user input to the execution boundary and never enter model context, history, event logs, or snapshots.
2. **Output masking**: before tool responses, command output, and file read results go back to the model, every registered value is replaced with `***`.
3. **Persistence and reuse**: when values are written into project files, reading those files is masked too, otherwise "write then read back" would bypass it;
   when the same name is needed again in the same project, reuse it without another card.
4. **Per-request approval for outbound use**: when a handle appears in a call that leaves the machine, first show a card with the target host and allow
   "remember per host" (one-time values skip that; they ask every time). **Shell always asks every time**: if the command contains a recognizable URL, show that
   host; otherwise show `local shell`, and `local shell` can never be whitelisted — otherwise a single "remember" click would let any later `curl` send the value out.

Field conventions are normalized in `alex/core/secrets.py`; tools, sessions, and cards all read from it:

| Field | Meaning | Default |
|---|---|---|
| `name` | `SHORT_UPPER_SNAKE` handle name | required |
| `kind` | free text (≤24), e.g. `token` / `password` / `db-host` / `ssh-passphrase` | `token` |
| `label` | label shown on the card (≤40); generated from `kind` if omitted | empty |
| `mask` | whether to mask. Explicit values win; by default **everything except plain-text kinds is masked** (plain-text kinds are only username / email / url / host / region / project, etc.) | masked |
| `store` | `false` = one-time value, memory only, never written to disk; handle reusable for about 5 minutes, then expires | `true` |
| `optional` | `true` = user may leave it empty | `false` |
| `placeholder` | hint in an empty input (≤60) | empty |

A card holds at most 6 fields; exceeding that is rejected directly by `RequestSecret`.

Usage:

- Tools: `ListSecrets()` shows stored names and character counts (never values); `RequestSecret(name, purpose, kind)` opens a single-field card;
  use `fields=[{name, kind, label, mask, store, optional, placeholder}]` for multiple fields; `title` sets the card title (if omitted, guesses Login / Secret based on whether it looks like a login).
- Ask only for what is missing: already-stored fields are not drawn again, leaving only an "Already stored" note on the card; if all are stored, reuse silently with no card.
- Card keyboard behavior: Enter moves to "next" on non-final fields and submits only on the final field (the bottom-right hint follows focus); a missing required field
  shows "⚠ Required" beside the field rather than silently moving focus; single-field cards submit directly on Enter; Esc cancels. On narrow screens or with long labels,
  labels stack above the input and align by real display width (CJK counts as two columns) instead of being truncated.
- **Ask for credentials before login**: first check this project's stored entries with `ListSecrets`; if missing, ask for username and password on one `fields` card
  (both `store: true`), then fill in forms or send requests with the handles; do not hand an entire login to takeover, and do not make the user send passwords into chat.
- **One-time codes do not use this card**: fields whose `kind` contains otp / totp / hotp / 2fa / mfa / captcha / verification code / SMS are rejected by
  `RequestSecret`; the user completes that step in their own browser instead, while account/password still use the credential card for autofill.
  `RequestTakeover` is only for steps tools genuinely cannot perform: verification codes / QR scans / MFA / payment confirmation / SSO interactions that require a human click.
  Before calling it, wait a few seconds, re-check the page, confirm those elements are on screen, and fill `evidence` describing what you saw;
  if the page is merely slow, keep waiting; missing evidence or "still loading" will be rejected.
- For values that truly need to be one-time (such as a one-off download password), use `store: false`.
- Handles can be written into any tool argument: `Cmd(argv=["curl.exe", "-H", "Authorization: Bearer {{secret:GITHUB_TOKEN}}", "..."])`,
  config file contents, request headers. Substitution happens only at actual execution time.
- Rotation: requesting the same name again with `RequestSecret` overwrites it (`created` is preserved, `updated` refreshed); deletion: remove the entry or the whole
  `secrets.json` file and you will be asked again next time it is needed. Values on the card are cleared immediately after submission.
- One handle name maps to one value; two-part login credentials use two names (e.g. `STAGING_USER` / `STAGING_PASS`).
- Never ask the user in the reply body to send credentials into chat, and never read `secrets.json` yourself.

## 6. Themes

Five built-in themes: Crimson (default), Dark (black/blue), Light, Mono (white background, black lines), and Ember (warm orange).
Pick with `/theme` or cycle with `Ctrl+T`; the selection persists in `~/.alex/tui.json` across restarts.
Startup ASCII art, stage dots, and progress bars all follow the theme colors.

## 7. Memory, Queue, and Rollback

- **Memory**: scoped to the current workspace, at `<workdir>/.alex/Memory`. Each turn's task log goes to
  `memory/YYYY-MM-DD.md` and is periodically consolidated into `MEMORY.md` in the background; long-term lessons distilled during context compaction go to
  `LESSONS.md`. When answering "what did we do recently", read `MEMORY.md` first; switching workspace switches to a different memory set.
- **Queue**: `/queue task A; task B; task C` runs tasks serially; after planning, it waits for user confirmation to start.
  The top task bar shows progress, and tasks completed before an interruption do not pile into the next round. Planning splits by "a deliverable that can be concluded independently":
  one task is one thing that can be accepted when done and separately judged blocked on failure; one pipeline (query DB → backfill → verify the same rows) is one task,
  and work touching the same file that must run serially is merged into one task with the range named in the title.
  So backfilling four columns for 10 rows produces 2-3 tasks, not 30.
- **Goal mode**: `/goal <objective>` enables an execute/verify loop where the verifier inspects the workspace read-only and, if it does not pass, execution keeps fixing.
- **Rollback**: click any user message and choose to restore to it; session snapshots live in `~/.alex/snapshots`,
  without touching framework source. After restoring history, you can continue the conversation or edit again.
- **Images**: `/image <path> [caption]` or paste a screenshot directly; the `[image-N]` placeholder in the input box can be deleted as a whole with Backspace.

## 8. Extending AlexCode

### 8.1 General Procedure

1. **Gather information**: ask the user first when key parameters are missing (MCP launch command/URL, model provider/base_url/key env var name).
2. **Read current state**: `Read` the target file first to avoid overwriting existing configuration.
3. **Write files**: use `Write`/`Edit`, keeping JSON valid and YAML frontmatter intact.
4. **Self-check**: `Read` again once and validate JSON syntax (use the platform's built-in parser or a temporary script, not an inline expression).
5. **Request automatic reload (hard requirement)**: after changing MCP / Skill / Rule / model configuration, call `RequestReload` once all related edits
   are done (optionally with `reason`). It only registers the reload; the runtime is rebuilt automatically after this turn's reply and cleanup truly finish;
   do not ask the user to type `/reload` manually. Multiple calls in one request merge into one reload.
6. **Continue automatically after reload**: after a successful reload, the session automatically starts a turn with the fixed input
   `continue where you left`; you cannot and do not need to customize the prompt. This triggering turn is hidden in the UI;
   continue your unfinished work directly from the previous context.
7. **Inform the user**: tell them the configuration was written and will reload automatically after this reply ends. After reload, the bottom notice shows
   `Reloaded: N MCP server(s) · <model name>`.
   If reload fails, the notice stays as `Reload failed`; troubleshoot using Section 10.

### 8.2 Adding an MCP Server

File: `~/.alex/mcp_servers.json`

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

- `type` defaults to `stdio`; `stdio` requires `command` and accepts `args` and `env`; `http` requires `url` and accepts `headers`.
- Use short lowercase English names; the name becomes the tool-name prefix `mcp__<name>__<tool name>`.
- Before adding, verify `command` exists on this machine (Windows: `where npx`; Unix-like: `command -v npx`).
- Append only; do not delete the user's existing server configuration. A failing server is skipped individually, with errors written to `~/.alex/logs/mcp.log`.

### 8.3 Adding a Skill

Choose one of the three scopes, **preferring the innermost**:

- Workspace: `<workdir>/.alex/skills/<name>/SKILL.md` — for this project only
- User-level: `~/.alex/skills/<name>/SKILL.md` — reused across projects
- Built-in: `alex/builtin/skills/<name>/SKILL.md` — shipped with the package, requires user consent; files remain writable for `git pull` updates, while app tool guards prevent the AI from rewriting them directly

```markdown
---
name: my-skill
description: One sentence explaining when to use this skill (the sole basis for the model to decide whether to call it)
---

# Body: concrete steps, commands, and notes
```

- `name` must match the directory name (lowercase, hyphens); frontmatter must include `name` and `description`.
- The body is an operations manual for the model: step-by-step, executable, includes verification; do not hard-code local paths or secrets.
- **Same-name skills keep only the innermost**; outer ones are silently overridden. If both are needed, rename one.
- After writing, call `RequestReload(reason="add skill my-skill")` to schedule an automatic reload.

### 8.4 Adding a Rule or Switching Models

- Rules choose one of three scopes, **preferring the innermost**:
  - Workspace: `<workdir>/.alex/rules/<topic>.md` (or `<workdir>/AGENTS.md`)
  - User-level: `~/.alex/rules/<topic>.md`
  - Built-in: `alex/builtin/rules/<topic>.md`
- Rules are plain Markdown with no frontmatter, appended to the system prompt on every request; all three scopes **stack**, same-name files all apply, and workspace rules come later with higher priority. Write only durable constraints, keep them short, and put one rule per file.
- Models: edit the `model` section of `~/.alex/config.json` (`provider`, `name`, `base_url`, `api_key_env`); keys go only in `.env` (which should be in `.gitignore`), never in the config or printed in chat.
- When a new provider branch is needed, first wire it into `build_model()` in `alex/core/agent.py` using the framework's built-in model classes; do not copy framework source. Get user consent before code changes like this.

### 8.5 Default Capability Conventions

- **Web search**: prefer built-in `WebSearch` (no API key needed); when page bodies are needed, use `Cmd` with `curl.exe`; use browser MCP tools only when there is anti-bot protection or JS execution is required.
- **Command execution**: Windows uses `Cmd` (cmd.exe, UTF-8); Unix-like uses `Bash`. PowerShell is no longer offered on Windows.
  - Prefer `argv` for launching programs (argument array passed verbatim, avoiding quoting/escaping/`%` expansion); use a `command` string only when pipes `|`, redirection `>`, `&&`, built-ins (`cd`, `dir`, `type`, `copy`, `del`), or `%VAR%` are needed.
  - `cmd.exe` does not treat single quotes as quotes and does not support PowerShell syntax like `$env:`/`Get-ChildItem` or Unix commands like `ls`/`cat`/`grep`; use double quotes for string arguments and the Windows equivalents `dir`/`type`/`findstr`.
  - Enter a subdirectory with `Cmd(cwd="subdir")`; `cd` only lasts for the current call, so do not assume it persists to the next call.
- **Workspace**: defaults to `agent_workspace/`, switch with `/cd`; prefer dedicated tools over shell for file operations.

## 9. Subagent Dispatch

The main agent has a `Subagent` tool for dispatching independent subagents. There are no preset roles: role, responsibilities, and task are all defined by the `prompt`.
Subagents cannot dispatch further (at most two levels: main agent + one layer of subagents).

**When to dispatch**
- The subtask is independent, self-contained, and requires multiple tool calls, e.g. exploring an unfamiliar codebase, independent research, or batch checks.
- Intermediate output (large search results, long files, logs) need not stay in the main conversation; dispatching protects the main context.
- Multiple independent tasks need to make progress at the same time.

**When not to dispatch**
- Work that takes one step: reading a file, running a command, answering a conceptual question.
- Tasks needing back-and-forth with the user, or depending on user preference judgments.
- Subtasks that rely on lots of implicit context from the main conversation and cannot be specified clearly in a single prompt.

**How to call**: `Subagent(description, prompt)`

- `description`: a short 3-6 word label used only for the UI.
- `prompt`: must be self-contained, at minimum stating: role, goal and background, paths or scope involved, acceptance criteria, and output format.

**Parallelism and conventions**
- `Subagent` dispatches in the background: the call returns a receipt immediately and does not block the current turn. After dispatching, continue non-overlapping work or finish the reply; do not wait, poll, or duplicate the subagent's work.
- Multiple `Subagent` calls in one reply start concurrent background tasks, each a fresh instance with no shared context.
- For N parallel tasks, make N calls instead of waiting one by one; serial dispatch adds up total latency.
- Subagents have the same rules, skills, and MCP tools as the main agent; you can ask them in `prompt` to use a particular skill or tool.
- When a subagent finishes, the session sends a `<subagent-result>` system message containing its final text; request details explicitly in `prompt`, and do not ask it to dispatch further.
- After receiving the result, the main agent verifies and integrates it; do not treat subagent conclusions as verified facts.

**Dispatch strength (`/subagent`: off / balanced / always)**
- The three levels work solely through "one policy sentence appended to the end of each turn's user message", without changing the system prompt or tool table, so the prefix cache stays hit across levels; the `Subagent` tool always remains mounted and turning the level off does not remove it from the tool table.
- The policy sentence is part of the user message body and persists with context. Before each turn, old-level sentences in history are rewritten in place to the current level (on level changes, workspace switches, and restores from disk), at the cost of one prefix-cache miss on the first request after switching.
- Goal mode (`/goal`) has its own event stream; the policy sentence is added when the goal starts and is not missed.

## 10. When Changes Take Effect and Troubleshooting

| Change | How it takes effect |
|---|---|
| `~/.alex/mcp_servers.json` | `RequestReload` (runs automatically after this turn; equivalent to `/reload`) |
| `<scope>/skills/<name>/SKILL.md` | `RequestReload` (runs automatically after this turn; equivalent to `/reload`) |
| `<scope>/rules/*.md`, `<workdir>/AGENTS.md` | `RequestReload` (runs automatically after this turn; equivalent to `/reload`) |
| `model` / `workdir` in `~/.alex/config.json` | `RequestReload` (runs automatically after this turn; equivalent to `/reload`) |
| New fields in `~/.alex/config.json`, changes under `alex/` code | Restart the app |

**Hard requirement for automatic reload**: the changes above only write to disk; the running process does not notice automatically.
After all related edits are done, call `RequestReload` before finishing (e.g. `RequestReload(reason="update MCP config")`); the session automatically runs
`session.reload()` after this turn's reply and cleanup truly finish, and on success continues automatically with the fixed input `continue where you left`
(the UI does not show this trigger turn). Then say "configuration written; it will reload automatically after this reply ends".
Do not ask the user to type `/reload` manually, and do not say "already active / already installed".

Reload results are reported in the bottom notice (errors are never silently lost):

- Success shows `Reloaded: N MCP server(s) · <model name>`, where N should equal the number of configured servers;
- Failure shows `Reload failed: <reason>`; troubleshoot using Section 10 and ask the user to run `/reload` manually or restart;
- In Settings under MCP, new servers show as connected.

Common issues:
- MCP does not appear: first confirm `RequestReload` was called this turn and the `Reloaded` notice appeared; then check JSON validity, whether `command` exists, and `~/.alex/logs/mcp.log`.
- Skill does not appear: confirm `SKILL.md` is under `<name>/` in one of the three scopes and frontmatter has both `name` and `description`; when shadowed by an inner same-name skill, Settings' Merge order shows a strikethrough.
- Rule does not take effect: confirm it is under a scope's `rules/` with a `.md` extension and that `RequestReload` completed the automatic reload.
- Model 401/404: check the `.env` key name and `api_key_env`, whether `base_url` needs a `/v1` suffix, and whether the model name actually exists.

## 11. Security Boundaries

- Only modify configuration and content inside the project directory; do not touch framework source.
- Do not delete existing configuration without user confirmation; writes to `.env` only append/replace the target key.
- Changes that affect billing, permissions, or external network access (new MCP, new model, etc.) need one user confirmation first.
- `alex/builtin/skills/alexcode/` is read-only: it cannot be disabled in Settings, `Write`/`Edit`/deletion are rejected, and shell writes targeting that directory are also rejected. This protection is enforced by app tool guards; source files no longer get OS read-only attributes (otherwise `git pull` / checkout on Windows could not update the built-in skill). To update this manual, commit through code / git updates; do not try to rewrite it directly in a session.
