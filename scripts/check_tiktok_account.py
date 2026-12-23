#!/usr/bin/env python3
"""Assertions for owned TikTok ad-account ingest, against a fake TikTok API.

A wrong metric mapping still renders a plausible dashboard: swap destination
clicks for all clicks and TikTok simply looks like a platform with a bad CTR. So
the mapping, the request limits and the failure paths are pinned here.

`FakeTikTok` answers in the documented response shapes and refuses what TikTok
documents as refused (31-day daily reports, oversized id lists, a missing token).
It is not TikTok: passing means the client follows the documentation, and only a
live account can show that the documentation is followed back.

    python3 scripts/check_tiktok_account.py
"""
from __future__ import annotations

import functools
import io
import json
import os
import sqlite3
import sys
import tempfile
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
TMP = tempfile.TemporaryDirectory(prefix="tiktok-check-")
os.environ.update(INTEL_DATA_DIR=TMP.name, INTEL_DB_PATH=f"{TMP.name}/check.db",
                  TIKTOK_ACCESS_TOKEN="check-token", TIKTOK_APP_ID="app",
                  TIKTOK_APP_SECRET="check-secret")

import httpx  # noqa: E402
from PIL import Image  # noqa: E402

from intel import storage  # noqa: E402
from intel.adapters import owned_platforms, tiktok_account as tt  # noqa: E402
from intel.adapters.tiktok_account_ingest import ingest_account  # noqa: E402
from intel.synthesis.conversion_events import build_catalog, per_ad_counts  # noqa: E402
from intel.synthesis.performance_dashboard import build_performance_dashboard  # noqa: E402

FAILS: list[str] = []
ACCOUNT = "7000000000000000001"


def check(name: str, got, want) -> None:
    if got == want:
        print(f"  ok   {name}")
    else:
        FAILS.append(name)
        print(f"  FAIL {name}: got {got!r}, want {want!r}")


def picture(fmt: str) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (36, 64), (200, 30, 60)).save(buf, fmt)
    return buf.getvalue()


class FakeTikTok:
    """Just enough of the v1.3 API, with its documented limits enforced."""

    def __init__(self) -> None:
        self.days: dict[tuple[str, str], dict] = {}   # (ad_id, day) → metrics
        self.ads: dict[str, dict] = {}
        self.groups: dict[str, dict] = {}
        self.audiences: dict[str, dict] = {}
        self.geo: dict[str, str] = {}
        self.posts: dict[str, dict] = {}
        self.currency = "USD"
        self.calls: list[tuple[str, dict]] = []
        self.refuse: dict[str, tuple[int, str]] = {}   # path → (code, message)
        self.bad_metrics: set[str] = set()
        self.name_bad_metrics = True
        self.flaky: list[object] = []                  # responses served before real ones
        self.page_size = 1000
        self.headers: dict[str, str] = {}

    def paths(self) -> list[str]:
        return [p for p, _ in self.calls]

    def handle(self, req: httpx.Request) -> httpx.Response:
        if req.url.host == "cdn.test":
            if "Access-Token" in req.headers:
                raise AssertionError("token sent to the CDN")
            if req.url.path.startswith("/gone"):
                return httpx.Response(403)
            body = b"mp4" if req.url.path.endswith("mp4") else picture("WEBP")
            return httpx.Response(200, content=body)
        path = req.url.path.removeprefix("/open_api/v1.3/")
        q = {k: self.decode(v) for k, v in req.url.params.items()}
        self.calls.append((path, q))
        if self.flaky:
            nxt = self.flaky.pop(0)
            return nxt if isinstance(nxt, httpx.Response) else self.error(*nxt)
        if path == "oauth2/access_token/":
            sent = json.loads(req.content)
            if sent != {"app_id": "app", "secret": "check-secret", "auth_code": "code"}:
                return self.error(40002, "bad exchange")
            return self.ok({"access_token": "new-token", "advertiser_ids": [ACCOUNT]})
        if req.headers.get("Access-Token") != "check-token":
            return self.error(40105, "Access token is incorrect or has been revoked.")
        if path in self.refuse:
            return self.error(*self.refuse[path])
        return getattr(self, path.strip("/").replace("/", "_"))(q)

    @staticmethod
    def decode(v: str):
        return json.loads(v) if v[:1] in "[{" else v

    def ok(self, data) -> httpx.Response:
        return httpx.Response(200, headers=self.headers, json={
            "code": 0, "message": "OK", "request_id": "r1", "data": data})

    @staticmethod
    def error(code: int, message: str) -> httpx.Response:
        return httpx.Response(200, json={"code": code, "message": message,
                                         "request_id": "r1", "data": {}})

    def paged(self, rows: list, q: dict, limit: int) -> httpx.Response:
        size = int(q["page_size"])
        if size > limit:
            return self.error(40002, f"page_size: must be at most {limit}")
        size, page = min(size, self.page_size), int(q["page"])
        return self.ok({
            "list": rows[(page - 1) * size:page * size],
            "page_info": {"page": page, "page_size": size, "total_number": len(rows),
                          "total_page": max(1, -(-len(rows) // size))}})

    def report_integrated_get(self, q: dict) -> httpx.Response:
        bad = [m for m in q["metrics"] if m in self.bad_metrics]
        if bad:
            return self.error(40002, f"Invalid metric fields: {bad}"
                              if self.name_bad_metrics else "metrics: invalid value")
        start, end = q["start_date"], q["end_date"]
        daily = "stat_time_day" in q["dimensions"]
        span = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
        if span > (30 if daily else 365):
            return self.error(40002, "The time span is too long")
        if json.loads(q["filtering"][0]["filter_value"]) != ["STATUS_ALL"]:
            return self.error(40002, "expected deleted ads to be asked for")
        acc: dict[tuple, dict] = {}
        for (ad, day), m in sorted(self.days.items()):
            if start <= day <= end:
                row = acc.setdefault((ad, day) if daily else (ad,), {})
                for k, v in m.items():
                    row[k] = row.get(k, 0) + v if isinstance(v, (int, float)) else v
        rows = []
        for key, m in acc.items():
            dims = {"ad_id": key[0]}
            if daily:
                dims["stat_time_day"] = f"{key[1]} 00:00:00"
            rows.append({"dimensions": dims, "metrics": {
                k: str(m.get(k, "-")) for k in q["metrics"]}})
        return self.paged(rows, q, 1000)

    def lookup(self, table: dict, ids: list, q: dict, limit: int) -> httpx.Response:
        if len(ids) > limit:
            return self.error(40002, f"at most {limit} ids")
        return self.paged([table[i] for i in ids if i in table], q, 1000)

    def ad_get(self, q: dict) -> httpx.Response:
        return self.lookup(self.ads, q["filtering"]["ad_ids"], q, 100)

    def adgroup_get(self, q: dict) -> httpx.Response:
        return self.lookup(self.groups, q["filtering"]["adgroup_ids"], q, 100)

    def dmp_custom_audience_list(self, q: dict) -> httpx.Response:
        return self.lookup(self.audiences, q["custom_audience_ids"], q, 100)

    def tool_targeting_info(self, q: dict) -> httpx.Response:
        return self.ok({"targeting_tag_list": [
            {"geo": {"geo_id": i, "geo_type": self.geo[i]}}
            for i in q["targeting_ids"] if i in self.geo]})

    def advertiser_info(self, q: dict) -> httpx.Response:
        return self.ok({"list": [{"advertiser_id": i, "name": "Acme TikTok",
                                  "currency": self.currency,
                                  "timezone": "America/New_York"}
                                 for i in q["advertiser_ids"]]})

    def file_video_ad_info(self, q: dict) -> httpx.Response:
        if len(q["video_ids"]) > 60:
            return self.error(40002, "at most 60 ids")
        return self.ok({"list": [
            {"video_id": v, "video_cover_url": f"https://cdn.test/{v}.webp",
             "preview_url": f"https://cdn.test/{'gone/' if v == 'v_gone' else ''}{v}.mp4"}
            for v in q["video_ids"]]})

    def file_image_ad_info(self, q: dict) -> httpx.Response:
        return self.ok({"list": [{"image_id": i, "image_url": f"https://cdn.test/{i}.webp"}
                                 for i in q["image_ids"]]})

    def identity_video_info(self, q: dict) -> httpx.Response:
        if len(q["item_ids"]) > 20:
            return self.error(40002, "at most 20 ids")
        if any(i not in self.posts for i in q["item_ids"]):
            return self.error(40002, "item_ids: post not authorized")
        return self.ok({"video_details": [self.posts[i] for i in q["item_ids"]]})


def install(fake: FakeTikTok) -> None:
    client = functools.partial(REAL_CLIENT, transport=httpx.MockTransport(fake.handle))
    httpx.Client = client   # type: ignore[assignment, misc]


REAL_CLIENT = httpx.Client
WAITS: list[float] = []
tt._sleep = WAITS.append


def sample() -> FakeTikTok:
    """One ad of each shape, over six weeks."""
    f = FakeTikTok()
    name = {"campaign_id": "c1", "campaign_name": "Prospecting"}

    def day(ad: str, d: str, group: str, **m) -> None:
        f.days[(ad, d)] = {**name, "adgroup_id": group, "adgroup_name": f"Group {group}",
                           "ad_name": f"Ad {ad}", "ad_text": "-", **m}

    # Purchases on all three surfaces, spread over two weekly buckets.
    day("101", "2026-06-01", "g1", spend=100, impressions=10000, clicks=80, engagements=300,
        video_play_actions=9000, video_watched_2s=4000, video_watched_6s=1500,
        video_views_p100=200, complete_payment=4, total_complete_payment_rate=400.0,
        total_purchase=1, total_purchase_value=50.0, onsite_shopping=2,
        total_onsite_shopping_value=60.0, web_event_add_to_cart=9, onsite_on_web_cart=3,
        form=5, onsite_form=2, on_web_order=4, total_on_web_order_value=390.0, conversion=4)
    day("101", "2026-06-08", "g1", spend=50, impressions=5000, clicks=20, engagements=100,
        video_watched_2s=1000, video_play_actions=4500, conversion=1)
    # Spark video, Spark carousel, stills, catalog, unresolvable, zero row.
    day("102", "2026-06-02", "g2", spend=40, impressions=4000, clicks=10, engagements=90)
    day("103", "2026-06-02", "g3", spend=30, impressions=3000, clicks=9, engagements=60)
    day("104", "2026-07-10", "g4", spend=20, impressions=2000, clicks=8, engagements=50)
    day("105", "2026-06-02", "g5", spend=60, impressions=6000, clicks=7, engagements=40)
    day("106", "2026-06-02", "g9", spend=10, impressions=1000, clicks=6, engagements=30)
    day("107", "2026-06-02", "g1", spend=0, impressions=0, clicks=0, engagements=0)
    day("108", "2026-06-02", "g6", spend=5, impressions=500, clicks=1, engagements=3)

    f.ads = {
        "101": {"ad_id": "101", "ad_format": "SINGLE_VIDEO", "video_id": "v1",
                "image_ids": ["cover1"], "ad_text": "Buy it", "call_to_action": "SHOP_NOW",
                "landing_page_url": "https://acme.test/", "display_name": "Acme",
                "identity_type": "CUSTOMIZED_USER", "create_time": "2026-05-30 12:00:00"},
        "102": {"ad_id": "102", "ad_format": "SINGLE_VIDEO", "video_id": None,
                "tiktok_item_id": "p1", "identity_type": "BC_AUTH_TT", "identity_id": "i1",
                "identity_authorized_bc_id": "bc1", "call_to_action_id": "77"},
        "103": {"ad_id": "103", "ad_format": "CAROUSEL_ADS", "tiktok_item_id": "p2",
                "identity_type": "TT_USER", "identity_id": "i2"},
        "104": {"ad_id": "104", "ad_format": "CAROUSEL_ADS", "image_ids": ["im1", "im2"],
                "ad_texts": ["Two looks"], "identity_type": "CUSTOMIZED_USER"},
        "105": {"ad_id": "105", "ad_format": "CATALOG_CAROUSEL", "catalog_id": "cat"},
        "108": {"ad_id": "108", "ad_format": "SINGLE_VIDEO", "video_id": "v_gone"},
    }
    f.groups = {
        "g1": {"adgroup_id": "g1", "adgroup_name": "Purchase - Broad", "location_ids": ["US"],
               "gender": "GENDER_UNLIMITED", "optimization_goal": "CONVERT",
               "optimization_event": "ON_WEB_ORDER",
               "age_groups": ["AGE_18_24", "AGE_25_34", "AGE_35_44", "AGE_45_54 ",
                              "AGE_55_100"]},
        "g2": {"adgroup_id": "g2", "adgroup_name": "Visitors", "audience_ids": ["a1"],
               "gender": "GENDER_FEMALE", "age_groups": ["AGE_18_24", "AGE_45_54"],
               "location_ids": ["US", "CA-STATE"]},
        "g3": {"adgroup_id": "g3", "adgroup_name": "LAL", "audience_ids": ["a2"],
               "gender": "GENDER_MALE", "location_ids": ["DMA1"]},
        "g4": {"adgroup_id": "g4", "adgroup_name": "Runners",
               "interest_category_ids": ["15"], "location_ids": ["??"]},
        "g5": {"adgroup_id": "g5", "adgroup_name": "Catalog",
               "shopping_ads_retargeting_type": "LAB1", "zipcode_ids": ["z"]},
        "g6": {"adgroup_id": "g6", "adgroup_name": "Partner list", "audience_ids": ["a3"]},
    }
    f.audiences = {
        "a1": {"audience_id": "a1", "name": "Site 30d", "audience_type": "Website Audience"},
        "a2": {"audience_id": "a2", "name": "LAL 5M", "audience_type": "Lookalike Audience"},
        "a3": {"audience_id": "a3", "name": "Data co", "audience_type": "Partner"},
    }
    f.geo = {"US": "COUNTRY", "CA-STATE": "PROVINCE", "DMA1": "DMA"}
    f.posts = {
        "p1": {"item_id": "p1", "text": "Creator caption",
               "video_info": {"poster_url": "https://cdn.test/p1.webp",
                              "preview_url": "https://cdn.test/p1.mp4"}},
        "p2": {"item_id": "p2", "text": "Slides", "carousel_info": {"image_info": [
            {"image_url": "https://cdn.test/s1.webp"}, {"image_url": "https://cdn.test/s2.webp"}]}},
    }
    return f


def ingest(**kw) -> dict:
    with storage.connect() as conn:
        return ingest_account(conn, **{
            "account_id": ACCOUNT, "account_name": None, "competitor_id": "acme",
            "data_dir": Path(TMP.name), "since": "2026-06-01", "until": "2026-07-12", **kw})


def one(sql: str, *params) -> dict:
    with storage.connect() as conn:
        row = conn.execute(sql, params).fetchone()
    return dict(row) if row else {}


def files(ad: str) -> list[str]:
    return sorted(p.name for p in Path(TMP.name).glob(f"creative_owned/acme/{ad}/*"))


def note(res: dict, text: str) -> bool:
    return any(text in w for w in res["warnings"])


print("full ingest")
fake = sample()
install(fake)
res = ingest()
check("zero-delivery ad left out", res["ads"], 7)
check("account name from TikTok", res["account_name"], "Acme TikTok")
check("summary has the keys the CLI prints", {
    "audience_stages", "account_id", "account_name", "competitor_id", "ads", "assets",
    "videos", "videos_gated", "previews", "preview_attempted", "coverage"} - set(res), set())
check("spend by class", {k: v["spend"] for k, v in res["coverage"]["by_class"].items()},
      {"analyzable": 245.0, "dpa": 60.0, "no_asset": 10.0})
check("unresolved ad disclosed", note(res, "1 ad(s) with $10"), True)

print("metric mapping")
p = one("SELECT * FROM ad_performance WHERE platform_ad_id='101'")
check("clicks = all clicks", p["clicks"], 400.0)
check("link clicks = destination clicks", p["link_clicks"], 100.0)
check("hook = 2-second views", p["video_3s"], 5000.0)
check("hold = 6-second views", p["thruplays"], 1500.0)
check("purchases sum web, app and Shop", p["purchases"], 7.0)
check("revenue sums the same three", p["revenue"], 510.0)
check("roas", round(p["roas"], 4), 3.4)
check("add to cart sums surfaces", p["add_to_cart"], 12.0)
check("ctr from all clicks", round(p["ctr"], 4), 2.6667)
check("no attribution windows", p["attribution_json"], None)
check("no rankings", p["quality_ranking"], None)
check("window is the requested one", (p["date_start"], p["date_stop"]),
      ("2026-06-01", "2026-07-12"))
check("value rebuilt when the total is withheld", tt._purchases(
    {"complete_payment": "3", "total_complete_payment_rate": "-",
     "value_per_complete_payment": "20.5"}), (3.0, 61.5))
check("destination clicks stand in for withheld engagements",
      tt._clicks_all({"engagements": "-", "clicks": "12"}), 12.0)

print("ads and creative")
o = {r: one("SELECT * FROM owned_ads WHERE platform_ad_id=?", r)
     for r in ("101", "102", "103", "104", "105", "106", "108")}
check("platform stored", {v["platform"] for v in o.values()}, {"tiktok"})
check("classes", [o[k]["creative_class"] for k in ("101", "102", "103", "104", "105", "106")],
      ["analyzable"] * 4 + ["dpa", "no_asset"])
check("formats", [o[k]["object_type"] for k in ("101", "102", "103", "104", "105")],
      ["SINGLE_VIDEO", "SPARK_VIDEO", "SPARK_CAROUSEL", "CAROUSEL_ADS", "CATALOG_CAROUSEL"])
check("names survive an unresolved ad", o["106"]["ad_name"], "Ad 106")
check("dynamic CTA", o["102"]["cta_type"], "DYNAMIC_CTA")
check("Spark copy comes from the post", o["102"]["body"], "Creator caption")
check("copy from ad_texts", o["104"]["body"], "Two looks")
check("source tag", {r["source"] for r in [one(
    "SELECT source FROM ads WHERE ad_archive_id=?", k) for k in o]}, {"tiktok_owned"})
check("video files", files("101"), ["video_0.mp4", "video_thumb_0.jpg"])
check("Spark video files", files("102"), ["video_0.mp4", "video_thumb_0.jpg"])
check("Spark carousel files", files("103"), ["image_0.jpg", "image_1.jpg"])
check("carousel files", files("104"), ["image_0.jpg", "image_1.jpg"])
check("catalog ad has no files", files("105"), [])
check("expired video keeps its cover", files("108"), ["video_thumb_0.jpg"])
check("and is counted", (res["videos"], res["videos_gated"]), (2, 1))
check("WebP re-encoded to match .jpg", (Path(TMP.name) /
      "creative_owned/acme/101/video_thumb_0.jpg").read_bytes()[:3], b"\xff\xd8\xff")

print("audience")
check("stages", [o[k]["audience_stage"] for k in ("101", "102", "103", "104", "105", "108")],
      ["prospecting_broad", "retargeting", "lookalike", "interest", "retargeting",
       "custom_audience_other"])
check("genders", [o[k]["audience_gender"] for k in ("101", "102", "103")],
      ["all", "women", "men"])
check("all adult ages read as Meta writes them", o["101"]["audience_age"], "18-65")
check("a gap in ages is kept", o["102"]["audience_age"], "18-24, 45-54")
check("geo", [o[k]["audience_geo"] for k in ("101", "102", "103", "104", "105", "108")],
      ["national", "regional", "dma", "unspecified", "regional", "unspecified"])
check("unknown ad group left blank", o["106"]["audience_stage"], None)

print("conversion events")
with storage.connect() as conn:
    blobs = [dict(r) for r in conn.execute(
        "SELECT platform_ad_id, extra_json FROM ad_performance")]
meta_rows = [{"platform_ad_id": i, "extra_json": json.dumps({"actions": [
    {"action_type": "omni_lead", "value": "3"},
    {"action_type": "offsite_conversion.fb_pixel_lead", "value": "3"},
    {"action_type": "lead", "value": "3"}]})} for i in ("m1", "m2")]
cat = {e.key: e for e in build_catalog(blobs + meta_rows, min_ads=1)}
check("leads add across platforms", (cat["lead"].total, cat["lead"].ads), (13.0, 3))
check("goal results are their own event", cat["ad_group_goal"].total, 5.0)
check("orders keep their value", cat["place_order"].value, 390.0)
n, v = per_ad_counts(blobs + meta_rows, list(cat.values()))
check("per-ad counts from both shapes", (n["101"]["lead"], n["m1"]["lead"]), (7.0, 3.0))
check("per-ad value", v["101"]["purchase"], 510.0)

print("refresh")
fake.calls.clear()
again = ingest()
check("same ads, nothing downloaded twice", (again["ads"], again["assets"]), (7, 0))
check("only the missing video is looked up again",
      [q["video_ids"] for p_, q in fake.calls if p_ == "file/video/ad/info/"], [["v_gone"]])
check("one row per ad and window", one("SELECT COUNT(*) n FROM ad_performance")["n"], 7)
check("one creative row per file", one("SELECT COUNT(*) n FROM creatives")["n"], 9)

print("series")
fake.calls.clear()
chunks = list(owned_platforms.TIKTOK.series(
    ACCOUNT, since="2026-06-01", until="2026-07-12", increment=1))
check("daily split at 30 days", [(c.since, c.until) for c in chunks],
      [("2026-06-01", "2026-06-30"), ("2026-07-01", "2026-07-12")])
check("daily rows", sum(len(c.rows) for c in chunks), 8)
weekly = [r for c in owned_platforms.TIKTOK.series(
    ACCOUNT, since="2026-06-02", until="2026-07-12", increment=7) for r in c.rows]
check("weeks count from --since, as Meta's do",
      sorted({r["date_start"] for r in weekly}), ["2026-06-02", "2026-07-07"])
check("whole-week chunks for weekly pulls", [
    (c.since, c.until) for c in owned_platforms.TIKTOK.series(
        ACCOUNT, since="2026-06-01", until="2026-07-12", increment=7, chunk_days=10)][:2],
    [("2026-06-01", "2026-06-07"), ("2026-06-08", "2026-06-14")])
check("weekly spend equals the summary",
      sum(r["spend"] for c in owned_platforms.TIKTOK.series(
          ACCOUNT, since="2026-06-01", until="2026-07-12", increment=7) for r in c.rows),
      res["coverage"]["total_spend"])

print("paging and limits")
fake.page_size = 3
check("all pages read", len(tt.fetch_insights(
    ACCOUNT, since="2026-06-01", until="2026-07-12", client=httpx.Client()).rows), 8)
fake.page_size = 1000
check("ids split into batches", [len(c) for c in tt._chunks(range(1, 251), 100)], [100, 100, 50])
fake.headers = {"X-Tt-Ads-Throttle": "over limit"}
check("truncated report disclosed", note(ingest(), "over its ad-count cap"), True)
fake.headers = {}
try:
    tt.fetch_insights(ACCOUNT, since="2025-01-01", until="2026-07-12", client=httpx.Client())
    check("over-long window refused", False, True)
except tt.TikTokAccountError as exc:
    check("over-long window refused", "365 days" in str(exc), True)

print("refused metrics")
fake.bad_metrics = {"form", "total_purchase"}
r = ingest()
check("named metrics dropped alone", note(r, "total_purchase, form"), True)
check("the rest still counted", one(
    "SELECT purchases FROM ad_performance WHERE platform_ad_id='101'")["purchases"], 6.0)
fake.bad_metrics, fake.name_bad_metrics = {"app_install"}, False
check("unnamed refusal drops the optional tier", note(ingest(), "app_install"), True)
fake.bad_metrics = {"spend"}
try:
    ingest()
    check("a refusal that is not about metrics stands", False, True)
except tt.TikTokAccountError as exc:
    check("a refusal that is not about metrics stands", exc.code, 40002)
fake.bad_metrics, fake.name_bad_metrics = set(), True
check("a list of allowed metrics is not a list of refused ones",
      tt._refused(["a1", "b1", "c1"], "metrics must be one of a1, b1"), ["c1"])

print("errors")
WAITS.clear()
fake.flaky = [(40100, "Too many requests"), httpx.Response(502), (50000, "System error")]
check("rate limits and server errors retried", ingest()["ads"], 7)
check("with growing waits", WAITS, [2, 4, 8])
fake.flaky = [(40100, "Too many requests")] * 9
try:
    ingest()
    check("gives up eventually", False, True)
except tt.TikTokAccountError as exc:
    check("gives up eventually", "gave up after 5" in str(exc), True)
fake.flaky = []
fake.refuse = {"adgroup/get/": (40001, "No permission"), "advertiser/info/": (40001, "No"),
               "identity/video/info/": (40001, "No permission")}
r = ingest()
check("missing optional permissions reported, not fatal",
      (r["ads"], note(r, "audience facets left blank")), (7, True))
check("earlier facets kept", one(
    "SELECT audience_stage s FROM owned_ads WHERE platform_ad_id='102'")["s"], "retargeting")
fake.refuse = {"ad/get/": (40001, "No permission")}
try:
    ingest(competitor_id="other")
    check("no ad access is fatal", False, True)
except tt.TikTokAccountError as exc:
    check("no ad access is fatal", exc.is_permission, True)
check("and writes nothing", one(
    "SELECT COUNT(*) n FROM owned_ads WHERE competitor_id='other'")["n"], 0)
fake.refuse = {}
os.environ["TIKTOK_ACCESS_TOKEN"] = "wrong-token"
try:
    ingest()
    check("token never appears in an error", False, True)
except tt.TikTokAccountError as exc:
    check("token never appears in an error", "wrong-token" in str(exc), False)
os.environ["TIKTOK_ACCESS_TOKEN"] = "check-token"

print("edge cases")
empty = FakeTikTok()
install(empty)
r = ingest()
check("account with no delivery", (r["ads"], r["coverage"]["total_spend"], r["warnings"]),
      (0, 0.0, []))
install(fake)
fake.currency = "GBP"
check("non-USD account flagged", note(ingest(), "bills in GBP"), True)
fake.currency = "USD"
fake.posts.pop("p2")
fake.ads["103"]["identity_id"], fake.ads["103"]["identity_type"] = "i1", "BC_AUTH_TT"
fake.ads["103"]["identity_authorized_bc_id"], fake.ads["103"]["ad_format"] = "bc1", "SINGLE_VIDEO"
found, warned = tt.fetch_posts(ACCOUNT, [fake.ads["102"], fake.ads["103"]],
                               client=httpx.Client())
check("one lapsed post costs only itself", (list(found), warned.startswith("1 Spark Ad post")),
      (["p1"], True))
with storage.connect() as conn:
    conn.execute("UPDATE owned_ads SET platform='meta' WHERE platform_ad_id='101'")
r = ingest()
check("id already used by another platform is skipped",
      (r["ads"], note(r, "101 (an owned meta ad")), (6, True))
check("sign-in exchange", tt.exchange_auth_code("code", client=httpx.Client()),
      ("new-token", [ACCOUNT]))

print("report")
Q2, Q3, LATE = (("2026-04-01", "2026-06-30"), ("2026-07-01", "2026-09-30"),
                ("2026-07-08", "2026-10-07"))


def report(windows: dict[str, list[tuple[str, str]]], brands: list[str] | None = None,
           weeks: dict[str, list[str]] | None = None) -> dict:
    """Build a dashboard from one ad per platform and read back what it shipped.

    `windows` and `weeks` are keyed "platform" or "platform:brand".
    """
    path = Path(TMP.name) / "report.db"
    path.unlink(missing_ok=True)
    with storage.connect(path) as conn:
        for n, (key, spans) in enumerate(windows.items()):
            platform, _, brand = key.partition(":")
            brand, ad = brand or "acme", f"{platform}-{n}"
            who = {"competitor_id": brand, "account_id": "1"}
            conn.execute("INSERT OR IGNORE INTO competitors(id, name) VALUES (?, ?)",
                         (brand, brand))
            storage.upsert_owned_ad(conn, platform_ad_id=ad, account_name=key, ad_db_id=None,
                                    meta={"ad_name": key}, platform=platform, **who)
            for since, until in spans:
                storage.upsert_ad_performance(conn, **who, row={
                    "platform_ad_id": ad, "date_start": since, "date_stop": until,
                    "impressions": 5000, "spend": 100.0, "clicks": 50, "video_3s": 900,
                    "video_plays": 4000,
                    "quality_ranking": "AVERAGE" if platform == "meta" else None})
            for start in (weeks or {}).get(key, []):
                storage.upsert_ad_series(conn, **who, row={
                    "platform_ad_id": ad, "date_start": start, "impressions": 10, "spend": 1})
        res = build_performance_dashboard(conn, out_dir=Path(TMP.name) / "report",
                                          competitor_ids=brands)
    page = Path(res["path"]).read_text()
    for var in ("ADS", "PADS", "FILTERS", "PLATS", "BUCKETS", "META_SPECS"):
        start = page.index(f"var {var}=") + len(f"var {var}=")
        res[var] = json.JSONDecoder().raw_decode(page[start:])[0]
    res["page"], res["shown"] = page, sorted(a.get("pl", "-") for a in res["ADS"])
    return res


r = report({"meta": [Q2, Q3]})
check("Meta alone has no platform controls",
      (r["shown"], r["PLATS"], [f for f in r["FILTERS"] if f[0] == "pl"], r["notes"],
       'id="platNote"' in r["page"]), (["-"], {}, [], [], False))
r = report({"meta": [Q2, Q3], "tiktok": [Q3]})
check("both platforms in one report", (r["shown"], r["FILTERS"][0], r["META_SPECS"][0][0]),
      (["Meta", "TikTok"], ["pl", "Platform"], "pl"))
check("hook length ships per platform",
      {k: v["hs"] for k, v in r["PLATS"].items()}, {"Meta": 3, "TikTok": 2})
check("prior period names its platform", [a["pl"] for a in r["PADS"]], ["Meta"])
check("TikTok ads carry no Meta rating",
      {a["pl"]: bool(a.get("R")) for a in r["ADS"]}, {"Meta": True, "TikTok": False})
r = report({"meta": [Q3, LATE], "tiktok": [Q3]})
check("the latest window both have wins", (r["shown"], Q3[1] in r["page"]),
      (["Meta", "TikTok"], True))
check("and newer data left out is disclosed",
      [n.startswith("Meta has data up to 2026-10-07") for n in r["notes"]], [True])
r = report({"meta": [LATE], "tiktok": [Q3]})
check("no shared window drops a platform and says so",
      (r["shown"], [f"--since {LATE[0]} --until {LATE[1]}" in n for n in r["notes"]]),
      (["-"], [True]))
r = report({"meta": [LATE], "tiktok:other": [Q3]}, brands=["acme"])
check("another brand's TikTok account changes nothing",
      (r["shown"], r["PLATS"], r["notes"]), (["-"], {}, []))
r = report({"tiktok": [Q3]})
check("TikTok alone", (r["shown"], "owned TikTok accounts" in r["page"],
                       'id="rankSec" hidden' in r["page"]), (["TikTok"], True, True))
tue, wed = ["2026-07-07", "2026-07-14"], ["2026-07-01", "2026-07-08", "2026-07-15"]
r = report({"meta": [Q3], "tiktok": [Q3]},
           weeks={"meta": ["2026-06-24", *tue, *wed], "tiktok": wed})
check("one weekly cycle, inside the window", (r["BUCKETS"], r["notes"]), (wed, []))
r = report({"meta": [Q3], "tiktok": [Q3]}, weeks={"meta": tue, "tiktok": wed})
check("clashing weekly cycles are disclosed",
      ["different days for Meta and TikTok" in n for n in r["notes"]], [True])

print("older databases")
old = sqlite3.connect(":memory:")
old.row_factory = sqlite3.Row
old.execute("CREATE TABLE owned_ads (platform_ad_id TEXT PRIMARY KEY)")
old.execute("INSERT INTO owned_ads VALUES ('1')")
storage._migrate_owned_platform_column(old)
storage._migrate_owned_platform_column(old)
check("existing ads become Meta ads",
      old.execute("SELECT platform FROM owned_ads").fetchone()["platform"], "meta")

TMP.cleanup()
if FAILS:
    print(f"\n{len(FAILS)} check(s) failed: " + ", ".join(FAILS))
    sys.exit(1)
print("\nall TikTok account checks passed")
