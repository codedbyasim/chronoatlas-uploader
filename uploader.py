#!/usr/bin/env python3
"""CHRONOATLAS automated Google Drive -> YouTube uploader (Long Documentaries + Shorts).

Workflow:
1. Loads credentials & IDs from .env (local) or environment variables (GitHub Actions)
   and auto-refreshes expired OAuth tokens.
2. Reads Google Sheet range Tracker!A2:P and selects the first row where Status == "Ready"
   (1 video per scheduled run across the 4 daily slots), including dedicated IG_Caption (O)
   and FB_Caption (P) columns.
3. Extracts a clean YouTube title (<= 100 chars) from single- or multi-line Title cells,
   and ensures #Shorts metadata is present when uploading a Short.
4. Queries QUEUE_FOLDER_ID (supportsAllDrives=True) and downloads the matching .mp4
   in 10 MB chunks, plus the first matching thumbnail (.png/.jpg) as thumb.png.
5. Uploads the video to YouTube via 10 MB resumable upload (categoryId "27",
   privacyStatus "public", selfDeclaredMadeForKids=False) and sets the custom thumbnail
   (skipping gracefully with a warning if YouTube rejects custom thumbnails on Shorts).
6. For 9:16 Shorts: cross-posts to Instagram Reels (@chronoatlasmap) and Facebook Page
   Reels (Chronoaltas) via meta_uploader.py, catching Meta errors gracefully so YouTube
   upload and Drive archival never fail. (16:9 Long documentaries upload to YouTube only.)
7. Moves the uploaded .mp4 and all matching thumbnails from QUEUE_FOLDER_ID to
   UPLOADED_FOLDER_ID (supportsAllDrives=True).
8. Updates Tracker!H{row} to "Uploaded (<YouTube URL>)" and Tracker!M{row}:N{row} with
   IG_Status and FB_Status.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload
from PIL import Image

import meta_uploader

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/spreadsheets",
]

CHUNK_SIZE = 10 * 1024 * 1024  # 10 MB chunks for Drive download & YouTube resumable upload
MAX_UPLOAD_RETRIES = 6
RETRIABLE_STATUS_CODES = {500, 502, 503, 504}
THUMBNAIL_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
STEM_SEPARATORS = {"_", "-", " ", ".", "("}
META_TRACKER_HEADERS = ["IG_Status", "FB_Status", "IG_Caption", "FB_Caption"]
YOUTUBE_THUMB_MAX_BYTES = 1_900_000  # Safely under YouTube's strict 2 MB thumbnails.set limit
PKT_TZ = timezone(timedelta(hours=5))
MIN_SLOT_GAP_MINUTES = 40
CATCHUP_MIN_GAP_MINUTES = 18
THUMBNAIL_GRACE_MINUTES = 15
MIN_VALID_VIDEO_BYTES = 50_000
_READY_STATUS_VALUES = {"ready", "ready to upload", "queued"}
_ROW_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_YOUTUBE_URL_ID_RE = re.compile(
    r"(?:youtu\.be/|youtube\.com/(?:watch\?(?:[^#\s)]*&)?v=|shorts/))([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])"
)

BASE_DIR = Path(__file__).resolve().parent
LOCAL_THUMB_PATH = BASE_DIR / "thumb.png"
LOCAL_THUMB_JPG_PATH = BASE_DIR / "thumb_ready.jpg"


@dataclass
class Config:
    token_info: dict[str, Any]
    local_token_path: Path | None
    tracker_sheet_id: str
    queue_folder_id: str
    uploaded_folder_id: str


@dataclass
class ReadyRow:
    row_number: int
    date: str
    filename: str
    topic: str
    chosen_length: str
    raw_title: str
    description: str
    raw_tags: str
    ig_caption: str = ""
    fb_caption: str = ""


def log(message: str) -> None:
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    print(f"[{timestamp}] {message}", flush=True)


def extract_resource_id(raw_value: str) -> str:
    """Extracts a clean Google Sheet or Drive Folder ID even if a full URL was pasted."""
    value = raw_value.strip().strip("\"'")
    if value.startswith(("http://", "https://")):
        for pattern in (
            r"/spreadsheets/d/([a-zA-Z0-9_-]+)",
            r"/folders/([a-zA-Z0-9_-]+)",
            r"[?&]id=([a-zA-Z0-9_-]+)",
        ):
            match = re.search(pattern, value)
            if match:
                return match.group(1)
    return value


def load_config() -> Config:
    load_dotenv()

    raw_token = os.environ.get("TOKEN_JSON", "").strip()
    tracker_sheet_id = extract_resource_id(os.environ.get("TRACKER_SHEET_ID", ""))
    queue_folder_id = extract_resource_id(os.environ.get("QUEUE_FOLDER_ID", ""))
    uploaded_folder_id = extract_resource_id(os.environ.get("UPLOADED_FOLDER_ID", ""))

    token_info: dict[str, Any] | None = None
    local_token_path: Path | None = None

    if raw_token:
        if raw_token.startswith("{"):
            try:
                token_info = json.loads(raw_token)
            except json.JSONDecodeError as exc:
                raise ValueError(f"TOKEN_JSON contains invalid JSON: {exc}") from exc
        else:
            candidate_path = Path(raw_token)
            if not candidate_path.is_absolute():
                candidate_path = (BASE_DIR / candidate_path).resolve()
            if candidate_path.is_file():
                local_token_path = candidate_path
                token_info = json.loads(candidate_path.read_text(encoding="utf-8"))
            else:
                raise ValueError(
                    "TOKEN_JSON must be the raw JSON string from token.json "
                    "(or a valid local path to token.json)."
                )
    elif (BASE_DIR / "token.json").is_file():
        local_token_path = BASE_DIR / "token.json"
        log("TOKEN_JSON not set in environment; using local token.json.")
        token_info = json.loads(local_token_path.read_text(encoding="utf-8"))

    missing: list[str] = []
    if token_info is None:
        missing.append("TOKEN_JSON")
    if not tracker_sheet_id:
        missing.append("TRACKER_SHEET_ID")
    if not queue_folder_id:
        missing.append("QUEUE_FOLDER_ID")
    if not uploaded_folder_id:
        missing.append("UPLOADED_FOLDER_ID")

    if missing:
        raise EnvironmentError(
            f"Missing required configuration variable(s): {', '.join(missing)}"
        )

    return Config(
        token_info=token_info,  # type: ignore[arg-type]
        local_token_path=local_token_path,
        tracker_sheet_id=tracker_sheet_id,
        queue_folder_id=queue_folder_id,
        uploaded_folder_id=uploaded_folder_id,
    )


def get_credentials(config: Config) -> Credentials:
    creds = Credentials.from_authorized_user_info(config.token_info, SCOPES)
    if not creds.valid:
        if creds.refresh_token:
            log("Refreshing OAuth 2.0 access token...")
            creds.refresh(Request())
            if config.local_token_path and config.local_token_path.is_file():
                config.local_token_path.write_text(creds.to_json(), encoding="utf-8")
        else:
            raise RuntimeError(
                "OAuth credentials are invalid/expired and lack a refresh_token. "
                "Run auth_once.py locally to generate a new token.json."
            )
    return creds


_HEADER_ONLY_RE = re.compile(
    r"^(?:\d+\s+)?(?:titles?|title\s+options?|options?|suggested\s+titles?)\s*:?$",
    re.IGNORECASE,
)
_PREFIX_PATTERNS = (
    # Leading bullet characters: -, *, •, ‣, ▪, –, —
    re.compile(r"^[\-*•‣▪–—]+\s*"),
    # "Title 1:", "Option A -", "Title #1."
    re.compile(r"^(?:title|option)\s*#?(?:\d+|[A-Za-z])?\s*[:.)\-–—]\s*", re.IGNORECASE),
    # Numbered prefixes: "1.", "1)", "(1)", "1:", "1 -"
    re.compile(r"^(?:\(\d+\)|\d+[.):]|\d+\s+[\-–—:])\s*"),
    # Lettered prefixes: "A:", "A.", "A)", "A -" (requires delimiter so "A History..." stays intact)
    re.compile(r"^(?:[A-Za-z][.):]|[A-Za-z]\s+[\-–—:])\s+"),
)


def _strip_title_prefixes(line: str) -> str:
    cleaned = line.strip()
    for _ in range(3):
        previous = cleaned
        if cleaned.startswith("**") and cleaned.endswith("**") and len(cleaned) > 4:
            cleaned = cleaned[2:-2].strip()
        for pattern in _PREFIX_PATTERNS:
            cleaned = pattern.sub("", cleaned).strip()
        if (
            len(cleaned) >= 2
            and cleaned[0] == cleaned[-1]
            and cleaned[0] in {'"', "'"}
        ):
            cleaned = cleaned[1:-1].strip()
        if cleaned.startswith("“") and cleaned.endswith("”") and len(cleaned) >= 2:
            cleaned = cleaned[1:-1].strip()
        if cleaned == previous:
            break
    return cleaned


def extract_clean_title(raw_title: str, fallback: str = "CHRONOATLAS Documentary") -> str:
    """Extracts the first clean title from a single- or multi-line Title cell (<= 100 chars)."""
    selected = ""
    for raw_line in raw_title.splitlines():
        candidate = raw_line.strip()
        if not candidate or _HEADER_ONLY_RE.match(candidate):
            continue
        cleaned = _strip_title_prefixes(candidate)
        if cleaned and not _HEADER_ONLY_RE.match(cleaned):
            selected = cleaned
            break

    if not selected:
        selected = _strip_title_prefixes(fallback) or "CHRONOATLAS Documentary"

    # YouTube Data API v3 rejects raw '<' and '>' in video titles
    selected = selected.replace("<", "").replace(">", "")
    selected = re.sub(r"\s+", " ", selected).strip()

    if len(selected) > 100:
        truncated = selected[:100].rstrip()
        last_space = truncated.rfind(" ")
        if last_space >= 70:
            truncated = truncated[:last_space].rstrip(" -:,;|")
        selected = truncated[:100].strip()

    return selected or "CHRONOATLAS Documentary"


def is_short_video(chosen_length: str, filename: str) -> bool:
    """Returns True if Chosen_Length or Filename indicates a YouTube Short."""
    return "short" in chosen_length.lower() or "short" in filename.lower()


def allow_long_videos() -> bool:
    """Long video posting is disabled by default (Shorts only). Set ALLOW_LONG_VIDEOS=true to re-enable."""
    return os.environ.get("ALLOW_LONG_VIDEOS", "false").strip().lower() in {"1", "true", "yes"}


def sanitize_description(raw_description: str, is_short: bool = False) -> str:
    """Sanitizes description for YouTube Data API v3 (no raw '<'/'>', max 5000 chars)."""
    cleaned = raw_description.replace("<", "‹").replace(">", "›").strip()
    if is_short and not re.search(r"(?<!\w)#shorts\b", cleaned, re.IGNORECASE):
        suffix = "\n\n#Shorts" if cleaned else "#Shorts"
        max_base = 5000 - len(suffix)
        cleaned = f"{cleaned[:max_base].rstrip()}{suffix}"
    elif len(cleaned) > 5000:
        cleaned = cleaned[:5000].rstrip()
    return cleaned


def parse_tags(raw_tags: str, is_short: bool = False) -> list[str]:
    """Parses comma/newline-separated tags within YouTube's 500-char combined tag limit."""
    parts = [p for p in re.split(r"[,\n;]+", raw_tags) if p.strip()] if raw_tags.strip() else []
    if is_short and not any(
        re.sub(r"\s+", " ", p.strip().lstrip("#")).lower() == "shorts" for p in parts
    ):
        parts.append("Shorts")
    if not parts:
        return []

    # If Short, guarantee "Shorts" fits even when raw_tags exceeds the 480-char budget
    tags: list[str] = []
    seen: set[str] = set()
    used_chars = 0
    budget = 470 if is_short else 480

    for part in parts:
        tag = part.strip().lstrip("#").replace("<", "").replace(">", "")
        tag = re.sub(r"\s+", " ", tag).strip()
        if not tag or len(tag) > 100:
            continue
        key = tag.lower()
        if key in seen:
            continue

        effective_budget = 480 if key == "shorts" else budget
        # YouTube counts multi-word tags with +2 quote characters plus comma separators
        tag_cost = len(tag) + (2 if " " in tag else 0) + (1 if tags else 0)
        if used_chars + tag_cost > effective_budget:
            continue

        seen.add(key)
        tags.append(tag)
        used_chars += tag_cost

    return tags


def allowed_daily_slots_for_pkt(now_pkt: datetime) -> int:
    """Returns target cumulative uploads allowed by the current PKT time of day.

    Daily PKT schedule (cycle boundary anchored at 05:00 AM PKT):
    - 05:00 - 14:54 PKT : 0 (pre-schedule)
    - 14:55 - 17:54 PKT : 1 (3:00 PM PKT — Short 1)
    - 17:55 - 20:24 PKT : 2 (6:00 PM PKT — Short 2)
    - 20:25 - 22:24 PKT : 3 (8:30 PM PKT — Short 3)
    - 22:25 - 04:59 PKT : 3 (Shorts-only late-night catch-up) or 99 if ALLOW_LONG_VIDEOS=true
    """
    minutes_of_day = now_pkt.hour * 60 + now_pkt.minute
    if minutes_of_day < 5 * 60 or minutes_of_day >= 22 * 60 + 25:
        return 99 if allow_long_videos() else 3
    if minutes_of_day < 14 * 60 + 55:
        return 0
    if minutes_of_day < 17 * 60 + 55:
        return 1
    if minutes_of_day < 20 * 60 + 25:
        return 2
    return 3


def _parse_row_date_pkt(date_str: str, filename: str):
    """Extracts a YYYY-MM-DD date from Tracker column A (Date) or column B (Filename)."""
    for text in (date_str, filename):
        if not text or text.strip().lower().startswith("pre-"):
            continue
        match = _ROW_DATE_RE.search(text)
        if match:
            try:
                return datetime.strptime(match.group(1), "%Y-%m-%d").date()
            except ValueError:
                continue
    return None


def _today_slot_window_start_utc(now_pkt: datetime) -> datetime:
    """Returns 14:50 PKT of the active publishing cycle (anchored at 05:00 AM PKT)."""
    cycle_date = (now_pkt - timedelta(days=1)).date() if now_pkt.hour < 5 else now_pkt.date()
    return datetime(
        cycle_date.year, cycle_date.month, cycle_date.day, 14, 50, tzinfo=PKT_TZ
    ).astimezone(timezone.utc)


def _fetch_recent_tracker_publish_times(
    sheets: Any,
    youtube: Any,
    spreadsheet_id: str,
) -> list[datetime]:
    """Returns UTC publish timestamps of the most recent <=50 uploaded videos in Tracker!H2:H."""
    resp = (
        sheets.spreadsheets()
        .values()
        .get(spreadsheetId=spreadsheet_id, range="Tracker!H2:H")
        .execute(num_retries=3)
    )
    video_ids: list[str] = []
    for row in resp.get("values", []):
        if not row:
            continue
        match = _YOUTUBE_URL_ID_RE.search(str(row[0]))
        if match:
            video_ids.append(match.group(1))

    recent_unique_ids = list(dict.fromkeys(reversed(video_ids)))[:50]
    if not recent_unique_ids:
        return []

    yt_resp = (
        youtube.videos()
        .list(part="snippet", id=",".join(recent_unique_ids), maxResults=50)
        .execute(num_retries=3)
    )
    published_times: list[datetime] = []
    for item in yt_resp.get("items", []):
        raw_pub = item.get("snippet", {}).get("publishedAt", "").strip()
        if not raw_pub:
            continue
        if raw_pub.endswith("Z"):
            raw_pub = raw_pub[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw_pub)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        published_times.append(dt.astimezone(timezone.utc))

    return published_times


def _is_scheduled_invocation() -> bool:
    if os.environ.get("GITHUB_EVENT_NAME", "").strip().lower() == "schedule":
        return True
    return os.environ.get("RESPECT_SCHEDULE", "").strip().lower() in {"1", "true", "yes"}


def should_proceed_for_scheduled_slot(
    sheets: Any,
    youtube: Any,
    spreadsheet_id: str,
    candidate_row: ReadyRow | None = None,
    now_utc: datetime | None = None,
) -> bool:
    """Enforces PKT 4-slot pacing on time, while immediately catching up late/overdue Gemini renders."""
    if not _is_scheduled_invocation():
        return True

    current_utc = now_utc or datetime.now(timezone.utc)
    now_pkt = current_utc.astimezone(PKT_TZ)
    cycle_date = (now_pkt - timedelta(days=1)).date() if now_pkt.hour < 5 else now_pkt.date()

    row_date = (
        _parse_row_date_pkt(candidate_row.date, candidate_row.filename)
        if candidate_row is not None
        else None
    )
    # Overdue backlog from an earlier date uploads 24/7 (even morning/noon) without waiting for 3 PM!
    is_overdue_backlog = row_date is not None and row_date < cycle_date

    pub_times = _fetch_recent_tracker_publish_times(sheets, youtube, spreadsheet_id)

    if is_overdue_backlog:
        if pub_times:
            elapsed = (current_utc - max(pub_times)).total_seconds() / 60.0
            if elapsed < CATCHUP_MIN_GAP_MINUTES:
                log(
                    f"Catch-up pacer ({now_pkt:%Y-%m-%d %H:%M PKT}): overdue video from {row_date} "
                    f"queued, waiting {CATCHUP_MIN_GAP_MINUTES - elapsed:.1f}m spacing after previous upload."
                )
                return False
        log(
            f"Catch-up pacer ({now_pkt:%Y-%m-%d %H:%M PKT}): overdue Gemini video from {row_date} "
            "detected — uploading immediately!"
        )
        return True

    allowed_slots = allowed_daily_slots_for_pkt(now_pkt)
    if allowed_slots <= 0:
        log(
            f"Schedule pacer ({now_pkt:%Y-%m-%d %H:%M PKT}): next video is scheduled for today "
            f"({cycle_date}); waiting for 3:00 PM PKT Slot 1."
        )
        return False

    # Count only uploads published during today's >=14:50 PKT slot window so morning catch-ups
    # of yesterday's late renders never consume today's 3 PM / 6 PM / 8:30 PM slots.
    slot_window_start_utc = _today_slot_window_start_utc(now_pkt)
    slot_uploads = [t for t in pub_times if t >= slot_window_start_utc]

    if len(slot_uploads) >= allowed_slots:
        log(
            f"Schedule pacer ({now_pkt:%Y-%m-%d %H:%M PKT}): {len(slot_uploads)}/{allowed_slots} "
            "video(s) already published for current PKT slot. Waiting for next slot."
        )
        return False

    min_gap = CATCHUP_MIN_GAP_MINUTES if allowed_slots >= 99 else MIN_SLOT_GAP_MINUTES
    if pub_times:
        latest_utc = max(pub_times)
        elapsed_minutes = (current_utc - latest_utc).total_seconds() / 60.0
        if elapsed_minutes < min_gap:
            log(
                f"Schedule pacer ({now_pkt:%Y-%m-%d %H:%M PKT}): last Tracker upload was "
                f"{elapsed_minutes:.1f}m ago (< {min_gap}m spacing). Waiting for next tick."
            )
            return False

    slot_label = "unlimited/catch-up" if allowed_slots >= 99 else str(allowed_slots)
    log(
        f"Schedule pacer ({now_pkt:%Y-%m-%d %H:%M PKT}): {len(slot_uploads)}/{slot_label} "
        "published today — slot is open, proceeding with upload!"
    )
    return True


def find_ready_rows(sheets: Any, spreadsheet_id: str) -> list[ReadyRow]:
    """Returns all Tracker rows marked Ready/Queued so a still-rendering row never blocks others."""
    response = (
        sheets.spreadsheets()
        .values()
        .get(spreadsheetId=spreadsheet_id, range="Tracker!A2:P")
        .execute(num_retries=3)
    )
    rows: list[list[Any]] = response.get("values", [])
    ready_rows: list[ReadyRow] = []

    for row_number, row in enumerate(rows, start=2):
        padded = [str(cell) for cell in row[:16]] + [""] * max(0, 16 - len(row))
        (
            date_val,
            filename,
            topic,
            chosen_length,
            raw_title,
            description,
            raw_tags,
            status,
        ) = padded[:8]
        ig_caption = padded[14]
        fb_caption = padded[15]

        if status.strip().lower() in _READY_STATUS_VALUES:
            clean_filename = Path(filename.strip()).name
            if not clean_filename:
                log(
                    f"WARNING: Tracker row {row_number} has Status='{status.strip()}' "
                    "but Filename (column B) is empty; skipping row."
                )
                continue
            ready_rows.append(
                ReadyRow(
                    row_number=row_number,
                    date=date_val.strip(),
                    filename=clean_filename,
                    topic=topic.strip(),
                    chosen_length=chosen_length.strip(),
                    raw_title=raw_title.strip(),
                    description=description.strip(),
                    raw_tags=raw_tags.strip(),
                    ig_caption=ig_caption.strip(),
                    fb_caption=fb_caption.strip(),
                )
            )

    return ready_rows


def find_first_ready_row(sheets: Any, spreadsheet_id: str) -> ReadyRow | None:
    rows = find_ready_rows(sheets, spreadsheet_id)
    return rows[0] if rows else None


def list_folder_files(drive: Any, folder_id: str) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    page_token: str | None = None
    query = f"'{folder_id}' in parents and trashed = false"

    while True:
        response = (
            drive.files()
            .list(
                q=query,
                pageSize=1000,
                pageToken=page_token,
                fields=(
                    "nextPageToken, "
                    "files(id, name, mimeType, size, parents, createdTime, modifiedTime)"
                ),
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute(num_retries=3)
        )
        files.extend(response.get("files", []))
        page_token = response.get("nextPageToken")
        if not page_token:
            break

    return files


def _natural_sort_key(name: str) -> list[int | str]:
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", name.lower())]


def _matches_video_stem(candidate_stem: str, target_stem: str) -> bool:
    cand_lower = candidate_stem.lower()
    target_lower = target_stem.lower()
    if cand_lower == target_lower:
        return True
    if cand_lower.startswith(target_lower) and len(cand_lower) > len(target_lower):
        return cand_lower[len(target_lower)] in STEM_SEPARATORS
    return False


def _alnum_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def match_video_and_thumbnails(
    folder_files: list[dict[str, Any]], requested_filename: str
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Finds the matching .mp4 and all matching thumbnails in QUEUE_FOLDER_ID (with fuzzy tolerance)."""
    if requested_filename.lower().endswith(".mp4"):
        video_stem = requested_filename[:-4]
        expected_mp4_name = requested_filename
    else:
        video_stem = requested_filename
        expected_mp4_name = f"{requested_filename}.mp4"

    mp4_files = [
        f for f in folder_files if f.get("name", "").lower().endswith(".mp4")
    ]
    matching_videos = [
        f for f in mp4_files if f.get("name", "").lower() == expected_mp4_name.lower()
    ]

    if not matching_videos:
        # Fuzzy fallback 1: ignore hyphens/underscores/spaces differences
        target_alnum = _alnum_key(video_stem)
        if target_alnum:
            matching_videos = [
                f for f in mp4_files if _alnum_key(f.get("name", "")[:-4]) == target_alnum
            ]

    if not matching_videos:
        # Fuzzy fallback 2: unique YYYY-MM-DD_shortN / YYYY-MM-DD_long prefix in QUEUE_FOLDER_ID
        slot_match = re.match(
            r"^(\d{4}-\d{2}-\d{2}_(?:short\d+|long\d*))", video_stem, re.IGNORECASE
        )
        if slot_match:
            slot_prefix = slot_match.group(1).lower()
            prefix_matches = [
                f for f in mp4_files if f.get("name", "").lower().startswith(slot_prefix)
            ]
            if len(prefix_matches) == 1:
                matching_videos = prefix_matches

    if not matching_videos:
        available_mp4s = ", ".join(sorted(f.get("name", "") for f in mp4_files)) or "<none>"
        raise FileNotFoundError(
            f"Could not find '{expected_mp4_name}' in QUEUE_FOLDER_ID. "
            f"Available .mp4 files: {available_mp4s}"
        )

    video_file = matching_videos[0]
    actual_video_stem = video_file["name"][:-4]
    candidate_stems = list(dict.fromkeys([actual_video_stem, video_stem]))

    other_longer_stems = [
        f["name"][:-4]
        for f in mp4_files
        if f["id"] != video_file["id"]
        and len(f["name"][:-4]) > min(len(s) for s in candidate_stems)
    ]

    matching_thumbnails: list[dict[str, Any]] = []
    for item in folder_files:
        name = item.get("name", "")
        ext = Path(name).suffix.lower()
        if ext not in THUMBNAIL_EXTENSIONS:
            continue
        thumb_stem = name[: -len(ext)]
        if not any(_matches_video_stem(thumb_stem, s) for s in candidate_stems):
            continue
        if any(_matches_video_stem(thumb_stem, other) for other in other_longer_stems):
            continue
        matching_thumbnails.append(item)

    if not matching_thumbnails:
        # Fallback 1: match shared YYYY-MM-DD_<token> prefix (e.g. '2026-12-24_short1',
        # '2026-12-24_long', or '2026-12-24_persia') if unique among queued .mp4 files
        for stem_candidate in candidate_stems:
            prefix_match = re.match(r"^(\d{4}-\d{2}-\d{2}_[a-z0-9]+)", stem_candidate, re.IGNORECASE)
            if not prefix_match:
                continue
            slot_prefix = prefix_match.group(1).lower()
            other_same_prefix = any(
                f["id"] != video_file["id"] and _matches_video_stem(f["name"][:-4], slot_prefix)
                for f in mp4_files
            )
            if other_same_prefix:
                continue
            for item in folder_files:
                name = item.get("name", "")
                ext = Path(name).suffix.lower()
                if ext in THUMBNAIL_EXTENSIONS and _matches_video_stem(name[: -len(ext)], slot_prefix):
                    matching_thumbnails.append(item)
            if matching_thumbnails:
                break

    if not matching_thumbnails:
        # Fallback 2: match image keyword from YYYY-MM-DD_<word>_thumb... (e.g. 'persia' in
        # '2026-12-24_persia_thumb1_superpower.jpg' -> '2026-12-24_persian_empire.mp4')
        actual_lower = actual_video_stem.lower()
        other_mp4_lowers = [
            f["name"][:-4].lower() for f in mp4_files if f["id"] != video_file["id"]
        ]
        for item in folder_files:
            name = item.get("name", "")
            ext = Path(name).suffix.lower()
            if ext not in THUMBNAIL_EXTENSIONS:
                continue
            thumb_match = re.match(
                r"^\d{4}-\d{2}-\d{2}_([a-z0-9]{4,})_thumb", name[: -len(ext)], re.IGNORECASE
            )
            if not thumb_match:
                continue
            keyword = thumb_match.group(1).lower()
            if keyword in actual_lower and not any(keyword in other for other in other_mp4_lowers):
                matching_thumbnails.append(item)

    if not matching_thumbnails and len(mp4_files) == 1:
        # Fallback 3: if only 1 video is queued in the folder, pair all queued thumbnail images
        all_images = [
            item
            for item in folder_files
            if Path(item.get("name", "")).suffix.lower() in THUMBNAIL_EXTENSIONS
        ]
        if all_images:
            matching_thumbnails.extend(all_images)

    matching_thumbnails.sort(
        key=lambda f: (
            0 if Path(f["name"]).stem.lower() == actual_video_stem.lower() else 1,
            _natural_sort_key(f["name"]),
        )
    )

    return video_file, matching_thumbnails


def _drive_file_age_minutes(file_meta: dict[str, Any], now_utc: datetime) -> float | None:
    raw_ts = (file_meta.get("modifiedTime") or file_meta.get("createdTime") or "").strip()
    if not raw_ts:
        return None
    try:
        cleaned = raw_ts[:-1] + "+00:00" if raw_ts.endswith("Z") else raw_ts
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, (now_utc - dt.astimezone(timezone.utc)).total_seconds() / 60.0)
    except ValueError:
        return None


def select_next_uploadable_candidate(
    ready_rows: list[ReadyRow],
    queue_files: list[dict[str, Any]],
    now_utc: datetime | None = None,
) -> tuple[ReadyRow, dict[str, Any], list[dict[str, Any]]] | None:
    """Selects the first Ready row whose .mp4 has finished landing in Drive.

    - Never crashes or blocks later Ready rows if an earlier row's .mp4 is still rendering.
    - During daytime Short slots (14:55-22:24 PKT), prefers ready Shorts over same-day Long
      documentaries (saving 16:9 Long for >=10:25 PM PKT unless no Short is ready or Long is overdue).
    - Gives brand-new (<15m old) .mp4 files without a thumbnail a brief grace period on scheduled
      runs so Gemini can finish uploading the companion _thumb image.
    """
    current_utc = now_utc or datetime.now(timezone.utc)
    now_pkt = current_utc.astimezone(PKT_TZ)
    cycle_date = (now_pkt - timedelta(days=1)).date() if now_pkt.hour < 5 else now_pkt.date()
    is_scheduled = _is_scheduled_invocation()
    in_daytime_short_window = (14 * 60 + 55) <= (now_pkt.hour * 60 + now_pkt.minute) < (22 * 60 + 25)

    def _row_sort_priority(idx_and_row: tuple[int, ReadyRow]) -> tuple[int, int]:
        idx, row = idx_and_row
        row_date = _parse_row_date_pkt(row.date, row.filename)
        is_overdue = row_date is not None and row_date < cycle_date
        if is_overdue:
            return (0, idx)
        if in_daytime_short_window:
            return (1 if is_short_video(row.chosen_length, row.filename) else 2, idx)
        return (1, idx)

    long_enabled = allow_long_videos()
    if not long_enabled:
        eligible_rows: list[ReadyRow] = []
        for row in ready_rows:
            if not is_short_video(row.chosen_length, row.filename):
                log(
                    f"Skipping Tracker row {row.row_number} ('{row.filename}') [LONG]: "
                    "Long video posting is disabled."
                )
                continue
            eligible_rows.append(row)
        ready_rows = eligible_rows

    ordered_rows = [r for _, r in sorted(enumerate(ready_rows), key=_row_sort_priority)]

    for row in ordered_rows:
        try:
            video_meta, matching_thumbs = match_video_and_thumbnails(queue_files, row.filename)
        except FileNotFoundError:
            log(
                f"Row {row.row_number} ('{row.filename}'): marked Ready in Sheet, but .mp4 is not "
                "in Drive yet (Gemini may still be rendering/uploading). Will retry on next tick."
            )
            continue

        raw_size = video_meta.get("size")
        if raw_size is not None and int(raw_size) < MIN_VALID_VIDEO_BYTES:
            log(
                f"Row {row.row_number} ('{video_meta['name']}'): Drive file is only {raw_size} bytes "
                f"(< {MIN_VALID_VIDEO_BYTES} bytes, still uploading). Will retry on next tick."
            )
            continue

        age_minutes = _drive_file_age_minutes(video_meta, current_utc)
        if is_scheduled and not matching_thumbs and age_minutes is not None and age_minutes < THUMBNAIL_GRACE_MINUTES:
            log(
                f"Row {row.row_number} ('{video_meta['name']}'): .mp4 landed {age_minutes:.1f}m ago "
                f"without a thumbnail yet; giving Gemini up to {THUMBNAIL_GRACE_MINUTES}m grace "
                "period to finish uploading thumbnail."
            )
            continue

        return row, video_meta, matching_thumbs

    return None


def download_drive_file(drive: Any, file_meta: dict[str, Any], destination: Path) -> None:
    file_id = file_meta["id"]
    file_name = file_meta.get("name", file_id)
    total_bytes = int(file_meta.get("size") or 0)
    size_mb = f" ({total_bytes / (1024 * 1024):.1f} MB)" if total_bytes else ""
    log(f"Downloading '{file_name}'{size_mb} -> {destination.name}")

    request = drive.files().get_media(fileId=file_id, supportsAllDrives=True)
    last_logged_bucket = -1

    with destination.open("wb") as fh:
        downloader = MediaIoBaseDownload(fh, request, chunksize=CHUNK_SIZE)
        done = False
        while not done:
            status, done = downloader.next_chunk(num_retries=5)
            if status:
                pct = int(status.progress() * 100)
                bucket = pct // 10
                if bucket > last_logged_bucket:
                    last_logged_bucket = bucket
                    log(f"  Download progress ({file_name}): {pct}%")

    log(f"Finished downloading '{file_name}'.")


def upload_video_to_youtube(
    youtube: Any,
    video_path: Path,
    title: str,
    description: str,
    tags: list[str],
) -> str:
    snippet: dict[str, Any] = {
        "title": title,
        "description": description,
        "categoryId": "27",  # Education (Type/Academic system/Level left None)
        "defaultLanguage": "en",  # Title & description language: English
        "defaultAudioLanguage": "en",  # Video language: English (Caption certification: None)
    }
    if tags:
        snippet["tags"] = tags

    privacy_status = os.environ.get("YOUTUBE_PRIVACY_STATUS", "public").strip().lower()
    if privacy_status not in {"public", "private", "unlisted"}:
        privacy_status = "public"

    body = {
        "snippet": snippet,
        "status": {
            "privacyStatus": privacy_status,
            "selfDeclaredMadeForKids": False,
            "license": "youtube",  # Standard YouTube License
            "embeddable": True,  # Allow embedding: Checked
        },
    }

    media = MediaFileUpload(
        str(video_path),
        mimetype="video/mp4",
        chunksize=CHUNK_SIZE,
        resumable=True,
    )

    request = youtube.videos().insert(
        part="snippet,status",
        body=body,
        media_body=media,
        notifySubscribers=True,  # Publish to subscriptions feed and notify subscribers: Checked
    )

    log(f"Starting YouTube 10 MB resumable upload: '{title}'")
    response: dict[str, Any] | None = None
    retry_count = 0
    last_logged_bucket = -1

    try:
        while response is None:
            try:
                status, response = request.next_chunk()
                retry_count = 0
                if status:
                    pct = int(status.progress() * 100)
                    bucket = pct // 10
                    if bucket > last_logged_bucket:
                        last_logged_bucket = bucket
                        log(f"  YouTube upload progress: {pct}%")
            except HttpError as exc:
                if exc.resp.status in RETRIABLE_STATUS_CODES and retry_count < MAX_UPLOAD_RETRIES:
                    retry_count += 1
                    sleep_seconds = (2**retry_count) + random.uniform(0, 1)
                    log(
                        f"  Transient HTTP {exc.resp.status} during upload; "
                        f"retrying ({retry_count}/{MAX_UPLOAD_RETRIES}) in {sleep_seconds:.1f}s..."
                    )
                    time.sleep(sleep_seconds)
                else:
                    raise
            except OSError as exc:
                if retry_count < MAX_UPLOAD_RETRIES:
                    retry_count += 1
                    sleep_seconds = (2**retry_count) + random.uniform(0, 1)
                    log(
                        f"  Transient network error ({exc}); "
                        f"retrying ({retry_count}/{MAX_UPLOAD_RETRIES}) in {sleep_seconds:.1f}s..."
                    )
                    time.sleep(sleep_seconds)
                else:
                    raise
    finally:
        if getattr(media, "_fd", None) is not None:
            media._fd.close()

    video_id = response.get("id")
    if not video_id:
        raise RuntimeError(f"YouTube upload returned no video ID: {response}")

    log(f"YouTube upload complete: https://youtu.be/{video_id}")
    return str(video_id)


def normalize_thumbnail_to_jpeg(
    source_path: Path,
    output_path: Path = LOCAL_THUMB_JPG_PATH,
    max_bytes: int = YOUTUBE_THUMB_MAX_BYTES,
) -> Path:
    """Converts/compresses any PNG/JPG/WebP thumbnail to RGB JPEG (< 1.9 MB) for YT & Meta."""
    with Image.open(source_path) as img:
        rgb = img.convert("RGB")
        width, height = rgb.size

        for quality in (94, 88, 82, 75, 68):
            rgb.save(output_path, format="JPEG", quality=quality, optimize=True)
            if output_path.stat().st_size <= max_bytes:
                return output_path

        # Downscale slightly only if an ultra-dense image still exceeds 1.9 MB at quality 68
        scale = 0.85
        while output_path.stat().st_size > max_bytes and width > 480 and height > 480:
            width = int(width * scale)
            height = int(height * scale)
            resized = rgb.resize((width, height), Image.Resampling.LANCZOS)
            resized.save(output_path, format="JPEG", quality=82, optimize=True)

    return output_path


def wait_for_youtube_processing(
    youtube: Any,
    video_id: str,
    max_wait_seconds: int = 180,
    poll_interval: int = 5,
) -> str:
    """Waits for YouTube transcoding to succeed so thumbnails.set() is never overwritten."""
    log(
        f"Waiting for YouTube transcoding on {video_id} before applying custom thumbnail..."
    )
    deadline = time.monotonic() + max_wait_seconds
    last_status = "unknown"

    while time.monotonic() < deadline:
        try:
            resp = (
                youtube.videos()
                .list(part="processingDetails", id=video_id)
                .execute(num_retries=3)
            )
            items = resp.get("items", [])
            if items:
                proc = items[0].get("processingDetails", {})
                last_status = str(proc.get("processingStatus") or "unknown").lower()
                if last_status == "succeeded":
                    log(f"  YouTube processingStatus='succeeded' for {video_id}.")
                    return last_status
                if last_status in {"failed", "terminated"}:
                    log(f"  WARNING: YouTube processingStatus='{last_status}' for {video_id}.")
                    return last_status
        except Exception as exc:
            log(f"  WARNING: Transient error polling processingDetails ({exc}); continuing...")

        time.sleep(poll_interval)

    log(
        f"  YouTube processing still '{last_status}' after {max_wait_seconds}s; "
        "proceeding with thumbnails.set()."
    )
    return last_status


def _upload_youtube_thumbnail_once(
    youtube: Any,
    video_id: str,
    upload_path: Path,
    mimetype: str,
) -> dict[str, Any]:
    media = MediaFileUpload(str(upload_path), mimetype=mimetype, resumable=False)
    try:
        return (
            youtube.thumbnails()
            .set(
                videoId=video_id,
                media_body=media,
            )
            .execute(num_retries=3)
        )
    finally:
        if getattr(media, "_fd", None) is not None:
            media._fd.close()


def set_custom_thumbnail(
    youtube: Any,
    video_id: str,
    thumb_path: Path,
    source_meta: dict[str, Any],
    is_short: bool = False,
) -> None:
    wait_for_youtube_processing(youtube, video_id)

    upload_path = normalize_thumbnail_to_jpeg(thumb_path)
    size_kb = upload_path.stat().st_size / 1024
    log(
        f"Setting YouTube custom thumbnail from '{source_meta.get('name', thumb_path.name)}' "
        f"({size_kb:.0f} KB JPEG)..."
    )

    try:
        resp = _upload_youtube_thumbnail_once(youtube, video_id, upload_path, "image/jpeg")
        thumb_items = resp.get("items", [{}])
        first_item = thumb_items[0] if thumb_items else {}

        if is_short and "shortsAspectRatio" not in first_item:
            # Give YouTube 6s after transcoding to finalize Short classification, then lock in 9:16 cover
            log("  Re-applying Short thumbnail after 6s to lock in 9:16 shortsAspectRatio...")
            time.sleep(6)
            resp = _upload_youtube_thumbnail_once(youtube, video_id, upload_path, "image/jpeg")
            thumb_items = resp.get("items", [{}])
            first_item = thumb_items[0] if thumb_items else {}

        variants = ", ".join(first_item.keys()) or "default"
        log(f"YouTube custom thumbnail applied successfully (variants: {variants}).")
    except HttpError as exc:
        if is_short:
            log(
                f"WARNING: YouTube rejected custom thumbnail on Short video "
                f"(HTTP {exc.resp.status}); skipping thumbnails.set() gracefully: {exc}"
            )
            return
        if exc.resp.status in RETRIABLE_STATUS_CODES:
            raise
        log(
            f"WARNING: Video uploaded, but custom thumbnail could not be set "
            f"(HTTP {exc.resp.status}): {exc}"
        )


def move_drive_file(
    drive: Any,
    file_meta: dict[str, Any],
    queue_folder_id: str,
    uploaded_folder_id: str,
) -> None:
    file_id = file_meta["id"]
    file_name = file_meta.get("name", file_id)
    parents = file_meta.get("parents") or [queue_folder_id]
    remove_parents = ",".join(parents)

    log(f"Moving '{file_name}' -> UPLOADED_FOLDER_ID...")
    drive.files().update(
        fileId=file_id,
        addParents=uploaded_folder_id,
        removeParents=remove_parents,
        supportsAllDrives=True,
        fields="id, parents",
    ).execute(num_retries=3)


def ensure_tracker_meta_headers(
    sheets: Any,
    spreadsheet_id: str,
    dry_run: bool = False,
) -> None:
    """Ensures Tracker tab has >= 16 columns and M1:P1 headers [IG_Status, FB_Status, IG_Caption, FB_Caption]."""
    meta = (
        sheets.spreadsheets()
        .get(
            spreadsheetId=spreadsheet_id,
            fields="properties(title),sheets(properties(sheetId,title,gridProperties(columnCount)))",
        )
        .execute(num_retries=3)
    )
    sheet_title = meta.get("properties", {}).get("title", spreadsheet_id)

    tracker_props: dict[str, Any] | None = None
    for sheet in meta.get("sheets", []):
        props = sheet.get("properties", {})
        if props.get("title") == "Tracker":
            tracker_props = props
            break

    if tracker_props is None:
        raise RuntimeError(f"Could not find 'Tracker' tab in Google Sheet '{sheet_title}'.")

    col_count = int(tracker_props.get("gridProperties", {}).get("columnCount", 0))
    if col_count < 16:
        needed = 16 - col_count
        if dry_run:
            log(
                f"Verified Google Sheet       : {sheet_title} "
                f"([DRY-RUN] would expand 'Tracker' by {needed} column(s) for M1:P1={META_TRACKER_HEADERS})"
            )
            return
        log(f"Expanding 'Tracker' tab by {needed} column(s) to support M:P...")
        sheets.spreadsheets().batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={
                "requests": [
                    {
                        "appendDimension": {
                            "sheetId": tracker_props["sheetId"],
                            "dimension": "COLUMNS",
                            "length": needed,
                        }
                    }
                ]
            },
        ).execute(num_retries=3)

    header_resp = (
        sheets.spreadsheets()
        .values()
        .get(spreadsheetId=spreadsheet_id, range="Tracker!M1:P1")
        .execute(num_retries=3)
    )
    existing_row = header_resp.get("values", [[]])[0] if header_resp.get("values") else []
    normalized = [str(c).strip() for c in existing_row[:4]]

    if normalized != META_TRACKER_HEADERS:
        if dry_run:
            log(
                f"Verified Google Sheet       : {sheet_title} "
                f"([DRY-RUN] would set Tracker!M1:P1 -> {META_TRACKER_HEADERS})"
            )
        else:
            log(f"Setting Tracker!M1:P1 headers -> {META_TRACKER_HEADERS}")
            sheets.spreadsheets().values().update(
                spreadsheetId=spreadsheet_id,
                range="Tracker!M1:P1",
                valueInputOption="RAW",
                body={"values": [META_TRACKER_HEADERS]},
            ).execute(num_retries=3)
    elif dry_run:
        log(
            f"Verified Google Sheet       : {sheet_title} "
            f"(Tracker!M1:P1 = {META_TRACKER_HEADERS})"
        )


def update_tracker_status(
    sheets: Any,
    spreadsheet_id: str,
    row_number: int,
    status_value: str,
) -> None:
    cell_range = f"Tracker!H{row_number}"
    log(f"Updating {cell_range} -> '{status_value}'")
    sheets.spreadsheets().values().update(
        spreadsheetId=spreadsheet_id,
        range=cell_range,
        valueInputOption="RAW",
        body={"values": [[status_value]]},
    ).execute(num_retries=3)


def update_tracker_meta_status(
    sheets: Any,
    spreadsheet_id: str,
    row_number: int,
    ig_status: str,
    fb_status: str,
) -> None:
    cell_range = f"Tracker!M{row_number}:N{row_number}"
    log(f"Updating {cell_range} -> IG='{ig_status}', FB='{fb_status}'")
    sheets.spreadsheets().values().update(
        spreadsheetId=spreadsheet_id,
        range=cell_range,
        valueInputOption="RAW",
        body={"values": [[ig_status, fb_status]]},
    ).execute(num_retries=3)


def _summarize_error(exc: Exception, max_len: int = 120) -> str:
    msg = re.sub(r"\s+", " ", str(exc)).strip()
    return (msg[: max_len - 1] + "…") if len(msg) > max_len else msg


def cross_post_short_to_meta(
    drive: Any,
    drive_file_id: str,
    local_video_path: Path,
    title: str,
    tags: list[str] | None = None,
    raw_ig_caption: str = "",
    raw_fb_caption: str = "",
    thumb_meta: dict[str, Any] | None = None,
    local_thumb_jpeg_path: Path | None = None,
    queue_folder_id: str | None = None,
) -> tuple[str, str]:
    """Cross-posts a 9:16 Short + custom cover thumbnail to Instagram & Facebook Reels."""
    load_dotenv()
    if not os.environ.get("META_ACCESS_TOKEN", "").strip():
        log("WARNING: META_ACCESS_TOKEN is not set; skipping Instagram & Facebook Reels.")
        return "Skipped (No META_ACCESS_TOKEN)", "Skipped (No META_ACCESS_TOKEN)"

    ig_caption = meta_uploader.build_instagram_caption(
        ig_caption=raw_ig_caption,
        title=title,
        tags=tags,
    )
    fb_caption = meta_uploader.build_facebook_caption(
        fb_caption=raw_fb_caption,
        title=title,
    )
    log(
        f"Prepared IG Caption ({'Tracker!O' if raw_ig_caption.strip() else 'auto-fallback'}, "
        f"{len(ig_caption)} chars)"
    )
    log(
        f"Prepared FB Caption ({'Tracker!P' if raw_fb_caption.strip() else 'auto-fallback'}, "
        f"{len(fb_caption)} chars)"
    )

    try:
        account = meta_uploader.discover_meta_accounts()
        log(
            f"Meta targets discovered: Facebook Page '{account.fb_page_name}' "
            f"({account.fb_page_id}) & Instagram @{account.ig_username} ({account.ig_user_id})"
        )
    except Exception as exc:
        err = _summarize_error(exc)
        log(f"WARNING: Meta account discovery failed; skipping Reels cross-post: {exc}")
        return f"Failed ({err})", f"Failed ({err})"

    cover_drive_id = thumb_meta.get("id") if thumb_meta else None
    cover_name = (thumb_meta.get("name") or "").lower() if thumb_meta else ""
    cover_mime = (thumb_meta.get("mimeType") or "").lower() if thumb_meta else ""
    cover_is_jpeg = bool(
        cover_drive_id and (cover_mime == "image/jpeg" or cover_name.endswith((".jpg", ".jpeg")))
    )

    try:
        ig_url = meta_uploader.upload_instagram_reel(
            drive_service=drive,
            drive_file_id=drive_file_id,
            caption=ig_caption,
            account=account,
            cover_drive_file_id=cover_drive_id,
            cover_is_jpeg=cover_is_jpeg,
            local_cover_jpeg_path=local_thumb_jpeg_path,
            temp_drive_folder_id=queue_folder_id,
        )
        ig_status = f"Uploaded ({ig_url})"
    except Exception as exc:
        log(f"WARNING: Instagram Reel cross-post failed (YouTube upload unaffected): {exc}")
        ig_status = f"Failed ({_summarize_error(exc)})"

    try:
        fb_url = meta_uploader.upload_facebook_reel(
            local_mp4_path=local_video_path,
            caption=fb_caption,
            account=account,
            local_thumb_path=local_thumb_jpeg_path,
        )
        fb_status = f"Uploaded ({fb_url})"
    except Exception as exc:
        log(f"WARNING: Facebook Reel cross-post failed (YouTube upload unaffected): {exc}")
        fb_status = f"Failed ({_summarize_error(exc)})"

    return ig_status, fb_status


def verify_authenticated_channel(youtube: Any) -> tuple[str, str]:
    response = youtube.channels().list(part="snippet", mine=True).execute(num_retries=3)
    items = response.get("items", [])
    if not items:
        raise RuntimeError(
            "No YouTube channel is linked to TOKEN_JSON. "
            "Re-run auth_once.py and select the CHRONOATLAS Brand Account."
        )
    channel = items[0]
    title = channel.get("snippet", {}).get("title", "<unknown>")
    channel_id = channel.get("id", "<unknown>")
    log(f"Verified YouTube Channel    : {title} ({channel_id})")
    return title, channel_id


def run_dry_run(
    config: Config,
    youtube: Any,
    drive: Any,
    sheets: Any,
) -> int:
    """Verifies YouTube, Google Drive, Google Sheets, Facebook Page, and Instagram Account."""
    log("=== CHRONOATLAS Multi-Platform Dry-Run Verification ===")
    yt_title, yt_id = verify_authenticated_channel(youtube)

    queue_meta = (
        drive.files()
        .get(fileId=config.queue_folder_id, supportsAllDrives=True, fields="id,name")
        .execute(num_retries=3)
    )
    uploaded_meta = (
        drive.files()
        .get(fileId=config.uploaded_folder_id, supportsAllDrives=True, fields="id,name")
        .execute(num_retries=3)
    )
    queue_files = list_folder_files(drive, config.queue_folder_id)
    uploaded_files = list_folder_files(drive, config.uploaded_folder_id)
    log(
        f"Verified Google Drive Queue : {queue_meta.get('name')} "
        f"({config.queue_folder_id}, {len(queue_files)} file(s))"
    )
    log(
        f"Verified Google Drive Arch. : {uploaded_meta.get('name')} "
        f"({config.uploaded_folder_id}, {len(uploaded_files)} file(s))"
    )

    ensure_tracker_meta_headers(sheets, config.tracker_sheet_id, dry_run=True)
    long_enabled = allow_long_videos()
    log(
        f"Long Video Posting          : "
        f"{'ENABLED' if long_enabled else 'DISABLED (Shorts only)'}"
    )
    ready_row = find_first_ready_row(sheets, config.tracker_sheet_id)
    if ready_row:
        short_flag = is_short_video(ready_row.chosen_length, ready_row.filename)
        if short_flag:
            platforms = "YouTube + Instagram Reels + Facebook Reels"
        elif long_enabled:
            platforms = "YouTube only (16:9 Long)"
        else:
            platforms = "Skipped (Long video posting disabled)"
        log(
            f"Next Ready Row Preview      : Row {ready_row.row_number} "
            f"('{ready_row.filename}' -> {platforms})"
        )
    else:
        log("Next Ready Row Preview      : <none currently marked 'Ready'>")

    meta_account = meta_uploader.verify_meta_connection()

    print("\n=== Discovered & Verified Platform IDs ===")
    print(f"YOUTUBE_CHANNEL_NAME={yt_title}")
    print(f"YOUTUBE_CHANNEL_ID={yt_id}")
    print(f"FB_PAGE_NAME={meta_account.fb_page_name}")
    print(f"FB_PAGE_ID={meta_account.fb_page_id}")
    print(f"IG_USERNAME={meta_account.ig_username}")
    print(f"IG_USER_ID={meta_account.ig_user_id}")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Upload queued CHRONOATLAS videos from Google Drive to YouTube, Facebook Reels, and Instagram Reels."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Verify YouTube, Google Drive, Google Sheets, Facebook Page, and Instagram Account without uploading.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    config = load_config()
    creds = get_credentials(config)

    youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)
    drive = build("drive", "v3", credentials=creds, cache_discovery=False)
    sheets = build("sheets", "v4", credentials=creds, cache_discovery=False)

    if args.dry_run:
        return run_dry_run(config, youtube, drive, sheets)

    verify_authenticated_channel(youtube)
    ensure_tracker_meta_headers(sheets, config.tracker_sheet_id, dry_run=False)

    ready_rows = find_ready_rows(sheets, config.tracker_sheet_id)
    if not ready_rows:
        log("No rows with Status == 'Ready' found in Tracker!A2:P. Nothing to upload.")
        return 0

    queue_files = list_folder_files(drive, config.queue_folder_id)
    candidate = select_next_uploadable_candidate(ready_rows, queue_files)
    if candidate is None:
        has_any_short = any(is_short_video(r.chosen_length, r.filename) for r in ready_rows)
        if not allow_long_videos() and not has_any_short:
            log(
                f"Found {len(ready_rows)} Ready row(s) in Tracker, but all are Long videos "
                "and Long video posting is disabled. Nothing to upload."
            )
        else:
            log(
                f"Found {len(ready_rows)} Ready row(s) in Tracker, but uploadable Short media files "
                "are still rendering/uploading to Google Drive. Will auto-retry on the next 20m cron tick."
            )
        return 0

    ready_row, video_meta, matching_thumbs = candidate

    if not should_proceed_for_scheduled_slot(
        sheets,
        youtube,
        config.tracker_sheet_id,
        candidate_row=ready_row,
    ):
        return 0

    is_short = is_short_video(ready_row.chosen_length, ready_row.filename)
    if not is_short and not allow_long_videos():
        log(
            f"Skipping Tracker row {ready_row.row_number} ('{ready_row.filename}') [LONG]: "
            "Long video posting is disabled."
        )
        return 0
    log(
        f"Selected Tracker row {ready_row.row_number} "
        f"[{'SHORT' if is_short else 'LONG'}]: "
        f"Filename='{ready_row.filename}', Chosen_Length='{ready_row.chosen_length}', "
        f"Topic='{ready_row.topic}'"
    )

    fallback_title = ready_row.topic or Path(ready_row.filename).stem
    clean_title = extract_clean_title(ready_row.raw_title, fallback=fallback_title)
    clean_description = sanitize_description(ready_row.description, is_short=is_short)
    tags = parse_tags(ready_row.raw_tags, is_short=is_short)

    log(f"Prepared Title ({len(clean_title)} chars): {clean_title}")
    log(f"Prepared Tags ({len(tags)}): {', '.join(tags) if tags else '<none>'}")

    log(
        f"Matched video '{video_meta['name']}' and "
        f"{len(matching_thumbs)} thumbnail(s): "
        f"{', '.join(t['name'] for t in matching_thumbs) if matching_thumbs else '<none>'}"
    )

    local_video_path = BASE_DIR / Path(video_meta["name"]).name
    tracker_updated = False

    try:
        download_drive_file(drive, video_meta, local_video_path)

        first_thumb_meta: dict[str, Any] | None = None
        normalized_thumb_path: Path | None = None
        if matching_thumbs:
            first_thumb_meta = matching_thumbs[0]
            download_drive_file(drive, first_thumb_meta, LOCAL_THUMB_PATH)
            normalized_thumb_path = normalize_thumbnail_to_jpeg(LOCAL_THUMB_PATH)
        else:
            log(
                f"WARNING: No matching thumbnail image found in QUEUE_FOLDER_ID for "
                f"'{video_meta['name']}'. Proceeding without custom thumbnail."
            )

        video_id = upload_video_to_youtube(
            youtube=youtube,
            video_path=local_video_path,
            title=clean_title,
            description=clean_description,
            tags=tags,
        )
        youtube_url = f"https://youtu.be/{video_id}"
        uploaded_status = f"Uploaded ({youtube_url})"
        ig_status = "Skipped (16:9 Long)"
        fb_status = "Skipped (16:9 Long)"

        try:
            if first_thumb_meta is not None and LOCAL_THUMB_PATH.is_file():
                set_custom_thumbnail(
                    youtube,
                    video_id,
                    LOCAL_THUMB_PATH,
                    first_thumb_meta,
                    is_short=is_short,
                )

            if is_short:
                ig_status, fb_status = cross_post_short_to_meta(
                    drive=drive,
                    drive_file_id=video_meta["id"],
                    local_video_path=local_video_path,
                    title=clean_title,
                    tags=tags,
                    raw_ig_caption=ready_row.ig_caption,
                    raw_fb_caption=ready_row.fb_caption,
                    thumb_meta=first_thumb_meta,
                    local_thumb_jpeg_path=normalized_thumb_path,
                    queue_folder_id=config.queue_folder_id,
                )
            else:
                log("16:9 Long-format documentary detected; skipping Instagram & Facebook Reels.")

            for file_meta in [video_meta, *matching_thumbs]:
                move_drive_file(
                    drive=drive,
                    file_meta=file_meta,
                    queue_folder_id=config.queue_folder_id,
                    uploaded_folder_id=config.uploaded_folder_id,
                )
        finally:
            # Always record the uploaded YouTube URL once videos.insert succeeds so
            # subsequent daily runs never duplicate-upload the same video.
            update_tracker_status(
                sheets=sheets,
                spreadsheet_id=config.tracker_sheet_id,
                row_number=ready_row.row_number,
                status_value=uploaded_status,
            )
            try:
                update_tracker_meta_status(
                    sheets=sheets,
                    spreadsheet_id=config.tracker_sheet_id,
                    row_number=ready_row.row_number,
                    ig_status=ig_status,
                    fb_status=fb_status,
                )
            except Exception as meta_sheet_exc:
                log(
                    f"WARNING: Could not update Tracker!M{ready_row.row_number}:N{ready_row.row_number}: "
                    f"{meta_sheet_exc}"
                )
            tracker_updated = True

        log(f"Pipeline completed successfully for row {ready_row.row_number}: {youtube_url}")
        return 0

    finally:
        for temp_path in (local_video_path, LOCAL_THUMB_PATH, LOCAL_THUMB_JPG_PATH):
            if temp_path.is_file():
                try:
                    temp_path.unlink()
                except OSError as exc:
                    log(f"WARNING: Could not remove temporary file {temp_path.name}: {exc}")
        if tracker_updated:
            log("Temporary local media files cleaned up.")


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        log(f"ERROR: {exc}")
        raise SystemExit(1) from exc
