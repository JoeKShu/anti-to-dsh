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

# DSH Supervisor (v3.2.0)

## ① ROI 分工红线
- **Antigravity 自做**：改动 ≤ 5 文件且 < 200 行、单文件微调、跨工作区清理、强依赖实时运行验证。
- **派给 DSH**：跨多文件批量改造、大模块重构、全仓只读排查、长文档生成。

## ② 闸门与红线
- 先跑 `status --compact`（Windows 需 `BypassSandbox: true`）。
- 4 行速查：`full` 放行；`readonly` 写操作 403；`paused` 除 `/health` 外 423；`allowedWorkspaces` 越界 403。
- **禁止静默降级 `dsh headless`**；仅用户明确指示时才可按 `REFERENCE.md` 走 headless。

## ③ 省 Token 派发协议
- 多行简报必须写文件后 `--file <path>` 传参，禁止多行位置参数（防 `cmd.exe` 截断）。
- 派发前由 Antigravity 预先 `mkdir`/清目录，并给精确文件路径/行号、白名单范围、禁全仓 grep、禁在会话内跑耗时构建、输出限 ≤ 15 行。
- 思考强度默认 `--effort low`；复杂架构/疑难排查用 `high`（网关不支持时 CLI 自动降级并告警，不盲用 `medium`）。
- 同一任务复用 `sessionId` 吃满 `cacheRead`；跨独立阶段新开会话或 `/compact`；复杂改动先 `read-only` 或 `/plan`。

## ④ 四步闭环
1. **基线快照**：不自动替用户做临时 git commit，仅记 `git status` 或白名单范围。
2. **派发监听**：默认 `--summary --max-errors 2 --max-tools 25`，自动输出改动与 `git diff --stat`。
3. **独立 diff 审校**：不盲目整文件重读。
4. **缺陷打包**：合并为单轮 Review 发给原会话。
- 遇到 `bridge/question` 或审批暂停时，转告用户在 DSH 桌面版处理。

## ⑤ 常用 6 条命令速查
```powershell
$Bridge = "$env:USERPROFILE\.gemini\config\plugins\anti-to-dsh\skills\dsh-supervisor\scripts\dsh-bridge.cmd"
& $Bridge status --compact
& $Bridge new -C "<workspace>" --title "<title>" --permission workspace-write --effort low
& $Bridge send <sid> --file "<brief.md>" --watch --summary --max-errors 2 --max-tools 25
& $Bridge watch <sid> --from-cursor --exit-on-idle --summary
& $Bridge state <sid>
& $Bridge cancel <sid>
```

## ⑥ 进阶参考
遇到 401/403/409/423/503 错误处置、`/anti` 闸门命令、全部 CLI 参数、已有会话半路接管，或用户要求 `headless` 时，按需读取同目录 `REFERENCE.md`。
