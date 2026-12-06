"""Configuration settings for the YouTube Live Link Scraper."""

import os

# List of YouTube channel URLs (or /streams URLs) to monitor.
# You can add as many channels as needed without modifying scraper.py.
CHANNELS = [
    "https://www.youtube.com/@ffesportsbdofficial/streams",
    "https://www.youtube.com/@PUBGMBangladesh/streams",
    "https://www.youtube.com/@ffesportsbr/streams",
    "https://www.youtube.com/@FFEsportsIDOfficial/streams",
    "https://www.youtube.com/@FreeFireIndiaOfficial/streams",
    "https://www.youtube.com/@kraftonindiaesports/streams",
    "https://www.youtube.com/@PUBGMOBILEEsports/streams",
    "https://www.youtube.com/@PUBGMOBILEEsportsPakistan/streams",
    "https://www.youtube.com/@TripleREsports/streams",
    "https://www.youtube.com/@JB.FREAK22/streams",
    "https://www.youtube.com/@PUBGMOBILEGirlsEsports/streams"
]

# Output M3U playlist file path
OUTPUT_M3U_FILE = "youtube_live_playlist.m3u"

# Consistent group-title used in the M3U playlist
GROUP_TITLE = "Sanify X eSports X Cloudstream"

# Stream status filters
INCLUDE_LIVE = True
INCLUDE_COMPLETED = False
INCLUDE_UPCOMING = False

# Output URL format:
# - "watch": Standard YouTube watch URL (https://www.youtube.com/watch?v=VIDEO_ID)
# - "hls":   Attempt to extract direct HLS (.m3u8) stream URL for currently LIVE streams
#            via yt-dlp, falling back to the standard watch URL if unavailable.
OUTPUT_FORMAT = "watch"

# Pagination & scraping limits
MAX_STREAMS_PER_CHANNEL = 5
MAX_PLAYLIST_PAGES = 3

# Duplicate & playlist update behavior
# When True, existing entries in OUTPUT_M3U_FILE are preserved and updated in place.
# When False, the playlist is rebuilt solely from the latest scrape results.
PRESERVE_EXISTING_ENTRIES = False

# Optional Netscape-format cookies file for yt-dlp (used when running on CI/datacenter IPs)
COOKIES_FILE = os.getenv("YOUTUBE_COOKIES_FILE", "").strip()

# Enrich ambiguous items with single-video metadata (set True when using cookies or running locally).
ENRICH_VIDEO_METADATA = os.getenv("ENRICH_VIDEO_METADATA", "false").lower() == "true"

# Network, retry, and rate-limiting settings
REQUEST_TIMEOUT = 20
MAX_RETRIES = 3
RETRY_BACKOFF_SECONDS = 2.0
CHANNEL_DELAY_SECONDS = 2.0

# Automation interval (in seconds) when running with `--loop`
REFRESH_INTERVAL_SECONDS = 300

# Optional YouTube Data API v3 key (not required; leave empty to use yt-dlp / public metadata)
YOUTUBE_API_KEY = os.getenv("YOUTUBE_API_KEY", "").strip()

# Logging configuration ("DEBUG", "INFO", "WARNING", "ERROR")
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
