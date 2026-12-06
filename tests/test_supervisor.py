"""Offline tests for the Windows-safe auto-reload supervisor."""

from __future__ import annotations

import contextlib
import io
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import main


def _is_pid_running(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes

        synchronize = 0x00100000
        query_limited = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(synchronize | query_limited, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == 259  # STILL_ACTIVE
            return False
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _wait_until(predicate, timeout: float = 5.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


class SupervisorTests(unittest.TestCase):
    def test_watch_filters_venv_and_pycache_and_tracks_py_and_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / "app.py").write_text("x = 1\n", encoding="utf-8")
            (root / ".env").write_text("TORN_API_KEY=abc\n", encoding="utf-8")
            (root / ".venv").mkdir()
            (root / ".venv" / "ignored.py").write_text("x = 2\n", encoding="utf-8")
            (root / "__pycache__").mkdir()
            (root / "__pycache__" / "ignored.py").write_text("x = 3\n", encoding="utf-8")

            watched = main.collect_watched_mtimes(root)
            self.assertIn("app.py", watched)
            self.assertIn(".env", watched)
            self.assertNotIn(".venv/ignored.py", watched)
            self.assertNotIn("__pycache__/ignored.py", watched)

    def test_touching_py_file_triggers_clean_worker_restart_and_shutdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            pid_log = root / "pids.txt"
            worker_script = root / "dummy_worker.py"
            watched_mod = root / "strategy.py"

            worker_script.write_text(
                (
                    "import os, signal, sys, time\n"
                    "with open(sys.argv[1], 'a', encoding='utf-8') as f:\n"
                    "    f.write(f'{os.getpid()}\\n')\n"
                    "running = True\n"
                    "def stop(_s, _f):\n"
                    "    global running\n"
                    "    running = False\n"
                    "signal.signal(signal.SIGTERM, stop)\n"
                    "signal.signal(signal.SIGINT, stop)\n"
                    "while running:\n"
                    "    time.sleep(0.05)\n"
                ),
                encoding="utf-8",
            )
            watched_mod.write_text("VAL = 1\n", encoding="utf-8")

            stop_event = threading.Event()
            buf = io.StringIO()
            result_box: dict[str, int] = {}

            def _run() -> None:
                with contextlib.redirect_stdout(buf):
                    result_box["rc"] = main.run_supervisor(
                        watch_dir=root,
                        poll_interval=0.15,
                        debounce_seconds=0.15,
                        crash_retry_seconds=60.0,
                        worker_cmd=[sys.executable, str(worker_script), str(pid_log)],
                        stop_event=stop_event,
                        install_signal_handlers=False,
                    )

            t = threading.Thread(target=_run, daemon=True)
            t.start()

            def _read_pids() -> list[int]:
                if not pid_log.exists():
                    return []
                return [int(line) for line in pid_log.read_text(encoding="utf-8").splitlines() if line.strip()]

            self.assertTrue(_wait_until(lambda: len(_read_pids()) >= 1), "Initial worker never started")
            pid1 = _read_pids()[0]

            # Modify strategy.py and bump mtime explicitly to trigger reload
            watched_mod.write_text("VAL = 2\n", encoding="utf-8")
            curr_mt = os.path.getmtime(watched_mod)
            os.utime(watched_mod, (curr_mt + 5, curr_mt + 5))

            self.assertTrue(_wait_until(lambda: len(_read_pids()) >= 2), "Worker did not restart on file touch")
            pid2 = _read_pids()[1]
            self.assertNotEqual(pid1, pid2)
            self.assertTrue(_wait_until(lambda: not _is_pid_running(pid1)), "Old worker PID still running")

            # Clean shutdown via stop_event
            stop_event.set()
            t.join(timeout=5.0)
            self.assertFalse(t.is_alive())
            self.assertEqual(result_box.get("rc"), 0)
            self.assertTrue(_wait_until(lambda: not _is_pid_running(pid2)), "New worker left orphan process")

            out = buf.getvalue()
            self.assertIn("[AUTO-RELOAD]", out)
            self.assertIn("Detected code change in strategy.py. Restarting monitor...", out)

    def test_crash_recovery_waits_and_restarts_on_file_edit(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            pid_log = root / "pids.txt"
            crash_flag = root / "should_crash.txt"
            crash_flag.write_text("1", encoding="utf-8")
            worker_script = root / "flaky_worker.py"

            worker_script.write_text(
                (
                    "import os, sys, time\n"
                    "from pathlib import Path\n"
                    "with open(sys.argv[1], 'a', encoding='utf-8') as f:\n"
                    "    f.write(f'{os.getpid()}\\n')\n"
                    "flag = Path(sys.argv[2])\n"
                    "if flag.exists():\n"
                    "    sys.exit(2)\n"
                    "while True:\n"
                    "    time.sleep(0.05)\n"
                ),
                encoding="utf-8",
            )

            stop_event = threading.Event()
            buf = io.StringIO()
            err_buf = io.StringIO()

            def _run() -> None:
                with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err_buf):
                    main.run_supervisor(
                        watch_dir=root,
                        poll_interval=0.15,
                        debounce_seconds=0.15,
                        crash_retry_seconds=60.0,
                        worker_cmd=[sys.executable, str(worker_script), str(pid_log), str(crash_flag)],
                        stop_event=stop_event,
                        install_signal_handlers=False,
                    )

            t = threading.Thread(target=_run, daemon=True)
            t.start()

            self.assertTrue(
                _wait_until(lambda: "Worker exited unexpectedly (code 2)" in err_buf.getvalue()),
                "Supervisor did not log unexpected worker exit",
            )

            # Remove crash condition and touch worker_script
            crash_flag.unlink()
            mt = os.path.getmtime(worker_script)
            os.utime(worker_script, (mt + 5, mt + 5))

            self.assertTrue(
                _wait_until(
                    lambda: pid_log.exists() and len(pid_log.read_text(encoding="utf-8").splitlines()) >= 2
                ),
                "Supervisor did not recover after file edit",
            )
            pids = [int(x) for x in pid_log.read_text(encoding="utf-8").splitlines() if x.strip()]

            stop_event.set()
            t.join(timeout=5.0)
            self.assertTrue(_wait_until(lambda: not _is_pid_running(pids[-1])))

    def test_ctrl_c_clean_shutdown_in_subprocess(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            pid_log = root / "pids.txt"
            worker_script = root / "sleep_worker.py"
            worker_script.write_text(
                (
                    "import os, sys, time\n"
                    "with open(sys.argv[1], 'a', encoding='utf-8') as f:\n"
                    "    f.write(f'{os.getpid()}\\n')\n"
                    "while True:\n"
                    "    time.sleep(0.05)\n"
                ),
                encoding="utf-8",
            )

            runner_code = (
                "import sys; from pathlib import Path; "
                f"sys.path.insert(0, {str(config_dir := str(Path(__file__).resolve().parent.parent))!r}); "
                "import main; "
                f"raise SystemExit(main.run_supervisor(watch_dir=Path({str(root)!r}), "
                "poll_interval=0.2, debounce_seconds=0.1, "
                f"worker_cmd=[sys.executable, {str(worker_script)!r}, {str(pid_log)!r}]))"
            )

            popen_kwargs: dict = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "text": True}
            if sys.platform == "win32":
                popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP

            sup_proc = subprocess.Popen([sys.executable, "-c", runner_code], **popen_kwargs)
            try:
                self.assertTrue(
                    _wait_until(lambda: pid_log.exists() and len(pid_log.read_text(encoding="utf-8").splitlines()) >= 1),
                    "Subprocess supervisor did not spawn worker",
                )
                worker_pid = int(pid_log.read_text(encoding="utf-8").splitlines()[0])

                if sys.platform == "win32":
                    sup_proc.send_signal(signal.CTRL_BREAK_EVENT)
                else:
                    sup_proc.send_signal(signal.SIGINT)

                stdout_data, _stderr_data = sup_proc.communicate(timeout=5.0)
                self.assertEqual(sup_proc.returncode, 0, f"Unexpected exit code: {sup_proc.returncode}")
                self.assertIn("Supervisor stopped cleanly.", stdout_data)
                self.assertTrue(_wait_until(lambda: not _is_pid_running(worker_pid)), "Orphan worker remained")
            finally:
                if sup_proc.poll() is None:
                    sup_proc.kill()
                    sup_proc.wait(timeout=3.0)


if __name__ == "__main__":
    unittest.main()
