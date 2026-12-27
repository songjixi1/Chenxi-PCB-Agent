param(
    [ValidateSet('', 'codex', 'dsh', 'deepseek', 'workbuddy', 'claude', 'antigravity', 'all')]
    [string]$Target = '',
    [string]$SkillsRoot = '',
    [string]$Python = 'python',
    [string]$SharedRuntime = '',
    [string]$PersonalHome = (Join-Path $HOME 'Documents\EDA-Assistant'),
    [string]$Library = ''
)
$ErrorActionPreference = 'Stop'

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

$roots = @(Resolve-TargetRoots $Target $SkillsRoot)
$wheel = @(Get-ChildItem -LiteralPath $PSScriptRoot -Filter 'eda_agent_local-*.whl')
if ($wheel.Count -ne 1) { throw '需要唯一的本地安装包' }

# 优先复用显式传入的共享运行环境，其次复用首个已存在 runtime.txt 的目标，否则创建单一独立 venv。
$exe = ''
if ($SharedRuntime) {
    if (-not (Test-Path -LiteralPath $SharedRuntime)) { throw "指定的共享运行环境缺失：$SharedRuntime" }
    $exe = (Resolve-Path -LiteralPath $SharedRuntime).Path
}
if (-not $exe) {
    foreach ($root in $roots) {
        $rtFile = Join-Path (Join-Path $root 'eda-hardware-agent') 'runtime.txt'
        if (Test-Path -LiteralPath $rtFile) {
            $cand = (Get-Content -LiteralPath $rtFile -Raw).Trim()
            if (Test-Path -LiteralPath $cand) {
                $exe = $cand
                break
            }
            throw "既有隔离环境缺失：$cand"
        }
    }
}
if (-not $exe) {
    foreach ($root in $roots) {
        $destCheck = Join-Path $root 'eda-hardware-agent'
        if (Test-Path -LiteralPath $destCheck) {
            throw "目标 Skill 存在但缺少安装登记，停止以防覆盖：$destCheck"
        }
    }
    & $Python -I -c "import sys;sys.exit(0 if (3,11)<=sys.version_info[:2]<(3,13) else 1)"
    if ($LASTEXITCODE -ne 0) { throw '需要 Python 3.11 或 3.12' }
    $runtimeParent = Split-Path $roots[0] -Parent
    New-Item -ItemType Directory -Path $runtimeParent -Force | Out-Null
    $runtime = Join-Path $runtimeParent ('eda-runtime-' + [guid]::NewGuid().ToString('N').Substring(0,8))
    & $Python -I -m venv $runtime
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
    Copy-Item -Path (Join-Path $PSScriptRoot 'eda-hardware-agent\*') -Destination $destination -Recurse -Force
    Set-Content -LiteralPath (Join-Path $destination 'runtime.txt') -Value $exe -Encoding UTF8
    Write-Output "Skill 安装在 $destination"
}
Write-Output "Python 路径为 $exe"
Write-Output "个人目录为 $PersonalHome"
