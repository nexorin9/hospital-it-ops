"""Exponential-backoff retry decorator with whitelisted exceptions."""

from __future__ import annotations

import logging
from functools import wraps
from typing import Callable, Iterable, Type, TypeVar

from tenacity import (
    RetryError,
    Retrying,
    stop_after_attempt,
    wait_exponential,
    retry_if_exception_type,
)

from itops.common.errors import format_error

log = logging.getLogger("itops.retry")


T = TypeVar("T")


DEFAULT_EXCEPTIONS: tuple[Type[BaseException], ...] = (
    TimeoutError,
    ConnectionError,
)


class MaxRetriesExceeded(Exception):
    """Raised when the retry limit is hit (after attempts exhausted)."""

    def __init__(self, message: str, last_exception: BaseException | None = None) -> None:
        super().__init__(message)
        self.last_exception = last_exception


def retry(
    *,
    attempts: int = 3,
    min_seconds: float = 4.0,
    max_seconds: float = 10.0,
    exceptions: Iterable[Type[BaseException]] = DEFAULT_EXCEPTIONS,
) -> Callable[[Callable[..., T]], Callable[..., T]]:
    """Decorator factory with project defaults.

    Catches :class:`tenacity.RetryError` (raised when ``stop_after_attempt`` trips)
    and re-raises as :class:`MaxRetriesExceeded` with the underlying error message
    prefixed by the ``E010`` exit code.
    """

    exc_tuple = tuple(exceptions)

    def decorator(fn: Callable[..., T]) -> Callable[..., T]:
        @wraps(fn)
        def wrapper(*args, **kwargs) -> T:
            try:
                for attempt in Retrying(
                    stop=stop_after_attempt(attempts),
                    wait=wait_exponential(min=min_seconds, max=max_seconds),
                    retry=retry_if_exception_type(exc_tuple),
                    reraise=False,
                ):
                    with attempt:
                        return fn(*args, **kwargs)
            except RetryError as exc:
                # last attempt's exception is in exc.last_attempt.exception()
                last = exc.last_attempt.exception() if exc.last_attempt else None
                msg = str(last) if last is not None else str(exc)
                log.warning("retry exhausted: fn=%s err=%s", fn.__name__, msg)
                raise MaxRetriesExceeded(format_error("E010", msg), last_exception=last) from exc
            # Defensive fallback: should be unreachable
            raise MaxRetriesExceeded(format_error("E010", "retry exhausted"), last_exception=None)

        return wrapper

    return decorator


__all__ = ["retry", "MaxRetriesExceeded"]
