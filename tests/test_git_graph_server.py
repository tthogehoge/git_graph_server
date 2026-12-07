import calendar
import base64
import codecs
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import git_graph_server as app
from git_graph import app_state as state, engine
from git_graph.query import history as qh
from git_graph import graph as graph_module
from git_graph import pages as viewer
from git_graph import tmpdir
from git_graph.routing import ENGINE_ROUTES
from git_graph.i18n import tr
from git_graph.graph import MERGE_EDGE_COLOR as MERGE_COLOR
from tests.helpers import page_with_assets


class ParseStatusTests(unittest.TestCase):
    def test_parse_status_groups_changes_and_rename(self):
        raw = (
            "A  staged.txt\0"
            " M unstaged.txt\0"
            "?? untracked.txt\0"
            "UU conflicted.txt\0"
            "R  renamed.txt\0old-name.txt\0"
            "!! ignored.txt\0"
        )

        status = app.parse_status(raw)

        self.assertEqual(status["staged"], [
            {"path": "staged.txt", "old_path": None, "st": "A"},
            {"path": "renamed.txt", "old_path": "old-name.txt", "st": "R"},
        ])
        self.assertEqual(status["unstaged"], [
            {"path": "unstaged.txt", "old_path": None, "st": "M"},
        ])
        self.assertEqual(status["untracked"], [
            {"path": "untracked.txt", "st": "?", "label": "new_file"},
        ])
        self.assertEqual(status["conflicts"], [
            {"path": "conflicted.txt", "st": "U", "label": "label_conflict"},
        ])
        self.assertFalse(status["truncated"])

    def test_parse_status_limit_marks_truncated(self):
        status = app.parse_status(" M first\0 M second\0", limit=1)

        self.assertEqual([item["path"] for item in status["unstaged"]], ["first"])
        self.assertTrue(status["truncated"])

    def test_wip_count_counts_unique_paths_across_groups(self):
        status = {
            "staged": [{"path": "same"}],
            "unstaged": [{"path": "same"}],
            "untracked": [{"path": "new"}],
            "conflicts": [{"path": "conflict"}],
        }

        self.assertEqual(app.wip_count(status), 3)


class RouteRegistrationTests(unittest.TestCase):
    def test_api_routes_are_registered_with_method_and_path(self):
        self.assertIs(app.ROUTES[("GET", "/api/log")], app.api_log)
        self.assertIs(app.ROUTES[("GET", "/api/log-total")], app.api_log_total)
        self.assertIs(app.ROUTES[("POST", "/api/commit-graph")], app.api_commit_graph)
        self.assertIs(app.ROUTES[("GET", "/api/graph")], app.graph_payload)
        self.assertIs(app.ROUTES[("POST", "/api/push")], app.api_push)
        self.assertIs(app.ROUTES[("POST", "/api/shutdown")], app.api_shutdown)
        self.assertEqual(
            app.POST_ROUTES,
            {path: handler for (method, path), handler in app.ROUTES.items()
             if method == "POST"},
        )


class InstanceTempDirTests(unittest.TestCase):
    def tearDown(self):
        tmpdir.remove_instance_dir()

    def test_temp_dirs_are_grouped_under_one_instance_directory(self):
        a, b = tmpdir.make_temp_dir("diff"), tmpdir.make_temp_dir("snap")

        root = tmpdir.instance_dir()
        self.assertEqual(os.path.dirname(a), root)
        self.assertEqual(os.path.dirname(b), root)
        self.assertTrue(os.path.basename(a).startswith("diff_") and os.path.basename(b).startswith("snap_"))
        self.assertTrue(os.path.basename(root).startswith(f"git_graph_{os.getpid()}_"))
        self.assertEqual(os.path.dirname(root), tempfile.gettempdir())

    def test_remove_instance_dir_removes_everything_and_a_new_one_is_made_on_demand(self):
        leftover = tmpdir.make_temp_dir("restore")
        open(os.path.join(leftover, "index"), "w").close()
        root = tmpdir.instance_dir()

        tmpdir.remove_instance_dir()

        self.assertFalse(os.path.exists(root))
        self.assertTrue(os.path.isdir(tmpdir.make_temp_dir("diff")))

    def test_cleanup_stale_removes_only_dead_instances_and_old_legacy_dirs(self):
        with tempfile.TemporaryDirectory() as root:
            def make(name, age=0):
                path = os.path.join(root, name)
                os.makedirs(path)
                if age:
                    old = time.time() - age
                    os.utime(path, (old, old))
                return path
            dead = make("git_graph_111_abc")
            alive = make("git_graph_222_abc")
            mine = make(f"git_graph_{os.getpid()}_abc")
            legacy_old = make("git_graph_diff_xyz", age=tmpdir.LEGACY_KEEP_SECONDS + 60)
            legacy_new = make("git_graph_objects_xyz")
            other = make("unrelated_dir", age=10 * tmpdir.LEGACY_KEEP_SECONDS)
            with mock.patch.object(tmpdir, "pid_alive", lambda pid: pid == 222):
                tmpdir.cleanup_stale(root)

            self.assertFalse(os.path.exists(dead))
            self.assertFalse(os.path.exists(legacy_old))
            for kept in (alive, mine, legacy_new, other):
                self.assertTrue(os.path.exists(kept), kept)

    def test_only_tmpdir_module_creates_temp_directories(self):
        # 一時ディレクトリはすべて tmpdir.make_temp_dir() を通す (保存時の編集先と同じ場所の一時ファイル mkstemp は別)
        package = Path(tmpdir.__file__).parent
        offenders = [p.name for p in package.glob("*.py") if p.name != "tmpdir.py" and "mkdtemp(" in p.read_text(encoding="utf-8")]
        self.assertEqual(offenders, [])

    def test_pid_alive(self):
        self.assertTrue(tmpdir.pid_alive(os.getpid()))
        self.assertFalse(tmpdir.pid_alive(0))

    @unittest.skipUnless(os.path.isdir("/proc/self"), "/proc があるときだけ")
    def test_pid_alive_treats_an_unreaped_child_as_dead(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        try:
            for _ in range(100):  # 終了して、まだ wait していない (ゾンビの) 状態になるまで待つ
                with open(f"/proc/{child.pid}/stat", encoding="utf-8") as f:
                    if f.read().rpartition(")")[2].split()[0] == "Z":
                        break
                time.sleep(0.05)
            self.assertFalse(tmpdir.pid_alive(child.pid))
        finally:
            child.wait()

    def test_external_diff_temp_dirs_live_in_instance_dir_and_old_ones_are_removed(self):
        from git_graph import external
        old, fresh = tmpdir.make_temp_dir("diff"), tmpdir.make_temp_dir("diff")
        past = time.time() - external.TEMP_KEEP_SECONDS - 60
        os.utime(old, (past, past))

        external._cleanup_old_temp_dirs()

        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(fresh))


class RestartArgvTests(unittest.TestCase):
    def test_exec_argv_quotes_arguments_with_spaces_on_windows(self):
        from git_graph import server
        argv = ["C:\\Program Files\\Python\\python.exe", "git_graph_server.py", "--font", "Yu Gothic", "-C", "C:\\my repo"]
        with mock.patch.object(server, "os", SimpleNamespace(name="nt")):
            self.assertEqual(server.exec_argv(argv), [
                '"C:\\Program Files\\Python\\python.exe"', "git_graph_server.py", "--font", '"Yu Gothic"', "-C", '"C:\\my repo"'])
        with mock.patch.object(server, "os", SimpleNamespace(name="posix")):
            self.assertEqual(server.exec_argv(argv), argv)  # POSIX の execv はそのまま渡せる


class GitOutputParserTests(unittest.TestCase):
    def test_parse_name_status_handles_rename_and_regular_changes(self):
        raw = "M\0modified.txt\0R100\0old.txt\0new.txt\0A\0added.txt\0"

        self.assertEqual(app.parse_name_status(raw), {
            "modified.txt": ("M", None),
            "new.txt": ("R", "old.txt"),
            "added.txt": ("A", None),
        })

    def test_parse_numstat_handles_binary_files_and_renames(self):
        raw = "2\t1\ttext.txt\0-\t-\tbinary.dat\0"
        raw += "0\t0\t\0old.txt\0new.txt\0"

        self.assertEqual(app.parse_numstat(raw), [
            {"path": "text.txt", "old_path": None, "added": 2, "deleted": 1},
            {"path": "binary.dat", "old_path": None, "added": None, "deleted": None},
            {"path": "new.txt", "old_path": "old.txt", "added": 0, "deleted": 0},
        ])


class InputValidationTests(unittest.TestCase):
    def test_validate_file_path_accepts_repo_relative_paths(self):
        self.assertEqual(app.validate_file_path("src/module.py"), "src/module.py")
        self.assertEqual(app.validate_file_path(""), "")

    def test_validate_file_path_rejects_invalid_paths(self):
        for path in ("/absolute", "../outside", "src/../outside", "src//file", "a\0b"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                app.validate_file_path(path)

    def test_validate_file_path_can_require_nonempty_path(self):
        with self.assertRaises(ValueError):
            app.validate_file_path("", allow_empty=False)


class TextHandlingTests(unittest.TestCase):
    def test_truncate_width_accounts_for_wide_characters(self):
        self.assertEqual(app.truncate_width("a日本b", 4), "a日")
        self.assertEqual(app.truncate_width("abc", 3), "abc")

    def test_center_node_text_ignores_attribute_order_and_extra_attributes(self):
        # dot 2.42 形式と dot 16 形式 (先頭に xml:space が付く) のどちらも中央寄せする
        for text_tag in (
            '<text text-anchor="start" x="71.75" y="-11.75" font-size="14.00">',
            '<text xml:space="preserve" text-anchor="start" x="71.75" y="-11.75" font-size="14.00">',
            '<text x="71.75" y="-11.75" font-size="14.00">',  # anchor 属性がない形式
        ):
            svg = (
                '<svg><g id="node1" class="node">'
                '<polygon fill="white" stroke="none" points="-4,4 -4,-56 152,-56 152,4 -4,4"/>'
                + text_tag + ' </text></g></svg>'
            )
            fixed = app.center_node_text(svg)
            self.assertIn('x="74"', fixed, text_tag)
            self.assertIn('text-anchor="middle"', fixed, text_tag)

    def test_center_node_text_keeps_centered_and_edge_texts(self):
        svg = (
            '<svg><g id="node1" class="node">'
            '<polygon points="0,0 10,0 10,10 0,10"/>'
            '<text text-anchor="middle" x="5" y="8">a</text></g>'
            '<g id="edge1" class="edge">'
            '<text text-anchor="middle" x="30" y="40">lbl</text></g></svg>'
        )
        self.assertEqual(app.center_node_text(svg), svg)

    def test_decode_text_detects_utf8_and_bom(self):
        self.assertEqual(app.decode_text("日本語".encode()), ("日本語", "UTF-8"))
        self.assertEqual(
            app.decode_text(b"\xef\xbb\xbfhello"),
            ("hello", "UTF-8 (BOM)"),
        )

    def test_decode_text_detects_legacy_encoding_and_binary(self):
        text, encoding = app.decode_text("日本語".encode("cp932"))
        self.assertEqual(text, "日本語")
        self.assertEqual(encoding, "Shift_JIS (CP932)")
        self.assertEqual(app.decode_text(b"a\0b"), (None, None))

    def test_decode_text_recovers_truncated_utf8_tail(self):
        self.assertEqual(app.decode_text("helloあ".encode()[:-1], truncated=True), ("hello", "ASCII"))


class GitApiIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.repo = cls.temp_dir.name
        cls.previous_repo = state.REPO
        state.REPO = cls.repo

        cls.git("init", "-q")
        cls.git("config", "user.name", "Test User")
        cls.git("config", "user.email", "test@example.com")
        cls.git("branch", "-M", "main")

        os.makedirs(os.path.join(cls.repo, "src"))
        cls.write_file("README.md", "first version\n")
        cls.write_file("src/app.py", "print('hello')\n")
        cls.git("add", ".")
        cls.git("commit", "-q", "-m", "initial commit")
        cls.first_commit = cls.git("rev-parse", "HEAD").strip()
        cls.git("branch", "feature")
        cls.git("tag", "v1.0")

        cls.write_file("README.md", "second version\n")
        cls.write_file("new.txt", "new file\n")
        cls.git("add", ".")
        cls.git("commit", "-q", "-m", "update readme")
        cls.second_commit = cls.git("rev-parse", "HEAD").strip()

        cls.write_file("src/app.py", "print('updated')\n")
        cls.git("add", "src/app.py")
        cls.git("commit", "-q", "-m", "update application")
        cls.third_commit = cls.git("rev-parse", "HEAD").strip()

    @classmethod
    def tearDownClass(cls):
        state.REPO = cls.previous_repo
        cls.temp_dir.cleanup()

    @classmethod
    def git(cls, *args):
        return subprocess.check_output(
            ["git", "-C", cls.repo, *args],
            text=True,
            encoding="utf-8",
        )

    @classmethod
    def write_file(cls, path, content):
        with open(os.path.join(cls.repo, path), "w", encoding="utf-8") as file:
            file.write(content)

    def test_api_log_returns_commit_history_and_path_filter(self):
        result = app.api_log({"rev": [self.second_commit]})

        self.assertEqual(result["total"], 2)
        self.assertEqual([row[4] for row in result["commits"]], [
            "update readme",
            "initial commit",
        ])

        filtered = app.api_log({"rev": [self.second_commit], "path": ["src/app.py"]})
        self.assertEqual(filtered["total"], 1)
        self.assertEqual(filtered["commits"][0][0], self.first_commit)

    def test_api_log_includes_parents_for_merge_graph(self):
        result = app.api_log({"rev": [self.third_commit], "graph": ["1"]})
        self.assertEqual([row[5] for row in result["commits"]], [
            [self.second_commit],
            [self.first_commit],
            [],
        ])

        # path 指定時は、そのパスを変更したコミットへ書き換えた親を返す
        filtered = app.api_log({"rev": [self.third_commit], "path": ["src/app.py"], "graph": ["1"]})
        self.assertEqual([row[0] for row in filtered["commits"]], [self.third_commit, self.first_commit])
        self.assertEqual(filtered["commits"][0][5], [self.first_commit])

        # 範囲指定では範囲外の親を含めない
        ranged = app.api_log({"rev": [self.first_commit + ".." + self.third_commit], "graph": ["1"]})
        self.assertEqual([row[5] for row in ranged["commits"]], [[self.second_commit], []])

    def test_api_commit_includes_parent_and_changed_files(self):
        result = app.api_commit({"hash": [self.second_commit]})

        self.assertEqual(result["hash"], self.second_commit)
        self.assertEqual(result["parents"], [self.first_commit])
        self.assertEqual({item["path"] for item in result["files"]}, {"README.md", "new.txt"})
        # 変更の種類 (ファイル表示の M / A の印に使う)
        self.assertEqual({item["path"]: item["status"] for item in result["files"]}, {"README.md": "M", "new.txt": "A"})

    def test_name_status_marks_parses_git_show_output(self):
        from git_graph.query import history as qh
        raw = "M\0a.txt\0A\0dir/b.txt\0R100\0old.txt\0new.txt\0D\0gone.txt\0"
        self.assertEqual(qh._name_status_marks(raw), {"a.txt": "M", "dir/b.txt": "A", "new.txt": "R", "gone.txt": "D"})

    def test_render_diff_page_includes_favicon(self):
        page = app.render_diff_page({
            "hash": [self.second_commit],
            "path": ["README.md"],
        })

        self.assertIn("<link rel=\"icon\"", page)

    def test_api_tree_log_returns_last_commit_of_each_entry(self):
        def last(res):
            return {name: c[0] for name, c in res["commits"].items()}
        root = app.api_tree_log({"hash": [self.third_commit]})
        self.assertTrue(root["complete"])
        self.assertEqual(last(root), {"src": self.third_commit, "README.md": self.second_commit,
                                      "new.txt": self.second_commit})
        self.assertEqual(root["commits"]["src"][1:], [self.third_commit[:7], "Test User",
                                                      root["commits"]["src"][3], "update application"])
        # そのコミットの時点で見る (まだ後のコミットが無い)
        self.assertEqual(last(app.api_tree_log({"hash": [self.second_commit]}))["src"], self.first_commit)
        sub = app.api_tree_log({"hash": [self.third_commit], "path": ["src"]})
        self.assertEqual(last(sub), {"app.py": self.third_commit})
        for name, c in root["commits"].items():  # git log -1 と同じ答えになる
            self.assertEqual(c[0], self.git("log", "-1", "--format=%H", self.third_commit, "--", name).strip())
        with self.assertRaises(ValueError):
            app.api_tree_log({"hash": [self.third_commit], "path": ["../x"]})

    def test_api_tree_and_file_read_from_commit(self):
        tree = app.api_tree({"hash": [self.second_commit]})
        self.assertEqual([entry["name"] for entry in tree["entries"]], [
            "src",
            "README.md",
            "new.txt",
        ])
        self.assertEqual(tree["entries"][0]["type"], "tree")

        file_data = app.api_file({"hash": [self.second_commit], "path": ["README.md"]})
        self.assertEqual(file_data["content"], "second version\n")
        self.assertFalse(file_data["binary"])
        self.assertEqual(file_data["encoding"], "ASCII")

    def test_api_blame_returns_line_attribution(self):
        result = app.api_blame({"hash": [self.second_commit], "path": ["README.md"]})

        self.assertEqual(result["hash"], self.second_commit)
        self.assertEqual(result["path"], "README.md")
        self.assertEqual(result["lines"], [{
            "hash": self.second_commit,
            "line": 1,
            "author": "Test User",
            "date": self.git("show", "-s", "--format=%ad", "--date=short", self.second_commit).strip(),
            "subject": self.git("show", "-s", "--format=%s", self.second_commit).strip(),
            "content": "second version",
        }])

    def test_files_page_includes_blame_action(self):
        page = viewer.render_files_page()
        js, css = page_with_assets(page, ("js",)), page_with_assets(page, ("css",))

        self.assertIn('id="fileBlameBtn"', page)
        self.assertIn(".blame { display: table;", css)
        self.assertIn(".blame-author", css)
        self.assertIn(".blame-subject", css)
        self.assertIn('class="blame-commit commit-graph"', js)
        self.assertIn('class="blame-line" data-hash="', js)
        self.assertIn('ev.target.closest("tr.clickable, .blame-line")', js)
        self.assertIn('ev.target.closest("a.commit-graph")', js)
        self.assertIn('type: "git-graph-commit"', js)
        graph_assets = page_with_assets(app.render_main_page())
        self.assertIn('showTargetLog(ev.data.hash)', graph_assets)
        self.assertIn("showTargetLog(commitHash, true);", graph_assets)
        self.assertIn('api("/api/blame"', page_with_assets(page, ("js",)))

    def test_file_log_stays_in_file_view_and_can_open_graph(self):
        page = viewer.render_files_page()
        js = page_with_assets(page, ("js",))

        self.assertIn('id="fileGraphLogBtn" hidden', page)
        self.assertIn("fileLogBtn.onclick = () => { if (currentFile) openView(\"log\"); };", js)
        self.assertIn('showLogList(path, () => currentFile === path && currentView === "log");', js)  # このファイルのログ (パスで絞る)
        self.assertIn('api("/api/log", Object.assign({rev: rev, path: path, skip: skip, limit: CommitLog.CHUNK}, searchP, graphRow ? {graph: 1} : {}))', js)  # 続きは skip で読む。検索の条件を付けられる
        self.assertIn("CommitLog.rowHtml(c, {extraClass: LogSel.kinds(c[0], LogSel.load()), chips: refChips(c[0]), graphLink: true, graphTd: graphTd})", js)  # グラフのログと同じ行。対象 / A / B の行には、強調のクラスが付く
        self.assertIn('class="commit-graph" href="/?commit_hash=', js)
        self.assertIn('new URLSearchParams({hash: rowHash, file: currentFile})', js)
        self.assertIn('const dir = slash < 0 ? "" : currentFile.slice(0, slash);', js)
        self.assertIn('location.href = "/files?" + params', js)
        self.assertIn('location.href = "/?file_log_hash="', js)
        self.assertIn("グラフ画面で表示", js)
        self.assertNotIn("function logInTab()", page)
        app_js = page_with_assets(app.render_main_page())
        self.assertIn("showFileLogInGraph(fileLogHash, fileLogPath, true);", app_js)
        self.assertIn("showTargetLog(commitHash, true);", app_js)
        self.assertIn("replaceHistory, 0, {path: \"/api/log\"", app_js)

    def test_api_compare_returns_file_changes_between_commits(self):
        result = app.api_compare({
            "from": [self.first_commit],
            "to": [self.second_commit],
        })

        self.assertEqual(result["from"]["hash"], self.first_commit)
        self.assertEqual(result["to"]["hash"], self.second_commit)
        self.assertEqual({item["path"] for item in result["files"]}, {"README.md", "new.txt"})

    def test_commit_detail_file_diff_link_opens_changes_list(self):
        """「ファイル差分」は先頭ファイルではなく、変更一覧 (side=changes) を開く。"""
        app_js = page_with_assets(app.render_main_page())

        self.assertIn('&side=changes"', app_js)
        self.assertIn('esc(t("file_diff"))', app_js)
        self.assertNotIn('diffUrl({hash: c.hash}, c.files[0])', app_js)

    def test_wip_pane_file_diff_link_opens_changes_list(self):
        """WIP の「ファイル差分」も変更一覧 (side=changes) を開く。"""
        app_js = page_with_assets(app.render_main_page())

        self.assertIn('href="/files?hash=WIP&side=changes"', app_js)
        self.assertNotIn("diffUrl({}, files[0])", app_js)

    @unittest.skipUnless(shutil.which("dot"), "Graphviz dot is not installed")
    def test_build_graph_keeps_refs_and_collapses_intermediate_commits(self):
        opts = SimpleNamespace(
            revs=[],
            no_remotes=False,
            no_tags=False,
            include_tips=False,
            rankdir="BT",
            font="Helvetica",
            no_count=False,
            full_layout=False,
        )

        dot, nodes, edges = app.build_graph(opts)

        self.assertEqual(set(nodes), {self.first_commit, self.third_commit})
        self.assertEqual(edges, {
            f"{self.first_commit}->{self.third_commit}": {
                "from": self.first_commit,
                "to": self.third_commit,
            },
        })
        self.assertEqual(
            nodes[self.first_commit]["refs"],
            [
                {"name": "feature", "kind": "branch"},
                {"name": "v1.0", "kind": "tag"},
            ],
        )
        self.assertEqual(
            nodes[self.third_commit]["refs"],
            [
                {"name": "main", "kind": "current"},
                {"name": "HEAD", "kind": "head"},
            ],
        )
        # 間に省略したコミットがあるので実線 (個数のラベルも付けない)
        self.assertIn(f'"{self.first_commit}" -> "{self.third_commit}";', dot)
        self.assertNotIn("label", dot.split("-> ")[1])

        svg = subprocess.check_output(["dot", "-Tsvg"], input=dot.encode("utf-8"))
        self.assertIn(b"<svg", svg)

    def test_build_graph_respects_tag_and_count_options(self):
        opts = SimpleNamespace(
            revs=[],
            no_remotes=False,
            no_tags=True,
            include_tips=False,
            rankdir="BT",
            font="Helvetica",
            no_count=True,
            full_layout=False,
        )

        dot, nodes, _ = app.build_graph(opts)

        first_refs = nodes[self.first_commit]["refs"]
        self.assertNotIn("v1.0", {ref["name"] for ref in first_refs})
        self.assertNotIn("style=dashed", dot)  # 省略数を数えないので線種は区別しない


class LogSearchTests(unittest.TestCase):
    """ログの検索 (/api/log の hash / grep / author / committer / since / until / scope)。"""

    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.repo = cls.temp_dir.name
        cls.previous_repo = state.REPO
        state.REPO = cls.repo
        cls.git("init", "-q")
        cls.git("branch", "-M", "main")
        cls.c1 = cls.commit("a.txt", "Initial import", "Set up project", "Alice", "Alice", "2026-01-10T12:00:00")
        cls.c2 = cls.commit("a.txt", "Fix login bug", "Handles Auth token refresh", "Bob", "Carol", "2026-02-10T12:00:00")
        cls.c3 = cls.commit("a.txt", "Add search feature", "login screen too", "Alice", "Alice", "2026-03-10T12:00:00")
        cls.git("checkout", "-q", "-b", "other", cls.c1)  # main の履歴に無いコミット
        cls.o1 = cls.commit("b.txt", "Experimental login rewrite", "", "Dave", "Dave", "2026-02-20T12:00:00")
        cls.git("checkout", "-q", "main")

    @classmethod
    def tearDownClass(cls):
        state.REPO = cls.previous_repo
        cls.temp_dir.cleanup()

    @classmethod
    def git(cls, *args, env=None):
        return subprocess.check_output(["git", "-C", cls.repo, *args], text=True, encoding="utf-8",
                                       env=dict(os.environ, **(env or {})))

    @classmethod
    def commit(cls, name, subject, body, author, committer, date):
        with open(os.path.join(cls.repo, name), "a", encoding="utf-8") as f:
            f.write(subject + "\n")
        cls.git("add", name)
        cls.git("commit", "-q", "-m", subject, "-m", body or subject, env={
            "GIT_AUTHOR_NAME": author, "GIT_AUTHOR_EMAIL": author.lower() + "@example.com",
            "GIT_COMMITTER_NAME": committer, "GIT_COMMITTER_EMAIL": committer.lower() + "@example.com",
            "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date,
        })
        return cls.git("rev-parse", "HEAD").strip()

    def search(self, rev=None, **terms):
        q = {"rev": [rev or self.c3]}
        q.update({k: [v] for k, v in terms.items()})
        return app.api_log(q)

    def subjects(self, result):
        return [c[4] for c in result["commits"]]

    def test_subject_and_body_search_is_case_insensitive_and_literal(self):
        result = self.search(grep="LOGIN")
        self.assertEqual(self.subjects(result), ["Add search feature", "Fix login bug"])  # 件名と本文の両方が対象
        self.assertEqual(result["total"], 2)
        self.assertEqual(self.subjects(self.search(grep="login auth")), ["Fix login bug"])  # 空白で区切った語はすべて含む (AND)
        self.assertEqual(self.search(grep="l.gin")["commits"], [])  # 正規表現ではなく、そのままの文字列
        self.assertEqual(self.search(grep="--all")["commits"], [])  # オプションとして解釈されない

    def test_author_and_committer_search(self):
        self.assertEqual(self.subjects(self.search(author="alice")), ["Add search feature", "Initial import"])
        self.assertEqual(self.subjects(self.search(author="bob@example")), ["Fix login bug"])  # メールアドレスも対象
        self.assertEqual(self.subjects(self.search(committer="carol")), ["Fix login bug"])
        self.assertEqual(self.search(author="alice", committer="carol")["commits"], [])  # 両方の条件を満たすもの
        self.assertEqual(self.subjects(self.search(author="bob", committer="carol")), ["Fix login bug"])
        self.assertEqual(self.subjects(self.search(author="alice", grep="login")), ["Add search feature"])

    def test_period_search_includes_both_end_dates(self):
        self.assertEqual(self.subjects(self.search(since="2026-02-01", until="2026-02-28")), ["Fix login bug"])
        self.assertEqual(self.subjects(self.search(until="2026-02-10")), ["Fix login bug", "Initial import"])  # until の日は含む
        self.assertEqual(self.subjects(self.search(since="2026-02-10")), ["Add search feature", "Fix login bug"])
        with self.assertRaises(app.UserError):
            self.search(since="2026/02/01")

    def test_scope_is_the_log_range_or_all_commits(self):
        self.assertEqual(self.search(grep="experimental")["commits"], [])  # other ブランチのコミットは main のログに無い
        wide = self.search(grep="experimental", scope="all")
        self.assertEqual([c[0] for c in wide["commits"]], [self.o1])
        self.assertEqual(wide["total"], 1)
        self.assertEqual(self.subjects(self.search(grep="login", scope="all")),
                         ["Add search feature", "Experimental login rewrite", "Fix login bug"])
        # 範囲指定のログ (A..B) では、A 側の履歴は検索しない
        self.assertEqual(self.subjects(self.search(rev=self.c1 + ".." + self.c3, grep="import")), [])

    def test_hash_prefix_search_respects_the_scope(self):
        self.assertEqual([c[0] for c in self.search(hash=self.c2[:7])["commits"]], [self.c2])
        self.assertEqual([c[0] for c in self.search(hash=self.c2[:7].upper())["commits"]], [self.c2])
        self.assertEqual(self.search(rev=self.c2, hash=self.c3[:7])["commits"], [])  # c3 は c2 のログの範囲に無い
        self.assertEqual([c[0] for c in self.search(rev=self.c2, hash=self.c3[:7], scope="all")["commits"]], [self.c3])
        self.assertEqual(self.search(rev=self.c1 + ".." + self.c3, hash=self.c1[:7])["commits"], [])  # 範囲の外
        self.assertEqual(self.search(hash=self.c2[:7], author="alice")["commits"], [])  # 他の条件とも組み合わせられる
        self.assertEqual(self.search(hash="0" * 40)["total"], 0)
        for bad in ("abc", "zzzz", self.c2[:6] + "g"):
            with self.assertRaises(app.UserError):
                self.search(hash=bad)

    def test_search_paging_and_total(self):
        first = self.search(author="alice", limit="1")
        self.assertEqual((len(first["commits"]), first["has_more"], first["total"]), (1, True, 2))
        rest = app.api_log({"rev": [self.c3], "author": ["alice"], "skip": ["1"], "limit": ["5"]})
        self.assertEqual(self.subjects(rest), ["Initial import"])
        self.assertFalse(rest["has_more"])

    def test_blank_terms_are_not_a_search(self):
        self.assertEqual(self.search(grep="  ", scope="all")["total"], 3)  # 条件が無ければ、範囲の指定も無視してログ全体
        self.assertEqual(self.search(grep="  ")["total"], 3)

    def test_search_result_has_parents_but_no_graph_ordering(self):
        result = self.search(grep="login", graph="1")
        self.assertEqual([c[5] for c in result["commits"]], [[self.c2], [self.c1]])

    def test_log_position_matches_the_graph_log_order(self):
        # 対象のコミットへ飛ぶときの読み始めの位置: graph=1 のログ (--topo-order) の並びと同じ番号になる
        listed = [c[0] for c in app.api_log({"rev": [self.c3], "graph": ["1"]})["commits"]]
        for i, h in enumerate(listed):
            self.assertEqual(app.api_log_position({"rev": [self.c3], "hash": [h]}), {"index": i, "total": len(listed)})
        self.assertEqual(app.api_log_position({"rev": [self.c2], "hash": [self.c3]})["index"], -1)  # ログに無い
        with self.assertRaises(ValueError):
            app.api_log_position({"rev": [self.c3], "hash": ["abc"]})
        # 読み始めの位置から先は、skip で続きを読める
        tail = app.api_log({"rev": [self.c3], "graph": ["1"], "skip": ["1"]})["commits"]
        self.assertEqual([c[0] for c in tail], listed[1:])

    def test_graph_log_pages_match_git_log_topo_order_and_are_cached(self):
        # マージグラフ付きのログは、覚えておいた一覧から取る。git log --topo-order と同じ並び・同じ親になる
        expected = [ln.strip() for ln in self.git("log", "--topo-order", "--parents", "--format=%H %P", self.c3).splitlines()]
        got = []
        for skip in (0, 1, 2):
            res = app.api_log({"rev": [self.c3], "graph": ["1"], "skip": [str(skip)], "limit": ["1"]})
            got += [" ".join([c[0]] + c[5]) for c in res["commits"]]
            self.assertEqual(res["has_more"], skip < 2)
            if "total" in res:
                self.assertEqual(res["total"], 3)
        self.assertEqual(got, expected)
        self.assertIs(qh.topo_list(self.c3), qh.topo_list(self.c3))  # 同じ rev の一覧は使い回す
        ranged = app.api_log({"rev": [self.c1 + ".." + self.c3], "graph": ["1"]})
        self.assertEqual([c[0] for c in ranged["commits"]], [self.c3, self.c2])
        self.assertEqual([c[5] for c in ranged["commits"]], [[self.c2], []])  # 範囲外 (c1) の親へは線を伸ばさない

    def test_graph_log_total_reports_pending_then_cached_total(self):
        key = qh._topo_key(self.c3)
        lock = threading.Lock()
        with mock.patch.dict(qh._TOPO_CACHE, {}, clear=True), \
                mock.patch.dict(qh._TOPO_INFLIGHT, {key: lock}, clear=True):
            self.assertEqual(app.api_log_total({"rev": [self.c3]}), {"total": None, "pending": True})
        with mock.patch.dict(qh._TOPO_CACHE, {key: qh._TopoList([self.c3, self.c2])}):
            self.assertEqual(app.api_log_total({"rev": [self.c3]}), {"total": 2, "pending": False})

    def test_graph_first_page_avoids_total_walk_and_knows_exact_page_boundary(self):
        with mock.patch.object(qh, "_schedule_topo_list") as schedule:
            first = qh._log_first_page(self.c3, 2)
            self.assertEqual([c[0] for c in first["commits"]], [self.c3, self.c2])
            self.assertTrue(first["has_more"])
            self.assertNotIn("total", first)
            schedule.assert_called_once_with(self.c3)

            exact = qh._log_first_page(self.c3, 3)
            self.assertEqual(len(exact["commits"]), 3)
            self.assertFalse(exact["has_more"])
            self.assertEqual(exact["total"], 3)
            schedule.assert_called_once_with(self.c3)

    def test_rev_all_is_every_commit_of_all_branches_and_tags(self):
        # 対象のコミットへ飛ぶログ: ブランチを選ばず、全ブランチ・タグの全コミットを並べる
        res = app.api_log({"rev": ["all"], "graph": ["1"]})
        expected = self.git("rev-list", "--topo-order", "--branches", "--tags", "HEAD").split()
        self.assertEqual([c[0] for c in res["commits"]], expected)
        self.assertEqual(res["total"], 4)
        self.assertIn(self.o1, expected)  # main の履歴に無い other ブランチのコミットも入る
        for i, h in enumerate(expected):
            self.assertEqual(app.api_log_position({"rev": ["all"], "hash": [h]}), {"index": i, "total": 4})
        # 検索 (ハッシュ前方一致・件名) も全コミットが対象
        self.assertEqual(self.subjects(self.search(rev="all", grep="experimental")), ["Experimental login rewrite"])
        self.assertEqual([c[0] for c in self.search(rev="all", hash=self.o1[:7])["commits"]], [self.o1])

    def test_rev_all_list_follows_the_refs(self):
        # 全コミットの一覧は覚えておくが、ブランチが増えたら作り直す
        with tempfile.TemporaryDirectory() as tmp:
            def git(*args):
                return subprocess.check_output(["git", "-C", tmp, *args], text=True, encoding="utf-8",
                                               env=dict(os.environ, GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL="t@example.com",
                                                        GIT_COMMITTER_NAME="T", GIT_COMMITTER_EMAIL="t@example.com"))
            git("init", "-q")
            git("branch", "-M", "main")
            git("commit", "-q", "--allow-empty", "-m", "one")
            previous, state.REPO = state.REPO, tmp
            try:
                self.assertEqual(app.api_log({"rev": ["all"], "graph": ["1"]})["total"], 1)
                git("checkout", "-q", "-b", "side")
                git("commit", "-q", "--allow-empty", "-m", "two")
                git("checkout", "-q", "main")  # HEAD (main) は動かず、side ブランチだけが増える
                self.assertEqual(app.api_log({"rev": ["all"], "graph": ["1"]})["total"], 2)
            finally:
                state.REPO = previous

    def test_search_ui_is_part_of_the_app(self):
        js = page_with_assets(app.render_main_page())
        self.assertIn("log-search-btn", js)
        self.assertIn("searchParams", js)
        for lang in ("ja", "en"):
            for key in ("search_hash", "search_text", "search_author", "search_committer", "search_period", "search_scope_all"):
                self.assertIn(key, app.TRANSLATIONS[lang])


class WorkingTreeFilesTests(unittest.TestCase):
    """/files?hash=WIP: 作業ツリーのファイル一覧・内容・blame。"""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.repo = self.temp_dir.name
        self.previous = (state.REPO, state.HAS_WORKTREE)
        state.REPO, state.HAS_WORKTREE = self.repo, True
        self.git("init", "-q")
        self.git("config", "user.name", "Test User")
        self.git("config", "user.email", "test@example.com")
        os.makedirs(os.path.join(self.repo, "src"))
        self.write("README.md", "first\n")
        self.write("src/app.py", "print(1)\n")
        self.write("gone.txt", "x\n")
        self.write(".gitignore", "*.log\n")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "initial")
        self.head = self.git("rev-parse", "HEAD").strip()
        self.write("README.md", "first\nsecond\n")
        self.write("new.txt", "untracked\n")
        self.write("debug.log", "ignored\n")
        os.remove(os.path.join(self.repo, "gone.txt"))

    def tearDown(self):
        state.REPO, state.HAS_WORKTREE = self.previous
        self.temp_dir.cleanup()

    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.repo, *args], text=True, encoding="utf-8")

    def write(self, path, content):
        with open(os.path.join(self.repo, path), "w", encoding="utf-8") as f:
            f.write(content)

    def test_tree_lists_working_tree_without_ignored_or_deleted(self):
        tree = app.api_tree({"hash": ["WIP"]})
        self.assertEqual(tree["head"], self.head)
        self.assertEqual([e["name"] for e in tree["entries"]], ["src", ".gitignore", "README.md", "new.txt"])
        self.assertEqual(tree["entries"][0]["type"], "tree")
        sub = app.api_tree({"hash": ["WIP"], "path": ["src"]})
        self.assertEqual([e["name"] for e in sub["entries"]], ["app.py"])

    def test_tree_marks_changed_entries(self):
        self.write("src/app.py", "print(2)\n")
        self.git("add", "src/app.py")
        os.makedirs(os.path.join(self.repo, "docs"))
        self.write("docs/a.md", "new\n")
        tree = {e["name"]: e for e in app.api_tree({"hash": ["WIP"]})["entries"]}
        self.assertEqual((tree["README.md"]["st"], tree["README.md"]["xy"]), ("M", " M"))
        self.assertEqual(tree["new.txt"]["st"], "?")
        self.assertEqual(tree["src"]["st"], "M")
        self.assertEqual(tree["docs"]["st"], "?")
        self.assertNotIn("st", tree[".gitignore"])
        sub = app.api_tree({"hash": ["WIP"], "path": ["src"]})["entries"]
        self.assertEqual((sub[0]["st"], sub[0]["xy"]), ("M", "M "))

    def test_tree_log_for_working_tree_skips_uncommitted_entries(self):
        res = app.api_tree_log({"hash": ["WIP"]})
        self.assertTrue(res["complete"])
        self.assertEqual({n: c[0] for n, c in res["commits"].items()},
                         {"src": self.head, ".gitignore": self.head, "README.md": self.head})  # new.txt は未追跡
        self.assertEqual({n: c[0] for n, c in app.api_tree_log({"hash": ["WIP"], "path": ["src"]})["commits"].items()},
                         {"app.py": self.head})

    def test_tree_log_limit_marks_result_incomplete(self):
        from git_graph.query import files as qf
        self.write("README.md", "first\nthird\n")
        self.git("commit", "-q", "-m", "touch readme", "README.md")  # src は最初のコミットのまま
        old = qf.TREE_LOG_MAX_COMMITS
        qf.TREE_LOG_MAX_COMMITS = 1
        try:
            res = app.api_tree_log({"hash": ["WIP"]})
        finally:
            qf.TREE_LOG_MAX_COMMITS = old
        self.assertFalse(res["complete"])
        self.assertEqual(sorted(res["commits"]), ["README.md"])

    def test_status_mark(self):
        from git_graph.files import status_mark
        self.assertEqual([status_mark(x) for x in ("??", "UU", "A ", "AM", " D", "R ", "MM", " T")],
                         ["?", "U", "A", "A", "D", "R", "M", "M"])

    def test_file_reads_uncommitted_content(self):
        self.assertEqual(app.api_file({"hash": ["WIP"], "path": ["README.md"]})["content"], "first\nsecond\n")
        self.assertEqual(app.api_file({"hash": ["WIP"], "path": ["new.txt"]})["content"], "untracked\n")

    def test_api_compare_includes_working_tree_and_untracked_changes(self):
        previous = state.WIP_ENABLED
        state.WIP_ENABLED = True
        self.addCleanup(setattr, state, "WIP_ENABLED", previous)

        result = app.api_compare({"from": [self.head], "to": ["WIP"]})

        self.assertEqual(result["to"]["hash"], "WIP")
        self.assertEqual(
            {item["path"] for item in result["files"]},
            {"README.md", "gone.txt", "new.txt"},
        )
        self.assertIn(
            "+second",
            app.api_diff({"from": [self.head], "wip": ["compare"], "path": ["README.md"]})["diff"],
        )
        self.assertIn(
            "untracked",
            app.api_diff({"from": [self.head], "wip": ["compare"], "path": ["new.txt"]})["diff"],
        )
        page = app.render_diff_page({"from": [self.head], "wip": ["compare"], "path": ["README.md"]})
        self.assertIn("作業ツリーの変更 (WIP)", page)
        self.assertNotIn('id="cbtn"', page)

    def test_files_page_has_a_reload_button_that_is_shown_only_for_the_working_tree(self):
        page = viewer.render_files_page()
        self.assertIn('id="reloadBtn" class="sbtn iconbtn" disabled', page)  # 最初は無効にしておき、WIP 表示のときだけスクリプトが有効にする
        self.assertIn("reloadBtn.disabled = !isWip", page_with_assets(page, ("js",)))
        self.assertNotIn("{{", page)  # 翻訳キーの置き換え漏れがない

    def test_blame_marks_uncommitted_lines(self):
        lines = app.api_blame({"hash": ["WIP"], "path": ["README.md"]})["lines"]
        self.assertEqual(lines[0]["hash"], self.head)
        self.assertRegex(lines[1]["hash"], r"^0+$")
        self.assertEqual(lines[1]["content"], "second")
        with self.assertRaises(app.UserError):
            app.api_blame({"hash": ["WIP"], "path": ["new.txt"]})

    def test_rejects_paths_outside_repository(self):
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        os.symlink(outside.name, os.path.join(self.repo, "link"))
        with open(os.path.join(outside.name, "secret.txt"), "w") as f:
            f.write("secret")
        for path in ("../x", ".git/config", "link/secret.txt"):
            with self.assertRaises(ValueError):
                app.api_file({"hash": ["WIP"], "path": [path]})

    def test_files_page_accepts_wip_hash_over_http(self):
        server = app.QuietServer(("127.0.0.1", 0), app.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urlopen(base + "/files?hash=WIP") as response:
            self.assertEqual(response.status, 200)
        with self.assertRaises(HTTPError) as cm:
            urlopen(base + "/files?hash=bad")
        self.assertEqual(cm.exception.code, 400)
        cm.exception.close()

    def test_legacy_diff_route_redirects_into_the_file_view(self):
        server = app.QuietServer(("127.0.0.1", 0), app.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urlopen(base + "/diff?wip=unstaged&path=README.md") as response:
            self.assertTrue(response.geturl().startswith(base + "/files?"))
            page = response.read().decode("utf-8")
            self.assertIn('id="wipCommitView"', page)

    def test_post_git_command_failure_returns_http_500(self):
        previous = (state.WRITABLE, state.OPTS)
        state.WRITABLE, state.OPTS = True, SimpleNamespace(host="127.0.0.1")
        self.addCleanup(lambda: (setattr(state, "WRITABLE", previous[0]), setattr(state, "OPTS", previous[1])))
        server = app.QuietServer(("127.0.0.1", 0), app.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        error = subprocess.CalledProcessError(1, ["git", "test"], stderr=b"git failed")
        with mock.patch.dict(app.POST_ROUTES, {"/api/test-failure": lambda body: {}}), \
                mock.patch.object(engine, "run", side_effect=error):
            req = Request(f"http://127.0.0.1:{server.server_address[1]}/api/test-failure",
                          data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
            with self.assertRaises(HTTPError) as cm:
                urlopen(req)
            self.assertEqual(cm.exception.code, 500)
            self.assertEqual(cm.exception.read().decode(), "command failed: ['git', 'test']\ngit failed")
            cm.exception.close()

    def write_bytes(self, path, data):
        with open(os.path.join(self.repo, path), "wb") as f:
            f.write(data)

    def read_bytes(self, path):
        with open(os.path.join(self.repo, path), "rb") as f:
            return f.read()

    def edit(self, path, change):
        """画面と同じ流れ: 読み込み → 編集欄 (改行は LF) で編集 → 保存。"""
        data = app.api_file({"hash": ["WIP"], "path": [path]})
        self.assertTrue(data["editable"], data.get("edit_reason"))
        text = data["content"].replace("\r\n", "\n").replace("\r", "\n")
        return app.api_file_save({"path": path, "content": change(text), "sha": data["sha"]})

    def test_edit_restores_encoding_bom_and_line_endings(self):
        cases = [
            ("utf8.txt", "あ\nい\n".encode(), "う\n".encode()),
            ("sjis.txt", "あ\r\nい\r\n".encode("cp932"), "う\r\n".encode("cp932")),
            ("euc.txt", "あ\nい\n".encode("euc_jp"), "う\n".encode("euc_jp")),
            ("bom.txt", codecs.BOM_UTF8 + "あ\r\nい\r\n".encode(), "う\r\n".encode()),
            ("u16.txt", codecs.BOM_UTF16_LE + "あ\r\nい\r\n".encode("utf-16-le"), "う\r\n".encode("utf-16-le")),
            ("cr.txt", b"a\rb\r", b"c\r"),
        ]
        for name, original, added in cases:
            with self.subTest(name=name):
                self.write_bytes(name, original)
                r = self.edit(name, lambda text: text + ("う" if name != "cr.txt" else "c") + "\n")
                self.assertTrue(r["ok"])
                self.assertEqual(self.read_bytes(name), original + added)

    def test_edit_unchanged_and_mixed_line_endings(self):
        self.write_bytes("mixed.txt", b"a\r\nb\r\nc\n")
        data = app.api_file({"hash": ["WIP"], "path": ["mixed.txt"]})
        self.assertEqual((data["eol"], data["eol_mixed"]), ("crlf", True))
        self.edit("mixed.txt", lambda text: text)
        self.assertEqual(self.read_bytes("mixed.txt"), b"a\r\nb\r\nc\r\n")
        self.assertTrue(self.edit("mixed.txt", lambda text: text)["unchanged"])

    def test_edit_rejects_changed_file_and_unencodable_characters(self):
        self.write_bytes("sjis.txt", "あ\n".encode("cp932"))
        data = app.api_file({"hash": ["WIP"], "path": ["sjis.txt"]})
        with self.assertRaises(app.UserError):
            app.api_file_save({"path": "sjis.txt", "content": "あ\U0001F600\n", "sha": data["sha"]})
        self.write_bytes("sjis.txt", "い\n".encode("cp932"))
        with self.assertRaises(app.UserError):
            app.api_file_save({"path": "sjis.txt", "content": "う\n", "sha": data["sha"]})
        self.assertEqual(self.read_bytes("sjis.txt"), "い\n".encode("cp932"))

    def test_edit_keeps_file_mode_and_refuses_non_text(self):
        path = os.path.join(self.repo, "run.sh")
        self.write_bytes("run.sh", b"echo 1\n")
        os.chmod(path, 0o755)
        self.edit("run.sh", lambda text: text + "echo 2\n")
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o755)
        self.write_bytes("bin.dat", b"\0\1\2")
        self.assertEqual(app.api_file({"hash": ["WIP"], "path": ["bin.dat"]})["editable"], False)
        os.symlink("README.md", os.path.join(self.repo, "link.md"))
        self.assertEqual(app.api_file({"hash": ["WIP"], "path": ["link.md"]})["edit_reason"], "edit_symlink")
        with self.assertRaises(app.UserError):
            app.api_file_save({"path": "link.md", "content": "x", "sha": ""})

    def test_edit_large_body_over_http(self):
        previous = (state.WRITABLE, state.OPTS)
        state.WRITABLE, state.OPTS = True, SimpleNamespace(host="127.0.0.1")
        self.addCleanup(lambda: (setattr(state, "WRITABLE", previous[0]), setattr(state, "OPTS", previous[1])))
        server = app.QuietServer(("127.0.0.1", 0), app.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        sha = app.api_file({"hash": ["WIP"], "path": ["README.md"]})["sha"]
        body = json.dumps({"path": "README.md", "content": "x" * 300000 + "\n", "sha": sha}).encode()
        req = Request(f"http://127.0.0.1:{server.server_address[1]}/api/file-save", data=body,
                      headers={"Content-Type": "application/json"}, method="POST")
        with urlopen(req) as response:
            self.assertTrue(json.loads(response.read())["ok"])
        self.assertEqual(len(self.read_bytes("README.md")), 300001)

    def test_diff_page_links_to_editor_for_working_tree_files(self):
        previous = (state.WRITABLE, state.WIP_ENABLED)
        self.addCleanup(setattr, state, "WRITABLE", previous[0])
        self.addCleanup(setattr, state, "WIP_ENABLED", previous[1])
        state.WRITABLE = state.WIP_ENABLED = True
        page = viewer.render_diff_page({"path": ["README.md"], "wip": ["unstaged"]})
        self.assertIn('href="/files?hash=WIP&amp;path=&amp;file=README.md&amp;view=edit"', page)
        page = viewer.render_diff_page({"path": ["src/app.py"], "wip": ["unstaged"]})
        self.assertIn("path=src&amp;file=src%2Fapp.py&amp;view=edit", page)
        self.assertNotIn("view=edit", viewer.render_diff_page({"path": ["gone.txt"], "wip": ["unstaged"]}))  # 作業ツリーに無いファイルは編集できない
        self.assertNotIn("view=edit", viewer.render_diff_page({"hash": [self.head], "path": ["README.md"]}))

    def test_wip_diff_pages_have_a_reload_button_and_commit_diff_pages_do_not(self):
        previous = (state.WRITABLE, state.WIP_ENABLED)
        self.addCleanup(setattr, state, "WRITABLE", previous[0])
        self.addCleanup(setattr, state, "WIP_ENABLED", previous[1])
        state.WRITABLE = state.WIP_ENABLED = True
        button = '<button id="rld" class="sbtn iconbtn" title'
        wip = viewer.render_diff_page({"path": ["README.md"], "wip": ["unstaged"]})
        self.assertIn(button, wip)
        self.assertIn("git-graph-diff-scroll", page_with_assets(wip, ("js",)))  # スクロール位置を戻すスクリプトも入っている
        self.assertIn(button, viewer.render_diff_page({"from": [self.head], "wip": ["compare"], "path": ["README.md"]}))
        commit_page = viewer.render_diff_page({"hash": [self.head], "path": ["README.md"]})
        self.assertNotIn(button, commit_page)
        self.assertIn('<button id="rld" class="sbtn iconbtn" disabled', commit_page)  # 作業ツリーの表示でなければ、更新ボタンは無効
        self.assertNotIn("git-graph-diff-scroll", commit_page)
        state.WRITABLE = False
        self.assertNotIn("view=edit", viewer.render_diff_page({"path": ["README.md"], "wip": ["unstaged"]}))

    def test_requires_worktree(self):
        state.HAS_WORKTREE = False
        with self.assertRaises(app.UserError):
            app.api_tree({"hash": ["WIP"]})


class GitWriteApiIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.repo = self.temp_dir.name
        self.previous_repo = state.REPO
        self.previous_wip_enabled = state.WIP_ENABLED
        self.previous_has_worktree = state.HAS_WORKTREE
        state.REPO = self.repo
        state.WIP_ENABLED = True
        state.HAS_WORKTREE = True

        self.git("init", "-q")
        self.git("config", "user.name", "Test User")
        self.git("config", "user.email", "test@example.com")
        self.git("branch", "-M", "main")
        self.write_file("tracked.txt", "initial\n")
        self.git("add", "tracked.txt")
        self.git("commit", "-q", "-m", "initial commit")
        self.head = self.git("rev-parse", "HEAD").strip()

    def tearDown(self):
        state.REPO = self.previous_repo
        state.WIP_ENABLED = self.previous_wip_enabled
        state.HAS_WORKTREE = self.previous_has_worktree
        self.temp_dir.cleanup()

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", self.repo, *args],
            text=True,
            encoding="utf-8",
        )

    def write_file(self, path, content):
        with open(os.path.join(self.repo, path), "w", encoding="utf-8") as file:
            file.write(content)

    def test_branch_and_annotated_tag_apis_create_refs(self):
        branch_result = app.api_branch({
            "hash": self.head,
            "name": "feature",
        })
        tag_result = app.api_tag({
            "hash": self.head,
            "name": "release-1",
            "message": "release one",
        })

        self.assertTrue(branch_result["ok"])
        self.assertTrue(tag_result["ok"])
        self.assertEqual(self.git("rev-parse", "refs/heads/feature").strip(), self.head)
        self.assertEqual(self.git("cat-file", "-t", "refs/tags/release-1").strip(), "tag")
        self.assertEqual(
            self.git("for-each-ref", "--format=%(contents:subject)", "refs/tags/release-1").strip(),
            "release one",
        )

    def test_commit_graph_optimization_runs_both_git_commands(self):
        result = app.api_commit_graph({})
        graph_path = self.git("rev-parse", "--git-path", "objects/info/commit-graph").strip()
        self.assertEqual(result["message"], tr("commit_graph_optimized"))
        self.assertTrue(os.path.isfile(os.path.join(self.repo, graph_path)))
        self.assertEqual(self.git("config", "--local", "fetch.writeCommitGraph").strip(), "true")

    def test_branch_rename_and_ref_deletion_update_refs(self):
        app.api_branch({"hash": self.head, "name": "old-name"})
        rename_result = app.api_branch_rename({"old": "old-name", "new": "new-name"})
        self.assertTrue(rename_result["ok"])
        self.assertEqual(self.git("rev-parse", "refs/heads/new-name").strip(), self.head)
        self.assertNotEqual(
            subprocess.run(
                ["git", "-C", self.repo, "show-ref", "--verify", "--quiet", "refs/heads/old-name"],
                capture_output=True, check=False,
            ).returncode,
            0,
        )

        app.api_tag({"hash": self.head, "name": "temporary"})
        delete_tag = app.api_delete_ref({"kind": "tag", "name": "temporary"})
        delete_branch = app.api_delete_ref({"kind": "branch", "name": "new-name"})

        self.assertTrue(delete_tag["ok"])
        self.assertTrue(delete_branch["ok"])
        self.assertNotEqual(
            subprocess.run(
                ["git", "-C", self.repo, "show-ref", "--verify", "--quiet", "refs/tags/temporary"],
                capture_output=True, check=False,
            ).returncode,
            0,
        )

    def test_file_copy_copies_commit_content_without_overwriting_existing_file(self):
        copy_result = app.api_file_copy({
            "hash": self.head,
            "path": "tracked.txt",
            "dest": "copies/tracked.txt",
        })

        self.assertTrue(copy_result["ok"])
        self.assertEqual(self.read_file("copies/tracked.txt"), "initial\n")
        with self.assertRaises(app.UserError):
            app.api_file_copy({
                "hash": self.head,
                "path": "tracked.txt",
                "dest": "copies/tracked.txt",
            })
        with self.assertRaises(app.UserError):
            app.api_file_copy({
                "hash": self.head,
                "path": "tracked.txt",
                "dest": "../outside.txt",
            })
        self.assertFalse(os.path.exists(os.path.join(os.path.dirname(self.repo), "outside.txt")))

    def test_http_handler_routes_api_get_and_rejects_unknown_path(self):
        previous_opts = state.OPTS
        previous_writable = state.WRITABLE
        state.OPTS = SimpleNamespace(
            host="127.0.0.1",
            revs=[],
            no_remotes=False,
            no_tags=False,
            rankdir="BT",
            no_count=False,
        )
        state.WRITABLE = True
        server = app.QuietServer(("127.0.0.1", 0), app.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base_url = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            with urlopen(base_url) as response:
                page = response.read().decode("utf-8")
            self.assertIn('href="/static/graph/app_tail.css"', page)
            self.assertIn('src="/static/graph/js/01_core.js"', page)
            self.assertRegex(page, r"<script>const WIP_ENABLED = true; const WORKTREE_PREFS = \{.*?\};</script>")  # フラグとワークツリー設定は 1 つの script
            self.assertNotIn("<style>", page)

            with urlopen(f"{base_url}/static/i18n.js") as response:
                i18n_js = response.read().decode("utf-8")
                self.assertIn("application/javascript", response.headers.get("Content-Type"))
            self.assertIn("const I18N = {", i18n_js)
            self.assertNotIn("/*__I18N__*/", i18n_js)

            with urlopen(f"{base_url}/static/graph/js/01_core.js") as response:
                core_js = response.read().decode("utf-8")
                self.assertIn("application/javascript", response.headers.get("Content-Type"))
            self.assertIn("function t(key, values = {})", core_js)

            with urlopen(f"{base_url}/static/graph/app_base.css") as response:
                app_css = response.read().decode("utf-8")
                self.assertIn("text/css", response.headers.get("Content-Type"))
            self.assertIn("#graphWrap", app_css)

            with urlopen(f"{base_url}/api/log?rev={self.head}") as response:
                payload = json.loads(response.read())
            self.assertEqual(payload["total"], 1)
            self.assertEqual(payload["commits"][0][0], self.head)

            if shutil.which("dot"):
                with urlopen(f"{base_url}/api/graph") as response:
                    graph = json.loads(response.read())
                self.assertIsInstance(graph["nodes"], dict)
                self.assertIsInstance(graph["edges"], dict)
                self.assertTrue(graph["svg"].startswith("<svg"))
            else:  # Graphviz がない環境: グラフ API はその旨のエラーを返す (他のルートの確認は続ける)
                with self.assertRaises(HTTPError) as error:
                    urlopen(f"{base_url}/api/graph")
                self.assertEqual(error.exception.code, 500)
                self.assertEqual(error.exception.read().decode("utf-8"), app.tr("dot_missing"))
                error.exception.close()

            with urlopen(f"{base_url}/api/head") as response:
                head = json.loads(response.read())
            self.assertEqual(head["branch"], "main")

            request = Request(
                f"{base_url}/api/branch",
                data=json.dumps({"hash": self.head, "name": "http-feature"}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(request) as response:
                self.assertTrue(json.loads(response.read())["ok"])
            self.assertEqual(self.git("rev-parse", "refs/heads/http-feature").strip(), self.head)

            with self.assertRaises(HTTPError) as error:
                urlopen(f"{base_url}/missing")
            self.assertEqual(error.exception.code, 404)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
            state.OPTS = previous_opts
            state.WRITABLE = previous_writable

    def test_wip_commit_commits_only_selected_files_and_preserves_other_changes(self):
        self.write_file("selected.txt", "selected content\n")
        self.write_file("tracked.txt", "left out content\n")
        self.git("add", "tracked.txt")

        result = app.api_wip_commit({
            "paths": ["selected.txt"],
            "message": "commit selected file",
        })

        self.assertTrue(result["ok"])
        self.assertEqual(result["hash"], self.git("rev-parse", "HEAD").strip())
        self.assertEqual(self.git("log", "-1", "--format=%s").strip(), "commit selected file")
        self.assertEqual(self.git("show", "HEAD:selected.txt"), "selected content\n")
        self.assertEqual(self.git("show", "HEAD:tracked.txt"), "initial\n")
        status = app.parse_status(app.read_status_raw())
        self.assertEqual([item["path"] for item in status["unstaged"]], ["tracked.txt"])
        self.assertEqual(status["staged"], [])

    def test_wip_commit_rejects_unmodified_paths_without_creating_commit(self):
        with self.assertRaises(app.UserError):
            app.api_wip_commit({
                "paths": ["missing.txt"],
                "message": "should not commit",
            })

        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.head)

    def test_amend_commit_that_git_rm_removed_a_file(self):
        self.git("rm", "-q", "tracked.txt")
        self.git("commit", "-q", "-m", "remove tracked")
        count = self.git("rev-list", "--count", "HEAD").strip()

        result = app.api_wip_commit({"paths": ["tracked.txt"], "message": "remove tracked (amended)", "amend": True})

        self.assertTrue(result["ok"])
        self.assertEqual(self.git("log", "-1", "--format=%s").strip(), "remove tracked (amended)")
        self.assertEqual(self.git("ls-tree", "--name-only", "HEAD").strip(), "")
        self.assertEqual(self.git("rev-list", "--count", "HEAD").strip(), count)  # 新しいコミットは増えない (amend)

    def test_amend_can_bring_back_file_removed_by_git_rm(self):
        self.write_file("other.txt", "other\n")
        self.git("add", "other.txt")
        self.git("rm", "-q", "tracked.txt")
        self.git("commit", "-q", "-m", "add other and remove tracked")

        # tracked.txt のチェックを外すと、git rm がコミットから外れる (ファイルは HEAD に残る)
        app.api_wip_commit({"paths": ["other.txt"], "message": "keep tracked", "amend": True})

        self.assertEqual(self.git("show", "HEAD:tracked.txt"), "initial\n")
        self.assertEqual(self.git("show", "HEAD:other.txt"), "other\n")

    def test_wip_commit_staged_paths_leave_unstaged_changes_alone(self):
        self.write_file("tracked.txt", "staged version\n")
        self.git("add", "tracked.txt")
        self.write_file("tracked.txt", "staged version\nunstaged line\n")

        result = app.api_wip_commit({"paths": [], "staged_paths": ["tracked.txt"], "message": "staged only"})

        self.assertTrue(result["ok"])
        self.assertEqual(self.git("show", "HEAD:tracked.txt"), "staged version\n")
        self.assertEqual(self.read_file("tracked.txt"), "staged version\nunstaged line\n")
        status = app.parse_status(app.read_status_raw())
        self.assertEqual([f["path"] for f in status["unstaged"]], ["tracked.txt"])
        self.assertEqual(status["staged"], [])

    def test_wip_commit_paths_take_working_tree_content_even_when_also_staged(self):
        self.write_file("tracked.txt", "staged version\n")
        self.git("add", "tracked.txt")
        self.write_file("tracked.txt", "staged version\nunstaged line\n")

        app.api_wip_commit({"paths": ["tracked.txt"], "staged_paths": ["tracked.txt"], "message": "everything"})

        self.assertEqual(self.git("show", "HEAD:tracked.txt"), "staged version\nunstaged line\n")

    def test_wip_commit_rejects_staged_paths_that_are_not_staged(self):
        self.write_file("tracked.txt", "unstaged only\n")

        with self.assertRaises(app.UserError):
            app.api_wip_commit({"paths": [], "staged_paths": ["tracked.txt"], "message": "nope"})

        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.head)

    def test_wip_commit_without_any_selection_is_rejected(self):
        with self.assertRaises(app.UserError):
            app.api_wip_commit({"paths": [], "staged_paths": [], "message": "nothing"})

    def test_rm_removes_tracked_file_and_stages_deletion(self):
        result = app.api_rm({"paths": ["tracked.txt"]})

        self.assertTrue(result["ok"])
        self.assertFalse(os.path.exists(os.path.join(self.repo, "tracked.txt")))
        self.assertEqual(self.git("status", "--porcelain").strip(), "D  tracked.txt")

    def test_rm_cached_keeps_working_tree_file(self):
        result = app.api_rm({"paths": ["tracked.txt"], "cached": True})

        self.assertTrue(result["ok"])
        self.assertEqual(self.read_file("tracked.txt"), "initial\n")
        self.assertEqual(self.git("status", "--porcelain").splitlines(), ["D  tracked.txt", "?? tracked.txt"])

    def test_rm_needs_force_for_modified_file(self):
        self.write_file("tracked.txt", "edited\n")

        with self.assertRaises(ValueError):
            app.api_rm({"paths": ["tracked.txt"]})
        self.assertEqual(self.read_file("tracked.txt"), "edited\n")

        app.api_rm({"paths": ["tracked.txt"], "force": True})
        self.assertFalse(os.path.exists(os.path.join(self.repo, "tracked.txt")))

    def test_rm_rejects_untracked_files_and_directories(self):
        self.write_file("untracked.txt", "x\n")
        os.makedirs(os.path.join(self.repo, "dir"), exist_ok=True)
        self.write_file("dir/inner.txt", "x\n")
        self.git("add", "dir/inner.txt")

        for bad in ("untracked.txt", "dir", "missing.txt"):
            with self.assertRaises(app.UserError):
                app.api_rm({"paths": [bad]})
        self.assertEqual(self.read_file("untracked.txt"), "x\n")
        self.assertEqual(self.read_file("tracked.txt"), "initial\n")

    def test_rm_recursive_removes_tracked_files_under_directory(self):
        os.makedirs(os.path.join(self.repo, "dir", "sub"), exist_ok=True)
        self.write_file("dir/a.txt", "a\n")
        self.write_file("dir/sub/b.txt", "b\n")
        self.git("add", "dir")
        self.git("commit", "-q", "-m", "add dir")
        self.write_file("dir/untracked.txt", "u\n")  # 追跡中でないファイルは git rm の対象にならず、残る

        result = app.api_rm({"paths": ["dir"], "recursive": True})

        self.assertTrue(result["ok"])
        self.assertFalse(os.path.exists(os.path.join(self.repo, "dir", "a.txt")))
        self.assertFalse(os.path.exists(os.path.join(self.repo, "dir", "sub")))
        self.assertEqual(self.read_file("dir/untracked.txt"), "u\n")
        self.assertEqual(sorted(self.git("status", "--porcelain", "--untracked-files=all").splitlines()),
                         ["?? dir/untracked.txt", "D  dir/a.txt", "D  dir/sub/b.txt"])

    def test_rm_recursive_rejects_directory_without_tracked_files(self):
        os.makedirs(os.path.join(self.repo, "emptyish"), exist_ok=True)
        self.write_file("emptyish/x.txt", "x\n")

        with self.assertRaises(app.UserError):
            app.api_rm({"paths": ["emptyish"], "recursive": True})
        self.assertEqual(self.read_file("emptyish/x.txt"), "x\n")

    def test_add_stages_selected_file_and_directory(self):
        os.makedirs(os.path.join(self.repo, "newdir", "sub"), exist_ok=True)
        self.write_file("newdir/a.txt", "a\n")
        self.write_file("newdir/sub/b.txt", "b\n")
        self.write_file("tracked.txt", "edited\n")
        self.write_file("other.txt", "not selected\n")

        result = app.api_add({"paths": ["newdir", "tracked.txt"]})

        self.assertTrue(result["ok"])
        self.assertEqual(sorted(self.git("status", "--porcelain", "--untracked-files=all").splitlines()),
                         ["?? other.txt", "A  newdir/a.txt", "A  newdir/sub/b.txt", "M  tracked.txt"])

    def test_add_stages_deletion_inside_directory(self):
        os.makedirs(os.path.join(self.repo, "gone"), exist_ok=True)
        self.write_file("gone/a.txt", "a\n")
        self.git("add", "gone")
        self.git("commit", "-q", "-m", "add gone")
        os.remove(os.path.join(self.repo, "gone", "a.txt"))

        app.api_add({"paths": ["gone"]})

        self.assertEqual(self.git("status", "--porcelain").splitlines(), ["D  gone/a.txt"])

    def test_add_rejects_unchanged_paths_and_selection_errors(self):
        for body in ({"paths": ["tracked.txt"]}, {"paths": ["missing.txt"]}, {"paths": ["../outside"]}, {"paths": []}, {}):
            with self.assertRaises(app.UserError):
                app.api_add(body)
        self.assertEqual(self.git("status", "--porcelain").strip(), "")

    def test_add_ignores_unchanged_paths_when_something_else_is_selected(self):
        self.write_file("fresh.txt", "x\n")

        result = app.api_add({"paths": ["tracked.txt", "fresh.txt"]})

        self.assertIn("1", result["message"])
        self.assertEqual(self.git("status", "--porcelain").splitlines(), ["A  fresh.txt"])

    def test_stage_applies_checked_and_unchecked_state_without_changing_worktree(self):
        self.write_file("tracked.txt", "staged version\n")
        self.git("add", "tracked.txt")
        self.write_file("tracked.txt", "working version\n")
        self.write_file("fresh.txt", "fresh\n")

        result = app.api_stage({"stage_paths": ["fresh.txt"], "unstage_paths": ["tracked.txt"]})

        self.assertTrue(result["ok"])
        self.assertEqual(sorted(self.git("status", "--porcelain", "--untracked-files=all").splitlines()),
                         [" M tracked.txt", "A  fresh.txt"])
        self.assertEqual(self.read_file("tracked.txt"), "working version\n")

    def test_stage_checked_unstaged_content_wins_over_unstage_for_same_path(self):
        self.write_file("tracked.txt", "staged version\n")
        self.git("add", "tracked.txt")
        self.write_file("tracked.txt", "working version\n")

        app.api_stage({"stage_paths": ["tracked.txt"], "unstage_paths": ["tracked.txt"]})

        self.assertEqual(self.git("status", "--porcelain").splitlines(), ["M  tracked.txt"])
        self.assertEqual(self.git("show", ":tracked.txt"), "working version\n")

    def test_unstage_rename_restores_index_and_keeps_worktree_rename(self):
        self.git("mv", "tracked.txt", "renamed.txt")
        self.git("add", "renamed.txt")

        app.api_stage({"stage_paths": [], "unstage_paths": ["renamed.txt"]})

        self.assertEqual(self.git("status", "--porcelain", "--untracked-files=all").splitlines(),
                         [" D tracked.txt", "?? renamed.txt"])

    def test_unstage_before_first_commit_keeps_file_as_untracked(self):
        self.git("update-ref", "-d", "HEAD")
        self.git("read-tree", "--empty")
        self.write_file("fresh.txt", "fresh\n")
        self.git("add", "fresh.txt")

        app.api_stage({"stage_paths": [], "unstage_paths": ["fresh.txt"]})

        self.assertEqual(self.git("status", "--porcelain", "--untracked-files=all").splitlines(),
                         ["?? fresh.txt", "?? tracked.txt"])
        self.assertEqual(self.read_file("fresh.txt"), "fresh\n")

    def test_files_page_has_a_context_menu_for_file_operations_instead_of_stage_checkboxes(self):
        page = viewer.render_files_page()

        for element in ('id="fileTreeMenu"', 'id="ftmAdd"', 'id="ftmReset"', 'id="ftmCheckout"', 'id="ftmDelete"',
                        'id="ftmMove"', 'id="ftmNewFile"', 'id="ftmNewDir"', 'id="ftmLog"'):
            self.assertIn(element, page)
        order = [page.index(f'id="{name}"') for name in ("ftmAdd", "ftmReset", "ftmCheckout", "ftmDelete")]
        self.assertEqual(order, sorted(order))  # git add の次が git reset
        for gone in ('id="selAddBtn"', 'id="selRmBtn"', 'id="selRmCachedBtn"', 'id="selMoveBtn"', 'id="selAll"'):
            self.assertNotIn(gone, page)  # 選択バーのボタンは、右クリックメニューに移した
        js = page_with_assets(page, ("js",))
        for api in ('"/api/stage"', '"/api/discard"', '"/api/files-delete"', '"/api/file-move"', '"/api/files-copy"'):
            self.assertIn(api, js)
        self.assertNotIn('class="ck"', js)  # 左のツリーに、ステージのチェックボックスは無い

    def test_wip_patch_includes_staged_unstaged_and_untracked_without_touching_index(self):
        self.write_file("tracked.txt", "staged\n")
        self.git("add", "tracked.txt")
        self.write_file("tracked.txt", "staged\nunstaged\n")
        self.write_file("new.txt", "new file\n")
        index_before = self.git("ls-files", "--stage")

        name, raw = app.patch_download({"hash": ["WIP"]})

        self.assertEqual(name, "wip.patch")
        text = raw.decode("utf-8")
        self.assertIn("+unstaged", text)
        self.assertIn("new file mode", text)
        self.assertIn("+new file", text)
        self.assertEqual(self.git("ls-files", "--stage"), index_before)  # 本物のインデックスは変えない
        self.assertEqual(self.git("status", "--porcelain").splitlines(), ["MM tracked.txt", "?? new.txt"])

    def test_wip_patch_round_trips_through_apply(self):
        self.write_file("tracked.txt", "changed\n")
        self.write_file("new.txt", "new file\n")
        _, raw = app.patch_download({"hash": ["WIP"]})
        self.git("checkout", "--", "tracked.txt")
        os.remove(os.path.join(self.repo, "new.txt"))

        result = app.api_patch_apply({"data": base64.b64encode(raw).decode("ascii")})

        self.assertTrue(result["ok"])
        self.assertEqual(self.read_file("tracked.txt"), "changed\n")
        self.assertEqual(self.read_file("new.txt"), "new file\n")
        self.assertEqual(self.git("diff", "--cached", "--name-only").strip(), "")  # ステージはしない

    def test_patch_temp_dir_is_made_under_the_instance_directory(self):
        made = []
        real = tmpdir.make_temp_dir
        def spy(kind):
            path = real(kind)
            made.append((kind, os.path.dirname(path)))
            return path
        self.write_file("tracked.txt", "changed\n")
        with mock.patch.object(tmpdir, "make_temp_dir", spy):
            app.patch_download({"hash": ["WIP"]})
        self.assertEqual(made, [("patch", tmpdir.instance_dir())])
        self.assertEqual([n for n in os.listdir(tmpdir.instance_dir()) if n.startswith("patch_")], [])  # 使い終わったら消えている

    def test_wip_patch_without_changes_is_rejected(self):
        with self.assertRaises(app.UserError):
            app.patch_download({"hash": ["WIP"]})

    def test_commit_patch_is_format_patch_and_applies(self):
        self.write_file("tracked.txt", "second\n")
        self.git("commit", "-q", "-am", "second commit")
        head = self.git("rev-parse", "HEAD").strip()

        name, raw = app.patch_download({"hash": [head]})

        self.assertEqual(name, head[:7] + ".patch")
        self.assertIn(b"Subject: [PATCH] second commit", raw)
        self.git("reset", "-q", "--hard", "HEAD~1")
        app.api_patch_apply({"data": base64.b64encode(raw).decode("ascii")})
        self.assertEqual(self.read_file("tracked.txt"), "second\n")

    def test_root_commit_patch(self):
        root = self.git("rev-list", "--max-parents=0", "HEAD").split()[0]

        name, raw = app.patch_download({"hash": [root]})

        self.assertIn(b"new file mode", raw)

    def test_patch_apply_failure_leaves_working_tree_untouched(self):
        self.write_file("tracked.txt", "changed\n")
        _, raw = app.patch_download({"hash": ["WIP"]})
        self.write_file("tracked.txt", "something else entirely\n")  # 当たらない状態にする

        with self.assertRaises(ValueError):
            app.api_patch_apply({"data": base64.b64encode(raw).decode("ascii")})

        self.assertEqual(self.read_file("tracked.txt"), "something else entirely\n")

    def test_patch_apply_rejects_bad_input(self):
        for data in ("", base64.b64encode(b"   \n").decode("ascii"), "not base64!!"):
            with self.assertRaises(app.UserError):
                app.api_patch_apply({"data": data})
        with self.assertRaises(ValueError):
            app.api_patch_apply({"data": base64.b64encode(b"this is not a patch\n").decode("ascii")})

    def test_patch_apply_rejects_paths_outside_repository(self):
        patch = (b"diff --git a/../evil.txt b/../evil.txt\nnew file mode 100644\n--- /dev/null\n+++ b/../evil.txt\n@@ -0,0 +1 @@\n+x\n")

        with self.assertRaises(ValueError):
            app.api_patch_apply({"data": base64.b64encode(patch).decode("ascii")})

        self.assertFalse(os.path.exists(os.path.join(os.path.dirname(self.repo), "evil.txt")))

    def commit_second(self):
        self.write_file("tracked.txt", "second\n")
        self.git("commit", "-q", "-am", "second commit")
        return self.git("rev-parse", "HEAD").strip()

    def test_compare_patch_is_diff_between_two_commits(self):
        second = self.commit_second()

        name, raw = app.patch_download({"from": [self.head], "to": [second]})

        self.assertEqual(name, f"{self.head[:7]}..{second[:7]}.patch")
        self.assertIn(b"+second", raw)
        self.git("reset", "-q", "--hard", self.head)
        app.api_patch_apply({"data": base64.b64encode(raw).decode("ascii")})
        self.assertEqual(self.read_file("tracked.txt"), "second\n")

    def test_compare_patch_to_wip_includes_untracked_files(self):
        self.write_file("tracked.txt", "changed\n")
        self.write_file("new.txt", "new file\n")
        index_before = self.git("ls-files", "--stage")

        name, raw = app.patch_download({"from": [self.head], "to": ["WIP"]})

        self.assertEqual(name, self.head[:7] + "..wip.patch")
        self.assertIn(b"+changed", raw)
        self.assertIn(b"+new file", raw)
        self.assertEqual(self.git("ls-files", "--stage"), index_before)

    def test_compare_patch_without_difference_is_rejected(self):
        with self.assertRaises(app.UserError):
            app.patch_download({"from": [self.head], "to": [self.head]})

    def test_patch_am_applies_patch_as_commits(self):
        second = self.commit_second()
        _, raw = app.patch_download({"hash": [second]})
        self.git("reset", "-q", "--hard", self.head)

        result = app.api_patch_am({"data": base64.b64encode(raw).decode("ascii")})

        self.assertTrue(result["ok"])
        self.assertEqual(self.git("log", "-1", "--format=%s").strip(), "second commit")
        self.assertEqual(self.git("rev-list", "--count", f"{self.head}..HEAD").strip(), "1")
        self.assertEqual(self.read_file("tracked.txt"), "second\n")
        self.assertEqual(self.git("status", "--porcelain").strip(), "")

    def test_patch_am_failure_restores_previous_state(self):
        second = self.commit_second()
        _, raw = app.patch_download({"hash": [second]})
        self.git("reset", "-q", "--hard", self.head)
        self.write_file("tracked.txt", "diverged\n")
        self.git("commit", "-q", "-am", "diverged")
        before = self.git("rev-parse", "HEAD").strip()

        with self.assertRaises(ValueError):
            app.api_patch_am({"data": base64.b64encode(raw).decode("ascii")})

        self.assertEqual(self.git("rev-parse", "HEAD").strip(), before)
        self.assertFalse(os.path.exists(os.path.join(self.repo, ".git", "rebase-apply")))  # am の途中状態を残さない
        self.assertEqual(self.read_file("tracked.txt"), "diverged\n")

    def test_patch_am_rejects_plain_diff(self):
        self.write_file("tracked.txt", "changed\n")
        _, raw = app.patch_download({"hash": ["WIP"]})  # format-patch ではなく git diff の出力
        self.git("checkout", "--", "tracked.txt")

        with self.assertRaises(ValueError):
            app.api_patch_am({"data": base64.b64encode(raw).decode("ascii")})

        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.head)
        self.assertFalse(os.path.exists(os.path.join(self.repo, ".git", "rebase-apply")))

    def test_patch_am_does_not_touch_operation_in_progress(self):
        second = self.commit_second()
        _, raw = app.patch_download({"hash": [second]})
        self.git("reset", "-q", "--hard", self.head)
        busy = os.path.join(self.repo, ".git", "rebase-apply")
        os.makedirs(busy)  # 別の rebase / am の途中を模す。am --abort がこれを消してはいけない

        with self.assertRaises(app.UserError):
            app.api_patch_am({"data": base64.b64encode(raw).decode("ascii")})

        self.assertTrue(os.path.isdir(busy))

    def test_patch_am_rejects_bad_input(self):
        for data in ("", base64.b64encode(b"   \n").decode("ascii"), "not base64!!"):
            with self.assertRaises(app.UserError):
                app.api_patch_am({"data": data})

    def test_patch_am_is_a_write_operation_for_the_engine(self):
        from git_graph import engine
        self.assertEqual(engine.OPERATIONS["patch_am"], True)
        self.assertIn("/api/patch-am", ENGINE_ROUTES)  # engine の操作が自分で記録する
        self.assertIn("patch_am", engine.LABEL_KEYS)
        self.assertIs(app.ROUTES[("POST", "/api/patch-am")], app.api_patch_am)

    def test_diff_page_has_patch_button_and_file_link(self):
        second = self.commit_second()
        page = viewer.render_diff_page({"hash": [second], "path": ["tracked.txt"]})
        self.assertIn('id="pbtn"', page)
        self.assertIn(html.escape(json.dumps({"hash": second}), quote=True), page)
        self.assertIn(f'href="/files?hash={second}&amp;path=&amp;file=tracked.txt"', page)

        page = viewer.render_diff_page({"from": [self.head], "to": [second], "path": ["tracked.txt"]})
        self.assertIn(html.escape(json.dumps({"from": self.head, "to": second}), quote=True), page)
        self.assertIn(f'href="/files?hash={second}&amp;path=&amp;file=tracked.txt"', page)

    def test_diff_page_file_link_falls_back_to_parent_for_deleted_file(self):
        self.git("rm", "-q", "tracked.txt")
        self.git("commit", "-q", "-m", "remove tracked")
        removed = self.git("rev-parse", "HEAD").strip()

        page = viewer.render_diff_page({"hash": [removed], "path": ["tracked.txt"]})

        self.assertIn(f'href="/files?hash={self.head}&amp;path=&amp;file=tracked.txt"', page)  # 削除したコミットには無いので親

    def test_diff_page_wip_has_patch_button_in_side_pane_only_and_amend_has_none(self):
        self.write_file("tracked.txt", "changed\n")
        page = viewer.render_diff_page({"path": ["tracked.txt"], "wip": ["unstaged"]})
        self.assertIn('id="sidePatchCreate"', page)
        self.assertIn(html.escape(json.dumps({"hash": "WIP"}), quote=True), page)
        self.assertNotIn('id="pbtn"', page)  # 見出し側には出さない (左ペインと重複するため)
        self.assertIn('href="/files?hash=WIP&amp;path=&amp;file=tracked.txt"', page)
        amend = viewer.render_diff_page({"path": ["tracked.txt"], "wip": ["amend"]})
        self.assertNotIn('id="pbtn"', amend)
        self.assertNotIn('id="sidePatchCreate"', amend)

    def test_query_blob_helpers_for_file_copy(self):
        from git_graph.query import files as qf
        commit = self.commit_file("copied.txt", "to copy\n", "add copied")
        self.assertEqual(qf.commit_of(commit), commit)
        qf.require_blob(commit, "copied.txt")
        with self.assertRaises(app.UserError):
            qf.require_blob(commit, "")  # コミット直下はディレクトリ (tree) なので、コピーできない
        self.assertEqual(qf.blob_for_worktree(commit, "copied.txt"), b"to copy\n")
        with self.assertRaises(ValueError):
            qf.blob_for_worktree(commit, "missing.txt")

    def test_files_page_patch_menu_items_share_patch_ops(self):
        page = viewer.render_files_page()

        for removed in ('id="patchCreateBtn"', 'id="patchBar"', 'id="patchApplyBtn"', 'id="patchAmBtn"', 'id="patchFile"'):
            self.assertNotIn(removed, page)  # パッチ作成・適用は「その他」メニューに統一した (左ペインのボタンは出さない)
        for removed in ('id="patchApplyBtn"', 'id="patchAmBtn"', 'id="patchFile"'):
            self.assertNotIn(removed, page)  # WIP のパッチ作成・適用は「その他」メニューへ移した
        other = page[page.index('id="otherActions"'):]
        other = other[:other.index("</div>")]
        for item in ('id="wipPatchCreateBtn"', 'id="wipPatchApplyBtn"', 'id="wipPatchAmBtn"'):
            self.assertIn(item, other)
        js = page_with_assets(page, ("js",))
        self.assertIn('commit: () => (page === "files" && here', js)  # 表示中のコミットでパッチ作成の対象を判定する
        self.assertEqual(js.count("const PatchOps = "), 1)  # 共通部品は 1 度だけ入る
        self.assertIn("/api/patch-am", js)
        self.assertIn("/api/patch-apply", js)

    def test_graph_page_patch_menu_items_share_patch_ops_with_the_files_page(self):
        index = app.render_main_page()
        other = index[index.index('id="otherActions"'):]
        other = other[:other.index("</div>")]
        for item in ('id="wipPatchCreateBtn"', 'id="wipPatchApplyBtn"', 'id="wipPatchAmBtn"'):
            self.assertIn(item, other)
        js = page_with_assets(index)
        self.assertEqual(js.count("const PatchOps = "), 1)
        self.assertNotIn("wipPatchBarHtml", js)  # 右ペインの WIP にはもう置かない
        self.assertNotIn("function downloadPatch", js)
        self.assertNotIn("function pickPatchFile", js)
        # writable はグラフを読み込んで初めて分かるので、起動時だけでなく setGraphData でも有効・無効を更新する
        self.assertIn("function updatePatchMenu()", js)
        body = js[js.index("function setGraphData(r) {"):]
        body = body[:body.index("\n}\n")]
        self.assertIn("updatePatchMenu();", body)

    def test_start_page_is_first_wip_file_in_the_unified_file_view_and_only_once(self):
        from git_graph import server
        previous = (state.START_WIP, state.WRITABLE)
        self.addCleanup(lambda: (setattr(state, "START_WIP", previous[0]), setattr(state, "WRITABLE", previous[1])))
        state.START_WIP = state.WRITABLE = True
        self.write_file("tracked.txt", "changed\n")

        self.assertEqual(server.start_page_url(), "/files?hash=WIP&side=changes")
        self.assertIsNone(server.start_page_url())  # 一度だけ。2回目以降の / (topボタンなど) はグラフ

        state.START_WIP = True
        state.WRITABLE = False  # 書き込めないときは、コミットできないのでグラフから
        self.assertIsNone(server.start_page_url())
        state.WRITABLE = True
        self.git("checkout", "--", "tracked.txt")
        state.START_WIP = True
        self.assertEqual(server.start_page_url(), "/files?hash=WIP")
        page = viewer.render_diff_page({"wip": ["unstaged"]})
        self.assertIn(f"<h1>{tr('no_changes')}", page)
        self.assertIn(f">{tr('no_diff')}<", page)
        self.assertIn(f">{tr('no_changes')}<", page)

    def test_root_redirects_to_start_page_unless_a_query_is_given(self):
        from urllib.request import HTTPRedirectHandler, build_opener
        previous = (state.START_WIP, state.WRITABLE, state.OPTS)
        self.addCleanup(lambda: (setattr(state, "START_WIP", previous[0]), setattr(state, "WRITABLE", previous[1]),
                                 setattr(state, "OPTS", previous[2])))
        state.START_WIP = state.WRITABLE = True
        state.OPTS = SimpleNamespace(host="127.0.0.1", revs=[], no_remotes=False, no_tags=False, rankdir="BT", no_count=False)
        self.write_file("tracked.txt", "changed\n")
        server = app.QuietServer(("127.0.0.1", 0), app.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"

        class NoRedirect(HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None
        opener = build_opener(NoRedirect)
        with opener.open(base + "/?commit_hash=" + self.head) as response:  # 指定付きは移さず、フラグも使わない
            self.assertEqual(response.status, 200)
        with self.assertRaises(HTTPError) as cm:
            opener.open(base + "/")
        self.assertEqual((cm.exception.code, cm.exception.headers["Location"]),
                         (302, "/files?hash=WIP&side=changes"))  # 先頭ファイルの差分ではなく変更一覧
        cm.exception.close()
        with opener.open(base + "/") as response:  # 2回目はグラフの画面
            self.assertEqual(response.status, 200)

    def test_warm_graph_builds_in_background_one_at_a_time(self):
        done, release = threading.Event(), threading.Event()
        def slow(q):
            done.set()
            release.wait(5)
        with mock.patch.object(graph_module, "graph_payload", side_effect=slow) as payload:
            graph_module.warm_graph()
            self.assertTrue(done.wait(5))
            graph_module.warm_graph()  # 作っている最中は、もう 1 つは始めない
            release.set()
            for _ in range(200):
                if not graph_module._warm_lock.locked():
                    break
                time.sleep(0.01)
        self.assertEqual(payload.call_count, 1)
        self.assertFalse(graph_module._warm_lock.locked())

    def test_wip_diff_page_has_push_pull_fetch_buttons_even_without_changes(self):
        previous = (state.WRITABLE, state.WIP_ENABLED)
        self.addCleanup(setattr, state, "WRITABLE", previous[0])
        self.addCleanup(setattr, state, "WIP_ENABLED", previous[1])
        state.WRITABLE = state.WIP_ENABLED = True
        for query in ({"wip": ["unstaged"]}, {"path": ["tracked.txt"], "wip": ["unstaged"]}):
            page = viewer.render_diff_page(query)
            for act in ("push", "pull", "fetch"):
                self.assertIn(f'data-cact="{act}"', page)
            self.assertIn('"/api/push-targets"', page_with_assets(page, ("js",)))  # push の部品 (wip_diff_remote.js) は、メニューバーと共に個別配信
            self.assertLess(page.index("const T = "), page.index("function openDialog"))
            self.assertEqual(page.count("const T = "), 1)
        state.WRITABLE = False  # 読み取り専用では、ボタンは出したまま (JS が無効にする)。push の部品は入れない
        page = viewer.render_diff_page({"wip": ["unstaged"]})
        self.assertIn('data-writable="0"', page)
        self.assertNotIn("/api/push-targets", page)
        self.assertNotIn("/api/push-targets", page_with_assets(page, ("js",)))

    def toolbar_of(self, page):
        """ページ中の共通メニューバー (compareControls) の部分。"""
        start = page.index('id="compareControls"')
        return page[start:page.index('id="panes"', start)]

    def test_all_screens_share_one_full_width_menubar(self):
        # グラフ / ファイル表示 / 差分の 3 画面は、同じ定義 (static/menubar.html) から作った同じメニューバーを、左右のペインの外 (全幅) に持つ
        from git_graph.i18n import render_main_page
        previous = (state.WRITABLE, state.WIP_ENABLED)
        self.addCleanup(setattr, state, "WRITABLE", previous[0])
        self.addCleanup(setattr, state, "WIP_ENABLED", previous[1])
        state.WRITABLE = state.WIP_ENABLED = True
        head = self.git("rev-parse", "HEAD").strip()
        pages = {
            "graph": render_main_page(),
            "files": viewer.render_files_page(),
            "diff-commit": viewer.render_diff_page({"hash": [head], "path": ["tracked.txt"]}),
            "diff-commit-no-file": viewer.render_diff_page({"hash": [head]}),  # メニューバーの移動先。ファイルを選んでいなくても開ける
            "diff-wip": viewer.render_diff_page({"wip": ["unstaged"]}),
        }
        reload_ids = ("reload", "rld", "reloadBtn")  # 再読み込みボタンの id だけは、画面ごとに違う
        id_sets = {}
        for name, page in pages.items():
            with self.subTest(name):
                self.assertEqual(page.count('id="compareControls"'), 1)
                self.assertLess(page.index('id="compareControls"'), page.index('id="panes"'))  # 左右ペインの外 = 全幅
                bar = self.toolbar_of(page)
                ids = [i for i in re.findall(r'\bid="(\w+)"', bar) if i not in reload_ids]
                self.assertEqual(len(ids), len(set(ids)), "id が重複している")
                id_sets[name] = set(ids)
                self.assertEqual(sum(f'id="{i}"' in bar for i in reload_ids), 1)
                for element in ('id="wipBtn"', 'id="topBtn"', 'id="actionTarget"', 'id="cmpA"', 'id="cmpB"', 'id="swapAbBtn"',
                                'id="clearCmpBtn"', 'id="graphZoomReset"', 'id="otherActions"', 'id="quitBtn"', 'id="undoBtn"',
                                'id="mergeBtn"', 'id="rebaseBtn"', 'data-cact="branch"', 'data-cact="tag"', 'data-cact="checkout"',
                                'id="quitModal"'):
                    self.assertIn(element, page)
                for act in ("push", "pull", "fetch"):
                    self.assertIn(f'data-cact="{act}"', bar)
                self.assertNotIn("{{", page)
        graph_ids = id_sets.pop("graph")
        for name, ids in id_sets.items():
            self.assertEqual(ids ^ graph_ids, set(), f"{name}: グラフのメニューバーと項目が違う")
        for name in ("files", "diff-commit", "diff-wip"):
            # T は共通ダイアログ (ページに入れる動的な部分)、mbSay は page_menubar.js (files / diff とも個別配信)
            self.assertEqual(pages[name].count("const T = "), 1)
            self.assertLess(pages[name].index("const T = "), pages[name].index("function openDialog"))  # T の定義は、使う側のダイアログより先
            self.assertIn("function mbSay", page_with_assets(pages[name], ("js",)))
        self.assertIn(f'data-commit="{head}"', pages["diff-commit"])
        self.assertIn('data-wip="1"', pages["diff-wip"])
        self.assertIn('data-page="files"', pages["files"])
        self.assertIn('data-page="graph"', pages["graph"])
        self.assertNotIn("sideRemote", pages["diff-wip"])  # push / pull は左ペインではなくメニューバーにある
        self.assertIn('id="navGraphBtn"', pages["files"])  # ファイル表示の JS が付け替えるボタンが、メニューバーの中にある

    def test_selection_highlight_is_shared_by_the_graph_and_the_files_log(self):
        # 対象 / A / B の保存形式と、ログの行の強調のスタイルは、グラフ・メニューバー・ファイル表示のログで 1 つだけ持つ (log_select.js / log_select.css)
        page = app.render_main_page()
        app_js, app_css = page_with_assets(page, ("js",)), page_with_assets(page, ("css",))
        self.assertLess(page.index('src="/static/common/log_select.js"'), page.index('src="/static/graph/js/01_core.js"'))  # グラフの部品より先に定義する
        self.assertEqual(app_js.count('"git_graph_ui_sel"'), 1)  # 保存のキーは LogSel だけが持つ
        self.assertNotIn("UI_SEL_KEY", app_js)
        self.assertIn("LogSel.save({compareA: compareAHash, compareB: compareBHash, actionHash: actionHash})", app_js)
        # 強調のスタイル: グラフのログ画面とファイル表示のログは、どちらも table.log の行なので、同じルールが効く
        self.assertNotIn("__LOG_SELECT_CSS__", app_css)
        for rule in ("table.log tr.actionTarget td", "table.log tr.clickable.cmpA td", "table.log tr.clickable.cmpB td", "table.log tr.actionTarget.cmpA td"):
            self.assertIn(rule, app_css)
        self.assertNotIn("file-log", app_css)
        self.assertLess(app_css.index("table.log tr.clickable.cmpA td"), app_css.index(".compare-log-col table.log tr.log-common td"))  # 差し込む位置は、元のルールの位置 (log-common の背景が A / B より優先される順序を変えない)
        files = page_with_assets(viewer.render_files_page(), ("js",))  # ファイル表示の JS (page_menubar / log_select を含む)
        css_files = page_with_assets(viewer.render_files_page(), ("css",))
        self.assertEqual(files.count("const LogSel = "), 1)
        self.assertEqual(files.count('"git_graph_ui_sel"'), 1)  # メニューバー (page_menubar.js) も、キーを自前で持たない
        self.assertLess(files.index("const LogSel = "), files.index("function fileLogRow("))
        self.assertLess(files.index("const LogSel = "), files.index("const sel = LogSel.load() || {};"))
        self.assertIn("const save = () => LogSel.save(sel);", files)
        self.assertIn("LogSel.kinds(c[0], LogSel.load())", files)  # 描画時に、対象 / A / B の行へクラスを付ける
        self.assertIn("LogSel.onChange(sel => {", files)  # メニューでの変更に追従する
        self.assertIn("LogSel.markRows(content, sel);\n  if (logGraphCur) logGraphCur.sync();", files)  # 強調と、マージグラフの選択中の線
        for rule in ("table.log tr.cmpA td", "table.log tr.cmpB td", "table.log tr.actionTarget td"):
            self.assertIn(rule, css_files)
        self.assertNotIn("file-log", css_files)
        diff = page_with_assets(viewer.render_diff_page({"wip": ["unstaged"]}), ("js",))  # page_menubar.js を使う、もう 1 つのページ (log_select.js は共通ファイル)
        self.assertEqual(diff.count("const LogSel = "), 1)
        self.assertEqual(diff.count('"git_graph_ui_sel"'), 1)
        self.assertLess(diff.index("const LogSel = "), diff.index("const sel = LogSel.load() || {};"))

    def test_commit_log_rows_chips_and_drag_and_drop_are_shared_by_the_graph_and_the_files_log(self):
        # ログの行・ブランチ / タグの札・コミットのドラッグ&ドロップは、グラフのログ画面とファイル表示のログで 1 つだけ持つ (commit_log.js / commit_log.css)
        page = app.render_main_page()
        app_js, app_css = page_with_assets(page, ("js",)), page_with_assets(page, ("css",))
        core, screens = "/* ---- /static/graph/js/01_core.js ---- */", "/* ---- /static/graph/js/07_screens.js ---- */"
        self.assertLess(app_js.index("const LogSel = "), app_js.index("const CommitLog = "))
        self.assertLess(app_js.index("const CommitLog = "), app_js.index(core))  # グラフの部品より先に定義する
        for call in ("CommitLog.rowHtml(c, {extraClass: extraClass, graphTd: graphTd, chips: chips(c[0])})",  # グラフの行の描画
                     "CommitLog.chipsHtml(n.refs, currentBranch)", "CommitLog.copyLink(h)", "const COLORS = CommitLog.COLORS;"):
            self.assertIn(call, app_js[app_js.index(core):app_js.index(screens)])
        self.assertIn("CommitLog.createDrag({", app_js[app_js.index(screens):])
        graph_part = app_js[app_js.index(core):]
        for gone in ("let nodeDrag", "function endNodeDrag", "DRAG_THRESHOLD", "const COLORS = {"):  # ドラッグの動きと色は、グラフ側に別の実装を持たない
            self.assertNotIn(gone, graph_part)
        self.assertEqual(app_js.count('{branch: "#b7e4a7"'), 1)  # ブランチ / タグの色の定義は 1 か所
        self.assertEqual(app_js.count("function createDrag("), 1)
        # スタイル: 表・札・コピー記号・ドラッグ中の表示は、共通のファイルから app.css の元の位置に差し込む
        self.assertNotIn("__COMMIT_LOG_CSS__", app_css)
        self.assertEqual(app_css.count("#dragTip {"), 1)
        self.assertEqual(app_css.count(".chip { display: inline-block"), 1)
        self.assertEqual(app_css.count("table.log td.h { width: 1%"), 1)
        self.assertLess(app_css.index("table.log td.h { width: 1%"), app_css.index(".compare-log-col table.log td.h"))  # 比較ログの幅の指定が、共通の指定より後 (優先される順序)
        files = page_with_assets(viewer.render_files_page())
        self.assertEqual(files.count("const CommitLog = "), 1)
        self.assertLess(files.index("const CommitLog = "), files.index("function fileLogRow("))
        self.assertIn("CommitLog.rowHtml(c, {extraClass: LogSel.kinds(c[0], LogSel.load()), chips: refChips(c[0]), graphLink: true, graphTd: graphTd})", files)
        self.assertEqual(files.count("CommitLog.tableHtml("), 3)  # コミットログ / ファイルのログ / ディレクトリのログ (showLogList) と、その他メニューの一覧 (showOtherList / showOtherReflog) は、同じ表 (CommitLog.tableHtml) を使う
        self.assertIn("function refChips(h) { return CommitLog.chipsHtml((refLabels || {})[h], \"\"); }", files)
        # push / fetch 後: ref-labels を取り直したうえで、表示中のログ行のブランチ / タグも更新する
        self.assertIn("function refreshVisibleRefChips()", files)
        self.assertIn("refreshVisibleRefChips();  // 表示中のログ行のブランチ / タグも更新する", files)
        self.assertIn('rc.innerHTML = refChips(tr.getAttribute("data-h"));', files)
        self.assertIn("window.refreshFilesState = function ()", files)
        self.assertEqual(files.count('{branch: "#b7e4a7"'), 1)  # ファイル表示にも、色の定義を別に持たない (CommitLog の 1 か所だけ)
        self.assertIn("function copyText(", files)  # 行のコピー記号 (.copy) の処理
        for rule in ("table.log td.h { width: 1%", ".log-host { container: loglist / inline-size; }", "#dragTip {", "tr.drop-target {"):
            self.assertIn(rule, page_with_assets(viewer.render_files_page(), ("css",)))
        self.assertIn("table.dir-log td { border-bottom: 1px solid #e3e3e3;", files)  # ディレクトリ一覧は、自分の表のスタイルを持つ
        # ドラッグ&ドロップ: 動きは共通。落としたときに、メニューバーの AB操作メニューを開く
        self.assertIn("CommitLog.createDrag({", files)
        self.assertIn("onDrop: (from, hit) => { if (window.mbSetAB) window.mbSetAB(from, hit.hash); },", files)
        self.assertIn('content.addEventListener("pointerdown", ev => {', files)
        self.assertIn("window.mbSetAB = (a, b) => {", files)
        diff = viewer.render_diff_page({"wip": ["unstaged"]})
        self.assertIn("window.mbSetAB = (a, b) => {", page_with_assets(diff, ("js",)))  # page_menubar.js は、差分ページにも個別配信する

    def test_log_infinite_scroll_and_search_are_shared_by_the_graph_and_the_files_log(self):
        # ログの続きの読み込み (無限スクロール)・件数の表示・検索 (条件・入力欄・ボタン) は、グラフのログ画面とファイル表示のログで 1 つだけ持つ (commit_log.js)
        app_js, app_css = page_with_assets(app.render_main_page(), ("js",)), page_with_assets(app.render_main_page(), ("css",))
        self.assertEqual(app_js.count("function createPager("), 1)
        self.assertEqual(app_js.count("const SEARCH_FIELDS = "), 1)
        graph_part = app_js[app_js.index("/* ---- /static/graph/js/01_core.js ---- */"):]
        log_screen = graph_part[graph_part.index("function showLog("):graph_part.index("function showTargetLog(")]
        self.assertIn("CommitLog.createPager({", log_screen)
        self.assertIn("count.textContent = CommitLog.countText(search, pg.done, pg.skip, pg.total);", log_screen)
        self.assertNotIn("new IntersectionObserver(", log_screen)  # 見張りは共通のエンジンが置く
        self.assertNotIn("LOG_SEARCH_FIELDS", graph_part)
        self.assertIn("CommitLog.bindSearch(listView, {", graph_part)
        self.assertIn("const CHUNK = CommitLog.CHUNK;", graph_part)
        self.assertEqual(app_css.count(".log-search {"), 1)  # 検索欄のスタイルも 1 か所
        files = page_with_assets(viewer.render_files_page())
        self.assertEqual(files.count("function createPager("), 1)
        self.assertEqual(files.count("const SEARCH_FIELDS = "), 1)
        self.assertIn("CommitLog.bindSearch(content, {", files)
        self.assertIn(".log-search {", files)
        for call in ('showLogList(path, () => currentFile === path && currentView === "log");',  # このファイルのログ
                     'showLogList("", () => currentFile === path && currentView === "clog");',  # ファイルを開いた状態のコミットログ
                     'showLogList(path, () => seq === dirLogSeq && !currentFile && dirLogOn && !commitLogOn);',  # このディレクトリのログ
                     'showLogList("", () => seq === dirLogSeq && !currentFile && dirLogOn && commitLogOn);'):  # ディレクトリ側のコミットログ
            self.assertIn(call, files)
        self.assertNotIn("loadCommitLog", files)  # 「さらに読み込む」ボタンの実装は無い
        self.assertNotIn("log-more", files)
        locales = Path(viewer.__file__).parent / "locales"
        for key in ("dir_log_more", "log_load_more"):  # 無限スクロールになって、使われなくなった文言
            for lang in ("en", "ja"):
                self.assertNotIn('"%s":' % key, (locales / (lang + ".json")).read_text(encoding="utf-8"))

    def test_menubar_marks_unavailable_actions_by_capability_flags(self):
        # できない操作は隠さず無効にする。書き込み・作業ツリーが使えないことは、メニューバーの data 属性で JS に伝える
        previous = (state.WRITABLE, state.WIP_ENABLED)
        self.addCleanup(setattr, state, "WRITABLE", previous[0])
        self.addCleanup(setattr, state, "WIP_ENABLED", previous[1])
        state.WRITABLE = False
        state.WIP_ENABLED = True
        for page in (viewer.render_diff_page({"wip": ["unstaged"]}), viewer.render_files_page()):
            self.assertIn('data-writable="0"', page)
            self.assertNotIn("/api/push-targets", page)  # push の部品は入れない
            self.assertIn('data-cact="branch"', page)  # 項目は出したまま (JS が無効にする)
            self.assertIn('id="quitBtn"', page)
        state.WRITABLE = True
        self.assertIn('data-writable="1"', viewer.render_files_page())
        self.assertIn('data-worktree="1"', viewer.render_files_page())

    def test_wip_pages_link_back_to_the_graph_with_wip_selected(self):
        # WIP を選んだままグラフ - ファイル - 差分と移っても、グラフへ戻ると WIP が選ばれている (HEAD に飛ばない)
        for wip in ("unstaged", "staged", "untracked"):
            with self.subTest(wip):
                page = viewer.render_diff_page({"wip": [wip]})
                self.assertIn('href="/?select_wip=1"', page)
        head = self.git("rev-parse", "HEAD").strip()
        commit_page = viewer.render_diff_page({"hash": [head]})
        self.assertIn(f'href="/?select_hash={head}"', commit_page)
        self.assertNotIn("select_wip", commit_page)
        self.assertIn("select_wip", page_with_assets(viewer.render_files_page()))  # ファイル表示は JS で、表示中の hash が WIP のときに付け替える
        boot = (Path(app.__file__).parent / "git_graph" / "static" / "graph" / "js" / "09_boot.js").read_text(encoding="utf-8")
        self.assertIn('qs.get("select_wip")', boot)
        self.assertIn(
            'else if (screen.screen === "home") {\n      if (DATA.nodes && DATA.nodes["WIP"]) openWip();\n      else if (actionHash) revealHash(actionHash);\n      else scrollToHead();',
            boot,
        )

    def test_diff_page_marks_files_current_and_keeps_graph_navigation_available(self):
        # 差分ページはファイル表示として扱い、グラフへはいつでも遷移できる
        head = self.git("rev-parse", "HEAD").strip()
        queries = [{"hash": [head]}, {"hash": [head], "path": ["tracked.txt"]}, {"wip": ["unstaged"]}, {"wip": ["staged"]}]
        for q in queries:
            with self.subTest(q):
                page = viewer.render_diff_page(q)
                self.assertRegex(page, r'<span class="iconbtn current page-nav" id="navFilesBtn"')
                self.assertRegex(page, r'<a class="sbtn iconbtn page-nav" id="navGraphBtn" href="/')
                self.assertNotRegex(page, r'<button[^>]*id="navFilesBtn"')

    def test_wip_commit_form_is_shared_between_graph_and_file_view(self):
        # グラフ・ファイル表示・差分は、WIP の一覧とコミットフォームに、同じ 1 つの実装 (wip_panel.js) を使う。
        # 画面ごとに作り直すと、amend や差分マークが画面によって違ってしまうため
        from git_graph.i18n import render_main_page
        previous = (state.WRITABLE, state.WIP_ENABLED)
        self.addCleanup(setattr, state, "WRITABLE", previous[0])
        self.addCleanup(setattr, state, "WIP_ENABLED", previous[1])
        state.WRITABLE = state.WIP_ENABLED = True
        self.write_file("tracked.txt", "working tree change\n")
        panel = viewer.WIP_PANEL_JS
        self.assertIn("const WipPanel", panel)
        files_raw = viewer.render_files_page()
        raw = {
            "graph": render_main_page(),
            "files": files_raw,
            "diff": viewer.render_diff_page({"path": ["tracked.txt"], "wip": ["unstaged"]}),
            "diff-amend": viewer.render_diff_page({"path": ["tracked.txt"], "wip": ["amend"]}),
        }
        pages = {name: page_with_assets(page) for name, page in raw.items()}
        for name, page in pages.items():
            with self.subTest(name):
                self.assertIn(panel, page)  # 同じ実装 (wip_panel.js / wip_panel.css) が個別ファイルとして配信されている
                self.assertNotIn('id="cbtn"', page)  # 画面ごとの作りかけのコミットフォームは無い
                self.assertNotIn('class="wck"', page)
        panel_css = viewer.read_asset("common/wip_panel.css")
        self.assertIn(panel_css, pages["files"])
        self.assertIn(panel_css, pages["diff"])
        for name in ("files", "diff", "diff-amend"):  # ファイル表示 / 差分は、パネルが使う文言を T に持つ (ページに置く動的な部分)
            for key in viewer.WIP_PANEL_TEXT_KEYS:
                self.assertIn(f'"{key}":', raw[name], f"{name}: T に {key} が無い")
        for name in ("diff", "diff-amend"):
            self.assertIn('id="wipPanel"', raw[name])
            self.assertIn('mountWipPanel(document.getElementById("wipPanel"), {diff: true});</script>', raw[name])
        self.assertIn('id="wipCommitPanel"', files_raw)
        self.assertIn('id="wipCommitView"', files_raw)
        self.assertIn('mountWipPanel(document.getElementById("wipCommitPanel"), {onFiles: wipFilesChanged})', pages["files"])  # 接続は files/wip_mount.js (動的な文言 T は、ページに置く)
        self.assertIn('params.set("dfrom", change.hash)', viewer.read_asset("common/wip_panel_mount.js"))
        self.assertIn('params.get("dto") === "WIP"', viewer.read_asset("common/wip_panel_mount.js"))
        self.assertIn('get("hash") === "WIP"', pages["files"])  # 作業ツリーを開いているときだけ出す
        self.assertIn("wipPanel.render(detailView", pages["graph"])

    def test_commit_and_compare_diff_pages_keep_their_own_file_list(self):
        head = self.git("rev-parse", "HEAD").strip()
        page = viewer.render_diff_page({"hash": [head], "path": ["tracked.txt"]})
        self.assertNotIn('id="wipPanel"', page)
        self.assertNotIn("WipPanel", page)  # コミットの表示にはコミットフォームは要らない
        self.assertIn('href="/files?', page)

    def test_commit_diff_page_without_a_file_lists_the_files(self):
        head = self.git("rev-parse", "HEAD").strip()
        page = viewer.render_diff_page({"hash": [head]})
        self.assertIn(tr("select_file"), page)
        self.assertNotIn(f">{tr('no_diff')}<", page)

    def test_commit_refs_lists_branches_pointing_at_the_commit(self):
        # ファイル表示・差分のメニューバーのチェックアウトが、選択肢 (そのコミットに付いたブランチ) を作るのに使う
        from git_graph import gitstate
        head = self.git("rev-parse", "HEAD").strip()
        self.git("branch", "menubar-refs-test", head)
        refs = gitstate.commit_refs(head)
        self.assertIn("menubar-refs-test", refs["local"])
        self.assertEqual(refs["local"], sorted(refs["local"]))
        self.assertEqual(refs["current"], gitstate.head_state()["branch"])
        self.assertEqual(refs["remote"], [r for r in refs["remote"] if not r.endswith("/HEAD")])
        with self.assertRaises(ValueError):
            gitstate.commit_refs("not-a-hash")

    def test_checkout_and_reset_are_enabled_in_the_menubar_script(self):
        # グラフ以外の画面でも、チェックアウトとリセットはできる (他のグラフ専用の操作は無効のまま)
        script = (Path(viewer.__file__).parent / "static" / "common" / "page_menubar.js").read_text(encoding="utf-8")
        self.assertIn('enable(bar.querySelector(\'[data-cact="checkout"]\')', script)
        self.assertIn('enable($("resetBtn")', script)
        for key in ("checkout_detached_option", "confirm_reset_hard", "reset_submit", "confirm_checkout_branch"):
            self.assertIn(f'"{key}"', (Path(viewer.__file__).read_text(encoding="utf-8")))  # T に入る文言
        page = viewer.render_files_page()
        self.assertIn("async function doCheckout()", page_with_assets(page, ("js",)))
        self.assertIn("async function doReset()", page_with_assets(page, ("js",)))
        self.assertIn('id="resetBtn"', page)

    def test_files_menubar_compares_the_target_with_wip_and_log_clicks_set_the_target(self):
        static = Path(viewer.__file__).parent / "static" / "common"
        script = (static / "page_menubar.js").read_text(encoding="utf-8")
        self.assertIn('enable($("compareWipBtn")', script)  # 操作メニューの「WIPとの比較」は、ファイル表示でも押せる
        self.assertIn('hash: "WIP", dfrom: h, dto: "WIP"', script)  # 対象のコミットから作業ツリーまでの差分を、ファイル表示で出す
        self.assertIn("window.mbSetTarget", script)
        page = viewer.render_files_page()
        self.assertIn('id="compareWipBtn"', page)
        self.assertIn("window.mbSetTarget(rowHash)", page_with_assets(page, ("js",)))  # ログ / blame の行のクリックで、メニューの対象を更新する

    def test_files_page_diff_view_keeps_the_file_log_button(self):
        js = page_with_assets(viewer.render_files_page(), ("js",))
        start = js.index("function loadFileDiff(path)")
        body = js[start:js.index("function loadFileLog(path)", start)]
        self.assertIn("fileLogBtn.hidden = !logHash();", body)  # 差分表示でも「このファイルのログ」を出す
        self.assertNotIn("fileLogBtn.hidden = true;", body)

    def test_files_page_has_a_plain_commit_log_button_at_the_left_that_shows_the_log_in_the_right_pane(self):
        import re
        page = viewer.render_files_page()
        js = page_with_assets(page, ("js",))
        files = re.search(r'<div id="fileActions"[^>]*>(.*?)</div>', page, re.DOTALL).group(1)
        order = re.findall(r'<button id="(\w+)"', files)
        self.assertEqual(order[:5], ["fileCommitLogBtn", "fileLogBtn", "fileBlameBtn", "fileDiffBtn", "fileContentBtn"])  # ログ → このファイルのログ → blame → 今まで通り
        self.assertEqual(order.count("fileLogBtn"), 1)
        self.assertEqual(order.count("fileBlameBtn"), 1)
        dirs = re.search(r'<div id="dirActions"[^>]*>(.*?)</div>', page, re.DOTALL).group(1)
        self.assertEqual(re.findall(r'<button id="(\w+)"', dirs)[:2], ["dirCommitLogBtn", "dirLogBtn"])  # ディレクトリも左端がログ
        # グラフ画面へは移らず、右ペインに出す (ファイルは view=clog、ディレクトリは dirlog の一種)
        self.assertIn('fileCommitLogBtn.onclick = () => { if (currentFile) openView("clog"); };', js)
        self.assertIn("dirCommitLogBtn.onclick = openCommitLogView;", js)
        self.assertIn('else if (view === "clog") loadFileCommitLog();', js)
        self.assertIn('else if (v === "clog") showDirLog(true);', js)
        self.assertIn('p.set("view", dirlog === "clog" ? "clog" : "log")', js)
        start = js.index("function showLogList(path, alive, search)")
        body = js[start:js.index("CommitLog.bindSearch(content", start)]
        self.assertIn('showLogList("", () => currentFile === path && currentView === "clog");', js)  # パスで絞らない (path が空)
        self.assertIn('api("/api/log", Object.assign({rev: rev, path: path, skip: skip, limit: CommitLog.CHUNK}, searchP, graphRow ? {graph: 1} : {}))', body)  # 続きは skip で読む
        self.assertIn("CommitLog.createPager({", body)
        self.assertNotIn("location.href", body)
        self.assertEqual(js.count("fileCommitLogBtn.hidden = !logHash();"), 6)  # 内容 / 内容に戻る / 差分 / 差分編集を抜けた後 / blame / ファイルのログ
        self.assertIn("fileCommitLogBtn.hidden = true;", js[js.index("function loadFileCommitLog()"):start])  # 表示中のログのボタンは出さない
        self.assertIn("dirCommitLogBtn.hidden = commitLogOn || !canLog;", js)
        start = js.index("function startEdit()")
        self.assertIn("[fileCommitLogBtn, fileLogBtn,", js[start:js.index("function saveEdit()", start)])  # 編集中は他のボタンと同じく隠す
        for key in ("log", "commit_log_title"):
            for lang in ("en", "ja"):
                self.assertIn('"%s":' % key, (Path(viewer.__file__).parent / "locales" / (lang + ".json")).read_text(encoding="utf-8"))

    def test_files_log_restores_the_scroll_position_when_going_back(self):
        # コミットを選んで別の表示へ移り、戻るで戻ったとき、ログのスクロール位置が先頭に戻らないようにする
        src = (Path(viewer.__file__).parent / "static" / "files" / "js" / "07_boot.js").read_text(encoding="utf-8")
        body = src[src.index("function showLogList(path, alive, search)"):src.index("CommitLog.bindSearch(content")]
        self.assertIn("history.state.logScroll", body)  # 戻るで戻ったとき、履歴に残した位置へ戻す
        self.assertIn("logFresh ? 0 :", body)  # 検索し直したときは先頭から
        self.assertIn("m.scrollTop = Math.max(0, Math.min(restoreTop, m.scrollHeight - m.clientHeight));", body)  # 行が足りなければ、次のページでも戻す
        listener = src[src.index('document.getElementById("main").addEventListener("scroll"'):src.index("fileCommitLogBtn.onclick")]
        self.assertIn('history.replaceState(Object.assign({}, history.state, {logScroll:', listener)  # スクロールしたら位置を履歴に残す
        click = (Path(viewer.__file__).parent / "static" / "files" / "js" / "06_edit.js").read_text(encoding="utf-8")
        self.assertIn("st.logScroll = history.state.logScroll", click)  # 初期表示のログから移るときも、履歴に位置を残す

    def test_files_menubar_git_operations_are_wired_and_their_texts_are_provided(self):
        import re
        from git_graph import pages
        script = (Path(viewer.__file__).parent / "static" / "common" / "page_menubar.js").read_text(encoding="utf-8")
        for button in ("undoBtn", "redoBtn", "mergeBtn", "rebaseBtn", "cherryBtn", "revertBtn", "mergeIntoBtn", "cherryOntoBtn", "rebaseOntoBtn",
                       "rebaseRangeBtn", "rebaseDescendantsBtn", "rebaseEquivalentBtn", "resetBranchBtn", "renameBranchBtn", "deleteBranchBtn",
                       "deleteTagBtn", "deleteRemoteBranchBtn", "findEquivalentParentsBtn", "findEquivalentBranchBtn"):
            self.assertIn('"' + button + '"', script, button)  # ファイル表示でも押せるようにしてある
        for url in ("/api/undo", "/api/merge", "/api/rebase", "/api/cherry-pick", "/api/revert", "/api/ref-delete", "/api/branch-rename", "/api/reset-branch"):
            self.assertIn(url, script, url)
        used = set(re.findall(r"\bT\.([a-z_0-9]+)", script))
        self.assertFalse(used - set(pages.MENUBAR_TEXT_KEYS), sorted(used - set(pages.MENUBAR_TEXT_KEYS)))  # 使う文言は、ページに渡す一覧に入っている

    def test_api_head_returns_the_head_commit(self):
        from git_graph import gitstate
        info = gitstate.head_state()
        self.assertEqual(info["head"], self.git("rev-parse", "HEAD").strip())

    def test_push_targets_lists_remotes_local_branches_and_current_branch(self):
        self.git("branch", "feature/x")
        self.git("remote", "add", "origin", "https://example.invalid/r.git")
        from git_graph import remote as remote_routes
        info = remote_routes.api_push_targets({})
        self.assertEqual([r["name"] for r in info["remotes"]], ["origin"])
        self.assertIn("feature/x", info["branches"])
        self.assertIn(info["current"], info["branches"])

    def test_wip_diff_page_has_patch_create_apply_and_am_like_wip_pane(self):
        self.write_file("tracked.txt", "working tree change\n")
        previous_writable = state.WRITABLE
        try:
            state.WRITABLE = True
            page = viewer.render_diff_page({"path": ["tracked.txt"], "wip": ["unstaged"]})
            amend = viewer.render_diff_page({"path": ["tracked.txt"], "wip": ["amend"]})
            state.WRITABLE = False
            read_only = viewer.render_diff_page({"path": ["tracked.txt"], "wip": ["unstaged"]})
        finally:
            state.WRITABLE = previous_writable

        for element in ('id="sidePatchCreate"', 'id="sidePatchApply"', 'id="sidePatchAm"', 'id="sidePatchFile"'):
            self.assertIn(element, page)
        js = page_with_assets(page, ("js",))
        self.assertIn('"/api/patch-apply"', js)  # 適用の呼び出しは diff/diff_patch.js (作成は HTML のボタンが data で持つ)
        self.assertIn('"/api/patch-am"', js)
        self.assertNotIn('id="sidePatch"', amend)  # 右ペインと同じく、amend の表示にはパッチのボタンを出さない
        self.assertIn('id="sidePatchCreate"', read_only)  # 書き込めなくても作成はできる
        self.assertNotIn('id="sidePatchApply"', read_only)
        self.assertNotIn('id="sidePatchAm"', read_only)

    def test_wip_diff_of_conflicted_file_shows_combined_diff_with_markers(self):
        self.git("checkout", "-q", "-b", "side")
        self.write_file("tracked.txt", "side\n")
        self.git("commit", "-q", "-am", "side change")
        self.git("checkout", "-q", "-")
        self.write_file("tracked.txt", "main\n")
        self.git("commit", "-q", "-am", "main change")
        subprocess.run(["git", "-C", self.repo, "merge", "side"], capture_output=True, check=False)  # 競合して止まる
        out = app.wip_diff("conflict", "tracked.txt", ["tracked.txt"]).decode()
        self.assertIn("diff --cc tracked.txt", out)
        self.assertIn("<<<<<<<", out)
        self.assertNotIn("old mode 0", out)
        html_text = app.diff_lines_html(out)
        self.assertIn('class="dl ad"', html_text)  # 競合の差分も追加行を色分けする

    def test_wip_diff_of_conflicted_file_edited_to_one_side_shows_diff_against_both_sides(self):
        self.git("checkout", "-q", "-b", "side")
        self.write_file("tracked.txt", "side\n")
        self.git("commit", "-q", "-am", "side change")
        self.git("checkout", "-q", "-")
        self.write_file("tracked.txt", "main\n")
        self.git("commit", "-q", "-am", "main change")
        subprocess.run(["git", "-C", self.repo, "merge", "side"], capture_output=True, check=False)  # 競合して止まる
        self.write_file("tracked.txt", "main\n")  # ours と同じ内容にした (combined diff だと中身が空になる)
        out = app.wip_diff("conflict", "tracked.txt", ["tracked.txt"]).decode()
        self.assertIn("@@", out)
        self.assertIn("-side", out)  # theirs との差分は出る
        self.assertIn("+main", out)
        self.assertNotIn("Unmerged path", out)

    def test_mixed_reset_moves_head_and_leaves_changes_unstaged(self):
        self.write_file("tracked.txt", "second commit\n")
        self.git("commit", "-a", "-q", "-m", "second commit")
        second = self.git("rev-parse", "HEAD").strip()

        result = app.api_reset({"hash": self.head, "mode": "mixed"})

        self.assertTrue(result["ok"])
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.head)
        self.assertEqual(self.git("show", "HEAD:tracked.txt"), "initial\n")
        self.assertEqual(self.read_file("tracked.txt"), "second commit\n")
        status = app.parse_status(app.read_status_raw())
        self.assertEqual([item["path"] for item in status["unstaged"]], ["tracked.txt"])
        self.assertEqual(status["staged"], [])
        self.assertNotEqual(second, self.head)

    def test_hard_reset_restores_files_and_removes_later_additions(self):
        self.write_file("later.txt", "remove on hard reset\n")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "second commit")

        result = app.api_reset({"hash": self.head, "mode": "hard"})

        self.assertTrue(result["ok"])
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.head)
        self.assertFalse(os.path.exists(os.path.join(self.repo, "later.txt")))
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_reset_rejects_invalid_mode_without_changing_head(self):
        with self.assertRaises(app.UserError):
            app.api_reset({"hash": self.head, "mode": "invalid"})

        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.head)

    def test_discard_restores_tracked_files_and_removes_new_files(self):
        self.write_file("tracked.txt", "staged version\n")
        self.git("add", "tracked.txt")
        self.write_file("tracked.txt", "unstaged version\n")
        self.write_file("staged-new.txt", "staged new file\n")
        self.git("add", "staged-new.txt")
        self.write_file("untracked.txt", "untracked file\n")

        result = app.api_discard({
            "paths": ["tracked.txt", "staged-new.txt", "untracked.txt"],
        })

        self.assertTrue(result["ok"])
        self.assertEqual(self.read_file("tracked.txt"), "initial\n")
        self.assertFalse(os.path.exists(os.path.join(self.repo, "staged-new.txt")))
        self.assertFalse(os.path.exists(os.path.join(self.repo, "untracked.txt")))
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_discard_rejects_unchanged_paths_without_removing_them(self):
        with self.assertRaises(app.UserError):
            app.api_discard({"paths": ["tracked.txt"]})

        self.assertEqual(self.read_file("tracked.txt"), "initial\n")
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_rebase_moves_topic_commit_onto_target_branch(self):
        self.git("checkout", "-q", "-b", "topic")
        self.write_file("topic.txt", "topic change\n")
        self.git("add", "topic.txt")
        self.git("commit", "-q", "-m", "topic change")
        topic_before = self.git("rev-parse", "HEAD").strip()

        self.git("checkout", "-q", "main")
        self.write_file("main.txt", "main change\n")
        self.git("add", "main.txt")
        self.git("commit", "-q", "-m", "main change")
        target = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", "topic")

        result = app.api_rebase({"hash": target})

        self.assertTrue(result["ok"])
        rebased = self.git("rev-parse", "HEAD").strip()
        self.assertNotEqual(rebased, topic_before)
        self.assertEqual(self.git("rev-parse", "HEAD^").strip(), target)
        self.assertEqual(self.git("show", "HEAD:topic.txt"), "topic change\n")
        self.assertEqual(self.git("show", "HEAD:main.txt"), "main change\n")

    def test_rebase_conflict_stops_in_progress_and_can_be_aborted(self):
        self.git("checkout", "-q", "-b", "topic")
        self.write_file("tracked.txt", "topic version\n")
        self.git("commit", "-a", "-q", "-m", "topic version")
        topic = self.git("rev-parse", "HEAD").strip()

        self.git("checkout", "-q", "main")
        self.write_file("tracked.txt", "main version\n")
        self.git("commit", "-a", "-q", "-m", "main version")
        target = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", "topic")

        result = app.api_rebase({"hash": target})

        self.assertTrue(result["conflict"])  # 自動で中止せず、止める (WIP で解決する)
        self.assertTrue(app.is_rebasing())
        self.assertEqual([f["path"] for f in app.api_status({})["conflicts"]], ["tracked.txt"])
        app.api_abort({})  # 中断すれば、元の状態に戻る
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), topic)
        self.assertEqual(self.read_file("tracked.txt"), "topic version\n")
        self.assertFalse(app.is_rebasing())
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_rebase_conflict_can_be_resolved_and_continued(self):
        self.git("checkout", "-q", "-b", "topic")
        self.write_file("tracked.txt", "topic version\n")
        self.git("commit", "-a", "-q", "-m", "topic version")
        self.git("checkout", "-q", "main")
        self.write_file("tracked.txt", "main version\n")
        self.git("commit", "-a", "-q", "-m", "main version")
        target = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", "topic")

        self.assertTrue(app.api_rebase({"hash": target})["conflict"])
        app.api_resolve({"side": "theirs", "paths": ["tracked.txt"]})  # リベース中の theirs は、手元のコミット側
        done = app.api_continue({})

        self.assertTrue(done["ok"])
        self.assertFalse(app.is_rebasing())
        self.assertEqual(self.read_file("tracked.txt"), "topic version\n")
        self.assertEqual(self.git("log", "-1", "--format=%s").strip(), "topic version")
        self.assertEqual(self.git("rev-parse", "HEAD~1").strip(), target)

    def test_cherry_pick_applies_commit_to_current_branch(self):
        self.git("checkout", "-q", "-b", "source")
        self.write_file("picked.txt", "picked content\n")
        self.git("add", "picked.txt")
        self.git("commit", "-q", "-m", "picked change")
        picked = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", "main")

        result = app.api_cherry_pick({"hash": picked})

        self.assertTrue(result["ok"])
        self.assertEqual(self.git("log", "-1", "--format=%s").strip(), "picked change")
        self.assertEqual(self.git("show", "HEAD:picked.txt"), "picked content\n")
        self.assertEqual(self.git("rev-parse", "HEAD^").strip(), self.head)

    def test_cherry_pick_conflict_stops_in_progress_and_can_be_resolved_by_commit(self):
        self.git("checkout", "-q", "-b", "source")
        self.write_file("tracked.txt", "source version\n")
        self.git("commit", "-a", "-q", "-m", "source version")
        picked = self.git("rev-parse", "HEAD").strip()

        self.git("checkout", "-q", "main")
        self.write_file("tracked.txt", "main version\n")
        self.git("commit", "-a", "-q", "-m", "main version")
        main_tip = self.git("rev-parse", "HEAD").strip()

        result = app.api_cherry_pick({"hash": picked})

        self.assertTrue(result["conflict"])  # 自動で中止せず、止める (WIP で解決する)
        self.assertTrue(app.is_cherry_picking())
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), main_tip)
        self.assertEqual([f["path"] for f in app.api_status({})["conflicts"]], ["tracked.txt"])
        app.api_resolve({"side": "theirs", "paths": ["tracked.txt"]})
        app.api_wip_commit({"paths": ["tracked.txt"], "message": "picked"})  # コミットすると、チェリーピックが終わる
        self.assertFalse(app.is_cherry_picking())
        self.assertEqual(self.read_file("tracked.txt"), "source version\n")

    def test_cherry_pick_conflict_can_be_aborted_back_to_the_original_state(self):
        self.git("checkout", "-q", "-b", "source")
        self.write_file("tracked.txt", "source version\n")
        self.git("commit", "-a", "-q", "-m", "source version")
        picked = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", "main")
        self.write_file("tracked.txt", "main version\n")
        self.git("commit", "-a", "-q", "-m", "main version")
        main_tip = self.git("rev-parse", "HEAD").strip()

        self.assertTrue(app.api_cherry_pick({"hash": picked})["conflict"])
        app.api_abort({})

        self.assertEqual(self.git("rev-parse", "HEAD").strip(), main_tip)
        self.assertEqual(self.read_file("tracked.txt"), "main version\n")
        self.assertFalse(app.is_cherry_picking())
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_cherry_pick_onto_checks_out_b_branch_and_applies_a(self):
        self.git("checkout", "-q", "-b", "source")
        self.write_file("picked.txt", "picked content\n")
        self.git("add", "picked.txt")
        self.git("commit", "-q", "-m", "picked change")
        picked = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", "main")
        self.git("checkout", "-q", "-b", "target")
        self.write_file("target-only.txt", "on target\n")
        self.git("add", "target-only.txt")
        self.git("commit", "-q", "-m", "target only")
        target = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", "main")

        result = app.api_cherry_pick_onto({"from": picked, "to": target})

        self.assertTrue(result["ok"])
        self.assertEqual(app.api_head()["branch"], "target")
        self.assertEqual(self.git("log", "-1", "--format=%s").strip(), "picked change")
        self.assertEqual(self.git("show", "HEAD:picked.txt"), "picked content\n")
        self.assertEqual(self.git("rev-parse", "HEAD^").strip(), target)

    def test_cherry_pick_onto_requires_local_branch_at_b(self):
        self.git("checkout", "-q", "-b", "source")
        self.write_file("picked.txt", "picked content\n")
        self.git("add", "picked.txt")
        self.git("commit", "-q", "-m", "picked change")
        picked = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", "main")
        orphan = self.git("commit-tree", "HEAD^{tree}", "-m", "orphan").strip()

        with self.assertRaises(app.UserError) as cm:
            app.api_cherry_pick_onto({"from": picked, "to": orphan})
        self.assertEqual(cm.exception.key, "cherry_onto_no_branch")

    def diverge_source_and_target(self, same_file=False):
        """main から source と target を分け、それぞれの先端を返す。最後は main に戻る。"""
        self.git("checkout", "-q", "-b", "source")
        self.write_file("tracked.txt" if same_file else "source.txt", "source side\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "source change")
        source = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", "main")
        self.git("checkout", "-q", "-b", "target")
        self.write_file("tracked.txt" if same_file else "target.txt", "target side\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "target change")
        target = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", "main")
        return source, target

    def test_merge_into_checks_out_b_branch_and_merges_a(self):
        source, target = self.diverge_source_and_target()
        main_tip = self.git("rev-parse", "main").strip()

        result = app.api_merge_into({"from": source, "to": target})

        self.assertTrue(result["ok"])
        self.assertFalse(result.get("conflict"))
        self.assertEqual(app.api_head()["branch"], "target")
        self.assertEqual(self.git("rev-parse", "HEAD^1").strip(), target)
        self.assertEqual(self.git("rev-parse", "HEAD^2").strip(), source)
        self.assertEqual(self.git("rev-parse", "main").strip(), main_tip)  # 元のブランチは動かない
        self.assertEqual(self.git("show", "HEAD:source.txt"), "source side\n")

    def test_merge_into_reports_uptodate_when_a_is_already_in_b(self):
        source, target = self.diverge_source_and_target()
        app.api_merge_into({"from": source, "to": target})
        merged = self.git("rev-parse", "HEAD").strip()

        result = app.api_merge_into({"from": source, "to": merged})

        self.assertTrue(result["ok"])
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), merged)  # 何も増えない

    def test_merge_into_conflict_stops_on_b_branch(self):
        source, target = self.diverge_source_and_target(same_file=True)

        result = app.api_merge_into({"from": source, "to": target})

        self.assertTrue(result["ok"])
        self.assertTrue(result["conflict"])
        self.assertEqual(app.api_head()["branch"], "target")  # 競合は B のブランチで解決する
        self.assertTrue(app.is_merging())

    def test_merge_into_requires_local_branch_at_b(self):
        source, _ = self.diverge_source_and_target()
        orphan = self.git("commit-tree", "HEAD^{tree}", "-m", "orphan").strip()

        with self.assertRaises(app.UserError) as cm:
            app.api_merge_into({"from": source, "to": orphan})
        self.assertEqual(cm.exception.key, "merge_into_no_branch")

    def test_merge_into_can_be_undone(self):
        source, target = self.diverge_source_and_target()

        app.api_merge_into({"from": source, "to": target})
        self.assertTrue(app.ROUTES[("POST", "/api/undo")]({})["ok"])

        self.assertEqual(self.git("rev-parse", "target").strip(), target)

    def test_rebase_onto_checks_out_a_branch_and_rebases_onto_b(self):
        self.git("checkout", "-q", "-b", "topic")
        self.write_file("topic.txt", "topic change\n")
        self.git("add", "topic.txt")
        self.git("commit", "-q", "-m", "topic change")
        topic_tip = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", "main")
        self.write_file("target.txt", "target change\n")
        self.git("add", "target.txt")
        self.git("commit", "-q", "-m", "target change")
        target = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", "main")

        result = app.api_rebase_onto({"from": topic_tip, "to": target})

        self.assertTrue(result["ok"])
        self.assertEqual(app.api_head()["branch"], "topic")
        self.assertNotEqual(self.git("rev-parse", "HEAD").strip(), topic_tip)
        self.assertEqual(self.git("rev-parse", "HEAD^").strip(), target)
        self.assertEqual(self.git("show", "HEAD:topic.txt"), "topic change\n")
        self.assertEqual(self.git("show", "HEAD:target.txt"), "target change\n")


    def test_merge_no_ff_creates_two_parent_commit(self):
        self.git("checkout", "-q", "-b", "feature")
        self.write_file("feature.txt", "feature change\n")
        self.git("add", "feature.txt")
        self.git("commit", "-q", "-m", "feature change")
        feature_tip = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", "main")
        main_tip = self.git("rev-parse", "HEAD").strip()

        result = app.api_merge({"hash": feature_tip, "no_ff": True})

        self.assertTrue(result["ok"])
        parents = self.git("rev-list", "--parents", "-n", "1", "HEAD").split()
        self.assertEqual(parents[1:], [main_tip, feature_tip])
        self.assertEqual(self.git("show", "HEAD:feature.txt"), "feature change\n")

    def test_merge_conflict_is_reported_and_can_be_aborted(self):
        self.git("checkout", "-q", "-b", "feature")
        self.write_file("tracked.txt", "feature version\n")
        self.git("commit", "-a", "-q", "-m", "feature version")
        feature_tip = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", "main")
        self.write_file("tracked.txt", "main version\n")
        self.git("commit", "-a", "-q", "-m", "main version")
        main_tip = self.git("rev-parse", "HEAD").strip()

        result = app.api_merge({"hash": feature_tip})

        self.assertTrue(result["conflict"])
        self.assertTrue(app.is_merging())
        self.assertTrue(app.api_status({})["conflicts"])
        abort_result = app.api_abort({})
        self.assertTrue(abort_result["ok"])
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), main_tip)
        self.assertEqual(self.read_file("tracked.txt"), "main version\n")
        self.assertFalse(app.is_merging())
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_checkout_reports_modified_file_that_blocks_branch_switch(self):
        self.git("checkout", "-q", "-b", "other")
        self.write_file("tracked.txt", "branch version\n")
        self.git("commit", "-a", "-q", "-m", "branch version")
        self.git("checkout", "-q", "main")
        self.write_file("tracked.txt", "local change\n")

        result = app.api_checkout({"branch": "other"})

        self.assertTrue(result["blocked"])
        self.assertEqual(result["modified"], ["tracked.txt"])
        self.assertEqual(result["untracked"], [])
        self.assertEqual(app.api_head()["branch"], "main")
        self.assertEqual(self.read_file("tracked.txt"), "local change\n")

    def test_rebase_range_moves_commits_after_base_onto_target(self):
        base = self.head
        self.git("checkout", "-q", "-b", "topic")
        self.write_file("topic.txt", "topic change\n")
        self.git("add", "topic.txt")
        self.git("commit", "-q", "-m", "topic change")
        topic_tip = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", "main")
        self.write_file("target.txt", "target change\n")
        self.git("add", "target.txt")
        self.git("commit", "-q", "-m", "target change")
        target = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", "topic")

        result = app.api_rebase_range({"from": base, "to": target})

        self.assertTrue(result["ok"])
        self.assertNotEqual(self.git("rev-parse", "HEAD").strip(), topic_tip)
        self.assertEqual(self.git("rev-parse", "HEAD^").strip(), target)
        self.assertEqual(self.git("show", "HEAD:topic.txt"), "topic change\n")
        self.assertEqual(self.git("show", "HEAD:target.txt"), "target change\n")

    def commit_file(self, name, content, message):
        self.write_file(name, content)
        self.git("add", name)
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD").strip()

    def test_rebase_range_moves_tags_of_rebased_commits(self):
        base = self.head
        self.git("checkout", "-q", "-b", "topic")
        first = self.commit_file("t1.txt", "one\n", "topic one")
        second = self.commit_file("t2.txt", "two\n", "topic two")
        self.git("tag", "light", first)
        self.git("tag", "-a", "annotated", "-m", "release note", second)
        self.git("tag", "on-base", base)  # 土台 (A) のタグは動かさない
        self.git("checkout", "-q", "main")
        target = self.commit_file("target.txt", "target\n", "target change")
        self.git("checkout", "-q", "topic")
        tagger = self.git("for-each-ref", "--format=%(taggername) %(taggerdate:raw)", "refs/tags/annotated").strip()

        result = app.api_rebase_range({"from": base, "to": target})

        self.assertTrue(result["ok"])
        new_first, new_second = self.git("rev-parse", "HEAD~1").strip(), self.git("rev-parse", "HEAD").strip()
        self.assertNotEqual(new_first, first)
        self.assertEqual(self.git("rev-parse", "light^{commit}").strip(), new_first)
        self.assertEqual(self.git("rev-parse", "annotated^{commit}").strip(), new_second)
        self.assertEqual(self.git("cat-file", "-t", "annotated").strip(), "tag")  # 注釈付きのまま
        self.assertIn("release note", self.git("tag", "-n", "annotated"))
        self.assertEqual(self.git("for-each-ref", "--format=%(taggername) %(taggerdate:raw)", "refs/tags/annotated").strip(), tagger)
        self.assertEqual(self.git("rev-parse", "on-base^{commit}").strip(), base)
        self.assertIn(tr("rebase_tags_moved", n=2), result["message"])

    def test_rebase_range_moves_tags_on_commits_without_branches(self):
        base = self.head
        self.git("checkout", "-q", "-b", "topic")
        self.commit_file("topic.txt", "topic\n", "topic change")
        self.git("checkout", "-q", "-b", "tag-only", base)
        first = self.commit_file("t1.txt", "one\n", "tag-only one")
        tip = self.commit_file("t2.txt", "two\n", "tag-only two")
        self.git("tag", "tag-only-mid", first)
        self.git("tag", "-a", "tag-only-tip", "-m", "tag-only release", tip)
        self.git("tag", "range-base-tag", base)
        self.git("checkout", "-q", "main")
        target = self.commit_file("target.txt", "target\n", "target change")
        self.git("checkout", "-q", "topic")
        self.git("branch", "-D", "tag-only")

        result = app.api_rebase_range({"from": base, "to": target})

        new_first = self.git("rev-parse", "tag-only-mid^{commit}").strip()
        new_tip = self.git("rev-parse", "tag-only-tip^{commit}").strip()
        self.assertTrue(result["ok"])
        self.assertNotEqual(new_first, first)
        self.assertNotEqual(new_tip, tip)
        self.assertEqual(self.git("rev-parse", f"{new_first}^").strip(), target)
        self.assertEqual(self.git("rev-parse", f"{new_tip}^").strip(), new_first)
        self.assertEqual(self.git("rev-parse", "HEAD^").strip(), target)
        self.assertEqual(self.git("rev-parse", "range-base-tag^{commit}").strip(), base)
        self.assertEqual(self.git("cat-file", "-t", "tag-only-tip").strip(), "tag")
        self.assertIn(tr("rebase_tags_moved", n=2), result["message"])

    def test_rebase_range_moves_tag_only_history_when_head_range_is_empty(self):
        base = self.head
        self.git("checkout", "-q", "-b", "tag-only")
        tip = self.commit_file("tag-only.txt", "tag-only\n", "tag-only change")
        self.git("tag", "tag-only-tip", tip)
        self.git("checkout", "-q", "main")
        target = self.commit_file("target.txt", "target\n", "target change")
        self.git("checkout", "-q", "-b", "topic", base)
        self.git("branch", "-D", "tag-only")

        result = app.api_rebase_range({"from": base, "to": target})

        new_tip = self.git("rev-parse", "tag-only-tip^{commit}").strip()
        self.assertTrue(result["ok"])
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), target)
        self.assertEqual(self.git("rev-parse", f"{new_tip}^").strip(), target)
        self.assertIn(tr("rebase_tags_moved", n=1), result["message"])

    def test_rebase_range_leaves_tags_alone_when_nothing_to_move(self):
        base = self.head
        self.git("checkout", "-q", "-b", "topic")
        self.commit_file("t1.txt", "one\n", "topic one")
        self.git("checkout", "-q", "main")
        target = self.commit_file("target.txt", "target\n", "target change")
        self.git("tag", "elsewhere", target)
        self.git("checkout", "-q", "topic")

        result = app.api_rebase_range({"from": base, "to": target})

        self.assertEqual(self.git("rev-parse", "elsewhere^{commit}").strip(), target)
        self.assertNotIn(tr("rebase_tags_moved", n=0), result["message"])

    def test_rebase_descendants_moves_tags_of_rebased_commits(self):
        base = self.head
        self.git("checkout", "-q", "-b", "topic")
        first = self.commit_file("t1.txt", "one\n", "topic one")
        second = self.commit_file("t2.txt", "two\n", "topic two")
        self.git("tag", "mid", first)
        self.git("tag", "-a", "tip", "-m", "tip note", second)
        self.git("tag", "on-base", base)
        self.git("checkout", "-q", "main")
        target = self.commit_file("target.txt", "target\n", "target change")
        self.git("checkout", "-q", "topic")

        result = app.api_rebase_descendants({"from": base, "to": target})

        self.assertTrue(result["ok"])
        self.assertEqual(self.git("rev-parse", "mid^{commit}").strip(), self.git("rev-parse", "topic~1").strip())
        self.assertEqual(self.git("rev-parse", "tip^{commit}").strip(), self.git("rev-parse", "topic").strip())
        self.assertEqual(self.git("cat-file", "-t", "tip").strip(), "tag")
        self.assertEqual(self.git("rev-parse", "on-base^{commit}").strip(), base)
        self.assertNotEqual(self.git("rev-parse", "mid^{commit}").strip(), first)
        self.assertIn(tr("rebase_tags_moved", n=2), result["message"])

    def test_rebase_descendants_moves_tags_on_commits_without_branches(self):
        base = self.head
        self.git("checkout", "-q", "-b", "tag-only")
        first = self.commit_file("t1.txt", "one\n", "tag-only one")
        tip = self.commit_file("t2.txt", "two\n", "tag-only two")
        self.git("tag", "tag-only-mid", first)
        self.git("tag", "-a", "tag-only-tip", "-m", "tag-only release", tip)
        self.git("checkout", "-q", "main")
        target = self.commit_file("target.txt", "target\n", "target change")
        self.git("branch", "-D", "tag-only")

        result = app.api_rebase_descendants({"from": base, "to": target})

        new_first = self.git("rev-parse", "tag-only-mid^{commit}").strip()
        new_tip = self.git("rev-parse", "tag-only-tip^{commit}").strip()
        self.assertTrue(result["ok"])
        self.assertNotEqual(new_first, first)
        self.assertNotEqual(new_tip, tip)
        self.assertEqual(self.git("rev-parse", f"{new_first}^").strip(), target)
        self.assertEqual(self.git("rev-parse", f"{new_tip}^").strip(), new_first)
        self.assertEqual(self.git("rev-parse", "main").strip(), target)
        self.assertEqual(self.git("cat-file", "-t", "tag-only-tip").strip(), "tag")
        self.assertIn(tr("rebase_tags_moved", n=2), result["message"])

    def test_rebase_equivalent_moves_tags_of_replayed_commits(self):
        # A (topic): base -> E -> P1 -> P2、B (main): base -> E' (E と同じ変更) -> M2
        self.git("checkout", "-q", "-b", "topic")
        self.commit_file("e.txt", "equivalent\n", "E")
        p1 = self.commit_file("p1.txt", "p1\n", "P1")
        p2 = self.commit_file("p2.txt", "p2\n", "P2")
        self.git("tag", "p1tag", p1)
        self.git("checkout", "-q", "main")
        self.write_file("e.txt", "equivalent\n")
        self.git("add", "e.txt")
        self.git("commit", "-q", "--date=2001-01-01T00:00:00", "-m", "E")  # 件名と内容が同じで別のコミット (日時を変えて同一コミットになるのを避ける)
        b = self.commit_file("m2.txt", "m2\n", "M2")
        self.git("checkout", "-q", "topic")

        result = app.api_rebase_equivalent({"from": p2, "to": b})

        self.assertTrue(result["ok"])
        self.assertNotEqual(self.git("rev-parse", "HEAD").strip(), p2)
        self.assertEqual(self.git("rev-parse", "p1tag^{commit}").strip(), self.git("rev-parse", "HEAD~1").strip())
        self.assertEqual(self.git("show", "p1tag:p1.txt"), "p1\n")

    def test_rebase_equivalent_moves_tags_on_commits_without_branches(self):
        self.git("checkout", "-q", "-b", "topic")
        equivalent = self.commit_file("e.txt", "equivalent\n", "E")
        self.commit_file("p1.txt", "p1\n", "P1")
        p2 = self.commit_file("p2.txt", "p2\n", "P2")
        self.git("checkout", "-q", "-b", "tag-only", equivalent)
        first = self.commit_file("t1.txt", "one\n", "tag-only one")
        tip = self.commit_file("t2.txt", "two\n", "tag-only two")
        self.git("tag", "tag-only-mid", first)
        self.git("tag", "-a", "tag-only-tip", "-m", "tag-only release", tip)
        self.git("tag", "equivalent-base-tag", equivalent)
        self.git("checkout", "-q", "main")
        self.write_file("e.txt", "equivalent\n")
        self.git("add", "e.txt")
        self.git("commit", "-q", "--date=2001-01-01T00:00:00", "-m", "E")
        target = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", "topic")
        self.git("branch", "-D", "tag-only")

        result = app.api_rebase_equivalent({"from": p2, "to": target})

        new_first = self.git("rev-parse", "tag-only-mid^{commit}").strip()
        new_tip = self.git("rev-parse", "tag-only-tip^{commit}").strip()
        self.assertTrue(result["ok"])
        self.assertNotEqual(new_first, first)
        self.assertNotEqual(new_tip, tip)
        self.assertEqual(self.git("rev-parse", f"{new_first}^").strip(), target)
        self.assertEqual(self.git("rev-parse", f"{new_tip}^").strip(), new_first)
        self.assertEqual(self.git("cat-file", "-t", "tag-only-tip").strip(), "tag")
        self.assertEqual(self.git("rev-parse", "HEAD~2").strip(), target)
        self.assertEqual(self.git("rev-parse", "equivalent-base-tag^{commit}").strip(), equivalent)
        self.assertIn(tr("rebase_tags_moved", n=2), result["message"])

    def test_status_and_wip_diff_cover_staged_unstaged_and_untracked_files(self):
        self.write_file("tracked.txt", "staged change\n")
        self.git("add", "tracked.txt")
        self.write_file("tracked.txt", "unstaged change\n")
        self.write_file("new.txt", "untracked content\n")

        status = app.api_status({})

        self.assertEqual([item["path"] for item in status["staged"]], ["tracked.txt"])
        self.assertEqual([item["path"] for item in status["unstaged"]], ["tracked.txt"])
        self.assertEqual([item["path"] for item in status["untracked"]], ["new.txt"])
        self.assertEqual(status["head"], self.head)
        self.assertIn(b"staged change", app.wip_diff("staged", "tracked.txt", ["tracked.txt"]))
        self.assertIn(b"unstaged change", app.wip_diff("unstaged", "tracked.txt", ["tracked.txt"]))
        self.assertIn(b"untracked content", app.wip_diff("untracked", "new.txt", ["new.txt"]))

    def test_stash_apply_and_drop_use_stash_commit_hash(self):
        self.write_file("tracked.txt", "stashed content\n")
        self.git("stash", "push", "-q", "-m", "test stash")
        stash_hash = self.git("rev-parse", "refs/stash").strip()

        listed = app.api_stash_list({})
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["commits"][0][0], stash_hash)

        apply_result = app.api_stash({"hash": stash_hash, "op": "apply"})
        self.assertTrue(apply_result["ok"])
        self.assertEqual(self.read_file("tracked.txt"), "stashed content\n")
        self.assertEqual(app.api_stash_list({})["total"], 1)
        self.git("checkout", "--", "tracked.txt")

        drop_result = app.api_stash({"hash": stash_hash, "op": "drop"})
        self.assertTrue(drop_result["ok"])
        self.assertEqual(app.api_stash_list({})["total"], 0)

    def test_revert_creates_commit_that_restores_previous_content(self):
        self.write_file("tracked.txt", "changed version\n")
        self.git("commit", "-a", "-q", "-m", "change tracked file")
        changed = self.git("rev-parse", "HEAD").strip()

        result = app.api_revert({"hash": changed})

        self.assertTrue(result["ok"])
        self.assertEqual(self.read_file("tracked.txt"), "initial\n")
        self.assertEqual(self.git("log", "-1", "--format=%s").strip(), "Revert \"change tracked file\"")
        self.assertEqual(self.git("rev-parse", "HEAD^").strip(), changed)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_revert_conflict_stops_in_progress_and_can_be_aborted(self):
        self.git("checkout", "-q", "-b", "source")
        self.write_file("tracked.txt", "source version\n")
        self.git("commit", "-a", "-q", "-m", "source change")
        changed = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", "main")
        self.write_file("tracked.txt", "main version\n")
        self.git("commit", "-a", "-q", "-m", "main change")
        main_tip = self.git("rev-parse", "HEAD").strip()

        result = app.api_revert({"hash": changed})

        self.assertTrue(result["conflict"])  # 自動で中止せず、止める (WIP で解決する)
        self.assertTrue(app.is_reverting())
        self.assertEqual([f["path"] for f in app.api_status({})["conflicts"]], ["tracked.txt"])
        app.api_abort({})
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), main_tip)
        self.assertEqual(self.read_file("tracked.txt"), "main version\n")
        self.assertFalse(app.is_reverting())
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_head_state_reports_every_operation_in_progress(self):
        self.git("checkout", "-q", "-b", "source")
        self.write_file("tracked.txt", "source version\n")
        self.git("commit", "-a", "-q", "-m", "source version")
        picked = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", "main")
        self.write_file("tracked.txt", "main version\n")
        self.git("commit", "-a", "-q", "-m", "main version")
        self.assertFalse(app.api_head({})["merging"])
        app.api_cherry_pick({"hash": picked})
        self.assertTrue(app.api_head({})["merging"])  # チェリーピックの途中も、他の操作を始められない状態として返す

    def test_interactive_rebase_rewords_selected_commit(self):
        self.write_file("first.txt", "first\n")
        self.git("add", "first.txt")
        self.git("commit", "-q", "-m", "first topic commit")
        first_topic = self.git("rev-parse", "HEAD").strip()
        self.write_file("second.txt", "second\n")
        self.git("add", "second.txt")
        self.git("commit", "-q", "-m", "second topic commit")

        todo = app.api_rebase_todo({"hash": [self.head]})
        self.assertEqual([item["hash"] for item in todo["commits"]], [
            first_topic,
            self.git("rev-parse", "HEAD").strip(),
        ])
        items = [
            {"hash": todo["commits"][0]["hash"], "action": "reword", "message": "rewritten first"},
            {"hash": todo["commits"][1]["hash"], "action": "pick"},
        ]

        result = app.api_rebase_i({"hash": self.head, "todo": items})

        self.assertTrue(result["ok"])
        self.assertEqual(self.git("log", "-2", "--format=%s"), "second topic commit\nrewritten first\n")
        self.assertEqual(self.git("show", "HEAD:first.txt"), "first\n")
        self.assertEqual(self.git("show", "HEAD:second.txt"), "second\n")
        self.assertEqual(self.git("rev-parse", "HEAD~2").strip(), self.head)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_interactive_rebase_edit_stops_and_offers_amend_then_continues(self):
        self.write_file("first.txt", "first\n")
        self.git("add", "first.txt")
        self.git("commit", "-q", "-m", "first topic commit")
        self.write_file("second.txt", "second\n")
        self.git("add", "second.txt")
        self.git("commit", "-q", "-m", "second topic commit")
        todo = app.api_rebase_todo({"hash": [self.head]})
        items = [{"hash": todo["commits"][0]["hash"], "action": "edit"},
                 {"hash": todo["commits"][1]["hash"], "action": "pick"}]

        result = app.api_rebase_i({"hash": self.head, "todo": items})

        self.assertTrue(result["ok"])
        self.assertTrue(result["stopped"])  # edit のコミットで止まった (競合ではない)
        self.assertNotIn("conflict", result)
        status = app.api_status({"amend": ["1"]})
        self.assertTrue(status["rebasing"])
        self.assertEqual(status["conflicts"], [])
        self.assertIn("amend_files", status)  # 競合していないリベース中は、amend できる
        self.write_file("first.txt", "first, fixed\n")
        app.api_wip_commit({"paths": ["first.txt"], "message": "first topic commit (fixed)", "amend": True})

        done = app.api_continue({})

        self.assertTrue(done["ok"])
        self.assertFalse(app.is_rebasing())
        self.assertEqual(self.git("log", "-2", "--format=%s"), "second topic commit\nfirst topic commit (fixed)\n")
        self.assertEqual(self.git("show", "HEAD~1:first.txt"), "first, fixed\n")

    def test_interactive_rebase_does_not_run_sys_executable(self):
        # PyInstaller の exe では sys.executable がアプリ自身。todo の差し替えにそれを使うと動かない
        self.write_file("first.txt", "first\n")
        self.git("add", "first.txt")
        self.git("commit", "-q", "-m", "first topic commit")
        self.write_file("second.txt", "second\n")
        self.git("add", "second.txt")
        self.git("commit", "-q", "-m", "second topic commit")
        todo = app.api_rebase_todo({"hash": [self.head]})
        items = [{"hash": todo["commits"][0]["hash"], "action": "reword", "message": "rewritten first"},
                 {"hash": todo["commits"][1]["hash"], "action": "pick"}]

        with mock.patch.object(sys, "executable", "/nonexistent/app.exe"):
            result = app.api_rebase_i({"hash": self.head, "todo": items})

        self.assertTrue(result["ok"])
        self.assertEqual(self.git("log", "-2", "--format=%s"), "second topic commit\nrewritten first\n")

    def make_branch_changing_tracked_file(self, name="other", content="other version\n"):
        """main を動かさずに、tracked.txt を変えたブランチを作る (main へのマージは fast-forward になる)。"""
        self.git("checkout", "-q", "-b", name)
        self.write_file("tracked.txt", content)
        self.git("commit", "-a", "-q", "-m", "other version")
        tip = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", "main")
        return tip

    def test_merge_reports_blocking_file_and_resolves_with_stash_or_discard(self):
        tip = self.make_branch_changing_tracked_file()
        self.write_file("tracked.txt", "local change\n")

        blocked = app.api_merge({"hash": tip})

        self.assertTrue(blocked["blocked"])
        self.assertEqual(blocked["modified"], ["tracked.txt"])
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.head)
        self.assertEqual(self.read_file("tracked.txt"), "local change\n")

        stashed = app.api_merge({"hash": tip, "on_conflict": "stash"})

        self.assertTrue(stashed["ok"])
        self.assertIn("stash@{0}", stashed["message"])
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), tip)
        self.assertEqual(self.read_file("tracked.txt"), "other version\n")
        self.assertEqual(app.api_stash_list({})["total"], 1)

    def test_merge_discard_drops_only_blocking_files(self):
        tip = self.make_branch_changing_tracked_file()
        self.write_file("tracked.txt", "local change\n")
        self.write_file("unrelated.txt", "keep me\n")

        result = app.api_merge({"hash": tip, "on_conflict": "discard"})

        self.assertTrue(result["ok"])
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), tip)
        self.assertEqual(self.read_file("tracked.txt"), "other version\n")
        self.assertEqual(self.read_file("unrelated.txt"), "keep me\n")  # 邪魔していないファイルは触らない
        self.assertEqual(app.api_stash_list({})["total"], 0)

    def test_merge_reports_blocking_untracked_file(self):
        self.git("checkout", "-q", "-b", "adds-file")
        self.write_file("new.txt", "from branch\n")
        self.git("add", "new.txt")
        self.git("commit", "-q", "-m", "add new.txt")
        tip = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", "main")
        self.write_file("new.txt", "untracked local\n")

        blocked = app.api_merge({"hash": tip})
        self.assertTrue(blocked["blocked"])
        self.assertEqual(blocked["untracked"], ["new.txt"])

        result = app.api_merge({"hash": tip, "on_conflict": "discard"})
        self.assertTrue(result["ok"])
        self.assertEqual(self.read_file("new.txt"), "from branch\n")

    def test_merge_rejects_unknown_on_conflict(self):
        tip = self.make_branch_changing_tracked_file()
        with self.assertRaises(ValueError):
            app.api_merge({"hash": tip, "on_conflict": "bogus"})

    def test_pull_reports_blocking_file_and_resolves_with_stash_or_discard(self):
        origin = tempfile.TemporaryDirectory()
        self.addCleanup(origin.cleanup)
        subprocess.check_call(["git", "clone", "-q", self.repo, os.path.join(origin.name, "up")])
        up = os.path.join(origin.name, "up")
        for key, value in (("user.name", "Test User"), ("user.email", "test@example.com")):
            subprocess.check_call(["git", "-C", up, "config", key, value])
        with open(os.path.join(up, "tracked.txt"), "w", encoding="utf-8") as f:
            f.write("upstream version\n")
        subprocess.check_call(["git", "-C", up, "commit", "-a", "-q", "-m", "upstream change"])
        up_tip = subprocess.check_output(["git", "-C", up, "rev-parse", "HEAD"], text=True).strip()
        self.git("remote", "add", "origin", up)
        self.git("fetch", "-q", "origin")
        self.git("branch", "-u", "origin/main")

        for mode in ("ff-only", "merge", "rebase"):
            self.git("reset", "-q", "--hard", self.head)
            self.write_file("tracked.txt", "local change\n")

            blocked = app.api_pull({"mode": mode})
            self.assertTrue(blocked.get("blocked"), mode)
            self.assertEqual(blocked["modified"], ["tracked.txt"], mode)
            self.assertEqual(self.read_file("tracked.txt"), "local change\n")

            result = app.api_pull({"mode": mode, "on_conflict": "stash"})
            self.assertTrue(result["ok"], mode)
            self.assertEqual(self.git("rev-parse", "HEAD").strip(), up_tip, mode)
            self.assertEqual(self.read_file("tracked.txt"), "upstream version\n", mode)
            self.git("stash", "drop", "-q")

            self.git("reset", "-q", "--hard", self.head)
            self.write_file("tracked.txt", "local change\n")
            result = app.api_pull({"mode": mode, "on_conflict": "discard"})
            self.assertTrue(result["ok"], mode)
            self.assertEqual(self.git("rev-parse", "HEAD").strip(), up_tip, mode)
            self.assertEqual(self.read_file("tracked.txt"), "upstream version\n", mode)
            self.assertEqual(app.api_stash_list({})["total"], 0)

    def test_push_sends_tags_only_when_requested(self):
        bare = tempfile.TemporaryDirectory()
        self.addCleanup(bare.cleanup)
        remote = os.path.join(bare.name, "remote.git")
        subprocess.check_call(["git", "init", "-q", "--bare", remote])
        self.git("remote", "add", "origin", remote)
        self.git("tag", "v1")

        def remote_tags():
            return subprocess.check_output(["git", f"--git-dir={remote}", "tag"], text=True).split()

        result = app.api_push({"branch": "main", "remote": "origin"})
        self.assertTrue(result["ok"])
        self.assertEqual(remote_tags(), [])  # 既定ではタグは送らない

        result = app.api_push({"branch": "main", "remote": "origin", "push_tags": True})
        self.assertTrue(result["ok"])
        self.assertEqual(remote_tags(), ["v1"])
        self.assertEqual(result["message"], app.tr("pushed_with_tags", branch="main", where=""))

    def test_stash_push_stashes_everything_including_untracked_by_default(self):
        self.write_file("tracked.txt", "edited\n")
        self.write_file("new.txt", "untracked\n")

        result = app.api_stash_push({"message": "wip save"})

        self.assertTrue(result["ok"])
        self.assertEqual(self.git("status", "--porcelain"), "")
        listed = app.api_stash_list({})
        self.assertEqual(listed["total"], 1)
        self.assertIn("wip save", listed["commits"][0][4])
        self.assertEqual(self.git("show", "--format=", "--name-only", "stash@{0}^3").strip(), "new.txt")

    def test_stash_push_can_leave_untracked_files_and_unselected_files(self):
        self.write_file("tracked.txt", "edited\n")
        self.write_file("other.txt", "other\n")
        self.git("add", "other.txt")
        self.git("commit", "-q", "-m", "add other")
        self.write_file("other.txt", "other edited\n")
        self.write_file("new.txt", "untracked\n")

        app.api_stash_push({"untracked": False, "paths": ["tracked.txt"]})

        self.assertEqual(self.read_file("tracked.txt"), "initial\n")
        self.assertEqual(self.read_file("other.txt"), "other edited\n")  # チェックしていないファイルは残る
        self.assertEqual(self.read_file("new.txt"), "untracked\n")
        self.assertEqual(app.api_stash_list({})["total"], 1)

    def test_stash_push_rejects_nothing_to_stash_and_unknown_paths(self):
        with self.assertRaises(ValueError) as nothing:
            app.api_stash_push({})
        self.assertEqual(str(nothing.exception), app.tr("stash_nothing"))
        self.write_file("tracked.txt", "edited\n")
        with self.assertRaises(ValueError) as unknown:
            app.api_stash_push({"paths": ["../outside.txt"]})
        self.assertIn("outside.txt", str(unknown.exception))
        self.assertEqual(app.api_stash_list({})["total"], 0)

    def test_stash_push_is_refused_during_merge(self):
        tip = self.make_branch_changing_tracked_file(content="their version\n")
        self.write_file("tracked.txt", "main version\n")
        self.git("commit", "-a", "-q", "-m", "main version")
        self.assertTrue(app.api_merge({"hash": tip})["conflict"])
        with self.assertRaises(ValueError) as refused:
            app.api_stash_push({})
        self.assertEqual(str(refused.exception), app.tr("stash_push_blocked"))

    def test_stash_apply_reports_blocking_file_and_force_overwrites_it(self):
        self.write_file("tracked.txt", "stashed content\n")
        self.git("stash", "push", "-q", "-m", "test stash")
        stash_hash = self.git("rev-parse", "refs/stash").strip()
        self.write_file("tracked.txt", "local change\n")

        blocked = app.api_stash({"hash": stash_hash, "op": "apply"})

        self.assertTrue(blocked["blocked"])
        self.assertEqual(blocked["modified"], ["tracked.txt"])
        self.assertEqual(self.read_file("tracked.txt"), "local change\n")

        result = app.api_stash({"hash": stash_hash, "op": "pop", "on_conflict": "discard"})

        self.assertTrue(result["ok"])
        self.assertEqual(self.read_file("tracked.txt"), "stashed content\n")
        self.assertEqual(app.api_stash_list({})["total"], 0)  # pop なので stash は消える

    def test_stash_apply_force_overwrites_blocking_untracked_file(self):
        self.write_file("new.txt", "from stash\n")
        self.git("stash", "push", "-q", "-u", "-m", "with untracked")
        stash_hash = self.git("rev-parse", "refs/stash").strip()
        self.write_file("new.txt", "local untracked\n")

        blocked = app.api_stash({"hash": stash_hash, "op": "apply"})

        self.assertTrue(blocked["blocked"])
        self.assertEqual(blocked["untracked"], ["new.txt"])
        self.assertEqual(self.read_file("new.txt"), "local untracked\n")

        result = app.api_stash({"hash": stash_hash, "op": "apply", "on_conflict": "discard"})

        self.assertTrue(result["ok"])
        self.assertEqual(self.read_file("new.txt"), "from stash\n")

    def test_stash_apply_rejects_stash_mode(self):
        self.write_file("tracked.txt", "stashed content\n")
        self.git("stash", "push", "-q")
        stash_hash = self.git("rev-parse", "refs/stash").strip()
        with self.assertRaises(ValueError):
            app.api_stash({"hash": stash_hash, "op": "apply", "on_conflict": "stash"})

    def make_merged_and_deleted_branch(self):
        """initial - B - C(main) と B - F(feature) を merge し、feature を削除する。(分岐元 B、マージ M)"""
        self.write_file("b.txt", "b\n")
        self.git("add", "b.txt")
        self.git("commit", "-q", "-m", "B")
        b = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", "-b", "feature")
        self.write_file("f.txt", "f\n")
        self.git("add", "f.txt")
        self.git("commit", "-q", "-m", "F")
        self.git("checkout", "-q", "main")
        self.write_file("c.txt", "c\n")
        self.git("add", "c.txt")
        self.git("commit", "-q", "-m", "C")
        self.git("merge", "-q", "--no-ff", "-m", "M", "feature")
        self.git("branch", "-q", "-d", "feature")
        return b, self.git("rev-parse", "HEAD").strip()

    @unittest.skipUnless(shutil.which("dot"), "Graphviz dot is not installed")
    def test_build_graph_draws_adjacent_commits_dashed_and_omitted_solid(self):
        self.git("branch", "x")
        self.write_file("b.txt", "b\n")
        self.git("add", "b.txt")
        self.git("commit", "-q", "-m", "B")
        b = self.git("rev-parse", "HEAD").strip()

        dot, nodes, edges = app.build_graph(self.graph_opts())
        self.assertIn(f'"{self.head}" -> "{b}" [style=dashed];', dot)  # 間にコミットがない

        self.write_file("c.txt", "c\n")
        self.git("add", "c.txt")
        self.git("commit", "-q", "-m", "C")
        c = self.git("rev-parse", "HEAD").strip()
        dot, nodes, edges = app.build_graph(self.graph_opts())
        self.assertIn(f'"{self.head}" -> "{c}";', dot)  # 間に B が省略されるので実線

    def graph_opts(self, **extra):
        return SimpleNamespace(revs=[], no_remotes=False, no_tags=False, include_tips=False, rankdir="BT",
                               font="Helvetica", no_count=False, full_layout=False, **extra)

    @unittest.skipUnless(shutil.which("dot"), "Graphviz dot is not installed")
    def test_build_graph_hides_merge_of_deleted_branch_by_default(self):
        b, m = self.make_merged_and_deleted_branch()

        dot, nodes, edges = app.build_graph(self.graph_opts())

        self.assertEqual(set(nodes), {self.head, m})
        self.assertEqual(set(edges), {f"{self.head}->{m}"})
        self.assertEqual(dot.count(f'"{self.head}" -> "{m}"'), 1)

    @unittest.skipUnless(shutil.which("dot"), "Graphviz dot is not installed")
    def test_build_graph_show_merges_adds_merge_commit_and_fork_point_with_two_lines(self):
        b, m = self.make_merged_and_deleted_branch()

        dot, nodes, edges = app.build_graph(self.graph_opts(show_merges=True))

        self.assertEqual(set(nodes), {self.head, b, m})
        self.assertEqual({k for k in edges if "->" in k}, {f"{self.head}->{b}", f"{b}->{m}"})
        lines = [line for line in dot.splitlines() if line.startswith(f'  "{b}" -> "{m}"')]
        self.assertEqual(len(lines), 2)  # 第1親 (C 経由) と第2親 (F 経由) の 2 本
        # 間に C / F が 1 つずつ省略されているので実線 (個数のラベルは付けない)。省略がなければ破線
        self.assertTrue(all("label" not in line and "style" not in line for line in lines))
        adjacent = [line for line in dot.splitlines() if line.startswith(f'  "{self.head}" -> "{b}"')]
        self.assertEqual(len(adjacent), 1)
        self.assertIn("style=dashed", adjacent[0])
        self.assertEqual(sum(MERGE_COLOR in line for line in lines), 1)  # マージされてきた側だけ色が変わる
        self.assertEqual(dot.count('label="", width=0.14'), 1)  # 分岐元 B だけが文字なしの点 (M は main の先端なのでそのまま)
        svg = subprocess.check_output(["dot", "-Tsvg"], input=dot.encode("utf-8"))
        self.assertIn(b"<svg", svg)

    @unittest.skipUnless(shutil.which("dot"), "Graphviz dot is not installed")
    def test_graph_payload_merges_param_switches_between_cached_graphs(self):
        b, m = self.make_merged_and_deleted_branch()
        previous = state.OPTS
        state.OPTS = self.graph_opts()
        try:
            plain = app.graph_payload({})
            merged = app.graph_payload({"merges": ["1"]})
            plain_again = app.graph_payload(None)
        finally:
            state.OPTS = previous

        self.assertNotIn(b, plain["nodes"])
        self.assertIn(b, merged["nodes"])
        self.assertEqual(set(plain_again["nodes"]), set(plain["nodes"]))
        self.assertIn("<svg", merged["svg"])

    @unittest.skipUnless(shutil.which("dot"), "Graphviz dot is not installed")
    def test_graph_shows_wip_node_even_when_working_tree_is_clean(self):
        self.assertEqual(self.git("status", "--porcelain").strip(), "")
        previous = (state.OPTS, state.WIP_ENABLED)
        state.OPTS = self.graph_opts()
        state.WIP_ENABLED = True
        try:
            clean = app.graph_payload({})
            self.write_file("tracked.txt", "changed\n")
            dirty = app.graph_payload({})
            state.WIP_ENABLED = False
            disabled = app.graph_payload({})
        finally:
            state.OPTS, state.WIP_ENABLED = previous

        self.assertTrue(clean["nodes"]["WIP"]["wip"])
        self.assertEqual(clean["nodes"]["WIP"]["count"], 0)
        self.assertEqual(dirty["nodes"]["WIP"]["count"], 1)
        self.assertNotIn("WIP", disabled["nodes"])  # WIP が無効 (--no-wip など) のときは出さない

    @unittest.skipUnless(shutil.which("dot"), "Graphviz dot is not installed")
    def test_edge_log_excludes_both_endpoints(self):
        b, m = self.make_merged_and_deleted_branch()
        c, f = self.git("rev-parse", "HEAD^1").strip(), self.git("rev-parse", "HEAD^2").strip()
        previous = state.OPTS
        state.OPTS = self.graph_opts()
        try:
            payload = app.graph_payload({"merges": ["1"]})
        finally:
            state.OPTS = previous

        # マージの 2 本の線には親ごとの id が付き、どちらの側かが分かる
        self.assertEqual(payload["edges"][f"m_{b}_{m}_{c}"]["via"], c)
        self.assertEqual(payload["edges"][f"m_{b}_{m}_{f}"]["via"], f)
        self.assertIn(f'id="m_{b}_{m}_{f}"', payload["svg"])
        # 線の間のコミットだけ (B も M も含まない)
        side = app.api_log({"rev": [f"{b}..{f}"]})
        self.assertEqual([x[0] for x in side["commits"]], [f])
        # A..B^@ は B の親たちから A の祖先を除いたもの (B 自身は含まない)
        between = app.api_log({"rev": [f"{b}..{m}^@"], "graph": ["1"]})
        self.assertEqual({x[0] for x in between["commits"]}, {c, f})
        self.assertEqual(between["total"], 2)
        self.assertEqual(app.api_log({"rev": [f"{b}..{c}^@"]})["commits"], [])  # 間に何もなければ空

    def test_build_graph_show_merges_stops_at_node_cap_newest_first(self):
        b, m = self.make_merged_and_deleted_branch()

        capped = self.graph_opts(show_merges=True, merge_max_nodes=2)  # 通常でも 2 ノード: B を足すと超える
        _, nodes, _ = app.build_graph(capped)
        self.assertEqual(set(nodes), {self.head, m})
        self.assertTrue(capped.merge_truncated)

        roomy = self.graph_opts(show_merges=True, merge_max_nodes=3)
        _, nodes, _ = app.build_graph(roomy)
        self.assertIn(b, nodes)
        self.assertFalse(roomy.merge_truncated)

        unlimited = self.graph_opts(show_merges=True, merge_max_nodes=0)
        _, nodes, _ = app.build_graph(unlimited)
        self.assertIn(b, nodes)

    def test_graph_payload_redraws_as_clusters_when_dot_fails(self):
        b, m = self.make_merged_and_deleted_branch()
        previous = state.OPTS
        state.OPTS = self.graph_opts()
        graph_module._cache.clear()
        calls = []

        def fake_render(dot_text):
            calls.append(dot_text)
            if len(calls) == 1:  # 最初の (そのままの) 描画だけ失敗する
                raise subprocess.CalledProcessError(-11, "dot")
            return "<svg></svg>"

        try:
            with mock.patch.object(graph_module, "render_dot", side_effect=fake_render):
                payload = app.graph_payload({"merges": ["1"]})
        finally:
            state.OPTS = previous
            graph_module._cache.clear()

        self.assertEqual(len(calls), 2)
        self.assertEqual(payload["notice"], tr("graph_notice_clustered"))  # 描くノードを減らせるクラスター表示にした
        self.assertEqual(len(payload["open"]), 1)
        self.assertIn(b, payload["nodes"])  # 残すコミットは減らしていない (全ノード分のノード情報がある)
        self.assertIn("subgraph", calls[1])

    def test_graph_payload_redraws_with_less_when_dot_keeps_failing(self):
        b, m = self.make_merged_and_deleted_branch()
        previous = state.OPTS
        state.OPTS = self.graph_opts()
        graph_module._cache.clear()
        calls = []

        def fake_render(dot_text):
            calls.append(dot_text)
            if len(calls) <= 2:  # 最初と、クラスター表示でも失敗する
                raise subprocess.CalledProcessError(-11, "dot")
            return "<svg></svg>"

        try:
            with mock.patch.object(graph_module, "render_dot", side_effect=fake_render):
                payload = app.graph_payload({"merges": ["1"]})
        finally:
            state.OPTS = previous
            graph_module._cache.clear()

        self.assertEqual(len(calls), 3)
        self.assertEqual(payload["notice"], tr("graph_notice_no_merges"))
        self.assertNotIn(b, payload["nodes"])  # マージ表示なしで描き直した

    def test_build_model_passes_collected_refs_by_stdin_not_on_the_command_line(self):
        names = [f"refs/tags/release-{i:05d}-" + "x" * 40 for i in range(900)]  # 全部並べると Windows の上限 (約 32,000 文字) を超える
        subprocess.run(["git", "-C", self.repo, "update-ref", "--stdin"], check=True, text=True,
                       input="".join(f"update {n} {self.head}\n" for n in names))
        from git_graph import libgit
        from git_graph.query import graph as query_graph
        if libgit.available():
            # pygit2 経路ではコマンドライン長の問題は起きない。多数 ref でもモデルが組めることだけ確認。
            model = app.build_model(self.graph_opts())
            self.assertIn(self.head, model["keep"])
            return
        calls = []
        real_git = query_graph.git

        def spy(*args, **kwargs):
            calls.append((args, kwargs))
            return real_git(*args, **kwargs)

        with mock.patch.object(query_graph, "git", side_effect=spy):
            model = app.build_model(self.graph_opts())

        rev_list = [c for c in calls if c[0][:1] == ("rev-list",)][0]
        self.assertLess(sum(len(a) + 1 for a in rev_list[0]), 1000)  # コマンドラインは短いまま
        self.assertIn("refs/tags/release-00000-" + "x" * 40, rev_list[1]["input"])
        self.assertIn(self.head, model["keep"])

    def test_dot_text_for_cli_matches_what_the_server_draws(self):
        self.make_dated_chain()
        previous = state.OPTS
        state.OPTS = self.graph_opts()
        try:
            plain = app.dot_text_for_cli(state.OPTS)
            clustered = app.dot_text_for_cli(self.graph_opts(cluster_min_nodes=1))
        finally:
            state.OPTS = previous

        self.assertTrue(plain.startswith("digraph G {"))
        self.assertNotIn("subgraph", plain)
        self.assertIn('subgraph "cluster_', clustered)  # サーバーがクラスター表示にするときは、--dot もそのまま出す

    def test_graph_payload_raises_when_even_the_smallest_graph_fails(self):
        self.make_merged_and_deleted_branch()
        previous = state.OPTS
        state.OPTS = self.graph_opts()
        graph_module._cache.clear()
        try:
            with mock.patch.object(graph_module, "render_dot",
                                   side_effect=subprocess.TimeoutExpired("dot", 1)):
                with self.assertRaises(subprocess.TimeoutExpired):
                    app.graph_payload({})
        finally:
            state.OPTS = previous
            graph_module._cache.clear()

    def commit_at(self, name, date, tag=None):
        """date (committer date) を指定して 1 コミット作る。"""
        self.write_file(name, name + "\n")
        self.git("add", name)
        with mock.patch.dict(os.environ, {"GIT_COMMITTER_DATE": date, "GIT_AUTHOR_DATE": date}):
            self.git("commit", "-q", "-m", name)
        if tag:
            self.git("tag", tag)
        return self.git("rev-parse", "HEAD").strip()

    def make_dated_chain(self):
        """initial(今日) - C1(2020, tag v1) - X(2021, タグなし) - C2(2021, tag v2 / main)"""
        c1 = self.commit_at("c1", "2020-05-01T12:00:00", tag="v1")
        x = self.commit_at("x", "2021-06-15T12:00:00")
        c2 = self.commit_at("c2", "2021-07-01T12:00:00", tag="v2")
        return c1, x, c2

    def test_assign_clusters_splits_year_month_day_until_small_enough(self):
        keep = [f"h{i}" for i in range(8)]
        dates = {}
        for h, day in zip(keep[:2], ["2023-02-01", "2023-09-01"]):
            dates[h] = calendar.timegm(time.strptime(day, "%Y-%m-%d")) + 43200
        for h, day in zip(keep[2:], ["2024-03-01", "2024-03-01", "2024-03-02", "2024-06-10", "2024-06-11", "2024-06-11"]):
            dates[h] = calendar.timegm(time.strptime(day, "%Y-%m-%d")) + 43200
        model = {"keep_order": keep, "dates": dates}

        with mock.patch.object(graph_module, "CLUSTER_MAX_NODES", 3):
            clusters, cluster_of = app.assign_clusters(model)

        self.assertEqual(set(clusters), {"c:2023", "c:2024-03", "c:2024-06"})  # 2024 は 6 件なので月に分かれる
        with mock.patch.object(graph_module, "CLUSTER_MAX_NODES", 1):
            clusters, _ = app.assign_clusters(model)
        self.assertIn("c:2024-03-01", clusters)  # 月でも 3 件なので日まで分かれる
        self.assertEqual(sorted(len(c["members"]) for c in clusters.values() if c["id"].startswith("c:2024-03")), [1, 2])
        self.assertEqual(cluster_of["h0"], "c:2023")

    def test_resolve_open_defaults_to_head_and_closes_least_recently_used(self):
        clusters = {c: {"members": list(range(n))} for c, n in {"a": 4, "b": 4, "c": 4}.items()}
        with mock.patch.object(graph_module, "OPEN_NODE_BUDGET", 9):
            self.assertEqual(app.resolve_open(clusters, "c", []), ["c"])  # 指定が無ければ HEAD のクラスター
            self.assertEqual(app.resolve_open(clusters, "c", ["a", "b"]), ["a", "b"])
            self.assertEqual(app.resolve_open(clusters, "c", ["a", "b", "c"]), ["b", "c"])  # 合計 12 > 9: 古い a を閉じる
            self.assertEqual(app.resolve_open(clusters, "c", ["a", "b", "c", "a"]), ["c", "a"])  # a を使い直したので b を閉じる
            self.assertEqual(app.resolve_open(clusters, "c", ["zzz", "b"]), ["b"])  # 知らない id は無視
        with mock.patch.object(graph_module, "OPEN_NODE_BUDGET", 1):
            self.assertEqual(app.resolve_open(clusters, "c", ["a", "b"]), ["b"])  # 1 つは必ず開く

    def test_cluster_for_time_prefers_matching_period_then_nearest(self):
        def day(d):
            return calendar.timegm(time.strptime(d, "%Y-%m-%d")) + 43200
        clusters = {"c:2021": {"start": day("2021-02-01"), "end": day("2021-11-01")},
                    "c:2023-03": {"start": day("2023-03-02"), "end": day("2023-03-20")}}
        self.assertEqual(graph_module.cluster_for_time(clusters, day("2021-06-15")), "c:2021")
        self.assertEqual(graph_module.cluster_for_time(clusters, day("2023-03-25")), "c:2023-03")  # 範囲の外でも同じ月
        self.assertEqual(graph_module.cluster_for_time(clusters, day("2019-01-01")), "c:2021")  # 一番近い

    @unittest.skipUnless(shutil.which("dot"), "Graphviz dot is not installed")
    def test_render_clustered_expands_open_cluster_and_links_collapsed_ones(self):
        c1, x, c2 = self.make_dated_chain()
        model = app.build_model(self.graph_opts())
        clusters, cluster_of = app.assign_clusters(model)
        self.assertEqual({cluster_of[c1], cluster_of[c2]}, {"c:2020", "c:2021"})
        initial = self.head
        open_ids = ["c:2021"]

        dot, nodes, edges = app.render_clustered(model, self.graph_opts(), clusters, cluster_of, open_ids)

        self.assertIn('subgraph "cluster_c:2021"', dot)
        self.assertIn(f'"{c2}" [label=', dot)  # 開いたクラスターの中は、ノードをそのまま描く
        self.assertIn('"c:2020" [shape=box', dot)  # 閉じたクラスターは 1 つの箱
        self.assertIn(">v1<", dot)  # 中のタグ名が分かる
        self.assertNotIn(f'"{c1}" [label=', dot)
        self.assertIn(f'"{cluster_of[initial]}" -> "c:2020"', dot)  # クラスター同士のつながり
        self.assertEqual(dot.count('"c:2020" -> "'), 1)
        self.assertIn(c2, nodes) and self.assertIn(c1, nodes)  # ノード情報は全ノード分 (ログのチップ用)
        self.assertEqual(edges, {})  # 両端を描いた線だけがクリックできる (ここには無い)
        svg = subprocess.check_output(["dot", "-Tsvg"], input=dot.encode("utf-8"))
        self.assertIn(b"cluster_c:2021", svg)

    def test_graph_payload_cluster_mode_opens_head_cluster_then_requested_ones(self):
        c1, x, c2 = self.make_dated_chain()
        previous = state.OPTS
        state.OPTS = self.graph_opts(cluster_min_nodes=1)
        graph_module._cache.clear()
        try:
            with mock.patch.object(graph_module, "render_dot", return_value="<svg></svg>"):
                first = app.graph_payload({})
                two = app.graph_payload({"open": ["c:2020,c:2021"]})
                with mock.patch.object(graph_module, "OPEN_NODE_BUDGET", 1):
                    trimmed = app.graph_payload({"open": ["c:2021,c:2020"]})
                off = app.graph_payload({"merges": ["1"]})
        finally:
            state.OPTS = previous
            graph_module._cache.clear()

        self.assertEqual(first["open"], ["c:2021"])  # 最初は HEAD のクラスター
        self.assertEqual(set(first["clusters"]), {"c:2020", "c:2021", first["clusterOf"][self.head]})
        self.assertEqual(first["clusterOf"][c1], "c:2020")
        self.assertEqual(two["open"], ["c:2020", "c:2021"])
        self.assertEqual(trimmed["open"], ["c:2020"])  # 予算を超えるので、使っていない c:2021 を閉じる
        self.assertIn("clusters", off)

    def test_graph_focus_finds_cluster_of_non_node_commit(self):
        c1, x, c2 = self.make_dated_chain()
        previous = state.OPTS
        state.OPTS = self.graph_opts(cluster_min_nodes=1)
        graph_module._cache.clear()
        try:
            self.assertEqual(app.graph_focus({"hash": [c1]})["cluster"], "c:2020")  # ノードのコミット
            self.assertEqual(app.graph_focus({"hash": [x]})["cluster"], "c:2021")  # ノードでないコミットは両端のクラスターから
            self.assertIsNone(app.graph_focus({"hash": ["zzz"]})["cluster"])
            state.OPTS = self.graph_opts(cluster_min_nodes=0)  # クラスター表示でないとき
            graph_module._cache.clear()
            self.assertIsNone(app.graph_focus({"hash": [c1]})["cluster"])
        finally:
            state.OPTS = previous
            graph_module._cache.clear()

    def test_graph_focus_prefers_endpoint_clusters_over_unrelated_clusters(self):
        # main 側: initial(2026) -> c1(v1, 2020) -> x(2021) -> c2(v2, 2022)
        # unrelated 側: c_unrelated(2021)
        # x の日時は 2021年だが、x は c1(2020) と c2(2022) の間にあるため、
        # 無関係な別ブランチの c:2021 ではなく、両端の c:2020 または c:2022 が選ばれる。
        c1, x, c2 = self.make_dated_chain()
        # c2 の日付を 2022年にする
        self.git("tag", "-d", "v2")
        self.git("commit", "--amend", "-q", "--date=2022-01-01T00:00:00Z", "--no-edit")
        c2 = self.git("rev-parse", "HEAD").strip()
        self.git("tag", "v2", c2)
        # 別ブランチで 2021年のノードを作成
        self.git("checkout", "-q", "-b", "other", self.head)
        self.write_file("other.txt", "other\n")
        self.git("add", "other.txt")
        self.git("commit", "-q", "-m", "other", "--date=2021-06-01T00:00:00Z")
        self.git("tag", "v_other")
        self.git("checkout", "-q", "main")

        previous = state.OPTS
        state.OPTS = self.graph_opts(cluster_min_nodes=1)
        graph_module._cache.clear()
        try:
            focus = app.graph_focus({"hash": [x]})
            self.assertIn(focus["cluster"], ["c:2020", "c:2022"])
            self.assertNotEqual(focus["cluster"], "c:2021")
        finally:
            state.OPTS = previous
            graph_module._cache.clear()

    def test_graph_payload_cluster_mode_falls_back_to_fewer_open_clusters(self):
        self.make_dated_chain()
        previous = state.OPTS
        state.OPTS = self.graph_opts(cluster_min_nodes=1)
        graph_module._cache.clear()
        calls = []

        def fake_render(dot_text):
            calls.append(dot_text)
            if len(calls) == 1:
                raise subprocess.TimeoutExpired("dot", 1)
            return "<svg></svg>"

        try:
            with mock.patch.object(graph_module, "render_dot", side_effect=fake_render):
                payload = app.graph_payload({"open": ["c:2020,c:2021"]})
        finally:
            state.OPTS = previous
            graph_module._cache.clear()

        self.assertEqual(payload["open"], ["c:2021"])  # 開く数を最小 (最近使った 1 つ) にして描き直した
        self.assertEqual(payload["notice"], tr("graph_notice_fewer_open"))

    def test_graph_focus_returns_the_line_that_omits_a_non_node_commit(self):
        c1, x, c2 = self.make_dated_chain()  # initial - c1(v1) - x - c2(v2, main)
        previous = state.OPTS
        state.OPTS = self.graph_opts(cluster_min_nodes=0)
        state.OPTS.no_tags = True  # タグを外すと c1 / x は省略される
        graph_module._cache.clear()
        try:
            result = app.graph_focus({"hash": [x]})
            node = app.graph_focus({"hash": [c2]})
        finally:
            state.OPTS = previous
            graph_module._cache.clear()

        self.assertEqual(result["edge"], f"{self.head}->{c2}")  # 両端のノードの間の線
        self.assertEqual((result["from"], result["to"]), (self.head, c2))
        self.assertIsNone(node["edge"])  # ノードのコミットは線ではなくそのノード
        self.assertEqual((node["from"], node["to"]), (c2, c2))

    def test_graph_focus_distinguishes_the_merge_lines_in_merge_display(self):
        b, m = self.make_merged_and_deleted_branch()
        c, f = self.git("rev-parse", "HEAD^1").strip(), self.git("rev-parse", "HEAD^2").strip()
        previous = state.OPTS
        state.OPTS = self.graph_opts(cluster_min_nodes=0)
        graph_module._cache.clear()
        try:
            main_side = app.graph_focus({"hash": [c], "merges": ["1"]})
            feature_side = app.graph_focus({"hash": [f], "merges": ["1"]})
            plain = app.graph_focus({"hash": [f]})
        finally:
            state.OPTS = previous
            graph_module._cache.clear()

        self.assertEqual(main_side["edge"], f"m_{b}_{m}_{c}")  # マージの第 1 親の側の線
        self.assertEqual(feature_side["edge"], f"m_{b}_{m}_{f}")  # マージされてきた側の線
        self.assertEqual((feature_side["from"], feature_side["to"]), (b, m))
        self.assertEqual(plain["edge"], f"{self.head}->{m}")  # マージ表示でなければ 1 本の線

    def test_merge_bases_returns_best_common_ancestor_only(self):
        parents = {"d": ["b", "c"], "b": ["a"], "c": ["a"], "a": ["r"], "r": []}
        pos = {h: i for i, h in enumerate(["d", "c", "b", "a", "r"])}

        self.assertEqual(app.merge_bases(parents, pos, "b", "c"), ["a"])
        self.assertEqual(app.merge_bases(parents, pos, "b", "d"), ["b"])  # 片方がもう片方の祖先
        self.assertEqual(app.merge_bases(parents, pos, "c", "c"), ["c"])

    @unittest.skipUnless(shutil.which("dot"), "Graphviz dot is not installed")
    def test_build_graph_shows_stashes_as_children_of_their_base_commit(self):
        self.write_file("second.txt", "second\n")
        self.git("add", "second.txt")
        self.git("commit", "-q", "-m", "second")
        self.write_file("tracked.txt", "edited\n")
        self.write_file("new.txt", "untracked\n")
        self.git("stash", "push", "-q", "-u", "-m", "my stash")  # 親に index 用・管理外ファイル用のコミットを持つ
        stash_hash = self.git("rev-parse", "refs/stash").strip()
        second = self.git("rev-parse", "HEAD").strip()
        opts = SimpleNamespace(revs=[], no_remotes=False, no_tags=False, include_tips=True, rankdir="BT",
                               font="Helvetica", no_count=False, full_layout=False)

        dot, nodes, edges = app.build_graph(opts)

        self.assertIn(stash_hash, nodes)
        self.assertEqual(nodes[stash_hash]["refs"], [{"name": "stash@{0}", "kind": "stash"}])
        self.assertIn(f"{second}->{stash_hash}", edges)
        self.assertEqual(set(nodes), {self.head, second, stash_hash})  # stash の index / untracked 用コミットは出さない

        opts.no_stash = True
        _, nodes_without, _ = app.build_graph(opts)
        self.assertNotIn(stash_hash, nodes_without)

    def read_file(self, path):
        with open(os.path.join(self.repo, path), encoding="utf-8") as file:
            return file.read()



class FilesLogMergeGraphTests(unittest.TestCase):
    """ファイル表示のログにも、グラフ画面と同じマージグラフ (log_graph.js) を付ける。"""

    def test_files_page_embeds_the_shared_graph_code(self):
        from git_graph import pages
        page = pages.render_files_page() if hasattr(pages, "render_files_page") else None
        self.assertIsNotNone(page)
        self.assertEqual(page_with_assets(page).count("function logGraph(opts)"), 1)
        self.assertNotIn("/*__LOG_GRAPH__*/", page)
        self.assertIn("svg.log-sel-overlay", page_with_assets(page, ("css",)))  # 選択中の線を重ねる svg の CSS

    def test_graph_screen_uses_the_same_code_with_its_own_host(self):
        from git_graph import i18n
        app_js = page_with_assets(i18n.render_main_page(), ("js",))
        self.assertEqual(app_js.count("function logGraph(opts)"), 1)
        self.assertIn("logGraph({host: listView,", app_js)
        src = (Path(__file__).resolve().parent.parent / "git_graph" / "static" / "common" / "log_graph.js").read_text(encoding="utf-8")
        code = "\n".join(ln for ln in src.split("\n") if not ln.lstrip().startswith("//"))
        self.assertNotIn("listView", code)  # 共通部は、画面ごとの変数 (listView / actionHash) を参照しない
        self.assertNotIn("actionHash", code)

    def test_clicking_the_graph_column_only_selects_the_commit(self):
        from git_graph import pages
        js = page_with_assets(pages.render_files_page(), ("js",))
        select = js.index("window.mbSetTarget(rowHash)")
        guard = js.index('if (ev.target.closest("td.graph")) return;')
        navigate = js.index('location.href = "/files?" + params;', guard)
        self.assertLess(select, guard)  # 対象にはする
        self.assertLess(guard, navigate)  # そのコミットの表示へ移る前に止める
        self.assertLess(guard, js.index('const dirParams = new URLSearchParams({hash: rowHash});'))  # ディレクトリのログの項目でも同じ

    def test_only_the_plain_commit_log_gets_the_graph(self):
        src = (Path(__file__).resolve().parent.parent / "git_graph" / "static" / "files" / "js" / "07_boot.js").read_text(encoding="utf-8")
        self.assertIn("const graphRow = !path && !search", src)  # パスで絞ったログと検索結果には付けない
        self.assertIn("graphRow ? {graph: 1} : {}", src)  # 親を返させる

    def test_repo_search_results_are_restored_by_browser_back(self):
        src = (Path(__file__).resolve().parent.parent / "git_graph" / "static" / "files" / "js" / "07_boot.js").read_text(encoding="utf-8")
        popstate = src[src.index("window.onpopstate ="):src.index("// 更新ボタン", src.index("window.onpopstate ="))]
        search = src[src.index("window.showRepoSearch ="):src.index('document.addEventListener("keydown"', src.index("window.showRepoSearch ="))]

        self.assertIn("ev.state && ev.state.repoSearch", popstate)
        self.assertIn("loadTree(search.pathDefault || \"\", false).then(show)", popstate)
        self.assertIn("history.pushState(state, \"\", location.href)", search)
        self.assertIn("history.replaceState(Object.assign({}, history.state, {repoSearch: updated})", search)
        self.assertIn("else runSearch(null, mode);", search)

    def test_repo_search_keeps_multiple_results_selectable(self):
        src = (Path(__file__).resolve().parent.parent / "git_graph" / "static" / "files" / "js" / "07_boot.js").read_text(encoding="utf-8")
        search = src[src.index("window.showRepoSearch ="):src.index('document.addEventListener("keydown"', src.index("window.showRepoSearch ="))]

        self.assertIn("let repoSearchHistory = (() => {", src)
        self.assertIn("sessionStorage.setItem(REPO_SEARCH_HISTORY_KEY, JSON.stringify(repoSearchHistory))", search)
        self.assertIn("item.hash === hash && item.query === q", search)
        self.assertIn("repoSearchHistory = [result, ...repoSearchHistory.filter", search)
        self.assertIn('data-search-history-id="' + "' + item.id", search)
        self.assertIn("if (cached) renderHits(cached.hits, cached.truncated, cached.mode || mode);", search)
        self.assertIn("else runSearch(null, mode);", search)


if __name__ == "__main__":
    unittest.main()


class ExternalAppsTests(unittest.TestCase):
    """外部エディタ / 外部差分ツール (--desktop) の起動。"""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.repo = self.temp_dir.name
        self.previous = (state.REPO, state.HAS_WORKTREE, state.DESKTOP, state.WRITABLE, state.OPTS, state.CONFIG, state.CONFIG_PATH)
        state.REPO, state.HAS_WORKTREE = self.repo, True
        state.DESKTOP, state.WRITABLE = True, True
        state.OPTS = SimpleNamespace(host="127.0.0.1")
        state.CONFIG, state.CONFIG_PATH = {}, "cfg.json"
        self.git("init", "-q")
        self.git("config", "user.name", "Test User")
        self.git("config", "user.email", "test@example.com")
        self.write("a.txt", "one\n")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "first")
        self.first = self.git("rev-parse", "HEAD").strip()
        self.write("a.txt", "one\ntwo\n")
        self.git("commit", "-q", "-am", "second")
        self.second = self.git("rev-parse", "HEAD").strip()
        self.write("a.txt", "one\ntwo\nthree\n")  # 未ステージの変更

    def tearDown(self):
        (state.REPO, state.HAS_WORKTREE, state.DESKTOP, state.WRITABLE, state.OPTS, state.CONFIG, state.CONFIG_PATH) = self.previous
        self.temp_dir.cleanup()

    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.repo, *args], text=True, encoding="utf-8")

    def write(self, path, content):
        with open(os.path.join(self.repo, path), "w", encoding="utf-8") as f:
            f.write(content)

    def test_expand_replaces_known_placeholders_only(self):
        from git_graph import external
        self.assertEqual(external.expand(["x", "/dl", "{left_title}", "{unknown}", "a{b}"], {"left_title": "L"}),
                         ["x", "/dl", "L", "{unknown}", "a{b}"])

    def test_normalize_command_accepts_string_list_and_unset(self):
        from git_graph import external
        self.assertEqual(external.normalize_command("diff_tool", "winmerge"), ["winmerge", "{left}", "{right}"])
        self.assertEqual(external.normalize_command("editor", "ed"), ["ed", "{path}"])
        self.assertEqual(external.normalize_command("editor", ["ed", "-n", "{path}"]), ["ed", "-n", "{path}"])
        self.assertIsNone(external.normalize_command("editor", None))
        with self.assertRaises(ValueError):
            external.normalize_command("editor", [1])

    def test_load_config_reports_missing_and_invalid_files(self):
        from git_graph import external
        missing = os.path.join(self.repo, "none.json")
        self.assertEqual(external.load_config(missing, required=False), {})
        with self.assertRaises(app.UserError):
            external.load_config(missing, required=True)
        bad = os.path.join(self.repo, "bad.json")
        with open(bad, "w", encoding="utf-8") as f:
            f.write('{"editor": 3}')
        with self.assertRaises(app.UserError):
            external.load_config(bad, required=False)

    def test_diff_sides_for_each_kind_of_diff_page(self):
        from git_graph import external
        def sides(**q):
            return external.diff_sides({k: [v] for k, v in q.items()})
        self.assertEqual(sides(hash=self.second, path="a.txt")[0][1], self.first + ":a.txt")
        self.assertEqual(sides(hash=self.second, path="a.txt")[1][1], self.second + ":a.txt")
        self.assertEqual(sides(hash=self.first, path="a.txt")[0][0], "empty")  # 最初のコミットは親がない
        a, b = sides(**{"from": self.first, "to": self.second, "path": "a.txt"})
        self.assertEqual((a[1], b[1]), (self.first + ":a.txt", self.second + ":a.txt"))
        left, right = sides(wip="unstaged", path="a.txt")
        self.assertEqual((left[1], right[0]), (":a.txt", "file"))
        left, right = sides(wip="staged", path="a.txt")
        self.assertEqual((left[1], right[1]), ("HEAD:a.txt", ":a.txt"))
        left, right = sides(wip="compare", path="a.txt", **{"from": self.first})
        self.assertEqual((left[1], right[0]), (self.first + ":a.txt", "file"))
        with self.assertRaises(ValueError):
            sides(wip="nonsense", path="a.txt")
        with self.assertRaises(ValueError):
            sides(hash=self.second, path="../x")

    def test_open_diff_passes_temp_files_and_working_file_to_the_tool(self):
        from git_graph import external
        state.CONFIG = {"diff_tool": ["tool", "{left_title}", "{right_title}", "{left}", "{right}"]}
        with mock.patch.object(external, "launch") as launch:
            r = external.api_open_diff({"hash": self.second, "path": "a.txt"})
        self.assertTrue(r["ok"])
        command = launch.call_args[0][0]
        self.assertEqual(command[1], self.first[:7] + ":a.txt")
        with open(command[3], encoding="utf-8") as f:
            self.assertEqual(f.read(), "one\n")
        with open(command[4], encoding="utf-8") as f:
            self.assertEqual(f.read(), "one\ntwo\n")
        self.assertFalse(os.access(command[3], os.W_OK) and os.name != "nt" and os.geteuid() != 0)  # 読み取り専用
        with mock.patch.object(external, "launch") as launch:
            external.api_open_diff({"wip": "unstaged", "path": "a.txt"})
        self.assertEqual(launch.call_args[0][0][4], os.path.join(os.path.realpath(self.repo), "a.txt"))

    def test_open_diff_requires_configuration_and_desktop(self):
        from git_graph import external
        with self.assertRaises(app.UserError):
            external.api_open_diff({"hash": self.second, "path": "a.txt"})  # diff_tool 未設定
        state.CONFIG = {"diff_tool": "tool"}
        for attr, value in (("DESKTOP", False), ("WRITABLE", False)):
            setattr(state, attr, value)
            with self.assertRaises(app.UserError):
                external.api_open_diff({"hash": self.second, "path": "a.txt"})
            with self.assertRaises(app.UserError):
                external.api_open_editor({"path": "a.txt"})
            setattr(state, attr, True)
        state.OPTS = SimpleNamespace(host="0.0.0.0")
        with self.assertRaises(app.UserError):
            external.api_open_editor({"path": "a.txt"})

    def test_open_editor_uses_configured_command_and_rejects_bad_paths(self):
        from git_graph import external
        state.CONFIG = {"editor": ["ed", "--", "{path}"]}
        with mock.patch.object(external, "launch") as launch:
            external.api_open_editor({"path": "a.txt"})
        self.assertEqual(launch.call_args[0][0], ["ed", "--", os.path.join(os.path.realpath(self.repo), "a.txt")])
        for bad in ("../a.txt", "/etc/passwd", ".git/config", "missing.txt"):
            with self.subTest(path=bad), self.assertRaises(ValueError):  # UserError も ValueError
                external.api_open_editor({"path": bad})
        with self.assertRaises(ValueError):
            external.api_open_editor({"path": 1})

    def test_open_editor_falls_back_to_os_default(self):
        from git_graph import external
        with mock.patch.object(external, "open_with_os_editor") as opener:
            external.api_open_editor({"path": "a.txt"})
        opener.assert_called_once()

    def test_pages_show_buttons_only_in_desktop_mode(self):
        state.DESKTOP = False
        self.assertNotIn('id="xdiff"', viewer.render_diff_page({"hash": [self.second], "path": ["a.txt"]}))
        self.assertIn("const DESKTOP = false;", viewer.render_files_page())
        state.DESKTOP = True
        self.assertIn('id="xdiff"', viewer.render_diff_page({"hash": [self.second], "path": ["a.txt"]}))
        self.assertIn("const DESKTOP = true;", viewer.render_files_page())

    def test_navigation_icon_buttons_and_quit_in_other_menu(self):
        diff = viewer.render_diff_page({"hash": [self.second], "path": ["a.txt"]})
        self.assertIn('class="iconbtn current page-nav" id="navFilesBtn"', diff)  # 差分表示もファイル表示に統一
        self.assertNotIn('id="navDiffBtn"', diff)
        self.assertIn('id="backBtn"', diff)
        self.assertIn(f'href="/?select_hash={self.second}"', diff)  # グラフへ (戻ったとき選択コミットを復元する)
        files = viewer.render_files_page()
        self.assertIn('class="sbtn iconbtn page-nav" id="navGraphBtn" href="/"', files)  # グラフへ (選択コミットの復元は JS が href を書き換える)
        self.assertNotIn('id="navDiffBtn"', files)
        self.assertIn('id="backBtn"', files)
        from git_graph.i18n import render_main_page
        index = render_main_page()
        other = index[index.index('id="otherActions"'):]
        other = other[:other.index("</div>")]  # 「その他」メニューは、<div class="dropdown"> の中 (項目の button の中に <span> があるので、</span> では切れない)
        self.assertIn('id="quitBtn"', other)  # 終了ボタンは「その他」メニューの中
        self.assertLess(index.index('id="navGraphBtn"'), index.index('id="backBtn"'))  # ページ切替が戻るより左
        self.assertLess(index.index('id="backBtn"'), index.index('id="reload"'))  # 戻る → 更新
        self.assertLess(index.index('id="reload"'), index.index('id="undoBtn"'))  # 更新 → undo
        self.assertLess(index.index('id="undoBtn"'), index.index('id="redoBtn"'))  # undo → redo
        self.assertIn('id="navFilesBtn"', index)
        self.assertNotIn('id="navDiffBtn"', index)
        self.assertEqual(index.count('id="quitBtn"'), 1)

    def test_main_page_menubar_layout(self):
        from git_graph.i18n import render_main_page
        index = render_main_page()
        row2 = index[index.index('id="menubarRow2"'):]  # 2行目: HEAD / WIP と対象・A・B、右端にズーム
        self.assertLess(index.index('id="backBtn"'), index.index('id="menubarRow2"'))
        self.assertIn('id="graphZoomReset"', row2)  # ズーム表示は2行目
        self.assertNotIn('id="graphZoomReset"', index[:index.index('id="menubarRow2"')])
        self.assertLess(row2.index('id="wipBtn"'), row2.index('id="topBtn"'))
        self.assertLess(row2.index('id="topBtn"'), row2.index('id="actionTarget"'))
        self.assertLess(row2.index('id="actionTarget"'), row2.index('id="cmpA"'))
        self.assertLess(row2.index('id="cmpA"'), row2.index('id="cmpB"'))
        self.assertLess(row2.index('id="cmpB"'), row2.index('id="swapAbBtn"'))  # A<->B 入れ替えも2行目
        self.assertLess(row2.index('id="swapAbBtn"'), row2.index('id="clearCmpBtn"'))  # クリアも2行目
        self.assertIn(">HEAD</button>", row2)
        self.assertIn(">WIP</button>", row2)
        other = index[index.index('id="otherActions"'):]
        other = other[:other.index("</div>")]  # 「その他」メニューは、<div class="dropdown"> の中 (項目の button の中に <span> があるので、</span> では切れない)
        self.assertIn('id="showMerges"', other)  # マージ表示のチェックは「その他」メニューの中
        self.assertEqual(index.count('id="showMerges"'), 1)
        self.assertLess(index.index('id="pushBtn"'), index.index('data-cact="pull"'))
        self.assertNotIn('id="wipBtn"', index[index.index('id="remoteActions"'):index.index('id="abActionsWrap"')])  # WIP は2行目へ移動
        reload_btn = index[index.index('id="reload"'):]
        self.assertTrue(reload_btn[:reload_btn.index("</button>")].count("<svg") == 1)  # 更新ボタンはアイコン



class BranchListSortTests(unittest.TestCase):
    """ブランチ一覧はローカル・リモート混在で tip の新しい順。"""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.repo = self.temp_dir.name
        previous_repo = state.REPO
        previous_opts = state.OPTS
        self.addCleanup(lambda: (setattr(state, "REPO", previous_repo), setattr(state, "OPTS", previous_opts)))
        state.REPO = self.repo
        state.OPTS = SimpleNamespace(no_remotes=False)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test User")
        self.git("config", "user.email", "test@example.com")
        # main: 古い tip、newer: 新しい tip、alpha: 中間 (名前順だと alpha が先)
        self.commit("a.txt", "on main", "2020-01-01T12:00:00")
        self.git("branch", "alpha")
        self.git("checkout", "-q", "-b", "newer")
        self.commit("b.txt", "on newer", "2022-06-15T12:00:00")
        self.git("checkout", "-q", "alpha")
        self.commit("c.txt", "on alpha", "2021-03-10T12:00:00")
        self.git("checkout", "-q", "main")
        # リモート: origin/fresh は newer と同じ新しい tip、origin/old は main と同じ古い tip
        self.git("update-ref", "refs/remotes/origin/old", self.git("rev-parse", "main").strip())
        self.git("update-ref", "refs/remotes/origin/fresh", self.git("rev-parse", "newer").strip())

    def git(self, *args, env=None):
        e = dict(os.environ, **(env or {}))
        return subprocess.check_output(["git", "-C", self.repo, *args], text=True, encoding="utf-8", env=e).strip()

    def commit(self, name, message, date):
        with open(os.path.join(self.repo, name), "w", encoding="utf-8") as f:
            f.write(message + "\n")
        self.git("add", name)
        self.git("commit", "-q", "-m", message, env={
            "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date,
            "GIT_AUTHOR_NAME": "Test User", "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test User", "GIT_COMMITTER_EMAIL": "test@example.com",
        })

    def test_all_branches_newest_tip_first_local_and_remote_mixed(self):
        from git_graph import libgit
        libgit.reset_cache()
        result = qh.branches()
        names = [c[2].lstrip("★ ").lstrip() for c in result["commits"]]
        # tip 新しい順: newer(=origin/fresh) → alpha → main(=origin/old)
        # 同時刻は名前順 (newer < origin/fresh, main < origin/old)
        self.assertEqual(names, ["newer", "origin/fresh", "alpha", "main", "origin/old"], names)


class RefLabelsTests(unittest.TestCase):
    """ファイル表示のログ・blame・コミット情報に出す、コミット → ブランチ / タグ / HEAD の一覧。"""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.repo = self.temp_dir.name
        previous_repo = state.REPO
        previous_opts = state.OPTS
        self.addCleanup(lambda: (setattr(state, "REPO", previous_repo), setattr(state, "OPTS", previous_opts)))
        state.REPO = self.repo
        state.OPTS = SimpleNamespace(no_remotes=False, no_tags=False)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test User")
        self.git("config", "user.email", "test@example.com")
        self.commit("a.txt", "first")
        self.first = self.git("rev-parse", "HEAD")
        self.git("tag", "v1.0")
        self.git("tag", "-a", "-m", "annotated", "v1.1")  # 注釈付きタグは、指しているコミットに付く
        self.git("branch", "feature")
        self.commit("b.txt", "second")
        self.second = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", self.second)
        from git_graph import libgit
        libgit.reset_cache()

    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.repo, *args], text=True, encoding="utf-8").strip()

    def commit(self, name, message):
        with open(os.path.join(self.repo, name), "w", encoding="utf-8") as f:
            f.write(message + "\n")
        self.git("add", name)
        self.git("commit", "-q", "-m", message)

    def pairs(self, h):
        return [(r["name"], r["kind"]) for r in qh.ref_labels()["labels"].get(h, [])]

    def test_branches_tags_remotes_and_head_by_commit(self):
        self.assertEqual(self.pairs(self.second), [("main", "current"), ("origin/main", "remote"), ("HEAD", "head")])
        self.assertEqual(self.pairs(self.first), [("feature", "branch"), ("v1.0", "tag"), ("v1.1", "tag")])

    def test_no_tags_and_no_remotes_are_respected(self):
        state.OPTS = SimpleNamespace(no_remotes=True, no_tags=True)
        self.assertEqual(self.pairs(self.second), [("main", "current"), ("HEAD", "head")])
        self.assertEqual(self.pairs(self.first), [("feature", "branch")])

    def test_route_is_registered(self):
        self.assertIs(app.ROUTES[("GET", "/api/ref-labels")], app.api_ref_labels)


class EmptyRepoTests(unittest.TestCase):
    def test_empty_repo_shows_wip_and_allows_commit(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            subprocess.run(["git", "init", "-q", tmpdir], check=True)
            for key, value in (("user.name", "Test User"), ("user.email", "test@example.com")):  # 初回コミットが、グローバルの git の設定に頼らない
                subprocess.run(["git", "-C", tmpdir, "config", key, value], check=True)
            old_repo, old_wip, old_opts, old_writable, old_worktree = (
                state.REPO, state.WIP_ENABLED, state.OPTS, state.WRITABLE, state.HAS_WORKTREE
            )
            try:
                state.REPO = tmpdir
                state.WIP_ENABLED = True
                state.WRITABLE = True
                state.HAS_WORKTREE = True
                state.OPTS = SimpleNamespace(
                    revs=[], no_remotes=False, no_tags=False, no_stash=False, no_count=False,
                    rankdir="BT", font="Helvetica", cluster_min_nodes=0, full_layout=False,
                    merge_max_nodes=100
                )
                payload = graph_module.graph_payload({})
                self.assertIn("WIP", payload["nodes"])
                self.assertTrue(payload["nodes"]["WIP"]["wip"])
                self.assertEqual(payload["edges"], {})
                self.assertIn("WIP", payload["svg"])

                with open(os.path.join(tmpdir, "initial.txt"), "w") as f:
                    f.write("hello\n")

                payload_changed = graph_module.graph_payload({})
                self.assertEqual(payload_changed["nodes"]["WIP"]["count"], 1)

                res = app.api_wip_commit({"message": "Initial commit", "paths": ["initial.txt"]})
                self.assertTrue(res.get("ok"))

                payload_after = graph_module.graph_payload({})
                head = subprocess.check_output(["git", "-C", tmpdir, "rev-parse", "HEAD"], text=True).strip()
                self.assertIn(head, payload_after["nodes"])
                self.assertIn("WIP", payload_after["nodes"])
            finally:
                state.REPO, state.WIP_ENABLED, state.OPTS, state.WRITABLE, state.HAS_WORKTREE = (
                    old_repo, old_wip, old_opts, old_writable, old_worktree
                )

    def test_start_wip_without_head_opens_unified_file_view(self):
        """コミットが無くても --start wip はファイル表示を開き、初回コミットできる。"""
        from git_graph import server
        with tempfile.TemporaryDirectory() as tmpdir:
            subprocess.run(["git", "init", "-q", tmpdir], check=True)
            old = (state.REPO, state.WIP_ENABLED, state.WRITABLE, state.HAS_WORKTREE, state.START_WIP)
            try:
                state.REPO = tmpdir
                state.WIP_ENABLED = True
                state.WRITABLE = True
                state.HAS_WORKTREE = True
                state.START_WIP = True
                self.assertEqual(server.start_page_url(), "/files?hash=WIP")
                empty_page = viewer.render_diff_page({"wip": ["unstaged"]})
                self.assertIn(tr("no_changes"), empty_page)
                state.START_WIP = True
                with open(os.path.join(tmpdir, "f.txt"), "w") as f:
                    f.write("x\n")
                self.assertEqual(server.start_page_url(), "/files?hash=WIP&side=changes")
                diff = app.api_diff({"path": ["f.txt"], "wip": ["untracked"]})
                self.assertIn("+x\n", diff["diff"])
                page = viewer.render_diff_page({"path": ["f.txt"], "wip": ["untracked"]})
                self.assertIn('id="wipPanel"', page)

                subprocess.run(["git", "-C", tmpdir, "add", "f.txt"], check=True)
                state.START_WIP = True
                self.assertEqual(server.start_page_url(), "/files?hash=WIP&side=changes")
                staged_diff = app.api_diff({"path": ["f.txt"], "wip": ["staged"]})
                self.assertIn("+x\n", staged_diff["diff"])
            finally:
                state.REPO, state.WIP_ENABLED, state.WRITABLE, state.HAS_WORKTREE, state.START_WIP = old
