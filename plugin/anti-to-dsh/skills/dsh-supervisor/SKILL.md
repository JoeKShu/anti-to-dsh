---
name: dsh-supervisor
description: >-
  Use when the user asks Antigravity to delegate work to DeepSeek Harness (DSH),
  supervise or steer a running DSH session, take over an existing session,
  control DSH permissions/gates, or review DSH changes. Triggers: "dsh",
  "DeepSeek Harness", "让 dsh 干活", "监督 dsh", "接管 dsh", "/anti", or a
  session ID. Covers full/readonly/paused gates, workspace allow-list, and
  never silently falling back to `dsh headless`.
---

# DSH Supervisor (v3.3.1)

## ① ROI 分工红线
- **Antigravity 自做**：改动 ≤ 5 文件且 < 200 行、单文件微调、跨工作区清理、强依赖实时运行验证。
- **派给 DSH**：跨多文件批量改造、大模块重构、全仓只读排查、长文档生成。

## ② 闸门与红线
- 先跑 `status --compact`（Windows 需 `BypassSandbox: true`）。
- 4 行速查：`full` 放行；`readonly` 写操作 403；`paused` 除 `/health` 外 423；`allowedWorkspaces` 越界 403。
- **禁止静默降级 `dsh headless`**；仅用户明确指示时才可按 `REFERENCE.md` 走 headless。
- **D13**：PowerShell 5.1 读退出码必须查 `$LASTEXITCODE`。裸 `powershell -Command` 会把非零压平为 `1`。

## ③ 省 Token 派发协议
- 多行简报必须写文件后 `--file <path>` 传参，禁止多行位置参数（防 `cmd.exe` 截断）。
- 派发前预先 `mkdir`/清目录，并给精确路径/行号、白名单、禁全仓 grep、禁会话内耗时构建、输出 ≤ 15 行。
- **D19**：受限于冻结公共头文件、需未文档化系统 API 或 >50 行绕行时，停下汇报请主控开小口，勿硬写 hack。
- **分层 `--max-tools`**：纯探索/微调 `25`；只读审计 `60`；重型多文件改造 `80~120` 或 `0`（不限）。高阈值或 `0` 配合心跳 30s / 15-tool。
- `--effort` 默认 `low`；复杂架构/疑难用 `high` 或 `xhigh`（不支持时 CLI 降级并告警，不盲用 `medium`）。
- 同一任务复用 `sessionId` 吃满 `cacheRead`；跨阶段新开会话或 `/compact`；复杂改动先 `read-only` 或 `/plan`。

## ④ 外部构建与审校
- 含 MSVC/VS/Windows SDK 时先 `preflight -C <dir>`：DSH 写码与静态自检，主控端统一编译。
- 多会话同目录用零重叠白名单，并以 `states --active` 观测。
- **D22**：审校检查 `.*` 隐藏点文件（如 `.probe`），避免整目录 `git add` 误提交；并清掉临时探针。

## ⑤ 四步闭环
1. **基线**：不自动临时 commit，只记 `git status` 或白名单。
2. **派发**：`--summary --max-errors 2 --max-tools <N>`，带改动与 `git diff --stat`。
3. **独立 diff 审校**，含 D22，不盲目整文件重读。
4. **缺陷打包**为单轮 Review 发回原会话。
- `bridge/question` 或审批暂停：转告用户在 DSH 桌面版处理。
- **D18**：早退后先 `state` 确认是否已自愈，确认卡住再 `--steer`。

## ⑥ 退出码
`0` 正常；`1` 报错/`cmd` 失败；`2` 连续出错/沙盒失败；`3` 工具超限；`4` 待审批；`5` 待提问；`6` 异常结束(429/QUOTA)；`7` 被中止。读码见 D13。

## ⑦ 命令速查
```powershell
$Bridge = "$env:USERPROFILE\.gemini\config\plugins\anti-to-dsh\skills\dsh-supervisor\scripts\dsh-bridge.cmd"
& $Bridge status --compact
& $Bridge preflight -C "<workspace>"
& $Bridge new -C "<workspace>" --title "<title>" --permission workspace-write --effort low
& $Bridge send <sid> --file "<brief.md>" --watch --summary --max-errors 2 --max-tools 25
& $Bridge states --active
& $Bridge watch <sid> --from-cursor [N] --exit-on-idle --summary
& $Bridge state <sid>
& $Bridge cancel <sid>
```
- **D17**：`--from-cursor` 无值取当前游标；带 `N` 从该序号续接。

## ⑧ 进阶
401/403/409/423/503、退出码、`/anti`、CLI、接管或用户要求 `headless` 时，读同目录 `REFERENCE.md`。
