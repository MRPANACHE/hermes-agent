"""Buzz outbound media and native event receipts under the same isolated adapter fixtures."""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.gateway import test_buzz_adapter as fixtures
from tests.gateway.test_buzz_adapter import (
    CHANNEL, OTHER_PUBKEY, _ScriptedCli, _buzz_mod, _event, _make_adapter,
)

_clean_env = fixtures._clean_env
_resolve_buzz_event_read_adapter = _buzz_mod._resolve_buzz_event_read_adapter
_handle_buzz_event_read = _buzz_mod._handle_buzz_event_read
_handle_buzz_send_image = _buzz_mod._handle_buzz_send_image


class TestBuzzAdapterSend:

    @pytest.mark.asyncio
    async def test_send_success_via_stdin(self):
        adapter = _make_adapter()
        adapter._channel_state[CHANNEL] = {"chat_type": "group", "last_ts": 0, "seen": {}}
        cli = _ScriptedCli()
        cli.script("messages", "send", {"accepted": True, "event_id": "evt123", "message": ""})
        adapter._run_cli = cli

        result = await adapter.send(CHANNEL, "hello **markdown**")
        assert result.success is True
        assert result.message_id == "evt123"

        args, stdin_text = cli.calls[0]
        assert args[:2] == ["messages", "send"]
        assert args[args.index("--channel") + 1] == CHANNEL
        # Content travels via stdin (--content -), never argv
        assert args[args.index("--content") + 1] == "-"
        assert stdin_text == "hello **markdown**"
        # Our own event id is marked seen for echo suppression
        assert "evt123" in adapter._channel_state[CHANNEL]["seen"]

    @pytest.mark.asyncio
    async def test_send_uses_metadata_reply_to_message_id(self):
        """Gateway stream/progress pass reply anchors via metadata.

        Without honoring reply_to_message_id, mid-turn commentary posts as
        new top-level channel messages instead of thread replies.
        """
        adapter = _make_adapter()
        adapter._channel_state[CHANNEL] = {"chat_type": "group", "last_ts": 0, "seen": {}}
        cli = _ScriptedCli()
        cli.script("messages", "send", {"accepted": True, "event_id": "evt-reply", "message": ""})
        adapter._run_cli = cli

        result = await adapter.send(
            CHANNEL,
            "threaded reply",
            metadata={"reply_to_message_id": "root-event-abc"},
        )
        assert result.success is True
        args, _stdin = cli.calls[0]
        assert "--reply-to" in args
        assert args[args.index("--reply-to") + 1] == "root-event-abc"

    @pytest.mark.asyncio
    async def test_send_prefers_stable_thread_root_over_latest_reply(self):
        adapter = _make_adapter()
        cli = _ScriptedCli()
        cli.script("messages", "send", {"accepted": True, "event_id": "evt124"})
        adapter._run_cli = cli

        await adapter.send(
            CHANNEL,
            "threaded reply",
            reply_to="latest-child",
            metadata={"thread_id": "stable-root"},
        )

        args, _stdin = cli.calls[0]
        assert args[args.index("--reply-to") + 1] == "stable-root"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("stdout", "error_fragment"),
        [
            ("not json", "invalid CLI response"),
            (json.dumps([]), "invalid CLI response"),
            (json.dumps({"event_id": "evt"}), "invalid CLI response"),
            (json.dumps({"accepted": True}), "invalid CLI response"),
            (json.dumps({"accepted": True, "event_id": "   "}), "invalid CLI response"),
        ],
    )
    async def test_send_rejects_invalid_zero_exit_receipt(self, stdout, error_fragment):
        adapter = _make_adapter()
        adapter._run_cli = AsyncMock(return_value=(0, stdout, ""))

        result = await adapter.send(CHANNEL, "hello")

        assert result.success is False
        assert error_fragment in result.error
        assert result.message_id is None
        assert result.raw_response is None

    @pytest.mark.asyncio
    async def test_send_rejection_is_useful_and_bounded(self):
        adapter = _make_adapter()
        adapter._run_cli = AsyncMock(
            return_value=(
                0,
                json.dumps({"accepted": False, "message": "upload rejected " + "x" * 100_000}),
                "",
            )
        )

        result = await adapter.send(CHANNEL, "hello")

        assert result.success is False
        assert "upload rejected" in result.error
        assert len(result.error) <= 1024
        assert result.raw_response is None

    @pytest.mark.asyncio
    async def test_send_success_exposes_only_verified_receipt(self):
        adapter = _make_adapter()
        adapter._run_cli = AsyncMock(
            return_value=(
                0,
                json.dumps({
                    "accepted": True,
                    "event_id": " evt-safe ",
                    "message": "x" * 100_000,
                    "raw_response": "y" * 100_000,
                }),
                "",
            )
        )

        result = await adapter.send(CHANNEL, "hello")

        assert result.success is True
        assert result.message_id == "evt-safe"
        assert result.raw_response is None

    @pytest.mark.asyncio
    async def test_send_image_local_file_uses_file_flag(self, tmp_path):
        img = tmp_path / "shot.png"
        img.write_bytes(b"\x89PNG fake")
        adapter = _make_adapter()
        cli = _ScriptedCli()
        cli.script("messages", "send", {"accepted": True, "event_id": "evt126", "message": ""})
        adapter._run_cli = cli
        result = await adapter.send_image(CHANNEL, str(img), caption="screenshot")
        assert result.success is True
        args, _stdin = cli.calls[0]
        assert args[args.index("--file") + 1] == str(img)

    @pytest.mark.asyncio
    async def test_send_retries_unresolved_presentation_mention_without_notifying(self):
        adapter = _make_adapter()
        cli = _ScriptedCli()
        cli.script(
            "messages",
            "send",
            "",
            code=1,
            stderr=(
                "mention '@session' does not match a current channel member; "
                "retry with --mention <pubkey>"
            ),
        )
        cli.script(
            "messages",
            "send",
            {"accepted": True, "event_id": "evt124", "message": ""},
        )
        adapter._run_cli = cli

        result = await adapter.send(
            CHANNEL,
            "Continue in @session:default/20260809_092321_24aa09.",
        )

        assert result.success is True
        assert result.message_id == "evt124"
        # Composed with #83414 mention resolution: resolution probes
        # (channels members / messages get) precede the sends; assert on the
        # publish calls only.
        sends = [c for c in cli.calls if tuple(c[0][:2]) == ("messages", "send")]
        assert len(sends) == 2
        assert sends[0][1] == (
            "Continue in @session:default/20260809_092321_24aa09."
        )
        assert sends[1][1] == (
            "Continue in @\u200bsession:default/20260809_092321_24aa09."
        )

    @pytest.mark.asyncio
    async def test_send_does_not_retry_unrelated_cli_failure(self):
        adapter = _make_adapter()
        cli = _ScriptedCli()
        cli.script(
            "messages",
            "send",
            "",
            code=1,
            stderr="relay unavailable",
        )
        adapter._run_cli = cli

        result = await adapter.send(CHANNEL, "hello @session")

        assert result.success is False
        # Unrelated failures never retry the publish (mention-resolution
        # probes for "@" content are not sends).
        sends = [c for c in cli.calls if tuple(c[0][:2]) == ("messages", "send")]
        assert len(sends) == 1

    @pytest.mark.asyncio
    async def test_send_image_retries_unresolved_presentation_mention(self, tmp_path):
        img = tmp_path / "shot.png"
        img.write_bytes(b"\x89PNG fake")
        adapter = _make_adapter()
        cli = _ScriptedCli()
        cli.script(
            "messages",
            "send",
            "",
            code=1,
            stderr=(
                "mention '@session' does not match a current channel member; "
                "retry with --mention <pubkey>"
            ),
        )
        cli.script(
            "messages",
            "send",
            {"accepted": True, "event_id": "evt127", "message": ""},
        )
        adapter._run_cli = cli

        result = await adapter.send_image(
            CHANNEL,
            str(img),
            caption="See @session:default/example.",
        )

        assert result.success is True
        assert len(cli.calls) == 2
        assert cli.calls[0][1] == "See @session:default/example."
        assert cli.calls[1][1] == "See @\u200bsession:default/example."

    @pytest.mark.asyncio
    async def test_send_multiple_images_file_url_uses_native_file_send(self, tmp_path):
        img = tmp_path / "shot with spaces.png"
        img.write_bytes(b"\x89PNG fake")
        adapter = _make_adapter()
        cli = _ScriptedCli()
        cli.script("messages", "send", {"accepted": True, "event_id": "evt127", "message": ""})
        adapter._run_cli = cli

        await adapter.send_multiple_images(CHANNEL, [(img.as_uri(), "screenshot")])

        assert len(cli.calls) == 1
        args, stdin_text = cli.calls[0]
        assert args[:2] == ["messages", "send"]
        assert args[args.index("--channel") + 1] == CHANNEL
        assert args[args.index("--file") + 1] == str(img)
        assert args[args.index("--content") + 1] == "-"
        assert stdin_text == "screenshot"
        assert "Couldn't deliver the image attachment." not in stdin_text

    @pytest.mark.asyncio
    async def test_missing_local_image_does_not_send_path_as_text(self, tmp_path):
        adapter = _make_adapter()
        adapter._run_cli = AsyncMock()
        result = await adapter.send_image_file(CHANNEL, str(tmp_path / "missing.jpg"))
        assert result.success is False
        adapter._run_cli.assert_not_awaited()


class TestBuzzEventRead:

    @pytest.fixture
    def adapter(self):
        adapter = _make_adapter()
        adapter._channel_state[CHANNEL] = {"chat_type": "group", "last_ts": 0, "seen": {}}
        return adapter

    @pytest.mark.asyncio
    async def test_credential_file_auth_payload_is_redacted_without_env(self, adapter, monkeypatch):
        monkeypatch.delenv("BUZZ_AUTH_TAG", raising=False)
        fixture_secret = "credential-file-auth-payload"
        adapter._auth_tag = json.dumps(["auth", {"token": fixture_secret}])
        event = _event("a" * 64, content=f"evidence {fixture_secret}", created_at=10)
        adapter._run_cli = AsyncMock(return_value=(0, json.dumps([event]), ""))

        result = await adapter.read_event(CHANNEL, "a" * 64)

        assert result["content"] == "evidence <redacted>"
        assert fixture_secret not in json.dumps(result)

    @pytest.mark.asyncio
    async def test_returns_exact_event_from_watched_channel(self, adapter):
        root = _event("a" * 64, content="thread root", created_at=10)
        requested = _event("b" * 64, content="canonical receipt", created_at=11)
        requested["tags"].append(["e", "a" * 64, "", "root"])
        reply = _event("c" * 64, content="later reply", created_at=12)
        reply["tags"].append(["e", "a" * 64, "", "root"])
        adapter._run_cli = AsyncMock(
            return_value=(0, json.dumps([root, requested, reply]), "")
        )

        result = await adapter.read_event(CHANNEL, "b" * 64)

        assert result == {
            "id": "b" * 64,
            "pubkey": OTHER_PUBKEY,
            "kind": 9,
            "tags": requested["tags"],
            "content": "canonical receipt",
            "channel": CHANNEL,
        }
        adapter._run_cli.assert_awaited_once_with([
            "messages", "thread", "--channel", CHANNEL,
            "--event", "b" * 64, "--limit", "100",
        ])

    @pytest.mark.asyncio
    async def test_rejects_unwatched_channel_without_cli_call(self, adapter):
        adapter._run_cli = AsyncMock()

        result = await adapter.read_event("not-watched", "a" * 64)

        assert result == {"error": "channel_not_watched", "channel": "not-watched"}
        adapter._run_cli.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_returns_not_found_for_watched_channel(self, adapter):
        adapter._run_cli = AsyncMock(return_value=(0, "[]", ""))

        result = await adapter.read_event(CHANNEL, "a" * 64)

        assert result == {
            "error": "event_not_found",
            "id": "a" * 64,
            "channel": CHANNEL,
        }

    @pytest.mark.asyncio
    async def test_mismatched_response_id_fails_closed(self, adapter):
        wrong_event = _event("b" * 64, content="wrong event", created_at=10)
        adapter._run_cli = AsyncMock(return_value=(0, json.dumps([wrong_event]), ""))

        result = await adapter.read_event(CHANNEL, "a" * 64)

        assert result == {
            "error": "event_not_found",
            "id": "a" * 64,
            "channel": CHANNEL,
        }

    @pytest.mark.asyncio
    async def test_response_from_wrong_channel_fails_closed(self, adapter):
        wrong_channel_event = _event("a" * 64, content="wrong channel", created_at=10)
        wrong_channel_event["tags"] = [["h", "different-channel"]]
        adapter._run_cli = AsyncMock(
            return_value=(0, json.dumps([wrong_channel_event]), "")
        )

        result = await adapter.read_event(CHANNEL, "a" * 64)

        assert result == {
            "error": "event_channel_mismatch",
            "id": "a" * 64,
            "channel": CHANNEL,
        }

    @pytest.mark.asyncio
    async def test_cli_failure_does_not_return_or_log_stderr(self, adapter, caplog):
        secret_stderr = "relay rejected auth signature-do-not-expose"
        adapter._run_cli = AsyncMock(return_value=(2, "", secret_stderr))

        result = await adapter.read_event(CHANNEL, "a" * 64)

        assert result == {
            "error": "event_read_failed",
            "id": "a" * 64,
            "channel": CHANNEL,
            "code": 2,
        }
        assert secret_stderr not in json.dumps(result)
        assert secret_stderr not in caplog.text

    @pytest.mark.asyncio
    async def test_never_exposes_private_key_or_auth_tag(self, adapter, monkeypatch, caplog):
        private_key = "private-key-must-not-escape"
        auth_tag = '["auth","owner","kind","signature-must-not-escape"]'
        adapter._private_key = private_key
        monkeypatch.setenv("BUZZ_AUTH_TAG", auth_tag)
        event = _event(
            "a" * 64,
            content=f"receipt {private_key} {auth_tag} signature-must-not-escape",
            created_at=10,
        )
        event["tags"].extend([
            json.loads(auth_tag),
            ["x", private_key],
        ])
        adapter._run_cli = AsyncMock(return_value=(0, json.dumps([event]), ""))

        result = await adapter.read_event(CHANNEL, "a" * 64)

        rendered = json.dumps(result)
        assert private_key not in rendered
        assert auth_tag not in rendered
        assert "signature-must-not-escape" not in rendered
        assert private_key not in caplog.text
        assert auth_tag not in caplog.text
        cli_args = adapter._run_cli.await_args.args[0]
        assert private_key not in json.dumps(cli_args)
        assert auth_tag not in json.dumps(cli_args)
        assert not any(tag and tag[0] == "auth" for tag in result["tags"])

    def test_resolves_existing_profile_adapter_without_module_state(
        self, adapter, monkeypatch
    ):
        from gateway import run as gateway_run
        from gateway import session_context
        from gateway.config import Platform

        adapter._running = True
        runner = MagicMock()
        runner._authorization_adapter.return_value = adapter
        monkeypatch.setattr(gateway_run, "_gateway_runner_ref", lambda: runner)
        monkeypatch.setattr(
            session_context,
            "get_session_env",
            lambda name, default="": (
                "otto" if name == "HERMES_SESSION_PROFILE" else default
            ),
        )

        assert _resolve_buzz_event_read_adapter() is adapter
        runner._authorization_adapter.assert_called_once_with(
            Platform("buzz"), profile="otto"
        )

    @pytest.mark.asyncio
    async def test_tool_handler_uses_only_channel_and_event_id(
        self, adapter, monkeypatch
    ):
        adapter.read_event = AsyncMock(
            return_value={
                "id": "a" * 64,
                "pubkey": OTHER_PUBKEY,
                "kind": 9,
                "tags": [["h", CHANNEL]],
                "content": "receipt",
                "channel": CHANNEL,
            }
        )
        monkeypatch.setattr(
            _buzz_mod, "_resolve_buzz_event_read_adapter", lambda: adapter
        )

        rendered = await _handle_buzz_event_read(
            {"channel": CHANNEL, "event_id": "A" * 64}
        )

        assert json.loads(rendered)["id"] == "a" * 64
        adapter.read_event.assert_awaited_once_with(CHANNEL, "A" * 64)

    @pytest.mark.asyncio
    async def test_tool_handler_ignores_dispatch_kwargs_without_leaking_them(
        self, adapter, monkeypatch
    ):
        dispatch_task_id = "task-id-must-not-reach-buzz"
        event = _event("a" * 64, content="canonical receipt", created_at=10)
        adapter._run_cli = AsyncMock(
            return_value=(0, json.dumps([event]), "")
        )
        monkeypatch.setattr(
            _buzz_mod, "_resolve_buzz_event_read_adapter", lambda: adapter
        )

        rendered = await _handle_buzz_event_read(
            {"channel": CHANNEL, "event_id": "a" * 64},
            task_id=dispatch_task_id,
        )

        assert json.loads(rendered)["content"] == "canonical receipt"
        assert dispatch_task_id not in rendered
        assert dispatch_task_id not in json.dumps(adapter._run_cli.await_args.args)


class TestBuzzSendImage:

    @pytest.fixture
    def adapter(self):
        adapter = _make_adapter()
        adapter._channel_state[CHANNEL] = {
            "chat_type": "group", "last_ts": 0, "seen": {}
        }
        adapter._running = True
        return adapter

    @pytest.mark.asyncio
    async def test_sends_to_current_buzz_channel_and_returns_native_event_id(
        self, adapter, monkeypatch
    ):
        from gateway import session_context

        monkeypatch.setattr(
            session_context,
            "get_session_env",
            lambda name, default="": {
                "HERMES_SESSION_PLATFORM": "buzz",
                "HERMES_SESSION_CHAT_ID": CHANNEL,
            }.get(name, default),
        )
        monkeypatch.setattr(
            _buzz_mod, "_resolve_buzz_event_read_adapter", lambda: adapter
        )
        adapter.send_image_file = AsyncMock(
            return_value=_buzz_mod.SendResult(
                success=True, message_id="a" * 64
            )
        )

        rendered = await _handle_buzz_send_image(
            {"image_path": "/home/agent/final.png", "caption": "Review"}
        )

        assert json.loads(rendered) == {
            "success": True,
            "message_id": "a" * 64,
        }
        adapter.send_image_file.assert_awaited_once_with(
            CHANNEL, "/home/agent/final.png", caption="Review"
        )

    @pytest.mark.asyncio
    async def test_accepted_send_without_native_event_id_is_unknown(self, adapter, monkeypatch):
        from gateway import session_context

        monkeypatch.setattr(
            session_context,
            "get_session_env",
            lambda name, default="": {
                "HERMES_SESSION_PLATFORM": "buzz",
                "HERMES_SESSION_CHAT_ID": CHANNEL,
            }.get(name, default),
        )
        monkeypatch.setattr(
            _buzz_mod, "_resolve_buzz_event_read_adapter", lambda: adapter
        )
        adapter.send_image_file = AsyncMock(
            return_value=_buzz_mod.SendResult(success=True, message_id=None)
        )

        response = json.loads(
            await _handle_buzz_send_image({"image_path": "/home/agent/final.png"})
        )

        assert response["success"] is False
        assert "delivery outcome is unknown" in response["error"]
        assert "no native event ID" in response["error"]

    @pytest.mark.asyncio
    async def test_relay_failure_preserves_error_and_any_returned_event_id(
        self, adapter, monkeypatch
    ):
        from gateway import session_context

        relay_error = "relay error 422: unsupported media metadata"
        event_id = "b" * 64
        monkeypatch.setattr(
            session_context,
            "get_session_env",
            lambda name, default="": {
                "HERMES_SESSION_PLATFORM": "buzz",
                "HERMES_SESSION_CHAT_ID": CHANNEL,
            }.get(name, default),
        )
        monkeypatch.setattr(
            _buzz_mod, "_resolve_buzz_event_read_adapter", lambda: adapter
        )
        adapter.send_image_file = AsyncMock(
            return_value=_buzz_mod.SendResult(
                success=False, message_id=event_id, error=relay_error
            )
        )

        response = json.loads(
            await _handle_buzz_send_image({"image_path": "/home/agent/final.png"})
        )

        assert response == {
            "success": False,
            "message_id": event_id,
            "error": relay_error,
        }

    @pytest.mark.asyncio
    async def test_rejects_non_buzz_session_without_sending(self, adapter, monkeypatch):
        from gateway import session_context

        monkeypatch.setattr(
            session_context,
            "get_session_env",
            lambda name, default="": {
                "HERMES_SESSION_PLATFORM": "terminal",
                "HERMES_SESSION_CHAT_ID": CHANNEL,
            }.get(name, default),
        )
        monkeypatch.setattr(
            _buzz_mod, "_resolve_buzz_event_read_adapter", lambda: adapter
        )
        adapter.send_image_file = AsyncMock()

        rendered = await _handle_buzz_send_image(
            {"image_path": "/home/agent/final.png"}
        )

        assert json.loads(rendered) == {
            "success": False,
            "error": "buzz_session_unavailable",
        }
        adapter.send_image_file.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_rejects_channel_outside_active_adapter_without_sending(
        self, adapter, monkeypatch
    ):
        from gateway import session_context

        monkeypatch.setattr(
            session_context,
            "get_session_env",
            lambda name, default="": {
                "HERMES_SESSION_PLATFORM": "buzz",
                "HERMES_SESSION_CHAT_ID": "not-watched",
            }.get(name, default),
        )
        monkeypatch.setattr(
            _buzz_mod, "_resolve_buzz_event_read_adapter", lambda: adapter
        )
        adapter.send_image_file = AsyncMock()

        rendered = await _handle_buzz_send_image(
            {"image_path": "/home/agent/final.png"}
        )

        assert json.loads(rendered) == {
            "success": False,
            "error": "buzz_session_unavailable",
        }
        adapter.send_image_file.assert_not_awaited()
