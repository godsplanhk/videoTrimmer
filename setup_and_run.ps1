$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$VenvDir = Join-Path $ScriptDir ".venv"
$ReqFile = Join-Path $ScriptDir "requirements.txt"
$PyScript = Join-Path $ScriptDir "trim_and_upload.py"
$UiScript = Join-Path $ScriptDir "ui.py"
$DepsStamp = Join-Path $VenvDir ".deps_sha256"

$SetupOnly = $false
$InstallSysDeps = $false
$RunUi = $false
$PassArgs = @()

foreach ($arg in $args) {
    if ($arg -eq "--setup-only") {
        $SetupOnly = $true
    } elseif ($arg -eq "--install-system-deps") {
        $InstallSysDeps = $true
    } elseif ($arg -eq "--ui") {
        $RunUi = $true
    } else {
        $PassArgs += $arg
    }
}

function Write-Log {
    param([string]$Message)
    Write-Host "[videoTrimmer] $Message"
}

function Write-Err {
    param([string]$Message)
    Write-Host "[videoTrimmer] ERROR: $Message" -ForegroundColor Red
}

function Refresh-PathEnv {
    $machinePath = [System.Environment]::GetEnvironmentVariable("Path", "Machine")
    $userPath = [System.Environment]::GetEnvironmentVariable("Path", "User")
    $env:Path = "$machinePath;$userPath"
}

function Find-HostPython {
    foreach ($candidate in @("python", "python3")) {
        $cmd = Get-Command $candidate -ErrorAction SilentlyContinue
        if ($cmd) {
            try {
                & $cmd.Source --version *> $null
                if ($LASTEXITCODE -eq 0) {
                    return @($cmd.Source)
                }
            } catch {}
        }
    }
    $pyLauncher = Get-Command "py" -ErrorAction SilentlyContinue
    if ($pyLauncher) {
        try {
            & $pyLauncher.Source -3 --version *> $null
            if ($LASTEXITCODE -eq 0) {
                return @($pyLauncher.Source, "-3")
            }
        } catch {}
    }
    return $null
}

function Install-MissingTool {
    param([string]$ToolName)
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        if ($ToolName -eq "ffmpeg") {
            winget install --id Gyan.FFmpeg -e --accept-source-agreements --accept-package-agreements
        } elseif ($ToolName -eq "python") {
            winget install --id Python.Python.3.12 -e --accept-source-agreements --accept-package-agreements
        }
        Refresh-PathEnv
        return
    }
    if (Get-Command choco -ErrorAction SilentlyContinue) {
        if ($ToolName -eq "ffmpeg") {
            choco install ffmpeg -y
        } elseif ($ToolName -eq "python") {
            choco install python -y
        }
        Refresh-PathEnv
        return
    }
    if (Get-Command scoop -ErrorAction SilentlyContinue) {
        if ($ToolName -eq "ffmpeg") {
            scoop install ffmpeg
        } elseif ($ToolName -eq "python") {
            scoop install python
        }
        Refresh-PathEnv
        return
    }
    throw "No supported Windows package manager (winget, choco, scoop) found. Please install $ToolName manually."
}

function Resolve-VenvPython {
    $winPy = Join-Path $VenvDir "Scripts\python.exe"
    $unixPy = Join-Path $VenvDir "bin/python"
    if (Test-Path $winPy) { return $winPy }
    if (Test-Path $unixPy) { return $unixPy }
    throw "Could not find python executable inside $VenvDir"
}

# 1. Check system dependencies
$missingFfmpeg = (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) -or (-not (Get-Command ffprobe -ErrorAction SilentlyContinue))
$HostPython = Find-HostPython
$missingPython = ($null -eq $HostPython)

if ($missingFfmpeg -or $missingPython) {
    if ($InstallSysDeps) {
        if ($missingFfmpeg) {
            Write-Log "Installing ffmpeg..."
            Install-MissingTool "ffmpeg"
        }
        if ($missingPython) {
            Write-Log "Installing Python..."
            Install-MissingTool "python"
            $HostPython = Find-HostPython
        }
        if ((-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) -or ($null -eq $HostPython)) {
            Write-Err "Dependencies were installed, but PATH has not refreshed yet. Open a new PowerShell window and re-run."
            exit 1
        }
    } else {
        $missingList = @()
        if ($missingFfmpeg) { $missingList += "ffmpeg/ffprobe" }
        if ($missingPython) { $missingList += "python" }
        Write-Err "Missing required system tools: $($missingList -join ', ')"
        Write-Err "Install them manually (e.g. 'winget install Gyan.FFmpeg') or re-run with --install-system-deps."
        exit 1
    }
}

# 2. Setup virtual environment
if (-not (Test-Path $VenvDir)) {
    Write-Log "Creating virtual environment in $VenvDir..."
    if (Get-Command uv -ErrorAction SilentlyContinue) {
        & uv venv $VenvDir
    } elseif ($HostPython.Count -gt 1) {
        & $HostPython[0] $HostPython[1] -m venv $VenvDir
    } else {
        & $HostPython[0] -m venv $VenvDir
    }
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

$VenvPython = Resolve-VenvPython

# 3. Install Python dependencies if requirements.txt changed
$ReqHash = (Get-FileHash -Path $ReqFile -Algorithm SHA256).Hash.ToLower()
$CurrentHash = ""
if (Test-Path $DepsStamp) {
    $CurrentHash = (Get-Content -Path $DepsStamp -Raw).Trim().ToLower()
}

if ($ReqHash -ne $CurrentHash) {
    Write-Log "Installing Python dependencies from $ReqFile..."
    if (Get-Command uv -ErrorAction SilentlyContinue) {
        & uv pip install --python $VenvPython -r $ReqFile
    } else {
        & $VenvPython -m pip install --upgrade pip
        & $VenvPython -m pip install -r $ReqFile
    }
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    Set-Content -Path $DepsStamp -Value $ReqHash -NoNewline
}

if ($SetupOnly) {
    Write-Log "Environment ready at $VenvDir."
    exit 0
}

if ($RunUi) {
    & $VenvPython $UiScript @PassArgs
    exit $LASTEXITCODE
}

if ($PassArgs.Count -eq 0) {
    & $VenvPython $PyScript --help
    exit $LASTEXITCODE
}

& $VenvPython $PyScript @PassArgs
exit $LASTEXITCODE
