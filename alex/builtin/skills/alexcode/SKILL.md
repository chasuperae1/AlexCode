---
name: alexcode
description: AlexCode 的功能说明书：TUI 命令与快捷键、模型与思考强度、权限模式、设置页（Tokens/Rules/Skills/MCP/Memory/Preference）、主题、队列与目标模式、记忆、消息回溯、子代理派发，以及规则与技能的三层作用域（builtin/global/workspace）和新增/修改 MCP、Skill、Rule、模型的配置方法。用户问 AlexCode 有什么功能、怎么用、怎么配置或怎么扩展时使用。
---

# AlexCode 功能说明书

本技能是 AlexCode（本项目）的完整功能手册，同时说明如何通过文件扩展它自己。
路径分三类：**项目根目录**（包含 `alex/` 的那一层，只放代码和 `config/config.example.json` 模板）、
**用户级目录** `~/.alex/`（聊天记录、日志、技能、规则，以及 `config.json`、`mcp_servers.json`）、
**工作区目录** `<workdir>/.alex/`（默认 `agent_workspace/.alex/`）。
`ALEX_HOME` 可改用户级目录的位置；旧版放在代码目录的配置在启动时已搬进 `~/.alex/`。
不要写死用户名、盘符或安装位置；需要绝对路径时先用 `Read`/`Glob` 确认再拼。

> **本技能是内置技能**：始终启用、不可在设置里关闭，`Write`/`Edit`/删除与 shell 写入都会被拒绝。
> 不要尝试修改它；确实需要更新时，告知用户由用户手动编辑。

## 0. 使用约定

- 用户问“AlexCode 能做什么 / 某功能怎么用 / 怎么配置”时，依据本手册回答，不要凭空猜测。
- 用户要求改**其他**技能、规则、MCP 或模型配置时，按第 8 节操作；改完调用 `RequestReload` 安排本轮结束后自动重载，不要要求用户手动输入 `/reload`。
- 不修改 `site-packages/agentscope` 框架源码，也不复制框架源码到项目里。

## 1. 界面与交互

- **启动页**：顶部 AlexCode 字符画（随主题上下渐变），下面是 Skills / Session /
  Daemon / Model / MCP 五个阶段的进度；加载完成前输入被锁定。
- **顶栏**：显示当前模型、思考强度、权限模式与队列状态；主题名显示在状态栏。
- **输入框**：`Enter` 发送，`Shift+Enter` 换行，最多显示 6 行；输入 `/` 打开命令面板。
- **快捷键**：`Ctrl+T` 循环主题，`Ctrl+L` 清屏，`Ctrl+O` 开关调试日志，
  `Ctrl+Q` 退出，`Ctrl+V` / `Alt+V` / `F6` 粘贴剪贴板截图。
- **点击交互**：点击用户消息可恢复到该条消息（可复制后重新编辑）；
  点击每轮回复下方的变更摘要可查看文件 diff。
- **Esc**：生成中按 Esc 停止回复；有弹窗时 Esc 关闭弹窗。
- 同一台机器只允许运行一个 AlexCode 实例；重复启动会提示并退出。

## 2. 斜杠命令

| 命令 | 作用 |
|---|---|
| `/model` | 选择模型，再选择该模型的思考强度 |
| `/permission` | 选择权限模式（accept / bypass / explore） |
| `/settings` | 打开设置页（Tokens / Rules / Skills / MCP / Memory / Preference） |
| `/cd` | 切换工作区（带目录选择器） |
| `/theme` | 切换主题（也可 `Ctrl+T`） |
| `/reload` | 重载配置、技能、规则、MCP 与模型 |
| `/compact` | 手动压缩上下文 |
| `/queue` | 把请求拆成多个任务并串行执行，如 `/queue 任务A; 任务B` |
| `/goal` | 目标模式：执行者与独立验收者循环，直到目标通过校验 |
| `/image` | 发送图片，如 `/image <路径> [说明]` |
| `/init memory` | 清空长期记忆 |
| `/clear` | 清空当前会话 |
| `/help` | 显示命令速查 |
| `/exit` | 退出 |

## 3. 模型与思考强度

- 支持三类 provider：`deepseek`、`openai`（及 `openai-compatible`）、`custom`（公司内网网关）。
- 思考强度档位按 provider 预设：
  - deepseek：`off` / `high` / `max`（映射 `thinking_enable` 与 `reasoning_effort`）
  - openai：`none` / `minimal` / `low` / `medium` / `high` / `xhigh`
  - custom：默认 `low` / `medium` / `high`，可在 profile 的 `reasoning.levels` 里覆盖
- 网关实际是 OpenAI 协议时，在 profile 里加 `"canonical": "openai"`，档位与参数就按 OpenAI 走。
- 顶栏模型名后直接显示当前档位（如 `deepseek-flash · high`）；`/model` 里选过的档位按模型名记忆。
- 模型配置写在 `~/.alex/config.json` 的 `model` 段，可选项在 `model_profiles` 中预置。

## 4. 权限模式

- `accept`：文件修改与危险命令需要确认，其余自动放行。
- `bypass`：全部自动放行。
- `explore`：只读，任何修改都被拒绝。
- 危险命令由 `~/.alex/config.json` 的 `dangerous_commands` 正则判断；确认框可选
  允许一次 / 总是允许 / 拒绝。

## 5. 设置页

`/settings` 打开，分类顺序固定为 **Tokens、Rules、Skills、MCP、Memory、Preference**。

- **Tokens**：上下文窗口、已用比例、会话累计输入/输出/缓存。
- **Rules**：按作用域分组列出规则，组头显示路径、条数与优先级；可启用/排除、点开阅读全文。
  末尾的 `Merge order` 卡片给出实际注入顺序。
- **Skills**：按作用域分组列出技能，可启用/排除、点开阅读全文；`alexcode` 为只读条目，
  开关锁定且始终启用。末尾的 `Merge order` 卡片给出注册结果，被内层覆盖的同名技能划删除线。
- **MCP**：服务器连接状态与每个工具的开合。
- **Memory**：`MEMORY.md`、`LESSONS.md` 与每日日志，可点开阅读。
- **Preference**：显示模式（Developer / Concise）、主题与通知开关。

关闭设置页后，技能/规则的改动会重建 agent；其他改动走一次 `/reload`。

### 5.1 规则与技能的三层作用域

| 作用域 | 路径 | 说明 |
|---|---|---|
| builtin | `alex/builtin/rules`、`alex/builtin/skills` | 随包发布、应用内只读保护（文件保持可写以支持 git 更新）、始终启用，设置页不可关闭 |
| global | `~/.alex/rules`、`~/.alex/skills` | 用户级，跨工作区复用；`~/.alex/config.json` 的 `global_dir` 可改 |
| workspace | `<workdir>/.alex/rules`、`<workdir>/.alex/skills` | 当前工作区，优先级最高 |

合并语义：

- **规则叠加**：三层全部注入 system prompt，同名文件也**不**覆盖；workspace 后注入、优先级更高。
  每段带 `<rule scope="..." file="...">` 来源标记。另外 `<workdir>/AGENTS.md`（配置里的 `extra_rules`）
  作为 workspace 作用域的附加规则一起注入。
- **技能同名覆盖**：只保留最内层（workspace > global > builtin），避免向 Toolkit 注册两个同名工具。
- 可见性开关用 `scope:name` 复合键。`global:` 项存在 `~/.alex/config.json` 的 `excluded_rules` /
  `excluded_skills`；`workspace:` 项存在该工作区自己的 `~/.alex/sessions/<工作区键>/settings.json`，
  关掉 `global:pdf` 不会连带关掉 `workspace:pdf`；builtin 条目拒绝关闭。

记忆不参与作用域合并：只有当前工作区一份，放在 `<workdir>/.alex/Memory`。

按项目区分的设置（跟着工作区走，不进共享 `~/.alex/config.json`，也不进仓库）：

| 键 | 位置 | 语义 |
| --- | --- | --- |
| `permission_mode` | `~/.alex/sessions/<工作区键>/settings.json` | 权限姿态；`~/.alex/config.json` 里那份只是没覆盖过的工作区的默认值 |
| `subagent_level` | 同上 | 子代理派发强度（off / balanced / always） |
| `snapshot_exclude` | 同上 | 快照排除项，整份覆盖全局那份 |
| `excluded_rules` / `excluded_skills` | 同上 | `workspace:name` 形式的排除项 |
| `mcp` | 同上 | MCP 启用面：`{server: {"enabled": bool, "disable_tools": [...]}}` |
| `dangerous_commands` / `extra_rules` | 同上 | 只做追加，全局基线不减 |

`~/.alex/mcp_servers.json` 仍是全局的（有哪些 server、怎么连）；哪个项目用得上、关哪些工具由 `mcp` 决定。
`/reload` 会重读共享配置，所以 `apply_workspace_settings()` 必须在 `reload_config()` 之后补一次。

### 5.2 本机凭据库

用户在自己机器上填 token / 密码 / 账号，模型只拿句柄，永远看不到值。

| 项 | 说明 |
|---|---|
| 存放位置 | `<workdir>/.alex/secrets.json`，**一个项目一份**，换项目互不可见 |
| 加密 | Windows 用 DPAPI（绑定当前用户），类 Unix 用 Fernet（密钥在 `~/.alex/keys/secrets.key`） |
| 句柄语法 | `{{secret:NAME}}`，`NAME` 为 `SHORT_UPPER_SNAKE`，如 `{{secret:GITHUB_TOKEN}}` |
| 条目字段 | `kind`、`target`、`chars`、`created`、`updated`、`cipher`、加密后的 `value`、可选的 `hosts` |
| 一次性值 | 不进文件，只在进程内存里活约 5 分钟（`store: false`），**按项目分桶**（换项目看不到别处刚填的值），同样脱敏、同样逐次批准；有效期内句柄可多次引用，过期即弃 |
| 文件损坏 | 读不出来的 `secrets.json` 会被挪成 `secrets.json.bad-<时间戳>` 留底，然后从空库开始——不会静默覆盖已存的值，也不会让所有工具调用报错 |

四条硬约束（缺一条这个设计就不成立）：

1. **单向注入**：值只从用户输入走到执行边界，永不进模型上下文、历史、事件日志和快照。
2. **输出脱敏**：工具回包、命令输出、文件读取结果回模型前，所有已登记的值替换成 `***`。
3. **落盘与复用**：值写进项目文件后，读该文件同样脱敏，否则"写进去再读出来"就绕过去了；
   同一项目里再需要同一个名字时直接复用，不再弹卡。
4. **出网逐次批准**：句柄出现在会发往外部的调用里时先弹卡显示目标主机，可"按主机记住"
   （一次性值不吃这一条，它每次都问）。**shell 永远逐次问**：命令里能认出 URL 就按那个
   主机显示，认不出就是 `local shell`，而 `local shell` 进不了白名单——否则点一次"记住"
   之后任何 `curl` 都能把值送走。

字段口径由 `alex/core/secrets.py` 统一归一化，工具、会话、卡片都从它取值：

| 字段 | 含义 | 缺省 |
|---|---|---|
| `name` | `SHORT_UPPER_SNAKE` 句柄名 | 必填 |
| `kind` | 自由文本（≤24），如 `token` / `password` / `db-host` / `ssh-passphrase` | `token` |
| `label` | 卡片上的标签（≤40），不填就按 `kind` 生成 | 空 |
| `mask` | 是否遮罩。显式值优先；缺省时**除明文种类外一律遮罩**（明文种类只有 username / email / url / host / region / project 等） | 遮罩 |
| `store` | `false` = 一次性值，只进内存、不落盘；约 5 分钟内句柄可多次引用，过期即弃 | `true` |
| `optional` | `true` = 用户可以留空 | `false` |
| `placeholder` | 空输入框里的提示（≤60） | 空 |

一张卡最多 6 个字段；超限由 `RequestSecret` 直接报错。

用法：

- 工具：`ListSecrets()` 看已存的名字与字符数（永远不含值）；`RequestSecret(name, purpose, kind)`
  弹单字段卡；多字段用 `fields=[{name, kind, label, mask, store, optional, placeholder}]`，
  `title` 决定卡片标题（不填就按"像不像登录"猜 Login / Secret）。
- 只问缺的：已经存过的字段不会再画出来，卡片上只留一行"Already stored"提示；全部已存则
  静默复用、不弹卡。
- 卡片键盘：Enter 在非末项是"下一项"、末项才提交（右下角提示跟着焦点走）；缺必填项时在框旁
  显示"⚠ Required"而不是静默移焦点；单字段卡 Enter 直接提交；Esc 取消。窄屏或中文标签太长时
  标签自动堆到输入框上方，按真实显示宽度（中文两列）对齐，不再截断。
- **登录先要凭据**：先用 `ListSecrets` 查本项目已存的，缺了就用一张 `fields` 卡问用户名和密码
  （都 `store: true`），拿到句柄后自己填表或发请求；不要把整段登录交给接管，也不要让用户把
  密码发到聊天里。
- **一次性码不走这张卡**：kind 里带 otp / totp / hotp / 2fa / mfa / captcha / 验证码 / 短信 的字段
  会被 `RequestSecret` 拒绝，改由用户在自己浏览器里完成那一步；账号密码仍走凭据卡自动填。
  `RequestTakeover` 只用于工具确实做不到的步骤：验证码 / 扫码 / MFA / 支付确认 / 必须真人点击的
  SSO 交互。调用前先等几秒、复查页面，确认这些元素已在屏幕上，并填 `evidence` 说明看到了什么；
  页面只是慢就继续等，缺 evidence 或"还在加载"会被拒绝。
- 确实需要"用完即弃"的值（比如一次性下载口令）用 `store: false`。
- 句柄可以写进任何工具参数：`Cmd(argv=["curl.exe", "-H", "Authorization: Bearer {{secret:GITHUB_TOKEN}}", "..."])`、
  配置文件内容、请求头。替换只发生在真正执行时。
- 轮换：同名再 `RequestSecret` 一次会覆盖（`created` 保留，`updated` 刷新）；删除：删掉
  `secrets.json` 里的条目或整个文件，下次需要时会重新问。卡片上的值一经提交立即清空。
- 同一个句柄名对应一个值；登录的两段凭据是两个名字（如 `STAGING_USER` / `STAGING_PASS`）。
- 不要在正文里让用户把凭据发到聊天，也不要自己去读 `secrets.json` 取值。


## 6. 主题

内置五套：Crimson（默认）、Dark（黑蓝）、Light、Mono（白底黑线）、Ember（暖橙）。
`/theme` 弹窗选择或 `Ctrl+T` 循环，选择结果持久化在 `~/.alex/tui.json`，重启保持。
启动页字符画、阶段圆点、进度条都会跟随主题色。

## 7. 记忆、队列与回溯

- **记忆**：只跟当前工作区走，目录是 `<workdir>/.alex/Memory`。每轮任务流水写入
  `memory/YYYY-MM-DD.md`，后台定期合并到 `MEMORY.md`；上下文压缩时沉淀的长期经验写入
  `LESSONS.md`。回答“最近做过什么”先读 `MEMORY.md`；换工作区就是另一套记忆。
- **队列**：`/queue 任务A; 任务B; 任务C` 串行执行，规划完成后等用户确认开始；
  顶部任务栏显示进度，中断后已完成的任务不会叠加到下一轮。规划按"能独立下结论的交付物"
  拆：一个任务就是"干完能验收、失败能单独判 blocked"的一件事，同一条流水线（查库→回填
  →校验同一批行）算一个任务，同一份文件只能串行的活也合成一个任务并在标题写明范围。
  所以 10 行 case 回填四列给 2-3 个任务，而不是 30 个。
- **目标模式**：`/goal <目标>` 启用执行/验收循环，验收者只读检查工作区，不通过就继续修。
- **回溯**：点击任一用户消息，选择恢复到该条消息；会话快照保存在 `~/.alex/snapshots`，
  但不会改动框架源码。历史恢复后可以继续对话或重新编辑。
- **图片**：`/image <路径> [说明]` 或直接粘贴截图；输入框里的 `[image-N]` 占位符可整体退格删除。

## 8. 扩展 AlexCode

### 8.1 通用流程

1. **收集信息**：缺关键参数先问用户（MCP 启动命令/URL、模型的 provider/base_url/密钥变量名）。
2. **读现状**：先 `Read` 目标文件，避免覆盖已有配置。
3. **写文件**：用 `Write`/`Edit`，保持 JSON 合法、YAML frontmatter 完整。
4. **自检**：重新 `Read` 一次，并对 JSON 做格式校验（用平台自带解析器或临时脚本，不要内联表达式）。
5. **请求自动重载（硬性要求）**：动了 MCP / Skill / Rule / 模型配置，在所有相关
   编辑完成后调用 `RequestReload`（可附带 `reason`）。它只登记重载，会在本轮回复
   及收尾真正结束后自动重建运行时；不要要求用户手动输入 `/reload`。同一个请求里
   多次调用会合并成一次重载。若重载后需要自动验证，传
   `followup="用 Skill 工具读取 my-skill 验证"`，重载成功后会话会自动开始验证轮，
   不必让用户再发一条消息。
6. **验证**：告诉用户配置已写入、将在本轮回复结束后自动重载；若传了 `followup`，
   验证会随后自动进行。重载完成后底部提示会显示 `Reloaded: N MCP server(s) · <模型名>`。
   若重载失败，提示会保留为 `Reload failed`，按第 10 节排查。

### 8.2 新增 MCP

文件：`~/.alex/mcp_servers.json`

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

- `type` 缺省为 `stdio`；`stdio` 必须有 `command`，可选 `args`、`env`；`http` 必须有 `url`，可选 `headers`。
- 名称用简短英文小写，它会成为工具名前缀 `mcp__<名称>__<工具名>`。
- 新增前确认 `command` 在本机可用（Windows：`where npx`；类 Unix：`command -v npx`）。
- 只做追加，不要删除用户已有的 server 配置；单个服务失败只跳过该服务，错误写在 `~/.alex/logs/mcp.log`。

### 8.3 新增 Skill

目录按作用域三选一，**优先放最内层**：

- 工作区：`<workdir>/.alex/skills/<name>/SKILL.md` —— 只给当前项目用
- 用户级：`~/.alex/skills/<name>/SKILL.md` —— 跨项目复用
- 内置：`alex/builtin/skills/<name>/SKILL.md` —— 随包发布，需用户同意；文件系统保持可写以支持 `git pull` 更新，由应用内工具守卫禁止 AI 直接改写

```markdown
---
name: my-skill
description: 一句话说明什么时候该用这个技能（模型判断是否调用的唯一依据）
---

# 正文：具体步骤、命令、注意事项
```

- `name` 与目录名一致（小写、连字符），frontmatter 必须有 `name` 和 `description`。
- 正文是给模型看的操作手册：步骤化、可执行、包含验证方式；不写死本机路径和密钥。
- **同名技能只保留最内层**，外层会被静默覆盖；两个都要保留时必须改名字。
- 写完后调用 `RequestReload(followup="用 Skill 工具读取 my-skill 并验证")` 安排自动重载与重载后验证。

### 8.4 新增 Rule 或切换模型

- 规则按作用域三选一，**优先放最内层**：
  - 工作区：`<workdir>/.alex/rules/<topic>.md`（或工作区根目录的 `AGENTS.md`）
  - 用户级：`~/.alex/rules/<topic>.md`
  - 内置：`alex/builtin/rules/<topic>.md`
- 规则是纯 Markdown、无 frontmatter，每次请求都会拼进 system prompt；三层**叠加**，
  同名文件也全部生效，workspace 后注入、优先级更高。只写长期有效的约束，越短越好；一条规则一个文件。
- 模型：改 `~/.alex/config.json` 的 `model` 段（`provider`、`name`、`base_url`、`api_key_env`），
  密钥只写进 `.env`（应在 `.gitignore` 中），不要写进配置，也不要打印在对话里。
- 需要新增 provider 分支时，先在 `alex/core/agent.py` 的 `build_model()` 里用框架自带模型类接入，
  禁止复制框架源码；此类代码改动前必须先征得用户同意。

### 8.5 默认能力约定

- **联网搜索**：优先内置 `WebSearch`（无需 API Key），需要正文时用 `Cmd` 的 `curl.exe`；
  有反爬或必须执行 JS 时再用浏览器类 MCP。
- **命令执行**：Windows 用 `Cmd`（cmd.exe，UTF-8）；类 Unix 用 `Bash`。Windows 上不再提供 PowerShell。
  - 程序调用优先用 `argv`（参数数组，逐字传递，避开引号/转义/`%` 展开）；只有需要管道 `|`、重定向 `>`、`&&`、内建命令（`cd`、`dir`、`type`、`copy`、`del`）或 `%VAR%` 时才用 `command` 字符串。
  - `cmd.exe` 不把单引号当引号、不支持 `$env:`/`Get-ChildItem` 等 PowerShell 语法和 `ls`/`cat`/`grep` 等 Unix 命令；字符串参数用双引号，Windows 下对应 `dir`/`type`/`findstr`。
  - 进入子目录用 `Cmd(cwd="子目录")`；`cd` 只在本次调用有效，不要假设它在下一次调用中保留。
- **工作区**：默认 `agent_workspace/`，用 `/cd` 切换；文件操作优先专用工具，不要用 shell 代替。

## 9. 子代理派发

主代理拥有 `Subagent` 工具，可以派发独立子代理。没有预设角色：角色、职责和任务全部由
`prompt` 定义。子代理不能再派发（最多两层：主代理 + 一层子代理）。

**什么时候派发**
- 子任务独立、自包含且需要多步工具调用，例如探索陌生代码库、独立调研、批量检查。
- 中间产物（大量搜索结果、长文件、日志）不必留在主对话里，派发可以保护主上下文。
- 多个互不依赖的任务需要同时推进。

**什么时候不要派发**
- 一步就能完成的事：读一个文件、跑一条命令、回答一个概念问题。
- 需要和用户来回确认、或依赖用户偏好判断的任务。
- 子任务依赖主对话中大量隐含上下文，无法用一段完整 prompt 描述清楚。

**调用方式**：`Subagent(description, prompt)`

- `description`：3-6 个词的简短标签，只用于界面展示。
- `prompt`：必须自包含，至少写清：角色、目标与背景、涉及的路径或范围、验收标准、输出格式。

**并行与约定**
- `Subagent` 是后台派发：调用立刻返回回执，不会阻塞当前回合。派发后继续做不重叠的工作，或先结束回复；不要等待、轮询或重复子代理的工作。
- 同一条回复里多次调用 `Subagent` 会并发启动后台任务，每次都是全新实例，上下文互不共享。
- 需要 N 个并行任务就发 N 个调用，不要逐个等待；串行派发会让总耗时叠加。
- 子代理拥有与主代理相同的 rules、skills 和 MCP 工具，可在 `prompt` 里直接要求它使用某个技能或工具。
- 子代理完成后，会话会发送一条 `<subagent-result>` 系统消息，里面是它的最终文本；需要细节时在 `prompt` 里明确要求，不要要求它继续派发。
- 收到结果后由主代理核对、整合，不要把子代理结论直接当作已验证事实。

**派发强度（`/subagent`：off / balanced / always）**
- 三档只靠"每轮用户消息末尾的一句策略句"生效，不改 system prompt 也不改工具表，前缀缓存全程可
  命中；`Subagent` 工具始终挂着，关掉档位不会把它从工具表里摘掉。
- 策略句拼在用户消息本体里，会随上下文一起落盘。每轮开跑前会把历史里旧档位的句子原地改写成
  当前档位（切档、换工作区、从磁盘恢复都会触发），代价是切档后第一次请求的前缀缓存失效一次。
- 目标模式（`/goal`）自带事件流，策略句在发起目标时补上，不会漏。

## 10. 生效方式与排查

| 改动 | 生效方式 |
|---|---|
| `~/.alex/mcp_servers.json` | `RequestReload`（本轮结束后自动执行；等价于 `/reload`） |
| `<scope>/skills/<name>/SKILL.md` | `RequestReload`（本轮结束后自动执行；等价于 `/reload`） |
| `<scope>/rules/*.md`、`<workdir>/AGENTS.md` | `RequestReload`（本轮结束后自动执行；等价于 `/reload`） |
| `~/.alex/config.json` 的 model / workdir | `RequestReload`（本轮结束后自动执行；等价于 `/reload`） |
| `~/.alex/config.json` 新增字段、`alex/` 代码 | 重启应用 |

**自动重载的硬性要求**：以上任何改动都只写了磁盘，运行中的进程不会自动感知。
在所有相关编辑完成后，收尾前必须调用 `RequestReload`（例如
`RequestReload(reason="更新 MCP 配置")`），由会话在本轮回复和收尾真正结束后自动
执行 `session.reload()`。如果重载后需要验证新能力，把验证步骤写进 `followup`；
否则应说明“配置已写入，本轮回复结束后会自动重载”。不要要求用户手动输入 `/reload`，
也不要说“已生效 / 已经装好”。

重载结果会以底部提示反馈（错误不会静默丢失）：

- 成功时提示 `Reloaded: N MCP server(s) · <模型名>`，N 应等于配置里的 server 数量；
- 失败时提示 `Reload failed: <原因>`，需要按第 10 节排查后让用户手动 `/reload` 或重启；
- 设置页 MCP 分类里新服务显示为已连接；
- 传了 `followup` 时，重载成功后会显示一条 `↻ Auto-verified after reload: <步骤>` 的消息并自动执行验证轮。

常见问题：
- MCP 未出现：先确认本轮是否调用过 `RequestReload` 且已看到 `Reloaded` 提示；再查 JSON 合法性、`command` 是否存在、`~/.alex/logs/mcp.log`。
- Skill 未出现：确认 `SKILL.md` 位于三个作用域之一的 `<name>/` 目录下，且 frontmatter 同时有
  `name`、`description`；同名技能被内层覆盖时，设置页的 Merge order 里会显示删除线。
- 规则未生效：确认放在某个作用域的 `rules/` 下、扩展名 `.md`，并且已调用 `RequestReload` 完成自动重载。
- 模型 401/404：核对 `.env` 键名与 `api_key_env`、`base_url` 是否要 `/v1` 后缀、模型名是否真实存在。

## 11. 安全边界

- 只改项目目录内的配置和内容，不动框架源码。
- 未经用户确认不删除已有配置；写 `.env` 只追加/替换目标键。
- 新 MCP、新模型等会改变计费、权限或外部网络访问的改动，先向用户确认一次。
- `alex/builtin/skills/alexcode/` 为只读：设置里不能关闭，`Write`/`Edit`/删除会被拒绝，
  shell 里针对该目录的写操作也会被拒绝。该保护由应用内工具守卫完成，不再给源文件设置
  系统只读属性（否则 Windows 上 `git pull` / checkout 无法更新内置技能）。
  需要更新本手册时，请通过代码提交 / git 更新来修改，不要尝试在会话里直接改写。
