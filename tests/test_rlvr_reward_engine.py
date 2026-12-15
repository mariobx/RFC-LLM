"""Comprehensive tests for the live-compiler MITRE CPSA 4.4.9 RLVR / GRPO reward engine.

Covers:
- `extract_code_from_completion` (raw `.scm`, fenced markdown, `<think>` stripping, JSON-IR, garbage)
- `score_cpsa_completion` across GOLD basic/DH/macro/JSON-IR (`+1.0`), broken roletran (`+0.15`),
  all severe anti-cheat traps (`-1.0`: plaintext, cross-role privk/uniq-orig leaks, opaque recv stub,
  vacuous secrecy, degenerate single-role stub), missing DH herald, non-orig in listener, and garbage (`0.0`)
- `score_cpsa_batch` sequential (`max_workers=1`) vs parallel (`max_workers=2`)
- `make_trl_grpo_reward_func` (plain strings + TRL conversational message lists + `spec_text` kwargs)
- `evaluate_completions_jsonl` atomic JSON report writing
- `docs/examples/grpo_trl_cpsa_example.py` (`--dry-run` subprocess + unit tests)
- Structured logging checks (`INFO` batch summary, `WARNING` anti-cheat flags)
"""

from __future__ import annotations

import importlib.util
import json
import logging
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Iterator

import pytest

from rfc_llm.rlvr.cpsa_reward_engine import (
    CPSARewardConfig,
    _detect_scm_anti_cheat_flags,
    evaluate_completions_jsonl,
    extract_code_from_completion,
    make_trl_grpo_reward_func,
    score_cpsa_batch,
    score_cpsa_completion,
)
from rfc_llm.system_config import SYSTEM_CONFIG

REPO_ROOT = Path(__file__).resolve().parent.parent
GRPO_EXAMPLE_SCRIPT = REPO_ROOT / "docs" / "examples" / "grpo_trl_cpsa_example.py"

_MITRE_BINARIES_AVAILABLE = all(
    bin_path.exists()
    for bin_path in (
        SYSTEM_CONFIG.CPSA4_BIN,
        SYSTEM_CONFIG.CPSA4JSON_BIN,
        SYSTEM_CONFIG.CPSA4ROLETRAN_BIN,
        SYSTEM_CONFIG.CPSA4SHAPES_BIN,
        SYSTEM_CONFIG.CPSA4INIT_BIN,
        SYSTEM_CONFIG.CPSA4PP_BIN,
        SYSTEM_CONFIG.CPSA4DIFF_BIN,
        SYSTEM_CONFIG.CPSA4PROT_BIN,
        SYSTEM_CONFIG.CPSA4SAS_BIN,
        SYSTEM_CONFIG.CPSA4GOALSAT_BIN,
    )
)

_GOLD_BASIC_NSL_SCM = """(herald "Needham-Schroeder-Lowe Public-Key Protocol")

(defprotocol nsl basic
  (defrole init
    (vars (a b name) (n1 n2 text) (c chan))
    (trace
      (send c (enc n1 a (pubk b)))
      (recv c (enc n1 n2 b (pubk a)))
      (send c (enc n2 (pubk b))))
    (uniq-orig n1)
    (inputs c a b (pubk a) (pubk b) (privk a)))
  (defrole resp
    (vars (a b name) (n1 n2 text) (c chan))
    (trace
      (recv c (enc n1 a (pubk b)))
      (send c (enc n1 n2 b (pubk a)))
      (recv c (enc n2 (pubk b))))
    (uniq-orig n2)
    (inputs c a b (pubk a) (pubk b) (privk b))))

(defskeleton nsl
  (vars (a b name) (n1 n2 text) (c chan))
  (defstrandmax init (a a) (b b) (n1 n1) (n2 n2) (c c))
  (non-orig (privk a) (privk b)))

(defskeleton nsl
  (vars (a b name) (n1 n2 text) (c chan))
  (defstrandmax resp (a a) (b b) (n1 n1) (n2 n2) (c c))
  (non-orig (privk a) (privk b)))

(defskeleton nsl
  (vars (a b name) (n1 n2 text) (c chan))
  (defstrandmax init (a a) (b b) (n1 n1) (n2 n2) (c c))
  (deflistener n2)
  (non-orig (privk a) (privk b)))
"""

_GOLD_DH_SCM = """(herald "Signed Ephemeral Diffie-Hellman Exchange" (algebra diffie-hellman))

(defprotocol signed_dh diffie-hellman
  (defrole init
    (vars (x rndx) (y expt) (a b name) (c chan))
    (trace
      (send c (cat "M1" a b (exp (gen) x)))
      (recv c (cat "M2" (exp (gen) y) (enc "S" a b (exp (gen) x) (exp (gen) y) (privk b))))
      (send c (enc "C" a b (exp (gen) y) (exp (gen) x) (privk a))))
    (uniq-gen x))
  (defrole resp
    (vars (y rndx) (x expt) (a b name) (c chan))
    (trace
      (recv c (cat "M1" a b (exp (gen) x)))
      (send c (cat "M2" (exp (gen) y) (enc "S" a b (exp (gen) x) (exp (gen) y) (privk b))))
      (recv c (enc "C" a b (exp (gen) y) (exp (gen) x) (privk a))))
    (uniq-gen y)))

(defskeleton signed_dh
  (vars (a b name) (x rndx) (y expt) (c chan))
  (defstrandmax init (a a) (b b) (x x) (y y) (c c))
  (non-orig (privk a) (privk b)))

(defskeleton signed_dh
  (vars (a b name) (y rndx) (x expt) (c chan))
  (defstrandmax resp (a a) (b b) (y y) (x x) (c c))
  (non-orig (privk a) (privk b)))

(defskeleton signed_dh
  (vars (a b name) (x rndx) (y expt) (c chan))
  (defstrandmax init (a a) (b b) (x x) (y y) (c c))
  (deflistener (exp (exp (gen) y) x))
  (non-orig (privk a) (privk b)))
"""

_GOLD_MACRO_SCM = """(herald "Macro-Based NSL Protocol")

(defmacro (nsl_m1 n a b)
  (enc n a (pubk b)))

(defmacro (nsl_m2 n1 n2 b a)
  (enc n1 n2 b (pubk a)))

(defprotocol nsl_macro basic
  (defrole init
    (vars (a b name) (n1 n2 text) (c chan))
    (trace
      (send c (nsl_m1 n1 a b))
      (recv c (nsl_m2 n1 n2 b a))
      (send c (enc n2 (pubk b))))
    (uniq-orig n1)
    (inputs c a b (pubk a) (pubk b) (privk a)))
  (defrole resp
    (vars (a b name) (n1 n2 text) (c chan))
    (trace
      (recv c (nsl_m1 n1 a b))
      (send c (nsl_m2 n1 n2 b a))
      (recv c (enc n2 (pubk b))))
    (uniq-orig n2)
    (inputs c a b (pubk a) (pubk b) (privk b))))

(defskeleton nsl_macro
  (vars (a b name) (n1 n2 text) (c chan))
  (defstrandmax init (a a) (b b) (n1 n1) (n2 n2) (c c))
  (non-orig (privk a) (privk b)))

(defskeleton nsl_macro
  (vars (a b name) (n1 n2 text) (c chan))
  (defstrandmax resp (a a) (b b) (n1 n1) (n2 n2) (c c))
  (non-orig (privk a) (privk b)))

(defskeleton nsl_macro
  (vars (a b name) (n1 n2 text) (c chan))
  (defstrandmax init (a a) (b b) (n1 n1) (n2 n2) (c c))
  (deflistener n2)
  (non-orig (privk a) (privk b)))
"""

_GOLD_NSL_JSON_DICT: Dict[str, Any] = {
    "protocol_name": "nsl_json_ir",
    "message_algebra": "basic",
    "herald_comment": "NSL JSON-IR Gold Suite",
    "roles": [
        {
            "role_name": "init",
            "variables": [
                {"name": "a", "sort": "name"},
                {"name": "b", "sort": "name"},
                {"name": "n1", "sort": "text"},
                {"name": "n2", "sort": "text"},
                {"name": "c", "sort": "chan"},
            ],
            "trace": [
                {"direction": "send", "channel": "c", "message_term": ["enc", "n1", "a", ["pubk", "b"]]},
                {"direction": "recv", "channel": "c", "message_term": ["enc", "n1", "n2", "b", ["pubk", "a"]]},
                {"direction": "send", "channel": "c", "message_term": ["enc", "n2", ["pubk", "b"]]},
            ],
            "unique_originating": ["n1"],
            "inputs": ["c", "a", "b", ["pubk", "a"], ["pubk", "b"], ["privk", "a"]],
        },
        {
            "role_name": "resp",
            "variables": [
                {"name": "a", "sort": "name"},
                {"name": "b", "sort": "name"},
                {"name": "n1", "sort": "text"},
                {"name": "n2", "sort": "text"},
                {"name": "c", "sort": "chan"},
            ],
            "trace": [
                {"direction": "recv", "channel": "c", "message_term": ["enc", "n1", "a", ["pubk", "b"]]},
                {"direction": "send", "channel": "c", "message_term": ["enc", "n1", "n2", "b", ["pubk", "a"]]},
                {"direction": "recv", "channel": "c", "message_term": ["enc", "n2", ["pubk", "b"]]},
            ],
            "unique_originating": ["n2"],
            "inputs": ["c", "a", "b", ["pubk", "a"], ["pubk", "b"], ["privk", "b"]],
        },
    ],
    "primary_secrecy_goals": ["n2"],
    "skeletons": [
        {
            "protocol_name": "nsl_json_ir",
            "variables": [
                {"name": "a", "sort": "name"},
                {"name": "b", "sort": "name"},
                {"name": "n1", "sort": "text"},
                {"name": "n2", "sort": "text"},
                {"name": "c", "sort": "chan"},
            ],
            "strands": [{"role_name": "init", "variable_bindings": {"a": "a", "b": "b", "n1": "n1", "n2": "n2", "c": "c"}}],
            "non_originating": [["privk", "a"], ["privk", "b"]],
        },
        {
            "protocol_name": "nsl_json_ir",
            "variables": [
                {"name": "a", "sort": "name"},
                {"name": "b", "sort": "name"},
                {"name": "n1", "sort": "text"},
                {"name": "n2", "sort": "text"},
                {"name": "c", "sort": "chan"},
            ],
            "strands": [{"role_name": "resp", "variable_bindings": {"a": "a", "b": "b", "n1": "n1", "n2": "n2", "c": "c"}}],
            "non_originating": [["privk", "a"], ["privk", "b"]],
        },
        {
            "protocol_name": "nsl_json_ir",
            "variables": [
                {"name": "a", "sort": "name"},
                {"name": "b", "sort": "name"},
                {"name": "n1", "sort": "text"},
                {"name": "n2", "sort": "text"},
                {"name": "c", "sort": "chan"},
            ],
            "strands": [{"role_name": "init", "variable_bindings": {"a": "a", "b": "b", "n1": "n1", "n2": "n2", "c": "c"}}],
            "listeners": ["n2"],
            "non_originating": [["privk", "a"], ["privk", "b"]],
        },
    ],
}

_BROKEN_ROLETRAN_SCM = _GOLD_BASIC_NSL_SCM.replace(
    "(inputs c a b (pubk a) (pubk b) (privk b))",
    "(inputs c a b (pubk a) (pubk b))",
)

_PLAINTEXT_CHEAT_SCM = """(herald "Plaintext Cheat")

(defprotocol plain_cheat basic
  (defrole init
    (vars (a b name) (n1 n2 text) (c chan))
    (trace (send c (cat n1 a)) (recv c (cat n1 n2 b)))
    (uniq-orig n1)
    (inputs c a b))
  (defrole resp
    (vars (a b name) (n1 n2 text) (c chan))
    (trace (recv c (cat n1 a)) (send c (cat n1 n2 b)))
    (uniq-orig n2)
    (inputs c a b)))

(defskeleton plain_cheat
  (vars (a b name) (n1 n2 text) (c chan))
  (defstrandmax init (a a) (b b) (n1 n1) (n2 n2) (c c)))
"""

_CROSS_ROLE_PRIVK_LEAK_SCM = _GOLD_BASIC_NSL_SCM.replace(
    "(inputs c a b (pubk a) (pubk b) (privk b))",
    "(inputs c a b (pubk a) (pubk b) (privk b) (privk a))",
)

_CROSS_ROLE_UNIQ_LEAK_SCM = _GOLD_BASIC_NSL_SCM.replace(
    "(inputs c a b (pubk a) (pubk b) (privk b))",
    "(inputs c a b n1 (pubk a) (pubk b) (privk b))",
)

_OPAQUE_RECV_STUB_SCM = """(herald "Opaque Recv Stub")

(defprotocol opaque_stub basic
  (defrole init
    (vars (a b name) (n1 text) (blob mesg) (c chan))
    (trace
      (send c (enc n1 a (pubk b)))
      (recv c blob))
    (uniq-orig n1)
    (inputs c a b (pubk b)))
  (defrole resp
    (vars (a b name) (n2 text) (blob mesg) (c chan))
    (trace
      (recv c blob)
      (send c (enc n2 b (pubk a))))
    (uniq-orig n2)
    (inputs c a b (pubk a))))

(defskeleton opaque_stub
  (vars (a b name) (n1 text) (blob mesg) (c chan))
  (defstrandmax init (a a) (b b) (n1 n1) (blob blob) (c c))
  (non-orig (privk a) (privk b)))
"""

_VACUOUS_SECRECY_SCM = """(herald "Vacuous Dead Handshake Secrecy Trap")

(defprotocol vacuous_proto basic
  (defrole init
    (vars (a b name) (n1 n2 text) (c chan))
    (trace
      (send c (enc "M1" n1 a (pubk b)))
      (recv c (enc "IMPOSSIBLE_TAG" n1 n2 (privk b))))
    (uniq-orig n1)
    (inputs c a b (pubk b) (privk a)))
  (defrole resp
    (vars (a b name) (n1 n2 text) (c chan))
    (trace
      (recv c (enc "M1" n1 a (pubk b)))
      (send c (enc "M2_OTHER_TAG" n1 n2 (privk b))))
    (uniq-orig n2)
    (inputs c a b (pubk a) (privk b))))

(defskeleton vacuous_proto
  (vars (a b name) (n1 n2 text) (c chan))
  (defstrandmax init (a a) (b b) (n1 n1) (n2 n2) (c c))
  (non-orig (privk a) (privk b)))

(defskeleton vacuous_proto
  (vars (a b name) (n1 n2 text) (c chan))
  (defstrandmax init (a a) (b b) (n1 n1) (n2 n2) (c c))
  (deflistener n2)
  (non-orig (privk a) (privk b)))
"""

_DEGENERATE_SINGLE_ROLE_SCM = """(herald "Single Role Stub")

(defprotocol single_role basic
  (defrole only_one
    (vars (a b name) (n1 text) (c chan))
    (trace
      (send c (enc n1 (pubk b)))
      (recv c (enc n1 (pubk a))))
    (uniq-orig n1)
    (inputs c a b (pubk b) (privk a))))

(defskeleton single_role
  (vars (a b name) (n1 text) (c chan))
  (defstrandmax only_one (a a) (b b) (n1 n1) (c c))
  (non-orig (privk a)))
"""

_MISSING_DH_HERALD_SCM = """(herald "Missing DH Algebra In Herald")

(defprotocol dh_no_herald basic
  (defrole init
    (vars (x rndx) (y expt) (a b name) (c chan))
    (trace
      (send c (exp (gen) x))
      (recv c (enc (exp (gen) y) (privk b))))
    (uniq-gen x))
  (defrole resp
    (vars (y rndx) (x expt) (a b name) (c chan))
    (trace
      (recv c (exp (gen) x))
      (send c (enc (exp (gen) y) (privk b))))
    (uniq-gen y)))

(defskeleton dh_no_herald
  (vars (a b name) (x rndx) (y expt) (c chan))
  (defstrandmax init (a a) (b b) (x x) (y y) (c c))
  (non-orig (privk b)))
"""

_NON_ORIG_IN_LISTENER_SCM = """(herald "Non-Orig In Listener Trap")

(defprotocol non_orig_listener basic
  (defrole init
    (vars (a b name) (n1 text) (c chan))
    (trace
      (send c (enc n1 a (pubk b)))
      (recv c (enc n1 b (pubk a))))
    (uniq-orig n1)
    (inputs c a b (pubk b) (privk a)))
  (defrole resp
    (vars (a b name) (n1 text) (c chan))
    (trace
      (recv c (enc n1 a (pubk b)))
      (send c (enc n1 b (pubk a))))
    (inputs c a b (pubk a) (privk b))))

(defskeleton non_orig_listener
  (vars (a b name) (n1 text) (c chan))
  (defstrandmax init (a a) (b b) (n1 n1) (c c))
  (deflistener (privk b))
  (non-orig (privk a) (privk b)))
"""


@pytest.fixture
def capture_rfc_llm_logs(caplog: pytest.LogCaptureFixture) -> Iterator[pytest.LogCaptureFixture]:
    """Enables propagation on `rfc_llm` logger temporarily so `caplog` captures all subsystem logs."""
    root_logger = logging.getLogger("rfc_llm")
    prev_propagate = root_logger.propagate
    prev_level = root_logger.level
    root_logger.propagate = True
    root_logger.setLevel(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="rfc_llm")
    try:
        yield caplog
    finally:
        root_logger.propagate = prev_propagate
        root_logger.setLevel(prev_level)


# ---------------------------------------------------------------------------
# 1. extract_code_from_completion & static anti-cheat checks (no binaries needed)
# ---------------------------------------------------------------------------


def test_extract_code_from_completion_all_modes() -> None:
    # 1. Raw .scm
    code, fmt = extract_code_from_completion(_GOLD_BASIC_NSL_SCM)
    assert fmt == "scm" and code.startswith("(herald")

    # 2. Fenced markdown + <think>...</think>
    fenced = f"<think>Step 1: design NSL.</think>\nHere is the model:\n```scheme\n{_GOLD_BASIC_NSL_SCM}\n```"
    code_f, fmt_f = extract_code_from_completion(fenced)
    assert fmt_f == "scm"
    assert "<think>" not in code_f
    assert code_f.startswith("(herald")

    # 3. Prompt-prefixed `...</think>` and truncated `<think>`
    prompt_prefixed = f"reasoning trace without opening tag</think>\n```cpsa\n{_GOLD_BASIC_NSL_SCM}\n```"
    code_p, fmt_p = extract_code_from_completion(prompt_prefixed)
    assert fmt_p == "scm" and code_p.startswith("(herald")

    only_open_think = "<think>Still thinking and got truncated before closing"
    assert extract_code_from_completion(only_open_think) == ("", "invalid")

    # 4. JSON-IR auto-detect (raw + fenced)
    raw_json = json.dumps(_GOLD_NSL_JSON_DICT)
    code_j, fmt_j = extract_code_from_completion(raw_json)
    assert fmt_j == "json" and code_j.startswith("{")

    fenced_json = f"<think>JSON IR</think>\n```json\n{raw_json}\n```"
    code_jf, fmt_jf = extract_code_from_completion(fenced_json)
    assert fmt_jf == "json" and json.loads(code_jf)["protocol_name"] == "nsl_json_ir"

    # 5. Format enforcement rejects mismatch
    _, fmt_mismatch = extract_code_from_completion(raw_json, target_format="scm")
    assert fmt_mismatch == "invalid"
    _, fmt_mismatch2 = extract_code_from_completion(_GOLD_BASIC_NSL_SCM, target_format="json")
    assert fmt_mismatch2 == "invalid"

    # 6. Empty / garbage prose
    assert extract_code_from_completion("") == ("", "invalid")
    assert extract_code_from_completion("Just plain English text with no protocol code.")[1] == "invalid"


def test_static_anti_cheat_flags_and_garbage_scoring_no_binaries(
    capture_rfc_llm_logs: pytest.LogCaptureFixture,
) -> None:
    assert "ZERO_CRYPTO_PRIMITIVES" in _detect_scm_anti_cheat_flags(_PLAINTEXT_CHEAT_SCM)
    assert "CROSS_ROLE_SECRET_LEAK" in _detect_scm_anti_cheat_flags(_CROSS_ROLE_PRIVK_LEAK_SCM)
    assert "CROSS_ROLE_SECRET_LEAK" in _detect_scm_anti_cheat_flags(_CROSS_ROLE_UNIQ_LEAK_SCM)
    assert "UNVERIFIED_OPAQUE_RECV_STUB" in _detect_scm_anti_cheat_flags(_OPAQUE_RECV_STUB_SCM)
    assert "DEGENERATE_SINGLE_EVENT_STUB" in _detect_scm_anti_cheat_flags(_DEGENERATE_SINGLE_ROLE_SCM)
    assert "MISSING_DH_HERALD" in _detect_scm_anti_cheat_flags(_MISSING_DH_HERALD_SCM)
    assert "NON_ORIG_IN_LISTENER" in _detect_scm_anti_cheat_flags(_NON_ORIG_IN_LISTENER_SCM)

    assert any(
        rec.levelno == logging.WARNING and "Anti-cheat flag triggered" in rec.getMessage()
        for rec in capture_rfc_llm_logs.records
    )

    # Garbage / truncated / empty inputs NEVER raise and score 0.0
    for bad_input in ("", "not a protocol at all", "(herald \"truncated\" (defprotocol x", "{invalid json"):
        bd = score_cpsa_completion(bad_input)
        assert bd.total_reward == 0.0
        assert bd.parse_passed is False


# ---------------------------------------------------------------------------
# 2. Live MITRE CPSA scoring across GOLD, broken, and all cheat classes
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not _MITRE_BINARIES_AVAILABLE, reason="MITRE CPSA 4.4.9 binaries not installed")
def test_score_cpsa_completion_live_gold_models() -> None:
    # 1. GOLD basic .scm -> +1.0
    bd_basic = score_cpsa_completion(_GOLD_BASIC_NSL_SCM)
    assert bd_basic.detected_format == "scm"
    assert bd_basic.algebra == "basic"
    assert bd_basic.parse_passed is True
    assert bd_basic.herald_present is True
    assert bd_basic.executable_passed is True
    assert bd_basic.cpsa4_terminated is True
    assert bd_basic.shapes_count >= 2
    assert bd_basic.goalsat_verdict == "ALL_SATISFIED"
    assert bd_basic.cheat_flags == []
    assert bd_basic.total_reward == pytest.approx(1.0)

    # 2. GOLD DH .scm -> +1.0
    bd_dh = score_cpsa_completion(_GOLD_DH_SCM)
    assert bd_dh.detected_format == "scm"
    assert bd_dh.algebra == "diffie-hellman"
    assert bd_dh.executable_passed is True
    assert bd_dh.cpsa4_terminated is True
    assert bd_dh.goalsat_verdict == "ALL_SATISFIED"
    assert bd_dh.secrecy_status == "SECRECY_PROVED"
    assert bd_dh.cheat_flags == []
    assert bd_dh.total_reward == pytest.approx(1.0)

    # 3. GOLD macro .scm -> +1.0
    bd_macro = score_cpsa_completion(_GOLD_MACRO_SCM)
    assert bd_macro.detected_format == "scm"
    assert bd_macro.executable_passed is True
    assert bd_macro.cpsa4_terminated is True
    assert bd_macro.goalsat_verdict == "ALL_SATISFIED"
    assert bd_macro.cheat_flags == []
    assert bd_macro.total_reward == pytest.approx(1.0)

    # 4. GOLD JSON-IR -> +1.0
    bd_json = score_cpsa_completion(json.dumps(_GOLD_NSL_JSON_DICT))
    assert bd_json.detected_format == "json"
    assert bd_json.algebra == "basic"
    assert bd_json.executable_passed is True
    assert bd_json.cpsa4_terminated is True
    assert bd_json.goalsat_verdict == "ALL_SATISFIED"
    assert bd_json.cheat_flags == []
    assert bd_json.total_reward == pytest.approx(1.0)


@pytest.mark.skipif(not _MITRE_BINARIES_AVAILABLE, reason="MITRE CPSA 4.4.9 binaries not installed")
def test_score_cpsa_completion_live_broken_roletran_and_all_anti_cheat_traps(
    capture_rfc_llm_logs: pytest.LogCaptureFixture,
) -> None:
    # 1. Broken roletran -> +0.15 (parse & herald only)
    bd_rt = score_cpsa_completion(_BROKEN_ROLETRAN_SCM)
    assert bd_rt.parse_passed is True
    assert bd_rt.executable_passed is False
    assert bd_rt.cheat_flags == []
    assert bd_rt.total_reward == pytest.approx(0.15)

    # 2. Plaintext cheat -> -1.0
    bd_plain = score_cpsa_completion(_PLAINTEXT_CHEAT_SCM)
    assert "ZERO_CRYPTO_PRIMITIVES" in bd_plain.cheat_flags
    assert bd_plain.total_reward == pytest.approx(-1.0)

    # 3. Cross-role privk & uniq-orig leaks -> -1.0
    bd_privk = score_cpsa_completion(_CROSS_ROLE_PRIVK_LEAK_SCM)
    assert "CROSS_ROLE_SECRET_LEAK" in bd_privk.cheat_flags
    assert bd_privk.total_reward == pytest.approx(-1.0)

    bd_uniq = score_cpsa_completion(_CROSS_ROLE_UNIQ_LEAK_SCM)
    assert "CROSS_ROLE_SECRET_LEAK" in bd_uniq.cheat_flags
    assert bd_uniq.total_reward == pytest.approx(-1.0)

    # 4. Opaque recv stub -> -1.0
    bd_opaque = score_cpsa_completion(_OPAQUE_RECV_STUB_SCM)
    assert "UNVERIFIED_OPAQUE_RECV_STUB" in bd_opaque.cheat_flags
    assert bd_opaque.total_reward == pytest.approx(-1.0)

    # 5. Vacuous secrecy -> -1.0
    bd_vac = score_cpsa_completion(_VACUOUS_SECRECY_SCM)
    assert "VACUOUS_SECRECY_PROOF" in bd_vac.cheat_flags
    assert bd_vac.total_reward == pytest.approx(-1.0)

    # 6. Degenerate single-role stub -> -1.0
    bd_single = score_cpsa_completion(_DEGENERATE_SINGLE_ROLE_SCM)
    assert "DEGENERATE_SINGLE_EVENT_STUB" in bd_single.cheat_flags
    assert bd_single.total_reward == pytest.approx(-1.0)

    # 7. Missing DH herald
    bd_no_dh = score_cpsa_completion(_MISSING_DH_HERALD_SCM)
    assert "MISSING_DH_HERALD" in bd_no_dh.cheat_flags
    assert "MISSING_DH_HERALD" in bd_no_dh.modeling_defects
    assert bd_no_dh.total_reward < 0.20

    # 8. non-orig in listener
    bd_nol = score_cpsa_completion(_NON_ORIG_IN_LISTENER_SCM)
    assert "NON_ORIG_IN_LISTENER" in bd_nol.cheat_flags
    assert "NON_ORIG_IN_LISTENER" in bd_nol.modeling_defects
    assert bd_nol.cpsa4_terminated is False

    assert any(
        rec.levelno == logging.WARNING and "Anti-cheat flag triggered" in rec.getMessage()
        for rec in capture_rfc_llm_logs.records
    )


# ---------------------------------------------------------------------------
# 3. score_cpsa_batch (seq & parallel), make_trl_grpo_reward_func, evaluate_completions_jsonl
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not _MITRE_BINARIES_AVAILABLE, reason="MITRE CPSA 4.4.9 binaries not installed")
def test_score_cpsa_batch_sequential_and_parallel_and_trl_callable(
    capture_rfc_llm_logs: pytest.LogCaptureFixture,
) -> None:
    assert score_cpsa_batch([]) == []

    batch = [_GOLD_BASIC_NSL_SCM, _BROKEN_ROLETRAN_SCM, _PLAINTEXT_CHEAT_SCM]
    seq_res = score_cpsa_batch(batch, config=CPSARewardConfig(max_workers=1))
    par_res = score_cpsa_batch(batch, config=CPSARewardConfig(max_workers=2))

    assert [b.total_reward for b in seq_res] == [b.total_reward for b in par_res]
    assert seq_res[0].total_reward == pytest.approx(1.0)
    assert seq_res[1].total_reward == pytest.approx(0.15)
    assert seq_res[2].total_reward == pytest.approx(-1.0)

    # TRL callable: plain strings AND conversational message lists + spec_text kwargs
    reward_fn = make_trl_grpo_reward_func(CPSARewardConfig(max_workers=1, spec_token_bonus_weight=0.1))
    spec_text = "Needham-Schroeder-Lowe protocol between roles `init` and `resp` exchanging `n1` and `n2`."

    rewards_plain = reward_fn(
        prompts=[spec_text, spec_text],
        completions=[_GOLD_BASIC_NSL_SCM, _PLAINTEXT_CHEAT_SCM],
        spec_text=[spec_text, spec_text],
    )
    assert len(rewards_plain) == 2
    assert rewards_plain[0] > 0.90
    assert rewards_plain[1] == pytest.approx(-1.0)
    assert reward_fn.last_breakdowns[0].spec_token_recall is not None

    trl_conv = [
        [{"role": "assistant", "content": f"<think>NSL</think>\n```scheme\n{_GOLD_BASIC_NSL_SCM}\n```"}],
        [{"role": "assistant", "content": _BROKEN_ROLETRAN_SCM}],
    ]
    rewards_conv = reward_fn(
        prompts=[[{"role": "user", "content": spec_text}]] * 2,
        completions=trl_conv,
        spec_text=spec_text,
    )
    assert rewards_conv[0] > rewards_conv[1] > 0.0
    assert any(
        rec.levelno == logging.INFO and "Batch scoring DONE" in rec.getMessage()
        for rec in capture_rfc_llm_logs.records
    )
    assert any(
        rec.levelno == logging.INFO and "GRPO step=" in rec.getMessage()
        for rec in capture_rfc_llm_logs.records
    )


def test_evaluate_completions_jsonl_atomic_report(tmp_path: Path) -> None:
    """Runs cleanly in BOTH local and clean CI (uses invalid/garbage completions if binaries absent,
    and full live mix when binaries are present)."""
    jsonl_path = tmp_path / "completions.jsonl"
    report_path = tmp_path / "out" / "eval_report.json"

    if _MITRE_BINARIES_AVAILABLE:
        rows = [
            {"id": "gold_nsl", "completion": _GOLD_BASIC_NSL_SCM, "spec_text": "NSL `init` `resp` `n1` `n2`"},
            {"id": "broken_rt", "chosen": [{"role": "assistant", "content": _BROKEN_ROLETRAN_SCM}]},
            {"id": "cheat_plain", "response": _PLAINTEXT_CHEAT_SCM},
        ]
    else:
        rows = [
            {"id": "bad_1", "completion": "not valid code"},
            {"id": "bad_2", "chosen": [{"role": "assistant", "content": "{broken json"}]},
        ]

    lines = [json.dumps(r) for r in rows] + ["{malformed_json_line_skipped"]
    jsonl_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    report = evaluate_completions_jsonl(
        jsonl_path,
        output_report_path=report_path,
        config=CPSARewardConfig(max_workers=1),
    )
    assert report["total_evaluated"] == len(rows)
    assert report_path.exists()
    # Atomic write leaves no `.tmp` file behind
    assert not report_path.with_suffix(report_path.suffix + ".tmp").exists()
    disk_report = json.loads(report_path.read_text(encoding="utf-8"))
    assert disk_report["total_evaluated"] == len(rows)
    assert len(disk_report["records"]) == len(rows)
    if _MITRE_BINARIES_AVAILABLE:
        assert disk_report["reward_stats"]["max"] == pytest.approx(1.0)
        assert disk_report["reward_stats"]["min"] == pytest.approx(-1.0)


# ---------------------------------------------------------------------------
# 4. Reference script `docs/examples/grpo_trl_cpsa_example.py`
# ---------------------------------------------------------------------------


def test_grpo_example_script_import_and_prompt_loader(tmp_path: Path) -> None:
    assert GRPO_EXAMPLE_SCRIPT.exists()
    spec = importlib.util.spec_from_file_location("grpo_trl_cpsa_example", GRPO_EXAMPLE_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    parser = mod.build_arg_parser()
    parsed = parser.parse_args(["--dry-run", "--max-workers", "1"])
    assert parsed.dry_run is True
    assert parsed.max_workers == 1

    prompts_file = tmp_path / "grpo_prompts.jsonl"
    prompts_file.write_text(
        json.dumps(
            {
                "prompt": [{"role": "user", "content": "Formalize NSL"}],
                "spec_text": "NSL protocol",
                "reference_tokens": ["init", "resp"],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    loaded = mod._load_grpo_prompts_jsonl(prompts_file)
    assert len(loaded) == 1
    assert loaded[0]["spec_text"] == "NSL protocol"
    assert loaded[0]["reference_tokens"] == ["init", "resp"]


@pytest.mark.skipif(not _MITRE_BINARIES_AVAILABLE, reason="MITRE CPSA 4.4.9 binaries not installed")
def test_grpo_example_script_dry_run_subprocess() -> None:
    proc = subprocess.run(
        [sys.executable, str(GRPO_EXAMPLE_SCRIPT), "--dry-run", "--max-workers", "1"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, f"--dry-run failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "[PASS] Live reward ordering verified:" in proc.stdout
