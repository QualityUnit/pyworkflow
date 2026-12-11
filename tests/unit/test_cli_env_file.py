"""The .env helper that stores generated credentials for the local Docker stack."""

import stat

import pytest

from pyworkflow.cli.utils.env_file import (
    EnvFileError,
    ensure_env_secrets,
    generate_secret,
    read_env_file,
)


def _mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_generate_secret_is_random_and_url_safe():
    first, second = generate_secret(), generate_secret()
    assert first != second
    assert len(first) == 64
    assert all(c in "0123456789abcdef" for c in first)


def test_creates_new_file_with_mode_0600(tmp_path):
    path = tmp_path / ".env"
    values = ensure_env_secrets(path, ["A_PASSWORD", "B_PASSWORD"])

    assert _mode(path) == 0o600
    assert read_env_file(path) == values
    assert values["A_PASSWORD"] != values["B_PASSWORD"]


def test_reuses_existing_values(tmp_path):
    path = tmp_path / ".env"
    first = ensure_env_secrets(path, ["A_PASSWORD"])
    second = ensure_env_secrets(path, ["A_PASSWORD"])
    assert first == second


def test_provided_value_is_used_for_new_key(tmp_path):
    path = tmp_path / ".env"
    values = ensure_env_secrets(path, ["A_PASSWORD"], provided={"A_PASSWORD": "typed"})
    assert values == {"A_PASSWORD": "typed"}


def test_appends_missing_keys_without_touching_existing_content(tmp_path):
    path = tmp_path / ".env"
    original = '# mine\nexport APP_KEY="x y"\nA_PASSWORD=kept'
    path.write_text(original)
    path.chmod(0o644)

    values = ensure_env_secrets(path, ["A_PASSWORD", "B_PASSWORD"])

    text = path.read_text()
    assert text.startswith(original + "\n")
    assert values["A_PASSWORD"] == "kept"
    assert read_env_file(path)["B_PASSWORD"] == values["B_PASSWORD"]
    assert read_env_file(path)["APP_KEY"] == "x y"
    assert _mode(path) == 0o600


def test_asks_before_adding_to_existing_file(tmp_path):
    path = tmp_path / ".env"
    path.write_text("APP_KEY=1\n")
    questions = []

    with pytest.raises(EnvFileError):
        ensure_env_secrets(path, ["A_PASSWORD"], confirm=lambda q: questions.append(q) or False)

    assert questions
    assert path.read_text() == "APP_KEY=1\n"


def test_does_not_replace_existing_value_without_confirmation(tmp_path):
    path = tmp_path / ".env"
    path.write_text("A_PASSWORD=old\n")

    non_interactive = ensure_env_secrets(path, ["A_PASSWORD"], provided={"A_PASSWORD": "new"})
    declined = ensure_env_secrets(
        path, ["A_PASSWORD"], provided={"A_PASSWORD": "new"}, confirm=lambda _q: False
    )

    assert non_interactive["A_PASSWORD"] == declined["A_PASSWORD"] == "old"
    assert path.read_text() == "A_PASSWORD=old\n"


def test_replaces_existing_value_when_confirmed(tmp_path):
    path = tmp_path / ".env"
    path.write_text("APP_KEY=1\nA_PASSWORD=old\n")

    values = ensure_env_secrets(
        path, ["A_PASSWORD"], provided={"A_PASSWORD": "new"}, confirm=lambda _q: True
    )

    assert values == {"A_PASSWORD": "new"}
    assert path.read_text() == "APP_KEY=1\nA_PASSWORD=new\n"
    assert _mode(path) == 0o600


def test_refuses_symlink(tmp_path):
    target = tmp_path / "elsewhere"
    target.write_text("")
    link = tmp_path / ".env"
    link.symlink_to(target)

    with pytest.raises(EnvFileError):
        ensure_env_secrets(link, ["A_PASSWORD"])
    assert target.read_text() == ""


def test_existing_world_readable_file_is_made_private(tmp_path):
    path = tmp_path / ".env"
    path.write_text("A_PASSWORD=abc\n")
    path.chmod(0o644)

    assert ensure_env_secrets(path, ["A_PASSWORD"]) == {"A_PASSWORD": "abc"}
    assert _mode(path) == 0o600


@pytest.mark.parametrize(
    "text, expected",
    [
        ("﻿A_PASSWORD=abc\n", "abc"),
        ("A_PASSWORD=abc # comment\n", "abc"),
        ("A_PASSWORD='abc'\n", "abc"),
        ('A_PASSWORD="abc"\n', "abc"),
        ("export A_PASSWORD=abc\n", "abc"),
    ],
)
def test_reads_values_like_docker_compose(tmp_path, text, expected):
    path = tmp_path / ".env"
    path.write_text(text, encoding="utf-8")
    assert read_env_file(path)["A_PASSWORD"] == expected


@pytest.mark.parametrize("value", ["has space", "dollar$sign", "quote'", "at@sign", "hash#"])
def test_refuses_unsafe_provided_value(tmp_path, value):
    path = tmp_path / ".env"
    with pytest.raises(EnvFileError):
        ensure_env_secrets(path, ["A_PASSWORD"], provided={"A_PASSWORD": value})
    assert not path.exists()


def test_validate_secret_input():
    from pyworkflow.cli.utils.env_file import validate_secret_input

    assert validate_secret_input("") is True
    assert validate_secret_input("Good-pass_1.~") is True
    assert validate_secret_input("bad pass") is not True


def test_later_empty_assignment_counts_as_missing(tmp_path):
    """docker compose uses the last assignment, so a trailing empty one hides a value."""
    path = tmp_path / ".env"
    path.write_text("DASHBOARD_API_TOKEN=" + "a" * 64 + "\nDASHBOARD_API_TOKEN=\n")

    values = ensure_env_secrets(path, ["DASHBOARD_API_TOKEN"])

    assert values["DASHBOARD_API_TOKEN"]
    assert read_env_file(path)["DASHBOARD_API_TOKEN"] == values["DASHBOARD_API_TOKEN"]
