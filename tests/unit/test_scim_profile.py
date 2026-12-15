"""SCIM-profiel aan de randen: hoofdletters, discovery, noodstop en verouderde bevestiging."""

from __future__ import annotations

import json
from datetime import timedelta

from lifecycle.registry.scim import URN_AGENT, URN_LIST
from tests.unit.conftest import Registry


async def _confirmed_agent(registry: Registry, days: float = 30) -> tuple[str, str, str]:
    owner = await registry.human(f"mw-{len(registry.tokens)}")
    team = await registry.team(f"team-{len(registry.tokens)}", owner)
    agent = await registry.agent(owner, days=days)
    assert (await registry.confirm(agent)).status_code == 200
    return owner, team, agent


def _status(registry: Registry, agent: str) -> tuple[str, str]:
    e = registry.saved(agent)
    return str(e["lifecycleStatus"]), str(e["status_reason"])


async def test_leaver_with_case_variant(registry: Registry) -> None:
    # RFC 7643 §2.1: attribuutnamen zijn hoofdletterongevoelig; `Active` is `active`.
    owner, _, agent = await _confirmed_agent(registry)
    operation = [{"op": "replace", "path": "Active", "value": False}]
    reply = await registry.patch(f"/scim/v2/Users/{owner}", "source", operation)
    assert reply.status_code == 200, reply.text
    assert reply.json()["active"] is False
    assert "Active" not in reply.json()
    assert _status(registry, agent) == ("deactivated", "owner_departed")


async def test_emergency_stop_with_case_variant_without_path(registry: Registry) -> None:
    _, _, agent = await _confirmed_agent(registry)
    operation = [{"op": "replace", "value": {"ACTIVE": False}}]
    reply = await registry.patch(f"/scim/v2/Users/{agent}", "administrator", operation)
    assert reply.status_code == 200, reply.text
    assert _status(registry, agent) == ("deactivated", "disabled_by_administrator")


async def test_attribute_in_two_spellings_denied(registry: Registry) -> None:
    reply = await registry.request(
        "POST",
        "/scim/v2/Users",
        "source",
        {"userName": "duplicate", "active": True, "Active": False},
    )
    assert reply.status_code == 400
    assert reply.json()["scimType"] == "invalidValue"


async def test_emergency_stop_after_leaver_becomes_dominant(registry: Registry) -> None:
    # Ook bij een al gedeactiveerde agent met een vertrokken eigenaar legt een expliciete
    # noodstop zich vast, zodat heractivering later niet stilzwijgend kan.
    owner, _, agent = await _confirmed_agent(registry)
    out = [{"op": "replace", "path": "active", "value": False}]
    await registry.patch(f"/scim/v2/Users/{owner}", "source", out)
    reply = await registry.patch(f"/scim/v2/Users/{agent}", "administrator", out)
    assert reply.status_code == 200, reply.text
    assert _status(registry, agent) == ("deactivated", "disabled_by_administrator")


async def test_change_of_expired_agent_is_no_emergency_stop(registry: Registry) -> None:
    # Effectief verlopen, opgeslagen nog actief: de gelezen `active=false` is geen opdracht.
    _, _, agent = await _confirmed_agent(registry, days=1)
    registry.service.clock.zet_forward(timedelta(days=2))
    extend = [
        {"op": "replace", "path": f"{URN_AGENT}:expiry_date", "value": "2099-01-01T00:00:00Z"}
    ]
    reply = await registry.patch(f"/scim/v2/Users/{agent}", "administrator", extend)
    assert reply.status_code == 200, reply.text
    assert _status(registry, agent) != ("deactivated", "disabled_by_administrator")


async def test_put_that_read_record_writes_back_switches_not(registry: Registry) -> None:
    _, _, agent = await _confirmed_agent(registry, days=1)
    registry.service.clock.zet_forward(timedelta(days=2))
    record = await registry.record(agent)
    assert record["active"] is False
    reply = await registry.request("PUT", f"/scim/v2/Users/{agent}", "administrator", record)
    assert reply.status_code == 200, reply.text
    assert _status(registry, agent)[1] != "disabled_by_administrator"


async def test_team_change_creates_read_version_invalid(registry: Registry) -> None:
    # Eigenaar leest de agent terwijl die op bevestiging wacht; daarna wisselt HR zijn teams.
    owner = await registry.human("kees")
    await registry.team("work", owner)
    agent = await registry.agent(owner)
    read = await registry.record(agent)
    await registry.team("care", owner)
    reply = await registry.request(
        "POST",
        f"/admin/agents/{agent}/confirmation",
        owner,
        {"purpose": read[URN_AGENT]["purpose"], "version": read["meta"]["version"]},
    )
    assert reply.status_code == 409
    assert _status(registry, agent) == ("review_required", "owner_changed_team")
    assert (await registry.confirm(agent)).status_code == 200


async def test_discovery_returns_listresponse(registry: Registry) -> None:
    for path in ("/scim/v2/ResourceTypes", "/scim/v2/Schemas"):
        reply = (await registry.http.get(path)).json()
        assert reply["schemas"] == [URN_LIST]
        assert reply["totalResults"] == len(reply["Resources"]) >= 2
    schemas = (await registry.http.get("/scim/v2/Schemas")).json()["Resources"]
    assert URN_AGENT in {s["id"] for s in schemas}


async def test_agent_with_point_outside_the_curve_denied(registry: Registry) -> None:
    owner = await registry.human("sanne")
    agent = await registry.agent(owner)
    jwk = json.loads(registry.saved(agent)["publicKey"])
    jwk["y"] = jwk["x"]
    operation = [{"op": "replace", "path": f"{URN_AGENT}:publicKey", "value": json.dumps(jwk)}]
    reply = await registry.patch(f"/scim/v2/Users/{agent}", "administrator", operation)
    assert reply.status_code == 400
    assert reply.json()["scimType"] == "invalidValue"
    assert "P-256" in reply.json()["detail"]
