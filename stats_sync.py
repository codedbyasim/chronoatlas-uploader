#!/usr/bin/env python3
"""Daily YouTube performance feedback loop for CHRONOATLAS.

Workflow:
1. Loads TOKEN_JSON and TRACKER_SHEET_ID from .env (local) or environment variables
   (GitHub Actions) and auto-refreshes OAuth credentials if expired.
2. Ensures Tracker!I1:L1 has headers: Views, Likes, Comments, Performance
   (expanding grid columns automatically if Tracker has fewer than 12 columns).
3. Scans Tracker!A2:H for rows whose Status contains a YouTube URL
   (youtu.be/, youtube.com/watch?v=, or youtube.com/shorts/), extracts video IDs,
   and fetches live statistics + snippet.publishedAt in batches of 50.
4. Computes median views across videos older than 48 hours and classifies each video:
   - NEW (<48h) : published < 48 hours ago
   - WINNER     : views >= 1.5x median
   - AVERAGE    : 0.7x median <= views < 1.5x median
   - LOW        : views < 0.7x median
5. Writes Views, Likes, Comments, Performance back to Tracker!I{row}:L{row}
   (or previews changes without writing when --dry-run is passed).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/spreadsheets",
]

STATS_HEADERS = ["Views", "Likes", "Comments", "Performance"]
YOUTUBE_BATCH_SIZE = 50
MATURE_AGE = timedelta(hours=48)

BASE_DIR = Path(__file__).resolve().parent

_YOUTUBE_ID_PATTERNS = (
    re.compile(r"(?:https?://)?(?:www\.)?youtu\.be/([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])"),
    re.compile(
        r"(?:https?://)?(?:www\.|m\.)?youtube\.com/watch\?(?:[^#\s)]*&)?v=([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])"
    ),
    re.compile(
        r"(?:https?://)?(?:www\.|m\.)?youtube\.com/shorts/([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])"
    ),
)


@dataclass
class StatsConfig:
    token_info: dict[str, Any]
    local_token_path: Path | None
    tracker_sheet_id: str


@dataclass
class TrackedVideoRow:
    row_number: int
    filename: str
    video_id: str


@dataclass
class VideoMetrics:
    video_id: str
    views: int
    likes: int
    comments: int
    published_at: datetime


def log(message: str) -> None:
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    print(f"[{timestamp}] {message}", flush=True)


def extract_resource_id(raw_value: str) -> str:
    value = raw_value.strip().strip("\"'")
    if value.startswith(("http://", "https://")):
        match = re.search(r"/spreadsheets/d/([a-zA-Z0-9_-]+)", value)
        if match:
            return match.group(1)
    return value


def load_stats_config() -> StatsConfig:
    load_dotenv()

    raw_token = os.environ.get("TOKEN_JSON", "").strip()
    tracker_sheet_id = extract_resource_id(os.environ.get("TRACKER_SHEET_ID", ""))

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

    if missing:
        raise EnvironmentError(
            f"Missing required configuration variable(s): {', '.join(missing)}"
        )

    return StatsConfig(
        token_info=token_info,  # type: ignore[arg-type]
        local_token_path=local_token_path,
        tracker_sheet_id=tracker_sheet_id,
    )


def get_credentials(config: StatsConfig) -> Credentials:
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


def extract_youtube_video_id(status_text: str) -> str | None:
    """Extracts an 11-char YouTube video ID from Status cells containing a YouTube URL."""
    if not status_text:
        return None
    for pattern in _YOUTUBE_ID_PATTERNS:
        match = pattern.search(status_text)
        if match:
            return match.group(1)
    return None


def parse_published_at(iso_value: str) -> datetime:
    cleaned = iso_value.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def compute_median_mature_views(
    metrics_list: list[VideoMetrics],
    now_utc: datetime,
) -> float | None:
    """Calculates median views across videos published at least 48 hours ago."""
    mature_views = [
        m.views
        for m in metrics_list
        if (now_utc - m.published_at) >= MATURE_AGE
    ]
    if not mature_views:
        return None
    return float(statistics.median(mature_views))


def classify_performance(
    views: int,
    published_at: datetime,
    median_views: float | None,
    now_utc: datetime,
) -> str:
    """Labels video performance relative to the channel's >=48h median views."""
    if (now_utc - published_at) < MATURE_AGE:
        return "NEW (<48h)"

    if median_views is None:
        return "NEW (<48h)"

    if median_views == 0:
        return "WINNER" if views > 0 else "AVERAGE"

    if views >= 1.5 * median_views:
        return "WINNER"
    if views < 0.7 * median_views:
        return "LOW"
    return "AVERAGE"


def ensure_tracker_stats_headers(
    sheets: Any,
    spreadsheet_id: str,
    dry_run: bool = False,
) -> None:
    """Ensures Tracker tab has >= 12 columns and I1:L1 headers [Views, Likes, Comments, Performance]."""
    meta = (
        sheets.spreadsheets()
        .get(
            spreadsheetId=spreadsheet_id,
            fields="sheets(properties(sheetId,title,gridProperties(columnCount)))",
        )
        .execute(num_retries=3)
    )

    tracker_props: dict[str, Any] | None = None
    for sheet in meta.get("sheets", []):
        props = sheet.get("properties", {})
        if props.get("title") == "Tracker":
            tracker_props = props
            break

    if tracker_props is None:
        raise RuntimeError("Could not find 'Tracker' tab in TRACKER_SHEET_ID.")

    col_count = int(tracker_props.get("gridProperties", {}).get("columnCount", 0))
    if col_count < 12:
        needed = 12 - col_count
        if dry_run:
            log(f"[DRY-RUN] Would expand 'Tracker' grid by {needed} column(s) to reach column L.")
            log(f"[DRY-RUN] Would set Tracker!I1:L1 headers -> {STATS_HEADERS}")
            return
        log(f"Expanding 'Tracker' tab by {needed} column(s) to support I:L...")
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
        .get(spreadsheetId=spreadsheet_id, range="Tracker!I1:L1")
        .execute(num_retries=3)
    )
    existing_row = header_resp.get("values", [[]])[0] if header_resp.get("values") else []
    normalized = [str(c).strip() for c in existing_row[:4]]

    if normalized != STATS_HEADERS:
        if dry_run:
            log(
                f"[DRY-RUN] Would update Tracker!I1:L1 headers from "
                f"{normalized or '<empty>'} -> {STATS_HEADERS}"
            )
        else:
            log(f"Setting Tracker!I1:L1 headers -> {STATS_HEADERS}")
            sheets.spreadsheets().values().update(
                spreadsheetId=spreadsheet_id,
                range="Tracker!I1:L1",
                valueInputOption="RAW",
                body={"values": [STATS_HEADERS]},
            ).execute(num_retries=3)
    else:
        log("Verified Tracker!I1:L1 headers: Views | Likes | Comments | Performance")


def scan_uploaded_rows(sheets: Any, spreadsheet_id: str) -> list[TrackedVideoRow]:
    response = (
        sheets.spreadsheets()
        .values()
        .get(spreadsheetId=spreadsheet_id, range="Tracker!A2:H")
        .execute(num_retries=3)
    )
    rows: list[list[Any]] = response.get("values", [])
    tracked: list[TrackedVideoRow] = []

    for row_number, row in enumerate(rows, start=2):
        padded = [str(cell) for cell in row[:8]] + [""] * max(0, 8 - len(row))
        filename = padded[1].strip()
        status = padded[7].strip()
        video_id = extract_youtube_video_id(status)
        if video_id:
            tracked.append(
                TrackedVideoRow(
                    row_number=row_number,
                    filename=filename,
                    video_id=video_id,
                )
            )

    return tracked


def fetch_youtube_metrics(
    youtube: Any,
    video_ids: list[str],
) -> dict[str, VideoMetrics]:
    """Fetches statistics + snippet.publishedAt in batches of 50 video IDs."""
    unique_ids = list(dict.fromkeys(video_ids))
    metrics_by_id: dict[str, VideoMetrics] = {}

    for start in range(0, len(unique_ids), YOUTUBE_BATCH_SIZE):
        batch = unique_ids[start : start + YOUTUBE_BATCH_SIZE]
        response = (
            youtube.videos()
            .list(
                part="statistics,snippet",
                id=",".join(batch),
                maxResults=YOUTUBE_BATCH_SIZE,
            )
            .execute(num_retries=3)
        )

        for item in response.get("items", []):
            vid = item.get("id")
            snippet = item.get("snippet", {})
            stats = item.get("statistics", {})
            published_raw = snippet.get("publishedAt")
            if not vid or not published_raw:
                continue

            metrics_by_id[vid] = VideoMetrics(
                video_id=vid,
                views=int(stats.get("viewCount", 0) or 0),
                likes=int(stats.get("likeCount", 0) or 0),
                comments=int(stats.get("commentCount", 0) or 0),
                published_at=parse_published_at(published_raw),
            )

    return metrics_by_id


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Sync YouTube Views, Likes, Comments, and Performance labels to Tracker!I:L."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview header and row updates without writing to the Google Sheet.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    config = load_stats_config()
    creds = get_credentials(config)

    youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)
    sheets = build("sheets", "v4", credentials=creds, cache_discovery=False)

    ensure_tracker_stats_headers(
        sheets=sheets,
        spreadsheet_id=config.tracker_sheet_id,
        dry_run=args.dry_run,
    )

    tracked_rows = scan_uploaded_rows(sheets, config.tracker_sheet_id)
    if not tracked_rows:
        log("No rows with YouTube URLs found in Tracker!A2:H. Nothing to sync.")
        return 0

    log(f"Found {len(tracked_rows)} row(s) with YouTube URLs in Tracker!A2:H.")
    metrics_by_id = fetch_youtube_metrics(
        youtube=youtube,
        video_ids=[row.video_id for row in tracked_rows],
    )

    now_utc = datetime.now(timezone.utc)
    # Compute median across unique videos older than 48 hours
    median_views = compute_median_mature_views(list(metrics_by_id.values()), now_utc)
    if median_views is not None:
        log(
            f"Channel >=48h median views: {median_views:.1f} "
            f"(WINNER >= {1.5 * median_views:.1f}, LOW < {0.7 * median_views:.1f})"
        )
    else:
        log("No videos older than 48 hours yet; all active videos will be labeled 'NEW (<48h)'.")

    batch_updates: list[dict[str, Any]] = []
    for row in tracked_rows:
        metrics = metrics_by_id.get(row.video_id)
        if metrics is None:
            log(
                f"WARNING: Video ID '{row.video_id}' (row {row.row_number}) not returned by "
                "YouTube API (deleted or inaccessible); skipping."
            )
            continue

        label = classify_performance(
            views=metrics.views,
            published_at=metrics.published_at,
            median_views=median_views,
            now_utc=now_utc,
        )
        row_values = [metrics.views, metrics.likes, metrics.comments, label]
        target_range = f"Tracker!I{row.row_number}:L{row.row_number}"
        batch_updates.append({"range": target_range, "values": [row_values]})

        prefix = "[DRY-RUN] " if args.dry_run else ""
        log(
            f"{prefix}Row {row.row_number} ({row.video_id}): "
            f"Views={metrics.views}, Likes={metrics.likes}, "
            f"Comments={metrics.comments}, Performance='{label}'"
        )

    if not batch_updates:
        log("No valid video metrics to write.")
        return 0

    if args.dry_run:
        log(f"[DRY-RUN] Preview complete. {len(batch_updates)} row(s) would be updated.")
        return 0

    sheets.spreadsheets().values().batchUpdate(
        spreadsheetId=config.tracker_sheet_id,
        body={
            "valueInputOption": "RAW",
            "data": batch_updates,
        },
    ).execute(num_retries=3)

    log(f"Successfully updated stats for {len(batch_updates)} row(s) in Tracker!I:L.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        log(f"ERROR: {exc}")
        raise SystemExit(1) from exc
