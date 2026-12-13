"""Regression tests for xAI provider label disambiguation."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from hermes_cli.providers import get_label


@pytest.mark.parametrize("catalog_name", ["xAI", "SpaceXSI"])
def test_xai_oauth_provider_label_is_not_collapsed_to_api_key_label(catalog_name):
    """The model picker must distinguish xAI API-key and OAuth providers."""
    # The API-key label comes from the catalog; OAuth uses a fixed local label.
    info = SimpleNamespace(name=catalog_name, env=(), api="", doc="")
    with patch("agent.models_dev.get_provider_info", return_value=info):
        assert get_label("xai") == catalog_name
        assert get_label("xai-oauth") == "xAI Grok OAuth (SuperGrok / Premium+)"
        assert get_label("grok-oauth") == get_label("xai-oauth") != get_label("xai")


