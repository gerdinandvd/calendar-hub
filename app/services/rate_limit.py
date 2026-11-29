"""Legacy rate-limiter facade re-exporting InMemoryRateLimiter."""

from app.adapters.system import InMemoryRateLimiter as RateLimiter

__all__ = ["RateLimiter"]
