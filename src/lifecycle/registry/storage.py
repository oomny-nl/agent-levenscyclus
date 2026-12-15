"""SQLite-opslag van het register: SCIM-resources, tokens en het geketende logboek."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from lifecycle.audit_log import (
    GENESIS,
    ChainCheck,
    chain_hash,
    read_anchor,
    verify_against_anchor,
)
from lifecycle.clock import iso
from lifecycle.registry.scim import ScimError, is_agent

SCHEMA = """
CREATE TABLE IF NOT EXISTS resources (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, key TEXT UNIQUE,
    content TEXT NOT NULL, version INTEGER NOT NULL, created TEXT NOT NULL, changed TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tokens (
    hash TEXT PRIMARY KEY, principal TEXT NOT NULL, subject TEXT
);
CREATE TABLE IF NOT EXISTS audit_log (
    number INTEGER PRIMARY KEY, record TEXT NOT NULL, previous TEXT NOT NULL, hash TEXT NOT NULL
);
"""


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class AuditLogError(Exception):
    """Het logboek kan niet veilig worden aangevuld (ankerfout of blokkeerstand)."""


class Storage:
    """Eén SQLite-verbinding; het register draait als één proces met één asyncio-lock.

    Args:
        pad: Databasebestand.
        anker: Ankerbestand op een apart volume.
        base_url: Externe basis-URL voor `meta.location`.
    """

    def __init__(self, path: Path, anchor: Path | None, base_url: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._anchor = anchor
        if anchor is not None:
            anchor.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=10)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)
        self.base_url = base_url
        self.blocked: str | None = None
        self._queue: list[tuple[int, str]] = []
        self._in_transaction = False  # alleen `transactie()` opent en sluit transacties
        last_anchor = read_anchor(anchor) if anchor is not None else None
        # Kop van de keten volgens het anker: het laatste record dat dit register zelf verankerde.
        self._head: tuple[int, str] | None = last_anchor[-1] if last_anchor else None

    @contextmanager
    def transaction(self) -> Generator[None]:
        """Eén SQLite-transactie; genest hergebruikt de buitenste.

        Logrecords binnen de transactie worden pas na de commit verankerd; de aanroeper krijgt
        pas succes als commit én ankerwrite zijn geslaagd (ONTWERP §4.6). Een fout, ook een
        mislukte commit, rolt de transactie terug en laat haar logrecords vallen.
        """
        if self._in_transaction:
            yield
            return
        self._require_no_open_transaction()
        self._db.execute("BEGIN IMMEDIATE")
        self._in_transaction = True
        try:
            yield
            self._db.execute("COMMIT")
        except BaseException as error:
            self._role_back(error)
            raise
        finally:
            self._in_transaction = False
        self._anchor_record_queue()

    def _role_back(self, error: BaseException) -> None:
        """Rol een open transactie terug; lukt dat niet, dan blokkeert het logboek."""
        self._queue.clear()
        if not self._db.in_transaction:
            return
        try:
            self._db.execute("ROLLBACK")
        except sqlite3.Error as rollback_error:
            self.blocked = f"rollback na {type(error).__name__} mislukt: {rollback_error}"
            error.add_note(f"{self.blocked}; het register weigert verdere appends tot herstart")

    def _require_no_open_transaction(self) -> None:
        """Weiger te schrijven op een verbinding die nog in een niet afgesloten transactie staat.

        Anders zou een volgende wijziging of logrecord in die transactie belanden: niet
        gecommit en niet verankerd, terwijl de aanroeper succes krijgt.
        """
        if self._db.in_transaction:
            self.blocked = self.blocked or "databaseverbinding staat nog in een transactie"
            raise AuditLogError(
                f"{self.blocked}; het register weigert verdere appends tot herstart"
            )

    # Resources --------------------------------------------------------------------------------

    @staticmethod
    def _key(kind: str, resource: dict[str, Any]) -> str | None:
        if kind == "User":
            return f"user:{str(resource['userName']).lower()}"
        return f"group:{str(resource['displayName']).lower()}"

    def _meta(self, kind: str, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "resourceType": kind,
            "created": row["created"],
            "lastModified": row["changed"],
            "location": f"{self.base_url}/scim/v2/{kind}s/{row['id']}",
            "version": f'W/"{row["version"]}"',
        }

    def _row_to_resource(self, row: sqlite3.Row) -> dict[str, Any]:
        resource = json.loads(row["content"])
        resource["id"] = row["id"]
        resource["meta"] = self._meta(row["kind"], row)
        return resource

    def fetch(self, kind: str, id_: str) -> dict[str, Any] | None:
        """Eén resource, of None."""
        row = self._db.execute(
            "SELECT * FROM resources WHERE id = ? AND kind = ?", (id_, kind)
        ).fetchone()
        return self._row_to_resource(row) if row else None

    def all(self, kind: str) -> list[dict[str, Any]]:
        """Alle resources van een soort, op aanmaakvolgorde."""
        rows = self._db.execute(
            "SELECT * FROM resources WHERE kind = ? ORDER BY created, id", (kind,)
        ).fetchall()
        return [self._row_to_resource(r) for r in rows]

    def agents(self) -> list[dict[str, Any]]:
        """Alle agents."""
        return [u for u in self.all("User") if is_agent(u)]

    def create(self, kind: str, resource: dict[str, Any], now: str) -> dict[str, Any]:
        """Sla een nieuwe resource op met servergegenereerde id en meta.

        Raises:
            ScimFout: `409 uniqueness` bij een bestaande userName of displayName.
        """
        id_ = str(uuid.uuid4())
        content = {k: v for k, v in resource.items() if k not in ("id", "meta")}
        try:
            self._db.execute(
                "INSERT INTO resources (id, kind, key, content, version, created, changed)"
                " VALUES (?, ?, ?, ?, 1, ?, ?)",
                (id_, kind, self._key(kind, resource), json.dumps(content), now, now),
            )
        except sqlite3.IntegrityError as error:
            raise ScimError(409, f"{kind} met deze naam bestaat al", "uniqueness") from error
        return self._must_exist(kind, id_)

    def replace(self, kind: str, id_: str, resource: dict[str, Any], now: str) -> dict[str, Any]:
        """Vervang de inhoud van een bestaande resource en verhoog de versie."""
        content = {k: v for k, v in resource.items() if k not in ("id", "meta")}
        try:
            self._db.execute(
                "UPDATE resources SET key = ?, content = ?, version = version + 1, changed = ?"
                " WHERE id = ? AND kind = ?",
                (self._key(kind, resource), json.dumps(content), now, id_, kind),
            )
        except sqlite3.IntegrityError as error:
            raise ScimError(409, f"{kind} met deze naam bestaat al", "uniqueness") from error
        return self._must_exist(kind, id_)

    def _must_exist(self, kind: str, id_: str) -> dict[str, Any]:
        saved = self.fetch(kind, id_)
        if saved is None:
            raise RuntimeError(f"{kind} {id_} is zojuist geschreven maar niet terug te lezen")
        return saved

    def remove(self, kind: str, id_: str) -> bool:
        """Verwijder een resource; True als er iets weg is."""
        cursor = self._db.execute("DELETE FROM resources WHERE id = ? AND kind = ?", (id_, kind))
        return cursor.rowcount == 1

    # Tokens -----------------------------------------------------------------------------------

    def token_before(self, principal: str, subject: str | None, path: Path) -> str:
        """Lever het token van een principal; maak het aan als bestand én hash ontbreken.

        Het bestand in de geheimenmap is wat de client leest; de hash in de database is wat het
        register controleert. Bestaat het bestand al (herstart), dan wordt dat hergebruikt.
        """
        if path.exists():
            token = path.read_text(encoding="utf-8").strip()
        else:
            token = secrets.token_urlsafe(32)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(token, encoding="utf-8")
            os.chmod(path, 0o600)
        self._db.execute(
            "INSERT OR REPLACE INTO tokens (hash, principal, subject) VALUES (?, ?, ?)",
            (_hash(token), principal, subject),
        )
        return token

    def revoke_token_in(self, subject: str) -> None:
        """Verwijder de tokens van een eigenaar (bij verwijdering van de gebruiker)."""
        self._db.execute("DELETE FROM tokens WHERE subject = ?", (subject,))

    def principal_of(self, token: str) -> tuple[str, str | None] | None:
        """(principal, subject) bij een token, of None."""
        row = self._db.execute(
            "SELECT principal, subject FROM tokens WHERE hash = ?", (_hash(token),)
        ).fetchone()
        return (row["principal"], row["subject"]) if row else None

    # Logboek ----------------------------------------------------------------------------------

    def log(self, record: dict[str, Any], timestamp: Any) -> dict[str, Any]:
        """Voeg een record toe aan de hashketen en veranker het.

        Args:
            record: Inhoud (zonder `tijd`, `nr`, `vorige`, `hash`).
            tijd: Registertijd (datetime).

        Raises:
            LogboekFout: In de blokkeerstand, of als de ankerwrite mislukt (zet de blokkeerstand).
            ValueError: Als het record een veld bevat dat het logboek zelf zet.
        """
        reserved = sorted({"timestamp", "number", "previous", "hash"} & set(record))
        if reserved:
            raise ValueError(f"het logboek zet {reserved} zelf; laat ze weg uit het record")
        if self.blocked:
            raise AuditLogError(f"logboek geblokkeerd: {self.blocked}")
        if not self._in_transaction:
            self._require_no_open_transaction()
        record = {"timestamp": iso(timestamp), **record}
        last = self._db.execute(
            "SELECT number, hash FROM audit_log ORDER BY number DESC LIMIT 1"
        ).fetchone()
        self._verify_head((last["number"], last["hash"]) if last else None)
        previous = last["hash"] if last else GENESIS
        h = chain_hash(previous, record)
        cursor = self._db.execute(
            "INSERT INTO audit_log (record, previous, hash) VALUES (?, ?, ?)",
            (json.dumps(record, ensure_ascii=False, sort_keys=True), previous, h),
        )
        number = int(cursor.lastrowid or 0)
        self._queue.append((number, h))
        if not self._in_transaction:
            self._anchor_record_queue()
        return {"number": number, **record, "previous": previous, "hash": h}

    def _verify_head(self, last: tuple[int, str] | None) -> None:
        """Weiger een append als de database een ander laatste record heeft dan verwacht.

        Verwacht is het laatst gelogde record van de lopende transactie, anders het laatst
        verankerde. Een record dat buiten het register om is toegevoegd, blokkeert het logboek.
        """
        expected = self._queue[-1] if self._queue else self._head
        if last != expected:
            self.blocked = f"ketenkop {last} wijkt af van het verwachte record {expected}"
            raise AuditLogError(
                f"{self.blocked}; het register weigert verdere appends tot herstart"
            )

    def _anchor_record_queue(self) -> None:
        """Schrijf de ankers van alle zojuist gecommitte records met één fsync."""
        rules, self._queue = self._queue, []
        if not rules:
            return
        if self._anchor is None:
            self._head = rules[-1]
            return
        try:
            with self._anchor.open("a", encoding="utf-8") as file:
                file.writelines(f"{number} {h}\n" for number, h in rules)
                file.flush()
                os.fsync(file.fileno())
            self._head = rules[-1]
        except OSError as error:
            self.blocked = str(error)
            raise AuditLogError(
                f"ankerwrite mislukt ({error}); het register weigert verdere appends tot herstart"
            ) from error

    def verify_at_start(self) -> ChainCheck:
        """Controleer keten en anker vóór het register verzoeken aanneemt.

        Elke afwijking weigert te starten, ook een niet-verankerde staart: de keten kan een crash
        tussen commit en ankerwrite niet onderscheiden van een correct gehasht, aangehangen record
        (ONTWERP §4.6). Het register verankert daarom nooit zelf achteraf.

        Raises:
            LogboekFout: Als keten of anker niet kloppen of records niet verankerd zijn.
        """
        records = self.audit_log()
        anchor = read_anchor(self._anchor) if self._anchor is not None else None
        if self._anchor is not None and records and not anchor:
            raise AuditLogError("logboek heeft records maar het anker is leeg; niet te verifiëren")
        outcome = verify_against_anchor(records, anchor) if anchor else ChainCheck(True, "intact")
        if not outcome.intact:
            raise AuditLogError(f"logboek bij start niet intact: {outcome.reason}")
        if outcome.not_anchored:
            raise AuditLogError(
                f"{outcome.not_anchored} logboekrecord(s) niet verankerd; het register start "
                "niet tot een beheerder de staart heeft beoordeeld (ONTWERP §4.6)"
            )
        self._head = (records[-1]["number"], records[-1]["hash"]) if records else None
        return outcome

    def audit_log(self) -> list[dict[str, Any]]:
        """Alle records in volgorde."""
        rows = self._db.execute("SELECT * FROM audit_log ORDER BY number").fetchall()
        return [
            {
                "number": r["number"],
                **json.loads(r["record"]),
                "previous": r["previous"],
                "hash": r["hash"],
            }
            for r in rows
        ]
