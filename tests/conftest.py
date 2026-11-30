from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from backup.config.loader import load_global_config
from backup.config.model import GlobalConfig

ConfigFactory = Callable[..., GlobalConfig]

BASIC_YAML = """
jobs:
  defaults:
    schedule: '0 4 * * *'
    locations: [local, s3]
    retention:
      daily: 3
      weekly: 2

locations:
  local:
    repository: /repos/local
    password_file: /run/secrets/restic-password
  s3:
    repository: s3:https://s3.example.com/bucket
    password: hunter2
    env:
      AWS_ACCESS_KEY_ID: AKIA123
    mode: copy
    on_error: warn
    schedule: '0 3 * * *'
    retention:
      daily: 7
      monthly: 12
"""


@pytest.fixture
def make_config(tmp_path: Path) -> ConfigFactory:
    """Write `yaml` to a file and load the config with it and `env`."""

    def factory(yaml: str = BASIC_YAML, env: Mapping[str, str] | None = None) -> GlobalConfig:
        path = tmp_path / "backup.yml"
        path.write_text(yaml, encoding="utf-8")
        return load_global_config({"BACKUP_CONFIG": str(path), **(env or {})})

    return factory
