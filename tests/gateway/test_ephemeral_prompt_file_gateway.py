"""The gateway resolves its ephemeral system prompt through the same file helper as the CLI."""

from __future__ import annotations

import pytest

import gateway.run as gateway_run
from gateway.config import Platform
from gateway.run import GatewayRunner
from hermes_cli.personality import EPHEMERAL_PROMPT_FILE_ENV, EphemeralPromptFileError


@pytest.fixture
def runner(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text("agent:\n  system_prompt: FROM-CONFIG\n")
    monkeypatch.setattr(gateway_run, "_hermes_home", home)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv(EPHEMERAL_PROMPT_FILE_ENV, raising=False)
    monkeypatch.delenv("HERMES_EPHEMERAL_SYSTEM_PROMPT", raising=False)
    runner = object.__new__(GatewayRunner)
    runner.config = None
    return runner


def _prompt(runner):
    return runner._get_system_prompt_for_channel(Platform.TELEGRAM, "c")


def test_unset_keeps_env_then_config(runner, monkeypatch):
    assert _prompt(runner) == "FROM-CONFIG"
    monkeypatch.setenv("HERMES_EPHEMERAL_SYSTEM_PROMPT", "FROM-ENV")
    assert _prompt(runner) == "FROM-ENV"


def test_file_wins_and_is_used_byte_for_byte(runner, tmp_path, monkeypatch):
    raw = ("  brief ✓\n" * 25_000).encode()  # > 200 KB, edge whitespace kept
    path = tmp_path / "brief.txt"
    path.write_bytes(raw)
    monkeypatch.setenv(EPHEMERAL_PROMPT_FILE_ENV, str(path))
    monkeypatch.setenv("HERMES_EPHEMERAL_SYSTEM_PROMPT", "FROM-ENV")
    assert _prompt(runner).encode() == raw


@pytest.mark.parametrize("content", [None, b"", b"\xff\xfe"])
def test_unusable_file_raises_without_fallback(runner, tmp_path, monkeypatch, content):
    path = tmp_path / "brief.txt"
    if content is not None:
        path.write_bytes(content)
    monkeypatch.setenv(EPHEMERAL_PROMPT_FILE_ENV, str(path))
    monkeypatch.setenv("HERMES_EPHEMERAL_SYSTEM_PROMPT", "FROM-ENV")
    with pytest.raises(EphemeralPromptFileError, match=EPHEMERAL_PROMPT_FILE_ENV):
        _prompt(runner)


@pytest.mark.parametrize("value", ["", "  "])
def test_set_but_blank_variable_raises_without_fallback(runner, monkeypatch, value):
    monkeypatch.setenv(EPHEMERAL_PROMPT_FILE_ENV, value)
    monkeypatch.setenv("HERMES_EPHEMERAL_SYSTEM_PROMPT", "FROM-ENV")
    with pytest.raises(EphemeralPromptFileError, match=EPHEMERAL_PROMPT_FILE_ENV):
        _prompt(runner)
