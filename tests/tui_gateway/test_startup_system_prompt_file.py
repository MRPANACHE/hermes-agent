"""The TUI server's startup prompt comes from HERMES_EPHEMERAL_SYSTEM_PROMPT_FILE when set, failing closed."""

import pytest

from hermes_cli.personality import EPHEMERAL_PROMPT_FILE_ENV, EphemeralPromptFileError
from tui_gateway import server

CFG = {"agent": {"system_prompt": "FROM-CONFIG"}}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv(EPHEMERAL_PROMPT_FILE_ENV, raising=False)
    monkeypatch.delenv("HERMES_TUI_SKILLS", raising=False)


def test_unset_keeps_config():
    assert server._startup_system_prompt(CFG, "t") == "FROM-CONFIG"


def test_file_wins_over_config(tmp_path, monkeypatch):
    path = tmp_path / "brief.txt"
    path.write_text("FROM-FILE")
    monkeypatch.setenv(EPHEMERAL_PROMPT_FILE_ENV, str(path))
    assert server._startup_system_prompt(CFG, "t") == "FROM-FILE"


@pytest.mark.parametrize("value", ["", "  ", "/nonexistent/brief.txt"])
def test_unusable_file_raises_without_config_fallback(monkeypatch, value):
    monkeypatch.setenv(EPHEMERAL_PROMPT_FILE_ENV, value)
    with pytest.raises(EphemeralPromptFileError, match=EPHEMERAL_PROMPT_FILE_ENV):
        server._startup_system_prompt(CFG, "t")
