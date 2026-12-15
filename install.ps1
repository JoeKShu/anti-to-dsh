<#
.SYNOPSIS
    一键安装 Antigravity <-> DeepSeek Harness v3.1.0 双向标准插件套件（通用版）。

    A) DSH 侧  标准 Bundle anti-to-dsh-bridge v3.1.0（零第三方依赖的 Cordis 插件，
               127.0.0.1:3089 + 本地随机 Bearer Token）
               - 三态闸门 full | readonly | paused（持久化到 ~/.dsh/.anti-to-dsh-control.json）
               - 原生 /anti 聊天框命令、工作区白名单、操作审计日志、瞬断热关闭
    B) Antigravity 侧  标准 Plugin anti-to-dsh v3.1.0（完全自包含，内置 dsh-bridge CLI）
               - 默认安装到 %USERPROFILE%\.gemini\config\plugins\anti-to-dsh
               - 自动清理旧版松散 Skill（%USERPROFILE%\.agents\skills\dsh-supervisor）

    v3.1.0 变更：插件导出 Config Schema（可视化配置表单）、会话级思考强度/模型切换、
    人机并发礼让（409 bridge/session-busy）、ask_user_question 实时捕获、health 宿主自检增强；
    CLI 新增 --effort / --queue / --summary / --max-errors / --max-tools / model 子命令。

.DESCRIPTION
    默认走零联网秒装：
      1. 把 dsh-plugin\anti-to-dsh-bridge 的干净文件（package.json / cordis.patch.yml /
         README.md / lib）复制到 %DSH_HOME%\profiles\desktop\node_modules\anti-to-dsh-bridge
      2. 备份 profiles\desktop\package.json 为 package.json.bak-anti-to-dsh
      3. 用原生 ConvertFrom-Json / ConvertTo-Json -Depth 10 注册
         dependencies."anti-to-dsh-bridge"（file: + 正斜杠路径）与 dsh.profile.bundles
      4. 清理 cordis.patch.yml 里可能残留的旧版 agy-bridge / anti-to-dsh-bridge insert 块
    全程不调用 npm / pnpm、不访问网络，因此不会因为 registry 或远端插件探测超时而失败。

    可选模式：
      -UseDshCli  先 npm pack 出 .tgz，再显式调用 dsh plugin --profile desktop add
      -MountDev   v2 兼容：把源码以 file:// 挂进 cordis.patch.yml（不写 node_modules）

    DSH CLI 自动探测顺序（无需手工指定 -DshBin）：
      1. $env:DSH_BIN
      2. 正在运行的 DeepSeek Harness 进程 -> resources\runtime\cli\bin\dsh.cmd
      3. %LOCALAPPDATA%\Programs\DeepSeek Harness\resources\runtime\cli\bin\dsh.cmd
         与 %ProgramFiles%\DeepSeek Harness\resources\runtime\cli\bin\dsh.cmd
      4. Get-Command dsh（跳过本脚本自己写入的 ~\.local\bin\dsh.cmd，避免循环调用）

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\install.ps1
    powershell -ExecutionPolicy Bypass -File .\install.ps1 -Port 3089
    powershell -ExecutionPolicy Bypass -File .\install.ps1 -UseDshCli
    powershell -ExecutionPolicy Bypass -File .\install.ps1 -MountDev
    powershell -ExecutionPolicy Bypass -File .\install.ps1 -Mode skill
    powershell -ExecutionPolicy Bypass -File .\install.ps1 -SkipDesktopPlugin
#>
param(
    [ValidateSet("plugin", "skill")]
    [string]$Mode = "plugin",

    [int]$Port = 3089,

    [string]$DshBin = "",

    [switch]$SkipDesktopPlugin,

    [switch]$MountDev,

    [switch]$UseDshCli,

    [switch]$NoPath
)

$ErrorActionPreference = "Stop"

$Root = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
$DshHome = if ($env:DSH_HOME) { $env:DSH_HOME } else { Join-Path $env:USERPROFILE ".dsh" }
$PluginSrc = Join-Path $Root "dsh-plugin\anti-to-dsh-bridge"
$AgyPluginSrc = Join-Path $Root "plugin\anti-to-dsh"
$BridgeScripts = Join-Path $AgyPluginSrc "skills\dsh-supervisor\scripts"
$DistDir = Join-Path $Root "dist"

$BundleName = "anti-to-dsh-bridge"
$ProfileDir = Join-Path $DshHome "profiles\desktop"
$ProfilePkg = Join-Path $ProfileDir "package.json"
$PatchFile = Join-Path $ProfileDir "cordis.patch.yml"
$NodeModulesDst = Join-Path $ProfileDir "node_modules\anti-to-dsh-bridge"
$LocalBin = Join-Path $env:USERPROFILE ".local\bin"
$LegacyPatchPattern = "(?ms)\r?\n- insert:\r?\n\s+- id: (?:anti-to-dsh-bridge|agy-bridge)\b.*?(?=(\r?\n- |\z))"

Write-Host "=== Antigravity <-> DeepSeek Harness v3.1.0 Installer ===" -ForegroundColor Cyan
Write-Host "工作区: $Root"
Write-Host "DSH_HOME: $DshHome"

# ---------------------------------------------------------------------------
# 通用工具函数
# ---------------------------------------------------------------------------
function Assert-Path($p, $what) {
    if (-not (Test-Path $p)) { throw "缺少${what}：$p" }
}

function Write-Utf8NoBom($path, $text) {
    $enc = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($path, $text, $enc)
}

function Backup-File($path) {
    if (-not (Test-Path $path)) { return "" }
    $bak = "$path.bak-anti-to-dsh"
    if (-not (Test-Path $bak)) {
        Copy-Item -Force $path $bak
        Write-Host "[OK] 已备份 $path -> $bak" -ForegroundColor Green
    }
    return $bak
}

function Set-JsonProp($obj, [string]$name, $value) {
    $obj | Add-Member -NotePropertyName $name -NotePropertyValue $value -Force
}

function Remove-LegacyPatchBlocks($path) {
    if (-not (Test-Path $path)) { return $false }
    $raw = [System.IO.File]::ReadAllText($path)
    $cleaned = [regex]::Replace($raw, $LegacyPatchPattern, "")
    if ($cleaned -eq $raw) { return $false }
    Backup-File $path | Out-Null
    Write-Utf8NoBom $path ($cleaned.TrimEnd() + "`r`n")
    return $true
}

function Resolve-DshBin {
    param([string]$Explicit)

    if ($Explicit -and (Test-Path $Explicit)) { return $Explicit }
    if ($env:DSH_BIN -and (Test-Path $env:DSH_BIN)) { return $env:DSH_BIN }

    # 正在运行的 DeepSeek Harness 进程路径推导
    try {
        $proc = Get-Process -ErrorAction SilentlyContinue |
                Where-Object { $_.ProcessName -match "DeepSeek" -and $_.Path } |
                Select-Object -First 1
        if ($proc -and $proc.Path) {
            $guess = Join-Path (Split-Path -Parent $proc.Path) "resources\runtime\cli\bin\dsh.cmd"
            if (Test-Path $guess) { return $guess }
        }
    } catch { }

    # 标准安装目录
    $programFiles = $env:ProgramFiles
    if (-not $programFiles) { $programFiles = "C:\Program Files" }
    $candidates = @(
        (Join-Path $env:LOCALAPPDATA "Programs\DeepSeek Harness\resources\runtime\cli\bin\dsh.cmd"),
        (Join-Path $programFiles "DeepSeek Harness\resources\runtime\cli\bin\dsh.cmd"),
        "C:\Program Files\DeepSeek Harness\resources\runtime\cli\bin\dsh.cmd"
    )
    foreach ($c in $candidates) {
        if ($c -and (Test-Path $c)) { return $c }
    }

    # PATH 中的 dsh：跳过本脚本自己写的包装器，避免自我递归
    $selfWrapper = Join-Path $LocalBin "dsh.cmd"
    $cmd = Get-Command dsh -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source) {
        if (($cmd.Source -ne $selfWrapper) -and (Test-Path $cmd.Source)) { return $cmd.Source }
    }
    return ""
}

function Copy-BundleFiles($src, $dst) {
    $items = @("package.json", "cordis.patch.yml", "README.md", "lib")
    if (Test-Path $dst) { Remove-Item -Recurse -Force $dst }
    New-Item -ItemType Directory -Force -Path $dst | Out-Null
    foreach ($item in $items) {
        $from = Join-Path $src $item
        if (Test-Path $from) {
            Copy-Item -Recurse -Force $from (Join-Path $dst $item)
        } elseif ($item -ne "README.md") {
            throw "Bundle 源文件缺失：$from"
        }
    }
}

function Register-ProfileBundle($spec) {
    if (-not (Test-Path $ProfilePkg)) {
        Write-Host "[WARN] 未找到 $ProfilePkg" -ForegroundColor Yellow
        Write-Host "       请先启动一次 DSH 桌面版生成 profile，再重跑本脚本。" -ForegroundColor Yellow
        return $false
    }

    Backup-File $ProfilePkg | Out-Null

    $json = $null
    try {
        $json = [System.IO.File]::ReadAllText($ProfilePkg) | ConvertFrom-Json
    } catch {
        throw "无法解析 ${ProfilePkg}：$($_.Exception.Message)"
    }
    if ($null -eq $json) { throw "无法解析 ${ProfilePkg}（内容为空？）" }

    $deps = $null
    if ($json.PSObject.Properties["dependencies"]) { $deps = $json.dependencies }
    if ($null -eq $deps) {
        $deps = New-Object psobject
        Set-JsonProp $json "dependencies" $deps
    }
    Set-JsonProp $deps $BundleName ("file:" + $spec)

    $dshNode = $null
    if ($json.PSObject.Properties["dsh"]) { $dshNode = $json.dsh }
    if ($null -eq $dshNode) {
        $dshNode = New-Object psobject
        Set-JsonProp $json "dsh" $dshNode
    }

    $profNode = $null
    if ($dshNode.PSObject.Properties["profile"]) { $profNode = $dshNode.profile }
    if ($null -eq $profNode) {
        $profNode = New-Object psobject
        Set-JsonProp $dshNode "profile" $profNode
    }

    $all = New-Object System.Collections.Generic.List[string]
    if ($profNode.PSObject.Properties["bundles"]) {
        foreach ($b in @($profNode.bundles)) {
            if (($b -is [string]) -and $b.Trim() -and (-not $all.Contains($b))) { $all.Add($b) }
        }
    }
    if (-not $all.Contains($BundleName)) { $all.Add($BundleName) }

    $profNode | Add-Member -NotePropertyName "bundles" -NotePropertyValue ([string[]]$all.ToArray()) -Force

    $out = ConvertTo-Json -InputObject $json -Depth 10
    Write-Utf8NoBom $ProfilePkg ($out + "`r`n")
    Write-Host "[OK] 已在 package.json 注册 $BundleName -> file:$spec" -ForegroundColor Green
    return $true
}

# ---------------------------------------------------------------------------
# 0. 前置校验
# ---------------------------------------------------------------------------
Assert-Path $PluginSrc "DSH 侧插件源码 dsh-plugin\anti-to-dsh-bridge"
Assert-Path $AgyPluginSrc "Antigravity 侧插件源码 plugin\anti-to-dsh"
Assert-Path (Join-Path $BridgeScripts "dsh-bridge.py") "内嵌 dsh-bridge.py"
Assert-Path (Join-Path $BridgeScripts "dsh-bridge.cmd") "内嵌 dsh-bridge.cmd"

# ---------------------------------------------------------------------------
# 1. 自动探测本机 DeepSeek Harness dsh.cmd
# ---------------------------------------------------------------------------
$DshBin = Resolve-DshBin $DshBin
if ($DshBin) { Write-Host "[OK] 探测到 DSH CLI: $DshBin" -ForegroundColor Green }
else { Write-Host "[WARN] 未探测到 dsh.cmd（可用 -DshBin 指定；默认零联网安装不依赖它）" -ForegroundColor Yellow }

# ---------------------------------------------------------------------------
# 2. 部署 CLI：dsh.cmd 包装器 + 自包含 dsh-bridge 对（cmd 与 py 必须同目录）
# ---------------------------------------------------------------------------
New-Item -ItemType Directory -Force -Path $LocalBin | Out-Null

$dshWrapper = Join-Path $LocalBin "dsh.cmd"
if ($DshBin) {
    $resolvedDsh = $DshBin
    try { $resolvedDsh = (Resolve-Path -LiteralPath $DshBin -ErrorAction Stop).ProviderPath } catch { }
    if (($resolvedDsh -eq $dshWrapper) -and (Test-Path $dshWrapper)) {
        Write-Host "[SKIP] 探测结果就是本地包装器 ${dshWrapper}，保持原样" -ForegroundColor DarkGray
    } else {
        $wrapperText = "@echo off`r`ncall `"$DshBin`" %*`r`n"
        Write-Utf8NoBom $dshWrapper $wrapperText
        Write-Host "[OK] 已写入全局 dsh 包装器: $dshWrapper -> $DshBin" -ForegroundColor Green
    }
} else {
    Copy-Item -Force (Join-Path $Root "bin\dsh.cmd") $dshWrapper
    Write-Host "[WARN] 未探测到 DSH 路径，已复制通用 dsh.cmd 到 ${dshWrapper}（可设置 DSH_BIN）" -ForegroundColor Yellow
}

# dsh-bridge.cmd 用 %~dp0dsh-bridge.py 定位同目录脚本，所以成对安装到每个目录
$bridgeTargets = @(
    $LocalBin,
    (Join-Path $DshHome "dsh-bridge")
)
foreach ($dir in $bridgeTargets) {
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
    Copy-Item -Force (Join-Path $BridgeScripts "dsh-bridge.py") (Join-Path $dir "dsh-bridge.py")
    Copy-Item -Force (Join-Path $BridgeScripts "dsh-bridge.cmd") (Join-Path $dir "dsh-bridge.cmd")
    Write-Host "[OK] 已安装自包含 dsh-bridge 对（.cmd + .py）到 $dir" -ForegroundColor Green
}

if (-not $NoPath) {
    $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
    if ($userPath -notlike "*$LocalBin*") {
        [Environment]::SetEnvironmentVariable("Path", "$userPath;$LocalBin", "User")
        Write-Host "[OK] 已将 $LocalBin 加入用户 PATH（新开终端生效）" -ForegroundColor Green
    }
}

# ---------------------------------------------------------------------------
# 3. DSH 侧：零联网秒装 / -UseDshCli / -MountDev
# ---------------------------------------------------------------------------
if (-not $SkipDesktopPlugin) {
    if ($MountDev) {
        # --- 3.0 v2 兼容：源码 + cordis.patch.yml file:// 挂载 ---
        Write-Host "[v2 兼容] -MountDev：以源码 + cordis.patch.yml file:// 方式挂载" -ForegroundColor Yellow
        $pluginDst = Join-Path $DshHome "plugins\anti-to-dsh-bridge"
        New-Item -ItemType Directory -Force -Path $pluginDst | Out-Null
        Copy-Item -Recurse -Force (Join-Path $PluginSrc "*") $pluginDst
        Write-Host "[OK] 已部署插件源码: $pluginDst" -ForegroundColor Green

        if (Test-Path $PatchFile) {
            $bakFile = Backup-File $PatchFile
            $raw = [System.IO.File]::ReadAllText($PatchFile)
            $cleaned = [regex]::Replace($raw, $LegacyPatchPattern, "")
            $pluginUri = "file:///" + ((Join-Path $pluginDst "lib\index.js") -replace '\\', '/')
            $entry = "`r`n- insert:`r`n    - id: anti-to-dsh-bridge`r`n      name: $pluginUri`r`n      inject: [sessionController, workspaceController]`r`n      config:`r`n        host: 127.0.0.1`r`n        port: $Port`r`n        mode: full`r`n        allowedWorkspaces: []`r`n        auditLog: true`r`n"
            Write-Utf8NoBom $PatchFile ($cleaned.TrimEnd() + $entry)
            Write-Host "[OK] 已将 anti-to-dsh-bridge 挂载到 $PatchFile (port=$Port)" -ForegroundColor Green
        } else {
            Write-Host "[WARN] 未找到 ${PatchFile}，请先启动一次 DSH 桌面版再重跑本脚本。" -ForegroundColor Yellow
        }
    } elseif ($UseDshCli) {
        # --- 3.1 显式走 dsh CLI：先 npm pack 出标准 .tgz Bundle ---
        Write-Host "[-UseDshCli] 构建 .tgz 并通过 dsh plugin 安装（需要 npm 与可用 CLI）" -ForegroundColor Yellow
        New-Item -ItemType Directory -Force -Path $DistDir | Out-Null
        $npm = Get-Command npm -ErrorAction SilentlyContinue
        $tgz = $null
        if ($npm) {
            Push-Location $PluginSrc
            try {
                & npm pack --pack-destination $DistDir --silent | Out-Null
            } finally {
                Pop-Location
            }
            $tgz = Get-ChildItem -Path $DistDir -Filter "anti-to-dsh-bridge-*.tgz" -ErrorAction SilentlyContinue |
                   Sort-Object LastWriteTime -Descending | Select-Object -First 1
        }
        if ($tgz) {
            Write-Host "[OK] 已构建标准 DSH Bundle: $($tgz.FullName)" -ForegroundColor Green
        } else {
            Write-Host "[WARN] 未能构建 .tgz（缺少 npm？）。可手动执行：cd `"$PluginSrc`"; npm pack" -ForegroundColor Yellow
        }

        $installed = $false
        if ($tgz -and $DshBin) {
            try {
                & $DshBin plugin --profile desktop remove anti-to-dsh-bridge 2>$null | Out-Null
                & $DshBin plugin --profile desktop add --offline $tgz.FullName 2>$null
                if ($LASTEXITCODE -ne 0) {
                    & $DshBin plugin --profile desktop add $tgz.FullName 2>$null
                }
                if ($LASTEXITCODE -eq 0) {
                    $installed = $true
                    Write-Host "[OK] 已通过 dsh CLI 安装 Bundle（profile=desktop）" -ForegroundColor Green
                } else {
                    $probe = & $DshBin plugin --help 2>$null
                    if ($LASTEXITCODE -eq 0 -and ($probe -join "`n") -match "install") {
                        & $DshBin plugin install $tgz.FullName
                        if ($LASTEXITCODE -eq 0) {
                            $installed = $true
                            Write-Host "[OK] 已通过 dsh CLI 安装 Bundle" -ForegroundColor Green
                        }
                    }
                }
            } catch {
                Write-Host "[WARN] dsh CLI 自动安装不可用：$($_.Exception.Message)" -ForegroundColor Yellow
            }
        }
        if (-not $installed) {
            Write-Host ""
            Write-Host "请手动完成 Bundle 安装（一次性）：" -ForegroundColor Cyan
            if ($tgz) {
                Write-Host "  1) 打开 DSH 桌面版 -> 插件管理 -> 安装本地 Bundle"
                Write-Host "  2) 选择: $($tgz.FullName)"
            } else {
                Write-Host "  1) 先执行 npm pack 生成 .tgz，再在 DSH 插件管理里安装"
            }
            Write-Host "  3) 启用插件 anti-to-dsh-bridge，然后重启桌面版" -ForegroundColor Cyan
            Write-Host "  （默认零联网安装不需要这一步，直接重跑不带 -UseDshCli 即可）" -ForegroundColor DarkGray
        }
    } else {
        # --- 3.2 默认：零联网秒装（复制干净文件 + 原生 JSON 注册）---
        Write-Host "[1/3] DSH 侧：复制 Bundle 干净文件到 node_modules" -ForegroundColor Cyan
        if (-not (Test-Path $ProfileDir)) {
            Write-Host "[WARN] 未找到 profile 目录 $ProfileDir" -ForegroundColor Yellow
            Write-Host "       请先启动一次 DSH 桌面版，再重跑本脚本。" -ForegroundColor Yellow
        } else {
            Copy-BundleFiles $PluginSrc $NodeModulesDst
            Write-Host "[OK] 已部署 $NodeModulesDst" -ForegroundColor Green

            Write-Host "[2/3] DSH 侧：注册 profile package.json（离线，不联网）" -ForegroundColor Cyan
            $spec = ($NodeModulesDst -replace '\\', '/')
            Register-ProfileBundle $spec | Out-Null

            Write-Host "[3/3] DSH 侧：清理 cordis.patch.yml 里残留的旧版 insert 块" -ForegroundColor Cyan
            if (Remove-LegacyPatchBlocks $PatchFile) {
                Write-Host "[OK] 已移除旧版 agy-bridge / anti-to-dsh-bridge insert 块：$PatchFile" -ForegroundColor Green
            } else {
                Write-Host "[SKIP] $PatchFile 无需清理（不存在或无残留块）" -ForegroundColor DarkGray
            }
        }
    }
}

# ---------------------------------------------------------------------------
# 4. Antigravity 侧：标准 Plugin（默认）或旧式全局 Skill
# ---------------------------------------------------------------------------
if ($Mode -eq "plugin") {
    $destPlugin = Join-Path $env:USERPROFILE ".gemini\config\plugins\anti-to-dsh"
    if (Test-Path $destPlugin) { Remove-Item -Recurse -Force $destPlugin }
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $destPlugin) | Out-Null
    Copy-Item -Recurse -Force $AgyPluginSrc $destPlugin
    Write-Host "[OK] 已安装标准 Antigravity Plugin v3.1.0: $destPlugin" -ForegroundColor Green
    Write-Host "     内嵌 CLI: $(Join-Path $destPlugin 'skills\dsh-supervisor\scripts\dsh-bridge.cmd')" -ForegroundColor DarkGray

    # 清理旧版松散 Skill，避免同名 dsh-supervisor 双份加载
    $legacySkill = Join-Path $env:USERPROFILE ".agents\skills\dsh-supervisor"
    if (Test-Path $legacySkill) {
        Remove-Item -Recurse -Force $legacySkill
        Write-Host "[OK] 已清理旧版松散 Skill: $legacySkill" -ForegroundColor Green
    }
} else {
    $destSkill = Join-Path $env:USERPROFILE ".agents\skills\dsh-supervisor"
    if (Test-Path $destSkill) { Remove-Item -Recurse -Force $destSkill }
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $destSkill) | Out-Null
    Copy-Item -Recurse -Force (Join-Path $Root "skill\dsh-supervisor") $destSkill
    Write-Host "[OK] 已安装全局 Antigravity Skill: ${destSkill}（兼容模式）" -ForegroundColor Green
}

# ---------------------------------------------------------------------------
# 5. 收尾提示
# ---------------------------------------------------------------------------
Write-Host ""
Write-Host "安装完成。接下来：" -ForegroundColor Green
Write-Host "  1) 重启一次 DSH 桌面版（让 anti-to-dsh-bridge Bundle 生效）"
Write-Host "  2) 在 DSH 聊天框输入 /anti 查看闸门状态（full / readonly / paused）"
Write-Host "  3) 在终端运行 dsh-bridge status（或插件内嵌脚本）确认桥接在线"
Write-Host ""
Write-Host "安全提示：桥接仅绑定 127.0.0.1，使用 ~/.dsh/.anti-to-dsh-token 中的随机 Bearer Token；" -ForegroundColor DarkGray
Write-Host "          /anti pause 可随时熔断，/anti readonly 可切只读，所有非 /health 请求写入 ~/.dsh/anti-to-dsh-audit.jsonl" -ForegroundColor DarkGray
