"""``hermes -z`` honours HERMES_EPHEMERAL_SYSTEM_PROMPT_FILE: the file is the prompt, unusable -> exit 2."""

from __future__ import annotations

import pytest

import hermes_cli.oneshot as oneshot_mod
from hermes_cli.personality import EPHEMERAL_PROMPT_FILE_ENV


@pytest.mark.parametrize("value", ["", "/nonexistent/brief.txt"])
def test_unusable_file_exits_2_without_running_the_agent(monkeypatch, capsys, value):
    monkeypatch.setenv(EPHEMERAL_PROMPT_FILE_ENV, value)
    monkeypatch.setattr(oneshot_mod, "_run_agent", lambda *a, **k: pytest.fail("agent must not start"))
    assert oneshot_mod.run_oneshot("hi") == 2
    err = capsys.readouterr().err
    assert err.startswith(f"Error: {EPHEMERAL_PROMPT_FILE_ENV}={value}: ")


def test_file_is_forwarded_as_the_prompt(monkeypatch, tmp_path):
    path = tmp_path / "brief.txt"
    path.write_text("FROM-FILE")
    monkeypatch.setenv(EPHEMERAL_PROMPT_FILE_ENV, str(path))
    seen = {}

    def fake_run_agent(prompt, **kw):
        seen.update(kw)
        return "ok", {}

    monkeypatch.setattr(oneshot_mod, "_run_agent", fake_run_agent)
    monkeypatch.setattr(oneshot_mod, "_oneshot_exit_code", lambda *a: 0)
    oneshot_mod.run_oneshot("hi")
    assert seen["system_prompt"] == "FROM-FILE"


def test_without_variable_no_prompt_is_forwarded(monkeypatch):
    monkeypatch.delenv(EPHEMERAL_PROMPT_FILE_ENV, raising=False)
    seen = {}
    monkeypatch.setattr(oneshot_mod, "_run_agent", lambda prompt, **kw: (seen.update(kw), ("ok", {}))[1])
    monkeypatch.setattr(oneshot_mod, "_oneshot_exit_code", lambda *a: 0)
    oneshot_mod.run_oneshot("hi")
    assert seen["system_prompt"] is None


def test_agent_gets_file_prompt_before_skills(monkeypatch):
    captured = {}

    class _FakeAgent:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def __setattr__(self, name, _value):
            pass

        def run_conversation(self, _prompt, conversation_history=None):
            return {"final_response": "pong", "session_id": "s"}

        def close(self):
            pass

    cfg = {"model": {"default": "m", "provider": "custom:p"}}
    monkeypatch.setattr(oneshot_mod, "_create_session_db_for_oneshot", lambda: None)
    monkeypatch.setattr(oneshot_mod, "_build_preloaded_skills_prompt", lambda skills: "SKILLS")
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: cfg)
    monkeypatch.setattr("hermes_cli.runtime_provider.resolve_runtime_provider",
                        lambda **kw: {"api_key": "k", "base_url": "https://x/v1", "provider": "custom",
                                      "api_mode": "chat_completions", "credential_pool": None})
    monkeypatch.setattr("hermes_cli.tools_config._get_platform_tools", lambda _c, _p: [])
    monkeypatch.setattr("hermes_cli.mcp_startup.ensure_mcp_discovery_before_agent_build", lambda **_kw: None)
    monkeypatch.setattr("run_agent.AIAgent", _FakeAgent)
    oneshot_mod._run_agent("q", skills="s", system_prompt="FROM-FILE")
    assert captured["ephemeral_system_prompt"] == "FROM-FILE\n\nSKILLS"
