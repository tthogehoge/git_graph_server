import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import git_graph_server as app  # noqa: F401  (各モジュールの @route 登録を実行させる)
from git_graph import app_state as state
from git_graph import engine, tmpdir
from git_graph.engine import files as files_engine
from git_graph.i18n import UserError
from git_graph.routing import ENGINE_ROUTES, ROUTES


class RouteTableTests(unittest.TestCase):
    def test_every_post_route_is_classified(self):
        """新しい書き込み API を足したら、engine の操作を呼ぶ route (engine=True) にするか、engine.WRITE_OPS / engine.IGNORED に登録する (登録漏れの検出)。"""
        posts = {path for (method, path) in ROUTES if method == "POST"}
        unknown = posts - set(engine.WRITE_OPS) - engine.IGNORED - ENGINE_ROUTES
        self.assertEqual(unknown, set())
        stale = (set(engine.WRITE_OPS) | engine.IGNORED | ENGINE_ROUTES) - posts
        self.assertEqual(stale, set())
        self.assertEqual(set(engine.WRITE_OPS) & ENGINE_ROUTES, set())  # 二重に記録しない
        self.assertEqual(engine.IGNORED & ENGINE_ROUTES, set())

    def test_remote_side_operations_are_not_recorded(self):
        # push などリモート側を変える操作は、engine の関数でも @operation にしない (元に戻せないので履歴に積まない)
        from git_graph.engine import refs, remote
        for fn in (remote.push, remote.push_tag, refs.delete_remote_branch):
            self.assertFalse(hasattr(fn, "operation_name"), fn.__name__)
        for fn in (remote.fetch, remote.pull, remote.add_remote, remote.remove_remote):
            self.assertTrue(hasattr(fn, "operation_name"), fn.__name__)
        self.assertEqual(engine.write_op_for("/api/not-listed", {}), ("other", "names"))  # 未登録は安全側 (作業ツリーも管理外ファイルの名前も記録)

    def test_route_modules_that_use_the_engine_do_not_run_git_themselves(self):
        """route のモジュールは、git を直接実行しない (書き込みは engine、読み取りは query に置く)。"""
        package = Path(engine.__file__).parent.parent
        forbidden = ("subprocess", "run_git_write", "run_git_net", "git_c_locale", "gitrun")
        for name in ROUTE_ONLY_MODULES:
            text = (package / name).read_text(encoding="utf-8")
            used = [word for word in forbidden if word in text]
            self.assertEqual(used, [], f"{name} は git を直接実行している")

    def test_every_operation_has_a_history_label(self):
        for name in engine.OPERATIONS:
            self.assertIn(name, engine.LABEL_KEYS)


ROUTE_ONLY_MODULES = ["refops.py", "remote.py", "rebase.py", "history.py", "wip.py", "files.py"]  # engine に移し終えて、route だけになったモジュール (移すたびに足す)


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.repo = self.temp_dir.name
        self.saved = (state.REPO, state.WIP_ENABLED, state.HAS_WORKTREE, state.WRITABLE)
        state.REPO, state.WIP_ENABLED, state.HAS_WORKTREE, state.WRITABLE = self.repo, True, True, True
        self.git("init", "-q")
        self.git("config", "user.name", "Test User")
        self.git("config", "user.email", "test@example.com")
        self.git("branch", "-M", "main")
        self.write("tracked.txt", "initial\n")
        self.git("add", "tracked.txt")
        self.git("commit", "-q", "-m", "initial commit")
        self.head = self.git("rev-parse", "HEAD").strip()

    def tearDown(self):
        engine.cleanup()
        state.REPO, state.WIP_ENABLED, state.HAS_WORKTREE, state.WRITABLE = self.saved
        self.temp_dir.cleanup()

    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.repo, *args], text=True, encoding="utf-8")

    def write(self, path, content):
        full = os.path.join(self.repo, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as f:
            f.write(content)

    def read(self, path):
        with open(os.path.join(self.repo, path), encoding="utf-8") as f:
            return f.read()

    def exists(self, path):
        return os.path.exists(os.path.join(self.repo, path))

    def ref_exists(self, ref):
        return subprocess.run(["git", "-C", self.repo, "show-ref", "--verify", "--quiet", ref], check=False).returncode == 0

    def do(self, path, body):
        """server.do_POST と同じく engine.run を通して API を実行する。"""
        return engine.run(path, ROUTES[("POST", path)], body)

    def undo(self, **body):
        return ROUTES[("POST", "/api/undo")](body)

    def redo(self, **body):
        return ROUTES[("POST", "/api/redo")](body)

    def commit_file(self, name, content, msg):
        self.write(name, content)
        self.git("add", name)
        self.git("commit", "-q", "-m", msg)
        return self.git("rev-parse", "HEAD").strip()

    # ---- git add / git rm (ファイル表示でチェックしたもの)

    def test_add_untracked_directory_undo_keeps_files_and_redo_restages(self):
        self.write("newdir/a.txt", "a\n")
        self.write("newdir/sub/b.txt", "b\n")
        self.write("other.txt", "other\n")

        self.assertTrue(self.do("/api/add", {"paths": ["newdir"]})["ok"])
        self.assertEqual(sorted(self.git("diff", "--cached", "--name-only").split()), ["newdir/a.txt", "newdir/sub/b.txt"])
        self.assertEqual([e["op"] for e in engine._load()["entries"]], ["add"])

        self.assertTrue(self.undo()["ok"])
        self.assertEqual(self.git("diff", "--cached", "--name-only").strip(), "")
        self.assertEqual(self.read("newdir/a.txt"), "a\n")  # 管理外に戻るだけで、ファイルは消えない
        self.assertEqual(self.read("newdir/sub/b.txt"), "b\n")
        self.assertEqual(self.read("other.txt"), "other\n")

        self.assertTrue(self.redo()["ok"])
        self.assertEqual(sorted(self.git("diff", "--cached", "--name-only").split()), ["newdir/a.txt", "newdir/sub/b.txt"])

    def test_rm_recursive_directory_undo_restores_files(self):
        self.commit_file("dir/a.txt", "a\n", "add a")
        self.commit_file("dir/sub/b.txt", "b\n", "add b")

        self.assertTrue(self.do("/api/rm", {"paths": ["dir"], "recursive": True})["ok"])
        self.assertFalse(self.exists("dir/a.txt"))
        self.assertFalse(self.exists("dir/sub/b.txt"))

        self.assertTrue(self.undo()["ok"])
        self.assertEqual(self.read("dir/a.txt"), "a\n")
        self.assertEqual(self.read("dir/sub/b.txt"), "b\n")
        self.assertEqual(self.git("status", "--porcelain").strip(), "")

    # ---- ファイル・ディレクトリの名前の変更と移動 (追跡中なら git mv)

    def move(self, src, dest):
        return self.do("/api/file-move", {"src": src, "dest": dest})

    def test_move_rename_tracked_file_stages_the_rename_and_undo_redo(self):
        self.commit_file("dir/a.txt", "a\n", "add a")

        r = self.move("dir/a.txt", "dir/b.txt")
        self.assertTrue(r["ok"] and r["tracked"])
        self.assertEqual((r["src"], r["dest"]), ("dir/a.txt", "dir/b.txt"))
        self.assertIn("dir/b.txt", r["message"])
        self.assertFalse(self.exists("dir/a.txt"))
        self.assertEqual(self.read("dir/b.txt"), "a\n")
        self.assertEqual(self.git("status", "--porcelain").strip(), "R  dir/a.txt -> dir/b.txt")  # 名前の変更はステージされる
        self.assertEqual([e["op"] for e in engine._load()["entries"]], ["file_move"])

        self.assertTrue(self.undo()["ok"])
        self.assertEqual(self.read("dir/a.txt"), "a\n")
        self.assertFalse(self.exists("dir/b.txt"))
        self.assertEqual(self.git("status", "--porcelain").strip(), "")

        self.assertTrue(self.redo()["ok"])
        self.assertEqual(self.git("status", "--porcelain").strip(), "R  dir/a.txt -> dir/b.txt")

    def test_move_tracked_file_to_new_directories_keeps_unstaged_edits(self):
        self.commit_file("a.txt", "one\n", "add a")
        self.write("a.txt", "one\ntwo\n")  # まだステージしていない編集

        self.assertTrue(self.move("a.txt", "x/y/a.txt")["ok"])  # 無いディレクトリは作る
        self.assertFalse(self.exists("a.txt"))
        self.assertEqual(self.read("x/y/a.txt"), "one\ntwo\n")  # 編集はそのまま
        self.assertEqual(self.git("show", ":x/y/a.txt"), "one\n")  # ステージされるのは、パスの変更だけ

        self.assertTrue(self.undo()["ok"])
        self.assertEqual(self.read("a.txt"), "one\ntwo\n")
        self.assertFalse(self.exists("x"))  # 空になったディレクトリも片付く

    def test_move_directory_moves_tracked_and_untracked_files_together(self):
        self.commit_file("d/a.txt", "a\n", "add a")
        self.write("d/new.txt", "n\n")  # 未追跡

        r = self.move("d", "e/f")
        self.assertTrue(r["tracked"])
        self.assertFalse(self.exists("d"))
        self.assertEqual(self.read("e/f/a.txt"), "a\n")
        self.assertEqual(self.read("e/f/new.txt"), "n\n")  # 未追跡のファイルも一緒に動く
        self.assertEqual(sorted(self.git("status", "--porcelain").splitlines()), ["?? e/f/new.txt", "R  d/a.txt -> e/f/a.txt"])

        self.assertTrue(self.undo()["ok"])
        self.assertEqual(self.read("d/a.txt"), "a\n")
        self.assertEqual(self.read("e/f/new.txt"), "n\n")  # 管理外のファイルには、元に戻すでも触れない

    def test_move_untracked_file_and_directory_only_move_in_the_worktree(self):
        self.write("u.txt", "u\n")
        self.write("dir/in.txt", "in\n")

        r = self.move("u.txt", "sub/v.txt")
        self.assertFalse(r["tracked"])
        self.assertFalse(self.exists("u.txt"))
        self.assertEqual(self.read("sub/v.txt"), "u\n")
        self.assertFalse(self.move("dir", "renamed")["tracked"])
        self.assertEqual(self.read("renamed/in.txt"), "in\n")
        self.assertEqual(self.git("diff", "--cached", "--name-only").strip(), "")  # 何もステージしない

    def test_move_only_changes_the_case_of_the_name(self):
        self.commit_file("readme.txt", "r\n", "add readme")

        self.assertTrue(self.move("readme.txt", "README.txt")["ok"])  # 大文字小文字だけの変更も、「既にある」にしない
        self.assertEqual(self.git("ls-files", "--", "readme.txt", "README.txt").strip(), "README.txt")  # 追跡している名前が変わる
        self.assertEqual(self.read("README.txt"), "r\n")

    def test_move_never_overwrites_and_rejects_bad_requests(self):
        self.commit_file("a.txt", "a\n", "add a")
        self.commit_file("b.txt", "b\n", "add b")
        self.commit_file("d/x.txt", "x\n", "add x")
        self.write("untracked.txt", "u\n")
        cases = [
            (("a.txt", "b.txt"), "move_exists"),  # 追跡中のファイルへ
            (("a.txt", "untracked.txt"), "move_exists"),  # 未追跡のファイルへ
            (("a.txt", "d"), "move_exists"),  # ディレクトリへ (中に入れるのではなく、エラー)
            (("nope.txt", "c.txt"), "move_missing"),
            (("a.txt", "a.txt"), "move_same"),
            (("d", "d/sub"), "move_into_self"),
            (("a.txt", ""), "move_dest_invalid"),
            (("a.txt", "../out.txt"), "move_dest_invalid"),  # リポジトリの外
            (("a.txt", ".git/hooks/a"), "move_dest_invalid"),
            (("a.txt", "b.txt/inner"), "move_dest_invalid"),  # 親がファイル
        ]
        for (src, dest), key in cases:
            with self.assertRaises(UserError, msg=f"{src} -> {dest}") as cm:
                self.move(src, dest)
            self.assertEqual(cm.exception.key, key, f"{src} -> {dest}")
        self.assertEqual(self.read("a.txt"), "a\n")  # どれも何も変えていない
        self.assertEqual(self.read("b.txt"), "b\n")
        self.assertEqual(self.read("untracked.txt"), "u\n")
        self.assertEqual(self.git("status", "--porcelain").strip(), "?? untracked.txt")
        self.assertEqual(engine._load()["entries"], [])

    def test_move_failure_leaves_no_new_directories_behind(self):
        self.commit_file("a.txt", "a\n", "add a")
        with mock.patch("git_graph.engine.files.run_git_write", side_effect=ValueError("boom")):
            with self.assertRaises(ValueError):
                self.move("a.txt", "new/deep/a.txt")
        self.assertFalse(self.exists("new"))  # 作りかけた親ディレクトリは消える
        self.assertEqual(self.read("a.txt"), "a\n")

    def test_move_is_refused_when_the_worktree_is_not_enabled(self):
        self.commit_file("a.txt", "a\n", "add a")
        state.WIP_ENABLED = False
        with self.assertRaises(UserError) as cm:
            self.move("a.txt", "b.txt")
        self.assertEqual(cm.exception.key, "wip_disabled")
        self.assertEqual(self.read("a.txt"), "a\n")

    # ---- まとめての移動 (ドラッグ&ドロップ・複数選択): paths を、1 つのディレクトリ dest_dir の中へ

    def move_many(self, paths, dest_dir):
        return self.do("/api/file-move", {"paths": paths, "dest_dir": dest_dir})

    def copy_many(self, paths, dest_dir):
        return self.do("/api/files-copy", {"paths": paths, "dest_dir": dest_dir})

    def test_copy_many_keeps_source(self):
        self.commit_file("a.txt", "a\n", "add a")
        self.write("u.txt", "u\n")
        r = self.copy_many(["a.txt", "u.txt"], "dest")
        self.assertTrue(r["ok"])
        self.assertEqual([(c["src"], c["dest"]) for c in r["copied"]],
                         [("a.txt", "dest/a.txt"), ("u.txt", "dest/u.txt")])
        self.assertEqual((self.read("a.txt"), self.read("dest/a.txt")), ("a\n", "a\n"))
        self.assertEqual((self.read("u.txt"), self.read("dest/u.txt")), ("u\n", "u\n"))
        # 同名があるときは ' - copy' を付ける。同じフォルダへのコピーも可
        r2 = self.copy_many(["a.txt"], "dest")
        self.assertEqual(r2["copied"][0]["dest"], "dest/a - copy.txt")
        self.assertEqual(self.read("dest/a - copy.txt"), "a\n")
        r3 = self.copy_many(["a.txt"], "")  # ルート = 元と同じフォルダ
        self.assertEqual(r3["copied"][0]["dest"], "a - copy.txt")
        self.assertEqual(self.read("a - copy.txt"), "a\n")
        r4 = self.copy_many(["a.txt"], "dest")
        self.assertEqual(r4["copied"][0]["dest"], "dest/a - copy (2).txt")


    def test_copy_many_is_undoable(self):
        self.commit_file("a.txt", "a\n", "add a")
        r = self.copy_many(["a.txt"], "dest")
        self.assertTrue(r["ok"])
        self.assertTrue(self.exists("dest/a.txt"))
        self.assertEqual([e["op"] for e in engine._load()["entries"]], ["files_copy"])
        self.assertTrue(self.undo()["ok"])
        self.assertFalse(self.exists("dest/a.txt"))
        self.assertTrue(self.exists("a.txt"))
        self.assertTrue(self.redo()["ok"])
        self.assertTrue(self.exists("dest/a.txt"))

    def test_files_delete_tracked_is_undoable(self):
        self.commit_file("a.txt", "a\n", "add a")
        self.write("u.txt", "u\n")
        r = self.do("/api/files-delete", {"paths": ["a.txt", "u.txt"]})
        self.assertTrue(r["ok"])
        self.assertFalse(self.exists("a.txt") or self.exists("u.txt"))
        # 追跡中の削除は履歴に載る。undo で a.txt は戻る
        self.assertIn("files_delete", [e["op"] for e in engine._load()["entries"]])
        self.assertTrue(self.undo()["ok"])
        self.assertTrue(self.exists("a.txt"))

    def test_files_delete_cached_keeps_worktree(self):
        self.commit_file("a.txt", "a\n", "add a")
        r = self.do("/api/files-delete", {"paths": ["a.txt"], "cached": True})
        self.assertTrue(r["ok"])
        self.assertTrue(r.get("cached"))
        self.assertTrue(self.exists("a.txt"))  # 作業ツリーは残る
        status = self.git("status", "--porcelain")
        self.assertIn("a.txt", status)

    def test_files_delete_of_a_mixed_folder_removes_the_whole_folder(self):
        self.commit_file(".gitignore", "*.log\n", "ignore logs")
        self.commit_file("mix/tracked.txt", "t\n", "add tracked")
        self.commit_file("keep/k.txt", "k\n", "add keep")
        self.write("mix/untr.txt", "u\n")  # 未追跡
        self.write("mix/sub/deep.txt", "d\n")  # 未追跡のサブフォルダ (中は未追跡だけ)
        self.write("mix/debug.log", "l\n")  # 無視されるもの

        r = self.do("/api/files-delete", {"paths": ["mix"]})
        self.assertTrue(r["ok"])
        self.assertFalse(self.exists("mix"))  # 未追跡・無視のものも含めて、フォルダごと消える
        self.assertEqual(self.read("keep/k.txt"), "k\n")  # ほかのフォルダには触らない
        self.assertEqual(self.git("status", "--porcelain").strip(), "D  mix/tracked.txt")

        self.assertTrue(self.undo()["ok"])  # 元に戻せるのは、追跡中の分だけ
        self.assertEqual(self.read("mix/tracked.txt"), "t\n")
        self.assertFalse(self.exists("mix/untr.txt") or self.exists("mix/sub") or self.exists("mix/debug.log"))

    def test_files_delete_of_a_folder_and_a_file_in_it_and_plain_tracked_folders(self):
        self.commit_file("d/a.txt", "a\n", "add a")
        self.commit_file("d/e/b.txt", "b\n", "add b")
        self.commit_file("t/c.txt", "c\n", "add c")
        self.write("d/u.txt", "u\n")

        r = self.do("/api/files-delete", {"paths": ["d", "d/a.txt", "t/c.txt"]})  # フォルダと、その中のファイルを両方選んでも、よい
        self.assertTrue(r["ok"])
        self.assertFalse(self.exists("d"))
        self.assertFalse(self.exists("t/c.txt"))
        self.assertTrue(self.undo()["ok"])
        self.assertEqual((self.read("d/a.txt"), self.read("d/e/b.txt"), self.read("t/c.txt")), ("a\n", "b\n", "c\n"))

    def test_files_delete_cached_of_a_mixed_folder_keeps_every_file_on_disk(self):
        self.commit_file("mix/tracked.txt", "t\n", "add tracked")
        self.write("mix/untr.txt", "u\n")

        r = self.do("/api/files-delete", {"paths": ["mix"], "cached": True})
        self.assertTrue(r["ok"])
        self.assertEqual((self.read("mix/tracked.txt"), self.read("mix/untr.txt")), ("t\n", "u\n"))  # --cached は、作業ツリーを消さない
        self.assertEqual(sorted(self.git("status", "--porcelain").splitlines()), ["?? mix/", "D  mix/tracked.txt"])

    def test_move_many_into_a_directory_is_one_undoable_operation(self):
        self.commit_file("a.txt", "a\n", "add a")
        self.commit_file("d/b.txt", "b\n", "add b")
        self.commit_file("dest/keep.txt", "k\n", "add keep")
        self.write("u.txt", "u\n")  # 未追跡

        r = self.move_many(["a.txt", "d", "u.txt"], "dest")
        self.assertTrue(r["ok"])
        self.assertEqual(r["dest_dir"], "dest")
        self.assertEqual([(m["src"], m["dest"], m["tracked"]) for m in r["moved"]],
                         [("a.txt", "dest/a.txt", True), ("d", "dest/d", True), ("u.txt", "dest/u.txt", False)])
        self.assertIn("3", r["message"])
        self.assertEqual((self.read("dest/a.txt"), self.read("dest/d/b.txt"), self.read("dest/u.txt")), ("a\n", "b\n", "u\n"))
        self.assertFalse(self.exists("a.txt") or self.exists("d") or self.exists("u.txt"))
        status = sorted(self.git("status", "--porcelain").splitlines())
        self.assertEqual(status, ["?? dest/u.txt", "R  a.txt -> dest/a.txt", "R  d/b.txt -> dest/d/b.txt"])
        self.assertEqual([e["op"] for e in engine._load()["entries"]], ["files_move"])  # 1 回の操作として積まれる

        self.assertTrue(self.undo()["ok"])  # 1 回で、追跡中のものが全部戻る
        self.assertEqual((self.read("a.txt"), self.read("d/b.txt")), ("a\n", "b\n"))
        self.assertFalse(self.exists("dest/a.txt") or self.exists("dest/d"))
        self.assertTrue(self.redo()["ok"])
        self.assertEqual(self.read("dest/d/b.txt"), "b\n")

    def test_move_many_creates_the_destination_and_can_move_to_the_root(self):
        self.commit_file("sub/x.txt", "x\n", "add x")
        self.commit_file("sub/y.txt", "y\n", "add y")

        self.assertTrue(self.move_many(["sub/x.txt"], "new/place")["ok"])  # 無いディレクトリは作る
        self.assertEqual(self.read("new/place/x.txt"), "x\n")
        r = self.move_many(["sub/y.txt", "new/place/x.txt"], "")  # ルートへ
        self.assertEqual(sorted(m["dest"] for m in r["moved"]), ["x.txt", "y.txt"])
        self.assertEqual((self.read("x.txt"), self.read("y.txt")), ("x\n", "y\n"))

    def test_move_many_skips_items_already_there_and_children_of_moved_directories(self):
        self.commit_file("dest/here.txt", "h\n", "add here")
        self.commit_file("d/c.txt", "c\n", "add c")
        self.commit_file("o.txt", "o\n", "add o")

        r = self.move_many(["dest/here.txt", "o.txt", "d", "d/c.txt"], "dest")  # here.txt は、もう dest の中。d/c.txt は、d と一緒に動く
        self.assertEqual([(m["src"], m["dest"]) for m in r["moved"]], [("o.txt", "dest/o.txt"), ("d", "dest/d")])
        self.assertEqual(self.read("dest/here.txt"), "h\n")
        with self.assertRaises(UserError) as cm:  # 全部がもう、そこにある
            self.move_many(["dest/here.txt", "dest/o.txt"], "dest")
        self.assertEqual(cm.exception.key, "move_same")

    def test_move_many_checks_everything_first_and_changes_nothing_on_error(self):
        self.commit_file("a.txt", "a\n", "add a")
        self.commit_file("b.txt", "b\n", "add b")
        self.commit_file("d/a.txt", "da\n", "add da")
        self.commit_file("dest/b.txt", "old\n", "add old b")
        self.commit_file("file.txt", "f\n", "add file")
        cases = [
            ((["a.txt", "b.txt"], "dest"), "move_exists"),  # b.txt は dest に既にある。a.txt も動かさない
            ((["a.txt", "d/a.txt"], "dest"), "move_name_conflict"),  # 動かす先で名前が重なる
            ((["nope.txt", "a.txt"], "dest"), "move_missing"),
            ((["d"], "d/sub"), "move_into_self"),
            ((["a.txt"], "file.txt"), "move_dest_invalid"),  # 移動先がファイル
            ((["a.txt"], "../out"), "move_dest_invalid"),
            ((["a.txt"], ".git/x"), "move_dest_invalid"),
        ]
        for (paths, dest_dir), key in cases:
            with self.assertRaises(UserError, msg=f"{paths} -> {dest_dir}") as cm:
                self.move_many(paths, dest_dir)
            self.assertEqual(cm.exception.key, key, f"{paths} -> {dest_dir}")
        self.assertEqual((self.read("a.txt"), self.read("b.txt"), self.read("d/a.txt"), self.read("dest/b.txt")), ("a\n", "b\n", "da\n", "old\n"))
        self.assertEqual(self.git("status", "--porcelain").strip(), "")
        self.assertFalse(self.exists("d/sub"))
        for bad in ({"paths": [], "dest_dir": "dest"}, {"paths": "a.txt", "dest_dir": "dest"}, {"paths": ["a.txt", 3], "dest_dir": "dest"}, {"paths": ["a.txt"], "dest_dir": None}):
            with self.assertRaises(ValueError):
                self.do("/api/file-move", bad)

    def test_move_many_rolls_back_when_a_later_move_fails(self):
        self.commit_file("a.txt", "a\n", "add a")
        self.commit_file("b.txt", "b\n", "add b")
        real, calls = files_engine.run_git_write, []

        def flaky(*args, **kwargs):
            calls.append(args)
            if len(calls) == 2:  # 2 つ目の git mv で失敗する (1 つ目は動いたあと)
                raise ValueError("boom")
            return real(*args, **kwargs)

        with mock.patch("git_graph.engine.files.run_git_write", side_effect=flaky):
            with self.assertRaises(ValueError):
                self.move_many(["a.txt", "b.txt"], "new/dir")
        self.assertEqual((self.read("a.txt"), self.read("b.txt")), ("a\n", "b\n"))  # 1 つ目も戻る
        self.assertFalse(self.exists("new"))  # 作った移動先も消える
        self.assertEqual(self.git("status", "--porcelain").strip(), "")

    def test_move_many_response_of_a_single_item_reads_like_a_rename(self):
        self.commit_file("a.txt", "a\n", "add a")
        r = self.move_many(["a.txt"], "sub")
        self.assertIn("a.txt", r["message"])
        self.assertIn("sub/a.txt", r["message"])
        r = self.move("sub/a.txt", "sub/b.txt")  # 1 つの名前の変更の応答にも moved が付く (画面は、どちらも同じに扱う)
        self.assertEqual(r["moved"], [{"src": "sub/a.txt", "dest": "sub/b.txt", "tracked": True}])

    # ---- ref 操作

    def test_branch_create_undo_redo(self):
        self.do("/api/branch", {"hash": self.head, "name": "feature"})
        self.assertTrue(self.ref_exists("refs/heads/feature"))
        self.assertEqual(len(engine._load()["entries"]), 1)

        self.assertTrue(self.undo()["ok"])
        self.assertFalse(self.ref_exists("refs/heads/feature"))
        self.assertTrue(self.redo()["ok"])
        self.assertEqual(self.git("rev-parse", "refs/heads/feature").strip(), self.head)

    def test_reset_branch_moves_other_branch_without_touching_worktree(self):
        base = self.head
        branch = self.git("branch", "--show-current").strip()
        self.git("branch", "feature")
        self.git("checkout", "-q", "feature")
        second = self.commit_file("second.txt", "two\n", "second")
        self.git("checkout", "-q", branch)
        self.write("scratch.txt", "untracked\n")

        r = self.do("/api/reset-branch", {"from": second, "to": base})
        self.assertTrue(r["ok"])
        self.assertEqual(self.git("rev-parse", "refs/heads/feature").strip(), base)
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), base)  # 現在のブランチは動かない
        self.assertEqual(self.read("scratch.txt"), "untracked\n")

        self.assertTrue(self.undo()["ok"])
        self.assertEqual(self.git("rev-parse", "refs/heads/feature").strip(), second)
        self.assertTrue(self.redo()["ok"])
        self.assertEqual(self.git("rev-parse", "refs/heads/feature").strip(), base)

    def test_reset_branch_on_current_branch_uses_reset_mode(self):
        base = self.head
        second = self.commit_file("second.txt", "two\n", "second")
        self.do("/api/reset-branch", {"from": second, "to": base, "mode": "hard"})
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), base)
        self.assertFalse(self.exists("second.txt"))
        self.undo()
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), second)
        self.assertTrue(self.exists("second.txt"))

    def test_reset_branch_rejects_bad_input(self):
        base = self.head
        second = self.commit_file("second.txt", "two\n", "second")
        with self.assertRaises(UserError) as ctx:  # A を先端に持つブランチが無い
            self.do("/api/reset-branch", {"from": base, "to": second})
        self.assertEqual(ctx.exception.key, "reset_branch_no_branch")
        with self.assertRaises(UserError) as ctx:  # A の先端でないブランチは指定できない
            self.do("/api/reset-branch", {"from": second, "to": base, "branch": "nope"})
        self.assertEqual(ctx.exception.key, "reset_branch_no_branch")
        with self.assertRaises(UserError) as ctx:
            self.do("/api/reset-branch", {"from": second, "to": base, "mode": "bogus"})
        self.assertEqual(ctx.exception.key, "reset_mode_invalid")

    def test_branch_delete_and_rename_undo(self):
        self.do("/api/branch", {"hash": self.head, "name": "old-name"})
        self.do("/api/branch-rename", {"old": "old-name", "new": "new-name"})
        self.assertTrue(self.ref_exists("refs/heads/new-name"))
        self.undo()
        self.assertTrue(self.ref_exists("refs/heads/old-name"))
        self.assertFalse(self.ref_exists("refs/heads/new-name"))
        self.do("/api/ref-delete", {"kind": "branch", "name": "old-name"})
        self.assertFalse(self.ref_exists("refs/heads/old-name"))
        self.undo()
        self.assertEqual(self.git("rev-parse", "refs/heads/old-name").strip(), self.head)

    def test_nothing_changed_records_nothing(self):
        with self.assertRaises(UserError):
            self.do("/api/branch", {"hash": self.head, "name": "bad name"})  # 失敗して何も変わらない
        self.assertEqual(engine._load()["entries"], [])
        with self.assertRaises(UserError):
            self.undo()

    def test_new_operation_discards_redo_tail(self):
        self.do("/api/branch", {"hash": self.head, "name": "a"})
        self.undo()
        self.do("/api/branch", {"hash": self.head, "name": "b"})
        with self.assertRaises(UserError):
            self.redo()
        self.assertEqual([e["detail"] for e in engine._load()["entries"]], ["b"])

    # ---- 作業ツリー

    def test_commit_undo_keeps_untracked_file_untracked(self):
        self.write("new.txt", "brand new\n")
        self.write("tracked.txt", "edited\n")
        self.do("/api/wip-commit", {"paths": ["new.txt", "tracked.txt"], "message": "c2"})
        self.assertEqual(self.git("status", "--porcelain").strip(), "")
        self.undo()
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.head)
        self.assertEqual(self.read("new.txt"), "brand new\n")  # コミットを戻しても、ファイルは消えない
        self.assertEqual(self.read("tracked.txt"), "edited\n")
        self.assertIn("?? new.txt", self.git("status", "--porcelain"))

    def test_commit_undo_restores_the_staged_index_and_redo_replays_it(self):
        self.write("tracked.txt", "staged edit\n")
        self.git("add", "tracked.txt")

        self.do("/api/wip-commit", {"paths": ["tracked.txt"], "message": "staged change"})
        self.assertEqual(self.git("status", "--porcelain").strip(), "")

        self.undo()
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.head)
        self.assertEqual(self.git("diff", "--cached", "--name-only").strip(), "tracked.txt")
        self.assertEqual(self.git("status", "--porcelain").strip(), "M  tracked.txt")

        self.redo()
        self.assertEqual(self.git("status", "--porcelain").strip(), "")

    def test_undo_refuses_to_overwrite_an_index_changed_after_the_operation(self):
        self.write("tracked.txt", "commit this\n")
        self.do("/api/wip-commit", {"paths": ["tracked.txt"], "message": "commit"})
        self.write("tracked.txt", "different staged content\n")
        self.git("add", "tracked.txt")

        with self.assertRaises(UserError) as ctx:
            self.undo()
        self.assertEqual(ctx.exception.key, "undo_state_changed")
        self.assertEqual(self.git("diff", "--cached", "--name-only").strip(), "tracked.txt")

    def test_hard_reset_undo_restores_modified_tracked_files(self):
        second = self.commit_file("second.txt", "two\n", "second")
        self.write("tracked.txt", "staged edit\n")
        self.git("add", "tracked.txt")
        self.write("second.txt", "unstaged edit\n")
        self.write("scratch.txt", "untracked\n")

        self.do("/api/reset", {"hash": self.head, "mode": "hard"})
        self.assertFalse(self.exists("second.txt"))
        self.assertEqual(self.read("tracked.txt"), "initial\n")

        self.undo()
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), second)
        self.assertEqual(self.read("tracked.txt"), "staged edit\n")
        self.assertEqual(self.read("second.txt"), "unstaged edit\n")
        self.assertEqual(self.read("scratch.txt"), "untracked\n")  # 管理外ファイルには触れない
        self.assertEqual(self.git("diff", "--cached", "--name-only").strip(), "tracked.txt")
        self.assertEqual(self.git("status", "--porcelain").rstrip(), " M second.txt\nM  tracked.txt\n?? scratch.txt")

        self.redo()
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.head)
        self.assertFalse(self.exists("second.txt"))
        self.assertEqual(self.read("scratch.txt"), "untracked\n")
        self.assertEqual(self.git("status", "--porcelain").strip(), "?? scratch.txt")

    def test_untracked_files_are_neither_restored_nor_stored(self):
        self.write("scratch.txt", "precious and unique 8c1f\n")
        self.do("/api/discard", {"paths": ["scratch.txt"]})
        self.assertFalse(self.exists("scratch.txt"))
        self.assertEqual(engine._load()["entries"], [])  # 管理外ファイルだけの変化は履歴に積まない (戻せない)

    def test_snapshot_does_not_store_untracked_content(self):
        self.write("junk.bin", "untracked blob content 77ab\n")
        blob = subprocess.check_output(["git", "-C", self.repo, "hash-object", "junk.bin"], text=True).strip()
        self.write("tracked.txt", "edit\n")
        self.do("/api/discard", {"paths": ["tracked.txt"]})
        missing = subprocess.run(["git", "-C", self.repo, "cat-file", "-e", blob], check=False).returncode != 0
        self.assertTrue(missing)  # 管理外ファイルの blob は .git に書かれない
        entry = engine._load()["entries"][0]
        for w in entry["wt"]:
            self.assertEqual(sorted(w), ["protect", "tree"])  # index も管理外の名前の一覧も持たない
            self.assertEqual(w["protect"], [])

    def test_checkout_branch_undo_returns_to_previous_branch(self):
        self.do("/api/branch", {"hash": self.head, "name": "other"})
        self.do("/api/checkout", {"branch": "other"})
        self.assertEqual(self.git("symbolic-ref", "--short", "HEAD").strip(), "other")
        self.undo()
        self.assertEqual(self.git("symbolic-ref", "--short", "HEAD").strip(), "main")

    def test_stash_push_and_drop_undo(self):
        self.write("tracked.txt", "wip\n")
        self.do("/api/stash-push", {})
        self.assertEqual(self.read("tracked.txt"), "initial\n")
        stash = self.git("rev-parse", "refs/stash").strip()
        self.undo()
        self.assertEqual(self.read("tracked.txt"), "wip\n")
        self.assertEqual(self.git("stash", "list").strip(), "")
        self.redo()
        self.assertEqual(self.git("rev-parse", "refs/stash").strip(), stash)

        self.do("/api/stash", {"hash": stash, "op": "drop"})
        self.assertEqual(self.git("stash", "list").strip(), "")
        self.undo()
        self.assertEqual(self.git("rev-parse", "refs/stash").strip(), stash)  # drop したstashも一覧ごと戻る

    def test_stash_push_undo_brings_back_untracked_files(self):
        self.write("tracked.txt", "wip\n")
        self.write("notes.txt", "untracked note\n")
        self.do("/api/stash-push", {})  # 管理外ファイルもstashに入り、作業ツリーから消える
        self.assertFalse(self.exists("notes.txt"))
        self.undo()
        self.assertEqual(self.read("notes.txt"), "untracked note\n")  # stashの中にしか無い状態にしない
        self.assertEqual(self.read("tracked.txt"), "wip\n")
        self.redo()
        self.assertFalse(self.exists("notes.txt"))
        self.assertEqual(self.read("tracked.txt"), "initial\n")

    # ---- 途中停止 (競合)

    def make_conflict(self):
        self.git("checkout", "-q", "-b", "side")
        self.commit_file("tracked.txt", "side\n", "side change")
        self.git("checkout", "-q", "main")
        self.commit_file("tracked.txt", "main\n", "main change")
        return self.git("rev-parse", "side").strip()

    def test_clean_merge_undo(self):
        self.git("checkout", "-q", "-b", "side")
        side = self.commit_file("side.txt", "s\n", "side")
        self.git("checkout", "-q", "main")
        main = self.commit_file("main.txt", "m\n", "main")
        self.do("/api/merge", {"hash": side, "no_ff": True})
        self.assertNotEqual(self.git("rev-parse", "HEAD").strip(), main)
        self.undo()
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), main)
        self.assertFalse(self.exists("side.txt"))

    def test_conflicting_merge_is_one_entry_until_it_finishes(self):
        side = self.make_conflict()
        main = self.git("rev-parse", "HEAD").strip()
        try:
            self.do("/api/merge", {"hash": side})
        except ValueError:
            pass
        self.assertTrue(engine.in_progress())
        h = engine._load()
        self.assertEqual(h["entries"], [])          # 途中は履歴に積まない
        self.assertIsNotNone(h["pending"])
        with self.assertRaises(UserError):          # 途中では undo できない
            self.undo()

        self.do("/api/abort", {})                    # 中断すれば元の状態なので、履歴は空のまま
        h = engine._load()
        self.assertEqual((h["entries"], h["pending"]), ([], None))
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), main)

    def test_resolved_merge_becomes_single_undoable_entry(self):
        side = self.make_conflict()
        main = self.git("rev-parse", "HEAD").strip()
        try:
            self.do("/api/merge", {"hash": side})
        except ValueError:
            pass
        self.write("tracked.txt", "resolved\n")
        self.do("/api/wip-commit", {"paths": ["tracked.txt"], "message": "merge side"})
        h = engine._load()
        self.assertEqual([e["op"] for e in h["entries"]], ["merge"])  # 最初の操作の名前で1件にまとまる
        self.undo()
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), main)
        self.assertEqual(self.read("tracked.txt"), "main\n")

    def test_undo_keeps_untracked_file_added_by_merge_commit(self):
        side = self.make_conflict()
        main = self.git("rev-parse", "HEAD").strip()
        try:
            self.do("/api/merge", {"hash": side})
        except ValueError:
            pass
        self.write("tracked.txt", "resolved\n")
        self.write("extra.txt", "untracked\n")  # マージの途中で作った管理外ファイルを、マージコミットに入れる
        self.do("/api/wip-commit", {"paths": ["tracked.txt", "extra.txt"], "message": "merge side"})
        self.assertIn("extra.txt", self.git("ls-tree", "-r", "--name-only", "HEAD"))
        self.undo()
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), main)
        self.assertEqual(self.read("tracked.txt"), "main\n")
        self.assertEqual(self.read("extra.txt"), "untracked\n")  # 管理外に戻るだけで、消さない
        self.redo()
        self.assertIn("extra.txt", self.git("ls-tree", "-r", "--name-only", "HEAD"))  # やり直しでは、またコミットに入る
        self.assertEqual(self.read("extra.txt"), "untracked\n")

    def start_external_rebase_conflict(self):
        """コマンドラインから始めたリベースが、競合で止まっている状態にする (このツール自身のリベースは競合で自動中止する)。"""
        self.git("checkout", "-q", "-b", "topic")
        self.commit_file("tracked.txt", "topic side\n", "topic change")
        self.git("checkout", "-q", "main")
        target = self.commit_file("tracked.txt", "main side\n", "main change")
        self.git("checkout", "-q", "topic")
        subprocess.run(["git", "-C", self.repo, "rebase", target], capture_output=True, check=False)
        self.assertTrue(os.path.isdir(os.path.join(self.repo, ".git", "rebase-merge")))

    def test_continue_operation_finishes_a_rebase_stopped_by_conflict(self):
        from git_graph.engine import integrate
        self.start_external_rebase_conflict()
        with self.assertRaises(UserError):
            integrate.continue_operation()  # 競合が残っている間は続行できない
        self.write("tracked.txt", "hand merged\n")
        integrate.resolve_conflicts("current", ["tracked.txt"])

        result = integrate.continue_operation()

        self.assertEqual(result, {"cmd": "rebase", "done": True, "conflict": False, "head": ""})
        self.assertFalse(os.path.isdir(os.path.join(self.repo, ".git", "rebase-merge")))
        self.assertEqual(self.git("log", "-1", "--format=%s").strip(), "topic change")  # 元のコミットメッセージのまま
        self.assertEqual(self.read("tracked.txt"), "hand merged\n")

    def test_continue_operation_reports_a_conflict_on_the_next_commit(self):
        from git_graph.engine import integrate
        self.commit_file("other.txt", "base\n", "add other")
        self.git("checkout", "-q", "-b", "topic")
        self.commit_file("tracked.txt", "topic 1\n", "topic 1")
        self.commit_file("other.txt", "topic 2\n", "topic 2")
        self.git("checkout", "-q", "main")
        self.commit_file("tracked.txt", "main 1\n", "main 1")
        target = self.commit_file("other.txt", "main 2\n", "main 2")
        self.git("checkout", "-q", "topic")
        subprocess.run(["git", "-C", self.repo, "rebase", target], capture_output=True, check=False)
        self.write("tracked.txt", "resolved 1\n")
        integrate.resolve_conflicts("current", ["tracked.txt"])

        first = integrate.continue_operation()

        self.assertEqual(first, {"cmd": "rebase", "done": False, "conflict": True, "head": ""})  # 2つ目のコミットで、また競合した
        self.assertTrue(os.path.isdir(os.path.join(self.repo, ".git", "rebase-merge")))
        self.write("other.txt", "resolved 2\n")
        integrate.resolve_conflicts("current", ["other.txt"])
        self.assertEqual(integrate.continue_operation(), {"cmd": "rebase", "done": True, "conflict": False, "head": ""})

    def test_continue_operation_requires_a_rebase_in_progress(self):
        from git_graph.engine import integrate
        with self.assertRaises(UserError):
            integrate.continue_operation()

    # ---- 安全装置

    def test_undo_refused_when_ref_moved_by_someone_else(self):
        self.do("/api/branch", {"hash": self.head, "name": "feature"})
        second = self.commit_file("x.txt", "x\n", "x")
        self.git("branch", "-f", "feature", second)  # このアプリの外で動かされた
        with self.assertRaises(UserError) as ctx:
            self.undo()
        self.assertEqual(ctx.exception.key, "undo_state_changed")
        self.assertEqual(self.git("rev-parse", "feature").strip(), second)  # 何も壊していない

    def test_worktree_edit_after_operation_needs_force_and_can_be_redone(self):
        self.write("tracked.txt", "edit1\n")
        self.do("/api/discard", {"paths": ["tracked.txt"]})
        self.write("tracked.txt", "edit2\n")  # discard のあとに、また編集した
        r = self.undo()
        self.assertTrue(r["worktree_changed"])
        self.assertEqual(self.read("tracked.txt"), "edit2\n")  # 確認なしでは上書きしない
        r = self.undo(force=True)
        self.assertTrue(r["ok"])
        self.assertEqual(self.read("tracked.txt"), "edit1\n")
        self.assertTrue(self.redo()["ok"])               # 上書きされた edit2 は、やり直しで戻る
        self.assertEqual(self.read("tracked.txt"), "edit2\n")
        self.assertTrue(self.undo()["ok"])               # 元に戻す先は、この状態の前 (edit1) のまま
        self.assertEqual(self.read("tracked.txt"), "edit1\n")

    def test_nothing_is_written_to_git_dir(self):
        """退避は一時ディレクトリに書く: .git/objects にも refs にも何も残さない。"""
        self.write("tracked.txt", "modified content unique 91cf\n")
        blob = subprocess.check_output(["git", "-C", self.repo, "hash-object", "tracked.txt"], text=True).strip()
        self.do("/api/discard", {"paths": ["tracked.txt"]})
        self.assertEqual(self.read("tracked.txt"), "initial\n")
        self.assertNotEqual(subprocess.run(["git", "-C", self.repo, "cat-file", "-e", blob], check=False).returncode, 0)  # .git には無い
        self.assertTrue(self.undo()["ok"])                     # それでも元に戻せる (一時ディレクトリから読む)
        self.assertEqual(self.read("tracked.txt"), "modified content unique 91cf\n")
        self.assertTrue(self.redo()["ok"])
        self.assertEqual(self.read("tracked.txt"), "initial\n")

    def test_object_env_follows_repository_alternates(self):
        alt = os.path.join(self.repo, ".git", "objects", "info", "alternates")
        os.makedirs(os.path.dirname(alt), exist_ok=True)
        with open(alt, "w", encoding="utf-8") as f:
            f.write("/some/other/objects\n")
        engine.cleanup()
        env = engine._object_env()
        self.assertIn("/some/other/objects", env["GIT_ALTERNATE_OBJECT_DIRECTORIES"].split(os.pathsep))
        self.assertTrue(env["GIT_OBJECT_DIRECTORY"].startswith(tempfile.gettempdir()))
        self.assertEqual(os.path.dirname(env["GIT_OBJECT_DIRECTORY"]), tmpdir.instance_dir())  # インスタンスの一時ディレクトリの中

    def test_no_undo_option_bypasses_recording(self):
        class Opts:
            no_undo = True
        saved, state.OPTS = getattr(state, "OPTS", None), Opts()
        try:
            self.do("/api/branch", {"hash": self.head, "name": "plain"})
        finally:
            state.OPTS = saved
        self.assertTrue(self.ref_exists("refs/heads/plain"))
        self.assertEqual(engine._load()["entries"], [])

    def test_undo_redo_buttons_are_disabled_when_nothing_to_do(self):
        hist = ROUTES[("GET", "/api/undo-history")]
        res = hist({})
        self.assertEqual((res["can_undo"], res["can_redo"]), (False, False))  # 履歴が空
        self.do("/api/branch", {"hash": self.head, "name": "x"})
        res = hist({})
        self.assertEqual((res["can_undo"], res["can_redo"]), (True, False))   # 戻す先だけある
        self.undo()
        res = hist({})
        self.assertEqual((res["can_undo"], res["can_redo"]), (False, True))   # やり直す先だけある

    def test_buttons_disabled_with_no_undo_and_read_only(self):
        hist = ROUTES[("GET", "/api/undo-history")]
        self.do("/api/branch", {"hash": self.head, "name": "x"})
        state.WRITABLE = False
        self.assertFalse(hist({})["can_undo"])
        state.WRITABLE = True

        class Opts:
            no_undo = True
        saved, state.OPTS = getattr(state, "OPTS", None), Opts()
        try:
            res = hist({})
        finally:
            state.OPTS = saved
        self.assertEqual((res["can_undo"], res["can_redo"], res["entries"]), (False, False, []))

    def test_history_is_memory_only_and_cleanup_removes_scratch_dir(self):
        self.write("tracked.txt", "edit\n")
        self.do("/api/discard", {"paths": ["tracked.txt"]})
        scratch = engine._SCRATCH[self.repo][0]
        self.assertTrue(os.path.isdir(scratch))
        self.assertFalse(os.path.exists(os.path.join(self.repo, ".git", "git_graph_undo.json")))  # ファイルには保存しない
        engine.cleanup()  # 起動時・終了時
        self.assertFalse(os.path.exists(scratch))
        self.assertEqual(engine._load()["entries"], [])
        with self.assertRaises(UserError):
            self.undo()

    def test_history_is_limited(self):
        for i in range(engine.HIST_LIMIT + 5):
            self.do("/api/tag", {"hash": self.head, "name": f"t{i}"})
        self.assertEqual(len(engine._load()["entries"]), engine.HIST_LIMIT)

    def test_history_api_lists_entries_newest_first(self):
        self.do("/api/branch", {"hash": self.head, "name": "one"})
        self.do("/api/tag", {"hash": self.head, "name": "two"})
        self.undo()
        res = ROUTES[("GET", "/api/undo-history")]({})
        self.assertEqual([e["done"] for e in res["entries"]], [False, True])
        self.assertTrue(res["can_undo"])
        self.assertTrue(res["can_redo"])
        self.assertIn("one", res["next_undo"])
        self.assertIn("two", res["next_redo"])

    def test_recording_failure_never_blocks_the_operation(self):
        original = engine.take
        engine.take = lambda with_worktree: (_ for _ in ()).throw(RuntimeError("boom"))
        try:
            self.do("/api/branch", {"hash": self.head, "name": "still-works"})
        finally:
            engine.take = original
        self.assertTrue(self.ref_exists("refs/heads/still-works"))

    def test_remote_add_undo_removes_config_and_tracking_refs(self):
        with tempfile.TemporaryDirectory() as other:
            subprocess.check_call(["git", "clone", "-q", self.repo, other])
            self.do("/api/remote-add", {"name": "up", "url": other, "fetch": True})
            self.assertIn("up", self.git("remote").split())
            self.undo()
            self.assertNotIn("up", self.git("remote").split())
            self.redo()
            self.assertIn("up", self.git("remote").split())
            self.assertTrue(self.ref_exists("refs/remotes/up/main"))


class EngineOperationTests(EngineTests):
    """engine の操作 (git_graph.engine.refs / worktree) を、HTTP を通さずに直接呼ぶ。"""

    def entries(self):
        return engine._load()["entries"]

    def test_operation_records_itself_and_can_be_undone(self):
        from git_graph.engine import refs
        result = refs.create_branch(self.head, "feature")

        self.assertEqual(result, {"name": "feature", "checked_out": False, "stashed": None})
        self.assertEqual([(e["op"], e["detail"]) for e in self.entries()], [("branch", "feature")])
        self.assertTrue(self.undo()["ok"])
        self.assertEqual(self.git("branch", "--list", "feature").strip(), "")

    def test_operation_detail_uses_short_hash(self):
        from git_graph.engine import refs
        second = self.commit_file("two.txt", "two\n", "second")

        refs.reset(self.head, "hard")

        self.assertEqual([e["detail"] for e in self.entries()], [self.head[:7]])
        self.assertNotEqual(self.git("rev-parse", "HEAD").strip(), second)

    def test_nested_operations_are_recorded_as_one_entry(self):
        from git_graph.engine import refs
        saved = dict(engine.OPERATIONS)
        try:
            outer = engine.operation("tag", touches_worktree=False, detail=lambda *_: "outer")(
                lambda: (refs.create_branch(self.head, "inner-branch"), refs.create_tag(self.head, "inner-tag")))
            outer()
        finally:
            engine.OPERATIONS.clear()
            engine.OPERATIONS.update(saved)

        self.assertEqual([(e["op"], e["detail"]) for e in self.entries()], [("tag", "outer")])
        self.assertTrue(self.undo()["ok"])  # 1回の取り消しで両方戻る
        self.assertEqual(self.git("branch", "--list", "inner-branch").strip(), "")
        self.assertEqual(self.git("tag", "--list", "inner-tag").strip(), "")

    def test_failed_operation_still_raises_and_records_partial_changes_only_when_something_changed(self):
        from git_graph.engine import refs
        with self.assertRaises(UserError):
            refs.create_branch(self.head, "bad name with spaces")
        self.assertEqual(self.entries(), [])

    def test_operation_without_label_is_rejected(self):
        with self.assertRaises(ValueError):
            engine.operation("no_such_operation", touches_worktree=False)(lambda: None)

    def test_no_undo_option_runs_the_operation_without_recording(self):
        from git_graph.engine import refs
        class Opts:
            no_undo = True
        saved, state.OPTS = getattr(state, "OPTS", None), Opts()
        try:
            refs.create_tag(self.head, "quiet")
        finally:
            state.OPTS = saved
        self.assertEqual(self.entries(), [])
        self.assertEqual(self.git("tag", "--list", "quiet").strip(), "quiet")

    def test_commit_operation_commits_checked_files_and_records_history(self):
        from git_graph.engine import commit
        self.write("a.txt", "a\n")
        self.write("b.txt", "b\n")

        result = commit.commit("add a", ["a.txt"])

        self.assertEqual(result["amend"], False)
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["hash"], self.git("rev-parse", "HEAD").strip())
        self.assertEqual(self.git("show", "--name-only", "--format=", "HEAD").strip(), "a.txt")
        self.assertEqual([e["op"] for e in self.entries()], ["commit"])
        self.assertTrue(self.undo()["ok"])
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.head)

    def test_commit_operation_to_new_branch_records_branch_name(self):
        from git_graph.engine import commit
        self.write("a.txt", "a\n")

        commit.commit("on feature", ["a.txt"], branch="feature")

        self.assertEqual(self.git("branch", "--show-current").strip(), "feature")
        self.assertEqual([e["detail"] for e in self.entries()], ["feature"])

    def test_commit_operation_amend_reports_dropped_files(self):
        from git_graph.engine import commit
        self.write("one.txt", "1\n")
        self.write("two.txt", "2\n")
        self.git("add", "one.txt", "two.txt")
        self.git("commit", "-q", "-m", "add both")

        result = commit.commit("only one", ["one.txt"], amend=True)  # two.txt はチェックを外す = コミットから外す

        self.assertEqual((result["amend"], result["count"], result["dropped"]), (True, 1, 1))
        self.assertEqual(self.git("show", "--name-only", "--format=", "HEAD").strip(), "one.txt")
        self.assertEqual(self.git("log", "-1", "--format=%s").strip(), "only one")

    def test_commit_operation_validates_before_touching_anything(self):
        from git_graph.engine import commit
        self.write("a.txt", "a\n")
        for kwargs, args in (({}, ("", ["a.txt"])), ({}, ("m", [])), ({}, ("m", "a.txt")), ({"amend": True, "branch": "x"}, ("m", ["a.txt"]))):
            with self.assertRaises(UserError):
                commit.commit(*args, **kwargs)
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.head)
        self.assertEqual(self.entries(), [])

    def make_bare_remote(self):
        bare = tempfile.mkdtemp(prefix="git_graph_test_bare_")
        self.addCleanup(shutil.rmtree, bare, True)
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", bare], check=True)
        return bare

    def clone_of(self, bare):
        path = tempfile.mkdtemp(prefix="git_graph_test_clone_")
        self.addCleanup(shutil.rmtree, path, True)
        subprocess.run(["git", "clone", "-q", bare, path], check=True, capture_output=True)
        for k, v in (("user.name", "Other"), ("user.email", "other@example.com")):
            subprocess.run(["git", "-C", path, "config", k, v], check=True)
        return path

    def test_add_remote_is_recorded_and_undoable(self):
        from git_graph.engine import remote
        bare = self.make_bare_remote()

        result = remote.add_remote("origin", bare, fetch=True)

        self.assertEqual((result["name"], result["fetched"]), ("origin", True))
        self.assertEqual([(e["op"], e["detail"]) for e in self.entries()], [("remote_add", "origin")])
        self.assertTrue(self.undo()["ok"])
        self.assertEqual(self.git("remote").strip(), "")

    def test_add_remote_validates_and_remove_remote_only_removes_registered_names(self):
        from git_graph.engine import remote
        for name, url in (("-bad", "x"), ("ok", ""), ("ok", "ext::sh -c id"), ("ok", "-oops")):
            with self.assertRaises(UserError):
                remote.add_remote(name, url)
        with self.assertRaises(UserError):
            remote.remove_remote("nope")
        self.assertEqual(self.entries(), [])

    def test_push_fetch_and_pull_round_trip_with_a_bare_remote(self):
        from git_graph.engine import remote
        bare = self.make_bare_remote()
        remote.add_remote("origin", bare)

        needs = remote.push()
        self.assertTrue(needs["needs_upstream"])
        pushed = remote.push(set_upstream=True)
        self.assertEqual((pushed["branch"], pushed["remote"], pushed["changed"]), ("main", "origin", True))
        self.assertFalse(remote.push()["changed"])  # もう送るものがない

        other = self.clone_of(bare)
        subprocess.run(["git", "-C", other, "commit", "--allow-empty", "-q", "-m", "from other"], check=True)
        subprocess.run(["git", "-C", other, "push", "-q", "origin", "HEAD:main"], check=True, capture_output=True)

        fetched = remote.fetch()
        self.assertEqual(fetched["changed"], 1)
        pulled = remote.pull()
        self.assertEqual((pulled["branch"], pulled["up"], pulled["updated"]), ("main", "origin/main", True))
        self.assertEqual(self.git("log", "-1", "--format=%s").strip(), "from other")
        self.assertFalse(remote.pull()["updated"])
        ops = [e["op"] for e in self.entries()]
        self.assertIn("fetch", ops)
        self.assertIn("pull", ops)
        self.assertNotIn("push", ops)  # push はリモート側を変えるので記録しない

    def test_pull_conflict_keeps_merge_state_and_reports_it(self):
        from git_graph.engine import remote
        bare = self.make_bare_remote()
        remote.add_remote("origin", bare)
        remote.push(set_upstream=True)
        other = self.clone_of(bare)
        with open(os.path.join(other, "tracked.txt"), "w", encoding="utf-8") as f:
            f.write("remote side\n")
        subprocess.run(["git", "-C", other, "commit", "-aq", "-m", "remote change"], check=True)
        subprocess.run(["git", "-C", other, "push", "-q", "origin", "HEAD:main"], check=True, capture_output=True)
        self.commit_file("tracked.txt", "local side\n", "local change")

        result = remote.pull(mode="merge")

        self.assertTrue(result["conflict"])
        self.assertEqual(result["up"], "origin/main")
        self.assertTrue(os.path.exists(os.path.join(self.repo, ".git", "MERGE_HEAD")))

    def test_push_tag_needs_a_remote_when_ambiguous(self):
        from git_graph.engine import remote
        a, b = self.make_bare_remote(), self.make_bare_remote()
        remote.add_remote("origin", a)
        remote.add_remote("backup", b)
        self.git("tag", "v1")

        ask = remote.push_tag("v1")
        self.assertEqual((ask["needs_remote"], ask["remote"], sorted(ask["remotes"])), (True, "origin", ["backup", "origin"]))
        done = remote.push_tag("v1", remote="backup")

        self.assertEqual((done["remote"], done["up_to_date"]), ("backup", False))
        self.assertEqual(subprocess.run(["git", f"--git-dir={b}", "tag", "--list"],
                                        capture_output=True, text=True, check=False).stdout.strip(), "v1")
        self.assertTrue(remote.push_tag("v1", remote="backup")["up_to_date"])
        with self.assertRaises(UserError):
            remote.push_tag("-x")
        with self.assertRaises(UserError):
            remote.push_tag("missing", remote="origin")

    def test_auth_retry_semantics(self):
        from git_graph.engine.remote import Auth
        auth = Auth({"username": "u", "password": "p"}, "origin", True)
        self.assertTrue(auth.retrying_for("origin"))
        self.assertFalse(auth.retrying_for("backup"))
        self.assertFalse(Auth().retrying_for("origin"))
        self.assertEqual(auth.for_remote("origin"), {"username": "u", "password": "p"})  # 明示された認証情報を優先する

    def patch_for(self, name, content, message):
        """別のコミットとして作って format-patch に出し、元に戻した状態のパッチ (bytes) を返す。"""
        self.commit_file(name, content, message)
        raw = subprocess.run(["git", "-C", self.repo, "format-patch", "-1", "--stdout"], check=True, capture_output=True).stdout
        self.git("reset", "-q", "--hard", "HEAD~1")
        return raw

    def test_apply_patch_changes_the_worktree_only_and_is_recorded(self):
        from git_graph.engine import patch
        original = self.read("tracked.txt")
        raw = self.patch_for("tracked.txt", "patched: a much longer line than the original\n", "to apply")  # 元と同じ長さだと、同じ秒の変更を git の stat が見落とすことがある

        result = patch.apply_patch(raw)

        self.assertEqual(result, {"files": 1})
        self.assertEqual(self.read("tracked.txt"), "patched: a much longer line than the original\n")
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.head)  # コミットもステージもしない
        self.assertEqual(self.git("diff", "--cached", "--name-only").strip(), "")
        self.assertEqual([e["op"] for e in self.entries()], ["patch_apply"])
        self.assertTrue(self.undo()["ok"])
        self.assertEqual(self.read("tracked.txt"), original)

    def test_am_patch_adds_commits_and_a_failure_leaves_nothing_behind(self):
        from git_graph.engine import patch
        raw = self.patch_for("amed.txt", "amed\n", "to am")

        result = patch.am_patch(raw)

        self.assertEqual(result, {"commits": 1})
        self.assertEqual(self.git("log", "-1", "--format=%s").strip(), "to am")
        self.assertEqual([e["op"] for e in self.entries()], ["patch_am"])
        head = self.git("rev-parse", "HEAD").strip()
        with self.assertRaises(ValueError):
            patch.am_patch(raw)  # もう適用済みなので失敗する
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), head)
        self.assertFalse(os.path.exists(os.path.join(self.repo, ".git", "rebase-apply")))

    def test_patch_operations_reject_empty_input_and_am_refuses_during_another_operation(self):
        from git_graph.engine import patch
        for fn in (patch.apply_patch, patch.am_patch):
            with self.assertRaises(UserError):
                fn(b"  \n")
        busy = os.path.join(self.repo, ".git", "rebase-apply")
        os.makedirs(busy)  # 別の rebase / am の途中。am --abort がこれを壊してはいけない
        with self.assertRaises(UserError):
            patch.am_patch(b"From x\n")
        self.assertTrue(os.path.isdir(busy))

    def diverged_branch(self, name="other", content="other side\n"):
        """main から分かれて tracked.txt を変えたブランチを作って、main に戻る。"""
        self.git("checkout", "-q", "-b", name)
        tip = self.commit_file("tracked.txt", content, f"{name} change")
        self.git("checkout", "-q", "main")
        return tip

    def test_merge_reports_updated_uptodate_and_conflict(self):
        from git_graph.engine import integrate
        side = self.diverged_branch("side")
        merged = integrate.merge(side)
        self.assertEqual((merged["hash"], merged["updated"]), (side, True))
        self.assertEqual(self.entries()[-1]["op"], "merge")
        self.assertFalse(integrate.merge(side)["updated"])  # もう取り込み済み

        self.git("reset", "-q", "--hard", self.head)
        self.commit_file("tracked.txt", "main side\n", "main change")
        clash = integrate.merge(side)
        self.assertTrue(clash["conflict"])
        self.assertTrue(os.path.exists(os.path.join(self.repo, ".git", "MERGE_HEAD")))  # マージ途中で止まる
        with self.assertRaises(UserError):
            integrate.merge(side)  # マージ中は、さらにマージできない

    def test_abort_operation_returns_the_aborted_command(self):
        from git_graph.engine import integrate
        side = self.diverged_branch("side")
        self.commit_file("tracked.txt", "main side\n", "main change")
        integrate.merge(side)

        self.assertEqual(integrate.abort_operation(), {"cmd": "merge"})
        self.assertFalse(os.path.exists(os.path.join(self.repo, ".git", "MERGE_HEAD")))
        with self.assertRaises(UserError):
            integrate.abort_operation()

    def test_abort_operation_detects_and_aborts_git_am_not_rebase(self):
        from git_graph.gitstate import is_applying, is_rebasing

        patch_commit = self.commit_file("tracked.txt", "patch side\n", "patch commit")
        patch = subprocess.check_output(
            ["git", "-C", self.repo, "format-patch", "--stdout", "-1", patch_commit]
        )
        self.git("reset", "--hard", self.head)
        current_commit = self.commit_file("tracked.txt", "current side\n", "current commit")
        failed = subprocess.run(
            ["git", "-C", self.repo, "am", "--3way"],
            input=patch, capture_output=True, check=False,
        )

        self.assertNotEqual(failed.returncode, 0)
        self.assertTrue(is_applying())
        self.assertFalse(is_rebasing())
        status = app.api_status({})
        self.assertTrue(status["applying"])
        self.assertFalse(status["rebasing"])
        self.assertTrue(app.api_head({})["merging"])
        from git_graph.pages import render_diff_page
        page = render_diff_page({"path": ["tracked.txt"], "wip": ["conflict"]})
        self.assertIn('id="wipPanel"', page)  # 一覧と中断ボタンは、共通の WIP パネル (wip_panel.js) がブラウザで描く (振る舞いは tests/wip_panel_behavior.js)
        self.assertNotIn('id="cbtn"', page)
        from git_graph.engine.patch import am_patch
        with self.assertRaises(UserError):
            am_patch(patch)
        with self.assertRaises(UserError):
            self.do("/api/wip-commit", {"paths": ["tracked.txt"], "message": "unexpected"})
        self.assertTrue(is_applying())

        result = self.do("/api/abort", {})

        self.assertTrue(result["ok"])
        self.assertIn("git am --abort", result["message"])
        self.assertFalse(is_applying())
        self.assertFalse(is_rebasing())
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), current_commit)
        self.assertEqual(self.read("tracked.txt"), "current side\n")

    def test_resolve_conflicts_takes_one_side_and_rejects_non_conflicts(self):
        from git_graph.engine import integrate
        side = self.diverged_branch("side", "their side\n")
        self.commit_file("tracked.txt", "our side\n", "main change")
        integrate.merge(side)

        with self.assertRaises(UserError):
            integrate.resolve_conflicts("middle", ["tracked.txt"])
        with self.assertRaises(UserError):
            integrate.resolve_conflicts("theirs", ["not-a-conflict.txt"])
        result = integrate.resolve_conflicts("theirs", ["tracked.txt"])

        self.assertEqual(result, {"count": 1, "side": "theirs"})
        self.assertEqual(self.read("tracked.txt"), "their side\n")
        self.assertEqual(self.git("diff", "--name-only", "--diff-filter=U").strip(), "")

    def test_resolve_conflicts_with_current_keeps_working_tree_content(self):
        from git_graph.engine import integrate
        side = self.diverged_branch("side", "their side\n")
        self.commit_file("tracked.txt", "our side\n", "main change")
        integrate.merge(side)
        self.write("tracked.txt", "hand merged\n")  # 手で直した内容

        result = integrate.resolve_conflicts("current", ["tracked.txt"])

        self.assertEqual(result, {"count": 1, "side": "current"})
        self.assertEqual(self.read("tracked.txt"), "hand merged\n")  # 内容は変えない
        self.assertEqual(self.git("diff", "--name-only", "--diff-filter=U").strip(), "")
        self.assertEqual(self.git("show", ":tracked.txt"), "hand merged\n")  # ステージされている

    def test_resolve_conflicts_with_current_treats_deleted_file_as_removal(self):
        from git_graph.engine import integrate
        side = self.diverged_branch("side", "their side\n")
        self.commit_file("tracked.txt", "our side\n", "main change")
        integrate.merge(side)
        os.remove(os.path.join(self.repo, "tracked.txt"))

        result = integrate.resolve_conflicts("current", ["tracked.txt"])

        self.assertEqual(result, {"count": 1, "side": "current"})
        self.assertFalse(self.exists("tracked.txt"))
        self.assertEqual(self.git("diff", "--name-only", "--diff-filter=U").strip(), "")
        self.assertEqual(self.git("ls-files", "--", "tracked.txt").strip(), "")

    def test_cherry_pick_and_revert_report_what_happened(self):
        from git_graph.engine import integrate
        picked = self.diverged_branch("pick", "picked\n")

        result = integrate.cherry_pick(picked)
        self.assertEqual((result["noop"], self.read("tracked.txt")), (False, "picked\n"))
        with self.assertRaises(UserError):
            integrate.cherry_pick(picked)  # 変更が空になる (既に取り込み済み): 中止して元に戻す
        self.assertFalse(os.path.exists(os.path.join(self.repo, ".git", "CHERRY_PICK_HEAD")))

        head = self.git("rev-parse", "HEAD").strip()
        undone = integrate.revert(head)
        self.assertEqual((undone["merge"], self.read("tracked.txt") != "picked\n"), (False, True))
        self.assertEqual([e["op"] for e in self.entries()], ["cherry_pick", "revert"])

    def test_integration_operations_stop_when_a_local_edit_blocks_them(self):
        from git_graph.engine import integrate
        side = self.diverged_branch("side")
        self.write("tracked.txt", "local edit\n")

        blocked = integrate.merge(side)

        self.assertTrue(blocked["blocked"])
        self.assertEqual(self.read("tracked.txt"), "local edit\n")  # 何も壊さない

    def topic_on_old_base(self):
        """base から分かれた topic (2コミット) と、その後に進んだ main を作って topic に切り替える。"""
        base = self.head
        self.git("checkout", "-q", "-b", "topic")
        first = self.commit_file("t1.txt", "one\n", "topic one")
        second = self.commit_file("t2.txt", "two\n", "topic two")
        self.git("checkout", "-q", "main")
        target = self.commit_file("target.txt", "target\n", "target change")
        self.git("checkout", "-q", "topic")
        return base, first, second, target

    def test_rebase_operations_return_facts_and_record_one_entry_each(self):
        from git_graph.engine import rebase
        base, first, second, target = self.topic_on_old_base()

        done = rebase.rebase(target)
        self.assertEqual((done["branch"], done["hash"], done["noop"]), ("topic", target, False))
        self.assertEqual(self.git("rev-parse", "HEAD~2").strip(), target)
        self.assertTrue(rebase.rebase(target)["noop"])  # もう載っている

        self.assertEqual([e["op"] for e in self.entries()], ["rebase"])  # noop は状態が変わらないので記録されない

    def test_rebase_range_returns_moved_tag_count_and_noop_flag(self):
        from git_graph.engine import rebase
        base, first, second, target = self.topic_on_old_base()
        self.git("tag", "mid", first)

        result = rebase.rebase_range(base, target)

        self.assertEqual((result["branch"], result["from"], result["to"], result["noop"], result["moved_tags"]),
                         ("topic", base, target, False, 1))
        self.assertEqual(self.git("rev-parse", "mid^{commit}").strip(), self.git("rev-parse", "HEAD~1").strip())

    def test_rebase_range_ignores_untracked_files_that_nothing_will_overwrite(self):
        from git_graph.engine import rebase
        base, first, second, target = self.topic_on_old_base()
        self.write("scratch.txt", "unrelated\n")  # 付け替えで作られるどのパスとも重ならない管理外ファイル
        os.makedirs(os.path.join(self.repo, "notes"))
        self.write("notes/todo.txt", "unrelated too\n")

        result = rebase.rebase_range(base, target)

        self.assertNotIn("blocked", result)
        self.assertEqual(self.git("rev-parse", "HEAD~2").strip(), target)
        self.assertEqual(self.read("scratch.txt"), "unrelated\n")  # 管理外ファイルはそのまま
        self.assertEqual(self.read("notes/todo.txt"), "unrelated too\n")

    def test_rebase_range_blocks_only_on_untracked_files_it_would_overwrite(self):
        from git_graph.engine import rebase
        base, first, second, target = self.topic_on_old_base()
        self.write("scratch.txt", "unrelated\n")
        self.write("target.txt", "mine\n")  # B (target) が追加するファイルと同名

        blocked = rebase.rebase_range(base, target)

        self.assertTrue(blocked["blocked"])
        self.assertEqual(blocked["untracked"], ["target.txt"])  # scratch.txt は含まれない
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), second)  # まだ何も変わっていない

        done = rebase.rebase_range(base, target, on_conflict="discard")  # 止めているファイルだけ破棄して進む

        self.assertNotIn("blocked", done)
        self.assertEqual(self.read("target.txt"), "target\n")  # B の内容になった (管理外の同名ファイルは破棄された)
        self.assertEqual(self.read("scratch.txt"), "unrelated\n")  # 関係ないファイルは残る
        self.assertEqual(self.git("rev-parse", "HEAD~2").strip(), target)

    def test_rebase_descendants_ignores_unrelated_untracked_files_but_blocks_on_overwritten_ones(self):
        from git_graph.engine import rebase
        base, first, second, target = self.topic_on_old_base()
        self.write("scratch.txt", "unrelated\n")
        self.write("target.txt", "mine\n")
        blocked = rebase.rebase_descendants(base, target)
        self.assertEqual(blocked["untracked"], ["target.txt"])
        os.remove(os.path.join(self.repo, "target.txt"))

        moved = rebase.rebase_descendants(base, target)

        self.assertNotIn("blocked", moved)
        self.assertEqual(self.read("scratch.txt"), "unrelated\n")

    def test_rebase_descendants_blocks_on_files_added_by_other_branches_too(self):
        from git_graph.engine import rebase
        base, first, second, target = self.topic_on_old_base()  # HEAD は topic
        self.git("checkout", "-q", "-b", "side", base)
        self.commit_file("side.txt", "side\n", "side adds a file")
        self.git("checkout", "-q", "topic")  # side.txt は topic では管理外 (side ブランチだけが持つ)
        self.write("side.txt", "mine\n")
        self.write("scratch.txt", "unrelated\n")

        blocked = rebase.rebase_descendants(base, target)

        self.assertEqual(blocked["untracked"], ["side.txt"])  # HEAD 以外のブランチが追加するファイルとの衝突も拾う
        done = rebase.rebase_descendants(base, target, on_conflict="discard")

        self.assertNotIn("blocked", done)
        self.assertEqual(done["branches"], 2)
        self.assertEqual(self.read("scratch.txt"), "unrelated\n")
        self.assertEqual(self.git("rev-parse", "side~1").strip(), target)

    def test_rebase_range_still_blocks_on_edited_tracked_files(self):
        from git_graph.engine import rebase
        base, first, second, target = self.topic_on_old_base()
        self.write("t1.txt", "edited\n")

        blocked = rebase.rebase_range(base, target)

        self.assertEqual(blocked["modified"], ["t1.txt"])

    def test_untracked_file_in_the_way_of_a_directory_is_detected(self):
        from git_graph.engine import rebase
        base = self.head
        self.git("checkout", "-q", "-b", "topic")
        self.commit_file("t1.txt", "one\n", "topic one")
        self.git("checkout", "-q", "main")
        os.makedirs(os.path.join(self.repo, "lib"))
        target = self.commit_file("lib/mod.txt", "target\n", "target adds lib/")
        self.git("checkout", "-q", "topic")
        self.write("lib", "a file where B has a directory\n")  # 管理外のファイル lib と、B のディレクトリ lib/ が衝突する

        blocked = rebase.rebase_range(base, target)

        self.assertEqual(blocked["untracked"], ["lib"])

    def test_rebase_conflict_stops_in_progress_instead_of_aborting(self):
        from git_graph.engine import rebase
        self.git("checkout", "-q", "-b", "topic")
        self.commit_file("tracked.txt", "topic side\n", "topic change")
        self.git("checkout", "-q", "main")
        target = self.commit_file("tracked.txt", "main side\n", "main change")
        self.git("checkout", "-q", "topic")

        result = rebase.rebase(target)

        self.assertEqual((result["conflict"], result["branch"]), (True, "topic"))
        self.assertTrue(os.path.isdir(os.path.join(self.repo, ".git", "rebase-merge")))  # 途中で止まっている
        self.assertEqual(self.git("diff", "--name-only", "--diff-filter=U").strip(), "tracked.txt")

    def test_rebase_range_conflict_is_still_aborted_and_reported_as_an_error(self):
        # タグの付け替えなど、リベースのあとの後処理が要る操作は、途中で止められないので、競合したら中止して元に戻す
        from git_graph.engine import rebase
        base = self.head
        self.git("checkout", "-q", "-b", "topic")
        self.commit_file("tracked.txt", "topic side\n", "topic change")
        before = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", "main")
        target = self.commit_file("tracked.txt", "main side\n", "main change")
        self.git("checkout", "-q", "topic")

        with self.assertRaises(UserError):
            rebase.rebase_range(base, target)

        self.assertEqual(self.git("rev-parse", "HEAD").strip(), before)
        self.assertFalse(os.path.isdir(os.path.join(self.repo, ".git", "rebase-merge")))

    def test_rebase_descendants_and_equivalent_noop_results(self):
        from git_graph.engine import rebase
        base, first, second, target = self.topic_on_old_base()

        same = rebase.rebase_descendants(base, base)
        self.assertEqual((same["noop"], same["branches"], same["moved_tags"]), (True, 0, 0))
        moved = rebase.rebase_descendants(base, target)
        self.assertEqual((moved["noop"], moved["branches"]), (False, 1))

        self.assertTrue(rebase.rebase_equivalent(second, second)["noop"])

    def test_rebase_operations_refuse_detached_head_and_missing_worktree(self):
        from git_graph.engine import rebase
        base, first, second, target = self.topic_on_old_base()
        self.git("checkout", "-q", "--detach")
        for call in (lambda: rebase.rebase(target), lambda: rebase.rebase_range(base, target),
                     lambda: rebase.rebase_descendants(base, target), lambda: rebase.rebase_equivalent(second, target)):
            with self.assertRaises(UserError):
                call()

    def todo_for(self, hashes, actions, messages=None):
        return [{"action": a, "hash": h, "message": (messages or {}).get(h, "")} for h, a in zip(hashes, actions)]

    def test_rebase_todo_lists_commits_and_interactive_rebase_squashes_and_rewords(self):
        from git_graph.engine import rebase
        base, first, second, target = self.topic_on_old_base()
        third = self.commit_file("t3.txt", "three\n", "topic three")

        listing = rebase.rebase_todo(base)
        self.assertEqual((listing["branch"], [c["hash"] for c in listing["commits"]]), ("topic", [first, second, third]))

        todo = self.todo_for([first, second, third], ["pick", "squash", "reword"], {third: "reworded three"})
        result = rebase.rebase_interactive(base, todo)

        self.assertEqual((result["branch"], result["noop"], result["counts"]), ("topic", False, {"pick": 1, "squash": 1, "reword": 1}))
        self.assertEqual(self.git("log", "--format=%s", f"{base}..HEAD").split("\n")[:2], ["reworded three", "topic one"])
        self.assertEqual(self.git("rev-list", "--count", f"{base}..HEAD").strip(), "2")
        self.assertEqual([(e["op"], e["detail"]) for e in self.entries()], [("rebase_i", base[:7])])

    def test_interactive_rebase_validates_the_todo_before_running_git(self):
        from git_graph.engine import rebase
        base, first, second, target = self.topic_on_old_base()
        head = self.git("rev-parse", "HEAD").strip()
        bad_todos = [
            [],
            "pick",
            [{"action": "pick", "hash": "abc"}],
            self.todo_for([first, second], ["pick", "explode"]),
            self.todo_for([first, second], ["pick", "reword"]),            # reword はメッセージ必須
            self.todo_for([first], ["pick"]),                              # 対象のコミットが足りない
            self.todo_for([first, second], ["squash", "pick"]),            # 先頭は squash / fixup にできない
        ]
        for todo in bad_todos:
            with self.assertRaises(UserError):
                rebase.rebase_interactive(base, todo)
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), head)
        self.assertEqual(self.entries(), [])

    def msgs_dir(self):
        return os.path.join(self.repo, ".git", "git_graph_rebase")

    def test_interactive_rebase_reports_noop_and_stops_on_conflict(self):
        from git_graph.engine import integrate, rebase
        base, first, second, target = self.topic_on_old_base()
        same = rebase.rebase_interactive(base, self.todo_for([first, second], ["pick", "pick"]))
        self.assertTrue(same["noop"])

        self.git("checkout", "-q", "-b", "clash", base)
        a = self.commit_file("tracked.txt", "first edit\n", "edit 1")
        b = self.commit_file("tracked.txt", "second edit\n", "edit 2")
        before = self.git("rev-parse", "HEAD").strip()

        result = rebase.rebase_interactive(base, self.todo_for([b, a], ["pick", "pick"]))  # 順序を入れ替えると競合する

        self.assertEqual((result["conflict"], result["branch"]), (True, "clash"))  # 自動で中止せず、止める
        self.assertTrue(os.path.isdir(os.path.join(self.repo, ".git", "rebase-merge")))
        self.assertEqual(self.git("diff", "--name-only", "--diff-filter=U").strip(), "tracked.txt")
        integrate.abort_operation()  # 中断すれば、元に戻る
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), before)
        self.assertFalse(os.path.isdir(os.path.join(self.repo, ".git", "rebase-merge")))
        self.assertFalse(os.path.isdir(self.msgs_dir()))

    def test_interactive_rebase_reword_survives_a_conflict_and_continue(self):
        from git_graph.engine import integrate, rebase
        base, first, second, target = self.topic_on_old_base()
        self.git("checkout", "-q", "-b", "clash", base)
        a = self.commit_file("tracked.txt", "first edit\n", "edit 1")
        b = self.commit_file("tracked.txt", "second edit\n", "edit 2")

        result = rebase.rebase_interactive(
            base, self.todo_for([b, a], ["reword", "pick"], {b: "reworded edit 2"}))
        self.assertTrue(result["conflict"])
        self.assertTrue(os.path.isdir(self.msgs_dir()))  # reword 用のメッセージファイルは、止めている間は残す

        self.write("tracked.txt", "resolved b\n")
        integrate.resolve_conflicts("current", ["tracked.txt"])
        again = integrate.continue_operation()  # b のあとの reword (exec) を通って、a で、また競合する
        self.assertEqual(again, {"cmd": "rebase", "done": False, "conflict": True, "head": ""})
        self.assertEqual(self.git("log", "-1", "--format=%s", "HEAD").strip(), "reworded edit 2")

        self.write("tracked.txt", "resolved a\n")
        integrate.resolve_conflicts("current", ["tracked.txt"])
        done = integrate.continue_operation()

        self.assertEqual(done, {"cmd": "rebase", "done": True, "conflict": False, "head": ""})
        self.assertEqual(self.git("log", "--format=%s", "-2").split("\n")[:2], ["edit 1", "reworded edit 2"])
        self.assertFalse(os.path.isdir(self.msgs_dir()))  # 終わったら消す

    def test_interactive_rebase_edit_stops_so_the_commit_can_be_amended_then_continued(self):
        from git_graph.engine import commit, integrate, rebase
        base, first, second, target = self.topic_on_old_base()

        result = rebase.rebase_interactive(base, self.todo_for([first, second], ["edit", "pick"]))

        self.assertEqual((result["stopped"], result["branch"]), (True, "topic"))  # 競合ではなく、edit のコミットで止まる
        self.assertNotIn("conflict", result)
        self.assertTrue(os.path.isdir(os.path.join(self.repo, ".git", "rebase-merge")))
        self.assertEqual(self.git("diff", "--name-only", "--diff-filter=U").strip(), "")
        self.assertEqual(self.git("log", "-1", "--format=%s").strip(), "topic one")  # HEAD は edit のコミット
        self.write("t1.txt", "one, fixed\n")
        commit.commit("topic one (fixed)", ["t1.txt"], amend=True)  # 止まっているコミットを amend できる

        done = integrate.continue_operation()

        self.assertEqual(done, {"cmd": "rebase", "done": True, "conflict": False, "head": ""})
        self.assertFalse(os.path.isdir(os.path.join(self.repo, ".git", "rebase-merge")))
        self.assertEqual(self.git("log", "--format=%s", "-2").split("\n")[:2], ["topic two", "topic one (fixed)"])
        self.assertEqual(self.git("show", "HEAD~1:t1.txt"), "one, fixed\n")
        self.assertEqual(self.read("t2.txt"), "two\n")

    def test_continue_stops_again_at_the_next_edit_commit(self):
        from git_graph.engine import integrate, rebase
        base, first, second, target = self.topic_on_old_base()
        self.assertTrue(rebase.rebase_interactive(base, self.todo_for([first, second], ["edit", "edit"]))["stopped"])

        again = integrate.continue_operation()

        self.assertEqual((again["done"], again["conflict"]), (False, False))
        self.assertEqual(again["head"], self.git("rev-parse", "--short", "HEAD").strip())
        self.assertEqual(self.git("log", "-1", "--format=%s").strip(), "topic two")
        self.assertEqual(integrate.continue_operation()["done"], True)

    def test_amend_is_still_refused_while_a_rebase_has_conflicts(self):
        from git_graph.engine import commit
        self.start_external_rebase_conflict()
        with self.assertRaises(UserError):
            commit.commit("x", [], amend=True)

    def cli_git(self, *args):
        """アプリの外 (コマンドライン) で git を実行する。エディタは開かない。"""
        env = dict(os.environ, GIT_EDITOR="true")
        r = subprocess.run(["git", "-C", self.repo, *args], capture_output=True, text=True, env=env, check=False)
        return r.stdout + r.stderr

    def stopped_reword_rebase(self):
        """アプリで始めた対話的リベース (reword 付き) を、競合で止めた状態にする。戻り値: 始める前の HEAD。"""
        base, first, second, target = self.topic_on_old_base()
        self.git("checkout", "-q", "-b", "clash", base)
        a = self.commit_file("tracked.txt", "first edit\n", "edit 1")
        b = self.commit_file("tracked.txt", "second edit\n", "edit 2")
        orig = self.git("rev-parse", "HEAD").strip()
        r = self.do("/api/rebase-i", {"hash": base, "todo": self.todo_for([b, a], ["reword", "pick"], {b: "reworded edit 2"})})
        self.assertTrue(r["conflict"])
        return orig

    def test_rebase_finished_on_the_command_line_becomes_one_undoable_entry(self):
        from git_graph.engine import api_undo_history
        orig = self.stopped_reword_rebase()
        for i in range(2):  # コマンドラインで、解決して続行する (reword は、アプリが置いたメッセージファイルで効く)
            self.write("tracked.txt", f"cli resolved {i}\n")
            self.cli_git("add", "tracked.txt")
            self.cli_git("rebase", "--continue")
        self.assertFalse(os.path.isdir(os.path.join(self.repo, ".git", "rebase-merge")))
        self.assertEqual(self.git("log", "--format=%s", "-2").split("\n")[:2], ["edit 1", "reworded edit 2"])

        history = api_undo_history({})

        self.assertFalse(history["pending"])  # 「途中」のまま止まらない
        self.assertTrue(history["can_undo"])
        self.assertEqual(len(history["entries"]), 1)
        self.assertFalse(os.path.isdir(self.msgs_dir()))  # reword 用のメッセージファイルも消える
        self.undo()
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), orig)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_rebase_aborted_on_the_command_line_just_clears_the_pending_record(self):
        from git_graph.engine import api_undo_history
        orig = self.stopped_reword_rebase()
        self.cli_git("rebase", "--abort")

        history = api_undo_history({})

        self.assertEqual((history["pending"], history["can_undo"], len(history["entries"])), (False, False, 0))
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), orig)
        self.assertFalse(os.path.isdir(self.msgs_dir()))

    def test_merge_committed_on_the_command_line_can_be_undone(self):
        side = self.make_conflict()
        main = self.git("rev-parse", "HEAD").strip()
        self.assertTrue(self.do("/api/merge", {"hash": side})["conflict"])
        self.write("tracked.txt", "resolved on cli\n")
        self.cli_git("add", "tracked.txt")
        self.cli_git("commit", "-q", "-m", "merge on cli")

        self.do("/api/branch", {"hash": self.head, "name": "after-cli"})  # 次の操作の前に、片付けられる

        from git_graph.engine import api_undo_history
        entries = api_undo_history({})["entries"]
        self.assertEqual(len(entries), 2)  # マージ + ブランチ作成
        self.undo()  # ブランチ作成
        self.undo()  # マージ
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), main)

    def test_status_refresh_settles_an_operation_finished_on_the_command_line(self):
        orig = self.stopped_reword_rebase()
        for i in range(2):
            self.write("tracked.txt", f"cli resolved {i}\n")
            self.cli_git("add", "tracked.txt")
            self.cli_git("rebase", "--continue")
        self.assertTrue(engine._load()["pending"])  # アプリはまだ「途中」のつもり

        ROUTES[("GET", "/api/status")]({})  # WIP を更新しただけで、片付く

        hist = engine._load()
        self.assertIsNone(hist["pending"])
        self.assertEqual(len(hist["entries"]), 1)
        self.assertFalse(os.path.isdir(self.msgs_dir()))
        self.undo()
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), orig)

    def test_undo_is_disabled_while_an_operation_started_on_the_command_line_is_in_progress(self):
        from git_graph.engine import api_undo_history
        self.do("/api/branch", {"hash": self.head, "name": "earlier"})  # 履歴を1件作っておく
        side = self.make_conflict()
        self.assertTrue(api_undo_history({})["can_undo"])
        subprocess.run(["git", "-C", self.repo, "merge", side], capture_output=True, check=False)  # コマンドラインで始めて、競合で止まる

        history = api_undo_history({})

        self.assertTrue(history["pending"])  # アプリが記録していない途中の操作でも、元に戻せない
        self.assertEqual((history["can_undo"], history["can_redo"]), (False, False))
        self.cli_git("merge", "--abort")
        self.assertTrue(api_undo_history({})["can_undo"])

    def conflicting_stash(self, with_new_file=False):
        """tracked.txt を変えた stash を作り、HEAD 側でも tracked.txt を変えて、stash の適用が競合する状態にする。"""
        self.write("tracked.txt", "stashed edit\n")
        if with_new_file:
            self.write("brand-new.txt", "new in stash\n")
            self.git("add", "brand-new.txt")
        self.git("stash", "push", "-q", "--include-untracked" if not with_new_file else "--keep-index")
        if with_new_file:
            self.git("reset", "-q", "--hard", "HEAD")
        self.commit_file("tracked.txt", "head side edit\n", "head change")
        return self.git("rev-parse", "stash@{0}").strip()

    def test_stash_pop_conflict_can_be_aborted_back_to_the_state_before(self):
        from git_graph.engine import integrate, worktree
        from git_graph.gitstate import stash_conflict_state
        stash = self.conflicting_stash()
        before_head = self.git("rev-parse", "HEAD").strip()

        with self.assertRaises(ValueError):
            worktree.stash_apply(stash, "pop")

        self.assertEqual(stash_conflict_state()["stash"], stash)  # 競合が残っていて、中断できる状態
        self.assertIn("<<<<<<<", self.read("tracked.txt"))
        self.assertEqual(self.git("stash", "list", "--format=%H").strip(), stash)  # pop が競合したので stash は残っている

        result = integrate.abort_operation()

        self.assertEqual(result, {"cmd": "stash"})
        self.assertEqual(self.read("tracked.txt"), "head side edit\n")  # HEAD の内容に戻っている
        self.assertEqual(self.git("status", "--porcelain").strip(), "")  # 競合の印も残らない
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), before_head)
        self.assertEqual(self.git("stash", "list", "--format=%H").strip(), stash)  # stash はそのまま
        self.assertIsNone(stash_conflict_state())
        with self.assertRaises(UserError):
            integrate.abort_operation()  # もう中断するものはない

    def test_redo_of_a_conflicting_stash_apply_brings_back_the_conflict_state(self):
        from git_graph.engine import integrate, worktree
        from git_graph.gitstate import stash_conflict_state
        stash = self.conflicting_stash()
        with self.assertRaises(ValueError):
            worktree.stash_apply(stash, "apply")
        conflicted = self.git("ls-files", "-u")
        self.assertIn("tracked.txt", conflicted)

        self.assertTrue(self.undo()["ok"])
        self.assertEqual(self.git("status", "--porcelain").strip(), "")  # 適用前に戻った
        self.assertEqual(self.read("tracked.txt"), "head side edit\n")

        self.assertTrue(self.redo()["ok"])

        self.assertEqual(self.git("ls-files", "-u"), conflicted)  # 競合の状態 (base / ours / theirs) が同じに戻る
        self.assertEqual(self.git("status", "--porcelain").strip(), "UU tracked.txt")  # M ではなく競合
        self.assertIn("<<<<<<<", self.read("tracked.txt"))
        self.assertEqual(stash_conflict_state()["stash"], stash)  # WIP の「中断」も使える
        integrate.abort_operation()
        self.assertEqual(self.git("status", "--porcelain").strip(), "")

    def stash_with_new_file(self):
        self.write("brand-new.txt", "new in stash\n")
        self.git("add", "brand-new.txt")
        self.write("tracked.txt", "edit\n")
        self.git("stash", "push", "-q")
        return self.git("rev-parse", "stash@{0}").strip()

    def test_redo_of_stash_apply_runs_it_again_so_the_staged_new_file_stays_staged(self):
        from git_graph.engine import worktree
        stash = self.stash_with_new_file()
        worktree.stash_apply(stash, "apply")
        applied = self.git("status", "--porcelain")
        self.assertIn("A  brand-new.txt", applied)
        entries = len(engine._load()["entries"])

        self.undo()
        self.assertEqual(self.git("status", "--porcelain").strip(), "")
        self.redo()

        self.assertEqual(self.git("status", "--porcelain"), applied)  # ?? ではなく A (ステージ済み) のまま
        self.assertEqual(len(engine._load()["entries"]), entries)  # 再実行は新しい履歴として積まれない
        self.assertEqual(engine._load()["cursor"], entries)

    def test_redo_of_stash_pop_drops_the_stash_again(self):
        from git_graph.engine import worktree
        stash = self.stash_with_new_file()
        worktree.stash_apply(stash, "pop")
        self.assertEqual(self.git("stash", "list").strip(), "")

        self.undo()
        self.assertEqual(self.git("stash", "list", "--format=%H").strip(), stash)  # stash が戻る
        self.redo()

        self.assertEqual(self.git("stash", "list").strip(), "")
        self.assertIn("A  brand-new.txt", self.git("status", "--porcelain"))

    def test_redo_falls_back_to_the_saved_state_when_running_again_gives_a_different_result(self):
        from git_graph.engine import worktree
        stash = self.conflicting_stash()
        with self.assertRaises(ValueError):
            worktree.stash_apply(stash, "apply")
        conflicted = self.git("ls-files", "-u")
        self.undo()
        original = engine.REPLAYABLE["stash"]
        engine.REPLAYABLE["stash"] = lambda *a, **k: None  # 再実行しても何も起きない (結果が記録と違う) 状況にする
        self.addCleanup(engine.REPLAYABLE.__setitem__, "stash", original)

        self.assertTrue(self.redo()["ok"])

        self.assertEqual(self.git("ls-files", "-u"), conflicted)  # 退避からの復元で、競合の状態まで合わせる
        self.assertIn("<<<<<<<", self.read("tracked.txt"))

    def test_entry_without_replay_info_still_redoes_from_the_saved_state(self):
        from git_graph.engine import worktree
        stash = self.stash_with_new_file()
        worktree.stash_apply(stash, "apply")
        for entry in engine._load()["entries"]:
            entry.pop("replay", None)  # 引数を記録できなかった操作と同じ扱い
        self.undo()
        self.assertTrue(self.redo()["ok"])
        self.assertEqual(self.read("tracked.txt"), "edit\n")

    def test_undo_redo_cycle_of_a_conflicting_stash_apply_is_stable(self):
        from git_graph.engine import worktree
        stash = self.conflicting_stash()
        with self.assertRaises(ValueError):
            worktree.stash_apply(stash, "apply")
        conflicted = self.git("ls-files", "-u")
        for _ in range(2):
            self.assertTrue(self.undo()["ok"])
            self.assertEqual(self.git("ls-files", "-u"), "")  # 元に戻すと競合の印も消える
            self.assertTrue(self.redo()["ok"])
            self.assertEqual(self.git("ls-files", "-u"), conflicted)

    def test_redo_restores_a_modify_delete_conflict_too(self):
        from git_graph.engine import worktree
        self.write("tracked.txt", "stashed edit\n")
        self.git("stash", "push", "-q")
        self.git("rm", "-q", "tracked.txt")
        self.git("commit", "-q", "-m", "delete tracked.txt")  # HEAD 側は削除、stash 側は変更
        stash = self.git("rev-parse", "stash@{0}").strip()
        with self.assertRaises(ValueError):
            worktree.stash_apply(stash, "apply")
        status = self.git("status", "--porcelain").strip()
        self.assertTrue(status.startswith("UD") or status.startswith("DU"), status)

        self.undo()
        self.assertEqual(self.git("status", "--porcelain").strip(), "")
        self.redo()

        self.assertEqual(self.git("status", "--porcelain").strip(), status)

    def test_abort_stash_conflict_removes_files_the_stash_added(self):
        from git_graph.engine import integrate, worktree
        stash = self.conflicting_stash(with_new_file=True)

        with self.assertRaises(ValueError):
            worktree.stash_apply(stash, "apply")
        self.assertTrue(os.path.exists(os.path.join(self.repo, "brand-new.txt")))  # stash が作ったファイル

        integrate.abort_operation()

        self.assertFalse(os.path.exists(os.path.join(self.repo, "brand-new.txt")))
        self.assertEqual(self.git("status", "--porcelain").strip(), "")

    def test_stash_conflict_marker_is_ignored_once_conflicts_are_resolved(self):
        from git_graph.engine import integrate, worktree
        from git_graph.gitstate import stash_conflict_state
        stash = self.conflicting_stash()
        with self.assertRaises(ValueError):
            worktree.stash_apply(stash, "apply")
        integrate.resolve_conflicts("ours", ["tracked.txt"])  # 競合を解決した

        self.assertIsNone(stash_conflict_state())  # 目印が残っていても、未解決の競合がなければ中断の対象にならない
        with self.assertRaises(UserError):
            integrate.abort_operation()

    def test_stash_conflict_marker_is_kept_in_memory_and_writes_no_file(self):
        from git_graph import gitstate
        from git_graph.engine import integrate, worktree
        legacy = gitstate.git_path(gitstate.STASH_MARKER)
        with open(legacy, "w", encoding="utf-8") as f:  # 以前の版が .git に残した目印
            f.write("{}")
        stash = self.conflicting_stash()

        with self.assertRaises(ValueError):
            worktree.stash_apply(stash, "apply")

        self.assertEqual(gitstate.stash_conflict_state(), {"stash": stash, "action": "apply"})
        self.assertFalse(os.path.exists(legacy))  # 古い版の目印は片付く
        self.assertFalse([n for n in os.listdir(os.path.join(self.repo, ".git")) if "git_graph" in n])  # .git に目印のファイルは作らない
        integrate.abort_operation()
        self.assertIsNone(gitstate.stash_conflict_state())  # 中断すると目印も消える

    def test_stash_conflict_marker_is_per_repository_and_ignored_once_resolved(self):
        from git_graph import gitstate
        gitstate.set_stash_marker("a" * 40, "pop")
        self.addCleanup(gitstate.clear_stash_marker)
        self.assertIsNone(gitstate.stash_conflict_state())  # 未解決の競合が無ければ、古い目印として無視する
        old = state.REPO
        state.REPO = os.path.join(self.repo, "other-repo-path")
        try:
            self.assertIsNone(gitstate.stash_conflict_state())
            self.assertNotIn(state.REPO, gitstate._STASH_MARKERS)  # 別のリポジトリの目印は見えない
        finally:
            state.REPO = old

    def test_wip_status_reports_stash_conflict(self):
        from git_graph.engine import worktree
        stash = self.conflicting_stash()
        self.assertFalse(ROUTES[("GET", "/api/status")]({})["stash_conflict"])
        with self.assertRaises(ValueError):
            worktree.stash_apply(stash, "apply")

        self.assertTrue(ROUTES[("GET", "/api/status")]({})["stash_conflict"])

    def sha_of(self, name):
        import hashlib
        with open(os.path.join(self.repo, name), "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()

    def test_save_file_writes_records_and_can_be_undone(self):
        from git_graph.engine import files
        original = self.read("tracked.txt")

        result = files.save_file("tracked.txt", "edited in the app\n", self.sha_of("tracked.txt"))

        self.assertEqual((result["path"], result["unchanged"]), ("tracked.txt", False))
        self.assertEqual(result["sha"], self.sha_of("tracked.txt"))
        self.assertEqual(self.read("tracked.txt"), "edited in the app\n")
        self.assertEqual([e["op"] for e in self.entries()], ["file_save"])
        self.assertTrue(self.undo()["ok"])
        self.assertEqual(self.read("tracked.txt"), original)

    def test_save_file_keeps_crlf_and_reports_unchanged_without_recording(self):
        from git_graph.engine import files
        with open(os.path.join(self.repo, "crlf.txt"), "wb") as f:
            f.write(b"one\r\ntwo\r\n")
        sha = self.sha_of("crlf.txt")

        same = files.save_file("crlf.txt", "one\ntwo\n", sha)  # 改行コードは元に合わせて戻すので、内容は変わらない
        self.assertEqual((same["unchanged"], same["sha"]), (True, sha))
        self.assertEqual(self.entries(), [])

        files.save_file("crlf.txt", "one\nthree\n", sha)
        with open(os.path.join(self.repo, "crlf.txt"), "rb") as f:
            self.assertEqual(f.read(), b"one\r\nthree\r\n")

    def test_save_file_refuses_stale_or_invalid_requests_and_leaves_the_file_alone(self):
        from git_graph.engine import files
        before = self.read("tracked.txt")
        stale = "0" * 64
        for args, error in (
            (("tracked.txt", "x\n", stale), UserError),             # 開いた後に別の場所で変更された
            (("missing.txt", "x\n", stale), UserError),             # ファイルでない
            (("tracked.txt", None, stale), ValueError),              # 不正な本文
            (("../outside.txt", "x\n", stale), ValueError),         # リポジトリの外
        ):
            with self.assertRaises(error):
                files.save_file(*args)
        self.assertEqual(self.read("tracked.txt"), before)
        self.assertEqual(self.entries(), [])
        self.assertEqual([n for n in os.listdir(self.repo) if n.startswith(".git_graph_edit_")], [])  # 一時ファイルも残らない

    def test_blocked_checkout_is_returned_not_raised(self):
        from git_graph.engine import refs
        self.git("checkout", "-q", "-b", "other")
        self.commit_file("tracked.txt", "other side\n", "other change")
        self.git("checkout", "-q", "main")
        self.write("tracked.txt", "local edit\n")

        result = refs.checkout("other", branch=True)

        self.assertTrue(result["blocked"])
        self.assertEqual(result["modified"], ["tracked.txt"])
        self.assertEqual(self.git("branch", "--show-current").strip(), "main")


if __name__ == "__main__":
    unittest.main()
