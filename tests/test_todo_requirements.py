from reliability_lab.cache import ResponseCache


def test_semantic_cache_blocks_false_hit_for_different_years() -> None:
    cache = ResponseCache(ttl_seconds=60, similarity_threshold=0.3)

    cache.set("Summarize refund policy for 2024 deadline", "Old refund policy")
    cached, score = cache.get("Summarize refund policy for 2026 deadline")

    assert cached is None
    assert score > 0
    assert len(cache.false_hit_log) == 1


def test_privacy_sensitive_queries_are_not_cached() -> None:
    cache = ResponseCache(ttl_seconds=60, similarity_threshold=0.3)

    cache.set("account balance for user 123", "sensitive")
    cached, score = cache.get("account balance for user 123")

    assert cached is None
    assert score == 0.0
