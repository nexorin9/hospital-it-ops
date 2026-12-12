"""@retry decorator: success, transient failure, exhausted failure."""

from __future__ import annotations

import pytest

from itops.common.retry import MaxRetriesExceeded, retry


def test_retry_returns_on_first_success():
    calls = {"n": 0}

    @retry(attempts=3, min_seconds=0.01, max_seconds=0.05, exceptions=(ConnectionError,))
    def fn():
        calls["n"] += 1
        return "ok"

    assert fn() == "ok"
    assert calls["n"] == 1


def test_retry_recovers_after_transient_failure():
    calls = {"n": 0}

    @retry(attempts=3, min_seconds=0.01, max_seconds=0.05, exceptions=(ConnectionError,))
    def fn():
        calls["n"] += 1
        if calls["n"] < 3:
            raise ConnectionError("transient")
        return "ok-3"

    assert fn() == "ok-3"
    assert calls["n"] == 3


def test_retry_exhausts_and_raises():
    calls = {"n": 0}

    @retry(attempts=2, min_seconds=0.01, max_seconds=0.05, exceptions=(TimeoutError,))
    def fn():
        calls["n"] += 1
        raise TimeoutError("nope")

    with pytest.raises(MaxRetriesExceeded) as exc:
        fn()
    assert "E010" in str(exc.value)
    # attempts+last (tenacity counts the final failed attempt) should be >= 2
    assert calls["n"] >= 2


def test_retry_does_not_swallow_other_exceptions():
    @retry(attempts=3, min_seconds=0.01, max_seconds=0.05, exceptions=(ConnectionError,))
    def fn():
        raise ValueError("not retryable")

    with pytest.raises(ValueError):
        fn()
