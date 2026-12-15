"""SCIM 2.0-profiel van het register: schema's, filter, PATCH en validatie (RFC 7643/7644).

Bewust beperkt profiel, zie docs/ONTWERP.md §4.1. Alles wat buiten het profiel valt, wordt
herkenbaar geweigerd met een SCIM-foutresource.
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass
from typing import Any

from lifecycle.assertion import verify_jwk
from lifecycle.clock import parse_timestamp
from lifecycle.duration import parse_duration

URN_USER = "urn:ietf:params:scim:schemas:core:2.0:User"
URN_GROUP = "urn:ietf:params:scim:schemas:core:2.0:Group"
URN_AGENT = "urn:oomny:scim:schemas:extension:agent:1.0"
URN_LIST = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
URN_PATCH = "urn:ietf:params:scim:api:messages:2.0:PatchOp"
URN_ERROR = "urn:ietf:params:scim:api:messages:2.0:Error"
URN_SPC = "urn:ietf:params:scim:schemas:core:2.0:ServiceProviderConfig"
URN_RT = "urn:ietf:params:scim:schemas:core:2.0:ResourceType"
URN_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:Schema"
MEDIA = "application/scim+json"

RISK_CLASSES = ("low", "middle", "high")
FILTERABLE = ("userName", "displayName", "userType", "externalId", "id")
# `caseExact` (RFC 7643 §2.2, §3.1): deze waarden worden exact vergeleken, de rest niet.
CASE_EXACT = ("id", "externalId")
# Extensieattributen die de beheerder schrijft; de rest is readOnly en door de server bepaald.
AGENT_WRITABLE = (
    "owner",
    "purpose",
    "expiry_date",
    "risk_class",
    "permittedTools",
    "publicKey",
    "reviewPeriod",
    "confirmation_window",
)
AGENT_REQUIRED = ("owner", "purpose", "expiry_date", "risk_class", "publicKey")
AGENT_CONFIGURATION = (
    "purpose",
    "expiry_date",
    "permittedTools",
    "publicKey",
    "reviewPeriod",
    "confirmation_window",
)
AGENT_READONLY = (
    "lifecycleStatus",
    "status_reason",
    "statusSince",
    "lastConfirmation",
    "confirmedVersion",
    "nextReview",
    "confirmation_deadline",
    "reviewedOp",
)
AGENT_ATTRIBUTES = AGENT_WRITABLE + AGENT_READONLY
# Canonieke namen van de kernattributen; SCIM-attribuutnamen zijn hoofdletterongevoelig
# (RFC 7643 §2.1), dus `Active` en `active` zijn hetzelfde attribuut.
CORE = (
    "id",
    "meta",
    "schemas",
    "externalId",
    "userName",
    "displayName",
    "userType",
    "active",
    "groups",
    "members",
    URN_AGENT,
)
# Wat een client mag schrijven; al het andere is server-attribuut of valt buiten het profiel.
USER_ATTRIBUTES = ("externalId", "userName", "displayName", "userType", "active", URN_AGENT)
GROUP_ATTRIBUTES = ("externalId", "displayName", "members")
USER_SERVER = ("id", "meta", "schemas", "groups")
GROUP_SERVER = ("id", "meta", "schemas")
# Door de server bepaald en bij schrijven genegeerd: `meta` (RFC 7643 §3.1) en `schemas`, dat
# volgt uit `userType`.
IGNORED = ("meta", "schemas")
SUB_ATTRIBUTES = ("value", "display", "$ref", "type")

_COMPARISON = re.compile(
    r'\s*(?P<attr>[A-Za-z][A-Za-z0-9_.:-]*)\s+(?P<op>[A-Za-z]+)\s+(?P<value>"(?:[^"\\]|\\.)*")\s*'
)
_AND = re.compile(r"and\s+", re.IGNORECASE)
_MEMBERS_PATH = re.compile(r'^members\[value eq ("(?:[^"\\]|\\.)*")\]$', re.IGNORECASE)


class ScimError(Exception):
    """Fout in SCIM-formaat (RFC 7644 §3.12)."""

    def __init__(self, status: int, detail: str, scim_type: str | None = None) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.scim_type = scim_type

    def resource(self) -> dict[str, Any]:
        """De foutresource."""
        error: dict[str, Any] = {"schemas": [URN_ERROR], "status": str(self.status)}
        if self.scim_type:
            error["scimType"] = self.scim_type
        error["detail"] = self.detail
        return error


@dataclass(frozen=True)
class Profile:
    """Wat een resourcetype in dit profiel kent.

    Attributes:
        urn: Kernschema; `<urn>:attr` is gelijk aan `attr`.
        schrijfbaar: Kernattributen die een client mag zetten.
        readonly: Kernattributen die een client niet mag wijzigen (RFC 7644 §3.5.2).
        verplicht: Kernattributen die niet onbepaald mogen worden.
        extensie: Of de agentextensie bij dit type hoort.
    """

    urn: str
    writable: tuple[str, ...]
    readonly: tuple[str, ...]
    required: tuple[str, ...]
    extension: bool


# `active` is in dit profiel altijd bepaald: bij aanmaak standaard true, daarna alleen te zetten.
PROFILES = {
    "User": Profile(URN_USER, USER_ATTRIBUTES, ("id", "groups"), ("userName", "active"), True),
    "Group": Profile(URN_GROUP, GROUP_ATTRIBUTES, ("id",), ("displayName",), False),
}


# Filter --------------------------------------------------------------------------------------


def parse_filter(text: str) -> list[tuple[str, str]]:
    """Ontleed `attr eq "waarde"`, eventueel met `and`, tot (attribuut, waarde)-paren.

    Operator en `and` zijn hoofdletterongevoelig; de waarde is een JSON-string (RFC 7644
    §3.4.2.2) en mag zelf spaties, `and` of escapes bevatten.

    Raises:
        ScimFout: `400 invalidFilter` voor alles buiten het profiel.
    """
    pairs = []
    position = 0
    while True:
        found = _COMPARISON.match(text, position)
        if found is None:
            raise _filter_error(text[position:])
        pairs.append(_comparison(found))
        position = found.end()
        if position == len(text):
            return pairs
        en = _AND.match(text, position)
        if en is None:
            raise _filter_error(text[position:])
        position = en.end()


def _filter_error(rest: str) -> ScimError:
    return ScimError(
        400,
        f'filter valt buiten het profiel bij {rest!r}: alleen attr eq "waarde", met and',
        "invalidFilter",
    )


def _comparison(found: re.Match[str]) -> tuple[str, str]:
    attribute, op = found.group("attr"), found.group("op")
    if op.lower() != "eq":
        raise ScimError(400, f"operator {op!r} wordt niet ondersteund; alleen eq", "invalidFilter")
    name = canonical_name(without_core_prefix(attribute), FILTERABLE)
    if name not in FILTERABLE:
        raise ScimError(400, f"filteren op {attribute!r} wordt niet ondersteund", "invalidFilter")
    try:
        value = json.loads(found.group("value"))
    except ValueError as error:
        raise ScimError(400, f"ongeldige string in filter: {error}", "invalidFilter") from error
    return name, value


def meets(resource: dict[str, Any], pairs: list[tuple[str, str]]) -> bool:
    """Of een resource aan alle filterparen voldoet; `caseExact`-attributen exact vergeleken.

    Hoofdletterongevoelig vergelijken gebeurt met `lower()`, net als de uniciteitssleutel van
    `userName` en `displayName` in de opslag.
    """
    return all(_equal(attribute, resource.get(attribute), value) for attribute, value in pairs)


def _equal(attribute: str, current: Any, value: str) -> bool:
    if not isinstance(current, str):
        return False
    if attribute in CASE_EXACT:
        return current == value
    return current.lower() == value.lower()


# Attribuutnamen ------------------------------------------------------------------------------


def canonical_name(name: str, known: tuple[str, ...]) -> str:
    """De canonieke schrijfwijze van een bekend attribuut; een onbekende naam blijft gelijk."""
    for candidate in known:
        if candidate.lower() == name.lower():
            return candidate
    return name


def normalize_names(values: dict[str, Any], known: tuple[str, ...]) -> dict[str, Any]:
    """Zet de sleutels van een object in canonieke schrijfwijze.

    Raises:
        ScimFout: `400 invalidValue` als een attribuut in twee schrijfwijzen voorkomt.
    """
    out: dict[str, Any] = {}
    for key, value in values.items():
        name = canonical_name(key, known)
        if name in out:
            raise ScimError(400, f"attribuut {name!r} komt dubbel voor", "invalidValue")
        out[name] = value
    return out


def without_core_prefix(name: str) -> str:
    """`urn:ietf:params:scim:schemas:core:2.0:User:userName` wordt `userName`."""
    for urn in (URN_USER, URN_GROUP):
        if name.lower().startswith(urn.lower() + ":"):
            return name[len(urn) + 1 :]
    return name


# PATCH ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Operation:
    """Eén structureel geldige PATCH-operatie (RFC 7644 §3.5.2)."""

    op: str
    path: str | None
    value: Any


def patch_operations(body: dict[str, Any]) -> list[Operation]:
    """Controleer de structuur van een PatchOp-bericht en geef de operaties.

    Raises:
        ScimFout: `400 invalidSyntax` bij een ongeldige berichtstructuur, `400 invalidPath` bij
            een `path` dat geen tekst is, `400 invalidValue` bij `add` zonder waarde.
    """
    message = normalize_names(body, ("schemas", "Operations"))
    schemas = message.get("schemas")
    if not isinstance(schemas, list) or URN_PATCH.lower() not in {
        s.lower() for s in schemas if isinstance(s, str)
    }:
        raise ScimError(400, f"schemas moet een lijst met {URN_PATCH} zijn", "invalidSyntax")
    operations = message.get("Operations")
    if not isinstance(operations, list) or not operations:
        raise ScimError(400, "Operations moet een niet-lege lijst zijn", "invalidSyntax")
    return [_operation(raw) for raw in operations]


def _operation(raw: Any) -> Operation:
    if not isinstance(raw, dict):
        raise ScimError(400, "elke operatie moet een object zijn", "invalidSyntax")
    operation = normalize_names(raw, ("op", "path", "value"))
    op = operation.get("op")
    if not isinstance(op, str) or op.lower() not in ("add", "remove", "replace"):
        raise ScimError(400, f"op moet add, remove of replace zijn, niet {op!r}", "invalidSyntax")
    op = op.lower()
    if op != "remove" and "value" not in operation:
        raise ScimError(400, f"{op} vereist value", "invalidSyntax")
    if op == "add" and operation["value"] is None:
        raise ScimError(400, "add vereist een waarde, geen null", "invalidValue")
    path = operation.get("path")
    if path is not None and (not isinstance(path, str) or not path.strip()):
        raise ScimError(400, "path moet een niet-lege tekst zijn", "invalidPath")
    return Operation(op, path.strip() if path is not None else None, operation.get("value"))


@dataclass(frozen=True)
class Purpose:
    """Eén attribuut dat een operatie raakt: in de extensie of in het kernschema."""

    in_extension: bool
    attr: str
    value: Any


def switch_out_patch(body: dict[str, Any]) -> bool | None:
    """De `active`-waarde die een PatchOp van een User expliciet zet, of None.

    Leest de doelen op dezelfde manier als `pas_patch_to`, zodat elke schrijfwijze die de
    patch toepast (`active`, `ACTIVE`, `<kernschema>:active`) ook de schakelaar zet.
    """
    profile = PROFILES["User"]
    assigned: bool | None = None
    for operation in patch_operations(body):
        for purpose in _purposes(operation, profile):
            if not purpose.in_extension and purpose.attr.lower() == "active":
                assigned = purpose.value if isinstance(purpose.value, bool) else assigned
    return assigned


def pas_patch_to(resource: dict[str, Any], body: dict[str, Any], kind: str) -> dict[str, Any]:
    """Pas een PatchOp toe op een kopie; faalt één operatie, dan verandert niets.

    Args:
        resource: De huidige resource.
        body: Het PatchOp-bericht.
        soort: `User` of `Group`.

    Raises:
        ScimFout: Bij een ongeldig bericht (`invalidSyntax`), een pad buiten het profiel
            (`invalidPath`) of een readOnly of verplicht doel (`mutability`).
    """
    profile = PROFILES[kind]
    new = copy.deepcopy(resource)
    for operation in patch_operations(body):
        for purpose in _purposes(operation, profile):
            _patch_purpose(new, operation.op, purpose, profile)
    return new


def _purposes(operation: Operation, profile: Profile) -> list[Purpose]:
    """De attributen die één operatie raakt, met of zonder `path`."""
    if operation.path is not None:
        return [Purpose(*_split_path(operation.path, profile), operation.value)]
    if operation.op == "remove":
        raise ScimError(400, "remove vereist een path", "noTarget")
    if not isinstance(operation.value, dict):
        raise ScimError(400, "add/replace zonder path verwacht een object", "invalidValue")
    return _purposes_without_path(operation.value, profile)


def _purposes_without_path(value: dict[str, Any], profile: Profile) -> list[Purpose]:
    """Doelen van een waardeobject (RFC 7644 §3.5.2.1 en §3.5.2.3).

    Een sleutel is een attribuut (`active`), een schema-gekwalificeerd attribuut
    (`<kernschema>:active`, `<extensie>:purpose`) of de extensie als object.

    Raises:
        ScimFout: `400 invalidValue` als één attribuut in twee schrijfwijzen voorkomt.
    """
    purposes: dict[tuple[bool, str], Purpose] = {}
    for key, content in normalize_names(value, CORE).items():
        for purpose in _purposes_of_key(key, content, profile):
            index = (purpose.in_extension, purpose.attr.lower())
            if index in purposes:
                raise ScimError(400, f"attribuut {purpose.attr!r} komt dubbel voor", "invalidValue")
            purposes[index] = purpose
    return list(purposes.values())


def _purposes_of_key(key: str, content: Any, profile: Profile) -> list[Purpose]:
    if not (profile.extension and key == URN_AGENT):
        return [Purpose(*_split_path(key, profile), content)]
    if not isinstance(content, dict):
        raise ScimError(400, f"{URN_AGENT} verwacht een object", "invalidValue")
    return [Purpose(True, sub, sub_value) for sub, sub_value in content.items()]


def _split_path(path: str, profile: Profile) -> tuple[bool, str]:
    """(in de extensie, attribuut) voor `attr`, `<kernschema>:attr` of `<extensie>:attr`."""
    lower = path.lower()
    if profile.extension and lower.startswith(URN_AGENT.lower() + ":"):
        return True, path[len(URN_AGENT) + 1 :]
    if lower.startswith(profile.urn.lower() + ":"):
        return False, path[len(profile.urn) + 1 :]
    if lower.startswith("urn:"):
        raise ScimError(400, f"onbekend schema in path: {path}", "invalidPath")
    return False, path


def _patch_purpose(resource: dict[str, Any], op: str, purpose: Purpose, profile: Profile) -> None:
    attr = purpose.attr
    if purpose.in_extension:
        _patch_extension(resource, op, attr, purpose.value)
    elif "members" in profile.writable and (attr.lower() == "members" or _MEMBERS_PATH.match(attr)):
        _patch_members(resource, op, attr, purpose.value)
    else:
        _patch_core(resource, Operation(op, attr, purpose.value), attr, profile)


def _only_top_level(attr: str) -> None:
    if "[" in attr or "." in attr:
        raise ScimError(
            400, f"path {attr!r} valt buiten het profiel: alleen hele attributen", "invalidPath"
        )


def _patch_core(
    resource: dict[str, Any], operation: Operation, attr: str, profile: Profile
) -> None:
    _only_top_level(attr)
    name = canonical_name(attr, (*profile.writable, *profile.readonly, *IGNORED))
    if name in IGNORED:
        return
    if name in profile.readonly:
        _require_unchanged(resource, operation.op, name, operation.value)
    elif name in profile.writable and name != URN_AGENT:
        _zet(resource, operation.op, name, operation.value, profile.required)
    else:
        raise ScimError(400, f"attribuut {attr!r} bestaat niet in dit profiel", "invalidPath")


def _patch_extension(resource: dict[str, Any], op: str, attr: str, value: Any) -> None:
    _only_top_level(attr)
    if not is_agent(resource):
        raise ScimError(400, "de agentextensie bestaat alleen bij userType agent", "invalidPath")
    ext = resource.setdefault(URN_AGENT, {})
    name = canonical_name(attr, AGENT_ATTRIBUTES)
    if name in AGENT_READONLY:
        _require_unchanged(ext, op, name, value)
    elif name in AGENT_WRITABLE:
        _zet(ext, op, name, value, AGENT_REQUIRED)
    else:
        raise ScimError(400, f"extensieattribuut {attr!r} bestaat niet", "invalidPath")


def _require_unchanged(purpose: dict[str, Any], op: str, name: str, value: Any) -> None:
    """ReadOnly: alleen de huidige waarde mag terugkomen (RFC 7644 §3.5.2 en §3.5.2.2)."""
    if op == "remove" or value is None or purpose.get(name) != value:
        raise ScimError(400, f"{name} is readOnly en kan niet worden gewijzigd", "mutability")


def _zet(
    purpose: dict[str, Any], op: str, name: str, value: Any, required: tuple[str, ...]
) -> None:
    """Pas één operatie toe; null is onbepaald (RFC 7643 §2.5), ook bij `replace`."""
    if op == "remove" or value is None:
        if name in required:
            raise ScimError(400, f"{name} is verplicht en kan niet weg", "mutability")
        purpose.pop(name, None)
    elif op == "add" and isinstance(purpose.get(name), list) and isinstance(value, list):
        purpose[name] = purpose[name] + [w for w in value if w not in purpose[name]]
    else:
        purpose[name] = value


def _patch_members(resource: dict[str, Any], op: str, path: str, value: Any) -> None:
    """`members` en `members[value eq "id"]`; een niet-lid verwijderen is een succes."""
    members: list[dict[str, Any]] = list(resource.get("members") or [])
    filtered = _MEMBERS_PATH.match(path)
    if filtered:
        if op != "remove":
            raise ScimError(400, "alleen remove op members[value eq ...]", "invalidPath")
        try:
            gone = {json.loads(filtered.group(1))}
        except ValueError as error:
            raise ScimError(400, f"ongeldige string in path: {error}", "invalidPath") from error
    elif op == "remove" or value is None:
        gone = None if value is None else set(_members_ids(value))
    else:
        new = list(dict.fromkeys(_members_ids(value)))
        existing = [] if op == "replace" else [m["value"] for m in members]
        resource["members"] = [{"value": v} for v in dict.fromkeys(existing + new)]
        return
    resource["members"] = [] if gone is None else [m for m in members if m.get("value") not in gone]


def _members_ids(value: Any) -> list[str]:
    """De `value` van elk member-object; subattribuutnamen hoofdletterongevoelig."""
    if not isinstance(value, list) or not all(isinstance(m, dict) for m in value):
        raise ScimError(400, "members verwacht een lijst van {value}-objecten", "invalidValue")
    ids = [normalize_names(member, SUB_ATTRIBUTES).get("value") for member in value]
    if not all(isinstance(i, str) and i for i in ids):
        raise ScimError(400, "elk member vereist een value", "invalidValue")
    return [str(i) for i in ids]


# Validatie -----------------------------------------------------------------------------------


def is_agent(resource: dict[str, Any]) -> bool:
    """Of een User-resource een agent is (`userType` hoofdletterongevoelig `agent`)."""
    kind = resource.get("userType")
    return isinstance(kind, str) and kind.lower() == "agent"


def strip_server(resource: dict[str, Any], readonly: tuple[str, ...]) -> dict[str, Any]:
    """Verwijder server- en readOnly-attributen uit een clientbody (RFC 7644 §3.3, §3.5.1)."""
    clean = {k: v for k, v in normalize_names(resource, CORE).items() if k not in readonly}
    ext = clean.get(URN_AGENT)
    if isinstance(ext, dict):
        ext = normalize_names(ext, AGENT_ATTRIBUTES)
        clean[URN_AGENT] = {k: v for k, v in ext.items() if k not in AGENT_READONLY}
    return clean


def _without_null(values: dict[str, Any]) -> dict[str, Any]:
    """Null is gelijk aan niet toegekend (RFC 7643 §2.5)."""
    return {k: v for k, v in values.items() if v is not None}


def _require_known(values: dict[str, Any], known: tuple[str, ...], wat: str) -> None:
    unknown = sorted(set(values) - set(known))
    if unknown:
        raise ScimError(400, f"{wat} buiten het profiel: {unknown}", "invalidValue")


def _require_text(values: dict[str, Any], *names: str) -> None:
    for name in names:
        if name in values and not isinstance(values[name], str):
            raise ScimError(400, f"{name} moet een string zijn", "invalidValue")


def _required_text(values: dict[str, Any], name: str) -> str:
    value = values.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ScimError(400, f"{name} is verplicht", "invalidValue")
    return value.strip()


def validate_user(resource: dict[str, Any]) -> dict[str, Any]:
    """Controleer een User (mens of agent) en normaliseer; geeft de genormaliseerde resource.

    Verwacht de uitkomst van `strip_server`: canonieke namen, zonder server-attributen.

    Raises:
        ScimFout: `400 invalidValue` bij ontbrekende, onbekende of ongeldige attributen.
    """
    resource = _without_null(resource)
    _require_known(resource, USER_ATTRIBUTES, "attributes")
    _require_text(resource, "displayName", "userType", "externalId")
    resource["userName"] = _required_text(resource, "userName")
    resource.setdefault("active", True)
    if not isinstance(resource["active"], bool):
        raise ScimError(400, "active moet een boolean zijn", "invalidValue")
    if is_agent(resource):
        resource["userType"] = "agent"
        resource[URN_AGENT] = _validate_agent_extension(resource.get(URN_AGENT))
        resource["schemas"] = [URN_USER, URN_AGENT]
    elif URN_AGENT in resource:
        raise ScimError(
            400, "de agentextensie is alleen toegestaan bij userType agent", "invalidValue"
        )
    else:
        resource["schemas"] = [URN_USER]
    return resource


def _validate_agent_extension(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ScimError(400, f"een agent vereist de extensie {URN_AGENT}", "invalidValue")
    ext = _without_null(raw)
    _require_known(ext, AGENT_ATTRIBUTES, "extensieattributen")
    ext["owner"] = {"value": _owner_id(ext.get("owner"))}
    for required in ("purpose", "expiry_date", "publicKey"):
        _required_text(ext, required)
    _require_text(ext, "reviewPeriod", "confirmation_window")
    if ext.get("risk_class") not in RISK_CLASSES:
        raise ScimError(400, f"risicoklasse moet een van {RISK_CLASSES} zijn", "invalidValue")
    try:
        parse_timestamp(ext["expiry_date"])
        verify_jwk(ext["publicKey"])
        for period in ("reviewPeriod", "confirmation_window"):
            if period in ext:
                parse_duration(ext[period])
    except ValueError as error:
        raise ScimError(400, str(error), "invalidValue") from error
    tools = ext.get("permittedTools", [])
    if not isinstance(tools, list) or not all(isinstance(t, str) and t for t in tools):
        raise ScimError(400, "toegestaneTools moet een lijst van namen zijn", "invalidValue")
    ext["permittedTools"] = sorted(set(tools))
    return ext


def _owner_id(owner: Any) -> str:
    if isinstance(owner, dict):
        value = normalize_names(owner, SUB_ATTRIBUTES).get("value")
        if isinstance(value, str) and value:
            return value
    raise ScimError(400, "eigenaar.value (SCIM-id van de eigenaar) is verplicht", "invalidValue")


def validate_group(resource: dict[str, Any]) -> dict[str, Any]:
    """Controleer een Group en normaliseer de leden tot `{value}`.

    Raises:
        ScimFout: `400 invalidValue` bij ontbrekende, onbekende of ongeldige attributen.
    """
    resource = _without_null(resource)
    _require_known(resource, GROUP_ATTRIBUTES, "attributes")
    _require_text(resource, "externalId")
    resource["displayName"] = _required_text(resource, "displayName")
    members = dict.fromkeys(_members_ids(resource.get("members", [])))
    resource["members"] = [{"value": v} for v in members]
    resource["schemas"] = [URN_GROUP]
    return resource


def members_of(group: dict[str, Any]) -> set[str]:
    """Id's van de leden van een groep."""
    return {str(m.get("value")) for m in group.get("members") or []}


# Discovery -----------------------------------------------------------------------------------


def _attr(name: str, typ: str = "string", **extra: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "name": name,
        "type": typ,
        "multiValued": False,
        "required": False,
        "caseExact": False,
        "mutability": "readWrite",
        "returned": "default",
        "uniqueness": "none",
    }
    base.update(extra)
    return base


def _ref(kind: str) -> dict[str, Any]:
    return _attr("$ref", "reference", mutability="readOnly", referenceTypes=[kind])


def _schema_meta(base: str, urn: str) -> dict[str, str]:
    return {"resourceType": "Schema", "location": f"{base}/scim/v2/Schemas/{urn}"}


def agent_schema(base: str) -> dict[str, Any]:
    """Het extensieschema als SCIM-Schema-resource; `basis` is de externe basis-URL."""
    readonly = {"mutability": "readOnly"}
    return {
        "schemas": [URN_SCHEMA],
        "id": URN_AGENT,
        "name": "Agent",
        "description": "Levenscyclus en eigenaarschap van een AI-agent als identiteit",
        "attributes": [
            _attr(
                "owner",
                "complex",
                required=True,
                subAttributes=[
                    _attr("value", required=True, caseExact=True),
                    _ref("User"),
                    _attr("display", mutability="readOnly"),
                ],
            ),
            _attr("purpose", required=True),
            _attr("expiry_date", "dateTime", required=True),
            _attr("risk_class", required=True, canonicalValues=list(RISK_CLASSES)),
            _attr("permittedTools", multiValued=True),
            _attr("publicKey", required=True, caseExact=True),
            _attr("reviewPeriod"),
            _attr("confirmation_window"),
            *[
                _attr(name, "dateTime", **readonly)
                for name in AGENT_READONLY
                if name.endswith(("Op", "Since", "Confirmation", "Review", "deadline"))
            ],
            _attr("lifecycleStatus", **readonly),
            _attr("status_reason", **readonly),
            _attr("confirmedVersion", **readonly),
        ],
        "meta": _schema_meta(base, URN_AGENT),
    }


def core_schemas(base: str) -> list[dict[str, Any]]:
    """Core User en Group, beperkt tot de attributen die dit profiel gebruikt."""
    user = {
        "schemas": [URN_SCHEMA],
        "id": URN_USER,
        "name": "User",
        "attributes": [
            _attr("userName", required=True, uniqueness="server"),
            _attr("displayName"),
            _attr("userType"),
            _attr("externalId", caseExact=True),
            _attr("active", "boolean"),
            _attr(
                "groups",
                "complex",
                multiValued=True,
                mutability="readOnly",
                subAttributes=[
                    _attr("value", mutability="readOnly", caseExact=True),
                    _ref("Group"),
                    _attr("display", mutability="readOnly"),
                ],
            ),
        ],
        "meta": _schema_meta(base, URN_USER),
    }
    group = {
        "schemas": [URN_SCHEMA],
        "id": URN_GROUP,
        "name": "Group",
        "attributes": [
            _attr("displayName", required=True, uniqueness="server"),
            _attr("externalId", caseExact=True),
            _attr(
                "members",
                "complex",
                multiValued=True,
                subAttributes=[_attr("value", caseExact=True, mutability="immutable")],
            ),
        ],
        "meta": _schema_meta(base, URN_GROUP),
    }
    return [user, group]


def list_response(resources: list[dict[str, Any]]) -> dict[str, Any]:
    """Een volledige ListResponse zonder paginering (RFC 7644 §3.4.2, §4)."""
    return {
        "schemas": [URN_LIST],
        "totalResults": len(resources),
        "itemsPerPage": len(resources),
        "startIndex": 1,
        "Resources": resources,
    }


def resource_types(base: str) -> list[dict[str, Any]]:
    """ResourceTypes met de extensie op User; `basis` is de externe basis-URL."""
    location = f"{base}/scim/v2/ResourceTypes"
    return [
        {
            "schemas": [URN_RT],
            "id": "User",
            "name": "User",
            "endpoint": "/Users",
            "schema": URN_USER,
            "schemaExtensions": [{"schema": URN_AGENT, "required": False}],
            "meta": {"resourceType": "ResourceType", "location": f"{location}/User"},
        },
        {
            "schemas": [URN_RT],
            "id": "Group",
            "name": "Group",
            "endpoint": "/Groups",
            "schema": URN_GROUP,
            "meta": {"resourceType": "ResourceType", "location": f"{location}/Group"},
        },
    ]


def service_provider_config(base: str) -> dict[str, Any]:
    """ServiceProviderConfig volgens het profiel; `basis` is de externe basis-URL."""
    return {
        "schemas": [URN_SPC],
        "documentationUri": "https://github.com/oomny-nl/agent-lifecycle",
        "patch": {"supported": True},
        "bulk": {"supported": False, "maxOperations": 0, "maxPayloadSize": 0},
        "filter": {"supported": True, "maxResults": 200},
        "changePassword": {"supported": False},
        "sort": {"supported": False},
        "etag": {"supported": True},
        "authenticationSchemes": [
            {
                "type": "oauthbearertoken",
                "name": "Bearer token",
                "description": (
                    "Lokaal gegenereerd token per principal (bron, beheerder, poort, eigenaar)"
                ),
            }
        ],
        "meta": {
            "resourceType": "ServiceProviderConfig",
            "location": f"{base}/scim/v2/ServiceProviderConfig",
        },
    }
