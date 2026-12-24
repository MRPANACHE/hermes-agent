"""A shared gateway serves same-named MCP servers for several profiles: every start, failure and
retry line must name its profile, without carrying commands, payloads or home paths."""

import asyncio
import io
import logging
from unittest.mock import AsyncMock, patch

import pytest

from hermes_constants import reset_hermes_home_override, set_hermes_home_override
from tools import mcp_tool
from tools.mcp_tool import MCPServerTask
from tools.mcp_tool_config import _PROFILE_LOG_FILTER, _write_stderr_log_header
from tools.mcp_tool_discovery import (_connect_cooldown_active, _discover_all, _ensure_lazy_server_connected,
                                      _log_summary)
from tools.mcp_tool_server_run import MCPServerRunMixin, _RetryBudget
from tools.mcp_tool_transport import MCPServerTransportMixin

PROFILES = ("alice", "bob")


@pytest.fixture
def homes(tmp_path, monkeypatch):
    root = tmp_path / ".hermes"
    homes = {name: root / "profiles" / name for name in PROFILES}
    for home in homes.values():
        home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(root))
    ledgers = (mcp_tool._server_connect_errors, mcp_tool._server_connect_failures,
               mcp_tool._server_connect_retry_after, mcp_tool._lazy_server_configs)
    before = [set(ledger) for ledger in ledgers]
    yield homes
    for ledger, keys in zip(ledgers, before):
        for key in set(ledger) - keys:
            ledger.pop(key, None)


async def _lifecycle(home):
    """Start, failure, retry, park and summary for server ``shared`` inside one profile's task."""
    token = set_hermes_home_override(str(home))
    try:
        _write_stderr_log_header("shared")
        await asyncio.sleep(0)  # interleave the two profiles
        await _discover_all({"shared": {"command": "secret-command-sentinel"}})
        server = MCPServerTask("shared")
        error = ConnectionError("secret-payload-sentinel")
        server._ever_connected = True
        assert await server._on_transport_error(error, _RetryBudget())
        server._ever_connected = False
        assert await server._on_initial_connect_error(error, error, "transient", _RetryBudget())
        assert not await server._on_initial_connect_error(error, error, "permanent", _RetryBudget())
        _log_summary("MCP:", ["shared"])
        mcp_tool._lazy_server_configs[(mcp_tool._mcp_registry_scope(), "lazy")] = {"command": "x"}
        assert not _ensure_lazy_server_connected("lazy")
    finally:
        reset_hermes_home_override(token)


def test_interleaved_profiles_attribute_every_line(homes, caplog):
    async def both():
        await asyncio.gather(*(_lifecycle(home) for home in homes.values()))

    async def yield_once(*_args):
        await asyncio.sleep(0)

    stderr_log = io.StringIO()
    with (
        patch("tools.mcp_tool_config._get_mcp_stderr_log", return_value=stderr_log),
        patch("tools.mcp_tool_discovery._discover_and_register_server", new_callable=AsyncMock,
              side_effect=ConnectionError("secret-payload-sentinel")),
        patch("tools.mcp_tool_discovery._stderr_tail_note", return_value="secret-stderr-sentinel"),
        patch("tools.mcp_tool_loop._ensure_mcp_loop"),
        patch("tools.mcp_tool_loop._run_on_mcp_loop", side_effect=ConnectionError("secret-lazy-sentinel")),
        patch.object(MCPServerRunMixin, "_backoff_sleep", new=yield_once),
        patch.object(MCPServerRunMixin, "_park", new_callable=AsyncMock, return_value=True),
        caplog.at_level(logging.DEBUG, logger="tools.mcp_tool"),
    ):
        asyncio.run(both())

    records = [r for r in caplog.records if r.name == "tools.mcp_tool"]
    lines = [r.getMessage() for r in records if r.levelno >= logging.INFO]
    assert all(line.startswith(("[profile=alice] ", "[profile=bob] ")) for line in lines), lines
    for profile in PROFILES:
        mine = [line for line in lines if line.startswith(f"[profile={profile}] ")]
        for part in ("Starting MCP server 'shared'", "Failed to connect to MCP server 'shared'",
                     "'shared' retrying connection", "'shared' retrying initial connection",
                     "parking without retries", "tool(s) from", "Lazy MCP connect failed for 'lazy'"):
            assert sum(part in line for line in mine) == 1, (profile, part, mine)
        assert f"starting MCP server 'shared' [profile={profile}] =====" in stderr_log.getvalue()
    # Retry and failure warnings carry the error type only; detail stays at DEBUG.
    warnings = "\n".join(r.getMessage() for r in records
                         if r.levelno >= logging.WARNING)
    assert "sentinel" not in warnings
    assert str(homes["alice"].parent) not in caplog.text


def test_unrouted_default_process_adds_no_label(homes, caplog):
    stderr_log = io.StringIO()
    with (
        patch("tools.mcp_tool_config._get_mcp_stderr_log", return_value=stderr_log),
        caplog.at_level(logging.WARNING, logger="tools.mcp_tool"),
    ):
        _write_stderr_log_header("shared")

    assert [r.getMessage() for r in caplog.records if r.name == "tools.mcp_tool"] == ["Starting MCP server 'shared'"]
    assert "starting MCP server 'shared' =====" in stderr_log.getvalue()


def test_failed_connect_cooldown_stays_with_its_profile(homes, caplog):
    token = set_hermes_home_override(str(homes["alice"]))
    try:
        with (
            patch("tools.mcp_tool_discovery._discover_and_register_server", new_callable=AsyncMock,
                  side_effect=ConnectionError("fixture")),
            patch("tools.mcp_tool_discovery._stderr_tail_note", return_value=""),
            caplog.at_level(logging.WARNING, logger="tools.mcp_tool"),
        ):
            asyncio.run(_discover_all({"shared": {"command": "fixture"}}))
        assert _connect_cooldown_active("shared")
        lines = [r.getMessage() for r in caplog.records if r.name == "tools.mcp_tool"]
        assert "[profile=alice] Failed to connect to MCP server 'shared': ConnectionError" in lines
        assert not any("[profile=bob]" in line for line in lines)
    finally:
        reset_hermes_home_override(token)

    token = set_hermes_home_override(str(homes["bob"]))
    try:
        assert not _connect_cooldown_active("shared")
        with patch("tools.mcp_tool_discovery._discover_and_register_server", new_callable=AsyncMock,
                   return_value=[]):
            asyncio.run(_discover_all({"shared": {"command": "fixture"}}))
        assert not _connect_cooldown_active("shared")
    finally:
        reset_hermes_home_override(token)

    # bob's success must not clear alice's cooldown for the same server name
    token = set_hermes_home_override(str(homes["alice"]))
    try:
        assert _connect_cooldown_active("shared")
    finally:
        reset_hermes_home_override(token)


def test_cancelled_run_propagates_without_retry(homes, caplog):
    server = MCPServerTask("shared")
    with (
        patch.object(MCPServerRunMixin, "_prepare_run", new_callable=AsyncMock, return_value=True),
        patch.object(MCPServerTransportMixin, "_run_stdio", new_callable=AsyncMock,
                     side_effect=asyncio.CancelledError),
        patch.object(MCPServerRunMixin, "_on_transport_error", new_callable=AsyncMock) as retry,
        caplog.at_level(logging.WARNING, logger="tools.mcp_tool"),
        pytest.raises(asyncio.CancelledError),
    ):
        asyncio.run(server.run({"command": "fixture"}))
    retry.assert_not_awaited()
    assert not [r for r in caplog.records if r.name == "tools.mcp_tool" and r.levelno >= logging.WARNING]


@pytest.mark.parametrize("args,expected", [(("x",), "[profile=a%sb] line x"), ((), "[profile=a%sb] line %s")])
def test_percent_in_profile_tag_keeps_the_line_formattable(args, expected):
    record = logging.LogRecord("tools.mcp_tool", logging.WARNING, __file__, 1, "line %s", args, None)
    with patch("tools.mcp_tool_config._profile_log_tag", return_value="[profile=a%sb]"):
        assert _PROFILE_LOG_FILTER.filter(record)
    assert record.getMessage() == expected


def test_failing_profile_lookup_passes_the_record_unchanged():
    record = logging.LogRecord("tools.mcp_tool", logging.WARNING, __file__, 1, "line %s", ("x",), None)
    with patch("tools.mcp_tool_config._profile_log_tag", side_effect=RuntimeError("boom")):
        assert _PROFILE_LOG_FILTER.filter(record)
    assert record.getMessage() == "line x"
