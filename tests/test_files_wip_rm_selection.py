import json
import shutil
import subprocess
import unittest

from git_graph import pages
from tests.helpers import page_with_assets


@unittest.skipUnless(shutil.which("node"), "node が必要")
class FilesWipRmSelectionTests(unittest.TestCase):
    """ファイル表示 (WIP) の左ペイン multi 選択が、git rm / stage の対象になる。"""

    @classmethod
    def setUpClass(cls):
        page = page_with_assets(pages.render_files_page(), ("js",))
        start = page.index("function selectedActionPaths()")
        end = page.index("function updateSelBar()", start)
        cls.helpers = page[start:end]

    def run_paths(self, side_multi, selected_path=None):
        selected = "null"
        if selected_path is not None:
            selected = "{isConnected: true, classList: {contains: () => false}, dataset: {path: %s}}" % json.dumps(selected_path)
        script = (
            "const sideMulti = new Set(%s);\n"
            "const selectedEntry = %s;\n"
            "%s\n"
            "console.log(JSON.stringify(selectedActionPaths()));"
        ) % (json.dumps(list(side_multi)), selected, self.helpers)
        r = subprocess.run(["node", "-e", script], capture_output=True, text=True, encoding="utf-8", check=True)
        return json.loads(r.stdout)

    def run_stage_plan(self, side_multi, status_files):
        script = (
            "const sideMulti = new Set(%s);\n"
            "const selectedEntry = null;\n"
            "const wipStatusFiles = %s;\n"
            "%s\n"
            "console.log(JSON.stringify(stagePlan()));"
        ) % (json.dumps(list(side_multi)), json.dumps(status_files), self.helpers)
        r = subprocess.run(["node", "-e", script], capture_output=True, text=True, encoding="utf-8", check=True)
        return json.loads(r.stdout)

    def test_multi_paths_are_action_targets(self):
        self.assertEqual(self.run_paths(["src/a.py", "b.py"]), ["b.py", "src/a.py"])

    def test_keyboard_row_used_when_multi_empty(self):
        self.assertEqual(self.run_paths([], "src/a.py"), ["src/a.py"])

    def test_root_not_included(self):
        self.assertEqual(self.run_paths([""]), [])

    def test_stage_plan_splits_add_and_reset(self):
        status = [
            {"wip": "unstaged", "path": "u.py"},
            {"wip": "untracked", "path": "n.py"},
            {"wip": "staged", "path": "s.py"},
            {"wip": "conflict", "path": "c.py"},
        ]
        plan = self.run_stage_plan(["u.py", "n.py", "s.py", "c.py"], status)
        self.assertEqual(plan["stage_paths"], ["n.py", "u.py"])
        self.assertEqual(plan["unstage_paths"], ["s.py"])

    def test_directory_selection_covers_children(self):
        status = [{"wip": "unstaged", "path": "d/x.py"}, {"wip": "staged", "path": "d/y.py"}]
        plan = self.run_stage_plan(["d"], status)
        self.assertEqual(plan["stage_paths"], ["d/x.py"])
        self.assertEqual(plan["unstage_paths"], ["d/y.py"])


if __name__ == "__main__":
    unittest.main()
