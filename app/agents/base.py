from __future__ import annotations

from abc import ABC
from dataclasses import dataclass
from typing import Generic, TypeVar

from pydantic import BaseModel

from app.core.llm_router import LLMMessage, LLMResponse, LLMRouter, ModelTier
from app.logging import get_logger

OutputT = TypeVar("OutputT", bound=BaseModel)


@dataclass(frozen=True, slots=True)
class AgentResult(Generic[OutputT]):
    """Container combining an agent's validated Pydantic output and raw LLM telemetry."""

    agent_name: str
    output: OutputT
    llm_response: LLMResponse


class BaseAgent(ABC):
    """Base class for MergeGate agents with prompt helpers and structured LLM execution."""

    agent_name: str = "base_agent"

    def __init__(self, llm_router: LLMRouter) -> None:
        self._llm_router = llm_router

    async def _invoke_structured(
        self,
        *,
        tier: ModelTier,
        messages: list[LLMMessage],
        response_model: type[OutputT],
        pr_run_id: str | None = None,
        used_tokens: int = 0,
        token_budget: int | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> AgentResult[OutputT]:
        logger = get_logger(f"mergegate.agents.{self.agent_name}", pr_run_id=pr_run_id)
        logger.info("agent_invocation_started", agent=self.agent_name, tier=tier.value)

        parsed, llm_resp = await self._llm_router.complete_structured(
            tier=tier,
            messages=messages,
            response_model=response_model,
            temperature=temperature,
            max_tokens=max_tokens,
            pr_run_id=pr_run_id,
            used_tokens=used_tokens,
            token_budget=token_budget,
        )

        logger.info(
            "agent_invocation_completed",
            agent=self.agent_name,
            tier=tier.value,
            model=llm_resp.model,
            total_tokens=llm_resp.usage.total_tokens,
            latency_ms=llm_resp.usage.latency_ms,
        )
        return AgentResult(
            agent_name=self.agent_name,
            output=parsed,
            llm_response=llm_resp,
        )
