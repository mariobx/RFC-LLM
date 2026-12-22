"""Typer command for `rfc-llm cpsa`: End-to-End RFC-to-MITRE-CPSA synthesis pipeline."""

from __future__ import annotations

import datetime as dt
import json
import random as _random
import re
import shlex
import sys
import time
import webbrowser
from pathlib import Path
from typing import Annotated, Any, Dict, List, Optional

import typer

from rfc_llm.cli.resume import (
    LAST_RUN_SENTINEL,
    CpsaRunOptions,
    _build_resume_command_string,
    _infer_models_from_csv,
    _is_localhost_binding,
    _list_recent_run_dirs,
    _print_cost_breakdown,
    _resolve_portable_path,
    _save_run_manifest_and_last_run,
    _summarize_run_dir,
    apply_manifest_cli_args,
    get_completed_rfc_ids,
    get_eligible_rfc_count,
    get_failed_rfc_ids,
    natural_rfc_sort_key,
    options_from_click_params,
    strip_cli_prefix_tokens,
)
from rfc_llm.cost_tracker import GLOBAL_COST_TRACKER
from rfc_llm.document_ingestion.pdf_and_book_splitter import (
    SUPPORTED_BOOK_EXTENSIONS,
    split_books_directory,
)
from rfc_llm.document_ingestion.rfc_header_filter import filter_rfc_header
from rfc_llm.logging_config import PipelineMetricsCSVLogger
from rfc_llm.main_pipeline_orchestrator import (
    PipelineExecutionSummary,
    run_rfc_translation_pipeline,
)
from rfc_llm.pipeline_events import GLOBAL_EVENT_BUS
from rfc_llm.system_config import STAGE_DEFAULT_TIMEOUTS, SYSTEM_CONFIG, StageLLMConfig
from rfc_llm.visualizer.server import run_visualizer_in_background

__all__ = [
    "cpsa_command",
    "_resolve_cpsa_stage_configs",
    "_is_localhost_binding",
    "_build_resume_command_string",
    "_save_run_manifest_and_last_run",
    "_resolve_portable_path",
]


def _parse_saved_resume_tokens(
    ctx: typer.Context,
    tokens: List[str],
) -> Optional[CpsaRunOptions]:
    """Parses saved `.last_run` or `run_manifest.json` tokens using the active `cpsa` Click command."""
    try:
        saved_ctx = ctx.command.make_context(
            ctx.info_name or "cpsa",
            list(tokens),
            resilient_parsing=False,
        )
    except Exception:
        return None
    return options_from_click_params(saved_ctx.params)


def _resolve_cpsa_stage_configs(opts: CpsaRunOptions) -> Dict[str, StageLLMConfig]:
    """Validates and resolves model, max_tokens, timeout, and reasoning_effort for every required CPSA pipeline stage."""
    stage_specs = [
        ("router", opts.router_model, opts.router_max_tokens, opts.router_timeout, None),
        ("extract", opts.extract_model, opts.extract_max_tokens, opts.extract_timeout, opts.extract_reasoning_effort),
        ("query", opts.query_model, opts.query_max_tokens, opts.query_timeout, None),
        ("repair", opts.repair_model, opts.repair_max_tokens, opts.repair_timeout, opts.repair_reasoning_effort),
    ]
    if opts.rfc_style:
        stage_specs.append(
            ("distill", opts.distill_model, opts.distill_max_tokens, opts.distill_timeout, None)
        )

    resolved: Dict[str, StageLLMConfig] = {}
    errors: List[str] = []
    for stage_name, stage_model, stage_max_tokens, stage_timeout, stage_effort in stage_specs:
        try:
            resolved[stage_name] = SYSTEM_CONFIG.resolve_stage_llm_config(
                stage_name,
                model=stage_model,
                global_model=opts.model,
                max_tokens=stage_max_tokens,
                global_max_tokens=opts.max_tokens,
                timeout=stage_timeout,
                global_timeout=opts.timeout,
                reasoning_effort=stage_effort,
                global_reasoning_effort=opts.reasoning_effort,
            )
        except ValueError as exc:
            errors.append(str(exc))

    if errors:
        typer.echo(
            "Error: Missing LLM model configuration for one or more required CPSA stages:",
            err=True,
        )
        for msg in errors:
            typer.echo(f"  - {msg}", err=True)
        typer.echo(
            "Pass --model <provider/model> (or per-stage --<stage>-model flags) or set RFC_LLM_MODEL in .env.",
            err=True,
        )
        raise typer.Exit(code=2)

    return resolved


def _wait_for_live_monitor(keep_alive: int) -> None:
    """Blocks after completion to keep the live visualizer accessible when requested."""
    if keep_alive < 0:
        print("[LIVE MONITOR] Press Ctrl+C to stop.")
        try:
            while True:
                time.sleep(1.0)
        except KeyboardInterrupt:
            print("\n[LIVE MONITOR] Stopped.")
    elif sys.stdin.isatty():
        try:
            input("[LIVE MONITOR] Press Enter to exit (server remains live until keypress)... ")
        except (EOFError, KeyboardInterrupt):
            pass
    elif keep_alive > 0:
        print(f"[LIVE MONITOR] Keeping server active for {keep_alive}s...")
        try:
            time.sleep(keep_alive)
        except KeyboardInterrupt:
            print("\n[LIVE MONITOR] Stopped.")


def cpsa_command(
    ctx: typer.Context,
    target_paths: Annotated[
        Optional[List[str]],
        typer.Argument(
            help="One or more RFC/protocol text files (e.g. refrences/all_RFCs/rfc5246.txt) or directories containing RFCs."
        ),
    ] = None,
    # --- Run & Resume ---
    resume: Annotated[
        Optional[str],
        typer.Option(
            "--resume",
            "-r",
            metavar="RUN_DIR_OR_NUM",
            help="Resume a previous run in-place. Pass -r alone to resume output/.last_run, or pass a run folder / index (1-3).",
            rich_help_panel="Run & Resume",
        ),
    ] = None,
    output_dir: Annotated[
        Optional[str],
        typer.Option(
            "--output-dir",
            "-o",
            metavar="DIR",
            help="Directory to place synthesized models and build artifacts.",
            rich_help_panel="Run & Resume",
        ),
    ] = None,
    rfc_style: Annotated[
        bool,
        typer.Option(
            "--rfc-style",
            help="Synthesize and feed a paired compact RFC-style slice alongside the untouched verbatim slice.",
            rich_help_panel="Run & Resume",
        ),
    ] = False,
    refresh_rfc_style: Annotated[
        bool,
        typer.Option(
            "--refresh-rfc-style",
            help="Bypass cached paired_slices/<stem>/<stem>__rfc_style.txt and regenerate it.",
            rich_help_panel="Run & Resume",
        ),
    ] = False,
    # --- Global LLM Settings ---
    model: Annotated[
        Optional[str],
        typer.Option(
            "--model",
            "-m",
            metavar="MODEL",
            help="Global model identifier for all pipeline stages (e.g. 'gemini/gemini-2.5-pro', 'ollama/qwen2.5:7b-instruct'). Falls back to RFC_LLM_MODEL in .env.",
            rich_help_panel="Global LLM Settings",
        ),
    ] = None,
    max_tokens: Annotated[
        Optional[int],
        typer.Option(
            "--max-tokens",
            min=1,
            metavar="INT",
            help="Global max output tokens override for all LLM stages (default: model/provider default).",
            rich_help_panel="Global LLM Settings",
        ),
    ] = None,
    timeout: Annotated[
        Optional[int],
        typer.Option(
            "--timeout",
            min=1,
            metavar="SECONDS",
            help="Global HTTP timeout override in seconds for all LLM stages (default: per-stage defaults).",
            rich_help_panel="Global LLM Settings",
        ),
    ] = None,
    reasoning_effort: Annotated[
        Optional[str],
        typer.Option(
            "--reasoning-effort",
            metavar="LEVEL",
            help="Global reasoning/thinking effort passed to LiteLLM (e.g. 'low', 'medium', 'high').",
            rich_help_panel="Global LLM Settings",
        ),
    ] = None,
    max_cost_usd: Annotated[
        Optional[float],
        typer.Option(
            "--max-cost-usd",
            min=0.0001,
            metavar="USD",
            help="Per-RFC USD spend circuit breaker; halts LLM calls for an RFC once reached.",
            rich_help_panel="Global LLM Settings",
        ),
    ] = None,
    max_batch_cost_usd: Annotated[
        Optional[float],
        typer.Option(
            "--max-batch-cost-usd",
            min=0.0001,
            metavar="USD",
            help="Total batch USD spend circuit breaker; halts the batch once reached.",
            rich_help_panel="Global LLM Settings",
        ),
    ] = None,
    # --- Stage LLM Overrides ---
    router_model: Annotated[
        Optional[str],
        typer.Option(
            "--router-model",
            metavar="MODEL",
            help="Model override for document gatekeeper and TOC section router.",
            rich_help_panel="Stage LLM Overrides",
        ),
    ] = None,
    router_max_tokens: Annotated[
        Optional[int],
        typer.Option(
            "--router-max-tokens",
            min=1,
            metavar="INT",
            help="Max output tokens override for router stage (default: --max-tokens or model default).",
            rich_help_panel="Stage LLM Overrides",
        ),
    ] = None,
    router_timeout: Annotated[
        Optional[int],
        typer.Option(
            "--router-timeout",
            min=1,
            metavar="SECONDS",
            help=f"HTTP timeout in seconds for router stage (default: --timeout or {STAGE_DEFAULT_TIMEOUTS['router']}s).",
            rich_help_panel="Stage LLM Overrides",
        ),
    ] = None,
    distill_model: Annotated[
        Optional[str],
        typer.Option(
            "--distill-model",
            metavar="MODEL",
            help="Model override for --rfc-style distillation.",
            rich_help_panel="Stage LLM Overrides",
        ),
    ] = None,
    distill_max_tokens: Annotated[
        Optional[int],
        typer.Option(
            "--distill-max-tokens",
            min=1,
            metavar="INT",
            help="Max output tokens override for distiller stage (default: --max-tokens or model default).",
            rich_help_panel="Stage LLM Overrides",
        ),
    ] = None,
    distill_timeout: Annotated[
        Optional[int],
        typer.Option(
            "--distill-timeout",
            min=1,
            metavar="SECONDS",
            help=f"HTTP timeout in seconds for distiller stage (default: --timeout or {STAGE_DEFAULT_TIMEOUTS['distill']}s).",
            rich_help_panel="Stage LLM Overrides",
        ),
    ] = None,
    extract_model: Annotated[
        Optional[str],
        typer.Option(
            "--extract-model",
            "--extraction-model",
            metavar="MODEL",
            help="Model override for Pydantic constrained semantic extraction and schema retry.",
            rich_help_panel="Stage LLM Overrides",
        ),
    ] = None,
    extract_max_tokens: Annotated[
        Optional[int],
        typer.Option(
            "--extract-max-tokens",
            "--extraction-max-tokens",
            min=1,
            metavar="INT",
            help="Max output tokens override for extraction & schema retry (default: --max-tokens or model default).",
            rich_help_panel="Stage LLM Overrides",
        ),
    ] = None,
    extract_timeout: Annotated[
        Optional[int],
        typer.Option(
            "--extract-timeout",
            "--extraction-timeout",
            min=1,
            metavar="SECONDS",
            help=f"HTTP timeout in seconds for extraction & schema retry (default: --timeout or {STAGE_DEFAULT_TIMEOUTS['extract']}s).",
            rich_help_panel="Stage LLM Overrides",
        ),
    ] = None,
    extract_reasoning_effort: Annotated[
        Optional[str],
        typer.Option(
            "--extract-reasoning-effort",
            "--extraction-reasoning-effort",
            metavar="LEVEL",
            help="Reasoning/thinking effort override for extraction stage (e.g. 'low', 'medium', 'high').",
            rich_help_panel="Stage LLM Overrides",
        ),
    ] = None,
    query_model: Annotated[
        Optional[str],
        typer.Option(
            "--query-model",
            metavar="MODEL",
            help="Model override for RAG query formulation / conceptual abstraction.",
            rich_help_panel="Stage LLM Overrides",
        ),
    ] = None,
    query_max_tokens: Annotated[
        Optional[int],
        typer.Option(
            "--query-max-tokens",
            min=1,
            metavar="INT",
            help="Max output tokens override for RAG query stage (default: --max-tokens or model default).",
            rich_help_panel="Stage LLM Overrides",
        ),
    ] = None,
    query_timeout: Annotated[
        Optional[int],
        typer.Option(
            "--query-timeout",
            min=1,
            metavar="SECONDS",
            help=f"HTTP timeout in seconds for RAG query stage (default: --timeout or {STAGE_DEFAULT_TIMEOUTS['query']}s).",
            rich_help_panel="Stage LLM Overrides",
        ),
    ] = None,
    repair_model: Annotated[
        Optional[str],
        typer.Option(
            "--repair-model",
            metavar="MODEL",
            help="Model override for RAG self-healing compiler diagnostic repair.",
            rich_help_panel="Stage LLM Overrides",
        ),
    ] = None,
    repair_max_tokens: Annotated[
        Optional[int],
        typer.Option(
            "--repair-max-tokens",
            min=1,
            metavar="INT",
            help="Max output tokens override for compiler repair stage (default: --max-tokens or model default).",
            rich_help_panel="Stage LLM Overrides",
        ),
    ] = None,
    repair_timeout: Annotated[
        Optional[int],
        typer.Option(
            "--repair-timeout",
            min=1,
            metavar="SECONDS",
            help=f"HTTP timeout in seconds for compiler repair stage (default: --timeout or {STAGE_DEFAULT_TIMEOUTS['repair']}s).",
            rich_help_panel="Stage LLM Overrides",
        ),
    ] = None,
    repair_reasoning_effort: Annotated[
        Optional[str],
        typer.Option(
            "--repair-reasoning-effort",
            metavar="LEVEL",
            help="Reasoning/thinking effort override for compiler repair stage (e.g. 'low', 'medium', 'high').",
            rich_help_panel="Stage LLM Overrides",
        ),
    ] = None,
    # --- MITRE CPSA Binaries ---
    cpsa_timeout: Annotated[
        int,
        typer.Option(
            "--cpsa-timeout",
            min=1,
            metavar="SECONDS",
            help="Timeout in seconds for MITRE cpsa4 formal solving.",
            rich_help_panel="MITRE CPSA Binaries",
        ),
    ] = SYSTEM_CONFIG.CPSA_TIMEOUT_SECONDS,
    roletran_timeout: Annotated[
        int,
        typer.Option(
            "--roletran-timeout",
            min=1,
            metavar="SECONDS",
            help="Timeout in seconds for MITRE cpsa4roletran executability check.",
            rich_help_panel="MITRE CPSA Binaries",
        ),
    ] = SYSTEM_CONFIG.ROLETRAN_TIMEOUT_SECONDS,
    # --- Batch & CSV Filtering ---
    limit: Annotated[
        Optional[int],
        typer.Option(
            "--limit",
            "-n",
            min=1,
            metavar="INT",
            help="Maximum number of RFC files to scan when pointing to a directory.",
            rich_help_panel="Batch & CSV Filtering",
        ),
    ] = None,
    target_eligible: Annotated[
        Optional[int],
        typer.Option(
            "--target-eligible",
            "-e",
            min=1,
            metavar="INT",
            help="Stop batch processing once N eligible cryptographic protocols have been synthesized.",
            rich_help_panel="Batch & CSV Filtering",
        ),
    ] = None,
    pattern: Annotated[
        str,
        typer.Option(
            "--pattern",
            metavar="GLOB",
            help="Glob pattern for discovering RFC files when scanning a directory.",
            rich_help_panel="Batch & CSV Filtering",
        ),
    ] = "rfc*.txt",
    skip_completed: Annotated[
        bool,
        typer.Option(
            "--skip-completed",
            help="Skip RFCs that already have completed entries in pipeline_runs.csv (requires --csv or -r).",
            rich_help_panel="Batch & CSV Filtering",
        ),
    ] = False,
    retry_failed: Annotated[
        bool,
        typer.Option(
            "--retry-failed",
            help="Run only RFCs recorded in pipeline_runs.csv with status FAILED or PARTIAL (requires --csv or -r).",
            rich_help_panel="Batch & CSV Filtering",
        ),
    ] = False,
    random: Annotated[
        bool,
        typer.Option(
            "--random",
            help="Randomly sample RFC files when pointing to a directory (useful with --limit).",
            rich_help_panel="Batch & CSV Filtering",
        ),
    ] = False,
    tier0_eligible_only: Annotated[
        bool,
        typer.Option(
            "--tier0-eligible-only",
            help="Pre-filter directory candidates using deterministic Tier 0 frontmatter check before applying --limit.",
            rich_help_panel="Batch & CSV Filtering",
        ),
    ] = False,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="Bypass Stage 0, Stage 1, and Stage 2 eligibility bailouts (explicit user override).",
            rich_help_panel="Batch & CSV Filtering",
        ),
    ] = False,
    csv: Annotated[
        Optional[str],
        typer.Option(
            "--csv",
            metavar="PATH",
            help="Path to an existing pipeline_runs.csv or older run directory to copy/seed into this new run's pipeline_runs.csv (source is never modified).",
            rich_help_panel="Batch & CSV Filtering",
        ),
    ] = None,
    keep_ineligible: Annotated[
        bool,
        typer.Option(
            "--keep-ineligible",
            "--reset-eligible",
            help="Prune the active run's pipeline_runs.csv by deleting all rows EXCEPT ineligible RFCs (is_eligible=False), and skip them in the new batch.",
            rich_help_panel="Batch & CSV Filtering",
        ),
    ] = False,
    # --- Live Visualizer ---
    visualize: Annotated[
        bool,
        typer.Option(
            "--visualize/--no-visualize",
            help="Enable or disable the live web dashboard visualizer.",
            rich_help_panel="Live Visualizer",
        ),
    ] = True,
    keep_alive: Annotated[
        int,
        typer.Option(
            "--keep-alive",
            metavar="SECONDS",
            help="Seconds to keep visualizer server running after completion (omit value or pass -1 to run until Ctrl+C).",
            rich_help_panel="Live Visualizer",
        ),
    ] = 0,
    host: Annotated[
        str,
        typer.Option(
            "--host",
            metavar="HOST",
            help="Host/IP address to bind the web visualizer dashboard (pass Tailscale IP or 0.0.0.0 for remote access).",
            rich_help_panel="Live Visualizer",
        ),
    ] = "127.0.0.1",
    port: Annotated[
        int,
        typer.Option(
            "--port",
            min=1,
            max=65535,
            metavar="PORT",
            help="Web port for the live visualizer dashboard.",
            rich_help_panel="Live Visualizer",
        ),
    ] = 8080,
) -> None:
    """Synthesize and formally verify MITRE CPSA 4.4.9 protocol models from IETF RFCs or protocol texts."""
    opts = options_from_click_params(ctx.params)

    explicit_overrides: Dict[str, Any] = {}
    for param_name, param_val in ctx.params.items():
        source = ctx.get_parameter_source(param_name)
        if source is not None and getattr(source, "name", None) == "COMMANDLINE":
            if param_name == "target_paths" and not param_val:
                continue
            explicit_overrides[param_name] = (
                list(param_val) if param_name == "target_paths" else param_val
            )

    # -------------------------------------------------------------------------
    # Resume Mode (--resume / -r [RUN_DIR_OR_NUM])
    # -------------------------------------------------------------------------
    base_dir = Path(opts.output_dir) if opts.output_dir else SYSTEM_CONFIG.DEFAULT_OUTPUT_DIR
    is_resuming = opts.resume is not None
    resuming_run_dir: Optional[Path] = None
    manifest_data: Dict[str, Any] = {}

    if is_resuming:
        last_run_file = base_dir / ".last_run"
        saved_tokens: Optional[List[str]] = None

        if opts.resume == LAST_RUN_SENTINEL:
            if last_run_file.exists():
                raw_last_cmd = last_run_file.read_text(encoding="utf-8", errors="ignore").strip()
                if raw_last_cmd:
                    try:
                        tokens = strip_cli_prefix_tokens(shlex.split(raw_last_cmd))
                        parsed_saved = _parse_saved_resume_tokens(ctx, tokens)
                        if parsed_saved and parsed_saved.resume and parsed_saved.resume != LAST_RUN_SENTINEL:
                            cand = _resolve_portable_path(parsed_saved.resume, base_dir=base_dir)
                            if cand and cand.is_dir():
                                resuming_run_dir = cand.resolve()
                                saved_tokens = tokens
                    except Exception:
                        resuming_run_dir = None

            if resuming_run_dir is None:
                recent_runs = _list_recent_run_dirs(base_dir, limit=3)
                if recent_runs:
                    print("No active output/.last_run found. Top 3 most recent runs available to resume:")
                    for idx_num, r_dir in enumerate(recent_runs, 1):
                        try:
                            rel_r = r_dir.resolve().relative_to(SYSTEM_CONFIG.PROJECT_ROOT.resolve())
                            disp = str(rel_r)
                        except ValueError:
                            disp = str(r_dir)
                        print(f"  [{idx_num}] {disp:<34} ({_summarize_run_dir(r_dir)})")
                    print(
                        "\nTo continue this, re-run the command with -r <folder_number> "
                        "(e.g., rfc-llm cpsa -r 1) or -r <folder_path>."
                    )
                    raise typer.Exit(code=0)
                else:
                    print(
                        "No previous runs found in output/. The -r / --resume flag is used after a first initial run "
                        "(e.g., rfc-llm cpsa refrences/all_RFCs/ --model ...)."
                    )
                    raise typer.Exit(code=0)
        else:
            raw_spec = str(opts.resume).strip()
            if raw_spec.isdigit() and not Path(raw_spec).exists():
                pick_idx = int(raw_spec) - 1
                recent_runs = _list_recent_run_dirs(base_dir, limit=10)
                if 0 <= pick_idx < len(recent_runs):
                    resuming_run_dir = recent_runs[pick_idx].resolve()
                else:
                    top3 = recent_runs[:3]
                    if top3:
                        typer.echo(f"Error: Run number '{raw_spec}' is out of range.", err=True)
                        for idx_num, r_dir in enumerate(top3, 1):
                            typer.echo(f"  [{idx_num}] {r_dir} ({_summarize_run_dir(r_dir)})", err=True)
                        typer.echo(
                            "To continue this, re-run the command with -r <folder_number>.",
                            err=True,
                        )
                    else:
                        typer.echo(
                            "No previous runs found in output/. The -r / --resume flag is used after a first initial run.",
                            err=True,
                        )
                    raise typer.Exit(code=1)
            else:
                cand = _resolve_portable_path(raw_spec, base_dir=base_dir)
                if not cand or not cand.is_dir():
                    typer.echo(f"Error: Resume run directory does not exist: {raw_spec}", err=True)
                    recent_runs = _list_recent_run_dirs(base_dir, limit=3)
                    if recent_runs:
                        typer.echo("Top 3 most recent runs available to resume:", err=True)
                        for idx_num, r_dir in enumerate(recent_runs, 1):
                            typer.echo(f"  [{idx_num}] {r_dir} ({_summarize_run_dir(r_dir)})", err=True)
                        typer.echo(
                            "To continue this, re-run the command with -r <folder_number>.",
                            err=True,
                        )
                    raise typer.Exit(code=1)
                resuming_run_dir = cand.resolve()

        # Load run_manifest.json from resuming_run_dir if available
        manifest_file = resuming_run_dir / "run_manifest.json"
        if manifest_file.exists():
            try:
                manifest_data = json.loads(manifest_file.read_text(encoding="utf-8"))
            except Exception:
                manifest_data = {}

        if saved_tokens is None and manifest_data.get("resume_command"):
            try:
                saved_tokens = strip_cli_prefix_tokens(shlex.split(manifest_data["resume_command"]))
            except Exception:
                saved_tokens = None

        base_opts: Optional[CpsaRunOptions] = None
        if saved_tokens is not None:
            base_opts = _parse_saved_resume_tokens(ctx, saved_tokens)

        if base_opts is None:
            base_opts = CpsaRunOptions()
            saved_cli = manifest_data.get("cli_args") or {}
            apply_manifest_cli_args(base_opts, saved_cli)
            if manifest_data.get("targets"):
                base_opts.target_paths = list(manifest_data["targets"])
            else:
                inferred_models = _infer_models_from_csv(resuming_run_dir / "pipeline_runs.csv")
                csv_to_opt = {
                    "router_model": "router_model",
                    "extraction_model": "extract_model",
                    "repair_model": "repair_model",
                    "query_model": "query_model",
                }
                for csv_k, opt_k in csv_to_opt.items():
                    mv = inferred_models.get(csv_k)
                    if mv and not getattr(base_opts, opt_k, None):
                        setattr(base_opts, opt_k, mv)
                default_rfc_dir = SYSTEM_CONFIG.PROJECT_ROOT / "refrences" / "all_RFCs"
                if default_rfc_dir.exists():
                    base_opts.target_paths = [str(default_rfc_dir)]

        # Overlay any CLI flags explicitly passed on the current `-r` invocation
        if "model" in explicit_overrides:
            for stage_m in ("router_model", "distill_model", "extract_model", "query_model", "repair_model"):
                if stage_m not in explicit_overrides:
                    setattr(base_opts, stage_m, None)
        if "max_tokens" in explicit_overrides:
            for stage_mt in (
                "router_max_tokens",
                "distill_max_tokens",
                "extract_max_tokens",
                "query_max_tokens",
                "repair_max_tokens",
            ):
                if stage_mt not in explicit_overrides:
                    setattr(base_opts, stage_mt, None)
        if "timeout" in explicit_overrides:
            for stage_to in (
                "router_timeout",
                "distill_timeout",
                "extract_timeout",
                "query_timeout",
                "repair_timeout",
            ):
                if stage_to not in explicit_overrides:
                    setattr(base_opts, stage_to, None)

        for k, v in explicit_overrides.items():
            if k != "resume" and hasattr(base_opts, k):
                setattr(base_opts, k, v)
        base_opts.resume = str(resuming_run_dir)
        opts = base_opts

    # Require --csv whenever --keep-ineligible, --skip-completed, or --retry-failed is used (unless resuming with -r)
    if not is_resuming and (opts.keep_ineligible or opts.skip_completed or opts.retry_failed) and not opts.csv:
        active_flags = [
            flag
            for flag, enabled in (
                ("--keep-ineligible", opts.keep_ineligible),
                ("--skip-completed", opts.skip_completed),
                ("--retry-failed", opts.retry_failed),
            )
            if enabled
        ]
        typer.echo(
            f"Error: {', '.join(active_flags)} requires --csv <path_to_existing_csv_or_run_dir> (or --resume / -r). "
            "Pass --csv pointing to the existing CSV ledger (or run directory) these flags should apply to, "
            "or remove those flags to start a fresh run.",
            err=True,
        )
        raise typer.Exit(code=2)

    # Standalone --keep-ineligible --csv <path> prune mode (no target_paths passed)
    if not is_resuming and opts.keep_ineligible and not opts.target_paths:
        cand = Path(str(opts.csv))
        if not cand.exists():
            typer.echo(f"Error: Source --csv path does not exist: {cand}", err=True)
            raise typer.Exit(code=1)
        standalone_csv_path = (cand / "pipeline_runs.csv") if cand.is_dir() else cand
        csv_logger = PipelineMetricsCSVLogger(csv_path=standalone_csv_path)
        removed_cnt, kept_cnt = csv_logger.prune_keep_ineligible_only()
        print(
            f"[CSV PRUNE] Updated {csv_logger.csv_path}: removed {removed_cnt} eligible row(s), "
            f"retained {kept_cnt} INELIGIBLE row(s) (is_eligible=False)."
        )
        raise typer.Exit(code=0)

    if not opts.target_paths:
        typer.echo(
            "Error: Missing target_paths. Provide one or more RFC files/directories, or pass --resume / -r.",
            err=True,
        )
        raise typer.Exit(code=2)

    targets: List[Path] = []
    for p in opts.target_paths:
        resolved_t = _resolve_portable_path(str(p), base_dir=base_dir)
        if resolved_t is None:
            typer.echo(f"Error: Target path does not exist: {p}", err=True)
            raise typer.Exit(code=1)
        targets.append(resolved_t)

    if opts.csv and not Path(opts.csv).exists():
        typer.echo(f"Error: Source --csv path does not exist: {opts.csv}", err=True)
        raise typer.Exit(code=1)

    # Upfront LLM configuration validation for every needed stage
    stage_configs = _resolve_cpsa_stage_configs(opts)
    router_cfg = stage_configs["router"]
    extract_cfg = stage_configs["extract"]
    query_cfg = stage_configs["query"]
    repair_cfg = stage_configs["repair"]
    distill_cfg = stage_configs.get("distill")

    # Pre-flight verification of MITRE CPSA 4.4.9 compiler binaries before starting LLM synthesis
    missing_cpsa_bins = SYSTEM_CONFIG.verify_cpsa_toolchain()
    if missing_cpsa_bins:
        typer.echo(
            "Error: MITRE CPSA 4.4.9 compiler toolchain is missing required binaries:\n"
            + "\n".join(f"  - {b}" for b in missing_cpsa_bins)
            + "\nInstall CPSA 4.4.9 (`cabal update && cabal install cpsa`) or ensure ~/.cabal/bin is populated before running synthesis.",
            err=True,
        )
        raise typer.Exit(code=1)

    # 1. Create or Re-Attach Run Directory & Per-Run CSV Ledger
    if is_resuming and resuming_run_dir is not None:
        run_root_dir = resuming_run_dir
        base_dir = run_root_dir.parent
    else:
        run_timestamp = dt.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        base_dir = Path(opts.output_dir) if opts.output_dir else SYSTEM_CONFIG.DEFAULT_OUTPUT_DIR
        if base_dir.name.startswith("run_"):
            run_root_dir = base_dir
            base_dir = run_root_dir.parent
        else:
            run_root_dir = base_dir / f"run_{run_timestamp}"

    run_root_dir.mkdir(parents=True, exist_ok=True)
    run_csv_path = run_root_dir / "pipeline_runs.csv"
    csv_logger = PipelineMetricsCSVLogger(csv_path=run_csv_path)

    if is_resuming:
        if (
            (not run_csv_path.exists() or len(get_completed_rfc_ids(csv_path=run_csv_path)) == 0)
            and (run_root_dir / "metadata_index.json").exists()
        ):
            csv_logger.seed_from_source(run_root_dir / "metadata_index.json")

        if explicit_overrides.get("keep_ineligible"):
            removed_cnt, kept_cnt = csv_logger.prune_keep_ineligible_only()
            print(
                f"[CSV PRUNE] Pruned {run_csv_path}: removed {removed_cnt} eligible row(s), "
                f"retained {kept_cnt} INELIGIBLE row(s) (is_eligible=False)."
            )

        overview = GLOBAL_EVENT_BUS.load_run_from_disk(run_root_dir, is_live=True)
        GLOBAL_EVENT_BUS.set_run_directory(run_root_dir, is_live=True, csv_path=run_csv_path)
        GLOBAL_COST_TRACKER.restore_batch_summary(overview.get("batch_cost_telemetry"))
        prior_eligible_count = 0 if opts.retry_failed else get_eligible_rfc_count(csv_path=run_csv_path)
    else:
        prior_eligible_count = 0
        if opts.csv:
            src_csv_path = Path(opts.csv)
            seeded_count = csv_logger.seed_from_source(src_csv_path)
            print(
                f"[CSV SEED] Copied {seeded_count} row(s) from {src_csv_path} -> {run_csv_path} "
                f"(source left untouched)."
            )

        if opts.keep_ineligible:
            removed_cnt, kept_cnt = csv_logger.prune_keep_ineligible_only()
            print(
                f"[CSV PRUNE] Pruned {run_csv_path}: removed {removed_cnt} eligible row(s), "
                f"retained {kept_cnt} INELIGIBLE row(s) (is_eligible=False)."
            )
            opts.skip_completed = True

        GLOBAL_EVENT_BUS.set_run_directory(run_root_dir, is_live=True, csv_path=run_csv_path)

    # 2. Resolve Target Files (Single File, Multiple Files, Directory Batch, or Resumed Queue)
    queue_affecting_overrides = {"target_paths", "limit", "random", "tier0_eligible_only", "pattern"}
    can_reuse_manifest_queue = (
        is_resuming
        and bool(manifest_data.get("planned_rfc_files"))
        and not any(k in explicit_overrides for k in queue_affecting_overrides)
    )

    planned_rfc_files: List[Path] = []
    if can_reuse_manifest_queue:
        for raw_p in manifest_data["planned_rfc_files"]:
            rp = _resolve_portable_path(str(raw_p), base_dir=base_dir)
            if rp is not None and rp.is_file():
                planned_rfc_files.append(rp)

    if not planned_rfc_files and (len(targets) > 1 or targets[0].is_file()):
        raw_file_targets = [t for t in targets if t.is_file()]
        txt_files = [t for t in raw_file_targets if t.suffix.lower() == ".txt"]
        non_txt_files = [
            t
            for t in raw_file_targets
            if t.suffix.lower() != ".txt" and t.suffix.lower() in SUPPORTED_BOOK_EXTENSIONS
        ]
        if non_txt_files:
            split_res = split_books_directory(
                targets=non_txt_files,
                output_dir=run_root_dir / "_split_protocols",
                use_llm=False,
            )
            txt_files.extend(Path(item["path"]) for item in split_res["emitted_files"])
        planned_rfc_files = txt_files
        if not planned_rfc_files:
            typer.echo(
                f"Error: No eligible cryptographic protocol text could be extracted from {[str(t) for t in targets]}",
                err=True,
            )
            raise typer.Exit(code=1)
    elif not planned_rfc_files and targets[0].is_dir():
        target = targets[0]
        raw_candidates = [f for f in target.glob(opts.pattern) if f.is_file()]
        if opts.pattern == "rfc*.txt":
            numeric_candidates = [f for f in raw_candidates if re.fullmatch(r"rfc\d+\.txt", f.name.lower())]
            planned_rfc_files = sorted(numeric_candidates or raw_candidates, key=natural_rfc_sort_key)
        else:
            planned_rfc_files = sorted(raw_candidates, key=natural_rfc_sort_key)
        if not planned_rfc_files:
            planned_rfc_files = sorted([f for f in target.glob("*.txt") if f.is_file()], key=natural_rfc_sort_key)
        if not planned_rfc_files:
            non_txt_dir_files = sorted(
                [
                    f
                    for f in target.iterdir()
                    if f.is_file() and f.suffix.lower() in (SUPPORTED_BOOK_EXTENSIONS - {".txt"})
                ],
                key=natural_rfc_sort_key,
            )
            if non_txt_dir_files:
                split_res = split_books_directory(
                    targets=non_txt_dir_files,
                    output_dir=run_root_dir / "_split_protocols",
                    use_llm=False,
                )
                planned_rfc_files = [Path(item["path"]) for item in split_res["emitted_files"]]
        non_txt_selected = [f for f in planned_rfc_files if f.suffix.lower() != ".txt"]
        if non_txt_selected:
            txt_only = [f for f in planned_rfc_files if f.suffix.lower() == ".txt"]
            split_res = split_books_directory(
                targets=non_txt_selected,
                output_dir=run_root_dir / "_split_protocols",
                use_llm=False,
            )
            planned_rfc_files = txt_only + [Path(item["path"]) for item in split_res["emitted_files"]]
        if not planned_rfc_files:
            typer.echo(f"Error: No RFC or protocol specification files found in directory {target}", err=True)
            raise typer.Exit(code=1)

        if not is_resuming:
            if opts.retry_failed:
                failed_ids = get_failed_rfc_ids(csv_path=run_csv_path)
                planned_rfc_files = [
                    f
                    for f in planned_rfc_files
                    if f.stem.upper().replace(" ", "").replace("_", "") in failed_ids
                ]
                print(
                    f"[BATCH] Filtered to {len(planned_rfc_files)} previously FAILED/PARTIAL RFCs from {run_csv_path}"
                )
            elif opts.skip_completed:
                completed_ids = get_completed_rfc_ids(csv_path=run_csv_path)
                initial_count = len(planned_rfc_files)
                planned_rfc_files = [
                    f
                    for f in planned_rfc_files
                    if f.stem.upper().replace(" ", "").replace("_", "") not in completed_ids
                ]
                print(
                    f"[BATCH] Filtered out {initial_count - len(planned_rfc_files)} previously evaluated RFCs "
                    f"({len(planned_rfc_files)} remaining)"
                )

        if opts.tier0_eligible_only:
            if opts.force:
                print("[BATCH] --force active: bypassing --tier0-eligible-only pre-filter")
            else:
                before_t0 = len(planned_rfc_files)
                planned_rfc_files = [
                    f
                    for f in planned_rfc_files
                    if filter_rfc_header(f.read_text(encoding="utf-8", errors="ignore")).is_eligible
                ]
                print(f"[BATCH] Tier 0 pre-filter retained {len(planned_rfc_files)}/{before_t0} candidate RFCs")

        if opts.random:
            _random.shuffle(planned_rfc_files)
            print("[BATCH] Shuffled candidate RFC list randomly")

        if opts.limit and opts.limit > 0:
            planned_rfc_files = planned_rfc_files[: opts.limit]
            print(
                f"[BATCH] Processing limited to {len(planned_rfc_files)} RFCs: {[f.name for f in planned_rfc_files]}"
            )
    elif not planned_rfc_files:
        typer.echo(f"Error: Invalid target path: {targets[0]}", err=True)
        raise typer.Exit(code=1)

    if is_resuming:
        if opts.retry_failed:
            failed_ids = get_failed_rfc_ids(csv_path=run_csv_path)
            rfc_files = [
                f
                for f in planned_rfc_files
                if f.stem.upper().replace(" ", "").replace("_", "") in failed_ids
            ]
            print(f"[RESUME] Filtered to {len(rfc_files)} previously FAILED/PARTIAL RFCs in {run_root_dir.name}")
        else:
            completed_ids = get_completed_rfc_ids(csv_path=run_csv_path)
            rfc_files = [
                f
                for f in planned_rfc_files
                if f.stem.upper().replace(" ", "").replace("_", "") not in completed_ids
            ]
            skipped_count = len(planned_rfc_files) - len(rfc_files)
            print(
                f"[RESUME] Continuing {run_root_dir.name}: skipped {skipped_count} already-processed RFC(s), "
                f"{len(rfc_files)} remaining in queue."
            )
    else:
        rfc_files = list(planned_rfc_files)

    manifest_path, last_run_file, resume_cmd_str = _save_run_manifest_and_last_run(
        run_root_dir=run_root_dir,
        base_output_dir=base_dir,
        targets=targets,
        args=opts,
        planned_rfc_files=planned_rfc_files,
    )

    if is_resuming and not rfc_files:
        print(
            f"[RESUME] All candidate RFCs in {run_root_dir} have already been processed (0 remaining). "
            f"Use `rfc-llm view {run_root_dir}` to inspect results."
        )
        raise typer.Exit(code=0)

    # 3. Launch Visualizer (Default Enabled)
    enable_visualizer = bool(opts.visualize)
    monitor_url = None
    if enable_visualizer:
        try:
            server = run_visualizer_in_background(host=opts.host, port=opts.port)
            monitor_url = f"http://{opts.host}:{server.port}"
            print(f"\n{'=' * 70}")
            print(f" [LIVE MONITOR] Active at: {monitor_url}")
            print(f"{'=' * 70}\n")
            if _is_localhost_binding(opts.host):
                try:
                    webbrowser.open(monitor_url)
                except Exception:
                    pass
        except Exception as exc:
            print(f"[WARN] Could not launch live monitor: {exc}")

    master_index_path = run_root_dir / "metadata_index.json"
    if not master_index_path.exists():
        now_utc = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        master_index_path.write_text(
            json.dumps(
                {
                    "schema_version": "1.0.0",
                    "run_directory": str(run_root_dir.resolve()),
                    "csv_file": str(run_csv_path.resolve()),
                    "created_at_utc": now_utc,
                    "updated_at_utc": now_utc,
                    "total_rfcs_processed": 0,
                    "total_ineligible_filtered": 0,
                    "total_eligible_protocols": 0,
                    "metadata_json_files": [],
                    "rfc_directories": [],
                    "runs": [],
                    "filtered_rfcs": [],
                },
                indent=2,
            ),
            encoding="utf-8",
        )

    print(f"[RUN] {'Resumed' if is_resuming else 'Created'} run directory   : {run_root_dir}")
    print(f"[RUN] Master Metadata Index           : {master_index_path}")
    print(f"[RUN] Run CSV Ledger                  : {run_csv_path}")
    print(f"[RUN] Saved Resume Command (.last_run): {resume_cmd_str}")

    GLOBAL_COST_TRACKER.set_budget_limits(
        max_rfc_cost_usd=opts.max_cost_usd,
        max_batch_cost_usd=opts.max_batch_cost_usd,
    )

    # 4. Execution Loop
    results: List[PipelineExecutionSummary] = []
    total_files = len(rfc_files)

    if (
        is_resuming
        and opts.target_eligible
        and opts.target_eligible > 0
        and prior_eligible_count >= opts.target_eligible
    ):
        print(
            f"\n[RESUME] Run {run_root_dir.name} already reached target of "
            f"{prior_eligible_count}/{opts.target_eligible} eligible cryptographic protocols."
        )
        raise typer.Exit(code=0)

    for idx, rfc_file in enumerate(rfc_files, 1):
        try:
            GLOBAL_COST_TRACKER.check_budget_or_raise()
        except Exception as budget_exc:
            print(f"\n[BUDGET BREAKER] Stopping batch before {rfc_file.name}: {budget_exc}")
            break
        if total_files > 1:
            print(f"\n{'=' * 70}")
            print(f"[{idx}/{total_files}] Processing RFC: {rfc_file.name}")
            print(f"{'=' * 70}")

        rfc_output_dir = run_root_dir / rfc_file.stem.lower()
        try:
            summary = run_rfc_translation_pipeline(
                rfc_file_path=rfc_file,
                output_dir=rfc_output_dir,
                router_model=router_cfg.model,
                extraction_model=extract_cfg.model,
                repair_model=repair_cfg.model,
                query_model=query_cfg.model,
                run_root_dir=run_root_dir,
                csv_path=run_csv_path,
                resume_checkpoint=is_resuming,
                rfc_style=opts.rfc_style,
                refresh_rfc_style=opts.refresh_rfc_style,
                distill_model=distill_cfg.model if distill_cfg else None,
                router_max_tokens=router_cfg.max_tokens,
                router_timeout=router_cfg.timeout,
                distill_max_tokens=distill_cfg.max_tokens if distill_cfg else None,
                distill_timeout=distill_cfg.timeout if distill_cfg else None,
                extraction_max_tokens=extract_cfg.max_tokens,
                extraction_timeout=extract_cfg.timeout,
                query_max_tokens=query_cfg.max_tokens,
                query_timeout=query_cfg.timeout,
                repair_max_tokens=repair_cfg.max_tokens,
                repair_timeout=repair_cfg.timeout,
                cpsa_timeout=opts.cpsa_timeout,
                roletran_timeout=opts.roletran_timeout,
                global_reasoning_effort=opts.reasoning_effort,
                extraction_reasoning_effort=extract_cfg.reasoning_effort,
                repair_reasoning_effort=repair_cfg.reasoning_effort,
                force=opts.force,
            )
        except Exception as exc:
            typer.echo(f"[ERROR] Unhandled exception on {rfc_file.name}: {exc}", err=True)
            summary = PipelineExecutionSummary(
                rfc_id=rfc_file.stem.upper(),
                is_eligible=False,
                error_message=f"Unhandled pipeline exception: {exc}",
            )
        results.append(summary)

        if opts.target_eligible and opts.target_eligible > 0:
            eligible_so_far = prior_eligible_count + sum(1 for r in results if r.is_eligible)
            if eligible_so_far >= opts.target_eligible:
                print(
                    f"\n[BATCH] Reached target of {eligible_so_far}/{opts.target_eligible} "
                    f"eligible cryptographic protocols after scanning {idx} RFC(s)."
                )
                break

        if total_files == 1:
            if summary.build_successful:
                print("\n[SUCCESS] Synthesis & Formal Verification Completed!")
                print(f"Protocol             : {summary.protocol_name}")
                print(f"Quality Tier         : {summary.quality_tier}")
                if summary.intake_rationale:
                    print(f"Intake Rationale     : Eligible: {summary.intake_rationale}")
                if summary.security_findings:
                    sf = summary.security_findings
                    print(
                        f"Security Findings    : Auth={sf.get('authentication_profile', 'N/A')} | "
                        f"Agreement={sf.get('parameter_agreement_status', 'N/A')} | "
                        f"Secrecy={sf.get('secrecy_status', 'N/A')} | "
                        f"Anomalies={sf.get('anomalies_count', 0)}"
                    )
                print(f"Run Directory        : {run_root_dir}")
                print(f"Master Metadata Index: {master_index_path}")
                print(f"Run Metrics Logged   : {run_csv_path}")
                print(f"RFC Directory        : {rfc_output_dir}")
                print(f"RFC Trajectory JSON  : {summary.trajectory_json_path}")
                if summary.build_artifacts:
                    print(f"Verified Shapes XHTML: {summary.build_artifacts.shapes_graph_xhtml_path}")
            elif summary.roletran_passed:
                print(f"\n[PARTIAL] Roletran passed, but MITRE build failed: {summary.error_message}")
                print(f"Run Directory        : {run_root_dir}")
                print(f"Master Metadata Index: {master_index_path}")
                print(f"Run Metrics Logged   : {run_csv_path}")
                print(f"RFC Trajectory JSON  : {summary.trajectory_json_path}")
            else:
                print(f"\n[HALTED] Pipeline stopped: {summary.error_message}")
                print(f"Run Directory        : {run_root_dir}")
                print(f"Master Metadata Index: {master_index_path}")
                print(f"Run Metrics Logged   : {run_csv_path}")
                if summary.trajectory_json_path:
                    print(f"RFC Trajectory JSON  : {summary.trajectory_json_path}")

            _print_cost_breakdown(
                GLOBAL_COST_TRACKER.get_current_rfc_summary(),
                "RFC RUN COST & TOKEN TELEMETRY",
            )

            if enable_visualizer and monitor_url:
                print(f"\n[LIVE MONITOR] View execution trace and shapes at: {monitor_url}")
                _wait_for_live_monitor(opts.keep_alive)

            raise typer.Exit(
                code=0 if summary.build_successful else (1 if summary.roletran_passed else 2)
            )

    # 5. Batch Summary Report
    print(f"\n{'=' * 70}")
    print(f"RFC-LLM BATCH SYNTHESIS REPORT ({total_files} RFCs Processed)")
    print(f"{'=' * 70}")
    verified_count = sum(1 for r in results if r.build_successful)
    eligible_count = sum(1 for r in results if r.is_eligible)
    ineligible_count = sum(1 for r in results if not r.is_eligible)
    roletran_failed = sum(1 for r in results if r.is_eligible and not r.roletran_passed)
    solver_failed = sum(1 for r in results if r.roletran_passed and not r.build_successful)

    print(f"- Total Processed      : {total_files}")
    print(f"- Ineligible (Filtered): {ineligible_count}")
    print(f"- Eligible Protocols   : {eligible_count}")
    print(f"- Formally Verified    : {verified_count}")
    if roletran_failed:
        print(f"- Roletran Failed      : {roletran_failed}")
    if solver_failed:
        print(f"- Solver Failed        : {solver_failed}")
    print(f"- Run Directory        : {run_root_dir}")
    print(f"- Master Metadata Index: {master_index_path}")
    print(f"- Run Metrics Logged   : {run_csv_path}")
    _print_cost_breakdown(
        GLOBAL_COST_TRACKER.get_batch_summary(),
        "BATCH COST & TOKEN TELEMETRY BY MODEL ROLE",
    )
    print(f"{'=' * 70}\n")

    if enable_visualizer and monitor_url:
        print(f"[LIVE MONITOR] Batch dashboard active at: {monitor_url}")
        _wait_for_live_monitor(opts.keep_alive)
