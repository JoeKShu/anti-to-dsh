# anti-to-dsh — Antigravity ⇄ DeepSeek Harness 双向标准插件套件

让 **Antigravity** 直接指挥、实时监督、中途纠偏、并独立审核正在运行的
**DeepSeek Harness 桌面版（DSH）** —— 而不是把它当成一个黑盒命令行。

> 当前版本：**v3.4.0**（DSH 侧 Bundle `anti-to-dsh-bridge` **v3.4.0** + Antigravity 侧 Plugin `anti-to-dsh` **v3.4.0**）
> 已验证运行时：DSH **0.3.0-rc.1 / 0.3.0-rc.2 / 0.3.0-rc.3 / 0.3.0-rc.4 / 0.3.0-rc.5 / 0.4.0-rc.1**（Bundle 声明的兼容范围 `>=0.2.2-rc.1 <0.5.0-0`）
> 许可证：MIT

---

## 1. 它解决什么问题

| 传统做法 | 本套件 |
| --- | --- |
| `dsh headless` 各跑各的，用户看不见过程 | 会话直接长在**桌面版侧边栏**，指令/回复/工具调用**实时显示在聊天窗** |
| 中途要改方向只能杀进程重来 | `--steer` **无损打断**当前 turn，立即转向 |
| 只能事后看日志猜发生了什么 | `watch` 订阅 NDJSON 事件流（含思考、工具调用、审批、turn 边界） |
| Antigravity 无法接管桌面版已有会话 | `sessions --cwd` 定位 + `state` / `log` **零干扰接管** |
| 被指挥方无法反向限权 | DSH 侧 `/anti` 三态闸门 + 工作区白名单 + 操作审计 |

---

## 2. 架构

```
┌────────────────────────┐                    ┌──────────────────────────────┐
│ Antigravity            │                    │ DeepSeek Harness 桌面版       │
│                        │                    │                              │
│ 标准 Plugin            │  HTTP 127.0.0.1    │ 标准 Bundle                  │
│ anti-to-dsh v3.4.0     │   Bearer Token     │ anti-to-dsh-bridge v3.4.0    │
│  ├─ SKILL.md           │ ─────────────────► │  ├─ cordis.patch.yml         │
│  └─ scripts/           │                    │  ├─ lib/index.js (纯 Node)   │
│      dsh-bridge.cmd ───┘                    │  └─ /anti 聊天框命令         │
│      dsh-bridge.py                          │                              │
└────────────────────────┘                    └──────────────────────────────┘
```

- **Antigravity 侧完全自包含**：`dsh-bridge.cmd` 用 `%~dp0dsh-bridge.py` 定位同目录脚本，
  不依赖 `~/.dsh/dsh-bridge/`、不依赖全局 PATH、不需要额外安装。
- **DSH 侧零第三方依赖**：只用 Node 内置 `http` / `crypto` / `fs` / `path`。
- **桥接面只监听 loopback**：`127.0.0.1`，随机 32 字节 Bearer Token 存在 `~/.dsh/.anti-to-dsh-token`。

---

## 3. 仓库结构

```
anti-to-dsh/
├─ dsh-plugin/anti-to-dsh-bridge/      # DSH 侧标准 Bundle（v3.4.0）
│  ├─ package.json                     #   含 dsh.bundle.patch + dsh.compatibility
│  ├─ cordis.patch.yml                 #   - insert: 标准挂载片段
│  ├─ README.md                        #   插件管理详情页展示内容
│  └─ lib/index.js                     #   路由 / 闸门 / /anti / 白名单 / 审计
├─ plugin/anti-to-dsh/                 # Antigravity 侧标准 Plugin（v3.4.0）
│  ├─ plugin.json
│  └─ skills/dsh-supervisor/
│     ├─ SKILL.md                      # 核心瘦身版（≤ 4,500 bytes）
│     ├─ REFERENCE.md                  # 完整错误码 / CLI / 接管参考
│     └─ scripts/{dsh-bridge.py,dsh-bridge.cmd}   # 内嵌 CLI（自包含）
├─ skill/dsh-supervisor/{SKILL.md,REFERENCE.md}   # 旧式全局 Skill 副本（兼容）
├─ bin/{dsh-bridge.py,dsh-bridge.cmd,dsh.cmd}     # 向后兼容副本 + dsh 包装器
├─ install.ps1                         # 通用安装器（零联网秒装）
├─ uninstall-desktop-plugin.ps1        # 干净卸载
├─ .gitignore
├─ LICENSE
└─ README.md

# 构建产物不进仓库（见 .gitignore），只作为 GitHub Releases 附件分发：
#   dist/anti-to-dsh-bridge-3.4.0.tgz
#   anti-to-dsh-plugin.zip
```

---

## 4. 安装

### 方式 A：克隆仓库后一键安装（推荐）

```powershell
git clone https://github.com/<your-username>/anti-to-dsh.git
cd anti-to-dsh

# Windows 默认禁止运行未签名脚本，用 Bypass 显式绕过执行策略
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

> 若 PowerShell 提示「无法加载文件 … 未数字签名」，就是执行策略问题，
> 上面这条 `-ExecutionPolicy Bypass` 的写法即可，不需要改全局策略。

### 方式 B：从 GitHub Releases 下载安装包

到 [Releases](../../releases) 下载两个附件：

| 附件 | 用途 |
| --- | --- |
| `anti-to-dsh-bridge-3.4.0.tgz` | DSH 侧标准 Bundle（离线安装，不联网） |
| `anti-to-dsh-plugin.zip` | Antigravity 侧标准 Plugin |

```powershell
# 1) DSH 侧：把 Bundle 装进 desktop profile
dsh plugin --profile desktop add .\anti-to-dsh-bridge-3.4.0.tgz --offline
#    也可以走图形界面：DSH 桌面版 -> 插件管理 -> 安装本地 Bundle -> 选中该 .tgz

# 2) Antigravity 侧：解压到插件目录（确保最终目录名是 anti-to-dsh，内含 plugin.json）
Expand-Archive .\anti-to-dsh-plugin.zip -DestinationPath "$env:USERPROFILE\.gemini\config\plugins" -Force
```

### 默认安装流程（零联网秒装）

`install.ps1` 默认**不调用 npm / pnpm、不访问网络**，因此不会因为 registry
或远端插件探测超时而失败：

1. **DSH 侧**：把 `dsh-plugin/anti-to-dsh-bridge` 的干净文件
   （`package.json`、`cordis.patch.yml`、`README.md`、`lib/`）直接复制到
   `%DSH_HOME%\profiles\desktop\node_modules\anti-to-dsh-bridge`。
2. **注册**：备份 `%DSH_HOME%\profiles\desktop\package.json` 为 `package.json.bak-anti-to-dsh`，
   然后用 PowerShell 原生 `ConvertFrom-Json` / `ConvertTo-Json -Depth 10` 写入
   - `dependencies."anti-to-dsh-bridge"` = `"file:" + <Bundle 目录正斜杠路径>`
   - `dsh.profile.bundles` 去重后追加 `"anti-to-dsh-bridge"`
3. **清残留**：移除 `cordis.patch.yml` 里旧版 `agy-bridge` / `anti-to-dsh-bridge` 的 `- insert:` 块，
   避免重复加载冲突。
4. **Antigravity 侧**：安装标准 Plugin 到 `%USERPROFILE%\.gemini\config\plugins\anti-to-dsh`，
   并**自动清理旧版松散 Skill** `%USERPROFILE%\.agents\skills\dsh-supervisor`（避免双份加载）。
5. **CLI**：把 `dsh-bridge.cmd` + `dsh-bridge.py` **成对**安装到 `~\.local\bin` 与
   `~\.dsh\dsh-bridge`（`.cmd` 靠 `%~dp0` 找同目录 `.py`，两者必须同目录）。

### DSH CLI 自动探测

不需要手写本机路径，`install.ps1` / `uninstall-desktop-plugin.ps1` 都按下列顺序探测 `dsh.cmd`：

1. `$env:DSH_BIN`
2. 正在运行的 `DeepSeek Harness` 进程路径 → `resources\runtime\cli\bin\dsh.cmd`
3. `%LOCALAPPDATA%\Programs\DeepSeek Harness\resources\runtime\cli\bin\dsh.cmd`
   与 `%ProgramFiles%\DeepSeek Harness\resources\runtime\cli\bin\dsh.cmd`
4. `Get-Command dsh`（自动跳过本套件自己写入的 `~\.local\bin\dsh.cmd`，避免循环调用）

### 常用参数

| 参数 | 说明 |
| --- | --- |
| `-MountDev` | v2 兼容：不打包，直接把源码以 `file://` 挂进 `profiles\desktop\cordis.patch.yml` |
| `-UseDshCli` | 显式要求走 `npm pack` + `dsh plugin --profile desktop add`（默认不走，零联网） |
| `-SkipDesktopPlugin` | 只装 CLI 与 Antigravity 侧，不改 DSH |
| `-Mode skill` | 只装旧式全局 Skill（兼容，不推荐） |
| `-Port 3089` | 自定义桥接端口（Bundle 的 `config.port` 需同步） |
| `-DshBin <path>` | 手动指定 `dsh.cmd` |
| `-NoPath` | 不修改用户 PATH |

安装完成后**重启一次 DSH 桌面版**，然后在 DSH 聊天框输入 `/anti` 确认桥接状态。

---

## 5. DSH 侧 `/anti` 闸门控制台

在 **DSH 桌面版聊天框**里直接输入（Antigravity 不能代替用户执行）：

| 命令 | 作用 |
| --- | --- |
| `/anti` · `/anti status` | 监听地址、闸门模式、工作区白名单、最近一次 Antigravity 请求时间 |
| `/anti pause` | 立即熔断：除 `GET /health` 外**全部** `423 bridge/paused` |
| `/anti resume` · `/anti full` | 恢复全放行 |
| `/anti readonly` | 只读：仅放行 `/health`、`/sessions`、`/state`、`/events`、`/stream`；写操作 `403 bridge/read-only` |
| `/anti rotate` | 生成新的 32 字节随机 token 写入 `~/.dsh/.anti-to-dsh-token`，旧连接立即失效 |

模式切换**持久化**到 `~/.dsh/.anti-to-dsh-control.json`，重启桌面版不丢失。

### 三态闸门

| 模式 | 放行 | 其余请求 |
| --- | --- | --- |
| `full` | 全部路由 | — |
| `readonly` | `GET /health`、`/sessions`、`/sessions/:id/state`、`/events`、`/stream` | `403` · `bridge/read-only` |
| `paused` | 仅 `GET /health` | `423` · `bridge/paused` |

### 工作区白名单

`config.allowedWorkspaces`（或 `cordis.patch.yml` 的 `config:`）设为非空数组后：

- `GET /sessions` 只返回 `cwd` 在白名单目录**及其子目录**内的会话；
- 所有针对具体 `sessionId` 的读写/流接口、以及 `POST /sessions` 的目标 `cwd`，
  越界一律 `403` · `bridge/workspace-denied`（fail-closed）。

### 操作审计

`auditLog !== false` 时，每个非 `/health` 请求追加一行精简 JSON 到
`~/.dsh/anti-to-dsh-audit.jsonl`：

```json
{"time":"2026-01-01T00:00:00.000Z","method":"POST","path":"/sessions/xxx/prompt","mode":"full","status":200,"sessionId":"session-xxx","cwd":"e:\\work","action":"prompt","summary":"queue: 请修复登录 bug"}
```

超过 5 MiB 自动滚动为 `.1`。审计只记录路径与摘要，不记录正文全文与 token。

---

## 6. `dsh-bridge` 速查

```powershell
# 插件内嵌（推荐，装完即可用）
$Bridge = "$env:USERPROFILE\.gemini\config\plugins\anti-to-dsh\skills\dsh-supervisor\scripts\dsh-bridge.cmd"

& $Bridge status [--compact]                        # 闸门模式 / 白名单 / 最近请求 / 版本（--compact 单行）
& $Bridge sessions [--cwd <dir>] [-a]              # 会话列表（白名单生效时自动过滤）
& $Bridge preflight -C "<workspace>"              # 含外部编译器/SDK 时派发前必跑
& $Bridge states [sid...] [--active]               # 聚合观测；多会话并行同目录
& $Bridge new -C <dir> [--title ...] [--permission read-only|workspace-write] [--effort off|low|medium|high|xhigh|max]
& $Bridge send <sid> [--file <path>] [--delete-file] [--steer] [--effort ...] [--queue] [--tag ...] [--watch] [--exit-on-idle] [--exit-on-approval|--no-exit-on-approval] [--pause-on-max-tools] [--summary --max-errors 2 --max-tools 25] [--heartbeat-tools 15 --heartbeat-secs 30] [--max-reply-chars N] [--idle-timeout-secs N] [--whitelist <path...>] [--diff-stat|--no-diff-stat] [--diff-scope session|repo]
& $Bridge run -C <dir> [--sid <sid>] [--effort ...] [--queue] [--file <path>] [--delete-file] [--exit-on-idle] [--summary --max-errors 2 --max-tools 25] [--heartbeat-tools 15 --heartbeat-secs 30] [--max-reply-chars N] [--idle-timeout-secs N] [--whitelist <path...>] [--diff-stat|--no-diff-stat] [--diff-scope session|repo] "<text>"
& $Bridge watch <sid> [--exit-on-idle] [--from-cursor [N]] [--since N] [--summary --max-errors 2 --max-tools 25] [--heartbeat-tools 15 --heartbeat-secs 30] [--max-reply-chars N] [--idle-timeout-secs N] [--whitelist <path...>] [--diff-stat|--no-diff-stat] [--diff-scope session|repo] [-v]
& $Bridge model <sid> [--effort ...] [--provider ...] [--model ...] [--save-default]
& $Bridge state <sid>                              # running / pendingInput / phase / lastEventType / lastActivityAt
& $Bridge log <sid> [-n 30] [--tail] [-v] [--json] # --tail 是 -n 别名：一次性最近 N 条 UTF-8，非实时跟随
& $Bridge cmd <sid> /permission workspace-write
& $Bridge rename <sid> "<new title>"
& $Bridge cancel <sid>                             # 干净中止当前 turn
```

> 装了 PATH 后 `dsh-bridge status` 等价。Python 解释器按
> `%DSH_BRIDGE_PYTHON%` → `py -3` → `python` 顺序自动选择，无需改脚本。
> Windows 下若用了 Antigravity 沙箱，需要 `BypassSandbox: true`。
> v3.4.0 CLI 新增：`--idle-timeout-secs N`（空闲超时早退，退出码 `8`）、`--whitelist <path...>`（白名单越界只告警）、`--max-reply-chars` 默认 `0`（最终答复不截断）；`state`/`states` 增加 `phase` / `lastEventType` / `lastActivityAt`；摘要 diff-stat 统计 `??` 新文件行数并告警残留；`compress` 后重复读取同一文件 3 次告警。v3.3.0 新增：`states [--active]`、`preflight -C`、`log --tail`、`--exit-on-approval` / `--no-exit-on-approval`、`--pause-on-max-tools`、`--heartbeat-tools` / `--heartbeat-secs`、`--diff-scope session|repo`；`--effort` 增加 `xhigh`。分层 `--max-tools`：微调/探索 `25`、只读审计 `60`、>1000 行大单文件 `60–80`、拆千行 TU `120` 或 `0`。退出码 `0..8`（PS 5.1 读码需末尾 `; exit $LASTEXITCODE` 或看尾行 `[退出码] code=N`）。

### 错误即熔断（重要）

`dsh-bridge` 遇到下列响应时会给**极清晰的中文提示**，并明确要求停止而不是绕道：

| HTTP | code | 含义 |
| --- | --- | --- |
| `423` | `bridge/paused` | DSH 用户主动熔断 → 请用户在 DSH 里 `/anti resume` |
| `403` | `bridge/read-only` | DSH 处于只读 → 请用户 `/anti full` |
| `403` | `bridge/workspace-denied` | 目标 `cwd` 不在白名单 → 请用户确认 `allowedWorkspaces` |
| `409` | `bridge/session-busy` | 会话运行中（可能用户亲自操作）→ 用 `--steer` 纠偏或 `--queue` 强制排队 |
| `401` | `unauthorized` | token 不一致（多为刚 `/anti rotate`）→ 重新对齐 |
| `503` | `bridge/disposed` | 插件热关闭中 → 等重载完成 |

**SKILL 层硬约束**：默认禁止静默降级到 `dsh headless`。连接失败 / 423 / 403 时必须停止并
如实汇报 DSH 侧状态，**只有用户明确指示**才允许改用 headless。

---

## 7. 卸载

```powershell
powershell -ExecutionPolicy Bypass -File .\uninstall-desktop-plugin.ps1
powershell -ExecutionPolicy Bypass -File .\uninstall-desktop-plugin.ps1 -RemoveToken -RemoveAudit -RemoveControl
powershell -ExecutionPolicy Bypass -File .\uninstall-desktop-plugin.ps1 -RemoveAntigravityPlugin
```

卸载脚本会：

1. 从 `profiles\desktop\package.json` 移除 `dependencies."anti-to-dsh-bridge"` 与
   `dsh.profile.bundles` 中的 `"anti-to-dsh-bridge"`（改动前自动备份）；
2. 删除 `profiles\desktop\node_modules\anti-to-dsh-bridge`；
3. 清理 `cordis.patch.yml` 里残留的 `- insert:` 块；
4. 删除旧版源码挂载目录 `%DSH_HOME%\plugins\{anti-to-dsh-bridge,dsh-agy-bridge,agy-bridge}`；
5. 尝试用 `dsh plugin --profile desktop remove` 卸载标准 Bundle（无该子命令时打印手动步骤）；
6. 删除运行时状态 `.anti-to-dsh-state.json`，默认保留 token / 闸门状态 / 审计日志。

---

## 8. 常见问题

**Q: `dsh-bridge status` 报 `423 bridge/paused`？**
DSH 侧被用户熔断了。让用户在 DSH 聊天框执行 `/anti resume`，再重跑 `status`。
不要重试、换端口、改 token，也不要改走 headless。

**Q: 会话列表是空的，但我明明有会话？**
`allowedWorkspaces` 白名单生效，白名单外的会话被过滤。`/anti status` 查看白名单；
`& $Bridge sessions --cwd <该目录>` 会返回 403 `bridge/workspace-denied`。

**Q: 401 unauthorized？**
DSH 侧刚执行过 `/anti rotate`，本地 token 文件已过期 → 重跑 `status` 会自动读新 token；
仍失败则让用户再 `rotate` 一次。

**Q: 断开时正在 watch 的流怎么办？**
插件 `dispose` 会向所有活跃 SSE 流发送 `{"type":"bridge/done","reason":"dispose"}` 后立即
`closeAllConnections()`，客户端会看到「监听结束 reason=dispose」而不是卡死。

**Q: 安装时提示「无法解析 profiles\desktop\package.json」？**
先启动一次 DSH 桌面版生成 profile，再重跑 `install.ps1`。脚本会保留备份
`package.json.bak-anti-to-dsh`，可随时回滚。

**Q: 能改端口吗？**
可以，但两端都要改：Bundle 的 `config.port`（或 `-MountDev -Port`）与客户端的
`DSH_BRIDGE_URL`（示例 `http://127.0.0.1:3090`）。

**Q: `.cmd` 里为什么找不到 Python？**
按 `%DSH_BRIDGE_PYTHON%` → `py -3` → `python` 顺序探测；都没有就装 Python 3，
或把解释器绝对路径写进 `DSH_BRIDGE_PYTHON`。

---

## 9. 版本历史

- **v3.4.0** — 文档规范与版本同步，离线包 `anti-to-dsh-bridge-3.4.0.tgz`；已验证运行时新增 DSH `0.3.0-rc.5` 与 `0.4.0-rc.1`（兼容范围 `>=0.2.2-rc.1 <0.5.0-0`，适配 0.4.0-rc.1 同步 `cancel()` 返回值）。退出码扩展为 `0..8`（新增 `8` 空闲超时；PS 5.1 需末尾 `; exit $LASTEXITCODE` 或看尾行 `[退出码] code=N`）。CLI 新增 `--idle-timeout-secs N`、`--whitelist <path...>`，`--max-reply-chars` 默认 `0`（最终答复不截断）；`state`/`states` 新增 `phase` / `lastEventType` / `lastActivityAt` / `lastToolName`；`/health` 增加 `activityPhase` 与 `dsh040` 能力声明；`--summary` 统计 `??` 新文件行数并告警残留未跟踪文件；`compress` 后重复读取同一文件 3 次告警；只读会话 `agentPreset` 为 `unrestricted-child-*` 时显示 `permissionNote` 透明化。经验规则 D23（空闲超时/长思考预警）、D24（最终答复默认不截断）、D25（新文件行数统计与残留告警）、D26（用 `state.phase` 判断进度）、D27（并行简报禁探测兄弟包、compress 后重复读取告警）、D28（主控逐条核实守卫条件）、D29（只读透明化）、D30（双配置编译验收）、D31（只读下进程/端口探针归主控）、D32（冻结 `.hpp` 默认 `--effort low` 与分层 `--max-tools`）、D33（大文件拆分禁写切片脚本与临时文件）。
- **v3.3.1** — 文档与监督规范补强（D13–D22），离线包 `anti-to-dsh-bridge-3.3.1.tgz`。D13：`new` 区分 `permissionRequested` / `permissionApplied` / `presetApplied(host)`；PowerShell 5.1 必须用 `$LASTEXITCODE`（裸 `powershell -Command` 把非零压成 `1`），读 UTF-8 日志加 `-Encoding UTF8`。D14：心跳相同签名去重并退避。D15：Turn 起始只报快照增量，重挂标注且旧序号不重复计配额。D17：`watch --from-cursor [N]`（无值=当前游标，带 N=从该序号续接；另有省略与 `--since N`）。D18：`FS_AMBIGUOUS_EDIT` 软错误宽限；早退后先 `state`，确认卡住再 `--steer`。D19：冻结公共头文件若需未文档化系统 API 或 >50 行绕行，停下请主控开小口，禁止硬写 hack。D20：`log --tail` 是 `-n/--limit` 别名（一次性最近 N 条 UTF-8），不是实时跟随。D21：同文件并行编辑锁不在桥接插件内，靠零重叠契约避免同文件并发写。D22：审校 `.*` 隐藏点文件（如 `.probe`），禁止整目录 `git add`。
- **v3.3.0** — 双侧版本统一为 `3.3.0`；已验证运行时含 DSH `0.3.0-rc.3` / `0.3.0-rc.4`；离线包 `anti-to-dsh-bridge-3.3.0.tgz`。CLI 新增 `states [sid...] [--active]`、`preflight -C <dir>`、`log --tail`、`--exit-on-approval` / `--no-exit-on-approval`、`--pause-on-max-tools`、`--heartbeat-tools` / `--heartbeat-secs`、`--diff-scope session|repo`，`--effort` 支持 `xhigh`。分层 `--max-tools`：纯探索/微调 `25`、只读审计 `60`、重型多文件改造 `80~120` 或 `0`（配合默认 30s/15-tool 心跳）。退出码 `0` 正常、`1` 报错/`cmd` 失败、`2` 连续出错步/沙盒失败、`3` 工具超限、`4` 待审批、`5` 待提问、`6` 异常结束(如 429/QUOTA)、`7` 被中止。含外部编译器/SDK 的项目派发前 `preflight`，DSH 写码与静态自检、主控端统一编译；多会话同目录用零重叠白名单并以 `states --active` 观测；审校时清理 `cua_run_code` 临时探针。文档记录 Windows NTFS ACL / 外部编译器沙盒，以及 `cua_run_code` 与 `pwsh` 沙盒边界差异。`HTTP 404` 区分 `session/not-found` 与路由缺失。
- **v3.2.0** — 双侧版本统一为 `3.2.0`；插件 `/health` 新增 `defaultModel` 与 `supportedEfforts` 上报（1500ms 超时保护），`setSessionModel` 对不支持的 effort 返回 `400 bridge/unsupported-effort`（附 `supportedEfforts`），`POST /sessions` 在 effort 设置失败时仍返回 200 并附 `model: null` / `modelWarning`；CLI 新增 `--file/--delete-file`、`--diff-stat/--no-diff-stat`、`--max-reply-chars`、`--from-cursor`、`--exit-on-idle`、`status --compact`，`--json/--url` 支持子命令后置，effort 不兼容自动降级并告警；`SKILL.md` 瘦身至 ≤ 4,500 bytes，完整细节拆入同目录 `REFERENCE.md`。
- **v3.1.1** — **修复** `v3.1.0` 仅导出宿主 `Config` Schema 且未带 `.volatile()` 导致在 DSH `0.3.0-rc.2`
  插件管理详情页不显示可视化配置表单的问题：补齐 `Config` 字段 `.volatile()` 与热更新监听
  （`mode` / `allowedWorkspaces` / `auditLog` 保存即刻生效，`/health` 新增 `capabilities.settingsForm` 自检）；
  新增零构建浏览器半侧 `lib/client.js`（`dsh.client` + `plugins.bundle.config` / `plugins.row.config`），
  在「插件管理 → `anti-to-dsh-bridge` 详情页」直接渲染闸门模式、工作区白名单、审计开关、监听地址/端口、
  Token 轮换卡片；宿主通过 `webServer` 新增同源/本机限定的内置设置路由
  `GET/POST /api/anti-to-dsh-bridge/config` 与 `POST /api/anti-to-dsh-bridge/rotate-token`，
  并修复聊天框 `/anti` 切换后在设置卡片切回默认模式的状态同步边界。
- **v3.1.0** — 插件导出 `Config` Schema（可视化配置表单）；新增会话级思考强度/模型切换
  `POST /sessions/:id/model`（默认仅当前会话生效，`saveDefault` 才写全局）；`POST /sessions` 支持
  `reasoningEffort`；人机并发礼让（运行中默认 `409 bridge/session-busy`，`--steer`/`--queue` 放行）；
  `ask_user_question` 实时捕获为 `bridge/question` 与 `question-required`；`/health` 增加 `hostVersion`
  与细化 `capabilities`；CLI 新增 `--effort` / `--queue` / `--summary` / `--max-errors` / `--max-tools`
  与 `model` 子命令；SKILL 增加任务分工红线、思考强度选择、默认监督摘要与早退、Git 保护点、
  一任务一新会话、省 Token 审校法、并发防插队规范；兼容 DSH `0.3.0-rc.1` / `0.3.0-rc.2`。
- **v3.0.0** — 双向标准插件化：DSH 侧升级为带 `dsh.bundle.patch` / `dsh.compatibility`
  清单的零依赖 Bundle（三态闸门 + 原生 `/anti` + 白名单 + 审计 + 瞬断热关闭 + `workspaceId`
  提取修复）；Antigravity 侧改为完全自包含 Plugin（内嵌 CLI、`%~dp0` 定位）；
  SKILL 增加「禁止静默降级 headless」硬规则；安装器改为**零联网秒装**
  （复制干净文件 + 原生 JSON 注册 + 清理旧 patch），并支持 `-UseDshCli` / `-MountDev`；
  全部脚本与包装器移除个人盘符硬编码，改为通用自动探测。
- **v2.0.0** — 桌面版实时桥接插件 + headless 兜底双引擎；`/permission`、`--steer`、`watch`。
- **v1.0.0** — 初版（仅 CLI + http 桥接）。

---

## 10. 许可证

[MIT](LICENSE) © 2026 anti-to-dsh contributors
