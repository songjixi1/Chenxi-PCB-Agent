param([string]$Python = '')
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

$wheels = @(Get-ChildItem -LiteralPath $PSScriptRoot -File -Filter 'eda_agent_local-*.whl')
$verify = Join-Path $PSScriptRoot 'examples\verify.py'
if ($wheels.Count -ne 1 -or -not (Test-Path -LiteralPath $verify -PathType Leaf)) {
    throw '请完整解压四例包。脚本同级应有唯一的 eda_agent_local-*.whl 和 examples\verify.py。'
}

$trial = Join-Path $PSScriptRoot '.trial'
$state = Join-Path $trial 'trial.txt'
$exe = Join-Path $trial 'Scripts\python.exe'
if (Test-Path -LiteralPath $trial) {
    if (-not (Test-Path -LiteralPath $state -PathType Leaf)) {
        throw "已有同名目录，未改动 $trial。请解压到新目录再试。"
    }
    $stage = [IO.File]::ReadAllText($state).Trim()
} else {
    $stage = 'new'
}
if ($stage -eq 'new') {
    $base = Find-CompatiblePython $Python
    if (-not (Test-Path -LiteralPath $trial)) {
        New-Item -ItemType Directory -Path $trial | Out-Null
        [IO.File]::WriteAllText($state, 'new', [Text.UTF8Encoding]::new($false))
    }
} elseif ($stage -ne $wheels[0].Name) {
    throw '试用环境与当前安装包不符，请解压到新目录再试。'
} else {
    $null = Find-CompatiblePython $exe
}

$previous = @{}
Push-Location -LiteralPath $trial
try {
    # 仅在本次运行中隔离临时文件、个人配置和 pip 缓存。
    foreach ($key in 'TEMP','TMP','TMPDIR','USERPROFILE','HOME','EDA_AGENT_HOME','PIP_CONFIG_FILE') {
        $previous[$key] = [Environment]::GetEnvironmentVariable($key)
        [Environment]::SetEnvironmentVariable($key, $trial)
    }
    $env:PIP_CONFIG_FILE = 'nul'
    if ($stage -eq 'new') {
        Write-Output '首次试跑需要 pip 联网下载依赖。只在解压目录安装试用环境。'
        $flags = $base.Flags
        & $base.Exe @flags -I -X utf8 -m venv $trial
        if ($LASTEXITCODE -ne 0) { throw "创建试用环境失败，已保留 $trial。" }
        & $exe -I -X utf8 -m pip --isolated --disable-pip-version-check --no-input --no-cache-dir install --quiet $wheels[0].FullName
        if ($LASTEXITCODE -ne 0) { throw "安装失败，已保留 $trial。请检查网络和上方错误后重试。" }
        [IO.File]::WriteAllText($state, $wheels[0].Name, [Text.UTF8Encoding]::new($false))
    }
    $stamp = (Get-Date -Format 'yyyyMMdd-HHmmss') + '-' + [guid]::NewGuid().ToString('N').Substring(0,8)
    $report = Join-Path $PSScriptRoot "四例复测-$stamp.json"
    Write-Output '正在离线复测四题，不启动嘉立创、不写入工程、不调用模型。'
    & $exe -I -X utf8 $verify --report $report | Out-Null
    $code = $LASTEXITCODE
    if (-not (Test-Path -LiteralPath $report -PathType Leaf)) {
        throw "校验器未生成报告，退出码 $code。请检查上方错误。"
    }
    Write-Output "报告位于 $report"
    Write-Output "重新查看请运行 notepad.exe `"$report`""
    $result = Get-Content -LiteralPath $report -Raw -Encoding UTF8 | ConvertFrom-Json
    $names = [ordered]@{A='布局检查'; B='电池采样'; C='接口改版'; D='历史复用'}
    foreach ($id in $names.Keys) {
        $row = $result.cases.$id
        $value = $row.observed
        $summary = if ($row.passed -ne $true) { '未通过' } else {
            switch ($id) {
                A { "通过，焊盘重叠对数 $($value.overlap_pairs -join ' → ')" }
                B { "通过，最坏输入电压 $($value.max_v) V" }
                C { "通过，引脚数 $($value.pins -join ' → ')" }
                D { "通过，复用 $($value.inherited) 件，出现歧义后保留 $($value.remaining) 件" }
            }
        }
        Write-Output "$id $($names[$id])  $summary"
    }
    if ($code -eq 0 -and $result.passed -ne $true) { $code = 1 }
} finally {
    foreach ($key in $previous.Keys) { [Environment]::SetEnvironmentVariable($key, $previous[$key]) }
    Pop-Location
}
exit $code
