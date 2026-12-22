# T02 independent evaluator (CLI)

This evaluator checks a completed `T02_Inventory` workspace without exposing its private tests to the model workspace. It runs with Luau CLI and `luau-analyze`; Roblox Studio is not required.

## Install

Extract this package into the **LuaU-CodeBench repository root**. The `private-evaluator/` directory is already excluded by the repository `.gitignore` in v0.3.0. Do not add its contents to a public commit.

## Run from PowerShell

From the repository root, use either the unified Python CLI evaluator:

```powershell
py .\tools\luaubench.py evaluate T02_Inventory "$env:TEMP\LuauCodeBench-T02-Gemini38" --label independent-cli
```

or the compatible PowerShell wrapper (which delegates scoring to `tools\luaubench.py`):

```powershell
.\tools\evaluate_t02.ps1 -Workspace "$env:TEMP\LuauCodeBench-T02-Gemini38"
```

The script expects this module in the workspace:

```text
project\src\ReplicatedStorage\CodeBench\InventoryService.lua
```

The script uses these default executables:

```text
C:\Program Files\luau\luau.EXE
C:\Program Files\luau\luau-analyze.EXE
```

Override them when necessary:

```powershell
.\tools\evaluate_t02.ps1 `
  -Workspace "$env:TEMP\LuauCodeBench-T02-Gemini38" `
  -LuauExe "C:\Program Files\luau\luau.EXE" `
  -LuauAnalyzeExe "C:\Program Files\luau\luau-analyze.EXE"
```

## Score breakdown

- 60 points: six independent hidden functional groups.
- 20 points: four invariant checks, including a deterministic reference-model sequence.
- 10 points: standalone CLI translation of the task's public regression test.
- 10 points: static analysis of `InventoryService.lua`.

Output is saved under `runs/T02_Inventory/independent-cli/<run-id>/` with `result.json`, `hidden.log`, `invariants.log`, `public.log`, and `static.log` (the `runs/` directory is ignored by Git). Both entrypoints copy the target project into an ASCII temporary directory before invoking `luau.exe` and `luau-analyze.exe`, so Windows paths containing Cyrillic characters are supported safely.

## Scope and limitation

This is a local Luau CLI evaluator for the T02 service contract. It does not test Roblox DataModel integration, networking, persistence, UI, or Roblox Studio behavior. The task contract does not define exact failure semantics for malformed constructor definitions, so those inputs are not assigned score in this evaluator.
