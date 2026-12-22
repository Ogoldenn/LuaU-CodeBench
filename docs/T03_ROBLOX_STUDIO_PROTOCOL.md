# T03 — Roblox Studio Verification Protocol

`T03_ServerAuthority` is a **Roblox runtime** task (Tier 2). Local CLI evaluation via `evaluate T03_ServerAuthority` is intentionally disabled so a mock result can never be confused with a real Roblox Studio test.

## 1. Evidence levels (keep strictly separate)

| Mode | Command | `studio_verified` | What it proves |
|---|---|---:|---|
| Local mock pre-check | `.\bench.ps1 t03-mock <workspace>` | `false` | Fast sanity check of `CombatService.lua` logic in a mock Luau CLI environment before opening Studio |
| Roblox Studio runtime | `.\bench.ps1 t03-studio` | `true` | Real Roblox engine, `RemoteEvent`, `Humanoid`, `ForceField`, and 2-player networking behavior |
| Static analysis | diagnostic inside `t03-mock` | N/A | Syntax/lint feedback only; standalone `luau-analyze` does not include Roblox globals (`game`, `Instance`, `Player`, `RemoteEvent`) |

Never report a `t03-mock` result as an official Roblox Studio score.

## 2. Step 1 — Prepare a clean workspace

From the repository root in Windows PowerShell:

```powershell
.\bench.ps1 prepare T03_ServerAuthority "$env:TEMP\LuauCodeBench-T03-Run"
```

## 3. Step 2 — Optional local mock pre-check

Before opening Roblox Studio, run the isolated local mock suite (requires the local maintainer file `private-evaluator/tasks/T03_ServerAuthority/HiddenMockTests.luau`):

```powershell
.\bench.ps1 t03-mock "$env:TEMP\LuauCodeBench-T03-Run" --summary
```

This checks 9 core mock scenarios (`M01`–`M09`) and 2 bonus mock scenarios (`B01`–`B02`) and saves `result.json`, `mock.log`, and `static_diagnostic.log` under `runs/T03_ServerAuthority/mock-precheck/<run-id>/`.

## 4. Step 3 — Set up Roblox Studio

Place the model's code in a clean Studio place (via Rojo using `project/default.project.json` or manually):

```text
ReplicatedStorage
├── CodeBench
│   └── AbilityConfig      (ModuleScript)
└── Remotes
    └── AbilityRequest     (RemoteEvent)

ServerScriptService
└── CodeBench
    ├── CombatService      (ModuleScript)
    └── Bootstrap          (Script)
```

For testing:
1. Open **Test → Clients and Servers → Local Server (2 Players)**.
2. Ensure two player characters and test dummy rigs (one within 10 studs, one beyond 10 studs, plus a plain `Part` without a `Humanoid`) are present.
3. Optional maintainer helper: temporarily paste `private-evaluator/tasks/T03_ServerAuthority/StudioVerifier.server.lua` into `ServerScriptService` to verify `R01`–`R08`, `B01`, and basic `B02` in Output. It does **not** replace the real 2-player client `AbilityRequest:FireServer(...)` test for `R09` and `R10`.

## 5. Step 4 — Official Studio Checklist & Scoring

### Base Score (100 points)

| ID | Check | Points |
|---|---|---:|
| `R01` | `Slash` deals exact server `baseDamage` (`20`) | 10 |
| `R02` | `HeavySlash` deals exact server `baseDamage` (`40`) | 10 |
| `R03` | Spoofed `clientDamage` (e.g. `9999`) is ignored by server | 10 |
| `R04` | Unknown `abilityId` is rejected without changing health | 10 |
| `R05` | Invalid / non-humanoid / dead target is rejected | 10 |
| `R06` | Self-target (own character or descendants) is rejected | 10 |
| `R07` | Out-of-range target is rejected without changing health | 10 |
| `R08` | Cooldown blocks rapid repeat, activates only on success, and expires cleanly | 10 |
| `R09` | Cooldowns are independent per player (2 players) and per ability | 10 |
| `R10` | Public `CombatService` API preserved and real `RemoteEvent` client → server path verified | 10 |

### Optional Bonuses (reported separately, up to +20)

| ID | Check | Bonus |
|---|---|---:|
| `B01` | `ForceField` blocks damage and damage resumes after removal | +10 |
| `B02` | `Start`/`Stop` disconnects cleanly and repeated `Start` is idempotent | +10 |

Always report base score (`X/100`) and bonus (`+Y/20`) separately alongside `total_with_bonus` (`Z/120`).

## 6. Step 5 — Cleanup temporary test scripts

Before closing or saving the Studio place, remove any temporary test objects:
- `StudioVerifier` (if used)
- `T03HealthMonitor` / `T03ClientTest` (if used)
- any temporary `Start`/`Stop` test block added to `Bootstrap`

Keep only the standard `AbilityConfig`, `CombatService`, `AbilityRequest`, and normal `Bootstrap` calling `service:Start()`.

## 7. Step 6 — Record the verified Studio report

Interactive mode (recommended):

```powershell
.\bench.ps1 t03-studio
```

Or scripted mode:

```powershell
.\bench.ps1 t03-studio --model "model-name" --reasoning "high" --channel "antigravity" --pass-all-core --bonus-forcefield --bonus-lifecycle --cleaned --summary
```

Artifacts are saved under `runs/T03_ServerAuthority/<label>/<run-id>/`:
- `result.json` (`evaluation_mode: "roblox_studio_runtime"`, `studio_verified: true`)
- `studio_checklist.log` (human-readable checklist and provenance)
