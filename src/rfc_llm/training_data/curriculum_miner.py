"""Zero-Cost ($0) Hard-Protocol Curriculum Miner for RFCs and Global Standards.

Scans RFC directories (`refrences/all_RFCs/`) and global standards corpora
(`refrences/global_standards/`) using Tier 0 frontmatter filtering (`filter_rfc_header`)
plus fast compiled structural regex scoring to classify protocols into 6 cryptographic
complexity regimes and select a balanced, high-difficulty curriculum prioritizing
multi-regime and underrepresented hard protocols over repetitive 2-party challenge-response
specifications.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from rfc_llm.document_ingestion.rfc_header_filter import (
    DISQUALIFIED_TITLE_KEYWORDS,
    FRONTMATTER_CRYPTO_REGEX,
    FRONTMATTER_PROTOCOL_REGEX,
    filter_rfc_header,
)
from rfc_llm.generate_think.hygiene import _clean_rfc_title
from rfc_llm.logging_config import get_pipeline_logger

logger = get_pipeline_logger("curriculum_miner")

__all__ = [
    "CRYPTO_REGIMES",
    "HARD_REGIMES",
    "classify_protocol_regimes",
    "mine_hard_protocol_curriculum",
]

CRYPTO_REGIMES: Tuple[str, ...] = (
    "diffie_hellman",
    "multi_party_3plus",
    "commit_then_reveal",
    "channel_layered_tls",
    "stateful_ratchet",
    "basic_two_party",
)

HARD_REGIMES: Tuple[str, ...] = (
    "diffie_hellman",
    "multi_party_3plus",
    "commit_then_reveal",
    "channel_layered_tls",
    "stateful_ratchet",
)

# Max bytes read per document to keep scanning O(ms) across 8,000+ standards files
_MAX_SCAN_BYTES = 65_536

# Directories/filenames that should never be mined as protocol specs
_SKIP_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        "__pycache__",
        "manual_pdfs",
        "node_modules",
        ".venv",
    }
)
_SKIP_FILE_STEMS: frozenset[str] = frozenset(
    {
        "license",
        "copying",
        "notice",
        "changelog",
        "contributing",
        "code_of_conduct",
        "security",
        "authors",
        "index",
        "readme",
    }
)

_NON_RFC_ALLOWED_TITLE_WORDS: frozenset[str] = frozenset(
    {"architecture", "framework", "framework for", "security mechanisms", "data model"}
)

# Weighted regex signatures for the 6 cryptographic complexity regimes
_REGIME_PATTERNS: Dict[str, Tuple[float, List[Tuple[str, re.Pattern[str]]]]] = {
    "diffie_hellman": (
        3.0,
        [
            ("diffie_hellman", re.compile(r"\bdiffie[\s-]+hellman\b", re.IGNORECASE)),
            ("ecdh", re.compile(r"\becdhe?\b|\bdhe\b|\bephemeral\s+dh\b", re.IGNORECASE)),
            ("x25519_x448", re.compile(r"\b(?:x25519|x448|curve25519|curve448|p-256|secp256r1)\b", re.IGNORECASE)),
            ("edhoc", re.compile(r"\bedhoc\b|\blike\s+edhoc\b|\bietf[\s-]+lake\b", re.IGNORECASE)),
            ("noise_framework", re.compile(r"\bnoise\s+(?:protocol|framework|handshake|pattern)\b|\bnoise_[a-z]{2}", re.IGNORECASE)),
            ("signal_x3dh", re.compile(r"\b(?:x3dh|pqxdh|signal\s+protocol)\b", re.IGNORECASE)),
            ("hkdf_extract", re.compile(r"\bhkdf[\s-]*extract\b|\bhkdf[\s-]*expand\b", re.IGNORECASE)),
            ("dh_exponent", re.compile(r"\b(?:ephemeral\s+key\s+exchange|g\^x|group\s+generator|shared\s+dh\s+secret)\b", re.IGNORECASE)),
        ],
    ),
    "stateful_ratchet": (
        3.2,
        [
            ("double_ratchet", re.compile(r"\bdouble\s+ratchet\b|\bratchet(?:ing|ed)?\s+(?:step|key|chain|state)\b", re.IGNORECASE)),
            ("mls_epoch", re.compile(r"\bmessaging\s+layer\s+security\b|\bmls\s+(?:epoch|group|key\s+schedule|commit)\b", re.IGNORECASE)),
            ("key_update", re.compile(r"\bkeyupdate\b|\bkey[\s-]+update\b|\brekey(?:ing)?\b", re.IGNORECASE)),
            ("epoch_state", re.compile(r"\bepoch\s+(?:key|secret|number|transition|state)\b|\bforward[\s-]+secrecy\s+ratchet\b", re.IGNORECASE)),
            ("kdf_chain", re.compile(r"\b(?:kdf\s+chain|chain\s+key|root\s+key|sending\s+chain|receiving\s+chain)\b", re.IGNORECASE)),
            ("stateful_pcr", re.compile(r"\b(?:pcr\s+extend|stateful\s+(?:storage|register|counter|key\s+state)|monotonic\s+counter)\b", re.IGNORECASE)),
        ],
    ),
    "commit_then_reveal": (
        2.8,
        [
            ("pkce", re.compile(r"\b(?:pkce|code_verifier|code_challenge|code_challenge_method|s256)\b", re.IGNORECASE)),
            ("commit_reveal", re.compile(r"\bcommit(?:ment)?[\s-]+(?:and|then)[\s-]+reveal\b|\breveal\s+phase\b", re.IGNORECASE)),
            ("hash_commitment", re.compile(r"\b(?:hash\s+commitment|cryptographic\s+commitment|preimage\s+reveal|hash\s+chain)\b", re.IGNORECASE)),
            ("c2pa_claim", re.compile(r"\b(?:c2pa|claim\s+hash|hard\s+binding|assertion\s+hash|content\s+credentials)\b", re.IGNORECASE)),
            ("timestamp_digest", re.compile(r"\b(?:timestamp\s+digest|messageimprint|time[\s-]*stamp\s+token|tstinfo)\b", re.IGNORECASE)),
        ],
    ),
    "multi_party_3plus": (
        2.6,
        [
            ("kdc_kerberos", re.compile(r"\b(?:kdc|key\s+distribution\s+center|kerberos|ticket[\s-]+granting)\b", re.IGNORECASE)),
            ("ace_framework", re.compile(r"\b(?:ace\s+(?:framework|profile|oauth)|ace[\s-]+oscore|oscore\s+profile\s+of\s+ace)\b", re.IGNORECASE)),
            ("ca_tsa_ttp", re.compile(r"\b(?:certificate\s+authority|certification\s+authority|trusted\s+third\s+party|time[\s-]*stamping\s+authority)\b", re.IGNORECASE)),
            ("idp_rp", re.compile(r"\b(?:identity\s+provider|relying\s+party|security\s+token\s+service|federated\s+identity)\b", re.IGNORECASE)),
            ("cellular_hss", re.compile(r"\b(?:home\s+subscriber\s+server|authentication\s+centre)\b", re.IGNORECASE)),
            ("group_manager", re.compile(r"\b(?:group\s+manager|key\s+server|three[\s-]+party|3[\s-]+party|multi[\s-]+party)\b", re.IGNORECASE)),
        ],
    ),
    "channel_layered_tls": (
        2.4,
        [
            ("dpop", re.compile(r"\bdpop\b|\bdemonstrating\s+proof[\s-]+of[\s-]+possession\b", re.IGNORECASE)),
            ("oauth21", re.compile(r"\boauth\s*2\.[01]\b|\bsender[\s-]+constrained\s+(?:token|access\s+token)\b", re.IGNORECASE)),
            ("channel_binding", re.compile(r"\b(?:channel\s+binding|tls[\s-]+unique|tls[\s-]+exporter|tls[\s-]+server[\s-]+end[\s-]+point)\b", re.IGNORECASE)),
            ("token_binding", re.compile(r"\b(?:token\s+binding|mtls|mutual\s+tls|certificate[\s-]+bound\s+access\s+token)\b", re.IGNORECASE)),
            ("acme_mcp", re.compile(r"\b(?:acme\s+(?:client|server|challenge|order)|model\s+context\s+protocol|\bmcp\s+authorization)\b", re.IGNORECASE)),
            ("secure_channel", re.compile(r"\b(?:confidential\s+channel|authenticated\s+channel|over\s+(?:https|tls)\s+channel|protected\s+tls\s+tunnel)\b", re.IGNORECASE)),
        ],
    ),
    "basic_two_party": (
        1.0,
        [
            ("challenge_response", re.compile(r"\b(?:challenge[\s-]+response|mutual\s+authentication|nonce)\b", re.IGNORECASE)),
            ("sym_asym", re.compile(r"\b(?:hmac|shared\s+secret|symmetric\s+key|public\s+key|digital\s+signature)\b", re.IGNORECASE)),
            ("handshake", re.compile(r"\b(?:handshake|key\s+establishment|session\s+key|authenticator)\b", re.IGNORECASE)),
        ],
    ),
}

# Fast co-occurrence regex pairs (zero DOTALL backtracking overhead over large files)
_COOCCUR_MULTI_PARTY_PAIRS: List[Tuple[str, re.Pattern[str], re.Pattern[str]]] = [
    (
        "oauth_as_rs",
        re.compile(r"\bauthorization\s+server\b", re.IGNORECASE),
        re.compile(r"\bresource\s+server\b", re.IGNORECASE),
    ),
    (
        "cellular_ausf_udm",
        re.compile(r"\bausf\b", re.IGNORECASE),
        re.compile(r"\budm\b", re.IGNORECASE),
    ),
    (
        "cellular_gba_bsf",
        re.compile(r"\bgba\b", re.IGNORECASE),
        re.compile(r"\bbsf\b", re.IGNORECASE),
    ),
]

_NORMATIVE_FLOW_RE = re.compile(
    r"\b(?:MUST|SHALL|SHOULD)\b[^\n]{0,120}\b(?:send|transmit|verify|validate|decrypt|compute|sign|encrypt)\b",
    re.IGNORECASE,
)
_DIAGRAM_ARROW_RE = re.compile(r"(?:--->|<---|-->|<--|->|<-)\s*[A-Za-z0-9_(\[]")

_RFC_FILENAME_RE = re.compile(r"^rfc(\d+)(?:\.[^.]+)?$", re.IGNORECASE)
_DRAFT_REVISION_RE = re.compile(r"^(draft-[a-z0-9-]+?)(?:-\d{2})?$", re.IGNORECASE)


def classify_protocol_regimes(
    text: str,
    *,
    title: str = "",
    filename: str = "",
    algebra: Optional[str] = None,
    feature_tags: Optional[Sequence[str]] = None,
    role_count: Optional[int] = None,
) -> Dict[str, Any]:
    """Classifies a protocol specification into the 6 cryptographic complexity regimes and computes
    a composite `difficulty_score` prioritizing multi-regime and underrepresented hard protocols.
    """
    combined = f"{title}\n{filename}\n{text or ''}"
    tags_set = {str(t).strip().lower() for t in (feature_tags or []) if t}
    alg_norm = str(algebra or "").strip().lower()

    regime_hits: Dict[str, List[str]] = {}
    regime_scores: Dict[str, float] = {}

    for regime, (weight, pattern_list) in _REGIME_PATTERNS.items():
        hits: List[str] = []
        for label, pat in pattern_list:
            if pat.search(combined):
                hits.append(label)
        if regime == "multi_party_3plus":
            for label, pat_a, pat_b in _COOCCUR_MULTI_PARTY_PAIRS:
                if pat_a.search(combined) and pat_b.search(combined):
                    hits.append(label)
        if hits:
            regime_hits[regime] = hits
            # Base weight + diminishing density bonus per distinct signal
            density_bonus = min(1.5, 0.35 * (len(hits) - 1))
            regime_scores[regime] = round(weight + density_bonus, 3)

    # Structural overrides from formal CPSA metadata when available
    if alg_norm == "diffie-hellman" or "diffie-hellman" in tags_set or "uniq-gen" in tags_set:
        regime_hits.setdefault("diffie_hellman", []).append("cpsa_dh_algebra")
        regime_scores["diffie_hellman"] = max(regime_scores.get("diffie_hellman", 0.0), 3.2)

    if "locn" in tags_set:
        regime_hits.setdefault("stateful_ratchet", []).append("cpsa_stateful_locn")
        regime_scores["stateful_ratchet"] = max(regime_scores.get("stateful_ratchet", 0.0), 3.0)

    if "conf" in tags_set or "auth" in tags_set:
        regime_hits.setdefault("channel_layered_tls", []).append("cpsa_conf_auth_channel")
        regime_scores["channel_layered_tls"] = max(regime_scores.get("channel_layered_tls", 0.0), 2.5)

    if role_count is not None and role_count >= 3:
        regime_hits.setdefault("multi_party_3plus", []).append(f"cpsa_{role_count}_roles")
        regime_scores["multi_party_3plus"] = max(regime_scores.get("multi_party_3plus", 0.0), 2.8)

    hard_matched = [r for r in HARD_REGIMES if r in regime_scores]
    matched_regimes = list(hard_matched)
    if "basic_two_party" in regime_scores or not matched_regimes:
        if not matched_regimes:
            regime_scores.setdefault("basic_two_party", 1.0)
            regime_hits.setdefault("basic_two_party", ["default_two_party"])
        if "basic_two_party" not in matched_regimes:
            matched_regimes.append("basic_two_party")

    if hard_matched:
        # Primary regime = highest-scoring hard regime (deterministic tie-break by HARD_REGIMES order)
        primary_regime = max(
            hard_matched,
            key=lambda r: (regime_scores[r], -HARD_REGIMES.index(r)),
        )
    else:
        primary_regime = "basic_two_party"

    # Composite difficulty score:
    # - Sum of hard-regime scores (or basic score if basic-only)
    # - Multi-regime synergy bonus (+1.5 per additional hard regime beyond the first)
    # - Normative specification & message-flow diagram bonus (+0.5 each)
    if hard_matched:
        base_score = sum(regime_scores[r] for r in hard_matched)
        synergy_bonus = 1.5 * max(0, len(hard_matched) - 1)
    else:
        base_score = regime_scores.get("basic_two_party", 1.0)
        synergy_bonus = 0.0

    flow_bonus = 0.0
    if _NORMATIVE_FLOW_RE.search(text or ""):
        flow_bonus += 0.5
    if _DIAGRAM_ARROW_RE.search(text or ""):
        flow_bonus += 0.5

    difficulty_score = round(base_score + synergy_bonus + flow_bonus, 3)

    return {
        "primary_regime": primary_regime,
        "matched_regimes": matched_regimes,
        "hard_regimes": hard_matched,
        "regime_scores": regime_scores,
        "regime_hits": regime_hits,
        "difficulty_score": difficulty_score,
    }


def _extract_markdown_or_draft_title(head_lines: List[str], stem: str) -> str:
    """Extracts a clean document title from Markdown `#` headings, `Protocol-Title:`, or IETF drafts."""
    for ln in head_lines[:40]:
        m_pt = re.match(r"^(?:Protocol-Title|Title)\s*:\s*(.+)$", ln.strip(), re.IGNORECASE)
        if m_pt and m_pt.group(1).strip():
            return m_pt.group(1).strip()
        m_md = re.match(r"^#\s+(.+)$", ln.strip())
        if m_md and m_md.group(1).strip():
            return m_md.group(1).strip().rstrip("#").strip()

    # IETF Internet-Draft style: centered block immediately preceding "Abstract"
    abs_idx = next(
        (i for i, l in enumerate(head_lines[:90]) if re.match(r"^\s*Abstract\s*$", l, re.IGNORECASE)),
        None,
    )
    if abs_idx is not None:
        title_lines: List[str] = []
        idx = abs_idx - 1
        while idx >= 0 and not head_lines[idx].strip():
            idx -= 1
        # Skip trailing draft filename line right above Abstract (e.g. draft-ietf-ace-...)
        if idx >= 0 and re.match(r"^draft-[a-z0-9-]+$", head_lines[idx].strip(), re.IGNORECASE):
            idx -= 1
            while idx >= 0 and not head_lines[idx].strip():
                idx -= 1
        while idx >= 0 and head_lines[idx].strip():
            s = head_lines[idx].strip()
            if re.search(
                r"(?:Internet-Draft|Intended status:|Expires:|Working Group|Category:|ISSN:|Document-ID:)",
                s,
                re.IGNORECASE,
            ):
                break
            title_lines.insert(0, s)
            idx -= 1
        if title_lines:
            return re.sub(r"\s+", " ", " ".join(title_lines)).strip()

    return re.sub(r"[_-]+", " ", stem).strip()


def _evaluate_candidate_file(file_path: Path) -> Optional[Dict[str, Any]]:
    """Evaluates a single RFC or global standard file at $0 cost. Returns candidate dict or None."""
    stem_low = file_path.stem.lower()
    if stem_low in _SKIP_FILE_STEMS:
        return None
    if stem_low.startswith("download_manifest"):
        return None

    try:
        with open(file_path, "rb") as fh:
            raw_bytes = fh.read(_MAX_SCAN_BYTES)
        if b"\x00" in raw_bytes[:2048]:
            return None  # Binary file
        head_text = raw_bytes.decode("utf-8", errors="replace").lstrip("\ufeff")
    except Exception as exc:
        logger.debug("Skipping unreadable file %s: %s", file_path, exc)
        return None

    lines = head_text.splitlines()
    line_count = len(lines)
    top_100 = "\n".join(lines[:100])

    is_rfc = bool(
        re.search(r"Request for Comments:\s*#?\d+", top_100, re.IGNORECASE)
        or _RFC_FILENAME_RE.match(file_path.name)
    )
    has_doc_id = bool(re.search(r"^Document-ID:", top_100, re.MULTILINE | re.IGNORECASE))

    if is_rfc or has_doc_id:
        res = filter_rfc_header(head_text)
        if not res.is_eligible:
            return None
        doc_id = res.rfc_id or file_path.stem
        raw_title = res.title or ""
        if not raw_title or re.match(r"^[-=]{3,}$", raw_title.strip()):
            raw_title = _extract_markdown_or_draft_title(lines, file_path.stem)
        title = _clean_rfc_title(raw_title)
        source_type = "rfc" if is_rfc else "global_standard"
    else:
        # Non-RFC `.txt`/`.md` standard (e.g., Internet-Draft, GitHub/W3C/Signal/Noise/FIDO/MCP spec)
        if line_count < 30:
            return None
        title = _clean_rfc_title(_extract_markdown_or_draft_title(lines, file_path.stem))
        title_low = title.lower()
        active_blacklist = [
            kw for kw in DISQUALIFIED_TITLE_KEYWORDS if kw.strip().lower() not in _NON_RFC_ALLOWED_TITLE_WORDS
        ]
        if any(kw in title_low for kw in active_blacklist):
            return None
        # Also screen out pure YANG / MIB / JSON-schema-only files
        if re.search(r"\byang\s+module\b|\bdefinitions\s+of\s+managed\s+objects\b", title_low):
            return None
        if not FRONTMATTER_CRYPTO_REGEX.search(head_text) or not FRONTMATTER_PROTOCOL_REGEX.search(head_text):
            return None
        draft_m = re.search(r"\b(draft-[a-z0-9-]+-\d{2})\b", top_100, re.IGNORECASE)
        doc_id = draft_m.group(1) if draft_m else file_path.stem
        source_type = "internet_draft" if draft_m else "global_standard"

    regime_info = classify_protocol_regimes(
        head_text,
        title=title,
        filename=file_path.name,
    )

    return {
        "path": str(file_path.resolve()),
        "relative_hint": file_path.name,
        "document_id": doc_id,
        "title": title,
        "source_type": source_type,
        "line_count_scanned": line_count,
        "primary_regime": regime_info["primary_regime"],
        "matched_regimes": regime_info["matched_regimes"],
        "hard_regimes": regime_info["hard_regimes"],
        "difficulty_score": regime_info["difficulty_score"],
        "regime_scores": regime_info["regime_scores"],
        "regime_hits": regime_info["regime_hits"],
    }


def _dedup_key_for_candidate(cand: Dict[str, Any]) -> str:
    """Computes a canonical deduplication key merging draft revisions and duplicate mirror copies."""
    doc_id = str(cand.get("document_id") or "").strip().lower()
    doc_id = re.sub(r"__(?:verbatim|rfc_style|debloated)$", "", doc_id)
    # RFC canonical key
    m_rfc = re.search(r"\brfc[\s_-]*(\d+)\b", doc_id)
    if m_rfc:
        return f"rfc_{m_rfc.group(1)}"
    # Internet-Draft revision-invariant key
    m_draft = _DRAFT_REVISION_RE.match(doc_id)
    if m_draft:
        return re.sub(r"[^a-z0-9]+", "_", m_draft.group(1).lower()).strip("_")
    # Also check filename stem for draft revision
    stem = Path(cand["path"]).stem.lower()
    stem_clean = re.sub(r"__(?:verbatim|rfc_style|debloated)$", "", stem)
    m_draft_stem = _DRAFT_REVISION_RE.match(stem_clean)
    if m_draft_stem:
        return re.sub(r"[^a-z0-9]+", "_", m_draft_stem.group(1).lower()).strip("_")
    # Strip organization prefix like `SIGSTORE_SPECS-pqc-design` -> match `pqc-design` via title if long enough
    norm_doc = re.sub(r"[^a-z0-9]+", "_", (doc_id or stem_clean)).strip("_")
    return norm_doc or stem_clean


def _title_dedup_key(cand: Dict[str, Any]) -> Optional[str]:
    title = str(cand.get("title") or "").strip().lower()
    norm = re.sub(r"[^a-z0-9]+", "_", title).strip("_")
    if len(norm) >= 16 and norm not in ("untitled", "protocol_specification", "security_considerations"):
        return f"title:{norm}"
    return None


def _source_preference_rank(path_str: str) -> int:
    """Prefers canonical full protocol specs over duplicate paired slices."""
    low = path_str.lower()
    if "/paired_slices/" in low:
        return 0
    if "/all_rfcs/" in low:
        return 3
    if "/protocols_txt_v2/" in low or "/protocols_txt/" in low:
        return 2
    return 1


def _select_balanced_top_k(candidates: List[Dict[str, Any]], top_k: int) -> List[Dict[str, Any]]:
    """Selects up to `top_k` candidates balanced across all present hard regimes via round-robin
    priority over the 5 hard regimes, then fills remaining slots by global `difficulty_score`."""
    if top_k <= 0 or not candidates:
        return []

    def _sort_key(c: Dict[str, Any]) -> Tuple[float, int, str]:
        return (-float(c["difficulty_score"]), -len(c["hard_regimes"]), str(c["document_id"]))

    by_primary: Dict[str, List[Dict[str, Any]]] = {r: [] for r in CRYPTO_REGIMES}
    for cand in candidates:
        by_primary.setdefault(cand["primary_regime"], []).append(cand)
    for r in by_primary:
        by_primary[r].sort(key=_sort_key)

    selected: List[Dict[str, Any]] = []
    selected_paths: Set[str] = set()

    # Round-robin across hard regimes first so no single regime monopolizes top_k
    cursors = {r: 0 for r in HARD_REGIMES}
    while len(selected) < top_k:
        progressed = False
        for regime in HARD_REGIMES:
            if len(selected) >= top_k:
                break
            bucket = by_primary.get(regime, [])
            while cursors[regime] < len(bucket):
                cand = bucket[cursors[regime]]
                cursors[regime] += 1
                if cand["path"] not in selected_paths:
                    selected.append(cand)
                    selected_paths.add(cand["path"])
                    progressed = True
                    break
        if not progressed:
            break

    # Fill any remaining slots from basic_two_party or remaining global pool
    if len(selected) < top_k:
        remaining = [c for c in candidates if c["path"] not in selected_paths]
        remaining.sort(key=_sort_key)
        for cand in remaining:
            if len(selected) >= top_k:
                break
            selected.append(cand)
            selected_paths.add(cand["path"])

    selected.sort(key=_sort_key)
    return selected


def _collect_scannable_files(source_dirs: Sequence[Path], max_files: Optional[int]) -> List[Path]:
    """Deterministically collects `.txt` and `.md` files across `source_dirs`."""
    files: List[Path] = []
    seen: Set[Path] = set()

    for raw_dir in source_dirs:
        root = Path(raw_dir).resolve()
        if not root.exists():
            logger.warning("Curriculum source path does not exist: %s", root)
            continue
        if root.is_file():
            if root.suffix.lower() in (".txt", ".md") and root not in seen:
                seen.add(root)
                files.append(root)
            continue
        for candidate in sorted(root.rglob("*")):
            if not candidate.is_file():
                continue
            if candidate.suffix.lower() not in (".txt", ".md"):
                continue
            if any(part.startswith(".") or part in _SKIP_DIR_NAMES for part in candidate.parts):
                continue
            resolved = candidate.resolve()
            if resolved not in seen:
                seen.add(resolved)
                files.append(resolved)
                if max_files is not None and len(files) >= max_files:
                    return files
    return files


def mine_hard_protocol_curriculum(
    source_dirs: Sequence[Path],
    output_path: Optional[Path] = None,
    *,
    max_files: Optional[int] = None,
    top_k: int = 100,
) -> Dict[str, Any]:
    """Scans RFC and global standards directories at $0 cost, classifies documents into 6
    cryptographic complexity regimes, deduplicates near-duplicate revisions, and selects
    a balanced `top_k` hard-protocol curriculum manifest.
    """
    start_ts = time.monotonic()
    files = _collect_scannable_files(source_dirs, max_files=max_files)
    logger.info(
        "Starting $0 hard-protocol curriculum scan across %d source(s) (%d scannable files, top_k=%d)",
        len(source_dirs),
        len(files),
        top_k,
    )

    # Temporarily silence per-file INFO logs from rfc_header_filter during bulk corpus scans
    hf_logger = logging.getLogger("rfc_llm.header_filter")
    prev_hf_level = hf_logger.level
    hf_logger.setLevel(logging.WARNING)

    raw_eligible: List[Dict[str, Any]] = []
    filtered_out = 0
    try:
        for idx, file_path in enumerate(files, start=1):
            cand = _evaluate_candidate_file(file_path)
            if cand is None:
                filtered_out += 1
            else:
                raw_eligible.append(cand)
            if idx % 1000 == 0 or idx == len(files):
                logger.info(
                    "Curriculum scan progress: %d/%d files | eligible=%d | filtered_out=%d",
                    idx,
                    len(files),
                    len(raw_eligible),
                    filtered_out,
                )
    finally:
        hf_logger.setLevel(prev_hf_level)

    # Deduplicate near-duplicate revisions and mirrored copies (by canonical doc key AND exact title)
    dedup_map: Dict[str, Dict[str, Any]] = {}
    title_to_key: Dict[str, str] = {}
    for cand in raw_eligible:
        key = _dedup_key_for_candidate(cand)
        t_key = _title_dedup_key(cand)
        if key not in dedup_map and t_key and t_key in title_to_key:
            key = title_to_key[t_key]
        cand["dedup_key"] = key
        if t_key and t_key not in title_to_key:
            title_to_key[t_key] = key

        existing = dedup_map.get(key)
        if existing is None:
            dedup_map[key] = cand
        else:
            new_rank = (
                _source_preference_rank(cand["path"]),
                float(cand["difficulty_score"]),
                int(cand["line_count_scanned"]),
            )
            old_rank = (
                _source_preference_rank(existing["path"]),
                float(existing["difficulty_score"]),
                int(existing["line_count_scanned"]),
            )
            if new_rank > old_rank:
                dedup_map[key] = cand

    deduped = list(dedup_map.values())
    by_regime_counter = Counter(c["primary_regime"] for c in deduped)
    by_regime = {r: int(by_regime_counter.get(r, 0)) for r in CRYPTO_REGIMES}

    top_candidates = _select_balanced_top_k(deduped, top_k=top_k)
    top_k_counter = Counter(c["primary_regime"] for c in top_candidates)
    top_k_by_regime = {r: int(top_k_counter.get(r, 0)) for r in CRYPTO_REGIMES}
    recommended_cli_paths = [c["path"] for c in top_candidates]

    elapsed_ms = round((time.monotonic() - start_ts) * 1000.0, 2)
    written_output: Optional[str] = None
    summary: Dict[str, Any] = {
        "source_dirs": [str(Path(d).resolve()) for d in source_dirs],
        "total_scanned": len(files),
        "eligible_candidates": len(raw_eligible),
        "deduplicated_candidates": len(deduped),
        "filtered_out_count": filtered_out,
        "by_regime": by_regime,
        "top_k": top_k,
        "top_k_by_regime": top_k_by_regime,
        "top_candidates": top_candidates,
        "recommended_cli_paths": recommended_cli_paths,
        "output_path": None,
        "elapsed_ms": elapsed_ms,
    }

    if output_path is not None:
        out_p = Path(output_path).resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        written_output = str(out_p)
        summary["output_path"] = written_output
        out_p.write_text(json.dumps(summary, indent=2), encoding="utf-8")
        logger.info("Wrote hard-protocol curriculum manifest to %s", out_p)

    logger.info(
        "Curriculum mining complete in %.1f ms | scanned=%d | eligible=%d | deduped=%d | "
        "selected=%d | by_regime=%s | top_k_by_regime=%s",
        elapsed_ms,
        len(files),
        len(raw_eligible),
        len(deduped),
        len(top_candidates),
        by_regime,
        top_k_by_regime,
    )
    return summary
