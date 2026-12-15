"""Dunne laag om de officiële OpenFGA-SDK: checks en gewenste-toestandsynchronisatie van tuples.

De register- en poortprocessen gebruiken deze module; de agent heeft geen route en geen sleutel.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import aiohttp
import httpx2
from openfga_sdk import (
    ClientConfiguration,
    CreateStoreRequest,
    OpenFgaClient,
    ReadRequestTupleKey,
    RelationshipCondition,
)
from openfga_sdk.client.models import (
    ClientCheckRequest,
    ClientTuple,
    ClientWriteRequest,
)
from openfga_sdk.credentials import CredentialConfiguration, Credentials
from openfga_sdk.exceptions import ApiException

CONDITION = "not_expired"
# De SDK zet een HTTP-foutstatus om in `ApiException`, maar laat verbindingsfouten en time-outs
# van aiohttp ongewijzigd door (`openfga_sdk/rest.py`, `pool_manager.request`). Alle drie
# betekenen: OpenFGA gaf geen bruikbaar antwoord.
SDK_ERRORS = (ApiException, aiohttp.ClientError, TimeoutError)
# OpenFGA weigert standaard een write met meer dan 100 tuples (`maxTuplesPerWrite`).
MAX_PER_WRITE = 100


class FgaError(Exception):
    """OpenFGA gaf een fout of is onbereikbaar; de aanroeper faalt dicht."""


@dataclass(frozen=True, order=True)
class Tuple:
    """Eén relatietuple, met optionele conditie.

    Attributes:
        user: Bijvoorbeeld `gebruiker:<id>`.
        relation: Relatienaam.
        object: Bijvoorbeeld `team:<id>`.
        vervaldatum: Alleen bij `gebruiker#agent`: contextwaarde van de conditie (ISO 8601).
    """

    user: str
    relation: str
    object: str
    expiry_date: str | None = None

    @property
    def key(self) -> tuple[str, str, str]:
        """Waarmee OpenFGA een tuple identificeert: zonder conditie."""
        return self.user, self.relation, self.object

    def client_tuple(self) -> ClientTuple:
        """Zet om naar het SDK-type."""
        condition = None
        if self.expiry_date is not None:
            condition = RelationshipCondition(
                name=CONDITION, context={"expiry_date": self.expiry_date}
            )
        return ClientTuple(
            user=self.user, relation=self.relation, object=self.object, condition=condition
        )


@dataclass(frozen=True)
class FgaIds:
    """Store- en model-id, zoals het register ze heeft aangemaakt of teruggevonden."""

    store_id: str
    model_id: str


def _configuration(url: str, api_token: str, ids: FgaIds | None) -> ClientConfiguration:
    return ClientConfiguration(
        api_url=url,
        store_id=ids.store_id if ids else None,
        authorization_model_id=ids.model_id if ids else None,
        credentials=Credentials(
            method="api_token", configuration=CredentialConfiguration(api_token=api_token)
        ),
    )


async def care_store(url: str, api_token: str, store_name: str, model: dict[str, Any]) -> FgaIds:
    """Zorg dat de store met deze naam bestaat en een autorisatiemodel heeft; geef de id's terug.

    Het register is eigenaar van store en model (ONTWERP §4.3). Bestaat de store niet (eerste
    start, of OpenFGA is met zijn in-memory datastore herstart), dan wordt hij aangemaakt en het
    model uit `openfga/model.json` geschreven. Een bestaande store zonder model krijgt het model.

    Raises:
        FgaFout: Als OpenFGA onbereikbaar is of een fout geeft.
    """
    try:
        async with OpenFgaClient(_configuration(url, api_token, None)) as client:
            stores = await client.list_stores()
            candidates = [s for s in stores.stores or [] if s.name == store_name]
            if candidates:
                store_id = max(candidates, key=lambda s: s.created_at).id
            else:
                created = await client.create_store(CreateStoreRequest(name=store_name))
                store_id = created.id
            client.set_store_id(store_id)
            existing = await client.read_latest_authorization_model()
            if existing.authorization_model is not None:
                return FgaIds(store_id, existing.authorization_model.id)
    except SDK_ERRORS as error:
        raise FgaError(f"OpenFGA onbereikbaar of fout bij store of model: {error}") from error
    return FgaIds(store_id, await _write_model(url, api_token, store_id, model))


async def _write_model(url: str, api_token: str, store_id: str, model: dict[str, Any]) -> str:
    """Schrijf het model in JSON-vorm (zoals `fga model transform` het levert) naar de store.

    De SDK-modelklassen hebben geen JSON-constructor; de HTTP-API neemt de JSON rechtstreeks.
    """
    try:
        async with httpx2.AsyncClient(timeout=10) as http:
            reply = await http.post(
                f"{url}/stores/{store_id}/authorization-models",
                json=model,
                headers={"Authorization": f"Bearer {api_token}"},
            )
            reply.raise_for_status()
    except httpx2.HTTPError as error:
        raise FgaError(f"autorisatiemodel schrijven mislukt: {error}") from error
    return str(reply.json()["authorization_model_id"])


class Fga:
    """OpenFGA-toegang voor register en poort.

    Args:
        url: HTTP-API van OpenFGA.
        api_token: Preshared key.
        ids: Store- en model-id.
    """

    def __init__(self, url: str, api_token: str, ids: FgaIds) -> None:
        self._url = url
        self._api_token = api_token
        self.ids = ids
        self._configuration = _configuration(url, api_token, ids)

    def renew(self, ids: FgaIds) -> bool:
        """Gebruik nieuwe store- en model-id's (na herstel); True als ze veranderd zijn."""
        status_changed = ids != self.ids
        self.ids = ids
        self._configuration = _configuration(self._url, self._api_token, ids)
        return status_changed

    async def check(
        self, user: str, relation: str, obj: str, context: dict[str, Any] | None = None
    ) -> bool:
        """Eén relatievraag; faalt dicht met `FgaFout` bij een fout."""
        request = ClientCheckRequest(user=user, relation=relation, object=obj, context=context)
        try:
            async with OpenFgaClient(self._configuration) as client:
                reply = await client.check(request)
        except SDK_ERRORS as error:
            raise FgaError(f"OpenFGA-check mislukt: {error}") from error
        return bool(reply.allowed)

    async def read(self, obj: str, relation: str | None = None) -> set[Tuple]:
        """Alle tuples op een object (en optioneel één relatie)."""
        return await self._read(ReadRequestTupleKey(object=obj, relation=relation))

    async def _read(self, key: ReadRequestTupleKey) -> set[Tuple]:
        found: set[Tuple] = set()
        try:
            async with OpenFgaClient(self._configuration) as client:
                continuation: str | None = None
                while True:
                    options: dict[str, Any] = {"page_size": 100}
                    if continuation:
                        options["continuation_token"] = continuation
                    reply = await client.read(key, options)
                    for t in reply.tuples or []:
                        found.add(_out_sdk(t.key))
                    continuation = reply.continuation_token or None
                    if not continuation:
                        return found
        except SDK_ERRORS as error:
            raise FgaError(f"OpenFGA-read mislukt: {error}") from error

    async def read_per_subject(self, user: str, object_type: str) -> set[Tuple]:
        """Alle tuples met dit subject op een objecttype, waar het object ook is."""
        return await self._read(ReadRequestTupleKey(user=user, object=f"{object_type}:"))

    async def read_everything(self) -> set[Tuple]:
        """Alle tuples in de store (een read zonder tuple key)."""
        return await self._read(ReadRequestTupleKey())

    async def synchronize(self, obj: str, relation: str, desired: set[Tuple]) -> bool:
        """Breng de tuples op `obj#relation` in de gewenste toestand en lees terug.

        Returns:
            True als er iets is veranderd.

        Raises:
            FgaFout: Als schrijven mislukt of het teruglezen niet de gewenste toestand toont.
        """
        current = await self.read(obj, relation)
        remove = current - desired
        add = desired - current
        if remove or add:
            await self._pas_to(add, remove)
        if await self.read(obj, relation) != desired:
            raise FgaError(f"tuples op {obj}#{relation} kloppen na synchronisatie niet")
        return bool(remove or add)

    async def synchronize_subject(self, user: str, object_type: str, desired: set[Tuple]) -> bool:
        """Breng alle tuples van `user` op objecttype `objecttype` in de gewenste toestand.

        Leest per subject, zodat ook relaties op voormalige objecten (oude eigenaar, ingetrokken
        tool, verwijderde groep) worden gevonden en verwijderd (ONTWERP §4.3).
        """
        current = await self.read_per_subject(user, object_type)
        remove = current - desired
        add = desired - current
        if remove or add:
            await self._pas_to(add, remove)
        if await self.read_per_subject(user, object_type) != desired:
            raise FgaError(f"tuples van {user} op {object_type} kloppen na synchronisatie niet")
        return bool(remove or add)

    async def remove(self, tuples: set[Tuple]) -> None:
        """Verwijder deze tuples, in porties die OpenFGA in één write accepteert."""
        for part in _batches(tuples):
            await self._write(set(), part)

    async def remove_everything(self, obj: str) -> None:
        """Verwijder alle tuples op een object (bij `DELETE` van een agent)."""
        await self.remove(await self.read(obj))

    async def _pas_to(self, add: set[Tuple], remove: set[Tuple]) -> None:
        """Schrijf een verschil, in één write als OpenFGA hem zo accepteert.

        OpenFGA weigert een write met meer dan `MAX_PER_WRITE` tuples, en een write met dezelfde
        sleutel in deletes en writes (`DuplicateTupleInWrite`), ook als alleen de conditie
        verschilt, zoals bij een nieuwe vervaldatum. Dan gaan eerst de deletes en daarna de
        writes, in porties: tussentijds is er minder toegang, nooit meer.
        """
        duplicate = {t.key for t in add} & {t.key for t in remove}
        if not duplicate and len(add) + len(remove) <= MAX_PER_WRITE:
            await self._write(add, remove)
            return
        await self.remove(remove)
        for part in _batches(add):
            await self._write(part, set())

    async def _write(self, add: set[Tuple], remove: set[Tuple]) -> None:
        request = ClientWriteRequest(
            writes=[t.client_tuple() for t in sorted(add)] or None,
            deletes=[t.client_tuple() for t in sorted(remove)] or None,
        )
        try:
            async with OpenFgaClient(self._configuration) as client:
                await client.write(request)
        except SDK_ERRORS as error:
            raise FgaError(f"OpenFGA-write mislukt: {error}") from error


def _batches(tuples: set[Tuple]) -> list[set[Tuple]]:
    ordered = sorted(tuples)
    return [
        set(ordered[begin : begin + MAX_PER_WRITE])
        for begin in range(0, len(ordered), MAX_PER_WRITE)
    ]


def _out_sdk(key: Any) -> Tuple:
    expiry_date = None
    condition = getattr(key, "condition", None)
    if condition is not None and condition.context:
        expiry_date = str(condition.context.get("expiry_date"))
    return Tuple(key.user, key.relation, key.object, expiry_date)
