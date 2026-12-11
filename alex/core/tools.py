"""Alex 自研工具：无需 API Key 的网页搜索，以及 cmd 命令执行。

框架未提供联网与 cmd 工具，这里按官方扩展点继承 ``ToolBase`` 实现，
不改动 agentscope 源码。
"""

from __future__ import annotations

import glob
import os
import re
import shutil
import subprocess
from typing import Any, Awaitable, Callable

from agentscope.message import TextBlock
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import (
    Grep,
    TaskCreate,
    TaskGet,
    TaskList,
    TaskUpdate,
    ToolBase,
    ToolChunk,
)
from agentscope.tool._response import ToolResultState

from alex.core.permissions import is_dangerous_command, is_locked_skill_path  # noqa: F401
from alex.core.tool_chunks import error_chunk
from alex.core.tools_web import TrackedLocalBackend, WebSearch  # re-exported

# 命中这些写法就视为“要改动文件”，配合内置技能路径做拒绝判断
_WRITE_INTENT = re.compile(
    r"(?:>>?|\bdel\b|\berase\b|\bren(?:ame)?\b|\bmove\b|\bcopy\b|\bxcopy\b"
    r"|\battrib\b|\bicacls\b|\btakeown\b|\bmv\b|\brm\b|\bcp\b|\btee\b"
    r"|\bset-content\b|\bout-file\b|\bremove-item\b|\bnew-item\b)",
    re.IGNORECASE,
)


class CompactTaskCreate(TaskCreate):
    """任务创建工具的精简描述：保留何时建、怎么拆，删掉长示例。"""

    description: str = """Create one task in the session task list.

Use for multi-step work (3+ steps), a user-supplied todo list, or plan mode.
Do not create a task for one trivial action; just do it.

- subject: brief imperative title
- description: concrete outcome and acceptance criteria
- metadata: optional JSON object

Split at independently verifiable units. Batch work that shares one file or
one pipeline into a single task; split only when each piece needs its own
verdict."""


class CompactTaskList(TaskList):
    """任务列表工具的精简描述。"""

    description: str = """List tasks with id, subject, status, owner and blockedBy.

Use it to see progress, pick the lowest-ID unblocked task, or find work that
just became unblocked. Use TaskGet for a task's full description."""


class CompactTaskGet(TaskGet):
    """任务详情工具的精简描述。"""

    description: str = """Get one task by id: description, status, blocks and blockedBy.

Read the latest state before starting or updating a task."""


class CompactTaskUpdate(TaskUpdate):
    """任务更新工具的精简描述：行为不变，只压缩每次请求都要付的说明。"""

    description: str = """Update one task. Read it with TaskGet first.

- status: pending | in_progress | completed | deleted
- subject / description / owner: change those fields
- add_blocks / add_blocked_by: set dependencies
- metadata: merge keys; a null value deletes the key

Only mark completed when the work is fully done and verified. If there are
errors, blockers or unfinished parts, keep it in_progress and explain why.
Setting deleted permanently removes the task."""


class CompactGrep(Grep):
    """Grep 的精简描述 + 自己找 ripgrep：保留搜索语义，删掉重复的示例和别名说明。

    agentscope 直接执行 ``rg``，Windows 上没装或 PATH 没刷新时只会报
    ``WinError 2``。这里先按常见安装位置解析出绝对路径，找不到再给出
    可执行的安装提示，避免模型把轮次浪费在反复重试上。
    """

    description: str = """Search file contents with ripgrep. Prefer this over shell grep.

- pattern: regular expression; path: file or directory (default cwd)
- output_mode: content (matching lines), files_with_matches (default), count
- glob / type: filter files; -A / -B / -C / context: show surrounding lines
- i: case-insensitive; multiline: let . match newlines
- head_limit / offset: cap and page the result set"""

    async def _run_ripgrep(
        self,
        args: list[str],
        search_path: str,
        timeout: int = 30,
    ) -> list[str]:
        """与父类同一套参数与输出，只把命令首项换成解析到的绝对路径。"""
        from agentscope.tool._builtin._grep import RipgrepTimeoutError

        binary = resolve_ripgrep()
        if binary is None:
            raise RuntimeError(
                "ripgrep (rg) is not installed. Install it with "
                "`winget install BurntSushi.ripgrep.MSVC` on Windows (or "
                "`brew install ripgrep` / `apt install ripgrep`), then "
                "restart AlexCode. A bundled copy at tools/rg.exe or the "
                "ALEXCODE_RG environment variable also works."
            )

        result = await self._backend.exec_shell(
            [binary, "--no-config", *args, "--", search_path],
            timeout=float(timeout),
        )

        if result.exit_code == -1 and result.stderr == b"timed out":
            raise RipgrepTimeoutError(
                f"Ripgrep search timed out after {timeout} seconds. "
                "Try searching a more specific path or pattern.",
                [],
            )

        if result.exit_code not in (0, 1):
            error_msg = result.stderr.decode(
                "utf-8", errors="ignore"
            ).strip()
            raise RuntimeError(
                f"ripgrep error (code {result.exit_code}): {error_msg}"
            )

        raw = result.stdout.decode("utf-8", errors="ignore")
        if not raw:
            return []
        return [
            line.rstrip("\r") for line in raw.removesuffix("\n").split("\n")
        ]


def resolve_ripgrep() -> str | None:
    """按「环境变量 → 仓库自带 → PATH → 常见安装目录」的顺序找 rg。"""
    name = "rg.exe" if os.name == "nt" else "rg"
    root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
    candidates: list[str | None] = [
        os.environ.get("ALEXCODE_RG"),
        os.path.join(root, "tools", name),
        os.path.join(root, "tools", "rg", name),
        shutil.which("rg"),
    ]

    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA", "")
        profile = os.environ.get("USERPROFILE", "")
        programs = os.environ.get("ProgramFiles", "")
        candidates.extend(
            [
                os.path.join(local, "Microsoft", "WinGet", "Links", name),
                os.path.join(programs, "ripgrep", name),
                os.path.join(profile, "scoop", "shims", name),
                os.path.join(
                    os.environ.get("ProgramData", ""),
                    "chocolatey",
                    "bin",
                    name,
                ),
            ]
        )
        # winget 的 zip 包直接解压到 Packages 下，没有 Links 别名时靠通配找
        candidates.extend(
            glob.glob(
                os.path.join(
                    local,
                    "Microsoft",
                    "WinGet",
                    "Packages",
                    "BurntSushi.ripgrep*",
                    "*",
                    name,
                )
            )
        )

    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    return None


# 失败回显要脱敏的值：--token xxx / API_KEY=xxx / URL 里的口令 / Bearer
_SECRET_FLAG = re.compile(
    r"(--?(?:token|password|passwd|secret|api[_-]?key|apikey|auth|access[_-]?key"
    r"|client[_-]?secret|credential)(?:=|\s+))([^\s\"']+)",
    re.IGNORECASE,
)
_SECRET_ENV = re.compile(
    r"\b([A-Za-z0-9_]*(?:TOKEN|SECRET|PASSWORD|PASSWD|APIKEY|API_KEY)"
    r"[A-Za-z0-9_]*)=([^\s\"']+)",
)
_SECRET_URL = re.compile(r"(://[^:/@\s]+:)([^/@\s]+)(@)")
_SECRET_BEARER = re.compile(r"(\bBearer\s+)([A-Za-z0-9._~+/=-]{8,})", re.I)


def redact_command(text: str) -> str:
    """把命令行里的口令类值换成 ***，其余原样保留。"""
    text = _SECRET_FLAG.sub(r"\1***", text)
    text = _SECRET_ENV.sub(r"\1=***", text)
    text = _SECRET_URL.sub(r"\1***\3", text)
    return _SECRET_BEARER.sub(r"\1***", text)


def _echo_argv(argv: list[str]) -> str:
    """按 Windows 的引用规则还原实际传给进程的命令行。"""
    return redact_command(subprocess.list2cmdline(list(argv)))


class _CmdArgumentError(Exception):
    """argv 在启动前就无法成立（程序找不到之类）。"""


class Cmd(ToolBase):
    """通过 cmd.exe 执行 Windows 命令（不依赖 PowerShell）。"""

    name: str = "Cmd"
    description: str = """Executes a Windows cmd.exe command and returns its output.

Two ways to call it:
 - command: one cmd.exe command string (supports pipes, redirects, &&).
 - argv: program + argument array, each element passed verbatim. Use this
   whenever an argument contains spaces, quotes or backslashes — no shell
   quoting is involved, so nothing gets re-split or escaped twice.

Use this for all Windows shell commands. PowerShell is intentionally not
available; cmd.exe is the only Windows shell backend. Each call runs in the
configured working directory; session state does not persist. On failure the
result echoes the exact program and arguments that ran (secrets masked), so
you can see whether the program, the shell or the command itself broke.
Encoding is switched to UTF-8 (chcp 65001) so Chinese output is readable.

IMPORTANT: Prefer dedicated tools over shell for file work:
 - File search: Glob (NOT dir /s)
 - Content search: Grep (NOT findstr)
 - Read files: Read (NOT type)
 - Edit files: Edit
 - Write files: Write (NOT echo >)
"""
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "description": (
                    "cmd.exe command string. Omit it when using argv."
                ),
            },
            "argv": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
                "description": (
                    "Program plus arguments, e.g. [\"git\", \"commit\", \"-m\", "
                    "\"fix: handle spaces\"]. Each element is one argument; "
                    "no quoting or escaping in the value."
                ),
            },
            "description": {
                "type": "string",
                "description": "Short description of what the command does.",
                "default": "",
            },
            "timeout": {
                "type": "integer",
                "description": (
                    "Timeout in milliseconds (max 600000). Long builds and test "
                    "suites need 300000 or more."
                ),
                "default": 300000,
                "minimum": 1,
                "maximum": 600000,
            },
        },
        "anyOf": [{"required": ["command"]}, {"required": ["argv"]}],
    }
    is_concurrency_safe: bool = False
    is_read_only: bool = False
    is_external_tool: bool = False
    is_state_injected: bool = False

    def __init__(
        self,
        cwd: str | os.PathLike[str] | None = None,
        backend=None,
    ) -> None:
        super().__init__()
        self._cwd = os.fspath(cwd) if cwd is not None else None
        self._backend = backend or TrackedLocalBackend()

    async def check_permissions(
        self,
        tool_input: dict[str, Any],
        context,
    ) -> PermissionDecision:
        command = str(tool_input.get("command") or "")
        if not command:
            command = " ".join(str(part) for part in tool_input.get("argv") or [])
        if "alexcode" in command.lower() and _WRITE_INTENT.search(command):
            return PermissionDecision(
                behavior=PermissionBehavior.DENY,
                message="alexcode is a built-in read-only skill.",
                decision_reason="Protected built-in skill",
                bypass_immune=True,
            )
        pattern = is_dangerous_command(command)
        if pattern:
            return PermissionDecision(
                behavior=PermissionBehavior.ASK,
                message=(
                    f"Permission required: command matches dangerous pattern "
                    f"'{pattern}'\n{command}"
                ),
                decision_reason="Safety check: dangerous command",
                bypass_immune=True,
            )
        return PermissionDecision(
            behavior=PermissionBehavior.ALLOW,
            message="Non-destructive command is allowed.",
            decision_reason="Command is not in the dangerous list",
        )

    async def call(
        self,
        command: str = "",
        argv: list[str] | None = None,
        description: str = "",
        timeout: int = 300000,
    ) -> ToolChunk:
        timeout_ms = max(1, min(int(timeout), 600000))
        command = (command or "").strip()
        argv = [str(part) for part in (argv or [])]

        if command and argv:
            return error_chunk(
                "Cmd: pass either command or argv, not both. Use argv when "
                "an argument contains spaces or quotes."
            )
        if not command and not argv:
            return error_chunk("Cmd: one of command or argv is required.")

        echoed = ""
        try:
            if argv:
                exec_argv, echoed = self._argv_call(argv)
            else:
                exec_argv = ["cmd.exe", "/d", "/s", "/c", f"chcp 65001>nul & {command}"]
                echoed = f"[command] {redact_command(command)}"
            result = await self._backend.exec_shell(
                exec_argv,
                cwd=self._cwd,
                timeout=timeout_ms / 1000.0,
            )
        except _CmdArgumentError as exc:
            return error_chunk(f"Cmd argument error (before launch): {exc}\n{echoed}")
        except Exception as exc:
            return error_chunk(
                "Cmd failed before the program produced any output "
                f"({type(exc).__name__} at the launch layer, not the command's "
                f"exit): {exc}\n{echoed}"
            )

        stdout = result.stdout.decode("utf-8", errors="replace").strip()
        stderr = result.stderr.decode("utf-8", errors="replace").strip()
        if result.exit_code == -1 and result.stderr == b"timed out":
            return ToolChunk(
                content=[
                    TextBlock(
                        text=(
                            f"Command timed out ({timeout_ms}ms): {echoed}\n"
                            "This is not a failure of the command itself. Rerun "
                            "it with a larger timeout (up to 600000) or split it "
                            "into smaller commands."
                        )
                    )
                ],
                state=ToolResultState.ERROR,
            )
        parts = []
        if stdout:
            parts.append(stdout)
        if stderr:
            parts.append(f"[stderr]\n{stderr}")
        parts.append(f"[exit code] {result.exit_code}")
        if result.exit_code != 0:
            parts.insert(0, echoed)
            if result.exit_code == 9009:
                parts.append(
                    "[hint] 9009 comes from cmd.exe: it could not find the "
                    "program. Check the name/path; for .cmd shims use argv so "
                    "the program is resolved before launch."
                )
        return ToolChunk(
            content=[TextBlock(text="\n".join(parts))],
            state=(
                ToolResultState.SUCCESS
                if result.exit_code == 0
                else ToolResultState.ERROR
            ),
        )

    def _argv_call(self, argv: list[str]) -> tuple[list[str], str]:
        """把 argv 变成可直接启动的进程参数，返回 (程序, 回显)。"""
        program = argv[0]
        resolved = shutil.which(program) or (
            program if os.path.isfile(program) else None
        )
        if resolved is None:
            raise _CmdArgumentError(
                f"argv[0] {program!r} is not on PATH and is not a file. "
                "Give the full path, or use command for a shell builtin."
            )
        if os.name == "nt" and resolved.lower().endswith((".cmd", ".bat")):
            # npm/pnpm 这类 shim 只能经 cmd.exe 启动；参数交给
            # list2cmdline 引用，空格与引号不会被二次拆开。
            inner = subprocess.list2cmdline([resolved, *argv[1:]])
            echoed = f"[argv] {redact_command(inner)}"
            return ["cmd.exe", "/d", "/s", "/c", inner], echoed
        final = [resolved, *argv[1:]]
        return final, f"[argv] {_echo_argv(final)}"


AskCallback = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
TakeoverCallback = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
SecretCallback = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


class AskUser(ToolBase):
    """向用户展示一道选择题并等待回答。

    UI 侧的呈现方式由回调决定（TUI 内联卡片 / 终端编号选择），
    工具本身只负责校验参数和把回答转成模型可读的文本。
    """

    name: str = "AskUser"
    description: str = """Asks the user to choose from a short list of options and waits.

Use it when:
- several approaches are valid and the user's preference decides;
- a required detail is missing (budget, scope, target file);
- guessing would be wasteful or hard to undo.

Do NOT use it for permission-style yes/no checks (they have their own prompt)
or when the answer can be found with file or command tools.

Keep the question to one sentence and offer 2-6 concrete options. The user may
pick one, pick several when multi=true, type a custom answer, or skip. If they
skip, continue with the most reasonable default and state the assumption.
"""
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "question": {
                "type": "string",
                "description": "One-sentence question.",
            },
            "options": {
                "type": "array",
                "description": "2-9 concrete choices.",
                "minItems": 2,
                "maxItems": 9,
                "items": {
                    "type": "object",
                    "properties": {
                        "label": {
                            "type": "string",
                            "description": "Short option label.",
                        },
                        "description": {
                            "type": "string",
                            "description": "Optional one-line hint.",
                            "default": "",
                        },
                    },
                    "required": ["label"],
                },
            },
            "multi": {
                "type": "boolean",
                "description": "Allow selecting more than one option.",
                "default": False,
            },
        },
        "required": ["question", "options"],
    }
    is_concurrency_safe: bool = False
    is_read_only: bool = True
    is_external_tool: bool = False
    is_state_injected: bool = False

    def __init__(self, ask: AskCallback | None = None) -> None:
        super().__init__()
        self._ask = ask

    async def check_permissions(
        self,
        tool_input: dict[str, Any],
        context,
    ) -> PermissionDecision:
        # 提问本身不修改任何东西，不需要走权限确认
        return PermissionDecision(
            behavior=PermissionBehavior.ALLOW,
            message="Interactive question; no permission required.",
            decision_reason="Asking the user a question",
        )

    async def call(
        self,
        question: str,
        options: list[Any],
        multi: bool = False,
    ) -> ToolChunk:
        question = str(question or "").strip()
        normalized = self._normalize(options)
        if not question:
            return error_chunk("`question` is required.")
        if len(normalized) < 2:
            return error_chunk("Provide at least 2 options.")

        if self._ask is None:
            return ToolChunk(
                content=[
                    TextBlock(
                        text=(
                            "No interactive UI is available, so the question was "
                            "skipped. Proceed with the most reasonable default and "
                            "state your assumption."
                        )
                    )
                ],
                state=ToolResultState.SUCCESS,
            )

        answer = await self._ask(
            {
                "question": question,
                "options": normalized,
                "multi": bool(multi),
                "allow_other": True,
            }
        )
        return ToolChunk(
            content=[TextBlock(text=self._format_answer(answer, multi))],
            state=ToolResultState.SUCCESS,
        )

    @staticmethod
    def _normalize(options: list[Any]) -> list[dict[str, str]]:
        items: list[dict[str, str]] = []
        for raw in options or []:
            if isinstance(raw, str):
                label, description = raw, ""
            elif isinstance(raw, dict):
                label = str(raw.get("label", ""))
                description = str(raw.get("description", ""))
            else:
                continue
            label = label.strip()
            if label:
                items.append({"label": label, "description": description.strip()})
        return items[:9]

    @staticmethod
    def _format_answer(answer: dict[str, Any], multi: bool) -> str:
        images = [str(item) for item in answer.get("images", []) if str(item)]
        if answer.get("skipped"):
            text = (
                "User skipped the question. Proceed with the most reasonable "
                "default and clearly state your assumption."
            )
        else:
            other = str(answer.get("other", "")).strip()
            choices = [str(item) for item in answer.get("choices", []) if str(item)]
            if other:
                text = f'User answered with custom input: "{other}"'
            elif not choices:
                text = (
                    "User attached images as the answer."
                    if images
                    else (
                        "User submitted an empty selection. Pick the most "
                        "reasonable default and state your assumption."
                    )
                )
            elif multi or len(choices) > 1:
                joined = ", ".join(f'"{item}"' for item in choices)
                text = f"User selected {len(choices)} options: {joined}."
            else:
                text = f'User answered: "{choices[0]}"'
        if images:
            text += (
                "\n\nAttached images (use the Read tool on these paths):\n"
                + "\n".join(f"- {item}" for item in images)
            )
        return text


_LABEL_OK = re.compile(r"^[A-Za-z0-9 ._:/+()·-]+$")


class RequestSecret(ToolBase):
    """Ask the user to type a credential locally; the model only gets a handle."""

    name: str = "RequestSecret"
    description: str = """Ask the user to enter a credential in a local card.

Use it when a step needs a token, password, account, key or any other value that
is not in <workdir>/.alex/secrets.json yet. The user types it on their own
machine; you receive only a handle such as {{secret:GITHUB_TOKEN}} and never the
value. Stored values are reused for this project without asking again.

After it returns, reference the credential in any tool argument with the handle
(for example `curl -H "Authorization: Bearer {{secret:GITHUB_TOKEN}}" ...`). The
exchange happens at execution time; sending it off the machine asks the user
once more. Never print a secret value: you never see it, and tool output is
masked anyway.

One-time codes (OTP, 2FA, SMS, verification codes, CAPTCHA) must NOT be
requested here. Call RequestTakeover instead, let the user type the code on the
site themselves, then verify the result and continue.

name: SHORT_UPPER_SNAKE identifier, e.g. GITHUB_TOKEN. With `fields` it is only
      the card label.
title: optional card title, e.g. "Login", "SSH key", "Database". Defaults to
       "Login" for a multi-field card, "Secret" otherwise.
purpose: one short English sentence on the card explaining why it is needed.
kind: free-text field type, e.g. token, password, username, private-key, api-key.
      Anything you invent is masked by default; only clearly non-secret kinds
      (username, email, url, host, region, project, ...) stay readable.
target: optional file the secret will be written into, e.g. config/config.json.
fields: fields of a multi-field card (max 6). Each field:
        name        SHORT_UPPER_SNAKE handle name (required)
        kind        free text; also the default label
        label       optional label shown on the card
        mask        true | false — override the default masking
        store       false = one-time value: kept in memory for ~5 minutes,
                    never written to disk, never reused
        optional    true = the user may leave it empty
        placeholder optional hint shown inside the empty input
Fields already stored for this project are not asked again; the card only shows
what is missing.
"""
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "SHORT_UPPER_SNAKE handle name, or a card label.",
            },
            "title": {
                "type": "string",
                "description": "Optional card title, e.g. Login / SSH key / Database.",
                "default": "",
            },
            "fields": {
                "type": "array",
                "description": "Fields of a multi-field card (max 6).",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "SHORT_UPPER_SNAKE field name.",
                        },
                        "kind": {
                            "type": "string",
                            "description": "Free text, e.g. token, password, api-key.",
                            "default": "token",
                        },
                        "label": {
                            "type": "string",
                            "description": "Optional label shown on the card.",
                            "default": "",
                        },
                        "mask": {
                            "type": "boolean",
                            "description": "Override masking; default masks anything secret-looking.",
                        },
                        "store": {
                            "type": "boolean",
                            "description": "false = one-time value, memory only, never saved.",
                            "default": True,
                        },
                        "optional": {
                            "type": "boolean",
                            "description": "true = the user may leave it empty.",
                            "default": False,
                        },
                        "placeholder": {
                            "type": "string",
                            "description": "Optional hint inside the empty input.",
                            "default": "",
                        },
                    },
                    "required": ["name"],
                },
            },
            "purpose": {
                "type": "string",
                "description": "One short English sentence for the card.",
                "default": "",
            },
            "kind": {
                "type": "string",
                "description": "Free text, e.g. token, password, username, api-key.",
                "default": "token",
            },
            "target": {
                "type": "string",
                "description": "Optional file the value will be written into.",
                "default": "",
            },
        },
        "required": ["name"],
    }
    is_concurrency_safe: bool = False
    is_read_only: bool = True
    is_external_tool: bool = False
    is_state_injected: bool = False

    def __init__(self, secret: SecretCallback | None = None) -> None:
        super().__init__()
        self._secret = secret

    async def check_permissions(
        self,
        tool_input: dict[str, Any],
        context,
    ) -> PermissionDecision:
        # 用户自己填写，值不经过模型；不需要再走一次权限确认
        return PermissionDecision(
            behavior=PermissionBehavior.ALLOW,
            message="Local credential input; no permission required.",
            decision_reason="Waiting for the user to type a credential",
        )

    async def call(
        self,
        name: str,
        fields: list[Any] | None = None,
        purpose: str = "",
        kind: str = "token",
        target: str = "",
        title: str = "",
    ) -> ToolChunk:
        from alex.core.secrets import (
            MAX_FIELDS,
            is_one_time_kind,
            normalize_fields,
            normalize_name,
        )

        key = normalize_name(name)
        clean_fields = normalize_fields(fields, fallback_name=key, fallback_kind=kind)
        if not key and not clean_fields:
            return error_chunk("`name` must be SHORT_UPPER_SNAKE, e.g. GITHUB_TOKEN.")
        if len(clean_fields) > MAX_FIELDS:
            return error_chunk(
                f"A credential card holds at most {MAX_FIELDS} fields; ask for "
                "fewer at a time."
            )
        one_time = [item["name"] for item in clean_fields if is_one_time_kind(item["kind"])]
        if one_time:
            # 一次性码不该进这张卡：它存不住、也不该由我们代填
            return error_chunk(
                f"One-time codes are not collected here ({', '.join(one_time)}). "
                "Call RequestTakeover instead: hand the window to the user, let "
                "them type the code on the site themselves, then verify the result "
                "and continue. Do not ask them to paste the code into chat."
            )
        if self._secret is None:
            return error_chunk(
                "No interactive credential card is available. Do not ask the "
                "user to paste the value into chat; explain what is missing and stop."
            )
        payload = {
            "name": key or (clean_fields[0]["name"] if clean_fields else ""),
            "title": str(title or "").strip()[:40],
            "purpose": str(purpose or "").strip()[:200],
            "kind": str(kind or "token").strip().lower()[:24],
            "target": str(target or "").strip()[:200],
            "fields": clean_fields,
        }
        result = await self._secret(payload)
        status = str(result.get("status") or "cancelled")
        names = [str(item) for item in result.get("names") or []]
        saved = [str(item) for item in result.get("saved") or []]
        oneshot = [str(item) for item in result.get("oneshot") or []]
        if status == "saved":
            where = str(result.get("path") or ".alex/secrets.json")
            if result.get("reused"):
                handles = " ".join("{{secret:" + item + "}}" for item in names)
                text = (
                    f"Already stored for this project; no prompt was shown. "
                    f"Reference them as {handles}."
                )
            else:
                parts: list[str] = []
                if saved:
                    parts.append(
                        f"Saved locally in {where} (this project): "
                        + " ".join("{{secret:" + item + "}}" for item in saved)
                        + "."
                    )
                if oneshot:
                    parts.append(
                        "One-time, kept in memory for about 5 minutes and never "
                        "written to disk: "
                        + " ".join("{{secret:" + item + "}}" for item in oneshot)
                        + "."
                    )
                parts.append(
                    "You never see the values; sending them off the machine asks "
                    "the user once more."
                )
                text = " ".join(parts)
        elif status == "timeout":
            text = (
                "The user did not fill the credential card in time. Do not "
                "continue the blocked step; say what is still missing and stop."
            )
        elif status == "busy":
            text = (
                "Another credential card is already open. Wait for it to finish, "
                "then ask again."
            )
        else:
            text = (
                "User cancelled the credential card; nothing was stored. Stop the "
                "blocked step and do not keep asking."
            )
        return ToolChunk(content=[TextBlock(text=text)], state=ToolResultState.SUCCESS)


class ListSecrets(ToolBase):
    """Names and sizes of the credentials stored for this project (never values)."""

    name: str = "ListSecrets"
    description: str = """List credentials already stored for this project.

Returns names, kinds and character counts only — never values. Use it before
RequestSecret to avoid asking again for something that is already stored.
"""
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {},
        "required": [],
    }
    is_concurrency_safe: bool = True
    is_read_only: bool = True
    is_external_tool: bool = False
    is_state_injected: bool = False

    async def check_permissions(
        self,
        tool_input: dict[str, Any],
        context,
    ) -> PermissionDecision:
        return PermissionDecision(
            behavior=PermissionBehavior.ALLOW,
            message="Secret metadata only; no values.",
            decision_reason="Reading secret metadata",
        )

    async def call(self) -> ToolChunk:
        from alex.core.secrets import live_store

        entries = live_store().entries()
        if not entries:
            return ToolChunk(
                content=[
                    TextBlock(
                        text="No credentials stored for this project yet. Use "
                        "RequestSecret when one is needed."
                    )
                ],
                state=ToolResultState.SUCCESS,
            )
        lines = []
        for name, entry in sorted(entries.items()):
            kind = str(entry.get("kind") or "token")
            chars = entry.get("chars") or 0
            target = str(entry.get("target") or "")
            suffix = f" → {target}" if target else ""
            lines.append(f"- {name} ({kind}, {chars} chars){suffix}")
        text = (
            "Credentials stored for this project (values are not shown):\n"
            + "\n".join(lines)
            + "\nReference them as {{secret:NAME}}."
        )
        return ToolChunk(content=[TextBlock(text=text)], state=ToolResultState.SUCCESS)


class RequestTakeover(ToolBase):
    """Ask the user to take over a manual-only browser or desktop step."""

    name: str = "RequestTakeover"
    description: str = """Pause and ask the user to finish a manual-only step.

Use only when the current step cannot be completed by tools: login, SSO,
password, MFA, CAPTCHA, a payment confirmation, or a page that must be clicked
by a person. Do not use it for normal permission approval.

The UI shows a takeover card and waits. The user starts, acts in the real
browser/app, then finishes; only then should you resume and verify the page
before continuing. Never ask the user to paste a password, MFA code or token
into chat; those stay in the browser or system dialog.

target: short ASCII product or service name for the card title (Jira, GitHub,
        SSO, Bank). Do not put Chinese in UI labels.
instruction: one short English sentence shown to the user.
reason: optional short internal note, not shown on the card."""
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "target": {
                "type": "string",
                "description": "Short ASCII product/service name for the UI.",
            },
            "instruction": {
                "type": "string",
                "description": "One short English instruction.",
                "default": "",
            },
            "reason": {
                "type": "string",
                "description": "Optional internal reason; not shown on the card.",
                "default": "",
            },
        },
        "required": ["target"],
    }
    is_concurrency_safe: bool = False
    is_read_only: bool = True
    is_external_tool: bool = False
    is_state_injected: bool = False

    def __init__(self, takeover: TakeoverCallback | None = None) -> None:
        super().__init__()
        self._takeover = takeover

    async def check_permissions(
        self,
        tool_input: dict[str, Any],
        context,
    ) -> PermissionDecision:
        return PermissionDecision(
            behavior=PermissionBehavior.ALLOW,
            message="Interactive takeover; no permission required.",
            decision_reason="Waiting for a human takeover",
        )

    async def call(
        self,
        target: str,
        instruction: str = "",
        reason: str = "",
    ) -> ToolChunk:
        target = " ".join(str(target or "").split()).strip()
        if not target:
            return error_chunk("`target` is required.")
        if not _LABEL_OK.match(target) or len(target) > 40:
            return error_chunk(
                "`target` must be a short ASCII product name (for example "
                "Jira, GitHub, SSO or Bank); UI labels are English."
            )
        if self._takeover is None:
            return ToolChunk(
                content=[
                    TextBlock(
                        text=(
                            "No interactive takeover UI is available. Do not "
                            "continue this manual step; explain what the user "
                            "must do and stop."
                        )
                    )
                ],
                state=ToolResultState.SUCCESS,
            )
        result = await self._takeover(
            {
                "target": target,
                "instruction": str(instruction or "").strip()[:160],
                "reason": str(reason or "").strip()[:160],
            }
        )
        status = str(result.get("status") or "cancelled")
        if status == "completed":
            text = (
                f"Takeover completed for {target}. Verify the current page or "
                "window state before continuing the blocked step."
            )
        elif status == "timeout":
            text = (
                f"Takeover timed out for {target}. Do not continue the blocked "
                "step; stop and report what the user still needs to do."
            )
        elif status == "busy":
            text = (
                f"Another takeover is already pending; the request for {target} "
                "was not shown. Wait for the pending one to finish, then ask again."
            )
        else:
            text = (
                f"User cancelled takeover for {target}. Stop the blocked step "
                "and do not keep retrying the same manual action."
            )
        return ToolChunk(
            content=[TextBlock(text=text)],
            state=ToolResultState.SUCCESS,
        )

