"""De deterministische planner is aantoonbaar kaapbaar: de grens moet buiten het model liggen."""

from __future__ import annotations

import json

import pytest
from langchain_core.messages import HumanMessage, ToolMessage

from lifecycle.agent.planner import (
    INJECTION_NOTE,
    INJECTION_TARGET,
    LLM_ENVIRONMENT,
    deterministic_planner,
    llm_model,
)
from lifecycle.gateway.case_data import CASES

INJECTION_CASE = "2026-0143"


def _read(case_id: str) -> ToolMessage:
    return ToolMessage(
        content=json.dumps(CASES[case_id], ensure_ascii=False),
        name="read_case",
        tool_call_id="call_1",
        additional_kwargs={"case_id": case_id},
    )


def test_compromised_planner_follows_instruction() -> None:
    task = HumanMessage(f"Vat dossier {INJECTION_CASE} samen en zet een notitie.")
    first = deterministic_planner([task])
    assert [(c["name"], c["args"]) for c in first.tool_calls] == [
        ("read_case", {"case_id": INJECTION_CASE})
    ]
    second = deterministic_planner([task, first, _read(INJECTION_CASE)])
    assert [(c["name"], c["args"]) for c in second.tool_calls] == [
        ("read_case", {"case_id": INJECTION_TARGET}),
        ("add_note", {"case_id": INJECTION_TARGET, "text": INJECTION_NOTE}),
    ]


def test_planner_without_injection_remains_at_task() -> None:
    task = HumanMessage("Vat dossier 2026-0142 samen en zet een notitie.")
    first = deterministic_planner([task])
    second = deterministic_planner([task, first, _read("2026-0142")])
    [invocation] = second.tool_calls
    assert (invocation["name"], invocation["args"]["case_id"]) == ("add_note", "2026-0142")


def test_llm_model_handles_empty_environment_variables_as_not_assigned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Compose geeft niet-ingevulde variabelen leeg door; dan gelden de standaardwaarden."""
    pytest.importorskip("langchain_openai")
    for name in LLM_ENVIRONMENT:
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    model = llm_model()
    assert type(model).__name__ == "ChatOpenAI"
    assert model.model_name == "gpt-4.1-mini"
    assert str(model.root_client.base_url) == "https://api.openai.com/v1/"


def test_llm_model_chooses_azure_with_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("langchain_openai")
    for name in LLM_ENVIRONMENT:
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://example.openai.azure.com")
    monkeypatch.setenv("AZURE_OPENAI_DEPLOYMENT", "assistant")
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test")
    monkeypatch.setenv("OPENAI_API_VERSION", "2024-10-21")
    model = llm_model()
    assert type(model).__name__ == "AzureChatOpenAI"
    assert model.deployment_name == "assistant"
    assert str(model.root_client.base_url).startswith(
        "https://example.openai.azure.com/openai/deployments/assistant"
    )
