"""Register: SCIM 2.0-server, levenscyclusmotor, beheer-API en logboek (FastAPI).

Rolscheiding: de bron (HR/IdP) beheert mensen en groepen, de beheerder agents, de eigenaar
bevestigt, de poort leest agents en schrijft toolcall-records. Alle mutaties lopen achter één
asyncio-lock; SCIM-mutatie en de statuswijziging van betrokken agents delen één SQLite-transactie.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from lifecycle.clock import Clock, iso
from lifecycle.config import Settings
from lifecycle.duration import parse_duration
from lifecycle.fga import Fga, FgaError, FgaIds, care_store
from lifecycle.registry import scim
from lifecycle.registry.engine import Engine, ext
from lifecycle.registry.scim import ScimError, is_agent
from lifecycle.registry.storage import AuditLogError, Storage

log = logging.getLogger("registry")
READERS = ("source", "administrator", "gateway")
MUTATORS = ("source", "administrator")
RELATIONSHIPS = ("read", "write_note", "decision_make")
MAX_BODY = 256 * 1024
# Altijd teruggegeven, ook bij `attributes` (RFC 7643 §3.1, `returned: always`).
ALWAYS = ("id", "schemas")
# `If-Match = "*" / #entity-tag` (RFC 9110 §13.1.1 en §8.8.3); lege lijstelementen tellen niet
# (§5.6.1). Een opaque tag kan zelf een komma bevatten, dus de lijst wordt als geheel ontleed.
_ETAG = r'(?:W/)?"[\x21\x23-\x7e\x80-\xff]*"'
_ETAG_LIST = re.compile(rf"[ \t,]*{_ETAG}(?:[ \t]*,[ \t,]*{_ETAG})*[ \t,]*")
# Het toolcall-record van de poort (ONTWERP §4.4 en §4.5); gelijk aan `poort.toegang._record`.
STEPS = ("assertion", "lifecycle", "tool", "relationship", "audit_log")
OUTCOMES = ("ok", "denied", "not_executed")
TOOLCALL_TEXT = (
    "agent",
    "agent_name",
    "owner_name",
    "tool",
    "case_id",
    "reason",
    "explanation",
    "record_version",
    "jti",
)
TOOLCALL_FIELDS = ("kind", "decision", "checks", *TOOLCALL_TEXT)


@dataclass(frozen=True)
class Principal:
    """Geauthenticeerde aanroeper: `bron`, `beheerder`, `poort` of `eigenaar` (met SCIM-id)."""

    kind: str
    subject: str | None = None


@dataclass(frozen=True)
class Mutation:
    """Eén schrijfverzoek op Users: wie, welke operatie en de expliciete `active`-opdracht.

    `schakelaar` is alleen gezet als de beheerder bij een bestaande agent `active` expliciet
    zet (noodstop of heractivering); anders None.
    """

    principal: Principal
    op: str
    switch: bool | None = None


@dataclass
class Service:
    """Gedeelde onderdelen van het register.

    Attributes:
        inst: Instellingen.
        klok: Registerklok (demostand via `DEMO_CLOCK=1`).
        opslag: SQLite-opslag.
        api_token: Preshared key van OpenFGA.
        model: Autorisatiemodel in JSON-vorm (`openfga/model.json`).
        fga: OpenFGA-toegang (na `start`).
        motor: Levenscyclusmotor (na `start`).
    """

    cfg: Settings
    clock: Clock
    storage: Storage
    api_token: str
    model: dict[str, Any]
    fga: Fga | None = None
    engine: Engine | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    rebuild_open: bool = False

    async def start(self, attempts: int = 30) -> None:
        """Verifieer het logboek, maak de principal-tokens en zorg voor store en model."""
        outcome = self.storage.verify_at_start()
        log.info("logboek bij start: %s", outcome.reason)
        self.clock.recovery(demo_clock_out_audit_log(self.storage.audit_log()))
        for name in READERS:
            self.storage.token_before(name, None, self.cfg.lab_secrets_dir / f"{name}.token")
        for attempt in range(attempts):
            try:
                ids = await self._care_ids()
                break
            except FgaError as error:
                if attempt == attempts - 1:
                    raise
                log.warning("OpenFGA nog niet gereed (%s); opnieuw over 2 s", error)
                await asyncio.sleep(2)
        self.fga = Fga(self.cfg.openfga_url, self.api_token, ids)
        self.engine = Engine(self.storage, self.fga, self.clock, self.cfg)
        await self.engine.rebuild_everything()

    async def _care_ids(self) -> FgaIds:
        return await care_store(
            self.cfg.openfga_url, self.api_token, self.cfg.openfga_store, self.model
        )

    async def recovery_fga(self) -> FgaIds:
        """Store en model controleren of aanmaken; bij nieuwe id's alle tuples herbouwen."""
        ids = await self._care_ids()
        if self.f.renew(ids):
            log.warning("OpenFGA-store of model opnieuw aangemaakt; tuples worden herbouwd")
            self.rebuild_open = True
        if self.rebuild_open:
            # Blijft open tot een volledige herbouw slaagt; een halve herbouw wordt hervat.
            await self.m.rebuild_everything()
            self.rebuild_open = False
        return ids

    @property
    def m(self) -> Engine:
        """De motor; alleen na `start`."""
        if self.engine is None:
            raise ScimError(503, "register start nog")
        return self.engine

    @property
    def f(self) -> Fga:
        """OpenFGA-toegang; alleen na `start`."""
        if self.fga is None:
            raise ScimError(503, "register start nog")
        return self.fga


# Hulpfuncties ------------------------------------------------------------------------------------


def demo_clock_out_audit_log(records: list[dict[str, Any]]) -> timedelta:
    """De demoklok-offset volgens het geverifieerde logboek: de som van alle stappen vooruit."""
    steps = (
        parse_duration(str(r.get("reason")))
        for r in records
        if r.get("kind") == "lifecycle" and r.get("event") == "demo_clock_forward"
    )
    return sum(steps, timedelta(0))


def _principal(service: Service, request: Request, *allowed: str) -> Principal:
    head = request.headers.get("authorization", "")
    if not head.lower().startswith("bearer "):
        raise ScimError(401, "Bearer-token ontbreekt")
    found = service.storage.principal_of(head[7:].strip())
    if found is None:
        raise ScimError(401, "token onbekend")
    principal = Principal(*found)
    if allowed and principal.kind not in allowed:
        raise ScimError(403, f"{principal.kind} mag dit niet; toegestaan: {', '.join(allowed)}")
    return principal


async def _json(request: Request) -> dict[str, Any]:
    body = await request.body()
    if len(body) > MAX_BODY:
        raise ScimError(413, "verzoek te groot")
    try:
        case_data = json.loads(body or b"{}")
    except ValueError as error:
        raise ScimError(400, f"geen geldige JSON: {error}", "invalidSyntax") from error
    if not isinstance(case_data, dict):
        raise ScimError(400, "een JSON-object werd verwacht", "invalidSyntax")
    return case_data


@dataclass(frozen=True)
class Projection:
    """`attributes` of `excludedAttributes` (RFC 7644 §3.9), hoofdletterongevoelig.

    Profielgrens: alleen hele attributen, met of zonder kernschema-prefix, en de agentextensie als
    geheel. Een subattribuut of ander schema geeft `400 invalidValue` in plaats van een stil
    onvolledige selectie.
    """

    keep: frozenset[str] = frozenset()
    gone: frozenset[str] = frozenset()

    @classmethod
    def out(cls, request: Request) -> Projection:
        """Lees en controleer de parameters; vóór elke mutatie, zodat een fout niets wijzigt."""
        params = request.query_params
        if "attributes" in params and "excludedAttributes" in params:
            raise ScimError(
                400, "attributes en excludedAttributes sluiten elkaar uit", "invalidValue"
            )
        return cls(
            _selection(params.get("attributes", "")),
            _selection(params.get("excludedAttributes", "")),
        )

    def pas_to(self, resource: dict[str, Any]) -> dict[str, Any]:
        """De resource met alleen de gevraagde attributen."""

        def visible(name: str) -> bool:
            key = name.lower()
            if key in ALWAYS:
                return True
            return key in self.keep if self.keep else key not in self.gone

        return {k: v for k, v in resource.items() if visible(k)}


def _selection(text: str) -> frozenset[str]:
    names = set()
    for raw in (part.strip() for part in text.split(",")):
        name = scim.without_core_prefix(raw)
        if not name:
            continue
        if name.lower() != scim.URN_AGENT.lower() and (
            "." in name or "[" in name or name.lower().startswith("urn:")
        ):
            raise ScimError(
                400, f"{raw!r} valt buiten het profiel: alleen hele attributen", "invalidValue"
            )
        names.add(name.lower())
    return frozenset(names)


def _reply(
    resource: dict[str, Any], projection: Projection | None = None, status: int = 200
) -> Response:
    """SCIM-antwoord; `ETag` en `Location` komen uit de volledige resource, vóór de projectie."""
    headers = {}
    if "meta" in resource:
        headers["ETag"] = resource["meta"]["version"]
        headers["Location"] = resource["meta"]["location"]
    content = projection.pas_to(resource) if projection else resource
    return JSONResponse(content, status_code=status, media_type=scim.MEDIA, headers=headers)


def _require_version(request: Request, current: dict[str, Any]) -> None:
    """`If-Match` bij PUT, PATCH en DELETE (RFC 7644 §3.14); `412` bij een andere versie.

    Zwakke vergelijking: SCIM gebruikt zwakke ETags (`W/"3"`) juist met `If-Match` (RFC 7644
    §3.14), terwijl RFC 9110 §13.1.1 voor `If-Match` sterke vergelijking voorschrijft en een zwakke
    ETag dan nooit zou overeenkomen. Zonder header geldt last-write-wins. Een waarde die geen `*`
    en geen lijst van entity-tags is, kan niet overeenkomen: ook `412`, vóór er iets wijzigt.
    """
    headers = request.headers.getlist("if-match")
    if not headers:
        return
    value = ", ".join(headers).strip(" \t")
    if value == "*":
        return
    version = str(current["meta"]["version"])
    if not _ETAG_LIST.fullmatch(value):
        raise ScimError(
            412, f"If-Match {value!r} is geen * en geen lijst van entity-tags (RFC 9110 §13.1.1)"
        )
    tags = {t.removeprefix("W/") for t in re.findall(_ETAG, value)}
    if version.removeprefix("W/") not in tags:
        raise ScimError(412, f"If-Match komt niet overeen met de huidige versie {version}")


def _log_scim(
    service: Service, principal: Principal, operation: str, purpose: str, outcome: str
) -> None:
    service.storage.log(
        {
            "kind": "scim",
            "actor": principal.kind,
            "operation": operation,
            "resource": purpose,
            "outcome": outcome,
        },
        service.clock.now(),
    )


def _verify_role(
    service: Service,
    principal: Principal,
    old: dict[str, Any] | None,
    new: dict[str, Any],
    operation: str,
) -> None:
    """Rolscheiding op opgeslagen resource én resultaat; `userType`-klasse is onveranderlijk."""
    class_name = "agent" if is_agent(new) else "human"
    purpose = f"User {new.get('userName', old['userName'] if old else '?')}"
    if old is not None and is_agent(old) != is_agent(new):
        _log_scim(service, principal, operation, purpose, "denied_role_change")
        raise ScimError(400, "userType kan niet wisselen tussen mens en agent", "mutability")
    expected = {"source": "human", "administrator": "agent"}.get(principal.kind)
    if expected != class_name:
        _log_scim(service, principal, operation, purpose, "denied_rolscheiding")
        raise ScimError(403, f"{principal.kind} mag geen {class_name} beheren")


def _enrich(service: Service, resource: dict[str, Any]) -> dict[str, Any]:
    """Uitgaande User: effectieve status voor agents, `groups` voor mensen."""
    if is_agent(resource):
        return service.m.effectief(resource)
    resource["groups"] = [
        {"value": g["id"], "display": g["displayName"], "$ref": g["meta"]["location"]}
        for g in service.storage.all("Group")
        if resource["id"] in scim.members_of(g)
    ]
    return resource


def _whole(request: Request, name: str, default: int) -> int:
    value = request.query_params.get(name)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError as error:
        raise ScimError(400, f"{name} moet een geheel getal zijn", "invalidValue") from error


def _entries(items: list[dict[str, Any]], request: Request) -> Response:
    """Lijst met filter en paginering (RFC 7644 §3.4.2); sorteren valt buiten het profiel."""
    params = request.query_params
    if "sortBy" in params or "sortOrder" in params:
        raise ScimError(
            400, "sorteren wordt niet ondersteund (sort.supported is false)", "invalidValue"
        )
    projection = Projection.out(request)
    pairs = scim.parse_filter(params["filter"]) if "filter" in params else []
    found = [r for r in items if scim.meets(r, pairs)]
    # Kleiner dan 1 telt als 1, negatief als 0 (RFC 7644 §3.4.2.4); maximaal maxResults.
    start = max(_whole(request, "startIndex", 1), 1)
    count = min(max(_whole(request, "count", 100), 0), 200)
    page = found[start - 1 : start - 1 + count]
    return JSONResponse(
        {
            "schemas": [scim.URN_LIST],
            "totalResults": len(found),
            "itemsPerPage": len(page),
            "startIndex": start,
            "Resources": [projection.pas_to(r) for r in page],
        },
        media_type=scim.MEDIA,
    )


def _fetch(service: Service, kind: str, id_: str) -> dict[str, Any]:
    found = service.storage.fetch(kind, id_)
    if found is None:
        raise ScimError(404, f"{kind} {id_} bestaat niet")
    return found


# Users -------------------------------------------------------------------------------------------


async def _write_user(
    service: Service, mutation: Mutation, old: dict[str, Any] | None, body: dict[str, Any]
) -> dict[str, Any]:
    """Gedeelde route voor POST, PUT en PATCH op Users (binnen de lock)."""
    principal, op = mutation.principal, mutation.op
    new = scim.validate_user(scim.strip_server(body, scim.USER_SERVER))
    _verify_role(service, principal, old, new, op)
    now = iso(service.clock.now())
    if is_agent(new):
        saved = await _write_agent(service, mutation, old, new)
    elif old is None:
        with service.storage.transaction():
            saved = service.storage.create("User", new, now)
            _log_scim(service, principal, op, f"User {saved['userName']}", "ok")
        path = service.cfg.lab_secrets_dir / "owners" / f"{saved['id']}.token"
        service.storage.token_before("owner", saved["id"], path)
    else:
        with service.storage.transaction():
            saved = service.storage.replace("User", old["id"], new, now)
            affected = service.m.block_after_user_change(old, saved)
            _log_scim(service, principal, op, f"User {saved['userName']}", "ok")
        await service.m.sync_after_user_change(old["id"], affected)
    return saved


async def _write_agent(
    service: Service, mutation: Mutation, old: dict[str, Any] | None, new: dict[str, Any]
) -> dict[str, Any]:
    actor = mutation.principal.kind
    # Een actieve eigenaar is alleen bij aanmaak vereist; bij een wijziging controleert de motor
    # hem bij eigenaarswissel en heractivering, zodat een noodstop ook na een leaver kan.
    if old is None:
        service.m.verify_owner(ext(new)["owner"]["value"])
    with service.storage.transaction():
        if old is None:
            created = service.storage.create("User", new, iso(service.clock.now()))
            saved = service.m.register_item_creation(created, actor)
        else:
            saved = service.m.register_item_agent_change(old, new, actor, mutation.switch)
        _log_scim(service, mutation.principal, mutation.op, f"User {saved['userName']}", "ok")
    if old is None:
        await service.m.sync_after_creation(saved)
    else:
        await service.m.sync_after_agent_change(saved)
    return saved


async def _remove_user(service: Service, principal: Principal, old: dict[str, Any]) -> None:
    _verify_role(service, principal, old, old, "DELETE")
    with service.storage.transaction():
        if is_agent(old):
            service.m.register_item_removal(old, principal.kind)
            affected: list[dict[str, Any]] = []
        else:
            affected = service.m.block_after_user_change(old, None)
            affected += _remove_memberships(service, principal, old["id"])
            service.storage.revoke_token_in(old["id"])
        service.storage.remove("User", old["id"])
        _log_scim(service, principal, "DELETE", f"User {old['userName']}", "ok")
    if is_agent(old):
        await service.m.sync_after_removal(old)
    else:
        await service.m.sync_after_user_change(old["id"], affected)


def _remove_memberships(
    service: Service, principal: Principal, user_id: str
) -> list[dict[str, Any]]:
    """Haal een verwijderde medewerker uit elke groep, in de transactie van de verwijdering.

    Zonder deze stap blijft een member naar een niet-bestaande User staan en weigert elke latere
    `PUT` of `PATCH` op die groep (`member ... is geen bestaande medewerker`).
    """
    affected: list[dict[str, Any]] = []
    for group in service.storage.all("Group"):
        if user_id not in scim.members_of(group):
            continue
        new = dict(group, members=[m for m in group["members"] if m["value"] != user_id])
        saved = service.storage.replace("Group", group["id"], new, iso(service.clock.now()))
        affected += service.m.block_after_group_change(group, saved)[1]
        _log_scim(service, principal, "DELETE", f"Group {group['displayName']}", "member_removed")
    return affected


def _switch_out_put(service: Service, old: dict[str, Any], body: dict[str, Any]) -> bool | None:
    """`active` uit een PUT op een agent, alleen als hij afwijkt van de effectieve waarde.

    Een PUT bevat de hele resource; wie de gelezen agent ongewijzigd terugschrijft, geeft geen
    opdracht. Een expliciete noodstop op een al gedeactiveerde agent gaat via PATCH.
    """
    if not is_agent(old):
        return None
    desired = scim.normalize_names(body, scim.CORE).get("active")
    if not isinstance(desired, bool):
        return None
    return desired if desired != service.m.effectief(old)["active"] else None


def _users(app: FastAPI, service: Service) -> None:
    base = "/scim/v2/Users"

    @app.get(base)
    async def entries(request: Request) -> Response:
        _principal(service, request, *READERS)
        return _entries([_enrich(service, u) for u in service.storage.all("User")], request)

    @app.get(base + "/{id_}")
    async def one(id_: str, request: Request) -> Response:
        _principal(service, request, *READERS)
        projection = Projection.out(request)
        return _reply(_enrich(service, _fetch(service, "User", id_)), projection)

    @app.post(base)
    async def create(request: Request) -> Response:
        principal = _principal(service, request, *MUTATORS)
        projection, body = Projection.out(request), await _json(request)
        async with service.lock:
            saved = await _write_user(service, Mutation(principal, "POST"), None, body)
        return _reply(_enrich(service, saved), projection, 201)

    @app.put(base + "/{id_}")
    async def replace(id_: str, request: Request) -> Response:
        principal = _principal(service, request, *MUTATORS)
        projection, body = Projection.out(request), await _json(request)
        async with service.lock:
            old = _fetch(service, "User", id_)
            _require_version(request, old)
            mutation = Mutation(principal, "PUT", _switch_out_put(service, old, body))
            saved = await _write_user(service, mutation, old, body)
        return _reply(_enrich(service, saved), projection)

    @app.patch(base + "/{id_}")
    async def change(id_: str, request: Request) -> Response:
        principal = _principal(service, request, *MUTATORS)
        projection, body = Projection.out(request), await _json(request)
        async with service.lock:
            old = _fetch(service, "User", id_)
            _require_version(request, old)
            # De gelezen vorm (effectieve status, groups): readOnly-waarden mogen ongewijzigd terug.
            new = scim.pas_patch_to(_enrich(service, dict(old)), body, "User")
            mutation = Mutation(principal, "PATCH", scim.switch_out_patch(body))
            saved = await _write_user(service, mutation, old, new)
        return _reply(_enrich(service, saved), projection)

    @app.delete(base + "/{id_}")
    async def remove(id_: str, request: Request) -> Response:
        principal = _principal(service, request, *MUTATORS)
        async with service.lock:
            old = _fetch(service, "User", id_)
            _require_version(request, old)
            await _remove_user(service, principal, old)
        return Response(status_code=204)


# Groups ------------------------------------------------------------------------------------------


def _verify_members(service: Service, group: dict[str, Any]) -> None:
    for member in scim.members_of(group):
        user = service.storage.fetch("User", member)
        if user is None or is_agent(user):
            raise ScimError(400, f"member {member} is geen bestaande medewerker", "invalidValue")


async def _write_group(
    service: Service,
    principal: Principal,
    old: dict[str, Any] | None,
    body: dict[str, Any],
    op: str,
) -> dict[str, Any]:
    new = scim.validate_group(scim.strip_server(body, scim.GROUP_SERVER))
    _verify_members(service, new)
    now = iso(service.clock.now())
    with service.storage.transaction():
        if old is None:
            saved = service.storage.create("Group", new, now)
        else:
            saved = service.storage.replace("Group", old["id"], new, now)
        owners, affected = service.m.block_after_group_change(old, saved)
        _log_scim(service, principal, op, f"Group {saved['displayName']}", "ok")
    await service.m.sync_after_group_change(owners, affected)
    return saved


def _groups(app: FastAPI, service: Service) -> None:
    base = "/scim/v2/Groups"

    @app.get(base)
    async def entries(request: Request) -> Response:
        _principal(service, request, *READERS)
        return _entries(service.storage.all("Group"), request)

    @app.get(base + "/{id_}")
    async def one(id_: str, request: Request) -> Response:
        _principal(service, request, *READERS)
        return _reply(_fetch(service, "Group", id_), Projection.out(request))

    @app.post(base)
    async def create(request: Request) -> Response:
        principal = _principal(service, request, "source")
        projection, body = Projection.out(request), await _json(request)
        async with service.lock:
            saved = await _write_group(service, principal, None, body, "POST")
        return _reply(saved, projection, 201)

    @app.put(base + "/{id_}")
    async def replace(id_: str, request: Request) -> Response:
        principal = _principal(service, request, "source")
        projection, body = Projection.out(request), await _json(request)
        async with service.lock:
            old = _fetch(service, "Group", id_)
            _require_version(request, old)
            saved = await _write_group(service, principal, old, body, "PUT")
        return _reply(saved, projection)

    @app.patch(base + "/{id_}")
    async def change(id_: str, request: Request) -> Response:
        principal = _principal(service, request, "source")
        projection, body = Projection.out(request), await _json(request)
        async with service.lock:
            old = _fetch(service, "Group", id_)
            _require_version(request, old)
            new = scim.pas_patch_to(old, body, "Group")
            saved = await _write_group(service, principal, old, new, "PATCH")
        return _reply(saved, projection)

    @app.delete(base + "/{id_}")
    async def remove(id_: str, request: Request) -> Response:
        principal = _principal(service, request, "source")
        async with service.lock:
            old = _fetch(service, "Group", id_)
            _require_version(request, old)
            with service.storage.transaction():
                service.storage.remove("Group", id_)
                owners, affected = service.m.block_after_group_change(old, None)
                _log_scim(service, principal, "DELETE", f"Group {old['displayName']}", "ok")
            await service.m.sync_after_group_change(owners, affected)
        return Response(status_code=204)


# Discovery ---------------------------------------------------------------------------------------


def _discovery_reply(request: Request, content: dict[str, Any]) -> Response:
    """Discovery negeert queryparameters, maar een filter krijgt `403` (RFC 7644 §4)."""
    if "filter" in request.query_params:
        raise ScimError(403, "filteren op discovery-endpoints wordt niet ondersteund")
    return JSONResponse(content, media_type=scim.MEDIA)


def _one_out(resources: list[dict[str, Any]], id_: str, kind: str) -> dict[str, Any]:
    for resource in resources:
        if str(resource["id"]).lower() == id_.lower():
            return resource
    raise ScimError(404, f"{kind} {id_} bestaat niet")


def _discovery(app: FastAPI, service: Service) -> None:
    def base() -> str:
        return service.storage.base_url

    def schemas() -> list[dict[str, Any]]:
        return [*scim.core_schemas(base()), scim.agent_schema(base())]

    @app.get("/scim/v2/ServiceProviderConfig")
    async def spc(request: Request) -> Response:
        return _discovery_reply(request, scim.service_provider_config(base()))

    @app.get("/scim/v2/ResourceTypes")
    async def resource_types(request: Request) -> Response:
        return _discovery_reply(request, scim.list_response(scim.resource_types(base())))

    @app.get("/scim/v2/ResourceTypes/{id_}")
    async def resource_type(id_: str, request: Request) -> Response:
        found = _one_out(scim.resource_types(base()), id_, "ResourceType")
        return _discovery_reply(request, found)

    @app.get("/scim/v2/Schemas")
    async def all_schemas(request: Request) -> Response:
        return _discovery_reply(request, scim.list_response(schemas()))

    @app.get("/scim/v2/Schemas/{id_}")
    async def schema(id_: str, request: Request) -> Response:
        return _discovery_reply(request, _one_out(schemas(), id_, "Schema"))


def _not_supported(app: FastAPI) -> None:
    """Buiten het profiel: `501` in SCIM-formaat (RFC 7644 §3.11 en §3.12, tabel 8)."""
    methods = ["GET", "POST", "PUT", "PATCH", "DELETE"]

    async def not_supported(request: Request) -> Response:
        raise ScimError(501, f"{request.url.path} wordt niet ondersteund in dit profiel")

    app.add_api_route("/scim/v2/Me", not_supported, methods=methods)
    for path in ("Bulk", ".search", "Users/.search", "Groups/.search"):
        app.add_api_route(f"/scim/v2/{path}", not_supported, methods=["POST"])


# Beheer ------------------------------------------------------------------------------------------


def _summary_row(service: Service, agent: dict[str, Any]) -> dict[str, Any]:
    eff = service.m.effectief(agent)
    e = ext(eff)
    owner_id = e["owner"]["value"]
    groups = service.storage.all("Group")
    return {
        "id": agent["id"],
        "agent": agent["userName"],
        "owner": e["owner"].get("display"),
        "owner_id": owner_id,
        "teams": [g["displayName"] for g in groups if owner_id in scim.members_of(g)],
        "purpose": e["purpose"],
        "risk_class": e["risk_class"],
        "status": e["lifecycleStatus"],
        "reason": e["status_reason"],
        "statusSince": e["statusSince"],
        "expiry_date": e["expiry_date"],
        "lastConfirmation": e.get("lastConfirmation"),
        "nextReview": e.get("nextReview"),
        "confirmation_deadline": e.get("confirmation_deadline"),
        "version": agent["meta"]["version"],
    }


def _agent(service: Service, id_: str) -> dict[str, Any]:
    agent = service.storage.fetch("User", id_)
    if agent is None or not is_agent(agent):
        raise ScimError(404, f"agent {id_} bestaat niet")
    return agent


async def _confirm(
    service: Service, principal: Principal, id_: str, body: dict[str, Any]
) -> Response:
    if principal.subject is None:
        raise ScimError(403, "eigenaarstoken zonder subject")
    async with service.lock:
        agent = _agent(service, id_)
        try:
            saved = await service.m.confirm(
                agent, principal.subject, str(body.get("purpose", "")), str(body.get("version", ""))
            )
        except ScimError as error:
            if error.status == 403:
                _log_scim(
                    service,
                    principal,
                    "confirmation",
                    f"User {agent['userName']}",
                    "denied_not_owner",
                )
            raise
    return _reply(service.m.effectief(saved))


def _admin(app: FastAPI, service: Service) -> None:
    @app.get("/admin/agents")
    async def overview(request: Request) -> Response:
        _principal(service, request, "administrator")
        rules = [_summary_row(service, a) for a in service.storage.agents()]
        return JSONResponse({"timestamp": iso(service.clock.now()), "agents": rules})

    @app.post("/admin/check")
    async def check(request: Request) -> Response:
        _principal(service, request, "administrator")
        async with service.lock:
            transitions = service.m.create_persistent()
            try:
                await service.recovery_fga()
                await service.m.rebuild_everything()
            except FgaError as error:
                raise ScimError(
                    503, f"controle onvolledig, tuples niet herbouwd: {error}"
                ) from error
        return JSONResponse(
            {
                "timestamp": iso(service.clock.now()),
                "transitions": [o.__dict__ for o in transitions],
            }
        )

    @app.post("/admin/agents/{id_}/confirmation")
    async def confirmation(id_: str, request: Request) -> Response:
        principal = _principal(service, request, "owner")
        return await _confirm(service, principal, id_, await _json(request))

    @app.get("/admin/agents/{id_}/relationship_check")
    async def relationship_check(id_: str, request: Request) -> Response:
        _principal(service, request, "administrator")
        return await _relationship_check(service, _agent(service, id_), request)

    if service.clock.demo_mode:
        _demo_clock(app, service)


async def _relationship_check(
    service: Service, agent: dict[str, Any], request: Request
) -> Response:
    relationship = request.query_params.get("relationship", "read")
    case_id = request.query_params.get("case_id", "")
    if relationship not in RELATIONSHIPS or not case_id:
        raise ScimError(400, f"relatie ({'|'.join(RELATIONSHIPS)}) en dossier zijn verplicht")
    try:
        allowed = await service.m.relationship_check(agent, relationship, case_id)
    except FgaError as error:
        raise ScimError(503, str(error)) from error
    return JSONResponse(
        {
            "agent": agent["userName"],
            "relationship": relationship,
            "case_id": case_id,
            "current_timestamp": iso(service.clock.now()),
            "allowed": allowed,
        }
    )


def _demo_clock(app: FastAPI, service: Service) -> None:
    @app.post("/admin/clock")
    async def clock(request: Request) -> Response:
        _principal(service, request, "administrator")
        body = await _json(request)
        async with service.lock:
            try:
                now = service.clock.zet_forward(parse_duration(str(body.get("forward", ""))))
            except ValueError as error:
                raise ScimError(400, str(error), "invalidValue") from error
            service.storage.log(
                {
                    "kind": "lifecycle",
                    "event": "demo_clock_forward",
                    "actor": "administrator",
                    "reason": body.get("forward"),
                },
                now,
            )
        return JSONResponse(
            {"timestamp": iso(now), "offset_seconds": service.clock.offset.total_seconds()}
        )


# Logboek en OpenFGA ------------------------------------------------------------------------------


def _validate_toolcall(body: dict[str, Any]) -> dict[str, Any]:
    """Het toolcall-record van de poort: alleen bekende velden, met het juiste type.

    Raises:
        ScimFout: `400 invalidValue` bij een ander soort record, een onbekend of gereserveerd veld
            (`tijd`, `nr`, `vorige`, `hash` zet het register zelf) of een ongeldige waarde.
    """
    if body.get("kind") != "toolcall":
        raise ScimError(400, "de poort schrijft alleen records van soort toolcall", "invalidValue")
    unknown = sorted(set(body) - set(TOOLCALL_FIELDS))
    if unknown:
        raise ScimError(400, f"onbekende velden in het toolcall-record: {unknown}", "invalidValue")
    if not isinstance(body.get("tool"), str) or not body["tool"]:
        raise ScimError(400, "tool is verplicht", "invalidValue")
    for field_name in TOOLCALL_TEXT:
        if body.get(field_name) is not None and not isinstance(body[field_name], str):
            raise ScimError(400, f"{field_name} moet een string of null zijn", "invalidValue")
    _require_checks(body.get("checks"), body.get("decision"))
    return body


def _require_checks(checks: Any, decision: Any) -> None:
    if (
        not isinstance(checks, dict)
        or set(checks) != set(STEPS)
        or any(outcome not in OUTCOMES for outcome in checks.values())
    ):
        raise ScimError(400, f"controles vereist {STEPS} met een van {OUTCOMES}", "invalidValue")
    if decision not in ("allowed", "denied"):
        raise ScimError(400, "beslissing moet toegestaan of geweigerd zijn", "invalidValue")
    if decision == "allowed" and set(checks.values()) != {"ok"}:
        raise ScimError(400, "een toegestane toolcall vereist ok voor elke stap", "invalidValue")


async def _write_toolcall(service: Service, body: dict[str, Any]) -> Response:
    """Toolcall-record van de poort; bij `toegestaan` de definitieve toelating onder het slot."""
    body = _validate_toolcall(body)
    async with service.lock:
        rejection = None
        if body["decision"] == "allowed":
            rejection = service.m.verify_admission(body)
            if rejection is not None:
                body = {
                    **body,
                    "decision": "denied",
                    "reason": "state_changed",
                    "explanation": rejection,
                    "checks": {**body["checks"], "audit_log": "denied"},
                }
        record = service.storage.log(body, service.clock.now())
    return JSONResponse(record, status_code=409 if rejection else 201)


def _audit_log(app: FastAPI, service: Service) -> None:
    @app.get("/audit_log")
    async def read(request: Request) -> Response:
        _principal(service, request, "administrator", "gateway")
        return JSONResponse({"records": service.storage.audit_log()})

    @app.post("/audit_log")
    async def write(request: Request) -> Response:
        _principal(service, request, "gateway")
        return await _write_toolcall(service, await _json(request))

    @app.get("/openfga")
    async def openfga(request: Request) -> Response:
        _principal(service, request, "administrator", "gateway")
        async with service.lock:
            try:
                ids = await service.recovery_fga()
            except FgaError as error:
                raise ScimError(503, str(error)) from error
        return JSONResponse({"store_id": ids.store_id, "model_id": ids.model_id})

    @app.get("/health")
    async def health() -> Response:
        ready = service.engine is not None and not service.storage.blocked
        return JSONResponse(
            {"status": "ok" if ready else "niet gereed", "audit_log": service.storage.blocked},
            status_code=200 if ready else 503,
        )


def create_app(service: Service) -> FastAPI:
    """Bouw de FastAPI-app rond een dienst (tests geven een eigen dienst mee)."""

    @asynccontextmanager
    async def lifetime(_: FastAPI) -> AsyncGenerator[None]:
        if service.engine is None:
            await service.start()
        yield

    app = FastAPI(title="agent-lifecycle register", lifespan=lifetime)

    @app.exception_handler(ScimError)
    async def scim_error(_: Request, error: ScimError) -> Response:
        return JSONResponse(error.resource(), status_code=error.status, media_type=scim.MEDIA)

    @app.exception_handler(AuditLogError)
    async def audit_log_error(_: Request, error: AuditLogError) -> Response:
        return JSONResponse(
            ScimError(503, str(error)).resource(), status_code=503, media_type=scim.MEDIA
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, error: StarletteHTTPException) -> Response:
        # Onbekend pad of methode onder /scim/v2: ook dan een SCIM-foutresource (RFC 7644 §3.12).
        if not request.url.path.startswith("/scim/v2"):
            return await http_exception_handler(request, error)
        return JSONResponse(
            ScimError(error.status_code, str(error.detail)).resource(),
            status_code=error.status_code,
            media_type=scim.MEDIA,
            headers=error.headers,
        )

    _not_supported(app)
    _discovery(app, service)
    _users(app, service)
    _groups(app, service)
    _admin(app, service)
    _audit_log(app, service)
    return app


def create_service(cfg: Settings | None = None) -> Service:
    """Dienst uit de omgeving: preshared key, demoklok (`DEMO_CLOCK=1`) en modelbestand."""
    cfg = cfg or Settings.from_environment()
    key = os.environ.get("OPENFGA_PRESHARED_KEY", "")
    if not key:
        raise SystemExit("OPENFGA_PRESHARED_KEY ontbreekt; `make` zet hem in .env")
    model_path = Path(os.environ.get("OPENFGA_MODEL_PATH", "/app/openfga/model.json"))
    clock = Clock(demo_mode=os.environ.get("DEMO_CLOCK") == "1")
    base = os.environ.get("REGISTRY_BASE", cfg.registry_url)
    storage = Storage(cfg.db_path, cfg.anchor_path, base)
    return Service(cfg, clock, storage, key, json.loads(model_path.read_text(encoding="utf-8")))


def main() -> None:
    """Start het register."""
    logging.basicConfig(level=logging.INFO)
    uvicorn.run(create_app(create_service()), host="0.0.0.0", port=8000, log_level="info")  # noqa: S104
