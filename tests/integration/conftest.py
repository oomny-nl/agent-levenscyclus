"""Gedeelde hulpmiddelen voor de integratietests tegen de echte keten (OpenFGA, register, poort).

De tests draaien in de container `tests` (netwerken `intern` en `front`, geheimen alleen-lezen) met
`make integratie`. Elke test maakt eigen medewerkers en agents met een unieke naam; de teams
`werk-en-inkomen` en `zorg` worden gedeeld, omdat de dossiers van de poort aan die teamnamen
hangen. De registerklok gaat in sommige tests vooruit; tijden worden daarom altijd vanaf de
actuele registertijd berekend.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import httpx2
import pytest

from lifecycle.admin import Admin, AdminError, Scim, agent_resource, read_token
from lifecycle.agent.connection import Denial
from lifecycle.assertion import KeyPair
from lifecycle.clock import iso, parse_timestamp
from lifecycle.config import Settings
from lifecycle.gateway.case_data import TEAM_CARE, TEAM_INCOME
from lifecycle.registry.scim import URN_AGENT

CONFIG_VALUE = Settings.from_environment()
ACCEPT = "application/json, text/event-stream"


@dataclass(frozen=True)
class TrialAgent:
    """Een in de test geprovisioneerde agent met zijn sleutelpaar."""

    id: str
    name: str
    owner: str
    pair: KeyPair


@dataclass(frozen=True)
class Reply:
    """Uitkomst van een rauwe `tools/call` op de poort."""

    status: int
    code: str | None
    text: str


def unique(prefix: str) -> str:
    """Unieke `userName`, zodat tests elkaar en de demo niet raken."""
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


@dataclass
class Chain:
    """Clients voor alle rollen, zoals de demoregie ze ook heeft."""

    source: Scim
    administrator: Scim
    admin: Admin
    administrator_token: str
    teams: dict[str, str]

    # Tijd en tokens ---------------------------------------------------------------------------

    def registry_time(self) -> datetime:
        """De registerklok (met demo-offset)."""
        return parse_timestamp(self.admin.overview()["timestamp"])

    def clock(self, forward: str) -> None:
        """Zet de registerklok vooruit (`DEMO_CLOCK=1` in de compose-keten)."""
        self.admin.clock(forward)

    @staticmethod
    def owner_token(owner_id: str) -> str:
        """Eigenaarstoken uit de geheimenmap, aangemaakt door het register."""
        return read_token(CONFIG_VALUE.lab_secrets_dir / "owners" / f"{owner_id}.token")

    # Mensen en teams --------------------------------------------------------------------------

    def human(self, team: str | None = TEAM_INCOME) -> str:
        """Maak een medewerker aan (optioneel lid van een team); geeft de SCIM-id."""
        name = unique("mw")
        user = self.source.create("Users", {"userName": name, "displayName": name.capitalize()})
        if team is not None:
            self.append_item(team, user["id"])
        return str(user["id"])

    def append_item(self, team: str, user_id: str) -> None:
        """Maak een medewerker lid van een team (PATCH add)."""
        self.source.patch(
            "Groups",
            self.teams[team],
            [{"op": "add", "path": "members", "value": [{"value": user_id}]}],
        )

    def move(self, user_id: str, of: str, to: str) -> None:
        """Mover: verwijder uit het ene team en voeg toe aan het andere."""
        self.source.patch(
            "Groups",
            self.teams[of],
            [{"op": "remove", "path": f'members[value eq "{user_id}"]'}],
        )
        self.append_item(to, user_id)

    def departure(self, user_id: str) -> None:
        """Leaver: de bron zet de medewerker op `active=false`."""
        self.source.patch("Users", user_id, [{"op": "replace", "path": "active", "value": False}])

    # Agents -----------------------------------------------------------------------------------

    def agent(
        self,
        owner_id: str,
        tools: tuple[str, ...] = ("read_case", "add_note"),
        expiry_days: float = 365,
        **extra: Any,
    ) -> TrialAgent:
        """De beheerder provisioneert een agent; het sleutelpaar ontstaat hier."""
        pair = KeyPair.new()
        name = unique("agent")
        expiry_date = iso(self.registry_time() + timedelta(days=expiry_days))
        body = agent_resource(
            name,
            owner_id,
            pair.public_jwk(),
            {
                "purpose": f"integratietest {name}",
                "expiry_date": expiry_date,
                "risk_class": "low",
                "permittedTools": list(tools),
                **extra,
            },
        )
        user = self.administrator.create("Users", body)
        return TrialAgent(str(user["id"]), name, owner_id, pair)

    def record(self, agent: TrialAgent) -> dict[str, Any]:
        """Het SCIM-record met effectieve status (beheerderstoken)."""
        return self.administrator.fetch("Users", agent.id)

    def ext(self, agent: TrialAgent) -> dict[str, Any]:
        """De agentextensie van het actuele record."""
        return dict(self.record(agent)[URN_AGENT])

    def confirm(self, agent: TrialAgent, owner_id: str | None = None) -> dict[str, Any]:
        """De eigenaar (of een andere eigenaar) bevestigt doel en huidige versie."""
        record = self.record(agent)
        return self.admin.confirm(
            agent.id,
            self.owner_token(owner_id or agent.owner),
            record[URN_AGENT]["purpose"],
            record["meta"]["version"],
        )

    def active_agent(self, team: str = TEAM_INCOME, **extra: Any) -> TrialAgent:
        """Medewerker in een team met een bevestigde agent."""
        agent = self.agent(self.human(team), **extra)
        self.confirm(agent)
        return agent

    # Poort ------------------------------------------------------------------------------------

    def toolcall(
        self,
        agent: TrialAgent,
        tool: str,
        case_id: str,
        *,
        assertion: str | None = None,
    ) -> Reply:
        """Rauwe MCP `tools/call` (stateless streamable HTTP) met een verse of gegeven assertie."""
        arguments = {"case_id": case_id}
        if tool == "add_note":
            arguments["text"] = f"integratietest {uuid.uuid4().hex[:6]}"
        token = assertion or agent.pair.assertion(agent.id, CONFIG_VALUE.gateway_url)
        return raw(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            },
            f"Bearer {token}",
        )

    def notes(self, case_id: str) -> list[dict[str, Any]]:
        """Notities in de vakapplicatie (beheerderstoken op de poort)."""
        base = CONFIG_VALUE.gateway_url.rsplit("/", 1)[0]
        reply = httpx2.get(
            f"{base}/cases/{case_id}/notes",
            headers={"Authorization": f"Bearer {self.administrator_token}"},
            timeout=30,
        )
        reply.raise_for_status()
        return list(reply.json()["notes"])

    def tool_records(self, agent: TrialAgent) -> list[dict[str, Any]]:
        """Toolcall-records van deze agent in het logboek."""
        return [
            r
            for r in self.admin.audit_log()
            if r["kind"] == "toolcall" and r.get("agent") == agent.id
        ]


def raw(message: dict[str, Any] | bytes, authorization: str | None) -> Reply:
    """POST naar de poort; leest de weigeringscode uit `WWW-Authenticate`."""
    headers = {"Accept": ACCEPT, "Content-Type": "application/json"}
    if authorization is not None:
        headers["Authorization"] = authorization
    if isinstance(message, bytes):
        reply = httpx2.post(CONFIG_VALUE.gateway_url, content=message, headers=headers, timeout=30)
    else:
        reply = httpx2.post(CONFIG_VALUE.gateway_url, json=message, headers=headers, timeout=30)
    code = Denial.out_reply(reply).code if reply.status_code >= 400 else None
    return Reply(reply.status_code, code, reply.text)


def _care_team(source: Scim, name: str) -> str:
    found = source.search("Groups", f'displayName eq "{name}"')
    if found:
        return str(found[0]["id"])
    return str(source.create("Groups", {"displayName": name, "members": []})["id"])


@pytest.fixture(scope="session")
def chain() -> Chain:
    """De keten met de teams van de dossiers; maakt de teams aan als ze nog niet bestaan."""
    administrator = read_token(CONFIG_VALUE.lab_secrets_dir / "administrator.token")
    source = Scim(CONFIG_VALUE.scim_url, read_token(CONFIG_VALUE.lab_secrets_dir / "source.token"))
    try:
        teams = {t: _care_team(source, t) for t in (TEAM_INCOME, TEAM_CARE)}
    except AdminError as error:
        pytest.fail(f"register niet bereikbaar of weigert de bron: {error}")
    return Chain(
        source,
        Scim(CONFIG_VALUE.scim_url, administrator),
        Admin(CONFIG_VALUE.registry_url, administrator),
        administrator,
        teams,
    )
