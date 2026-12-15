"""Clients voor het register: SCIM-provisioning (bron, beheerder) en de beheer-API.

De beheer-CLI en de demo gebruiken dezelfde functies (ONTWERP §4.7). Alles is synchroon: de
beheerder en HR zijn mensen met een terminal, geen agents.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx2

from lifecycle.audit_log import ChainCheck, read_anchor, verify_against_anchor
from lifecycle.registry.scim import MEDIA, URN_AGENT, URN_PATCH

TIMEOUT = 30


class AdminError(Exception):
    """Het register wees een verzoek af of is onbereikbaar.

    Attributes:
        status: HTTP-status (0 bij een verbindingsfout).
        detail: Tekst van het register.
    """

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"HTTP {status}: {detail}" if status else detail)
        self.status, self.detail = status, detail


def _verify(reply: httpx2.Response) -> dict[str, Any]:
    if reply.status_code >= 400:
        try:
            body = reply.json()
        except ValueError:
            body = {}
        raise AdminError(reply.status_code, str(body.get("detail") or reply.text))
    if reply.status_code == 204 or not reply.content:
        return {}
    return dict(reply.json())


def read_token(path: Path) -> str:
    """Lees een token uit de geheimenmap.

    Raises:
        BeheerFout: Als het bestand ontbreekt (het register maakt het bij de eerste start).
    """
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError as error:
        raise AdminError(0, f"token {path} niet leesbaar: {error}") from error


class Scim:
    """SCIM-client voor één principal (bron of beheerder).

    Args:
        scim_url: Basis van de SCIM-endpoints (`.../scim/v2`).
        token: Bearer-token van de principal.
    """

    def __init__(self, scim_url: str, token: str) -> None:
        self._http = httpx2.Client(
            base_url=scim_url,
            headers={"Authorization": f"Bearer {token}", "Accept": MEDIA},
            timeout=TIMEOUT,
        )

    def create(self, kind: str, body: dict[str, Any]) -> dict[str, Any]:
        """`POST /Users` of `POST /Groups`."""
        return _verify(self._http.post(f"/{kind}", json=body))

    def fetch(self, kind: str, id_: str) -> dict[str, Any]:
        """`GET /{soort}/{id}`."""
        return _verify(self._http.get(f"/{kind}/{id_}"))

    def all(self, kind: str) -> list[dict[str, Any]]:
        """`GET /{soort}`; geeft alle resources (eerste pagina van 200)."""
        entries = _verify(self._http.get(f"/{kind}", params={"count": 200}))
        return list(entries.get("Resources", []))

    def search(self, kind: str, filter_: str) -> list[dict[str, Any]]:
        """`GET /{soort}?filter=...`; geeft de resources."""
        entries = _verify(self._http.get(f"/{kind}", params={"filter": filter_}))
        return list(entries.get("Resources", []))

    def patch(self, kind: str, id_: str, operations: list[dict[str, Any]]) -> dict[str, Any]:
        """`PATCH /{soort}/{id}` met een PatchOp."""
        body = {"schemas": [URN_PATCH], "Operations": operations}
        return _verify(self._http.patch(f"/{kind}/{id_}", json=body))

    def replace(self, kind: str, id_: str, body: dict[str, Any]) -> dict[str, Any]:
        """`PUT /{soort}/{id}`."""
        return _verify(self._http.put(f"/{kind}/{id_}", json=body))

    def remove(self, kind: str, id_: str) -> None:
        """`DELETE /{soort}/{id}`."""
        _verify(self._http.delete(f"/{kind}/{id_}"))


def agent_resource(
    name: str, owner_id: str, public_jwk: str, extension: dict[str, Any]
) -> dict[str, Any]:
    """Bouw het SCIM-record van een agent voor `POST /Users` door de beheerder.

    Args:
        naam: `userName` (ook `displayName`).
        owner_id: SCIM-id van de menselijke eigenaar.
        public_jwk: Publieke sleutel als JWK-JSON.
        extensie: Overige extensieattributen (`doel`, `vervaldatum`, `risicoklasse`,
            `toegestaneTools`, optioneel termijnen).
    """
    return {
        "userName": name,
        "displayName": name,
        "userType": "agent",
        URN_AGENT: {
            "owner": {"value": owner_id},
            "publicKey": public_jwk,
            **extension,
        },
    }


class Admin:
    """Client voor de beheer-API met het beheerderstoken.

    Args:
        registry_url: Basis-URL van het register.
        token: Beheerderstoken.
    """

    def __init__(self, registry_url: str, token: str) -> None:
        self._base = registry_url
        self._http = httpx2.Client(
            base_url=registry_url, headers={"Authorization": f"Bearer {token}"}, timeout=TIMEOUT
        )

    def overview(self) -> dict[str, Any]:
        """`GET /admin/agents`: registertijd en één regel per agent."""
        return _verify(self._http.get("/admin/agents"))

    def agent(self, name: str) -> dict[str, Any]:
        """De overzichtsregel van één agent op `userName`.

        Raises:
            BeheerFout: Als de agent niet bestaat.
        """
        for rule in self.overview()["agents"]:
            if rule["agent"] == name:
                return rule
        raise AdminError(404, f"agent {name!r} staat niet in het register")

    def check(self) -> dict[str, Any]:
        """`POST /admin/check`: maakt statussen persistent en herbouwt de tuples."""
        return _verify(self._http.post("/admin/check"))

    def relationship_check(
        self, agent_id: str, case_id: str, relationship: str = "read"
    ) -> dict[str, Any]:
        """`GET /admin/agents/{id}/relationship_check`: OpenFGA rechtstreeks, zonder de poort."""
        return _verify(
            self._http.get(
                f"/admin/agents/{agent_id}/relationship_check",
                params={"case_id": case_id, "relationship": relationship},
            )
        )

    def audit_log(self) -> list[dict[str, Any]]:
        """`GET /audit_log`: alle records."""
        return list(_verify(self._http.get("/audit_log"))["records"])

    def clock(self, forward: str) -> dict[str, Any]:
        """`POST /admin/clock` (alleen met `DEMO_CLOCK=1`)."""
        return _verify(self._http.post("/admin/clock", json={"forward": forward}))

    def openfga(self) -> dict[str, Any]:
        """`GET /openfga`: store- en model-id (herstelt ze zo nodig)."""
        return _verify(self._http.get("/openfga"))

    def confirm(
        self, agent_id: str, owner_token: str, purpose: str, version: str
    ) -> dict[str, Any]:
        """`POST /admin/agents/{id}/confirmation` met het token van de eigenaar."""
        reply = httpx2.post(
            f"{self._base}/admin/agents/{agent_id}/confirmation",
            headers={"Authorization": f"Bearer {owner_token}"},
            json={"purpose": purpose, "version": version},
            timeout=TIMEOUT,
        )
        return _verify(reply)


def verify_audit_log(records: list[dict[str, Any]], anchor_path: Path) -> ChainCheck:
    """Controleer de keten uit `GET /audit_log` tegen het ankerbestand."""
    return verify_against_anchor(records, read_anchor(anchor_path))
