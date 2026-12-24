"""The other half of ``test_plugin_identity_property.py``: one file exceeds the per-file time budget on macOS."""

from __future__ import annotations

import pytest

from tests.hermes_cli.test_plugin_identity_property import (
    _assert_one_verdict,
    _bundled_manifest_cache,  # noqa: F401 -- a fixture
    _plugins,
)


@pytest.mark.platforms("posix")  # a mode-000 folder is unreadable only on POSIX
@pytest.mark.parametrize("plugin", _plugins()[1::2])
def test_every_plugin_list_reader_gives_the_loaders_verdict(
    tmp_path, monkeypatch, plugin, _bundled_manifest_cache,  # noqa: F811 -- the imported fixture
):
    _assert_one_verdict(tmp_path, monkeypatch, plugin, _bundled_manifest_cache)
