"""Command-line interface for Phase 3 Hindsight Reasoning (<think>) Synthesis & Viewer."""

import argparse
import re
import sys
import time
from pathlib import Path
from typing import List, Optional

from src.generate_think.dspy_think_synthesizer import (
    get_last_failed_jobs,
    get_think_cost_summary,
    process_targets,
)
from src.logging_config import configure_pipeline_logging
from src.system_config import SYSTEM_CONFIG
from src.visualizer.think_server import run_think_visualizer_in_background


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


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "RFC-LLM Phase 3 (<think> Synthesizer & Viewer): Generates <protocol>_think.json alongside "
            "<protocol>_trajectory.json, optionally exports self-contained per-protocol directories via "
            "--bundle-dir, and serves a dedicated monochrome Think Viewer UI."
        ),
    )
    parser.add_argument(
        "target_paths",
        nargs="*",
        type=str,
        help=(
            "One or more paths to timestamped run directories (e.g. output/run_2026-10-19_19-17-33), "
            "metadata_index.json files, RFC directories, or <protocol>_trajectory.json files."
        ),
    )
    parser.add_argument(
        "--view",
        nargs="+",
        type=str,
        default=None,
        metavar="DIR",
        help=(
            "Read-only Think Viewer mode: serve the monochrome <think> UI for one or more "
            "bundle/run directories without running synthesis."
        ),
    )
    parser.add_argument(
        "--model",
        "-m",
        type=str,
        default=None,
        help=(
            "Provider-agnostic model identifier (e.g. 'nous/anthropic/claude-haiku-5.5', "
            "'nous/deepseek/deepseek-v4.1-flash-1017', 'strata/unsloth-iq4_xs', 'ollama/qwq:32b'). "
            "Defaults to `model:` in prompts/07_think_token_synthesizer.md (or 09_think_token_synthesizer_json.md "
            "when --target-format json is set)."
        ),
    )
    parser.add_argument(
        "--target-format",
        choices=["scm", "json"],
        default="scm",
        help=(
            "Target completion format for <think> synthesis and SFT/DPO datasets: "
            "'scm' (default, raw MITRE CPSA Scheme .scm) or 'json' (RFC-LLM CPSAProtocolSpecification "
            "Pydantic JSON IR using final_ast / rejected_ast)."
        ),
    )
    parser.add_argument(
        "--json-system-prompt",
        choices=["compact", "schema", "stage2"],
        default="compact",
        help=(
            "System prompt style for --target-format json SFT/DPO rows: 'compact' (default, ~250-token "
            "field summary preserving 32K context headroom), 'schema' (embeds deduplicated CPSAProtocolSpecification "
            "JSON schema via $defs.CPSATerm), or 'stage2' (full 03_protocol_extraction.md + deduplicated schema)."
        ),
    )
    parser.add_argument(
        "--workers",
        "-j",
        type=int,
        default=None,
        help="Parallel synthesis worker threads (default: 4 for llm/auto, 1 for deterministic).",
    )
    parser.add_argument(
        "--max-rounds",
        type=int,
        default=3,
        help=(
            "Maximum queue-drain retry waves for failed protocols (default: 3). Succeeded protocols "
            "leave the queue immediately; failed ones re-queue automatically at reduced concurrency."
        ),
    )
    parser.add_argument(
        "--mode",
        choices=["auto", "llm", "deterministic"],
        default="auto",
        help=(
            "Synthesis mode: 'auto' (DSPy/LLM hindsight rationalization with deterministic fallback), "
            "'llm' (strict DSPy/LLM hindsight rationalization, no fallback), or 'deterministic' "
            "(100%% programmatic AST + compiler trajectory rendering with zero LLM calls)."
        ),
    )
    parser.add_argument(
        "--min-tier",
        choices=["GOLD", "SILVER", "BRONZE", "REJECTED"],
        default="BRONZE",
        help="Minimum verification quality tier to synthesize <think> tokens for (default: BRONZE).",
    )
    parser.add_argument(
        "--bundle-dir",
        type=str,
        default=None,
        metavar="DIR",
        help=(
            "Export a self-contained dataset directory where each protocol gets its own folder "
            "containing EVERY artifact (.scm, *_shapes.xhtml, .xhtml, _trajectory.json, _think.json, "
            "slices, logs, Makefile) plus top-level MANIFEST.csv, sft_train.jsonl, and dpo_pairs.jsonl."
        ),
    )
    parser.add_argument(
        "--output-name",
        "-o",
        type=str,
        default=None,
        metavar="NAME",
        help=(
            "Named output directory under output/ (e.g. 'deepseek_deepseek-v4-pro_think' or "
            "'deepseek/deepseek-v4-pro' -> output/deepseek_deepseek-v4-pro). Exports a "
            "self-contained bundle directory without mutating target_paths. If combined with "
            "--bundle-dir DIR, writes to DIR/<NAME>."
        ),
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Regenerate <protocol>_think.json even when a valid one already exists (default: skip-existing).",
    )
    parser.add_argument(
        "--no-dedup",
        action="store_true",
        help="Disable cross-run deduplication by canonical protocol ID.",
    )
    parser.add_argument(
        "--no-jsonl",
        action="store_true",
        help="Do not export consolidated sft_train.jsonl and dpo_pairs.jsonl.",
    )
    vis_group = parser.add_mutually_exclusive_group()
    vis_group.add_argument(
        "--visualize",
        dest="visualize",
        action="store_true",
        default=True,
        help="Launch the live monochrome Think Viewer web UI during synthesis (default: enabled).",
    )
    vis_group.add_argument(
        "--no-visualize",
        dest="visualize",
        action="store_false",
        help="Disable the live web UI during synthesis.",
    )
    parser.add_argument(
        "--host",
        type=str,
        default="127.0.0.1",
        help="Host interface for the Think Viewer web server (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8090,
        help="Port for the Think Viewer web server (default: 8090).",
    )
    parser.add_argument(
        "--keep-alive",
        nargs="?",
        const=-1,
        default=0,
        type=int,
        metavar="SECONDS",
        help="Keep the Think Viewer running after synthesis finishes (omit value to stay alive until Ctrl+C).",
    )

    args = parser.parse_args()
    configure_pipeline_logging()

    # Read-only viewer mode (`./rfc-think --view <dir>`)
    if args.view:
        view_paths: List[Path] = []
        for raw_v in args.view:
            vp = Path(raw_v).resolve()
            if not vp.exists():
                print(f"Error: View path does not exist: {vp}", file=sys.stderr)
                sys.exit(1)
            view_paths.append(vp)

        server = run_think_visualizer_in_background(
            target_dirs=view_paths,
            host=args.host,
            port=args.port,
        )
        _serve_forever(server.url, keep_alive_seconds=-1)
        return

    if not args.target_paths:
        parser.error("Provide one or more target_paths for synthesis, or use --view <DIR> to browse existing outputs.")

    targets: List[Path] = []
    for raw_t in args.target_paths:
        t = Path(raw_t).resolve()
        if not t.exists():
            print(f"Error: Target path does not exist: {t}", file=sys.stderr)
            sys.exit(1)
        targets.append(t)

    try:
        bundle_dir = resolve_output_bundle_dir(args.bundle_dir, args.output_name)
    except ValueError as exc:
        parser.error(str(exc))
    default_model = (
        SYSTEM_CONFIG.DEFAULT_THINK_JSON_MODEL
        if args.target_format == "json"
        else SYSTEM_CONFIG.DEFAULT_THINK_MODEL
    )
    active_model = args.model or default_model
    effective_workers = args.workers if args.workers is not None else (1 if args.mode == "deterministic" else 4)

    print(f"\n{'=' * 70}")
    print(" RFC-LLM PHASE 3: HINDSIGHT REASONING (<think>) SYNTHESIZER")
    print(f"{'=' * 70}")
    print(f"- Target(s)   : {', '.join(str(t) for t in targets)}")
    if bundle_dir:
        print(f"- Bundle Dir  : {bundle_dir}")
    print(f"- Target Fmt  : {args.target_format}" + (f" (system_prompt={args.json_system_prompt})" if args.target_format == "json" else ""))
    print(f"- Mode        : {args.mode}")
    if args.mode != "deterministic":
        print(f"- Model       : {active_model}")
    print(f"- Workers     : {effective_workers}")
    print(f"- Max Rounds  : {max(1, int(args.max_rounds))}")
    print(f"- Min Tier    : {args.min_tier}")
    print(f"- Resume Mode : {'overwrite' if args.overwrite else 'skip-existing'}")
    print(f"- Deduplicate : {not args.no_dedup}")

    think_server = None
    if args.visualize:
        watch_dirs = [bundle_dir] if bundle_dir else targets
        think_server = run_think_visualizer_in_background(
            target_dirs=watch_dirs,
            host=args.host,
            port=args.port,
            title_label=bundle_dir.name if bundle_dir else None,
        )
        print(f"- Think UI    : {think_server.url}")
    print(f"{'=' * 70}\n")

    t0 = time.monotonic()
    generated_files = process_targets(
        target_paths=targets,
        model=active_model,
        mode=args.mode,
        min_tier=args.min_tier,
        export_jsonl=not args.no_jsonl,
        overwrite=args.overwrite,
        deduplicate=not args.no_dedup,
        bundle_dir=bundle_dir,
        on_event=think_server.publish_event if think_server else None,
        workers=effective_workers,
        max_rounds=max(1, int(args.max_rounds)),
        target_format=args.target_format,
        json_system_prompt_mode=args.json_system_prompt,
    )
    elapsed = time.monotonic() - t0
    cost_summary = get_think_cost_summary()
    failed_jobs = get_last_failed_jobs()

    print(f"\n{'=' * 70}")
    print(f" PHASE 3 COMPLETE: {len(generated_files)} <protocol>_think.json artifact(s) in {elapsed:.1f}s")
    print(f"{'=' * 70}")
    for path in generated_files:
        print(f"  -> {path}")
    if bundle_dir:
        print(f"\n  Bundle Manifest : {bundle_dir / 'MANIFEST.csv'}")
        print(f"  Job Status      : {bundle_dir / 'job_status.json'}")
        print(f"  Failed Ledger   : {bundle_dir / 'failed_jobs.json'}")
        if not args.no_jsonl:
            print(f"  SFT Dataset     : {bundle_dir / 'sft_train.jsonl'}")
            if (bundle_dir / "dpo_pairs.jsonl").exists():
                print(f"  DPO Pairs       : {bundle_dir / 'dpo_pairs.jsonl'}")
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
        print(f"  - Prompt Tokens     : {cost_summary['prompt_tokens']:,} (cached: {cost_summary['cached_tokens']:,})")
        print(f"  - Completion Tokens : {cost_summary['completion_tokens']:,}")
        print(f"  - Total Tokens      : {cost_summary['total_tokens']:,}")
        print(f"  - Total USD Cost    : ${cost_summary['cost_usd']:.5f}")
    print(f"{'=' * 70}\n")

    if think_server:
        if args.keep_alive != 0:
            _serve_forever(think_server.url, keep_alive_seconds=args.keep_alive)
        elif sys.stdin.isatty():
            print(f"[THINK VIEWER] View synthesized <think> traces at: {think_server.url}")
            try:
                input("[THINK VIEWER] Press Enter to exit (server remains live until keypress)... ")
            except (EOFError, KeyboardInterrupt):
                pass


if __name__ == "__main__":
    main()
