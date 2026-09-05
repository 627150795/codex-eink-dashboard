import unittest
from pathlib import Path
from unittest.mock import patch

from codex_eink.events import CodexEventWatcher


class CodexEventWatcherTests(unittest.TestCase):
    def setUp(self):
        self.root = Path("C:/codex")
        self.watcher = CodexEventWatcher(self.root)

    def test_only_dashboard_state_sources_are_relevant(self):
        self.assertTrue(self.watcher.is_relevant_path(self.root / "sessions" / "2026" / "07" / "rollout-a.jsonl"))
        self.assertTrue(self.watcher.is_relevant_path(self.root / "session_index.jsonl"))
        self.assertTrue(self.watcher.is_relevant_path(self.root / ".codex-global-state.json"))
        self.assertTrue(self.watcher.is_relevant_path(self.root / "state_5.sqlite"))
        self.assertTrue(self.watcher.is_relevant_path(self.root / "state_5.sqlite-wal"))
        self.assertTrue(self.watcher.is_relevant_path(self.root / "logs_2.sqlite"))
        self.assertTrue(self.watcher.is_relevant_path(self.root / "logs_2.sqlite-shm"))
        self.assertFalse(self.watcher.is_relevant_path(self.root / "logs" / "unrelated.log"))

    def test_database_events_are_classified_for_side_effect_avoidance(self):
        self.assertEqual(self.watcher.source_for_path(self.root / "state_5.sqlite-wal"), "state_db")
        self.assertEqual(self.watcher.source_for_path(self.root / "logs_2.sqlite"), "activity_db")
        self.assertEqual(self.watcher.source_for_path(self.root / "sessions" / "x.jsonl"), "rollout")

    def test_database_only_signal_can_skip_live_quota_refresh(self):
        self.watcher.signal(self.root / "logs_2.sqlite-wal")
        sources = self.watcher.consume_sources()
        self.assertTrue(CodexEventWatcher.only_database_sources(sources))
        self.assertFalse(CodexEventWatcher.only_database_sources(frozenset()))

    def test_rollout_changes_keep_exact_paths_and_revision(self):
        path = self.root / "sessions" / "2026" / "07" / "rollout-a.jsonl"
        self.watcher.signal(path)
        self.watcher.signal(path)

        changes = self.watcher.consume_changes()

        self.assertEqual(changes.sources, frozenset({"rollout"}))
        self.assertEqual(changes.rollout_paths, frozenset({path}))
        self.assertEqual(changes.revision, 2)
        self.assertEqual(self.watcher.revision, 2)
        self.assertEqual(self.watcher.consume_changes().rollout_paths, frozenset())

    def test_burst_signal_extends_the_quiet_period(self):
        clock = [100.0]
        watcher = CodexEventWatcher(self.root, clock=lambda: clock[0])
        watcher.signal()
        clock[0] = 100.5
        self.assertEqual(watcher.quiet_remaining(1.0), 0.5)
        watcher.signal()
        clock[0] = 101.0
        self.assertEqual(watcher.quiet_remaining(1.0), 0.5)

    def test_signal_after_a_completed_wait_remains_pending(self):
        self.watcher.signal()
        self.assertTrue(self.watcher.wait(0))
        self.watcher.wait_until_quiet(0)
        self.assertFalse(self.watcher.wait(0))
        self.watcher.signal()
        self.assertTrue(self.watcher.wait(0))

    def test_continuous_signals_cannot_extend_wait_past_deadline(self):
        clock = [100.0]
        watcher = CodexEventWatcher(self.root, clock=lambda: clock[0])
        watcher.signal()

        def signal_during_wait(timeout):
            clock[0] += min(timeout, 0.25)
            watcher.signal()
            return True

        with patch.object(watcher._event, "wait", side_effect=signal_during_wait):
            watcher.wait_until_quiet(1.0, max_wait_seconds=2.0)

        self.assertEqual(clock[0], 102.0)
        self.assertEqual(watcher.consume_changes().revision, 9)

    def test_stop_interrupts_debounce_even_without_observer(self):
        self.watcher.signal()
        with patch.object(self.watcher._event, "wait", side_effect=lambda _: self.watcher.stop()) as wait:
            self.watcher.wait_until_quiet(60)
        self.assertEqual(wait.call_count, 1)
        self.assertTrue(self.watcher.wait(0))

    def test_wake_does_not_change_sources_or_revision(self):
        self.watcher.wake()
        self.assertTrue(self.watcher.wait(0))
        changes = self.watcher.consume_changes()
        self.assertEqual(changes.sources, frozenset())
        self.assertEqual(changes.revision, 0)

    def test_signal_between_debounce_and_consume_remains_available(self):
        self.watcher.signal(self.root / "state_5.sqlite")
        self.watcher.wait_until_quiet(0)
        self.watcher.signal(self.root / "session_index.jsonl")
        self.assertEqual(self.watcher.consume_changes().sources, frozenset({"state_db", "session_index"}))
        self.assertTrue(self.watcher.wait(0))

if __name__ == "__main__":
    unittest.main()
