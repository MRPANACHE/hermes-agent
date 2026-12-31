"""R14: a standalone profile never judges or stops the shared default gateway."""
from __future__ import annotations

import time

import pytest

from hermes_cli import gateway_runtime as runtime
from hermes_cli import gateway_runtime_discovery as discovery
from hermes_cli import gateway_runtime_replace as replace
from tests.hermes_cli.test_gateway_runtime_replace_incompatible import (  # noqa: F401  (fixtures)
    _owner_payload, home, owner)


@pytest.fixture
def named(home, monkeypatch):
    """A named profile without a live gateway beside an older default gateway that does answer."""
    profile = home / "profiles" / "solo"
    profile.mkdir(parents=True)
    (home / "config.yaml").write_text("gateway:\n  multiplex_profiles: true\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(replace, "_install_root", lambda: home)

    def identify(control, *, timeout):
        if control == home:
            return _owner_payload(home, 4242, 1)
        raise FileNotFoundError

    monkeypatch.setattr(discovery, "query_identify", identify)
    return profile


def test_a_restarting_standalone_profile_never_reaches_the_default_gateway(named):
    (named / "config.yaml").write_text("gateway:\n  standalone: true\n", encoding="utf-8")

    assert runtime.discover_gateway_endpoint(named).state == "absent"
    assert replace._identify(named, timeout=1) is None
    assert replace.replace_incompatible_owner(named, deadline=time.monotonic() + 5) is None


def test_a_served_profile_still_finds_the_older_default_gateway(named):
    (named / "config.yaml").write_text("{}\n", encoding="utf-8")

    found = runtime.discover_gateway_endpoint(named)
    assert (found.state, found.reason_code) == ("incompatible", "runtime_protocol")
    identified = replace._identify(named, timeout=1)
    assert identified is not None and identified[1]["pid"] == 4242


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("served", [None, [], ["default", "other"], [{"home": "/elsewhere/other"}]])
def test_a_default_gateway_that_does_not_list_the_profile_is_never_stopped(named, home, owner, served, monkeypatch):
    """A broken own config hides ``standalone: true``; the default gateway's record still decides."""
    from gateway.status import get_process_start_time
    (named / "config.yaml").write_text("gateway: [standalone: true\n", encoding="utf-8")
    payload = _owner_payload(home, owner.pid, get_process_start_time(owner.pid))
    if served is not None:
        payload["served_profiles"] = served
    monkeypatch.setattr(replace, "_identify", lambda h, timeout: (home, payload))

    assert replace.replace_incompatible_owner(named, deadline=time.monotonic() + 5) == "owner_unverified"
    assert owner.poll() is None


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("by_name", [True, False])
def test_a_default_gateway_that_serves_the_profile_is_still_replaced(named, home, owner, by_name, monkeypatch):
    from gateway.status import get_process_start_time
    payload = _owner_payload(home, owner.pid, get_process_start_time(owner.pid))
    payload["served_profiles"] = ["default", "solo"] if by_name else [{"home": str(named)}]
    monkeypatch.setattr(replace, "_identify", lambda h, timeout: (home, payload))

    assert replace.replace_incompatible_owner(named, deadline=time.monotonic() + 15) is None
    assert owner.wait(5) is not None
