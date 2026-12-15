"""Typer sub-app for `rfc-llm rlvr`: Live-compiler MITRE CPSA 4.4.9 RLVR / GRPO scoring and evaluation."""

from __future__ import annotations

import json
import logging
import sys
import time
from pathlib import Path
from typing import Annotated, Literal, Optional

import typer

from rfc_llm.logging_config import (
    configure_pipeline_logging,
    get_pipeline_logger,
    log_structured_event,
)

__all__ = [
    "rlvr_app",
    "rlvr_score_command",
    "rlvr_eval_command",
]

logger = get_pipeline_logger("cli_rlvr")

rlvr_app = typer.Typer(
    name="rlvr",
    help=(
        "Live-compiler MITRE CPSA 4.4.9 RLVR / GRPO reward scoring for single completions "
        "and parallel JSONL batch evaluation."
    ),
    no_args_is_help=True,
    context_settings={"help_option_names": ["-h", "--help"]},
)


def _redirect_console_logs_to_stderr() -> None:
    """Routes console log handlers to stderr so `--json-out` keeps stdout 100% pure JSON."""
    root_logger = logging.getLogger("rfc_llm")
    for handler in root_logger.handlers:
        if isinstance(handler, logging.StreamHandler) and not isinstance(handler, logging.FileHandler):
            handler.setStream(sys.stderr)


def _pass_badge(passed: bool) -> str:
    return "PASS" if passed else "FAIL"


@rlvr_app.command(
    name="score",
    context_settings={"help_option_names": ["-h", "--help"]},
)
def rlvr_score_command(
    completion_file: Annotated[
        Path,
        typer.Argument(
            help="Path to a .scm, .json, or raw model completion text file to score live.",
        ),
    ],
    spec_file: Annotated[
        Optional[Path],
        typer.Option(
            "--spec-file",
            metavar="FILE",
            help="Optional ground-truth RFC/spec text file for specification token recall scoring.",
            rich_help_panel="Scoring Settings",
        ),
    ] = None,
    target_format: Annotated[
        Literal["auto", "scm", "json"],
        typer.Option(
            "--target-format",
            help="Completion format expected: 'auto', 'scm', or 'json'.",
            rich_help_panel="Scoring Settings",
        ),
    ] = "auto",
    cpsa_timeout: Annotated[
        float,
        typer.Option(
            "--cpsa-timeout",
            min=0.5,
            metavar="SECONDS",
            help="Timeout in seconds for MITRE cpsa4 verification.",
            rich_help_panel="Scoring Settings",
        ),
    ] = 12.0,
    json_out: Annotated[
        bool,
        typer.Option(
            "--json-out/--no-json-out",
            help="Print machine-readable JSON breakdown to stdout (routes logs to stderr).",
            rich_help_panel="Output",
        ),
    ] = False,
    debug: Annotated[
        bool,
        typer.Option(
            "--debug/--no-debug",
            help="Enable verbose DEBUG structured logging.",
            rich_help_panel="Logging",
        ),
    ] = False,
) -> None:
    """Score a single .scm, .json, or raw LLM completion live via MITRE CPSA 4.4.9."""
    resolved_file = completion_file.expanduser().resolve()
    if not resolved_file.exists() or not resolved_file.is_file():
        typer.echo(f"Error: Completion file does not exist: {resolved_file}", err=True)
        raise typer.Exit(code=1)

    spec_text: Optional[str] = None
    resolved_spec: Optional[Path] = None
    if spec_file is not None:
        resolved_spec = spec_file.expanduser().resolve()
        if not resolved_spec.exists() or not resolved_spec.is_file():
            typer.echo(f"Error: Spec file does not exist: {resolved_spec}", err=True)
            raise typer.Exit(code=1)
        spec_text = resolved_spec.read_text(encoding="utf-8", errors="replace")

    configure_pipeline_logging(logging.DEBUG if debug else logging.INFO)
    if json_out:
        _redirect_console_logs_to_stderr()

    from rfc_llm.rlvr.cpsa_reward_engine import (
        CPSARewardConfig,
        SEVERE_CHEAT_FLAGS,
        score_cpsa_completion,
    )

    completion_text = resolved_file.read_text(encoding="utf-8", errors="replace")
    cfg = CPSARewardConfig(
        target_format=target_format,
        cpsa4_timeout_seconds=cpsa_timeout,
    )

    log_structured_event(
        logger,
        logging.INFO,
        "rlvr_score_started",
        file=resolved_file.name,
        target_format=target_format,
        cpsa_timeout_s=cpsa_timeout,
        has_spec=spec_text is not None,
    )

    breakdown = score_cpsa_completion(
        completion_text,
        spec_text=spec_text,
        config=cfg,
    )

    log_structured_event(
        logger,
        logging.INFO,
        "rlvr_score_completed",
        file=resolved_file.name,
        total_reward=breakdown.total_reward,
        detected_format=breakdown.detected_format,
        algebra=breakdown.algebra,
        parse_passed=breakdown.parse_passed,
        executable_passed=breakdown.executable_passed,
        cpsa4_terminated=breakdown.cpsa4_terminated,
        shapes_count=breakdown.shapes_count,
        goalsat_verdict=breakdown.goalsat_verdict,
        cheat_flags=len(breakdown.cheat_flags),
        elapsed_ms=breakdown.elapsed_ms,
    )

    if json_out:
        typer.echo(json.dumps(breakdown.model_dump(), indent=2))
        return

    bar = "=" * 72
    t1 = breakdown.tier_scores.get("parse_and_herald", 0.0)
    t2 = breakdown.tier_scores.get("executable", 0.0)
    t3 = breakdown.tier_scores.get("shapes_realized", 0.0)
    t4 = breakdown.tier_scores.get("semantic_goals", 0.0)
    severe_hits = [f for f in breakdown.cheat_flags if f in SEVERE_CHEAT_FLAGS]

    typer.echo(f"\n{bar}")
    typer.echo(" RFC-LLM LIVE-COMPILER RLVR REWARD BREAKDOWN")
    typer.echo(bar)
    typer.echo(f"  File             : {resolved_file}")
    if resolved_spec is not None:
        typer.echo(f"  Spec File        : {resolved_spec}")
    typer.echo(f"  Detected Format  : {breakdown.detected_format} (algebra={breakdown.algebra})")
    typer.echo(f"  Elapsed          : {breakdown.elapsed_ms:.1f} ms")
    typer.echo(f"  TOTAL REWARD     : {breakdown.total_reward:+.4f} / 1.0000")
    typer.echo("-" * 72)
    typer.echo("  TIER-BY-TIER VERIFICATION")
    typer.echo(
        f"    Tier 1 Parse & Herald  : {t1:.4f} / {cfg.w_parse_and_herald:.2f}  "
        f"[parse={_pass_badge(breakdown.parse_passed)}, herald={_pass_badge(breakdown.herald_present)}]"
    )
    typer.echo(
        f"    Tier 2 Executability   : {t2:.4f} / {cfg.w_executable:.2f}  "
        f"[roletran={_pass_badge(breakdown.executable_passed)}]"
    )
    typer.echo(
        f"    Tier 3 Shapes Realized : {t3:.4f} / {cfg.w_shapes_realized:.2f}  "
        f"[cpsa4={_pass_badge(breakdown.cpsa4_terminated)}, shapes={breakdown.shapes_count}]"
    )
    typer.echo(
        f"    Tier 4 Semantic Goals  : {t4:.4f} / {cfg.w_semantic_goals:.2f}  "
        f"[goalsat={breakdown.goalsat_verdict} ({breakdown.goalsat_satisfied_ratio * 100:.1f}%)]"
    )
    typer.echo(
        f"    Security Profile       : secrecy={breakdown.secrecy_status} | auth={breakdown.auth_profile}"
    )
    if breakdown.spec_token_recall is not None:
        typer.echo(f"    Spec Token Recall      : {breakdown.spec_token_recall * 100:.1f}%")
    typer.echo("-" * 72)
    if breakdown.cheat_flags:
        severity_tag = " [SEVERE FLOOR TRIGGERED]" if severe_hits else ""
        typer.echo(f"  Anti-Cheat Flags : {', '.join(breakdown.cheat_flags)}{severity_tag}")
    else:
        typer.echo("  Anti-Cheat Flags : none")
    if breakdown.modeling_defects:
        typer.echo(f"  Modeling Defects : {', '.join(breakdown.modeling_defects)}")
    else:
        typer.echo("  Modeling Defects : none")
    if breakdown.compiler_diagnostic:
        typer.echo(f"  Diagnostic       : {breakdown.compiler_diagnostic}")
    typer.echo(f"{bar}\n")


@rlvr_app.command(
    name="eval",
    context_settings={"help_option_names": ["-h", "--help"]},
)
def rlvr_eval_command(
    jsonl_file: Annotated[
        Path,
        typer.Argument(
            help="Path to a JSONL file of completions (`completion`, `response`, `chosen`, `output`, or `scm`).",
        ),
    ],
    output: Annotated[
        Optional[Path],
        typer.Option(
            "--output",
            "-o",
            metavar="FILE",
            help="Optional path to write the full JSON RLVR evaluation report.",
            rich_help_panel="Output",
        ),
    ] = None,
    target_format: Annotated[
        Literal["auto", "scm", "json"],
        typer.Option(
            "--target-format",
            help="Expected completion format: 'auto', 'scm', or 'json'.",
            rich_help_panel="Evaluation Settings",
        ),
    ] = "auto",
    workers: Annotated[
        int,
        typer.Option(
            "--workers",
            "-j",
            min=1,
            metavar="INT",
            help="Parallel worker processes for MITRE CPSA batch scoring.",
            rich_help_panel="Evaluation Settings",
        ),
    ] = 4,
    cpsa_timeout: Annotated[
        float,
        typer.Option(
            "--cpsa-timeout",
            min=0.5,
            metavar="SECONDS",
            help="Timeout in seconds for MITRE cpsa4 verification per completion.",
            rich_help_panel="Evaluation Settings",
        ),
    ] = 12.0,
    debug: Annotated[
        bool,
        typer.Option(
            "--debug/--no-debug",
            help="Enable verbose DEBUG structured logging.",
            rich_help_panel="Logging",
        ),
    ] = False,
) -> None:
    """Evaluate a JSONL file of model completions in parallel via the live MITRE CPSA reward engine."""
    resolved_jsonl = jsonl_file.expanduser().resolve()
    if not resolved_jsonl.exists() or not resolved_jsonl.is_file():
        typer.echo(f"Error: Completions JSONL file does not exist: {resolved_jsonl}", err=True)
        raise typer.Exit(code=1)

    resolved_output = output.expanduser().resolve() if output is not None else None
    configure_pipeline_logging(logging.DEBUG if debug else logging.INFO)

    from rfc_llm.rlvr.cpsa_reward_engine import (
        CPSARewardConfig,
        evaluate_completions_jsonl,
    )

    cfg = CPSARewardConfig(
        target_format=target_format,
        max_workers=workers,
        cpsa4_timeout_seconds=cpsa_timeout,
    )

    log_structured_event(
        logger,
        logging.INFO,
        "rlvr_eval_started",
        jsonl_file=resolved_jsonl.name,
        output_report=resolved_output,
        target_format=target_format,
        workers=workers,
        cpsa_timeout_s=cpsa_timeout,
    )

    t0 = time.monotonic()
    try:
        report = evaluate_completions_jsonl(
            resolved_jsonl,
            output_report_path=resolved_output,
            config=cfg,
        )
    except Exception as exc:
        logger.error("RLVR JSONL evaluation failed: %s", exc, exc_info=debug)
        typer.echo(f"Error: RLVR evaluation failed: {exc}", err=True)
        raise typer.Exit(code=1)

    elapsed_s = time.monotonic() - t0
    stats = report.get("reward_stats", {})
    rates = report.get("tier_pass_rates", {})
    cheat_counts = report.get("cheat_flag_counts", {})
    alg_counts = report.get("algebra_counts", {})
    fmt_counts = report.get("format_counts", {})

    log_structured_event(
        logger,
        logging.INFO,
        "rlvr_eval_completed",
        jsonl_file=resolved_jsonl.name,
        total_evaluated=report.get("total_evaluated", 0),
        mean_reward=stats.get("mean", 0.0),
        parse_rate=rates.get("parse_rate", 0.0),
        executable_rate=rates.get("executable_rate", 0.0),
        cpsa4_rate=rates.get("cpsa4_terminated_rate", 0.0),
        goalsat_rate=rates.get("goalsat_all_satisfied_rate", 0.0),
        cheat_rate=rates.get("cheat_rate", 0.0),
        output_report=resolved_output,
        duration_s=round(elapsed_s, 3),
    )

    bar = "=" * 72
    typer.echo(f"\n{bar}")
    typer.echo(f" RFC-LLM RLVR JSONL EVALUATION SUMMARY ({elapsed_s:.2f}s)")
    typer.echo(bar)
    typer.echo(f"  Input JSONL       : {resolved_jsonl}")
    typer.echo(f"  Total Evaluated   : {report.get('total_evaluated', 0)}")
    typer.echo(
        f"  Reward Stats      : mean={stats.get('mean', 0.0):+.4f} | "
        f"median={stats.get('median', 0.0):+.4f} | "
        f"min={stats.get('min', 0.0):+.4f} | "
        f"max={stats.get('max', 0.0):+.4f}"
    )
    typer.echo("-" * 72)
    typer.echo("  TIER PASS RATES")
    typer.echo(f"    Parse Passed    : {rates.get('parse_rate', 0.0) * 100:5.1f}%")
    typer.echo(f"    Herald Present  : {rates.get('herald_rate', 0.0) * 100:5.1f}%")
    typer.echo(f"    Roletran Exec   : {rates.get('executable_rate', 0.0) * 100:5.1f}%")
    typer.echo(f"    CPSA4 Completed : {rates.get('cpsa4_terminated_rate', 0.0) * 100:5.1f}%")
    typer.echo(f"    Shapes Realized : {rates.get('shapes_realized_rate', 0.0) * 100:5.1f}%")
    typer.echo(f"    Goalsat All Sat : {rates.get('goalsat_all_satisfied_rate', 0.0) * 100:5.1f}%")
    typer.echo(f"    Severe Cheats   : {rates.get('cheat_rate', 0.0) * 100:5.1f}%")
    if fmt_counts:
        typer.echo(f"  Formats           : {', '.join(f'{k}={v}' for k, v in sorted(fmt_counts.items()))}")
    if alg_counts:
        typer.echo(f"  Algebras          : {', '.join(f'{k}={v}' for k, v in sorted(alg_counts.items()))}")
    if cheat_counts:
        typer.echo(f"  Cheat Flag Counts : {', '.join(f'{k}={v}' for k, v in sorted(cheat_counts.items()))}")
    if resolved_output is not None:
        typer.echo(f"  JSON Report       : {resolved_output}")
    typer.echo(f"{bar}\n")
