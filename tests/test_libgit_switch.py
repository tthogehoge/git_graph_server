import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from git_graph import libgit

ROOT = Path(__file__).resolve().parent.parent


class FakePygit2:
    """pygit2 が入っているかのように見せる (入っていない環境でも、切り替えを確かめられる)。"""


class Pygit2SwitchTests(unittest.TestCase):
    """pygit2 (libgit2) は、既定では使わず Git CLI で読む。頼まれたときだけ使う。
    libgit2 は、ファイルを握ったままにして、ロックの問題を起こしがちなため。"""

    def setUp(self):
        self.was_enabled = libgit.available()
        self.addCleanup(libgit.set_enabled, self.was_enabled)

    def test_it_is_off_by_default_even_when_pygit2_is_installed(self):
        with mock.patch.object(libgit, "pygit2", FakePygit2()), mock.patch.object(libgit, "_enabled", False), \
                mock.patch.dict(os.environ, {libgit.ENV_NAME: ""}):  # (環境変数で有効にしてテストを流しても、ここは「頼まれていない」状態で確かめる)
            self.assertTrue(libgit.installed())
            self.assertFalse(libgit.available())  # 入っていても、頼まれなければ使わない
            self.assertEqual(libgit.configure(False, {}), "off")
            self.assertFalse(libgit.available())

    def test_set_enabled_turns_it_on_and_off_and_cannot_turn_on_without_pygit2(self):
        with mock.patch.object(libgit, "pygit2", FakePygit2()), mock.patch.object(libgit, "_enabled", False):
            self.assertTrue(libgit.set_enabled(True))
            self.assertTrue(libgit.available())
            self.assertFalse(libgit.set_enabled(False))
            self.assertFalse(libgit.available())
        with mock.patch.object(libgit, "pygit2", None), mock.patch.object(libgit, "_enabled", False):
            self.assertFalse(libgit.installed())
            self.assertFalse(libgit.set_enabled(True))  # 入っていなければ、有効にできない
            self.assertFalse(libgit.available())

    def test_turning_it_off_lets_go_of_the_cached_repository(self):
        dropped = []
        with mock.patch.object(libgit, "pygit2", FakePygit2()), mock.patch.object(libgit, "_enabled", True), \
                mock.patch.object(libgit, "_drop_repo_unlocked", side_effect=lambda: dropped.append(1)):
            libgit.set_enabled(False)
        self.assertEqual(dropped, [1])  # .git のファイルを握ったままにしない

    def test_configure_from_the_command_line_the_config_file_and_the_environment(self):
        for cli, config, env, expected in (
            (True, {}, "", "on"),  # --pygit2
            (False, {"pygit2": True}, "", "on"),  # 設定ファイルの "pygit2": true
            (False, {}, "1", "on"),  # 環境変数
            (False, {"pygit2": False}, "", "off"),
            (False, {"pygit2": "yes"}, "", "off"),  # 真偽値の true だけを受け付ける
            (False, None, "0", "off"),
        ):
            with mock.patch.object(libgit, "pygit2", FakePygit2()), mock.patch.object(libgit, "_enabled", False), \
                    mock.patch.dict(os.environ, {libgit.ENV_NAME: env}):
                self.assertEqual(libgit.configure(cli, config), expected, (cli, config, env))
                self.assertEqual(libgit.available(), expected == "on")
        with mock.patch.object(libgit, "pygit2", None), mock.patch.object(libgit, "_enabled", False):
            self.assertEqual(libgit.configure(True, {}), "missing")  # 頼まれたが、入っていない: Git CLI のまま
            self.assertFalse(libgit.available())

    def test_the_environment_variable_values(self):
        for value, expected in (("1", True), ("true", True), ("YES", True), (" on ", True), ("", False), ("0", False), ("no", False), ("off", False)):
            with mock.patch.dict(os.environ, {libgit.ENV_NAME: value}):
                self.assertEqual(libgit.env_requested(), expected, value)


class Pygit2StartupTests(unittest.TestCase):
    """起動したとき (--dot は、標準出力に DOT だけを出す)。案内は標準エラーへ。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = self.tmp.name
        for args in (("init", "-q", "-b", "main"), ("config", "user.email", "t@example.com"), ("config", "user.name", "t")):
            subprocess.run(["git", "-C", self.repo, *args], check=True, capture_output=True)
        Path(self.repo, "a.txt").write_text("a\n", encoding="utf-8")
        subprocess.run(["git", "-C", self.repo, "add", "."], check=True, capture_output=True)
        subprocess.run(["git", "-C", self.repo, "commit", "-qm", "init"], check=True, capture_output=True)

    def start(self, *args, env=None):
        full_env = {k: v for k, v in os.environ.items() if k != libgit.ENV_NAME}
        full_env.update(env or {})
        return subprocess.run([sys.executable, str(ROOT / "git_graph_server.py"), self.repo, "--dot", "--lang", "en", *args],
                              capture_output=True, text=True, encoding="utf-8", env=full_env, check=False, timeout=60)

    def test_default_start_does_not_mention_pygit2_and_prints_only_dot_on_stdout(self):
        r = self.start()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.startswith("digraph"), r.stdout[:80])
        self.assertNotIn("pygit2", r.stderr)

    @unittest.skipUnless(libgit.installed(), "pygit2 is not installed")
    def test_the_flag_and_the_environment_variable_turn_it_on(self):
        for r in (self.start("--pygit2"), self.start(env={libgit.ENV_NAME: "1"})):
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertTrue(r.stdout.startswith("digraph"), r.stdout[:80])  # 案内は標準エラーで、DOT を汚さない
            self.assertIn("Reading the repository with pygit2", r.stderr)

    @unittest.skipIf(libgit.installed(), "pygit2 is installed")
    def test_requesting_it_without_pygit2_warns_and_keeps_working(self):
        r = self.start("--pygit2")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.startswith("digraph"))
        self.assertIn("not installed", r.stderr)


if __name__ == "__main__":
    unittest.main()
