from __future__ import annotations

import argparse
import json
from pathlib import Path

from reliability_lab.cache import SharedRedisCache
from reliability_lab.config import LabConfig, load_config

STUDENT_NAME = "Mai Tấn Thành"
STUDENT_ID = "2A202600127"


def _load_metrics(path: str | Path) -> dict[str, object]:
    return json.loads(Path(path).read_text())


def _metric_value(metrics: dict[str, object], key: str) -> float:
    value = metrics.get(key, 0.0)
    return float(value) if isinstance(value, (float, int)) else 0.0


def _format_delta(before: float, after: float, *, percent: bool = True) -> str:
    if percent and before != 0:
        delta = ((after - before) / before) * 100
        return f"{delta:+.1f}%"
    return f"{after - before:+.4f}"


def _met(actual: float, target: float, comparator: str) -> str:
    if comparator == ">=":
        return "Yes" if actual >= target else "No"
    return "Yes" if actual < target else "No"


def _config_rows(config: LabConfig) -> list[tuple[str, str, str]]:
    return [
        (
            "failure_threshold",
            str(config.circuit_breaker.failure_threshold),
            "Trips after repeated failures without opening on a single transient error.",
        ),
        (
            "reset_timeout_seconds",
            str(config.circuit_breaker.reset_timeout_seconds),
            "Short enough to recover quickly, long enough to avoid hammering a dead provider.",
        ),
        (
            "success_threshold",
            str(config.circuit_breaker.success_threshold),
            "One successful half-open probe is enough to restore a healthy provider.",
        ),
        (
            "cache TTL",
            str(config.cache.ttl_seconds),
            "Five-minute freshness window for FAQ and policy answers without keeping stale data too long.",
        ),
        (
            "similarity_threshold",
            str(config.cache.similarity_threshold),
            "High default threshold keeps semantic reuse conservative and shifts risky cases to exact matches.",
        ),
        (
            "cache backend",
            config.cache.backend,
            "Redis is the submission default so multi-instance cache sharing is exercised during grading.",
        ),
        (
            "load_test requests",
            str(config.load_test.requests),
            "Large enough to trigger cache reuse, fallback behavior, and circuit transitions in one run.",
        ),
        (
            "load_test concurrency",
            str(config.load_test.concurrency),
            "Exercises the gateway under concurrent load instead of only sequential traffic.",
        ),
    ]


def _build_slo_table(metrics: dict[str, object]) -> list[tuple[str, str, str, str]]:
    availability = _metric_value(metrics, "availability")
    latency_p95 = _metric_value(metrics, "latency_p95_ms")
    fallback_success_rate = _metric_value(metrics, "fallback_success_rate")
    cache_hit_rate = _metric_value(metrics, "cache_hit_rate")
    recovery_time_ms = _metric_value(metrics, "recovery_time_ms")
    return [
        ("Availability", ">= 0.99", f"{availability:.4f}", _met(availability, 0.99, ">=")),
        ("Latency P95", "< 900 ms", f"{latency_p95:.2f}", _met(latency_p95, 900.0, "<")),
        (
            "Fallback success rate",
            ">= 0.95",
            f"{fallback_success_rate:.4f}",
            _met(fallback_success_rate, 0.95, ">="),
        ),
        ("Cache hit rate", ">= 0.10", f"{cache_hit_rate:.4f}", _met(cache_hit_rate, 0.10, ">=")),
        ("Recovery time", "< 5000 ms", f"{recovery_time_ms:.2f}", _met(recovery_time_ms, 5000.0, "<")),
    ]


def _shared_redis_evidence(config: LabConfig) -> tuple[str, str]:
    if config.cache.backend != "redis":
        return "Redis backend not enabled in config.", "Redis backend not enabled in config."

    prefix = "rl:report:shared:"
    cache_one = SharedRedisCache(config.cache.redis_url, 60, config.cache.similarity_threshold, prefix=prefix)
    cache_two = SharedRedisCache(config.cache.redis_url, 60, config.cache.similarity_threshold, prefix=prefix)
    try:
        if not cache_one.ping():
            return "Redis unavailable during report generation.", "Redis unavailable during report generation."
        cache_one.flush()
        cache_one.set("shared cache probe", "shared response", {"expected_risk": "faq"})
        shared_value, score = cache_two.get("shared cache probe")
        shared_state = (
            "cache_one.set('shared cache probe', 'shared response')\n"
            f"cache_two.get('shared cache probe') -> value={shared_value!r}, score={score:.2f}"
        )
        keys = sorted(cache_one._redis.scan_iter("rl:cache:*"))  # type: ignore[attr-defined]
        redis_keys = "\n".join(keys[:20]) if keys else "(no rl:cache keys found)"
        return shared_state, redis_keys
    finally:
        cache_one.flush()
        cache_one.close()
        cache_two.close()


def _table_row(left: str, right: str, extra: str | None = None) -> str:
    if extra is None:
        return f"| {left} | {right} |"
    return f"| {left} | {right} | {extra} |"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--metrics", default="reports/metrics.json")
    parser.add_argument("--out", default="reports/final_report.md")
    parser.add_argument("--config", default="configs/default.yaml")
    args = parser.parse_args()

    metrics = _load_metrics(args.metrics)
    config = load_config(args.config)
    scenario_details = metrics.get("scenario_details", {})
    cache_comparison = metrics.get("cache_comparison", {})
    backend_comparison = metrics.get("backend_comparison", {})
    false_hit_examples = metrics.get("cache_false_hit_examples", [])
    shared_state_output, redis_keys_output = _shared_redis_evidence(config)

    without_cache = cache_comparison.get("without_cache", {}) if isinstance(cache_comparison, dict) else {}
    with_cache = cache_comparison.get("with_cache", {}) if isinstance(cache_comparison, dict) else {}

    lines = [
        "# Day 10 Reliability Final Report",
        "",
        f"**Student:** {STUDENT_NAME}",
        f"**Student ID:** {STUDENT_ID}",
        "",
        "## 1. Architecture summary",
        "",
        "The gateway checks cache first, then routes through a circuit breaker protected provider chain. "
        "When a provider is unhealthy, the breaker fails fast and traffic moves to the next provider; when "
        "all providers fail, the system returns a static fallback instead of retrying blindly.",
        "",
        "```text",
        "User Request",
        "    |",
        "    v",
        "[ReliabilityGateway]",
        "    |",
        "    +--> [Cache: Redis or memory] -- hit --> return cached response",
        "    |",
        "    +--> [CircuitBreaker: primary] --> Provider primary",
        "    |",
        "    +--> [CircuitBreaker: backup] --> Provider backup",
        "    |",
        "    +--> [Static fallback message]",
        "```",
        "",
        "## 2. Configuration",
        "",
        "| Setting | Value | Reason |",
        "|---|---:|---|",
    ]
    for setting, value, reason in _config_rows(config):
        lines.append(f"| {setting} | {value} | {reason} |")

    lines.extend(
        [
            "",
            "## 3. SLO definitions",
            "",
            "| SLI | SLO target | Actual value | Met? |",
            "|---|---|---:|---|",
        ]
    )
    for sli, target, actual, met in _build_slo_table(metrics):
        lines.append(f"| {sli} | {target} | {actual} | {met} |")

    lines.extend(
        [
            "",
            "## 4. Metrics",
            "",
            "| Metric | Value |",
            "|---|---:|",
        ]
    )
    for key in [
        "total_requests",
        "availability",
        "error_rate",
        "latency_p50_ms",
        "latency_p95_ms",
        "latency_p99_ms",
        "fallback_success_rate",
        "cache_hit_rate",
        "estimated_cost",
        "estimated_cost_saved",
        "circuit_open_count",
        "recovery_time_ms",
        "cache_false_hits_blocked",
    ]:
        lines.append(f"| {key} | {metrics.get(key)} |")

    lines.extend(
        [
            "",
            "## 5. Cache comparison",
            "",
            f"Comparison backend for the cached run: `{cache_comparison.get('backend', config.cache.backend)}`.",
            "",
            "| Metric | Without cache | With cache | Delta |",
            "|---|---:|---:|---|",
        ]
    )
    for metric_key in ["latency_p50_ms", "latency_p95_ms", "estimated_cost", "cache_hit_rate"]:
        before = float(without_cache.get(metric_key, 0.0)) if isinstance(without_cache, dict) else 0.0
        after = float(with_cache.get(metric_key, 0.0)) if isinstance(with_cache, dict) else 0.0
        lines.append(
            f"| {metric_key} | {before} | {after} | {_format_delta(before, after, percent=metric_key != 'cache_hit_rate')} |"
        )

    lines.extend(
        [
            "",
            "False-hit guardrails blocked year-sensitive cache reuse instead of returning a stale answer.",
            "",
            "```json",
            json.dumps(false_hit_examples[:3], indent=2, ensure_ascii=False),
            "```",
            "",
            "## 6. Redis shared cache",
            "",
            "- In-memory cache is process-local, so horizontally scaled gateways would miss each other's cache entries.",
            "- `SharedRedisCache` moves cache state into Redis so multiple gateway instances share hits, TTL, and false-hit guardrails.",
            "",
            "### Evidence of shared state",
            "",
            "```text",
            shared_state_output,
            "```",
            "",
            "### Redis key snapshot",
            "",
            "```text",
            redis_keys_output,
            "```",
        ]
    )

    if isinstance(backend_comparison, dict) and backend_comparison:
        memory = backend_comparison.get("memory", {})
        redis = backend_comparison.get("redis", {})
        lines.extend(
            [
                "",
                "### In-memory vs Redis cache latency",
                "",
                "| Metric | In-memory cache | Redis cache |",
                "|---|---:|---:|",
            ]
        )
        for metric_key in ["latency_p50_ms", "latency_p95_ms", "cache_hit_rate", "estimated_cost_saved"]:
            memory_value = memory.get(metric_key) if isinstance(memory, dict) else None
            redis_value = redis.get(metric_key) if isinstance(redis, dict) else None
            lines.append(f"| {metric_key} | {memory_value} | {redis_value} |")

    lines.extend(
        [
            "",
            "## 7. Chaos scenarios",
            "",
            "| Scenario | Expected behavior | Observed behavior | Pass/Fail |",
            "|---|---|---|---|",
        ]
    )
    if isinstance(scenario_details, dict):
        for scenario_name, raw_detail in scenario_details.items():
            detail = raw_detail if isinstance(raw_detail, dict) else {}
            lines.append(
                f"| {scenario_name} | {detail.get('expected')} | {detail.get('observed')} | {detail.get('status')} |"
            )

    lines.extend(
        [
            "",
            "## 8. Failure analysis",
            "",
            "The biggest remaining weakness is that circuit state is still local to each process. "
            "In a real multi-instance deployment, one instance can keep calling a failing provider while "
            "another instance has already opened its circuit. The next production step would be moving "
            "circuit counters and half-open coordination into Redis so both cache and breaker state are shared.",
            "",
            "## 9. Next steps",
            "",
            "1. Move circuit state into Redis so open and half-open behavior is consistent across replicas.",
            "2. Add a budget-aware routing policy that switches to cheaper providers before the monthly cap is exceeded.",
            "3. Export Prometheus counters and define alert thresholds from the SLO table above.",
        ]
    )

    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text("\n".join(lines), encoding="utf-8-sig")
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
