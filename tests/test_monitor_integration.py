import asyncio
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from codex_eink import service
from codex_eink.config import AppConfig
from codex_eink.events import CodexEventWatcher
from codex_eink.quota import read_quota_fallback
from tests.test_monitor import FakeTransport


class MonitorIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_activity_database_failure_retains_state_then_expires(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "sessions").mkdir()
            (root / ".codex-global-state.json").write_text("{}")
            rows = [{"type":"session_meta", "payload":{"id":"old"}, "timestamp":"2020-01-01T00:00:00Z"}, {"type":"event_msg", "payload":{"type":"task_started"}, "timestamp":"2020-01-01T00:00:00Z"}]
            (root / "sessions" / "rollout-old.jsonl").write_text("\n".join(map(json.dumps, rows)))
            db = root / "logs_2.sqlite"
            connection = sqlite3.connect(db)
            connection.execute("CREATE TABLE logs (thread_id TEXT, ts INTEGER)")
            connection.close()
            config, state = AppConfig(codex_home=root, account_mode="api"), service.RuntimeState()
            before = service.collect_view(config, state=state)
            self.assertEqual(before.global_status, "IDLE")
            db.write_text("corrupted database")
            after = service.collect_view(config, state=state)
            self.assertEqual(after.global_status, "IDLE")
            self.assertFalse(after.active_projects)
            with patch.object(service.time, "time", return_value=time.time() + 1000):
                expired = service.collect_view(config, state=state)
            self.assertFalse(expired.tasks_fresh)
            self.assertEqual(expired.global_status, "OFFLINE")


    async def test_quota_background_failure_does_not_stop_monitor(self):
        calls = []
        async def refresh(*args, **kwargs):
            calls.append(True)
            if len(calls) == 2:
                raise KeyboardInterrupt
            await asyncio.sleep(0.05)
            return service.UpdateOutcome("unchanged", None, True)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with patch.object(service, "_transport", return_value=FakeTransport()), patch.object(service, "_once", side_effect=refresh), patch.object(service, "_read_live_quota_with_retry", side_effect=RuntimeError("injected worker failure")), patch.object(service, "wait_for_refresh", return_value=True):
                result = await service._run_monitor(AppConfig(codex_home=root), root / "preview.png", CodexEventWatcher(root))
            self.assertEqual(result, 0)
            self.assertEqual(len(calls), 2)

    async def test_real_file_event_reaches_frame_while_quota_is_blocked(self):
        started = threading.Event()
        stopped = threading.Event()
        frames = []
        class Transport(FakeTransport):
            async def write_packets(self, client, packets, **kwargs):
                frames.append(tuple(packets))
        def quota(cancel_event):
            started.set()
            cancel_event.wait(5)
            stopped.set()
            return None
        async def until(predicate):
            deadline = time.monotonic() + 4
            while not predicate():
                if time.monotonic() >= deadline:
                    self.fail("real file event did not produce the expected frame")
                await asyncio.sleep(0.02)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "sessions").mkdir()
            state_file = root / ".codex-global-state.json"
            state_file.write_text("{}")
            (root / "session_index.jsonl").write_text(json.dumps({"id":"task", "thread_name":"Test task", "updated_at":"2026"}) + "\n")
            rollout = root / "sessions" / "rollout-task.jsonl"
            timestamp = datetime.now(timezone.utc).isoformat()
            rows = [{"type":"session_meta", "payload":{"id":"task"}, "timestamp":timestamp}, {"type":"event_msg", "payload":{"type":"task_started", "turn_id":"turn"}, "timestamp":timestamp}]
            rollout.write_text("\n".join(map(json.dumps, rows)) + "\n")
            transport = Transport()
            with CodexEventWatcher(root) as watcher, patch.object(service, "_transport", return_value=transport), patch.object(service, "_read_live_quota_with_retry", side_effect=quota):
                monitor = asyncio.create_task(service._run_monitor(AppConfig(codex_home=root, resolution=(212,104), orientation="portrait_cw", coalesce_seconds=0.05), root / "preview.png", watcher))
                try:
                    await until(lambda: len(frames) >= 1)
                    self.assertTrue(started.is_set())
                    # Same timestamp and turn deliberately exercise the former dedup bug.
                    with rollout.open("a") as handle:
                        handle.write(json.dumps({"type":"event_msg", "payload":{"type":"task_complete", "turn_id":"turn"}, "timestamp":timestamp}) + "\n")
                    state_file.write_text(json.dumps({"electron-persisted-atom-state":{"unread-thread-ids-by-host-v1":{"local":["task"]}}}))
                    await until(lambda: len(frames) >= 2)
                    self.assertNotEqual(frames[0], frames[-1])
                    self.assertFalse(stopped.is_set(), "quota unexpectedly finished before file update")
                finally:
                    monitor.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await monitor
                self.assertTrue(await asyncio.to_thread(stopped.wait, 1))
                self.assertTrue(transport.closed)

    async def test_non_object_history_records_are_skipped(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            valid = {"type":"event_msg", "payload":{"type":"token_count", "rate_limits":{"primary":{"used_percent":25}}}}
            (root / "rollout-history.jsonl").write_text(json.dumps(valid) + '\n[]\n{"payload": [1]}\n')
            self.assertEqual(read_quota_fallback(root).primary.remaining_percent, 75)
