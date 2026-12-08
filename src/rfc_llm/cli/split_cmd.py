"""Typer command for `rfc-llm split`: Multi-protocol standards book & PDF splitter."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, List, Optional

import typer

from rfc_llm.cli.resume import _resolve_portable_path
from rfc_llm.document_ingestion.pdf_and_book_splitter import split_books_directory
from rfc_llm.system_config import STAGE_DEFAULT_TIMEOUTS, SYSTEM_CONFIG

__all__ = ["split_command"]


def split_command(
    target_paths: Annotated[
        List[str],
        typer.Argument(
            help="One or more PDF, DOCX, HTML, Markdown, or long TXT standards files or directories to split."
        ),
    ],
    out: Annotated[
        Optional[str],
        typer.Option(
            "--out",
            "-o",
            metavar="DIR",
            show_default="refrences/global_standards/protocols_txt",
            help="Output directory for standalone protocol .txt files.",
        ),
    ] = None,
    workers: Annotated[
        Optional[int],
        typer.Option(
            "--workers",
            "-j",
            min=1,
            metavar="INT",
            help="Worker process count for multi-core deterministic splitting (default: all CPU cores).",
        ),
    ] = None,
    llm_split: Annotated[
        bool,
        typer.Option(
            "--llm-split",
            help="Use opt-in LLM TOC protocol splitting instead of the $0.00 deterministic splitter.",
            rich_help_panel="LLM Settings",
        ),
    ] = False,
    model: Annotated[
        Optional[str],
        typer.Option(
            "--model",
            "-m",
            metavar="MODEL",
            help="Model identifier for --llm-split (falls back to RFC_LLM_MODEL in .env).",
            rich_help_panel="LLM Settings",
        ),
    ] = None,
    max_tokens: Annotated[
        Optional[int],
        typer.Option(
            "--max-tokens",
            min=1,
            metavar="INT",
            help="Max output tokens override for --llm-split (default: model/provider default).",
            rich_help_panel="LLM Settings",
        ),
    ] = None,
    timeout: Annotated[
        Optional[int],
        typer.Option(
            "--timeout",
            min=1,
            metavar="SECONDS",
            help=f"HTTP timeout in seconds for --llm-split (default: {STAGE_DEFAULT_TIMEOUTS['split']}s).",
            rich_help_panel="LLM Settings",
        ),
    ] = None,
) -> None:
    """Convert and split PDF, DOCX, HTML, Markdown, or long TXT standards books into standalone .txt protocols."""
    targets: List[Path] = []
    for raw_t in target_paths:
        resolved = _resolve_portable_path(raw_t)
        if resolved is None:
            typer.echo(f"Error: Target path does not exist: {raw_t}", err=True)
            raise typer.Exit(code=1)
        targets.append(resolved)

    # Validate LLM model upfront ONLY when --llm-split is enabled
    active_model: Optional[str] = None
    effective_max_tokens: Optional[int] = None
    effective_timeout: Optional[int] = None
    if llm_split:
        try:
            stage_cfg = SYSTEM_CONFIG.resolve_stage_llm_config(
                "split",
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

    split_out = (
        Path(out).expanduser().resolve()
        if out is not None
        else (SYSTEM_CONFIG.PROJECT_ROOT / "refrences" / "global_standards" / "protocols_txt")
    )

    split_res = split_books_directory(
        targets=targets,
        output_dir=split_out,
        workers=workers,
        use_llm=llm_split,
        model=active_model,
        max_tokens=effective_max_tokens,
        timeout=effective_timeout,
    )

    print(f"\n{'=' * 70}")
    print("[BOOK SPLITTER] Standalone Protocol Conversion & Splitting Complete")
    print(f"{'=' * 70}")
    if llm_split:
        print(f"- Splitting Mode         : LLM ({active_model}, timeout={effective_timeout}s)")
    else:
        print("- Splitting Mode         : Deterministic ($0.00)")
    print(f"- Input Files Scanned    : {split_res['input_files_scanned']}")
    print(f"- Standalone .txt Emitted: {split_res['emitted_protocols_count']}")
    print(f"- Skipped (Non-Protocol) : {split_res['skipped_count']}")
    print(f"- Output Directory       : {split_res['output_dir']}")
    print(f"- Protocol Index CSV     : {split_res['index_csv']}")
    print(f"{'=' * 70}\n")
