"""Global environment, binary paths, stage execution defaults, and provider configuration."""

import logging
import os
import shutil
import warnings
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

import litellm
from dotenv import load_dotenv
from pydantic import BaseModel
from pydantic_settings import BaseSettings

__all__ = [
    "STAGE_DEFAULT_TEMPERATURES",
    "STAGE_DEFAULT_TIMEOUTS",
    "STAGE_SAFE_CLOUD_MAX_TOKENS",
    "StageName",
    "StageLLMConfig",
    "SystemEnvironmentConfig",
    "SYSTEM_CONFIG",
    "resolve_runtime_paths",
    "step_down_reasoning_effort",
    "complete_llm_request",
]

# Suppress third-party LiteLLM verbosity, debug info, and deprecation warnings
litellm.suppress_debug_info = True
litellm.set_verbose = False
litellm.drop_params = True
litellm.request_timeout = 3600
for _logger_name in ("LiteLLM", "litellm", "LiteLLM Proxy", "LiteLLM Router"):
    logging.getLogger(_logger_name).setLevel(logging.ERROR)
warnings.filterwarnings("ignore", category=DeprecationWarning, module=".*litellm.*")
warnings.filterwarnings("ignore", category=UserWarning, module=".*litellm.*")
warnings.filterwarnings("ignore", message=".*temperature.*")

def resolve_runtime_paths(package_dir: Path, cwd: Optional[Path] = None) -> Dict[str, Path]:
    """Resolves runtime paths for both source checkouts and installed wheel (`site-packages`) layouts.

    In a source checkout (`<package_dir>/../..` has `pyproject.toml` and `prompts/`), all paths anchor
    at the repository root. In a non-editable wheel install, writable runtime paths (`logs`, `output`,
    `.env`, etc.) anchor at `cwd`, while read-only assets (`prompts/`, `cpsa_kb/`) resolve to local
    `cwd` overrides when present or fall back to `<package_dir>/_bundled_data/`.
    """
    resolved_pkg_dir = Path(package_dir).resolve()
    candidate_repo_root = resolved_pkg_dir.parent.parent
    is_source_checkout = (
        (candidate_repo_root / "pyproject.toml").is_file()
        and (candidate_repo_root / "prompts").is_dir()
    )

    if is_source_checkout:
        project_root = candidate_repo_root
        prompts_dir = project_root / "prompts"
        cpsa_kb_dir = project_root / "refrences" / "cpsa_kb"
    else:
        work_dir = (Path(cwd) if cwd is not None else Path.cwd()).resolve()
        bundled_data = resolved_pkg_dir / "_bundled_data"
        project_root = work_dir
        local_prompts = work_dir / "prompts"
        local_cpsa_kb = work_dir / "refrences" / "cpsa_kb"
        prompts_dir = local_prompts if local_prompts.is_dir() else (bundled_data / "prompts")
        cpsa_kb_dir = local_cpsa_kb if local_cpsa_kb.is_dir() else (bundled_data / "cpsa_kb")

    return {
        "project_root": project_root,
        "prompts_dir": prompts_dir,
        "cpsa_kb_dir": cpsa_kb_dir,
        "logs_dir": project_root / "logs",
        "default_output_dir": project_root / "output",
        "rfcs_dir": project_root / "refrences" / "all_RFCs",
        "chunks_dir": project_root / "refrences" / "legacy_rag_archive" / "chunks",
        "env_path": project_root / ".env",
    }


_RUNTIME_PATHS = resolve_runtime_paths(Path(__file__).resolve().parent)
_PROJECT_ROOT = _RUNTIME_PATHS["project_root"]
_ENV_PATH = _RUNTIME_PATHS["env_path"]
if _ENV_PATH.exists():
    load_dotenv(_ENV_PATH)

StageName = Literal["router", "distill", "extract", "query", "repair", "think", "split"]

# Proven per-stage HTTP timeout defaults (seconds) — users never need to pass these manually
STAGE_DEFAULT_TIMEOUTS: Dict[str, int] = {
    "router": 900,
    "distill": 1800,
    "extract": 3600,
    "query": 900,
    "repair": 3600,
    "think": 3600,
    "split": 600,
}

# Per-stage default sampling temperatures (None = provider/model default)
STAGE_DEFAULT_TEMPERATURES: Dict[str, Optional[float]] = {
    "router": None,
    "distill": 0.0,
    "extract": None,
    "query": 0.0,
    "repair": None,
    "think": 0.2,
    "split": 0.0,
}

# Safe cloud output-token caps applied at request time when max_tokens is omitted, preventing
# uncapped reasoning models (e.g., 943k output ceilings) from hitting proxy stream timeouts.
STAGE_SAFE_CLOUD_MAX_TOKENS: Dict[str, int] = {
    "extract": 65536,
    "repair": 32768,
    "distill": 16384,
}

_EFFORT_LADDER: Dict[str, Optional[str]] = {
    "max": "xhigh",
    "xhigh": "high",
    "high": "medium",
    "medium": "low",
    "low": None,
}


def step_down_reasoning_effort(current: Optional[str]) -> Optional[str]:
    """Steps a reasoning effort string down one notch (max->xhigh->high->medium->low->None)."""
    if not current or not str(current).strip():
        return None
    norm = str(current).strip().lower()
    return _EFFORT_LADDER.get(norm, "low" if norm != "low" else None)

# Safe fallback only for direct Anthropic API calls when litellm cannot resolve a model's output cap
_ANTHROPIC_FALLBACK_MAX_TOKENS = 8192


class StageLLMConfig(BaseModel):
    """Resolved execution parameters for a single LLM stage."""

    stage: str
    model: str
    max_tokens: Optional[int] = None
    timeout: int = 3600
    temperature: Optional[float] = None
    reasoning_effort: Optional[str] = None


def _resolve_anthropic_default_max_tokens(model_name: str) -> int:
    """Resolves a model's output limit for direct Anthropic calls (Anthropic requires max_tokens)."""
    try:
        info = litellm.get_model_info(model_name)
        cap = info.get("max_output_tokens") or info.get("max_tokens")
        if cap and int(cap) > 0:
            return int(cap)
    except Exception:
        pass
    try:
        cap = litellm.get_max_tokens(model_name)
        if cap and int(cap) > 0:
            return int(cap)
    except Exception:
        pass
    return _ANTHROPIC_FALLBACK_MAX_TOKENS


_logger = logging.getLogger("rfc_llm.system_config")

_MITRE_BINARY_ATTR_MAP: Dict[str, str] = {
    "cpsa4": "CPSA4_BIN",
    "cpsa4json": "CPSA4JSON_BIN",
    "cpsa4roletran": "CPSA4ROLETRAN_BIN",
    "cpsa4init": "CPSA4INIT_BIN",
    "cpsa4shapes": "CPSA4SHAPES_BIN",
    "cpsa4graph": "CPSA4GRAPH_BIN",
    "cpsa4pp": "CPSA4PP_BIN",
    "cpsa4diff": "CPSA4DIFF_BIN",
    "cpsa4sas": "CPSA4SAS_BIN",
    "cpsa4prot": "CPSA4PROT_BIN",
    "cpsa4goalsat": "CPSA4GOALSAT_BIN",
}


def _default_mitre_bin(name: str) -> Path:
    """Returns default `~/.cabal/bin/<name>`, falling back to `shutil.which(name)` if present on PATH."""
    cabal_candidate = Path.home() / ".cabal" / "bin" / name
    if cabal_candidate.exists() and os.access(cabal_candidate, os.X_OK):
        return cabal_candidate
    found_on_path = shutil.which(name)
    if found_on_path:
        return Path(found_on_path)
    return cabal_candidate


class SystemEnvironmentConfig(BaseSettings):
    """Global system file paths, external tool binaries, API credentials, and endpoints."""

    # Project Directories
    PROJECT_ROOT: Path = _RUNTIME_PATHS["project_root"]
    PROMPTS_DIR: Path = _RUNTIME_PATHS["prompts_dir"]
    RFCS_DIR: Path = _RUNTIME_PATHS["rfcs_dir"]
    CPSA_KB_DIR: Path = _RUNTIME_PATHS["cpsa_kb_dir"]
    CHUNKS_DIR: Path = _RUNTIME_PATHS["chunks_dir"]
    LOGS_DIR: Path = _RUNTIME_PATHS["logs_dir"]
    DEFAULT_OUTPUT_DIR: Path = _RUNTIME_PATHS["default_output_dir"]

    # MITRE CPSA 4.4.9 Binary Paths
    CABAL_BIN_DIR: Path = Path.home() / ".cabal" / "bin"
    CPSA4_BIN: Path = CABAL_BIN_DIR / "cpsa4"
    CPSA4JSON_BIN: Path = CABAL_BIN_DIR / "cpsa4json"
    CPSA4ROLETRAN_BIN: Path = CABAL_BIN_DIR / "cpsa4roletran"
    CPSA4INIT_BIN: Path = CABAL_BIN_DIR / "cpsa4init"
    CPSA4SHAPES_BIN: Path = CABAL_BIN_DIR / "cpsa4shapes"
    CPSA4GRAPH_BIN: Path = CABAL_BIN_DIR / "cpsa4graph"
    CPSA4PP_BIN: Path = _default_mitre_bin("cpsa4pp")
    CPSA4DIFF_BIN: Path = _default_mitre_bin("cpsa4diff")
    CPSA4PROT_BIN: Path = _default_mitre_bin("cpsa4prot")
    CPSA4SAS_BIN: Path = _default_mitre_bin("cpsa4sas")
    CPSA4GOALSAT_BIN: Path = _default_mitre_bin("cpsa4goalsat")

    # Optional global fallback model slug (from .env or shell environment)
    RFC_LLM_MODEL: Optional[str] = os.getenv("RFC_LLM_MODEL")

    # API Keys & Base Endpoints (Loaded from .env)
    GEMINI_API_KEY: Optional[str] = os.getenv("GEMINI_API_KEY")
    OPENAI_API_KEY: Optional[str] = os.getenv("OPENAI_API_KEY")
    ANTHROPIC_API_KEY: Optional[str] = os.getenv("ANTHROPIC_API_KEY")
    NOUS_API_KEY: Optional[str] = os.getenv("NOUS_API_KEY")
    NOUS_API_BASE: str = os.getenv("NOUS_API_BASE", "https://inference-api.nousresearch.com/v1")
    OLLAMA_API_BASE: str = os.getenv("OLLAMA_API_BASE", "http://localhost:11434")
    STRATA_API_BASE: str = os.getenv("STRATA_API_BASE", "http://localhost:11435/v1")
    STRATA_API_KEY: str = os.getenv("STRATA_API_KEY", "local-strata")

    # Compiler & Harness Execution Limits
    LLM_TIMEOUT_SECONDS: int = 3600
    CPSA_TIMEOUT_SECONDS: int = 15
    ROLETRAN_TIMEOUT_SECONDS: int = 15
    MAX_REPAIR_ATTEMPTS: int = 10

    model_config = {"env_file": str(_ENV_PATH), "extra": "ignore"}

    def verify_cpsa_toolchain(self) -> List[str]:
        """Verifies that required MITRE CPSA 4.4.9 binaries exist on disk or PATH.
        Returns a list of missing binary names (empty list if all are present).
        """
        required_bins = [
            ("cpsa4", self.CPSA4_BIN),
            ("cpsa4json", self.CPSA4JSON_BIN),
            ("cpsa4roletran", self.CPSA4ROLETRAN_BIN),
            ("cpsa4shapes", self.CPSA4SHAPES_BIN),
            ("cpsa4graph", self.CPSA4GRAPH_BIN),
        ]
        missing: List[str] = []
        for bin_name, bin_path in required_bins:
            if bin_path.exists() and os.access(bin_path, os.X_OK):
                continue
            found_on_path = shutil.which(bin_name)
            if found_on_path:
                continue
            missing.append(f"{bin_name} (expected at {bin_path})")
        return missing

    def resolve_mitre_binary(self, name: str) -> Optional[Path]:
        """Resolves a MITRE CPSA binary by checking:
        1. Configured `Path` attribute on `SystemEnvironmentConfig`
        2. `shutil.which(name)` on `PATH`
        3. `Path.home() / ".cabal" / "bin" / name`
        """
        bin_name = (name or "").strip()
        if not bin_name:
            _logger.debug("resolve_mitre_binary called with empty binary name")
            return None

        attr_name = _MITRE_BINARY_ATTR_MAP.get(bin_name) or _MITRE_BINARY_ATTR_MAP.get(bin_name.lower())
        if attr_name is None and bin_name.endswith("_BIN") and hasattr(self, bin_name):
            attr_name = bin_name
            bin_name = bin_name[:-4].lower()

        configured_path: Optional[Path] = None
        if attr_name and hasattr(self, attr_name):
            raw_cfg = getattr(self, attr_name)
            if raw_cfg is not None:
                configured_path = Path(raw_cfg)
                if configured_path.is_file() and os.access(configured_path, os.X_OK):
                    _logger.debug(
                        "Resolved MITRE binary '%s' from SystemEnvironmentConfig.%s: %s",
                        bin_name,
                        attr_name,
                        configured_path,
                    )
                    return configured_path
                _logger.debug(
                    "Configured MITRE binary '%s' at %s is missing or non-executable; checking PATH",
                    bin_name,
                    configured_path,
                )

        found_on_path = shutil.which(bin_name)
        if found_on_path:
            resolved_path = Path(found_on_path)
            _logger.debug("Resolved MITRE binary '%s' from PATH: %s", bin_name, resolved_path)
            return resolved_path

        cabal_fallback = Path.home() / ".cabal" / "bin" / bin_name
        if cabal_fallback.is_file() and os.access(cabal_fallback, os.X_OK):
            _logger.debug("Resolved MITRE binary '%s' from cabal fallback: %s", bin_name, cabal_fallback)
            return cabal_fallback

        _logger.debug(
            "MITRE binary '%s' not found (configured=%s, PATH=None, cabal_fallback=%s)",
            bin_name,
            configured_path,
            cabal_fallback,
        )
        return None

    def verify_extended_cpsa_toolchain(self) -> List[str]:
        """Verifies extended MITRE CPSA 4.4.9 utility binaries (`cpsa4pp`, `cpsa4diff`,
        `cpsa4sas`, `cpsa4prot`, `cpsa4goalsat`). Returns missing binary descriptions.
        """
        extended_bins = [
            ("cpsa4pp", self.CPSA4PP_BIN),
            ("cpsa4diff", self.CPSA4DIFF_BIN),
            ("cpsa4sas", self.CPSA4SAS_BIN),
            ("cpsa4prot", self.CPSA4PROT_BIN),
            ("cpsa4goalsat", self.CPSA4GOALSAT_BIN),
        ]
        missing: List[str] = []
        for bin_name, bin_path in extended_bins:
            if self.resolve_mitre_binary(bin_name) is not None:
                continue
            missing.append(f"{bin_name} (expected at {bin_path})")
        return missing

    def resolve_model(
        self,
        stage: str,
        *,
        stage_model: Optional[str] = None,
        global_model: Optional[str] = None,
    ) -> str:
        """Resolves a stage model from explicit stage flag -> global `--model` -> `RFC_LLM_MODEL` env var."""
        env_model = os.getenv("RFC_LLM_MODEL") or self.RFC_LLM_MODEL
        for cand in (stage_model, global_model, env_model):
            if cand and str(cand).strip():
                return str(cand).strip()
        flag_hint = f"--{stage}-model" if stage in ("router", "distill", "extract", "query", "repair") else "--model"
        raise ValueError(
            f"No LLM model configured for stage '{stage}'. "
            f"Pass --model / {flag_hint} on the CLI or set RFC_LLM_MODEL in .env."
        )

    def resolve_stage_llm_config(
        self,
        stage: str,
        *,
        model: Optional[str] = None,
        global_model: Optional[str] = None,
        max_tokens: Optional[int] = None,
        global_max_tokens: Optional[int] = None,
        timeout: Optional[int] = None,
        global_timeout: Optional[int] = None,
        temperature: Optional[float] = None,
        reasoning_effort: Optional[str] = None,
        global_reasoning_effort: Optional[str] = None,
    ) -> StageLLMConfig:
        """Resolves model, max_tokens (None = model default), timeout, temperature, and reasoning_effort for a stage."""
        resolved_model = self.resolve_model(stage, stage_model=model, global_model=global_model)
        if max_tokens is not None and max_tokens > 0:
            resolved_max_tokens: Optional[int] = int(max_tokens)
        elif global_max_tokens is not None and global_max_tokens > 0:
            resolved_max_tokens = int(global_max_tokens)
        else:
            resolved_max_tokens = None

        if timeout is not None and timeout > 0:
            resolved_timeout = int(timeout)
        elif global_timeout is not None and global_timeout > 0:
            resolved_timeout = int(global_timeout)
        else:
            resolved_timeout = int(STAGE_DEFAULT_TIMEOUTS.get(stage, self.LLM_TIMEOUT_SECONDS))

        resolved_temp = (
            float(temperature)
            if temperature is not None
            else STAGE_DEFAULT_TEMPERATURES.get(stage)
        )
        raw_effort = reasoning_effort if (reasoning_effort and str(reasoning_effort).strip()) else global_reasoning_effort
        resolved_effort = str(raw_effort).strip().lower() if (raw_effort and str(raw_effort).strip()) else None
        return StageLLMConfig(
            stage=stage,
            model=resolved_model,
            max_tokens=resolved_max_tokens,
            timeout=resolved_timeout,
            temperature=resolved_temp,
            reasoning_effort=resolved_effort,
        )

    def get_llm_kwargs(
        self,
        model_name: str,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        json_mode: bool = False,
        reasoning_effort: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Returns provider-specific arguments (API keys, base URLs, sampling) for LiteLLM.

        When `max_tokens` is None, omits `max_tokens` so each provider uses the model's native
        default output limit automatically. Only direct `anthropic/` calls receive an automatic
        `max_tokens` lookup because Anthropic's Messages API requires an explicit integer.
        """
        kwargs: Dict[str, Any] = {"model": model_name}
        if max_tokens is not None and int(max_tokens) > 0:
            kwargs["max_tokens"] = int(max_tokens)
        elif model_name.startswith("anthropic/"):
            kwargs["max_tokens"] = _resolve_anthropic_default_max_tokens(model_name)

        if temperature is not None:
            kwargs["temperature"] = float(temperature)

        if reasoning_effort and str(reasoning_effort).strip():
            kwargs["reasoning_effort"] = str(reasoning_effort).strip().lower()

        is_local_provider = model_name.startswith("strata/") or model_name.startswith("ollama/")
        if json_mode and not is_local_provider:
            kwargs["response_format"] = {"type": "json_object"}
        if model_name.startswith("nous/") or model_name.startswith("nousresearch/"):
            target_model = model_name.split("/", 1)[1]
            kwargs["model"] = f"openai/{target_model}"
            kwargs["api_base"] = self.NOUS_API_BASE
            if self.NOUS_API_KEY:
                kwargs["api_key"] = self.NOUS_API_KEY
        elif model_name.startswith("strata/"):
            kwargs["model"] = f"openai/{model_name}"
            kwargs["api_base"] = self.STRATA_API_BASE
            kwargs["api_key"] = self.STRATA_API_KEY
        elif model_name.startswith("ollama/"):
            ollama_base = os.getenv("OLLAMA_API_BASE") or os.getenv("OLLAMA_HOST") or self.OLLAMA_API_BASE
            if ollama_base and not ollama_base.startswith("http"):
                ollama_base = f"http://{ollama_base}"
            kwargs["api_base"] = ollama_base.rstrip("/")
        elif model_name.startswith("gemini/"):
            if self.GEMINI_API_KEY:
                kwargs["api_key"] = self.GEMINI_API_KEY
        elif model_name.startswith("openai/"):
            if self.OPENAI_API_KEY:
                kwargs["api_key"] = self.OPENAI_API_KEY
        elif model_name.startswith("anthropic/"):
            if self.ANTHROPIC_API_KEY:
                kwargs["api_key"] = self.ANTHROPIC_API_KEY

        return kwargs


# Global singleton instance
SYSTEM_CONFIG = SystemEnvironmentConfig()


def complete_llm_request(
    llm_kwargs: Dict[str, Any],
    *,
    messages: List[Dict[str, Any]],
    timeout: int,
    num_retries: int = 0,
    completion_fn: Any = None,
    stage: Optional[str] = None,
    prefer_stream: bool = False,
) -> Any:
    """Executes `litellm.completion` with cost-budget enforcement, safe cloud max_tokens caps,
    and automatic SSE streaming for cloud long-running stages (`extract`, `repair`, `distill`)
    or explicit `reasoning_effort` calls so proxies do not drop idle TTFB connections.
    """
    from rfc_llm.cost_tracker import GLOBAL_COST_TRACKER

    GLOBAL_COST_TRACKER.check_budget_or_raise()

    call_kwargs = dict(llm_kwargs)
    model_str = str(call_kwargs.get("model") or "")
    api_base = str(call_kwargs.get("api_base") or "")
    is_local = (
        model_str.startswith(("ollama/", "strata/", "openai/strata/"))
        or "localhost" in api_base
        or "127.0.0.1" in api_base
        or ":11434" in api_base
        or ":11435" in api_base
    )

    if not is_local and "max_tokens" not in call_kwargs and stage in STAGE_SAFE_CLOUD_MAX_TOKENS:
        call_kwargs["max_tokens"] = STAGE_SAFE_CLOUD_MAX_TOKENS[stage]

    use_stream = (not is_local) and (
        bool(call_kwargs.get("reasoning_effort"))
        or prefer_stream
        or stage in ("extract", "repair", "distill")
    )
    if use_stream:
        call_kwargs["stream"] = True
        call_kwargs["stream_options"] = {"include_usage": True}

    fn = completion_fn or litellm.completion
    resp = fn(
        **call_kwargs,
        messages=messages,
        timeout=timeout,
        num_retries=num_retries,
    )
    if use_stream and not hasattr(resp, "choices"):
        chunks = list(resp)
        return litellm.stream_chunk_builder(chunks)
    return resp
