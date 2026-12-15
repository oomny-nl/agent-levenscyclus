"""Client van de poort op het register: agentrecords lezen, logboek schrijven, OpenFGA-id's."""

from __future__ import annotations

import json
import uuid
from typing import Any
from urllib.parse import quote

import httpx2

from lifecycle.registry.scim import URN_AGENT


class RegistryError(Exception):
    """Het register is onbereikbaar of gaf een onverwachte fout; de poort faalt dicht."""


def _is_registry_id(text: str) -> bool:
    """Of `tekst` een SCIM-id is zoals het register die maakt (`str(uuid.uuid4())`)."""
    try:
        return str(uuid.UUID(text)) == text
    except ValueError:
        return False


class Registry:
    """HTTP-client met het `poort`-token.

    Args:
        url: Basis-URL van het register.
        token: Het `poort`-token uit de geheimenmap.
    """

    def __init__(self, url: str, token: str) -> None:
        self._url = url.rstrip("/")
        self._http = httpx2.AsyncClient(
            base_url=self._url, headers={"Authorization": f"Bearer {token}"}, timeout=10
        )

    async def _get(self, path: str, **params: str) -> httpx2.Response:
        try:
            return await self._http.get(path, params=params or None)
        except httpx2.HTTPError as error:
            raise RegistryError(f"register onbereikbaar: {error}") from error

    async def fetch_agent(self, id_: str) -> dict[str, Any] | None:
        """Het SCIM-record van een agent met effectieve status, of None (onbekend of geen agent).

        `id_` komt uit een nog niet geverifieerde assertie. Alleen de vorm die het register uitgeeft
        (een UUID in canonieke schrijfwijze) leidt tot een verzoek, als één gecodeerd padsegment.

        Raises:
            RegisterFout: Bij een fout van het register of een record met een andere `id`.
        """
        if not _is_registry_id(id_):
            return None
        reply = await self._get(f"/scim/v2/Users/{quote(id_, safe='')}")
        if reply.status_code == 404:
            return None
        if reply.status_code != 200:
            raise RegistryError(f"register gaf {reply.status_code} bij het lezen van de agent")
        record = reply.json()
        if record.get("id") != id_:
            raise RegistryError(f"register gaf record {record.get('id')!r} voor id {id_!r}")
        return record if URN_AGENT in record and record.get("userType") == "agent" else None

    async def team_id(self, name: str) -> str | None:
        """SCIM-id van de groep met deze `displayName`, of None als die groep niet bestaat.

        Eén gefilterd verzoek, dus onafhankelijk van het aantal groepen en de paginering.
        `displayName` is uniek en niet hoofdlettergevoelig (RFC 7643 §4.2, `uniqueness` server).

        Raises:
            RegisterFout: Bij een fout van het register, of als het meer dan één groep of een
                groep met een andere naam teruggeeft.
        """
        reply = await self._get(
            "/scim/v2/Groups",
            filter=f"displayName eq {json.dumps(name)}",
            excludedAttributes="members",
        )
        if reply.status_code != 200:
            raise RegistryError(f"register gaf {reply.status_code} bij het zoeken van {name!r}")
        found = reply.json().get("Resources", [])
        if not found:
            return None
        if len(found) > 1 or found[0].get("displayName", "").casefold() != name.casefold():
            raise RegistryError(f"register gaf geen eenduidige groep voor {name!r}")
        return str(found[0]["id"])

    async def openfga_ids(self) -> tuple[str, str]:
        """Store- en model-id; het register herstelt store en model als ze ontbreken."""
        reply = await self._get("/openfga")
        if reply.status_code != 200:
            raise RegistryError(f"register gaf {reply.status_code} bij /openfga")
        case_data = reply.json()
        return case_data["store_id"], case_data["model_id"]

    async def log(self, record: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Schrijf een toolcall-record; (201, record) of (409, record als geweigerd)."""
        try:
            reply = await self._http.post("/audit_log", json=record)
        except httpx2.HTTPError as error:
            raise RegistryError(f"logboek onbereikbaar: {error}") from error
        if reply.status_code not in (201, 409):
            raise RegistryError(f"logboek gaf {reply.status_code}: {reply.text[:200]}")
        return reply.status_code, reply.json()

    async def is_administrator(self, authorization: str) -> bool:
        """Of dit token het beheerderstoken is (het register beslist)."""
        try:
            reply = await self._http.get("/admin/agents", headers={"Authorization": authorization})
        except httpx2.HTTPError as error:
            raise RegistryError(f"register onbereikbaar: {error}") from error
        return reply.status_code == 200
