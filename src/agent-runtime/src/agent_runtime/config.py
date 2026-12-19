"""Agent-runtime configuration and per-service logging.

The service reads its provider/embedding configuration through the shared
`common.config.settings` singleton, exactly like the ingestion worker. Its own
`agent_runtime` YAML section is validated separately so invalid or unknown
logging keys fail at startup without leaking service-specific fields into
`AppSettings`.
"""

import os
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field

from common.config import DEFAULT_CONFIG_PATH, load_config, settings
from common.logging_setup import configure_logging
from common.schemas.logging import LoggingSettings

CONFIG_PATH_ENV = "AGENT_RUNTIME_CONFIG_PATH"
"""Environment variable overriding the shared YAML config path."""

CONFIG_SECTION = "agent_runtime"
"""Top-level YAML key holding this service's own settings (e.g. `logging`)."""


class AgentRuntimeSettings(BaseModel):
    """The agent runtime's own `agent_runtime` section of the YAML config."""

    model_config = ConfigDict(extra="forbid")

    logging: LoggingSettings = Field(default_factory=LoggingSettings)


def runtime_config_path() -> Path:
    """`AGENT_RUNTIME_CONFIG_PATH` when set, otherwise the shared default path."""
    return Path(os.environ.get(CONFIG_PATH_ENV) or DEFAULT_CONFIG_PATH)


def load_agent_runtime_config() -> None:
    """Load the provider config into the shared `settings` singleton in place."""
    load_config(runtime_config_path())


def load_agent_runtime_settings(path: str | Path | None = None) -> AgentRuntimeSettings:
    """Read and validate the `agent_runtime` section of the YAML config."""
    loaded = yaml.safe_load(Path(path or runtime_config_path()).read_text()) or {}
    return AgentRuntimeSettings.model_validate(loaded.get(CONFIG_SECTION) or {})


def configure_agent_runtime_logging(path: str | Path | None = None) -> None:
    """Apply the agent runtime's `agent_runtime.logging` section to the root logger."""
    configure_logging(load_agent_runtime_settings(path).logging)


__all__ = [
    "AgentRuntimeSettings",
    "CONFIG_PATH_ENV",
    "CONFIG_SECTION",
    "configure_agent_runtime_logging",
    "load_agent_runtime_config",
    "load_agent_runtime_settings",
    "runtime_config_path",
    "settings",
]
