#!/usr/bin/env python3
"""One-shot interactive Telegram login.

Run this by hand, once, to create the Telethon session file that
`TelegramCollector`/`TelegramSender` use afterward. This is deliberately NOT
invoked from the normal poll loop — Telethon's interactive login (phone
number -> login code -> optional 2FA password, all typed at a terminal
prompt) has no place in an unattended daemon.

Usage:
    uv run python scripts/auth_telegram.py [--api-id ID] [--api-hash HASH]

If --api-id/--api-hash are omitted, you're prompted for them. Get both from
https://my.telegram.org (API development tools) — this project uses its own
registered application, not a shared/scraped one.

The resulting session file is written to
~/.quietdesk/telegram.session (parent directories created as needed) and is
exactly what TelegramCollector(session_path=...) / TelegramSender(...) expect.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError

DEFAULT_SESSION_PATH = Path.home() / ".quietdesk" / "telegram.session"


async def main(api_id: int, api_hash: str, session_path: Path) -> None:
    session_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Telethon appends ".session" itself; pass the path without it.
    session_stem = str(session_path.with_suffix(""))

    client = TelegramClient(session_stem, api_id, api_hash)
    await client.connect()

    if await client.is_user_authorized():
        print(f"Already authorized. Session file: {session_path}")
        await client.disconnect()
        return

    phone = input("Phone number (international format, e.g. +15551234567): ").strip()
    sent = await client.send_code_request(phone)
    code = input("Login code (sent via Telegram/SMS): ").strip()
    try:
        await client.sign_in(phone=phone, code=code, phone_code_hash=sent.phone_code_hash)
    except SessionPasswordNeededError:
        password = input("Two-factor password: ").strip()
        await client.sign_in(password=password)

    me = await client.get_me()
    print(f"Logged in as {me.first_name} (id={me.id}). Session saved to {session_path}")
    await client.disconnect()


if __name__ == "__main__":
    import asyncio

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api-id", type=int, default=None)
    parser.add_argument("--api-hash", type=str, default=None)
    parser.add_argument("--session-path", type=Path, default=DEFAULT_SESSION_PATH)
    args = parser.parse_args()

    api_id = args.api_id or int(input("api_id (from https://my.telegram.org): ").strip())
    api_hash = args.api_hash or input("api_hash: ").strip()

    asyncio.run(main(api_id, api_hash, args.session_path))
