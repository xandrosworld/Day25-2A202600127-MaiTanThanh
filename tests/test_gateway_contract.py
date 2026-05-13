from reliability_lab.cache import ResponseCache
from reliability_lab.circuit_breaker import CircuitBreaker
from reliability_lab.gateway import ReliabilityGateway
from reliability_lab.providers import FakeLLMProvider


def test_gateway_returns_specific_primary_route_reason() -> None:
    provider = FakeLLMProvider("primary", fail_rate=0.0, base_latency_ms=1, cost_per_1k_tokens=0.001)
    breaker = CircuitBreaker("primary", failure_threshold=2, reset_timeout_seconds=1)
    gateway = ReliabilityGateway([provider], {"primary": breaker}, ResponseCache(60, 0.5))

    result = gateway.complete("hello world")

    assert result.text
    assert result.route == "primary:primary"
    assert result.provider == "primary"
    assert result.latency_ms > 0


def test_gateway_uses_fallback_route_reason() -> None:
    providers = [
        FakeLLMProvider("primary", fail_rate=1.0, base_latency_ms=1, cost_per_1k_tokens=0.001),
        FakeLLMProvider("backup", fail_rate=0.0, base_latency_ms=1, cost_per_1k_tokens=0.001),
    ]
    breakers = {
        "primary": CircuitBreaker("primary", failure_threshold=1, reset_timeout_seconds=1),
        "backup": CircuitBreaker("backup", failure_threshold=1, reset_timeout_seconds=1),
    }
    gateway = ReliabilityGateway(providers, breakers, ResponseCache(60, 0.5))

    result = gateway.complete("hello world")

    assert result.route == "fallback:backup"
    assert result.provider == "backup"
    assert result.error is None


def test_gateway_returns_cache_hit_route_reason() -> None:
    provider = FakeLLMProvider("primary", fail_rate=0.0, base_latency_ms=1, cost_per_1k_tokens=0.001)
    breaker = CircuitBreaker("primary", failure_threshold=2, reset_timeout_seconds=1)
    gateway = ReliabilityGateway([provider], {"primary": breaker}, ResponseCache(60, 0.92))

    first = gateway.complete("Explain circuit breaker states in one paragraph.")
    second = gateway.complete("Explain circuit breaker states in one paragraph.")

    assert first.route == "primary:primary"
    assert second.route.startswith("cache_hit:")
    assert second.cache_hit is True
