from __future__ import annotations

import time
from dataclasses import dataclass

from reliability_lab.cache import ResponseCache, SharedRedisCache
from reliability_lab.circuit_breaker import CircuitBreaker, CircuitOpenError
from reliability_lab.providers import FakeLLMProvider, ProviderError, ProviderResponse


@dataclass(slots=True)
class GatewayResponse:
    text: str
    route: str
    provider: str | None
    cache_hit: bool
    latency_ms: float
    estimated_cost: float
    estimated_cost_saved: float = 0.0
    error: str | None = None


class ReliabilityGateway:
    """Routes requests through cache, circuit breakers, and fallback providers."""

    def __init__(
        self,
        providers: list[FakeLLMProvider],
        breakers: dict[str, CircuitBreaker],
        cache: ResponseCache | SharedRedisCache | None = None,
    ):
        self.providers = providers
        self.breakers = breakers
        self.cache = cache

    def complete(self, prompt: str, request_metadata: dict[str, str] | None = None) -> GatewayResponse:
        """Return a reliable response or a static fallback."""
        started_at = time.perf_counter()

        if self.cache is not None:
            cached, score = self.cache.get(prompt)
            if cached is not None:
                latency_ms = (time.perf_counter() - started_at) * 1000
                metadata = self.cache.last_hit_metadata or {}
                avoided_cost = float(metadata.get("estimated_cost", "0.0"))
                return GatewayResponse(
                    text=cached,
                    route=f"cache_hit:{score:.2f}",
                    provider=None,
                    cache_hit=True,
                    latency_ms=latency_ms,
                    estimated_cost=0.0,
                    estimated_cost_saved=avoided_cost,
                )

        errors: list[str] = []
        for index, provider in enumerate(self.providers):
            breaker = self.breakers[provider.name]
            try:
                response: ProviderResponse = breaker.call(provider.complete, prompt)
                if self.cache is not None:
                    cache_metadata = dict(request_metadata or {})
                    cache_metadata.update(
                        {"provider": provider.name, "estimated_cost": f"{response.estimated_cost:.6f}"}
                    )
                    self.cache.set(prompt, response.text, cache_metadata)

                latency_ms = (time.perf_counter() - started_at) * 1000
                route_prefix = "primary" if index == 0 else "fallback"
                return GatewayResponse(
                    text=response.text,
                    route=f"{route_prefix}:{provider.name}",
                    provider=provider.name,
                    cache_hit=False,
                    latency_ms=latency_ms,
                    estimated_cost=response.estimated_cost,
                )
            except (ProviderError, CircuitOpenError) as exc:
                errors.append(f"{provider.name}:{exc}")
                continue

        return GatewayResponse(
            text="The service is temporarily degraded. Please try again soon.",
            route="static_fallback",
            provider=None,
            cache_hit=False,
            latency_ms=(time.perf_counter() - started_at) * 1000,
            estimated_cost=0.0,
            error="; ".join(errors) if errors else None,
        )
