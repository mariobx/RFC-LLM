"""Protocol Applicability Gate (Tier 1 Gatekeeper).

Evaluates an RFC's frontmatter, abstract, and complete Table of Contents to
determine whether it specifies an interactive cryptographic security protocol
eligible for MITRE CPSA 4.4.9 formal verification.
"""

from typing import List, Literal, Optional
import litellm
from pydantic import BaseModel, Field

from rfc_llm.document_ingestion.rfc_toc_parser import TOCSectionEntry
from rfc_llm.logging_config import get_pipeline_logger
from rfc_llm.prompt_loader import (
    PROMPT_APPLICABILITY_GATE,
    build_schema_system_prompt,
    parse_llm_json,
)
from rfc_llm.system_config import SYSTEM_CONFIG, complete_llm_request

logger = get_pipeline_logger("applicability_gate")

ProtocolClassLiteral = Literal[
    "interactive_handshake",
    "link_layer_frame_security",
    "artifact_signing_attestation",
    "channel_layered_auth",
    "stateful_key_management",
    "ineligible",
]


class ProtocolApplicabilityReport(BaseModel):
    """Assessment of whether a specification is eligible for MITRE CPSA 4.4.9 formal verification."""

    is_cryptographic_protocol: bool = Field(
        ...,
        description=(
            "True if the document specifies a protocol in one of the 5 eligible MITRE CPSA classes "
            "(interactive handshake, link-layer frame security, artifact signing/attestation, "
            "channel-layered auth, or stateful key management)"
        ),
    )
    protocol_class: ProtocolClassLiteral = Field(
        default="interactive_handshake",
        description="Classified MITRE CPSA protocol class, or 'ineligible' when rejected",
    )
    protocol_name: Optional[str] = Field(None, description="Standard protocol name extracted from title")
    participating_principals: List[str] = Field(
        default_factory=list,
        description="Identified roles or principals",
    )
    has_keys_or_nonces: bool = Field(
        ...,
        description="True if the protocol uses encryption keys, certificates, nonces, MACs, or digital signatures",
    )
    has_secure_channels: bool = Field(
        default=False,
        description="True if the protocol layers application-level auth/tokens/proofs over TLS/HTTPS (conf/auth channels)",
    )
    rationale: str = Field(..., description="Justification for acceptance or rejection")


def evaluate_protocol_applicability(
    rfc_id: str,
    title: str,
    category: str,
    abstract: str,
    toc_entries: List[TOCSectionEntry],
    model: Optional[str] = None,
    max_tokens: Optional[int] = None,
    timeout: Optional[int] = None,
    body_preview: Optional[str] = None,
) -> ProtocolApplicabilityReport:
    """Evaluates a specification using its frontmatter, full TOC, and optional body preview for CPSA eligibility."""
    cfg = SYSTEM_CONFIG.resolve_stage_llm_config(
        "router",
        model=model,
        max_tokens=max_tokens,
        timeout=timeout,
    )
    model_name = cfg.model
    sampling_temp = cfg.temperature
    logger.info("Evaluating protocol applicability for %s: '%s' using model %s", rfc_id, title, model_name)

    toc_summary = "\n".join(f"{entry.section_id} {entry.title}" for entry in toc_entries)
    preview_block = ""
    if body_preview and body_preview.strip() and (len(abstract.strip()) < 120 or len(toc_entries) < 3):
        preview_block = f"Document Opening Preview:\n{body_preview.strip()}\n\n"

    user_prompt = (
        f"RFC Identifier: {rfc_id}\n"
        f"Title: {title}\n"
        f"Category: {category}\n\n"
        f"Abstract:\n{abstract}\n\n"
        f"Complete Table of Contents:\n{toc_summary}\n\n"
        f"{preview_block}"
        "Classify this specification into one of the 5 eligible MITRE CPSA 4.4.9 protocol classes "
        "or 'ineligible', and determine whether it qualifies for formal verification."
    )

    system_prompt = build_schema_system_prompt(
        PROMPT_APPLICABILITY_GATE,
        ProtocolApplicabilityReport,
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
        report_data = parse_llm_json(raw_content)

        report = ProtocolApplicabilityReport.model_validate(report_data)

        if report.protocol_class == "ineligible" and report.is_cryptographic_protocol:
            logger.info(
                "Tier 1 REJECT (Class Ineligible): %s returned is_cryptographic_protocol=True with protocol_class='ineligible'",
                rfc_id,
            )
            report.is_cryptographic_protocol = False

        if report.is_cryptographic_protocol and (
            not (report.has_keys_or_nonces or report.has_secure_channels)
            or len(report.participating_principals) < 2
        ):
            logger.info(
                "Tier 1 REJECT (Incomplete Crypto/Principals): %s had is_cryptographic_protocol=True "
                "but protocol_class=%s, has_keys_or_nonces=%s, has_secure_channels=%s, principals=%s",
                rfc_id,
                report.protocol_class,
                report.has_keys_or_nonces,
                report.has_secure_channels,
                report.participating_principals,
            )
            report.is_cryptographic_protocol = False
            report.protocol_class = "ineligible"

        if report.is_cryptographic_protocol:
            logger.info(
                "Tier 1 ACCEPT: %s is eligible [class=%s] (Protocol: '%s', Principals: %s, secure_channels=%s). Reason: %s",
                rfc_id,
                report.protocol_class,
                report.protocol_name,
                report.participating_principals,
                report.has_secure_channels,
                report.rationale,
            )
        else:
            logger.info(
                "Tier 1 REJECT: %s is ineligible [class=%s]. Reason: %s",
                rfc_id,
                report.protocol_class,
                report.rationale,
            )

        return report

    except Exception as exc:
        from rfc_llm.cost_tracker import CostBudgetExceededError
        if isinstance(exc, CostBudgetExceededError):
            raise
        logger.error("LLM gatekeeper evaluation failed: %s. Falling back to heuristic check.", str(exc))
        combined_text = f"{title} {abstract} {toc_summary} {body_preview or ''}".lower()
        has_crypto = any(
            term in combined_text
            for term in ["cryptographic", "handshake", "cipher", "secret", "nonce", "authentication service", "aead", "signature", "mac"]
        )
        is_protocol = any(
            term in combined_text
            for term in ["protocol", "exchange", "message format", "handshake", "frame", "security association"]
        )
        accepted = has_crypto and is_protocol

        return ProtocolApplicabilityReport(
            is_cryptographic_protocol=accepted,
            protocol_class="interactive_handshake" if accepted else "ineligible",
            protocol_name=title,
            participating_principals=["initiator", "responder"] if has_crypto else [],
            has_keys_or_nonces=has_crypto,
            has_secure_channels=False,
            rationale=f"Heuristic determination: crypto_terms={has_crypto}, protocol_terms={is_protocol}",
        )
