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

& $exe @flags -I -B $cli @args
exit $LASTEXITCODE
