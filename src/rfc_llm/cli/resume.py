"""Resume, run manifest, `.last_run`, CSV ledger tracking, portable path rebasing, and cost telemetry helpers."""

from __future__ import annotations

import csv
import datetime as dt
import json
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from rfc_llm.system_config import SYSTEM_CONFIG

__all__ = [
    "LAST_RUN_SENTINEL",
    "CpsaRunOptions",
    "_print_cost_breakdown",
    "natural_rfc_sort_key",
    "get_completed_rfc_ids",
    "get_failed_rfc_ids",
    "get_eligible_rfc_count",
    "_is_localhost_binding",
    "_list_recent_run_dirs",
    "_summarize_run_dir",
    "_infer_models_from_csv",
    "_to_portable_relpath",
    "_resolve_portable_path",
    "strip_cli_prefix_tokens",
    "options_from_click_params",
    "apply_manifest_cli_args",
    "_build_resume_command_string",
    "_save_run_manifest_and_last_run",
]

LAST_RUN_SENTINEL = "__LAST_RUN__"


@dataclass
class CpsaRunOptions:
    """Normalized option bag for `rfc-llm cpsa` runs and resume state merging."""

    target_paths: List[str] = field(default_factory=list)
    resume: Optional[str] = None
    output_dir: Optional[str] = None

    # Global LLM overrides
    model: Optional[str] = None
    max_tokens: Optional[int] = None
    timeout: Optional[int] = None
    reasoning_effort: Optional[str] = None
    max_cost_usd: Optional[float] = None
    max_batch_cost_usd: Optional[float] = None

    # Stage LLM overrides
    router_model: Optional[str] = None
    router_max_tokens: Optional[int] = None
    router_timeout: Optional[int] = None

    distill_model: Optional[str] = None
    distill_max_tokens: Optional[int] = None
    distill_timeout: Optional[int] = None

    extract_model: Optional[str] = None
    extract_max_tokens: Optional[int] = None
    extract_timeout: Optional[int] = None
    extract_reasoning_effort: Optional[str] = None

    query_model: Optional[str] = None
    query_max_tokens: Optional[int] = None
    query_timeout: Optional[int] = None

    repair_model: Optional[str] = None
    repair_max_tokens: Optional[int] = None
    repair_timeout: Optional[int] = None
    repair_reasoning_effort: Optional[str] = None

    # MITRE CPSA binary timeouts
    cpsa_timeout: int = SYSTEM_CONFIG.CPSA_TIMEOUT_SECONDS
    roletran_timeout: int = SYSTEM_CONFIG.ROLETRAN_TIMEOUT_SECONDS

    # RFC distillation, batching, and CSV filtering
    rfc_style: bool = False
    refresh_rfc_style: bool = False
    limit: Optional[int] = None
    target_eligible: Optional[int] = None
    pattern: str = "rfc*.txt"
    skip_completed: bool = False
    retry_failed: bool = False
    random: bool = False
    tier0_eligible_only: bool = False
    force: bool = False
    csv: Optional[str] = None
    keep_ineligible: bool = False

    # Live visualizer
    visualize: bool = True
    keep_alive: int = 0
    host: str = "127.0.0.1"
    port: int = 8080


def _print_cost_breakdown(cost_summary: dict, title: str = "COST & TOKEN TELEMETRY") -> None:
    """Prints a formatted breakdown of USD cost and tokens by model role."""
    roles = cost_summary.get("roles", {})
    role_labels = [
        ("router", "Router Model"),
        ("extraction", "Extraction Model"),
        ("query", "Query/Searcher Model"),
        ("repair", "Repair Model"),
    ]
    dist_b = roles.get("distiller", {}) or {}
    if int(dist_b.get("calls", 0)) > 0 or float(dist_b.get("cost_usd", 0.0)) > 0.0:
        role_labels.append(("distiller", "Distiller Model"))
    print(f"\n[{title}]")
    for role_key, label in role_labels:
        rb = roles.get(role_key, {})
        mod = rb.get("model") or "n/a"
        usd = float(rb.get("cost_usd", 0.0))
        calls = int(rb.get("calls", 0))
        toks = int(rb.get("total_tokens", 0))
        print(f" - {label:<20}: ${usd:.4f} ({calls} calls, {toks:,} tokens) [{mod}]")
    tot_usd = float(cost_summary.get("total_cost_usd", 0.0))
    tot_calls = int(cost_summary.get("total_calls", 0))
    tot_toks = int(cost_summary.get("total_tokens", 0))
    print(f" - {'Total Run Cost':<20}: ${tot_usd:.4f} ({tot_calls} calls, {tot_toks:,} tokens)")


def natural_rfc_sort_key(file_path: Path):
    """Sorts RFC files by integer number if present (e.g. rfc10 before rfc100)."""
    match = re.search(r"rfc(\d+)", file_path.stem.lower())
    if match:
        return (0, int(match.group(1)))
    return (1, file_path.name)


def get_completed_rfc_ids(csv_path: Optional[Path] = None) -> Set[str]:
    """Reads a pipeline_runs.csv ledger to retrieve RFC IDs that were already evaluated."""
    target_csv = csv_path or (SYSTEM_CONFIG.LOGS_DIR / "pipeline_runs.csv")
    if not target_csv.exists():
        return set()

    completed: Set[str] = set()
    try:
        with open(target_csv, "r", encoding="utf-8", errors="ignore") as f:
            reader = csv.DictReader(f)
            for row in reader:
                rfc_val = row.get("rfc_id", "").strip()
                if rfc_val:
                    clean_id = rfc_val.upper().replace(" ", "").replace("_", "")
                    completed.add(clean_id)
    except Exception:
        pass
    return completed


def get_failed_rfc_ids(csv_path: Optional[Path] = None) -> Set[str]:
    """Reads a pipeline_runs.csv ledger to retrieve RFC IDs whose latest status is FAILED or PARTIAL."""
    target_csv = csv_path or (SYSTEM_CONFIG.LOGS_DIR / "pipeline_runs.csv")
    if not target_csv.exists():
        return set()

    failed: Set[str] = set()
    try:
        with open(target_csv, "r", encoding="utf-8", errors="ignore") as f:
            reader = csv.DictReader(f)
            for row in reader:
                rfc_val = row.get("rfc_id", "").strip()
                status_val = (row.get("status") or "").strip().upper()
                if rfc_val and status_val in {"FAILED", "PARTIAL"}:
                    clean_id = rfc_val.upper().replace(" ", "").replace("_", "")
                    failed.add(clean_id)
    except Exception:
        pass
    return failed


def get_eligible_rfc_count(csv_path: Optional[Path] = None) -> int:
    """Counts how many already-recorded RFC rows in pipeline_runs.csv were eligible protocols."""
    target_csv = csv_path or (SYSTEM_CONFIG.LOGS_DIR / "pipeline_runs.csv")
    if not target_csv.exists():
        return 0
    count = 0
    try:
        with open(target_csv, "r", encoding="utf-8", errors="ignore") as f:
            reader = csv.DictReader(f)
            for row in reader:
                if (row.get("is_eligible") or "").strip().lower() == "true":
                    count += 1
    except Exception:
        pass
    return count


def _is_localhost_binding(host: str) -> bool:
    """Returns True when the visualizer host is bound to a local loopback address."""
    return (host or "127.0.0.1").strip().lower() in {"127.0.0.1", "localhost", "::1"}


def _list_recent_run_dirs(base_output_dir: Path, limit: int = 3) -> List[Path]:
    """Returns the most recent `run_*` directories inside `base_output_dir`, sorted newest-first."""
    if not base_output_dir.exists():
        return []
    candidates = [
        d
        for d in base_output_dir.iterdir()
        if d.is_dir() and d.name.startswith("run_")
    ]
    candidates.sort(key=lambda d: (d.name, d.stat().st_mtime), reverse=True)
    return candidates[:limit]


def _summarize_run_dir(run_dir: Path) -> str:
    """Returns a concise one-line progress summary for a `run_*` directory."""
    csv_file = run_dir / "pipeline_runs.csv"
    idx_file = run_dir / "metadata_index.json"
    total_rows = 0
    eligible_rows = 0
    verified_rows = 0
    model_hint = ""

    if csv_file.exists() and csv_file.stat().st_size > 0:
        try:
            with open(csv_file, "r", encoding="utf-8", errors="ignore") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    if not row.get("rfc_id"):
                        continue
                    total_rows += 1
                    if (row.get("is_eligible") or "").strip().lower() == "true":
                        eligible_rows += 1
                    if (row.get("status") or "").strip().upper() == "VERIFIED":
                        verified_rows += 1
                    if not model_hint:
                        model_hint = row.get("extraction_model") or row.get("router_model") or ""
        except Exception:
            pass
    elif idx_file.exists():
        try:
            idx_data = json.loads(idx_file.read_text(encoding="utf-8", errors="ignore"))
            runs = idx_data.get("runs") or []
            filtered = idx_data.get("filtered_rfcs") or []
            eligible_rows = sum(1 for r in runs if r.get("is_eligible", True))
            verified_rows = sum(1 for r in runs if r.get("build_successful"))
            total_rows = int(idx_data.get("total_rfcs_processed") or (len(runs) + len(filtered)))
        except Exception:
            pass

    manifest_file = run_dir / "run_manifest.json"
    if not model_hint and manifest_file.exists():
        try:
            m_data = json.loads(manifest_file.read_text(encoding="utf-8", errors="ignore"))
            cli_a = m_data.get("cli_args") or {}
            model_hint = (
                cli_a.get("model")
                or cli_a.get("extract_model")
                or cli_a.get("extraction_model")
                or ""
            )
        except Exception:
            pass

    model_str = f" | model: {model_hint}" if model_hint else ""
    return f"{total_rows} processed, {eligible_rows} eligible, {verified_rows} verified{model_str}"


def _infer_models_from_csv(csv_file: Path) -> Dict[str, Optional[str]]:
    """Infers stage model overrides from the most recent row of an existing pipeline_runs.csv."""
    inferred: Dict[str, Optional[str]] = {
        "router_model": None,
        "extraction_model": None,
        "repair_model": None,
        "query_model": None,
    }
    if not csv_file.exists() or csv_file.stat().st_size == 0:
        return inferred
    try:
        with open(csv_file, "r", encoding="utf-8", errors="ignore") as f:
            reader = csv.DictReader(f)
            last_row = None
            for row in reader:
                if row.get("rfc_id"):
                    last_row = row
            if last_row:
                for key in tuple(inferred.keys()):
                    val = (last_row.get(key) or "").strip()
                    if val:
                        inferred[key] = val
    except Exception:
        pass
    return inferred


def _to_portable_relpath(p: Path) -> str:
    """Converts a path inside the repository to a portable project-relative path string."""
    try:
        return str(p.resolve().relative_to(SYSTEM_CONFIG.PROJECT_ROOT.resolve()))
    except ValueError:
        return str(p)


def _resolve_portable_path(raw_str: str, base_dir: Optional[Path] = None) -> Optional[Path]:
    """Resolves a path string that may be project-relative or an absolute path from another PC."""
    if not raw_str:
        return None
    cand = Path(raw_str).expanduser()
    if cand.exists():
        return cand.resolve()

    proj_cand = SYSTEM_CONFIG.PROJECT_ROOT / raw_str
    if proj_cand.exists():
        return proj_cand.resolve()

    if base_dir is not None:
        for b_cand in (base_dir / raw_str, base_dir / cand.name):
            if b_cand.exists():
                return b_cand.resolve()

    # Rebase absolute paths originating from another machine/user directory
    parts = cand.parts
    for anchor in ("refrences", "output", "data", "logs"):
        if anchor in parts:
            idx = parts.index(anchor)
            rebased = SYSTEM_CONFIG.PROJECT_ROOT.joinpath(*parts[idx:])
            if rebased.exists():
                return rebased.resolve()

    if cand.name.lower().startswith("rfc") and cand.suffix.lower() == ".txt":
        fallback_rfc = SYSTEM_CONFIG.PROJECT_ROOT / "refrences" / "all_RFCs" / cand.name
        if fallback_rfc.exists():
            return fallback_rfc.resolve()

    return None


def strip_cli_prefix_tokens(tokens: List[str]) -> List[str]:
    """Strips leading executable, python interpreter, module, and `cpsa` subcommand tokens."""
    out = list(tokens)
    while out:
        head = out[0]
        base = Path(head).name
        if base in {"rfc-llm", "pipeline.py"}:
            out.pop(0)
            continue
        if head.endswith("cli/app.py") or head.endswith("cli\\app.py"):
            out.pop(0)
            continue
        if base in {"python", "python3"} or base.startswith("python3."):
            out.pop(0)
            if len(out) >= 2 and out[0] == "-m" and out[1].startswith("rfc_llm"):
                out.pop(0)
                out.pop(0)
            continue
        break
    if out and out[0] == "cpsa":
        out.pop(0)
    return out


def options_from_click_params(params: Dict[str, Any]) -> CpsaRunOptions:
    """Constructs a `CpsaRunOptions` instance from parsed Click/Typer command parameters."""
    opts = CpsaRunOptions()
    for key, val in params.items():
        if key == "target_paths":
            opts.target_paths = list(val) if val else []
        elif hasattr(opts, key):
            setattr(opts, key, val)
    return opts


def apply_manifest_cli_args(options: CpsaRunOptions, saved_cli: Dict[str, Any]) -> None:
    """Applies saved `run_manifest.json` `cli_args` onto `options`, supporting legacy key names."""
    legacy_aliases = {
        "extraction_model": "extract_model",
        "extraction_max_tokens": "extract_max_tokens",
        "extraction_timeout": "extract_timeout",
    }
    for k, v in saved_cli.items():
        if v is None:
            continue
        if k == "no_visualize":
            if "visualize" not in saved_cli:
                options.visualize = not bool(v)
            continue
        target_key = legacy_aliases.get(k, k)
        if k in legacy_aliases and saved_cli.get(target_key) is not None:
            continue
        if hasattr(options, target_key):
            setattr(options, target_key, v)


def _get_opt(args: Any, primary: str, *aliases: str, default: Any = None) -> Any:
    """Reads an attribute from `CpsaRunOptions` or a duck-typed namespace with fallback aliases."""
    for name in (primary, *aliases):
        val = getattr(args, name, None)
        if val is not None:
            return val
    return default


def _build_resume_command_string(
    run_root_dir: Path,
    targets: List[Path],
    args: Any,
) -> str:
    """Builds the full expanded `rfc-llm cpsa -r <run_dir> ...` command string saved to `output/.last_run`."""
    run_arg = _to_portable_relpath(run_root_dir)
    cmd: List[str] = ["rfc-llm", "cpsa", "-r", run_arg]
    for t in targets:
        cmd.append(_to_portable_relpath(t))

    # Global LLM flags
    model = _get_opt(args, "model")
    if model:
        cmd.extend(["--model", str(model)])
    max_tokens = _get_opt(args, "max_tokens")
    if max_tokens is not None:
        cmd.extend(["--max-tokens", str(int(max_tokens))])
    timeout = _get_opt(args, "timeout")
    if timeout is not None:
        cmd.extend(["--timeout", str(int(timeout))])
    reasoning_effort = _get_opt(args, "reasoning_effort")
    if reasoning_effort:
        cmd.extend(["--reasoning-effort", str(reasoning_effort)])
    max_cost_usd = _get_opt(args, "max_cost_usd")
    if max_cost_usd is not None:
        cmd.extend(["--max-cost-usd", str(float(max_cost_usd))])
    max_batch_cost_usd = _get_opt(args, "max_batch_cost_usd")
    if max_batch_cost_usd is not None:
        cmd.extend(["--max-batch-cost-usd", str(float(max_batch_cost_usd))])

    # Per-stage model flags
    router_model = _get_opt(args, "router_model")
    if router_model:
        cmd.extend(["--router-model", str(router_model)])
    distill_model = _get_opt(args, "distill_model")
    if distill_model:
        cmd.extend(["--distill-model", str(distill_model)])
    extract_model = _get_opt(args, "extract_model", "extraction_model")
    if extract_model:
        cmd.extend(["--extract-model", str(extract_model)])
    query_model = _get_opt(args, "query_model")
    if query_model:
        cmd.extend(["--query-model", str(query_model)])
    repair_model = _get_opt(args, "repair_model")
    if repair_model:
        cmd.extend(["--repair-model", str(repair_model)])

    # Per-stage max_tokens flags
    stage_max_tokens_flags = (
        ("router_max_tokens", (), "--router-max-tokens"),
        ("distill_max_tokens", (), "--distill-max-tokens"),
        ("extract_max_tokens", ("extraction_max_tokens",), "--extract-max-tokens"),
        ("query_max_tokens", (), "--query-max-tokens"),
        ("repair_max_tokens", (), "--repair-max-tokens"),
    )
    for attr, aliases, flag in stage_max_tokens_flags:
        val = _get_opt(args, attr, *aliases)
        if val is not None:
            cmd.extend([flag, str(int(val))])

    # Per-stage timeout flags
    stage_timeout_flags = (
        ("router_timeout", (), "--router-timeout"),
        ("distill_timeout", (), "--distill-timeout"),
        ("extract_timeout", ("extraction_timeout",), "--extract-timeout"),
        ("query_timeout", (), "--query-timeout"),
        ("repair_timeout", (), "--repair-timeout"),
    )
    for attr, aliases, flag in stage_timeout_flags:
        val = _get_opt(args, attr, *aliases)
        if val is not None:
            cmd.extend([flag, str(int(val))])

    extract_effort = _get_opt(args, "extract_reasoning_effort", "extraction_reasoning_effort")
    if extract_effort:
        cmd.extend(["--extract-reasoning-effort", str(extract_effort)])
    repair_effort = _get_opt(args, "repair_reasoning_effort")
    if repair_effort:
        cmd.extend(["--repair-reasoning-effort", str(repair_effort)])

    # MITRE CPSA binary timeout overrides (only emit when non-default)
    cpsa_timeout = _get_opt(args, "cpsa_timeout")
    if cpsa_timeout is not None and int(cpsa_timeout) != SYSTEM_CONFIG.CPSA_TIMEOUT_SECONDS:
        cmd.extend(["--cpsa-timeout", str(int(cpsa_timeout))])
    roletran_timeout = _get_opt(args, "roletran_timeout")
    if roletran_timeout is not None and int(roletran_timeout) != SYSTEM_CONFIG.ROLETRAN_TIMEOUT_SECONDS:
        cmd.extend(["--roletran-timeout", str(int(roletran_timeout))])

    # RFC distillation, batch, and filtering flags
    if getattr(args, "rfc_style", False):
        cmd.append("--rfc-style")
    if getattr(args, "refresh_rfc_style", False):
        cmd.append("--refresh-rfc-style")
    if getattr(args, "limit", None) is not None:
        cmd.extend(["--limit", str(args.limit)])
    if getattr(args, "target_eligible", None) is not None:
        cmd.extend(["--target-eligible", str(args.target_eligible)])
    pattern = getattr(args, "pattern", None)
    if pattern and pattern != "rfc*.txt":
        cmd.extend(["--pattern", str(pattern)])
    if getattr(args, "tier0_eligible_only", False):
        cmd.append("--tier0-eligible-only")
    if getattr(args, "force", False):
        cmd.append("--force")
    if getattr(args, "random", False):
        cmd.append("--random")
    if getattr(args, "retry_failed", False):
        cmd.append("--retry-failed")
    if getattr(args, "keep_ineligible", False):
        cmd.append("--keep-ineligible")

    visualize_attr = getattr(args, "visualize", None)
    no_visualize_attr = getattr(args, "no_visualize", None)
    if visualize_attr is False or (visualize_attr is None and bool(no_visualize_attr)):
        cmd.append("--no-visualize")

    keep_alive = getattr(args, "keep_alive", 0)
    if keep_alive and int(keep_alive) != 0:
        cmd.extend(["--keep-alive", str(int(keep_alive))])
    host = getattr(args, "host", "127.0.0.1")
    if host and host != "127.0.0.1":
        cmd.extend(["--host", str(host)])
    port = getattr(args, "port", 8080)
    if port and int(port) != 8080:
        cmd.extend(["--port", str(int(port))])

    return shlex.join(cmd)


def _save_run_manifest_and_last_run(
    run_root_dir: Path,
    base_output_dir: Path,
    targets: List[Path],
    args: Any,
    planned_rfc_files: List[Path],
) -> Tuple[Path, Path, str]:
    """Writes `<run_root_dir>/run_manifest.json` and updates `<base_output_dir>/.last_run` with the full resume command."""
    run_root_dir.mkdir(parents=True, exist_ok=True)
    base_output_dir.mkdir(parents=True, exist_ok=True)

    resume_cmd = _build_resume_command_string(run_root_dir, targets, args)
    last_run_path = base_output_dir / ".last_run"
    last_run_path.write_text(resume_cmd + "\n", encoding="utf-8")

    manifest_path = run_root_dir / "run_manifest.json"
    now_utc = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    existing_created = now_utc
    if manifest_path.exists():
        try:
            old_m = json.loads(manifest_path.read_text(encoding="utf-8"))
            existing_created = old_m.get("created_at_utc") or now_utc
        except Exception:
            pass

    visualize_attr = getattr(args, "visualize", None)
    no_visualize_attr = getattr(args, "no_visualize", None)
    if visualize_attr is not None:
        is_visualize = bool(visualize_attr)
    else:
        is_visualize = not bool(no_visualize_attr)

    extract_model = _get_opt(args, "extract_model", "extraction_model")
    extract_max_tokens = _get_opt(args, "extract_max_tokens", "extraction_max_tokens")
    extract_timeout = _get_opt(args, "extract_timeout", "extraction_timeout")

    manifest_payload = {
        "schema_version": "1.1.0",
        "run_root_dir": _to_portable_relpath(run_root_dir),
        "resume_command": resume_cmd,
        "created_at_utc": existing_created,
        "updated_at_utc": now_utc,
        "targets": [_to_portable_relpath(t) for t in targets],
        "cli_args": {
            "model": _get_opt(args, "model"),
            "max_tokens": _get_opt(args, "max_tokens"),
            "timeout": _get_opt(args, "timeout"),
            "reasoning_effort": _get_opt(args, "reasoning_effort"),
            "max_cost_usd": _get_opt(args, "max_cost_usd"),
            "max_batch_cost_usd": _get_opt(args, "max_batch_cost_usd"),
            "router_model": _get_opt(args, "router_model"),
            "router_max_tokens": _get_opt(args, "router_max_tokens"),
            "router_timeout": _get_opt(args, "router_timeout"),
            "distill_model": _get_opt(args, "distill_model"),
            "distill_max_tokens": _get_opt(args, "distill_max_tokens"),
            "distill_timeout": _get_opt(args, "distill_timeout"),
            "extract_model": extract_model,
            "extract_max_tokens": extract_max_tokens,
            "extract_timeout": extract_timeout,
            "extract_reasoning_effort": _get_opt(args, "extract_reasoning_effort", "extraction_reasoning_effort"),
            "query_model": _get_opt(args, "query_model"),
            "query_max_tokens": _get_opt(args, "query_max_tokens"),
            "query_timeout": _get_opt(args, "query_timeout"),
            "repair_model": _get_opt(args, "repair_model"),
            "repair_max_tokens": _get_opt(args, "repair_max_tokens"),
            "repair_timeout": _get_opt(args, "repair_timeout"),
            "repair_reasoning_effort": _get_opt(args, "repair_reasoning_effort"),
            "cpsa_timeout": int(_get_opt(args, "cpsa_timeout", default=SYSTEM_CONFIG.CPSA_TIMEOUT_SECONDS)),
            "roletran_timeout": int(_get_opt(args, "roletran_timeout", default=SYSTEM_CONFIG.ROLETRAN_TIMEOUT_SECONDS)),
            "rfc_style": bool(getattr(args, "rfc_style", False)),
            "refresh_rfc_style": bool(getattr(args, "refresh_rfc_style", False)),
            "limit": getattr(args, "limit", None),
            "target_eligible": getattr(args, "target_eligible", None),
            "pattern": getattr(args, "pattern", "rfc*.txt"),
            "tier0_eligible_only": bool(getattr(args, "tier0_eligible_only", False)),
            "force": bool(getattr(args, "force", False)),
            "random": bool(getattr(args, "random", False)),
            "retry_failed": bool(getattr(args, "retry_failed", False)),
            "keep_ineligible": bool(getattr(args, "keep_ineligible", False)),
            "skip_completed": bool(getattr(args, "skip_completed", False)),
            "visualize": is_visualize,
            "no_visualize": not is_visualize,
            "keep_alive": int(getattr(args, "keep_alive", 0) or 0),
            "host": getattr(args, "host", "127.0.0.1"),
            "port": int(getattr(args, "port", 8080)),
        },
        "planned_rfc_files": [_to_portable_relpath(f) for f in planned_rfc_files],
    }
    manifest_path.write_text(json.dumps(manifest_payload, indent=2), encoding="utf-8")
    return manifest_path, last_run_path, resume_cmd
