---
name: dsh-supervisor
description: >-
  Use this skill when the user wants Antigravity to delegate tasks to DeepSeek
  Harness (DSH), take over an in-progress DSH session/project mid-way, supervise
  its execution in real time, steer or correct its course, control its
  permissions, and independently review and verify its final changes. Trigger
  when the user mentions "dsh", "DeepSeek Harness", "指挥 dsh", "让 dsh 干活",
  "监督 dsh", "审核 dsh 结果", "接管 dsh", "/anti", or provides a `session-...` ID.
  Also covers reading the DSH-side gate (full / readonly / paused), the workspace
  allow-list, and handling 423 / 403 responses without ever silently falling back
  to `dsh headless`.
---

# Supervising DeepSeek Harness (DSH) — Plugin v3.0.0

Antigravity acts as the **orchestrator, supervisor, and independent reviewer**,
while local DeepSeek Harness (`dsh` v0.2.2+ / verified on 0.2.2-rc.5) acts as the
**executor**.

通信链路是**双向标准插件**：

```
Antigravity ── 标准 Plugin: anti-to-dsh v3.0.0 (含内嵌 dsh-bridge) ──┐
                                                                  │ HTTP 127.0.0.1:3089
DSH 桌面版 ── 标准 Bundle: anti-to-dsh-bridge v3.0.0 (Cordis patch) ─┘
```

> **Windows / Sandbox Note**: Both the bridge CLI (connecting to
> `127.0.0.1:3089`) and `dsh` (connecting to `~/.dsh` and local model gateways)
> require running `run_command` with `BypassSandbox: true`.

---

## 1. Calling Convention — Embedded, Self-Contained Script

The bridge CLI ships **inside this plugin**. Never depend on `~/.dsh/dsh-bridge/`
or a global `PATH` entry.

```powershell
# Canonical entry point (works right after plugin install)
$Bridge = "$env:USERPROFILE\.gemini\config\plugins\anti-to-dsh\skills\dsh-supervisor\scripts\dsh-bridge.cmd"
& $Bridge status
```

- `dsh-bridge.cmd` resolves its sibling `dsh-bridge.py` via `%~dp0dsh-bridge.py`
  — the two files must stay in the same directory.
- If `install.ps1` already registered the launcher on `PATH`, plain
  `dsh-bridge status` is equivalent. Both forms are interchangeable below.
- Never copy the script elsewhere and never point it at a hard-coded
  `%USERPROFILE%\.dsh\dsh-bridge\dsh-bridge.py` — that legacy path is gone in v3.

---

## 2. First Step of Every Task — Read the Gate

```powershell
& $Bridge status
```

Interpret the output **before** dispatching anything:

| Field | Meaning |
| --- | --- |
| `闸门模式 full` | 写入通道开放：可建会话、发指令、纠偏、执行命令、取消。 |
| `闸门模式 readonly` | 只读：仅 `/health`、会话列表、状态、历史与事件流可用；一切写操作会被 DSH 拒绝（403 `bridge/read-only`）。 |
| `闸门模式 paused` | 已熔断：除 `/health` 外**全部** 423（`bridge/paused`）。 |
| `工作区白名单` | `allowedWorkspaces` 非空时，只允许操作白名单目录及其子目录内的会话；越界一律 403（`bridge/workspace-denied`）。 |
| `最近一次请求` | 上一次 Antigravity 调用的时间戳，用于判断桥接是否还在被使用。 |

---

## 3. Strict Circuit-Breaker Rules — **No Silent Fallback to `headless`**

> 默认**禁止**在桥接异常时自动降级到 `dsh headless`。DSH 侧的三态闸门和白名单是
> 用户主动设置的控制手段；绕过它等于绕过用户本人的决定。

| Symptom | What you MUST do | What you MUST NOT do |
| --- | --- | --- |
| 无法连接（DSH 未开 / 插件已禁用 / 端口不对） | 停止任务，如实汇报「DSH 桌面版未运行或 anti-to-dsh-bridge 插件被禁用」，请用户启动/启用后重跑 `status` | 静默改用 `dsh headless`；换端口乱试 |
| `HTTP 423 · bridge/paused` | 停止一切写操作，汇报「DSH 侧处于 paused」，请用户执行 `/anti resume` | 重试、换端点、改 token、降级 headless |
| `HTTP 403 · bridge/read-only` | 停止写操作，汇报「DSH 侧只读」，请用户执行 `/anti full` | 反复试探写接口、降级 headless |
| `HTTP 403 · bridge/workspace-denied` | 停止，汇报被拒 `cwd` 与当前白名单，请用户确认 `allowedWorkspaces` | 换 `sessionId`/`cwd` 反复试探白名单边界 |
| `HTTP 401 · unauthorized` | 汇报 token 不一致（多为 DSH 侧刚 `/anti rotate`），请用户重新 `rotate` 对齐 | 手工猜 token、复用旧 token |
| `HTTP 503 · bridge/disposed` | 等桌面版重启 / 插件重载完成后重试 | 立刻改走 headless |

**唯一例外**：用户明确说「用 headless 跑 / 直接 headless / 不要桌面版」时才可进入 §7。
此时仍需在最终汇报里注明「本次为 headless 模式，未经 DSH 桌面版闸门」。

---

## 4. Closed-Loop Supervision Workflow (Desktop Bridge Mode)

Never treat DSH's final message as proof of completion. Follow this 4-stage loop.

### Stage 1 — Snapshot & Dispatch
1. Snapshot the workspace first (`git status --short` / `git diff --stat`) so you
   can isolate DSH's exact changes later.
2. Create a session inside DSH Desktop (appears immediately in the sidebar):
   ```powershell
   & $Bridge new -C "<workspace_path>" --title "<short task title>" --permission workspace-write
   # Use --permission read-only for exploration/planning before editing files.
   ```
   Record the full `sessionId`. If the target directory is outside
   `allowedWorkspaces` you will get 403 `bridge/workspace-denied` — report it, do
   not reroute.
3. Dispatch a bounded brief with acceptance criteria and stream until idle:
   ```powershell
   @'
   <Clear task brief: goal, target files, constraints, and acceptance criteria>
   '@ | & $Bridge send <sessionId> - --tag dispatch --watch
   ```
   *(Or one-shot: `& $Bridge run -C "<workspace_path>" --title "<title>" --permission workspace-write -`.)*
   For long tasks, background it with `NotificationTimeoutSeconds` (e.g. `60`).

### Stage 2 — Real-Time Supervision & Live Mid-Flight Steering
1. Poll progress with `manage_task` (`status`) or
   `& $Bridge state <sessionId>` / `& $Bridge log <sessionId> -n 15`.
2. **If DSH pauses for approval (`approval-required` / `pendingInput`)**:
   - Inspect the requested tool/command from the stream or `log`.
   - Tell the user so they can approve/reject in the DSH Desktop UI themselves.
3. **Live steer / correct mid-flight** (no process kill needed):
   ```powershell
   @'
   停止当前方向。纠偏要求：<具体修正方向与边界>。请基于当前工作区继续。
   '@ | & $Bridge send <sessionId> - --steer --tag steer
   ```
   If completely stuck: `& $Bridge cancel <sessionId>` then send a refined brief.

### Stage 3 — Independent Audit (Never Trust Self-Reports)
When the turn ends (`bridge/done`):
1. Read DSH's final output (and `& $Bridge log <sessionId> -n 15` if needed).
2. **Verify in the workspace yourself**:
   - `git status` + `git diff` (or `read_file`) for every claimed change.
   - Run the build / linter / test suite yourself.
   - Check for regressions, stray debug files, unmet acceptance criteria.

### Stage 4 — Iterative Fix Loop & Final Report
- **Issues found** → send file-and-line-level feedback to the **same session**:
  ```powershell
  @'
  审核发现以下问题，请修正后再验收：
  1. <path:line> — <具体缺陷或遗漏>
  2. <测试/构建报错输出>
  请仅修复上述问题，不要改动无关文件。
  '@ | & $Bridge send <sessionId> - --tag review --watch
  ```
- **Verified** → report what DSH executed, every steering/review iteration, the
  exact files changed, and the verification result.

---

## 5. Mid-Task Takeover (Existing Desktop Session)

1. **Locate the `sessionId`**: use the provided `session-<uuid>`, else
   ```powershell
   & $Bridge sessions --cwd "<workspace_path>"
   ```
   (Empty list + non-empty allow-list ⇒ the workspace is outside the whitelist.)
2. **Inspect history & state with zero disruption**:
   - `& $Bridge state <sessionId>` — still running an unwanted turn?
   - `& $Bridge log <sessionId> -n 30` — history read straight from Desktop memory.
   - Optional read-only handover brief: `cmd <sid> /permission read-only` then
     send with `--tag takeover --watch`; meanwhile audit `git status` / `git diff` / tests.
3. **Take command**: `& $Bridge cmd <sessionId> /permission workspace-write`, then
   a scoped continuation brief with `--tag takeover --watch`; follow Stage 2→4.

---

## 6. `dsh-bridge` Quick Reference

```powershell
& $Bridge status                                            # 桥接健康 + 闸门模式 + 白名单 + 最近请求
& $Bridge sessions [--cwd "<dir>"] [-a]                     # 列出会话（白名单生效时自动过滤）
& $Bridge new -C "<dir>" [--title "..."] [--permission read-only|workspace-write]
& $Bridge send <sid> "<text>" [--steer] [--tag dispatch|steer|review|takeover|none] [--watch]
& $Bridge run -C "<dir>" [--sid <sid>] [--title "..."] [--permission ...] "<text>"
& $Bridge watch <sid> [--exit-on-idle] [-v]                 # 实时事件流
& $Bridge state <sid>                                       # running / pendingInput
& $Bridge log <sid> [-n 30] [-v]                            # 历史记录
& $Bridge cmd <sid> /permission <read-only|workspace-write>
& $Bridge cmd <sid> /plan [off]
& $Bridge rename <sid> "<new title>"
& $Bridge cancel <sid>                                      # 干净中止当前 turn
```

### DSH-side `/anti` gate console (user types this **inside DSH**)

| Command | Effect |
| --- | --- |
| `/anti` 或 `/anti status` | 查看监听地址、闸门模式、白名单、最近一次 Antigravity 请求时间 |
| `/anti pause` | 立即切到 `paused` 并持久化（重启桌面版仍生效） |
| `/anti resume` / `/anti full` | 立即切到 `full` 并持久化 |
| `/anti readonly` | 立即切到 `readonly` 并持久化 |
| `/anti rotate` | 生成新的 32 字节随机 token 并写入 `~/.dsh/.anti-to-dsh-token`，旧连接立即失效 |

Antigravity **cannot** run `/anti` itself — it is a DSH virtual command. Always ask
the user to type it in the DSH chat box (or Desktop UI) and then re-run `status`.

---

## 7. Fallback Engine — `dsh headless` (**Only On Explicit User Instruction**)

**Do not enter this section on your own.** Only when the user explicitly says to
use headless (or approves your explicit proposal):

```powershell
# New task, streaming NDJSON events
@'
任务描述...
'@ | dsh headless --permission-mode workspace-write --json -

# Resume an existing session for follow-up / takeover / review fixes
@'
修正意见...
'@ | dsh headless --session-id <sessionId> --permission-mode workspace-write --json -
```

State clearly in the final report that the run bypassed the DSH gate.

---

## 8. Rules & Guardrails

- **Always read `status` first.** `paused` / `readonly` / workspace whitelist are
  user decisions — stop and report, never work around them.
- **Never silently fall back to `dsh headless`.** Connection failure, 423, 403 and
  401 are all "report to the user and stop" conditions.
- **Prefer `dsh-bridge` whenever Desktop is running** so the user sees every
  session, instruction, and response live in DSH Desktop.
- **Use stdin (`-`) with PowerShell here-strings** for any prompt containing
  quotes, newlines, or code snippets.
- **Keep the `sessionId`** across the whole task so DSH retains full context
  during steering and review rounds.
- **Least privilege**: start with `read-only` for exploration, use
  `workspace-write` for coding, and ask the user before anything outside the
  workspace or `danger-full-access`.
- **Respect the audit trail**: every non-`/health` bridge call is appended to
  `~/.dsh/anti-to-dsh-audit.jsonl` (method, path, mode, status, sessionId, cwd,
  action, summary). Assume your actions are recorded.
- **Always verify independently**: `git diff` + actual test/build execution by
  Antigravity is mandatory before declaring success.
