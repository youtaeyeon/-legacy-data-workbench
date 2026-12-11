#requires -Version 5.1
param([switch]$SkipDependencyInstall)
$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
Push-Location $ProjectRoot
try {
    $PythonExe = (& py -3.12 -c "import sys; print(sys.executable)" 2>$null).Trim()
    if ($LASTEXITCODE -ne 0 -or -not $PythonExe) {
        throw "Python 3.12 이상이 필요합니다. Python 3.12 이상을 설치한 뒤 다시 실행하세요."
    }

    $VenvDir = Join-Path $ProjectRoot ".venv-win"
    $VenvPython = Join-Path $VenvDir "Scripts\python.exe"
    if (-not (Test-Path $VenvPython)) {
        & $PythonExe -m venv $VenvDir
        if ($LASTEXITCODE -ne 0) { throw "프로젝트 전용 Python 환경을 만들지 못했습니다." }
    }

    if (-not $SkipDependencyInstall) {
        & $VenvPython -m pip install -e ".[dev]"
        if ($LASTEXITCODE -ne 0) { throw "Python 의존성 설치에 실패했습니다." }
    }

    $env:QT_QPA_PLATFORM = "offscreen"
    & $VenvPython -m pytest -q
    if ($LASTEXITCODE -ne 0) { throw "테스트가 통과하지 않아 패키징을 중단했습니다." }
    Remove-Item Env:QT_QPA_PLATFORM -ErrorAction SilentlyContinue

    $DistPath = Join-Path $ProjectRoot "dist-win"
    $WorkPath = Join-Path $ProjectRoot "build-win"
    $PackageDir = Join-Path $DistPath "marketing_dashboard"
    & $VenvPython -m PyInstaller --noconfirm --clean --distpath $DistPath --workpath $WorkPath hospital-marketing.spec
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller 패키징에 실패했습니다." }

    $Executable = Join-Path $DistPath "marketing_dashboard\marketing_dashboard.exe"
    $InternalDir = Join-Path $PackageDir "_internal"
    if (-not (Test-Path $Executable)) { throw "EXE 파일이 생성되지 않았습니다: $Executable" }
    if (-not (Test-Path $InternalDir)) { throw "필수 런타임 폴더(_internal)가 생성되지 않았습니다: $InternalDir" }

    $ForbiddenFiles = Get-ChildItem -Path $PackageDir -Recurse -File -Force | Where-Object {
        $_.Name -in @(".env", "settings.json", "app.db", "demo-settings.json", "demo-settings-win.json") -or
        $_.Extension -in @(".db", ".sqlite", ".sqlite3", ".log")
    }
    if ($ForbiddenFiles) {
        $Names = ($ForbiddenFiles | ForEach-Object { $_.FullName }) -join ", "
        throw "배포 패키지에 로컬 데이터 또는 비밀 파일이 포함되었습니다: $Names"
    }

    $Version = (& $VenvPython -c "import tomllib;print(tomllib.load(open('pyproject.toml','rb'))['project']['version'])").Trim()
    if ($LASTEXITCODE -ne 0 -or -not $Version) {
        throw "pyproject.toml에서 버전을 읽지 못했습니다."
    }
    $ZipPath = Join-Path $DistPath "marketing_dashboard-v$Version-win64.zip"
    Compress-Archive -Path $PackageDir -DestinationPath $ZipPath -Force
    if (-not (Test-Path $ZipPath)) { throw "전달용 ZIP 파일이 생성되지 않았습니다: $ZipPath" }

    Write-Output "Windows 앱 생성 완료: $Executable"
    Write-Output "전달용 ZIP 생성 완료: $ZipPath"
}
finally {
    Remove-Item Env:QT_QPA_PLATFORM -ErrorAction SilentlyContinue
    Pop-Location
}
