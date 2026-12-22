#!/usr/bin/env python3
"""One-time local OAuth 2.0 setup for CHRONOATLAS (YouTube Account B).

Signs in via local browser flow, lets you pick the "CHRONOATLAS" Brand Account,
saves offline refresh credentials to token.json, and verifies the linked
YouTube Channel Name and Channel ID.
"""

from __future__ import annotations

import sys
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/spreadsheets",
]

BASE_DIR = Path(__file__).resolve().parent
CLIENT_SECRETS_FILE = BASE_DIR / "client_secrets.json"
TOKEN_FILE = BASE_DIR / "token.json"


def main() -> int:
    if not CLIENT_SECRETS_FILE.is_file():
        print(
            f"ERROR: Missing {CLIENT_SECRETS_FILE}\n"
            "Download your Desktop App OAuth 2.0 JSON from Google Cloud Console "
            "(Account B) and save it as 'client_secrets.json' in this folder.",
            file=sys.stderr,
        )
        return 1

    print("Starting Google OAuth flow in your browser...")
    print('IMPORTANT: Sign in with Account B, then select the "CHRONOATLAS" Brand Account.')

    flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRETS_FILE), SCOPES)
    creds = flow.run_local_server(
        port=0,
        access_type="offline",
        prompt="consent",
    )

    if not creds.refresh_token:
        print(
            "WARNING: Google did not return a refresh_token. "
            "Revoke prior app access at https://myaccount.google.com/permissions "
            "and run auth_once.py again so GitHub Actions can auto-refresh tokens.",
            file=sys.stderr,
        )

    TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")
    print(f"\nSaved credentials to: {TOKEN_FILE}")

    youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)
    response = youtube.channels().list(part="snippet", mine=True).execute()
    items = response.get("items", [])

    if not items:
        print(
            "\nWARNING: No YouTube channel was found for the selected identity.\n"
            "Please re-run auth_once.py and ensure you select the CHRONOATLAS Brand Account.",
            file=sys.stderr,
        )
        return 1

    channel = items[0]
    channel_id = channel.get("id", "<unknown>")
    channel_title = channel.get("snippet", {}).get("title", "<unknown>")

    print("\n=== Authenticated YouTube Channel ===")
    print(f"Channel Name : {channel_title}")
    print(f"Channel ID   : {channel_id}")

    if "chronoatlas" in channel_title.lower():
        print("Verification : SUCCESS - CHRONOATLAS Brand Account is linked.")
    else:
        print(
            'Verification : NOTICE - Channel name does not match "CHRONOATLAS". '
            "If you picked your personal profile by mistake, re-run auth_once.py "
            'and choose the "CHRONOATLAS" Brand Account.'
        )

    print(
        "\nNext step: Copy the full JSON contents of token.json into your "
        "GitHub repository's TOKEN_JSON secret."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
