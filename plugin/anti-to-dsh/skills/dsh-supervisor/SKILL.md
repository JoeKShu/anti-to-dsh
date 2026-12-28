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

# DSH Supervisor (v3.4.0)

## ① ROI 分工红线
- **Antigravity 自做**：改动 ≤ 5 文件且 < 200 行、单文件微调、跨工作区清理、强依赖实时运行验证。
- **派给 DSH**：跨多文件批量改造、大模块重构、全仓只读排查、长文档生成。

## ② 闸门与红线
- 先跑 `status --compact`（Windows 需 `BypassSandbox: true`）。
- 速查：`full` 放行；`readonly` 写操作 403；`paused` 除 `/health` 外 423；`allowedWorkspaces` 越界 403。
- **禁止静默降级 `dsh headless`**；仅用户明确指示时才可按 `REFERENCE.md` 走 headless。
- **D13**：PS 5.1 读退出码必须查 `$LASTEXITCODE`；或看尾行 `[退出码] code=N`。

## ③ 省 Token 派发协议
- 多行简报写文件后 `--file <path>` 传参，禁止多行位置参数（防 `cmd.exe` 截断）。
- 派发前 `mkdir`/清目录，给精确路径/行号、白名单、禁全仓 grep、禁耗时构建、输出 ≤ 15 行。
- **D19**：冻结公共头文件约束下需未文档化 API 或 >50 行绕行时，停下汇报，勿硬写 hack。
- **D23/D32**：有冻结 `.hpp` 时默认 `--effort low`；复杂架构/疑难用 `high` 或 `xhigh`（不支持时 CLI 降级并告警）。
- **分层 `--max-tools`**：微调/探索 `25`；只读审计 `60`；>1000 行大单文件 `60–80`；拆千行 TU `120` 或 `0`。高值或 `0` 配心跳 30s / 15-tool。
- `--max-reply-chars` 默认 `0`（最终答复不截断，**D24**）；可选 `--idle-timeout-secs N` 空闲早退；`--whitelist <path...>` 仅告警不阻断。
- 同一任务复用 `sessionId` 吃满 `cacheRead`；跨阶段新开会话或 `/compact`；复杂改动先 `read-only` 或 `/plan`。

## ④ 外部构建与审校
- 含 MSVC/VS/Windows SDK 时先 `preflight -C <dir>`：DSH 写码与静态自检，主控端统一编译（**D30** 双配置编译验收）。
- 多会话同目录用零重叠白名单，并以 `states --active` 观测；**D27** 并行简报禁探测兄弟包文件。
- **D22**：审校检查 `.*` 隐藏点文件（如 `.probe`），避免整目录 `git add` 误提交；并清掉临时探针。
- **D33**：大文件拆分禁写 `pwsh`/Python 切片脚本与临时文件，用 read+edit/apply_patch 分段修改。

## ⑤ 四步闭环
1. **基线**：不自动临时 commit，只记 `git status` 或白名单。
2. **派发**：`--summary --max-errors 2 --max-tools <N>`，带改动与 `git diff --stat`。
3. **独立 diff 审校**（含 D22/D25 残留检查），不盲目整文件重读。
4. **缺陷打包**为单轮 Review 发回。
- `bridge/question` 或审批暂停：转告用户在桌面版处理。
- **D18**：早退后先 `state` 确认是否已自愈，确认卡住再 `--steer`；用 `state.phase`（D26）判进度。
- **D28**：主控逐条核实守卫条件；**D31**：`read-only` 下 `Get-Process` 可能被 Constrained Language 拦截，进程/端口探针归主控。

## ⑥ 退出码
`0` 正常；`1` 报错/`cmd`；`2` 出错/沙盒；`3` 工具超限；`4` 待审批；`5` 待提问；`6` 异常结束(429/QUOTA)；`7` 中止；`8` 空闲超时。PS 5.1 需末尾加 `; exit $LASTEXITCODE` 或看尾行 `[退出码] code=N`。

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
