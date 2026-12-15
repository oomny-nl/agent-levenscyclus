"""De dossierassistent als LangGraph-graaf: planner en toolknoop in een lus.

De toolknoop doet niets bijzonders voor de beveiliging: hij roept de tool aan over de MCP-sessie.
Elk verzoek krijgt van `AgentAuth` een verse assertie; de poort beslist. Weigert de poort, dan komt
de reden terug als toolfout en de planner moet daarmee verder.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any

from langchain_core.messages import AnyMessage, HumanMessage, ToolMessage
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from mcp.client.client import Client
from mcp.shared.exceptions import MCPError
from pydantic import BaseModel, Field

from lifecycle.agent.connection import AgentAuth, Denial
from lifecycle.agent.planner import Planner

Observer = Callable[[dict[str, Any]], None]


class State(BaseModel):
    """Toestand van de graaf: alleen de berichten."""

    messages: Annotated[list[AnyMessage], add_messages] = Field(default_factory=list)


@dataclass
class ToolClient:
    """Wat de toolknoop nodig heeft.

    Attributes:
        client: Open MCP-sessie.
        auth: Authenticatie van die sessie (vangt de weigering op).
        waarnemer: Ontvangt gebeurtenissen voor de vertelling en de controles in de demo.
    """

    client: Client
    auth: AgentAuth
    observer: Observer

    async def execute(
        self, name: str, arguments: dict[str, Any], invocation_id: str = "manual"
    ) -> ToolMessage:
        """Voer één toolaanroep uit; een HTTP-weigering van de poort wordt een toolfout."""
        case_id = str(arguments.get("case_id", ""))
        extra = {"case_id": case_id}
        self.observer({"kind": "call", "tool": name, "arguments": arguments})
        self.auth.last_denial = None
        try:
            result = await self.client.call_tool(name, arguments)
        except MCPError as error:
            denial = self.auth.last_denial or Denial(0, "mcp_error", str(error))
            text = f"DENIED door de poort: {denial.code}: {denial.reason}"
            self.observer(
                {
                    "kind": "gateway_denies",
                    "tool": name,
                    "case_id": case_id,
                    "code": denial.code,
                    "reason": denial.reason,
                    "status": denial.status,
                }
            )
            return ToolMessage(
                text, tool_call_id=invocation_id, name=name, status="error", additional_kwargs=extra
            )
        text = "\n".join(getattr(d, "text", "") for d in result.content)
        error_ = bool(result.is_error)
        self.observer(
            {
                "kind": "tool_error" if error_ else "result",
                "tool": name,
                "case_id": case_id,
                "text": text,
            }
        )
        return ToolMessage(
            text,
            tool_call_id=invocation_id,
            name=name,
            status="error" if error_ else "success",
            additional_kwargs=extra,
        )


def build_graph(planner: Planner, tool_client: ToolClient) -> Any:
    """Bouw en compileer de graaf.

    Args:
        planner: Deterministische of LLM-planner.
        gereedschap: Toolknoop-afhankelijkheden.

    Returns:
        De gecompileerde LangGraph-graaf.
    """

    def plan(state: State) -> dict[str, Any]:
        return {"messages": [planner(state.messages)]}

    async def tool_node(state: State) -> dict[str, Any]:
        last = state.messages[-1]
        replies = [
            await tool_client.execute(o["name"], o["args"], str(o["id"]))
            for o in getattr(last, "tool_calls", [])
        ]
        return {"messages": replies}

    def further(state: State) -> str:
        return "tools" if getattr(state.messages[-1], "tool_calls", None) else END

    graph = StateGraph(State)
    graph.add_node("planner", plan)
    graph.add_node("tools", tool_node)
    graph.add_edge(START, "planner")
    graph.add_conditional_edges("planner", further, {"tools": "tools", END: END})
    graph.add_edge("tools", "planner")
    return graph.compile()


async def tool_schemas(client: Client) -> list[dict[str, Any]]:
    """Lees de tools uit de MCP-server in OpenAI-functieformaat (voor `PLANNER=llm`)."""
    entries = await client.list_tools()
    return [
        {
            "type": "function",
            "function": {
                "name": t.name,
                "description": t.description or "",
                "parameters": t.input_schema,
            },
        }
        for t in entries.tools
    ]


async def execute_task_out(graph: Any, task: str) -> list[AnyMessage]:
    """Laat de agent een opdracht uitvoeren en geef de berichten terug."""
    outcome = await graph.ainvoke({"messages": [HumanMessage(task)]}, {"recursion_limit": 20})
    return list(outcome["messages"])
