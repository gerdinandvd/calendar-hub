"""Process-wide handle for MCP tools (set from app lifespan)."""

from __future__ import annotations

from app.application.agent import AgentService


class McpRuntime:
    agent_service: AgentService | None = None


RUNTIME = McpRuntime()


def bind(agent_service: AgentService) -> None:
    RUNTIME.agent_service = agent_service


def clear() -> None:
    RUNTIME.agent_service = None


def require() -> AgentService:
    if RUNTIME.agent_service is None:
        raise RuntimeError("MCP runtime is not ready.")
    return RUNTIME.agent_service
