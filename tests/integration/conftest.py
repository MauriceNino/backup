"""A real stack for the integration tests: the image under test, Postgres and a REST server.

Needs Docker and the image `BACKUP_IMAGE` (default `backup:dev`, build it with `docker build -t backup:dev .`).
"""

import os
import shutil
import subprocess
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

IMAGE = os.environ.get("BACKUP_IMAGE", "backup:dev")
PROJECT = "bkint"

COMPOSE = """
name: {project}
services:
  app:
    image: alpine
    command: sleep infinity
    volumes:
      - uploads:/data
    labels:
      backup.enable: 'true'
      backup.locations: local,rest
      backup.pre: |
        echo "pre" >> /data/hook.log
      backup.post: |
        echo "post $$BACKUP_RESULT" >> /data/hook.log
      backup.final: |
        echo "final $$BACKUP_RESULT" >> /data/hook.log
        [in=backup] sh -c 'echo "backup-side $$BACKUP_JOB $$BACKUP_RESULT" > /state/final.txt'

  bad:
    image: alpine
    command: sleep infinity
    volumes:
      - uploads:/data
    labels:
      backup.enable: 'true'
      backup.locations: local
      backup.pre: 'false'
      backup.post: |
        echo "bad post $$BACKUP_RESULT" >> /data/hook.log
      backup.final: |
        echo "bad final $$BACKUP_RESULT" >> /data/hook.log

  soft:
    image: alpine
    command: sleep infinity
    volumes:
      - uploads:/data
    labels:
      backup.enable: 'true'
      backup.locations: local,broken
      backup.final: |
        [when=warning] echo "soft warning" >> /data/hook.log

  files:
    image: alpine
    command: sleep infinity
    volumes:
      - ./files:/files
    labels:
      backup.enable: 'true'
      backup.locations: local
      backup.stop: 'true'

  # Its volumes are where the backup container has its own, and only a helper container can read them
  clash:
    image: alpine
    command: sleep infinity
    volumes:
      - clash-cache:/cache
      - clash-config:/config
    labels:
      backup.enable: 'true'
      backup.locations: local
      backup.exclude: '*.tmp'

  # A single mounted file
  single:
    image: alpine
    command: sleep infinity
    volumes:
      - ./acme.json:/acme.json
    labels:
      backup.enable: 'true'
      backup.locations: local
      backup.paths: /acme.json

  # Mounts inside another one, and only the outer one is named
  nested:
    image: alpine
    command: sleep infinity
    volumes:
      - nested-outer:/data
      - nested-inner:/data/plugins/schematics
      - nested-fixed:/data/plugins/fixed:ro
    labels:
      backup.enable: 'true'
      backup.locations: local
      backup.paths: /data

  sqlite:
    image: {image}
    entrypoint: ['sleep', 'infinity']
    volumes:
      - ./sqlite:/data
    labels:
      backup.enable: 'true'
      backup.locations: local
      backup.stdin.preset: sqlite:/data/app.db
      backup.paths: /data

  pg:
    image: postgres:17
    environment:
      POSTGRES_USER: shop
      POSTGRES_PASSWORD: secret
    labels:
      backup.enable: 'true'
      backup.locations: local,rest
      backup.stdin.preset: postgres

  rest-server:
    image: restic/rest-server:latest
    command: ['rest-server', '--no-auth', '--path', '/data']

  backup:
    image: {image}
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock
      - ./backup.yml:/config/backup.yml:ro
      - ./restic-password:/run/secrets/restic-password:ro
      - uploads:/sources/uploads:ro
      - ./files:/sources/files:ro
      - ./repos:/repos
      - ./restore:/restore
      - state:/state
      - cache:/cache

volumes:
  uploads: {{}}
  state: {{}}
  cache: {{}}
  clash-cache: {{}}
  clash-config: {{}}
  nested-outer: {{}}
  nested-inner: {{}}
  nested-fixed: {{}}
"""

CONFIG = """
jobs:
  defaults:
    schedule: '@every 1h'
    locations: [local]
    retention: {last: 3}
locations:
  local:
    repository: /repos/local
    password_file: /run/secrets/restic-password
  rest:
    repository: rest:http://rest-server:8000/proj
    password_file: /run/secrets/restic-password
  broken:
    repository: /proc/nowhere
    password_file: /run/secrets/restic-password
    on_error: warn
"""


class Stack:
    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def compose(self, *args: str, check: bool = True, timeout: float = 300) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            ["docker", "compose", *args],
            cwd=self.directory,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
        if check and result.returncode != 0:
            raise AssertionError(f"docker compose {' '.join(args)} failed:\n{result.stdout}\n{result.stderr}")
        return result

    def backup(self, *args: str, check: bool = True, timeout: float = 300) -> subprocess.CompletedProcess[str]:
        return self.compose("exec", "-T", "backup", "backup", *args, check=check, timeout=timeout)

    def exec(self, service: str, command: str) -> str:
        return self.compose("exec", "-T", service, "sh", "-c", command).stdout


def docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    return subprocess.run(["docker", "info"], capture_output=True, check=False).returncode == 0


def image_available() -> bool:
    return subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True, check=False).returncode == 0


@pytest.fixture(scope="session")
def stack(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Stack]:
    if not docker_available():
        pytest.skip("Docker isn't available")
    if not image_available():
        pytest.skip(f"the image {IMAGE} doesn't exist, build it with: docker build -t {IMAGE} .")
    directory = tmp_path_factory.mktemp("stack")
    (directory / "docker-compose.yml").write_text(COMPOSE.format(project=PROJECT, image=IMAGE))
    (directory / "backup.yml").write_text(CONFIG)
    (directory / "restic-password").write_text("integration-test\n")
    (directory / "files").mkdir()
    (directory / "files" / "doc.txt").write_text("v1\n")
    (directory / "acme.json").write_text("v1\n")
    (directory / "sqlite").mkdir()
    (directory / "restore").mkdir()
    instance = Stack(directory)
    try:
        instance.compose("up", "-d", timeout=900)
        for _ in range(60):
            if instance.backup("jobs", check=False).returncode == 0:
                break
            time.sleep(2)
        yield instance
    finally:
        instance.compose("down", "-v", "--remove-orphans", check=False)
        # The repositories were written by root in the container
        subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "-v",
                f"{directory}:/x",
                "alpine",
                "sh",
                "-c",
                "rm -rf /x/repos /x/restore /x/sqlite",
            ],
            check=False,
            capture_output=True,
        )
        shutil.rmtree(directory, ignore_errors=True)


@pytest.fixture
def wait_until() -> Callable[[Callable[[], bool], float], bool]:
    def wait(condition: Callable[[], bool], timeout: float = 60) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if condition():
                return True
            time.sleep(1)
        return False

    return wait
