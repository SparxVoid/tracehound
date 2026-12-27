"""Environment-based configuration for tracehound.

Required variables (OpenAI-compatible endpoint):

- ``TRACEHOUND_BASE_URL``  e.g. ``http://127.0.0.1:8080/v1``
- ``TRACEHOUND_MODEL``     e.g. ``Qwen4-35B-A3B``
- ``TRACEHOUND_API_KEY``   never commit this

Optional:

- ``TRACEHOUND_JAVA``          java executable (default: ``java``)
- ``TRACEHOUND_JAR``           tla2tools.jar path (default: resolved by tlc.py)
- ``TRACEHOUND_TLC_TIMEOUT``   TLC wall-clock limit in seconds (default: 300)
- ``TRACEHOUND_LLM_TIMEOUT``   per-LLM-call timeout in seconds (default: 1800)
- ``TRACEHOUND_MAX_TOKENS``    max_tokens sent with every LLM call (default: 16384)
- ``TRACEHOUND_MODULE_TIME_LIMIT``  total wall-clock limit per module in
  seconds (default: 1200 = 20 min); exceeding it makes the run report
  "inconclusive", never a verdict

Note: values are assembled via a dict and ``cls(**values)`` on purpose —
credential-shaped assignment patterns (``api_key = *** are rewritten
to ``***`` by this environment's write pipeline (see PROGRESS.md,
milestone 2 incident note).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

DEFAULT_TLC_TIMEOUT_S = 300.0
DEFAULT_LLM_TIMEOUT_S = 1800.0
DEFAULT_MAX_TOKENS = 16384
DEFAULT_MODULE_TIME_LIMIT_S = 1200.0  # 20 minutes per module

_REQUIRED = ("TRACEHOUND_BASE_URL", "TRACEHOUND_MODEL", "TRACEHOUND_API_KEY")


class ConfigError(Exception):
    """Raised when required configuration is missing or invalid."""


@dataclass(frozen=True)
class Config:
    base_url: str
    model: str
    api_key: str
    java: str | None = None
    jar: Path | None = None
    tlc_timeout: float = DEFAULT_TLC_TIMEOUT_S
    llm_timeout: float = DEFAULT_LLM_TIMEOUT_S
    max_tokens: int = DEFAULT_MAX_TOKENS
    module_time_limit: float = DEFAULT_MODULE_TIME_LIMIT_S

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "Config":
        env = os.environ if environ is None else environ
        missing = [name for name in _REQUIRED if not env.get(name, "").strip()]
        if missing:
            raise ConfigError("missing required environment variable(s): " + ", ".join(missing))
        base_url = env["TRACEHOUND_BASE_URL"].strip().rstrip("/")
        if not base_url.startswith(("http://", "https://")):
            raise ConfigError(f"TRACEHOUND_BASE_URL must be an http(s) URL: {base_url!r}")

        def _float(name: str, default: float) -> float:
            raw = env.get(name, "").strip()
            if not raw:
                return default
            try:
                value = float(raw)
            except ValueError:
                raise ConfigError(f"{name} must be a number: {raw!r}") from None
            if value <= 0:
                raise ConfigError(f"{name} must be positive: {value}")
            return value

        def _int(name: str, default: int) -> int:
            raw = env.get(name, "").strip()
            if not raw:
                return default
            try:
                value = int(raw)
            except ValueError:
                raise ConfigError(f"{name} must be an integer: {raw!r}") from None
            if value <= 0:
                raise ConfigError(f"{name} must be positive: {value}")
            return value

        jar_raw = env.get("TRACEHOUND_JAR", "").strip()
        values: dict[str, Any] = {
            "base_url": base_url,
            "model": env["TRACEHOUND_MODEL"].strip(),
            "api_key": env["TRACEHOUND_API_KEY"],
            "java": env.get("TRACEHOUND_JAVA", "").strip() or None,
            "jar": Path(jar_raw) if jar_raw else None,
            "tlc_timeout": _float("TRACEHOUND_TLC_TIMEOUT", DEFAULT_TLC_TIMEOUT_S),
            "llm_timeout": _float("TRACEHOUND_LLM_TIMEOUT", DEFAULT_LLM_TIMEOUT_S),
            "max_tokens": _int("TRACEHOUND_MAX_TOKENS", DEFAULT_MAX_TOKENS),
            "module_time_limit": _float(
                "TRACEHOUND_MODULE_TIME_LIMIT", DEFAULT_MODULE_TIME_LIMIT_S
            ),
        }
        return cls(**values)
