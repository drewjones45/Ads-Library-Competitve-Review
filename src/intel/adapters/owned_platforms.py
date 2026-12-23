"""The ad platforms the creative-performance report can read owned accounts from.

One entry per platform. The CLI, the ingest commands and the dashboard all look
platforms up here, so adding the next one is a client module, an ingest module
that returns the same summary dict, and an entry below. The metric names are the
part to be careful with: `video_3s` and `thruplays` are stored under Meta's names
for every platform, and `hook_secs` / `hold` say what each platform really counts.
"""
from __future__ import annotations

import importlib
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Callable, Iterator


class UnknownPlatform(ValueError):
    pass


@dataclass(frozen=True)
class Platform:
    key: str            # stored in owned_ads.platform
    label: str
    source: str         # ads.source / creatives.source; competitor reports exclude it
    account_hint: str   # how the account id looks on this platform
    ingest_path: str    # "module:function", imported on use
    series: Callable[..., Iterator["SeriesChunk"]]
    error_path: str     # "module:ExceptionClass"
    ads_manager: str    # account link; {account} and {ad} are filled in
    links_to_ad: bool   # whether that link opens the ad itself
    hook_secs: int      # `video_3s` holds views of at least this many seconds
    hold: str           # what `thruplays` holds
    purchases: str      # which surfaces `purchases` covers
    windows: bool       # whether attribution can be re-weighted by window
    rankings: bool      # whether the platform grades ads against competitors

    def _load(self, path: str) -> Any:
        module, name = path.split(":")
        return getattr(importlib.import_module(module, __package__), name)

    @property
    def ingest(self) -> Callable[..., dict[str, Any]]:
        return self._load(self.ingest_path)

    @property
    def error(self) -> type[Exception]:
        return self._load(self.error_path)


@dataclass
class SeriesChunk:
    """One span of a series pull. `error` is set when the span failed, so a caller
    can report it and keep the spans that worked."""
    since: str
    until: str
    rows: list[dict[str, Any]]
    warnings: list[str]
    error: str | None = None


def _spans(since: str, until: str, step: int) -> Iterator[tuple[str, str]]:
    cur, last = date.fromisoformat(since), date.fromisoformat(until)
    if not step:
        yield since, until
        return
    while cur <= last:
        end = min(cur + timedelta(days=step - 1), last)
        yield cur.isoformat(), end.isoformat()
        cur = end + timedelta(days=1)


def meta_series(account_id: str, *, since: str, until: str, increment: int,
                chunk_days: int = 0) -> Iterator[SeriesChunk]:
    """Daily pulls go out 15 days at a time: a 90-day ad-level daily query is a
    load failure on these accounts, not a transient one."""
    from . import meta_account as ma
    for s, u in _spans(since, until, chunk_days or (15 if increment == 1 else 0)):
        try:
            raw = ma.fetch_series(account_id, since=s, until=u, increment=increment)
        except ma.MetaAccountError as exc:
            yield SeriesChunk(s, u, [], [], str(exc))
            continue
        yield SeriesChunk(s, u, [ma.normalize_series_row(r) for r in raw], [])


def tiktok_series(account_id: str, *, since: str, until: str, increment: int,
                  chunk_days: int = 0) -> Iterator[SeriesChunk]:
    """TikTok serves at most 30 days of daily data per request. Weekly buckets are
    summed from daily rows, so their chunks are whole weeks: a bucket split over
    two chunks would be written twice, the second time with only its own half."""
    from . import tiktok_account as tt
    step = min(chunk_days or tt.MAX_DAILY_DAYS, tt.MAX_DAILY_DAYS)
    if increment > 1:
        step = max(step // increment, 1) * increment
    for s, u in _spans(since, until, step):
        try:
            rep = tt.fetch_series(account_id, since=s, until=u, increment=increment)
        except tt.TikTokAccountError as exc:
            yield SeriesChunk(s, u, [], [], str(exc))
            continue
        yield SeriesChunk(s, u, rep.rows, rep.warnings)


META = Platform(
    key="meta", label="Meta", source="meta_owned",
    account_hint="numeric, no 'act_' prefix",
    ingest_path=".meta_account_ingest:ingest_account",
    series=meta_series,
    error_path=".meta_account:MetaAccountError",
    ads_manager=("https://adsmanager.facebook.com/adsmanager/manage/ads"
                 "?act={account}&selected_ad_ids={ad}"),
    links_to_ad=True,
    hook_secs=3, hold="Thruplay",
    purchases="website, app and offline",
    windows=True, rankings=True,
)

TIKTOK = Platform(
    key="tiktok", label="TikTok", source="tiktok_owned",
    account_hint="the advertiser id, `aadvid` in the Ads Manager URL",
    ingest_path=".tiktok_account_ingest:ingest_account",
    series=tiktok_series,
    error_path=".tiktok_account:TikTokAccountError",
    ads_manager="https://ads.tiktok.com/i18n/perf/adgroup?aadvid={account}",
    links_to_ad=False,
    hook_secs=2, hold="6s view",
    purchases="website, app and TikTok Shop",
    windows=False, rankings=False,
)

PLATFORMS: dict[str, Platform] = {p.key: p for p in (META, TIKTOK)}


def get(key: str) -> Platform:
    try:
        return PLATFORMS[key]
    except KeyError:
        raise UnknownPlatform(
            f"unknown platform '{key}'; known: {', '.join(PLATFORMS)}") from None
