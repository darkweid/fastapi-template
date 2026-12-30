import ipaddress
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys

import pytest

from scripts.ops import init_project
from scripts.ops.check_env import (
    PLACEHOLDER_MARKER,
    TEMPLATE_PROJECT_NAME,
    parse_env,
)
from scripts.ops.init_project import (
    COMPOSE_FILE,
    DEFAULT_SUBNET,
    EDITED_FILES,
    ENV_EXAMPLE_FILE,
    IPV6_ADDRESS_COUNTS,
    NAME_PREFIX,
    NAME_PREFIX_COUNTS,
    PASSWORD_KEYS,
    SECRET_KEY_SUFFIX,
    SUBNET_ADDRESS_COUNTS,
    InitError,
    Options,
    build_env,
    env_hints,
    format_report,
    gateway_address,
    ipv6_subnet,
    main,
    parse_subnet,
    pending_before_deploy,
    plan_edits,
    run,
    trusted_proxy_range,
    validate_name,
    validate_title,
)
from src.main.config import SECRET_MIN_LENGTH

REPO_ROOT = Path(__file__).resolve().parents[4]
EXAMPLE_TEXT = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
# Files that name a template- string or a default-subnet address without being
# something the script renames: prose, the script and this test, and a
# User-Agent string.
NOT_RENAMED = (
    "scripts/ops/init_project.py",
    "tests/unit/scripts/ops/test_init_project.py",
    "tests/unit/src/core/http/test_http_client.py",
    # The init-project CI step greps the renamed clone for leftovers.
    ".github/workflows/_ci.yml",
)


def _options(
    name: str = "myapp",
    title: str | None = None,
    subnet: str | None = None,
    dry_run: bool = False,
) -> Options:
    return Options(name=name, title=title, subnet=parse_subnet(subnet), dry_run=dry_run)


def _is_initialized(root: Path) -> bool:
    compose = (root / COMPOSE_FILE).read_text(encoding="utf-8")
    return f"\nname: {TEMPLATE_PROJECT_NAME}\n" not in compose


@pytest.fixture
def template_files(tmp_path: Path) -> Path:
    # The script stays in a fork after it ran; the fork's files no longer hold
    # the names these tests rename, and failing on that would break the fork's
    # suite for good.
    if _is_initialized(REPO_ROOT):
        pytest.skip("this checkout already ran init-project")
    for relative in EDITED_FILES:
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / relative, target)
    return tmp_path


@pytest.mark.parametrize("name", ["myapp", "my-app", "a1", "shop-v2-api", "a" * 30])
def test_valid_names(name: str) -> None:
    assert validate_name(name) == name


@pytest.mark.parametrize(
    "name",
    [
        "",
        "a",
        "MyApp",
        "my_app",
        "my-",
        "-my",
        "my--app",
        "1app",
        "my app",
        "a" * 31,
        "my-template",
        "templates",
    ],
)
def test_name_rules(name: str) -> None:
    """Every name becomes a container, volume and network prefix; `my-` would
    produce `my--postgres`, and a name holding `template` defeats the
    already-initialized check on the next run."""
    with pytest.raises(InitError):
        validate_name(name)


def test_blank_subnet_keeps_the_default() -> None:
    assert parse_subnet(None) == DEFAULT_SUBNET
    assert parse_subnet("") == DEFAULT_SUBNET


@pytest.mark.parametrize("text", ["10.42.7.0/24", "172.20.5.0/24", "192.168.77.0/24"])
def test_private_slash_24_subnets_are_accepted(text: str) -> None:
    assert parse_subnet(text) == ipaddress.IPv4Network(text)


@pytest.mark.parametrize(
    "text",
    [
        "10.1.2.5/24",  # host bits set
        "10.1.0.0/16",  # not a /24
        "8.8.8.0/24",  # public
        "172.17.3.0/24",  # docker0
        "fd00::/64",  # IPv6
        "not-a-network",
    ],
)
def test_subnet_rules(text: str) -> None:
    with pytest.raises(InitError):
        parse_subnet(text)


def test_title_is_optional() -> None:
    assert validate_title(None) is None
    assert validate_title("") is None
    assert validate_title("Shop API #2") == "Shop API #2"


@pytest.mark.parametrize(
    "title",
    [
        'Say "hi"',
        "back\\slash",
        "cost $HOME",
        "run `id`",
        "line\nbreak",
        "tab\there",
        "next\x85line",
        "line separator",
        "no\xa0break",
        "   ",
    ],
)
def test_title_rules(title: str) -> None:
    """The title lands inside double quotes in a dotenv file, where compose
    interpolates `$` and a quote or backslash ends or escapes the value; a
    Unicode line break splits the line for any reader that honours it, and a
    blank title is an empty Swagger heading."""
    with pytest.raises(InitError):
        validate_title(title)


def test_rename_leaves_no_template_name(template_files: Path) -> None:
    planned = plan_edits(template_files, _options())

    for relative, text in planned.items():
        assert "fastapi-template" not in text, relative
        assert "template-" not in text, relative
    compose = planned[COMPOSE_FILE]
    assert "\nname: myapp\n" in compose
    assert "container_name: myapp-postgres" in compose
    assert "    name: myapp-network\n" in compose
    assert "  app-network:\n" in compose
    assert "myapp-test-$$$$" in planned["Makefile"]
    assert "\nJWT_ISSUER=myapp\nJWT_AUDIENCE=myapp\n" in planned[ENV_EXAMPLE_FILE]


def test_default_subnet_leaves_the_ipv4_addresses_alone(template_files: Path) -> None:
    planned = plan_edits(template_files, _options())

    assert "subnet: 172.30.0.0/24" in planned[COMPOSE_FILE]
    assert '"172.30.0.128/25"' in planned["src/main/config.py"]
    assert "deny 172.30.0.1;" in planned["infra/nginx/proxy.inc"]


def test_every_project_gets_an_ipv6_subnet_of_its_own(template_files: Path) -> None:
    """Docker refuses a second network on a subnet the host already uses, so two
    forks with the template's IPv6 subnet could not run side by side."""
    planned = plan_edits(template_files, _options())
    subnet = ipv6_subnet("myapp")
    trusted = trusted_proxy_range(subnet)

    assert subnet != ipv6_subnet("other")
    assert subnet.prefixlen == 64
    assert subnet.subnet_of(ipaddress.IPv6Network("fd00::/8"))
    assert trusted.subnet_of(subnet)
    assert gateway_address(subnet) not in trusted
    compose = planned[COMPOSE_FILE]
    assert f"subnet: {subnet}\n" in compose
    assert f"gateway: {subnet.network_address + 1}\n" in compose
    assert f"ip_range: {trusted}\n" in compose
    assert f'"{trusted}"' in planned["src/main/config.py"]
    assert f'"{trusted}"]\n' in planned[ENV_EXAMPLE_FILE]
    assert f"deny {subnet.network_address + 1};" in planned["infra/nginx/proxy.inc"]
    for text in planned.values():
        assert "fd2b:584c:9394" not in text


def test_subnet_moves_every_value_that_names_it(template_files: Path) -> None:
    planned = plan_edits(template_files, _options(subnet="10.42.7.0/24"))

    compose = planned[COMPOSE_FILE]
    assert "subnet: 10.42.7.0/24" in compose
    assert "gateway: 10.42.7.1\n" in compose
    assert "ip_range: 10.42.7.128/25" in compose
    assert '"10.42.7.128/25"' in planned["src/main/config.py"]
    assert (
        'TRUST_PROXY_HOSTS=["127.0.0.1","::1","10.42.7.128/25",'
        '"fdc1:b702:4794:0:8000::/65"]' in planned[".env.example"]
    )
    assert "10.42.7.1 and" in planned[".env.example"]
    assert "deny 10.42.7.1;" in planned["infra/nginx/proxy.inc"]
    for text in planned.values():
        assert "172.30.0." not in text


def test_title_becomes_the_example_project_name(template_files: Path) -> None:
    planned = plan_edits(template_files, _options(title="Shop API #2"))

    assert '\nPROJECT_NAME="Shop API #2"\n' in "\n" + planned[".env.example"]


def test_drifted_count_fails_before_writing(template_files: Path) -> None:
    """A template- name added to a file the script edits must stop the run, or
    the fork keeps one container or volume colliding with every other fork."""
    compose = template_files / COMPOSE_FILE
    compose.write_text(compose.read_text() + "# template-extra\n")

    with pytest.raises(InitError, match="infra/docker-compose.yml"):
        plan_edits(template_files, _options())


def test_a_missing_edited_file_is_a_refusal(template_files: Path) -> None:
    (template_files / "infra/nginx/proxy.inc").unlink()

    with pytest.raises(InitError, match="infra/nginx/proxy.inc"):
        plan_edits(template_files, _options())


def _files_naming(root: Path, pattern: str) -> set[str]:
    listed = subprocess.run(
        ["git", "-C", str(root), "grep", "-l", "-F", "-e", pattern],
        capture_output=True,
        text=True,
        check=False,
    )
    return {
        path
        for path in listed.stdout.splitlines()
        if not path.startswith("docs/")
        and not path.endswith(".md")
        and path not in NOT_RENAMED
    }


def test_every_file_naming_the_template_is_one_the_script_edits() -> None:
    """A template- name or a default-subnet address added to a file outside
    the count tables survives the rename unnoticed; this fails in `make test`
    instead of in the init-project CI step."""
    if _is_initialized(REPO_ROOT):
        pytest.skip("this checkout already ran init-project")

    assert _files_naming(REPO_ROOT, NAME_PREFIX) == set(NAME_PREFIX_COUNTS)
    assert _files_naming(REPO_ROOT, "172.30.0.") == set(SUBNET_ADDRESS_COUNTS)
    assert _files_naming(REPO_ROOT, "fd2b:584c:9394") == set(IPV6_ADDRESS_COUNTS)


def _parsed(text: str, tmp_path: Path) -> dict[str, str]:
    path = tmp_path / "generated.env"
    path.write_text(text, encoding="utf-8")
    return parse_env(path)


def _problem_keys(problems: list[str] | tuple[str, ...]) -> set[str]:
    return {re.split(r"[\s=:,]", problem, maxsplit=1)[0] for problem in problems}


def test_env_gets_distinct_secrets_and_passwords(tmp_path: Path) -> None:
    """Sharing one value across purposes lets a token minted for one pass the
    check of another; CSRF_SECRET_KEY is outside the startup validator's reach.
    The secrets are found by suffix, so a new realm's keys are filled too."""
    env = _parsed(build_env(EXAMPLE_TEXT), tmp_path)
    secret_keys = {key for key in env if key.endswith(SECRET_KEY_SUFFIX)}

    assert {
        "JWT_USER_SECRET_KEY",
        "JWT_USER_VERIFY_SECRET_KEY",
        "JWT_USER_RESET_PASSWORD_SECRET_KEY",
        "CSRF_SECRET_KEY",
    } <= secret_keys
    generated = [env[key] for key in (*sorted(secret_keys), *PASSWORD_KEYS)]
    assert len(set(generated)) == len(generated)
    for value in generated:
        assert len(value) >= SECRET_MIN_LENGTH
        assert value.isascii()
        assert PLACEHOLDER_MARKER not in value


def test_a_new_secret_key_in_the_example_is_generated(tmp_path: Path) -> None:
    example = EXAMPLE_TEXT + "JWT_STAFF_SECRET_KEY=example-staff-secret-not-real\n"

    env = _parsed(build_env(example), tmp_path)

    assert PLACEHOLDER_MARKER not in env["JWT_STAFF_SECRET_KEY"]


def test_a_fresh_env_lists_only_what_a_person_has_to_fill(
    template_files: Path,
) -> None:
    """A generated secret in the list would send the reader to replace it, and a value
    would put it on the terminal."""
    example = plan_edits(template_files, _options())[ENV_EXAMPLE_FILE]
    text = build_env(example)

    pending = pending_before_deploy(example, text)

    assert _problem_keys(pending) == {
        "CORS_ALLOWED_ORIGINS",
        "EMAIL_FROM_NAME",
        "EMAIL_PASSWORD",
        "EMAIL_USER",
        "PUBLIC_BASE_URL",
        "RESOURCE_PROFILE",
        "SENTRY_DSN",
    }
    assert PLACEHOLDER_MARKER not in " ".join(pending)


@pytest.mark.parametrize(
    ("setting", "value", "key"),
    [
        ("S3_ENABLED", "true", "S3_SECRET_ACCESS_KEY"),
        ("PUBLIC_BASE_URL", "http://[::]:3000", "PUBLIC_BASE_URL"),
        (
            "CORS_ALLOWED_ORIGINS",
            '["http://app.localhost:3000"]',
            "CORS_ALLOWED_ORIGINS",
        ),
        ("EMAIL_FROM_ADDRESS", "Shop", "EMAIL_FROM_ADDRESS"),
        ("EMAIL_FROM_NAME", "$Shop", "EMAIL_FROM_NAME"),
    ],
)
def test_the_pending_list_is_the_deploy_gates_own(
    setting: str, value: str, key: str
) -> None:
    """A fork may edit .env.example first; a second copy of the rules missed these."""
    example, found = re.subn(
        rf"^{setting}=.*$", f"{setting}={value}", EXAMPLE_TEXT, flags=re.MULTILINE
    )
    assert found == 1

    pending = pending_before_deploy(example, build_env(example))

    assert key in _problem_keys(pending)


def test_env_keeps_every_example_key(tmp_path: Path) -> None:
    """check_env.py fails a deploy on any .env.example key missing from .env."""
    text = build_env(EXAMPLE_TEXT)

    assert _parsed(text, tmp_path).keys() == _parsed(EXAMPLE_TEXT, tmp_path).keys()


def test_hints_name_what_an_existing_env_needs() -> None:
    options = Options(
        name="myapp", title="Shop", subnet=parse_subnet("10.42.7.0/24"), dry_run=False
    )

    assert env_hints(options) == (
        "JWT_ISSUER=myapp",
        "JWT_AUDIENCE=myapp",
        'PROJECT_NAME="Shop"',
        'TRUST_PROXY_HOSTS=["127.0.0.1","::1","10.42.7.128/25","fdc1:b702:4794:0:8000::/65"]',
    )
    assert env_hints(
        Options(name="myapp", title=None, subnet=DEFAULT_SUBNET, dry_run=False)
    ) == (
        "JWT_ISSUER=myapp",
        "JWT_AUDIENCE=myapp",
        'TRUST_PROXY_HOSTS=["127.0.0.1","::1","172.30.0.128/25","fdc1:b702:4794:0:8000::/65"]',
    )


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def _commit(root: Path, *args: str) -> None:
    _git(
        root,
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        "-c",
        "core.hooksPath=/dev/null",
        "commit",
        "--quiet",
        *args,
    )


@pytest.fixture
def template_repo(template_files: Path) -> Path:
    _git(template_files, "init", "--quiet")
    _git(template_files, "add", "--all")
    _commit(template_files, "-m", "template")
    return template_files


def _raise_no_space(*args: object) -> None:
    raise OSError(28, "No space left on device")


def _snapshot(root: Path) -> dict[str, bytes]:
    return {path: (root / path).read_bytes() for path in EDITED_FILES}


def test_run_writes_the_planned_files_and_env(template_repo: Path) -> None:
    report = run(template_repo, _options(title="Shop", subnet="10.42.7.0/24"))

    assert report.env_created
    assert "infra/nginx/proxy.inc" in report.edited
    assert "deny 10.42.7.1;" in (template_repo / "infra/nginx/proxy.inc").read_text()
    env = parse_env(template_repo / ".env")
    assert env["PROJECT_NAME"] == "Shop"
    assert (
        env["TRUST_PROXY_HOSTS"]
        == '["127.0.0.1","::1","10.42.7.128/25","fdc1:b702:4794:0:8000::/65"]'
    )
    assert "PUBLIC_BASE_URL" in _problem_keys(report.pending)


def test_run_keeps_file_modes_and_hides_env(template_repo: Path) -> None:
    """deploy.sh is executed by path, so a rewrite that drops its exec bit
    breaks every deploy; .env holds every secret the stack has."""
    run(template_repo, _options())

    assert os.access(template_repo / "infra/deploy/deploy.sh", os.X_OK)
    assert stat.S_IMODE((template_repo / ".env").stat().st_mode) == 0o600


def test_env_symlink_is_refused(template_repo: Path) -> None:
    """A dangling .env symlink reads as absent, and writing through it would
    put the secrets wherever it points."""
    (template_repo / ".env").symlink_to(template_repo / "elsewhere.env")
    before = _snapshot(template_repo)

    with pytest.raises(InitError, match=r"\.env"):
        run(template_repo, _options())
    assert _snapshot(template_repo) == before
    assert not (template_repo / "elsewhere.env").exists()


def test_a_write_failing_midway_keeps_the_marker(template_repo: Path) -> None:
    """The compose project name is what marks a checkout as initialized; it is
    written last, so a run that failed halfway can be reset and run again."""
    deploy = template_repo / "infra/deploy"
    deploy.chmod(0o555)
    try:
        with pytest.raises(InitError, match="git checkout"):
            run(template_repo, _options())
    finally:
        deploy.chmod(0o755)

    compose = (template_repo / COMPOSE_FILE).read_text(encoding="utf-8")
    assert f"\nname: {TEMPLATE_PROJECT_NAME}\n" in compose


def test_a_failed_env_write_leaves_no_env(
    template_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A truncated .env reads as the developer's own on the next run, which
    then keeps it instead of generating the secrets it lacks."""
    real_open, real_fdopen = os.open, os.fdopen
    env_descriptors: set[int] = set()

    def recording_open(path: object, *args: object, **kwargs: object) -> int:
        descriptor = real_open(path, *args, **kwargs)
        if Path(str(path)).name == ".env":
            env_descriptors.add(descriptor)
        return descriptor

    def failing_fdopen(descriptor: int, *args: object, **kwargs: object):
        stream = real_fdopen(descriptor, *args, **kwargs)
        if descriptor in env_descriptors:
            stream.write = _raise_no_space  # type: ignore[method-assign]
        return stream

    monkeypatch.setattr(init_project.os, "open", recording_open)
    monkeypatch.setattr(init_project.os, "fdopen", failing_fdopen)

    with pytest.raises(InitError, match="git checkout"):
        run(template_repo, _options())
    assert not (template_repo / ".env").exists()


def test_a_failed_compose_write_removes_the_new_env(
    template_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """.env is untracked, so the `git checkout` the error suggests leaves it,
    and the rerun would keep it while the compose file still says template."""
    real_replace = init_project._replace_file

    def failing_replace(target: Path, text: str) -> None:
        if target.name == Path(COMPOSE_FILE).name:
            _raise_no_space()
        real_replace(target, text)

    monkeypatch.setattr(init_project, "_replace_file", failing_replace)

    with pytest.raises(InitError, match="git checkout"):
        run(template_repo, _options())
    assert not (template_repo / ".env").exists()


def test_a_missing_git_binary_is_a_refusal(
    template_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(template_repo / "no-such-bin"))

    with pytest.raises(InitError, match="git"):
        run(template_repo, _options())


def test_second_run_is_refused_and_changes_nothing(template_repo: Path) -> None:
    run(template_repo, _options())
    _commit(template_repo, "-am", "init")
    before = _snapshot(template_repo)

    with pytest.raises(InitError, match="already initialized"):
        run(template_repo, _options(name="other"))
    assert _snapshot(template_repo) == before


def test_uncommitted_changes_in_an_edited_file_are_refused(
    template_repo: Path,
) -> None:
    proxy = template_repo / "infra/nginx/proxy.inc"
    proxy.write_text(proxy.read_text() + "# local edit\n")

    with pytest.raises(InitError, match="infra/nginx/proxy.inc"):
        run(template_repo, _options())


def test_outside_a_git_work_tree_is_refused(template_files: Path) -> None:
    with pytest.raises(InitError, match="git"):
        run(template_files, _options())


def test_dry_run_writes_nothing(template_repo: Path) -> None:
    before = _snapshot(template_repo)

    report = run(template_repo, _options(subnet="10.42.7.0/24", dry_run=True))

    assert report.dry_run
    assert set(report.edited) == set(EDITED_FILES)
    assert _snapshot(template_repo) == before
    assert not (template_repo / ".env").exists()


def test_existing_env_is_left_alone_and_hints_are_printed(
    template_repo: Path,
) -> None:
    (template_repo / ".env").write_text("PROJECT_NAME=mine\n")

    report = run(template_repo, _options(title="Shop", subnet="10.42.7.0/24"))

    assert (template_repo / ".env").read_text() == "PROJECT_NAME=mine\n"
    assert not report.env_created
    assert report.pending == ()
    output = format_report(report)
    assert 'PROJECT_NAME="Shop"' in output
    assert "10.42.7.128/25" in output


def test_main_reports_a_refusal_with_exit_code_1(
    template_files: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(["--name", "Bad_Name", "--root", str(template_files)])

    assert code == 1
    assert "NAME must be" in capsys.readouterr().err


@pytest.mark.parametrize("start", ["script", "module"])
def test_both_ways_to_start_reach_the_gate(template_repo: Path, start: str) -> None:
    """`make init-project` runs the file by path, where `scripts` is not importable."""
    if start == "script":
        command = [str(REPO_ROOT / "scripts/ops/init_project.py")]
        directory = template_repo
    else:
        command = ["-m", "scripts.ops.init_project"]
        directory = REPO_ROOT

    result = subprocess.run(
        [sys.executable, "-E", *command]
        + ["--name", "myapp", "--root", str(template_repo)],
        cwd=directory,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "RESOURCE_PROFILE is empty" in result.stdout
    env = parse_env(template_repo / ".env")
    assert env["POSTGRES_PASSWORD"] not in result.stdout
