"""Structurele netwerkgrens in `compose.yaml`: de agent heeft geen weg naar OpenFGA."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

COMPOSE = Path(__file__).resolve().parents[2] / "compose.yaml"


def _services() -> dict[str, Any]:
    return dict(yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"])


def test_compose_separates_agent_of_openfga() -> None:
    services = _services()
    assert services["openfga"]["networks"] == ["internal"]
    assert services["demo"]["networks"] == ["front"]
    assert "OPENFGA_PRESHARED_KEY" not in services["demo"].get("environment", {})
    assert "openfga" not in services["demo"].get("depends_on", {})
    # Alleen register, poort en tests delen het interne netwerk met OpenFGA.
    internal = {n for n, d in services.items() if "internal" in d.get("networks", [])}
    assert internal == {"openfga", "registry", "gateway", "tests"}
    assert "ports" not in services["openfga"]
