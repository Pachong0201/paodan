$ErrorActionPreference = 'Stop'

$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$IconSrc = Join-Path $Root 'assets\paodan_workbench.ico'
$IconDir = Join-Path $env:LOCALAPPDATA 'Paodan'
New-Item -ItemType Directory -Force -Path $IconDir | Out-Null
$Icon = Join-Path $IconDir 'paodan_workbench.ico'
if (Test-Path $IconSrc) {
    Copy-Item -Force $IconSrc $Icon
}

$Desktop = [Environment]::GetFolderPath('Desktop')
$ShortcutPath = Join-Path $Desktop '报社爆料筛选操作台.lnk'
$shell = New-Object -ComObject WScript.Shell
$sc = $shell.CreateShortcut($ShortcutPath)

if ($Root -match '^\\\\wsl(?:\.localhost)?\\([^\\]+)\\(.+)$') {
    # WSL 路径：通过 wsl.exe 启动
    $Distro = $Matches[1]
    $rel = $Matches[2] -replace '\\', '/'
    $ProjectWsl = '/' + $rel.TrimStart('/')
    $sc.TargetPath = Join-Path $env:SystemRoot 'System32\wsl.exe'
    $sc.Arguments = "-d $Distro -e bash -lc `"cd '$ProjectWsl' && if [ -x .venv/bin/python ]; then .venv/bin/python scripts/open_workbench.py; else python3 scripts/open_workbench.py; fi`""
    $sc.WorkingDirectory = $env:USERPROFILE
    $sc.Description = '报社爆料筛选操作台 (WSL)'
    $modeLabel = "WSL ($Distro) -> $ProjectWsl"
} else {
    # 原生 Windows 路径：直接启动项目根目录的 open_workbench.bat
    $Launcher = Join-Path $Root 'open_workbench.bat'
    if (-not (Test-Path $Launcher)) {
        throw "未找到启动脚本：$Launcher"
    }
    $sc.TargetPath = $Launcher
    $sc.Arguments = ''
    $sc.WorkingDirectory = $Root
    $sc.Description = '报社爆料筛选操作台（双击启动本地工作台）'
    $modeLabel = "Windows -> $Launcher"
}

if (Test-Path $Icon) {
    $sc.IconLocation = "$Icon,0"
}
$sc.Save()

Write-Host "[OK] 已创建桌面快捷方式：$ShortcutPath"
Write-Host "     启动方式: $modeLabel"
