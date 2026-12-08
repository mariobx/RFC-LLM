"""Typer command for `rfc-llm view`: Unified offline CPSA replay & Think viewer."""

from __future__ import annotations

import fnmatch
import sys
import time
import webbrowser
from pathlib import Path
from typing import Annotated, List, Literal, Optional

import typer

from rfc_llm.cli.resume import _is_localhost_binding
from rfc_llm.logging_config import configure_pipeline_logging
from rfc_llm.pipeline_events import GLOBAL_EVENT_BUS
from rfc_llm.visualizer.server import run_visualizer_in_background
from rfc_llm.visualizer.think_server import run_think_visualizer_in_background

__all__ = [
    "detect_viewer_mode",
    "view_command",
]


def detect_viewer_mode(targets: List[Path]) -> Literal["think", "cpsa"]:
    """Auto-detects viewer mode by checking whether any target contains `*_think*.json` or `sft_train*.jsonl`."""
    for target in targets:
        if target.is_file():
            name = target.name
            if fnmatch.fnmatch(name, "*_think*.json") or fnmatch.fnmatch(name, "sft_train*.jsonl"):
                return "think"
        elif target.is_dir():
            if any(target.glob("sft_train*.jsonl")) or any(target.glob("*_think*.json")):
                return "think"
            if next(target.rglob("*_think*.json"), None) is not None:
                return "think"
            if next(target.rglob("sft_train*.jsonl"), None) is not None:
                return "think"
    return "cpsa"


def _block_viewer(
    label: str,
    keep_alive: int,
    *,
    prompt_enter_when_tty: bool = True,
) -> None:
    """Keeps the viewer server alive according to `--keep-alive` and terminal interactivity."""
    if keep_alive < 0:
        print(f"[{label}] Press Ctrl+C to stop.")
        try:
            while True:
                time.sleep(1.0)
        except KeyboardInterrupt:
            print(f"\n[{label}] Stopped.")
    elif keep_alive > 0:
        print(f"[{label}] Keeping server active for {keep_alive}s...")
        try:
            time.sleep(keep_alive)
        except KeyboardInterrupt:
            print(f"\n[{label}] Stopped.")
    elif sys.stdin.isatty():
        if prompt_enter_when_tty:
            try:
                input(f"[{label}] Press Enter to exit (server remains live until keypress)... ")
            except (EOFError, KeyboardInterrupt):
                pass
        else:
            print(f"[{label}] Press Ctrl+C to stop.")
            try:
                while True:
                    time.sleep(1.0)
            except KeyboardInterrupt:
                print(f"\n[{label}] Stopped.")
    else:
        print(f"[{label}] Keeping server active for 60s...")
        try:
            time.sleep(60)
        except KeyboardInterrupt:
            print(f"\n[{label}] Stopped.")


def view_command(
    target_paths: Annotated[
        List[str],
        typer.Argument(
            help="One or more run/think directories, bundle directories, or metadata_index.json files."
        ),
    ],
    mode: Annotated[
        Literal["auto", "cpsa", "think"],
        typer.Option(
            "--mode",
            help=(
                "Viewer mode: 'auto' (Think Viewer if targets contain *_think*.json or sft_train*.jsonl, "
                "else CPSA offline replay), 'cpsa', or 'think'."
            ),
        ),
    ] = "auto",
    host: Annotated[
        str,
        typer.Option(
            "--host",
            metavar="HOST",
            help="Host/IP address to bind the web viewer server (pass Tailscale IP or 0.0.0.0 for remote access).",
        ),
    ] = "127.0.0.1",
    port: Annotated[
        Optional[int],
        typer.Option(
            "--port",
            min=1,
            max=65535,
            metavar="PORT",
            help="Web port for the viewer server (default: 8090 for think mode, 8080 for cpsa mode).",
        ),
    ] = None,
    csv: Annotated[
        Optional[str],
        typer.Option(
            "--csv",
            metavar="PATH",
            help="Optional path to a pipeline_runs.csv (or run directory) to attach in CPSA offline replay mode.",
        ),
    ] = None,
    keep_alive: Annotated[
        int,
        typer.Option(
            "--keep-alive",
            metavar="SECONDS",
            help="Seconds to keep the viewer server running (omit value or pass -1 to run until Ctrl+C).",
        ),
    ] = 0,
    no_open: Annotated[
        bool,
        typer.Option(
            "--no-open",
            help="Do not automatically open the viewer URL in the default web browser.",
        ),
    ] = False,
) -> None:
    """Open an interactive web viewer for existing CPSA synthesis runs or Phase 3 <think> bundles."""
    configure_pipeline_logging()

    targets: List[Path] = []
    for raw_t in target_paths:
        tp = Path(raw_t).expanduser().resolve()
        if not tp.exists():
            typer.echo(f"Error: View path does not exist: {tp}", err=True)
            raise typer.Exit(code=1)
        targets.append(tp)

    resolved_mode: Literal["think", "cpsa"] = (
        detect_viewer_mode(targets) if mode == "auto" else mode
    )

    if resolved_mode == "think":
        effective_port = port if port is not None else 8090
        server = run_think_visualizer_in_background(
            target_dirs=targets,
            host=host,
            port=effective_port,
        )
        viewer_url = server.url

        print(f"\n{'=' * 70}")
        print(f" [THINK VIEWER] Live at: {viewer_url}")
        print(f" - Mode     : think" + (" (auto-detected)" if mode == "auto" else ""))
        print(f" - Targets  : {', '.join(str(t) for t in targets)}")
        print(f"{'=' * 70}\n")

        if not no_open and _is_localhost_binding(host):
            try:
                webbrowser.open(viewer_url)
            except Exception:
                pass

        _block_viewer("THINK VIEWER", keep_alive, prompt_enter_when_tty=False)
        return

    # CPSA Offline Replay Mode
    effective_port = port if port is not None else 8080
    view_path = targets[0]
    if len(targets) > 1:
        print(
            f"[WARN] CPSA offline replay loads one run at a time; opening {view_path} "
            f"(ignoring {len(targets) - 1} extra path(s))."
        )

    overview = GLOBAL_EVENT_BUS.load_run_from_disk(view_path, is_live=False)
    if csv:
        src_csv = Path(csv).expanduser()
        if src_csv.is_dir():
            src_csv = src_csv / "pipeline_runs.csv"
        if src_csv.exists():
            GLOBAL_EVENT_BUS.set_run_directory(
                Path(overview.get("run_directory") or view_path),
                is_live=False,
                csv_path=src_csv,
            )

    server = run_visualizer_in_background(host=host, port=effective_port)
    monitor_url = f"http://{host}:{server.port}"

    print(f"\n{'=' * 70}")
    print(f" [OFFLINE REPLAY MONITOR] Active at: {monitor_url}")
    print(f" - Mode            : cpsa" + (" (auto-detected)" if mode == "auto" else ""))
    print(f" - Run Directory   : {overview.get('run_directory')}")
    print(f" - Run Metrics CSV : {GLOBAL_EVENT_BUS.get_csv_path()}")
    print(f" - Accepted Tabs   : {len(overview.get('accepted_tabs', []))}")
    print(f" - Filtered / Skips: {overview.get('filtered_total', 0)}")
    print(f"{'=' * 70}\n")

    if not no_open and _is_localhost_binding(host):
        try:
            webbrowser.open(monitor_url)
        except Exception:
            pass

    _block_viewer("OFFLINE REPLAY MONITOR", keep_alive, prompt_enter_when_tty=True)
