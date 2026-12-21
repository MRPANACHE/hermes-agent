"""A PR working copy may take instruction-file writes without approval; live instruction sources may not.

Operator decision 2026-11-23: agents change AGENTS.md / SOUL.md in a repo working copy for a PR without
approval per write. The live instructions (profile homes, the account's own files, the main checkouts agents
read from) keep the always-ask gate. Every "asks" case here is a way the allowance could leak.
"""

import json
import os
import subprocess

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


def test_clone_in_scratch_is_allowed(world):
    clone = world["home"] / "tmp" / "clone"
    _git(world["home"], "clone", "-q", str(world["main"]), str(clone))
    assert _allowed(clone / "AGENTS.md")


def test_clone_beside_scratch_outside_the_home_root_is_allowed(world):
    clone = world["home"] / "agents-wt" / "case-1"
    clone.parent.mkdir()
    _git(world["home"], "clone", "-q", str(world["main"]), str(clone))
    assert _allowed(clone / "AGENTS.md")


def test_runner_workspace_inside_the_hermes_root_is_allowed(world):
    workspace = world["root"] / "kanban" / "workspaces" / "t_1"
    _git(world["main"], "worktree", "add", "-q", "--detach", str(workspace))
    assert _allowed(workspace / "AGENTS.md")


@pytest.mark.parametrize("place", ["workspaces/bol-bidbot", ".codex-profiles/david", "worktrees/audit", "archive/x"])
def test_working_copy_in_an_unlisted_place_of_the_home_asks(world, place):
    """Codex/Claude workspace copies and tool profiles live in a home too: only scratch places are allowed."""
    clone = world["home"] / place
    clone.parent.mkdir(parents=True, exist_ok=True)
    _git(world["home"], "clone", "-q", str(world["main"]), str(clone))
    assert not _allowed(clone / "AGENTS.md")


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
    inside = world["home"] / tree
    inside.mkdir(parents=True)
    _git(inside, "init", "-q")
    assert not _allowed(inside / "AGENTS.md")


def test_listed_main_checkout_asks(world):
    assert not _allowed(world["main"] / "AGENTS.md")
    assert not _allowed(world["main"] / "agents" / "pippa" / "SOUL.md")


def test_cron_workspace_from_the_list_asks(world):
    cron = world["home"] / "cron-ws"
    cron.mkdir()
    _git(cron, "init", "-q")
    assert not _allowed(cron / "AGENTS.md")


def test_unlisted_checkout_directly_under_the_home_asks(world):
    other = world["home"] / "server-infra"
    other.mkdir()
    _git(other, "init", "-q")
    assert not _allowed(other / "AGENTS.md")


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
    other = world["home"] / "server-infra"
    other.mkdir()
    _git(other, "init", "-q")
    inner = other / ".claude" / "worktrees" / "a"
    inner.mkdir(parents=True)
    _git(inner, "init", "-q")
    assert not _allowed(inner / "AGENTS.md")


def test_hardlink_to_a_live_file_asks(world):
    wt = _worktree(world)
    (wt / "SOUL.md").unlink(missing_ok=True)
    os.link(world["profile"] / "SOUL.md", wt / "SOUL.md")
    assert not _allowed(wt / "SOUL.md")


def test_metadata_of_the_repository_itself_asks(world):
    wt = _worktree(world)
    assert not _allowed(wt / ".git" / "AGENTS.md")
    clone = world["home"] / "tmp" / "c"
    _git(world["home"], "clone", "-q", str(world["main"]), str(clone))
    assert not _allowed(clone / ".git" / "hooks" / "SOUL.md")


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


def test_unattended_write_into_a_worktree_goes_through(unattended):
    from tools.file_tools import write_file_tool

    target = _worktree(unattended) / "deploy" / "SOUL.md"
    result = json.loads(write_file_tool(str(target), "changed for a PR\n"))
    assert "error" not in result, result
    assert target.read_text() == "changed for a PR\n"


def test_unattended_write_to_live_files_is_refused_and_leaves_them_alone(unattended):
    from tools.file_tools import write_file_tool

    # (A profile home's own SOUL.md is judged by the release's existing home rules, not by this module;
    # test_live_profile_soul_asks covers what this module says about it.)
    for target in (unattended["main"] / "AGENTS.md", unattended["home"] / "CLAUDE.md"):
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
