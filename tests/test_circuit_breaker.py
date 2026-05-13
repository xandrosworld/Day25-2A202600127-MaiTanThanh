import time

import pytest

from reliability_lab.circuit_breaker import CircuitBreaker, CircuitOpenError, CircuitState


def test_circuit_breaker_recovers_through_half_open_probe() -> None:
    breaker = CircuitBreaker("primary", failure_threshold=1, reset_timeout_seconds=0.01)

    with pytest.raises(RuntimeError):
        breaker.call(lambda: (_ for _ in ()).throw(RuntimeError("boom")))

    assert breaker.state == CircuitState.OPEN

    with pytest.raises(CircuitOpenError):
        breaker.call(lambda: "blocked")

    time.sleep(0.02)
    assert breaker.allow_request() is True
    assert breaker.state == CircuitState.HALF_OPEN
    assert breaker.allow_request() is False

    breaker.record_success()

    assert breaker.state == CircuitState.CLOSED
    assert [entry["to"] for entry in breaker.transition_log] == ["open", "half_open", "closed"]
