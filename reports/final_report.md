# Day 10 Reliability Final Report

**Student:** Mai Tấn Thành
**Student ID:** 2A202600127

## 1. Architecture summary

The gateway checks cache first, then routes through a circuit breaker protected provider chain. When a provider is unhealthy, the breaker fails fast and traffic moves to the next provider; when all providers fail, the system returns a static fallback instead of retrying blindly.

```text
User Request
    |
    v
[ReliabilityGateway]
    |
    +--> [Cache: Redis or memory] -- hit --> return cached response
    |
    +--> [CircuitBreaker: primary] --> Provider primary
    |
    +--> [CircuitBreaker: backup] --> Provider backup
    |
    +--> [Static fallback message]
```

## 2. Configuration

| Setting | Value | Reason |
|---|---:|---|
| failure_threshold | 3 | Trips after repeated failures without opening on a single transient error. |
| reset_timeout_seconds | 2.0 | Short enough to recover quickly, long enough to avoid hammering a dead provider. |
| success_threshold | 1 | One successful half-open probe is enough to restore a healthy provider. |
| cache TTL | 300 | Five-minute freshness window for FAQ and policy answers without keeping stale data too long. |
| similarity_threshold | 0.92 | High default threshold keeps semantic reuse conservative and shifts risky cases to exact matches. |
| cache backend | redis | Redis is the submission default so multi-instance cache sharing is exercised during grading. |
| load_test requests | 120 | Large enough to trigger cache reuse, fallback behavior, and circuit transitions in one run. |
| load_test concurrency | 10 | Exercises the gateway under concurrent load instead of only sequential traffic. |

## 3. SLO definitions

| SLI | SLO target | Actual value | Met? |
|---|---|---:|---|
| Availability | >= 0.99 | 1.0000 | Yes |
| Latency P95 | < 900 ms | 508.35 | Yes |
| Fallback success rate | >= 0.95 | 1.0000 | Yes |
| Cache hit rate | >= 0.10 | 0.1656 | Yes |
| Recovery time | < 5000 ms | 817.66 | Yes |

## 4. Metrics

| Metric | Value |
|---|---:|
| total_requests | 640 |
| availability | 1.0 |
| error_rate | 0.0 |
| latency_p50_ms | 236.67 |
| latency_p95_ms | 508.35 |
| latency_p99_ms | 539.74 |
| fallback_success_rate | 1.0 |
| cache_hit_rate | 0.1656 |
| estimated_cost | 0.244138 |
| estimated_cost_saved | 0.06351 |
| circuit_open_count | 7 |
| recovery_time_ms | 817.66 |
| cache_false_hits_blocked | 2 |

## 5. Cache comparison

Comparison backend for the cached run: `redis`.

| Metric | Without cache | With cache | Delta |
|---|---:|---:|---|
| latency_p50_ms | 210.81 | 1.44 | -99.3% |
| latency_p95_ms | 237.7 | 228.47 | -3.9% |
| estimated_cost | 0.06994 | 0.02502 | -64.2% |
| cache_hit_rate | 0.0 | 0.65 | +0.6500 |

False-hit guardrails blocked year-sensitive cache reuse instead of returning a stale answer.

```json
[
  {
    "query": "Summarize refund policy for 2024 deadline",
    "cached_key": "Summarize refund policy for 2026 deadline",
    "score": 0.6929
  },
  {
    "query": "Summarize refund policy for 2024 deadline",
    "cached_key": "Summarize refund policy for 2026 deadline",
    "score": 0.6929
  }
]
```

## 6. Redis shared cache

- In-memory cache is process-local, so horizontally scaled gateways would miss each other's cache entries.
- `SharedRedisCache` moves cache state into Redis so multiple gateway instances share hits, TTL, and false-hit guardrails.

### Evidence of shared state

```text
cache_one.set('shared cache probe', 'shared response')
cache_two.get('shared cache probe') -> value='shared response', score=1.00
```

### Redis key snapshot

```text
(no rl:cache keys found)
```

### In-memory vs Redis cache latency

| Metric | In-memory cache | Redis cache |
|---|---:|---:|
| latency_p50_ms | 0.39 | 1.44 |
| latency_p95_ms | 233.04 | 228.47 |
| cache_hit_rate | 0.6583 | 0.65 |
| estimated_cost_saved | 0.04129 | 0.05135 |

## 7. Chaos scenarios

| Scenario | Expected behavior | Observed behavior | Pass/Fail |
|---|---|---|---|
| primary_timeout_100 | Primary opens quickly; backup serves nearly all traffic; no static fallback. | availability=1.000, fallback_rate=1.000, cache_hit_rate=0.000, opens=2, providers[backup=120], false_hits_blocked=0 | pass |
| primary_flaky_50 | Primary and backup both serve traffic; circuit opens at least once. | availability=1.000, fallback_rate=1.000, cache_hit_rate=0.000, opens=3, providers[backup=98, primary=22], false_hits_blocked=0 | pass |
| all_healthy | Primary serves all traffic; backup stays idle; no circuit opens. | availability=1.000, fallback_rate=0.000, cache_hit_rate=0.000, opens=0, providers[primary=80], false_hits_blocked=0 | pass |
| cache_stale_candidate | Year-sensitive prompts should be blocked as false hits even with a low threshold. | availability=1.000, fallback_rate=0.000, cache_hit_rate=0.850, opens=0, providers[primary=6], false_hits_blocked=2 | pass |
| warm_cache_faq_burst | redis cache should warm quickly and save cost on repeated prompts. | availability=1.000, fallback_rate=0.000, cache_hit_rate=0.900, opens=0, providers[primary=8], false_hits_blocked=0 | pass |
| concurrent_load_200 | Concurrent load should stay available with acceptable tail latency. | availability=1.000, fallback_rate=1.000, cache_hit_rate=0.000, opens=2, providers[backup=87, primary=113], false_hits_blocked=0 | pass |

## 8. Failure analysis

The biggest remaining weakness is that circuit state is still local to each process. In a real multi-instance deployment, one instance can keep calling a failing provider while another instance has already opened its circuit. The next production step would be moving circuit counters and half-open coordination into Redis so both cache and breaker state are shared.

## 9. Next steps

1. Move circuit state into Redis so open and half-open behavior is consistent across replicas.
2. Add a budget-aware routing policy that switches to cheaper providers before the monthly cap is exceeded.
3. Export Prometheus counters and define alert thresholds from the SLO table above.