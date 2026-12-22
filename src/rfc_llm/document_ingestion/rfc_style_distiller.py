"""Lossless RFC-Style Protocol Slice Distiller & Shared-Stem Companion Cache.

Produces `<stem>__rfc_style.txt` paired side-by-side with `<stem>__verbatim.txt`
and `<stem>__debloated.txt` inside per-protocol directories:
`refrences/global_standards/paired_slices/<stem>/` and `<run>/<stem>/slices/`,
linked by `Verbatim-SHA256` for $0.00 cross-run cache hits.
"""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import re
from pathlib import Path
from typing import Dict, Optional, Tuple
import litellm

from rfc_llm.document_ingestion.programmatic_debloater import debloat_protocol_slice
from rfc_llm.logging_config import get_pipeline_logger
from rfc_llm.prompt_loader import (
    PROMPT_RFC_STYLE_DISTILLER,
    load_prompt,
)
from rfc_llm.system_config import SYSTEM_CONFIG, complete_llm_request

logger = get_pipeline_logger("rfc_style_distiller")

PAIRED_INDEX_HEADER = [
    "stem",
    "doc_id",
    "protocol_title",
    "source_file",
    "verbatim_file",
    "debloated_file",
    "rfc_style_file",
    "verbatim_sha256",
    "raw_chars",
    "debloated_chars",
    "rfc_style_chars",
    "distiller_model",
    "updated_at_utc",
]

_HEADER_DIVIDER = "=" * 72

_FIDELITY_STOPWORDS = {
    "THE", "AND", "FOR", "WITH", "FROM", "THAT", "THIS", "MUST", "SHALL", "SHOULD",
    "MAY", "NOT", "REQUIRED", "OPTIONAL", "RECOMMENDED", "SECTION", "RFC", "TABLE",
    "FIGURE", "PAGE", "NOTE", "HTTP", "HTTPS", "JSON", "URL", "URI", "UTF", "ASCII",
    "HTML", "XML", "GET", "POST", "PUT", "DELETE", "HEAD", "STATUS", "CODE", "ERROR",
    "CLIENT", "SERVER", "USER", "HOST", "DATA", "TEXT", "NAME", "TYPE", "VALUE",
    "LIST", "TRUE", "FALSE", "NULL", "NONE", "WHEN", "WHERE", "THEN", "ELSE", "ONLY",
    "BOTH", "EACH", "INTO", "OVER", "UPON", "USED", "USES", "USING", "BEEN", "HAVE",
    "WILL", "SUCH", "ALSO", "MORE", "LESS", "THAN", "THEM", "THEY", "THEIR", "WHAT",
    "WHICH", "WHILE", "AFTER", "BEFORE", "UNDER", "ABOVE", "BELOW", "BETWEEN",
}

_CRYPTO_PRIMITIVE_RE = re.compile(
    r"\b(?:SHA-?(?:1|224|256|384|512)|HMAC(?:-[A-Z0-9]+)?|HKDF(?:-[A-Z0-9]+)?|"
    r"AES(?:-\d+)?(?:-(?:GCM|CBC|CTR|CCM|KW))?|CHACHA20(?:-POLY1305)?|"
    r"RSA(?:-[A-Z0-9]+)?|ECDSA|ED25519|ED448|X25519|X448|ECDH|ECDHE|DH|DHE|"
    r"PKCE|DPOP|S256|JWT|JWS|JWE|JWK|OAUTH|OIDC|MTLS|TLS|DTLS|IKEV2|OSCORE|AEAD|"
    r"PBKDF2|SCRYPT|ARGON2|MAC|KDF|PRF|PRK|OKM|NONCE|SALT|IV|AD|AAD)\b",
    re.IGNORECASE,
)

_IDENTIFIER_TOKEN_RE = re.compile(
    r"\b(?:[a-z][a-z0-9]*(?:_[a-z0-9]+)+|[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+|"
    r"[A-Z][a-z]+[A-Z][A-Za-z0-9]*|[A-Z]{2,}[0-9]+[A-Z0-9]*)\b"
)


def _strip_provenance_header(rfc_style_text: str) -> str:
    if _HEADER_DIVIDER in (rfc_style_text or ""):
        return rfc_style_text.split(_HEADER_DIVIDER, 1)[1].strip()
    return (rfc_style_text or "").strip()


def _extract_salient_protocol_tokens(text: str) -> Dict[str, str]:
    """Extracts high-signal cryptographic primitive names and protocol field identifiers.
    Returns `{lowercase_key: canonical_source_spelling}` capped at the most salient tokens.
    """
    counts: Dict[str, int] = {}
    spellings: Dict[str, str] = {}

    for m in _CRYPTO_PRIMITIVE_RE.finditer(text or ""):
        tok = m.group(0)
        key = tok.lower()
        if tok.upper() in _FIDELITY_STOPWORDS:
            continue
        counts[key] = counts.get(key, 0) + 3
        spellings.setdefault(key, tok)

    for m in _IDENTIFIER_TOKEN_RE.finditer(text or ""):
        tok = m.group(0)
        if len(tok) < 3 or tok.upper() in _FIDELITY_STOPWORDS:
            continue
        key = tok.lower()
        counts[key] = counts.get(key, 0) + 1
        spellings.setdefault(key, tok)

    # Sort by frequency descending, then deterministic alphabetical order; keep top 30
    ranked = sorted(counts.keys(), key=lambda k: (-counts[k], k))[:30]
    return {k: spellings[k] for k in ranked}


def audit_rfc_style_fidelity(
    debloated_slice: str,
    rfc_style_text: str,
    *,
    min_token_recall: float = 0.55,
) -> Dict[str, object]:
    """Deterministic fidelity audit verifying that `--rfc-style` distillation did not drop
    core cryptographic/protocol identifiers or distort RFC 2119 `MUST`/`SHALL` vs `SHOULD`/`MAY` norms.
    """
    src = (debloated_slice or "").strip()
    body = _strip_provenance_header(rfc_style_text)
    violations: list[str] = []

    if not body:
        return {
            "passed": False,
            "crypto_token_recall": 0.0,
            "preserved_tokens": [],
            "missing_tokens": [],
            "source_must_count": 0,
            "distilled_must_count": 0,
            "source_should_may_count": 0,
            "distilled_should_may_count": 0,
            "violations": ["Distilled --rfc-style body is empty."],
        }

    # 1. Non-triviality check
    if len(src) >= 400 and len(body) < 100:
        violations.append(
            f"Distilled body is suspiciously short ({len(body)} chars vs {len(src)} source chars)."
        )

    # 2. Cryptographic & protocol identifier preservation recall
    src_tokens = _extract_salient_protocol_tokens(src)
    body_lower = body.lower()
    preserved: list[str] = []
    missing: list[str] = []
    for key, canon in src_tokens.items():
        if re.search(rf"(?<![a-z0-9_]){re.escape(key)}(?![a-z0-9_])", body_lower):
            preserved.append(canon)
        else:
            missing.append(canon)

    recall = (len(preserved) / len(src_tokens)) if src_tokens else 1.0
    if len(src_tokens) >= 4 and recall < min_token_recall:
        violations.append(
            f"Low cryptographic/identifier fidelity: only {len(preserved)}/{len(src_tokens)} "
            f"({recall:.0%}, threshold {min_token_recall:.0%}) key source tokens preserved "
            f"(missing: {', '.join(missing[:8])})."
        )

    # 3. RFC 2119 normative modality fidelity (MUST/SHALL vs SHOULD/MAY/OPTIONAL)
    src_must = len(re.findall(r"\b(?:MUST|SHALL|REQUIRED)\b", src))
    dist_must = len(re.findall(r"\b(?:MUST|SHALL|REQUIRED)\b", body))
    src_opt = len(re.findall(r"\b(?:SHOULD|MAY|OPTIONAL|RECOMMENDED)\b", src))
    dist_opt = len(re.findall(r"\b(?:SHOULD|MAY|OPTIONAL|RECOMMENDED)\b", body))

    if src_must == 0 and src_opt >= 2 and dist_must >= 3:
        violations.append(
            f"RFC 2119 modality inflation: source had 0 MUST/SHALL clauses (only {src_opt} SHOULD/MAY/OPTIONAL), "
            f"but distilled --rfc-style invented {dist_must} MUST/SHALL clauses."
        )
    elif src_must >= 4 and dist_must == 0:
        violations.append(
            f"RFC 2119 normative erasure: source had {src_must} MUST/SHALL requirements, "
            "but distilled --rfc-style preserved 0 MUST/SHALL clauses."
        )

    return {
        "passed": len(violations) == 0,
        "crypto_token_recall": round(recall, 4),
        "preserved_tokens": preserved,
        "missing_tokens": missing,
        "source_must_count": src_must,
        "distilled_must_count": dist_must,
        "source_should_may_count": src_opt,
        "distilled_should_may_count": dist_opt,
        "violations": violations,
    }


def build_paired_modeling_context(
    rfc_style_slice: Optional[str],
    debloated_slice: str,
    *,
    max_verbatim_chars: int = 48000,
) -> str:
    """Combines a fidelity-verified `--rfc-style` projection with the authoritative debloated
    verbatim specification slice so Stage 2 and Stage 5 never rely on a blind distillation alone.
    """
    clean_debloated = (debloated_slice or "").strip()
    if not rfc_style_slice or not rfc_style_slice.strip():
        return clean_debloated
    verbatim_excerpt = clean_debloated[:max_verbatim_chars]
    if len(clean_debloated) > max_verbatim_chars:
        verbatim_excerpt += "\n... [Remaining verbatim excerpt truncated at 48,000-char limit] ..."
    return (
        "=== VERIFIED RFC-STYLE PROTOCOL SUMMARY (Structural & Flight Guide) ===\n"
        f"{rfc_style_slice.strip()}\n\n"
        "=== AUTHORITATIVE VERBATIM SPECIFICATION EXCERPT (Ground Truth — Overrides Summary on Any Conflict) ===\n"
        f"{verbatim_excerpt}"
    )


def get_paired_slices_dir(paired_dir: Optional[Path] = None) -> Path:
    target = paired_dir or (SYSTEM_CONFIG.PROJECT_ROOT / "refrences" / "global_standards" / "paired_slices")
    target.mkdir(parents=True, exist_ok=True)
    return target


def sanitize_paired_stem(raw_stem: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "_", (raw_stem or "protocol").strip()).strip("_.")
    return (cleaned[:96] or "protocol").lower()


def compute_text_sha256(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _parse_cached_sha256(cached_text: str) -> Optional[str]:
    for line in cached_text.splitlines()[:20]:
        if line.startswith("Verbatim-SHA256:"):
            return line.split(":", 1)[1].strip().lower()
    return None


def _parse_cached_distiller_model(cached_text: str) -> str:
    for line in cached_text.splitlines()[:20]:
        if line.startswith("Distiller-Model:"):
            return line.split(":", 1)[1].strip()
    return ""


def _strip_distiller_preamble(raw_response: str) -> str:
    text = (raw_response or "").strip()
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:text|txt|markdown|md|rfc)?\s*\n?", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\n?```\s*$", "", text).strip()
    return text


def _upsert_paired_index(index_path: Path, entry: Dict[str, str]) -> None:
    rows = []
    if index_path.exists() and index_path.stat().st_size > 0:
        try:
            with open(index_path, "r", encoding="utf-8", errors="ignore", newline="") as f:
                rows = [r for r in csv.DictReader(f) if r.get("stem")]
        except Exception:
            rows = []

    updated = False
    for idx, row in enumerate(rows):
        if row.get("stem") == entry["stem"]:
            rows[idx] = entry
            updated = True
            break
    if not updated:
        rows.append(entry)

    tmp = index_path.with_suffix(".csv.tmp")
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=PAIRED_INDEX_HEADER, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    tmp.replace(index_path)


def synthesize_or_load_rfc_style_slice(
    stem: str,
    doc_id: str,
    protocol_name: str,
    verbatim_slice: str,
    debloated_slice: Optional[str] = None,
    source_file: Optional[Path] = None,
    selected_sections: Optional[list] = None,
    run_output_dir: Optional[Path] = None,
    paired_dir: Optional[Path] = None,
    model: Optional[str] = None,
    refresh: bool = False,
    max_tokens: Optional[int] = None,
    timeout: Optional[int] = None,
) -> Tuple[str, Dict[str, object]]:
    """Generates or loads cached `<stem>__rfc_style.txt` paired with `<stem>__verbatim.txt`.

    Returns `(rfc_style_text, metadata_dict)` where `metadata_dict["cache_hit"]` is True
    when the cached companion in `paired_slices/` matched `Verbatim-SHA256` at $0.00 cost.
    """
    canon_stem = sanitize_paired_stem(stem)
    cache_dir = get_paired_slices_dir(paired_dir)
    proto_cache_dir = cache_dir / canon_stem
    proto_cache_dir.mkdir(parents=True, exist_ok=True)
    verbatim_sha = compute_text_sha256(verbatim_slice)

    if debloated_slice is None:
        is_non_rfc = not re.match(r"^rfc\s*\d+$", (doc_id or "").strip(), re.IGNORECASE)
        debloated_slice, debloat_stats = debloat_protocol_slice(verbatim_slice, is_non_rfc=is_non_rfc)
    else:
        debloat_stats = {
            "raw_chars": len(verbatim_slice),
            "debloated_chars": len(debloated_slice),
            "saved_chars": max(0, len(verbatim_slice) - len(debloated_slice)),
        }

    cache_verbatim_path = proto_cache_dir / f"{canon_stem}__verbatim.txt"
    cache_debloated_path = proto_cache_dir / f"{canon_stem}__debloated.txt"
    cache_rfc_style_path = proto_cache_dir / f"{canon_stem}__rfc_style.txt"

    # Auto-migrate legacy flat paired_slices/<stem>__*.txt into paired_slices/<stem>/
    for suffix, dest_path in (
        ("verbatim", cache_verbatim_path),
        ("debloated", cache_debloated_path),
        ("rfc_style", cache_rfc_style_path),
    ):
        legacy_flat = cache_dir / f"{canon_stem}__{suffix}.txt"
        if legacy_flat.exists() and not dest_path.exists():
            legacy_flat.replace(dest_path)

    cache_hit = False
    rfc_style_text = ""
    model_name = ""

    if not refresh and cache_rfc_style_path.exists():
        existing = cache_rfc_style_path.read_text(encoding="utf-8", errors="ignore")
        cached_sha = _parse_cached_sha256(existing)
        if cached_sha == verbatim_sha and existing.strip():
            rfc_style_text = existing
            cache_hit = True
            try:
                cfg = SYSTEM_CONFIG.resolve_stage_llm_config(
                    "distill",
                    model=model,
                    max_tokens=max_tokens,
                    timeout=timeout,
                )
                model_name = cfg.model
            except ValueError:
                model_name = _parse_cached_distiller_model(existing)
            logger.info(
                "RFC-Style Cache HIT ($0.00): %s/%s (sha256=%s...)",
                canon_stem,
                cache_rfc_style_path.name,
                verbatim_sha[:12],
            )

    if not cache_hit:
        cfg = SYSTEM_CONFIG.resolve_stage_llm_config(
            "distill",
            model=model,
            max_tokens=max_tokens,
            timeout=timeout,
        )
        model_name = cfg.model
        system_prompt = load_prompt(PROMPT_RFC_STYLE_DISTILLER)
        logger.info(
            "Synthesizing RFC-style slice for %s ('%s') via %s (input %d -> %d debloated chars)",
            doc_id,
            protocol_name,
            model_name,
            len(verbatim_slice),
            len(debloated_slice),
        )
        sections_str = ", ".join(selected_sections or []) or "all"
        user_prompt = (
            f"Document ID: {doc_id}\n"
            f"Protocol Name: {protocol_name}\n"
            f"Source Sections: {sections_str}\n\n"
            "Convert the following $0-debloated verbatim specification slice into the clean RFC-Style "
            "cryptographic specification format without altering any field names, cryptographic formulas, "
            "or omitted checks:\n\n"
            f"{debloated_slice}"
        )
        llm_kwargs = SYSTEM_CONFIG.get_llm_kwargs(
            model_name,
            temperature=cfg.temperature if cfg.temperature is not None else 0.0,
            max_tokens=cfg.max_tokens,
            json_mode=False,
        )
        response = complete_llm_request(
            llm_kwargs,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            timeout=cfg.timeout,
            num_retries=0,
            completion_fn=litellm.completion,
            stage="distill",
        )
        from rfc_llm.cost_tracker import GLOBAL_COST_TRACKER
        GLOBAL_COST_TRACKER.record_llm_call(response, role="distiller", model_name=model_name, stage=1)

        body = _strip_distiller_preamble(response.choices[0].message.content or "")
        if not body:
            body = debloated_slice

        try:
            portable_src = str(source_file.resolve().relative_to(SYSTEM_CONFIG.PROJECT_ROOT.resolve())) if source_file else ""
        except Exception:
            portable_src = str(source_file or "")

        provenance_header = "\n".join([
            f"Document-ID: {doc_id}",
            f"Protocol-Title: {protocol_name}",
            f"Source-File: {portable_src}",
            f"Verbatim-Companion: {canon_stem}__verbatim.txt",
            f"Debloated-Companion: {canon_stem}__debloated.txt",
            f"Verbatim-SHA256: {verbatim_sha}",
            f"Source-Sections: {sections_str}",
            f"Distiller-Model: {model_name}",
            _HEADER_DIVIDER,
            "",
        ])
        rfc_style_text = provenance_header + body.rstrip() + "\n"

        # Persist paired companions inside per-protocol cache directory
        cache_verbatim_path.write_text(verbatim_slice, encoding="utf-8")
        cache_debloated_path.write_text(debloated_slice, encoding="utf-8")
        cache_rfc_style_path.write_text(rfc_style_text, encoding="utf-8")

        _upsert_paired_index(
            cache_dir / "PAIRED_INDEX.csv",
            {
                "stem": canon_stem,
                "doc_id": doc_id,
                "protocol_title": protocol_name,
                "source_file": portable_src,
                "verbatim_file": f"{canon_stem}/{cache_verbatim_path.name}",
                "debloated_file": f"{canon_stem}/{cache_debloated_path.name}",
                "rfc_style_file": f"{canon_stem}/{cache_rfc_style_path.name}",
                "verbatim_sha256": verbatim_sha,
                "raw_chars": str(len(verbatim_slice)),
                "debloated_chars": str(len(debloated_slice)),
                "rfc_style_chars": str(len(rfc_style_text)),
                "distiller_model": model_name,
                "updated_at_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
        )
    else:
        if not cache_verbatim_path.exists():
            cache_verbatim_path.write_text(verbatim_slice, encoding="utf-8")
        if not cache_debloated_path.exists():
            cache_debloated_path.write_text(debloated_slice, encoding="utf-8")

    run_rfc_style_path: Optional[Path] = None
    if run_output_dir is not None:
        run_slices_dir = run_output_dir / "slices"
        run_slices_dir.mkdir(parents=True, exist_ok=True)
        run_verbatim_path = run_slices_dir / "verbatim.txt"
        run_debloated_path = run_slices_dir / "debloated.txt"
        if not run_verbatim_path.exists():
            run_verbatim_path.write_text(verbatim_slice, encoding="utf-8")
        if not run_debloated_path.exists():
            run_debloated_path.write_text(debloated_slice, encoding="utf-8")
        run_rfc_style_path = run_slices_dir / "rfc_style.txt"
        run_rfc_style_path.write_text(rfc_style_text, encoding="utf-8")

    fidelity_audit = audit_rfc_style_fidelity(debloated_slice, rfc_style_text)
    if not fidelity_audit["passed"]:
        logger.warning(
            "RFC-style fidelity audit FAILED for %s (%s): %s",
            doc_id,
            canon_stem,
            "; ".join(fidelity_audit["violations"]),
        )

    return rfc_style_text, {
        "stem": canon_stem,
        "cache_hit": cache_hit,
        "distiller_model": model_name,
        "verbatim_sha256": verbatim_sha,
        "debloat_stats": debloat_stats,
        "cache_rfc_style_path": str(cache_rfc_style_path),
        "run_rfc_style_path": str(run_rfc_style_path) if run_rfc_style_path else None,
        "verbatim_chars": len(verbatim_slice),
        "debloated_chars": len(debloated_slice),
        "rfc_style_chars": len(rfc_style_text),
        "fidelity_passed": bool(fidelity_audit["passed"]),
        "fidelity_audit": fidelity_audit,
    }
