import logging
from pathlib import Path

import pytest
from pydantic import ValidationError

from agent_runtime.config import (
    CONFIG_PATH_ENV,
    configure_agent_runtime_logging,
    load_agent_runtime_settings,
    runtime_config_path,
)


@pytest.fixture(autouse=True)
def _restore_root_logger():
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield
    for handler in root.handlers:
        if handler not in handlers:
            handler.close()
    root.handlers[:] = handlers
    root.setLevel(level)


def _write(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(body)
    return path


def test_reads_agent_runtime_logging_section(tmp_path):
    path = _write(
        tmp_path,
        "agent_runtime:\n  logging:\n    log_level: debug\n    log_output: file\n"
        f"    log_file_path: {tmp_path / 'agent.log'}\n",
    )

    settings = load_agent_runtime_settings(path)

    assert settings.logging.log_level == "DEBUG"
    assert settings.logging.log_output == "file"


def test_missing_section_uses_defaults(tmp_path):
    settings = load_agent_runtime_settings(_write(tmp_path, "models: []\n"))
    assert settings.logging.log_output == "stdout"
    assert settings.logging.log_level == "INFO"


def test_unknown_key_fails(tmp_path):
    with pytest.raises(ValidationError):
        load_agent_runtime_settings(_write(tmp_path, "agent_runtime:\n  loging: {}\n"))


def test_config_path_env_override(tmp_path, monkeypatch):
    path = _write(tmp_path, "agent_runtime:\n  logging:\n    log_level: ERROR\n")
    monkeypatch.setenv(CONFIG_PATH_ENV, str(path))

    assert runtime_config_path() == path
    assert load_agent_runtime_settings().logging.log_level == "ERROR"


def test_configure_logging_applies_the_section(tmp_path):
    path = _write(tmp_path, "agent_runtime:\n  logging:\n    log_level: WARNING\n")

    configure_agent_runtime_logging(path)

    assert logging.getLogger().level == logging.WARNING
