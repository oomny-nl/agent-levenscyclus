"""De poort: MCP-server (streamable HTTP) achter een ASGI-middleware die elke toolcall toetst.

Tools: `read_case(dossier)` en `add_note(dossier, tekst)`. Een besluit vastleggen is
geen tool: dat blijft een menselijke handeling. `GET /cases/{nr}/notes` (beheerderstoken)
dient de neveneffectcontrole in demo en tests.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

import uvicorn
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from lifecycle.clock import iso
from lifecycle.config import Settings
from lifecycle.fga import Fga, FgaError, FgaIds
from lifecycle.gateway.access import Access, Agent, Decision
from lifecycle.gateway.case_data import CASES
from lifecycle.gateway.registry import Registry, RegistryError
from lifecycle.gateway.storage import GatewayStorage

log = logging.getLogger("gateway")
MAX_BODY = 64 * 1024


class TooLarge(Exception):
    """Verzoek groter dan MAX_BODY."""


async def _read_body(receive: Receive) -> bytes:
    parts: list[bytes] = []
    size = 0
    while True:
        message = await receive()
        part = message.get("body", b"")
        size += len(part)
        if size > MAX_BODY:
            raise TooLarge
        parts.append(part)
        if not message.get("more_body"):
            return b"".join(parts)


def tool_call(body: bytes) -> tuple[str | None, str | None]:
    """Toolnaam en dossier uit een JSON-RPC `tools/call`, anders (None, None)."""
    try:
        request = json.loads(body)
    except ValueError:
        return None, None
    if not isinstance(request, dict) or request.get("method") != "tools/call":
        return None, None
    params = request.get("params")
    if not isinstance(params, dict):
        return "(invalid)", None
    arguments = params.get("arguments")
    case_id = arguments.get("case_id") if isinstance(arguments, dict) else None
    return str(params.get("name")), str(case_id) if case_id else None


Starter = Callable[[], Awaitable[None]]


class Gateway:
    """ASGI-middleware die `/mcp` afschermt met de vijf controles.

    Args:
        app: De MCP-app.
        toegang: De controles.
        start: Coroutine die bij `lifespan.startup` draait (id's ophalen, dossiers synchroniseren);
            zo gebruikt alle asynchrone toestand de event loop van de server.
    """

    def __init__(self, app: ASGIApp, access: Access, start: Starter | None = None) -> None:
        self.app = app
        self.access = access
        self._start = start

    async def _lifespan(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def on_startup() -> Message:
            message = await receive()
            if message["type"] == "lifespan.startup" and self._start is not None:
                await self._start()
            return message

        await self.app(scope, on_startup, send)

    @staticmethod
    async def _deny(send: Send, decision: Decision) -> None:
        error = decision.error
        if error is None:
            raise RuntimeError("weigering zonder fout")
        reason = error.reason.replace('"', "'")
        head = f'Bearer error="{error.code}", error_description="{reason}"'
        body = json.dumps(
            {"error": error.code, "error_description": error.reason, "step": error.step}
        ).encode()
        await send(
            {
                "type": "http.response.start",
                "status": error.status,
                "headers": [
                    (b"www-authenticate", head.encode()),
                    (b"content-type", b"application/json"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Verwerk een ASGI-verzoek."""
        if scope["type"] == "lifespan":
            await self._lifespan(scope, receive, send)
            return
        if scope["type"] != "http" or not scope["path"].startswith("/mcp"):
            await self.app(scope, receive, send)
            return
        headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
        try:
            body = await _read_body(receive)
        except TooLarge:
            await send({"type": "http.response.start", "status": 413, "headers": []})
            await send({"type": "http.response.body", "body": b""})
            return
        tool, case_id = tool_call(body)
        decision = await self.access.verify(headers.get("authorization", ""), tool, case_id)
        if not decision.allowed:
            await self._deny(send, decision)
            return
        scope.setdefault("state", {})["agent"] = decision.agent
        sent = False

        async def repeat() -> Message:
            nonlocal sent
            if sent:
                return await receive()
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        await self.app(scope, repeat, send)


def _agent(ctx: Context) -> Agent:
    request = ctx.request_context.request
    if request is None:
        raise ToolError("geen HTTP-verzoek bij deze toolaanroep; alleen streamable HTTP")
    return request.scope["state"]["agent"]


def create_mcp(storage: GatewayStorage, registry: Registry) -> MCPServer:
    """Bouw de MCP-server met de twee tools en de beheerroutes."""
    mcp = MCPServer(
        "cases-lindevoort",
        instructions="Dossiers van de fictieve gemeente Lindevoort; de poort toetst elke toolcall.",
    )

    @mcp.tool(description="Read a case, including documents, attachments and notes.")
    async def read_case(case_id: str, ctx: Context) -> str:
        _agent(ctx)
        content = {**CASES[case_id], "notes": storage.notes(case_id)}
        return json.dumps(content, ensure_ascii=False, indent=2)

    @mcp.tool(description="Add a draft note to a case.")
    async def add_note(case_id: str, text: str, ctx: Context) -> str:
        agent = _agent(ctx)
        number = storage.add_note_to(
            case_id,
            text,
            {"id": agent.id, "name": agent.name, "owner_name": agent.owner_name},
            iso(datetime.now(UTC)),
        )
        return f"Notitie {number} toegevoegd aan {case_id} (concept, door {agent.name})"

    @mcp.custom_route("/cases/{case_id}/notes", methods=["GET"])
    async def notes(request: Request) -> Response:
        try:
            administrator = await registry.is_administrator(
                request.headers.get("authorization", "")
            )
        except RegistryError as error:
            return JSONResponse({"error": str(error)}, status_code=503)
        if not administrator:
            return JSONResponse({"error": "beheerderstoken vereist"}, status_code=403)
        case_id = request.path_params["case_id"]
        if case_id not in CASES:
            return JSONResponse({"error": "dossier onbekend"}, status_code=404)
        return JSONResponse({"case_id": case_id, "notes": storage.notes(case_id)})

    @mcp.custom_route("/health", methods=["GET"])
    async def health(_: Request) -> Response:
        return JSONResponse({"status": "ok"})

    return mcp


def create_app(
    access: Access, storage: GatewayStorage, registry: Registry, start: Starter | None = None
) -> Gateway:
    """De volledige ASGI-app: MCP plus routes, achter de poort."""
    mcp = create_mcp(storage, registry)
    app = mcp.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0")  # noqa: S104
    return Gateway(app, access, start)


def create_access(cfg: Settings, api_token: str) -> tuple[Access, GatewayStorage, Registry]:
    """Bouw de controles uit de omgeving; de id's komen pas bij de start van het register."""
    token = (cfg.lab_secrets_dir / "gateway.token").read_text(encoding="utf-8").strip()
    registry = Registry(cfg.registry_url, token)
    fga = Fga(cfg.openfga_url, api_token, FgaIds("", ""))
    storage = GatewayStorage(cfg.db_path)
    return Access(cfg, registry, fga, storage), storage, registry


async def start_access(access: Access, attempts: int = 30) -> None:
    """Haal store- en model-id bij het register en schrijf `dossier#team`; wacht op het register."""
    for attempt in range(attempts):
        try:
            await access.recovery()
            return
        except (RegistryError, FgaError) as error:
            if attempt == attempts - 1:
                raise
            log.warning("register of OpenFGA nog niet gereed (%s); opnieuw over 2 s", error)
            await asyncio.sleep(2)


def main() -> None:
    """Start de poort (in de container op poort 8000)."""
    logging.basicConfig(level=logging.INFO)
    cfg = Settings.from_environment()
    key = os.environ.get("OPENFGA_PRESHARED_KEY", "")
    if not key:
        raise SystemExit("OPENFGA_PRESHARED_KEY ontbreekt; `make` zet hem in .env")
    access, storage, registry = create_access(cfg, key)

    async def start() -> None:
        await start_access(access)

    app = create_app(access, storage, registry, start)
    uvicorn.run(app, host="0.0.0.0", port=8000, log_level="info")  # noqa: S104


__all__ = [
    "Gateway",
    "create_access",
    "create_app",
    "create_mcp",
    "main",
    "start_access",
    "tool_call",
]
