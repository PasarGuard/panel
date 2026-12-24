"""Unit tests for the agent toolbelt: tier gating, whitelisting and argument validation."""

from __future__ import annotations

import pytest

from app.agent import tools
from app.agent.access import AgentActor
from app.models.agent import AgentTier
from app.models.settings import AgentSettings


def _ctx(actor: AgentActor, settings: AgentSettings | None = None) -> tools.ToolContext:
    # No database access happens on the denied/validation paths exercised here.
    return tools.ToolContext(db=None, actor=actor, settings=settings or AgentSettings())  # type: ignore[arg-type]


def test_customer_does_not_see_admin_tools() -> None:
    actor = AgentActor(tier=AgentTier.USER)
    names = {tool.name for tool in tools.available_tools(actor, AgentSettings())}

    assert "knowledge_search" in names
    assert "panel_status" in names
    assert "admin_create_user" not in names
    assert "admin_sync_knowledge" not in names


def test_tool_specs_expose_json_schema_per_tool() -> None:
    actor = AgentActor(tier=AgentTier.USER)
    specs = tools.tool_specs(actor, AgentSettings())

    assert specs
    for spec in specs:
        assert spec["type"] == "function"
        assert spec["function"]["name"] in tools.TOOLS
        assert spec["function"]["parameters"]["type"] == "object"


def test_allow_tools_whitelist_limits_the_toolbelt() -> None:
    actor = AgentActor(tier=AgentTier.USER)
    settings = AgentSettings(allow_tools=["panel_status"])

    names = [tool.name for tool in tools.available_tools(actor, settings)]

    assert names == ["panel_status"]


@pytest.mark.asyncio
async def test_execute_denies_tier_escalation() -> None:
    actor = AgentActor(tier=AgentTier.USER)

    with pytest.raises(tools.ToolDenied):
        await tools.execute("admin_create_user", {"username": "hacker"}, _ctx(actor))


@pytest.mark.asyncio
async def test_execute_hides_tools_outside_the_allow_list() -> None:
    actor = AgentActor(tier=AgentTier.USER)
    settings = AgentSettings(allow_tools=["panel_status"])

    with pytest.raises(tools.ToolDenied):
        await tools.execute("knowledge_search", {"query": "پنل"}, _ctx(actor, settings))


@pytest.mark.asyncio
async def test_execute_rejects_unknown_tool() -> None:
    actor = AgentActor(tier=AgentTier.USER)

    with pytest.raises(tools.ToolError) as excinfo:
        await tools.execute("definitely_not_a_tool", {}, _ctx(actor))

    assert excinfo.value.status_code == 404


@pytest.mark.asyncio
async def test_parse_arguments_rejects_extra_fields() -> None:
    with pytest.raises(tools.ToolError) as excinfo:
        await tools.parse_arguments("knowledge_search", {"query": "پنل", "admin": True})

    assert excinfo.value.status_code == 400


@pytest.mark.asyncio
async def test_parse_arguments_rejects_short_query() -> None:
    with pytest.raises(tools.ToolError):
        await tools.parse_arguments("knowledge_search", {"query": "x"})


def test_describe_call_redacts_sensitive_arguments() -> None:
    summary = tools.describe_call("admin_create_user", {"username": "pg_key_" + "a" * 36})

    assert "a" * 36 not in summary
    assert summary.startswith("create user ")
