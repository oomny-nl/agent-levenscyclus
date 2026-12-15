"""Levenscyclusmotor: effectieve status, overgangen en tuplesynchronisatie (ONTWERP §4.2, §4.3).

Consistentiecontract: weg van `actief` worden SCIM-mutatie en de nieuwe status van alle betrokken
agents in één transactie opgeslagen (`block_*`/`register_item_*`, synchroon) en daarna de relaties
gesynchroniseerd (`sync_*`, asynchroon); naar `actief` wordt eerst gesynchroniseerd en
teruggelezen, dan opgeslagen. Synchronisatie leest per subject, zodat relaties op voormalige
objecten ook verdwijnen.
"""

from __future__ import annotations

import copy
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from lifecycle.clock import Clock, iso, parse_timestamp
from lifecycle.config import Settings
from lifecycle.duration import parse_duration
from lifecycle.fga import Fga, FgaError, Tuple
from lifecycle.registry.scim import (
    AGENT_CONFIGURATION,
    URN_AGENT,
    ScimError,
    is_agent,
    members_of,
)
from lifecycle.registry.storage import Storage

log = logging.getLogger("engine")

ACTIVE = "active"
REVIEW = "review_required"
DEACTIVATED = "deactivated"
EXPIRED = "expired"
EMERGENCY_STOP = "disabled_by_administrator"
ENABLED = (ACTIVE, REVIEW)
STATUS_FIELDS = (
    "lifecycleStatus",
    "status_reason",
    "statusSince",
    "lastConfirmation",
    "confirmedVersion",
    "nextReview",
    "confirmation_deadline",
)
# Tuples die het register schrijft, met per relatie de kant waar de gebruiker of agent staat wiens
# synchronisatie de tuple bezit. `dossier#team` is van de poort en valt erbuiten.
REGISTRY_TUPLES = {
    ("user", "agent"): "user",
    ("agent", "owner"): "object",
    ("team", "member"): "user",
    ("tool", "allowed"): "user",
}


@dataclass(frozen=True)
class Transition:
    """Eén statusovergang, zoals de controle die teruggeeft."""

    agent: str
    agent_name: str
    of: str
    to: str
    reason: str
    since: str


def ext(agent: dict[str, Any]) -> dict[str, Any]:
    """De agentextensie van een User-resource."""
    return agent.setdefault(URN_AGENT, {})


def is_emergency_stop(agent: dict[str, Any]) -> bool:
    """Of de opgeslagen status een noodstop is (dominant)."""
    e = ext(agent)
    return e.get("lifecycleStatus") == DEACTIVATED and e.get("status_reason") == EMERGENCY_STOP


def effectief(agent: dict[str, Any], now: datetime, default_period: str) -> dict[str, Any]:
    """Bepaal de effectieve status op `nu` (tijdregels 1 tot 5 uit het ontwerp) op een kopie.

    Args:
        agent: Opgeslagen User-resource van een agent.
        nu: Registertijd.
        default_period: Standaard `bevestigingstermijn` als het record er geen heeft.

    Returns:
        Kopie van de resource met effectieve `levenscyclusStatus`, `statusReden`, `statusSinds`,
        `bevestigingsdeadline`, `beoordeeldOp` en afgeleid `active`.
    """
    snapshot = copy.deepcopy(agent)
    e = ext(snapshot)
    e["reviewedOp"] = iso(now)
    if not is_emergency_stop(snapshot):
        _pas_time_rules_to(e, now, default_period)
    snapshot["active"] = e.get("lifecycleStatus") in ENABLED
    return snapshot


def _pas_time_rules_to(e: dict[str, Any], now: datetime, default_period: str) -> None:
    expiry = parse_timestamp(e["expiry_date"])
    if expiry <= now:
        _zet(e, EXPIRED, "expiry_date_reaches", expiry)
        return
    next = e.get("nextReview")
    if e.get("lifecycleStatus") == ACTIVE and next and parse_timestamp(next) <= now:
        period = parse_duration(e.get("confirmation_window", default_period))
        _zet(e, REVIEW, "periodic_review", parse_timestamp(next))
        e["confirmation_deadline"] = iso(parse_timestamp(next) + period)
    deadline = e.get("confirmation_deadline")
    if e.get("lifecycleStatus") == REVIEW and deadline and parse_timestamp(deadline) <= now:
        _zet(e, DEACTIVATED, "not_reviewed", parse_timestamp(deadline))


def _zet(e: dict[str, Any], status: str, reason: str, since: datetime) -> None:
    e["lifecycleStatus"] = status
    e["status_reason"] = reason
    e["statusSince"] = iso(since)
    e.pop("confirmation_deadline", None)


def holder(t: Tuple) -> str | None:
    """Id van de gebruiker of agent die een register-tuple bezit; None voor andere tuples."""
    side = REGISTRY_TUPLES.get((t.object.partition(":")[0], t.relation))
    if side is None:
        return None
    return (t.user if side == "user" else t.object).partition(":")[2]


def _event(status: str) -> str:
    return {
        ACTIVE: "confirmed",
        REVIEW: "review_required",
        DEACTIVATED: "deactivated",
        EXPIRED: "expired",
    }[status]


class Engine:
    """Overgangen en synchronisatie; één instantie per registerproces.

    Args:
        opslag: Register-opslag.
        fga: OpenFGA-toegang.
        klok: Registerklok.
        instellingen: Standaardtermijnen.
    """

    def __init__(self, storage: Storage, fga: Fga, clock: Clock, settings: Settings) -> None:
        self.storage = storage
        self.fga = fga
        self.clock = clock
        self.settings = settings

    # Lezen ------------------------------------------------------------------------------------

    def effectief(self, agent: dict[str, Any]) -> dict[str, Any]:
        """Effectieve status op de huidige registertijd, verrijkt met eigenaarsgegevens."""
        snapshot = effectief(agent, self.clock.now(), self.settings.default_confirmation_window)
        e = ext(snapshot)
        owner = self.storage.fetch("User", e["owner"]["value"])
        if owner is not None:
            e["owner"] = {
                "value": owner["id"],
                "$ref": owner["meta"]["location"],
                "display": owner.get("displayName") or owner["userName"],
            }
        return snapshot

    def owner_of(self, agent: dict[str, Any]) -> dict[str, Any] | None:
        """De eigenaar-resource van een agent, of None."""
        return self.storage.fetch("User", ext(agent)["owner"]["value"])

    def verify_owner(self, owner_id: str) -> dict[str, Any]:
        """Eigenaar moet bestaan, actief zijn en een mens zijn.

        Raises:
            ScimFout: `400 invalidValue` anders.
        """
        owner = self.storage.fetch("User", owner_id)
        if owner is None:
            raise ScimError(400, f"eigenaar {owner_id} bestaat niet", "invalidValue")
        if is_agent(owner):
            raise ScimError(400, "The owner of an agent must be human", "invalidValue")
        if not owner.get("active", True):
            raise ScimError(400, f"eigenaar {owner['userName']} is niet actief", "invalidValue")
        return owner

    def _agents_of(self, owners: set[str]) -> list[dict[str, Any]]:
        return [a for a in self.storage.agents() if ext(a)["owner"]["value"] in owners]

    # Status opslaan ---------------------------------------------------------------------------

    def _save_status(
        self,
        agent: dict[str, Any],
        status: str,
        reason: str,
        actor: str,
        *,
        evidence: dict[str, Any] | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        """Sla een nieuwe opgeslagen status op (versie omhoog) en log de overgang.

        `velden` komen in de extensie, `bewijs` alleen in het levenscyclusrecord.
        """
        now = self.clock.now()
        e = ext(agent)
        of = e.get("lifecycleStatus", "new")
        _zet(e, status, reason, now)
        if status == REVIEW:
            period = parse_duration(
                e.get("confirmation_window", self.settings.default_confirmation_window)
            )
            e["confirmation_deadline"] = iso(now + period)
        e.update(fields)
        agent["active"] = status in ENABLED
        with self.storage.transaction():
            saved = self.storage.replace("User", agent["id"], agent, iso(now))
            self._log_lifecycle(saved, _event(status), actor, reason, of=of, **(evidence or {}))
        return saved

    def _log_lifecycle(
        self, agent: dict[str, Any], event: str, actor: str, reason: str, **extra: Any
    ) -> None:
        owner = self.owner_of(agent)
        self.storage.log(
            {
                "kind": "lifecycle",
                "event": event,
                "agent": agent["id"],
                "agent_name": agent["userName"],
                "owner": ext(agent)["owner"]["value"],
                "owner_name": (owner.get("displayName") or owner["userName"]) if owner else None,
                "actor": actor,
                "reason": reason,
                "status": ext(agent).get("lifecycleStatus"),
                **extra,
            },
            self.clock.now(),
        )

    # Synchronisatie per subject ---------------------------------------------------------------

    def _desired_teams(self, user_id: str) -> set[Tuple]:
        return {
            Tuple(f"user:{user_id}", "member", f"team:{g['id']}")
            for g in self.storage.all("Group")
            if user_id in members_of(g)
        }

    async def _sync_teams_of(self, user_id: str) -> None:
        """Alle `team#lid`-tuples van deze gebruiker, ook op verwijderde of verlaten groepen."""
        desired = self._desired_teams(user_id) if self._is_human(user_id) else set()
        await self.fga.synchronize_subject(f"user:{user_id}", "team", desired)

    def _is_human(self, user_id: str) -> bool:
        user = self.storage.fetch("User", user_id)
        return user is not None and not is_agent(user)

    async def _sync_owner(self, agent: dict[str, Any]) -> None:
        owner = ext(agent)["owner"]["value"]
        desired = {Tuple(f"user:{owner}", "owner", f"agent:{agent['id']}")}
        await self.fga.synchronize(f"agent:{agent['id']}", "owner", desired)

    async def _sync_access(self, agent: dict[str, Any], *, as_active: bool = False) -> None:
        """Toegangsrelaties met deze agent als subject: alleen bij `actief`, anders leeg."""
        e = ext(agent)
        active = as_active or e.get("lifecycleStatus") == ACTIVE
        subject = f"agent:{agent['id']}"
        owner: set[Tuple] = set()
        tools: set[Tuple] = set()
        if active:
            owner = {Tuple(subject, "agent", f"user:{e['owner']['value']}", e["expiry_date"])}
            tools = {Tuple(subject, "allowed", f"tool:{t}") for t in e.get("permittedTools", [])}
        await self.fga.synchronize_subject(subject, "user", owner)
        await self.fga.synchronize_subject(subject, "tool", tools)

    async def _sync_logged(self, agents: list[dict[str, Any]], owners: set[str]) -> None:
        """Toegang van deze agents en teams van deze medewerkers synchroniseren; fouten gelogd.

        Een fout komt in het logboek per agent en, als er teams mee moesten, één keer voor de
        medewerkers: ook een medewerker zonder agents laat zo een spoor na.
        """
        try:
            for owner in owners:
                await self._sync_teams_of(owner)
            for agent in agents:
                await self._sync_access(agent)
        except FgaError as error:
            log.error("tuples niet gesynchroniseerd: %s", error)
            for agent in agents:
                self._log_lifecycle(agent, "tuples_not_synchronized", "registry", str(error))
            if owners:
                self.storage.log(
                    {
                        "kind": "lifecycle",
                        "event": "tuples_not_synchronized",
                        "caseworkers": sorted(owners),
                        "actor": "registry",
                        "reason": str(error),
                    },
                    self.clock.now(),
                )

    async def rebuild_everything(self) -> None:
        """Alle register-tuples uit de SCIM-records afleiden (controle, herstel na storeverlies)."""
        for user in self.storage.all("User"):
            if not is_agent(user):
                await self._sync_teams_of(user["id"])
        for agent in self.storage.agents():
            await self._sync_owner(agent)
            await self._sync_access(agent)
        await self._clean_orphaned_tuples_op()

    async def _clean_orphaned_tuples_op(self) -> None:
        """Verwijder register-tuples van een gebruiker of agent die niet meer bestaat.

        De herbouw hierboven loopt alleen over bestaande resources; een opruiming die na een
        `DELETE` mislukte, komt zo alsnog aan de beurt. Draait onder de proceslock van het
        register, dus geen SCIM-mutatie loopt ertussen.
        """
        # ponytail: één read van de hele store per controle; ruim genoeg voor een register met
        # duizenden tuples. Daarboven een duurzame verwijderopdracht (outbox) per DELETE.
        tuples = await self.fga.read_everything()
        existing = {u["id"] for u in self.storage.all("User")}
        orphaned = {t for t in tuples if (b := holder(t)) is not None and b not in existing}
        if orphaned:
            await self.fga.remove(orphaned)
            log.warning("%d verweesde tuples opgeruimd", len(orphaned))

    # Joiner -----------------------------------------------------------------------------------

    def register_item_creation(self, agent: dict[str, Any], actor: str) -> dict[str, Any]:
        """Joiner, in de transactie van de `POST`: status `review_required`.

        Een expliciete `active=false` is de noodstop vanaf het begin: de eigenaar kan zo'n agent
        niet activeren; eerst moet de beheerder hem inschakelen.
        """
        if parse_timestamp(ext(agent)["expiry_date"]) <= self.clock.now():
            raise ScimError(400, "vervaldatum moet in de toekomst liggen", "invalidValue")
        if agent["active"] is False:
            return self._save_status(agent, DEACTIVATED, EMERGENCY_STOP, actor)
        return self._save_status(agent, REVIEW, "awaiting_owner", actor)

    async def sync_after_creation(self, agent: dict[str, Any]) -> None:
        """Governance-relatie schrijven; een fout wordt gelogd en bij de controle hersteld."""
        try:
            await self._sync_owner(agent)
        except FgaError as error:
            self._log_lifecycle(agent, "tuples_not_synchronized", "registry", str(error))

    # Bevestiging ------------------------------------------------------------------------------

    def _verify_confirmation(
        self, agent: dict[str, Any], owner_id: str, purpose: str, version: str
    ) -> None:
        e = ext(agent)
        if e["owner"]["value"] != owner_id:
            raise ScimError(403, "alleen de eigenaar kan deze agent bevestigen")
        self.verify_owner(owner_id)
        eff = ext(self.effectief(agent))
        if eff["lifecycleStatus"] not in ENABLED:
            raise ScimError(
                409,
                f"agent is {eff['lifecycleStatus']} ({eff['status_reason']}); "
                "alleen de beheerder kan hem heractiveren",
            )
        if purpose != e["purpose"]:
            raise ScimError(409, "doel komt niet overeen met het huidige doel van de agent")
        if version != agent["meta"]["version"]:
            raise ScimError(409, "versie is verouderd; lees de agent opnieuw en bevestig dan")

    async def confirm(
        self, agent: dict[str, Any], owner_id: str, purpose: str, version: str
    ) -> dict[str, Any]:
        """Bevestiging door de eigenaar; activeert pas na geslaagde synchronisatie.

        Raises:
            ScimFout: 403 (niet de eigenaar), 409 (status, verval of versie), 503 (OpenFGA).
        """
        self._verify_confirmation(agent, owner_id, purpose, version)
        e = ext(agent)
        try:
            await self._sync_teams_of(owner_id)
            await self._sync_owner(agent)
            await self._sync_access(agent, as_active=True)
        except FgaError as error:
            self._log_lifecycle(agent, "tuples_not_synchronized", "owner", str(error))
            raise ScimError(
                503, f"relaties niet gesynchroniseerd, agent niet geactiveerd: {error}"
            ) from error
        now = self.clock.now()
        period = parse_duration(e.get("reviewPeriod", self.settings.default_review))
        return self._save_status(
            agent,
            ACTIVE,
            "confirmed_by_owner",
            "owner",
            evidence={"confirmedVersion": version, "configuration": self._configuration(e)},
            lastConfirmation=iso(now),
            confirmedVersion=version,
            nextReview=iso(now + period),
        )

    def _configuration(self, e: dict[str, Any]) -> dict[str, Any]:
        """Wat de eigenaar bevestigt, met de standaardtermijnen ingevuld; voor het logboek."""
        default = {
            "reviewPeriod": self.settings.default_review,
            "confirmation_window": self.settings.default_confirmation_window,
        }
        return {k: e.get(k, default.get(k)) for k in AGENT_CONFIGURATION}

    # Mover ------------------------------------------------------------------------------------

    def block_after_group_change(
        self, old: dict[str, Any] | None, new: dict[str, Any] | None
    ) -> tuple[set[str], list[dict[str, Any]]]:
        """Mover, in de transactie van de groepsmutatie.

        Returns:
            De eigenaren wier lidmaatschap feitelijk veranderde en hun agents waarvan de status
            veranderde: geblokkeerd door deze wijziging of door een al ingetreden tijdregel.
        """
        old_members = members_of(old) if old else set()
        new_members = members_of(new) if new else set()
        changed = old_members ^ new_members
        reason = "owner_changed_team"
        affected = []
        for current, status_changed in map(self._current, self._agents_of(changed)):
            status = ext(current).get("lifecycleStatus")
            if status == ACTIVE:
                affected.append(self._save_status(current, REVIEW, reason, "source"))
                continue
            if status == REVIEW:
                self._increase_version(current, reason, "source")
            if status_changed:
                affected.append(current)
        return changed, affected

    def _increase_version(self, agent: dict[str, Any], reason: str, actor: str) -> None:
        """Nieuwe recordversie zonder statuswissel: een eerder gelezen versie bevestigt niet meer.

        Voor een agent die al op bevestiging wacht; status en bevestigingsdeadline blijven staan.
        """
        e = ext(agent)
        e["status_reason"] = reason
        with self.storage.transaction():
            saved = self.storage.replace("User", agent["id"], agent, iso(self.clock.now()))
            self._log_lifecycle(saved, REVIEW, actor, reason, of=REVIEW)

    async def sync_after_group_change(
        self, owners: set[str], affected: list[dict[str, Any]]
    ) -> None:
        """Teamtuples van de gewijzigde leden en toegang van de geblokkeerde agents."""
        await self._sync_logged(affected, owners)

    # Leaver -----------------------------------------------------------------------------------

    def block_after_user_change(
        self, old: dict[str, Any], new: dict[str, Any] | None
    ) -> list[dict[str, Any]]:
        """Leaver, in de transactie van de gebruikersmutatie: agents van de eigenaar uit.

        Returns:
            De agents waarvan de status veranderde, ook door een al ingetreden tijdregel.
        """
        was_active = old.get("active", True)
        is_now_active = new is not None and new.get("active", True)
        if not was_active or is_now_active:
            return []
        affected = []
        for current, status_changed in map(self._current, self._agents_of({old["id"]})):
            if ext(current).get("lifecycleStatus") in ENABLED and not is_emergency_stop(current):
                affected.append(self._save_status(current, DEACTIVATED, "owner_departed", "source"))
            elif status_changed:
                affected.append(current)
        return affected

    async def sync_after_user_change(self, user_id: str, affected: list[dict[str, Any]]) -> None:
        """Teams van de gebruiker (leeg na verwijdering) en toegang van zijn agents."""
        await self._sync_logged(affected, {user_id})

    # Beheerderswijziging ----------------------------------------------------------------------

    def register_item_agent_change(
        self, old: dict[str, Any], new: dict[str, Any], actor: str, switch: bool | None
    ) -> dict[str, Any]:
        """Beheerderswijziging, in de transactie van de `PUT`/`PATCH`.

        Eigenaarswissel, configuratiewijziging, noodstop en heractivering; opgeslagen
        statusvelden blijven behouden (readOnly). `schakelaar` is de expliciete `active`-opdracht
        van de beheerder (None als hij `active` niet zet); hij wordt nooit afgeleid uit een
        verschil tussen opgeslagen en effectieve toestand.
        """
        old, _ = self._current(old)
        oe, ne = ext(old), ext(new)
        for key in STATUS_FIELDS:
            if key in oe:
                ne[key] = oe[key]
            else:
                ne.pop(key, None)
        new["active"] = old.get("active", True)
        new_owner = ne["owner"]["value"] != oe["owner"]["value"]
        if new_owner:
            self.verify_owner(ne["owner"]["value"])
        configuration = any(oe.get(k) != ne.get(k) for k in AGENT_CONFIGURATION)
        saved = self.storage.replace("User", old["id"], new, iso(self.clock.now()))
        saved = self._process_switch(saved, switch, actor)
        if is_emergency_stop(saved):
            return saved
        status = ext(saved).get("lifecycleStatus")
        if new_owner:
            return self._save_status(saved, REVIEW, "new_owner", actor)
        if configuration and status == ACTIVE:
            return self._save_status(saved, REVIEW, "configuration_changed", actor)
        if configuration and status == EXPIRED:
            return self._save_status(saved, REVIEW, "expiry_date_verlengd", actor)
        return saved

    async def sync_after_agent_change(self, agent: dict[str, Any]) -> None:
        """Governance-relatie (nieuwe eigenaar) en toegang van de agent."""
        try:
            await self._sync_owner(agent)
        except FgaError as error:
            self._log_lifecycle(agent, "tuples_not_synchronized", "registry", str(error))
            return
        await self._sync_logged([agent], set())

    def _process_switch(
        self, agent: dict[str, Any], switch: bool | None, actor: str
    ) -> dict[str, Any]:
        """Noodstop bij expliciet `active=false`, in elke status; heractivering bij `true`."""
        if switch is False and not is_emergency_stop(agent):
            return self._save_status(agent, DEACTIVATED, EMERGENCY_STOP, actor)
        enabled = ext(self.effectief(agent))["lifecycleStatus"] in ENABLED
        if switch is True and not enabled:
            try:
                self.verify_owner(ext(agent)["owner"]["value"])
            except ScimError as error:
                raise ScimError(409, f"heractiveren kan niet: {error.detail}") from error
            return self._save_status(agent, REVIEW, "heractiveerd_by_administrator", actor)
        return agent

    # Verwijderen ------------------------------------------------------------------------------

    def register_item_removal(self, agent: dict[str, Any], actor: str) -> None:
        """Log de verwijdering (in de transactie van de `DELETE`)."""
        self._log_lifecycle(agent, "removed", actor, "removed_by_administrator")

    async def sync_after_removal(self, agent: dict[str, Any]) -> None:
        """Alle tuples van de agent weg: toegang (per subject) en governance (per object)."""
        try:
            subject = f"agent:{agent['id']}"
            await self.fga.synchronize_subject(subject, "user", set())
            await self.fga.synchronize_subject(subject, "tool", set())
            await self.fga.remove_everything(subject)
        except FgaError as error:
            # De eerstvolgende controle ruimt ze alsnog op (`_ruim_verweesde_tuples_op`).
            log.error("tuples van verwijderde agent niet opgeruimd: %s", error)
            self._log_lifecycle(agent, "tuples_not_synchronized", "registry", str(error))

    # Controle en toelating --------------------------------------------------------------------

    def _current(self, agent: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """De agent met een al ingetreden tijdregel opgeslagen, vóór een gebeurtenis erop inwerkt.

        Zo bouwt een groepswijziging, leaver of beheerderswijziging voort op de effectieve status:
        een agent die al is verlopen of gedeactiveerd, komt niet terug in `review_required`,
        en de uitkomst hangt niet af van of de controle al heeft gedraaid.

        Returns:
            De opgeslagen agent en of zijn status hierdoor veranderde; dan moeten ook zijn
            toegangstuples mee.
        """
        saved, transition = self._create_persistent(agent, "registry")
        return saved, transition is not None

    def _create_persistent(
        self, agent: dict[str, Any], actor: str = "check"
    ) -> tuple[dict[str, Any], Transition | None]:
        eff = ext(self.effectief(agent))
        e = ext(agent)
        if (eff["lifecycleStatus"], eff["status_reason"]) == (
            e.get("lifecycleStatus"),
            e.get("status_reason"),
        ):
            return agent, None
        of = str(e.get("lifecycleStatus"))
        for key in ("lifecycleStatus", "status_reason", "statusSince"):
            e[key] = eff[key]
        if "confirmation_deadline" in eff:
            e["confirmation_deadline"] = eff["confirmation_deadline"]
        else:
            e.pop("confirmation_deadline", None)
        agent["active"] = eff["lifecycleStatus"] in ENABLED
        with self.storage.transaction():
            saved = self.storage.replace("User", agent["id"], agent, iso(self.clock.now()))
            self._log_lifecycle(
                saved,
                _event(eff["lifecycleStatus"]),
                actor,
                eff["status_reason"],
                of=of,
            )
        return saved, Transition(
            agent["id"],
            agent["userName"],
            of,
            eff["lifecycleStatus"],
            eff["status_reason"],
            eff["statusSince"],
        )

    def create_persistent(self) -> list[Transition]:
        """Maak de effectieve status van elke agent persistent en log elke overgang."""
        transitions = [self._create_persistent(agent)[1] for agent in self.storage.agents()]
        return [o for o in transitions if o is not None]

    async def check(self) -> list[Transition]:
        """Controle: statussen persistent maken, daarna alle tuples herbouwen."""
        transitions = self.create_persistent()
        await self.rebuild_everything()
        return transitions

    def verify_admission(self, record: dict[str, Any]) -> str | None:
        """Definitieve toelating onder het mutatieslot (ONTWERP §4.4 stap 5).

        Returns:
            None als de toelating standhoudt, anders de toelichting bij `state_changed`.
        """
        agent = self.storage.fetch("User", str(record.get("agent", "")))
        if agent is None or not is_agent(agent):
            return "agent bestaat niet meer"
        if agent["meta"]["version"] != record.get("record_version"):
            return "recordversie verouderd"
        if ext(self.effectief(agent))["lifecycleStatus"] != ACTIVE:
            return "agent is niet meer actief"
        return None

    async def relationship_check(
        self, agent: dict[str, Any], relationship: str, case_id: str
    ) -> bool:
        """Vraag OpenFGA rechtstreeks, met de registertijd als `current_timestamp`."""
        return await self.fga.check(
            f"agent:{agent['id']}",
            relationship,
            f"case:{case_id}",
            {"current_timestamp": iso(self.clock.now())},
        )
