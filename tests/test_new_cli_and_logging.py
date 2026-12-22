"""Comprehensive tests for the new `rfc-llm dataset` and `rfc-llm rlvr` CLI subcommands,
structured logging (`log_structured_event`, `_SafeConsoleStreamHandler`), and
orchestrator semantic diff logging (`_log_repair_semantic_diff`).
"""

from __future__ import annotations

import io
import json
import logging
import sys
from pathlib import Path
from typing import Any, Dict, Iterator

import pytest
import typer.rich_utils as typer_rich_utils
from typer.testing import CliRunner

from rfc_llm.cli.app import app
from rfc_llm.logging_config import (
    _SafeConsoleStreamHandler,
    get_pipeline_logger,
    log_structured_event,
)
from rfc_llm.main_pipeline_orchestrator import _log_repair_semantic_diff
from rfc_llm.rlvr.cpsa_reward_engine import CPSARewardBreakdown
from rfc_llm.system_config import SYSTEM_CONFIG


@pytest.fixture
def cli_runner(monkeypatch: pytest.MonkeyPatch) -> CliRunner:
    """Wide, ANSI-free CliRunner so Typer/Rich help never wraps mid-flag."""
    monkeypatch.delenv("TERM", raising=False)
    monkeypatch.setattr(typer_rich_utils, "MAX_WIDTH", 220)
    monkeypatch.setattr(typer_rich_utils, "COLOR_SYSTEM", None)
    monkeypatch.setattr(typer_rich_utils, "FORCE_TERMINAL", False)
    return CliRunner(env={"COLUMNS": "220", "TERMINAL_WIDTH": "220", "NO_COLOR": "1"})


@pytest.fixture(autouse=True)
def _hermetic_output_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    isolated_out = tmp_path / "output"
    isolated_out.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(SYSTEM_CONFIG, "DEFAULT_OUTPUT_DIR", isolated_out)
    return isolated_out


@pytest.fixture
def capture_rfc_llm_logs(caplog: pytest.LogCaptureFixture) -> Iterator[pytest.LogCaptureFixture]:
    """Enables propagation on `rfc_llm` logger temporarily so `caplog` captures all subsystem logs."""
    root_logger = logging.getLogger("rfc_llm")
    prev_propagate = root_logger.propagate
    prev_level = root_logger.level
    root_logger.propagate = True
    root_logger.setLevel(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="rfc_llm")
    try:
        yield caplog
    finally:
        root_logger.propagate = prev_propagate
        root_logger.setLevel(prev_level)


# ---------------------------------------------------------------------------
# 1. Root CLI help + `dataset` subcommands
# ---------------------------------------------------------------------------


def test_root_and_subapp_help_surfaces(cli_runner: CliRunner) -> None:
    res_root = cli_runner.invoke(app, ["--help"])
    assert res_root.exit_code == 0
    for cmd_name in ("cpsa", "think", "split", "view", "dataset", "rlvr"):
        assert cmd_name in res_root.stdout

    res_ds = cli_runner.invoke(app, ["dataset", "--help"])
    assert res_ds.exit_code == 0
    for sub in ("build", "mitre-149", "mine"):
        assert sub in res_ds.stdout

    res_rlvr = cli_runner.invoke(app, ["rlvr", "--help"])
    assert res_rlvr.exit_code == 0
    for sub in ("score", "eval"):
        assert sub in res_rlvr.stdout


def test_cli_dataset_build_options_and_validation_errors(
    cli_runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Validation error: val_ratio + test_ratio >= 1.0
    res_ratio = cli_runner.invoke(app, ["dataset", "build", "--val-ratio", "0.5", "--test-ratio", "0.5"])
    assert res_ratio.exit_code == 2

    # 2. Validation error: no runs AND --no-include-mitre-149
    res_nosrc = cli_runner.invoke(app, ["dataset", "build", "--no-include-mitre-149"])
    assert res_nosrc.exit_code == 2

    # 3. Error: nonexistent run directory
    res_missing = cli_runner.invoke(app, ["dataset", "build", str(tmp_path / "missing_run")])
    assert res_missing.exit_code == 1

    # 4. Valid invocation threads all CLI options to build_multitask_training_bundle
    fake_run = tmp_path / "run_001"
    fake_run.mkdir()
    out_dir = tmp_path / "built_bundle"
    captured: Dict[str, Any] = {}

    def _fake_build(target_runs: Any, output_dir: Path, **kwargs: Any) -> Dict[str, Any]:
        captured["target_runs"] = target_runs
        captured["output_dir"] = output_dir
        captured["kwargs"] = kwargs
        return {
            "output_dir": str(output_dir),
            "total_protocols": 5,
            "sft_total_count": 18,
            "dpo_total_count": 7,
            "grpo_prompts_count": 5,
            "audit_passed": True,
        }

    import rfc_llm.training_data.multitask_dataset_builder as mdb

    monkeypatch.setattr(mdb, "build_multitask_training_bundle", _fake_build)
    res_ok = cli_runner.invoke(
        app,
        [
            "dataset",
            "build",
            str(fake_run),
            "--output-dir",
            str(out_dir),
            "--mitre-max-examples",
            "4",
            "--max-mutants-per-protocol",
            "2",
            "--target-format",
            "scm",
            "--min-tier",
            "SILVER",
            "--val-ratio",
            "0.15",
            "--test-ratio",
            "0.15",
            "--seed",
            "99",
            "--no-oversample-hard",
        ],
    )
    assert res_ok.exit_code == 0, res_ok.output
    assert "RFC-LLM MULTI-TASK DATASET BUILD COMPLETE" in res_ok.stdout
    assert captured["target_runs"] == [fake_run.resolve()]
    assert captured["output_dir"] == out_dir.resolve()
    assert captured["kwargs"]["mitre_max_examples"] == 4
    assert captured["kwargs"]["max_mutants_per_protocol"] == 2
    assert captured["kwargs"]["min_quality_tier"] == "SILVER"
    assert captured["kwargs"]["seed"] == 99
    assert captured["kwargs"]["oversample_hard_regimes"] is False
    assert (out_dir / "dataset_build.log").exists()


def test_cli_dataset_mitre_149_command(
    cli_runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Nonexistent --examples-dir fails with exit code 1
    res_bad = cli_runner.invoke(app, ["dataset", "mitre-149", "--examples-dir", str(tmp_path / "nope")])
    assert res_bad.exit_code == 1

    examples_dir = tmp_path / "ex_dir"
    examples_dir.mkdir()
    out_dir = tmp_path / "mitre_cli_out"
    captured: Dict[str, Any] = {}

    def _fake_mitre_build(**kwargs: Any) -> Dict[str, Any]:
        captured.update(kwargs)
        return {
            "output_dir": str(kwargs["output_dir"]),
            "total_examples": 3,
            "compiled_ok": 3,
            "mutant_pairs_count": 4,
            "zero_leakage_specs_count": 3,
        }

    import rfc_llm.training_data.mitre_examples_corpus as mec

    monkeypatch.setattr(mec, "build_mitre_149_corpus", _fake_mitre_build)
    res_ok = cli_runner.invoke(
        app,
        [
            "dataset",
            "mitre-149",
            "--examples-dir",
            str(examples_dir),
            "--output-dir",
            str(out_dir),
            "--max-examples",
            "3",
            "--max-mutants",
            "2",
            "--no-use-llm",
            "--timeout",
            "6.5",
        ],
    )
    assert res_ok.exit_code == 0, res_ok.output
    assert "MITRE-149 GOLD CORPUS BUILD COMPLETE" in res_ok.stdout
    assert captured["examples_dir"] == examples_dir.resolve()
    assert captured["output_dir"] == out_dir.resolve()
    assert captured["max_examples"] == 3
    assert captured["max_mutants_per_example"] == 2
    assert captured["synthesize_specs_with_llm"] is False
    assert captured["timeout_per_file"] == pytest.approx(6.5)


def test_cli_dataset_mine_real_end_to_end(cli_runner: CliRunner, tmp_path: Path) -> None:
    # Nonexistent source dir fails cleanly
    res_missing = cli_runner.invoke(app, ["dataset", "mine", str(tmp_path / "missing_dir")])
    assert res_missing.exit_code == 1

    src_dir = tmp_path / "specs_dir"
    src_dir.mkdir()
    filler = "\n".join(f"Section {i}: Protocol handshake step." for i in range(1, 35))
    (src_dir / "edhoc_sample.txt").write_text(
        "Protocol-Title: Ephemeral Diffie-Hellman Handshake\n\n"
        "Abstract\n\n"
        "Uses Diffie-Hellman X25519 ECDHE key exchange with HKDF-Extract and digital signature.\n"
        "Client ---> Server : Exchange(ephemeral_key, signature)\n"
        "The server MUST verify the signature and send the encrypted response.\n\n"
        + filler,
        encoding="utf-8",
    )

    manifest_path = tmp_path / "mined" / "manifest.json"
    res_ok = cli_runner.invoke(
        app,
        ["dataset", "mine", str(src_dir), "--output", str(manifest_path), "--top-k", "5"],
    )
    assert res_ok.exit_code == 0, res_ok.output
    assert "HARD-PROTOCOL CURRICULUM MINING COMPLETE" in res_ok.stdout
    assert manifest_path.exists()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["total_scanned"] == 1
    assert manifest["deduplicated_candidates"] == 1
    assert manifest["top_k_by_regime"]["diffie_hellman"] == 1


# ---------------------------------------------------------------------------
# 2. `rlvr` subcommands (`rlvr score` text & `--json-out`, `rlvr eval`)
# ---------------------------------------------------------------------------


def test_cli_rlvr_score_text_and_pure_json_stdout(
    cli_runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Nonexistent file exits 1
    res_missing = cli_runner.invoke(app, ["rlvr", "score", str(tmp_path / "missing.scm")])
    assert res_missing.exit_code == 1

    comp_file = tmp_path / "sample.scm"
    comp_file.write_text('(herald "Sample")\n(defprotocol p basic)\n', encoding="utf-8")
    spec_file = tmp_path / "spec.txt"
    spec_file.write_text("Sample cryptographic protocol specification.", encoding="utf-8")

    fake_breakdown = CPSARewardBreakdown(
        total_reward=1.0,
        detected_format="scm",
        algebra="basic",
        parse_passed=True,
        herald_present=True,
        executable_passed=True,
        cpsa4_terminated=True,
        shapes_count=2,
        goalsat_verdict="ALL_SATISFIED",
        goalsat_satisfied_ratio=1.0,
        secrecy_status="SECRECY_PROVED",
        auth_profile="MUTUAL_MULTI_STRAND",
        spec_token_recall=0.875,
        tier_scores={
            "parse_and_herald": 0.15,
            "executable": 0.20,
            "shapes_realized": 0.30,
            "semantic_goals": 0.35,
        },
        cheat_flags=[],
        modeling_defects=[],
        elapsed_ms=42.5,
    )

    import rfc_llm.rlvr.cpsa_reward_engine as reward_mod

    monkeypatch.setattr(reward_mod, "score_cpsa_completion", lambda *a, **kw: fake_breakdown)

    # 1. Human-readable text breakdown
    res_txt = cli_runner.invoke(app, ["rlvr", "score", str(comp_file), "--spec-file", str(spec_file)])
    assert res_txt.exit_code == 0, res_txt.output
    assert "RFC-LLM LIVE-COMPILER RLVR REWARD BREAKDOWN" in res_txt.stdout
    assert "+1.0000 / 1.0000" in res_txt.stdout
    assert "SECRECY_PROVED" in res_txt.stdout
    assert "87.5%" in res_txt.stdout

    # 2. --json-out keeps stdout 100% pure parseable JSON (console logs routed to stderr!)
    res_json = cli_runner.invoke(app, ["rlvr", "score", str(comp_file), "--json-out", "--debug"])
    assert res_json.exit_code == 0, res_json.output
    parsed = json.loads(res_json.stdout)
    assert parsed["total_reward"] == pytest.approx(1.0)
    assert parsed["goalsat_verdict"] == "ALL_SATISFIED"
    assert parsed["detected_format"] == "scm"


def test_cli_rlvr_eval_command(
    cli_runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    res_missing = cli_runner.invoke(app, ["rlvr", "eval", str(tmp_path / "missing.jsonl")])
    assert res_missing.exit_code == 1

    jsonl_file = tmp_path / "batch.jsonl"
    jsonl_file.write_text(json.dumps({"id": "r1", "completion": "(herald \"X\")"}) + "\n", encoding="utf-8")
    out_report = tmp_path / "eval_out.json"

    def _fake_eval(path: Path, *, output_report_path: Path | None = None, config: Any = None) -> Dict[str, Any]:
        rep = {
            "input_path": str(path),
            "total_evaluated": 2,
            "reward_stats": {"mean": 0.575, "median": 0.575, "min": 0.15, "max": 1.0},
            "tier_pass_rates": {
                "parse_rate": 1.0,
                "herald_rate": 1.0,
                "executable_rate": 0.5,
                "cpsa4_terminated_rate": 0.5,
                "shapes_realized_rate": 0.5,
                "goalsat_all_satisfied_rate": 0.5,
                "cheat_rate": 0.0,
            },
            "cheat_flag_counts": {},
            "algebra_counts": {"basic": 2},
            "format_counts": {"scm": 2},
            "records": [],
        }
        if output_report_path is not None:
            output_report_path.write_text(json.dumps(rep, indent=2), encoding="utf-8")
        return rep

    import rfc_llm.rlvr.cpsa_reward_engine as reward_mod

    monkeypatch.setattr(reward_mod, "evaluate_completions_jsonl", _fake_eval)
    res_ok = cli_runner.invoke(
        app,
        ["rlvr", "eval", str(jsonl_file), "--output", str(out_report), "--workers", "2", "--cpsa-timeout", "8"],
    )
    assert res_ok.exit_code == 0, res_ok.output
    assert "RFC-LLM RLVR JSONL EVALUATION SUMMARY" in res_ok.stdout
    assert "mean=+0.5750" in res_ok.stdout
    assert out_report.exists()


# ---------------------------------------------------------------------------
# 3. Structured logging (`log_structured_event` & `_SafeConsoleStreamHandler`)
# ---------------------------------------------------------------------------


def test_log_structured_event_formatting_percent_safety_and_none_skipping(
    capture_rfc_llm_logs: pytest.LogCaptureFixture,
) -> None:
    log = get_pipeline_logger("test_structured")
    log_structured_event(
        log,
        logging.INFO,
        "pipeline_milestone",
        passed=True,
        failed=False,
        count=42,
        ratio=0.7500,
        omitted=None,
        empty_key_ignored=None,
        percent_val="100% %s %d done",
        path_val=Path("/tmp/example.scm"),
        tags=["a", "b"],
        meta={"k": 1},
    )

    matching = [rec for rec in capture_rfc_llm_logs.records if "pipeline_milestone" in rec.getMessage()]
    assert len(matching) == 1
    msg = matching[0].getMessage()
    assert msg.startswith("pipeline_milestone | ")
    assert "passed=true" in msg
    assert "failed=false" in msg
    assert "count=42" in msg
    assert "ratio=0.75" in msg
    assert "omitted=" not in msg
    assert 'percent_val="100% %s %d done"' in msg
    assert "path_val=/tmp/example.scm" in msg
    assert "tags=a,b" in msg
    assert 'meta="{\\"k\\":1}"' in msg

    # Event with zero non-None fields emits just the event name
    log_structured_event(log, logging.INFO, "bare_event", skipped=None)
    assert any(rec.getMessage() == "bare_event" for rec in capture_rfc_llm_logs.records)


def test_safe_console_stream_handler_resilience_when_stream_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handler = _SafeConsoleStreamHandler()
    record = logging.LogRecord(
        name="rfc_llm.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="resilient console log",
        args=(),
        exc_info=None,
    )

    # 1. Bound stream gets closed -> handler automatically follows live sys.stdout without raising!
    closed_buf = io.StringIO()
    closed_buf.close()
    live_stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdout", live_stdout)
    handler.stream = closed_buf
    handler.emit(record)
    assert "resilient console log" in live_stdout.getvalue()

    # 2. Switching to sys.stderr updates _use_stderr and writes to live sys.stderr
    live_stderr = io.StringIO()
    monkeypatch.setattr(sys, "stderr", live_stderr)
    handler.setStream(sys.stderr)
    assert handler._use_stderr is True
    handler.emit(record)
    assert "resilient console log" in live_stderr.getvalue()

    # 3. Even if live sys.stderr itself is closed, emit() silently returns without raising ValueError!
    closed_stderr = io.StringIO()
    closed_stderr.close()
    monkeypatch.setattr(sys, "stderr", closed_stderr)
    handler.emit(record)


# ---------------------------------------------------------------------------
# 4. `_log_repair_semantic_diff` in `main_pipeline_orchestrator.py`
# ---------------------------------------------------------------------------


def test_log_repair_semantic_diff_cosmetic_warning_and_structural_debug(
    capture_rfc_llm_logs: pytest.LogCaptureFixture,
) -> None:
    # Empty/None inputs return None cleanly
    assert _log_repair_semantic_diff("stage5_roletran", 1, 5, None, "(herald \"A\")") is None
    assert _log_repair_semantic_diff("stage5_roletran", 1, 5, "(herald \"A\")", "") is None

    base_scm = (
        '(herald "Test")\n'
        "(defprotocol p basic\n"
        "  (defrole init (vars (c chan) (n text)) (trace (send c n)) (uniq-orig n) (inputs c)))\n"
        '(defskeleton p (vars (c chan) (n text)) (defstrandmax init (c c) (n n)) (comment "v1"))\n'
    )
    cosmetic_scm = base_scm.replace('(comment "v1")', '(comment "v2 cosmetic only")')
    structural_scm = base_scm.replace("(inputs c)", "(inputs c n)")

    # 1. Cosmetic-only repair patch emits WARNING `<stage>_cosmetic_only_repair_patch`
    res_cosmetic = _log_repair_semantic_diff("stage5_roletran", 2, 10, base_scm, cosmetic_scm)
    assert res_cosmetic is not None
    assert res_cosmetic["has_structural_diff"] is False
    assert any(
        rec.levelno == logging.WARNING and "stage5_roletran_cosmetic_only_repair_patch" in rec.getMessage()
        for rec in capture_rfc_llm_logs.records
    )

    # 2. Structural repair patch emits DEBUG `<stage>_repair_semantic_diff` and NO cosmetic warning
    capture_rfc_llm_logs.clear()
    res_struct = _log_repair_semantic_diff("stage6_cpsa4", 3, 10, base_scm, structural_scm)
    assert res_struct is not None
    assert res_struct["has_structural_diff"] is True
    assert res_struct["diff_sexprs_count"] >= 1
    assert any(
        rec.levelno == logging.DEBUG
        and "stage6_cpsa4_repair_semantic_diff" in rec.getMessage()
        and "has_structural_diff=true" in rec.getMessage()
        for rec in capture_rfc_llm_logs.records
    )
    assert not any(
        rec.levelno == logging.WARNING and "cosmetic_only_repair_patch" in rec.getMessage()
        for rec in capture_rfc_llm_logs.records
    )
