"""Tests for the gateway control socket (#92091 migration step 1)."""

import asyncio
import json
import os
import socket
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.control_socket import (
    CONTROL_PROTOCOL_VERSION,
    GatewayControlServer,
    identify_gateway,
    query_gateway_control,
    resolve_client_socket_path,
    resolve_server_socket_path,
    windows_pipe_name,
)

pytestmark = pytest.mark.platforms("posix")  # Unix-socket transport; the named-pipe half is covered on the wine2e lane


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture()
def home(tmp_path: Path) -> Path:
    d = tmp_path / "home" / ".hermes"
    d.mkdir(parents=True)
    return d


def _serve(home: Path, handlers=None):
    """Context helper: start a server in a fresh loop, yield inside coro."""
    return GatewayControlServer(home, verb_handlers=handlers)


@asynccontextmanager
async def _reconnect_socket(home, monkeypatch, **runner_settings):
    from gateway.run import _start_gateway_start_control_socket
    import gateway.control_socket as control

    monkeypatch.setattr(control, "GatewayControlServer",
                        lambda **kwargs: GatewayControlServer(home, **kwargs))
    settings = dict(config=SimpleNamespace(multiplex_profiles=False), adapters={},
                    _running=True, _draining=False, _external_drain_active=False,
                    _active_work_count=lambda: 0, _running_cron_job_count=lambda: 0)
    runner = SimpleNamespace(**(settings | runner_settings))
    server = await _start_gateway_start_control_socket(runner)
    assert server is not None
    try:
        yield
    finally:
        await server.stop()


async def _reconnect_request(home, child_pid, **overrides):
    params = {"server": "fleet", "expected_pid": os.getpid(), "expected_child_pid": child_pid}
    result = await asyncio.to_thread(query_gateway_control, home, "reconnect-mcp",
                                     params=params | overrides, timeout=16)
    assert result is not None
    return result


async def _fleet_readback_request(home, child_pid, **overrides):
    params = {"expected_pid": os.getpid(), "expected_child_pid": child_pid}
    result = await asyncio.to_thread(query_gateway_control, home, "fleet-readback",
                                     params=params | overrides, timeout=5)
    assert result is not None
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("count,shared,reason", [
    (1, False, "work_active"), (None, False, "work_unknown"),
    (0, True, "unsupported_gateway_scope"),
])
async def test_targeted_mcp_reconnect_refuses_active_or_unknown_work(home, monkeypatch, count, shared, reason):
    from tools import mcp_tool_loop

    reconnect = AsyncMock()
    monkeypatch.setattr(mcp_tool_loop, "reconnect_cooperative_stdio", reconnect)
    async with _reconnect_socket(home, monkeypatch, _active_work_count=lambda: count,
                                 config=SimpleNamespace(multiplex_profiles=shared)):
        assert await _reconnect_request(home, 100) == {"reconnected": False, "reason": reason}
        assert await _reconnect_request(home, 100, expected_pid=os.getpid() + 1) == {
            "reconnected": False, "reason": "gateway_changed"}
    reconnect.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("count,shared,reason", [
    (1, False, "work_active"), (None, False, "work_unknown"),
    (0, True, "unsupported_gateway_scope"),
])
async def test_fleet_readback_refuses_active_or_unknown_work(home, monkeypatch, count, shared, reason):
    import gateway.control_socket as control

    calls = []
    monkeypatch.setattr(control, "_read_fleet_claims_and_leases", lambda child_pid: calls.append(child_pid))
    async with _reconnect_socket(home, monkeypatch, _active_work_count=lambda: count,
                                 config=SimpleNamespace(multiplex_profiles=shared)):
        assert await _fleet_readback_request(home, 100) == {"readback": False, "reason": reason}
        assert await _fleet_readback_request(home, 100, expected_pid=os.getpid() + 1) == {
            "readback": False, "reason": "gateway_changed"}
    assert calls == []


@pytest.mark.asyncio
async def test_fleet_readback_calls_only_fixed_tools_on_current_stdio_session(home, monkeypatch):
    from tools import mcp_tool as mcp, mcp_tool_transport

    class Process:
        pid = 27182
        returncode = None
        stdin = SimpleNamespace(is_closing=lambda: False)

    class Session:
        def __init__(self):
            self.calls = []

        async def call_tool(self, name, arguments, **kwargs):
            self.calls.append((name, arguments))
            result = {"ok": True, "data": {"action": arguments["action"], "run_id": f"run-{arguments['action']}"}}
            return SimpleNamespace(content=[SimpleNamespace(text=json.dumps(result))],
                                   structuredContent=result, isError=False)

    class Server:
        def __init__(self):
            self.session = Session()
            self._ready = asyncio.Event()
            self._ready.set()
            self._reconnect_event = asyncio.Event()
            self._rpc_lock = asyncio.Lock()
            self._refresh_lock = asyncio.Lock()
            self._inflight_tasks = set()

    process, server = Process(), Server()
    monkeypatch.setattr(mcp, "_servers", {"fleet": server})
    monkeypatch.setattr(mcp, "_server_tool_scopes", {})
    monkeypatch.setattr(mcp, "_mcp_loop", asyncio.get_running_loop())
    monkeypatch.setattr(mcp_tool_transport, "cooperative_stdio_processes", {server: process})

    async with _reconnect_socket(home, monkeypatch):
        result = await _fleet_readback_request(home, process.pid)

    assert result["readback"] is True
    assert result["gateway_pid"] == os.getpid()
    assert result["fleet_child_pid"] == process.pid
    assert server.session.calls == [
        ("cc_agent_coordination", {"action": "list_claims", "owner": "otto", "repo": "hermes-agent",
                                    "include_sessions": False, "include_stale": False}),
        ("cc_code_leases", {"action": "list_leases", "owner": "otto", "repo": "hermes-agent",
                             "include_released": False}),
    ]
    assert "run-list_claims" in json.dumps(result["calls"]["list_claims"])
    assert "run-list_leases" in json.dumps(result["calls"]["list_leases"])


@pytest.mark.asyncio
async def test_fleet_readback_does_not_overlap_reconnect(home, monkeypatch):
    import threading
    import gateway.control_socket as control
    from tools import mcp_tool_loop

    started, release = threading.Event(), threading.Event()

    def blocked_readback(child_pid):
        started.set()
        assert release.wait(timeout=5)
        return {"readback": True, "gateway_pid": os.getpid(), "fleet_child_pid": child_pid, "calls": {}}

    reconnect = AsyncMock(return_value={"reconnected": True})
    monkeypatch.setattr(control, "_read_fleet_claims_and_leases", blocked_readback)
    monkeypatch.setattr(mcp_tool_loop, "reconnect_cooperative_stdio", reconnect)
    async with _reconnect_socket(home, monkeypatch):
        readback = asyncio.create_task(_fleet_readback_request(home, 27182))
        assert await asyncio.to_thread(started.wait, 1)
        assert await _reconnect_request(home, 27182) == {
            "reconnected": False, "reason": "maintenance_busy"}
        reconnect.assert_not_awaited()
        release.set()
        assert (await readback)["readback"] is True
    reconnect.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("delay", [None, "eof", "startup"])
async def test_cooperative_reconnect_and_work_start_exclude_each_other(home, monkeypatch, tmp_path, delay):
    from cron import scheduler
    from gateway.platforms.event import MessageEvent
    from gateway.run_inbound import GatewayInboundMixin
    from tests.waiting import async_wait_until
    from tools import mcp_tool as mcp, mcp_tool_loop
    from tools.mcp_tool_transport import cooperative_stdio_processes

    probe = tmp_path / "probe.py"
    probe.write_text(
        "import json, os, sys, time\n"
        "from pathlib import Path\n"
        "if len(sys.argv) > 1:\n"
        "    started, release, waiting, ready = map(Path, sys.argv[1:])\n"
        "    if started.exists():\n"
        "        waiting.touch()\n"
        "        while not ready.exists(): time.sleep(0.01)\n"
        "for line in sys.stdin:\n"
        "    request = json.loads(line)\n"
        "    if 'id' not in request: continue\n"
        "    match request['method']:\n"
        "        case 'initialize':\n"
        "            result = {'protocolVersion': request['params']['protocolVersion'],\n"
        "                      'capabilities': {'tools': {}}, 'serverInfo': {'name': 'probe', 'version': '1'}}\n"
        "        case 'tools/list':\n"
        "            result = {'tools': [{'name': 'pid', 'inputSchema': {'type': 'object'}}]}\n"
        "        case 'tools/call':\n"
        "            result = {'content': [{'type': 'text', 'text': str(os.getpid())}]}\n"
        "        case _: result = {}\n"
        "    print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': result}), flush=True)\n"
        "if len(sys.argv) > 1:\n"
        "    started.touch()\n"
        "    while not release.exists(): time.sleep(0.01)\n",
        encoding="utf-8",
    )
    started, release = tmp_path / "closing", tmp_path / "release"
    waiting, ready = tmp_path / "waiting", tmp_path / "ready"
    if delay == "startup":
        monkeypatch.setattr(mcp_tool_loop, "_COOPERATIVE_STDIO_READBACK_TIMEOUT", 2)
    else:
        ready.touch()
    settings = {"command": sys.executable, "graceful_reconnect": True, "connect_timeout": 30}
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(mcp_tool_loop, "_running_loop", lambda: loop)
    fleet, sibling = mcp.MCPServerTask("fleet"), mcp.MCPServerTask("sibling")
    monkeypatch.setattr(mcp, "_servers", {"fleet": fleet, "sibling": sibling})
    producer = None
    try:
        await fleet.start(settings | {"args": [str(probe), *map(str, (started, release, waiting, ready))]})
        await sibling.start(settings | {"args": [str(probe)]})
        old, other = cooperative_stdio_processes[fleet], cooperative_stdio_processes[sibling]
        assert old.stdin is not None
        assert await _rpc_pid(fleet) == old.pid
        assert await _rpc_pid(sibling) == other.pid

        async with _reconnect_socket(home, monkeypatch, _running_cron_job_count=lambda: len(scheduler.get_running_job_ids())):
            assert scheduler.try_register_running_job("work-first")
            try:
                assert await _reconnect_request(home, old.pid) == {"reconnected": False, "reason": "work_active"}
                assert not old.stdin.is_closing()
            finally:
                scheduler.release_running_job("work-first")
            producer = asyncio.create_task(_reconnect_request(home, old.pid))
            await async_wait_until(started.exists, timeout=5)
            assert started.exists() and old.returncode is None
            assert not scheduler.try_register_running_job("reconnect-first")
            inbound, admit = GatewayInboundMixin(), AsyncMock()
            monkeypatch.setattr(GatewayInboundMixin, "_handle_admitted_message", admit)
            assert await inbound._handle_message(MessageEvent(text="work racing the reconnect"))
            admit.assert_not_awaited()
            assert await _reconnect_request(home, old.pid) == {"reconnected": False, "reason": "maintenance_busy"}
            if delay == "eof":
                assert await producer == {"reconnected": None, "reason": "graceful_exit_unconfirmed",
                                          "old_child_pid": old.pid}
                assert old.returncode is None and cooperative_stdio_processes[fleet] is old
                assert await _rpc_pid(sibling) == other.pid
                return
            release.touch()
            if delay == "startup":
                await async_wait_until(waiting.exists, timeout=5)
                assert old.returncode == 0
                assert await asyncio.wait_for(asyncio.shield(producer), timeout=5) == {
                    "reconnected": None, "reason": "connection_readback_timeout", "old_child_pid": old.pid}
                assert scheduler.try_register_running_job("work-after-reconnect-timeout")
                scheduler.release_running_job("work-after-reconnect-timeout")
                assert await _rpc_pid(sibling) == other.pid
                return
            receipt = await producer
            assert receipt["reconnected"] is True
            assert old.returncode == 0
            assert receipt["old_child_pid"] == old.pid
            assert receipt["new_child_pid"] != old.pid
            assert await _rpc_pid(fleet) == receipt["new_child_pid"]
            assert await _rpc_pid(sibling) == other.pid
            assert scheduler.try_register_running_job("reconnect-first")
            scheduler.release_running_job("reconnect-first")
    finally:
        release.touch()
        ready.touch()
        if producer and not producer.done():
            await producer
        await fleet.shutdown()
        await sibling.shutdown()


async def _rpc_pid(server):
    result = (await server.session.call_tool("pid", {})).model_dump(by_alias=True)
    assert not result.get("isError")
    return int(result["content"][0]["text"])


# ---------------------------------------------------------------------------
# Path resolution
# ---------------------------------------------------------------------------

def test_short_home_binds_in_home(tmp_path: Path):
    # A home short enough for sun_path binds in-home with no pointer.
    # tmp_path can exceed the limit on CI runners, so build one in the
    # system temp root directly.
    import tempfile

    try:
        short_root = Path(tempfile.mkdtemp(prefix="hgw-", dir="/tmp"))
    except OSError:
        pytest.skip("/tmp not writable on this host")
    try:
        short_home = short_root / ".hermes"
        short_home.mkdir()
        assert len(str(short_home / "gateway.sock").encode()) <= 100
        bind, pointer = resolve_server_socket_path(short_home)
        assert bind == short_home / "gateway.sock"
        assert pointer is None
    finally:
        import shutil

        shutil.rmtree(short_root, ignore_errors=True)


def test_long_home_uses_pointer_fallback(tmp_path: Path):
    deep = tmp_path / ("x" * 120) / ".hermes"
    deep.mkdir(parents=True)
    bind, pointer = resolve_server_socket_path(deep)
    assert bind != deep / "gateway.sock"
    assert len(str(bind).encode()) <= 100
    assert pointer == deep / "gateway.sock.path"


def test_client_resolution_prefers_direct_then_pointer(home: Path, tmp_path: Path):
    assert resolve_client_socket_path(home) is None
    # pointer file to an existing socket-ish file
    target = tmp_path / "elsewhere.sock"
    target.touch()
    (home / "gateway.sock.path").write_text(str(target))
    assert resolve_client_socket_path(home) == target
    # direct file wins over pointer
    direct = home / "gateway.sock"
    direct.touch()
    assert resolve_client_socket_path(home) == direct


def test_windows_pipe_name_is_stable_and_home_scoped(tmp_path: Path):
    a = windows_pipe_name(tmp_path / "a")
    b = windows_pipe_name(tmp_path / "b")
    assert a.startswith(r"\\.\pipe\hermes-gateway-")
    assert a != b
    assert a == windows_pipe_name(tmp_path / "a")


# ---------------------------------------------------------------------------
# Server lifecycle + verbs (real sockets, real event loop)
# ---------------------------------------------------------------------------

def test_server_answers_identify_and_status(home: Path):
    async def scenario():
        server = GatewayControlServer(
            home,
            verb_handlers={
                "identify": lambda: {"pid": 4242, "code_sha": "abc123", "protocol": 1},
                "status": lambda: {"gateway_state": "running"},
            },
        )
        assert await server.start()
        try:
            loop = asyncio.get_running_loop()
            ident = await loop.run_in_executor(
                None, lambda: query_gateway_control(home, "identify")
            )
            status = await loop.run_in_executor(
                None, lambda: query_gateway_control(home, "status")
            )
            return ident, status
        finally:
            await server.stop()

    ident, status = _run(scenario())
    assert ident == {"pid": 4242, "code_sha": "abc123", "protocol": 1}
    assert status == {"gateway_state": "running"}


def test_unknown_verb_and_malformed_request(home: Path):
    async def scenario():
        server = GatewayControlServer(
            home, verb_handlers={"identify": lambda: {"pid": 1}}
        )
        assert await server.start()
        try:
            loop = asyncio.get_running_loop()
            unknown = await loop.run_in_executor(
                None, lambda: query_gateway_control(home, "restart")
            )

            def raw_garbage():
                path = resolve_client_socket_path(home)
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    s.settimeout(2)
                    s.connect(str(path))
                    s.sendall(b"this is not json\n")
                    return s.recv(65536)

            garbage_reply = await loop.run_in_executor(None, raw_garbage)
            return unknown, garbage_reply
        finally:
            await server.stop()

    unknown, garbage_reply = _run(scenario())
    # unknown verb → ok:false → client returns None (fallback signal)
    assert unknown is None
    payload = json.loads(garbage_reply.decode())
    assert payload["ok"] is False
    assert payload["protocol"] == CONTROL_PROTOCOL_VERSION


def test_verb_handler_receives_params(home: Path):
    """A handler declaring a ``params`` argument is called with the request's params dict; a bare
    handler is still called with no args (backward compat for identify/status/rescan)."""
    received = {}

    def with_params(params):
        received.update(params)
        return {"echo": params}

    def bare():
        return {"ok": 1}

    async def scenario():
        server = GatewayControlServer(
            home, verb_handlers={"with-params": with_params, "bare": bare})
        assert await server.start()
        try:
            loop = asyncio.get_running_loop()
            got = await loop.run_in_executor(
                None, lambda: query_gateway_control(
                    home, "with-params", params={"old": "a", "new": "b"}))
            bare_ok = await loop.run_in_executor(
                None, lambda: query_gateway_control(home, "bare"))
            return got, bare_ok
        finally:
            await server.stop()

    got, bare_ok = _run(scenario())
    assert got == {"echo": {"old": "a", "new": "b"}}
    assert received == {"old": "a", "new": "b"}
    assert bare_ok == {"ok": 1}


def test_stop_removes_socket_and_pointer(home: Path):
    async def scenario():
        server = GatewayControlServer(
            home, verb_handlers={"identify": lambda: {"pid": 1}}
        )
        assert await server.start()
        bind, _ = resolve_server_socket_path(home)
        assert bind.exists()
        await server.stop()
        return bind

    bind = _run(scenario())
    assert not bind.exists()
    assert resolve_client_socket_path(home) is None
    # queries after stop cleanly return None
    assert query_gateway_control(home, "identify") is None


def test_stale_socket_file_is_replaced_on_bind(home: Path):
    # Plant the stale file at wherever the server will actually bind
    # (in-home OR the temp-dir fallback, depending on path length).
    bind, _ = resolve_server_socket_path(home)
    bind.parent.mkdir(parents=True, exist_ok=True)
    bind.touch()  # crashed predecessor's leftover

    async def scenario():
        server = GatewayControlServer(
            home, verb_handlers={"identify": lambda: {"pid": 7}}
        )
        assert await server.start()
        try:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(None, lambda: identify_gateway(home))
        finally:
            await server.stop()

    assert _run(scenario()) == {"pid": 7}


def test_long_home_end_to_end_via_pointer(tmp_path: Path):
    deep = tmp_path / ("p" * 120) / ".hermes"
    deep.mkdir(parents=True)

    async def scenario():
        server = GatewayControlServer(
            deep, verb_handlers={"identify": lambda: {"pid": 9}}
        )
        assert await server.start()
        try:
            assert (deep / "gateway.sock.path").is_file()
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(None, lambda: identify_gateway(deep))
        finally:
            await server.stop()

    assert _run(scenario()) == {"pid": 9}
    assert not (deep / "gateway.sock.path").exists()


def test_no_socket_returns_none_fast(home: Path):
    assert identify_gateway(home) is None
    assert query_gateway_control(home, "status") is None


def test_default_identify_payload_shape(home: Path, monkeypatch):
    """The real identify handler carries the fleet-consumer contract fields."""
    monkeypatch.setenv("HERMES_HOME", str(home))

    async def scenario():
        server = GatewayControlServer(home)  # default handlers
        assert await server.start()
        try:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(None, lambda: identify_gateway(home))
        finally:
            await server.stop()

    ident = _run(scenario())
    assert ident is not None
    assert ident["protocol"] == CONTROL_PROTOCOL_VERSION
    assert ident["pid"] == __import__("os").getpid()
    # contract keys exist even when values are None/absent-degradable
    for key in ("hermes_home", "supervisor", "kind", "start_time"):
        assert key in ident
    assert ident["supervisor"] in {
        "systemd",
        "launchd",
        "desktop",
        "external",
        "manual",
    }


# ---------------------------------------------------------------------------
# Consumer integration: fleet matrix + inventory prefer socket, fall back
# ---------------------------------------------------------------------------

def _fake_identity(pid: int, sha: str):
    return {
        "protocol": 1,
        "pid": pid,
        "code_sha": sha,
        "code_version": "9.9.9",
        "supervisor": "systemd",
        "kind": "hermes-gateway",
    }


def test_collect_fleet_versions_prefers_socket(tmp_path: Path, monkeypatch):
    import hermes_cli.update_receipt as ur

    home = tmp_path / ".hermes"
    home.mkdir()

    monkeypatch.setattr(
        "hermes_cli.version_info.get_code_identity",
        lambda refresh=False: {"sha": "HEADSHA", "version": "1.0"},
    )
    monkeypatch.setattr(
        "hermes_cli.profiles._get_default_hermes_home", lambda: home
    )
    monkeypatch.setattr(
        "hermes_cli.profiles._get_profiles_root", lambda: tmp_path / "no-profiles"
    )
    # stale state file that would report a WRONG pid — socket must win
    (home / "gateway_state.json").write_text(
        json.dumps({"pid": 1, "code_sha": "stalefile", "kind": "hermes-gateway"})
    )
    monkeypatch.setattr(
        "gateway.control_socket.identify_gateway",
        lambda h, **kw: _fake_identity(31337, "HEADSHA"),
    )

    fleet = ur.collect_fleet_versions()
    assert len(fleet) == 1
    entry = fleet[0]
    assert entry["pid"] == 31337
    assert entry["state"] == "current"
    assert entry["source"] == "socket"


def test_collect_fleet_versions_falls_back_to_state_file(tmp_path: Path, monkeypatch):
    """Without a socket answer the state file is a fallback claim, not an identity.

    A live PID that is not the home's verified gateway (here: this pytest
    process wrote the record) stays visible as ``unknown`` with no
    self-reported sha; only the verified gateway PID is classified
    ``current``/``stale`` from the file (#110420).
    """
    import os

    import hermes_cli.update_receipt as ur

    home = tmp_path / ".hermes"
    home.mkdir()

    monkeypatch.setattr(
        "hermes_cli.version_info.get_code_identity",
        lambda refresh=False: {"sha": "HEADSHA", "version": "1.0"},
    )
    monkeypatch.setattr(
        "hermes_cli.profiles._get_default_hermes_home", lambda: home
    )
    monkeypatch.setattr(
        "hermes_cli.profiles._get_profiles_root", lambda: tmp_path / "no-profiles"
    )
    monkeypatch.setattr(
        "gateway.control_socket.identify_gateway", lambda h, **kw: None
    )
    (home / "gateway_state.json").write_text(
        json.dumps(
            {
                "pid": os.getpid(),  # a live pid so _pid_exists passes
                "code_sha": "OLDSHA",
                "kind": "hermes-gateway",
            }
        )
    )

    fleet = ur.collect_fleet_versions()
    assert len(fleet) == 1
    assert fleet[0]["pid"] == os.getpid()
    assert fleet[0]["state"] == "unknown"
    assert fleet[0]["code_sha"] is None
    assert "source" not in fleet[0]

    # Same file, but the profile's identity resolver verifies this PID as the
    # gateway: the fallback may now classify from the stamped sha.
    monkeypatch.setattr(
        "gateway.status.live_gateway_pid_for_home", lambda h: os.getpid()
    )
    fleet = ur.collect_fleet_versions()
    assert len(fleet) == 1
    assert fleet[0]["state"] == "stale"
    assert fleet[0]["code_sha"] == "OLDSHA"
    assert "source" not in fleet[0]


def test_runtime_inventory_dedupes_same_pid_across_homes(tmp_path: Path, monkeypatch):
    """One multiplex gateway answering identify for two profile homes must
    yield exactly ONE runtime record (reviewer point on #92447)."""
    import hermes_cli.update_inventory as ui

    home = tmp_path / ".hermes"
    home.mkdir()
    profiles_root = tmp_path / "profiles"
    (profiles_root / "coder").mkdir(parents=True)

    monkeypatch.setattr(
        "hermes_cli.profiles._get_default_hermes_home", lambda: home
    )
    monkeypatch.setattr(
        "hermes_cli.profiles._get_profiles_root", lambda: profiles_root
    )
    monkeypatch.setattr(
        "hermes_cli.gateway._get_service_pids", lambda all_profiles=False: set()
    )
    monkeypatch.setattr(
        "hermes_cli.gateway.find_profile_gateway_processes", list
    )
    monkeypatch.setattr(
        "gateway.control_socket.identify_gateway",
        lambda h, **kw: _fake_identity(777, "SHA777"),
    )

    plan = ui.collect_runtime_inventory()
    gws = [r for r in plan.runtimes if r.kind == "gateway"]
    assert len(gws) == 1, [r.__dict__ for r in gws]
    assert gws[0].pid == 777


def test_runtime_inventory_prefers_socket_supervisor(tmp_path: Path, monkeypatch):
    import hermes_cli.update_inventory as ui

    home = tmp_path / ".hermes"
    home.mkdir()

    monkeypatch.setattr(
        "hermes_cli.profiles._get_default_hermes_home", lambda: home
    )
    monkeypatch.setattr(
        "hermes_cli.profiles._get_profiles_root", lambda: tmp_path / "no-profiles"
    )
    monkeypatch.setattr(
        "hermes_cli.gateway._get_service_pids", lambda all_profiles=False: set()
    )
    monkeypatch.setattr(
        "hermes_cli.gateway.find_profile_gateway_processes", list
    )
    monkeypatch.setattr(
        "gateway.control_socket.identify_gateway",
        lambda h, **kw: _fake_identity(555, "SHA555"),
    )

    plan = ui.collect_runtime_inventory()
    gws = [r for r in plan.runtimes if r.kind == "gateway"]
    assert len(gws) == 1
    assert gws[0].pid == 555
    # supervisor comes from the gateway's own declaration, not a PID scan
    assert gws[0].supervisor == "systemd"
    assert gws[0].code_sha == "SHA555"


def test_windows_pipe_query_is_bounded_when_the_peer_never_answers(home: Path, monkeypatch):
    """#132547: a pipe handle read cannot time out on its own; the query must still return None at its bound."""
    import threading
    import time

    from gateway import control_socket

    released = threading.Event()

    class _SilentPipe:  # accepts the request, never answers
        def write(self, _data):
            return None

        def read(self, _n):
            released.wait(10)
            return b""

        def close(self):
            return None

    monkeypatch.setattr(control_socket, "open", lambda *_a, **_k: _SilentPipe(), raising=False)
    start = time.monotonic()
    try:
        assert control_socket._query_windows_pipe(home, b"{}\n", 0.3) is None
        assert time.monotonic() - start < 2.0
    finally:
        released.set()
