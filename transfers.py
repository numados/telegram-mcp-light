"""Per-stdio-session limits and local user consent for attachment transfers."""

import sys
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from typing import BinaryIO, Literal

import anyio

from config import TransferLimits


@dataclass(frozen=True)
class Transfer:
    chat_id: int
    message_id: int
    media_id: int
    operation: Literal['preview', 'full', 'download']
    size: int | None


# Keep untrusted text out of the program and require a positive user action.
_DIALOG = '''on run argv
    set answer to display dialog (item 1 of argv) with title "Telegram MCP" buttons {"Cancel", "Allow once"} default button "Cancel" cancel button "Cancel" giving up after 25
    if gave up of answer then return "denied"
    return button returned of answer
end run'''


async def confirm_locally(description: str) -> bool:
    """An MCP argument can request a prompt, never give consent itself."""
    if sys.platform != 'darwin':
        return False
    try:
        result = await anyio.run_process(
            ['/usr/bin/osascript', '-e', _DIALOG, description], check=False,
        )
    except OSError:
        return False
    return result.returncode == 0 and result.stdout.strip() == b'Allow once'


class _Sink:
    def __init__(self, output: BinaryIO, gate: 'TransferGate', limit: int, idle: anyio.CancelScope):
        self.output = output
        self.gate = gate
        self.limit = limit
        self.idle = idle
        self.received = 0

    def write(self, chunk: bytes) -> int:
        # Count even rejected or partially written data: it already crossed the wire.
        self.gate.used += len(chunk)
        self.received += len(chunk)
        if self.received > self.limit:
            raise ValueError('Attachment exceeded the authorized byte limit')
        if chunk:
            self.idle.deadline = anyio.current_time() + self.gate.limits.idle_seconds
        written = self.output.write(chunk)
        if written != len(chunk):
            raise OSError('Short attachment write')
        return written


@dataclass
class _Permit:
    gate: 'TransferGate'
    expected: int | None
    limit: int
    confirmed: bool

    @contextmanager
    def writer(self, output: BinaryIO):
        with anyio.fail_after(self.gate.limits.idle_seconds) as idle:
            sink = _Sink(output, self.gate, self.limit, idle)
            yield sink
            if not sink.received or (self.expected is not None and sink.received != self.expected):
                raise ValueError('Attachment is empty or incomplete')


class TransferGate:
    """One event loop owns the gate. Never queue downloads behind a pending prompt."""

    def __init__(self, limits: TransferLimits):
        self.limits = limits
        self.used = 0
        self._busy = False

    @asynccontextmanager
    async def open(self, request: Transfer, request_approval: bool, *, started: float | None = None):
        if self._busy:
            raise ValueError('Attachment transfer busy; try later')
        self._busy = True
        try:
            elapsed = 0 if started is None else anyio.current_time() - started
            remaining = self.limits.total_seconds - elapsed
            if remaining <= 0:
                raise TimeoutError('Attachment transfer timed out')
            with anyio.fail_after(remaining):
                cap = getattr(self.limits, request.operation)
                size = request.size
                if size is not None and (size <= 0 or size > cap):
                    raise ValueError(f'Attachment outside size limit (1 to {cap} bytes)')
                needs_consent = (size is None or size > self.limits.automatic
                                 or self.used + size > self.limits.budget)
                if needs_consent:
                    amount = f'{size} bytes' if size else f'unknown size, up to {cap} bytes'
                    description = (
                        f'{request.operation}: {amount}\nChat {request.chat_id}, '
                        f'message {request.message_id}, media {request.media_id}\n'
                        f'Session already received: {self.used} bytes.'
                    )
                    if not request_approval:
                        raise ValueError(f'approval_required: {description} '
                                         'Ask the user before requesting a local confirmation.')
                    if not await confirm_locally(description):
                        raise ValueError('Attachment transfer denied or no local confirmation UI')
                yield _Permit(self, size, size or cap, needs_consent)
        finally:
            self._busy = False
