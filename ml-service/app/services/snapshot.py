import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime

import pandas as pd

from app.config import Settings
from app.data.providers import Fundamentals, MarketDataError, MarketDataProvider
from app.data.universe import Universe, get_universe
from app.services.features import clean_prices, compute_features
from app.services.ml_model import MLResult, train_and_predict
from app.services.scoring import FactorFrames, build_raw_factors, standardise

logger = logging.getLogger(__name__)

MIN_UNIVERSE_SIZE = 5


@dataclass
class Snapshot:
    as_of: datetime
    universe: Universe
    provider: str
    prices: pd.DataFrame
    features: pd.DataFrame
    fundamentals: dict[str, Fundamentals]
    ml: MLResult | None
    frames: FactorFrames
    generated_at: datetime
    stale: bool = False

    @property
    def ml_active(self) -> bool:
        return self.ml is not None and self.ml.usable


class SnapshotService:
    """Builds and caches everything derived from market data for a universe.

    Snapshots are refreshed after `snapshot_ttl_seconds`. If a refresh fails (for example Yahoo
    is rate-limiting us) the last good snapshot is served, flagged `stale`, for up to
    `max_stale_seconds`; failed refreshes are not retried more often than every
    `refresh_cooldown_seconds`.
    """

    def __init__(
        self,
        provider: MarketDataProvider,
        settings: Settings,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._provider = provider
        self._settings = settings
        self._clock = clock
        self._entries: dict[str, tuple[Snapshot, float]] = {}
        self._next_attempt: dict[str, float] = {}
        self._lock = threading.Lock()

    @property
    def provider_name(self) -> str:
        return self._provider.name

    def get(self, country: str) -> Snapshot:
        universe = get_universe(country)
        key = universe.country
        with self._lock:
            now = self._clock()
            entry = self._entries.get(key)
            if entry is not None and now - entry[1] < self._settings.snapshot_ttl_seconds:
                return entry[0]
            if entry is not None and now < self._next_attempt.get(key, 0.0):
                return self._stale_or_raise(key, entry, now, None)
            try:
                snapshot = self._build(universe)
            except MarketDataError as exc:
                self._next_attempt[key] = now + self._settings.refresh_cooldown_seconds
                return self._stale_or_raise(key, entry, now, exc)
            self._entries[key] = (snapshot, now)
            self._next_attempt.pop(key, None)
            return snapshot

    def _stale_or_raise(
        self,
        key: str,
        entry: tuple[Snapshot, float] | None,
        now: float,
        error: MarketDataError | None,
    ) -> Snapshot:
        if entry is not None and now - entry[1] <= self._settings.max_stale_seconds:
            logger.warning(
                "serving stale %s snapshot (%.0fs old)%s",
                key, now - entry[1], f": {error}" if error else "",
            )
            return replace(entry[0], stale=True)
        if error is not None:
            raise error
        raise MarketDataError("Market data is unavailable and no recent snapshot exists")
    def _build(self, universe: Universe) -> Snapshot:
        logger.info("building snapshot for %s via %s", universe.country, self._provider.name)
        prices = clean_prices(
            self._provider.prices(list(universe.tickers), self._settings.history_period_days)
        )
        if prices.shape[1] < MIN_UNIVERSE_SIZE:
            raise MarketDataError(
                f"Only {prices.shape[1]} tickers have enough history; need {MIN_UNIVERSE_SIZE}"
            )

        features = compute_features(prices)
        prices = prices[features.index]
        fundamentals = self._provider.fundamentals(list(features.index))
        ml = train_and_predict(prices, self._settings)
        frames = standardise(build_raw_factors(features, fundamentals, ml))

        as_of = prices.index[-1]
        as_of = (as_of.to_pydatetime() if hasattr(as_of, "to_pydatetime") else datetime.now(UTC))
        return Snapshot(
            as_of=as_of.replace(tzinfo=UTC),
            universe=universe,
            provider=self._provider.name,
            prices=prices,
            features=features,
            fundamentals=fundamentals,
            ml=ml,
            frames=frames,
            generated_at=datetime.now(UTC),
        )
