"""MITRE CPSA Roletran Pre-Flight Executability Gate (<15 ms)."""

import re
import subprocess
import tempfile
from pathlib import Path
from typing import Optional
from pydantic import BaseModel, Field

from rfc_llm.system_config import SYSTEM_CONFIG
from rfc_llm.logging_config import get_pipeline_logger

logger = get_pipeline_logger("roletran_gate")

__all__ = [
    "RoletranVerificationResult",
    "_strip_scm_comments_and_strings",
    "verify_role_executability",
]


def _strip_scm_comments_and_strings(scm_text: str) -> str:
    """Strips Scheme `;...` line comments and `\"...\"` string literals while preserving newlines/spaces."""
    out: list[str] = []
    in_comment = False
    in_string = False
    escape = False

    for ch in scm_text:
        if in_comment:
            if ch == "\n":
                in_comment = False
                out.append("\n")
            continue

        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
                out.append(" ")
            elif ch == "\n":
                out.append("\n")
            continue

        if ch == ";":
            in_comment = True
            continue
        if ch == '"':
            in_string = True
            out.append(" ")
            continue

        out.append(ch)

    return "".join(out)


class RoletranVerificationResult(BaseModel):
    """Result of the static executability verification pass."""
    is_executable: bool = Field(..., description="True if all roles are mathematically constructible and destructible")
    error_diagnostic: Optional[str] = Field(None, description="Concise error diagnostic if executability failed")
    procedural_defproc_code: Optional[str] = Field(None, description="Compiled defproc procedural code if successful")
    raw_stderr: str = Field(default="", description="Complete stderr from roletran execution")
    validator_binary: str = Field(default="cpsa4roletran", description="Exact binary executed ('cpsa4roletran' or 'cpsa4 -l 1')")
    roletran_algebra_supported: bool = Field(default=True, description="True if protocol uses basic algebra supported by cpsa4roletran")


def verify_role_executability(
    scm_path: Path,
    timeout_seconds: Optional[int] = None,
) -> RoletranVerificationResult:
    """Executes cpsa4roletran on a Scheme model to prove term constructibility and destructibility."""
    effective_timeout = (
        int(timeout_seconds)
        if timeout_seconds is not None and timeout_seconds > 0
        else SYSTEM_CONFIG.ROLETRAN_TIMEOUT_SECONDS
    )
    logger.info("Executing roletran pre-flight executability gate on %s", scm_path)

    if not SYSTEM_CONFIG.CPSA4ROLETRAN_BIN.exists():
        logger.error("cpsa4roletran binary missing at %s", SYSTEM_CONFIG.CPSA4ROLETRAN_BIN)
        raise FileNotFoundError(f"cpsa4roletran binary missing at {SYSTEM_CONFIG.CPSA4ROLETRAN_BIN}")

    try:
        with open(scm_path, "r", encoding="utf-8") as f:
            scm_content = f.read()

        code_only = _strip_scm_comments_and_strings(scm_content)
        is_dh = bool(
            re.search(
                r"\(\s*defprotocol\s+\S+\s+diffie-hellman\b|\(\s*algebra\s+diffie-hellman\s*\)",
                code_only,
            )
        )
        has_stateful_locn = bool(re.search(r"\(\s*(?:load|stor)\b|\blocn\s*\)", code_only))
        if is_dh or has_stateful_locn:
            # MITRE CPSA 4.4.9 cpsa4roletran only supports stateless basic algebra (send/recv over chan).
            # For Diffie-Hellman or stateful locn/load/stor protocols, validate pre-flight syntax and role well-formedness using cpsa4.
            feature_label = "diffie-hellman" if is_dh else "stateful locn/load/stor"
            logger.info("Protocol uses %s; executing cpsa4 -l 1 pre-flight validation gate", feature_label)
            proc = subprocess.run(
                [str(SYSTEM_CONFIG.CPSA4_BIN), "-l", "1", str(scm_path)],
                capture_output=True,
                text=True,
                timeout=effective_timeout,
                check=False,
            )
            stderr_output = proc.stderr.strip()
            stdout_output = proc.stdout.strip()
            combined = (stderr_output + "\n" + stdout_output).strip()
            # Note: When invoked with '-l 1', cpsa4 validates all defprotocol, defrole,
            # and defskeleton blocks before taking 1 search step and exiting with
            # 'Step limit exceeded' on stderr. Reaching 'Step limit exceeded' proves
            # the specification passed all pre-flight syntax, sort, and role checks.
            is_step_limit_only = (
                "Step limit exceeded" in stderr_output
                and "Role not well formed" not in combined
                and "Expecting" not in combined
            )
            has_real_error = (
                "Role not well formed" in combined
                or ("error" in stderr_output.lower() and not is_step_limit_only)
                or (proc.returncode != 0 and not is_step_limit_only)
            )
            if has_real_error:
                error_msg = ""
                for line in stderr_output.splitlines():
                    if line.strip() and "Step limit exceeded" not in line:
                        error_msg = line.strip()
                        break
                if not error_msg:
                    for line in combined.splitlines():
                        if "Role not well formed" in line or "error" in line.lower() or "Expecting" in line:
                            error_msg = line.strip()
                            break
                error_msg = error_msg or stderr_output[:300] or combined[:300]
                logger.warning("Pre-flight cpsa4 -l 1 validation REJECT: %s", error_msg)
                return RoletranVerificationResult(
                    is_executable=False,
                    error_diagnostic=error_msg,
                    raw_stderr=stderr_output or combined,
                    validator_binary="cpsa4 -l 1",
                    roletran_algebra_supported=False,
                )
            logger.info("Pre-flight cpsa4 -l 1 validation PASS: All roles are algebraically well-formed")
            return RoletranVerificationResult(
                is_executable=True,
                procedural_defproc_code=None,
                raw_stderr="",
                validator_binary="cpsa4 -l 1",
                roletran_algebra_supported=False,
            )

        effective_scm_content = scm_content
        has_defmacro = bool(re.search(r"\(\s*defmacro\b", code_only))
        if has_defmacro:
            from rfc_llm.verification_engine.mitre_toolchain_extras import expand_cpsa_macros

            expanded_scm, did_expand = expand_cpsa_macros(
                scm_content,
                timeout_seconds=float(effective_timeout),
            )
            if did_expand:
                logger.info(
                    "Macros expanded via cpsa4prot -e prior to cpsa4roletran for %s (%d -> %d bytes)",
                    scm_path.name,
                    len(scm_content.encode("utf-8", errors="replace")),
                    len(expanded_scm.encode("utf-8", errors="replace")),
                )
                effective_scm_content = expanded_scm
                with tempfile.TemporaryDirectory(prefix="roletran_macro_") as tmpdir:
                    expanded_path = Path(tmpdir) / f"{scm_path.stem}_expanded.scm"
                    expanded_path.write_text(expanded_scm, encoding="utf-8")
                    proc = subprocess.run(
                        [str(SYSTEM_CONFIG.CPSA4ROLETRAN_BIN), str(expanded_path)],
                        capture_output=True,
                        text=True,
                        timeout=effective_timeout,
                        check=False,
                    )
            else:
                logger.warning(
                    "Protocol %s contains (defmacro ...) but cpsa4prot -e expansion failed; running cpsa4roletran on raw .scm",
                    scm_path.name,
                )
                proc = subprocess.run(
                    [str(SYSTEM_CONFIG.CPSA4ROLETRAN_BIN)],
                    input=scm_content,
                    capture_output=True,
                    text=True,
                    timeout=effective_timeout,
                    check=False,
                )
        else:
            proc = subprocess.run(
                [str(SYSTEM_CONFIG.CPSA4ROLETRAN_BIN)],
                input=scm_content,
                capture_output=True,
                text=True,
                timeout=effective_timeout,
                check=False,
            )

        stderr_output = proc.stderr.strip()
        stdout_output = proc.stdout.strip()

        if proc.returncode == 0 and not stderr_output:
            logger.info("Roletran PASS: All protocol roles are statically executable")
            return RoletranVerificationResult(
                is_executable=True,
                procedural_defproc_code=stdout_output,
                raw_stderr="",
            )

        # Parse error message and preserve line/col context: e.g. ":6:6: Received term cannot be fully destructured"
        clean_error = stderr_output
        match = re.search(r":(\d+):(\d+):\s*(.*)", stderr_output)
        if match:
            line_no = int(match.group(1))
            col_no = int(match.group(2))
            core_msg = match.group(3).strip()
            scm_lines = effective_scm_content.splitlines()
            offending_line = scm_lines[line_no - 1].strip() if 1 <= line_no <= len(scm_lines) else ""
            if offending_line:
                clean_error = f"{core_msg} (at .scm line {line_no}, col {col_no}: `{offending_line[:160]}`)"
            else:
                clean_error = f"{core_msg} (at .scm line {line_no}, col {col_no})"

        logger.warning("Roletran REJECT: %s", clean_error)
        return RoletranVerificationResult(
            is_executable=False,
            error_diagnostic=clean_error,
            raw_stderr=stderr_output,
        )

    except subprocess.TimeoutExpired:
        logger.error("Roletran check timed out after %d seconds", effective_timeout)
        return RoletranVerificationResult(
            is_executable=False,
            error_diagnostic=f"Roletran verification timed out after {effective_timeout}s",
            raw_stderr="Timeout",
        )
    except Exception as e:
        logger.error("Unexpected failure running roletran: %s", str(e))
        return RoletranVerificationResult(
            is_executable=False,
            error_diagnostic=str(e),
            raw_stderr=str(e),
        )
