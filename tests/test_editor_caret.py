"""エディタの「編集」ボタンでカーソルが先頭に戻らないこと (tests/editor_caret_behavior.js)。実際の CodeMirror を jsdom で動かす。"""
import os
import shutil
import subprocess
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
NODE = shutil.which("node")


def jsdom_available():
    if not NODE:
        return False
    return subprocess.run([NODE, "-e", 'require("jsdom")'], capture_output=True, env=os.environ, check=False).returncode == 0


class EditorCaretTests(unittest.TestCase):
    @unittest.skipUnless(jsdom_available(), "node と jsdom が必要")
    def test_edit_button_keeps_the_caret_position(self):
        r = subprocess.run([NODE, str(HERE / "editor_caret_behavior.js")], capture_output=True, text=True, encoding="utf-8", env=os.environ, check=False)
        self.assertEqual(r.returncode, 0, r.stderr or r.stdout)


if __name__ == "__main__":
    unittest.main()
