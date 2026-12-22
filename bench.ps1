$ErrorActionPreference = "Stop"
$RunnerScript = Join-Path $PSScriptRoot "tools\luaubench.py"

$PythonExe = $null
foreach ($candidate in @("py", "python")) {
    $cmd = Get-Command $candidate -ErrorAction SilentlyContinue
    if ($null -ne $cmd) {
        $PythonExe = $cmd.Source
        break
    }
}
if ($null -eq $PythonExe) {
    throw "Python executable not found (checked 'py' and 'python')."
}

& $PythonExe $RunnerScript @args
exit $LASTEXITCODE
