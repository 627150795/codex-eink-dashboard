import asyncio
from dataclasses import replace
from datetime import datetime, timezone
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from codex_eink import service
from codex_eink.ble import DeviceStatus
from codex_eink.config import AppConfig
from codex_eink.events import CodexEventWatcher
from codex_eink.models import DashboardView, QuotaState, QuotaWindow


class FakeTransport:
    last_device_address = "test-device"

    def __init__(self):
        self.uploads = 0
        self.closed = False

    async def with_client(self, callback, retries):
        for attempt in range(retries + 1):
            try:
                return await callback(None)
            except OSError:
                if attempt == retries:
                    raise

    async def read_status(self, client):
        return DeviceStatus(0, (212, 104), False, 1.0, 3.5, 20, True, True)

    async def write_packets(self, client, packets, **kwargs):
        self.uploads += 1

    async def close(self):
        self.closed = True


class MonitorTests(unittest.TestCase):
    def test_incomplete_tail_preserves_active_task_but_marks_snapshot_offline(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'sessions').mkdir()
            (root / '.codex-global-state.json').write_text('{}')
            stamp = datetime.now(timezone.utc).isoformat()
            rows = [
                {'type': 'session_meta', 'payload': {'id': 'task'}, 'timestamp': stamp},
                {'type': 'event_msg', 'payload': {'type': 'task_started'}, 'timestamp': stamp},
            ]
            path = root / 'sessions' / 'rollout-task.jsonl'
            path.write_text('\n'.join(map(json.dumps, rows)))
            config = AppConfig(codex_home=root, account_mode='api')
            cache, state = service.SessionSnapshotCache(root / 'sessions'), service.RuntimeState()
            before = service.collect_view(config, project_cache=cache, state=state)
            self.assertEqual(before.global_status, 'RUN')
            with path.open('a') as handle:
                handle.write('\n')
            with patch('codex_eink.sessions._bounded_rollout_rows', return_value=([rows[0]], False)) as read:
                after = service.collect_view(config, project_cache=cache, state=state)
                again = service.collect_view(config, project_cache=cache, state=state)
                self.assertEqual(read.call_count, 1)
            self.assertEqual(after.active_projects, before.active_projects)
            self.assertFalse(after.tasks_fresh)
            self.assertEqual(again.global_status, 'OFFLINE')

    def test_unread_format_error_preserves_last_successful_state(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'sessions').mkdir()
            path = root / '.codex-global-state.json'
            payload = {'electron-persisted-atom-state': {'unread-thread-ids-by-host-v1': {'local': ['task']}}}
            path.write_text(json.dumps(payload))
            config, state = AppConfig(codex_home=root, account_mode='api'), service.RuntimeState()
            service.collect_view(config, state=state)
            success_at = state.unread_success_at
            payload['electron-persisted-atom-state']['unread-thread-ids-by-host-v1']['local'] = {'task': True}
            path.write_text(json.dumps(payload))
            service.collect_view(config, state=state)
            self.assertEqual(state.unread_ids, {'task'})
            self.assertEqual(state.unread_success_at, success_at)
            self.assertFalse(state.unread_read_ok)
            path.write_text('{}')
            service.collect_view(config, state=state)
            self.assertEqual(state.unread_ids, set())

    def test_frame_cache_is_bound_to_device_and_slot(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = AppConfig(codex_home=root, resolution=(212, 104), device_address='test-device')
            transport = FakeTransport()
            cache = service.FrameCache(root / '.state.json')

            async def refresh(current):
                return await service._once(current, force=False, preview_path=root / 'preview.png', transport=transport, cache=cache)

            async def run():
                await refresh(config)
                self.assertEqual((await refresh(config)).message, 'unchanged')
                self.assertEqual(transport.uploads, 1)
                transport.last_device_address = 'second-device'
                second = replace(config, device_address='second-device')
                await refresh(second)
                await refresh(replace(second, image_index=1))
                self.assertEqual(transport.uploads, 3)
                self.assertEqual(cache.load()['target']['device_address'], 'second-device')
                self.assertEqual(cache.load()['target']['image_index'], 1)

            with patch.object(service, 'collect_view', return_value=DashboardView('IDLE')):
                asyncio.run(run())

    def test_preview_failure_does_not_repeat_successful_upload(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = AppConfig(codex_home=root, resolution=(212, 104))
            cache = service.FrameCache(root / '.state.json')
            transport = FakeTransport()

            async def run():
                first = await service._once(config, force=False, preview_path=root / 'preview.png', transport=transport, cache=cache)
                second = await service._once(config, force=False, preview_path=root / 'preview.png', transport=transport, cache=cache)
                self.assertTrue(first.message.startswith('uploaded'))
                self.assertEqual(second.message, 'unchanged')

            with patch.object(service, 'collect_view', return_value=DashboardView('IDLE')), patch.object(Image.Image, 'save', side_effect=PermissionError('read only')):
                asyncio.run(run())
            self.assertEqual(transport.uploads, 1)

    def test_failed_atomic_replace_preserves_disk_and_updates_memory(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / '.state.json'
            cache = service.FrameCache(path)
            cache.save(digest='old', synced_at=1, resolution=(212, 104))
            with patch.object(service.os, 'replace', side_effect=PermissionError('locked')):
                with self.assertRaises(PermissionError):
                    cache.save(digest='sent', synced_at=2, resolution=(212, 104))
            self.assertEqual(cache.load()['frame_digest'], 'sent')
            self.assertEqual(json.loads(path.read_text())['frame_digest'], 'old')
            self.assertEqual(list(Path(folder).iterdir()), [path])

    def test_missing_sources_are_offline_but_valid_empty_sources_are_idle(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = AppConfig(codex_home=root, account_mode='api')
            missing = service.collect_view(config, live_quota=False)
            self.assertFalse(missing.tasks_fresh)
            self.assertEqual(missing.global_status, 'OFFLINE')
            (root / 'sessions').mkdir()
            (root / '.codex-global-state.json').write_text('{}')
            empty = service.collect_view(config, live_quota=False)
            self.assertTrue(empty.fresh)
            self.assertEqual(empty.global_status, 'IDLE')

    def test_expired_quota_remains_visible_offline(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'sessions').mkdir()
            (root / '.codex-global-state.json').write_text('{}')
            quota = QuotaState(primary=QuotaWindow(35))
            state = service.RuntimeState(quota=quota, quota_success_at=time.time() - 1000)
            view = service.collect_view(AppConfig(codex_home=root), live_quota=False, state=state)
            self.assertEqual(view.quota, quota)
            self.assertTrue(view.tasks_fresh)
            self.assertFalse(view.quota_fresh)
            self.assertEqual(view.global_status, 'OFFLINE')

    def test_blocked_quota_worker_allows_next_task_refresh(self):
        started, release = threading.Event(), threading.Event()
        transport = FakeTransport()
        calls = []

        def quota(cancel_event=None):
            started.set()
            release.wait(5)
            return QuotaState(primary=QuotaWindow(10))

        async def refresh(*args, **kwargs):
            calls.append(kwargs['live_quota'])
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                self.assertFalse(release.is_set())
                if len(calls) == 2:
                    raise KeyboardInterrupt
                return service.UpdateOutcome('unchanged', None, True)
            finally:
                if len(calls) == 2:
                    release.set()

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            watcher = CodexEventWatcher(root)
            with patch.object(service, '_transport', return_value=transport), patch.object(service, '_read_live_quota_with_retry', side_effect=quota), patch.object(service, '_once', side_effect=refresh), patch.object(service, 'wait_for_refresh', return_value=True):
                try:
                    asyncio.run(service._run_monitor(AppConfig(codex_home=root), root / 'preview.png', watcher))
                finally:
                    release.set()
        self.assertEqual(calls, [False, False])
        self.assertTrue(transport.closed)

    def test_sustained_changes_only_supersede_one_consecutive_frame(self):
        transport = FakeTransport()
        decisions = []
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            watcher = CodexEventWatcher(root)

            async def refresh(*args, **kwargs):
                if len(decisions) == 2:
                    raise KeyboardInterrupt
                watcher.signal(root / 'session_index.jsonl')
                decisions.append(kwargs['is_stale']())
                return service.UpdateOutcome('superseded' if decisions[-1] else 'uploaded', None, True)

            with patch.object(service, '_transport', return_value=transport), patch.object(service, '_once', side_effect=refresh), patch.object(service, 'wait_for_refresh', return_value=True):
                asyncio.run(service._run_monitor(AppConfig(codex_home=root, account_mode='api'), root / 'preview.png', watcher))
        self.assertEqual(decisions, [True, False])

    def test_file_events_do_not_prevent_due_quota_query(self):
        first_ready, second_ready = threading.Event(), threading.Event()
        queries = []
        transport = FakeTransport()

        def quota(cancel_event=None):
            queries.append(True)
            (first_ready if len(queries) == 1 else second_ready).set()
            return QuotaState(primary=QuotaWindow(10))

        async def refresh(*args, **kwargs):
            if kwargs['state'].quota_success_at:
                await asyncio.to_thread(second_ready.wait, 2)
                raise KeyboardInterrupt
            await asyncio.to_thread(first_ready.wait, 2)
            return service.UpdateOutcome('unchanged', None, True)

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            watcher = CodexEventWatcher(root)
            with patch.object(service, '_transport', return_value=transport), patch.object(service, '_read_live_quota_with_retry', side_effect=quota), patch.object(service, '_once', side_effect=refresh), patch.object(service, 'wait_for_refresh', return_value=True), patch.object(service, '_QUOTA_POLL_SECONDS', 0):
                asyncio.run(service._run_monitor(AppConfig(codex_home=root), root / 'preview.png', watcher))
        self.assertTrue(second_ready.is_set())


if __name__ == '__main__':
    unittest.main()
