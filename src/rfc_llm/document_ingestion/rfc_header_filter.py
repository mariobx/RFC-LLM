"""RFC Header and Frontmatter Metadata Filter (Tier 0 Filter)."""

import re
from typing import Optional
from pydantic import BaseModel, Field

from rfc_llm.logging_config import get_pipeline_logger

logger = get_pipeline_logger("header_filter")


class HeaderFilterResult(BaseModel):
    """Result of Tier 0 RFC frontmatter analysis."""
    is_eligible: bool = Field(..., description="Whether the RFC is potentially an eligible protocol")
    rfc_id: Optional[str] = Field(None, description="RFC identifier (e.g. 'RFC ####')")
    title: Optional[str] = Field(None, description="Extracted document title")
    category: Optional[str] = Field(None, description="Category (Standards Track, Informational, etc.)")
    disqualification_reason: Optional[str] = Field(None, description="Reason if disqualified")


DISQUALIFIED_TITLE_KEYWORDS = [
    "management information base",
    "managed objects",
    "definitions of managed objects",
    " mib",
    " mib-",
    "architecture",
    "applicability statement",
    "problem statement",
    "requirements for",
    "iana considerations",
    "registry",
    "guidelines for",
    "guidance for",
    "use cases",
    "threat model",
    "framework for",
    "dhcp option",
    "dhcpv6 option",
    "header extension",
    "padding option",
    "security mechanisms",
    "data model",
    "yang",
    "meeting",
    "minutes",
    "equipment purchase",
    "millennium problem",
]

DISQUALIFIED_CATEGORIES = [
    "historic",
    "best current practice",
]

FRONTMATTER_CRYPTO_REGEX = re.compile(
    r"\b(cryptograph|cipher|encrypt|decrypt|diffie-hellman|ecdh|dh\b|hmac|mac\b|signature|"
    r"shared\s+secret|key\s+exchange|key\s+agreement|key\s+establishment|key\s+derivation|"
    r"handshake|nonce|public\s+key|private\s+key|symmetric\s+key|session\s+key|"
    r"authentication|authenticated|authenticator|certificate|x\.509|pkix|"
    r"tls|dtls|ipsec|ike|ikev2|isakmp|oakley|kerberos|edhoc|oscore|wireguard|ssh|secsh|"
    r"sasl|gss-api|gssapi|eap|pana|hip\b|mls\b|acme|ntpsec|nts\b|dnscurve|dnssec|rpki|"
    r"s/mime|openpgp|cms\b|cose|jose|jwt|jws|jwe|oauth|openid|spake|pake|srp\b|ake\b|"
    r"rekeying|otar|attestation|spdm|suci|apdu|cryptogram|commissioning|provisioning|"
    r"pairing|noise\b|x3dh|pqxdh|double\s+ratchet|olm|megolm)\b",
    re.IGNORECASE,
)

FRONTMATTER_PROTOCOL_REGEX = re.compile(
    r"\b(protocol|handshake|exchange|authentication|key\s+agreement|key\s+establishment|"
    r"session|message|client|server|initiator|responder|peer)\b",
    re.IGNORECASE,
)


def filter_rfc_header(raw_rfc_text: str) -> HeaderFilterResult:
    """Evaluates the top 100 lines of an RFC for eligibility before invoking any LLM."""
    lines = raw_rfc_text.splitlines()[:100]
    header_text = "\n".join(lines)

    logger.debug("Executing Tier 0 frontmatter filter on top %d lines", len(lines))

    # 1. Line count check (trivial errata / 1-page stubs)
    total_lines = len(raw_rfc_text.splitlines())
    is_non_rfc_hint = bool(re.search(r"^Document-ID:", header_text, re.MULTILINE | re.IGNORECASE)) and not bool(
        re.search(r"Request for Comments:\s*#?\d+", header_text, re.IGNORECASE)
    )
    min_lines_threshold = 30 if is_non_rfc_hint else 60
    if total_lines < min_lines_threshold:
        logger.info("Tier 0 REJECT: File has only %d lines (trivial stub)", total_lines)
        return HeaderFilterResult(
            is_eligible=False,
            disqualification_reason=f"Document is too short to be a protocol ({total_lines} lines)",
        )

    # 2. Extract RFC ID (or standardized non-RFC Document-ID)
    rfc_match = re.search(r"Request for Comments:\s*#?(\d+)", header_text, re.IGNORECASE)
    doc_id_match = re.search(r"^Document-ID:\s*(.+)$", header_text, re.MULTILINE | re.IGNORECASE)
    proto_title_match = re.search(r"^Protocol-Title:\s*(.+)$", header_text, re.MULTILINE | re.IGNORECASE)
    is_non_rfc_spec = bool(doc_id_match) and not bool(rfc_match)
    rfc_id = f"RFC {rfc_match.group(1)}" if rfc_match else (doc_id_match.group(1).strip() if doc_id_match else None)

    # 3. Extract Category (stop at multiple spaces before right-column date)
    category_match = re.search(r"Category:\s*([A-Za-z\s]+?)(?:\s{2,}|\n|$)", header_text, re.IGNORECASE)
    category = category_match.group(1).strip() if category_match else ("Standards Track" if is_non_rfc_spec else "Unknown")

    for dis_cat in DISQUALIFIED_CATEGORIES:
        if dis_cat.lower() in category.lower():
            logger.info("Tier 0 REJECT: Disqualified category '%s'", category)
            return HeaderFilterResult(
                is_eligible=False,
                rfc_id=rfc_id,
                category=category,
                disqualification_reason=f"Category '{category}' is not a protocol specification",
            )

    # 4. Extract Title: lines between author/category block and "Status of This Memo" (or top header fallback for pre-RFC-2223 RFCs)
    title: Optional[str] = None
    status_idx = next(
        (i for i, l in enumerate(lines) if re.search(r"^\s*(Status of [Tt]his Memo|Abstract)\b", l, re.IGNORECASE)),
        None,
    )

    title_candidate_lines = []
    if status_idx is not None:
        # Search backwards from Status of This Memo for consecutive non-empty lines
        idx = status_idx - 1
        while idx >= 0 and not lines[idx].strip():
            idx -= 1
        while idx >= 0 and lines[idx].strip():
            line_str = lines[idx].strip()
            if re.search(r"(Category:|Updates:|Obsoletes:|Request for Comments|Network Working Group|ISSN:)", line_str, re.IGNORECASE):
                break
            title_candidate_lines.insert(0, line_str)
            idx -= 1
    else:
        # Legacy pre-RFC-2223 format (no "Status of This Memo" or "Abstract"):
        # Find the end of the top header block within the first 30 lines, then take the first centered/indented title block.
        header_end_idx = 0
        for i, l in enumerate(lines[:25]):
            if re.search(r"(Request for Comments|Network Working Group|RFC\s*#?\s*\d+|NIC\s*#?\s*\d+|Category:|Obsoletes:|Updates:)", l, re.IGNORECASE):
                header_end_idx = i + 1
        idx = header_end_idx
        while idx < min(len(lines), 45) and not lines[idx].strip():
            idx += 1
        while idx < min(len(lines), 45) and lines[idx].strip():
            line_str = lines[idx].strip()
            if re.match(r"^(?:1(?:\.|\s+-)?\s+|Introduction\b)", line_str, re.IGNORECASE):
                break
            title_candidate_lines.append(line_str)
            idx += 1

    if title_candidate_lines:
        title = " ".join(title_candidate_lines)

    # 5. Check Title Keywords
    if proto_title_match and not title:
        title = proto_title_match.group(1).strip()
    if title:
        title_lower = title.lower()
        _non_rfc_allowed = {"architecture", "framework", "framework for", "security mechanisms", "data model"}
        _active_keywords = (
            [kw for kw in DISQUALIFIED_TITLE_KEYWORDS if kw.strip().lower() not in _non_rfc_allowed]
            if is_non_rfc_spec
            else DISQUALIFIED_TITLE_KEYWORDS
        )
        for kw in _active_keywords:
            if kw in title_lower:
                logger.info("Tier 0 REJECT: Title '%s' matches blacklist keyword '%s'", title, kw)
                return HeaderFilterResult(
                    is_eligible=False,
                    rfc_id=rfc_id,
                    title=title,
                    category=category,
                    disqualification_reason=f"Title keyword '{kw}' indicates non-protocol document",
                )

    # 6. Fast Frontmatter / Abstract / TOC Cryptographic & Protocol Vocabulary Gate
    frontmatter_limit = 1200 if is_non_rfc_spec else 350
    frontmatter_slice = "\n".join(raw_rfc_text.splitlines()[:frontmatter_limit])
    if not FRONTMATTER_CRYPTO_REGEX.search(frontmatter_slice) or not FRONTMATTER_PROTOCOL_REGEX.search(frontmatter_slice):
        logger.info(
            "Tier 0 REJECT: %s ('%s') lacks cryptographic/authentication protocol vocabulary in frontmatter/TOC",
            rfc_id or "Unknown RFC",
            title or "Unknown Title",
        )
        return HeaderFilterResult(
            is_eligible=False,
            rfc_id=rfc_id,
            title=title,
            category=category,
            disqualification_reason="Frontmatter, abstract, and TOC lack cryptographic security protocol terminology",
        )

    logger.info("Tier 0 PASS: %s - '%s' (%s)", rfc_id or "Unknown RFC", title or "Unknown Title", category)
    return HeaderFilterResult(
        is_eligible=True,
        rfc_id=rfc_id,
        title=title,
        category=category,
    )
