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
    $extra = @()
    $wingetLinks = Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Links"
    if (Test-Path $wingetLinks) {
        $extra += $wingetLinks
    }
    $parts = @($machinePath, $userPath) + $extra | Where-Object { $_ }
    $env:Path = ($parts -join ";")
}

function Find-HostPython {
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        foreach ($candidate in @("python", "python3")) {
            $cmd = Get-Command $candidate -ErrorAction SilentlyContinue
            if ($cmd -and $cmd.Source) {
                try {
                    $ver = & $cmd.Source --version 2>&1
                    if ($LASTEXITCODE -eq 0 -and ($ver -match "Python 3\.")) {
                        return @{ Exe = $cmd.Source; Args = @() }
                    }
                } catch {}
            }
        }
        $pyLauncher = Get-Command "py" -ErrorAction SilentlyContinue
        if ($pyLauncher -and $pyLauncher.Source) {
            try {
                $ver = & $pyLauncher.Source -3 --version 2>&1
                if ($LASTEXITCODE -eq 0 -and ($ver -match "Python 3\.")) {
                    return @{ Exe = $pyLauncher.Source; Args = @("-3") }
                }
            } catch {}
        }
        return $null
    } finally {
        $ErrorActionPreference = $prevEap
    }
}

function Install-MissingTool {
    param([string]$ToolName)
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        if (Get-Command winget -ErrorAction SilentlyContinue) {
            if ($ToolName -eq "ffmpeg") {
                & winget install --id Gyan.FFmpeg -e --accept-source-agreements --accept-package-agreements
            } elseif ($ToolName -eq "python") {
                & winget install --id Python.Python.3.12 -e --accept-source-agreements --accept-package-agreements
            }
            Refresh-PathEnv
            return
        }
        if (Get-Command choco -ErrorAction SilentlyContinue) {
            if ($ToolName -eq "ffmpeg") {
                & choco install ffmpeg -y
            } elseif ($ToolName -eq "python") {
                & choco install python -y
            }
            Refresh-PathEnv
            return
        }
        if (Get-Command scoop -ErrorAction SilentlyContinue) {
            if ($ToolName -eq "ffmpeg") {
                & scoop install ffmpeg
            } elseif ($ToolName -eq "python") {
                & scoop install python
            }
            Refresh-PathEnv
            return
        }
        throw "No supported Windows package manager (winget, choco, scoop) found. Please install $ToolName manually."
    } finally {
        $ErrorActionPreference = $prevEap
    }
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
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        if (Get-Command uv -ErrorAction SilentlyContinue) {
            & uv venv $VenvDir
        } elseif ($HostPython.Args.Count -gt 0) {
            & $HostPython.Exe $HostPython.Args -m venv $VenvDir
        } else {
            & $HostPython.Exe -m venv $VenvDir
        }
        $venvExit = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevEap
    }
    if ($venvExit -ne 0) { exit $venvExit }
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
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        if (Get-Command uv -ErrorAction SilentlyContinue) {
            & uv pip install --python $VenvPython -r $ReqFile
            $pipExit = $LASTEXITCODE
        } else {
            & $VenvPython -m pip install --upgrade pip
            & $VenvPython -m pip install -r $ReqFile
            $pipExit = $LASTEXITCODE
        }
    } finally {
        $ErrorActionPreference = $prevEap
    }
    if ($pipExit -ne 0) { exit $pipExit }
    Set-Content -Path $DepsStamp -Value $ReqHash -NoNewline
}

if ($SetupOnly) {
    Write-Log "Environment ready at $VenvDir."
    exit 0
}

$ErrorActionPreference = "Continue"
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8:replace"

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
