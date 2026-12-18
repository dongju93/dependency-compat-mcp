"""One in-flight lookup per key, shared by every concurrent caller."""

import asyncio

import pytest

from dependency_compat_mcp.infra.singleflight import SingleFlight


def test_concurrent_callers_share_one_execution() -> None:
    async def scenario() -> None:
        flights: SingleFlight[str, int] = SingleFlight()
        calls = 0
        release = asyncio.Event()

        async def work() -> int:
            nonlocal calls
            calls += 1
            await release.wait()
            return 42

        waiters = [asyncio.create_task(flights.run("k", work)) for _ in range(5)]
        await asyncio.sleep(0)
        assert len(flights) == 1
        release.set()
        assert await asyncio.gather(*waiters) == [42] * 5
        assert calls == 1
        assert len(flights) == 0

    asyncio.run(scenario())


def test_different_keys_do_not_share() -> None:
    async def scenario() -> None:
        flights: SingleFlight[str, str] = SingleFlight()

        async def echo(value: str) -> str:
            await asyncio.sleep(0)
            return value

        results = await asyncio.gather(
            flights.run("a", lambda: echo("a")), flights.run("b", lambda: echo("b"))
        )
        assert results == ["a", "b"]

    asyncio.run(scenario())


def test_a_finished_flight_is_not_replayed() -> None:
    """Sharing is for calls that overlap; remembering answers is the cache's job."""

    async def scenario() -> None:
        flights: SingleFlight[str, int] = SingleFlight()
        calls = 0

        async def work() -> int:
            nonlocal calls
            calls += 1
            return calls

        assert await flights.run("k", work) == 1
        assert await flights.run("k", work) == 2

    asyncio.run(scenario())


def test_one_caller_withdrawing_does_not_cancel_the_others() -> None:
    async def scenario() -> None:
        flights: SingleFlight[str, int] = SingleFlight()
        release = asyncio.Event()

        async def work() -> int:
            await release.wait()
            return 7

        leaving = asyncio.create_task(flights.run("k", work))
        staying = asyncio.create_task(flights.run("k", work))
        await asyncio.sleep(0)
        leaving.cancel()
        with pytest.raises(asyncio.CancelledError):
            await leaving
        release.set()
        assert await staying == 7

    asyncio.run(scenario())


def test_a_failure_reaches_every_caller_and_clears_the_flight() -> None:
    async def scenario() -> None:
        flights: SingleFlight[str, int] = SingleFlight()

        async def boom() -> int:
            await asyncio.sleep(0)
            raise RuntimeError("defect")

        results = await asyncio.gather(
            flights.run("k", boom), flights.run("k", boom), return_exceptions=True
        )
        assert all(isinstance(result, RuntimeError) for result in results)
        assert len(flights) == 0

    asyncio.run(scenario())


def test_a_flight_never_crosses_event_loops() -> None:
    """The service outlives any one `asyncio.run`, as it does across the test suite."""
    flights: SingleFlight[str, int] = SingleFlight()

    async def work() -> int:
        await asyncio.sleep(0)
        return 1

    async def call() -> int:
        return await flights.run("k", work)

    assert asyncio.run(call()) == 1
    assert len(flights) == 0
    assert asyncio.run(call()) == 1
