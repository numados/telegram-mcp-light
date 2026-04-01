"""
Standalone authentication script for telegram-mcp-light.

Generates a Telethon session via interactive phone login.

Usage:
    python auth.py              # Generate a session string (recommended)
    python auth.py --file       # Generate a file-based session
"""

import argparse
import asyncio
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.sessions import StringSession

DEFAULT_SESSION_PATH = str(
    Path.home() / ".config" / "telegram-mcp-light" / "session"
)


async def authenticate(use_file: bool = False):
    load_dotenv()

    api_id = os.environ.get("API_ID")
    api_hash = os.environ.get("API_HASH")

    if not api_id or not api_hash:
        print("Error: API_ID and API_HASH must be set in .env or environment.")
        sys.exit(1)

    if use_file:
        session_path = os.environ.get("SESSION_FILE", DEFAULT_SESSION_PATH)
        Path(session_path).parent.mkdir(parents=True, exist_ok=True)
        client = TelegramClient(session_path, int(api_id), api_hash)
    else:
        client = TelegramClient(StringSession(), int(api_id), api_hash)

    await client.start()
    me = await client.get_me()
    print(f"\nAuthenticated as: {me.first_name} (@{me.username})")

    if use_file:
        session_path = os.environ.get("SESSION_FILE", DEFAULT_SESSION_PATH)
        print(f"Session saved to: {session_path}.session")
    else:
        print(f"\nSESSION_STRING={client.session.save()}")
        print("\nAdd this to your .env or Claude Desktop config.")

    await client.disconnect()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Generate a Telegram session")
    parser.add_argument(
        "--file",
        action="store_true",
        help="Save as a file-based session instead of a session string",
    )
    args = parser.parse_args()
    asyncio.run(authenticate(use_file=args.file))
