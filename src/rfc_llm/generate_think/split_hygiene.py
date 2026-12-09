"""Cluster-Aware Zero-Leakage Dataset Splitting and Hygiene Auditing for Phase 3.

Pure Python standard-library module (zero external dependencies) providing:
- 5-gram word shingle extraction (`extract_word_shingles`)
- Multi-section document base-key extraction (`extract_document_base_key`)
- Coarse cryptographic protocol family inference (`infer_protocol_family`)
- Union-Find protocol record clustering (`cluster_protocol_records`)
- Stratified, cluster-aware zero-leakage SFT + DPO splitting (`split_sft_and_dpo_zero_leakage`)
- Comprehensive SFT/DPO/cross-split dataset hygiene auditing (`audit_dataset_hygiene`)
"""

from __future__ import annotations

from collections import Counter, defaultdict
import hashlib
import json
import math
import random
import re
import statistics
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

__all__ = [
    "extract_word_shingles",
    "extract_document_base_key",
    "infer_protocol_family",
    "cluster_protocol_records",
    "split_sft_and_dpo_zero_leakage",
    "audit_dataset_hygiene",
]

# Minimum distinct k-grams required before computing pairwise shingle overlap so
# empty or trivial 1-line stub prompts cannot spuriously merge unrelated protocols.
_MIN_SHINGLES_FOR_OVERLAP = 5

_NEAR_DUPLICATE_JACCARD_THRESHOLD = 0.70
_NEAR_DUPLICATE_CONTAINMENT_THRESHOLD = 0.80
_CROSS_SPLIT_CONTAINMENT_THRESHOLD = 0.35
_CROSS_SPLIT_JACCARD_THRESHOLD = 0.25

_UNKNOWN_TOKENS = frozenset(
    {"", "unknown", "unknown_rfc", "unknown_protocol", "none", "null", "n_a"}
)

_PROMPT_PREFIX_RE = re.compile(
    r"\A\s*Synthesize a formally verified MITRE CPSA[^\n]*(?:\r?\n|$)",
    re.IGNORECASE,
)

_PROMPT_HEADER_TITLE_RE = re.compile(
    r"\A\s*Synthesize a formally verified MITRE CPSA[^\n]*?\bfor\s+[^(\n]+?\(([^)\n]+)\)\s+from\s+the\s+following",
    re.IGNORECASE,
)

_THINK_BLOCK_RE = re.compile(r"<think>(.*?)</think>", re.DOTALL | re.IGNORECASE)

_HERALD_REPAIR_RE = re.compile(
    r"snowball\s+repair|repair\s+attempt\s*#?|repair\s+note\s*:|repair\s*:|repair\s+for\s+|"
    r"tier-\d+\s+repair|remaining\s+open\s+issue|primary_secrecy_goals",
    re.IGNORECASE,
)

_ARCHIVAL_HEADER_RE = re.compile(
    r"^\s*;;;\s*\[(?:RFC-ID|QUALITY-TIER|REALIZED-SHAPES|SECRECY)[^\]]*\]\s*$",
    re.IGNORECASE | re.MULTILINE,
)

_SCM_REPAIR_COMMENT_RE = re.compile(
    r"snowball\s+repair|repair\s+attempt\s*#?|repair\s+note\s*:|repair\s+pass|"
    r"tier-\d+\s+repair|remaining\s+open\s+issue|fixed\s+roletran|stage\s*[56]\s+repair|"
    r"cpsa4roletran\s+repair",
    re.IGNORECASE,
)

_CONSECUTIVE_REPEAT_RE = re.compile(r"(.{30,240}?)(?:\s*\1){3,}", re.DOTALL)


# ---------------------------------------------------------------------------
# Internal normalization and Union-Find helpers
# ---------------------------------------------------------------------------


class _UnionFind:
    """Deterministic path-compressed disjoint-set structure preferring smaller roots."""

    def __init__(self, n: int) -> None:
        self._parent = list(range(n))

    def find(self, x: int) -> int:
        root = x
        while self._parent[root] != root:
            root = self._parent[root]
        while self._parent[x] != root:
            nxt = self._parent[x]
            self._parent[x] = root
            x = nxt
        return root

    def union(self, a: int, b: int) -> bool:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return False
        if ra < rb:
            self._parent[rb] = ra
        else:
            self._parent[ra] = rb
        return True


def _normalize_identifier(raw: Optional[str]) -> Optional[str]:
    text = str(raw or "").strip().lower()
    if not text:
        return None
    norm = re.sub(r"[^a-z0-9]+", "_", text).strip("_")
    if norm in _UNKNOWN_TOKENS:
        return None
    return norm


def _normalize_rfc_id(raw: Optional[str]) -> Optional[str]:
    text = str(raw or "").strip().lower()
    if not text:
        return None
    # Canonicalize "RFC 5246", "rfc-5246", "rfc_5246" -> "rfc5246"
    text = re.sub(r"\brfc[\s_-]+(\d+)\b", r"rfc\1", text)
    norm = re.sub(r"[^a-z0-9]+", "_", text).strip("_")
    if norm in _UNKNOWN_TOKENS:
        return None
    return norm


def _is_dh_algebra(algebra: Optional[str]) -> bool:
    val = str(algebra or "").strip().lower()
    return val in ("diffie-hellman", "diffie_hellman", "dh") or "diffie-hellman" in val


def _extract_user_prompt_text(record: Dict[str, Any]) -> str:
    messages = record.get("messages")
    if isinstance(messages, list):
        for msg in messages:
            if isinstance(msg, dict) and msg.get("role") == "user":
                return str(msg.get("content") or "")
    prompt_msgs = record.get("prompt_messages")
    if isinstance(prompt_msgs, list):
        for msg in prompt_msgs:
            if isinstance(msg, dict) and msg.get("role") == "user":
                return str(msg.get("content") or "")
    chosen = record.get("chosen")
    if isinstance(chosen, list):
        for msg in chosen:
            if isinstance(msg, dict) and msg.get("role") == "user":
                return str(msg.get("content") or "")
    return str(record.get("user_prompt") or record.get("prompt") or "")


def _extract_assistant_content(record: Dict[str, Any]) -> str:
    messages = record.get("messages")
    if isinstance(messages, list):
        for msg in reversed(messages):
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                return str(msg.get("content") or "")
    return str(record.get("completion") or record.get("chosen_response") or "")


def _extract_title_from_record(record: Dict[str, Any], user_text: str) -> str:
    explicit = str(record.get("rfc_title") or "").strip()
    if explicit:
        return explicit
    m = _PROMPT_HEADER_TITLE_RE.search(user_text or "")
    if m:
        return m.group(1).strip()
    return ""


def _split_think_and_body(assistant_text: str) -> Tuple[str, str]:
    text = str(assistant_text or "")
    m = _THINK_BLOCK_RE.search(text)
    if m:
        think_inner = m.group(1).strip()
        body = text[m.end() :].strip()
        return think_inner, body
    if "</think>" in text:
        before, after = text.split("</think>", 1)
        think_inner = re.sub(r"^\s*<think>", "", before, flags=re.IGNORECASE).strip()
        return think_inner, after.strip()
    return "", text.strip()


def _extract_scm_herald_form(scm_text: str) -> Optional[str]:
    """Extracts the balanced `(herald ...)` S-expression from a CPSA `.scm` string."""
    text = str(scm_text or "")
    m = re.search(r"\(\s*herald\b", text, re.IGNORECASE)
    if not m:
        return None
    start = m.start()
    n = len(text)
    depth = 0
    in_string = False
    in_comment = False
    i = start
    while i < n:
        ch = text[i]
        if in_comment:
            if ch == "\n":
                in_comment = False
            i += 1
            continue
        if in_string:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        if ch == ";":
            in_comment = True
            i += 1
            continue
        if ch == '"':
            in_string = True
            i += 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
        i += 1
    return None


def _extract_scm_herald_title(herald_form: Optional[str]) -> str:
    if not herald_form:
        return ""
    m = re.search(r'\(\s*herald\s+"', herald_form, re.IGNORECASE)
    if not m:
        return ""
    i = m.end()
    n = len(herald_form)
    chars: List[str] = []
    while i < n:
        ch = herald_form[i]
        if ch == "\\" and i + 1 < n:
            chars.append(herald_form[i + 1])
            i += 2
            continue
        if ch == '"':
            break
        chars.append(ch)
        i += 1
    return "".join(chars)


def _extract_scm_line_comments(scm_text: str) -> List[str]:
    """Extracts all Scheme `;` comments outside string literals."""
    text = str(scm_text or "")
    comments: List[str] = []
    n = len(text)
    i = 0
    in_string = False
    while i < n:
        ch = text[i]
        if in_string:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            i += 1
            continue
        if ch == ";":
            end = text.find("\n", i)
            if end == -1:
                end = n
            comments.append(text[i:end])
            i = end + 1
            continue
        i += 1
    return comments


def _count_scm_comment_chars(scm_text: str) -> int:
    total = sum(len(c) for c in _extract_scm_line_comments(scm_text))
    for m in re.finditer(r"\(\s*comment\s+\"((?:\\.|[^\"\\])*)\"\s*\)", scm_text or "", re.IGNORECASE):
        total += len(m.group(1))
    return total


def _count_json_comment_chars(json_text: str) -> int:
    try:
        obj = json.loads(json_text)
    except Exception:
        return 0

    def _walk(node: Any) -> int:
        if isinstance(node, dict):
            acc = 0
            for k, v in node.items():
                if k in ("herald_comment", "description", "comment") and isinstance(v, str):
                    acc += len(v)
                else:
                    acc += _walk(v)
            return acc
        if isinstance(node, list):
            return sum(_walk(item) for item in node)
        return 0

    return _walk(obj)


def _compute_herald_invariant_hash(body_text: str, target_format: str = "scm") -> str:
    text = (body_text or "").strip()
    if not text:
        return ""
    fmt = (target_format or "scm").strip().lower()
    if fmt == "json":
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                body_obj = {k: v for k, v in obj.items() if k != "herald_comment"}
                canonical = json.dumps(body_obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        except Exception:
            pass
        canonical = re.sub(r"\s+", " ", text)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    # Strip archival headers and mask only the quoted herald title
    lines = text.splitlines()
    idx = 0
    while idx < len(lines) and (not lines[idx].strip() or _ARCHIVAL_HEADER_RE.match(lines[idx])):
        idx += 1
    body = "\n".join(lines[idx:]).strip()
    m = re.search(r'\(\s*herald\s+"', body, re.IGNORECASE)
    if m:
        q_start = m.end() - 1
        i = q_start + 1
        n = len(body)
        while i < n:
            ch = body[i]
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                break
            i += 1
        if i < n and body[i] == '"':
            body = body[: q_start + 1] + body[i:]
    canonical = re.sub(r"\s+", " ", body).strip()
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _has_repetition_loop(text: str) -> bool:
    """Detects degenerate LLM repetition loops in `<think>` monologues."""
    if not text or len(text) < 120:
        return False
    if _CONSECUTIVE_REPEAT_RE.search(text):
        return True

    lines = [re.sub(r"\s+", " ", ln).strip() for ln in text.splitlines()]
    non_empty = [ln for ln in lines if len(ln) >= 25]
    if non_empty:
        # 4+ identical consecutive substantial lines
        run_len = 1
        for i in range(1, len(non_empty)):
            if non_empty[i] == non_empty[i - 1]:
                run_len += 1
                if run_len >= 4:
                    return True
            else:
                run_len = 1
        # Single substantial line repeated >= 10 times and making up >= 20% of lines
        counts = Counter(non_empty)
        top_count = counts.most_common(1)[0][1]
        if top_count >= 10 and (top_count / len(non_empty)) >= 0.20:
            return True

    # 10-word n-gram repeated >= 10 times inside <think>
    words = re.findall(r"[a-z0-9_]+", text.lower())
    if len(words) >= 100:
        ngram_counts: Counter[Tuple[str, ...]] = Counter()
        for i in range(len(words) - 9):
            ng = tuple(words[i : i + 10])
            ngram_counts[ng] += 1
            if ngram_counts[ng] >= 10:
                return True
    return False


def _has_repair_meta_comment(target_body: str, target_format: str = "scm") -> bool:
    if not target_body:
        return False
    fmt = (target_format or "scm").strip().lower()
    if fmt == "json":
        try:
            obj = json.loads(target_body)
        except Exception:
            return bool(_SCM_REPAIR_COMMENT_RE.search(target_body))
        if isinstance(obj, dict):
            herald = obj.get("herald_comment")
            if isinstance(herald, str) and _HERALD_REPAIR_RE.search(herald):
                return True

            def _scan_json_comments(node: Any) -> bool:
                if isinstance(node, dict):
                    for k, v in node.items():
                        if k in ("description", "comment", "herald_comment") and isinstance(v, str):
                            if _SCM_REPAIR_COMMENT_RE.search(v) or (k == "herald_comment" and _HERALD_REPAIR_RE.search(v)):
                                return True
                        elif _scan_json_comments(v):
                            return True
                elif isinstance(node, list):
                    return any(_scan_json_comments(item) for item in node)
                return False

            return _scan_json_comments(obj)
        return False

    # SCM mode: check archival headers, herald title, `;` comment lines, and `(comment "...")` forms
    if _ARCHIVAL_HEADER_RE.search(target_body):
        return True
    herald_form = _extract_scm_herald_form(target_body)
    herald_title = _extract_scm_herald_title(herald_form)
    if herald_title and _HERALD_REPAIR_RE.search(herald_title):
        return True
    for comment in _extract_scm_line_comments(target_body):
        if _SCM_REPAIR_COMMENT_RE.search(comment):
            return True
    for m in re.finditer(r'\(\s*comment\s+"((?:\\.|[^"\\])*)"\s*\)', target_body, flags=re.DOTALL):
        if _SCM_REPAIR_COMMENT_RE.search(m.group(1)):
            return True
    return False


def _compute_think_chosen_bias(think_text: str, chosen_body: str, rejected_body: str) -> float:
    """Measures asymmetric token overlap between `<think>` and chosen-only vs rejected-only diffs.

    Returns a value in `[-1.0, 1.0]` where `0.0` is symmetric and positive values indicate
    `<think>` disproportionately mentions tokens exclusive to `chosen` over `rejected`.
    """
    if not think_text or not chosen_body or not rejected_body:
        return 0.0
    think_toks = set(re.findall(r"[a-z0-9_-]{2,}", think_text.lower()))
    chosen_toks = set(re.findall(r"[a-z0-9_-]{2,}", chosen_body.lower()))
    rejected_toks = set(re.findall(r"[a-z0-9_-]{2,}", rejected_body.lower()))
    chosen_only = chosen_toks - rejected_toks
    rejected_only = rejected_toks - chosen_toks
    chosen_hit_rate = (len(think_toks & chosen_only) / len(chosen_only)) if chosen_only else 0.0
    rejected_hit_rate = (len(think_toks & rejected_only) / len(rejected_only)) if rejected_only else 0.0
    return round(chosen_hit_rate - rejected_hit_rate, 4)


def _extract_record_base_keys(record: Dict[str, Any]) -> Set[str]:
    keys: Set[str] = set()
    for field in ("folder_name", "rfc_id", "protocol_name"):
        val = record.get(field)
        if val:
            bk = extract_document_base_key(str(val))
            if bk:
                keys.add(bk)
    return keys


def _extract_record_identity_keys(record: Dict[str, Any]) -> Dict[str, Any]:
    run_id = str(record.get("run_id") or "").strip() or None
    folder_norm = _normalize_identifier(record.get("folder_name"))
    rfc_norm = _normalize_rfc_id(record.get("rfc_id"))
    proto_norm = _normalize_identifier(record.get("protocol_name"))
    base_keys = _extract_record_base_keys(record)
    return {
        "run_id": run_id,
        "folder_name": folder_norm,
        "rfc_id": rfc_norm,
        "protocol_name": proto_norm,
        "base_keys": base_keys,
    }


def _dpo_response_texts(rec: Dict[str, Any]) -> Tuple[str, str]:
    chosen_resp = rec.get("chosen_response")
    if not chosen_resp and isinstance(rec.get("chosen"), list) and rec["chosen"]:
        chosen_resp = rec["chosen"][-1].get("content", "")
    rejected_resp = rec.get("rejected_response")
    if not rejected_resp and isinstance(rec.get("rejected"), list) and rec["rejected"]:
        rejected_resp = rec["rejected"][-1].get("content", "")
    return str(chosen_resp or ""), str(rejected_resp or "")


def _percentile(sorted_vals: Sequence[int], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    rank = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return float(sorted_vals[lo])
    frac = rank - lo
    return round(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac, 2)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def extract_word_shingles(text: str, k: int = 5) -> Set[str]:
    """Extracts space-joined lowercase alphanumeric word k-grams from protocol prompt text.

    Automatically strips the standard 1-line `Synthesize a formally verified MITRE CPSA...`
    prompt prefix when present so shared instruction boilerplate never inflates similarity.
    """
    if not text:
        return set()
    k_val = max(1, int(k))
    body = _PROMPT_PREFIX_RE.sub("", str(text), count=1)
    tokens = re.findall(r"[a-z0-9]+", body.lower())
    if len(tokens) < k_val:
        return set()
    return {" ".join(tokens[i : i + k_val]) for i in range(len(tokens) - k_val + 1)}


def extract_document_base_key(folder_or_id: str) -> Optional[str]:
    """Returns the normalized base document key before `__` for multi-section protocols.

    For example:
    - `3gpp_3gpp_ts_33_203__authentication` -> `3gpp_3gpp_ts_33_203`
    - `3gpp_3gpp_ts_33_203__authentication_and_key_agreement` -> `3gpp_3gpp_ts_33_203`
    - `ietf_draft_draft_ietf_lake_authkem_edhoc_01__kem_based_edhoc` -> `ietf_draft_draft_ietf_lake_authkem_edhoc_01`
    - `rfc5246` -> `None`
    """
    raw = str(folder_or_id or "").strip()
    if "__" not in raw:
        return None
    prefix = raw.split("__", 1)[0].strip().lower()
    if not prefix:
        return None
    prefix = re.sub(r"\brfc[\s_-]+(\d+)\b", r"rfc\1", prefix)
    normalized = re.sub(r"[^a-z0-9]+", "_", prefix).strip("_")
    if normalized in _UNKNOWN_TOKENS:
        return None
    return normalized


def infer_protocol_family(identifier: str, title: str = "") -> Optional[str]:
    """Infers a coarse cryptographic protocol family for strict family-holdout splits.

    Groups:
    - `noise_pattern_*` -> `noise`
    - `edhoc` / `lake` -> `edhoc`
    - `gdoi` / `gsakmp` / `gkmp` -> `group_key_mgmt`
    - `ikev2` / `isakmp` / `ike` -> `ike`
    - `eap` -> `eap`
    - `tls` / `dtls` / `ssl` -> `tls`
    - `ssh` -> `ssh`
    - `radius` / `diameter` -> `aaa`
    - `snmp` / `usm` -> `snmp`
    - `mobile_ip` / `mipv4` / `mipv6` / `nemo` -> `mobile_ip`
    - `cmp` / `crmf` -> `cmp`
    - `kerberos` -> `kerberos`
    - `pake` / `spake` / `jpake` / `cpace` / `srp` / `pak_` -> `pake`
    - `send` / `nd` -> `nd_send`
    """
    raw_id = str(identifier or "").lower()
    raw_title = str(title or "").lower()
    id_spaced = re.sub(r"[^a-z0-9]+", " ", raw_id).strip()
    title_spaced = re.sub(r"[^a-z0-9]+", " ", raw_title).strip()
    combined = f"{id_spaced} {title_spaced}".strip()
    if not combined:
        return None

    # 1. Noise Protocol Framework
    if (
        re.search(r"\bnoise\b", id_spaced)
        or re.search(r"\bnoise\s+(?:pattern|protocol|handshake|framework)\b", combined)
    ):
        return "noise"

    # 2. EDHOC / IETF LAKE
    if (
        re.search(r"\bedhoc\b", combined)
        or re.search(r"\blake\b", id_spaced)
        or re.search(r"\b(?:ietf\s+lake|lake\s+wg|lake\s+edhoc|authkem)\b", combined)
    ):
        return "edhoc"

    # 3. Group Key Management (GDOI / GSAKMP / GKMP)
    if re.search(r"\b(?:gdoi|gsakmp|gkmp|group\s+key\s+management)\b", combined):
        return "group_key_mgmt"

    # 4. EAP (before IKE/TLS so EAP-TLS / EAP-IKEv2 stay in EAP family)
    if re.search(
        r"\b(?:eap(?:tls|ttls|aka|psk|pwd|fast|sim|md5|gtc|peap)?|extensible\s+authentication\s+protocol)\b",
        combined,
    ):
        return "eap"

    # 5. IKE / ISAKMP
    if re.search(r"\b(?:ikev[12]|isakmp|ike|internet\s+key\s+exchange)\b", combined):
        return "ike"

    # 6. TLS / DTLS / SSL
    if re.search(
        r"\b(?:d?tls(?:v?\d(?:\s*\d)?)?|ssl(?:v?\d(?:\s*\d)?)?|transport\s+layer\s+security)\b",
        combined,
    ):
        return "tls"

    # 7. SSH
    if re.search(r"\b(?:ssh(?:v?[12])?|secure\s+shell)\b", combined):
        return "ssh"

    # 8. AAA (RADIUS / Diameter)
    if re.search(r"\b(?:radius|diameter)\b", combined):
        return "aaa"

    # 9. SNMP / USM
    if re.search(r"\b(?:snmp(?:v?[123])?|usm)\b", combined):
        return "snmp"

    # 10. Mobile IP / NEMO
    if re.search(r"\b(?:mobile\s+ip(?:v?[46])?|mipv?[46]|nemo)\b", combined):
        return "mobile_ip"

    # 11. CMP / CRMF
    if re.search(r"\b(?:cmp(?:v?[123])?|crmf|certificate\s+management\s+protocol)\b", combined):
        return "cmp"

    # 12. Kerberos
    if re.search(r"\b(?:kerberos(?:v?[45])?|krb[45]?)\b", combined):
        return "kerberos"

    # 13. PAKE (SPAKE, J-PAKE, CPace, SRP, PAK)
    if (
        re.search(r"\b(?:[aj]?pake|spake2?(?:\s*plus|\s*ee)?|j\s*pake|cpace|srp(?:\s*6a?)?|augpake|apake)\b", combined)
        or re.search(r"(?:^|[^a-z0-9])pak[_-]", f"{raw_id} {raw_title}")
        or re.search(r"\bpak\b", id_spaced)
    ):
        return "pake"

    # 14. SEND / Neighbor Discovery (avoid generic English verb "send" / ordinal "2nd")
    if (
        re.search(r"\b(?:secure\s+neighbor\s+discovery|neighbor\s+discovery|nd\s+send|send\s+nd|ndp)\b", combined)
        or re.search(r"\(\s*send\s*\)", raw_title)
        or re.search(r"\b(?:send|nd)\b", id_spaced)
    ):
        return "nd_send"

    return None


def cluster_protocol_records(
    records: Sequence[Dict[str, Any]],
    shingle_containment_threshold: float = 0.35,
    shingle_jaccard_threshold: float = 0.25,
    group_multi_section: bool = True,
    group_families: bool = False,
) -> Dict[str, Any]:
    """Clusters SFT protocol records via Union-Find to eliminate split leakage and detect near-duplicates.

    Unions any pair `(i, j)` sharing:
    1. Exact normalized `rfc_id` or `protocol_name`
    2. Same multi-section document base key (`__` prefix, when `group_multi_section=True`)
    3. Word 5-gram shingle containment `>= shingle_containment_threshold` OR
       Jaccard `>= shingle_jaccard_threshold`
    4. Same inferred protocol family (when `group_families=True`)

    Returns:
        `{"clusters": List[List[int]], "cluster_reasons": List[Dict], "near_duplicate_pairs": List[Dict]}`
    """
    n = len(records)
    if n == 0:
        return {"clusters": [], "cluster_reasons": [], "near_duplicate_pairs": []}

    uf = _UnionFind(n)
    edge_records: List[Dict[str, Any]] = []

    rfc_ids_raw: List[str] = []
    proto_names_raw: List[str] = []
    folder_names_raw: List[str] = []
    norm_rfc_ids: List[Optional[str]] = []
    norm_protos: List[Optional[str]] = []
    norm_folders: List[Optional[str]] = []
    base_keys_per_rec: List[Set[str]] = []
    families: List[Optional[str]] = []
    shingles_list: List[Set[str]] = []

    by_rfc_id: Dict[str, List[int]] = defaultdict(list)
    by_proto_name: Dict[str, List[int]] = defaultdict(list)
    by_base_key: Dict[str, List[int]] = defaultdict(list)
    by_family: Dict[str, List[int]] = defaultdict(list)
    inverted: Dict[str, List[int]] = defaultdict(list)

    for idx, rec in enumerate(records):
        rfc_raw = str(rec.get("rfc_id") or "").strip()
        proto_raw = str(rec.get("protocol_name") or "").strip()
        folder_raw = str(rec.get("folder_name") or "").strip()
        user_text = _extract_user_prompt_text(rec)
        title = _extract_title_from_record(rec, user_text)

        rfc_ids_raw.append(rfc_raw)
        proto_names_raw.append(proto_raw)
        folder_names_raw.append(folder_raw)

        n_rfc = _normalize_rfc_id(rfc_raw)
        n_proto = _normalize_identifier(proto_raw)
        n_folder = _normalize_identifier(folder_raw)
        norm_rfc_ids.append(n_rfc)
        norm_protos.append(n_proto)
        norm_folders.append(n_folder)

        if n_rfc:
            by_rfc_id[n_rfc].append(idx)
        if n_proto:
            by_proto_name[n_proto].append(idx)

        bks = _extract_record_base_keys(rec) if group_multi_section else set()
        base_keys_per_rec.append(bks)
        for bk in sorted(bks):
            by_base_key[bk].append(idx)

        fam = infer_protocol_family(f"{folder_raw} {rfc_raw} {proto_raw}", title=title)
        families.append(fam)
        if group_families and fam:
            by_family[fam].append(idx)

        sh = extract_word_shingles(user_text, k=5)
        shingles_list.append(sh)
        if len(sh) >= _MIN_SHINGLES_FOR_OVERLAP:
            for gram in sh:
                inverted[gram].append(idx)

    # If a record without `__` has exact normalized folder/rfc_id matching an active
    # multi-section base key, attach it to that base-key group as well.
    if group_multi_section and by_base_key:
        for idx in range(n):
            for cand in (norm_folders[idx], norm_rfc_ids[idx]):
                if cand and cand in by_base_key and idx not in by_base_key[cand]:
                    by_base_key[cand].append(idx)

    def _union_group(indices: List[int], reason: str) -> None:
        if len(indices) < 2:
            return
        ordered = sorted(set(indices))
        anchor = ordered[0]
        for other in ordered[1:]:
            uf.union(anchor, other)
            edge_records.append({"i": anchor, "j": other, "reason": reason})

    # Rule 1: Exact normalized rfc_id or protocol_name
    for key, idxs in by_rfc_id.items():
        _union_group(idxs, f"exact_rfc_id:{key}")
    for key, idxs in by_proto_name.items():
        _union_group(idxs, f"exact_protocol_name:{key}")

    # Rule 2: Multi-section base document key
    if group_multi_section:
        for bk, idxs in by_base_key.items():
            _union_group(idxs, f"multi_section_base_key:{bk}")

    # Rule 3: 5-gram shingle containment / Jaccard overlap
    pair_intersections: Dict[Tuple[int, int], int] = defaultdict(int)
    for posting in inverted.values():
        m = len(posting)
        if m < 2:
            continue
        for a_pos in range(m):
            i = posting[a_pos]
            for b_pos in range(a_pos + 1, m):
                j = posting[b_pos]
                pair_intersections[(i, j)] += 1

    near_duplicate_pairs: List[Dict[str, Any]] = []
    for (i, j), inter in pair_intersections.items():
        size_a = len(shingles_list[i])
        size_b = len(shingles_list[j])
        min_size = min(size_a, size_b)
        union_size = size_a + size_b - inter
        if min_size <= 0 or union_size <= 0:
            continue
        containment = inter / min_size
        jaccard = inter / union_size

        if containment >= shingle_containment_threshold or jaccard >= shingle_jaccard_threshold:
            uf.union(i, j)
            edge_records.append(
                {
                    "i": i,
                    "j": j,
                    "reason": "shingle_overlap",
                    "containment": round(containment, 4),
                    "jaccard": round(jaccard, 4),
                    "shared_shingles": inter,
                }
            )

        if jaccard >= _NEAR_DUPLICATE_JACCARD_THRESHOLD or containment >= _NEAR_DUPLICATE_CONTAINMENT_THRESHOLD:
            near_duplicate_pairs.append(
                {
                    "index_a": i,
                    "index_b": j,
                    "rfc_id_a": rfc_ids_raw[i],
                    "rfc_id_b": rfc_ids_raw[j],
                    "protocol_a": proto_names_raw[i] or folder_names_raw[i],
                    "protocol_b": proto_names_raw[j] or folder_names_raw[j],
                    "folder_a": folder_names_raw[i],
                    "folder_b": folder_names_raw[j],
                    "containment": round(containment, 4),
                    "jaccard": round(jaccard, 4),
                    "shared_shingles": inter,
                }
            )

    # Rule 4: Coarse protocol family grouping (optional)
    if group_families:
        for fam, idxs in by_family.items():
            _union_group(idxs, f"family:{fam}")

    near_duplicate_pairs.sort(
        key=lambda p: (-p["containment"], -p["jaccard"], p["index_a"], p["index_b"])
    )

    # Materialize deterministic clusters sorted by first member index
    members_by_root: Dict[int, List[int]] = defaultdict(list)
    for idx in range(n):
        members_by_root[uf.find(idx)].append(idx)

    edges_by_root: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    reasons_by_root: Dict[int, Set[str]] = defaultdict(set)
    for edge in edge_records:
        root = uf.find(edge["i"])
        edges_by_root[root].append(edge)
        reasons_by_root[root].add(str(edge["reason"]))

    sorted_roots = sorted(members_by_root.keys(), key=lambda r: members_by_root[r][0])
    clusters: List[List[int]] = []
    cluster_reasons: List[Dict[str, Any]] = []
    for cid, root in enumerate(sorted_roots):
        members = sorted(members_by_root[root])
        clusters.append(members)
        reasons = sorted(reasons_by_root.get(root, set())) or ["singleton"]
        cluster_reasons.append(
            {
                "cluster_id": cid,
                "indices": members,
                "size": len(members),
                "rfc_ids": [rfc_ids_raw[i] for i in members],
                "protocols": [proto_names_raw[i] or folder_names_raw[i] for i in members],
                "families": sorted({families[i] for i in members if families[i]}),
                "reasons": reasons,
                "edges": edges_by_root.get(root, []),
            }
        )

    return {
        "clusters": clusters,
        "cluster_reasons": cluster_reasons,
        "near_duplicate_pairs": near_duplicate_pairs,
    }


def split_sft_and_dpo_zero_leakage(
    sft_records: Sequence[Dict[str, Any]],
    dpo_records: Optional[Sequence[Dict[str, Any]]] = None,
    val_ratio: float = 0.1,
    seed: int = 42,
    group_families: bool = False,
    shingle_containment_threshold: float = 0.35,
    shingle_jaccard_threshold: float = 0.25,
) -> Dict[str, Any]:
    """Partitions whole protocol clusters into stratified train/val splits with zero SFT/DPO leakage.

    - Never splits a protocol cluster across train and val.
    - Stratifies cluster assignment across `basic` vs `diffie-hellman` clusters.
    - Guarantees `val` is non-empty whenever `val_ratio > 0` and `len(clusters) >= 2`,
      and `train` is always non-empty when `len(sft_records) >= 1`.
    - Routes every DPO record strictly according to its protocol's assigned split (`train` vs `val`).
    """
    if val_ratio < 0.0 or val_ratio >= 1.0:
        raise ValueError(f"val_ratio must be in [0.0, 1.0), got {val_ratio!r}")

    sft_list = list(sft_records)
    dpo_list = list(dpo_records or [])

    clustering = cluster_protocol_records(
        records=sft_list,
        shingle_containment_threshold=shingle_containment_threshold,
        shingle_jaccard_threshold=shingle_jaccard_threshold,
        group_multi_section=True,
        group_families=group_families,
    )
    clusters: List[List[int]] = clustering["clusters"]
    near_dups: List[Dict[str, Any]] = clustering["near_duplicate_pairs"]

    val_cluster_ids: Set[int] = set()
    if val_ratio > 0.0 and len(clusters) >= 2:
        rng = random.Random(seed)
        dh_cids: List[int] = []
        basic_cids: List[int] = []
        for cid, members in enumerate(clusters):
            if any(_is_dh_algebra(sft_list[i].get("algebra")) for i in members):
                dh_cids.append(cid)
            else:
                basic_cids.append(cid)

        def _select_stratum_val(stratum_cids: List[int]) -> Set[int]:
            if len(stratum_cids) < 2:
                return set()
            order = list(stratum_cids)
            rng.shuffle(order)
            stratum_total = sum(len(clusters[c]) for c in order)
            target = round(stratum_total * val_ratio)
            if target <= 0:
                return set()
            selected: Set[int] = set()
            selected_count = 0
            # Keep at least 1 cluster in train within this stratum
            for cid in order:
                if len(selected) >= len(order) - 1:
                    break
                c_size = len(clusters[cid])
                if abs((selected_count + c_size) - target) < abs(selected_count - target):
                    selected.add(cid)
                    selected_count += c_size
                elif selected_count == 0 and c_size <= max(target * 2, 1):
                    selected.add(cid)
                    selected_count += c_size
            return selected

        val_cluster_ids.update(_select_stratum_val(dh_cids))
        val_cluster_ids.update(_select_stratum_val(basic_cids))

        # Guarantee non-empty val whenever val_ratio > 0 and len(clusters) >= 2
        if not val_cluster_ids:
            all_cids = list(range(len(clusters)))
            rng.shuffle(all_cids)
            # Pick a smallest cluster so train retains the majority of records
            all_cids.sort(key=lambda c: len(clusters[c]))
            val_cluster_ids.add(all_cids[0])

        # Safety invariant: train must never be empty
        if len(val_cluster_ids) == len(clusters):
            largest_cid = max(val_cluster_ids, key=lambda c: len(clusters[c]))
            val_cluster_ids.remove(largest_cid)

    val_sft_indices: Set[int] = set()
    for cid in val_cluster_ids:
        val_sft_indices.update(clusters[cid])

    sft_train: List[Dict[str, Any]] = []
    sft_val: List[Dict[str, Any]] = []
    for idx, rec in enumerate(sft_list):
        if idx in val_sft_indices:
            sft_val.append(rec)
        else:
            sft_train.append(rec)

    # Build strict routing indices from val SFT records so DPO can NEVER leak val protocols into train
    val_run_ids: Set[str] = set()
    val_folders: Set[str] = set()
    val_rfcs: Set[str] = set()
    val_protos: Set[str] = set()
    val_base_keys: Set[str] = set()
    val_shingle_sets: List[Set[str]] = []

    train_run_ids: Set[str] = set()
    train_folders: Set[str] = set()
    train_rfcs: Set[str] = set()
    train_protos: Set[str] = set()
    train_base_keys: Set[str] = set()

    for rec in sft_val:
        keys = _extract_record_identity_keys(rec)
        if keys["run_id"]:
            val_run_ids.add(keys["run_id"])
        if keys["folder_name"]:
            val_folders.add(keys["folder_name"])
        if keys["rfc_id"]:
            val_rfcs.add(keys["rfc_id"])
        if keys["protocol_name"]:
            val_protos.add(keys["protocol_name"])
        val_base_keys.update(keys["base_keys"])
        sh = extract_word_shingles(_extract_user_prompt_text(rec), k=5)
        if len(sh) >= _MIN_SHINGLES_FOR_OVERLAP:
            val_shingle_sets.append(sh)

    for rec in sft_train:
        keys = _extract_record_identity_keys(rec)
        if keys["run_id"]:
            train_run_ids.add(keys["run_id"])
        if keys["folder_name"]:
            train_folders.add(keys["folder_name"])
        if keys["rfc_id"]:
            train_rfcs.add(keys["rfc_id"])
        if keys["protocol_name"]:
            train_protos.add(keys["protocol_name"])
        train_base_keys.update(keys["base_keys"])

    dpo_train: List[Dict[str, Any]] = []
    dpo_val: List[Dict[str, Any]] = []
    unmatched_dpo = 0

    for rec in dpo_list:
        keys = _extract_record_identity_keys(rec)
        matches_val = bool(
            (keys["run_id"] and keys["run_id"] in val_run_ids)
            or (keys["folder_name"] and keys["folder_name"] in val_folders)
            or (keys["rfc_id"] and keys["rfc_id"] in val_rfcs)
            or (keys["protocol_name"] and keys["protocol_name"] in val_protos)
            or (keys["base_keys"] & val_base_keys)
            or (keys["folder_name"] and keys["folder_name"] in val_base_keys)
            or (keys["rfc_id"] and keys["rfc_id"] in val_base_keys)
        )
        if matches_val:
            dpo_val.append(rec)
            continue

        matches_train = bool(
            (keys["run_id"] and keys["run_id"] in train_run_ids)
            or (keys["folder_name"] and keys["folder_name"] in train_folders)
            or (keys["rfc_id"] and keys["rfc_id"] in train_rfcs)
            or (keys["protocol_name"] and keys["protocol_name"] in train_protos)
            or (keys["base_keys"] & train_base_keys)
            or (keys["folder_name"] and keys["folder_name"] in train_base_keys)
            or (keys["rfc_id"] and keys["rfc_id"] in train_base_keys)
        )
        if matches_train:
            dpo_train.append(rec)
            continue

        # Orphan DPO record: verify prompt shingles against val SFT before routing to train
        unmatched_dpo += 1
        dpo_sh = extract_word_shingles(_extract_user_prompt_text(rec), k=5)
        leaked_to_val = False
        if len(dpo_sh) >= _MIN_SHINGLES_FOR_OVERLAP:
            for vsh in val_shingle_sets:
                inter = len(dpo_sh & vsh)
                if not inter:
                    continue
                containment = inter / min(len(dpo_sh), len(vsh))
                jaccard = inter / (len(dpo_sh) + len(vsh) - inter)
                if containment >= shingle_containment_threshold or jaccard >= shingle_jaccard_threshold:
                    leaked_to_val = True
                    break
        if leaked_to_val:
            dpo_val.append(rec)
        else:
            dpo_train.append(rec)

    sft_train_dh = sum(1 for r in sft_train if _is_dh_algebra(r.get("algebra")))
    sft_val_dh = sum(1 for r in sft_val if _is_dh_algebra(r.get("algebra")))

    split_summary = {
        "seed": seed,
        "requested_val_ratio": val_ratio,
        "actual_val_ratio": round(len(sft_val) / len(sft_list), 4) if sft_list else 0.0,
        "group_families": group_families,
        "shingle_containment_threshold": shingle_containment_threshold,
        "shingle_jaccard_threshold": shingle_jaccard_threshold,
        "total_sft": len(sft_list),
        "sft_train_count": len(sft_train),
        "sft_val_count": len(sft_val),
        "sft_train_basic": len(sft_train) - sft_train_dh,
        "sft_train_dh": sft_train_dh,
        "sft_val_basic": len(sft_val) - sft_val_dh,
        "sft_val_dh": sft_val_dh,
        "total_clusters": len(clusters),
        "train_clusters_count": len(clusters) - len(val_cluster_ids),
        "val_clusters_count": len(val_cluster_ids),
        "total_dpo": len(dpo_list),
        "dpo_train_count": len(dpo_train),
        "dpo_val_count": len(dpo_val),
        "unmatched_dpo_count": unmatched_dpo,
        "near_duplicate_pairs_count": len(near_dups),
    }

    return {
        "sft_train": sft_train,
        "sft_val": sft_val,
        "dpo_train": dpo_train,
        "dpo_val": dpo_val,
        "clusters": clusters,
        "near_duplicate_pairs": near_dups,
        "split_summary": split_summary,
    }


def _audit_sft_subset(records: Sequence[Dict[str, Any]], target_format: str) -> Dict[str, Any]:
    fmt = (target_format or "scm").strip().lower()
    total = len(records)
    basic_count = 0
    dh_count = 0
    missing_dh_herald_algebra_ids: List[str] = []
    repair_meta_comment_ids: List[str] = []
    repetition_loop_ids: List[str] = []
    think_lengths: List[int] = []

    for idx, rec in enumerate(records):
        label = str(rec.get("folder_name") or rec.get("rfc_id") or rec.get("protocol_name") or f"idx_{idx}")
        asst = _extract_assistant_content(rec)
        think_text, body = _split_think_and_body(asst)
        think_lengths.append(len(think_text))

        rec_is_dh = _is_dh_algebra(rec.get("algebra"))
        if not rec_is_dh and fmt == "scm" and re.search(r"\(\s*defprotocol\s+\S+\s+diffie-hellman\b", body, re.IGNORECASE):
            rec_is_dh = True
        if rec_is_dh:
            dh_count += 1
        else:
            basic_count += 1

        if fmt == "scm" and rec_is_dh:
            herald_form = _extract_scm_herald_form(body)
            has_dh_algebra_in_herald = bool(
                herald_form and re.search(r"\(\s*algebra\s+diffie-hellman\s*\)", herald_form, re.IGNORECASE)
            )
            if not has_dh_algebra_in_herald:
                missing_dh_herald_algebra_ids.append(label)

        if _has_repair_meta_comment(body, target_format=fmt):
            repair_meta_comment_ids.append(label)

        if _has_repetition_loop(think_text):
            repetition_loop_ids.append(label)

    sorted_lengths = sorted(think_lengths)
    think_stats = {
        "min": sorted_lengths[0] if sorted_lengths else 0,
        "median": round(float(statistics.median(sorted_lengths)), 2) if sorted_lengths else 0.0,
        "mean": round(sum(sorted_lengths) / len(sorted_lengths), 2) if sorted_lengths else 0.0,
        "p90": _percentile(sorted_lengths, 90.0),
        "max": sorted_lengths[-1] if sorted_lengths else 0,
        "over_10000_count": sum(1 for length in sorted_lengths if length > 10000),
    }

    clustering = cluster_protocol_records(records)
    near_dups = clustering["near_duplicate_pairs"]

    return {
        "total_count": total,
        "basic_count": basic_count,
        "dh_count": dh_count,
        "basic_share": round(basic_count / total, 4) if total else 0.0,
        "dh_share": round(dh_count / total, 4) if total else 0.0,
        "missing_dh_herald_algebra_count": len(missing_dh_herald_algebra_ids),
        "missing_dh_herald_algebra_samples": missing_dh_herald_algebra_ids[:25],
        "repair_meta_comment_hits": len(repair_meta_comment_ids),
        "repair_meta_comment_samples": repair_meta_comment_ids[:25],
        "think_chars": think_stats,
        "repetition_loop_count": len(repetition_loop_ids),
        "repetition_loop_samples": repetition_loop_ids[:25],
        "intra_set_near_duplicate_count": len(near_dups),
        "intra_set_near_duplicate_pairs": near_dups,
    }


def _audit_dpo_subset(records: Sequence[Dict[str, Any]], target_format: str) -> Dict[str, Any]:
    fmt = (target_format or "scm").strip().lower()
    total = len(records)
    unique_keys: Set[Tuple[str, str]] = set()
    stage5_count = 0
    stage6_count = 0
    other_stage_count = 0
    basic_count = 0
    dh_count = 0
    herald_identical_count = 0
    comment_deltas: List[int] = []
    chosen_longer_count = 0
    rejected_longer_count = 0
    equal_length_count = 0
    think_biases: List[float] = []

    for idx, rec in enumerate(records):
        rec_fmt = str(rec.get("target_format") or fmt).strip().lower()
        chosen_resp, rejected_resp = _dpo_response_texts(rec)
        think_text, chosen_body = _split_think_and_body(chosen_resp)
        _, rejected_body = _split_think_and_body(rejected_resp)

        proto_key = (
            _normalize_rfc_id(rec.get("rfc_id"))
            or _normalize_identifier(rec.get("folder_name"))
            or _normalize_identifier(rec.get("protocol_name"))
            or f"idx_{idx}"
        )
        rejected_hash = (
            str(rec.get("rejected_body_sha256") or "").strip()
            or _compute_herald_invariant_hash(rejected_body, target_format=rec_fmt)
            or hashlib.sha256(rejected_resp.encode("utf-8")).hexdigest()
        )
        unique_keys.add((proto_key, rejected_hash))

        stage = str(rec.get("stage") or "").strip().lower()
        if "stage5" in stage:
            stage5_count += 1
        elif "stage6" in stage:
            stage6_count += 1
        else:
            other_stage_count += 1

        explicit_is_dh = rec.get("is_dh")
        if isinstance(explicit_is_dh, bool):
            rec_is_dh = explicit_is_dh
        elif rec.get("algebra") is not None:
            rec_is_dh = _is_dh_algebra(rec.get("algebra"))
        elif rec_fmt == "json":
            rec_is_dh = '"message_algebra": "diffie-hellman"' in chosen_body or '"diffie-hellman"' in chosen_body
        else:
            rec_is_dh = bool(
                re.search(r"\(\s*(?:algebra|defprotocol\s+\S+)\s+diffie-hellman\b", chosen_body, re.IGNORECASE)
            )
        if rec_is_dh:
            dh_count += 1
        else:
            basic_count += 1

        # Herald identical check
        explicit_herald_id = rec.get("herald_identical")
        if isinstance(explicit_herald_id, bool):
            is_herald_identical = explicit_herald_id
        elif rec_fmt == "json":
            try:
                c_obj = json.loads(chosen_body)
                r_obj = json.loads(rejected_body)
                is_herald_identical = (
                    isinstance(c_obj, dict)
                    and isinstance(r_obj, dict)
                    and c_obj.get("herald_comment") == r_obj.get("herald_comment")
                )
            except Exception:
                is_herald_identical = False
        else:
            c_herald = _extract_scm_herald_form(chosen_body)
            r_herald = _extract_scm_herald_form(rejected_body)
            c_norm = re.sub(r"\s+", " ", c_herald).strip() if c_herald else ""
            r_norm = re.sub(r"\s+", " ", r_herald).strip() if r_herald else ""
            is_herald_identical = c_norm == r_norm
        if is_herald_identical:
            herald_identical_count += 1

        # Comment delta chars
        explicit_delta = rec.get("comment_delta_chars")
        if isinstance(explicit_delta, (int, float)) and not isinstance(explicit_delta, bool):
            comment_delta = int(explicit_delta)
        elif rec_fmt == "json":
            comment_delta = _count_json_comment_chars(chosen_body) - _count_json_comment_chars(rejected_body)
        else:
            comment_delta = _count_scm_comment_chars(chosen_body) - _count_scm_comment_chars(rejected_body)
        comment_deltas.append(comment_delta)

        # Chosen vs rejected body length bias
        c_len = len(chosen_body)
        r_len = len(rejected_body)
        if c_len > r_len:
            chosen_longer_count += 1
        elif r_len > c_len:
            rejected_longer_count += 1
        else:
            equal_length_count += 1

        # Think-chosen bias
        explicit_bias = rec.get("think_chosen_bias")
        if isinstance(explicit_bias, (int, float)) and not isinstance(explicit_bias, bool):
            think_biases.append(float(explicit_bias))
        else:
            think_biases.append(_compute_think_chosen_bias(think_text, chosen_body, rejected_body))

    unique_count = len(unique_keys)
    return {
        "total_count": total,
        "unique_protocol_rejected_hash_count": unique_count,
        "duplicate_count": total - unique_count,
        "stage5_count": stage5_count,
        "stage6_count": stage6_count,
        "other_stage_count": other_stage_count,
        "stage5_share": round(stage5_count / total, 4) if total else 0.0,
        "stage6_share": round(stage6_count / total, 4) if total else 0.0,
        "basic_count": basic_count,
        "dh_count": dh_count,
        "basic_share": round(basic_count / total, 4) if total else 0.0,
        "dh_share": round(dh_count / total, 4) if total else 0.0,
        "herald_identical_count": herald_identical_count,
        "herald_identical_rate": round(herald_identical_count / total, 4) if total else 0.0,
        "comment_delta_chars_mean": round(sum(comment_deltas) / len(comment_deltas), 2) if comment_deltas else 0.0,
        "comment_delta_chars_median": round(float(statistics.median(comment_deltas)), 2) if comment_deltas else 0.0,
        "chosen_longer_count": chosen_longer_count,
        "rejected_longer_count": rejected_longer_count,
        "equal_length_count": equal_length_count,
        "chosen_longer_share": round(chosen_longer_count / total, 4) if total else 0.0,
        "rejected_longer_share": round(rejected_longer_count / total, 4) if total else 0.0,
        "chosen_to_rejected_longer_ratio": (
            round(chosen_longer_count / rejected_longer_count, 4)
            if rejected_longer_count > 0
            else (float(chosen_longer_count) if chosen_longer_count > 0 else 0.0)
        ),
        "think_chosen_bias_mean": round(sum(think_biases) / len(think_biases), 4) if think_biases else 0.0,
        "think_chosen_bias_max": round(max(think_biases), 4) if think_biases else 0.0,
    }


def _audit_cross_split_leakage(
    train_sft: Sequence[Dict[str, Any]],
    train_dpo: Sequence[Dict[str, Any]],
    val_sft: Sequence[Dict[str, Any]],
    val_dpo: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    train_rfcs: Set[str] = set()
    train_protos: Set[str] = set()
    train_folders: Set[str] = set()
    train_base_keys: Set[str] = set()
    train_run_ids: Set[str] = set()

    val_rfcs: Set[str] = set()
    val_protos: Set[str] = set()
    val_folders: Set[str] = set()
    val_base_keys: Set[str] = set()
    val_run_ids: Set[str] = set()

    train_shingles: List[Set[str]] = []
    val_shingles: List[Set[str]] = []
    train_inverted: Dict[str, List[int]] = defaultdict(list)

    for idx, rec in enumerate(train_sft):
        keys = _extract_record_identity_keys(rec)
        if keys["run_id"]:
            train_run_ids.add(keys["run_id"])
        if keys["rfc_id"]:
            train_rfcs.add(keys["rfc_id"])
        if keys["protocol_name"]:
            train_protos.add(keys["protocol_name"])
        if keys["folder_name"]:
            train_folders.add(keys["folder_name"])
        train_base_keys.update(keys["base_keys"])
        sh = extract_word_shingles(_extract_user_prompt_text(rec), k=5)
        train_shingles.append(sh)
        if len(sh) >= _MIN_SHINGLES_FOR_OVERLAP:
            for gram in sh:
                train_inverted[gram].append(idx)

    for rec in val_sft:
        keys = _extract_record_identity_keys(rec)
        if keys["run_id"]:
            val_run_ids.add(keys["run_id"])
        if keys["rfc_id"]:
            val_rfcs.add(keys["rfc_id"])
        if keys["protocol_name"]:
            val_protos.add(keys["protocol_name"])
        if keys["folder_name"]:
            val_folders.add(keys["folder_name"])
        val_base_keys.update(keys["base_keys"])
        val_shingles.append(extract_word_shingles(_extract_user_prompt_text(rec), k=5))

    exact_rfc_overlaps = sorted(train_rfcs & val_rfcs)
    exact_proto_overlaps = sorted(train_protos & val_protos)
    exact_folder_overlaps = sorted(train_folders & val_folders)
    exact_protocol_or_rfc_overlap_count = len(
        set(exact_rfc_overlaps) | set(exact_proto_overlaps) | set(exact_folder_overlaps)
    )

    multi_section_overlaps = sorted(
        (train_base_keys & val_base_keys)
        | (train_base_keys & (val_folders | val_rfcs))
        | (val_base_keys & (train_folders | train_rfcs))
    )

    # High-shingle-containment pairs across train_sft vs val_sft
    high_shingle_pairs: List[Dict[str, Any]] = []
    for v_idx, v_sh in enumerate(val_shingles):
        if len(v_sh) < _MIN_SHINGLES_FOR_OVERLAP:
            continue
        counts: Dict[int, int] = defaultdict(int)
        for gram in v_sh:
            for t_idx in train_inverted.get(gram, ()):
                counts[t_idx] += 1
        for t_idx, inter in counts.items():
            t_sh = train_shingles[t_idx]
            min_size = min(len(t_sh), len(v_sh))
            union_size = len(t_sh) + len(v_sh) - inter
            containment = inter / min_size if min_size else 0.0
            jaccard = inter / union_size if union_size else 0.0
            if containment >= _CROSS_SPLIT_CONTAINMENT_THRESHOLD or jaccard >= _CROSS_SPLIT_JACCARD_THRESHOLD:
                high_shingle_pairs.append(
                    {
                        "train_index": t_idx,
                        "val_index": v_idx,
                        "train_rfc_id": str(train_sft[t_idx].get("rfc_id") or ""),
                        "val_rfc_id": str(val_sft[v_idx].get("rfc_id") or ""),
                        "train_protocol": str(
                            train_sft[t_idx].get("protocol_name") or train_sft[t_idx].get("folder_name") or ""
                        ),
                        "val_protocol": str(
                            val_sft[v_idx].get("protocol_name") or val_sft[v_idx].get("folder_name") or ""
                        ),
                        "containment": round(containment, 4),
                        "jaccard": round(jaccard, 4),
                        "shared_shingles": inter,
                    }
                )
    high_shingle_pairs.sort(
        key=lambda p: (-p["containment"], -p["jaccard"], p["train_index"], p["val_index"])
    )

    # DPO-train vs SFT-val overlap check
    val_inverted: Dict[str, List[int]] = defaultdict(list)
    for v_idx, v_sh in enumerate(val_shingles):
        if len(v_sh) >= _MIN_SHINGLES_FOR_OVERLAP:
            for gram in v_sh:
                val_inverted[gram].append(v_idx)

    dpo_train_vs_sft_val_overlaps: List[str] = []
    for d_idx, rec in enumerate(train_dpo):
        keys = _extract_record_identity_keys(rec)
        hit = bool(
            (keys["run_id"] and keys["run_id"] in val_run_ids)
            or (keys["rfc_id"] and keys["rfc_id"] in val_rfcs)
            or (keys["protocol_name"] and keys["protocol_name"] in val_protos)
            or (keys["folder_name"] and keys["folder_name"] in val_folders)
            or (keys["base_keys"] & val_base_keys)
            or (keys["folder_name"] and keys["folder_name"] in val_base_keys)
            or (keys["rfc_id"] and keys["rfc_id"] in val_base_keys)
        )
        if not hit:
            d_sh = extract_word_shingles(_extract_user_prompt_text(rec), k=5)
            if len(d_sh) >= _MIN_SHINGLES_FOR_OVERLAP:
                d_counts: Dict[int, int] = defaultdict(int)
                for gram in d_sh:
                    for v_idx in val_inverted.get(gram, ()):
                        d_counts[v_idx] += 1
                for v_idx, inter in d_counts.items():
                    v_sh = val_shingles[v_idx]
                    containment = inter / min(len(d_sh), len(v_sh))
                    jaccard = inter / (len(d_sh) + len(v_sh) - inter)
                    if containment >= _CROSS_SPLIT_CONTAINMENT_THRESHOLD or jaccard >= _CROSS_SPLIT_JACCARD_THRESHOLD:
                        hit = True
                        break
        if hit:
            dpo_train_vs_sft_val_overlaps.append(
                str(rec.get("folder_name") or rec.get("rfc_id") or rec.get("protocol_name") or f"dpo_idx_{d_idx}")
            )

    # Optional DPO-val vs SFT-train overlap check
    dpo_val_vs_sft_train_overlaps: List[str] = []
    for d_idx, rec in enumerate(val_dpo or []):
        keys = _extract_record_identity_keys(rec)
        hit = bool(
            (keys["run_id"] and keys["run_id"] in train_run_ids)
            or (keys["rfc_id"] and keys["rfc_id"] in train_rfcs)
            or (keys["protocol_name"] and keys["protocol_name"] in train_protos)
            or (keys["folder_name"] and keys["folder_name"] in train_folders)
            or (keys["base_keys"] & train_base_keys)
            or (keys["folder_name"] and keys["folder_name"] in train_base_keys)
            or (keys["rfc_id"] and keys["rfc_id"] in train_base_keys)
        )
        if not hit:
            d_sh = extract_word_shingles(_extract_user_prompt_text(rec), k=5)
            if len(d_sh) >= _MIN_SHINGLES_FOR_OVERLAP:
                d_counts: Dict[int, int] = defaultdict(int)
                for gram in d_sh:
                    for t_idx in train_inverted.get(gram, ()):
                        d_counts[t_idx] += 1
                for t_idx, inter in d_counts.items():
                    t_sh = train_shingles[t_idx]
                    containment = inter / min(len(d_sh), len(t_sh))
                    jaccard = inter / (len(d_sh) + len(t_sh) - inter)
                    if containment >= _CROSS_SPLIT_CONTAINMENT_THRESHOLD or jaccard >= _CROSS_SPLIT_JACCARD_THRESHOLD:
                        hit = True
                        break
        if hit:
            dpo_val_vs_sft_train_overlaps.append(
                str(rec.get("folder_name") or rec.get("rfc_id") or rec.get("protocol_name") or f"val_dpo_idx_{d_idx}")
            )

    leakage_free = (
        exact_protocol_or_rfc_overlap_count == 0
        and len(multi_section_overlaps) == 0
        and len(high_shingle_pairs) == 0
        and len(dpo_train_vs_sft_val_overlaps) == 0
        and len(dpo_val_vs_sft_train_overlaps) == 0
    )

    return {
        "leakage_free": leakage_free,
        "exact_protocol_or_rfc_overlap_count": exact_protocol_or_rfc_overlap_count,
        "exact_rfc_id_overlaps": exact_rfc_overlaps,
        "exact_protocol_name_overlaps": exact_proto_overlaps,
        "exact_folder_name_overlaps": exact_folder_overlaps,
        "multi_section_base_key_overlap_count": len(multi_section_overlaps),
        "multi_section_base_key_overlaps": multi_section_overlaps,
        "high_shingle_containment_pair_count": len(high_shingle_pairs),
        "high_shingle_containment_pairs": high_shingle_pairs,
        "dpo_train_vs_sft_val_overlap_count": len(dpo_train_vs_sft_val_overlaps),
        "dpo_train_vs_sft_val_overlaps": dpo_train_vs_sft_val_overlaps[:50],
        "dpo_val_vs_sft_train_overlap_count": len(dpo_val_vs_sft_train_overlaps),
        "dpo_val_vs_sft_train_overlaps": dpo_val_vs_sft_train_overlaps[:50],
    }


def audit_dataset_hygiene(
    sft_records: Sequence[Dict[str, Any]],
    dpo_records: Optional[Sequence[Dict[str, Any]]] = None,
    val_sft_records: Optional[Sequence[Dict[str, Any]]] = None,
    val_dpo_records: Optional[Sequence[Dict[str, Any]]] = None,
    target_format: str = "scm",
) -> Dict[str, Any]:
    """Audits SFT quality/hygiene, DPO balance/dedup/bias metrics, and cross-split leakage."""
    fmt = (target_format or "scm").strip().lower()
    dpo_list = list(dpo_records or [])

    sft_audit = _audit_sft_subset(sft_records, target_format=fmt)
    dpo_audit = _audit_dpo_subset(dpo_list, target_format=fmt)

    report: Dict[str, Any] = {
        "target_format": fmt,
        "sft": sft_audit,
        "dpo": dpo_audit,
        "cross_split_leakage": None,
        "leakage_free": None,
    }

    if val_sft_records is not None:
        cross_leakage = _audit_cross_split_leakage(
            train_sft=sft_records,
            train_dpo=dpo_list,
            val_sft=val_sft_records,
            val_dpo=val_dpo_records,
        )
        report["val_sft"] = _audit_sft_subset(val_sft_records, target_format=fmt)
        if val_dpo_records is not None:
            report["val_dpo"] = _audit_dpo_subset(val_dpo_records, target_format=fmt)
        report["cross_split_leakage"] = cross_leakage
        report["leakage_free"] = cross_leakage["leakage_free"]

    return report
