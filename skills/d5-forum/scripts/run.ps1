# Run from any project; relative draft and upload paths stay relative to the caller.
$ErrorActionPreference = 'Stop'
$cli = Join-Path $PSScriptRoot 'd5_forum_tool.py'
$venv = $null
if ($env:LOCALAPPDATA) {
    $venv = Join-Path $env:LOCALAPPDATA 'D5ForumCLI\venv'
    $venvPython = Join-Path $venv 'Scripts\python.exe'
}

function Test-PythonVersion {
    param([string]$Exe, [string[]]$Flags)
    if (-not (Get-Command -Name $Exe -CommandType Application -ErrorAction SilentlyContinue)) {
        return $false
    }
    & $Exe @Flags -I -B -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>$null
    return ($LASTEXITCODE -eq 0)
}

$flags = @()
if ($venv -and (Test-PythonVersion $venvPython)) {
    $exe = $venvPython
} elseif (Test-PythonVersion 'py.exe' @('-3')) {
    $exe = 'py.exe'
    $flags = @('-3')
} elseif (Test-PythonVersion 'python.exe') {
    $exe = 'python.exe'
} else {
    throw 'D5 Forum requires Python 3.10 or newer (py -3 or python).'
}

if ($args.Count -gt 0 -and $args[0] -eq 'setup') {
    if ($args.Count -ne 1) { throw 'Usage: run.ps1 setup' }
    if (-not $venv) { throw 'LOCALAPPDATA is required for setup.' }
    if ($exe -ne $venvPython) {
        if (Test-Path -LiteralPath $venv) {
            throw "The existing environment is unusable. Repair or move it before setup: $venv"
        }
        & $exe @flags -I -m venv $venv
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }
    & $venvPython -I -m pip --require-virtualenv install -r (Join-Path $PSScriptRoot 'requirements.txt')
} else {
    & $exe @flags -I -B $cli @args
}
exit $LASTEXITCODE
