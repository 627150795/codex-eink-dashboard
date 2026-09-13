import os
import shutil
import stat
import subprocess
import tempfile
import tracemalloc
import unittest
import venv
from pathlib import Path

from codex_eink.logstats import filter_days, format_report, load_log, parse_log_lines


SAMPLE = """
2026-07-20 23:59:07 2026-07-20 23:59:07 uploaded 23 packets
2026-07-21 00:01:05 2026-07-21 00:01:05 uploaded 23 packets
2026-07-21 00:09:12 2026-07-21 00:09:12 unchanged
2026-07-21 01:01:27 service-start wrapper-pid=49076
2026-07-21 01:02:05 2026-07-21 01:02:05 uploaded 23 packets
2026-07-21 15:51:50 2026-07-21 15:51:50 retry: (4, 'GATT Protocol Error: Invalid PDU')
2026-07-21 16:17:44 2026-07-21 16:17:44 retry: e-ink device not found (AA:BB:CC:DD:EE:FF); wait
2026-07-21 17:08:52 2026-07-21 17:08:52 unchanged
2026-07-21 17:09:33 2026-07-21 17:09:33 unchanged
""".strip()


class LogStatsTests(unittest.TestCase):
    def test_parse_daily_counts_and_retry_buckets(self):
        days = parse_log_lines(SAMPLE.splitlines())
        self.assertIn("2026-07-20", days)
        self.assertIn("2026-07-21", days)
        d20 = days["2026-07-20"]
        d21 = days["2026-07-21"]
        self.assertEqual(d20.uploaded, 1)
        self.assertEqual(d20.packets, 23)
        self.assertEqual(d21.uploaded, 2)
        self.assertEqual(d21.unchanged, 3)
        self.assertEqual(d21.retry, 2)
        self.assertEqual(d21.service_start, 1)
        self.assertEqual(d21.retries["GATT Invalid PDU"], 1)
        self.assertEqual(d21.retries["device not found"], 1)
        self.assertEqual(d21.max_upload_streak, 1)
        self.assertEqual(d21.hourly["00"]["uploaded"], 1)
        self.assertEqual(d21.hourly["00"]["unchanged"], 1)

    def test_upload_streak_across_consecutive_uploads(self):
        lines = [
            "2026-07-21 10:00:00 uploaded 23 packets",
            "2026-07-21 10:01:00 uploaded 23 packets",
            "2026-07-21 10:02:00 uploaded 23 packets",
            "2026-07-21 10:03:00 unchanged",
            "2026-07-21 10:04:00 uploaded 23 packets",
        ]
        day = parse_log_lines(lines)["2026-07-21"]
        self.assertEqual(day.max_upload_streak, 3)
        self.assertEqual(day.upload_bursts, 2)

    def test_filter_and_report(self):
        days = parse_log_lines(SAMPLE.splitlines())
        only = filter_days(days, day="2026-07-21")
        self.assertEqual(len(only), 1)
        report = format_report(only, hourly=True)
        self.assertIn("2026-07-21", report)
        self.assertIn("top retries", report)
        self.assertIn("GATT Invalid PDU", report)
        self.assertIn("hourly", report)

    def test_winerror_bucket(self):
        lines = ["2026-07-21 12:00:00 retry: [WinError -2147418113] 乱七八糟"]
        day = parse_log_lines(lines)["2026-07-21"]
        self.assertEqual(day.retries["WinError -2147418113"], 1)

    def test_load_log_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "dashboard.log"
            path.write_text(SAMPLE + "\n", encoding="utf-8")
            days = load_log(path)
        self.assertEqual(days["2026-07-20"].uploaded, 1)

    def test_rotated_files_keep_dates_streaks_and_legacy_encodings(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "dashboard.log"
            Path(f"{path}.5").write_text(
                "2026-07-20 23:59:00 service-error 中文\n2026-07-20 23:59:01 uploaded 23 packets\n",
                encoding="gbk",
            )
            Path(f"{path}.1").write_text(
                "2026-07-20 23:59:02 uploaded 23 packets\n2026-07-21 00:00:00 uploaded 7 packets\n",
                encoding="utf-8-sig",
            )
            path.write_text(
                "2026-07-21 00:00:01 uploaded 7 packets\n2026-07-21 00:00:02 service-error échec\n",
                encoding="cp1252",
            )
            days = load_log(path)
        for day in days.values():
            self.assertEqual(day.uploaded, 2)
            self.assertEqual(day.max_upload_streak, 2)
            self.assertEqual(day.upload_bursts, 1)
            self.assertEqual(day.service_error, 1)
        self.assertEqual(days["2026-07-21"].packets, 14)

    def test_load_log_uses_bounded_memory_and_retries_late_decode_errors(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "dashboard.log"
            count = 20_000
            path.write_bytes(
                b"2026-07-21 10:00:00 unchanged\n" * count
                + "2026-07-21 10:01:00 service-error 中文\n".encode("gbk")
            )
            tracemalloc.start()
            try:
                days = load_log(path)
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
        self.assertEqual(days["2026-07-21"].unchanged, count)
        self.assertEqual(days["2026-07-21"].service_error, 1)
        self.assertLess(peak, 512 * 1024)


@unittest.skipUnless(os.name == "nt" and shutil.which("powershell.exe"), "Windows PowerShell required")
class WindowsLogTests(unittest.TestCase):
    def run_wrapper(self, root):
        runner = root / "run-background.ps1"
        shutil.copyfile(Path(__file__).resolve().parents[1] / runner.name, runner)
        return subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(runner),
             "-LogMaxBytes", "1024"],
            capture_output=True, text=True, errors="replace", timeout=30,
        )

    def test_rotation_keeps_complete_entries_and_fixed_backup_count(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / "logs" / "dashboard.log"
            path.parent.mkdir()
            seed = "x" * 900 + "\n"
            path.write_text(seed, encoding="utf-8")
            for index in range(1, 5):
                Path(f"{path}.{index}").write_text(f"previous {index}", encoding="utf-8")
            Path(f"{path}.5").write_text("expired", encoding="utf-8")
            result = self.run_wrapper(root)
            self.assertEqual(result.returncode, 1)  # No Python environment in this synthetic project.
            self.assertEqual(Path(f"{path}.5").read_text(encoding="utf-8"), "previous 4")
            self.assertTrue(Path(f"{path}.1").read_text(encoding="utf-8").startswith(seed))
            self.assertEqual(len(list(path.parent.iterdir())), 6)
            self.assertTrue(all(p.stat().st_size <= 1024 for p in path.parent.iterdir()))
            day = next(iter(load_log(path).values()))
            self.assertEqual((day.service_start, day.service_error, day.service_exit), (1, 1, 1))

    def test_read_only_log_fails_without_rotation_or_truncation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / "logs" / "dashboard.log"
            path.parent.mkdir()
            path.write_text("preserve", encoding="utf-8")
            path.chmod(stat.S_IREAD)
            try:
                result = self.run_wrapper(root)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("read-only", result.stderr)
                self.assertEqual(path.read_text(encoding="utf-8"), "preserve")
                self.assertEqual(len(list(path.parent.iterdir())), 1)
            finally:
                path.chmod(stat.S_IREAD | stat.S_IWRITE)

    def test_wrapper_preserves_child_exit_code_and_standard_error(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            venv.EnvBuilder(with_pip=False).create(root / ".venv")
            (root / "codex_eink.py").write_text(
                "import sys\nprint('uploaded 23 packets')\nprint('synthetic stderr', file=sys.stderr)\nsys.exit(7)\n",
                encoding="utf-8",
            )
            result = self.run_wrapper(root)
            self.assertEqual(result.returncode, 7, result.stderr)
            text = (root / "logs" / "dashboard.log").read_text(encoding="utf-8-sig")
            self.assertIn("uploaded 23 packets", text)
            self.assertIn("synthetic stderr", text)
            self.assertIn("service-exit code=7", text)


if __name__ == "__main__":
    unittest.main()
