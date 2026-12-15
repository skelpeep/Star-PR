from __future__ import annotations

import os
import time
from collections.abc import Awaitable, Callable, Mapping
from enum import StrEnum
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, Field

from app.config import Settings
from app.logging import get_logger

SchemaT = TypeVar("SchemaT", bound=BaseModel)

CompletionCallable = Callable[..., Awaitable[Any]]
CostCallable = Callable[..., float]


class ModelTier(StrEnum):
    """Logical model tiers mapped to concrete provider models via configuration."""

    FAST = "fast"
    BALANCED = "balanced"
    REASONING = "reasoning"


class TokenBudgetExceededError(RuntimeError):
    """Raised when a PR run exceeds its configured token budget."""

    def __init__(self, used_tokens: int, max_tokens: int) -> None:
        super().__init__(f"Token budget exceeded: used={used_tokens}, max={max_tokens}")
        self.used_tokens = used_tokens
        self.max_tokens = max_tokens


class LLMMessage(BaseModel):
    """Single chat message passed to the LLM router."""

    role: Literal["system", "user", "assistant", "tool"]
    content: str


class LLMUsage(BaseModel):
    """Token, cost, and latency metrics captured for an LLM invocation."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float = 0.0
    latency_ms: float = 0.0


class LLMResponse(BaseModel):
    """Normalized LLM completion result including routing metadata and metrics."""

    tier: ModelTier
    model: str
    content: str
    usage: LLMUsage = Field(default_factory=LLMUsage)
    finish_reason: str | None = None


async def _default_litellm_acompletion(**kwargs: Any) -> Any:
    """Lazy wrapper around litellm.acompletion for clean offline testing."""
    import litellm

    return await litellm.acompletion(**kwargs)


def _default_litellm_cost(completion_response: Any) -> float:
    """Safely compute USD cost via litellm.completion_cost, defaulting to 0.0 if unknown."""
    try:
        os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
        import litellm

        cost = litellm.completion_cost(completion_response=completion_response)
        return float(cost or 0.0)
    except (ImportError, KeyError, TypeError, ValueError):
        return 0.0


def _extract_attr_or_key(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


class LLMRouter:
    """Model-agnostic tiered LLM router backed by LiteLLM with automatic telemetry."""

    def __init__(
        self,
        *,
        tier_models: Mapping[ModelTier, str],
        timeout_seconds: float = 60.0,
        api_base: str | None = None,
        api_key: str | None = None,
        completion_fn: CompletionCallable | None = None,
        cost_fn: CostCallable | None = None,
    ) -> None:
        missing = [tier for tier in ModelTier if tier not in tier_models or not tier_models[tier]]
        if missing:
            raise ValueError(f"Missing model configuration for tiers: {[t.value for t in missing]}")

        self._tier_models: dict[ModelTier, str] = dict(tier_models)
        self._timeout_seconds = timeout_seconds
        self._api_base = api_base
        self._api_key = api_key
        self._completion_fn: CompletionCallable = completion_fn or _default_litellm_acompletion
        self._cost_fn: CostCallable = cost_fn or _default_litellm_cost

        # Cumulative in-memory counters (useful for quick inspection & testing)
        self._call_history: list[LLMResponse] = []

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        completion_fn: CompletionCallable | None = None,
        cost_fn: CostCallable | None = None,
    ) -> LLMRouter:
        """Instantiate an LLMRouter from application Settings."""
        return cls(
            tier_models={
                ModelTier.FAST: settings.llm_model_fast,
                ModelTier.BALANCED: settings.llm_model_balanced,
                ModelTier.REASONING: settings.llm_model_reasoning,
            },
            timeout_seconds=settings.llm_timeout_seconds,
            api_base=settings.llm_api_base,
            api_key=settings.llm_api_key,
            completion_fn=completion_fn,
            cost_fn=cost_fn,
        )

    def resolve_model(self, tier: ModelTier | str) -> tuple[ModelTier, str]:
        """Resolve a ModelTier (or string name) to its configured LiteLLM model identifier."""
        resolved_tier = tier if isinstance(tier, ModelTier) else ModelTier(tier)
        return resolved_tier, self._tier_models[resolved_tier]

    @property
    def call_history(self) -> list[LLMResponse]:
        """Return recorded LLM responses in invocation order."""
        return list(self._call_history)

    def total_usage(self) -> LLMUsage:
        """Aggregate tokens, cost, and latency across all calls made through this router."""
        return LLMUsage(
            prompt_tokens=sum(r.usage.prompt_tokens for r in self._call_history),
            completion_tokens=sum(r.usage.completion_tokens for r in self._call_history),
            total_tokens=sum(r.usage.total_tokens for r in self._call_history),
            cost_usd=round(sum(r.usage.cost_usd for r in self._call_history), 8),
            latency_ms=round(sum(r.usage.latency_ms for r in self._call_history), 3),
        )

    async def complete(
        self,
        *,
        tier: ModelTier | str,
        messages: list[LLMMessage],
        temperature: float = 0.0,
        max_tokens: int | None = None,
        response_format: dict[str, Any] | type[BaseModel] | None = None,
        pr_run_id: str | None = None,
        used_tokens: int = 0,
        token_budget: int | None = None,
        extra_kwargs: dict[str, Any] | None = None,
    ) -> LLMResponse:
        """Execute an LLM completion for the requested tier and record tokens & latency."""
        if token_budget is not None and used_tokens >= token_budget:
            raise TokenBudgetExceededError(used_tokens=used_tokens, max_tokens=token_budget)

        resolved_tier, model_name = self.resolve_model(tier)
        logger = get_logger("mergegate.llm_router", pr_run_id=pr_run_id)

        request_kwargs: dict[str, Any] = {
            "model": model_name,
            "messages": [m.model_dump() for m in messages],
            "temperature": temperature,
            "timeout": self._timeout_seconds,
        }
        if max_tokens is not None:
            request_kwargs["max_tokens"] = max_tokens
        if response_format is not None:
            request_kwargs["response_format"] = response_format
        if self._api_base:
            request_kwargs["api_base"] = self._api_base
        if self._api_key:
            request_kwargs["api_key"] = self._api_key
        if extra_kwargs:
            request_kwargs.update(extra_kwargs)

        start = time.perf_counter()
        raw_response = await self._completion_fn(**request_kwargs)
        latency_ms = round((time.perf_counter() - start) * 1000.0, 3)

        content, finish_reason = self._extract_content(raw_response)
        prompt_tokens, completion_tokens, total_tokens = self._extract_usage(raw_response)
        cost_usd = float(self._cost_fn(raw_response) or 0.0)

        usage = LLMUsage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            cost_usd=cost_usd,
            latency_ms=latency_ms,
        )
        result = LLMResponse(
            tier=resolved_tier,
            model=model_name,
            content=content,
            usage=usage,
            finish_reason=finish_reason,
        )
        self._call_history.append(result)

        logger.info(
            "llm_completion_finished",
            tier=resolved_tier.value,
            model=model_name,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            cost_usd=cost_usd,
            latency_ms=latency_ms,
        )
        return result

    async def complete_structured(
        self,
        *,
        tier: ModelTier | str,
        messages: list[LLMMessage],
        response_model: type[SchemaT],
        temperature: float = 0.0,
        max_tokens: int | None = None,
        pr_run_id: str | None = None,
        used_tokens: int = 0,
        token_budget: int | None = None,
    ) -> tuple[SchemaT, LLMResponse]:
        """Execute a completion and validate its JSON output against a Pydantic model."""
        llm_resp = await self.complete(
            tier=tier,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            response_format={"type": "json_object"},
            pr_run_id=pr_run_id,
            used_tokens=used_tokens,
            token_budget=token_budget,
        )
        parsed = response_model.model_validate_json(llm_resp.content)
        return parsed, llm_resp

    @staticmethod
    def _extract_content(raw_response: Any) -> tuple[str, str | None]:
        choices = _extract_attr_or_key(raw_response, "choices") or []
        if not choices:
            return "", None
        first_choice = choices[0]
        message = _extract_attr_or_key(first_choice, "message")
        content = _extract_attr_or_key(message, "content", "") or ""
        finish_reason = _extract_attr_or_key(first_choice, "finish_reason")
        return str(content), (str(finish_reason) if finish_reason is not None else None)

    @staticmethod
    def _extract_usage(raw_response: Any) -> tuple[int, int, int]:
        usage = _extract_attr_or_key(raw_response, "usage")
        if usage is None:
            return 0, 0, 0
        prompt_tokens = int(_extract_attr_or_key(usage, "prompt_tokens", 0) or 0)
        completion_tokens = int(_extract_attr_or_key(usage, "completion_tokens", 0) or 0)
        total_tokens = int(
            _extract_attr_or_key(usage, "total_tokens", prompt_tokens + completion_tokens)
            or (prompt_tokens + completion_tokens)
        )
        return prompt_tokens, completion_tokens, total_tokens
