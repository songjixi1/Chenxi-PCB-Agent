<#
.SYNOPSIS
安装星罗引 Skill。
.PARAMETER Target
-Target all 仅安装 codex、dsh（deepseek）、workbuddy。其他宿主请单独指定 -Target claude 或 -Target antigravity。
.PARAMETER Python
新建环境使用的 64 位 Python 3.11 或 3.12 完整路径。
#>
param(
    [ValidateSet('', 'codex', 'dsh', 'deepseek', 'workbuddy', 'claude', 'antigravity', 'all')]
    [string]$Target = '',
    [string]$SkillsRoot = '',
    [string]$Python = '',
    [string]$SharedRuntime = '',
    [string]$PersonalHome = (Join-Path $HOME 'Documents\EDA-Assistant'),
    [string]$Library = ''
)
$ErrorActionPreference = 'Stop'

function Find-CompatiblePython([string]$Python) {
    $choices = @(
        @{Exe = 'python.exe'; Flags = @()}
        @{Exe = 'py.exe'; Flags = @('-3.12')}
        @{Exe = 'py.exe'; Flags = @('-3.11')}
    )
    if ($Python) { $choices = @(@{Exe = $Python; Flags = @()}) }
    foreach ($choice in $choices) {
        $app = Get-Command $choice.Exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $app) { continue }
        $choice.Exe = $app.Source
        $flags = $choice.Flags
        try { & $choice.Exe @flags -I -c 'import sys; sys.exit(sys.version_info[:2] not in [(3,11),(3,12)] or sys.maxsize < 2**32)' 2>$null } catch { continue }
        if ($LASTEXITCODE -eq 0) { return $choice }
    }
    throw '需要 64 位 Python 3.11 或 3.12。可加 -Python 指定 python.exe 的完整路径。'
}

function Resolve-TargetRoots([string]$targetName, [string]$customRoot) {
    if ($customRoot) { return @($customRoot) }
    $codexRoot = if ($env:CODEX_HOME) { Join-Path $env:CODEX_HOME 'skills' } else { Join-Path $HOME '.codex\skills' }
    $dshRoot = if ($env:DSH_HOME) { Join-Path $env:DSH_HOME 'skills' } else { Join-Path $HOME '.dsh\skills' }
    $wbRoot = Join-Path $HOME '.workbuddy-ai\skills'
    $claudeRoot = Join-Path $HOME '.claude\skills'
    $agyRoot = Join-Path $HOME '.gemini\antigravity\skills'
    switch ($targetName.ToLowerInvariant()) {
        ''            { return @($codexRoot) }
        'codex'       { return @($codexRoot) }
        'dsh'         { return @($dshRoot) }
        'deepseek'    { return @($dshRoot) }
        'workbuddy'   { return @($wbRoot) }
        'claude'      { return @($claudeRoot) }
        'antigravity' { return @($agyRoot) }
        'all'         { return @($codexRoot, $dshRoot, $wbRoot) }
        default       { throw "不支持的安装目标：$targetName" }
    }
}

# .NET 文件接口使用进程工作目录，先按 PowerShell 当前位置解析相对路径。
$roots = @(Resolve-TargetRoots $Target $SkillsRoot | ForEach-Object {
    $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($_)
})
$wheel = @(Get-ChildItem -LiteralPath $PSScriptRoot -File -Filter 'eda_agent_local-*.whl')
if ($wheel.Count -ne 1) { throw '需要唯一的本地安装包' }

function Read-ManagedFiles([string]$path) {
    $files = @{}
    $manifest = [IO.File]::ReadAllText($path) | ConvertFrom-Json
    foreach ($entry in $manifest.PSObject.Properties) {
        $files[$entry.Name] = $entry.Value
    }
    return $files
}

# Windows PowerShell 从其他宿主启动时，默认模块目录可能不在搜索路径中。
function Get-ManagedReferenceSha256([string]$Path) {
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $stream = [System.IO.File]::OpenRead($Path)
        try {
            return [System.BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-', '')
        } finally {
            $stream.Dispose()
        }
    } finally {
        $sha.Dispose()
    }
}

function Remove-ObsoleteReferences([string]$folder, [hashtable]$old, [hashtable]$current) {
    if (-not $old.Count -or -not (Test-Path -LiteralPath $folder)) { return }
    # 只枚举本层实际文件，绝不将清单中的路径拼接为删除目标。
    foreach ($file in Get-ChildItem -LiteralPath $folder -File -Force) {
        $key = 'references/' + $file.Name
        if ($file.Extension -ne '.md' -or $current.ContainsKey($key) -or
            -not $old.ContainsKey($key) -or ($file.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            continue
        }
        if ((Get-ManagedReferenceSha256 -Path $file.FullName) -eq $old[$key]) {
            Remove-Item -LiteralPath $file.FullName
        } else {
            Write-Warning "保留用户修改过的旧参考文件 $($file.FullName)"
        }
    }
}

Write-Output '-Target all 仅包含 codex、dsh（deepseek）、workbuddy。其他宿主请单独指定 -Target claude 或 -Target antigravity。'
$source = Join-Path $PSScriptRoot 'eda-hardware-agent'
$current = Read-ManagedFiles (Join-Path $source 'managed-files.json')
if (-not $current.ContainsKey('SKILL.md')) { throw '安装包托管文件清单不完整' }
$previous = @{}
$exe = ''
if ($SharedRuntime) {
    if (-not (Test-Path -LiteralPath $SharedRuntime -PathType Leaf)) { throw "指定的共享运行环境缺失：$SharedRuntime" }
    $exe = (Resolve-Path -LiteralPath $SharedRuntime).Path
}

# 所有宿主预检通过后才允许改动任一环境；共享环境也不能掩盖登记损坏。
foreach ($root in $roots) {
    $destination = Join-Path $root 'eda-hardware-agent'
    $previous[$root] = @{}
    if (-not (Test-Path -LiteralPath $destination)) { continue }
    $rtPath = Join-Path $destination 'runtime.txt'
    if (-not (Test-Path -LiteralPath $rtPath -PathType Leaf)) {
        throw "目标 Skill 存在但缺少安装登记 runtime.txt，停止以防覆盖：$destination"
    }
    $cand = [IO.File]::ReadAllText($rtPath).Trim().Trim([char]0xFEFF).Trim()
    if (-not $cand -or -not (Test-Path -LiteralPath $cand -PathType Leaf)) {
        throw "既有隔离环境缺失：$rtPath -> $cand"
    }
    if (-not $exe) { $exe = (Resolve-Path -LiteralPath $cand).Path }
    $refs = Join-Path $destination 'references'
    if ((Test-Path -LiteralPath $refs) -and
        ((Get-Item -LiteralPath $refs -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "参考目录为链接，停止以防误改：$refs"
    }
    $manifest = Join-Path $destination 'managed-files.json'
    if (Test-Path -LiteralPath $manifest -PathType Leaf) {
        $previous[$root] = Read-ManagedFiles $manifest
    }
}
if ($exe) {
    $null = Find-CompatiblePython $exe
} else {
    $base = Find-CompatiblePython $Python
    $flags = $base.Flags
    $runtimeParent = Split-Path $roots[0] -Parent
    New-Item -ItemType Directory -Path $runtimeParent -Force | Out-Null
    $runtime = Join-Path $runtimeParent ('eda-runtime-' + [guid]::NewGuid().ToString('N').Substring(0,8))
    & $base.Exe @flags -I -X utf8 -m venv $runtime
    if ($LASTEXITCODE -ne 0) { throw '建立独立 Python 环境失败' }
    $exe = Join-Path $runtime 'Scripts\python.exe'
}

& $exe -I -m pip install --disable-pip-version-check --upgrade $wheel[0].FullName
if ($LASTEXITCODE -ne 0) { throw "安装依赖失败，已保留环境 $exe" }
& $exe -I -m pip install --disable-pip-version-check --force-reinstall --no-deps $wheel[0].FullName
if ($LASTEXITCODE -ne 0) { throw "刷新本地包失败，已保留环境 $exe" }

New-Item -ItemType Directory -Path $PersonalHome -Force | Out-Null
$installArgs = @('-I', '-m', 'eda_agent.cli.local', 'init', '--install')
if ($Library) { $installArgs += @('--source', $Library) }
$oldHome = $env:EDA_AGENT_HOME
try {
    $env:EDA_AGENT_HOME = (Resolve-Path -LiteralPath $PersonalHome).Path
    & $exe @installArgs
    if ($LASTEXITCODE -ne 0) { throw '绑定唯一已有复用库失败；存在重名时请用 -Library 指定准确路径' }
} finally {
    if ($null -eq $oldHome) { Remove-Item Env:EDA_AGENT_HOME -ErrorAction SilentlyContinue }
    else { $env:EDA_AGENT_HOME = $oldHome }
}

& $exe -I -m eda_agent.cli.local --help | Out-Null
if ($LASTEXITCODE -ne 0) { throw '安装校验失败' }

foreach ($root in $roots) {
    $destination = Join-Path $root 'eda-hardware-agent'
    New-Item -ItemType Directory -Path $destination -Force | Out-Null
    $refs = Join-Path $destination 'references'
    New-Item -ItemType Directory -Path $refs -Force | Out-Null
    Copy-Item -LiteralPath (Join-Path $source 'SKILL.md') -Destination $destination -Force
    Get-ChildItem -LiteralPath (Join-Path $source 'references') -File -Filter '*.md' |
        Copy-Item -Destination $refs -Force
    Remove-ObsoleteReferences $refs $previous[$root] $current
    Copy-Item -LiteralPath (Join-Path $source 'managed-files.json') -Destination $destination -Force
    $rtPath = Join-Path $destination 'runtime.txt'
    [IO.File]::WriteAllText($rtPath, $exe, [Text.UTF8Encoding]::new($false))
    Write-Output "Skill 安装在 $destination"
}
Write-Output "Python 路径为 $exe"
Write-Output "个人目录为 $PersonalHome"
