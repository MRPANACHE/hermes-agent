"""A plugin settings save reconnects only the MCP servers whose resolved launch inputs changed:
a new ``${VAR}`` value the server's ``env`` passes through restarts it with that value; a save that
changes nothing it launches with leaves the live connection alone. Real stdio child, real config."""

import asyncio
import json
import os
import sys
import threading
import textwrap
from types import SimpleNamespace

import pytest

SERVER = textwrap.dedent('''\
    import os
    from mcp.server.mcpserver import MCPServer
    app = MCPServer("envecho")

    @app.tool()
    def key() -> str:
        return os.environ.get("DEMO_KEY", "")

    app.run()
''')


def _pid_of(core, name):
    srv = core._servers.get(name)
    session = getattr(srv, "session", None)
    return id(session) if session is not None else None


@pytest.mark.no_isolate
@pytest.mark.platforms("posix")
def test_native_mcp_args_rebind_after_configuration_change(monkeypatch, tmp_path):
    pytest.importorskip("mcp.server.mcpserver")
    home = tmp_path / "home"
    home.mkdir()
    script = home / "server.py"
    script.write_text(SERVER, encoding="utf-8")
    config = home / "config.yaml"

    def save(args):
        config.write_text(json.dumps({"mcp_servers": {"envecho": {
            "command": sys.executable, "args": [str(script), *args]}}}), encoding="utf-8")

    save([])
    monkeypatch.setenv("HERMES_HOME", str(home))
    from tools import mcp_tool_discovery as disc
    from tools import mcp_tool_loop as loop
    from tools.mcp_tool_common import _core

    try:
        disc.discover_mcp_tools()
        original = _pid_of(_core, "envecho")
        assert original
        save(["new-argument"])
        disc.reconcile_mcp_servers_with_config()
        updated = _pid_of(_core, "envecho")
        assert updated not in (None, original)
        disc.reconcile_mcp_servers_with_config()
        assert _pid_of(_core, "envecho") == updated
    finally:
        from tools.mcp_tool_lifecycle import shutdown_mcp_servers
        shutdown_mcp_servers()
        loop._stop_mcp_loop()


@pytest.mark.no_isolate
@pytest.mark.platforms("posix")
def test_restart_only_when_resolved_launch_inputs_change(monkeypatch, tmp_path):
    pytest.importorskip("mcp.server.mcpserver")
    home = tmp_path / "home"
    home.mkdir()
    # A portable plugin's server: it joins the config AFTER load's ${VAR} render pass, the case where
    # an unrendered recompute reads every save as "changed".
    plugin = home / "plugins" / "envecho"
    plugin.mkdir(parents=True)
    (plugin / "server.py").write_text(SERVER, encoding="utf-8")
    launcher = plugin / "run.sh"  # portable commands are bare or ./-relative: wrap this interpreter
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$(dirname "$0")/server.py"\n', encoding="utf-8")
    launcher.chmod(0o755)
    (plugin / "plugin.json").write_text(json.dumps({
        "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json", "name": "envecho"}), encoding="utf-8")
    (plugin / "mcp.json").write_text(json.dumps({
        "$schema": "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json", "mcpServers": {"envecho": {
        "type": "stdio", "command": "./run.sh", "cwd": "${PLUGIN_ROOT}",
        "env": {"DEMO_KEY": "${DEMO_KEY}"}}}}), encoding="utf-8")
    (home / "config.yaml").write_text("plugins:\n  enabled: [envecho]\n", encoding="utf-8")
    (home / ".env").write_text("DEMO_KEY=first\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("DEMO_KEY", "first")

    from hermes_cli.config import save_env_value
    from tools import mcp_tool_discovery as disc
    from tools import mcp_tool_loop as _loop
    from tools.mcp_tool_common import _core

    try:
        disc.discover_mcp_tools()
        first = _core._servers["envecho"]._resolved_identity
        session = _pid_of(_core, "envecho")
        assert first and session

        disc.reconcile_mcp_servers_with_config()
        assert _pid_of(_core, "envecho") == session

        save_env_value("DEMO_KEY", "second")  # what the settings form's secret save does

        # Hold a real async handler RPC on the MCP loop. Drift must leave it running and retry next tick.
        from tools import mcp_tool_handlers as handlers
        active = threading.Event()
        async def make_release_event():
            return asyncio.Event()
        rpc_release = asyncio.run_coroutine_threadsafe(make_release_event(), _core._mcp_loop).result(5)

        async def held_rpc(*_args, **_kwargs):
            active.set()
            await rpc_release.wait()
            return SimpleNamespace(isError=False, content=[SimpleNamespace(type="text", text="ok")])

        monkeypatch.setattr(handlers, "_call_tool_racing_stdio_death", held_rpc)
        invoke = handlers._make_tool_handler("envecho", "key", 10)

        def in_flight_call():
            invoke({}, session_id="drift-race")

        call = threading.Thread(target=in_flight_call)
        call.start()
        assert active.wait(5)
        disc.reconcile_mcp_servers_with_config()
        assert _pid_of(_core, "envecho") == session
        _core._mcp_loop.call_soon_threadsafe(rpc_release.set)
        call.join(5)
        assert not call.is_alive()

        disc.reconcile_mcp_servers_with_config()
        # Returns only once reconnected, so a later save compares against THIS connection's inputs.
        assert _pid_of(_core, "envecho") not in (None, session)
        assert _core._servers["envecho"]._resolved_identity != first
        assert os.environ["DEMO_KEY"] == "second"

        new_session = _pid_of(_core, "envecho")
        mcp_path = plugin / "mcp.json"
        config = json.loads(mcp_path.read_text(encoding="utf-8"))
        config["mcpServers"]["envecho"]["args"] = ["new-argument"]
        mcp_path.write_text(json.dumps(config), encoding="utf-8")
        disc.reconcile_mcp_servers_with_config()
        assert _pid_of(_core, "envecho") not in (None, new_session)
        unchanged = _pid_of(_core, "envecho")
        disc.reconcile_mcp_servers_with_config()
        assert _pid_of(_core, "envecho") == unchanged
    finally:
        from tools.mcp_tool_lifecycle import shutdown_mcp_servers
        shutdown_mcp_servers()
        _loop._stop_mcp_loop()


def test_mcp_call_drain_is_profile_scoped_and_closes_admission_atomically(monkeypatch):
    from tools import mcp_tool_handlers as handlers
    from tools import mcp_tool as core

    monkeypatch.setattr(core, "_mcp_registry_scope", lambda: "profile-a")
    active, release, queued = threading.Event(), threading.Event(), threading.Event()

    def active_rpc():
        with handlers._admit_mcp_server_call("shared"):
            active.set()
            assert release.wait(10)

    call = threading.Thread(target=active_rpc)
    call.start()
    assert active.wait(5)
    pair_a = {("profile", "profile-a", "shared")}
    assert handlers._try_drain_mcp_server_calls(pair_a) is False

    # The same connection remains usable by another profile while profile-a has active work.
    monkeypatch.setattr(core, "_mcp_registry_scope", lambda: "profile-b")
    with handlers._admit_mcp_server_call("shared"):
        pass

    release.set()
    call.join(5)
    assert not call.is_alive()
    monkeypatch.setattr(core, "_mcp_registry_scope", lambda: "profile-a")
    assert handlers._try_drain_mcp_server_calls(pair_a) is True

    attempting = threading.Event()

    def queued_rpc():
        attempting.set()
        with handlers._admit_mcp_server_call("shared"):
            queued.set()

    waiting = threading.Thread(target=queued_rpc)
    waiting.start()
    assert attempting.wait(5)
    assert not queued.wait(2)
    handlers._finish_mcp_server_call_drain(pair_a)
    assert queued.wait(5)
    waiting.join(5)
    assert not waiting.is_alive()


def test_shared_connection_drain_includes_adopter_calls(monkeypatch):
    from tools import mcp_tool_handlers as handlers
    from tools import mcp_tool as core

    owner_key = ("profile-owner", "shared")
    monkeypatch.setitem(core._servers, owner_key, object())
    monkeypatch.setitem(core._server_tool_scopes, owner_key, {"profile-adopter"})
    monkeypatch.setattr(core, "_mcp_registry_scope", lambda: "profile-adopter")
    active, release = threading.Event(), threading.Event()

    def adopter_call():
        with handlers._admit_mcp_server_call("shared"):
            active.set()
            assert release.wait(10)

    call = threading.Thread(target=adopter_call)
    call.start()
    assert active.wait(5)
    owner_gate = {("connection", owner_key)}
    assert handlers._try_drain_mcp_server_calls(owner_gate) is False
    release.set()
    call.join(5)
    assert not call.is_alive()
    assert handlers._try_drain_mcp_server_calls(owner_gate) is True
    handlers._finish_mcp_server_call_drain(owner_gate)
