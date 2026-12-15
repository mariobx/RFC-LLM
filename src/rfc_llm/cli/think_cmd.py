"""Typer command for `rfc-llm think`: Phase 3 Hindsight Reasoning (<think>) Synthesizer."""

from __future__ import annotations

import re
import sys
import time
from pathlib import Path
from typing import Annotated, List, Literal, Optional

import typer

from rfc_llm.generate_think.dspy_think_synthesizer import (
    get_last_failed_jobs,
    get_think_cost_summary,
    process_targets,
)
from rfc_llm.logging_config import configure_pipeline_logging
from rfc_llm.system_config import STAGE_DEFAULT_TIMEOUTS, SYSTEM_CONFIG
from rfc_llm.visualizer.think_server import run_think_visualizer_in_background

__all__ = [
    "resolve_output_bundle_dir",
    "think_command",
]


def resolve_output_bundle_dir(
    bundle_dir: Optional[str],
    output_name: Optional[str],
) -> Optional[Path]:
    """Resolves `--bundle-dir` and/or `--output-name` into a target bundle directory.

    - `--output-name <NAME>` alone creates `SYSTEM_CONFIG.DEFAULT_OUTPUT_DIR / <safe_name>`
      (e.g. `output/deepseek_deepseek-v4-pro_think`). Any `/`, `\\`, `:`, or whitespace in
      `<NAME>` (such as `deepseek/deepseek-v4-pro`) is normalized to `_` so a single flat
      directory is created under `output/`.
    - `--bundle-dir <DIR>` + `--output-name <NAME>` creates `<DIR>/<safe_name>`.
    - `--bundle-dir <DIR>` alone resolves `<DIR>` directly.
    - Neither returns `None` (in-place synthesis alongside `*_trajectory.json`).
    """
    clean_name: Optional[str] = None
    if output_name is not None:
        raw_parts = output_name.strip().replace("\\", "/").split("/")
        if any(part == ".." for part in raw_parts):
            raise ValueError(
                f"Invalid --output-name value (path traversal '..' is not allowed): {output_name!r}"
            )
        stripped = output_name.strip().strip("/\\")
        sanitized = re.sub(r"[/\\:\s]+", "_", stripped)
        sanitized = re.sub(r"_+", "_", sanitized).strip(".")
        if not sanitized:
            raise ValueError(f"Invalid --output-name value: {output_name!r}")
        clean_name = sanitized

    if bundle_dir and clean_name:
        return (Path(bundle_dir).expanduser().resolve() / clean_name).resolve()
    if clean_name:
        return (SYSTEM_CONFIG.DEFAULT_OUTPUT_DIR / clean_name).resolve()
    if bundle_dir:
        return Path(bundle_dir).expanduser().resolve()
    return None


def _serve_forever(url: str, keep_alive_seconds: int = -1) -> None:
    """Blocks while the Think Visualizer server runs until interrupted or timeout expires."""
    print(f"\n[THINK VIEWER] Live at: {url}")
    if keep_alive_seconds < 0:
        print("[THINK VIEWER] Press Ctrl+C to stop.")
        try:
            while True:
                time.sleep(1.0)
        except KeyboardInterrupt:
            print("\n[THINK VIEWER] Stopped.")
    elif keep_alive_seconds > 0:
        print(f"[THINK VIEWER] Keeping server active for {keep_alive_seconds}s...")
        try:
            time.sleep(keep_alive_seconds)
        except KeyboardInterrupt:
            print("\n[THINK VIEWER] Stopped.")


def think_command(
    target_paths: Annotated[
        List[str],
        typer.Argument(
            help=(
                "One or more paths to timestamped run directories (e.g. output/run_2026-10-19_19-17-33), "
                "metadata_index.json files, RFC directories, or <protocol>_trajectory.json files."
            )
        ),
    ],
    # --- LLM Settings ---
    model: Annotated[
        Optional[str],
        typer.Option(
            "--model",
            "-m",
            metavar="MODEL",
            help=(
                "Provider-agnostic model identifier (e.g. 'nous/anthropic/claude-haiku-5.5', "
                "'strata/unsloth-iq4_xs', 'ollama/qwq:32b'). Falls back to RFC_LLM_MODEL in .env. "
                "Not required when --mode deterministic is selected."
            ),
            rich_help_panel="LLM Settings",
        ),
    ] = None,
    max_tokens: Annotated[
        Optional[int],
        typer.Option(
            "--max-tokens",
            min=1,
            metavar="INT",
            help="Max output tokens override for think synthesis (default: model/provider default).",
            rich_help_panel="LLM Settings",
        ),
    ] = None,
    timeout: Annotated[
        Optional[int],
        typer.Option(
            "--timeout",
            min=1,
            metavar="SECONDS",
            help=f"HTTP timeout in seconds for think synthesis (default: {STAGE_DEFAULT_TIMEOUTS['think']}s).",
            rich_help_panel="LLM Settings",
        ),
    ] = None,
    mode: Annotated[
        Literal["auto", "llm", "deterministic"],
        typer.Option(
            "--mode",
            help=(
                "Synthesis mode: 'auto' (DSPy/LLM hindsight rationalization with deterministic fallback), "
                "'llm' (strict DSPy/LLM hindsight rationalization, no fallback), or 'deterministic' "
                "(100% programmatic AST + compiler trajectory rendering with zero LLM calls)."
            ),
            rich_help_panel="LLM Settings",
        ),
    ] = "auto",
    # --- Format & Output ---
    target_format: Annotated[
        Literal["scm", "json"],
        typer.Option(
            "--target-format",
            help=(
                "Target completion format for <think> synthesis and SFT/DPO datasets: "
                "'scm' (raw MITRE CPSA Scheme .scm) or 'json' (RFC-LLM CPSAProtocolSpecification Pydantic JSON IR)."
            ),
            rich_help_panel="Format & Output",
        ),
    ] = "scm",
    json_system_prompt: Annotated[
        Literal["compact", "schema", "stage2"],
        typer.Option(
            "--json-system-prompt",
            help=(
                "System prompt style for --target-format json SFT/DPO rows: 'compact' (~250-token summary), "
                "'schema' (deduplicated CPSAProtocolSpecification schema), or 'stage2' (full extraction prompt + schema)."
            ),
            rich_help_panel="Format & Output",
        ),
    ] = "compact",
    min_tier: Annotated[
        Literal["GOLD", "SILVER", "BRONZE", "REJECTED"],
        typer.Option(
            "--min-tier",
            help="Minimum verification quality tier to synthesize <think> tokens for.",
            rich_help_panel="Format & Output",
        ),
    ] = "BRONZE",
    bundle_dir: Annotated[
        Optional[str],
        typer.Option(
            "--bundle-dir",
            metavar="DIR",
            help=(
                "Export a self-contained dataset directory where each protocol gets its own folder "
                "containing every artifact plus top-level MANIFEST.csv, sft_train.jsonl, and dpo_pairs.jsonl."
            ),
            rich_help_panel="Format & Output",
        ),
    ] = None,
    output_name: Annotated[
        Optional[str],
        typer.Option(
            "--output-name",
            "-o",
            metavar="NAME",
            help=(
                "Named output directory under output/ (e.g. 'deepseek/deepseek-v4-pro' -> "
                "output/deepseek_deepseek-v4-pro). Exports a self-contained bundle without mutating target_paths. "
                "If combined with --bundle-dir DIR, writes to DIR/<NAME>."
            ),
            rich_help_panel="Format & Output",
        ),
    ] = None,
    overwrite: Annotated[
        bool,
        typer.Option(
            "--overwrite",
            help="Regenerate <protocol>_think.json even when a valid one already exists (default: skip-existing).",
            rich_help_panel="Format & Output",
        ),
    ] = False,
    no_dedup: Annotated[
        bool,
        typer.Option(
            "--no-dedup",
            help="Disable cross-run deduplication by canonical protocol ID.",
            rich_help_panel="Format & Output",
        ),
    ] = False,
    no_jsonl: Annotated[
        bool,
        typer.Option(
            "--no-jsonl",
            help="Do not export consolidated sft_train.jsonl and dpo_pairs.jsonl.",
            rich_help_panel="Format & Output",
        ),
    ] = False,
    val_ratio: Annotated[
        float,
        typer.Option(
            "--val-ratio",
            min=0.0,
            max=0.5,
            help=(
                "Optional cluster-aware zero-leakage validation split ratio "
                "(e.g. 0.1 exports sft_train_split/sft_val_split & dpo_train_split/dpo_val_split)."
            ),
            rich_help_panel="Format & Output",
        ),
    ] = 0.0,
    group_families: Annotated[
        bool,
        typer.Option(
            "--group-families",
            help=(
                "When --val-ratio > 0, keep entire protocol families "
                "(TLS, IKEv2, Noise, SSH, etc.) on one side of the train/val split."
            ),
            rich_help_panel="Format & Output",
        ),
    ] = False,
    include_mutant_dpo: Annotated[
        bool,
        typer.Option(
            "--include-mutant-dpo/--no-include-mutant-dpo",
            help=(
                "Augment repair_log DPO pairs with compiler-verified single-defect minimal-mutant DPO pairs "
                "(verified directly against MITRE cpsa4roletran/cpsa4/cpsa4goalsat)."
            ),
            rich_help_panel="Format & Output",
        ),
    ] = True,
    max_mutants_per_protocol: Annotated[
        int,
        typer.Option(
            "--max-mutants-per-protocol",
            min=0,
            max=10,
            metavar="INT",
            help="Maximum compiler-verified mutant DPO pairs to synthesize per protocol (default: 4).",
            rich_help_panel="Format & Output",
        ),
    ] = 4,
    dpo_include_think: Annotated[
        bool,
        typer.Option(
            "--dpo-include-think",
            help=(
                "Include <think> prefix inside DPO pairs (default: False = zero-leakage code-only DPO; "
                "when enabled, pairs with positive chosen-identifier <think> bias are hard-dropped)."
            ),
            rich_help_panel="Format & Output",
        ),
    ] = False,
    # --- Execution ---
    workers: Annotated[
        Optional[int],
        typer.Option(
            "--workers",
            "-j",
            min=1,
            metavar="INT",
            help="Parallel synthesis worker threads (default: 4 for llm/auto, 1 for deterministic).",
            rich_help_panel="Execution",
        ),
    ] = None,
    max_rounds: Annotated[
        int,
        typer.Option(
            "--max-rounds",
            min=1,
            metavar="INT",
            help="Maximum queue-drain retry waves for failed protocols.",
            rich_help_panel="Execution",
        ),
    ] = 3,
    # --- Live Viewer ---
    visualize: Annotated[
        bool,
        typer.Option(
            "--visualize/--no-visualize",
            help="Launch or disable the live monochrome Think Viewer web UI during synthesis.",
            rich_help_panel="Live Viewer",
        ),
    ] = True,
    host: Annotated[
        str,
        typer.Option(
            "--host",
            metavar="HOST",
            help="Host interface for the Think Viewer web server.",
            rich_help_panel="Live Viewer",
        ),
    ] = "127.0.0.1",
    port: Annotated[
        int,
        typer.Option(
            "--port",
            min=1,
            max=65535,
            metavar="PORT",
            help="Port for the Think Viewer web server.",
            rich_help_panel="Live Viewer",
        ),
    ] = 8090,
    keep_alive: Annotated[
        int,
        typer.Option(
            "--keep-alive",
            metavar="SECONDS",
            help="Keep the Think Viewer running after synthesis finishes (omit value or pass -1 to stay alive until Ctrl+C).",
            rich_help_panel="Live Viewer",
        ),
    ] = 0,
) -> None:
    """Synthesize Phase 3 hindsight reasoning (<think>) traces and SFT/DPO bundles from verified CPSA runs."""
    configure_pipeline_logging()

    targets: List[Path] = []
    for raw_t in target_paths:
        t = Path(raw_t).expanduser().resolve()
        if not t.exists():
            typer.echo(f"Error: Target path does not exist: {t}", err=True)
            raise typer.Exit(code=1)
        targets.append(t)

    try:
        resolved_bundle_dir = resolve_output_bundle_dir(bundle_dir, output_name)
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2)

    # Validate LLM model upfront ONLY when mode != "deterministic"
    active_model: Optional[str] = None
    effective_max_tokens: Optional[int] = None
    effective_timeout: Optional[int] = None
    if mode != "deterministic":
        try:
            stage_cfg = SYSTEM_CONFIG.resolve_stage_llm_config(
                "think",
                model=model,
                max_tokens=max_tokens,
                timeout=timeout,
            )
        except ValueError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(code=2)
        active_model = stage_cfg.model
        effective_max_tokens = stage_cfg.max_tokens
        effective_timeout = stage_cfg.timeout

    effective_workers = workers if workers is not None else (1 if mode == "deterministic" else 4)

    print(f"\n{'=' * 70}")
    print(" RFC-LLM PHASE 3: HINDSIGHT REASONING (<think>) SYNTHESIZER")
    print(f"{'=' * 70}")
    print(f"- Target(s)   : {', '.join(str(t) for t in targets)}")
    if resolved_bundle_dir:
        print(f"- Bundle Dir  : {resolved_bundle_dir}")
    print(
        f"- Target Fmt  : {target_format}"
        + (f" (system_prompt={json_system_prompt})" if target_format == "json" else "")
    )
    print(f"- Mode        : {mode}")
    if mode != "deterministic":
        print(f"- Model       : {active_model}")
        print(f"- Max Tokens  : {effective_max_tokens if effective_max_tokens is not None else 'model default'}")
        print(f"- Timeout     : {effective_timeout}s")
    print(f"- Workers     : {effective_workers}")
    print(f"- Max Rounds  : {max(1, int(max_rounds))}")
    print(f"- Min Tier    : {min_tier}")
    print(f"- Resume Mode : {'overwrite' if overwrite else 'skip-existing'}")
    print(f"- Deduplicate : {not no_dedup}")
    if val_ratio > 0.0:
        print(f"- Val Split   : {val_ratio:.2f} (group_families={group_families})")

    think_server = None
    if visualize:
        watch_dirs = [resolved_bundle_dir] if resolved_bundle_dir else targets
        think_server = run_think_visualizer_in_background(
            target_dirs=watch_dirs,
            host=host,
            port=port,
            title_label=resolved_bundle_dir.name if resolved_bundle_dir else None,
        )
        print(f"- Think UI    : {think_server.url}")
    print(f"{'=' * 70}\n")

    t0 = time.monotonic()
    generated_files = process_targets(
        target_paths=targets,
        model=active_model,
        mode=mode,
        min_tier=min_tier,
        export_jsonl=not no_jsonl,
        overwrite=overwrite,
        deduplicate=not no_dedup,
        bundle_dir=resolved_bundle_dir,
        on_event=think_server.publish_event if think_server else None,
        workers=effective_workers,
        max_rounds=max(1, int(max_rounds)),
        target_format=target_format,
        json_system_prompt_mode=json_system_prompt,
        max_tokens=effective_max_tokens,
        timeout=effective_timeout,
        val_ratio=val_ratio,
        group_families=group_families,
        include_mutant_dpo=include_mutant_dpo,
        max_mutants_per_protocol=max_mutants_per_protocol,
        dpo_include_think=dpo_include_think,
    )
    elapsed = time.monotonic() - t0
    cost_summary = get_think_cost_summary()
    failed_jobs = get_last_failed_jobs()

    print(f"\n{'=' * 70}")
    print(f" PHASE 3 COMPLETE: {len(generated_files)} <protocol>_think.json artifact(s) in {elapsed:.1f}s")
    print(f"{'=' * 70}")
    for path in generated_files:
        print(f"  -> {path}")
    if resolved_bundle_dir:
        print(f"\n  Bundle Manifest : {resolved_bundle_dir / 'MANIFEST.csv'}")
        print(f"  Job Status      : {resolved_bundle_dir / 'job_status.json'}")
        print(f"  Failed Ledger   : {resolved_bundle_dir / 'failed_jobs.json'}")
        if not no_jsonl:
            print(f"  SFT Dataset     : {resolved_bundle_dir / 'sft_train.jsonl'}")
            if (resolved_bundle_dir / "dpo_pairs.jsonl").exists():
                print(f"  DPO Pairs       : {resolved_bundle_dir / 'dpo_pairs.jsonl'}")
            if (resolved_bundle_dir / "sft_train_split.jsonl").exists():
                print(f"  SFT Train Split : {resolved_bundle_dir / 'sft_train_split.jsonl'}")
                print(f"  SFT Val Split   : {resolved_bundle_dir / 'sft_val_split.jsonl'}")
            if (resolved_bundle_dir / "dpo_train_split.jsonl").exists():
                print(f"  DPO Train Split : {resolved_bundle_dir / 'dpo_train_split.jsonl'}")
                print(f"  DPO Val Split   : {resolved_bundle_dir / 'dpo_val_split.jsonl'}")
            if (resolved_bundle_dir / "dataset_hygiene_audit.json").exists():
                print(f"  Hygiene Audit   : {resolved_bundle_dir / 'dataset_hygiene_audit.json'}")
            if (resolved_bundle_dir / "dpo_audit_report.json").exists():
                print(f"  DPO Audit       : {resolved_bundle_dir / 'dpo_audit_report.json'}")
    if failed_jobs:
        print(
            f"\n  FAILED PROTOCOLS ({len(failed_jobs)} unresolved — saved to failed_jobs.json; "
            f"re-run the exact same command to retry only these):"
        )
        for item in failed_jobs[:15]:
            print(f"  - {item['folder_name']} (attempts={item['attempts']}): {str(item['last_error'])[:120]}")
        if len(failed_jobs) > 15:
            print(f"  ... and {len(failed_jobs) - 15} more (see failed_jobs.json)")
    if cost_summary["calls"] > 0:
        print(f"\n  PHASE 3 COST & TOKEN TELEMETRY ({cost_summary['model'] or active_model})")
        print(f"  - LLM Calls         : {cost_summary['calls']}")
        print(
            f"  - Prompt Tokens     : {cost_summary['prompt_tokens']:,} "
            f"(cached: {cost_summary['cached_tokens']:,})"
        )
        print(f"  - Completion Tokens : {cost_summary['completion_tokens']:,}")
        print(f"  - Total Tokens      : {cost_summary['total_tokens']:,}")
        print(f"  - Total USD Cost    : ${cost_summary['cost_usd']:.5f}")
    print(f"{'=' * 70}\n")

    if think_server:
        if keep_alive != 0:
            _serve_forever(think_server.url, keep_alive_seconds=keep_alive)
        elif sys.stdin.isatty():
            print(f"[THINK VIEWER] View synthesized <think> traces at: {think_server.url}")
            try:
                input("[THINK VIEWER] Press Enter to exit (server remains live until keypress)... ")
            except (EOFError, KeyboardInterrupt):
                pass
