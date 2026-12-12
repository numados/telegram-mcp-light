import asyncio
import unittest

from client_manager import TelethonClientManager


class FakeClient:
    def __init__(self, authorized=True, auth_gate=None):
        self.authorized = authorized
        self.auth_gate = auth_gate
        self.connected = False
        self.connect_count = 0
        self.disconnect_count = 0
        self.auth_check_count = 0

    def is_connected(self):
        return self.connected

    async def connect(self):
        self.connect_count += 1
        await asyncio.sleep(0)
        self.connected = True

    async def disconnect(self):
        self.disconnect_count += 1
        self.connected = False

    async def is_user_authorized(self):
        self.auth_check_count += 1
        if self.auth_gate is not None:
            await self.auth_gate.wait()
        return self.authorized


class ClientManagerTest(unittest.IsolatedAsyncioTestCase):
    async def test_lazy_connection_and_reuse_checks_auth_once(self):
        client = FakeClient()
        manager = TelethonClientManager(lambda: client, idle_timeout=10)
        self.assertEqual(client.connect_count, 0)
        async with manager.lease() as leased:
            self.assertIs(leased, client)
        async with manager.lease() as leased:
            self.assertIs(leased, client)
        self.assertEqual(client.connect_count, 1)
        self.assertEqual(client.auth_check_count, 1)
        await manager.close()

    async def test_concurrent_leases_share_one_connection(self):
        client = FakeClient()
        manager = TelethonClientManager(lambda: client, idle_timeout=10, max_concurrency=4)
        barrier = asyncio.Event()

        async def use_client():
            async with manager.lease() as leased:
                self.assertIs(leased, client)
                await barrier.wait()

        tasks = [asyncio.create_task(use_client()) for _ in range(3)]
        await asyncio.sleep(0.02)
        self.assertEqual(client.connect_count, 1)
        barrier.set()
        await asyncio.gather(*tasks)
        await manager.close()

    async def test_idle_disconnect_waits_for_leases_and_retains_instance(self):
        client = FakeClient()
        manager = TelethonClientManager(lambda: client, idle_timeout=0.03)
        async with manager.lease():
            await asyncio.sleep(0.05)
            self.assertEqual(client.disconnect_count, 0)
        await asyncio.sleep(0.05)
        self.assertEqual(client.disconnect_count, 1)
        async with manager.lease() as leased:
            self.assertIs(leased, client)
        self.assertEqual(client.connect_count, 2)
        await manager.close()

    async def test_unauthorized_session_cleans_up_lease(self):
        client = FakeClient(authorized=False)
        manager = TelethonClientManager(lambda: client, idle_timeout=0)
        with self.assertRaisesRegex(RuntimeError, "Session not authorized"):
            async with manager.lease():
                pass
        self.assertEqual(manager._active_leases, 0)
        self.assertEqual(client.disconnect_count, 1)
        await manager.close()

    async def test_cancellation_during_authorization_disconnects_client(self):
        gate = asyncio.Event()
        client = FakeClient(auth_gate=gate)
        manager = TelethonClientManager(lambda: client, idle_timeout=10)

        async def run_lease():
            async with manager.lease():
                pass

        task = asyncio.create_task(run_lease())
        await asyncio.sleep(0.02)
        self.assertTrue(client.is_connected())
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(manager._active_leases, 0)
        self.assertFalse(client.is_connected())
        self.assertEqual(client.disconnect_count, 1)
        await manager.close()

    async def test_close_cancels_idle_timer_and_disconnects(self):
        client = FakeClient()
        manager = TelethonClientManager(lambda: client, idle_timeout=60)
        async with manager.lease():
            pass
        idle_task = manager._idle_task
        self.assertIsNotNone(idle_task)
        await manager.close()
        self.assertTrue(idle_task.cancelled() or idle_task.done())
        self.assertEqual(client.disconnect_count, 1)
        self.assertIsNone(manager._client)
        with self.assertRaisesRegex(RuntimeError, "shut down"):
            async with manager.lease():
                pass


if __name__ == "__main__":
    unittest.main()
