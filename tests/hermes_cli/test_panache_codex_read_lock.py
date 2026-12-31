"""Reading the Codex login waits for the auth store as long as a token refresh may hold it."""

import json
from contextlib import contextmanager

import pytest

import hermes_cli.auth as auth_mod
from hermes_cli.auth_constants import AUTH_LOCK_TIMEOUT_SECONDS


@pytest.fixture
def lock_waits(tmp_path, monkeypatch):
    """A Codex login on disk, and the wait each auth store lock was asked for."""
    home = tmp_path / "hermes"
    home.mkdir()
    (home / "auth.json").write_text(json.dumps({
        "version": 1,
        "providers": {"openai-codex": {"tokens": {"access_token": "access", "refresh_token": "refresh"}}},
    }))
    monkeypatch.setenv("HERMES_HOME", str(home))
    waits = []

    @contextmanager
    def recording_lock(timeout_seconds=AUTH_LOCK_TIMEOUT_SECONDS, *, target_path=None):
        waits.append(timeout_seconds)
        yield

    monkeypatch.setattr(auth_mod, "_auth_store_lock", recording_lock)
    return waits


@pytest.mark.parametrize("refresh_timeout", [None, "40"])
def test_read_outlasts_a_refresh_holding_the_lock(lock_waits, monkeypatch, refresh_timeout):
    if refresh_timeout is None:
        monkeypatch.delenv("HERMES_CODEX_REFRESH_TIMEOUT_SECONDS", raising=False)
    else:
        monkeypatch.setenv("HERMES_CODEX_REFRESH_TIMEOUT_SECONDS", refresh_timeout)

    assert auth_mod._read_codex_tokens()["tokens"]["access_token"] == "access"

    refresh_seconds = float(refresh_timeout or 20)
    assert len(lock_waits) == 1
    assert lock_waits[0] >= max(AUTH_LOCK_TIMEOUT_SECONDS, refresh_seconds + 5.0)


def test_read_inside_a_held_lock_takes_none(lock_waits):
    auth_mod._read_codex_tokens(_lock=False)

    assert lock_waits == []
