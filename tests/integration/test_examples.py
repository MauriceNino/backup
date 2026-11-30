"""Every example under examples/ against the real image: the labels and the configuration have to be valid.

The images of the apps are swapped for a container that sleeps, and the secrets are made up. Nothing is backed up here.
"""

import re
import subprocess
import time
from pathlib import Path

import pytest

from tests.integration.conftest import IMAGE, Stack, docker_available, image_available

pytestmark = pytest.mark.integration

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
KEEP = ("ghcr.io/mauricenino/backup", "wollomatic/socket-proxy")


def prepare(example: Path, target: Path) -> str:
    """Copy the example, and return the name of its Compose project."""
    text = (example / "docker-compose.yml").read_text()
    text = text.replace("ghcr.io/mauricenino/backup:latest", IMAGE)
    text = re.sub(r"^    entrypoint: .*\n", "", text, flags=re.MULTILINE)
    # Apps become a sleeping container, so the labels and mounts are the real ones
    text = re.sub(
        r"^(    image: )(?!" + "|".join(re.escape(k) for k in KEEP) + r"|" + re.escape(IMAGE) + r")(\S+)$",
        r"\1alpine\n    command: sleep infinity\n    entrypoint: []",
        text,
        flags=re.MULTILINE,
    )
    text = re.sub(
        r"group_add:\n\s+- '999'[^\n]*", f"group_add:\n      - '{Path('/var/run/docker.sock').stat().st_gid}'", text
    )
    (target / "docker-compose.yml").write_text(text)
    (target / "backup.yml").write_text((example / "backup.yml").read_text())
    for name in ("restic-password.txt", "notification-urls.txt"):
        (target / name).write_text("discord://id/token\n" if "urls" in name else "pw\n")
    (target / "data").mkdir()
    for child in ("proxy", "lobby", "survival"):
        (target / "data" / child).mkdir()
    return str(re.search(r"^name: (\S+)", text, re.MULTILINE).group(1))  # pyright: ignore[reportOptionalMemberAccess]


@pytest.mark.parametrize("name", sorted(p.name for p in EXAMPLES.iterdir() if p.is_dir()))
def test_example_is_valid(name: str, tmp_path: Path) -> None:
    if not docker_available() or not image_available():
        pytest.skip("needs Docker and the image")
    project = prepare(EXAMPLES / name, tmp_path)
    stack = Stack(tmp_path)
    try:
        stack.compose("up", "-d", timeout=900)
        result = None
        for _ in range(30):
            result = stack.backup("jobs", check=False)
            if result.returncode == 0 or "PROBLEM" in result.stdout:
                break
            time.sleep(2)
        assert result is not None
        assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
        assert f"{project}-" in result.stdout
    finally:
        stack.compose("down", "-v", "--remove-orphans", check=False)
        subprocess.run(
            ["docker", "run", "--rm", "-v", f"{tmp_path}:/x", "alpine", "sh", "-c", "rm -rf /x/backups"],
            check=False,
            capture_output=True,
        )
