"""
Standalone authentication script for telegram-mcp-light.

Creates a fresh Telethon session file via interactive phone login.
Do NOT copy an existing .session file — that duplicates auth keys
and causes AuthKeyDuplicatedError when both sessions run concurrently.

Usage:
    python auth.py
"""

import asyncio
import os
import sys

from dotenv import load_dotenv
from telethon import TelegramClient


async def authenticate():
    load_dotenv()

    api_id = os.environ.get("API_ID")
    api_hash = os.environ.get("API_HASH")
    session_file = os.environ.get("SESSION_FILE", "telegram_mcp_light")

    if not api_id or not api_hash:
        print("Error: API_ID and API_HASH must be set in .env or environment.")
        sys.exit(1)

    client = TelegramClient(session_file, int(api_id), api_hash)
    await client.start()

    me = await client.get_me()
    print(f"Authenticated as: {me.first_name} (@{me.username})")
    print(f"Session saved to: {session_file}.session")

    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(authenticate())
