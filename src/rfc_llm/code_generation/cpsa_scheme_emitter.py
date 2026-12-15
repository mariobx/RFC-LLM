"""CPSA Scheme S-Expression Emitter using cpsa4json."""

import re
import subprocess
from pathlib import Path
from typing import Optional

from rfc_llm.code_generation.cpsa_json_serializer import serialize_to_cpsa_json_string
from rfc_llm.intermediate_representation.protocol_syntax_tree import CPSAProtocolSpecification
from rfc_llm.system_config import SYSTEM_CONFIG
from rfc_llm.logging_config import get_pipeline_logger

__all__ = [
    "CPSAJsonCompilationError",
    "sanitize_protocol_stem",
    "emit_cpsa_scheme",
]

logger = get_pipeline_logger("scheme_emitter")


class CPSAJsonCompilationError(Exception):
    """Raised when cpsa4json fails to compile a JSON tree into Scheme S-expressions."""
    pass


def sanitize_protocol_stem(raw_name: str) -> str:
    """Sanitizes a protocol name or filename prefix into a filesystem-safe `.scm` stem."""
    sanitized = re.sub(r"[^a-z0-9_-]+", "_", (raw_name or "").lower()).strip("_")
    return sanitized or "protocol"


def emit_cpsa_scheme(
    spec: CPSAProtocolSpecification,
    output_directory: Path,
    filename_prefix: Optional[str] = None,
) -> Path:
    """Compiles a CPSAProtocolSpecification into a verified MITRE Scheme (.scm) file via cpsa4json."""
    output_directory.mkdir(parents=True, exist_ok=True)
    stem = sanitize_protocol_stem(filename_prefix or spec.protocol_name)
    target_scm_path = output_directory / f"{stem}.scm"

    macro_count = len(spec.macros)
    role_conf_count = sum(len(r.confidential_channels) for r in spec.roles)
    role_auth_count = sum(len(r.authenticated_channels) for r in spec.roles)
    skel_conf_count = sum(len(s.confidential_channels) for s in spec.skeletons)
    skel_auth_count = sum(len(s.authenticated_channels) for s in spec.skeletons)
    total_conf_count = role_conf_count + skel_conf_count
    total_auth_count = role_auth_count + skel_auth_count

    logger.info(
        "Emitting CPSA Scheme S-expressions for '%s' (algebra=%s, macros=%d, roles=%d, skeletons=%d, conf_channels=%d, auth_channels=%d, spec_goals=%d) to %s",
        spec.protocol_name,
        spec.message_algebra,
        macro_count,
        len(spec.roles),
        len(spec.skeletons),
        total_conf_count,
        total_auth_count,
        len(spec.spec_security_goals),
        target_scm_path,
    )
    if macro_count:
        logger.debug(
            "Top-level defmacro forms for '%s': %s",
            spec.protocol_name,
            [f"{m.name}({', '.join(m.params)})" for m in spec.macros],
        )

    json_input_str = serialize_to_cpsa_json_string(spec)

    if not SYSTEM_CONFIG.CPSA4JSON_BIN.exists():
        logger.error("cpsa4json binary not found at %s", SYSTEM_CONFIG.CPSA4JSON_BIN)
        raise FileNotFoundError(f"cpsa4json binary missing at {SYSTEM_CONFIG.CPSA4JSON_BIN}")

    try:
        proc = subprocess.run(
            [str(SYSTEM_CONFIG.CPSA4JSON_BIN)],
            input=json_input_str,
            capture_output=True,
            text=True,
            timeout=SYSTEM_CONFIG.CPSA_TIMEOUT_SECONDS,
            check=False,
        )

        if proc.returncode != 0 or "Bad char in atom" in proc.stdout or "Error" in proc.stderr:
            err_msg = proc.stderr.strip() or proc.stdout.strip() or f"Exited with code {proc.returncode}"
            logger.error("cpsa4json compilation failed: %s", err_msg)
            raise CPSAJsonCompilationError(f"cpsa4json compilation error: {err_msg}")

        scm_content = proc.stdout

        with open(target_scm_path, "w", encoding="utf-8") as f:
            f.write(scm_content)

        emitted_lines = len(scm_content.splitlines())
        emitted_macros = len(re.findall(r"(?m)^\(defmacro\b", scm_content))
        emitted_conf = len(re.findall(r"\(\s*conf\b", scm_content))
        emitted_auth = len(re.findall(r"\(\s*auth\b", scm_content))
        logger.info(
            "Successfully emitted %d lines of Scheme code to %s (defmacro=%d, conf_clauses=%d, auth_clauses=%d)",
            emitted_lines,
            target_scm_path,
            emitted_macros,
            emitted_conf,
            emitted_auth,
        )
        return target_scm_path

    except subprocess.TimeoutExpired as e:
        logger.error("cpsa4json subprocess timed out after %d seconds", SYSTEM_CONFIG.CPSA_TIMEOUT_SECONDS)
        raise CPSAJsonCompilationError(f"cpsa4json compilation timed out: {e}") from e
