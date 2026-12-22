"""Dedicated asynchronous web server for the RFC-LLM Phase 3 (<think>) Viewer.

Serves a clean Apple true-black monochrome UI focused strictly on each protocol file
and its synthesized `<think>` reasoning trace, companion `.scm`, CPSA shapes XHTML,
spec slice, and complete self-contained protocol directory contents.
"""

import asyncio
import hashlib
import json
import logging
import re
import socket
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set
from urllib.parse import quote

from aiohttp import web

from rfc_llm.pipeline_events import (
    find_debloated_slice,
    find_rfc_style_slice,
    find_shapes_xhtml,
    find_verbatim_slice,
    resolve_proto_dir_from_trajectory,
)
from rfc_llm.system_config import SYSTEM_CONFIG
from rfc_llm.visualizer.server import _inject_xhtml_fragment_jump_script

__all__ = [
    "THINK_HTML_TEMPLATE_PATH",
    "TIER_SORT_ORDER",
    "ThinkVisualizerServer",
    "scan_think_items",
    "hydrate_think_item",
    "run_think_visualizer_in_background",
]

logger = logging.getLogger("rfc_llm.think_visualizer")

THINK_HTML_TEMPLATE_PATH = Path(__file__).resolve().parent / "static" / "think.html"

TIER_SORT_ORDER: Dict[str, int] = {
    "GOLD": 0,
    "SILVER": 1,
    "BRONZE": 2,
    "REJECTED": 3,
    "INELIGIBLE": 4,
}


def _render_chatml_training_text(sft_messages: List[Dict[str, str]]) -> str:
    """Renders 3-turn SFT messages into the exact full ChatML training text sequence."""
    blocks: List[str] = []
    for msg in sft_messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        blocks.append(f"<|im_start|>{role}\n{content}<|im_end|>")
    return "\n".join(blocks) + "\n"


def _make_item_id(protocol_dir: Path, stem: str, target_format: str = "scm") -> str:
    """Generates a stable, URL-safe identifier for a protocol directory + stem (+ format when json)."""
    key = f"{protocol_dir.resolve()}::{stem}" if target_format == "scm" else f"{protocol_dir.resolve()}::{stem}::{target_format}"
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:8]
    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", protocol_dir.name).strip("_")[:48] or "proto"
    return f"{safe_name}__{digest}"


def _find_scm_in_proto_dir(proto_dir: Path, stem: str) -> Optional[Path]:
    """Searches `<proto>/cpsa` then `<proto>` for `<stem>.scm` (or any non-goals `.scm`)."""
    for search_dir in (proto_dir / "cpsa", proto_dir):
        if not search_dir.is_dir():
            continue
        exact = search_dir / f"{stem}.scm"
        if exact.is_file() and not exact.name.endswith("_goals.scm"):
            return exact
        non_goals = sorted(
            p for p in search_dir.glob("*.scm") if p.is_file() and not p.name.endswith("_goals.scm")
        )
        if non_goals:
            return non_goals[0]
    for search_dir in (proto_dir / "cpsa", proto_dir):
        if search_dir.is_dir():
            any_scm = sorted(p for p in search_dir.glob("*.scm") if p.is_file())
            if any_scm:
                return any_scm[0]
    return None


def _find_metadata_companion(
    proto_dir: Path,
    filename: str,
    think_path: Optional[Path] = None,
) -> Optional[Path]:
    """Searches `think_path.parent`, `<proto>/metadata`, then `<proto>` for a metadata/Phase 3 file."""
    search_dirs: List[Path] = []
    if think_path is not None:
        search_dirs.append(think_path.parent)
    for d in (proto_dir / "metadata", proto_dir):
        if d not in search_dirs:
            search_dirs.append(d)
    for d in search_dirs:
        cand = d / filename
        if cand.is_file():
            return cand
    return None


def _classify_file_kind(rel_path: str) -> str:
    lower = rel_path.lower().replace("\\", "/")
    if lower.endswith("_think.json") or lower.endswith("_think_json.json"):
        return "think"
    if lower.endswith("_train.txt"):
        return "train"
    if lower.endswith("_sft.jsonl"):
        return "sft_jsonl"
    if lower.endswith("_spec.json"):
        return "spec_json"
    if lower.endswith("_trajectory.json"):
        return "trajectory"
    if lower.endswith("_goals.scm"):
        return "goals_scm"
    if lower.endswith("_goalsat.txt"):
        return "goalsat_txt"
    if lower.endswith("_sas.txt"):
        return "sas_txt"
    if lower.endswith("_goals.txt"):
        return "goals_txt"
    if lower.endswith(".scm"):
        return "scm"
    if lower.endswith("_shapes.xhtml"):
        return "shapes_xhtml"
    if lower.endswith(".xhtml"):
        return "xhtml"
    if lower.endswith("_shapes.txt"):
        return "shapes_txt"
    if (lower.startswith("slices/") or "slice" in lower) and lower.endswith(".txt"):
        return "slice"
    if lower.endswith(".log") or lower.endswith("events.jsonl"):
        return "log"
    if lower.endswith(".json"):
        return "json"
    name = lower.rsplit("/", 1)[-1]
    if name in ("makefile", "cpsa4.mk", "cpsa4prolog.pl", "make4.hs"):
        return "build"
    return "other"


def _extract_security_findings(traj_data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not traj_data:
        return None
    existing = traj_data.get("security_findings")
    if isinstance(existing, dict) and existing:
        return existing
    s6 = traj_data.get("stage6_cpsa4_solver") or {}
    shapes_analysis = s6.get("shapes_analysis_from_shapes_txt") or {}
    if not shapes_analysis:
        return None
    try:
        from rfc_llm.verification_engine.trajectory_metadata_exporter import compute_security_findings

        return compute_security_findings(
            shapes_analysis=shapes_analysis,
            exploration_telemetry=s6.get("exploration_telemetry_from_txt"),
        )
    except Exception:
        return None


def _security_verdict_from_findings(findings: Optional[Dict[str, Any]]) -> str:
    if not findings:
        return "UNKNOWN"
    status = findings.get("secrecy_status") or findings.get("overall_secrecy_status")
    if status:
        return str(status)
    return "UNKNOWN"


def scan_think_items(target_dirs: List[Path]) -> List[Dict[str, Any]]:
    """Scans one or more roots (bundle directory, run directory, or single protocol folder)
    and returns compact summaries for all discovered protocols (prioritizing `*_think.json`
    and `*_think_json.json`, also surfacing pending `*_trajectory.json` items for live visibility).
    """
    discovered_dirs: Dict[Path, Dict[str, Any]] = {}

    def _entry_for(proto_dir: Path) -> Dict[str, Any]:
        return discovered_dirs.setdefault(proto_dir.resolve(), {"thinks": [], "traj": None})

    for raw_root in target_dirs:
        root = Path(raw_root).resolve()
        if not root.exists():
            continue

        if root.is_file():
            if root.name.endswith("_think.json") or root.name.endswith("_think_json.json"):
                entry = _entry_for(resolve_proto_dir_from_trajectory(root))
                if root not in entry["thinks"]:
                    entry["thinks"].append(root)
            elif root.name.endswith("_trajectory.json"):
                _entry_for(resolve_proto_dir_from_trajectory(root))["traj"] = root
            continue

        for pattern in ("*_think.json", "*_think_json.json"):
            for think_path in sorted(root.rglob(pattern)):
                if think_path.is_file():
                    resolved_tp = think_path.resolve()
                    entry = _entry_for(resolve_proto_dir_from_trajectory(resolved_tp))
                    if resolved_tp not in entry["thinks"]:
                        entry["thinks"].append(resolved_tp)

        for traj_path in sorted(root.rglob("*_trajectory.json")):
            if traj_path.is_file():
                resolved_tr = traj_path.resolve()
                entry = _entry_for(resolve_proto_dir_from_trajectory(resolved_tr))
                if entry["traj"] is None:
                    entry["traj"] = resolved_tr

    items: List[Dict[str, Any]] = []
    for proto_dir, pair in discovered_dirs.items():
        think_paths: List[Path] = list(pair.get("thinks") or [])
        traj_path: Optional[Path] = pair.get("traj")

        # Pending trajectory with no synthesized think artifact yet
        candidates: List[Optional[Path]] = think_paths if think_paths else [None]

        for think_path in candidates:
            cur_traj = traj_path
            if think_path and not cur_traj:
                stem_guess = re.sub(r"_think(?:_json)?$", "", think_path.stem)
                cand_traj = _find_metadata_companion(proto_dir, f"{stem_guess}_trajectory.json", think_path=think_path)
                if cand_traj:
                    cur_traj = cand_traj
            elif cur_traj and not think_path:
                stem_guess = re.sub(r"_trajectory$", "", cur_traj.stem)
                for cand_name in (f"{stem_guess}_think.json", f"{stem_guess}_think_json.json"):
                    cand_think = _find_metadata_companion(proto_dir, cand_name, think_path=cur_traj)
                    if cand_think:
                        think_path = cand_think
                        break

            think_data: Dict[str, Any] = {}
            if think_path and think_path.exists():
                try:
                    think_data = json.loads(think_path.read_text(encoding="utf-8", errors="ignore"))
                except Exception:
                    think_data = {}

            traj_data: Dict[str, Any] = {}
            if cur_traj and cur_traj.exists():
                try:
                    traj_data = json.loads(cur_traj.read_text(encoding="utf-8", errors="ignore"))
                except Exception:
                    traj_data = {}

            if think_path:
                stem = re.sub(r"_think(?:_json)?$", "", think_path.stem)
            elif cur_traj:
                stem = re.sub(r"_trajectory$", "", cur_traj.stem)
            else:
                stem = proto_dir.name

            target_format = str(
                think_data.get("target_format")
                or ("json" if (think_path and think_path.name.endswith("_think_json.json")) else "scm")
            ).lower()

            rfc_meta = traj_data.get("rfc_metadata", {})
            qa = traj_data.get("quality_assessment", {})
            shapes_block = traj_data.get("stage6_cpsa4_solver", {}).get("shapes_analysis_from_shapes_txt", {})

            rfc_id = think_data.get("rfc_id") or rfc_meta.get("rfc_id") or proto_dir.name
            rfc_title = think_data.get("rfc_title") or rfc_meta.get("rfc_title") or stem
            protocol_name = think_data.get("protocol_name") or rfc_meta.get("protocol_name") or stem
            algebra = think_data.get("algebra") or rfc_meta.get("algebra") or "basic"
            quality_tier = str(think_data.get("quality_tier") or qa.get("quality_tier") or "UNKNOWN").upper()
            synthesis_mode = think_data.get("synthesis_mode") or ("pending" if not think_data else "unknown")

            thinking_block = think_data.get("thinking_block") or ""
            dpo_pairs = think_data.get("dpo_contrastive_pairs") or []

            scm_candidate = _find_scm_in_proto_dir(proto_dir, stem)
            spec_json_candidate = _find_metadata_companion(
                proto_dir,
                think_data.get("target_json_file") or f"{stem}_spec.json",
                think_path=think_path,
            )
            shapes_xhtml = find_shapes_xhtml(proto_dir)

            sec_findings = _extract_security_findings(traj_data)

            items.append({
                "item_id": _make_item_id(proto_dir, stem, target_format=target_format),
                "folder_name": proto_dir.name,
                "bundle_name": proto_dir.parent.name,
                "stem": stem,
                "target_format": target_format,
                "json_system_prompt_mode": think_data.get("json_system_prompt_mode"),
                "protocol_dir": str(proto_dir),
                "think_path": str(think_path) if think_path else None,
                "trajectory_path": str(cur_traj) if cur_traj else None,
                "scm_path": str(scm_candidate) if (scm_candidate and scm_candidate.exists()) else None,
                "target_json_path": str(spec_json_candidate) if (spec_json_candidate and spec_json_candidate.exists()) else None,
                "shapes_xhtml_path": str(shapes_xhtml) if shapes_xhtml else None,
                "rfc_id": rfc_id,
                "rfc_title": rfc_title,
                "protocol_name": protocol_name,
                "algebra": algebra,
                "quality_tier": quality_tier,
                "synthesis_mode": synthesis_mode,
                "synthesis_model": think_data.get("synthesis_model") or "",
                "has_think": bool(think_data),
                "dpo_pairs_count": len(dpo_pairs),
                "shapes_count": int(shapes_block.get("total_realized_shapes", 0) or 0),
                "has_scm": bool(scm_candidate and scm_candidate.exists()),
                "has_shapes_xhtml": bool(shapes_xhtml),
                "security_verdict": _security_verdict_from_findings(sec_findings),
                "think_char_count": len(thinking_block),
                "timestamp_utc": think_data.get("timestamp_utc") or traj_data.get("timestamp_utc") or "",
            })

    # Sort: items with <think> first, then quality tier, then folder name, then format/model/bundle
    items.sort(
        key=lambda x: (
            0 if x["has_think"] else 1,
            TIER_SORT_ORDER.get(x["quality_tier"], 9),
            x["folder_name"].lower(),
            x.get("target_format", "scm"),
            (x["synthesis_model"] or x["bundle_name"]).lower(),
        )
    )
    return items


def hydrate_think_item(summary: Dict[str, Any]) -> Dict[str, Any]:
    """Hydrates full details for a single protocol item: 5-step reasoning, raw `<think>`,
    SFT & DPO payloads, `.scm` source, shapes XHTML URL, spec slice, security findings,
    and complete directory file inventory.
    """
    proto_dir = Path(summary["protocol_dir"])
    think_path = Path(summary["think_path"]) if summary.get("think_path") else None
    traj_path = Path(summary["trajectory_path"]) if summary.get("trajectory_path") else None
    scm_path = Path(summary["scm_path"]) if summary.get("scm_path") else None

    think_data: Dict[str, Any] = {}
    if think_path and think_path.exists():
        try:
            think_data = json.loads(think_path.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            think_data = {}

    traj_data: Dict[str, Any] = {}
    if traj_path and traj_path.exists():
        try:
            traj_data = json.loads(traj_path.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            traj_data = {}

    scm_code = ""
    scm_filename = ""
    if scm_path and scm_path.exists():
        scm_code = scm_path.read_text(encoding="utf-8", errors="ignore")
        scm_filename = scm_path.name
    elif traj_data:
        scm_code = (
            traj_data.get("final_verified_output", {}).get("final_scm_with_header")
            or traj_data.get("stage2_initial_extraction", {}).get("initial_scm")
            or ""
        )
        scm_filename = think_data.get("target_scm_file") or f"{summary.get('stem', 'protocol')}.scm"

    # Extract spec slice (verbatim, rfc_style, debloated) from metadata or 4-zone slices/ / legacy paths
    rfc_meta = traj_data.get("rfc_metadata", {})
    verbatim_slice = rfc_meta.get("verbatim_rfc_slice") or ""
    if not verbatim_slice:
        verb_path = find_verbatim_slice(proto_dir)
        if verb_path:
            verbatim_slice = verb_path.read_text(encoding="utf-8", errors="ignore")
    rfc_style_slice = rfc_meta.get("rfc_style_slice") or ""
    if not rfc_style_slice:
        style_path = find_rfc_style_slice(proto_dir)
        if style_path:
            rfc_style_slice = style_path.read_text(encoding="utf-8", errors="ignore")
    debloated_slice = rfc_meta.get("debloated_rfc_slice") or ""
    if not debloated_slice:
        deb_path = find_debloated_slice(proto_dir)
        if deb_path:
            debloated_slice = deb_path.read_text(encoding="utf-8", errors="ignore")

    # Locate XHTML files in cpsa/ first, then proto_dir
    shapes_xhtml_path: Optional[Path] = None
    full_xhtml_path: Optional[Path] = None
    for search_dir in (proto_dir / "cpsa", proto_dir):
        if not search_dir.is_dir():
            continue
        for xh in sorted(search_dir.glob("*.xhtml")):
            if xh.name.endswith("_shapes.xhtml"):
                if shapes_xhtml_path is None:
                    shapes_xhtml_path = xh
            elif full_xhtml_path is None:
                full_xhtml_path = xh

    # Full directory file inventory (including *_slices/ subdirectories)
    directory_files: List[Dict[str, Any]] = []
    if proto_dir.exists():
        for fpath in sorted(proto_dir.rglob("*")):
            if not fpath.is_file() or fpath.name.startswith("."):
                continue
            rel = str(fpath.relative_to(proto_dir))
            try:
                size_bytes = fpath.stat().st_size
            except OSError:
                size_bytes = 0
            directory_files.append({
                "relative_path": rel,
                "name": fpath.name,
                "size_bytes": size_bytes,
                "kind": _classify_file_kind(rel),
                "url": f"/api/think/artifact?path={quote(str(fpath.resolve()), safe='')}",
            })

    sec_findings = _extract_security_findings(traj_data)
    shapes_block = traj_data.get("stage6_cpsa4_solver", {}).get("shapes_analysis_from_shapes_txt", {})

    sft_msgs = think_data.get("sft_messages") or []
    stem = summary.get("stem", "")
    target_format = str(think_data.get("target_format") or summary.get("target_format") or "scm").lower()
    is_inplace_json_file = bool(think_path and think_path.name.endswith("_think_json.json"))
    train_txt_name = f"{stem}_json_train.txt" if is_inplace_json_file else f"{stem}_train.txt"
    train_txt_path = _find_metadata_companion(proto_dir, train_txt_name, think_path=think_path)
    training_file_text = (
        train_txt_path.read_text(encoding="utf-8", errors="ignore")
        if train_txt_path
        else (_render_chatml_training_text(sft_msgs) if sft_msgs else "")
    )
    sft_jsonl_name = f"{stem}_json_sft.jsonl" if is_inplace_json_file else f"{stem}_sft.jsonl"
    sft_jsonl_path = _find_metadata_companion(proto_dir, sft_jsonl_name, think_path=think_path)
    sft_jsonl_line = (
        sft_jsonl_path.read_text(encoding="utf-8", errors="ignore").strip()
        if sft_jsonl_path
        else (
            json.dumps({
                "run_id": think_data.get("run_id") or "",
                "rfc_id": summary.get("rfc_id") or "",
                "protocol_name": summary.get("protocol_name") or "",
                "algebra": summary.get("algebra") or "basic",
                "target_format": target_format,
                "quality_tier": summary.get("quality_tier") or "",
                "synthesis_mode": summary.get("synthesis_mode") or "",
                "synthesis_model": think_data.get("synthesis_model") or "",
                "messages": sft_msgs,
            })
            if sft_msgs
            else ""
        )
    )
    assistant_target_text = sft_msgs[2].get("content", "") if len(sft_msgs) >= 3 else ""

    target_json_filename = think_data.get("target_json_file") or f"{stem}_spec.json"
    target_json_path = (
        Path(summary["target_json_path"])
        if summary.get("target_json_path")
        else _find_metadata_companion(proto_dir, target_json_filename, think_path=think_path)
    )
    target_json_code = ""
    if target_json_path and target_json_path.exists():
        target_json_code = target_json_path.read_text(encoding="utf-8", errors="ignore").strip()
    elif target_format == "json" and "</think>" in assistant_target_text:
        target_json_code = assistant_target_text.split("</think>", 1)[1].strip()
    elif traj_data:
        fallback_ast = (
            traj_data.get("final_verified_output", {}).get("final_ast")
            or traj_data.get("stage2_initial_extraction", {}).get("initial_ast")
        )
        if isinstance(fallback_ast, dict) and fallback_ast:
            target_json_code = json.dumps(fallback_ast, indent=2, ensure_ascii=False)

    raw_think_json = (
        think_path.read_text(encoding="utf-8", errors="ignore")
        if (think_path and think_path.exists())
        else ""
    )

    return {
        **summary,
        "target_format": target_format,
        "json_system_prompt_mode": think_data.get("json_system_prompt_mode"),
        "run_id": think_data.get("run_id") or traj_data.get("run_id") or "",
        "participating_principals": rfc_meta.get("participating_principals") or [],
        "selected_sections": rfc_meta.get("selected_sections") or [],
        "reasoning_steps": think_data.get("reasoning_steps") or {},
        "thinking_block": think_data.get("thinking_block") or "",
        "sft_messages": sft_msgs,
        "dpo_contrastive_pairs": think_data.get("dpo_contrastive_pairs") or [],
        "training_file_text": training_file_text,
        "sft_jsonl_line": sft_jsonl_line,
        "assistant_target_text": assistant_target_text,
        "raw_think_json": raw_think_json,
        "scm_filename": scm_filename,
        "scm_code": scm_code,
        "target_json_filename": target_json_filename,
        "target_json_code": target_json_code,
        "shapes_xhtml_url": (
            f"/api/think/artifact?path={quote(str(shapes_xhtml_path.resolve()), safe='')}"
            if shapes_xhtml_path
            else None
        ),
        "full_xhtml_url": (
            f"/api/think/artifact?path={quote(str(full_xhtml_path.resolve()), safe='')}"
            if full_xhtml_path
            else None
        ),
        "verbatim_slice": verbatim_slice,
        "rfc_style_slice": rfc_style_slice,
        "debloated_slice": debloated_slice,
        "security_findings": sec_findings,
        "shapes_summary": {
            "total_preskeletons": int(shapes_block.get("total_preskeletons", 0) or 0),
            "total_realized_shapes": int(shapes_block.get("total_realized_shapes", 0) or 0),
            "per_preskeleton_outcomes": shapes_block.get("per_preskeleton_outcomes") or [],
        },
        "directory_files": directory_files,
    }


class ThinkVisualizerServer:
    """Dedicated aiohttp server for browsing and live-monitoring Phase 3 `<think>` bundles."""

    def __init__(
        self,
        target_dirs: Optional[List[Path]] = None,
        host: str = "127.0.0.1",
        port: int = 8090,
        title_label: Optional[str] = None,
    ):
        self.host = host
        self.port = port
        self.target_dirs: List[Path] = [Path(p).resolve() for p in (target_dirs or [])]
        self.title_label = title_label or (
            self.target_dirs[0].name if len(self.target_dirs) == 1 else f"{len(self.target_dirs)} targets"
        )
        self.app = web.Application()
        self._sse_clients: Set[asyncio.Queue] = set()
        self._items_by_id: Dict[str, Dict[str, Any]] = {}
        self._live_status: Dict[str, Any] = {
            "state": "idle",
            "completed": 0,
            "total": 0,
            "mode": None,
            "model": None,
        }
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.register_routes(self.app, mount_root=True)

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def add_target_dir(self, path: Path) -> None:
        resolved = Path(path).resolve()
        if resolved not in self.target_dirs:
            self.target_dirs.append(resolved)

    def register_routes(self, app: web.Application, mount_root: bool = False) -> None:
        if mount_root:
            app.router.add_get("/", self.handle_think_page)
        app.router.add_get("/think", self.handle_think_page)
        app.router.add_get("/api/think/items", self.handle_items)
        app.router.add_get("/api/think/item/{item_id}", self.handle_item_detail)
        app.router.add_get("/api/think/artifact", self.handle_artifact)
        app.router.add_get("/api/think/events", self.handle_sse)

    def publish_event(self, payload: Dict[str, Any]) -> None:
        """Thread-safely broadcasts a synthesis progress event to connected SSE clients."""
        evt_type = payload.get("type")
        if evt_type == "batch_started":
            self._live_status = {
                "state": "running",
                "completed": 0,
                "total": int(payload.get("total", 0) or 0),
                "mode": payload.get("mode"),
                "model": payload.get("model"),
                "target_format": payload.get("target_format"),
            }
            if payload.get("bundle_dir"):
                self.add_target_dir(Path(payload["bundle_dir"]))
        elif evt_type == "item_completed":
            self._live_status["state"] = "running"
            self._live_status["completed"] = int(payload.get("index", self._live_status.get("completed", 0)))
            self._live_status["total"] = int(payload.get("total", self._live_status.get("total", 0)))
            if payload.get("protocol_dir"):
                pdir = Path(payload["protocol_dir"]).resolve()
                if pdir.parent not in self.target_dirs and pdir not in self.target_dirs:
                    self.add_target_dir(pdir)
        elif evt_type == "batch_completed":
            self._live_status["state"] = "completed"
            self._live_status["completed"] = int(payload.get("total", self._live_status.get("completed", 0)))

        sse_line = f"data: {json.dumps(payload)}\n\n".encode("utf-8")
        if self.loop and self.loop.is_running():
            for q in list(self._sse_clients):
                try:
                    self.loop.call_soon_threadsafe(q.put_nowait, sse_line)
                except Exception:
                    pass
        else:
            for q in list(self._sse_clients):
                try:
                    q.put_nowait(sse_line)
                except Exception:
                    pass

    def _get_effective_roots(self) -> List[Path]:
        if self.target_dirs:
            return list(self.target_dirs)
        # Fallback when mounted on main VisualizerServer: inspect active run dir or default output dir
        try:
            from rfc_llm.pipeline_events import GLOBAL_EVENT_BUS

            overview = GLOBAL_EVENT_BUS.get_tabs_overview()
            run_dir = overview.get("run_directory")
            if run_dir and Path(run_dir).exists():
                return [Path(run_dir).resolve()]
        except Exception:
            pass
        if SYSTEM_CONFIG.DEFAULT_OUTPUT_DIR.exists():
            return [SYSTEM_CONFIG.DEFAULT_OUTPUT_DIR.resolve()]
        return []

    def _is_allowed_artifact_path(self, resolved_path: Path) -> bool:
        if resolved_path.name.startswith("."):
            return False
        allowed_roots: List[Path] = [SYSTEM_CONFIG.DEFAULT_OUTPUT_DIR.resolve()]
        for root in self._get_effective_roots():
            allowed_roots.append(root.resolve())
            if root.is_file():
                allowed_roots.append(root.parent.resolve())
        for item in self._items_by_id.values():
            pdir = item.get("protocol_dir")
            if pdir:
                allowed_roots.append(Path(pdir).resolve())
        return any(resolved_path.is_relative_to(root) for root in allowed_roots)

    async def handle_think_page(self, request: web.Request) -> web.Response:
        if not THINK_HTML_TEMPLATE_PATH.exists():
            return web.Response(text="Think viewer template not found.", status=404)
        content = THINK_HTML_TEMPLATE_PATH.read_text(encoding="utf-8")
        return web.Response(text=content, content_type="text/html")

    async def handle_items(self, request: web.Request) -> web.Response:
        roots = self._get_effective_roots()
        items = await asyncio.to_thread(scan_think_items, roots)
        self._items_by_id = {item["item_id"]: item for item in items}

        tier_counts = {"GOLD": 0, "SILVER": 0, "BRONZE": 0, "OTHER": 0}
        with_think = 0
        total_dpo = 0
        for item in items:
            if item["has_think"]:
                with_think += 1
            total_dpo += item["dpo_pairs_count"]
            t = item["quality_tier"]
            if t in tier_counts:
                tier_counts[t] += 1
            else:
                tier_counts["OTHER"] += 1

        return web.json_response({
            "title_label": self.title_label if self.target_dirs else (roots[0].name if roots else "No folder loaded"),
            "roots": [str(r) for r in roots],
            "total_items": len(items),
            "with_think_count": with_think,
            "total_dpo_pairs": total_dpo,
            "tier_counts": tier_counts,
            "live_status": self._live_status,
            "items": items,
        })

    async def handle_item_detail(self, request: web.Request) -> web.Response:
        item_id = request.match_info.get("item_id", "")
        if item_id not in self._items_by_id:
            # Refresh once in case a new item just finished
            roots = self._get_effective_roots()
            items = await asyncio.to_thread(scan_think_items, roots)
            self._items_by_id = {item["item_id"]: item for item in items}

        summary = self._items_by_id.get(item_id)
        if not summary:
            return web.json_response({"error": f"Item not found: {item_id}"}, status=404)

        payload = await asyncio.to_thread(hydrate_think_item, summary)
        return web.json_response(payload)

    async def handle_artifact(self, request: web.Request) -> web.Response:
        filepath_str = request.query.get("path")
        if not filepath_str:
            return web.Response(text="Missing 'path' parameter", status=400)

        path = Path(filepath_str).resolve()
        if not self._is_allowed_artifact_path(path):
            return web.Response(text="Forbidden: path outside authorized think directories", status=403)
        if not path.exists() or not path.is_file():
            return web.Response(text=f"Artifact not found: {path.name}", status=404)

        content_type = "text/plain"
        if path.suffix in (".xhtml", ".html"):
            content_type = "application/xhtml+xml"
        elif path.suffix == ".svg":
            content_type = "image/svg+xml"
        elif path.suffix == ".json":
            content_type = "application/json"

        body = path.read_text(encoding="utf-8", errors="ignore")
        if path.suffix in (".xhtml", ".html"):
            body = _inject_xhtml_fragment_jump_script(body)

        return web.Response(text=body, content_type=content_type)

    async def handle_sse(self, request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(
            status=200,
            reason="OK",
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
                "Access-Control-Allow-Origin": "*",
            },
        )
        await response.prepare(request)

        client_queue: asyncio.Queue = asyncio.Queue()
        self._sse_clients.add(client_queue)
        await response.write(b": ping\n\n")

        try:
            while True:
                try:
                    sse_msg: bytes = await asyncio.wait_for(client_queue.get(), timeout=15.0)
                    await response.write(sse_msg)
                except asyncio.TimeoutError:
                    await response.write(b": heartbeat\n\n")
        except (asyncio.CancelledError, ConnectionResetError):
            pass
        finally:
            self._sse_clients.discard(client_queue)

        return response


def run_think_visualizer_in_background(
    target_dirs: Optional[List[Path]] = None,
    host: str = "127.0.0.1",
    port: int = 8090,
    title_label: Optional[str] = None,
) -> ThinkVisualizerServer:
    """Starts the dedicated Think Visualizer server in a background daemon thread."""

    def _is_port_available(p: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((host, p))
                return True
            except OSError:
                return False

    actual_port = port
    while not _is_port_available(actual_port) and actual_port < port + 20:
        actual_port += 1

    server = ThinkVisualizerServer(
        target_dirs=target_dirs,
        host=host,
        port=actual_port,
        title_label=title_label,
    )
    server.port = actual_port

    def _target():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        server.loop = loop
        runner = web.AppRunner(server.app, access_log=None)
        loop.run_until_complete(runner.setup())
        site = web.TCPSite(runner, host, actual_port)
        loop.run_until_complete(site.start())
        logger.info("Think Visualizer server active at http://%s:%d", host, actual_port)
        loop.run_forever()

    t = threading.Thread(target=_target, daemon=True)
    t.start()
    time.sleep(0.15)
    return server
