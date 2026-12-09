"""``HERMES_EPHEMERAL_SYSTEM_PROMPT_FILE``: the CLI reads its ephemeral system prompt from a file.

An env-var prompt is capped by the OS limit on one ``execve`` string (~128 KiB on Linux); a caller
with a larger prompt names a file instead. File set => file only (no fallback); file unset =>
exactly the old env var / config behaviour. One-shot runs print a SHA-256 receipt on stderr.
"""

from __future__ import annotations

import hashlib
import os
from types import SimpleNamespace

import pytest

import cli
from hermes_cli.cli_init_mixin import CLIInitMixin
from hermes_cli.personality import (
    EPHEMERAL_PROMPT_FILE_ENV,
    EphemeralPromptFileError,
    load_ephemeral_prompt_file,
)

RECEIPT = "ephemeral_system_prompt_sha256: "


def _write(tmp_path, data: bytes, name="brief.txt"):
    path = tmp_path / name
    path.write_bytes(data)
    return path


def _init_prompt(monkeypatch, config=None):
    """Run the real prompt initialisation on a bare CLI shell and return it."""
    monkeypatch.setattr(cli, "CLI_CONFIG", config or {"agent": {}}, raising=False)
    shell = CLIInitMixin.__new__(CLIInitMixin)
    shell.model = "fixture-model"
    shell._init_prompt_and_reasoning(None)
    return shell


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(EPHEMERAL_PROMPT_FILE_ENV, raising=False)
    monkeypatch.delenv("HERMES_EPHEMERAL_SYSTEM_PROMPT", raising=False)


def test_only_an_absent_variable_means_no_file():
    assert load_ephemeral_prompt_file() is None


@pytest.mark.parametrize("value", ["", " ", "\t\n"])
def test_set_but_blank_variable_fails_closed(monkeypatch, value):
    """A variable that is present but names no file is an error, never "feature off"."""
    monkeypatch.setenv(EPHEMERAL_PROMPT_FILE_ENV, value)
    monkeypatch.setenv("HERMES_EPHEMERAL_SYSTEM_PROMPT", "from env")
    with pytest.raises(EphemeralPromptFileError) as exc:
        _init_prompt(monkeypatch, {"agent": {"system_prompt": "from config"}})
    assert str(exc.value).startswith(f"{EPHEMERAL_PROMPT_FILE_ENV}={value}: ")
    assert "set but names no file" in str(exc.value)


def test_cli_start_exits_2_on_set_but_empty_variable(monkeypatch, capsys):
    monkeypatch.setenv(EPHEMERAL_PROMPT_FILE_ENV, "")
    with pytest.raises(SystemExit) as exc:
        cli._build_cli_from_args(None, ["terminal"], None, None, None, None, None, None, False, False,
                                 None, False, False, False, None)
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert captured.err.startswith(f"Error: {EPHEMERAL_PROMPT_FILE_ENV}=: ")
    assert captured.out == ""


def test_unset_keeps_env_var_then_config_behaviour(monkeypatch):
    shell = _init_prompt(monkeypatch, {"agent": {"system_prompt": "from config"}})
    assert (shell.system_prompt, shell.ephemeral_prompt_file_sha256) == ("from config", None)
    monkeypatch.setenv("HERMES_EPHEMERAL_SYSTEM_PROMPT", "from env")
    shell = _init_prompt(monkeypatch, {"agent": {"system_prompt": "from config"}})
    assert (shell.system_prompt, shell.ephemeral_prompt_file_sha256) == ("from env", None)


def test_file_content_is_used_byte_for_byte_and_wins_over_env_and_config(tmp_path, monkeypatch):
    raw = "﻿  Noor — bericht ✓\n\nregel 2  \n".encode()  # BOM, edge whitespace, non-ASCII
    monkeypatch.setenv(EPHEMERAL_PROMPT_FILE_ENV, str(_write(tmp_path, raw)))
    monkeypatch.setenv("HERMES_EPHEMERAL_SYSTEM_PROMPT", "from env")
    shell = _init_prompt(monkeypatch, {"agent": {"system_prompt": "from config"}})
    assert shell.system_prompt.encode() == raw
    assert shell.ephemeral_prompt_file_sha256 == hashlib.sha256(raw).hexdigest()


def test_prompt_over_200kb_is_not_limited(tmp_path, monkeypatch):
    raw = ("regel met inhoud voor Noor ✓\n" * 9000).encode()
    assert len(raw) > 200_000
    monkeypatch.setenv(EPHEMERAL_PROMPT_FILE_ENV, str(_write(tmp_path, raw)))
    shell = _init_prompt(monkeypatch)
    assert shell.system_prompt.encode() == raw
    assert shell.ephemeral_prompt_file_sha256 == hashlib.sha256(raw).hexdigest()


def _unreadable(tmp_path):
    path = _write(tmp_path, b"secret prompt")
    path.chmod(0)
    if os.access(path, os.R_OK):  # root ignores mode bits
        pytest.skip("permission bits are not enforced for this user")
    return str(path)


@pytest.mark.parametrize("make_path,reason", [
    (lambda tp: str(tp / "absent.txt"), "cannot read the file"),
    (lambda tp: str(tp), "cannot read the file"),  # a directory
    (_unreadable, "cannot read the file"),
    (lambda tp: str(_write(tp, b"")), "the file is empty"),
    (lambda tp: str(_write(tp, b" \n\t\n")), "the file is empty"),
    (lambda tp: str(_write(tp, b"ok \xff\xfe bad")), "not valid UTF-8"),
    (lambda tp: "relative/brief.txt", "must be absolute"),
])
def test_unusable_file_fails_closed_without_fallback(tmp_path, monkeypatch, make_path, reason):
    path = make_path(tmp_path)
    monkeypatch.setenv(EPHEMERAL_PROMPT_FILE_ENV, path)
    monkeypatch.setenv("HERMES_EPHEMERAL_SYSTEM_PROMPT", "from env")
    with pytest.raises(EphemeralPromptFileError) as exc:
        _init_prompt(monkeypatch, {"agent": {"system_prompt": "from config"}})
    assert EPHEMERAL_PROMPT_FILE_ENV in str(exc.value) and path in str(exc.value) and reason in str(exc.value)


def test_cli_start_exits_2_naming_variable_and_path(tmp_path, monkeypatch, capsys):
    missing = str(tmp_path / "absent.txt")
    monkeypatch.setenv(EPHEMERAL_PROMPT_FILE_ENV, missing)
    monkeypatch.setenv("HERMES_EPHEMERAL_SYSTEM_PROMPT", "from env")
    with pytest.raises(SystemExit) as exc:
        cli._build_cli_from_args(None, ["terminal"], None, None, None, None, None, None, False, False,
                                 None, False, False, False, None)
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert captured.err.startswith(f"Error: {EPHEMERAL_PROMPT_FILE_ENV}={missing}: ")
    assert captured.out == ""


@pytest.fixture
def _one_shot_seams(monkeypatch):
    monkeypatch.delenv("HERMES_KANBAN_GOAL_MODE", raising=False)
    monkeypatch.setattr(cli, "_should_seed_interactive", lambda *a, **k: False)
    monkeypatch.setattr(cli, "_collect_query_images", lambda q, i: (q, []))
    monkeypatch.setattr(cli, "_collect_kanban_task_images", lambda imgs: [])
    monkeypatch.setattr(cli, "_finalize_single_query", lambda c: None)


def _run_one_shot(quiet, **attrs):
    stub = SimpleNamespace(
        _single_query_mode=False, _claim_active_session=lambda *a, **k: True,
        console=SimpleNamespace(print=lambda *a, **k: None), _show_security_advisories=lambda: None,
        chat=lambda *a, **k: "response", _print_exit_summary=lambda **k: None,
        _last_turn_result={"failed": False}, _ensure_runtime_credentials=lambda: False,
        _credentials_rate_limited=False, session_id="s1", model="m", **attrs,
    )
    with pytest.raises(SystemExit):
        cli._run_single_query_mode(stub, "q", None, quiet, True)


@pytest.mark.parametrize("quiet", [True, False])
def test_receipt_goes_to_stderr_exactly_once_when_file_used(_one_shot_seams, capsys, quiet):
    digest = hashlib.sha256(b"prompt").hexdigest()
    _run_one_shot(quiet, ephemeral_prompt_file_sha256=digest)
    captured = capsys.readouterr()
    assert captured.err.splitlines().count(RECEIPT + digest) == 1
    assert RECEIPT not in captured.out


@pytest.mark.parametrize("attrs", [{"ephemeral_prompt_file_sha256": None}, {}])
def test_no_receipt_when_file_not_used(_one_shot_seams, capsys, attrs):
    _run_one_shot(True, **attrs)
    captured = capsys.readouterr()
    assert RECEIPT not in captured.err + captured.out


def test_init_hash_reaches_the_one_shot_receipt(_one_shot_seams, tmp_path, monkeypatch, capsys):
    raw = b"brief for the receipt"
    monkeypatch.setenv(EPHEMERAL_PROMPT_FILE_ENV, str(_write(tmp_path, raw)))
    shell = _init_prompt(monkeypatch)
    _run_one_shot(True, ephemeral_prompt_file_sha256=shell.ephemeral_prompt_file_sha256)
    assert capsys.readouterr().err.splitlines().count(RECEIPT + hashlib.sha256(raw).hexdigest()) == 1
