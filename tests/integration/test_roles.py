"""Rolscheiding tussen bron, beheerder, eigenaar en agent (NHI5, NHI10, ASI07, ASI09)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from lifecycle.admin import AdminError, Scim
from lifecycle.registry.scim import URN_AGENT
from tests.integration.conftest import CONFIG_VALUE, Chain, unique

pytestmark = pytest.mark.integration


def _status(action: Callable[[], Any]) -> int:
    """HTTP-status van een geweigerde registeractie; de actie moet falen."""
    with pytest.raises(AdminError) as error:
        action()
    return error.value.status


def _scim_records(chain: Chain, name: str) -> list[dict[str, Any]]:
    return [
        r
        for r in chain.admin.audit_log()
        if r["kind"] == "scim" and r.get("resource") == f"User {name}"
    ]


def test_agent_has_no_scim_rights(chain: Chain) -> None:
    agent = chain.active_agent()
    assertion = agent.pair.assertion(agent.id, CONFIG_VALUE.gateway_url)
    as_agent = Scim(CONFIG_VALUE.scim_url, assertion)
    extend = [
        {"op": "replace", "path": f"{URN_AGENT}:expiry_date", "value": "2099-01-01T00:00:00Z"}
    ]
    assert _status(lambda: as_agent.patch("Users", agent.id, extend)) == 401
    assert _status(lambda: as_agent.fetch("Users", agent.id)) == 401
    # Ook een assertie voor het register zelf geeft geen rechten: het register kent geen agents.
    own_aud = agent.pair.assertion(agent.id, CONFIG_VALUE.registry_url)
    assert _status(lambda: Scim(CONFIG_VALUE.scim_url, own_aud).all("Users")) == 401


def test_source_can_no_agent_create(chain: Chain) -> None:
    owner = chain.human()
    agent = chain.agent(owner)
    name = unique("agent")
    body = {**chain.record(agent), "userName": name}
    body.pop("id")
    assert _status(lambda: chain.source.create("Users", body)) == 403
    assert [r["outcome"] for r in _scim_records(chain, name)] == ["denied_rolscheiding"]
    emergency_stop = [{"op": "replace", "path": "active", "value": False}]
    assert _status(lambda: chain.source.patch("Users", agent.id, emergency_stop)) == 403
    assert _scim_records(chain, agent.name)[-1]["outcome"] == "denied_rolscheiding"
    assert chain.ext(agent)["lifecycleStatus"] == "review_required"


def test_administrator_can_not_confirm(chain: Chain) -> None:
    agent = chain.agent(chain.human())
    record = chain.record(agent)
    purpose, version = record[URN_AGENT]["purpose"], record["meta"]["version"]
    assert (
        _status(lambda: chain.admin.confirm(agent.id, chain.administrator_token, purpose, version))
        == 403
    )
    assert chain.ext(agent)["lifecycleStatus"] == "review_required"


def test_role_change_via_usertype_denied(chain: Chain) -> None:
    human = chain.human()
    agent = chain.agent(chain.human())
    # Een volledig geldig agentrecord onder de id van de medewerker: alleen de rolwissel faalt.
    name_human = chain.source.fetch("Users", human)["userName"]
    as_agent = {**chain.record(agent), "userName": name_human}
    as_agent.pop("id")
    assert _status(lambda: chain.source.replace("Users", human, as_agent)) == 400
    as_human = {"userName": agent.name, "userType": "caseworker"}
    assert _status(lambda: chain.administrator.replace("Users", agent.id, as_human)) == 400
    assert _scim_records(chain, name_human)[-1]["outcome"] == "denied_role_change"
    assert _scim_records(chain, agent.name)[-1]["outcome"] == "denied_role_change"
    assert chain.ext(agent)["lifecycleStatus"] == "review_required"


def test_owner_must_human_are(chain: Chain) -> None:
    other = chain.active_agent()
    with pytest.raises(AdminError) as error:
        chain.agent(other.id)
    assert error.value.status == 400
    assert "human" in error.value.detail


def test_confirmation_only_by_owner(chain: Chain) -> None:
    agent = chain.agent(chain.human())
    colleague = chain.human()
    assert _status(lambda: chain.confirm(agent, colleague)) == 403
    denial = [
        r
        for r in chain.admin.audit_log()
        if r["kind"] == "scim" and r.get("operation") == "confirmation"
    ][-1]
    assert (denial["actor"], denial["outcome"]) == ("owner", "denied_not_owner")
    assert denial["resource"] == f"User {agent.name}"
    assert chain.ext(agent)["lifecycleStatus"] == "review_required"


def test_confirmation_records_purpose_fixed(chain: Chain) -> None:
    agent = chain.agent(chain.human())
    record = chain.record(agent)
    version = record["meta"]["version"]
    token = chain.owner_token(agent.owner)
    assert _status(lambda: chain.admin.confirm(agent.id, token, "alles mag", version)) == 409
    confirmed = chain.admin.confirm(agent.id, token, record[URN_AGENT]["purpose"], version)
    e = confirmed[URN_AGENT]
    assert e["lifecycleStatus"] == "active"
    assert (e["purpose"], e["confirmedVersion"]) == (record[URN_AGENT]["purpose"], version)
    assert e["lastConfirmation"]


def test_confirmation_stale_version(chain: Chain) -> None:
    agent = chain.agent(chain.human())
    old = chain.record(agent)
    chain.administrator.patch(
        "Users",
        agent.id,
        [{"op": "replace", "path": f"{URN_AGENT}:risk_class", "value": "middle"}],
    )
    token = chain.owner_token(agent.owner)
    purpose, version = old[URN_AGENT]["purpose"], old["meta"]["version"]
    assert chain.record(agent)["meta"]["version"] != version
    assert _status(lambda: chain.admin.confirm(agent.id, token, purpose, version)) == 409
    assert chain.ext(agent)["lifecycleStatus"] == "review_required"


def test_owner_token_bound_to_id(chain: Chain) -> None:
    first = chain.human(team=None)
    name = chain.source.fetch("Users", first)["userName"]
    old_token = chain.owner_token(first)
    chain.source.remove("Users", first)
    second = str(chain.source.create("Users", {"userName": name, "displayName": name})["id"])
    assert second != first
    agent = chain.agent(second)
    record = chain.record(agent)
    purpose, version = record[URN_AGENT]["purpose"], record["meta"]["version"]
    assert _status(lambda: chain.admin.confirm(agent.id, old_token, purpose, version)) == 401
    chain.confirm(agent)
    assert chain.ext(agent)["lifecycleStatus"] == "active"
