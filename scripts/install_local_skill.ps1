param(
    [string]$SkillsRoot = $(if ($env:CODEX_HOME) { Join-Path $env:CODEX_HOME 'skills' } else { Join-Path $HOME '.codex\skills' }),
    [string]$Python = 'python'
)
$ErrorActionPreference = 'Stop'
$destination = Join-Path $SkillsRoot 'eda-hardware-agent'
if (Test-Path -LiteralPath $destination) { throw "目标 Skill 已存在，停止以防覆盖。$destination" }
$wheel = @(Get-ChildItem -LiteralPath $PSScriptRoot -Filter 'eda_agent_local-*.whl')
if ($wheel.Count -ne 1) { throw '需要唯一的本地安装包' }
& $Python -I -c "import sys;sys.exit(0 if (3,11)<=sys.version_info[:2]<(3,13) else 1)"
if ($LASTEXITCODE -ne 0) { throw '需要 Python 3.11 或 3.12' }
$runtime = Join-Path (Split-Path $SkillsRoot -Parent) ('eda-runtime-' + [guid]::NewGuid().ToString('N').Substring(0,8))
& $Python -I -m venv $runtime
if ($LASTEXITCODE -ne 0) { throw '建立独立 Python 环境失败' }
$exe = Join-Path $runtime 'Scripts\python.exe'
& $exe -I -m pip install --disable-pip-version-check $wheel[0].FullName
if ($LASTEXITCODE -ne 0) { throw "安装依赖失败，已保留环境 $runtime" }
& $exe -I -m eda_agent.cli.local --help
if ($LASTEXITCODE -ne 0) { throw '安装校验失败' }
New-Item -ItemType Directory -Path $destination | Out-Null
Copy-Item -Path (Join-Path $PSScriptRoot 'eda-hardware-agent\*') -Destination $destination -Recurse
Set-Content -LiteralPath (Join-Path $destination 'runtime.txt') -Value $exe -Encoding UTF8
Write-Output "Skill 安装在 $destination"
Write-Output "Python 路径为 $exe"
