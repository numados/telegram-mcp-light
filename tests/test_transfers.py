import asyncio
import io
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock, patch

from config import TransferLimits
from transfers import Transfer, TransferGate, confirm_locally


REQUEST = Transfer(chat_id=1, message_id=2, media_id=3, operation='download', size=4)


class TransferTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.limits = replace(TransferLimits(), automatic=5, budget=8, download=12)
        self.gate = TransferGate(self.limits)

    async def send(self, request=REQUEST, *, ask=False, data=b'1234'):
        dest = io.BytesIO()
        async with self.gate.open(request, ask) as transfer:
            with transfer.writer(dest) as sink:
                sink.write(data)
        return dest.getvalue()

    async def test_boundary_shared_budget_and_no_implicit_prompt(self):
        with patch('transfers.confirm_locally', new_callable=AsyncMock) as prompt:
            await self.send(replace(REQUEST, size=5), data=b'12345')
            await self.send(replace(REQUEST, size=3, operation='preview'), data=b'123')
            for size in (1, None, 6):
                with self.assertRaisesRegex(ValueError, 'approval_required'):
                    await self.send(replace(REQUEST, size=size))
            prompt.assert_not_called()

    async def test_explicit_request_never_approves_and_confirmation_is_not_reusable(self):
        large = replace(REQUEST, size=6)
        with patch('transfers.confirm_locally', side_effect=[False, True]) as prompt:
            with self.assertRaisesRegex(ValueError, 'denied'):
                await self.send(large, ask=True)
            self.assertEqual(await self.send(large, ask=True, data=b'123456'), b'123456')
            with self.assertRaisesRegex(ValueError, 'approval_required'):
                await self.send(large, data=b'123456')
            self.assertEqual(prompt.await_count, 2)
            self.assertIn('6 bytes', prompt.await_args.args[0])

    async def test_unknown_size_needs_confirmation_and_stays_bounded(self):
        unknown = replace(REQUEST, size=None)
        with self.assertRaisesRegex(ValueError, 'approval_required'):
            await self.send(unknown)
        with patch('transfers.confirm_locally', return_value=True):
            with self.assertRaisesRegex(ValueError, 'limit'):
                await self.send(unknown, ask=True, data=b'x' * 13)

    async def test_absolute_limits_precede_approval(self):
        with patch('transfers.confirm_locally', return_value=True) as prompt:
            for operation in ('download', 'preview', 'full'):
                cap = getattr(self.limits, operation)
                with self.assertRaisesRegex(ValueError, 'limit'):
                    await self.send(replace(REQUEST, operation=operation, size=cap + 1), ask=True)
            prompt.assert_not_called()

    async def test_failed_and_cancelled_bytes_count_and_parallel_request_is_rejected(self):
        with self.assertRaises(asyncio.CancelledError):
            async with self.gate.open(REQUEST, False) as tr:
                with tr.writer(io.BytesIO()) as sink:
                    sink.write(b'abc')
                    with self.assertRaisesRegex(ValueError, 'busy'):
                        await self.send()
                    raise asyncio.CancelledError
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            await self.send(data=b'xy')
        with self.assertRaisesRegex(ValueError, 'approval_required'):
            await self.send()

    async def test_short_declaration_cannot_exceed_authorized_size(self):
        dest = io.BytesIO()
        with self.assertRaisesRegex(ValueError, 'limit'):
            async with self.gate.open(REQUEST, False) as tr:
                with tr.writer(dest) as sink:
                    sink.write(b'12345')
        self.assertEqual(dest.getvalue(), b'')
        with self.assertRaisesRegex(ValueError, 'approval_required'):
            await self.send()

    async def test_idle_and_operation_deadlines_release_gate(self):
        for opts in ({'idle_seconds': 0.01}, {'total_seconds': 0.01}):
            gate = TransferGate(replace(self.limits, **opts))
            with self.assertRaises(TimeoutError):
                async with gate.open(REQUEST, False) as tr:
                    with tr.writer(io.BytesIO()):
                        await asyncio.Event().wait()
            async with gate.open(REQUEST, False):
                pass

    async def test_local_confirmation_fails_closed_and_checks_positive_action(self):
        with patch('transfers.sys.platform', 'linux'), patch('transfers.anyio.run_process') as run:
            self.assertFalse(await confirm_locally('test'))
            run.assert_not_awaited()
        with patch('transfers.sys.platform', 'darwin'), patch('transfers.anyio.run_process') as run:
            run.return_value.returncode = 0
            run.return_value.stdout = b'denied'
            self.assertFalse(await confirm_locally('test'))
            run.return_value.stdout = b'Allow once\n'
            self.assertTrue(await confirm_locally('test'))
            run.side_effect = OSError('no UI')
            self.assertFalse(await confirm_locally('test'))

    def test_environment_limits_are_positive_and_allow_disabling_automatic_downloads(self):
        limits = TransferLimits.from_env({'MCP_AUTO_BYTES': '0', 'MCP_SESSION_BYTES': '15'})
        self.assertEqual((limits.automatic, limits.budget), (0, 15))
        for key in ('MCP_DOWNLOAD_BYTES', 'MCP_TRANSFER_IDLE_SECONDS', 'MCP_TRANSFER_SECONDS'):
            with self.assertRaisesRegex(ValueError, key):
                TransferLimits.from_env({key: '0'})
