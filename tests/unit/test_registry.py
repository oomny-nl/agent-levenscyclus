"""Register en motor met nep-OpenFGA: fail closed, tijdregels, noodstop en teams."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from lifecycle.clock import iso, parse_timestamp
from lifecycle.fga import Tuple
from lifecycle.registry.engine import effectief
from lifecycle.registry.scim import AGENT_CONFIGURATION, URN_AGENT
from tests.unit.conftest import Registry


async def _active_agent(registry: Registry, **extra: Any) -> tuple[str, str, str]:
    """(eigenaar, team, agent) met een bevestigde agent."""
    owner = await registry.human(f"mw-{len(registry.tokens)}")
    team = await registry.team(f"team-{len(registry.tokens)}", owner)
    agent = await registry.agent(owner, **extra)
    assert (await registry.confirm(agent)).status_code == 200
    return owner, team, agent


def _ext(record: dict[str, object]) -> dict[str, object]:
    value = record[URN_AGENT]
    assert isinstance(value, dict)
    return value


async def test_confirmation_after_missed_sync_replaces_the_expiry_date(registry: Registry) -> None:
    # De verlenging viel samen met een OpenFGA-storing: de oude `gebruiker#agent`-tuple bleef
    # staan. De bevestiging vervangt hem door die met de nieuwe vervaldatum.
    _, _, agent = await _active_agent(registry)
    registry.fga.fail = True
    new = iso(registry.service.clock.now() + timedelta(days=60))
    extend = [{"op": "replace", "path": f"{URN_AGENT}:expiry_date", "value": new}]
    assert (
        await registry.patch(f"/scim/v2/Users/{agent}", "administrator", extend)
    ).status_code == 200
    registry.fga.fail = False
    assert (await registry.confirm(agent)).status_code == 200
    [access] = [
        t for t in registry.fga.tuples if t.user == f"agent:{agent}" and t.relation == "agent"
    ]
    assert access.expiry_date == registry.saved(agent)["expiry_date"]


async def test_confirmation_without_sync_activates_not(registry: Registry) -> None:
    owner = await registry.human("sanne")
    await registry.team("work", owner)
    agent = await registry.agent(owner)
    registry.fga.fail = True
    reply = await registry.confirm(agent)
    assert reply.status_code == 503
    assert registry.saved(agent)["lifecycleStatus"] == "review_required"
    assert "tuples_not_synchronized" in registry.events(agent)
    registry.fga.fail = False
    assert not any(t.user == f"agent:{agent}" for t in registry.fga.tuples)


async def test_check_cleans_tuples_of_removed_agent_and_caseworker_op(
    registry: Registry,
) -> None:
    owner, team, agent = await _active_agent(registry)
    colleague = await registry.human("colleague")
    await registry.team("second", colleague)
    case_id = Tuple(f"team:{team}", "team", "case:2026-0142")  # van de poort
    registry.fga.tuples.add(case_id)
    registry.fga.fail = True
    assert (
        await registry.request("DELETE", f"/scim/v2/Users/{agent}", "administrator")
    ).status_code == 204
    assert (
        await registry.request("DELETE", f"/scim/v2/Users/{colleague}", "source")
    ).status_code == 204
    registry.fga.fail = False

    def of(id_: str) -> set[Tuple]:
        return {
            t
            for t in registry.fga.tuples
            if id_ in (t.user.partition(":")[2], t.object.partition(":")[2])
        }

    # De opruiming na de DELETE mislukte; de herbouw per bestaande resource ziet ze niet meer.
    assert len(of(agent)) == 3
    assert len(of(colleague)) == 1
    assert registry.events(agent)[-1] == "tuples_not_synchronized"
    # De collega had geen agents; ook zijn mislukte opruiming staat in het logboek.
    assert [
        r["caseworkers"]
        for r in registry.service.storage.audit_log()
        if r.get("event") == "tuples_not_synchronized" and "caseworkers" in r
    ] == [[colleague]]
    await registry.ok("POST", "/admin/check", "administrator")
    assert not of(agent)
    assert not of(colleague)
    assert case_id in registry.fga.tuples
    assert Tuple(f"user:{owner}", "member", f"team:{team}") in registry.fga.tuples


async def test_mover_blocks_also_without_openfga(registry: Registry) -> None:
    owner, team, agent = await _active_agent(registry)
    registry.fga.fail = True
    remove = [{"op": "remove", "path": f'members[value eq "{owner}"]'}]
    await registry.patch(f"/scim/v2/Groups/{team}", "source", remove)
    # De blokkering staat in dezelfde transactie als de groepsmutatie, vóór de synchronisatie.
    e = registry.saved(agent)
    assert (e["lifecycleStatus"], e["status_reason"]) == (
        "review_required",
        "owner_changed_team",
    )
    group = registry.service.storage.fetch("Group", team)
    assert group is not None
    assert group["members"] == []


async def test_check_zet_expired(registry: Registry) -> None:
    _, _, agent = await _active_agent(registry, days=1)
    assert any(t.user == f"agent:{agent}" for t in registry.fga.tuples)
    registry.service.clock.zet_forward(timedelta(days=2))
    expiry_date = parse_timestamp(str(registry.saved(agent)["expiry_date"]))
    transitions = (await registry.ok("POST", "/admin/check", "administrator"))["transitions"]
    [transition] = [o for o in transitions if o["agent"] == agent]
    assert (transition["of"], transition["to"], transition["reason"]) == (
        "active",
        "expired",
        "expiry_date_reaches",
    )
    assert parse_timestamp(transition["since"]) == expiry_date
    e = registry.saved(agent)
    assert (e["lifecycleStatus"], parse_timestamp(str(e["statusSince"]))) == (
        "expired",
        expiry_date,
    )
    assert not any(t.user == f"agent:{agent}" for t in registry.fga.tuples)
    record = await registry.record(agent)
    assert record["active"] is False


def _agent_record(**ext: object) -> dict[str, object]:
    return {
        "id": "a1",
        "userName": "agent",
        "userType": "agent",
        URN_AGENT: {
            "owner": {"value": "m1"},
            "expiry_date": "2027-01-01T00:00:00Z",
            "lifecycleStatus": "active",
            "status_reason": "confirmed_by_owner",
            **ext,
        },
    }


def test_review_elapsed_before_check() -> None:
    next = datetime(2026, 11, 1, tzinfo=UTC)
    agent = _agent_record(nextReview=iso(next), confirmation_window="P14D")
    # Een dag na het verstrijken, zonder controlerun: de status volgt uit de tijdregels.
    e = _ext(effectief(agent, next + timedelta(days=1), "P14D"))
    assert (e["lifecycleStatus"], e["status_reason"]) == (
        "review_required",
        "periodic_review",
    )
    assert parse_timestamp(str(e["statusSince"])) == next
    assert parse_timestamp(str(e["confirmation_deadline"])) == next + timedelta(days=14)
    # De deadline loopt vanaf het verstrijken, niet vanaf het moment van kijken.
    later = _ext(effectief(agent, next + timedelta(days=14, seconds=1), "P14D"))
    assert (later["lifecycleStatus"], later["status_reason"]) == (
        "deactivated",
        "not_reviewed",
    )
    assert parse_timestamp(str(later["statusSince"])) == next + timedelta(days=14)
    assert _ext(agent)["lifecycleStatus"] == "active"


def test_emergency_stop_dominant_in_time_rules() -> None:
    agent = _agent_record(
        lifecycleStatus="deactivated",
        status_reason="disabled_by_administrator",
        expiry_date="2026-01-01T00:00:00Z",
    )
    result = effectief(agent, datetime(2027, 1, 1, tzinfo=UTC), "P14D")
    e = _ext(result)
    assert (e["lifecycleStatus"], e["status_reason"]) == (
        "deactivated",
        "disabled_by_administrator",
    )
    assert result["active"] is False


async def test_emergency_stop_dominant(registry: Registry) -> None:
    owner, team, agent = await _active_agent(registry)
    path = f"/scim/v2/Users/{agent}"
    out = [{"op": "replace", "path": "active", "value": False}]
    assert (await registry.patch(path, "administrator", out)).status_code == 200
    new_owner = await registry.human("kees")
    changes = [
        # Mover van de eigenaar.
        ("source", f"/scim/v2/Groups/{team}", [{"op": "remove", "path": "members"}]),
        # Eigenaarswissel en nieuwe vervaldatum door de beheerder.
        (
            "administrator",
            path,
            [
                {
                    "op": "replace",
                    "path": f"{URN_AGENT}:owner",
                    "value": {"value": new_owner},
                }
            ],
        ),
        (
            "administrator",
            path,
            [
                {
                    "op": "replace",
                    "path": f"{URN_AGENT}:expiry_date",
                    "value": iso(registry.service.clock.now() + timedelta(days=90)),
                }
            ],
        ),
    ]
    for role, purpose, operations in changes:
        assert (await registry.patch(purpose, role, operations)).status_code == 200, purpose
        e = registry.saved(agent)
        assert (e["lifecycleStatus"], e["status_reason"]) == (
            "deactivated",
            "disabled_by_administrator",
        ), purpose
    assert (await registry.confirm(agent)).status_code == 409
    assert owner != new_owner


async def test_confirmation_is_traceable_after_one_later_change(registry: Registry) -> None:
    owner = await registry.human("sanne")
    agent = await registry.agent(owner, permittedTools=["read_case", "add_note"])
    read = await registry.record(agent)
    assert (await registry.confirm(agent)).status_code == 200
    reply = await registry.patch(
        f"/scim/v2/Users/{agent}",
        "administrator",
        [
            {"op": "replace", "path": f"{URN_AGENT}:purpose", "value": "dossiers wijzigen"},
            {"op": "replace", "path": f"{URN_AGENT}:permittedTools", "value": ["read_case"]},
        ],
    )
    assert reply.status_code == 200
    assert registry.saved(agent)["purpose"] == "dossiers wijzigen"

    [confirmed] = [
        r
        for r in registry.service.storage.audit_log()
        if r.get("agent") == agent and r.get("event") == "confirmed"
    ]
    e, cfg = _ext(read), registry.service.cfg
    assert confirmed["confirmedVersion"] == read["meta"]["version"]
    assert confirmed["configuration"] == {
        "purpose": "dossiers samenvatten",
        "expiry_date": e["expiry_date"],
        "permittedTools": ["add_note", "read_case"],
        "publicKey": e["publicKey"],
        "reviewPeriod": cfg.default_review,
        "confirmation_window": cfg.default_confirmation_window,
    }
    assert set(confirmed["configuration"]) == set(AGENT_CONFIGURATION)


async def test_disabled_created_agent_asks_first_the_administrator(
    registry: Registry,
) -> None:
    owner = await registry.human("sanne")
    agent = await registry.agent(owner, active=False)
    record = await registry.record(agent)
    assert record["active"] is False
    assert (_ext(record)["lifecycleStatus"], _ext(record)["status_reason"]) == (
        "deactivated",
        "disabled_by_administrator",
    )
    assert (await registry.confirm(agent)).status_code == 409
    assert registry.saved(agent)["lifecycleStatus"] == "deactivated"

    to = [{"op": "replace", "path": "active", "value": True}]
    assert (await registry.patch(f"/scim/v2/Users/{agent}", "administrator", to)).status_code == 200
    assert registry.saved(agent)["status_reason"] == "heractiveerd_by_administrator"
    assert (await registry.confirm(agent)).status_code == 200
    assert registry.saved(agent)["lifecycleStatus"] == "active"


async def test_confirmation_synchronizes_teams(registry: Registry) -> None:
    owner = await registry.human("sanne")
    await registry.team("work", owner)
    agent = await registry.agent(owner)
    # Een mover liet door een fout een tuple op een oud team staan.
    stale = Tuple(f"user:{owner}", "member", "team:old-team")
    registry.fga.tuples.add(stale)
    assert (await registry.confirm(agent)).status_code == 200
    teams = {
        t.object
        for t in registry.fga.tuples
        if t.user == f"user:{owner}" and t.object.startswith("team:")
    }
    assert stale.object not in teams
    assert len(teams) == 1


async def _not_reviewed(registry: Registry, check: bool) -> tuple[str, str, str]:
    """Actieve agent waarvan de bevestigingstermijn na de herbeoordeling al is verstreken.

    Opgeslagen staat hij nog op `actief`, effectief is hij `gedeactiveerd`; met `controle` heeft de
    controle dat al opgeslagen.
    """
    owner, team, agent = await _active_agent(
        registry, reviewPeriod="P1D", confirmation_window="P1D"
    )
    registry.service.clock.zet_forward(timedelta(days=3))
    if check:
        await registry.ok("POST", "/admin/check", "administrator")
    expected = "deactivated" if check else "active"
    assert registry.saved(agent)["lifecycleStatus"] == expected
    return owner, team, agent


def _status(registry: Registry, agent: str) -> tuple[object, object]:
    e = registry.saved(agent)
    return e["lifecycleStatus"], e["status_reason"]


@pytest.mark.parametrize("check", [False, True])
async def test_group_change_reactivates_one_expired_confirmation_not(
    registry: Registry, check: bool
) -> None:
    owner, team, agent = await _not_reviewed(registry, check)
    remove = [{"op": "remove", "path": f'members[value eq "{owner}"]'}]
    assert (await registry.patch(f"/scim/v2/Groups/{team}", "source", remove)).status_code == 200
    assert _status(registry, agent) == ("deactivated", "not_reviewed")
    # Ook zonder controle: de opgeslagen overgang neemt de toegangstuples mee.
    assert not any(t.user == f"agent:{agent}" for t in registry.fga.tuples)
    assert (await registry.confirm(agent)).status_code == 409


@pytest.mark.parametrize("check", [False, True])
async def test_configuration_change_reactivates_one_expired_confirmation_not(
    registry: Registry, check: bool
) -> None:
    _, _, agent = await _not_reviewed(registry, check)
    tools = [{"op": "replace", "path": f"{URN_AGENT}:permittedTools", "value": ["read_case"]}]
    assert (
        await registry.patch(f"/scim/v2/Users/{agent}", "administrator", tools)
    ).status_code == 200
    assert _status(registry, agent) == ("deactivated", "not_reviewed")
    assert (await registry.confirm(agent)).status_code == 409


@pytest.mark.parametrize("check", [False, True])
async def test_leaver_late_one_expired_agent_expired(registry: Registry, check: bool) -> None:
    owner, _, agent = await _active_agent(registry, days=1)
    registry.service.clock.zet_forward(timedelta(days=2))
    if check:
        await registry.ok("POST", "/admin/check", "administrator")
    out = [{"op": "replace", "path": "active", "value": False}]
    assert (await registry.patch(f"/scim/v2/Users/{owner}", "source", out)).status_code == 200
    assert _status(registry, agent) == ("expired", "expiry_date_reaches")
    assert not any(t.user == f"agent:{agent}" for t in registry.fga.tuples)
