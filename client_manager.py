"""Process-wide Telethon client construction and HTTP lease management."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, AsyncIterator, Callable

from telethon import TelegramClient
from telethon.sessions import StringSession

from config import TelegramCredentials


def build_telegram_client(creds: TelegramCredentials) -> TelegramClient:
    """Build a Telethon client without connecting it."""
    if creds.session_string:
        session: Any = StringSession(creds.session_string)
    else:
        if not creds.session_file:
            raise ValueError("A session string or session file is required.")
        session_path = Path(creds.session_file)
        session_path.parent.mkdir(parents=True, exist_ok=True)
        session = str(session_path)
    return TelegramClient(session, creds.api_id, creds.api_hash)


UNAUTHORIZED_SESSION_ERROR = (
    "Session not authorized. Run 'python auth.py' first to create a session."
)


async def connect_and_authorize(client: Any) -> None:
    """Connect a Telethon client and verify the session is authorized."""
    if not client.is_connected():
        await client.connect()
    if not await client.is_user_authorized():
        await client.disconnect()
        raise RuntimeError(UNAUTHORIZED_SESSION_ERROR)


class TelethonClientManager:
    """Own one lazily connected Telethon client for an HTTP process."""

    def __init__(
        self,
        client_factory: Callable[[], Any],
        *,
        idle_timeout: float = 180.0,
        max_concurrency: int = 4,
    ) -> None:
        if idle_timeout < 0:
            raise ValueError("idle_timeout must be non-negative")
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be at least 1")
        self._client_factory = client_factory
        self._idle_timeout = idle_timeout
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._lock = asyncio.Lock()
        self._active_leases = 0
        self._idle_task: asyncio.Task[None] | None = None
        self._client: Any | None = None
        self._authorized = False
        self._closed = False

    @classmethod
    def from_credentials(
        cls,
        creds: TelegramCredentials,
        *,
        idle_timeout: float = 180.0,
        max_concurrency: int = 4,
    ) -> "TelethonClientManager":
        return cls(
            lambda: build_telegram_client(creds),
            idle_timeout=idle_timeout,
            max_concurrency=max_concurrency,
        )

    def _schedule_idle_disconnect_locked(self) -> None:
        if (
            self._active_leases == 0
            and not self._closed
            and self._idle_timeout > 0
            and self._client is not None
            and self._client.is_connected()
            and self._idle_task is None
        ):
            self._idle_task = asyncio.create_task(self._idle_disconnect())

    @asynccontextmanager
    async def lease(self) -> AsyncIterator[Any]:
        async with self._semaphore:
            async with self._lock:
                if self._closed:
                    raise RuntimeError("Telegram client manager is shut down")
                if self._idle_task is not None:
                    self._idle_task.cancel()
                    self._idle_task = None
                self._active_leases += 1
                try:
                    if self._client is None:
                        self._client = self._client_factory()
                    client = self._client
                    if not client.is_connected() or not self._authorized:
                        self._authorized = False
                        await connect_and_authorize(client)
                        self._authorized = True
                except BaseException:
                    self._active_leases -= 1
                    if self._active_leases == 0 and self._client is not None and self._client.is_connected():
                        if not self._authorized:
                            with suppress(BaseException):
                                await asyncio.shield(self._client.disconnect())
                        else:
                            self._schedule_idle_disconnect_locked()
                    raise

            try:
                yield client
            finally:
                async with self._lock:
                    self._active_leases -= 1
                    self._schedule_idle_disconnect_locked()

    async def _idle_disconnect(self) -> None:
        try:
            await asyncio.sleep(self._idle_timeout)
        except asyncio.CancelledError:
            return
        async with self._lock:
            self._idle_task = None
            if (
                self._active_leases == 0
                and self._client is not None
                and self._client.is_connected()
            ):
                await self._client.disconnect()
                self._authorized = False

    async def close(self) -> None:
        async with self._lock:
            self._closed = True
            self._authorized = False
            idle_task = self._idle_task
            self._idle_task = None
            if idle_task is not None:
                idle_task.cancel()
                with suppress(asyncio.CancelledError):
                    await idle_task
            if self._client is not None and self._client.is_connected():
                await self._client.disconnect()
            self._client = None
