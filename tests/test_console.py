import os
import tempfile
import time
import unittest

from git_graph import app_state as state, console
from git_graph.i18n import UserError


class ConsoleApiTests(unittest.TestCase):
    """バックグラウンドコマンド実行 (/api/console-*) の API 統合テスト。"""

    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.previous_repo = state.REPO
        state.REPO = cls.temp_dir.name

    @classmethod
    def tearDownClass(cls):
        cls.stop_all()
        state.REPO = cls.previous_repo
        cls.temp_dir.cleanup()

    @classmethod
    def stop_all(cls):
        for job in list(console._jobs.values()):
            if job["proc"].poll() is None:
                try:
                    job["proc"].kill()
                except OSError:
                    pass
                job["proc"].wait()

    def tearDown(self):
        self.stop_all()

    def test_run_collects_output_and_exit_code(self):
        r = console.api_console_run({"cmd": "echo hello; echo err >&2; exit 3"})
        self.assertIn("root", r)
        for _ in range(100):
            out = console.api_console_output({"id": [str(r["id"])]})
            if not out["running"]:
                break
            time.sleep(0.05)
        self.assertFalse(out["running"])
        self.assertEqual(out["exit"], 3)
        self.assertEqual(out["text"], "hello\nerr\n")
        self.assertEqual(out["cmd"], "echo hello; echo err >&2; exit 3")

    def test_output_offset_returns_only_new_bytes(self):
        r = console.api_console_run({"cmd": "printf abcdef"})
        for _ in range(100):
            out = console.api_console_output({"id": [str(r["id"])]})
            if not out["running"]:
                break
            time.sleep(0.05)
        first_offset = out["offset"]
        again = console.api_console_output({"id": [str(r["id"])], "offset": [str(first_offset)]})
        self.assertEqual(again["text"], "")
        self.assertEqual(again["offset"], first_offset)

    def test_run_uses_the_repo_as_working_directory(self):
        r = console.api_console_run({"cmd": "pwd"})
        for _ in range(100):
            out = console.api_console_output({"id": [str(r["id"])]})
            if not out["running"]:
                break
            time.sleep(0.05)
        self.assertEqual(os.path.realpath(out["text"].strip()), os.path.realpath(self.temp_dir.name))

    def test_stop_terminates_a_running_command(self):
        r = console.api_console_run({"cmd": "sleep 30"})
        time.sleep(0.2)
        self.assertTrue(console.api_console_output({"id": [str(r["id"])]})["running"])
        console.api_console_stop({"id": r["id"]})
        for _ in range(100):
            out = console.api_console_output({"id": [str(r["id"])]})
            if not out["running"]:
                break
            time.sleep(0.05)
        self.assertFalse(out["running"])
        self.assertNotEqual(out["exit"], 0)

    def test_unknown_job_and_bad_cmd_are_errors(self):
        with self.assertRaises(UserError):
            console.api_console_output({"id": ["999999"]})
        with self.assertRaises(UserError):
            console.api_console_stop({"id": 999999})
        with self.assertRaises(ValueError):
            console.api_console_run({"cmd": "   "})
        with self.assertRaises(ValueError):
            console.api_console_run({})

    def test_rerun_replaces_the_finished_job_in_the_list(self):
        old = console.api_console_run({"cmd": "true"})["id"]
        console._jobs[old]["proc"].wait()
        new = console.api_console_run({"cmd": "true", "replace": old})["id"]
        ids = [job["id"] for job in console.api_console_jobs({})["jobs"]]
        self.assertIn(new, ids)
        self.assertNotIn(old, ids)

    def test_replace_keeps_a_running_job(self):
        old = console.api_console_run({"cmd": "sleep 30"})["id"]
        console.api_console_run({"cmd": "true", "replace": old})
        self.assertIn(old, [job["id"] for job in console.api_console_jobs({})["jobs"]])

    def test_old_finished_jobs_are_pruned(self):
        for _ in range(console.KEEP_JOBS + 2):
            console.api_console_run({"cmd": "true"})
        # 実行が終わってから掃除されるので、終わるのを待ってもう 1 回まわす
        for _ in range(100):
            if all(job["proc"].poll() is not None for job in console._jobs.values()):
                break
            time.sleep(0.05)
        console.api_console_run({"cmd": "true"})
        done = [n for n, job in console._jobs.items() if job["proc"].poll() is not None]
        self.assertLessEqual(len(done), console.KEEP_JOBS)
