# anti-to-dsh-bridge v3.4.0

把 DeepSeek Harness（DSH）桌面版/网页版变成一个可以被 **Google Antigravity** 实时指挥的"执行端"：
Antigravity 通过本机回环 HTTP + NDJSON 事件流，直接在 **DSH 自己进程内** 新建会话、下发任务、
中途无损纠偏、读取实时事件、审核并打回。所有指令都会出现在 DSH 侧边栏与聊天窗里，用户可随时围观、随时插话。

本包是标准 **DSH Bundle**（`dsh.bundle.patch` → `cordis.patch.yml`，`- insert:` 挂载），
零第三方依赖，只用 Node 原生 `http` / `crypto` / `fs` / `os` / `path`。

## 它在 DSH 里挂载出的能力

| 能力 | 说明 |
| --- | --- |
| 本机回环服务 | 默认 `http://127.0.0.1:3089`，仅绑定回环地址，强制 `Authorization: Bearer <token>` |
| 会话接管 | `GET /sessions`、`GET /sessions/:id/state`、`GET /sessions/:id/events` |
| 批量状态 | `POST /sessions/states`（只读；`readonly` 放行，`paused` 仍 `423`） |
| 实时事件流 | `GET /sessions/:id/stream`（NDJSON，15s 心跳，可 `exitOnIdle=1` 自动收尾） |
| 下发与纠偏 | `POST /sessions`、`POST /sessions/:id/prompt`（`mode: queue\|steer`；运行中默认 `409 bridge/session-busy`，`--steer` 或 `allowBusy` 放行） |
| 思考强度/模型 | `POST /sessions/:id/model`（会话级 `reasoningEffort` 与 provider/model 切换，默认仅当前会话生效） |
| Agent 提问 | `ask_user_question` 实时推送 `bridge/question`（问题、正文、选项），`exitOnIdle` 以 `question-required` 收尾 |
| 会话管理 | `POST /sessions/:id/rename`、`/command`、`/cancel`、`/wait` |

## `/anti` 斜杠命令（在 DSH 聊天框里直接用）

| 命令 | 效果 |
| --- | --- |
| `/anti` 或 `/anti status` | 打印监听地址、当前模式、白名单、最近一次 Antigravity 请求时间、审计日志路径 |
| `/anti pause` | 立即熔断：除 `GET /health` 外**所有**路由返回 `423` (`bridge/paused`) |
| `/anti resume` 或 `/anti full` | 恢复全量放行 |
| `/anti readonly` | 只读：放行 `/health`、`/sessions`、`/sessions/:id/state`、`/sessions/:id/events`、`/sessions/:id/stream` 以及 `POST /sessions/states`；其它写操作返回 `403` (`bridge/read-only`) |
| `/anti rotate` | 生成新的 32 字节随机 token 写入 `~/.dsh/.anti-to-dsh-token`，旧连接与旧 CLI 立即失效 |

模式变更会持久化到 `~/.dsh/.anti-to-dsh-control.json`，**重启桌面版后仍然保留**。

## 配置项

```yaml
- insert:
    - id: anti-to-dsh-bridge
      name: anti-to-dsh-bridge
      inject: [sessionController, workspaceController]
      config:
        host: 127.0.0.1              # 仅支持回环地址
        port: 3089                   # 监听端口
        mode: full                   # full | readonly | paused（运行时以控制文件为准）
        allowedWorkspaces: []        # 空数组 = 不限制；非空 = 只暴露这些目录（含子目录）内的会话
        auditLog: true               # 追加 ~/.dsh/anti-to-dsh-audit.jsonl
```

> v3.1.1 起插件通过 `dsh.client` + `lib/client.js` 注册 `plugins.bundle.config` / `plugins.row.config` slot，在 DSH「插件管理 → anti-to-dsh-bridge 详情页」直接渲染可视化配置卡片（闸门模式、工作区白名单、审计开关、监听地址/端口、Token 轮换）。配置读写走内置同源设置路由 `GET/POST /api/anti-to-dsh-bridge/config` 与 `POST /api/anti-to-dsh-bridge/rotate-token`，并同步写回 profile（`settings.mutate`）。

## 安全边界

- 服务**只**监听回环地址，不接受外部网络连接；所有请求都要带 `~/.dsh/.anti-to-dsh-token` 里的 Bearer token。
- `allowedWorkspaces` 非空时属于**硬白名单**：`GET /sessions` 只返回 `cwd` 在白名单内（或其子目录内）的会话；
  针对具体 `sessionId` 的读写与流接口、以及 `POST /sessions` 都会校验目标 `cwd`，越界一律 `403` (`bridge/workspace-denied`)。
  无法确认工作区的会话按"拒绝"处理（fail-closed）。
- 审计日志按请求一行 JSON 记录 `time` / `method` / `path` / `mode` / `status` / `sessionId` / `cwd` / `action` / `summary`，
  不含消息正文与 token；`/health` 不记录。文件超过 5 MiB 会自动滚动为 `.1`。
- DSH 退出或插件被禁用时会立刻结束所有活跃事件流、`closeAllConnections()` 并清理 `~/.dsh/.anti-to-dsh-state.json`，
  Antigravity 侧不会挂在半死的连接上。

## 健康检查

```bash
curl -H "Authorization: Bearer $(cat ~/.dsh/.anti-to-dsh-token)" http://127.0.0.1:3089/health
```

返回 `plugin: "anti-to-dsh-bridge"`、`version`、`hostVersion`、`mode`、`allowedWorkspaces`、`defaultModel`（含 `provider` / `model` / `reasoningEffort` / `supportedEfforts`）、`supportedEfforts`、`lastRequestAt`、`sessionsCount`、
`pendingInputs`、`capabilities`（含 `selectModel` / `workspaceCreate` / `commandsExecute` / `configSchema` / `activityPhase` / `dsh040`）等字段。
`defaultModel` 通过 `agentDefaultModel.currentSelection()` 读取，并以 1500ms 超时保护解析模型支持的 effort 档位；无法读取时为 `null`。
`/health` 不受三态闸门影响，因此熔断状态下仍可探活。

## 新增字段与路由（3.3.1）

- `approval/asked` 摘要在 `id` / `toolName` / `callId` / `reason` 之外增加 `command`（字符串或 `null`）。取值顺序为 `command`、`arguments`、`input`、`toolInput`、`params` 的首个非空值；对象会 JSON 序列化并截断到 500 字符。事件本身没有参数时，按 `callId` 回填最近一次工具调用的参数预览。
- `GET /sessions/:id/state` 的 `pendingInputs` 仍是数组，条目变为 `{ type: "approval"|"question"|"other", event, sessionId, id?, toolName?, callId?, command?, reason? }`。网关条目缺少审批详情时，用该会话最近一条未决 `approval/asked`（`approval/decided` 或 `turn/end` 后清除）补齐 `id` / `toolName` / `callId` / `command` / `reason`。
- `POST /sessions/states` 请求体 `{ sessionIds?: string[], activeOnly?: boolean, active?: boolean }`。`active` 与 `activeOnly` 等价（任一为 `true` 即过滤）。`sessionIds` 为空且处于 active 过滤时返回所有 `running === true` 或带 `pendingInput` 的可见会话；两者都空时返回最近 20 个可见会话。结果始终按 `allowedWorkspaces` 过滤。`title` 回退顺序为 `state.title` → `s.title` → `s.projections.values.title`，仍空则为 `null`。响应 `{ ok: true, items: [{ sessionId, title, cwd, running, blank, cursor, pendingInput, pendingInputs }] }`；单个会话查询失败时该项为 `{ sessionId, error }`，不中断整批。
- `POST /sessions` 保留 `agentPreset` / `permission` / `permissionMode`。传入 `permission` 时额外回显 `permissionRequested`（`String(permission)`）；传入 `agentPreset` 时额外回显 `presetRequested`（`String(agentPreset)`），与宿主返回值分开。
- `GET /sessions/:id/stream` 在 `exitOnIdle=1` 时，实时 `approval/asked` 以及初始 `pendingInput` 含 `approval` 都以 `approval-required` 收尾，不再笼统返回 `input-required`。

## 新增字段与能力（3.4.0）

- 运行阶段与活动时间戳：插件在内存维护 `sessionActivity`（`sessionId -> { lastEventType, lastActivityAt, lastToolName, phase }`，上限 512 条 LRU，`dispose` 清理），复用现有 `session/event` 监听更新。`GET /sessions/:id/state` 顶层与 `POST /sessions/states` 每个 `items` 条目均附带 `phase`、`lastEventType`、`lastActivityAt`（ISO 字符串）、`lastToolName`。`phase` 优先规则：`running === false` → `idle`；`pendingInput` 含 `approval` → `waiting-approval`；含 `question` → `waiting-question`；否则取缓存阶段，缺省 `thinking`。事件映射：`turn/start` → `thinking`，`assistant/message` → `summarizing`，`tool/call` 中写类工具 → `editing`、命令/测试类工具 → `verifying`、其余 → `thinking`，`approval/asked` → `waiting-approval`，`ask_user_question` → `waiting-question`，`turn/end` → `idle`。
- `GET /health` 的 `capabilities` 新增 `activityPhase: true` 与 `dsh040: true`。
- `POST /sessions` 只读标签透明化：保留 `agentPreset` / `presetRequested` / `permission` / `permissionMode` / `permissionRequested`；当 `permission === "read-only"` 且宿主返回的 `agentPreset` 含 `unrestricted` 时，额外附加 `permissionNote` 说明宿主内部预设名为 `unrestricted-child-*`，实际只读门禁由 `/permission read-only` 控制。
- 适配 DSH `0.4.0-rc.1`：`sessionController.cancel({ sessionId })` 的同步返回值与旧版 Promise 返回值均安全处理，不假设其一定为 Promise。

## 版本

- 3.4.0 — 统一版本号；`package.json` 的 `dshReleases` 补充 `0.3.0-rc.5`；新增运行阶段 `phase` 与活动时间戳字段（`lastEventType` / `lastActivityAt` / `lastToolName`，`sessionActivity` 上限 512 条 LRU）；`/health` 的 `capabilities` 增加 `activityPhase` 与 `dsh040`；`POST /sessions` 只读场景补充 `permissionNote`；适配 DSH `0.4.0-rc.1` 同步 `cancel()`。
- 3.3.1 — `POST /sessions/states` 同时识别 `active` 与 `activeOnly`；`title` 增加 `projections.values.title` 回退。`POST /sessions` 在保留 `agentPreset` / `permission` / `permissionMode` 的同时，额外回显 `permissionRequested` 与 `presetRequested`。
- 3.3.0 — 审批摘要增加 `command` 预览与 `callId` 回填；`pendingInputs` 结构化并可补齐未决审批；新增只读放行的 `POST /sessions/states`；`POST /sessions` 成功设置权限时回显 `permissionMode`；事件流对未决审批返回 `approval-required`。兼容 DSH `0.3.0-rc.3` / `0.3.0-rc.4`。
- 3.2.0 — `/health` 新增 `defaultModel` 与 `supportedEfforts`（1500ms 超时保护）；`setSessionModel` 对不支持的 effort 返回 `400 bridge/unsupported-effort` 并附 `supportedEfforts`；`POST /sessions` 在 effort 设置失败时仍返回 200（附 `model: null` 与 `modelWarning`）；Antigravity 侧 CLI/SKILL 同步升级到 3.2.0，新增 `--file/--delete-file`、`--diff-stat/--no-diff-stat`、`--max-reply-chars`、`--from-cursor`、`--exit-on-idle`、`status --compact`，`SKILL.md` 瘦身并拆出 `REFERENCE.md`。
- 3.1.1 — 修复 v3.1.0 仅导出宿主 `Config` Schema 且缺少 `.volatile()` 导致 DSH `0.3.0-rc.2` 插件详情页无可视化配置表单的问题：补齐 `.volatile()` 热更新与 `capabilities.settingsForm` 自检；新增零构建浏览器半侧 `lib/client.js`（`dsh.client` + `plugins.bundle.config` / `plugins.row.config`）与内置同源设置路由 `GET/POST /api/anti-to-dsh-bridge/config`、`POST /api/anti-to-dsh-bridge/rotate-token`；修复 `/anti` 切换后在设置卡片切回默认模式的状态同步边界。
- 3.1.0 — 导出 `Config` Schema 支持插件管理页可视化配置；新增会话级 `POST /sessions/:id/model`
  （思考强度/模型切换，默认仅当前会话生效）；`POST /sessions` 支持 `reasoningEffort`；人机并发礼让
  （运行中默认 `409 bridge/session-busy`）；实时捕获 `ask_user_question` 并推送 `bridge/question` /
  `question-required`；`/health` 增加 `hostVersion` 与细化 `capabilities`；兼容 DSH
  `0.3.0-rc.1` / `0.3.0-rc.2`。
- 3.0.0 — 标准 Bundle 化、三态闸门、`/anti`、工作区白名单、审计日志、瞬断清理。
- 2.0.0 — 标准 Bundle 化；新增三态闸门、`/anti` 命令、工作区白名单、审计日志、瞬断清理。
- 1.0.x — 初版 Cordis 插件（仅 `/health` + 会话读写 + 事件流）。
