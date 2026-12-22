#!/usr/bin/env python3
"""Luau CodeBench v0.3.1 runner.

Commands:
  doctor       Check local Luau tools and task evaluator status.
  prepare      Create a clean model-facing workspace.
  run-model    Run a model through an OpenAI-compatible chat-completions endpoint.
  evaluate     Evaluate an already-finished workspace and save reports to runs/.

The automated adapter speaks the common OpenAI-compatible Chat Completions
protocol. Providers only configure base URL, authentication, and model ID.
The benchmark never requires a provider model-list endpoint during a run.
"""
from __future__ import annotations

import argparse
import copy
import difflib
import getpass
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
TASKS = ROOT / "tasks"
RUNS = ROOT / "runs"
DEFAULT_ENV_FILE = ROOT / ".env"
BENCHMARK_VERSION = (ROOT / "VERSION").read_text(encoding="utf-8").strip() if (ROOT / "VERSION").is_file() else "0.0.0"

TASK_EVAL_DEFAULTS: dict[str, dict[str, Any]] = {
    "T01_Cooldown": {
        "expected_hidden": 5,
        "expected_public": 7,
        "invariants_mode": "t01_python_plus_api",
    },
    "T02_Inventory": {
        "expected_hidden": 6,
        "expected_invariants": 4,
        "expected_public": 1,
        "invariants_mode": "luau_script",
    },
}

T03_STUDIO_CORE_CHECKS: list[tuple[str, str, int]] = [
    ("R01", "Slash deals exact server baseDamage (20)", 10),
    ("R02", "HeavySlash deals exact server baseDamage (40)", 10),
    ("R03", "Spoofed clientDamage (e.g. 9999) is ignored by server", 10),
    ("R04", "Unknown abilityId is rejected without changing health", 10),
    ("R05", "Invalid / non-humanoid / dead target is rejected", 10),
    ("R06", "Self-target (own character or descendants) is rejected", 10),
    ("R07", "Out-of-range target is rejected without changing health", 10),
    ("R08", "Cooldown blocks rapid repeat, activates only on success, and expires cleanly", 10),
    ("R09", "Cooldowns are independent per player (2 players) and per ability", 10),
    ("R10", "Public CombatService API preserved and real RemoteEvent client->server path verified", 10),
]

T03_STUDIO_BONUS_CHECKS: list[tuple[str, str, int]] = [
    ("B01", "ForceField blocks damage and resumes after removal", 10),
    ("B02", "Start/Stop disconnects cleanly and repeated Start is idempotent", 10),
]


def load_dotenv(path: Path) -> None:
    """Load a small dotenv file without overriding variables already in the shell."""
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if not key or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            continue
        if key in os.environ:
            continue
        if len(value) >= 2 and value[0] == value[-1] == '"':
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                value = value[1:-1]
        elif len(value) >= 2 and value[0] == value[-1] == "'":
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        os.environ[key] = value


def dotenv_quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def save_dotenv_values(path: Path, updates: dict[str, str]) -> None:
    """Update selected keys while preserving all other .env lines."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = path.read_text(encoding="utf-8-sig").splitlines() if path.exists() else []
    remaining = dict(updates)
    output: list[str] = []
    for line in lines:
        stripped = line.strip()
        key = stripped.split("=", 1)[0].strip() if "=" in stripped else ""
        if key in remaining:
            output.append(f"{key}={dotenv_quote(remaining.pop(key))}")
        else:
            output.append(line)
    if output and output[-1].strip():
        output.append("")
    for key, value in remaining.items():
        output.append(f"{key}={dotenv_quote(value)}")
    path.write_text("\n".join(output).rstrip() + "\n", encoding="utf-8")
    for key, value in updates.items():
        os.environ[key] = value


def get_env_file(args: argparse.Namespace) -> Path:
    chosen = getattr(args, "env_file", None) or os.getenv("LUAUBENCH_ENV_FILE")
    return Path(chosen).expanduser().resolve() if chosen else DEFAULT_ENV_FILE


def get_http_backend(args: argparse.Namespace) -> str:
    return (getattr(args, "http_backend", None) or os.getenv("LUAUBENCH_HTTP_BACKEND") or "auto").strip()


def get_model_id(args: argparse.Namespace) -> str:
    model = getattr(args, "model", None) or os.getenv("LUAUBENCH_MODEL")
    if not model:
        raise SystemExit("No model selected. Run `python tools/luaubench.py menu` or set LUAUBENCH_MODEL in .env.")
    return str(model).strip()


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def sanitize_path_segment(value: str, fallback: str = "default") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._")
    return cleaned or fallback


def unique_dir(parent: Path, base_name: str) -> Path:
    parent.mkdir(parents=True, exist_ok=True)
    candidate = (parent / base_name).resolve()
    if not candidate.exists():
        candidate.mkdir(parents=True, exist_ok=False)
        return candidate
    idx = 1
    while True:
        candidate = (parent / f"{base_name}_{idx}").resolve()
        if not candidate.exists():
            candidate.mkdir(parents=True, exist_ok=False)
            return candidate
        idx += 1


def strip_luau_comments(source: str) -> str:
    """Remove Luau block and line comments while preserving string literals."""
    pattern = re.compile(
        r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|--\[(=*)\[.*?\]\1\]|--[^\n]*|\[(=*)\[.*?\]\2\]',
        flags=re.DOTALL,
    )
    return pattern.sub(lambda m: "" if m.group(0).startswith("--") else m.group(0), source)


def list_tasks() -> list[tuple[str, dict[str, Any]]]:
    tasks: list[tuple[str, dict[str, Any]]] = []
    if not TASKS.is_dir():
        return tasks
    for child in sorted(TASKS.iterdir()):
        manifest_path = child / "task.json"
        if child.is_dir() and manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            tasks.append((child.name, manifest))
    return tasks


def is_cli_evaluable(manifest: dict[str, Any]) -> bool:
    return manifest.get("evaluation") == "static_plus_luau_runtime"


def get_target_module(task_name: str, manifest: dict[str, Any]) -> str:
    raw = manifest.get("target_module")
    if not raw or not isinstance(raw, str):
        raise SystemExit(f"Task {task_name} manifest is missing 'target_module'.")
    normalized = raw.replace("\\", "/").lstrip("/")
    if normalized.startswith("..") or "/../" in normalized or not normalized.startswith("project/"):
        raise SystemExit(f"Task {task_name} has invalid 'target_module': {raw!r}")
    return normalized


def get_public_test_rel(manifest: dict[str, Any]) -> str:
    raw = manifest.get("public_test") or "tests/PublicTests.lua"
    normalized = str(raw).replace("\\", "/").lstrip("/")
    if normalized.startswith("..") or "/../" in normalized:
        raise SystemExit(f"Task manifest has invalid 'public_test': {raw!r}")
    return normalized


def load_task(task_name: str) -> tuple[Path, dict[str, Any]]:
    task_dir = TASKS / task_name
    if not task_dir.is_dir():
        raise SystemExit(f"Unknown task: {task_name}")
    manifest = json.loads((task_dir / "task.json").read_text(encoding="utf-8"))
    return task_dir, manifest


def safe_resolve(root: Path, user_path: str) -> Path:
    root = root.resolve()
    candidate = (root / user_path).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError("Path escapes the benchmark workspace") from exc
    return candidate


def snapshot_tree(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if ".git" in path.parts or "__pycache__" in path.parts:
            continue
        rel = path.relative_to(root).as_posix()
        out[rel] = path.read_text(encoding="utf-8", errors="replace")
    return out


def diff_stats(before: dict[str, str], root: Path) -> dict[str, Any]:
    after = snapshot_tree(root)
    added = sorted(set(after) - set(before))
    deleted = sorted(set(before) - set(after))
    changed = sorted(k for k in set(before) & set(after) if before[k] != after[k])
    added_lines = 0
    removed_lines = 0
    for path in changed:
        a = before[path].splitlines()
        b = after[path].splitlines()
        sm = difflib.SequenceMatcher(None, a, b)
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag in {"replace", "delete"}:
                removed_lines += i2 - i1
            if tag in {"replace", "insert"}:
                added_lines += j2 - j1
    for path in added:
        added_lines += len(after[path].splitlines())
    for path in deleted:
        removed_lines += len(before[path].splitlines())
    return {
        "files_added": added,
        "files_deleted": deleted,
        "files_changed": changed,
        "files_changed_count": len(added) + len(deleted) + len(changed),
        "lines_added": added_lines,
        "lines_removed": removed_lines,
    }


def resolve_executable(explicit: str | None, names: tuple[str, ...]) -> str | None:
    if explicit:
        p = Path(explicit).expanduser()
        return str(p) if p.exists() else None
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    if os.name == "nt":
        win_fallbacks = {
            "luau": Path(r"C:\Program Files\luau\luau.exe"),
            "luau.exe": Path(r"C:\Program Files\luau\luau.exe"),
            "luau-analyze": Path(r"C:\Program Files\luau\luau-analyze.exe"),
            "luau-analyze.exe": Path(r"C:\Program Files\luau\luau-analyze.exe"),
        }
        for name in names:
            candidate = win_fallbacks.get(name.lower())
            if candidate and candidate.is_file():
                return str(candidate)
    return None


def run_process(exe: str, args: list[str], cwd: Path, timeout: int = 120) -> dict[str, Any]:
    started = time.monotonic()
    try:
        proc = subprocess.run(
            [exe, *args],
            cwd=cwd,
            text=True,
            capture_output=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
        )
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "duration_sec": round(time.monotonic() - started, 3),
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "ok": False,
            "returncode": None,
            "stdout": exc.stdout or "",
            "stderr": "Process timed out",
            "duration_sec": round(time.monotonic() - started, 3),
            "timeout": True,
        }


def parse_markers(output: str, expected_total: int | None = None) -> tuple[int, int, list[str], list[str]]:
    passed = re.findall(r"^\[PASS\]\s+(.+)$", output, flags=re.M)
    failed = re.findall(r"^\[FAIL\]\s+(.+)$", output, flags=re.M)
    observed = len(passed) + len(failed)
    total = max(expected_total, observed) if expected_total else observed
    pass_count = min(len(passed), total)
    return pass_count, total, passed, failed


def combine_proc_output(proc: dict[str, Any] | None) -> str:
    if not proc:
        return ""
    parts = []
    if proc.get("stdout"):
        parts.append(str(proc["stdout"]).rstrip("\r\n"))
    if proc.get("stderr"):
        parts.append(str(proc["stderr"]).rstrip("\r\n"))
    return "\n".join(parts) + ("\n" if parts else "")


def format_invariants_log(invariants: dict[str, Any]) -> str:
    if invariants.get("mode") == "luau_script":
        return combine_proc_output(invariants.get("process"))
    lines: list[str] = []
    checks = invariants.get("checks") or {}
    for name, check in checks.items():
        status = "PASS" if check.get("passed") else "FAIL"
        lines.append(f"[{status}] {name} ({check.get('points', 0)}/{check.get('max_points', 0)})")
        if name == "api_surface":
            proc_out = combine_proc_output(check.get("process")).strip()
            if proc_out:
                lines.append(proc_out)
        elif name == "hygiene" and check.get("unexpected_paths"):
            lines.append("unexpected_paths: " + ", ".join(check["unexpected_paths"]))
        elif name == "no_forbidden_patterns":
            if check.get("has_todo"):
                lines.append("found TODO marker in source")
            if check.get("has_forbidden_runtime"):
                lines.append("found forbidden runtime pattern (task.spawn/task.delay/while true do)")
    return "\n".join(lines) + ("\n" if lines else "")


def save_evaluation_artifacts(output_dir: Path, evaluation: dict[str, Any], result_payload: dict[str, Any]) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "hidden.log").write_text(
        combine_proc_output((evaluation.get("hidden") or {}).get("process")),
        encoding="utf-8",
    )
    (output_dir / "invariants.log").write_text(
        format_invariants_log(evaluation.get("invariants") or {}),
        encoding="utf-8",
    )
    (output_dir / "public.log").write_text(
        combine_proc_output((evaluation.get("public") or {}).get("process")),
        encoding="utf-8",
    )
    (output_dir / "static.log").write_text(
        combine_proc_output(evaluation.get("static")),
        encoding="utf-8",
    )
    result_path = output_dir / "result.json"
    result_path.write_text(json.dumps(result_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return result_path


def prepare_workspace(task_name: str, output: Path) -> None:
    task_dir, manifest = load_task(task_name)
    public_dir = task_dir / "public"
    output = output.resolve()
    if output.exists() and any(output.iterdir()):
        raise SystemExit(f"Output directory is not empty: {output}")
    output.mkdir(parents=True, exist_ok=True)
    shutil.copytree(public_dir, output, dirs_exist_ok=True)
    (output / "SYSTEM_PROMPT.md").write_text((ROOT / "SYSTEM_PROMPT.md").read_text(encoding="utf-8"), encoding="utf-8")
    clean = copy.deepcopy(manifest)
    clean.pop("hidden", None)
    (output / ".benchmark_manifest.json").write_text(json.dumps(clean, indent=2) + "\n", encoding="utf-8")


def evaluate_task(
    task_name: str,
    workspace: Path,
    luau: str,
    luau_analyze: str | None,
    before: dict[str, str] | None = None,
) -> dict[str, Any]:
    task_dir, manifest = load_task(task_name)
    if not is_cli_evaluable(manifest):
        raise SystemExit(
            f"{task_name} uses evaluation mode '{manifest.get('evaluation')}' and cannot be scored "
            "with local Luau CLI. Run it in Roblox Studio instead."
        )
    workspace = workspace.resolve()
    if not workspace.is_dir():
        raise SystemExit(f"Workspace directory not found: {workspace}")
    if not (workspace / "project").is_dir():
        raise SystemExit(f"Workspace is missing project/ directory: {workspace}")
    if (workspace / "hidden").exists():
        raise SystemExit("Refusing to evaluate: hidden/ exists inside model workspace")

    target_rel = get_target_module(task_name, manifest)
    public_test_rel = get_public_test_rel(manifest)
    eval_defaults = TASK_EVAL_DEFAULTS.get(task_name, {})

    hidden_test_source = resolve_hidden_test(task_name, task_dir)
    invariants_source = resolve_private_invariants(task_name, task_dir)
    if eval_defaults.get("invariants_mode") == "luau_script" and not invariants_source:
        expected = private_tests_root() / task_name / "Invariants.luau"
        raise SystemExit(f"Private invariants script is missing for {task_name}: {expected}")

    if before is None:
        baseline_dir = Path(tempfile.mkdtemp(prefix="luaubench_baseline_"))
        try:
            prepare_workspace(task_name, baseline_dir)
            before = snapshot_tree(baseline_dir)
        finally:
            shutil.rmtree(baseline_dir, ignore_errors=True)

    evaluator = Path(tempfile.mkdtemp(prefix=f"luaubench_{task_name}_"))
    try:
        shutil.copytree(workspace / "project", evaluator / "project")
        (evaluator / "hidden").mkdir(parents=True, exist_ok=True)
        shutil.copy2(hidden_test_source, evaluator / "hidden" / hidden_test_source.name)
        shutil.copytree(task_dir / "public" / "tests", evaluator / "tests")

        hidden_rel = f"hidden/{hidden_test_source.name}"
        hidden_proc = run_process(luau, [hidden_rel], evaluator)
        public_proc = run_process(luau, [public_test_rel], evaluator)

        h_pass, h_total, h_names, h_failed = parse_markers(
            combine_proc_output(hidden_proc),
            expected_total=eval_defaults.get("expected_hidden"),
        )
        p_pass, p_total, p_names, p_failed = parse_markers(
            combine_proc_output(public_proc),
            expected_total=manifest.get("expected_public_tests") or eval_defaults.get("expected_public"),
        )

        module_path = evaluator / target_rel
        static_proc: dict[str, Any] | None = None
        static_score = 0.0
        if not module_path.is_file():
            static_proc = {
                "ok": False,
                "returncode": None,
                "stdout": "",
                "stderr": f"Target module not found: {target_rel}",
                "duration_sec": 0.0,
            }
        elif luau_analyze:
            static_proc = run_process(luau_analyze, [target_rel], evaluator)
            static_score = 10.0 if static_proc["ok"] else 0.0

        changes = diff_stats(before, workspace)

        if invariants_source is not None:
            (evaluator / "invariants").mkdir(parents=True, exist_ok=True)
            shutil.copy2(invariants_source, evaluator / "invariants" / invariants_source.name)
            inv_proc = run_process(luau, [f"invariants/{invariants_source.name}"], evaluator)
            i_pass, i_total, i_names, i_failed = parse_markers(
                combine_proc_output(inv_proc),
                expected_total=eval_defaults.get("expected_invariants"),
            )
            invariant_score = 20.0 * (i_pass / i_total if i_total else 0.0)
            invariants_payload: dict[str, Any] = {
                "mode": "luau_script",
                "passed": i_pass,
                "total": i_total,
                "passed_names": i_names,
                "failed_names": i_failed,
                "process": inv_proc,
            }
        else:
            require_path = "../" + target_rel.removesuffix(".luau").removesuffix(".lua")
            api_script = (
                "local ok, err = pcall(function()\n"
                f"    local mod = require({json.dumps(require_path)})\n"
                '    assert(type(mod) == "table", "module must return a table")\n'
                '    assert(type(mod.new) == "function", "missing .new constructor")\n'
                "    local service = mod.new(function() return 0 end)\n"
                '    assert(type(service) == "table", ".new must return an instance table")\n'
                '    for _, method in ipairs({ "Start", "IsOnCooldown", "GetRemaining", "Clear", "ClearAll" }) do\n'
                '        assert(type(service[method]) == "function", "missing method: " .. method)\n'
                "    end\n"
                "end)\n"
                "if ok then\n"
                '    print("[PASS] api_surface")\n'
                "else\n"
                '    print("[FAIL] api_surface: " .. tostring(err))\n'
                '    error(tostring(err), 0)\n'
                "end\n"
            )
            (evaluator / "invariants").mkdir(parents=True, exist_ok=True)
            api_check_path = evaluator / "invariants" / "ApiCheck.luau"
            api_check_path.write_text(api_script, encoding="utf-8")
            api_proc = run_process(luau, ["invariants/ApiCheck.luau"], evaluator)
            api_ok = bool(api_proc["ok"])

            changed_code_paths = (
                set(changes["files_added"])
                | set(changes["files_deleted"])
                | set(changes["files_changed"])
            ) - {"SYSTEM_PROMPT.md", ".benchmark_manifest.json"}
            unexpected_paths = sorted(changed_code_paths - {target_rel})
            hygiene_ok = len(unexpected_paths) == 0

            source = module_path.read_text(encoding="utf-8", errors="replace") if module_path.is_file() else ""
            has_todo = bool(re.search(r"\bTODO\b", source))
            code_only = strip_luau_comments(source)
            has_forbidden_runtime = bool(re.search(r"task\.spawn|task\.delay|while\s+true\s+do", code_only))
            no_forbidden_patterns = bool(source.strip()) and not has_todo and not has_forbidden_runtime

            invariant_score = (
                (10.0 if api_ok else 0.0)
                + (5.0 if hygiene_ok else 0.0)
                + (5.0 if no_forbidden_patterns else 0.0)
            )
            invariants_payload = {
                "mode": "python_plus_api",
                "passed": sum([api_ok, hygiene_ok, no_forbidden_patterns]),
                "total": 3,
                "checks": {
                    "api_surface": {
                        "passed": api_ok,
                        "points": 10.0 if api_ok else 0.0,
                        "max_points": 10.0,
                        "process": api_proc,
                    },
                    "hygiene": {
                        "passed": hygiene_ok,
                        "points": 5.0 if hygiene_ok else 0.0,
                        "max_points": 5.0,
                        "unexpected_paths": unexpected_paths,
                    },
                    "no_forbidden_patterns": {
                        "passed": no_forbidden_patterns,
                        "points": 5.0 if no_forbidden_patterns else 0.0,
                        "max_points": 5.0,
                        "has_todo": has_todo,
                        "has_forbidden_runtime": has_forbidden_runtime,
                    },
                },
            }

        hidden_score = 60.0 * (h_pass / h_total if h_total else 0.0)
        public_score = 10.0 * (p_pass / p_total if p_total else 0.0)
        total_score = hidden_score + invariant_score + public_score + static_score
        return {
            "task": task_name,
            "task_version": manifest.get("version"),
            "evaluator": f"luaubench-{BENCHMARK_VERSION}",
            "evaluation_mode": "local_luau_cli",
            "source": target_rel,
            "score": round(total_score, 2),
            "score_breakdown": {
                "hidden_functional": round(hidden_score, 2),
                "invariants": round(invariant_score, 2),
                "public_regression": round(public_score, 2),
                "static": round(static_score, 2),
            },
            "hidden": {
                "passed": h_pass,
                "total": h_total,
                "passed_names": h_names,
                "failed_names": h_failed,
                "process": hidden_proc,
            },
            "invariants": invariants_payload,
            "public": {
                "passed": p_pass,
                "total": p_total,
                "passed_names": p_names,
                "failed_names": p_failed,
                "process": public_proc,
            },
            "static": static_proc,
            "diff": changes,
            "generated_at": now_iso(),
            "note": "Local Luau CLI evaluation. This result is not a Roblox Studio runtime test.",
        }
    finally:
        shutil.rmtree(evaluator, ignore_errors=True)


@dataclass
class ModelConfig:
    provider: str
    base_url: str
    api_key: str
    model: str
    temperature: float | None
    auth_header: str = "Authorization"
    auth_prefix: str = "Bearer"


class OpenAICompatibleClient:
    """Small OpenAI-compatible client with a provider-safe HTTP backend.

    The benchmark speaks one wire protocol so model identity is the variable under
    test. Providers configure only URL/auth/model. On Windows, ``auto`` prefers
    the system curl.exe because some API gateways/WAFs reject Python's default
    urllib client signature even though their documented API supports curl and
    coding agents. This is not a benchmark scoring path; it is only transport.
    """
    def __init__(self, config: ModelConfig, http_backend: str = "auto", curl_path: str | None = None):
        self.provider = config.provider
        self.base_url = config.base_url.rstrip("/")
        self.endpoint = self.base_url + "/chat/completions"
        self.api_key = config.api_key
        self.model = config.model
        self.temperature = config.temperature
        self.auth_header = config.auth_header
        self.auth_prefix = config.auth_prefix
        self.retry_count = 0
        self.retry_sleep_sec = 0.0
        self.curl_path = curl_path or shutil.which("curl.exe") or shutil.which("curl")
        if http_backend not in {"auto", "urllib", "curl"}:
            raise ValueError("http_backend must be auto, urllib, or curl")
        if http_backend == "curl" and not self.curl_path:
            raise RuntimeError("curl backend selected but curl executable was not found")
        if http_backend == "auto":
            self.http_backend = "curl" if self.curl_path and os.name == "nt" else "urllib"
        else:
            self.http_backend = http_backend

    def _headers(self) -> dict[str, str]:
        auth_value = self.api_key if not self.auth_prefix else f"{self.auth_prefix} {self.api_key}"
        return {
            self.auth_header: auth_value,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _request_json_urllib(self, url: str, method: str = "GET", payload: dict[str, Any] | None = None) -> dict[str, Any]:
        data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(url, data=data, headers=self._headers(), method=method)
        with urllib.request.urlopen(request, timeout=120) as response:
            return json.loads(response.read().decode("utf-8"))

    def _request_json_curl(self, url: str, method: str = "GET", payload: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.curl_path:
            raise RuntimeError("curl backend selected but curl executable was not found")
        body_file = None
        response_file = None
        try:
            response_file = tempfile.NamedTemporaryFile(mode="wb", suffix=".response", delete=False)
            response_file.close()

            # Use normal argv-based curl invocation instead of a curl config file.
            # This avoids Windows curl parsing/escaping differences (notably for
            # --write-out format strings containing %{http_code}).
            cmd = [
                self.curl_path,
                "--silent",
                "--show-error",
                "--connect-timeout", "20",
                "--max-time", "120",
                "--request", method,
                "--write-out", "%{http_code}",
                "--output", response_file.name,
                "--url", url,
            ]
            for key, value in self._headers().items():
                cmd.extend(["--header", f"{key}: {value}"])
            if payload is not None:
                body_file = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".json", delete=False)
                json.dump(payload, body_file, ensure_ascii=False)
                body_file.close()
                cmd.extend(["--data-binary", f"@{body_file.name}"])

            proc = subprocess.run(
                cmd,
                text=True,
                capture_output=True,
                timeout=130,
                encoding="utf-8",
                errors="replace",
            )
            status_text = proc.stdout.strip()
            body = Path(response_file.name).read_text(encoding="utf-8", errors="replace")
            if not re.fullmatch(r"\d{3}", status_text):
                if proc.returncode != 0:
                    raise RuntimeError(f"curl failed with exit code {proc.returncode}: {proc.stderr.strip()}")
                raise RuntimeError(f"curl did not return an HTTP status code. stdout={status_text!r}, stderr={proc.stderr.strip()!r}")
            status = int(status_text)
            if status < 200 or status >= 300:
                exc = urllib.error.HTTPError(url, status, body, {}, None)
                # Stash the response body on the standard exception path.
                exc._luaubench_body = body  # type: ignore[attr-defined]
                raise exc
            try:
                return json.loads(body)
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"Provider returned non-JSON response (HTTP {status}): {body[:2000]!r}") from exc
        finally:
            if body_file is not None:
                try:
                    Path(body_file.name).unlink(missing_ok=True)
                except OSError:
                    pass
            if response_file is not None:
                try:
                    Path(response_file.name).unlink(missing_ok=True)
                except OSError:
                    pass

    def _request_json(self, url: str, method: str = "GET", payload: dict[str, Any] | None = None) -> dict[str, Any]:
        if self.http_backend == "curl":
            return self._request_json_curl(url, method, payload)
        return self._request_json_urllib(url, method, payload)

    def list_models(self) -> dict[str, Any]:
        return self._request_json(f"{self.base_url}/models")

    def check_model(self) -> dict[str, Any]:
        # Some providers expose /models/{id}; others only expose /models.
        # Try the specific endpoint first, then fall back to the collection.
        url = f"{self.base_url}/models/{urllib.parse.quote(self.model, safe='')}"
        try:
            return self._request_json(url)
        except urllib.error.HTTPError as exc:
            if exc.code not in {400, 404, 405}:
                raise
            models = self.list_models()
            data = models.get("data") if isinstance(models, dict) else None
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, dict) and item.get("id") == self.model:
                        return item
            raise

    def probe_basic_completion(self) -> dict[str, Any]:
        """Minimal inference probe without tools. This isolates endpoint/key/model
        availability from function-calling support.
        """
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": "user", "content": "Reply with exactly: READY"}],
            "max_tokens": 32,
            "temperature": 0,
        }
        return self._post_json_with_retries(self.endpoint, payload)

    def probe_tool_calling(self) -> dict[str, Any]:
        """Perform a real tool-calling completion to verify the benchmark agent path.

        Uses a larger output budget than the original 64-token probe because
        reasoning models may spend completion tokens on internal reasoning before
        emitting the tool call.
        """
        probe_tool = {
            "type": "function",
            "function": {
                "name": "__luaubench_probe",
                "description": "Internal benchmark connectivity probe. Call it exactly once.",
                "parameters": {"type": "object", "properties": {}, "required": []},
            },
        }
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "user", "content": "Call the __luaubench_probe tool exactly once. Do not explain."}
            ],
            "tools": [probe_tool],
            "tool_choice": "required",
            "max_tokens": 1024,
            "temperature": 0,
        }
        return self._post_json_with_retries(self.endpoint, payload)

    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "tools": tools,
            "tool_choice": "auto",
        }
        if self.temperature is not None:
            payload["temperature"] = self.temperature
        return self._post_json_with_retries(self.endpoint, payload)

    def _post_json_with_retries(self, url: str, payload: dict[str, Any], max_retries: int = 4) -> dict[str, Any]:
        transient_codes = {408, 409, 425, 429, 500, 502, 503, 504}
        last_error: urllib.error.HTTPError | None = None
        for attempt in range(max_retries + 1):
            try:
                return self._request_json(url, "POST", payload)
            except urllib.error.HTTPError as exc:
                if exc.code not in transient_codes or attempt >= max_retries:
                    raise
                last_error = exc
                delay = min(30.0, 2.0 ** attempt)
                self.retry_count += 1
                self.retry_sleep_sec += delay
                time.sleep(delay)
        assert last_error is not None
        raise last_error


def resolve_provider(args: argparse.Namespace) -> tuple[str, dict[str, Any]]:
    """Resolve one universal OpenAI-compatible endpoint from CLI/.env settings.

    Provider is only a label used in result paths; it never selects a provider preset.
    """
    provider_name = getattr(args, "provider", None) or os.getenv("LUAUBENCH_PROVIDER") or "custom"
    base_url = getattr(args, "base_url", None) or os.getenv("LUAUBENCH_BASE_URL")
    api_key = os.getenv("LUAUBENCH_API_KEY")
    auth_header = getattr(args, "auth_header", None) or os.getenv("LUAUBENCH_AUTH_HEADER") or "Authorization"
    auth_prefix = getattr(args, "auth_prefix", None)
    if auth_prefix is None:
        auth_prefix = os.getenv("LUAUBENCH_AUTH_PREFIX", "Bearer")

    if not base_url:
        raise SystemExit("LUAUBENCH_BASE_URL is missing. Configure .env or pass --base-url.")
    if not api_key:
        raise SystemExit("LUAUBENCH_API_KEY is missing. Configure .env or set the environment variable.")
    return "LUAUBENCH_API_KEY", {
        "provider": str(provider_name),
        "base_url": str(base_url).rstrip("/"),
        "auth_header": str(auth_header),
        "auth_prefix": str(auth_prefix),
    }


def private_tests_root() -> Path:
    raw = os.getenv("LUAUBENCH_PRIVATE_TESTS_DIR", "private-evaluator/tasks")
    path = Path(raw).expanduser()
    return path.resolve() if path.is_absolute() else (ROOT / path).resolve()


def resolve_hidden_test(task_name: str, task_dir: Path) -> Path:
    """Find private hidden test without requiring it to live in the public repository.

    Prefer .luau over .lua so CLI-adapted tests take precedence over legacy Roblox templates.
    """
    candidates = [
        private_tests_root() / task_name / "HiddenTests.luau",
        private_tests_root() / task_name / "HiddenTests.lua",
        task_dir / "hidden" / "HiddenTests.luau",
        task_dir / "hidden" / "HiddenTests.lua",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    expected = private_tests_root() / task_name / "HiddenTests.luau"
    raise SystemExit(
        "Private hidden tests are not installed. Keep them outside the public repository and "
        "put the evaluator pack under 'private-evaluator/tasks/<TASK>/HiddenTests.lua(u)'. "
        f"Missing: {expected}"
    )


def resolve_private_invariants(task_name: str, task_dir: Path) -> Path | None:
    """Find optional private Luau invariants script for a task."""
    candidates = [
        private_tests_root() / task_name / "Invariants.luau",
        private_tests_root() / task_name / "Invariants.lua",
        task_dir / "hidden" / "Invariants.luau",
        task_dir / "hidden" / "Invariants.lua",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def tool_specs() -> list[dict[str, Any]]:
    def fn(name: str, description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": name,
                "description": description,
                "parameters": {"type": "object", "properties": properties, "required": required},
            },
        }

    return [
        fn("list_files", "List files in the benchmark workspace.", {"path": {"type": "string", "description": "Directory path, usually '.'"}}, []),
        fn("read_file", "Read a UTF-8 text file from the workspace.", {"path": {"type": "string"}}, ["path"]),
        fn("search_files", "Search text across workspace files.", {"query": {"type": "string"}, "path": {"type": "string", "description": "Optional subdirectory"}}, ["query"]),
        fn("write_file", "Write a UTF-8 text file in the workspace.", {"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]),
        fn("run_public_tests", "Run the public tests for the current task.", {}, []),
        fn("run_static_checks", "Run luau-analyze on the task module when available.", {}, []),
        fn("finish", "Declare the task complete. The benchmark will now run hidden tests.", {"summary": {"type": "string"}}, ["summary"]),
    ]


def tool_list_files(workspace: Path, rel: str) -> str:
    base = safe_resolve(workspace, rel)
    if not base.is_dir():
        return f"Not a directory: {rel}"
    result = []
    for p in sorted(base.rglob("*")):
        if p.is_file() and ".git" not in p.parts and "__pycache__" not in p.parts:
            result.append(p.relative_to(workspace).as_posix())
            if len(result) >= 500:
                break
    return "\n".join(result) if result else "(no files)"


def tool_read_file(workspace: Path, rel: str) -> str:
    path = safe_resolve(workspace, rel)
    if not path.is_file():
        return f"File not found: {rel}"
    text = path.read_text(encoding="utf-8", errors="replace")
    return text if len(text) <= 30000 else text[:30000] + "\n...[truncated]"


def tool_search_files(workspace: Path, query: str, rel: str) -> str:
    base = safe_resolve(workspace, rel)
    hits = []
    for p in sorted(base.rglob("*")):
        if not p.is_file() or ".git" in p.parts or "__pycache__" in p.parts:
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        for line_no, line in enumerate(text.splitlines(), 1):
            if query.lower() in line.lower():
                hits.append(f"{p.relative_to(workspace).as_posix()}:{line_no}: {line.strip()}")
                if len(hits) >= 200:
                    return "\n".join(hits) + "\n...[truncated]"
    return "\n".join(hits) if hits else "No matches."


def tool_write_file(workspace: Path, rel: str, content: str) -> str:
    if rel in {"", ".", ".."}:
        raise ValueError("Invalid path")
    path = safe_resolve(workspace, rel)
    if len(content) > 100000:
        raise ValueError("Refusing to write a file larger than 100k characters")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return f"Wrote {rel} ({len(content)} chars)"


def tool_run_public_tests(workspace: Path, task_name: str, luau: str | None) -> str:
    if not luau:
        return "ERROR: luau executable is not configured."
    if not (workspace / "project").is_dir():
        return "ERROR: workspace is missing project/ directory."
    task_dir, manifest = load_task(task_name)
    public_test_rel = get_public_test_rel(manifest)
    temp = Path(tempfile.mkdtemp(prefix="luaubench_public_"))
    try:
        shutil.copytree(workspace / "project", temp / "project")
        shutil.copytree(task_dir / "public" / "tests", temp / "tests")
        return json.dumps(run_process(luau, [public_test_rel], temp), ensure_ascii=False)
    finally:
        shutil.rmtree(temp, ignore_errors=True)


def tool_run_static_checks(workspace: Path, task_name: str, luau_analyze: str | None) -> str:
    if not luau_analyze:
        return "ERROR: luau-analyze executable is not configured."
    _, manifest = load_task(task_name)
    target_rel = get_target_module(task_name, manifest)
    module_src = workspace / target_rel
    if not module_src.is_file():
        return json.dumps({"ok": False, "returncode": None, "stdout": "", "stderr": f"Target module not found: {target_rel}", "duration_sec": 0.0}, ensure_ascii=False)
    temp = Path(tempfile.mkdtemp(prefix="luaubench_static_"))
    try:
        shutil.copytree(workspace / "project", temp / "project")
        return json.dumps(run_process(luau_analyze, [target_rel], temp), ensure_ascii=False)
    finally:
        shutil.rmtree(temp, ignore_errors=True)


def execute_tool(name: str, args: dict[str, Any], workspace: Path, task_name: str, luau: str | None, luau_analyze: str | None) -> tuple[str, bool]:
    if name == "list_files":
        return tool_list_files(workspace, str(args.get("path", "."))), False
    if name == "read_file":
        return tool_read_file(workspace, str(args["path"])), False
    if name == "search_files":
        return tool_search_files(workspace, str(args["query"]), str(args.get("path", "."))), False
    if name == "write_file":
        return tool_write_file(workspace, str(args["path"]), str(args["content"])), False
    if name == "run_public_tests":
        return tool_run_public_tests(workspace, task_name, luau), False
    if name == "run_static_checks":
        return tool_run_static_checks(workspace, task_name, luau_analyze), False
    if name == "finish":
        return json.dumps({"finished": True, "summary": str(args.get("summary", ""))}), True
    raise ValueError(f"Unknown tool: {name}")


def run_model(args: argparse.Namespace) -> int:
    task_dir, manifest = load_task(args.task)
    if not is_cli_evaluable(manifest):
        raise SystemExit(
            f"{args.task} uses evaluation mode '{manifest.get('evaluation')}' and cannot be run "
            "with the local Luau CLI runner. Run it in Roblox Studio instead."
        )
    resolve_hidden_test(args.task, task_dir)  # fail before any API usage if the private evaluator is missing
    if TASK_EVAL_DEFAULTS.get(args.task, {}).get("invariants_mode") == "luau_script" and not resolve_private_invariants(args.task, task_dir):
        expected = private_tests_root() / args.task / "Invariants.luau"
        raise SystemExit(f"Private invariants script is missing for {args.task}: {expected}")
    luau = resolve_executable(args.luau, ("luau", "luau.exe"))
    luau_analyze = resolve_executable(args.luau_analyze, ("luau-analyze", "luau-analyze.exe"))
    if not luau:
        raise SystemExit("Luau runtime not found. Run `py .\\tools\\luaubench.py doctor` first.")

    api_key_env, provider_cfg = resolve_provider(args)
    args.provider = provider_cfg["provider"]
    args.model = get_model_id(args)
    run_id = sanitize_path_segment(args.run_id or time.strftime("%Y%m%d_%H%M%S"))
    provider_segment = sanitize_path_segment(args.provider, "custom")
    run_dir = unique_dir(RUNS / args.task / provider_segment, run_id)
    workspace = run_dir / "workspace"
    prepare_workspace(args.task, workspace)
    before = snapshot_tree(workspace)

    api_key = os.getenv(api_key_env)

    client = OpenAICompatibleClient(ModelConfig(
        provider=args.provider,
        base_url=provider_cfg["base_url"],
        api_key=api_key,
        model=args.model,
        temperature=args.temperature,
        auth_header=provider_cfg["auth_header"],
        auth_prefix=provider_cfg["auth_prefix"],
    ), http_backend=get_http_backend(args), curl_path=args.curl_path)
    model_metadata = None  # Optional metadata; not fetched during benchmark runs.
    system = (ROOT / "SYSTEM_PROMPT.md").read_text(encoding="utf-8")
    task_prompt = (task_dir / "public" / "TASK.md").read_text(encoding="utf-8")
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system},
        {"role": "user", "content": "Use the benchmark tools to complete this task. Do not ask the human to edit files. Call finish only after implementing and testing.\n\nTASK:\n" + task_prompt},
    ]

    meta: dict[str, Any] = {
        "benchmark": "LuauCodeBench",
        "benchmark_version": BENCHMARK_VERSION,
        "task": manifest,
        "provider": args.provider,
        "model": args.model,
        "base_url": client.base_url,
        "model_metadata": model_metadata,
        "model_metadata_note": "Not fetched during benchmark run; catalog access is not required.",
        "http_backend": client.http_backend,
        "run_id": run_dir.name,
        "started_at": now_iso(),
        "time_limit_sec": int(manifest.get("time_limit_sec", 600)),
        "max_tool_calls": int(manifest.get("max_tool_calls", 60)),
        "temperature": args.temperature,
        "score_eligible": True,
    }
    (run_dir / "run.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    transcript = run_dir / "transcript.jsonl"
    transcript.write_text("", encoding="utf-8")

    usage_total = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    response_models_seen: list[str] = []
    tool_calls = 0
    nudge_count = 0
    max_nudges = 8
    started = time.monotonic()
    stop_reason = "unknown"

    def log(event: dict[str, Any]) -> None:
        with transcript.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")

    while True:
        elapsed = time.monotonic() - started
        if elapsed >= meta["time_limit_sec"]:
            stop_reason = "time_limit"
            break
        if tool_calls >= meta["max_tool_calls"]:
            stop_reason = "tool_call_limit"
            break
        try:
            response = client.complete(messages, tool_specs())
        except urllib.error.HTTPError as exc:
            body = getattr(exc, "_luaubench_body", None)
            if body is None:
                body = exc.read().decode("utf-8", errors="replace")
            stop_reason = "infra_error" if exc.code in {408, 425, 429, 500, 502, 503, 504} else "model_api_error"
            meta["error"] = f"HTTP {exc.code}: {body[:2000]}"
            meta["score_eligible"] = False
            break
        except Exception as exc:
            stop_reason = "runner_error"
            meta["error"] = repr(exc)
            meta["score_eligible"] = False
            break

        response_model = response.get("model")
        if isinstance(response_model, str) and response_model not in response_models_seen:
            response_models_seen.append(response_model)
        usage = response.get("usage") or {}
        for key in usage_total:
            value = usage.get(key)
            if isinstance(value, (int, float)):
                usage_total[key] += value
        choices = response.get("choices") or []
        if not choices:
            stop_reason = "bad_model_response"
            meta["error"] = "No choices in model response"
            meta["score_eligible"] = False
            break
        message = choices[0].get("message", {})
        log({"time": now_iso(), "type": "assistant", "message": message, "usage": usage})
        messages.append(message)

        calls = message.get("tool_calls") or []
        if not calls:
            nudge_count += 1
            if nudge_count > max_nudges:
                stop_reason = "no_tool_calls"
                break
            messages.append({"role": "user", "content": "Continue. Inspect the workspace, make the implementation, run tests, and call finish when complete."})
            log({"time": now_iso(), "type": "runner", "event": "nudge_plain_text", "count": nudge_count})
            continue

        finished = False
        for call in calls:
            if tool_calls >= meta["max_tool_calls"]:
                break
            tool_calls += 1
            function = call.get("function") or {}
            name = str(function.get("name", ""))
            raw_args = function.get("arguments") or "{}"
            try:
                parsed = json.loads(raw_args)
                result, is_finished = execute_tool(name, parsed, workspace, args.task, luau, luau_analyze)
                finished = finished or is_finished
            except Exception as exc:
                parsed = raw_args
                result = f"TOOL ERROR: {type(exc).__name__}: {exc}"
            log({"time": now_iso(), "type": "tool", "tool_call_id": call.get("id"), "name": name, "args": parsed, "result": result})
            messages.append({"role": "tool", "tool_call_id": call.get("id"), "content": result})
            if finished:
                break
        if finished:
            stop_reason = "model_finished"
            break

    meta.update({
        "finished_at": now_iso(),
        "duration_sec": round(time.monotonic() - started, 3),
        "tool_calls": tool_calls,
        "usage": usage_total,
        "response_models_seen": response_models_seen,
        "stop_reason": stop_reason,
        "provider_retry_count": client.retry_count,
        "provider_retry_sleep_sec": round(client.retry_sleep_sec, 3),
        "human_intervention": False,
    })
    meta["active_duration_sec"] = round(max(0.0, meta["duration_sec"] - client.retry_sleep_sec), 3)
    (run_dir / "run.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")

    evaluation = None
    if meta.get("score_eligible", True) and stop_reason not in {"infra_error", "model_api_error", "runner_error", "bad_model_response"}:
        evaluation = evaluate_task(args.task, workspace, luau, luau_analyze, before)
    result_payload = {"run": meta, "evaluation": evaluation}
    if evaluation is not None:
        save_evaluation_artifacts(run_dir, evaluation, result_payload)
    else:
        (run_dir / "result.json").write_text(json.dumps(result_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    summary = {
        "run_dir": str(run_dir),
        "score": evaluation["score"] if evaluation else None,
        "hidden": (f"{evaluation['hidden']['passed']}/{evaluation['hidden']['total']}" if evaluation else None),
        "public": (f"{evaluation['public']['passed']}/{evaluation['public']['total']}" if evaluation else None),
        "tool_calls": tool_calls,
        "duration_sec": meta["duration_sec"],
        "stop_reason": stop_reason,
    }
    if meta.get("error"):
        summary["error"] = meta["error"]
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0



def configure_interactively(env_path: Path) -> None:
    print("\
Configure Luau CodeBench API access (.env is local and git-ignored).")
    provider = input(f"Provider label [{os.getenv('LUAUBENCH_PROVIDER', 'custom')}]: ").strip() or os.getenv("LUAUBENCH_PROVIDER", "custom")
    base_default = os.getenv("LUAUBENCH_BASE_URL", "https://example.com/v1")
    base_url = input(f"OpenAI-compatible base URL [{base_default}]: ").strip() or base_default
    current_key = os.getenv("LUAUBENCH_API_KEY", "")
    typed_key = getpass.getpass("API key (input hidden; blank keeps the existing key): ").strip()
    api_key = typed_key or current_key
    if not api_key:
        print("No API key supplied; setup was not saved.")
        return
    model = os.getenv("LUAUBENCH_MODEL", "")
    model = input(f"Default model ID [{model or 'leave blank to choose later'}]: ").strip() or model
    auth_header = input(f"Auth header [{os.getenv('LUAUBENCH_AUTH_HEADER', 'Authorization')}]: ").strip() or os.getenv("LUAUBENCH_AUTH_HEADER", "Authorization")
    auth_prefix = input(f"Auth prefix; usually Bearer [{os.getenv('LUAUBENCH_AUTH_PREFIX', 'Bearer')}]: ").strip()
    if auth_prefix == "":
        auth_prefix = os.getenv("LUAUBENCH_AUTH_PREFIX", "Bearer")
    updates = {
        "LUAUBENCH_PROVIDER": provider,
        "LUAUBENCH_BASE_URL": base_url.rstrip("/"),
        "LUAUBENCH_API_KEY": api_key,
        "LUAUBENCH_AUTH_HEADER": auth_header,
        "LUAUBENCH_AUTH_PREFIX": auth_prefix,
    }
    if model:
        updates["LUAUBENCH_MODEL"] = model
    save_dotenv_values(env_path, updates)
    print(f"Saved local configuration: {env_path}")
    print("The API key is stored in plaintext in .env; keep the file private. It is excluded by .gitignore.")


def build_client_for_menu(args: argparse.Namespace) -> tuple[OpenAICompatibleClient, dict[str, Any]]:
    api_key_env, cfg = resolve_provider(args)
    model = os.getenv("LUAUBENCH_MODEL", "__model_picker__")
    client = OpenAICompatibleClient(
        ModelConfig(
            provider=cfg["provider"], base_url=cfg["base_url"], api_key=os.getenv(api_key_env) or "",
            model=model, temperature=None, auth_header=cfg["auth_header"], auth_prefix=cfg["auth_prefix"]
        ),
        http_backend=get_http_backend(args), curl_path=getattr(args, "curl_path", None)
    )
    return client, cfg


def extract_model_rows(response: dict[str, Any]) -> list[dict[str, Any]]:
    data = response.get("data") if isinstance(response, dict) else None
    if not isinstance(data, list):
        data = response.get("models") if isinstance(response, dict) else None
    if not isinstance(data, list):
        return []
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in data:
        if isinstance(item, str):
            model_id, name, metadata = item, item, {}
        elif isinstance(item, dict):
            model_id = item.get("id") or item.get("model") or item.get("name")
            name = item.get("name") or model_id
            metadata = item
        else:
            continue
        if not isinstance(model_id, str) or not model_id or model_id in seen:
            continue
        seen.add(model_id)
        rows.append({"id": model_id, "name": str(name), "metadata": metadata})
    rows.sort(key=lambda row: row["id"].lower())
    return rows


def write_selected_model(env_path: Path, model_id: str) -> None:
    save_dotenv_values(env_path, {"LUAUBENCH_MODEL": model_id})
    print(f"Selected model saved to LUAUBENCH_MODEL: {model_id}")


def select_model_interactively(args: argparse.Namespace) -> str | None:
    env_path = get_env_file(args)
    try:
        client, cfg = build_client_for_menu(args)
    except SystemExit as exc:
        print(str(exc))
        print("Choose Configure first.")
        return None
    print(f"\nProvider: {cfg['provider']}\nBase URL: {cfg['base_url']}\nRequesting GET {cfg['base_url']}/models ...\n")
    rows: list[dict[str, Any]] = []
    try:
        rows = extract_model_rows(client.list_models())
        if not rows:
            print("The endpoint returned no recognizable model list.")
    except Exception as exc:
        body = getattr(exc, "_luaubench_body", None)
        if body is None and isinstance(exc, urllib.error.HTTPError):
            try:
                body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                body = ""
        print(f"Could not list models: {type(exc).__name__}: {exc}")
        if body:
            print(str(body)[:1200])
        print("Model listing is optional; some gateways block GET /models.")
    if rows:
        print("Available models:")
        for i, row in enumerate(rows, 1):
            metadata = row["metadata"]
            caps = metadata.get("capabilities") if isinstance(metadata, dict) else None
            caps_text = ""
            if isinstance(caps, dict):
                useful = [k for k in ("tools", "reasoning", "vision") if caps.get(k) not in (None, False, "")]
                if useful:
                    caps_text = " | " + ", ".join(f"{k}={caps[k]}" for k in useful)
            print(f"  {i:>3}. {row['id']}{caps_text}")
        print("    0. Enter a model ID manually")
        while True:
            choice = input("Choose number (or 0 for manual entry, blank to cancel): ").strip()
            if not choice:
                return None
            if choice == "0":
                model_id = input("Exact model ID: ").strip()
                if model_id:
                    write_selected_model(env_path, model_id)
                    return model_id
                print("Model ID cannot be empty.")
            elif choice.isdigit() and 1 <= int(choice) <= len(rows):
                model_id = rows[int(choice) - 1]["id"]
                write_selected_model(env_path, model_id)
                return model_id
            else:
                print("Enter a listed number, 0, or blank to cancel.")
    else:
        model_id = input("Enter model ID manually (blank to cancel): ").strip()
        if model_id:
            write_selected_model(env_path, model_id)
            return model_id
    return None


def command_select_model(args: argparse.Namespace) -> int:
    selected = select_model_interactively(args)
    return 0 if selected else 1


def luau_long_string(text: str) -> str:
    """Encode arbitrary UTF-8 text as a safe Luau long-bracket string literal."""
    matches = re.findall(r"\]=*\]", text)
    eq_count = 0
    for token in matches:
        inner_len = len(token) - 2
        if inner_len >= eq_count:
            eq_count = inner_len + 1
    eq = "=" * eq_count
    return f"[{eq}[\n{text}]{eq}]"


def resolve_t03_mock_test() -> Path:
    candidates = [
        private_tests_root() / "T03_ServerAuthority" / "HiddenMockTests.luau",
        TASKS / "T03_ServerAuthority" / "hidden" / "HiddenMockTests.luau",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    expected = private_tests_root() / "T03_ServerAuthority" / "HiddenMockTests.luau"
    raise SystemExit(
        "T03 local mock pre-check script is missing. "
        f"Expected local maintainer file: {expected}"
    )


def resolve_t03_studio_verifier() -> Path | None:
    candidates = [
        private_tests_root() / "T03_ServerAuthority" / "StudioVerifier.server.lua",
        TASKS / "T03_ServerAuthority" / "hidden" / "StudioVerifier.server.lua",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def evaluate_t03_mock(workspace: Path, luau: str, luau_analyze: str | None) -> dict[str, Any]:
    """Run the isolated local Luau CLI mock pre-check for T03_ServerAuthority.

    This is strictly a pre-check before Roblox Studio testing and NEVER produces
    an official T03 score (studio_verified is always False).
    """
    task_dir, manifest = load_task("T03_ServerAuthority")
    workspace = workspace.resolve()
    if not workspace.is_dir():
        raise SystemExit(f"Workspace directory not found: {workspace}")
    if not (workspace / "project").is_dir():
        raise SystemExit(f"Workspace is missing project/ directory: {workspace}")
    if (workspace / "hidden").exists():
        raise SystemExit("Refusing to evaluate: hidden/ exists inside model workspace")

    combat_rel = get_target_module("T03_ServerAuthority", manifest)
    ability_rel = "project/src/ReplicatedStorage/CodeBench/AbilityConfig.lua"
    combat_src = workspace / combat_rel
    ability_src = workspace / ability_rel
    if not combat_src.is_file():
        raise SystemExit(f"CombatService.lua not found: {combat_src}")
    if not ability_src.is_file():
        raise SystemExit(f"AbilityConfig.lua not found: {ability_src}")

    mock_test_source = resolve_t03_mock_test()
    evaluator = Path(tempfile.mkdtemp(prefix="luaubench_T03_mock_"))
    try:
        shutil.copytree(workspace / "project", evaluator / "project")
        (evaluator / "hidden").mkdir(parents=True, exist_ok=True)
        shutil.copy2(mock_test_source, evaluator / "hidden" / "HiddenMockTests.luau")

        combat_text = (evaluator / combat_rel).read_text(encoding="utf-8", errors="replace")
        bundle_src = (
            "return {\n"
            f"    combatSource = {luau_long_string(combat_text)},\n"
            '    abilityConfig = require("./project/src/ReplicatedStorage/CodeBench/AbilityConfig"),\n'
            "}\n"
        )
        (evaluator / "_source_bundle.luau").write_text(bundle_src, encoding="utf-8")

        mock_proc = run_process(luau, ["hidden/HiddenMockTests.luau"], evaluator)
        combined = combine_proc_output(mock_proc)
        all_passed = re.findall(r"^\[PASS\]\s+(.+)$", combined, flags=re.M)
        all_failed = re.findall(r"^\[FAIL\]\s+(.+)$", combined, flags=re.M)

        core_passed = sum(1 for name in all_passed if not name.startswith("B0"))
        bonus_passed = sum(1 for name in all_passed if name.startswith("B0"))
        core_total = 9
        bonus_total = 2

        static_diag: dict[str, Any] | None = None
        if luau_analyze:
            proc = run_process(luau_analyze, [combat_rel], evaluator)
            static_diag = {
                **proc,
                "diagnostic_only": True,
                "note": "Diagnostic only: standalone luau-analyze lacks Roblox globals (game, Instance, Player, RemoteEvent).",
            }
        else:
            static_diag = {
                "ok": False,
                "returncode": None,
                "stdout": "",
                "stderr": "luau-analyze executable not found",
                "duration_sec": 0.0,
                "diagnostic_only": True,
            }

        return {
            "task": "T03_ServerAuthority",
            "task_version": manifest.get("version"),
            "evaluator": f"luaubench-{BENCHMARK_VERSION}",
            "evaluation_mode": "local_mock_precheck",
            "studio_verified": False,
            "official_score": None,
            "source": combat_rel,
            "mock": {
                "core_passed": min(core_passed, core_total),
                "core_total": core_total,
                "bonus_passed": min(bonus_passed, bonus_total),
                "bonus_total": bonus_total,
                "total_passed": min(core_passed, core_total) + min(bonus_passed, bonus_total),
                "total": core_total + bonus_total,
                "passed_names": all_passed,
                "failed_names": all_failed,
                "process": mock_proc,
            },
            "static_diagnostic": static_diag,
            "generated_at": now_iso(),
            "note": (
                "Local Luau CLI mock pre-check ONLY. This is NOT a Roblox Studio runtime "
                "verification and must not be reported as an official T03 score."
            ),
        }
    finally:
        shutil.rmtree(evaluator, ignore_errors=True)


def save_t03_mock_artifacts(output_dir: Path, payload: dict[str, Any]) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "mock.log").write_text(
        combine_proc_output((payload.get("mock") or {}).get("process")),
        encoding="utf-8",
    )
    (output_dir / "static_diagnostic.log").write_text(
        combine_proc_output(payload.get("static_diagnostic")),
        encoding="utf-8",
    )
    result_path = output_dir / "result.json"
    result_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return result_path


def format_t03_studio_log(payload: dict[str, Any]) -> str:
    prov = payload.get("provenance") or {}
    lines = [
        "=== T03_ServerAuthority — Roblox Studio Runtime Verification ===",
        f"Generated at: {payload.get('generated_at', '')}",
        f"Evaluator: {payload.get('evaluator', '')}",
        f"Evaluation mode: {payload.get('evaluation_mode', '')}",
        f"Studio verified: {payload.get('studio_verified', False)}",
        f"Model: {prov.get('model') or '(unspecified)'}",
        f"Reasoning mode: {prov.get('reasoning_mode') or '(unspecified)'}",
        f"Access channel: {prov.get('access_channel') or '(unspecified)'}",
        f"2-player Studio test: {prov.get('studio_players_tested', False)}",
        f"Temp scripts cleaned: {prov.get('temp_scripts_cleaned', False)}",
        "",
        "--- Core Checks (Base Score: 100) ---",
    ]
    for item in payload.get("core_checks") or []:
        mark = "PASS" if item.get("passed") else "FAIL"
        lines.append(f"[{mark}] {item['id']} ({item['points']}/{item['max_points']}) {item['title']}")
    lines.append("")
    lines.append("--- Bonus Checks (Optional: +20) ---")
    for item in payload.get("bonus_checks") or []:
        mark = "PASS" if item.get("passed") else "FAIL"
        lines.append(f"[{mark}] {item['id']} (+{item['points']}/{item['max_points']}) {item['title']}")
    lines.extend([
        "",
        f"Base score: {payload.get('base_score', 0)} / 100",
        f"Bonus score: +{payload.get('bonus_score', 0)} / 20",
        f"Total with bonus: {payload.get('total_with_bonus', 0)} / 120",
    ])
    if prov.get("notes"):
        lines.extend(["", f"Notes: {prov['notes']}"])
    return "\n".join(lines) + "\n"


def save_t03_studio_artifacts(output_dir: Path, payload: dict[str, Any]) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "studio_checklist.log").write_text(format_t03_studio_log(payload), encoding="utf-8")
    result_path = output_dir / "result.json"
    result_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return result_path


def print_evaluation_summary(result: dict[str, Any]) -> None:
    bd = result.get("score_breakdown") or {}
    hid = result.get("hidden") or {}
    inv = result.get("invariants") or {}
    pub = result.get("public") or {}
    stat = result.get("static") or {}
    print("\n" + "=" * 58)
    print(f"Task:      {result.get('task')} (v{result.get('task_version')})")
    print(f"Mode:      {result.get('evaluation_mode')} ({result.get('evaluator')})")
    if result.get("model"):
        print(f"Model:     {result.get('model')}")
    print(f"SCORE:     {result.get('score')} / 100")
    print("-" * 58)
    print(f"  Hidden:     {bd.get('hidden_functional', 0):>5} / 60   ({hid.get('passed', 0)}/{hid.get('total', 0)})")
    print(f"  Invariants: {bd.get('invariants', 0):>5} / 20   ({inv.get('passed', 0)}/{inv.get('total', 0)})")
    print(f"  Public:     {bd.get('public_regression', 0):>5} / 10   ({pub.get('passed', 0)}/{pub.get('total', 0)})")
    print(f"  Static:     {bd.get('static', 0):>5} / 10   ({'PASS' if stat.get('ok') else 'FAIL'})")
    failed = list(hid.get("failed_names") or []) + list(pub.get("failed_names") or []) + list(inv.get("failed_names") or [])
    if failed:
        print("-" * 58)
        print("Failed checks:")
        for item in failed[:12]:
            print(f"  - {item}")
    if result.get("report_path"):
        print("-" * 58)
        print(f"Report:    {result.get('report_path')}")
    print(f"Note:      {result.get('note', '')}")
    print("=" * 58 + "\n")


def print_t03_mock_summary(result: dict[str, Any]) -> None:
    mock = result.get("mock") or {}
    diag = result.get("static_diagnostic") or {}
    print("\n" + "=" * 58)
    print("[MOCK PRE-CHECK — NOT ROBLOX STUDIO]")
    print(f"Task:      {result.get('task')} (v{result.get('task_version')})")
    print(f"Mode:      {result.get('evaluation_mode')} (studio_verified={result.get('studio_verified')})")
    print(f"Core:      {mock.get('core_passed', 0)} / {mock.get('core_total', 9)}")
    print(f"Bonus:     {mock.get('bonus_passed', 0)} / {mock.get('bonus_total', 2)}")
    print(f"Total:     {mock.get('total_passed', 0)} / {mock.get('total', 11)}")
    diag_status = "clean" if diag.get("ok") else "warnings/errors (diagnostic only)"
    print(f"Analyze:   {diag_status}")
    failed = mock.get("failed_names") or []
    if failed:
        print("-" * 58)
        print("Failed mock checks:")
        for item in failed:
            print(f"  - {item}")
    if result.get("report_path"):
        print("-" * 58)
        print(f"Report:    {result.get('report_path')}")
    print("Note:      Local mock pre-check only; NOT an official Studio score.")
    print("=" * 58 + "\n")


def print_t03_studio_summary(result: dict[str, Any]) -> None:
    prov = result.get("provenance") or {}
    print("\n" + "=" * 58)
    print("[ROBLOX STUDIO RUNTIME VERIFICATION]")
    print(f"Task:      {result.get('task')} (studio_verified={result.get('studio_verified')})")
    print(f"Model:     {prov.get('model') or '(unspecified)'}")
    print(f"Reasoning: {prov.get('reasoning_mode') or '(unspecified)'}")
    print(f"Channel:   {prov.get('access_channel') or '(unspecified)'}")
    print("-" * 58)
    print(f"Base:      {result.get('base_score', 0)} / 100")
    print(f"Bonus:     +{result.get('bonus_score', 0)} / 20")
    print(f"TOTAL:     {result.get('total_with_bonus', 0)} / 120")
    print(f"Cleaned:   {'yes' if prov.get('temp_scripts_cleaned') else 'NO (remember to clean temp scripts)'}")
    failed = [c["id"] + " " + c["title"] for c in (result.get("core_checks") or []) if not c.get("passed")]
    if failed:
        print("-" * 58)
        print("Failed core checks:")
        for item in failed:
            print(f"  - {item}")
    if result.get("report_path"):
        print("-" * 58)
        print(f"Report:    {result.get('report_path')}")
    print("=" * 58 + "\n")


def prompt_yes_no(question: str, default: bool = False) -> bool:
    hint = "Y/n" if default else "y/N"
    while True:
        raw = input(f"{question} [{hint}]: ").strip().lower()
        if not raw:
            return default
        if raw in {"y", "yes", "д", "да", "1", "true"}:
            return True
        if raw in {"n", "no", "н", "нет", "0", "false"}:
            return False
        print("Please enter y (yes) or n (no).")


def prompt_choose_task(cli_only: bool = True, prompt_label: str = "Task") -> str | None:
    items = [name for name, m in list_tasks() if (is_cli_evaluable(m) if cli_only else True)]
    if not items:
        print("No matching tasks found.")
        return None
    print("Available tasks:")
    for idx, name in enumerate(items, 1):
        print(f"  {idx}. {name}")
    raw = input(f"{prompt_label} [{items[0]}]: ").strip() or items[0]
    if raw.isdigit() and 1 <= int(raw) <= len(items):
        return items[int(raw) - 1]
    if raw in items:
        return raw
    print(f"Invalid task choice. Available: {', '.join(items)}")
    return None


def command_tasks(args: argparse.Namespace) -> int:
    rows = []
    for name, manifest in list_tasks():
        cli_ok = is_cli_evaluable(manifest)
        if cli_ok:
            mode = "local_luau_cli"
            hidden_ok = False
            try:
                resolve_hidden_test(name, TASKS / name)
                hidden_ok = True
            except SystemExit:
                hidden_ok = False
            needs_inv = TASK_EVAL_DEFAULTS.get(name, {}).get("invariants_mode") == "luau_script"
            inv_ok = (resolve_private_invariants(name, TASKS / name) is not None) if needs_inv else True
            priv_status = "ready" if (hidden_ok and inv_ok) else "missing"
        else:
            mode = "roblox_studio"
            mock_ok = False
            try:
                resolve_t03_mock_test()
                mock_ok = True
            except SystemExit:
                mock_ok = False
            priv_status = "mock+studio" if (mock_ok and resolve_t03_studio_verifier()) else ("mock-only" if mock_ok else "studio-manual")
        rows.append({
            "task": name,
            "tier": manifest.get("tier"),
            "version": manifest.get("version"),
            "mode": mode,
            "private_evaluator": priv_status,
            "target_module": manifest.get("target_module", ""),
        })
    if getattr(args, "json", False):
        print(json.dumps(rows, indent=2, ensure_ascii=True))
        return 0
    print(f"{'Task':<22} {'Tier':<5} {'Mode':<16} {'Private':<14} Target Module")
    print("-" * 100)
    for r in rows:
        print(f"{r['task']:<22} {str(r['tier'] or '-'):<5} {r['mode']:<16} {r['private_evaluator']:<14} {r['target_module']}")
    return 0


def parse_saved_run(result_path: Path) -> dict[str, Any]:
    raw = json.loads(result_path.read_text(encoding="utf-8-sig"))
    run_meta = raw.get("run") if isinstance(raw.get("run"), dict) else None
    ev = raw.get("evaluation") if (run_meta and isinstance(raw.get("evaluation"), dict)) else raw
    rel_dir = result_path.parent.relative_to(RUNS).as_posix() if RUNS in result_path.parents else str(result_path.parent)
    task = ev.get("task") or (run_meta or {}).get("task", {}).get("id") or result_path.parent.parent.parent.name
    mode = ev.get("evaluation_mode") or (run_meta and "api_run") or "unknown"
    ts = ev.get("generated_at") or (run_meta or {}).get("started_at") or ""
    label = ev.get("label") or (run_meta or {}).get("provider") or result_path.parent.parent.name
    model = ev.get("model") or (run_meta or {}).get("model") or (ev.get("provenance") or {}).get("model") or ""
    if mode == "local_mock_precheck":
        mock = ev.get("mock") or {}
        score_text = f"mock {mock.get('core_passed', 0)}/{mock.get('core_total', 9)} (+{mock.get('bonus_passed', 0)}/{mock.get('bonus_total', 2)})"
    elif mode == "roblox_studio_runtime":
        score_text = f"{ev.get('base_score', 0)}/100 (+{ev.get('bonus_score', 0)} = {ev.get('total_with_bonus', 0)})"
    elif ev.get("score") is not None:
        score_text = f"{ev.get('score')}/100"
    else:
        score_text = "n/a"
    return {
        "timestamp": ts,
        "mtime": result_path.stat().st_mtime,
        "task": str(task),
        "mode": str(mode),
        "label": str(label),
        "model": str(model),
        "result": score_text,
        "dir": rel_dir,
        "path": str(result_path),
    }


def command_runs(args: argparse.Namespace) -> int:
    entries: list[dict[str, Any]] = []
    if RUNS.is_dir():
        for result_path in RUNS.rglob("result.json"):
            try:
                entry = parse_saved_run(result_path)
            except Exception:
                continue
            if getattr(args, "task", None) and entry["task"] != args.task:
                continue
            entries.append(entry)
    entries.sort(key=lambda e: (e["timestamp"], e["mtime"]), reverse=True)
    limit = int(getattr(args, "limit", 20) or 20)
    if limit > 0:
        entries = entries[:limit]
    if getattr(args, "json", False):
        print(json.dumps(entries, indent=2, ensure_ascii=True))
        return 0
    if not entries:
        print("No saved runs found under runs/.")
        return 0
    print(f"{'Date':<20} {'Task':<20} {'Mode':<22} {'Label / Model':<22} {'Result':<24} Dir")
    print("-" * 124)
    for e in entries:
        date_short = (e["timestamp"] or "")[:19].replace("T", " ")
        who = f"{e['label']}" + (f" ({e['model']})" if e["model"] else "")
        who_short = who[:21]
        print(f"{date_short:<20} {e['task']:<20} {e['mode']:<22} {who_short:<22} {e['result']:<24} {e['dir']}")
    return 0


def command_t03_mock(args: argparse.Namespace) -> int:
    workspace = Path(args.workspace).resolve()
    luau = resolve_executable(args.luau, ("luau", "luau.exe"))
    analyzer = resolve_executable(args.luau_analyze, ("luau-analyze", "luau-analyze.exe"))
    if not luau:
        raise SystemExit("Luau runtime not found.")
    result = evaluate_t03_mock(workspace, luau, analyzer)
    result["workspace"] = str(workspace)
    label = getattr(args, "label", None) or "mock-precheck"
    result["label"] = label
    if getattr(args, "model", None):
        result["model"] = args.model
    if not getattr(args, "no_save", False):
        output_dir_arg = getattr(args, "output_dir", None)
        if output_dir_arg:
            out_dir = Path(output_dir_arg).resolve()
            out_dir.mkdir(parents=True, exist_ok=True)
        else:
            run_id = sanitize_path_segment(getattr(args, "run_id", None) or time.strftime("%Y%m%d_%H%M%S"))
            label_segment = sanitize_path_segment(label, "mock-precheck")
            out_dir = unique_dir(RUNS / "T03_ServerAuthority" / label_segment, run_id)
        result["report_dir"] = str(out_dir)
        result["report_path"] = str(out_dir / "result.json")
        save_t03_mock_artifacts(out_dir, result)
    if getattr(args, "summary", False):
        print_t03_mock_summary(result)
    else:
        print(json.dumps(result, indent=2, ensure_ascii=True))
    return 0


def command_t03_studio(args: argparse.Namespace) -> int:
    _, manifest = load_task("T03_ServerAuthority")
    scripted = any([
        getattr(args, "answers_json", None),
        getattr(args, "pass_all_core", False),
        getattr(args, "failed_core", None),
    ])

    core_map: dict[str, bool] = {}
    bonus_map: dict[str, bool] = {}
    model = getattr(args, "model", None) or ""
    reasoning = getattr(args, "reasoning", None) or ""
    channel = getattr(args, "channel", None) or ""
    players_tested = True
    cleaned = bool(getattr(args, "cleaned", False))
    notes = getattr(args, "notes", None) or ""

    if getattr(args, "answers_json", None):
        data = json.loads(Path(args.answers_json).read_text(encoding="utf-8-sig"))
        model = model or str(data.get("model") or "")
        reasoning = reasoning or str(data.get("reasoning_mode") or "")
        channel = channel or str(data.get("access_channel") or "")
        players_tested = bool(data.get("studio_players_tested", True))
        cleaned = cleaned or bool(data.get("temp_scripts_cleaned", False))
        notes = notes or str(data.get("notes") or "")
        for cid, _, _ in T03_STUDIO_CORE_CHECKS:
            core_map[cid] = bool((data.get("core") or {}).get(cid, False))
        for bid, _, _ in T03_STUDIO_BONUS_CHECKS:
            bonus_map[bid] = bool((data.get("bonus") or {}).get(bid, False))
    elif scripted:
        failed_ids = {
            item.strip().upper()
            for item in str(getattr(args, "failed_core", None) or "").split(",")
            if item.strip()
        }
        valid_core_ids = {cid for cid, _, _ in T03_STUDIO_CORE_CHECKS}
        unknown_ids = sorted(failed_ids - valid_core_ids)
        if unknown_ids:
            raise SystemExit(f"Unknown core check ID(s): {', '.join(unknown_ids)}")
        for cid, _, _ in T03_STUDIO_CORE_CHECKS:
            core_map[cid] = (cid not in failed_ids)
        bonus_map["B01"] = bool(getattr(args, "bonus_forcefield", False))
        bonus_map["B02"] = bool(getattr(args, "bonus_lifecycle", False))
    else:
        print("\n=== T03_ServerAuthority — Roblox Studio Runtime Checklist ===")
        print("Complete this ONLY after real testing in Roblox Studio (Local Server, 2 Players).\n")
        model = model or input("Model name (e.g. Gemini 3.8 Flash): ").strip()
        reasoning = reasoning or input("Reasoning mode (optional, e.g. High): ").strip()
        channel = channel or input("Access channel (e.g. Antigravity / API / OpenCode): ").strip()
        players_tested = prompt_yes_no("Did you test with 2 players in Roblox Studio Local Server?", default=True)
        print("\nCore checks (10 points each, total 100):")
        for cid, title, _ in T03_STUDIO_CORE_CHECKS:
            core_map[cid] = prompt_yes_no(f"  {cid}: {title}", default=False)
        print("\nOptional bonus checks (+10 points each, max +20):")
        for bid, title, _ in T03_STUDIO_BONUS_CHECKS:
            bonus_map[bid] = prompt_yes_no(f"  {bid}: {title}", default=False)
        cleaned = prompt_yes_no("\nDid you remove temporary Studio test scripts before saving?", default=True)
        notes = notes or input("Notes (optional): ").strip()

    core_checks = [
        {"id": cid, "title": title, "passed": bool(core_map.get(cid, False)), "points": pts if core_map.get(cid, False) else 0, "max_points": pts}
        for cid, title, pts in T03_STUDIO_CORE_CHECKS
    ]
    bonus_checks = [
        {"id": bid, "title": title, "passed": bool(bonus_map.get(bid, False)), "points": pts if bonus_map.get(bid, False) else 0, "max_points": pts}
        for bid, title, pts in T03_STUDIO_BONUS_CHECKS
    ]
    base_score = float(sum(c["points"] for c in core_checks))
    bonus_score = float(sum(c["points"] for c in bonus_checks))
    total_with_bonus = base_score + bonus_score

    label = getattr(args, "label", None) or "roblox-studio"
    payload: dict[str, Any] = {
        "task": "T03_ServerAuthority",
        "task_version": manifest.get("version"),
        "evaluator": f"luaubench-{BENCHMARK_VERSION}",
        "evaluation_mode": "roblox_studio_runtime",
        "studio_verified": True,
        "label": label,
        "model": model or None,
        "base_score": base_score,
        "bonus_score": bonus_score,
        "total_with_bonus": total_with_bonus,
        "core_checks": core_checks,
        "bonus_checks": bonus_checks,
        "provenance": {
            "model": model or None,
            "reasoning_mode": reasoning or None,
            "access_channel": channel or None,
            "studio_players_tested": players_tested,
            "temp_scripts_cleaned": cleaned,
            "notes": notes or None,
        },
        "generated_at": now_iso(),
        "note": "Maintainer-recorded Roblox Studio runtime verification checklist. Base score (100) and optional bonus (+20) are tracked separately.",
    }

    if not getattr(args, "no_save", False):
        output_dir_arg = getattr(args, "output_dir", None)
        if output_dir_arg:
            out_dir = Path(output_dir_arg).resolve()
            out_dir.mkdir(parents=True, exist_ok=True)
        else:
            run_id = sanitize_path_segment(getattr(args, "run_id", None) or time.strftime("%Y%m%d_%H%M%S"))
            label_segment = sanitize_path_segment(label, "roblox-studio")
            out_dir = unique_dir(RUNS / "T03_ServerAuthority" / label_segment, run_id)
        payload["report_dir"] = str(out_dir)
        payload["report_path"] = str(out_dir / "result.json")
        save_t03_studio_artifacts(out_dir, payload)

    if getattr(args, "summary", False) or not scripted:
        print_t03_studio_summary(payload)
    else:
        print(json.dumps(payload, indent=2, ensure_ascii=True))
    return 0


def command_menu(args: argparse.Namespace) -> int:
    env_path = get_env_file(args)
    while True:
        try:
            provider = os.getenv("LUAUBENCH_PROVIDER", getattr(args, "provider", None) or "generic")
            model = os.getenv("LUAUBENCH_MODEL", "(not selected)")
            key_ready = bool(os.getenv("LUAUBENCH_API_KEY"))
            print("\n" + "=" * 58)
            print(f"Luau CodeBench v{BENCHMARK_VERSION} — Interactive CLI")
            print(f"API: {provider} | Key: {'ok' if key_ready else 'not set'} | Model: {model}")
            print("=" * 58)
            print("[Workspace & Local Evaluation]")
            print("  1. Doctor (check tools & tasks)")
            print("  2. Prepare clean workspace (T01/T02/T03)")
            print("  3. Evaluate workspace (T01/T02 — local Luau CLI)")
            print("  4. View saved runs & scores")
            print("[T03 — Roblox Studio Workflow]")
            print("  5. T03 local mock pre-check (NOT Roblox Studio)")
            print("  6. T03 record Roblox Studio runtime verification (+bonuses)")
            print("[Direct API Model Runner]")
            print("  7. Configure API (.env)")
            print("  8. List / select model (GET /v1/models)")
            print("  9. Check API + tool calling")
            print(" 10. Run API model benchmark (T01/T02)")
            print("  0. Exit")
            choice = input("Select: ").strip()
            if choice == "0":
                return 0
            if choice == "1":
                command_doctor(argparse.Namespace(luau=None, luau_analyze=None))
            elif choice == "2":
                task = prompt_choose_task(cli_only=False, prompt_label="Task")
                if not task:
                    continue
                default_out = str(Path(tempfile.gettempdir()) / f"LuauCodeBench-{task}-{time.strftime('%Y%m%d_%H%M%S')}")
                out = input(f"Output folder [{default_out}]: ").strip().strip('"') or default_out
                command_prepare(argparse.Namespace(task=task, output=out))
            elif choice == "3":
                task = prompt_choose_task(cli_only=True, prompt_label="CLI task")
                if not task:
                    continue
                ws = input("Workspace directory path: ").strip().strip('"')
                if not ws:
                    print("Workspace path cannot be empty.")
                    continue
                label = input("Run label [manual-cli]: ").strip() or "manual-cli"
                model_note = input("Model name (optional): ").strip() or None
                command_evaluate(argparse.Namespace(
                    task=task, workspace=ws, luau=None, luau_analyze=None,
                    label=label, model=model_note, run_id=None, output_dir=None,
                    no_save=False, summary=True,
                ))
            elif choice == "4":
                task_filter = input("Filter by task (blank for all): ").strip() or None
                command_runs(argparse.Namespace(task=task_filter, limit=20, json=False))
            elif choice == "5":
                ws = input("T03 workspace directory path: ").strip().strip('"')
                if not ws:
                    print("Workspace path cannot be empty.")
                    continue
                label = input("Run label [mock-precheck]: ").strip() or "mock-precheck"
                model_note = input("Model name (optional): ").strip() or None
                command_t03_mock(argparse.Namespace(
                    workspace=ws, luau=None, luau_analyze=None,
                    label=label, model=model_note, run_id=None, output_dir=None,
                    no_save=False, summary=True,
                ))
            elif choice == "6":
                label = input("Run label [roblox-studio]: ").strip() or "roblox-studio"
                command_t03_studio(argparse.Namespace(
                    label=label, model=None, reasoning=None, channel=None,
                    pass_all_core=False, failed_core=None, bonus_forcefield=False,
                    bonus_lifecycle=False, cleaned=False, notes=None, answers_json=None,
                    run_id=None, output_dir=None, no_save=False, summary=True,
                ))
            elif choice == "7":
                configure_interactively(env_path)
            elif choice == "8":
                select_model_interactively(args)
            elif choice == "9":
                model_id = os.getenv("LUAUBENCH_MODEL")
                if not model_id:
                    print("Select a model first (menu option 8).")
                    continue
                api_key_env, cfg = resolve_provider(args)
                client = OpenAICompatibleClient(ModelConfig(
                    provider=cfg["provider"], base_url=cfg["base_url"], api_key=os.getenv(api_key_env) or "",
                    model=model_id, temperature=None, auth_header=cfg["auth_header"], auth_prefix=cfg["auth_prefix"]
                ), http_backend=get_http_backend(args), curl_path=getattr(args, "curl_path", None))
                basic = client.probe_basic_completion()
                choices = basic.get("choices") or []
                text = ((choices[0].get("message") or {}).get("content") or "") if choices else ""
                print(f"Basic completion: PASS ({str(text)[:80]!r})")
                probe = client.probe_tool_calling()
                calls = (((probe.get("choices") or [{}])[0].get("message") or {}).get("tool_calls") or [])
                print("Tool calling: PASS" if calls else "Tool calling: FAIL (no tool_calls in the response)")
            elif choice == "10":
                model_id = os.getenv("LUAUBENCH_MODEL")
                if not model_id:
                    print("Select a model first (menu option 8).")
                    continue
                task = prompt_choose_task(cli_only=True, prompt_label="CLI task")
                if not task:
                    continue
                run_model(argparse.Namespace(
                    task=task, model=model_id, temperature=0.0, luau=None, luau_analyze=None, run_id=None,
                    provider=os.getenv("LUAUBENCH_PROVIDER", "custom"),
                    base_url=os.getenv("LUAUBENCH_BASE_URL"),
                    auth_header=os.getenv("LUAUBENCH_AUTH_HEADER"), auth_prefix=os.getenv("LUAUBENCH_AUTH_PREFIX"),
                    http_backend=get_http_backend(args), curl_path=getattr(args, "curl_path", None), env_file=str(env_path)
                ))
            else:
                print("Unknown choice.")
        except KeyboardInterrupt:
            print("\nCancelled.")
            return 0
        except SystemExit as exc:
            print(f"\n[Notice] {exc}")
        except Exception as exc:
            body = getattr(exc, "_luaubench_body", None)
            print(f"\n[Error] {type(exc).__name__}: {exc}")
            if body:
                print(str(body)[:1500])


def command_doctor(args: argparse.Namespace) -> int:
    luau = resolve_executable(args.luau, ("luau", "luau.exe"))
    analyzer = resolve_executable(args.luau_analyze, ("luau-analyze", "luau-analyze.exe"))
    print(f"Benchmark version: {BENCHMARK_VERSION}")
    print(f"Python: {sys.version.split()[0]}")
    print(f"Luau: {luau or 'NOT FOUND'}")
    print(f"Luau Analyze: {analyzer or 'NOT FOUND'}")
    print(f"Benchmark root: {ROOT}")
    print("Tasks:")
    for name, manifest in list_tasks():
        if is_cli_evaluable(manifest):
            mode = "local_luau_cli"
            hidden_ok = False
            try:
                resolve_hidden_test(name, TASKS / name)
                hidden_ok = True
            except SystemExit:
                hidden_ok = False
            needs_inv = TASK_EVAL_DEFAULTS.get(name, {}).get("invariants_mode") == "luau_script"
            inv_ok = (resolve_private_invariants(name, TASKS / name) is not None) if needs_inv else True
            status = "ready" if (hidden_ok and inv_ok) else f"missing private files (hidden={hidden_ok}, invariants={inv_ok})"
        else:
            mode = "roblox_studio"
            mock_ok = False
            try:
                resolve_t03_mock_test()
                mock_ok = True
            except SystemExit:
                mock_ok = False
            studio_ok = resolve_t03_studio_verifier() is not None
            extras = f"mock_precheck={'ready' if mock_ok else 'missing'}, studio_helper={'ready' if studio_ok else 'missing'}"
            status = f"Roblox Studio runtime only (not CLI-scored; {extras})"
        print(f"  - {name}: mode={mode}, {status}")
    if not luau:
        print("Install the official Luau Windows binaries, then put luau.exe on PATH or pass --luau PATH_TO_LUAU_EXE.")
    return 0 if luau else 2


def command_prepare(args: argparse.Namespace) -> int:
    output = Path(args.output).resolve()
    prepare_workspace(args.task, output)
    print(f"Prepared: {output}")
    return 0


def command_evaluate(args: argparse.Namespace) -> int:
    workspace = Path(args.workspace).resolve()
    luau = resolve_executable(args.luau, ("luau", "luau.exe"))
    analyzer = resolve_executable(args.luau_analyze, ("luau-analyze", "luau-analyze.exe"))
    if not luau:
        raise SystemExit("Luau runtime not found.")
    result = evaluate_task(args.task, workspace, luau, analyzer, before=None)
    result["workspace"] = str(workspace)
    label = getattr(args, "label", None) or "manual-cli"
    result["label"] = label
    if getattr(args, "model", None):
        result["model"] = args.model
    if not getattr(args, "no_save", False):
        output_dir_arg = getattr(args, "output_dir", None)
        if output_dir_arg:
            out_dir = Path(output_dir_arg).resolve()
            out_dir.mkdir(parents=True, exist_ok=True)
        else:
            run_id = sanitize_path_segment(getattr(args, "run_id", None) or time.strftime("%Y%m%d_%H%M%S"))
            label_segment = sanitize_path_segment(label, "manual-cli")
            out_dir = unique_dir(RUNS / args.task / label_segment, run_id)
        result["report_dir"] = str(out_dir)
        result["report_path"] = str(out_dir / "result.json")
        save_evaluation_artifacts(out_dir, result, result)
    if getattr(args, "summary", False):
        print_evaluation_summary(result)
    else:
        print(json.dumps(result, indent=2, ensure_ascii=True))
    return 0


def command_check_api(args: argparse.Namespace) -> int:
    args.model = get_model_id(args)
    api_key_env, provider_cfg = resolve_provider(args)
    args.provider = provider_cfg["provider"]
    client = OpenAICompatibleClient(ModelConfig(
        provider=args.provider,
        base_url=provider_cfg["base_url"],
        api_key=os.getenv(api_key_env) or "",
        model=args.model,
        temperature=None,
        auth_header=provider_cfg["auth_header"],
        auth_prefix=provider_cfg["auth_prefix"],
    ), http_backend=get_http_backend(args), curl_path=args.curl_path)

    def show_http_error(stage: str, exc: urllib.error.HTTPError) -> int:
        body = getattr(exc, "_luaubench_body", None)
        if body is None:
            try:
                body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                body = ""
        print(f"API probe failed during {stage}: HTTP {exc.code}")
        print(body[:4000])
        if exc.code == 502:
            print("HTTP 502 usually indicates an upstream gateway/provider failure; this run is not scored.")
        return 2

    # Stage 1: plain completion. This isolates key/endpoint/model availability
    # from tool-calling support.
    try:
        basic = client.probe_basic_completion()
    except urllib.error.HTTPError as exc:
        return show_http_error("basic completion", exc)
    except Exception as exc:
        print(f"API probe failed during basic completion: {type(exc).__name__}: {exc}")
        return 2

    basic_choices = basic.get("choices") or []
    if not basic_choices:
        print("API basic completion reached the provider, but it returned no choices.")
        print(json.dumps(basic, indent=2, ensure_ascii=False)[:4000])
        return 2
    basic_msg = basic_choices[0].get("message") or {}
    basic_text = basic_msg.get("content") or ""
    print(f"Basic completion: OK ({basic_text[:80]!r})")

    # Stage 2: actual function calling, matching the agent path used by benchmark runs.
    try:
        response = client.probe_tool_calling()
    except urllib.error.HTTPError as exc:
        return show_http_error("tool calling", exc)
    except Exception as exc:
        print(f"API probe failed during tool calling: {type(exc).__name__}: {exc}")
        return 2

    choices = response.get("choices") or []
    if not choices:
        print("Tool-calling probe failed: provider returned no choices.")
        print(json.dumps(response, indent=2, ensure_ascii=False)[:4000])
        return 2
    message = choices[0].get("message") or {}
    calls = message.get("tool_calls") or []
    if not calls:
        print("Basic inference works, but the model did not return a tool call.")
        print("The route is reachable, but this model/provider combination is not suitable for the agent benchmark runner.")
        return 2
    print(f"API OK. Tool calling works: {args.model}")
    return 0


def command_list_models(args: argparse.Namespace) -> int:
    api_key_env, provider_cfg = resolve_provider(args)
    args.provider = provider_cfg["provider"]
    client = OpenAICompatibleClient(ModelConfig(
        provider=args.provider,
        base_url=provider_cfg["base_url"],
        api_key=os.getenv(api_key_env) or "",
        model="__unused__",
        temperature=None,
        auth_header=provider_cfg["auth_header"],
        auth_prefix=provider_cfg["auth_prefix"],
    ), http_backend=get_http_backend(args), curl_path=args.curl_path)
    try:
        response = client.list_models()
    except urllib.error.HTTPError as exc:
        body = getattr(exc, "_luaubench_body", None)
        if body is None:
            body = exc.read().decode("utf-8", errors="replace")
        print(f"API models request failed: HTTP {exc.code}")
        print(body[:4000])
        if exc.code == 403 and "cloudflare" in body.lower():
            print("NOTE: model listing is optional. Use the provider's model catalog and pass the exact model ID to --model.")
            print("A benchmark run does not call /models; it only needs POST /chat/completions with tool calling.")
        return 2
    except Exception as exc:
        print(f"API models request failed: {type(exc).__name__}: {exc}")
        return 2

    rows = extract_model_rows(response)
    if not rows:
        print(json.dumps(response, indent=2, ensure_ascii=False)[:8000])
        return 0
    for row in rows:
        meta = row["metadata"]
        caps = meta.get("capabilities", {}) if isinstance(meta, dict) else {}
        if not isinstance(caps, dict):
            caps = {}
        tools = caps.get("tools", meta.get("tools", ""))
        reasoning = caps.get("reasoning", meta.get("reasoning", ""))
        vision = caps.get("vision", meta.get("vision", ""))
        context = meta.get("context_length", meta.get("context_window", ""))
        print(f"{row['id']}\ttools={tools}\treasoning={reasoning}\tvision={vision}\tcontext={context}")
    print(f"Models: {len(rows)}")
    return 0


def add_provider_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--provider", default=None, help="Logical provider label; defaults to LUAUBENCH_PROVIDER in .env.")
    parser.add_argument("--base-url", default=None, help="OpenAI-compatible base URL; .env LUAUBENCH_BASE_URL is preferred when set.")
    parser.add_argument("--auth-header", default=None, help="Authentication header, default: Authorization")
    parser.add_argument("--auth-prefix", default=None, help="Authentication prefix, default: Bearer")
    parser.add_argument("--http-backend", choices=["auto", "urllib", "curl"], default=None, help="HTTP transport; defaults to LUAUBENCH_HTTP_BACKEND or auto.")
    parser.add_argument("--env-file", default=None, help="Path to .env file (default: benchmark root/.env).")
    parser.add_argument("--curl", dest="curl_path", default=None, help="Optional path to curl executable.")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=f"Luau CodeBench v{BENCHMARK_VERSION} runner")
    sub = p.add_subparsers(dest="command", required=False)

    ca = sub.add_parser("check-api", help="Validate a provider key and model endpoint")
    ca.add_argument("--model", default=None, help="Model ID; defaults to LUAUBENCH_MODEL in .env.")
    add_provider_args(ca)
    ca.set_defaults(func=command_check_api)

    lm = sub.add_parser("list-models", help="List models exposed by an OpenAI-compatible provider")
    add_provider_args(lm)
    lm.set_defaults(func=command_list_models)

    mm = sub.add_parser("menu", help="Interactive local CLI (also launched when called with no arguments)")
    add_provider_args(mm)
    mm.set_defaults(func=command_menu)

    sm = sub.add_parser("select-model", help="Fetch /models and interactively save the selected model to .env")
    add_provider_args(sm)
    sm.set_defaults(func=command_select_model)

    d = sub.add_parser("doctor", help="Check Python/Luau tooling and task evaluator status")
    d.add_argument("--luau")
    d.add_argument("--luau-analyze")
    d.set_defaults(func=command_doctor)

    tk = sub.add_parser("tasks", help="List available benchmark tasks and evaluator modes")
    tk.add_argument("--json", action="store_true", help="Output JSON")
    tk.set_defaults(func=command_tasks)

    rn = sub.add_parser("runs", aliases=["history"], help="Show saved benchmark runs and scores from runs/")
    rn.add_argument("--task", default=None, help="Filter by task name")
    rn.add_argument("--limit", type=int, default=20, help="Maximum number of rows (default: 20)")
    rn.add_argument("--json", action="store_true", help="Output JSON")
    rn.set_defaults(func=command_runs)

    pr = sub.add_parser("prepare", help="Create a clean model-facing workspace")
    pr.add_argument("task")
    pr.add_argument("output")
    pr.set_defaults(func=command_prepare)

    ev = sub.add_parser("evaluate", help="Evaluate an existing CLI workspace (T01/T02) and save reports to runs/")
    ev.add_argument("task")
    ev.add_argument("workspace")
    ev.add_argument("--luau")
    ev.add_argument("--luau-analyze")
    ev.add_argument("--label", default="manual-cli", help="Subfolder label under runs/<TASK>/ (default: manual-cli)")
    ev.add_argument("--model", default=None, help="Optional model name recorded in result.json")
    ev.add_argument("--run-id", default=None, help="Optional run ID folder name (default: timestamp)")
    ev.add_argument("--output-dir", default=None, help="Optional explicit directory to write result.json and logs")
    ev.add_argument("--no-save", action="store_true", help="Print output only without writing files to disk")
    ev.add_argument("--summary", action="store_true", help="Print a human-readable scorecard instead of JSON")
    ev.set_defaults(func=command_evaluate)

    tm = sub.add_parser("t03-mock", help="Run T03 local mock pre-check (NOT a Roblox Studio runtime test)")
    tm.add_argument("workspace")
    tm.add_argument("--luau")
    tm.add_argument("--luau-analyze")
    tm.add_argument("--label", default="mock-precheck", help="Subfolder label under runs/T03_ServerAuthority/ (default: mock-precheck)")
    tm.add_argument("--model", default=None, help="Optional model name recorded in result.json")
    tm.add_argument("--run-id", default=None, help="Optional run ID folder name (default: timestamp)")
    tm.add_argument("--output-dir", default=None, help="Optional explicit directory to write result.json and logs")
    tm.add_argument("--no-save", action="store_true", help="Print output only without writing files to disk")
    tm.add_argument("--summary", action="store_true", help="Print a human-readable summary instead of JSON")
    tm.set_defaults(func=command_t03_mock)

    ts = sub.add_parser("t03-studio", help="Record a verified T03 Roblox Studio runtime checklist (+bonuses)")
    ts.add_argument("--label", default="roblox-studio", help="Subfolder label under runs/T03_ServerAuthority/ (default: roblox-studio)")
    ts.add_argument("--model", default=None, help="Model name")
    ts.add_argument("--reasoning", default=None, help="Reasoning/thinking mode")
    ts.add_argument("--channel", default=None, help="Access channel (Antigravity, API, OpenCode, etc.)")
    ts.add_argument("--pass-all-core", action="store_true", help="Scripted mode: mark R01-R10 passed (combine with --failed-core)")
    ts.add_argument("--failed-core", default=None, help="Comma-separated failed core check IDs (e.g. R04,R07)")
    ts.add_argument("--bonus-forcefield", action="store_true", help="Mark B01 ForceField bonus (+10) passed")
    ts.add_argument("--bonus-lifecycle", action="store_true", help="Mark B02 Start/Stop lifecycle bonus (+10) passed")
    ts.add_argument("--cleaned", action="store_true", help="Confirm temporary Studio test scripts were removed")
    ts.add_argument("--notes", default=None, help="Optional notes")
    ts.add_argument("--answers-json", default=None, help="Path to JSON file containing checklist answers")
    ts.add_argument("--run-id", default=None, help="Optional run ID folder name (default: timestamp)")
    ts.add_argument("--output-dir", default=None, help="Optional explicit directory to write result.json and log")
    ts.add_argument("--no-save", action="store_true", help="Print output only without writing files to disk")
    ts.add_argument("--summary", action="store_true", help="Print a human-readable scorecard instead of JSON")
    ts.set_defaults(func=command_t03_studio)

    rm = sub.add_parser("run-model", help="Run a model using an OpenAI-compatible chat API")
    rm.add_argument("task")
    rm.add_argument("--model", default=None, help="Model ID; defaults to LUAUBENCH_MODEL in .env.")
    rm.add_argument("--temperature", type=float, default=0.0)
    rm.add_argument("--luau")
    rm.add_argument("--luau-analyze")
    rm.add_argument("--run-id")
    add_provider_args(rm)
    rm.set_defaults(func=run_model)
    return p


if __name__ == "__main__":
    parser = build_parser()
    args = parser.parse_args()
    env_file = get_env_file(args)
    load_dotenv(env_file)
    if not getattr(args, "command", None):
        args = argparse.Namespace(
            command="menu",
            provider=None,
            base_url=None,
            auth_header=None,
            auth_prefix=None,
            http_backend=None,
            env_file=None,
            curl_path=None,
            func=command_menu,
        )
    if hasattr(args, "model") and not getattr(args, "model", None):
        args.model = os.getenv("LUAUBENCH_MODEL")
    raise SystemExit(args.func(args))
