"""Owned TikTok ad-account client: the TikTok counterpart to `meta_account.py`.

Reads an advertiser account the user owns through TikTok's Marketing API
(`business-api.tiktok.com/open_api/v1.3`) and normalizes it into the same row
shapes the Meta lane produces, so storage, vision analysis and the performance
dashboard need no TikTok-specific path.

Metric mapping (the load-bearing part)
--------------------------------------
The two platforms do not define the same things, and two names mislead outright:

  * TikTok's `clicks` is *destination* clicks. Meta's `clicks` is every click on
    the ad, likes and profile taps included. TikTok's equivalent of that is
    `engagements` ("Clicks (all)"), so `clicks` here reads `engagements` and
    `link_clicks` reads TikTok's `clicks`. Mapped name-to-name, TikTok CTR would
    be compared against a Meta CTR that counts far more.
  * `total_complete_payment_rate` is money, not a rate: it is the total value of
    website purchases.

Three more have no exact equivalent, so the closest one is used and the
dashboard labels it:

  * `video_3s` holds TikTok's 2-second views. TikTok has no 3-second metric.
  * `thruplays` holds 6-second views. TikTok's 15-second metric matches Meta's
    ThruPlay definition but is only returned to focused-view advertisers.
  * Purchases are summed over website, app and TikTok Shop. Each is a separate
    metric on TikTok and none contains another, so summing is right here, where
    on Meta (whose surfaces overlap) it would double-count.

Asset URLs expire
-----------------
Video preview links last about 6 hours, image and Spark Ad links about 1. Every
asset is therefore downloaded at ingest and no TikTok URL is stored.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Iterable, Iterator

import httpx

# Hint lists are shared on purpose: one agency names its audiences the same way on
# both platforms, and SPEC §10 has them re-tuned per client.
from .meta_account import _LOOKALIKE_HINTS, _RETARGET_HINTS


log = logging.getLogger("intel.tiktok_account")

BASE = "https://business-api.tiktok.com/open_api/v1.3"
AUTH_URL = "https://business-api.tiktok.com/portal/auth"

# Attributes the report itself can carry. Requested even though `ad/get` returns
# most of them, because an ad that `ad/get` cannot resolve would otherwise have
# metrics and no name.
ATTR_METRICS = [
    "ad_name", "ad_text", "campaign_id", "campaign_name",
    "adgroup_id", "adgroup_name",
]

CORE_METRICS = [
    "spend", "impressions", "reach", "frequency",
    "clicks", "engagements",
    "video_play_actions", "video_watched_2s", "video_watched_6s",
    "video_views_p25", "video_views_p50", "video_views_p75", "video_views_p100",
    # Purchases, one pair (count, value) per surface: website, app, TikTok Shop.
    "complete_payment", "total_complete_payment_rate", "value_per_complete_payment",
    "total_purchase", "total_purchase_value",
    "onsite_shopping", "total_onsite_shopping_value",
    # Funnel steps, same three surfaces.
    "web_event_add_to_cart", "total_app_event_add_to_cart", "onsite_on_web_cart",
    "page_content_view_events", "total_view_content", "onsite_on_web_detail",
    "on_web_order", "total_on_web_order_value",
    "conversion",
]

# Metrics some accounts are refused, usually because the matching product or
# market is not enabled. One refused name fails the whole request, so these are
# the first to go when TikTok rejects a report (see `fetch_report`).
EXTRA_METRICS = [
    "initiate_checkout", "total_checkout", "onsite_initiate_checkout_count",
    "form", "onsite_form", "total_sales_lead", "online_consult",
    "user_registration", "total_registration",
    "page_event_search", "total_landing_page_view",
    "website_total_schedule", "website_total_find_location",
    "app_install", "currency",
]

# The series tables hold a handful of columns, so a daily pull asks for only
# those. Fewer metrics also means fewer ways for TikTok to refuse the request.
SERIES_METRICS = [
    "spend", "impressions", "clicks", "engagements",
    "video_play_actions", "video_watched_2s",
    "complete_payment", "total_complete_payment_rate", "value_per_complete_payment",
    "total_purchase", "total_purchase_value",
    "onsite_shopping", "total_onsite_shopping_value",
]

# Without these a row says nothing, so they are never dropped.
_REQUIRED_METRICS = frozenset({"spend", "impressions", "clicks"})

REPORT_PAGE = 1000
MAX_DAILY_DAYS = 30      # inclusive, when the report is split by day
MAX_SUMMARY_DAYS = 365   # inclusive, when it is not
AD_CHUNK = 100
AUDIENCE_CHUNK = 100
VIDEO_CHUNK = 60
IMAGE_CHUNK = 100
POST_CHUNK = 20
GEO_CHUNK = 1000

# TikTok reports failures as HTTP 200 with a nonzero `code`.
_RATE_CODES = frozenset({40016, 40100, 40133})
_TRANSIENT_CODES = frozenset({50000, 51001, 51002, 51004, 51041, 51043, 60001})
_NO_PERMISSION = 40001
_BAD_PARAM = 40002

_sleep = time.sleep   # a seam, so the retry path can be checked without waiting


class TikTokAccountError(RuntimeError):
    def __init__(self, message: str, *, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code

    @property
    def is_permission(self) -> bool:
        return self.code == _NO_PERMISSION


@dataclass
class Report:
    """Rows plus anything the reader has to know before trusting them."""
    rows: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


# ------------------------------------------------------------- transport ---

def _token() -> str:
    tok = os.environ.get("TIKTOK_ACCESS_TOKEN", "").strip()
    if not tok:
        raise TikTokAccountError(
            "TIKTOK_ACCESS_TOKEN not set. Run `intel tiktok-auth` to get one from a "
            "TikTok for Business developer app, or put an existing one in .env.")
    return tok


def _param(v: Any) -> str:
    """TikTok takes list and object query parameters as JSON text."""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (list, tuple, dict)):
        return json.dumps(v, separators=(",", ":"))
    return str(v)


def _send(client: httpx.Client, method: str, path: str, *, what: str,
          headers: dict[str, str] | None = None, tries: int = 5,
          **kw: Any) -> tuple[Any, httpx.Headers]:
    """One API call with bounded backoff. Returns (data, response headers).

    Error text carries TikTok's own message and request id, never the request,
    because the request holds the access token or the app secret.
    """
    url = f"{BASE}/{path}"
    last = ""
    code: int | None = None
    for attempt in range(tries):
        if attempt:
            _sleep(min(2 ** attempt, 30))
        try:
            r = client.request(method, url, headers=headers, **kw)
        except httpx.TransportError as exc:
            last, code = f"network error ({type(exc).__name__})", None
            continue
        if r.status_code == 429 or r.status_code >= 500:
            last, code = f"HTTP {r.status_code}", None
            continue
        try:
            body = r.json()
        except ValueError:
            body = None
        if not isinstance(body, dict) or "code" not in body:
            raise TikTokAccountError(f"{what}: HTTP {r.status_code} without a TikTok payload")
        code = int(body.get("code") or 0)
        if code == 0:
            return body.get("data") or {}, r.headers
        last = f"{body.get('message') or 'unknown error'} (code {code}"
        last += f", request {body['request_id']})" if body.get("request_id") else ")"
        if code not in _RATE_CODES and code not in _TRANSIENT_CODES:
            raise TikTokAccountError(f"{what}: {last}", code=code)
        log.info("%s: %s, attempt %d of %d", what, last, attempt + 1, tries)
    raise TikTokAccountError(f"{what}: {last}, gave up after {tries} attempts", code=code)


def _get(client: httpx.Client, path: str, params: dict[str, Any], *,
         what: str) -> tuple[Any, httpx.Headers]:
    return _send(client, "GET", path, what=what,
                 headers={"Access-Token": _token()},
                 params={k: _param(v) for k, v in params.items() if v is not None})


def _pages(client: httpx.Client, path: str, params: dict[str, Any], *,
           what: str, page_size: int) -> Iterator[tuple[list[dict], dict, httpx.Headers]]:
    page = 1
    while True:
        data, headers = _get(
            client, path, {**params, "page": page, "page_size": page_size}, what=what)
        rows = data.get("list") or []
        info = data.get("page_info") or {}
        yield rows, info, headers
        if not rows or page >= int(info.get("total_page") or 1):
            return
        page += 1


def _chunks(ids: Iterable[Any], n: int) -> Iterator[list[str]]:
    uniq = list(dict.fromkeys(str(i) for i in ids if i))
    for i in range(0, len(uniq), n):
        yield uniq[i:i + n]


def _num(v: Any) -> float:
    """TikTok sends numbers as strings and `-` for "no value"."""
    try:
        return float(str(v).replace(",", "").rstrip("%"))
    except (TypeError, ValueError):
        return 0.0


# --------------------------------------------------------------- reports ---

def _report_pages(client: httpx.Client, account_id: str, *, dims: list[str],
                  metrics: list[str], start: str, end: str) -> Report:
    params = {
        "advertiser_id": account_id,
        "report_type": "BASIC",
        "service_type": "AUCTION",
        "data_level": "AUCTION_AD",
        "dimensions": dims,
        "metrics": metrics,
        "start_date": start,
        "end_date": end,
        "query_lifetime": False,
        "query_mode": "REGULAR",
        # Deleted ads are left out by default. They still spent, so without this
        # the account total falls short of Ads Manager by whatever was deleted.
        "filtering": [{"field_name": "ad_status", "filter_type": "IN",
                       "filter_value": json.dumps(["STATUS_ALL"])}],
    }
    # Keyed on the dimensions: page order is not guaranteed stable, so a row can
    # repeat across pages, and a repeat must not count twice.
    seen: dict[tuple, dict[str, Any]] = {}
    expected = 0
    capped = False
    for rows, info, headers in _pages(client, "report/integrated/get/", params,
                                      what="TikTok report", page_size=REPORT_PAGE):
        expected = int(info.get("total_number") or expected)
        capped = capped or bool(headers.get("X-Tt-Ads-Throttle"))
        for r in rows:
            d = r.get("dimensions") or {}
            seen[tuple(str(d.get(k)) for k in dims)] = {**(r.get("metrics") or {}), **d}
    rep = Report(rows=list(seen.values()))
    if capped:
        rep.warnings.append(
            "TikTok flagged this report as over its ad-count cap, so some ads are missing "
            "and totals are low. Split the account or shorten the window.")
    elif len(seen) < expected:
        rep.warnings.append(
            f"TikTok announced {expected} report rows and returned {len(seen)}; "
            f"re-run to confirm the totals.")
    return rep


def _refused(metrics: list[str], message: str) -> list[str]:
    """Which requested metrics an error message says are not available.

    A message that names most of the request is listing what IS allowed (or
    echoing it back), so there the refused ones are those it leaves out.
    """
    named = [m for m in metrics if re.search(rf"(?<!\w){re.escape(m)}(?!\w)", message)]
    if len(named) > len(metrics) / 2:
        return [m for m in metrics if m not in named]
    return named


def fetch_report(client: httpx.Client, account_id: str, *, dims: list[str],
                 metrics: list[str], start: str, end: str) -> Report:
    """Run an ad-level report, shedding metrics this account is refused.

    One unavailable metric fails the entire request, and which ones are available
    varies by account. So on an invalid-parameter error the metrics TikTok names
    are dropped; if it names none, the optional tier goes. If the request still
    fails, the metrics were not the problem and the error stands.
    """
    metrics = list(metrics)
    dropped: list[str] = []
    while True:
        try:
            rep = _report_pages(client, account_id, dims=dims, metrics=metrics,
                                start=start, end=end)
            break
        except TikTokAccountError as exc:
            if exc.code != _BAD_PARAM:
                raise
            bad = [m for m in _refused(metrics, str(exc)) if m not in _REQUIRED_METRICS]
            bad = bad or [m for m in metrics if m in EXTRA_METRICS]
            if not bad:
                raise
            dropped += bad
            metrics = [m for m in metrics if m not in bad]
            log.info("report refused, retrying without %s", ", ".join(bad))
    if dropped:
        rep.warnings.append(
            "TikTok would not report these metrics for this account, so they read as zero: "
            + ", ".join(dropped))
    return rep


def _span(since: str, until: str) -> int:
    n = (date.fromisoformat(until) - date.fromisoformat(since)).days + 1
    if n < 1:
        raise TikTokAccountError(f"--since {since} is after --until {until}")
    return n


def fetch_insights(account_id: str, *, since: str, until: str,
                   client: httpx.Client) -> Report:
    """Whole-window totals, one row per ad."""
    if _span(since, until) > MAX_SUMMARY_DAYS:
        raise TikTokAccountError(
            f"TikTok reports cover at most {MAX_SUMMARY_DAYS} days; "
            f"{since} to {until} is longer")
    return fetch_report(client, account_id, dims=["ad_id"],
                        metrics=ATTR_METRICS + CORE_METRICS + EXTRA_METRICS,
                        start=since, end=until)


def _purchases(row: dict[str, Any]) -> tuple[float, float]:
    """(count, value) across website, app and TikTok Shop."""
    web = _num(row.get("complete_payment"))
    web_value = _num(row.get("total_complete_payment_rate"))
    if web and not web_value:
        web_value = web * _num(row.get("value_per_complete_payment"))
    return (
        web + _num(row.get("total_purchase")) + _num(row.get("onsite_shopping")),
        web_value + _num(row.get("total_purchase_value"))
        + _num(row.get("total_onsite_shopping_value")),
    )


# Conversion events under the dashboard's own names, each with the TikTok metrics
# that add up to it. The keys are families in `synthesis/conversion_events.py`.
_EVENTS: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = [
    # event, count metrics, value metrics
    ("lead", ("form", "onsite_form", "total_sales_lead"), ()),
    ("contact", ("online_consult",), ()),
    ("complete_registration", ("user_registration", "total_registration"), ()),
    ("schedule", ("website_total_schedule",), ()),
    ("find_location", ("website_total_find_location",), ()),
    ("place_order", ("on_web_order",), ("total_on_web_order_value",)),
    ("initiate_checkout", ("initiate_checkout", "total_checkout",
                           "onsite_initiate_checkout_count"), ()),
    ("add_to_cart", ("web_event_add_to_cart", "total_app_event_add_to_cart",
                     "onsite_on_web_cart"), ()),
    ("view_content", ("page_content_view_events", "total_view_content",
                      "onsite_on_web_detail"), ()),
    ("landing_page_view", ("total_landing_page_view",), ()),
    ("search", ("page_event_search",), ()),
    ("app_install", ("app_install",), ()),
    # Whatever each ad group is optimized toward. It mixes different outcomes
    # across ad groups and overlaps the events above, hence its own name.
    ("ad_group_goal", ("conversion",), ()),
]


def _events(row: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    pu, rv = _purchases(row)
    if pu:
        out.append({"event": "purchase", "value": pu, "revenue": round(rv, 2),
                    "metrics": [m for m in ("complete_payment", "total_purchase",
                                            "onsite_shopping") if _num(row.get(m))]})
    for event, counts, values in _EVENTS:
        hit = [m for m in counts if _num(row.get(m))]
        if hit:
            out.append({"event": event, "value": sum(_num(row.get(m)) for m in hit),
                        "revenue": round(sum(_num(row.get(m)) for m in values), 2),
                        "metrics": hit})
    return out


def _delivered(row: dict[str, Any]) -> bool:
    """Whether a report row says anything at all. Meta omits ads that did not
    run; TikTok can return them as a row of zeros."""
    return any(_num(row.get(m)) for m in (
        "spend", "impressions", "engagements", "clicks",
        "complete_payment", "total_purchase", "onsite_shopping", "conversion"))


def _clicks_all(row: dict[str, Any]) -> float:
    """`engagements`, or destination clicks when TikTok withheld it."""
    return _num(row.get("engagements")) or _num(row.get("clicks"))


def normalize_insight(row: dict[str, Any], *, since: str, until: str) -> dict[str, Any] | None:
    """One report row in the shape `storage.upsert_ad_performance` takes, or None
    for an ad that did not deliver."""
    if not _delivered(row):
        return None
    imp, spend = _num(row.get("impressions")), _num(row.get("spend"))
    clicks = _clicks_all(row)
    purchases, revenue = _purchases(row)
    ev = {e["event"]: e["value"] for e in _events(row)}

    def text(k: str) -> str | None:
        v = row.get(k)
        return None if v in (None, "", "-") else str(v)

    return {
        "platform_ad_id": text("ad_id"),
        "ad_name": text("ad_name"), "ad_text": text("ad_text"),
        "campaign_id": text("campaign_id"), "campaign_name": text("campaign_name"),
        "adset_id": text("adgroup_id"), "adset_name": text("adgroup_name"),
        "currency": text("currency"),
        "date_start": since, "date_stop": until,
        "impressions": imp, "spend": spend, "clicks": clicks,
        "ctr": 100.0 * clicks / imp if imp else 0.0,
        "cpc": spend / clicks if clicks else 0.0,
        "cpm": 1000.0 * spend / imp if imp else 0.0,
        "reach": _num(row.get("reach")), "frequency": _num(row.get("frequency")),
        "link_clicks": _num(row.get("clicks")),
        "purchases": purchases, "revenue": revenue,
        "roas": revenue / spend if spend else 0.0,
        "landing_page_views": ev.get("landing_page_view", 0.0),
        "view_content": ev.get("view_content", 0.0),
        "add_to_cart": ev.get("add_to_cart", 0.0),
        "initiate_checkout": ev.get("initiate_checkout", 0.0),
        "thruplays": _num(row.get("video_watched_6s")),
        "video_p25": _num(row.get("video_views_p25")),
        "video_p50": _num(row.get("video_views_p50")),
        "video_p75": _num(row.get("video_views_p75")),
        "video_p100": _num(row.get("video_views_p100")),
        "video_3s": _num(row.get("video_watched_2s")),
        "video_plays": _num(row.get("video_play_actions")),
        # TikTok grades neither ads nor attribution windows. None, not zero: the
        # dashboard then leaves these ads out of both views.
        "quality_ranking": None, "engagement_rate_ranking": None,
        "conversion_rate_ranking": None, "attribution_json": None,
        # `events` feeds the conversion picker. `tiktok` keeps every nonzero
        # metric under TikTok's own name, so any figure on the page can be traced
        # back to an Ads Manager column.
        "extra_json": json.dumps({
            "events": _events(row),
            "tiktok": {m: _num(row.get(m)) for m in CORE_METRICS + EXTRA_METRICS
                       if m != "currency" and _num(row.get(m))},
        }),
    }


def fetch_daily(account_id: str, *, since: str, until: str,
                client: httpx.Client) -> Report:
    """Per-ad, per-day rows in the shape the series tables take.

    TikTok caps a daily report at 30 days, so longer spans are split. Spans never
    share a day, which is what makes concatenating them safe.
    """
    _span(since, until)
    out = Report()
    cur, end = date.fromisoformat(since), date.fromisoformat(until)
    while cur <= end:
        stop = min(cur + timedelta(days=MAX_DAILY_DAYS - 1), end)
        rep = fetch_report(client, account_id, dims=["ad_id", "stat_time_day"],
                           metrics=SERIES_METRICS,
                           start=cur.isoformat(), end=stop.isoformat())
        out.warnings += [w for w in rep.warnings if w not in out.warnings]
        for r in rep.rows:
            if not _delivered(r):
                continue
            day = str(r.get("stat_time_day") or "")[:10]
            pu, rv = _purchases(r)
            out.rows.append({
                "platform_ad_id": str(r.get("ad_id") or ""),
                "date_start": day, "date_stop": day,
                "impressions": _num(r.get("impressions")), "spend": _num(r.get("spend")),
                "clicks": _clicks_all(r), "purchases": pu, "revenue": rv,
                "video_3s": _num(r.get("video_watched_2s")),
                "video_plays": _num(r.get("video_play_actions")),
            })
        cur = stop + timedelta(days=1)
    return out


def to_buckets(rows: Iterable[dict[str, Any]], *, since: str, days: int = 7) -> list[dict]:
    """Roll daily rows into N-day buckets counted from `since`.

    TikTok's own weekly dimension snaps to calendar weeks, while Meta's
    `time_increment=7` counts from the start of the range. The sparklines lay
    every ad on one shared axis, so mixing the two would interleave two sets of
    weeks and draw a sawtooth out of steady spend. Counting from the same `since`
    puts both platforms on the same buckets.
    """
    d0 = date.fromisoformat(since)
    keys = ("impressions", "spend", "clicks", "purchases", "revenue",
            "video_3s", "video_plays")
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for r in rows:
        i = (date.fromisoformat(r["date_start"]) - d0).days // days
        start = d0 + timedelta(days=i * days)
        b = out.setdefault((r["platform_ad_id"], start.isoformat()), {
            "platform_ad_id": r["platform_ad_id"], "date_start": start.isoformat(),
            "date_stop": (start + timedelta(days=days - 1)).isoformat(),
            **{k: 0.0 for k in keys}})
        for k in keys:
            b[k] += r[k]
    return list(out.values())


def fetch_series(account_id: str, *, since: str, until: str, increment: int = 7,
                 client: httpx.Client | None = None) -> Report:
    """Daily rows, or N-day buckets built from them."""
    owns = client is None
    c = client or httpx.Client(timeout=120)
    try:
        rep = fetch_daily(account_id, since=since, until=until, client=c)
    finally:
        if owns:
            c.close()
    if increment > 1:
        rep.rows = to_buckets(rep.rows, since=since, days=increment)
    return rep


# -------------------------------------------------------- ads + ad groups ---

def fetch_ads(account_id: str, ad_ids: Iterable[str], *,
              client: httpx.Client) -> dict[str, dict[str, Any]]:
    """Ad nodes by id, deleted ads included.

    For Upgraded Smart+ campaigns the report's `ad_id` is a creative id, and this
    endpoint accepts and returns the same one. GMV Max ads are not served here;
    they keep their metrics and are counted as `no_asset`.
    """
    out: dict[str, dict[str, Any]] = {}
    for chunk in _chunks(ad_ids, AD_CHUNK):
        for rows, _info, _h in _pages(
                client, "ad/get/",
                {"advertiser_id": account_id,
                 "filtering": {"ad_ids": chunk, "primary_status": "STATUS_ALL"}},
                what="TikTok ads", page_size=AD_CHUNK):
            for ad in rows:
                if ad.get("ad_id"):
                    out[str(ad["ad_id"])] = ad
    return out


def fetch_adgroups(account_id: str, adgroup_ids: Iterable[str], *,
                   client: httpx.Client) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for chunk in _chunks(adgroup_ids, AD_CHUNK):
        for rows, _info, _h in _pages(
                client, "adgroup/get/",
                {"advertiser_id": account_id,
                 "filtering": {"adgroup_ids": chunk, "primary_status": "STATUS_ALL"}},
                what="TikTok ad groups", page_size=AD_CHUNK):
            for g in rows:
                if g.get("adgroup_id"):
                    out[str(g["adgroup_id"])] = g
    return out


def fetch_audiences(account_id: str, audience_ids: Iterable[str], *,
                    client: httpx.Client) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for chunk in _chunks(audience_ids, AUDIENCE_CHUNK):
        for rows, _info, _h in _pages(
                client, "dmp/custom_audience/list/",
                {"advertiser_id": account_id, "custom_audience_ids": chunk},
                what="TikTok audiences", page_size=AUDIENCE_CHUNK):
            for a in rows:
                if a.get("audience_id"):
                    out[str(a["audience_id"])] = a
    return out


def fetch_geo_types(account_id: str, location_ids: Iterable[str], *,
                    client: httpx.Client) -> dict[str, str]:
    """Location id to COUNTRY / PROVINCE / CITY / DISTRICT / DMA / ZIP_CODE."""
    out: dict[str, str] = {}
    for chunk in _chunks(location_ids, GEO_CHUNK):
        data, _h = _get(client, "tool/targeting/info/",
                        {"advertiser_id": account_id, "scene": "GEO",
                         "targeting_ids": chunk}, what="TikTok locations")
        for t in data.get("targeting_tag_list") or []:
            geo = t.get("geo") or {}
            if geo.get("geo_id") and geo.get("geo_type"):
                out[str(geo["geo_id"])] = str(geo["geo_type"])
    return out


def fetch_accounts(account_ids: Iterable[str], *,
                   client: httpx.Client) -> dict[str, dict[str, Any]]:
    """Name, currency and timezone of advertiser accounts, by id."""
    out: dict[str, dict[str, Any]] = {}
    for chunk in _chunks(account_ids, AD_CHUNK):
        data, _h = _get(client, "advertiser/info/",
                        {"advertiser_ids": chunk,
                         "fields": ["advertiser_id", "name", "currency", "timezone"]},
                        what="TikTok advertiser")
        for a in data.get("list") or []:
            if a.get("advertiser_id"):
                out[str(a["advertiser_id"])] = a
    return out


# ------------------------------------------------------- classification ---

def _is_catalog(ad: dict[str, Any]) -> bool:
    return ("CATALOG" in str(ad.get("ad_format") or "").upper()
            or str(ad.get("vertical_video_strategy") or "").upper().startswith("CATALOG"))


def is_spark(ad: dict[str, Any]) -> bool:
    """A Spark Ad boosts a post from a real TikTok account. A custom identity is
    just a name and avatar typed into the ad, so it has no post behind it."""
    return bool(ad.get("tiktok_item_id")) and ad.get("identity_type") != "CUSTOMIZED_USER"


def classify_creative(ad: dict[str, Any]) -> str:
    """analyzable | dpa | no_asset, with the meanings `meta_account` gives them."""
    if not ad:
        return "no_asset"
    if _is_catalog(ad):
        return "dpa"
    if ad.get("video_id") or ad.get("image_ids") or is_spark(ad):
        return "analyzable"
    if ad.get("catalog_id") or ad.get("product_set_id") or ad.get("shopping_ads_video_package_id"):
        return "dpa"
    return "no_asset"


def creative_format(ad: dict[str, Any]) -> str | None:
    fmt = str(ad.get("ad_format") or "").strip().upper()
    if not is_spark(ad):
        return fmt or None
    kind = ("CAROUSEL" if "CAROUSEL" in fmt else "IMAGE" if "IMAGE" in fmt else "VIDEO")
    return f"SPARK_{kind}"


def creative_copy(ad: dict[str, Any]) -> dict[str, Any]:
    texts = [t for t in (ad.get("ad_texts") or []) if t]
    urls = [u for u in (ad.get("landing_page_urls") or []) if u]
    first = urls[0] if urls else None
    if isinstance(first, dict):
        first = first.get("landing_page_url")
    cta = ad.get("call_to_action")
    if not cta and ad.get("call_to_action_id"):
        cta = "DYNAMIC_CTA"   # TikTok picks the wording per viewer
    return {
        # TikTok ads have no headline. `display_name` is the brand, not a title.
        "title": None,
        "body": ad.get("ad_text") or (texts[0] if texts else None),
        "cta_type": cta or None,
        "link_url": ad.get("landing_page_url") or first,
    }


# Audience types built from the brand's own data. "Lookalike" is modelled off
# these but points at strangers, so it counts as prospecting, same as on Meta.
_FIRST_PARTY_TYPES = ("customer file", "engagement", "app activity", "website",
                      "lead generation", "business account", "ad shop")


def _age_range(groups: Any) -> str:
    """AGE_18_24 + AGE_25_34 → "18-34". Gaps are kept: 18-24 with 45-54 is two
    ranges, and "18-54" would claim ages the ad group excluded."""
    bands = []
    for g in groups or []:
        m = re.match(r"AGE_(\d+)_(\d+)$", str(g).strip())
        if m:
            bands.append((int(m[1]), int(m[2])))
    if not bands:
        return "unspecified"
    merged: list[list[int]] = []
    for lo, hi in sorted(bands):
        if merged and lo <= merged[-1][1] + 1:
            merged[-1][1] = max(hi, merged[-1][1])
        else:
            merged.append([lo, hi])
    # 55-100 is TikTok's "55+". Meta writes the same open top as 65.
    return ", ".join(f"{lo}-{65 if hi >= 65 else hi}" for lo, hi in merged)


def _geo_scope(group: dict[str, Any], geo_types: dict[str, str]) -> str:
    if group.get("zipcode_ids"):
        return "regional"
    types = {geo_types.get(str(i)) for i in group.get("location_ids") or []}
    if not types or None in types:
        return "unspecified"
    if types == {"COUNTRY"}:
        return "national"
    if types == {"DMA"}:
        return "dma"
    return "regional"


def classify_audience(group: dict[str, Any], audiences: dict[str, dict[str, Any]],
                      geo_types: dict[str, str]) -> dict[str, Any]:
    """Audience facets for one ad group, on the same scale as the Meta lane.

    TikTok states outright most of what Meta leaves to inference: every custom
    audience has a type, and catalog and app retargeting have their own fields.
    Names are therefore read only for an attached audience whose type did not
    settle it. An ad group with no audience attached is never called retargeting
    on its name alone, where "Purchase - Broad" would match the hint list.
    """
    ids = [str(i) for i in group.get("audience_ids") or []]
    attached = [audiences.get(i) or {} for i in ids]
    names = [str(a.get("name") or i) for a, i in zip(attached, ids)]
    types = [str(a.get("audience_type") or "").lower() for a in attached]
    text = " ".join([*names, str(group.get("adgroup_name") or "")]).lower() if ids else ""

    def hinted(hints: tuple[str, ...]) -> bool:
        return any(h in text for h in hints)

    retarget = str(group.get("shopping_ads_retargeting_type") or "OFF").upper()
    has_interest = any(group.get(k) for k in (
        "interest_category_ids", "interest_keyword_ids",
        "purchase_intention_keyword_ids", "actions"))

    if retarget != "OFF" or str(group.get("audience_type") or "").startswith("INCLUDE_"):
        stage = "retargeting"
    elif any(f in t for t in types for f in _FIRST_PARTY_TYPES):
        stage = "retargeting"
    elif any("lookalike" in t for t in types) or hinted(_LOOKALIKE_HINTS):
        stage = "lookalike"
    elif hinted(_RETARGET_HINTS):
        stage = "retargeting"
    elif has_interest:
        stage = "interest"
    elif ids:
        stage = "custom_audience_other"
    elif group:
        stage = "prospecting_broad"
    else:
        stage = "unknown"

    return {
        "audience_stage": stage,
        "audience_gender": {"GENDER_MALE": "men", "GENDER_FEMALE": "women"}.get(
            str(group.get("gender") or "").strip().upper(), "all"),
        "audience_age": _age_range(group.get("age_groups")),
        "audience_geo": _geo_scope(group, geo_types),
        "audience_name": group.get("adgroup_name"),
        "audience_custom": "; ".join(names[:4]) or None,
        "optimization_goal": group.get("optimization_event") or group.get("optimization_goal"),
    }


# ---------------------------------------------------------------- assets ---

def fetch_videos(account_id: str, video_ids: Iterable[str], *,
                 client: httpx.Client) -> dict[str, dict[str, Any]]:
    """Library videos by id: `video_cover_url` and a short-lived `preview_url`."""
    out: dict[str, dict[str, Any]] = {}
    for chunk in _chunks(video_ids, VIDEO_CHUNK):
        data, _h = _get(client, "file/video/ad/info/",
                        {"advertiser_id": account_id, "video_ids": chunk},
                        what="TikTok videos")
        for v in data.get("list") or []:
            if v.get("video_id"):
                out[str(v["video_id"])] = v
    return out


def fetch_images(account_id: str, image_ids: Iterable[str], *,
                 client: httpx.Client) -> dict[str, str]:
    """Image id to a short-lived URL."""
    out: dict[str, str] = {}
    for chunk in _chunks(image_ids, IMAGE_CHUNK):
        data, _h = _get(client, "file/image/ad/info/",
                        {"advertiser_id": account_id, "image_ids": chunk},
                        what="TikTok images")
        for i in data.get("list") or []:
            url = i.get("image_url") or i.get("url")
            if i.get("image_id") and url:
                out[str(i["image_id"])] = url
    return out


def fetch_posts(account_id: str, ads: Iterable[dict[str, Any]], *,
                client: httpx.Client) -> tuple[dict[str, dict[str, Any]], str | None]:
    """The organic posts behind Spark Ads, by post id, and a warning if any failed.

    Posts are looked up through the identity that authorized them, so requests are
    grouped by identity. One post whose authorization lapsed fails its whole
    batch; such a batch is retried a post at a time so it costs only itself.
    """
    groups: dict[tuple, list[str]] = {}
    for ad in ads:
        kind = "CAROUSEL" if "CAROUSEL" in str(ad.get("ad_format") or "").upper() else "VIDEO"
        key = (ad.get("identity_type"), ad.get("identity_id"),
               ad.get("identity_authorized_bc_id"), kind)
        groups.setdefault(key, []).append(str(ad["tiktok_item_id"]))

    out: dict[str, dict[str, Any]] = {}
    failed: set[str] = set()
    reason = ""

    def pull(key: tuple, items: list[str]) -> None:
        data, _h = _get(client, "identity/video/info/", {
            "advertiser_id": account_id, "identity_type": key[0], "identity_id": key[1],
            "identity_authorized_bc_id": key[2] or None, "item_type": key[3],
            "item_ids": items}, what="TikTok Spark Ad posts")
        found = data.get("video_details") or [data.get("video_detail") or {}]
        for d in found:
            if d.get("item_id"):
                out[str(d["item_id"])] = d

    for key, ids in groups.items():
        for chunk in _chunks(ids, POST_CHUNK):
            try:
                pull(key, chunk)
                continue
            except TikTokAccountError as exc:
                reason = str(exc)
                if exc.is_permission or len(chunk) == 1:
                    failed.update(chunk)
                    continue
            for item in chunk:
                try:
                    pull(key, [item])
                except TikTokAccountError as exc:
                    reason = str(exc)
                    failed.add(item)
    if not failed:
        return out, None
    return out, f"{len(failed)} Spark Ad post(s) could not be read: {reason}"


# ----------------------------------------------------------------- OAuth ---

def app_credentials() -> tuple[str, str]:
    app, secret = (os.environ.get(k, "").strip()
                   for k in ("TIKTOK_APP_ID", "TIKTOK_APP_SECRET"))
    if not app or not secret:
        raise TikTokAccountError(
            "TIKTOK_APP_ID and TIKTOK_APP_SECRET must be set in .env. Both are on the "
            "app's page at business-api.tiktok.com under My Apps.")
    return app, secret


def exchange_auth_code(auth_code: str, *, client: httpx.Client) -> tuple[str, list[str]]:
    """Trade a one-time code (valid for an hour) for (access token, account ids)."""
    app, secret = app_credentials()
    data, _h = _send(client, "POST", "oauth2/access_token/", what="TikTok sign-in", tries=1,
                     json={"app_id": app, "secret": secret, "auth_code": auth_code})
    tok = data.get("access_token")
    if not tok:
        raise TikTokAccountError("TikTok sign-in: the response carried no access token")
    return str(tok), [str(i) for i in data.get("advertiser_ids") or []]
