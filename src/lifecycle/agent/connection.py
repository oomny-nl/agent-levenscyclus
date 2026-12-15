"""MCP-verbinding van de agent met per verzoek een verse, kortlevende assertie (ONTWERP §4.4).

De agent kent zijn SCIM-id en zijn privésleutel en niets anders: geen token voor het register,
geen route naar OpenFGA. Elk HTTP-verzoek naar de poort draagt één eigen ES256-assertie met een
unieke `jti`; de poort accepteert elke `jti` één keer.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import httpx2
from mcp.client.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError

from lifecycle.assertion import KeyPair

_CODE = re.compile(r'error="([^"]*)"')
_REASON = re.compile(r'error_description="([^"]*)"')


@dataclass(frozen=True)
class Denial:
    """Een HTTP-weigering van de poort, uit de `WWW-Authenticate`-kop.

    Attributes:
        status: HTTP-status (401 of 403, 503 bij storing).
        code: Machineleesbare reden (`missing_relationship`, `agent_deactivated`, ...).
        reden: Toelichting.
    """

    status: int
    code: str
    reason: str

    @classmethod
    def out_reply(cls, reply: httpx2.Response) -> Denial:
        """Lees code en toelichting uit de `WWW-Authenticate`-challenge (de body is een stream)."""
        challenge = reply.headers.get("www-authenticate", "")
        code = _CODE.search(challenge)
        reason = _REASON.search(challenge)
        if code is None:
            return cls(reply.status_code, "unknown", "HTTP-weigering zonder toelichting")
        return cls(reply.status_code, code.group(1), reason.group(1) if reason else "")


@dataclass
class AgentAuth(httpx2.Auth):
    """httpx2-authenticatie: zet op elk verzoek een verse assertie als Bearer.

    Attributes:
        sleutelpaar: Privésleutel van de agent.
        sub: SCIM-id van de agent.
        aud: Canonieke URL van de poort.
        geldigheid: Levensduur van de assertie in seconden.
    """

    key_pair: KeyPair
    sub: str
    aud: str
    validity: int = 60
    requires_request_body = True
    last_denial: Denial | None = field(default=None, init=False)
    last_method: str | None = field(default=None, init=False)

    def auth_flow(self, request: httpx2.Request) -> Generator[httpx2.Request, httpx2.Response]:
        """Voeg de assertie toe en onthoud een eventuele weigering."""
        self.last_method = None
        if request.content:
            try:
                self.last_method = json.loads(request.content).get("method")
            except (ValueError, AttributeError):
                self.last_method = None
        request.headers["Authorization"] = (
            f"Bearer {self.key_pair.assertion(self.sub, self.aud, self.validity)}"
        )
        reply = yield request
        if reply.status_code >= 400:
            self.last_denial = Denial.out_reply(reply)


def denial_in(error: BaseException) -> bool:
    """Of een (eventueel geneste) uitzondering een MCP-fout is, zoals een geweigerde initialize."""
    if isinstance(error, MCPError):
        return True
    if isinstance(error, BaseExceptionGroup):
        return error.subgroup(MCPError) is not None
    return False


@asynccontextmanager
async def connect(gateway_url: str, auth: AgentAuth) -> AsyncGenerator[Client]:
    """Open een MCP-sessie met de poort als deze agent.

    De `initialize` ondergaat al de controles op assertie en levenscyclus; een geweigerde agent
    komt niet eens tot een sessie. De weigering staat dan in `auth.last_denial`.

    Args:
        gateway_url: Canonieke URL van de poort (verbinding én `aud`).
        auth: Authenticatie van de agent.
    """
    async with (
        httpx2.AsyncClient(auth=auth, timeout=30) as http,
        Client(streamable_http_client(gateway_url, http_client=http)) as client,
    ):
        yield client
