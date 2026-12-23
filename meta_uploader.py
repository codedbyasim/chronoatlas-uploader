#!/usr/bin/env python3
"""Meta Graph API v21.0 Reels uploader for CHRONOATLAS (Facebook Page + Instagram).

Capabilities:
1. Auto-discovers FB_PAGE_ID, Page Access Token, and IG_USER_ID from META_ACCESS_TOKEN
   via GET /v21.0/me/accounts?fields=id,name,access_token,instagram_business_account
   whenever FB_PAGE_ID or IG_USER_ID are not explicitly set.
2. Publishes 9:16 Shorts to Facebook Page Reels via the official 3-step Reels API:
   start -> binary upload to rupload.facebook.com -> finish (video_state=PUBLISHED).
3. Publishes 9:16 Shorts to Instagram Reels via the official Instagram Graph API:
   temporary public Google Drive direct-download URL -> POST /{ig_user_id}/media
   (media_type=REELS) -> poll status_code until FINISHED -> POST /{ig_user_id}/media_publish,
   with guaranteed cleanup of the temporary public Drive permission in a finally block.
4. Supports `python meta_uploader.py --check` (or `--dry-run`) to verify META_ACCESS_TOKEN
   and print the linked Facebook Page and Instagram Business Account without posting.
"""

from __future__ import annotations

import argparse
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv
from googleapiclient.http import MediaFileUpload

GRAPH_API_VERSION = "v21.0"
GRAPH_BASE_URL = f"https://graph.facebook.com/{GRAPH_API_VERSION}"
RUPLOAD_BASE_URL = f"https://rupload.facebook.com/video-upload/{GRAPH_API_VERSION}"

IG_CAPTION_MAX_CHARS = 2200
IG_POLL_INTERVAL_SECONDS = 5
IG_MAX_POLL_ATTEMPTS = 60  # Up to 5 minutes for Meta video transcoding
HTTP_TIMEOUT_SECONDS = 60
UPLOAD_TIMEOUT_SECONDS = 300


@dataclass
class MetaAccountInfo:
    user_access_token: str
    page_access_token: str
    fb_page_id: str
    fb_page_name: str
    ig_user_id: str
    ig_username: str


def log(message: str) -> None:
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    print(f"[{timestamp}] {message}", flush=True)


def _format_graph_error(response: requests.Response) -> str:
    try:
        payload = response.json()
        err = payload.get("error", {})
        if isinstance(err, dict) and err.get("message"):
            code = err.get("code", response.status_code)
            subcode = err.get("error_subcode")
            sub = f"/{subcode}" if subcode else ""
            return f"Graph API error ({code}{sub}): {err['message']}"
        return f"HTTP {response.status_code}: {payload}"
    except ValueError:
        return f"HTTP {response.status_code}: {response.text[:300]}"


def _graph_request(
    method: str,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
    files: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    content: bytes | Any = None,
    timeout: int = HTTP_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    request_data = content if content is not None else data
    response = requests.request(
        method=method,
        url=url,
        params=params,
        data=request_data,
        files=files,
        headers=headers,
        timeout=timeout,
    )
    if not response.ok:
        raise RuntimeError(_format_graph_error(response))
    try:
        return response.json()
    except ValueError as exc:
        raise RuntimeError(
            f"Non-JSON response from Meta endpoint {url}: {response.text[:200]}"
        ) from exc


_SHORTS_HASHTAG_RE = re.compile(r"(?<!\w)#(?:yt)?shorts?\b", re.IGNORECASE)
_TIMESTAMP_LINE_RE = re.compile(
    r"^\s*(?:[\-*•‣▪]\s*)?(?:\[|\()?\d{1,2}:\d{2}(?::\d{2})?(?:\]|\))?\s*(?:[\-–—:|]\s*|\s+).+$"
)
_INLINE_TIMESTAMP_RE = re.compile(r"(?:\[|\()?\b\d{1,2}:\d{2}(?::\d{2})?\b(?:\]|\))?")
_SKIP_META_TAGS = {"shorts", "short", "ytshorts", "youtubeshorts", "youtube"}


def strip_youtube_artifacts(text: str, strip_timestamps: bool = True) -> str:
    """Strips #Shorts hashtags and optional YouTube timestamps/chapter lines."""
    lines: list[str] = []
    for raw_line in text.splitlines():
        if strip_timestamps and _TIMESTAMP_LINE_RE.match(raw_line):
            continue
        cleaned_line = _SHORTS_HASHTAG_RE.sub("", raw_line)
        if strip_timestamps:
            cleaned_line = _INLINE_TIMESTAMP_RE.sub("", cleaned_line)
        # Clean dangling separators left behind after stripping #Shorts (e.g. "Title | ")
        cleaned_line = re.sub(r"\s+[|\-–—:]+\s*$", "", cleaned_line)
        cleaned_line = re.sub(r"[ \t]{2,}", " ", cleaned_line).strip()
        lines.append(cleaned_line)

    result = "\n".join(lines)
    result = re.sub(r"\n{3,}", "\n\n", result).strip()
    return result


def _tag_to_hashtag(tag: str) -> str:
    cleaned = tag.strip().lstrip("#")
    words = re.findall(r"[A-Za-z0-9]+", cleaned)
    if not words:
        return ""
    if len(words) == 1:
        return f"#{words[0]}"
    return "#" + "".join(w[:1].upper() + w[1:] for w in words)


def _select_top_hashtags(tags: list[str] | None, max_tags: int = 8) -> list[str]:
    hashtags: list[str] = []
    seen: set[str] = set()

    for raw_tag in tags or []:
        norm = re.sub(r"[^a-z0-9]", "", raw_tag.lower())
        if not norm or norm in _SKIP_META_TAGS:
            continue
        hashtag = _tag_to_hashtag(raw_tag)
        if not hashtag:
            continue
        key = hashtag.lower()
        if key in seen:
            continue
        seen.add(key)
        hashtags.append(hashtag)
        if len(hashtags) >= max_tags:
            break

    if not hashtags:
        hashtags = ["#ChronoAtlas", "#History", "#HistoricalMap"]
    return hashtags


def _cap_caption(text: str, max_chars: int = IG_CAPTION_MAX_CHARS) -> str:
    cleaned = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(cleaned) > max_chars:
        cleaned = cleaned[: max_chars - 1].rstrip() + "…"
    return cleaned


def build_instagram_caption(
    ig_caption: str,
    title: str,
    tags: list[str] | None = None,
) -> str:
    """Uses IG_Caption (col O) if provided; else builds Title + top hashtags (no #Shorts/timestamps)."""
    if ig_caption and ig_caption.strip():
        return _cap_caption(ig_caption.strip())

    clean_title = strip_youtube_artifacts(title, strip_timestamps=True) or "ChronoAtlas History"
    hashtags = _select_top_hashtags(tags, max_tags=8)
    return _cap_caption(f"{clean_title}\n\n{' '.join(hashtags)}")


def build_facebook_caption(
    fb_caption: str,
    title: str,
) -> str:
    """Uses FB_Caption (col P) if provided; else builds Title + engagement prompt (no #Shorts)."""
    if fb_caption and fb_caption.strip():
        return _cap_caption(fb_caption.strip())

    clean_title = strip_youtube_artifacts(title, strip_timestamps=False) or "ChronoAtlas History"
    engagement_prompt = (
        "Which historical empire or turning point should ChronoAtlas map next? "
        "Share your thoughts in the comments!"
    )
    return _cap_caption(f"{clean_title}\n\n{engagement_prompt}")


def build_reel_caption(title: str, description: str) -> str:
    """Backwards-compatible generic Reel caption builder."""
    clean_title = strip_youtube_artifacts(title, strip_timestamps=True)
    clean_desc = strip_youtube_artifacts(description, strip_timestamps=True)

    if clean_title and clean_desc:
        if clean_desc.lower().startswith(clean_title.lower()):
            combined = clean_desc
        else:
            combined = f"{clean_title}\n\n{clean_desc}"
    else:
        combined = clean_title or clean_desc

    return _cap_caption(combined)


def discover_meta_accounts(
    meta_access_token: str | None = None,
    fb_page_id: str | None = None,
    ig_user_id: str | None = None,
) -> MetaAccountInfo:
    """Resolves FB_PAGE_ID, Page Access Token, and IG_USER_ID from META_ACCESS_TOKEN."""
    load_dotenv()

    token = (meta_access_token or os.environ.get("META_ACCESS_TOKEN", "")).strip().strip("\"'")
    if not token:
        raise EnvironmentError("Missing required environment variable: META_ACCESS_TOKEN")

    configured_page_id = (fb_page_id or os.environ.get("FB_PAGE_ID", "")).strip()
    configured_ig_id = (ig_user_id or os.environ.get("IG_USER_ID", "")).strip()

    accounts_payload = _graph_request(
        "GET",
        f"{GRAPH_BASE_URL}/me/accounts",
        params={
            "fields": "id,name,access_token,instagram_business_account{id,username,name}",
            "access_token": token,
        },
    )
    pages: list[dict[str, Any]] = accounts_payload.get("data", [])

    selected_page: dict[str, Any] | None = None
    if configured_page_id:
        for page in pages:
            if str(page.get("id")) == configured_page_id:
                selected_page = page
                break
        if selected_page is None:
            # Fallback in case META_ACCESS_TOKEN is already a Page Access Token
            selected_page = _graph_request(
                "GET",
                f"{GRAPH_BASE_URL}/{configured_page_id}",
                params={
                    "fields": "id,name,access_token,instagram_business_account{id,username,name}",
                    "access_token": token,
                },
            )
    else:
        for page in pages:
            if page.get("instagram_business_account"):
                selected_page = page
                break
        if selected_page is None and pages:
            selected_page = pages[0]

    if selected_page is None:
        raise RuntimeError(
            "No Facebook Page found via /me/accounts for META_ACCESS_TOKEN. "
            "Verify pages_show_list and pages_manage_posts permissions."
        )

    resolved_page_id = str(selected_page.get("id") or "").strip()
    resolved_page_name = str(selected_page.get("name") or "<unknown>").strip()
    page_token = str(selected_page.get("access_token") or token).strip()

    ig_obj = selected_page.get("instagram_business_account") or {}
    resolved_ig_id = configured_ig_id or str(ig_obj.get("id") or "").strip()
    resolved_ig_username = str(ig_obj.get("username") or "").strip()

    if not resolved_ig_id:
        raise RuntimeError(
            f"Facebook Page '{resolved_page_name}' ({resolved_page_id}) does not have a "
            "linked Instagram Business Account (and IG_USER_ID was not set)."
        )

    if not resolved_ig_username:
        ig_meta = _graph_request(
            "GET",
            f"{GRAPH_BASE_URL}/{resolved_ig_id}",
            params={
                "fields": "id,username,name",
                "access_token": page_token,
            },
        )
        resolved_ig_username = str(ig_meta.get("username") or "<unknown>").strip()

    return MetaAccountInfo(
        user_access_token=token,
        page_access_token=page_token,
        fb_page_id=resolved_page_id,
        fb_page_name=resolved_page_name,
        ig_user_id=resolved_ig_id,
        ig_username=resolved_ig_username,
    )


def set_facebook_reel_thumbnail(
    video_id: str,
    local_thumb_path: str | Path,
    page_access_token: str,
    max_attempts: int = 5,
    retry_delay_seconds: int = 5,
) -> bool:
    """Uploads and marks a custom preferred thumbnail on a published Facebook Reel."""
    thumb_path = Path(local_thumb_path)
    if not thumb_path.is_file():
        log(f"  WARNING: Facebook Reel thumbnail file not found: {thumb_path}")
        return False

    mimetype = "image/png" if thumb_path.suffix.lower() == ".png" else "image/jpeg"
    log(f"  Setting custom Facebook Reel thumbnail from '{thumb_path.name}' (is_preferred=true)...")

    last_error: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            with thumb_path.open("rb") as thumb_fh:
                resp = _graph_request(
                    "POST",
                    f"{GRAPH_BASE_URL}/{video_id}/thumbnails",
                    data={
                        "access_token": page_access_token,
                        "is_preferred": "true",
                    },
                    files={"source": (thumb_path.name, thumb_fh, mimetype)},
                    timeout=HTTP_TIMEOUT_SECONDS,
                )
            if resp.get("success") is not False:
                log("  Facebook Reel custom thumbnail applied successfully.")
                return True
            last_error = RuntimeError(f"Unexpected thumbnails response: {resp}")
        except Exception as exc:
            last_error = exc
            if attempt < max_attempts:
                log(
                    f"  Facebook Reel thumbnail attempt {attempt}/{max_attempts} pending "
                    f"video processing ({exc}); retrying in {retry_delay_seconds}s..."
                )
                time.sleep(retry_delay_seconds)

    log(
        f"  WARNING: Facebook Reel published, but custom thumbnail could not be applied "
        f"after {max_attempts} attempts: {last_error}"
    )
    return False


def upload_facebook_reel(
    local_mp4_path: str | Path,
    caption: str,
    account: MetaAccountInfo | None = None,
    local_thumb_path: str | Path | None = None,
) -> str:
    """Publishes a local 9:16 MP4 to Facebook Page Reels via the 3-step Reels API."""
    mp4_path = Path(local_mp4_path)
    if not mp4_path.is_file():
        raise FileNotFoundError(f"Local MP4 not found for Facebook Reel upload: {mp4_path}")

    resolved = account or discover_meta_accounts()
    file_size = mp4_path.stat().st_size

    log(
        f"Starting Facebook Reel upload to Page '{resolved.fb_page_name}' "
        f"({resolved.fb_page_id}) [{file_size / (1024 * 1024):.1f} MB]..."
    )

    # Step 1: Initialize upload session
    start_resp = _graph_request(
        "POST",
        f"{GRAPH_BASE_URL}/{resolved.fb_page_id}/video_reels",
        data={
            "upload_phase": "start",
            "access_token": resolved.page_access_token,
        },
    )
    video_id = str(start_resp.get("video_id") or "").strip()
    if not video_id:
        raise RuntimeError(f"Facebook Reels start phase returned no video_id: {start_resp}")

    upload_url = str(start_resp.get("upload_url") or f"{RUPLOAD_BASE_URL}/{video_id}").strip()

    # Step 2: Binary upload to rupload.facebook.com
    log(f"  Uploading binary MP4 to rupload.facebook.com (video_id={video_id})...")
    with mp4_path.open("rb") as video_fh:
        upload_resp = _graph_request(
            "POST",
            upload_url,
            headers={
                "Authorization": f"OAuth {resolved.page_access_token}",
                "offset": "0",
                "file_size": str(file_size),
                "Content-Type": "application/octet-stream",
            },
            content=video_fh,
            timeout=UPLOAD_TIMEOUT_SECONDS,
        )

    if upload_resp.get("success") is False:
        raise RuntimeError(f"Facebook rupload transfer failed: {upload_resp}")

    # Step 3: Finish and publish
    log(f"  Finishing Facebook Reel publication (video_id={video_id})...")
    finish_resp = _graph_request(
        "POST",
        f"{GRAPH_BASE_URL}/{resolved.fb_page_id}/video_reels",
        data={
            "upload_phase": "finish",
            "video_id": video_id,
            "video_state": "PUBLISHED",
            "description": caption,
            "access_token": resolved.page_access_token,
        },
    )
    if finish_resp.get("success") is False:
        raise RuntimeError(f"Facebook Reels finish phase failed: {finish_resp}")

    # Step 4: Set custom preferred thumbnail if available
    if local_thumb_path is not None and Path(local_thumb_path).is_file():
        set_facebook_reel_thumbnail(
            video_id=video_id,
            local_thumb_path=local_thumb_path,
            page_access_token=resolved.page_access_token,
        )

    reel_url = f"https://www.facebook.com/reel/{video_id}"
    try:
        meta_resp = _graph_request(
            "GET",
            f"{GRAPH_BASE_URL}/{video_id}",
            params={
                "fields": "permalink_url",
                "access_token": resolved.page_access_token,
            },
        )
        permalink = str(meta_resp.get("permalink_url") or "").strip()
        if permalink:
            reel_url = (
                f"https://www.facebook.com{permalink}"
                if permalink.startswith("/")
                else permalink
            )
    except Exception:
        pass

    log(f"Facebook Reel published: {reel_url}")
    return reel_url


def _has_anyone_permission(drive_service: Any, drive_file_id: str) -> bool:
    try:
        resp = (
            drive_service.permissions()
            .list(
                fileId=drive_file_id,
                supportsAllDrives=True,
                fields="permissions(id,type)",
            )
            .execute(num_retries=3)
        )
        return any(
            p.get("type") == "anyone" or p.get("id") == "anyoneWithLink"
            for p in resp.get("permissions", [])
        )
    except Exception:
        return False


def upload_instagram_reel(
    drive_service: Any,
    drive_file_id: str,
    caption: str,
    account: MetaAccountInfo | None = None,
    cover_drive_file_id: str | None = None,
    cover_is_jpeg: bool = True,
    local_cover_jpeg_path: str | Path | None = None,
    temp_drive_folder_id: str | None = None,
) -> str:
    """Publishes a 9:16 Short + custom cover_url from Google Drive to Instagram Reels."""
    resolved = account or discover_meta_accounts()
    ig_token = resolved.page_access_token or resolved.user_access_token

    created_permissions: list[tuple[str, str]] = []
    temp_uploaded_cover_file_id: str | None = None

    log(
        f"Starting Instagram Reel upload to @{resolved.ig_username} "
        f"({resolved.ig_user_id}) from Drive file {drive_file_id}..."
    )

    try:
        if not _has_anyone_permission(drive_service, drive_file_id):
            perm = (
                drive_service.permissions()
                .create(
                    fileId=drive_file_id,
                    supportsAllDrives=True,
                    body={"type": "anyone", "role": "reader"},
                    fields="id",
                )
                .execute(num_retries=3)
            )
            created_permissions.append((drive_file_id, str(perm.get("id") or "anyoneWithLink")))
            log("  Granted temporary public reader permission on Drive video for Meta ingestion.")

        direct_video_url = (
            f"https://drive.usercontent.google.com/download"
            f"?id={drive_file_id}&export=download&confirm=t"
        )

        # Prepare temporary public JPEG cover_url if a thumbnail is available
        direct_cover_url: str | None = None
        active_cover_id: str | None = None

        if cover_drive_file_id and cover_is_jpeg:
            active_cover_id = cover_drive_file_id
        elif local_cover_jpeg_path is not None and Path(local_cover_jpeg_path).is_file():
            # Non-JPEG Drive thumbnail (e.g. PNG/WebP): upload normalized temp JPEG to Drive
            cover_path = Path(local_cover_jpeg_path)
            media = MediaFileUpload(str(cover_path), mimetype="image/jpeg", resumable=False)
            try:
                body: dict[str, Any] = {"name": f"_temp_ig_cover_{int(time.time())}.jpg"}
                if temp_drive_folder_id:
                    body["parents"] = [temp_drive_folder_id]
                created_cover = (
                    drive_service.files()
                    .create(
                        body=body,
                        media_body=media,
                        supportsAllDrives=True,
                        fields="id",
                    )
                    .execute(num_retries=3)
                )
                temp_uploaded_cover_file_id = str(created_cover["id"])
                active_cover_id = temp_uploaded_cover_file_id
                log("  Uploaded temporary normalized JPEG cover to Drive for Instagram cover_url.")
            finally:
                if getattr(media, "_fd", None) is not None:
                    media._fd.close()

        if active_cover_id:
            if not _has_anyone_permission(drive_service, active_cover_id):
                c_perm = (
                    drive_service.permissions()
                    .create(
                        fileId=active_cover_id,
                        supportsAllDrives=True,
                        body={"type": "anyone", "role": "reader"},
                        fields="id",
                    )
                    .execute(num_retries=3)
                )
                created_permissions.append(
                    (active_cover_id, str(c_perm.get("id") or "anyoneWithLink"))
                )
            direct_cover_url = (
                f"https://drive.usercontent.google.com/download"
                f"?id={active_cover_id}&export=download&confirm=t"
            )
            log("  Prepared custom 9:16 cover_url for Instagram Reel.")

        # Step 1: Create Instagram REELS media container (with custom cover_url when available)
        container_data: dict[str, Any] = {
            "media_type": "REELS",
            "video_url": direct_video_url,
            "caption": caption,
            "share_to_feed": "true",
            "access_token": ig_token,
        }
        if direct_cover_url:
            container_data["cover_url"] = direct_cover_url

        try:
            container_resp = _graph_request(
                "POST",
                f"{GRAPH_BASE_URL}/{resolved.ig_user_id}/media",
                data=container_data,
            )
        except RuntimeError as cover_exc:
            if direct_cover_url:
                log(
                    f"  WARNING: Instagram rejected cover_url ({cover_exc}); "
                    "retrying Reel container creation without cover_url..."
                )
                container_data.pop("cover_url", None)
                container_resp = _graph_request(
                    "POST",
                    f"{GRAPH_BASE_URL}/{resolved.ig_user_id}/media",
                    data=container_data,
                )
            else:
                raise
        creation_id = str(container_resp.get("id") or "").strip()
        if not creation_id:
            raise RuntimeError(
                f"Instagram media container creation returned no id: {container_resp}"
            )
        log(f"  Created Instagram Reel container {creation_id}; polling status_code...")

        # Step 2: Poll container status_code until FINISHED
        final_status = ""
        for attempt in range(1, IG_MAX_POLL_ATTEMPTS + 1):
            time.sleep(IG_POLL_INTERVAL_SECONDS)
            status_resp = _graph_request(
                "GET",
                f"{GRAPH_BASE_URL}/{creation_id}",
                params={
                    "fields": "status_code,status",
                    "access_token": ig_token,
                },
            )
            status_code = str(status_resp.get("status_code") or "").upper()
            status_detail = str(status_resp.get("status") or "")

            if attempt == 1 or attempt % 4 == 0 or status_code in {"FINISHED", "ERROR", "EXPIRED"}:
                log(
                    f"  Instagram container status ({attempt}/{IG_MAX_POLL_ATTEMPTS}): "
                    f"{status_code or 'PENDING'}"
                )

            if status_code == "FINISHED":
                final_status = status_code
                break
            if status_code in {"ERROR", "EXPIRED"}:
                raise RuntimeError(
                    f"Instagram container {creation_id} failed with status_code={status_code}: "
                    f"{status_detail or status_resp}"
                )

        if final_status != "FINISHED":
            raise TimeoutError(
                f"Instagram container {creation_id} did not reach FINISHED within "
                f"{IG_MAX_POLL_ATTEMPTS * IG_POLL_INTERVAL_SECONDS}s."
            )

        # Step 3: Publish container
        publish_resp: dict[str, Any] | None = None
        for pub_attempt in range(1, 4):
            try:
                publish_resp = _graph_request(
                    "POST",
                    f"{GRAPH_BASE_URL}/{resolved.ig_user_id}/media_publish",
                    data={
                        "creation_id": creation_id,
                        "access_token": ig_token,
                    },
                )
                break
            except RuntimeError as exc:
                if pub_attempt < 3 and "not available" in str(exc).lower():
                    time.sleep(4)
                    continue
                raise

        media_id = str((publish_resp or {}).get("id") or "").strip()
        if not media_id:
            raise RuntimeError(f"Instagram media_publish returned no media id: {publish_resp}")

        permalink = f"https://www.instagram.com/{resolved.ig_username}/reels/"
        try:
            media_meta = _graph_request(
                "GET",
                f"{GRAPH_BASE_URL}/{media_id}",
                params={
                    "fields": "permalink",
                    "access_token": ig_token,
                },
            )
            if media_meta.get("permalink"):
                permalink = str(media_meta["permalink"]).strip()
        except Exception:
            pass

        log(f"Instagram Reel published: {permalink}")
        return permalink

    finally:
        for target_file_id, perm_id in reversed(created_permissions):
            try:
                drive_service.permissions().delete(
                    fileId=target_file_id,
                    permissionId=perm_id,
                    supportsAllDrives=True,
                ).execute(num_retries=3)
                log(f"  Removed temporary public Drive permission on {target_file_id}.")
            except Exception as cleanup_exc:
                log(
                    f"  WARNING: Could not remove temporary public Drive permission "
                    f"({perm_id}) on {target_file_id}: {cleanup_exc}"
                )
        if temp_uploaded_cover_file_id is not None:
            try:
                drive_service.files().delete(
                    fileId=temp_uploaded_cover_file_id,
                    supportsAllDrives=True,
                ).execute(num_retries=3)
                log("  Deleted temporary normalized JPEG cover from Drive.")
            except Exception as del_exc:
                log(
                    f"  WARNING: Could not delete temporary Drive cover "
                    f"{temp_uploaded_cover_file_id}: {del_exc}"
                )


def verify_meta_connection() -> MetaAccountInfo:
    """Verifies META_ACCESS_TOKEN and logs discovered Facebook Page & Instagram Business IDs."""
    account = discover_meta_accounts()
    log(
        f"Verified Facebook Page     : {account.fb_page_name} "
        f"(FB_PAGE_ID={account.fb_page_id})"
    )
    log(
        f"Verified Instagram Account : @{account.ig_username} "
        f"(IG_USER_ID={account.ig_user_id})"
    )
    return account


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Verify Meta Graph API credentials for CHRONOATLAS Facebook & Instagram Reels."
    )
    parser.add_argument(
        "--check",
        "--dry-run",
        dest="check",
        action="store_true",
        help="Verify META_ACCESS_TOKEN and print discovered FB_PAGE_ID & IG_USER_ID without posting.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    parse_args(argv)
    account = verify_meta_connection()
    print(f"FB_PAGE_ID={account.fb_page_id}")
    print(f"IG_USER_ID={account.ig_user_id}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        log(f"ERROR: {exc}")
        raise SystemExit(1) from exc
