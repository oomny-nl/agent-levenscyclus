"""SCIM 2.0-conformiteit van het profiel (RFC 7643/7644): wat binnen het profiel valt, werkt
volgens de RFC; wat erbuiten valt, wordt herkenbaar geweigerd en wijzigt niets."""

from __future__ import annotations

from typing import Any

import httpx2
import pytest

from lifecycle.admin import agent_resource
from lifecycle.assertion import KeyPair
from lifecycle.registry.scim import URN_AGENT, URN_ERROR, URN_GROUP, URN_PATCH, URN_USER
from tests.unit.conftest import Registry

USERS = "/scim/v2/Users"
GROUPS = "/scim/v2/Groups"


def _error(reply: httpx2.Response, status: int, scim_type: str | None = None) -> None:
    assert reply.status_code == status, reply.text
    error = reply.json()
    assert error["schemas"] == [URN_ERROR]
    assert error["status"] == str(status)
    assert error.get("scimType") == scim_type


async def _users(registry: Registry) -> list[str]:
    entries = await registry.ok("GET", USERS, "source")
    return [u["userName"] for u in entries["Resources"]]


# Strikt profiel (AL-03) ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("extra", "name"),
    [
        ({"password": "secret"}, "password"),
        ({"name": {"givenName": "Jan"}}, "name"),
        ({"emails": [{"value": "jan@example.org"}]}, "emails"),
        ({"urn:ietf:params:scim:schemas:extension:enterprise:2.0:User": {}}, "enterprise"),
    ],
)
async def test_attribute_outside_profile_denied_and_not_saved(
    registry: Registry, extra: dict[str, Any], name: str
) -> None:
    reply = await registry.request("POST", USERS, "source", {"userName": "jan", **extra})
    _error(reply, 400, "invalidValue")
    assert name in reply.json()["detail"]
    assert await _users(registry) == []


async def test_null_is_not_granted_and_server_attributes_become_ignored(
    registry: Registry,
) -> None:
    body = {
        "schemas": ["urn:wrong"],
        "id": "zelfgekozen",
        "meta": {"version": 'W/"99"'},
        "userName": "jan",
        "displayName": None,
    }
    user = await registry.ok("POST", USERS, "source", body)
    assert user["id"] != "zelfgekozen"
    assert user["schemas"] == [URN_USER]
    assert user["meta"]["version"] == 'W/"1"'
    assert "displayName" not in user


@pytest.mark.parametrize("field_name", ["userName", "displayName", "externalId", "userType"])
async def test_text_attribute_must_string_are(registry: Registry, field_name: str) -> None:
    body: dict[str, Any] = {"userName": "jan", field_name: 42}
    _error(await registry.request("POST", USERS, "source", body), 400, "invalidValue")


async def test_group_with_unknown_attribute_denied(registry: Registry) -> None:
    body = {"displayName": "work", "owner": "jan"}
    _error(await registry.request("POST", GROUPS, "source", body), 400, "invalidValue")


# Canonieke namen (AL-13) --------------------------------------------------------------------


async def test_usertype_and_sub_attributes_canonical_saved(registry: Registry) -> None:
    owner = await registry.human("kees")
    agent = await registry.agent(owner)
    record = await registry.record(agent)
    body = {k: v for k, v in record.items() if k not in ("id", "meta", "schemas")}
    body["userType"] = "AGENT"
    body[URN_AGENT]["owner"] = {"Value": owner}
    reply = await registry.request("PUT", f"{USERS}/{agent}", "administrator", body)
    assert reply.status_code == 200, reply.text
    saved = registry.service.storage.fetch("User", agent)
    assert saved is not None
    assert saved["userType"] == "agent"
    assert saved[URN_AGENT]["owner"] == {"value": owner}


async def test_patchop_keys_case_insensitive(registry: Registry) -> None:
    jan = await registry.human("jan")
    piet = await registry.human("piet")
    team = await registry.team("work", jan)
    body = {
        "Schemas": [URN_PATCH.upper()],
        "operations": [{"OP": "Add", "PATH": "Members", "Value": [{"VALUE": piet}]}],
    }
    group = await registry.ok("PATCH", f"{GROUPS}/{team}", "source", body)
    assert [m["value"] for m in group["members"]] == [jan, piet]


# Structuur van het PatchOp-bericht (AL-10) --------------------------------------------------


@pytest.mark.parametrize(
    ("body", "scim_type"),
    [
        ({"Operations": [{"op": "remove", "path": "displayName"}]}, "invalidSyntax"),
        ({"schemas": URN_PATCH, "Operations": []}, "invalidSyntax"),
        ({"schemas": [URN_PATCH], "Operations": []}, "invalidSyntax"),
        ({"schemas": [URN_PATCH], "Operations": {"op": "add"}}, "invalidSyntax"),
        ({"schemas": [URN_PATCH], "Operations": ["remove"]}, "invalidSyntax"),
        ({"schemas": [URN_PATCH], "Operations": [{"op": "move", "path": "x"}]}, "invalidSyntax"),
        ({"schemas": [URN_PATCH], "Operations": [{"op": "replace"}]}, "invalidSyntax"),
        (
            {"schemas": [URN_PATCH], "Operations": [{"op": "add", "path": "x", "value": None}]},
            "invalidValue",
        ),
        (
            {"schemas": [URN_PATCH], "Operations": [{"op": "remove", "path": 5}]},
            "invalidPath",
        ),
    ],
)
async def test_invalid_patchop_message(
    registry: Registry, body: dict[str, Any], scim_type: str
) -> None:
    jan = await registry.human("jan")
    _error(await registry.request("PATCH", f"{USERS}/{jan}", "source", body), 400, scim_type)


async def test_patch_is_atomic(registry: Registry) -> None:
    jan = await registry.human("jan")
    operations = [
        {"op": "replace", "path": "displayName", "value": "Jan"},
        {"op": "replace", "path": "nickName", "value": "jj"},
    ]
    _error(await registry.patch(f"{USERS}/{jan}", "source", operations), 400, "invalidPath")
    assert "displayName" not in await registry.ok("GET", f"{USERS}/{jan}", "source")


# Mutability en paden (AL-11) ----------------------------------------------------------------


async def test_remove_active_reactivates_one_leaver_not(registry: Registry) -> None:
    jan = await registry.human("jan")
    out = [{"op": "replace", "path": "active", "value": False}]
    assert (await registry.patch(f"{USERS}/{jan}", "source", out)).status_code == 200
    gone = [{"op": "remove", "path": "active"}]
    _error(await registry.patch(f"{USERS}/{jan}", "source", gone), 400, "mutability")
    assert (await registry.ok("GET", f"{USERS}/{jan}", "source"))["active"] is False


@pytest.mark.parametrize(
    "operation",
    [
        {"op": "remove", "path": "userName"},
        {"op": "replace", "path": "userName", "value": None},
        {"op": "replace", "path": "id", "value": "other-id"},
        {"op": "remove", "path": "id"},
        {"op": "replace", "path": "groups", "value": [{"value": "x"}]},
        {"op": "replace", "path": f"{URN_USER}:groups", "value": []},
    ],
)
async def test_required_and_readonly_give_mutability(
    registry: Registry, operation: dict[str, Any]
) -> None:
    jan = await registry.human("jan")
    await registry.team("work", jan)
    _error(await registry.patch(f"{USERS}/{jan}", "source", [operation]), 400, "mutability")


async def test_readonly_with_unchanged_value_may(registry: Registry) -> None:
    jan = await registry.human("jan")
    team = await registry.team("work", jan)
    read = await registry.ok("GET", f"{USERS}/{jan}", "source")
    operations = [
        {"op": "replace", "path": "id", "value": jan},
        {"op": "replace", "path": "groups", "value": read["groups"]},
        {"op": "replace", "path": "meta", "value": {"version": "ignored"}},
        {"op": "replace", "path": "displayName", "value": "Jan"},
    ]
    user = await registry.ok("PATCH", f"{USERS}/{jan}", "source", _patch(operations))
    assert user["displayName"] == "Jan"
    assert [g["value"] for g in user["groups"]] == [team]


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (f"{URN_AGENT}:lifecycleStatus", "active"),
        (f"{URN_AGENT}:confirmedVersion", 'W/"1"'),
    ],
)
async def test_readonly_in_the_extension_returns_mutability(
    registry: Registry, path: str, value: str
) -> None:
    agent = await registry.agent(await registry.human("kees"))
    operation = [{"op": "replace", "path": path, "value": value}]
    _error(await registry.patch(f"{USERS}/{agent}", "administrator", operation), 400, "mutability")


@pytest.mark.parametrize("field_name", ["purpose", "owner", "risk_class", "publicKey"])
async def test_required_extension_attribute_can_not_gone(
    registry: Registry, field_name: str
) -> None:
    agent = await registry.agent(await registry.human("kees"))
    operation = [{"op": "remove", "path": f"{URN_AGENT}:{field_name}"}]
    _error(await registry.patch(f"{USERS}/{agent}", "administrator", operation), 400, "mutability")


async def test_extension_path_with_version_number_in_urn(registry: Registry) -> None:
    # De extensie-URN eindigt op `:1.0`; het pad erna is het attribuut, ook in andere schrijfwijze.
    agent = await registry.agent(await registry.human("kees"))
    path = f"{URN_AGENT.upper()}:Purpose"
    operation = [{"op": "replace", "path": path, "value": "notities voorbereiden"}]
    reply = await registry.patch(f"{USERS}/{agent}", "administrator", operation)
    assert reply.status_code == 200, reply.text
    assert registry.saved(agent)["purpose"] == "notities voorbereiden"


async def test_remove_of_missing_optional_attribute_succeeds(registry: Registry) -> None:
    jan = await registry.human("jan")
    gone = [{"op": "remove", "path": "externalId"}]
    assert (await registry.patch(f"{USERS}/{jan}", "source", gone)).status_code == 200


@pytest.mark.parametrize(
    ("operation", "scim_type"),
    [
        ({"op": "remove"}, "noTarget"),
        ({"op": "replace", "path": "nickName", "value": "jj"}, "invalidPath"),
        ({"op": "replace", "path": "name.givenName", "value": "Jan"}, "invalidPath"),
        ({"op": "replace", "path": f"{URN_AGENT}:purpose", "value": "x"}, "invalidPath"),
        (
            {
                "op": "replace",
                "path": "urn:ietf:params:scim:schemas:extension:enterprise:2.0:User:manager",
                "value": "x",
            },
            "invalidPath",
        ),
        ({"op": "add", "value": "geen object"}, "invalidValue"),
    ],
)
async def test_path_outside_profile(
    registry: Registry, operation: dict[str, Any], scim_type: str
) -> None:
    jan = await registry.human("jan")
    _error(await registry.patch(f"{USERS}/{jan}", "source", [operation]), 400, scim_type)


async def test_members_remove_and_replace(registry: Registry) -> None:
    jan, piet, kees = [await registry.human(n) for n in ("jan", "piet", "kees")]
    team = await registry.team("work", jan, piet)
    not_member = [{"op": "remove", "path": f'members[value eq "{kees}"]'}]
    group = await registry.ok("PATCH", f"{GROUPS}/{team}", "source", _patch(not_member))
    assert [m["value"] for m in group["members"]] == [jan, piet]
    replace = [{"op": "replace", "path": "members", "value": [{"value": kees}]}]
    group = await registry.ok("PATCH", f"{GROUPS}/{team}", "source", _patch(replace))
    assert [m["value"] for m in group["members"]] == [kees]
    empty = [{"op": "remove", "path": "members"}]
    group = await registry.ok("PATCH", f"{GROUPS}/{team}", "source", _patch(empty))
    assert group["members"] == []


def _patch(operations: list[dict[str, Any]]) -> dict[str, Any]:
    return {"schemas": [URN_PATCH], "Operations": operations}


async def test_role_change_is_mutability(registry: Registry) -> None:
    agent = await registry.agent(await registry.human("kees"))
    body = {"userName": "kees-agent-as_value-human", "userType": "caseworker"}
    _error(
        await registry.request("PUT", f"{USERS}/{agent}", "administrator", body), 400, "mutability"
    )


# PATCH zonder path: patch en noodstop lezen dezelfde doelen (AL-31, AL-36) ------------------


async def _confirmed_agent(registry: Registry) -> str:
    owner = await registry.human(f"mw-{len(registry.tokens)}")
    await registry.team(f"team-{len(registry.tokens)}", owner)
    agent = await registry.agent(owner)
    assert (await registry.confirm(agent)).status_code == 200
    return agent


@pytest.mark.parametrize("key", [f"{URN_USER}:active", f"{URN_USER.upper()}:Active", "ACTIVE"])
async def test_emergency_stop_without_path_in_each_spelling(registry: Registry, key: str) -> None:
    agent = await _confirmed_agent(registry)
    out = _patch([{"op": "replace", "value": {key: False}}])
    assert (await registry.ok("PATCH", f"{USERS}/{agent}", "administrator", out))["active"] is False
    saved = registry.saved(agent)
    assert (saved["lifecycleStatus"], saved["status_reason"]) == (
        "deactivated",
        "disabled_by_administrator",
    )
    assert not any(t.user == f"agent:{agent}" for t in registry.fga.tuples)


@pytest.mark.parametrize(
    "value",
    [
        {"active": True, f"{URN_USER}:active": False},
        {URN_AGENT: {"Purpose": "a", "purpose": "b"}},
        {URN_AGENT: {"purpose": "a"}, f"{URN_AGENT}:purpose": "b"},
        {URN_AGENT: {"purpose": "a"}, URN_AGENT.upper(): {"risk_class": "high"}},
    ],
)
async def test_duplicate_purpose_without_path_is_invalid_value(
    registry: Registry, value: dict[str, Any]
) -> None:
    agent = await _confirmed_agent(registry)
    before = registry.saved(agent)
    reply = await registry.patch(
        f"{USERS}/{agent}", "administrator", [{"op": "replace", "value": value}]
    )
    _error(reply, 400, "invalidValue")
    assert registry.saved(agent) == before
    assert (await registry.record(agent))["active"] is True


# Filter (AL-12) -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("filter_", "expected"),
    [
        ('userName eq "jan and piet"', ["jan and piet"]),
        ('USERNAME EQ "JAN AND PIET"', ["jan and piet"]),
        ('userName eq "a\\"b"', ['a"b']),
        (f'{URN_USER}:userName eq "kees"', ["kees"]),
        ('userName eq "kees" AND displayName eq "Kees"', ["kees"]),
        ('externalId eq "abc"', []),
        ('externalId eq "ABC"', ["kees"]),
    ],
)
async def test_filter(registry: Registry, filter_: str, expected: list[str]) -> None:
    await registry.human("jan and piet")
    await registry.human('a"b')
    body = {"userName": "kees", "displayName": "Kees", "externalId": "ABC"}
    await registry.ok("POST", USERS, "source", body)
    entries = await registry.http.get(
        USERS, params={"filter": filter_}, headers=registry.headers("source")
    )
    assert entries.status_code == 200, entries.text
    assert [u["userName"] for u in entries.json()["Resources"]] == expected


@pytest.mark.parametrize(
    "filter_", ['userName co "j"', "userName eq jan", 'userName eq "j" or userName eq "k"', "x"]
)
async def test_filter_outside_profile(registry: Registry, filter_: str) -> None:
    entries = await registry.http.get(
        USERS, params={"filter": filter_}, headers=registry.headers("source")
    )
    _error(entries, 400, "invalidFilter")


# Projectie en paginering (AL-14) ------------------------------------------------------------


async def _get(registry: Registry, path: str, **params: str) -> httpx2.Response:
    return await registry.http.get(path, params=params, headers=registry.headers("source"))


async def test_projection(registry: Registry) -> None:
    jan = await registry.human("jan")
    only = await _get(registry, f"{USERS}/{jan}", attributes="USERNAME")
    assert set(only.json()) == {"id", "schemas", "userName"}
    assert only.headers["ETag"] == 'W/"1"'
    without = await _get(registry, f"{USERS}/{jan}", excludedAttributes=f"{URN_USER}:meta")
    assert "meta" not in without.json()
    assert "userName" in without.json()


@pytest.mark.parametrize(
    "params",
    [
        {"attributes": "userName", "excludedAttributes": "meta"},
        {"attributes": "name.givenName"},
        {"excludedAttributes": "urn:ietf:params:scim:schemas:extension:enterprise:2.0:User"},
    ],
)
async def test_invalid_projection_changes_nothing(
    registry: Registry, params: dict[str, str]
) -> None:
    reply = await registry.http.post(
        USERS, params=params, json={"userName": "jan"}, headers=registry.headers("source")
    )
    _error(reply, 400, "invalidValue")
    assert await _users(registry) == []


async def test_projection_op_write_response(registry: Registry) -> None:
    reply = await registry.http.post(
        USERS,
        params={"attributes": "userName"},
        json={"userName": "jan"},
        headers=registry.headers("source"),
    )
    assert reply.status_code == 201
    assert set(reply.json()) == {"id", "schemas", "userName"}
    assert reply.headers["Location"].endswith(reply.json()["id"])


@pytest.mark.parametrize(
    "params", [{"sortBy": "userName"}, {"startIndex": "one"}, {"count": "1.5"}]
)
async def test_list_parameters_outside_profile(registry: Registry, params: dict[str, str]) -> None:
    _error(await _get(registry, USERS, **params), 400, "invalidValue")


async def test_pagination_boundaries(registry: Registry) -> None:
    for name in ("a", "b", "c"):
        await registry.human(name)
    zero = (await _get(registry, USERS, count="-5")).json()
    assert (zero["totalResults"], zero["itemsPerPage"], zero["Resources"]) == (3, 0, [])
    from_value = (await _get(registry, USERS, startIndex="0", count="2")).json()
    assert (from_value["startIndex"], [u["userName"] for u in from_value["Resources"]]) == (
        1,
        ["a", "b"],
    )


# ETags (AL-15) ------------------------------------------------------------------------------


async def _with_version(
    registry: Registry, method: str, path: str, version: str, body: dict[str, Any] | None = None
) -> httpx2.Response:
    headers = {**registry.headers("source"), "If-Match": version}
    return await registry.http.request(method, path, json=body, headers=headers)


async def test_if_match(registry: Registry) -> None:
    jan = await registry.human("jan")
    path = f"{USERS}/{jan}"
    old = await _with_version(registry, "PUT", path, 'W/"0"', {"userName": "jan", "active": False})
    _error(old, 412)
    assert (await registry.ok("GET", path, "source"))["active"] is True
    correct = await _with_version(registry, "PATCH", path, 'W/"1"', _patch([_name("Jan")]))
    assert correct.status_code == 200, correct.text
    strong = await _with_version(registry, "PATCH", path, '"2"', _patch([_name("Jansen")]))
    assert strong.status_code == 200, strong.text
    star = await _with_version(registry, "PATCH", path, "*", _patch([_name("J.")]))
    assert star.headers["ETag"] == 'W/"4"'
    _error(await _with_version(registry, "DELETE", path, 'W/"3"'), 412)
    assert (await _with_version(registry, "DELETE", path, 'W/"1", W/"4"')).status_code == 204


def _name(value: str) -> dict[str, Any]:
    return {"op": "replace", "path": "displayName", "value": value}


@pytest.mark.parametrize(
    "version",
    ["garbage*", '*, W/"1"', 'W/"1" W/"2"', "W/1", '"1', 'W/ "1"', ",", 'w/"1"'],
)
async def test_invalid_if_match_changes_nothing(registry: Registry, version: str) -> None:
    jan = await registry.human("jan")
    path = f"{USERS}/{jan}"
    _error(await _with_version(registry, "PATCH", path, version, _patch([_name("Jan")])), 412)
    _error(await _with_version(registry, "DELETE", path, version), 412)
    assert "displayName" not in await registry.ok("GET", path, "source")


async def test_if_match_entries_with_comma_in_tag_and_empty_elements(registry: Registry) -> None:
    jan = await registry.human("jan")
    path = f"{USERS}/{jan}"
    entries = ', "a,b" ,, W/"1",'
    assert (
        await _with_version(registry, "PATCH", path, entries, _patch([_name("Jan")]))
    ).status_code == 200


async def test_if_match_op_group(registry: Registry) -> None:
    team = await registry.team("work")
    path = f"{GROUPS}/{team}"
    _error(await _with_version(registry, "PUT", path, 'W/"2"', {"displayName": "care"}), 412)
    assert (await registry.ok("GET", path, "source"))["displayName"] == "work"


async def test_if_none_match_returns_always_the_current_representation(registry: Registry) -> None:
    # Bewust niet ondersteund (ONTWERP §4.1): afgeleide velden vallen buiten de versie.
    jan = await registry.human("jan")
    headers = {**registry.headers("source"), "If-None-Match": 'W/"1"'}
    reply = await registry.http.get(f"{USERS}/{jan}", headers=headers)
    assert reply.status_code == 200


# Discovery en niet-ondersteunde endpoints (AL-16) -------------------------------------------


async def test_discovery_separate_resources_with_absolute_location(registry: Registry) -> None:
    schema = (await registry.http.get(f"/scim/v2/Schemas/{URN_AGENT}")).json()
    assert schema["id"] == URN_AGENT
    assert schema["meta"]["location"] == f"http://registry.test/scim/v2/Schemas/{URN_AGENT}"
    kind = (await registry.http.get("/scim/v2/ResourceTypes/user")).json()
    assert (kind["id"], kind["meta"]["location"]) == (
        "User",
        "http://registry.test/scim/v2/ResourceTypes/User",
    )
    spc = (await registry.http.get("/scim/v2/ServiceProviderConfig")).json()
    assert spc["meta"]["location"] == "http://registry.test/scim/v2/ServiceProviderConfig"
    group = (await registry.http.get(f"/scim/v2/Schemas/{URN_GROUP}")).json()
    assert group["name"] == "Group"


async def test_discovery_errors(registry: Registry) -> None:
    _error(await registry.http.get("/scim/v2/Schemas/urn:unknown"), 404)
    _error(await registry.http.get("/scim/v2/ResourceTypes/Agent"), 404)
    filtered = await registry.http.get("/scim/v2/Schemas", params={"filter": 'id eq "x"'})
    _error(filtered, 403)


@pytest.mark.parametrize(
    ("method", "path", "status"),
    [
        ("GET", "/scim/v2/Me", 501),
        ("POST", "/scim/v2/Bulk", 501),
        ("POST", "/scim/v2/.search", 501),
        ("POST", "/scim/v2/Users/.search", 501),
        ("POST", "/scim/v2/Groups/.search", 501),
        ("GET", "/scim/v2/Unknown", 404),
        ("PATCH", USERS, 405),
    ],
)
async def test_outside_profile_returns_scim_error(
    registry: Registry, method: str, path: str, status: int
) -> None:
    reply = await registry.http.request(method, path, headers=registry.headers("source"))
    _error(reply, status)
    assert reply.headers["content-type"].startswith("application/scim+json")


# Verwijderde medewerker (AL-17) -------------------------------------------------------------


async def test_removed_caseworker_disappears_out_groups(registry: Registry) -> None:
    jan = await registry.human("jan")
    piet = await registry.human("piet")
    team = await registry.team("work", jan, piet)
    assert any(t.user == f"user:{jan}" for t in registry.fga.tuples)
    assert (await registry.request("DELETE", f"{USERS}/{jan}", "source")).status_code == 204
    group = await registry.ok("GET", f"{GROUPS}/{team}", "source")
    assert [m["value"] for m in group["members"]] == [piet]
    kees = await registry.human("kees")
    added = [{"op": "add", "path": "members", "value": [{"value": kees}]}]
    assert (await registry.patch(f"{GROUPS}/{team}", "source", added)).status_code == 200
    outcomes = [
        (r["resource"], r["outcome"])
        for r in registry.service.storage.audit_log()
        if r["kind"] == "scim" and r["operation"] == "DELETE"
    ]
    assert outcomes == [("Group work", "member_removed"), ("User jan", "ok")]
    assert not any(t.user == f"user:{jan}" for t in registry.fga.tuples)


# Grenzen van tijden en termijnen ------------------------------------------------------------


@pytest.mark.parametrize(
    "extra",
    [
        {"expiry_date": "0001-01-01T00:00:00+01:00"},
        {"reviewPeriod": "P" + "9" * 400 + "D"},
        {"confirmation_window": "P36526D"},
        {"confirmation_window": 14},
    ],
)
async def test_invalid_timestamp_of_period_is_invalid_value(
    registry: Registry, extra: dict[str, Any]
) -> None:
    owner = await registry.human("kees")
    body = agent_resource(
        "agent-boundary",
        owner,
        KeyPair.new().public_jwk(),
        {
            "purpose": "dossiers samenvatten",
            "expiry_date": "2099-01-01T00:00:00Z",
            "risk_class": "low",
            **extra,
        },
    )
    _error(await registry.request("POST", USERS, "administrator", body), 400, "invalidValue")


async def test_demo_clock_past_maximum_is_400(registry: Registry) -> None:
    assert (
        await registry.request("POST", "/admin/clock", "administrator", {"forward": "P36525D"})
    ).status_code == 200
    too_far = await registry.request("POST", "/admin/clock", "administrator", {"forward": "PT1S"})
    _error(too_far, 400, "invalidValue")
