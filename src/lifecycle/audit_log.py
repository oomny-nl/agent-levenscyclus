"""Hashketen van het logboek: berekenen, verankeren en controleren.

Elk record bevat de hash van het vorige (SHA-256 over `vorige || canonieke JSON`). Wijzigen of
weglaten van een record breekt de keten. Het anker (nummer en hash per record, op een apart
volume) vangt ook het weglaten van staartrecords en een geleegde tabel. Tamper-evident, niet
tamper-proof: wie log en anker kan herschrijven, kan beide aanpassen.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

GENESIS = "0" * 64
TECHNICAL = ("number", "previous", "hash")


def canonical(record: dict[str, Any]) -> str:
    """Canonieke JSON van een record (gesorteerde sleutels, geen witruimte)."""
    return json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def chain_hash(previous: str, record: dict[str, Any]) -> str:
    """Hash van een logboekrecord, gekoppeld aan de vorige hash."""
    return hashlib.sha256((previous + canonical(record)).encode()).hexdigest()


def verify_chain(records: list[dict[str, Any]]) -> tuple[bool, int | None]:
    """Controleer de hashketen.

    Args:
        records: Records in volgorde, elk met `nr`, `vorige`, `hash` en de inhoud.

    Returns:
        (True, None) als de keten intact is, anders (False, nummer van het eerste foute record).
    """
    previous = GENESIS
    for record in records:
        content = {k: v for k, v in record.items() if k not in TECHNICAL}
        if record["previous"] != previous or chain_hash(previous, content) != record["hash"]:
            return False, record["number"]
        previous = record["hash"]
    return True, None


def read_anchor(path: Path) -> list[tuple[int, str]] | None:
    """Ankerregels (nummer, hash); None als het bestand ontbreekt."""
    if not path.exists():
        return None
    rules = []
    for rule in path.read_text(encoding="utf-8").splitlines():
        if not rule.strip():
            continue
        number, h = rule.split()
        rules.append((int(number), h))
    return rules


@dataclass(frozen=True)
class ChainCheck:
    """Uitkomst van de controle van keten en anker.

    Attributes:
        intact: True als keten en anker kloppen.
        reden: `intact` of de reden van afkeuring.
        error_record: Nummer van het eerste foute record, als de keten breekt.
        not_anchored: Aantal records na het laatste anker (hoogstens 1 bij een crash tussen
            commit en ankerwrite; meer is in productie een incident).
    """

    intact: bool
    reason: str
    error_record: int | None = None
    not_anchored: int = 0


def _anchor_mismatch(
    records: list[dict[str, Any]], anchor: list[tuple[int, str]]
) -> ChainCheck | None:
    hashes = {r["number"]: r["hash"] for r in records}
    for number, h in anchor:
        if number not in hashes:
            return ChainCheck(
                False, f"record {number} staat in het anker maar ontbreekt in het log", number
            )
        if hashes[number] != h:
            return ChainCheck(False, f"record {number} wijkt af van het anker", number)
    # Elk record tot en met het laatste anker moet zelf verankerd zijn: een tussengevoegd,
    # correct gehasht record waar later een legitiem record op voortbouwde, valt anders weg.
    anchored = {number for number, _ in anchor}
    last = anchor[-1][0]
    for record in records:
        if record["number"] <= last and record["number"] not in anchored:
            number = record["number"]
            reason = f"record {number} staat vóór het laatste anker maar is niet verankerd"
            return ChainCheck(False, reason, number)
    return None


def verify_against_anchor(
    records: list[dict[str, Any]], anchor: list[tuple[int, str]] | None
) -> ChainCheck:
    """Controleer keten én anker.

    Een log zonder anker is geen bewijs en wordt afgekeurd; alleen een lege omgeving zonder
    records en zonder anker geldt als intact.
    """
    if not records and not anchor:
        return ChainCheck(True, "intact")
    if not anchor:
        return ChainCheck(False, "anker ontbreekt of is leeg; het log is niet te verifiëren")
    intact, error = verify_chain(records)
    if not intact:
        return ChainCheck(False, f"keten gebroken bij record {error}", error)
    mismatch = _anchor_mismatch(records, anchor)
    if mismatch is not None:
        return mismatch
    last_anchor = anchor[-1][0]
    tail = [r["number"] for r in records if r["number"] > last_anchor]
    if tail:
        return ChainCheck(
            True, f"intact; {len(tail)} record(s) na het anker niet verankerd", None, len(tail)
        )
    return ChainCheck(True, "intact")
