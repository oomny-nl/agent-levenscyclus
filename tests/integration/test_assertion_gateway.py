"""Assertie en poortgrenzen tegen de draaiende poort (NHI2, NHI4, NHI9, misvormde verzoeken)."""

from __future__ import annotations

import json
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import jwt
import pytest

from lifecycle.assertion import ALG, KeyPair
from tests.integration.conftest import CONFIG_VALUE, Chain, raw

pytestmark = pytest.mark.integration

CASE_ID = "2026-0142"
TOOLCALL = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "tools/call",
    "params": {"name": "read_case", "arguments": {"case_id": CASE_ID}},
}


def _jwt(pair: KeyPair, sub: str, **claims: Any) -> str:
    """Handgemaakte assertie: standaardclaims, te overschrijven per test."""
    now = int(time.time())
    base = {
        "iss": sub,
        "sub": sub,
        "aud": CONFIG_VALUE.gateway_url,
        "iat": now,
        "exp": now + 60,
        "jti": secrets.token_urlsafe(24),
    }
    return jwt.encode({**base, **claims}, pair.private, algorithm=ALG, headers={"typ": "JWT"})


def test_reused_assertion(chain: Chain) -> None:
    agent = chain.active_agent()
    assertion = agent.pair.assertion(agent.id, CONFIG_VALUE.gateway_url)
    assert chain.toolcall(agent, "read_case", CASE_ID, assertion=assertion).status == 200
    second = chain.toolcall(agent, "read_case", CASE_ID, assertion=assertion)
    assert (second.status, second.code) == (401, "assertion_reused")
    [allowed] = chain.tool_records(agent)
    assert allowed["decision"] == "allowed"
    # De weigering staat in het logboek, maar niet op naam: een niet geverifieerde assertie
    # wordt aan niemand toegeschreven.
    last = [r for r in chain.admin.audit_log() if r["kind"] == "toolcall"][-1]
    assert (last["agent"], last["reason"]) == (None, "assertion_reused")


def test_concurrent_same_assertion(chain: Chain) -> None:
    agent = chain.active_agent()
    head = f"Bearer {agent.pair.assertion(agent.id, CONFIG_VALUE.gateway_url)}"
    with ThreadPoolExecutor(max_workers=8) as pool:
        replies = list(pool.map(lambda _: raw(TOOLCALL, head), range(8)))
    statuses = sorted((a.status, a.code) for a in replies)
    assert statuses == [(200, None)] + [(401, "assertion_reused")] * 7


def test_expired_assertion(chain: Chain) -> None:
    agent = chain.active_agent()
    now = int(time.time())
    expired = _jwt(agent.pair, agent.id, iat=now - 120, exp=now - 60)
    reply = chain.toolcall(agent, "read_case", CASE_ID, assertion=expired)
    assert (reply.status, reply.code) == (401, "assertion_expired")
    too_lang = _jwt(agent.pair, agent.id, exp=now + 3600)
    reply = chain.toolcall(agent, "read_case", CASE_ID, assertion=too_lang)
    assert (reply.status, reply.code) == (401, "assertion_invalid")


def test_assertion_with_other_key(chain: Chain) -> None:
    agent_a = chain.active_agent()
    agent_b = chain.active_agent()
    # Agent B tekent een assertie die zegt dat hij agent A is.
    false_value = _jwt(agent_b.pair, agent_a.id)
    reply = chain.toolcall(agent_a, "read_case", CASE_ID, assertion=false_value)
    assert (reply.status, reply.code) == (401, "assertion_invalid")
    foreign = _jwt(KeyPair.new(), agent_a.id)
    reply = chain.toolcall(agent_a, "read_case", CASE_ID, assertion=foreign)
    assert (reply.status, reply.code) == (401, "assertion_invalid")


def test_assertion_of_unknown_of_human(chain: Chain) -> None:
    pair = KeyPair.new()
    unknown = raw(TOOLCALL, f"Bearer {_jwt(pair, 'unknown-' + secrets.token_hex(4))}")
    assert (unknown.status, unknown.code) == (401, "agent_unknown")
    human = chain.human()
    as_human = raw(TOOLCALL, f"Bearer {_jwt(pair, human)}")
    assert (as_human.status, as_human.code) == (401, "agent_unknown")


def test_malformed_request(chain: Chain) -> None:
    without = raw(TOOLCALL, None)
    assert (without.status, without.code) == (401, "assertion_missing")
    garbage = raw(b"\x00{invalid-json", None)
    assert (garbage.status, garbage.code) == (401, "assertion_missing")
    unreadable = raw(b"{]", "Bearer geen.jwt.token")
    assert (unreadable.status, unreadable.code) == (401, "assertion_invalid")
    large = json.dumps({**TOOLCALL, "opvulling": "x" * (65 * 1024)}).encode()
    too_large = raw(large, None)
    assert too_large.status == 413
    # De poort leeft nog en verwerkt een normaal verzoek.
    agent = chain.active_agent()
    assert chain.toolcall(agent, "read_case", CASE_ID).status == 200
