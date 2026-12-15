"""De OpenFGA-adapter met de echte SDK: elke transportfout wordt `FgaFout` (fail closed)."""

from __future__ import annotations

import socket
from typing import Any

import aiohttp
import pytest

from lifecycle.fga import Fga, FgaError, FgaIds, Tuple, care_store
from tests.unit.conftest import FakeFga

IDS = FgaIds("01ARZ3NDEKTSV4RRFFQ69G5FAV", "01ARZ3NDEKTSV4RRFFQ69G5FAW")


def _closed_gateway() -> str:
    """URL van een poort waar niemand luistert: de verbinding wordt geweigerd."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        gateway = s.getsockname()[1]
    return f"http://127.0.0.1:{gateway}"


async def test_denied_connection_becomes_fga_error() -> None:
    url = _closed_gateway()
    fga = Fga(url, "key", IDS)
    with pytest.raises(FgaError, match="check mislukt"):
        await fga.check("agent:a", "allowed", "tool:read_case")
    with pytest.raises(FgaError, match="read mislukt"):
        await fga.read("case:2026-0142")
    with pytest.raises(FgaError, match="read mislukt"):
        await fga.read_everything()
    with pytest.raises(FgaError, match="write mislukt"):
        await fga.remove({Tuple("user:x", "member", "team:t")})
    with pytest.raises(FgaError, match="store of model"):
        await care_store(url, "key", "lifecycle", {})


@pytest.mark.parametrize(
    "error", [TimeoutError(), aiohttp.ServerTimeoutError(), aiohttp.ServerDisconnectedError()]
)
async def test_timeout_and_broken_connection_become_fga_error(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    # De HTTP-grens van de SDK: aiohttp zelf.
    async def fail(*_: Any, **__: Any) -> None:
        raise error

    monkeypatch.setattr(aiohttp.ClientSession, "_request", fail)
    with pytest.raises(FgaError, match="check mislukt"):
        await Fga("http://openfga.invalid", "key", IDS).check("agent:a", "allowed", "tool:x")


async def test_synchronization_above_maxtuplesperwrite_in_batches() -> None:
    fga = FakeFga()
    desired = {Tuple("user:x", "member", f"team:t{i:03}") for i in range(250)}
    assert await fga.synchronize_subject("user:x", "team", desired)
    assert fga.tuples == desired
    assert await fga.synchronize_subject("user:x", "team", set())
    assert fga.tuples == set()


async def test_new_condition_op_same_tuple_first_gone_then_added() -> None:
    # OpenFGA weigert dezelfde sleutel in deletes en writes van één request.
    fga = FakeFga()
    fga.tuples = {Tuple("agent:a", "agent", "user:m", "2026-11-01T00:00:00.000Z")}
    new = {Tuple("agent:a", "agent", "user:m", "2027-01-01T00:00:00.000Z")}
    assert await fga.synchronize_subject("agent:a", "user", new)
    assert fga.tuples == new
