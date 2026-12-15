<#
.SYNOPSIS
    从 DSH 桌面版干净卸载 anti-to-dsh-bridge 插件（v3.1.0，保留其他所有配置）。

    v3.1.0：同步双侧版本号与 v3.1.0 文档说明，兼容 Config Schema 与会话级 model 路由。

.DESCRIPTION
    依次处理：
      1) 从 %DSH_HOME%\profiles\desktop\package.json 移除
         dependencies."anti-to-dsh-bridge" 与 dsh.profile.bundles 里的 "anti-to-dsh-bridge"
      2) 删除 %DSH_HOME%\profiles\desktop\node_modules\anti-to-dsh-bridge
      3) 移除 %DSH_HOME%\profiles\desktop\cordis.patch.yml 中的
         anti-to-dsh-bridge / agy-bridge insert 块
      4) 删除旧版源码挂载目录 %DSH_HOME%\plugins\{anti-to-dsh-bridge,dsh-agy-bridge,agy-bridge}
      5) 尝试通过 dsh CLI 卸载标准 Bundle（无该子命令时打印手动步骤）
      6) 清理运行时状态 .anti-to-dsh-state.json（默认保留 token / 控制状态 / 审计日志）

    DSH CLI 自动探测顺序（无需手工指定 -DshBin）：
      1. $env:DSH_BIN
      2. 正在运行的 DeepSeek Harness 进程 -> resources\runtime\cli\bin\dsh.cmd
      3. %LOCALAPPDATA%\Programs\DeepSeek Harness\resources\runtime\cli\bin\dsh.cmd
         与 %ProgramFiles%\DeepSeek Harness\resources\runtime\cli\bin\dsh.cmd
      4. Get-Command dsh（跳过本套件写入的 ~\.local\bin\dsh.cmd，避免循环调用）

.PARAMETER RemoveControl
    同时删除 ~/.dsh/.anti-to-dsh-control.json（闸门模式记忆）。默认保留，加本开关才删除。

.PARAMETER RemoveAudit
    同时删除 ~/.dsh/anti-to-dsh-audit.jsonl（操作审计，含滚动文件 .1）。默认保留，加本开关才删除。

.PARAMETER RemoveToken
    同时删除 ~/.dsh/.anti-to-dsh-token（Bearer Token）。默认保留，加本开关才删除。

.PARAMETER RemoveAntigravityPlugin
    同时删除 Antigravity 侧标准 Plugin %USERPROFILE%\.gemini\config\plugins\anti-to-dsh。

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\uninstall-desktop-plugin.ps1
    powershell -ExecutionPolicy Bypass -File .\uninstall-desktop-plugin.ps1 -RemoveAntigravityPlugin
#>
param(
    [switch]$RemoveControl,
    [switch]$RemoveAudit,
    [switch]$RemoveToken,
    [switch]$RemoveAntigravityPlugin,
    [string]$DshBin = ""
)

$ErrorActionPreference = "Stop"

$DshHome = if ($env:DSH_HOME) { $env:DSH_HOME } else { Join-Path $env:USERPROFILE ".dsh" }
$ProfileDir = Join-Path $DshHome "profiles\desktop"
$ProfilePkg = Join-Path $ProfileDir "package.json"
$NodeModulesDst = Join-Path $ProfileDir "node_modules\anti-to-dsh-bridge"
$patchFile = Join-Path $ProfileDir "cordis.patch.yml"
$LocalBin = Join-Path $env:USERPROFILE ".local\bin"
$BundleName = "anti-to-dsh-bridge"
$LegacyPatchPattern = "(?ms)\r?\n- insert:\r?\n\s+- id: (?:anti-to-dsh-bridge|agy-bridge)\b.*?(?=(\r?\n- |\z))"

Write-Host "=== 卸载 anti-to-dsh-bridge (DSH 侧) ===" -ForegroundColor Cyan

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

function Resolve-DshBin {
    param([string]$Explicit)

    if ($Explicit -and (Test-Path $Explicit)) { return $Explicit }
    if ($env:DSH_BIN -and (Test-Path $env:DSH_BIN)) { return $env:DSH_BIN }

    try {
        $proc = Get-Process -ErrorAction SilentlyContinue |
                Where-Object { $_.ProcessName -match "DeepSeek" -and $_.Path } |
                Select-Object -First 1
        if ($proc -and $proc.Path) {
            $guess = Join-Path (Split-Path -Parent $proc.Path) "resources\runtime\cli\bin\dsh.cmd"
            if (Test-Path $guess) { return $guess }
        }
    } catch { }

    $programFiles = $env:ProgramFiles
    if (-not $programFiles) { $programFiles = "C:\Program Files" }
    foreach ($c in @(
        (Join-Path $env:LOCALAPPDATA "Programs\DeepSeek Harness\resources\runtime\cli\bin\dsh.cmd"),
        (Join-Path $programFiles "DeepSeek Harness\resources\runtime\cli\bin\dsh.cmd"),
        "C:\Program Files\DeepSeek Harness\resources\runtime\cli\bin\dsh.cmd"
    )) {
        if ($c -and (Test-Path $c)) { return $c }
    }

    $selfWrapper = Join-Path $LocalBin "dsh.cmd"
    $cmd = Get-Command dsh -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source) {
        if (($cmd.Source -ne $selfWrapper) -and (Test-Path $cmd.Source)) { return $cmd.Source }
    }
    return ""
}

# 1. 从 desktop\package.json 注销依赖与 bundles 条目
if (Test-Path $ProfilePkg) {
    Backup-File $ProfilePkg | Out-Null
    $json = $null
    try {
        $json = [System.IO.File]::ReadAllText($ProfilePkg) | ConvertFrom-Json
    } catch {
        Write-Host "[WARN] 无法解析 ${ProfilePkg}：$($_.Exception.Message)" -ForegroundColor Yellow
    }
    if ($null -ne $json) {
        $changed = $false
        if ($json.PSObject.Properties["dependencies"] -and $json.dependencies -and $json.dependencies.PSObject.Properties[$BundleName]) {
            $json.dependencies.PSObject.Properties.Remove($BundleName)
            $changed = $true
            Write-Host "[OK] 已移除 dependencies.$BundleName" -ForegroundColor Green
        }
        if ($json.PSObject.Properties["dsh"] -and $json.dsh -and
            $json.dsh.PSObject.Properties["profile"] -and $json.dsh.profile -and
            $json.dsh.profile.PSObject.Properties["bundles"]) {
            $kept = @()
            foreach ($b in @($json.dsh.profile.bundles)) {
                if ($b -is [string] -and $b -eq $BundleName) { continue }
                $kept += $b
            }
            if ($kept.Count -ne @($json.dsh.profile.bundles).Count) {
                $json.dsh.profile | Add-Member -NotePropertyName "bundles" -NotePropertyValue ([string[]]$kept) -Force
                $changed = $true
                Write-Host "[OK] 已移除 dsh.profile.bundles 里的 $BundleName" -ForegroundColor Green
            }
        }
        if ($changed) {
            $out = ConvertTo-Json -InputObject $json -Depth 10
            Write-Utf8NoBom $ProfilePkg ($out + "`r`n")
            Write-Host "[OK] 已更新 $ProfilePkg" -ForegroundColor Green
        } else {
            Write-Host "[SKIP] $ProfilePkg 中未发现 $BundleName 条目" -ForegroundColor DarkGray
        }
    }
} else {
    Write-Host "[SKIP] 未找到 $ProfilePkg" -ForegroundColor DarkGray
}

# 2. 删除离线安装的 Bundle 目录
if (Test-Path $NodeModulesDst) {
    Remove-Item -Recurse -Force $NodeModulesDst
    Write-Host "[OK] 已删除 Bundle 目录 $NodeModulesDst" -ForegroundColor Green
}

# 3. 从 cordis.patch.yml 移除 insert 块
if (Test-Path $patchFile) {
    $raw = [System.IO.File]::ReadAllText($patchFile)
    $cleaned = [regex]::Replace($raw, $LegacyPatchPattern, "")
    if ($cleaned -ne $raw) {
        Backup-File $patchFile | Out-Null
        Write-Utf8NoBom $patchFile ($cleaned.TrimEnd() + "`r`n")
        Write-Host "[OK] 已从 $patchFile 移除插件条目" -ForegroundColor Green
    } else {
        Write-Host "[SKIP] $patchFile 无插件条目" -ForegroundColor DarkGray
    }
} else {
    Write-Host "[SKIP] 未找到 $patchFile" -ForegroundColor DarkGray
}

# 4. 删除旧版源码挂载目录
foreach ($dirName in @("anti-to-dsh-bridge", "dsh-agy-bridge", "agy-bridge")) {
    $pluginDst = Join-Path $DshHome "plugins\$dirName"
    if (Test-Path $pluginDst) {
        Remove-Item -Recurse -Force $pluginDst
        Write-Host "[OK] 已删除插件目录 $pluginDst" -ForegroundColor Green
    }
}

# 5. 尝试用 dsh CLI 卸载标准 Bundle
$DshBin = Resolve-DshBin $DshBin
$bundleRemoved = $false
if ($DshBin) {
    try {
        & $DshBin plugin --profile desktop remove $BundleName 2>$null
        if ($LASTEXITCODE -eq 0) {
            $bundleRemoved = $true
            Write-Host "[OK] 已通过 dsh CLI 卸载 Bundle ${BundleName}（profile=desktop）" -ForegroundColor Green
        } else {
            $probe = & $DshBin plugin --help 2>$null
            if ($LASTEXITCODE -eq 0 -and ($probe -join "`n") -match "remove|uninstall") {
                & $DshBin plugin remove $BundleName
                if ($LASTEXITCODE -eq 0) {
                    $bundleRemoved = $true
                    Write-Host "[OK] 已通过 dsh CLI 卸载 Bundle $BundleName" -ForegroundColor Green
                }
            }
        }
    } catch {
        Write-Host "[WARN] dsh CLI 卸载不可用：$($_.Exception.Message)" -ForegroundColor Yellow
    }
}
if (-not $bundleRemoved) {
    Write-Host "[提示] 若你曾通过插件管理安装过标准 Bundle，请在 DSH 桌面版 -> 插件管理 中停用/卸载 ${BundleName}。" -ForegroundColor Cyan
}

# 6. 运行时文件
$stateFile = Join-Path $DshHome ".anti-to-dsh-state.json"
if (Test-Path $stateFile) {
    Remove-Item -Force $stateFile
    Write-Host "[OK] 已删除运行时状态 $stateFile" -ForegroundColor Green
}
$optional = @()
if ($RemoveControl) { $optional += (Join-Path $DshHome ".anti-to-dsh-control.json") }
if ($RemoveAudit)   { $optional += (Join-Path $DshHome "anti-to-dsh-audit.jsonl"); $optional += (Join-Path $DshHome "anti-to-dsh-audit.jsonl.1") }
if ($RemoveToken)   { $optional += (Join-Path $DshHome ".anti-to-dsh-token") }
foreach ($f in $optional) {
    if (Test-Path $f) {
        Remove-Item -Force $f
        Write-Host "[OK] 已删除 $f" -ForegroundColor Green
    }
}
$kept = @(".anti-to-dsh-token", ".anti-to-dsh-control.json", "anti-to-dsh-audit.jsonl") |
        Where-Object { Test-Path (Join-Path $DshHome $_) }
if ($kept) {
    Write-Host "[保留] $($kept -join ', ')（在 ${DshHome}，需要清空请加对应 -Remove* 开关）" -ForegroundColor DarkGray
}

# 7. 可选：移除 Antigravity 侧插件
if ($RemoveAntigravityPlugin) {
    $agy = Join-Path $env:USERPROFILE ".gemini\config\plugins\anti-to-dsh"
    if (Test-Path $agy) {
        Remove-Item -Recurse -Force $agy
        Write-Host "[OK] 已删除 Antigravity Plugin $agy" -ForegroundColor Green
    }
}

Write-Host ""
Write-Host "卸载完成！重启 DeepSeek Harness 桌面版后生效。" -ForegroundColor Cyan
Write-Host "注意：Antigravity 侧默认不会自动降级到 dsh headless；桥接不可用时会如实报错，需用户明确指示才降级。" -ForegroundColor DarkGray
