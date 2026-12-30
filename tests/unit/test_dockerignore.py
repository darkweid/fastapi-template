from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _patterns() -> list[str]:
    lines = (PROJECT_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    return [line.strip() for line in lines if line.strip() and not line.startswith("#")]


def test_every_env_file_stays_out_of_the_image() -> None:
    """The Dockerfile copies the whole context, so listing env files one by one
    let any other spelling - .env.prod, .env.backup - ship its secrets in a
    layer of an image pushed to the registry."""
    patterns = _patterns()

    assert "**/.env*" in patterns
    assert not [pattern for pattern in patterns if pattern.startswith("!")]


@pytest.mark.parametrize(
    "directory", ["backups/", "infra/nginx/certs/", "infra/ansible/", ".github/"]
)
def test_a_server_build_leaves_its_own_secrets_out(directory: str) -> None:
    """`make deploy-prod` builds in the server's checkout, next to the database
    dumps and the TLS key. An operator's checkout holds the Ansible inventory."""
    assert directory in _patterns()
