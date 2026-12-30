"""Exception hierarchy for the Live Tennis API.

Every error carries the HTTP status and the parsed body so callers can inspect
the raw response, but the common cases are distinguishable by type alone:

    try:
        analysis = client.get_match_analysis(match_id)
    except UpgradeRequired as exc:
        print(exc.required_tier)   # 'ULTRA'
    except RateLimited as exc:
        time.sleep(exc.retry_after or 60)
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

__all__ = [
    "LiveTennisAPIError",
    "APIStatusError",
    "BadRequest",
    "Unauthorized",
    "UpgradeRequired",
    "NotFound",
    "RateLimited",
    "AbuseThrottled",
    "ServerError",
    "ServiceUnavailable",
    "APIConnectionError",
    "APITimeoutError",
    "MissingDependencyError",
    "PushRefused",
]


class LiveTennisAPIError(Exception):
    """Base class for every error raised by this library."""


class APIConnectionError(LiveTennisAPIError):
    """The request never produced a response (DNS, TLS, refused, dropped)."""


class APITimeoutError(APIConnectionError):
    """The request exceeded the configured timeout."""


class MissingDependencyError(LiveTennisAPIError):
    """An optional dependency the requested feature needs is not installed.

    Raised before any network traffic and never retried — reconnecting cannot
    install a package. The message names the exact install command, e.g.
    ``pip install "livetennisapi[ws]"`` for the WebSocket streamers.
    """


class PushRefused(LiveTennisAPIError):
    """The push feed deterministically refused a connect or subscribe command.

    The server answered the handshake with a non-temporary error reply — an
    unknown channel name, a duplicate subscription, a malformed command.
    Also raised before any connect when ``points=True`` but the token mint's
    channel vocabulary does not advertise the point family: the server's
    point gate is off, or the plan lacks point streams, and subscribing a
    guessed name would only be refused. Repeating the identical handshake
    cannot succeed, so the stream raises instead of reconnecting (each
    reconnect would mint a fresh token, a real REST call, against a refusal
    that can never clear). ``code`` is the server's numeric error code when
    it sent one.
    """

    def __init__(self, message: str, *, code: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class APIStatusError(LiveTennisAPIError):
    """The API returned a non-2xx response."""

    #: Populated by subclasses; used to pick the right class for a status.
    status_code: int = 0

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        body: Any = None,
        headers: Mapping[str, str] | None = None,
        request_url: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.body = body
        self.headers = dict(headers or {})
        self.request_url = request_url

    @property
    def error_code(self) -> str | None:
        """The API's machine-readable code, e.g. ``upgrade_required``."""
        if isinstance(self.body, Mapping):
            code = self.body.get("error")
            if isinstance(code, str):
                return code
        return None

    def __str__(self) -> str:
        base = f"[{self.status_code}] {self.message}"
        if self.request_url:
            base = f"{base} ({self.request_url})"
        return base


class BadRequest(APIStatusError):
    """400 — a query parameter was malformed."""

    status_code = 400


class Unauthorized(APIStatusError):
    """401 — the key is missing, unknown, or disabled."""

    status_code = 401


#: The plans a 403 body may name in ``upgrade_tier``.
_PLANS = frozenset({"FREE", "BASIC", "PRO", "ULTRA"})

#: Where :attr:`UpgradeRequired.required_tier` came from.
_NAMED_SOURCES = ("body", "caller")


def _plan_named_in(body: Any) -> str | None:
    """The plan a refusal body names in ``upgrade_tier``, upper-cased.

    The API names the plan that unlocks the endpoint, for example
    ``{"error": "upgrade_required", "upgrade_tier": "ultra"}``. The value is
    read case-insensitively and kept only when it is a known plan.
    """
    if not isinstance(body, Mapping):
        return None
    value = body.get("upgrade_tier")
    if not isinstance(value, str):
        return None
    plan = value.strip().upper()
    return plan if plan in _PLANS else None


class UpgradeRequired(APIStatusError):
    """403: the endpoint exists but your plan does not unlock it.

    This is not an authentication failure. The key is valid and the plan is
    too low. ``required_tier`` is the plan that unlocks the endpoint. The API
    names it in the 403 body's ``upgrade_tier``, and that answer always wins.
    When the body names none, the SDK uses a plan it knows for certain (the
    live feeds are ULTRA only), and last its own path table.

    ``tier_source`` says which one it was: ``"body"``, ``"caller"``,
    ``"table"``, or ``None`` when nothing is known. The message names a plan
    only for ``"body"`` and ``"caller"``. A plan from the path table can be
    out of date, so the message then says "a higher plan".
    """

    status_code = 403

    def __init__(
        self,
        *args: Any,
        required_tier: str | None = None,
        tier_source: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.required_tier = required_tier
        if tier_source is None and required_tier is not None:
            tier_source = "caller"
        self.tier_source = tier_source

    @property
    def named_tier(self) -> str | None:
        """The plan the API (or a certain caller) named, else ``None``."""
        if self.tier_source in _NAMED_SOURCES:
            return self.required_tier
        return None

    def __str__(self) -> str:
        base = super().__str__()
        needs = f"the {self.named_tier} plan" if self.named_tier else "a higher plan"
        return f"{base}: this endpoint needs {needs}. See https://livetennisapi.com/#pricing"


class NotFound(APIStatusError):
    """404 — no such resource, or no data for it yet."""

    status_code = 404


class RateLimited(APIStatusError):
    """429 — a rate limit was exceeded.

    ``retry_after`` is the number of seconds the API asked you to wait, parsed
    from the ``Retry-After`` header. It is ``None`` when the header is absent
    or unparseable.

    Two windows share this status code, told apart by ``scope``:

    - the per-minute window (``scope`` is ``None``) — wait ``retry_after``
      and go again;
    - the daily cap (``scope == "day"``) — the body carries
      ``limit_per_day`` and ``resets_at``, the absolute instant the day
      quota resets (an ISO-8601 timestamp; it is derived from a local
      midnight, so never assume a UTC midnight). :attr:`resets_at` parses it.

    A third shape, the abuse throttle, is raised as the
    :class:`AbuseThrottled` subclass.
    """

    status_code = 429

    def __init__(self, *args: Any, retry_after: float | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.retry_after = retry_after

    def _body_value(self, key: str) -> Any:
        if isinstance(self.body, Mapping):
            return self.body.get(key)
        return None

    @property
    def scope(self) -> str | None:
        """``"day"`` when the DAILY cap tripped; ``None`` for the minute window."""
        value = self._body_value("scope")
        return value if isinstance(value, str) else None

    @property
    def limit_per_day(self) -> int | None:
        """The tier's daily quota, from the daily-429 body."""
        value = self._body_value("limit_per_day")
        return value if isinstance(value, int) else None

    @property
    def resets_at(self) -> datetime | None:
        """When the daily quota resets — an absolute instant, parsed.

        ``None`` unless this is the daily-cap 429 (or the body's value was
        unparseable, in which case the raw string is still in
        ``exc.body["resets_at"]``).
        """
        value = self._body_value("resets_at")
        if not isinstance(value, str) or not value:
            return None
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None

    def __str__(self) -> str:
        base = super().__str__()
        if self.scope == "day" and self.resets_at is not None:
            return f"{base} — daily quota exhausted, resets at {self.resets_at.isoformat()}"
        if self.retry_after is not None:
            return f"{base} — retry after {self.retry_after:g}s"
        return base


class AbuseThrottled(RateLimited):
    """429 ``abuse_throttled`` — a 24-hour block for chronic over-cap clients.

    This is not the minute window: the API has seen this key hammer through
    its quota repeatedly (usually a retry loop that never backs off) and has
    blocked it for a day. ``retry_at_epoch`` is the Unix timestamp when the
    block lifts. Fix the retry loop before then — reconnect storms are what
    earn this response in the first place. The SDK never auto-retries it.
    """

    status_code = 429

    @property
    def retry_at_epoch(self) -> int | None:
        """Unix timestamp when the block lifts, from the response body."""
        value = self._body_value("retry_at_epoch")
        return value if isinstance(value, int) else None

    @property
    def retry_at(self) -> datetime | None:
        """:attr:`retry_at_epoch` as an aware UTC datetime."""
        epoch = self.retry_at_epoch
        if epoch is None:
            return None
        return datetime.fromtimestamp(epoch, tz=timezone.utc)

    def __str__(self) -> str:
        base = APIStatusError.__str__(self)
        if self.retry_at is not None:
            return f"{base} — abuse-throttled until {self.retry_at.isoformat()}; fix the retry loop"
        return f"{base} — abuse-throttled for 24h; fix the retry loop"


class ServerError(APIStatusError):
    """5xx — the API failed to serve the request."""

    status_code = 500


class ServiceUnavailable(ServerError):
    """503 — the public surface is disabled or the service is down."""

    status_code = 503


#: Status code -> exception class. Anything unmapped falls back by class.
_STATUS_MAP: dict[int, type[APIStatusError]] = {
    400: BadRequest,
    401: Unauthorized,
    403: UpgradeRequired,
    404: NotFound,
    429: RateLimited,
    503: ServiceUnavailable,
}


def error_for_status(status_code: int) -> type[APIStatusError]:
    """Pick the exception class for a status code."""
    if status_code in _STATUS_MAP:
        return _STATUS_MAP[status_code]
    if status_code >= 500:
        return ServerError
    return APIStatusError
