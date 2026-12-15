"""Unit and integration tests for MITRE CPSA 4.4.9 extended toolchain wrappers.

Covers `mitre_toolchain_extras.py` (`cpsa4pp`, `cpsa4diff`, `cpsa4prot -e`, `cpsa4sas`),
`SystemEnvironmentConfig.resolve_mitre_binary` / `verify_extended_cpsa_toolchain`,
macro expansion inside `roletran_executability_gate.py`, SAS artifact wiring in
`mitre_build_orchestrator.py`, and SAS hydration in `trajectory_metadata_exporter.py`.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import stat
from pathlib import Path
from typing import Iterator

import pytest

from rfc_llm.code_generation.cpsa_scheme_emitter import emit_cpsa_scheme
from rfc_llm.intermediate_representation.protocol_syntax_tree import (
    CPSAProtocolSpecification,
)
from rfc_llm.system_config import SYSTEM_CONFIG
from rfc_llm.verification_engine.mitre_build_orchestrator import execute_mitre_make_build
from rfc_llm.verification_engine.mitre_toolchain_extras import (
    _parse_sas_defgoal,
    canonicalize_cpsa_scm,
    detect_algebra_from_cpsa_text,
    expand_cpsa_macros,
    extract_shape_analysis_sentences,
    parse_cpsa_scm_to_json,
    semantic_cpsa_diff,
)
from rfc_llm.verification_engine.roletran_executability_gate import verify_role_executability
from rfc_llm.verification_engine.trajectory_metadata_exporter import (
    write_trajectory_metadata_bundle,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
MITRE_EXAMPLES_DIR = REPO_ROOT / "refrences" / "cpsa_kb" / "03_examples_scm"

_MITRE_BINARIES_AVAILABLE = all(
    bin_path.exists()
    for bin_path in (
        SYSTEM_CONFIG.CPSA4_BIN,
        SYSTEM_CONFIG.CPSA4JSON_BIN,
        SYSTEM_CONFIG.CPSA4ROLETRAN_BIN,
        SYSTEM_CONFIG.CPSA4SHAPES_BIN,
        SYSTEM_CONFIG.CPSA4INIT_BIN,
        SYSTEM_CONFIG.CPSA4PP_BIN,
        SYSTEM_CONFIG.CPSA4DIFF_BIN,
        SYSTEM_CONFIG.CPSA4PROT_BIN,
        SYSTEM_CONFIG.CPSA4SAS_BIN,
        SYSTEM_CONFIG.CPSA4GOALSAT_BIN,
    )
)

_BASIC_NSL_SCM = """(herald "NSL Test Suite")

(defprotocol nsl basic
  (defrole init
    (vars (a b name) (n1 n2 text) (c chan))
    (trace
      (send c (enc n1 a (pubk b)))
      (recv c (enc n1 n2 b (pubk a)))
      (send c (enc n2 (pubk b))))
    (uniq-orig n1)
    (inputs c a b (pubk a) (pubk b) (privk a)))
  (defrole resp
    (vars (a b name) (n1 n2 text) (c chan))
    (trace
      (recv c (enc n1 a (pubk b)))
      (send c (enc n1 n2 b (pubk a)))
      (recv c (enc n2 (pubk b))))
    (uniq-orig n2)
    (inputs c a b (pubk a) (pubk b) (privk b))))

(defskeleton nsl
  (vars (a b name) (n1 n2 text) (c chan))
  (defstrandmax init (a a) (b b) (n1 n1) (n2 n2) (c c))
  (non-orig (privk a) (privk b))
  (comment "Initiator POV"))

(defskeleton nsl
  (vars (a b name) (n1 n2 text) (c chan))
  (defstrandmax init (a a) (b b) (n1 n1) (n2 n2) (c c))
  (deflistener n2)
  (non-orig (privk a) (privk b))
  (comment "Secrecy of n2"))
"""

_MACRO_PROTOCOL_SCM = """(herald "Macro Auth Protocol")

(defmacro (wrap_nonce n k)
  (enc "REQ" n k))

(defprotocol macro_auth basic
  (defrole init
    (vars (ch chan) (n text) (k akey))
    (trace
      (send ch (wrap_nonce n k))
      (recv ch n))
    (uniq-orig n)
    (inputs ch k)
    (outputs n))
  (defrole resp
    (vars (ch chan) (n text) (k akey))
    (trace
      (recv ch (wrap_nonce n k))
      (send ch n))
    (inputs ch (invk k))
    (outputs n)))

(defskeleton macro_auth
  (vars (ch chan) (n text) (k akey))
  (defstrandmax init (ch ch) (n n) (k k))
  (non-orig (invk k)))
"""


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
# 1. Binary resolution, extended toolchain verification, and algebra detection
# ---------------------------------------------------------------------------


def test_resolve_mitre_binary_edge_cases_and_configured_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert SYSTEM_CONFIG.resolve_mitre_binary("") is None
    assert SYSTEM_CONFIG.resolve_mitre_binary("   ") is None

    # Unknown binary resolves to None when not on PATH or ~/.cabal/bin
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert SYSTEM_CONFIG.resolve_mitre_binary("definitely_nonexistent_mitre_tool_xyz") is None

    # Configured executable file takes priority (supports both bare name and *_BIN alias)
    fake_pp = tmp_path / "cpsa4pp"
    fake_pp.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_pp.chmod(fake_pp.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(SYSTEM_CONFIG, "CPSA4PP_BIN", fake_pp)

    assert SYSTEM_CONFIG.resolve_mitre_binary("cpsa4pp") == fake_pp
    assert SYSTEM_CONFIG.resolve_mitre_binary("CPSA4PP_BIN") == fake_pp


def test_verify_extended_cpsa_toolchain_missing_and_present(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Simulate all extended binaries missing
    monkeypatch.setattr(type(SYSTEM_CONFIG), "resolve_mitre_binary", lambda self, _name: None)
    missing = SYSTEM_CONFIG.verify_extended_cpsa_toolchain()
    assert len(missing) == 5
    for expected_tool in ("cpsa4pp", "cpsa4diff", "cpsa4sas", "cpsa4prot", "cpsa4goalsat"):
        assert any(expected_tool in entry for entry in missing)

    # Simulate all extended binaries present
    fake_bin = tmp_path / "fake_bin"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    monkeypatch.setattr(type(SYSTEM_CONFIG), "resolve_mitre_binary", lambda self, _name: fake_bin)
    assert SYSTEM_CONFIG.verify_extended_cpsa_toolchain() == []


@pytest.mark.skipif(not _MITRE_BINARIES_AVAILABLE, reason="MITRE CPSA 4.4.9 binaries not installed")
def test_verify_extended_cpsa_toolchain_live() -> None:
    assert SYSTEM_CONFIG.verify_extended_cpsa_toolchain() == []
    for name in ("cpsa4pp", "cpsa4diff", "cpsa4prot", "cpsa4sas", "cpsa4goalsat"):
        resolved = SYSTEM_CONFIG.resolve_mitre_binary(name)
        assert resolved is not None and resolved.exists() and os.access(resolved, os.X_OK)


def test_detect_algebra_from_cpsa_text() -> None:
    assert detect_algebra_from_cpsa_text("") == "basic"
    assert detect_algebra_from_cpsa_text('(herald "NSL")\n(defprotocol nsl basic)') == "basic"
    assert (
        detect_algebra_from_cpsa_text(
            '; (algebra diffie-hellman)\n(herald "Mention diffie-hellman in string")\n(defprotocol p basic)'
        )
        == "basic"
    )
    assert (
        detect_algebra_from_cpsa_text('(herald "DH" (algebra diffie-hellman))\n(defprotocol p basic)')
        == "diffie-hellman"
    )
    assert (
        detect_algebra_from_cpsa_text('(herald "DH")\n(defprotocol sts diffie-hellman (defrole a))')
        == "diffie-hellman"
    )


# ---------------------------------------------------------------------------
# 2. canonicalize_cpsa_scm & parse_cpsa_scm_to_json (`cpsa4pp`)
# ---------------------------------------------------------------------------


def test_canonicalize_cpsa_scm_empty_and_missing_binary_fallback(
    monkeypatch: pytest.MonkeyPatch,
    capture_rfc_llm_logs: pytest.LogCaptureFixture,
) -> None:
    assert canonicalize_cpsa_scm("") == ("", False)
    assert canonicalize_cpsa_scm("   \n") == ("   \n", False)

    monkeypatch.setattr(type(SYSTEM_CONFIG), "resolve_mitre_binary", lambda self, _name: None)
    raw = '(herald "Test")\n(defprotocol p basic)\n'
    out, used_bin = canonicalize_cpsa_scm(raw)
    assert out == raw
    assert used_bin is False
    assert any(
        rec.levelno == logging.WARNING and "cpsa4pp binary not found" in rec.getMessage()
        for rec in capture_rfc_llm_logs.records
    )


@pytest.mark.skipif(not _MITRE_BINARIES_AVAILABLE, reason="MITRE CPSA 4.4.9 binaries not installed")
def test_canonicalize_cpsa_scm_live_formatting_banner_and_malformed_fallback(
    capture_rfc_llm_logs: pytest.LogCaptureFixture,
) -> None:
    messy = (
        ";;; [RFC-ID: RFC9999]\n"
        ";;; [PROTOCOL: nsl]\n\n"
        '(herald   "NSL")\n'
        "(defprotocol   nsl   basic\n"
        "  (defrole  init (vars (a name) (n text) (c chan)) (trace (send c n))))\n"
    )
    # 1. Preserve banner
    canon_keep, ok_keep = canonicalize_cpsa_scm(messy, preserve_header_banner=True)
    assert ok_keep is True
    assert canon_keep.startswith(";;; [RFC-ID: RFC9999]\n;;; [PROTOCOL: nsl]\n\n")
    assert "(defprotocol nsl basic" in canon_keep

    # Idempotence on canonicalized body
    canon_again, ok_again = canonicalize_cpsa_scm(canon_keep, preserve_header_banner=True)
    assert ok_again is True
    assert canon_again == canon_keep

    # 2. Strip banner when preserve_header_banner=False
    canon_strip, ok_strip = canonicalize_cpsa_scm(messy, preserve_header_banner=False)
    assert ok_strip is True
    assert ";;; [RFC-ID:" not in canon_strip
    assert '(herald "NSL")' in canon_strip

    # 3. Malformed syntax falls back cleanly and emits WARNING
    broken = "(defprotocol broken basic (defrole init"
    fallback_out, fallback_ok = canonicalize_cpsa_scm(broken)
    assert fallback_out == broken
    assert fallback_ok is False
    assert any(
        rec.levelno == logging.WARNING and "cpsa4pp canonicalization failed" in rec.getMessage()
        for rec in capture_rfc_llm_logs.records
    )


def test_parse_cpsa_scm_to_json_empty_and_missing_binary(
    monkeypatch: pytest.MonkeyPatch,
    capture_rfc_llm_logs: pytest.LogCaptureFixture,
) -> None:
    assert parse_cpsa_scm_to_json("") is None
    monkeypatch.setattr(type(SYSTEM_CONFIG), "resolve_mitre_binary", lambda self, _name: None)
    assert parse_cpsa_scm_to_json('(herald "T")') is None
    assert any(
        rec.levelno == logging.WARNING and "cpsa4pp binary not found" in rec.getMessage()
        for rec in capture_rfc_llm_logs.records
    )


@pytest.mark.skipif(not _MITRE_BINARIES_AVAILABLE, reason="MITRE CPSA 4.4.9 binaries not installed")
def test_parse_cpsa_scm_to_json_live_multi_form_and_malformed() -> None:
    forms = parse_cpsa_scm_to_json(_BASIC_NSL_SCM)
    assert isinstance(forms, list)
    assert len(forms) == 4
    heads = [f[0] for f in forms]
    assert heads == ["herald", "defprotocol", "defskeleton", "defskeleton"]

    # Malformed Scheme returns None cleanly
    assert parse_cpsa_scm_to_json("(herald \"unterminated") is None


# ---------------------------------------------------------------------------
# 3. semantic_cpsa_diff (`cpsa4diff` + `cpsa4pp --json` cross-check)
# ---------------------------------------------------------------------------


def test_semantic_cpsa_diff_missing_binary_fallback(
    monkeypatch: pytest.MonkeyPatch,
    capture_rfc_llm_logs: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(type(SYSTEM_CONFIG), "resolve_mitre_binary", lambda self, _name: None)

    scm_a = '(herald "A")\n(defskeleton p (vars (n text)) (defstrand init 1) (comment "c1"))\n'
    scm_b = '(herald "A")\n(defskeleton p (vars (n text)) (defstrand init 1) (comment "c2"))\n'
    scm_c = '(herald "A")\n(defskeleton p (vars (n text)) (defstrand init 2) (comment "c1"))\n'

    res_same = semantic_cpsa_diff(scm_a, scm_b, ignore_keywords=("comment",))
    assert res_same.used_binary is False
    assert res_same.has_structural_diff is False
    assert res_same.error is not None

    res_comment_sensitive = semantic_cpsa_diff(scm_a, scm_b, ignore_keywords=())
    assert res_comment_sensitive.used_binary is False
    assert res_comment_sensitive.has_structural_diff is True

    res_diff = semantic_cpsa_diff(scm_a, scm_c, ignore_keywords=("comment",))
    assert res_diff.used_binary is False
    assert res_diff.has_structural_diff is True
    assert res_diff.diff_sexprs_count >= 1
    assert any(
        rec.levelno == logging.WARNING and "cpsa4diff binary unavailable" in rec.getMessage()
        for rec in capture_rfc_llm_logs.records
    )


@pytest.mark.skipif(not _MITRE_BINARIES_AVAILABLE, reason="MITRE CPSA 4.4.9 binaries not installed")
def test_semantic_cpsa_diff_live_comment_skeleton_and_defprotocol() -> None:
    scm_comment_edit = _BASIC_NSL_SCM.replace(
        '(comment "Initiator POV")',
        '(comment "Updated cosmetic comment text only")',
    )
    # 1. Comment-only diff ignored with default ignore_keywords=("comment",)
    res_ignored = semantic_cpsa_diff(_BASIC_NSL_SCM, scm_comment_edit)
    assert res_ignored.used_binary is True
    assert res_ignored.has_structural_diff is False
    assert res_ignored.diff_sexprs_count == 0
    assert res_ignored.ignored_keywords == ["comment"]

    # 2. Comment-sensitive diff with ignore_keywords=() detects the comment change
    res_sensitive = semantic_cpsa_diff(_BASIC_NSL_SCM, scm_comment_edit, ignore_keywords=())
    assert res_sensitive.used_binary is True
    assert res_sensitive.has_structural_diff is True
    assert res_sensitive.diff_sexprs_count >= 1

    # 3. defskeleton structural diff (dropping non-orig from skeleton)
    scm_skel_mut = _BASIC_NSL_SCM.replace("(non-orig (privk a) (privk b))", "", 1)
    res_skel = semantic_cpsa_diff(_BASIC_NSL_SCM, scm_skel_mut)
    assert res_skel.used_binary is True
    assert res_skel.has_structural_diff is True
    assert res_skel.diff_sexprs_count >= 1

    # 4. defprotocol structural diff (identical defskeletons, mutated defrole inputs)
    scm_proto_mut = _BASIC_NSL_SCM.replace(
        "(inputs c a b (pubk a) (pubk b) (privk b))",
        "(inputs c a b (pubk a) (pubk b))",
    )
    res_proto = semantic_cpsa_diff(_BASIC_NSL_SCM, scm_proto_mut)
    assert res_proto.used_binary is True
    assert res_proto.has_structural_diff is True
    assert res_proto.diff_sexprs_count >= 1


# ---------------------------------------------------------------------------
# 4. expand_cpsa_macros (`cpsa4prot -e`) & roletran macro pre-expansion
# ---------------------------------------------------------------------------


def test_expand_cpsa_macros_passthrough_and_missing_binary(
    monkeypatch: pytest.MonkeyPatch,
    capture_rfc_llm_logs: pytest.LogCaptureFixture,
) -> None:
    # Pass-through when no (defmacro ...) is present (zero subprocess calls)
    out, did_expand = expand_cpsa_macros(_BASIC_NSL_SCM)
    assert out == _BASIC_NSL_SCM
    assert did_expand is False

    # Missing binary degrades gracefully with WARNING
    monkeypatch.setattr(type(SYSTEM_CONFIG), "resolve_mitre_binary", lambda self, _name: None)
    out2, did_expand2 = expand_cpsa_macros(_MACRO_PROTOCOL_SCM)
    assert out2 == _MACRO_PROTOCOL_SCM
    assert did_expand2 is False
    assert any(
        rec.levelno == logging.WARNING and "cpsa4prot binary not found" in rec.getMessage()
        for rec in capture_rfc_llm_logs.records
    )


@pytest.mark.skipif(not _MITRE_BINARIES_AVAILABLE, reason="MITRE CPSA 4.4.9 binaries not installed")
def test_expand_cpsa_macros_live_and_roletran_gate_integration(
    tmp_path: Path,
    capture_rfc_llm_logs: pytest.LogCaptureFixture,
) -> None:
    expanded, did_expand = expand_cpsa_macros(_MACRO_PROTOCOL_SCM)
    assert did_expand is True
    assert "(defmacro" not in expanded
    assert "(wrap_nonce" not in expanded
    assert '(enc "REQ" n k)' in expanded

    # Also verify real MITRE expand.scm expands cleanly
    mitre_expand = (MITRE_EXAMPLES_DIR / "expand.scm").read_text(encoding="utf-8")
    mitre_exp_out, mitre_did_expand = expand_cpsa_macros(mitre_expand)
    assert mitre_did_expand is True
    assert "(altenc" not in mitre_exp_out

    # End-to-end roletran gate expands (defmacro ...) automatically via cpsa4prot -e
    scm_file = tmp_path / "macro_auth.scm"
    scm_file.write_text(_MACRO_PROTOCOL_SCM, encoding="utf-8")
    rt_res = verify_role_executability(scm_file)
    assert rt_res.is_executable is True, f"Roletran failed on macro .scm: {rt_res.error_diagnostic}"
    assert rt_res.procedural_defproc_code is not None
    assert "(defproc init" in rt_res.procedural_defproc_code
    assert any(
        rec.levelno == logging.INFO and "Macros expanded via cpsa4prot -e prior to cpsa4roletran" in rec.getMessage()
        for rec in capture_rfc_llm_logs.records
    )


# ---------------------------------------------------------------------------
# 5. extract_shape_analysis_sentences (`cpsa4sas`), build orchestrator & exporter
# ---------------------------------------------------------------------------


def test_parse_sas_defgoal_all_conclusion_kinds_and_missing_binary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capture_rfc_llm_logs: pytest.LogCaptureFixture,
) -> None:
    # Unit-test coherent-logic SAS parser for (false), (exists ...), and (or ...)
    f_false = _parse_sas_defgoal(
        '(defgoal nsl (forall ((n text) (z z-0 strd)) '
        '(implies (and (p "init" z 3) (p "" z-0 1) (p "" "x" z-0 n)) (false))))',
        formula_index=0,
    )
    assert f_false.protocol_name == "nsl"
    assert f_false.conclusion_kind == "false_secrecy_or_impossible"
    assert f_false.has_listener_premise is True
    assert f_false.premise_roles == ["init"]
    assert set(f_false.forall_vars) == {"n", "z", "z-0"}

    f_exists = _parse_sas_defgoal(
        '(defgoal nsl (forall ((a b name) (z strd)) '
        '(implies (and (p "init" z 3)) (exists ((z-0 strd)) (p "resp" z-0 3)))))',
        formula_index=1,
    )
    assert f_exists.conclusion_kind == "single_shape_exists"
    assert f_exists.has_listener_premise is False
    assert "resp" in f_exists.summary

    f_or = _parse_sas_defgoal(
        '(defgoal proto (forall ((z strd)) '
        '(implies (p "init" z 2) (or (exists ((y strd)) (p "resp" y 2)) (exists ((w strd)) (p "init" w 2))))))',
        formula_index=2,
    )
    assert f_or.conclusion_kind == "disjunctive_or"
    assert "2 disjunctive" in f_or.summary

    # Missing trace file degrades cleanly
    missing_rep = extract_shape_analysis_sentences(tmp_path / "does_not_exist.txt")
    assert missing_rep.executed is False
    assert missing_rep.error is not None

    # Missing cpsa4sas binary degrades cleanly with WARNING
    dummy_trace = tmp_path / "dummy.txt"
    dummy_trace.write_text('(herald "DH" (algebra diffie-hellman))\n', encoding="utf-8")
    monkeypatch.setattr(type(SYSTEM_CONFIG), "resolve_mitre_binary", lambda self, _name: None)
    nobin_rep = extract_shape_analysis_sentences(dummy_trace, algebra=None)
    assert nobin_rep.executed is False
    assert nobin_rep.algebra == "diffie-hellman"
    assert "cpsa4sas binary not found" in (nobin_rep.error or "")
    assert any(
        rec.levelno == logging.WARNING and "cpsa4sas binary not found" in rec.getMessage()
        for rec in capture_rfc_llm_logs.records
    )


@pytest.mark.skipif(not _MITRE_BINARIES_AVAILABLE, reason="MITRE CPSA 4.4.9 binaries not installed")
def test_extract_sas_live_basic_and_diffie_hellman_and_build_hydration(
    tmp_path: Path,
    capture_rfc_llm_logs: pytest.LogCaptureFixture,
) -> None:
    # 1. Basic algebra build via mitre_build_orchestrator -> generates <stem>_sas.txt + sas_report
    basic_dir = tmp_path / "basic_run"
    basic_dir.mkdir()
    nsl_scm = basic_dir / "nsl_basic.scm"
    nsl_scm.write_text(_BASIC_NSL_SCM, encoding="utf-8")

    artifacts = execute_mitre_make_build(nsl_scm, output_directory=basic_dir, build_full_graph=False)
    assert artifacts.sas_txt_path is not None and artifacts.sas_txt_path.exists()
    assert artifacts.sas_txt_path.name == "nsl_basic_sas.txt"
    assert isinstance(artifacts.sas_report, dict)
    assert artifacts.sas_report["executed"] is True
    assert artifacts.sas_report["algebra"] == "basic"
    assert artifacts.sas_report["formulas_count"] >= 2

    kinds = {f["conclusion_kind"] for f in artifacts.sas_report["formulas"]}
    assert "false_secrecy_or_impossible" in kinds
    assert "single_shape_exists" in kinds

    # Direct extract_shape_analysis_sentences call writing explicit output_path
    explicit_sas_out = tmp_path / "explicit_out" / "custom_sas.txt"
    rep_basic = extract_shape_analysis_sentences(
        artifacts.trace_txt_path,
        algebra=None,
        output_path=explicit_sas_out,
    )
    assert rep_basic.executed is True
    assert rep_basic.algebra == "basic"
    assert explicit_sas_out.exists()
    assert rep_basic.sas_txt_path == str(explicit_sas_out)

    # 2. Trajectory exporter hydrates shape_analysis_sentences & shape_analysis_sentences_count
    traj_path = write_trajectory_metadata_bundle(
        output_dir=basic_dir,
        rfc_id="RFC9001",
        rfc_title="NSL SAS Hydration Test",
        protocol_name="nsl",
        participating_principals=["init", "resp"],
        selected_sections=["1"],
        verbatim_slice="NSL mutual authentication exchange.",
        duration_seconds=0.5,
        stage2_record={"initial_scm": _BASIC_NSL_SCM},
        stage5_record={"final_passed": True, "repair_attempts": []},
        stage6_record={"final_passed": True, "repair_attempts": []},
        final_spec=None,
        final_scm_path=artifacts.scm_path,
        trace_txt_path=artifacts.trace_txt_path,
        shapes_txt_path=artifacts.shapes_txt_path,
        solver_passed=True,
        goal_verification=artifacts.goal_verification,
        sas_report=artifacts.sas_report,
    )
    traj = json.loads(traj_path.read_text(encoding="utf-8"))
    assert traj["security_findings"]["shape_analysis_sentences_count"] == artifacts.sas_report["formulas_count"]
    assert len(traj["security_findings"]["shape_analysis_sentences"]) == artifacts.sas_report["formulas_count"]
    assert len(traj["final_verified_output"]["shape_analysis_sentences"]) == artifacts.sas_report["formulas_count"]
    assert traj["final_verified_output"]["sas_report"]["executed"] is True

    # 3. Diffie-Hellman algebra SAS extraction via real MITRE dh_group_sig.scm
    dh_dir = tmp_path / "dh_run"
    dh_dir.mkdir()
    dh_src = MITRE_EXAMPLES_DIR / "dh_group_sig.scm"
    dh_copy = dh_dir / "dh_group_sig.scm"
    dh_copy.write_text(dh_src.read_text(encoding="utf-8"), encoding="utf-8")

    import subprocess

    proc = subprocess.run(
        [str(SYSTEM_CONFIG.CPSA4_BIN), "+RTS", "-M256m", "-RTS", str(dh_copy)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0 and proc.stdout.strip()
    dh_trace = dh_dir / "dh_group_sig.txt"
    dh_trace.write_text(proc.stdout, encoding="utf-8")

    dh_sas_out = dh_dir / "dh_group_sig_sas.txt"
    rep_dh = extract_shape_analysis_sentences(dh_trace, algebra=None, output_path=dh_sas_out)
    assert rep_dh.executed is True
    assert rep_dh.algebra == "diffie-hellman"
    assert rep_dh.formulas_count >= 1
    assert dh_sas_out.exists()
    assert any(
        rec.levelno == logging.INFO and "cpsa4sas extracted" in rec.getMessage()
        for rec in capture_rfc_llm_logs.records
    )


@pytest.mark.skipif(not _MITRE_BINARIES_AVAILABLE, reason="MITRE CPSA 4.4.9 binaries not installed")
def test_emit_macro_spec_passes_roletran_and_build(tmp_path: Path) -> None:
    """Verifies a Pydantic IR spec with `defmacro` compiles cleanly via emit -> roletran -> make."""
    spec = CPSAProtocolSpecification.model_validate(
        {
            "protocol_name": "macro_ir_e2e",
            "message_algebra": "basic",
            "herald_comment": "Macro IR End-to-End",
            "macros": [
                {
                    "name": "tagged_enc",
                    "params": ["msg", "k"],
                    "body": ["enc", '"TAG_E2E"', "msg", "k"],
                },
            ],
            "roles": [
                {
                    "role_name": "init",
                    "variables": [
                        {"name": "ch", "sort": "chan"},
                        {"name": "n", "sort": "text"},
                        {"name": "k", "sort": "akey"},
                    ],
                    "trace": [
                        {"direction": "send", "channel": "ch", "message_term": ["tagged_enc", "n", "k"]},
                        {"direction": "recv", "channel": "ch", "message_term": "n"},
                    ],
                    "inputs": ["ch", "k"],
                    "unique_originating": ["n"],
                },
                {
                    "role_name": "resp",
                    "variables": [
                        {"name": "ch", "sort": "chan"},
                        {"name": "n", "sort": "text"},
                        {"name": "k", "sort": "akey"},
                    ],
                    "trace": [
                        {"direction": "recv", "channel": "ch", "message_term": ["tagged_enc", "n", "k"]},
                        {"direction": "send", "channel": "ch", "message_term": "n"},
                    ],
                    "inputs": ["ch", ["invk", "k"]],
                },
            ],
            "skeletons": [
                {
                    "protocol_name": "macro_ir_e2e",
                    "variables": [
                        {"name": "ch", "sort": "chan"},
                        {"name": "n", "sort": "text"},
                        {"name": "k", "sort": "akey"},
                    ],
                    "strands": [
                        {"role_name": "init", "variable_bindings": {"ch": "ch", "n": "n", "k": "k"}},
                    ],
                    "non_originating": [["invk", "k"]],
                },
            ],
        }
    )
    scm_path = emit_cpsa_scheme(spec, tmp_path)
    rt = verify_role_executability(scm_path)
    assert rt.is_executable is True
    artifacts = execute_mitre_make_build(scm_path, output_directory=tmp_path, build_full_graph=False)
    assert artifacts.shapes_count >= 1
    assert artifacts.sas_txt_path is not None and artifacts.sas_txt_path.exists()
