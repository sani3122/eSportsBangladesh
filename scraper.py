#!/usr/bin/env python3
"""
YouTube Live Link Scraper -> M3U Playlist Generator

Extracts currently LIVE, upcoming, and recently completed livestreams from
configured YouTube channel `/streams` pages and generates/updates a standard
`.m3u` playlist with reliable Video ID deduplication.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import signal
import sys
import tempfile
import time
from typing import Any, Callable, Iterable, Optional
from urllib.parse import parse_qs, urlparse

import requests

import config

try:
    import yt_dlp  # type: ignore
except ImportError:  # pragma: no cover - handled gracefully at runtime
    yt_dlp = None


LOGGER = logging.getLogger("youtube_live_scraper")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/129.0.0.0 Safari/537.36"
)

STATUS_PRIORITY = {
    "LIVE": 0,
    "UPCOMING": 1,
    "COMPLETED": 2,
}


@dataclass
class StreamEntry:
    """Represents a single verified YouTube livestream entry."""

    video_id: str
    title: str
    url: str
    channel_name: str
    channel_id: str = ""
    live_status: str = "COMPLETED"  # LIVE | UPCOMING | COMPLETED
    thumbnail_url: str = ""
    start_time: str = ""  # ISO-8601 UTC string when available

    @property
    def watch_url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.video_id}"


def setup_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def normalize_channel_streams_url(channel_url: str) -> str:
    """Ensure a YouTube channel URL points to its `/streams` tab."""
    raw = channel_url.strip()
    if not raw:
        raise ValueError("Channel URL cannot be empty.")
    if not raw.startswith(("http://", "https://")):
        raw = f"https://www.youtube.com/{raw.lstrip('/')}"

    parsed = urlparse(raw)
    path = parsed.path.rstrip("/")
    if not path.endswith("/streams"):
        for suffix in ("/videos", "/shorts", "/playlists", "/community", "/about", "/featured"):
            if path.endswith(suffix):
                path = path[: -len(suffix)]
                break
        path = f"{path}/streams"

    return f"{parsed.scheme}://{parsed.netloc}{path}"


def extract_video_id_from_url(url: str) -> Optional[str]:
    """Extract a YouTube video ID from common YouTube URL formats."""
    if not url:
        return None
    parsed = urlparse(url.strip())
    host = parsed.netloc.lower()

    if "youtu.be" in host:
        vid = parsed.path.lstrip("/").split("/")[0]
        return vid if vid else None

    if "youtube.com" in host or "youtube-nocookie.com" in host:
        qs = parse_qs(parsed.query)
        if "v" in qs and qs["v"]:
            return qs["v"][0]
        for prefix in ("/live/", "/embed/", "/shorts/"):
            if parsed.path.startswith(prefix):
                vid = parsed.path[len(prefix) :].split("/")[0]
                return vid if vid else None
    return None


def unix_to_iso_utc(ts: Any) -> str:
    """Convert a Unix timestamp (seconds) to an ISO-8601 UTC string."""
    if ts is None:
        return ""
    try:
        dt = datetime.fromtimestamp(float(ts), tz=timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, TypeError, OSError):
        return ""


def sanitize_m3u_attr(value: str) -> str:
    """Sanitize a value for use inside double-quoted `#EXTINF` attributes."""
    cleaned = re.sub(r"[\r\n\t]+", " ", value or "").strip()
    return cleaned.replace('"', "'")


def sanitize_m3u_title(value: str) -> str:
    """Sanitize display title at the end of an `#EXTINF` line."""
    return re.sub(r"[\r\n]+", " ", value or "").strip() or "Untitled Livestream"


def retry_call(
    func: Callable[..., Any],
    *args: Any,
    max_retries: int = config.MAX_RETRIES,
    backoff: float = config.RETRY_BACKOFF_SECONDS,
    description: str = "operation",
    **kwargs: Any,
) -> Any:
    """Execute `func` with exponential backoff on transient failures."""
    last_exc: Optional[Exception] = None
    for attempt in range(1, max_retries + 1):
        try:
            return func(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt >= max_retries:
                break
            sleep_for = backoff * (2 ** (attempt - 1))
            LOGGER.warning(
                "%s failed (attempt %d/%d): %s. Retrying in %.1fs...",
                description,
                attempt,
                max_retries,
                exc,
                sleep_for,
            )
            time.sleep(sleep_for)
    assert last_exc is not None
    raise last_exc


def status_allowed(live_status: str) -> bool:
    """Check whether a stream status is enabled in config."""
    if live_status == "LIVE":
        return config.INCLUDE_LIVE
    if live_status == "UPCOMING":
        return config.INCLUDE_UPCOMING
    if live_status == "COMPLETED":
        return config.INCLUDE_COMPLETED
    return False


# ---------------------------------------------------------------------------
# Primary Extractor: yt-dlp (supports pagination, live_status, HLS fallback)
# ---------------------------------------------------------------------------

def _map_ytdlp_live_status(info: dict[str, Any]) -> Optional[str]:
    """
    Map yt-dlp metadata fields to normalized stream status.
    Returns None if the video is a normal upload (not a livestream).
    """
    raw_status = info.get("live_status")
    if raw_status == "is_live" or info.get("is_live") is True:
        return "LIVE"
    if raw_status == "is_upcoming":
        return "UPCOMING"
    if raw_status == "was_live" or info.get("was_live") is True:
        return "COMPLETED"
    if raw_status == "not_live":
        return None
    return None


def _pick_best_thumbnail(info: dict[str, Any], video_id: str) -> str:
    if info.get("thumbnail"):
        return str(info["thumbnail"])
    thumbnails = info.get("thumbnails") or []
    if isinstance(thumbnails, list) and thumbnails:
        best = thumbnails[-1]
        if isinstance(best, dict) and best.get("url"):
            return str(best["url"])
    return f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"


def _extract_hls_url(info: dict[str, Any]) -> Optional[str]:
    """Select an HLS (.m3u8) manifest URL from yt-dlp info if present."""
    manifest = info.get("manifest_url")
    if manifest and ".m3u8" in str(manifest):
        return str(manifest)
    for fmt in reversed(info.get("formats") or []):
        proto = str(fmt.get("protocol", ""))
        url = str(fmt.get("url", ""))
        if ("m3u8" in proto or ".m3u8" in url) and url:
            return url
    return None


def _enrich_video_with_ytdlp(video_id: str) -> Optional[dict[str, Any]]:
    """Fetch single-video metadata via yt-dlp without downloading media."""
    if yt_dlp is None:
        return None
    ydl_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "ignore_no_formats_error": True,
        "check_formats": False,
        "socket_timeout": config.REQUEST_TIMEOUT,
        "retries": config.MAX_RETRIES,
    }
    if config.COOKIES_FILE and Path(config.COOKIES_FILE).is_file():
        ydl_opts["cookiefile"] = config.COOKIES_FILE
    url = f"https://www.youtube.com/watch?v={video_id}"
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        return ydl.extract_info(url, download=False)


def extract_with_ytdlp(streams_url: str) -> list[StreamEntry]:
    """Scrape a channel's `/streams` tab using yt-dlp with continuation support."""
    if yt_dlp is None:
        raise RuntimeError("yt-dlp is not installed.")

    ydl_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "playlistend": config.MAX_STREAMS_PER_CHANNEL,
        "socket_timeout": config.REQUEST_TIMEOUT,
        "retries": config.MAX_RETRIES,
        "ignoreerrors": True,
    }
    if config.COOKIES_FILE and Path(config.COOKIES_FILE).is_file():
        ydl_opts["cookiefile"] = config.COOKIES_FILE

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        playlist_info = ydl.extract_info(streams_url, download=False)

    if not playlist_info:
        return []

    fallback_channel_name = (
        playlist_info.get("channel")
        or playlist_info.get("uploader")
        or playlist_info.get("title")
        or "YouTube Channel"
    )
    fallback_channel_id = str(playlist_info.get("channel_id") or "")

    raw_entries = playlist_info.get("entries") or []
    results: list[StreamEntry] = []

    for item in raw_entries:
        if not isinstance(item, dict):
            continue

        video_id = str(item.get("id") or "").strip()
        if not video_id:
            video_id = extract_video_id_from_url(str(item.get("url") or "")) or ""
        if not video_id:
            continue

        live_status = _map_ytdlp_live_status(item)
        if live_status is not None and not status_allowed(live_status):
            LOGGER.debug("Skipping disallowed video %s (status=%s)", video_id, live_status)
            continue

        enriched: Optional[dict[str, Any]] = None

        needs_enrichment = (
            config.ENRICH_VIDEO_METADATA
            and (
                live_status is None
                or (live_status == "LIVE" and config.OUTPUT_FORMAT == "hls")
                or not item.get("release_timestamp")
            )
        )

        if needs_enrichment:
            try:
                enriched = retry_call(
                    _enrich_video_with_ytdlp,
                    video_id,
                    description=f"yt-dlp metadata enrichment for {video_id}",
                )
            except Exception as exc:  # noqa: BLE001
                LOGGER.debug("Metadata enrichment failed for %s: %s", video_id, exc)

        if enriched:
            live_status = _map_ytdlp_live_status(enriched) or live_status

        if not live_status or not status_allowed(live_status):
            LOGGER.debug("Skipping non-matching video %s (status=%s)", video_id, live_status)
            continue

        merged = {**item, **(enriched or {})}
        title = str(merged.get("title") or "Untitled Livestream")
        channel_name = str(
            merged.get("channel")
            or merged.get("uploader")
            or fallback_channel_name
        )
        channel_id = str(merged.get("channel_id") or fallback_channel_id)
        thumbnail_url = _pick_best_thumbnail(merged, video_id)
        start_time = unix_to_iso_utc(
            merged.get("release_timestamp") or merged.get("timestamp")
        )

        stream_url = f"https://www.youtube.com/watch?v={video_id}"
        if config.OUTPUT_FORMAT == "hls" and live_status == "LIVE" and enriched:
            hls_url = _extract_hls_url(enriched)
            if hls_url:
                stream_url = hls_url

        results.append(
            StreamEntry(
                video_id=video_id,
                title=title,
                url=stream_url,
                channel_name=channel_name,
                channel_id=channel_id,
                live_status=live_status,
                thumbnail_url=thumbnail_url,
                start_time=start_time,
            )
        )

    return results


# ---------------------------------------------------------------------------
# Fallback Extractor: Public ytInitialData + Innertube Continuation API
# ---------------------------------------------------------------------------

def _extract_json_object_after(text: str, marker: str) -> Optional[dict[str, Any]]:
    """Extract a balanced JSON object immediately following `marker`."""
    idx = text.find(marker)
    if idx == -1:
        return None
    start = text.find("{", idx + len(marker))
    if start == -1:
        return None

    depth = 0
    in_string = False
    escape = False
    for pos in range(start, len(text)):
        ch = text[pos]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(text[start : pos + 1])
                    except json.JSONDecodeError:
                        return None
    return None


def _extract_ytcfg(html: str) -> dict[str, Any]:
    match = re.search(r"ytcfg\.set\(\s*(\{.*?\})\s*\)\s*;", html, re.DOTALL)
    if not match:
        return {}
    try:
        return json.loads(match.group(1))
    except json.JSONDecodeError:
        return {}


def _walk_dict(node: Any) -> Iterable[dict[str, Any]]:
    """Recursively yield all dict nodes inside a nested JSON structure."""
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk_dict(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk_dict(item)


def _text_from_runs(obj: Any) -> str:
    if not isinstance(obj, dict):
        return ""
    if "simpleText" in obj:
        return str(obj["simpleText"])
    runs = obj.get("runs")
    if isinstance(runs, list):
        return "".join(str(r.get("text", "")) for r in runs if isinstance(r, dict))
    return ""


def _classify_renderer_live_status(renderer: dict[str, Any]) -> Optional[str]:
    """
    Identify actual livestreams from a YouTube `videoRenderer` / `gridVideoRenderer`
    using overlay styles, badges, upcomingEventData, and publishedTimeText.
    """
    for overlay in renderer.get("thumbnailOverlays") or []:
        time_status = overlay.get("thumbnailOverlayTimeStatusRenderer")
        if isinstance(time_status, dict):
            style = str(time_status.get("style", "")).upper()
            label = _text_from_runs(time_status.get("text")).upper()
            if style == "LIVE" or label == "LIVE":
                return "LIVE"
            if style == "UPCOMING" or label == "UPCOMING":
                return "UPCOMING"

    if renderer.get("upcomingEventData"):
        return "UPCOMING"

    for badge in renderer.get("badges") or []:
        badge_renderer = badge.get("metadataBadgeRenderer") or {}
        label = str(badge_renderer.get("label", "")).upper()
        style = str(badge_renderer.get("style", "")).upper()
        if "LIVE" in label or "LIVE_NOW" in style:
            return "LIVE"

    published_text = _text_from_runs(renderer.get("publishedTimeText")).lower()
    if published_text.startswith("streamed"):
        return "COMPLETED"

    return None


def _parse_streams_payload(
    payload: dict[str, Any],
    fallback_channel_name: str,
    fallback_channel_id: str,
) -> tuple[list[StreamEntry], Optional[str]]:
    """Parse video renderers and next continuation token from ytInitialData or browse JSON."""
    entries: list[StreamEntry] = []
    continuation_token: Optional[str] = None

    for node in _walk_dict(payload):
        if "continuationItemRenderer" in node and continuation_token is None:
            cont = node["continuationItemRenderer"]
            endpoint = (
                cont.get("continuationEndpoint")
                or cont.get("button", {}).get("buttonRenderer", {}).get("command")
                or {}
            )
            token = endpoint.get("continuationCommand", {}).get("token")
            if token:
                continuation_token = str(token)

        renderer = node.get("videoRenderer") or node.get("gridVideoRenderer")
        if not isinstance(renderer, dict):
            continue

        video_id = str(renderer.get("videoId") or "").strip()
        if not video_id:
            continue

        live_status = _classify_renderer_live_status(renderer)
        if not live_status or not status_allowed(live_status):
            continue

        title = _text_from_runs(renderer.get("title")) or "Untitled Livestream"
        thumbs = renderer.get("thumbnail", {}).get("thumbnails") or []
        thumbnail_url = (
            str(thumbs[-1]["url"])
            if thumbs and isinstance(thumbs[-1], dict) and thumbs[-1].get("url")
            else f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
        )

        upcoming_data = renderer.get("upcomingEventData") or {}
        start_time = unix_to_iso_utc(upcoming_data.get("startTime"))

        entries.append(
            StreamEntry(
                video_id=video_id,
                title=title,
                url=f"https://www.youtube.com/watch?v={video_id}",
                channel_name=fallback_channel_name,
                channel_id=fallback_channel_id,
                live_status=live_status,
                thumbnail_url=thumbnail_url,
                start_time=start_time,
            )
        )

    return entries, continuation_token


def extract_with_innertube(streams_url: str) -> list[StreamEntry]:
    """
    Fallback scraper using public `/streams` HTML (`ytInitialData`) and
    YouTube Innertube `/youtubei/v1/browse` continuation pagination.
    """
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept-Language": "en-US,en;q=0.9",
        }
    )
    session.cookies.set("CONSENT", "YES+cb", domain=".youtube.com")

    resp = session.get(streams_url, timeout=config.REQUEST_TIMEOUT)
    resp.raise_for_status()
    html = resp.text

    initial_data = (
        _extract_json_object_after(html, "var ytInitialData =")
        or _extract_json_object_after(html, 'window["ytInitialData"] =')
    )
    if not initial_data:
        raise RuntimeError("Could not locate ytInitialData on channel /streams page.")

    meta = initial_data.get("metadata", {}).get("channelMetadataRenderer", {})
    channel_name = str(meta.get("title") or "YouTube Channel")
    channel_id = str(meta.get("externalId") or "")

    ytcfg = _extract_ytcfg(html)
    api_key = ytcfg.get("INNERTUBE_API_KEY")
    context = ytcfg.get("INNERTUBE_CONTEXT")

    collected: list[StreamEntry] = []
    seen_ids: set[str] = set()

    page_entries, token = _parse_streams_payload(initial_data, channel_name, channel_id)
    for entry in page_entries:
        if entry.video_id not in seen_ids:
            seen_ids.add(entry.video_id)
            collected.append(entry)

    pages_fetched = 1
    while (
        token
        and api_key
        and context
        and pages_fetched < config.MAX_PLAYLIST_PAGES
        and len(collected) < config.MAX_STREAMS_PER_CHANNEL
    ):
        browse_url = f"https://www.youtube.com/youtubei/v1/browse?key={api_key}"
        browse_resp = session.post(
            browse_url,
            json={"context": context, "continuation": token},
            timeout=config.REQUEST_TIMEOUT,
        )
        browse_resp.raise_for_status()
        payload = browse_resp.json()
        page_entries, next_token = _parse_streams_payload(
            payload, channel_name, channel_id
        )
        for entry in page_entries:
            if entry.video_id not in seen_ids:
                seen_ids.add(entry.video_id)
                collected.append(entry)
        token = next_token if next_token != token else None
        pages_fetched += 1

    return collected[: config.MAX_STREAMS_PER_CHANNEL]


def scrape_channel(channel_url: str) -> list[StreamEntry]:
    """Scrape a single channel's `/streams` page with primary + fallback extractors."""
    streams_url = normalize_channel_streams_url(channel_url)
    LOGGER.info("Scraping channel streams: %s", streams_url)

    if yt_dlp is not None:
        try:
            entries = retry_call(
                extract_with_ytdlp,
                streams_url,
                description=f"yt-dlp scrape for {streams_url}",
            )
            if entries:
                LOGGER.info("yt-dlp found %d livestream(s) from %s", len(entries), streams_url)
                return entries
            LOGGER.info(
                "yt-dlp flat extraction returned 0 verified streams for %s; trying Innertube /streams parser.",
                streams_url,
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning(
                "yt-dlp failed for %s (%s). Falling back to Innertube parser.",
                streams_url,
                exc,
            )

    entries = retry_call(
        extract_with_innertube,
        streams_url,
        description=f"Innertube scrape for {streams_url}",
    )
    LOGGER.info("Innertube found %d livestream(s) from %s", len(entries), streams_url)
    return entries


# ---------------------------------------------------------------------------
# M3U Playlist Parsing, Deduplication, and Atomic Writing
# ---------------------------------------------------------------------------

_ATTR_RE = re.compile(r'([a-zA-Z0-9_-]+)="([^"]*)"')


def parse_existing_m3u(path: Path) -> dict[str, StreamEntry]:
    """Load existing entries from an M3U playlist keyed by YouTube Video ID."""
    if not path.exists():
        return {}

    entries: dict[str, StreamEntry] = {}
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    pending_extinf: Optional[str] = None

    for raw_line in lines:
        line = raw_line.strip()
        if not line or line == "#EXTM3U":
            continue
        if line.startswith("#EXTINF:"):
            pending_extinf = line
            continue
        if line.startswith("#"):
            continue

        video_id = extract_video_id_from_url(line)
        attrs: dict[str, str] = {}
        title = "Untitled Livestream"

        if pending_extinf:
            header, _, comma_title = pending_extinf.partition(",")
            attrs = dict(_ATTR_RE.findall(header))
            if comma_title.strip():
                title = comma_title.strip()
            if not video_id and attrs.get("tvg-id"):
                video_id = attrs["tvg-id"].strip()

        pending_extinf = None
        if not video_id:
            continue

        entries[video_id] = StreamEntry(
            video_id=video_id,
            title=title,
            url=line,
            channel_name=attrs.get("tvg-name", "YouTube Channel"),
            live_status=attrs.get("x-status", "COMPLETED"),
            thumbnail_url=attrs.get("tvg-logo", ""),
            start_time=attrs.get("x-start-time", ""),
        )

    return entries


def merge_and_sort_entries(
    existing: dict[str, StreamEntry],
    scraped: list[StreamEntry],
    preserve_existing: bool,
) -> list[StreamEntry]:
    """
    Merge newly scraped entries with existing playlist entries using Video ID
    as the unique key. Updates metadata when an existing stream changes.
    """
    merged: dict[str, StreamEntry] = dict(existing) if preserve_existing else {}

    for entry in scraped:
        if entry.video_id in merged:
            prev = merged[entry.video_id]
            merged[entry.video_id] = StreamEntry(
                video_id=entry.video_id,
                title=entry.title or prev.title,
                url=entry.url or prev.url,
                channel_name=entry.channel_name or prev.channel_name,
                channel_id=entry.channel_id or prev.channel_id,
                live_status=entry.live_status or prev.live_status,
                thumbnail_url=entry.thumbnail_url or prev.thumbnail_url,
                start_time=entry.start_time or prev.start_time,
            )
        else:
            merged[entry.video_id] = entry

    def _sort_key(entry: StreamEntry) -> tuple[int, float]:
        prio = STATUS_PRIORITY.get(entry.live_status, 99)
        ts = 0.0
        if entry.start_time:
            try:
                ts = datetime.fromisoformat(
                    entry.start_time.replace("Z", "+00:00")
                ).timestamp()
            except ValueError:
                ts = 0.0
        return (prio, -ts)

    return sorted(merged.values(), key=_sort_key)


def format_m3u_content(entries: list[StreamEntry], group_title: str) -> str:
    """Render a list of StreamEntry objects into a valid M3U playlist string."""
    lines = ["#EXTM3U", ""]
    safe_group = sanitize_m3u_attr(group_title)

    for entry in entries:
        attrs = [
            f'tvg-id="{sanitize_m3u_attr(entry.video_id)}"',
            f'tvg-name="{sanitize_m3u_attr(entry.channel_name)}"',
        ]
        if entry.thumbnail_url:
            attrs.append(f'tvg-logo="{sanitize_m3u_attr(entry.thumbnail_url)}"')
        attrs.append(f'group-title="{safe_group}"')
        if entry.live_status:
            attrs.append(f'x-status="{sanitize_m3u_attr(entry.live_status)}"')
        if entry.start_time:
            attrs.append(f'x-start-time="{sanitize_m3u_attr(entry.start_time)}"')

        display_title = sanitize_m3u_title(entry.title)
        lines.append(f"#EXTINF:-1 {' '.join(attrs)},{display_title}")
        lines.append(entry.url)
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def write_m3u_atomic(content: str, output_path: Path) -> None:
    """Atomically write the M3U file to avoid partial/corrupt reads."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".tmp_playlist_",
        suffix=".m3u",
        dir=str(output_path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        os.replace(tmp_name, output_path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def run_once(
    channels: list[str],
    output_path: Path,
    preserve_existing: bool,
) -> int:
    """Execute one full scrape-and-update cycle. Returns total entries written."""
    existing = parse_existing_m3u(output_path) if preserve_existing else {}
    all_scraped: list[StreamEntry] = []

    for idx, channel_url in enumerate(channels):
        if idx > 0 and config.CHANNEL_DELAY_SECONDS > 0:
            time.sleep(config.CHANNEL_DELAY_SECONDS)
        try:
            channel_entries = scrape_channel(channel_url)
            all_scraped.extend(channel_entries)
        except Exception as exc:  # noqa: BLE001
            LOGGER.error("Failed to scrape %s: %s", channel_url, exc)

    final_entries = merge_and_sort_entries(existing, all_scraped, preserve_existing)
    content = format_m3u_content(final_entries, config.GROUP_TITLE)
    write_m3u_atomic(content, output_path)

    live_count = sum(1 for e in final_entries if e.live_status == "LIVE")
    LOGGER.info(
        "Playlist updated at %s (%d total entries, %d currently LIVE).",
        output_path,
        len(final_entries),
        live_count,
    )
    return len(final_entries)


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Scrape YouTube channel /streams pages and generate an M3U playlist."
    )
    parser.add_argument(
        "--output",
        default=config.OUTPUT_M3U_FILE,
        help=f"Output M3U file path (default: {config.OUTPUT_M3U_FILE})",
    )
    parser.add_argument(
        "--rebuild",
        action="store_true",
        help="Rebuild playlist from scratch instead of preserving existing entries.",
    )
    parser.add_argument(
        "--loop",
        action="store_true",
        help="Run continuously at the configured REFRESH_INTERVAL_SECONDS.",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=config.REFRESH_INTERVAL_SECONDS,
        help="Refresh interval in seconds when --loop is enabled.",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    setup_logging(config.LOG_LEVEL)
    args = parse_args(argv)

    if not config.CHANNELS:
        LOGGER.error("No channels configured in config.CHANNELS.")
        return 1

    output_path = Path(args.output)
    preserve_existing = config.PRESERVE_EXISTING_ENTRIES and not args.rebuild

    if not args.loop:
        run_once(config.CHANNELS, output_path, preserve_existing)
        return 0

    stop_requested = False

    def _handle_signal(signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        LOGGER.info("Received signal %d; shutting down after current cycle.", signum)
        stop_requested = True

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    while not stop_requested:
        run_once(config.CHANNELS, output_path, preserve_existing)
        for _ in range(max(1, args.interval)):
            if stop_requested:
                break
            time.sleep(1)

    return 0


if __name__ == "__main__":
    sys.exit(main())
