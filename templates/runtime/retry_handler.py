"""
Simple retry handler for the generated API validation service.
"""
import asyncio
import functools
from typing import Callable, TypeVar, Any
from loguru import logger

T = TypeVar('T')


def _is_retryable(error: Exception) -> bool:
    """
    Decide whether an exception is worth retrying.

    Exceptions carrying an HTTP ``status_code`` (e.g. APIException) are retried
    only for 5xx, 408 (timeout) and 429 (rate limit). Anything else, such as
    transport errors without a status code, is retried.
    """
    status_code = getattr(error, "status_code", None)
    if status_code is None:
        return True
    return status_code >= 500 or status_code in (408, 429)


def with_retry(max_attempts: int = 3, base_delay: float = 1.0):
    """
    Decorator to retry async functions with exponential backoff.

    Args:
        max_attempts: Maximum number of retry attempts
        base_delay: Base delay in seconds between retries
    """
    def decorator(func: Callable[..., T]) -> Callable[..., T]:
        @functools.wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> T:
            last_exception = None

            for attempt in range(max_attempts):
                try:
                    return await func(*args, **kwargs)
                except Exception as e:
                    last_exception = e
                    if not _is_retryable(e):
                        # Client errors (4xx except 408/429) will not succeed
                        # on retry: fail fast instead of hammering the API.
                        raise
                    if attempt < max_attempts - 1:
                        delay = base_delay * (2 ** attempt)
                        logger.warning(
                            f"Attempt {attempt + 1}/{max_attempts} failed: {e}. "
                            f"Retrying in {delay}s..."
                        )
                        await asyncio.sleep(delay)
                    else:
                        logger.error(
                            f"All {max_attempts} attempts failed. Last error: {e}"
                        )

            raise last_exception

        return wrapper
    return decorator


# Made with Bob
