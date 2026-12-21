"""The only place this server talks to the network.

Three rules from 01 "스키마와 보안 기준" and 03 [3] are enforced structurally here rather
than by convention:

* **The host set is hard-coded.** :func:`build_url` is the only URL constructor, it takes a
  host and pre-split path segments, and it refuses any host outside :data:`ALLOWED_HOSTS`.
  A caller cannot pass a URL through, so there is no path from user input to a request
  target. Redirects are *not* followed by the client; each hop is re-checked here.
* **Every limit is applied on the always-executed path.** Size is enforced while streaming
  (a declared ``Content-Length`` is only an early exit, never the authority), and each
  attempt runs under its own :func:`asyncio.timeout`.
* **A failed lookup is a value, not an exception** (03: ``LookupFailed``는 값이다). If a
  lookup failure escaped as an exception it would be caught somewhere up the stack and
  would never reach the decision procedure, which has an explicit branch for it.
  :class:`asyncio.CancelledError` is the single deliberate exception: cancellation is the
  caller withdrawing the question, not the registry failing to answer it.
* **Only a transient failure is tried again, and only once.** A dropped connection, an
  attempt timeout or a 500/502/503/504 says nothing about the document, so one more
  attempt is cheap insurance against reporting ``lookup_failed`` for a blip. A 404, a 429,
  any other status, a bad body or a refused redirect is an answer, and asking again would
  only repeat it (or, for 429, make it worse). The call-level budget still bounds the total.
"""

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.metadata import version
from typing import Final, Protocol, assert_never
from urllib.parse import quote, urljoin, urlsplit

import httpx2

from dependency_compat_mcp.domain.errors import InvariantViolation

__all__ = [
    "ALLOWED_HOSTS",
    "DEFAULT_ATTEMPT_TIMEOUT",
    "DEFAULT_REQUEST_BUDGET",
    "DEFAULT_RETRY_DELAY",
    "MAX_ATTEMPTS",
    "MAX_REDIRECTS",
    "MAX_RESPONSE_BYTES",
    "MAX_TRIMMED_RESPONSE_BYTES",
    "BytesFetcher",
    "HttpBytesOk",
    "HttpBytesResult",
    "HttpFailed",
    "HttpNotFound",
    "HttpOk",
    "HttpResult",
    "HttpxJsonFetcher",
    "InvalidRequestTarget",
    "JsonFetcher",
    "build_url",
]

_logger: Final = logging.getLogger(__name__)

ALLOWED_HOSTS: Final[frozenset[str]] = frozenset(
    {
        # Package registries.
        "pypi.org",
        "registry.npmjs.org",
        # Runtime release existence and dates.
        "www.python.org",
        "nodejs.org",
        # Runtime support lifecycle (end-of-life) schedules.
        "peps.python.org",
        "raw.githubusercontent.com",
        # PyPI's file host. Only the core metadata PyPI publishes next to a wheel is read
        # (PEP 658), and only when its digest matches the one pypi.org lists for it.
        "files.pythonhosted.org",
    }
)
"""Every host this server may open a connection to. Display-only URLs are not listed.

Each entry is the publisher of record for the facts read from it: python.org and nodejs.org
serve their own release indexes, peps.python.org serves the CPython release cycle the
devguide itself reads, ``raw.githubusercontent.com`` serves ``nodejs/Release``'s
``schedule.json``, which is where the Node.js project publishes its support schedule, and
``files.pythonhosted.org`` is where PyPI itself stores each release's files.
Adding a host widens what this server will treat as fact and requires human review.
"""

MAX_RESPONSE_BYTES: Final = 5 * 1024 * 1024
"""Body ceiling. No upstream response may decide this server's memory use."""

MAX_TRIMMED_RESPONSE_BYTES: Final = 48 * 1024 * 1024
"""Body ceiling for a document read with ``keep``, of which only a few top-level keys stay.

Such a document is walked without building what it drops (see :func:`_parse_trimmed`),
so the extra room costs the body's bytes and nothing more, not the many times larger
object tree a plain parse would build. npm's full package documents
(packuments) need it: react's is 7 MiB, typescript's 16 MiB and vite's 37 MiB, and the
only part read is their ``time`` map of a few hundred KiB.
"""

DEFAULT_ATTEMPT_TIMEOUT: Final = 5.0
"""Seconds for one HTTP attempt, including reading its body."""

DEFAULT_REQUEST_BUDGET: Final = 15.0
"""Seconds for a whole tool call.

Enforced by the evidence-collection service that owns the ``asyncio.TaskGroup``, not here:
one fetcher cannot see how many lookups share the budget. Exceeding it is a
``LookupFailed`` value and therefore ``unknown / lookup_failed``, never a tool error.
"""

DEFAULT_RETRY_DELAY: Final = 0.25
"""Seconds to wait before the one retry of a transient failure."""

MAX_ATTEMPTS: Final = 2
"""Attempts per lookup: the first, and one retry when the first failed transiently."""

_TRANSIENT_STATUSES: Final[frozenset[int]] = frozenset({500, 502, 503, 504})
"""Server-side statuses that describe the moment rather than the document.

501 and 505 are left out: they say the server will never answer this request.
"""

MAX_REDIRECTS: Final = 3
"""Redirect hops allowed. Each hop's host is re-validated against the allowlist."""

# Read from the installed distribution, like `__version__`, so a release cannot ship with a
# User-Agent naming an older one: registries use it to tell clients apart when they
# contact an operator or rate-limit, and a stale version points them at the wrong code.
_REQUEST_HEADERS: Final[dict[str, str]] = {
    "accept": "application/json",
    "user-agent": (
        f"dependency-compat-mcp/{version('dependency-compat-mcp')} "
        "(+https://github.com/dongju93/dependency-compat-mcp)"
    ),
}
_RAW_REQUEST_HEADERS: Final[dict[str, str]] = {
    **_REQUEST_HEADERS,
    "accept": "*/*",
}


class InvalidRequestTarget(InvariantViolation):
    """A URL was assembled for a host outside :data:`ALLOWED_HOSTS`.

    This is an :class:`~dependency_compat_mcp.domain.errors.InvariantViolation` rather than
    a lookup failure because hosts are literals in this repository: reaching it means the
    server's own code is wrong, and 03 step 7 requires such defects to surface as a tool
    error instead of hiding inside a normal ``unknown`` verdict.
    """

    __slots__ = ("host",)

    def __init__(self, host: str) -> None:
        allowed = ", ".join(sorted(ALLOWED_HOSTS))
        super().__init__(f"host {host!r} is not in the registry allowlist ({allowed}).")
        self.host = host


# --------------------------------------------------------------------------------------
# Result values
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class HttpOk:
    """A 2xx response whose body parsed as JSON.

    ``payload`` is deliberately typed ``object``: nothing below the adapter may assume the
    registry returned the shape it documents.
    """

    url: str
    payload: object
    retrieved_at: datetime


@dataclass(frozen=True, slots=True)
class HttpNotFound:
    """A 404. The distinction from :class:`HttpFailed` is what keeps 03 step 0 honest:
    "we could not look" and "it is not there" lead to different verdicts."""

    url: str


@dataclass(frozen=True, slots=True)
class HttpFailed:
    """A lookup that did not produce a document.

    ``detail`` is a **stable code**, never prose, because it is copied into
    ``SourceCheck.detail`` which 04 exposes to callers who branch on it. The codes are:
    ``timeout``, ``transport_error``, ``invalid_json``, ``response_too_large``,
    ``rate_limited``, ``unexpected_status``, ``host_not_allowed``, ``too_many_redirects``.
    """

    url: str
    detail: str


type HttpResult = HttpOk | HttpNotFound | HttpFailed


@dataclass(frozen=True, slots=True)
class HttpBytesOk:
    """A 2xx response whose body is kept as bytes, for a document that is not JSON."""

    url: str
    body: bytes
    retrieved_at: datetime


type HttpBytesResult = HttpBytesOk | HttpNotFound | HttpFailed


class JsonFetcher(Protocol):
    """What an adapter needs from the network, and nothing more.

    Adapters depend on this rather than on :class:`httpx2.AsyncClient` so that the whole
    adapter test suite runs against an in-memory fake and never touches a socket.
    """

    async def get_json(
        self, url: str, *, keep: frozenset[str] | None = None
    ) -> HttpResult:
        """Fetch ``url`` and parse it as JSON.

        With ``keep``, the document may be as large as :data:`MAX_TRIMMED_RESPONSE_BYTES`,
        and its top-level object keeps only the keys in ``keep``. Each kept value is
        parsed as it is, but must itself fit within :data:`MAX_RESPONSE_BYTES`.
        """
        ...


class BytesFetcher(Protocol):
    """Fetches a document that is not JSON, under the same limits as :class:`JsonFetcher`."""

    async def get_bytes(self, url: str) -> HttpBytesResult:
        """Fetch ``url`` and return its body, at most :data:`MAX_RESPONSE_BYTES` long."""
        ...


# --------------------------------------------------------------------------------------
# URL construction
# --------------------------------------------------------------------------------------


def build_url(host: str, *segments: str) -> str:
    """Assemble an ``https`` URL from a hard-coded host and percent-encoded segments.

    Segments are encoded individually with ``safe="@"``: ``/`` must become ``%2F`` so a
    scoped npm name stays one path segment, while ``@`` is a legal ``pchar`` in RFC 3986
    and is what both registries expect to see unescaped.

    Raises:
        InvalidRequestTarget: when ``host`` is not in :data:`ALLOWED_HOSTS`.
    """
    if host not in ALLOWED_HOSTS:
        raise InvalidRequestTarget(host)
    path = "/".join(_quote_segment(segment) for segment in segments)
    return f"https://{host}/{path}"


def _quote_segment(segment: str) -> str:
    return quote(segment, safe="@")


def _allowed_host_of(url: str) -> str | None:
    """The host of ``url`` when the URL is https and on the allowlist, else ``None``."""
    parts = urlsplit(url)
    if parts.scheme != "https":
        return None
    host = parts.hostname
    if host is None or host.lower() not in ALLOWED_HOSTS:
        return None
    return host.lower()


# --------------------------------------------------------------------------------------
# Fetcher
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Redirect:
    """Internal: a hop that must be re-validated before it is taken."""

    location: str


@dataclass(frozen=True, slots=True)
class _Transient:
    """Internal: a failure worth one more attempt. Callers only ever see ``failure``."""

    failure: HttpFailed


def _utc_now() -> datetime:
    return datetime.now(UTC)


class HttpxJsonFetcher:
    """A :class:`JsonFetcher` over ``httpx2`` with the 01/03 limits wired in.

    Args:
        client: An existing client to borrow. It must have ``follow_redirects`` disabled -
            httpx's own redirect handling would bypass the per-hop allowlist check. A
            borrowed client is *not* closed by :meth:`aclose`; whoever created it owns it.
        attempt_timeout: Wall-clock seconds for one attempt, body included.
        max_bytes: Body ceiling; the stream is abandoned as soon as it is exceeded.
        max_trimmed_bytes: Body ceiling for a call with ``keep``. Never below ``max_bytes``.
        clock: Source of ``retrieved_at``. Injected so fixture tests are byte-stable -
            03 requires the same fixture to produce the same output twice.
        retry_delay: Seconds to wait before retrying a transient failure.
        sleep: How that wait is spent. Injected so tests can observe it without waiting.
    """

    __slots__ = (
        "_attempt_timeout",
        "_client",
        "_clock",
        "_max_bytes",
        "_max_trimmed_bytes",
        "_owns_client",
        "_retry_delay",
        "_sleep",
    )

    def __init__(
        self,
        *,
        client: httpx2.AsyncClient | None = None,
        attempt_timeout: float = DEFAULT_ATTEMPT_TIMEOUT,
        max_bytes: int = MAX_RESPONSE_BYTES,
        max_trimmed_bytes: int = MAX_TRIMMED_RESPONSE_BYTES,
        clock: Callable[[], datetime] = _utc_now,
        retry_delay: float = DEFAULT_RETRY_DELAY,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if attempt_timeout <= 0:
            raise ValueError("attempt_timeout must be positive.")
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive.")
        if max_trimmed_bytes <= 0:
            raise ValueError("max_trimmed_bytes must be positive.")
        if retry_delay < 0:
            raise ValueError("retry_delay must not be negative.")
        if client is not None and client.follow_redirects:
            raise InvariantViolation(
                "the registry client must not follow redirects itself; each hop's host is "
                "validated against the allowlist by HttpxJsonFetcher."
            )
        self._client = client if client is not None else _build_client(attempt_timeout)
        self._owns_client = client is None
        self._attempt_timeout = attempt_timeout
        self._max_bytes = max_bytes
        self._max_trimmed_bytes = max_trimmed_bytes
        self._clock = clock
        self._retry_delay = retry_delay
        self._sleep = sleep

    async def get_json(
        self, url: str, *, keep: frozenset[str] | None = None
    ) -> HttpResult:
        """Fetch and parse ``url``, returning a failure *value* for every failure mode.

        ``keep`` trims the parsed document as :meth:`JsonFetcher.get_json` describes and
        raises the body ceiling to :data:`MAX_TRIMMED_RESPONSE_BYTES`.

        A transient failure is retried once after ``retry_delay``; the second attempt's
        outcome is final, whatever it is. The only exception that leaves this method is
        :class:`asyncio.CancelledError`, which also interrupts the wait between attempts.
        """
        outcome = await self._with_retry(url, keep, raw=False)
        if isinstance(outcome, HttpBytesOk):  # pragma: no cover - raw is off
            raise InvariantViolation("a JSON read returned raw bytes")
        return outcome

    async def get_bytes(self, url: str) -> HttpBytesResult:
        """Fetch ``url`` and keep its body as bytes, with the same limits and retry."""
        outcome = await self._with_retry(url, None, raw=True)
        if isinstance(outcome, HttpOk):  # pragma: no cover - raw is on
            raise InvariantViolation("a raw read parsed its body as JSON")
        return outcome

    async def _with_retry(
        self, url: str, keep: frozenset[str] | None, *, raw: bool
    ) -> HttpResult | HttpBytesOk:
        for attempt in range(1, MAX_ATTEMPTS + 1):
            outcome = await self._try_once(url, keep, raw)
            match outcome:
                case _Transient(failure=failure):
                    if attempt == MAX_ATTEMPTS:
                        return failure
                    await self._sleep(self._retry_delay)
                case HttpOk() | HttpBytesOk() | HttpNotFound() | HttpFailed():
                    return outcome
                case _:  # pragma: no cover - exhaustive over the internal sum type
                    assert_never(outcome)
        raise InvariantViolation(  # pragma: no cover - the loop always returns
            "the retry loop ended without an outcome"
        )

    async def _try_once(
        self, url: str, keep: frozenset[str] | None, raw: bool
    ) -> HttpResult | HttpBytesOk | _Transient:
        try:
            return await self._follow(url, keep, raw)
        except asyncio.CancelledError:
            # Cancellation is not a lookup outcome: the caller withdrew the request, and
            # swallowing it here would keep a doomed task alive inside its TaskGroup.
            raise
        except httpx2.TimeoutException, TimeoutError:
            return _Transient(HttpFailed(url=url, detail="timeout"))
        except httpx2.HTTPError:
            return _Transient(HttpFailed(url=url, detail="transport_error"))
        except Exception:
            # A registry cannot be trusted to fail only in ways httpx models. Anything
            # else is still a failed lookup, but it is a bug signal, so it is logged and
            # not retried: repeating an unmodelled failure would only log it twice.
            _logger.exception("unexpected error while fetching %s", url)
            return HttpFailed(url=url, detail="transport_error")

    async def aclose(self) -> None:
        """Close the client if this fetcher created it. A borrowed client is left alone."""
        if self._owns_client:
            await self._client.aclose()

    async def _follow(
        self, url: str, keep: frozenset[str] | None, raw: bool
    ) -> HttpResult | HttpBytesOk | _Transient:
        """Walk redirect hops, re-checking the allowlist before each request.

        Every result reports the *originally requested* ``url`` so that two runs against
        the same fixture compare equal even if a registry changes its redirect chain.
        """
        current = url
        for _hop in range(MAX_REDIRECTS + 1):
            if _allowed_host_of(current) is None:
                return HttpFailed(url=url, detail="host_not_allowed")
            async with asyncio.timeout(self._attempt_timeout):
                outcome = await self._attempt(current, url, keep, raw)
            match outcome:
                case _Redirect(location=location):
                    current = urljoin(current, location)
                case (
                    HttpOk()
                    | HttpBytesOk()
                    | HttpNotFound()
                    | HttpFailed()
                    | _Transient()
                ):
                    return outcome
                case _:  # pragma: no cover - exhaustive over the internal sum type
                    assert_never(outcome)
        return HttpFailed(url=url, detail="too_many_redirects")

    async def _attempt(
        self,
        request_url: str,
        reported_url: str,
        keep: frozenset[str] | None,
        raw: bool,
    ) -> HttpResult | HttpBytesOk | _Redirect | _Transient:
        async with self._client.stream(
            "GET",
            request_url,
            headers=_RAW_REQUEST_HEADERS if raw else _REQUEST_HEADERS,
        ) as response:
            if response.has_redirect_location:
                return _Redirect(location=response.headers["location"])
            if response.status_code == 404:
                return HttpNotFound(url=reported_url)
            if response.status_code == 429:
                return HttpFailed(url=reported_url, detail="rate_limited")
            if response.status_code in _TRANSIENT_STATUSES:
                return _Transient(
                    HttpFailed(url=reported_url, detail="unexpected_status")
                )
            if not response.is_success:
                return HttpFailed(url=reported_url, detail="unexpected_status")

            max_bytes = (
                self._max_bytes
                if keep is None
                else max(self._max_bytes, self._max_trimmed_bytes)
            )
            oversized = HttpFailed(url=reported_url, detail="response_too_large")
            declared = response.headers.get("content-length")
            if (
                declared is not None
                and declared.isdigit()
                and int(declared) > max_bytes
            ):
                # Early exit only. The streaming check below is the authority, because a
                # server may lie about or omit Content-Length.
                return oversized

            body = bytearray()
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > max_bytes:
                    # Leaving the context manager closes the response and stops the read.
                    return oversized

            if raw:
                return HttpBytesOk(
                    url=reported_url, body=bytes(body), retrieved_at=self._clock()
                )
            try:
                if keep is None:
                    payload = json.loads(body)
                else:
                    # Off the event loop: a 37 MiB document takes a few hundred ms to
                    # scan, and every other request would wait for it.
                    payload = await asyncio.to_thread(
                        _parse_trimmed, body, keep, self._max_bytes
                    )
            except json.JSONDecodeError, UnicodeDecodeError:
                return HttpFailed(url=reported_url, detail="invalid_json")
            except _TrimmedValueTooLarge:
                return oversized
            return HttpOk(url=reported_url, payload=payload, retrieved_at=self._clock())


_TOKEN: Final = re.compile(rb'"[^"\\]*(?:\\.[^"\\]*)*"|[{}\[\]]')
"""A JSON string, or one bracket. Everything a trimmed read must see is one of the two."""

_OPENERS: Final = frozenset(b"{[")
_QUOTE: Final = ord('"')
_COLON: Final = ord(":")
_WHITESPACE: Final = b" \t\r\n"


def _parse_trimmed(body: bytes | bytearray, keep: frozenset[str], limit: int) -> object:
    """Parse the ``keep`` keys of the top-level object in ``body``, skipping the rest. Pure.

    Nothing outside a kept value is ever built: the body is walked as strings and
    brackets only (:data:`_TOKEN`), which is all that is needed to tell where a top-level
    value starts and ends. A skipped value costs no memory at all, whatever it holds, so
    the body's size bounds this read. Each kept value is then parsed whole and as it is,
    leaving its validation to the caller, but only up to ``limit`` bytes, so no kept value
    is larger than a plain read would allow. A document that is not an object is parsed
    as a plain read would, under the same ``limit``.

    The skipped parts are checked only for balanced brackets and closed strings; a
    document that is wrong inside them in some other way may still be read. The time
    taken grows with the number of strings and brackets: about half a second for vite's
    37 MiB packument, and a few seconds for a body at the ceiling made of nothing but
    empty arrays.

    Raises:
        json.JSONDecodeError, UnicodeDecodeError: The structure or a kept value is invalid.
        _TrimmedValueTooLarge: A kept value, or a document that is not an object, is
            over ``limit``.
    """
    start = _skip_whitespace(body, 0)
    if start == len(body) or body[start] != ord("{"):
        if len(body) > limit:
            raise _TrimmedValueTooLarge
        return json.loads(body)

    kept: dict[str, object] = {}
    depth = 0
    pending: tuple[str, int] | None = None  # a kept key whose value has started
    for match in _TOKEN.finditer(body, start):
        first = body[
            match.start()
        ]  # not match.group(): a skipped string is never copied
        if first == _QUOTE:
            if depth != 1:
                continue
            following = _skip_whitespace(body, match.end())
            if following < len(body) and body[following] == _COLON:
                if pending is not None:
                    _keep(kept, pending, body, match.start(), limit, scalar=True)
                    pending = None
                key = json.loads(match.group())
                if key in keep:
                    pending = (key, _skip_whitespace(body, following + 1))
            elif pending is not None:
                _keep(kept, pending, body, match.end(), limit)
                pending = None
        elif first in _OPENERS:
            depth += 1
        else:
            if depth == 1 and pending is not None:
                # A kept number, ``true``, ``false`` or ``null`` that ends the object.
                _keep(kept, pending, body, match.start(), limit, scalar=True)
                pending = None
            depth -= 1
            if depth < 0:
                raise json.JSONDecodeError("Unbalanced bracket", "", match.start())
            if depth == 1 and pending is not None:
                _keep(kept, pending, body, match.end(), limit)
                pending = None
            if depth == 0:
                if _skip_whitespace(body, match.end()) != len(body):
                    raise json.JSONDecodeError("Extra data", "", match.end())
                return kept
    raise json.JSONDecodeError("Unterminated document", "", len(body))


class _TrimmedValueTooLarge(Exception):
    """A kept value of a trimmed read is over the plain read's ceiling."""


def _keep(
    kept: dict[str, object],
    pending: tuple[str, int],
    body: bytes | bytearray,
    end: int,
    limit: int,
    *,
    scalar: bool = False,
) -> None:
    """Parse ``body[start:end]`` as the value of a kept key; a later duplicate wins."""
    key, start = pending
    if scalar:
        # The span runs up to the next token, so it ends with ``,`` and blanks.
        while end > start and body[end - 1] in b", \t\r\n":
            end -= 1
    if end - start > limit:
        raise _TrimmedValueTooLarge
    kept[key] = json.loads(bytes(body[start:end]))


def _skip_whitespace(body: bytes | bytearray, index: int) -> int:
    while index < len(body) and body[index] in _WHITESPACE:
        index += 1
    return index


def _build_client(attempt_timeout: float) -> httpx2.AsyncClient:
    """The default client: redirects off, small pool, per-attempt timeout."""
    return httpx2.AsyncClient(
        follow_redirects=False,
        timeout=httpx2.Timeout(attempt_timeout),
        limits=httpx2.Limits(max_connections=8, max_keepalive_connections=4),
    )
