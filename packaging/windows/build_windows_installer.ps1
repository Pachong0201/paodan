param(
    [string]$Version = "5.1.0"
)

$ErrorActionPreference = 'Stop'
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Root = Split-Path -Parent (Split-Path -Parent $ScriptDir)
Set-Location $Root

Write-Host "============================================"
Write-Host "构建 Windows 安装包: Paodan Workbench v$Version"
Write-Host "============================================"

$PyCmd = $null
if (Test-Path ".venv\Scripts\python.exe") {
    $PyCmd = ".venv\Scripts\python.exe"
} elseif (Get-Command py -ErrorAction SilentlyContinue) {
    $PyCmd = "py"
} elseif (Get-Command python -ErrorAction SilentlyContinue) {
    $PyCmd = "python"
} else {
    throw "未找到 Python 3.11+ 环境。"
}

Write-Host "[1/5] 安装/校验打包依赖 PyInstaller..."
if ($PyCmd -eq "py") {
    & py -3 -m pip install -r requirements.txt pyinstaller
} else {
    & $PyCmd -m pip install -r requirements.txt pyinstaller
}

Write-Host "[2/5] 使用 PyInstaller 打包桌面程序..."
if ($PyCmd -eq "py") {
    & py -3 -m PyInstaller --clean --noconfirm "packaging\windows\paodan_workbench.spec"
} else {
    & $PyCmd -m PyInstaller --clean --noconfirm "packaging\windows\paodan_workbench.spec"
}
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller 打包失败。"
}

$ExePath = Join-Path $Root "dist\PaodanWorkbench\PaodanWorkbench.exe"
if (-not (Test-Path $ExePath)) {
    throw "未找到打包后的可执行文件：$ExePath"
}

Write-Host "[3/5] 运行打包产物端到端自检 (--selfcheck)..."
$proc = Start-Process -FilePath $ExePath -ArgumentList "--selfcheck" -Wait -PassThru -NoNewWindow
if ($proc.ExitCode -ne 0) {
    throw "PaodanWorkbench.exe --selfcheck 失败（退出码 $($proc.ExitCode)）。"
}

$InstallerDir = Join-Path $Root "dist\installer"
New-Item -ItemType Directory -Force -Path $InstallerDir | Out-Null

Write-Host "[4/5] 打包免安装便携版 ZIP..."
$PortableZip = Join-Path $InstallerDir "Paodan_Workbench_Portable_$Version.zip"
if (Test-Path $PortableZip) {
    Remove-Item -Force $PortableZip
}
Compress-Archive -Path (Join-Path $Root "dist\PaodanWorkbench\*") -DestinationPath $PortableZip

Write-Host "[5/5] 使用 Inno Setup 编译标准安装向导 Setup.exe..."
$IsccCandidates = @(
    (Get-Command ISCC.exe -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -ErrorAction SilentlyContinue),
    (Join-Path ${env:ProgramFiles(x86)} "Inno Setup 6\ISCC.exe"),
    (Join-Path $env:ProgramFiles "Inno Setup 6\ISCC.exe")
) | Where-Object { $_ -and (Test-Path $_) }

$Iscc = $IsccCandidates | Select-Object -First 1
if (-not $Iscc) {
    throw "未找到 Inno Setup 6 (ISCC.exe)。请先安装 Inno Setup 6 或通过 choco install innosetup 安装。"
}

& $Iscc "/DAppVersion=$Version" "packaging\windows\paodan_workbench.iss"
if ($LASTEXITCODE -ne 0) {
    throw "Inno Setup 编译失败。"
}

Write-Host ""
Write-Host "[OK] 构建完成！输出文件位于：$InstallerDir"
Get-ChildItem $InstallerDir | Format-Table Name, Length, LastWriteTime
