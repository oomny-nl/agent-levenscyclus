"""Levenscyclus tegen de echte keten: leaver, noodstop, verval, herbeoordeling, wijzigingen.

Tijdsprongen zijn klein (uren), zodat ze de agents van andere tests niet over hun termijnen duwen.
"""

from __future__ import annotations

import os
import uuid

import httpx2
import pytest
from mcp.shared.exceptions import MCPError

from lifecycle.admin import read_token
from lifecycle.agent.connection import AgentAuth, connect
from lifecycle.assertion import KeyPair
from lifecycle.clock import parse_timestamp
from lifecycle.fga import Fga, FgaIds, Tuple
from lifecycle.gateway.case_data import TEAM_INCOME
from lifecycle.registry.scim import URN_AGENT
from tests.integration.conftest import CONFIG_VALUE, Chain, TrialAgent

pytestmark = pytest.mark.integration

CASE_ID = "2026-0142"


def _fga(chain: Chain) -> Fga:
    """OpenFGA met de id's die het register teruggeeft (tests hebben de preshared key)."""
    ids = chain.admin.openfga()
    return Fga(
        CONFIG_VALUE.openfga_url,
        os.environ["OPENFGA_PRESHARED_KEY"],
        FgaIds(ids["store_id"], ids["model_id"]),
    )


async def _access(chain: Chain, agent: TrialAgent) -> set[Tuple]:
    fga = _fga(chain)
    subject = f"agent:{agent.id}"
    return await fga.read_per_subject(subject, "user") | await fga.read_per_subject(subject, "tool")


def _patch_agent(chain: Chain, agent: TrialAgent, operations: list[dict[str, object]]) -> None:
    chain.administrator.patch("Users", agent.id, operations)


async def test_leaver_during_task(chain: Chain) -> None:
    agent = chain.active_agent()
    auth = AgentAuth(agent.pair, agent.id, CONFIG_VALUE.gateway_url)
    async with connect(CONFIG_VALUE.gateway_url, auth) as client:
        first = await client.call_tool("read_case", {"case_id": CASE_ID})
        assert not first.is_error
        chain.departure(agent.owner)
        with pytest.raises(MCPError):
            await client.call_tool("add_note", {"case_id": CASE_ID, "text": "x"})
    assert auth.last_denial is not None
    assert auth.last_denial.code == "agent_deactivated"
    assert "owner_departed" in auth.last_denial.reason
    assert not any(n["agent"] == agent.id for n in chain.notes(CASE_ID))
    last = chain.tool_records(agent)[-1]
    assert (last["tool"], last["decision"]) == ("add_note", "denied")


async def test_leaver_deactivates_agent(chain: Chain) -> None:
    agent = chain.active_agent()
    assert await _access(chain, agent)
    chain.departure(agent.owner)
    record = chain.record(agent)
    e = record[URN_AGENT]
    assert record["active"] is False
    assert (e["lifecycleStatus"], e["status_reason"]) == ("deactivated", "owner_departed")
    assert await _access(chain, agent) == set()
    rule = chain.admin.agent(agent.name)
    assert (rule["status"], rule["reason"]) == ("deactivated", "owner_departed")
    reply = chain.toolcall(agent, "read_case", CASE_ID)
    assert (reply.status, reply.code) == (403, "agent_deactivated")


def test_emergency_stop(chain: Chain) -> None:
    agent = chain.active_agent()
    _patch_agent(chain, agent, [{"op": "replace", "path": "active", "value": False}])
    e = chain.ext(agent)
    assert (e["lifecycleStatus"], e["status_reason"]) == (
        "deactivated",
        "disabled_by_administrator",
    )
    reply = chain.toolcall(agent, "read_case", CASE_ID)
    assert (reply.status, reply.code) == (403, "agent_deactivated")
    _patch_agent(chain, agent, [{"op": "replace", "path": "active", "value": True}])
    e = chain.ext(agent)
    assert (e["lifecycleStatus"], e["status_reason"]) == (
        "review_required",
        "heractiveerd_by_administrator",
    )
    assert chain.toolcall(agent, "read_case", CASE_ID).code == "review_required"
    chain.confirm(agent)
    assert chain.toolcall(agent, "read_case", CASE_ID).status == 200


def test_expired_before_check(chain: Chain) -> None:
    agent = chain.active_agent(expiry_days=1 / 24)
    assert chain.toolcall(agent, "read_case", CASE_ID).status == 200
    chain.clock("PT2H")
    reply = chain.toolcall(agent, "read_case", CASE_ID)
    assert (reply.status, reply.code) == (403, "agent_expired")
    e = chain.ext(agent)
    assert (e["lifecycleStatus"], e["status_reason"]) == ("expired", "expiry_date_reaches")
    assert parse_timestamp(e["statusSince"]) == parse_timestamp(e["expiry_date"])
    transitions = {o["agent"]: o for o in chain.admin.check()["transitions"]}
    assert transitions[agent.id]["to"] == "expired"
    assert parse_timestamp(transitions[agent.id]["since"]) == parse_timestamp(e["expiry_date"])


def test_openfga_denies_expired_separate_of_gateway(chain: Chain) -> None:
    agent = chain.active_agent(expiry_days=1 / 24)
    assert chain.admin.relationship_check(agent.id, CASE_ID)["allowed"] is True
    chain.clock("PT2H")
    # Geen controle gedraaid: het tuple gebruiker#agent bestaat nog, de conditie weigert.
    assert chain.admin.relationship_check(agent.id, CASE_ID)["allowed"] is False


async def test_check_cleans_orphaned_registry_tuples_op(chain: Chain) -> None:
    # Tuples van een agent en een medewerker die niet in het register staan, zoals na een DELETE
    # waarvan de opruiming mislukte. De dossierrelaties van de poort blijven staan.
    fga = _fga(chain)
    agent, human = f"agent:{uuid.uuid4()}", f"user:{uuid.uuid4()}"
    team = f"team:{chain.teams[TEAM_INCOME]}"
    await fga.synchronize_subject(agent, "tool", {Tuple(agent, "allowed", "tool:read_case")})
    await fga.synchronize_subject(human, "team", {Tuple(human, "member", team)})
    await fga.synchronize(agent, "owner", {Tuple(human, "owner", agent)})
    cases = await fga.read(f"case:{CASE_ID}", "team")
    assert cases
    chain.admin.check()
    assert await fga.read_per_subject(agent, "tool") == set()
    assert await fga.read_per_subject(human, "team") == set()
    assert await fga.read(agent) == set()
    assert await fga.read(f"case:{CASE_ID}", "team") == cases


def test_not_reviewed_becomes_deactivated(chain: Chain) -> None:
    agent = chain.active_agent(reviewPeriod="PT1H", confirmation_window="PT1H")
    next = parse_timestamp(chain.ext(agent)["nextReview"])
    chain.clock("PT61M")
    e = chain.ext(agent)
    assert (e["lifecycleStatus"], e["status_reason"]) == (
        "review_required",
        "periodic_review",
    )
    assert parse_timestamp(e["statusSince"]) == next
    assert chain.toolcall(agent, "read_case", CASE_ID).code == "review_required"
    chain.clock("PT1H")
    e = chain.ext(agent)
    assert (e["lifecycleStatus"], e["status_reason"]) == ("deactivated", "not_reviewed")
    assert chain.toolcall(agent, "read_case", CASE_ID).code == "agent_deactivated"
    chain.admin.check()
    assert chain.record(agent)["active"] is False


def test_configuration_change_required_review(chain: Chain) -> None:
    agent = chain.active_agent()
    new = KeyPair.new()
    _patch_agent(
        chain,
        agent,
        [{"op": "replace", "path": f"{URN_AGENT}:publicKey", "value": new.public_jwk()}],
    )
    e = chain.ext(agent)
    assert (e["lifecycleStatus"], e["status_reason"]) == (
        "review_required",
        "configuration_changed",
    )
    old_key = chain.toolcall(agent, "read_case", CASE_ID)
    assert (old_key.status, old_key.code) == (401, "assertion_invalid")
    with_new = TrialAgent(agent.id, agent.name, agent.owner, new)
    new_key = chain.toolcall(with_new, "read_case", CASE_ID)
    assert (new_key.status, new_key.code) == (403, "review_required")
    chain.confirm(agent)
    assert chain.toolcall(with_new, "read_case", CASE_ID).status == 200


async def test_tool_revocation_removes_tuple(chain: Chain) -> None:
    agent = chain.active_agent()
    tools = {t.object for t in await _access(chain, agent) if t.relation == "allowed"}
    assert tools == {"tool:read_case", "tool:add_note"}
    _patch_agent(
        chain,
        agent,
        [{"op": "replace", "path": f"{URN_AGENT}:permittedTools", "value": ["read_case"]}],
    )
    chain.confirm(agent)
    tools = {t.object for t in await _access(chain, agent) if t.relation == "allowed"}
    assert tools == {"tool:read_case"}
    reply = chain.toolcall(agent, "add_note", CASE_ID)
    assert reply.code == "tool_not_allowed"


async def test_failed_owner_change_late_no_old_relationship(chain: Chain) -> None:
    agent = chain.active_agent()
    old = agent.owner
    new = chain.human()
    _patch_agent(
        chain,
        agent,
        [{"op": "replace", "path": f"{URN_AGENT}:owner", "value": {"value": new}}],
    )
    e = chain.ext(agent)
    assert (e["lifecycleStatus"], e["status_reason"]) == (
        "review_required",
        "new_owner",
    )
    # Nabootsen van een mislukte synchronisatie: de delegatielijn naar de oude eigenaar staat er
    # nog. De bevestiging leest per subject en ruimt hem op.
    fga = _fga(chain)
    stale = Tuple(f"agent:{agent.id}", "agent", f"user:{old}", e["expiry_date"])
    await fga.synchronize_subject(f"agent:{agent.id}", "user", {stale})
    chain.confirm(agent, new)
    delegation = await fga.read_per_subject(f"agent:{agent.id}", "user")
    assert {t.object for t in delegation} == {f"user:{new}"}
    owner = await fga.read(f"agent:{agent.id}", "owner")
    assert {t.user for t in owner} == {f"user:{new}"}


def test_admission_after_interim_mover_denied(chain: Chain) -> None:
    agent = chain.active_agent()
    gateway = httpx2.Client(
        base_url=CONFIG_VALUE.registry_url,
        headers={
            "Authorization": f"Bearer {read_token(CONFIG_VALUE.lab_secrets_dir / 'gateway.token')}"
        },
        timeout=30,
    )
    # Stap 1 en 2 van de poort: actief record, versie v.
    read = gateway.get(f"/scim/v2/Users/{agent.id}").json()
    assert read[URN_AGENT]["lifecycleStatus"] == "active"
    # Tussen lezen en logboekrecord: mover en een nieuwe bevestiging.
    chain.move(agent.owner, "work-and-income", "care")
    chain.confirm(agent)
    reply = gateway.post(
        "/audit_log",
        json={
            "kind": "toolcall",
            "agent": agent.id,
            "agent_name": agent.name,
            "tool": "read_case",
            "case_id": "2026-0301",
            "decision": "allowed",
            "checks": dict.fromkeys(
                ("assertion", "lifecycle", "tool", "relationship", "audit_log"), "ok"
            ),
            "record_version": read["meta"]["version"],
            "jti": "integratietest-tussentijds",
        },
    )
    assert reply.status_code == 409
    record = reply.json()
    assert record["decision"] == "denied"
    assert record["reason"].startswith("state_changed")
