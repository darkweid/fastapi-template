import io

import pytest

from scripts.ops.docs_only_change import (
    changes_are_documentation_only,
    is_documentation,
    main,
)


def test_a_code_path_alongside_documentation_still_counts_as_code() -> None:
    """A job skipped through `if:` counts as a passed required check, so a wrong `true` merges
    untested code under a green PR."""
    assert not changes_are_documentation_only(["README.md", "src/note/routers.py"])


def test_an_empty_change_set_counts_as_code() -> None:
    """An unusable base, as after a force push, produces no diff at all."""
    assert not changes_are_documentation_only([])


def test_a_workflow_edit_counts_as_code() -> None:
    assert not changes_are_documentation_only([".github/workflows/_ci.yml"])


def test_the_tracked_documentation_surface_counts_as_documentation() -> None:
    assert changes_are_documentation_only(
        [
            "README.md",
            "docs/readme/bootstrap.md",
            "tests/TEST_GUIDE.md",
            "infra/ansible/README.md",
            "LICENSE",
        ]
    )


def test_a_non_markdown_file_under_docs_counts_as_documentation() -> None:
    """.dockerignore keeps docs/ out of the image, and nothing imports it."""
    assert is_documentation("docs/src/user/auth/example.py")


def test_the_documentation_directory_boundary_is_the_slash() -> None:
    """Without the slash of `docs/` the code of a sibling directory becomes documentation."""
    assert not is_documentation("docs")
    assert not is_documentation("docs-site/app.py")
    assert not is_documentation("docsrc/conf.py")


def test_the_markdown_suffix_is_case_sensitive() -> None:
    assert not is_documentation("README.MD")
    assert not is_documentation("guide.markdown")


def test_the_stdin_contract_is_the_bare_lowercase_literal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The composite action compares the output with `true`; `True` would never match."""
    monkeypatch.setattr("sys.stdin", io.StringIO("  README.md  \n\ndocs/a.md\n"))

    assert main() == 0
    assert capsys.readouterr().out == "true\n"


def test_empty_stdin_answers_false(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An empty diff arrives as one blank line."""
    monkeypatch.setattr("sys.stdin", io.StringIO("\n"))

    assert main() == 0
    assert capsys.readouterr().out == "false\n"
