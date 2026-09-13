import asyncio
import sys
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch

from bleak.exc import BleakError

from codex_eink.ble import BleTransport, DeviceStatus


class FakeClient:
    def __init__(self, notification):
        self.notification = notification
        self.writes = []
        self.is_connected = True

    async def start_notify(self, _uuid, callback):
        callback(0, bytearray(self.notification))

    async def stop_notify(self, _uuid):
        return None

    async def write_gatt_char(self, _uuid, data, response=False):
        self.writes.append(bytes(data))

    async def disconnect(self):
        self.is_connected = False


def status_packet(resolution_type=2, is_bwr=False):
    packet = bytearray(16)
    packet[10] = resolution_type | ((1 if is_bwr else 0) << 4)
    packet[11] = 12
    packet[12] = 0x74
    packet[13] = 0x0E
    return bytes(packet)


class BleTests(unittest.IsolatedAsyncioTestCase):
    def _fake_bleak(self, scanner, client=None):
        module = types.ModuleType("bleak")
        module.BleakScanner = scanner
        if client is not None:
            module.BleakClient = client
        return patch.dict(sys.modules, {"bleak": module})

    async def test_status_decoding(self):
        status = DeviceStatus.from_notification(status_packet(2))
        self.assertEqual(status.resolution, (296, 128))
        self.assertEqual(status.firmware_version, 1.2)
        self.assertAlmostEqual(status.voltage, 3.7)

    async def test_invalid_status_causes_no_writes(self):
        client = FakeClient(b"short")
        transport = BleTransport()
        with self.assertRaises(ValueError):
            await transport.upload_with_client(client, [b"packet"], expected_resolution=(296, 128))
        self.assertEqual(client.writes, [])

    async def test_resolution_mismatch_causes_no_writes(self):
        client = FakeClient(status_packet(0))
        transport = BleTransport()
        with self.assertRaises(ValueError):
            await transport.upload_with_client(client, [b"packet"], expected_resolution=(296, 128))
        self.assertEqual(client.writes, [])

    async def test_hanging_gatt_operations_have_a_deadline(self):
        for operation in ("start_notify", "stop_notify", "write_gatt_char"):
            with self.subTest(operation=operation):
                cancelled = asyncio.Event()

                async def hang(*_args, **_kwargs):
                    try:
                        await asyncio.Event().wait()
                    finally:
                        cancelled.set()

                client = FakeClient(status_packet())
                setattr(client, operation, hang)
                transport = BleTransport(status_timeout=0.01)
                task = asyncio.create_task(transport.upload_with_client(client, [b"packet"], expected_resolution=(296, 128)))
                try:
                    await asyncio.wait({task}, timeout=0.5)
                    self.assertTrue(task.done(), f"{operation} exceeded its deadline")
                    if operation == "stop_notify":
                        self.assertEqual(task.result().resolution, (296, 128))
                        self.assertEqual(client.writes, [b"packet"])
                    else:
                        with self.assertRaises(TimeoutError):
                            task.result()
                    self.assertTrue(cancelled.is_set())
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    async def test_find_device_uses_address_lookup_when_address_is_configured(self):
        device = types.SimpleNamespace(address="AA:BB", name="SKD-CLOCK")
        scanner = Mock()
        scanner.find_device_by_address = AsyncMock(return_value=device)
        scanner.discover = AsyncMock(return_value=[])

        transport = BleTransport(address="AA:BB", scan_timeout=3.5)
        with self._fake_bleak(scanner):
            found = await transport._find_device()

        self.assertIs(found, device)
        self.assertEqual(transport.last_device_address, device.address)
        scanner.find_device_by_address.assert_awaited_once_with("AA:BB", timeout=3.5)
        scanner.discover.assert_not_awaited()

    async def test_find_device_uses_name_filter_when_address_is_not_configured(self):
        device = types.SimpleNamespace(address="AA:BB", name=None)
        scanner = Mock()
        scanner.find_device_by_filter = AsyncMock(return_value=device)
        scanner.discover = AsyncMock(return_value=[])

        with self._fake_bleak(scanner):
            found = await BleTransport(name_prefix="SKD-CLOCK", scan_timeout=2.0)._find_device()

        self.assertIs(found, device)
        scanner.find_device_by_filter.assert_awaited_once()
        filter_fn = scanner.find_device_by_filter.await_args.args[0]
        self.assertTrue(filter_fn(types.SimpleNamespace(name="SKD-CLOCK-1"), types.SimpleNamespace(local_name=None)))
        self.assertTrue(filter_fn(types.SimpleNamespace(name=None), types.SimpleNamespace(local_name="SKD-CLOCK-2")))
        self.assertFalse(filter_fn(types.SimpleNamespace(name=None), types.SimpleNamespace(local_name="OTHER")))
        self.assertEqual(scanner.find_device_by_filter.await_args.kwargs["timeout"], 2.0)
        scanner.discover.assert_not_awaited()

    async def test_find_device_preserves_timeout_message_when_no_device_matches(self):
        scanner = Mock()
        scanner.find_device_by_filter = AsyncMock(return_value=None)

        with self._fake_bleak(scanner), self.assertRaises(TimeoutError) as error:
            await BleTransport(name_prefix="SKD-CLOCK")._find_device()

        self.assertEqual(
            str(error.exception),
            "e-ink device not found (name prefix 'SKD-CLOCK'); wait for its advertising window or press its button",
        )

    async def test_with_client_reuses_discovered_device_after_transient_failure(self):
        device = types.SimpleNamespace(address="AA:BB", name="SKD-CLOCK")
        scanner = Mock()
        scanner.find_device_by_filter = AsyncMock(return_value=device)

        class FakeBleakClient:
            devices = []
            exited = []

            def __init__(self, connected_device):
                self.device = connected_device
                self.devices.append(connected_device)

            async def connect(self):
                return None

            async def disconnect(self):
                self.exited.append(self.device)

        callback_attempts = 0

        async def flaky_callback(client):
            nonlocal callback_attempts
            callback_attempts += 1
            if callback_attempts == 1:
                raise BleakError("temporary GATT failure")
            return client.device

        with self._fake_bleak(scanner, FakeBleakClient), patch("codex_eink.ble.asyncio.sleep", new=AsyncMock()):
            result = await BleTransport().with_client(flaky_callback, retries=1)

        self.assertIs(result, device)
        self.assertEqual(scanner.find_device_by_filter.await_count, 1)
        self.assertEqual(FakeBleakClient.devices, [device, device])
        self.assertEqual(FakeBleakClient.exited, [device, device])

    async def test_with_client_does_not_repeat_a_failed_full_scan(self):
        transport = BleTransport()
        transport._find_device = AsyncMock(side_effect=TimeoutError("not advertising"))

        with self._fake_bleak(Mock(), Mock()), self.assertRaisesRegex(TimeoutError, "not advertising"):
            await transport.with_client(AsyncMock(), retries=2)

        transport._find_device.assert_awaited_once()

    async def test_callback_errors_are_not_retried_in_either_connection_mode(self):
        for keepalive in (0, None):
            for error in (ValueError("invalid frame"), PermissionError("denied"), RuntimeError("bug")):
                with self.subTest(keepalive=keepalive, error=type(error)):
                    client = AsyncMock()
                    client.is_connected = True
                    transport = BleTransport(keepalive_seconds=keepalive)
                    transport._find_device = AsyncMock(return_value=object())
                    callback = AsyncMock(side_effect=error)
                    with self._fake_bleak(Mock(), Mock(return_value=client)), self.assertRaises(type(error)):
                        await transport.with_client(callback, retries=2)
                    callback.assert_awaited_once()
                    await transport.close()

    async def test_disconnect_failure_does_not_repeat_completed_callback(self):
        client = AsyncMock()
        client.disconnect.side_effect = BleakError("disconnected during teardown")
        transport = BleTransport()
        transport._find_device = AsyncMock(return_value=object())
        callback = AsyncMock(return_value="uploaded")
        with self._fake_bleak(Mock(), Mock(return_value=client)):
            self.assertEqual(await transport.with_client(callback, retries=2), "uploaded")
        callback.assert_awaited_once()

    async def test_hanging_disconnect_does_not_repeat_completed_callback(self):
        for keepalive in (0, 20, None):
            with self.subTest(keepalive=keepalive):
                client = AsyncMock()
                client.is_connected = True
                async def hang():
                    await asyncio.Event().wait()

                client.disconnect.side_effect = hang
                transport = BleTransport(status_timeout=0.01, keepalive_seconds=keepalive)
                transport._find_device = AsyncMock(return_value=object())
                callback = AsyncMock(return_value="uploaded")

                async def finish():
                    result = await transport.with_client(callback, retries=2)
                    await transport.close()
                    return result

                with self._fake_bleak(Mock(), Mock(return_value=client)):
                    task = asyncio.create_task(finish())
                    try:
                        await asyncio.wait({task}, timeout=0.5)
                        self.assertTrue(task.done(), "disconnect exceeded its deadline")
                        self.assertEqual(task.result(), "uploaded")
                    finally:
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                callback.assert_awaited_once()
                client.disconnect.assert_awaited_once()
                self.assertIsNone(transport._client)

    async def test_cancelled_upload_bounds_disconnect_cleanup(self):
        for keepalive in (0, None):
            with self.subTest(keepalive=keepalive):
                started = asyncio.Event()

                async def hang(*_args, **_kwargs):
                    started.set()
                    await asyncio.Event().wait()

                client = FakeClient(status_packet())
                client.connect = AsyncMock()
                client.write_gatt_char = AsyncMock(side_effect=hang)
                client.disconnect = AsyncMock(side_effect=hang)
                transport = BleTransport(status_timeout=0.01, keepalive_seconds=keepalive)
                transport._find_device = AsyncMock(return_value=object())
                with self._fake_bleak(Mock(), Mock(return_value=client)):
                    task = asyncio.create_task(transport.upload([b"packet"], expected_resolution=(296, 128)))
                    try:
                        await asyncio.wait_for(started.wait(), timeout=0.5)
                        task.cancel()
                        await asyncio.wait({task}, timeout=0.5)
                        self.assertTrue(task.cancelled(), "cancellation waited indefinitely for cleanup")
                    finally:
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                client.write_gatt_char.assert_awaited_once()
                client.disconnect.assert_awaited_once()
                self.assertIsNone(transport._client)

    async def test_timed_out_upload_retries_the_whole_frame(self):
        for keepalive in (0, None):
            with self.subTest(keepalive=keepalive):
                first, second = FakeClient(status_packet()), FakeClient(status_packet())
                first.connect = second.connect = AsyncMock()

                async def hang(*_args, **_kwargs):
                    await asyncio.Event().wait()

                first.write_gatt_char = AsyncMock(side_effect=hang)
                transport = BleTransport(status_timeout=0.01, keepalive_seconds=keepalive)
                transport._find_device = AsyncMock(return_value=object())
                packets = [b"first", b"second"]
                with self._fake_bleak(Mock(), Mock(side_effect=[first, second])), patch("codex_eink.ble.asyncio.sleep", new=AsyncMock()):
                    result = await asyncio.wait_for(transport.upload(packets, expected_resolution=(296, 128)), timeout=0.5)
                    await transport.close()
                self.assertEqual(result.resolution, (296, 128))
                self.assertEqual(second.writes, packets)
                self.assertFalse(first.is_connected)
                self.assertFalse(second.is_connected)

    async def test_disconnect_failure_does_not_mask_callback_validation_error(self):
        client = AsyncMock()
        client.disconnect.side_effect = BleakError("teardown failed")
        transport = BleTransport()
        transport._find_device = AsyncMock(return_value=object())
        callback = AsyncMock(side_effect=ValueError("invalid frame"))
        with self._fake_bleak(Mock(), Mock(return_value=client)), self.assertRaisesRegex(ValueError, "invalid frame"):
            await transport.with_client(callback, retries=2)
        callback.assert_awaited_once()

    async def test_small_mtu_is_a_validation_error_without_writes(self):
        client = FakeClient(status_packet())
        client.mtu_size = 23
        with self.assertRaisesRegex(ValueError, "MTU"):
            await BleTransport().upload_with_client(client, [b"packet"], expected_resolution=(296, 128))
        self.assertEqual(client.writes, [])

    async def test_keepalive_reuses_connection_until_transport_is_closed(self):
        device = types.SimpleNamespace(address="AA:BB", name="SKD-CLOCK")
        scanner = Mock()
        scanner.find_device_by_filter = AsyncMock(return_value=device)

        class LeaseClient:
            instances = []

            def __init__(self, connected_device):
                self.device = connected_device
                self.is_connected = False
                self.connect_count = 0
                self.disconnect_count = 0
                self.instances.append(self)

            async def connect(self):
                self.connect_count += 1
                self.is_connected = True

            async def disconnect(self):
                self.disconnect_count += 1
                self.is_connected = False

        transport = BleTransport(keepalive_seconds=20)

        async def identity(client):
            return client

        with self._fake_bleak(scanner, LeaseClient):
            first = await transport.with_client(identity)
            second = await transport.with_client(identity)
            self.assertIs(first, second)
            self.assertEqual(scanner.find_device_by_filter.await_count, 1)
            self.assertEqual(len(LeaseClient.instances), 1)
            self.assertEqual(LeaseClient.instances[0].connect_count, 1)
            self.assertEqual(LeaseClient.instances[0].disconnect_count, 0)
            await transport.close()

        self.assertEqual(LeaseClient.instances[0].disconnect_count, 1)
        self.assertEqual(transport.last_device_address, device.address)

    async def test_failed_or_cancelled_connect_cleans_up_partial_client(self):
        for error in (BleakError("connect failed"), asyncio.CancelledError()):
            with self.subTest(error=type(error)):
                client = AsyncMock()
                client.is_connected = False
                client.connect.side_effect = error
                transport = BleTransport(keepalive_seconds=None)
                transport._find_device = AsyncMock(return_value=object())
                callback = AsyncMock()
                with self._fake_bleak(Mock(), Mock(return_value=client)), self.assertRaises(type(error)):
                    await transport.with_client(callback, retries=0)
                client.disconnect.assert_awaited_once()
                callback.assert_not_awaited()
                self.assertIsNone(transport._client)

    async def test_keepalive_disconnects_automatically_after_idle_timeout(self):
        device = types.SimpleNamespace(address="AA:BB", name="SKD-CLOCK")
        scanner = Mock()
        scanner.find_device_by_filter = AsyncMock(return_value=device)
        disconnected = asyncio.Event()

        class LeaseClient:
            def __init__(self, _device):
                self.is_connected = False

            async def connect(self):
                self.is_connected = True

            async def disconnect(self):
                self.is_connected = False
                disconnected.set()

        transport = BleTransport(keepalive_seconds=0.01)

        with self._fake_bleak(scanner, LeaseClient):
            await transport.with_client(AsyncMock(return_value="ok"))
            await asyncio.wait_for(disconnected.wait(), timeout=1)

        self.assertIsNone(transport.connected_client)

    async def test_indefinite_keepalive_stays_connected_until_closed(self):
        device = types.SimpleNamespace(address="AA:BB", name="SKD-CLOCK")
        scanner = Mock()
        scanner.find_device_by_filter = AsyncMock(return_value=device)

        class LeaseClient:
            instances = []

            def __init__(self, _device):
                self.is_connected = False
                self.disconnect_count = 0
                self.instances.append(self)

            async def connect(self):
                self.is_connected = True

            async def disconnect(self):
                self.disconnect_count += 1
                self.is_connected = False

        transport = BleTransport(keepalive_seconds=None)

        with self._fake_bleak(scanner, LeaseClient):
            self.assertTrue(await transport.ensure_connected())
            client = transport.connected_client
            self.assertFalse(await transport.ensure_connected())
            await asyncio.sleep(0.02)
            self.assertIs(transport.connected_client, client)
            client.is_connected = False
            self.assertTrue(await transport.ensure_connected())
            replacement = transport.connected_client
            self.assertIsNot(replacement, client)
            await transport.close()

        self.assertEqual(client.disconnect_count, 1)
        self.assertEqual(replacement.disconnect_count, 1)
        self.assertIsNone(transport.connected_client)


if __name__ == "__main__":
    unittest.main()
