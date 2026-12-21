"""Contract tests for the only networked module.

01 item 5 asks for contract tests on timeout, response size, allowed hosts, malformed JSON
and rate limiting; 03 [3] adds "a failed lookup is a value" and "redirects never leave the
allowlist". Every case below is one of those, driven through ``httpx2.MockTransport`` so
the suite never opens a socket.
"""

import asyncio
import tracemalloc
from collections.abc import AsyncIterator, Callable, Coroutine
from datetime import UTC, datetime
from typing import Any, override

import httpx2
import pytest

from dependency_compat_mcp import __version__
from dependency_compat_mcp.domain.errors import InvariantViolation
from dependency_compat_mcp.infra.http import (
    ALLOWED_HOSTS,
    MAX_ATTEMPTS,
    MAX_RESPONSE_BYTES,
    MAX_TRIMMED_RESPONSE_BYTES,
    HttpBytesOk,
    HttpFailed,
    HttpNotFound,
    HttpOk,
    HttpxJsonFetcher,
    InvalidRequestTarget,
    build_url,
)

FIXED_NOW = datetime(2026, 8, 12, 9, 30, tzinfo=UTC)
PYPI_URL = "https://pypi.org/pypi/sample-project/5.2.1/json"

type Handler = Callable[[httpx2.Request], Any]


def run[T](coroutine: Coroutine[Any, Any, T]) -> T:
    """Drive one coroutine to completion.

    Used instead of an async pytest plugin so the suite adds no dependency; each test owns
    its event loop and therefore cannot leak a task into the next one.
    """
    return asyncio.run(coroutine)


def make_fetcher(handler: Handler, **kwargs: Any) -> HttpxJsonFetcher:
    """A fetcher over an in-memory transport. Pass ``clock=None`` for the real clock."""
    client = httpx2.AsyncClient(
        transport=httpx2.MockTransport(handler), follow_redirects=False
    )
    kwargs.setdefault("clock", lambda: FIXED_NOW)
    # No real wait between attempts: the retry tests below observe the delay instead.
    kwargs.setdefault("retry_delay", 0)
    if kwargs["clock"] is None:
        del kwargs["clock"]
    return HttpxJsonFetcher(client=client, **kwargs)


def constant(response: httpx2.Response) -> Handler:
    return lambda _request: response


class ChunkStream(httpx2.AsyncByteStream):
    """A body of unknown length, so only the streaming size check can catch it."""

    def __init__(self, chunk: bytes, count: int) -> None:
        self._chunk = chunk
        self._count = count

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        for _ in range(self._count):
            yield self._chunk


# --------------------------------------------------------------------------------------
# build_url
# --------------------------------------------------------------------------------------


def test_build_url_percent_encodes_each_segment() -> None:
    assert (
        build_url("pypi.org", "pypi", "sample-project", "5.2.1", "json")
        == "https://pypi.org/pypi/sample-project/5.2.1/json"
    )


def test_build_url_keeps_a_scoped_npm_name_in_one_segment() -> None:
    # The slash must be escaped or the registry would read it as two path segments; the
    # `@` is a legal pchar and npm expects it unescaped.
    assert (
        build_url("registry.npmjs.org", "@example-scope/sample-helper")
        == "https://registry.npmjs.org/@example-scope%2Fsample-helper"
    )


def test_build_url_escapes_traversal_attempts() -> None:
    assert build_url("pypi.org", "pypi", "../../etc/passwd") == (
        "https://pypi.org/pypi/..%2F..%2Fetc%2Fpasswd"
    )


def test_build_url_rejects_a_host_outside_the_allowlist() -> None:
    with pytest.raises(InvalidRequestTarget) as caught:
        build_url("example.invalid", "anything")
    assert caught.value.host == "example.invalid"
    # A server-side defect, so it must reach the MCP boundary as a tool error.
    assert isinstance(caught.value, InvariantViolation)


def test_the_allowlist_is_exactly_the_seven_official_sources() -> None:
    """Pinned, not merely documented: widening it widens what the server treats as fact.

    Two package registries, two runtime release indexes, two runtime support schedules.
    Every one is the publisher of record for what is read from it.
    """
    assert (
        frozenset(
            {
                "pypi.org",
                "registry.npmjs.org",
                "www.python.org",
                "nodejs.org",
                "peps.python.org",
                "raw.githubusercontent.com",
                "files.pythonhosted.org",
            }
        )
        == ALLOWED_HOSTS
    )


# --------------------------------------------------------------------------------------
# Successful lookups
# --------------------------------------------------------------------------------------


def test_get_json_parses_the_body_and_stamps_the_injected_clock() -> None:
    fetcher = make_fetcher(
        constant(httpx2.Response(200, json={"info": {"version": "5.2.1"}}))
    )
    result = run(fetcher.get_json(PYPI_URL))
    assert result == HttpOk(
        url=PYPI_URL, payload={"info": {"version": "5.2.1"}}, retrieved_at=FIXED_NOW
    )


METADATA_URL = "https://files.pythonhosted.org/packages/aa/bb/cc/sample-1.0-py3-none-any.whl.metadata"


def test_get_bytes_keeps_the_body_and_accepts_any_type() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, content=b"Name: sample\nVersion: 1.0\n")

    result = run(make_fetcher(handler).get_bytes(METADATA_URL))
    assert result == HttpBytesOk(
        url=METADATA_URL,
        body=b"Name: sample\nVersion: 1.0\n",
        retrieved_at=FIXED_NOW,
    )
    # The metadata file is served as application/octet-stream, not JSON.
    assert seen[0].headers["accept"] == "*/*"


def test_get_bytes_keeps_the_size_ceiling() -> None:
    fetcher = make_fetcher(
        constant(httpx2.Response(200, content=b"x" * 64)), max_bytes=16
    )
    assert run(fetcher.get_bytes(METADATA_URL)) == HttpFailed(
        url=METADATA_URL, detail="response_too_large"
    )


def test_get_bytes_retries_a_transient_failure_once() -> None:
    responses = iter([httpx2.Response(503), httpx2.Response(200, content=b"ok")])
    result = run(make_fetcher(lambda _request: next(responses)).get_bytes(METADATA_URL))
    assert result == HttpBytesOk(url=METADATA_URL, body=b"ok", retrieved_at=FIXED_NOW)


def test_get_bytes_reports_a_404_as_not_found() -> None:
    fetcher = make_fetcher(constant(httpx2.Response(404)))
    assert run(fetcher.get_bytes(METADATA_URL)) == HttpNotFound(url=METADATA_URL)


def test_get_json_sends_a_json_accept_header() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json={})

    run(make_fetcher(handler).get_json(PYPI_URL))
    assert seen[0].headers["accept"] == "application/json"
    assert (
        seen[0]
        .headers["user-agent"]
        .startswith(f"dependency-compat-mcp/{__version__} ")
    )


# --------------------------------------------------------------------------------------
# Status handling
# --------------------------------------------------------------------------------------


def test_404_is_absence_not_failure() -> None:
    fetcher = make_fetcher(
        constant(httpx2.Response(404, json={"message": "Not Found"}))
    )
    assert run(fetcher.get_json(PYPI_URL)) == HttpNotFound(url=PYPI_URL)


def test_429_is_reported_as_rate_limited() -> None:
    fetcher = make_fetcher(constant(httpx2.Response(429, text="slow down")))
    assert run(fetcher.get_json(PYPI_URL)) == HttpFailed(
        url=PYPI_URL, detail="rate_limited"
    )


@pytest.mark.parametrize("status", [400, 403, 500, 503])
def test_other_non_2xx_statuses_share_one_code(status: int) -> None:
    fetcher = make_fetcher(constant(httpx2.Response(status, text="nope")))
    assert run(fetcher.get_json(PYPI_URL)) == HttpFailed(
        url=PYPI_URL, detail="unexpected_status"
    )


def test_malformed_json_is_a_failure_value() -> None:
    fetcher = make_fetcher(constant(httpx2.Response(200, content=b'{"info": {')))
    assert run(fetcher.get_json(PYPI_URL)) == HttpFailed(
        url=PYPI_URL, detail="invalid_json"
    )


def test_non_utf8_body_is_a_failure_value() -> None:
    fetcher = make_fetcher(constant(httpx2.Response(200, content=b"\xff\xfe\x00")))
    assert run(fetcher.get_json(PYPI_URL)) == HttpFailed(
        url=PYPI_URL, detail="invalid_json"
    )


# --------------------------------------------------------------------------------------
# Size limit
# --------------------------------------------------------------------------------------


def test_declared_content_length_over_the_ceiling_short_circuits() -> None:
    fetcher = make_fetcher(
        constant(httpx2.Response(200, content=b"x" * 64)), max_bytes=16
    )
    assert run(fetcher.get_json(PYPI_URL)) == HttpFailed(
        url=PYPI_URL, detail="response_too_large"
    )


def test_streaming_body_is_abandoned_once_the_ceiling_is_passed() -> None:
    # No Content-Length is available here, so the streaming check is the only defence.
    response = httpx2.Response(200, stream=ChunkStream(b"x" * 32, count=100))
    assert "content-length" not in response.headers
    fetcher = make_fetcher(constant(response), max_bytes=64)
    assert run(fetcher.get_json(PYPI_URL)) == HttpFailed(
        url=PYPI_URL, detail="response_too_large"
    )


def test_a_body_exactly_at_the_ceiling_is_accepted() -> None:
    fetcher = make_fetcher(
        constant(httpx2.Response(200, content=b'"abcd"')), max_bytes=6
    )
    assert run(fetcher.get_json(PYPI_URL)) == HttpOk(
        url=PYPI_URL, payload="abcd", retrieved_at=FIXED_NOW
    )


# --------------------------------------------------------------------------------------
# Trimmed reads (``keep``)
# --------------------------------------------------------------------------------------

PACKUMENT = b"""{
  "_id": "sample",
  "name": "sample",
  "dist-tags": {"latest": "1.1.0"},
  "versions": {
    "1.0.0": {"name": "sample", "version": "1.0.0", "engines": {"node": ">=18"}},
    "1.1.0": {"name": "sample", "version": "1.1.0", "keywords": ["a", "b"]}
  },
  "time": {
    "created": "2024-01-01T00:00:00.000Z",
    "1.0.0": "2024-01-01T00:00:00.000Z",
    "1.1.0": "2024-02-01T00:00:00.000Z"
  },
  "readme": "Caf\xc3\xa9 \xf0\x9f\x9a\x80",
  "maintainers": [{"name": "someone", "email": "x@example.org"}]
}"""


def test_a_trimmed_read_keeps_only_the_named_top_level_keys() -> None:
    fetcher = make_fetcher(constant(httpx2.Response(200, content=PACKUMENT)))

    result = run(fetcher.get_json(PYPI_URL, keep=frozenset({"name", "time"})))

    assert result == HttpOk(
        url=PYPI_URL,
        payload={
            "name": "sample",
            "time": {
                "created": "2024-01-01T00:00:00.000Z",
                "1.0.0": "2024-01-01T00:00:00.000Z",
                "1.1.0": "2024-02-01T00:00:00.000Z",
            },
        },
        retrieved_at=FIXED_NOW,
    )


def test_a_trimmed_read_keeps_a_value_as_it_is() -> None:
    # Validating a kept value is the caller's job: one bad entry must not cost the rest.
    body = b'{"name": "sample", "time": {"1.0.0": "t", "unpublished": {"by": "x"}}}'
    fetcher = make_fetcher(constant(httpx2.Response(200, content=body)))

    result = run(fetcher.get_json(PYPI_URL, keep=frozenset({"name", "time"})))

    assert result == HttpOk(
        url=PYPI_URL,
        payload={"name": "sample", "time": {"1.0.0": "t", "unpublished": {"by": "x"}}},
        retrieved_at=FIXED_NOW,
    )


def test_a_trimmed_read_ignores_the_encoding_of_strings_it_drops() -> None:
    # Invalid UTF-8 inside a dropped string fails a plain read but not a trimmed one,
    # which never decodes what it drops.
    body = b'{"name": "sample", "readme": "\xff\xfe broken"}'
    fetcher = make_fetcher(constant(httpx2.Response(200, content=body)))

    assert run(fetcher.get_json(PYPI_URL)) == HttpFailed(
        url=PYPI_URL, detail="invalid_json"
    )
    assert run(fetcher.get_json(PYPI_URL, keep=frozenset({"name"}))) == HttpOk(
        url=PYPI_URL, payload={"name": "sample"}, retrieved_at=FIXED_NOW
    )


def test_a_trimmed_read_decodes_kept_strings_in_full() -> None:
    body = '{"name": "caf\u00e9 \U0001f680"}'.encode()
    fetcher = make_fetcher(constant(httpx2.Response(200, content=body)))

    result = run(fetcher.get_json(PYPI_URL, keep=frozenset({"name"})))

    assert result == HttpOk(
        url=PYPI_URL, payload={"name": "caf\u00e9 \U0001f680"}, retrieved_at=FIXED_NOW
    )


@pytest.mark.parametrize(
    ("body", "payload"),
    [
        # Scalars, in the middle and at the end, with blanks around the commas.
        (b'{"a": 1 , "b": true,"c" : null}', {"a": 1, "b": True, "c": None}),
        (b'{"x": [1, {"a": 2}], "a": -1.5e3}', {"a": -1.5e3}),
        # A key only counts at the top level, and a later duplicate wins.
        (b'{"x": {"a": "deep"}, "a": "top", "a": "later"}', {"a": "later"}),
        # Quotes, backslashes and brackets inside strings are not structure.
        (b'{"x": "\\\\\\"}{[", "a": ["]", "\\\\"]}', {"a": ["]", "\\"]}),
        # A string that looks like a key is a value when no colon follows it.
        (b'{"x": "a", "a": {}}', {"a": {}}),
        (b" {} ", {}),
    ],
)
def test_a_trimmed_read_finds_top_level_values_of_every_kind(
    body: bytes, payload: object
) -> None:
    fetcher = make_fetcher(constant(httpx2.Response(200, content=body)))

    result = run(fetcher.get_json(PYPI_URL, keep=frozenset({"a", "b", "c"})))

    assert result == HttpOk(url=PYPI_URL, payload=payload, retrieved_at=FIXED_NOW)


@pytest.mark.parametrize(
    "body",
    [
        b'{"a": 1',
        b'{"a": [1}',
        b'{"a": 1}}',
        b'{"a": 1} x',
        b'{"a": tru}',
        b"",
    ],
)
def test_a_trimmed_read_reports_a_broken_structure(body: bytes) -> None:
    fetcher = make_fetcher(constant(httpx2.Response(200, content=body)))

    result = run(fetcher.get_json(PYPI_URL, keep=frozenset({"a"})))

    assert result == HttpFailed(url=PYPI_URL, detail="invalid_json")


def test_a_trimmed_read_builds_nothing_it_drops() -> None:
    # A million empty arrays would cost tens of MiB as objects; skipped, they cost none.
    body = b'{"versions": {"1.0.0": {"x": [' + b"[]," * 1_000_000 + b'[]]}}, "a": 1}'
    fetcher = make_fetcher(
        constant(httpx2.Response(200, content=body)), max_trimmed_bytes=len(body)
    )
    tracemalloc.start()
    try:
        result = run(fetcher.get_json(PYPI_URL, keep=frozenset({"a"})))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert result == HttpOk(url=PYPI_URL, payload={"a": 1}, retrieved_at=FIXED_NOW)
    assert peak < 2 * len(body)


def test_a_kept_value_is_held_to_the_plain_ceiling() -> None:
    body = b'{"name": "sample", "time": {"pad": "' + b"x" * 64 + b'"}}'
    fetcher = make_fetcher(
        constant(httpx2.Response(200, content=body)),
        max_bytes=32,
        max_trimmed_bytes=len(body),
    )

    assert run(fetcher.get_json(PYPI_URL, keep=frozenset({"name"}))) == HttpOk(
        url=PYPI_URL, payload={"name": "sample"}, retrieved_at=FIXED_NOW
    )
    assert run(fetcher.get_json(PYPI_URL, keep=frozenset({"time"}))) == HttpFailed(
        url=PYPI_URL, detail="response_too_large"
    )


def test_a_trimmed_read_of_a_non_object_is_held_to_the_plain_ceiling() -> None:
    body = b'["' + b"x" * 64 + b'"]'
    fetcher = make_fetcher(
        constant(httpx2.Response(200, content=body)),
        max_bytes=32,
        max_trimmed_bytes=len(body),
    )

    result = run(fetcher.get_json(PYPI_URL, keep=frozenset({"name"})))

    assert result == HttpFailed(url=PYPI_URL, detail="response_too_large")


def test_a_trimmed_read_returns_a_non_object_document_unchanged() -> None:
    fetcher = make_fetcher(constant(httpx2.Response(200, content=b'["a", 1]')))

    result = run(fetcher.get_json(PYPI_URL, keep=frozenset({"name"})))

    assert result == HttpOk(url=PYPI_URL, payload=["a", 1], retrieved_at=FIXED_NOW)


def test_a_trimmed_read_still_reports_malformed_json() -> None:
    fetcher = make_fetcher(constant(httpx2.Response(200, content=b'{"time": {')))

    result = run(fetcher.get_json(PYPI_URL, keep=frozenset({"time"})))

    assert result == HttpFailed(url=PYPI_URL, detail="invalid_json")


def test_a_trimmed_read_has_the_larger_ceiling_and_a_plain_read_keeps_its_own() -> None:
    body = b'{"name": "sample", "pad": "' + b"x" * 64 + b'"}'
    fetcher = make_fetcher(
        constant(httpx2.Response(200, content=body)),
        max_bytes=32,
        max_trimmed_bytes=len(body),
    )

    assert run(fetcher.get_json(PYPI_URL)) == HttpFailed(
        url=PYPI_URL, detail="response_too_large"
    )
    assert run(fetcher.get_json(PYPI_URL, keep=frozenset({"name"}))) == HttpOk(
        url=PYPI_URL, payload={"name": "sample"}, retrieved_at=FIXED_NOW
    )


def test_a_trimmed_read_is_still_bounded() -> None:
    response = httpx2.Response(200, stream=ChunkStream(b"x" * 32, count=100))
    fetcher = make_fetcher(constant(response), max_bytes=16, max_trimmed_bytes=64)

    result = run(fetcher.get_json(PYPI_URL, keep=frozenset({"name"})))

    assert result == HttpFailed(url=PYPI_URL, detail="response_too_large")


def test_the_trimmed_ceiling_is_never_below_the_plain_one() -> None:
    body = b'{"name": "sample"}'
    fetcher = make_fetcher(
        constant(httpx2.Response(200, content=body)), max_bytes=64, max_trimmed_bytes=4
    )

    result = run(fetcher.get_json(PYPI_URL, keep=frozenset({"name"})))

    assert result == HttpOk(
        url=PYPI_URL, payload={"name": "sample"}, retrieved_at=FIXED_NOW
    )


def test_the_default_ceilings() -> None:
    assert MAX_RESPONSE_BYTES == 5 * 1024 * 1024
    assert MAX_TRIMMED_RESPONSE_BYTES == 48 * 1024 * 1024


def test_a_non_positive_trimmed_ceiling_is_rejected() -> None:
    with pytest.raises(ValueError, match="max_trimmed_bytes"):
        make_fetcher(constant(httpx2.Response(200)), max_trimmed_bytes=0)


# --------------------------------------------------------------------------------------
# Redirects and the allowlist
# --------------------------------------------------------------------------------------


def test_a_redirect_inside_the_allowlist_is_followed() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/pypi/sample-project/5.2.1/json":
            return httpx2.Response(
                301,
                headers={
                    "location": "https://pypi.org/pypi/sample-project/5.2.1/json/"
                },
            )
        return httpx2.Response(200, json={"redirected": True})

    result = run(make_fetcher(handler).get_json(PYPI_URL))
    # The originally requested URL is reported, so two runs compare equal even if the
    # registry changes its redirect chain.
    assert result == HttpOk(
        url=PYPI_URL, payload={"redirected": True}, retrieved_at=FIXED_NOW
    )


def test_a_redirect_off_the_allowlist_is_refused_before_the_hop() -> None:
    requested: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requested.append(str(request.url))
        return httpx2.Response(
            302, headers={"location": "https://evil.example/payload.json"}
        )

    assert run(make_fetcher(handler).get_json(PYPI_URL)) == HttpFailed(
        url=PYPI_URL, detail="host_not_allowed"
    )
    assert requested == [PYPI_URL]


def test_a_redirect_downgrading_to_http_is_refused() -> None:
    handler = constant(
        httpx2.Response(
            302, headers={"location": "http://pypi.org/pypi/sample/1.0/json"}
        )
    )
    assert run(make_fetcher(handler).get_json(PYPI_URL)) == HttpFailed(
        url=PYPI_URL, detail="host_not_allowed"
    )


def test_a_redirect_loop_is_bounded() -> None:
    hops: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        hops.append(str(request.url))
        return httpx2.Response(302, headers={"location": PYPI_URL})

    assert run(make_fetcher(handler).get_json(PYPI_URL)) == HttpFailed(
        url=PYPI_URL, detail="too_many_redirects"
    )
    assert len(hops) == 4  # the first attempt plus MAX_REDIRECTS hops


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example/pypi/sample/1.0/json",
        "http://pypi.org/pypi/sample/1.0/json",
        "https://pypi.org.evil.example/pypi/sample/1.0/json",
        "file:///etc/passwd",
    ],
)
def test_a_url_off_the_allowlist_is_never_requested(url: str) -> None:
    requested: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:  # pragma: no cover - guard
        requested.append(str(request.url))
        return httpx2.Response(200, json={})

    assert run(make_fetcher(handler).get_json(url)) == HttpFailed(
        url=url, detail="host_not_allowed"
    )
    assert requested == []


def test_a_client_that_follows_redirects_is_rejected_at_construction() -> None:
    # httpx's own redirect handling would bypass the per-hop allowlist check.
    client = httpx2.AsyncClient(
        transport=httpx2.MockTransport(constant(httpx2.Response(200))),
        follow_redirects=True,
    )
    with pytest.raises(InvariantViolation):
        HttpxJsonFetcher(client=client)


# --------------------------------------------------------------------------------------
# Timeouts, transport errors and cancellation
# --------------------------------------------------------------------------------------


def test_a_slow_response_becomes_a_timeout_value() -> None:
    async def handler(_request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(5)
        return httpx2.Response(200, json={})  # pragma: no cover - never reached

    fetcher = make_fetcher(handler, attempt_timeout=0.01)
    assert run(fetcher.get_json(PYPI_URL)) == HttpFailed(url=PYPI_URL, detail="timeout")


def test_a_transport_error_becomes_a_failure_value() -> None:
    def handler(_request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("connection refused")

    assert run(make_fetcher(handler).get_json(PYPI_URL)) == HttpFailed(
        url=PYPI_URL, detail="transport_error"
    )


def test_an_unmodelled_error_still_does_not_escape() -> None:
    def handler(_request: httpx2.Request) -> httpx2.Response:
        raise ValueError("a registry surprised us")

    assert run(make_fetcher(handler).get_json(PYPI_URL)) == HttpFailed(
        url=PYPI_URL, detail="transport_error"
    )


def test_cancellation_propagates_instead_of_becoming_a_failure_value() -> None:
    """Cancellation is the caller withdrawing the question, not the registry failing.

    Swallowing it would keep a doomed task alive inside its ``TaskGroup``.
    """

    async def scenario() -> None:
        started = asyncio.Event()

        async def handler(_request: httpx2.Request) -> httpx2.Response:
            started.set()
            await asyncio.sleep(30)
            return httpx2.Response(200, json={})  # pragma: no cover - never reached

        fetcher = make_fetcher(handler, attempt_timeout=30)
        task = asyncio.create_task(fetcher.get_json(PYPI_URL))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(scenario())


# --------------------------------------------------------------------------------------
# Retrying transient failures
# --------------------------------------------------------------------------------------


class ScriptedHandler:
    """A handler that plays a scripted list of outcomes and counts the requests."""

    def __init__(self, *outcomes: httpx2.Response | Exception) -> None:
        self._outcomes = list(outcomes)
        self.calls = 0

    def __call__(self, _request: httpx2.Request) -> httpx2.Response:
        outcome = self._outcomes[min(self.calls, len(self._outcomes) - 1)]
        self.calls += 1
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.mark.parametrize(
    "first",
    [
        httpx2.Response(500, text="oops"),
        httpx2.Response(502, text="bad gateway"),
        httpx2.Response(503, text="unavailable"),
        httpx2.Response(504, text="gateway timeout"),
        httpx2.ConnectError("connection reset"),
    ],
)
def test_a_transient_failure_is_retried_once_after_the_delay(
    first: httpx2.Response | Exception,
) -> None:
    handler = ScriptedHandler(first, httpx2.Response(200, json={"ok": True}))
    waits: list[float] = []

    async def record(seconds: float) -> None:
        waits.append(seconds)

    fetcher = make_fetcher(handler, retry_delay=0.25, sleep=record)

    assert run(fetcher.get_json(PYPI_URL)) == HttpOk(
        url=PYPI_URL, payload={"ok": True}, retrieved_at=FIXED_NOW
    )
    assert handler.calls == 2
    assert waits == [0.25]


def test_an_attempt_timeout_is_retried() -> None:
    calls = 0

    async def handler(_request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            await asyncio.sleep(5)
        return httpx2.Response(200, json={})

    fetcher = make_fetcher(handler, attempt_timeout=0.05)
    assert isinstance(run(fetcher.get_json(PYPI_URL)), HttpOk)
    assert calls == 2


def test_a_failure_that_persists_is_reported_after_the_last_attempt() -> None:
    handler = ScriptedHandler(httpx2.Response(503, text="unavailable"))
    fetcher = make_fetcher(handler)
    assert run(fetcher.get_json(PYPI_URL)) == HttpFailed(
        url=PYPI_URL, detail="unexpected_status"
    )
    assert handler.calls == MAX_ATTEMPTS


@pytest.mark.parametrize(
    "response",
    [
        httpx2.Response(404, json={}),
        httpx2.Response(429, text="slow down"),
        httpx2.Response(400, text="bad request"),
        httpx2.Response(403, text="forbidden"),
        httpx2.Response(501, text="not implemented"),
        httpx2.Response(200, content=b"{not json"),
    ],
)
def test_an_answer_is_not_asked_again(response: httpx2.Response) -> None:
    """A 429 especially: retrying a rate limit only deepens it."""
    handler = ScriptedHandler(response, httpx2.Response(200, json={}))
    run(make_fetcher(handler).get_json(PYPI_URL))
    assert handler.calls == 1


def test_an_unmodelled_error_is_not_retried() -> None:
    handler = ScriptedHandler(
        ValueError("a registry surprised us"), httpx2.Response(200)
    )
    assert run(make_fetcher(handler).get_json(PYPI_URL)) == HttpFailed(
        url=PYPI_URL, detail="transport_error"
    )
    assert handler.calls == 1


def test_cancellation_during_the_retry_wait_propagates() -> None:
    async def scenario() -> None:
        waiting = asyncio.Event()

        async def stall(_seconds: float) -> None:
            waiting.set()
            await asyncio.sleep(30)

        fetcher = make_fetcher(
            ScriptedHandler(httpx2.Response(503, text="unavailable")), sleep=stall
        )
        task = asyncio.create_task(fetcher.get_json(PYPI_URL))
        await waiting.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(scenario())


# --------------------------------------------------------------------------------------
# Lifecycle and construction
# --------------------------------------------------------------------------------------


def test_the_default_clock_is_an_aware_utc_instant() -> None:
    # `retrieved_at` is compared against release tables that are aware; a naive value
    # could not be compared at all.
    fetcher = make_fetcher(constant(httpx2.Response(200, json={})), clock=None)
    result = run(fetcher.get_json(PYPI_URL))
    assert isinstance(result, HttpOk)
    assert result.retrieved_at.tzinfo is UTC


def test_a_borrowed_client_is_not_closed() -> None:
    client = httpx2.AsyncClient(
        transport=httpx2.MockTransport(constant(httpx2.Response(200, json={}))),
        follow_redirects=False,
    )
    fetcher = HttpxJsonFetcher(client=client)
    run(fetcher.aclose())
    assert not client.is_closed


def test_an_owned_client_is_closed() -> None:
    fetcher = HttpxJsonFetcher()
    run(fetcher.aclose())
    assert fetcher._client.is_closed


@pytest.mark.parametrize(
    "kwargs", [{"attempt_timeout": 0}, {"max_bytes": 0}, {"retry_delay": -1}]
)
def test_non_positive_limits_are_rejected(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        HttpxJsonFetcher(**kwargs)
