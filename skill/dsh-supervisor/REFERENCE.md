# DSH Supervisor Reference (v3.4.0)

本文件是 `SKILL.md` 的完整进阶参考：错误码处置、全部 CLI 参数、`/anti` 命令、半路接管、并发与提问处理、`dsh headless` 显式回退，以及安全与审计规则。v3.4.0 同步 DSH `0.4.0-rc.1` 兼容声明、退出码 `0–8`、`--idle-timeout-secs`、`--whitelist`、`phase`/活动字段，以及 D23–D33 经验规则。

## 1. 角色与调用约定

- Antigravity 是 **编排者、监督者、独立审校者**；本地 DeepSeek Harness（`dsh` v0.2.2+，已验证 0.2.2-rc.5 / 0.3.0-rc.1 / 0.3.0-rc.2 / 0.3.0-rc.3 / 0.3.0-rc.4 / 0.3.0-rc.5 / 0.4.0-rc.1）是 **执行者**。
- **DSH 0.4.0-rc.1 兼容声明**：Bundle 的 `engines.dsh` 与 `dsh.compatibility.dsh` 均为 `>=0.2.2-rc.1 <0.5.0-0`；`dshReleases` 将 `0.3.0-rc.5` 与 `0.4.0-rc.1` 标为 `compatible`。已适配 0.4.0-rc.1 的同步 `cancel({ sessionId })` 返回值（旧版 Promise 返回值同样兼容，不假设其一定为 thenable）。
- 通信链路是双向标准插件：Antigravity 侧 Plugin `anti-to-dsh`（内嵌 `dsh-bridge`）经 `HTTP 127.0.0.1:3089` 连接 DSH 桌面版 Bundle `anti-to-dsh-bridge`（Cordis patch）。
- **Windows / Sandbox**：桥接 CLI（连接 `127.0.0.1:3089`）与 `dsh`（访问 `~/.dsh` 及本地模型网关）都需要在 `run_command` 中启用 `BypassSandbox: true`。
- CLI 随插件分发，**不要**依赖 `~/.dsh/dsh-bridge/` 或全局 `PATH`：

```powershell
$Bridge = "$env:USERPROFILE\.gemini\config\plugins\anti-to-dsh\skills\dsh-supervisor\scripts\dsh-bridge.cmd"
& $Bridge status --compact
```

- `dsh-bridge.cmd` 通过 `%~dp0dsh-bridge.py` 定位同目录 Python 脚本，两者必须保持在同一目录。
- 若 `install.ps1` 已把启动器注册到 `PATH`，`dsh-bridge status` 等价。
- 不要把脚本复制到别处，也不要指向旧版 `%USERPROFILE%\.dsh\dsh-bridge\dsh-bridge.py`（v3 已移除该遗留路径）。

## 2. 第一步：读取闸门状态

```powershell
& $Bridge status --compact
```

| 字段/状态 | 含义 |
| --- | --- |
| `mode=full` | 写入通道开放：可建会话、发指令、纠偏、执行命令、取消。 |
| `mode=readonly` | 只读：仅 `/health`、会话列表、状态、历史与事件流可用；写操作返回 403 `bridge/read-only`。 |
| `mode=paused` | 已熔断：除 `/health` 外全部返回 423 `bridge/paused`。 |
| `whitelist=N` / `whitelist=none` | `allowedWorkspaces` 非空时，只允许操作白名单目录及其子目录内的会话；越界 403 `bridge/workspace-denied`。 |
| `streams=N` / `pending=N` | 当前活跃事件流数量 / 待处理输入或审批数量。 |
| `defaultModel` / `supportedEfforts` | `/health` 上报的默认模型（含 `reasoningEffort` 与 `supportedEfforts`）及支持档位列表。 |

`status --compact` 单行格式：`online | bridge vX / cli vY | host Z | mode=… | whitelist=none|N | streams=N | pending=N`；版本不一致时追加第二行告警。

## 3. 分工红线、effort 与默认监督参数

### 任务分工红线
- **Antigravity 自做**：改动 ≤ 5 文件且 < 200 行、单文件微调、跨工作区清理、强依赖实时运行验证。
- **派给 DSH**：跨多文件批量改造、大模块重构、全仓只读排查、长文档生成。
- 简单操作（1~3 步）、工作区外删文件、查少量日志留在 Antigravity，不派发。

### 思考强度 `--effort`
| 任务类型 | 推荐 `--effort` |
| --- | --- |
| 文档 / 配置 / 小改动 | `low`（默认） |
| 常规功能开发 | `medium`（仅确有必要时） |
| 复杂架构 / 疑难 Bug | `high` 或 `xhigh` |
| 关闭思考 / 极限推理 | `off` / `max` |

- 档位顺序：`off < low < medium < high < xhigh < max`。
- CLI 设置 effort 失败且错误为 `UNSUPPORTED_REASONING_EFFORT` / `bridge/unsupported-effort` 时，会按 `supportedEfforts` 选最近较低档（无则最近较高档）；无列表时 `medium→low`、`max→high`，只重试一次并打印 `⚠️ 模型不支持 effort=X，已自动降级为 Y`。其他错误照常抛出。
- `new` / `run` 新建会话时，`POST /sessions` 不再携带 `reasoningEffort`，改为建好后调用 `POST /sessions/<sid>/model`；若创建时 effort 不兼容，`POST /sessions` 仍返回 HTTP 200（含 `sessionId`）并附 `model: null` 与 `modelWarning`，避免孤儿会话。
- **D32 · 冻结 `.hpp`**：任务受冻结公共头文件约束时，默认 `--effort low` 先压低过度推演；确属架构/疑难问题再升 `high` 或 `xhigh`。**D23**：长思考时默认心跳在连续静止 ≥300s 后附加 `（长思考预警：建议核查是否过度推演或改用 effort=low）`，提示主控核查而非盲目等待。

### 默认监督参数（省 70%+ 上下文 Token）
`watch`、`send --watch`、`run` 默认使用：
```powershell
--summary --max-errors 2 --max-tools 25
```
分层 `--max-tools`：微调/探索 `25`；只读审计 `60`；>1000 行大单文件 `60–80`；拆千行 TU（翻译单元）`120` 或 `0`（不限）；重型多文件改造 `80~120` 或 `0`。高阈值或 `0` 时配合默认心跳 `--heartbeat-secs 30 --heartbeat-tools 15`。
- **D24**：`--max-reply-chars` 默认 `0`（最终答复不截断）；只有显式传 `N` 才按头 72% + 尾 28% 截断，完整 NDJSON 仍写入日志文件。
- **D23**：可选 `--idle-timeout-secs N`（默认 `0`=不超时）：连续静止达到 N 秒打印 `⚠️ [早退告警]`（含 `step`/`tools`/`cursor` 与续接命令）并以退出码 `8` 早退；收到后先 `state` 确认是否真卡住。
- **D32**：冻结 `.hpp` 场景默认 `--effort low`；`--max-tools` 按上述分层取值。
- `--whitelist <path...>`：允许修改的路径白名单（相对会话 `cwd` 或绝对路径，支持通配符）；越界仅打印非阻塞告警 `⚠️ [白名单越界] 修改了白名单外文件: <path>`，同一路径只告警一次。
- `--summary` 把完整 NDJSON 写入日志文件并在开头打印路径，stdout 只保留高信噪比摘要；`--log-file` 可覆盖路径，日志始终写 100% 原始 NDJSON。
- 出现 `SANDBOX_PREPARATION_FAILED` 或连续出错步时，打印 `⚠️ [早退告警]` 并以退出码 `2` 早退。
- 单轮工具调用超过 `--max-tools`（探索默认 25）时以退出码 `3` 早退，告警附带续接提示：`续接：dsh-bridge watch <sid> --from-cursor --exit-on-idle --summary`。
- **D18**：早退后先 `state <sid>` 确认是否已自愈；确认仍卡住再 `--steer`。不要把一次性软错误当成必须插话。
- **D13**：在 PowerShell 5.1 里读 CLI 退出码必须看 `$LASTEXITCODE`。裸 `powershell -Command "..."` 会把子进程非零退出压平为 `1`，不能据此区分码 `2..7`。

### 退出码（`0..8`）
| 码 | 含义 |
| --- | --- |
| `0` | 正常结束 |
| `1` | 报错，或 `cmd` 失败 |
| `2` | 连续出错步，或沙盒准备失败 |
| `3` | 工具调用超限（`--max-tools`） |
| `4` | 待审批（`--exit-on-approval` 时退出；默认可用 `--no-exit-on-approval` 保持挂起） |
| `5` | 待提问（`bridge/question`） |
| `6` | 异常结束（如 HTTP 429 / QUOTA） |
| `7` | 被中止（`cancel` 或宿主中断） |
| `8` | 空闲超时（`--idle-timeout-secs` 连续静止达到阈值早退） |

**PS 5.1 读码原因与写法**：PowerShell 5.1 在 `-Command` 正常结束时只按最后一条顶层语句的成功与否返回 `0` 或 `1`，不会自动透传原生子进程的真实退出码，非零会被压平为 `1`。因此宿主侧必须在命令末尾追加 `; exit $LASTEXITCODE`（如 `powershell -Command "& dsh-bridge.cmd watch <sid> ...; exit $LASTEXITCODE"`）；若无法追加，则读取 CLI 输出尾行 `[退出码] code=N`（`N` 为真实码，括号内为原因）。

### Git 保护点与规划
- 复杂任务先让 DSH 用 `/plan` 或 `--permission read-only` 过方案，审过方案后再切 `workspace-write` 开写。
- 派发前先检查 `git status`；若工作区已有未提交改动，必须在任务简报中明确**白名单文件边界**，禁止改动无关文件。
- 不自动替用户做临时 git commit，仅记录基线 `git status` 或白名单范围。

### 一任务一会话与 `/compact`
- 同一任务复用 `sessionId` 吃满 `cacheRead`；跨独立阶段新开会话，避免历史上下文污染与 Token 膨胀。
- 单个会话超过 4~5 轮后主动执行 `& $Bridge cmd <sid> /compact`，或换新会话继续。

### 省 Token 审校法
- 有 Git 仓库时，默认**只审 `git diff` + 亲自运行自动校验/测试**。
- 只有 diff 出现疑点时再读取相关局部代码，不盲目全量重读文件。

## 4. 严格熔断规则与错误码处置（禁止静默降级）

> 默认**禁止**在桥接异常时自动降级到 `dsh headless`。DSH 侧的三态闸门和白名单是用户主动设置的控制手段；绕过它等于绕过用户本人的决定。

| 症状 / HTTP | code | 必须做什么 | 禁止做什么 |
| --- | --- | --- | --- |
| 无法连接（DSH 未开 / 插件禁用 / 端口不对） | — | 停止任务，如实汇报「DSH 桌面版未运行或 anti-to-dsh-bridge 插件被禁用」，请用户启动/启用后重跑 `status` | 静默改用 `dsh headless`；换端口乱试 |
| `HTTP 401` | `unauthorized` | 汇报 token 不一致（多为 DSH 侧刚 `/anti rotate`），请用户重新 `rotate` 对齐，再重跑 `status` | 手工猜 token、复用旧 token |
| `HTTP 403` | `bridge/read-only` | 停止写操作，汇报「DSH 侧只读」，请用户执行 `/anti full` | 反复试探写接口、降级 headless |
| `HTTP 403` | `bridge/workspace-denied` | 停止，汇报被拒 `cwd` 与当前白名单，请用户确认 `allowedWorkspaces` | 换 `sessionId`/`cwd` 反复试探白名单边界 |
| `HTTP 404` | `session/not-found` | 会话不存在或 `sessionId` 写错：核对 `sessions` 列表后停止重试 | 把路由缺失当成会话丢失反复建会话 |
| `HTTP 404` | 路由缺失（无 `session/not-found`） | DSH 侧旧插件缺少该能力（如 `states` / `preflight` / `log --tail`）；升级 `anti-to-dsh-bridge` 后重载 | 反复重试旧路由 |
| `HTTP 409` | `bridge/session-busy` | 会话正在运行（可能用户亲自操作）：改用 `--steer` 纠偏，或加 `--queue` 强制排队，或先 `state <sid>` 等本轮结束 | 未确认状态就反复重试、强行插队 |
| `HTTP 423` | `bridge/paused` | 停止一切写操作，汇报「DSH 侧处于 paused」，请用户在 DSH 会话里执行 `/anti resume` | 重试、换端点、改 token、降级 headless |
| `HTTP 503` | `bridge/disposed` | 等桌面版重启 / 插件重载完成后重试 | 立刻改走 headless |
| 请求超时 | — | 若 DSH 正在长时间思考，加大超时或改用 `watch` 监听 | 盲目重发导致重复执行 |

**唯一例外**：用户明确说「用 headless 跑 / 直接 headless / 不要桌面版」时才可进入 §9；最终汇报必须注明「本次为 headless 模式，未经 DSH 桌面版闸门」。

## 5. 四步闭环监督流程（桌面桥接模式）

绝不把 DSH 的最终回复当作完成证明。

### 步骤 1 — 基线快照与派发
1. 先记录基线：`git status --short` / `git diff --stat`（或白名单范围），便于隔离 DSH 的改动。
2. 在 DSH 桌面版创建会话（侧边栏立即出现）：
```powershell
& $Bridge new -C "<workspace>" --title "<short task title>" --permission workspace-write --effort low
# 探索/规划阶段改用 --permission read-only
```
   记录完整 `sessionId`。目标目录不在 `allowedWorkspaces` 时会收到 403 `bridge/workspace-denied`：如实汇报，不要改道。
   **D13 · `new` 回显**：`permissionRequested` 是调用方传入的权限档；`permissionApplied` 是宿主实际生效档（不一致时以 Applied 为准并写进汇报）。`presetApplied(host)` 是宿主侧实际套上的预设名，不是请求字符串的回声。退出码仍按 D13 用 `$LASTEXITCODE` 读取。
3. 用有界简报派发并监听直到空闲；多行简报必须写文件后 `--file <path>` 传参，禁止多行位置参数（防 `cmd.exe` 截断）：
```powershell
& $Bridge send <sessionId> --file "<brief.md>" --tag dispatch --watch --summary --max-errors 2 --max-tools 25
```
   或一次性：`& $Bridge run -C "<workspace>" --title "<title>" --permission workspace-write --effort low --file "<brief.md>" --summary --max-errors 2 --max-tools 25`。
   长任务可用后台任务并设置通知超时（如 `60` 秒）。
   派发前由 Antigravity 预先 `mkdir`/清理目录，简报给出精确文件路径/行号、白名单范围、禁全仓 grep、禁在会话内跑耗时构建、输出限 ≤ 15 行。

### 步骤 2 — 实时监督与中途纠偏
1. 用 `manage_task` 的 `status`，或 `& $Bridge state <sessionId>` / `& $Bridge log <sessionId> -n 15` 查看进度。
2. **审批暂停（`approval-required` / `pendingInput`）**：从事件流或 `log` 查看请求的工具/命令，转告用户在 DSH 桌面版 UI 自行批准/拒绝。
3. **Agent 提问（`bridge/question` / `reason=question-required`）**：把问题标题、正文与编号选项完整转告用户，请用户在 DSH 桌面版回答；回答后再继续 `watch` 或 `send --steer`，不要替用户猜答案。
4. **实时纠偏（无需杀进程）**：
```powershell
& $Bridge send <sessionId> --file "<steer.md>" --steer --tag steer
```
   完全卡死时：`& $Bridge cancel <sessionId>` 后发送修正后的简报。

### 步骤 3 — 独立审校（不信自报）
当 turn 结束（`bridge/done`）：
1. 读取 DSH 最终输出（必要时 `& $Bridge log <sessionId> -n 15`）。
2. 亲自在工作区验证：只审 `git status --short` + `git diff`，并亲自运行 build / linter / test suite；检查回归、残留调试文件、未满足的验收标准。
3. 只有 diff 出现疑点时才读取相关局部代码。
4. 顺手检查工作区根目录与构建目录，清掉 `cua_run_code` 等留下的临时探针文件（见 §12）。**D22**：同时检查 `.*` 隐藏点文件（如 `.probe`），禁止整目录 `git add`，避免把点文件带进提交。

### 步骤 4 — 迭代修复与最终汇报
- **发现问题**：把缺陷打包成单轮 Review 发给**原会话**：
```powershell
& $Bridge send <sessionId> --file "<review.md>" --tag review --watch --summary --max-errors 2 --max-tools 25
```
  Review 内容包含：`<path:line>` 具体缺陷/遗漏、测试/构建报错输出、仅修复上述问题且不改无关文件的约束。
- **验证通过**：汇报 DSH 执行了什么、每轮纠偏/Review 迭代、确切改动文件、验证结果。

## 6. 并发防插队与 `ask_user_question`

- 默认 `send`/`run` 为 `queue` 模式：会话正在运行（可能用户在桌面版亲自操作）时服务端返回 `HTTP 409 · bridge/session-busy`。
  - 中途纠偏：改用 `--steer`（无损打断并转向）。
  - 强制排队：追加 `--queue`（向服务端传 `allowBusy: true`）。
  - 否则先用 `state <sid>` 查看运行状态，等本轮结束后再发送。
- Agent 调用 `ask_user_question` 时，事件流额外推送 `bridge/question`；CLI 打印问题标题、正文与编号选项。`--summary` 且 `exitOnIdle` 时以 `reason=question-required` 结束流。
- 处理：把问题与选项完整转告用户，请用户在 DSH 桌面版回答；回答后再继续 `watch` 或 `send --steer`。

## 7. 半路接管已有桌面会话（Mid-Task Takeover）

1. **定位 `sessionId`**：使用已提供的 `session-<uuid>`；否则：
```powershell
& $Bridge sessions --cwd "<workspace>"
```
   空列表 + 非空白名单 ⇒ 该工作区在白名单之外。
2. **零干扰查看历史与状态**：
   - `& $Bridge state <sessionId>`：是否仍在运行不需要的 turn？
   - `& $Bridge log <sessionId> -n 30`：直接从桌面版内存读取历史。
   - 可选只读交接简报：`& $Bridge cmd <sessionId> /permission read-only`，再 `send --tag takeover --watch`；同时审校 `git status` / `git diff` / 测试。
3. **接管指挥**：`& $Bridge cmd <sessionId> /permission workspace-write`，然后发送有界续作简报（`--tag takeover --watch`），按步骤 2→4 执行。

## 8. `dsh-bridge` CLI 完整参考（v3.3.1）

全局选项：`--url <url>`（默认 `http://127.0.0.1:3089` 或 `DSH_BRIDGE_URL`）、`--json`（JSON/NDJSON 输出）。`--url` 与 `--json` 既可放在子命令之前，也可放在子命令之后（例如 `log <sid> -n 5 --json`）。

### 子命令
```powershell
& $Bridge status [--compact] [--json]
& $Bridge sessions [--cwd <dir>] [-a] [--json]
& $Bridge states [sid...] [--active] [--json]
& $Bridge preflight -C <dir> [--json]
& $Bridge new -C <dir> [--title <title>] [--permission read-only|workspace-write] [--effort off|low|medium|high|xhigh|max] [--json]
& $Bridge send <sid> [<text>] [--file <path>] [--delete-file] [--steer] [--effort <level>] [--queue] [--tag <tag>] [--watch] [--exit-on-idle] [--exit-on-approval|--no-exit-on-approval] [--pause-on-max-tools] [--summary] [--log-file <path>] [--max-errors N] [--max-tools N] [--heartbeat-tools N] [--heartbeat-secs N] [--max-reply-chars N] [--idle-timeout-secs N] [--whitelist <path...>] [--diff-stat|--no-diff-stat] [--diff-scope session|repo] [-v] [--json]
& $Bridge run [-C <dir>] [--sid <sid>] [--title <title>] [--preset <preset>] [--permission <preset>] [--file <path>] [--delete-file] [--exit-on-idle] [--exit-on-approval|--no-exit-on-approval] [--pause-on-max-tools] [--steer] [--effort <level>] [--queue] [--tag <tag>] [--summary] [--log-file <path>] [--max-errors N] [--max-tools N] [--heartbeat-tools N] [--heartbeat-secs N] [--max-reply-chars N] [--idle-timeout-secs N] [--whitelist <path...>] [--diff-stat|--no-diff-stat] [--diff-scope session|repo] [-v] [--json] [<text>]
& $Bridge watch <sid> [--exit-on-idle] [--exit-on-approval|--no-exit-on-approval] [--pause-on-max-tools] [--since <seq>] [--from-cursor [N]] [--summary] [--log-file <path>] [--max-errors N] [--max-tools N] [--heartbeat-tools N] [--heartbeat-secs N] [--max-reply-chars N] [--idle-timeout-secs N] [--whitelist <path...>] [--diff-stat|--no-diff-stat] [--diff-scope session|repo] [-v] [--json]
& $Bridge state <sid> [--json]
& $Bridge log <sid> [-n <limit>|--tail [N]] [-v] [--json]
& $Bridge cmd <sid> /permission <read-only|workspace-write>
& $Bridge cmd <sid> /plan [off]
& $Bridge cmd <sid> /compact
& $Bridge model <sid> [--effort off|low|medium|high|xhigh|max] [--provider <p> --model <m>] [--save-default] [--json]
& $Bridge rename <sid> <new title> [--json]
& $Bridge cancel <sid> [--json]
```

### v3.4.0 新增参数与字段
- `--max-reply-chars N`：默认 `0`（不截断）。显式 N 时最终回复保留头 72% + 尾 28%，中间插入 `… [已省略 N 字，完整内容见摘要日志] …`；日志文件始终写 100% 原始 NDJSON。
- `--idle-timeout-secs N`：默认 `0`（不超时）。摘要监听中连续无新输出达到 N 秒即打印 `⚠️ [早退告警]` 并以退出码 `8` 早退，告警含 `step`/`tools`/`cursor` 与 `--max-tools 0` 的续接命令。与 `--max-tools` / `--max-errors` 同属早退阈值，互不替代。
- `--whitelist <path...>`：`nargs="+"`，相对会话 `cwd` 或绝对路径，支持 `*?[]` 通配。仅做**非阻塞**审计告警，不阻止写操作；审校时按告警核对 diff 与 `git status`。
- **活动字段（D26）**：`state <sid>`（`--json` 透传）与 `states` 的每个条目附带 `phase`、`lastEventType`、`lastActivityAt`（ISO 8601 字符串）、`lastToolName`。`phase` 取值：`idle`、`thinking`、`summarizing`、`editing`、`verifying`、`waiting-approval`、`waiting-question`。优先规则：`running === false` → `idle`；`pendingInput` 含 `approval` → `waiting-approval`；含 `question` → `waiting-question`；否则取缓存阶段，缺省 `thinking`。事件映射：`turn/start` → `thinking`；`assistant/message` → `summarizing`；`tool/call` 写类工具 → `editing`、命令/测试类 → `verifying`、其余 → `thinking`；`approval/asked` → `waiting-approval`；`ask_user_question` → `waiting-question`；`turn/end` → `idle`。`states` 人类可读列显示如 `运行中(editing·tool/call)`。宿主在内存维护 `sessionActivity`（最多 512 条 LRU，`dispose` 清空）；旧宿主无该字段时 CLI 正常降级显示。
- **`??` 新文件行数统计与残留告警（D25）**：`--summary` 的 diff-stat 对新增未跟踪文件输出 `+ 新增: <path> (N lines)`（UTF-8 文本按 `splitlines()` 计数）；二进制、非 UTF-8 或 >2 MiB 文件显示 `(N bytes)`；turn 结束若本轮有新增未跟踪文件，额外输出 `⚠️ [新增未跟踪文件] 共 N 个（请审校确认无临时脚本/探针残留）`，主控须检查并清理探针/临时脚本后再验收。
- **`compress` 后重复读取告警（D27）**：turn 内检测到 `compress` 工具调用后，对同一路径的读取（`read` / `ops_read_files` / `ops_inspect_local_file` 等读取类工具）累计到第 3 次时打印一次 `⚠️ [重复读取] 压缩后已重复读取 <path> 3 次，建议收窄上下文`；同一路径每 turn 只告警一次，`turn/start` 重置。压缩前与新 turn 的读取不计入。
- **只读透明化（D29）**：`new --permission read-only` 时宿主可能返回 `agentPreset: unrestricted-child-*` 与 `permissionNote`。CLI 优先原样显示 `permissionNote`；缺省时输出 `（注：unrestricted-child-* 为宿主内部预设名；实际只读门禁由 permissionRequested 控制）`，`workspace-write` 不显示该注记。实际权限以 `permissionApplied` 与宿主动作为准，勿仅凭预设名判断。
- **`/health` 能力**：`capabilities` 增加 `activityPhase` 与 `dsh040`，旧版宿主缺省时按 `false` 处理。

### v3.3.0 新增参数与子命令
- `states [sid...] [--active]`：聚合一个或多个会话的运行态；`--active` 只列仍在跑的会话。多会话并行同目录时用它观察零重叠文件白名单是否被打破。
- `preflight -C <dir>`：派发前检查目录。含外部编译器/SDK（MSVC / Visual Studio / Windows SDK）的项目必须先跑本命令；DSH 负责写码与静态自检，主控端统一编译验证。
- **D20 · `log <sid> --tail`**：`-n` / `--limit` 的别名，**一次性**拉取最近 N 条 UTF-8 记录，**不是**实时跟随。默认 N 与 `-n` 相同。PowerShell 5.1 若自行 `Get-Content` 读摘要/NDJSON 日志，必须 `-Encoding UTF8`；优先直接 `log --tail`，由 CLI 按 UTF-8 输出。
- `--exit-on-approval` / `--no-exit-on-approval`：遇到待审批时退出（码 `4`）或继续挂起等待桌面版处理。
- `--pause-on-max-tools`：触及 `--max-tools` 时暂停而不是直接以码 `3` 结束。暂停后先 `state`，确认卡住再 `--steer`（D18）。
- **D14 · 心跳**：`--heartbeat-tools N` / `--heartbeat-secs N` 是阈值（高 `--max-tools` 或 `0` 时默认 15 次工具或 30 秒）。相同签名的心跳去重；连续重复按退避拉长间隔，不把重复心跳当成新进展，也不因此重置 `--max-errors`。
- `--diff-scope session|repo`：`session` 只统计本会话触碰的路径；`repo` 按仓库工作区对照基线。
- `--effort` 增加 `xhigh`（顺序 `off < low < medium < high < xhigh < max`）。

### v3.2.0 仍有效的关键参数
- `-F/--file <path>`（`send`、`run`）：从 UTF-8 文件读取文本（兼容 UTF-8 BOM / PowerShell 5.1）；与位置文本同时提供（且文本不是 `-`）会报错；文件优先于 stdin。
- `--delete-file`（`send`、`run`）：仅当 `POST /prompt` 成功后才删除 `--file` 指定的文件；发送失败绝不删除。
- `--exit-on-idle`：`watch` 本轮结束后自动退出；`send` 上等价于隐含 `--watch`；`run` 默认即此行为（兼容保留）。
- **D17 · `--from-cursor [N]` 四种写法**（`watch`）：
  1. 省略：按 CLI 默认起点订阅（通常含可显示的历史重放）。
  2. `--since N`：从显式序号 `N` 续接。
  3. `--from-cursor`（无值）：先 `GET /sessions/<sid>/state`，用**当前游标**作为 `since`。
  4. `--from-cursor N`：从指定序号 `N` 续接，不改用“此刻游标”。
  连接时 `seq ≤ 当时游标` 的重放只显示，不计入 `--max-tools` / `--max-errors`。
- **D15 · Turn 起始快照**：每个 turn 开始时只输出相对上一快照的增量（新增/变更路径），不重复刷全量。流中断后重挂会标注 `reattach`（或等价重挂标记）；重挂段里的旧序号只作对照，不重复计入工具/错误配额。
- `--summary`：完整 NDJSON 写入日志文件，stdout 输出摘要；中间 assistant 消息后若出现 `tool/call` 则折叠为单行「中间消息」（首行 ≤ 200 字）；`turn/end`、`bridge/done`、question、approval 或流结束时作为最终回复输出；`-v` 不折叠。
- `--max-reply-chars N`：摘要模式下最终回复上限，默认 `0`（不截断）；显式 N 时超长保留头 72% + 尾 28%，中间插入 `… [已省略 N 字，完整内容见摘要日志] …`；日志文件仍写 100% 原始 NDJSON。
- `--diff-stat` / `--no-diff-stat`：`--summary` 下默认开启；开流时通过 `GET /sessions` 取会话 `cwd`，若在 git 工作区内则记录基线 `git status --porcelain=v1 -uall`；每次 `turn/end` 汇总正则清单 ∪（当前 porcelain − 基线 porcelain），对已跟踪文件执行 `git diff --stat -- <files>`（最多 25 行），未跟踪新文件输出 `+ 新增: <path>`；仅处理 cwd 内路径；git 失败只打印 `（diff-stat 不可用：<原因>）`，不影响主流程与退出码。
- `status --compact`：单行输出 `online | bridge vX / cli vY | host Z | mode=… | whitelist=none|N | streams=N | pending=N`；版本不一致追加第二行告警；`/health` 带 `defaultModel` / `supportedEfforts` 时一并显示。
- `--max-errors N`：连续 N 次工具报错或出现 `SANDBOX_PREPARATION_FAILED` 时早退（退出码 2；0=不限）。**D18**：`FS_AMBIGUOUS_EDIT` 是软错误，进入宽限（记一笔、不立刻顶满连续错误、不单独触发早退）；其它硬错误仍累计。早退后先 `state` 看是否已自愈。
- `--max-tools N`：单轮工具调用超过 N 次时早退（退出码 3；0=不限），告警附带续接提示 `续接：dsh-bridge watch <sid> --from-cursor --exit-on-idle --summary`。
- `--effort`：取值 `off|low|medium|high|xhigh|max`；`model` 默认只改当前会话，只有 `--save-default` 才写桌面版全局默认。
- 多行简报必须写文件后 `--file <path>` 传参，禁止多行位置参数（防 `cmd.exe` 截断）。

## 9. `dsh headless` 显式回退（仅用户明确指示）

**不要自行进入本节。** 仅当用户明确要求使用 headless（或明确批准你的提议）：
```powershell
# 新任务，流式 NDJSON 事件
@'
任务描述...
'@ | dsh headless --permission-mode workspace-write --json -

# 续作已有会话（跟进 / 接管 / Review 修复）
@'
修正意见...
'@ | dsh headless --session-id <sessionId> --permission-mode workspace-write --json -
```
最终汇报必须注明「本次为 headless 模式，未经 DSH 桌面版闸门」。

## 10. DSH 侧 `/anti` 闸门控制台（用户输入）

| 命令 | 效果 |
| --- | --- |
| `/anti` 或 `/anti status` | 查看监听地址、闸门模式、白名单、最近一次 Antigravity 请求时间、审计日志路径 |
| `/anti pause` | 立即切到 `paused` 并持久化（重启桌面版仍生效） |
| `/anti resume` / `/anti full` | 立即切到 `full` 并持久化 |
| `/anti readonly` | 立即切到 `readonly` 并持久化 |
| `/anti rotate` | 生成新的 32 字节随机 token 写入 `~/.dsh/.anti-to-dsh-token`，旧连接立即失效 |

Antigravity **不能**自己运行 `/anti`（它是 DSH 虚拟命令）。始终请用户在 DSH 聊天框或桌面版 UI 输入，然后重跑 `status`。

## 11. 安全、审计与护栏

- **始终先读 `status`**：`paused` / `readonly` / 工作区白名单是用户决定——停止并汇报，绝不绕过。
- **绝不静默降级 `dsh headless`**：连接失败、423、403、401 都是「汇报用户并停止」的条件。
- **桌面版运行时优先用 `dsh-bridge`**，让用户在 DSH 桌面版实时看到每个会话、指令与回复。
- **含引号/换行/代码片段的长文本**使用文件 `--file <path>` 传参；旧式 stdin（`-`）仍兼容。
- **整个任务保留 `sessionId`**，以便纠偏和 Review 轮次保留完整上下文。
- **最小权限**：探索先 `read-only`，编码用 `workspace-write`；工作区之外或 `danger-full-access` 先询问用户。
- **审计留痕**：除 `/health` 外每个桥接请求都会追加到 `~/.dsh/anti-to-dsh-audit.jsonl`（`method`、`path`、`mode`、`status`、`sessionId`、`cwd`、`action`、`summary`）；假设你的操作会被记录。
- **独立验证**：宣布成功前必须由 Antigravity 审 `git diff` 并亲自运行测试/构建。
- **按复杂度选 `--effort`**：默认 `low`；复杂架构或疑难 Bug 用 `high` 或 `xhigh`；不盲用 `medium`。
- **复杂任务先规划**：`/plan` 或 `--permission read-only`；工作区已脏时先 `git status` 并明确文件白名单。
- **监督默认参数**：`--summary --max-errors 2 --max-tools 25`；收到 `⚠️ [早退告警]` 后先 `state`，确认卡住再 `--steer`（D18）。
- **一任务一会话 / 定期 `/compact`**：避免上下文污染与 Token 膨胀。
- **按 diff 审校**：有 Git 时审 `git diff` + 跑测试/构建，只有 diff 可疑时才读局部代码。

## 12. 已知宿主边界（Windows）

- **D4 · NTFS ACL 与外部编译器沙盒**：桥接 CLI 与需要读本机 SDK 的命令在沙盒里可能被拒绝。含 MSVC / Visual Studio / Windows SDK 的项目不要在 DSH 会话内直接编译；派发前 `preflight -C <dir>`，由 DSH 写码与静态自检，主控端在沙盒外统一编译验证。意外的工作区读写被拒，先区分「策略性隔离」和「ACL 损坏」，不要为了编译去放宽整盘权限。
- **D11 · `cua_run_code` 与 `pwsh` 沙盒边界不同**：两者可见的临时目录、探针落点和清理时机不一致。审校时检查工作区根目录与构建目录，删除 `cua_run_code` 留下的临时探针，不要把探针 diff 当成任务改动。
- **D19 · 冻结公共头文件**：任务若被冻结的公共头挡住，且只能靠未文档化系统 API 或超过 50 行的绕行才能继续，执行端必须停下汇报，请主控开小口。禁止把 hack 写进业务 diff。
- **D21 · 同文件并行编辑锁不在桥接插件内**：宿主/桥接不会替你锁同一文件。多会话必须靠契约（零重叠白名单）避免同文件并发写；发现交叉改动先停，不要假设插件会串行化保存。
- **D22 · 隐藏点文件**：审校 `git status -uall` 与未跟踪项时显式看 `.*`（如 `.probe`）。不要 `git add .` / `git add -A` 扫整目录。

## 13. v3.4.0 经验规则（D23–D33）

- **D23 · 空闲超时与长思考预警**：`--idle-timeout-secs N` 默认 `0`；达到阈值以退出码 `8` 早退并输出续接命令。默认心跳对同一签名去重退避，连续静止 ≥300s 时附加长思考预警（建议核查过度推演或改用 `effort=low`）。早退不等于卡死：先 `state <sid>`，确认仍无进展再 `--steer` 或重挂 `watch --from-cursor`。
- **D24 · 最终答复默认不截断**：`--max-reply-chars` 默认 `0`；只有显式传 N 才截断（头 72% + 尾 28%），完整 NDJSON 仍在日志文件中。
- **D25 · `??` 新文件行数统计与残留告警**：见 §8 v3.4.0 条目。主控把 `+ 新增: ... (N lines)` 与 `⚠️ [新增未跟踪文件]` 当作审校清单：逐个打开确认，清理临时脚本/探针，禁止把残留文件带入提交。
- **D26 · 用 `state.phase` 判断真实进度**：优先读 `phase` / `lastEventType` / `lastActivityAt` / `lastToolName`；`running` 为真但长时间 `phase=thinking` 且 `lastActivityAt` 不前进，才考虑介入。`waiting-approval` / `waiting-question` 转告用户在桌面版处理。
- **D27 · 并行简报禁探测兄弟包文件**：并行工作包的任务简报必须写明「仅允许读写本包白名单路径，禁止读取、列目录、grep 或修改任何兄弟包目录与文件」；每个包的验收、编译与文件计数由主控汇总执行，避免互相探测导致边界冲突与上下文污染。`compress` 后重复读取同一文件 3 次会告警，出现后收窄读取范围、只读 diff 与必要局部。
- **D28 · 主控逐条核实守卫条件**：派发简报里的守卫条件（禁改文件、禁调用命令、限额、验收标准、退出条件）必须由主控逐条对照 diff、`git status`、日志与运行结果核实，不采信执行端「已完成」的自报；任何一条未核即打回补证。
- **D29 · 只读透明化**：`read-only` 会话的 `agentPreset` 可能是宿主内部名 `unrestricted-child-*`；以 `permissionRequested` / `permissionApplied` / `permissionNote` 与实际写入是否被拒为准。验收只读任务时主控以实际只读门禁（写操作 403 或权限字段）确认，不凭预设名推断。
- **D30 · 双配置编译验收**：涉及编译的项目由主控执行两套构建配置（如 Debug 与 Release，或项目约定的两组配置）编译并通过测试/静态检查后才算验收；DSH 会话内只写码与静态自检。任何一侧失败都记录原始错误并打回。
- **D31 · 只读下进程/端口探针归主控**：`read-only` 或受限沙盒里 `Get-Process`、`Get-NetTCPConnection` / `netstat` 等可能被 PowerShell Constrained Language 或沙盒拦截。需要探测进程、端口或外部服务时，由主控在沙盒外执行并写入简报结果，不要求 DSH 在只读会话内探针，也不因此放宽存储权限。
- **D32 · 冻结 `.hpp` 与大文件预算**：有冻结 `.hpp` 时默认 `--effort low`；`--max-tools` 分层：微调/探索 `25`、只读审计 `60`、>1000 行大单文件 `60–80`、拆千行 TU `120` 或 `0`；高值/`0` 配默认 30s/15-tool 心跳，并用 `--idle-timeout-secs` 兜底。
- **D33 · 大文件拆分禁写切片脚本与临时文件**：拆分大文件时禁止写 `pwsh`/Python 切片脚本、禁止生成临时切片文件；直接用 read 定位行号，配合 edit / apply_patch 按精确上下文分段修改，拆完由主控核对行数、符号与编译结果，并确认工作区无残留临时文件。
