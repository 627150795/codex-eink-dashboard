import io
import os
import tempfile
import threading
import tracemalloc
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from codex_eink.quota import (
    find_codex_executable,
    parse_rate_limits,
    quota_from_rate_limit_error,
    read_live_quota,
    read_quota_fallback,
)


class QuotaTests(unittest.TestCase):
    def test_cli_precedence_is_override_then_desktop_then_path(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.dict(os.environ, {"LOCALAPPDATA": folder, "CODEX_CLI": ""}),
            patch("codex_eink.quota.shutil.which", return_value="other-cli"),
        ):
            self.assertEqual(find_codex_executable(), "other-cli")
            desktop = Path(folder) / "OpenAI" / "Codex" / "bin" / "codex.exe"
            desktop.parent.mkdir(parents=True)
            desktop.touch()
            self.assertEqual(find_codex_executable(), str(desktop))
            override = Path(folder) / "custom.exe"
            override.touch()
            os.environ["CODEX_CLI"] = str(override)
            self.assertEqual(find_codex_executable(), str(override))

    def test_cancelled_query_terminates_process_and_closes_pipes(self):
        cancelled = threading.Event()
        process = Mock(stdin=io.StringIO(), stdout=io.StringIO(""))
        process.poll.return_value = None
        # Cancellation arrives after the subprocess has actually been opened.
        process.stdin.write = lambda _: cancelled.set()
        with patch("codex_eink.quota.subprocess.Popen", return_value=process):
            with self.assertRaises(InterruptedError):
                read_live_quota(executable="fake-codex", cancel_event=cancelled)
        process.terminate.assert_called_once()
        process.wait.assert_called_once_with(timeout=2)
        self.assertTrue(process.stdin.closed)
        self.assertTrue(process.stdout.closed)


    def test_parse_live_rate_limits(self):
        quota = parse_rate_limits(
            {
                "rateLimitsByLimitId": {
                    "codex": {
                        "primary": {"usedPercent": 20, "resetsAt": 1000, "windowDurationMins": 300},
                        "secondary": {"usedPercent": 30, "resetsAt": 2000, "windowDurationMins": 10080},
                    }
                },
                "planType": "plus",
            }
        )
        self.assertEqual(quota.primary.remaining_percent, 80)
        self.assertEqual(quota.secondary.remaining_percent, 70)
        self.assertEqual(quota.plan_type, "plus")

    def test_zero_balance_takes_precedence_over_remaining(self):
        for credits, expected in [
            ({"balance": 0}, 0),
            ({"balance": 0, "remaining": 7}, 0),
            ({"balance": None, "remaining": 7}, 7),
            ({"remaining": 0}, 0),
            ({}, None),
        ]:
            with self.subTest(credits=credits):
                self.assertEqual(parse_rate_limits({"credits": credits}).credits, expected)

    def test_fallback_reads_newest_complete_record_across_chunks(self):
        event = b'{"type":"event_msg","payload":{"type":"token_count","rate_limits":{"primary":{"used_percent":25}}}}'
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "rollout-test.jsonl"
            path.write_bytes(event.replace(b"25", b"10") + b"\r\n" + event + b"\r\n" + b" " * 65500 + b'{"type":')
            self.assertEqual(read_quota_fallback(folder).primary.used_percent, 25)
            path.write_bytes(b"\xef\xbb\xbf" + event)
            self.assertEqual(read_quota_fallback(folder).primary.used_percent, 25)
            path.write_bytes(b'{}\n{"type":')
            self.assertIsNone(read_quota_fallback(folder).primary)

    def test_fallback_does_not_load_whole_rollout(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "rollout-large.jsonl"
            with path.open("wb") as handle:
                handle.write(b'{"text":"' + b"x" * (4 * 1024 * 1024) + b'"}\n')
                handle.write(b'{"type":"event_msg","payload":{"type":"token_count","rate_limits":{"primary":{"used_percent":0}}}}\n')
            tracemalloc.start()
            try:
                quota = read_quota_fallback(folder)
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            self.assertEqual(quota.primary.used_percent, 0)
            self.assertLess(peak, 1024 * 1024)

    def test_missing_values_stay_unknown(self):
        quota = parse_rate_limits({})
        self.assertIsNone(quota.primary)
        self.assertIsNone(quota.secondary)

    def test_api_authentication_error_produces_api_plan(self):
        quota = quota_from_rate_limit_error(
            {"code": -32600, "message": "chatgpt authentication required to read rate limits"}
        )
        self.assertEqual(quota.plan_type, "api")

    def test_unrelated_rate_limit_error_remains_unknown(self):
        self.assertIsNone(quota_from_rate_limit_error({"code": -32600, "message": "invalid request"}))


if __name__ == "__main__":
    unittest.main()
