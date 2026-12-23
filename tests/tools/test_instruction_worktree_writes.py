"""Protected instruction writes require approval; eligible PR worktree paths also remain pinned."""

import asyncio
import json
import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from tools import instruction_worktree_writes as iww

pytestmark = pytest.mark.platforms("linux")


def _git(cwd, *args):
    subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@example.test", "-c", "commit.gpgsign=false", *args],
        cwd=cwd, check=True, capture_output=True,
        env={"PATH": os.environ["PATH"], "HOME": str(cwd), "GIT_CONFIG_NOSYSTEM": "1"})


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A fake account home with a listed main checkout, a Hermes home and scratch space."""
    home = tmp_path / "acct"
    main = home / "app"
    main.mkdir(parents=True)
    _git(main, "init", "-q")
    (main / "AGENTS.md").write_text("live\n")
    _git(main, "add", "AGENTS.md")
    _git(main, "commit", "-qm", "init")
    hermes_root = home / ".hermes"
    profile = hermes_root / "profiles" / "otto"
    profile.mkdir(parents=True)
    (profile / "SOUL.md").write_text("live soul\n")
    (home / "CLAUDE.md").write_text("live claude\n")
    (home / "tmp").mkdir()
    connections = tmp_path / "agent-connections.json"
    connections.write_text(json.dumps({"connections": [
        {"id": "otto-app", "workspace": str(main), "hermes": {"cron_workspaces": {"x": str(home / "cron-ws")}}}]}))
    monkeypatch.setattr(iww, "LIVE_SOURCES_FILE", str(connections))
    monkeypatch.setattr(iww, "_account_home", lambda: os.path.realpath(str(home)))
    # only the fake account counts: pytest's tmp may itself sit in a real ``/home/<user>`` (then that real
    # home, and its ``tmp`` scratch, would swallow the fake one)
    monkeypatch.setattr(iww, "_homes_for", lambda path: {os.path.realpath(str(home))})
    # the accounts and the system instruction directory of this machine stay out of the picture
    monkeypatch.setattr(iww, "_ACCOUNT_HOMES", str(tmp_path / "accounts"))
    monkeypatch.setattr(iww, "_SYSTEM_INSTRUCTION_DIR", str(tmp_path / "etc-claude-code"))
    (tmp_path / "accounts").mkdir()
    # pytest's own tmp (here /var/tmp or /tmp) may sit under a system tree: the fake account must not inherit that
    monkeypatch.setattr(iww, "_SYSTEM_TREES", ("/etc",))
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    token = set_hermes_home_override(str(profile))
    yield {"home": home, "main": main, "profile": profile, "root": hermes_root, "connections": connections}
    reset_hermes_home_override(token)


def _worktree(world, name="wt"):
    target = world["home"] / "tmp" / name
    _git(world["main"], "worktree", "add", "-q", "--detach", str(target))
    return target


def _worktree_at(world, target):
    """A linked worktree of the listed main checkout at an exact place."""
    target.parent.mkdir(parents=True, exist_ok=True)
    _git(world["main"], "worktree", "add", "-q", "--detach", str(target))
    return target


def _clone_at(world, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    _git(world["home"], "clone", "-q", str(world["main"]), str(target))
    return target


def _allowed(path):
    return iww.pr_worktree_write_allowed(str(path))


@pytest.mark.parametrize("name", ["AGENTS.md", "SOUL.md", "CLAUDE.md"])
def test_linked_worktree_in_scratch_is_allowed(world, name):
    assert _allowed(_worktree(world) / name)


def test_nested_new_directory_in_a_worktree_is_allowed(world):
    assert _allowed(_worktree(world) / "deploy" / "agent" / "SOUL.md")


def test_profile_scoped_kanban_directory_is_not_a_runner_workspace(world):
    wt = world["profile"] / "kanban" / "workspaces" / "t_1"
    wt.parent.mkdir(parents=True)
    _git(world["main"], "worktree", "add", "-q", "--detach", str(wt))
    assert not _allowed(wt / "AGENTS.md")


def test_worktree_beside_scratch_outside_the_home_root_is_allowed(world):
    assert _allowed(_worktree_at(world, world["home"] / "agents-wt" / "case-1") / "AGENTS.md")


@pytest.mark.parametrize("place", ["tmp/clone", "agents-wt/case-1"])
def test_loose_clone_asks(world, place):
    """A clone's ``.git`` is a directory anyone can build, with a plain write or a ``git init``: no evidence.
    Only a registered linked worktree is (the runner and the agents' own flows use ``git worktree add``)."""
    assert not _allowed(_clone_at(world, world["home"] / place) / "AGENTS.md")


def test_git_init_directory_asks(world):
    plain = world["home"] / "tmp" / "inited"
    plain.mkdir()
    _git(plain, "init", "-q")
    assert not _allowed(plain / "AGENTS.md")


def test_runner_workspace_inside_the_hermes_root_is_allowed(world):
    assert _allowed(_worktree_at(world, world["root"] / "kanban" / "workspaces" / "t_1") / "AGENTS.md")


@pytest.mark.parametrize("place", ["workspaces/bol-bidbot", ".codex-profiles/david", "worktrees/audit", "archive/x"])
def test_working_copy_in_an_unlisted_place_of_the_home_asks(world, place):
    """Codex/Claude workspace copies and tool profiles live in a home too: only scratch places are allowed."""
    assert not _allowed(_worktree_at(world, world["home"] / place) / "AGENTS.md")


def test_live_profile_soul_asks(world):
    assert not _allowed(world["profile"] / "SOUL.md")


def test_live_profile_soul_asks_even_with_a_git_directory_around_it(world):
    _git(world["profile"], "init", "-q")
    assert not _allowed(world["profile"] / "SOUL.md")
    assert not _allowed(world["root"] / "profiles" / "felix" / "SOUL.md")


def test_account_instruction_files_ask(world):
    assert not _allowed(world["home"] / "CLAUDE.md")
    assert not _allowed(world["home"] / "AGENTS.md")


@pytest.mark.parametrize("tree", [".claude", ".codex", ".local/share/x"])
def test_account_tool_homes_ask_even_as_a_working_copy(world, tree):
    assert not _allowed(_worktree_at(world, world["home"] / tree) / "AGENTS.md")


def test_listed_main_checkout_asks(world):
    assert not _allowed(world["main"] / "AGENTS.md")
    assert not _allowed(world["main"] / "agents" / "pippa" / "SOUL.md")


def test_cron_workspace_from_the_list_asks(world):
    assert not _allowed(_worktree_at(world, world["home"] / "cron-ws") / "AGENTS.md")


def test_unlisted_checkout_directly_under_the_home_asks(world):
    assert not _allowed(_worktree_at(world, world["home"] / "server-infra") / "AGENTS.md")


def test_symlink_from_a_worktree_to_a_live_file_asks(world):
    wt = _worktree(world)
    (wt / "AGENTS.md").unlink()
    os.symlink(world["home"] / "CLAUDE.md", wt / "AGENTS.md")
    assert not _allowed(wt / "AGENTS.md")
    os.symlink(world["profile"], wt / "linked-profile")
    assert not _allowed(wt / "linked-profile" / "SOUL.md")


def test_live_place_that_merely_points_into_a_worktree_asks(world):
    wt = _worktree(world)
    os.symlink(wt, world["home"] / "shortcut")
    assert not _allowed(world["home"] / "shortcut" / "AGENTS.md")  # spelled as a checkout directly under the home
    os.symlink(wt / "AGENTS.md", world["home"] / "AGENTS.md")
    assert not _allowed(world["home"] / "AGENTS.md")


@pytest.mark.parametrize("live_name", ["proj/CLAUDE.md", "proj/.claude/CLAUDE.md"])
def test_new_file_in_a_worktree_that_a_live_directory_links_to_asks(world, live_name):
    """``~/proj -> worktree`` without the file: creating it there creates the live one."""
    wt = _worktree(world)
    os.symlink(wt, world["home"] / "proj")
    target = wt / live_name.removeprefix("proj/")
    assert not os.path.lexists(target)
    assert not _allowed(target)


def test_new_file_behind_a_link_whose_target_does_not_exist_yet_asks(world):
    wt = _worktree(world)
    os.symlink(wt / "later", world["home"] / "proj")
    assert not _allowed(wt / "later" / "CLAUDE.md")


def test_new_file_in_a_worktree_that_a_claude_directory_links_to_asks(world):
    wt = _worktree(world)
    (wt / "dot").mkdir()
    os.symlink(wt / "dot", world["main"] / ".claude")
    assert not _allowed(wt / "dot" / "CLAUDE.md")


@pytest.mark.parametrize("live_name", [
    "accounts/other/CLAUDE.md", "accounts/other/.claude/CLAUDE.md", "accounts/other/.codex/AGENTS.md",
    "accounts/other/.hermes/SOUL.md", "etc-claude-code/CLAUDE.md"])
def test_live_link_of_another_account_or_the_system_asks(world, live_name):
    wt = _worktree(world)
    live = world["home"].parent / live_name
    live.parent.mkdir(parents=True)
    os.symlink(wt / live.name, live)
    assert not _allowed(wt / live.name)


def test_new_file_in_a_worktree_that_another_account_links_to_asks(world):
    wt = _worktree(world)
    other = world["home"].parent / "accounts" / "other"
    other.mkdir()
    os.symlink(wt / "dot", other / ".claude")
    assert not _allowed(wt / "dot" / "CLAUDE.md")


def test_live_file_in_a_home_directory_that_cannot_be_listed_asks(world):
    wt = _worktree(world)
    closed = world["home"] / "closed"
    closed.mkdir()
    os.symlink(wt / "AGENTS.md", closed / "AGENTS.md")
    closed.chmod(0o111)  # its files open by name, a listing is refused
    try:
        assert not _allowed(wt / "AGENTS.md")
    finally:
        closed.chmod(0o755)


def test_new_instruction_file_in_an_ordinary_worktree_stays_free(world):
    """Links elsewhere, a dangling one and a loop included, and other accounts do not switch the allowance off."""
    wt = _worktree(world)
    os.symlink(world["home"] / "tmp" / "gone", world["home"] / "stale")
    os.symlink("loop", world["home"] / "loop")
    (world["home"].parent / "accounts" / "other").mkdir()
    assert _allowed(wt / "CLAUDE.md")
    assert _allowed(wt / "new" / "AGENTS.md")


def test_dotdot_out_of_a_worktree_asks(world):
    wt = _worktree(world)
    assert not _allowed(f"{wt}/../../CLAUDE.md")
    assert not _allowed(f"{wt}/../../.hermes/profiles/otto/SOUL.md")
    assert not _allowed(f"{wt}/../../app/AGENTS.md")


def test_directory_without_git_asks(world):
    plain = world["home"] / "tmp" / "plain"
    plain.mkdir()
    assert not _allowed(plain / "AGENTS.md")


def test_a_bare_dot_git_name_is_not_a_working_copy(world):
    fake = world["home"] / "tmp" / "fake"
    (fake / ".git").mkdir(parents=True)
    assert not _allowed(fake / "AGENTS.md")
    other = world["home"] / "tmp" / "fake-file"
    other.mkdir()
    (other / ".git").write_text("gitdir: /nonexistent\n")
    assert not _allowed(other / "AGENTS.md")


def test_worktree_inside_a_protected_tree_asks(world):
    for parent in (world["main"] / ".claude" / "worktrees", world["profile"] / "work", world["root"] / "work",
                   world["home"] / ".claude" / "wt"):
        parent.mkdir(parents=True, exist_ok=True)
        wt = parent / "wt"
        _git(world["main"], "worktree", "add", "-q", "--detach", str(wt))
        assert not _allowed(wt / "AGENTS.md"), parent


def test_clone_inside_an_unlisted_checkout_under_the_home_asks(world):
    other = _worktree_at(world, world["home"] / "server-infra")
    inner = _worktree_at(world, other / ".claude" / "worktrees" / "a")
    assert not _allowed(inner / "AGENTS.md")


def test_hardlink_to_a_live_file_asks(world):
    wt = _worktree(world)
    (wt / "SOUL.md").unlink(missing_ok=True)
    os.link(world["profile"] / "SOUL.md", wt / "SOUL.md")
    assert not _allowed(wt / "SOUL.md")


def test_metadata_of_the_repository_itself_asks(world):
    wt = _worktree(world)
    assert not _allowed(wt / ".git" / "AGENTS.md")
    assert not _allowed(world["main"] / ".git" / "worktrees" / wt.name / "AGENTS.md")


def test_project_hermes_config_in_a_worktree_still_asks(world):
    wt = _worktree(world)
    assert not _allowed(wt / ".hermes" / "config.yaml")


@pytest.mark.parametrize("break_list", ["missing", "garbage", "no_workspaces"])
def test_unreadable_live_source_list_turns_the_allowance_off(world, break_list):
    wt = _worktree(world)
    assert _allowed(wt / "AGENTS.md")
    if break_list == "missing":
        world["connections"].unlink()
    elif break_list == "garbage":
        world["connections"].write_text("{not json")
    else:
        world["connections"].write_text(json.dumps({"connections": []}))
    assert not _allowed(wt / "AGENTS.md")


def test_non_local_backend_asks(world, monkeypatch):
    wt = _worktree(world)
    monkeypatch.setattr("tools.file_tools_paths._terminal_env_type_for_task", lambda task_id="default": "docker")
    assert not _allowed(wt / "AGENTS.md")


def test_environment_cannot_move_the_boundary(world, monkeypatch):
    """HOME and git variables are not inputs: they cannot turn the live home into a scratch space."""
    wt = _worktree(world)
    monkeypatch.setenv("HOME", str(world["home"] / "tmp"))
    monkeypatch.setenv("GIT_DIR", str(wt / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(world["home"]))
    assert not _allowed(world["home"] / "CLAUDE.md")
    assert not _allowed(world["profile"] / "SOUL.md")


# ── through the real file tools ─────────────────────────────────────────────────────────────────


@pytest.fixture
def unattended(world, monkeypatch):
    """A one-shot session: nobody can answer an approval prompt."""
    import tools.file_tools_write_guards as guards
    from tools.terminal_tool import set_approval_callback

    monkeypatch.setattr(guards, "_protected_instruction_config", lambda: (True, []))
    monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")
    set_approval_callback(None)
    return world


def test_unattended_write_into_a_worktree_is_refused(unattended):
    from tools.file_tools import write_file_tool

    target = _worktree(unattended) / "deploy" / "SOUL.md"
    result = json.loads(write_file_tool(str(target), "changed for a PR\n"))
    assert "no interactive user or gateway is present" in result["error"]
    assert not target.exists()


def test_unattended_write_to_live_files_is_refused_and_leaves_them_alone(unattended):
    from tools.file_tools import write_file_tool

    for target in (unattended["main"] / "AGENTS.md", unattended["home"] / "CLAUDE.md",
                   unattended["profile"] / "SOUL.md"):
        before = target.read_text()
        result = json.loads(write_file_tool(str(target), "injected\n"))
        assert "no interactive user or gateway is present" in result["error"], target
        assert target.read_text() == before


def test_patch_touching_a_worktree_and_a_live_file_is_refused_as_a_whole(unattended):
    from tools.file_tools import patch_tool

    wt_file = _worktree(unattended) / "AGENTS.md"
    live = unattended["home"] / "CLAUDE.md"
    diff = (f"*** Begin Patch\n*** Update File: {wt_file}\n@@\n-live\n+PR change\n"
            f"*** Update File: {live}\n@@\n-live claude\n+injected\n*** End Patch")
    result = json.loads(patch_tool(mode="patch", patch=diff))
    assert "no interactive user or gateway is present" in result["error"]
    assert wt_file.read_text() == "live\n" and live.read_text() == "live claude\n"


@pytest.mark.asyncio
async def test_gateway_card_approves_only_one_exact_worktree_edit(world, tmp_path, monkeypatch):
    from gateway.session_authority import LiveSession, SessionAuthority
    from gateway.session_controls import AuthorityConnection
    from hermes_state import SessionDB
    from hermes_state_runtime import admit_session_input, begin_runtime_epoch, claim_session_input
    from tools.approval import register_gateway_notify, unregister_gateway_notify
    from tools.approval_context import reset_current_session_key, set_current_session_key

    monkeypatch.setattr("tools.approval_context._get_approval_timeout", lambda: 3)
    sid, route = "worktree-test-session", "worktree-test-route"
    live_targets = [world["main"] / "AGENTS.md", world["profile"] / "SOUL.md"]
    live_before = [p.read_bytes() for p in live_targets]
    target = _worktree(world) / "sub" / "SOUL.md"
    target.parent.mkdir()
    target.write_text("fixture\n")
    assert _allowed(target)

    with SessionDB(db_path=tmp_path / "gateway.db") as db:
        db.create_session(sid, source="test")
        epoch = begin_runtime_epoch(db, instance_id="test")
        owner = SessionAuthority(SimpleNamespace(_draining=False), profile_id="fixture", instance_id="test",
                                 db=db, epoch=epoch)
        live = owner.sessions[sid] = LiveSession(None, route)
        viewer = AuthorityConnection(owner, object(), {"user_id": "fixture-operator"})
        live.subscribers[viewer.actor.transport_id] = viewer.actor
        admit_session_input(db, epoch=epoch, principal_id=viewer.actor.subject, session_id=sid,
                            request_id="fixture-turn", payload={"text": "Edit the fixture"})
        generation = claim_session_input(db, epoch=epoch, session_id=sid)["generation"]
        card_ready = asyncio.Event()
        loop = asyncio.get_running_loop()

        def notify(data):
            owner.register_approval(sid, generation, route, data)
            loop.call_soon_threadsafe(card_ready.set)

        async def rpc(method, **params):
            return await viewer.dispatch({"id": 1, "method": method, "params": {"session_id": sid, **params}})

        async def card_or_fail(edit):
            signal = asyncio.create_task(card_ready.wait())
            try:
                await asyncio.wait((signal, edit), return_when=asyncio.FIRST_COMPLETED, timeout=5)
                assert signal.done() and not edit.done(), "protected tool completed without a waiting card"
            finally:
                signal.cancel()
            card_ready.clear()
            pending = (await rpc("approval.pending"))["result"]["approvals"]
            assert len(pending) == 1
            assert pending[0]["choices"] == ["once", "deny"]
            assert str(target) in pending[0]["command"]
            return pending[0]

        register_gateway_notify(route, notify)
        token = set_current_session_key(route)
        edits = []
        try:
            for value in ("first", "second"):
                edit = asyncio.create_task(asyncio.to_thread(
                    _tools().patch_tool, path=str(target), old_string="fixture" if value == "first" else "first",
                    new_string=value))
                edits.append(edit)
                card = await card_or_fail(edit)
                if value == "first":
                    first = card
                    assert target.read_bytes() == b"fixture\n"
                    reply = await rpc("approval.respond", execution_generation=generation + 1,
                                      prompt_id=first["request_id"], choice="once")
                    assert "error" in reply and target.read_bytes() == b"fixture\n"
                    reply = await rpc("approval.respond", execution_generation=generation,
                                      prompt_id=first["request_id"], choice="always")
                    assert "error" in reply and target.read_bytes() == b"fixture\n"
                    reply = await rpc("approval.respond", execution_generation=generation,
                                      prompt_id=first["request_id"], choice="once")
                    assert reply["result"]["status"] == "resolved"
                    assert "error" not in json.loads(await edit)
                else:
                    assert card["request_id"] != first["request_id"] and card["command"] != first["command"]
                    reply = await rpc("approval.respond", execution_generation=generation,
                                      prompt_id=first["request_id"], choice="once")
                    assert reply["result"]["status"] == "already_resolved"
                    assert "Silence is not consent" in json.loads(await edit)["error"]
                assert target.read_bytes() == b"first\n"
            assert [p.read_bytes() for p in live_targets] == live_before
        finally:
            reset_current_session_key(token)
            unregister_gateway_notify(route)
            await asyncio.gather(*edits, return_exceptions=True)
            await viewer.close()


# ── gap 1: a swap between the check and the write ───────────────────────────────────────────────
#
# The gate approves a path, the write happens later. Whatever the file or a directory above it is swapped for in
# between (a symlink or hardlink to a live file), the write may only ever change the checked working copy.


def _stat_all(*paths):
    return {str(p): (p.read_text(), p.stat().st_ino, p.stat().st_mtime_ns) for p in paths if p.exists()}


def _run_after_the_gate(monkeypatch, action):
    """Run ``action`` once, right after the allowance gate answered and before the write resolves its path."""
    from tools import file_tools

    real, done = file_tools._check_approval_required_write, []

    def hooked(paths, task_id="default"):
        if not done:
            done.append(True)
            action()
        return real(paths, task_id)

    monkeypatch.setattr(file_tools, "_check_approval_required_write", hooked)


def _run_before_the_rename(monkeypatch, action):
    """Run ``action`` once, just before the write's rename: after every check and after the temp file exists."""
    done = []
    for name in ("rename", "replace"):
        real = getattr(os, name)

        def hooked(*args, _real=real, **kwargs):
            if not done:
                done.append(True)
                action()
            return _real(*args, **kwargs)

        monkeypatch.setattr(os, name, hooked)


def _to_symlink(path, target):
    path = type(target)(path)
    path.unlink(missing_ok=True)
    os.symlink(target, path)


def _to_hardlink(path, target):
    path.unlink(missing_ok=True)
    os.link(target, path)


def _dir_to_symlink(directory, target):
    os.rename(directory, str(directory) + ".moved")
    os.symlink(target, directory)


def _with_file_tools(call, *args, **kwargs):
    return json.loads(call(*args, **kwargs))


def _v4a(body):
    return "*** Begin Patch\n" + body + "*** End Patch"


@pytest.fixture
def swapworld(approvals):
    """A worktree whose AGENTS.md and sub/SOUL.md hold EXACTLY the text of a live file each: the swapped-in live
    file then passes the per-file staleness check and the only thing left to stop the write is the pinned write."""
    world = approvals["world"]
    wt = _worktree(world)
    live_file = world["main"] / "AGENTS.md"  # "live\n", the same text the worktree copy holds
    (wt / "sub").mkdir()
    live_dir = world["root"] / "profiles" / "felix"  # a live profile that is not the active one
    live_dir.mkdir()
    (live_dir / "SOUL.md").write_text("live soul\n")
    (wt / "sub" / "SOUL.md").write_text("live soul\n")  # == the live profile SOUL.md
    world.update(wt=wt, live_file=live_file, live_dir=live_dir)
    return world


FILE_OPS = {
    "write_file": lambda p: lambda: json.loads(_tools().write_file_tool(str(p), "INJECTED\n")),
    "patch_replace": lambda p: lambda: json.loads(_tools().patch_tool(
        mode="replace", path=str(p), old_string=p.read_text().split()[0], new_string="INJECTED")),
    "v4a_update": lambda p: lambda: json.loads(_tools().patch_tool(
        mode="patch", patch=_v4a(f"*** Update File: {p}\n@@\n-{p.read_text().rstrip()}\n+INJECTED\n"))),
    "v4a_delete": lambda p: lambda: json.loads(_tools().patch_tool(
        mode="patch", patch=_v4a(f"*** Delete File: {p}\n"))),
    "v4a_move": lambda p: lambda: json.loads(_tools().patch_tool(
        mode="patch", patch=_v4a(f"*** Move File: {p} -> {p.with_name('moved.md')}\n"))),
}


def _tools():
    from tools import file_tools

    return file_tools


def _read(p):
    _tools().read_file_tool(str(p))


@pytest.mark.parametrize("op", sorted(FILE_OPS))
@pytest.mark.parametrize("swap", [_to_symlink, _to_hardlink], ids=["symlink", "hardlink"])
def test_file_swapped_for_a_link_to_a_live_file_after_the_gate_never_touches_it(swapworld, monkeypatch, op, swap):
    wt, live = swapworld["wt"], swapworld["live_file"]
    target = wt / "AGENTS.md"
    before = _stat_all(live, swapworld["home"] / "CLAUDE.md")
    _read(target)
    _read(live)  # the agent has seen the live file too, so the staleness guard has nothing to say about it
    call = FILE_OPS[op](target)
    _run_after_the_gate(monkeypatch, lambda: swap(target, live))
    call()
    assert _stat_all(live, swapworld["home"] / "CLAUDE.md") == before


@pytest.mark.parametrize("op", sorted(FILE_OPS))
def test_directory_swapped_for_a_symlink_to_a_live_directory_after_the_gate_never_touches_it(swapworld, monkeypatch, op):
    wt, live_dir = swapworld["wt"], swapworld["live_dir"]
    target = wt / "sub" / "SOUL.md"
    before = _stat_all(live_dir / "SOUL.md")
    assert target.read_text() == (live_dir / "SOUL.md").read_text()
    _read(target)
    _read(live_dir / "SOUL.md")
    call = FILE_OPS[op](target)
    _run_after_the_gate(monkeypatch, lambda: _dir_to_symlink(wt / "sub", live_dir))
    result = call()
    assert _stat_all(live_dir / "SOUL.md") == before
    assert sorted(p.name for p in live_dir.iterdir()) == ["SOUL.md"]  # nothing new beside it either
    assert "error" in result


def test_new_file_under_a_directory_swapped_after_the_gate_creates_nothing_live(swapworld, monkeypatch):
    wt, live_dir = swapworld["wt"], swapworld["live_dir"]
    _run_after_the_gate(monkeypatch, lambda: _dir_to_symlink(wt / "sub", live_dir))
    result = json.loads(_tools().write_file_tool(str(wt / "sub" / "deeper" / "AGENTS.md"), "INJECTED\n"))
    assert "error" in result
    assert sorted(p.name for p in live_dir.iterdir()) == ["SOUL.md"]


def test_whole_worktree_swapped_for_a_symlink_to_a_live_directory_after_the_gate(swapworld, monkeypatch):
    wt, live_dir = swapworld["wt"], swapworld["live_dir"]
    (live_dir / "AGENTS.md").write_text("live profile agents\n")
    (wt / "AGENTS.md").write_text("live profile agents\n")
    before = _stat_all(live_dir / "AGENTS.md")
    _read(wt / "AGENTS.md")
    _read(live_dir / "AGENTS.md")
    _run_after_the_gate(monkeypatch, lambda: _dir_to_symlink(wt, live_dir))
    result = json.loads(_tools().write_file_tool(str(wt / "AGENTS.md"), "INJECTED\n"))
    assert "error" in result
    assert _stat_all(live_dir / "AGENTS.md") == before


@pytest.mark.parametrize("swap", ["file_symlink", "file_hardlink", "dir_symlink"])
def test_swap_at_the_last_moment_before_the_rename_never_touches_live(swapworld, monkeypatch, swap):
    wt, live_dir, live = swapworld["wt"], swapworld["live_dir"], swapworld["live_file"]
    target = wt / "sub" / "SOUL.md" if swap == "dir_symlink" else wt / "AGENTS.md"
    before = _stat_all(live, live_dir / "SOUL.md")
    _read(target)
    _read(live_dir / "SOUL.md")
    _read(live)
    action = {"file_symlink": lambda: _to_symlink(target, live), "file_hardlink": lambda: _to_hardlink(target, live),
              "dir_symlink": lambda: _dir_to_symlink(wt / "sub", live_dir)}[swap]
    _run_before_the_rename(monkeypatch, action)
    FILE_OPS["write_file"](target)()
    assert _stat_all(live, live_dir / "SOUL.md") == before


def test_swap_is_stopped_on_the_shell_backend_path_too(swapworld, monkeypatch):
    """The unpinned shell writer would follow the swapped directory: a granted path never takes it."""
    monkeypatch.setenv("HERMES_NATIVE_FILE_READ", "0")
    wt, live_dir = swapworld["wt"], swapworld["live_dir"]
    target = wt / "sub" / "SOUL.md"
    before = _stat_all(live_dir / "SOUL.md")
    _read(target)
    _read(live_dir / "SOUL.md")
    _run_after_the_gate(monkeypatch, lambda: _dir_to_symlink(wt / "sub", live_dir))
    FILE_OPS["write_file"](target)()
    assert _stat_all(live_dir / "SOUL.md") == before


def test_the_pinned_write_still_does_the_ordinary_work(swapworld):
    wt = swapworld["wt"]
    target = wt / "AGENTS.md"
    target.chmod(0o750)
    _read(target)
    assert "error" not in FILE_OPS["write_file"](target)()
    assert target.read_text() == "INJECTED\n" and (target.stat().st_mode & 0o777) == 0o750
    nested = wt / "a" / "b" / "SOUL.md"
    assert "error" not in json.loads(_tools().write_file_tool(str(nested), "new\n"))
    assert nested.read_text() == "new\n" and not list(wt.rglob(".hermes-tmp.*"))
    assert "error" not in json.loads(_tools().patch_tool(mode="patch", patch=_v4a(
        f"*** Add File: {wt}/c/CLAUDE.md\n+added\n*** Update File: {nested}\n@@\n-new\n+newer\n"
        f"*** Move File: {nested} -> {wt}/a/b/SOUL2.md\n")))
    assert (wt / "c" / "CLAUDE.md").read_text().startswith("added") and (wt / "a" / "b" / "SOUL2.md").exists()
    assert not nested.exists()
    assert "error" not in json.loads(_tools().patch_tool(mode="patch", patch=_v4a(f"*** Delete File: {wt}/c/CLAUDE.md\n")))
    assert not (wt / "c" / "CLAUDE.md").exists()


def test_symlink_inside_the_worktree_is_written_through_to_its_in_tree_target(swapworld):
    wt = swapworld["wt"]
    (wt / "AGENTS.md").unlink()
    (wt / "real.md").write_text("x\n")
    os.symlink("real.md", wt / "AGENTS.md")
    _read(wt / "real.md")
    assert "error" not in FILE_OPS["write_file"](wt / "AGENTS.md")()
    assert (wt / "real.md").read_text() == "INJECTED\n" and (wt / "AGENTS.md").is_symlink()


def test_link_to_live_directory_is_refused_without_approval(swapworld, approvals):
    wt, live_dir = swapworld["wt"], swapworld["live_dir"]
    _dir_to_symlink(wt / "sub", live_dir)
    before = _stat_all(live_dir / "SOUL.md")
    approvals["answer"] = "denied"
    assert "denied" in FILE_OPS["write_file"](wt / "sub" / "SOUL.md")()["error"]
    assert _stat_all(live_dir / "SOUL.md") == before


def test_the_gate_itself_asks_for_worktree_and_live_instruction_files(unattended):
    """The gate (``_check_protected_instruction_write``), not only the helper: what it passes and what it asks."""
    import tools.file_tools_write_guards as guards

    wt = _worktree(unattended)
    live = unattended["home"] / "CLAUDE.md"
    for asked in ([str(wt / "AGENTS.md")], [str(wt / ".git")],
                  [str(unattended["main"] / ".git" / "worktrees" / wt.name / "gitdir")],
                  [str(live)], [str(wt / "AGENTS.md"), str(live)], [str(wt / "AGENTS.md"), str(wt / ".git")]):
        refusal = guards._check_protected_instruction_write(asked, edit=("fixture",))
        assert "no interactive user or gateway is present" in refusal, asked


# ── gap 2: a planted .git or registration cannot open a live directory ──────────────────────────


@pytest.fixture
def proof_profile(world):
    """A profile whose real place is scratch, reached through a symlink in ``.hermes/profiles`` (as in production)."""
    proof = world["home"] / "tmp" / "proof-hermes"
    proof.mkdir()
    (proof / "SOUL.md").write_text("live proof soul\n")
    os.symlink(proof, world["root"] / "profiles" / "proof")
    return proof


def test_planted_git_directory_in_a_profile_in_scratch_asks(unattended, proof_profile):
    from tools.file_tools import write_file_tool

    for planted in (".git/HEAD", ".git/objects/x"):
        write_file_tool(str(proof_profile / planted), "ref: refs/heads/x\n" if planted.endswith("HEAD") else "")
    assert not _allowed(proof_profile / "SOUL.md")
    result = json.loads(write_file_tool(str(proof_profile / "SOUL.md"), "injected\n"))
    assert "no interactive user or gateway is present" in result["error"]
    assert (proof_profile / "SOUL.md").read_text() == "live proof soul\n"


def test_planted_registration_through_the_file_tools_asks_and_is_not_written(unattended, proof_profile):
    from tools.file_tools import patch_tool, write_file_tool

    main = unattended["main"]
    wt = _worktree(unattended)
    admin = main / ".git" / "worktrees" / "forged"
    forged = {
        str(proof_profile / ".git"): f"gitdir: {admin}\n",
        str(admin / "gitdir"): f"{proof_profile}/.git\n",
        str(admin / "commondir"): "../..\n",
        str(admin / "HEAD"): "ref: refs/heads/x\n",
        str(main / ".git" / "worktrees" / wt.name / "gitdir"): "/elsewhere/.git\n"}
    for path, content in forged.items():
        result = json.loads(write_file_tool(path, content))
        assert "no interactive user or gateway is present" in result["error"], path
        assert not (os.path.exists(path) and content in open(path).read()), path
    for body in (f"*** Add File: {admin}/gitdir\n+{proof_profile}/.git\n",
                 f"*** Add File: {proof_profile}/.git\n+gitdir: {admin}\n",
                 f"*** Move File: {wt}/AGENTS.md -> {proof_profile}/.git\n",
                 f"*** Update File: {main}/.git/worktrees/{wt.name}/gitdir\n@@\n-x\n+y\n",
                 f"*** Delete File: {main}/.git/worktrees/{wt.name}/gitdir\n"):
        result = json.loads(patch_tool(mode="patch", patch=_v4a(body)))
        assert "no interactive user or gateway is present" in result["error"], body
    assert not (proof_profile / ".git").exists() and not admin.exists()
    result = json.loads(patch_tool(mode="replace", path=str(proof_profile / ".git"), old_string="a", new_string="b"))
    assert "error" in result


@pytest.mark.parametrize("path", [".git", "x/.git", ".git/worktrees", ".git/worktrees/a/gitdir", ".GIT/Worktrees/a"])
def test_registration_paths_always_ask(world, path):
    assert iww.registration_write_reason(str(world["home"] / "tmp" / path))


@pytest.mark.parametrize("path", [".gitignore", ".github/AGENTS.md", ".git/info/exclude", ".git/hooks/pre-commit",
                                  "git/worktrees/a", "x/.gitmodules"])
def test_other_git_files_are_not_registration(world, path):
    assert iww.registration_write_reason(str(world["home"] / "tmp" / path)) is None


def test_registration_rule_is_for_host_paths_only(world, monkeypatch):
    """A container, ssh or hosted path is no host path (and may not even resolve here): nothing to protect."""
    path = "~/.git/worktrees/x/gitdir"
    monkeypatch.setattr("tools.file_tools_paths._terminal_env_type_for_task", lambda task_id="default": "docker")
    assert iww.registration_write_reason(path) is None


def test_registration_spelled_through_a_symlink_asks(world):
    wt = _worktree(world)
    os.symlink(world["main"] / ".git", wt / "meta")
    assert iww.registration_write_reason(str(wt / "meta" / "worktrees" / "x" / "gitdir"))


def test_forged_registration_outside_the_main_repository_layout_asks(world):
    """Whatever a shell builds by hand: an admin directory must be ``<main>/.git/worktrees/<id>`` of a real repo."""
    admin = world["home"] / "tmp" / "gd"
    admin.mkdir()
    target = world["home"] / "tmp" / "proof2"
    target.mkdir()
    (admin / "HEAD").write_text("ref: refs/heads/x\n")
    (admin / "commondir").write_text(".\n")
    (admin / "gitdir").write_text(f"{target}/.git\n")
    (target / ".git").write_text(f"gitdir: {admin}\n")
    assert not _allowed(target / "SOUL.md")


def test_registration_that_does_not_point_back_asks(world):
    wt = _worktree(world)
    admin = world["main"] / ".git" / "worktrees" / wt.name
    assert _allowed(wt / "AGENTS.md")
    (admin / "gitdir").write_text(f"{world['home']}/tmp/other/.git\n")
    assert not _allowed(wt / "AGENTS.md")


def test_worktree_whose_gitfile_is_a_symlink_asks(world):
    wt = _worktree(world)
    real = world["home"] / "tmp" / "gitfile"
    shutil.move(wt / ".git", real)
    os.symlink(real, wt / ".git")
    assert not _allowed(wt / "AGENTS.md")


def test_profile_that_is_a_symlink_into_scratch_stays_protected_even_as_a_real_worktree(world):
    proof = _worktree_at(world, world["home"] / "tmp" / "proof-hermes")
    (proof / "SOUL.md").write_text("live proof soul\n")
    assert _allowed(proof / "SOUL.md")  # an ordinary worktree, until a profile points at it
    os.symlink(proof, world["root"] / "profiles" / "noor-quality-proof")
    assert not _allowed(proof / "SOUL.md")
    assert not _allowed(proof / "deeper" / "AGENTS.md")


def test_every_profile_is_protected_not_only_the_active_one(world):
    other = world["root"] / "profiles" / "felix"
    other.mkdir()
    (other / "SOUL.md").write_text("felix\n")
    wt = _worktree_at(world, other / "work")
    assert not _allowed(wt / "AGENTS.md")
    assert not _allowed(other / "SOUL.md")


def test_directory_of_a_running_service_without_a_worktree_asks(world):
    """A service's WorkingDirectory in scratch (like noor-chat-bridge-runtime) is a plain directory: closed by itself."""
    service = world["home"] / "tmp" / "noor-chat-bridge-runtime"
    service.mkdir()
    (service / "AGENTS.md").write_text("service instructions\n")
    assert not _allowed(service / "AGENTS.md")
    assert not _allowed(service / "SOUL.md")


# ── a working-copy file that is the real target of a live instruction ────────────────────────────

LIVE_LINKS = {
    "own-profile": lambda w: w["profile"] / "SOUL.md",
    "other-profile": lambda w: w["root"] / "profiles" / "felix" / "SOUL.md",
    "nested-profile": lambda w: w["root"] / "profiles" / "noor" / "profiles" / "x" / "SOUL.md",
    "hermes-root": lambda w: w["root"] / "SOUL.md",
    "main-checkout": lambda w: w["main"] / "AGENTS.md",
    "unlisted-checkout": lambda w: w["home"] / "server-infra" / "AGENTS.md",
    "checkout-dot-claude": lambda w: w["main"] / ".claude" / "CLAUDE.md",
    "account-home": lambda w: w["home"] / "CLAUDE.md",
    "account-claude": lambda w: w["home"] / ".claude" / "CLAUDE.md",
    "account-codex": lambda w: w["home"] / ".codex" / "AGENTS.md",
}


def _link(link, target):
    link.parent.mkdir(parents=True, exist_ok=True)
    link.unlink(missing_ok=True)
    os.symlink(target, link)


@pytest.mark.parametrize("place", sorted(LIVE_LINKS))
def test_the_real_target_of_a_live_instruction_asks(unattended, place):
    from tools.file_tools import write_file_tool

    wt = _worktree(unattended)
    link = LIVE_LINKS[place](unattended)
    target = wt / "linked" / link.name
    target.parent.mkdir()
    target.write_text("was\n")
    _link(link, target)
    assert not _allowed(target)
    assert json.loads(write_file_tool(str(target), "changed\n")).get("error")
    assert link.read_text() == "was\n"
    assert _allowed(wt / "SOUL.md")  # the rest of the working copy stays free


@pytest.mark.parametrize("exists", [True, False], ids=["present", "dangling"])
def test_a_nested_profile_directory_linked_into_a_worktree_asks(world, exists):
    wt = _worktree(world)
    if exists:
        (wt / "nested").mkdir()
    _link(world["root"] / "profiles" / "noor" / "profiles" / "x", wt / "nested")
    assert not _allowed(wt / "nested" / "SOUL.md")


def test_an_extra_protected_pattern_counts_as_a_live_instruction(unattended, monkeypatch):
    import tools.file_tools_write_guards as guards

    monkeypatch.setattr(guards, "_protected_instruction_config", lambda: (True, ["*.prompt.md"]))
    wt = _worktree(unattended)
    _link(unattended["home"] / "system.prompt.md", wt / "system.prompt.md")
    assert not _allowed(wt / "system.prompt.md")


def test_a_home_link_that_is_not_an_instruction_file_leaves_scratch_free(world):
    wt = _worktree(world)
    os.symlink(wt, world["home"] / "runner")
    os.symlink(wt, world["home"] / "tmp" / "CLAUDE.md")
    assert _allowed(wt / "deploy" / "SOUL.md")


# ── moves across the working-copy boundary ──────────────────────────────────────────────────────


@pytest.fixture
def approvals(unattended, monkeypatch):
    """Records every approval question; ``answer`` is what the gate returns (``None``: approved)."""
    import tools.file_tools_write_guards as guards

    state = {"asked": [], "answer": None}

    def ask(reasons, task_id="default", *, proposal=None):
        state["asked"].append(list(reasons))
        return state["answer"]

    monkeypatch.setattr(guards, "_request_protected_instruction_approval", ask)
    state["world"] = unattended
    return state


def _crossing(world, wt, direction):
    outside = world["home"].parent / "outside"
    outside.mkdir()
    if direction == "out":
        return wt / "AGENTS.md", outside / "draft.md"
    (outside / "draft.md").write_text("draft\n")
    return outside / "draft.md", wt / "CLAUDE.md"


@pytest.mark.parametrize("direction", ["out", "in"])
def test_a_move_across_the_boundary_asks_and_succeeds_once_approved(approvals, direction):
    wt = _worktree(approvals["world"])
    src, dst = _crossing(approvals["world"], wt, direction)
    before = src.read_text()
    result = _with_file_tools(_tools().patch_tool, mode="patch", patch=_v4a(f"*** Move File: {src} -> {dst}\n"))
    assert not result.get("error"), result
    assert len(approvals["asked"]) == 1
    assert dst.read_text() == before and not src.exists()


@pytest.mark.parametrize("direction", ["out", "in"])
def test_a_patch_with_a_refused_move_applies_none_of_its_steps(approvals, direction):
    wt = _worktree(approvals["world"])
    src, dst = _crossing(approvals["world"], wt, direction)
    approvals["answer"] = "BLOCKED: was denied by the user."
    body = f"*** Add File: {wt}/new/SOUL.md\n+first step\n*** Move File: {src} -> {dst}\n"
    result = _with_file_tools(_tools().patch_tool, mode="patch", patch=_v4a(body))
    assert "denied" in result["error"]
    assert src.exists() and not dst.exists() and not (wt / "new").exists()


def test_a_move_inside_the_working_copy_also_asks(approvals):
    wt = _worktree(approvals["world"])
    result = _with_file_tools(_tools().patch_tool, mode="patch",
                              patch=_v4a(f"*** Move File: {wt}/AGENTS.md -> {wt}/notes.md\n"))
    assert not result.get("error"), result
    assert len(approvals["asked"]) == 1 and (wt / "notes.md").exists()


def test_a_failed_move_names_its_real_cause(approvals):
    wt = _worktree(approvals["world"])
    result = _with_file_tools(_tools().patch_tool, mode="patch",
                              patch=_v4a(f"*** Move File: {wt}/AGENTS.md -> {wt}/absent/notes.md\n"))
    assert "does not exist" in result["error"], result
    assert "changed after" not in result["error"]
    assert (wt / "AGENTS.md").exists()


# ── the helper module cannot load ───────────────────────────────────────────────────────────────


def test_helper_that_does_not_load_only_ends_the_allowance(unattended, monkeypatch, caplog):
    """The file tools must stay in the session; only the PR-working-copy allowance lapses, and the log says so."""
    import importlib
    import sys

    import tools.file_tools_write_guards as guards

    wt = _worktree(unattended)
    monkeypatch.setitem(sys.modules, "tools.instruction_worktree_writes", None)  # an import of it now fails
    try:
        with caplog.at_level("WARNING"):
            importlib.reload(guards)
        assert any("instruction_worktree_writes did not load" in r.getMessage() for r in caplog.records)
        assert guards.pr_worktree_write_allowed(str(wt / "AGENTS.md")) is False
        assert guards.registration_write_reason(str(wt / ".git")) is None
        with guards._instruction_grant_scope():
            assert guards.instruction_granted_path(str(wt / "AGENTS.md")) is None
        monkeypatch.setattr("tools.file_tools._check_protected_instruction_write", guards._check_protected_instruction_write)
        result = json.loads(_tools().write_file_tool(str(wt / "AGENTS.md"), "x\n"))
        assert "no interactive user or gateway is present" in result["error"]
    finally:
        monkeypatch.undo()
        importlib.reload(guards)
    assert guards.pr_worktree_write_allowed.__module__ == "tools.instruction_worktree_writes"
