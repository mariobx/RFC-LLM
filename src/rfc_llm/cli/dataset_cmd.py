"""Typer sub-app for `rfc-llm dataset`: Multi-task SFT/DPO/GRPO dataset builder, MITRE-149 corpus, and curriculum miner."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Annotated, Any, Dict, List, Literal, Optional

import typer

from rfc_llm.logging_config import (
    configure_pipeline_logging,
    get_pipeline_logger,
    log_structured_event,
)
from rfc_llm.system_config import SYSTEM_CONFIG

__all__ = [
    "dataset_app",
    "dataset_build_command",
    "dataset_mitre_149_command",
    "dataset_mine_command",
]

logger = get_pipeline_logger("cli_dataset")

dataset_app = typer.Typer(
    name="dataset",
    help=(
        "Build 4-task SFT/DPO/GRPO post-training datasets, compile and audit the official "
        "MITRE-149 CPSA corpus, and mine hard-protocol curricula at $0 cost."
    ),
    no_args_is_help=True,
    context_settings={"help_option_names": ["-h", "--help"]},
)


def _format_summary_value(val: Any) -> str:
    if isinstance(val, float):
        return f"{val:.4f}".rstrip("0").rstrip(".") or "0"
    if isinstance(val, dict):
        parts = [f"{k}={v}" for k, v in list(val.items())[:8]]
        suffix = f" (+{len(val) - 8} more)" if len(val) > 8 else ""
        return ", ".join(parts) + suffix
    if isinstance(val, (list, tuple)):
        if len(val) <= 5 and all(not isinstance(x, (dict, list)) for x in val):
            return ", ".join(str(x) for x in val)
        return f"{len(val)} item(s)"
    return str(val)


def _print_summary_table(title: str, rows: List[tuple[str, Any]], elapsed_s: float) -> None:
    """Prints a compact, human-readable aligned summary banner."""
    bar = "=" * 72
    typer.echo(f"\n{bar}")
    typer.echo(f" {title} ({elapsed_s:.2f}s)")
    typer.echo(bar)
    if rows:
        label_width = max(len(label) for label, _ in rows)
        for label, value in rows:
            typer.echo(f"  {label:<{label_width}} : {_format_summary_value(value)}")
    typer.echo(f"{bar}\n")


def _extract_report_rows(report: Dict[str, Any]) -> List[tuple[str, Any]]:
    """Extracts crisp top-level summary rows from a dataset/corpus/miner report dictionary."""
    rows: List[tuple[str, Any]] = []
    if not isinstance(report, dict):
        return [("Result", report)]

    priority_keys = [
        "output_dir",
        "output_path",
        "total_protocols",
        "total_examples",
        "compiled_ok",
        "compiled_count",
        "passed_count",
        "failed_count",
        "total_files_scanned",
        "files_scanned",
        "selected_count",
        "top_k",
        "sft_rows",
        "sft_count",
        "sft_total",
        "dpo_pairs",
        "dpo_count",
        "dpo_total",
        "mutants_minted",
        "mutants_count",
        "grpo_prompts",
        "grpo_count",
        "task_counts",
        "split_counts",
        "regime_counts",
        "category_counts",
        "quality_tier_counts",
        "cost_usd",
        "total_cost_usd",
        "audit_report_path",
        "artifacts",
        "outputs",
        "files",
    ]
    seen: set[str] = set()
    for key in priority_keys:
        if key in report and report[key] is not None:
            seen.add(key)
            val = report[key]
            if key in ("artifacts", "outputs", "files") and isinstance(val, dict):
                for sub_k, sub_v in val.items():
                    if sub_v is not None:
                        rows.append((f"{sub_k}", sub_v))
            else:
                rows.append((key.replace("_", " ").title(), val))

    # Append remaining concise scalar/small-dict fields without dumping huge lists
    for key, val in report.items():
        if key in seen or val is None:
            continue
        if isinstance(val, (list, tuple)) and len(val) > 8:
            rows.append((key.replace("_", " ").title(), f"{len(val)} item(s)"))
        elif isinstance(val, dict) and len(val) > 12:
            rows.append((key.replace("_", " ").title(), f"{len(val)} key(s)"))
        else:
            rows.append((key.replace("_", " ").title(), val))
    return rows


@dataset_app.command(
    name="build",
    context_settings={"help_option_names": ["-h", "--help"]},
)
def dataset_build_command(
    target_runs: Annotated[
        Optional[List[Path]],
        typer.Argument(
            help=(
                "Optional path(s) to verified RFC-LLM run directories (e.g. output/run_...). "
                "May be omitted when --include-mitre-149 is enabled."
            ),
        ),
    ] = None,
    output_dir: Annotated[
        Optional[Path],
        typer.Option(
            "--output-dir",
            "-o",
            metavar="DIR",
            show_default="output/multitask_dataset",
            help="Destination directory for sft_multitask.jsonl, dpo_pairs.jsonl, grpo_prompts.jsonl, and audit reports.",
            rich_help_panel="Output & Splits",
        ),
    ] = None,
    include_mitre_149: Annotated[
        bool,
        typer.Option(
            "--include-mitre-149/--no-include-mitre-149",
            help="Include the 149 official MITRE CPSA gold examples in the multi-task bundle.",
            rich_help_panel="Sources & Augmentation",
        ),
    ] = True,
    mitre_examples_dir: Annotated[
        Optional[Path],
        typer.Option(
            "--mitre-examples-dir",
            metavar="DIR",
            help="Custom directory containing official MITRE CPSA .scm examples (defaults to repo MITRE examples).",
            rich_help_panel="Sources & Augmentation",
        ),
    ] = None,
    mitre_max_examples: Annotated[
        Optional[int],
        typer.Option(
            "--mitre-max-examples",
            min=1,
            metavar="INT",
            help="Optional cap on the number of MITRE-149 examples compiled and included.",
            rich_help_panel="Sources & Augmentation",
        ),
    ] = None,
    include_mutant_dpo: Annotated[
        bool,
        typer.Option(
            "--include-mutant-dpo/--no-include-mutant-dpo",
            help="Mint compiler-verified single-defect minimal-mutant DPO pairs.",
            rich_help_panel="Sources & Augmentation",
        ),
    ] = True,
    max_mutants_per_protocol: Annotated[
        int,
        typer.Option(
            "--max-mutants-per-protocol",
            min=0,
            max=20,
            metavar="INT",
            help="Maximum compiler-verified mutant DPO pairs minted per protocol.",
            rich_help_panel="Sources & Augmentation",
        ),
    ] = 4,
    target_format: Annotated[
        Literal["scm", "json"],
        typer.Option(
            "--target-format",
            help="Target completion representation: 'scm' (MITRE CPSA Scheme) or 'json' (Pydantic JSON IR).",
            rich_help_panel="Format & Filtering",
        ),
    ] = "scm",
    min_tier: Annotated[
        Literal["GOLD", "SILVER", "BRONZE", "REJECTED"],
        typer.Option(
            "--min-tier",
            help="Minimum RFC-LLM verification quality tier to admit from target run directories.",
            rich_help_panel="Format & Filtering",
        ),
    ] = "BRONZE",
    val_ratio: Annotated[
        float,
        typer.Option(
            "--val-ratio",
            min=0.0,
            max=0.5,
            help="Zero-leakage validation split ratio.",
            rich_help_panel="Output & Splits",
        ),
    ] = 0.1,
    test_ratio: Annotated[
        float,
        typer.Option(
            "--test-ratio",
            min=0.0,
            max=0.5,
            help="Zero-leakage held-out test split ratio.",
            rich_help_panel="Output & Splits",
        ),
    ] = 0.1,
    seed: Annotated[
        int,
        typer.Option(
            "--seed",
            metavar="INT",
            help="Deterministic PRNG seed for cluster-aware splitting and oversampling.",
            rich_help_panel="Output & Splits",
        ),
    ] = 42,
    oversample_hard: Annotated[
        bool,
        typer.Option(
            "--oversample-hard/--no-oversample-hard",
            help="Oversample underrepresented hard cryptographic regimes (DH, macros, channels, stateful).",
            rich_help_panel="Sources & Augmentation",
        ),
    ] = True,
    debug: Annotated[
        bool,
        typer.Option(
            "--debug/--no-debug",
            help="Enable verbose DEBUG structured logging.",
            rich_help_panel="Logging",
        ),
    ] = False,
) -> None:
    """Build 4-task SFT + hardened DPO + GRPO prompt datasets from run directories and/or MITRE-149."""
    if val_ratio + test_ratio >= 1.0:
        typer.echo(
            f"Error: --val-ratio ({val_ratio}) + --test-ratio ({test_ratio}) must be strictly less than 1.0.",
            err=True,
        )
        raise typer.Exit(code=2)

    resolved_runs: List[Path] = []
    for raw_run in target_runs or []:
        candidate = raw_run.expanduser().resolve()
        if not candidate.exists():
            typer.echo(f"Error: Target run path does not exist: {candidate}", err=True)
            raise typer.Exit(code=1)
        resolved_runs.append(candidate)

    if not resolved_runs and not include_mitre_149:
        typer.echo(
            "Error: Provide at least one target run directory or enable --include-mitre-149.",
            err=True,
        )
        raise typer.Exit(code=2)

    resolved_mitre_dir: Optional[Path] = None
    if mitre_examples_dir is not None:
        resolved_mitre_dir = mitre_examples_dir.expanduser().resolve()
        if not resolved_mitre_dir.exists():
            typer.echo(f"Error: --mitre-examples-dir does not exist: {resolved_mitre_dir}", err=True)
            raise typer.Exit(code=1)

    resolved_out = (
        output_dir.expanduser().resolve()
        if output_dir is not None
        else (SYSTEM_CONFIG.DEFAULT_OUTPUT_DIR / "multitask_dataset").resolve()
    )
    resolved_out.mkdir(parents=True, exist_ok=True)
    run_log_path = resolved_out / "dataset_build.log"
    configure_pipeline_logging(logging.DEBUG if debug else logging.INFO, run_log_file=run_log_path)

    log_structured_event(
        logger,
        logging.INFO,
        "dataset_build_started",
        runs=len(resolved_runs),
        output_dir=resolved_out,
        include_mitre_149=include_mitre_149,
        mitre_max_examples=mitre_max_examples,
        include_mutant_dpo=include_mutant_dpo,
        max_mutants_per_protocol=max_mutants_per_protocol,
        target_format=target_format,
        min_tier=min_tier,
        val_ratio=val_ratio,
        test_ratio=test_ratio,
        seed=seed,
        oversample_hard=oversample_hard,
    )

    try:
        from rfc_llm.training_data.multitask_dataset_builder import build_multitask_training_bundle
    except ImportError as exc:
        logger.error("Failed to import multitask_dataset_builder: %s", exc)
        typer.echo(f"Error: Could not load multitask dataset builder module: {exc}", err=True)
        raise typer.Exit(code=1)

    t0 = time.monotonic()
    try:
        report = build_multitask_training_bundle(
            resolved_runs,
            resolved_out,
            include_mitre_149=include_mitre_149,
            mitre_examples_dir=resolved_mitre_dir,
            mitre_max_examples=mitre_max_examples,
            include_mutant_dpo=include_mutant_dpo,
            max_mutants_per_protocol=max_mutants_per_protocol,
            target_format=target_format,
            min_quality_tier=min_tier,
            val_ratio=val_ratio,
            test_ratio=test_ratio,
            seed=seed,
            oversample_hard_regimes=oversample_hard,
        )
    except Exception as exc:
        logger.error("Multitask dataset build failed: %s", exc, exc_info=debug)
        typer.echo(f"Error: Dataset build failed: {exc}", err=True)
        raise typer.Exit(code=1)

    elapsed_s = time.monotonic() - t0
    log_structured_event(
        logger,
        logging.INFO,
        "dataset_build_completed",
        output_dir=resolved_out,
        duration_s=round(elapsed_s, 3),
        log_file=run_log_path,
    )

    rows = _extract_report_rows(report if isinstance(report, dict) else {})
    if not any(label.lower() == "output dir" for label, _ in rows):
        rows.insert(0, ("Output Dir", resolved_out))
    rows.append(("Run Log", run_log_path))
    _print_summary_table("RFC-LLM MULTI-TASK DATASET BUILD COMPLETE", rows, elapsed_s)


@dataset_app.command(
    name="mitre-149",
    context_settings={"help_option_names": ["-h", "--help"]},
)
def dataset_mitre_149_command(
    examples_dir: Annotated[
        Optional[Path],
        typer.Option(
            "--examples-dir",
            metavar="DIR",
            help="Directory containing official MITRE CPSA 4.4.9 .scm example files (defaults to bundled examples).",
            rich_help_panel="Corpus Inputs & Output",
        ),
    ] = None,
    output_dir: Annotated[
        Optional[Path],
        typer.Option(
            "--output-dir",
            "-o",
            metavar="DIR",
            help="Output directory for compiled MITRE-149 corpus artifacts, specs, and mutants.",
            rich_help_panel="Corpus Inputs & Output",
        ),
    ] = None,
    max_examples: Annotated[
        Optional[int],
        typer.Option(
            "--max-examples",
            min=1,
            metavar="INT",
            help="Optional cap on how many MITRE example files to process.",
            rich_help_panel="Corpus Inputs & Output",
        ),
    ] = None,
    include_mutants: Annotated[
        bool,
        typer.Option(
            "--include-mutants/--no-include-mutants",
            help="Mint compiler-verified single-defect mutants for each passing MITRE example.",
            rich_help_panel="Mutant & Spec Synthesis",
        ),
    ] = True,
    max_mutants: Annotated[
        int,
        typer.Option(
            "--max-mutants",
            min=0,
            max=20,
            metavar="INT",
            help="Maximum compiler-verified mutants generated per MITRE example.",
            rich_help_panel="Mutant & Spec Synthesis",
        ),
    ] = 3,
    use_llm: Annotated[
        bool,
        typer.Option(
            "--use-llm/--no-use-llm",
            help="Synthesize natural-language RFC-like specs via an LLM (default: --no-use-llm = $0 deterministic).",
            rich_help_panel="Mutant & Spec Synthesis",
        ),
    ] = False,
    model: Annotated[
        Optional[str],
        typer.Option(
            "--model",
            "-m",
            metavar="MODEL",
            help="Model identifier when --use-llm is enabled (falls back to RFC_LLM_MODEL).",
            rich_help_panel="Mutant & Spec Synthesis",
        ),
    ] = None,
    max_cost_usd: Annotated[
        float,
        typer.Option(
            "--max-cost-usd",
            min=0.0,
            help="Maximum USD budget cap when --use-llm is enabled.",
            rich_help_panel="Mutant & Spec Synthesis",
        ),
    ] = 0.25,
    timeout: Annotated[
        float,
        typer.Option(
            "--timeout",
            min=0.5,
            help="Per-file MITRE CPSA binary timeout in seconds.",
            rich_help_panel="Execution",
        ),
    ] = 10.0,
    debug: Annotated[
        bool,
        typer.Option(
            "--debug/--no-debug",
            help="Enable verbose DEBUG structured logging.",
            rich_help_panel="Logging",
        ),
    ] = False,
) -> None:
    """Compile, audit, reverse-spec, and mint compiler-verified mutants from the 149 MITRE CPSA examples."""
    resolved_examples_dir: Optional[Path] = None
    if examples_dir is not None:
        resolved_examples_dir = examples_dir.expanduser().resolve()
        if not resolved_examples_dir.exists():
            typer.echo(f"Error: --examples-dir does not exist: {resolved_examples_dir}", err=True)
            raise typer.Exit(code=1)

    resolved_output_dir: Optional[Path] = None
    if output_dir is not None:
        resolved_output_dir = output_dir.expanduser().resolve()
        resolved_output_dir.mkdir(parents=True, exist_ok=True)
        run_log_path = resolved_output_dir / "mitre_149_corpus.log"
    else:
        run_log_path = SYSTEM_CONFIG.LOGS_DIR / "mitre_149_corpus.log"

    configure_pipeline_logging(logging.DEBUG if debug else logging.INFO, run_log_file=run_log_path)

    log_structured_event(
        logger,
        logging.INFO,
        "dataset_mitre_149_started",
        examples_dir=resolved_examples_dir,
        output_dir=resolved_output_dir,
        max_examples=max_examples,
        include_mutants=include_mutants,
        max_mutants=max_mutants,
        use_llm=use_llm,
        model=model,
        max_cost_usd=max_cost_usd if use_llm else 0.0,
        timeout_s=timeout,
    )

    try:
        from rfc_llm.training_data.mitre_examples_corpus import build_mitre_149_corpus
    except ImportError as exc:
        logger.error("Failed to import mitre_examples_corpus: %s", exc)
        typer.echo(f"Error: Could not load MITRE-149 corpus builder module: {exc}", err=True)
        raise typer.Exit(code=1)

    t0 = time.monotonic()
    try:
        report = build_mitre_149_corpus(
            examples_dir=resolved_examples_dir,
            output_dir=resolved_output_dir,
            max_examples=max_examples,
            include_mutants=include_mutants,
            max_mutants_per_example=max_mutants,
            synthesize_specs_with_llm=use_llm,
            model=model,
            max_cost_usd=max_cost_usd,
            timeout_per_file=timeout,
        )
    except Exception as exc:
        logger.error("MITRE-149 corpus build failed: %s", exc, exc_info=debug)
        typer.echo(f"Error: MITRE-149 corpus build failed: {exc}", err=True)
        raise typer.Exit(code=1)

    elapsed_s = time.monotonic() - t0
    log_structured_event(
        logger,
        logging.INFO,
        "dataset_mitre_149_completed",
        output_dir=report.get("output_dir") if isinstance(report, dict) else resolved_output_dir,
        duration_s=round(elapsed_s, 3),
        log_file=run_log_path,
    )

    rows = _extract_report_rows(report if isinstance(report, dict) else {})
    rows.append(("Run Log", run_log_path))
    _print_summary_table("MITRE-149 GOLD CORPUS BUILD COMPLETE", rows, elapsed_s)


@dataset_app.command(
    name="mine",
    context_settings={"help_option_names": ["-h", "--help"]},
)
def dataset_mine_command(
    source_dirs: Annotated[
        Optional[List[Path]],
        typer.Argument(
            help=(
                "Directory path(s) of RFC/standards text files to mine. "
                "Defaults to refrences/all_RFCs and refrences/global_standards when present."
            ),
        ),
    ] = None,
    output: Annotated[
        Optional[Path],
        typer.Option(
            "--output",
            "-o",
            metavar="FILE",
            help="Optional output JSON path for the ranked hard-protocol curriculum manifest.",
            rich_help_panel="Output & Limits",
        ),
    ] = None,
    max_files: Annotated[
        Optional[int],
        typer.Option(
            "--max-files",
            min=1,
            metavar="INT",
            help="Optional cap on the number of source documents scanned.",
            rich_help_panel="Output & Limits",
        ),
    ] = None,
    top_k: Annotated[
        int,
        typer.Option(
            "--top-k",
            min=1,
            metavar="INT",
            help="Number of highest-priority hard protocols to include in the mined curriculum.",
            rich_help_panel="Output & Limits",
        ),
    ] = 100,
    debug: Annotated[
        bool,
        typer.Option(
            "--debug/--no-debug",
            help="Enable verbose DEBUG structured logging.",
            rich_help_panel="Logging",
        ),
    ] = False,
) -> None:
    """Run the $0 hard-protocol curriculum miner over RFC and global standards directories."""
    resolved_dirs: List[Path] = []
    if source_dirs:
        for raw_dir in source_dirs:
            candidate = raw_dir.expanduser().resolve()
            if not candidate.exists():
                typer.echo(f"Error: Source directory does not exist: {candidate}", err=True)
                raise typer.Exit(code=1)
            resolved_dirs.append(candidate)
    else:
        default_candidates = [
            (SYSTEM_CONFIG.PROJECT_ROOT / "refrences" / "all_RFCs").resolve(),
            (SYSTEM_CONFIG.PROJECT_ROOT / "refrences" / "global_standards").resolve(),
        ]
        resolved_dirs = [cand for cand in default_candidates if cand.exists()]
        if not resolved_dirs:
            typer.echo(
                "Error: No source directories specified and default directories "
                "(refrences/all_RFCs, refrences/global_standards) were not found.",
                err=True,
            )
            raise typer.Exit(code=1)

    resolved_output: Optional[Path] = None
    if output is not None:
        resolved_output = output.expanduser().resolve()
        resolved_output.parent.mkdir(parents=True, exist_ok=True)
        run_log_path = resolved_output.parent / "curriculum_mine.log"
    else:
        run_log_path = SYSTEM_CONFIG.LOGS_DIR / "curriculum_mine.log"

    configure_pipeline_logging(logging.DEBUG if debug else logging.INFO, run_log_file=run_log_path)

    log_structured_event(
        logger,
        logging.INFO,
        "dataset_mine_started",
        source_dirs=[str(d) for d in resolved_dirs],
        output_path=resolved_output,
        max_files=max_files,
        top_k=top_k,
    )

    try:
        from rfc_llm.training_data.curriculum_miner import mine_hard_protocol_curriculum
    except ImportError as exc:
        logger.error("Failed to import curriculum_miner: %s", exc)
        typer.echo(f"Error: Could not load curriculum miner module: {exc}", err=True)
        raise typer.Exit(code=1)

    t0 = time.monotonic()
    try:
        report = mine_hard_protocol_curriculum(
            resolved_dirs,
            output_path=resolved_output,
            max_files=max_files,
            top_k=top_k,
        )
    except Exception as exc:
        logger.error("Hard-protocol curriculum mining failed: %s", exc, exc_info=debug)
        typer.echo(f"Error: Curriculum mining failed: {exc}", err=True)
        raise typer.Exit(code=1)

    elapsed_s = time.monotonic() - t0
    log_structured_event(
        logger,
        logging.INFO,
        "dataset_mine_completed",
        output_path=report.get("output_path") if isinstance(report, dict) else resolved_output,
        duration_s=round(elapsed_s, 3),
        log_file=run_log_path,
    )

    rows = _extract_report_rows(report if isinstance(report, dict) else {})
    rows.append(("Source Dirs", [str(d) for d in resolved_dirs]))
    rows.append(("Run Log", run_log_path))
    _print_summary_table("HARD-PROTOCOL CURRICULUM MINING COMPLETE ($0)", rows, elapsed_s)
