#!/usr/bin/env python3
"""Optional local login for TG_SESSION_STRING.

The normal path is the homepage QR code after deploy. Use this script only
when that page is unavailable. The printed string is a full account login.
"""

from __future__ import annotations

import os
import sys

from telethon.sessions import StringSession
from telethon.sync import TelegramClient


def _ask(name: str) -> str:
    existing = os.environ.get(name, "").strip()
    if existing:
        return existing
    return input(f"{name}: ").strip()


def main() -> None:
    raw_id = _ask("TG_API_ID")
    try:
        api_id = int(raw_id)
    except ValueError:
        print("TG_API_ID must be the integer from my.telegram.org", file=sys.stderr)
        raise SystemExit(1)
    api_hash = _ask("TG_API_HASH")
    if not api_hash:
        print("TG_API_HASH is required", file=sys.stderr)
        raise SystemExit(1)

    print("Telegram will ask for your phone, the login code, and your 2FA password if you have one.")
    with TelegramClient(StringSession(), api_id, api_hash) as client:
        session = client.session.save()

    print("\nPut this in TG_SESSION_STRING. Anyone with this string can use the account.")
    print(session)


if __name__ == "__main__":
    main()
