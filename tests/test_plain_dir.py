import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
NODE = shutil.which("node")


def jsdom_available():
    if not NODE:
        return False
    return subprocess.run([NODE, "-e", 'require("jsdom")'], capture_output=True, env=os.environ, check=False).returncode == 0


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class PlainDirTests(unittest.TestCase):
    """git リポジトリではないフォルダを、ファイルマネージャとして開く (--plain / 設定画面) を、実サーバーで確かめる。"""

    def start(self, folder, *args):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        proc = subprocess.Popen([sys.executable, str(ROOT / "git_graph_server.py"), folder, "--port", str(port), "--lang", "en",
                                 "--allow-write", *args], cwd=str(ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def stop():
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        self.addCleanup(stop)
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                build_opener(NoRedirect).open(f"http://127.0.0.1:{port}/", timeout=1)
            except HTTPError:
                return f"http://127.0.0.1:{port}"
            except OSError:
                time.sleep(0.1)
            else:
                return f"http://127.0.0.1:{port}"
        self.fail("サーバーが起動しない")

    def make_dir(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = os.path.realpath(tmp.name)
        os.makedirs(os.path.join(root, "sub", "deep"))
        for rel, text in {"a.txt": "hello\n", "sub/b.md": "foo bar\n", "sub/deep/c.txt": "x\n"}.items():
            Path(root, rel).write_text(text, encoding="utf-8")
        return root

    def get(self, base, path):
        with urlopen(base + path, timeout=10) as r:
            return json.loads(r.read())

    def post(self, base, path, body):
        req = Request(base + path, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except HTTPError as e:
            return e.code, e.read().decode("utf-8")

    def test_browse_and_search(self):
        root = self.make_dir()
        base = self.start(root, "--plain")
        try:
            build_opener(NoRedirect).open(base + "/")
            self.fail("/ はファイル画面へ移るはず")
        except HTTPError as e:
            self.assertEqual((e.code, e.headers["Location"]), (302, "/files?hash=WIP"))
        tree = self.get(base, "/api/tree?hash=WIP&path=")
        self.assertEqual([(x["name"], x["type"]) for x in tree["entries"]], [("sub", "tree"), ("a.txt", "blob")])
        self.assertEqual([x["name"] for x in self.get(base, "/api/tree?hash=WIP&path=sub")["entries"]], ["deep", "b.md"])
        f = self.get(base, "/api/file?hash=WIP&path=a.txt")
        self.assertEqual((f["content"], f["editable"]), ("hello\n", True))
        self.assertEqual([h["path"] for h in self.get(base, "/api/repo-find?hash=WIP&q=c.t")["hits"]], ["sub/deep/c.txt"])
        self.assertEqual(self.get(base, "/api/repo-grep?hash=WIP&q=foo")["hits"], [{"path": "sub/b.md", "line": 1, "text": "foo bar"}])
        self.assertEqual(self.get(base, "/api/branches")["commits"], [])  # git が要る一覧は、空で返る
        self.assertEqual(self.get(base, "/api/tree-log?hash=WIP&path=")["commits"], {})
        with urlopen(base + "/files?hash=abcdef1") as r:  # コミットは無いので、どんな hash でも作業フォルダの表示になる
            page = r.read().decode("utf-8")
        self.assertIn('data-plain="1"', page)
        self.assertIn("const PLAIN_DIR = true", page)
        for path in ("/api/log?rev=HEAD", "/api/blame?hash=WIP&path=a.txt", "/archive"):
            with self.assertRaises(HTTPError) as cm:
                urlopen(base + path)
            self.assertEqual(cm.exception.code, 400, path)

    def test_write_operations_without_git(self):
        root = self.make_dir()
        base = self.start(root, "--plain")
        self.assertEqual(self.post(base, "/api/file-create", {"path": "new.txt"})[0], 200)
        self.assertEqual(self.post(base, "/api/dir-create", {"path": "nd/x"})[0], 200)
        sha = self.get(base, "/api/file?hash=WIP&path=a.txt")["sha"]
        self.assertEqual(self.post(base, "/api/file-save", {"path": "a.txt", "content": "changed\n", "sha": sha})[0], 200)
        self.assertEqual(Path(root, "a.txt").read_text(encoding="utf-8"), "changed\n")
        self.assertEqual(self.post(base, "/api/file-move", {"src": "new.txt", "dest": "nd/new2.txt"})[0], 200)
        self.assertEqual(self.post(base, "/api/file-move", {"paths": ["a.txt"], "dest_dir": "nd"})[0], 200)
        self.assertEqual(self.post(base, "/api/files-copy", {"paths": ["nd/a.txt"], "dest_dir": "sub"})[0], 200)
        self.assertEqual(self.post(base, "/api/file-upload", {"path": "up.bin", "data": "aGk="})[0], 200)
        self.assertEqual(self.post(base, "/api/files-delete", {"paths": ["sub/deep", "up.bin"]})[0], 200)
        left = sorted(str(p.relative_to(root)).replace(os.sep, "/") for p in Path(root).rglob("*"))
        self.assertEqual(left, ["nd", "nd/a.txt", "nd/new2.txt", "nd/x", "sub", "sub/a.txt", "sub/b.md"])
        self.assertFalse(Path(root, ".git").exists() or Path(root, ".git_graph.json").exists())  # フォルダには、何も作らない
        for path in ("/api/stage", "/api/checkout", "/api/undo", "/api/prefs", "/api/commit-graph"):
            code, _ = self.post(base, path, {"paths": ["a"], "prefs": {}})
            self.assertEqual(code, 400, path)
        code, _ = self.post(base, "/api/files-delete", {"paths": ["nd"], "cached": True})
        self.assertEqual(code, 400)

    def test_plain_on_a_git_repo_opens_it_normally(self):
        root = self.make_dir()
        subprocess.run(["git", "init", "-q", root], check=True)
        base = self.start(root, "--plain")
        with urlopen(base + "/") as r:
            self.assertIn("graph", r.read().decode("utf-8").lower())
        self.assertIsNotNone(self.get(base, "/api/head")["branch"])  # git の応答 (フォルダ用の空の応答ではない)
        self.assertEqual([x["name"] for x in self.get(base, "/api/tree?hash=WIP&path=")["entries"]], ["sub", "a.txt"])

    def test_setup_page_opens_a_plain_folder(self):
        root = self.make_dir()
        base = self.start(root)  # --plain なし: 設定画面
        with urlopen(base + "/") as r:
            self.assertIn("setupPlainOpen", r.read().decode("utf-8"))
        code, body = self.post(base, "/api/setup", {"path": root, "url": "", "plain": True})
        self.assertEqual((code, body["ok"]), (200, True))
        self.assertEqual([x["name"] for x in self.get(base, "/api/tree?hash=WIP&path=")["entries"]], ["sub", "a.txt"])
        code, _ = self.post(base, "/api/setup", {"path": root, "url": "", "plain": True})
        self.assertEqual(code, 400)  # もう開いている

    @unittest.skipUnless(jsdom_available(), "node と jsdom が必要")
    def test_files_page_in_plain_folder(self):
        base = self.start(self.make_dir(), "--plain")
        r = subprocess.run([NODE, str(HERE / "plain_dir_ui_behavior.js")], capture_output=True, text=True, encoding="utf-8",
                           env=dict(os.environ, GG_BASE=base), check=False, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr or r.stdout)


if __name__ == "__main__":
    unittest.main()
