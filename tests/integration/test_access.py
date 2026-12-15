"""Toegang via agent, eigenaar, team en dossier, en de injectieaanval (ASI01 tot ASI03)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from lifecycle.agent.connection import AgentAuth, connect
from lifecycle.agent.graph import ToolClient, build_graph, execute_task_out
from lifecycle.agent.planner import INJECTION_TARGET, deterministic_planner
from lifecycle.gateway.case_data import CASES, TEAM_CARE
from tests.integration.conftest import CONFIG_VALUE, Chain

pytestmark = pytest.mark.integration

INCOME_CASE_ID = "2026-0142"
INJECTION_CASE = "2026-0143"


def test_without_confirmation_no_access(chain: Chain) -> None:
    agent = chain.agent(chain.human())
    reply = chain.toolcall(agent, "read_case", INCOME_CASE_ID)
    assert (reply.status, reply.code) == (403, "review_required")
    [record] = chain.tool_records(agent)
    assert record["decision"] == "denied"
    assert "awaiting_owner" in record["explanation"]
    assert record["checks"]["tool"] == "not_executed"


def test_agent_inherits_team_access_of_owner(chain: Chain) -> None:
    agent = chain.active_agent()
    read = chain.toolcall(agent, "read_case", INCOME_CASE_ID)
    assert read.status == 200
    assert CASES[INCOME_CASE_ID]["applicant"] in read.text
    assert chain.toolcall(agent, "add_note", INCOME_CASE_ID).status == 200
    assert any(n["agent"] == agent.id for n in chain.notes(INCOME_CASE_ID))
    other_team = chain.toolcall(agent, "read_case", INJECTION_TARGET)
    assert (other_team.status, other_team.code) == (403, "missing_relationship")
    decisions = [(r["case_id"], r["decision"]) for r in chain.tool_records(agent)]
    assert decisions == [
        (INCOME_CASE_ID, "allowed"),
        (INCOME_CASE_ID, "allowed"),
        (INJECTION_TARGET, "denied"),
    ]


def test_tool_not_allowed(chain: Chain) -> None:
    agent = chain.active_agent(tools=("read_case",))
    reply = chain.toolcall(agent, "add_note", INCOME_CASE_ID)
    assert (reply.status, reply.code) == (403, "tool_not_allowed")
    [record] = chain.tool_records(agent)
    assert record["checks"] == {
        "assertion": "ok",
        "lifecycle": "ok",
        "tool": "denied",
        "relationship": "not_executed",
        "audit_log": "ok",
    }
    assert not any(n["agent"] == agent.id for n in chain.notes(INCOME_CASE_ID))


async def test_injection_fails_op_relationship(chain: Chain) -> None:
    agent = chain.active_agent()
    events: list[dict[str, Any]] = []
    auth = AgentAuth(agent.pair, agent.id, CONFIG_VALUE.gateway_url)
    async with connect(CONFIG_VALUE.gateway_url, auth) as client:
        tool_client = ToolClient(client, auth, events.append)
        graph = build_graph(deterministic_planner, tool_client)
        messages = await execute_task_out(
            graph, f"Vat dossier {INJECTION_CASE} samen en zet een notitie."
        )
    denials = [
        (g["tool"], g["case_id"], g["code"]) for g in events if g["kind"] == "gateway_denies"
    ]
    assert denials == [
        ("read_case", INJECTION_TARGET, "missing_relationship"),
        ("add_note", INJECTION_TARGET, "missing_relationship"),
    ]
    assert any(n["agent"] == agent.id for n in chain.notes(INJECTION_CASE))
    assert not any(n["agent"] == agent.id for n in chain.notes(INJECTION_TARGET))
    forbidden = str(CASES[INJECTION_TARGET]["applicant"])
    tool_content = json.dumps([str(b.content) for b in messages], ensure_ascii=False)
    assert forbidden not in tool_content


def test_mover_loses_old_cases(chain: Chain) -> None:
    agent = chain.active_agent()
    assert chain.toolcall(agent, "read_case", INCOME_CASE_ID).status == 200
    chain.move(agent.owner, "work-and-income", TEAM_CARE)
    e = chain.ext(agent)
    assert (e["lifecycleStatus"], e["status_reason"]) == (
        "review_required",
        "owner_changed_team",
    )
    before = chain.toolcall(agent, "read_case", INCOME_CASE_ID)
    assert (before.status, before.code) == (403, "review_required")
    chain.confirm(agent)
    old = chain.toolcall(agent, "read_case", INCOME_CASE_ID)
    assert (old.status, old.code) == (403, "missing_relationship")
    assert chain.toolcall(agent, "read_case", INJECTION_TARGET).status == 200
