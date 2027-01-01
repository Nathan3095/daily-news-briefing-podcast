#!/usr/bin/env python3
"""Sync morning news briefing MP3s from Google Drive and rebuild rss.xml atomically."""

from __future__ import annotations

import base64
import email.utils
import io
import json
import os
import re
import shutil
import sys
import tempfile
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

from mutagen.mp3 import MP3

DEFAULT_FOLDER_ID = "1-NMtWz6RCs9bOqJ6jywr3uUF1oGjIkfF"
DEFAULT_GITHUB_REPOSITORY = "Nathan3095/daily-news-briefing-podcast"

PODCAST_TITLE = "Daily Morning News Briefing"
PODCAST_DESCRIPTION = (
    "Concise daily briefing covering business, politics, tech, world affairs, "
    "and Australian sport."
)
PODCAST_LANGUAGE = "en-GB"
PODCAST_AUTHOR = "Nathan Donohue"
PODCAST_OWNER_EMAIL = "ndonohue95@gmail.com"
MELBOURNE_TZ = ZoneInfo("Australia/Melbourne")

EPISODE_PATTERN = re.compile(r"^morning_news_briefing_(\d{4})_(\d{2})_(\d{2})\.mp3$")

ITUNES_NS = "http://www.itunes.com/dtds/podcast-1.0.dtd"
ATOM_NS = "http://www.w3.org/2005/Atom"

ET.register_namespace("itunes", ITUNES_NS)
ET.register_namespace("atom", ATOM_NS)


def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def parse_service_account_info(raw_value: str) -> dict:
    raw = raw_value.strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        decoded = base64.b64decode(raw).decode("utf-8")
        return json.loads(decoded)


def sync_via_service_account(folder_id: str, episodes_dir: Path, sa_json: str) -> int:
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaIoBaseDownload

    info = parse_service_account_info(sa_json)
    creds = service_account.Credentials.from_service_account_info(
        info, scopes=["https://www.googleapis.com/auth/drive.readonly"]
    )
    service = build("drive", "v3", credentials=creds, cache_discovery=False)

    query = f"'{folder_id}' in parents and trashed = false"
    page_token = None
    downloaded = 0

    while True:
        response = (
            service.files()
            .list(
                q=query,
                fields="nextPageToken, files(id, name, size)",
                pageSize=100,
                pageToken=page_token,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute()
        )
        for item in response.get("files", []):
            name = item["name"]
            if not EPISODE_PATTERN.match(name):
                continue
            dest = episodes_dir / name
            if dest.exists() and dest.stat().st_size > 0:
                continue

            print(f"Downloading {name} via Google Drive API v3...")
            request = service.files().get_media(fileId=item["id"], supportsAllDrives=True)
            tmp_path = dest.with_suffix(".mp3.tmp")
            with io.FileIO(tmp_path, "wb") as fh:
                downloader = MediaIoBaseDownload(fh, request)
                done = False
                while not done:
                    _, done = downloader.next_chunk()
            os.replace(tmp_path, dest)
            downloaded += 1

        page_token = response.get("nextPageToken")
        if not page_token:
            break

    return downloaded


def sync_via_gdown(folder_id: str, episodes_dir: Path) -> int:
    import gdown

    folder_url = f"https://drive.google.com/drive/folders/{folder_id}"
    downloaded = 0

    with tempfile.TemporaryDirectory(prefix="gdrive_sync_") as tmp_dir:
        try:
            files = gdown.download_folder(
                url=folder_url,
                output=tmp_dir,
                quiet=False,
                use_cookies=False,
            )
        except Exception as exc:
            msg = (
                "Public Google Drive sync via gdown failed (the folder may not be "
                "shared as 'Anyone with the link -> Viewer' yet, and "
                "GDRIVE_SERVICE_ACCOUNT_JSON is not configured): "
                f"{exc}"
            )
            print(f"::warning::{msg}", file=sys.stderr)
            return 0

        if not files:
            return 0

        for file_path_str in files:
            src = Path(file_path_str)
            if not src.is_file() or not EPISODE_PATTERN.match(src.name):
                continue
            dest = episodes_dir / src.name
            if dest.exists() and dest.stat().st_size > 0:
                continue
            shutil.copy2(src, dest)
            print(f"Synced new episode via gdown: {src.name}")
            downloaded += 1

    return downloaded


def sync_episodes(folder_id: str, episodes_dir: Path) -> int:
    episodes_dir.mkdir(parents=True, exist_ok=True)
    sa_json = os.environ.get("GDRIVE_SERVICE_ACCOUNT_JSON", "").strip()
    if sa_json:
        print("GDRIVE_SERVICE_ACCOUNT_JSON detected; syncing via Google Drive API v3.")
        return sync_via_service_account(folder_id, episodes_dir, sa_json)

    print("No GDRIVE_SERVICE_ACCOUNT_JSON set; attempting public folder sync via gdown.")
    return sync_via_gdown(folder_id, episodes_dir)


def format_duration(seconds_float: float) -> str:
    total = max(0, int(round(seconds_float)))
    hours, rem = divmod(total, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def build_base_url() -> str:
    gh_repo = os.environ.get("GITHUB_REPOSITORY", DEFAULT_GITHUB_REPOSITORY).strip()
    if "/" not in gh_repo:
        raise ValueError(f"Invalid GITHUB_REPOSITORY value: {gh_repo!r}")
    owner, repo = gh_repo.split("/", 1)
    return f"https://{owner.lower()}.github.io/{repo}"


def collect_episodes(episodes_dir: Path) -> list[dict]:
    items: list[dict] = []
    for path in episodes_dir.glob("morning_news_briefing_*.mp3"):
        match = EPISODE_PATTERN.match(path.name)
        if not match:
            continue
        year, month, day = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
        pub_dt = datetime(year, month, day, 7, 0, 0, tzinfo=MELBOURNE_TZ)
        audio = MP3(path)
        items.append(
            {
                "filename": path.name,
                "date_str": f"{year:04d}-{month:02d}-{day:02d}",
                "pub_dt": pub_dt,
                "size_bytes": path.stat().st_size,
                "duration": format_duration(audio.info.length),
            }
        )
    items.sort(key=lambda ep: ep["pub_dt"], reverse=True)
    return items


def build_rss_tree(episodes: list[dict], base_url: str) -> ET.ElementTree:
    rss = ET.Element("rss", {"version": "2.0"})
    channel = ET.SubElement(rss, "channel")

    feed_url = f"{base_url}/rss.xml"
    cover_url = f"{base_url}/cover.png"

    ET.SubElement(channel, "title").text = PODCAST_TITLE
    ET.SubElement(channel, "link").text = f"{base_url}/"
    ET.SubElement(channel, "description").text = PODCAST_DESCRIPTION
    ET.SubElement(channel, "language").text = PODCAST_LANGUAGE

    if episodes:
        ET.SubElement(channel, "lastBuildDate").text = email.utils.format_datetime(
            episodes[0]["pub_dt"]
        )

    ET.SubElement(
        channel,
        f"{{{ATOM_NS}}}link",
        {"href": feed_url, "rel": "self", "type": "application/rss+xml"},
    )
    ET.SubElement(
        channel,
        f"{{{ATOM_NS}}}link",
        {"href": "https://pubsubhubbub.appspot.com/", "rel": "hub"},
    )
    ET.SubElement(
        channel,
        f"{{{ATOM_NS}}}link",
        {"href": "https://pubsubhubbub.superfeedr.com/", "rel": "hub"},
    )

    ET.SubElement(channel, f"{{{ITUNES_NS}}}author").text = PODCAST_AUTHOR
    ET.SubElement(channel, f"{{{ITUNES_NS}}}summary").text = PODCAST_DESCRIPTION
    ET.SubElement(channel, f"{{{ITUNES_NS}}}type").text = "episodic"
    ET.SubElement(channel, f"{{{ITUNES_NS}}}explicit").text = "false"

    owner_el = ET.SubElement(channel, f"{{{ITUNES_NS}}}owner")
    ET.SubElement(owner_el, f"{{{ITUNES_NS}}}name").text = PODCAST_AUTHOR
    ET.SubElement(owner_el, f"{{{ITUNES_NS}}}email").text = PODCAST_OWNER_EMAIL

    ET.SubElement(channel, f"{{{ITUNES_NS}}}image", {"href": cover_url})

    cat_news = ET.SubElement(channel, f"{{{ITUNES_NS}}}category", {"text": "News"})
    ET.SubElement(cat_news, f"{{{ITUNES_NS}}}category", {"text": "Daily News"})

    image_el = ET.SubElement(channel, "image")
    ET.SubElement(image_el, "url").text = cover_url
    ET.SubElement(image_el, "title").text = PODCAST_TITLE
    ET.SubElement(image_el, "link").text = f"{base_url}/"

    for ep in episodes:
        pub_dt: datetime = ep["pub_dt"]
        human_date = f"{pub_dt.day} {pub_dt.strftime('%B %Y')}"
        weekday_date = f"{pub_dt.strftime('%A')}, {human_date}"
        mp3_url = f"{base_url}/episodes/{quote(ep['filename'])}"

        item = ET.SubElement(channel, "item")
        ET.SubElement(item, "title").text = f"{PODCAST_TITLE} — {human_date}"
        ET.SubElement(item, "description").text = (
            f"Morning news briefing for {weekday_date} covering business, "
            "politics, tech, world affairs, and Australian sport."
        )
        ET.SubElement(item, "guid", {"isPermaLink": "false"}).text = (
            f"daily-news-briefing-{ep['date_str']}"
        )
        ET.SubElement(item, "pubDate").text = email.utils.format_datetime(pub_dt)
        ET.SubElement(
            item,
            "enclosure",
            {
                "url": mp3_url,
                "length": str(ep["size_bytes"]),
                "type": "audio/mpeg",
            },
        )
        ET.SubElement(item, f"{{{ITUNES_NS}}}author").text = PODCAST_AUTHOR
        ET.SubElement(item, f"{{{ITUNES_NS}}}duration").text = ep["duration"]
        ET.SubElement(item, f"{{{ITUNES_NS}}}explicit").text = "false"
        ET.SubElement(item, f"{{{ITUNES_NS}}}episodeType").text = "full"

    ET.indent(rss, space="  ")
    return ET.ElementTree(rss)


def write_rss_atomically(tree: ET.ElementTree, rss_path: Path, expected_count: int) -> None:
    tmp_fd, tmp_name = tempfile.mkstemp(
        prefix=".rss.", suffix=".xml.tmp", dir=str(rss_path.parent)
    )
    os.close(tmp_fd)
    tmp_path = Path(tmp_name)
    try:
        tree.write(tmp_path, encoding="utf-8", xml_declaration=True)
        with tmp_path.open("ab") as fh:
            fh.write(b"\n")

        # Validate XML parse and essential podcast structure before replacing rss.xml
        parsed = ET.parse(tmp_path)
        root = parsed.getroot()
        channel = root.find("channel")
        if channel is None:
            raise ValueError("Generated RSS is missing <channel> element")
        items = channel.findall("item")
        if len(items) != expected_count:
            raise ValueError(
                f"Expected {expected_count} <item> elements, found {len(items)}"
            )

        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, rss_path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise


def notify_websub_hubs(base_url: str | None = None) -> None:
    """Send publish notification to WebSub hubs and podcast indexes so Spotify, Apple, and other directories refresh immediately."""
    import urllib.parse
    import urllib.request

    if not base_url:
        base_url = build_base_url()
    feed_url = f"{base_url}/rss.xml"

    hubs = [
        "https://pubsubhubbub.appspot.com/",
        "https://pubsubhubbub.superfeedr.com/",
    ]
    data = urllib.parse.urlencode({
        "hub.mode": "publish",
        "hub.url": feed_url,
    }).encode("utf-8")

    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": "DailyNewsBriefingPodcast/1.0",
    }

    print(f"Notifying WebSub hubs for {feed_url}...")
    for hub in hubs:
        try:
            req = urllib.request.Request(hub, data=data, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=15) as resp:
                print(f"✓ WebSub ping sent to {hub} (HTTP {resp.status})")
        except Exception as exc:
            print(f"⚠ WebSub ping to {hub} note: {exc}", file=sys.stderr)

    try:
        pi_url = f"https://api.podcastindex.org/api/1.0/hub/pubnotify?url={urllib.parse.quote(feed_url, safe='')}"
        req = urllib.request.Request(pi_url, headers={"User-Agent": "DailyNewsBriefingPodcast/1.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            print(f"✓ PodcastIndex ping sent (HTTP {resp.status})")
    except Exception as exc:
        print(f"⚠ PodcastIndex ping note: {exc}", file=sys.stderr)


def main() -> int:
    if "--notify-only" in sys.argv:
        notify_websub_hubs()
        return 0

    root = repo_root()
    episodes_dir = root / "episodes"
    rss_path = root / "rss.xml"
    folder_id = os.environ.get("GDRIVE_FOLDER_ID", DEFAULT_FOLDER_ID).strip()

    skip_sync = os.environ.get("SKIP_GDRIVE_SYNC", "").lower() in {"1", "true", "yes"}
    if not skip_sync:
        downloaded = sync_episodes(folder_id, episodes_dir)
        print(f"Drive sync complete. New episodes downloaded: {downloaded}")

    base_url = build_base_url()
    episodes = collect_episodes(episodes_dir)
    tree = build_rss_tree(episodes, base_url)
    write_rss_atomically(tree, rss_path, expected_count=len(episodes))
    print(f"Atomically rebuilt {rss_path} with {len(episodes)} episode(s) for {base_url}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
