import pytest

from app.config import Settings
from app.data.providers import MarketDataError, SyntheticProvider, with_retries
from app.services.snapshot import SnapshotService


class FlakyProvider(SyntheticProvider):
    def __init__(self) -> None:
        self.failing = False
        self.price_calls = 0

    def prices(self, tickers, days):
        self.price_calls += 1
        if self.failing:
            raise MarketDataError("rate limited")
        return super().prices(tickers, days)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make_service(**overrides):
    provider = FlakyProvider()
    clock = FakeClock()
    settings = Settings(
        market_data_provider="synthetic",
        snapshot_ttl_seconds=100,
        max_stale_seconds=1000,
        refresh_cooldown_seconds=60,
        **overrides,
    )
    return provider, clock, SnapshotService(provider, settings, clock)


def test_fresh_snapshot_is_cached():
    provider, _, service = make_service()
    first = service.get("US")
    assert service.get("US") is first
    assert provider.price_calls == 1
    assert not first.stale


def test_failed_refresh_serves_stale_snapshot():
    provider, clock, service = make_service()
    original = service.get("US")
    provider.failing = True
    clock.now += 101

    stale = service.get("US")

    assert stale.stale is True
    assert stale.generated_at == original.generated_at
    assert stale.prices is original.prices


def test_cooldown_prevents_hammering_the_provider():
    provider, clock, service = make_service()
    service.get("US")
    provider.failing = True
    clock.now += 101
    service.get("US")
    calls_after_first_failure = provider.price_calls

    clock.now += 30
    service.get("US")
    assert provider.price_calls == calls_after_first_failure

    clock.now += 31
    service.get("US")
    assert provider.price_calls == calls_after_first_failure + 1


def test_recovers_and_clears_stale_flag():
    provider, clock, service = make_service()
    service.get("US")
    provider.failing = True
    clock.now += 101
    assert service.get("US").stale

    provider.failing = False
    clock.now += 61
    assert service.get("US").stale is False


def test_too_old_snapshot_is_not_served():
    provider, clock, service = make_service()
    service.get("US")
    provider.failing = True
    clock.now += 5000

    with pytest.raises(MarketDataError):
        service.get("US")


def test_no_snapshot_and_failure_raises():
    provider, _, service = make_service()
    provider.failing = True
    with pytest.raises(MarketDataError):
        service.get("US")


def test_with_retries_backs_off_then_succeeds():
    delays = []
    attempts = {"n": 0}

    def action():
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise MarketDataError("boom")
        return "ok"

    assert with_retries(action, attempts=3, base_delay=1.0, sleep=delays.append) == "ok"
    assert delays == [1.0, 2.0]


def test_with_retries_gives_up():
    def action():
        raise MarketDataError("down")

    with pytest.raises(MarketDataError):
        with_retries(action, attempts=2, base_delay=0.0, sleep=lambda _: None)


def test_api_reports_stale_flag(client):
    body = client.post("/v1/portfolio/recommend", json={"topN": 3}).json()
    assert body["stale"] is False
    assert "generatedAt" in body
