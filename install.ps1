$ErrorActionPreference = "Stop"

$Repo = if ($env:VIDEOTRIMMER_REPO) { $env:VIDEOTRIMMER_REPO } else { "godsplanhk/videoTrimmer" }
$Branch = if ($env:VIDEOTRIMMER_BRANCH) { $env:VIDEOTRIMMER_BRANCH } else { "main" }
$InstallDir = if ($env:VIDEOTRIMMER_DIR) { $env:VIDEOTRIMMER_DIR } else { Join-Path $env:USERPROFILE "videoTrimmer" }

$ZipUrl = "https://github.com/$Repo/archive/refs/heads/$Branch.zip"
$RunId = [guid]::NewGuid().ToString("N")
$TmpZip = Join-Path $env:TEMP "videoTrimmer_$RunId.zip"
$TmpExtract = Join-Path $env:TEMP "videoTrimmer_extract_$RunId"

try {
    Write-Host "[videoTrimmer] Downloading from https://github.com/$Repo ($Branch)..." -ForegroundColor Cyan
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    Invoke-WebRequest -Uri $ZipUrl -OutFile $TmpZip -UseBasicParsing

    Write-Host "[videoTrimmer] Extracting to $InstallDir ..."
    Expand-Archive -Path $TmpZip -DestinationPath $TmpExtract -Force

    $InnerDir = Get-ChildItem -Path $TmpExtract -Directory | Select-Object -First 1
    if (-not $InnerDir) {
        throw "Downloaded archive did not contain an expected project folder."
    }

    New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
    Copy-Item -Path (Join-Path $InnerDir.FullName "*") -Destination $InstallDir -Recurse -Force
} finally {
    Remove-Item -Force $TmpZip -ErrorAction SilentlyContinue
    Remove-Item -Recurse -Force $TmpExtract -ErrorAction SilentlyContinue
}

Write-Host "[videoTrimmer] Setting up environment and launching UI..." -ForegroundColor Green
$PwshExe = (Get-Process -Id $PID).Path
$SetupScript = Join-Path $InstallDir "setup_and_run.ps1"
& $PwshExe -NoProfile -ExecutionPolicy Bypass -File $SetupScript --install-system-deps --ui
