"""Comprehensive CLI, option-threading, resume, viewer, and public-surface tests for `rfc-llm`.

Exercises the unified Typer CLI (`cpsa`, `think`, `split`, `view`) deterministically via
`typer.testing.CliRunner` with all external LLM calls, MITRE CPSA subprocesses, book splitters,
browser launches, and HTTP servers mocked out.
"""

from __future__ import annotations

import csv
import importlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import MagicMock

import pytest
import typer.rich_utils as typer_rich_utils
from typer.testing import CliRunner

from rfc_llm.cli import cpsa_cmd, resume as resume_mod, split_cmd, think_cmd, view_cmd
from rfc_llm.cli.app import app
from rfc_llm.cli.resume import (
    CpsaRunOptions,
    _build_resume_command_string,
    apply_manifest_cli_args,
)
from rfc_llm.cli.think_cmd import resolve_output_bundle_dir
from rfc_llm.cli.view_cmd import detect_viewer_mode
from rfc_llm.main_pipeline_orchestrator import PipelineExecutionSummary
from rfc_llm.system_config import STAGE_DEFAULT_TIMEOUTS, SYSTEM_CONFIG

SRC_PKG_ROOT = Path(__file__).resolve().parent.parent / "src" / "rfc_llm"


# ---------------------------------------------------------------------------
# Hermetic fixtures & stub factories
# ---------------------------------------------------------------------------


@pytest.fixture
def cli_runner(monkeypatch: pytest.MonkeyPatch) -> CliRunner:
    """Returns a wide, ANSI-free CliRunner so Typer/Rich help text never wraps mid-flag."""
    monkeypatch.delenv("TERM", raising=False)
    monkeypatch.setattr(typer_rich_utils, "MAX_WIDTH", 220)
    monkeypatch.setattr(typer_rich_utils, "COLOR_SYSTEM", None)
    monkeypatch.setattr(typer_rich_utils, "FORCE_TERMINAL", False)
    return CliRunner(env={"COLUMNS": "220", "TERMINAL_WIDTH": "220", "NO_COLOR": "1"})


@pytest.fixture(autouse=True)
def _hermetic_cli_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolates output dir, clears RFC_LLM_MODEL (both env and singleton), and blocks browser open."""
    isolated_out = tmp_path / "output"
    isolated_out.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(SYSTEM_CONFIG, "DEFAULT_OUTPUT_DIR", isolated_out)
    monkeypatch.delenv("RFC_LLM_MODEL", raising=False)
    monkeypatch.setattr(SYSTEM_CONFIG, "RFC_LLM_MODEL", None)
    monkeypatch.setattr(cpsa_cmd.webbrowser, "open", lambda *a, **kw: True)
    monkeypatch.setattr(view_cmd.webbrowser, "open", lambda *a, **kw: True)
    return isolated_out


def _make_verified_summary(rfc_file_path: Path) -> PipelineExecutionSummary:
    return PipelineExecutionSummary(
        rfc_id=rfc_file_path.stem.upper(),
        protocol_name=f"proto_{rfc_file_path.stem.lower()}",
        is_eligible=True,
        roletran_passed=True,
        build_successful=True,
        quality_tier="GOLD",
    )


@pytest.fixture
def cpsa_stubs(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Mocks CPSA pipeline execution, toolchain check, visualizer, event bus, cost tracker, and sleep."""
    pipeline_calls: List[Dict[str, Any]] = []
    visualizer_calls: List[Dict[str, Any]] = []
    sleep_calls: List[float] = []

    def _fake_pipeline(**kwargs: Any) -> PipelineExecutionSummary:
        pipeline_calls.append(dict(kwargs))
        return _make_verified_summary(Path(kwargs["rfc_file_path"]))

    def _fake_visualizer(host: str = "127.0.0.1", port: int = 8080) -> SimpleNamespace:
        visualizer_calls.append({"host": host, "port": port})
        return SimpleNamespace(host=host, port=port)

    fake_bus = MagicMock()
    fake_bus.load_run_from_disk.return_value = {"batch_cost_telemetry": None}

    fake_tracker = MagicMock()
    empty_cost = {
        "roles": {},
        "total_cost_usd": 0.0,
        "total_calls": 0,
        "total_tokens": 0,
    }
    fake_tracker.get_current_rfc_summary.return_value = empty_cost
    fake_tracker.get_batch_summary.return_value = empty_cost

    monkeypatch.setattr(type(SYSTEM_CONFIG), "verify_cpsa_toolchain", lambda self: [])
    monkeypatch.setattr(cpsa_cmd, "run_rfc_translation_pipeline", _fake_pipeline)
    monkeypatch.setattr(cpsa_cmd, "run_visualizer_in_background", _fake_visualizer)
    monkeypatch.setattr(cpsa_cmd, "GLOBAL_EVENT_BUS", fake_bus)
    monkeypatch.setattr(cpsa_cmd, "GLOBAL_COST_TRACKER", fake_tracker)
    monkeypatch.setattr(cpsa_cmd.time, "sleep", lambda sec: sleep_calls.append(sec))

    return SimpleNamespace(
        pipeline_calls=pipeline_calls,
        visualizer_calls=visualizer_calls,
        sleep_calls=sleep_calls,
        event_bus=fake_bus,
        cost_tracker=fake_tracker,
    )


@pytest.fixture
def think_stubs(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Mocks Phase 3 think synthesis, viewer server, blocking loop, and cost/failure ledgers."""
    process_calls: List[Dict[str, Any]] = []
    viewer_calls: List[Dict[str, Any]] = []
    serve_calls: List[Dict[str, Any]] = []

    def _fake_process_targets(**kwargs: Any) -> List[Path]:
        process_calls.append(dict(kwargs))
        return []

    def _fake_think_viewer(**kwargs: Any) -> SimpleNamespace:
        viewer_calls.append(dict(kwargs))
        host = kwargs.get("host", "127.0.0.1")
        port = kwargs.get("port", 8090)
        return SimpleNamespace(url=f"http://{host}:{port}", publish_event=MagicMock())

    def _fake_serve_forever(url: str, keep_alive_seconds: int = -1) -> None:
        serve_calls.append({"url": url, "keep_alive_seconds": keep_alive_seconds})

    monkeypatch.setattr(think_cmd, "configure_pipeline_logging", lambda *a, **kw: None)
    monkeypatch.setattr(think_cmd, "process_targets", _fake_process_targets)
    monkeypatch.setattr(think_cmd, "run_think_visualizer_in_background", _fake_think_viewer)
    monkeypatch.setattr(think_cmd, "_serve_forever", _fake_serve_forever)
    monkeypatch.setattr(
        think_cmd,
        "get_think_cost_summary",
        lambda: {
            "model": "",
            "calls": 0,
            "prompt_tokens": 0,
            "cached_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "cost_usd": 0.0,
        },
    )
    monkeypatch.setattr(think_cmd, "get_last_failed_jobs", lambda: [])

    return SimpleNamespace(
        process_calls=process_calls,
        viewer_calls=viewer_calls,
        serve_calls=serve_calls,
    )


@pytest.fixture
def split_stubs(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Mocks `split_books_directory` and records forwarded arguments."""
    calls: List[Dict[str, Any]] = []

    def _fake_split(**kwargs: Any) -> Dict[str, Any]:
        calls.append(dict(kwargs))
        out_dir = Path(kwargs["output_dir"])
        return {
            "input_files_scanned": len(kwargs["targets"]),
            "emitted_protocols_count": 2,
            "skipped_count": 0,
            "output_dir": str(out_dir),
            "index_csv": str(out_dir / "protocols_index.csv"),
            "emitted_files": [],
        }

    monkeypatch.setattr(split_cmd, "split_books_directory", _fake_split)
    return SimpleNamespace(calls=calls)


@pytest.fixture
def view_stubs(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Mocks both Think and CPSA visualizer servers, event bus, and blocking loop."""
    think_calls: List[Dict[str, Any]] = []
    cpsa_calls: List[Dict[str, Any]] = []
    block_calls: List[Dict[str, Any]] = []

    def _fake_think_viewer(**kwargs: Any) -> SimpleNamespace:
        think_calls.append(dict(kwargs))
        host = kwargs.get("host", "127.0.0.1")
        port = kwargs.get("port", 8090)
        return SimpleNamespace(url=f"http://{host}:{port}")

    def _fake_cpsa_viewer(host: str = "127.0.0.1", port: int = 8080) -> SimpleNamespace:
        cpsa_calls.append({"host": host, "port": port})
        return SimpleNamespace(host=host, port=port)

    def _fake_block(label: str, keep_alive: int, *, prompt_enter_when_tty: bool = True) -> None:
        block_calls.append(
            {
                "label": label,
                "keep_alive": keep_alive,
                "prompt_enter_when_tty": prompt_enter_when_tty,
            }
        )

    fake_bus = MagicMock()
    fake_bus.load_run_from_disk.side_effect = lambda p, is_live=False: {
        "run_directory": str(p),
        "accepted_tabs": [],
        "filtered_total": 0,
    }
    fake_bus.get_csv_path.return_value = "/tmp/pipeline_runs.csv"

    monkeypatch.setattr(view_cmd, "configure_pipeline_logging", lambda *a, **kw: None)
    monkeypatch.setattr(view_cmd, "run_think_visualizer_in_background", _fake_think_viewer)
    monkeypatch.setattr(view_cmd, "run_visualizer_in_background", _fake_cpsa_viewer)
    monkeypatch.setattr(view_cmd, "_block_viewer", _fake_block)
    monkeypatch.setattr(view_cmd, "GLOBAL_EVENT_BUS", fake_bus)

    return SimpleNamespace(
        think_calls=think_calls,
        cpsa_calls=cpsa_calls,
        block_calls=block_calls,
        event_bus=fake_bus,
    )


# ---------------------------------------------------------------------------
# 1. Root & Subcommand CLI Help + Installed Entrypoint
# ---------------------------------------------------------------------------


class TestCliHelpAndEntrypoint:
    @pytest.mark.parametrize("help_flag", ["--help", "-h"])
    def test_root_help_lists_all_subcommands(self, cli_runner: CliRunner, help_flag: str) -> None:
        res = cli_runner.invoke(app, [help_flag])
        assert res.exit_code == 0, res.output
        for subcmd in ("cpsa", "think", "split", "view"):
            assert subcmd in res.output

    @pytest.mark.parametrize("help_flag", ["--help", "-h"])
    def test_cpsa_help_panels_and_flags(self, cli_runner: CliRunner, help_flag: str) -> None:
        res = cli_runner.invoke(app, ["cpsa", help_flag])
        assert res.exit_code == 0, res.output
        expected_panels = [
            "Run & Resume",
            "Global LLM Settings",
            "Stage LLM Overrides",
            "MITRE CPSA Binaries",
            "Batch & CSV Filtering",
            "Live Visualizer",
        ]
        for panel in expected_panels:
            assert panel in res.output

        expected_flags = [
            "--resume",
            "-r",
            "--output-dir",
            "--rfc-style",
            "--refresh-rfc-style",
            "--model",
            "--max-tokens",
            "--timeout",
            "--router-model",
            "--router-max-tokens",
            "--router-timeout",
            "--distill-model",
            "--distill-max-tokens",
            "--distill-timeout",
            "--extract-model",
            "--extraction-model",
            "--extract-max-tokens",
            "--extraction-max-tokens",
            "--extract-timeout",
            "--extraction-timeout",
            "--query-model",
            "--query-max-tokens",
            "--query-timeout",
            "--repair-model",
            "--repair-max-tokens",
            "--repair-timeout",
            "--cpsa-timeout",
            "--roletran-timeout",
            "--limit",
            "--target-eligible",
            "--pattern",
            "--skip-completed",
            "--retry-failed",
            "--random",
            "--tier0-eligible-only",
            "--csv",
            "--keep-ineligible",
            "--reset-eligible",
            "--visualize",
            "--no-visualize",
            "--keep-alive",
            "--host",
            "--port",
        ]
        for flag in expected_flags:
            assert flag in res.output

    @pytest.mark.parametrize("help_flag", ["--help", "-h"])
    def test_think_help_panels_and_flags(self, cli_runner: CliRunner, help_flag: str) -> None:
        res = cli_runner.invoke(app, ["think", help_flag])
        assert res.exit_code == 0, res.output
        for panel in ("LLM Settings", "Format & Output", "Execution", "Live Viewer"):
            assert panel in res.output
        for flag in (
            "--model",
            "--max-tokens",
            "--timeout",
            "--mode",
            "--target-format",
            "--json-system-prompt",
            "--min-tier",
            "--bundle-dir",
            "--output-name",
            "--overwrite",
            "--no-dedup",
            "--no-jsonl",
            "--workers",
            "--max-rounds",
            "--visualize",
            "--no-visualize",
            "--host",
            "--port",
            "--keep-alive",
        ):
            assert flag in res.output

    @pytest.mark.parametrize("help_flag", ["--help", "-h"])
    def test_split_help_panels_and_flags(self, cli_runner: CliRunner, help_flag: str) -> None:
        res = cli_runner.invoke(app, ["split", help_flag])
        assert res.exit_code == 0, res.output
        assert "LLM Settings" in res.output
        for flag in ("--out", "-o", "--workers", "-j", "--llm-split", "--model", "--max-tokens", "--timeout"):
            assert flag in res.output

    @pytest.mark.parametrize("help_flag", ["--help", "-h"])
    def test_view_help_flags(self, cli_runner: CliRunner, help_flag: str) -> None:
        res = cli_runner.invoke(app, ["view", help_flag])
        assert res.exit_code == 0, res.output
        for flag in ("--mode", "--host", "--port", "--csv", "--keep-alive", "--no-open"):
            assert flag in res.output

    def test_installed_console_script_entrypoint_smoke(self) -> None:
        entrypoint = Path(sys.executable).parent / "rfc-llm"
        assert entrypoint.exists(), f"Installed console script missing at {entrypoint}"
        proc = subprocess.run(
            [str(entrypoint), "--help"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        for subcmd in ("cpsa", "think", "split", "view"):
            assert subcmd in proc.stdout


# ---------------------------------------------------------------------------
# 2. `rfc-llm cpsa` Option Threading, Precedence, Keep-Alive & Resume
# ---------------------------------------------------------------------------


class TestCpsaCommand:
    def test_missing_model_fails_fast_without_running_pipeline(
        self, cli_runner: CliRunner, cpsa_stubs: SimpleNamespace, tmp_path: Path
    ) -> None:
        rfc = tmp_path / "rfc5246.txt"
        rfc.write_text("TLS 1.2 specification\n", encoding="utf-8")

        res = cli_runner.invoke(app, ["cpsa", str(rfc), "--no-visualize"])
        assert res.exit_code == 2
        assert "--model" in res.output
        assert "RFC_LLM_MODEL" in res.output
        assert cpsa_stubs.pipeline_calls == []

    def test_partial_stage_models_missing_distill_with_rfc_style_fails_fast(
        self, cli_runner: CliRunner, cpsa_stubs: SimpleNamespace, tmp_path: Path
    ) -> None:
        rfc = tmp_path / "rfc5246.txt"
        rfc.write_text("TLS 1.2 specification\n", encoding="utf-8")

        res = cli_runner.invoke(
            app,
            [
                "cpsa",
                str(rfc),
                "--rfc-style",
                "--router-model",
                "m/router",
                "--extract-model",
                "m/extract",
                "--query-model",
                "m/query",
                "--repair-model",
                "m/repair",
                "--no-visualize",
            ],
        )
        assert res.exit_code == 2
        assert "distill" in res.output
        assert "--distill-model" in res.output
        assert cpsa_stubs.pipeline_calls == []

    def test_partial_stage_models_without_rfc_style_succeeds(
        self, cli_runner: CliRunner, cpsa_stubs: SimpleNamespace, tmp_path: Path
    ) -> None:
        rfc = tmp_path / "rfc5246.txt"
        rfc.write_text("TLS 1.2 specification\n", encoding="utf-8")

        res = cli_runner.invoke(
            app,
            [
                "cpsa",
                str(rfc),
                "--router-model",
                "m/router",
                "--extract-model",
                "m/extract",
                "--query-model",
                "m/query",
                "--repair-model",
                "m/repair",
                "--no-visualize",
            ],
        )
        assert res.exit_code == 0, res.output
        assert len(cpsa_stubs.pipeline_calls) == 1
        call = cpsa_stubs.pipeline_calls[0]
        assert call["router_model"] == "m/router"
        assert call["extraction_model"] == "m/extract"
        assert call["query_model"] == "m/query"
        assert call["repair_model"] == "m/repair"
        assert call["distill_model"] is None
        assert call["distill_max_tokens"] is None
        assert call["distill_timeout"] is None

    def test_global_model_defaults_keep_max_tokens_none_and_binary_timeouts_15(
        self, cli_runner: CliRunner, cpsa_stubs: SimpleNamespace, tmp_path: Path
    ) -> None:
        rfc = tmp_path / "rfc8446.txt"
        rfc.write_text("TLS 1.3 specification\n", encoding="utf-8")

        res = cli_runner.invoke(
            app,
            ["cpsa", str(rfc), "--model", "gemini/gemini-2.5-pro", "--no-visualize"],
        )
        assert res.exit_code == 0, res.output
        assert len(cpsa_stubs.pipeline_calls) == 1
        call = cpsa_stubs.pipeline_calls[0]

        assert call["router_model"] == "gemini/gemini-2.5-pro"
        assert call["extraction_model"] == "gemini/gemini-2.5-pro"
        assert call["query_model"] == "gemini/gemini-2.5-pro"
        assert call["repair_model"] == "gemini/gemini-2.5-pro"
        assert call["distill_model"] is None

        # Omitting --max-tokens leaves every stage max_tokens=None (provider default)
        assert call["router_max_tokens"] is None
        assert call["extraction_max_tokens"] is None
        assert call["query_max_tokens"] is None
        assert call["repair_max_tokens"] is None
        assert call["distill_max_tokens"] is None

        # Per-stage default HTTP timeouts and MITRE binary timeouts (15s each)
        assert call["router_timeout"] == STAGE_DEFAULT_TIMEOUTS["router"]
        assert call["extraction_timeout"] == STAGE_DEFAULT_TIMEOUTS["extract"]
        assert call["query_timeout"] == STAGE_DEFAULT_TIMEOUTS["query"]
        assert call["repair_timeout"] == STAGE_DEFAULT_TIMEOUTS["repair"]
        assert call["cpsa_timeout"] == 15
        assert call["roletran_timeout"] == 15

    def test_global_max_tokens_and_timeout_thread_to_all_stages(
        self, cli_runner: CliRunner, cpsa_stubs: SimpleNamespace, tmp_path: Path
    ) -> None:
        rfc = tmp_path / "rfc8446.txt"
        rfc.write_text("TLS 1.3 specification\n", encoding="utf-8")

        res = cli_runner.invoke(
            app,
            [
                "cpsa",
                str(rfc),
                "--model",
                "openai/gpt-4o",
                "--max-tokens",
                "4096",
                "--timeout",
                "1234",
                "--rfc-style",
                "--no-visualize",
            ],
        )
        assert res.exit_code == 0, res.output
        call = cpsa_stubs.pipeline_calls[0]
        for key in (
            "router_max_tokens",
            "distill_max_tokens",
            "extraction_max_tokens",
            "query_max_tokens",
            "repair_max_tokens",
        ):
            assert call[key] == 4096
        for key in (
            "router_timeout",
            "distill_timeout",
            "extraction_timeout",
            "query_timeout",
            "repair_timeout",
        ):
            assert call[key] == 1234
        assert call["distill_model"] == "openai/gpt-4o"
        assert call["rfc_style"] is True
        assert call["cpsa_timeout"] == 15
        assert call["roletran_timeout"] == 15

    def test_env_rfc_llm_model_fallback_used_when_cli_model_omitted(
        self,
        cli_runner: CliRunner,
        cpsa_stubs: SimpleNamespace,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("RFC_LLM_MODEL", "ollama/qwen2.5:14b")
        rfc = tmp_path / "rfc4253.txt"
        rfc.write_text("SSH Transport Layer Protocol\n", encoding="utf-8")

        res = cli_runner.invoke(app, ["cpsa", str(rfc), "--no-visualize"])
        assert res.exit_code == 0, res.output
        call = cpsa_stubs.pipeline_calls[0]
        assert call["router_model"] == "ollama/qwen2.5:14b"
        assert call["extraction_model"] == "ollama/qwen2.5:14b"
        assert call["query_model"] == "ollama/qwen2.5:14b"
        assert call["repair_model"] == "ollama/qwen2.5:14b"

    def test_every_per_stage_flag_trio_and_binary_timeouts_override_globals(
        self, cli_runner: CliRunner, cpsa_stubs: SimpleNamespace, tmp_path: Path
    ) -> None:
        rfc = tmp_path / "rfc5246.txt"
        rfc.write_text("TLS 1.2 specification\n", encoding="utf-8")

        res = cli_runner.invoke(
            app,
            [
                "cpsa",
                str(rfc),
                "--rfc-style",
                "--refresh-rfc-style",
                "--model",
                "global/fallback",
                "--max-tokens",
                "999",
                "--timeout",
                "999",
                "--router-model",
                "m/router",
                "--router-max-tokens",
                "1001",
                "--router-timeout",
                "101",
                "--distill-model",
                "m/distill",
                "--distill-max-tokens",
                "2002",
                "--distill-timeout",
                "202",
                "--extract-model",
                "m/extract",
                "--extract-max-tokens",
                "3003",
                "--extract-timeout",
                "303",
                "--query-model",
                "m/query",
                "--query-max-tokens",
                "4004",
                "--query-timeout",
                "404",
                "--repair-model",
                "m/repair",
                "--repair-max-tokens",
                "5005",
                "--repair-timeout",
                "505",
                "--cpsa-timeout",
                "42",
                "--roletran-timeout",
                "27",
                "--no-visualize",
            ],
        )
        assert res.exit_code == 0, res.output
        assert len(cpsa_stubs.pipeline_calls) == 1
        call = cpsa_stubs.pipeline_calls[0]

        assert call["router_model"] == "m/router"
        assert call["router_max_tokens"] == 1001
        assert call["router_timeout"] == 101

        assert call["distill_model"] == "m/distill"
        assert call["distill_max_tokens"] == 2002
        assert call["distill_timeout"] == 202

        assert call["extraction_model"] == "m/extract"
        assert call["extraction_max_tokens"] == 3003
        assert call["extraction_timeout"] == 303

        assert call["query_model"] == "m/query"
        assert call["query_max_tokens"] == 4004
        assert call["query_timeout"] == 404

        assert call["repair_model"] == "m/repair"
        assert call["repair_max_tokens"] == 5005
        assert call["repair_timeout"] == 505

        assert call["cpsa_timeout"] == 42
        assert call["roletran_timeout"] == 27
        assert call["rfc_style"] is True
        assert call["refresh_rfc_style"] is True

    def test_extraction_flag_aliases_thread_accurately(
        self, cli_runner: CliRunner, cpsa_stubs: SimpleNamespace, tmp_path: Path
    ) -> None:
        rfc = tmp_path / "rfc5246.txt"
        rfc.write_text("TLS 1.2 specification\n", encoding="utf-8")

        res = cli_runner.invoke(
            app,
            [
                "cpsa",
                str(rfc),
                "--model",
                "m/base",
                "--extraction-model",
                "m/extract-alias",
                "--extraction-max-tokens",
                "7777",
                "--extraction-timeout",
                "777",
                "--no-visualize",
            ],
        )
        assert res.exit_code == 0, res.output
        call = cpsa_stubs.pipeline_calls[0]
        assert call["extraction_model"] == "m/extract-alias"
        assert call["extraction_max_tokens"] == 7777
        assert call["extraction_timeout"] == 777
        assert call["router_model"] == "m/base"

    def test_keep_alive_omitted_and_explicit_45(
        self, cli_runner: CliRunner, cpsa_stubs: SimpleNamespace, tmp_path: Path
    ) -> None:
        rfc = tmp_path / "rfc5246.txt"
        rfc.write_text("TLS 1.2 specification\n", encoding="utf-8")

        out_omitted = tmp_path / "out_omitted"
        res_omitted = cli_runner.invoke(
            app,
            ["cpsa", str(rfc), "--model", "m/base", "-o", str(out_omitted)],
        )
        assert res_omitted.exit_code == 0, res_omitted.output
        run_dirs = sorted(out_omitted.glob("run_*"))
        assert len(run_dirs) == 1
        manifest = json.loads((run_dirs[0] / "run_manifest.json").read_text(encoding="utf-8"))
        assert manifest["cli_args"]["keep_alive"] == 0
        assert cpsa_stubs.sleep_calls == []

        out_explicit = tmp_path / "out_explicit"
        res_explicit = cli_runner.invoke(
            app,
            ["cpsa", str(rfc), "--model", "m/base", "-o", str(out_explicit), "--keep-alive", "45"],
        )
        assert res_explicit.exit_code == 0, res_explicit.output
        run_dirs_exp = sorted(out_explicit.glob("run_*"))
        assert len(run_dirs_exp) == 1
        manifest_exp = json.loads((run_dirs_exp[0] / "run_manifest.json").read_text(encoding="utf-8"))
        assert manifest_exp["cli_args"]["keep_alive"] == 45
        assert cpsa_stubs.sleep_calls == [45]

    def test_cpsa_bare_keep_alive_resolves_to_minus_one(
        self,
        cli_runner: CliRunner,
        cpsa_stubs: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        rfc = tmp_path / "rfc5246.txt"
        rfc.write_text("TLS 1.2 specification\n", encoding="utf-8")
        out_bare = tmp_path / "out_bare"

        def _sleep_then_interrupt(sec: float) -> None:
            cpsa_stubs.sleep_calls.append(sec)
            raise KeyboardInterrupt

        monkeypatch.setattr(cpsa_cmd.time, "sleep", _sleep_then_interrupt)

        res = cli_runner.invoke(
            app,
            ["cpsa", str(rfc), "--model", "m/base", "-o", str(out_bare), "--keep-alive"],
        )
        assert res.exit_code == 0, res.output
        run_dirs = sorted(out_bare.glob("run_*"))
        assert len(run_dirs) == 1
        manifest = json.loads((run_dirs[0] / "run_manifest.json").read_text(encoding="utf-8"))
        assert manifest["cli_args"]["keep_alive"] == -1
        assert cpsa_stubs.sleep_calls == [1.0]

    def test_resume_tier2_lists_top3_recent_runs_when_last_run_missing(
        self, cli_runner: CliRunner, cpsa_stubs: SimpleNamespace, tmp_path: Path
    ) -> None:
        out_dir = tmp_path / "runs"
        for stamp in (
            "run_2026-01-01_10-00-00",
            "run_2026-01-02_10-00-00",
            "run_2026-01-03_10-00-00",
            "run_2026-01-04_10-00-00",
        ):
            (out_dir / stamp).mkdir(parents=True, exist_ok=True)

        res = cli_runner.invoke(app, ["cpsa", "-r", "-o", str(out_dir)])
        assert res.exit_code == 0, res.output
        assert "Top 3 most recent runs" in res.output
        assert "run_2026-01-04_10-00-00" in res.output
        assert "run_2026-01-03_10-00-00" in res.output
        assert "run_2026-01-02_10-00-00" in res.output
        assert "run_2026-01-01_10-00-00" not in res.output
        assert "rfc-llm cpsa -r 1" in res.output
        assert cpsa_stubs.pipeline_calls == []

    def test_resume_tier3_reports_no_previous_runs(
        self, cli_runner: CliRunner, cpsa_stubs: SimpleNamespace, tmp_path: Path
    ) -> None:
        empty_out = tmp_path / "empty_out"
        empty_out.mkdir(parents=True, exist_ok=True)

        for flag in ("-r", "--resume"):
            res = cli_runner.invoke(app, ["cpsa", flag, "-o", str(empty_out)])
            assert res.exit_code == 0, res.output
            assert "No previous runs found" in res.output
        assert cpsa_stubs.pipeline_calls == []

    def test_resume_tier1_last_run_and_manifest_override_persistence(
        self, cli_runner: CliRunner, cpsa_stubs: SimpleNamespace, tmp_path: Path
    ) -> None:
        rfcs_dir = tmp_path / "rfcs"
        rfcs_dir.mkdir()
        rfc1 = rfcs_dir / "rfc100.txt"
        rfc2 = rfcs_dir / "rfc200.txt"
        rfc1.write_text("RFC 100\n", encoding="utf-8")
        rfc2.write_text("RFC 200\n", encoding="utf-8")
        out_dir = tmp_path / "batch_out"

        # Initial run with stage-specific tokens/timeouts and custom binary timeouts
        res1 = cli_runner.invoke(
            app,
            [
                "cpsa",
                str(rfcs_dir),
                "-o",
                str(out_dir),
                "--model",
                "m/initial",
                "--extract-max-tokens",
                "8192",
                "--repair-timeout",
                "1800",
                "--cpsa-timeout",
                "35",
                "--roletran-timeout",
                "25",
                "--no-visualize",
            ],
        )
        assert res1.exit_code == 0, res1.output
        assert len(cpsa_stubs.pipeline_calls) == 2

        last_run_path = out_dir / ".last_run"
        assert last_run_path.exists()
        last_run_cmd = last_run_path.read_text(encoding="utf-8").strip()
        assert last_run_cmd.startswith("rfc-llm cpsa -r ")
        assert "--extract-max-tokens 8192" in last_run_cmd
        assert "--repair-timeout 1800" in last_run_cmd
        assert "--cpsa-timeout 35" in last_run_cmd
        assert "--roletran-timeout 25" in last_run_cmd
        assert "--no-visualize" in last_run_cmd

        run_dir = next(out_dir.glob("run_*"))
        # Simulate RFC100 completed in pipeline_runs.csv so resume only runs RFC200
        csv_path = run_dir / "pipeline_runs.csv"
        with open(csv_path, "w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=["rfc_id", "is_eligible", "status"])
            writer.writeheader()
            writer.writerow({"rfc_id": "RFC100", "is_eligible": "True", "status": "VERIFIED"})

        cpsa_stubs.pipeline_calls.clear()

        # Resume with bare -r and explicit overrides for stage max-tokens/timeouts & binary timeouts
        res2 = cli_runner.invoke(
            app,
            [
                "cpsa",
                "-r",
                "-o",
                str(out_dir),
                "--repair-max-tokens",
                "16384",
                "--extract-timeout",
                "2400",
                "--cpsa-timeout",
                "60",
                "--roletran-timeout",
                "40",
            ],
        )
        assert res2.exit_code == 0, res2.output
        assert len(cpsa_stubs.pipeline_calls) == 1
        call = cpsa_stubs.pipeline_calls[0]
        assert Path(call["rfc_file_path"]).name == "rfc200.txt"
        assert call["resume_checkpoint"] is True
        # Preserved from initial run
        assert call["router_model"] == "m/initial"
        assert call["extraction_max_tokens"] == 8192
        assert call["repair_timeout"] == 1800
        # Overridden on resume
        assert call["repair_max_tokens"] == 16384
        assert call["extraction_timeout"] == 2400
        assert call["cpsa_timeout"] == 60
        assert call["roletran_timeout"] == 40
        assert cpsa_stubs.visualizer_calls == []

        # Updated manifest and .last_run persist all overrides
        updated_manifest = json.loads((run_dir / "run_manifest.json").read_text(encoding="utf-8"))
        cli_args = updated_manifest["cli_args"]
        assert cli_args["extract_max_tokens"] == 8192
        assert cli_args["repair_max_tokens"] == 16384
        assert cli_args["extract_timeout"] == 2400
        assert cli_args["repair_timeout"] == 1800
        assert cli_args["cpsa_timeout"] == 60
        assert cli_args["roletran_timeout"] == 40

        updated_last_run = last_run_path.read_text(encoding="utf-8").strip()
        assert "--repair-max-tokens 16384" in updated_last_run
        assert "--extract-timeout 2400" in updated_last_run
        assert "--cpsa-timeout 60" in updated_last_run
        assert "--roletran-timeout 40" in updated_last_run

    def test_resume_global_model_override_clears_saved_stage_models(
        self, cli_runner: CliRunner, cpsa_stubs: SimpleNamespace, tmp_path: Path
    ) -> None:
        rfc = tmp_path / "rfc5246.txt"
        rfc.write_text("TLS 1.2\n", encoding="utf-8")
        out_dir = tmp_path / "out_override"
        run_dir = out_dir / "run_2026-05-01_12-00-00"
        run_dir.mkdir(parents=True)

        (out_dir / ".last_run").write_text(
            f"rfc-llm cpsa -r {run_dir} {rfc} --router-model old/r --extract-model old/e "
            f"--query-model old/q --repair-model old/p --no-visualize\n",
            encoding="utf-8",
        )

        res = cli_runner.invoke(
            app,
            ["cpsa", "-r", "-o", str(out_dir), "--model", "new/unified"],
        )
        assert res.exit_code == 0, res.output
        assert len(cpsa_stubs.pipeline_calls) == 1
        call = cpsa_stubs.pipeline_calls[0]
        assert call["router_model"] == "new/unified"
        assert call["extraction_model"] == "new/unified"
        assert call["query_model"] == "new/unified"
        assert call["repair_model"] == "new/unified"

    def test_resume_numeric_index_and_invalid_specs(
        self, cli_runner: CliRunner, cpsa_stubs: SimpleNamespace, tmp_path: Path
    ) -> None:
        rfc = tmp_path / "rfc123.txt"
        rfc.write_text("RFC 123\n", encoding="utf-8")
        out_dir = tmp_path / "out_idx"
        older = out_dir / "run_2026-01-01_10-00-00"
        newer = out_dir / "run_2026-02-01_10-00-00"
        older.mkdir(parents=True)
        newer.mkdir(parents=True)
        (newer / "run_manifest.json").write_text(
            json.dumps(
                {
                    "targets": [str(rfc)],
                    "cli_args": {"model": "m/newer", "visualize": False},
                    "planned_rfc_files": [str(rfc)],
                }
            ),
            encoding="utf-8",
        )

        res_ok = cli_runner.invoke(app, ["cpsa", "-r", "1", "-o", str(out_dir)])
        assert res_ok.exit_code == 0, res_ok.output
        assert len(cpsa_stubs.pipeline_calls) == 1
        assert cpsa_stubs.pipeline_calls[0]["run_root_dir"] == newer.resolve()

        res_oor = cli_runner.invoke(app, ["cpsa", "-r", "9", "-o", str(out_dir)])
        assert res_oor.exit_code == 1
        assert "out of range" in res_oor.output

        res_missing = cli_runner.invoke(app, ["cpsa", "-r", str(tmp_path / "does_not_exist")])
        assert res_missing.exit_code == 1
        assert "does not exist" in res_missing.output

    def test_build_resume_command_string_emits_rfc_llm_cpsa_prefix(self, tmp_path: Path) -> None:
        run_dir = tmp_path / "run_2026-06-01_00-00-00"
        target = tmp_path / "rfc5246.txt"
        opts = CpsaRunOptions(
            model="m/global",
            max_tokens=4096,
            timeout=1500,
            router_model="m/router",
            router_max_tokens=1024,
            router_timeout=300,
            distill_model="m/distill",
            distill_max_tokens=2048,
            distill_timeout=600,
            extract_model="m/extract",
            extract_max_tokens=8192,
            extract_timeout=1800,
            query_model="m/query",
            query_max_tokens=512,
            query_timeout=200,
            repair_model="m/repair",
            repair_max_tokens=6144,
            repair_timeout=2400,
            cpsa_timeout=45,
            roletran_timeout=30,
            rfc_style=True,
            visualize=False,
            keep_alive=15,
            port=8088,
        )
        cmd = _build_resume_command_string(run_dir, [target], opts)
        assert cmd.startswith("rfc-llm cpsa -r ")
        for expected_fragment in (
            "--model m/global",
            "--max-tokens 4096",
            "--timeout 1500",
            "--router-model m/router",
            "--router-max-tokens 1024",
            "--router-timeout 300",
            "--distill-model m/distill",
            "--distill-max-tokens 2048",
            "--distill-timeout 600",
            "--extract-model m/extract",
            "--extract-max-tokens 8192",
            "--extract-timeout 1800",
            "--query-model m/query",
            "--query-max-tokens 512",
            "--query-timeout 200",
            "--repair-model m/repair",
            "--repair-max-tokens 6144",
            "--repair-timeout 2400",
            "--cpsa-timeout 45",
            "--roletran-timeout 30",
            "--rfc-style",
            "--no-visualize",
            "--keep-alive 15",
            "--port 8088",
        ):
            assert expected_fragment in cmd

        # Default binary timeouts (15s) are omitted from the command string
        default_opts = CpsaRunOptions(model="m/only")
        default_cmd = _build_resume_command_string(run_dir, [target], default_opts)
        assert "--cpsa-timeout" not in default_cmd
        assert "--roletran-timeout" not in default_cmd
        assert "--no-visualize" not in default_cmd

    def test_legacy_dot_last_run_prefix_and_extraction_flags_resume_cleanly(
        self, cli_runner: CliRunner, cpsa_stubs: SimpleNamespace, tmp_path: Path
    ) -> None:
        rfc = tmp_path / "rfc5246.txt"
        rfc.write_text("TLS 1.2\n", encoding="utf-8")
        out_dir = tmp_path / "legacy_out"
        run_dir = out_dir / "run_2025-12-01_00-00-00"
        run_dir.mkdir(parents=True)

        # Legacy `./rfc-llm -r ...` format using old `--extraction-*` and `--no-visualize`
        (out_dir / ".last_run").write_text(
            f"./rfc-llm -r {run_dir} {rfc} --model legacy/base "
            f"--extraction-model legacy/extract --extraction-max-tokens 6000 "
            f"--extraction-timeout 1500 --no-visualize\n",
            encoding="utf-8",
        )

        res = cli_runner.invoke(app, ["cpsa", "-r", "-o", str(out_dir)])
        assert res.exit_code == 0, res.output
        assert len(cpsa_stubs.pipeline_calls) == 1
        call = cpsa_stubs.pipeline_calls[0]
        assert call["router_model"] == "legacy/base"
        assert call["extraction_model"] == "legacy/extract"
        assert call["extraction_max_tokens"] == 6000
        assert call["extraction_timeout"] == 1500
        assert cpsa_stubs.visualizer_calls == []

        # Re-saved `.last_run` upgrades to the unified `rfc-llm cpsa -r ...` prefix
        upgraded = (out_dir / ".last_run").read_text(encoding="utf-8").strip()
        assert upgraded.startswith("rfc-llm cpsa -r ")

    def test_legacy_manifest_keys_extraction_and_no_visualize(
        self, cli_runner: CliRunner, cpsa_stubs: SimpleNamespace, tmp_path: Path
    ) -> None:
        rfc = tmp_path / "rfc5246.txt"
        rfc.write_text("TLS 1.2\n", encoding="utf-8")
        run_dir = tmp_path / "out_legacy_m" / "run_2025-11-01_00-00-00"
        run_dir.mkdir(parents=True)

        # Manifest without `resume_command`, using legacy `extraction_*` and `no_visualize` keys
        (run_dir / "run_manifest.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0.0",
                    "targets": [str(rfc)],
                    "planned_rfc_files": [str(rfc)],
                    "cli_args": {
                        "model": "legacy/global",
                        "extraction_model": "legacy/ext",
                        "extraction_max_tokens": 5000,
                        "extraction_timeout": 1111,
                        "no_visualize": True,
                    },
                }
            ),
            encoding="utf-8",
        )

        res = cli_runner.invoke(app, ["cpsa", "-r", str(run_dir)])
        assert res.exit_code == 0, res.output
        assert len(cpsa_stubs.pipeline_calls) == 1
        call = cpsa_stubs.pipeline_calls[0]
        assert call["extraction_model"] == "legacy/ext"
        assert call["extraction_max_tokens"] == 5000
        assert call["extraction_timeout"] == 1111
        assert cpsa_stubs.visualizer_calls == []

        # Direct unit check: modern keys win over legacy aliases when both are present
        opts = CpsaRunOptions()
        apply_manifest_cli_args(
            opts,
            {
                "extraction_model": "old/ext",
                "extract_model": "new/ext",
                "no_visualize": True,
                "visualize": True,
            },
        )
        assert opts.extract_model == "new/ext"
        assert opts.visualize is True

    def test_standalone_keep_ineligible_prunes_csv_without_targets_or_model(
        self, cli_runner: CliRunner, cpsa_stubs: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Even when CPSA binaries are missing and no model is set, standalone CSV prune succeeds
        monkeypatch.setattr(type(SYSTEM_CONFIG), "verify_cpsa_toolchain", lambda self: ["cpsa4"])

        csv_path = tmp_path / "pipeline_runs.csv"
        with open(csv_path, "w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=["rfc_id", "is_eligible", "status"])
            writer.writeheader()
            writer.writerow({"rfc_id": "RFC100", "is_eligible": "True", "status": "VERIFIED"})
            writer.writerow({"rfc_id": "RFC200", "is_eligible": "False", "status": "INELIGIBLE"})
            writer.writerow({"rfc_id": "RFC300", "is_eligible": "True", "status": "FAILED"})
            writer.writerow({"rfc_id": "RFC400", "is_eligible": "False", "status": "INELIGIBLE"})

        res = cli_runner.invoke(app, ["cpsa", "--keep-ineligible", "--csv", str(csv_path)])
        assert res.exit_code == 0, res.output
        assert "removed 2 eligible row(s)" in res.output
        assert "retained 2 INELIGIBLE row(s)" in res.output
        assert cpsa_stubs.pipeline_calls == []

        with open(csv_path, "r", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        assert [r["rfc_id"] for r in rows] == ["RFC200", "RFC400"]

        # Also works when --csv points to a run directory containing pipeline_runs.csv
        run_dir = tmp_path / "run_csv_dir"
        run_dir.mkdir()
        dir_csv = run_dir / "pipeline_runs.csv"
        with open(dir_csv, "w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=["rfc_id", "is_eligible", "status"])
            writer.writeheader()
            writer.writerow({"rfc_id": "RFC500", "is_eligible": "True", "status": "VERIFIED"})
            writer.writerow({"rfc_id": "RFC600", "is_eligible": "False", "status": "INELIGIBLE"})

        res_dir = cli_runner.invoke(app, ["cpsa", "--keep-ineligible", "--csv", str(run_dir)])
        assert res_dir.exit_code == 0, res_dir.output
        with open(dir_csv, "r", encoding="utf-8") as f:
            dir_rows = list(csv.DictReader(f))
        assert [r["rfc_id"] for r in dir_rows] == ["RFC600"]

        # Without --csv or -r, --keep-ineligible fails fast with code 2
        res_no_csv = cli_runner.invoke(app, ["cpsa", "--keep-ineligible"])
        assert res_no_csv.exit_code == 2
        assert "--csv" in res_no_csv.output


# ---------------------------------------------------------------------------
# 3. `rfc-llm think` Subcommand
# ---------------------------------------------------------------------------


class TestThinkCommand:
    def test_deterministic_mode_succeeds_without_model(
        self, cli_runner: CliRunner, think_stubs: SimpleNamespace, tmp_path: Path
    ) -> None:
        run_dir = tmp_path / "run_demo"
        run_dir.mkdir()

        res = cli_runner.invoke(
            app,
            ["think", str(run_dir), "--mode", "deterministic", "--no-visualize"],
        )
        assert res.exit_code == 0, res.output
        assert len(think_stubs.process_calls) == 1
        call = think_stubs.process_calls[0]
        assert call["target_paths"] == [run_dir.resolve()]
        assert call["mode"] == "deterministic"
        assert call["model"] is None
        assert call["target_format"] == "scm"
        assert call["json_system_prompt_mode"] == "compact"
        assert call["max_tokens"] is None
        assert call["timeout"] is None
        assert call["workers"] == 1
        assert call["export_jsonl"] is True
        assert call["overwrite"] is False
        assert call["deduplicate"] is True
        assert call["max_rounds"] == 3
        assert think_stubs.viewer_calls == []
        assert think_stubs.serve_calls == []

    @pytest.mark.parametrize("mode_args", [[], ["--mode", "auto"], ["--mode", "llm"]])
    def test_auto_and_llm_modes_fail_fast_without_model(
        self,
        cli_runner: CliRunner,
        think_stubs: SimpleNamespace,
        tmp_path: Path,
        mode_args: List[str],
    ) -> None:
        run_dir = tmp_path / "run_demo"
        run_dir.mkdir()

        res = cli_runner.invoke(
            app,
            ["think", str(run_dir), *mode_args, "--no-visualize"],
        )
        assert res.exit_code == 2
        assert "--model" in res.output
        assert "RFC_LLM_MODEL" in res.output
        assert think_stubs.process_calls == []

    def test_explicit_options_and_keep_alive_modes_forward_cleanly(
        self,
        cli_runner: CliRunner,
        think_stubs: SimpleNamespace,
        tmp_path: Path,
        _hermetic_cli_environment: Path,
    ) -> None:
        run_dir = tmp_path / "run_demo"
        run_dir.mkdir()

        res = cli_runner.invoke(
            app,
            [
                "think",
                str(run_dir),
                "--mode",
                "llm",
                "--model",
                "anthropic/claude-sonnet-4-5",
                "--max-tokens",
                "8192",
                "--timeout",
                "1200",
                "--target-format",
                "json",
                "--json-system-prompt",
                "schema",
                "--min-tier",
                "GOLD",
                "--output-name",
                "deepseek/deepseek-v4-pro",
                "--workers",
                "6",
                "--max-rounds",
                "5",
                "--overwrite",
                "--no-dedup",
                "--no-jsonl",
                "--keep-alive",
            ],
        )
        assert res.exit_code == 0, res.output
        assert len(think_stubs.process_calls) == 1
        call = think_stubs.process_calls[0]
        expected_bundle = (_hermetic_cli_environment / "deepseek_deepseek-v4-pro").resolve()

        assert call["model"] == "anthropic/claude-sonnet-4-5"
        assert call["mode"] == "llm"
        assert call["max_tokens"] == 8192
        assert call["timeout"] == 1200
        assert call["target_format"] == "json"
        assert call["json_system_prompt_mode"] == "schema"
        assert call["min_tier"] == "GOLD"
        assert call["bundle_dir"] == expected_bundle
        assert call["workers"] == 6
        assert call["max_rounds"] == 5
        assert call["overwrite"] is True
        assert call["deduplicate"] is False
        assert call["export_jsonl"] is False

        # Bare `--keep-alive` resolves to -1
        assert len(think_stubs.serve_calls) == 1
        assert think_stubs.serve_calls[0]["keep_alive_seconds"] == -1

        # Explicit `--keep-alive 45` resolves to 45
        think_stubs.serve_calls.clear()
        res45 = cli_runner.invoke(
            app,
            ["think", str(run_dir), "--mode", "deterministic", "--keep-alive", "45"],
        )
        assert res45.exit_code == 0, res45.output
        assert len(think_stubs.serve_calls) == 1
        assert think_stubs.serve_calls[0]["keep_alive_seconds"] == 45

    def test_resolve_output_bundle_dir_valid_and_invalid_names(
        self, cli_runner: CliRunner, tmp_path: Path, _hermetic_cli_environment: Path
    ) -> None:
        assert resolve_output_bundle_dir(None, None) is None
        assert resolve_output_bundle_dir(str(tmp_path), None) == tmp_path.resolve()
        assert (
            resolve_output_bundle_dir(None, "deepseek/deepseek-v4-pro")
            == (_hermetic_cli_environment / "deepseek_deepseek-v4-pro").resolve()
        )
        assert (
            resolve_output_bundle_dir(str(tmp_path), "openai/gpt-oss-120b")
            == (tmp_path / "openai_gpt-oss-120b").resolve()
        )

        for bad in ("   ", "///", "..", "."):
            with pytest.raises(ValueError, match="Invalid --output-name"):
                resolve_output_bundle_dir(None, bad)

        # CLI surfaces ValueError cleanly as exit code 2
        run_dir = tmp_path / "run_demo"
        run_dir.mkdir()
        res_bad = cli_runner.invoke(
            app,
            ["think", str(run_dir), "--mode", "deterministic", "--output-name", "..", "--no-visualize"],
        )
        assert res_bad.exit_code == 2
        assert "Invalid --output-name" in res_bad.output

    def test_resolve_output_bundle_dir_rejects_dotdot_traversal(self, tmp_path: Path) -> None:
        for traversal in ("../evil", "../..", "foo/../evil"):
            with pytest.raises(ValueError):
                resolve_output_bundle_dir(None, traversal)
            with pytest.raises(ValueError):
                resolve_output_bundle_dir(str(tmp_path), traversal)


# ---------------------------------------------------------------------------
# 4. `rfc-llm split` Subcommand
# ---------------------------------------------------------------------------


class TestSplitCommand:
    def test_default_deterministic_mode_succeeds_without_model(
        self, cli_runner: CliRunner, split_stubs: SimpleNamespace, tmp_path: Path
    ) -> None:
        book = tmp_path / "standard.txt"
        book.write_text("Section 1: Example Protocol\n", encoding="utf-8")
        out_dir = tmp_path / "split_out"

        res = cli_runner.invoke(app, ["split", str(book), "-o", str(out_dir)])
        assert res.exit_code == 0, res.output
        assert len(split_stubs.calls) == 1
        call = split_stubs.calls[0]
        assert call["targets"] == [book.resolve()]
        assert call["output_dir"] == out_dir.resolve()
        assert call["use_llm"] is False
        assert call["model"] is None
        assert call["max_tokens"] is None
        assert call["timeout"] is None
        assert call["workers"] is None

    def test_llm_split_fails_fast_without_model(
        self, cli_runner: CliRunner, split_stubs: SimpleNamespace, tmp_path: Path
    ) -> None:
        book = tmp_path / "standard.txt"
        book.write_text("Section 1: Example Protocol\n", encoding="utf-8")

        res = cli_runner.invoke(app, ["split", str(book), "--llm-split"])
        assert res.exit_code == 2
        assert "split" in res.output
        assert "--model" in res.output
        assert "RFC_LLM_MODEL" in res.output
        assert split_stubs.calls == []

    def test_llm_split_forwards_all_options(
        self, cli_runner: CliRunner, split_stubs: SimpleNamespace, tmp_path: Path
    ) -> None:
        book = tmp_path / "standard.txt"
        book.write_text("Section 1: Example Protocol\n", encoding="utf-8")
        out_dir = tmp_path / "split_llm_out"

        res = cli_runner.invoke(
            app,
            [
                "split",
                str(book),
                "--llm-split",
                "--model",
                "openai/gpt-4o",
                "--max-tokens",
                "4096",
                "--timeout",
                "300",
                "--workers",
                "2",
                "-o",
                str(out_dir),
            ],
        )
        assert res.exit_code == 0, res.output
        assert len(split_stubs.calls) == 1
        call = split_stubs.calls[0]
        assert call["targets"] == [book.resolve()]
        assert call["output_dir"] == out_dir.resolve()
        assert call["use_llm"] is True
        assert call["model"] == "openai/gpt-4o"
        assert call["max_tokens"] == 4096
        assert call["timeout"] == 300
        assert call["workers"] == 2

        # Default timeout when --timeout omitted under --llm-split
        split_stubs.calls.clear()
        res_def = cli_runner.invoke(
            app,
            ["split", str(book), "--llm-split", "--model", "openai/gpt-4o", "-o", str(out_dir)],
        )
        assert res_def.exit_code == 0, res_def.output
        assert split_stubs.calls[0]["max_tokens"] is None
        assert split_stubs.calls[0]["timeout"] == STAGE_DEFAULT_TIMEOUTS["split"]


# ---------------------------------------------------------------------------
# 5. `rfc-llm view` Subcommand & Auto-Detection
# ---------------------------------------------------------------------------


class TestViewCommand:
    def test_detect_viewer_mode_think_vs_cpsa(self, tmp_path: Path) -> None:
        # Think bundle with top-level sft_train.jsonl
        think_sft = tmp_path / "bundle_sft"
        think_sft.mkdir()
        (think_sft / "sft_train.jsonl").write_text("{}\n", encoding="utf-8")
        assert detect_viewer_mode([think_sft]) == "think"
        assert detect_viewer_mode([think_sft / "sft_train.jsonl"]) == "think"

        # Think bundle with nested *_think*.json
        think_nested = tmp_path / "bundle_nested"
        (think_nested / "rfc5246").mkdir(parents=True)
        nested_think = think_nested / "rfc5246" / "rfc5246_think_json.json"
        nested_think.write_text("{}", encoding="utf-8")
        assert detect_viewer_mode([think_nested]) == "think"
        assert detect_viewer_mode([nested_think]) == "think"

        # CPSA run directory with run_manifest.json + *.scm + metadata_index.json
        cpsa_dir = tmp_path / "run_2026-01-01_00-00-00"
        (cpsa_dir / "rfc5246").mkdir(parents=True)
        (cpsa_dir / "run_manifest.json").write_text("{}", encoding="utf-8")
        (cpsa_dir / "metadata_index.json").write_text("{}", encoding="utf-8")
        (cpsa_dir / "rfc5246" / "rfc5246.scm").write_text("(herald \"TLS\")\n", encoding="utf-8")
        assert detect_viewer_mode([cpsa_dir]) == "cpsa"
        assert detect_viewer_mode([cpsa_dir / "metadata_index.json"]) == "cpsa"

    def test_view_auto_detects_think_bundle_default_port_8090(
        self, cli_runner: CliRunner, view_stubs: SimpleNamespace, tmp_path: Path
    ) -> None:
        think_dir = tmp_path / "think_bundle"
        think_dir.mkdir()
        (think_dir / "rfc5246_think.json").write_text("{}", encoding="utf-8")

        res = cli_runner.invoke(app, ["view", str(think_dir), "--no-open"])
        assert res.exit_code == 0, res.output
        assert len(view_stubs.think_calls) == 1
        assert view_stubs.cpsa_calls == []
        assert view_stubs.think_calls[0]["port"] == 8090
        assert view_stubs.think_calls[0]["host"] == "127.0.0.1"
        assert view_stubs.think_calls[0]["target_dirs"] == [think_dir.resolve()]
        assert view_stubs.block_calls[0]["keep_alive"] == 0

    def test_view_auto_detects_cpsa_run_default_port_8080_and_attaches_csv(
        self, cli_runner: CliRunner, view_stubs: SimpleNamespace, tmp_path: Path
    ) -> None:
        cpsa_dir = tmp_path / "run_2026-03-01_12-00-00"
        cpsa_dir.mkdir()
        (cpsa_dir / "run_manifest.json").write_text("{}", encoding="utf-8")
        (cpsa_dir / "tls.scm").write_text("(herald \"TLS\")\n", encoding="utf-8")
        csv_file = tmp_path / "custom_metrics.csv"
        csv_file.write_text("rfc_id,is_eligible,status\n", encoding="utf-8")

        res = cli_runner.invoke(
            app,
            ["view", str(cpsa_dir), "--csv", str(csv_file), "--no-open"],
        )
        assert res.exit_code == 0, res.output
        assert len(view_stubs.cpsa_calls) == 1
        assert view_stubs.think_calls == []
        assert view_stubs.cpsa_calls[0]["port"] == 8080
        assert view_stubs.cpsa_calls[0]["host"] == "127.0.0.1"
        view_stubs.event_bus.load_run_from_disk.assert_called_once_with(cpsa_dir.resolve(), is_live=False)
        view_stubs.event_bus.set_run_directory.assert_called_once_with(
            cpsa_dir.resolve(),
            is_live=False,
            csv_path=csv_file,
        )
        assert view_stubs.block_calls[0]["keep_alive"] == 0

    def test_view_explicit_mode_port_and_keep_alive_overrides(
        self, cli_runner: CliRunner, view_stubs: SimpleNamespace, tmp_path: Path
    ) -> None:
        think_dir = tmp_path / "think_bundle"
        think_dir.mkdir()
        (think_dir / "sft_train.jsonl").write_text("{}\n", encoding="utf-8")

        # Force CPSA mode on a think directory with custom port + bare --keep-alive -> -1
        res_cpsa = cli_runner.invoke(
            app,
            ["view", str(think_dir), "--mode", "cpsa", "--port", "9001", "--keep-alive", "--no-open"],
        )
        assert res_cpsa.exit_code == 0, res_cpsa.output
        assert len(view_stubs.cpsa_calls) == 1
        assert view_stubs.think_calls == []
        assert view_stubs.cpsa_calls[0]["port"] == 9001
        assert view_stubs.block_calls[0]["keep_alive"] == -1

        view_stubs.cpsa_calls.clear()
        view_stubs.block_calls.clear()

        # Force Think mode on a CPSA directory with custom port + explicit --keep-alive 45
        cpsa_dir = tmp_path / "run_cpsa"
        cpsa_dir.mkdir()
        (cpsa_dir / "run_manifest.json").write_text("{}", encoding="utf-8")

        res_think = cli_runner.invoke(
            app,
            ["view", str(cpsa_dir), "--mode", "think", "--port", "9002", "--keep-alive", "45", "--no-open"],
        )
        assert res_think.exit_code == 0, res_think.output
        assert len(view_stubs.think_calls) == 1
        assert view_stubs.cpsa_calls == []
        assert view_stubs.think_calls[0]["port"] == 9002
        assert view_stubs.block_calls[0]["keep_alive"] == 45


# ---------------------------------------------------------------------------
# 6. Package Structure & `__all__` Public Surface Contract
# ---------------------------------------------------------------------------


def _discover_package_names() -> List[str]:
    names: List[str] = []
    for init_file in sorted(SRC_PKG_ROOT.rglob("__init__.py")):
        rel = init_file.parent.relative_to(SRC_PKG_ROOT.parent)
        names.append(".".join(rel.parts))
    return names


MODULARIZED_SUBMODULES = [
    "rfc_llm.cli.app",
    "rfc_llm.cli.cpsa_cmd",
    "rfc_llm.cli.think_cmd",
    "rfc_llm.cli.split_cmd",
    "rfc_llm.cli.view_cmd",
    "rfc_llm.intermediate_representation.term_normalizer",
    "rfc_llm.intermediate_representation.role_models",
    "rfc_llm.intermediate_representation.skeleton_models",
    "rfc_llm.intermediate_representation.protocol_syntax_tree",
    "rfc_llm.generate_think.hygiene",
    "rfc_llm.generate_think.deterministic",
    "rfc_llm.generate_think.dataset_builder",
    "rfc_llm.generate_think.llm_synthesizer",
    "rfc_llm.generate_think.runner",
    "rfc_llm.generate_think.dspy_think_synthesizer",
    "rfc_llm.generate_think.think_schema",
]


class TestPackagePublicSurface:
    @pytest.mark.parametrize("pkg_name", _discover_package_names())
    def test_every_package_defines_non_empty_valid_all(self, pkg_name: str) -> None:
        mod = importlib.import_module(pkg_name)
        all_exports = getattr(mod, "__all__", None)
        assert isinstance(all_exports, (list, tuple)), f"{pkg_name} missing __all__"
        assert len(all_exports) > 0, f"{pkg_name}.__all__ is empty"
        assert len(all_exports) == len(set(all_exports)), f"{pkg_name}.__all__ has duplicate names"
        for name in all_exports:
            assert isinstance(name, str) and name
            assert hasattr(mod, name), f"{pkg_name}.__all__ exports missing symbol {name!r}"
            getattr(mod, name)

    @pytest.mark.parametrize("mod_name", MODULARIZED_SUBMODULES)
    def test_modularized_files_define_non_empty_valid_all(self, mod_name: str) -> None:
        mod = importlib.import_module(mod_name)
        all_exports = getattr(mod, "__all__", None)
        assert isinstance(all_exports, (list, tuple)), f"{mod_name} missing __all__"
        assert len(all_exports) > 0, f"{mod_name}.__all__ is empty"
        assert len(all_exports) == len(set(all_exports)), f"{mod_name}.__all__ has duplicate names"
        for name in all_exports:
            assert hasattr(mod, name), f"{mod_name}.__all__ exports missing symbol {name!r}"
            getattr(mod, name)

    def test_cli_resume_defines_non_empty_valid_all(self) -> None:
        all_exports = getattr(resume_mod, "__all__", None)
        assert isinstance(all_exports, (list, tuple)) and len(all_exports) > 0
        for name in all_exports:
            assert hasattr(resume_mod, name)

    def test_every_defined_all_across_src_tree_resolves_cleanly(self) -> None:
        checked = 0
        for py_file in sorted(SRC_PKG_ROOT.rglob("*.py")):
            rel = py_file.relative_to(SRC_PKG_ROOT.parent).with_suffix("")
            parts = list(rel.parts)
            if parts[-1] == "__init__":
                parts = parts[:-1]
            mod_name = ".".join(parts)
            mod = importlib.import_module(mod_name)
            all_exports = getattr(mod, "__all__", None)
            if all_exports is None:
                continue
            checked += 1
            assert isinstance(all_exports, (list, tuple)) and len(all_exports) > 0, (
                f"{mod_name}.__all__ must be non-empty"
            )
            assert len(all_exports) == len(set(all_exports)), f"{mod_name}.__all__ has duplicates"
            for name in all_exports:
                assert hasattr(mod, name), f"{mod_name}.__all__ lists missing symbol {name!r}"
        assert checked >= 30

    def test_intermediate_representation_modular_split_reexports_identical_objects(self) -> None:
        import rfc_llm.intermediate_representation as ir_pkg
        from rfc_llm.intermediate_representation import (
            protocol_syntax_tree,
            role_models,
            skeleton_models,
            term_normalizer,
        )

        # Leaf -> facade -> package identity guarantees zero duplicate class definitions
        for sym in ("CPSATerm", "sanitize_cpsa_symbol", "extract_term_tokens", "normalize_cpsa_term"):
            leaf_obj = getattr(term_normalizer, sym)
            assert getattr(protocol_syntax_tree, sym) is leaf_obj
            assert getattr(ir_pkg, sym) is leaf_obj

        for sym in ("CPSAVariableDeclaration", "CPSATraceEvent", "CPSAProtocolRole"):
            leaf_obj = getattr(role_models, sym)
            assert getattr(protocol_syntax_tree, sym) is leaf_obj
            assert getattr(ir_pkg, sym) is leaf_obj

        for sym in ("CPSAStrandInstance", "CPSAPreskeleton"):
            leaf_obj = getattr(skeleton_models, sym)
            assert getattr(protocol_syntax_tree, sym) is leaf_obj
            assert getattr(ir_pkg, sym) is leaf_obj

        assert ir_pkg.CPSAProtocolSpecification is protocol_syntax_tree.CPSAProtocolSpecification

    def test_generate_think_modular_split_reexports_identical_objects(self) -> None:
        import rfc_llm.generate_think as gt_pkg
        from rfc_llm.generate_think import (
            dataset_builder,
            deterministic,
            dspy_think_synthesizer,
            hygiene,
            llm_synthesizer,
            runner,
            think_schema,
        )

        leaf_to_facade_and_pkg = [
            (hygiene, ("compute_spec_body_sha256",)),
            (deterministic, ("compile_deterministic_reasoning_steps",)),
            (
                dataset_builder,
                (
                    "build_json_sft_system_prompt",
                    "discover_trajectories",
                    "materialize_protocol_bundle",
                    "update_metadata_index_with_think_file",
                ),
            ),
            (
                llm_synthesizer,
                (
                    "CPSAHindsightReasoningSignature",
                    "CPSAHindsightJsonReasoningSignature",
                    "CPSAHindsightThinkModule",
                    "reset_think_cost_ledger",
                    "record_think_llm_usage",
                    "get_think_cost_summary",
                    "synthesize_reasoning_steps_via_dspy_or_llm",
                ),
            ),
            (
                runner,
                (
                    "get_last_failed_jobs",
                    "generate_think_for_trajectory",
                    "process_targets",
                    "process_run_directory",
                ),
            ),
        ]
        for leaf_mod, symbols in leaf_to_facade_and_pkg:
            for sym in symbols:
                leaf_obj = getattr(leaf_mod, sym)
                assert getattr(dspy_think_synthesizer, sym) is leaf_obj
                assert getattr(gt_pkg, sym) is leaf_obj

        for sym in (
            "SynthesizedReasoningSteps",
            "SynthesizedJsonReasoningSteps",
            "DPOContrastivePair",
            "ThinkArtifactBundle",
        ):
            assert getattr(gt_pkg, sym) is getattr(think_schema, sym)

    @pytest.mark.parametrize(
        "legacy_mod,legacy_relpath",
        [
            ("rfc_llm.pipeline", "pipeline.py"),
            ("rfc_llm.generate_think.cli", "generate_think/cli.py"),
        ],
    )
    def test_legacy_modules_do_not_exist(self, legacy_mod: str, legacy_relpath: str) -> None:
        assert not (SRC_PKG_ROOT / legacy_relpath).exists()
        assert importlib.util.find_spec(legacy_mod) is None
        with pytest.raises(ModuleNotFoundError):
            importlib.import_module(legacy_mod)
