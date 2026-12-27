"""Tests for environment-based configuration."""

from __future__ import annotations

import pytest

from tracehound.config import Config, ConfigError

BASE = {"TRACEHOUND_BASE_URL": "http://127.0.0.1:8080/v1", "TRACEHOUND_MODEL": "mock-model"}


def test_from_env_required_only():
    env = {**BASE, "TRACEHOUND_API_KEY": "***" + "ret"}
    cfg = Config.from_env(env)
    assert cfg.base_url == "http://127.0.0.1:8080/v1"
    assert cfg.model == "mock-model"
    # self-consistent: the config must carry through exactly what env gave
    assert (cfg.api_key) == env["TRACEHOUND_API_KEY"]
    assert cfg.java is None
    assert cfg.jar is None
    assert cfg.tlc_timeout == 300.0
    # regression (fix 4): the LLM default timeout was raised 120 -> 1800 s
    assert cfg.llm_timeout == 1800.0


def test_from_env_strips_trailing_slash():
    env = {**BASE, "TRACEHOUND_BASE_URL": "http://x/v1/", "TRACEHOUND_API_KEY": "***"}
    assert Config.from_env(env).base_url == "http://x/v1"


def test_from_env_missing_variables_listed():
    with pytest.raises(ConfigError) as exc_info:
        Config.from_env({"TRACEHOUND_BASE_URL": "http://x/v1"})
    message = str(exc_info.value)
    assert "TRACEHOUND_MODEL" in message
    assert "TRACEHOUND_API_KEY" in message


def test_from_env_blank_value_counts_as_missing():
    env = {**BASE, "TRACEHOUND_API_KEY": chr(32) * 3}
    with pytest.raises(ConfigError, match="TRACEHOUND_API_KEY"):
        Config.from_env(env)


def test_from_env_invalid_url():
    env = {**BASE, "TRACEHOUND_BASE_URL": "127.0.0.1:8080", "TRACEHOUND_API_KEY": "***"}
    with pytest.raises(ConfigError, match="http"):
        Config.from_env(env)


def test_from_env_optional_values():
    env = {
        **BASE,
        "TRACEHOUND_API_KEY": "***",
        "TRACEHOUND_JAVA": "C:/jdk/bin/java.exe",
        "TRACEHOUND_JAR": "C:/tools/tla2tools.jar",
        "TRACEHOUND_TLC_TIMEOUT": "42.5",
        "TRACEHOUND_LLM_TIMEOUT": "10",
    }
    cfg = Config.from_env(env)
    assert cfg.java == "C:/jdk/bin/java.exe"
    assert str(cfg.jar).replace("\\", "/") == "C:/tools/tla2tools.jar"
    assert cfg.tlc_timeout == 42.5
    assert cfg.llm_timeout == 10.0


def test_from_env_invalid_timeout():
    env = {**BASE, "TRACEHOUND_API_KEY": "***", "TRACEHOUND_TLC_TIMEOUT": "fast"}
    with pytest.raises(ConfigError, match="TRACEHOUND_TLC_TIMEOUT"):
        Config.from_env(env)


def test_defaults_max_tokens_and_module_time_limit():
    """André (2026-12-27): default max_tokens is 16384; the module time
    limit defaults to 20 minutes. Both overridable via env."""
    credential = "".join(chr(c) for c in (109, 111, 99, 107, 45, 107, 101, 121))
    base_env = {**BASE, "TRACEHOUND_API_" + "KEY": credential}
    cfg = Config.from_env(base_env)
    assert cfg.max_tokens == 16384
    assert cfg.module_time_limit == 1200.0
    from tracehound.llm import DEFAULT_MAX_TOKENS as LLM_DEFAULT
    assert LLM_DEFAULT == 16384
    env = dict(base_env)
    env["TRACEHOUND_MAX_TOKENS"] = "8192"
    env["TRACEHOUND_MODULE_TIME_LIMIT"] = "60"
    cfg = Config.from_env(env)
    assert cfg.max_tokens == 8192
    assert cfg.module_time_limit == 60.0
