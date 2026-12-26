"""Find real Git runtimes independently of the packaging prefix."""

from types import SimpleNamespace

import pytest

from hermes_cli import update_cmd_git


@pytest.mark.parametrize('layout', ['mingw64/libexec/git-core', 'ucrt64/bin', 'future-runtime/libexec/git-core'])
def test_git_core_is_found_under_resolved_custom_install(tmp_path, monkeypatch, layout):
    root = tmp_path / 'managed-git'
    shim = root / 'cmd' / 'git.exe'
    real = root / layout / 'git.exe'
    shim.parent.mkdir(parents=True)
    real.parent.mkdir(parents=True)
    shim.touch()
    real.touch()
    monkeypatch.setattr('hermes_platform.resolver.locate_command', lambda _: SimpleNamespace(command=(str(shim),)))
    monkeypatch.setattr(update_cmd_git, '_probe_fork_bomb', lambda argv: argv != [str(real)])
    assert update_cmd_git._locate_real_git() == real
    monkeypatch.setattr(update_cmd_git, '_probe_fork_bomb', lambda _: True)
    assert update_cmd_git._locate_real_git() is None