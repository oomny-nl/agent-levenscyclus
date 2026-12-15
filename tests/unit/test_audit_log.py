"""Hashketen, anker en blokkeerstand van het logboek (ASI08, ASI10)."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from lifecycle.audit_log import chain_hash, read_anchor, verify_against_anchor
from lifecycle.clock import parse_timestamp
from lifecycle.registry.app import STEPS
from lifecycle.registry.storage import AuditLogError, Storage
from tests.unit.conftest import Registry

NOW = datetime(2026, 10, 17, tzinfo=UTC)


def _storage(tmp_path: Path) -> Storage:
    return Storage(
        tmp_path / "registry.db", tmp_path / "anchor" / "anchor.log", "http://registry.test"
    )


def _fill(storage: Storage, count: int = 3) -> None:
    for i in range(count):
        storage.log({"kind": "lifecycle", "event": f"step-{i}"}, NOW)


def _db(tmp_path: Path) -> sqlite3.Connection:
    return sqlite3.connect(tmp_path / "registry.db")


def test_tampering_visible(tmp_path: Path) -> None:
    storage = _storage(tmp_path)
    _fill(storage)
    records = storage.audit_log()
    anchor = read_anchor(tmp_path / "anchor" / "anchor.log")
    assert verify_against_anchor(records, anchor).intact
    records[1]["event"] = "iets anders"
    outcome = verify_against_anchor(records, anchor)
    assert (outcome.intact, outcome.error_record) == (False, 2)


def test_anchor_catches_omitted_tail(tmp_path: Path) -> None:
    storage = _storage(tmp_path)
    _fill(storage)
    anchor = read_anchor(tmp_path / "anchor" / "anchor.log")
    records = storage.audit_log()
    # Zonder anker zou een ingekorte keten intact lijken.
    outcome = verify_against_anchor(records[:-1], anchor)
    assert (outcome.intact, outcome.error_record) == (False, 3)
    assert not verify_against_anchor([], anchor).intact


def _hang_record_to(tmp_path: Path) -> None:
    """Correct gehasht record rechtstreeks in SQLite, zonder anker (crash of schrijftoegang)."""
    with _db(tmp_path) as db:
        previous = db.execute("SELECT hash FROM audit_log ORDER BY number DESC LIMIT 1").fetchone()[
            0
        ]
        record = {"kind": "lifecycle", "event": "appended", "timestamp": "2026-10-17"}
        db.execute(
            "INSERT INTO audit_log (record, previous, hash) VALUES (?, ?, ?)",
            (json.dumps(record, sort_keys=True), previous, chain_hash(previous, record)),
        )


def test_not_anchored_tail_counted(tmp_path: Path) -> None:
    storage = _storage(tmp_path)
    _fill(storage)
    _hang_record_to(tmp_path)
    outcome = verify_against_anchor(
        storage.audit_log(), read_anchor(tmp_path / "anchor" / "anchor.log")
    )
    assert (outcome.intact, outcome.not_anchored) == (True, 1)


def test_restart_denies_unanchored_tail(tmp_path: Path) -> None:
    storage = _storage(tmp_path)
    _fill(storage)
    storage.verify_at_start()
    _hang_record_to(tmp_path)
    restart = _storage(tmp_path)
    with pytest.raises(AuditLogError, match="niet verankerd"):
        restart.verify_at_start()
    # Het register verankert nooit zelf achteraf.
    assert len(read_anchor(tmp_path / "anchor" / "anchor.log") or []) == 3


def test_restart_denies_log_without_anchor(tmp_path: Path) -> None:
    storage = _storage(tmp_path)
    _fill(storage)
    (tmp_path / "anchor" / "anchor.log").write_text("", encoding="utf-8")
    with pytest.raises(AuditLogError, match="anker is leeg"):
        _storage(tmp_path).verify_at_start()


def test_anchor_error_blocks_appends(tmp_path: Path) -> None:
    storage = _storage(tmp_path)
    _fill(storage, 1)
    anchor = tmp_path / "anchor" / "anchor.log"
    anchor.unlink()
    anchor.mkdir()  # elke append faalt nu met een OSError
    with pytest.raises(AuditLogError, match="ankerwrite mislukt"):
        storage.log({"kind": "lifecycle", "event": "zonder anker"}, NOW)
    assert storage.blocked
    anchor.rmdir()
    # Ook als het anker weer schrijfbaar is, blijft het register dicht tot een herstart.
    with pytest.raises(AuditLogError, match="geblokkeerd"):
        storage.log({"kind": "lifecycle", "event": "na herstel"}, NOW)


def test_appended_record_blocks_next_append(tmp_path: Path) -> None:
    # Tijdens bedrijf: een correct gehasht record buiten het register om in SQLite gezet. De
    # volgende legitieme append mag daar niet op voortbouwen en het zo alsnog laten verankeren.
    storage = _storage(tmp_path)
    _fill(storage)
    _hang_record_to(tmp_path)
    with pytest.raises(AuditLogError, match="ketenkop"):
        storage.log({"kind": "lifecycle", "event": "legitiem"}, NOW)
    assert storage.blocked
    assert len(read_anchor(tmp_path / "anchor" / "anchor.log") or []) == 3


def test_gap_in_anchor_rejected(tmp_path: Path) -> None:
    # Voortgebouwd op een tussengevoegd record: het anker mist dan een nummer vóór zijn laatste.
    storage = _storage(tmp_path)
    _fill(storage, 4)
    anchor = tmp_path / "anchor" / "anchor.log"
    rules = anchor.read_text(encoding="utf-8").splitlines()
    anchor.write_text("\n".join(rules[:2] + rules[3:]) + "\n", encoding="utf-8")
    outcome = verify_against_anchor(storage.audit_log(), read_anchor(anchor))
    assert (outcome.intact, outcome.error_record) == (False, 3)


def _deny(db: sqlite3.Connection, *tasks: str) -> None:
    """Laat SQLite deze transactieopdrachten weigeren, zoals bij een volle schijf of lock."""

    def authorization(action: int, arg1: str | None, *_: object) -> int:
        if action == sqlite3.SQLITE_TRANSACTION and arg1 in tasks:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    db.set_authorizer(authorization)


def test_failed_commit_rolls_back_and_the_next_append_becomes_anchored(tmp_path: Path) -> None:
    storage = _storage(tmp_path)
    _fill(storage, 1)
    _deny(storage._db, "COMMIT")
    with pytest.raises(sqlite3.DatabaseError), storage.transaction():
        storage.log({"kind": "toolcall", "decision": "allowed"}, NOW)
    # Geen half open transactie en geen achtergebleven ankers: de toolcall bestaat niet.
    assert not storage._db.in_transaction
    assert storage.blocked is None
    assert [r["event"] for r in storage.audit_log()] == ["step-0"]
    storage._db.set_authorizer(None)
    # Een append buiten een transactie (zoals `POST /logboek`) wordt weer direct verankerd.
    storage.log({"kind": "lifecycle", "event": "daarna"}, NOW)
    anchor = read_anchor(tmp_path / "anchor" / "anchor.log")
    assert [number for number, _ in anchor or []] == [1, 2]
    outcome = verify_against_anchor(storage.audit_log(), anchor)
    assert (outcome.intact, outcome.not_anchored) == (True, 0)


def test_transaction_that_not_back_too_roles_is_blocks_the_audit_log(tmp_path: Path) -> None:
    storage = _storage(tmp_path)
    _fill(storage, 1)
    _deny(storage._db, "COMMIT", "ROLLBACK")
    with pytest.raises(sqlite3.DatabaseError) as info, storage.transaction():
        storage.log({"kind": "toolcall", "decision": "allowed"}, NOW)
    assert storage._db.in_transaction
    assert storage.blocked
    assert any("weigert verdere appends" in n for n in info.value.__notes__)
    # Niets belandt nog in de open transactie: niet als append, niet als nieuwe transactie.
    with pytest.raises(AuditLogError, match="geblokkeerd"):
        storage.log({"kind": "lifecycle", "event": "erachteraan"}, NOW)
    with pytest.raises(AuditLogError, match="weigert verdere appends"), storage.transaction():
        pytest.fail("een nieuwe transactie mag niet in de open transactie beginnen")
    assert len(read_anchor(tmp_path / "anchor" / "anchor.log") or []) == 1


async def test_after_one_failed_commit_goes_the_next_request_durable(
    registry: Registry,
) -> None:
    storage = registry.service.storage
    _deny(storage._db, "COMMIT")
    with pytest.raises(sqlite3.DatabaseError):
        await registry.request("POST", "/scim/v2/Users", "source", {"userName": "failed"})
    assert registry.service.storage.all("User") == []
    storage._db.set_authorizer(None)
    await registry.human("lukt")
    records = storage.audit_log()
    assert [r["resource"] for r in records if r["kind"] == "scim"] == ["User lukt"]
    anchor = read_anchor(registry.service.cfg.anchor_path)
    assert (anchor or [])[-1] == (records[-1]["number"], records[-1]["hash"])


@pytest.mark.parametrize("field_name", ["timestamp", "number", "previous", "hash"])
def test_log_denies_fields_that_the_audit_log_itself_zet(tmp_path: Path, field_name: str) -> None:
    storage = _storage(tmp_path)
    with pytest.raises(ValueError, match=field_name):
        storage.log({"kind": "lifecycle", field_name: "van de client"}, NOW)
    assert storage.audit_log() == []


def _toolcall(agent_id: str | None, /, **mismatch: Any) -> dict[str, Any]:
    return {
        "kind": "toolcall",
        "agent": agent_id,
        "agent_name": "agent-x",
        "owner_name": None,
        "tool": "read_case",
        "case_id": "2026-0142",
        "decision": "denied",
        "reason": "tool_not_allowed",
        "explanation": None,
        "checks": {
            "assertion": "ok",
            "lifecycle": "ok",
            "tool": "denied",
            "relationship": "not_executed",
            "audit_log": "ok",
        },
        "record_version": None,
        "jti": None,
        **mismatch,
    }


def _tool_records(registry: Registry) -> list[dict[str, Any]]:
    return [r for r in registry.service.storage.audit_log() if r["kind"] == "toolcall"]


@pytest.mark.parametrize(
    "mismatch",
    [
        {"timestamp": "2000-01-01T00:00:00Z"},
        {"number": 1},
        {"hash": "0" * 64},
        {"extra": "x"},
        {"kind": "scim"},
        {"tool": None},
        {"agent": 5},
        {"decision": "misschien"},
        {"checks": {"assertion": "ok"}},
        {"checks": dict.fromkeys(("assertion", "lifecycle", "tool", "relationship"), "ok")},
        {"checks": dict.fromkeys(STEPS, "prima")},
        {"decision": "allowed"},
    ],
)
async def test_toolcall_record_outside_schema_denied(
    registry: Registry, mismatch: dict[str, Any]
) -> None:
    reply = await registry.request("POST", "/audit_log", "gateway", _toolcall(None, **mismatch))
    assert reply.status_code == 400, reply.text
    assert _tool_records(registry) == []


async def test_toolcall_timestamp_comes_of_the_registry(registry: Registry) -> None:
    reply = await registry.request("POST", "/audit_log", "gateway", _toolcall(None))
    assert reply.status_code == 201, reply.text
    [record] = _tool_records(registry)
    assert record["timestamp"] == reply.json()["timestamp"]
    assert parse_timestamp(record["timestamp"]) <= registry.service.clock.now()


async def test_rejected_admission_records_audit_step_denied_fixed(registry: Registry) -> None:
    agent = await registry.agent(await registry.human("kees"))
    body = _toolcall(
        agent,
        decision="allowed",
        reason=None,
        checks=dict.fromkeys(STEPS, "ok"),
        record_version='W/"0"',
    )
    reply = await registry.request("POST", "/audit_log", "gateway", body)
    assert reply.status_code == 409, reply.text
    [record] = _tool_records(registry)
    assert record == reply.json()
    assert (record["decision"], record["reason"], record["explanation"]) == (
        "denied",
        "state_changed",
        "recordversie verouderd",
    )
    assert record["checks"] == {**dict.fromkeys(STEPS, "ok"), "audit_log": "denied"}
