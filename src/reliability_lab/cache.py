from __future__ import annotations

import hashlib
import re
import threading
import time
from dataclasses import dataclass
from typing import Any

# ---------------------------------------------------------------------------
# Shared utilities - use these in both ResponseCache and SharedRedisCache
# ---------------------------------------------------------------------------

PRIVACY_PATTERNS = re.compile(
    r"\b(balance|password|credit.card|ssn|social.security|user.\d+|account.\d+)\b",
    re.IGNORECASE,
)
TOKEN_PATTERNS = re.compile(r"[a-z0-9]+")
HIGH_RISK_LABELS = {"privacy", "high"}


def _is_uncacheable(query: str) -> bool:
    """Return True if query contains privacy-sensitive keywords."""
    return bool(PRIVACY_PATTERNS.search(query))


def _looks_like_false_hit(query: str, cached_key: str) -> bool:
    """Return True if query and cached key contain different 4-digit numbers (years, IDs)."""
    nums_q = set(re.findall(r"\b\d{4}\b", query))
    nums_c = set(re.findall(r"\b\d{4}\b", cached_key))
    return bool(nums_q and nums_c and nums_q != nums_c)


def _normalize_text(text: str) -> str:
    return " ".join(TOKEN_PATTERNS.findall(text.lower()))


def _token_set(text: str) -> set[str]:
    return set(_normalize_text(text).split())


def _char_ngrams(text: str, size: int = 3) -> set[str]:
    normalized = _normalize_text(text).replace(" ", "_")
    if not normalized:
        return set()
    if len(normalized) <= size:
        return {normalized}
    return {normalized[i : i + size] for i in range(len(normalized) - size + 1)}


def _jaccard(left: set[str], right: set[str]) -> float:
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def _metadata_disallows_cache(metadata: dict[str, str]) -> bool:
    risk = metadata.get("expected_risk", "").strip().lower()
    cacheable = metadata.get("cacheable", "true").strip().lower()
    return risk in HIGH_RISK_LABELS or cacheable == "false"


# ---------------------------------------------------------------------------
# In-memory cache (existing)
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class CacheEntry:
    key: str
    value: str
    created_at: float
    metadata: dict[str, str]


class ResponseCache:
    """Deterministic in-memory cache with TTL, privacy checks, and false-hit guardrails."""

    def __init__(self, ttl_seconds: int, similarity_threshold: float):
        self.ttl_seconds = ttl_seconds
        self.similarity_threshold = similarity_threshold
        self._entries: list[CacheEntry] = []
        self.false_hit_log: list[dict[str, object]] = []
        self.hit_log: list[dict[str, object]] = []
        self.last_hit_metadata: dict[str, str] | None = None
        self._lock: Any = threading.RLock()

    def get(self, query: str) -> tuple[str | None, float]:
        if _is_uncacheable(query):
            self.last_hit_metadata = None
            return None, 0.0

        best_entry: CacheEntry | None = None
        best_score = 0.0
        now = time.time()
        with self._lock:
            self.last_hit_metadata = None
            self._entries = [entry for entry in self._entries if now - entry.created_at <= self.ttl_seconds]
            for entry in self._entries:
                score = self.similarity(query, entry.key)
                if score > best_score:
                    best_score = score
                    best_entry = entry

            if best_entry is not None and best_score >= self.similarity_threshold:
                if _looks_like_false_hit(query, best_entry.key):
                    self.false_hit_log.append(
                        {"query": query, "cached_key": best_entry.key, "score": round(best_score, 4)}
                    )
                    return None, best_score

                self.last_hit_metadata = dict(best_entry.metadata)
                self.hit_log.append(
                    {"query": query, "cached_key": best_entry.key, "score": round(best_score, 4)}
                )
                return best_entry.value, best_score

        return None, best_score

    def set(self, query: str, value: str, metadata: dict[str, str] | None = None) -> None:
        entry_metadata = metadata or {}
        if _is_uncacheable(query) or _metadata_disallows_cache(entry_metadata):
            return

        with self._lock:
            normalized_query = _normalize_text(query)
            self._entries = [entry for entry in self._entries if _normalize_text(entry.key) != normalized_query]
            self._entries.append(CacheEntry(query, value, time.time(), dict(entry_metadata)))

    @staticmethod
    def similarity(a: str, b: str) -> float:
        """Deterministic similarity with exact-match, token overlap, and character overlap."""
        normalized_a = _normalize_text(a)
        normalized_b = _normalize_text(b)
        if not normalized_a or not normalized_b:
            return 0.0
        if normalized_a == normalized_b:
            return 1.0

        token_score = _jaccard(_token_set(normalized_a), _token_set(normalized_b))
        char_score = _jaccard(_char_ngrams(normalized_a), _char_ngrams(normalized_b))
        numbers_a = set(re.findall(r"\b\d+\b", normalized_a))
        numbers_b = set(re.findall(r"\b\d+\b", normalized_b))
        number_score = 1.0 if numbers_a == numbers_b or (not numbers_a and not numbers_b) else 0.0
        return round((0.55 * token_score) + (0.35 * char_score) + (0.10 * number_score), 4)


# ---------------------------------------------------------------------------
# Redis shared cache (new)
# ---------------------------------------------------------------------------


class SharedRedisCache:
    """Redis-backed shared cache for multi-instance deployments."""

    def __init__(
        self,
        redis_url: str,
        ttl_seconds: int,
        similarity_threshold: float,
        prefix: str = "rl:cache:",
    ):
        import redis as redis_lib

        self.ttl_seconds = ttl_seconds
        self.similarity_threshold = similarity_threshold
        self.prefix = prefix
        self.false_hit_log: list[dict[str, object]] = []
        self.hit_log: list[dict[str, object]] = []
        self.last_hit_metadata: dict[str, str] | None = None
        self._redis: Any = redis_lib.Redis.from_url(redis_url, decode_responses=True)

    def ping(self) -> bool:
        """Check Redis connectivity."""
        try:
            return bool(self._redis.ping())
        except Exception:
            return False

    def get(self, query: str) -> tuple[str | None, float]:
        """Look up a cached response from Redis."""
        if _is_uncacheable(query):
            self.last_hit_metadata = None
            return None, 0.0

        self.last_hit_metadata = None
        exact_key = f"{self.prefix}{self._query_hash(query)}"
        try:
            exact_entry = self._redis.hgetall(exact_key)
            if exact_entry:
                response = exact_entry.get("response")
                if response is not None:
                    self.last_hit_metadata = {
                        key: value for key, value in exact_entry.items() if key not in {"query", "response"}
                    }
                    self.hit_log.append({"query": query, "cached_key": query, "score": 1.0})
                    return response, 1.0

            best_entry: dict[str, str] | None = None
            best_query: str | None = None
            best_score = 0.0
            for cache_key in self._redis.scan_iter(f"{self.prefix}*"):
                entry = self._redis.hgetall(cache_key)
                cached_query = entry.get("query")
                if not cached_query:
                    continue
                score = ResponseCache.similarity(query, cached_query)
                if score > best_score:
                    best_score = score
                    best_entry = entry
                    best_query = cached_query

            if best_entry is not None and best_query is not None and best_score >= self.similarity_threshold:
                if _looks_like_false_hit(query, best_query):
                    self.false_hit_log.append(
                        {"query": query, "cached_key": best_query, "score": round(best_score, 4)}
                    )
                    return None, best_score

                response = best_entry.get("response")
                if response is not None:
                    self.last_hit_metadata = {
                        key: value for key, value in best_entry.items() if key not in {"query", "response"}
                    }
                    self.hit_log.append(
                        {"query": query, "cached_key": best_query, "score": round(best_score, 4)}
                    )
                    return response, best_score
            return None, best_score
        except Exception:
            return None, 0.0

    def set(self, query: str, value: str, metadata: dict[str, str] | None = None) -> None:
        """Store a response in Redis with TTL."""
        entry_metadata = metadata or {}
        if _is_uncacheable(query) or _metadata_disallows_cache(entry_metadata):
            return

        key = f"{self.prefix}{self._query_hash(query)}"
        payload = {"query": query, "response": value}
        payload.update({meta_key: str(meta_value) for meta_key, meta_value in entry_metadata.items()})
        try:
            self._redis.hset(key, mapping=payload)
            self._redis.expire(key, self.ttl_seconds)
        except Exception:
            return

    def flush(self) -> None:
        """Remove all entries with this cache prefix (for testing)."""
        try:
            for key in self._redis.scan_iter(f"{self.prefix}*"):
                self._redis.delete(key)
        except Exception:
            return

    def close(self) -> None:
        """Close Redis connection."""
        if self._redis is not None:
            self._redis.close()

    @staticmethod
    def _query_hash(query: str) -> str:
        """Deterministic short hash for a query string."""
        return hashlib.md5(query.lower().strip().encode()).hexdigest()[:12]
