"""Bearer-token check and failed-attempt limit on the WebSocket upgrade request (SPEC section 7).
"""

import hmac
import time
from collections import deque
from collections.abc import Callable

# MARK: - Token check


def bearer_token(authorization: str | None) -> str | None:
    """Returns the token from an `Authorization: Bearer <token>` header value."""
    if not authorization:
        return None
    scheme, _, token = authorization.strip().partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token or " " in token:
        return None
    return token


def authorized(authorization: str | None, tokens: list[str]) -> bool:
    """Compares the presented token with every configured token in constant time.

    Every configured token is compared, whatever the outcome of earlier
    comparisons, so timing does not reveal which token (if any) matched.
    """
    presented = (bearer_token(authorization) or "").encode()
    matched = False
    for token in tokens:
        matched |= hmac.compare_digest(presented, token.encode())
    return matched and bool(presented)


# MARK: - Failed-attempt limit


class FailureLimiter:
    """Blocks a client after too many failed token checks within a sliding window.

    While a client is blocked, every upgrade from it is refused, including one
    with a valid token, so guessing cannot continue. Only failures count; the
    window clears them as they age out.
    """

    MAX_CLIENTS = 10_000

    def __init__(self, limit: int, window_seconds: float, clock: Callable[[], float] = time.monotonic):
        self.limit = limit
        self.window_seconds = window_seconds
        self._clock = clock
        self._failures: dict[str, deque[float]] = {}

    def retry_after(self, client: str) -> float | None:
        """Seconds until the client may try again, or `None` when it is not blocked."""
        now = self._clock()
        failures = self._prune(client, now)
        if failures is None or len(failures) < self.limit:
            return None
        return max(self.window_seconds - (now - failures[0]), 0.0)

    def record_failure(self, client: str):
        now = self._clock()
        if client not in self._failures and len(self._failures) >= self.MAX_CLIENTS:
            # Bound memory under a flood of distinct clients: drop the oldest entry.
            self._failures.pop(next(iter(self._failures)))
        failures = self._failures.setdefault(client, deque())
        failures.append(now)
        self._prune(client, now)

    def _prune(self, client: str, now: float) -> deque[float] | None:
        failures = self._failures.get(client)
        if failures is None:
            return None
        while failures and now - failures[0] >= self.window_seconds:
            failures.popleft()
        if not failures:
            del self._failures[client]
            return None
        return failures


def client_key(headers, peer_host: str | None) -> str:
    """The client address the limit is keyed by.

    Cloudflare's edge sets `CF-Connecting-IP` on requests through the tunnel
    and overwrites any value the client sent. When the proxy sits on loopback
    (such as Axonwall's Caddy edge), `X-Real-IP` also identifies the caller.
    """
    if peer_host in (None, "127.0.0.1", "::1", "testclient"):
        forwarded = headers.get("cf-connecting-ip") or headers.get("x-real-ip")
        if forwarded:
            return forwarded
    return headers.get("cf-connecting-ip") or peer_host or "unknown"
