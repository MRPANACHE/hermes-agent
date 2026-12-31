"""Een zelfstandig profiel stopt nooit de gedeelde gateway (R14).

Terwijl de eigen gateway van een ``gateway.standalone: true``-profiel herstart, is de
standaardgateway van iemand anders: die als "te oud" beoordelen en stoppen legt alle andere
profielen stil.
"""
from __future__ import annotations

from pathlib import Path


def consultable_multiplexer_root(home: Path) -> Path | None:
    """The root whose control socket may answer for *home*: None for a standalone profile.

    Reads only the profile's own config, so a broken default ``config.yaml`` changes nothing here.
    """
    from hermes_cli.gateway_runtime_multiplex import multiplexer_root_for
    from hermes_cli.profiles import profile_is_standalone

    root = multiplexer_root_for(home)
    if root is None or profile_is_standalone(home):
        return None
    return root


def gateway_serves(payload: dict, home: Path) -> bool:
    """Does this default gateway itself list *home*? Also covers a profile whose own config cannot
    be read. Older gateways record profile names, newer ones entries with a ``home``."""
    from hermes_cli.gateway_runtime_replace import _same
    from hermes_cli.profiles import normalize_profile_name

    served = payload.get("served_profiles")
    if not isinstance(served, list):
        return False
    name = normalize_profile_name(home.name)
    return any(_same(entry.get("home"), home) if isinstance(entry, dict)
               else isinstance(entry, str) and entry.strip() and normalize_profile_name(entry) == name
               for entry in served)
