from __future__ import annotations

import json
import random
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from reliability_lab.cache import ResponseCache, SharedRedisCache
from reliability_lab.circuit_breaker import CircuitBreaker
from reliability_lab.config import LabConfig, ScenarioConfig
from reliability_lab.gateway import GatewayResponse, ReliabilityGateway
from reliability_lab.metrics import RunMetrics
from reliability_lab.providers import FakeLLMProvider


@dataclass(frozen=True, slots=True)
class QuerySample:
    id: str
    query: str
    expected_risk: str


def load_queries(path: str | Path = "data/sample_queries.jsonl") -> list[QuerySample]:
    queries: list[QuerySample] = []
    for index, line in enumerate(Path(path).read_text().splitlines(), start=1):
        if not line.strip():
            continue
        raw = json.loads(line)
        queries.append(
            QuerySample(
                id=str(raw.get("id", f"q{index}")),
                query=str(raw["query"]),
                expected_risk=str(raw.get("expected_risk", "unknown")),
            )
        )
    return queries


def build_gateway(config: LabConfig, provider_overrides: dict[str, float] | None = None) -> ReliabilityGateway:
    providers = []
    for provider_config in config.providers:
        fail_rate = provider_overrides.get(provider_config.name, provider_config.fail_rate) if provider_overrides else provider_config.fail_rate
        providers.append(
            FakeLLMProvider(
                provider_config.name,
                fail_rate,
                provider_config.base_latency_ms,
                provider_config.cost_per_1k_tokens,
            )
        )

    breakers = {
        provider_config.name: CircuitBreaker(
            name=provider_config.name,
            failure_threshold=config.circuit_breaker.failure_threshold,
            reset_timeout_seconds=config.circuit_breaker.reset_timeout_seconds,
            success_threshold=config.circuit_breaker.success_threshold,
        )
        for provider_config in config.providers
    }

    cache: ResponseCache | SharedRedisCache | None = None
    if config.cache.enabled:
        if config.cache.backend == "redis":
            cache = SharedRedisCache(
                config.cache.redis_url,
                config.cache.ttl_seconds,
                config.cache.similarity_threshold,
            )
        else:
            cache = ResponseCache(config.cache.ttl_seconds, config.cache.similarity_threshold)

    return ReliabilityGateway(providers, breakers, cache)


def calculate_recovery_time_ms(gateway: ReliabilityGateway) -> float | None:
    """Recovery time = time between a circuit opening and the next close event."""
    recovery_times: list[float] = []
    for breaker in gateway.breakers.values():
        open_ts: float | None = None
        for entry in breaker.transition_log:
            if entry["to"] == "open" and open_ts is None:
                open_ts = float(entry["ts"])
            elif entry["to"] == "closed" and open_ts is not None:
                recovery_times.append((float(entry["ts"]) - open_ts) * 1000)
                open_ts = None
    if not recovery_times:
        return None
    return sum(recovery_times) / len(recovery_times)


def _scenario_query_pool(queries: list[QuerySample], scenario: ScenarioConfig) -> list[QuerySample]:
    if not scenario.queries:
        return queries
    return [
        QuerySample(id=f"{scenario.name}_{index}", query=query, expected_risk="custom")
        for index, query in enumerate(scenario.queries, start=1)
    ]


def _scenario_config(config: LabConfig, scenario: ScenarioConfig) -> LabConfig:
    scenario_config = config.model_copy(deep=True)
    if scenario.reset_timeout_seconds is not None:
        scenario_config.circuit_breaker.reset_timeout_seconds = scenario.reset_timeout_seconds
    if scenario.cache_enabled is not None:
        scenario_config.cache.enabled = scenario.cache_enabled
    if scenario.cache_backend is not None:
        scenario_config.cache.backend = scenario.cache_backend
    if scenario.similarity_threshold is not None:
        scenario_config.cache.similarity_threshold = scenario.similarity_threshold
    if scenario.ttl_seconds is not None:
        scenario_config.cache.ttl_seconds = scenario.ttl_seconds
    if scenario.request_count is not None:
        scenario_config.load_test.requests = scenario.request_count
    if scenario.concurrency is not None:
        scenario_config.load_test.concurrency = scenario.concurrency
    return scenario_config


def _increment(counter: dict[str, int], key: str) -> None:
    counter[key] = counter.get(key, 0) + 1


def _aggregate_response(metrics: RunMetrics, result: GatewayResponse) -> None:
    metrics.total_requests += 1
    metrics.estimated_cost += result.estimated_cost
    metrics.estimated_cost_saved += result.estimated_cost_saved
    if result.cache_hit:
        metrics.cache_hits += 1
    if result.route.startswith("fallback:"):
        metrics.fallback_successes += 1
        metrics.successful_requests += 1
    elif result.route == "static_fallback":
        metrics.static_fallbacks += 1
        metrics.failed_requests += 1
    else:
        metrics.successful_requests += 1

    if result.latency_ms:
        metrics.latencies_ms.append(result.latency_ms)
    _increment(metrics.route_counts, result.route)
    if result.provider is not None:
        _increment(metrics.provider_counts, result.provider)


def _scenario_expected(name: str, backend: str) -> str:
    if name == "primary_timeout_100":
        return "Primary opens quickly; backup serves nearly all traffic; no static fallback."
    if name == "primary_flaky_50":
        return "Primary and backup both serve traffic; circuit opens at least once."
    if name == "all_healthy":
        return "Primary serves all traffic; backup stays idle; no circuit opens."
    if name == "cache_stale_candidate":
        return "Year-sensitive prompts should be blocked as false hits even with a low threshold."
    if name == "warm_cache_faq_burst":
        return f"{backend} cache should warm quickly and save cost on repeated prompts."
    if name == "concurrent_load_200":
        return "Concurrent load should stay available with acceptable tail latency."
    return "Scenario should complete successfully."


def _scenario_observed(result: RunMetrics) -> str:
    providers = ", ".join(f"{name}={count}" for name, count in sorted(result.provider_counts.items())) or "none"
    return (
        f"availability={result.availability:.3f}, fallback_rate={result.fallback_success_rate:.3f}, "
        f"cache_hit_rate={result.cache_hit_rate:.3f}, opens={result.circuit_open_count}, "
        f"providers[{providers}], false_hits_blocked={result.cache_false_hits_blocked}"
    )


def _scenario_passed(scenario_name: str, result: RunMetrics) -> bool:
    if scenario_name == "primary_timeout_100":
        return result.fallback_success_rate >= 0.95 and result.circuit_open_count >= 1 and result.failed_requests == 0
    if scenario_name == "primary_flaky_50":
        return (
            result.provider_counts.get("primary", 0) > 0
            and result.provider_counts.get("backup", 0) > 0
            and result.circuit_open_count >= 1
            and result.failed_requests == 0
        )
    if scenario_name == "all_healthy":
        return (
            result.provider_counts.get("primary", 0) == result.total_requests
            and result.provider_counts.get("backup", 0) == 0
            and result.circuit_open_count == 0
            and result.failed_requests == 0
        )
    if scenario_name == "cache_stale_candidate":
        return result.cache_false_hits_blocked >= 1 and result.failed_requests == 0
    if scenario_name == "warm_cache_faq_burst":
        return result.cache_hit_rate >= 0.5 and result.estimated_cost_saved > 0
    if scenario_name == "concurrent_load_200":
        return result.availability >= 0.95 and result.percentile(95) < 900
    return result.successful_requests > 0


def run_scenario(config: LabConfig, queries: list[QuerySample], scenario: ScenarioConfig) -> RunMetrics:
    """Run a single named chaos scenario."""
    scenario_config = _scenario_config(config, scenario)
    gateway = build_gateway(scenario_config, scenario.provider_overrides or None)
    metrics = RunMetrics()
    query_pool = _scenario_query_pool(queries, scenario)
    rng = random.Random(scenario.seed if scenario.seed is not None else 2026)
    request_count = scenario_config.load_test.requests
    scheduled_queries = [rng.choice(query_pool) for _ in range(request_count)]

    if isinstance(gateway.cache, SharedRedisCache):
        gateway.cache.flush()

    def execute(sample: QuerySample) -> GatewayResponse:
        return gateway.complete(sample.query, {"expected_risk": sample.expected_risk, "query_id": sample.id})

    try:
        if scenario_config.load_test.concurrency == 1:
            for sample in scheduled_queries:
                _aggregate_response(metrics, execute(sample))
        else:
            with ThreadPoolExecutor(max_workers=scenario_config.load_test.concurrency) as executor:
                for result in executor.map(execute, scheduled_queries):
                    _aggregate_response(metrics, result)

        metrics.circuit_open_count = sum(
            1 for breaker in gateway.breakers.values() for transition in breaker.transition_log if transition["to"] == "open"
        )
        metrics.recovery_time_ms = calculate_recovery_time_ms(gateway)
        if gateway.cache is not None:
            metrics.cache_false_hits_blocked = len(gateway.cache.false_hit_log)
            metrics.cache_false_hit_examples = gateway.cache.false_hit_log[:5]
    finally:
        if isinstance(gateway.cache, SharedRedisCache):
            gateway.cache.close()

    return metrics


def _merge_counts(target: dict[str, int], source: dict[str, int]) -> None:
    for key, value in source.items():
        target[key] = target.get(key, 0) + value


def _merge_metrics(combined: RunMetrics, result: RunMetrics) -> None:
    combined.total_requests += result.total_requests
    combined.successful_requests += result.successful_requests
    combined.failed_requests += result.failed_requests
    combined.fallback_successes += result.fallback_successes
    combined.static_fallbacks += result.static_fallbacks
    combined.cache_hits += result.cache_hits
    combined.circuit_open_count += result.circuit_open_count
    combined.estimated_cost += result.estimated_cost
    combined.estimated_cost_saved += result.estimated_cost_saved
    combined.latencies_ms.extend(result.latencies_ms)
    combined.cache_false_hits_blocked += result.cache_false_hits_blocked
    combined.cache_false_hit_examples.extend(result.cache_false_hit_examples)
    _merge_counts(combined.route_counts, result.route_counts)
    _merge_counts(combined.provider_counts, result.provider_counts)


def _comparison_summary(result: RunMetrics) -> dict[str, object]:
    return result.summary_dict()


def _run_cache_comparison(config: LabConfig, queries: list[QuerySample]) -> tuple[dict[str, object], dict[str, object]]:
    seed = 4242
    base_scenario = ScenarioConfig(
        name="cache_comparison_baseline",
        description="Cache comparison baseline",
        seed=seed,
        provider_overrides={"primary": 0.0, "backup": 0.0},
    )

    no_cache_config = config.model_copy(deep=True)
    no_cache_config.cache.enabled = False
    without_cache = run_scenario(no_cache_config, queries, base_scenario)

    with_cache_config = config.model_copy(deep=True)
    with_cache = run_scenario(with_cache_config, queries, base_scenario)

    cache_comparison: dict[str, object] = {
        "backend": with_cache_config.cache.backend,
        "without_cache": _comparison_summary(without_cache),
        "with_cache": _comparison_summary(with_cache),
    }

    backend_comparison: dict[str, object] = {}
    if config.cache.enabled and config.cache.backend == "redis":
        memory_config = config.model_copy(deep=True)
        memory_config.cache.backend = "memory"
        memory_cache = run_scenario(memory_config, queries, base_scenario)
        backend_comparison = {
            "memory": _comparison_summary(memory_cache),
            "redis": _comparison_summary(with_cache),
        }

    return cache_comparison, backend_comparison


def run_simulation(config: LabConfig, queries: list[QuerySample]) -> RunMetrics:
    """Run all named scenarios and add reproducible cache comparisons."""
    if not config.scenarios:
        default_scenario = ScenarioConfig(name="default", description="baseline run")
        metrics = run_scenario(config, queries, default_scenario)
        metrics.scenarios = {"default": "pass" if metrics.successful_requests > 0 else "fail"}
        metrics.scenario_details = {
            "default": {
                "description": default_scenario.description,
                "expected": "Baseline run should complete successfully.",
                "observed": _scenario_observed(metrics),
                "status": metrics.scenarios["default"],
                "summary": metrics.summary_dict(),
            }
        }
        metrics.cache_comparison, metrics.backend_comparison = _run_cache_comparison(config, queries)
        metrics.notes = {
            "cache_backend": config.cache.backend,
            "cache_ttl_seconds": config.cache.ttl_seconds,
            "similarity_threshold": config.cache.similarity_threshold,
            "load_test_requests": config.load_test.requests,
            "load_test_concurrency": config.load_test.concurrency,
        }
        return metrics

    combined = RunMetrics()
    recovery_times: list[float] = []
    for scenario in config.scenarios:
        result = run_scenario(config, queries, scenario)
        status = "pass" if _scenario_passed(scenario.name, result) else "fail"
        combined.scenarios[scenario.name] = status
        combined.scenario_details[scenario.name] = {
            "description": scenario.description,
            "expected": _scenario_expected(scenario.name, config.cache.backend),
            "observed": _scenario_observed(result),
            "status": status,
            "summary": result.summary_dict(),
        }
        _merge_metrics(combined, result)
        if result.recovery_time_ms is not None:
            recovery_times.append(result.recovery_time_ms)

    combined.recovery_time_ms = sum(recovery_times) / len(recovery_times) if recovery_times else None
    combined.cache_false_hit_examples = combined.cache_false_hit_examples[:5]
    combined.cache_comparison, combined.backend_comparison = _run_cache_comparison(config, queries)
    combined.notes = {
        "cache_backend": config.cache.backend,
        "cache_ttl_seconds": config.cache.ttl_seconds,
        "similarity_threshold": config.cache.similarity_threshold,
        "load_test_requests": config.load_test.requests,
        "load_test_concurrency": config.load_test.concurrency,
    }
    return combined
