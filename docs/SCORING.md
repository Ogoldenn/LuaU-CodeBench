# Scoring — Local Luau CLI Tasks (`T01_Cooldown`, `T02_Inventory`)

Primary score (100 points):

- 60 points — hidden functional tests
- 20 points — task-specific invariants
- 10 points — public regression tests
- 10 points — static analysis

Telemetry reported alongside score:

- hidden/public tests passed;
- syntax/type analysis status;
- API/runtime errors;
- duration and provider retry time;
- tool calls and test runs;
- input/output token usage if returned by the gateway;
- changed files and line counts;
- human intervention flag.

A run must not receive an official score if the private evaluator is unavailable or the run stopped because of a provider/runner infrastructure failure.

Both `run-model` and `evaluate` save `result.json` together with `hidden.log`, `invariants.log`, `public.log`, and `static.log` under `runs/<TASK>/<label>/<run-id>/` (ignored by Git). Use `--no-save` with `evaluate` only for dry runs.

## T03 (`T03_ServerAuthority`) — Roblox Studio runtime

See [T03 Roblox Studio Protocol](T03_ROBLOX_STUDIO_PROTOCOL.md). T03 uses:
- **Base score (100 points):** `R01`–`R10` real Roblox Studio runtime checks (10 points each).
- **Optional bonuses (+20 max, reported separately):** `B01` ForceField (`+10`), `B02` Start/Stop lifecycle (`+10`).
- **Mock pre-check (`t03-mock`):** isolated sanity check only (`studio_verified: false`); never counted as an official Studio score.
