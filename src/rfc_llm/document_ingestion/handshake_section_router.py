"""Handshake Section Router for Navigating RFC Table of Contents.

Selects the exact RFC section numbers from the Table of Contents that contain
the cryptographic message exchange or handshake flow.
"""

import re
from typing import List, Optional, Set
import litellm
from pydantic import BaseModel, Field

from rfc_llm.document_ingestion.rfc_toc_parser import TOCSectionEntry
from rfc_llm.logging_config import get_pipeline_logger
from rfc_llm.prompt_loader import (
    PROMPT_SECTION_ROUTER,
    build_schema_system_prompt,
    parse_llm_json,
)
from rfc_llm.system_config import SYSTEM_CONFIG, complete_llm_request

logger = get_pipeline_logger("section_router")


class SectionRoutingDecision(BaseModel):
    """Decision indicating which RFC sections contain the cryptographic message exchange."""

    selected_section_ids: List[str] = Field(
        ...,
        description=(
            "List of bare numerical and dotted section IDs from the Table of Contents "
            "containing the protocol message traces (e.g., ['3', '4'] or ['7.1.1', '7.2.2', 'App-A']). "
            "Use ONLY digits and dots (or 'App-X' for appendices)—NEVER include '#', 'Section', or section titles."
        ),
    )
    rationale: str = Field(..., description="Explanation of why these sections were selected")


def normalize_section_id_token(raw_id: str) -> str:
    """Normalizes a section ID string into a bare numerical/dotted token (e.g. '#7.1.1.' -> '7.1.1')."""
    if not raw_id:
        return ""
    s = str(raw_id).strip().strip("`'\"")
    # Strip leading '#' or '§' or 'Section' / 'Sec.'
    s = re.sub(r"^[#§]+\s*", "", s)
    s = re.sub(r"^(?:Section|Sec\.?)\s+", "", s, flags=re.IGNORECASE)
    # Normalize 'Appendix A' -> 'App-A'
    s = re.sub(r"^Appendix\s+([A-Za-z0-9]+(?:\.[0-9]+)*)", r"App-\1", s, flags=re.IGNORECASE)
    # If the model included a title after the section number (e.g. "7.1.1 Handshake"), keep only the leading ID token
    token_match = re.match(r"^((?:App-[A-Za-z0-9]+(?:\.[0-9]+)*)|(?:[A-Za-z]\.[0-9]+(?:\.[0-9]+)*)|(?:\d+(?:\.\d+)*))", s, flags=re.IGNORECASE)
    if token_match:
        s = token_match.group(1)
    return s.rstrip(".")


def _match_valid_toc_id(raw_id: str, valid_toc_ids: Set[str]) -> Optional[str]:
    """Matches a raw LLM section ID against `valid_toc_ids` after normalization."""
    if raw_id in valid_toc_ids:
        return raw_id
    norm = normalize_section_id_token(raw_id)
    if not norm:
        return None
    if norm in valid_toc_ids:
        return norm
    norm_lower = norm.lower()
    for valid_id in valid_toc_ids:
        if valid_id.lower() == norm_lower or valid_id.rstrip(".").lower() == norm_lower:
            return valid_id
    return None


def _append_security_considerations_sections(
    selected_ids: List[str],
    toc_entries: List[TOCSectionEntry],
) -> List[str]:
    """Ensures relevant Security Considerations sections are automatically included
    unless already selected or covered by a selected parent section.
    Prefers top-level Security Considerations sections (and subsections of already-selected
    chapters) so giant multi-chapter specs do not pull in unrelated leaf subsections.
    """
    result = list(selected_ids)
    sec_candidates: List[TOCSectionEntry] = []
    for entry in toc_entries:
        title_lower = entry.title.lower().strip()
        is_sec_cons = (
            title_lower == "security considerations"
            or title_lower.startswith("security considerations ")
            or title_lower.startswith("security considerations:")
            or (entry.section_id.count(".") == 0 and "security considerations" in title_lower)
        )
        if is_sec_cons:
            sec_candidates.append(entry)

    top_level_sec = [e for e in sec_candidates if e.section_id.count(".") == 0]
    selected_top_chapters = {sid.split(".", 1)[0] for sid in result}
    preferred = (
        top_level_sec
        if top_level_sec
        else [e for e in sec_candidates if e.section_id.split(".", 1)[0] in selected_top_chapters] or sec_candidates[:2]
    )

    for entry in preferred:
        sec_id = entry.section_id
        already_covered = any(
            existing == sec_id or sec_id.startswith(f"{existing}.")
            for existing in result
        )
        if not already_covered:
            result.append(sec_id)
    return result


_CLASS_ROUTING_HINTS = {
    "interactive_handshake": (
        "Class hint (interactive_handshake): Select handshake flights, key derivation, "
        "authentication/signature verification, and Security Considerations."
    ),
    "link_layer_frame_security": (
        "Class hint (link_layer_frame_security): Select frame/header format, Security Association (SA) "
        "structure, sender/receiver cryptographic processing, IV/anti-replay sequence checks, "
        "security modes (auth-only, enc-only, auth-enc), and Security Considerations."
    ),
    "artifact_signing_attestation": (
        "Class hint (artifact_signing_attestation): Select envelope/manifest/claim structure, "
        "signing/attestation generation, timestamping/TSA or CA flows, verifier validation rules, "
        "and Security Considerations."
    ),
    "channel_layered_auth": (
        "Class hint (channel_layered_auth): Select authorization, redirect/code, token, challenge, "
        "PKCE/DPoP/proof-of-possession flows, TLS/HTTPS channel requirements, and Security Considerations."
    ),
    "stateful_key_management": (
        "Class hint (stateful_key_management): Select SA/key lifecycle state machines, OTAR/rekeying "
        "or KeyUpdate commands, group key distribution, PCR/memory updates, and Security Considerations."
    ),
}


def route_handshake_sections(
    rfc_id: str,
    protocol_name: str,
    toc_entries: List[TOCSectionEntry],
    model: Optional[str] = None,
    max_tokens: Optional[int] = None,
    timeout: Optional[int] = None,
    protocol_class: Optional[str] = None,
) -> List[str]:
    """Uses a structured LLM call to select the exchange section IDs from the TOC."""
    if not toc_entries:
        logger.info("No numbered TOC entries found for %s; routing to full body fallback.", rfc_id)
        return ["FULL_BODY"]

    cfg = SYSTEM_CONFIG.resolve_stage_llm_config(
        "router",
        model=model,
        max_tokens=max_tokens,
        timeout=timeout,
    )
    model_name = cfg.model
    sampling_temp = cfg.temperature
    logger.info(
        "Routing exchange sections for %s ('%s', class=%s) using %s",
        rfc_id,
        protocol_name,
        protocol_class or "unspecified",
        model_name,
    )

    toc_formatted = "\n".join(f"{entry.section_id} {entry.title}" for entry in toc_entries)
    class_hint = _CLASS_ROUTING_HINTS.get(str(protocol_class or "").strip(), "")
    class_hint_block = f"{class_hint}\n\n" if class_hint else ""

    user_prompt = (
        f"Protocol Name: {protocol_name}\n"
        f"RFC: {rfc_id}\n"
        f"Protocol Class: {protocol_class or 'unspecified'}\n\n"
        f"{class_hint_block}"
        f"Table of Contents:\n{toc_formatted}\n\n"
        "Select the section IDs containing the primary cryptographic message exchange, frame processing, "
        "signing/verification rules, or key management flow. "
        "Output ONLY bare numerical and dotted section IDs (e.g., \"3\", \"4.1\", \"7.1.2\") without '#' or 'Section'."
    )

    system_prompt = build_schema_system_prompt(
        PROMPT_SECTION_ROUTER,
        SectionRoutingDecision,
    )

    try:
        llm_kwargs = SYSTEM_CONFIG.get_llm_kwargs(
            model_name,
            temperature=sampling_temp,
            max_tokens=cfg.max_tokens,
            json_mode=True,
        )
        response = complete_llm_request(
            llm_kwargs,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            timeout=cfg.timeout,
            completion_fn=litellm.completion,
            stage="router",
        )
        from rfc_llm.cost_tracker import GLOBAL_COST_TRACKER
        GLOBAL_COST_TRACKER.record_llm_call(response, role="router", model_name=model_name, stage=1)

        raw_content = response.choices[0].message.content
        decision_data = parse_llm_json(raw_content)

        decision = SectionRoutingDecision.model_validate(decision_data)

        valid_toc_ids = {entry.section_id for entry in toc_entries}
        filtered_section_ids: List[str] = []
        for raw_sec_id in decision.selected_section_ids:
            matched_id = _match_valid_toc_id(raw_sec_id, valid_toc_ids)
            if matched_id and matched_id not in filtered_section_ids:
                filtered_section_ids.append(matched_id)

        if not filtered_section_ids:
            logger.warning(
                "Model suggested sections %s not in TOC. Falling back to heuristic.",
                decision.selected_section_ids,
            )
            return _heuristic_section_router(toc_entries)

        filtered_section_ids = _append_security_considerations_sections(filtered_section_ids, toc_entries)
        logger.info("Router selected sections %s: %s", filtered_section_ids, decision.rationale)
        return filtered_section_ids

    except Exception as exc:
        from rfc_llm.cost_tracker import CostBudgetExceededError
        if isinstance(exc, CostBudgetExceededError):
            raise
        logger.error("LLM section router failed: %s. Using heuristic fallback.", str(exc))
        return _heuristic_section_router(toc_entries)


def _heuristic_section_router(toc_entries: List[TOCSectionEntry]) -> List[str]:
    """Deterministic keyword fallback for selecting exchange sections from TOC."""
    excluded_titles = (
        "introduction",
        "terminology",
        "conventions",
        "requirements language",
        "notation",
        "definitions",
        "scope",
        "background",
        "iana considerations",
        "references",
        "normative references",
        "informative references",
        "acknowledgements",
        "acknowledgments",
        "full copyright statement",
        "copyright notice",
        "intellectual property",
        "author's address",
        "authors' addresses",
        "editor's address",
        "status of this memo",
        "abstract",
        "table of contents",
    )

    exchange_keywords = [
        "handshake",
        "message exchange",
        "protocol exchange",
        "authentication",
        "key exchange",
        "key agreement",
        "protocol overview",
        "protocol description",
        "protocol operation",
        "overview of operation",
        "operation",
        "communication",
        "transactions",
        "packet types",
        "message format",
    ]

    selected_sections: List[str] = []
    for entry in toc_entries:
        title_lower = entry.title.lower().strip()
        if any(title_lower == ex or title_lower.startswith(ex + " ") for ex in excluded_titles):
            continue
        # Prefer top-level or second-level sections matching exchange/crypto keywords
        if entry.section_id.count(".") <= 1 and any(keyword in title_lower for keyword in exchange_keywords):
            selected_sections.append(entry.section_id)

    if not selected_sections:
        for entry in toc_entries:
            title_lower = entry.title.lower().strip()
            if any(title_lower == ex or title_lower.startswith(ex + " ") for ex in excluded_titles):
                continue
            if entry.section_id.count(".") == 0 and entry.section_id not in ("1",):
                selected_sections.append(entry.section_id)
                if len(selected_sections) >= 3:
                    break

    selected_sections = _append_security_considerations_sections(selected_sections, toc_entries)
    logger.info("Heuristic router selected sections: %s", selected_sections)
    return selected_sections or (["2"] if toc_entries else [])
