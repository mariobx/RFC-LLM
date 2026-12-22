"""Tests for the 4-zone per-protocol output layout and backwards compatibility with legacy flat runs."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from rfc_llm.code_generation.cpsa_scheme_emitter import emit_cpsa_scheme
from rfc_llm.document_ingestion.pdf_and_book_splitter import (
    _build_split_doc_id,
    _build_split_file_prefix,
)
from rfc_llm.document_ingestion.rfc_style_distiller import (
    synthesize_or_load_rfc_style_slice,
)
from rfc_llm.generate_think.dataset_builder import (
    _resolve_index_trajectory_path,
    discover_trajectories,
    materialize_protocol_bundle,
    update_metadata_index_with_think_file,
)
from rfc_llm.intermediate_representation.algebraic_sorts import CPSASortEnum
from rfc_llm.intermediate_representation.protocol_syntax_tree import (
    CPSAProtocolRole,
    CPSAProtocolSpecification,
    CPSAPreskeleton,
    CPSAStrandInstance,
    CPSATraceEvent,
    CPSAVariableDeclaration,
)
from rfc_llm.main_pipeline_orchestrator import run_rfc_translation_pipeline
from rfc_llm.pipeline_events import GLOBAL_EVENT_BUS, PipelineEventBus
from rfc_llm.verification_engine.mitre_build_orchestrator import (
    CPSABuildArtifacts,
    execute_mitre_make_build,
)
from rfc_llm.verification_engine.trajectory_metadata_exporter import (
    write_trajectory_metadata_bundle,
)
from rfc_llm.visualizer.server import hydrate_tab_payload
from rfc_llm.visualizer.think_server import (
    _classify_file_kind,
    hydrate_think_item,
    scan_think_items,
)

_MITRE_BINARIES_AVAILABLE = all(
    shutil.which(b) for b in ("cpsa4", "cpsa4roletran", "cpsa4goalsat", "cpsa4sas")
)


def _sample_spec(protocol_name: str = "clean_layout_proto") -> CPSAProtocolSpecification:
    return CPSAProtocolSpecification(
        protocol_name=protocol_name,
        herald_comment="Clean 4-Zone Layout Test Protocol",
        roles=[
            CPSAProtocolRole(
                role_name="init",
                variables=[
                    CPSAVariableDeclaration(name="ch", sort=CPSASortEnum.CHAN),
                    CPSAVariableDeclaration(name="n", sort=CPSASortEnum.TEXT),
                    CPSAVariableDeclaration(name="k", sort=CPSASortEnum.AKEY),
                ],
                trace=[
                    CPSATraceEvent(direction="send", channel="ch", message_term=["enc", "n", "k"]),
                    CPSATraceEvent(direction="recv", channel="ch", message_term="n"),
                ],
                inputs=["ch", "k"],
                outputs=["n"],
                unique_originating=["n"],
            ),
            CPSAProtocolRole(
                role_name="resp",
                variables=[
                    CPSAVariableDeclaration(name="ch", sort=CPSASortEnum.CHAN),
                    CPSAVariableDeclaration(name="n", sort=CPSASortEnum.TEXT),
                    CPSAVariableDeclaration(name="k", sort=CPSASortEnum.AKEY),
                ],
                trace=[
                    CPSATraceEvent(direction="recv", channel="ch", message_term=["enc", "n", "k"]),
                    CPSATraceEvent(direction="send", channel="ch", message_term="n"),
                ],
                inputs=["ch", ["invk", "k"]],
                outputs=["n"],
            ),
        ],
        skeletons=[
            CPSAPreskeleton(
                protocol_name=protocol_name,
                variables=[
                    CPSAVariableDeclaration(name="n", sort=CPSASortEnum.TEXT),
                    CPSAVariableDeclaration(name="k", sort=CPSASortEnum.AKEY),
                ],
                strands=[
                    CPSAStrandInstance(
                        role_name="init",
                        trace_length=2,
                        variable_bindings={"k": "k", "n": "n"},
                    ),
                ],
                non_originating=[["invk", "k"]],
                unique_originating=["n"],
                comment="Initiator Point of View",
            ),
        ],
    )


def _sample_trajectory(
    rfc_id: str,
    protocol_name: str,
    *,
    include_slices_in_metadata: bool = False,
) -> dict:
    meta: dict = {
        "rfc_id": rfc_id,
        "rfc_title": f"{protocol_name} Specification",
        "protocol_name": protocol_name,
        "algebra": "basic",
        "participating_principals": ["init", "resp"],
        "selected_sections": ["2"],
        "sliced_lines_count": 4,
    }
    if include_slices_in_metadata:
        meta["verbatim_rfc_slice"] = "INLINE VERBATIM"
        meta["debloated_rfc_slice"] = "INLINE DEBLOATED"
        meta["rfc_style_slice"] = "INLINE RFC STYLE"
    return {
        "schema_version": "1.0.0",
        "run_id": f"{protocol_name}_20261222T000000Z",
        "duration_seconds": 3.5,
        "rfc_metadata": meta,
        "stage2_initial_extraction": {
            "initial_ast": {"protocol_name": protocol_name, "roles": [{"role_name": "init"}]},
            "initial_scm": f"(herald {protocol_name})\n(defprotocol {protocol_name} basic)",
        },
        "stage5_preflight_gate": {
            "initial_passed": True,
            "final_passed": True,
            "total_attempts": 0,
            "repair_attempts": [],
        },
        "stage6_cpsa4_solver": {
            "initial_passed": True,
            "final_passed": True,
            "total_attempts": 0,
            "repair_attempts": [],
            "shapes_analysis_from_shapes_txt": {"total_realized_shapes": 1},
        },
        "quality_assessment": {"quality_tier": "GOLD"},
        "final_verified_output": {
            "final_scm_with_header": f";;; [RFC-ID: {rfc_id}]\n(herald {protocol_name})\n(defprotocol {protocol_name} basic)",
            "final_ast": {"protocol_name": protocol_name, "roles": [{"role_name": "init"}]},
        },
    }


def _sample_think_bundle(rfc_id: str, stem: str, target_format: str = "scm") -> dict:
    return {
        "schema_version": "1.0.0",
        "run_id": f"{stem}_20261222T000000Z",
        "rfc_id": rfc_id,
        "rfc_title": f"{stem} Specification",
        "protocol_name": stem,
        "algebra": "basic",
        "quality_tier": "GOLD",
        "synthesis_mode": "deterministic_ast_compiler",
        "synthesis_model": "deterministic",
        "source_trajectory_file": f"{stem}_trajectory.json",
        "target_format": target_format,
        "target_scm_file": f"{stem}.scm",
        "target_json_file": f"{stem}_spec.json" if target_format == "json" else None,
        "thinking_block": "<think>\nStep 1: analyze.\n</think>",
        "reasoning_steps": {"full_thinking_monologue": "Step 1: analyze."},
        "sft_messages": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "usr"},
            {"role": "assistant", "content": f"<think>\nStep 1\n</think>\n(herald {stem})"},
        ],
        "dpo_contrastive_pairs": [],
    }


def _create_4zone_protocol_dir(
    parent_dir: Path,
    folder_name: str,
    stem: str,
    rfc_id: str,
    *,
    include_think: bool = False,
    include_json_think: bool = False,
    include_events: bool = False,
    include_early_goals_scm: bool = False,
    include_slices_in_metadata: bool = False,
) -> Path:
    proto_dir = parent_dir / folder_name
    cpsa_dir = proto_dir / "cpsa"
    goals_dir = proto_dir / "security_goals"
    slices_dir = proto_dir / "slices"
    meta_dir = proto_dir / "metadata"
    for d in (cpsa_dir, goals_dir, slices_dir, meta_dir):
        d.mkdir(parents=True, exist_ok=True)

    (cpsa_dir / "Makefile").write_text("# makefile\n", encoding="utf-8")
    (cpsa_dir / "cpsa4.mk").write_text("# cpsa4.mk\n", encoding="utf-8")
    (cpsa_dir / "Make4.hs").write_text("-- Make4.hs\n", encoding="utf-8")
    (cpsa_dir / "cpsa4prolog.pl").write_text("% prolog\n", encoding="utf-8")
    (cpsa_dir / f"{stem}.scm").write_text(f"(herald {stem})\n(defprotocol {stem} basic)\n", encoding="utf-8")
    if include_early_goals_scm:
        # Alphabetically earlier than stem.scm to verify *_goals.scm exclusion
        (cpsa_dir / "aaa_goals.scm").write_text("(defgoal wrong)\n", encoding="utf-8")
    (cpsa_dir / f"{stem}.txt").write_text("(comment trace)\n", encoding="utf-8")
    (cpsa_dir / f"{stem}.xhtml").write_text("<html><body>full</body></html>", encoding="utf-8")
    (cpsa_dir / f"{stem}_shapes.txt").write_text("(defskeleton s (vars) (shape))\n", encoding="utf-8")
    (cpsa_dir / f"{stem}_shapes.xhtml").write_text("<html><body><svg>shapes</svg></body></html>", encoding="utf-8")

    (goals_dir / f"{stem}_goals.scm").write_text("(defgoal g)\n", encoding="utf-8")
    (goals_dir / f"{stem}_goals.txt").write_text("goals output\n", encoding="utf-8")
    (goals_dir / f"{stem}_goalsat.txt").write_text("satisfied\n", encoding="utf-8")
    (goals_dir / f"{stem}_sas.txt").write_text("(forall ())\n", encoding="utf-8")

    (slices_dir / "verbatim.txt").write_text(f"4ZONE VERBATIM {stem}", encoding="utf-8")
    (slices_dir / "debloated.txt").write_text(f"4ZONE DEBLOATED {stem}", encoding="utf-8")
    (slices_dir / "rfc_style.txt").write_text(f"4ZONE RFC STYLE {stem}", encoding="utf-8")

    traj_path = meta_dir / f"{stem}_trajectory.json"
    traj_path.write_text(
        json.dumps(_sample_trajectory(rfc_id, stem, include_slices_in_metadata=include_slices_in_metadata)),
        encoding="utf-8",
    )
    if include_events:
        evt = {
            "timestamp": 1.0,
            "event_type": "stage_started",
            "stage": 1,
            "stage_name": "Intake",
            "rfc_id": rfc_id,
            "tab_index": 1,
            "data": {},
        }
        (meta_dir / "events.jsonl").write_text(json.dumps(evt) + "\n", encoding="utf-8")
    if include_think:
        (meta_dir / f"{stem}_think.json").write_text(
            json.dumps(_sample_think_bundle(rfc_id, stem, target_format="scm")),
            encoding="utf-8",
        )
        (meta_dir / f"{stem}_train.txt").write_text(f"4ZONE TRAIN {stem}", encoding="utf-8")
        (meta_dir / f"{stem}_sft.jsonl").write_text(json.dumps({"stem": stem, "layout": "4zone"}) + "\n", encoding="utf-8")
    if include_json_think:
        (meta_dir / f"{stem}_think_json.json").write_text(
            json.dumps(_sample_think_bundle(rfc_id, stem, target_format="json")),
            encoding="utf-8",
        )
        (meta_dir / f"{stem}_json_train.txt").write_text(f"4ZONE JSON TRAIN {stem}", encoding="utf-8")
        (meta_dir / f"{stem}_json_sft.jsonl").write_text(json.dumps({"stem": stem, "fmt": "json"}) + "\n", encoding="utf-8")
        (meta_dir / f"{stem}_spec.json").write_text(json.dumps({"protocol_name": stem, "layout": "4zone"}), encoding="utf-8")

    (proto_dir / "run.log").write_text("log line\n", encoding="utf-8")
    return proto_dir


def _create_legacy_protocol_dir(
    parent_dir: Path,
    folder_name: str,
    stem: str,
    rfc_id: str,
    *,
    include_think: bool = False,
    include_json_think: bool = False,
    include_events: bool = False,
    include_early_goals_scm: bool = False,
) -> Path:
    proto_dir = parent_dir / folder_name
    slices_dir = proto_dir / f"{stem}_slices"
    slices_dir.mkdir(parents=True, exist_ok=True)

    (proto_dir / f"{stem}.scm").write_text(f"(herald {stem})\n(defprotocol {stem} basic)\n", encoding="utf-8")
    if include_early_goals_scm:
        (proto_dir / "aaa_goals.scm").write_text("(defgoal wrong)\n", encoding="utf-8")
    (proto_dir / f"{stem}.xhtml").write_text("<html><body>legacy full</body></html>", encoding="utf-8")
    (proto_dir / f"{stem}_shapes.xhtml").write_text("<html><body><svg>legacy shapes</svg></body></html>", encoding="utf-8")

    (proto_dir / "verbatim_slice.txt").write_text(f"LEGACY VERBATIM {stem}", encoding="utf-8")
    (slices_dir / f"{stem}__verbatim.txt").write_text(f"LEGACY VERBATIM {stem}", encoding="utf-8")
    (slices_dir / f"{stem}__debloated.txt").write_text(f"LEGACY DEBLOATED {stem}", encoding="utf-8")
    (slices_dir / f"{stem}__rfc_style.txt").write_text(f"LEGACY RFC STYLE {stem}", encoding="utf-8")

    (proto_dir / f"{stem}_trajectory.json").write_text(
        json.dumps(_sample_trajectory(rfc_id, stem, include_slices_in_metadata=False)),
        encoding="utf-8",
    )
    if include_events:
        evt = {
            "timestamp": 2.0,
            "event_type": "stage_started",
            "stage": 1,
            "stage_name": "Legacy Intake",
            "rfc_id": rfc_id,
            "tab_index": 1,
            "data": {},
        }
        (proto_dir / "events.jsonl").write_text(json.dumps(evt) + "\n", encoding="utf-8")
    if include_think:
        (proto_dir / f"{stem}_think.json").write_text(
            json.dumps(_sample_think_bundle(rfc_id, stem, target_format="scm")),
            encoding="utf-8",
        )
        (proto_dir / f"{stem}_train.txt").write_text(f"LEGACY TRAIN {stem}", encoding="utf-8")
        (proto_dir / f"{stem}_sft.jsonl").write_text(json.dumps({"stem": stem, "layout": "legacy"}) + "\n", encoding="utf-8")
    if include_json_think:
        (proto_dir / f"{stem}_think_json.json").write_text(
            json.dumps(_sample_think_bundle(rfc_id, stem, target_format="json")),
            encoding="utf-8",
        )
        (proto_dir / f"{stem}_json_train.txt").write_text(f"LEGACY JSON TRAIN {stem}", encoding="utf-8")
        (proto_dir / f"{stem}_json_sft.jsonl").write_text(json.dumps({"stem": stem, "fmt": "json"}) + "\n", encoding="utf-8")
        (proto_dir / f"{stem}_spec.json").write_text(json.dumps({"protocol_name": stem, "layout": "legacy"}), encoding="utf-8")

    return proto_dir


@pytest.mark.skipif(not _MITRE_BINARIES_AVAILABLE, reason="MITRE CPSA binaries not installed")
def test_full_4zone_layout_execute_mitre_make_build_and_trajectory_bundle(tmp_path: Path):
    """Live MITRE build + trajectory export populates cpsa/, security_goals/, slices/, metadata/ cleanly."""
    proto_dir = tmp_path / "run_2026-12-22_00-00-00" / "clean_layout_proto"
    cpsa_dir = proto_dir / "cpsa"
    goals_dir = proto_dir / "security_goals"
    slices_dir = proto_dir / "slices"
    meta_dir = proto_dir / "metadata"
    for d in (cpsa_dir, goals_dir, slices_dir, meta_dir):
        d.mkdir(parents=True, exist_ok=True)

    spec = _sample_spec("clean_layout_proto")
    scm_path = emit_cpsa_scheme(spec, cpsa_dir)
    stem = scm_path.stem

    artifacts = execute_mitre_make_build(
        scm_path=scm_path,
        output_directory=cpsa_dir,
        security_goals_dir=goals_dir,
        spec_security_goals=spec.spec_security_goals,
    )

    (slices_dir / "verbatim.txt").write_text("1. Handshake\nInit sends encrypted nonce.", encoding="utf-8")
    (slices_dir / "debloated.txt").write_text("1. Handshake\nInit sends encrypted nonce.", encoding="utf-8")

    traj_path = write_trajectory_metadata_bundle(
        output_dir=proto_dir,
        rfc_id="RFC 9997",
        rfc_title="Clean Layout Test",
        protocol_name=spec.protocol_name,
        participating_principals=["init", "resp"],
        selected_sections=["1"],
        verbatim_slice="1. Handshake\nInit sends encrypted nonce.",
        duration_seconds=1.2,
        stage2_record={"initial_ast": spec.model_dump(), "initial_scm": scm_path.read_text(encoding="utf-8")},
        stage5_record={"initial_passed": True, "final_passed": True, "total_attempts": 0, "repair_attempts": []},
        stage6_record={"initial_passed": True, "final_passed": True, "total_attempts": 0, "repair_attempts": []},
        final_spec=spec,
        final_scm_path=artifacts.scm_path,
        trace_txt_path=artifacts.trace_txt_path,
        shapes_txt_path=artifacts.shapes_txt_path,
        solver_passed=True,
        goal_verification=artifacts.goal_verification,
        sas_report=artifacts.sas_report,
        metadata_dir=meta_dir,
        security_goals_dir=goals_dir,
    )

    # cpsa/ contains Makefile, cpsa4.mk, Make4.hs, cpsa4prolog.pl, and core solver artifacts
    for name in (
        "Makefile",
        "cpsa4.mk",
        "Make4.hs",
        "cpsa4prolog.pl",
        f"{stem}.scm",
        f"{stem}.txt",
        f"{stem}.xhtml",
        f"{stem}_shapes.txt",
        f"{stem}_shapes.xhtml",
    ):
        assert (cpsa_dir / name).is_file(), f"Missing {name} in cpsa/"

    # security_goals/ contains defgoal + goalsat + sas outputs
    for name in (
        f"{stem}_goals.scm",
        f"{stem}_goals.txt",
        f"{stem}_goalsat.txt",
        f"{stem}_sas.txt",
    ):
        assert (goals_dir / name).is_file(), f"Missing {name} in security_goals/"

    # metadata/ contains trajectory JSON
    assert traj_path == meta_dir / f"{stem}_trajectory.json"
    assert traj_path.is_file()

    # Zero top-level duplicates or legacy *_slices/ directories
    assert not (proto_dir / "verbatim_slice.txt").exists()
    assert not list(proto_dir.glob("*_slices"))
    assert {p.name for p in proto_dir.iterdir()} == {"cpsa", "security_goals", "slices", "metadata"}


@pytest.mark.parametrize(
    ("org", "doc_id_base", "expected"),
    [
        ("ccsds", "ccsds_355_0_b_2", "ccsds_355_0_b_2"),
        ("ietf", "rfc8446", "ietf_rfc8446"),
        ("3gpp", "3gpp_ts_33_501", "3gpp_ts_33_501"),
    ],
)
def test_build_split_file_prefix_deduplicates_org(org: str, doc_id_base: str, expected: str):
    assert _build_split_file_prefix(org, doc_id_base) == expected


def test_build_split_doc_id_deduplicates_org():
    assert _build_split_doc_id("CCSDS", "CCSDS_355.0-B-2") == "CCSDS_355.0-B-2"
    assert _build_split_doc_id("CCSDS", "CCSDS_355.0-B-2", suffix="otar") == "CCSDS_355.0-B-2-otar"
    assert _build_split_doc_id("ietf", "rfc8446") == "ietf-rfc8446"
    assert _build_split_doc_id("ietf", "rfc8446", suffix="tls13") == "ietf-rfc8446-tls13"


def test_rfc_style_distiller_writes_slices_dir_without_overwriting_existing(tmp_path: Path):
    cache_dir = tmp_path / "paired_slices"
    run_out = tmp_path / "run_1" / "ccsds_355"
    slices_dir = run_out / "slices"
    slices_dir.mkdir(parents=True)

    sentinel_verbatim = "EXISTING VERBATIM SENTINEL"
    sentinel_debloated = "EXISTING DEBLOATED SENTINEL"
    (slices_dir / "verbatim.txt").write_text(sentinel_verbatim, encoding="utf-8")
    (slices_dir / "debloated.txt").write_text(sentinel_debloated, encoding="utf-8")

    src_file = tmp_path / "ccsds_355.txt"
    verbatim = "CCSDS 355.0-B-2\n4.1 OTAR\nInitiator sends nonce N and key K.\n" * 10
    src_file.write_text(verbatim, encoding="utf-8")

    fake_resp = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="```text\n1. OTAR\nI -> R: N, K\n```"))],
        usage=SimpleNamespace(prompt_tokens=100, completion_tokens=30, total_tokens=130),
    )

    with patch("rfc_llm.document_ingestion.rfc_style_distiller.litellm.completion", return_value=fake_resp):
        _, meta = synthesize_or_load_rfc_style_slice(
            stem="ccsds_355_0_b_2__otar",
            doc_id="CCSDS-355.0-B-2",
            protocol_name="OTAR",
            verbatim_slice=verbatim,
            source_file=src_file,
            selected_sections=["4.1"],
            run_output_dir=run_out,
            paired_dir=cache_dir,
            model="nous/anthropic/claude-haiku-5.5",
        )

    stem = meta["stem"]
    assert (slices_dir / "rfc_style.txt").is_file()
    assert (slices_dir / "verbatim.txt").read_text(encoding="utf-8") == sentinel_verbatim
    assert (slices_dir / "debloated.txt").read_text(encoding="utf-8") == sentinel_debloated
    assert not (run_out / f"{stem}_slices").exists()
    assert not (run_out / "verbatim_slice.txt").exists()
    assert not (run_out / f"{stem}__rfc_style.txt").exists()
    assert (cache_dir / stem / f"{stem}__verbatim.txt").is_file()
    assert (cache_dir / stem / f"{stem}__debloated.txt").is_file()
    assert (cache_dir / stem / f"{stem}__rfc_style.txt").is_file()


@pytest.mark.parametrize("layout", ["4zone", "legacy"])
def test_event_bus_load_run_from_disk_and_hydrate_tab_both_layouts(tmp_path: Path, layout: str):
    run_dir = tmp_path / f"run_{layout}"
    run_dir.mkdir(parents=True)
    stem = "tls13_proto"
    if layout == "4zone":
        proto_dir = _create_4zone_protocol_dir(
            run_dir, "rfc8446", stem, "RFC 8446", include_events=True, include_early_goals_scm=True
        )
        stale_traj = f"/remote/other_host/run/rfc8446/metadata/{stem}_trajectory.json"
        expected_prefix = "4ZONE"
        expected_scm = proto_dir / "cpsa" / f"{stem}.scm"
        expected_shapes = proto_dir / "cpsa" / f"{stem}_shapes.xhtml"
    else:
        proto_dir = _create_legacy_protocol_dir(
            run_dir, "rfc8446", stem, "RFC 8446", include_events=True, include_early_goals_scm=True
        )
        stale_traj = f"/remote/other_host/run/rfc8446/{stem}_trajectory.json"
        expected_prefix = "LEGACY"
        expected_scm = proto_dir / f"{stem}.scm"
        expected_shapes = proto_dir / f"{stem}_shapes.xhtml"

    # Case 1: Single protocol directory directly
    bus = PipelineEventBus()
    ov_single = bus.load_run_from_disk(proto_dir)
    assert len(ov_single["accepted_tabs"]) == 1
    tab = ov_single["accepted_tabs"][0]
    assert Path(tab["rfc_dir"]) == proto_dir.resolve()
    assert Path(tab["rfc_dir"]).name != "metadata"
    assert Path(tab["scm_path"]) == expected_scm.resolve()
    assert Path(tab["shapes_xhtml"]) == expected_shapes.resolve()

    # Case 2: Direct trajectory file
    traj_file = (proto_dir / "metadata" / f"{stem}_trajectory.json") if layout == "4zone" else (proto_dir / f"{stem}_trajectory.json")
    bus2 = PipelineEventBus()
    ov_traj = bus2.load_run_from_disk(traj_file)
    assert len(ov_traj["accepted_tabs"]) == 1
    assert Path(ov_traj["accepted_tabs"][0]["rfc_dir"]) == proto_dir.resolve()

    # Case 3: Run directory WITHOUT metadata_index.json
    bus3 = PipelineEventBus()
    ov_no_idx = bus3.load_run_from_disk(run_dir)
    assert len(ov_no_idx["accepted_tabs"]) == 1
    assert Path(ov_no_idx["accepted_tabs"][0]["rfc_dir"]) == proto_dir.resolve()

    # Case 4: Run directory WITH metadata_index.json containing stale remote paths + metadata dir
    index_payload = {
        "schema_version": "1.0.0",
        "run_directory": "/remote/other_host/run",
        "runs": [
            {
                "tab_index": 1,
                "rfc_id": "RFC 8446",
                "protocol_name": stem,
                "is_eligible": True,
                "build_successful": True,
                "quality_tier": "GOLD",
                "rfc_directory": "/remote/other_host/run/rfc8446/metadata" if layout == "4zone" else "/remote/other_host/run/rfc8446",
                "metadata_json_file": stale_traj,
            }
        ],
    }
    (run_dir / "metadata_index.json").write_text(json.dumps(index_payload), encoding="utf-8")
    bus4 = PipelineEventBus()
    ov_with_idx = bus4.load_run_from_disk(run_dir)
    assert len(ov_with_idx["accepted_tabs"]) == 1
    tab_idx = ov_with_idx["accepted_tabs"][0]
    assert Path(tab_idx["rfc_dir"]) == proto_dir.resolve()
    assert Path(tab_idx["rfc_dir"]).name != "metadata"

    # Verify hydrate_tab_payload resolves slices, events, and shapes_xhtml from disk
    hydrated = hydrate_tab_payload(tab_idx)
    assert hydrated["verbatim_slice"] == f"{expected_prefix} VERBATIM {stem}"
    assert hydrated["debloated_slice"] == f"{expected_prefix} DEBLOATED {stem}"
    assert hydrated["rfc_style_slice"] == f"{expected_prefix} RFC STYLE {stem}"
    assert Path(hydrated["shapes_xhtml"]) == expected_shapes.resolve()
    assert len(hydrated["events"]) >= 1
    assert hydrated["events"][0]["event_type"] == "stage_started"


@pytest.mark.parametrize("layout", ["4zone", "legacy"])
def test_scan_and_hydrate_think_items_both_layouts(tmp_path: Path, layout: str):
    run_dir = tmp_path / f"think_{layout}"
    stem = "ikev2_proto"
    if layout == "4zone":
        proto_dir = _create_4zone_protocol_dir(
            run_dir,
            "rfc7296",
            stem,
            "RFC 7296",
            include_think=True,
            include_json_think=True,
            include_early_goals_scm=True,
        )
        expected_prefix = "4ZONE"
        expected_scm = proto_dir / "cpsa" / f"{stem}.scm"
        expected_shapes = proto_dir / "cpsa" / f"{stem}_shapes.xhtml"
    else:
        proto_dir = _create_legacy_protocol_dir(
            run_dir,
            "rfc7296",
            stem,
            "RFC 7296",
            include_think=True,
            include_json_think=True,
            include_early_goals_scm=True,
        )
        expected_prefix = "LEGACY"
        expected_scm = proto_dir / f"{stem}.scm"
        expected_shapes = proto_dir / f"{stem}_shapes.xhtml"

    items = scan_think_items([run_dir])
    assert len(items) == 2
    by_fmt = {it["target_format"]: it for it in items}
    assert set(by_fmt) == {"scm", "json"}

    for fmt, summary in by_fmt.items():
        assert Path(summary["protocol_dir"]) == proto_dir.resolve()
        assert Path(summary["scm_path"]) == expected_scm.resolve()
        assert "aaa_goals.scm" not in summary["scm_path"]
        assert Path(summary["shapes_xhtml_path"]) == expected_shapes.resolve()

        hydrated = hydrate_think_item(summary)
        assert hydrated["verbatim_slice"] == f"{expected_prefix} VERBATIM {stem}"
        assert hydrated["debloated_slice"] == f"{expected_prefix} DEBLOATED {stem}"
        assert hydrated["rfc_style_slice"] == f"{expected_prefix} RFC STYLE {stem}"
        assert hydrated["shapes_xhtml_url"] is not None
        assert hydrated["full_xhtml_url"] is not None

        if fmt == "scm":
            assert hydrated["training_file_text"] == f"{expected_prefix} TRAIN {stem}"
            assert json.loads(hydrated["sft_jsonl_line"])["layout"] == layout
        else:
            assert hydrated["training_file_text"] == f"{expected_prefix} JSON TRAIN {stem}"
            assert json.loads(hydrated["sft_jsonl_line"])["fmt"] == "json"
            assert json.loads(hydrated["target_json_code"])["layout"] == layout


def test_classify_file_kind_4zone_paths():
    assert _classify_file_kind("security_goals/foo_goals.scm") == "goals_scm"
    assert _classify_file_kind("security_goals/foo_goals.txt") == "goals_txt"
    assert _classify_file_kind("security_goals/foo_goalsat.txt") == "goalsat_txt"
    assert _classify_file_kind("security_goals/foo_sas.txt") == "sas_txt"
    assert _classify_file_kind("cpsa/foo.scm") == "scm"
    assert _classify_file_kind("cpsa/foo_shapes.xhtml") == "shapes_xhtml"
    assert _classify_file_kind("cpsa/foo.xhtml") == "xhtml"
    assert _classify_file_kind("cpsa/foo_shapes.txt") == "shapes_txt"
    assert _classify_file_kind("cpsa/Makefile") == "build"
    assert _classify_file_kind("cpsa/cpsa4.mk") == "build"
    assert _classify_file_kind("cpsa/Make4.hs") == "build"
    assert _classify_file_kind("cpsa/cpsa4prolog.pl") == "build"
    assert _classify_file_kind("slices/verbatim.txt") == "slice"
    assert _classify_file_kind("slices/debloated.txt") == "slice"
    assert _classify_file_kind("slices/rfc_style.txt") == "slice"
    assert _classify_file_kind("metadata/foo_trajectory.json") == "trajectory"
    assert _classify_file_kind("metadata/foo_think.json") == "think"
    assert _classify_file_kind("metadata/events.jsonl") == "log"


def test_dataset_builder_discovery_remap_dedup_and_bundle_materialization(tmp_path: Path):
    run_dir = tmp_path / "run_mixed"
    proto_4zone = _create_4zone_protocol_dir(
        run_dir,
        "proto_a",
        "shared_stem",
        "RFC 1001",
        include_think=True,
        include_json_think=True,
    )
    proto_4zone_b = _create_4zone_protocol_dir(
        run_dir,
        "proto_b",
        "shared_stem",
        "RFC 1002",
        include_think=False,
    )
    proto_legacy = _create_legacy_protocol_dir(
        run_dir,
        "proto_c",
        "legacy_stem",
        "RFC 1003",
        include_think=False,
    )

    # _resolve_index_trajectory_path handles remote 4-zone, remote legacy, and cross-layout remaps
    assert (
        _resolve_index_trajectory_path(
            "/remote/host/run/proto_a/metadata/shared_stem_trajectory.json",
            run_dir,
        )
        == (proto_4zone / "metadata" / "shared_stem_trajectory.json").resolve()
    )
    assert (
        _resolve_index_trajectory_path(
            "/remote/host/run/proto_a/shared_stem_trajectory.json",
            run_dir,
        )
        == (proto_4zone / "metadata" / "shared_stem_trajectory.json").resolve()
    )
    assert (
        _resolve_index_trajectory_path(
            "/remote/host/run/proto_c/legacy_stem_trajectory.json",
            run_dir,
        )
        == (proto_legacy / "legacy_stem_trajectory.json").resolve()
    )

    # discover_trajectories works on run dir (no index), single 4-zone dir, single legacy dir, and direct file
    disc_run = discover_trajectories([run_dir])
    assert len(disc_run) == 3

    disc_single_4z = discover_trajectories([proto_4zone])
    assert len(disc_single_4z) == 1
    assert disc_single_4z[0][0] == (proto_4zone / "metadata" / "shared_stem_trajectory.json").resolve()
    # Without metadata_index.json in parent, inferred root stays at protocol dir
    assert disc_single_4z[0][1] == proto_4zone.resolve()

    disc_single_legacy = discover_trajectories([proto_legacy])
    assert len(disc_single_legacy) == 1
    assert disc_single_legacy[0][0] == (proto_legacy / "legacy_stem_trajectory.json").resolve()
    assert disc_single_legacy[0][1] == proto_legacy.resolve()

    disc_file_4z = discover_trajectories([proto_4zone / "metadata" / "shared_stem_trajectory.json"])
    assert len(disc_file_4z) == 1
    assert disc_file_4z[0][1] == run_dir.resolve()

    # update_metadata_index_with_think_file does NOT collide when 2 protocols both have metadata/shared_stem_trajectory.json
    traj_a = proto_4zone / "metadata" / "shared_stem_trajectory.json"
    traj_b = proto_4zone_b / "metadata" / "shared_stem_trajectory.json"
    think_a = proto_4zone / "metadata" / "shared_stem_think.json"
    (run_dir / "metadata_index.json").write_text(
        json.dumps(
            {
                "runs": [
                    {"rfc_id": "RFC 1001", "metadata_json_file": str(traj_a)},
                    {"rfc_id": "RFC 1002", "metadata_json_file": str(traj_b)},
                ]
            }
        ),
        encoding="utf-8",
    )
    disc_single_4z_with_idx = discover_trajectories([proto_4zone])
    assert len(disc_single_4z_with_idx) == 1
    assert disc_single_4z_with_idx[0][1] == run_dir.resolve()
    disc_run_with_idx = discover_trajectories([run_dir])
    assert len(disc_run_with_idx) == 3

    update_metadata_index_with_think_file(run_dir, traj_a, think_a, target_format="scm")
    idx_after = json.loads((run_dir / "metadata_index.json").read_text(encoding="utf-8"))
    assert idx_after["runs"][0]["think_json_file"] == str(think_a.resolve())
    assert "think_json_file" not in idx_after["runs"][1]

    # materialize_protocol_bundle copies all 4 zones cleanly and strips cross-format Phase 3 files inside metadata/
    bundle_scm_root = tmp_path / "bundle_scm"
    dest_scm = materialize_protocol_bundle(
        rfc_dir=proto_4zone,
        think_json_path=None,
        bundle_root=bundle_scm_root,
        folder_name="proto_a",
        target_format="scm",
    )
    for zone in ("cpsa", "security_goals", "slices", "metadata"):
        assert (dest_scm / zone).is_dir()
    assert (dest_scm / "cpsa" / "shared_stem.scm").is_file()
    assert (dest_scm / "security_goals" / "shared_stem_sas.txt").is_file()
    assert (dest_scm / "slices" / "verbatim.txt").is_file()
    assert (dest_scm / "metadata" / "shared_stem_trajectory.json").is_file()
    assert (dest_scm / "metadata" / "shared_stem_think.json").is_file()
    assert (dest_scm / "metadata" / "shared_stem_train.txt").is_file()
    assert (dest_scm / "metadata" / "shared_stem_sft.jsonl").is_file()
    assert not (dest_scm / "metadata" / "shared_stem_think_json.json").exists()
    assert not (dest_scm / "metadata" / "shared_stem_json_train.txt").exists()
    assert not (dest_scm / "metadata" / "shared_stem_json_sft.jsonl").exists()

    bundle_json_root = tmp_path / "bundle_json"
    dest_json = materialize_protocol_bundle(
        rfc_dir=proto_4zone,
        think_json_path=None,
        bundle_root=bundle_json_root,
        folder_name="proto_a",
        target_format="json",
    )
    assert (dest_json / "metadata" / "shared_stem_trajectory.json").is_file()
    assert (dest_json / "metadata" / "shared_stem_spec.json").is_file()
    for skipped in (
        "shared_stem_think.json",
        "shared_stem_train.txt",
        "shared_stem_sft.jsonl",
        "shared_stem_think_json.json",
        "shared_stem_json_train.txt",
        "shared_stem_json_sft.jsonl",
    ):
        assert not (dest_json / "metadata" / skipped).exists()


@pytest.mark.parametrize("layout", ["4zone", "legacy"])
@pytest.mark.parametrize("use_rfc_style", [False, True])
def test_orchestrator_resume_checkpoint_both_layouts_mocked(tmp_path: Path, layout: str, use_rfc_style: bool):
    """Resume checkpoint skips Stage 1c/1d/2 LLM calls for both 4-zone and legacy flat checkpoints
    and emits outputs strictly into the 4-zone layout with zero top-level slice duplicates.
    """
    GLOBAL_EVENT_BUS.clear()
    spec = _sample_spec("resume_proto")
    rfc_source = tmp_path / "rfc9998.txt"
    rfc_source.write_text(
        "Request for Comments: 9998\nCategory: Standards Track\n\n"
        "                    Resumable Protocol Specification\n\n"
        "1. Handshake\n   Alice and Bob exchange nonces.\n",
        encoding="utf-8",
    )
    run_root = tmp_path / f"run_{layout}_{int(use_rfc_style)}"
    rfc_out = run_root / "rfc9998"
    ckpt_payload = json.dumps(
        {
            "rfc_id": "RFC 9998",
            "protocol_title": "Resumable Protocol Specification",
            "final_protocol_name": "resume_proto",
            "participating_principals": ["init", "resp"],
            "intake_rationale": "Interactive cryptographic handshake.",
            "target_sections": ["1"],
        }
    )
    slice_text = "1. Handshake\n   Alice and Bob exchange nonces.\n"

    if layout == "4zone":
        (rfc_out / "slices").mkdir(parents=True, exist_ok=True)
        (rfc_out / "metadata").mkdir(parents=True, exist_ok=True)
        (rfc_out / "slices" / "verbatim.txt").write_text(slice_text, encoding="utf-8")
        (rfc_out / "metadata" / "intake_checkpoint.json").write_text(ckpt_payload, encoding="utf-8")
        (rfc_out / "metadata" / "initial_ast.json").write_text(spec.model_dump_json(indent=2), encoding="utf-8")
    else:
        rfc_out.mkdir(parents=True, exist_ok=True)
        (rfc_out / "verbatim_slice.txt").write_text(slice_text, encoding="utf-8")
        (rfc_out / "intake_checkpoint.json").write_text(ckpt_payload, encoding="utf-8")
        (rfc_out / "initial_ast.json").write_text(spec.model_dump_json(indent=2), encoding="utf-8")

    observed_dirs: dict = {}

    def _fake_emit(protocol_ast, output_dir):
        observed_dirs["emit_dir"] = Path(output_dir)
        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)
        scm = out / f"{protocol_ast.protocol_name}.scm"
        scm.write_text(f"(herald {protocol_ast.protocol_name})\n(defprotocol {protocol_ast.protocol_name} basic)\n", encoding="utf-8")
        return scm

    def _fake_roletran(*, protocol_ast, scm_path, target_output_dir, **kwargs):
        observed_dirs["roletran_dir"] = Path(target_output_dir)
        return (
            protocol_ast,
            scm_path,
            SimpleNamespace(is_executable=True),
            {"validator_binary": "cpsa4roletran", "initial_passed": True, "final_passed": True, "total_attempts": 0, "repair_attempts": []},
        )

    def _fake_solver(*, protocol_ast, scm_path, target_output_dir, security_goals_dir=None, **kwargs):
        observed_dirs["solver_dir"] = Path(target_output_dir)
        observed_dirs["goals_dir"] = Path(security_goals_dir) if security_goals_dir else None
        cpsa_d = Path(target_output_dir)
        goals_d = Path(security_goals_dir) if security_goals_dir else cpsa_d
        cpsa_d.mkdir(parents=True, exist_ok=True)
        goals_d.mkdir(parents=True, exist_ok=True)
        stem = scm_path.stem
        trace_txt = cpsa_d / f"{stem}.txt"
        shapes_txt = cpsa_d / f"{stem}_shapes.txt"
        full_xhtml = cpsa_d / f"{stem}.xhtml"
        shapes_xhtml = cpsa_d / f"{stem}_shapes.xhtml"
        trace_txt.write_text("(comment trace)\n", encoding="utf-8")
        shapes_txt.write_text("(defskeleton s (vars) (shape))\n", encoding="utf-8")
        full_xhtml.write_text("<html></html>", encoding="utf-8")
        shapes_xhtml.write_text("<html></html>", encoding="utf-8")
        artifacts = CPSABuildArtifacts(
            protocol_stem=stem,
            scm_path=scm_path,
            trace_txt_path=trace_txt,
            shapes_txt_path=shapes_txt,
            full_graph_xhtml_path=full_xhtml,
            shapes_graph_xhtml_path=shapes_xhtml,
            shapes_count=1,
            goal_verification={"executed": False, "goals": []},
            sas_report={"executed": False, "formulas_count": 0},
        )
        return (
            protocol_ast,
            scm_path,
            artifacts,
            0,
            None,
            {"validator_binary": "cpsa4", "initial_passed": True, "final_passed": True, "total_attempts": 0, "repair_attempts": []},
        )

    def _fake_distill(*, stem, run_output_dir, **kwargs):
        s_dir = Path(run_output_dir) / "slices"
        s_dir.mkdir(parents=True, exist_ok=True)
        style_path = s_dir / "rfc_style.txt"
        style_text = "1. Handshake\nAlice -> Bob: nonce\n"
        style_path.write_text(style_text, encoding="utf-8")
        return style_text, {
            "stem": stem,
            "cache_hit": False,
            "run_rfc_style_path": str(style_path),
            "fidelity_passed": True,
            "fidelity_audit": {"passed": True, "crypto_token_recall": 1.0, "violations": []},
        }

    with patch("rfc_llm.main_pipeline_orchestrator.evaluate_protocol_applicability", side_effect=AssertionError("Stage 1c must be skipped")), \
         patch("rfc_llm.main_pipeline_orchestrator.route_handshake_sections", side_effect=AssertionError("Stage 1d must be skipped")), \
         patch("rfc_llm.main_pipeline_orchestrator.extract_protocol_specification", side_effect=AssertionError("Stage 2 must be skipped")), \
         patch("rfc_llm.main_pipeline_orchestrator.emit_cpsa_scheme", side_effect=_fake_emit), \
         patch("rfc_llm.main_pipeline_orchestrator._run_roletran_self_healing_loop", side_effect=_fake_roletran), \
         patch("rfc_llm.main_pipeline_orchestrator._run_mitre_solver_self_healing_loop", side_effect=_fake_solver), \
         patch("rfc_llm.main_pipeline_orchestrator.synthesize_or_load_rfc_style_slice", side_effect=_fake_distill):
        summary = run_rfc_translation_pipeline(
            rfc_file_path=rfc_source,
            output_dir=rfc_out,
            run_root_dir=run_root,
            resume_checkpoint=True,
            rfc_style=use_rfc_style,
        )

    assert summary.is_eligible is True
    assert summary.roletran_passed is True
    assert summary.build_successful is True
    assert observed_dirs["emit_dir"] == rfc_out / "cpsa"
    assert observed_dirs["roletran_dir"] == rfc_out / "cpsa"
    assert observed_dirs["solver_dir"] == rfc_out / "cpsa"
    assert observed_dirs["goals_dir"] == rfc_out / "security_goals"
    assert summary.trajectory_json_path is not None
    assert summary.trajectory_json_path.parent == rfc_out / "metadata"
    assert summary.trajectory_json_path.is_file()
    assert (rfc_out / "slices" / "verbatim.txt").is_file()
    assert (rfc_out / "slices" / "debloated.txt").is_file()
    assert (rfc_out / "slices" / "rfc_style.txt").is_file() is use_rfc_style
    assert (rfc_out / "metadata" / "events.jsonl").is_file()
    assert (rfc_out / "run.log").is_file()
    assert not list(rfc_out.glob("*_slices"))
    if layout == "4zone":
        assert not (rfc_out / "verbatim_slice.txt").exists()
    GLOBAL_EVENT_BUS.clear()
