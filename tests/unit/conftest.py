"""Gedeelde hulpmiddelen voor de unittests.

Alleen de externe grenzen zijn vervangen: OpenFGA door `NepFga` (in-memory tuples onder de echte
synchronisatielogica van `Fga`) en HTTP naar het register door een `MockTransport`. Register,
motor, opslag, logboek en poort draaien echt, met SQLite en anker in `tmp_path`.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx2
import pytest
from openfga_sdk import ReadRequestTupleKey

from lifecycle.admin import agent_resource
from lifecycle.assertion import KeyPair
from lifecycle.clock import Clock, iso
from lifecycle.config import Settings
from lifecycle.fga import MAX_PER_WRITE, Fga, FgaError, FgaIds, Tuple
from lifecycle.registry.app import Service, create_app
from lifecycle.registry.engine import Engine
from lifecycle.registry.scim import URN_AGENT, URN_PATCH
from lifecycle.registry.storage import Storage

MODEL = Path(__file__).resolve().parents[2] / "openfga" / "model.json"


def _keys(tuples: set[Tuple]) -> set[tuple[str, str, str]]:
    """De sleutels waarop OpenFGA dubbele tuples herkent: zonder conditie."""
    return {(t.user, t.relation, t.object) for t in tuples}


class FakeFga(Fga):
    """OpenFGA als in-memory tuples; `faal` maakt OpenFGA onbereikbaar."""

    def __init__(self) -> None:
        super().__init__("http://openfga.test", "key", FgaIds("store", "model"))
        self.tuples: set[Tuple] = set()
        self.fail = False
        self.allowed = True
        self.checks: list[tuple[str, str, str]] = []

    def _boundary(self) -> None:
        if self.fail:
            raise FgaError("OpenFGA onbereikbaar (test)")

    async def _read(self, key: ReadRequestTupleKey) -> set[Tuple]:
        """Zoals de Read-API: zonder object (en dus zonder tuple key) de hele store.

        Zoals een netwerkaanroep: de server leest nu, het antwoord komt een beurt later. Zo
        kunnen gelijktijdige verzoeken elkaar tussen lezen en schrijven inhalen.
        """
        self._boundary()
        obj = key.object
        read = {
            t
            for t in self.tuples
            if (key.user is None or t.user == key.user)
            and (key.relation is None or t.relation == key.relation)
            and (
                obj is None or (t.object.startswith(obj) if obj.endswith(":") else t.object == obj)
            )
        }
        await asyncio.sleep(0)
        return read

    async def _write(self, add: set[Tuple], remove: set[Tuple]) -> None:
        """Zoals de Write-API (`openfga/pkg/server/commands/write.go`): hoogstens
        `MAX_PER_WRITE` tuples, geen sleutel dubbel in één write, en met de standaard
        `on_duplicate`/`on_missing` = `error` faalt de hele write op een bestaande tuple of een
        ontbrekende delete. Een sleutel is (user, relatie, object), zonder conditie."""
        self._boundary()
        if len(add) + len(remove) > MAX_PER_WRITE:
            raise FgaError("OpenFGA-write mislukt: meer dan maxTuplesPerWrite (test)")
        if _keys(add) & _keys(remove):
            raise FgaError("OpenFGA-write mislukt: DuplicateTupleInWrite (test)")
        if _keys(add) & _keys(self.tuples):
            raise FgaError("OpenFGA-write mislukt: tuple bestaat al (test)")
        if not remove <= self.tuples:
            raise FgaError("OpenFGA-write mislukt: tuple bestaat niet (test)")
        self.tuples = (self.tuples - remove) | add

    async def check(
        self, user: str, relation: str, obj: str, context: dict[str, Any] | None = None
    ) -> bool:
        self._boundary()
        self.checks.append((user, relation, obj))
        return self.allowed


def settings(tmp_path: Path) -> Settings:
    """Instellingen met alle paden in `tmp_path`."""
    return Settings(
        registry_url="http://registry.test",
        gateway_url="http://gateway.test/mcp",
        openfga_url="http://openfga.test",
        openfga_store="test",
        lab_secrets_dir=tmp_path / "lab_secrets",
        db_path=tmp_path / "registry.db",
        anchor_path=tmp_path / "anchor" / "audit_log-anchor.log",
    )


@dataclass
class Registry:
    """Het echte register achter ASGI, met een nep-OpenFGA en tokens per rol."""

    service: Service
    fga: FakeFga
    http: httpx2.AsyncClient
    tokens: dict[str, str]

    @property
    def engine(self) -> Engine:
        return self.service.m

    def headers(self, role: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.tokens[role]}"}

    async def request(
        self, method: str, path: str, role: str, body: dict[str, Any] | None = None
    ) -> httpx2.Response:
        return await self.http.request(method, path, json=body, headers=self.headers(role))

    async def ok(
        self, method: str, path: str, role: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        reply = await self.request(method, path, role, body)
        assert reply.status_code < 300, reply.text
        return dict(reply.json())

    async def patch(
        self, path: str, role: str, operations: list[dict[str, Any]]
    ) -> httpx2.Response:
        body = {"schemas": [URN_PATCH], "Operations": operations}
        return await self.request("PATCH", path, role, body)

    async def human(self, name: str) -> str:
        user = await self.ok("POST", "/scim/v2/Users", "source", {"userName": name})
        path = self.service.cfg.lab_secrets_dir / "owners" / f"{user['id']}.token"
        self.tokens[user["id"]] = path.read_text(encoding="utf-8").strip()
        return str(user["id"])

    async def team(self, name: str, *members: str) -> str:
        group = await self.ok(
            "POST",
            "/scim/v2/Groups",
            "source",
            {"displayName": name, "members": [{"value": member} for member in members]},
        )
        return str(group["id"])

    async def agent(
        self, owner: str, days: float = 30, *, active: bool = True, **extra: Any
    ) -> str:
        body = agent_resource(
            f"agent-{len(self.tokens)}",
            owner,
            KeyPair.new().public_jwk(),
            {
                "purpose": "dossiers samenvatten",
                "expiry_date": iso(self.service.clock.now() + timedelta(days=days)),
                "risk_class": "low",
                "permittedTools": ["read_case"],
                **extra,
            },
        )
        if not active:
            body["active"] = False
        return str((await self.ok("POST", "/scim/v2/Users", "administrator", body))["id"])

    async def record(self, id_: str) -> dict[str, Any]:
        return await self.ok("GET", f"/scim/v2/Users/{id_}", "administrator")

    async def confirm(self, id_: str) -> httpx2.Response:
        record = await self.record(id_)
        owner = record[URN_AGENT]["owner"]["value"]
        return await self.request(
            "POST",
            f"/admin/agents/{id_}/confirmation",
            owner,
            {"purpose": record[URN_AGENT]["purpose"], "version": record["meta"]["version"]},
        )

    def saved(self, id_: str) -> dict[str, Any]:
        """Opgeslagen (niet effectief berekende) extensie."""
        resource = self.service.storage.fetch("User", id_)
        assert resource is not None
        return dict(resource[URN_AGENT])

    def events(self, id_: str) -> list[str]:
        return [
            r["event"]
            for r in self.service.storage.audit_log()
            if r["kind"] == "lifecycle" and r.get("agent") == id_
        ]


class FakeService(Service):
    """Dienst waarvan `care_store` (HTTP naar OpenFGA) de id's van de nep-OpenFGA geeft."""

    async def _care_ids(self) -> FgaIds:
        return self.f.ids


def build_service(tmp_path: Path, fga: FakeFga) -> Service:
    """Dienst zoals `Dienst.start` hem opzet, maar met de nep-OpenFGA en een demoklok."""
    cfg = settings(tmp_path)
    storage = Storage(cfg.db_path, cfg.anchor_path, cfg.registry_url)
    storage.verify_at_start()
    clock = Clock(demo_mode=True)
    model = json.loads(MODEL.read_text(encoding="utf-8"))
    service = FakeService(cfg, clock, storage, "key", model)
    service.fga = fga
    service.engine = Engine(storage, fga, clock, cfg)
    return service


@pytest.fixture
async def registry(tmp_path: Path) -> AsyncIterator[Registry]:
    fga = FakeFga()
    service = build_service(tmp_path, fga)
    tokens = {
        role: service.storage.token_before(
            role, None, service.cfg.lab_secrets_dir / f"{role}.token"
        )
        for role in ("source", "administrator", "gateway")
    }
    transport = httpx2.ASGITransport(app=create_app(service))
    async with httpx2.AsyncClient(transport=transport, base_url="http://registry.test") as http:
        yield Registry(service, fga, http, tokens)
