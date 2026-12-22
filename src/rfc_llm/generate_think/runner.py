"""Batch and Single-Trajectory Orchestration Runner for Phase 3 `<think>` Synthesis."""

import concurrent.futures
import csv
import datetime as dt
import hashlib
import json
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from rfc_llm.generate_think.dataset_builder import (
    _atomic_write_json,
    _build_sft_and_dpo_records,
    _can_reuse_existing_think,
    _proto_dir_for_trajectory,
    _write_companion_training_files,
    build_dpo_audit_report,
    discover_trajectories,
    materialize_protocol_bundle,
    update_metadata_index_with_think_file,
)
from rfc_llm.generate_think.hygiene import (
    DEFAULT_JSON_SYSTEM_PROMPT_MODE,
    _artifact_filenames,
    _clean_rfc_title,
    _normalize_json_system_prompt_mode,
    _normalize_target_format,
    _serialize_protocol_ast_json,
    compute_spec_body_sha256,
)
from rfc_llm.generate_think.llm_synthesizer import (
    get_think_cost_summary,
    reset_think_cost_ledger,
)
from rfc_llm.generate_think.split_hygiene import (
    audit_dataset_hygiene,
    split_sft_and_dpo_zero_leakage,
)
from rfc_llm.generate_think.think_schema import ThinkArtifactBundle
from rfc_llm.logging_config import get_pipeline_logger
from rfc_llm.system_config import SYSTEM_CONFIG

__all__ = [
    "get_last_failed_jobs",
    "_set_last_failed_jobs",
    "generate_think_for_trajectory",
    "process_targets",
    "process_run_directory",
]

logger = get_pipeline_logger("think_synthesizer")

_LAST_FAILED_JOBS_LOCK = threading.Lock()
_LAST_FAILED_JOBS: List[Dict[str, Any]] = []


def get_last_failed_jobs() -> List[Dict[str, Any]]:
    """Returns a snapshot of unresolved failed protocol jobs from the most recent batch."""
    with _LAST_FAILED_JOBS_LOCK:
        return [dict(item) for item in _LAST_FAILED_JOBS]


def _set_last_failed_jobs(items: List[Dict[str, Any]]) -> None:
    with _LAST_FAILED_JOBS_LOCK:
        _LAST_FAILED_JOBS.clear()
        _LAST_FAILED_JOBS.extend(dict(item) for item in items)


def _split_and_audit_filenames(target_format: str, in_place: bool) -> Dict[str, str]:
    """Resolves dataset hygiene audit and train/val split filenames for `scm` vs in-place `json`."""
    fmt = _normalize_target_format(target_format)
    if fmt == "json" and in_place:
        return {
            "audit": "dataset_hygiene_audit_json.json",
            "dpo_audit": "dpo_audit_report_json.json",
            "sft_train_split": "sft_train_split_json.jsonl",
            "sft_val_split": "sft_val_split_json.jsonl",
            "dpo_train_split": "dpo_train_split_json.jsonl",
            "dpo_val_split": "dpo_val_split_json.jsonl",
        }
    return {
        "audit": "dataset_hygiene_audit.json",
        "dpo_audit": "dpo_audit_report.json",
        "sft_train_split": "sft_train_split.jsonl",
        "sft_val_split": "sft_val_split.jsonl",
        "dpo_train_split": "dpo_train_split.jsonl",
        "dpo_val_split": "dpo_val_split.jsonl",
    }


def _dpo_dedup_key(rec: Dict[str, Any], default_format: str = "scm") -> Tuple[str, str]:
    """Computes a canonical `(protocol_key, rejected_body_sha256)` deduplication key for DPO rows."""
    raw_rfc = str(rec.get("rfc_id") or "").strip().lower()
    if raw_rfc and raw_rfc not in ("unknown rfc", "unknown", "none"):
        norm_rfc = re.sub(r"\brfc[\s_-]+(\d+)\b", r"rfc\1", raw_rfc)
        proto_key = re.sub(r"[^a-z0-9]+", "_", norm_rfc).strip("_") or "unknown"
    else:
        raw_fallback = str(rec.get("folder_name") or rec.get("protocol_name") or "").strip().lower()
        proto_key = re.sub(r"[^a-z0-9]+", "_", raw_fallback).strip("_") or "unknown"

    rejected_sha = str(rec.get("rejected_body_sha256") or "").strip()
    if not rejected_sha:
        rejected_resp = str(rec.get("rejected_response") or "")
        if not rejected_resp and isinstance(rec.get("rejected"), list) and rec["rejected"]:
            rejected_resp = str(rec["rejected"][-1].get("content") or "")
        rejected_body = (
            rejected_resp.split("</think>", 1)[1].strip()
            if "</think>" in rejected_resp
            else rejected_resp.strip()
        )
        rec_fmt = str(rec.get("target_format") or default_format)
        rejected_sha = (
            compute_spec_body_sha256(rejected_body, target_format=rec_fmt)
            or hashlib.sha256(rejected_resp.encode("utf-8")).hexdigest()
        )
    return (proto_key, rejected_sha)


def _write_jsonl(path: Path, records: List[Dict[str, Any]]) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec) + "\n")


def generate_think_for_trajectory(
    trajectory_json_path: Path,
    model: Optional[str] = None,
    mode: str = "auto",
    run_root_dir: Optional[Path] = None,
    overwrite: bool = False,
    output_dir: Optional[Path] = None,
    target_format: str = "scm",
    json_system_prompt_mode: str = DEFAULT_JSON_SYSTEM_PROMPT_MODE,
    max_tokens: Optional[int] = None,
    timeout: Optional[int] = None,
    include_mutant_dpo: bool = False,
    max_mutants_per_protocol: int = 4,
    dpo_include_think: bool = False,
) -> Path:
    """Reads `<protocol>_trajectory.json`, synthesizes `<think>` tokens, writes `<protocol>_think*.json`
    (plus companion `_train.txt`, `_sft.jsonl`, and in JSON mode `<protocol>_spec.json`) into `output_dir`
    (default: same RFC directory), and updates `metadata_index.json` if present. Reuses existing valid
    `<protocol>_think*.json` unless `overwrite=True` (or `mode == "llm"` upgrading a deterministic artifact
    or `target_format`/`json_system_prompt_mode` changed).
    """
    import rfc_llm.generate_think.dspy_think_synthesizer as _facade

    fmt = _normalize_target_format(target_format)
    prompt_mode = _normalize_json_system_prompt_mode(json_system_prompt_mode) if fmt == "json" else None

    trajectory_json_path = trajectory_json_path.resolve()
    if not trajectory_json_path.exists():
        raise FileNotFoundError(f"Trajectory JSON not found: {trajectory_json_path}")

    proto_dir = _proto_dir_for_trajectory(trajectory_json_path)
    in_place = output_dir is None
    dest_dir = output_dir.resolve() if output_dir else trajectory_json_path.parent
    dest_dir.mkdir(parents=True, exist_ok=True)

    stem = re.sub(r"_trajectory$", "", trajectory_json_path.stem)
    names = _artifact_filenames(stem, target_format=fmt, in_place=in_place)
    think_json_path = dest_dir / names["think"]
    scm_filename = f"{stem}.scm"
    spec_json_filename = names["spec_json"] if fmt == "json" else None

    if _can_reuse_existing_think(
        think_json_path,
        mode=mode,
        overwrite=overwrite,
        target_format=fmt,
        json_system_prompt_mode=prompt_mode,
    ):
        logger.info("Reusing existing <think> artifact at %s (skip-existing)", think_json_path)
        if not (dest_dir / names["train"]).exists() or not (dest_dir / names["sft"]).exists():
            try:
                existing_dict = json.loads(think_json_path.read_text(encoding="utf-8"))
                _write_companion_training_files(dest_dir, stem, existing_dict, in_place=in_place)
            except Exception:
                pass
        if fmt == "json" and spec_json_filename and not (dest_dir / spec_json_filename).exists():
            try:
                traj_data_reuse = json.loads(trajectory_json_path.read_text(encoding="utf-8"))
                reuse_meta = traj_data_reuse.get("rfc_metadata", {})
                reuse_ast = (
                    traj_data_reuse.get("final_verified_output", {}).get("final_ast")
                    or traj_data_reuse.get("stage2_initial_extraction", {}).get("initial_ast")
                )
                reuse_json = _serialize_protocol_ast_json(
                    reuse_ast,
                    validate=True,
                    rfc_title=_clean_rfc_title(reuse_meta.get("rfc_title")),
                    protocol_name=reuse_meta.get("protocol_name", stem),
                )
                if reuse_json:
                    (dest_dir / spec_json_filename).write_text(reuse_json + "\n", encoding="utf-8")
            except Exception:
                pass
        if output_dir is None:
            effective_run_root = run_root_dir or proto_dir.parent
            update_metadata_index_with_think_file(
                run_root_dir=effective_run_root,
                trajectory_json_path=trajectory_json_path,
                think_json_path=think_json_path,
                target_format=fmt,
            )
        return think_json_path

    trajectory_data = json.loads(trajectory_json_path.read_text(encoding="utf-8"))

    if mode == "deterministic":
        reasoning_steps = (
            _facade.compile_deterministic_reasoning_steps(trajectory_data, target_format=fmt)
            if fmt != "scm"
            else _facade.compile_deterministic_reasoning_steps(trajectory_data)
        )
        synthesis_mode = "deterministic_ast_compiler"
        effective_model: Optional[str] = "deterministic"
    else:
        synth_kwargs: Dict[str, Any] = {
            "trajectory_data": trajectory_data,
            "model": model,
            "allow_fallback": (mode != "llm"),
        }
        if fmt != "scm":
            synth_kwargs["target_format"] = fmt
        if max_tokens is not None:
            synth_kwargs["max_tokens"] = max_tokens
        if timeout is not None:
            synth_kwargs["timeout"] = timeout
        reasoning_steps, synthesis_mode = _facade.synthesize_reasoning_steps_via_dspy_or_llm(**synth_kwargs)
        if synthesis_mode == "deterministic_ast_compiler":
            effective_model = "deterministic"
        elif model:
            effective_model = model
        else:
            try:
                effective_model = SYSTEM_CONFIG.resolve_stage_llm_config(
                    "think",
                    model=model,
                    max_tokens=max_tokens,
                    timeout=timeout,
                ).model
            except ValueError:
                effective_model = None

    thinking_block = f"<think>\n{reasoning_steps.full_thinking_monologue.strip()}\n</think>"
    sft_messages, dpo_pairs = _build_sft_and_dpo_records(
        trajectory_data,
        thinking_block,
        target_format=fmt,
        json_system_prompt_mode=prompt_mode or DEFAULT_JSON_SYSTEM_PROMPT_MODE,
        dpo_include_think=dpo_include_think,
        include_mutant_dpo=include_mutant_dpo,
        max_mutants_per_protocol=max_mutants_per_protocol,
    )

    rfc_meta = trajectory_data.get("rfc_metadata", {})
    clean_title = _clean_rfc_title(rfc_meta.get("rfc_title"))
    protocol_name_val = rfc_meta.get("protocol_name", stem)

    assistant_content = sft_messages[2]["content"] if len(sft_messages) >= 3 else ""
    target_payload_text = assistant_content.split("</think>", 1)[1].strip() if "</think>" in assistant_content else ""
    spec_body_sha256 = compute_spec_body_sha256(target_payload_text, target_format=fmt)

    if fmt == "json" and spec_json_filename and target_payload_text:
        (dest_dir / spec_json_filename).write_text(target_payload_text + "\n", encoding="utf-8")

    quality_tier = trajectory_data.get("quality_assessment", {}).get("quality_tier", "REJECTED")
    now_utc = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    bundle = ThinkArtifactBundle(
        schema_version="1.0.0",
        run_id=trajectory_data.get("run_id", f"{stem}_{now_utc}"),
        timestamp_utc=now_utc,
        rfc_id=rfc_meta.get("rfc_id", "Unknown RFC"),
        rfc_title=clean_title,
        protocol_name=protocol_name_val,
        algebra=rfc_meta.get("algebra", "basic"),
        quality_tier=quality_tier,
        synthesis_mode=synthesis_mode,
        synthesis_model=effective_model,
        source_trajectory_file=trajectory_json_path.name,
        target_format=fmt,
        target_scm_file=scm_filename,
        target_json_file=spec_json_filename,
        json_system_prompt_mode=prompt_mode,
        spec_body_sha256=spec_body_sha256,
        reasoning_steps=reasoning_steps,
        thinking_block=thinking_block,
        sft_messages=sft_messages,
        dpo_contrastive_pairs=dpo_pairs,
    )

    bundle_dict = bundle.model_dump()
    think_json_path.write_text(
        json.dumps(bundle_dict, indent=2),
        encoding="utf-8",
    )
    _write_companion_training_files(dest_dir, stem, bundle_dict, in_place=in_place)
    logger.info(
        "Wrote <think> artifact (%s, target_format=%s, mode=%s, model=%s, dpo_pairs=%d) to %s",
        quality_tier,
        fmt,
        synthesis_mode,
        effective_model,
        len(dpo_pairs),
        think_json_path,
    )

    if output_dir is None:
        effective_run_root = run_root_dir or proto_dir.parent
        update_metadata_index_with_think_file(
            run_root_dir=effective_run_root,
            trajectory_json_path=trajectory_json_path,
            think_json_path=think_json_path,
            target_format=fmt,
        )
    return think_json_path


def process_targets(
    target_paths: List[Path],
    model: Optional[str] = None,
    mode: str = "auto",
    min_tier: str = "BRONZE",
    export_jsonl: bool = True,
    overwrite: bool = False,
    deduplicate: bool = True,
    bundle_dir: Optional[Path] = None,
    on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
    workers: int = 1,
    max_rounds: int = 3,
    retry_cooldown_seconds: float = 5.0,
    target_format: str = "scm",
    json_system_prompt_mode: str = DEFAULT_JSON_SYSTEM_PROMPT_MODE,
    max_tokens: Optional[int] = None,
    timeout: Optional[int] = None,
    val_ratio: float = 0.0,
    group_families: bool = False,
    split_seed: int = 42,
    include_mutant_dpo: bool = False,
    max_mutants_per_protocol: int = 4,
    dpo_include_think: bool = False,
) -> List[Path]:
    """Processes one or more run directories, `metadata_index.json` files, RFC directories,
    or `*_trajectory.json` files with multi-threaded concurrency, per-protocol fault isolation,
    automatic multi-wave failed-job queue draining, and live `job_status.json` / `failed_jobs.json`
    ledgers on disk.

    Supports `--target-format scm` (default) and `--target-format json` (RFC-LLM Pydantic IR JSON).
    When `bundle_dir` is provided, materializes a self-contained directory per protocol
    containing EVERY source run artifact plus `<protocol>_think.json`, `<protocol>_train.txt`,
    and `<protocol>_sft.jsonl`, and writes top-level `MANIFEST.csv`, `sft_train.jsonl`,
    `dpo_pairs.jsonl`, `job_status.json`, and `failed_jobs.json` into `bundle_dir` without
    mutating raw historical run directories.
    """
    import rfc_llm.generate_think.dspy_think_synthesizer as _facade

    fmt = _normalize_target_format(target_format)
    prompt_mode = _normalize_json_system_prompt_mode(json_system_prompt_mode) if fmt == "json" else None
    if val_ratio < 0.0 or val_ratio >= 1.0:
        raise ValueError(f"val_ratio must be in [0.0, 1.0), got {val_ratio!r}")

    resolved_model_label = model
    if mode != "deterministic" and not resolved_model_label:
        try:
            resolved_model_label = SYSTEM_CONFIG.resolve_stage_llm_config(
                "think",
                model=model,
                max_tokens=max_tokens,
                timeout=timeout,
            ).model
        except ValueError:
            resolved_model_label = None

    reset_think_cost_ledger(resolved_model_label or "")
    _set_last_failed_jobs([])
    discovered = discover_trajectories(
        target_paths=target_paths,
        min_tier=min_tier,
        deduplicate=deduplicate,
    )

    bundle_root = Path(bundle_dir).resolve() if bundle_dir else None
    in_place = bundle_root is None
    if bundle_root:
        bundle_root.mkdir(parents=True, exist_ok=True)

    def _emit(payload: Dict[str, Any]) -> None:
        if on_event is not None:
            try:
                on_event(payload)
            except Exception as exc:
                logger.debug("on_event callback error: %s", exc)

    effective_workers = max(1, int(workers))
    effective_max_rounds = max(1, int(max_rounds))

    _emit({
        "type": "batch_started",
        "total": len(discovered),
        "mode": mode,
        "model": resolved_model_label,
        "target_format": fmt,
        "json_system_prompt_mode": prompt_mode,
        "min_tier": min_tier,
        "workers": effective_workers,
        "max_rounds": effective_max_rounds,
        "bundle_dir": str(bundle_root) if bundle_root else None,
    })

    # Pre-assign deterministic folder names before dispatching concurrent workers
    work_items: List[Tuple[int, Path, Optional[Path], str, Optional[Path]]] = []
    used_folder_names: set = set()
    unique_run_roots: set = set()
    for idx, (traj_path, run_root_dir) in enumerate(discovered, start=1):
        if run_root_dir:
            unique_run_roots.add(run_root_dir)
        proto_dir = _proto_dir_for_trajectory(traj_path)
        stem = re.sub(r"_trajectory$", "", traj_path.stem)
        if bundle_root:
            folder_name = proto_dir.name
            if folder_name in used_folder_names:
                disambig = run_root_dir.name if run_root_dir else stem
                folder_name = f"{folder_name}__{disambig}"
                if folder_name in used_folder_names:
                    folder_name = f"{folder_name}__{idx}"
            used_folder_names.add(folder_name)
            dest_dir: Optional[Path] = bundle_root / folder_name
        else:
            folder_name = proto_dir.name
            dest_dir = None
        work_items.append((idx, traj_path, run_root_dir, folder_name, dest_dir))

    ledger_root: Optional[Path] = bundle_root
    if ledger_root is None and len(unique_run_roots) == 1:
        ledger_root = next(iter(unique_run_roots))

    progress_lock = threading.Lock()
    index_lock = threading.Lock()
    succeeded_by_idx: Dict[int, Dict[str, Any]] = {}
    failed_by_idx: Dict[int, Dict[str, Any]] = {}
    reused_counter = {"count": 0}
    last_wave_ran = 1

    def _sync_ledgers(current_wave: int, state: str = "running") -> None:
        if ledger_root is None or not ledger_root.exists():
            return
        permanent_failures = sum(1 for item in failed_by_idx.values() if item.get("permanent"))
        pending_count = (
            0
            if state != "running"
            else max(0, len(work_items) - len(succeeded_by_idx) - permanent_failures)
        )
        status_payload = {
            "state": state,
            "model": resolved_model_label or "",
            "mode": mode,
            "target_format": fmt,
            "json_system_prompt_mode": prompt_mode,
            "wave": current_wave,
            "max_rounds": effective_max_rounds,
            "workers": effective_workers,
            "total_queued": len(work_items),
            "succeeded": len(succeeded_by_idx),
            "reused": reused_counter["count"],
            "pending": pending_count,
            "failed": len(failed_by_idx),
            "updated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
        failed_list = [failed_by_idx[k] for k in sorted(failed_by_idx)]
        try:
            _atomic_write_json(ledger_root / "job_status.json", status_payload)
            _atomic_write_json(ledger_root / "failed_jobs.json", failed_list)
        except Exception as exc:
            logger.debug("Unable to write job ledger files in %s: %s", ledger_root, exc)

    with progress_lock:
        _sync_ledgers(1, "running")

    def _process_one(
        item: Tuple[int, Path, Optional[Path], str, Optional[Path]],
        wave: int,
    ) -> Optional[Dict[str, Any]]:
        idx, traj_path, run_root_dir, folder_name, dest_dir = item
        proto_dir = _proto_dir_for_trajectory(traj_path)
        traj_dir = traj_path.parent
        stem = re.sub(r"_trajectory$", "", traj_path.stem)
        bundle_names = _artifact_filenames(stem, target_format=fmt, in_place=False)
        inplace_names = _artifact_filenames(stem, target_format=fmt, in_place=True)
        try:
            if bundle_root and dest_dir is not None:
                dest_think_candidate = dest_dir / bundle_names["think"]
                src_think_candidate = traj_dir / inplace_names["think"]
                reused = _can_reuse_existing_think(
                    dest_think_candidate,
                    mode=mode,
                    overwrite=overwrite,
                    target_format=fmt,
                    json_system_prompt_mode=prompt_mode,
                )
                src_reusable = False
                if not reused and _can_reuse_existing_think(
                    src_think_candidate,
                    mode=mode,
                    overwrite=overwrite,
                    target_format=fmt,
                    json_system_prompt_mode=prompt_mode,
                ):
                    reused = True
                    src_reusable = True

                materialize_protocol_bundle(
                    rfc_dir=proto_dir,
                    think_json_path=src_think_candidate if (src_reusable and not dest_think_candidate.exists()) else None,
                    bundle_root=bundle_root,
                    folder_name=folder_name,
                    target_format=fmt,
                )
                dpo_extra_kwargs: Dict[str, Any] = {}
                if include_mutant_dpo:
                    dpo_extra_kwargs["include_mutant_dpo"] = True
                    dpo_extra_kwargs["max_mutants_per_protocol"] = max_mutants_per_protocol
                if dpo_include_think:
                    dpo_extra_kwargs["dpo_include_think"] = True
                think_path = _facade.generate_think_for_trajectory(
                    trajectory_json_path=traj_path,
                    model=model,
                    mode=mode,
                    run_root_dir=None,
                    overwrite=overwrite,
                    output_dir=dest_dir,
                    target_format=fmt,
                    json_system_prompt_mode=prompt_mode or DEFAULT_JSON_SYSTEM_PROMPT_MODE,
                    max_tokens=max_tokens,
                    timeout=timeout,
                    **dpo_extra_kwargs,
                )
                effective_dir = dest_dir
                active_names = bundle_names
            else:
                src_think_candidate = traj_dir / inplace_names["think"]
                reused = _can_reuse_existing_think(
                    src_think_candidate,
                    mode=mode,
                    overwrite=overwrite,
                    target_format=fmt,
                    json_system_prompt_mode=prompt_mode,
                )
                dpo_extra_kwargs = {}
                if include_mutant_dpo:
                    dpo_extra_kwargs["include_mutant_dpo"] = True
                    dpo_extra_kwargs["max_mutants_per_protocol"] = max_mutants_per_protocol
                if dpo_include_think:
                    dpo_extra_kwargs["dpo_include_think"] = True
                with index_lock:
                    think_path = _facade.generate_think_for_trajectory(
                        trajectory_json_path=traj_path,
                        model=model,
                        mode=mode,
                        run_root_dir=run_root_dir,
                        overwrite=overwrite,
                        target_format=fmt,
                        json_system_prompt_mode=prompt_mode or DEFAULT_JSON_SYSTEM_PROMPT_MODE,
                        max_tokens=max_tokens,
                        timeout=timeout,
                        **dpo_extra_kwargs,
                    )
                effective_dir = proto_dir
                active_names = inplace_names

            think_data = json.loads(think_path.read_text(encoding="utf-8"))
            traj_data = json.loads(traj_path.read_text(encoding="utf-8"))
            shapes_count = int(
                traj_data.get("stage6_cpsa4_solver", {})
                .get("shapes_analysis_from_shapes_txt", {})
                .get("total_realized_shapes", 0)
                or 0
            )
            shapes_xhtml: Optional[Path] = None
            for _search_dir in (effective_dir / "cpsa", effective_dir):
                if _search_dir.is_dir():
                    _found_xh = sorted(p for p in _search_dir.glob("*_shapes.xhtml") if p.is_file())
                    if _found_xh:
                        shapes_xhtml = _found_xh[0]
                        break
            scm_file = effective_dir / f"{stem}.scm"
            for _search_dir in (effective_dir / "cpsa", effective_dir):
                if not _search_dir.is_dir():
                    continue
                _exact_scm = _search_dir / f"{stem}.scm"
                if _exact_scm.is_file() and not _exact_scm.name.endswith("_goals.scm"):
                    scm_file = _exact_scm
                    break
                _non_goals_scm = sorted(
                    p for p in _search_dir.glob("*.scm") if p.is_file() and not p.name.endswith("_goals.scm")
                )
                if _non_goals_scm:
                    scm_file = _non_goals_scm[0]
                    break
            spec_json_file = think_path.parent / active_names["spec_json"]

            sft_msgs = think_data["sft_messages"]
            prompt_chars = sum(len(m.get("content", "")) for m in sft_msgs[:2])
            completion_chars = len(sft_msgs[-1].get("content", ""))
            est_total_tokens = (prompt_chars + completion_chars) // 4
            spec_body_sha = think_data.get("spec_body_sha256") or ""
            if not spec_body_sha and len(sft_msgs) >= 3:
                asst_body = sft_msgs[-1].get("content", "")
                if "</think>" in asst_body:
                    spec_body_sha = compute_spec_body_sha256(
                        asst_body.split("</think>", 1)[1].strip(),
                        target_format=think_data.get("target_format", fmt),
                    )

            sft_rec = {
                "run_id": think_data["run_id"],
                "rfc_id": think_data["rfc_id"],
                "protocol_name": think_data["protocol_name"],
                "algebra": think_data["algebra"],
                "target_format": think_data.get("target_format", fmt),
                "spec_body_sha256": spec_body_sha,
                "quality_tier": think_data["quality_tier"],
                "synthesis_mode": think_data.get("synthesis_mode", ""),
                "synthesis_model": think_data.get("synthesis_model") or "",
                "folder_name": folder_name,
                "prompt_chars": prompt_chars,
                "completion_chars": completion_chars,
                "est_total_tokens": est_total_tokens,
                "messages": sft_msgs,
            }
            rec_fmt = think_data.get("target_format", fmt)
            rec_algebra = think_data.get("algebra", "basic")
            rec_is_dh = str(rec_algebra or "").strip().lower() == "diffie-hellman"
            dpo_recs: List[Dict[str, Any]] = []
            for pair in think_data.get("dpo_contrastive_pairs", []):
                chosen_resp = str(pair.get("chosen_response") or "")
                rejected_resp = str(pair.get("rejected_response") or "")
                chosen_body = (
                    chosen_resp.split("</think>", 1)[1].strip()
                    if "</think>" in chosen_resp
                    else chosen_resp.strip()
                )
                rejected_body = (
                    rejected_resp.split("</think>", 1)[1].strip()
                    if "</think>" in rejected_resp
                    else rejected_resp.strip()
                )
                chosen_sha = (
                    pair.get("chosen_body_sha256")
                    or spec_body_sha
                    or compute_spec_body_sha256(chosen_body, target_format=rec_fmt)
                )
                rejected_sha = (
                    pair.get("rejected_body_sha256")
                    or compute_spec_body_sha256(rejected_body, target_format=rec_fmt)
                )
                dpo_recs.append(
                    {
                        "run_id": think_data["run_id"],
                        "rfc_id": think_data["rfc_id"],
                        "protocol_name": think_data["protocol_name"],
                        "algebra": rec_algebra,
                        "target_format": rec_fmt,
                        "quality_tier": think_data["quality_tier"],
                        "folder_name": folder_name,
                        "chosen": list(pair["prompt_messages"]) + [{"role": "assistant", "content": chosen_resp}],
                        "rejected": list(pair["prompt_messages"]) + [{"role": "assistant", "content": rejected_resp}],
                        **pair,
                        "is_dh": pair.get("is_dh") if pair.get("is_dh") is not None else rec_is_dh,
                        "error_category": pair.get("error_category"),
                        "chosen_body_sha256": chosen_sha,
                        "rejected_body_sha256": rejected_sha,
                        "herald_identical": pair.get("herald_identical"),
                        "comment_delta_chars": pair.get("comment_delta_chars"),
                        "code_diff_lines": pair.get("code_diff_lines"),
                        "think_chosen_bias": pair.get("think_chosen_bias"),
                    }
                )
            manifest_row = {
                "folder_name": folder_name,
                "rfc_id": think_data["rfc_id"],
                "rfc_title": think_data["rfc_title"],
                "protocol_name": think_data["protocol_name"],
                "algebra": think_data["algebra"],
                "target_format": think_data.get("target_format", fmt),
                "spec_body_sha256": spec_body_sha,
                "quality_tier": think_data["quality_tier"],
                "synthesis_mode": think_data.get("synthesis_mode", ""),
                "synthesis_model": think_data.get("synthesis_model") or "",
                "shapes_count": shapes_count,
                "dpo_pairs_count": len(dpo_recs),
                "prompt_chars": prompt_chars,
                "completion_chars": completion_chars,
                "est_total_tokens": est_total_tokens,
                "scm_file": scm_file.name if scm_file.exists() else "",
                "spec_json_file": spec_json_file.name if (fmt == "json" and spec_json_file.exists()) else "",
                "shapes_xhtml_file": shapes_xhtml.name if shapes_xhtml else "",
                "trajectory_file": traj_path.name,
                "think_file": think_path.name,
                "train_file": active_names["train"],
                "source_dir": str(proto_dir),
            }

            result_dict = {
                "idx": idx,
                "think_path": think_path,
                "sft_rec": sft_rec,
                "dpo_recs": dpo_recs,
                "manifest_row": manifest_row,
            }

            with progress_lock:
                succeeded_by_idx[idx] = result_dict
                failed_by_idx.pop(idx, None)
                if reused:
                    reused_counter["count"] += 1
                succeeded_now = len(succeeded_by_idx)
                failed_now = len(failed_by_idx)
                _sync_ledgers(wave, "running")

            _emit({
                "type": "item_completed",
                "index": succeeded_now,
                "total": len(work_items),
                "wave": wave,
                "failed_count": failed_now,
                "folder_name": folder_name,
                "rfc_id": think_data["rfc_id"],
                "rfc_title": think_data["rfc_title"],
                "protocol_name": think_data["protocol_name"],
                "algebra": think_data["algebra"],
                "target_format": think_data.get("target_format", fmt),
                "quality_tier": think_data["quality_tier"],
                "synthesis_mode": think_data.get("synthesis_mode", ""),
                "synthesis_model": think_data.get("synthesis_model") or "",
                "reused": reused,
                "dpo_pairs_count": len(dpo_recs),
                "think_path": str(think_path),
                "protocol_dir": str(effective_dir),
            })

            return result_dict
        except Exception as exc:
            err_msg = str(exc)
            err_lower = err_msg.lower()
            is_permanent = "content_filter" in err_lower or "provider refused request" in err_lower
            logger.error(
                "Wave %d/%d failed synthesizing <think> for %s (%s): %s",
                wave,
                effective_max_rounds,
                folder_name,
                traj_path.name,
                err_msg,
            )
            with progress_lock:
                prev_attempts = int(failed_by_idx.get(idx, {}).get("attempts", 0))
                failed_by_idx[idx] = {
                    "idx": idx,
                    "folder_name": folder_name,
                    "trajectory_file": traj_path.name,
                    "trajectory_path": str(traj_path),
                    "wave": wave,
                    "attempts": prev_attempts + 1,
                    "permanent": is_permanent,
                    "last_error": err_msg,
                    "updated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                }
                done_now = len(succeeded_by_idx) + len(failed_by_idx)
                failed_now = len(failed_by_idx)
                _sync_ledgers(wave, "running")
            _emit({
                "type": "item_failed",
                "index": done_now,
                "total": len(work_items),
                "wave": wave,
                "failed_count": failed_now,
                "folder_name": folder_name,
                "trajectory_file": traj_path.name,
                "permanent": is_permanent,
                "error": err_msg,
            })
            return None

    for wave in range(1, effective_max_rounds + 1):
        pending_items = [
            wi
            for wi in work_items
            if wi[0] not in succeeded_by_idx and not failed_by_idx.get(wi[0], {}).get("permanent")
        ]
        if not pending_items:
            break
        last_wave_ran = wave
        if wave > 1:
            wave_workers = max(1, (effective_workers + 1) // 2)
            cooldown = min(30.0, float(retry_cooldown_seconds) * (wave - 1))
            logger.warning(
                "Queue drain wave %d/%d: retrying %d failed protocol(s) with %d worker(s) after %.1fs cooldown...",
                wave,
                effective_max_rounds,
                len(pending_items),
                wave_workers,
                cooldown,
            )
            if cooldown > 0:
                time.sleep(cooldown)
            _emit({
                "type": "retry_wave_started",
                "wave": wave,
                "max_rounds": effective_max_rounds,
                "pending": len(pending_items),
                "workers": wave_workers,
            })
        else:
            wave_workers = effective_workers

        if wave_workers == 1 or len(pending_items) <= 1:
            for wi in pending_items:
                _process_one(wi, wave)
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=wave_workers) as pool:
                futures = [pool.submit(_process_one, wi, wave) for wi in pending_items]
                for fut in concurrent.futures.as_completed(futures):
                    fut.result()

    results_ordered: List[Optional[Dict[str, Any]]] = [succeeded_by_idx.get(wi[0]) for wi in work_items]
    final_failed_jobs = [failed_by_idx[k] for k in sorted(failed_by_idx)]
    _set_last_failed_jobs(final_failed_jobs)
    final_state = "completed" if not final_failed_jobs else "completed_with_failures"
    with progress_lock:
        _sync_ledgers(last_wave_ran, final_state)

    generated_think_files: List[Path] = []
    sft_records: List[Dict[str, Any]] = []
    dpo_records: List[Dict[str, Any]] = []
    manifest_rows: List[Dict[str, Any]] = []
    seen_dpo_keys: set = set()
    dpo_duplicates_dropped = 0

    for res in results_ordered:
        if not res:
            continue
        generated_think_files.append(res["think_path"])
        sft_records.append(res["sft_rec"])
        for dpo_rec in res["dpo_recs"]:
            d_key = _dpo_dedup_key(dpo_rec, default_format=fmt)
            if d_key in seen_dpo_keys:
                dpo_duplicates_dropped += 1
                continue
            seen_dpo_keys.add(d_key)
            dpo_records.append(dpo_rec)
        manifest_rows.append(res["manifest_row"])

    if dpo_duplicates_dropped:
        logger.info(
            "Deduplicated %d global/duplicate DPO contrastive pair(s) by (protocol, rejected_body_sha256)",
            dpo_duplicates_dropped,
        )

    # Determine export root for MANIFEST.csv, sft_train.jsonl, and dpo_pairs.jsonl
    export_root: Optional[Path] = bundle_root
    if export_root is None and len(unique_run_roots) == 1:
        export_root = next(iter(unique_run_roots))

    if bundle_root and manifest_rows:
        manifest_path = bundle_root / "MANIFEST.csv"
        fieldnames = list(manifest_rows[0].keys())
        with open(manifest_path, "w", encoding="utf-8", newline="") as mf:
            writer = csv.DictWriter(mf, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(manifest_rows)
        logger.info("Exported %d protocol rows to %s", len(manifest_rows), manifest_path)

    if export_jsonl and export_root and generated_think_files:
        consolidated_names = _artifact_filenames("protocol", target_format=fmt, in_place=in_place)
        aux_names = _split_and_audit_filenames(target_format=fmt, in_place=in_place)

        sft_jsonl_path = export_root / consolidated_names["consolidated_sft"]
        _write_jsonl(sft_jsonl_path, sft_records)
        logger.info("Exported %d SFT records to %s", len(sft_records), sft_jsonl_path)

        if dpo_records:
            dpo_jsonl_path = export_root / consolidated_names["consolidated_dpo"]
            _write_jsonl(dpo_jsonl_path, dpo_records)
            logger.info("Exported %d DPO contrastive pairs to %s", len(dpo_records), dpo_jsonl_path)

        if val_ratio > 0.0 and len(sft_records) >= 2:
            split_result = split_sft_and_dpo_zero_leakage(
                sft_records=sft_records,
                dpo_records=dpo_records,
                val_ratio=val_ratio,
                seed=split_seed,
                group_families=group_families,
            )
            sft_train_split_path = export_root / aux_names["sft_train_split"]
            sft_val_split_path = export_root / aux_names["sft_val_split"]
            _write_jsonl(sft_train_split_path, split_result["sft_train"])
            _write_jsonl(sft_val_split_path, split_result["sft_val"])
            logger.info(
                "Exported zero-leakage SFT splits: %d train -> %s, %d val -> %s",
                len(split_result["sft_train"]),
                sft_train_split_path,
                len(split_result["sft_val"]),
                sft_val_split_path,
            )

            if dpo_records:
                dpo_train_split_path = export_root / aux_names["dpo_train_split"]
                dpo_val_split_path = export_root / aux_names["dpo_val_split"]
                _write_jsonl(dpo_train_split_path, split_result["dpo_train"])
                _write_jsonl(dpo_val_split_path, split_result["dpo_val"])
                logger.info(
                    "Exported zero-leakage DPO splits: %d train -> %s, %d val -> %s",
                    len(split_result["dpo_train"]),
                    dpo_train_split_path,
                    len(split_result["dpo_val"]),
                    dpo_val_split_path,
                )

            hygiene_audit = audit_dataset_hygiene(
                sft_records=split_result["sft_train"],
                dpo_records=split_result["dpo_train"],
                val_sft_records=split_result["sft_val"],
                val_dpo_records=split_result["dpo_val"],
                target_format=fmt,
            )
            hygiene_audit["split_summary"] = split_result["split_summary"]
        else:
            hygiene_audit = audit_dataset_hygiene(
                sft_records=sft_records,
                dpo_records=dpo_records,
                target_format=fmt,
            )

        hygiene_audit["dpo_global_duplicates_dropped"] = dpo_duplicates_dropped
        audit_path = export_root / aux_names["audit"]
        _atomic_write_json(audit_path, hygiene_audit)
        logger.info("Exported dataset hygiene audit to %s", audit_path)

        dpo_audit = build_dpo_audit_report(dpo_records, target_format=fmt)
        dpo_audit["dpo_global_duplicates_dropped"] = dpo_duplicates_dropped
        dpo_audit_path = export_root / aux_names["dpo_audit"]
        _atomic_write_json(dpo_audit_path, dpo_audit)
        logger.info(
            "Exported DPO anti-cheating audit (passed=%s, pairs=%d, by_source=%s) to %s",
            dpo_audit["audit_passed"],
            dpo_audit["total_pairs"],
            dpo_audit["by_pair_source"],
            dpo_audit_path,
        )

    cost_summary = get_think_cost_summary()
    _emit({
        "type": "batch_completed",
        "total": len(generated_think_files),
        "failed": len(final_failed_jobs),
        "waves_run": last_wave_ran,
        "target_format": fmt,
        "sft_count": len(sft_records),
        "dpo_count": len(dpo_records),
        "cost_usd": cost_summary["cost_usd"],
        "bundle_dir": str(bundle_root) if bundle_root else None,
        "export_root": str(export_root) if export_root else None,
    })

    return generated_think_files


def process_run_directory(
    target_path: Path,
    model: Optional[str] = None,
    mode: str = "auto",
    min_tier: str = "BRONZE",
    export_jsonl: bool = True,
    overwrite: bool = False,
    deduplicate: bool = True,
    bundle_dir: Optional[Path] = None,
    on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
    workers: int = 1,
    max_rounds: int = 3,
    target_format: str = "scm",
    json_system_prompt_mode: str = DEFAULT_JSON_SYSTEM_PROMPT_MODE,
    max_tokens: Optional[int] = None,
    timeout: Optional[int] = None,
    val_ratio: float = 0.0,
    group_families: bool = False,
    split_seed: int = 42,
    include_mutant_dpo: bool = False,
    max_mutants_per_protocol: int = 4,
    dpo_include_think: bool = False,
) -> List[Path]:
    """Processes a timestamped run directory (via `metadata_index.json`), an RFC directory,
    or a single `<protocol>_trajectory.json` file, generating `<protocol>_think*.json` files
    and optional consolidated `sft_train*.jsonl` / `dpo_pairs*.jsonl` datasets.
    """
    return process_targets(
        target_paths=[target_path],
        model=model,
        mode=mode,
        min_tier=min_tier,
        export_jsonl=export_jsonl,
        overwrite=overwrite,
        deduplicate=deduplicate,
        bundle_dir=bundle_dir,
        on_event=on_event,
        workers=workers,
        max_rounds=max_rounds,
        target_format=target_format,
        json_system_prompt_mode=json_system_prompt_mode,
        max_tokens=max_tokens,
        timeout=timeout,
        val_ratio=val_ratio,
        group_families=group_families,
        split_seed=split_seed,
        include_mutant_dpo=include_mutant_dpo,
        max_mutants_per_protocol=max_mutants_per_protocol,
        dpo_include_think=dpo_include_think,
    )
