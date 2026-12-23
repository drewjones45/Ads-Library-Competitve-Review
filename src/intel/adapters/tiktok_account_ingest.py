"""Orchestration for owned TikTok ad-account ingest.

Same job and same return contract as `meta_account_ingest.py`: metrics, creative
metadata, audience facets and downloaded assets for one account over one window.
Ads are mirrored into the shared `ads` + `creatives` tables under
`source='tiktok_owned'`, which every competitor report excludes.

What is allowed to fail
-----------------------
TikTok grants reporting, ad management, audience, creative and identity access as
separate permissions, and an app often holds only some of them. Metrics and ad
nodes are required, so without them nothing is written. Everything else costs one
facet or one thumbnail: it is reported in `warnings` and the ingest carries on.
"""
from __future__ import annotations

import logging
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable, TypeVar

import httpx

from . import tiktok_account as tt
from .meta_account import download_asset, spend_coverage
from .. import storage


log = logging.getLogger("intel.tiktok_account_ingest")

PLATFORM = "tiktok"
SOURCE = "tiktok_owned"

# Ads per asset batch. Asset links expire an hour after they are issued, so they
# are requested a batch at a time, right before the downloads, and not all at once
# up front, where a large account's later links would be dead on arrival.
ASSET_BATCH = 100

T = TypeVar("T")


def _as_jpeg(path: Path) -> bool:
    """Re-encode an image as JPEG if it is not one already.

    TikTok's CDN serves WebP under any name. The vision step declares an image's
    type from its extension, and the API rejects bytes that do not match.
    """
    if path.read_bytes()[:3] == b"\xff\xd8\xff":
        return True
    try:
        from PIL import Image
        with Image.open(path) as im:
            im.convert("RGB").save(path, "JPEG", quality=92)
        return True
    except (OSError, ValueError) as exc:
        log.debug("unreadable image %s: %s", path.name, exc)
        path.unlink(missing_ok=True)
        return False


def ingest_account(
    conn,
    *,
    account_id: str,
    account_name: str | None,
    competitor_id: str,
    data_dir: Path,
    since: str | None = None,
    until: str | None = None,
    render_previews: bool = True,
    max_previews: int = 0,
    fetch_videos: bool = True,
) -> dict[str, Any]:
    """Ingest one advertiser account. Returns a summary dict.

    `render_previews` and `max_previews` are accepted so the CLI can call every
    platform the same way. TikTok hands over the video file itself, so there is
    nothing to gain from screenshotting a preview and none is rendered.
    """
    del render_previews, max_previews
    until = until or date.today().isoformat()
    since = since or (date.fromisoformat(until) - timedelta(days=89)).isoformat()
    warnings: list[str] = []

    def optional(what: str, fn: Callable[[], T], default: T) -> T:
        try:
            return fn()
        except tt.TikTokAccountError as exc:
            warnings.append(f"{what}: {exc}")
            return default

    with httpx.Client(timeout=120) as api, \
            httpx.Client(timeout=120, follow_redirects=True) as cdn:
        report = tt.fetch_insights(account_id, since=since, until=until, client=api)
        warnings += report.warnings
        perf = [p for p in (tt.normalize_insight(r, since=since, until=until)
                            for r in report.rows) if p and p["platform_ad_id"]]
        perf.sort(key=lambda r: r["spend"], reverse=True)

        info = optional("account name and currency unknown",
                        lambda: tt.fetch_accounts([account_id], client=api), {}
                        ).get(str(account_id), {})
        account_name = account_name or info.get("name")
        currency = info.get("currency") or next(
            (p["currency"] for p in perf if p.get("currency")), None)
        if perf and currency and currency != "USD":
            warnings.append(
                f"this account bills in {currency}. The dashboard prints every amount with a "
                f"$ and converts nothing, so do not combine it with USD accounts.")

        ads = tt.fetch_ads(account_id, [p["platform_ad_id"] for p in perf], client=api)
        groups = optional(
            "audience facets left blank",
            lambda: tt.fetch_adgroups(account_id, [p["adset_id"] for p in perf], client=api), {})
        audiences = optional(
            "custom audiences not readable, so funnel stage uses ad group settings alone",
            lambda: tt.fetch_audiences(
                account_id, [i for g in groups.values() for i in g.get("audience_ids") or []],
                client=api), {})
        geo = optional(
            "locations not readable, so geo scope is left unspecified",
            lambda: tt.fetch_geo_types(
                account_id, [i for g in groups.values() for i in g.get("location_ids") or []],
                client=api), {})
        audience_by_group = {
            gid: tt.classify_audience(g, audiences, geo) for gid, g in groups.items()}

        written: list[tuple[dict[str, Any], int]] = []   # (ad node, ads.id)
        summary_rows: list[dict[str, Any]] = []
        clashes: list[str] = []
        for row in perf:
            pid = row["platform_ad_id"]
            holder = storage.owned_id_conflict(conn, pid, PLATFORM)
            if holder:
                clashes.append(f"{pid} ({holder}, ${row['spend']:,.0f} here)")
                continue
            ad = ads.get(pid) or {}
            copy = tt.creative_copy(ad)
            cls = tt.classify_creative(ad)
            body = copy["body"] or row["ad_text"]
            ad_db_id, _ = storage.upsert_ad(conn, competitor_id, {
                "ad_archive_id": pid,
                "page_id": ad.get("identity_id"),
                "page_name": ad.get("display_name") or account_name,
                "is_active_inferred": True,
                "start_date": row["date_start"],
                "end_date": None,
                "body_text": body,
                "cta_type": copy["cta_type"],
                "link_url": copy["link_url"],
                "source": SOURCE,
            }, source=SOURCE)
            storage.upsert_owned_ad(
                conn,
                platform_ad_id=pid, competitor_id=competitor_id,
                account_id=account_id, account_name=account_name,
                ad_db_id=ad_db_id, platform=PLATFORM,
                meta={
                    "ad_name": row["ad_name"] or ad.get("ad_name"),
                    "campaign_id": row["campaign_id"],
                    "campaign_name": row["campaign_name"],
                    "adset_id": row["adset_id"],
                    "adset_name": row["adset_name"],
                    "creative_id": (ad.get("video_id") or ad.get("tiktok_item_id")
                                    or next(iter(ad.get("image_ids") or []), None)),
                    "object_type": tt.creative_format(ad),
                    "creative_class": cls,
                    "title": copy["title"], "body": body,
                    "cta_type": copy["cta_type"], "link_url": copy["link_url"],
                    "product_set_id": ad.get("product_set_id") or ad.get("catalog_id"),
                    "created_time": ad.get("create_time"),
                    **audience_by_group.get(row["adset_id"] or "", {}),
                    "raw": {"ad": ad} if ad else None,
                },
            )
            storage.upsert_ad_performance(
                conn, competitor_id=competitor_id, account_id=account_id, row=row)
            summary_rows.append({"platform_ad_id": pid, "creative_class": cls,
                                 "spend": row["spend"], "impressions": row["impressions"]})
            if cls == "analyzable":
                written.append(({**ad, "ad_id": pid, "_body": body}, ad_db_id))
        # Metrics are complete at this point. Commit them so that a run stopped
        # during the downloads below keeps its numbers.
        conn.commit()

        unresolved = [r for r in summary_rows if r["platform_ad_id"] not in ads]
        if unresolved:
            warnings.append(
                f"{len(unresolved)} ad(s) with ${sum(r['spend'] for r in unresolved):,.0f} of "
                f"spend have metrics but no ad record from TikTok, so no creative.")
        if clashes:
            warnings.append(
                "skipped, because another platform already uses the same ad id: "
                + "; ".join(clashes[:5]) + (" ..." if len(clashes) > 5 else ""))

        assets = _Assets(conn, account_id, competitor_id, data_dir, api, cdn,
                         fetch_videos, optional, warnings)
        for i in range(0, len(written), ASSET_BATCH):
            assets.batch(written[i:i + ASSET_BATCH])

    stages: dict[str, int] = {}
    for a in audience_by_group.values():
        stages[a["audience_stage"]] = stages.get(a["audience_stage"], 0) + 1
    if assets.posts_failed:
        warnings.append(assets.posts_failed)
    return {
        "audience_stages": stages,
        "account_id": account_id, "account_name": account_name,
        "competitor_id": competitor_id,
        "ads": len(summary_rows), "assets": assets.saved,
        "videos": assets.videos, "videos_gated": assets.videos_missing,
        "previews": 0, "preview_attempted": 0,
        "coverage": spend_coverage(summary_rows),
        "warnings": list(dict.fromkeys(warnings)),
    }


class _Assets:
    """Downloads each ad's creative and registers it, a batch at a time."""

    def __init__(self, conn, account_id: str, competitor_id: str, data_dir: Path,
                 api: httpx.Client, cdn: httpx.Client, fetch_videos: bool,
                 optional: Callable, warnings: list[str]) -> None:
        self.conn, self.account_id, self.competitor_id = conn, account_id, competitor_id
        self.base = data_dir / "creative_owned" / competitor_id
        self.api, self.cdn, self.fetch_videos = api, cdn, fetch_videos
        self.optional, self.warnings = optional, warnings
        self.saved = self.videos = self.videos_missing = 0
        self.posts_failed: str | None = None

    def _dir(self, ad: dict[str, Any]) -> Path:
        return self.base / str(ad["ad_id"])

    def _have(self, ad: dict[str, Any], *names: str) -> bool:
        return all((self._dir(ad) / n).exists() for n in names)

    def _save(self, ad: dict[str, Any], db_id: int, kind: str, name: str,
              url: str | None) -> bool:
        dest = self._dir(ad) / name
        fresh = not dest.exists()
        if fresh:
            if not url or not download_asset(url, dest, client=self.cdn):
                return False
            if kind != "video" and not _as_jpeg(dest):
                return False
        storage.upsert_creative(self.conn, db_id, kind, str(dest),
                                competitor_id=self.competitor_id, source=SOURCE)
        if fresh:
            self.saved += 1
            self.videos += kind == "video"
        return True

    def _save_video(self, ad: dict[str, Any], db_id: int, cover: str | None,
                    url: str | None) -> None:
        self._save(ad, db_id, "video_thumb", "video_thumb_0.jpg", cover)
        if self.fetch_videos and not self._save(ad, db_id, "video", "video_0.mp4", url):
            self.videos_missing += 1

    def batch(self, items: list[tuple[dict[str, Any], int]]) -> None:
        want_video = ("video_thumb_0.jpg", "video_0.mp4")[:2 if self.fetch_videos else 1]
        uploads = [(a, d) for a, d in items if a.get("video_id")]
        posts = [(a, d) for a, d in items if not a.get("video_id") and tt.is_spark(a)]
        stills = [(a, d) for a, d in items if not a.get("video_id") and not tt.is_spark(a)]

        # Links are requested only for files not already on disk, which is what
        # keeps a refresh of a long-running account quick.
        videos = self.optional(
            "video files not readable",
            lambda: tt.fetch_videos(
                self.account_id,
                [a["video_id"] for a, _ in uploads if not self._have(a, *want_video)],
                client=self.api), {})
        # A video ad's `image_ids` is its cover, used when the library has none.
        image_ids = [i for a, _ in stills for n, i in enumerate(a.get("image_ids") or [])
                     if not self._have(a, f"image_{n}.jpg")]
        image_ids += [i for a, _ in uploads for i in (a.get("image_ids") or [])[:1]
                      if not self._have(a, "video_thumb_0.jpg")
                      and not (videos.get(str(a["video_id"])) or {}).get("video_cover_url")]
        images = self.optional(
            "images not readable",
            lambda: tt.fetch_images(self.account_id, image_ids, client=self.api), {})

        for ad, db_id in uploads:
            v = videos.get(str(ad["video_id"])) or {}
            cover = v.get("video_cover_url") or images.get(
                str(next(iter(ad.get("image_ids") or []), "")))
            self._save_video(ad, db_id, cover, v.get("preview_url"))
        for ad, db_id in stills:
            for n, i in enumerate(ad.get("image_ids") or []):
                self._save(ad, db_id, "image", f"image_{n}.jpg", images.get(str(i)))

        need = [a for a, _ in posts
                if not a["_body"] or not (self._have(a, *want_video)
                                          or self._have(a, "image_0.jpg"))]
        found, failed = tt.fetch_posts(self.account_id, need, client=self.api)
        self.posts_failed = self.posts_failed or failed
        for ad, db_id in posts:
            post = found.get(str(ad["tiktok_item_id"])) or {}
            if post.get("text") and not ad["_body"]:
                # A Spark Ad's copy is the post's caption, which lives on the post.
                self.conn.execute("UPDATE owned_ads SET body=? WHERE platform_ad_id=?",
                                  (post["text"], ad["ad_id"]))
                self.conn.execute("UPDATE ads SET body_text=? WHERE id=?",
                                  (post["text"], db_id))
            slides = (post.get("carousel_info") or {}).get("image_info") or []
            local = sorted(self._dir(ad).glob("image_*.jpg"))
            if slides or local or tt.creative_format(ad) != "SPARK_VIDEO":
                for n in range(max(len(slides), len(local))):
                    url = slides[n].get("image_url") if n < len(slides) else None
                    self._save(ad, db_id, "image", f"image_{n}.jpg", url)
            else:
                clip = post.get("video_info") or {}
                self._save_video(ad, db_id, clip.get("poster_url"),
                                 clip.get("preview_url") or clip.get("url"))
