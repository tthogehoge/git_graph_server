import os
import shutil
import subprocess
import unittest
from pathlib import Path

from tests.ui_server import start_ui_server

HERE = Path(__file__).resolve().parent
NODE = shutil.which("node")


def jsdom_available():
    if not NODE:
        return False
    return subprocess.run([NODE, "-e", 'require("jsdom")'], capture_output=True, env=os.environ, check=False).returncode == 0


@unittest.skipUnless(jsdom_available(), "node と jsdom が必要")
class FileMenuUiTests(unittest.TestCase):
    """左ペイン・右ペインの右クリックメニュー (git add / reset / checkout / 削除 / 移動 / 新規 / ログ) を、
    いろいろなステージの状態のファイルに対して、実サーバー (別プロセス) と実際の /files ページ (jsdom) で通しで操作する。"""

    def setUp(self):
        files = {"a.txt": "a base\n", "b.txt": "b base\n", "c.txt": "c base\n", "d.txt": "d base\n", "dir/e.txt": "e base\n", "dir/f.txt": "f base\n", "sub/g.txt": "g base\n", "mixdir/t.txt": "t base\n"}
        self.repo, self.port = start_ui_server(self, files, {"new.txt": "new\n", "gone.txt": "gone\n", "mixdir/u.txt": "u\n"})  # new.txt / gone.txt / mixdir/u.txt は未追跡

        def git(*args):
            subprocess.run(["git", "-C", self.repo, *args], check=True, capture_output=True)

        def append(name, text):
            with open(Path(self.repo, name), "a", encoding="utf-8") as f:
                f.write(text)

        append("a.txt", "a mod\n")  # 未ステージ
        append("b.txt", "b mod\n")  # ステージ済み
        git("add", "b.txt")
        append("c.txt", "c mod1\n")  # ステージ済みと未ステージの両方 (MM)
        git("add", "c.txt")
        append("c.txt", "c mod2\n")
        append("dir/e.txt", "e mod\n")  # フォルダの中の未ステージ

    def test_context_menu_operations(self):
        env = dict(os.environ, GG_BASE=f"http://127.0.0.1:{self.port}", GG_REPO=self.repo)
        r = subprocess.run([NODE, str(HERE / "file_menu_ui_behavior.js")], capture_output=True, text=True, encoding="utf-8", env=env, check=False, timeout=240)
        self.assertEqual(r.returncode, 0, r.stderr or r.stdout)


if __name__ == "__main__":
    unittest.main()
