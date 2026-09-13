from pathlib import Path
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import venv


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class WindowsTaskScriptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.installer = (PROJECT_ROOT / "install-task.ps1").read_text(encoding="utf-8")
        cls.runner = (PROJECT_ROOT / "run-background.ps1").read_text(encoding="utf-8")
        cls.launcher = (PROJECT_ROOT / "launch-hidden.vbs").read_text(encoding="utf-8")

    def test_task_is_allowed_to_run_on_battery(self) -> None:
        self.assertIn("-AllowStartIfOnBatteries", self.installer)
        self.assertIn("-DontStopIfGoingOnBatteries", self.installer)

    def test_task_has_one_minute_watchdog_trigger(self) -> None:
        self.assertIn("$watchdogTrigger", self.installer)
        self.assertIn("-RepetitionInterval (New-TimeSpan -Minutes 1)", self.installer)
        self.assertIn("-Trigger $logonTrigger, $watchdogTrigger", self.installer)

    def test_runner_invokes_venv_python_directly(self) -> None:
        self.assertIn(".venv\\Scripts\\python.exe", self.runner)
        self.assertNotIn("start.ps1", self.runner)

    def test_runner_records_process_lifecycle(self) -> None:
        self.assertIn("service-start", self.runner)
        self.assertIn("service-exit", self.runner)

    def test_runner_loads_the_deployed_dashboard_config(self) -> None:
        self.assertIn("$configPath", self.runner)
        self.assertIn("--config $configPath", self.runner)

    def test_task_uses_waiting_hidden_launcher(self) -> None:
        self.assertIn("System32\\wscript.exe", self.installer)
        self.assertIn("launch-hidden.vbs", self.installer)
        self.assertIn("shell.Run(command, 0, True)", self.launcher)
        self.assertIn("WScript.Quit exitCode", self.launcher)

    @unittest.skipUnless(os.name == 'nt' and shutil.which('powershell.exe'), 'Windows PowerShell required')
    def test_manual_start_loads_local_config_and_allows_explicit_override(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            venv.EnvBuilder(with_pip=False).create(root / '.venv')
            shutil.copyfile(PROJECT_ROOT / 'start.ps1', root / 'start.ps1')
            (root / 'config.json').write_text('{}')
            (root / 'codex_eink.py').write_text(
                "import argparse,json\np=argparse.ArgumentParser()\np.add_argument('--config')\np.add_argument('command')\nprint(json.dumps(vars(p.parse_args())))\n"
            )
            for options, expected in [([], str(root / 'config.json')), (['--config', 'custom.json'], 'custom.json')]:
                result = subprocess.run(
                    ['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(root / 'start.ps1'), *options, 'preview'],
                    capture_output=True, text=True, timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout)['config'], expected)


if __name__ == "__main__":
    unittest.main()
