[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$Workspace,

    [string]$LuauExe = "C:\Program Files\luau\luau.EXE",
    [string]$LuauAnalyzeExe = "C:\Program Files\luau\luau-analyze.EXE",
    [string]$Label = "independent-cli",
    [string]$OutputDir = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$RunnerScript = Join-Path $PSScriptRoot "luaubench.py"

function Resolve-Python {
    foreach ($name in @("py", "python")) {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue
        if ($null -ne $cmd) {
            return $cmd.Source
        }
    }
    throw "Python executable not found (checked 'py' and 'python')."
}

function Resolve-Executable([string]$PreferredPath, [string]$CommandName) {
    if (Test-Path -LiteralPath $PreferredPath -PathType Leaf) {
        return (Resolve-Path -LiteralPath $PreferredPath).Path
    }
    $cmd = Get-Command $CommandName -ErrorAction SilentlyContinue
    if ($null -ne $cmd) {
        return $cmd.Source
    }
    throw "Executable not found: $CommandName. Check the Luau CLI path or add it to PATH."
}

function Get-SafeSegment([string]$Value, [string]$Fallback = "independent-cli") {
    $cleaned = ([regex]::Replace($Value, "[^A-Za-z0-9._-]+", "_")).Trim("._")
    if ([string]::IsNullOrEmpty($cleaned)) {
        return $Fallback
    }
    return $cleaned
}

if (-not (Test-Path -LiteralPath $Workspace -PathType Container)) {
    throw "Workspace folder not found: $Workspace"
}
$Workspace = (Resolve-Path -LiteralPath $Workspace).Path
$ModulePath = Join-Path $Workspace "project\src\ReplicatedStorage\CodeBench\InventoryService.lua"
if (-not (Test-Path -LiteralPath $ModulePath -PathType Leaf)) {
    throw "InventoryService.lua not found: $ModulePath"
}

$PythonExe = Resolve-Python
$Luau = Resolve-Executable $LuauExe "luau"
$LuauAnalyze = Resolve-Executable $LuauAnalyzeExe "luau-analyze"

if ([string]::IsNullOrWhiteSpace($OutputDir)) {
    $SafeLabel = Get-SafeSegment $Label "independent-cli"
    $RunId = Get-Date -Format "yyyyMMdd_HHmmss"
    $BaseDir = Join-Path $RepoRoot ("runs\T02_Inventory\" + $SafeLabel)
    $Candidate = Join-Path $BaseDir $RunId
    $i = 1
    while (Test-Path -LiteralPath $Candidate) {
        $Candidate = Join-Path $BaseDir ($RunId + "_" + $i)
        $i++
    }
    $OutputDir = $Candidate
}
New-Item -ItemType Directory -Force -Path $OutputDir | Out-Null
$OutputDir = (Resolve-Path -LiteralPath $OutputDir).Path

$RunnerArgs = @(
    $RunnerScript,
    "evaluate",
    "T02_Inventory",
    $Workspace,
    "--label", $Label,
    "--output-dir", $OutputDir,
    "--luau", $Luau,
    "--luau-analyze", $LuauAnalyze
)

& $PythonExe @RunnerArgs | Out-Null
$ExitCode = $LASTEXITCODE
if ($ExitCode -ne 0) {
    throw "luaubench.py evaluate failed with exit code $ExitCode"
}

$ResultPath = Join-Path $OutputDir "result.json"
if (-not (Test-Path -LiteralPath $ResultPath -PathType Leaf)) {
    throw "Expected report file was not created: $ResultPath"
}

$JsonRaw = Get-Content -LiteralPath $ResultPath -Raw -Encoding UTF8
$Result = $JsonRaw | ConvertFrom-Json

$Total = $Result.score
$HiddenScore = $Result.score_breakdown.hidden_functional
$InvariantScore = $Result.score_breakdown.invariants
$PublicScore = $Result.score_breakdown.public_regression
$StaticScore = $Result.score_breakdown.static

Write-Host "`n========================================" -ForegroundColor Cyan
Write-Host "T02 SCORE: $Total / 100" -ForegroundColor $(if ($Total -eq 100) { "Green" } else { "Yellow" })
Write-Host "Hidden: $HiddenScore / 60"
Write-Host "Invariants: $InvariantScore / 20"
Write-Host "Public: $PublicScore / 10"
Write-Host "Static: $StaticScore / 10"
Write-Host "Report: $ResultPath"
Write-Host "========================================`n" -ForegroundColor Cyan
Write-Output $JsonRaw
