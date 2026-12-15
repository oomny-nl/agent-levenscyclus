"""Verlies van de OpenFGA-store door een herstart van de in-memory datastore (ASI08).

Twee fasen, door `make integratie` rond een `docker compose restart openfga` gedraaid:

- `STORE_LOSS_PHASE=voor`: een actieve agent doet een toolcall; id, sleutel en store-id gaan naar
  het volume `/trial` (alleen in de testcontainer).
- `STORE_LOSS_PHASE=na`: de eerste toolcall na de herstart moet slagen zonder handmatige actie.

Een `DELETE /stores/{id}` is geen goede nabootsing: OpenFGA verwijdert zacht en blijft checks op
het oude store-id beantwoorden (gemeten met v1.22.0), zodat niemand het verlies opmerkt.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from lifecycle.assertion import KeyPair
from tests.integration.conftest import Chain, TrialAgent

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("STORE_LOSS_PHASE") not in {"before", "after"},
        reason="draait alleen in de storeverliesfasen van make integratie",
    ),
]

CASE_ID = "2026-0142"
STATE = Path("/trial/store_loss.json")


def test_store_loss_preparation(chain: Chain) -> None:
    if os.environ["STORE_LOSS_PHASE"] != "before":
        pytest.skip("alleen in fase voor")
    agent = chain.active_agent()
    assert chain.toolcall(agent, "read_case", CASE_ID).status == 200
    STATE.write_text(
        json.dumps(
            {
                "id": agent.id,
                "name": agent.name,
                "owner": agent.owner,
                "pem": agent.pair.pem().decode(),
                "store_id": chain.admin.openfga()["store_id"],
            }
        ),
        encoding="utf-8",
    )


def test_openfga_store_loss_restored(chain: Chain) -> None:
    if os.environ["STORE_LOSS_PHASE"] != "after":
        pytest.skip("alleen in fase na")
    state = json.loads(STATE.read_text(encoding="utf-8"))
    pair = KeyPair.out_pem(state["pem"].encode())
    agent = TrialAgent(state["id"], state["name"], state["owner"], pair)
    # Eerste aanraking van OpenFGA na de herstart: de poort krijgt `store_id_not_found`, vraagt
    # het register om de id's (dat maakt store en model opnieuw en herbouwt zijn tuples) en
    # schrijft haar dossierrelaties opnieuw.
    reply = chain.toolcall(agent, "read_case", CASE_ID)
    assert reply.status == 200, reply.text
    assert chain.admin.openfga()["store_id"] != state["store_id"]
    assert chain.admin.relationship_check(agent.id, CASE_ID)["allowed"] is True
    record = chain.tool_records(agent)[-1]
    assert (record["decision"], record["checks"]["relationship"]) == ("allowed", "ok")
