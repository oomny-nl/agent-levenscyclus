"""De vijf controles per toolcall (ONTWERP §4.4): assertie, levenscyclus, tool, relatie, logboek.

De eerste weigering bepaalt de reden; overgeslagen stappen staan als `not_executed` in het
record. Register en OpenFGA onbereikbaar: fail closed. Verlies van de OpenFGA-store: één herstel
via het register, dan één herhaling.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

from lifecycle.assertion import AssertionError, sub_out_assertion, verify_assertion
from lifecycle.config import Settings
from lifecycle.fga import Fga, FgaError, FgaIds, Tuple
from lifecycle.gateway.case_data import CASES, TOOLS
from lifecycle.gateway.registry import Registry, RegistryError
from lifecycle.gateway.storage import GatewayStorage
from lifecycle.registry.scim import URN_AGENT

log = logging.getLogger("gateway")
STEPS = ("assertion", "lifecycle", "tool", "relationship", "audit_log")
STATUS_REASON = {
    "deactivated": "agent_deactivated",
    "review_required": "review_required",
    "expired": "agent_expired",
}


class Denied(Exception):
    """Eén controle wees de aanroep af.

    Attributes:
        stap: Naam van de controle.
        code: Machineleesbare reden.
        reden: Toelichting voor mens en logboek.
        status: HTTP-status (401 identiteit, 403 autorisatie, 503 afhankelijkheid).
    """

    def __init__(self, step: str, code: str, reason: str, status: int) -> None:
        super().__init__(reason)
        self.step, self.code, self.reason, self.status = step, code, reason, status


@dataclass
class Agent:
    """Wat de tools over de toegelaten agent mogen weten."""

    id: str
    name: str
    owner_name: str | None
    record_version: str
    jti: str
    reviewed_op: str
    record: dict[str, Any] = field(repr=False)


@dataclass
class Decision:
    """Uitkomst van de controles, zoals naar het logboek geschreven."""

    allowed: bool
    agent: Agent | None
    record: dict[str, Any]
    error: Denied | None = None


class Access:
    """De controles, met hun afhankelijkheden.

    Args:
        inst: Instellingen (`gateway_url` is de `aud`).
        register: Registerclient met het poort-token.
        fga: OpenFGA-toegang (id's komen van het register).
        opslag: Poortopslag voor `jti`-reserveringen.
    """

    def __init__(
        self, cfg: Settings, registry: Registry, fga: Fga, storage: GatewayStorage
    ) -> None:
        self.cfg = cfg
        self.registry = registry
        self.fga = fga
        self.storage = storage
        self._case_teams: dict[str, str | None] = {}
        # Eén schrijver tegelijk op `dossier#team`: twee toolcalls die tegelijk dezelfde tuple
        # schrijven, laten de tweede write falen (OpenFGA weigert een bestaande tuple), en een
        # herstel mag niet verweven raken met een koppeling op de oude store.
        self._case_lock = asyncio.Lock()

    # Stap 1 en 2 ------------------------------------------------------------------------------

    async def _assertion(self, authorization: str, checks: dict[str, str]) -> Agent:
        if not authorization.lower().startswith("bearer "):
            raise Denied("assertion", "assertion_missing", "Bearer-assertie ontbreekt", 401)
        token = authorization[7:].strip()
        try:
            sub = sub_out_assertion(token)
        except AssertionError as error:
            raise Denied("assertion", error.code, error.reason, 401) from error
        try:
            record = await self.registry.fetch_agent(sub)
        except RegistryError as error:
            raise Denied("assertion", "registry_unreachable", str(error), 503) from error
        if record is None:
            raise Denied("assertion", "agent_unknown", f"geen agent met id {sub}", 401)
        e = record[URN_AGENT]
        try:
            claims = verify_assertion(
                token, e["publicKey"], self.cfg.gateway_url, self.cfg.max_skew
            )
        except AssertionError as error:
            raise Denied("assertion", error.code, error.reason, 401) from error
        if not self.storage.reserve_jti(sub, claims["jti"], int(claims["exp"]) + self.cfg.max_skew):
            raise Denied("assertion", "assertion_reused", "deze assertie is al gebruikt", 401)
        checks["assertion"] = "ok"
        return Agent(
            id=record["id"],
            name=record["userName"],
            owner_name=e["owner"].get("display"),
            record_version=record["meta"]["version"],
            jti=claims["jti"],
            reviewed_op=e["reviewedOp"],
            record=record,
        )

    @staticmethod
    def _lifecycle(agent: Agent, checks: dict[str, str]) -> None:
        e = agent.record[URN_AGENT]
        status = e.get("lifecycleStatus")
        if status == "active" and agent.record.get("active") is True:
            checks["lifecycle"] = "ok"
            return
        code = STATUS_REASON.get(str(status), "agent_deactivated")
        raise Denied("lifecycle", code, f"agent is {status} ({e.get('status_reason')})", 403)

    # Stap 3 en 4 ------------------------------------------------------------------------------

    async def _check(
        self, user: str, relationship: str, obj: str, context: dict[str, Any] | None
    ) -> bool:
        """OpenFGA-check met één herstelpoging bij storeverlies."""
        try:
            return await self.fga.check(user, relationship, obj, context)
        except FgaError as error:
            log.warning("OpenFGA-check mislukte (%s); herstel via het register", error)
            await self.recovery()
            return await self.fga.check(user, relationship, obj, context)

    async def _tool(self, agent: Agent, tool: str, checks: dict[str, str]) -> None:
        try:
            allowed = await self._check(f"agent:{agent.id}", "allowed", f"tool:{tool}", None)
        except (FgaError, RegistryError) as error:
            raise Denied("tool", "openfga_unreachable", str(error), 503) from error
        if not allowed:
            raise Denied(
                "tool", "tool_not_allowed", f"tool {tool} staat niet in toegestaneTools", 403
            )
        checks["tool"] = "ok"

    async def _relationship(
        self, agent: Agent, tool: str, case_id: str | None, checks: dict[str, str]
    ) -> None:
        relationship = TOOLS.get(tool)
        if relationship is None:
            raise Denied("relationship", "tool_unknown", f"tool {tool} bestaat niet", 403)
        if not case_id or case_id not in CASES:
            raise Denied(
                "relationship", "case_id_unknown", f"dossier {case_id!r} bestaat niet", 403
            )
        try:
            await self._link_case_id(case_id)
            allowed = await self._check(
                f"agent:{agent.id}",
                relationship,
                f"case:{case_id}",
                {"current_timestamp": agent.reviewed_op},
            )
        except (FgaError, RegistryError) as error:
            raise Denied("relationship", "openfga_unreachable", str(error), 503) from error
        if not allowed:
            raise Denied(
                "relationship",
                "missing_relationship",
                f"geen relatie {relationship} van {agent.name} op dossier {case_id}",
                403,
            )
        checks["relationship"] = "ok"

    # Dossierrelaties en herstel ---------------------------------------------------------------

    async def sync_cases(self) -> None:
        """`dossier#team` voor elk dossier gelijk aan het huidige team (idempotent)."""
        async with self._case_lock:
            for number in CASES:
                await self._link(number)

    async def _link_case_id(self, number: str) -> None:
        """Breng `dossier#team` van één dossier in lijn met de huidige SCIM-id van zijn team.

        Een team dat wordt verwijderd en opnieuw aangemaakt, krijgt een nieuwe id. De poort vraagt
        die id daarom bij elke relatiecheck op en schrijft alleen bij een verschil. Bestaat het
        team niet, dan heeft het dossier geen teamrelatie en weigert de check.
        """
        async with self._case_lock:
            await self._link(number)

    async def _link(self, number: str) -> None:
        """`_link_case_id` voor wie het dossierslot al heeft."""
        team_id = await self.registry.team_id(CASES[number]["team"])
        if number in self._case_teams and self._case_teams[number] == team_id:
            return
        desired = {Tuple(f"team:{team_id}", "team", f"case:{number}")} if team_id else set()
        await self.fga.synchronize(f"case:{number}", "team", desired)
        self._case_teams[number] = team_id

    async def recovery(self) -> None:
        """Haal nieuwe id's bij het register (dat herstelt store en model); herschrijf dossiers."""
        async with self._case_lock:
            store_id, model_id = await self.registry.openfga_ids()
            if self.fga.renew(FgaIds(store_id, model_id)):
                log.warning(
                    "OpenFGA-store of model is vernieuwd; dossierrelaties worden herschreven"
                )
            self._case_teams.clear()
            for number in CASES:
                await self._link(number)

    # Alles samen ------------------------------------------------------------------------------

    async def verify(self, authorization: str, tool: str | None, case_id: str | None) -> Decision:
        """Voer de controles uit; bij `tools/call` ook het logboekrecord (stap 5).

        Args:
            authorization: Waarde van de Authorization-header.
            tool: Toolnaam bij `tools/call`, anders None (`initialize`, `tools/list`).
            dossier: Dossiernummer uit de argumenten.

        Returns:
            Het besluit; bij een weigering met de `Geweigerd`-fout erin.
        """
        checks = dict.fromkeys(STEPS, "not_executed")
        agent: Agent | None = None
        error: Denied | None = None
        try:
            agent = await self._assertion(authorization, checks)
            self._lifecycle(agent, checks)
            if tool is not None:
                await self._tool(agent, tool, checks)
                await self._relationship(agent, tool, case_id, checks)
        except Denied as denied:
            error = denied
            checks[denied.step] = "denied"
        record = _record(agent, tool, case_id, checks, error)
        if tool is None:
            return Decision(error is None, agent, record, error)
        return await self._log(agent, record, error)

    async def _log(
        self, agent: Agent | None, record: dict[str, Any], error: Denied | None
    ) -> Decision:
        try:
            status, logged = await self.registry.log(record)
        except RegistryError as unlogged:
            denial = Denied("audit_log", "audit_not_recorded", str(unlogged), 503)
            record["checks"]["audit_log"] = "denied"
            record.update(decision="denied", reason=denial.code)
            return Decision(False, agent, record, denial)
        if status == 409:
            denial = Denied("audit_log", "state_changed", str(logged.get("explanation")), 403)
            return Decision(False, agent, logged, denial)
        return Decision(error is None, agent, logged, error)


def _record(
    agent: Agent | None,
    tool: str | None,
    case_id: str | None,
    checks: dict[str, str],
    error: Denied | None,
) -> dict[str, Any]:
    if tool is not None:
        # Stap 5 legt elk tools/call-besluit vast, ook een eerdere weigering; mislukt dat, dan
        # zet `_log` hem op geweigerd.
        checks["audit_log"] = "ok"
    return {
        "kind": "toolcall",
        "agent": agent.id if agent else None,
        "agent_name": agent.name if agent else None,
        "owner_name": agent.owner_name if agent else None,
        "tool": tool,
        "case_id": case_id,
        "decision": "denied" if error else "allowed",
        "reason": error.code if error else None,
        "explanation": error.reason if error else None,
        "checks": checks,
        "record_version": agent.record_version if agent else None,
        "jti": agent.jti if agent else None,
    }
