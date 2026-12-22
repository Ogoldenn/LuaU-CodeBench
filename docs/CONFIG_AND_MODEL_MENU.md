# Configuration and model menu

## One `.env` for every provider

Copy `.env.example` to `.env` and configure:

```dotenv
LUAUBENCH_PROVIDER=my-gateway
LUAUBENCH_BASE_URL=https://provider.example/v1
LUAUBENCH_API_KEY=your-api-key
LUAUBENCH_MODEL=model-id
LUAUBENCH_AUTH_HEADER=Authorization
LUAUBENCH_AUTH_PREFIX=Bearer
LUAUBENCH_HTTP_BACKEND=auto
LUAUBENCH_PRIVATE_TESTS_DIR=private-evaluator/tasks
```

`LUAUBENCH_PROVIDER` is a label used for result folders and metadata. It does not select a special adapter. All connection settings are universal.

The API key is stored as plaintext in `.env`; keep the file private. `.gitignore` excludes it.

## Interactive CLI

Launch the interactive menu (zero arguments works too):

```powershell
.\bench.ps1
# or directly:
py .\tools\luaubench.py
```

Menu sections:

- **Workspace & Local Evaluation:** Doctor, Prepare workspace (`T01`/`T02`/`T03`), Evaluate workspace (`T01`/`T02` with clean scorecard), View saved runs & scores.
- **T03 — Roblox Studio Workflow:** Local mock pre-check (`NOT Roblox Studio`), Record verified Roblox Studio runtime checklist (`+bonuses`).
- **Direct API Model Runner:** Configure API (`.env`), List/select model, Check API + tool calling, Run API model benchmark (`T01`/`T02`).

## Scriptable commands

```powershell
.\bench.ps1 doctor
.\bench.ps1 tasks
.\bench.ps1 runs
.\bench.ps1 evaluate T01_Cooldown <workspace-path> --summary
.\bench.ps1 evaluate T02_Inventory <workspace-path> --summary
.\bench.ps1 t03-mock <workspace-path> --summary
.\bench.ps1 t03-studio
.\bench.ps1 list-models
.\bench.ps1 select-model
.\bench.ps1 check-api
.\bench.ps1 run-model T01_Cooldown
```

CLI flags override `.env`; shell environment variables take precedence over values loaded from `.env`.

Base URL should usually end in `/v1`, not `/v1/chat/completions`.
