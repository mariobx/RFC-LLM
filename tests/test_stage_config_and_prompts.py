"""Unit tests for pure-Markdown prompts, stage LLM config resolution, automatic max_tokens, and repo hygiene."""

import ast
import json
import os
import re
from pathlib import Path
from typing import List

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    import tomli as tomllib  # type: ignore[no-redef]

import pytest
from pydantic import BaseModel, Field

import rfc_llm.prompt_loader as prompt_loader
import rfc_llm.rag_retriever_client as rag_retriever_client
import rfc_llm.system_config as system_config_module
from rfc_llm.prompt_loader import (
    ALL_PROMPT_FILES,
    PROMPT_APPLICABILITY_GATE,
    PROMPT_BOOK_SPLITTER,
    PROMPT_COMPILER_REPAIR,
    PROMPT_PROTOCOL_EXTRACTION,
    PROMPT_RAG_QUERY_FORMULATION,
    PROMPT_RFC_STYLE_DISTILLER,
    PROMPT_SCHEMA_SELF_CORRECTION,
    PROMPT_SECTION_ROUTER,
    PROMPT_THINK_SYNTHESIZER,
    PROMPT_THINK_SYNTHESIZER_JSON,
    _unwrap_schema_envelope,
    build_schema_system_prompt,
    load_prompt,
    parse_llm_json,
)
from rfc_llm.system_config import (
    STAGE_DEFAULT_TEMPERATURES,
    STAGE_DEFAULT_TIMEOUTS,
    SYSTEM_CONFIG,
    StageLLMConfig,
    SystemEnvironmentConfig,
    resolve_runtime_paths,
)

REPO_ROOT = SYSTEM_CONFIG.PROJECT_ROOT
EXPECTED_STAGES = ("router", "distill", "extract", "query", "repair", "think", "split")


class _SampleSchema(BaseModel):
    """Minimal deterministic Pydantic model for schema system-prompt tests."""

    protocol_name: str = Field(description="Protocol identifier")
    flight_count: int = Field(default=2, description="Number of message flights")
    tags: List[str] = Field(default_factory=list)


def _isolated_config(
    monkeypatch: pytest.MonkeyPatch,
    **overrides,
) -> SystemEnvironmentConfig:
    """Builds a hermetic SystemEnvironmentConfig isolated from host .env and shell variables."""
    for env_var in (
        "RFC_LLM_MODEL",
        "GEMINI_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "NOUS_API_KEY",
        "OLLAMA_API_BASE",
        "OLLAMA_HOST",
    ):
        monkeypatch.delenv(env_var, raising=False)

    defaults = {
        "RFC_LLM_MODEL": None,
        "GEMINI_API_KEY": None,
        "OPENAI_API_KEY": None,
        "ANTHROPIC_API_KEY": None,
        "NOUS_API_KEY": None,
        "NOUS_API_BASE": "https://inference-api.nousresearch.com/v1",
        "OLLAMA_API_BASE": "http://localhost:11434",
        "STRATA_API_BASE": "http://localhost:11435/v1",
        "STRATA_API_KEY": "local-strata",
    }
    defaults.update(overrides)
    return SystemEnvironmentConfig(_env_file=None, **defaults)


# =============================================================================
# 1. Pure-Markdown Prompts (All 10 prompts/0*.md)
# =============================================================================


def test_all_prompt_constants_and_numbered_files_match():
    """ALL_PROMPT_FILES contains all 10 numbered prompts and matches prompts/0*.md on disk."""
    expected_files = (
        PROMPT_BOOK_SPLITTER,
        PROMPT_APPLICABILITY_GATE,
        PROMPT_SECTION_ROUTER,
        PROMPT_PROTOCOL_EXTRACTION,
        PROMPT_SCHEMA_SELF_CORRECTION,
        PROMPT_RAG_QUERY_FORMULATION,
        PROMPT_COMPILER_REPAIR,
        PROMPT_THINK_SYNTHESIZER,
        PROMPT_RFC_STYLE_DISTILLER,
        PROMPT_THINK_SYNTHESIZER_JSON,
    )
    assert len(ALL_PROMPT_FILES) == 10
    assert ALL_PROMPT_FILES == expected_files

    disk_numbered = sorted(p.name for p in SYSTEM_CONFIG.PROMPTS_DIR.glob("0*.md"))
    assert disk_numbered == sorted(ALL_PROMPT_FILES)


@pytest.mark.parametrize("prompt_filename", ALL_PROMPT_FILES)
def test_prompt_exists_loads_non_empty_and_has_no_yaml_frontmatter(prompt_filename: str):
    """Every prompts/0*.md file exists, loads non-empty prose, and contains zero YAML frontmatter."""
    prompt_path = SYSTEM_CONFIG.PROMPTS_DIR / prompt_filename
    assert prompt_path.is_file(), f"Missing prompt file: {prompt_path}"

    raw_text = prompt_path.read_text(encoding="utf-8").lstrip("\ufeff")
    stripped = raw_text.strip()
    assert len(stripped) > 50

    # Must not start with YAML frontmatter delimiters or contain a top YAML frontmatter block
    assert not stripped.startswith("---"), f"{prompt_filename} starts with YAML frontmatter delimiter"
    assert not re.match(r"^\s*---\s*\n.*?\n---", raw_text, re.DOTALL), (
        f"{prompt_filename} contains a YAML frontmatter block"
    )

    top_lines = stripped.splitlines()[:10]
    yaml_key_re = re.compile(r"^\s*(model|max_tokens|timeout|temperature)\s*:", re.IGNORECASE)
    for line in top_lines:
        assert not yaml_key_re.match(line), (
            f"{prompt_filename} contains frontmatter key in header: {line!r}"
        )

    loaded = load_prompt(prompt_filename)
    assert loaded == stripped
    assert not loaded.startswith("---")


def test_prompt_loader_public_api_and_no_yaml_dependency():
    """prompt_loader exposes pure-Markdown symbols, drops removed YAML APIs, and never imports yaml."""
    required_symbols = {
        "ALL_PROMPT_FILES",
        "PROMPT_BOOK_SPLITTER",
        "PROMPT_APPLICABILITY_GATE",
        "PROMPT_SECTION_ROUTER",
        "PROMPT_PROTOCOL_EXTRACTION",
        "PROMPT_SCHEMA_SELF_CORRECTION",
        "PROMPT_RAG_QUERY_FORMULATION",
        "PROMPT_COMPILER_REPAIR",
        "PROMPT_THINK_SYNTHESIZER",
        "PROMPT_RFC_STYLE_DISTILLER",
        "PROMPT_THINK_SYNTHESIZER_JSON",
        "load_prompt",
        "build_schema_system_prompt",
        "parse_llm_json",
        "_unwrap_schema_envelope",
    }
    for sym in required_symbols:
        assert hasattr(prompt_loader, sym), f"prompt_loader missing symbol {sym}"
    assert required_symbols.issubset(set(prompt_loader.__all__))

    for removed_sym in ("load_prompt_spec", "resolve_prompt_model", "PromptSpec"):
        assert not hasattr(prompt_loader, removed_sym), f"Removed symbol still exposed: {removed_sym}"
        assert removed_sym not in prompt_loader.__all__

    # Verify prompt_loader.py does not import yaml anywhere
    assert not hasattr(prompt_loader, "yaml")
    source_path = Path(prompt_loader.__file__)
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    imported_modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_modules.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.add(node.module.split(".")[0])
    assert "yaml" not in imported_modules


def test_load_prompt_hot_reload_fallbacks_and_missing_unknown(tmp_path: Path):
    """load_prompt hot-reloads edits, falls back when empty/missing for known prompts, and raises for unknown."""
    target = tmp_path / PROMPT_APPLICABILITY_GATE
    target.write_text("First version prompt text.", encoding="utf-8")
    assert load_prompt(PROMPT_APPLICABILITY_GATE, prompts_dir=tmp_path) == "First version prompt text."

    target.write_text("\ufeffUpdated prompt text.\n", encoding="utf-8")
    assert load_prompt(PROMPT_APPLICABILITY_GATE, prompts_dir=tmp_path) == "Updated prompt text."

    # Empty file falls back to built-in prompt body
    target.write_text("   \n\t  ", encoding="utf-8")
    fallback_body = load_prompt(PROMPT_APPLICABILITY_GATE, prompts_dir=tmp_path)
    assert "MITRE CPSA 4.4.9" in fallback_body

    # Missing known file falls back cleanly
    empty_dir = tmp_path / "empty_prompts"
    empty_dir.mkdir()
    assert "MITRE CPSA 4.4.9" in load_prompt(PROMPT_PROTOCOL_EXTRACTION, prompts_dir=empty_dir)

    # Unknown missing file raises FileNotFoundError
    with pytest.raises(FileNotFoundError, match="99_nonexistent_prompt.md"):
        load_prompt("99_nonexistent_prompt.md", prompts_dir=empty_dir)


def test_parse_llm_json_handles_raw_fenced_think_envelopes_and_invalid_inputs(
    monkeypatch: pytest.MonkeyPatch,
):
    """parse_llm_json handles raw JSON, fenced JSON, <think> blocks, schema envelopes, and broken inputs."""
    # Raw JSON
    assert parse_llm_json('{"protocol_name": "TLS", "flight_count": 4}') == {
        "protocol_name": "TLS",
        "flight_count": 4,
    }

    # Fenced JSON (lowercase, uppercase, bare fence)
    assert parse_llm_json('```json\n{"ok": true, "n": 3}\n```') == {"ok": True, "n": 3}
    assert parse_llm_json('```JSON\n{"ok": false}\n```') == {"ok": False}
    assert parse_llm_json('```\n{"bare": "fence"}\n```') == {"bare": "fence"}

    # <think> reasoning prefix stripping (closed, case-insensitive, orphan closing tag, unclosed tag)
    assert parse_llm_json('<think>Internal reasoning {"ignore": 1}</think>\n{"real": 2}') == {"real": 2}
    assert parse_llm_json('<THINK>reasoning</THINK>```json\n{"real": 3}\n```') == {"real": 3}
    assert parse_llm_json('stray thoughts</think> {"after": "close"}') == {"after": "close"}
    assert parse_llm_json('<think>unclosed reasoning {"recovered": true}') == {"recovered": True}

    # Repairable malformed JSON (trailing comma)
    assert parse_llm_json('{"a": 1, "b": 2,}') == {"a": 1, "b": 2}

    # Schema envelope inside fenced JSON is automatically unwrapped
    envelope_raw = (
        '```json\n'
        '{"type": "object", "title": "Gate", "properties": {'
        '"is_cryptographic_protocol": {"type": "boolean", "value": true}, '
        '"protocol_name": {"type": "string", "default": "IKEv2"}'
        '}}\n```'
    )
    assert parse_llm_json(envelope_raw) == {
        "is_cryptographic_protocol": True,
        "protocol_name": "IKEv2",
    }

    # Empty / None / whitespace inputs return {}
    assert parse_llm_json(None) == {}
    assert parse_llm_json("") == {}
    assert parse_llm_json("   \n\t  ") == {}

    # Completely invalid non-JSON text never crashes; if json_repair raises and there is no '{', returns {}
    result_invalid = parse_llm_json("not valid json at all")
    assert not isinstance(result_invalid, dict) or result_invalid == {}

    import json_repair

    def _boom(_text: str):
        raise ValueError("simulated repair failure")

    monkeypatch.setattr(json_repair, "loads", _boom)
    assert parse_llm_json("not valid json without braces") == {}


def test_unwrap_schema_envelope_behavior():
    """_unwrap_schema_envelope unwraps 1-item lists and schema envelopes while leaving real payloads intact."""
    # Single-element list wrapper
    assert _unwrap_schema_envelope([{"a": 1}]) == {"a": 1}
    # Multi-element list stays untouched
    assert _unwrap_schema_envelope([{"a": 1}, {"b": 2}]) == [{"a": 1}, {"b": 2}]

    # Schema envelope with value / default / const / raw scalar / descriptor-only fields
    envelope = {
        "title": "Sample",
        "type": "object",
        "properties": {
            "from_value": {"type": "string", "value": "val1"},
            "from_default": {"type": "integer", "default": 42},
            "from_const": {"type": "boolean", "const": True},
            "direct_scalar": "raw_value",
            "descriptor_only": {"type": "string", "description": "no value"},
        },
    }
    assert _unwrap_schema_envelope(envelope) == {
        "from_value": "val1",
        "from_default": 42,
        "from_const": True,
        "direct_scalar": "raw_value",
        "descriptor_only": {"type": "string", "description": "no value"},
    }

    # Domain objects containing sentinel keys must NOT be unwrapped even if they contain 'properties' and 'title'
    real_payload = {
        "protocol_name": "CustomProto",
        "title": "Custom",
        "properties": {"foo": "bar"},
    }
    assert _unwrap_schema_envelope(real_payload) == real_payload

    # Plain dict without schema metadata stays untouched
    plain = {"properties": {"x": 1}}
    assert _unwrap_schema_envelope(plain) == plain


def test_build_schema_system_prompt_is_deterministic_and_embeds_schema(tmp_path: Path):
    """build_schema_system_prompt deterministically combines base prompt prose and Pydantic JSON schema."""
    first = build_schema_system_prompt(PROMPT_APPLICABILITY_GATE, _SampleSchema)
    second = build_schema_system_prompt(PROMPT_APPLICABILITY_GATE, _SampleSchema)
    assert first == second

    base_prompt = load_prompt(PROMPT_APPLICABILITY_GATE)
    expected_schema_json = json.dumps(_SampleSchema.model_json_schema(), indent=2)
    assert first.startswith(base_prompt)
    assert "Return a populated JSON instance object" in first
    assert "Do NOT return the JSON Schema definition itself" in first
    assert expected_schema_json in first

    # Also supports custom prompts_dir
    (tmp_path / PROMPT_SECTION_ROUTER).write_text("Custom router instructions.", encoding="utf-8")
    custom_prompt = build_schema_system_prompt(PROMPT_SECTION_ROUTER, _SampleSchema, prompts_dir=tmp_path)
    assert custom_prompt.startswith("Custom router instructions.\n\n")
    assert expected_schema_json in custom_prompt


# =============================================================================
# 2. Model & Stage LLM Config Resolution (system_config.py)
# =============================================================================


def test_resolve_model_precedence(monkeypatch: pytest.MonkeyPatch):
    """resolve_model follows strict precedence: stage override > global --model > RFC_LLM_MODEL env var."""
    cfg = _isolated_config(monkeypatch)
    monkeypatch.setenv("RFC_LLM_MODEL", "gemini/gemini-2.5-pro")

    # 1. Stage override beats global and env var (and strips whitespace)
    assert (
        cfg.resolve_model(
            "extract",
            stage_model="  anthropic/claude-sonnet-4-5  ",
            global_model="openai/gpt-5",
        )
        == "anthropic/claude-sonnet-4-5"
    )

    # 2. Global override beats env var when stage override is unset or blank
    assert cfg.resolve_model("extract", stage_model=None, global_model=" openai/gpt-5 ") == "openai/gpt-5"
    assert cfg.resolve_model("extract", stage_model="   ", global_model="openai/gpt-5") == "openai/gpt-5"

    # 3. RFC_LLM_MODEL env var is used when both stage and global overrides are unset
    assert cfg.resolve_model("extract") == "gemini/gemini-2.5-pro"

    # 4. Live RFC_LLM_MODEL env var takes precedence over cached cfg.RFC_LLM_MODEL
    cfg_with_default = _isolated_config(monkeypatch, RFC_LLM_MODEL="ollama/qwen3:32b")
    assert cfg_with_default.resolve_model("router") == "ollama/qwen3:32b"
    monkeypatch.setenv("RFC_LLM_MODEL", "nous/hermes-4")
    assert cfg_with_default.resolve_model("router") == "nous/hermes-4"


@pytest.mark.parametrize("stage", EXPECTED_STAGES)
def test_resolve_model_fails_fast_when_unconfigured(monkeypatch: pytest.MonkeyPatch, stage: str):
    """resolve_model raises an actionable ValueError when no model is configured anywhere."""
    cfg = _isolated_config(monkeypatch)

    with pytest.raises(ValueError) as exc_info:
        cfg.resolve_model(stage)

    msg = str(exc_info.value)
    assert stage in msg
    assert "--model" in msg
    assert "RFC_LLM_MODEL" in msg
    if stage in ("router", "distill", "extract", "query", "repair"):
        assert f"--{stage}-model" in msg

    # Whitespace-only candidates must also fail fast
    monkeypatch.setenv("RFC_LLM_MODEL", "   ")
    with pytest.raises(ValueError, match="No LLM model configured"):
        cfg.resolve_model(stage, stage_model=" ", global_model="\t")


def test_stage_default_tables_cover_all_seven_stages():
    """STAGE_DEFAULT_TIMEOUTS and STAGE_DEFAULT_TEMPERATURES define all 7 canonical stages."""
    assert set(STAGE_DEFAULT_TIMEOUTS.keys()) == set(EXPECTED_STAGES)
    assert set(STAGE_DEFAULT_TEMPERATURES.keys()) == set(EXPECTED_STAGES)
    for stage in EXPECTED_STAGES:
        assert isinstance(STAGE_DEFAULT_TIMEOUTS[stage], int)
        assert STAGE_DEFAULT_TIMEOUTS[stage] > 0


@pytest.mark.parametrize("stage", EXPECTED_STAGES)
def test_resolve_stage_llm_config_for_every_stage(monkeypatch: pytest.MonkeyPatch, stage: str):
    """resolve_stage_llm_config resolves defaults and precedence for model, timeout, max_tokens, and temperature."""
    cfg = _isolated_config(monkeypatch)
    monkeypatch.setenv("RFC_LLM_MODEL", "openai/gpt-5")

    # 1. Defaults: proven stage timeout, max_tokens=None, STAGE_DEFAULT_TEMPERATURES[stage]
    default_resolved = cfg.resolve_stage_llm_config(stage)
    assert isinstance(default_resolved, StageLLMConfig)
    assert default_resolved.stage == stage
    assert default_resolved.model == "openai/gpt-5"
    assert default_resolved.timeout == STAGE_DEFAULT_TIMEOUTS[stage]
    assert default_resolved.max_tokens is None
    assert default_resolved.temperature == STAGE_DEFAULT_TEMPERATURES[stage]

    # 2. Global overrides beat defaults (timeout, max_tokens, model)
    global_resolved = cfg.resolve_stage_llm_config(
        stage,
        global_model="gemini/gemini-2.5-pro",
        global_timeout=450,
        global_max_tokens=4096,
    )
    assert global_resolved.model == "gemini/gemini-2.5-pro"
    assert global_resolved.timeout == 450
    assert global_resolved.max_tokens == 4096
    assert global_resolved.temperature == STAGE_DEFAULT_TEMPERATURES[stage]

    # 3. Stage overrides beat global overrides; explicit temperature overrides stage default
    stage_resolved = cfg.resolve_stage_llm_config(
        stage,
        model="nous/hermes-4",
        global_model="gemini/gemini-2.5-pro",
        timeout=120,
        global_timeout=450,
        max_tokens=1024,
        global_max_tokens=4096,
        temperature=0.75,
    )
    assert stage_resolved.model == "nous/hermes-4"
    assert stage_resolved.timeout == 120
    assert stage_resolved.max_tokens == 1024
    assert stage_resolved.temperature == 0.75

    # 4. Explicit temperature=0.0 is respected (not treated as falsy) and non-positive limits fall through
    edge_resolved = cfg.resolve_stage_llm_config(
        stage,
        timeout=0,
        global_timeout=-10,
        max_tokens=0,
        global_max_tokens=-5,
        temperature=0.0,
    )
    assert edge_resolved.timeout == STAGE_DEFAULT_TIMEOUTS[stage]
    assert edge_resolved.max_tokens is None
    assert edge_resolved.temperature == 0.0


def test_resolve_stage_llm_config_unknown_stage_fallback_and_missing_model(monkeypatch: pytest.MonkeyPatch):
    """Unknown stages fall back to LLM_TIMEOUT_SECONDS / None temperature when a model exists, and fail without a model."""
    cfg = _isolated_config(monkeypatch)

    with pytest.raises(ValueError, match="nonexistent_stage"):
        cfg.resolve_stage_llm_config("nonexistent_stage")

    fallback = cfg.resolve_stage_llm_config("nonexistent_stage", global_model="openai/gpt-5")
    assert fallback.stage == "nonexistent_stage"
    assert fallback.model == "openai/gpt-5"
    assert fallback.timeout == cfg.LLM_TIMEOUT_SECONDS
    assert fallback.temperature is None
    assert fallback.max_tokens is None


def test_no_legacy_default_model_properties_on_system_config():
    """SystemEnvironmentConfig and SYSTEM_CONFIG expose zero legacy DEFAULT_*_MODEL attributes."""
    legacy_pattern = re.compile(r"^DEFAULT_.*_MODEL$")
    class_attrs = set(dir(SystemEnvironmentConfig))
    field_names = set(SystemEnvironmentConfig.model_fields.keys())
    instance_attrs = set(dir(SYSTEM_CONFIG))
    all_names = class_attrs | field_names | instance_attrs

    found_legacy = sorted(name for name in all_names if legacy_pattern.match(name))
    assert found_legacy == [], f"Legacy DEFAULT_*_MODEL attributes still present: {found_legacy}"


# =============================================================================
# 3. Automatic max_tokens & Provider Routing in get_llm_kwargs()
# =============================================================================


@pytest.mark.parametrize(
    "model_name",
    [
        "nous/anthropic/claude-sonnet-4-5",
        "nousresearch/Hermes-4-70B",
        "openai/gpt-5",
        "gemini/gemini-2.5-pro",
        "ollama/qwen3:32b",
        "strata/unsloth-iq4_xs",
    ],
)
def test_get_llm_kwargs_omits_max_tokens_for_non_anthropic_when_none(
    monkeypatch: pytest.MonkeyPatch, model_name: str
):
    """For non-direct-Anthropic providers, max_tokens=None MUST omit 'max_tokens' from returned kwargs."""
    cfg = _isolated_config(monkeypatch)
    kwargs = cfg.get_llm_kwargs(model_name, max_tokens=None)
    assert "max_tokens" not in kwargs

    kwargs_zero = cfg.get_llm_kwargs(model_name, max_tokens=0)
    assert "max_tokens" not in kwargs_zero


def test_get_llm_kwargs_anthropic_auto_max_tokens_from_model_info(monkeypatch: pytest.MonkeyPatch):
    """Direct anthropic/... resolves max_tokens from litellm.get_model_info when available."""
    cfg = _isolated_config(monkeypatch)
    monkeypatch.setattr(
        system_config_module.litellm,
        "get_model_info",
        lambda _model: {"max_output_tokens": 32768},
    )

    kwargs = cfg.get_llm_kwargs("anthropic/claude-sonnet-4-5", max_tokens=None)
    assert kwargs["model"] == "anthropic/claude-sonnet-4-5"
    assert kwargs["max_tokens"] == 32768


def test_get_llm_kwargs_anthropic_auto_max_tokens_from_get_max_tokens(monkeypatch: pytest.MonkeyPatch):
    """Direct anthropic/... falls back to litellm.get_max_tokens (e.g. 16384) if get_model_info fails."""
    cfg = _isolated_config(monkeypatch)

    def _raise_model_info(_model: str):
        raise KeyError("model not in model_info map")

    monkeypatch.setattr(system_config_module.litellm, "get_model_info", _raise_model_info)
    monkeypatch.setattr(system_config_module.litellm, "get_max_tokens", lambda _model: 16384)

    kwargs = cfg.get_llm_kwargs("anthropic/claude-sonnet-4-5", max_tokens=None)
    assert kwargs["max_tokens"] == 16384


@pytest.mark.parametrize(
    "get_max_tokens_behavior",
    [
        "raises",
        "returns_none",
        "returns_zero",
    ],
)
def test_get_llm_kwargs_anthropic_auto_max_tokens_fallback_8192(
    monkeypatch: pytest.MonkeyPatch, get_max_tokens_behavior: str
):
    """Direct anthropic/... falls back to 8192 when both LiteLLM lookups fail or return None/0."""
    cfg = _isolated_config(monkeypatch)
    monkeypatch.setattr(system_config_module.litellm, "get_model_info", lambda _model: {})

    if get_max_tokens_behavior == "raises":
        def _fail(_model: str):
            raise RuntimeError("lookup failed")
        monkeypatch.setattr(system_config_module.litellm, "get_max_tokens", _fail)
    elif get_max_tokens_behavior == "returns_none":
        monkeypatch.setattr(system_config_module.litellm, "get_max_tokens", lambda _model: None)
    else:
        monkeypatch.setattr(system_config_module.litellm, "get_max_tokens", lambda _model: 0)

    kwargs = cfg.get_llm_kwargs("anthropic/claude-sonnet-4-5", max_tokens=None)
    assert kwargs["max_tokens"] == 8192
    assert isinstance(kwargs["max_tokens"], int) and kwargs["max_tokens"] > 0


@pytest.mark.parametrize(
    "model_name",
    [
        "nous/anthropic/claude-sonnet-4-5",
        "nousresearch/Hermes-4-70B",
        "openai/gpt-5",
        "gemini/gemini-2.5-pro",
        "ollama/qwen3:32b",
        "strata/unsloth-iq4_xs",
        "anthropic/claude-sonnet-4-5",
    ],
)
def test_get_llm_kwargs_explicit_max_tokens_included_for_all_providers(
    monkeypatch: pytest.MonkeyPatch, model_name: str
):
    """When explicit max_tokens=2048 is provided, 'max_tokens': 2048 is included for every provider."""
    cfg = _isolated_config(monkeypatch)
    # Fail fast if Anthropic lookup were unexpectedly invoked despite explicit max_tokens
    monkeypatch.setattr(
        system_config_module,
        "_resolve_anthropic_default_max_tokens",
        lambda _m: (_ for _ in ()).throw(AssertionError("should not auto-resolve when max_tokens is set")),
    )

    kwargs = cfg.get_llm_kwargs(model_name, max_tokens=2048)
    assert kwargs["max_tokens"] == 2048


def test_get_llm_kwargs_temperature_json_mode_and_provider_routing(monkeypatch: pytest.MonkeyPatch):
    """get_llm_kwargs passes temperature/json_mode and routes strata/, nous/, ollama/, and cloud API keys."""
    cfg = _isolated_config(
        monkeypatch,
        NOUS_API_BASE="https://custom.nous.example/v1",
        NOUS_API_KEY="nous-secret-key",
        STRATA_API_BASE="http://127.0.0.1:19999/v1",
        STRATA_API_KEY="strata-secret-key",
        OPENAI_API_KEY="openai-secret-key",
        GEMINI_API_KEY="gemini-secret-key",
        ANTHROPIC_API_KEY="anthropic-secret-key",
    )

    # Temperature omitted when None, preserved as float (including 0.0) when set
    assert "temperature" not in cfg.get_llm_kwargs("openai/gpt-5", temperature=None)
    assert cfg.get_llm_kwargs("openai/gpt-5", temperature=0.0)["temperature"] == 0.0
    assert cfg.get_llm_kwargs("openai/gpt-5", temperature=0.35)["temperature"] == 0.35

    # strata/ transforms model prefix to openai/strata/... and sets api_base/api_key; suppresses json_mode
    strata_kwargs = cfg.get_llm_kwargs("strata/unsloth-iq4_xs", temperature=0.1, json_mode=True)
    assert strata_kwargs["model"] == "openai/strata/unsloth-iq4_xs"
    assert strata_kwargs["api_base"] == "http://127.0.0.1:19999/v1"
    assert strata_kwargs["api_key"] == "strata-secret-key"
    assert strata_kwargs["temperature"] == 0.1
    assert "response_format" not in strata_kwargs

    # nous/ strips nous/ prefix -> openai/<target>, sets custom api_base/api_key, enables json_mode
    nous_kwargs = cfg.get_llm_kwargs("nous/anthropic/claude-sonnet-4-5", temperature=0.2, json_mode=True)
    assert nous_kwargs["model"] == "openai/anthropic/claude-sonnet-4-5"
    assert nous_kwargs["api_base"] == "https://custom.nous.example/v1"
    assert nous_kwargs["api_key"] == "nous-secret-key"
    assert nous_kwargs["temperature"] == 0.2
    assert nous_kwargs["response_format"] == {"type": "json_object"}

    # nous/ without NOUS_API_KEY omits api_key while still setting api_base
    cfg_no_nous_key = _isolated_config(monkeypatch, NOUS_API_BASE="https://custom.nous.example/v1", NOUS_API_KEY=None)
    nous_no_key_kwargs = cfg_no_nous_key.get_llm_kwargs("nousresearch/Hermes-4-70B")
    assert nous_no_key_kwargs["model"] == "openai/Hermes-4-70B"
    assert nous_no_key_kwargs["api_base"] == "https://custom.nous.example/v1"
    assert "api_key" not in nous_no_key_kwargs

    # ollama/ normalizes scheme + trailing slash and suppresses json_mode
    monkeypatch.setenv("OLLAMA_HOST", "100.64.0.5:11434/")
    ollama_kwargs = cfg.get_llm_kwargs("ollama/qwen3:32b", json_mode=True)
    assert ollama_kwargs["model"] == "ollama/qwen3:32b"
    assert ollama_kwargs["api_base"] == "http://100.64.0.5:11434"
    assert "response_format" not in ollama_kwargs

    # Direct cloud providers receive their API keys and json_mode response_format
    openai_kwargs = cfg.get_llm_kwargs("openai/gpt-5", json_mode=True)
    assert openai_kwargs["api_key"] == "openai-secret-key"
    assert openai_kwargs["response_format"] == {"type": "json_object"}

    gemini_kwargs = cfg.get_llm_kwargs("gemini/gemini-2.5-pro", json_mode=True)
    assert gemini_kwargs["api_key"] == "gemini-secret-key"
    assert gemini_kwargs["response_format"] == {"type": "json_object"}

    anthropic_kwargs = cfg.get_llm_kwargs("anthropic/claude-sonnet-4-5", max_tokens=2048, json_mode=True)
    assert anthropic_kwargs["api_key"] == "anthropic-secret-key"
    assert anthropic_kwargs["response_format"] == {"type": "json_object"}


# =============================================================================
# 4. Repo & Packaging Hygiene
# =============================================================================


def test_pyproject_toml_packaging_and_pytest_config():
    """pyproject.toml declares PyPI metadata, wheel bundled data, strict sdist whitelist, and clean deps."""
    pyproject_path = REPO_ROOT / "pyproject.toml"
    assert pyproject_path.is_file()
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))

    # Build system: hatchling
    build_sys = data["build-system"]
    assert build_sys["build-backend"] == "hatchling.build"
    assert any(req.lower().startswith("hatchling") for req in build_sys["requires"])

    # PyPI project metadata: authors (no email), keywords, classifiers, urls
    project = data["project"]
    assert project["name"] == "rfc-llm"
    assert project["version"] == "0.2.0"
    assert project["requires-python"] == ">=3.10"
    assert project["authors"] == [{"name": "Mario Marku"}]
    assert all("email" not in author for author in project["authors"])

    urls = project["urls"]
    assert urls["Homepage"] == "https://github.com/mariobx/RFC-LLM"
    assert urls["Repository"] == "https://github.com/mariobx/RFC-LLM"
    assert urls["Issues"].startswith("https://github.com/mariobx/RFC-LLM")

    classifiers = set(project["classifiers"])
    assert "License :: OSI Approved :: MIT License" in classifiers
    assert "Environment :: Console" in classifiers
    assert "Topic :: Security" in classifiers
    assert "Topic :: Scientific/Engineering" in classifiers
    for py_ver in ("3.10", "3.11", "3.12", "3.13", "3.14"):
        assert f"Programming Language :: Python :: {py_ver}" in classifiers
    assert {"rfc", "cpsa", "formal-verification", "security"}.issubset(set(project["keywords"]))

    # Unified CLI console script entrypoint
    assert project["scripts"]["rfc-llm"] == "rfc_llm.cli.app:main"

    # Wheel force-include bundles prompts and CPSA KB inside site-packages
    wheel_force_include = data["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    assert wheel_force_include["prompts"] == "rfc_llm/_bundled_data/prompts"
    assert wheel_force_include["refrences/cpsa_kb"] == "rfc_llm/_bundled_data/cpsa_kb"

    # Strict sdist whitelist excludes untracked local directories and secrets
    sdist_only = set(data["tool"]["hatch"]["build"]["targets"]["sdist"]["only-include"])
    assert {"src/rfc_llm", "prompts", "refrences/cpsa_kb", "pyproject.toml", "README.md", "LICENSE"}.issubset(
        sdist_only
    )
    for forbidden in ("scripts", "logs", "output", ".env"):
        assert forbidden not in sdist_only

    # Pytest configuration migrated into pyproject.toml
    pytest_opts = data["tool"]["pytest"]["ini_options"]
    assert pytest_opts["pythonpath"] == ["src"]

    # Dependencies: no PyYAML, numpy, or backoff anywhere; typer present
    all_deps: List[str] = list(project.get("dependencies", []))
    for group_deps in project.get("optional-dependencies", {}).values():
        all_deps.extend(group_deps)
    dep_names = [re.split(r"[<>=!~;\[\s]", dep.strip())[0].lower() for dep in all_deps]
    for forbidden_dep in ("pyyaml", "yaml", "numpy", "backoff"):
        assert forbidden_dep not in dep_names
    assert "typer" in dep_names


def test_requirements_txt_omits_unused_deps_and_includes_typer():
    """requirements.txt excludes PyYAML, numpy, and backoff, and includes typer."""
    req_path = REPO_ROOT / "requirements.txt"
    assert req_path.is_file()

    pkg_names: List[str] = []
    for raw_line in req_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        pkg_names.append(re.split(r"[<>=!~;\[\s]", line)[0].lower())

    for forbidden_dep in ("pyyaml", "yaml", "numpy", "backoff"):
        assert forbidden_dep not in pkg_names
    assert "typer" in pkg_names


def test_resolve_runtime_paths_source_checkout_and_site_packages_modes(tmp_path: Path):
    """resolve_runtime_paths handles source checkouts, bundled wheel installs, and local cwd overrides."""
    assert "resolve_runtime_paths" in system_config_module.__all__
    assert rag_retriever_client.CPSA_KB_DIR == SYSTEM_CONFIG.CPSA_KB_DIR

    # 1. Source checkout mode stays anchored at repository root regardless of cwd
    repo_dir = tmp_path / "source_repo"
    src_pkg = repo_dir / "src" / "rfc_llm"
    src_pkg.mkdir(parents=True)
    (repo_dir / "pyproject.toml").write_text("[project]\nname = 'rfc-llm'\n", encoding="utf-8")
    (repo_dir / "prompts").mkdir()
    other_cwd = tmp_path / "unrelated_cwd"
    other_cwd.mkdir()

    src_paths = resolve_runtime_paths(src_pkg, cwd=other_cwd)
    assert src_paths["project_root"] == repo_dir.resolve()
    assert src_paths["prompts_dir"] == (repo_dir / "prompts").resolve()
    assert src_paths["cpsa_kb_dir"] == (repo_dir / "refrences" / "cpsa_kb").resolve()
    assert src_paths["default_output_dir"] == (repo_dir / "output").resolve()
    assert src_paths["logs_dir"] == (repo_dir / "logs").resolve()
    assert src_paths["env_path"] == (repo_dir / ".env").resolve()

    # Verify live checkout matches SystemEnvironmentConfig defaults exactly
    live_paths = resolve_runtime_paths(Path(system_config_module.__file__).resolve().parent)
    assert live_paths["project_root"] == SYSTEM_CONFIG.PROJECT_ROOT
    assert live_paths["prompts_dir"] == SYSTEM_CONFIG.PROMPTS_DIR
    assert live_paths["cpsa_kb_dir"] == SYSTEM_CONFIG.CPSA_KB_DIR
    assert live_paths["default_output_dir"] == SYSTEM_CONFIG.DEFAULT_OUTPUT_DIR
    assert live_paths["logs_dir"] == SystemEnvironmentConfig.model_fields["LOGS_DIR"].default

    # 2. Simulated site-packages wheel install without local overrides -> uses _bundled_data + cwd outputs
    site_pkg = tmp_path / "venv" / "lib" / "python3.12" / "site-packages" / "rfc_llm"
    bundled_prompts = site_pkg / "_bundled_data" / "prompts"
    bundled_kb = site_pkg / "_bundled_data" / "cpsa_kb"
    bundled_prompts.mkdir(parents=True)
    bundled_kb.mkdir(parents=True)

    user_cwd = tmp_path / "user_workspace"
    user_cwd.mkdir()

    wheel_paths = resolve_runtime_paths(site_pkg, cwd=user_cwd)
    assert wheel_paths["project_root"] == user_cwd.resolve()
    assert wheel_paths["prompts_dir"] == bundled_prompts.resolve()
    assert wheel_paths["cpsa_kb_dir"] == bundled_kb.resolve()
    assert wheel_paths["default_output_dir"] == (user_cwd / "output").resolve()
    assert wheel_paths["logs_dir"] == (user_cwd / "logs").resolve()
    assert wheel_paths["env_path"] == (user_cwd / ".env").resolve()
    assert "site-packages" not in str(wheel_paths["default_output_dir"])
    assert "site-packages" not in str(wheel_paths["logs_dir"])

    # 3. Simulated site-packages wheel install WITH local cwd/prompts & cwd/refrences/cpsa_kb overrides
    local_prompts = user_cwd / "prompts"
    local_kb = user_cwd / "refrences" / "cpsa_kb"
    local_prompts.mkdir(parents=True)
    local_kb.mkdir(parents=True)

    override_paths = resolve_runtime_paths(site_pkg, cwd=user_cwd)
    assert override_paths["project_root"] == user_cwd.resolve()
    assert override_paths["prompts_dir"] == local_prompts.resolve()
    assert override_paths["cpsa_kb_dir"] == local_kb.resolve()
    assert override_paths["default_output_dir"] == (user_cwd / "output").resolve()
    assert override_paths["logs_dir"] == (user_cwd / "logs").resolve()


def test_cpsa_kb_read_only_directory_safety(tmp_path: Path):
    """CPSAKnowledgeBase never writes when rebuild_toc=false + kb_index.json exist, and degrades gracefully if read-only."""
    kb_dir = tmp_path / "ro_kb"
    core_dir = kb_dir / "01_core_rules"
    core_dir.mkdir(parents=True)
    (core_dir / "01_rules.md").write_text(
        "# Rules\n\n## Basics\nCPSA 4.4.9 basic rule for non-orig and uniq-orig terms.\n",
        encoding="utf-8",
    )

    # First build writes TOC.md (rebuild_toc: false) and kb_index.json
    rag_retriever_client.build_cpsa_kb_index(kb_dir)
    assert (kb_dir / "TOC.md").is_file()
    assert (kb_dir / "kb_index.json").is_file()

    # Make directory and index files read-only (simulating root-owned site-packages)
    os.chmod(kb_dir / "TOC.md", 0o444)
    os.chmod(kb_dir / "kb_index.json", 0o444)
    os.chmod(kb_dir, 0o555)
    try:
        # Normal load: pure read-only, succeeds with cached index
        kb = rag_retriever_client.CPSAKnowledgeBase(kb_dir)
        assert len(kb.sections) == 1

        # Explicit rebuild on read-only directory: logs warning instead of raising PermissionError
        rebuilt = rag_retriever_client.build_cpsa_kb_index(kb_dir)
        assert rebuilt["total_sections"] == 1
    finally:
        os.chmod(kb_dir, 0o755)
        os.chmod(kb_dir / "TOC.md", 0o644)
        os.chmod(kb_dir / "kb_index.json", 0o644)


def test_legacy_shims_pytest_ini_hooks_and_notebook_context_removed():
    """Legacy root shims, pytest.ini, post-commit hook, and notebook_context artifacts are removed."""
    assert not (REPO_ROOT / "rfc-llm").exists()
    assert not (REPO_ROOT / "rfc-think").exists()
    assert not (REPO_ROOT / "pytest.ini").exists()
    assert not (REPO_ROOT / ".git" / "hooks" / "post-commit").exists()

    # Verify notebook_context contains zero source/bundle/metadata files (if directory lingers only from __pycache__)
    notebook_dir = REPO_ROOT / "notebook_context"
    for removed_artifact in (
        notebook_dir / "README.md",
        notebook_dir / "sync_context.py",
        notebook_dir / "bundle_config.json",
        notebook_dir / "manifest_state.json",
        notebook_dir / "bundles",
    ):
        assert not removed_artifact.exists()

    if notebook_dir.exists():
        non_cache_files = [
            p.relative_to(REPO_ROOT)
            for p in notebook_dir.rglob("*")
            if p.is_file() and "__pycache__" not in p.parts
        ]
        assert non_cache_files == [], f"Unexpected notebook_context files remain: {non_cache_files}"
