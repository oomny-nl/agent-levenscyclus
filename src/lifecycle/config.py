"""Instellingen uit de omgeving, gedeeld door register, poort, agent, beheer-CLI en demo."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


@dataclass(frozen=True)
class Settings:
    """Configuratie van de demo-keten.

    Attributes:
        registry_url: Basis-URL van het SCIM-register zoals de containers hem bereiken.
        gateway_url: Canonieke URL van de MCP-gateway; ook de `aud` van agent-asserties.
        openfga_url: HTTP-API van OpenFGA.
        openfga_store: Naam van de store; het register maakt haar aan en is er eigenaar van.
        lab_secrets_dir: Map met lokaal gegenereerde tokens en sleutels (nooit in git).
        db_path: SQLite-bestand van het register (SCIM-resources, logboek) of van de poort.
        anchor_path: Apart bestand (eigen volume) met de ketenkop van het logboek per record.
        max_skew: Maximale klokafwijking in seconden tussen agent en poort.
        assertion_validity: Maximale levensduur van een agent-assertie in seconden.
        default_review: Standaardduur (ISO 8601) van een bevestiging.
        default_confirmation_window: Standaardduur (ISO 8601) om na "herbeoordeling vereist"
            te bevestigen.
    """

    registry_url: str
    gateway_url: str
    openfga_url: str
    openfga_store: str
    lab_secrets_dir: Path
    db_path: Path
    anchor_path: Path
    max_skew: int = 5
    assertion_validity: int = 60
    default_review: str = "P90D"
    default_confirmation_window: str = "P14D"

    @property
    def scim_url(self) -> str:
        """Basis van de SCIM-endpoints."""
        return f"{self.registry_url}/scim/v2"

    @classmethod
    def from_environment(cls) -> Settings:
        """Lees de instellingen uit de omgeving; standaardwaarden horen bij de compose-keten."""
        return cls(
            registry_url=_env("REGISTRY_URL", "http://registry:8000").rstrip("/"),
            gateway_url=_env("GATEWAY_URL", "http://gateway:8000/mcp"),
            openfga_url=_env("OPENFGA_URL", "http://openfga:8080").rstrip("/"),
            openfga_store=_env("OPENFGA_STORE", "lindevoort"),
            lab_secrets_dir=Path(_env("LAB_SECRETS_DIR", "/lab_secrets")),
            db_path=Path(_env("DB_PATH", "/data/lifecycle.db")),
            anchor_path=Path(_env("ANCHOR_PATH", "/anchor/audit_log-anchor.log")),
            max_skew=int(_env("MAX_SKEW", "5")),
            assertion_validity=int(_env("ASSERTION_VALIDITY", "60")),
            default_review=_env("DEFAULT_REVIEW", "P90D"),
            default_confirmation_window=_env("DEFAULT_CONFIRMATION_WINDOW", "P14D"),
        )
